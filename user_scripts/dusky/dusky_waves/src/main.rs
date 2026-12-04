//! Single-binary CLI entrypoint for Dusky Waves (`dusky_waves`).
//!
//! Dispatches between the Wayland layer-shell daemon, synchronous Unix-socket
//! control commands, configuration deployment/migration/reset, and fast
//! non-graphical `--help` / `--version` / `--config` queries.

use dusky_waves::config::{
    APP_NAME, DEFAULT_LAYER_NAMESPACE, DeployOutcome, config_file, control_socket_path,
    deploy_or_migrate_config, legacy_config_file,
};
use dusky_waves::daemon::{self, DaemonOptions};
use dusky_waves::ipc::{IpcCommand, IpcResponse, dispatch_client_command};
use std::env;
use std::ffi::OsString;
use std::process::ExitCode;

/// Resolved top-level CLI action parsed from process arguments.
#[derive(Debug, Clone, PartialEq, Eq)]
enum CliAction {
    Daemon(DaemonOptions),
    Command(IpcCommand),
    Help,
    Version,
    ConfigPath,
    Setup,
    Reset,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PrimaryMode {
    Daemon,
    Command(IpcCommand),
    Help,
    Version,
    ConfigPath,
    Setup,
    Reset,
}

impl PrimaryMode {
    const fn label(self) -> &'static str {
        match self {
            Self::Daemon => "--daemon",
            Self::Command(IpcCommand::Toggle) => "toggle",
            Self::Command(IpcCommand::Overlay) => "overlay",
            Self::Command(IpcCommand::Enable) => "enable",
            Self::Command(IpcCommand::Disable) => "disable",
            Self::Command(IpcCommand::Reload) => "reload",
            Self::Command(IpcCommand::Status) => "status",
            Self::Help => "--help",
            Self::Version => "--version",
            Self::ConfigPath => "--config",
            Self::Setup => "--setup",
            Self::Reset => "--reset",
        }
    }
}

/// Parses raw OS arguments without panicking on non-UTF-8 inputs and rejects
/// ambiguous or conflicting option combinations.
fn parse_args<I>(args: I) -> Result<CliAction, String>
where
    I: IntoIterator<Item = OsString>,
{
    let mut mode: Option<PrimaryMode> = None;
    let mut namespace: Option<String> = None;
    let mut no_hyprland_rules = false;
    let mut iter = args.into_iter();

    let set_mode = |slot: &mut Option<PrimaryMode>, next: PrimaryMode| -> Result<(), String> {
        if let Some(prev) = *slot {
            return Err(format!(
                "Conflicting or duplicate arguments: '{}' cannot be combined with '{}'",
                prev.label(),
                next.label()
            ));
        }
        *slot = Some(next);
        Ok(())
    };

    while let Some(raw) = iter.next() {
        let Some(arg) = raw.to_str() else {
            return Err(format!(
                "Invalid non-UTF-8 argument: '{}'",
                raw.to_string_lossy()
            ));
        };

        match arg {
            "--help" | "-h" => set_mode(&mut mode, PrimaryMode::Help)?,
            "--version" | "-V" | "-v" => set_mode(&mut mode, PrimaryMode::Version)?,
            "--daemon" => set_mode(&mut mode, PrimaryMode::Daemon)?,
            "--config" => set_mode(&mut mode, PrimaryMode::ConfigPath)?,
            "--setup" | "--deploy" => set_mode(&mut mode, PrimaryMode::Setup)?,
            "--reset" => set_mode(&mut mode, PrimaryMode::Reset)?,
            "--no-hyprland-rules" => {
                if no_hyprland_rules {
                    return Err("Duplicate option '--no-hyprland-rules'".to_string());
                }
                no_hyprland_rules = true;
            }
            "--namespace" => {
                if namespace.is_some() {
                    return Err("Duplicate option '--namespace'".to_string());
                }
                let Some(val_os) = iter.next() else {
                    return Err("Option '--namespace' requires a non-empty value".to_string());
                };
                let Some(val) = val_os.to_str() else {
                    return Err(format!(
                        "Invalid non-UTF-8 '--namespace' value: '{}'",
                        val_os.to_string_lossy()
                    ));
                };
                namespace = Some(validate_namespace(val)?);
            }
            "toggle" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Toggle))?,
            "overlay" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Overlay))?,
            "enable" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Enable))?,
            "disable" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Disable))?,
            "reload" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Reload))?,
            "status" => set_mode(&mut mode, PrimaryMode::Command(IpcCommand::Status))?,
            other => {
                if let Some(val) = other.strip_prefix("--namespace=") {
                    if namespace.is_some() {
                        return Err("Duplicate option '--namespace'".to_string());
                    }
                    namespace = Some(validate_namespace(val)?);
                } else {
                    return Err(format!("Unknown argument: '{other}'"));
                }
            }
        }
    }

    let has_daemon_opts = namespace.is_some() || no_hyprland_rules;
    match mode {
        None | Some(PrimaryMode::Daemon) => {
            let mut opts = DaemonOptions::default();
            if let Some(ns) = namespace {
                opts.namespace = ns;
            }
            if no_hyprland_rules {
                opts.apply_hyprland_rules = false;
            }
            Ok(CliAction::Daemon(opts))
        }
        Some(other) if has_daemon_opts => Err(format!(
            "Daemon options (--namespace, --no-hyprland-rules) cannot be combined with '{}'",
            other.label()
        )),
        Some(PrimaryMode::Command(cmd)) => Ok(CliAction::Command(cmd)),
        Some(PrimaryMode::Help) => Ok(CliAction::Help),
        Some(PrimaryMode::Version) => Ok(CliAction::Version),
        Some(PrimaryMode::ConfigPath) => Ok(CliAction::ConfigPath),
        Some(PrimaryMode::Setup) => Ok(CliAction::Setup),
        Some(PrimaryMode::Reset) => Ok(CliAction::Reset),
    }
}

