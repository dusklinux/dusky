#define _GNU_SOURCE

#include <errno.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/eventfd.h>
#include <time.h>
#include <unistd.h>

#include <pipewire/pipewire.h>
#include <spa/param/audio/format-utils.h>
#include <spa/param/audio/raw.h>
#include <spa/pod/builder.h>
#include <spa/utils/defs.h>

typedef void (*dc_pw_process_cb)(void *userdata, float *out_interleaved, uint32_t frames);
typedef void (*dc_pw_rate_cb)(void *userdata, uint32_t negotiated_rate);

enum dc_pw_state {
    DC_PW_STATE_CONNECTING = 0,
    DC_PW_STATE_READY = 1,
    DC_PW_STATE_STREAMING = 2,
    DC_PW_STATE_ERROR = 3,
    DC_PW_STATE_DISCONNECTED = 4,
};

typedef struct dc_pw_handle {
    struct pw_thread_loop *loop;
    struct pw_stream *stream;
    dc_pw_process_cb process_cb;
    dc_pw_rate_cb rate_cb;
    void *userdata;
    int event_fd;
    uint32_t buffer_frames;
    atomic_uint negotiated_rate;
    atomic_int state;
    atomic_bool ever_connected;
    char error_msg[256];
} dc_pw_handle;

static pthread_once_t g_pw_init_once = PTHREAD_ONCE_INIT;

static void init_pipewire_once(void) {
    pw_init(NULL, NULL);
}

static void notify_event_fd(int fd) {
    if (fd < 0) {
        return;
    }
    uint64_t value = 1;
    ssize_t ignored = write(fd, &value, sizeof(value));
    (void)ignored;
}

static void on_state_changed(
    void *userdata,
    enum pw_stream_state old_state,
    enum pw_stream_state new_state,
    const char *error
) {
    (void)old_state;
    dc_pw_handle *h = (dc_pw_handle *)userdata;
    if (h == NULL) {
        return;
    }

    switch (new_state) {
        case PW_STREAM_STATE_ERROR:
            if (error != NULL && error[0] != '\0') {
                snprintf(h->error_msg, sizeof(h->error_msg), "%s", error);
            } else {
                snprintf(h->error_msg, sizeof(h->error_msg), "PipeWire stream entered error state");
            }
            atomic_store_explicit(&h->state, DC_PW_STATE_ERROR, memory_order_release);
            pw_thread_loop_signal(h->loop, false);
            notify_event_fd(h->event_fd);
            break;

        case PW_STREAM_STATE_UNCONNECTED:
            if (atomic_load_explicit(&h->ever_connected, memory_order_acquire)) {
                snprintf(h->error_msg, sizeof(h->error_msg), "PipeWire stream disconnected");
                atomic_store_explicit(&h->state, DC_PW_STATE_DISCONNECTED, memory_order_release);
                pw_thread_loop_signal(h->loop, false);
                notify_event_fd(h->event_fd);
            }
            break;

        case PW_STREAM_STATE_CONNECTING:
            atomic_store_explicit(&h->state, DC_PW_STATE_CONNECTING, memory_order_release);
            break;

        case PW_STREAM_STATE_PAUSED:
            atomic_store_explicit(&h->ever_connected, true, memory_order_release);
            atomic_store_explicit(&h->state, DC_PW_STATE_READY, memory_order_release);
            pw_thread_loop_signal(h->loop, false);
            break;

        case PW_STREAM_STATE_STREAMING:
            atomic_store_explicit(&h->ever_connected, true, memory_order_release);
            atomic_store_explicit(&h->state, DC_PW_STATE_STREAMING, memory_order_release);
            pw_thread_loop_signal(h->loop, false);
            break;
    }
}

static void on_param_changed(void *userdata, uint32_t id, const struct spa_pod *param) {
    dc_pw_handle *h = (dc_pw_handle *)userdata;
    if (h == NULL || param == NULL || id != SPA_PARAM_Format) {
        return;
    }

    struct spa_audio_info_raw info;
    memset(&info, 0, sizeof(info));
    if (spa_format_audio_raw_parse(param, &info) < 0) {
        return;
    }

    if (info.rate > 0) {
        atomic_store_explicit(&h->negotiated_rate, info.rate, memory_order_release);
        if (h->rate_cb != NULL) {
            h->rate_cb(h->userdata, info.rate);
        }
    }
}

