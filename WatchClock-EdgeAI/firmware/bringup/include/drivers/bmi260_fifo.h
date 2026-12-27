#ifndef WATCH_CLOCK_BMI260_FIFO_H_
#define WATCH_CLOCK_BMI260_FIFO_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define BMI260_FIFO_SAMPLE_ACC (1U << 0)
#define BMI260_FIFO_SAMPLE_GYR (1U << 1)

/* Bosch BMI260 Sensor Time: 24-bit counter, 39.0625 us/LSB (= 1 / 25600 s). */
#define BMI260_SENSOR_TIME_MASK 0x00FFFFFFU
#define BMI260_SENSOR_TIME_WRAP_TICKS 0x01000000ULL
#define BMI260_SENSOR_TIME_HZ 25600U
#define BMI260_TIME_RATE_Q24_ONE (1U << 24)

enum bmi260_sensor_time_event {
	BMI260_ST_EVENT_INIT = 0,
	BMI260_ST_EVENT_OK = 1,
	BMI260_ST_EVENT_ROLLOVER = 2,
	BMI260_ST_EVENT_SENSOR_RESET = 3,
	BMI260_ST_EVENT_DISCONTINUITY = 4,
};

enum bmi260_ts_fail_cause {
	BMI260_TS_FAIL_NONE = 0,
	BMI260_TS_FAIL_NO_ST = 1,
	BMI260_TS_FAIL_INCOMPLETE = 2,
	BMI260_TS_FAIL_DISC_FRAME = 3,
	BMI260_TS_FAIL_DISC_MCU = 4,
	BMI260_TS_FAIL_OTHER = 5,
};

struct bmi260_fifo_sample {
	int16_t accel[3];
	int16_t gyro[3];
	uint64_t sample_index;
	uint64_t sensor_time_ext;
	uint64_t timestamp_us;
	uint8_t sensors;
	uint8_t int_tags;
	bool timestamp_valid;
};

struct bmi260_fifo_result {
	size_t sample_count;
	uint32_t skip_frame_count;
	uint32_t skipped_frames;
	uint32_t timeline_frame_count;
	uint32_t input_config_frames;
	uint32_t uninitialized_frames;
	uint32_t invalid_frames;
	uint32_t sensor_time;
	uint8_t input_config_flags;
	uint32_t input_config_sensor_time;
	uint64_t sensor_time_cycle;
	bool sensor_time_valid;
	bool input_config_valid;
	size_t incomplete_bytes;
	uint16_t chunk_count;
	uint16_t inter_chunk_incomplete;
	uint16_t inter_chunk_no_st;
	bool final_chunk_incomplete;
	bool final_chunk_had_st;
	uint32_t max_i2c_us;
	uint32_t max_fill_bytes;
};

struct bmi260_sensor_time_tracker {
	uint64_t extended_ticks;
	uint64_t last_mcu_us;
	uint64_t verified_tick_sum;
	uint64_t verified_frame_sum;
	uint32_t last_raw_24bit;
	uint32_t odr_hz;
	uint32_t ticks_per_sample;
	uint32_t rollover_count;
	uint32_t reset_count;
	uint32_t discontinuity_count;
	bool initialized;
	bool last_step_frame_ok;
	bool last_step_mcu_ok;
};

struct bmi260_time_sync_snapshot {
	uint32_t sync_epoch;
	uint32_t odr_hz;
	uint32_t ticks_per_sample;
	uint64_t last_sample_index;
	uint64_t anchor_sensor_time;
	uint64_t anchor_mcu_us;
	/*
	 * Relative rate error between MCU monotonic clock and nominal BMI260 Sensor Time:
	 * drift_ppm = ((delta_mcu_us - delta_st_nom_us) / delta_st_nom_us) * 1e6.
	 * Negative value (e.g. -10020 ppm) means MCU clock ticks slower than BMI260 nominal.
	 */
	int32_t drift_ppm;
	uint32_t rate_q24;
	uint32_t mcu_sample_dt_us;
	uint32_t st_sample_dt_us;
	uint32_t rollover_count;
	uint32_t reset_count;
	uint32_t discontinuity_count;
	bool rate_locked;
	bool valid;
};

struct bmi260_time_sync {
	struct bmi260_sensor_time_tracker st_tracker;
	uint64_t next_sample_index;
	uint64_t anchor_st;
	uint64_t anchor_mcu_us;
	uint64_t slope_base_st;
	uint64_t slope_base_mcu_us;
	uint64_t win_best_st;
	uint64_t win_best_mcu_us;
	int64_t win_best_residual_us;
	uint64_t last_emitted_ts_us;
	uint32_t sync_epoch;
	uint32_t rate_q24;
	int32_t drift_ppm;
	uint32_t mcu_sample_dt_us;
	uint32_t st_sample_dt_us;
	uint32_t frames_since_st;
	bool anchor_valid;
	bool win_best_valid;
	bool rate_locked;
	bool has_emitted_ts;
};

uint32_t bmi260_sensor_time_ticks_per_sample(uint32_t odr_hz);
uint64_t bmi260_sensor_time_ticks_to_nom_us(uint64_t ticks);
int bmi260_sensor_time_tracker_init(struct bmi260_sensor_time_tracker *tracker,
				    uint32_t odr_hz);
int bmi260_sensor_time_tracker_update(struct bmi260_sensor_time_tracker *tracker,
				      uint32_t raw_24bit,
				      uint32_t expected_frames,
				      uint64_t mcu_us,
				      enum bmi260_sensor_time_event *event_out,
				      uint64_t *extended_out);

int bmi260_time_sync_init(struct bmi260_time_sync *sync, uint32_t odr_hz);
int bmi260_time_sync_process_batch(struct bmi260_time_sync *sync,
				   struct bmi260_fifo_sample *samples,
				   const struct bmi260_fifo_result *result,
				   uint64_t mcu_read_end_us,
				   enum bmi260_sensor_time_event *st_event_out);
enum bmi260_ts_fail_cause bmi260_ts_classify_failure(
	const struct bmi260_time_sync *sync,
	const struct bmi260_fifo_sample *samples,
	const struct bmi260_fifo_result *result,
	enum bmi260_sensor_time_event st_event,
	int sync_ret);
void bmi260_time_sync_get_snapshot(const struct bmi260_time_sync *sync,
				   struct bmi260_time_sync_snapshot *snapshot);
int bmi260_time_sync_map_st_to_mcu(const struct bmi260_time_sync_snapshot *snapshot,
				   uint64_t sensor_time_ext,
				   uint64_t *mcu_us_out);
int bmi260_time_sync_map_mcu_to_st(const struct bmi260_time_sync_snapshot *snapshot,
				   uint64_t mcu_us,
				   uint64_t *sensor_time_ext_out);

int bmi260_fifo_parse(const uint8_t *data, size_t length,
		      struct bmi260_fifo_sample *samples, size_t sample_capacity,
		      struct bmi260_fifo_result *result);
int bmi260_fifo_accumulate_chunk(struct bmi260_fifo_result *result,
				 const struct bmi260_fifo_result *chunk_result,
				 int chunk_ret,
				 uint64_t fifo_read_end_cycle,
				 bool *have_prev_chunk,
				 bool *prev_incomp,
				 bool *prev_no_st,
				 bool *done_out,
				 int *exit_ret_out);
int bmi260_fifo_interpolate_timestamps(struct bmi260_fifo_sample *samples,
				       size_t sample_count,
				       uint64_t last_sample_time_us,
				       uint32_t sample_period_us_q16);
int bmi260_fifo_parser_selftest(void);

#endif /* WATCH_CLOCK_BMI260_FIFO_H_ */
