//! Platform-independent core: markdown rendering, the review model, and export.
//! A line-for-line port of the logic in mdreview.py. Comments explaining *why*
//! something is done a certain way are carried over from the original.

use std::collections::HashSet;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use base64::Engine as _;
use pulldown_cmark::{CodeBlockKind, CowStr, Event, Options, Parser, Tag, TagEnd};
use regex::Regex;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

pub const APP_NAME: &str = "MD Review";
pub const VERSION: &str = "1.0.0";
pub const SCHEMA: &str = "mdreview/1";

pub const DOC_EXTS: &[&str] = &[".md", ".markdown", ".mdx", ".txt", ".mkd", ".mdown"];

/// The only local file types a link may hand to the operating system. Anything else
/// (programs, scripts, shortcuts, installers) could run code just by being clicked.
pub const SAFE_LINK_EXTS: &[&str] = &[
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif",
    ".pdf", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".htm", ".html",
    ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".odt", ".ods", ".odp",
];

pub fn is_network_path(p: &str) -> bool {
    p.replace('\\', "/").starts_with("//")
}

pub const MERMAID_URL: &str = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js";
pub const MAX_EMBED_BYTES: u64 = 12 * 1024 * 1024;

pub fn kind_label(kind: &str) -> &'static str {
    match kind {
        "comment" => "Comment",
        "replace" => "Suggested replacement",
        "delete" => "Requested deletion",
        "praise" => "Looks good",
        "question" => "Question",
        _ => "Comment",
    }
}

pub fn decision_label(d: &str) -> &'static str {
    match d {
        "none" => "No decision recorded",
        "approve" => "Approved",
        "approve_notes" => "Approved with notes",
        "changes" => "Request changes",
        _ => "Unknown",
    }
}

fn mermaid_token(idx: usize) -> String {
    format!("MdReviewMermaidBlock{idx}Z")
}

// --------------------------------------------------------------------------
// small helpers (Python semantics where the export format depends on them)
// --------------------------------------------------------------------------

pub fn now_iso() -> String {
    // Same shape as Python's datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    chrono::Utc::now().format("%Y-%m-%dT%H:%M:%S+00:00").to_string()
}

pub fn sha256_text(text: &str) -> String {
    let mut h = Sha256::new();
    h.update(text.as_bytes());
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// Python truthiness for a JSON value.
pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// What Python's f"{value}" would print for a JSON value (close enough for export text).
pub fn py_str(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".into(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Bool(true)) => "True".into(),
        Some(Value::Bool(false)) => "False".into(),
        Some(other) => other.to_string(),
    }
}

/// `x.get(k) or ""`, as a string.
fn s_or_empty(o: &Value, k: &str) -> String {
    let v = o.get(k);
    if truthy(v) {
        py_str(v)
    } else {
        String::new()
    }
}

/// Python's str.splitlines() boundaries.
pub fn py_splitlines(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut it = s.char_indices().peekable();
    while let Some((i, c)) = it.next() {
        let is_break = matches!(
            c,
            '\n' | '\r' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}'
        );
        if is_break {
            out.push(&s[start..i]);
            let mut next = i + c.len_utf8();
            if c == '\r' {
                if let Some(&(j, '\n')) = it.peek() {
                    it.next();
                    next = j + 1;
                }
            }
            start = next;
        }
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

/// Read a text document the way Python's read_text(encoding="utf-8-sig", errors="replace")
/// does: BOM stripped, invalid bytes replaced, and universal newlines (CRLF/CR -> LF).
/// The newline translation matters: the docHash in existing sidecars was computed on it.
pub fn decode_text_lossy(bytes: &[u8]) -> String {
    let b = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    normalize_newlines(&String::from_utf8_lossy(b))
}

pub fn normalize_newlines(s: &str) -> String {
    if !s.contains('\r') {
        return s.to_string();
    }
    s.replace("\r\n", "\n").replace('\r', "\n")
}

pub fn home_dir() -> PathBuf {
    dirs::home_dir().unwrap_or_else(|| PathBuf::from("."))
}

pub fn settings_dir() -> PathBuf {
    let d = home_dir().join(".mdreview");
    let _ = fs::create_dir_all(&d);
    d
}

fn default_settings() -> Value {
    json!({"theme": "light", "zoom": 17, "recent": []})
}

pub fn load_settings() -> Value {
    let p = settings_dir().join("settings.json");
    match fs::read(&p) {
        Ok(b) => match serde_json::from_slice::<Value>(&b) {
            Ok(v) if v.is_object() => v,
            _ => default_settings(),
        },
        Err(_) => default_settings(),
    }
}

pub fn save_settings(data: &Value) {
    let p = settings_dir().join("settings.json");
    let tmp = p.with_file_name("settings.json.tmp");
    let text = serde_json::to_string_pretty(data).unwrap_or_else(|_| "{}".into());
    // atomic, so a crash can't truncate the recent list
    if fs::write(&tmp, text).is_err() || fs::rename(&tmp, &p).is_err() {
        let _ = fs::remove_file(&tmp);
    }
}

pub fn push_recent(path: &str) {
    let mut s = load_settings();
    let mut recent: Vec<Value> = s
        .get("recent")
        .and_then(|r| r.as_array())
        .map(|a| a.iter().filter(|r| r.as_str() != Some(path)).cloned().collect())
        .unwrap_or_default();
    recent.insert(0, Value::String(path.to_string()));
    recent.truncate(12);
    s["recent"] = Value::Array(recent);
    save_settings(&s);
}

// --------------------------------------------------------------------------
// markdown rendering
// --------------------------------------------------------------------------

fn open_fence_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"(?i)^([ \t]{0,3})(`{3,}|~{3,})[ \t]*mermaid\b").unwrap())
}

/// The fence string of any other fenced block opening on this line.
fn other_fence(line: &str) -> Option<&str> {
    static R: OnceLock<Regex> = OnceLock::new();
    let re = R.get_or_init(|| Regex::new(r"^[ \t]{0,3}(?:(`{3,})[^`]*|(~{3,}).*)$").unwrap());
    let c = re.captures(line)?;
    c.get(1).or_else(|| c.get(2)).map(|m| m.as_str())
}

/// End offset of the line that closes `fence`, searching from `from`.
fn find_close(s: &str, from: usize, fence: &str) -> Option<(usize, usize)> {
    let mut j = from;
    loop {
        let le = s[j..].find('\n').map(|k| j + k).unwrap_or(s.len());
        if is_close_fence(&s[j..le], fence) {
            return Some((j, le));
        }
        if le >= s.len() {
            return None;
        }
        j = le + 1;
    }
}

