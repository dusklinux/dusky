/* Dusky Audio Studio: 48 kHz Dusky Noise Cancellation engine.
 *
 * Runs single-frame 48 kHz neural speech enhancement on a dedicated SCHED_OTHER
 * worker thread using FFTW3f 960-point real STFT/iSTFT with Vorbis windowing,
 * preallocated ping-pong ONNX Runtime OrtValues, dynamic ONNX model metadata,
 * 32-slot lock-free SPSC queues, early generation cancellation, and blocking
 * eventfd idle sleep (zero idle CPU wakeups).
 */

#define _GNU_SOURCE
#include <errno.h>
#include <limits.h>
#include <locale.h>
#include <math.h>
#include <poll.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <unistd.h>

#include <fftw3.h>
#include <onnxruntime_c_api.h>

#include "dusky_nc.h"

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define DUSKY_NC_SAMPLE_RATE 48000
#define DUSKY_NC_N_FFT 960
#define DUSKY_NC_HOP_LENGTH DUSKY_NC_FRAME_SAMPLES
#define DUSKY_NC_FREQ_BINS (DUSKY_NC_N_FFT / 2 + 1)
#define DUSKY_NC_SPEC_FLOATS (DUSKY_NC_FREQ_BINS * 2)
#define DUSKY_NC_SPEC_OUT_SCALE (1.0f / (float)DUSKY_NC_N_FFT)
#define DUSKY_NC_MAX_STATE_SIZE (4u * 1024u * 1024u)
#define DUSKY_NC_MAX_TENSOR_RANK 8

#define DUSKY_NC_QUEUE_CAP 32u
#define DUSKY_NC_QUEUE_MASK (DUSKY_NC_QUEUE_CAP - 1u)
#define DUSKY_NC_OUTPUT_MAX_ABS 16.0f

#define DUSKY_NC_MODEL_FILENAME "dusky_nc_48k.onnx"
#define DUSKY_NC_SUBPATH_DATA "dusky-audio-studio/models/" DUSKY_NC_MODEL_FILENAME
#define DUSKY_NC_TENSOR_SPEC_IN "spec"
#define DUSKY_NC_TENSOR_STATE_IN "state_in"
#define DUSKY_NC_TENSOR_SPEC_OUT "spec_e"
#define DUSKY_NC_TENSOR_STATE_OUT "state_out"

static_assert(DUSKY_NC_HOP_LENGTH == 480, "Dusky NC hop length must be 480");
static_assert(DUSKY_NC_N_FFT == 960, "Dusky NC FFT length must be 960");
static_assert(DUSKY_NC_FREQ_BINS == 481, "Dusky NC frequency bins must be 481");
static_assert(sizeof(fftwf_complex) == 2 * sizeof(float),
              "fftwf_complex layout must match contiguous float[2]");

struct nc_biquad {
    float b0, b1, b2, a1, a2;
    float z1, z2;
};

struct nc_job {
    uint64_t seq;
    uint32_t gen;
    uint32_t valid;
    float pcm[DUSKY_NC_HOP_LENGTH];
};

struct nc_spsc {
    struct nc_job slots[DUSKY_NC_QUEUE_CAP];
    _Atomic uint32_t head;
    _Atomic uint32_t tail;
};

struct nc_stream_ctx {
    float stft_tail[DUSKY_NC_HOP_LENGTH];
    float ola_tail[DUSKY_NC_HOP_LENGTH];
    float *fft_td;
    fftwf_complex *spec_in;
    fftwf_complex *spec_out;
    float *state_buf[2];
    OrtValue *spec_in_val;
    OrtValue *spec_out_val;
    OrtValue *state_in_val[2];
    OrtValue *state_out_val[2];
    struct nc_biquad post_hpf;
    int state_idx;
    uint32_t active_gen;
    bool has_active_gen;
    bool force_reset;
};

struct nc_engine {
    const OrtApi *ort;
    OrtEnv *env;
    OrtSessionOptions *opts;
    OrtSession *session;
    OrtMemoryInfo *mem_info;
    fftwf_plan fft_fwd;
    fftwf_plan fft_inv;
    float vorbis_win[DUSKY_NC_N_FFT];
    float *state_init;
    size_t state_size;
    struct nc_stream_ctx mic;
    struct nc_spsc mic_in_q;
    struct nc_spsc mic_out_q;
    int wake_efd;
    pthread_t worker;
    bool worker_started;
    _Atomic int available;
    _Atomic int delay_frames;
    _Atomic int stop_flag;
    _Atomic int worker_sleeping;
    _Atomic uint32_t latest_gen;
};

static struct nc_engine g_nc = {
    .wake_efd = -1,
    .delay_frames = DUSKY_NC_DEFAULT_DELAY_FRAMES,
};

static void ORT_API_CALL nc_ort_logger(
    void *param,
    OrtLoggingLevel severity,
    const char *category,
    const char *logid,
    const char *code_location,
    const char *message)
{
    (void)param;
    const char *sev = (severity == ORT_LOGGING_LEVEL_VERBOSE) ? "V"
                    : (severity == ORT_LOGGING_LEVEL_INFO)    ? "I"
                    : (severity == ORT_LOGGING_LEVEL_WARNING) ? "W"
                    : (severity == ORT_LOGGING_LEVEL_ERROR)   ? "E"
                                                              : "F";
    fprintf(stderr, "[dusky-nc-ort][%s][%s:%s] %s (%s)\n",
            sev,
            logid ? logid : "dusky-nc",
            category ? category : "",
            message ? message : "",
            code_location ? code_location : "");
}

static bool ort_check(const OrtApi *ort, OrtStatus *st, const char *what)
{
    if (!st)
        return true;
    const char *msg = ort->GetErrorMessage(st);
    fprintf(stderr, "[dusky-nc] %s failed: %s\n", what, msg ? msg : "unknown error");
    ort->ReleaseStatus(st);
    return false;
}

