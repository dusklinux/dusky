#!/usr/bin/env bash
# Idempotent 8-phase OpenCode V2 CLI installer and profile-aware configurator
# for Arch Linux (pure Wayland/Hyprland, zero Xorg/XWayland, zero hardcoded paths).

[[ -n "${_LLM_OPENCODE_SOURCED:-}" ]] && return 0
readonly _LLM_OPENCODE_SOURCED=1

_LLM_OC_LIB_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
# shellcheck source=./common.sh
source "${_LLM_OC_LIB_DIR}/common.sh"

# ------------------------------------------------------------------------------
# Tunable Defaults
# ------------------------------------------------------------------------------
readonly _OC_INSTALL_URL="https://opencode.ai/v2/install"

_OC_INCLUDE_LMSTUDIO="${LLM_OPENCODE_INCLUDE_LMSTUDIO:-1}"
_OC_LMSTUDIO_BASE_URL="${LLM_LMSTUDIO_BASE_URL:-http://127.0.0.1:1234/v1}"
_OC_LMSTUDIO_CTX="${LLM_LMSTUDIO_CTX:-65536}"
_OC_LMSTUDIO_OUT="${LLM_LMSTUDIO_OUT:-16384}"

readonly _OC_PATH_BLOCK_START="# >>> opencode-setup PATH >>>"
readonly _OC_PATH_BLOCK_END="# <<< opencode-setup PATH <<<"

# ------------------------------------------------------------------------------
# Runtime State & Logging
# ------------------------------------------------------------------------------
_OC_RESET_STATE=0
_OC_SKIP_INSTALL=0
_OC_CONFIG_ONLY=0
_OC_SHOW_HELP=0
_OC_PINNED_VERSION=""
_OC_VERIFICATION_ACTIVE=0
_OC_EXPECTED_JSON=""
_OC_WORK_DIR=""
_OC_ACTIVE_TMP=""

_oc_log() {
  printf '[llm:opencode] %s\n' "$*"
}

_oc_warn() {
  printf '[llm:opencode] WARN: %s\n' "$*" >&2
}

_oc_die() {
  printf '[llm:opencode] ERROR: %s\n' "$*" >&2
  exit 1
}

_oc_usage() {
  cat <<'EOF'
Usage: llm opencode [OPTIONS]

Idempotently installs OpenCode V2 via the official installer, wires pure
Wayland/Hyprland environment.d + shell PATH entries, removes legacy V1/experimental
artifacts, and converges ~/.config/opencode/opencode.json from all enabled profiles.

Options:
  --version <ver>   Pin a specific OpenCode V2 version (e.g., 2.4.1). Default: latest V2.
  --skip-install    Skip binary download/upgrade (offline config & PATH convergence).
  --config-only     Regenerate and verify opencode.json from profiles only (no install/PATH changes).
  --reset-state     Wipe service.json, OpenCode state/data/cache dirs for clean regeneration.
  -h, --help        Show this help message.
EOF
}

_oc_stop_service() {
  local candidate="" bin=""
  for candidate in \
    "${1:-}" \
    "${_OC_HOME_BIN:-}" \
    "${_OC_LOCAL_BIN:-}/opencode" \
    "$(command -v opencode 2>/dev/null || true)"; do
    if [[ -n "$candidate" && -x "$candidate" ]]; then
      bin="$candidate"
      break
    fi
  done

  if [[ -n "$bin" ]]; then
    "$bin" service stop >/dev/null 2>&1 || true
  fi

  if command -v pgrep >/dev/null 2>&1; then
    local attempts=0
    while pgrep -u "$EUID" -f 'opencode serve --service' >/dev/null 2>&1; do
      attempts=$((attempts + 1))
      if (( attempts > 15 )); then
        _oc_warn "Background 'opencode serve --service' did not exit after 3s; continuing."
        break
      fi
      sleep 0.2
    done
  fi
}

_oc_cleanup() {
  if [[ -n "$_OC_ACTIVE_TMP" && -e "$_OC_ACTIVE_TMP" ]]; then
    rm -f -- "$_OC_ACTIVE_TMP"
  fi
  _OC_ACTIVE_TMP=""

  if [[ -n "$_OC_WORK_DIR" && -d "$_OC_WORK_DIR" ]]; then
    rm -rf -- "$_OC_WORK_DIR"
  fi
  _OC_WORK_DIR=""

  if (( _OC_VERIFICATION_ACTIVE == 1 )); then
    _oc_stop_service
    _OC_VERIFICATION_ACTIVE=0
  fi
}

