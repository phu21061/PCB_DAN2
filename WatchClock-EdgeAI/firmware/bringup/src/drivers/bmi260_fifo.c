#include "drivers/bmi260_fifo.h"

#include <errno.h>
#include <string.h>

#define BMI260_FIFO_HEADER_MODE_MASK 0xC0U
#define BMI260_FIFO_HEADER_REGULAR 0x80U
#define BMI260_FIFO_HEADER_CONTROL 0x40U
#define BMI260_FIFO_HEADER_PARAM_MASK 0x3CU
#define BMI260_FIFO_HEADER_EXT_MASK 0x03U
#define BMI260_FIFO_SENSOR_ACC (1U << 0)
#define BMI260_FIFO_SENSOR_GYR (1U << 1)
#define BMI260_FIFO_SENSOR_AUX (1U << 2)
#define BMI260_FIFO_SENSOR_RESERVED (1U << 3)
#define BMI260_FIFO_CONTROL_SKIP 0x00U
#define BMI260_FIFO_CONTROL_SENSOR_TIME 0x01U
#define BMI260_FIFO_CONTROL_INPUT_CONFIG 0x02U

/* +/-50,000 ppm (+/-5%) bounds on MCU vs BMI260 relative clock rate (Q24). */
#define BMI260_TIME_RATE_Q24_MIN 15938355U
#define BMI260_TIME_RATE_Q24_MAX 17616077U
/* Minimum Sensor Time span for slope update: 5.0 s = 128,000 ticks @ 25.6 kHz. */
#define BMI260_TIME_SLOPE_WINDOW_TICKS 128000ULL
#define BMI260_TIME_OUTLIER_SPIKE_US 20000LL
#define BMI260_TIME_MAX_STEP_DOWN_US (-1500LL)
#define BMI260_TIME_MAX_STEP_UP_US 1000LL

static int64_t bmi260_st_delta_to_mcu_us(int64_t delta_ticks, uint32_t rate_q24)
{
	const int64_t rate_delta = (int64_t)rate_q24 - (int64_t)BMI260_TIME_RATE_Q24_ONE;
	const int64_t nom_q4 = delta_ticks * 625LL;
	const int64_t base_us = (nom_q4 >= 0) ? ((nom_q4 + 8LL) / 16LL)
					      : ((nom_q4 - 8LL) / 16LL);
	const int64_t denom = 1LL << 28;
	const int64_t prod = nom_q4 * rate_delta;
	const int64_t corr_us = (prod >= 0) ? ((prod + (denom / 2LL)) / denom)
					    : ((prod - (denom / 2LL)) / denom);
	return base_us + corr_us;
}

static int32_t bmi260_rate_q24_to_drift_ppm(uint32_t rate_q24)
{
	const int64_t rate_delta = (int64_t)rate_q24 - (int64_t)BMI260_TIME_RATE_Q24_ONE;
	const int64_t scaled = rate_delta * 1000000LL;
	const int64_t half = (int64_t)BMI260_TIME_RATE_Q24_ONE / 2LL;
	if (scaled >= 0) {
		return (int32_t)((scaled + half) / (int64_t)BMI260_TIME_RATE_Q24_ONE);
	}
	return (int32_t)((scaled - half) / (int64_t)BMI260_TIME_RATE_Q24_ONE);
}

static uint64_t bmi260_predict_mcu_us(uint64_t anchor_st, uint64_t anchor_mcu_us,
				      uint32_t rate_q24, uint64_t target_st)
{
	const int64_t delta_ticks = (target_st >= anchor_st)
					    ? (int64_t)(target_st - anchor_st)
					    : -(int64_t)(anchor_st - target_st);
	const int64_t delta_us = bmi260_st_delta_to_mcu_us(delta_ticks, rate_q24);
	const int64_t predicted = (int64_t)anchor_mcu_us + delta_us;
	return (predicted > 0) ? (uint64_t)predicted : 0ULL;
}

uint32_t bmi260_sensor_time_ticks_per_sample(uint32_t odr_hz)
{
	switch (odr_hz) {
	case 50U:
		return 512U;
	case 100U:
		return 256U;
	case 200U:
		return 128U;
	default:
		return 0U;
	}
}

uint64_t bmi260_sensor_time_ticks_to_nom_us(uint64_t ticks)
{
	return (ticks * 625ULL + 8ULL) / 16ULL;
}

int bmi260_sensor_time_tracker_init(struct bmi260_sensor_time_tracker *tracker,
				    uint32_t odr_hz)
{
	const uint32_t tps = bmi260_sensor_time_ticks_per_sample(odr_hz);
	if (tracker == NULL || tps == 0U) {
		return -EINVAL;
	}
	memset(tracker, 0, sizeof(*tracker));
	tracker->odr_hz = odr_hz;
	tracker->ticks_per_sample = tps;
	return 0;
}