static void nc_hpf_design(struct nc_biquad *bq, float fs, float f0, float q)
{
    float w0 = 2.0f * (float)M_PI * f0 / fs;
    float cw = cosf(w0);
    float sw = sinf(w0);
    float alpha = sw / (2.0f * q);

    float b0 = (1.0f + cw) * 0.5f;
    float b1 = -(1.0f + cw);
    float b2 = (1.0f + cw) * 0.5f;
    float a0 = 1.0f + alpha;
    float a1 = -2.0f * cw;
    float a2 = 1.0f - alpha;

    bq->b0 = b0 / a0;
    bq->b1 = b1 / a0;
    bq->b2 = b2 / a0;
    bq->a1 = a1 / a0;
    bq->a2 = a2 / a0;
    bq->z1 = 0.0f;
    bq->z2 = 0.0f;
}

static inline float nc_biquad_tick(struct nc_biquad *bq, float x)
{
    float y = bq->b0 * x + bq->z1;
    bq->z1 = bq->b1 * x - bq->a1 * y + bq->z2;
    bq->z2 = bq->b2 * x - bq->a2 * y;
    return y;
}

static inline bool spsc_push_seq_cst(struct nc_spsc *q, const struct nc_job *job)
{
    uint32_t head = atomic_load_explicit(&q->head, memory_order_relaxed);
    uint32_t tail = atomic_load_explicit(&q->tail, memory_order_acquire);
    if ((head - tail) >= DUSKY_NC_QUEUE_CAP)
        return false;
    q->slots[head & DUSKY_NC_QUEUE_MASK] = *job;
    atomic_store_explicit(&q->head, head + 1u, memory_order_seq_cst);
    return true;
}

static inline bool spsc_push_release(struct nc_spsc *q, const struct nc_job *job)
{
    uint32_t head = atomic_load_explicit(&q->head, memory_order_relaxed);
    uint32_t tail = atomic_load_explicit(&q->tail, memory_order_acquire);
    if ((head - tail) >= DUSKY_NC_QUEUE_CAP)
        return false;
    q->slots[head & DUSKY_NC_QUEUE_MASK] = *job;
    atomic_store_explicit(&q->head, head + 1u, memory_order_release);
    return true;
}

static inline bool spsc_pop(struct nc_spsc *q, struct nc_job *out)
{
    uint32_t tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
    uint32_t head = atomic_load_explicit(&q->head, memory_order_acquire);
    if (tail == head)
        return false;
    *out = q->slots[tail & DUSKY_NC_QUEUE_MASK];
    atomic_store_explicit(&q->tail, tail + 1u, memory_order_release);
    return true;
}

static inline bool spsc_empty_seq_cst(const struct nc_spsc *q)
{
    uint32_t tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
    uint32_t head = atomic_load_explicit(&q->head, memory_order_seq_cst);
    return tail == head;
}

static bool path_is_readable(const char *path)
{
    return path && path[0] != '\0' && access(path, R_OK) == 0;
}

static bool try_format_path(char *out, size_t out_cap, const char *dir, const char *suffix)
{
    if (!dir || dir[0] == '\0')
        return false;
    size_t dlen = strlen(dir);
    while (dlen > 1 && dir[dlen - 1] == '/')
        dlen--;
    int n = snprintf(out, out_cap, "%.*s/%s", (int)dlen, dir, suffix);
    if (n <= 0 || (size_t)n >= out_cap)
        return false;
    return path_is_readable(out);
}

static bool resolve_model_path(char *out, size_t out_cap)
{
    const char *env_model = getenv("DUSKY_NC_MODEL");
    if (env_model && env_model[0] != '\0') {
        int n = snprintf(out, out_cap, "%s", env_model);
        if (n > 0 && (size_t)n < out_cap && path_is_readable(out))
            return true;
        fprintf(stderr, "[dusky-nc] DUSKY_NC_MODEL not readable: '%s'\n", env_model);
        return false;
    }

    char exe_buf[PATH_MAX];
    ssize_t len = readlink("/proc/self/exe", exe_buf, sizeof(exe_buf) - 1);
    if (len > 0) {
        exe_buf[len] = '\0';
        char *slash = strrchr(exe_buf, '/');
        if (slash) {
            *slash = '\0';
            if (try_format_path(out, out_cap, exe_buf, "models/" DUSKY_NC_MODEL_FILENAME))
                return true;
            if (try_format_path(out, out_cap, exe_buf, "../share/" DUSKY_NC_SUBPATH_DATA))
                return true;
        }
    }

    const char *xdg_dirs = getenv("XDG_DATA_DIRS");
    if (!xdg_dirs || xdg_dirs[0] == '\0')
        xdg_dirs = "/usr/local/share:/usr/share";
    const char *p = xdg_dirs;
    while (*p != '\0') {
        const char *colon = strchr(p, ':');
        size_t seg_len = colon ? (size_t)(colon - p) : strlen(p);
        if (seg_len > 0 && seg_len < PATH_MAX) {
            char dir_buf[PATH_MAX];
            memcpy(dir_buf, p, seg_len);
            dir_buf[seg_len] = '\0';
            if (try_format_path(out, out_cap, dir_buf, DUSKY_NC_SUBPATH_DATA))
                return true;
        }
        if (!colon)
            break;
        p = colon + 1;
    }

    const char *xdg_home = getenv("XDG_DATA_HOME");
    if (xdg_home && xdg_home[0] != '\0') {
        if (try_format_path(out, out_cap, xdg_home, DUSKY_NC_SUBPATH_DATA))
            return true;
    } else {
        const char *home = getenv("HOME");
        if (home && home[0] != '\0') {
            if (try_format_path(out, out_cap, home, ".local/share/" DUSKY_NC_SUBPATH_DATA))
                return true;
        }
    }

    return false;
}

