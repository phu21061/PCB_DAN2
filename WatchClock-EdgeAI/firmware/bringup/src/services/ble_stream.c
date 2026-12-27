#include "services/ble_stream.h"

#include <errno.h>
#include <string.h>

static int ble_stream_enqueue_pkt(struct ble_stream_ctx *ctx,
				  const struct ble_imu_batch_pkt *pkt)
{
	if (ctx->count >= ctx->capacity) {
		/* Bounded buffer full: reject new batch without silently overwriting queued data. */
		ctx->stats.queue_overflow++;
		ctx->stats.dropped_batches++;
		ctx->stats.dropped_samples += pkt->sample_count;
		ctx->pending_fifo_gap = true;
		return -ENOSPC;
	}

	ctx->slots[ctx->tail] = *pkt;
	ctx->tail = (uint16_t)((ctx->tail + 1U) % ctx->capacity);
	ctx->count++;
	if (ctx->count > ctx->stats.high_watermark) {
		ctx->stats.high_watermark = ctx->count;
	}
	ctx->stats.batches_enqueued++;
	ctx->stats.samples_enqueued += pkt->sample_count;
	return 0;
}

static void ble_stream_flush_staging(struct ble_stream_ctx *ctx, bool is_tail_last)
{
	if (!ctx->staging_active || ctx->staging.sample_count == 0U) {
		ctx->staging_active = false;
		return;
	}
	(void)ble_imu_batch_finalize(&ctx->staging, is_tail_last);
	if (ble_stream_enqueue_pkt(ctx, &ctx->staging) != 0) {
		/* Dropped count already accounted inside ble_stream_enqueue_pkt(). */
	}
	ctx->staging_active = false;
}

int ble_stream_init(struct ble_stream_ctx *ctx,
		    struct ble_imu_batch_pkt *backing_slots,
		    uint16_t capacity)
{
	if (ctx == NULL || backing_slots == NULL || capacity == 0U) {
		return -EINVAL;
	}
	memset(ctx, 0, sizeof(*ctx));
	ctx->slots = backing_slots;
	ctx->capacity = capacity;
	ctx->state = BLE_STREAM_IDLE;
	return 0;
}

int ble_stream_start_session(struct ble_stream_ctx *ctx,
			     uint16_t session_id,
			     uint8_t initial_label,
			     uint64_t now_ms)
{
	if (ctx == NULL || ctx->slots == NULL || ctx->capacity == 0U) {
		return -EINVAL;
	}

	/* Reset ring indices, staging batch, and counters cleanly so sessions never mix. */
	ctx->head = 0U;
	ctx->tail = 0U;
	ctx->count = 0U;
	memset(&ctx->staging, 0, sizeof(ctx->staging));
	ctx->staging_active = false;
	memset(&ctx->stats, 0, sizeof(ctx->stats));

	ctx->session_id = session_id;
	ctx->current_label = initial_label;
	ctx->next_seq_num = 0U;
	ctx->session_start_sample_index = 0ULL;
	ctx->start_sample_index_captured = false;
	ctx->session_start_ms = now_ms;
	ctx->pending_event_mark = false;
	ctx->pending_fifo_gap = false;
	ctx->state = BLE_STREAM_RECORDING;
	return 0;
}

int ble_stream_set_label(struct ble_stream_ctx *ctx, uint8_t label_id)
{
	if (ctx == NULL) {
		return -EINVAL;
	}
	if (ctx->state != BLE_STREAM_RECORDING) {
		return -EACCES;
	}
	if (ctx->current_label != label_id && ctx->staging_active) {
		/* Flush current batch before switching label so label boundaries stay clean. */
		ctx->stats.split_batches++;
		ble_stream_flush_staging(ctx, false);
	}
	ctx->current_label = label_id;
	return 0;
}

int ble_stream_mark_event(struct ble_stream_ctx *ctx)
{
	if (ctx == NULL) {
		return -EINVAL;
	}
	if (ctx->state != BLE_STREAM_RECORDING) {
		return -EACCES;
	}
	if (ctx->staging_active) {
		ctx->staging.flags |= BLE_BATCH_FLAG_EVENT_MARK;
	} else {
		ctx->pending_event_mark = true;
	}
	return 0;
}

