#!/usr/bin/env bash
# Two-tier hardware benchmark engine for terminal_llm_setup:
#   Tier 1: Two-pass llama-bench (prefill mask on pp, decode mask on tg) + --sweep tuning matrix.
#   Tier 2: --live ephemeral llama-server benchmark (/health cold load, deterministic chat completions,
#           TTFT, prompt/gen tok/s, steady-state & 100 ms peak nvidia-smi VRAM telemetry).

[[ -n "${_LLM_BENCH_SOURCED:-}" ]] && return 0
readonly _LLM_BENCH_SOURCED=1

_LLM_BENCH_LIB_DIR="$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)"
# shellcheck source=./common.sh
source "${_LLM_BENCH_LIB_DIR}/common.sh"

_BENCH_VRAM_PID=""
_BENCH_SERVER_PID=""
_BENCH_LAST_PEAK_VRAM="0"
_BENCH_WORK_DIR=""
_BENCH_GPU_ENABLED="0"

_bench_usage() {
  cat <<'EOF'
Usage: llm bench [<profile>] [OPTIONS] [-- <extra llama-server args for --live>]

Benchmarks a profile on local CPU + GPU hardware with 100 ms nvidia-smi VRAM tracking
(when an NVIDIA GPU is active) and persists results under
XDG_DATA_HOME/terminal_llm_setup/benchmarks/<profile>/.

Modes (default: baseline two-pass llama-bench):
  --sweep          Run isolated hardware tuning sweeps via llama-bench:
                     1) Decode CPU affinity (pcore-phys, pcore-smt, all-phys, all-logical) on tg128
                     2) Prefill CPU affinity (pcore-smt, all-phys, all-logical [+ profile prefill]) on pp512
                     3) Batch / ubatch pairs (512/64, 512/256, 1024/256, 2048/512 + profile pair)
                     4) Op-offload (-nopo 0,1) on pp512 + tg128
                     5) Load mode (-lm none,mmap) on pp512 + tg128
  --live           Launch an ephemeral llama-server with exact production flags
                   (full -c KV cache, LoRA, --jinja), measure cold load time,
                   TTFT, short/long prompt throughput, and steady/peak VRAM.

Options:
  --reps <N>       Repetitions per llama-bench point (default: 3; baseline/sweep only).
  --pp <LIST>      Comma-separated prompt lengths for baseline (default: 512,2048).
  --tg <LIST>      Comma-separated generation lengths for baseline (default: 128,256).
  -h, --help       Show this help message.
EOF
}

_bench_cleanup() {
  if [[ -n "$_BENCH_SERVER_PID" ]]; then
    kill -TERM "$_BENCH_SERVER_PID" 2>/dev/null || true
    local i
    for ((i = 0; i < 30; i++)); do
      _pid_is_alive_non_zombie "$_BENCH_SERVER_PID" || break
      sleep 0.1
    done
    if _pid_is_alive_non_zombie "$_BENCH_SERVER_PID"; then
      kill -KILL "$_BENCH_SERVER_PID" 2>/dev/null || true
    fi
    wait "$_BENCH_SERVER_PID" 2>/dev/null || true
    _BENCH_SERVER_PID=""
  fi

  if [[ -n "$_BENCH_VRAM_PID" ]]; then
    kill -TERM "$_BENCH_VRAM_PID" 2>/dev/null || true
    wait "$_BENCH_VRAM_PID" 2>/dev/null || true
    _BENCH_VRAM_PID=""
  fi

  if [[ -n "$_BENCH_WORK_DIR" && -d "$_BENCH_WORK_DIR" ]]; then
    rm -rf -- "$_BENCH_WORK_DIR"
  fi
  _BENCH_WORK_DIR=""
}

# ------------------------------------------------------------------------------
# 100 ms Concurrent nvidia-smi VRAM Telemetry for Tier 1 (Gated on GPU Usage)
# ------------------------------------------------------------------------------
_bench_vram_start() {
  local out_file="$1"
  : > "$out_file"
  _BENCH_VRAM_PID=""
  if [[ "$_BENCH_GPU_ENABLED" == "1" ]] && has_active_nvidia_gpu && command -v nvidia-smi >/dev/null 2>&1; then
    if command -v stdbuf >/dev/null 2>&1; then
      stdbuf -oL nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -lms 100 > "$out_file" 2>/dev/null &
    else
      nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -lms 100 > "$out_file" 2>/dev/null &
    fi
    _BENCH_VRAM_PID=$!
  fi
}

_bench_vram_stop_and_peak() {
  local out_file="$1"
  if [[ -n "$_BENCH_VRAM_PID" ]]; then
    kill -TERM "$_BENCH_VRAM_PID" 2>/dev/null || true
    wait "$_BENCH_VRAM_PID" 2>/dev/null || true
    _BENCH_VRAM_PID=""
  fi
  if [[ -s "$out_file" ]]; then
    _BENCH_LAST_PEAK_VRAM="$(
      awk '
        BEGIN { max = -1 }
        {
          gsub(/^[[:space:]]+|[[:space:]]+$/, "", $0)
          if ($0 ~ /^[0-9]+$/ && ($0 + 0) > max) max = $0 + 0
        }
        END { if (max >= 0) print max; else print 0 }
      ' "$out_file"
    )"
  else
    _BENCH_LAST_PEAK_VRAM="0"
  fi
}