static void build_vorbis_window(float win[DUSKY_NC_N_FFT])
{
    for (int i = 0; i < DUSKY_NC_N_FFT; i++) {
        double s = sin(M_PI * ((double)i + 0.5) / (double)DUSKY_NC_N_FFT);
        win[i] = (float)sin(0.5 * M_PI * s * s);
    }
}

static void nc_stream_reset(struct nc_stream_ctx *ctx)
{
    memset(ctx->stft_tail, 0, sizeof(ctx->stft_tail));
    memset(ctx->ola_tail, 0, sizeof(ctx->ola_tail));
    ctx->post_hpf.z1 = 0.0f;
    ctx->post_hpf.z2 = 0.0f;
    ctx->state_idx = 0;
    if (ctx->state_buf[0] && g_nc.state_init && g_nc.state_size > 0) {
        memcpy(ctx->state_buf[0], g_nc.state_init, g_nc.state_size * sizeof(float));
        memset(ctx->state_buf[1], 0, g_nc.state_size * sizeof(float));
    }
    ctx->force_reset = false;
}

static bool validate_session_io(const OrtApi *ort, const OrtSession *session)
{
    size_t n_in = 0, n_out = 0;
    if (!ort_check(ort, ort->SessionGetInputCount(session, &n_in), "SessionGetInputCount"))
        return false;
    if (!ort_check(ort, ort->SessionGetOutputCount(session, &n_out), "SessionGetOutputCount"))
        return false;
    if (n_in != 2 || n_out != 2) {
        fprintf(stderr, "[dusky-nc] unexpected model I/O count: in=%zu out=%zu (expected 2/2)\n",
                n_in, n_out);
        return false;
    }

    OrtAllocator *alloc = NULL;
    if (!ort_check(ort, ort->GetAllocatorWithDefaultOptions(&alloc), "GetAllocatorWithDefaultOptions"))
        return false;

    bool has_spec_in = false, has_state_in = false;
    bool has_spec_out = false, has_state_out = false;

    for (size_t i = 0; i < n_in; i++) {
        char *name = NULL;
        if (!ort_check(ort, ort->SessionGetInputName(session, i, alloc, &name), "SessionGetInputName"))
            return false;
        if (strcmp(name, DUSKY_NC_TENSOR_SPEC_IN) == 0)
            has_spec_in = true;
        else if (strcmp(name, DUSKY_NC_TENSOR_STATE_IN) == 0)
            has_state_in = true;
        ort_check(ort, ort->AllocatorFree(alloc, name), "AllocatorFree");
    }

    for (size_t i = 0; i < n_out; i++) {
        char *name = NULL;
        if (!ort_check(ort, ort->SessionGetOutputName(session, i, alloc, &name), "SessionGetOutputName"))
            return false;
        if (strcmp(name, DUSKY_NC_TENSOR_SPEC_OUT) == 0)
            has_spec_out = true;
        else if (strcmp(name, DUSKY_NC_TENSOR_STATE_OUT) == 0)
            has_state_out = true;
        ort_check(ort, ort->AllocatorFree(alloc, name), "AllocatorFree");
    }

    if (!has_spec_in || !has_state_in || !has_spec_out || !has_state_out) {
        fprintf(stderr, "[dusky-nc] model tensor names do not match expected 48 kHz interface\n");
        return false;
    }
    return true;
}

static bool meta_lookup_long(const OrtApi *ort,
                             const OrtModelMetadata *meta,
                             OrtAllocator *alloc,
                             const char *key,
                             bool required,
                             long *out_val)
{
    char *raw = NULL;
    if (!ort_check(ort,
                   ort->ModelMetadataLookupCustomMetadataMap(meta, alloc, key, &raw),
                   "ModelMetadataLookupCustomMetadataMap")) {
        return false;
    }
    if (!raw) {
        if (required)
            fprintf(stderr, "[dusky-nc] model metadata missing required key '%s'\n", key);
        return !required;
    }

    errno = 0;
    char *end = NULL;
    long v = strtol(raw, &end, 10);
    bool ok = (errno == 0 && end != raw);
    if (ok) {
        while (*end == ' ' || *end == '\t' || *end == '\r' || *end == '\n')
            end++;
        ok = (*end == '\0');
    }
    if (!ok)
        fprintf(stderr, "[dusky-nc] invalid integer metadata '%s' = '%s'\n", key, raw);
    else
        *out_val = v;

    ort_check(ort, ort->AllocatorFree(alloc, raw), "AllocatorFree");
    return ok;
}

static bool parse_float_csv_c_locale(const char *raw,
                                     size_t expected_count,
                                     float *dst,
                                     locale_t c_loc,
                                     const char *label)
{
    const char *p = raw;
    size_t count = 0;

    while (*p != '\0') {
        while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n' || *p == ',')
            p++;
        if (*p == '\0')
            break;
        if (count >= expected_count) {
            fprintf(stderr, "[dusky-nc] metadata '%s' has more than %zu entries\n",
                    label, expected_count);
            return false;
        }
        errno = 0;
        char *end = NULL;
        float val = strtof_l(p, &end, c_loc);
        if (end == p || !isfinite(val)) {
            fprintf(stderr, "[dusky-nc] invalid float in metadata '%s' at index %zu\n",
                    label, count);
            return false;
        }
        dst[count++] = val;
        p = end;
        while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')
            p++;
        if (*p == ',')
            p++;
        else if (*p != '\0') {
            fprintf(stderr, "[dusky-nc] unexpected separator in metadata '%s' at index %zu\n",
                    label, count);
            return false;
        }
    }

    if (count != expected_count) {
        fprintf(stderr, "[dusky-nc] metadata '%s' count mismatch: got %zu, expected %zu\n",
                label, count, expected_count);
        return false;
    }
    return true;
}