int bmi260_sensor_time_tracker_update(struct bmi260_sensor_time_tracker *tracker,
				      uint32_t raw_24bit,
				      uint32_t expected_frames,
				      uint64_t mcu_us,
				      enum bmi260_sensor_time_event *event_out,
				      uint64_t *extended_out)
{
	if (tracker == NULL || tracker->ticks_per_sample == 0U) {
		return -EINVAL;
	}
	const uint32_t raw = raw_24bit & BMI260_SENSOR_TIME_MASK;
	enum bmi260_sensor_time_event event = BMI260_ST_EVENT_OK;

	if (!tracker->initialized) {
		tracker->extended_ticks = (uint64_t)raw;
		tracker->last_raw_24bit = raw;
		tracker->last_mcu_us = mcu_us;
		tracker->initialized = true;
		tracker->last_step_frame_ok = true;
		tracker->last_step_mcu_ok = true;
		event = BMI260_ST_EVENT_INIT;
		if (event_out != NULL) {
			*event_out = event;
		}
		if (extended_out != NULL) {
			*extended_out = tracker->extended_ticks;
		}
		return 0;
	}

	const uint32_t prev_raw = tracker->last_raw_24bit;
	const uint32_t delta_mod = (raw - prev_raw) & BMI260_SENSOR_TIME_MASK;
	const bool wrapped = (raw < prev_raw);
	const bool has_mcu_delta = (mcu_us > tracker->last_mcu_us);
	const uint64_t mcu_delta_us = has_mcu_delta ? (mcu_us - tracker->last_mcu_us) : 0ULL;
	const uint64_t mcu_expected_ticks =
		has_mcu_delta ? ((mcu_delta_us * 16ULL + 312ULL) / 625ULL) : 0ULL;
	const uint64_t frame_expected_ticks =
		(uint64_t)expected_frames * (uint64_t)tracker->ticks_per_sample;
	const uint64_t ref_ticks =
		(expected_frames > 0U) ? frame_expected_ticks : mcu_expected_ticks;

	bool frame_ok = false;
	if (expected_frames == 0U) {
		frame_ok = true;
	} else {
		const uint64_t frame_tol = (uint64_t)tracker->ticks_per_sample +
					   (frame_expected_ticks / 20ULL) + 8ULL;
		frame_ok = (delta_mod > 0U) &&
			   ((uint64_t)delta_mod + frame_tol >= frame_expected_ticks) &&
			   ((uint64_t)delta_mod <= frame_expected_ticks + frame_tol);
	}

	bool mcu_ok = true;
	if (has_mcu_delta) {
		/* Reject pauses approaching a full 24-bit wrap (~655.36 s) as ambiguous. */
		if (mcu_expected_ticks >= (BMI260_SENSOR_TIME_WRAP_TICKS - 65536ULL)) {
			mcu_ok = false;
		} else {
			const uint64_t mcu_tol = 1024ULL + (mcu_expected_ticks / 12ULL);
			mcu_ok = ((uint64_t)delta_mod + mcu_tol >= mcu_expected_ticks) &&
				 ((uint64_t)delta_mod <= mcu_expected_ticks + mcu_tol);
		}
	}

	if (wrapped) {
		const bool rollover_valid =
			(expected_frames > 0U)
				? (frame_ok && (!has_mcu_delta || mcu_ok))
				: (has_mcu_delta
					   ? mcu_ok
					   : ((uint64_t)delta_mod <
					      (BMI260_SENSOR_TIME_WRAP_TICKS / 2ULL)));
		if (rollover_valid) {
			tracker->extended_ticks += (uint64_t)delta_mod;
			tracker->rollover_count++;
			event = BMI260_ST_EVENT_ROLLOVER;
		} else {
			/*
			 * raw < prev_raw without matching expected wrap distance indicates
			 * a sensor reset back toward 0 rather than a genuine 24-bit rollover.
			 */
			tracker->reset_count++;
			tracker->discontinuity_count++;
			tracker->extended_ticks += (ref_ticks > 0ULL) ? ref_ticks : 1ULL;
			event = BMI260_ST_EVENT_SENSOR_RESET;
		}
	} else {
		if (expected_frames == 0U && delta_mod == 0U) {
			event = BMI260_ST_EVENT_OK;
		} else {
			const bool step_valid =
				(expected_frames > 0U)
					? (frame_ok && (!has_mcu_delta || mcu_ok))
					: (!has_mcu_delta || mcu_ok);
			if (step_valid) {
				tracker->extended_ticks += (uint64_t)delta_mod;
				event = BMI260_ST_EVENT_OK;
			} else {
				tracker->discontinuity_count++;
				tracker->extended_ticks += (ref_ticks > 0ULL) ? ref_ticks : 1ULL;
				event = BMI260_ST_EVENT_DISCONTINUITY;
			}
		}
	}

	if ((event == BMI260_ST_EVENT_OK || event == BMI260_ST_EVENT_ROLLOVER) &&
	    expected_frames > 0U) {
		tracker->verified_tick_sum += (uint64_t)delta_mod;
		tracker->verified_frame_sum += (uint64_t)expected_frames;
	}

	tracker->last_raw_24bit = raw;
	tracker->last_mcu_us = mcu_us;
	tracker->last_step_frame_ok = frame_ok;
	tracker->last_step_mcu_ok = mcu_ok;

	if (event_out != NULL) {
		*event_out = event;
	}
	if (extended_out != NULL) {
		*extended_out = tracker->extended_ticks;
	}
	return 0;
}

