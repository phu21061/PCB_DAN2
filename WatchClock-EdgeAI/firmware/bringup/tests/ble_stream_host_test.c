#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "services/ble_protocol.h"
#include "services/ble_stream.h"

static struct bmi260_fifo_sample make_sample(uint64_t idx, int16_t seed, bool ts_valid)
{
	struct bmi260_fifo_sample s;
	memset(&s, 0, sizeof(s));
	s.accel[0] = (int16_t)(seed + 1);
	s.accel[1] = (int16_t)(-seed - 2);
	s.accel[2] = (int16_t)(16384 - seed);
	s.gyro[0] = (int16_t)(seed * 3);
	s.gyro[1] = (int16_t)(-seed * 5);
	s.gyro[2] = (int16_t)(seed * 7);
	s.sample_index = idx;
	s.sensor_time_ext = idx * 128ULL;
	s.timestamp_us = ts_valid ? (1000000ULL + idx * 5000ULL) : 0ULL;
	s.sensors = BMI260_FIFO_SAMPLE_ACC | BMI260_FIFO_SAMPLE_GYR;
	s.timestamp_valid = ts_valid;
	return s;
}

static void test_full_200hz_stream_and_tail_flush(void)
{
	struct ble_imu_batch_pkt slots[32];
	struct ble_stream_ctx ctx;
	assert(ble_stream_init(&ctx, slots, 32) == 0);
	assert(ble_stream_start_session(&ctx, 7, BLE_LABEL_HEEL_STRIKE, 1000ULL) == 0);

	/* Feed 37 samples in realistic uneven FIFO bursts (8 + 12 + 10 + 7). */
	struct bmi260_fifo_sample batch[12];
	uint64_t idx = 500ULL;
	const size_t bursts[] = {8U, 12U, 10U, 7U};
	for (size_t b = 0U; b < 4U; ++b) {
		for (size_t i = 0U; i < bursts[b]; ++i) {
			batch[i] = make_sample(idx, (int16_t)(idx - 500ULL), true);
			idx++;
		}
		assert(ble_stream_ingest_samples(&ctx, batch, bursts[b], 345U, false) == 0);
	}

	/* 30 full samples = 3 batches queued; 7 samples waiting in staging. */
	assert(ctx.count == 3U);
	assert(ctx.staging_active);
	assert(ctx.staging.sample_count == 7U);
	assert(ble_stream_request_stop(&ctx) == 0);
	assert(ctx.count == 4U);
	assert(!ctx.staging_active);

	uint32_t expected_seq = 0U;
	uint64_t expected_first_idx = 500ULL;
	while (ctx.count > 0U) {
		const struct ble_imu_batch_pkt *pkt = ble_stream_peek_tx(&ctx);
		assert(pkt != NULL);
		assert(pkt->seq_num == expected_seq);
		assert(pkt->session_id == 7U);
		assert(pkt->label_id == BLE_LABEL_HEEL_STRIKE);
		assert(pkt->gps_speed_cms == 345U);
		assert(pkt->first_sample_index == expected_first_idx);
		assert(pkt->t0_us == (1000000ULL + expected_first_idx * 5000ULL));
		assert((pkt->flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) != 0U);

		if (expected_seq < 3U) {
			assert(pkt->sample_count == 10U);
			assert((pkt->flags & BLE_BATCH_FLAG_TAIL_LAST_PKT) == 0U);
		} else {
			assert(pkt->sample_count == 7U);
			assert((pkt->flags & BLE_BATCH_FLAG_TAIL_LAST_PKT) != 0U);
			/* Unused tail rows must stay zeroed. */
			for (size_t z = 7U; z < 10U; ++z) {
				for (size_t a = 0U; a < 6U; ++a) {
					assert(pkt->samples[z][a] == 0);
				}
			}
		}

		for (size_t k = 0U; k < pkt->sample_count; ++k) {
			const struct bmi260_fifo_sample ref =
				make_sample(expected_first_idx + k,
					    (int16_t)((expected_first_idx + k) - 500ULL), true);
			assert(pkt->samples[k][0] == ref.accel[0]);
			assert(pkt->samples[k][1] == ref.accel[1]);
			assert(pkt->samples[k][2] == ref.accel[2]);
			assert(pkt->samples[k][3] == ref.gyro[0]);
			assert(pkt->samples[k][4] == ref.gyro[1]);
			assert(pkt->samples[k][5] == ref.gyro[2]);
		}

		ble_stream_commit_tx(&ctx, 7U);
		expected_first_idx += pkt->sample_count;
		expected_seq++;
	}

	struct ble_stop_summary_pkt summary;
	assert(ble_stream_check_stop_complete(&ctx, 2500ULL, 1U, 2U, &summary));
	assert(summary.session_id == 7U);
	assert(summary.total_batches_generated == 4U);
	assert(summary.total_samples_generated == 37U);
	assert(summary.total_dropped_batches == 0U);
	assert(summary.fifo_overflow_count == 1U);
	assert(summary.i2c_error_count == 2U);
	assert(summary.duration_ms == 1500U);
	assert(ctx.stats.samples_produced == 37U);
	assert(ctx.stats.samples_enqueued == 37U);
	assert(ctx.stats.samples_sent == 37U);
	assert(ctx.stats.dropped_samples == 0U);
}