static bool load_model_metadata(const OrtApi *ort, const OrtSession *session)
{
    OrtModelMetadata *meta = NULL;
    OrtAllocator *alloc = NULL;
    locale_t c_loc = (locale_t)0;
    char *erb_raw = NULL;
    char *spec_raw = NULL;
    bool ok = false;

    if (!ort_check(ort, ort->SessionGetModelMetadata(session, &meta), "SessionGetModelMetadata"))
        goto done;
    if (!ort_check(ort, ort->GetAllocatorWithDefaultOptions(&alloc), "GetAllocatorWithDefaultOptions"))
        goto done;

    long sr = 0, n_fft = 0, hop = 0, freq_bins = 0;
    long state_size = 0, erb_size = 0, spec_size = 0;
    long delay = DUSKY_NC_DEFAULT_DELAY_FRAMES;

    if (!meta_lookup_long(ort, meta, alloc, "sample_rate", true, &sr) ||
        !meta_lookup_long(ort, meta, alloc, "n_fft", true, &n_fft) ||
        !meta_lookup_long(ort, meta, alloc, "hop_length", true, &hop) ||
        !meta_lookup_long(ort, meta, alloc, "freq_bins", true, &freq_bins) ||
        !meta_lookup_long(ort, meta, alloc, "state_size", true, &state_size) ||
        !meta_lookup_long(ort, meta, alloc, "erb_norm_state_size", true, &erb_size) ||
        !meta_lookup_long(ort, meta, alloc, "spec_norm_state_size", true, &spec_size) ||
        !meta_lookup_long(ort, meta, alloc, "dusky_delay_frames", false, &delay)) {
        goto done;
    }

    if (sr != DUSKY_NC_SAMPLE_RATE || n_fft != DUSKY_NC_N_FFT ||
        hop != DUSKY_NC_HOP_LENGTH || freq_bins != DUSKY_NC_FREQ_BINS) {
        fprintf(stderr,
                "[dusky-nc] unsupported model geometry: sr=%ld n_fft=%ld hop=%ld bins=%ld\n",
                sr, n_fft, hop, freq_bins);
        goto done;
    }

    if (state_size <= 0 || (unsigned long)state_size > DUSKY_NC_MAX_STATE_SIZE ||
        erb_size < 0 || spec_size < 0 || (erb_size + spec_size) > state_size) {
        fprintf(stderr,
                "[dusky-nc] invalid state metadata: state=%ld erb=%ld spec=%ld\n",
                state_size, erb_size, spec_size);
        goto done;
    }

    if (delay < 1 || delay > DUSKY_NC_MAX_DELAY_FRAMES) {
        fprintf(stderr, "[dusky-nc] invalid dusky_delay_frames=%ld (allowed 1..%d)\n",
                delay, DUSKY_NC_MAX_DELAY_FRAMES);
        goto done;
    }

    g_nc.state_size = (size_t)state_size;
    g_nc.state_init = calloc(g_nc.state_size, sizeof(float));
    if (!g_nc.state_init) {
        fprintf(stderr, "[dusky-nc] out of memory allocating state_init (%zu floats)\n",
                g_nc.state_size);
        goto done;
    }

    c_loc = newlocale(LC_NUMERIC_MASK, "C", (locale_t)0);
    if (c_loc == (locale_t)0) {
        fprintf(stderr, "[dusky-nc] newlocale(C) failed\n");
        goto done;
    }

    if (erb_size > 0) {
        if (!ort_check(ort,
                       ort->ModelMetadataLookupCustomMetadataMap(
                           meta, alloc, "erb_norm_init", &erb_raw),
                       "ModelMetadataLookupCustomMetadataMap(erb_norm_init)") ||
            !erb_raw) {
            fprintf(stderr, "[dusky-nc] model metadata missing 'erb_norm_init'\n");
            goto done;
        }
        if (!parse_float_csv_c_locale(erb_raw, (size_t)erb_size, g_nc.state_init,
                                      c_loc, "erb_norm_init")) {
            goto done;
        }
    }

    if (spec_size > 0) {
        if (!ort_check(ort,
                       ort->ModelMetadataLookupCustomMetadataMap(
                           meta, alloc, "spec_norm_init", &spec_raw),
                       "ModelMetadataLookupCustomMetadataMap(spec_norm_init)") ||
            !spec_raw) {
            fprintf(stderr, "[dusky-nc] model metadata missing 'spec_norm_init'\n");
            goto done;
        }
        if (!parse_float_csv_c_locale(spec_raw, (size_t)spec_size,
                                      g_nc.state_init + (size_t)erb_size,
                                      c_loc, "spec_norm_init")) {
            goto done;
        }
    }

    atomic_store_explicit(&g_nc.delay_frames, (int)delay, memory_order_relaxed);
    ok = true;

done:
    if (erb_raw && alloc)
        ort_check(ort, ort->AllocatorFree(alloc, erb_raw), "AllocatorFree(erb_norm_init)");
    if (spec_raw && alloc)
        ort_check(ort, ort->AllocatorFree(alloc, spec_raw), "AllocatorFree(spec_norm_init)");
    if (c_loc != (locale_t)0)
        freelocale(c_loc);
    if (meta)
        ort->ReleaseModelMetadata(meta);
    return ok;
}

