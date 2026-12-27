#include <assert.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "drivers/bmi260_fifo.h"

static void test_odr_ticks_per_sample(void)
{
	assert(bmi260_sensor_time_ticks_per_sample(50U) == 512U);
	assert(bmi260_sensor_time_ticks_per_sample(100U) == 256U);
	assert(bmi260_sensor_time_ticks_per_sample(200U) == 128U);
	assert(bmi260_sensor_time_ticks_per_sample(400U) == 0U);
	assert(bmi260_sensor_time_ticks_per_sample(0U) == 0U);

	assert(bmi260_sensor_time_ticks_to_nom_us(128ULL) == 5000ULL);
	assert(bmi260_sensor_time_ticks_to_nom_us(256ULL) == 10000ULL);
	assert(bmi260_sensor_time_ticks_to_nom_us(512ULL) == 20000ULL);
	assert(bmi260_sensor_time_ticks_to_nom_us(BMI260_SENSOR_TIME_WRAP_TICKS) == 655360000ULL);
}

static void test_single_and_multi_rollover_all_odrs(void)
{
	const uint32_t odrs[] = {50U, 100U, 200U};
	for (size_t idx = 0U; idx < 3U; ++idx) {
		const uint32_t odr = odrs[idx];
		const uint32_t tps = bmi260_sensor_time_ticks_per_sample(odr);
		const uint32_t batch_frames = 10U;
		const uint32_t batch_ticks = batch_frames * tps;

		struct bmi260_sensor_time_tracker tracker;
		assert(bmi260_sensor_time_tracker_init(&tracker, odr) == 0);

		/* Start near wrap boundary and simulate > 35 minutes (3 full 24-bit rollovers). */
		uint64_t true_ticks = 0x00FFF800ULL;
		uint64_t mcu_us = 1000000ULL;
		enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;
		uint64_t ext = 0ULL;

		assert(bmi260_sensor_time_tracker_update(&tracker, (uint32_t)(true_ticks & 0xFFFFFFU),
							 batch_frames, mcu_us, &ev, &ext) == 0);
		assert(ev == BMI260_ST_EVENT_INIT);
		assert(ext == true_ticks);

		const uint64_t target_ticks = true_ticks + 3ULL * BMI260_SENSOR_TIME_WRAP_TICKS + 50000ULL;
		uint32_t expected_rollovers = 0U;
		while (true_ticks < target_ticks) {
			const uint32_t prev_raw = (uint32_t)(true_ticks & 0xFFFFFFU);
			true_ticks += batch_ticks;
			const uint32_t next_raw = (uint32_t)(true_ticks & 0xFFFFFFU);
			if (next_raw < prev_raw) {
				expected_rollovers++;
			}
			/* Simulate ~1.012% slower MCU clock + +/-1 tick Sensor Time jitter. */
			const uint64_t nom_batch_us = bmi260_sensor_time_ticks_to_nom_us(batch_ticks);
			mcu_us += (nom_batch_us * 98998ULL) / 100000ULL;

			assert(bmi260_sensor_time_tracker_update(&tracker, next_raw, batch_frames,
								 mcu_us, &ev, &ext) == 0);
			if (next_raw < prev_raw) {
				assert(ev == BMI260_ST_EVENT_ROLLOVER);
			} else {
				assert(ev == BMI260_ST_EVENT_OK);
			}
			assert(ext == true_ticks);
		}

		assert(expected_rollovers == 4U);
		assert(tracker.rollover_count == expected_rollovers);
		assert(tracker.reset_count == 0U);
		assert(tracker.discontinuity_count == 0U);
		assert(tracker.verified_frame_sum > 0ULL);
		assert(tracker.verified_tick_sum == tracker.verified_frame_sum * tps);
	}
}

