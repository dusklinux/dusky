//! Runtime Hyprland IPC socket discovery, layer blur rule control, and focused-monitor query.

use serde_json::Value;
use std::env;
use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::FileTypeExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

const HYPR_IPC_TIMEOUT: Duration = Duration::from_millis(250);
const MAX_RESPONSE_BYTES: usize = 256 * 1024;

/// Discovers the active Hyprland command socket from runtime environment variables.
pub fn find_socket() -> Option<PathBuf> {
    let runtime = env::var_os("XDG_RUNTIME_DIR").filter(|v| !v.is_empty())?;
    let signature = env::var_os("HYPRLAND_INSTANCE_SIGNATURE").filter(|v| !v.is_empty())?;
    let path = PathBuf::from(runtime)
        .join("hypr")
        .join(signature)
        .join(".socket.sock");
    let meta = fs::metadata(&path).ok()?;
    meta.file_type().is_socket().then_some(path)
}

/// Sends a single Hyprland IPC command to `sock_path` and returns its bounded UTF-8 response.
pub fn send_command_to(sock_path: &Path, command: &str) -> Option<String> {
    let mut stream = UnixStream::connect(sock_path).ok()?;
    let _ = stream.set_write_timeout(Some(HYPR_IPC_TIMEOUT));
    let _ = stream.set_read_timeout(Some(HYPR_IPC_TIMEOUT));
    stream.write_all(command.as_bytes()).ok()?;
    let _ = stream.flush();

    let mut buf = Vec::new();
    let mut limited = stream.take(MAX_RESPONSE_BYTES as u64);
    limited.read_to_end(&mut buf).ok()?;
    Some(String::from_utf8_lossy(&buf).into_owned())
}

/// Builds the Hyprland Lua `hl.layer_rule` command for the visualizer namespace.
///
/// Uses `ignore_alpha = 0.5` when blur is enabled so backdrop blur hugs dense
/// visualizer bodies without activating on soft bloom halos or anti-aliased edges.
pub fn format_blur_rule_command(namespace: &str, glass_blur: bool) -> String {
    let safe_ns: String = namespace
        .chars()
        .filter(|&c| c != '"' && c != '\\' && c != '\n' && c != '\r' && c != '\0')
        .collect();
    if glass_blur {
        format!(
            "eval hl.layer_rule({{ name = \"dusky_waves_blur\", match = {{ namespace = \"{safe_ns}\" }}, blur = true, ignore_alpha = 0.5 }})"
        )
    } else {
        format!(
            "eval hl.layer_rule({{ name = \"dusky_waves_blur\", match = {{ namespace = \"{safe_ns}\" }}, blur = false }})"
        )
    }
}

/// Applies or clears the Hyprland `dusky_waves_blur` layer rule on the live session.
pub fn apply_blur_rule(namespace: &str, glass_blur: bool) -> bool {
    let Some(sock) = find_socket() else {
        return false;
    };
    let cmd = format_blur_rule_command(namespace, glass_blur);
    send_command_to(&sock, &cmd).is_some_and(|resp| resp.trim() == "ok")
}

/// Queries Hyprland `j/monitors` once to find the currently focused output connector name.
pub fn focused_monitor_name() -> Option<String> {
    let sock = find_socket()?;
    let raw = send_command_to(&sock, "j/monitors")?;
    parse_focused_monitor_name(&raw)
}

/// Extracts the focused monitor's `name` field from a `j/monitors` JSON payload.
pub fn parse_focused_monitor_name(raw: &str) -> Option<String> {
    let value: Value = serde_json::from_str(raw).ok()?;
    let list = value.as_array()?;
    list.iter().find_map(|entry| {
        let focused = entry.get("focused")?.as_bool()?;
        if !focused {
            return None;
        }
        entry
            .get("name")?
            .as_str()
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::thread;

    static SOCK_SEQ: AtomicUsize = AtomicUsize::new(0);

    #[test]
    fn blur_rule_command_sanitizes_namespace_and_toggles_blur() {
        let on = format_blur_rule_command("dusky-waves", true);
        assert!(on.contains("name = \"dusky_waves_blur\""));
        assert!(on.contains("namespace = \"dusky-waves\""));
        assert!(on.contains("blur = true, ignore_alpha = 0.5"));

        let off = format_blur_rule_command("dusky\"waves\n", false);
        assert!(off.contains("namespace = \"duskywaves\""));
        assert!(off.contains("blur = false"));
    }

    #[test]
    fn parses_focused_monitor_from_hyprland_json() {
        let payload = r#"[
            {"name":"HDMI-A-1","focused":false},
            {"name":"DP-2","focused":true}
        ]"#;
        assert_eq!(parse_focused_monitor_name(payload), Some("DP-2".into()));
        assert_eq!(parse_focused_monitor_name("[]"), None);
        assert_eq!(parse_focused_monitor_name("invalid"), None);
    }

    #[test]
    fn send_command_round_trips_unix_socket() {
        let id = SOCK_SEQ.fetch_add(1, Ordering::Relaxed);
        let sock_path =
            env::temp_dir().join(format!("dusky-waves-hypr-{}-{id}.sock", std::process::id()));
        let _ = fs::remove_file(&sock_path);
        let listener = UnixListener::bind(&sock_path).unwrap();

        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut req = [0u8; 64];
            let n = stream.read(&mut req).unwrap();
            assert_eq!(&req[..n], b"j/monitors");
            stream
                .write_all(br#"[{"name":"eDP-1","focused":true}]"#)
                .unwrap();
        });

        let resp = send_command_to(&sock_path, "j/monitors").unwrap();
        assert_eq!(parse_focused_monitor_name(&resp), Some("eDP-1".into()));
        server.join().unwrap();
        let _ = fs::remove_file(&sock_path);
    }
}