_bench_vram_snapshot() {
  [[ "$_BENCH_GPU_ENABLED" == "1" ]] || return 0
  local raw=""
  raw="$(query_nvidia_gpu_csv "memory.used,memory.total" "nounits" | head -n 1 || true)"
  raw="${raw//[[:space:]]/}"
  if [[ "$raw" =~ ^[0-9]+,[0-9]+$ ]]; then
    printf '%s\n' "$raw"
  fi
}

# ------------------------------------------------------------------------------
# Profile -> llama-bench Flag Translator
# ------------------------------------------------------------------------------
_BENCH_BASE_ARGS=()

_bench_build_base_args() {
  local reps="$1"
  local override_b="${2:-}"
  local override_ub="${3:-}"
  local override_nopo="${4:-}"
  local override_lm="${5:-}"

  _BENCH_BASE_ARGS=(-m "$PROFILE_MODEL" -r "$reps" -o json)

  if has_active_nvidia_gpu; then
    [[ -n "$PROFILE_NGL" ]] && _BENCH_BASE_ARGS+=(-ngl "$PROFILE_NGL")

    if [[ -n "$PROFILE_OT" ]]; then
      # llama-bench treats ',' as a sweep delimiter and ';' as multiple overrides.
      local bench_ot="${PROFILE_OT//,/;}"
      _BENCH_BASE_ARGS+=(-ot "$bench_ot")
    fi
  else
    _BENCH_BASE_ARGS+=(-ngl 0)
  fi

  [[ -n "$PROFILE_FLASH_ATTN" ]] && _BENCH_BASE_ARGS+=(-fa "$PROFILE_FLASH_ATTN")
  [[ -n "$PROFILE_CTK" ]] && _BENCH_BASE_ARGS+=(-ctk "$PROFILE_CTK")
  [[ -n "$PROFILE_CTV" ]] && _BENCH_BASE_ARGS+=(-ctv "$PROFILE_CTV")

  local b_val="${override_b:-${PROFILE_BATCH:-512}}"
  local ub_val="${override_ub:-${PROFILE_UBATCH:-512}}"
  _BENCH_BASE_ARGS+=(-b "$b_val" -ub "$ub_val")

  local nopo_val="${override_nopo:-$PROFILE_NO_OP_OFFLOAD}"
  if [[ -n "$nopo_val" ]]; then
    _BENCH_BASE_ARGS+=(-nopo "$nopo_val")
  fi

  local lm_val="${override_lm:-${PROFILE_LOAD_MODE:-auto}}"
  if [[ -n "$lm_val" && "$lm_val" != "auto" ]]; then
    _BENCH_BASE_ARGS+=(-lm "$lm_val")
  fi
}

_bench_warn_tier1_caveats() {
  if ! has_active_nvidia_gpu && [[ -n "$PROFILE_NGL" && "$PROFILE_NGL" != "0" ]]; then
    llm_warn "No active NVIDIA GPU detected (dGPU disabled or CPU-only host); running llama-bench with -ngl 0 and omitting profile -ot."
  fi
  if [[ -n "$PROFILE_LORA" ]]; then
    llm_log "Note: llama-bench does not load PROFILE_LORA; use 'llm bench ${PROFILE_ID} --live' to measure LoRA overhead."
  fi
}

_bench_run_point() {
  local topo_mode="$1"
  local pp_val="$2"
  local tg_val="$3"
  local json_out="$4"
  local vram_out="$5"
  shift 5

  local threads="" mask=""
  resolve_topology_spec "$topo_mode" threads mask

  local -a cmd=("$LLM_BENCH_BIN" "${_BENCH_BASE_ARGS[@]}" "$@" -t "$threads")
  if [[ -n "$mask" ]]; then
    cmd+=(-C "$mask" --cpu-strict 1)
  fi
  cmd+=(-p "$pp_val" -n "$tg_val")

  _bench_vram_start "$vram_out"
  local rc=0
  "${cmd[@]}" > "$json_out" || rc=$?
  _bench_vram_stop_and_peak "$vram_out"

  (( rc == 0 )) || llm_die "llama-bench failed (exit ${rc}) on topology=${topo_mode} pp=${pp_val} tg=${tg_val}."
}

