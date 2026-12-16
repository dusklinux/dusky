#!/usr/bin/env bash
# Shared runtime library for terminal_llm_setup.
# Provides XDG resolution, zero-fork active NVIDIA GPU discovery, shared Arch package sync,
# profile loading & validation, multi-shard GGUF + mount checks, GPU/Vulkan/OpenMP/LLAMA_ARG
# isolation, cgroup-aware 4-mode hybrid CPU topology discovery, override-aware llama.cpp
# argument composition, VRAM process lifecycle, and FD-flushed chat logging.

[[ -n "${_LLM_COMMON_SOURCED:-}" ]] && return 0
readonly _LLM_COMMON_SOURCED=1

# ------------------------------------------------------------------------------
# Runtime Path & XDG Resolution (Zero Hardcoded Usernames or Home Paths)
# ------------------------------------------------------------------------------
LLM_LIB_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
LLM_ROOT_DIR="$(cd -- "${LLM_LIB_DIR}/.." && pwd -P)"
LLM_PROFILES_DIR="${LLM_PROFILES_DIR:-${LLM_ROOT_DIR}/profiles}"

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
XDG_STATE_HOME="${XDG_STATE_HOME:-${HOME}/.local/state}"
XDG_CACHE_HOME="${XDG_CACHE_HOME:-${HOME}/.cache}"

LLM_BIN_DIR="${LLM_BIN_DIR:-${XDG_BIN_HOME:-${HOME}/.local/bin}}"
LLM_DATA_DIR="${LLM_DATA_DIR:-${XDG_DATA_HOME}/terminal_llm_setup}"
LLM_RUNTIME_BIN_DIR="${LLM_RUNTIME_BIN_DIR:-${LLM_DATA_DIR}/bin}"
# shellcheck disable=SC2034
LLM_BUILD_INFO_FILE="${LLM_DATA_DIR}/build-info.env"
LLM_SRC_DIR="${LLM_SRC_DIR:-${LLM_DATA_DIR}/llama.cpp}"
# shellcheck disable=SC2034
LLM_REPO_URL="${LLM_REPO_URL:-https://github.com/ggml-org/llama.cpp.git}"
# shellcheck disable=SC2034
LLM_MODELS_DIR="${LLM_MODELS_DIR:-/mnt/media/downloads/llm/models}"

LLM_CLI_BIN="${LLM_CLI_BIN:-${LLM_RUNTIME_BIN_DIR}/llama-cli}"
LLM_SERVER_BIN="${LLM_SERVER_BIN:-${LLM_RUNTIME_BIN_DIR}/llama-server}"
LLM_BENCH_BIN="${LLM_BENCH_BIN:-${LLM_RUNTIME_BIN_DIR}/llama-bench}"
LLM_CHATS_DIR="${LLM_CHATS_DIR:-${LLM_DATA_DIR}/chats}"
# shellcheck disable=SC2034
LLM_BENCH_DIR="${LLM_BENCH_DIR:-${LLM_DATA_DIR}/benchmarks}"

# ------------------------------------------------------------------------------
# Logging Helpers
# ------------------------------------------------------------------------------
llm_log() {
  printf '[llm] %s\n' "$*"
}

llm_warn() {
  printf '[llm] WARN: %s\n' "$*" >&2
}

llm_die() {
  printf '[llm] ERROR: %s\n' "$*" >&2
  exit 1
}

