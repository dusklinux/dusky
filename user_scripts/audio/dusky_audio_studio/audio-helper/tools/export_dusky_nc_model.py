#!/usr/bin/env python3
"""Offline optimizer, sanitizer, and streaming delay verifier for Dusky Noise Cancellation (48 kHz)."""

from __future__ import annotations

import argparse
import copy
import hashlib
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np
import onnx
from onnx import helper, numpy_helper
import onnxruntime as ort

MODEL_FILENAME = "dusky_nc_48k.onnx"
MODEL_PROFILE = "dusky_nc_48k"

EXPECTED_SAMPLE_RATE = 48000
EXPECTED_N_FFT = 960
EXPECTED_HOP_LENGTH = 480
EXPECTED_WINDOW_LENGTH = 960
EXPECTED_WINDOW_TYPE = "vorbis"
EXPECTED_FREQ_BINS = 481

ALLOWED_META_KEYS = (
    "sample_rate",
    "n_fft",
    "hop_length",
    "window_length",
    "window_type",
    "normalized",
    "center",
    "pad_mode",
    "freq_bins",
    "erb_bins",
    "spec_bins",
    "state_size",
    "erb_norm_state_size",
    "spec_norm_state_size",
    "erb_norm_init",
    "spec_norm_init",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_vorbis_window(n_fft: int = EXPECTED_N_FFT) -> np.ndarray:
    idx = np.arange(n_fft, dtype=np.float64)
    s = np.sin(np.pi * (idx + 0.5) / float(n_fft))
    return np.sin(0.5 * np.pi * s * s).astype(np.float32)


def _prune_dead_nodes_and_initializers(model: onnx.ModelProto) -> onnx.ModelProto:
    m = copy.deepcopy(model)
    changed = True
    while changed:
        changed = False
        used = {o.name for o in m.graph.output}
        for n in m.graph.node:
            for inp in n.input:
                if inp:
                    used.add(inp)
        kept = []
        for n in m.graph.node:
            if all(o not in used for o in n.output):
                changed = True
            else:
                kept.append(n)
        del m.graph.node[:]
        m.graph.node.extend(kept)

    used_inits = {inp for n in m.graph.node for inp in n.input if inp}
    kept_inits = [i for i in m.graph.initializer if i.name in used_inits]
    del m.graph.initializer[:]
    m.graph.initializer.extend(kept_inits)
    del m.graph.value_info[:]
    return m


def _fuse_split_convs(model: onnx.ModelProto) -> onnx.ModelProto:
    m = copy.deepcopy(model)
    inits = {i.name: numpy_helper.to_array(i) for i in m.graph.initializer}
    new_inits = list(m.graph.initializer)
    new_nodes = []

    has_df_conv0 = (
        "model.enc.df_conv0.1.convs.0.weight" in inits
        and "model.enc.df_conv0.1.convs.1.weight" in inits
    )
    df_conv0_pw_node = next(
        (n for n in m.graph.node if n.name == "/model/enc/df_conv0/df_conv0.2/Conv"),
        None,
    )

    b_pw_name = ""
    if has_df_conv0 and df_conv0_pw_node is not None:
        w0 = inits["model.enc.df_conv0.1.convs.0.weight"]
        w1 = inits["model.enc.df_conv0.1.convs.1.weight"]
        w_pw = inits[df_conv0_pw_node.input[1]]
        b_pw_name = df_conv0_pw_node.input[2]

        c_half = w0.shape[0]
        w_block = np.zeros((2 * c_half, 2, w0.shape[2], w0.shape[3]), dtype=np.float32)
        w_block[:c_half, 0] = w0[:, 0]
        w_block[c_half:, 1] = w1[:, 0]
        w_fused = np.einsum("oc,cihw->oihw", w_pw[:, :, 0, 0], w_block).astype(np.float32)
        new_inits.append(numpy_helper.from_array(w_fused, "dusky_nc.df_conv0.weight"))
    else:
        has_df_conv0 = False

    has_df_convp = (
        "model.df_dec.df_convp.1.convs.0.weight" in inits
        and "model.df_dec.df_convp.1.convs.1.weight" in inits
    )
    wp0_shape: tuple[int, ...] = ()
    if has_df_convp:
        wp0 = inits["model.df_dec.df_convp.1.convs.0.weight"]
        wp1 = inits["model.df_dec.df_convp.1.convs.1.weight"]
        wp0_shape = wp0.shape
        wp_fused = np.concatenate([wp0, wp1], axis=0).astype(np.float32)
        new_inits.append(numpy_helper.from_array(wp_fused, "dusky_nc.df_convp.1.weight"))

    for n in m.graph.node:
        if has_df_conv0 and n.name.startswith("/model/enc/df_conv0/df_conv0.1/"):
            continue
        if has_df_conv0 and n.name == "/model/enc/df_conv0/df_conv0.2/Conv":
            new_nodes.append(
                helper.make_node(
                    "Conv",
                    inputs=[
                        "/model/enc/df_conv0_buffer/Transpose_1_output_0",
                        "dusky_nc.df_conv0.weight",
                        b_pw_name,
                    ],
                    outputs=list(n.output),
                    name="/model/enc/df_conv0/FusedConv0",
                    dilations=[1, 1],
                    group=1,
                    kernel_shape=[3, 3],
                    pads=[0, 1, 0, 1],
                    strides=[1, 1],
                )
            )
            continue
        if has_df_convp and n.name.startswith("/model/df_dec/df_convp/df_convp.1/"):
            if n.name == "/model/df_dec/df_convp/df_convp.1/Concat":
                new_nodes.append(
                    helper.make_node(
                        "Conv",
                        inputs=[
                            "/model/df_dec/df_convp_buffer/Transpose_1_output_0",
                            "dusky_nc.df_convp.1.weight",
                        ],
                        outputs=list(n.output),
                        name="/model/df_dec/df_convp/df_convp.1/GroupedConv",
                        dilations=[1, 1],
                        group=2,
                        kernel_shape=list(wp0_shape[2:]),
                        pads=[0, 0, 0, 0],
                        strides=[1, 1],
                    )
                )
            continue
        new_nodes.append(n)

    del m.graph.node[:]
    m.graph.node.extend(new_nodes)
    del m.graph.initializer[:]
    m.graph.initializer.extend(new_inits)
    return m


def _fuse_grouped_linears(model: onnx.ModelProto) -> onnx.ModelProto:
    m = copy.deepcopy(model)
    inits = {i.name: numpy_helper.to_array(i) for i in m.graph.initializer}
    new_inits = list(m.graph.initializer)
    nodes = list(m.graph.node)

    out_producer = {o: idx for idx, n in enumerate(nodes) for o in n.output}
    in_consumers: dict[str, list[int]] = {}
    for idx, n in enumerate(nodes):
        for inp in n.input:
            in_consumers.setdefault(inp, []).append(idx)

    remove_indices: set[int] = set()
    replacements: dict[int, list[onnx.NodeProto]] = {}

    for idx, n in enumerate(nodes):
        if n.op_type != "Split" or len(n.output) < 4:
            continue
        gemm_nodes = []
        valid = True
        for so in n.output:
            cons = in_consumers.get(so, [])
            if len(cons) != 1 or nodes[cons[0]].op_type != "Gemm":
                valid = False
                break
            gn = nodes[cons[0]]
            if gn.input[1] not in inits:
                valid = False
                break
            gemm_nodes.append(gn)
        if not valid:
            continue

        concat_idxs = set()
        for gn in gemm_nodes:
            cons = in_consumers.get(gn.output[0], [])
            if len(cons) != 1 or nodes[cons[0]].op_type != "Concat":
                valid = False
                break
            concat_idxs.add(cons[0])
        if not valid or len(concat_idxs) != 1:
            continue

        c_idx = next(iter(concat_idxs))
        concat_node = nodes[c_idx]
        if list(concat_node.input) != [gn.output[0] for gn in gemm_nodes]:
            continue

        groups = len(gemm_nodes)
        ws = [inits[gn.input[1]] for gn in gemm_nodes]
        bs = [
            inits[gn.input[2]]
            if len(gn.input) > 2 and gn.input[2] in inits
            else np.zeros((ws[0].shape[0],), np.float32)
            for gn in gemm_nodes
        ]
        c_out, c_in = ws[0].shape
        if any(w.shape != (c_out, c_in) for w in ws):
            continue

        x_in = n.input[0]
        y_out = concat_node.output[0]
        tag = f"dusky_nc.gl.{idx}"

        remove_indices.add(idx)
        for gn in gemm_nodes:
            remove_indices.add(out_producer[gn.output[0]])
        remove_indices.add(c_idx)

        w_mm = np.stack([w.T for w in ws], axis=0).astype(np.float32)
        b_mm = np.concatenate(bs, axis=0).astype(np.float32)
        sh_in = np.array([-1, groups, c_in], dtype=np.int64)
        sh_out = np.array([-1, groups * c_out], dtype=np.int64)

        new_inits.extend(
            [
                numpy_helper.from_array(w_mm, f"{tag}.w"),
                numpy_helper.from_array(b_mm, f"{tag}.b"),
                numpy_helper.from_array(sh_in, f"{tag}.sh_in"),
                numpy_helper.from_array(sh_out, f"{tag}.sh_out"),
            ]
        )
        replacements[c_idx] = [
            helper.make_node("Reshape", [x_in, f"{tag}.sh_in"], [f"{tag}.x3"], name=f"{tag}_ReshIn"),
            helper.make_node("Transpose", [f"{tag}.x3"], [f"{tag}.xg"], name=f"{tag}_TrIn", perm=[1, 0, 2]),
            helper.make_node("MatMul", [f"{tag}.xg", f"{tag}.w"], [f"{tag}.yg"], name=f"{tag}_BMM"),
            helper.make_node("Transpose", [f"{tag}.yg"], [f"{tag}.y3"], name=f"{tag}_TrOut", perm=[1, 0, 2]),
            helper.make_node("Reshape", [f"{tag}.y3", f"{tag}.sh_out"], [f"{tag}.y2"], name=f"{tag}_ReshOut"),
            helper.make_node("Add", [f"{tag}.y2", f"{tag}.b"], [y_out], name=f"{tag}_Bias"),
        ]

    new_nodes = []
    for idx, n in enumerate(nodes):
        if idx in replacements:
            new_nodes.extend(replacements[idx])
        elif idx not in remove_indices:
            new_nodes.append(n)

    del m.graph.node[:]
    m.graph.node.extend(new_nodes)
    del m.graph.initializer[:]
    m.graph.initializer.extend(new_inits)
    return m


def _gemms_to_matmul_add(model: onnx.ModelProto) -> tuple[onnx.ModelProto, list[str]]:
    m = copy.deepcopy(model)
    inits = {i.name: numpy_helper.to_array(i) for i in m.graph.initializer}
    new_inits = list(m.graph.initializer)
    new_nodes = []
    mm_names: list[str] = []
    added_w: set[str] = set()

    for idx, n in enumerate(m.graph.node):
        if n.op_type == "Gemm" and len(n.input) >= 2 and n.input[1] in inits:
            attrs = {a.name: helper.get_attribute_value(a) for a in n.attribute}
            w = inits[n.input[1]]
            if attrs.get("transB", 0) == 1:
                w = w.T.copy()
            wt_name = f"dusky_nc.mm_w.{idx}"
            if wt_name not in added_w:
                new_inits.append(numpy_helper.from_array(w.astype(np.float32), wt_name))
                added_w.add(wt_name)
            has_bias = len(n.input) > 2 and bool(n.input[2])
            mm_out = f"dusky_nc.mm_raw.{idx}" if has_bias else n.output[0]
            mm_node_name = f"dusky_nc.mm_{idx}"
            mm_names.append(mm_node_name)
            new_nodes.append(helper.make_node("MatMul", [n.input[0], wt_name], [mm_out], name=mm_node_name))
            if has_bias:
                new_nodes.append(helper.make_node("Add", [mm_out, n.input[2]], [n.output[0]], name=f"dusky_nc.bias_{idx}"))
        else:
            new_nodes.append(n)

    del m.graph.node[:]
    m.graph.node.extend(new_nodes)
    del m.graph.initializer[:]
    m.graph.initializer.extend(new_inits)
    return _prune_dead_nodes_and_initializers(m), mm_names


def _sanitize_graph_names(model: onnx.ModelProto) -> onnx.ModelProto:
    """Canonically rename all internal nodes and tensors to clean dusky_nc.* identifiers."""
    m = copy.deepcopy(model)
    io_names = {v.name for v in m.graph.input} | {v.name for v in m.graph.output}
    tensor_map: dict[str, str] = {}
    t_counter = 0

    def map_tensor(name: str) -> str:
        nonlocal t_counter
        if not name or name in io_names:
            return name
        mapped = tensor_map.get(name)
        if mapped is None:
            mapped = f"dusky_nc.t{t_counter}"
            t_counter += 1
            tensor_map[name] = mapped
        return mapped

    for init in m.graph.initializer:
        init.name = map_tensor(init.name)

    for idx, node in enumerate(m.graph.node):
        node.name = f"dusky_nc.op{idx}"
        for i, inp in enumerate(node.input):
            node.input[i] = map_tensor(inp)
        for i, out in enumerate(node.output):
            node.output[i] = map_tensor(out)

    del m.graph.value_info[:]
    m.graph.name = MODEL_PROFILE
    m.producer_name = "dusky-audio-studio"
    m.producer_version = "1.0"
    m.doc_string = "Dusky Noise Cancellation 48 kHz streaming model"
    return m


def _validate_and_extract_meta(model: onnx.ModelProto) -> dict[str, str]:
    in_names = [v.name for v in model.graph.input]
    out_names = [v.name for v in model.graph.output]
    if set(in_names) != {"spec", "state_in"} or len(in_names) != 2:
        raise SystemExit(f"Unexpected ONNX graph inputs: {in_names}")
    if set(out_names) != {"spec_e", "state_out"} or len(out_names) != 2:
        raise SystemExit(f"Unexpected ONNX graph outputs: {out_names}")

    raw_meta = {p.key: p.value for p in model.metadata_props}

    def req_int(key: str, expected: int | None = None) -> int:
        val = raw_meta.get(key)
        if val is None:
            raise SystemExit(f"Missing required metadata key '{key}'")
        parsed = int(val)
        if expected is not None and parsed != expected:
            raise SystemExit(f"Metadata '{key}' mismatch: expected {expected}, got {parsed}")
        return parsed

    req_int("sample_rate", EXPECTED_SAMPLE_RATE)
    req_int("n_fft", EXPECTED_N_FFT)
    req_int("hop_length", EXPECTED_HOP_LENGTH)
    req_int("window_length", EXPECTED_WINDOW_LENGTH)
    req_int("freq_bins", EXPECTED_FREQ_BINS)

    win_type = raw_meta.get("window_type")
    if win_type != EXPECTED_WINDOW_TYPE:
        raise SystemExit(f"Metadata 'window_type' mismatch: expected {EXPECTED_WINDOW_TYPE!r}, got {win_type!r}")

    state_size = req_int("state_size")
    erb_size = req_int("erb_norm_state_size")
    spec_size = req_int("spec_norm_state_size")
    if state_size <= 0 or erb_size + spec_size > state_size:
        raise SystemExit(f"Invalid state metadata: state_size={state_size}, erb={erb_size}, spec={spec_size}")

    for field, expected_len in (("erb_norm_init", erb_size), ("spec_norm_init", spec_size)):
        raw = raw_meta.get(field)
        if raw is None:
            raise SystemExit(f"Missing required metadata key '{field}'")
        vals = [float(tok.strip()) for tok in raw.split(",") if tok.strip()]
        if len(vals) != expected_len or not all(math.isfinite(v) for v in vals):
            raise SystemExit(f"Invalid float array in metadata '{field}' (got {len(vals)}, expected {expected_len})")

    clean_meta = {k: raw_meta[k] for k in ALLOWED_META_KEYS if k in raw_meta}
    clean_meta["profile"] = MODEL_PROFILE
    return clean_meta


def _synthetic_speech_probe_48k(n_frames: int = 400) -> tuple[np.ndarray, np.ndarray]:
    """Deterministic noisy voiced speech bursts so model normalizers stay in steady state."""
    rng = np.random.default_rng(20260401)
    n_samples = n_frames * EXPECTED_HOP_LENGTH
    t = np.arange(n_samples, dtype=np.float64) / float(EXPECTED_SAMPLE_RATE)

    # Well-spaced aperiodic speech bursts with smooth 3-frame cosine onset/offset ramps
    env_frames = np.zeros(n_frames, dtype=np.float64)
    pos = 85
    while pos < n_frames - 30:
        burst_len = int(rng.integers(14, 25))
        pause_len = int(rng.integers(22, 36))
        amp = float(rng.uniform(0.55, 0.95))
        end = min(n_frames - 15, pos + burst_len)
        seg = end - pos
        if seg >= 8:
            ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(1, 4, dtype=np.float64) / 4.0)
            env_frames[pos:end] = amp
            env_frames[pos : pos + 3] *= ramp
            env_frames[end - 3 : end] *= ramp[::-1]
        pos = end + pause_len

    env = np.repeat(env_frames, EXPECTED_HOP_LENGTH)
    f0 = 155.0 + 35.0 * np.sin(2.0 * np.pi * 1.1 * t) + 12.0 * np.sin(2.0 * np.pi * 2.7 * t)
    phase = 2.0 * np.pi * np.cumsum(f0) / float(EXPECTED_SAMPLE_RATE)
    voice = np.zeros(n_samples, dtype=np.float64)
    for k in range(1, 20):
        voice += (1.0 / (k**0.8)) * np.sin(k * phase + 0.17 * k)
    voice /= np.max(np.abs(voice)) + 1e-9

    clean_speech = (0.35 * voice * env).astype(np.float32)
    noise = rng.normal(0.0, 0.012, size=n_samples).astype(np.float32)
    noisy = np.clip(clean_speech + noise, -0.99, 0.99).astype(np.float32)
    return noisy, clean_speech