# ------------------------------------------------------------------------------
# Tier 1A: Baseline Two-Pass llama-bench
# ------------------------------------------------------------------------------
_bench_run_baseline() {
  local reps="$1"
  local pp_list="$2"
  local tg_list="$3"

  [[ -x "$LLM_BENCH_BIN" ]] || llm_die "llama-bench not found at ${LLM_BENCH_BIN}. Run 'llm setup' first."
  command -v python3 >/dev/null 2>&1 || llm_die "python3 is required to summarize benchmark results."

  _bench_warn_tier1_caveats

  local pre_t="" pre_mask="" dec_t="" dec_mask=""
  resolve_topology_spec "$PROFILE_PREFILL_TOPOLOGY" pre_t pre_mask
  resolve_topology_spec "$PROFILE_DECODE_TOPOLOGY" dec_t dec_mask

  local bench_dir="${LLM_BENCH_DIR}/${PROFILE_ID}"
  mkdir -p -- "$bench_dir"
  local ts="" out_file=""
  printf -v ts '%(%Y%m%d_%H%M%S)T' -1
  out_file="${bench_dir}/baseline_${ts}.json"

  local pp_json="${_BENCH_WORK_DIR}/pp.json"
  local tg_json="${_BENCH_WORK_DIR}/tg.json"
  local vram_tmp="${_BENCH_WORK_DIR}/vram.log"

  _bench_build_base_args "$reps"

  llm_log "Running Pass A (prefill pp=${pp_list}) on ${PROFILE_PREFILL_TOPOLOGY} (${pre_t}t, mask=${pre_mask:-none})..."
  _bench_run_point "$PROFILE_PREFILL_TOPOLOGY" "$pp_list" "0" "$pp_json" "$vram_tmp"
  local pp_peak_vram="$_BENCH_LAST_PEAK_VRAM"

  llm_log "Running Pass B (decode tg=${tg_list}) on ${PROFILE_DECODE_TOPOLOGY} (${dec_t}t, mask=${dec_mask:-none})..."
  _bench_run_point "$PROFILE_DECODE_TOPOLOGY" "0" "$tg_list" "$tg_json" "$vram_tmp"
  local tg_peak_vram="$_BENCH_LAST_PEAK_VRAM"

  local vram_snap=""
  vram_snap="$(_bench_vram_snapshot)"

  python3 - \
    "$PROFILE_ID" "$PROFILE_NAME" "$PROFILE_MODEL" \
    "$PROFILE_PREFILL_TOPOLOGY" "$pre_t" "${pre_mask:-none}" "$pp_json" "$pp_peak_vram" \
    "$PROFILE_DECODE_TOPOLOGY" "$dec_t" "${dec_mask:-none}" "$tg_json" "$tg_peak_vram" \
    "$vram_snap" "$out_file" <<'PYEOF'
import datetime
import json
import sys
from pathlib import Path

(
    profile_id, profile_name, model_path,
    pre_topo, pre_t, pre_mask, pp_json_path, pp_vram,
    dec_topo, dec_t, dec_mask, tg_json_path, tg_vram,
    vram_snap, out_file
) = sys.argv[1:]

def load_rows(path: str):
    text = Path(path).read_text(encoding="utf-8").strip()
    return json.loads(text) if text else []

pp_rows = load_rows(pp_json_path)
tg_rows = load_rows(tg_json_path)

total_vram = 0
if "," in vram_snap:
    parts = vram_snap.split(",")
    if len(parts) == 2 and parts[1].isdigit():
        total_vram = int(parts[1])

summary_rows = []
for row in pp_rows:
    n_prompt = row.get("n_prompt", 0)
    summary_rows.append({
        "test": f"pp{n_prompt}",
        "topology": pre_topo,
        "threads": int(pre_t),
        "mask": pre_mask,
        "avg_ts": round(float(row.get("avg_ts", 0.0)), 2),
        "stddev_ts": round(float(row.get("stddev_ts", 0.0)), 2),
        "peak_vram_mib": int(pp_vram),
    })

for row in tg_rows:
    n_gen = row.get("n_gen", 0)
    summary_rows.append({
        "test": f"tg{n_gen}",
        "topology": dec_topo,
        "threads": int(dec_t),
        "mask": dec_mask,
        "avg_ts": round(float(row.get("avg_ts", 0.0)), 2),
        "stddev_ts": round(float(row.get("stddev_ts", 0.0)), 2),
        "peak_vram_mib": int(tg_vram),
    })

report = {
    "mode": "baseline",
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "profile": profile_id,
    "name": profile_name,
    "model": model_path,
    "gpu_vram_total_mib": total_vram,
    "summary": summary_rows,
    "raw": {"prefill": pp_rows, "decode": tg_rows},
}
Path(out_file).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

print(f"\n=== Baseline llama-bench: {profile_id} ({profile_name}) ===")
print(f"{'Test':<10} {'Topology':<12} {'Threads':<8} {'Mask':<12} {'Mean t/s':>10} {'Stddev':>8} {'Peak VRAM':>12}")
print("-" * 78)
for r in summary_rows:
    vram_str = f"{r['peak_vram_mib']} MiB" if r["peak_vram_mib"] > 0 else "n/a"
    print(
        f"{r['test']:<10} {r['topology']:<12} {r['threads']:<8} {r['mask']:<12} "
        f"{r['avg_ts']:>10.2f} {r['stddev_ts']:>8.2f} {vram_str:>12}"
    )
if total_vram > 0:
    peak_all = max((r["peak_vram_mib"] for r in summary_rows), default=0)
    print(f"\nPeak llama-bench VRAM: {peak_all} / {total_vram} MiB (use --live to validate full -c KV cache + LoRA VRAM)")
print(f"Saved report: {out_file}")
PYEOF
}

