#ifndef WATCH_CLOCK_BMI260_H_
#define WATCH_CLOCK_BMI260_H_

#include <stdbool.h>
#include <stdint.h>

#include "drivers/bmi260_fifo.h"

struct bmi260_sample {
	int16_t accel_x;
	int16_t accel_y;
	int16_t accel_z;
	int16_t gyro_x;
	int16_t gyro_y;
	int16_t gyro_z;
	uint64_t sample_index;
	uint64_t sensor_time_ext;
	uint64_t timestamp_us;
	uint32_t sample_period_us;
	bool int1_active;
	bool timestamp_valid;
	uint32_t int1_event_count;
};

typedef void (*bmi260_fifo_batch_cb_t)(const struct bmi260_fifo_sample *samples,
				       size_t sample_count,
				       bool fifo_overflow_seen);

int bmi260_init(void);
int bmi260_read_sample(struct bmi260_sample *sample);
int bmi260_get_latest_sample(struct bmi260_sample *sample, uint32_t *sample_count);
int bmi260_register_fifo_batch_cb(bmi260_fifo_batch_cb_t cb);
void bmi260_get_fifo_error_counts(uint32_t *fifo_overflow_out, uint32_t *i2c_errors_out);
int bmi260_get_time_sync_snapshot(struct bmi260_time_sync_snapshot *snapshot);
int bmi260_capture_sync_event(uint64_t *mcu_us_out,
			      uint64_t *est_sensor_time_ext_out,
			      struct bmi260_time_sync_snapshot *snapshot_out);
int bmi260_fifo_read(struct bmi260_fifo_sample *samples, size_t sample_capacity,
		     struct bmi260_fifo_result *result);
void bmi260_notify_session_start(uint16_t session_id);
void bmi260_notify_session_stop(uint16_t session_id);

#endif