static bool extract_output_shape(const OrtApi *ort,
                                 const OrtValue *val,
                                 size_t expected_elems,
                                 int64_t dims_out[DUSKY_NC_MAX_TENSOR_RANK],
                                 size_t *ndim_out,
                                 const char *label)
{
    OrtTensorTypeAndShapeInfo *info = NULL;
    if (!ort_check(ort, ort->GetTensorTypeAndShape(val, &info), "GetTensorTypeAndShape"))
        return false;

    ONNXTensorElementDataType elem_type = ONNX_TENSOR_ELEMENT_DATA_TYPE_UNDEFINED;
    size_t count = 0;
    size_t ndim = 0;
    bool ok = ort_check(ort, ort->GetTensorElementType(info, &elem_type), "GetTensorElementType") &&
              ort_check(ort, ort->GetTensorShapeElementCount(info, &count), "GetTensorShapeElementCount") &&
              ort_check(ort, ort->GetDimensionsCount(info, &ndim), "GetDimensionsCount");

    if (ok && (elem_type != ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT ||
               count != expected_elems ||
               ndim == 0 || ndim > DUSKY_NC_MAX_TENSOR_RANK)) {
        fprintf(stderr,
                "[dusky-nc] output '%s' type/shape mismatch (type=%d, count=%zu, ndim=%zu)\n",
                label, (int)elem_type, count, ndim);
        ok = false;
    }

    if (ok) {
        ok = ort_check(ort, ort->GetDimensions(info, dims_out, ndim), "GetDimensions");
        if (ok) {
            for (size_t i = 0; i < ndim; i++) {
                if (dims_out[i] <= 0) {
                    fprintf(stderr, "[dusky-nc] output '%s' has non-positive dim[%zu]=%lld\n",
                            label, i, (long long)dims_out[i]);
                    ok = false;
                    break;
                }
            }
        }
    }

    ort->ReleaseTensorTypeAndShapeInfo(info);
    if (ok)
        *ndim_out = ndim;
    return ok;
}

static bool nc_process_frame(struct nc_stream_ctx *ctx,
                             const float pcm[DUSKY_NC_HOP_LENGTH],
                             float out_pcm[DUSKY_NC_HOP_LENGTH])
{
    static const char *const in_names[2] = {DUSKY_NC_TENSOR_SPEC_IN, DUSKY_NC_TENSOR_STATE_IN};
    static const char *const out_names[2] = {DUSKY_NC_TENSOR_SPEC_OUT, DUSKY_NC_TENSOR_STATE_OUT};

    for (int i = 0; i < DUSKY_NC_HOP_LENGTH; i++) {
        ctx->fft_td[i] = ctx->stft_tail[i] * g_nc.vorbis_win[i];
        ctx->fft_td[DUSKY_NC_HOP_LENGTH + i] = pcm[i] * g_nc.vorbis_win[DUSKY_NC_HOP_LENGTH + i];
    }
    memcpy(ctx->stft_tail, pcm, DUSKY_NC_HOP_LENGTH * sizeof(float));

    fftwf_execute(g_nc.fft_fwd);

    const int cur = ctx->state_idx;
    const int next = cur ^ 1;
    const OrtValue *inputs[2] = {ctx->spec_in_val, ctx->state_in_val[cur]};
    OrtValue *outputs[2] = {ctx->spec_out_val, ctx->state_out_val[next]};

    OrtStatus *st = g_nc.ort->Run(
        g_nc.session, NULL, in_names, inputs, 2, out_names, 2, outputs);
    if (st != NULL) {
        ort_check(g_nc.ort, st, "Run");
        ctx->force_reset = true;
        return false;
    }

    ctx->state_idx = next;

    /* c2r may overwrite spec_out; nothing reads spec_out after this execute. */
    fftwf_execute(g_nc.fft_inv);

    bool ok = true;
    for (int i = 0; i < DUSKY_NC_HOP_LENGTH; i++) {
        float s0 = ctx->fft_td[i] * g_nc.vorbis_win[i] * DUSKY_NC_SPEC_OUT_SCALE;
        float ola = s0 + ctx->ola_tail[i];
        float s1 = ctx->fft_td[DUSKY_NC_HOP_LENGTH + i] *
                   g_nc.vorbis_win[DUSKY_NC_HOP_LENGTH + i] * DUSKY_NC_SPEC_OUT_SCALE;
        float y = nc_biquad_tick(&ctx->post_hpf, ola);
        if (!isfinite(y) || fabsf(y) > DUSKY_NC_OUTPUT_MAX_ABS ||
            !isfinite(s1) || fabsf(s1) > DUSKY_NC_OUTPUT_MAX_ABS) {
            ok = false;
        }
        out_pcm[i] = y;
        ctx->ola_tail[i] = s1;
    }

    if (!ok) {
        memset(out_pcm, 0, DUSKY_NC_HOP_LENGTH * sizeof(float));
        ctx->force_reset = true;
        return false;
    }
    return true;
}

static void *nc_worker_main(void *arg)
{
    (void)arg;
    struct nc_job in_job;
    struct nc_job out_job;

    while (atomic_load_explicit(&g_nc.stop_flag, memory_order_acquire) == 0) {
        while (spsc_pop(&g_nc.mic_in_q, &in_job)) {
            if (atomic_load_explicit(&g_nc.stop_flag, memory_order_acquire) != 0)
                break;

            /* Drop stale-generation jobs in O(1) before invoking FFTW or ORT. */
            if (in_job.gen != atomic_load_explicit(&g_nc.latest_gen, memory_order_acquire))
                continue;

            if (!g_nc.mic.has_active_gen ||
                in_job.gen != g_nc.mic.active_gen ||
                g_nc.mic.force_reset) {
                nc_stream_reset(&g_nc.mic);
                g_nc.mic.active_gen = in_job.gen;
                g_nc.mic.has_active_gen = true;
            }

            out_job.seq = in_job.seq;
            out_job.gen = in_job.gen;
            out_job.valid = nc_process_frame(&g_nc.mic, in_job.pcm, out_job.pcm) ? 1u : 0u;

            if (in_job.gen == atomic_load_explicit(&g_nc.latest_gen, memory_order_acquire))
                (void)spsc_push_release(&g_nc.mic_out_q, &out_job);
        }

        atomic_store_explicit(&g_nc.worker_sleeping, 1, memory_order_seq_cst);
        if (atomic_load_explicit(&g_nc.stop_flag, memory_order_seq_cst) != 0 ||
            !spsc_empty_seq_cst(&g_nc.mic_in_q)) {
            atomic_store_explicit(&g_nc.worker_sleeping, 0, memory_order_release);
            continue;
        }

        struct pollfd pfd = {
            .fd = g_nc.wake_efd,
            .events = POLLIN,
            .revents = 0,
        };
        int pr;
        do {
            pr = poll(&pfd, 1, -1);
        } while (pr < 0 && errno == EINTR &&
                 atomic_load_explicit(&g_nc.stop_flag, memory_order_acquire) == 0);

        if (pr > 0 && (pfd.revents & POLLIN)) {
            uint64_t val = 0;
            ssize_t r = read(g_nc.wake_efd, &val, sizeof(val));
            (void)r;
        }
        atomic_store_explicit(&g_nc.worker_sleeping, 0, memory_order_release);
    }

    return NULL;
}