fn is_close_fence(line: &str, fence: &str) -> bool {
    let lead = line.chars().take_while(|c| *c == ' ' || *c == '\t').count();
    if lead > 3 {
        return false;
    }
    let rest = &line[lead..];
    match rest.strip_prefix(fence) {
        Some(tail) => tail.chars().all(|c| c == ' ' || c == '\t'),
        None => false,
    }
}

/// Pull ```mermaid fences out before markdown runs.
///
/// They are replaced with a token that becomes an EMPTY div. Empty matters: the
/// diagram's text must never enter the document's character stream, because every
/// annotation offset is measured against it.
pub fn extract_mermaid(source: &str) -> (String, Vec<Value>) {
    let s = source;
    let len = s.len();
    let mut out = String::with_capacity(len);
    let mut blocks: Vec<Value> = Vec::new();
    let mut copied = 0usize;
    let mut i = 0usize;

    while i < len {
        let line_end = s[i..].find('\n').map(|k| i + k).unwrap_or(len);
        let line = &s[i..line_end];
        let opening = if line_end < len { open_fence_re().captures(line) } else { None };
        if let Some(c) = opening {
            let indent = c.get(1).unwrap().as_str().to_string();
            let fence = c.get(2).unwrap().as_str().to_string();
            let body_start = line_end + 1;
            let found = find_close(s, body_start, &fence);
            let (raw_body, match_end) = match found {
                Some((cj, le)) => (&s[body_start..cj], le),
                None => (&s[body_start..], len),
            };
            // Undo the fence's own indentation so mermaid sees clean source.
            let body = if !indent.is_empty() {
                py_splitlines(raw_body)
                    .into_iter()
                    .map(|ln| ln.strip_prefix(indent.as_str()).unwrap_or(ln))
                    .collect::<Vec<_>>()
                    .join("\n")
            } else {
                raw_body.to_string()
            };
            let idx = blocks.len();
            blocks.push(json!({
                "key": format!("diagram-{}", idx + 1),
                "type": "mermaid",
                "label": format!("Diagram {}", idx + 1),
                "source": body.trim_end(),
                "line": s[..i].matches('\n').count() + 1,
            }));
            out.push_str(&s[copied..i]);
            out.push_str(&format!("\n\n{}\n\n", mermaid_token(idx)));
            copied = match_end;
            i = if match_end < len { match_end + 1 } else { len };
            continue;
        }
        // A mermaid example inside another fenced block is not a diagram.
        if line_end < len {
            if let Some(f) = other_fence(line) {
                if let Some((_, le)) = find_close(s, line_end + 1, f) {
                    i = if le < len { le + 1 } else { len };
                    continue;
                }
            }
        }
        i = if line_end < len { line_end + 1 } else { len };
    }
    out.push_str(&s[copied..]);
    (out, blocks)
}

fn image_mime(ext: &str) -> Option<&'static str> {
    Some(match ext {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "bmp" => "image/bmp",
        "svg" => "image/svg+xml",
        "ico" => "image/x-icon",
        "avif" => "image/avif",
        _ => return None,
    })
}

/// The entities an HTML attribute written by the markdown renderer can contain.
fn unescape_basic(s: &str) -> String {
    s.replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&#x27;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
}

fn data_uri(path: &Path) -> Option<String> {
    let md = fs::metadata(path).ok()?;
    if !md.is_file() || md.len() > MAX_EMBED_BYTES {
        return None;
    }
    let ext = path.extension()?.to_string_lossy().to_lowercase();
    let mime = image_mime(&ext)?;
    let bytes = fs::read(path).ok()?;
    Some(format!(
        "data:{mime};base64,{}",
        base64::engine::general_purpose::STANDARD.encode(bytes)
    ))
}

pub fn unquote(s: &str) -> String {
    percent_encoding::percent_decode_str(s).decode_utf8_lossy().into_owned()
}

/// Inline local images as data URIs.
///
/// The page is loaded from a string and therefore has no base URL, so a relative
/// src can never resolve on its own. Reading the bytes here is also the only way
/// local images work with no network at all.
pub fn embed_images(html: &str, base_dir: Option<&Path>, blocks: &mut Vec<Value>) -> String {
    static IMG: OnceLock<Regex> = OnceLock::new();
    static ATTR: OnceLock<Regex> = OnceLock::new();
    let img_re = IMG.get_or_init(|| Regex::new(r"(?i)<img\b([^>]*?)>").unwrap());
    let attr_re = ATTR.get_or_init(|| Regex::new(r#"([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')"#).unwrap());

    let mut counter = 0usize;
    img_re
        .replace_all(html, |caps: &regex::Captures| {
            // dict() semantics: first position, last value wins
            let mut attrs: Vec<(String, String)> = Vec::new();
            for a in attr_re.captures_iter(&caps[1]) {
                let k = a[1].to_string();
                let v = match a.get(2) {
                    Some(d) => d.as_str().to_string(),
                    None => a.get(3).map(|s| s.as_str().replace('"', "&quot;")).unwrap_or_default(),
                };
                if let Some(slot) = attrs.iter_mut().find(|(ek, _)| *ek == k) {
                    slot.1 = v;
                } else {
                    attrs.push((k, v));
                }
            }
            let get = |k: &str| attrs.iter().find(|(ek, _)| ek == k).map(|(_, v)| v.clone());
            let src = get("src").unwrap_or_default().trim().to_string();
            counter += 1;
            let key = format!("image-{counter}");
            let label = format!("Image {counter}");
            let alt = get("alt").unwrap_or_default();
            let low = src.to_lowercase();

            let (new_src, status): (String, &str) =
                if low.starts_with("http://") || low.starts_with("https://") || low.starts_with("data:") {
                    (src.clone(), if low.starts_with("data:") { "ok" } else { "remote" })
                } else if src.is_empty() {
                    (String::new(), "missing")
                } else {
                    let plain = unescape_basic(&src);
                    let no_frag = plain.split('#').next().unwrap_or("");
                    let no_query = no_frag.split('?').next().unwrap_or("");
                    let mut rel = unquote(no_query);
                    if low.starts_with("file:///") {
                        rel = unquote(&plain[8..]);
                    }
                    let mut cand = PathBuf::from(&rel);
                    if !cand.is_absolute() {
                        if let Some(b) = base_dir {
                            cand = b.join(&rel);
                        }
                    }
                    // A network path would make Windows contact that server (and send
                    // it your credentials) just by opening the document.
                    let found = if is_network_path(&rel) { None } else { data_uri(&cand) };
                    match found {
                        Some(u) => (u, "embedded"),
                        None => (String::new(), "missing"),
                    }
                };

            blocks.push(json!({"key": key, "type": "image", "label": label,
                               "src": src, "alt": alt, "status": status}));

            let mut rebuilt = vec![
                format!("data-key=\"{key}\""),
                format!("data-blocklabel=\"{label}\""),
                format!("data-imgstatus=\"{status}\""),
            ];
            for (k, v) in &attrs {
                if k.to_lowercase() == "src" {
                    continue;
                }
                rebuilt.push(format!("{k}=\"{v}\""));
            }
            if !new_src.is_empty() {
                rebuilt.push(format!("src=\"{new_src}\""));
                return format!("<img {}>", rebuilt.join(" "));
            }
            // No renderable source: a labelled placeholder, still with no text of its own.
            let shown = if src.is_empty() { "(no src)" } else { src.as_str() };
            let safe = shown.replace('&', "&amp;").replace('<', "&lt;").replace('"', "&quot;");
            format!(
                "<span class=\"img-missing\" {} data-src=\"{safe}\" title=\"Image not found: {safe}\"></span>",
                rebuilt.join(" ")
            )
        })
        .into_owned()
}

/// Render markdown to HTML.
///
/// Returns (html, blocks). `blocks` describes the non-text elements - diagrams and
/// images - that can be commented on as a whole, since they carry no selectable text.
pub fn render_markdown(source: &str, base_dir: Option<&Path>) -> (String, Vec<Value>) {
    let (stripped, mut blocks) = extract_mermaid(source);
    let mut html = markdown_to_html(&stripped);
    for (idx, b) in blocks.iter().enumerate() {
        let token = mermaid_token(idx);
        let div = format!(
            "<div class=\"mermaid-block\" data-key=\"{}\" data-blocklabel=\"{}\" data-state=\"pending\"></div>",
            b["key"].as_str().unwrap_or(""),
            b["label"].as_str().unwrap_or("")
        );
        html = html.replace(&format!("<p>{token}</p>"), &div).replace(&token, &div);
    }
    let html = embed_images(&html, base_dir, &mut blocks);
    (html, blocks)
}

fn escape_html(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => o.push_str("&amp;"),
            '<' => o.push_str("&lt;"),
            '>' => o.push_str("&gt;"),
            '"' => o.push_str("&quot;"),
            _ => o.push(c),
        }
    }
    o
}