static void test_rollover_vs_sensor_reset(void)
{
	struct bmi260_sensor_time_tracker tracker;
	enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;
	uint64_t ext = 0ULL;

	assert(bmi260_sensor_time_tracker_init(&tracker, 200U) == 0);

	/* Start mid-range: 0x500000 (~204.8 s) */
	assert(bmi260_sensor_time_tracker_update(&tracker, 0x500000U, 10U, 204800000ULL, &ev, &ext) == 0);
	assert(ev == BMI260_ST_EVENT_INIT);

	/* Normal step: +10 samples (+1280 ticks = 0x500) after 50 ms */
	assert(bmi260_sensor_time_tracker_update(&tracker, 0x500500U, 10U, 204850000ULL, &ev, &ext) == 0);
	assert(ev == BMI260_ST_EVENT_OK);
	assert(ext == 0x500500ULL);

	/* Sudden BMI260 reset back to 0x000280 after only 50 ms / 10 samples! */
	assert(bmi260_sensor_time_tracker_update(&tracker, 0x000280U, 10U, 204900000ULL, &ev, &ext) == 0);
	assert(ev == BMI260_ST_EVENT_SENSOR_RESET);
	assert(tracker.rollover_count == 0U);
	assert(tracker.reset_count == 1U);
	assert(tracker.discontinuity_count == 1U);
	/* Must NOT jump forward by ~450 seconds! */
	assert(ext == (0x500500ULL + 1280ULL));

	/* Second reset test even from upper half (0xD00000 -> 0x000100 after 50 ms) */
	assert(bmi260_sensor_time_tracker_init(&tracker, 200U) == 0);
	assert(bmi260_sensor_time_tracker_update(&tracker, 0xD00000U, 10U, 500000000ULL, &ev, &ext) == 0);
	assert(bmi260_sensor_time_tracker_update(&tracker, 0x000100U, 10U, 500050000ULL, &ev, &ext) == 0);
	assert(ev == BMI260_ST_EVENT_SENSOR_RESET);
	assert(tracker.rollover_count == 0U);
	assert(tracker.reset_count == 1U);
}

static void test_dataset_timestamp_sync_and_clock_drift(void)
{
	/*
	 * Simulate the exact PCB observation:
	 * - ODR = 200 Hz (128 ticks/sample, 5000 us nominal)
	 * - MCU clock ticks ~1.012% slower than BMI260 nominal (~-10020 ppm)
	 * - Variable I2C/RTOS read-end latency (2 ms .. 18 ms) including periodic OLED stalls
	 * - Run for 2100 seconds (> 35 min, 3 full 24-bit rollovers)
	 */
	struct bmi260_time_sync sync;
	assert(bmi260_time_sync_init(&sync, 200U) == 0);

	const double true_rate = 390.092848 / 394.041328; /* ~0.9899795 (-10020 ppm) */
	uint64_t true_st = 0x00FF0000ULL; /* Trigger first rollover early (~2.5 s) */
	const double mcu_base_us = 10000000.0;
	uint64_t prev_sample_index = 0ULL;
	uint64_t prev_st_ext = 0ULL;
	uint64_t prev_ts_us = 0ULL;
	bool has_prev = false;

	struct bmi260_fifo_sample samples[16];
	struct bmi260_fifo_result res;

	/* 42,000 batches x 10 samples = 420,000 samples (~2100 s = 35 minutes) */
	for (uint32_t batch = 0U; batch < 42000U; ++batch) {
		const size_t n = (batch % 17U == 0U) ? 11U : 10U;
		true_st += (uint64_t)n * 128ULL;

		/* Deterministic I2C read-end delay: 2 ms normal, 18 ms every 5th batch (OLED contention) */
		const uint64_t i2c_delay_us = (batch % 5U == 0U) ? 18000ULL : (2000ULL + (batch % 4U) * 1000ULL);
		const double elapsed_st_us = (double)(true_st - 0x00FF0000ULL) * 39.0625;
		const uint64_t mcu_read_end_us =
			(uint64_t)(mcu_base_us + elapsed_st_us * true_rate) + i2c_delay_us;

		memset(&res, 0, sizeof(res));
		memset(samples, 0, sizeof(samples));
		res.sample_count = n;
		res.timeline_frame_count = (uint32_t)n;
		res.sensor_time = (uint32_t)(true_st & BMI260_SENSOR_TIME_MASK);
		res.sensor_time_valid = true;

		enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;
		assert(bmi260_time_sync_process_batch(&sync, samples, &res, mcu_read_end_us, &ev) == 0);

		for (size_t i = 0U; i < n; ++i) {
			assert(samples[i].timestamp_valid);
			if (has_prev) {
				/* Strictly contiguous sample_index and exact 128 ticks/sample */
				assert(samples[i].sample_index == prev_sample_index + 1ULL);
				assert(samples[i].sensor_time_ext == prev_st_ext + 128ULL);
				/* Strictly monotonic MCU timestamp; never equal or backwards! */
				assert(samples[i].timestamp_us > prev_ts_us);
				const uint64_t dt_us = samples[i].timestamp_us - prev_ts_us;
				/* After initial lock, per-sample spacing stays tight around ~4950 us */
				if (batch > 200U) {
					assert(dt_us >= 3500ULL && dt_us <= 6500ULL);
				}
			}
			/* Samples in a batch must NEVER share the same timestamp */
			if (i > 0U) {
				assert(samples[i].timestamp_us > samples[i - 1U].timestamp_us);
				assert(samples[i].sensor_time_ext == samples[i - 1U].sensor_time_ext + 128ULL);
			}
			prev_sample_index = samples[i].sample_index;
			prev_st_ext = samples[i].sensor_time_ext;
			prev_ts_us = samples[i].timestamp_us;
			has_prev = true;
		}
	}

	struct bmi260_time_sync_snapshot snap;
	bmi260_time_sync_get_snapshot(&sync, &snap);
	assert(snap.valid);
	assert(snap.rate_locked);
	const uint32_t expected_rollovers = (uint32_t)(true_st >> 24U);
	assert(expected_rollovers >= 3U);
	assert(snap.rollover_count == expected_rollovers);
	assert(snap.reset_count == 0U);
	assert(snap.discontinuity_count == 0U);
	assert(snap.ticks_per_sample == 128U);
	/* Drift estimate must converge tightly to -10020 ppm (+/- 50 ppm) despite 18 ms I2C spikes! */
	assert(snap.drift_ppm >= -10070 && snap.drift_ppm <= -9970);
	assert(snap.mcu_sample_dt_us >= 4948U && snap.mcu_sample_dt_us <= 4952U);
	assert(snap.st_sample_dt_us == 5000U);

	/* Verify bidirectional mapping for video event synchronization (no GPS needed) */
	uint64_t mapped_mcu = 0ULL;
	uint64_t mapped_st = 0ULL;
	const uint64_t test_st = snap.anchor_sensor_time + 256000ULL; /* +10.0 s nominal */
	assert(bmi260_time_sync_map_st_to_mcu(&snap, test_st, &mapped_mcu) == 0);
	assert(bmi260_time_sync_map_mcu_to_st(&snap, mapped_mcu, &mapped_st) == 0);
	const int64_t roundtrip_err_ticks = (int64_t)mapped_st - (int64_t)test_st;
	assert(llabs(roundtrip_err_ticks) <= 1LL);

	printf("  [PASS] 35-min drift simulation: rollovers=%u drift_ppm=%d mcu_dt=%u us st_dt=%u us\n",
	       snap.rollover_count, snap.drift_ppm, snap.mcu_sample_dt_us, snap.st_sample_dt_us);
}