static void dusky_nc_release_resources(void)
{
    if (g_nc.ort) {
        for (int i = 0; i < 2; i++) {
            if (g_nc.mic.state_out_val[i]) {
                g_nc.ort->ReleaseValue(g_nc.mic.state_out_val[i]);
                g_nc.mic.state_out_val[i] = NULL;
            }
            if (g_nc.mic.state_in_val[i]) {
                g_nc.ort->ReleaseValue(g_nc.mic.state_in_val[i]);
                g_nc.mic.state_in_val[i] = NULL;
            }
        }
        if (g_nc.mic.spec_out_val) {
            g_nc.ort->ReleaseValue(g_nc.mic.spec_out_val);
            g_nc.mic.spec_out_val = NULL;
        }
        if (g_nc.mic.spec_in_val) {
            g_nc.ort->ReleaseValue(g_nc.mic.spec_in_val);
            g_nc.mic.spec_in_val = NULL;
        }
        if (g_nc.mem_info) {
            g_nc.ort->ReleaseMemoryInfo(g_nc.mem_info);
            g_nc.mem_info = NULL;
        }
        if (g_nc.session) {
            g_nc.ort->ReleaseSession(g_nc.session);
            g_nc.session = NULL;
        }
        if (g_nc.opts) {
            g_nc.ort->ReleaseSessionOptions(g_nc.opts);
            g_nc.opts = NULL;
        }
        if (g_nc.env) {
            g_nc.ort->ReleaseEnv(g_nc.env);
            g_nc.env = NULL;
        }
    }

    if (g_nc.fft_inv) {
        fftwf_destroy_plan(g_nc.fft_inv);
        g_nc.fft_inv = NULL;
    }
    if (g_nc.fft_fwd) {
        fftwf_destroy_plan(g_nc.fft_fwd);
        g_nc.fft_fwd = NULL;
    }

    if (g_nc.mic.spec_out) {
        fftwf_free(g_nc.mic.spec_out);
        g_nc.mic.spec_out = NULL;
    }
    if (g_nc.mic.spec_in) {
        fftwf_free(g_nc.mic.spec_in);
        g_nc.mic.spec_in = NULL;
    }
    if (g_nc.mic.fft_td) {
        fftwf_free(g_nc.mic.fft_td);
        g_nc.mic.fft_td = NULL;
    }

    for (int i = 0; i < 2; i++) {
        free(g_nc.mic.state_buf[i]);
        g_nc.mic.state_buf[i] = NULL;
    }
    free(g_nc.state_init);
    g_nc.state_init = NULL;
    g_nc.state_size = 0;

    if (g_nc.wake_efd >= 0) {
        close(g_nc.wake_efd);
        g_nc.wake_efd = -1;
    }
}

