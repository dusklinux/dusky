#!/usr/bin/env bash
#d: Full system + Dusky update, optionally driven by an AI coding agent
# ==============================================================================
# sysup: one command for the whole update (Arch packages + Dusky), with an
# optional AI agent in the loop to merge, review, verify and fix.
#
#   sysup                 full run
#   sysup --dry           survey only, change nothing (no sudo needed)
#   sysup --agent NAME    claude | codex | opencode | agy | custom | none
#
# Phases
#   A  agent (no root): Arch news, Dusky backup, merge upstream if you carry
#      local commits, review new updater tasks          [no agent: plain merge]
#   B  this script (root, this terminal): paru/pacman -Syu, then Dusky updater
#   C  agent (no root): read logs, check health, fix what it can, propose root
#      fixes in root-actions.sh                         [no agent: health check]
#   D  this script: shows proposed root fixes and runs them only if you say y
#
# You type your sudo password once. By default agents never get root: sudo
# stays per-terminal and only this script (in this terminal) uses it. With
# SYSUP_AGENT_ROOT=1 the agent may run root commands through a logged helper
# (sysup-root) for the duration of the run.
#
# Config: ~/.config/dusky/settings/sysup/sysup.conf   (see README.md)
# ==============================================================================
set -euo pipefail

SELF_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)"
readonly SELF_DIR
readonly PROCEDURE="$SELF_DIR/procedure.md"
readonly CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/dusky/settings/sysup"
readonly CONF="$CONF_DIR/sysup.conf"
readonly HELD="$CONF_DIR/held-tasks"
readonly DECISIONS="$CONF_DIR/decisions.md"
readonly STATE="${XDG_STATE_HOME:-$HOME/.local/state}/dusky/sysup"
readonly DUSKY_GIT_DIR="${DUSKY_GIT_DIR:-$HOME/dusky}"
readonly UPSTREAM_URL="https://github.com/dusklinux/dusky"
readonly UPSTREAM_BRANCH="main"
readonly DUSKY_PROFILE="$HOME/user_scripts/update_dusky/python/profiles/01_update_default.toml"
readonly UPDATER="$HOME/user_scripts/update_dusky/python/update_dusky_supervisor.py"

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
note() { printf '\033[1;34m[i]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }
g()    { git --git-dir="$DUSKY_GIT_DIR" --work-tree="$HOME" "$@"; }

# --- config (KEY=value lines; parsed, never sourced) --------------------------
SYSUP_AGENT=auto          # auto | claude | codex | opencode | agy | custom | none
SYSUP_AGENT_CMD=''        # custom: command reading the prompt on stdin
SYSUP_AGENT_ARGS=''       # extra args for the preset (e.g. codex: --oss -m qwen3-coder)
SYSUP_PUSH=0              # 1: push merged main to origin when origin is a fork
SYSUP_HOLD_PACKAGES=''    # space-separated packages to hold back during -Syu
SYSUP_AGENT_ROOT=0        # 1: let the agent run root commands via sysup-root (logged)
load_conf() {
    [[ -r $CONF ]] || return 0
    local line key val
    while IFS= read -r line || [[ -n $line ]]; do
        # Whole-line comments only: values (shell commands) may contain '#'.
        [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
        if [[ ! $line =~ ^[[:space:]]*(SYSUP_[A-Z_]+)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
            warn "sysup.conf: ignoring line: $line"; continue
        fi
        key=${BASH_REMATCH[1]}; val=${BASH_REMATCH[2]}
        val=${val%"${val##*[![:space:]]}"}                    # rtrim
        [[ $val =~ ^\"(.*)\"$ || $val =~ ^\'(.*)\'$ ]] && val=${BASH_REMATCH[1]}
        case $key in
            SYSUP_AGENT|SYSUP_AGENT_CMD|SYSUP_AGENT_ARGS|SYSUP_PUSH|SYSUP_HOLD_PACKAGES|SYSUP_AGENT_ROOT)
                printf -v "$key" '%s' "$val" ;;
            *) warn "sysup.conf: unknown key $key (ignored)" ;;
        esac
    done < "$CONF"
}

# --- arguments ----------------------------------------------------------------
mode=run; agent_override=''
while (( $# )); do
    case $1 in
        --dry|--dry-run) mode=dry ;;
        --agent) shift; agent_override=${1:-} ;;
        --agent=*) agent_override=${1#*=} ;;
        --no-agent) agent_override=none ;;
        -h|--help) sed -n '4,23p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
    shift
done

load_conf
[[ -n $agent_override ]] && SYSUP_AGENT=$agent_override
if [[ $SYSUP_AGENT == auto ]]; then
    SYSUP_AGENT=none
    for candidate in claude codex opencode agy; do
        command -v "$candidate" >/dev/null && { SYSUP_AGENT=$candidate; break; }
    done
fi
case $SYSUP_AGENT in
    claude|codex|opencode|agy) command -v "$SYSUP_AGENT" >/dev/null || die "agent '$SYSUP_AGENT' is not installed" ;;
    custom) [[ -n $SYSUP_AGENT_CMD ]] || die "SYSUP_AGENT=custom needs SYSUP_AGENT_CMD in $CONF" ;;
    none) ;;
    *) die "unknown agent '$SYSUP_AGENT' (claude | codex | opencode | agy | custom | none)" ;;
