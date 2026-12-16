#!/usr/bin/env bash
set -euo pipefail

# Refuse root execution so source, build, config, and user systemd units stay user-owned.
if [[ ${EUID} -eq 0 ]]; then
  echo "ERROR: Run setup.sh as your normal user, not as root or via sudo." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

# === XDG Runtime Discovery (Zero Hardcoded Usernames or Paths) ===
XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
XDG_STATE_HOME="${XDG_STATE_HOME:-${HOME}/.local/state}"
XDG_BIN_HOME="${XDG_BIN_HOME:-${HOME}/.local/bin}"

CONFIG_DIR="${XDG_CONFIG_HOME}/dusky_model"
CONFIG_FILE="${DUSKY_MODEL_CONFIG:-${CONFIG_DIR}/config.toml}"
DATA_DIR="${XDG_DATA_HOME}/dusky_model"
STATE_DIR="${XDG_STATE_HOME}/dusky_model"
SRC_DIR="${DUSKY_LLAMA_SRC_DIR:-${DATA_DIR}/llama.cpp}"
BIN_DIR="${DATA_DIR}/bin"
LIB_DIR="${DATA_DIR}/lib"
MODELS_DIR="${DATA_DIR}/models"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME}/systemd/user"
LAUNCHER_LINK="${XDG_BIN_HOME}/dusky_model"

# Peer terminal_llm_setup paths (read-only reuse when compatible)
TLLM_DATA_DIR="${LLM_DATA_DIR:-${XDG_DATA_HOME}/terminal_llm_setup}"
TLLM_RUNTIME_BIN_DIR="${LLM_RUNTIME_BIN_DIR:-${TLLM_DATA_DIR}/bin}"
TLLM_SERVER_BIN="${LLM_SERVER_BIN:-${TLLM_RUNTIME_BIN_DIR}/llama-server}"
TLLM_BENCH_BIN="${LLM_BENCH_BIN:-${TLLM_RUNTIME_BIN_DIR}/llama-bench}"
TLLM_BUILD_INFO_FILE="${TLLM_DATA_DIR}/build-info.env"

REPO_URL="${DUSKY_LLAMA_REPO_URL:-https://github.com/ggml-org/llama.cpp.git}"
SILERO_URL="${DUSKY_SILERO_URL:-https://raw.githubusercontent.com/snakers4/silero-vad/v6.2/src/silero_vad/data/silero_vad.onnx}"
SILERO_SHA256="${DUSKY_SILERO_SHA256:-1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3}"

# === CLI Flags ===
FORCE_REBUILD=0
OFFLINE=0
NO_SYSTEMD=0
WITH_BENCH=0
PORTABLE=0
INSTALL_DEPS=0
UNINSTALL=0
PURGE=0
NO_KEYBIND=0
BUILD_BACKEND="${DUSKY_BUILD_BACKEND:-auto}"
MODEL_ARG="${DUSKY_MODEL_PATH:-}"
PTT_KEYBIND="${DUSKY_PTT_KEYBIND:-ALT + S}"

REUSED_SHARED_LLAMA=0
RESOLVED_LLAMA_BIN="${BIN_DIR}/llama-server"
RESOLVED_LLAMA_SOURCE="local"

usage() {
  cat <<'EOF'
Usage: setup.sh [OPTIONS]

Idempotent hardware-tuned setup and updater for dusky_model (llama.cpp + Silero VAD + systemd).
Automatically reuses a compatible unified terminal_llm_setup llama-server binary when present
(avoiding duplicate llama.cpp builds) while falling back to a standalone local build otherwise.

Options:
  --force                     Force recompilation of llama.cpp and libdusky_vad.so
  --offline                   Skip network fetches (use cached llama.cpp and Silero ONNX)
  --no-systemd                Render unit files without calling systemctl --user
  --no-keybind                Skip adding the Hyprland Lua Push-to-Talk keybind
  --with-bench                Also build and install llama-bench alongside llama-server
  --portable                  Build multi-ISA/dynamic llama.cpp suitable for offline Arch ISOs
  --build-backend MODE        GPU/CPU compile target: auto | cuda | vulkan | both | cpu (default: auto)
  --model PATH                Seed config.toml with an explicit GGUF model path
  --install-deps              Install missing Arch build/runtime packages via sudo pacman -S --needed
  --uninstall                 Disable/remove systemd user units and ~/.local/bin/dusky_model symlink
  --purge                     With --uninstall, also remove data/build/state caches (keeps config.toml)
  -h, --help                  Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE_REBUILD=1; shift ;;
    --offline) OFFLINE=1; shift ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    --no-keybind) NO_KEYBIND=1; shift ;;
    --with-bench) WITH_BENCH=1; shift ;;
    --portable) PORTABLE=1; shift ;;
    --install-deps) INSTALL_DEPS=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge) PURGE=1; shift ;;
    --build-backend)
      [[ $# -ge 2 ]] || { echo "ERROR: --build-backend requires an argument." >&2; exit 2; }
      BUILD_BACKEND="$2"
      shift 2
      ;;
    --build-backend=*)
      BUILD_BACKEND="${1#*=}"
      shift
      ;;
    --model)
      [[ $# -ge 2 ]] || { echo "ERROR: --model requires a path." >&2; exit 2; }
      MODEL_ARG="$2"
      shift 2
      ;;
    --model=*)
      MODEL_ARG="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$BUILD_BACKEND" in
  auto|cuda|vulkan|both|cpu) ;;
  *)
    echo "ERROR: Invalid --build-backend '${BUILD_BACKEND}'. Use auto, cuda, vulkan, both, or cpu." >&2
    exit 2
    ;;
esac

