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
const HYPR_CURSOR_TIMEOUT: Duration = Duration::from_millis(15);
const MAX_RESPONSE_BYTES: usize = 256 * 1024;
const MAX_CURSOR_RESPONSE_BYTES: usize = 128;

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

fn send_command_bounded(
    sock_path: &Path,
    command: &str,
    timeout: Duration,
    max_bytes: usize,
) -> Option<String> {
    let mut stream = UnixStream::connect(sock_path).ok()?;
    let _ = stream.set_write_timeout(Some(timeout));
    let _ = stream.set_read_timeout(Some(timeout));
    stream.write_all(command.as_bytes()).ok()?;
    let _ = stream.flush();

    let mut buf = Vec::new();
    let mut limited = stream.take(max_bytes as u64);
    limited.read_to_end(&mut buf).ok()?;
    Some(String::from_utf8_lossy(&buf).into_owned())
}

/// Sends a single Hyprland IPC command to `sock_path` and returns its bounded UTF-8 response.
pub fn send_command_to(sock_path: &Path, command: &str) -> Option<String> {
    send_command_bounded(sock_path, command, HYPR_IPC_TIMEOUT, MAX_RESPONSE_BYTES)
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

/// Queries Hyprland `cursorpos` over a previously discovered command socket using a tight 15 ms timeout.
pub fn cursor_position_with(sock_path: &Path) -> Option<(f32, f32)> {
    let raw = send_command_bounded(
        sock_path,
        "cursorpos",
        HYPR_CURSOR_TIMEOUT,
        MAX_CURSOR_RESPONSE_BYTES,
    )?;
    parse_cursor_position(&raw)
}

/// Discovers the active Hyprland socket and queries global logical cursor coordinates.
pub fn cursor_position() -> Option<(f32, f32)> {
    let sock = find_socket()?;
    cursor_position_with(&sock)
}

/// Parses Hyprland `cursorpos` output (`"X, Y"`) into finite logical coordinates,
/// tolerating whitespace padding and negative multi-monitor offsets.
pub fn parse_cursor_position(raw: &str) -> Option<(f32, f32)> {
    let (x_raw, y_raw) = raw.split_once(',')?;
    if y_raw.contains(',') {
        return None;
    }
    let x = x_raw.trim().parse::<f32>().ok()?;
    let y = y_raw.trim().parse::<f32>().ok()?;
    (x.is_finite() && y.is_finite()).then_some((x, y))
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

    #[test]
    fn parses_cursor_position_with_whitespace_and_negative_offsets() {
        assert_eq!(parse_cursor_position("960, 540\n"), Some((960.0, 540.0)));
        assert_eq!(
            parse_cursor_position("  -1920 , -480  "),
            Some((-1920.0, -480.0))
        );
        assert_eq!(
            parse_cursor_position("123.5, -45.25"),
            Some((123.5, -45.25))
        );
        assert_eq!(parse_cursor_position("NaN, 10"), None);
        assert_eq!(parse_cursor_position("inf, 10"), None);
        assert_eq!(parse_cursor_position("10, 20, 30"), None);
        assert_eq!(parse_cursor_position("not-a-pos"), None);
        assert_eq!(parse_cursor_position(""), None);
    }

    #[test]
    fn cursor_position_with_round_trips_unix_socket() {
        let id = SOCK_SEQ.fetch_add(1, Ordering::Relaxed);
        let sock_path = env::temp_dir().join(format!(
            "dusky-waves-hypr-cursor-{}-{id}.sock",
            std::process::id()
        ));
        let _ = fs::remove_file(&sock_path);
        let listener = UnixListener::bind(&sock_path).unwrap();

        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut req = [0u8; 64];
            let n = stream.read(&mut req).unwrap();
            assert_eq!(&req[..n], b"cursorpos");
            stream.write_all(b"-640, 420\n").unwrap();
        });

        assert_eq!(cursor_position_with(&sock_path), Some((-640.0, 420.0)));
        server.join().unwrap();
        let _ = fs::remove_file(&sock_path);
    }
}