/// Python-Markdown's `admonition` syntax (`!!! note "Title"` + indented body), turned
/// into raw HTML wrappers that CommonMark keeps around the still-markdown body.
fn preprocess_admonitions(src: &str) -> String {
    static ADM: OnceLock<Regex> = OnceLock::new();
    static FENCE: OnceLock<Regex> = OnceLock::new();
    let adm = ADM.get_or_init(|| {
        Regex::new(r#"^!!! ?([\w\-]+(?: +[\w\-]+)*)(?: +"(.*?)")? *$"#).unwrap()
    });
    let fence_re = FENCE.get_or_init(|| Regex::new(r"^[ \t]{0,3}(`{3,}|~{3,})").unwrap());
    if !src.contains("!!!") {
        return src.to_string();
    }
    let lines: Vec<&str> = src.split('\n').collect();
    let mut out: Vec<String> = Vec::new();
    let mut in_fence: Option<String> = None;
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        if let Some(f) = &in_fence {
            if is_close_fence(line, f) {
                in_fence = None;
            }
            out.push(line.to_string());
            i += 1;
            continue;
        }
        if let Some(c) = fence_re.captures(line) {
            in_fence = Some(c[1].to_string());
            out.push(line.to_string());
            i += 1;
            continue;
        }
        if let Some(c) = adm.captures(line) {
            let classes = c[1].to_lowercase();
            let first = classes.split(' ').next().unwrap_or("note").to_string();
            let title = match c.get(2) {
                Some(t) => t.as_str().to_string(),
                None => {
                    let mut ch = first.chars();
                    match ch.next() {
                        Some(f) => f.to_uppercase().collect::<String>() + ch.as_str(),
                        None => String::new(),
                    }
                }
            };
            let mut body: Vec<String> = Vec::new();
            let mut j = i + 1;
            while j < lines.len() {
                let l = lines[j];
                if l.trim().is_empty() {
                    body.push(String::new());
                } else if let Some(rest) = l.strip_prefix("    ") {
                    body.push(rest.to_string());
                } else if let Some(rest) = l.strip_prefix('\t') {
                    body.push(rest.to_string());
                } else {
                    break;
                }
                j += 1;
            }
            while body.last().map(|l| l.is_empty()).unwrap_or(false) {
                body.pop();
                j -= 1;
            }
            out.push(format!("<div class=\"admonition {}\">", escape_html(&classes)));
            if !title.is_empty() {
                out.push(format!("<p class=\"admonition-title\">{}</p>", escape_html(&title)));
            }
            out.push(String::new());
            out.push(preprocess_admonitions(&body.join("\n")));
            out.push(String::new());
            out.push("</div>".into());
            i = j;
            continue;
        }
        out.push(line.to_string());
        i += 1;
    }
    out.join("\n")
}

/// toc-extension style slug: ascii, lowercase, word chars and hyphens.
fn slugify(text: &str, used: &mut HashSet<String>) -> String {
    static NONWORD: OnceLock<Regex> = OnceLock::new();
    static DASHES: OnceLock<Regex> = OnceLock::new();
    let nonword = NONWORD.get_or_init(|| Regex::new(r"[^\w\s-]").unwrap());
    let dashes = DASHES.get_or_init(|| Regex::new(r"[-\s]+").unwrap());
    let ascii: String = text.chars().filter(|c| c.is_ascii()).collect();
    let cleaned = nonword.replace_all(&ascii, "");
    let base = dashes.replace_all(cleaned.trim(), "-").to_lowercase();
    let base = if base.is_empty() { "_".to_string() } else { base };
    let mut slug = base.clone();
    let mut n = 1;
    while used.contains(&slug) {
        slug = format!("{base}_{n}");
        n += 1;
    }
    used.insert(slug.clone());
    slug
}

// -- syntax highlighting ----------------------------------------------------

struct Highlighter {
    syntaxes: syntect::parsing::SyntaxSet,
}

fn highlighter() -> &'static Highlighter {
    static H: OnceLock<Highlighter> = OnceLock::new();
    H.get_or_init(|| Highlighter { syntaxes: two_face::syntax::extra_newlines() })
}

const CLASS_STYLE: syntect::html::ClassStyle = syntect::html::ClassStyle::SpacedPrefixed { prefix: "sy-" };

fn find_syntax<'a>(ss: &'a syntect::parsing::SyntaxSet, lang: &str) -> Option<&'a syntect::parsing::SyntaxReference> {
    let l = lang.to_lowercase();
    let token = match l.as_str() {
        "tsql" | "t-sql" | "mssql" | "sqlserver" | "plsql" | "postgresql" | "postgres" | "mysql" => "sql",
        "pwsh" | "powershell" | "posh" => "ps1",
        "shell" | "console" | "zsh" | "shell-session" => "bash",
        "csharp" | "c#" => "cs",
        "typescript" => "ts",
        "javascript" | "node" => "js",
        "python3" | "py3" => "py",
        "yml" => "yaml",
        "jsonc" | "json5" => "json",
        "docker" => "dockerfile",
        other => other,
    };
    ss.find_syntax_by_token(token)
}