_oc_atomic_write_if_changed() {
  local target="$1"
  local content="$2"
  local do_backup="${3:-0}"
  local parent_dir backup_file timestamp=""

  parent_dir="$(dirname -- "$target")"
  mkdir -p -- "$parent_dir"

  _OC_ACTIVE_TMP="$(mktemp "${target}.tmp.XXXXXX")"
  printf '%s' "$content" > "$_OC_ACTIVE_TMP"

  if [[ -f "$target" ]] && cmp -s -- "$_OC_ACTIVE_TMP" "$target"; then
    rm -f -- "$_OC_ACTIVE_TMP"
    _OC_ACTIVE_TMP=""
    _oc_log "Unchanged (no-op): ${target}"
    return 0
  fi

  if [[ -f "$target" && "$do_backup" == "1" ]]; then
    printf -v timestamp '%(%Y%m%d-%H%M%S)T' -1
    backup_file="${target}.bak.${timestamp}"
    cp -p -- "$target" "$backup_file"
    _oc_log "Backed up existing file to: ${backup_file}"
  fi

  if [[ -f "$target" ]]; then
    chmod --reference="$target" -- "$_OC_ACTIVE_TMP"
  else
    chmod 0644 -- "$_OC_ACTIVE_TMP"
  fi

  mv -f -- "$_OC_ACTIVE_TMP" "$target"
  _OC_ACTIVE_TMP=""
  _oc_log "Wrote: ${target}"
}

_oc_ensure_shell_rc_path_block() {
  local rc_file="$1"
  local bin_expr="$2"

  if [[ -f "$rc_file" ]] && grep -Fq -- "$_OC_PATH_BLOCK_START" "$rc_file"; then
    _oc_log "PATH block already present (no-op): ${rc_file}"
    return 0
  fi

  mkdir -p -- "$(dirname -- "$rc_file")"
  _OC_ACTIVE_TMP="$(mktemp "${rc_file}.tmp.XXXXXX")"

  if [[ -f "$rc_file" ]]; then
    cat -- "$rc_file" > "$_OC_ACTIVE_TMP"
    if [[ -s "$_OC_ACTIVE_TMP" ]] && [[ "$(tail -c 1 "$_OC_ACTIVE_TMP" | wc -l)" -eq 0 ]]; then
      printf '\n' >> "$_OC_ACTIVE_TMP"
    fi
    printf '\n' >> "$_OC_ACTIVE_TMP"
  fi

  cat >> "$_OC_ACTIVE_TMP" <<EOF
${_OC_PATH_BLOCK_START}
case ":\$PATH:" in
    *":${bin_expr}:"*) ;;
    *) export PATH="${bin_expr}:\$PATH" ;;
esac
${_OC_PATH_BLOCK_END}
EOF

  if [[ -f "$rc_file" ]]; then
    chmod --reference="$rc_file" -- "$_OC_ACTIVE_TMP"
  else
    chmod 0644 -- "$_OC_ACTIVE_TMP"
  fi

  mv -f -- "$_OC_ACTIVE_TMP" "$rc_file"
  _OC_ACTIVE_TMP=""
  _oc_log "Appended guarded PATH block to: ${rc_file}"
}

_oc_parse_args() {
  _OC_RESET_STATE=0
  _OC_SKIP_INSTALL=0
  _OC_CONFIG_ONLY=0
  _OC_SHOW_HELP=0
  _OC_PINNED_VERSION=""

  while (( $# > 0 )); do
    case "$1" in
      --reset-state)
        _OC_RESET_STATE=1
        shift
        ;;
      --skip-install)
        _OC_SKIP_INSTALL=1
        shift
        ;;
      --config-only)
        _OC_CONFIG_ONLY=1
        shift
        ;;
      --version)
        (( $# >= 2 )) || _oc_die "--version requires an argument (e.g., --version 2.4.1)"
        _OC_PINNED_VERSION="$2"
        shift 2
        ;;
      --version=*)
        _OC_PINNED_VERSION="${1#--version=}"
        [[ -n "$_OC_PINNED_VERSION" ]] || _oc_die "--version= requires a non-empty value"
        shift
        ;;
      -h|--help)
        _OC_SHOW_HELP=1
        return 0
        ;;
      *)
        _oc_die "Unknown option: $1 (run with --help for usage)"
        ;;
    esac
  done

  if [[ -n "$_OC_PINNED_VERSION" ]]; then
    [[ "$_OC_PINNED_VERSION" =~ ^v?2\.[0-9]+\.[0-9]+([.-][0-9A-Za-z._-]+)?$ ]] \
      || _oc_die "Pinned version must be OpenCode V2 (2.x.y); got: ${_OC_PINNED_VERSION}"
    _OC_PINNED_VERSION="${_OC_PINNED_VERSION#v}"
  fi
}