# === Cleanup Trap ===
TMP_FILES=()
cleanup() {
  local rc=$?
  local f
  for f in "${TMP_FILES[@]}"; do
    if [[ -n "$f" && -e "$f" ]]; then
      rm -rf -- "$f" || true
    fi
  done
  return "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# === Helper Functions ===
log() {
  printf '[dusky_model setup] %s\n' "$*"
}

warn() {
  printf '[dusky_model setup] WARNING: %s\n' "$*" >&2
}

die() {
  printf '[dusky_model setup] ERROR: %s\n' "$*" >&2
  exit 1
}

verify_gguf_file() {
  local path="$1"
  local label="$2"

  if [[ ! -r "$path" ]]; then
    local mount_hint=""
    if [[ "$path" =~ ^(/mnt/[^/]+|/run/media/[^/]+/[^/]+)(/|$) ]]; then
      local candidate="${BASH_REMATCH[1]}"
      if [[ -d "$candidate" ]] && ! mountpoint -q "$candidate" 2>/dev/null; then
        mount_hint=" (${candidate} appears unmounted)"
      fi
    fi
    die "${label} not found or not readable${mount_hint}: ${path}"
  fi

  if [[ ! -s "$path" ]]; then
    die "${label} is empty (0 bytes): ${path}"
  fi

  local magic
  magic="$(LC_ALL=C od -An -tx1 -N4 -- "$path" | tr -d '[:space:]')"
  if [[ "$magic" != "47475546" ]]; then
    die "${label} does not have a valid GGUF header (got 0x${magic:-empty}): ${path}"
  fi
}

systemd_user_available() {
  command -v systemctl >/dev/null 2>&1 \
    && [[ -n "${XDG_RUNTIME_DIR:-}" && -S "${XDG_RUNTIME_DIR}/systemd/private" ]]
}

do_uninstall() {
  log "Uninstalling dusky_model systemd units and launcher..."
  if [[ $NO_SYSTEMD -eq 0 ]] && systemd_user_available; then
    systemctl --user disable --now dusky_model.socket dusky_model.service 2>/dev/null || true
    systemctl --user reset-failed dusky_model.socket dusky_model.service 2>/dev/null || true
  fi
  rm -f "${SYSTEMD_USER_DIR}/dusky_model.socket" "${SYSTEMD_USER_DIR}/dusky_model.service"
  if [[ -L "$LAUNCHER_LINK" ]]; then
    rm -f "$LAUNCHER_LINK"
  fi
  if [[ $NO_SYSTEMD -eq 0 ]] && systemd_user_available; then
    systemctl --user daemon-reload 2>/dev/null || true
  fi
  if [[ $PURGE -eq 1 ]]; then
    log "Purging build, binary, model cache, and state directories..."
    rm -rf "$DATA_DIR" "$STATE_DIR"
  fi
  log "Uninstall complete. Config preserved at ${CONFIG_FILE}."
  exit 0
}

if [[ $UNINSTALL -eq 1 ]]; then
  do_uninstall
fi

source_cuda_env() {
  if [[ -r /etc/profile.d/cuda.sh ]]; then
    set +euo pipefail
    local _defined_append_path=0
    if ! declare -F append_path >/dev/null 2>&1; then
      _defined_append_path=1
      append_path() {
        case ":$PATH:" in
          *:"$1":*) ;;
          *) PATH="${PATH:+$PATH:}$1" ;;
        esac
      }
    fi
    # shellcheck disable=SC1091
    source /etc/profile.d/cuda.sh
    if [[ $_defined_append_path -eq 1 ]]; then
      unset -f append_path
    fi
    set -euo pipefail
  fi
}

