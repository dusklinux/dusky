/* Dusky Audio Studio: 48 kHz Dusky Noise Cancellation (ONNX Runtime C API).
 *
 * Lifecycle:
 *   - Call dusky_nc_init() once at startup before creating PipeWire streams.
 *     Failure is non-fatal (returns -1, leaves dusky_nc_is_available() == false).
 *   - Call dusky_nc_submit_mic(), dusky_nc_poll_mic(), and dusky_nc_cancel_mic()
 *     from the PipeWire RT capture callback: all three are wait-free,
 *     non-blocking, and allocation-free.
 *   - Call dusky_nc_shutdown() once at exit strictly AFTER all PipeWire streams
 *     have been destroyed.
 */
#ifndef DUSKY_NC_H
#define DUSKY_NC_H

#include <stdbool.h>
#include <stdint.h>

#define DUSKY_NC_FRAME_SAMPLES 480
#define DUSKY_NC_DEFAULT_PIPE_DEPTH 3
#define DUSKY_NC_MAX_PIPE_DEPTH 12
#define DUSKY_NC_DEFAULT_DELAY_FRAMES 5
#define DUSKY_NC_MAX_DELAY_FRAMES 12

int dusky_nc_init(void);
void dusky_nc_shutdown(void);
bool dusky_nc_is_available(void);
int dusky_nc_delay_frames(void);
void dusky_nc_submit_mic(uint64_t seq, uint32_t gen, const float pcm[DUSKY_NC_FRAME_SAMPLES]);
bool dusky_nc_poll_mic(uint64_t expected_seq, uint32_t expected_gen, float out_pcm[DUSKY_NC_FRAME_SAMPLES]);
void dusky_nc_cancel_mic(uint32_t next_gen);

#endif /* DUSKY_NC_H */