static void on_process(void *userdata) {
    dc_pw_handle *h = (dc_pw_handle *)userdata;
    if (h == NULL || h->stream == NULL) {
        return;
    }

    struct pw_buffer *b = pw_stream_dequeue_buffer(h->stream);
    if (b == NULL) {
        return;
    }

    struct spa_buffer *buf = b->buffer;
    if (buf == NULL || buf->n_datas < 1 || buf->datas[0].data == NULL) {
        pw_stream_queue_buffer(h->stream, b);
        return;
    }

    struct spa_data *d = &buf->datas[0];
    const uint32_t stride = (uint32_t)(sizeof(float) * 2U);
    uint32_t max_frames = d->maxsize / stride;

    if (max_frames == 0) {
        if (d->chunk != NULL) {
            d->chunk->offset = 0;
            d->chunk->stride = (int32_t)stride;
            d->chunk->size = 0;
            d->chunk->flags = 0;
        }
        pw_stream_queue_buffer(h->stream, b);
        return;
    }

    uint32_t n_frames = max_frames;
    if (b->requested > 0) {
        uint64_t req = b->requested;
        n_frames = req < (uint64_t)max_frames ? (uint32_t)req : max_frames;
    } else if (h->buffer_frames > 0 && h->buffer_frames < n_frames) {
        n_frames = h->buffer_frames;
    }

    float *dst = (float *)d->data;
    if (h->process_cb != NULL) {
        h->process_cb(h->userdata, dst, n_frames);
    } else {
        memset(dst, 0, (size_t)n_frames * stride);
    }

    if (d->chunk != NULL) {
        d->chunk->offset = 0;
        d->chunk->stride = (int32_t)stride;
        d->chunk->size = n_frames * stride;
        d->chunk->flags = 0;
    }

    pw_stream_queue_buffer(h->stream, b);
}

static const struct pw_stream_events g_stream_events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = on_state_changed,
    .param_changed = on_param_changed,
    .process = on_process,
};

dc_pw_handle *dc_pw_create(
    const char *app_name,
    uint32_t sample_rate,
    uint32_t buffer_frames,
    dc_pw_process_cb process_cb,
    dc_pw_rate_cb rate_cb,
    void *userdata,
    char *err_out,
    size_t err_out_len
) {
    pthread_once(&g_pw_init_once, init_pipewire_once);

    const uint32_t preferred_rate = (sample_rate > 0) ? sample_rate : 48000U;
    if (buffer_frames == 0) {
        buffer_frames = 128;
    }

    dc_pw_handle *h = (dc_pw_handle *)calloc(1, sizeof(dc_pw_handle));
    if (h == NULL) {
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "Out of memory allocating PipeWire handle");
        }
        return NULL;
    }

    h->event_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (h->event_fd < 0) {
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "eventfd failed: %s", strerror(errno));
        }
        free(h);
        return NULL;
    }

    h->process_cb = process_cb;
    h->rate_cb = rate_cb;
    h->userdata = userdata;
    h->buffer_frames = buffer_frames;
    atomic_init(&h->negotiated_rate, preferred_rate);
    atomic_init(&h->state, DC_PW_STATE_CONNECTING);
    atomic_init(&h->ever_connected, false);

    h->loop = pw_thread_loop_new("dusky_click_pw", NULL);
    if (h->loop == NULL) {
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "pw_thread_loop_new failed: %s", strerror(errno));
        }
        close(h->event_fd);
        free(h);
        return NULL;
    }

    char latency_str[64];
    snprintf(latency_str, sizeof(latency_str), "%u/%u", buffer_frames, preferred_rate);

    const char *safe_app_name = (app_name != NULL && app_name[0] != '\0') ? app_name : "Dusky Click";

    pw_thread_loop_lock(h->loop);

    struct pw_properties *props = pw_properties_new(
        PW_KEY_MEDIA_TYPE, "Audio",
        PW_KEY_MEDIA_CATEGORY, "Playback",
        PW_KEY_APP_NAME, safe_app_name,
        PW_KEY_NODE_NAME, "dusky_click",
        PW_KEY_NODE_DESCRIPTION, "Dusky Click Synthesizer",
        PW_KEY_NODE_LATENCY, latency_str,
        NULL
    );
    if (props == NULL) {
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "pw_properties_new failed");
        }
        return NULL;
    }

    if (sample_rate > 0) {
        char rate_str[32];
        snprintf(rate_str, sizeof(rate_str), "1/%u", sample_rate);
        pw_properties_set(props, PW_KEY_NODE_RATE, rate_str);
    }

    h->stream = pw_stream_new_simple(
        pw_thread_loop_get_loop(h->loop),
        "dusky_click",
        props,
        &g_stream_events,
        h
    );
    if (h->stream == NULL) {
        int saved_errno = errno;
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        if (err_out != NULL && err_out_len > 0) {
            snprintf(
                err_out,
                err_out_len,
                "pw_stream_new_simple failed (is PipeWire running?): %s",
                strerror(saved_errno)
            );
        }
        return NULL;
    }

    uint8_t pod_buf[1024];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(pod_buf, sizeof(pod_buf));
    const uint32_t positions[2] = { SPA_AUDIO_CHANNEL_FL, SPA_AUDIO_CHANNEL_FR };
    const struct spa_pod *params[1];
    params[0] = (const struct spa_pod *)spa_pod_builder_add_object(
        &builder,
        SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat,
        SPA_FORMAT_mediaType,      SPA_POD_Id(SPA_MEDIA_TYPE_audio),
        SPA_FORMAT_mediaSubtype,   SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
        SPA_FORMAT_AUDIO_format,   SPA_POD_Id(SPA_AUDIO_FORMAT_F32),
        SPA_FORMAT_AUDIO_rate,     SPA_POD_CHOICE_RANGE_Int((int32_t)preferred_rate, 8000, 192000),
        SPA_FORMAT_AUDIO_channels, SPA_POD_Int(2),
        SPA_FORMAT_AUDIO_position, SPA_POD_Array(sizeof(uint32_t), SPA_TYPE_Id, 2, positions)
    );
    if (params[0] == NULL) {
        pw_stream_destroy(h->stream);
        h->stream = NULL;
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "Failed to build PipeWire SPA format pod");
        }
        return NULL;
    }

    int res = pw_stream_connect(
        h->stream,
        PW_DIRECTION_OUTPUT,
        PW_ID_ANY,
        (enum pw_stream_flags)(
            PW_STREAM_FLAG_AUTOCONNECT |
            PW_STREAM_FLAG_MAP_BUFFERS |
            PW_STREAM_FLAG_RT_PROCESS
        ),
        params,
        1
    );
    if (res < 0) {
        pw_stream_destroy(h->stream);
        h->stream = NULL;
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "pw_stream_connect failed: %s", strerror(-res));
        }
        return NULL;
    }

    if (pw_thread_loop_start(h->loop) < 0) {
        int saved_errno = errno;
        pw_stream_disconnect(h->stream);
        pw_stream_destroy(h->stream);
        h->stream = NULL;
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        if (err_out != NULL && err_out_len > 0) {
            snprintf(err_out, err_out_len, "pw_thread_loop_start failed: %s", strerror(saved_errno));
        }
        return NULL;
    }

    struct timespec abstime;
    int time_res = pw_thread_loop_get_time(h->loop, &abstime, 2 * SPA_NSEC_PER_SEC);
    int cur_state = atomic_load_explicit(&h->state, memory_order_acquire);
    while (cur_state == DC_PW_STATE_CONNECTING) {
        int wait_res = (time_res == 0)
            ? pw_thread_loop_timed_wait_full(h->loop, &abstime)
            : pw_thread_loop_timed_wait(h->loop, 2);
        cur_state = atomic_load_explicit(&h->state, memory_order_acquire);
        if (wait_res < 0) {
            break;
        }
    }

    if (cur_state != DC_PW_STATE_READY && cur_state != DC_PW_STATE_STREAMING) {
        if (err_out != NULL && err_out_len > 0) {
            if (cur_state == DC_PW_STATE_CONNECTING) {
                snprintf(err_out, err_out_len, "Timed out waiting for PipeWire stream connection");
            } else {
                snprintf(
                    err_out,
                    err_out_len,
                    "%s",
                    h->error_msg[0] ? h->error_msg : "PipeWire stream error"
                );
            }
        }
        pw_stream_disconnect(h->stream);
        pw_stream_destroy(h->stream);
        h->stream = NULL;
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_stop(h->loop);
        pw_thread_loop_destroy(h->loop);
        close(h->event_fd);
        free(h);
        return NULL;
    }

    pw_thread_loop_unlock(h->loop);
    return h;
}