find_ort_include_dir() {
  local candidate
  for candidate in \
    /usr/include/onnxruntime \
    /usr/include/onnxruntime/core/session \
    /usr/local/include/onnxruntime \
    /usr/include; do
    if [[ -r "${candidate}/onnxruntime_c_api.h" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

find_ort_lib() {
  local ort_lib=""
  ort_lib="$(ldconfig -p 2>/dev/null | awk '/libonnxruntime\.so(\.[0-9]+)?[[:space:]]/ && !found { out = $NF; found = 1 } END { if (found) print out }')"
  if [[ -z "$ort_lib" && -r /usr/lib/libonnxruntime.so ]]; then
    ort_lib="/usr/lib/libonnxruntime.so"
  fi
  if [[ -n "$ort_lib" ]]; then
    printf '%s\n' "$ort_lib"
    return 0
  fi
  return 1
}

detect_nvidia_pci() {
  local dev vendor class
  for dev in /sys/bus/pci/devices/*; do
    [[ -r "${dev}/vendor" && -r "${dev}/class" ]] || continue
    vendor="$(< "${dev}/vendor")"
    class="$(< "${dev}/class")"
    if [[ "$vendor" == "0x10de" && "$class" == 0x03* ]]; then
      return 0
    fi
  done
  return 1
}

detect_any_gpu_pci() {
  local dev class
  for dev in /sys/bus/pci/devices/*; do
    [[ -r "${dev}/class" ]] || continue
    class="$(< "${dev}/class")"
    if [[ "$class" == 0x0300* || "$class" == 0x0302* ]]; then
      return 0
    fi
  done
  return 1
}

has_cuda_runtime_lib() {
  [[ -f /usr/lib/libcuda.so.1 || -f /usr/lib64/libcuda.so.1 ]]
}

detect_cuda_archs() {
  if [[ -n "${DUSKY_CUDA_ARCHS:-}" ]]; then
    printf '%s\n' "$DUSKY_CUDA_ARCHS"
    return 0
  fi
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    return 0
  fi
  local raw
  raw="$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null || true)"
  awk '
    {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $0)
      if ($0 ~ /^[0-9]+\.[0-9]+$/) {
        gsub(/\./, "", $0)
        if (!seen[$0]++) {
          out = (out == "" ? $0 : out ";" $0)
        }
      }
    }
    END { if (out != "") print out }
  ' <<< "$raw"
}

detect_nvcc() {
  if command -v nvcc >/dev/null 2>&1; then
    command -v nvcc
  elif [[ -x /opt/cuda/bin/nvcc ]]; then
    printf '%s\n' "/opt/cuda/bin/nvcc"
  fi
}

detect_cuda_host_cxx() {
  if [[ -n "${NVCC_CCBIN:-}" ]]; then
    if [[ "$NVCC_CCBIN" == */* ]]; then
      [[ -x "$NVCC_CCBIN" ]] && printf '%s\n' "$NVCC_CCBIN"
    else
      command -v "$NVCC_CCBIN" 2>/dev/null || true
    fi
    return 0
  fi
  # On rolling Arch Linux, /opt/cuda/bin/g++ tracks the GCC version supported by nvcc.
  if [[ -x /opt/cuda/bin/g++ ]]; then
    printf '%s\n' "/opt/cuda/bin/g++"
  elif [[ -x /usr/bin/g++ ]]; then
    printf '%s\n' "/usr/bin/g++"
  else
    command -v g++ 2>/dev/null || true
  fi
}

has_vulkan_toolchain() {
  command -v glslc >/dev/null 2>&1 \
    && [[ -r /usr/include/vulkan/vulkan.h ]] \
    && (compgen -G "/etc/vulkan/icd.d/*.json" >/dev/null 2>&1 \
        || compgen -G "/usr/share/vulkan/icd.d/*.json" >/dev/null 2>&1)
}

try_reuse_shared_terminal_llm() {
  REUSED_SHARED_LLAMA=0
  if [[ $PORTABLE -eq 1 || "$BUILD_BACKEND" == "vulkan" || "$BUILD_BACKEND" == "both" ]]; then
    return 1
  fi

  if [[ $FORCE_REBUILD -eq 1 ]]; then
    if [[ -x "$TLLM_SERVER_BIN" ]]; then
      warn "Shared terminal_llm_setup binary exists at ${TLLM_SERVER_BIN} and takes runtime precedence over a standard local build."
      warn "  To rebuild the shared binary instead, run: llm setup --force"
    fi
    return 1
  fi

  [[ -x "$TLLM_SERVER_BIN" ]] || return 1
  if [[ $WITH_BENCH -eq 1 && ! -x "$TLLM_BENCH_BIN" ]]; then
    return 1
  fi

  local shared_backend="unknown" shared_commit="unknown" shared_archs=""
  if [[ -r "$TLLM_BUILD_INFO_FILE" ]]; then
    local info_line=""
    info_line="$(
      LLM_BUILD_BACKEND="" LLM_BUILD_COMMIT="" LLM_BUILD_CUDA_ARCHS=""
      # shellcheck disable=SC1090
      source "$TLLM_BUILD_INFO_FILE"
      printf '%s|%s|%s' "$LLM_BUILD_BACKEND" "$LLM_BUILD_COMMIT" "$LLM_BUILD_CUDA_ARCHS"
    )" || true
    IFS='|' read -r shared_backend shared_commit shared_archs <<< "$info_line"
    if [[ -z "$shared_backend" && -n "$shared_archs" ]]; then
      shared_backend="cuda"
    fi
  fi

  source_cuda_env
  local desired_backend="$BUILD_BACKEND"
  if [[ "$desired_backend" == "auto" ]]; then
    if detect_nvidia_pci && ( [[ -n "$(detect_nvcc || true)" ]] || has_cuda_runtime_lib ); then
      desired_backend="cuda"
    elif has_vulkan_toolchain && detect_any_gpu_pci; then
      # terminal_llm_setup disables Vulkan; fall back to local Vulkan build on non-CUDA GPUs.
      return 1
    else
      desired_backend="cpu"
    fi
  fi

  if [[ "$shared_backend" != "$desired_backend" ]]; then
    log "Shared terminal_llm_setup binary backend (${shared_backend}) does not match desired (${desired_backend}); building locally."
    return 1
  fi

  if ! env -u LD_LIBRARY_PATH "$TLLM_SERVER_BIN" --version >/dev/null 2>&1; then
    warn "Shared terminal_llm_setup binary at ${TLLM_SERVER_BIN} failed runtime link check; building locally."
    warn "  Note: Also run 'llm setup --force' so the broken shared binary does not shadow this local build at runtime."
    return 1
  fi
  if [[ $WITH_BENCH -eq 1 ]] && ! env -u LD_LIBRARY_PATH "$TLLM_BENCH_BIN" --help >/dev/null 2>&1; then
    warn "Shared terminal_llm_setup llama-bench at ${TLLM_BENCH_BIN} failed check; building locally."
    return 1
  fi

  REUSED_SHARED_LLAMA=1
  RESOLVED_LLAMA_BIN="$TLLM_SERVER_BIN"
  RESOLVED_LLAMA_SOURCE="shared_terminal_llm_setup"
  log "Reusing unified terminal_llm_setup llama-server (${TLLM_SERVER_BIN}, backend=${shared_backend}, commit=${shared_commit:-unknown}); skipping duplicate llama.cpp build."

  if [[ -x "${BIN_DIR}/llama-server" || -d "$SRC_DIR" ]]; then
    log "Note: Preserved existing local llama.cpp artifacts under ${DATA_DIR} untouched (remove manually if you want to reclaim space)."
  fi
  return 0
}