# ------------------------------------------------------------------------------
# Phase 1: Runtime Discovery & Preflight
# ------------------------------------------------------------------------------
_oc_phase_preflight() {
  _oc_log "Phase 1/8: Runtime discovery and preflight checks..."

  (( EUID != 0 )) || _oc_die "Do not run as root. OpenCode V2 binaries, config, SQLite DB, and service are per-user."
  [[ -n "${HOME:-}" && -d "$HOME" ]] || _oc_die "HOME is unset or does not exist."

  local arch
  arch="$(uname -m)"
  [[ "$arch" == "x86_64" ]] || _oc_die "Unsupported architecture '${arch}' (expected x86_64)."

  if (( _OC_CONFIG_ONLY == 0 )); then
    command -v pacman >/dev/null 2>&1 || _oc_die "pacman not found; installer targets Arch Linux."
  fi

  _OC_LOCAL_BIN="$LLM_BIN_DIR"
  _OC_HOME_BIN="${HOME}/.opencode/bin/opencode"
  _OC_CONFIG_DIR="${XDG_CONFIG_HOME}/opencode"
  _OC_DATA_DIR="${XDG_DATA_HOME}/opencode"
  _OC_STATE_DIR="${XDG_STATE_HOME}/opencode"
  _OC_CACHE_DIR="${XDG_CACHE_HOME}/opencode"
  _OC_ENV_D_DIR="${XDG_CONFIG_HOME}/environment.d"

  unset OPENCODE_CONFIG OPENCODE_CONFIG_DIR OPENCODE_CONFIG_CONTENT OPENCODE_INSTALL_DIR XDG_BIN_DIR

  _oc_log "Resolved HOME=${HOME} | CONFIG=${_OC_CONFIG_DIR} | BIN=${_OC_LOCAL_BIN}"
}