int bmi260_time_sync_init(struct bmi260_time_sync *sync, uint32_t odr_hz)
{
	if (sync == NULL) {
		return -EINVAL;
	}
	memset(sync, 0, sizeof(*sync));
	int ret = bmi260_sensor_time_tracker_init(&sync->st_tracker, odr_hz);
	if (ret != 0) {
		return ret;
	}
	sync->sync_epoch = 1U;
	sync->rate_q24 = BMI260_TIME_RATE_Q24_ONE;
	sync->drift_ppm = 0;
	sync->st_sample_dt_us = 1000000U / odr_hz;
	sync->mcu_sample_dt_us = sync->st_sample_dt_us;
	return 0;
}

int bmi260_time_sync_process_batch(struct bmi260_time_sync *sync,
				   struct bmi260_fifo_sample *samples,
				   const struct bmi260_fifo_result *result,
				   uint64_t mcu_read_end_us,
				   enum bmi260_sensor_time_event *st_event_out)
{
	if (sync == NULL || result == NULL ||
	    (samples == NULL && result->sample_count != 0U) ||
	    sync->st_tracker.ticks_per_sample == 0U) {
		return -EINVAL;
	}

	/* Advance global sample index across skipped frames before numbering surviving frames. */
	if (result->skipped_frames > 0U) {
		sync->next_sample_index += (uint64_t)result->skipped_frames;
	}
	for (size_t i = 0U; i < result->sample_count; ++i) {
		samples[i].sample_index = sync->next_sample_index + (uint64_t)i;
		samples[i].sensor_time_ext = 0ULL;
		samples[i].timestamp_us = 0ULL;
		samples[i].timestamp_valid = false;
	}
	sync->next_sample_index += (uint64_t)result->sample_count;
	sync->frames_since_st += result->timeline_frame_count;

	if (!result->sensor_time_valid) {
		if (st_event_out != NULL) {
			*st_event_out = BMI260_ST_EVENT_OK;
		}
		return 0;
	}

	enum bmi260_sensor_time_event st_event = BMI260_ST_EVENT_OK;
	uint64_t st_ext = 0ULL;
	int ret = bmi260_sensor_time_tracker_update(&sync->st_tracker, result->sensor_time,
						    sync->frames_since_st, mcu_read_end_us,
						    &st_event, &st_ext);
	sync->frames_since_st = 0U;
	if (st_event_out != NULL) {
		*st_event_out = st_event;
	}
	if (ret != 0) {
		return ret;
	}