int ble_stream_ingest_samples(struct ble_stream_ctx *ctx,
			      const struct bmi260_fifo_sample *samples,
			      size_t sample_count,
			      uint16_t gps_speed_cms,
			      bool fifo_overflow_seen)
{
	if (ctx == NULL || (samples == NULL && sample_count != 0U)) {
		return -EINVAL;
	}
	if (ctx->state != BLE_STREAM_RECORDING) {
		return 0;
	}
	if (sample_count == 0U) {
		if (fifo_overflow_seen) {
			ctx->pending_fifo_gap = true;
		}
		return 0;
	}

	ctx->stats.samples_produced += (uint32_t)sample_count;
	bool overflow_flag = fifo_overflow_seen || ctx->pending_fifo_gap;
	ctx->pending_fifo_gap = false;

	for (size_t i = 0U; i < sample_count; ++i) {
		const struct bmi260_fifo_sample *s = &samples[i];
		if (!ctx->start_sample_index_captured) {
			ctx->session_start_sample_index = s->sample_index;
			ctx->start_sample_index_captured = true;
		}
		if (!s->timestamp_valid) {
			ctx->stats.untimestamped_samples++;
		}

		if (!ctx->staging_active) {
			ble_imu_batch_init(&ctx->staging, ctx->next_seq_num++,
					   ctx->session_id, ctx->current_label,
					   gps_speed_cms, ctx->stats.dropped_batches,
					   overflow_flag, ctx->pending_event_mark);
			ctx->staging_active = true;
			overflow_flag = false;
			ctx->pending_event_mark = false;
		}

		bool acc_clip = false;
		bool gyr_clip = false;
		int ret = ble_imu_batch_append_sample(&ctx->staging, s,
						      &acc_clip, &gyr_clip);
		if (ret == -EXDEV) {
			/*
			 * Split cleanly on sample_index jump or timestamp_valid transition
			 * without discarding or modifying the new sample.
			 */
			ctx->stats.split_batches++;
			ble_stream_flush_staging(ctx, false);

			ble_imu_batch_init(&ctx->staging, ctx->next_seq_num++,
					   ctx->session_id, ctx->current_label,
					   gps_speed_cms, ctx->stats.dropped_batches,
					   overflow_flag, ctx->pending_event_mark);
			ctx->staging_active = true;
			overflow_flag = false;
			ctx->pending_event_mark = false;
			ret = ble_imu_batch_append_sample(&ctx->staging, s,
							  &acc_clip, &gyr_clip);
		}
		if (ret != 0) {
			ctx->stats.dropped_samples++;
			continue;
		}
		if (acc_clip) {
			ctx->stats.acc_clipping_samples++;
		}
		if (gyr_clip) {
			ctx->stats.gyr_clipping_samples++;
		}

		if (ctx->staging.sample_count >= BLE_IMU_BATCH_MAX_SAMPLES) {
			ble_stream_flush_staging(ctx, false);
		}
	}
	return 0;
}

int ble_stream_request_stop(struct ble_stream_ctx *ctx)
{
	if (ctx == NULL) {
		return -EINVAL;
	}
	if (ctx->state == BLE_STREAM_IDLE) {
		return -EALREADY;
	}
	if (ctx->state == BLE_STREAM_FLUSHING) {
		return 0;
	}

	ctx->state = BLE_STREAM_FLUSHING;
	if (ctx->staging_active && ctx->staging.sample_count > 0U) {
		ble_stream_flush_staging(ctx, true);
	} else if (ctx->count > 0U) {
		/* Mark the last queued batch as tail when no partial batch remained. */
		const uint16_t last_idx = (ctx->tail == 0U)
						  ? (uint16_t)(ctx->capacity - 1U)
						  : (uint16_t)(ctx->tail - 1U);
		ctx->slots[last_idx].flags |= BLE_BATCH_FLAG_TAIL_LAST_PKT;
	}
	return 0;
}

void ble_stream_abort_session(struct ble_stream_ctx *ctx)
{
	if (ctx == NULL || ctx->state == BLE_STREAM_IDLE) {
		return;
	}
	ctx->head = 0U;
	ctx->tail = 0U;
	ctx->count = 0U;
	memset(&ctx->staging, 0, sizeof(ctx->staging));
	ctx->staging_active = false;
	ctx->pending_event_mark = false;
	ctx->pending_fifo_gap = false;
	ctx->state = BLE_STREAM_IDLE;
}