fn highlight_code(code: &str, lang: Option<&str>) -> String {
    // Pygments (stripnl + ensurenl): no leading/trailing blank lines, exactly one final newline.
    let code = format!("{}\n", code.trim_matches('\n'));
    let code = code.as_str();
    let h = highlighter();
    let syntax = lang.and_then(|l| find_syntax(&h.syntaxes, l));
    let inner = match syntax {
        Some(syn) => {
            let mut gen = syntect::html::ClassedHTMLGenerator::new_with_class_style(syn, &h.syntaxes, CLASS_STYLE);
            let mut ok = true;
            for line in syntect::util::LinesWithEndings::from(code) {
                if gen.parse_html_for_line_which_includes_newline(line).is_err() {
                    ok = false;
                    break;
                }
            }
            if ok {
                gen.finalize()
            } else {
                escape_html(code)
            }
        }
        None => escape_html(code),
    };
    // Same wrapper the codehilite extension emits; the text content is exactly the code.
    format!("<div class=\"codehilite\"><pre><span></span><code>{inner}</code></pre></div>\n\n")
}

/// Stylesheet for the highlighted code, scoped like the original's pygments CSS.
/// Background rules are dropped so code blocks keep the app's own light/dark panel.
pub fn code_css() -> String {
    use two_face::theme::EmbeddedThemeName as T;
    let themes = two_face::theme::extra();
    let mut out = String::new();
    for (theme_name, scope) in [
        (T::InspiredGithub, ".codehilite"),
        (T::OneHalfDark, "[data-theme=\"dark\"] .codehilite"),
    ] {
        let theme = themes.get(theme_name);
        let css = syntect::html::css_for_theme_with_class_style(theme, CLASS_STYLE).unwrap_or_default();
        out.push_str(&scope_css(&css, scope));
    }
    out
}

fn scope_css(css: &str, scope: &str) -> String {
    // syntect emits flat rules: "<selectors> {\n  decls\n}\n". Prefix each selector,
    // and drop the generic ".code" rule that carries the theme background.
    let mut out = String::new();
    let mut rest = css;
    while let Some(open) = rest.find('{') {
        let close = match rest[open..].find('}') {
            Some(c) => open + c,
            None => break,
        };
        let selectors = rest[..open].trim();
        let body = &rest[open + 1..close];
        rest = &rest[close + 1..];
        let sel_lines: Vec<&str> = selectors
            .lines()
            .map(|l| l.trim())
            .filter(|l| !l.is_empty() && !l.starts_with("/*") && !l.starts_with('*'))
            .collect();
        let sel = sel_lines.join(" ");
        if sel.is_empty() || sel == ".code" || !sel.contains(".sy-") {
            continue;
        }
        let decls: String = body
            .split(';')
            .map(|d| d.trim())
            .filter(|d| !d.is_empty() && !d.starts_with("background"))
            .collect::<Vec<_>>()
            .join("; ");
        if decls.is_empty() {
            continue;
        }
        let scoped: Vec<String> = sel.split(',').map(|s| format!("{scope} {}", s.trim())).collect();
        out.push_str(&format!("{} {{ {decls} }}\n", scoped.join(", ")));
    }
    out
}

