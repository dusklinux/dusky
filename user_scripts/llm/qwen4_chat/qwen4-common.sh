#!/usr/bin/env bash
# Shared configuration, hardware topology discovery, and VRAM lifecycle helpers for qwen4_chat.

DEFAULT_MODEL="/mnt/media/downloads/llm/models/OBLITERATUS/Qwen4-35B-A3B-OBLITERATED/Qwen4-35B-A3B-OBLITERATED-Q4_K_M-00001-of-00003.gguf"
MODEL_PATH="${QWEN4_MODEL:-$DEFAULT_MODEL}"
DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/qwen4_chat"
CLI_BIN="${QWEN4_CLI_BIN:-${DATA_DIR}/llama.cpp/build/bin/llama-cli}"
SERVER_BIN="${QWEN4_SERVER_BIN:-${DATA_DIR}/llama.cpp/build/bin/llama-server}"

DEFAULT_OT='(per_layer_token_embd|token_embd|output\.weight|blk\..*\.ffn_.*exps)=CPU'
OT_EXPR="${QWEN4_OT:-$DEFAULT_OT}"
CTX_SIZE="${QWEN4_CTX:-102400}"

verify_gguf_file() {
  local path="$1"
  if [[ ! -r "$path" ]]; then
    if [[ "$path" == /mnt/media || "$path" == /mnt/media/* ]] && ! mountpoint -q /mnt/media; then
      echo "ERROR: Model not accessible because /mnt/media is not mounted. Unlock/mount the media drive first." >&2
    else
      echo "ERROR: Model not found or not readable: ${path}" >&2
    fi
    return 1
  fi
  if [[ ! -s "$path" ]]; then
    echo "ERROR: Model file is empty (0 bytes): ${path}" >&2
    return 1
  fi
  local magic
  magic="$(LC_ALL=C od -An -tx1 -N4 -- "$path" | tr -d '[:space:]')"
  if [[ "$magic" != "47475546" ]]; then
    echo "ERROR: Invalid GGUF header (got 0x${magic:-empty}): ${path}" >&2
    return 1
  fi
}

expand_cpu_list() {
  local spec="${1//[[:space:]]/}"
  local IFS=','
  local part start end i
  for part in $spec; do
    if [[ "$part" == *-* ]]; then
      start="${part%-*}"
      end="${part#*-}"
      for ((i = start; i <= end; i++)); do
        printf '%d\n' "$i"
      done
    elif [[ -n "$part" ]]; then
      printf '%d\n' "$part"
    fi
  done
}

build_hex_mask() {
  local -A present=()
  local cpu max_cpu=-1
  for cpu in "$@"; do
    present["$cpu"]=1
    if (( cpu > max_cpu )); then
      max_cpu="$cpu"
    fi
  done
  if (( max_cpu < 0 )); then
    return 1
  fi

  local top_nibble=$(( max_cpu / 4 ))
  local hex="" n base val bit
  local -r digits="0123456789ABCDEF"

  for ((n = top_nibble; n >= 0; n--)); do
    base=$(( n * 4 ))
    val=0
    for ((bit = 0; bit < 4; bit++)); do
      if [[ -n "${present[$((base + bit))]+x}" ]]; then
        val=$(( val | (1 << bit) ))
      fi
    done
    hex+="${digits:val:1}"
  done

  printf '0x%s\n' "$hex"
}

stop_existing_instances() {
  local uid="${UID:-$(id -u)}"
  local pids=() p=()
  local bin
  for bin in "$CLI_BIN" "$SERVER_BIN"; do
    mapfile -t p < <(pgrep -u "$uid" -f "^${bin}( |$)" || true)
    if (( ${#p[@]} > 0 )); then
      pids+=("${p[@]}")
    fi
  done
  if (( ${#pids[@]} == 0 )); then
    return 0
  fi

  kill -TERM "${pids[@]}" 2>/dev/null || true
  local i alive pid
  for ((i = 0; i < 30; i++)); do
    alive=0
    for pid in "${pids[@]}"; do
      if kill -0 "$pid" 2>/dev/null; then
        alive=1
        break
      fi
    done
    (( alive == 0 )) && return 0
    sleep 0.1
  done

  kill -KILL "${pids[@]}" 2>/dev/null || true
  sleep 0.2
}

init_qwen4_env_and_args() {
  # Isolate CUDA session from Vulkan ICD probing (zero-wake dGPU/iGPU hygiene)
  export GGML_VK_VISIBLE_DEVICES=""
  export VK_LOADER_DRIVERS_DISABLE="*"
  unset VK_DRIVER_FILES VK_ICD_FILENAMES
  export CUDA_DEVICE_ORDER="PCI_BUS_ID"

  QWEN4_COMMON_ARGS=(
    -m "$MODEL_PATH"
    -ngl 99
    -ot "$OT_EXPR"
    --fit off
    -fa on
    -ctk q4_0 -ctv q4_0
    -c "$CTX_SIZE"
    -b 2048 -ub 512
  )

  # Runtime CPU topology discovery: P-core threads for decode, all physical cores for prefill
  if [[ -r /sys/devices/system/cpu/online ]]; then
    local online_spec
    online_spec="$(< /sys/devices/system/cpu/online)"
    local -a online_cpus=()
    mapfile -t online_cpus < <(expand_cpu_list "$online_spec")

    local -A online_set=()
    local cpu
    for cpu in "${online_cpus[@]}"; do
      online_set["$cpu"]=1
    done

    local -a phys_cpus=()
    local topo_file sib_spec min_sib sib
    for cpu in "${online_cpus[@]}"; do
      topo_file="/sys/devices/system/cpu/cpu${cpu}/topology/core_cpus_list"
      if [[ -r "$topo_file" ]]; then
        sib_spec="$(< "$topo_file")"
        min_sib="$cpu"
        while IFS= read -r sib; do
          if [[ -n "${online_set[$sib]+x}" ]] && (( sib < min_sib )); then
            min_sib="$sib"
          fi
        done < <(expand_cpu_list "$sib_spec")
        if (( cpu == min_sib )); then
          phys_cpus+=("$cpu")
        fi
      else
        phys_cpus+=("$cpu")
      fi
    done

    local -a decode_cpus=()
    if [[ -r /sys/devices/cpu_core/cpus ]]; then
      local pcore_spec
      pcore_spec="$(< /sys/devices/cpu_core/cpus)"
      while IFS= read -r cpu; do
        if [[ -n "${online_set[$cpu]+x}" ]]; then
          decode_cpus+=("$cpu")
        fi
      done < <(expand_cpu_list "$pcore_spec")
    fi

    if (( ${#decode_cpus[@]} == 0 )); then
      decode_cpus=("${phys_cpus[@]}")
    fi

    local decode_threads decode_mask prefill_threads prefill_mask
    decode_threads="${#decode_cpus[@]}"
    decode_mask="$(build_hex_mask "${decode_cpus[@]}")"
    prefill_threads="${#phys_cpus[@]}"
    prefill_mask="$(build_hex_mask "${phys_cpus[@]}")"

    QWEN4_COMMON_ARGS+=(
      -t "$decode_threads" -C "$decode_mask" --cpu-strict 1
      -tb "$prefill_threads" -Cb "$prefill_mask" --cpu-strict-batch 1
    )
  else
    local fallback_threads
    fallback_threads="$(nproc)"
    QWEN4_COMMON_ARGS+=(
      -t "$fallback_threads"
      -tb "$fallback_threads"
    )
  fi

  QWEN4_COMMON_ARGS+=(
    --jinja
    --temp 0.6 --top-p 0.95
  )
}
