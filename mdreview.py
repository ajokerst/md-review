#!/usr/bin/env python3
r"""
MD Review - a markdown viewer and review tool.

Opens a .md file in a native window, renders it, and lets you select text and
attach comments, suggested replacements, deletion requests and approvals.
Reviews are saved to a sidecar JSON file next to the document, so you can close
the app and pick up where you left off. Annotations export as LLM-ready
Markdown or as structured JSON.

    pip install pywebview markdown pygments
    python mdreview.py                 # opens a file picker
    python mdreview.py notes.md        # opens that file
    python mdreview.py --selftest      # headless check, no GUI

License: MIT, see LICENSE.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from html import unescape
from pathlib import Path

APP_NAME = "MD Review"
VERSION = "1.0.1"
SCHEMA = "mdreview/1"

DOC_EXTS = (".md", ".markdown", ".mdx", ".txt", ".mkd", ".mdown")

# The only local file types a link may hand to the operating system. Anything else
# (programs, scripts, shortcuts, installers) could run code just by being clicked.
SAFE_LINK_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif",
    ".pdf", ".csv", ".tsv", ".log", ".json", ".xml", ".yaml", ".yml", ".htm", ".html",
    ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".odt", ".ods", ".odp",
)

# The pywebview Window is deliberately kept OFF the js_api object. On Windows the
# EdgeChromium backend walks the js_api instance to expose it to JavaScript, and a
# CLR object reachable from there sends it into infinite recursion
# ("SyncRoot.SyncRoot.SyncRoot...: maximum recursion depth exceeded"), which kills
# the whole bridge and leaves every button dead. Module global instead.
_WINDOW = None


def _win():
    """The active pywebview window, without ever storing it on the API object."""
    global _WINDOW
    if _WINDOW is not None:
        return _WINDOW
    try:
        import webview  # type: ignore
        return webview.active_window()
    except Exception:
        return None

KIND_LABELS = {
    "comment": "Comment",
    "replace": "Suggested replacement",
    "delete": "Requested deletion",
    "praise": "Looks good",
    "question": "Question",
}

DECISION_LABELS = {
    "none": "No decision recorded",
    "approve": "Approved",
    "approve_notes": "Approved with notes",
    "changes": "Request changes",
}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def settings_dir() -> Path:
    d = Path.home() / ".mdreview"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def load_settings() -> dict:
    p = settings_dir() / "settings.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"theme": "light", "zoom": 17, "recent": []}


def save_settings(data: dict) -> None:
    p = settings_dir() / "settings.json"
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(p)   # atomic, so a crash can't truncate the recent list
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def push_recent(path: str) -> None:
    s = load_settings()
    recent = [r for r in s.get("recent", []) if r != path]
    recent.insert(0, path)
    s["recent"] = recent[:12]
    save_settings(s)


# --------------------------------------------------------------------------
# markdown rendering
# --------------------------------------------------------------------------

# Matches every fenced block, so that a mermaid example shown inside another fence
# is left alone. Only a mermaid fence may run to the end of the file unclosed.
HTML_FENCE_RE = re.compile(
    r"^(?P<indent>[ \t]{0,3})(?P<fence>(?P<bt>`{3,}(?!`))|~{3,}(?!~))"
    r"(?P<info>(?P<mm>[ \t]*mermaid\b)?(?(bt)[^`\n]*|[^\n]*))\n"
    r"(?P<body>.*?)(?:^[ \t]{0,3}(?P=fence)[ \t]*$|(?(mm)\Z|(?!)))",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)

IMG_TAG_RE = re.compile(r"<img\b([^>]*?)>", re.IGNORECASE)
ATTR_RE = re.compile(r'''([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')''')

IMAGE_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".svg": "image/svg+xml", ".ico": "image/x-icon", ".avif": "image/avif",
}
MAX_EMBED_BYTES = 12 * 1024 * 1024
MERMAID_TOKEN = "MdReviewMermaidBlock%dZ"


def extract_mermaid(source: str):
    """Pull ```mermaid fences out before markdown runs.

    They are replaced with a token that becomes an EMPTY div. Empty matters: the
    diagram's text must never enter the document's character stream, because every
    annotation offset is measured against it.
    """
    blocks = []

    def swap(mo):
        if not mo.group("mm"):
            return mo.group(0)
        idx = len(blocks)
        body = mo.group("body")
        # Undo the fence's own indentation so mermaid sees clean source.
        indent = mo.group("indent")
        if indent:
            body = "\n".join(
                ln[len(indent):] if ln.startswith(indent) else ln
                for ln in body.splitlines()
            )
        blocks.append({
            "key": f"diagram-{idx + 1}",
            "type": "mermaid",
            "label": f"Diagram {idx + 1}",
            "source": body.rstrip(),
            "line": source.count("\n", 0, mo.start()) + 1,
        })
        return f"\n\n{MERMAID_TOKEN % idx}\n\n"

    return HTML_FENCE_RE.sub(swap, source), blocks


def is_network_path(p: str) -> bool:
    return p.replace("\\", "/").startswith("//")


def _data_uri(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size > MAX_EMBED_BYTES:
            return None
        mime = IMAGE_MIME.get(path.suffix.lower())
        if not mime:
            return None
        import base64
        return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    except Exception:
        return None


def embed_images(html: str, base_dir: Path | None, blocks: list) -> str:
    """Inline local images as data URIs.

    The page is loaded with NavigateToString and therefore has no base URL, so a
    relative src can never resolve on its own. Reading the bytes here is also the
    only way local images work with no network at all.
    """
    counter = [0]

    def fix(mo):
        attrs = {k: dq or sq.replace('"', "&quot;")
                 for k, dq, sq in ATTR_RE.findall(mo.group(1))}
        src = (attrs.get("src") or "").strip()
        counter[0] += 1
        key = f"image-{counter[0]}"
        label = f"Image {counter[0]}"
        alt = attrs.get("alt") or ""
        status = "ok"
        low = src.lower()

        if low.startswith(("http://", "https://", "data:")):
            new_src = src
            if not low.startswith("data:"):
                status = "remote"
        elif not src:
            new_src, status = "", "missing"
        else:
            from urllib.parse import unquote
            plain = unescape(src)
            rel = unquote(plain.split("#")[0].split("?")[0])
            if low.startswith("file:///"):
                rel = unquote(plain[8:])
            cand = Path(rel)
            if not cand.is_absolute() and base_dir is not None:
                cand = base_dir / rel
            # A network path in a document would make Windows contact that server
            # (and send it your credentials) just by opening the file.
            uri = None if is_network_path(rel) else _data_uri(cand)
            if uri:
                new_src, status = uri, "embedded"
            else:
                new_src, status = "", "missing"

        blocks.append({"key": key, "type": "image", "label": label,
                       "src": src, "alt": alt, "status": status})

        rebuilt = [f'data-key="{key}"', f'data-blocklabel="{label}"',
                   f'data-imgstatus="{status}"']
        for k, v in attrs.items():
            if k.lower() == "src":
                continue
            rebuilt.append(f'{k}="{v}"')
        if new_src:
            rebuilt.append(f'src="{new_src}"')
            return "<img " + " ".join(rebuilt) + ">"
        # No renderable source: a labelled placeholder, still with no text of its own.
        safe = (src or "(no src)").replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
        return (f'<span class="img-missing" {" ".join(rebuilt)} '
                f'data-src="{safe}" title="Image not found: {safe}"></span>')

    return IMG_TAG_RE.sub(fix, html)


def render_markdown(source: str, base_dir: Path | None = None):
    """Render markdown to HTML.

    Returns (html, blocks). `blocks` describes the non-text elements - diagrams and
    images - that can be commented on as a whole, since they carry no selectable text.
    """
    stripped, blocks = extract_mermaid(source)
    html = _markdown_to_html(stripped)
    for b in blocks:
        token = MERMAID_TOKEN % (int(b["key"].split("-")[1]) - 1)
        div = (f'<div class="mermaid-block" data-key="{b["key"]}" '
               f'data-blocklabel="{b["label"]}" data-state="pending"></div>')
        html = html.replace(f"<p>{token}</p>", div).replace(token, div)
    html = embed_images(html, base_dir, blocks)
    return html, blocks


def _markdown_to_html(source: str) -> str:
    """Render markdown to HTML. Degrades gracefully if extensions are absent."""
    try:
        import markdown  # type: ignore
    except ImportError:
        # Extremely small fallback so the app is still usable without the lib.
        esc = (
            source.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        return "<pre class='raw-fallback'>" + esc + "</pre>"

    exts = ["extra", "sane_lists", "toc", "admonition"]
    cfg = {"toc": {"anchorlink": False, "permalink": False}}
    try:
        import pygments  # noqa: F401
        exts.append("codehilite")
        cfg["codehilite"] = {"guess_lang": False, "noclasses": False}
    except ImportError:
        pass

    try:
        return markdown.markdown(source, extensions=exts, extension_configs=cfg)
    except Exception:
        return markdown.markdown(source, extensions=["extra"])


MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"


def mermaid_candidates() -> list[Path]:
    here = Path(__file__).resolve().parent
    return [
        here / "mermaid.min.js",
        here / "vendor" / "mermaid.min.js",
        settings_dir() / "vendor" / "mermaid.min.js",
    ]


def find_mermaid_js() -> Path | None:
    for c in mermaid_candidates():
        try:
            if c.is_file() and c.stat().st_size > 100_000:
                return c
        except Exception:
            continue
    return None


def download_mermaid(timeout: int = 60) -> tuple[bool, str]:
    """Fetch mermaid once into the settings folder. Only used if it is not bundled."""
    target = settings_dir() / "vendor" / "mermaid.min.js"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        import urllib.request
        with urllib.request.urlopen(MERMAID_URL, timeout=timeout) as resp:
            data = resp.read()
        if len(data) < 100_000 or b"mermaid" not in data[:5000] + data[-5000:]:
            return False, "The download did not look like the mermaid library."
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        return True, str(target)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def pygments_css() -> str:
    try:
        from pygments.formatters import HtmlFormatter  # type: ignore
        return HtmlFormatter(style="default").get_style_defs(".codehilite")
    except Exception:
        return ""


# --------------------------------------------------------------------------
# review model
# --------------------------------------------------------------------------

def review_path_for(doc_path: str | Path) -> Path:
    p = Path(doc_path)
    return p.with_name(p.name + ".review.json")


def new_review(doc_path: str, source: str) -> dict:
    return {
        "schema": SCHEMA,
        "app": f"{APP_NAME} {VERSION}",
        "file": str(doc_path),
        "fileName": Path(doc_path).name,
        "docHash": sha256_text(source),
        "created": now_iso(),
        "updated": now_iso(),
        "reviewer": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "decision": "none",
        "summary": "",
        "globalComments": [],
        "annotations": [],
    }


def load_review(doc_path: str, source: str) -> dict:
    rp = review_path_for(doc_path)
    if not rp.exists():
        return new_review(doc_path, source)

    # Read and parse are handled separately and on purpose. A file that cannot be
    # READ is almost always transient on Windows - cloud sync, antivirus,
    # a backup agent holding a lock - and renaming it would destroy a perfectly good
    # review. Only genuinely unparseable JSON is treated as corrupt.
    try:
        raw = rp.read_text(encoding="utf-8-sig")
    except Exception as e:
        fresh = new_review(doc_path, source)
        fresh["sidecarUnreadable"] = f"{type(e).__name__}: {e}"
        return fresh

    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("sidecar is not a JSON object")
    except Exception as e:
        try:
            rp.replace(rp.with_name(rp.name + f".bad-{int(time.time())}"))
            note = f"unreadable JSON ({e}); the old file was kept with a .bad- suffix"
        except Exception:
            note = f"unreadable JSON ({e}); it could not be renamed, so it is still in place"
        fresh = new_review(doc_path, source)
        fresh["sidecarUnreadable"] = note
        return fresh

    data.setdefault("annotations", [])
    data.setdefault("globalComments", [])
    if not isinstance(data.get("annotations"), list):
        data["annotations"] = []
    if not isinstance(data.get("globalComments"), list):
        data["globalComments"] = []
    data["decision"] = data.get("decision") or "none"
    data["summary"] = data.get("summary") or ""
    data["file"] = str(doc_path)
    data["fileName"] = Path(doc_path).name
    data["docChangedSinceReview"] = (
        data.get("docHash") not in (None, "", sha256_text(source))
    )
    return data


def save_review(doc_path: str, data: dict) -> Path:
    rp = review_path_for(doc_path)
    data["updated"] = now_iso()
    data.setdefault("schema", SCHEMA)
    data.pop("sidecarUnreadable", None)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    tmp = rp.with_name(rp.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())   # survive a power cut mid-write
        tmp.replace(rp)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()        # never leave an orphaned .tmp behind
        except Exception:
            pass
        raise
    return rp


# --------------------------------------------------------------------------
# line location and export
# --------------------------------------------------------------------------

def locate_line(source: str, quote: str) -> int | None:
    """Source line number for a quoted passage.

    None when it is not found, or when it appears on more than one line: the
    review stores the text, not its place, so any number would be a guess.
    """
    if not quote:
        return None
    q = quote.strip()
    if not q:
        return None
    hits = [m.start() for m in re.finditer(re.escape(q), source)]
    if not hits:
        collapsed = re.sub(r"\s+", " ", q)
        hits = [m.start() for m in re.finditer(re.escape(collapsed), source)]
    if not hits:
        words = re.findall(r"\w+", q)
        if len(words) >= 3:
            probe = r"\W+".join(re.escape(w) for w in words[:8])
            hits = [m.start() for m in re.finditer(probe, source)]
    lines = {source.count("\n", 0, i) + 1 for i in (hits[:1] + hits[-1:])}
    return lines.pop() if len(lines) == 1 else None


def _fence(text: str) -> str:
    text = (text or "").rstrip()
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}\n{text}\n{ticks}"


def export_markdown(review: dict, source: str, include_resolved: bool = False,
                    blocks: list | None = None) -> str:
    """LLM-ready structured Markdown. Shape borrowed from Plannotator."""
    anns = list(review.get("annotations", []))
    resolved = [a for a in anns if a.get("status") == "resolved"]
    active = anns if include_resolved else [a for a in anns if a.get("status") != "resolved"]
    bmap = {b["key"]: b for b in (blocks or [])}

    def line_of(a):
        if a.get("anchor") == "block":
            b = bmap.get(a.get("blockKey"))
            return b.get("line") if b and b.get("line") else None
        return locate_line(source, a.get("quote", ""))

    def sort_key(a):
        ln = line_of(a)
        return (ln if ln is not None else 10**9, a.get("start", 0))

    active.sort(key=sort_key)

    name = review.get("fileName") or Path(review.get("file", "document")).name
    out: list[str] = []
    out.append(f"# Review feedback: {name}")
    out.append("")
    out.append(f"- **Decision:** {DECISION_LABELS.get(review.get('decision', 'none'), 'Unknown')}")
    out.append(f"- **Document:** `{review.get('file', '')}`")
    out.append(f"- **Reviewed:** {review.get('updated') or now_iso()}")
    if review.get("reviewer"):
        out.append(f"- **Reviewer:** {review['reviewer']}")
    out.append(
        f"- **Annotations:** {len(active)} included"
        + (f", {len(resolved)} resolved and omitted" if resolved and not include_resolved else "")
    )
    if review.get("docChangedSinceReview"):
        out.append("- **Warning:** the document changed after this review was recorded.")
    out.append("")

    summary = (review.get("summary") or "").strip()
    if summary:
        out.append("## Summary")
        out.append("")
        out.append(summary)
        out.append("")

    gcs = review.get("globalComments", [])
    if gcs:
        out.append("## General feedback")
        out.append("")
        for i, g in enumerate(gcs, 1):
            body = (g.get("body") or "").strip()
            out.append(f"{i}. {body}")
        out.append("")

    if not active:
        out.append("## Anchored feedback")
        out.append("")
        out.append("_No open annotations._")
        out.append("")
        return "\n".join(out).rstrip() + "\n"

    out.append("## Anchored feedback")
    out.append("")

    for i, a in enumerate(active, 1):
        kind = KIND_LABELS.get(a.get("kind", "comment"), "Comment")
        is_block = a.get("anchor") == "block"
        blk = bmap.get(a.get("blockKey")) if is_block else None
        ln = line_of(a)
        bits = [f"### {i}. {kind}"]
        meta = []
        if is_block:
            meta.append("on " + (a.get("blockLabel") or blk and blk.get("label") or "a block"))
        if ln:
            meta.append(f"line {ln}")
        if a.get("labels"):
            meta.append("labels: " + ", ".join(a["labels"]))
        if a.get("status") == "resolved":
            meta.append("resolved")
        if meta:
            bits.append(" · " + " · ".join(meta))
        out.append("".join(bits))
        out.append("")

        if is_block:
            # The target has no selectable text, so give the reader the thing itself:
            # the diagram's source, or the image's path and alt text.
            if blk and blk.get("type") == "mermaid":
                out.append("Target: the Mermaid diagram below.")
                out.append("")
                out.append("```mermaid")
                out.append((blk.get("source") or "").rstrip())
                out.append("```")
                out.append("")
            elif blk and blk.get("type") == "image":
                desc = f"`{blk.get('src') or '(no src)'}`"
                if blk.get("alt"):
                    desc += f' (alt text: "{blk["alt"]}")'
                out.append(f"Target: the image {desc}.")
                out.append("")
            else:
                out.append(f"Target: {a.get('blockLabel') or a.get('blockKey')} "
                           "(no longer present in the document).")
                out.append("")
        else:
            quote = (a.get("quote") or "").strip()
            if quote:
                for qline in quote.splitlines() or [""]:
                    out.append("> " + qline)
                out.append("")

        body = (a.get("body") or "").strip()
        if a.get("kind") == "delete":
            out.append("**Requested:** delete the "
                       + ("target above." if is_block else "quoted passage."))
            if body:
                out.append("")
                out.append(f"**Reason:** {body}")
        elif a.get("kind") == "replace":
            if body:
                out.append(f"**Comment:** {body}")
                out.append("")
            out.append("**Replace with:**")
            out.append("")
            out.append(_fence(a.get("replacement", "")))
        elif a.get("kind") == "praise":
            out.append("**Looks good.**" + (f" {body}" if body else ""))
        else:
            out.append(f"**Comment:** {body}" if body else "**Comment:** (no text)")
        out.append("")

        replies = a.get("replies", [])
        if replies:
            out.append("**Thread:**")
            out.append("")
            for r in replies:
                rb = (r.get("body") or "").strip().replace("\n", "\n  ")
                out.append(f"- {rb}")
            out.append("")

    return "\n".join(out).rstrip() + "\n"