/// Markdown to HTML with the same feature set the original enabled through
/// Python-Markdown (extra, sane_lists, toc, admonition, codehilite).
pub fn markdown_to_html(source: &str) -> String {
    let src = preprocess_admonitions(source);
    let opts = Options::ENABLE_TABLES
        | Options::ENABLE_FOOTNOTES
        | Options::ENABLE_STRIKETHROUGH
        | Options::ENABLE_TASKLISTS
        | Options::ENABLE_HEADING_ATTRIBUTES
        | Options::ENABLE_DEFINITION_LIST;
    let parser = Parser::new_ext(&src, opts).into_offset_iter();
    let bytes = src.as_bytes();
    let mut list_depth = 0usize;
    let mut quote_depth = 0usize;
    // Per open list item: still inside its first paragraph? Python-Markdown leaves that
    // paragraph's continuation lines as typed and dedents later blocks by 4 spaces.
    let mut item_first: Vec<bool> = Vec::new();

    let mut events: Vec<Event> = Vec::new();
    let mut used_ids: HashSet<String> = HashSet::new();
    let mut code: Option<(Option<String>, String)> = None;
    let mut heading: Option<(Tag, Vec<Event>)> = None;
    let mut aligns: Vec<pulldown_cmark::Alignment> = Vec::new();
    let mut in_head = false;
    let mut cell = 0usize;

    for (ev, range) in parser {
        // Python-Markdown keeps a paragraph's line breaks with the continuation line's
        // leading spaces (after its 4-space list dedent) and a lone trailing space.
        // CommonMark drops both. Annotation offsets count these characters, so they
        // are restored here to keep reviews made with the Python build anchored.
        let ev = match ev {
            Event::SoftBreak => {
                let dedents = list_depth - usize::from(item_first.last().copied().unwrap_or(false));
                Event::Text(CowStr::from(soft_break_text(bytes, range.start, dedents, quote_depth)))
            }
            Event::Start(Tag::Item) => {
                item_first.push(true);
                ev
            }
            Event::End(TagEnd::Item) => {
                item_first.pop();
                ev
            }
            Event::End(TagEnd::Paragraph) => {
                if let Some(f) = item_first.last_mut() {
                    *f = false;
                }
                ev
            }
            Event::Start(Tag::List(first)) => {
                if let Some(f) = item_first.last_mut() {
                    *f = false;
                }
                list_depth += 1;
                // Raw tag so no newline is forced before a nested list (Python writes "<li>a<ul>").
                let open = match first {
                    Some(1) => "<ol>\n".to_string(),
                    Some(n) => format!("<ol start=\"{n}\">\n"),
                    None => "<ul>\n".to_string(),
                };
                events.push(Event::Html(CowStr::from(open)));
                continue;
            }
            Event::End(TagEnd::List(ordered)) => {
                list_depth = list_depth.saturating_sub(1);
                events.push(Event::Html(CowStr::from(if ordered { "</ol>\n" } else { "</ul>\n" })));
                continue;
            }
            // A code span that wraps a line: CommonMark turns the newline into a space,
            // Python-Markdown keeps it.
            Event::Code(t) if src[range.clone()].contains('\n') => {
                let dedents = list_depth - usize::from(item_first.last().copied().unwrap_or(false));
                Event::Code(CowStr::from(code_span_text(bytes, range.clone(), dedents, quote_depth).unwrap_or_else(|| t.to_string())))
            }
            Event::Start(Tag::BlockQuote(_)) => {
                quote_depth += 1;
                ev
            }
            Event::End(TagEnd::BlockQuote(_)) => {
                quote_depth = quote_depth.saturating_sub(1);
                ev
            }
            other => other,
        };
        // fenced and indented code -> highlighted, codehilite-shaped HTML
        if let Some((_, buf)) = code.as_mut() {
            match ev {
                Event::Text(t) => buf.push_str(&t),
                Event::End(TagEnd::CodeBlock) => {
                    let (lang, body) = code.take().unwrap();
                    events.push(Event::Html(CowStr::from(highlight_code(&body, lang.as_deref()))));
                }
                _ => {}
            }
            continue;
        }
        if let Event::Start(Tag::CodeBlock(kind)) = &ev {
            let lang = match kind {
                CodeBlockKind::Fenced(info) => info
                    .split_whitespace()
                    .next()
                    .map(|t| t.trim_start_matches('{').trim_start_matches('.').trim_end_matches('}').to_string())
                    .filter(|t| !t.is_empty()),
                CodeBlockKind::Indented => None,
            };
            code = Some((lang, String::new()));
            continue;
        }

        // headings get toc-style ids for the outline
        if let Some((_, inner)) = heading.as_mut() {
            if let Event::End(TagEnd::Heading(_)) = ev {
                let (start, inner) = heading.take().unwrap();
                let start = match start {
                    Tag::Heading { level, id, classes, attrs } => {
                        let id = match id {
                            Some(i) => {
                                used_ids.insert(i.to_string());
                                Some(i)
                            }
                            None => {
                                let text: String = inner
                                    .iter()
                                    .filter_map(|e| match e {
                                        Event::Text(t) | Event::Code(t) => Some(t.to_string()),
                                        _ => None,
                                    })
                                    .collect();
                                Some(CowStr::from(slugify(&text, &mut used_ids)))
                            }
                        };
                        Tag::Heading { level, id, classes, attrs }
                    }
                    other => other,
                };
                events.push(Event::Start(start));
                events.extend(inner);
                events.push(ev);
            } else {
                inner.push(ev);
            }
            continue;
        }
        if let Event::Start(t @ Tag::Heading { .. }) = ev {
            heading = Some((t, Vec::new()));
            continue;
        }

        // tables, emitted with the same line structure Python-Markdown uses, so the
        // document's text stream (what annotation offsets count) has the same shape
        match ev {
            Event::Start(Tag::Table(a)) => {
                aligns = a;
                events.push(Event::Html("<table>\n".into()));
            }
            Event::End(TagEnd::Table) => events.push(Event::Html("</tbody>\n</table>\n".into())),
            Event::Start(Tag::TableHead) => {
                in_head = true;
                cell = 0;
                events.push(Event::Html("<thead>\n<tr>\n".into()));
            }
            Event::End(TagEnd::TableHead) => {
                in_head = false;
                events.push(Event::Html("</tr>\n</thead>\n<tbody>\n".into()));
            }
            Event::Start(Tag::TableRow) => {
                cell = 0;
                events.push(Event::Html("<tr>\n".into()));
            }
            Event::End(TagEnd::TableRow) => events.push(Event::Html("</tr>\n".into())),
            Event::Start(Tag::TableCell) => {
                let tag = if in_head { "th" } else { "td" };
                let style = match aligns.get(cell) {
                    Some(pulldown_cmark::Alignment::Left) => " style=\"text-align: left;\"",
                    Some(pulldown_cmark::Alignment::Center) => " style=\"text-align: center;\"",
                    Some(pulldown_cmark::Alignment::Right) => " style=\"text-align: right;\"",
                    _ => "",
                };
                events.push(Event::Html(format!("<{tag}{style}>").into()));
            }
            Event::End(TagEnd::TableCell) => {
                let tag = if in_head { "th" } else { "td" };
                cell += 1;
                events.push(Event::Html(format!("</{tag}>\n").into()));
            }
            other => events.push(other),
        }
    }

    let mut html = String::with_capacity(src.len() * 2);
    pulldown_cmark::html::push_html(&mut html, events.into_iter());
    // Python-Markdown joins blocks with newlines and ends without one.
    let trimmed = html.trim_end_matches('\n').len();
    html.truncate(trimmed);
    html
}

/// The text a soft line break stands for in Python-Markdown's output.
fn soft_break_text(src: &[u8], at: usize, list_depth: usize, quote_depth: usize) -> String {
    let nl = match src[at.min(src.len())..].iter().position(|&b| b == b'\n') {
        Some(k) => at + k,
        None => return "\n".into(),
    };
    // a single trailing space survives; two or more would have been a hard break
    let mut trail = 0;
    while trail < nl && src[nl - 1 - trail] == b' ' {
        trail += 1;
    }
    let mut out = String::new();
    if trail == 1 {
        out.push(' ');
    }
    out.push('\n');
    out.push_str(&continuation(src, nl, list_depth, quote_depth).0);
    out
}

/// Leading whitespace Python-Markdown keeps on the line after the newline at `nl`,
/// and the index where that line's text starts.
fn continuation(src: &[u8], nl: usize, list_depth: usize, quote_depth: usize) -> (String, usize) {
    let mut i = nl + 1;
    for _ in 0..quote_depth {
        let save = i;
        let mut k = 0;
        while k < 3 && i < src.len() && src[i] == b' ' {
            i += 1;
            k += 1;
        }
        if i < src.len() && src[i] == b'>' {
            i += 1;
            if i < src.len() && src[i] == b' ' {
                i += 1;
            }
        } else {
            i = save; // lazy continuation line
            break;
        }
    }
    let mut col = 0usize;
    while i < src.len() && (src[i] == b' ' || src[i] == b'\t') {
        col = if src[i] == b'\t' { (col / 4 + 1) * 4 } else { col + 1 };
        i += 1;
    }
    for _ in 0..list_depth {
        if col >= 4 {
            col -= 4;
        }
    }
    (" ".repeat(col), i)
}

fn code_span_text(src: &[u8], range: std::ops::Range<usize>, list_depth: usize, quote_depth: usize) -> Option<String> {
    let raw = &src[range.clone()];
    let ticks = raw.iter().take_while(|&&b| b == b'`').count();
    if ticks == 0 || raw.len() < 2 * ticks {
        return None;
    }
    let (start, end) = (range.start + ticks, range.end - ticks);
    let mut out = String::new();
    let mut i = start;
    while i < end {
        match src[i..end].iter().position(|&b| b == b'\n') {
            Some(k) => {
                out.push_str(std::str::from_utf8(&src[i..i + k]).ok()?);
                out.push('\n');
                let (ws, next) = continuation(src, i + k, list_depth, quote_depth);
                out.push_str(&ws);
                i = next.min(end);
            }
            None => {
                out.push_str(std::str::from_utf8(&src[i..end]).ok()?);
                break;
            }
        }
    }
    Some(out.trim().to_string())
}

