#ifndef WATCH_CLOCK_BLE_STREAM_H_
#define WATCH_CLOCK_BLE_STREAM_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "drivers/bmi260_fifo.h"
#include "services/ble_protocol.h"

enum ble_stream_session_state {
	BLE_STREAM_IDLE = 0,
	BLE_STREAM_RECORDING = 1,
	BLE_STREAM_FLUSHING = 2,
};

struct ble_stream_stats {
	uint32_t samples_produced;
	uint32_t samples_enqueued;
	uint32_t samples_sent;
	uint32_t dropped_samples;
	uint32_t dropped_batches;
	uint32_t queue_overflow;
	uint32_t high_watermark;
	uint32_t tx_errors;
	uint32_t batches_enqueued;
	uint32_t batches_sent;
	uint32_t acc_clipping_samples;
	uint32_t gyr_clipping_samples;
	uint32_t untimestamped_samples;
	uint32_t split_batches;
	uint32_t fifo_overflow_count;
	uint32_t i2c_error_count;
};

struct ble_stream_ctx {
	struct ble_imu_batch_pkt *slots;
	uint16_t capacity;
	uint16_t head;
	uint16_t tail;
	uint16_t count;

	enum ble_stream_session_state state;
	uint16_t session_id;
	uint8_t current_label;
	uint32_t next_seq_num;
	uint64_t session_start_sample_index;
	bool start_sample_index_captured;
	uint64_t session_start_ms;
	bool pending_event_mark;
	bool pending_fifo_gap;

	struct ble_imu_batch_pkt staging;
	bool staging_active;

	struct ble_stream_stats stats;
};

int ble_stream_init(struct ble_stream_ctx *ctx,
		    struct ble_imu_batch_pkt *backing_slots,
		    uint16_t capacity);

int ble_stream_start_session(struct ble_stream_ctx *ctx,
			     uint16_t session_id,
			     uint8_t initial_label,
			     uint64_t now_ms);

int ble_stream_set_label(struct ble_stream_ctx *ctx, uint8_t label_id);

int ble_stream_mark_event(struct ble_stream_ctx *ctx);

/*
 * Ingest FIFO samples in strict FIFO consumer context (non-blocking, static memory).
 * Preserves raw int16 ACC/GYR, sample_index, timestamp_us, and timestamp_valid.
 */
int ble_stream_ingest_samples(struct ble_stream_ctx *ctx,
			      const struct bmi260_fifo_sample *samples,
			      size_t sample_count,
			      uint16_t gps_speed_cms,
			      bool fifo_overflow_seen);

int ble_stream_request_stop(struct ble_stream_ctx *ctx);
void ble_stream_abort_session(struct ble_stream_ctx *ctx);

/* Peek / pop completed batches for BLE TX thread; pop commits only after TX succeeds. */
const struct ble_imu_batch_pkt *ble_stream_peek_tx(const struct ble_stream_ctx *ctx);
void ble_stream_commit_tx(struct ble_stream_ctx *ctx, uint16_t session_id_expected);
void ble_stream_record_tx_error(struct ble_stream_ctx *ctx);

/* Returns true once when FLUSHING has drained all batches and STOP_SUMMARY is populated. */
bool ble_stream_check_stop_complete(struct ble_stream_ctx *ctx,
				    uint64_t now_ms,
				    uint32_t fifo_overflow_count,
				    uint32_t i2c_error_count,
				    struct ble_stop_summary_pkt *summary_out);

/* Fragment a 148-byte batch packet when effective ATT payload < 148 bytes. */
int ble_stream_build_fragment(const struct ble_imu_batch_pkt *pkt,
			      uint16_t effective_att_payload,
			      uint8_t frag_idx,
			      uint8_t *out_buf,
			      size_t out_cap,
			      uint16_t *out_len,
			      uint8_t *frag_total_out);

#endif /* WATCH_CLOCK_BLE_STREAM_H_ */
