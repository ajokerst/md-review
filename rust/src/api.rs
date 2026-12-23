//! The JS-facing API. Method names, arguments and return shapes match the
//! original pywebview `Api` class exactly, because the page script is unchanged.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::core::*;

#[derive(Default)]
pub struct ApiState {
    pub path: Option<String>,
    pub source: String,
    pub review: Option<Value>,
    pub blocks: Vec<Value>,
    pub initial_path: Option<String>,
    /// True while the sidecar on disk holds a review that could not be loaded.
    pub keep_sidecar: bool,
}

pub type Reply = Result<Value, String>;

fn arg<'a>(args: &'a [Value], i: usize) -> Option<&'a Value> {
    args.get(i)
}

fn arg_str(args: &[Value], i: usize) -> String {
    match args.get(i) {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

impl ApiState {
    pub fn new(initial_path: Option<String>) -> Self {
        ApiState { initial_path, ..Default::default() }
    }

    /// Methods that need no window. Dialog methods are handled by the GUI layer,
    /// which calls `open_path` / `prepare_export` / `write_export` around its dialog.
    pub fn dispatch(&mut self, method: &str, args: &[Value]) -> Reply {
        match method {
            "ping" => Ok(json!({"ok": true, "app": APP_NAME, "version": VERSION})),
            "startup" => Ok(self.startup()),
            "get_mermaid_js" => {
                let allow = arg(args, 0).map(|v| truthy(Some(v))).unwrap_or(true);
                Ok(get_mermaid_js(allow))
            }
            "open_external" => Ok(self.open_external(&arg_str(args, 0))),
            "set_setting" => {
                let key = arg_str(args, 0);
                let value = arg(args, 1).cloned().unwrap_or(Value::Null);
                let mut s = load_settings();
                s[key.as_str()] = value;
                save_settings(&s);
                Ok(json!({"ok": true}))
            }
            "open_path" => Ok(self.open_path(&arg_str(args, 0))),
            "save_review" => {
                let for_path = match arg(args, 1) {
                    Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
                    _ => None,
                };
                Ok(self.save_review(&arg_str(args, 0), for_path.as_deref()))
            }
            "export_text" => {
                let inc = truthy(arg(args, 2));
                Ok(match self.render_export(&arg_str(args, 0), &arg_str(args, 1), inc) {
                    Ok((text, _)) => json!({"ok": true, "text": text}),
                    Err(e) => json!({"ok": false, "error": e}),
                })
            }
            "open_file" | "export_save" => {
                Ok(json!({"ok": false, "error": "No window available for the file dialog"}))
            }
            other => Err(format!("Unknown API method: {other}")),
        }
    }

    // -- lifecycle ---------------------------------------------------
    pub fn startup(&mut self) -> Value {
        let s = load_settings();
        // No exists() sweep here: a stale entry on a disconnected network drive
        // blocks on stat() for the SMB timeout, and startup() is what the UI waits
        // on. Missing files are reported when the user clicks one.
        let mut out = json!({
            "ok": true,
            "theme": s.get("theme").cloned().unwrap_or(json!("light")),
            "zoom": s.get("zoom").cloned().unwrap_or(json!(17)),
            "recent": s.get("recent").cloned().unwrap_or(json!([])),
            "doc": null,
        });
        if let Some(p) = self.initial_path.clone() {
            out["doc"] = self.open_path(&p);
        }
        out
    }

    /// Open a document link in the user's real browser, never in this window.
    pub fn open_external(&self, href: &str) -> Value {
        let low = href.trim().to_lowercase();
        if low.starts_with("http://") || low.starts_with("https://") || low.starts_with("mailto:") {
            return match crate::platform::open_with_shell(href) {
                Ok(_) => json!({"ok": true}),
                Err(e) => json!({"ok": false, "error": e}),
            };
        }
        if ["javascript:", "data:", "vbscript:", "file:"].iter().any(|p| low.starts_with(p)) {
            return json!({"ok": false, "error": "That link type is blocked"});
        }
        // Relative link: resolve against the document's own folder.
        let Some(doc) = &self.path else {
            return json!({"ok": false, "error": "Nowhere to resolve that link"});
        };
        let rel = unquote(href.trim().split('#').next().unwrap_or("").split('?').next().unwrap_or(""));
        if is_network_path(&rel) {
            return json!({"ok": false, "error": "Links to network paths are blocked"});
        }
        let joined = Path::new(doc).parent().unwrap_or(Path::new(".")).join(&rel);
        match dunce::canonicalize(&joined) {
            Ok(target) => {
                let ext = target
                    .extension()
                    .map(|e| format!(".{}", e.to_string_lossy().to_lowercase()))
                    .unwrap_or_default();
                if DOC_EXTS.contains(&ext.as_str()) && target.is_file() {
                    return json!({"ok": true, "openDoc": target.to_string_lossy()});
                }
                if !target.is_dir() && !SAFE_LINK_EXTS.contains(&ext.as_str()) {
                    let kind = if ext.is_empty() { "this kind of" } else { ext.as_str() };
                    return json!({"ok": false,
                        "error": format!("Blocked: MD Review does not launch {kind} files")});
                }
                match crate::platform::open_with_shell(&target.to_string_lossy()) {
                    Ok(_) => json!({"ok": true}),
                    Err(e) => json!({"ok": false, "error": e}),
                }
            }
            Err(_) => json!({"ok": false, "error": format!("Not found: {href}")}),
        }
    }

    // -- opening -----------------------------------------------------
    pub fn open_path(&mut self, path: &str) -> Value {
        // Build the whole payload first, and only then commit self.path/self.source.
        // Committing early would leave the backend pointing at the new document while
        // the UI still holds the old one, and every later save would go to the wrong file.
        let p = PathBuf::from(path);
        if !p.exists() {
            return json!({"ok": false, "error": format!("Not found: {path}")});
        }
        let source = match std::fs::read(&p) {
            // BOM stripped: a leading U+FEFF makes the first heading parse as a paragraph.
            Ok(b) => decode_text_lossy(&b),
            Err(e) => {
                return json!({"ok": false,
                    "error": format!("Could not read file: {}: {e}", io_kind(&e))})
            }
        };

        let resolved = match dunce::canonicalize(&p) {
            Ok(r) => r.to_string_lossy().into_owned(),
            Err(e) => {
                return json!({"ok": false,
                    "error": format!("Could not prepare document: {}: {e}", io_kind(&e))})
            }
        };
        let existed = review_path_for(&p).exists();
        let review = load_review(&resolved, &source);
        let (html, blocks) = render_markdown(&source, p.parent());

        let name = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        self.path = Some(resolved.clone());
        self.source = source.clone();
        self.review = Some(review.clone());
        self.blocks = blocks.clone();
        self.keep_sidecar = truthy(review.get("sidecarUnreadable"))
            && review_path_for(Path::new(&resolved)).exists();
        push_recent(&resolved);

        let has_mermaid = blocks.iter().any(|b| b["type"] == "mermaid");
        let mut out = json!({
            "ok": true,
            "path": resolved,
            "name": name,
            "source": source,
            "html": html,
            "blocks": blocks,
            "hasMermaid": has_mermaid,
            "mermaidAvailable": find_mermaid_js().is_some(),
            "review": review,
            "reviewExisted": existed,
            "recent": load_settings().get("recent").cloned().unwrap_or(json!([])),
        });
        let broken: Vec<&Value> = self
            .blocks
            .iter()
            .filter(|b| b["type"] == "image" && b["status"] == "missing")
            .collect();
        if !broken.is_empty() {
            let names: Vec<String> = broken
                .iter()
                .take(4)
                .map(|b| {
                    let s = b["src"].as_str().unwrap_or("");
                    if s.is_empty() { "(no src)".to_string() } else { s.to_string() }
                })
                .collect();
            out["imageWarning"] = json!(format!(
                "{} image(s) could not be loaded from disk: {}{}",
                broken.len(),
                names.join(", "),
                if broken.len() > 4 { " and more" } else { "" }
            ));
        }
        if let Some(why) = self.review.as_ref().and_then(|r| r.get("sidecarUnreadable")).filter(|v| truthy(Some(v))) {
            out["warning"] = json!(format!(
                "The saved review beside this document could not be read ({}). It was left \
                 untouched and a new, empty review was started. If you save, the old file \
                 is first copied aside with an .unread- suffix.",
                py_str(Some(why))
            ));
        }
        out
    }

    // -- saving ------------------------------------------------------
    pub fn save_review(&mut self, review_json: &str, for_path: Option<&str>) -> Value {
        let Some(path) = self.path.clone() else {
            return json!({"ok": false, "error": "No document open"});
        };
        // Guard against a stale autosave landing in the wrong sidecar: the UI tells
        // us which document the payload belongs to, and we refuse any mismatch
        // rather than overwriting another document's review.
        if let Some(fp) = for_path {
            if Path::new(fp) != Path::new(&path) {
                return json!({"ok": false,
                    "error": "Ignored a save for a document that is no longer open"});
            }
        }
        let mut data: Value = match serde_json::from_str(review_json) {
            Ok(v @ Value::Object(_)) => v,
            Ok(_) => return json!({"ok": false, "error": "TypeError: review is not a JSON object"}),
            Err(e) => return json!({"ok": false, "error": format!("JSONDecodeError: {e}")}),
        };
        data["docHash"] = json!(sha256_text(&self.source));
        data.as_object_mut().unwrap().shift_remove("docChangedSinceReview");
        if self.keep_sidecar {
            // Copy the unloaded review aside first. If it still cannot be read,
            // stop here so nothing is overwritten.
            let rp = review_path_for(Path::new(&path));
            if rp.exists() {
                let stamp = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_secs())
                    .unwrap_or(0);
                let mut aside = rp.clone().into_os_string();
                aside.push(format!(".unread-{stamp}"));
                if let Err(e) = std::fs::copy(&rp, aside) {
                    return json!({"ok": false, "error": format!("{}: {e}", io_kind(&e))});
                }
            }
            self.keep_sidecar = false;
        }
        match save_review(&path, &mut data) {
            Ok(p) => {
                self.review = Some(data);
                json!({"ok": true, "path": p.to_string_lossy()})
            }
            Err(e) => json!({"ok": false, "error": e}),
        }
    }

    // -- export ------------------------------------------------------
    pub fn render_export(&self, review_json: &str, fmt: &str, include_resolved: bool) -> Result<(String, &'static str), String> {
        let data: Value = serde_json::from_str(review_json).map_err(|e| e.to_string())?;
        if fmt == "json" {
            Ok((export_json(&data, &self.source, include_resolved, &self.blocks)?, "json"))
        } else {
            Ok((export_markdown(&data, &self.source, include_resolved, &self.blocks)?, "md"))
        }
    }

    /// Everything export_save needs before its dialog: the text, the default file
    /// name and the folder to start in.
    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn prepare_export(&self, args: &[Value]) -> Result<(String, String, PathBuf), Value> {
        let Some(path) = &self.path else {
            return Err(json!({"ok": false, "error": "No document open"}));
        };
        let inc = truthy(arg(args, 2));
        let (text, ext) = self
            .render_export(&arg_str(args, 0), &arg_str(args, 1), inc)
            .map_err(|e| json!({"ok": false, "error": e}))?;
        // Full name, not stem: for an extensionless document ("README") the stem
        // form collides exactly with the live sidecar and the export would clobber it.
        let p = Path::new(path);
        let name = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
        let dir = p.parent().map(|d| d.to_path_buf()).unwrap_or_else(|| PathBuf::from("."));
        Ok((text, format!("{name}.export.{ext}"), dir))
    }
}

#[cfg_attr(not(windows), allow(dead_code))]
pub fn write_export(target: &Path, text: &str) -> Value {
    match std::fs::write(target, text) {
        Ok(_) => json!({"ok": true, "path": target.to_string_lossy()}),
        Err(e) => json!({"ok": false, "error": e.to_string()}),
    }
}

/// Hand the mermaid library to the page.
///
/// The page has no base URL, so it cannot load a script by path or URL. The
/// source text is passed across the bridge and injected once, only for
/// documents that actually contain a diagram.
pub fn get_mermaid_js(allow_download: bool) -> Value {
    let looked: Vec<String> = mermaid_candidates().iter().map(|c| c.to_string_lossy().into_owned()).collect();
    let mut p = find_mermaid_js();
    if p.is_none() && allow_download {
        match download_mermaid() {
            Ok(t) => p = Some(t),
            Err(e) => return json!({"ok": false, "error": e, "looked_in": looked, "url": MERMAID_URL}),
        }
    }
    let Some(p) = p else {
        return json!({"ok": false, "error": "mermaid.min.js not found", "looked_in": looked, "url": MERMAID_URL});
    };
    match std::fs::read(&p) {
        Ok(b) => json!({"ok": true, "path": p.to_string_lossy(), "js": String::from_utf8_lossy(&b)}),
        Err(e) => json!({"ok": false, "error": format!("{}: {e}", io_kind(&e)), "path": p.to_string_lossy()}),
    }
}
