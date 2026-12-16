#!/usr/bin/env bash
# Unified llama.cpp native build engine (Arch Linux, Clang + OpenMP + CUDA/CPU + Ninja).
# Performs all git clone, CMake, NVCC/Clang compilation, and temp I/O strictly on tmpfs
# to eliminate disk writes, then atomically installs self-contained $ORIGIN runtime binaries
# and shared libraries into XDG_DATA_HOME/terminal_llm_setup/bin/.

[[ -n "${_LLM_BUILD_SOURCED:-}" ]] && return 0
readonly _LLM_BUILD_SOURCED=1

_LLM_BUILD_LIB_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
# shellcheck source=./common.sh
source "${_LLM_BUILD_LIB_DIR}/common.sh"

_BUILD_TMPFS_WORK=""
_BUILD_STAGING_DIR=""
_BUILD_INFO_TMP=""
_BUILD_ORIG_TMPDIR_SET=0
_BUILD_ORIG_TMPDIR=""

_build_usage() {
  cat <<'EOF'
Usage: build [OPTIONS]

Builds or updates the unified native Clang + OpenMP (+ optional CUDA) llama.cpp toolset
(llama-cli, llama-server, llama-bench) entirely in tmpfs (zero build disk writes)
and atomically installs the runtime bin/ directory under XDG_DATA_HOME/terminal_llm_setup/bin.

Options:
  --backend <mode> Backend selection: auto (default), cuda, or cpu.
  --force          Force clean tmpfs clone/rebuild even if runtime binaries already exist.
  --offline        Build on tmpfs from an existing local checkout at LLM_SRC_DIR (read-only).
  --upgrade-deps   Run 'sudo pacman -Syu' for Arch build dependencies (incompatible with --offline).
  -h, --help       Show this help message.

Environment:
  LLM_BACKEND      Default backend when --backend is not passed (auto|cuda|cpu).
  LLM_TMPFS_DIR    Explicit tmpfs base directory (default: auto-selected from /tmp, /dev/shm, XDG_RUNTIME_DIR).
  LLM_SRC_DIR      Local llama.cpp git checkout path used with --offline (default: XDG_DATA_HOME/terminal_llm_setup/llama.cpp).
  LLM_CUDA_ARCHS   Override detected CUDA compute capability (e.g., 86 or 86;89).
  LLM_BUILD_JOBS   Parallel Ninja build jobs (default: nproc).
EOF
}

_build_cleanup() {
  if (( _BUILD_ORIG_TMPDIR_SET == 1 )); then
    export TMPDIR="$_BUILD_ORIG_TMPDIR"
  else
    unset TMPDIR
  fi

  if [[ -n "$_BUILD_TMPFS_WORK" && -d "$_BUILD_TMPFS_WORK" ]]; then
    rm -rf -- "$_BUILD_TMPFS_WORK"
  fi
  _BUILD_TMPFS_WORK=""

  if [[ -n "$_BUILD_STAGING_DIR" && -d "$_BUILD_STAGING_DIR" ]]; then
    rm -rf -- "$_BUILD_STAGING_DIR"
  fi
  _BUILD_STAGING_DIR=""

  if [[ -n "$_BUILD_INFO_TMP" && -e "$_BUILD_INFO_TMP" ]]; then
    rm -f -- "$_BUILD_INFO_TMP"
  fi
  _BUILD_INFO_TMP=""
}

_is_tmpfs_dir() {
  local dir="$1"
  [[ -n "$dir" && -d "$dir" && -w "$dir" ]] || return 1
  if command -v findmnt >/dev/null 2>&1; then
    [[ "$(findmnt -n -o FSTYPE -T "$dir" 2>/dev/null || true)" == "tmpfs" ]]
  else
    [[ "$(stat -f -c '%T' "$dir" 2>/dev/null || true)" == "tmpfs" ]]
  fi
}

_avail_kib() {
  df -Pk "$1" 2>/dev/null | awk 'NR == 2 { print $4 }'
}