	const uint32_t tps = sync->st_tracker.ticks_per_sample;
	if (!sync->anchor_valid || st_event == BMI260_ST_EVENT_SENSOR_RESET ||
	    st_event == BMI260_ST_EVENT_DISCONTINUITY) {
		if (st_event == BMI260_ST_EVENT_SENSOR_RESET) {
			sync->sync_epoch++;
		}
		uint64_t safe_anchor_mcu = mcu_read_end_us;
		if (sync->has_emitted_ts && result->sample_count > 0U) {
			const uint64_t batch_span_us =
				(uint64_t)(result->sample_count - 1U) * sync->mcu_sample_dt_us;
			const uint64_t min_last_us =
				sync->last_emitted_ts_us + sync->mcu_sample_dt_us + batch_span_us;
			if (safe_anchor_mcu < min_last_us) {
				safe_anchor_mcu = min_last_us;
			}
		}
		sync->anchor_st = st_ext;
		sync->anchor_mcu_us = safe_anchor_mcu;
		sync->slope_base_st = st_ext;
		sync->slope_base_mcu_us = mcu_read_end_us;
		sync->win_best_valid = false;
		sync->anchor_valid = true;
	} else if (st_event == BMI260_ST_EVENT_OK || st_event == BMI260_ST_EVENT_ROLLOVER) {
		uint64_t predicted_mcu = bmi260_predict_mcu_us(
			sync->anchor_st, sync->anchor_mcu_us, sync->rate_q24, st_ext);
		const int64_t residual_us = (int64_t)mcu_read_end_us - (int64_t)predicted_mcu;

		/* Track the minimum-delay (cleanest I2C/RTOS latency) sync pair in each window. */
		if (!sync->win_best_valid || residual_us < sync->win_best_residual_us) {
			sync->win_best_valid = true;
			sync->win_best_residual_us = residual_us;
			sync->win_best_st = st_ext;
			sync->win_best_mcu_us = mcu_read_end_us;
		}

		if ((st_ext > sync->slope_base_st) &&
		    ((st_ext - sync->slope_base_st) >= BMI260_TIME_SLOPE_WINDOW_TICKS) &&
		    sync->win_best_valid &&
		    (sync->win_best_st > sync->slope_base_st) &&
		    (sync->win_best_mcu_us > sync->slope_base_mcu_us)) {
			const uint64_t delta_st = sync->win_best_st - sync->slope_base_st;
			const uint64_t delta_mcu =
				sync->win_best_mcu_us - sync->slope_base_mcu_us;
			const uint64_t delta_nom_q4 = delta_st * 625ULL;
			if (delta_nom_q4 > 0ULL && delta_mcu <= (UINT64_MAX >> 28U)) {
				const uint64_t measured_rate_q24 =
					((delta_mcu << 28U) + (delta_nom_q4 / 2ULL)) /
					delta_nom_q4;
				if (measured_rate_q24 >= BMI260_TIME_RATE_Q24_MIN &&
				    measured_rate_q24 <= BMI260_TIME_RATE_Q24_MAX) {
					/* Re-center anchor before rate update to keep line continuous. */
					sync->anchor_st = st_ext;
					sync->anchor_mcu_us = predicted_mcu;
					if (!sync->rate_locked) {
						sync->rate_q24 = (uint32_t)measured_rate_q24;
						sync->rate_locked = true;
					} else {
						sync->rate_q24 = (uint32_t)(
							((uint64_t)sync->rate_q24 * 3ULL +
							 measured_rate_q24 + 2ULL) / 4ULL);
					}
					sync->drift_ppm = bmi260_rate_q24_to_drift_ppm(
						sync->rate_q24);
					sync->mcu_sample_dt_us = (uint32_t)bmi260_st_delta_to_mcu_us(
						(int64_t)tps, sync->rate_q24);
				}
			}
			sync->slope_base_st = sync->win_best_st;
			sync->slope_base_mcu_us = sync->win_best_mcu_us;
			sync->win_best_valid = false;
			predicted_mcu = bmi260_predict_mcu_us(
				sync->anchor_st, sync->anchor_mcu_us, sync->rate_q24, st_ext);
		}

		/* Smoothly pull offset toward low-latency MCU envelope without jitter or regression. */
		const int64_t err_us = (int64_t)mcu_read_end_us - (int64_t)predicted_mcu;
		int64_t adj_us = 0LL;
		if (err_us < 0LL) {
			adj_us = err_us / 4LL;
			if (adj_us < BMI260_TIME_MAX_STEP_DOWN_US) {
				adj_us = BMI260_TIME_MAX_STEP_DOWN_US;
			}
		} else if (!sync->rate_locked || err_us <= BMI260_TIME_OUTLIER_SPIKE_US) {
			adj_us = err_us / 16LL;
			if (adj_us > BMI260_TIME_MAX_STEP_UP_US) {
				adj_us = BMI260_TIME_MAX_STEP_UP_US;
			}
		}

		if (adj_us != 0LL) {
			int64_t candidate_anchor = (int64_t)sync->anchor_mcu_us + adj_us;
			if (candidate_anchor < 0LL) {
				candidate_anchor = 0LL;
			}
			if (sync->has_emitted_ts && result->sample_count > 0U) {
				const uint64_t first_offset_ticks =
					(uint64_t)(result->sample_count - 1U) * (uint64_t)tps;
				if (first_offset_ticks <= st_ext) {
					const uint64_t first_st = st_ext - first_offset_ticks;
					const uint64_t first_ts_cand = bmi260_predict_mcu_us(
						sync->anchor_st, (uint64_t)candidate_anchor,
						sync->rate_q24, first_st);
					const uint64_t min_first_ts =
						sync->last_emitted_ts_us +
						(sync->mcu_sample_dt_us / 2U);
					if (first_ts_cand < min_first_ts) {
						candidate_anchor +=
							(int64_t)(min_first_ts - first_ts_cand);
					}
				}
			}
			sync->anchor_mcu_us = (uint64_t)candidate_anchor;
		}
	}

	const bool batch_clean = (result->sample_count != 0U) &&
				 (result->skipped_frames == 0U) &&
				 (result->incomplete_bytes == 0U) &&
				 (result->timeline_frame_count == result->sample_count) &&
				 (st_event != BMI260_ST_EVENT_DISCONTINUITY);
	if (!batch_clean) {
		return 0;
	}

	const uint64_t max_offset_ticks =
		(uint64_t)(result->sample_count - 1U) * (uint64_t)tps;
	if (max_offset_ticks > st_ext) {
		return -ERANGE;
	}

	/* Ensure strict monotonicity across batches even if an anchor reset occurred. */
	const uint64_t first_st = st_ext - max_offset_ticks;
	const uint64_t first_ts = bmi260_predict_mcu_us(
		sync->anchor_st, sync->anchor_mcu_us, sync->rate_q24, first_st);
	if (sync->has_emitted_ts && first_ts <= sync->last_emitted_ts_us) {
		const uint64_t min_first_ts =
			sync->last_emitted_ts_us + (sync->mcu_sample_dt_us / 2U);
		sync->anchor_mcu_us += (min_first_ts - first_ts);
	}

