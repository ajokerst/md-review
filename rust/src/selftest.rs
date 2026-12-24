//! `--selftest`: the original's headless checks, ported one for one, plus a few for
//! the parts that changed hands (CRLF handling, highlighting, the bridge shim).

use std::fmt::Write as _;
use std::path::Path;

use regex::Regex;
use serde_json::{json, Value};

use crate::api::{get_mermaid_js, ApiState};
use crate::assets::build_html;
use crate::core::*;

pub const SAMPLE: &str = "# Order Margin Model

```mermaid
graph LR
  A[raw.orders] --> B[staging.orders_clean]
  B --> C{mart.fact_order_margin}
  C --> D[Power BI]
```

## Purpose

This document describes how the **reporting layer** computes margin per order.
The calculation is owned by the analytics team.

## Inputs

| Source | Table | Grain |
|---|---|---|
| Shop | `raw.orders` | one row per order |
| AP | `raw.supplier_invoices` | one row per invoice line |

## Method

1. Sum item and shipping revenue.
2. Sum supplier cost from settled invoices only.
3. Margin is revenue minus cost, divided by revenue.

> Orders without a settled invoice are excluded entirely.

```sql
SELECT order_id, SUM(revenue) - SUM(cost) AS margin
FROM mart.fact_order_margin
GROUP BY order_id;
```

## Open questions

Nothing here is final yet.
";

struct T {
    ok: bool,
    log: String,
}

impl T {
    fn line(&mut self, s: &str) {
        println!("{s}");
        let _ = writeln!(self.log, "{s}");
    }
    fn check(&mut self, label: &str, cond: bool, extra: impl AsRef<str>) {
        let extra = extra.as_ref();
        let s = format!(
            "{}{}{}",
            if cond { "  PASS  " } else { "  FAIL  " },
            label,
            if extra.is_empty() { String::new() } else { format!("  {extra}") }
        );
        self.line(&s);
        if !cond {
            self.ok = false;
        }
    }
}

fn mk_ann(v: Value) -> Value {
    v
}