# ------------------------------------------------------------------------------
# Phase 2: Conflict Guard (Single-Source V2 Enforcement)
# ------------------------------------------------------------------------------
_oc_phase_conflict_guard() {
  _oc_log "Phase 2/8: Checking for conflicting OpenCode installations..."

  local -a conflicts=()
  local pkg
  for pkg in opencode opencode-bin opencode-beta opencode-git; do
    if pacman -Q "$pkg" >/dev/null 2>&1; then
      conflicts+=("pacman package '${pkg}' installed -> remove with: sudo pacman -Rns ${pkg}")
    fi
  done

  local sys_bin
  for sys_bin in /usr/bin/opencode /usr/local/bin/opencode; do
    if [[ -e "$sys_bin" || -L "$sys_bin" ]]; then
      conflicts+=("system binary/symlink present at '${sys_bin}' -> remove it before running this script")
    fi
  done

  if command -v npm >/dev/null 2>&1; then
    local npm_root
    npm_root="$(npm root -g 2>/dev/null || true)"
    if [[ -n "$npm_root" ]]; then
      if [[ -d "${npm_root}/opencode-ai" ]]; then
        conflicts+=("global npm package 'opencode-ai' (V1) detected -> remove with: npm uninstall -g opencode-ai")
      fi
      if [[ -d "${npm_root}/@opencode/cli" ]]; then
        conflicts+=("global npm package '@opencode/cli' detected -> remove with: npm uninstall -g @opencode/cli")
      fi
    fi
  fi

  if (( ${#conflicts[@]} > 0 )); then
    printf '[llm:opencode] ERROR: Conflicting OpenCode installation(s) detected:\n' >&2
    local item
    for item in "${conflicts[@]}"; do
      printf '  - %s\n' "$item" >&2
    done
    exit 1
  fi

  _oc_log "No conflicting installations found."
}

# ------------------------------------------------------------------------------
# Phase 3: Minimal Arch Helper Sync (Zero-Sudo When Satisfied)
# ------------------------------------------------------------------------------
_oc_phase_arch_helpers() {
  _oc_log "Phase 3/8: Checking Arch Linux runtime helpers..."
  ensure_arch_packages 0 0 curl tar git ripgrep wl-clipboard diffutils python
}

# ------------------------------------------------------------------------------
# Phase 4: Daemon Quiesce & Targeted Legacy Artifact Purge
# ------------------------------------------------------------------------------
_oc_phase_quiesce_and_purge() {
  _oc_log "Phase 4/8: Quiescing background daemon and purging legacy V1/experimental artifacts..."

  _oc_stop_service

  local -a legacy_paths=(
    "${HOME}/.opencode/bin/opencode2"
    "${_OC_CONFIG_DIR}/identity.json"
    "${_OC_CONFIG_DIR}/unlimited-identity.json"
  )

  local pkg_json="${_OC_CONFIG_DIR}/package.json"
  if (( _OC_RESET_STATE == 1 )) || { [[ -f "$pkg_json" ]] && grep -Fq '"@opencode-ai/plugin"' "$pkg_json"; }; then
    legacy_paths+=(
      "$pkg_json"
      "${_OC_CONFIG_DIR}/package-lock.json"
      "${_OC_CONFIG_DIR}/bun.lock"
      "${_OC_CONFIG_DIR}/bun.lockb"
      "${_OC_CONFIG_DIR}/node_modules"
    )
  fi

  local p
  for p in "${legacy_paths[@]}"; do
    if [[ -e "$p" || -L "$p" ]]; then
      rm -rf -- "$p"
      _oc_log "Removed legacy artifact: ${p}"
    fi
  done

  if [[ -d "$_OC_CONFIG_DIR" ]]; then
    local had_nullglob=0
    shopt -q nullglob && had_nullglob=1
    shopt -s nullglob

    local match base
    for match in \
      "${_OC_CONFIG_DIR}"/*bridge* \
      "${_OC_CONFIG_DIR}"/*unlimited*; do
      base="${match##*/}"
      case "$base" in
        opencode.json|opencode.jsonc|cli.json|service.json) continue ;;
      esac
      rm -rf -- "$match"
      _oc_log "Removed experimental artifact: ${match}"
    done

    (( had_nullglob == 0 )) && shopt -u nullglob
  fi

  if (( _OC_RESET_STATE == 1 )); then
    _oc_log "--reset-state specified: wiping service.json, OpenCode state/data/cache dirs..."
    local -a state_paths=(
      "${_OC_CONFIG_DIR}/service.json"
      "$_OC_STATE_DIR"
      "$_OC_DATA_DIR"
      "$_OC_CACHE_DIR"
    )
    for p in "${state_paths[@]}"; do
      if [[ -e "$p" || -L "$p" ]]; then
        rm -rf -- "$p"
        _oc_log "Reset state path: ${p}"
      fi
    done
  fi
}

# ------------------------------------------------------------------------------
# Phase 5: Official V2 Binary Install & Canonical Symlink
# ------------------------------------------------------------------------------
_oc_phase_install_v2() {
  _oc_log "Phase 5/8: Installing OpenCode V2 via official installer (${_OC_INSTALL_URL})..."

  local do_download=1
  if (( _OC_SKIP_INSTALL == 1 )); then
    do_download=0
    _oc_log "--skip-install specified: reusing existing OpenCode V2 binary."
  elif [[ -n "$_OC_PINNED_VERSION" && -x "$_OC_HOME_BIN" ]]; then
    local current_ver
    current_ver="$("$_OC_HOME_BIN" --version 2>&1 || true)"
    if [[ "$current_ver" =~ (^|[^0-9])v?"$_OC_PINNED_VERSION"($|[^0-9A-Za-z._-]) ]]; then
      do_download=0
      _oc_log "Pinned version ${_OC_PINNED_VERSION} already installed (${current_ver}); skipping download."
    fi
  fi

  if (( do_download == 1 )); then
    local -a installer_args=(--no-modify-path)
    if [[ -n "$_OC_PINNED_VERSION" ]]; then
      installer_args+=(--version "$_OC_PINNED_VERSION")
      _oc_log "Pinning OpenCode V2 version: ${_OC_PINNED_VERSION}"
    fi

    # Keep native ~/.opencode/bin/opencode target so `opencode upgrade` remains intact.
    curl -fsSL "$_OC_INSTALL_URL" \
      | env -u OPENCODE_INSTALL_DIR -u XDG_BIN_DIR bash -s -- "${installer_args[@]}"
  fi

  [[ -x "$_OC_HOME_BIN" ]] \
    || _oc_die "Expected OpenCode V2 binary not found or not executable at: ${_OC_HOME_BIN}"

  local raw_version
  raw_version="$("$_OC_HOME_BIN" --version 2>&1)"
  [[ "$raw_version" =~ (^|[^0-9])v?2\.[0-9]+\.[0-9]+ ]] \
    || _oc_die "Installed binary is not OpenCode V2 (reported: ${raw_version})"

  mkdir -p -- "$_OC_LOCAL_BIN"
  ln -sfn -- "$_OC_HOME_BIN" "${_OC_LOCAL_BIN}/opencode"
  _oc_log "Installed ${raw_version} -> symlinked ${_OC_LOCAL_BIN}/opencode -> ${_OC_HOME_BIN}"
}

# ------------------------------------------------------------------------------
# Phase 6: Pure Wayland/Hyprland & Shell PATH Wiring
# ------------------------------------------------------------------------------
_oc_phase_wire_path() {
  _oc_log "Phase 6/8: Wiring Wayland/Hyprland environment.d and shell PATH..."

  local bin_rel_envd="$_OC_LOCAL_BIN"
  local bin_rel_sh="$_OC_LOCAL_BIN"
  if [[ "$_OC_LOCAL_BIN" == "${HOME}/"* ]]; then
    local suffix="${_OC_LOCAL_BIN#"${HOME}/"}"
    bin_rel_envd="\${HOME}/${suffix}"
    bin_rel_sh="\$HOME/${suffix}"
  fi

  local env_d_file="${_OC_ENV_D_DIR}/50-opencode-path.conf"
  local env_d_content
  printf -v env_d_content '# Managed by terminal_llm_setup/lib/opencode.sh\nPATH=%s${PATH:+:${PATH}}\n' "$bin_rel_envd"
  _oc_atomic_write_if_changed "$env_d_file" "$env_d_content" 0

  if command -v bash >/dev/null 2>&1 && { [[ -f "${HOME}/.bashrc" ]] || [[ "${SHELL:-}" == */bash ]]; }; then
    _oc_ensure_shell_rc_path_block "${HOME}/.bashrc" "$bin_rel_sh"
  fi

  local zshrc_path="${ZDOTDIR:-$HOME}/.zshrc"
  if command -v zsh >/dev/null 2>&1 && { [[ -f "$zshrc_path" ]] || [[ "${SHELL:-}" == */zsh ]]; }; then
    _oc_ensure_shell_rc_path_block "$zshrc_path" "$bin_rel_sh"
  fi

  if command -v fish >/dev/null 2>&1; then
    local fish_conf="${XDG_CONFIG_HOME}/fish/conf.d/50-opencode-path.fish"
    local fish_content
    printf -v fish_content '# Managed by terminal_llm_setup/lib/opencode.sh\nfish_add_path -g "%s"\n' "$bin_rel_sh"
    _oc_atomic_write_if_changed "$fish_conf" "$fish_content" 0
  fi
}

# ------------------------------------------------------------------------------
# Phase 7: Dynamic Python 3.15 Endpoint-Grouped opencode.json Convergence
# ------------------------------------------------------------------------------
_oc_emit_profile_records() {
  local -a profiles=()
  mapfile -t profiles < <(list_profiles)
  local p
  for p in "${profiles[@]}"; do
    (
      load_profile "$p"
      [[ "$PROFILE_OPENCODE_ENABLED" == "1" ]] || exit 0
      printf '%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0%s\0' \
        "$PROFILE_ID" \
        "$PROFILE_NAME" \
        "$PROFILE_ALIAS" \
        "$PROFILE_HOST" \
        "$PROFILE_PORT" \
        "$PROFILE_CTX" \
        "$PROFILE_OPENCODE_MAX_OUTPUT" \
        "$PROFILE_OPENCODE_PROVIDER" \
        "$PROFILE_OPENCODE_PROVIDER_NAME"
    )
  done
}

_oc_phase_deploy_config() {
  _oc_log "Phase 7/8: Converging profile-driven V2 opencode.json (grouped by endpoint)..."

  command -v python3 >/dev/null 2>&1 || _oc_die "python3 is required to generate opencode.json."

  mkdir -p -- "$_OC_CONFIG_DIR"
  local config_file="${_OC_CONFIG_DIR}/opencode.json"

  local records_tmp="${_OC_WORK_DIR}/profiles.nul"
  _oc_emit_profile_records > "$records_tmp"

  local config_content
  config_content="$(
    python3 - \
      "$_OC_INCLUDE_LMSTUDIO" \
      "$_OC_LMSTUDIO_BASE_URL" \
      "$_OC_LMSTUDIO_CTX" \
      "$_OC_LMSTUDIO_OUT" \
      "${LLM_DEFAULT_PROFILE:-inkling}" \
      "$records_tmp" <<'PYEOF'
import json
import re
import sys
from pathlib import Path

include_lmstudio = sys.argv[1] == "1"
lmstudio_url = sys.argv[2]
lmstudio_ctx = int(sys.argv[3])
lmstudio_out = min(int(sys.argv[4]), lmstudio_ctx)
default_profile = sys.argv[5]
records_path = Path(sys.argv[6])

raw = records_path.read_bytes()
fields = [f.decode("utf-8") for f in raw.split(b"\0")]
if fields and fields[-1] == "":
    fields.pop()

if len(fields) % 9 != 0:
    sys.stderr.write(f"[llm:opencode] ERROR: Malformed profile metadata stream ({len(fields)} fields).\n")
    sys.exit(1)

providers: dict[str, dict] = {}
default_model_ref = ""

if include_lmstudio:
    providers["lmstudio"] = {
        "name": "LM Studio",
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {
            "baseURL": lmstudio_url,
        },
        "models": {
            "nanbeige4.1-3b": {
                "name": "Nanbeige 4.1 3B",
                "limit": {
                    "context": lmstudio_ctx,
                    "output": lmstudio_out,
                },
            },
            "glm-4.7-flash": {
                "name": "GLM 4.7 Flash",
                "limit": {
                    "context": lmstudio_ctx,
                    "output": lmstudio_out,
                },
            },
        },
    }

for i in range(0, len(fields), 9):
    (
        profile_id,
        profile_name,
        profile_alias,
        host,
        port,
        ctx_str,
        out_str,
        explicit_provider,
        explicit_provider_name,
    ) = fields[i : i + 9]

    host = host or "127.0.0.1"
    port = port or "8080"

    # Map wildcard bind addresses to loopback client URLs for OpenCode.
    if host == "0.0.0.0":
        client_host = "127.0.0.1"
    elif host in ("::", "[::]"):
        client_host = "::1"
    elif host.startswith("[") and host.endswith("]"):
        client_host = host[1:-1]
    else:
        client_host = host

    url_host = f"[{client_host}]" if ":" in client_host else client_host
    base_url = f"http://{url_host}:{port}/v1"

    if explicit_provider:
        prov_id = explicit_provider
        prov_name = explicit_provider_name or explicit_provider
    elif client_host in ("127.0.0.1", "localhost") and str(port) == "8080":
        prov_id = "llama-server"
        prov_name = explicit_provider_name or "Local llama-server"
    elif client_host in ("127.0.0.1", "localhost"):
        prov_id = f"llama-server-{port}"
        prov_name = explicit_provider_name or f"Local llama-server ({client_host}:{port})"
    else:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", f"{client_host}-{port}").strip("-")
        prov_id = f"llama-server-{slug}"
        prov_name = explicit_provider_name or f"Local llama-server ({url_host}:{port})"

    ctx_parsed = int(ctx_str) if ctx_str else 0
    ctx_val = ctx_parsed if ctx_parsed > 0 else 32768
    out_val = int(out_str) if out_str else 8192
    if out_val > ctx_val:
        out_val = ctx_val

    if prov_id in providers:
        existing_url = providers[prov_id]["settings"]["baseURL"]
        if existing_url != base_url:
            sys.stderr.write(
                f"[llm:opencode] ERROR: Profile '{profile_id}' maps provider '{prov_id}' to "
                f"{base_url}, conflicting with existing baseURL {existing_url}.\n"
            )
            sys.exit(1)
    else:
        providers[prov_id] = {
            "name": prov_name,
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {
                "baseURL": base_url,
            },
            "models": {},
        }

    model_id = profile_alias or profile_id
    if model_id in providers[prov_id]["models"]:
        sys.stderr.write(
            f"[llm:opencode] ERROR: Duplicate model ID '{model_id}' under provider '{prov_id}' "
            f"(profile '{profile_id}').\n"
        )
        sys.exit(1)

    providers[prov_id]["models"][model_id] = {
        "name": profile_name or model_id,
        "limit": {
            "context": ctx_val,
            "output": out_val,
        },
    }
    if profile_id == default_profile:
        default_model_ref = f"{prov_id}/{model_id}"

config: dict = {
    "$schema": "https://opencode.ai/config.json",
}
if default_model_ref:
    config["model"] = default_model_ref
config["providers"] = providers
config["permissions"] = [
        {"action": "shell", "resource": "*", "effect": "allow"},
        {"action": "edit", "resource": "*", "effect": "allow"},
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "external_directory", "resource": "*", "effect": "allow"},
        {"action": "doom_loop", "resource": "*", "effect": "allow"},
]

sys.stdout.write(json.dumps(config, indent=2) + "\n")
PYEOF
  )"

  _OC_EXPECTED_JSON="$config_content"
  _oc_atomic_write_if_changed "$config_file" "$config_content" 1
}

