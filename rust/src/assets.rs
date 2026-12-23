//! The page itself: HTML shell, stylesheet and script carried over verbatim from
//! mdreview.py (only three user-facing strings that named Python were reworded).

pub const CSS: &str = include_str!("../assets/app.css");
pub const JS: &str = include_str!("../assets/app.js");
pub const HTML_SHELL: &str = include_str!("../assets/shell.html");
#[cfg_attr(not(windows), allow(dead_code))]
pub const BRIDGE_JS: &str = include_str!("../assets/bridge.js");

pub fn build_html() -> String {
    HTML_SHELL
        .replace("__PYGMENTS__", &crate::core::code_css())
        .replace("__CSS__", CSS)
        .replace("__JS__", JS)
}