static void test_skip_frame_and_reset_epoch(void)
{
	struct bmi260_time_sync sync;
	assert(bmi260_time_sync_init(&sync, 200U) == 0);

	struct bmi260_fifo_sample samples[10];
	struct bmi260_fifo_result res;
	enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;

	/* Batch 0: 10 clean samples */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x400000U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1000000ULL, &ev) == 0);
	assert(samples[0].sample_index == 0ULL && samples[9].sample_index == 9ULL);
	assert(samples[9].timestamp_valid);

	/* Batch 1: 3 skipped frames + 10 samples -> sample_index jumps by 3, timestamps marked invalid */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.skip_frame_count = 1U;
	res.skipped_frames = 3U;
	res.timeline_frame_count = 13U;
	res.sensor_time = 0x400000U + 13U * 128U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1065000ULL, &ev) == 0);
	assert(samples[0].sample_index == 13ULL && samples[9].sample_index == 22ULL);
	assert(!samples[0].timestamp_valid && !samples[9].timestamp_valid);

	/* Batch 2: Sensor reset back to 0x000500 -> epoch increments, remains monotonic */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x000500U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1115000ULL, &ev) == 0);
	assert(ev == BMI260_ST_EVENT_SENSOR_RESET);
	struct bmi260_time_sync_snapshot snap;
	bmi260_time_sync_get_snapshot(&sync, &snap);
	assert(snap.sync_epoch == 2U);
	assert(snap.reset_count == 1U);
	assert(samples[0].sample_index == 23ULL);
	assert(samples[0].timestamp_valid);
	assert(samples[0].timestamp_us > 1000000ULL);
}