# ------------------------------------------------------------------------------
# Phase 8: Structural V2 Self-Verification & Clean Daemon Quiesce
# ------------------------------------------------------------------------------
_oc_verify_debug_config() {
  local oc_bin="$1"
  local config_file="${_OC_CONFIG_DIR}/opencode.json"

  if [[ -f "${_OC_CONFIG_DIR}/opencode.jsonc" ]]; then
    _oc_warn "Found ${_OC_CONFIG_DIR}/opencode.jsonc; OpenCode loads .jsonc at higher priority than opencode.json."
  fi

  local expected_tmp="${_OC_WORK_DIR}/expected.json"
  local debug_out="${_OC_WORK_DIR}/debug_stdout.json"
  local debug_err="${_OC_WORK_DIR}/debug_stderr.log"
  printf '%s' "$_OC_EXPECTED_JSON" > "$expected_tmp"

  # Stop any running background OpenCode service first so `debug config`
  # reads the newly written opencode.json instead of a cached in-memory copy.
  _oc_stop_service "$oc_bin"

  _OC_VERIFICATION_ACTIVE=1
  local rc=0
  (
    cd -- "$HOME" && OPENCODE_DISABLE_PROJECT_CONFIG=1 "$oc_bin" debug config
  ) >"$debug_out" 2>"$debug_err" || rc=$?

  if (( rc != 0 )); then
    printf '[llm:opencode] ERROR: '\''opencode debug config'\'' failed (exit %d):\n' "$rc" >&2
    [[ -s "$debug_err" ]] && cat -- "$debug_err" >&2
    [[ -s "$debug_out" ]] && cat -- "$debug_out" >&2
    exit 1
  fi

  if ! python3 - "$expected_tmp" "$debug_out" "$config_file" <<'PYEOF'
import json
import os
import sys
from pathlib import Path

expected = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
raw_stdout = Path(sys.argv[2]).read_text(encoding="utf-8").strip()
expected_config_real = os.path.realpath(sys.argv[3])

def deep_merge(dst: dict, src: dict) -> dict:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        elif isinstance(v, dict):
            dst[k] = deep_merge({}, v)
        else:
            dst[k] = v
    return dst

try:
    parsed = json.loads(raw_stdout)
except json.JSONDecodeError as exc:
    sys.stderr.write(f"[llm:opencode] ERROR: Failed to parse 'opencode debug config' stdout JSON: {exc}\n")
    sys.exit(1)

if not isinstance(parsed, list):
    sys.stderr.write("[llm:opencode] ERROR: Expected OpenCode V2 'debug config' JSON array of source records.\n")
    sys.exit(1)

actual_providers: dict = {}
actual_perms: list = []
actual_model: dict | str | None = None
matched_doc = False
info_count = 0

for entry in parsed:
    if not isinstance(entry, dict):
        continue
    info = entry.get("info")
    if not isinstance(info, dict):
        continue
    info_count += 1
    entry_path = entry.get("path")
    if isinstance(entry_path, str) and os.path.realpath(entry_path) == expected_config_real:
        matched_doc = True

    if "model" in info:
        actual_model = info["model"]

    provs = info.get("providers")
    if isinstance(provs, dict):
        deep_merge(actual_providers, provs)

    perms = info.get("permissions")
    if isinstance(perms, list):
        actual_perms.extend(perms)

errors: list[str] = []

exp_default = expected.get("model")
if isinstance(exp_default, str) and "/" in exp_default:
    exp_def_prov, exp_def_mod = exp_default.split("/", 1)
    if isinstance(actual_model, dict):
        if actual_model.get("providerID") != exp_def_prov or actual_model.get("model") != exp_def_mod:
            errors.append(
                f"default model mismatch (expected {exp_def_prov}/{exp_def_mod}, got {actual_model})"
            )
    elif actual_model != exp_default:
        errors.append(f"default model mismatch (expected '{exp_default}', got '{actual_model}')")

if info_count == 0:
    errors.append("config source array contained no 'info' documents")
if not matched_doc:
    errors.append(f"config source array did not include '{expected_config_real}'")
if not actual_providers:
    errors.append("normalized V2 config missing 'providers' object")

for prov_id, exp_prov in expected["providers"].items():
    act_prov = actual_providers.get(prov_id)
    if not isinstance(act_prov, dict):
        errors.append(f"missing provider '{prov_id}'")
        continue

    act_settings = act_prov.get("settings")
    exp_url = exp_prov["settings"]["baseURL"]
    if not isinstance(act_settings, dict) or act_settings.get("baseURL") != exp_url:
        got_url = act_settings.get("baseURL") if isinstance(act_settings, dict) else None
        errors.append(f"provider '{prov_id}' baseURL mismatch (expected '{exp_url}', got '{got_url}')")

    act_models = act_prov.get("models")
    if not isinstance(act_models, dict):
        errors.append(f"provider '{prov_id}' missing 'models' object")
        continue

    for model_id, exp_model in exp_prov["models"].items():
        act_model = act_models.get(model_id)
        if not isinstance(act_model, dict):
            errors.append(f"provider '{prov_id}' missing model '{model_id}'")
            continue
        if act_model.get("name") != exp_model["name"]:
            errors.append(
                f"provider '{prov_id}' model '{model_id}' name mismatch "
                f"(expected '{exp_model['name']}', got '{act_model.get('name')}')"
            )
        act_limit = act_model.get("limit")
        exp_limit = exp_model["limit"]
        if not isinstance(act_limit, dict):
            errors.append(f"provider '{prov_id}' model '{model_id}' missing 'limit' object")
            continue
        if act_limit.get("context") != exp_limit["context"]:
            errors.append(
                f"provider '{prov_id}' model '{model_id}' context limit mismatch "
                f"(expected {exp_limit['context']}, got {act_limit.get('context')})"
            )
        if act_limit.get("output") != exp_limit["output"]:
            errors.append(
                f"provider '{prov_id}' model '{model_id}' output limit mismatch "
                f"(expected {exp_limit['output']}, got {act_limit.get('output')})"
            )

allowed_actions = {
    p.get("action")
    for p in actual_perms
    if isinstance(p, dict) and p.get("effect") == "allow"
}
for req_action in ("shell", "edit", "read", "external_directory", "doom_loop"):
    if req_action not in allowed_actions:
        errors.append(f"missing allow permission for action '{req_action}'")

if errors:
    sys.stderr.write("[llm:opencode] ERROR: Structural V2 verification of 'opencode debug config' failed:\n")
    for err in errors:
        sys.stderr.write(f"  - {err}\n")
    sys.exit(1)
PYEOF
  then
    [[ -s "$debug_err" ]] && cat -- "$debug_err" >&2
    [[ -s "$debug_out" ]] && cat -- "$debug_out" >&2
    exit 1
  fi

  # Quiesce any daemon spawned by `opencode debug config` so the user's real Hyprland
  # Wayland session initializes the service with its native environment.
  _oc_stop_service
  _OC_VERIFICATION_ACTIVE=0
}