static void test_queue_overflow_preserves_oldest_and_accounts_drops(void)
{
	struct ble_imu_batch_pkt slots[4];
	struct ble_stream_ctx ctx;
	assert(ble_stream_init(&ctx, slots, 4) == 0);
	assert(ble_stream_start_session(&ctx, 11, BLE_LABEL_FOREFOOT_STRIKE, 100ULL) == 0);

	/* 60 samples = 6 batches, capacity = 4 -> 4 enqueued, 2 dropped without overwrite. */
	struct bmi260_fifo_sample s[60];
	for (size_t i = 0U; i < 60U; ++i) {
		s[i] = make_sample(i, (int16_t)i, true);
	}
	assert(ble_stream_ingest_samples(&ctx, s, 60U, BLE_GPS_SPEED_INVALID, false) == 0);
	assert(ctx.count == 4U);
	assert(ctx.stats.high_watermark == 4U);
	assert(ctx.stats.queue_overflow == 2U);
	assert(ctx.stats.dropped_batches == 2U);
	assert(ctx.stats.dropped_samples == 20U);

	/* Oldest queued batches (seq 0..3) must remain intact! */
	for (uint32_t seq = 0U; seq < 4U; ++seq) {
		const struct ble_imu_batch_pkt *pkt = ble_stream_peek_tx(&ctx);
		assert(pkt != NULL);
		assert(pkt->seq_num == seq);
		assert(pkt->first_sample_index == seq * 10ULL);
		ble_stream_commit_tx(&ctx, 11U);
	}

	/* Next batch after recovery must flag the prior gap / drop count. */
	struct bmi260_fifo_sample tail[10];
	for (size_t i = 0U; i < 10U; ++i) {
		tail[i] = make_sample(60U + i, (int16_t)(60U + i), true);
	}
	assert(ble_stream_ingest_samples(&ctx, tail, 10U, 412U, false) == 0);
	const struct ble_imu_batch_pkt *after = ble_stream_peek_tx(&ctx);
	assert(after != NULL);
	assert((after->flags & BLE_BATCH_FLAG_FIFO_OVERFLOW) != 0U);
	assert(after->dropped_batches == 2U);
}