# ------------------------------------------------------------------------------
# Zero-Fork Active NVIDIA GPU Detection & Safe nvidia-smi Wrapper
# ------------------------------------------------------------------------------
has_active_nvidia_gpu() {
  if [[ -n "${CUDA_VISIBLE_DEVICES+x}" ]]; then
    local cvd="${CUDA_VISIBLE_DEVICES//[[:space:]]/}"
    if [[ -z "$cvd" || "$cvd" == "-1" || "$cvd" == "NoDevFiles" ]]; then
      return 1
    fi
  fi

  local had_nullglob=0
  shopt -q nullglob && had_nullglob=1
  shopt -s nullglob
  local -a devs=(/sys/bus/pci/drivers/nvidia/*:*)
  (( had_nullglob == 0 )) && shopt -u nullglob

  local dev
  for dev in "${devs[@]}"; do
    [[ -e "${dev}/vendor" ]] && return 0
  done
  return 1
}

query_nvidia_gpu_csv() {
  local query="$1"
  local extra_fmt="${2:-}"

  has_active_nvidia_gpu || return 1
  command -v nvidia-smi >/dev/null 2>&1 || return 1

  local fmt="csv,noheader"
  [[ -n "$extra_fmt" ]] && fmt="${fmt},${extra_fmt}"

  local out=""
  out="$(nvidia-smi --query-gpu="$query" --format="$fmt" 2>/dev/null)" || return 1
  [[ -n "$out" ]] || return 1
  printf '%s\n' "$out"
}

# ------------------------------------------------------------------------------
# Shared Arch Linux Package Synchronization (Zero-Sudo Fast Path)
# ------------------------------------------------------------------------------
ensure_arch_packages() {
  local force_upgrade="$1"
  local offline="$2"
  shift 2

  local -a required_pkgs=("$@")
  (( ${#required_pkgs[@]} > 0 )) || return 0

  if (( offline == 1 && force_upgrade == 1 )); then
    llm_die "--offline and --upgrade-deps cannot be combined."
  fi

  command -v pacman >/dev/null 2>&1 || llm_die "pacman not found; this toolset targets Arch Linux."

  local -a missing_pkgs=()
  local check_out="" check_rc=0

  set +e
  check_out="$(pacman -T "${required_pkgs[@]}" 2>/dev/null)"
  check_rc=$?
  set -e

  if (( check_rc != 0 )); then
    if [[ -z "$check_out" ]]; then
      local check_err
      check_err="$(pacman -T "${required_pkgs[@]}" 2>&1 >/dev/null || true)"
      llm_die "pacman -T failed (exit ${check_rc})${check_err:+: ${check_err}}"
    fi
    mapfile -t missing_pkgs <<< "$check_out"
  fi

  if (( force_upgrade == 0 && ${#missing_pkgs[@]} == 0 )); then
    llm_log "All required Arch packages already satisfied (zero-sudo fast path)."
    return 0
  fi

  if (( offline == 1 )); then
    llm_die "--offline specified, but required Arch packages are missing: ${missing_pkgs[*]}"
  fi

  command -v sudo >/dev/null 2>&1 \
    || llm_die "sudo not found; install manually: pacman -Syu --needed ${missing_pkgs[*]:-${required_pkgs[*]}}"

  if (( force_upgrade == 1 )); then
    if (( ${#missing_pkgs[@]} > 0 )); then
      llm_log "Upgrading Arch system and installing missing packages: ${missing_pkgs[*]}"
      sudo pacman -Syu --needed --noconfirm "${missing_pkgs[@]}"
    else
      llm_log "Upgrading Arch packages via full rolling sync..."
      sudo pacman -Syu --noconfirm
    fi
  else
    llm_log "Installing missing Arch packages via full rolling sync: ${missing_pkgs[*]}"
    sudo pacman -Syu --needed --noconfirm "${missing_pkgs[@]}"
  fi
}

# ------------------------------------------------------------------------------
# Profile Discovery, Loading & Validation
# ------------------------------------------------------------------------------
list_profiles() {
  [[ -d "$LLM_PROFILES_DIR" ]] || return 0

  local had_nullglob=0
  shopt -q nullglob && had_nullglob=1
  shopt -s nullglob

  local -a names=()
  local f base
  for f in "${LLM_PROFILES_DIR}"/*.conf; do
    base="${f##*/}"
    base="${base%.conf}"
    [[ "$base" == _* ]] && continue
    names+=("$base")
  done

  (( had_nullglob == 0 )) && shopt -u nullglob

  if (( ${#names[@]} > 0 )); then
    printf '%s\n' "${names[@]}" | LC_ALL=C sort
  fi
}

reset_profile_vars() {
  PROFILE_ID=""
  PROFILE_FILE=""
  PROFILE_NAME=""
  PROFILE_ALIAS=""
  PROFILE_MODEL=""
  PROFILE_LORA=""
  PROFILE_NGL="99"
  PROFILE_OT=""
  PROFILE_CTX=""
  PROFILE_BATCH=""
  PROFILE_UBATCH=""
  PROFILE_CTK=""
  PROFILE_CTV=""
  PROFILE_FLASH_ATTN="on"
  PROFILE_LOAD_MODE="auto"
  PROFILE_NO_OP_OFFLOAD="0"
  PROFILE_DECODE_TOPOLOGY="pcore-phys"
  PROFILE_PREFILL_TOPOLOGY="all-phys"
  PROFILE_TEMP=""
  PROFILE_TOP_P=""
  PROFILE_COMMON_ARGS=()
  PROFILE_SERVER_ARGS=()
  PROFILE_CHAT_ARGS=()
  PROFILE_HOST="127.0.0.1"
  PROFILE_PORT="8080"
  # shellcheck disable=SC2034
  PROFILE_OPENCODE_ENABLED="1"
  # shellcheck disable=SC2034
  PROFILE_OPENCODE_PROVIDER=""
  # shellcheck disable=SC2034
  PROFILE_OPENCODE_PROVIDER_NAME=""
  # shellcheck disable=SC2034
  PROFILE_OPENCODE_MAX_OUTPUT="8192"
}

load_profile() {
  local name="$1"
  [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] \
    || llm_die "Invalid profile name '${name}' (allowed: letters, digits, '_', '-')."

  local path="${LLM_PROFILES_DIR}/${name}.conf"
  [[ -r "$path" ]] || llm_die "Profile '${name}' not found at: ${path}"

  reset_profile_vars
  # shellcheck disable=SC1090
  source "$path"

  # shellcheck disable=SC2034
  PROFILE_ID="$name"
  # shellcheck disable=SC2034
  PROFILE_FILE="$path"
  PROFILE_NAME="${PROFILE_NAME:-$name}"
  PROFILE_ALIAS="${PROFILE_ALIAS:-$name}"

  # Global runtime overrides (take precedence over profile defaults)
  [[ -n "${LLM_MODEL+x}" ]] && PROFILE_MODEL="$LLM_MODEL"
  [[ -n "${LLM_LORA+x}" ]] && PROFILE_LORA="$LLM_LORA"
  [[ -n "${LLM_NGL+x}" ]] && PROFILE_NGL="$LLM_NGL"
  [[ -n "${LLM_OT+x}" ]] && PROFILE_OT="$LLM_OT"
  [[ -n "${LLM_CTX+x}" ]] && PROFILE_CTX="$LLM_CTX"
  [[ -n "${LLM_BATCH+x}" ]] && PROFILE_BATCH="$LLM_BATCH"
  [[ -n "${LLM_UBATCH+x}" ]] && PROFILE_UBATCH="$LLM_UBATCH"
  [[ -n "${LLM_CTK+x}" ]] && PROFILE_CTK="$LLM_CTK"
  [[ -n "${LLM_CTV+x}" ]] && PROFILE_CTV="$LLM_CTV"
  [[ -n "${LLM_FLASH_ATTN+x}" ]] && PROFILE_FLASH_ATTN="$LLM_FLASH_ATTN"
  [[ -n "${LLM_LOAD_MODE+x}" ]] && PROFILE_LOAD_MODE="$LLM_LOAD_MODE"
  [[ -n "${LLM_NO_OP_OFFLOAD+x}" ]] && PROFILE_NO_OP_OFFLOAD="$LLM_NO_OP_OFFLOAD"
  [[ -n "${LLM_DECODE_TOPOLOGY+x}" ]] && PROFILE_DECODE_TOPOLOGY="$LLM_DECODE_TOPOLOGY"
  [[ -n "${LLM_PREFILL_TOPOLOGY+x}" ]] && PROFILE_PREFILL_TOPOLOGY="$LLM_PREFILL_TOPOLOGY"
  [[ -n "${LLM_TEMP+x}" ]] && PROFILE_TEMP="$LLM_TEMP"
  [[ -n "${LLM_TOP_P+x}" ]] && PROFILE_TOP_P="$LLM_TOP_P"
  [[ -n "${LLM_HOST+x}" ]] && PROFILE_HOST="$LLM_HOST"
  [[ -n "${LLM_PORT+x}" ]] && PROFILE_PORT="$LLM_PORT"
  [[ -n "${LLM_ALIAS+x}" ]] && PROFILE_ALIAS="$LLM_ALIAS"

  [[ -n "$PROFILE_MODEL" ]] || llm_die "Profile '${name}' does not define PROFILE_MODEL."

  if [[ -n "$PROFILE_NGL" && ! "$PROFILE_NGL" =~ ^([0-9]+|all)$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_NGL='${PROFILE_NGL}' (expected non-negative integer or 'all')."
  fi

  if [[ -n "$PROFILE_CTX" && ! "$PROFILE_CTX" =~ ^[0-9]+$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_CTX='${PROFILE_CTX}' (expected non-negative integer; 0 = training ctx)."
  fi

  if [[ -n "$PROFILE_BATCH" && ! "$PROFILE_BATCH" =~ ^[1-9][0-9]*$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_BATCH='${PROFILE_BATCH}' (expected positive integer)."
  fi

  if [[ -n "$PROFILE_UBATCH" && ! "$PROFILE_UBATCH" =~ ^[1-9][0-9]*$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_UBATCH='${PROFILE_UBATCH}' (expected positive integer)."
  fi

  if [[ -n "$PROFILE_BATCH" && -n "$PROFILE_UBATCH" ]] && (( PROFILE_UBATCH > PROFILE_BATCH )); then
    llm_die "Profile '${name}': PROFILE_UBATCH (${PROFILE_UBATCH}) cannot exceed PROFILE_BATCH (${PROFILE_BATCH})."
  fi

  case "$PROFILE_FLASH_ATTN" in
    on|off|auto|"") ;;
    *) llm_die "Profile '${name}': invalid PROFILE_FLASH_ATTN='${PROFILE_FLASH_ATTN}' (expected on|off|auto)." ;;
  esac

  case "$PROFILE_LOAD_MODE" in
    auto|none|mmap|mlock|mmap+mlock|dio|"") ;;
    *) llm_die "Profile '${name}': invalid PROFILE_LOAD_MODE='${PROFILE_LOAD_MODE}' (expected auto|none|mmap|mlock|mmap+mlock|dio)." ;;
  esac

  case "$PROFILE_NO_OP_OFFLOAD" in
    0|1) ;;
    *) llm_die "Profile '${name}': invalid PROFILE_NO_OP_OFFLOAD='${PROFILE_NO_OP_OFFLOAD}' (expected 0|1)." ;;
  esac

  local topo_mode
  for topo_mode in "$PROFILE_DECODE_TOPOLOGY" "$PROFILE_PREFILL_TOPOLOGY"; do
    case "$topo_mode" in
      pcore-phys|pcore-smt|all-phys|all-logical) ;;
      *) llm_die "Profile '${name}': invalid CPU topology '${topo_mode}' (expected pcore-phys|pcore-smt|all-phys|all-logical)." ;;
    esac
  done

  if [[ -n "$PROFILE_TEMP" && ! "$PROFILE_TEMP" =~ ^([0-9]+(\.[0-9]+)?|\.[0-9]+)$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_TEMP='${PROFILE_TEMP}' (expected non-negative number)."
  fi

  if [[ -n "$PROFILE_TOP_P" && ! "$PROFILE_TOP_P" =~ ^(0+(\.[0-9]+)?|1(\.0+)?|\.[0-9]+)$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_TOP_P='${PROFILE_TOP_P}' (expected number in 0..1)."
  fi

  if [[ ! "$PROFILE_PORT" =~ ^[1-9][0-9]*$ ]] || (( PROFILE_PORT < 1 || PROFILE_PORT > 65535 )); then
    llm_die "Profile '${name}': invalid PROFILE_PORT='${PROFILE_PORT}' (expected 1..65535)."
  fi

  case "$PROFILE_OPENCODE_ENABLED" in
    0|1) ;;
    *) llm_die "Profile '${name}': invalid PROFILE_OPENCODE_ENABLED='${PROFILE_OPENCODE_ENABLED}' (expected 0|1)." ;;
  esac

  if [[ -n "$PROFILE_OPENCODE_MAX_OUTPUT" && ! "$PROFILE_OPENCODE_MAX_OUTPUT" =~ ^[1-9][0-9]*$ ]]; then
    llm_die "Profile '${name}': invalid PROFILE_OPENCODE_MAX_OUTPUT='${PROFILE_OPENCODE_MAX_OUTPUT}' (expected positive integer)."
  fi
}

# ------------------------------------------------------------------------------
# Multi-Shard GGUF & Dynamic Mountpoint Verification
# ------------------------------------------------------------------------------
_diagnose_unreadable_path() {
  local path="$1"
  local label="$2"
  local canonical_path
  canonical_path="$(readlink -m -- "$path" 2>/dev/null || printf '%s' "$path")"

  if command -v findmnt >/dev/null 2>&1; then
    local best_target="" target
    while IFS= read -r target; do
      [[ -n "$target" && "$target" != "/" ]] || continue
      if [[ "$canonical_path" == "$target" || "$canonical_path" == "${target%/}/"* ]]; then
        if (( ${#target} > ${#best_target} )); then
          best_target="$target"
        fi
      fi
    done < <(findmnt -rno TARGET --fstab 2>/dev/null || true)

    if [[ -n "$best_target" ]]; then
      local has_real_mount=0 fstype
      while IFS= read -r fstype; do
        if [[ -n "$fstype" && "$fstype" != "autofs" ]]; then
          has_real_mount=1
          break
        fi
      done < <(findmnt -rno FSTYPE --mountpoint "$best_target" 2>/dev/null || true)

      if (( has_real_mount == 0 )); then
        printf '[llm] ERROR: %s not accessible because %s is not mounted. Unlock/mount %s first.\n' \
          "$label" "$best_target" "$best_target" >&2
        return 1
      fi
    fi
  fi

  if [[ -L "$path" && ! -e "$path" ]]; then
    printf '[llm] ERROR: %s is a broken symlink: %s -> %s\n' "$label" "$path" "$canonical_path" >&2
    return 1
  fi

  printf '[llm] ERROR: %s not found or not readable: %s\n' "$label" "$path" >&2
  return 1
}

_verify_single_gguf() {
  local path="$1"
  local label="$2"

  if [[ ! -r "$path" ]]; then
    _diagnose_unreadable_path "$path" "$label"
    return 1
  fi

  if [[ ! -f "$path" ]]; then
    printf '[llm] ERROR: %s is not a regular file: %s\n' "$label" "$path" >&2
    return 1
  fi

  if [[ ! -s "$path" ]]; then
    printf '[llm] ERROR: %s is empty (0 bytes): %s\n' "$label" "$path" >&2
    return 1
  fi

  local magic
  magic="$(LC_ALL=C od -An -tx1 -N4 -- "$path" 2>/dev/null || true)"
  magic="${magic//[[:space:]]/}"
  if [[ "$magic" != "47475546" ]]; then
    printf '[llm] ERROR: %s does not have a valid GGUF header (got 0x%s): %s\n' \
      "$label" "${magic:-empty}" "$path" >&2
    return 1
  fi
}

check_gguf_paths_present() {
  local _cg_path="$1"
  local -n _cg_out="$2"

  if [[ ! -r "$_cg_path" ]]; then
    _cg_out="missing"
    return 1
  elif [[ ! -f "$_cg_path" ]]; then
    _cg_out="not-file"
    return 1
  elif [[ ! -s "$_cg_path" ]]; then
    _cg_out="empty"
    return 1
  fi

  local _cg_resolved="$_cg_path"
  if [[ -L "$_cg_path" ]]; then
    _cg_resolved="$(readlink -f -- "$_cg_path" 2>/dev/null || printf '%s' "$_cg_path")"
  fi

  if [[ "$_cg_resolved" =~ ^(.+)-([0-9]+)-of-([0-9]+)\.gguf$ ]]; then
    local _cg_prefix="${BASH_REMATCH[1]}"
    local _cg_cur_str="${BASH_REMATCH[2]}"
    local _cg_tot_str="${BASH_REMATCH[3]}"
    local _cg_cur_num=$((10#$_cg_cur_str))
    local _cg_tot_num=$((10#$_cg_tot_str))
    local _cg_width="${#_cg_cur_str}"

    if (( _cg_tot_num > 1 )); then
      local _cg_i _cg_shard
      for ((_cg_i = 1; _cg_i <= _cg_tot_num; _cg_i++)); do
        (( _cg_i == _cg_cur_num )) && continue
        printf -v _cg_shard '%s-%0*d-of-%s.gguf' "$_cg_prefix" "$_cg_width" "$_cg_i" "$_cg_tot_str"
        if [[ ! -r "$_cg_shard" || ! -f "$_cg_shard" || ! -s "$_cg_shard" ]]; then
          _cg_out="missing-shard"
          return 1
        fi
      done
    fi
  fi

  _cg_out="ok"
  return 0
}

verify_gguf_file() {
  local path="$1"
  local label="${2:-Model}"

  _verify_single_gguf "$path" "$label" || return 1

  local resolved="$path"
  if [[ -L "$path" ]]; then
    resolved="$(readlink -f -- "$path" 2>/dev/null || printf '%s' "$path")"
  fi

  # If this is a sharded GGUF (*-NNNNN-of-MMMMM.gguf), validate every companion shard.
  if [[ "$resolved" =~ ^(.+)-([0-9]+)-of-([0-9]+)\.gguf$ ]]; then
    local prefix="${BASH_REMATCH[1]}"
    local cur_str="${BASH_REMATCH[2]}"
    local tot_str="${BASH_REMATCH[3]}"
    local cur_num=$((10#$cur_str))
    local tot_num=$((10#$tot_str))
    local width="${#cur_str}"

    if (( tot_num > 1 )); then
      local i shard_path
      for ((i = 1; i <= tot_num; i++)); do
        (( i == cur_num )) && continue
        printf -v shard_path '%s-%0*d-of-%s.gguf' "$prefix" "$width" "$i" "$tot_str"
        _verify_single_gguf "$shard_path" "${label} (shard ${i}/${tot_num})" || return 1
      done
    fi
  fi
}

# ------------------------------------------------------------------------------
# GPU, Vulkan, OpenMP & Ambient LLAMA_ARG_* Isolation
# ------------------------------------------------------------------------------
init_runtime_env() {
  # Prevent ambient LLAMA_ARG_* and OpenMP thread/pinning variables from mutating profile launches.
  local var
  for var in "${!LLAMA_ARG_@}"; do
    unset "$var"
  done
  unset OMP_NUM_THREADS OMP_PROC_BIND OMP_PLACES

  # Isolate CUDA from Vulkan ICD probing and prevent silent PCIe unified-memory spills.
  export GGML_VK_VISIBLE_DEVICES=""
  export VK_LOADER_DRIVERS_DISABLE="*"
  unset VK_DRIVER_FILES VK_ICD_FILENAMES
  export CUDA_DEVICE_ORDER="PCI_BUS_ID"
  export GGML_CUDA_ENABLE_UNIFIED_MEMORY=0
}

# ------------------------------------------------------------------------------
# Zero-Fork Cgroup-Aware 4-Mode Hybrid CPU Topology Discovery & Hex Bitmask Builder
# ------------------------------------------------------------------------------
expand_cpu_list() {
  local _ec_spec="${1//[[:space:]]/}"
  local -n _ec_out="$2"
  _ec_out=()
  [[ -n "$_ec_spec" ]] || return 0

  local -a _ec_parts=()
  IFS=',' read -ra _ec_parts <<< "$_ec_spec"

  local _ec_part _ec_start _ec_end _ec_i
  for _ec_part in "${_ec_parts[@]}"; do
    if [[ "$_ec_part" == *-* ]]; then
      _ec_start="${_ec_part%-*}"
      _ec_end="${_ec_part#*-}"
      for ((_ec_i = _ec_start; _ec_i <= _ec_end; _ec_i++)); do
        _ec_out+=("$_ec_i")
      done
    elif [[ -n "$_ec_part" ]]; then
      _ec_out+=("$_ec_part")
    fi
  done
}

build_hex_mask() {
  local -n _bm_out="$1"
  shift

  local -A _bm_present=()
  local _bm_cpu _bm_max_cpu=-1
  for _bm_cpu in "$@"; do
    _bm_present["$_bm_cpu"]=1
    if (( _bm_cpu > _bm_max_cpu )); then
      _bm_max_cpu="$_bm_cpu"
    fi
  done

  if (( _bm_max_cpu < 0 )); then
    _bm_out=""
    return 1
  fi

  local _bm_top_nibble=$(( _bm_max_cpu / 4 ))
  local _bm_hex="" _bm_n _bm_base _bm_val _bm_bit
  local -r _bm_digits="0123456789ABCDEF"

  for ((_bm_n = _bm_top_nibble; _bm_n >= 0; _bm_n--)); do
    _bm_base=$(( _bm_n * 4 ))
    _bm_val=0
    for ((_bm_bit = 0; _bm_bit < 4; _bm_bit++)); do
      if [[ -n "${_bm_present[$((_bm_base + _bm_bit))]+x}" ]]; then
        _bm_val=$(( _bm_val | (1 << _bm_bit) ))
      fi
    done
    _bm_hex+="${_bm_digits:_bm_val:1}"
  done

  _bm_out="0x${_bm_hex}"
}

TOPO_DISCOVERED=0
TOPO_AVAILABLE=0
TOPO_ONLINE_CPUS=()
TOPO_ALL_PHYS_CPUS=()
TOPO_PCORE_SMT_CPUS=()
TOPO_PCORE_PHYS_CPUS=()

discover_cpu_topology() {
  (( TOPO_DISCOVERED == 1 )) && return 0
  TOPO_DISCOVERED=1
  TOPO_AVAILABLE=0
  TOPO_ONLINE_CPUS=()
  TOPO_ALL_PHYS_CPUS=()
  TOPO_PCORE_SMT_CPUS=()
  TOPO_PCORE_PHYS_CPUS=()

  [[ -r /sys/devices/system/cpu/online ]] || return 0

  local online_spec=""
  local -a sys_online_cpus=()
  read -r online_spec 2>/dev/null < /sys/devices/system/cpu/online || return 0
  expand_cpu_list "$online_spec" sys_online_cpus
  (( ${#sys_online_cpus[@]} > 0 )) || return 0

  # Intersect online CPUs with current cgroup / taskset affinity (Cpus_allowed_list).
  local allowed_spec="" status_line=""
  if [[ -r /proc/self/status ]]; then
    while IFS= read -r status_line; do
      if [[ "$status_line" == Cpus_allowed_list:* ]]; then
        allowed_spec="${status_line#Cpus_allowed_list:}"
        break
      fi
    done < /proc/self/status
  fi

  local cpu
  if [[ -n "$allowed_spec" ]]; then
    local -a allowed_cpus=()
    local -A allowed_set=()
    expand_cpu_list "$allowed_spec" allowed_cpus
    for cpu in "${allowed_cpus[@]}"; do
      allowed_set["$cpu"]=1
    done
    for cpu in "${sys_online_cpus[@]}"; do
      if [[ -n "${allowed_set[$cpu]+x}" ]]; then
        TOPO_ONLINE_CPUS+=("$cpu")
      fi
    done
  fi

  if (( ${#TOPO_ONLINE_CPUS[@]} == 0 )); then
    TOPO_ONLINE_CPUS=("${sys_online_cpus[@]}")
  fi

  local -A online_set=()
  for cpu in "${TOPO_ONLINE_CPUS[@]}"; do
    online_set["$cpu"]=1
  done

  # Physical cores: select the lowest allowed online sibling ID per physical core.
  local -A phys_set=()
  local -a sibs=()
  local topo_file sib_spec min_sib sib
  for cpu in "${TOPO_ONLINE_CPUS[@]}"; do
    topo_file="/sys/devices/system/cpu/cpu${cpu}/topology/core_cpus_list"
    if [[ ! -r "$topo_file" ]]; then
      topo_file="/sys/devices/system/cpu/cpu${cpu}/topology/thread_siblings_list"
    fi

    if [[ -r "$topo_file" ]]; then
      read -r sib_spec 2>/dev/null < "$topo_file" || sib_spec="$cpu"
      expand_cpu_list "$sib_spec" sibs
      min_sib="$cpu"
      for sib in "${sibs[@]}"; do
        if [[ -n "${online_set[$sib]+x}" ]] && (( sib < min_sib )); then
          min_sib="$sib"
        fi
      done
      if (( cpu == min_sib )); then
        TOPO_ALL_PHYS_CPUS+=("$cpu")
        phys_set["$cpu"]=1
      fi
    else
      TOPO_ALL_PHYS_CPUS+=("$cpu")
      phys_set["$cpu"]=1
    fi
  done

  # Intel hybrid P-cores via PMU sysfs.
  # On homogeneous CPUs or E-core-only cgroup masks, fall back to allowed online/physical CPUs.
  if [[ -r /sys/devices/cpu_core/cpus ]]; then
    local pcore_spec=""
    local -a pcore_cpus=()
    read -r pcore_spec 2>/dev/null < /sys/devices/cpu_core/cpus || true
    expand_cpu_list "$pcore_spec" pcore_cpus
    for cpu in "${pcore_cpus[@]}"; do
      if [[ -n "${online_set[$cpu]+x}" ]]; then
        TOPO_PCORE_SMT_CPUS+=("$cpu")
        if [[ -n "${phys_set[$cpu]+x}" ]]; then
          TOPO_PCORE_PHYS_CPUS+=("$cpu")
        fi
      fi
    done
  fi

  if (( ${#TOPO_PCORE_SMT_CPUS[@]} == 0 )); then
    TOPO_PCORE_SMT_CPUS=("${TOPO_ONLINE_CPUS[@]}")
  fi
  if (( ${#TOPO_PCORE_PHYS_CPUS[@]} == 0 )); then
    TOPO_PCORE_PHYS_CPUS=("${TOPO_ALL_PHYS_CPUS[@]}")
  fi

  TOPO_AVAILABLE=1
}

resolve_topology_spec() {
  local _rt_mode="$1"
  local -n _rt_out_threads="$2"
  local -n _rt_out_mask="$3"

  discover_cpu_topology

  if (( TOPO_AVAILABLE == 0 )); then
    _rt_out_threads="$(nproc)"
    _rt_out_mask=""
    return 0
  fi

  local -a _rt_cpus=()
  case "$_rt_mode" in
    pcore-phys)  _rt_cpus=("${TOPO_PCORE_PHYS_CPUS[@]}") ;;
    pcore-smt)   _rt_cpus=("${TOPO_PCORE_SMT_CPUS[@]}") ;;
    all-phys)    _rt_cpus=("${TOPO_ALL_PHYS_CPUS[@]}") ;;
    all-logical) _rt_cpus=("${TOPO_ONLINE_CPUS[@]}") ;;
    *) llm_die "Unknown CPU topology mode: ${_rt_mode}" ;;
  esac

  _rt_out_threads="${#_rt_cpus[@]}"
  build_hex_mask _rt_out_mask "${_rt_cpus[@]}"
}

# ------------------------------------------------------------------------------
# Minimal Override-Aware llama.cpp Argument Composer
# Scalar options follow llama.cpp's native last-flag-wins semantics.
# Only accumulative/coupled flags (-ot, --lora/--no-lora, thread/mask pairs) are guarded.
# ------------------------------------------------------------------------------
LLM_ARGS=()
LLM_PASS_ARGS=()

build_llama_args() {
  local mode="$1"
  shift

  LLM_ARGS=()
  LLM_PASS_ARGS=()

  local has_ot=0
  local has_lora=0
  local has_decode_cpu=0
  local has_prefill_cpu=0
  local after_dd=0

  local arg
  for arg in "$@"; do
    if (( after_dd == 1 )); then
      LLM_PASS_ARGS+=("$arg")
      continue
    fi
    if [[ "$arg" == "--" ]]; then
      after_dd=1
      LLM_PASS_ARGS+=("$arg")
      continue
    fi

    case "$arg" in
      -ot|--override-tensor|-ot=*|--override-tensor=*)
        has_ot=1
        LLM_PASS_ARGS+=("$arg")
        ;;
      --no-lora)
        has_lora=1
        ;;
      --lora|--lora=*|--lora-scaled|--lora-scaled=*)
        has_lora=1
        LLM_PASS_ARGS+=("$arg")
        ;;
      -t|--threads|-t=*|--threads=*|-C|--cpu-mask|-C=*|--cpu-mask=*|--cpu-range|--cpu-range=*)
        has_decode_cpu=1
        LLM_PASS_ARGS+=("$arg")
        ;;
      -tb|--threads-batch|-tb=*|--threads-batch=*|-Cb|--cpu-mask-batch|-Cb=*|--cpu-mask-batch=*|--cpu-range-batch|--cpu-range-batch=*)
        has_prefill_cpu=1
        LLM_PASS_ARGS+=("$arg")
        ;;
      *)
        LLM_PASS_ARGS+=("$arg")
        ;;
    esac
  done

  LLM_ARGS+=(-m "$PROFILE_MODEL")

  if (( has_lora == 0 )) && [[ -n "$PROFILE_LORA" ]]; then
    if [[ -e "$PROFILE_LORA" || -L "$PROFILE_LORA" ]]; then
      verify_gguf_file "$PROFILE_LORA" "LoRA adapter" || return 1
      LLM_ARGS+=(--lora "$PROFILE_LORA")
    else
      llm_warn "Optional LoRA not found at ${PROFILE_LORA}; launching base model without --lora."
    fi
  fi

  if has_active_nvidia_gpu; then
    [[ -n "$PROFILE_NGL" ]] && LLM_ARGS+=(-ngl "$PROFILE_NGL")
    if (( has_ot == 0 )) && [[ -n "$PROFILE_OT" ]]; then
      LLM_ARGS+=(-ot "$PROFILE_OT")
    fi
  else
    if [[ -n "$PROFILE_NGL" && "$PROFILE_NGL" != "0" ]]; then
      llm_warn "No active NVIDIA GPU detected (dGPU disabled or CPU-only host); forcing -ngl 0 and omitting profile -ot."
    fi
    LLM_ARGS+=(-ngl 0)
  fi

  if [[ "$PROFILE_NO_OP_OFFLOAD" == "1" ]]; then
    LLM_ARGS+=(--no-op-offload)
  fi

  if [[ -n "$PROFILE_LOAD_MODE" && "$PROFILE_LOAD_MODE" != "auto" ]]; then
    LLM_ARGS+=(--load-mode "$PROFILE_LOAD_MODE")
  fi

  [[ -n "$PROFILE_FLASH_ATTN" ]] && LLM_ARGS+=(-fa "$PROFILE_FLASH_ATTN")
  [[ -n "$PROFILE_CTK" ]] && LLM_ARGS+=(-ctk "$PROFILE_CTK")
  [[ -n "$PROFILE_CTV" ]] && LLM_ARGS+=(-ctv "$PROFILE_CTV")
  [[ -n "$PROFILE_CTX" ]] && LLM_ARGS+=(-c "$PROFILE_CTX")
  [[ -n "$PROFILE_BATCH" ]] && LLM_ARGS+=(-b "$PROFILE_BATCH")
  [[ -n "$PROFILE_UBATCH" ]] && LLM_ARGS+=(-ub "$PROFILE_UBATCH")

  local dec_threads="" dec_mask="" pre_threads="" pre_mask=""
  if (( has_decode_cpu == 0 )); then
    resolve_topology_spec "$PROFILE_DECODE_TOPOLOGY" dec_threads dec_mask
    if [[ -n "$dec_mask" ]]; then
      LLM_ARGS+=(-t "$dec_threads" -C "$dec_mask" --cpu-strict 1)
    else
      LLM_ARGS+=(-t "$dec_threads")
    fi
  fi

  if (( has_prefill_cpu == 0 )); then
    resolve_topology_spec "$PROFILE_PREFILL_TOPOLOGY" pre_threads pre_mask
    if [[ -n "$pre_mask" ]]; then
      LLM_ARGS+=(-tb "$pre_threads" -Cb "$pre_mask" --cpu-strict-batch 1)
    else
      LLM_ARGS+=(-tb "$pre_threads")
    fi
  fi

  [[ -n "$PROFILE_TEMP" ]] && LLM_ARGS+=(--temp "$PROFILE_TEMP")
  [[ -n "$PROFILE_TOP_P" ]] && LLM_ARGS+=(--top-p "$PROFILE_TOP_P")

  if (( ${#PROFILE_COMMON_ARGS[@]} > 0 )); then
    LLM_ARGS+=("${PROFILE_COMMON_ARGS[@]}")
  fi

  case "$mode" in
    server)
      if (( ${#PROFILE_SERVER_ARGS[@]} > 0 )); then
        LLM_ARGS+=("${PROFILE_SERVER_ARGS[@]}")
      fi
      [[ -n "$PROFILE_ALIAS" ]] && LLM_ARGS+=(--alias "$PROFILE_ALIAS")
      LLM_ARGS+=(--host "$PROFILE_HOST" --port "$PROFILE_PORT")
      ;;
    chat)
      if (( ${#PROFILE_CHAT_ARGS[@]} > 0 )); then
        LLM_ARGS+=("${PROFILE_CHAT_ARGS[@]}")
      fi
      ;;
    *)
      llm_die "build_llama_args: unknown mode '${mode}'"
      ;;
  esac
}

# ------------------------------------------------------------------------------
# Fast /proc/<pid>/comm + (deleted)-Aware /proc/<pid>/exe VRAM Instance Lifecycle
# ------------------------------------------------------------------------------
_pid_is_alive_non_zombie() {
  local pid="$1"
  local stat_line=""
  read -r stat_line 2>/dev/null < "/proc/${pid}/stat" || return 1
  local after_comm="${stat_line##*) }"
  local state="${after_comm%% *}"
  [[ -n "$state" && "$state" != "Z" && "$state" != "X" && "$state" != "x" ]]
}

find_running_llama_pids() {
  local -n _fp_out="$1"
  _fp_out=()

  local -A _fp_allowed_comm=(
    ["llama-server"]=1
    ["llama-cli"]=1
    ["llama-bench"]=1
  )
  local _fp_bin_path _fp_bin_base
  for _fp_bin_path in "$LLM_SERVER_BIN" "$LLM_CLI_BIN" "$LLM_BENCH_BIN"; do
    _fp_bin_base="${_fp_bin_path##*/}"
    [[ -n "$_fp_bin_base" ]] && _fp_allowed_comm["${_fp_bin_base:0:15}"]=1
  done

  local _fp_had_nullglob=0
  shopt -q nullglob && _fp_had_nullglob=1
  shopt -s nullglob

  local _fp_proc_dir _fp_pid _fp_comm _fp_exe _fp_base
  for _fp_proc_dir in /proc/[0-9]*; do
    _fp_pid="${_fp_proc_dir#/proc/}"
    (( _fp_pid == $$ || _fp_pid == BASHPID )) && continue
    [[ -O "$_fp_proc_dir" ]] || continue

    read -r _fp_comm 2>/dev/null < "${_fp_proc_dir}/comm" || continue
    [[ -n "${_fp_allowed_comm[$_fp_comm]+x}" ]] || continue

    _fp_exe="$(readlink -- "${_fp_proc_dir}/exe" 2>/dev/null || true)"
    [[ -n "$_fp_exe" ]] || continue
    _fp_exe="${_fp_exe% (deleted)}"
    _fp_base="${_fp_exe##*/}"

    if [[ "$_fp_exe" == "$LLM_SERVER_BIN" || "$_fp_exe" == "$LLM_CLI_BIN" || "$_fp_exe" == "$LLM_BENCH_BIN" \
       || "$_fp_base" == "llama-server" || "$_fp_base" == "llama-cli" || "$_fp_base" == "llama-bench" ]]; then
      _fp_out+=("$_fp_pid")
    fi
  done

  (( _fp_had_nullglob == 0 )) && shopt -u nullglob
}

stop_existing_instances() {
  if [[ "${LLM_KEEP_EXISTING:-0}" == "1" ]]; then
    return 0
  fi

  local -a pids=()
  if (( $# > 0 )); then
    pids=("$@")
  else
    find_running_llama_pids pids
  fi
  (( ${#pids[@]} > 0 )) || return 0

  kill -TERM "${pids[@]}" 2>/dev/null || true

  local i pid
  local -a alive=()
  for ((i = 0; i < 30; i++)); do
    alive=()
    for pid in "${pids[@]}"; do
      if _pid_is_alive_non_zombie "$pid"; then
        alive+=("$pid")
      fi
    done
    if (( ${#alive[@]} == 0 )); then
      has_active_nvidia_gpu && sleep 0.15
      return 0
    fi
    sleep 0.1
  done

  kill -KILL "${alive[@]}" 2>/dev/null || true
  local -a still_alive=()
  for ((i = 0; i < 10; i++)); do
    still_alive=()
    for pid in "${alive[@]}"; do
      if _pid_is_alive_non_zombie "$pid"; then
        still_alive+=("$pid")
      fi
    done
    (( ${#still_alive[@]} == 0 )) && break
    sleep 0.1
  done

  if (( ${#still_alive[@]} > 0 )); then
    llm_warn "Process(es) still alive after SIGKILL: ${still_alive[*]}"
    return 1
  fi

  # Allow NVIDIA kernel driver to finish releasing 4 GiB VRAM pages.
  has_active_nvidia_gpu && sleep 0.15
  return 0
}

# ------------------------------------------------------------------------------
# FD-Flushed `script` Terminal Chat Logger
# ------------------------------------------------------------------------------
_LLM_CHAT_FD_OPEN=0
_LLM_CHAT_SED_PID=""
_LLM_CHAT_LOG_FILE=""

_finish_chat_log() {
  if (( _LLM_CHAT_FD_OPEN == 1 )); then
    exec 3>&-
    _LLM_CHAT_FD_OPEN=0
  fi
  if [[ -n "$_LLM_CHAT_SED_PID" ]]; then
    wait "$_LLM_CHAT_SED_PID" 2>/dev/null || true
    _LLM_CHAT_SED_PID=""
  fi
  if [[ -n "$_LLM_CHAT_LOG_FILE" && -f "$_LLM_CHAT_LOG_FILE" ]]; then
    if [[ -s "$_LLM_CHAT_LOG_FILE" ]]; then
      printf '\nSaved chat to: %s\n' "$_LLM_CHAT_LOG_FILE" >&2
    else
      rm -f -- "$_LLM_CHAT_LOG_FILE"
    fi
    _LLM_CHAT_LOG_FILE=""
  fi
}

run_chat_with_logging() {
  local profile_id="$1"
  local save_mode="$2"
  local bin="$3"
  shift 3

  case "$save_mode" in
    0|1|auto) ;;
    *) llm_die "Invalid chat save mode '${save_mode}' (expected 0, 1, or auto)." ;;
  esac

  local requested_save="$save_mode"
  if [[ "$save_mode" == "auto" ]]; then
    if [[ -t 0 && -t 1 ]]; then
      save_mode="1"
    else
      save_mode="0"
    fi
  fi

  if [[ "$save_mode" == "1" && -z "${LLM_IN_SCRIPT:-}" ]]; then
    if ! command -v script >/dev/null 2>&1; then
      if [[ "$requested_save" == "1" ]]; then
        llm_warn "--save requested, but 'script' (util-linux) is not installed; running without chat logging."
      fi
      exec "$bin" "$@"
    fi

    local parent_comm="" parent_stat="" grandparent_ppid="" grandparent_comm=""
    read -r parent_comm 2>/dev/null < "/proc/${PPID}/comm" || true
    if read -r parent_stat 2>/dev/null < "/proc/${PPID}/stat"; then
      local after_comm="${parent_stat##*) }"
      read -r _ grandparent_ppid _ <<< "$after_comm"
      if [[ "$grandparent_ppid" =~ ^[0-9]+$ ]]; then
        read -r grandparent_comm 2>/dev/null < "/proc/${grandparent_ppid}/comm" || true
      fi
    fi
    if [[ "$parent_comm" == "script" || "$grandparent_comm" == "script" ]]; then
      llm_warn "Detected outer 'script' wrapper — it creates a separate raw log. Run '${profile_id}-chat' directly."
    fi

    local chat_dir="${LLM_CHATS_DIR}/${profile_id}"
    mkdir -p -- "$chat_dir"

    local chat_base="" chat_log=""
    printf -v chat_base '%(%Y%m%d_%H%M%S)T' -1
    chat_log="${chat_dir}/${chat_base}.log"
    if [[ -e "$chat_log" ]]; then
      chat_log="${chat_dir}/${chat_base}_$$.log"
    fi

    _LLM_CHAT_LOG_FILE="$chat_log"
    exec 3> >(
      trap '' INT TERM HUP
      exec LC_ALL=C sed -u -E $'
        /^Script started on /d
        /^Script done on /d
        s/\r//g
        s/\x1b\\[[0-9:;<=>?]*[ -/]*[@-~]//g
        s/\x1b\\][^\x07\x1b]*(\x07|\x1b\\\\)//g
        :b
        s/[^\x08]\x08//g
        tb
        s/\x08//g
      ' > "$chat_log"
    )
    _LLM_CHAT_SED_PID=$!
    _LLM_CHAT_FD_OPEN=1

    trap _finish_chat_log EXIT
    trap ':' INT TERM

    local cmd_str
    printf -v cmd_str '%q ' "$bin" "$@"

    local rc=0
    set +e
    SHELL=/usr/bin/bash LLM_IN_SCRIPT=1 script -q -f /dev/fd/3 -c "exec 3>&-; exec ${cmd_str% }"
    rc=$?
    set -e

    _finish_chat_log
    trap - EXIT INT TERM
    exit "$rc"
  fi

  exec "$bin" "$@"
}