def measure_streaming_delay(model_path: Path, meta: dict[str, str]) -> tuple[int, float]:
    """Run the exact 48 kHz Vorbis STFT -> ORT -> iSTFT/OLA loop and measure integer frame delay."""
    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    so.inter_op_num_threads = 1
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(model_path), so, providers=["CPUExecutionProvider"])

    state_size = int(meta["state_size"])
    erb_init = np.array([float(x) for x in meta["erb_norm_init"].split(",") if x.strip()], dtype=np.float32)
    spec_init = np.array([float(x) for x in meta["spec_norm_init"].split(",") if x.strip()], dtype=np.float32)

    state = np.zeros((state_size,), dtype=np.float32)
    state[: len(erb_init)] = erb_init
    state[len(erb_init) : len(erb_init) + len(spec_init)] = spec_init

    win = make_vorbis_window(EXPECTED_N_FFT)
    n_frames = 400
    x, clean_ref = _synthetic_speech_probe_48k(n_frames)
    y = np.zeros_like(x)

    stft_tail = np.zeros(EXPECTED_HOP_LENGTH, dtype=np.float32)
    ola_tail = np.zeros(EXPECTED_HOP_LENGTH, dtype=np.float32)

    for idx in range(n_frames):
        pcm = x[idx * EXPECTED_HOP_LENGTH : (idx + 1) * EXPECTED_HOP_LENGTH]
        td_in = np.concatenate([stft_tail, pcm]) * win
        stft_tail = pcm

        fd = np.fft.rfft(td_in, n=EXPECTED_N_FFT)
        spec = np.empty((1, 1, EXPECTED_FREQ_BINS, 2), dtype=np.float32)
        spec[0, 0, :, 0] = fd.real.astype(np.float32)
        spec[0, 0, :, 1] = fd.imag.astype(np.float32)

        spec_e, state = sess.run(["spec_e", "state_out"], {"spec": spec, "state_in": state})
        if not np.all(np.isfinite(spec_e)) or not np.all(np.isfinite(state)):
            raise SystemExit("Model produced non-finite values during streaming delay verification")

        ce = spec_e[0, 0, :, 0] + 1j * spec_e[0, 0, :, 1]
        td_out = np.fft.irfft(ce, n=EXPECTED_N_FFT).astype(np.float32) * win
        y[idx * EXPECTED_HOP_LENGTH : (idx + 1) * EXPECTED_HOP_LENGTH] = td_out[:EXPECTED_HOP_LENGTH] + ola_tail
        ola_tail = td_out[EXPECTED_HOP_LENGTH:]

    # Compare 10 ms frame RMS envelopes after 80-frame normalizer warmup across lags 0..12
    ref_env = np.sqrt(np.mean(clean_ref.reshape(n_frames, EXPECTED_HOP_LENGTH) ** 2, axis=1))
    out_env = np.sqrt(np.mean(y.reshape(n_frames, EXPECTED_HOP_LENGTH) ** 2, axis=1))

    warmup = 80
    max_lag = 12
    best_lag = -1
    best_corr = -1.0
    second_corr = -1.0

    ref = ref_env[warmup : n_frames - max_lag]
    ref_z = ref - np.mean(ref)
    ref_norm = float(np.linalg.norm(ref_z))
    if ref_norm < 1e-9:
        raise SystemExit("Probe signal energy unexpectedly zero")

    for lag in range(0, max_lag + 1):
        cand = out_env[warmup + lag : n_frames - max_lag + lag]
        cand_z = cand - np.mean(cand)
        denom = ref_norm * float(np.linalg.norm(cand_z))
        corr = float(np.dot(ref_z, cand_z) / denom) if denom > 1e-12 else 0.0
        if corr > best_corr:
            second_corr = best_corr
            best_corr = corr
            best_lag = lag
        elif corr > second_corr:
            second_corr = corr

    if best_lag < 1 or best_lag > max_lag or best_corr < 0.80 or (best_corr - second_corr) < 0.03:
        raise SystemExit(
            f"Streaming delay verification failed: best_lag={best_lag} frames, "
            f"corr={best_corr:.4f}, second={second_corr:.4f}"
        )

    return best_lag, best_corr