static void test_timestamp_invalid_and_index_gap_splits(void)
{
	struct ble_imu_batch_pkt slots[16];
	struct ble_stream_ctx ctx;
	assert(ble_stream_init(&ctx, slots, 16) == 0);
	assert(ble_stream_start_session(&ctx, 3, BLE_LABEL_WALK, 0ULL) == 0);

	/* 3 valid -> 2 invalid -> 2 valid with index jump. */
	struct bmi260_fifo_sample s[7];
	s[0] = make_sample(10ULL, 10, true);
	s[1] = make_sample(11ULL, 11, true);
	s[2] = make_sample(12ULL, 12, true);
	s[3] = make_sample(13ULL, 13, false);
	s[4] = make_sample(14ULL, 14, false);
	s[5] = make_sample(20ULL, 20, true); /* index jump! */
	s[6] = make_sample(21ULL, 21, true);

	assert(ble_stream_ingest_samples(&ctx, s, 7U, BLE_GPS_SPEED_INVALID, false) == 0);
	assert(ctx.stats.split_batches == 2U);
	assert(ctx.stats.untimestamped_samples == 2U);
	assert(ble_stream_request_stop(&ctx) == 0);
	assert(ctx.count == 3U);

	const struct ble_imu_batch_pkt *p0 = ble_stream_peek_tx(&ctx);
	assert(p0->sample_count == 3U && (p0->flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) != 0U);
	ble_stream_commit_tx(&ctx, 3U);

	const struct ble_imu_batch_pkt *p1 = ble_stream_peek_tx(&ctx);
	assert(p1->sample_count == 2U && (p1->flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) == 0U);
	assert(p1->t0_us == 0ULL);
	ble_stream_commit_tx(&ctx, 3U);

	const struct ble_imu_batch_pkt *p2 = ble_stream_peek_tx(&ctx);
	assert(p2->sample_count == 2U && p2->first_sample_index == 20ULL);
	assert((p2->flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) != 0U);
	assert((p2->flags & BLE_BATCH_FLAG_TAIL_LAST_PKT) != 0U);
	ble_stream_commit_tx(&ctx, 3U);
	assert(ctx.stats.samples_sent == 7U);
}

static void test_disconnect_reconnect_and_session_isolation(void)
{
	struct ble_imu_batch_pkt slots[8];
	struct ble_stream_ctx ctx;
	assert(ble_stream_init(&ctx, slots, 8) == 0);
	assert(ble_stream_start_session(&ctx, 1, BLE_LABEL_HEEL_STRIKE, 50ULL) == 0);

	struct bmi260_fifo_sample s[10];
	for (size_t i = 0U; i < 10U; ++i) {
		s[i] = make_sample(i, (int16_t)i, true);
	}
	assert(ble_stream_ingest_samples(&ctx, s, 10U, 100U, false) == 0);

	/* Simulated disconnect/TX failure before commit must NOT drop packet. */
	const struct ble_imu_batch_pkt *pkt = ble_stream_peek_tx(&ctx);
	assert(pkt != NULL && pkt->session_id == 1U);
	ble_stream_record_tx_error(&ctx);
	assert(ctx.count == 1U);
	assert(ctx.stats.tx_errors == 1U);

	/* Stale commit from old session_id must be ignored after session restart! */
	assert(ble_stream_start_session(&ctx, 2, BLE_LABEL_FOREFOOT_STRIKE, 200ULL) == 0);
	assert(ctx.count == 0U);
	assert(ctx.stats.tx_errors == 0U);
	for (size_t i = 0U; i < 10U; ++i) {
		s[i] = make_sample(100U + i, (int16_t)i, true);
	}
	assert(ble_stream_ingest_samples(&ctx, s, 10U, 200U, false) == 0);
	assert(ctx.count == 1U);
	ble_stream_commit_tx(&ctx, 1U); /* Old session_id=1 must NOT pop session 2! */
	assert(ctx.count == 1U);
	ble_stream_commit_tx(&ctx, 2U);
	assert(ctx.count == 0U);
}