select_tmpfs_root() {
  local min_preferred_kib=$(( 4 * 1024 * 1024 )) # 4 GiB
  local min_required_kib=$(( 2 * 1024 * 1024 ))  # 2 GiB

  if [[ -n "${LLM_TMPFS_DIR:-}" ]]; then
    _is_tmpfs_dir "$LLM_TMPFS_DIR" \
      || llm_die "LLM_TMPFS_DIR='${LLM_TMPFS_DIR}' is not a writable tmpfs directory."
    local explicit_avail
    explicit_avail="$(_avail_kib "$LLM_TMPFS_DIR")"
    [[ "$explicit_avail" =~ ^[0-9]+$ ]] \
      || llm_die "Unable to determine free space on LLM_TMPFS_DIR='${LLM_TMPFS_DIR}'."
    if (( explicit_avail < min_required_kib )); then
      llm_die "LLM_TMPFS_DIR='${LLM_TMPFS_DIR}' has only $(( explicit_avail / 1024 )) MiB free (minimum required: 2048 MiB)."
    fi
    if (( explicit_avail < min_preferred_kib )); then
      llm_warn "LLM_TMPFS_DIR='${LLM_TMPFS_DIR}' has $(( explicit_avail / 1024 )) MiB free (< 4096 MiB recommended for parallel CUDA builds)."
    fi
    printf '%s\n' "$LLM_TMPFS_DIR"
    return 0
  fi

  local -a candidates=(/tmp /dev/shm)
  [[ -n "${XDG_RUNTIME_DIR:-}" ]] && candidates+=("$XDG_RUNTIME_DIR")

  local best_dir="" best_avail=0 cand avail
  for cand in "${candidates[@]}"; do
    _is_tmpfs_dir "$cand" || continue
    avail="$(_avail_kib "$cand")"
    [[ "$avail" =~ ^[0-9]+$ ]] || continue

    # Prefer /tmp immediately when it has >= 4 GiB free (Arch default: 50% of RAM).
    if [[ "$cand" == "/tmp" ]] && (( avail >= min_preferred_kib )); then
      printf '%s\n' "$cand"
      return 0
    fi

    if (( avail > best_avail )); then
      best_avail="$avail"
      best_dir="$cand"
    fi
  done

  if [[ -n "$best_dir" ]] && (( best_avail >= min_required_kib )); then
    if (( best_avail < min_preferred_kib )); then
      llm_warn "Selected tmpfs '${best_dir}' has $(( best_avail / 1024 )) MiB free (< 4096 MiB recommended for parallel CUDA builds)."
    fi
    printf '%s\n' "$best_dir"
    return 0
  fi

  llm_die "No writable tmpfs mount with >= 2 GiB free found (checked: ${candidates[*]}). Set LLM_TMPFS_DIR to a tmpfs mount."
}

_read_build_info() {
  local -n _rbi_backend="$1"
  local -n _rbi_archs="$2"
  _rbi_backend=""
  _rbi_archs=""

  [[ -r "$LLM_BUILD_INFO_FILE" ]] || return 0

  local _rbi_line=""
  _rbi_line="$(
    LLM_BUILD_BACKEND="" LLM_BUILD_CUDA_ARCHS=""
    # shellcheck disable=SC1090
    source "$LLM_BUILD_INFO_FILE"
    printf '%s|%s' "$LLM_BUILD_BACKEND" "$LLM_BUILD_CUDA_ARCHS"
  )" || return 0

  IFS='|' read -r _rbi_backend _rbi_archs <<< "$_rbi_line"
  if [[ -z "$_rbi_backend" && -n "$_rbi_archs" ]]; then
    _rbi_backend="cuda"
  fi
}

_nvcc_is_installed() {
  command -v nvcc >/dev/null 2>&1 || [[ -x /opt/cuda/bin/nvcc ]]
}