const struct ble_imu_batch_pkt *ble_stream_peek_tx(const struct ble_stream_ctx *ctx)
{
	if (ctx == NULL || ctx->count == 0U) {
		return NULL;
	}
	return &ctx->slots[ctx->head];
}

void ble_stream_commit_tx(struct ble_stream_ctx *ctx, uint16_t session_id_expected)
{
	if (ctx == NULL || ctx->count == 0U) {
		return;
	}
	if (ctx->slots[ctx->head].session_id != session_id_expected) {
		return;
	}
	ctx->stats.batches_sent++;
	ctx->stats.samples_sent += ctx->slots[ctx->head].sample_count;
	ctx->head = (uint16_t)((ctx->head + 1U) % ctx->capacity);
	ctx->count--;
}

void ble_stream_record_tx_error(struct ble_stream_ctx *ctx)
{
	if (ctx != NULL) {
		ctx->stats.tx_errors++;
	}
}

bool ble_stream_check_stop_complete(struct ble_stream_ctx *ctx,
				    uint64_t now_ms,
				    uint32_t fifo_overflow_count,
				    uint32_t i2c_error_count,
				    struct ble_stop_summary_pkt *summary_out)
{
	if (ctx == NULL || ctx->state != BLE_STREAM_FLUSHING || ctx->count != 0U) {
		return false;
	}
	ctx->stats.fifo_overflow_count = fifo_overflow_count;
	ctx->stats.i2c_error_count = i2c_error_count;

	if (summary_out != NULL) {
		memset(summary_out, 0, sizeof(*summary_out));
		summary_out->rsp_type = BLE_RSP_STOP_SUMMARY;
		summary_out->proto_ver = BLE_PROTO_VERSION;
		summary_out->session_id = ctx->session_id;
		summary_out->total_batches_generated = ctx->stats.batches_enqueued;
		summary_out->total_samples_generated = ctx->stats.samples_produced;
		summary_out->total_dropped_batches = ctx->stats.dropped_batches;
		summary_out->fifo_overflow_count = fifo_overflow_count;
		summary_out->i2c_error_count = i2c_error_count;
		summary_out->acc_clipping_samples = ctx->stats.acc_clipping_samples;
		summary_out->gyr_clipping_samples = ctx->stats.gyr_clipping_samples;
		summary_out->untimestamped_samples = ctx->stats.untimestamped_samples;
		summary_out->duration_ms = (now_ms >= ctx->session_start_ms)
						   ? (uint32_t)(now_ms - ctx->session_start_ms)
						   : 0U;
	}
	ctx->state = BLE_STREAM_IDLE;
	return true;
}

int ble_stream_build_fragment(const struct ble_imu_batch_pkt *pkt,
			      uint16_t effective_att_payload,
			      uint8_t frag_idx,
			      uint8_t *out_buf,
			      size_t out_cap,
			      uint16_t *out_len,
			      uint8_t *frag_total_out)
{
	if (pkt == NULL || out_buf == NULL || out_len == NULL ||
	    effective_att_payload <= sizeof(struct ble_frag_hdr)) {
		return -EINVAL;
	}
	const size_t chunk_cap = effective_att_payload - sizeof(struct ble_frag_hdr);
	const size_t total_frags = (BLE_IMU_BATCH_PKT_BYTES + chunk_cap - 1U) / chunk_cap;
	if (total_frags == 0U || total_frags > 15U || (size_t)frag_idx >= total_frags) {
		return -ERANGE;
	}
	const size_t offset = (size_t)frag_idx * chunk_cap;
	const size_t remaining = BLE_IMU_BATCH_PKT_BYTES - offset;
	const size_t chunk_len = (remaining < chunk_cap) ? remaining : chunk_cap;
	const size_t needed = sizeof(struct ble_frag_hdr) + chunk_len;
	if (out_cap < needed) {
		return -ENOSPC;
	}

	struct ble_frag_hdr hdr = {
		.seq_low = (uint8_t)(pkt->seq_num & 0xFFU),
		.frag_info = (uint8_t)(((frag_idx & 0x0FU) << 4U) | (total_frags & 0x0FU)),
	};
	memcpy(out_buf, &hdr, sizeof(hdr));
	memcpy(out_buf + sizeof(hdr), ((const uint8_t *)pkt) + offset, chunk_len);
	*out_len = (uint16_t)needed;
	if (frag_total_out != NULL) {
		*frag_total_out = (uint8_t)total_frags;
	}
	return 0;
}
