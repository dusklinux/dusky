/*
 * dusky_vad.c — Minimal ABI-stable C11 shim around host ONNX Runtime for Silero VAD v5/v6.
 *
 * Compiled against the host's installed onnxruntime_c_api.h so Python 3.15+ never relies on
 * fragile struct offsets or missing PyPI wheels. Exposes 4 C functions:
 *   - vad_create(model_path, intra_threads)
 *   - vad_reset(vad)
 *   - vad_step(vad, pcm512, n_samples)
 *   - vad_destroy(vad)
 */

#include <onnxruntime_c_api.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define DUSKY_VAD_FRAME_SAMPLES 512
#define DUSKY_VAD_CONTEXT_SAMPLES 64
#define DUSKY_VAD_EFFECTIVE_SAMPLES (DUSKY_VAD_CONTEXT_SAMPLES + DUSKY_VAD_FRAME_SAMPLES)
#define DUSKY_VAD_STATE_ELEMS (2 * 1 * 128)
#define DUSKY_VAD_SAMPLE_RATE 16000

#define DUSKY_API __attribute__((visibility("default")))

typedef struct DuskyVad {
    const OrtApi *api;
    OrtEnv *env;
    OrtSessionOptions *opts;
    OrtSession *session;
    OrtMemoryInfo *mem_info;
    float state[DUSKY_VAD_STATE_ELEMS];
    float context[DUSKY_VAD_CONTEXT_SAMPLES];
    float input_buf[DUSKY_VAD_EFFECTIVE_SAMPLES];
    int64_t sr;
    size_t sr_rank;
} DuskyVad;

static inline int check_status(const OrtApi *api, OrtStatus *status) {
    if (status == NULL) {
        return 0;
    }
    api->ReleaseStatus(status);
    return -1;
}

static size_t detect_sr_rank(const OrtApi *api, OrtSession *session) {
    size_t num_inputs = 0;
    OrtAllocator *allocator = NULL;
    if (check_status(api, api->SessionGetInputCount(session, &num_inputs)) != 0 ||
        check_status(api, api->GetAllocatorWithDefaultOptions(&allocator)) != 0) {
        return 0;
    }
    for (size_t i = 0; i < num_inputs; ++i) {
        char *name = NULL;
        if (check_status(api, api->SessionGetInputName(session, i, allocator, &name)) != 0 || name == NULL) {
            continue;
        }
        int is_sr = (strcmp(name, "sr") == 0);
        allocator->Free(allocator, name);
        if (!is_sr) {
            continue;
        }
        OrtTypeInfo *type_info = NULL;
        if (check_status(api, api->SessionGetInputTypeInfo(session, i, &type_info)) != 0 || type_info == NULL) {
            return 0;
        }
        const OrtTensorTypeAndShapeInfo *tensor_info = NULL;
        size_t dims = 0;
        if (check_status(api, api->CastTypeInfoToTensorInfo(type_info, &tensor_info)) == 0 && tensor_info != NULL) {
            (void)check_status(api, api->GetDimensionsCount(tensor_info, &dims));
        }
        api->ReleaseTypeInfo(type_info);
        return dims >= 1 ? 1 : 0;
    }
    return 0;
}

DUSKY_API void vad_destroy(DuskyVad *vad) {
    if (vad == NULL) {
        return;
    }
    const OrtApi *api = vad->api;
    if (api != NULL) {
        if (vad->mem_info != NULL) {
            api->ReleaseMemoryInfo(vad->mem_info);
        }
        if (vad->session != NULL) {
            api->ReleaseSession(vad->session);
        }
        if (vad->opts != NULL) {
            api->ReleaseSessionOptions(vad->opts);
        }
        if (vad->env != NULL) {
            api->ReleaseEnv(vad->env);
        }
    }
    free(vad);
}

DUSKY_API void vad_reset(DuskyVad *vad) {
    if (vad == NULL) {
        return;
    }
    memset(vad->state, 0, sizeof(vad->state));
    memset(vad->context, 0, sizeof(vad->context));
}