# ------------------------------------------------------------------------------
# Tier 1B: Hardware Tuning Matrix (--sweep)
# ------------------------------------------------------------------------------
_bench_run_sweep() {
  local reps="$1"

  [[ -x "$LLM_BENCH_BIN" ]] || llm_die "llama-bench not found at ${LLM_BENCH_BIN}. Run 'llm setup' first."
  command -v python3 >/dev/null 2>&1 || llm_die "python3 is required to summarize benchmark results."

  _bench_warn_tier1_caveats

  local bench_dir="${LLM_BENCH_DIR}/${PROFILE_ID}"
  mkdir -p -- "$bench_dir"
  local ts="" out_file=""
  printf -v ts '%(%Y%m%d_%H%M%S)T' -1
  out_file="${bench_dir}/sweep_${ts}.json"

  local manifest_tsv="${_BENCH_WORK_DIR}/manifest.tsv"
  local vram_tmp="${_BENCH_WORK_DIR}/vram.log"
  : > "$manifest_tsv"

  local point_idx=0
  _record_sweep_point() {
    local axis="$1" label="$2" topo="$3" t_cnt="$4" mask="$5" vram="$6" json_path="$7"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$axis" "$label" "$topo" "$t_cnt" "$mask" "$vram" "$json_path" >> "$manifest_tsv"
  }

  local t_cnt="" mask="" point_json=""
  local -A seen_dec=()
  local topo

  # 1. Decode CPU affinity sweep (tg128)
  _bench_build_base_args "$reps"
  for topo in pcore-phys pcore-smt all-phys all-logical; do
    resolve_topology_spec "$topo" t_cnt mask
    local sig="${t_cnt}:${mask}"
    if [[ -n "${seen_dec[$sig]+x}" ]]; then
      llm_log "[sweep 1/5] Skipping decode ${topo} (identical to ${seen_dec[$sig]}: ${sig})"
      continue
    fi
    seen_dec["$sig"]="$topo"
    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    llm_log "[sweep 1/5] Decode affinity: ${topo} (${t_cnt}t, mask=${mask:-none}) -> tg128..."
    _bench_run_point "$topo" "0" "128" "$point_json" "$vram_tmp"
    _record_sweep_point "decode_affinity" "$topo" "$topo" "$t_cnt" "${mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"
  done

  # 2. Prefill CPU affinity sweep (pp512)
  local -a pre_topos=(pcore-smt all-phys all-logical)
  if [[ "$PROFILE_PREFILL_TOPOLOGY" == "pcore-phys" ]]; then
    pre_topos=(pcore-phys "${pre_topos[@]}")
  fi

  local -A seen_pre=()
  for topo in "${pre_topos[@]}"; do
    resolve_topology_spec "$topo" t_cnt mask
    local sig="${t_cnt}:${mask}"
    if [[ -n "${seen_pre[$sig]+x}" ]]; then
      llm_log "[sweep 2/5] Skipping prefill ${topo} (identical to ${seen_pre[$sig]}: ${sig})"
      continue
    fi
    seen_pre["$sig"]="$topo"
    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    llm_log "[sweep 2/5] Prefill affinity: ${topo} (${t_cnt}t, mask=${mask:-none}) -> pp512..."
    _bench_run_point "$topo" "512" "0" "$point_json" "$vram_tmp"
    _record_sweep_point "prefill_affinity" "$topo" "$topo" "$t_cnt" "${mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"
  done

  # 3. Batch / ubatch pairs sweep (pp512, pp2048 on profile prefill topology)
  resolve_topology_spec "$PROFILE_PREFILL_TOPOLOGY" t_cnt mask
  local -a batch_pairs=("512/64" "512/256" "1024/256" "2048/512")
  if [[ -n "$PROFILE_BATCH" && -n "$PROFILE_UBATCH" ]]; then
    local prof_pair="${PROFILE_BATCH}/${PROFILE_UBATCH}"
    local found_pair=0 p_check
    for p_check in "${batch_pairs[@]}"; do
      if [[ "$p_check" == "$prof_pair" ]]; then
        found_pair=1
        break
      fi
    done
    (( found_pair == 0 )) && batch_pairs+=("$prof_pair")
  fi

  local pair b_val ub_val
  for pair in "${batch_pairs[@]}"; do
    b_val="${pair%/*}"
    ub_val="${pair#*/}"
    _bench_build_base_args "$reps" "$b_val" "$ub_val"
    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    llm_log "[sweep 3/5] Batch/ubatch: -b ${b_val} -ub ${ub_val} -> pp512,pp2048..."
    _bench_run_point "$PROFILE_PREFILL_TOPOLOGY" "512,2048" "0" "$point_json" "$vram_tmp"
    _record_sweep_point "batch_ubatch" "b=${b_val},ub=${ub_val}" "$PROFILE_PREFILL_TOPOLOGY" "$t_cnt" "${mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"
  done

  # 4. Op-offload sweep (-nopo 0,1)
  local pre_t="" pre_mask="" dec_t="" dec_mask=""
  resolve_topology_spec "$PROFILE_PREFILL_TOPOLOGY" pre_t pre_mask
  resolve_topology_spec "$PROFILE_DECODE_TOPOLOGY" dec_t dec_mask

  local nopo
  for nopo in 0 1; do
    _bench_build_base_args "$reps" "" "" "$nopo"
    llm_log "[sweep 4/5] Op-offload: -nopo ${nopo} -> pp512 + tg128..."
    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    _bench_run_point "$PROFILE_PREFILL_TOPOLOGY" "512" "0" "$point_json" "$vram_tmp"
    _record_sweep_point "no_op_offload" "nopo=${nopo}" "$PROFILE_PREFILL_TOPOLOGY" "$pre_t" "${pre_mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"

    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    _bench_run_point "$PROFILE_DECODE_TOPOLOGY" "0" "128" "$point_json" "$vram_tmp"
    _record_sweep_point "no_op_offload" "nopo=${nopo}" "$PROFILE_DECODE_TOPOLOGY" "$dec_t" "${dec_mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"
  done

  # 5. Load mode sweep (-lm none,mmap)
  local lm
  for lm in none mmap; do
    _bench_build_base_args "$reps" "" "" "" "$lm"
    llm_log "[sweep 5/5] Load mode: -lm ${lm} -> pp512 + tg128..."
    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    _bench_run_point "$PROFILE_PREFILL_TOPOLOGY" "512" "0" "$point_json" "$vram_tmp"
    _record_sweep_point "load_mode" "lm=${lm}" "$PROFILE_PREFILL_TOPOLOGY" "$pre_t" "${pre_mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"

    point_idx=$((point_idx + 1))
    point_json="${_BENCH_WORK_DIR}/point_${point_idx}.json"
    _bench_run_point "$PROFILE_DECODE_TOPOLOGY" "0" "128" "$point_json" "$vram_tmp"
    _record_sweep_point "load_mode" "lm=${lm}" "$PROFILE_DECODE_TOPOLOGY" "$dec_t" "${dec_mask:-none}" "$_BENCH_LAST_PEAK_VRAM" "$point_json"
  done

  python3 - "$PROFILE_ID" "$PROFILE_NAME" "$PROFILE_MODEL" "$manifest_tsv" "$out_file" <<'PYEOF'
import datetime
import json
import sys
from collections import defaultdict
from pathlib import Path

profile_id, profile_name, model_path, manifest_path, out_file = sys.argv[1:]

records = []
for line in Path(manifest_path).read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    axis, label, topo, t_cnt, mask, vram, json_path = line.split("\t")
    rows = json.loads(Path(json_path).read_text(encoding="utf-8").strip() or "[]")
    for r in rows:
        test = f"pp{r['n_prompt']}" if r.get("n_prompt", 0) > 0 else f"tg{r.get('n_gen', 0)}"
        records.append({
            "axis": axis,
            "label": label,
            "test": test,
            "topology": topo,
            "threads": int(t_cnt),
            "mask": mask,
            "avg_ts": round(float(r.get("avg_ts", 0.0)), 2),
            "stddev_ts": round(float(r.get("stddev_ts", 0.0)), 2),
            "peak_vram_mib": int(vram),
            "n_batch": r.get("n_batch"),
            "n_ubatch": r.get("n_ubatch"),
            "no_op_offload": r.get("no_op_offload"),
            "load_mode": r.get("load_mode"),
        })

grouped = defaultdict(list)
for r in records:
    grouped[r["axis"]].append(r)

winners = {}
for axis, rows in grouped.items():
    by_test = defaultdict(list)
    for r in rows:
        by_test[r["test"]].append(r)
    winners[axis] = {
        test: max(trows, key=lambda x: x["avg_ts"])
        for test, trows in by_test.items()
    }

report = {
    "mode": "sweep",
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "profile": profile_id,
    "name": profile_name,
    "model": model_path,
    "results": records,
    "winners": winners,
}
Path(out_file).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

axis_titles = [
    ("decode_affinity", "1. Decode CPU Affinity (tg128)"),
    ("prefill_affinity", "2. Prefill CPU Affinity (pp512)"),
    ("batch_ubatch", "3. Batch / Micro-Batch Pairs (pp512, pp2048)"),
    ("no_op_offload", "4. Op-Offload (-nopo 0 vs 1)"),
    ("load_mode", "5. Load Mode (-lm none vs mmap)"),
]

print(f"\n=== Hardware Tuning Sweep: {profile_id} ({profile_name}) ===")
for axis, title in axis_titles:
    rows = grouped.get(axis, [])
    if not rows:
        continue
    print(f"\n{title}")
    print(f"{'Config':<18} {'Test':<8} {'Topo/Threads':<18} {'Mean t/s':>10} {'Stddev':>8} {'Peak VRAM':>11}  {'Best'}")
    print("-" * 82)
    for r in rows:
        best_row = winners[axis][r["test"]]
        star = "*" if (r["label"] == best_row["label"] and r["avg_ts"] == best_row["avg_ts"]) else ""
        topo_str = f"{r['topology']}({r['threads']}t)"
        vram_str = f"{r['peak_vram_mib']} MiB" if r["peak_vram_mib"] > 0 else "n/a"
        print(
            f"{r['label']:<18} {r['test']:<8} {topo_str:<18} "
            f"{r['avg_ts']:>10.2f} {r['stddev_ts']:>8.2f} {vram_str:>11}  {star}"
        )

print(f"\nSaved sweep report: {out_file}")
PYEOF
}