pub fn selftest() -> i32 {
    let mut t = T { ok: true, log: String::new() };
    t.line(&format!("{APP_NAME} {VERSION} self-test (Rust build)\n"));

    t.line("markdown rendering");
    let (html, blocks) = render_markdown(SAMPLE, None);
    t.check("produced html", html.len() > 200, format!("{} chars", html.len()));
    t.check("headings rendered", html.contains("<h1") && html.contains("<h2"), "");
    t.check("table rendered", html.contains("<table>"), "");
    t.check("code block rendered", html.contains("<pre"), "");
    t.check("blockquote rendered", html.contains("<blockquote>"), "");
    t.check("sql code highlighted", html.contains("class=\"sy-"), "");
    t.check("headings carry outline ids", html.contains("<h2 id=\"purpose\">"), "");

    t.line("\nmermaid extraction");
    let mm: Vec<&Value> = blocks.iter().filter(|b| b["type"] == "mermaid").collect();
    t.check("one diagram found", mm.len() == 1, format!("{}", mm.len()));
    t.check("diagram div emitted", html.contains("class=\"mermaid-block\""), "");
    t.check(
        "diagram div is EMPTY (no text in the offset space)",
        Regex::new(r#"<div class="mermaid-block"[^>]*>\s*</div>"#).unwrap().is_match(&html),
        "",
    );
    let msrc = mm.first().and_then(|b| b["source"].as_str()).unwrap_or("");
    t.check("diagram source captured", msrc.contains("mart.fact_order_margin"), "");
    // The original checked "mart.fact_order_margin"; that name also appears in the
    // sample's SQL block, so this checks the diagram-only node instead.
    t.check("diagram source is NOT in the html", !html.contains("staging.orders_clean"), "");
    let line = mm.first().and_then(|b| b["line"].as_u64());
    t.check("diagram line number recorded", line == Some(3), format!("{line:?}"));
    t.check("no leftover token", !html.contains("MdReviewMermaid"), "");

    for (label, src) in [
        ("tilde fence", "~~~mermaid\ngraph TD; A-->B;\n~~~\n"),
        ("four backticks", "````mermaid\ngraph TD; A-->B;\n````\n"),
        ("indented fence", "  ```mermaid\n  graph TD; A-->B;\n  ```\n"),
        ("uppercase info", "```Mermaid\ngraph TD; A-->B;\n```\n"),
        ("unterminated fence", "```mermaid\ngraph TD; A-->B;\n"),
    ] {
        let (_h, b) = render_markdown(src, None);
        let ok = b.len() == 1 && b[0]["source"].as_str().unwrap_or("").contains("A-->B");
        t.check(&format!("handles {label}"), ok, format!("{} blocks", b.len()));
    }
    let (h, b) = render_markdown("```python\nprint('mermaid')\n```\n", None);
    t.check("leaves non-mermaid fences alone", b.is_empty() && h.contains("print"), "");
    let (_h, b) = render_markdown("  ```mermaid\n  graph TD\n    A-->B\n  ```\n", None);
    t.check(
        "indented fence keeps inner indentation",
        b.first().and_then(|x| x["source"].as_str()) == Some("graph TD\n  A-->B"),
        "",
    );

    let (h, b) = render_markdown("````markdown\n```mermaid\ngraph TD; A-->B;\n```\n````\n", None);
    t.check("mermaid shown inside another fence is left alone", b.is_empty() && !h.contains("MdReview"), "");

    t.line("\nline location");
    let pos = SAMPLE.find("Open questions").unwrap();
    let expected = SAMPLE[..pos].matches('\n').count() + 1;
    let got = locate_line(SAMPLE, "Open questions");
    t.check("finds heading line", got == Some(expected), format!("got {got:?}, expected {expected}"));
    t.check("finds body line", locate_line(SAMPLE, "settled invoices only").is_some(), "");
    t.check(
        "handles rendered text without markers",
        locate_line(SAMPLE, "reporting layer computes margin").is_some(),
        "",
    );
    t.check("returns None for absent text", locate_line(SAMPLE, "zzz not present zzz").is_none(), "");
    let twice = "# A\n\nThe limit is 30 seconds.\n\n# B\n\nThe limit is 30 seconds.\n";
    t.check("no line number for text that appears twice", locate_line(twice, "limit is 30 seconds").is_none(), "");
    t.check("two matches on one line still give the line", locate_line("x\nab ab\n", "ab") == Some(2), "");

    t.line("\nreview round-trip");
    let td = tempfile::tempdir().expect("tempdir");
    // The app resolves paths when it opens a file, and Windows may hand out a short
    // (8.3) temp path, so start from the resolved one.
    let real = dunce::canonicalize(td.path()).expect("tempdir path");
    let dir = real.as_path();
    let doc = dir.join("spec.md");
    std::fs::write(&doc, SAMPLE).unwrap();
    let doc_s = doc.to_string_lossy().into_owned();
    let mut rev = new_review(&doc_s, SAMPLE);
    rev["decision"] = json!("changes");
    rev["summary"] = json!("Two blocking issues on cost scope.");
    rev["globalComments"] = json!([{"id": "g1", "body": "Add an owner and a review date.", "created": now_iso()}]);
    rev["annotations"] = json!([
        mk_ann(json!({"id": "a1", "kind": "comment", "start": 10, "end": 20,
            "quote": "settled invoices only", "body": "Does this drop accrued cost?",
            "labels": ["blocker", "question"], "status": "open", "replies": [
                {"id": "r1", "body": "Checked: yes, accruals are dropped.", "created": now_iso()}],
            "created": now_iso(), "updated": now_iso()})),
        mk_ann(json!({"id": "a2", "kind": "replace", "start": 30, "end": 40,
            "quote": "Nothing here is final yet.", "body": "Too vague for a spec.",
            "replacement": "Owner: Analytics. Target sign-off: 2026-10-01.",
            "labels": ["clarity"], "status": "open", "replies": [],
            "created": now_iso(), "updated": now_iso()})),
        mk_ann(json!({"id": "a3", "kind": "delete", "start": 50, "end": 60,
            "quote": "The calculation is owned by the analytics team.",
            "body": "Duplicated in the header block.", "labels": [], "status": "open",
            "replies": [], "created": now_iso(), "updated": now_iso()})),
        mk_ann(json!({"id": "a4", "kind": "praise", "start": 70, "end": 80,
            "quote": "one row per order", "body": "Grain statement is clear.",
            "labels": [], "status": "resolved", "replies": [],
            "created": now_iso(), "updated": now_iso()})),
    ]);
    let p = save_review(&doc_s, &mut rev);
    t.check(
        "sidecar written",
        p.as_ref().map(|p| p.exists()).unwrap_or(false),
        p.as_ref().map(|p| p.file_name().unwrap().to_string_lossy().into_owned()).unwrap_or_else(|e| e.clone()),
    );
    t.check("no .tmp left behind", !dir.join("spec.md.review.json.tmp").exists(), "");
    let back = load_review(&doc_s, SAMPLE);
    t.check("sidecar reloaded", back["annotations"].as_array().map(|a| a.len()) == Some(4), "");
    t.check("decision persisted", back["decision"] == "changes", "");
    t.check("replies persisted", back["annotations"][0]["replies"].as_array().map(|a| a.len()) == Some(1), "");
    t.check("no false doc-changed flag", back["docChangedSinceReview"] == json!(false), "");

    let changed_src = format!("{SAMPLE}\n## Appendix\n");
    let back2 = load_review(&doc_s, &changed_src);
    t.check("doc-changed flag fires", back2["docChangedSinceReview"] == json!(true), "");

    let crlf = SAMPLE.replace('\n', "\r\n");
    let crlf_doc = dir.join("crlf.md");
    std::fs::write(&crlf_doc, format!("\u{feff}{crlf}")).unwrap();
    let decoded = decode_text_lossy(&std::fs::read(&crlf_doc).unwrap());
    t.check("CRLF + BOM read like Python (same docHash)", sha256_text(&decoded) == sha256_text(SAMPLE), "");

    t.line("\nmarkdown export");
    let md = export_markdown(&back, SAMPLE, false, &[]).unwrap_or_default();
    t.check("has header", md.starts_with("# Review feedback: spec.md"), "");
    t.check("has decision", md.contains("Request changes"), "");
    t.check("has summary", md.contains("Two blocking issues"), "");
    t.check("has general feedback", md.contains("Add an owner and a review date."), "");
    t.check("quotes anchored text", md.contains("> settled invoices only"), "");
    t.check("renders replacement fence", md.contains("Owner: Analytics") && md.contains("```"), "");
    t.check("renders deletion request", md.contains("delete the quoted passage"), "");
    t.check("renders thread", md.contains("accruals are dropped"), "");
    t.check("omits resolved by default", !md.contains("Grain statement is clear"), "");
    t.check("counts resolved omission", md.contains("resolved and omitted"), "");
    let md_all = export_markdown(&back, SAMPLE, true, &[]).unwrap_or_default();
    t.check("includes resolved on request", md_all.contains("Grain statement is clear"), "");
    t.check("line numbers present", Regex::new(r"· line \d+").unwrap().is_match(&md), "");
    let nested = json!({"annotations": [{"kind": "replace", "quote": "x", "replacement": "a ``` b", "status": "open"}]});
    let mdn = export_markdown(&nested, "x", false, &[]).unwrap_or_default();
    t.check("nested backticks get a longer fence", mdn.contains("````\na ``` b\n````"), "");

    t.line("\njson export");
    let js = export_json(&back, SAMPLE, true, &[]).unwrap_or_default();
    let jd: Value = serde_json::from_str(&js).unwrap_or(Value::Null);
    t.check("valid json", jd.is_object(), "");
    t.check(
        "source lines attached",
        jd["annotations"].as_array().map(|a| a.iter().any(|x| truthy(x.get("sourceLine")))).unwrap_or(false),
        "",
    );
    t.check("exportedAt set", jd.get("exportedAt").is_some(), "");

    t.line("\nimage embedding");
    let png = base64::Engine::decode(
        &base64::engine::general_purpose::STANDARD,
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==",
    )
    .unwrap();
    std::fs::write(dir.join("pic.png"), &png).unwrap();
    std::fs::create_dir_all(dir.join("sub")).unwrap();
    std::fs::write(dir.join("sub").join("deep.png"), &png).unwrap();
    let doc2 = dir.join("imgs.md");
    std::fs::write(
        &doc2,
        "# Images\n\n![local](pic.png)\n\n![nested](sub/deep.png)\n\n\
         ![missing](nope.png)\n\n![remote](https://example.com/x.png)\n\n\
         ![spaced](sub/../pic.png)\n",
    )
    .unwrap();
    let (h2, b2) = render_markdown(&std::fs::read_to_string(&doc2).unwrap(), doc2.parent());
    let imgs: Vec<&Value> = b2.iter().filter(|b| b["type"] == "image").collect();
    t.check("five images catalogued", imgs.len() == 5, format!("{}", imgs.len()));
    let st: Vec<&str> = imgs.iter().map(|b| b["status"].as_str().unwrap_or("")).collect();
    let stat = |i: usize| st.get(i).copied().unwrap_or("");
    t.check("local image embedded", stat(0) == "embedded", format!("{st:?}"));
    t.check("nested path embedded", stat(1) == "embedded", "");
    t.check("missing image flagged", stat(2) == "missing", "");
    t.check("remote image left alone", stat(3) == "remote", "");
    t.check("dot-dot path resolved", stat(4) == "embedded", "");
    t.check("data uri actually present", h2.contains("data:image/png;base64,"), "");
    t.check("missing image gets a placeholder, not a broken img", h2.contains("class=\"img-missing\""), "");
    t.check("every image carries a comment key", h2.matches("data-key=\"image-").count() == 5, "");
    t.check(
        "placeholder adds no text of its own",
        Regex::new(r#"<span class="img-missing"[^>]*>\s*</span>"#).unwrap().is_match(&h2),
        "",
    );

    t.line("\nblock-anchored export");
    let mut rev_b = new_review(&doc_s, SAMPLE);
    let (_h, blocks_s) = render_markdown(SAMPLE, None);
    rev_b["annotations"] = json!([
        {"id": "b1", "kind": "comment", "anchor": "block", "blockKey": "diagram-1",
         "blockLabel": "Diagram 1", "quote": "", "body": "Staging step is missing the dedupe.",
         "labels": ["blocker"], "status": "open", "replies": [],
         "created": now_iso(), "updated": now_iso()},
        {"id": "b2", "kind": "comment", "start": 0, "end": 5,
         "quote": "settled invoices only", "body": "text anchor still works",
         "labels": [], "status": "open", "replies": [],
         "created": now_iso(), "updated": now_iso()},
    ]);
    let mdb = export_markdown(&rev_b, SAMPLE, false, &blocks_s).unwrap_or_default();
    t.check("block annotation exported", mdb.contains("Staging step is missing the dedupe."), "");
    t.check("names the diagram", mdb.contains("on Diagram 1"), "");
    t.check(
        "embeds the diagram source for the LLM",
        mdb.contains("```mermaid") && mdb.contains("mart.fact_order_margin"),
        "",
    );
    t.check("text annotation still quoted", mdb.contains("> settled invoices only"), "");
    t.check(
        "diagram sorted before the text anchor",
        match (mdb.find("Diagram 1"), mdb.find("settled invoices only")) {
            (Some(a), Some(b)) => a < b,
            _ => false,
        },
        "",
    );
    let jsb: Value = serde_json::from_str(&export_json(&rev_b, SAMPLE, true, &blocks_s).unwrap_or_default())
        .unwrap_or(Value::Null);
    let ba = jsb["annotations"]
        .as_array()
        .and_then(|a| a.iter().find(|x| x["anchor"] == "block"))
        .cloned()
        .unwrap_or(Value::Null);
    t.check("json carries block type", ba["blockType"] == "mermaid", "");
    t.check("json carries diagram source", ba["blockSource"].as_str().unwrap_or("").contains("mart.fact"), "");
    t.check("json includes the block catalogue", jsb.get("blocks").is_some(), "");

    t.line("\ncorrupt and unreadable sidecars");
    let doc3 = dir.join("bad.md");
    std::fs::write(&doc3, "# Bad\n").unwrap();
    std::fs::write(dir.join("bad.md.review.json"), "{ not json").unwrap();
    let r3 = load_review(&doc3.to_string_lossy(), "# Bad\n");
    t.check("corrupt sidecar starts a fresh review", truthy(r3.get("sidecarUnreadable")), "");
    let kept = std::fs::read_dir(dir)
        .map(|it| it.flatten().any(|e| e.file_name().to_string_lossy().starts_with("bad.md.review.json.bad-")))
        .unwrap_or(false);
    t.check("corrupt sidecar kept with a .bad- suffix", kept, "");
    std::fs::write(dir.join("bad.md.review.json"), b"{\"a\": \"\xff\xfe\"}").unwrap();
    let r4 = load_review(&doc3.to_string_lossy(), "# Bad\n");
    t.check("undecodable sidecar flagged", truthy(r4.get("sidecarUnreadable")), "");
    t.check("undecodable sidecar left in place", dir.join("bad.md.review.json").exists(), "");

    t.line("\napi");
    let mut api = ApiState::new(Some(doc_s.clone()));
    let st0 = api.startup();
    t.check("startup opens the initial document", st0["doc"]["ok"] == json!(true), "");
    t.check("open_path returns html and blocks", st0["doc"]["html"].is_string() && st0["doc"]["blocks"].is_array(), "");
    let wrong = api.save_review("{}", Some("C:/somewhere/else.md"));
    t.check("save for another document is refused", wrong["ok"] == json!(false), "");
    let good = api.save_review(&serde_json::to_string(&back).unwrap(), Some(&doc_s));
    t.check("save for the open document succeeds", good["ok"] == json!(true), good.to_string());
    let reloaded = load_review(&doc_s, SAMPLE);
    t.check("docChangedSinceReview is not persisted", reloaded.get("docChangedSinceReview") == Some(&json!(false)), "");

    t.line("\nsafety");
    std::fs::write(dir.join("a b.md"), "x").unwrap();
    std::fs::write(dir.join("run.bat"), "x").unwrap();
    let mut api_s = ApiState::new(None);
    api_s.path = Some(doc_s.clone());
    t.check(
        "encoded link with fragment opens the sibling document",
        api_s.open_external("a%20b.md#part").get("openDoc").is_some(),
        "",
    );
    let bat = api_s.open_external("run.bat");
    t.check(
        "link to a script is not launched",
        bat["error"].as_str().unwrap_or("").starts_with("Blocked"),
        "",
    );
    t.check("network link blocked", api_s.open_external("//server/share/x.pdf")["ok"] == json!(false), "");
    let (_h, nb) = render_markdown("![n](//server/share/x.png)\n", Some(dir));
    t.check("network image not read", nb[0]["status"] == "missing", "");
    let (_h, sq) = render_markdown("<img src='pic.png'>\n", Some(dir));
    t.check("single-quoted img src embedded", sq[0]["status"] == "embedded", "");
    let kept_doc = dir.join("kept.md");
    std::fs::write(&kept_doc, "# k\n").unwrap();
    let unreadable: &[u8] = b"{\"summary\": \"\xff\"}";
    std::fs::write(dir.join("kept.md.review.json"), unreadable).unwrap();
    let mut api_k = ApiState::new(None);
    api_k.open_path(&kept_doc.to_string_lossy());
    let kpath = api_k.path.clone();
    api_k.save_review("{}", kpath.as_deref());
    let copied = std::fs::read_dir(dir)
        .map(|it| {
            it.flatten().any(|e| {
                e.file_name().to_string_lossy().starts_with("kept.md.review.json.unread-")
                    && std::fs::read(e.path()).map(|b| b == unreadable).unwrap_or(false)
            })
        })
        .unwrap_or(false);
    t.check("unloaded review is copied aside before saving", copied, "");

    t.line("\nmermaid library discovery");
    let found = find_mermaid_js();
    t.check(
        "find_mermaid_js returns a path or None",
        found.as_ref().map(|p| p.is_file()).unwrap_or(true),
        format!("{found:?}"),
    );
    let r_nod = get_mermaid_js(false);
    t.check(
        "reports where it looked when absent",
        r_nod["ok"] == json!(true) || r_nod.get("looked_in").is_some(),
        "",
    );

    t.line("\nassets");
    let shell = build_html();
    t.check("html shell builds", shell.len() > 20000, format!("{} chars", shell.len()));
    t.check("js embedded", shell.contains("offsetsOfSelection"), "");
    t.check("css embedded", shell.contains("mark.anno"), "");
    t.check(
        "no unreplaced tokens",
        !shell.contains("__CSS__") && !shell.contains("__JS__") && !shell.contains("__PYGMENTS__"),
        "",
    );
    t.check("code stylesheet present", shell.contains(".codehilite .sy-"), "");
    t.check("html under the 2 MB NavigateToString limit", shell.len() < 2 * 1024 * 1024, "");

    t.line("\nsample export preview");
    t.line(&"-".repeat(68));
    t.line(md.trim_end_matches('\n'));
    t.line(&"-".repeat(68));

    t.line("");
    t.line(&format!("RESULT: {}", if t.ok { "all checks passed" } else { "FAILURES PRESENT" }));

    // Also written to disk: a windowed .exe has no console when double-clicked.
    for target in [exe_dir().join("mdreview-selftest.log"), std::env::temp_dir().join("mdreview-selftest.log")] {
        if std::fs::write(&target, &t.log).is_ok() {
            println!("(log written to {})", target.display());
            break;
        }
    }
    let _ = Path::new("");
    if t.ok {
        0
    } else {
        1
    }
}