	for (size_t i = 0U; i < result->sample_count; ++i) {
		const uint64_t age_samples = (uint64_t)(result->sample_count - 1U - i);
		const uint64_t sample_st = st_ext - age_samples * (uint64_t)tps;
		samples[i].sensor_time_ext = sample_st;
		samples[i].timestamp_us = bmi260_predict_mcu_us(
			sync->anchor_st, sync->anchor_mcu_us, sync->rate_q24, sample_st);
		samples[i].timestamp_valid = true;
	}
	sync->last_emitted_ts_us = samples[result->sample_count - 1U].timestamp_us;
	sync->has_emitted_ts = true;
	return 0;
}

enum bmi260_ts_fail_cause bmi260_ts_classify_failure(
	const struct bmi260_time_sync *sync,
	const struct bmi260_fifo_sample *samples,
	const struct bmi260_fifo_result *result,
	enum bmi260_sensor_time_event st_event,
	int sync_ret)
{
	if (result == NULL || result->sample_count == 0U) {
		return BMI260_TS_FAIL_NONE;
	}
	if (sync_ret == 0 && samples != NULL && samples[0].timestamp_valid) {
		return BMI260_TS_FAIL_NONE;
	}
	if (result->skipped_frames != 0U ||
	    result->timeline_frame_count != result->sample_count) {
		return BMI260_TS_FAIL_OTHER;
	}
	if (result->incomplete_bytes != 0U) {
		return BMI260_TS_FAIL_INCOMPLETE;
	}
	if (!result->sensor_time_valid) {
		return BMI260_TS_FAIL_NO_ST;
	}
	if (st_event == BMI260_ST_EVENT_DISCONTINUITY) {
		if (sync != NULL && !sync->st_tracker.last_step_frame_ok) {
			return BMI260_TS_FAIL_DISC_FRAME;
		}
		return BMI260_TS_FAIL_DISC_MCU;
	}
	return BMI260_TS_FAIL_OTHER;
}

void bmi260_time_sync_get_snapshot(const struct bmi260_time_sync *sync,
				   struct bmi260_time_sync_snapshot *snapshot)
{
	if (sync == NULL || snapshot == NULL) {
		return;
	}
	memset(snapshot, 0, sizeof(*snapshot));
	snapshot->sync_epoch = sync->sync_epoch;
	snapshot->odr_hz = sync->st_tracker.odr_hz;
	snapshot->ticks_per_sample = sync->st_tracker.ticks_per_sample;
	snapshot->last_sample_index =
		(sync->next_sample_index > 0ULL) ? (sync->next_sample_index - 1ULL) : 0ULL;
	snapshot->anchor_sensor_time = sync->anchor_st;
	snapshot->anchor_mcu_us = sync->anchor_mcu_us;
	snapshot->drift_ppm = sync->drift_ppm;
	snapshot->rate_q24 = sync->rate_q24;
	snapshot->mcu_sample_dt_us = sync->mcu_sample_dt_us;
	snapshot->st_sample_dt_us = sync->st_sample_dt_us;
	snapshot->rollover_count = sync->st_tracker.rollover_count;
	snapshot->reset_count = sync->st_tracker.reset_count;
	snapshot->discontinuity_count = sync->st_tracker.discontinuity_count;
	snapshot->rate_locked = sync->rate_locked;
	snapshot->valid = sync->anchor_valid;
}

int bmi260_time_sync_map_st_to_mcu(const struct bmi260_time_sync_snapshot *snapshot,
				   uint64_t sensor_time_ext,
				   uint64_t *mcu_us_out)
{
	if (snapshot == NULL || mcu_us_out == NULL || !snapshot->valid ||
	    snapshot->rate_q24 == 0U) {
		return -EINVAL;
	}
	*mcu_us_out = bmi260_predict_mcu_us(snapshot->anchor_sensor_time,
					    snapshot->anchor_mcu_us,
					    snapshot->rate_q24,
					    sensor_time_ext);
	return 0;
}

int bmi260_time_sync_map_mcu_to_st(const struct bmi260_time_sync_snapshot *snapshot,
				   uint64_t mcu_us,
				   uint64_t *sensor_time_ext_out)
{
	if (snapshot == NULL || sensor_time_ext_out == NULL || !snapshot->valid ||
	    snapshot->rate_q24 == 0U) {
		return -EINVAL;
	}
	const bool forward = (mcu_us >= snapshot->anchor_mcu_us);
	const uint64_t abs_mcu_us = forward ? (mcu_us - snapshot->anchor_mcu_us)
					    : (snapshot->anchor_mcu_us - mcu_us);
	/* Convert MCU us back to Sensor Time ticks: ticks = (mcu_us * 16 / 625) * (2^24 / rate_q24). */
	const uint64_t rate = (uint64_t)snapshot->rate_q24;
	const uint64_t whole_s = abs_mcu_us / 1000000ULL;
	const uint64_t rem_us = abs_mcu_us % 1000000ULL;
	const uint64_t ticks_from_s =
		((whole_s * (uint64_t)BMI260_SENSOR_TIME_HZ) *
			 (uint64_t)BMI260_TIME_RATE_Q24_ONE +
		 (rate / 2ULL)) /
		rate;
	const uint64_t denom = 625ULL * rate;
	const uint64_t num = rem_us * 16ULL * (uint64_t)BMI260_TIME_RATE_Q24_ONE;
	const uint64_t ticks_from_rem = (num + (denom / 2ULL)) / denom;
	const uint64_t abs_ticks = ticks_from_s + ticks_from_rem;

	if (forward) {
		*sensor_time_ext_out = snapshot->anchor_sensor_time + abs_ticks;
	} else {
		*sensor_time_ext_out = (abs_ticks <= snapshot->anchor_sensor_time)
					       ? (snapshot->anchor_sensor_time - abs_ticks)
					       : 0ULL;
	}
	return 0;
}