# ------------------------------------------------------------------------------
# Tier 2: Live End-to-End Ephemeral llama-server Benchmark (--live)
# ------------------------------------------------------------------------------
_bench_run_live() {
  local -a extra_args=("$@")

  [[ -x "$LLM_SERVER_BIN" ]] || llm_die "llama-server not found at ${LLM_SERVER_BIN}. Run 'llm setup' first."
  command -v python3 >/dev/null 2>&1 || llm_die "python3 is required for --live server benchmarking."

  local port=""
  port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"

  build_llama_args server "${extra_args[@]}"

  local bench_dir="${LLM_BENCH_DIR}/${PROFILE_ID}"
  mkdir -p -- "$bench_dir"
  local ts="" out_file=""
  printf -v ts '%(%Y%m%d_%H%M%S)T' -1
  out_file="${bench_dir}/live_${ts}.json"

  local server_log="${_BENCH_WORK_DIR}/server.log"
  local gpu_active="0"
  args_use_gpu "${LLM_ARGS[@]}" "${LLM_PASS_ARGS[@]}" && gpu_active="1"

  local t_start="$EPOCHREALTIME"

  llm_log "Starting ephemeral llama-server for '${PROFILE_ID}' on 127.0.0.1:${port}..."
  "$LLM_SERVER_BIN" "${LLM_ARGS[@]}" "${LLM_PASS_ARGS[@]}" \
    --host 127.0.0.1 --port "$port" \
    >"$server_log" 2>&1 &
  _BENCH_SERVER_PID=$!

  local rc=0
  python3 - \
    "$PROFILE_ID" "$PROFILE_NAME" "$PROFILE_ALIAS" "$PROFILE_MODEL" \
    "$port" "$_BENCH_SERVER_PID" "$t_start" "$server_log" "$gpu_active" "$out_file" <<'PYEOF' || rc=$?
import datetime
import json
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

(
    profile_id, profile_name, profile_alias, model_path,
    port_str, pid_str, t_start_str, server_log_path, gpu_active_str, out_file
) = sys.argv[1:]

port = int(port_str)
pid = int(pid_str)
t_start = float(t_start_str.replace(",", "."))
gpu_active = gpu_active_str == "1"
base_url = f"http://127.0.0.1:{port}"

# Bypass ambient HTTP_PROXY/ALL_PROXY variables for loopback requests.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def server_log_tail(lines: int = 40) -> str:
    try:
        content = Path(server_log_path).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])
    except OSError:
        return "(server log unavailable)"