check_dependencies() {
  source_cuda_env

  local missing_pkgs=()
  command -v pw-record >/dev/null 2>&1 || missing_pkgs+=(pipewire)
  command -v python3 >/dev/null 2>&1 || missing_pkgs+=(python)
  command -v stdbuf >/dev/null 2>&1 || missing_pkgs+=(coreutils)

  if [[ $OFFLINE -eq 0 ]]; then
    command -v curl >/dev/null 2>&1 || missing_pkgs+=(curl)
  fi

  # Offer/install onnxruntime-cpu only when no onnxruntime variant (cpu/cuda/rocm) is installed.
  local need_ort=0
  if ! find_ort_include_dir >/dev/null 2>&1 || ! find_ort_lib >/dev/null 2>&1; then
    need_ort=1
  fi

  if [[ $REUSED_SHARED_LLAMA -eq 0 ]]; then
    command -v git >/dev/null 2>&1 || missing_pkgs+=(git)
    command -v cmake >/dev/null 2>&1 || missing_pkgs+=(cmake)
    command -v ninja >/dev/null 2>&1 || missing_pkgs+=(ninja)
    command -v clang >/dev/null 2>&1 || missing_pkgs+=(clang)
    command -v clang++ >/dev/null 2>&1 || missing_pkgs+=(clang)

    # Check OpenMP runtime library for Clang (avoid grep -q SIGPIPE under pipefail).
    local ld_cache
    ld_cache="$(ldconfig -p 2>/dev/null || true)"
    if ! [[ "$ld_cache" =~ libomp\.so ]]; then
      missing_pkgs+=(openmp)
    fi

    # CUDA builds require a GCC host compiler for nvcc (Arch uses /opt/cuda/bin/g++ or /usr/bin/g++).
    local want_cuda_host=0
    if [[ "$BUILD_BACKEND" == "cuda" || "$BUILD_BACKEND" == "both" ]]; then
      [[ -n "$(detect_nvcc || true)" ]] && want_cuda_host=1
    elif [[ "$BUILD_BACKEND" == "auto" ]]; then
      if [[ -n "$(detect_nvcc || true)" ]] && detect_nvidia_pci; then
        want_cuda_host=1
      fi
    fi
    if [[ $want_cuda_host -eq 1 && -z "$(detect_cuda_host_cxx || true)" ]]; then
      missing_pkgs+=(gcc)
    fi
  elif [[ -r "${SCRIPT_DIR}/dusky_vad.c" && $need_ort -eq 0 ]]; then
    command -v clang >/dev/null 2>&1 || missing_pkgs+=(clang)
  fi

  if (( ${#missing_pkgs[@]} > 0 )) || [[ $INSTALL_DEPS -eq 1 && $need_ort -eq 1 ]]; then
    local to_install=("${missing_pkgs[@]}")
    if [[ $INSTALL_DEPS -eq 1 && $need_ort -eq 1 ]]; then
      to_install+=(onnxruntime-cpu)
    fi
    if (( ${#to_install[@]} > 0 )); then
      mapfile -t to_install < <(printf '%s\n' "${to_install[@]}" | awk '!seen[$0]++')
    fi
    if [[ $INSTALL_DEPS -eq 1 ]]; then
      log "Installing missing packages: ${to_install[*]}"
      sudo pacman -S --needed --noconfirm "${to_install[@]}"
    else
      die "Missing required tools/packages (${to_install[*]}). Install with: sudo pacman -S --needed ${to_install[*]}  (or rerun with --install-deps)"
    fi
  fi
}

sync_llama_repo() {
  mkdir -p "$(dirname "$SRC_DIR")"
  if [[ $OFFLINE -eq 1 ]]; then
    if [[ -d "${SRC_DIR}/.git" ]] || git -C "$SRC_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      log "Offline mode: using cached llama.cpp checkout at ${SRC_DIR}"
      return 0
    fi
    die "Offline mode requested, but no llama.cpp checkout exists at ${SRC_DIR}"
  fi

  if [[ -d "$SRC_DIR" ]] \
    && git -C "$SRC_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    && [[ "$(git -C "$SRC_DIR" rev-parse --show-toplevel 2>/dev/null || true)" == "$(cd "$SRC_DIR" && pwd -P)" ]]; then
    log "Checking for upstream llama.cpp updates..."
    if git -C "$SRC_DIR" remote set-url origin "$REPO_URL" 2>/dev/null \
      && git -C "$SRC_DIR" fetch --depth 1 --no-tags origin master; then
      local cur_head fetch_head
      cur_head="$(git -C "$SRC_DIR" rev-parse HEAD 2>/dev/null || true)"
      fetch_head="$(git -C "$SRC_DIR" rev-parse FETCH_HEAD)"
      if [[ "$cur_head" != "$fetch_head" ]]; then
        log "Updating llama.cpp: ${cur_head:0:9} -> ${fetch_head:0:9}"
        git -C "$SRC_DIR" checkout -B master FETCH_HEAD
        git -C "$SRC_DIR" reset --hard FETCH_HEAD
        git -C "$SRC_DIR" clean -fdx
      else
        log "llama.cpp is already up to date (${cur_head:0:9})."
      fi
      return 0
    fi
    if git -C "$SRC_DIR" rev-parse --verify HEAD >/dev/null 2>&1; then
      warn "Could not reach upstream llama.cpp; continuing with existing checkout ($(git -C "$SRC_DIR" rev-parse --short HEAD))."
      return 0
    fi
    warn "Existing checkout at ${SRC_DIR} is corrupted; re-cloning."
  fi

  rm -rf "$SRC_DIR"
  log "Cloning latest llama.cpp into ${SRC_DIR}..."
  git clone --depth 1 --single-branch --branch master --no-tags "$REPO_URL" "$SRC_DIR"
}

select_llama_build_dir() {
  local use_cuda="$1"
  local portable="$2"

  local need_kib=2097152 # 2 GiB for native CPU/Vulkan
  if [[ $use_cuda -eq 1 && $portable -eq 1 ]]; then
    need_kib=7340032 # 7 GiB for multi-arch portable CUDA
  elif [[ $use_cuda -eq 1 || $portable -eq 1 ]]; then
    need_kib=4194304 # 4 GiB for single-arch CUDA or portable CPU/Vulkan
  fi
  local min_mem_avail_kib=$(( need_kib + 4194304 ))

  local mem_avail_kib=0
  local tmp_fstype=""
  local tmp_avail_kib=0

  if [[ -r /proc/meminfo ]]; then
    mem_avail_kib="$(awk '/^MemAvailable:/ { print $2; exit }' /proc/meminfo)"
    if [[ -z "$mem_avail_kib" ]]; then
      mem_avail_kib="$(awk '/^MemTotal:/ { print $2; exit }' /proc/meminfo)"
    fi
  fi
  if [[ -d /tmp && -w /tmp ]]; then
    tmp_fstype="$(stat -f -c '%T' /tmp 2>/dev/null || true)"
    tmp_avail_kib="$(df -Pk /tmp 2>/dev/null | awk 'NR==2 { print $4 }')"
  fi

  if [[ "$tmp_fstype" == "tmpfs" ]] \
    && (( ${mem_avail_kib:-0} >= min_mem_avail_kib )) \
    && (( ${tmp_avail_kib:-0} >= need_kib )); then
    mktemp -d /tmp/dusky_model_llama_build.XXXXXX
    return 0
  fi

  printf '%s\n' "${SRC_DIR}/build"
}

build_llama_cpp() {
  source_cuda_env

  local nvcc_bin=""
  local cuda_archs=""
  local cuda_host_cxx=""
  local use_cuda=0
  local use_vulkan=0

  nvcc_bin="$(detect_nvcc || true)"

  case "$BUILD_BACKEND" in
    cuda)
      [[ -n "$nvcc_bin" ]] || die "--build-backend cuda requested, but nvcc not found."
      use_cuda=1
      ;;
    vulkan)
      has_vulkan_toolchain || die "--build-backend vulkan requested, but glslc / vulkan-headers / ICD not found."
      use_vulkan=1
      ;;
    both)
      [[ -n "$nvcc_bin" ]] && use_cuda=1
      has_vulkan_toolchain && use_vulkan=1
      (( use_cuda || use_vulkan )) || warn "--build-backend both found neither CUDA nor Vulkan toolchains; building CPU-only."
      ;;
    cpu)
      use_cuda=0
      use_vulkan=0
      ;;
    auto)
      if [[ -n "$nvcc_bin" ]] && detect_nvidia_pci; then
        use_cuda=1
      elif has_vulkan_toolchain && detect_any_gpu_pci; then
        use_vulkan=1
      fi
      ;;
  esac

  if [[ $use_cuda -eq 1 ]]; then
    cuda_host_cxx="$(detect_cuda_host_cxx || true)"
    if [[ -z "$cuda_host_cxx" || ! -x "$cuda_host_cxx" ]]; then
      die "Resolved CUDA host compiler is not executable: ${cuda_host_cxx:-empty} (install gcc or set NVCC_CCBIN)"
    fi
    if [[ $PORTABLE -eq 1 ]]; then
      # Portable builds always emit multi-arch CUDA targets rather than pinning to the build host's SM.
      cuda_archs="${DUSKY_CUDA_ARCHS:-75;80;86;89;90}"
    else
      cuda_archs="$(detect_cuda_archs || true)"
      if [[ -z "$cuda_archs" ]]; then
        warn "Unable to query CUDA compute capability via nvidia-smi (driver unloaded or dGPU unavailable); using llama.cpp native CUDA fallback."
        cuda_archs="native"
      fi
    fi
  fi

  local commit_sha clang_ver nvcc_ver stamp_file desired_stamp current_stamp
  commit_sha="$(git -C "$SRC_DIR" rev-parse HEAD)"
  clang_ver="$(clang++ --version | head -n 1)"
  nvcc_ver="none"
  if [[ $use_cuda -eq 1 ]]; then
    nvcc_ver="$("$nvcc_bin" --version | tail -n 1)"
  fi

  desired_stamp="commit=${commit_sha}|cuda=${use_cuda}|archs=${cuda_archs}|vulkan=${use_vulkan}|portable=${PORTABLE}|bench=${WITH_BENCH}|clang=${clang_ver}|nvcc=${nvcc_ver}"
  stamp_file="${DATA_DIR}/.llama_build_stamp"
  current_stamp=""
  [[ -r "$stamp_file" ]] && current_stamp="$(< "$stamp_file")"

  if [[ $FORCE_REBUILD -eq 0 && "$current_stamp" == "$desired_stamp" && -x "${BIN_DIR}/llama-server" ]]; then
    if env -u LD_LIBRARY_PATH "${BIN_DIR}/llama-server" --version >/dev/null 2>&1; then
      if [[ $WITH_BENCH -eq 0 || -x "${BIN_DIR}/llama-bench" ]]; then
        log "Existing llama-server build matches host hardware and commit (${commit_sha:0:9}); skipping recompile."
        RESOLVED_LLAMA_BIN="${BIN_DIR}/llama-server"
        if [[ $use_vulkan -eq 1 || $PORTABLE -eq 1 ]]; then
          RESOLVED_LLAMA_SOURCE="local_specialized"
        else
          RESOLVED_LLAMA_SOURCE="local"
        fi
        return 0
      fi
    fi
  fi

  local build_dir using_tmpfs=0
  build_dir="$(select_llama_build_dir "$use_cuda" "$PORTABLE")"
  if [[ "$build_dir" == /tmp/* ]]; then
    using_tmpfs=1
    TMP_FILES+=("$build_dir")
    rm -rf "${SRC_DIR}/build"
    log "Building llama.cpp (${commit_sha:0:9}) in RAM tmpfs (${build_dir}) [cuda=${use_cuda} archs=${cuda_archs:-n/a} vulkan=${use_vulkan} portable=${PORTABLE}]..."
  else
    rm -rf "$build_dir"
    log "Building llama.cpp (${commit_sha:0:9}) on disk (${build_dir}) [cuda=${use_cuda} archs=${cuda_archs:-n/a} vulkan=${use_vulkan} portable=${PORTABLE}]..."
  fi

  export CCACHE_DISABLE=1

  local cmake_args=(
    -S "$SRC_DIR"
    -B "$build_dir"
    -G Ninja
    -DCMAKE_BUILD_TYPE=Release
    -DCMAKE_C_COMPILER="$(command -v clang)"
    -DCMAKE_CXX_COMPILER="$(command -v clang++)"
    -DCMAKE_C_COMPILER_LAUNCHER=""
    -DCMAKE_CXX_COMPILER_LAUNCHER=""
    -DCMAKE_CUDA_COMPILER_LAUNCHER=""
    -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON
    -DCMAKE_INSTALL_RPATH='$ORIGIN'
    -DCMAKE_INSTALL_RPATH_USE_LINK_PATH=ON
    -DGGML_OPENMP=ON
    -DLLAMA_CURL=OFF
    -DLLAMA_BUILD_TESTS=OFF
    -DLLAMA_BUILD_EXAMPLES=OFF
    -DLLAMA_BUILD_TOOLS=ON
    -DLLAMA_BUILD_SERVER=ON
  )

  if [[ $PORTABLE -eq 1 ]]; then
    cmake_args+=(
      -DGGML_NATIVE=OFF
      -DGGML_BACKEND_DL=ON
      -DGGML_CPU_ALL_VARIANTS=ON
    )
  else
    cmake_args+=(-DGGML_NATIVE=ON)
  fi

  if [[ $use_cuda -eq 1 ]]; then
    export CUDAHOSTCXX="$cuda_host_cxx"
    cmake_args+=(
      -DGGML_CUDA=ON
      -DGGML_CUDA_FA_ALL_QUANTS=ON
      -DCMAKE_CUDA_COMPILER="$nvcc_bin"
      -DCMAKE_CUDA_HOST_COMPILER="$cuda_host_cxx"
      -DCMAKE_CUDA_ARCHITECTURES="$cuda_archs"
    )
  else
    cmake_args+=(-DGGML_CUDA=OFF)
  fi

  if [[ $use_vulkan -eq 1 ]]; then
    cmake_args+=(-DGGML_VULKAN=ON)
  else
    cmake_args+=(-DGGML_VULKAN=OFF)
  fi

  local targets=(llama-server)
  [[ $WITH_BENCH -eq 1 ]] && targets+=(llama-bench)

  cmake "${cmake_args[@]}"
  cmake --build "$build_dir" -j "$(nproc)" --target "${targets[@]}"

  local build_bin="${build_dir}/bin"
  [[ -x "${build_bin}/llama-server" ]] || die "Build completed without producing ${build_bin}/llama-server"

  log "Verifying freshly compiled llama-server..."
  env -u LD_LIBRARY_PATH "${build_bin}/llama-server" --version
  local devices_out
  devices_out="$(env -u LD_LIBRARY_PATH "${build_bin}/llama-server" --list-devices 2>&1 || true)"
  printf '%s\n' "$devices_out"

  # Atomically stage binary + any shared GGML/Llama libraries into $BIN_DIR
  mkdir -p "$DATA_DIR"
  local stage_dir="${DATA_DIR}/.bin.stage.$$"
  TMP_FILES+=("$stage_dir")
  mkdir -p "$stage_dir"
  install -m 0755 "${build_bin}/llama-server" "${stage_dir}/llama-server"
  if [[ $WITH_BENCH -eq 1 && -x "${build_bin}/llama-bench" ]]; then
    install -m 0755 "${build_bin}/llama-bench" "${stage_dir}/llama-bench"
  fi
  shopt -s nullglob
  local so_file
  for so_file in "${build_bin}"/lib*.so*; do
    cp -a "$so_file" "${stage_dir}/"
  done
  shopt -u nullglob

  if [[ -d "$BIN_DIR" ]]; then
    if mv -T --exchange -- "$stage_dir" "$BIN_DIR" 2>/dev/null; then
      rm -rf -- "$stage_dir"
    else
      local old_dir="${DATA_DIR}/.bin.old.$$"
      rm -rf -- "$old_dir"
      mv -T -- "$BIN_DIR" "$old_dir"
      mv -T -- "$stage_dir" "$BIN_DIR"
      rm -rf -- "$old_dir"
    fi
  else
    mv -T -- "$stage_dir" "$BIN_DIR"
  fi

  printf '%s\n' "$desired_stamp" > "$stamp_file"
  if [[ $using_tmpfs -eq 1 ]]; then
    rm -rf -- "$build_dir"
  fi
  RESOLVED_LLAMA_BIN="${BIN_DIR}/llama-server"
  if [[ $use_vulkan -eq 1 || $PORTABLE -eq 1 ]]; then
    RESOLVED_LLAMA_SOURCE="local_specialized"
  else
    RESOLVED_LLAMA_SOURCE="local"
  fi
  log "Installed llama-server to ${BIN_DIR}/llama-server"
}

ensure_silero_model() {
  mkdir -p "$MODELS_DIR"
  local dest="${MODELS_DIR}/silero_vad.onnx"

  if [[ -r "$dest" ]]; then
    local existing_sha
    existing_sha="$(sha256sum "$dest" | awk '{print $1}')"
    if [[ "$existing_sha" == "$SILERO_SHA256" ]]; then
      log "Silero VAD ONNX model verified (${dest})."
      return 0
    fi
    if [[ $OFFLINE -eq 1 ]]; then
      warn "Cached ${dest} checksum differs from pinned SHA-256; keeping local copy in offline mode."
      return 0
    fi
    warn "Cached ${dest} failed SHA-256 verification; re-downloading."
  fi

  if [[ $OFFLINE -eq 1 ]]; then
    warn "Offline mode and ${dest} not present; orchestrator will fall back to built-in stdlib DSP VAD."
    return 0
  fi

  log "Downloading Silero VAD ONNX model..."
  local tmp_onnx="${MODELS_DIR}/.silero_vad.onnx.tmp.$$"
  TMP_FILES+=("$tmp_onnx")
  if ! curl -fsSL --retry 3 --connect-timeout 10 "$SILERO_URL" -o "$tmp_onnx"; then
    warn "Failed to download Silero VAD ONNX model; orchestrator will fall back to built-in stdlib DSP VAD."
    rm -f "$tmp_onnx"
    return 0
  fi

  local got_sha
  got_sha="$(sha256sum "$tmp_onnx" | awk '{print $1}')"
  if [[ "$got_sha" != "$SILERO_SHA256" ]]; then
    rm -f "$tmp_onnx"
    die "Silero VAD ONNX SHA-256 mismatch! expected=${SILERO_SHA256} got=${got_sha}"
  fi

  mv -f "$tmp_onnx" "$dest"
  log "Verified and cached Silero VAD ONNX model at ${dest}"
}

smoke_test_vad_shim() {
  local so_path="$1"
  local model_path="$2"
  python3 - "$so_path" "$model_path" <<'PY'
import ctypes, os, sys
so_path, model_path = sys.argv[1], sys.argv[2]
lib = ctypes.CDLL(so_path)
lib.vad_create.argtypes = (ctypes.c_char_p, ctypes.c_int)
lib.vad_create.restype = ctypes.c_void_p
lib.vad_reset.argtypes = (ctypes.c_void_p,)
lib.vad_step.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int)
lib.vad_step.restype = ctypes.c_float
lib.vad_destroy.argtypes = (ctypes.c_void_p,)
if os.path.isfile(model_path):
    h = lib.vad_create(os.fsencode(model_path), 1)
    if not h:
        raise SystemExit(f"vad_create failed for {model_path}")
    p = float(lib.vad_step(h, b"\x00" * 1024, 512))
    lib.vad_reset(h)
    lib.vad_destroy(h)
    if p < 0.0:
        raise SystemExit(f"vad_step smoke test returned invalid probability {p}")
PY
}

build_vad_shim() {
  local src="${SCRIPT_DIR}/dusky_vad.c"
  [[ -r "$src" ]] || { warn "dusky_vad.c not found; skipping C ONNX VAD shim."; return 0; }

  local inc_dir="" ort_lib="" ort_lib_real=""
  inc_dir="$(find_ort_include_dir || true)"
  ort_lib="$(find_ort_lib || true)"

  if [[ -z "$inc_dir" || -z "$ort_lib" ]]; then
    log "ONNX Runtime C headers/library not found (install onnxruntime-cpu or rerun with --install-deps for Silero VAD); skipping libdusky_vad.so."
    return 0
  fi

  ort_lib_real="$(readlink -f "$ort_lib" 2>/dev/null || printf '%s' "$ort_lib")"
  mkdir -p "$LIB_DIR"
  local out_so="${LIB_DIR}/libdusky_vad.so"
  local stamp_file="${LIB_DIR}/.dusky_vad.stamp"
  local src_hash desired_stamp current_stamp
  src_hash="$(sha256sum "$src" | awk '{print $1}')"
  desired_stamp="src=${src_hash}|inc=${inc_dir}|lib=${ort_lib_real}|portable=${PORTABLE}"
  current_stamp=""
  [[ -r "$stamp_file" ]] && current_stamp="$(< "$stamp_file")"

  if [[ $FORCE_REBUILD -eq 0 && "$current_stamp" == "$desired_stamp" && -r "$out_so" ]]; then
    if smoke_test_vad_shim "$out_so" "${MODELS_DIR}/silero_vad.onnx" >/dev/null 2>&1; then
      log "libdusky_vad.so is already up to date."
      return 0
    fi
    warn "Existing libdusky_vad.so failed ABI smoke test; rebuilding."
  fi

  log "Compiling libdusky_vad.so against ${inc_dir}/onnxruntime_c_api.h..."
  local tmp_so="${LIB_DIR}/.libdusky_vad.so.tmp.$$"
  TMP_FILES+=("$tmp_so")
  local march_flag=()
  [[ $PORTABLE -eq 0 ]] && march_flag=(-march=native)

  clang -std=c11 -O3 "${march_flag[@]}" -Wall -Wextra -shared -fPIC \
    -I"$inc_dir" \
    "$src" \
    -L"$(dirname "$ort_lib")" -Wl,-rpath,"$(dirname "$ort_lib")" -lonnxruntime \
    -o "$tmp_so"

  smoke_test_vad_shim "$tmp_so" "${MODELS_DIR}/silero_vad.onnx"

  mv -f "$tmp_so" "$out_so"
  printf '%s\n' "$desired_stamp" > "$stamp_file"
  log "Verified and installed Silero ONNX C shim at ${out_so}"
}

seed_default_config() {
  mkdir -p "$CONFIG_DIR" "$STATE_DIR"

  local chosen_model=""
  if [[ -n "$MODEL_ARG" ]]; then
    verify_gguf_file "$MODEL_ARG" "Configured GGUF model"
    chosen_model="$(readlink -f "$MODEL_ARG")"
  fi

  if [[ -f "$CONFIG_FILE" ]]; then
    if [[ -n "$MODEL_ARG" ]]; then
      log "Updating [model].path in existing ${CONFIG_FILE} -> ${chosen_model}"
      python3 "${SCRIPT_DIR}/config.py" --config "$CONFIG_FILE" --set-model "$chosen_model"
    else
      log "Preserving existing config at ${CONFIG_FILE}"
    fi
    return 0
  fi

  log "Seeding default configuration at ${CONFIG_FILE}"
  python3 "${SCRIPT_DIR}/config.py" --config "$CONFIG_FILE" --init-default "$chosen_model"
  if [[ -z "$chosen_model" ]]; then
    warn "No GGUF model configured yet. Set one anytime with: dusky_model model /path/to/model.gguf"
  fi
}

render_and_install_units() {
  chmod +x "${SCRIPT_DIR}/setup.sh" "${SCRIPT_DIR}/dusky_model.py" "${SCRIPT_DIR}/daemon.py"

  mkdir -p "$XDG_BIN_HOME" "$SYSTEMD_USER_DIR"
  ln -sfn "${SCRIPT_DIR}/dusky_model.py" "$LAUNCHER_LINK"
  log "Linked CLI trigger: ${LAUNCHER_LINK} -> ${SCRIPT_DIR}/dusky_model.py"

  # Express APP_DIR relative to %h when inside $HOME so rendered units contain zero usernames.
  local unit_app_dir="$SCRIPT_DIR"
  if [[ "$SCRIPT_DIR" == "${HOME}/"* ]]; then
    unit_app_dir="%h/${SCRIPT_DIR#"${HOME}/"}"
  elif [[ "$SCRIPT_DIR" == "$HOME" ]]; then
    unit_app_dir="%h"
  fi

  local py_bin="/usr/bin/python3"
  [[ -x "$py_bin" ]] || py_bin="$(command -v python3)"

  local sock_in="${SCRIPT_DIR}/systemd/dusky_model.socket.in"
  local svc_in="${SCRIPT_DIR}/systemd/dusky_model.service.in"
  [[ -r "$sock_in" && -r "$svc_in" ]] || die "Systemd templates missing under ${SCRIPT_DIR}/systemd/"

  local escaped_app escaped_py
  escaped_app="$(printf '%s' "$unit_app_dir" | sed 's/[&|\\]/\\&/g')"
  escaped_py="$(printf '%s' "$py_bin" | sed 's/[&|\\]/\\&/g')"

  sed \
    -e "s|@APP_DIR@|${escaped_app}|g" \
    -e "s|@PYTHON_BIN@|${escaped_py}|g" \
    "$sock_in" > "${SYSTEMD_USER_DIR}/dusky_model.socket"

  sed \
    -e "s|@APP_DIR@|${escaped_app}|g" \
    -e "s|@PYTHON_BIN@|${escaped_py}|g" \
    "$svc_in" > "${SYSTEMD_USER_DIR}/dusky_model.service"

  chmod 0644 "${SYSTEMD_USER_DIR}/dusky_model.socket" "${SYSTEMD_USER_DIR}/dusky_model.service"
  log "Rendered systemd user units in ${SYSTEMD_USER_DIR}"

  if [[ $NO_SYSTEMD -eq 1 ]]; then
    log "Skipping systemctl --user enable (--no-systemd)."
    return 0
  fi

  if systemd_user_available; then
    systemctl --user daemon-reload
    systemctl --user enable --now dusky_model.socket
    log "Enabled and started dusky_model.socket (daemon remains idle until triggered)."
    if systemctl --user cat dusky_phonon.socket >/dev/null 2>&1; then
      systemctl --user enable --now dusky_phonon.socket
      log "Enabled and started dusky_phonon.socket (TTS)."
    fi
  else
    warn "No active systemd user session detected; units rendered but not started."
  fi
}

install_hyprland_keybind() {
  if [[ $NO_KEYBIND -eq 1 ]]; then
    log "Skipping Hyprland keybind setup (--no-keybind)."
    return 0
  fi

  local hypr_dir="${XDG_CONFIG_HOME}/hypr"
  local custom_lua="${hypr_dir}/edit_here/source/keybinds.lua"
  local source_lua="${hypr_dir}/source/keybinds.lua"
  if [[ ! -d "$hypr_dir" ]]; then
    return 0
  fi

  local rc=0
  python3 - "$custom_lua" "$source_lua" "$PTT_KEYBIND" <<'PY' || rc=$?
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

custom_lua = Path(sys.argv[1])
source_lua = Path(sys.argv[2])
key_chord = sys.argv[3].strip() or "ALT + S"

def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", newline="")
    except FileNotFoundError:
        return ""

existing_custom = read_text(custom_lua)
existing_source = read_text(source_lua)

if "dusky_model ptt-" in existing_custom or "dusky_model ptt-" in existing_source:
    print("[dusky_model setup] Hyprland Push-to-Talk keybind already configured; preserving.")
    sys.exit(0)

if f'"{key_chord}"' in existing_custom or f'"{key_chord}"' in existing_source:
    print(
        f"[dusky_model setup] WARNING: Key chord {key_chord!r} is already bound in Hyprland keybinds.lua; skipping.",
        file=sys.stderr,
    )
    sys.exit(0)

if not custom_lua.exists() and not source_lua.exists():
    # Non-Lua Hyprland setup or fresh/incomplete config dir; skip cleanly.
    sys.exit(0)

snippet = (
    "\n-- Dusky Model Push-to-Talk\n"
    "hl.bind(\n"
    f'    "{key_chord}",\n'
    '    hl.dsp.exec_cmd("dusky_model ptt-toggle"),\n'
    '    { description = "Dusky Model Push-to-Talk", submap_universal = true }\n'
    ")\n"
)

sep = "" if (not existing_custom or existing_custom.endswith("\n")) else "\n"
new_content = existing_custom + sep + snippet

if shutil.which("luac"):
    res = subprocess.run(["luac", "-p", "-"], input=new_content, capture_output=True, text=True, timeout=10)
    if res.returncode != 0:
        print(f"[dusky_model setup] WARNING: Lua syntax check failed ({res.stderr.strip()}); skipping keybind.", file=sys.stderr)
        sys.exit(0)

real = custom_lua.resolve()
real.parent.mkdir(parents=True, exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=".keybinds_write_")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new_content)
        f.flush()
        os.fsync(f.fileno())
    dir_fd = os.open(real.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        if read_text(custom_lua) != existing_custom:
            raise RuntimeError("keybinds.lua changed concurrently")
        if real.exists():
            os.chmod(tmp, real.stat().st_mode & 0o7777)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, real)
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
finally:
    if os.path.exists(tmp):
        os.unlink(tmp)

print(f"[dusky_model setup] Added Hyprland Lua keybind {key_chord} -> dusky_model ptt-toggle in {custom_lua}")

if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
    r = subprocess.run(["hyprctl", "reload", "config-only"], capture_output=True, text=True, timeout=15)
    e = subprocess.run(["hyprctl", "configerrors"], capture_output=True, text=True, timeout=10)
    if r.returncode == 0 and e.returncode == 0 and not e.stdout.strip():
        print("[dusky_model setup] Reloaded Hyprland configuration cleanly (0 errors).")
    else:
        print(f"[dusky_model setup] WARNING: Hyprland reload reported: {(r.stdout + r.stderr + e.stdout + e.stderr).strip()}", file=sys.stderr)
PY
  if [[ $rc -ne 0 ]]; then
    warn "Could not update ${custom_lua} automatically."
  fi
}

# === Main Execution ===
try_reuse_shared_terminal_llm || true
check_dependencies
if [[ $REUSED_SHARED_LLAMA -eq 0 ]]; then
  sync_llama_repo
  build_llama_cpp
fi
ensure_silero_model
build_vad_shim
seed_default_config
render_and_install_units
install_hyprland_keybind

echo
echo "=== dusky_model setup complete ==="
echo "App dir      : ${SCRIPT_DIR}"
echo "Config       : ${CONFIG_FILE}"
echo "llama-server : ${RESOLVED_LLAMA_BIN} [${RESOLVED_LLAMA_SOURCE}]"
if [[ -r "${LIB_DIR}/libdusky_vad.so" ]]; then
  echo "VAD C shim   : ${LIB_DIR}/libdusky_vad.so"
else
  echo "VAD C shim   : not built (will use system python-onnxruntime or stdlib DSP VAD)"
fi
echo "Silero ONNX  : ${MODELS_DIR}/silero_vad.onnx ($([[ -r "${MODELS_DIR}/silero_vad.onnx" ]] && echo present || echo absent))"
echo "CLI launcher : ${LAUNCHER_LINK}"
echo "PTT keybind  : ${PTT_KEYBIND} -> dusky_model ptt-toggle (Hyprland Lua)"