static void test_ts_failure_classification(void)
{
	struct bmi260_time_sync sync;
	struct bmi260_fifo_sample samples[10];
	struct bmi260_fifo_result res;
	enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;

	assert(bmi260_time_sync_init(&sync, 200U) == 0);

	/* Seed initial valid batch */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x100000U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1000000ULL, &ev) == 0);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_NONE);

	/* 1) Missing Sensor Time (clean frames, sensor_time_valid=false) */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time_valid = false;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1050000ULL, &ev) == 0);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_NO_ST);

	/* 2) Incomplete trailing bytes (even if sensor_time_valid was false/true) */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.incomplete_bytes = 4U;
	res.sensor_time_valid = false;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 1100000ULL, &ev) == 0);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_INCOMPLETE);

	/* Re-anchor cleanly before testing disc_frame vs disc_mcu */
	assert(bmi260_time_sync_init(&sync, 200U) == 0);
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x200000U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 2000000ULL, &ev) == 0);

	/* 3) DISC_MCU: frame ticks match (10*128=1280) -> frame_ok=true, MCU delayed +80ms -> mcu_ok=false */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x200000U + 1280U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 2130000ULL, &ev) == 0);
	assert(ev == BMI260_ST_EVENT_DISCONTINUITY);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_DISC_MCU);

	/* 4) DISC_FRAME: sensor time jumped too far for 10 frames (1280 -> 4000 ticks) */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.timeline_frame_count = 10U;
	res.sensor_time = 0x200500U + 4000U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 2180000ULL, &ev) == 0);
	assert(ev == BMI260_ST_EVENT_DISCONTINUITY);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_DISC_FRAME);

	/* 5) OTHER: skipped frames */
	memset(&res, 0, sizeof(res));
	res.sample_count = 10U;
	res.skip_frame_count = 1U;
	res.skipped_frames = 2U;
	res.timeline_frame_count = 12U;
	res.sensor_time = 0x200500U + 4000U + 12U * 128U;
	res.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &res, 2240000ULL, &ev) == 0);
	assert(bmi260_ts_classify_failure(&sync, samples, &res, ev, 0) == BMI260_TS_FAIL_OTHER);
}