def optimize_model(src_path: Path, dst_path: Path, quantize_qint8: bool) -> onnx.ModelProto:
    from onnxruntime.quantization import QuantType, quantize_dynamic

    orig = onnx.load(str(src_path))
    m = _fuse_split_convs(orig)
    m = _fuse_grouped_linears(m)

    if not quantize_qint8:
        m = _prune_dead_nodes_and_initializers(m)
        del m.metadata_props[:]
        m.metadata_props.extend(orig.metadata_props)
        return m

    m_mm, mm_names = _gemms_to_matmul_add(m)
    with tempfile.TemporaryDirectory(prefix="dusky_nc_opt_") as tmpdir:
        tmp_fp32 = Path(tmpdir) / "fp32.onnx"
        tmp_q8 = Path(tmpdir) / "qint8.onnx"
        onnx.save(m_mm, str(tmp_fp32))
        quantize_dynamic(
            str(tmp_fp32),
            str(tmp_q8),
            op_types_to_quantize=["MatMul"],
            nodes_to_quantize=mm_names,
            per_channel=True,
            weight_type=QuantType.QInt8,
        )
        qm = onnx.load(str(tmp_q8))
        del qm.metadata_props[:]
        qm.metadata_props.extend(orig.metadata_props)
        return qm


def finalize_and_write(model: onnx.ModelProto, output_path: Path) -> None:
    clean_meta = _validate_and_extract_meta(model)
    sanitized = _sanitize_graph_names(model)

    with tempfile.TemporaryDirectory(prefix="dusky_nc_verify_") as tmpdir:
        probe_path = Path(tmpdir) / MODEL_FILENAME
        del sanitized.metadata_props[:]
        for k, v in clean_meta.items():
            prop = sanitized.metadata_props.add()
            prop.key = k
            prop.value = v
        onnx.save(sanitized, str(probe_path))

        delay_frames, peak_corr = measure_streaming_delay(probe_path, clean_meta)
        clean_meta["dusky_delay_frames"] = str(delay_frames)

        del sanitized.metadata_props[:]
        for k, v in clean_meta.items():
            prop = sanitized.metadata_props.add()
            prop.key = k
            prop.value = v

        final_tmp = Path(tmpdir) / f"{MODEL_FILENAME}.final"
        onnx.save(sanitized, str(final_tmp))
        onnx.checker.check_model(str(final_tmp))

        output_path.parent.mkdir(parents=True, exist_ok=True)
        staged = output_path.with_suffix(".onnx.tmp")
        try:
            shutil.copy2(final_tmp, staged)
            staged.replace(output_path)
        finally:
            staged.unlink(missing_ok=True)

    size_mb = output_path.stat().st_size / (1024 * 1024)
    digest = sha256_file(output_path)
    print(f"Exported: {output_path} ({size_mb:.2f} MB)")
    print(f"Profile:  {MODEL_PROFILE}")
    print(f"Delay:    {delay_frames} frames (envelope corr={peak_corr:.4f})")
    print(f"SHA-256:  {digest}")