int dc_pw_set_active(dc_pw_handle *h, bool active) {
    if (h == NULL || h->loop == NULL || h->stream == NULL) {
        return -EINVAL;
    }
    pw_thread_loop_lock(h->loop);
    int res = pw_stream_set_active(h->stream, active);
    pw_thread_loop_unlock(h->loop);
    return res;
}

int dc_pw_get_event_fd(const dc_pw_handle *h) {
    if (h == NULL) {
        return -1;
    }
    return h->event_fd;
}

int dc_pw_get_state(const dc_pw_handle *h) {
    if (h == NULL) {
        return DC_PW_STATE_ERROR;
    }
    return atomic_load_explicit(&h->state, memory_order_acquire);
}

uint32_t dc_pw_get_negotiated_rate(const dc_pw_handle *h) {
    if (h == NULL) {
        return 48000;
    }
    return atomic_load_explicit(&h->negotiated_rate, memory_order_acquire);
}

void dc_pw_get_error(dc_pw_handle *h, char *buf, size_t len) {
    if (buf == NULL || len == 0) {
        return;
    }
    buf[0] = '\0';
    if (h == NULL || h->loop == NULL) {
        return;
    }
    pw_thread_loop_lock(h->loop);
    snprintf(buf, len, "%s", h->error_msg);
    pw_thread_loop_unlock(h->loop);
}

void dc_pw_destroy(dc_pw_handle *h) {
    if (h == NULL) {
        return;
    }
    if (h->loop != NULL) {
        pw_thread_loop_lock(h->loop);
        if (h->stream != NULL) {
            pw_stream_disconnect(h->stream);
            pw_stream_destroy(h->stream);
            h->stream = NULL;
        }
        pw_thread_loop_unlock(h->loop);
        pw_thread_loop_stop(h->loop);
        pw_thread_loop_destroy(h->loop);
        h->loop = NULL;
    }
    if (h->event_fd >= 0) {
        close(h->event_fd);
        h->event_fd = -1;
    }
    free(h);
}