static uint32_t fifo_read_sensor_time(const uint8_t *data)
{
	return (uint32_t)data[0] | ((uint32_t)data[1] << 8) | ((uint32_t)data[2] << 16);
}

static int16_t fifo_read_axis(const uint8_t *data)
{
	const uint16_t raw = (uint16_t)data[0] | ((uint16_t)data[1] << 8);
	return (int16_t)raw;
}

int bmi260_fifo_parse(const uint8_t *data, size_t length,
		      struct bmi260_fifo_sample *samples, size_t sample_capacity,
		      struct bmi260_fifo_result *result)
{
	if ((data == NULL && length != 0U) || result == NULL ||
	    (samples == NULL && sample_capacity != 0U)) {
		return -EINVAL;
	}
	memset(result, 0, sizeof(*result));

	size_t offset = 0U;
	while (offset < length) {
		const uint8_t header = data[offset];
		const uint8_t mode = header & BMI260_FIFO_HEADER_MODE_MASK;
		const uint8_t param = (header & BMI260_FIFO_HEADER_PARAM_MASK) >> 2;
		const uint8_t ext = header & BMI260_FIFO_HEADER_EXT_MASK;
		size_t payload_length = 0U;

		if (mode == BMI260_FIFO_HEADER_REGULAR) {
			if (param == 0U) {
				/* 0x80,0x00 is the specified uninitialized-frame response. */
				if (header != 0x80U) {
					result->invalid_frames++;
					return -EBADMSG;
				}
				if ((length - offset) < 2U) {
					result->incomplete_bytes = length - offset;
					break;
				}
				if (data[offset + 1U] != 0U) {
					result->invalid_frames++;
					return -EBADMSG;
				}
				result->uninitialized_frames++;
				break;
			}
			if ((param & (BMI260_FIFO_SENSOR_AUX | BMI260_FIFO_SENSOR_RESERVED)) != 0U ||
			    (param & (BMI260_FIFO_SENSOR_ACC | BMI260_FIFO_SENSOR_GYR)) == 0U) {
				result->invalid_frames++;
				return -EBADMSG;
			}
			payload_length = 6U * (((param & BMI260_FIFO_SENSOR_ACC) != 0U) ? 1U : 0U) +
					 6U * (((param & BMI260_FIFO_SENSOR_GYR) != 0U) ? 1U : 0U);
			if ((length - offset - 1U) < payload_length) {
				result->incomplete_bytes = length - offset;
				break;
			}
			if (result->sample_count >= sample_capacity) {
				return -ENOSPC;
			}

			struct bmi260_fifo_sample *sample = &samples[result->sample_count];
			memset(sample, 0, sizeof(*sample));
			sample->sensors = param & (BMI260_FIFO_SENSOR_ACC | BMI260_FIFO_SENSOR_GYR);
			sample->int_tags = ext;
			size_t payload_offset = offset + 1U;
			/* BMI260 header-mode combined frames store GYR before ACC. */
			if ((param & BMI260_FIFO_SENSOR_GYR) != 0U) {
				for (size_t axis = 0U; axis < 3U; ++axis) {
					sample->gyro[axis] = fifo_read_axis(&data[payload_offset]);
					payload_offset += 2U;
				}
			}
			if ((param & BMI260_FIFO_SENSOR_ACC) != 0U) {
				for (size_t axis = 0U; axis < 3U; ++axis) {
					sample->accel[axis] = fifo_read_axis(&data[payload_offset]);
					payload_offset += 2U;
				}
			}
			result->sample_count++;
			result->timeline_frame_count++;
			offset += 1U + payload_length;
			continue;
		}

		if (mode != BMI260_FIFO_HEADER_CONTROL || ext != 0U) {
			result->invalid_frames++;
			return -EBADMSG;
		}
		switch (param) {
		case BMI260_FIFO_CONTROL_SKIP:
			payload_length = 1U;
			break;
		case BMI260_FIFO_CONTROL_SENSOR_TIME:
			payload_length = 3U;
			break;
		case BMI260_FIFO_CONTROL_INPUT_CONFIG:
			payload_length = 4U;
			break;
		default:
			result->invalid_frames++;
			return -EBADMSG;
		}
		if ((length - offset - 1U) < payload_length) {
			result->incomplete_bytes = length - offset;
			break;
		}
		const uint8_t *payload = &data[offset + 1U];
		switch (param) {
		case BMI260_FIFO_CONTROL_SKIP:
			result->skip_frame_count++;
			result->skipped_frames += payload[0];
			result->timeline_frame_count += payload[0];
			break;
		case BMI260_FIFO_CONTROL_SENSOR_TIME:
			result->sensor_time = fifo_read_sensor_time(payload);
			result->sensor_time_valid = true;
			break;
		case BMI260_FIFO_CONTROL_INPUT_CONFIG:
			if ((payload[0] & 0xC0U) != 0U) {
				result->invalid_frames++;
				return -EBADMSG;
			}
			result->input_config_frames++;
			result->input_config_flags = payload[0];
			result->input_config_sensor_time = fifo_read_sensor_time(&payload[1]);
			result->input_config_valid = true;
			break;
		default:
			return -EBADMSG;
		}
		offset += 1U + payload_length;
	}