_oc_phase_verify() {
  _oc_log "Phase 8/8: Verifying OpenCode V2 binary, PATH resolution, and normalized config..."

  if (( _OC_CONFIG_ONLY == 1 )); then
    local oc_bin=""
    if [[ -x "${_OC_LOCAL_BIN}/opencode" ]]; then
      oc_bin="${_OC_LOCAL_BIN}/opencode"
    elif [[ -x "$_OC_HOME_BIN" ]]; then
      oc_bin="$_OC_HOME_BIN"
    elif command -v opencode >/dev/null 2>&1; then
      oc_bin="$(command -v opencode)"
    fi

    if [[ -z "$oc_bin" ]]; then
      _oc_warn "opencode binary not installed; wrote opencode.json without live schema verification."
      return 0
    fi

    _oc_verify_debug_config "$oc_bin"
    _oc_log "Verified normalized profile-driven opencode.json and stopped temporary daemon."
    return 0
  fi

  export PATH="${_OC_LOCAL_BIN}:${PATH}"
  hash -r

  local resolved_bin canonical_target
  resolved_bin="$(command -v opencode)" \
    || _oc_die "opencode not found on PATH after wiring ${_OC_LOCAL_BIN}"
  [[ "$resolved_bin" == "${_OC_LOCAL_BIN}/opencode" ]] \
    || _oc_die "command -v opencode resolved to '${resolved_bin}' instead of '${_OC_LOCAL_BIN}/opencode'"

  canonical_target="$(readlink -f -- "$_OC_HOME_BIN")"
  [[ "$(readlink -f -- "$resolved_bin")" == "$canonical_target" ]] \
    || _oc_die "${_OC_LOCAL_BIN}/opencode does not resolve to ${canonical_target}"

  local -a all_path_bins=()
  mapfile -t all_path_bins < <(type -aP opencode)
  local b
  for b in "${all_path_bins[@]}"; do
    if [[ "$(readlink -f -- "$b")" != "$canonical_target" ]]; then
      _oc_die "Shadowed or duplicate opencode binary detected on PATH: ${b}"
    fi
  done

  local version_out
  version_out="$(opencode --version 2>&1)"
  [[ "$version_out" =~ (^|[^0-9])v?2\.[0-9]+\.[0-9]+ ]] \
    || _oc_die "Unexpected version from 'opencode --version': ${version_out}"
  _oc_log "Verified version: ${version_out}"

  _oc_verify_debug_config "$resolved_bin"
  _oc_log "Verified normalized providers, models, limits, permissions, and stopped temporary daemon."

  local -a discovered_profiles=()
  mapfile -t discovered_profiles < <(list_profiles)
  local server_examples=""
  if (( ${#discovered_profiles[@]} > 0 )); then
    local joined="${discovered_profiles[*]/%/-server}"
    server_examples=" (e.g., ${joined// /, })"
  fi

  printf '\n[llm:opencode] Setup complete.\n'
  printf '[llm:opencode] Local backends are NOT auto-started. Before using a model in OpenCode:\n'
  printf '  - Start any local llama-server profile:  llm server <profile>%s\n' "$server_examples"
  if [[ "$_OC_INCLUDE_LMSTUDIO" == "1" ]]; then
    printf '  - Or start LM Studio local server on %s\n' "$_OC_LMSTUDIO_BASE_URL"
  fi
  printf '  - Open a new terminal (or re-login for Hyprland/environment.d), run: opencode\n'
}

llm_opencode_main() {
  _oc_parse_args "$@"
  if (( _OC_SHOW_HELP == 1 )); then
    _oc_usage
    return 0
  fi

  _OC_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/terminal-llm-opencode.XXXXXX")"
  trap _oc_cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  _oc_phase_preflight
  if (( _OC_CONFIG_ONLY == 1 )); then
    _oc_phase_deploy_config
    _oc_phase_verify
  else
    _oc_phase_conflict_guard
    _oc_phase_arch_helpers
    _oc_phase_quiesce_and_purge
    _oc_phase_install_v2
    _oc_phase_wire_path
    _oc_phase_deploy_config
    _oc_phase_verify
  fi

  _oc_cleanup
  trap - EXIT INT TERM
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  llm_opencode_main "$@"
fi
