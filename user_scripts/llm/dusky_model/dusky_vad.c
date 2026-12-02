/*
 * dusky_vad.c — Minimal ABI-stable C11 shim around host ONNX Runtime for Silero VAD v5/v6.
 *
 * Compiled against the host's installed onnxruntime_c_api.h so Python 3.15+ never relies on
 * fragile struct offsets or missing PyPI wheels. Pre-binds static input OrtValue wrappers
 * once in vad_create() and validates output tensor types/shapes before copying stateN.
 *
 * Exposes 4 C functions:
 *   - vad_create(model_path, intra_threads)
 *   - vad_reset(vad)
 *   - vad_step(vad, pcm512, n_samples)
 *   - vad_destroy(vad)
 */

#include <onnxruntime_c_api.h>
#include <stdint.h>
#include <stdio.h>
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
    OrtValue *in_vals[3];
    float state[DUSKY_VAD_STATE_ELEMS];
    float context[DUSKY_VAD_CONTEXT_SAMPLES];
    float input_buf[DUSKY_VAD_EFFECTIVE_SAMPLES];
    int64_t sr;
    size_t sr_rank;
} DuskyVad;

static inline int check_status(const OrtApi *api, OrtStatus *status, const char *ctx) {
    if (status == NULL) {
        return 0;
    }
    if (ctx != NULL) {
        const char *msg = api->GetErrorMessage(status);
        fprintf(stderr, "dusky_vad: %s: %s\n", ctx, msg != NULL ? msg : "unknown ORT error");
    }
    api->ReleaseStatus(status);
    return -1;
}

static int inspect_model_io(const OrtApi *api, OrtSession *session, size_t *out_sr_rank) {
    OrtAllocator *allocator = NULL;
    if (check_status(api, api->GetAllocatorWithDefaultOptions(&allocator), "GetAllocatorWithDefaultOptions") != 0) {
        return -1;
    }

    size_t num_inputs = 0;
    if (check_status(api, api->SessionGetInputCount(session, &num_inputs), "SessionGetInputCount") != 0) {
        return -1;
    }

    int has_input = 0;
    int has_state = 0;
    int has_sr = 0;
    size_t sr_rank = 0;

    for (size_t i = 0; i < num_inputs; ++i) {
        char *name = NULL;
        if (check_status(api, api->SessionGetInputName(session, i, allocator, &name), "SessionGetInputName") != 0 ||
            name == NULL) {
            return -1;
        }
        int is_input = (strcmp(name, "input") == 0);
        int is_state = (strcmp(name, "state") == 0);
        int is_sr = (strcmp(name, "sr") == 0);
        allocator->Free(allocator, name);

        if (is_input) {
            has_input = 1;
        } else if (is_state) {
            has_state = 1;
        } else if (is_sr) {
            has_sr = 1;
            OrtTypeInfo *type_info = NULL;
            if (check_status(api, api->SessionGetInputTypeInfo(session, i, &type_info), "SessionGetInputTypeInfo") == 0 &&
                type_info != NULL) {
                const OrtTensorTypeAndShapeInfo *tensor_info = NULL;
                size_t dims = 0;
                if (check_status(api, api->CastTypeInfoToTensorInfo(type_info, &tensor_info), NULL) == 0 &&
                    tensor_info != NULL) {
                    (void)check_status(api, api->GetDimensionsCount(tensor_info, &dims), NULL);
                }
                api->ReleaseTypeInfo(type_info);
                sr_rank = dims >= 1 ? 1 : 0;
            }
        }
    }

    size_t num_outputs = 0;
    if (check_status(api, api->SessionGetOutputCount(session, &num_outputs), "SessionGetOutputCount") != 0) {
        return -1;
    }

    int has_output = 0;
    int has_state_n = 0;
    for (size_t i = 0; i < num_outputs; ++i) {
        char *name = NULL;
        if (check_status(api, api->SessionGetOutputName(session, i, allocator, &name), "SessionGetOutputName") != 0 ||
            name == NULL) {
            return -1;
        }
        if (strcmp(name, "output") == 0) {
            has_output = 1;
        } else if (strcmp(name, "stateN") == 0) {
            has_state_n = 1;
        }
        allocator->Free(allocator, name);
    }

    if (!has_input || !has_state || !has_sr || !has_output || !has_state_n) {
        fprintf(
            stderr,
            "dusky_vad: incompatible ONNX model (expected Silero v5/v6 inputs [input,state,sr] and outputs [output,stateN])\n"
        );
        return -1;
    }

    *out_sr_rank = sr_rank;
    return 0;
}

static int validate_float_tensor(const OrtApi *api, const OrtValue *val, size_t expected_elems, int exact) {
    OrtTensorTypeAndShapeInfo *info = NULL;
    if (check_status(api, api->GetTensorTypeAndShape(val, &info), NULL) != 0 || info == NULL) {
        return -1;
    }
    ONNXTensorElementDataType elem_type = ONNX_TENSOR_ELEMENT_DATA_TYPE_UNDEFINED;
    size_t count = 0;
    int ok = (check_status(api, api->GetTensorElementType(info, &elem_type), NULL) == 0 &&
              check_status(api, api->GetTensorShapeElementCount(info, &count), NULL) == 0 &&
              elem_type == ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT &&
              (exact ? (count == expected_elems) : (count >= expected_elems)));
    api->ReleaseTensorTypeAndShapeInfo(info);
    return ok ? 0 : -1;
}