	return 0;
}

int bmi260_fifo_accumulate_chunk(struct bmi260_fifo_result *result,
				 const struct bmi260_fifo_result *chunk_result,
				 int chunk_ret,
				 uint64_t fifo_read_end_cycle,
				 bool *have_prev_chunk,
				 bool *prev_incomp,
				 bool *prev_no_st,
				 bool *done_out,
				 int *exit_ret_out)
{
	if (result == NULL || chunk_result == NULL || have_prev_chunk == NULL ||
	    prev_incomp == NULL || prev_no_st == NULL || done_out == NULL ||
	    exit_ret_out == NULL) {
		return -EINVAL;
	}

	if (*have_prev_chunk) {
		if (*prev_incomp) {
			result->inter_chunk_incomplete++;
		}
		if (*prev_no_st) {
			result->inter_chunk_no_st++;
		}
	}
	*have_prev_chunk = true;
	*prev_incomp = (chunk_result->incomplete_bytes != 0U);
	*prev_no_st = !chunk_result->sensor_time_valid;
	result->chunk_count++;

	result->sample_count += chunk_result->sample_count;
	result->skip_frame_count += chunk_result->skip_frame_count;
	result->skipped_frames += chunk_result->skipped_frames;
	result->timeline_frame_count += chunk_result->timeline_frame_count;
	result->input_config_frames += chunk_result->input_config_frames;
	result->uninitialized_frames += chunk_result->uninitialized_frames;
	result->invalid_frames += chunk_result->invalid_frames;
	result->incomplete_bytes = chunk_result->incomplete_bytes;

	if (chunk_result->sensor_time_valid) {
		result->sensor_time = chunk_result->sensor_time;
		result->sensor_time_cycle = fifo_read_end_cycle;
		result->sensor_time_valid = true;
	} else if (result->sensor_time_valid &&
		   chunk_result->timeline_frame_count > 0U) {
		/* Subsequent frames arrived after earlier SENSORTIME; never pair stale ST. */
		result->sensor_time_valid = false;
	}
	if (chunk_result->input_config_valid) {
		result->input_config_flags = chunk_result->input_config_flags;
		result->input_config_sensor_time = chunk_result->input_config_sensor_time;
		result->input_config_valid = true;
	}

	if (chunk_ret != 0) {
		*exit_ret_out = chunk_ret;
		*done_out = true;
		return 0;
	}
	if (chunk_result->sensor_time_valid && chunk_result->incomplete_bytes == 0U) {
		/* FIFO emitted SENSORTIME cleanly at empty boundary; stop before new samples arrive. */
		*exit_ret_out = 0;
		*done_out = true;
		return 0;
	}

	*done_out = false;
	return 0;
}

int bmi260_fifo_interpolate_timestamps(struct bmi260_fifo_sample *samples,
				       size_t sample_count,
				       uint64_t last_sample_time_us,
				       uint32_t sample_period_us_q16)
{
	if ((samples == NULL && sample_count != 0U) || sample_period_us_q16 == 0U) {
		return -EINVAL;
	}
	if (sample_count == 0U) {
		return 0;
	}

	const uint64_t last_offset_us =
		((uint64_t)(sample_count - 1U) * sample_period_us_q16 + 0x8000U) >> 16U;
	if (last_offset_us > last_sample_time_us) {
		return -ERANGE;
	}
	for (size_t i = 0U; i < sample_count; ++i) {
		const uint64_t age_frames = (uint64_t)(sample_count - 1U - i);
		const uint64_t offset_us =
			(age_frames * sample_period_us_q16 + 0x8000U) >> 16U;
		samples[i].timestamp_us = last_sample_time_us - offset_us;
		samples[i].timestamp_valid = true;
	}
	return 0;
}