DUSKY_API DuskyVad *vad_create(const char *model_path, int intra_threads) {
    if (model_path == NULL || model_path[0] == '\0') {
        return NULL;
    }
    if (intra_threads < 1) {
        intra_threads = 1;
    }

    const OrtApiBase *base = OrtGetApiBase();
    if (base == NULL) {
        return NULL;
    }
    const OrtApi *api = base->GetApi(ORT_API_VERSION);
    if (api == NULL) {
        return NULL;
    }

    DuskyVad *vad = (DuskyVad *)calloc(1, sizeof(DuskyVad));
    if (vad == NULL) {
        return NULL;
    }
    vad->api = api;
    vad->sr = DUSKY_VAD_SAMPLE_RATE;

    if (check_status(api, api->CreateEnv(ORT_LOGGING_LEVEL_ERROR, "dusky_vad", &vad->env)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->CreateSessionOptions(&vad->opts)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->SetIntraOpNumThreads(vad->opts, intra_threads)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->SetInterOpNumThreads(vad->opts, 1)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->SetSessionGraphOptimizationLevel(vad->opts, ORT_ENABLE_ALL)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->CreateSession(vad->env, model_path, vad->opts, &vad->session)) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &vad->mem_info)) != 0) {
        vad_destroy(vad);
        return NULL;
    }

    vad->sr_rank = detect_sr_rank(api, vad->session);
    vad_reset(vad);
    return vad;
}

DUSKY_API float vad_step(DuskyVad *vad, const int16_t *pcm512, int n_samples) {
    if (vad == NULL || pcm512 == NULL || n_samples != DUSKY_VAD_FRAME_SAMPLES) {
        return -1.0f;
    }

    const OrtApi *api = vad->api;
    memcpy(vad->input_buf, vad->context, DUSKY_VAD_CONTEXT_SAMPLES * sizeof(float));
    for (int i = 0; i < DUSKY_VAD_FRAME_SAMPLES; ++i) {
        vad->input_buf[DUSKY_VAD_CONTEXT_SAMPLES + i] = (float)pcm512[i] * (1.0f / 32768.0f);
    }

    static const int64_t input_dims[2] = {1, DUSKY_VAD_EFFECTIVE_SAMPLES};
    static const int64_t state_dims[3] = {2, 1, 128};
    static const int64_t sr_dims[1] = {1};
    static const char *const input_names[3] = {"input", "state", "sr"};
    static const char *const output_names[2] = {"output", "stateN"};

    OrtValue *in_vals[3] = {NULL, NULL, NULL};
    OrtValue *out_vals[2] = {NULL, NULL};
    float prob = -1.0f;

    if (check_status(api, api->CreateTensorWithDataAsOrtValue(
            vad->mem_info, vad->input_buf, sizeof(vad->input_buf),
            input_dims, 2, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT, &in_vals[0])) != 0) {
        goto cleanup;
    }
    if (check_status(api, api->CreateTensorWithDataAsOrtValue(
            vad->mem_info, vad->state, sizeof(vad->state),
            state_dims, 3, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT, &in_vals[1])) != 0) {
        goto cleanup;
    }
    if (check_status(api, api->CreateTensorWithDataAsOrtValue(
            vad->mem_info, &vad->sr, sizeof(vad->sr),
            vad->sr_rank > 0 ? sr_dims : NULL, vad->sr_rank,
            ONNX_TENSOR_ELEMENT_DATA_TYPE_INT64, &in_vals[2])) != 0) {
        goto cleanup;
    }

    if (check_status(api, api->Run(
            vad->session, NULL,
            input_names, (const OrtValue *const *)in_vals, 3,
            output_names, 2, out_vals)) != 0) {
        goto cleanup;
    }

    float *out_prob = NULL;
    float *out_state = NULL;
    if (check_status(api, api->GetTensorMutableData(out_vals[0], (void **)&out_prob)) != 0 ||
        check_status(api, api->GetTensorMutableData(out_vals[1], (void **)&out_state)) != 0 ||
        out_prob == NULL || out_state == NULL) {
        goto cleanup;
    }

    prob = out_prob[0];
    memcpy(vad->state, out_state, sizeof(vad->state));
    memcpy(
        vad->context,
        vad->input_buf + (DUSKY_VAD_EFFECTIVE_SAMPLES - DUSKY_VAD_CONTEXT_SAMPLES),
        DUSKY_VAD_CONTEXT_SAMPLES * sizeof(float)
    );

cleanup:
    for (int i = 0; i < 3; ++i) {
        if (in_vals[i] != NULL) {
            api->ReleaseValue(in_vals[i]);
        }
    }
    for (int i = 0; i < 2; ++i) {
        if (out_vals[i] != NULL) {
            api->ReleaseValue(out_vals[i]);
        }
    }
    return prob;
}