_validate_cuda_archs() {
  local val="$1"
  [[ "$val" =~ ^[0-9]+(\;[0-9]+)*$ ]] \
    || llm_die "Invalid CUDA architectures '${val}' (expected semicolon-separated numeric capabilities like '86' or '86;89')."
}

detect_cuda_archs() {
  local raw=""
  raw="$(query_nvidia_gpu_csv "compute_cap")" || return 0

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

_verify_installed_runtime_bins() {
  [[ -x "$LLM_CLI_BIN" && -x "$LLM_SERVER_BIN" && -x "$LLM_BENCH_BIN" ]] || return 1
  env -u LD_LIBRARY_PATH "$LLM_SERVER_BIN" --version >/dev/null 2>&1 || return 1
  env -u LD_LIBRARY_PATH "$LLM_CLI_BIN" --version >/dev/null 2>&1 || return 1
  env -u LD_LIBRARY_PATH "$LLM_BENCH_BIN" --help >/dev/null 2>&1 || return 1
}

_verify_built_rpath_and_links() {
  local bin_dir="$1"
  local work_build="$2"

  local -a targets=(
    "${bin_dir}/llama-cli"
    "${bin_dir}/llama-server"
    "${bin_dir}/llama-bench"
  )

  local had_nullglob=0
  shopt -q nullglob && had_nullglob=1
  shopt -s nullglob
  local f
  for f in "${bin_dir}"/lib*.so*; do
    [[ -f "$f" && ! -L "$f" ]] && targets+=("$f")
  done
  (( had_nullglob == 0 )) && shopt -u nullglob

  local has_readelf=0 has_ldd=0
  command -v readelf >/dev/null 2>&1 && has_readelf=1
  command -v ldd >/dev/null 2>&1 && has_ldd=1

  local base dyn_out runpath_out ldd_out
  for f in "${targets[@]}"; do
    base="${f##*/}"

    if (( has_readelf == 1 )); then
      dyn_out="$(readelf -d "$f" 2>/dev/null || true)"
      runpath_out="$(grep -E '\((RUNPATH|RPATH)\)' <<< "$dyn_out" || true)"

      if grep -Fq "$work_build" <<< "$runpath_out"; then
        llm_die "Build directory leaked into RUNPATH of ${base}: ${runpath_out}"
      fi

      if [[ "$base" == llama-* ]]; then
        if ! grep -Fq '$ORIGIN' <<< "$runpath_out"; then
          llm_die "Missing \$ORIGIN RUNPATH in executable ${base}: ${runpath_out:-none}"
        fi
      elif grep -Eq '\(NEEDED\).*\[(libggml|libllama)' <<< "$dyn_out"; then
        if ! grep -Fq '$ORIGIN' <<< "$runpath_out"; then
          llm_die "Missing \$ORIGIN RUNPATH in shared library ${base}: ${runpath_out:-none}"
        fi
      fi
    fi

    if (( has_ldd == 1 )); then
      ldd_out="$(env -u LD_LIBRARY_PATH ldd "$f" 2>&1 || true)"
      if grep -Fq 'not found' <<< "$ldd_out"; then
        llm_die "Unresolved shared library in ${base}:"$'\n'"${ldd_out}"
      fi
    fi
  done
}

source_arch_cuda_env() {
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
    if (( _defined_append_path == 1 )); then
      unset -f append_path
    fi
    set -euo pipefail
  fi
}

llm_build_main() {
  local force_rebuild=0
  local offline=0
  local upgrade_deps=0
  local requested_backend="${LLM_BACKEND:-auto}"

  while (( $# > 0 )); do
    case "$1" in
      --backend)
        (( $# >= 2 )) || llm_die "--backend requires an argument (auto, cuda, or cpu)."
        requested_backend="$2"
        shift 2
        ;;
      --backend=*)
        requested_backend="${1#--backend=}"
        shift
        ;;
      --force)        force_rebuild=1; shift ;;
      --offline)      offline=1; shift ;;
      --upgrade-deps) upgrade_deps=1; shift ;;
      -h|--help)      _build_usage; return 0 ;;
      *)              llm_die "Unknown build option: $1" ;;
    esac
  done

  (( EUID != 0 )) || llm_die "Run as your normal user, not root or via sudo."
  if (( offline == 1 && upgrade_deps == 1 )); then
    llm_die "--offline and --upgrade-deps cannot be combined."
  fi

  case "$requested_backend" in
    auto|cuda|cpu) ;;
    *) llm_die "Invalid backend '${requested_backend}' (expected auto, cuda, or cpu)." ;;
  esac

  if [[ -n "${LLM_CUDA_ARCHS:-}" ]]; then
    _validate_cuda_archs "$LLM_CUDA_ARCHS"
  fi

  local build_jobs="${LLM_BUILD_JOBS:-$(nproc)}"
  [[ "$build_jobs" =~ ^[1-9][0-9]*$ ]] \
    || llm_die "Invalid LLM_BUILD_JOBS='${build_jobs}' (expected positive integer)."

  # 1. Capture cached metadata and live GPU compute capability BEFORE any pacman rolling upgrade.
  local cached_backend="" cached_archs=""
  _read_build_info cached_backend cached_archs

  local live_gpu_active=0
  has_active_nvidia_gpu && live_gpu_active=1

  local live_cuda_archs=""
  if (( live_gpu_active == 1 )); then
    live_cuda_archs="$(detect_cuda_archs)"
  fi

  local target_backend="" cuda_archs="" backend_note=""
  case "$requested_backend" in
    cpu)
      target_backend="cpu"
      cuda_archs=""
      ;;
    cuda)
      target_backend="cuda"
      if [[ -n "${LLM_CUDA_ARCHS:-}" ]]; then
        cuda_archs="$LLM_CUDA_ARCHS"
      elif [[ -n "$live_cuda_archs" ]]; then
        cuda_archs="$live_cuda_archs"
      elif [[ -n "$cached_archs" ]]; then
        cuda_archs="$cached_archs"
        backend_note="Using cached CUDA archs (${cuda_archs}) from ${LLM_BUILD_INFO_FILE} (dGPU inactive on this boot)."
      fi
      ;;
    auto)
      if [[ -n "${LLM_CUDA_ARCHS:-}" ]]; then
        target_backend="cuda"
        cuda_archs="$LLM_CUDA_ARCHS"
      elif (( live_gpu_active == 1 )); then
        target_backend="cuda"
        cuda_archs="${live_cuda_archs:-$cached_archs}"
      elif [[ -n "$cached_archs" ]] && _nvcc_is_installed; then
        target_backend="cuda"
        cuda_archs="$cached_archs"
        backend_note="No active NVIDIA GPU on this boot; preserving CUDA build with cached archs (${cuda_archs})."
      else
        target_backend="cpu"
        cuda_archs=""
        if _nvcc_is_installed; then
          backend_note="No active NVIDIA GPU detected; building CPU-only (use --backend cuda and LLM_CUDA_ARCHS=<arch> to force CUDA)."
        else
          backend_note="No active NVIDIA GPU detected; building CPU-only."
        fi
      fi
      ;;
  esac

  local -a required_pkgs=(base-devel clang openmp cmake git ninja)
  if [[ "$target_backend" == "cuda" ]]; then
    required_pkgs+=(cuda)
  fi

  # 2. Fast-path check when --force is not set (run --upgrade-deps first so rolling soname breaks trigger rebuild).
  local deps_checked=0
  if (( force_rebuild == 0 )); then
    if (( upgrade_deps == 1 )); then
      ensure_arch_packages 1 "$offline" "${required_pkgs[@]}"
      deps_checked=1
    fi

    local backend_matches=1
    if [[ -n "$cached_backend" && "$cached_backend" != "$target_backend" ]]; then
      backend_matches=0
    elif [[ "$requested_backend" != "auto" && "$cached_backend" != "$requested_backend" ]]; then
      backend_matches=0
    fi

    if (( backend_matches == 1 )) && _verify_installed_runtime_bins; then
      llm_log "Unified llama.cpp runtime binaries verified at ${LLM_RUNTIME_BIN_DIR} (backend=${cached_backend:-unknown}; use --force to rebuild on tmpfs)."
      return 0
    fi

    if [[ -x "$LLM_CLI_BIN" && -x "$LLM_SERVER_BIN" && -x "$LLM_BENCH_BIN" ]]; then
      if (( backend_matches == 0 )); then
        llm_log "Installed backend (${cached_backend:-unknown}) differs from target backend (${target_backend}); rebuilding on tmpfs..."
      else
        llm_warn "Existing llama.cpp binaries failed runtime link verification (soname/RUNPATH change); rebuilding on tmpfs..."
      fi
    fi
  fi

  [[ -n "$backend_note" ]] && llm_log "$backend_note"

  if [[ "$target_backend" == "cuda" && -z "$cuda_archs" ]]; then
    llm_die "Unable to determine NVIDIA GPU compute capability via nvidia-smi. Enable/load the NVIDIA driver (reboot if upgraded) or set LLM_CUDA_ARCHS."
  fi

  # 3. Zero-sudo check (or rolling sync if packages are missing / --upgrade-deps was set).
  if (( deps_checked == 0 )); then
    ensure_arch_packages "$upgrade_deps" "$offline" "${required_pkgs[@]}"
  fi

  # 4. Resolve CUDA toolchain only for CUDA builds.
  local nvcc_bin="" cuda_host_cxx=""
  if [[ "$target_backend" == "cuda" ]]; then
    source_arch_cuda_env

    if command -v nvcc >/dev/null 2>&1; then
      nvcc_bin="$(command -v nvcc)"
    elif [[ -x /opt/cuda/bin/nvcc ]]; then
      nvcc_bin="/opt/cuda/bin/nvcc"
    else
      llm_die "nvcc not found after checking CUDA installation."
    fi

    cuda_host_cxx="${NVCC_CCBIN:-/usr/bin/g++}"
    if [[ "$cuda_host_cxx" != */* ]]; then
      cuda_host_cxx="$(command -v "$cuda_host_cxx" || true)"
    fi
    [[ -n "$cuda_host_cxx" && -x "$cuda_host_cxx" ]] \
      || llm_die "Resolved CUDA host compiler is not executable: ${cuda_host_cxx:-empty}"
    export CUDAHOSTCXX="$cuda_host_cxx"

    _validate_cuda_archs "$cuda_archs"
  fi

  # 5. Provision ephemeral tmpfs workspace (zero disk writes for clone, build, and compiler scratch).
  if [[ -n "${TMPDIR+x}" ]]; then
    _BUILD_ORIG_TMPDIR_SET=1
    _BUILD_ORIG_TMPDIR="$TMPDIR"
  else
    _BUILD_ORIG_TMPDIR_SET=0
    _BUILD_ORIG_TMPDIR=""
  fi

  local tmpfs_root
  tmpfs_root="$(select_tmpfs_root)"
  _BUILD_TMPFS_WORK="$(mktemp -d "${tmpfs_root%/}/terminal-llm-build.XXXXXX")"
  trap _build_cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  local work_src="${_BUILD_TMPFS_WORK}/src"
  local work_build="${_BUILD_TMPFS_WORK}/build"
  local work_tmp="${_BUILD_TMPFS_WORK}/tmp"
  mkdir -p -- "$work_build" "$work_tmp"
  export TMPDIR="$work_tmp"

  local avail_mib=$(( $(_avail_kib "$tmpfs_root") / 1024 ))
  llm_log "Using tmpfs workspace: ${_BUILD_TMPFS_WORK} (${avail_mib} MiB available, jobs=${build_jobs}, backend=${target_backend})"

  if (( offline == 1 )); then
    [[ -f "${LLM_SRC_DIR}/CMakeLists.txt" ]] \
      || llm_die "--offline specified, but no local llama.cpp checkout exists at: ${LLM_SRC_DIR}"
    work_src="$LLM_SRC_DIR"
    llm_log "Offline mode: reading source from ${work_src} (compiling strictly in tmpfs)"
  else
    llm_log "Shallow-cloning mainline llama.cpp directly into tmpfs..."
    git clone --depth 1 --single-branch --branch master --no-tags "$LLM_REPO_URL" "$work_src"
  fi

  local git_commit="unknown"
  if [[ -d "${work_src}/.git" ]]; then
    git_commit="$(git -C "$work_src" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  fi

  # 6. Native Clang + OpenMP (+ CUDA if enabled) + Ninja build in tmpfs (ccache & Vulkan disabled).
  export CCACHE_DISABLE=1

  local -a cmake_args=(
    -S "$work_src"
    -B "$work_build"
    -G Ninja
    -DCMAKE_C_COMPILER=/usr/bin/clang
    -DCMAKE_CXX_COMPILER=/usr/bin/clang++
    -DCMAKE_C_COMPILER_LAUNCHER=""
    -DCMAKE_CXX_COMPILER_LAUNCHER=""
    -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON
    -DCMAKE_INSTALL_RPATH='$ORIGIN'
    -DCMAKE_INSTALL_RPATH_USE_LINK_PATH=ON
    -DGGML_CCACHE=OFF
    -DGGML_VULKAN=OFF
    -DGGML_NATIVE=ON
    -DGGML_OPENMP=ON
    -DLLAMA_BUILD_TESTS=OFF
    -DLLAMA_BUILD_EXAMPLES=OFF
    -DLLAMA_BUILD_TOOLS=ON
    -DLLAMA_BUILD_SERVER=ON
    -DCMAKE_BUILD_TYPE=Release
  )

  if [[ "$target_backend" == "cuda" ]]; then
    cmake_args+=(
      -DCMAKE_CUDA_COMPILER="$nvcc_bin"
      -DCMAKE_CUDA_HOST_COMPILER="$cuda_host_cxx"
      -DCMAKE_CUDA_COMPILER_LAUNCHER=""
      -DGGML_CUDA=ON
      -DGGML_CUDA_FA_ALL_QUANTS=ON
      -DCMAKE_CUDA_ARCHITECTURES="$cuda_archs"
    )
    llm_log "Configuring CMake in tmpfs (commit=${git_commit}, backend=cuda, archs=${cuda_archs}, host=${cuda_host_cxx})..."
  else
    cmake_args+=(
      -DGGML_CUDA=OFF
    )
    llm_log "Configuring CMake in tmpfs (commit=${git_commit}, backend=cpu)..."
  fi

  cmake "${cmake_args[@]}"

  llm_log "Building llama-cli, llama-server, and llama-bench in tmpfs..."
  cmake --build "$work_build" -j "$build_jobs" --target llama-cli llama-server llama-bench

  # 7. Verify built binaries, $ORIGIN RUNPATH, and dynamic links on tmpfs BEFORE touching disk.
  [[ -x "${work_build}/bin/llama-cli" && -x "${work_build}/bin/llama-server" && -x "${work_build}/bin/llama-bench" ]] \
    || llm_die "Build finished, but one or more expected binaries are missing in ${work_build}/bin."

  _verify_built_rpath_and_links "${work_build}/bin" "$work_build"

  llm_log "Verifying built binaries..."
  env -u LD_LIBRARY_PATH "${work_build}/bin/llama-server" --version

  local devices_out
  devices_out="$(env -u LD_LIBRARY_PATH "${work_build}/bin/llama-server" --list-devices 2>&1 || true)"
  printf '%s\n' "$devices_out"

  # 8. Atomically stage and swap only the final $ORIGIN runtime bin/ directory onto disk.
  if [[ -L "$LLM_RUNTIME_BIN_DIR" || ( -e "$LLM_RUNTIME_BIN_DIR" && ! -d "$LLM_RUNTIME_BIN_DIR" ) ]]; then
    llm_die "Runtime bin target exists and is not a directory: ${LLM_RUNTIME_BIN_DIR}"
  fi

  local runtime_parent
  runtime_parent="$(dirname -- "$LLM_RUNTIME_BIN_DIR")"
  mkdir -p -- "$runtime_parent" "$LLM_DATA_DIR"

  _BUILD_STAGING_DIR="${runtime_parent}/.bin.staging.$$"
  rm -rf -- "$_BUILD_STAGING_DIR"
  mkdir -p -- "$_BUILD_STAGING_DIR"
  cp -a -- "${work_build}/bin/." "${_BUILD_STAGING_DIR}/"

  if [[ -d "$LLM_RUNTIME_BIN_DIR" ]]; then
    if mv -T --exchange -- "$_BUILD_STAGING_DIR" "$LLM_RUNTIME_BIN_DIR" 2>/dev/null; then
      rm -rf -- "$_BUILD_STAGING_DIR"
    else
      local backup_dir="${runtime_parent}/.bin.old.$$"
      rm -rf -- "$backup_dir"
      mv -T -- "$LLM_RUNTIME_BIN_DIR" "$backup_dir"
      if ! mv -T -- "$_BUILD_STAGING_DIR" "$LLM_RUNTIME_BIN_DIR"; then
        mv -T -- "$backup_dir" "$LLM_RUNTIME_BIN_DIR" 2>/dev/null || true
        llm_die "Failed to install runtime bin directory into ${LLM_RUNTIME_BIN_DIR}."
      fi
      rm -rf -- "$backup_dir"
    fi
  else
    mv -T -- "$_BUILD_STAGING_DIR" "$LLM_RUNTIME_BIN_DIR"
  fi
  _BUILD_STAGING_DIR=""

  local build_date=""
  TZ=UTC printf -v build_date '%(%Y-%m-%dT%H:%M:%SZ)T' -1
  _BUILD_INFO_TMP="${LLM_BUILD_INFO_FILE}.tmp.$$"
  {
    printf 'LLM_BUILD_BACKEND=%q\n' "$target_backend"
    printf 'LLM_BUILD_COMMIT=%q\n' "$git_commit"
    printf 'LLM_BUILD_DATE=%q\n' "$build_date"
    printf 'LLM_BUILD_CUDA_ARCHS=%q\n' "$cuda_archs"
    printf 'LLM_BUILD_HOST_CXX=%q\n' "$cuda_host_cxx"
  } > "$_BUILD_INFO_TMP"
  mv -f -- "$_BUILD_INFO_TMP" "$LLM_BUILD_INFO_FILE"
  _BUILD_INFO_TMP=""

  # 9. Release tmpfs workspace immediately and restore caller TMPDIR.
  _build_cleanup
  trap - EXIT INT TERM

  llm_log "Build complete (tmpfs workspace cleaned)."
  printf '  Backend     : %s\n' "$target_backend"
  printf '  Git commit  : %s\n' "$git_commit"
  if [[ "$target_backend" == "cuda" ]]; then
    printf '  CUDA archs  : %s\n' "$cuda_archs"
    printf '  CUDA host   : %s\n' "$cuda_host_cxx"
  fi
  printf '  Runtime bin : %s\n' "$LLM_RUNTIME_BIN_DIR"
  printf '  CLI bin     : %s\n' "$LLM_CLI_BIN"
  printf '  Server bin  : %s\n' "$LLM_SERVER_BIN"
  printf '  Bench bin   : %s\n' "$LLM_BENCH_BIN"

  if [[ "$target_backend" == "cpu" ]]; then
    llm_log "Backend status: CPU-only build ready."
  elif grep -Eq 'CUDA[0-9]+:' <<< "$devices_out"; then
    llm_log "GPU status: CUDA device ready."
  else
    llm_warn "CUDA build succeeded, but no CUDA device is active right now (dGPU disabled or NVIDIA driver requires reboot)."
  fi
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  llm_build_main "$@"
fi