int bmi260_fifo_parser_selftest(void)
{
	static const uint8_t combined[] = {
		0x8CU, 0x34U, 0x12U, 0xFEU, 0xFFU, 0x78U, 0x56U,
		0xFFU, 0xFFU, 0x02U, 0x01U, 0xFFU, 0x7FU,
	};
	static const uint8_t all_frames[] = {
		0x8CU, 0x34U, 0x12U, 0xFEU, 0xFFU, 0x78U, 0x56U,
		0xFFU, 0xFFU, 0x02U, 0x01U, 0xFFU, 0x7FU,
		0x84U, 0x01U, 0x00U, 0xFEU, 0xFFU, 0x03U, 0x00U,
		0x88U, 0xFFU, 0xFFU, 0x04U, 0x00U, 0x05U, 0x00U,
		0x40U, 0x03U,
		0x44U, 0x56U, 0x34U, 0x12U,
		0x48U, 0x05U, 0xABU, 0xCDU, 0xEFU,
		0x80U, 0x00U,
	};
	static const uint8_t invalid[] = {0x00U};
	struct bmi260_fifo_sample samples[3];
	struct bmi260_fifo_result result;

	int ret = bmi260_fifo_parse(all_frames, sizeof(all_frames), samples,
				    sizeof(samples) / sizeof(samples[0]), &result);
	if (ret != 0 || result.sample_count != 3U || result.skip_frame_count != 1U ||
	    result.skipped_frames != 3U ||
	    result.timeline_frame_count != 6U ||
	    result.sensor_time != 0x123456U || !result.sensor_time_valid ||
	    result.input_config_frames != 1U || result.input_config_flags != 0x05U ||
	    result.input_config_sensor_time != 0xEFCDABU || !result.input_config_valid ||
	    result.uninitialized_frames != 1U || result.invalid_frames != 0U) {
		return -EINVAL;
	}
	if (samples[0].sensors != (BMI260_FIFO_SAMPLE_ACC | BMI260_FIFO_SAMPLE_GYR) ||
	    samples[0].gyro[0] != 0x1234 || samples[0].gyro[1] != -2 ||
	    samples[0].gyro[2] != 0x5678 || samples[0].accel[0] != -1 ||
	    samples[0].accel[1] != 0x0102 || samples[0].accel[2] != 0x7FFF ||
	    samples[0].int_tags != 0U) {
		return -EINVAL;
	}
	if (samples[1].sensors != BMI260_FIFO_SAMPLE_ACC || samples[1].accel[0] != 1 ||
	    samples[1].accel[1] != -2 || samples[1].accel[2] != 3 ||
	    samples[2].sensors != BMI260_FIFO_SAMPLE_GYR || samples[2].gyro[0] != -1 ||
	    samples[2].gyro[1] != 4 || samples[2].gyro[2] != 5) {
		return -EINVAL;
	}
	ret = bmi260_fifo_interpolate_timestamps(samples, 3U, 1010000U,
						 5000U << 16U);
	if (ret != 0 || !samples[0].timestamp_valid ||
	    samples[0].timestamp_us != 1000000U ||
	    samples[1].timestamp_us != 1005000U ||
	    samples[2].timestamp_us != 1010000U) {
		return -EINVAL;
	}
	ret = bmi260_fifo_parse(combined, 5U, samples,
				 sizeof(samples) / sizeof(samples[0]), &result);
	if (ret != 0 || result.sample_count != 0U || result.incomplete_bytes != 5U) {
		return -EINVAL;
	}
	/* A partial frame is discarded; BMI260 repeats it from its header next read. */
	ret = bmi260_fifo_parse(combined, sizeof(combined), samples,
				 sizeof(samples) / sizeof(samples[0]), &result);
	if (ret != 0 || result.sample_count != 1U) {
		return -EINVAL;
	}
	ret = bmi260_fifo_parse(invalid, sizeof(invalid), samples,
				 sizeof(samples) / sizeof(samples[0]), &result);
	if (ret != -EBADMSG || result.invalid_frames != 1U) {
		return -EINVAL;
	}

	/* Quick on-target check: 24-bit Sensor Time rollover vs sensor reset. */
	struct bmi260_sensor_time_tracker st_test;
	enum bmi260_sensor_time_event st_ev = BMI260_ST_EVENT_OK;
	uint64_t st_ext = 0ULL;
	if (bmi260_sensor_time_tracker_init(&st_test, 200U) != 0 ||
	    bmi260_sensor_time_tracker_update(&st_test, 0xFFFF00U, 10U, 1000000ULL, &st_ev, &st_ext) != 0 ||
	    bmi260_sensor_time_tracker_update(&st_test, 0x000400U, 10U, 1050000ULL, &st_ev, &st_ext) != 0 ||
	    st_ev != BMI260_ST_EVENT_ROLLOVER || st_ext != 0x01000400ULL ||
	    st_test.rollover_count != 1U) {
		return -EINVAL;
	}
	if (bmi260_sensor_time_tracker_init(&st_test, 200U) != 0 ||
	    bmi260_sensor_time_tracker_update(&st_test, 0x500000U, 10U, 2000000ULL, &st_ev, &st_ext) != 0 ||
	    bmi260_sensor_time_tracker_update(&st_test, 0x000200U, 10U, 2050000ULL, &st_ev, &st_ext) != 0 ||
	    st_ev != BMI260_ST_EVENT_SENSOR_RESET || st_test.reset_count != 1U ||
	    st_test.rollover_count != 0U) {
		return -EINVAL;
	}
	return 0;
}