def pid_alive(p: int) -> bool:
    try:
        data = Path(f"/proc/{p}/stat").read_bytes()
    except OSError:
        return False
    idx = data.rfind(b")")
    if idx == -1:
        return False
    rest = data[idx + 1 :].split(None, 1)
    if not rest:
        return False
    return rest[0] not in (b"Z", b"X", b"x")

def query_vram_now():
    if not gpu_active or not shutil.which("nvidia-smi"):
        return 0, 0
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip().splitlines()[0]
        parts = [x.strip() for x in out.split(",")]
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return 0, 0

vram_proc = None
vram_thread = None
sampled_peak_vram = 0

def _drain_vram_stdout(pipe):
    global sampled_peak_vram
    try:
        for raw_line in pipe:
            s = raw_line.strip()
            if s.isdigit():
                val = int(s)
                if val > sampled_peak_vram:
                    sampled_peak_vram = val
    except Exception:
        pass

def start_vram_poller():
    global vram_proc, vram_thread
    if not gpu_active or not shutil.which("nvidia-smi"):
        return
    cmd = ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits", "-lms", "100"]
    if shutil.which("stdbuf"):
        cmd = ["stdbuf", "-oL"] + cmd
    try:
        vram_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        vram_thread = threading.Thread(target=_drain_vram_stdout, args=(vram_proc.stdout,), daemon=True)
        vram_thread.start()
    except OSError:
        vram_proc = None
        vram_thread = None

def stop_vram_poller():
    global vram_proc, vram_thread
    if vram_proc is not None:
        try:
            vram_proc.terminate()
            vram_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            vram_proc.kill()
            vram_proc.wait(timeout=2.0)
        except OSError:
            pass
        if vram_proc.stdout is not None:
            try:
                vram_proc.stdout.close()
            except OSError:
                pass
        vram_proc = None
    if vram_thread is not None:
        vram_thread.join(timeout=2.0)
        vram_thread = None