// --------------------------------------------------------------------------
// mermaid library discovery
// --------------------------------------------------------------------------

pub fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|p| dunce::canonicalize(p).ok())
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."))
}

pub fn mermaid_candidates() -> Vec<PathBuf> {
    let here = exe_dir();
    vec![
        here.join("mermaid.min.js"),
        here.join("vendor").join("mermaid.min.js"),
        settings_dir().join("vendor").join("mermaid.min.js"),
    ]
}

pub fn find_mermaid_js() -> Option<PathBuf> {
    mermaid_candidates()
        .into_iter()
        .find(|c| fs::metadata(c).map(|m| m.is_file() && m.len() > 100_000).unwrap_or(false))
}

/// Fetch mermaid once into the settings folder. Only used if it is not bundled.
pub fn download_mermaid() -> Result<PathBuf, String> {
    let target = settings_dir().join("vendor").join("mermaid.min.js");
    let data = crate::platform::http_get(MERMAID_URL, 60)?;
    let looks_right = {
        let head = &data[..data.len().min(5000)];
        let tail = &data[data.len().saturating_sub(5000)..];
        let hay = [head, tail].concat();
        hay.windows(7).any(|w| w == b"mermaid")
    };
    if data.len() < 100_000 || !looks_right {
        return Err("The download did not look like the mermaid library.".into());
    }
    fs::create_dir_all(target.parent().unwrap()).map_err(|e| e.to_string())?;
    let tmp = target.with_file_name("mermaid.min.js.tmp");
    fs::write(&tmp, &data).map_err(|e| e.to_string())?;
    fs::rename(&tmp, &target).map_err(|e| e.to_string())?;
    Ok(target)
}

// --------------------------------------------------------------------------
// review model
// --------------------------------------------------------------------------

pub fn review_path_for(doc_path: &Path) -> PathBuf {
    let name = doc_path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    doc_path.with_file_name(format!("{name}.review.json"))
}

fn file_name_of(p: &str) -> String {
    Path::new(p).file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default()
}

pub fn new_review(doc_path: &str, source: &str) -> Value {
    let reviewer = std::env::var("USERNAME")
        .ok()
        .filter(|s| !s.is_empty())
        .or_else(|| std::env::var("USER").ok().filter(|s| !s.is_empty()))
        .unwrap_or_default();
    json!({
        "schema": SCHEMA,
        "app": format!("{APP_NAME} {VERSION}"),
        "file": doc_path,
        "fileName": file_name_of(doc_path),
        "docHash": sha256_text(source),
        "created": now_iso(),
        "updated": now_iso(),
        "reviewer": reviewer,
        "decision": "none",
        "summary": "",
        "globalComments": [],
        "annotations": [],
    })
}

fn unix_time() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn load_review(doc_path: &str, source: &str) -> Value {
    let rp = review_path_for(Path::new(doc_path));
    if !rp.exists() {
        return new_review(doc_path, source);
    }

    // Read and parse are handled separately and on purpose. A file that cannot be
    // READ is almost always transient on Windows - cloud sync, antivirus,
    // a backup agent holding a lock - and renaming it would destroy a perfectly good
    // review. Only genuinely unparseable JSON is treated as corrupt.
    let raw = match fs::read(&rp).map_err(|e| e.to_string()).and_then(|b| {
        let b = b.strip_prefix(b"\xef\xbb\xbf").map(|x| x.to_vec()).unwrap_or(b);
        String::from_utf8(b).map_err(|e| format!("UnicodeDecodeError: {e}"))
    }) {
        Ok(t) => t,
        Err(e) => {
            let mut fresh = new_review(doc_path, source);
            fresh["sidecarUnreadable"] = Value::String(e);
            return fresh;
        }
    };

    let mut data = match serde_json::from_str::<Value>(&raw) {
        Ok(v) if v.is_object() => v,
        other => {
            let e = match other {
                Ok(_) => "sidecar is not a JSON object".to_string(),
                Err(e) => e.to_string(),
            };
            let bad = rp.with_file_name(format!(
                "{}.bad-{}",
                rp.file_name().unwrap().to_string_lossy(),
                unix_time()
            ));
            let note = match fs::rename(&rp, &bad) {
                Ok(_) => format!("unreadable JSON ({e}); the old file was kept with a .bad- suffix"),
                Err(_) => format!("unreadable JSON ({e}); it could not be renamed, so it is still in place"),
            };
            let mut fresh = new_review(doc_path, source);
            fresh["sidecarUnreadable"] = Value::String(note);
            return fresh;
        }
    };

    let obj = data.as_object_mut().unwrap();
    if !obj.get("annotations").map(|v| v.is_array()).unwrap_or(false) {
        obj.insert("annotations".into(), json!([]));
    }
    if !obj.get("globalComments").map(|v| v.is_array()).unwrap_or(false) {
        obj.insert("globalComments".into(), json!([]));
    }
    if !truthy(obj.get("decision")) {
        obj.insert("decision".into(), json!("none"));
    }
    if !truthy(obj.get("summary")) {
        obj.insert("summary".into(), json!(""));
    }
    obj.insert("file".into(), json!(doc_path));
    obj.insert("fileName".into(), json!(file_name_of(doc_path)));
    let changed = match obj.get("docHash") {
        None | Some(Value::Null) => false,
        Some(Value::String(s)) if s.is_empty() => false,
        Some(Value::String(s)) => *s != sha256_text(source),
        Some(_) => true,
    };
    obj.insert("docChangedSinceReview".into(), json!(changed));
    data
}

pub fn save_review(doc_path: &str, data: &mut Value) -> Result<PathBuf, String> {
    let rp = review_path_for(Path::new(doc_path));
    let obj = data.as_object_mut().ok_or("review is not a JSON object")?;
    obj.insert("updated".into(), json!(now_iso()));
    if !obj.contains_key("schema") {
        obj.insert("schema".into(), json!(SCHEMA));
    }
    obj.shift_remove("sidecarUnreadable");
    let payload = serde_json::to_string_pretty(data).map_err(|e| e.to_string())?;
    let tmp = rp.with_file_name(format!("{}.tmp", rp.file_name().unwrap().to_string_lossy()));
    let res = (|| -> std::io::Result<()> {
        let mut fh = fs::File::create(&tmp)?;
        fh.write_all(payload.as_bytes())?;
        fh.flush()?;
        fh.sync_all()?; // survive a power cut mid-write
        drop(fh);
        fs::rename(&tmp, &rp)
    })();
    if let Err(e) = res {
        let _ = fs::remove_file(&tmp); // never leave an orphaned .tmp behind
        return Err(format!("{}: {e}", io_kind(&e)));
    }
    Ok(rp)
}