int dusky_nc_init(void)
{
    atomic_store_explicit(&g_nc.available, 0, memory_order_release);
    atomic_store_explicit(&g_nc.delay_frames, DUSKY_NC_DEFAULT_DELAY_FRAMES, memory_order_relaxed);
    atomic_store_explicit(&g_nc.stop_flag, 0, memory_order_release);
    atomic_store_explicit(&g_nc.worker_sleeping, 0, memory_order_release);
    atomic_store_explicit(&g_nc.latest_gen, 0u, memory_order_release);
    atomic_store_explicit(&g_nc.mic_in_q.head, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_nc.mic_in_q.tail, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_nc.mic_out_q.head, 0u, memory_order_relaxed);
    atomic_store_explicit(&g_nc.mic_out_q.tail, 0u, memory_order_relaxed);
    g_nc.mic.has_active_gen = false;
    g_nc.mic.force_reset = false;
    g_nc.mic.state_idx = 0;

    char model_path[PATH_MAX];
    if (!resolve_model_path(model_path, sizeof(model_path))) {
        fprintf(stderr, "[dusky-nc] 48 kHz model '%s' not found; Dusky Noise Cancellation unavailable\n",
                DUSKY_NC_MODEL_FILENAME);
        return -1;
    }

    g_nc.ort = OrtGetApiBase()->GetApi(ORT_API_VERSION);
    if (!g_nc.ort) {
        fprintf(stderr, "[dusky-nc] ONNX Runtime API v%d unavailable\n", ORT_API_VERSION);
        return -1;
    }

    if (!ort_check(g_nc.ort,
                   g_nc.ort->CreateEnvWithCustomLogger(
                       nc_ort_logger, NULL, ORT_LOGGING_LEVEL_ERROR,
                       "dusky-nc", &g_nc.env),
                   "CreateEnvWithCustomLogger")) {
        goto fail;
    }

    if (!ort_check(g_nc.ort, g_nc.ort->CreateSessionOptions(&g_nc.opts), "CreateSessionOptions") ||
        !ort_check(g_nc.ort, g_nc.ort->SetIntraOpNumThreads(g_nc.opts, 1), "SetIntraOpNumThreads") ||
        !ort_check(g_nc.ort, g_nc.ort->SetInterOpNumThreads(g_nc.opts, 1), "SetInterOpNumThreads") ||
        !ort_check(g_nc.ort, g_nc.ort->SetSessionExecutionMode(g_nc.opts, ORT_SEQUENTIAL), "SetSessionExecutionMode") ||
        !ort_check(g_nc.ort, g_nc.ort->SetSessionGraphOptimizationLevel(g_nc.opts, ORT_ENABLE_ALL), "SetSessionGraphOptimizationLevel") ||
        !ort_check(g_nc.ort, g_nc.ort->AddSessionConfigEntry(g_nc.opts, "session.intra_op.allow_spinning", "0"), "AddSessionConfigEntry(intra_spinning)") ||
        !ort_check(g_nc.ort, g_nc.ort->AddSessionConfigEntry(g_nc.opts, "session.inter_op.allow_spinning", "0"), "AddSessionConfigEntry(inter_spinning)")) {
        goto fail;
    }

    if (!ort_check(g_nc.ort,
                   g_nc.ort->CreateSession(g_nc.env, model_path, g_nc.opts, &g_nc.session),
                   "CreateSession")) {
        goto fail;
    }

    if (!validate_session_io(g_nc.ort, g_nc.session))
        goto fail;

    if (!load_model_metadata(g_nc.ort, g_nc.session))
        goto fail;

    if (!ort_check(g_nc.ort,
                   g_nc.ort->CreateCpuMemoryInfo(OrtDeviceAllocator, OrtMemTypeDefault, &g_nc.mem_info),
                   "CreateCpuMemoryInfo")) {
        goto fail;
    }

    g_nc.mic.fft_td = fftwf_alloc_real(DUSKY_NC_N_FFT);
    g_nc.mic.spec_in = fftwf_alloc_complex(DUSKY_NC_FREQ_BINS);
    g_nc.mic.spec_out = fftwf_alloc_complex(DUSKY_NC_FREQ_BINS);
    g_nc.mic.state_buf[0] = calloc(g_nc.state_size, sizeof(float));
    g_nc.mic.state_buf[1] = calloc(g_nc.state_size, sizeof(float));
    if (!g_nc.mic.fft_td || !g_nc.mic.spec_in || !g_nc.mic.spec_out ||
        !g_nc.mic.state_buf[0] || !g_nc.mic.state_buf[1]) {
        fprintf(stderr, "[dusky-nc] failed to allocate FFTW/state buffers\n");
        goto fail;
    }

    memset(g_nc.mic.fft_td, 0, DUSKY_NC_N_FFT * sizeof(float));
    memset(g_nc.mic.spec_in, 0, DUSKY_NC_FREQ_BINS * sizeof(fftwf_complex));
    memset(g_nc.mic.spec_out, 0, DUSKY_NC_FREQ_BINS * sizeof(fftwf_complex));

    build_vorbis_window(g_nc.vorbis_win);
    nc_hpf_design(&g_nc.mic.post_hpf, (float)DUSKY_NC_SAMPLE_RATE, 70.0f, 0.70710678f);

    g_nc.fft_fwd = fftwf_plan_dft_r2c_1d(DUSKY_NC_N_FFT, g_nc.mic.fft_td,
                                         g_nc.mic.spec_in, FFTW_ESTIMATE);
    g_nc.fft_inv = fftwf_plan_dft_c2r_1d(DUSKY_NC_N_FFT, g_nc.mic.spec_out,
                                         g_nc.mic.fft_td, FFTW_ESTIMATE);
    if (!g_nc.fft_fwd || !g_nc.fft_inv) {
        fprintf(stderr, "[dusky-nc] fftwf_plan_dft_1d(%d) failed\n", DUSKY_NC_N_FFT);
        goto fail;
    }

    const int64_t spec_in_shape[4] = {1, 1, DUSKY_NC_FREQ_BINS, 2};
    const int64_t state_in_shape[1] = {(int64_t)g_nc.state_size};
    const size_t spec_bytes = DUSKY_NC_SPEC_FLOATS * sizeof(float);
    const size_t state_bytes = g_nc.state_size * sizeof(float);

    if (!ort_check(g_nc.ort,
                   g_nc.ort->CreateTensorWithDataAsOrtValue(
                       g_nc.mem_info, g_nc.mic.spec_in, spec_bytes,
                       spec_in_shape, 4, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
                       &g_nc.mic.spec_in_val),
                   "CreateTensorWithDataAsOrtValue(spec_in)")) {
        goto fail;
    }

    for (int i = 0; i < 2; i++) {
        if (!ort_check(g_nc.ort,
                       g_nc.ort->CreateTensorWithDataAsOrtValue(
                           g_nc.mem_info, g_nc.mic.state_buf[i], state_bytes,
                           state_in_shape, 1, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
                           &g_nc.mic.state_in_val[i]),
                       "CreateTensorWithDataAsOrtValue(state_in)")) {
            goto fail;
        }
    }

    /* Probe once with ORT-allocated outputs to discover concrete output ranks/shapes. */
    nc_stream_reset(&g_nc.mic);
    static const char *const in_names[2] = {DUSKY_NC_TENSOR_SPEC_IN, DUSKY_NC_TENSOR_STATE_IN};
    static const char *const out_names[2] = {DUSKY_NC_TENSOR_SPEC_OUT, DUSKY_NC_TENSOR_STATE_OUT};
    const OrtValue *probe_in[2] = {g_nc.mic.spec_in_val, g_nc.mic.state_in_val[0]};
    OrtValue *probe_out[2] = {NULL, NULL};

    if (!ort_check(g_nc.ort,
                   g_nc.ort->Run(g_nc.session, NULL, in_names, probe_in, 2, out_names, 2, probe_out),
                   "Run(shape_probe)") ||
        !probe_out[0] || !probe_out[1]) {
        if (probe_out[0])
            g_nc.ort->ReleaseValue(probe_out[0]);
        if (probe_out[1])
            g_nc.ort->ReleaseValue(probe_out[1]);
        goto fail;
    }

    int64_t spec_out_shape[DUSKY_NC_MAX_TENSOR_RANK];
    int64_t state_out_shape[DUSKY_NC_MAX_TENSOR_RANK];
    size_t spec_out_ndim = 0, state_out_ndim = 0;

    bool shapes_ok =
        extract_output_shape(g_nc.ort, probe_out[0], DUSKY_NC_SPEC_FLOATS,
                             spec_out_shape, &spec_out_ndim, DUSKY_NC_TENSOR_SPEC_OUT) &&
        extract_output_shape(g_nc.ort, probe_out[1], g_nc.state_size,
                             state_out_shape, &state_out_ndim, DUSKY_NC_TENSOR_STATE_OUT);
    g_nc.ort->ReleaseValue(probe_out[0]);
    g_nc.ort->ReleaseValue(probe_out[1]);
    if (!shapes_ok)
        goto fail;

    if (!ort_check(g_nc.ort,
                   g_nc.ort->CreateTensorWithDataAsOrtValue(
                       g_nc.mem_info, g_nc.mic.spec_out, spec_bytes,
                       spec_out_shape, spec_out_ndim, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
                       &g_nc.mic.spec_out_val),
                   "CreateTensorWithDataAsOrtValue(spec_out)")) {
        goto fail;
    }

    for (int i = 0; i < 2; i++) {
        if (!ort_check(g_nc.ort,
                       g_nc.ort->CreateTensorWithDataAsOrtValue(
                           g_nc.mem_info, g_nc.mic.state_buf[i], state_bytes,
                           state_out_shape, state_out_ndim, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
                           &g_nc.mic.state_out_val[i]),
                       "CreateTensorWithDataAsOrtValue(state_out)")) {
            goto fail;
        }
    }

    /* Verify preallocated ping-pong execution path and prime ORT internal buffers. */
    float zero_pcm[DUSKY_NC_HOP_LENGTH] = {0};
    float warm_out[DUSKY_NC_HOP_LENGTH] = {0};
    nc_stream_reset(&g_nc.mic);
    if (!nc_process_frame(&g_nc.mic, zero_pcm, warm_out)) {
        fprintf(stderr, "[dusky-nc] warmup inference failed for '%s'\n", model_path);
        goto fail;
    }
    nc_stream_reset(&g_nc.mic);

    g_nc.wake_efd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (g_nc.wake_efd < 0) {
        fprintf(stderr, "[dusky-nc] eventfd failed: %s\n", strerror(errno));
        goto fail;
    }

    int rc = pthread_create(&g_nc.worker, NULL, nc_worker_main, NULL);
    if (rc != 0) {
        fprintf(stderr, "[dusky-nc] pthread_create failed: %s\n", strerror(rc));
        goto fail;
    }
    g_nc.worker_started = true;

    atomic_store_explicit(&g_nc.available, 1, memory_order_release);
    fprintf(stderr, "[dusky-nc] ready: %s (48 kHz, state=%zu, delay=%d frames)\n",
            model_path, g_nc.state_size, dusky_nc_delay_frames());
    return 0;

fail:
    dusky_nc_release_resources();
    atomic_store_explicit(&g_nc.available, 0, memory_order_release);
    return -1;
}

