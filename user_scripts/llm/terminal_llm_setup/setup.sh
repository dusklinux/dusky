#!/usr/bin/env bash
# Unified user-space provisioning orchestrator for terminal_llm_setup.
# Builds the shared llama.cpp toolset, installs ~/.local/bin symlinks for all profiles,
# checks for PATH shadowing, and refreshes opencode.json if OpenCode V2 is installed.

set -euo pipefail

if (( EUID == 0 )); then
  printf '[llm] ERROR: Run setup.sh as your normal user, not as root or via sudo.\n' >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
# shellcheck source=./lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

_setup_usage() {
  cat <<'EOF'
Usage: setup.sh [OPTIONS]

Builds/verifies the unified native Clang + OpenMP (+ optional CUDA) llama.cpp toolset,
installs ~/.local/bin symlinks for `llm` and every profile in profiles/, checks
for PATH shadowing, and refreshes opencode.json if OpenCode V2 is installed.

Options:
  --backend <mode> Backend selection: auto (default), cuda, or cpu.
  --force          Force clean llama.cpp re-sync and rebuild even if binaries exist.
  --offline        Build from existing local llama.cpp checkout without network sync.
  --upgrade-deps   Run 'sudo pacman -Syu' for Arch build dependencies (incompatible with --offline).
  --links-only     Skip llama.cpp build; only refresh symlinks, PATH checks, and OpenCode config.
  -h, --help       Show this help message.

To install or manage OpenCode V2 itself, run: llm opencode --help
EOF
}

FORCE_REBUILD=0
OFFLINE=0
UPGRADE_DEPS=0
LINKS_ONLY=0
BACKEND=""

while (( $# > 0 )); do
  case "$1" in
    --backend)
      (( $# >= 2 )) || llm_die "--backend requires an argument (auto, cuda, or cpu)."
      BACKEND="$2"
      shift 2
      ;;
    --backend=*)
      BACKEND="${1#--backend=}"
      [[ -n "$BACKEND" ]] || llm_die "--backend= requires a non-empty value (auto, cuda, or cpu)."
      shift
      ;;
    --force)        FORCE_REBUILD=1; shift ;;
    --offline)      OFFLINE=1; shift ;;
    --upgrade-deps) UPGRADE_DEPS=1; shift ;;
    --links-only)   LINKS_ONLY=1; shift ;;
    -h|--help)      _setup_usage; exit 0 ;;
    *)              llm_die "Unknown option: $1 (run with --help for usage)" ;;
  esac
done

if (( LINKS_ONLY == 1 )) && (( FORCE_REBUILD == 1 || OFFLINE == 1 || UPGRADE_DEPS == 1 || ${#BACKEND} > 0 )); then
  llm_die "--links-only cannot be combined with --force, --offline, --upgrade-deps, or --backend."
fi

# 1. Ensure executable permissions across entrypoints and standalone libraries (read-only ISO safe).
for f in \
  "${LLM_ROOT_DIR}/llm" \
  "${LLM_ROOT_DIR}/setup.sh" \
  "${LLM_LIB_DIR}/build.sh" \
  "${LLM_LIB_DIR}/opencode.sh" \
  "${LLM_LIB_DIR}/bench.sh"; do
  [[ -x "$f" ]] || chmod +x -- "$f"
done

# 2. Build or verify unified llama.cpp binaries unless --links-only was requested.
if (( LINKS_ONLY == 0 )); then
  # shellcheck source=./lib/build.sh
  source "${LLM_LIB_DIR}/build.sh"

  declare -a BUILD_ARGS=()
  [[ -n "$BACKEND" ]]      && BUILD_ARGS+=(--backend "$BACKEND")
  (( FORCE_REBUILD == 1 )) && BUILD_ARGS+=(--force)
  (( OFFLINE == 1 ))       && BUILD_ARGS+=(--offline)
  (( UPGRADE_DEPS == 1 ))  && BUILD_ARGS+=(--upgrade-deps)

  llm_build_main "${BUILD_ARGS[@]}"
fi

# 3. Install/refresh ~/.local/bin symlinks for `llm` and all discovered profiles.
mkdir -p -- "$LLM_BIN_DIR"
ln -sfn -- "${LLM_ROOT_DIR}/llm" "${LLM_BIN_DIR}/llm"

declare -a PROFILES=()
mapfile -t PROFILES < <(list_profiles)

declare -A VALID_LINKS=(["llm"]=1)
declare -a INSTALLED_CMDS=(llm)
for p in "${PROFILES[@]}"; do
  ln -sfn -- "${LLM_ROOT_DIR}/llm" "${LLM_BIN_DIR}/${p}-chat"
  ln -sfn -- "${LLM_ROOT_DIR}/llm" "${LLM_BIN_DIR}/${p}-server"
  VALID_LINKS["${p}-chat"]=1
  VALID_LINKS["${p}-server"]=1
  INSTALLED_CMDS+=("${p}-chat" "${p}-server")
done

# Remove orphaned symlinks in LLM_BIN_DIR that still point to our unified dispatcher.
_had_nullglob=0
shopt -q nullglob && _had_nullglob=1
shopt -s nullglob
for link in "${LLM_BIN_DIR}"/*-chat "${LLM_BIN_DIR}"/*-server; do
  if [[ -L "$link" ]] && [[ "$(readlink -f -- "$link" 2>/dev/null || true)" == "${LLM_ROOT_DIR}/llm" ]]; then
    link_name="${link##*/}"
    if [[ -z "${VALID_LINKS[$link_name]+x}" ]]; then
      rm -f -- "$link"
      llm_log "Removed orphaned profile symlink: ${link}"
    fi
  fi
done
(( _had_nullglob == 0 )) && shopt -u nullglob

llm_log "Installed symlinks in ${LLM_BIN_DIR}: ${INSTALLED_CMDS[*]}"

# 4. PATH & shadowing verification (catches stale /usr/local/bin/<profile>-server).
case ":${PATH}:" in
  *":${LLM_BIN_DIR}:"*) ;;
  *)
    llm_warn "${LLM_BIN_DIR} is not currently on PATH. Add it to your shell / environment.d or run 'llm opencode'."
    ;;
