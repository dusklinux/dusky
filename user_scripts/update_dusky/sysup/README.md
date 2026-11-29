# sysup: one command for the whole update

`sysup` updates Arch packages (repo + AUR) **and** Dusky in one go. It can
optionally hand the judgment calls to an AI coding agent: merging upstream
into your customised Dusky, reviewing new updater tasks, and checking and
fixing things afterwards. Without an agent it still does the full update,
plus a plain merge and a health check.

```bash
sysup              # full run
sysup --dry        # survey only, changes nothing, no sudo
sysup --agent codex  # pick an agent for this run (claude | codex | opencode | agy | custom | none)
```

## How it works

| Phase | Who | What |
| --- | --- | --- |
| A | agent, no root | Arch news, pending updates, back up the Dusky repo, merge upstream if you carry local commits, review new updater tasks |
| B | sysup, root | `paru`/`yay`/`pacman -Syu` (held packages skipped), then Dusky's updater |
| C | agent, no root | read the logs, check health, fix what it can, propose root fixes |
| D | sysup | show the proposed root fixes, run them only if you answer `y` |

- **One password.** You type it once. Sudo stays per-terminal (Arch's
  default), and `sysup` itself runs the root steps in your terminal.
  `paru --sudoloop` keeps long AUR builds from re-prompting.
- **Agent root is opt-in.** By default the agent has no root and only
  *proposes* root fixes, which you confirm with `y`. Set `SYSUP_AGENT_ROOT=1`
  to let it run root commands itself during the run, through a logged helper
  (`sysup-root`, see below).
- **Your Dusky customisations are kept.** If your local `main` has commits
  that upstream doesn't, sysup merges upstream into it (never reset or
  rebase) and runs Dusky's updater with `--skip-sync`, because the updater's
  own sync would refuse, or reset your commits. With no local commits, the
  updater syncs normally.

## Choosing an agent

Config file: `~/.config/dusky/settings/sysup/sysup.conf`. Simple `KEY=value`
lines; the file is parsed, never executed. See `sysup.conf.example`.

| `SYSUP_AGENT` | Uses | Notes |
| --- | --- | --- |
| `auto` (default) | the first of `claude`, `codex`, `opencode`, `agy` found on `PATH`, else `none` | |
| `claude` | Claude Code: `claude -p --permission-mode auto` | Runs from sysup's state dir with `--add-dir ~` |
| `codex` | Codex CLI: `codex exec -s workspace-write` (network on) | For a **local model** use `SYSUP_AGENT_ARGS="--oss -m <model>"` (Ollama) |
| `opencode` | opencode: `opencode run` | Auto-approves actions not explicitly denied; pick a model with `SYSUP_AGENT_ARGS="-m provider/model"` |
| `agy` | Antigravity CLI: `agy -p` (headless) | Sign in once interactively first |
| `custom` | any command in `SYSUP_AGENT_CMD` | Gets the full prompt on **stdin**, and its path in `$SYSUP_PROMPT_FILE` |
| `none` | no AI | Plain merge (aborts on conflict and skips the Dusky updater), then a built-in health check |

Custom example. Check the tool's own flags, since they change:

```ini
# aider with a local Ollama model
SYSUP_AGENT=custom
SYSUP_AGENT_CMD=aider --yes-always --model ollama_chat/qwen2.5-coder --message-file "$SYSUP_PROMPT_FILE"
```

The agent gets `procedure.md` (its playbook), a facts section (paths, repo
mode, ahead/behind counts) and the phase task. It must be able to run shell
commands to be useful.

## Letting the agent use root (`SYSUP_AGENT_ROOT=1`)

Agents run without a terminal, so they can't use the sudo unlock in your
terminal, and sysup doesn't change your sudo configuration. Instead, with
`SYSUP_AGENT_ROOT=1`, sysup starts a small **root helper**
(`root-broker.sh`) right after your password prompt:

- The agent runs `<sysup-root> <command> [args…]`. The path is in the prompt.
  Requests go through a private `0700` directory in `$XDG_RUNTIME_DIR`. The
  helper runs each command as root and returns its output and exit code.
- Every command is logged, then copied to `~/.local/state/dusky/sysup/root.log`
  at the end of the run.
- The helper only lives for the run, and stops when sysup exits.
- **Trade-off:** while it runs, any program running as your user could use it
  too. That's the same exposure as a shared, session-wide sudo timestamp.
  Leave it at `0` if you'd rather approve root fixes yourself.

The playbook still limits the agent with root: no sudoers, PAM, keyring,
login-manager or service-enablement changes unless your `decisions.md` asks
for them, and nothing interactive.

## Your standing choices

All of these live in `~/.config/dusky/settings/sysup/`:

- `sysup.conf`: agent, `SYSUP_AGENT_ROOT` (see above), `SYSUP_PUSH=1` to push the merged result to your fork
  (`origin`, only when it isn't upstream itself), and `SYSUP_HOLD_PACKAGES`,
  a space-separated list of packages to skip during `-Syu`.
- `held-tasks`: Dusky updater task scripts to leave out of the run, one per
  line, with `#` comments. The agent adds new risky root tasks here and tells
  you why. Delete a line to allow that task again.
- `decisions.md`: free-form notes the agent must respect. For example:
  "keep Tailscale installed", "don't enable tlp.service".

## Output

Everything goes to `~/.local/state/dusky/sysup/`: `last-run.md` (report),
`packages.log`, `dusky-update.log`, `prompt.md` (exactly what the agent was
told), `root-actions.sh` (proposed root fixes, if any) and `root.log` (root
commands the agent ran, when agent root is enabled).