short_prompt = (
    "Explain in concise technical detail how PCIe Gen4 x8 bandwidth constrains "
    "hybrid CPU+GPU MoE inference on a 4 GiB VRAM laptop GPU."
)
long_block = (
    "Subsystem telemetry record: scheduler=EEVDF kernel=7.4.0-rc5 numa_nodes=1 "
    "p_cores=6 e_cores=8 avx2_vnni=enabled kv_cache=quantized flash_attn=on "
    "tensor_split=hybrid_moe_cpu_experts page_cache=warmed memory_channels=2 "
    "dram_bandwidth_gbs=76.8 pcie_link=gen4x8 vram_budget_mib=4096. "
)
long_prompt = (
    "Analyze the following repeated systems telemetry log and produce a brief "
    "numbered checklist of the top 5 bottlenecks for local LLM serving:\n\n"
    + "\n".join(f"[{i:03d}] {long_block}" for i in range(1, 36))
)

def run_completion(label: str, prompt: str, max_tokens: int = 128):
    payload = {
        "model": profile_alias,
        "messages": [
            {"role": "system", "content": "You are a concise systems engineering assistant."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "seed": 42,
        "max_tokens": max_tokens,
        "cache_prompt": False,
        "stream": True,
    }
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    t0 = time.perf_counter()
    ttft = None
    timings = {}
    usage = {}
    token_chunks = 0

    try:
        with opener.open(req, timeout=300.0) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if "timings" in chunk and isinstance(chunk["timings"], dict):
                    timings = chunk["timings"]
                if "usage" in chunk and isinstance(chunk["usage"], dict):
                    usage = chunk["usage"]

                choices = chunk.get("choices") or []
                if choices:
                    delta = choices[0].get("delta") or {}
                    if delta.get("content") or delta.get("reasoning_content"):
                        if ttft is None:
                            ttft = time.perf_counter() - t0
                        token_chunks += 1
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        sys.stderr.write(
            f"[llm] ERROR: Live benchmark request '{label}' failed with HTTP {exc.code}: {body}\n"
            f"--- server log tail ---\n{server_log_tail()}\n"
        )
        sys.exit(1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        sys.stderr.write(
            f"[llm] ERROR: Live benchmark request '{label}' failed: {exc}\n"
            f"--- server log tail ---\n{server_log_tail()}\n"
        )
        sys.exit(1)

    wall_s = time.perf_counter() - t0
    prompt_n = int(timings.get("prompt_n") or usage.get("prompt_tokens") or 0)
    pred_n = int(timings.get("predicted_n") or usage.get("completion_tokens") or token_chunks)
    pp_ts = float(timings.get("prompt_per_second") or 0.0)
    tg_ts = float(timings.get("predicted_per_second") or 0.0)

    if pp_ts == 0.0 and prompt_n > 0 and ttft and ttft > 0:
        pp_ts = prompt_n / ttft
    if tg_ts == 0.0 and pred_n > 0 and ttft is not None and (wall_s - ttft) > 0:
        tg_ts = pred_n / (wall_s - ttft)

    return {
        "label": label,
        "prompt_tokens": prompt_n,
        "gen_tokens": pred_n,
        "ttft_s": round(ttft if ttft is not None else wall_s, 3),
        "wall_s": round(wall_s, 3),
        "prompt_per_second": round(pp_ts, 2),
        "predicted_per_second": round(tg_ts, 2),
        "raw_timings": timings,
    }

start_vram_poller()
try:
    # 1. Poll /health for cold-load time
    deadline = time.time() + 300.0
    load_time_s = None
    while time.time() < deadline:
        if not pid_alive(pid):
            sys.stderr.write(
                f"[llm] ERROR: Ephemeral llama-server exited during startup.\n"
                f"--- server log tail ---\n{server_log_tail()}\n"
            )
            sys.exit(1)
        try:
            with opener.open(f"{base_url}/health", timeout=2.0) as resp:
                if resp.status == 200:
                    load_time_s = round(max(0.0, time.time() - t_start), 3)
                    break
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.05)

    if load_time_s is None:
        sys.stderr.write(
            f"[llm] ERROR: Timed out waiting 300s for llama-server /health.\n"
            f"--- server log tail ---\n{server_log_tail()}\n"
        )
        sys.exit(1)

    steady_used, total_vram = query_vram_now()

    # 2. Deterministic short & long chat completion requests
    short_res = run_completion("short", short_prompt, max_tokens=128)
    long_res = run_completion("long", long_prompt, max_tokens=128)

    post_used, post_total = query_vram_now()
    if total_vram == 0 and post_total > 0:
        total_vram = post_total
finally:
    stop_vram_poller()

peak_vram = max(steady_used, post_used, sampled_peak_vram)
headroom = (total_vram - peak_vram) if total_vram > 0 else 0

report = {
    "mode": "live",
    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "profile": profile_id,
    "name": profile_name,
    "alias": profile_alias,
    "model": model_path,
    "cold_load_s": load_time_s,
    "vram_steady_mib": steady_used,
    "vram_peak_mib": peak_vram,
    "vram_total_mib": total_vram,
    "vram_headroom_mib": headroom,
    "requests": [short_res, long_res],
}
Path(out_file).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

print(f"\n=== Live llama-server Benchmark: {profile_id} ({profile_name}) ===")
print(f"Cold load time : {load_time_s:.3f} s")
if total_vram > 0:
    print(f"VRAM steady    : {steady_used} / {total_vram} MiB")
    print(f"VRAM peak      : {peak_vram} / {total_vram} MiB (headroom: {headroom} MiB)")
print()
print(f"{'Case':<8} {'Prompt tok':>11} {'Gen tok':>9} {'TTFT (s)':>10} {'Prefill t/s':>13} {'Decode t/s':>12} {'Wall (s)':>10}")
print("-" * 79)
for r in (short_res, long_res):
    print(
        f"{r['label']:<8} {r['prompt_tokens']:>11} {r['gen_tokens']:>9} "
        f"{r['ttft_s']:>10.3f} {r['prompt_per_second']:>13.2f} "
        f"{r['predicted_per_second']:>12.2f} {r['wall_s']:>10.3f}"
    )
print(f"\nSaved live report: {out_file}")
PYEOF

  return "$rc"
}

llm_bench_main() {
  if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    _bench_usage
    return 0
  fi

  local profile=""
  if (( $# == 0 )) || [[ "$1" == -* ]]; then
    profile="$LLM_DEFAULT_PROFILE"
  else
    profile="$1"
    shift
  fi

  local mode="baseline"
  local mode_set=0
  local reps="3"
  local reps_set=0
  local pp_list="512,2048"
  local pp_set=0
  local tg_list="128,256"
  local tg_set=0
  local -a extra_args=()

  while (( $# > 0 )); do
    case "$1" in
      --sweep)
        (( mode_set == 0 )) || llm_die "--sweep and --live cannot be combined."
        mode="sweep"
        mode_set=1
        shift
        ;;
      --live)
        (( mode_set == 0 )) || llm_die "--sweep and --live cannot be combined."
        mode="live"
        mode_set=1
        shift
        ;;
      --reps)
        (( $# >= 2 )) || llm_die "--reps requires an integer argument."
        reps="$2"
        reps_set=1
        shift 2
        ;;
      --reps=*)
        reps="${1#--reps=}"
        reps_set=1
        shift
        ;;
      --pp)
        (( $# >= 2 )) || llm_die "--pp requires a comma-separated token list."
        pp_list="$2"
        pp_set=1
        shift 2
        ;;
      --pp=*)
        pp_list="${1#--pp=}"
        pp_set=1
        shift
        ;;
      --tg)
        (( $# >= 2 )) || llm_die "--tg requires a comma-separated token list."
        tg_list="$2"
        tg_set=1
        shift 2
        ;;
      --tg=*)
        tg_list="${1#--tg=}"
        tg_set=1
        shift
        ;;
      --)
        shift
        extra_args+=("$@")
        break
        ;;
      -h|--help)
        _bench_usage
        return 0
        ;;
      *)
        llm_die "Unknown bench option: $1 (pass extra llama-server args after '--' with --live)"
        ;;
    esac
  done

  [[ "$reps" =~ ^[1-9][0-9]*$ ]] || llm_die "--reps must be a positive integer (got: ${reps})"
  [[ "$pp_list" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]] \
    || llm_die "--pp must be a comma-separated list of positive integers (got: ${pp_list})"
  [[ "$tg_list" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]] \
    || llm_die "--tg must be a comma-separated list of positive integers (got: ${tg_list})"

  if (( ${#extra_args[@]} > 0 )) && [[ "$mode" != "live" ]]; then
    llm_die "Extra arguments after '--' are only supported with --live."
  fi
  if (( reps_set == 1 )) && [[ "$mode" == "live" ]]; then
    llm_die "--reps is not supported with --live."
  fi
  if (( pp_set == 1 || tg_set == 1 )) && [[ "$mode" != "baseline" ]]; then
    llm_die "--pp and --tg are only supported in baseline mode."
  fi

  load_profile "$profile"
  verify_gguf_file "$PROFILE_MODEL" "Base model"
  init_runtime_env

  local gpu_needed=0
  if has_active_nvidia_gpu; then
    if [[ "$mode" == "live" ]]; then
      args_use_gpu -ngl "${PROFILE_NGL:-99}" "${PROFILE_COMMON_ARGS[@]}" "${PROFILE_SERVER_ARGS[@]}" "${extra_args[@]}" && gpu_needed=1
    elif [[ "${PROFILE_NGL:-99}" != "0" ]]; then
      gpu_needed=1
    fi
  fi
  _BENCH_GPU_ENABLED="$gpu_needed"

  stop_existing_instances --gpu-needed "$gpu_needed"

  export LLM_OWNER="terminal_llm_setup"
  export LLM_SESSION_KIND="bench"
  export LLM_PROFILE="$PROFILE_ID"

  _BENCH_WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/terminal-llm-bench.XXXXXX")"
  trap _bench_cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  local rc=0
  case "$mode" in
    baseline) _bench_run_baseline "$reps" "$pp_list" "$tg_list" || rc=$? ;;
    sweep)    _bench_run_sweep "$reps" || rc=$? ;;
    live)     _bench_run_live "${extra_args[@]}" || rc=$? ;;
  esac

  _bench_cleanup
  trap - EXIT INT TERM
  return "$rc"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  llm_bench_main "$@"
fi