esac

hash -r
canonical_llm="$(readlink -f -- "${LLM_ROOT_DIR}/llm")"
for cmd in "${INSTALLED_CMDS[@]}"; do
  resolved="$(command -v "$cmd" 2>/dev/null || true)"
  if [[ -n "$resolved" ]] && [[ "$(readlink -f -- "$resolved" 2>/dev/null || true)" != "$canonical_llm" ]]; then
    llm_warn "'${cmd}' resolves to '${resolved}' instead of '${LLM_BIN_DIR}/${cmd}'."
    llm_warn "  If '${resolved}' is a legacy launcher, ensure ${LLM_BIN_DIR} precedes it on PATH or remove the stale launcher."
  fi
done

# 5. Refresh OpenCode V2 configuration if OpenCode V2 is already installed.
_oc_bin=""
if [[ -x "${HOME}/.opencode/bin/opencode" ]]; then
  _oc_bin="${HOME}/.opencode/bin/opencode"
elif command -v opencode >/dev/null 2>&1; then
  _oc_bin="$(command -v opencode)"
fi

if [[ -n "$_oc_bin" ]]; then
  _oc_ver="$("$_oc_bin" --version 2>&1 || true)"
  if [[ "$_oc_ver" =~ (^|[^0-9])v?2\.[0-9]+\.[0-9]+ ]]; then
    llm_log "OpenCode V2 detected (${_oc_ver}); refreshing profile-driven opencode.json..."
    # shellcheck source=./lib/opencode.sh
    source "${LLM_LIB_DIR}/opencode.sh"
    llm_opencode_main --config-only
  else
    llm_warn "Non-V2 OpenCode binary detected at ${_oc_bin} (${_oc_ver:-unknown}); skipping opencode.json refresh. Run 'llm opencode' to install V2."
  fi
else
  llm_log "OpenCode not installed (optional: run 'llm opencode' anytime to install and configure OpenCode V2)."
fi

# 6. Non-fatal profile readiness summary.
printf '\n=== Profile Model Readiness ===\n'
if (( ${#PROFILES[@]} == 0 )); then
  printf '  (no profiles found in %s)\n' "$LLM_PROFILES_DIR"
else
  for p in "${PROFILES[@]}"; do
    if ! (
      load_profile "$p"
      err_msg=""
      if err_msg="$(verify_gguf_file "$PROFILE_MODEL" "$PROFILE_ID" 2>&1 >/dev/null)"; then
        def_tag=""
        [[ "$PROFILE_ID" == "$LLM_DEFAULT_PROFILE" ]] && def_tag=" [default]"
        printf '  %-16s : ready%s (%s)\n' "$PROFILE_ID" "$def_tag" "$PROFILE_MODEL"
      else
        err_msg="${err_msg%%$'\n'*}"
        err_msg="${err_msg#\[llm\] ERROR: }"
        printf '  %-16s : unavailable (%s)\n' "$PROFILE_ID" "${err_msg:-$PROFILE_MODEL}"
      fi
    ); then
      printf '  %-16s : ERROR (invalid profile config)\n' "$p"
    fi
  done
fi

server_hints=""
chat_hints=""
for p in "${PROFILES[@]}"; do
  server_hints+="${p}-server  |  "
  chat_hints+="${p}-chat  |  "
done

printf '\nSetup complete.\n'
printf '  List profiles : llm list\n'
printf '  Start server  : %sllm server <profile>\n' "$server_hints"
printf '  Terminal chat : %sllm chat <profile>\n' "$chat_hints"
printf '  Benchmark     : llm bench <profile> [--sweep | --live]\n'