pub fn io_kind(e: &std::io::Error) -> &'static str {
    use std::io::ErrorKind::*;
    match e.kind() {
        NotFound => "FileNotFoundError",
        PermissionDenied => "PermissionError",
        _ => "OSError",
    }
}

// --------------------------------------------------------------------------
// line location and export
// --------------------------------------------------------------------------

/// Source line number for a quoted passage. None when it is not found, or when it
/// appears on more than one line: the review stores the text, not its place, so any
/// number would be a guess.
pub fn locate_line(source: &str, quote: &str) -> Option<usize> {
    static WS: OnceLock<Regex> = OnceLock::new();
    static WORD: OnceLock<Regex> = OnceLock::new();
    let q = quote.trim();
    if q.is_empty() {
        return None;
    }
    let mut hits: Vec<usize> = source.match_indices(q).map(|(i, _)| i).collect();
    if hits.is_empty() {
        let collapsed = WS.get_or_init(|| Regex::new(r"\s+").unwrap()).replace_all(q, " ");
        hits = source.match_indices(collapsed.as_ref()).map(|(i, _)| i).collect();
    }
    if hits.is_empty() {
        let words: Vec<&str> = WORD.get_or_init(|| Regex::new(r"\w+").unwrap()).find_iter(q).map(|m| m.as_str()).collect();
        if words.len() >= 3 {
            let probe = words.iter().take(8).map(|w| regex::escape(w)).collect::<Vec<_>>().join(r"\W+");
            if let Ok(re) = Regex::new(&probe) {
                hits = re.find_iter(source).map(|m| m.start()).collect();
            }
        }
    }
    let line = |i: usize| source[..i].matches('\n').count() + 1;
    let first = line(*hits.first()?);
    let last = line(*hits.last()?);
    (first == last).then_some(first)
}

fn fence(text: &str) -> String {
    let text = text.trim_end();
    let mut ticks = "```".to_string();
    while text.contains(&ticks) {
        ticks.push('`');
    }
    format!("{ticks}\n{text}\n{ticks}")
}

fn block_map(blocks: &[Value]) -> std::collections::HashMap<String, &Value> {
    blocks
        .iter()
        .filter_map(|b| b.get("key").and_then(|k| k.as_str()).map(|k| (k.to_string(), b)))
        .collect()
}

fn is_resolved(a: &Value) -> bool {
    a.get("status").and_then(|s| s.as_str()) == Some("resolved")
}

fn is_block_anchor(a: &Value) -> bool {
    a.get("anchor").and_then(|s| s.as_str()) == Some("block")
}

fn get_block<'a>(bmap: &std::collections::HashMap<String, &'a Value>, a: &Value) -> Option<&'a Value> {
    a.get("blockKey").and_then(|k| k.as_str()).and_then(|k| bmap.get(k).copied())
}