void dusky_nc_shutdown(void)
{
    atomic_store_explicit(&g_nc.available, 0, memory_order_release);
    atomic_store_explicit(&g_nc.stop_flag, 1, memory_order_seq_cst);

    if (g_nc.wake_efd >= 0) {
        uint64_t one = 1;
        ssize_t r = write(g_nc.wake_efd, &one, sizeof(one));
        (void)r;
    }

    if (g_nc.worker_started) {
        pthread_join(g_nc.worker, NULL);
        g_nc.worker_started = false;
    }

    dusky_nc_release_resources();
}

bool dusky_nc_is_available(void)
{
    return atomic_load_explicit(&g_nc.available, memory_order_relaxed) != 0;
}

int dusky_nc_delay_frames(void)
{
    return atomic_load_explicit(&g_nc.delay_frames, memory_order_relaxed);
}

void dusky_nc_cancel_mic(uint32_t next_gen)
{
    atomic_store_explicit(&g_nc.latest_gen, next_gen, memory_order_release);
    uint32_t head = atomic_load_explicit(&g_nc.mic_out_q.head, memory_order_acquire);
    atomic_store_explicit(&g_nc.mic_out_q.tail, head, memory_order_release);
}

void dusky_nc_submit_mic(uint64_t seq, uint32_t gen, const float pcm[DUSKY_NC_FRAME_SAMPLES])
{
    if (!dusky_nc_is_available())
        return;

    atomic_store_explicit(&g_nc.latest_gen, gen, memory_order_release);

    struct nc_job job;
    job.seq = seq;
    job.gen = gen;
    job.valid = 1u;
    memcpy(job.pcm, pcm, DUSKY_NC_HOP_LENGTH * sizeof(float));

    if (!spsc_push_seq_cst(&g_nc.mic_in_q, &job))
        return;

    if (atomic_load_explicit(&g_nc.worker_sleeping, memory_order_seq_cst) != 0) {
        uint64_t one = 1;
        ssize_t r = write(g_nc.wake_efd, &one, sizeof(one));
        (void)r;
    }
}

bool dusky_nc_poll_mic(uint64_t expected_seq, uint32_t expected_gen, float out_pcm[DUSKY_NC_FRAME_SAMPLES])
{
    struct nc_spsc *q = &g_nc.mic_out_q;
    uint32_t tail = atomic_load_explicit(&q->tail, memory_order_relaxed);
    uint32_t head = atomic_load_explicit(&q->head, memory_order_acquire);

    while (tail != head) {
        const struct nc_job *slot = &q->slots[tail & DUSKY_NC_QUEUE_MASK];
        if (slot->gen != expected_gen || slot->seq < expected_seq) {
            tail++;
            atomic_store_explicit(&q->tail, tail, memory_order_release);
            continue;
        }
        if (slot->seq > expected_seq)
            return false;

        bool ok = (slot->valid != 0u);
        if (ok)
            memcpy(out_pcm, slot->pcm, DUSKY_NC_HOP_LENGTH * sizeof(float));
        tail++;
        atomic_store_explicit(&q->tail, tail, memory_order_release);
        return ok;
    }
    return false;
}