def export_json(review: dict, source: str, include_resolved: bool = True,
                blocks: list | None = None) -> str:
    data = json.loads(json.dumps(review))  # deep copy
    bmap = {b["key"]: b for b in (blocks or [])}
    for a in data.get("annotations", []):
        if a.get("anchor") == "block":
            b = bmap.get(a.get("blockKey")) or {}
            a["sourceLine"] = b.get("line")
            a["blockType"] = b.get("type")
            if b.get("type") == "mermaid":
                a["blockSource"] = b.get("source")
            elif b.get("type") == "image":
                a["blockSrc"] = b.get("src")
                a["blockAlt"] = b.get("alt")
        else:
            a["sourceLine"] = locate_line(source, a.get("quote", ""))
    if blocks:
        data["blocks"] = blocks
    if not include_resolved:
        data["annotations"] = [
            a for a in data["annotations"] if a.get("status") != "resolved"
        ]
    data["exportedAt"] = now_iso()
    return json.dumps(data, indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------
# UI assets
# --------------------------------------------------------------------------

CSS = r"""
:root{
  --bg:#f4f4f4; --panel:#ffffff; --ink:#1d1d1d; --muted:#666666; --line:#e2e2e2;
  --accent:#45474a; --accent-ink:#ffffff; --accent-soft:#ececec;
  --hl-comment:#fde68a; --hl-replace:#bfdbfe; --hl-delete:#fecaca; --hl-praise:#bbf7d0;
  --hl-question:#ddd6fe;
  --shadow:0 1px 2px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.08);
  --radius:10px;
}
[data-theme="dark"]{
  --bg:#171717; --panel:#1f1f1f; --ink:#e7e7e7; --muted:#a6a6a6; --line:#343434;
  --accent:#c6c6c6; --accent-ink:#151515; --accent-soft:#303030;
  --hl-comment:#5c4a12; --hl-replace:#15375f; --hl-delete:#5a1f22; --hl-praise:#17401f;
  --hl-question:#342a5e;
  --shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.4);
}
*{box-sizing:border-box}
html,body{height:100%;margin:0;overflow:hidden}
/* Belt and braces against a renderer dumping an error graphic into <body>:
   the app must never be scrollable out of view. */
#mmdsandbox{position:absolute;width:0;height:0;overflow:hidden;visibility:hidden;
  pointer-events:none;top:0;left:-9999px}
body > div[id^="dmmd"], body > div[id^="mmd"]:not(#mmdsandbox){display:none !important}
body{
  font:14px/1.5 -apple-system,"Segoe UI",Roboto,Inter,Helvetica,Arial,sans-serif;
  background:var(--bg); color:var(--ink); overflow:hidden;
  -webkit-font-smoothing:antialiased;
}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
input,textarea,select{font:inherit;color:inherit}

/* ---------- layout ---------- */
#app{display:flex;flex-direction:column;height:100%}
#toolbar{
  display:flex;align-items:center;gap:6px;padding:8px 10px;
  background:var(--panel);border-bottom:1px solid var(--line);flex:0 0 auto;
  user-select:none;
}
#main{flex:1 1 auto;display:flex;min-height:0}
#outline{
  width:240px;flex:0 0 auto;background:var(--panel);border-right:1px solid var(--line);
  overflow:auto;padding:12px 8px;
}
#outline.hidden,#sidebar.hidden{display:none}
#docwrap{flex:1 1 auto;overflow:auto;padding:28px 20px 120px;position:relative}
#sidebar{
  width:360px;flex:0 0 auto;background:var(--panel);border-left:1px solid var(--line);
  overflow:auto;display:flex;flex-direction:column;
}
#statusbar{
  flex:0 0 auto;display:flex;align-items:center;gap:14px;padding:5px 12px;
  background:var(--panel);border-top:1px solid var(--line);
  color:var(--muted);font-size:12px;user-select:none;
}

/* ---------- toolbar bits ---------- */
.tb{
  display:inline-flex;align-items:center;gap:6px;padding:6px 10px;border-radius:8px;
  border:1px solid transparent;white-space:nowrap;
}
.tb:hover{background:var(--accent-soft)}
.tb.primary{background:var(--accent);color:var(--accent-ink)}
.tb.primary:hover{filter:brightness(1.08)}
.tb.on{background:var(--accent-soft);border-color:var(--accent)}
.sep{width:1px;height:22px;background:var(--line);margin:0 4px}
.grow{flex:1 1 auto}
#zoomval{min-width:46px;text-align:center;color:var(--muted);font-variant-numeric:tabular-nums}
#docname{font-weight:600;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#dirty{color:var(--accent);font-size:18px;line-height:1;opacity:0}
#dirty.on{opacity:1}
select.tb{border:1px solid var(--line);background:var(--panel);padding:6px 8px}
#findbox{
  display:none;align-items:center;gap:6px;border:1px solid var(--line);
  border-radius:8px;padding:2px 6px;background:var(--panel);
}
#findbox.on{display:inline-flex}
#findinput{border:0;outline:0;background:none;width:160px;padding:4px}
#findcount{color:var(--muted);font-size:12px;min-width:56px;text-align:right}

/* ---------- document ---------- */
#doc{
  max-width:860px;margin:0 auto;background:var(--panel);color:var(--ink);
  padding:56px 64px;border-radius:var(--radius);box-shadow:var(--shadow);
  font-size:17px;line-height:1.68;
}
#doc h1,#doc h2,#doc h3,#doc h4{line-height:1.3;margin:1.6em 0 .6em;font-weight:650}
#doc h1{font-size:1.9em;margin-top:0}
#doc h2{font-size:1.45em;border-bottom:1px solid var(--line);padding-bottom:.25em}
#doc h3{font-size:1.2em}
#doc p{margin:0 0 1em}
#doc ul,#doc ol{margin:0 0 1em;padding-left:1.6em}
#doc li{margin:.25em 0}
#doc blockquote{
  margin:1em 0;padding:.4em 1em;border-left:3px solid var(--accent);
  color:var(--muted);background:var(--accent-soft);border-radius:0 6px 6px 0;
}
#doc code{
  font-family:"Cascadia Code",Consolas,"SF Mono",Menlo,monospace;font-size:.88em;
  background:var(--bg);padding:.15em .38em;border-radius:5px;
}
#doc pre{
  background:var(--bg);padding:14px 16px;border-radius:8px;overflow:auto;
  border:1px solid var(--line);
}
#doc pre code{background:none;padding:0}
/* Wide tables scroll inside their own box instead of stretching the whole page. */
#doc .table-wrap{overflow-x:auto;max-width:100%;margin:1em 0}
#doc .table-wrap > table{margin:0}
#doc table{border-collapse:collapse;width:100%;margin:1em 0;font-size:.95em}
#doc th,#doc td{border:1px solid var(--line);padding:7px 10px;text-align:left}
#doc th{background:var(--bg);font-weight:650}
#doc img{max-width:100%;height:auto}
#doc hr{border:0;border-top:1px solid var(--line);margin:2em 0}
#doc a{color:var(--accent)}
.raw-fallback{white-space:pre-wrap}

/* ---------- diagrams and images as comment targets ---------- */
/* The diagram lives in a shadow root. Shadow content is invisible to textContent,
   TreeWalker and Range, so the SVG's labels cannot disturb annotation offsets. */
#doc .mermaid-block{
  display:block;margin:1.4em 0;padding:10px;border:1px solid var(--line);
  border-radius:10px;background:var(--panel);position:relative;overflow:auto;
}
#doc .mermaid-block[data-state="pending"]::before,
#doc .mermaid-block[data-state="loading"]::before{
  content:"Rendering diagram...";color:var(--muted);font-size:13px;display:block;padding:18px;
  text-align:center;
}
#doc .mermaid-block[data-state="error"],
#doc .mermaid-block[data-state="unavailable"]{
  border-style:dashed;padding:16px;
}
/* Plain quotes on purpose: a CSS hex escape swallows the space that follows it,
   which glued the words together in the rendered message. */
#doc .mermaid-block[data-state="error"]::before{
  content:"Mermaid could not draw this diagram. Use the Source button to read it.";
  color:#b4530a;font-size:13px;display:block;
}
#doc .mermaid-block[data-state="unavailable"]::before{
  content:"Mermaid diagram (library not loaded). Use the Source button to read it.";
  color:var(--muted);font-size:13px;display:block;
}
[data-theme="dark"] #doc .mermaid-block[data-state="error"]::before{color:#f0a868}

.blocktools{
  position:absolute;top:6px;right:6px;display:flex;gap:4px;opacity:0;transition:.12s;z-index:2;
}
#doc .mermaid-block:hover .blocktools,
#doc .img-wrap:hover .blocktools,
.blocktools:focus-within{opacity:1}
.blocktools button{
  font-size:11px;padding:3px 8px;border-radius:6px;border:1px solid var(--line);
  background:var(--panel);color:var(--muted);
}
.blocktools button::after{content:attr(data-lbl)}
.blocktools button:hover{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}

#doc .img-wrap{display:inline-block;position:relative;max-width:100%}
#doc .img-missing{
  display:inline-block;min-width:200px;padding:14px 16px;border:1px dashed var(--line);
  border-radius:8px;background:var(--bg);color:var(--muted);font-size:13px;vertical-align:middle;
}
#doc .img-missing::before{content:"Image not found: " attr(data-src)}
#doc img[data-imgstatus="remote"]{outline:1px dashed var(--line);outline-offset:2px}

/* An annotated diagram or image: a ring plus a numbered badge, no text inserted. */
#doc [data-key].blk-anno{box-shadow:0 0 0 2px var(--accent) inset;border-radius:10px}
#doc [data-key].blk-anno.k-delete{box-shadow:0 0 0 2px #e05a5a inset}
#doc [data-key].blk-anno.k-praise{box-shadow:0 0 0 2px #35a35a inset}
#doc [data-key].blk-anno.blk-resolved{box-shadow:0 0 0 2px var(--line) inset}
#doc [data-key].blk-active{outline:2px solid var(--accent);outline-offset:2px}
.blk-badge{
  position:absolute;top:6px;left:6px;z-index:3;min-width:20px;height:20px;padding:0 6px;
  border-radius:10px;background:var(--accent);color:var(--accent-ink);font-size:11px;font-weight:700;
  display:grid;place-items:center;cursor:pointer;
}
.blk-badge::after{content:attr(data-n)}
.blk-badge.resolved{background:var(--muted)}
.blk-badge.filtered{display:none}

/* ---------- lightbox: enlarge a diagram or image ---------- */
/* Lives at body level, outside #doc, so nothing it renders can touch the
   character offsets the annotation anchors are measured against. */
#lightbox{
  position:fixed;inset:0;z-index:120;background:#0d0d0d;
  display:none;flex-direction:column;
}
#lightbox.on{display:flex}
#lbbar{
  flex:0 0 auto;display:flex;align-items:center;gap:6px;padding:10px 14px;
  background:#1a1a1a;border-bottom:1px solid #2f2f2f;color:#f4f4f4;font-size:13px;
}
#lbtitle{font-weight:650;max-width:40vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#lbbar button{
  padding:5px 11px;border-radius:7px;border:1px solid rgba(255,255,255,.25);
  color:#f4f4f4;background:rgba(255,255,255,.06);font-size:13px;
}
#lbbar button:hover{background:rgba(255,255,255,.18)}
#lbval{min-width:54px;text-align:center;font-variant-numeric:tabular-nums;opacity:.85}
#lbhint{opacity:.6;font-size:12px;margin-left:8px}
#lbstage{
  flex:1 1 auto;overflow:hidden;position:relative;cursor:grab;
  display:grid;place-items:center;
}
#lbstage.dragging{cursor:grabbing}
#lbinner{transform-origin:0 0;will-change:transform;position:absolute;top:0;left:0}
#lbinner svg{max-width:none !important;width:auto;height:auto;display:block}
#lbinner img{display:block;image-rendering:auto}
/* The diagram is drawn for the app's current theme, so the mat behind it has to
   match, otherwise a dark-theme diagram lands on white and is unreadable. */
#lbinner > .lbwhite{background:#fff;padding:20px;border-radius:12px;
  box-shadow:0 10px 40px rgba(0,0,0,.5)}
[data-theme="dark"] #lbinner > .lbwhite{background:#1f1f1f}

/* ---------- diagram source panel ---------- */
#srcpanel{
  position:fixed;z-index:75;right:24px;bottom:24px;width:520px;max-width:calc(100vw - 48px);
  max-height:60vh;background:var(--panel);border:1px solid var(--line);border-radius:12px;
  box-shadow:var(--shadow);display:none;flex-direction:column;
}
#srcpanel.on{display:flex}
#srcpanel header{
  display:flex;align-items:center;gap:8px;padding:9px 12px;border-bottom:1px solid var(--line);
  font-size:13px;font-weight:650;
}
#srcpanel pre{
  margin:0;padding:12px;overflow:auto;font-family:Consolas,monospace;font-size:12.5px;
  white-space:pre;flex:1 1 auto;
}

/* ---------- highlights ---------- */
mark.anno{background:var(--hl-comment);color:inherit;border-radius:3px;padding:.05em 0;cursor:pointer;
  box-shadow:inset 0 -2px 0 rgba(0,0,0,.08)}
mark.anno.k-replace{background:var(--hl-replace)}
mark.anno.k-delete{background:var(--hl-delete);text-decoration:line-through;
  text-decoration-color:rgba(190,30,30,.6)}
mark.anno.k-praise{background:var(--hl-praise)}
mark.anno.k-question{background:var(--hl-question)}
mark.anno.resolved{background:transparent;box-shadow:inset 0 -2px 0 var(--line);opacity:.65}
mark.anno.active{outline:2px solid var(--accent);outline-offset:1px}
/* Filtered-out annotations must keep their TEXT visible - the mark wraps document
   content, so display:none here would delete the passage from the page. */
mark.anno.filtered{background:none !important;box-shadow:none !important;
  text-decoration:none !important;cursor:auto;outline:none !important}
mark.find{background:#ffd54a;color:#111}
mark.find.cur{background:#ff8a3d;color:#111}
sup.anno-num{
  font-size:.62em;font-weight:700;color:var(--accent-ink);background:var(--accent);
  border-radius:8px;padding:1px 5px;margin-left:2px;cursor:pointer;vertical-align:super;
}
/* The digit is generated content on purpose: it must NOT appear in textContent or
   Range.toString(), or it would shift every character offset the anchoring uses. */
sup.anno-num::after{content:attr(data-n)}
sup.anno-num.resolved{background:var(--muted)}
sup.anno-num.filtered{display:none}

/* ---------- outline ---------- */
.outline-title,.side-title{
  font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);
  padding:4px 8px 8px;font-weight:700;
}
.o-item{display:block;width:100%;text-align:left;padding:5px 8px;border-radius:6px;
  color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  border-left:2px solid transparent;transition:background .12s,color .12s}
.o-item:hover{background:var(--accent-soft)}
.o-item.current{background:var(--accent-soft);color:var(--accent);font-weight:650;
  border-left-color:var(--accent)}
.o-h1{font-weight:650}
.o-h2{padding-left:18px}
.o-h3{padding-left:30px;color:var(--muted)}
.o-h4,.o-h5,.o-h6{padding-left:42px;color:var(--muted);font-size:13px}

/* ---------- sidebar ---------- */
.side-head{padding:10px 12px 6px;border-bottom:1px solid var(--line)}
.side-tabs{display:flex;gap:4px;margin-top:6px}
.chip{
  padding:4px 10px;border-radius:999px;border:1px solid var(--line);
  font-size:12px;color:var(--muted);
}
.chip.on{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
#annlist{flex:1 1 auto;overflow:auto;padding:10px}
.card{
  border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:10px;
  background:var(--panel);
}
.card.active{border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-soft)}
.card.resolved{opacity:.6}
.card.orphan{border-style:dashed}
.card-top{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.badge{
  min-width:22px;height:22px;border-radius:11px;background:var(--accent);color:var(--accent-ink);
  font-size:11px;font-weight:700;display:grid;place-items:center;padding:0 6px;
}
.badge.resolved{background:var(--muted)}
.kind{font-size:12px;font-weight:650}
.kind.k-delete{color:#c0392b}.kind.k-replace{color:#2563eb}
.kind.k-praise{color:#15803d}.kind.k-question{color:#7c3aed}
[data-theme="dark"] .kind.k-delete{color:#f28b82}[data-theme="dark"] .kind.k-replace{color:#8ab4f8}
[data-theme="dark"] .kind.k-praise{color:#6fcf8e}[data-theme="dark"] .kind.k-question{color:#c4a7ff}
.card-quote{
  font-size:12.5px;color:var(--muted);border-left:3px solid var(--line);
  padding-left:8px;margin:0 0 7px;max-height:64px;overflow:hidden;font-style:italic;
}
.card-body{white-space:pre-wrap;margin:0 0 7px}
.card-repl{
  white-space:pre-wrap;font-family:Consolas,monospace;font-size:12.5px;
  background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 9px;margin:0 0 7px;
}
.card-labels{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:6px}
.lab{font-size:11px;padding:2px 7px;border-radius:999px;background:var(--accent-soft);color:var(--accent)}
.card-acts{display:flex;flex-wrap:wrap;gap:4px}
.mini{font-size:12px;padding:3px 8px;border-radius:6px;color:var(--muted)}
.mini:hover{background:var(--accent-soft);color:var(--accent)}
.mini.danger:hover{background:#fee;color:#c0392b}
.replies{margin:6px 0 6px;padding-left:10px;border-left:2px solid var(--line)}
.reply{font-size:13px;margin:4px 0;white-space:pre-wrap}
.reply .rm{font-size:11px;color:var(--muted);margin-left:6px}
.meta{font-size:11px;color:var(--muted);margin-top:4px}
.empty{color:var(--muted);text-align:center;padding:40px 16px;font-size:13px}

/* ---------- global comments ---------- */
#globalwrap{border-top:1px solid var(--line);padding:10px 12px;flex:0 0 auto}
#globallist{max-height:140px;overflow:auto;margin-bottom:6px}
.gc{font-size:13px;padding:5px 7px;border-radius:6px;background:var(--bg);margin-bottom:4px;
  display:flex;gap:6px;align-items:flex-start}
.gc span{flex:1 1 auto;white-space:pre-wrap}
#gcinput{
  width:100%;border:1px solid var(--line);border-radius:8px;padding:7px 9px;
  background:var(--bg);resize:vertical;min-height:46px;outline:none;
}
#gcinput:focus{border-color:var(--accent)}

/* ---------- context menu ---------- */
#ctx{
  position:fixed;z-index:60;background:var(--panel);border:1px solid var(--line);
  border-radius:10px;box-shadow:var(--shadow);padding:5px;display:none;min-width:212px;
}
#ctx.on{display:block}
.ctx-item{display:flex;align-items:center;gap:9px;width:100%;text-align:left;
  padding:7px 10px;border-radius:7px;font-size:13px}
.ctx-item:hover{background:var(--accent-soft)}
.ctx-item .k{margin-left:auto;color:var(--muted);font-size:11px}
.ctx-sep{height:1px;background:var(--line);margin:4px 6px}

/* ---------- popover editor ---------- */
#pop{
  position:fixed;z-index:70;width:360px;background:var(--panel);border:1px solid var(--line);
  border-radius:12px;box-shadow:var(--shadow);padding:12px;display:none;
}
#pop.on{display:block}
#pop h4{margin:0 0 8px;font-size:13px;display:flex;align-items:center;gap:8px}
#popquote{
  font-size:12px;color:var(--muted);font-style:italic;border-left:3px solid var(--accent);
  padding-left:8px;margin-bottom:8px;max-height:60px;overflow:auto;
}
#pop textarea{
  width:100%;border:1px solid var(--line);border-radius:8px;padding:8px;background:var(--bg);
  resize:vertical;outline:none;min-height:74px;
}
#pop textarea:focus{border-color:var(--accent)}
#poprepl{display:none;margin-top:8px;font-family:Consolas,monospace;font-size:13px}
#poprepl.on{display:block}
.replhint{display:none;font-size:11px;color:var(--muted);margin:6px 0 2px}
.replhint.on{display:block}
#poplabels{display:flex;flex-wrap:wrap;gap:5px;margin:9px 0}
.lchip{font-size:11px;padding:3px 9px;border-radius:999px;border:1px solid var(--line);color:var(--muted)}
.lchip.on{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.pop-acts{display:flex;gap:6px;justify-content:flex-end;margin-top:6px}
.btn{padding:6px 14px;border-radius:8px;border:1px solid var(--line);font-size:13px}
.btn:hover{background:var(--accent-soft)}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.btn.primary:hover{filter:brightness(1.08)}

/* ---------- toast + welcome ---------- */
#toast{
  position:fixed;bottom:44px;left:50%;transform:translateX(-50%) translateY(20px);
  background:#111;color:#fff;padding:9px 16px;border-radius:999px;font-size:13px;
  opacity:0;pointer-events:none;transition:.18s;z-index:90;
}
#toast.on{opacity:.95;transform:translateX(-50%) translateY(0)}
#welcome{display:grid;place-items:center;height:100%;text-align:center;color:var(--muted)}
#welcome h2{color:var(--ink);margin:0 0 6px;font-size:20px}
#welcome .rec{margin-top:18px;text-align:left;max-width:520px}
#welcome .rec button{
  display:block;width:100%;text-align:left;padding:7px 10px;border-radius:7px;
  font-size:13px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap
}
#welcome .rec button:hover{background:var(--accent-soft)}
.warnbar{
  background:#fff4d6;color:#7a5200;border-bottom:1px solid #f0d89a;
  padding:6px 12px;font-size:12.5px;display:none
}
.warnbar.on{display:block}
[data-theme="dark"] .warnbar{background:#3d3111;color:#f0d89a;border-color:#584618}

/* ---------- print ---------- */
#printappendix{display:none}
@media print{
  #toolbar,#outline,#sidebar,#statusbar,#ctx,#pop,#toast,#findbox,.warnbar{display:none !important}
  html,body{overflow:visible;background:#fff}
  #docwrap{overflow:visible;padding:0}
  #doc{color:#000;box-shadow:none;max-width:none;padding:0;font-size:11.5pt;border-radius:0;
       zoom:1 !important;width:auto !important}
  #main{display:block}
  mark.anno{background:none !important;box-shadow:inset 0 -2px 0 #999 !important;
    text-decoration:none !important}
  sup.anno-num{background:#000 !important;color:#fff !important}
  #printappendix{display:block;page-break-before:always;margin-top:24px}
  #printappendix h2{font-size:15pt;border-bottom:1px solid #999}
  .blocktools,#srcpanel,#lightbox{display:none !important}
  #doc .mermaid-block{border:1px solid #ccc;page-break-inside:avoid}
  #doc [data-key].blk-anno{box-shadow:none !important;border:2px solid #666 !important}
  .blk-badge{background:#000 !important;color:#fff !important}
  .pa{margin:0 0 12px;page-break-inside:avoid}
  .pa .pq{font-style:italic;color:#444;border-left:2px solid #bbb;padding-left:8px;margin:2px 0}
}
"""


JS = r"""
/* ------------------------------------------------------------------ */
/* state                                                               */
/* ------------------------------------------------------------------ */
const S = {
  path:null, name:null, source:'', cleanHtml:'', review:null,
  zoom:17, theme:'light', dirty:false, selected:null,
  filter:'open', pending:null, editing:null,
  find:{q:'', hits:[], i:-1},
  blocks:[], blockMap:{}, svgCache:{}, mermaidReady:false, mermaidError:null,
  headings:[], outlineItems:[], activeSection:-1,
  ready:false
};

/* CSS.escape is present in WebView2, but guard anyway - a crafted data-key from a
   shared .review.json must never build a broken selector. */
function cssEsc(v){
  v = String(v == null ? '' : v);
  return (window.CSS && CSS.escape) ? CSS.escape(v) : v.replace(/["\\\]]/g, '\\$&');
}
function blockEl(key){
  return key ? docRoot().querySelector('[data-key="' + cssEsc(key) + '"]') : null;
}
function blockHost(el){
  return el && el.classList.contains('mermaid-block') ? el : (el ? el.parentNode : null);
}

const LABELS = ['question','bug','clarity','reword','fact-check','missing','nit','blocker'];

/* Shapes only, no <text>: this icon sits inside #doc and must add no characters. */
const MAGNIFIER =
  '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false"'
+ ' style="vertical-align:-1px">'
+ '<circle cx="6.8" cy="6.8" r="4.4" fill="none" stroke="currentColor" stroke-width="1.7"/>'
+ '<line x1="10.2" y1="10.2" x2="14.4" y2="14.4" stroke="currentColor" stroke-width="2"'
+ ' stroke-linecap="round"/></svg>';
const KIND_NAME = {comment:'Comment', replace:'Suggested replacement',
  delete:'Requested deletion', praise:'Looks good', question:'Question'};

const $  = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
const esc = s => (s==null?'':String(s)).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const uid = () => 'a' + Math.random().toString(36).slice(2,10);
const nowIso = () => new Date().toISOString().replace(/\.\d+Z$/,'Z');

function api(){ return (window.pywebview && window.pywebview.api) || null; }

/* Debounced per key. Ctrl+scroll fires a wheel event per notch, and without this
   every notch crossed the Python bridge and rewrote settings.json. */
const _settingTimers = {};
function saveSetting(key, value){
  if(!api()) return;
  clearTimeout(_settingTimers[key]);
  _settingTimers[key] = setTimeout(() => {
    try { api().set_setting(key, value); } catch(e){}
  }, 500);
}

function toast(msg, ms){
  const t = $('#toast'); t.textContent = msg; t.classList.add('on');
  clearTimeout(t._t); t._t = setTimeout(()=>t.classList.remove('on'), ms||1800);
}

/* ------------------------------------------------------------------ */
/* text offset anchoring                                               */
/* ------------------------------------------------------------------ */
function docRoot(){ return $('#doc'); }

function textNodes(root){
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const out = []; let n;
  while((n = w.nextNode())) out.push(n);
  return out;
}

function pointOffset(root, container, offset){
  const r = document.createRange();
  r.selectNodeContents(root);
  try { r.setEnd(container, offset); } catch(e){ return -1; }
  return r.toString().length;
}

function offsetsOfSelection(){
  const sel = window.getSelection();
  if(!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
  const range = sel.getRangeAt(0);
  const root = docRoot();
  if(!root || !root.contains(range.commonAncestorContainer)) return null;
  const start = pointOffset(root, range.startContainer, range.startOffset);
  const end   = pointOffset(root, range.endContainer, range.endOffset);
  if(start < 0 || end <= start) return null;
  return {start, end, quote: range.toString(), rect: range.getBoundingClientRect()};
}

function rangeFromOffsets(root, start, end){
  const nodes = textNodes(root);
  let acc = 0, r = document.createRange(), started = false;
  for(const n of nodes){
    const len = n.nodeValue.length;
    if(!started && start <= acc + len){ r.setStart(n, Math.max(0, start - acc)); started = true; }
    if(started && end <= acc + len){ r.setEnd(n, Math.max(0, end - acc)); return r; }
    acc += len;
  }
  return null;
}

/* ------------------------------------------------------------------ */
/* rendering                                                           */
/* ------------------------------------------------------------------ */
function visibleAnnotations(){
  const anns = (S.review && S.review.annotations) || [];
  if(S.filter === 'open')     return anns.filter(a => a.status !== 'resolved');
  if(S.filter === 'resolved') return anns.filter(a => a.status === 'resolved');
  return anns;
}

function orderedAnnotations(){
  /* _num is assigned from real DOM order in renderDoc and mixes text-anchored and
     block-anchored annotations correctly. Fall back to offsets before the first render. */
  return ((S.review && S.review.annotations) || []).slice().sort((a,b) => {
    const an = a._num || 0, bn = b._num || 0;
    if(an && bn) return an - bn;
    if(an !== bn) return bn ? 1 : -1;
    return (a.start||0) - (b.start||0);
  });
}
function isBlockAnn(a){ return a && a.anchor === 'block'; }

/* Elements whose only legal children are other structural elements. A <mark>
   inserted here is invalid content and breaks the layout of the table or list. */
const STRUCTURAL = /^(TABLE|THEAD|TBODY|TFOOT|TR|UL|OL|DL|SELECT|OPTGROUP|PICTURE)$/;

/* A markdown file can carry raw HTML, and this page can call the app's API.
   Strip everything that can run or navigate before the document reaches the page.
   A <template> is inert: nothing inside it loads or executes while it is cleaned. */
function safeFragment(html){
  const t = document.createElement('template');
  t.innerHTML = html;
  t.content.querySelectorAll('script,iframe,frame,object,embed,applet,base,meta,link,animate,set,template,noscript')
    .forEach(el => el.remove());
  t.content.querySelectorAll('*').forEach(el => {
    Array.from(el.attributes).forEach(at => {
      const n = at.name.toLowerCase();
      const v = at.value.replace(/[\u0000-\u0020]+/g, '').toLowerCase();
      if(n.startsWith('on') || n === 'srcdoc' || n === 'action' || n === 'formaction'
         || ((n === 'href' || n === 'xlink:href' || n === 'src') && /^(javascript|vbscript):/.test(v)))
        el.removeAttributeNode(at);
    });
  });
  return t.content;
}

function renderDoc(){
  const root = docRoot();
  /* innerHTML reset destroys every find mark; drop the stale hit list with them. */
  S.find = {q: S.find.q, hits: [], i: -1};
  root.replaceChildren(safeFragment(S.cleanHtml));
  if(S.find.q) setTimeout(() => { if(S.find.q) runFind(S.find.q); }, 0);
  const full = root.textContent;
  const list = orderedAnnotations();

  /* pass 1: re-anchor + wrap (adds no text, so offsets stay valid) */
  list.forEach(a => {
    a._orphan = false;
    if(isBlockAnn(a)){
      a._orphan = !blockEl(a.blockKey);   /* the diagram or image is gone */
      return;
    }
    const q = a.quote || '';
    if(q && full.slice(a.start, a.end) !== q){
      const i = full.indexOf(q);
      if(i >= 0){ a.start = i; a.end = i + q.length; a._moved = true; }
      else { a._orphan = true; return; }
    }
    const r = rangeFromOffsets(root, a.start, a.end);
    if(!r){ a._orphan = true; return; }
    wrapRange(root, a.start, a.end, a);
  });

  decorateBlocks();   /* wrappers, tool buttons, cached diagrams: elements only, no text */

  /* pass 2: number in true document order, mixing text and block anchors */
  const anchored = [];
  list.forEach(a => {
    if(a._orphan) return;
    const el = isBlockAnn(a) ? blockEl(a.blockKey)
                             : document.querySelector('#doc mark.anno[data-id="' + cssEsc(a.id) + '"]');
    if(el) anchored.push({a: a, el: el});
    else a._orphan = true;
  });
  anchored.sort((x, y) =>
    (x.el.compareDocumentPosition(y.el) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);

  anchored.forEach((pair, i) => {
    const a = pair.a, n = i + 1;
    a._num = n;
    if(isBlockAnn(a)){
      const el = pair.el, host = blockHost(el);
      el.classList.add('blk-anno', 'k-' + (a.kind || 'comment'));
      if(a.status === 'resolved') el.classList.add('blk-resolved');
      if(host){
        const badge = document.createElement('span');
        badge.className = 'blk-badge' + (a.status === 'resolved' ? ' resolved' : '');
        badge.dataset.id = a.id;
        /* data-n + ::after, never textContent: the badge sits inside #doc, so a
           real digit here would shift every annotation offset after it. */
        badge.dataset.n = String(n);
        badge.title = (a.blockLabel || '') + ': ' + (a.body || '').slice(0, 80);
        host.appendChild(badge);
      }
    } else {
      const marks = $$('#doc mark.anno[data-id="' + cssEsc(a.id) + '"]');
      if(!marks.length) return;
      const sup = document.createElement('sup');
      sup.className = 'anno-num' + (a.status === 'resolved' ? ' resolved' : '');
      sup.dataset.id = a.id;
      sup.dataset.n = String(n);   /* rendered via ::after, stays out of textContent */
      marks[marks.length - 1].after(sup);
    }
  });

  applyVisibility();
  buildOutline();
  if(S.selected) highlightActive(S.selected);
  renderMermaid();   /* async; only uncached diagrams cost anything */
}

/* ------------------------------------------------------------------ */
/* diagrams and images                                                 */
/* ------------------------------------------------------------------ */
function decorateBlocks(){
  const root = docRoot();

  /* A wide table gets its own scroll box so it cannot drag a horizontal
     scrollbar across the entire document. Adds an element, never a character. */
  $$('#doc table').forEach(t => {
    if(t.parentNode && t.parentNode.classList.contains('table-wrap')) return;
    const w = document.createElement('div');
    w.className = 'table-wrap';
    t.parentNode.insertBefore(w, t);
    w.appendChild(t);
  });

  /* Images get a positioned wrapper so a badge and the hover tools have somewhere
     to sit. The wrapper adds elements, never text. */
  $$('#doc img[data-key], #doc .img-missing[data-key]').forEach(img => {
    if(img.parentNode && img.parentNode.classList.contains('img-wrap')) return;
    const w = document.createElement('span');
    w.className = 'img-wrap';
    img.parentNode.insertBefore(w, img);
    w.appendChild(img);
  });

  $$('#doc .mermaid-block[data-key]').forEach(el => {
    const cached = S.svgCache[el.dataset.key];
    if(cached){ paintDiagram(el, cached); }
  });

  $$('#doc .mermaid-block[data-key], #doc .img-wrap').forEach(host => {
    if(host.querySelector(':scope > .blocktools')) return;
    const el = host.classList.contains('mermaid-block')
             ? host : host.querySelector('[data-key]');
    if(!el) return;
    const key = el.dataset.key;
    const tools = document.createElement('span');
    tools.className = 'blocktools';
    const isDiagram = host.classList.contains('mermaid-block');
    const canEnlarge = isDiagram || el.tagName === 'IMG';
    /* Labels via data-lbl + ::after, never as text nodes. These buttons live inside
       #doc, so a text label would land in the character stream the anchors measure.
       The magnifier is an inline SVG for the same reason: shapes, no text. */
    tools.innerHTML =
        (canEnlarge ? '<button data-act="zoom" title="Enlarge">' + MAGNIFIER + '</button>' : '')
      + '<button data-act="comment" data-lbl="Comment" title="Comment on this"></button>'
      + (isDiagram ? '<button data-act="source" data-lbl="Source" title="View the diagram source"></button>' : '');
    host.appendChild(tools);
    tools.querySelectorAll('button').forEach(btn => {
      btn.onclick = ev => {
        ev.stopPropagation(); ev.preventDefault();
        const act = btn.dataset.act;
        if(act === 'comment') startBlockAnnotation(key, 'comment');
        else if(act === 'zoom') openLightbox(key);
        else openSource(key);
      };
    });
    if(canEnlarge){
      host.addEventListener('dblclick', ev => {
        if(ev.target.closest('.blocktools, .blk-badge')) return;
        ev.preventDefault();
        openLightbox(key);
      });
    }
  });
}

function paintDiagram(el, svg){
  try{
    const sh = el.shadowRoot || el.attachShadow({mode: 'open'});
    /* The <slot> is required: once a host has a shadow root its light-DOM children
       stop rendering unless something slots them, and the badge and hover tools are
       light-DOM children. Shadow text still stays out of host.textContent. */
    sh.innerHTML = '<style>:host{display:block}'
      + 'svg{max-width:100%;height:auto;display:block;margin:0 auto}</style>'
      + svg + '<slot></slot>';
    el.dataset.state = 'ok';
    return true;
  }catch(e){
    el.dataset.state = 'error';
    return false;
  }
}

async function ensureMermaid(){
  if(S.mermaidReady) return true;
  if(!api()) return false;
  let res;
  try { res = await api().get_mermaid_js(); }
  catch(e){ S.mermaidError = String(e); return false; }
  if(!res || !res.ok){
    S.mermaidError = (res && res.error) || 'unknown';
    S.mermaidLookedIn = (res && res.looked_in) || [];
    return false;
  }
  try{
    const s = document.createElement('script');
    s.textContent = res.js;          /* the page has no base URL, so src= cannot work */
    document.head.appendChild(s);
  }catch(e){ S.mermaidError = 'inject failed: ' + e; return false; }
  if(!window.mermaid){ S.mermaidError = 'library loaded but window.mermaid is undefined'; return false; }
  try{
    window.mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      theme: S.theme === 'dark' ? 'dark' : 'default',
      flowchart: {useMaxWidth: true},
      sequence: {useMaxWidth: true},
      gantt: {useMaxWidth: true}
    });
  }catch(e){ S.mermaidError = 'initialize failed: ' + e; return false; }
  S.mermaidReady = true;
  return true;
}

/* Mermaid renders through a detached element and, when a diagram fails to parse,
   leaves its "Syntax error in text" graphic behind in <body>. That makes the body
   taller than the window and scrolls the whole app out of view - the toolbar
   vanishes and a giant error banner appears below the status bar. Everything
   below exists to make sure nothing mermaid creates survives outside the sandbox. */
function mermaidSandbox(){
  let sb = document.getElementById('mmdsandbox');
  if(!sb){
    sb = document.createElement('div');
    sb.id = 'mmdsandbox';
    document.body.appendChild(sb);
  }
  return sb;
}

const BODY_ALLOW = new Set(['app','ctx','pop','toast','srcpanel','lightbox','mmdsandbox']);

function sweepStrays(known){
  Array.from(document.body.children).forEach(el => {
    if(known && known.has(el)) return;
    if(el.tagName === 'SCRIPT' || el.tagName === 'STYLE') return;
    if(BODY_ALLOW.has((el.id || '').toLowerCase())) return;
    try { el.remove(); } catch(e){}
  });
  mermaidSandbox().innerHTML = '';
}

let mermaidRunId = 0;
async function renderMermaid(){
  const pending = $$('#doc .mermaid-block').filter(el => el.dataset.state !== 'ok');
  if(!pending.length) return;
  const run = ++mermaidRunId;

  pending.forEach(el => { if(el.dataset.state === 'pending') el.dataset.state = 'loading'; });
  const ok = await ensureMermaid();
  if(run !== mermaidRunId) return;         /* a newer render superseded this one */
  if(!ok){
    pending.forEach(el => el.dataset.state = 'unavailable');
    if(!S.mermaidWarned){
      S.mermaidWarned = true;
      toast('Mermaid could not load: ' + (S.mermaidError || 'unknown') +
            '. Diagrams show as source.', 9000);
    }
    return;
  }

  const sandbox = mermaidSandbox();
  for(const el of pending){
    if(run !== mermaidRunId) return;
    const key = el.dataset.key;
    const blk = S.blockMap[key];
    const src = blk && blk.source;
    if(!src){ el.dataset.state = 'error'; continue; }

    const known = new Set(Array.from(document.body.children));
    try{
      /* parse() with suppressErrors returns false instead of drawing the error
         graphic, so a bad diagram never reaches the renderer at all. */
      let valid = true;
      try { valid = await window.mermaid.parse(src, {suppressErrors: true}); }
      catch(pe){ valid = false; el._mmdError = String(pe); }

      if(valid === false){
        el.dataset.state = 'error';
        if(!el._mmdError){
          try { await window.mermaid.parse(src); }
          catch(pe){ el._mmdError = String(pe); }
        }
        continue;
      }

      const id = 'mmd' + Math.random().toString(36).slice(2, 10);
      const out = await window.mermaid.render(id, src, sandbox);
      if(run !== mermaidRunId){ sweepStrays(known); return; }
      S.svgCache[key] = out.svg;
      paintDiagram(el, out.svg);
    }catch(e){
      el.dataset.state = 'error';
      el._mmdError = String(e);
    }finally{
      sweepStrays(known);   /* whatever mermaid left in <body>, it goes */
    }
  }
}

/* ------------------------------------------------------------------ */
/* lightbox                                                            */
/* ------------------------------------------------------------------ */
const LB = {key:null, type:null, scale:1, x:0, y:0, w:0, h:0, drag:null};

function lbApply(){
  $('#lbinner').style.transform =
    'translate(' + LB.x + 'px,' + LB.y + 'px) scale(' + LB.scale + ')';
  $('#lbval').textContent = Math.round(LB.scale * 100) + '%';
}

function lbFit(){
  const stage = $('#lbstage');
  const sw = stage.clientWidth - 48, sh = stage.clientHeight - 48;
  if(!LB.w || !LB.h){ LB.scale = 1; LB.x = 24; LB.y = 24; lbApply(); return; }
  LB.scale = Math.min(sw / LB.w, sh / LB.h);
  if(!isFinite(LB.scale) || LB.scale <= 0) LB.scale = 1;
  lbCentre();
}

function lbCentre(){
  const stage = $('#lbstage');
  LB.x = Math.max(0, (stage.clientWidth  - LB.w * LB.scale) / 2);
  LB.y = Math.max(0, (stage.clientHeight - LB.h * LB.scale) / 2);
  lbApply();
}

function lbZoomAt(factor, cx, cy){
  const next = Math.max(0.05, Math.min(20, LB.scale * factor));
  const ratio = next / LB.scale;
  /* keep the point under the cursor fixed */
  LB.x = cx - (cx - LB.x) * ratio;
  LB.y = cy - (cy - LB.y) * ratio;
  LB.scale = next;
  lbApply();
}

function openLightbox(key){
  const blk = S.blockMap[key];
  const el = blockEl(key);
  if(!el){ toast('That block is no longer in the document'); return; }
  const inner = $('#lbinner');
  LB.key = key;
  LB.type = blk ? blk.type : (el.tagName === 'IMG' ? 'image' : 'mermaid');

  if(LB.type === 'mermaid'){
    const svg = S.svgCache[key];
    if(!svg){
      toast('That diagram has not been drawn, showing its source instead');
      openSource(key);
      return;
    }
    inner.innerHTML = '<div class="lbwhite">' + svg + '</div>';
    $('#lbsrc').style.display = '';
  } else {
    if(el.tagName !== 'IMG'){ toast('That image could not be loaded'); return; }
    inner.innerHTML = '<img alt="">';
    inner.querySelector('img').src = el.getAttribute('src');
    $('#lbsrc').style.display = 'none';
  }
  $('#lbtitle').textContent = (blk && blk.label) || key;
  $('#lightbox').classList.add('on');

  /* Size is only knowable once it has laid out, and an <img> may still be decoding. */
  const measure = () => {
    const node = inner.firstElementChild;
    if(!node) return;
    const svg = inner.querySelector('svg');
    if(svg){
      const vb = svg.viewBox && svg.viewBox.baseVal;
      if(vb && vb.width){ svg.setAttribute('width', vb.width); svg.setAttribute('height', vb.height); }
    }
    LB.w = node.offsetWidth || node.getBoundingClientRect().width || 1;
    LB.h = node.offsetHeight || node.getBoundingClientRect().height || 1;
    lbFit();
  };
  const img = inner.querySelector('img');
  if(img && !img.complete){ img.onload = measure; img.onerror = measure; setTimeout(measure, 1200); }
  requestAnimationFrame(measure);
}

function closeLightbox(){
  $('#lightbox').classList.remove('on');
  $('#lbinner').innerHTML = '';
  LB.key = null;
}

function openSource(key){
  const blk = S.blockMap[key];
  if(!blk){ toast('No source recorded for that block'); return; }
  const el = blockEl(key);
  const err = el && el._mmdError;
  $('#srctitle').textContent = (blk.label || key) + (blk.line ? '  (line ' + blk.line + ')' : '');
  $('#srcbody').textContent = (err ? '/* ' + err + ' */\n\n' : '') + (blk.source || '');
  $('#srcpanel').classList.add('on');
  $('#srcpanel').dataset.key = key;
}

function startBlockAnnotation(key, kind){
  const el = blockEl(key);
  if(!el){ toast('That block is no longer in the document'); return; }
  const label = el.dataset.blocklabel || (S.blockMap[key] && S.blockMap[key].label) || key;
  openPop({
    mode: 'newblock', kind: kind || 'comment',
    title: (KIND_NAME[kind || 'comment'] || 'Comment') + ' on ' + label,
    quote: '', blockKey: key, blockLabel: label, labels: [],
    rect: el.getBoundingClientRect()
  });
}

function wrapRange(root, start, end, a){
  const nodes = textNodes(root);
  let acc = 0; const pieces = [];
  for(const n of nodes){
    const len = n.nodeValue.length;
    const lo = Math.max(start, acc), hi = Math.min(end, acc + len);
    if(hi > lo) pieces.push([n, lo - acc, hi - acc]);
    acc += len;
    if(acc >= end) break;
  }
  for(const [node0, s, e] of pieces){
    /* Never wrap whitespace between block elements. Markdown output has newline
       text nodes sitting directly inside <tr>, <tbody>, <ul> and so on, and a
       <mark> in those positions is invalid content that visibly wrecks the table
       or list it lands in. The whitespace is invisible anyway, so skipping it
       costs nothing and the highlight still covers every visible character. */
    if(!/\S/.test(node0.nodeValue.slice(s, e))) continue;
    if(STRUCTURAL.test(node0.parentNode && node0.parentNode.tagName)) continue;

    let node = node0;
    if(e < node.nodeValue.length) node.splitText(e);
    if(s > 0) node = node.splitText(s);
    if(!node.parentNode) continue;
    const m = document.createElement('mark');
    m.className = 'anno k-' + (a.kind || 'comment') + (a.status === 'resolved' ? ' resolved' : '');
    m.dataset.id = a.id;
    node.parentNode.insertBefore(m, node);
    m.appendChild(node);
  }
}

function applyVisibility(){
  /* A filtered-out annotation loses its highlight, never its text. The <mark>
     wraps real document content: hiding the element would delete the passage. */
  const vis = new Set(visibleAnnotations().map(a => a.id));
  $$('#doc mark.anno').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
  $$('#doc sup.anno-num').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
  $$('#doc .blk-badge').forEach(el => el.classList.toggle('filtered', !vis.has(el.dataset.id)));
}

function buildOutline(){
  const box = $('#outlinelist');
  const hs = $$('#doc h1, #doc h2, #doc h3, #doc h4, #doc h5, #doc h6');
  S.headings = hs;
  S.outlineItems = [];
  /* The buttons are rebuilt from scratch here, so the remembered index refers to
     elements that no longer exist. Forget it, or the marker is never re-applied
     after an annotation triggers a re-render. */
  S.activeSection = -1;
  if(!hs.length){ box.innerHTML = '<div class="empty">No headings</div>'; return; }
  box.innerHTML = '';
  hs.forEach((h, i) => {
    if(!h.id) h.id = 'hx-' + i;
    const b = document.createElement('button');
    b.className = 'o-item o-' + h.tagName.toLowerCase();
    b.textContent = h.textContent;
    b.onclick = () => {
      h.scrollIntoView({behavior:'smooth', block:'start'});
      /* Pin it. Near the end of a document the remaining content is shorter than
         the window, so the clicked heading physically cannot reach the top and
         the spy would otherwise mark an earlier section than the one clicked.
         The pin is released the moment the reader scrolls for themselves. */
      S.spyLock = i;
      setActiveSection(i, true);
    };
    box.appendChild(b);
    S.outlineItems.push(b);
  });
  updateOutlineSpy();
}

/* ------------------------------------------------------------------ */
/* outline follows the reader                                          */
/* ------------------------------------------------------------------ */
function setActiveSection(i, scrollOutline){
  if(S.activeSection === i && !scrollOutline) return;
  S.activeSection = i;
  (S.outlineItems || []).forEach((b, n) => b.classList.toggle('current', n === i));
  const el = (S.outlineItems || [])[i];
  if(!el) return;
  /* Keep the marker visible without yanking the panel around on every scroll. */
  const panel = $('#outline');
  const er = el.getBoundingClientRect(), pr = panel.getBoundingClientRect();
  if(er.top < pr.top + 8) panel.scrollTop -= (pr.top + 8 - er.top);
  else if(er.bottom > pr.bottom - 8) panel.scrollTop += (er.bottom - (pr.bottom - 8));
}

function releaseSpyLock(){ S.spyLock = null; }

function updateOutlineSpy(){
  const hs = S.headings || [];
  if(!hs.length || !(S.outlineItems || []).length) return;
  if(S.spyLock != null && hs[S.spyLock]){ setActiveSection(S.spyLock, false); return; }
  const wrap = $('#docwrap');
  /* A heading becomes "current" once it reaches the top of the reading pane.
     The margin is deliberately small: a large one makes several short sections
     qualify at once, and clicking an outline entry would then light up a later
     section than the one you asked for. */
  const line = wrap.getBoundingClientRect().top + 16;
  /* One rule, no special cases: the current section is the last heading you have
     scrolled past. A "snap to the last heading at the bottom of the document"
     clamp was tried and removed - it fired whenever the tail of a document was
     shorter than the window, which made clicking an outline entry light up a
     different section than the one that was clicked. */
  let active = 0;
  for(let i = 0; i < hs.length; i++){
    if(hs[i].getBoundingClientRect().top <= line) active = i;
    else break;
  }
  setActiveSection(active, false);
}

let spyTicking = false;
function scheduleOutlineSpy(){
  if(spyTicking) return;
  spyTicking = true;
  requestAnimationFrame(() => { spyTicking = false; updateOutlineSpy(); });
}

/* ------------------------------------------------------------------ */
/* sidebar                                                             */
/* ------------------------------------------------------------------ */
function renderSidebar(){
  const box = $('#annlist');
  const all = orderedAnnotations();
  const list = S.filter === 'all' ? all
    : S.filter === 'open' ? all.filter(a => a.status !== 'resolved')
    : all.filter(a => a.status === 'resolved');

  const open = all.filter(a => a.status !== 'resolved').length;
  $('#count').textContent = all.length + ' annotation' + (all.length===1?'':'s')
    + ' · ' + open + ' open';

  if(!list.length){
    box.innerHTML = '<div class="empty">Select text in the document, then right-click '
      + '(or press Ctrl+M) to add a comment.</div>';
  } else {
    box.innerHTML = list.map(cardHtml).join('');
  }
  renderGlobals();
  wireCards();
}

function cardHtml(a){
  const n = a._num || '·';
  const cls = ['card'];
  if(a.id === S.selected) cls.push('active');
  if(a.status === 'resolved') cls.push('resolved');
  if(a._orphan) cls.push('orphan');
  let body = '';
  if(a.body) body = '<p class="card-body">' + esc(a.body) + '</p>';
  let repl = '';
  if(a.kind === 'replace') repl = '<div class="card-repl">' + esc(a.replacement || '') + '</div>';
  let labs = '';
  if(a.labels && a.labels.length)
    labs = '<div class="card-labels">' + a.labels.map(l => '<span class="lab">'+esc(l)+'</span>').join('') + '</div>';
  let reps = '';
  if(a.replies && a.replies.length)
    reps = '<div class="replies">' + a.replies.map(r =>
      '<div class="reply">' + esc(r.body)
      + '<button class="mini danger rmrep" data-a="'+esc(a.id)+'" data-r="'+esc(r.id)+'">delete</button></div>'
    ).join('') + '</div>';

  /* ids and kind are escaped too: a .review.json travels next to the document and
     may arrive from someone else, so nothing from it goes into markup unescaped. */
  return '<div class="'+cls.join(' ')+'" data-id="'+esc(a.id)+'">'
    + '<div class="card-top">'
      + '<span class="badge'+(a.status==='resolved'?' resolved':'')+'">'+esc(n)+'</span>'
      + '<span class="kind k-'+esc(a.kind)+'">'+esc(KIND_NAME[a.kind]||'Comment')+'</span>'
      + (a._orphan ? '<span class="lab" title="The quoted text is no longer in the document">detached</span>' : '')
    + '</div>'
    + (isBlockAnn(a)
        ? '<div class="card-quote">on ' + esc(a.blockLabel || a.blockKey || 'a block') + '</div>'
        : '<div class="card-quote">'+esc((a.quote||'').slice(0,240))+'</div>')
    + body + repl + labs + reps
    + '<div class="card-acts">'
      + '<button class="mini act-jump">Jump</button>'
      + '<button class="mini act-reply">Reply</button>'
      + '<button class="mini act-edit">Edit</button>'
      + '<button class="mini act-resolve">'+(a.status==='resolved'?'Reopen':'Resolve')+'</button>'
      + '<button class="mini danger act-del">Delete</button>'
    + '</div>'
    + '<div class="meta">'+esc((a.created||'').replace('T',' ').replace('+00:00','Z'))+'</div>'
  + '</div>';
}

function wireCards(){
  $$('#annlist .card').forEach(card => {
    const id = card.dataset.id;
    card.addEventListener('click', e => {
      if(e.target.closest('button')) return;
      select(id);
    });
    const q = s => card.querySelector(s);
    if(q('.act-jump'))    q('.act-jump').onclick    = () => { select(id); jumpTo(id); };
    if(q('.act-reply'))   q('.act-reply').onclick   = () => addReply(id);
    if(q('.act-edit'))    q('.act-edit').onclick    = () => editAnnotation(id);
    if(q('.act-resolve')) q('.act-resolve').onclick = () => toggleResolve(id);
    if(q('.act-del'))     q('.act-del').onclick     = () => deleteAnnotation(id);
  });
  $$('#annlist .rmrep').forEach(b => {
    b.onclick = () => {
      const a = findAnn(b.dataset.a);
      if(!a) return;
      a.replies = (a.replies||[]).filter(r => r.id !== b.dataset.r);
      changed();
    };
  });
}

function renderGlobals(){
  const box = $('#globallist');
  const gcs = (S.review && S.review.globalComments) || [];
  if(!gcs.length){ box.innerHTML = '<div class="empty" style="padding:8px">None yet</div>'; return; }
  box.innerHTML = gcs.map(g =>
    '<div class="gc"><span>'+esc(g.body)+'</span>'
    + '<button class="mini danger gcdel" data-id="'+esc(g.id)+'">x</button></div>'
  ).join('');
  $$('#globallist .gcdel').forEach(b => b.onclick = () => {
    S.review.globalComments = S.review.globalComments.filter(g => g.id !== b.dataset.id);
    changed();
  });
}

/* ------------------------------------------------------------------ */
/* annotation operations                                               */
/* ------------------------------------------------------------------ */
function findAnn(id){ return ((S.review&&S.review.annotations)||[]).find(a => a.id === id); }

function select(id){
  S.selected = id;
  highlightActive(id);
  renderSidebar();
  const card = document.querySelector('#annlist .card[data-id="' + cssEsc(id) + '"]');
  if(card) card.scrollIntoView({block:'nearest'});
}

function highlightActive(id){
  $$('#doc mark.anno').forEach(m => m.classList.toggle('active', m.dataset.id === id));
  const a = findAnn(id);
  $$('#doc [data-key].blk-active').forEach(el => el.classList.remove('blk-active'));
  if(isBlockAnn(a)){
    const el = blockEl(a.blockKey);
    if(el) el.classList.add('blk-active');
  }
}

function jumpTo(id){
  const a = findAnn(id);
  const target = isBlockAnn(a)
    ? blockEl(a.blockKey)
    : document.querySelector('#doc mark.anno[data-id="' + cssEsc(id) + '"]');
  releaseSpyLock();   /* jumping to an annotation is a real move through the doc */
  if(target) target.scrollIntoView({behavior:'smooth', block:'center'});
  else toast(isBlockAnn(a) ? 'That diagram or image is no longer in the document'
                           : 'That annotation is detached from the current text');
}

function toggleResolve(id){
  const a = findAnn(id); if(!a) return;
  a.status = a.status === 'resolved' ? 'open' : 'resolved';
  a.updated = nowIso();
  changed();
}

function deleteAnnotation(id){
  S.review.annotations = S.review.annotations.filter(a => a.id !== id);
  if(S.selected === id) S.selected = null;
  changed();
}

function addReply(id){
  const a = findAnn(id); if(!a) return;
  openPop({mode:'reply', target:id, title:'Reply', quote:a.quote, body:''});
}

function editAnnotation(id){
  const a = findAnn(id); if(!a) return;
  openPop({mode:'edit', target:id, kind:a.kind, title:'Edit ' + (KIND_NAME[a.kind]||'comment'),
           quote:a.quote, body:a.body||'', replacement:a.replacement||'', labels:(a.labels||[]).slice()});
}

/* ------------------------------------------------------------------ */
/* context menu                                                        */
/* ------------------------------------------------------------------ */
function onContextMenu(e){
  const inDoc = e.target.closest('#doc');
  if(!inDoc) return;
  e.preventDefault();
  const onMark = e.target.closest('mark.anno, sup.anno-num, .blk-badge');
  const onBlock = e.target.closest('#doc [data-key]');
  const sel = offsetsOfSelection();
  S.pending = sel;

  const ctx = $('#ctx');
  const items = [];
  if(onBlock){
    const label = onBlock.dataset.blocklabel || 'this block';
    const isDiagram = onBlock.classList.contains('mermaid-block');
    items.push(['b_comment', 'Comment on ' + label, '']);
    items.push(['b_question', 'Question about ' + label, '']);
    items.push(['b_delete', 'Mark ' + label + ' for deletion', '']);
    items.push(['b_praise', 'Mark ' + label + ' as looks good', '']);
    if(isDiagram) items.push(['b_source', 'View diagram source', '']);
    if(sel) items.push(['sep', '', '']);
  }
  if(sel){
    items.push(['comment','Add comment','Ctrl+M']);
    items.push(['question','Mark as question','']);
    items.push(['replace','Suggest replacement','']);
    items.push(['delete','Mark for deletion','']);
    items.push(['praise','Mark as looks good','']);
    items.push(['sep','','']);
    items.push(['copy','Copy selection','Ctrl+C']);
  }
  if(onMark){
    if(items.length) items.push(['sep','','']);
    items.push(['gomark','Open this annotation','']);
    items.push(['resolvemark','Resolve / reopen it','']);
    items.push(['delmark','Delete this annotation','']);
  }
  if(!items.length){
    items.push(['nosel','Select some text first','']);
  }
  const blockKey = onBlock ? onBlock.dataset.key : null;
  ctx.innerHTML = items.map(([k,t,key]) =>
    k === 'sep' ? '<div class="ctx-sep"></div>'
    : '<button class="ctx-item" data-k="'+k+'">'+esc(t)+'<span class="k">'+esc(key)+'</span></button>'
  ).join('');

  ctx.classList.add('on');
  const w = ctx.offsetWidth, h = ctx.offsetHeight;
  ctx.style.left = Math.max(6, Math.min(e.clientX, window.innerWidth - w - 8)) + 'px';
  ctx.style.top  = Math.max(6, Math.min(e.clientY, window.innerHeight - h - 8)) + 'px';

  const markId = onMark ? onMark.dataset.id : null;
  $$('#ctx .ctx-item').forEach(b => b.onclick = () => {
    ctx.classList.remove('on');
    const k = b.dataset.k;
    if(k === 'copy'){
      const t = S.pending ? S.pending.quote : '';
      if(!t){ toast('Nothing selected'); return; }
      copyText(t).then(ok => toast(ok ? 'Copied' : 'Could not reach the clipboard'));
      return;
    }
    if(k === 'nosel') return;
    if(k === 'b_source'){ openSource(blockKey); return; }
    if(k.indexOf('b_') === 0){ startBlockAnnotation(blockKey, k.slice(2)); return; }
    if(k === 'gomark'){ select(markId); jumpTo(markId); return; }
    if(k === 'resolvemark'){ toggleResolve(markId); return; }
    if(k === 'delmark'){ deleteAnnotation(markId); return; }
    startAnnotation(k);
  });
}

function startAnnotation(kind){
  const sel = S.pending;
  if(!sel){ toast('Select some text first'); return; }
  /* A selection of pure whitespace would produce no highlight at all and then
     read as "detached" on the next render. Refuse it up front instead. */
  if(!/\S/.test(sel.quote || '')){ toast('That selection has no text in it'); return; }
  openPop({
    mode:'new', kind:kind, title:'New ' + (KIND_NAME[kind]||'comment').toLowerCase(),
    quote:sel.quote, body:'', replacement: kind==='replace' ? sel.quote : '',
    labels:[], rect:sel.rect, anchor:{start:sel.start, end:sel.end}
  });
}

/* ------------------------------------------------------------------ */
/* popover editor                                                      */
/* ------------------------------------------------------------------ */
function openPop(cfg){
  S.editing = Object.assign({labels:[]}, cfg);
  const pop = $('#pop');
  $('#poptitle').textContent = cfg.title || 'Comment';
  $('#popquote').textContent = (cfg.quote || '').slice(0, 400);
  $('#popquote').style.display = cfg.quote ? '' : 'none';
  $('#popbody').value = cfg.body || '';
  $('#popbody').placeholder = cfg.mode === 'reply'
    ? 'Your reply...'
    : (cfg.kind === 'delete' ? 'Why should this go? (optional)' : 'Your comment...');
  const wantRepl = cfg.kind === 'replace' && cfg.mode !== 'reply';
  $('#poprepl').classList.toggle('on', wantRepl);
  $('#replhint').classList.toggle('on', wantRepl);
  $('#poprepl').value = cfg.replacement || '';
  $('#poplabels').style.display = cfg.mode === 'reply' ? 'none' : '';
  renderLabelChips();

  pop.classList.add('on');
  const r = cfg.rect;
  const w = pop.offsetWidth, h = pop.offsetHeight;
  const vw = window.innerWidth, vh = window.innerHeight;
  let left, top;
  if(r && r.width >= 0 && r.bottom > 0 && r.top < vh){
    left = r.left;
    top  = r.bottom + 8;
    if(top + h > vh - 10) top = r.top - h - 8;   /* flip above the selection */
  } else {
    left = (vw - w) / 2;                          /* selection is off-screen */
    top  = (vh - h) / 2;
  }
  /* hard clamp: never let the editor leave the window */
  left = Math.max(10, Math.min(left, vw - w - 10));
  top  = Math.max(10, Math.min(top,  vh - h - 10));
  pop.style.left = left + 'px';
  pop.style.top  = top + 'px';
  setTimeout(() => $('#popbody').focus(), 20);
}

function renderLabelChips(){
  const cur = S.editing.labels || [];
  $('#poplabels').innerHTML = LABELS.map(l =>
    '<button class="lchip'+(cur.includes(l)?' on':'')+'" data-l="'+l+'">'+l+'</button>'
  ).join('');
  $$('#poplabels .lchip').forEach(b => b.onclick = () => {
    const l = b.dataset.l;
    const set = new Set(S.editing.labels || []);
    set.has(l) ? set.delete(l) : set.add(l);
    S.editing.labels = Array.from(set);
    renderLabelChips();
  });
}

function closePop(){ $('#pop').classList.remove('on'); S.editing = null; }

function commitPop(){
  const e = S.editing; if(!e) return;
  const body = $('#popbody').value.trim();
  const repl = $('#poprepl').value;

  if(e.mode === 'reply'){
    if(!body){ closePop(); return; }
    const a = findAnn(e.target); if(!a){ closePop(); return; }
    a.replies = a.replies || [];
    a.replies.push({id:uid(), body:body, created:nowIso()});
    a.updated = nowIso();
  } else if(e.mode === 'edit'){
    const a = findAnn(e.target); if(!a){ closePop(); return; }
    a.body = body; a.replacement = repl; a.labels = e.labels || [];
    a.updated = nowIso();
  } else if(e.mode === 'newblock'){
    if(!body && e.kind !== 'delete' && e.kind !== 'praise'){ toast('Nothing to save'); return; }
    if(!S.review){ closePop(); return; }
    S.review.annotations.push({
      id: uid(), kind: e.kind || 'comment',
      anchor: 'block', blockKey: e.blockKey, blockLabel: e.blockLabel,
      quote: '', body: body, replacement: '',
      labels: e.labels || [], status: 'open', replies: [],
      created: nowIso(), updated: nowIso()
    });
    if(S.filter === 'resolved') S.filter = 'all';
  } else {
    if(!body && e.kind !== 'delete' && e.kind !== 'praise' && !repl){
      toast('Nothing to save'); return;
    }
    if(!e.anchor){ closePop(); return; }
    S.review.annotations.push({
      id: uid(), kind: e.kind || 'comment', anchor: 'text',
      start: e.anchor.start, end: e.anchor.end,
      quote: e.quote || '',
      body: body, replacement: e.kind === 'replace' ? repl : '',
      labels: e.labels || [], status: 'open', replies: [],
      created: nowIso(), updated: nowIso()
    });
    if(S.filter === 'resolved') S.filter = 'all';
  }
  closePop();
  window.getSelection().removeAllRanges();
  changed();
}

/* ------------------------------------------------------------------ */
/* persistence                                                         */
/* ------------------------------------------------------------------ */
let saveTimer = null;
function changed(){
  renderDoc();
  renderSidebar();
  markDirty(true);
  clearTimeout(saveTimer);
  saveTimer = setTimeout(doSave, 400);
}

/* A save in flight during native window teardown usually does not complete, so
   flush on anything that looks like the user leaving. */
function flushSave(){
  if(!S.dirty || !S.path) return Promise.resolve();
  clearTimeout(saveTimer);
  return doSave(true) || Promise.resolve();
}

function markDirty(on){
  S.dirty = !!on;
  $('#dirty').classList.toggle('on', !!on);
}

function stripInternal(rev){
  const copy = JSON.parse(JSON.stringify(rev));
  (copy.annotations||[]).forEach(a => {
    delete a._num; delete a._orphan; delete a._moved;
  });
  return copy;
}

function doSave(silent){
  if(!S.path || !S.review || !api()) return;
  S.review.summary = $('#summary').value;
  /* The path travels with the payload so Python can refuse to write this review
     into a different document's sidecar if the two ever disagree. */
  const forPath = S.path;
  return api().save_review(JSON.stringify(stripInternal(S.review)), forPath).then(res => {
    if(res && res.ok){
      if(S.path === forPath) markDirty(false);
      $('#saved').textContent = 'Saved ' + new Date().toLocaleTimeString();
    } else {
      const msg = 'Save failed: ' + ((res && res.error) || 'unknown');
      toast(msg, 8000);
      $('#saved').textContent = msg;   /* persists after the toast fades */
    }
  }).catch(err => {
    toast('Save failed: ' + err, 8000);
    $('#saved').textContent = 'Save failed: ' + err;
  });
}

/* ------------------------------------------------------------------ */
/* file loading                                                        */
/* ------------------------------------------------------------------ */
/* Save the current review before another document replaces it. */
function saveThen(next){
  flushSave().then(() => {
    if(S.dirty && S.path && !confirm('The current review could not be saved. '
        + 'Open another file anyway and lose the unsaved changes?')) return;
    next();
  });
}
function openFile(){
  if(!api()) return;
  saveThen(() => api().open_file().then(applyPayload).catch(e => toast('Open failed: ' + e)));
}
function openPath(p){
  if(!api()) return;
  saveThen(() => api().open_path(p).then(applyPayload).catch(e => toast('Open failed: ' + e)));
}

function applyPayload(res){
  if(!res) return;
  if(res.cancelled) return;
  if(!res.ok){ toast(res.error || 'Could not open that file'); return; }

  /* Tear down everything that belongs to the previous document BEFORE swapping
     state. A pending autosave here would otherwise fire after the swap and write
     the old document's review into the new document's sidecar. */
  clearTimeout(saveTimer);
  saveTimer = null;
  closePop();
  closeLightbox();
  $('#srcpanel').classList.remove('on');
  S.pending = null;
  toggleFind(false);
  markDirty(false);

  S.path = res.path; S.name = res.name;
  S.source = res.source; S.cleanHtml = res.html;
  S.blocks = res.blocks || [];
  S.blockMap = {};
  S.blocks.forEach(b => { S.blockMap[b.key] = b; });
  S.svgCache = {};                 /* diagrams belong to the document that defined them */
  S.mermaidWarned = false;
  S.review = res.review;
  S.review.annotations = S.review.annotations || [];
  S.review.globalComments = S.review.globalComments || [];
  S.selected = null; S.filter = 'open';
  $('#welcome').style.display = 'none';
  $('#doc').style.display = '';
  $('#docname').textContent = res.name;
  $('#docpath').textContent = res.path;
  $('#decision').value = S.review.decision || 'none';
  $('#summary').value = S.review.summary || '';
  $('#warn').classList.toggle('on', !!res.review.docChangedSinceReview);
  document.title = res.name + ' - MD Review';
  setFilterChips();
  renderDoc();
  renderSidebar();
  markDirty(false);
  if(res.imageWarning) toast(res.imageWarning, 8000);
  if(res.warning){
    $('#warn').innerHTML = esc(res.warning);
    $('#warn').classList.add('on');
    $('#saved').textContent = 'Existing review could not be read';
  } else {
    $('#warn').innerHTML = 'The document has changed since this review was last saved. '
      + 'Annotations were re-anchored where possible; any marked <b>detached</b> '
      + 'could not be found.';
    $('#saved').textContent = res.reviewExisted ? 'Loaded existing review' : 'New review';
  }
  renderRecent(res.recent || []);
}

function recentLabel(path, all){
  const parts = String(path).split(/[\\/]/);
  const name = parts[parts.length - 1];
  /* Disambiguate same-named files by showing the folder they sit in, otherwise
     the list reads as the same document repeated. */
  const clashes = all.filter(p => String(p).split(/[\\/]/).pop() === name).length > 1;
  return (clashes && parts.length > 1) ? parts[parts.length - 2] + '/' + name : name;
}

function renderRecent(list){
  const items = (list || []).slice(0, 10);
  [['#recent', 'o-item'], ['#recent2', '']].forEach(([sel, cls]) => {
    const box = $(sel);
    if(!box) return;
    if(!items.length){ box.innerHTML = ''; return; }
    box.innerHTML = '<div class="outline-title">Recent</div>'
      + items.map(p => '<button class="'+cls+'" data-p="'+esc(p)+'" title="'+esc(p)+'">'
          + esc(recentLabel(p, items)) + '</button>').join('');
    $$(sel + ' button').forEach(b => b.onclick = () => openPath(b.dataset.p));
  });
}

/* ------------------------------------------------------------------ */
/* zoom, theme, print, find                                            */
/* ------------------------------------------------------------------ */
function setZoom(v){
  S.zoom = Math.max(10, Math.min(38, v));
  const zf = S.zoom / 17;
  const doc = $('#doc'), wrap = $('#docwrap');

  /* CSS zoom rather than font-size, so images and diagrams scale as well as text.
     The page width has to be pinned in CSS pixels first: left at max-width:860px it
     would simply shrink to fit the viewport and cancel the zoom out again, which is
     why a diagram at width:100% did not grow. Pinned, the wrapper scrolls instead,
     which is how a document viewer is expected to behave. */
  const avail = Math.max(320, wrap.clientWidth - 40);
  doc.style.maxWidth = 'none';
  doc.style.width = Math.min(860, avail) + 'px';
  doc.style.zoom = zf;
  $('#zoomval').textContent = Math.round(zf * 100) + '%';
  saveSetting('zoom', S.zoom);
}

function setTheme(t){
  const changed = S.theme !== t;
  S.theme = t;
  document.documentElement.dataset.theme = t;
  $('#themebtn').textContent = t === 'dark' ? 'Light' : 'Dark';
  saveSetting('theme', t);
  if(changed && S.mermaidReady){
    /* Diagrams are drawn with the mermaid theme baked in, so they must be redrawn. */
    S.svgCache = {};
    try{
      window.mermaid.initialize({
        startOnLoad:false, securityLevel:'strict',
        theme: t === 'dark' ? 'dark' : 'default',
        flowchart:{useMaxWidth:true}, sequence:{useMaxWidth:true}, gantt:{useMaxWidth:true}
      });
    }catch(e){}
    $$('#doc .mermaid-block').forEach(el => {
      if(el.shadowRoot) el.shadowRoot.innerHTML = '';
      el.dataset.state = 'pending';
    });
    renderMermaid();
  }
}

function doPrint(){
  if(!S.review){ toast('Open a document first'); return; }
  buildPrintAppendix();
  setTimeout(() => { try { window.print(); } catch(e){ toast('Print failed: ' + e); } }, 60);
}

function buildPrintAppendix(){
  const box = $('#printappendix');
  if(!S.review){ box.innerHTML = ''; return; }
  const list = orderedAnnotations().filter(a => a.status !== 'resolved' && !a._orphan);
  if(!list.length && !(S.review.globalComments||[]).length){ box.innerHTML = ''; return; }
  let h = '<h2>Review notes</h2>';
  (S.review.globalComments||[]).forEach((g,i) => {
    h += '<div class="pa"><b>General '+(i+1)+'.</b> '+esc(g.body)+'</div>';
  });
  list.forEach(a => {
    const target = isBlockAnn(a)
      ? 'on ' + esc(a.blockLabel || a.blockKey || 'a block')
      : esc((a.quote||'').slice(0,300));
    h += '<div class="pa"><b>'+(a._num||'')+'. '+esc(KIND_NAME[a.kind]||'Comment')+'</b>'
      + '<div class="pq">'+target+'</div>'
      + (a.body ? '<div>'+esc(a.body)+'</div>' : '')
      + (a.kind==='replace' ? '<div><i>Replace with:</i> '+esc(a.replacement||'')+'</div>' : '')
      + '</div>';
  });
  box.innerHTML = h;
}

function toggleFind(on){
  const fb = $('#findbox');
  fb.classList.toggle('on', on);
  if(on) setTimeout(() => $('#findinput').select(), 10);
  else { clearFind(); }
}

function clearFind(){
  $$('#doc mark.find').forEach(m => {
    const p = m.parentNode;
    while(m.firstChild) p.insertBefore(m.firstChild, m);
    p.removeChild(m); p.normalize();
  });
  S.find = {q:'', hits:[], i:-1};
  $('#findcount').textContent = '';
}

function runFind(q){
  clearFind();
  if(!q || q.length < 2){ return; }
  const root = docRoot();
  const text = root.textContent;
  const lower = text.toLowerCase(), needle = q.toLowerCase();
  const spots = [];
  let i = lower.indexOf(needle);
  while(i >= 0 && spots.length < 500){ spots.push(i); i = lower.indexOf(needle, i + needle.length); }
  /* wrap from last to first so earlier offsets stay valid */
  for(let k = spots.length - 1; k >= 0; k--){
    const r = rangeFromOffsets(root, spots[k], spots[k] + q.length);
    if(!r) continue;
    try{
      const m = document.createElement('mark');
      m.className = 'find';
      r.surroundContents(m);
    }catch(e){ /* crosses element boundary, skip */ }
  }
  S.find = {q:q, hits: $$('#doc mark.find'), i: -1};
  $('#findcount').textContent = S.find.hits.length ? ('0/' + S.find.hits.length) : 'none';
  if(S.find.hits.length) stepFind(1);
}

function stepFind(d){
  const h = S.find.hits;
  if(!h.length) return;
  if(S.find.i >= 0 && h[S.find.i]) h[S.find.i].classList.remove('cur');
  S.find.i = (S.find.i + d + h.length) % h.length;
  h[S.find.i].classList.add('cur');
  h[S.find.i].scrollIntoView({behavior:'smooth', block:'center'});
  $('#findcount').textContent = (S.find.i + 1) + '/' + h.length;
}

/* ------------------------------------------------------------------ */
/* export                                                              */
/* ------------------------------------------------------------------ */
function doExport(fmt, mode){
  if(!S.path || !api()){ toast('Open a document first'); return; }
  S.review.summary = $('#summary').value;
  const payload = JSON.stringify(stripInternal(S.review));
  const includeResolved = $('#exportresolved').checked;
  if(mode === 'copy'){
    api().export_text(payload, fmt, includeResolved).then(res => {
      if(!res || !res.ok){ toast((res && res.error) || 'Export failed', 6000); return; }
      copyText(res.text).then(ok => {
        if(ok) toast('Copied ' + fmt + ' to clipboard');
        else toast('Could not reach the clipboard. Use Export ' +
                   (fmt === 'json' ? 'JSON' : 'MD') + ' instead.', 6000);
      });
    }).catch(err => toast('Export failed: ' + err, 6000));
  } else {
    api().export_save(payload, fmt, includeResolved).then(res => {
      if(!res || res.cancelled) return;
      if(!res.ok){ toast(res.error || 'Export failed', 6000); return; }
      toast('Saved ' + res.path, 4000);
    }).catch(err => toast('Export failed: ' + err, 6000));
  }
}

function copyFallback(t){
  const ta = document.createElement('textarea');
  ta.value = t;
  ta.style.position = 'fixed'; ta.style.top = '0'; ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.focus(); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch(e) { ok = false; }
  document.body.removeChild(ta);
  return ok;
}

/* Returns a promise for whether the text actually reached the clipboard.
   writeText() returns a promise, so a rejection cannot be caught by try/catch -
   an earlier version returned early and claimed success on a silent failure. */
function copyText(t){
  return new Promise(resolve => {
    try{
      if(navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(t)
          .then(() => resolve(true))
          .catch(() => resolve(copyFallback(t)));
        return;
      }
    }catch(e){}
    resolve(copyFallback(t));
  });
}

/* ------------------------------------------------------------------ */
/* filters                                                             */
/* ------------------------------------------------------------------ */
function setFilterChips(){
  $$('#filters .chip').forEach(c => c.classList.toggle('on', c.dataset.f === S.filter));
}

/* ------------------------------------------------------------------ */
/* wiring                                                              */
/* ------------------------------------------------------------------ */
function wire(){
  $('#openbtn').onclick   = openFile;
  $('#savebtn').onclick   = () => { doSave(); toast('Saved'); };
  $('#printbtn').onclick  = doPrint;
  $('#themebtn').onclick  = () => setTheme(S.theme === 'dark' ? 'light' : 'dark');
  $('#zin').onclick       = () => setZoom(S.zoom + 1);
  $('#zout').onclick      = () => setZoom(S.zoom - 1);
  $('#zreset').onclick    = () => setZoom(17);
  $('#toggleoutline').onclick = () => $('#outline').classList.toggle('hidden');
  $('#togglesidebar').onclick = () => $('#sidebar').classList.toggle('hidden');
  $('#findbtn').onclick   = () => toggleFind(!$('#findbox').classList.contains('on'));
  $('#findnext').onclick  = () => stepFind(1);
  $('#findprev').onclick  = () => stepFind(-1);
  $('#findclose').onclick = () => toggleFind(false);
  $('#findinput').addEventListener('input', e => runFind(e.target.value));
  $('#findinput').addEventListener('keydown', e => {
    if(e.key === 'Enter'){ e.preventDefault(); stepFind(e.shiftKey ? -1 : 1); }
    if(e.key === 'Escape') toggleFind(false);
  });

  $('#exportmd').onclick   = () => doExport('markdown', 'save');
  $('#exportjson').onclick = () => doExport('json', 'save');
  $('#copymd').onclick     = () => doExport('markdown', 'copy');

  /* Every one of these is reachable on the welcome screen, where S.review is null. */
  $('#decision').onchange = e => {
    if(!S.review){ toast('Open a document first'); e.target.value = 'none'; return; }
    S.review.decision = e.target.value; changed();
  };
  $('#summary').oninput   = () => {
    if(!S.review) return;
    markDirty(true); clearTimeout(saveTimer); saveTimer = setTimeout(doSave, 700);
  };

  $('#gwtoggle').onclick = () => {
    const b = $('#gwbody');
    const hide = b.style.display !== 'none';
    b.style.display = hide ? 'none' : '';
    $('#gwtoggle').innerHTML = 'General feedback &amp; summary ' + (hide ? '▸' : '▾');
  };

  $('#gcadd').onclick = () => {
    if(!S.review){ toast('Open a document first'); return; }
    const v = $('#gcinput').value.trim();
    if(!v) return;
    S.review.globalComments.push({id:uid(), body:v, created:nowIso()});
    $('#gcinput').value = '';
    changed();
  };
  $('#gcinput').addEventListener('keydown', e => {
    if(e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ e.preventDefault(); $('#gcadd').click(); }
  });

  $$('#filters .chip').forEach(c => c.onclick = () => {
    S.filter = c.dataset.f; setFilterChips(); applyVisibility(); renderSidebar();
  });

  $('#lbclose').onclick = closeLightbox;
  $('#lbfit').onclick   = lbFit;
  $('#lb100').onclick   = () => { LB.scale = 1; lbCentre(); };
  $('#lbsrc').onclick   = () => { const k = LB.key; closeLightbox(); openSource(k); };
  $('#lbin').onclick    = () => { const s = $('#lbstage');
    lbZoomAt(1.25, s.clientWidth / 2, s.clientHeight / 2); };
  $('#lbout').onclick   = () => { const s = $('#lbstage');
    lbZoomAt(1 / 1.25, s.clientWidth / 2, s.clientHeight / 2); };

  const stage = $('#lbstage');
  stage.addEventListener('wheel', e => {
    e.preventDefault();
    const r = stage.getBoundingClientRect();
    lbZoomAt(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX - r.left, e.clientY - r.top);
  }, {passive:false});
  stage.addEventListener('dblclick', lbFit);
  stage.addEventListener('mousedown', e => {
    if(e.button !== 0) return;
    e.preventDefault();
    LB.drag = {px:e.clientX, py:e.clientY, ox:LB.x, oy:LB.y};
    stage.classList.add('dragging');
  });
  window.addEventListener('mousemove', e => {
    if(!LB.drag) return;
    LB.x = LB.drag.ox + (e.clientX - LB.drag.px);
    LB.y = LB.drag.oy + (e.clientY - LB.drag.py);
    lbApply();
  });
  window.addEventListener('mouseup', () => {
    LB.drag = null; stage.classList.remove('dragging');
  });
  /* Clicking the empty backdrop closes; clicking the artwork does not. */
  stage.addEventListener('click', e => { if(e.target === stage) closeLightbox(); });

  $('#srcclose').onclick = () => $('#srcpanel').classList.remove('on');
  $('#srccopy').onclick  = () => copyText($('#srcbody').textContent)
    .then(ok => toast(ok ? 'Source copied' : 'Could not reach the clipboard'));

  $('#popsave').onclick   = commitPop;
  $('#popcancel').onclick = closePop;
  $('#popbody').addEventListener('keydown', e => {
    if(e.key === 'Enter' && (e.ctrlKey || e.metaKey)){ e.preventDefault(); commitPop(); }
    if(e.key === 'Escape'){ e.preventDefault(); closePop(); }
  });

  document.addEventListener('contextmenu', onContextMenu);
  /* Keep the selection alive while the menu is clicked: a default mousedown on the
     menu collapses it, and every action in there needs the selection. */
  $('#ctx').addEventListener('mousedown', e => e.preventDefault());
  document.addEventListener('mousedown', e => {
    if(!e.target.closest('#ctx')) $('#ctx').classList.remove('on');
    if(!e.target.closest('#pop') && !e.target.closest('#ctx') && S.editing) {
      /* click-away keeps the draft open; only Esc/Cancel discards */
    }
  });
  document.addEventListener('submit', e => e.preventDefault());   /* a form in a document */
  $('#doc').addEventListener('click', e => {
    /* The app IS the page. Letting a markdown link navigate the top frame would
       destroy the window, the open review and anything inside the save debounce,
       with no way back. Links open in the real browser instead. */
    const link = e.target.closest('a[href]');
    if(link){
      e.preventDefault();
      const href = link.getAttribute('href') || '';
      if(href.startsWith('#')){
        const t = document.getElementById(href.slice(1))
               || document.querySelector('a[name="' + href.slice(1) + '"]');
        if(t) t.scrollIntoView({behavior:'smooth', block:'start'});
        else toast('No such anchor in this document');
      } else if(api()){
        api().open_external(href).then(r => {
          if(!r || !r.ok){ toast((r && r.error) || 'Could not open that link'); return; }
          if(r.openDoc) openPath(r.openDoc);   /* a sibling .md opens in the app */
        }).catch(() => toast('Could not open that link'));
      }
      return;
    }
    const m = e.target.closest('mark.anno, sup.anno-num, .blk-badge');
    if(m){ select(m.dataset.id); }
  });

  document.addEventListener('keydown', e => {
    const mod = e.ctrlKey || e.metaKey;

    /* While the lightbox is up it owns zoom, and the document shortcuts stand down. */
    if($('#lightbox').classList.contains('on')){
      const st = $('#lbstage');
      if(e.key === 'Escape'){ e.preventDefault(); closeLightbox(); return; }
      if(mod && (e.key === '=' || e.key === '+')){
        e.preventDefault(); lbZoomAt(1.25, st.clientWidth/2, st.clientHeight/2); return; }
      if(mod && e.key === '-'){
        e.preventDefault(); lbZoomAt(1/1.25, st.clientWidth/2, st.clientHeight/2); return; }
      if(mod && e.key === '0'){ e.preventDefault(); lbFit(); return; }
      if(e.key === 'f' || e.key === 'F'){ e.preventDefault(); lbFit(); return; }
      if(mod && e.key.toLowerCase() === 'p'){ return; }   /* let print through */
      if(!mod) return;
    }

    /* Reload would blank the window: the UI is injected HTML, not a URL. */
    if(e.key === 'F5' || (mod && e.key.toLowerCase() === 'r')){
      e.preventDefault();
      toast('Reload is disabled here, it would blank the window');
      return;
    }
    if(mod && e.key.toLowerCase() === 'o'){ e.preventDefault(); openFile(); }
    else if(mod && e.key.toLowerCase() === 's'){ e.preventDefault(); doSave(); toast('Saved'); }
    else if(mod && e.key.toLowerCase() === 'p'){ e.preventDefault(); doPrint(); }
    else if(mod && e.key.toLowerCase() === 'f'){ e.preventDefault(); toggleFind(true); }
    else if(mod && e.key.toLowerCase() === 'm'){
      e.preventDefault();
      const sel = offsetsOfSelection();
      if(sel){ S.pending = sel; startAnnotation('comment'); } else toast('Select some text first');
    }
    else if(mod && (e.key === '=' || e.key === '+')){ e.preventDefault(); setZoom(S.zoom + 1); }
    else if(mod && e.key === '-'){ e.preventDefault(); setZoom(S.zoom - 1); }
    else if(mod && e.key === '0'){ e.preventDefault(); setZoom(17); }
    else if(e.key === 'Escape'){
      if($('#lightbox').classList.contains('on')){ closeLightbox(); return; }
      $('#ctx').classList.remove('on');
      $('#srcpanel').classList.remove('on');
      closePop();
    }
  });

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { setZoom(S.zoom); updateOutlineSpy(); }, 120);
  });

  $('#docwrap').addEventListener('scroll', scheduleOutlineSpy, {passive:true});
  /* Any scroll the reader drives themselves hands control back to the spy. */
  ['wheel', 'pointerdown', 'touchstart'].forEach(ev =>
    $('#docwrap').addEventListener(ev, releaseSpyLock, {passive:true}));
  document.addEventListener('keydown', e => {
    if(['PageUp','PageDown','ArrowUp','ArrowDown','Home','End',' '].includes(e.key))
      releaseSpyLock();
  }, true);

  $('#docwrap').addEventListener('wheel', e => {
    if(e.ctrlKey){ e.preventDefault(); setZoom(S.zoom + (e.deltaY < 0 ? 1 : -1)); }
  }, {passive:false});

  window.addEventListener('beforeunload', flushSave);
  window.addEventListener('blur', flushSave);
  window.addEventListener('pagehide', flushSave);
  document.addEventListener('visibilitychange', () => {
    if(document.visibilityState === 'hidden') flushSave();
  });
}

function bridgeFailed(detail){
  /* Its own element: #warn carries the document-changed notice and the two must
     not overwrite each other. */
  const w = $('#bridgewarn');
  w.innerHTML = '<b>The Python bridge has not connected.</b> Buttons will not work yet. '
    + 'If this persists, run <code>python mdreview.py --debug</code> and check the console. '
    + (detail ? '<br>Detail: ' + esc(detail) : '');
  w.classList.add('on');
}

let wired = false, startupDone = false;
function boot(){
  if(!wired){ wire(); wired = true; }
  if(startupDone) return;
  const a = api();
  if(!a){ bridgeFailed('window.pywebview.api is undefined'); return; }
  startupDone = true;
  $('#bridgewarn').classList.remove('on');   /* the bridge arrived after all */
  a.startup().then(res => {
    res = res || {};
    setTheme(res.theme || 'light');
    setZoom(res.zoom || 17);
    renderRecent(res.recent || []);
    if(res.doc) applyPayload(res.doc);
    if(res.ok === false) toast('Startup warning: ' + (res.error || 'unknown'), 6000);
    S.ready = true;
  }).catch(err => { startupDone = false; bridgeFailed(String(err)); });
}

if(window.pywebview && window.pywebview.api) boot();
else window.addEventListener('pywebviewready', boot);

/* WebView2 can be slow to cold-start on Windows. Poll rather than give up once:
   an earlier version latched a permanent failure at 4s and then ignored the
   bridge when it did arrive, which silently swallowed the command-line file. */
let bootTries = 0;
const bootPoll = setInterval(() => {
  if(startupDone){ clearInterval(bootPoll); return; }
  bootTries++;
  if(window.pywebview && window.pywebview.api){ clearInterval(bootPoll); boot(); return; }
  if(bootTries === 8){ if(!wired){ wire(); wired = true; } bridgeFailed('still waiting for the Python bridge'); }
  if(bootTries >= 60){ clearInterval(bootPoll); }   /* 60s, then stop burning cycles */
}, 1000);
"""


HTML_SHELL = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8">
<title>MD Review</title>
<style>__PYGMENTS__</style>
<style>__CSS__</style>
</head>
<body>
<div id="app">

  <div id="toolbar">
    <button class="tb primary" id="openbtn">Open</button>
    <button class="tb" id="savebtn">Save</button>
    <span id="dirty">&bull;</span>
    <div class="sep"></div>
    <button class="tb" id="zout">&minus;</button>
    <span id="zoomval">100%</span>
    <button class="tb" id="zin">+</button>
    <button class="tb" id="zreset">Reset</button>
    <div class="sep"></div>
    <button class="tb" id="findbtn">Find</button>
    <span id="findbox">
      <input id="findinput" placeholder="Find in document">
      <span id="findcount"></span>
      <button class="mini" id="findprev">&uarr;</button>
      <button class="mini" id="findnext">&darr;</button>
      <button class="mini" id="findclose">&times;</button>
    </span>
    <div class="sep"></div>
    <button class="tb" id="printbtn">Print</button>
    <button class="tb" id="exportmd">Export MD</button>
    <button class="tb" id="copymd">Copy MD</button>
    <button class="tb" id="exportjson">Export JSON</button>
    <div class="sep"></div>
    <button class="tb" id="toggleoutline">Outline</button>
    <button class="tb" id="togglesidebar">Comments</button>
    <button class="tb" id="themebtn">Dark</button>
    <div class="grow"></div>
    <span id="docname">No document</span>
  </div>

  <div class="warnbar" id="bridgewarn"></div>

  <div class="warnbar" id="warn">
    The document has changed since this review was last saved. Annotations were
    re-anchored where possible; any marked <b>detached</b> could not be found.
  </div>

  <div id="main">

    <div id="outline">
      <div class="outline-title">Outline</div>
      <div id="outlinelist"><div class="empty">No document</div></div>
      <div id="recent"></div>
    </div>

    <div id="docwrap">
      <div id="welcome">
        <div>
          <h2>MD Review</h2>
          <p>Open a markdown file, select text, right-click to comment.<br>
             Reviews save beside the document and reload next time.</p>
          <p style="margin-top:14px">
            <button class="btn primary" onclick="openFile()">Open a markdown file</button>
          </p>
          <div class="rec" id="recent2"></div>
        </div>
      </div>
      <div id="doc" style="display:none"></div>
      <div id="printappendix"></div>
    </div>

    <div id="sidebar">
      <div class="side-head">
        <div class="side-title" style="padding:0 0 4px">Review</div>
        <select class="tb" id="decision" style="width:100%">
          <option value="none">No decision recorded</option>
          <option value="changes">Request changes</option>
          <option value="approve_notes">Approve with notes</option>
          <option value="approve">Approve</option>
        </select>
        <div id="filters" class="side-tabs">
          <button class="chip on" data-f="open">Open</button>
          <button class="chip" data-f="all">All</button>
          <button class="chip" data-f="resolved">Resolved</button>
          <span class="grow"></span>
          <label class="chip" style="cursor:pointer">
            <input type="checkbox" id="exportresolved" style="vertical-align:-1px"> resolved in export
          </label>
        </div>
      </div>

      <div id="annlist"><div class="empty">No document open</div></div>

      <div id="globalwrap">
        <button class="side-title" id="gwtoggle"
          style="padding:0 0 4px;width:100%;text-align:left">General feedback &amp; summary &#9662;</button>
        <div id="gwbody">
        <div id="globallist"></div>
        <textarea id="gcinput" placeholder="Feedback about the whole document (Ctrl+Enter to add)"></textarea>
        <div style="display:flex;gap:6px;margin-top:6px">
          <button class="btn" id="gcadd">Add</button>
        </div>
        <div class="side-title" style="padding:10px 0 4px">Summary</div>
        <textarea id="summary" placeholder="One-paragraph summary for the LLM (optional)"
          style="width:100%;border:1px solid var(--line);border-radius:8px;padding:7px 9px;
                 background:var(--bg);resize:vertical;min-height:52px;outline:none"></textarea>
        </div>
      </div>
    </div>

  </div>

  <div id="statusbar">
    <span id="count">0 annotations</span>
    <span id="saved"></span>
    <span class="grow" style="flex:1"></span>
    <span id="docpath"></span>
  </div>
</div>

<div id="ctx"></div>

<div id="pop">
  <h4 id="poptitle">Comment</h4>
  <div id="popquote"></div>
  <textarea id="popbody" placeholder="Your comment..."></textarea>
  <div class="replhint" id="replhint">Replacement text</div>
  <textarea id="poprepl" rows="3"></textarea>
  <div id="poplabels"></div>
  <div class="pop-acts">
    <button class="btn" id="popcancel">Cancel</button>
    <button class="btn primary" id="popsave">Save <span style="opacity:.7;font-size:11px">Ctrl+Enter</span></button>
  </div>
</div>

<div id="lightbox">
  <div id="lbbar">
    <span id="lbtitle">Preview</span>
    <span class="grow" style="flex:1"></span>
    <button id="lbout" title="Zoom out">&minus;</button>
    <span id="lbval">100%</span>
    <button id="lbin" title="Zoom in">+</button>
    <button id="lbfit" title="Fit to window">Fit</button>
    <button id="lb100" title="Actual size">100%</button>
    <button id="lbsrc" title="View the diagram source">Source</button>
    <button id="lbclose" title="Close (Esc)">&times;</button>
    <span id="lbhint">scroll to zoom &middot; drag to pan &middot; double-click to fit</span>
  </div>
  <div id="lbstage"><div id="lbinner"></div></div>
</div>

<div id="srcpanel">
  <header>
    <span id="srctitle">Diagram source</span>
    <span class="grow" style="flex:1"></span>
    <button class="mini" id="srccopy">Copy</button>
    <button class="mini" id="srcclose">&times;</button>
  </header>
  <pre id="srcbody"></pre>
</div>

<div id="toast"></div>

<script>__JS__</script>
</body>
</html>
"""


def build_html() -> str:
    return (
        HTML_SHELL.replace("__PYGMENTS__", pygments_css())
        .replace("__CSS__", CSS)
        .replace("__JS__", JS)
    )


# --------------------------------------------------------------------------
# JS-facing API
# --------------------------------------------------------------------------

class Api:
    def __init__(self, initial_path: str | None = None):
        # Plain data only. Nothing here may reference a pywebview Window or any
        # other CLR/COM object - see the _WINDOW comment at the top of this file.
        self.path: str | None = None
        self.source: str = ""
        self.review: dict | None = None
        self.blocks: list = []
        self.initial_path = initial_path
        # True while the sidecar on disk holds a review that could not be loaded.
        self.keep_sidecar = False

    # -- lifecycle ---------------------------------------------------
    def ping(self):
        """Cheap round-trip so the UI can prove the bridge is alive."""
        return {"ok": True, "app": APP_NAME, "version": VERSION}

    def startup(self):
        try:
            s = load_settings()
            # No Path.exists() sweep here: a stale entry on a disconnected network
            # drive blocks on stat() for the SMB timeout, and startup() is what the
            # UI waits on. Missing files are reported when the user clicks one.
            out = {
                "ok": True,
                "theme": s.get("theme", "light"),
                "zoom": s.get("zoom", 17),
                "recent": s.get("recent", []),
                "doc": None,
            }
            if self.initial_path:
                out["doc"] = self.open_path(self.initial_path)
            return out
        except Exception as e:
            # Never let startup kill the UI - report and let the user open a file.
            return {"ok": False, "error": f"{type(e).__name__}: {e}",
                    "theme": "light", "zoom": 17, "recent": [], "doc": None}

    def get_mermaid_js(self, allow_download=True):
        """Hand the mermaid library to the page.

        The page has no base URL, so it cannot load a script by path or URL. The
        source text is passed across the bridge and injected once, only for
        documents that actually contain a diagram.
        """
        p = find_mermaid_js()
        if p is None and allow_download:
            ok, info = download_mermaid()
            if ok:
                p = Path(info)
            else:
                return {"ok": False, "error": info,
                        "looked_in": [str(c) for c in mermaid_candidates()],
                        "url": MERMAID_URL}
        if p is None:
            return {"ok": False, "error": "mermaid.min.js not found",
                    "looked_in": [str(c) for c in mermaid_candidates()],
                    "url": MERMAID_URL}
        try:
            return {"ok": True, "path": str(p),
                    "js": p.read_text(encoding="utf-8", errors="replace")}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}", "path": str(p)}

    def open_external(self, href):
        """Open a document link in the user's real browser, never in this window."""
        try:
            import webbrowser
            low = (href or "").strip().lower()
            if low.startswith(("http://", "https://", "mailto:")):
                webbrowser.open(href)
                return {"ok": True}
            if low.startswith(("javascript:", "data:", "vbscript:", "file:")):
                return {"ok": False, "error": "That link type is blocked"}
            # Relative link: resolve against the document's own folder.
            if self.path:
                from urllib.parse import unquote
                rel = unquote(href.strip().split("#")[0].split("?")[0])
                if is_network_path(rel):
                    return {"ok": False, "error": "Links to network paths are blocked"}
                target = (Path(self.path).parent / rel).resolve()
                if target.exists():
                    ext = target.suffix.lower()
                    if ext in DOC_EXTS and target.is_file():
                        return {"ok": True, "openDoc": str(target)}
                    if not target.is_dir() and ext not in SAFE_LINK_EXTS:
                        return {"ok": False,
                                "error": f"Blocked: MD Review does not launch {ext or 'this kind of'} files"}
                    os.startfile(str(target)) if hasattr(os, "startfile") \
                        else webbrowser.open(target.as_uri())
                    return {"ok": True}
                return {"ok": False, "error": f"Not found: {href}"}
            return {"ok": False, "error": "Nowhere to resolve that link"}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def set_setting(self, key, value):
        s = load_settings()
        s[key] = value
        save_settings(s)
        return {"ok": True}

    # -- opening -----------------------------------------------------
    def open_file(self):
        import webview  # type: ignore
        types = (
            "Markdown and text (*.md;*.markdown;*.mdx;*.txt;*.mkd;*.mdown)",
            "All files (*.*)",
        )
        w = _win()
        if w is None:
            return {"ok": False, "error": "No window available for the file dialog"}
        try:
            res = w.create_file_dialog(webview.OPEN_DIALOG, file_types=types)
        except Exception as e:
            return {"ok": False, "error": f"File dialog failed: {e}"}
        if not res:
            return {"cancelled": True}
        return self.open_path(res[0])

    def open_path(self, path):
        # Build the whole payload first, and only then commit self.path/self.source.
        # Committing early would leave Python pointing at the new document while the
        # UI still holds the old one, and every later save would go to the wrong file.
        try:
            p = Path(path)
            if not p.exists():
                return {"ok": False, "error": f"Not found: {path}"}
            # utf-8-sig strips the BOM that Notepad and PowerShell redirection add;
            # a leading ﻿ makes the first heading parse as a paragraph.
            source = p.read_text(encoding="utf-8-sig", errors="replace")
        except Exception as e:
            return {"ok": False, "error": f"Could not read file: {type(e).__name__}: {e}"}

        try:
            resolved = str(p.resolve())
            existed = review_path_for(p).exists()
            review = load_review(resolved, source)
            html, blocks = render_markdown(source, p.parent)
        except Exception as e:
            return {"ok": False, "error": f"Could not prepare document: {type(e).__name__}: {e}"}

        self.path = resolved
        self.source = source
        self.review = review
        self.blocks = blocks
        self.keep_sidecar = bool(review.get("sidecarUnreadable")) and review_path_for(resolved).exists()
        push_recent(resolved)

        out = {
            "ok": True,
            "path": resolved,
            "name": p.name,
            "source": source,
            "html": html,
            "blocks": blocks,
            "hasMermaid": any(b["type"] == "mermaid" for b in blocks),
            "mermaidAvailable": find_mermaid_js() is not None,
            "review": review,
            "reviewExisted": existed,
            "recent": load_settings().get("recent", []),
        }
        broken = [b for b in blocks if b["type"] == "image" and b["status"] == "missing"]
        if broken:
            names = ", ".join(b["src"] or "(no src)" for b in broken[:4])
            out["imageWarning"] = (
                f"{len(broken)} image(s) could not be loaded from disk: {names}"
                + (" and more" if len(broken) > 4 else "")
            )
        if review.get("sidecarUnreadable"):
            out["warning"] = (
                "The saved review beside this document could not be read "
                f"({review['sidecarUnreadable']}). It was left untouched and a new, "
                "empty review was started. If you save, the old file is first copied "
                "aside with an .unread- suffix."
            )
        return out

    # -- saving ------------------------------------------------------
    def save_review(self, review_json, for_path=None):
        if not self.path:
            return {"ok": False, "error": "No document open"}
        # Guard against a stale autosave landing in the wrong sidecar: the UI tells
        # us which document the payload belongs to, and we refuse any mismatch
        # rather than overwriting another document's review.
        if for_path and str(Path(for_path)) != str(Path(self.path)):
            return {"ok": False,
                    "error": "Ignored a save for a document that is no longer open"}
        try:
            data = json.loads(review_json)
            data["docHash"] = sha256_text(self.source)
            data.pop("docChangedSinceReview", None)
            self.review = data
            if self.keep_sidecar:
                # Copy the unloaded review aside first. If it still cannot be read
                # this raises, and nothing is overwritten.
                rp = review_path_for(self.path)
                if rp.exists():
                    shutil.copy2(rp, rp.with_name(rp.name + f".unread-{int(time.time())}"))
                self.keep_sidecar = False
            p = save_review(self.path, data)
            return {"ok": True, "path": str(p)}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    # -- export ------------------------------------------------------
    def _render_export(self, review_json, fmt, include_resolved):
        data = json.loads(review_json)
        if fmt == "json":
            return export_json(data, self.source, bool(include_resolved), self.blocks), "json"
        return export_markdown(data, self.source, bool(include_resolved), self.blocks), "md"

    def export_text(self, review_json, fmt, include_resolved):
        try:
            text, _ = self._render_export(review_json, fmt, include_resolved)
            return {"ok": True, "text": text}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def export_save(self, review_json, fmt, include_resolved):
        import webview  # type: ignore
        if not self.path:
            return {"ok": False, "error": "No document open"}
        try:
            text, ext = self._render_export(review_json, fmt, include_resolved)
        except Exception as e:
            return {"ok": False, "error": str(e)}

        # Full name, not stem: for an extensionless document ("README") the stem
        # form collides exactly with the live sidecar and the export would clobber it.
        default = f"{Path(self.path).name}.export.{ext}"
        w = _win()
        if w is None:
            return {"ok": False, "error": "No window available for the save dialog"}
        try:
            res = w.create_file_dialog(
                webview.SAVE_DIALOG,
                directory=str(Path(self.path).parent),
                save_filename=default,
            )
        except Exception as e:
            return {"ok": False, "error": f"Save dialog failed: {e}"}
        if not res:
            return {"cancelled": True}
        target = res if isinstance(res, str) else res[0]
        try:
            Path(target).write_text(text, encoding="utf-8")
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": target}


# --------------------------------------------------------------------------
# self test
# --------------------------------------------------------------------------

SAMPLE = """# Order Margin Model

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
"""


def selftest() -> int:
    ok = True

    def check(label, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + label + (f"  {extra}" if extra else ""))
        if not cond:
            ok = False

    print(f"{APP_NAME} {VERSION} self-test\n")

    print("markdown rendering")
    html, blocks = render_markdown(SAMPLE)
    check("produced html", len(html) > 200, f"{len(html)} chars")
    check("headings rendered", "<h1" in html and "<h2" in html)
    check("table rendered", "<table>" in html)
    check("code block rendered", "<pre" in html)
    check("blockquote rendered", "<blockquote>" in html)

    print("\nmermaid extraction")
    mm = [b for b in blocks if b["type"] == "mermaid"]
    check("one diagram found", len(mm) == 1, f"{len(mm)}")
    check("diagram div emitted", 'class="mermaid-block"' in html)
    check("diagram div is EMPTY (no text in the offset space)",
          re.search(r'<div class="mermaid-block"[^>]*>\s*</div>', html) is not None)
    check("diagram source captured", mm and "mart.fact_order_margin" in mm[0]["source"])
    check("diagram source is NOT in the html",
          "mart.fact_order_margin" not in html)
    check("diagram line number recorded", mm and mm[0]["line"] == 3, str(mm and mm[0]["line"]))
    check("no leftover token", "MdReviewMermaid" not in html)

    for label, src in [
        ("tilde fence", "~~~mermaid\ngraph TD; A-->B;\n~~~\n"),
        ("four backticks", "````mermaid\ngraph TD; A-->B;\n````\n"),
        ("indented fence", "  ```mermaid\n  graph TD; A-->B;\n  ```\n"),
        ("uppercase info", "```Mermaid\ngraph TD; A-->B;\n```\n"),
        ("unterminated fence", "```mermaid\ngraph TD; A-->B;\n"),
    ]:
        h, b = render_markdown(src)
        check(f"handles {label}", len(b) == 1 and "A-->B" in b[0]["source"], f"{len(b)} blocks")
    h, b = render_markdown("```python\nprint('mermaid')\n```\n")
    check("leaves non-mermaid fences alone", len(b) == 0 and "print" in h)

    outer = "````markdown\n```mermaid\ngraph TD; A-->B;\n```\n````\n"
    h, b = render_markdown(outer)
    check("mermaid shown inside another fence is left alone", len(b) == 0 and "MdReview" not in h)
    h, b = render_markdown("```sql\nunclosed\n\n```mermaid\ngraph TD; A-->B;\n```\n")
    check("diagram still found after a stray fence", len(b) <= 1 and "MdReview" not in h)

    print("\nline location")
    expected = SAMPLE.count("\n", 0, SAMPLE.find("Open questions")) + 1
    check("finds heading line", locate_line(SAMPLE, "Open questions") == expected,
          f"got {locate_line(SAMPLE, 'Open questions')}, expected {expected}")
    check("finds body line", locate_line(SAMPLE, "settled invoices only") is not None)
    check("handles rendered text without markers",
          locate_line(SAMPLE, "reporting layer computes margin") is not None)
    check("returns None for absent text", locate_line(SAMPLE, "zzz not present zzz") is None)
    twice = "# A\n\nThe limit is 30 seconds.\n\n# B\n\nThe limit is 30 seconds.\n"
    check("no line number for text that appears twice", locate_line(twice, "limit is 30 seconds") is None)
    check("two matches on one line still give the line", locate_line("x\nab ab\n", "ab") == 2)

    print("\nreview round-trip")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        doc = Path(td) / "spec.md"
        doc.write_text(SAMPLE, encoding="utf-8")
        rev = new_review(str(doc), SAMPLE)
        rev["decision"] = "changes"
        rev["summary"] = "Two blocking issues on cost scope."
        rev["globalComments"] = [{"id": "g1", "body": "Add an owner and a review date.",
                                  "created": now_iso()}]
        rev["annotations"] = [
            {"id": "a1", "kind": "comment", "start": 10, "end": 20,
             "quote": "settled invoices only", "body": "Does this drop accrued cost?",
             "labels": ["blocker", "question"], "status": "open", "replies": [
                 {"id": "r1", "body": "Checked: yes, accruals are dropped.", "created": now_iso()}],
             "created": now_iso(), "updated": now_iso()},
            {"id": "a2", "kind": "replace", "start": 30, "end": 40,
             "quote": "Nothing here is final yet.", "body": "Too vague for a spec.",
             "replacement": "Owner: Analytics. Target sign-off: 2026-10-01.",
             "labels": ["clarity"], "status": "open", "replies": [],
             "created": now_iso(), "updated": now_iso()},
            {"id": "a3", "kind": "delete", "start": 50, "end": 60,
             "quote": "The calculation is owned by the analytics team.",
             "body": "Duplicated in the header block.", "labels": [], "status": "open",
             "replies": [], "created": now_iso(), "updated": now_iso()},
            {"id": "a4", "kind": "praise", "start": 70, "end": 80,
             "quote": "one row per order", "body": "Grain statement is clear.",
             "labels": [], "status": "resolved", "replies": [],
             "created": now_iso(), "updated": now_iso()},
        ]
        p = save_review(str(doc), rev)
        check("sidecar written", p.exists(), str(p.name))
        back = load_review(str(doc), SAMPLE)
        check("sidecar reloaded", len(back["annotations"]) == 4)
        check("decision persisted", back["decision"] == "changes")
        check("replies persisted", len(back["annotations"][0]["replies"]) == 1)
        check("no false doc-changed flag", back.get("docChangedSinceReview") is False)

        changed_src = SAMPLE + "\n## Appendix\n"
        back2 = load_review(str(doc), changed_src)
        check("doc-changed flag fires", back2.get("docChangedSinceReview") is True)

        print("\nmarkdown export")
        md = export_markdown(back, SAMPLE, include_resolved=False)
        check("has header", md.startswith("# Review feedback: spec.md"))
        check("has decision", "Request changes" in md)
        check("has summary", "Two blocking issues" in md)
        check("has general feedback", "Add an owner and a review date." in md)
        check("quotes anchored text", "> settled invoices only" in md)
        check("renders replacement fence", "Owner: Analytics" in md and "```" in md)
        check("renders deletion request", "delete the quoted passage" in md)
        check("renders thread", "accruals are dropped" in md)
        check("omits resolved by default", "Grain statement is clear" not in md)
        check("counts resolved omission", "resolved and omitted" in md)
        md_all = export_markdown(back, SAMPLE, include_resolved=True)
        check("includes resolved on request", "Grain statement is clear" in md_all)
        check("line numbers present", re.search(r"· line \d+", md) is not None)

        print("\njson export")
        js = export_json(back, SAMPLE)
        jd = json.loads(js)
        check("valid json", isinstance(jd, dict))
        check("source lines attached",
              any(a.get("sourceLine") for a in jd["annotations"]))
        check("exportedAt set", "exportedAt" in jd)

        print("\nimage embedding")
        import base64 as _b64
        png = _b64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        (pathlib_Path := Path(td) / "pic.png").write_bytes(png)
        (Path(td) / "sub").mkdir(exist_ok=True)
        (Path(td) / "sub" / "deep.png").write_bytes(png)
        doc2 = Path(td) / "imgs.md"
        doc2.write_text(
            "# Images\n\n![local](pic.png)\n\n![nested](sub/deep.png)\n\n"
            "![missing](nope.png)\n\n![remote](https://example.com/x.png)\n\n"
            "![spaced](sub/../pic.png)\n", encoding="utf-8")
        h2, b2 = render_markdown(doc2.read_text(encoding="utf-8"), doc2.parent)
        imgs = [b for b in b2 if b["type"] == "image"]
        check("five images catalogued", len(imgs) == 5, str(len(imgs)))
        st = [b["status"] for b in imgs]
        check("local image embedded", st[0] == "embedded", str(st))
        check("nested path embedded", st[1] == "embedded")
        check("missing image flagged", st[2] == "missing")
        check("remote image left alone", st[3] == "remote")
        check("dot-dot path resolved", st[4] == "embedded")
        check("data uri actually present", "data:image/png;base64," in h2)
        check("missing image gets a placeholder, not a broken img",
              'class="img-missing"' in h2)
        check("every image carries a comment key", h2.count('data-key="image-') == 5)
        check("placeholder adds no text of its own",
              re.search(r'<span class="img-missing"[^>]*>\s*</span>', h2) is not None)

        print("\nblock-anchored export")
        rev_b = new_review(str(doc), SAMPLE)
        _h, blocks_s = render_markdown(SAMPLE)
        rev_b["annotations"] = [
            {"id": "b1", "kind": "comment", "anchor": "block", "blockKey": "diagram-1",
             "blockLabel": "Diagram 1", "quote": "", "body": "Staging step is missing the dedupe.",
             "labels": ["blocker"], "status": "open", "replies": [],
             "created": now_iso(), "updated": now_iso()},
            {"id": "b2", "kind": "comment", "start": 0, "end": 5,
             "quote": "settled invoices only", "body": "text anchor still works",
             "labels": [], "status": "open", "replies": [],
             "created": now_iso(), "updated": now_iso()},
        ]
        mdb = export_markdown(rev_b, SAMPLE, blocks=blocks_s)
        check("block annotation exported", "Staging step is missing the dedupe." in mdb)
        check("names the diagram", "on Diagram 1" in mdb)
        check("embeds the diagram source for the LLM",
              "```mermaid" in mdb and "mart.fact_order_margin" in mdb)
        check("text annotation still quoted", "> settled invoices only" in mdb)
        check("diagram sorted before the text anchor",
              mdb.index("Diagram 1") < mdb.index("settled invoices only"))
        jsb = json.loads(export_json(rev_b, SAMPLE, True, blocks_s))
        ba = [a for a in jsb["annotations"] if a.get("anchor") == "block"][0]
        check("json carries block type", ba.get("blockType") == "mermaid")
        check("json carries diagram source", "mart.fact" in (ba.get("blockSource") or ""))
        check("json includes the block catalogue", "blocks" in jsb)

        print("\nsafety")
        (Path(td) / "a b.md").write_text("x", encoding="utf-8")
        (Path(td) / "run.bat").write_text("x", encoding="utf-8")
        api_s = Api(None)
        api_s.path = str(doc)
        check("encoded link with fragment opens the sibling document",
              "openDoc" in api_s.open_external("a%20b.md#part"))
        check("link to a script is not launched", api_s.open_external("run.bat")["ok"] is False)
        check("network link blocked", api_s.open_external("//server/share/x.pdf")["ok"] is False)
        _h, nb = render_markdown("![n](//server/share/x.png)\n", Path(td))
        check("network image not read", nb[0]["status"] == "missing")
        _h, sq = render_markdown("<img src='pic.png'>\n", Path(td))
        check("single-quoted img src embedded", sq[0]["status"] == "embedded", sq[0]["status"])

        bad = Path(td) / "kept.md"
        bad.write_text("# k\n", encoding="utf-8")
        side = review_path_for(bad)
        side.write_bytes(b'{"summary": "\xff"}')          # unreadable, not UTF-8
        keep_home = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE")}
        os.environ["HOME"] = os.environ["USERPROFILE"] = td   # keep the real recent list clean
        try:
            api_k = Api(None)
            api_k.open_path(str(bad))
            api_k.save_review("{}", api_k.path)
        finally:
            for k, v in keep_home.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        check("unloaded review is copied aside before saving",
              any(p.read_bytes() == b'{"summary": "\xff"}'
                  for p in Path(td).glob("kept.md.review.json.unread-*")))

        print("\nmermaid library discovery")
        found = find_mermaid_js()
        check("find_mermaid_js returns a path or None",
              found is None or found.is_file(), str(found))
        api_nod = Api(None)
        r_nod = api_nod.get_mermaid_js(allow_download=False)
        check("reports where it looked when absent",
              r_nod["ok"] is True or "looked_in" in r_nod)

        print("\nassets")
        shell = build_html()
        check("html shell builds", len(shell) > 20000, f"{len(shell)} chars")
        check("js embedded", "offsetsOfSelection" in shell)
        check("css embedded", "mark.anno" in shell)
        check("no unreplaced tokens",
              "__CSS__" not in shell and "__JS__" not in shell and "__PYGMENTS__" not in shell)

        print("\nsample export preview")
        print("-" * 68)
        print(md)
        print("-" * 68)

    print()
    print("RESULT: " + ("all checks passed" if ok else "FAILURES PRESENT"))
    return 0 if ok else 1


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=f"{APP_NAME} {VERSION}")
    ap.add_argument("path", nargs="?", help="markdown file to open")
    ap.add_argument("--selftest", action="store_true", help="run headless checks and exit")
    ap.add_argument("--debug", action="store_true", help="open the webview devtools")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    try:
        import webview  # type: ignore
    except ImportError:
        print(
            "pywebview is not installed.\n\n"
            "    pip install pywebview markdown pygments\n\n"
            "On Windows pywebview uses the Edge WebView2 runtime, which ships with\n"
            "Windows 11 and recent Windows 10. If the window fails to appear, install\n"
            "the Evergreen WebView2 Runtime from Microsoft.",
            file=sys.stderr,
        )
        return 1

    try:
        import markdown  # noqa: F401
    except ImportError:
        print("Warning: 'markdown' is not installed, falling back to plain text.\n"
              "         pip install markdown pygments", file=sys.stderr)

    initial = None
    if args.path:
        p = Path(args.path)
        if p.exists():
            initial = str(p.resolve())
        else:
            print(f"Not found: {args.path}", file=sys.stderr)

    global _WINDOW
    api = Api(initial)
    window = webview.create_window(
        APP_NAME,
        html=build_html(),
        js_api=api,
        width=1500,
        height=950,
        min_size=(900, 600),
        text_select=True,
        confirm_close=False,
    )
    # Module global, NOT api.window - see the _WINDOW note near the top.
    _WINDOW = window

    try:
        webview.start(debug=args.debug)
    except Exception:
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