/// LLM-ready structured Markdown. Shape borrowed from Plannotator.
pub fn export_markdown(review: &Value, source: &str, include_resolved: bool, blocks: &[Value]) -> Result<String, String> {
    if !review.is_object() {
        return Err("'review' is not a JSON object".into());
    }
    let anns: Vec<&Value> = review
        .get("annotations")
        .and_then(|a| a.as_array())
        .map(|a| a.iter().collect())
        .unwrap_or_default();
    let resolved_n = anns.iter().filter(|a| is_resolved(a)).count();
    let mut active: Vec<&Value> = if include_resolved {
        anns.clone()
    } else {
        anns.iter().copied().filter(|a| !is_resolved(a)).collect()
    };
    let bmap = block_map(blocks);

    let line_of = |a: &Value| -> Option<usize> {
        if is_block_anchor(a) {
            let b = get_block(&bmap, a)?;
            let ln = b.get("line")?.as_u64()? as usize;
            return if ln > 0 { Some(ln) } else { None };
        }
        let q = a.get("quote").and_then(|q| q.as_str()).unwrap_or("");
        locate_line(source, q)
    };
    let start_of = |a: &Value| a.get("start").and_then(|s| s.as_f64()).unwrap_or(0.0);

    let mut keyed: Vec<(usize, f64, &Value)> = active
        .iter()
        .map(|a| (line_of(a).unwrap_or(1_000_000_000), start_of(a), *a))
        .collect();
    keyed.sort_by(|x, y| x.0.cmp(&y.0).then(x.1.partial_cmp(&y.1).unwrap_or(std::cmp::Ordering::Equal)));
    active = keyed.into_iter().map(|(_, _, a)| a).collect();

    let name = {
        let f = s_or_empty(review, "fileName");
        if !f.is_empty() {
            f
        } else {
            let file = review.get("file").and_then(|v| v.as_str()).unwrap_or("document");
            file_name_of(file)
        }
    };
    let mut out: Vec<String> = Vec::new();
    out.push(format!("# Review feedback: {name}"));
    out.push(String::new());
    let decision = review.get("decision").and_then(|d| d.as_str()).unwrap_or("none");
    let decision = if review.get("decision").is_some() && !review["decision"].is_string() { "?" } else { decision };
    out.push(format!("- **Decision:** {}", decision_label(decision)));
    out.push(format!(
        "- **Document:** `{}`",
        review.get("file").map(|v| py_str(Some(v))).unwrap_or_default()
    ));
    let reviewed = if truthy(review.get("updated")) { py_str(review.get("updated")) } else { now_iso() };
    out.push(format!("- **Reviewed:** {reviewed}"));
    if truthy(review.get("reviewer")) {
        out.push(format!("- **Reviewer:** {}", py_str(review.get("reviewer"))));
    }
    out.push(format!(
        "- **Annotations:** {} included{}",
        active.len(),
        if resolved_n > 0 && !include_resolved {
            format!(", {resolved_n} resolved and omitted")
        } else {
            String::new()
        }
    ));
    if truthy(review.get("docChangedSinceReview")) {
        out.push("- **Warning:** the document changed after this review was recorded.".into());
    }
    out.push(String::new());

    let summary = s_or_empty(review, "summary").trim().to_string();
    if !summary.is_empty() {
        out.push("## Summary".into());
        out.push(String::new());
        out.push(summary);
        out.push(String::new());
    }

    if let Some(gcs) = review.get("globalComments").and_then(|g| g.as_array()) {
        if !gcs.is_empty() {
            out.push("## General feedback".into());
            out.push(String::new());
            for (i, g) in gcs.iter().enumerate() {
                let body = s_or_empty(g, "body").trim().to_string();
                out.push(format!("{}. {body}", i + 1));
            }
            out.push(String::new());
        }
    }

    let finish = |out: Vec<String>| format!("{}\n", out.join("\n").trim_end());

    if active.is_empty() {
        out.push("## Anchored feedback".into());
        out.push(String::new());
        out.push("_No open annotations._".into());
        out.push(String::new());
        return Ok(finish(out));
    }

    out.push("## Anchored feedback".into());
    out.push(String::new());

    for (i, a) in active.iter().enumerate() {
        let kind_s = a.get("kind").and_then(|k| k.as_str()).unwrap_or("comment");
        let kind = kind_label(kind_s);
        let is_block = is_block_anchor(a);
        let blk = if is_block { get_block(&bmap, a) } else { None };
        let ln = line_of(a);
        let mut meta: Vec<String> = Vec::new();
        if is_block {
            let lbl = if truthy(a.get("blockLabel")) {
                py_str(a.get("blockLabel"))
            } else if let Some(b) = blk.filter(|b| truthy(b.get("label"))) {
                py_str(b.get("label"))
            } else {
                "a block".into()
            };
            meta.push(format!("on {lbl}"));
        }
        if let Some(l) = ln {
            meta.push(format!("line {l}"));
        }
        if truthy(a.get("labels")) {
            let labels: Vec<String> = match a.get("labels") {
                Some(Value::Array(l)) => l.iter().map(|x| py_str(Some(x))).collect(),
                other => vec![py_str(other)],
            };
            meta.push(format!("labels: {}", labels.join(", ")));
        }
        if is_resolved(a) {
            meta.push("resolved".into());
        }
        let mut head = format!("### {}. {kind}", i + 1);
        if !meta.is_empty() {
            head.push_str(&format!(" · {}", meta.join(" · ")));
        }
        out.push(head);
        out.push(String::new());

        if is_block {
            // The target has no selectable text, so give the reader the thing itself:
            // the diagram's source, or the image's path and alt text.
            let btype = blk.and_then(|b| b.get("type")).and_then(|t| t.as_str());
            match (blk, btype) {
                (Some(b), Some("mermaid")) => {
                    out.push("Target: the Mermaid diagram below.".into());
                    out.push(String::new());
                    out.push("```mermaid".into());
                    out.push(s_or_empty(b, "source").trim_end().to_string());
                    out.push("```".into());
                    out.push(String::new());
                }
                (Some(b), Some("image")) => {
                    let src = s_or_empty(b, "src");
                    let mut desc = format!("`{}`", if src.is_empty() { "(no src)".to_string() } else { src });
                    if truthy(b.get("alt")) {
                        desc.push_str(&format!(" (alt text: \"{}\")", py_str(b.get("alt"))));
                    }
                    out.push(format!("Target: the image {desc}."));
                    out.push(String::new());
                }
                _ => {
                    let lbl = if truthy(a.get("blockLabel")) {
                        py_str(a.get("blockLabel"))
                    } else {
                        py_str(a.get("blockKey"))
                    };
                    out.push(format!("Target: {lbl} (no longer present in the document)."));
                    out.push(String::new());
                }
            }
        } else {
            let quote = s_or_empty(a, "quote").trim().to_string();
            if !quote.is_empty() {
                let lines = py_splitlines(&quote);
                if lines.is_empty() {
                    out.push("> ".into());
                }
                for ql in lines {
                    out.push(format!("> {ql}"));
                }
                out.push(String::new());
            }
        }

        let body = s_or_empty(a, "body").trim().to_string();
        match kind_s {
            "delete" => {
                out.push(format!(
                    "**Requested:** delete the {}",
                    if is_block { "target above." } else { "quoted passage." }
                ));
                if !body.is_empty() {
                    out.push(String::new());
                    out.push(format!("**Reason:** {body}"));
                }
            }
            "replace" => {
                if !body.is_empty() {
                    out.push(format!("**Comment:** {body}"));
                    out.push(String::new());
                }
                out.push("**Replace with:**".into());
                out.push(String::new());
                out.push(fence(&s_or_empty(a, "replacement")));
            }
            "praise" => {
                out.push(format!(
                    "**Looks good.**{}",
                    if body.is_empty() { String::new() } else { format!(" {body}") }
                ));
            }
            _ => {
                out.push(if body.is_empty() {
                    "**Comment:** (no text)".into()
                } else {
                    format!("**Comment:** {body}")
                });
            }
        }
        out.push(String::new());

        if let Some(replies) = a.get("replies").and_then(|r| r.as_array()) {
            if !replies.is_empty() {
                out.push("**Thread:**".into());
                out.push(String::new());
                for r in replies {
                    let rb = s_or_empty(r, "body").trim().replace('\n', "\n  ");
                    out.push(format!("- {rb}"));
                }
                out.push(String::new());
            }
        }
    }

    Ok(finish(out))
}

pub fn export_json(review: &Value, source: &str, include_resolved: bool, blocks: &[Value]) -> Result<String, String> {
    let mut data = review.clone(); // deep copy
    if !data.is_object() {
        return Err("'review' is not a JSON object".into());
    }
    let bmap = block_map(blocks);
    if let Some(anns) = data.get_mut("annotations").and_then(|a| a.as_array_mut()) {
        for a in anns.iter_mut() {
            let Some(obj) = a.as_object_mut() else { continue };
            if obj.get("anchor").and_then(|s| s.as_str()) == Some("block") {
                let empty = Value::Object(Map::new());
                let b = obj
                    .get("blockKey")
                    .and_then(|k| k.as_str())
                    .and_then(|k| bmap.get(k).copied())
                    .unwrap_or(&empty)
                    .clone();
                obj.insert("sourceLine".into(), b.get("line").cloned().unwrap_or(Value::Null));
                obj.insert("blockType".into(), b.get("type").cloned().unwrap_or(Value::Null));
                match b.get("type").and_then(|t| t.as_str()) {
                    Some("mermaid") => {
                        obj.insert("blockSource".into(), b.get("source").cloned().unwrap_or(Value::Null));
                    }
                    Some("image") => {
                        obj.insert("blockSrc".into(), b.get("src").cloned().unwrap_or(Value::Null));
                        obj.insert("blockAlt".into(), b.get("alt").cloned().unwrap_or(Value::Null));
                    }
                    _ => {}
                }
            } else {
                let q = obj.get("quote").and_then(|q| q.as_str()).unwrap_or("");
                obj.insert("sourceLine".into(), locate_line(source, q).map(|l| json!(l)).unwrap_or(Value::Null));
            }
        }
    }
    let obj = data.as_object_mut().unwrap();
    if !blocks.is_empty() {
        obj.insert("blocks".into(), Value::Array(blocks.to_vec()));
    }
    if !include_resolved {
        if let Some(Value::Array(a)) = obj.get_mut("annotations") {
            a.retain(|x| !is_resolved(x));
        }
    }
    obj.insert("exportedAt".into(), json!(now_iso()));
    serde_json::to_string_pretty(&data).map_err(|e| e.to_string())
}
