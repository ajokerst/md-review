//! The window: tao for the native window, wry for the Edge WebView2 control.
//!
//! Calls from the page arrive over wry's IPC channel. Anything that needs a
//! dialog runs on the UI thread *after* the WebView2 callback has returned (a
//! modal dialog inside a WebView2 event handler re-enters it). Everything that
//! touches the open document runs on one worker thread, in call order, so an
//! autosave can never overtake an open or another save.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tao::dpi::LogicalSize;
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::window::WindowBuilder;
use wry::{NewWindowResponse, WebViewBuilder};

use crate::api::{self, ApiState};
use crate::assets::{build_html, BRIDGE_JS};
use crate::core::{truthy, APP_NAME};

enum UserEvent {
    Call(String),
    Reply { id: Value, ok: bool, payload: Value },
    Exit,
}

enum Job {
    Dispatch { id: Value, method: String, args: Vec<Value> },
    OpenPath { id: Value, path: String },
    /// Queued behind the final save on close; exits once everything before it ran.
    Exit,
}

fn lock(state: &Mutex<ApiState>) -> std::sync::MutexGuard<'_, ApiState> {
    state.lock().unwrap_or_else(|e| e.into_inner())
}

fn is_external(url: &str) -> bool {
    let low = url.to_lowercase();
    low.starts_with("http://") || low.starts_with("https://") || low.starts_with("mailto:")
}

pub fn fatal_box(msg: &str) {
    let _ = rfd::MessageDialog::new()
        .set_title(APP_NAME)
        .set_level(rfd::MessageLevel::Error)
        .set_description(format!(
            "{msg}\n\nMD Review uses the Microsoft Edge WebView2 runtime, which ships with \
             Windows 11 and current Windows 10. If the window never appears, install the \
             Evergreen WebView2 Runtime from Microsoft."
        ))
        .show();
}

