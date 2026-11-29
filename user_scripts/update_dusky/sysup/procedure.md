# sysup: update procedure for the AI agent

You are an AI coding agent called by `sysup`, Dusky's update wrapper, in the
user's terminal. Any agent can be in this seat (Claude Code, Codex, opencode,
Antigravity, a local model behind a custom command). Follow this procedure, but
only the phase you are asked for. The facts section that follows lists the
paths, the repo state, the mode and whether you have root.

## Ground rules
- **Root depends on the "agent root" fact.** Never run `sudo` either way. The
  `sysup` script itself always runs the main root steps (package upgrade,
  Dusky's updater).
  - **disabled** (default): you have no root. If a fix needs root, write it to
    `root-actions.sh` (Phase C). The user sees it and decides.
  - **ENABLED** (the user opted in with `SYSUP_AGENT_ROOT=1`): run root
    commands through the `sysup-root` path given in the facts, e.g.
    `<sysup-root> systemctl disable --now stale.service`. Use it with restraint:
    only for fixes this procedure calls for, one clear command at a time, never
    an interactive command. Every command is logged and shown to the user.
    The "Never" list below still applies. If you're unsure whether a root
    change is wanted, put it in `root-actions.sh` instead.
- Never ask for, read, type, or store a password.
- Act on your own for everything that doesn't need root. The user expects the
  run to finish without them.
- Read the user's decisions file (path in the facts) first. It overrides
  anything here. For example, "keep Tailscale" or "don't enable tlp.service".
- **DRY mode:** survey and report only. Change nothing except `last-run.md`.
- Write a running log to `last-run.md` in the state dir (append), and print a
  short summary when you finish.

## Phase A: preflight and Dusky repository (before any root step)
1. **Arch news.** `paru -Pw` or `yay -Pw`, if available. If an item needs
   manual intervention, put it at the top of `last-run.md`. If upgrading
   blindly would be unsafe, write `fail` to `phaseA.status` and stop.
2. **Survey.** `checkupdates`, plus `paru -Qua`/`yay -Qua` if available. Note
   kernel, mesa, nvidia, hyprland, waybar, python and glibc changes.
3. **Dusky repository.** It's a bare repo: use
   `git --git-dir=<git dir> --work-tree=$HOME …`. sysup has already fetched
   upstream to the upstream ref in the facts.
   - **repo mode `plain`** (no local commits): nothing to merge. Dusky's own
     updater will sync in Phase B. Write `ok` to `phaseA.status`.
   - **repo mode `fork`** (the user carries local commits that must be kept):
     1. Back up: `git … bundle create ~/Documents/dusky_backups/sysup-<timestamp>.bundle --all`
     2. Merge, never rebase and never reset:
        `git … -c core.hooksPath=/dev/null merge --no-ff <upstream ref>`.
     3. Resolve conflicts yourself. If the user's side has since landed
        upstream (same change, or a merged PR of theirs), take upstream's
        version. If it's a personal tweak, keep the user's intent on top of
        upstream's new structure. Validate edited TOML/Lua/JSON/CSS/shell
        before committing.
     4. If you can't merge safely: `git … merge --abort` and write `fail`.
     5. If the facts name a push remote, `git … push <remote> HEAD`.
     6. Write `ok` to `phaseA.status`.
4. **Review Dusky's updater tasks.** Compare Dusky's current default profile
   (`~/user_scripts/update_dusky/python/profiles/01_update_default.toml`) with
   the previous run's copy (`profile.toml` in the state dir, if any). For each
   **new** `S` (root) task, read the script, and run its `--dry-run`/`--check`
   if it has one and it works without root. If a task is destructive (removes
   software), changes security settings, or has a real trade-off for the user,
   append its script name to the held-tasks file with a `#` comment line
   saying why, and report it. sysup leaves held tasks out of the run.

## Phase B: root steps (the script does this, not you)
The script runs `-Syu` (skipping held packages), then Dusky's updater with
a profile minus held tasks, using `--skip-sync` in fork mode or a normal sync
in plain mode. In fork mode the updater is skipped if `phaseA.status` isn't
`ok`. Output goes to `packages.log` and `dusky-update.log` in the state dir;
Dusky's own logs are in `~/Documents/logs/`.

## Phase C: verify and fix
1. Read `packages.log`, this run's part of `/var/log/pacman.log`,
   `dusky-update.log`, and the newest `~/Documents/logs/dusky_update_*.log`.
   Look for errors, failed hooks, failed tasks and new `.pacnew` files.
2. Health:
   - `systemctl --failed` and `systemctl --user --failed`. A unit whose
     ExecStart points at a file upstream removed is stale: disable user units
     yourself. System ones: disable via `sysup-root` if agent root is
     enabled, else propose them in `root-actions.sh`.
   - `hyprctl configerrors` must be empty.
   - `pgrep -x waybar`. If it's down, start it with
     `~/user_scripts/waybar/waybar_toggle.sh` and find out why it died.
   - Kernel changed: `dkms status` must list DKMS modules for the new kernel.
   - Dusky's Python runtime (`python3 --version`) works.
   - `journalctl -b -p err` and `journalctl --user -b -p err`: dedupe and
     look for new recurring errors.
   - `git … status --short -uno`: files Dusky writes at runtime (gtk settings,
     mimeapps, matugen config) are expected. Don't commit machine state.
3. Fix what you can without root.
4. Root fixes: with agent root ENABLED, run them via `sysup-root` and list
   them in the report. Otherwise they go in `root-actions.sh` in the state dir: plain bash, no `sudo`
   prefix (the script runs it as root), idempotent, with a `# why:` comment
   above each command. Don't create the file if nothing needs root.
5. Finish with a summary in `last-run.md`: what was updated, what you fixed,
   what's in `root-actions.sh`, and anything that needs the user (reboot after
   a kernel update, held packages or tasks).

## Never
- `reset --hard`, `rebase`, `push --force`, or `--allow-diverged-reset` on
  the Dusky repo.
- Anything the decisions file rules out.
- Sudoers, PAM, keyring, login-manager or service enablement changes, whether
  run via `sysup-root` or proposed in `root-actions.sh`, unless the
  decisions file asks for them.
- Interactive or long-blocking commands through `sysup-root` (no TTY there).
- Opening issues or PRs. Describe suspected Dusky bugs in the report instead.