def main() -> int:
    helper_dir = Path(__file__).resolve().parent.parent
    default_out = helper_dir / "models" / MODEL_FILENAME

    parser = argparse.ArgumentParser(
        description="Optimize or sanitize/retag a 48 kHz ONNX model for Dusky Noise Cancellation."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--optimize",
        type=Path,
        metavar="RAW_ONNX",
        help="Graph-fuse and selectively QInt8-quantize a raw 48 kHz FP32 ONNX model.",
    )
    mode.add_argument(
        "--retag",
        type=Path,
        metavar="OPT_ONNX",
        help="Sanitize graph/metadata names and measure/stamp streaming delay on an existing optimized ONNX model.",
    )
    parser.add_argument(
        "--fp32",
        action="store_true",
        help="With --optimize, keep FP32 weights instead of selective per-channel QInt8 quantization.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=default_out,
        help=f"Destination ONNX path (default: {default_out}).",
    )
    args = parser.parse_args()

    if args.optimize is not None:
        src = args.optimize.expanduser().resolve()
        if not src.is_file():
            raise SystemExit(f"Input model not found: {src}")
        model = optimize_model(src, args.output, quantize_qint8=not args.fp32)
    else:
        src = args.retag.expanduser().resolve()
        if not src.is_file():
            raise SystemExit(f"Input model not found: {src}")
        model = onnx.load(str(src))

    finalize_and_write(model, args.output.expanduser().resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