pub fn run(initial: Option<String>, debug: bool) -> Result<(), String> {
    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy: EventLoopProxy<UserEvent> = event_loop.create_proxy();

    let window = WindowBuilder::new()
        .with_title(APP_NAME)
        .with_inner_size(LogicalSize::new(1500.0, 950.0))
        .with_min_inner_size(LogicalSize::new(900.0, 600.0))
        .build(&event_loop)
        .map_err(|e| format!("Could not create the window: {e}"))?;

    let state = Arc::new(Mutex::new(ApiState::new(initial)));

    // One worker, in order, for everything that reads or writes the document state.
    let (job_tx, job_rx) = mpsc::channel::<Job>();
    {
        let state = state.clone();
        let proxy = proxy.clone();
        std::thread::spawn(move || {
            for job in job_rx {
                let (id, res) = match job {
                    Job::Dispatch { id, method, args } => (id, lock(&state).dispatch(&method, &args)),
                    Job::OpenPath { id, path } => (id, Ok(lock(&state).open_path(&path))),
                    Job::Exit => {
                        let _ = proxy.send_event(UserEvent::Exit);
                        continue;
                    }
                };
                let (ok, payload) = match res {
                    Ok(v) => (true, v),
                    Err(e) => (false, Value::String(e)),
                };
                let _ = proxy.send_event(UserEvent::Reply { id, ok, payload });
            }
        });
    }

    let ipc_proxy = proxy.clone();
    let nav_started = Arc::new(AtomicBool::new(false));
    let webview = WebViewBuilder::new()
        .with_initialization_script(BRIDGE_JS)
        .with_html(build_html())
        .with_devtools(debug)
        .with_ipc_handler(move |req: wry::http::Request<String>| {
            let _ = ipc_proxy.send_event(UserEvent::Call(req.body().clone()));
        })
        // The page is a string with no origin. Nothing may navigate the window away
        // from it: links go to the real browser, everything else is refused.
        .with_navigation_handler(move |url: String| {
            if !nav_started.swap(true, Ordering::SeqCst) {
                return true;
            }
            if url.starts_with("about:") || url.starts_with("data:") {
                return true;
            }
            if is_external(&url) {
                let _ = crate::platform::open_with_shell(&url);
            }
            false
        })
        .with_new_window_req_handler(|url: String, _features| {
            if is_external(&url) {
                let _ = crate::platform::open_with_shell(&url);
            }
            NewWindowResponse::Deny
        })
        .build(&window)
        .map_err(|e| format!("Could not start the WebView2 control: {e}"))?;

    if debug {
        webview.open_devtools();
    }

    let mut closing = false;
    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            // Closing: flush a pending autosave first. The page posts the save, then a
            // close marker; the worker handles them in order and only then do we exit.
            // A save that is still debouncing when the window closes is not lost.
            Event::WindowEvent { event: WindowEvent::CloseRequested, .. } => {
                if closing {
                    *control_flow = ControlFlow::Exit;
                    return;
                }
                closing = true;
                window.set_visible(false);
                let flushed = webview.evaluate_script(
                    "try { flushSave(); } catch (e) {} \
                     window.ipc.postMessage(JSON.stringify({id: 0, method: '__close', args: []}));",
                );
                if flushed.is_err() {
                    *control_flow = ControlFlow::Exit;
                    return;
                }
                let proxy = proxy.clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_secs(4)); // never hang on exit
                    let _ = proxy.send_event(UserEvent::Exit);
                });
            }
            Event::UserEvent(UserEvent::Exit) => {
                *control_flow = ControlFlow::Exit;
            }
            Event::UserEvent(UserEvent::Reply { id, ok, payload }) => {
                let js = format!(
                    "window.__mdreviewResolve({}, {}, {});",
                    id,
                    ok,
                    serde_json::to_string(&payload).unwrap_or_else(|_| "null".into())
                );
                let _ = webview.evaluate_script(&js);
            }
            Event::UserEvent(UserEvent::Call(body)) => {
                let msg: Value = serde_json::from_str(&body).unwrap_or(Value::Null);
                let id = msg["id"].clone();
                let method = msg["method"].as_str().unwrap_or("").to_string();
                let args = msg["args"].as_array().cloned().unwrap_or_default();
                let reply = |ok: bool, payload: Value| {
                    let _ = proxy.send_event(UserEvent::Reply { id: id.clone(), ok, payload });
                };
                match method.as_str() {
                    "__close" => {
                        let _ = job_tx.send(Job::Exit);
                    }
                    "open_file" => {
                        let picked = rfd::FileDialog::new()
                            .set_title("Open")
                            .add_filter("Markdown and text", &["md", "markdown", "mdx", "txt", "mkd", "mdown"])
                            .add_filter("All files", &["*"])
                            .set_parent(&window)
                            .pick_file();
                        match picked {
                            None => reply(true, json!({"cancelled": true})),
                            Some(p) => {
                                let _ = job_tx.send(Job::OpenPath { id: id.clone(), path: p.to_string_lossy().into_owned() });
                            }
                        }
                    }
                    "export_save" => {
                        let prepared = lock(&state).prepare_export(&args);
                        match prepared {
                            Err(v) => reply(true, v),
                            Ok((text, default_name, dir)) => {
                                let target = rfd::FileDialog::new()
                                    .set_title("Save export")
                                    .set_directory(&dir)
                                    .set_file_name(default_name)
                                    .set_parent(&window)
                                    .save_file();
                                match target {
                                    None => reply(true, json!({"cancelled": true})),
                                    Some(t) => reply(true, api::write_export(&t, &text)),
                                }
                            }
                        }
                    }
                    // The library is several MB and may be downloaded; keep it off
                    // the document queue so a slow fetch never holds up a save.
                    "get_mermaid_js" => {
                        let allow = args.first().map(|v| truthy(Some(v))).unwrap_or(true);
                        let proxy = proxy.clone();
                        let id = id.clone();
                        std::thread::spawn(move || {
                            let payload = api::get_mermaid_js(allow);
                            let _ = proxy.send_event(UserEvent::Reply { id, ok: true, payload });
                        });
                    }
                    _ => {
                        let _ = job_tx.send(Job::Dispatch { id: id.clone(), method, args });
                    }
                }
            }
            _ => {}
        }
    });
}
