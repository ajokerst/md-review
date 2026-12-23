//! MD Review - a markdown viewer and review tool (Rust rebuild of mdreview.py).
//!
//!     mdreview.exe                 opens a file picker
//!     mdreview.exe notes.md        opens that file
//!     mdreview.exe --selftest      headless checks, no window
//!     mdreview.exe --debug         opens with devtools
#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod api;
mod assets;
mod core;
mod platform;
mod selftest;

#[cfg(windows)]
mod gui;

use std::io::{BufRead, Write};
use std::path::PathBuf;

struct Args {
    path: Option<String>,
    selftest: bool,
    debug: bool,
    dev_bridge: bool,
    dev_html: Option<String>,
}

fn usage() -> String {
    format!(
        "{} {}\n\nusage: mdreview [-h] [--selftest] [--debug] [path]\n\n\
         positional arguments:\n  path        markdown file to open\n\n\
         options:\n  -h, --help  show this help message and exit\n  \
         --selftest  run headless checks and exit\n  --debug     open the webview devtools",
        core::APP_NAME,
        core::VERSION
    )
}

fn parse_args() -> Result<Args, String> {
    let mut a = Args { path: None, selftest: false, debug: false, dev_bridge: false, dev_html: None };
    let mut it = std::env::args().skip(1);
    while let Some(x) = it.next() {
        match x.as_str() {
            "--selftest" => a.selftest = true,
            "--debug" => a.debug = true,
            "-h" | "--help" => return Err(usage()),
            // Test hooks, not part of the user interface: drive the real API over
            // stdin/stdout, or write out the page, so a browser harness can test both.
            "--dev-bridge" => a.dev_bridge = true,
            "--dev-html" => a.dev_html = it.next(),
            s if s.starts_with("--") => return Err(format!("unrecognized argument: {s}\n\n{}", usage())),
            _ if a.path.is_none() => a.path = Some(x),
            _ => return Err(format!("unrecognized argument: {x}\n\n{}", usage())),
        }
    }
    Ok(a)
}

#[cfg(windows)]
fn attach_parent_console() {
    // A windowed exe has no console. Borrow the one we were started from, if any, so
    // --selftest and error messages print when run from a terminal.
    unsafe {
        windows_sys::Win32::System::Console::AttachConsole(windows_sys::Win32::System::Console::ATTACH_PARENT_PROCESS);
    }
}

fn dev_bridge(initial: Option<String>) -> i32 {
    let mut st = api::ApiState::new(initial);
    let stdin = std::io::stdin();
    let mut out = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let msg: serde_json::Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(e) => {
                let _ = writeln!(out, "{}", serde_json::json!({"id": null, "ok": false, "result": e.to_string()}));
                continue;
            }
        };
        let id = msg["id"].clone();
        let method = msg["method"].as_str().unwrap_or("").to_string();
        let args = msg["args"].as_array().cloned().unwrap_or_default();
        let reply = match st.dispatch(&method, &args) {
            Ok(v) => serde_json::json!({"id": id, "ok": true, "result": v}),
            Err(e) => serde_json::json!({"id": id, "ok": false, "result": e}),
        };
        let _ = writeln!(out, "{reply}");
        let _ = out.flush();
    }
    0
}

fn main() {
    #[cfg(windows)]
    attach_parent_console();

    let args = match parse_args() {
        Ok(a) => a,
        Err(msg) => {
            eprintln!("{msg}");
            std::process::exit(2);
        }
    };

    if args.selftest {
        std::process::exit(selftest::selftest());
    }
    if let Some(out) = args.dev_html {
        std::fs::write(out, assets::build_html()).expect("write html");
        return;
    }

    let mut initial = None;
    if let Some(p) = &args.path {
        let pb = PathBuf::from(p);
        if pb.exists() {
            initial = Some(dunce::canonicalize(&pb).unwrap_or(pb).to_string_lossy().into_owned());
        } else {
            eprintln!("Not found: {p}");
        }
    }

    if args.dev_bridge {
        std::process::exit(dev_bridge(initial));
    }

    #[cfg(windows)]
    {
        if let Err(e) = gui::run(initial, args.debug) {
            eprintln!("{e}");
            gui::fatal_box(&e);
            std::process::exit(1);
        }
    }
    #[cfg(not(windows))]
    {
        let _ = (initial, args.debug);
        eprintln!("The window is Windows-only in this build. Use --selftest here.");
        std::process::exit(1);
    }
}