fn validate_namespace(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("Option '--namespace' requires a non-empty value".to_string());
    }
    if trimmed
        .bytes()
        .any(|b| matches!(b, b'\r' | b'\n' | b'\0' | b'"' | b'\\'))
    {
        return Err(format!("Invalid characters in '--namespace': '{trimmed}'"));
    }
    Ok(trimmed.to_string())
}

/// Formats fast, non-graphical CLI usage text with resolved runtime paths.
fn format_usage() -> String {
    let cfg = config_file();
    let sock = control_socket_path();
    format!(
        "Dusky Waves ({APP_NAME} {version})\n\
Wayland/Hyprland-only native audio visualizer (zwlr_layer_shell_v1 + wgpu + tiny-skia).\n\
\n\
Usage:\n\
  {APP_NAME} [--daemon] [--namespace <NAME>] [--no-hyprland-rules]\n\
  {APP_NAME} <toggle|overlay|enable|disable|reload|status>\n\
  {APP_NAME} <--setup|--reset|--config|--version|--help>\n\
\n\
Commands:\n\
  toggle                  Toggle rendering (starts dusky_waves.service and enables if stopped)\n\
  overlay                 Toggle TOP/BOTTOM layer mode (starts service if stopped)\n\
  enable                  Enable rendering (starts service if stopped)\n\
  disable                 Disable rendering on the running daemon\n\
  reload                  Reload configuration and Matugen colors immediately\n\
  status                  Print live daemon status as JSON\n\
\n\
Options:\n\
  --daemon                Run the Wayland visualizer daemon (default when no args are given)\n\
  --namespace <NAME>      Override layer-shell namespace (default: {DEFAULT_LAYER_NAMESPACE})\n\
  --no-hyprland-rules     Skip pushing Hyprland blur layer rules over IPC\n\
  --setup                 Create, migrate, or normalize config.json without modifying systemd units\n\
  --reset                 Overwrite config.json with factory defaults\n\
  --config                Print the resolved configuration file path and existence status\n\
  --version, -V           Print version and exit\n\
  --help, -h              Print this help and exit\n\
\n\
Paths:\n\
  Config:  {}\n\
  Socket:  {}\n",
        cfg.display(),
        sock.display(),
        version = env!("CARGO_PKG_VERSION"),
    )
}

fn run_client_command(cmd: IpcCommand) -> ExitCode {
    match dispatch_client_command(cmd) {
        Ok(IpcResponse::Ok(Some(payload))) => {
            if cmd == IpcCommand::Status {
                println!("{payload}");
            } else {
                println!("ok {payload}");
            }
            ExitCode::SUCCESS
        }
        Ok(IpcResponse::Ok(None)) => {
            println!("ok");
            ExitCode::SUCCESS
        }
        Ok(IpcResponse::Err(msg)) => {
            eprintln!("err {msg}");
            ExitCode::FAILURE
        }
        Err(err) => {
            eprintln!("err {err}");
            ExitCode::FAILURE
        }
    }
}

fn run_setup(force: bool) -> ExitCode {
    let target = config_file();
    let legacy = legacy_config_file();
    match deploy_or_migrate_config(&target, Some(&legacy), force) {
        Ok((_cfg, outcome)) => {
            match outcome {
                DeployOutcome::CreatedDefaults => {
                    println!("[OK] Created default configuration at {}", target.display());
                }
                DeployOutcome::MigratedLegacy => {
                    println!(
                        "[OK] Migrated legacy visualizer configuration to {}",
                        target.display()
                    );
                }
                DeployOutcome::MergedExisting => {
                    println!(
                        "[OK] Normalized existing configuration at {}",
                        target.display()
                    );
                }
                DeployOutcome::ResetDefaults => {
                    eprintln!(
                        "[WARN] Configuration at {} was reset to factory defaults.",
                        target.display()
                    );
                }
            }
            ExitCode::SUCCESS
        }
        Err(err) => {
            eprintln!("[ERR] {err}");
            ExitCode::FAILURE
        }
    }
}