esac
[[ -d $DUSKY_GIT_DIR ]] || die "Dusky repo not found at $DUSKY_GIT_DIR"
[[ -t 0 && -t 1 ]] || die "run sysup from an interactive terminal"
mkdir -p "$STATE" "$CONF_DIR"
rm -f "$STATE/phaseA.status" "$STATE/root-actions.sh"
: > "$STATE/last-run.md"

root_client=''; root_log=''   # set when SYSUP_AGENT_ROOT=1 starts the root helper
if command -v paru >/dev/null; then pkg=paru; elif command -v yay >/dev/null; then pkg=yay; else pkg=pacman; fi

# --- repository facts (computed here, handed to the agent) --------------------
canon() { local u=${1%.git}; u=${u#git@github.com:}; u=${u#https://github.com/}; printf '%s' "${u,,}"; }
upstream_ref=''
while read -r remote url; do
    if [[ $(canon "$url") == "$(canon "$UPSTREAM_URL")" ]]; then
        upstream_ref="refs/remotes/$remote/$UPSTREAM_BRANCH"
        g fetch -q "$remote" "$UPSTREAM_BRANCH" || warn "fetch from $remote failed"
        break
    fi
done < <(g remote -v | awk '$3=="(fetch)"{print $1, $2}')
if [[ -z $upstream_ref ]]; then
    upstream_ref="refs/sysup/upstream"
    g fetch -q "$UPSTREAM_URL" "+$UPSTREAM_BRANCH:$upstream_ref" || warn "fetch from $UPSTREAM_URL failed"
fi
read -r ahead behind < <(g rev-list --left-right --count "HEAD...$upstream_ref" 2>/dev/null || echo "? ?")
origin_url=$(g remote get-url origin 2>/dev/null || true)
push_remote=''
if [[ $SYSUP_PUSH == 1 && -n $origin_url && $(canon "$origin_url") != "$(canon "$UPSTREAM_URL")" ]]; then
    push_remote=origin
fi
if [[ $ahead =~ ^[0-9]+$ && $ahead -gt 0 ]]; then repo_mode=fork; else repo_mode=plain; fi

facts() {
    local root_fact="disabled: no root; propose root fixes in root-actions.sh"
    [[ -n $root_client ]] && root_fact="ENABLED: run root commands as \`$root_client <cmd> [args…]\` (every command is logged to $root_log)"
    cat <<EOF
## This run (facts computed by sysup)
- mode: $mode        agent: $SYSUP_AGENT        phase: $1
- Dusky repo: git dir \`$DUSKY_GIT_DIR\`, work tree \`$HOME\`
- upstream ref: \`$upstream_ref\` ($UPSTREAM_URL $UPSTREAM_BRANCH)
- local HEAD vs upstream: ahead $ahead, behind $behind  →  repo mode: **$repo_mode**
- push merged result to: ${push_remote:-"(nothing — pushing disabled or origin is upstream)"}
- agent root: $root_fact
- package helper: $pkg        held packages: ${SYSUP_HOLD_PACKAGES:-none}
- state dir: \`$STATE\`        config dir: \`$CONF_DIR\`
- held updater tasks file: \`$HELD\`        user decisions: \`$DECISIONS\`
EOF
}

# --- agent runner: every agent gets one prompt (procedure + facts + task) -----
run_agent() {   # $1 = phase label, $2 = task text
    local prompt="$STATE/prompt.md"
    { cat "$PROCEDURE"; echo; facts "$1"; echo; echo "## Your task"; echo "$2"; } > "$prompt"
    local -a extra=()
    [[ -n $SYSUP_AGENT_ARGS ]] && read -r -a extra <<< "$SYSUP_AGENT_ARGS"
    case $SYSUP_AGENT in
        claude)
            # -p: non-interactive. Run from the state dir (no folder-trust prompt),
            # with access to $HOME. Auto mode reviews risky commands itself.
            ( cd "$STATE" && claude -p --permission-mode auto --add-dir "$HOME" "${extra[@]}" < "$prompt" ) ;;
        codex)
            # exec: non-interactive. Sandboxed writes inside $HOME, network allowed
            # (git fetch/push). --oss in SYSUP_AGENT_ARGS uses a local model.
            codex exec -s workspace-write -c sandbox_workspace_write.network_access=true \
                --skip-git-repo-check -C "$HOME" "${extra[@]}" - < "$prompt" ;;
        opencode)
            # run: non-interactive; auto-approves actions not explicitly denied.
            ( cd "$HOME" && opencode run "${extra[@]}" "$(cat "$prompt")" ) ;;
        agy)
            # Antigravity CLI headless mode (-p). Needs a prior interactive login.
            ( cd "$HOME" && agy -p "$(cat "$prompt")" "${extra[@]}" ) ;;
        custom)
            ( cd "$HOME" && SYSUP_PROMPT_FILE="$prompt" bash -c "$SYSUP_AGENT_CMD" < "$prompt" ) ;;
    esac
}

# --- built-in fallbacks (used when SYSUP_AGENT=none) --------------------------
plain_merge() {
    [[ $repo_mode == fork ]] || { echo ok > "$STATE/phaseA.status"; return; }
    local bundle
    bundle="$HOME/Documents/dusky_backups/sysup-$(date +%Y%m%d-%H%M%S).bundle"
    mkdir -p "${bundle%/*}" && g bundle create "$bundle" --all >/dev/null 2>&1 && note "backup: $bundle"
    if g -c core.hooksPath=/dev/null merge --no-ff --no-edit "$upstream_ref"; then
        echo ok > "$STATE/phaseA.status"
        [[ -n $push_remote ]] && { g push -q "$push_remote" HEAD || warn "push to $push_remote failed"; }
    else
        g merge --abort 2>/dev/null || true
        echo fail > "$STATE/phaseA.status"
        warn "Merge conflicts with upstream. Merge aborted; resolve them by hand, or set an agent in $CONF."
    fi
}
health_check() {
    say "Health"
    local n
    n=$(systemctl --failed --no-legend 2>/dev/null | wc -l); note "failed system units: $n"
    n=$(systemctl --user --failed --no-legend 2>/dev/null | wc -l); note "failed user units: $n"
    if command -v hyprctl >/dev/null; then
        local errs; errs=$(hyprctl configerrors 2>/dev/null | tr -d '\n')
        [[ -z $errs ]] && note "hyprland config: no errors" || warn "hyprland config errors: $errs"
    fi
    pgrep -x waybar >/dev/null && note "waybar: running" || warn "waybar: not running"
    [[ $(uname -r) != "$(pacman -Q linux 2>/dev/null | awk '{print $2}' | sed 's/\.arch/-arch/')" ]] \
        && note "kernel was updated: reboot to use it" || true
}

# Dusky profile for this run: default minus held tasks; previous kept for review.
build_profile() {
    [[ -r $DUSKY_PROFILE ]] || { warn "Dusky profile not found: $DUSKY_PROFILE"; return 1; }
    cp -f "$DUSKY_PROFILE" "$STATE/profile.toml"
    [[ -r $HELD ]] || return 0
    local task
    while IFS= read -r task || [[ -n $task ]]; do
        task=${task%%#*}; task=${task//[[:space:]]/}
        [[ -n $task ]] || continue
        sed -i -E "s/^([[:space:]]*)\"([^\"]*\\| ${task//./\\.}( [^\"]*)?)\",/\\1# \"\\2\",  # held by sysup/" "$STATE/profile.toml"
    done < "$HELD"
}

say "sysup: agent = $SYSUP_AGENT, repo = $repo_mode (ahead $ahead / behind $behind), mode = $mode"

# ---------------------------------------------------------------- unlock sudo
if [[ $mode == run ]]; then
    say "Unlocking sudo for this terminal (your password goes to sudo only)"
    sudo -v
    ( while kill -0 "$$" 2>/dev/null; do sudo -n -v 2>/dev/null || exit; sleep 45; done ) &
    keepalive=$!
    trap 'kill "$keepalive" 2>/dev/null || :' EXIT
    if [[ $SYSUP_AGENT_ROOT == 1 && $SYSUP_AGENT != none ]]; then
        # Opt-in: a root helper the agent can call for this run only (it can't
        # use this terminal's sudo timestamp). Requests go through a private
        # 700 directory; every command is logged; it stops when sysup exits.
        broker_dir=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/sysup-root.XXXXXX")
        chmod 700 "$broker_dir" && mkfifo -m 600 "$broker_dir/requests"
        sudo -n "$SELF_DIR/root-broker.sh" serve "$broker_dir" &
        broker=$!
        root_client="$broker_dir/sysup-root"; root_log="$broker_dir/root.log"
        printf '#!/usr/bin/env bash\nexec %q run %q "$@"\n' "$SELF_DIR/root-broker.sh" "$broker_dir" > "$root_client"
        chmod 700 "$root_client"
        trap 'echo quit > "$broker_dir/requests" 2>/dev/null; sleep 0.2; sudo -n kill "$broker" 2>/dev/null; kill "$keepalive" 2>/dev/null; cp -f "$root_log" "$STATE/root.log" 2>/dev/null; rm -rf -- "$broker_dir"; :' EXIT
        note "agent root: enabled for this run (log: $STATE/root.log)"
    fi
fi

# ---------------------------------------------------------------- Phase A
say "Phase A: preflight and Dusky repository"
if [[ $SYSUP_AGENT == none ]]; then
    if [[ $mode == dry ]]; then
        note "repo mode $repo_mode; a real run would $([[ $repo_mode == fork ]] && echo "merge $upstream_ref into your branch" || echo "let Dusky's updater sync normally")"
        g merge-tree --write-tree --name-only HEAD "$upstream_ref" >/dev/null 2>&1 \
            && note "merge would be clean" || warn "merge would conflict"
    else
        plain_merge
    fi
else
    task="Run Phase A of the procedure."
    [[ $mode == dry ]] && task="Phase A, DRY mode: survey only (news, pending updates, upstream commits and conflicts via git merge-tree, new updater tasks). Change nothing except last-run.md; do not write phaseA.status."
    run_agent A "$task" || warn "agent exited with an error in phase A"
fi
statusA=$(cat "$STATE/phaseA.status" 2>/dev/null || echo missing)

# ---------------------------------------------------------------- Phase B
if [[ $mode == dry ]]; then
    say "Phase B (dry): skipped. A real run updates packages, then runs Dusky's updater"
else
    say "Phase B1: system packages ($pkg)"
    hold=(); for p in $SYSUP_HOLD_PACKAGES; do hold+=(--ignore "$p"); done
    case $pkg in
        paru|yay) "$pkg" -Syu --noconfirm --sudoloop "${hold[@]}" 2>&1 | tee "$STATE/packages.log" || warn "$pkg reported an error" ;;
        pacman)   sudo -n pacman -Syu --noconfirm "${hold[@]}" 2>&1 | tee "$STATE/packages.log" || warn "pacman reported an error" ;;
    esac

    if build_profile; then
        if [[ $repo_mode == plain ]]; then
            say "Phase B2: Dusky updater (normal sync: you carry no local commits)"
            ( cd "$HOME" && python3 "$UPDATER" --force --profile "$STATE/profile.toml" ) 2>&1 | tee "$STATE/dusky-update.log" || warn "Dusky updater reported an error"
        elif [[ $statusA == ok ]]; then
            say "Phase B2: Dusky updater (git sync skipped: upstream was merged into your branch)"
            ( cd "$HOME" && python3 "$UPDATER" --skip-sync --force --profile "$STATE/profile.toml" ) 2>&1 | tee "$STATE/dusky-update.log" || warn "Dusky updater reported an error"
        else
            warn "Skipping Dusky updater: phase A status '$statusA' (your local commits were not merged)"
        fi
    fi
fi

# ---------------------------------------------------------------- Phase C
say "Phase C: verify"
if [[ $SYSUP_AGENT != none ]]; then
    task="Run Phase C of the procedure. Phase A status was '$statusA'."
    [[ $mode == dry ]] && task="Phase C, DRY mode: health checks only, no fixes, do not write root-actions.sh. Print the dry-run summary."
    run_agent C "$task" || warn "agent exited with an error in phase C"
fi
health_check

# ---------------------------------------------------------------- Phase D
if [[ $mode == run && -s $STATE/root-actions.sh ]]; then
    say "Phase D: the agent proposes running these as root"
    cat "$STATE/root-actions.sh"
    printf '\nRun them now? [y/N] '
    read -r reply
    if [[ ${reply,,} == y || ${reply,,} == yes ]]; then
        if sudo -n bash -euo pipefail "$STATE/root-actions.sh"; then
            echo "Root actions done." | tee -a "$STATE/last-run.md"
        else
            warn "a root action failed; see output above"; echo "Root actions FAILED." >> "$STATE/last-run.md"
        fi
    else
        echo "Root actions skipped by user." | tee -a "$STATE/last-run.md"
    fi
fi

say "Done. Report: $STATE/last-run.md"