static void test_multi_chunk_sensor_time_accumulation(void)
{
	/* Case 1: Chunk 1 has incomplete tail (no ST), Chunk 2 empties FIFO with ST -> valid 29 samples, stop cleanly. */
	struct bmi260_fifo_result total;
	struct bmi260_fifo_result chunk1;
	struct bmi260_fifo_result chunk2;
	bool have_prev = false;
	bool prev_incomp = false;
	bool prev_no_st = false;
	bool done = false;
	int exit_ret = -1;

	memset(&total, 0, sizeof(total));
	memset(&chunk1, 0, sizeof(chunk1));
	chunk1.sample_count = 19U;
	chunk1.timeline_frame_count = 19U;
	chunk1.incomplete_bytes = 8U;
	chunk1.sensor_time_valid = false;

	assert(bmi260_fifo_accumulate_chunk(&total, &chunk1, 0, 111ULL,
					    &have_prev, &prev_incomp, &prev_no_st,
					    &done, &exit_ret) == 0);
	assert(!done);
	assert(!total.sensor_time_valid);

	memset(&chunk2, 0, sizeof(chunk2));
	chunk2.sample_count = 10U;
	chunk2.timeline_frame_count = 10U;
	chunk2.incomplete_bytes = 0U;
	chunk2.sensor_time = 0x100E80U;
	chunk2.sensor_time_valid = true;

	assert(bmi260_fifo_accumulate_chunk(&total, &chunk2, 0, 222ULL,
					    &have_prev, &prev_incomp, &prev_no_st,
					    &done, &exit_ret) == 0);
	assert(done);
	assert(exit_ret == 0);
	assert(total.chunk_count == 2U);
	assert(total.sample_count == 29U);
	assert(total.inter_chunk_incomplete == 1U);
	assert(total.inter_chunk_no_st == 1U);
	assert(total.sensor_time_valid);
	assert(total.sensor_time == 0x100E80U);
	assert(total.sensor_time_cycle == 222ULL);

	/* Verify merged 29-sample batch stays continuous against prior batch at 0x100000 (29*128 = 0xE80). */
	struct bmi260_time_sync sync;
	struct bmi260_fifo_sample samples[32];
	struct bmi260_fifo_result seed;
	enum bmi260_sensor_time_event ev = BMI260_ST_EVENT_OK;

	assert(bmi260_time_sync_init(&sync, 200U) == 0);
	memset(&seed, 0, sizeof(seed));
	seed.sample_count = 10U;
	seed.timeline_frame_count = 10U;
	seed.sensor_time = 0x100000U;
	seed.sensor_time_valid = true;
	assert(bmi260_time_sync_process_batch(&sync, samples, &seed, 1000000ULL, &ev) == 0);
	assert(bmi260_time_sync_process_batch(&sync, samples, &total, 1145000ULL, &ev) == 0);
	assert(ev == BMI260_ST_EVENT_OK);
	for (size_t i = 0U; i < total.sample_count; ++i) {
		assert(samples[i].timestamp_valid);
	}

	/* Case 2: Single clean chunk with ST must request immediate loop exit (never read trailing chunk). */
	memset(&total, 0, sizeof(total));
	have_prev = false;
	prev_incomp = false;
	prev_no_st = false;
	done = false;
	exit_ret = -1;
	memset(&chunk1, 0, sizeof(chunk1));
	chunk1.sample_count = 12U;
	chunk1.timeline_frame_count = 12U;
	chunk1.incomplete_bytes = 0U;
	chunk1.sensor_time = 0x200000U;
	chunk1.sensor_time_valid = true;
	assert(bmi260_fifo_accumulate_chunk(&total, &chunk1, 0, 333ULL,
					    &have_prev, &prev_incomp, &prev_no_st,
					    &done, &exit_ret) == 0);
	assert(done);
	assert(exit_ret == 0);
	assert(total.sensor_time_valid);

	/* Case 3: Defensive guard — if ST chunk had incomplete trailing bytes and next chunk adds frames without ST, drop stale ST. */
	memset(&total, 0, sizeof(total));
	have_prev = false;
	prev_incomp = false;
	prev_no_st = false;
	done = false;
	exit_ret = -1;
	memset(&chunk1, 0, sizeof(chunk1));
	chunk1.sample_count = 12U;
	chunk1.timeline_frame_count = 12U;
	chunk1.incomplete_bytes = 4U;
	chunk1.sensor_time = 0x84E3E6U;
	chunk1.sensor_time_valid = true;
	assert(bmi260_fifo_accumulate_chunk(&total, &chunk1, 0, 444ULL,
					    &have_prev, &prev_incomp, &prev_no_st,
					    &done, &exit_ret) == 0);
	assert(!done);
	assert(total.sensor_time_valid);

	memset(&chunk2, 0, sizeof(chunk2));
	chunk2.sample_count = 5U;
	chunk2.timeline_frame_count = 5U;
	chunk2.incomplete_bytes = 0U;
	chunk2.sensor_time_valid = false;
	assert(bmi260_fifo_accumulate_chunk(&total, &chunk2, 0, 555ULL,
					    &have_prev, &prev_incomp, &prev_no_st,
					    &done, &exit_ret) == 0);
	assert(!done);
	assert(!total.sensor_time_valid);
	assert(total.sample_count == 17U);
}

int main(void)
{
	assert(bmi260_fifo_parser_selftest() == 0);
	printf("[PASS] bmi260_fifo_parser_selftest\n");

	test_odr_ticks_per_sample();
	printf("[PASS] test_odr_ticks_per_sample (50/100/200 Hz)\n");

	test_single_and_multi_rollover_all_odrs();
	printf("[PASS] test_single_and_multi_rollover_all_odrs (3 rollovers x 50/100/200 Hz)\n");

	test_rollover_vs_sensor_reset();
	printf("[PASS] test_rollover_vs_sensor_reset\n");

	test_dataset_timestamp_sync_and_clock_drift();
	printf("[PASS] test_dataset_timestamp_sync_and_clock_drift\n");

	test_skip_frame_and_reset_epoch();
	printf("[PASS] test_skip_frame_and_reset_epoch\n");

	test_ts_failure_classification();
	printf("[PASS] test_ts_failure_classification\n");

	test_multi_chunk_sensor_time_accumulation();
	printf("[PASS] test_multi_chunk_sensor_time_accumulation\n");

	printf("ALL BMI260 FIFO & TIMESTAMP HOST TESTS PASSED\n");
	return 0;
}
