//! The two OS touch points outside the window: shell-open and an HTTPS fetch.

#[cfg(windows)]
pub fn open_with_shell(target: &str) -> Result<(), String> {
    open::that_detached(target).map_err(|e| format!("OSError: {e}"))
}

#[cfg(not(windows))]
pub fn open_with_shell(_target: &str) -> Result<(), String> {
    Err("Opening links is only supported on Windows in this build".into())
}

/// HTTPS GET using the Windows certificate store (schannel), so it works behind a
/// TLS-inspecting proxy the same way the browser does.
#[cfg(windows)]
pub fn http_get(url: &str, timeout_secs: u64) -> Result<Vec<u8>, String> {
    use std::io::Read;
    let tls = native_tls::TlsConnector::new().map_err(|e| format!("TLS setup failed: {e}"))?;
    let mut builder = ureq::AgentBuilder::new()
        .tls_connector(std::sync::Arc::new(tls))
        .timeout(std::time::Duration::from_secs(timeout_secs));
    if let Some(proxy) = ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"]
        .iter()
        .find_map(|k| std::env::var(k).ok().filter(|v| !v.is_empty()))
        .and_then(|p| ureq::Proxy::new(p).ok())
    {
        builder = builder.proxy(proxy);
    }
    let resp = builder.build().get(url).call().map_err(|e| format!("URLError: {e}"))?;
    let mut buf = Vec::new();
    resp.into_reader()
        .take(64 * 1024 * 1024)
        .read_to_end(&mut buf)
        .map_err(|e| format!("OSError: {e}"))?;
    Ok(buf)
}

#[cfg(not(windows))]
pub fn http_get(_url: &str, _timeout_secs: u64) -> Result<Vec<u8>, String> {
    Err("Downloading is only supported on Windows in this build".into())
}