static void test_fragmentation_reassembly(void)
{
	struct ble_imu_batch_pkt pkt;
	ble_imu_batch_init(&pkt, 0x123456ABU, 9U, BLE_LABEL_SYNC_GESTURE, 555U, 0U, false, true);
	for (size_t i = 0U; i < 10U; ++i) {
		struct bmi260_fifo_sample s = make_sample(2000ULL + i, (int16_t)(i - 32000), true);
		if (i == 9U) {
			s.gyro[2] = 32767;
		}
		assert(ble_imu_batch_append_sample(&pkt, &s, NULL, NULL) == 0);
	}
	assert(ble_imu_batch_finalize(&pkt, false) == 0);

	/* Test both default MTU=23 (payload=20 -> 9 frags) and MTU=67 (payload=64 -> 3 frags). */
	const uint16_t payloads[] = {20U, 64U};
	for (size_t p = 0U; p < 2U; ++p) {
		uint8_t reassembled[BLE_IMU_BATCH_PKT_BYTES];
		size_t offset = 0U;
		uint8_t total_frags = 0U;
		uint8_t frag_buf[64];
		for (uint8_t f = 0U;; ++f) {
			uint16_t frag_len = 0U;
			assert(ble_stream_build_fragment(&pkt, payloads[p], f, frag_buf,
							 sizeof(frag_buf), &frag_len,
							 &total_frags) == 0);
			assert(frag_len > sizeof(struct ble_frag_hdr));
			assert(frag_len <= payloads[p]);
			assert(frag_buf[0] == (uint8_t)(pkt.seq_num & 0xFFU));
			assert(((frag_buf[1] >> 4U) & 0x0FU) == f);
			assert((frag_buf[1] & 0x0FU) == total_frags);

			const size_t body_len = frag_len - sizeof(struct ble_frag_hdr);
			assert(offset + body_len <= sizeof(reassembled));
			memcpy(reassembled + offset, frag_buf + sizeof(struct ble_frag_hdr), body_len);
			offset += body_len;
			if ((uint8_t)(f + 1U) >= total_frags) {
				break;
			}
		}
		assert(offset == BLE_IMU_BATCH_PKT_BYTES);
		assert(memcmp(reassembled, &pkt, BLE_IMU_BATCH_PKT_BYTES) == 0);
	}
}

static void test_abort_session_resets_flushing_and_prevents_leak(void)
{
	struct ble_imu_batch_pkt slots[8];
	struct ble_stream_ctx ctx;
	assert(ble_stream_init(&ctx, slots, 8) == 0);
	assert(ble_stream_start_session(&ctx, 30, BLE_LABEL_WALK, 100ULL) == 0);

	struct bmi260_fifo_sample s[14];
	for (size_t i = 0U; i < 14U; ++i) {
		s[i] = make_sample(i, (int16_t)i, true);
	}
	assert(ble_stream_ingest_samples(&ctx, s, 14U, 100U, false) == 0);
	assert(ble_stream_request_stop(&ctx) == 0);
	assert(ctx.state == BLE_STREAM_FLUSHING);
	assert(ctx.count == 2U);

	/* Simulates disconnect/error before tail flush completes. */
	ble_stream_abort_session(&ctx);
	assert(ctx.state == BLE_STREAM_IDLE);
	assert(ctx.count == 0U);
	assert(!ctx.staging_active);

	/* Starting a subsequent session sees zero leaked batches from session 30. */
	assert(ble_stream_start_session(&ctx, 31, BLE_LABEL_HEEL_STRIKE, 500ULL) == 0);
	assert(ctx.count == 0U);
	assert(ble_stream_peek_tx(&ctx) == NULL);
}

int main(void)
{
	test_full_200hz_stream_and_tail_flush();
	test_queue_overflow_preserves_oldest_and_accounts_drops();
	test_timestamp_invalid_and_index_gap_splits();
	test_disconnect_reconnect_and_session_isolation();
	test_fragmentation_reassembly();
	test_abort_session_resets_flushing_and_prevents_leak();
	printf("ble_stream_host_test PASS (6 test suites passed)\n");
	return 0;
}