fn main() -> ExitCode {
    let action = match parse_args(env::args_os().skip(1)) {
        Ok(action) => action,
        Err(err) => {
            eprintln!("Error: {err}\n");
            eprint!("{}", format_usage());
            return ExitCode::from(2);
        }
    };

    match action {
        CliAction::Help => {
            print!("{}", format_usage());
            ExitCode::SUCCESS
        }
        CliAction::Version => {
            println!("{APP_NAME} {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        CliAction::ConfigPath => {
            let path = config_file();
            let state = if path.is_file() { "exists" } else { "missing" };
            println!("{} ({state})", path.display());
            ExitCode::SUCCESS
        }
        CliAction::Setup => run_setup(false),
        CliAction::Reset => run_setup(true),
        CliAction::Command(cmd) => run_client_command(cmd),
        CliAction::Daemon(opts) => match daemon::run(opts) {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) => {
                eprintln!("{APP_NAME}: {err}");
                ExitCode::FAILURE
            }
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::ffi::OsStringExt;

    fn os_args(items: &[&str]) -> Vec<OsString> {
        items.iter().map(OsString::from).collect()
    }

    #[test]
    fn parses_default_daemon_and_daemon_flags() {
        assert_eq!(
            parse_args(os_args(&[])).unwrap(),
            CliAction::Daemon(DaemonOptions::default())
        );
        assert_eq!(
            parse_args(os_args(&["--daemon"])).unwrap(),
            CliAction::Daemon(DaemonOptions::default())
        );
        assert_eq!(
            parse_args(os_args(&[
                "--daemon",
                "--namespace",
                "dusky-waves-smoke",
                "--no-hyprland-rules",
            ]))
            .unwrap(),
            CliAction::Daemon(DaemonOptions {
                namespace: "dusky-waves-smoke".to_string(),
                apply_hyprland_rules: false,
            })
        );
        assert_eq!(
            parse_args(os_args(&["--namespace=custom-ns"])).unwrap(),
            CliAction::Daemon(DaemonOptions {
                namespace: "custom-ns".to_string(),
                apply_hyprland_rules: true,
            })
        );
    }

    #[test]
    fn parses_all_ipc_subcommands_and_utility_flags() {
        for (arg, expected) in [
            ("toggle", CliAction::Command(IpcCommand::Toggle)),
            ("overlay", CliAction::Command(IpcCommand::Overlay)),
            ("enable", CliAction::Command(IpcCommand::Enable)),
            ("disable", CliAction::Command(IpcCommand::Disable)),
            ("reload", CliAction::Command(IpcCommand::Reload)),
            ("status", CliAction::Command(IpcCommand::Status)),
            ("--help", CliAction::Help),
            ("-h", CliAction::Help),
            ("--version", CliAction::Version),
            ("-V", CliAction::Version),
            ("-v", CliAction::Version),
            ("--config", CliAction::ConfigPath),
            ("--setup", CliAction::Setup),
            ("--deploy", CliAction::Setup),
            ("--reset", CliAction::Reset),
        ] {
            assert_eq!(parse_args(os_args(&[arg])).unwrap(), expected, "arg={arg}");
        }
    }

    #[test]
    fn rejects_unknown_ambiguous_and_non_utf8_arguments() {
        for bad in [
            &["--bogus"][..],
            &["--daemon", "--setup"][..],
            &["--setup", "--reset"][..],
            &["toggle", "overlay"][..],
            &["--daemon", "toggle"][..],
            &["--help", "--version"][..],
            &["--namespace", "smoke", "toggle"][..],
            &["--no-hyprland-rules", "--setup"][..],
            &["--namespace"][..],
            &["--namespace="][..],
            &["--namespace", "bad\nns"][..],
            &["--daemon", "--daemon"][..],
            &["--no-hyprland-rules", "--no-hyprland-rules"][..],
        ] {
            assert!(
                parse_args(os_args(bad)).is_err(),
                "expected error for {bad:?}"
            );
        }

        let invalid_utf8 = OsString::from_vec(vec![0xFF, 0xFE, b'x']);
        assert!(parse_args([invalid_utf8]).is_err());

        let invalid_ns = vec![
            OsString::from("--namespace"),
            OsString::from_vec(vec![b'n', 0xFF]),
        ];
        assert!(parse_args(invalid_ns).is_err());
    }

    #[test]
    fn usage_text_lists_binary_commands_flags_and_wayland_scope() {
        let help = format_usage();
        for needle in [
            "dusky_waves",
            "Wayland/Hyprland-only",
            "toggle",
            "overlay",
            "enable",
            "disable",
            "reload",
            "status",
            "--daemon",
            "--namespace",
            "--no-hyprland-rules",
            "--setup",
            "--reset",
            "--config",
            "--version",
            "--help",
            "Config:",
            "Socket:",
        ] {
            assert!(help.contains(needle), "help missing '{needle}'");
        }
    }
}