DUSKY_API void vad_destroy(DuskyVad *vad) {
    if (vad == NULL) {
        return;
    }
    const OrtApi *api = vad->api;
    if (api != NULL) {
        for (int i = 0; i < 3; ++i) {
            if (vad->in_vals[i] != NULL) {
                api->ReleaseValue(vad->in_vals[i]);
            }
        }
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
        fprintf(stderr, "dusky_vad: empty model_path\n");
        return NULL;
    }
    if (intra_threads < 1) {
        intra_threads = 1;
    }

    const OrtApiBase *base = OrtGetApiBase();
    if (base == NULL) {
        fprintf(stderr, "dusky_vad: OrtGetApiBase returned NULL\n");
        return NULL;
    }
    const OrtApi *api = base->GetApi(ORT_API_VERSION);
    if (api == NULL) {
        fprintf(stderr, "dusky_vad: ONNX Runtime API version %d not supported by host library\n", ORT_API_VERSION);
        return NULL;
    }

    DuskyVad *vad = (DuskyVad *)calloc(1, sizeof(DuskyVad));
    if (vad == NULL) {
        return NULL;
    }
    vad->api = api;
    vad->sr = DUSKY_VAD_SAMPLE_RATE;

    if (check_status(api, api->CreateEnv(ORT_LOGGING_LEVEL_ERROR, "dusky_vad", &vad->env), "CreateEnv") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->CreateSessionOptions(&vad->opts), "CreateSessionOptions") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->SetIntraOpNumThreads(vad->opts, intra_threads), "SetIntraOpNumThreads") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->SetInterOpNumThreads(vad->opts, 1), "SetInterOpNumThreads") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(
            api,
            api->SetSessionGraphOptimizationLevel(vad->opts, ORT_ENABLE_ALL),
            "SetSessionGraphOptimizationLevel") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(api, api->CreateSession(vad->env, model_path, vad->opts, &vad->session), "CreateSession") != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (inspect_model_io(api, vad->session, &vad->sr_rank) != 0) {
        vad_destroy(vad);
        return NULL;
    }
    if (check_status(
            api,
            api->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &vad->mem_info),
            "CreateCpuMemoryInfo") != 0) {
        vad_destroy(vad);
        return NULL;
    }

    static const int64_t input_dims[2] = {1, DUSKY_VAD_EFFECTIVE_SAMPLES};
    static const int64_t state_dims[3] = {2, 1, 128};
    static const int64_t sr_dims[1] = {1};

    if (check_status(
            api,
            api->CreateTensorWithDataAsOrtValue(
                vad->mem_info, vad->input_buf, sizeof(vad->input_buf),
                input_dims, 2, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT, &vad->in_vals[0]),
            "CreateTensor(input)") != 0 ||
        check_status(
            api,
            api->CreateTensorWithDataAsOrtValue(
                vad->mem_info, vad->state, sizeof(vad->state),
                state_dims, 3, ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT, &vad->in_vals[1]),
            "CreateTensor(state)") != 0 ||
        check_status(
            api,
            api->CreateTensorWithDataAsOrtValue(
                vad->mem_info, &vad->sr, sizeof(vad->sr),
                vad->sr_rank > 0 ? sr_dims : NULL, vad->sr_rank,
                ONNX_TENSOR_ELEMENT_DATA_TYPE_INT64, &vad->in_vals[2]),
            "CreateTensor(sr)") != 0) {
        vad_destroy(vad);
        return NULL;
    }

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

    static const char *const input_names[3] = {"input", "state", "sr"};
    static const char *const output_names[2] = {"output", "stateN"};

    OrtValue *out_vals[2] = {NULL, NULL};
    float prob = -1.0f;

    if (check_status(
            api,
            api->Run(
                vad->session, NULL,
                input_names, (const OrtValue *const *)vad->in_vals, 3,
                output_names, 2, out_vals),
            NULL) != 0) {
        goto cleanup;
    }

    if (validate_float_tensor(api, out_vals[0], 1, 0) != 0 ||
        validate_float_tensor(api, out_vals[1], DUSKY_VAD_STATE_ELEMS, 1) != 0) {
        goto cleanup;
    }

    float *out_prob = NULL;
    float *out_state = NULL;
    if (check_status(api, api->GetTensorMutableData(out_vals[0], (void **)&out_prob), NULL) != 0 ||
        check_status(api, api->GetTensorMutableData(out_vals[1], (void **)&out_state), NULL) != 0 ||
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
    for (int i = 0; i < 2; ++i) {
        if (out_vals[i] != NULL) {
            api->ReleaseValue(out_vals[i]);
        }
    }
    return prob;
}
