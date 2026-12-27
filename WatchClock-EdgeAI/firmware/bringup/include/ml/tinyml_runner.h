#ifndef WATCH_CLOCK_TINYML_RUNNER_H_
#define WATCH_CLOCK_TINYML_RUNNER_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "drivers/bmi260_fifo.h"

#ifdef __cplusplus
extern "C" {
#endif

struct tinyml_live_stats {
	uint32_t inferences_total;
	uint32_t inferences_heel;
	uint32_t inferences_forefoot;
	uint32_t acc_lat_us_last;
	uint32_t gyr_lat_us_last;
	uint32_t fuse_lat_us_max;
	uint32_t ring_drop_count;
	uint32_t acc_arena_used_bytes;
	uint32_t gyr_arena_used_bytes;
	int8_t last_q_acc_ff;
	int8_t last_q_gyr_ff;
	uint16_t last_p_fuse_permille;
	uint8_t last_pred;
	bool models_ready;
};

int tinyml_runner_init(void);
void tinyml_runner_on_imu_batch(const struct bmi260_fifo_sample *samples,
				  size_t sample_count,
				  bool fifo_overflow_seen);
void tinyml_runner_get_stats(struct tinyml_live_stats *stats_out);

#ifdef __cplusplus
}
#endif

#endif
