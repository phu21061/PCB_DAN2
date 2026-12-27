#include "drivers/bmi260.h"

#include <errno.h>
#include <string.h>

#include <zephyr/device.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/util.h>

#include "bmi260_init_data.h"
#include "diagnostics/ble_diag.h"
#include "drivers/bmi260_fifo.h"
#include "drivers/oled_display.h"

LOG_MODULE_REGISTER(bmi260, LOG_LEVEL_INF);

#define BMI260_I2C_NODE DT_NODELABEL(i2c21)
#define BMI260_I2C_ADDRESS 0x68U
#define BMI260_INT1_NODE DT_NODELABEL(imu_int1)

#define BMI260_REG_CHIP_ID 0x00U
#define BMI260_REG_STATUS 0x03U
#define BMI260_REG_DATA_START 0x0CU
#define BMI260_REG_INT_STATUS_1 0x1DU
#define BMI260_REG_FIFO_LENGTH_0 0x24U
#define BMI260_REG_FIFO_DATA 0x26U
#define BMI260_REG_FIFO_WTM_0 0x46U
#define BMI260_REG_FIFO_CONFIG_0 0x48U
#define BMI260_REG_FIFO_CONFIG_1 0x49U
#define BMI260_REG_ACC_CONF 0x40U
#define BMI260_REG_ACC_RANGE 0x41U
#define BMI260_REG_GYR_CONF 0x42U
#define BMI260_REG_GYR_RANGE 0x43U
#define BMI260_REG_FIFO_DOWNS 0x45U
#define BMI260_REG_INT1_IO_CTRL 0x53U
#define BMI260_REG_INT_MAP_DATA 0x58U
#define BMI260_REG_INT_LATCH 0x55U
#define BMI260_REG_INIT_CTRL 0x59U
#define BMI260_REG_INIT_ADDR_0 0x5BU
#define BMI260_REG_INIT_ADDR_1 0x5CU
#define BMI260_REG_INIT_DATA 0x5EU
#define BMI260_REG_INTERNAL_STATUS 0x21U
#define BMI260_REG_INTERNAL_ERROR 0x5FU
#define BMI260_REG_PWR_CONF 0x7CU
#define BMI260_REG_PWR_CTRL 0x7DU
#define BMI260_REG_CMD 0x7EU

#define BMI260_REG_FIFO_CONFIG_0_VALUE 0x02U /* Sensor Time enabled, stream mode. */
#define BMI260_FIFO_HEADER_MODE 0x10U
#define BMI260_FIFO_ACC_GYR_HEADER_MODE 0xD0U
#define BMI260_FIFO_WATERMARK_BYTES 130U
#define BMI260_INT1_FIFO_FULL_WATERMARK_MAP 0x03U
#define BMI260_INT_STATUS_FIFO_FULL BIT(0)
#define BMI260_INT_STATUS_FIFO_WATERMARK BIT(1)
#define BMI260_FIFO_SAMPLE_CAPACITY 160U
#define BMI260_FIFO_THREAD_STACK_SIZE 2048U
#define BMI260_FIFO_STATS_PERIOD_MS 1000U

#define BMI260_CHIP_ID 0x27U
#define BMI260_SOFT_RESET_CMD 0xB6U
#define BMI260_INIT_PREPARE 0x00U
#define BMI260_INIT_COMPLETE 0x01U
#define BMI260_INIT_STATUS_READY 0x01U
#define BMI260_INIT_STATUS_MASK 0x0FU
/* Bosch BMI2xx INTERNAL_ERROR (0x5F): bit 0 is reserved (reads 1); actual error flags are bits 1, 2, 4. */
#define BMI260_INTERNAL_ERROR_MASK (BIT(1) | BIT(2) | BIT(4))
#define BMI260_INIT_DATA_CHUNK_SIZE 32U
#define BMI260_INIT_POLL_INTERVAL_MS 2U
#define BMI260_INIT_TIMEOUT_MS 200U
#define BMI260_REGISTER_ACCESS_DELAY_US 450U
#define BMI260_RESET_ACCESS_DELAY_MS 2U
#define BMI260_SENSOR_STARTUP_DELAY_MS 80U
#define BMI260_SENSOR_CONFIG_BASE 0xA0U
#define BMI260_ODR_50_HZ 0x07U
#define BMI260_ODR_100_HZ 0x08U
#define BMI260_ODR_200_HZ 0x09U
#define BMI260_ODR_MASK 0x0FU
#if CONFIG_WATCH_CLOCK_BMI260_ODR_HZ == 50
#define BMI260_CONFIGURED_ODR BMI260_ODR_50_HZ
#elif CONFIG_WATCH_CLOCK_BMI260_ODR_HZ == 100
#define BMI260_CONFIGURED_ODR BMI260_ODR_100_HZ
#elif CONFIG_WATCH_CLOCK_BMI260_ODR_HZ == 200
#define BMI260_CONFIGURED_ODR BMI260_ODR_200_HZ
#else
#error "Unsupported WATCH_CLOCK_BMI260_ODR_HZ"
#endif
#define BMI260_ACCEL_CONFIG (BMI260_SENSOR_CONFIG_BASE | BMI260_CONFIGURED_ODR)
#define BMI260_ACCEL_RANGE_MASK 0x03U
#if CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 2
#define BMI260_ACCEL_RANGE_VAL 0x00U
#define BMI260_ACCEL_SENS_LSB_PER_G 16384U
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 4
#define BMI260_ACCEL_RANGE_VAL 0x01U
#define BMI260_ACCEL_SENS_LSB_PER_G 8192U
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 8
#define BMI260_ACCEL_RANGE_VAL 0x02U
#define BMI260_ACCEL_SENS_LSB_PER_G 4096U
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 16
#define BMI260_ACCEL_RANGE_VAL 0x03U
#define BMI260_ACCEL_SENS_LSB_PER_G 2048U
#else
#error "Unsupported WATCH_CLOCK_BMI260_ACCEL_RANGE_G"
#endif

#define BMI260_GYRO_CONFIG (BMI260_SENSOR_CONFIG_BASE | BMI260_CONFIGURED_ODR)
#define BMI260_GYRO_RANGE_MASK 0x07U
#if CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 500
#define BMI260_GYRO_RANGE_VAL 0x02U
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 1000
#define BMI260_GYRO_RANGE_VAL 0x01U
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 2000
#define BMI260_GYRO_RANGE_VAL 0x00U
#else
#error "Unsupported WATCH_CLOCK_BMI260_GYRO_RANGE_DPS"
#endif
#define BMI260_POWER_ENABLE_ACC_GYR_TEMP 0x0EU
#define BMI260_POWER_CONF_APS_DISABLED 0x00U
#define BMI260_INT1_PUSH_PULL_ACTIVE_HIGH 0x0AU
#define BMI260_SAMPLE_BYTES 12U
#define BMI260_FIFO_CAPACITY_BYTES 2048U
#define BMI260_FIFO_READ_CHUNK_MAX 255U
#define BMI260_FIFO_SENSOR_TIME_BYTES 4U
#define BMI260_FIFO_DRAIN_MAX_READS 16U
#define BMI260_FIFO_DOWNS_FILTERED_NO_DOWNSAMPLING 0x88U
#define BMI260_STATUS_GYR_DATA_READY BIT(6)
#define BMI260_STATUS_ACC_DATA_READY BIT(7)
#define BMI260_STATUS_SIX_AXIS_READY \
	(BMI260_STATUS_GYR_DATA_READY | BMI260_STATUS_ACC_DATA_READY)

static const struct device *const bmi260_i2c = DEVICE_DT_GET(BMI260_I2C_NODE);
static const struct gpio_dt_spec bmi260_int1 =
	GPIO_DT_SPEC_GET(BMI260_INT1_NODE, gpios);
static struct gpio_callback bmi260_int1_callback;
static atomic_t bmi260_int1_events;
static atomic_t bmi260_fifo_samples_total;
static atomic_t bmi260_fifo_frame_errors;
static atomic_t bmi260_fifo_overflow_count;
static atomic_t bmi260_fifo_i2c_errors;
static atomic_t bmi260_fifo_full_events;
static atomic_t bmi260_fifo_watermark_events;
static atomic_t bmi260_fifo_skip_frames;
static atomic_t bmi260_fifo_skipped_samples;
static atomic_t bmi260_fifo_drain_errors;
static atomic_t bmi260_fifo_capacity_errors;
static atomic_t bmi260_fifo_last_sensor_time;
static atomic_t bmi260_fifo_max_fill_bytes;
static atomic_t bmi260_fifo_max_drain_interval_ms;
static atomic_t bmi260_fifo_max_i2c_read_us;
static atomic_t bmi260_fifo_max_irq_latency_us;
static atomic_t bmi260_fifo_timestamped_samples;
static atomic_t bmi260_fifo_untimestamped_samples;
static atomic_t bmi260_ts_valid_batches;
static atomic_t bmi260_ts_invalid_batches;
static atomic_t bmi260_ts_fail_no_st_batches;
static atomic_t bmi260_ts_fail_no_st_samples;
static atomic_t bmi260_ts_fail_incomp_batches;
static atomic_t bmi260_ts_fail_incomp_samples;
static atomic_t bmi260_ts_fail_disc_frame_batches;
static atomic_t bmi260_ts_fail_disc_frame_samples;
static atomic_t bmi260_ts_fail_disc_mcu_batches;
static atomic_t bmi260_ts_fail_disc_mcu_samples;
static atomic_t bmi260_ts_fail_other_batches;
static atomic_t bmi260_ts_fail_other_samples;
static atomic_t bmi260_eagain_batches;
static atomic_t bmi260_eagain_samples;
static atomic_t bmi260_eagain_inv_batches;
static atomic_t bmi260_eagain_inv_samples;
static atomic_t bmi260_inter_chunk_incomplete;
static atomic_t bmi260_inter_chunk_no_st;
static atomic_t bmi260_final_chunk_incomplete;
static atomic_t bmi260_final_chunk_no_st;
static atomic_t bmi260_max_batch_samples;
static atomic_t bmi260_invalid_run_count;
static atomic_t bmi260_max_invalid_run_batches;
static atomic_t bmi260_max_invalid_run_samples;
static atomic_t bmi260_session_start_seq;
static atomic_t bmi260_session_stop_seq;
static atomic_t bmi260_pending_session_id;
static atomic_t bmi260_fifo_sample_period_us;
static atomic_t bmi260_fifo_latest_t0_ms;
static atomic_t bmi260_fifo_runtime_active;
static struct k_spinlock bmi260_latest_sample_lock;
static struct k_spinlock bmi260_irq_timestamp_lock;
static struct k_spinlock bmi260_time_sync_lock;
static struct k_spinlock bmi260_batch_cb_lock;
static bmi260_fifo_batch_cb_t bmi260_fifo_batch_cb;
static struct bmi260_sample bmi260_latest_sample;
static bool bmi260_latest_sample_valid;
static uint32_t bmi260_pending_irq_cycle;
static bool bmi260_irq_timestamp_pending;
static struct bmi260_time_sync bmi260_time_sync_state;
K_SEM_DEFINE(bmi260_fifo_sem, 0, 1);
K_SEM_DEFINE(bmi260_fifo_consumer_ready_sem, 0, 1);
K_SEM_DEFINE(bmi260_fifo_start_sem, 0, 1);
static struct bmi260_fifo_sample bmi260_fifo_samples[BMI260_FIFO_SAMPLE_CAPACITY];

static void bmi260_update_max(atomic_t *maximum, uint32_t value)
{
	atomic_val_t previous = atomic_get(maximum);
	while ((uint32_t)previous < value) {
		if (atomic_cas(maximum, previous, (atomic_val_t)value)) {
			break;
		}
		previous = atomic_get(maximum);
	}
}

static uint32_t bmi260_update_max_read_us(uint32_t start_cycle)
{
	const uint32_t elapsed_us = k_cyc_to_us_floor32(k_cycle_get_32() - start_cycle);
	if (atomic_get(&bmi260_fifo_runtime_active) != 0) {
		bmi260_update_max(&bmi260_fifo_max_i2c_read_us, elapsed_us);
	}
	return elapsed_us;
}

struct bmi260_session_diag {
	bool active;
	uint16_t session_id;
	uint32_t prev_drain_ms;
	uint32_t samples;
	uint32_t valid_samples;
	uint32_t inv_samples;
	uint32_t valid_batches;
	uint32_t inv_batches;
	uint32_t fail_batches[6];
	uint32_t fail_samples[6];
	uint32_t eagain_batches;
	uint32_t eagain_samples;
	uint32_t eagain_inv_batches;
	uint32_t eagain_inv_samples;
	uint32_t inter_incomp;
	uint32_t inter_no_st;
	uint32_t final_incomp;
	uint32_t final_no_st;
	uint32_t runs;
	uint32_t runs_1b;
	uint32_t runs_mb;
	uint32_t min_run_b;
	uint32_t max_run_b;
	uint32_t min_run_s;
	uint32_t max_run_s;
	uint32_t cur_run_b;
	uint32_t cur_run_s;
	uint32_t max_batch_samples;
	uint32_t max_fill_bytes;
	uint32_t max_drain_ms;
	uint32_t max_i2c_us;
	uint32_t max_irq_us;
	uint32_t overflow_count;
	uint32_t i2c_errors;
	uint32_t frame_errors;
	uint32_t ts_disc;
};

static void bmi260_ses_reset(struct bmi260_session_diag *ses, uint16_t session_id)
{
	memset(ses, 0, sizeof(*ses));
	ses->active = true;
	ses->session_id = session_id;
}

static void bmi260_ses_close_run(struct bmi260_session_diag *ses)
{
	if (ses->cur_run_b == 0U) {
		return;
	}
	ses->runs++;
	if (ses->cur_run_b == 1U) {
		ses->runs_1b++;
	} else {
		ses->runs_mb++;
	}
	if (ses->min_run_b == 0U || ses->cur_run_b < ses->min_run_b) {
		ses->min_run_b = ses->cur_run_b;
	}
	if (ses->cur_run_b > ses->max_run_b) {
		ses->max_run_b = ses->cur_run_b;
	}
	if (ses->min_run_s == 0U || ses->cur_run_s < ses->min_run_s) {
		ses->min_run_s = ses->cur_run_s;
	}
	if (ses->cur_run_s > ses->max_run_s) {
		ses->max_run_s = ses->cur_run_s;
	}
	ses->cur_run_b = 0U;
	ses->cur_run_s = 0U;
}

static void bmi260_ses_log(const struct bmi260_session_diag *ses, bool is_final)
{
	struct oled_display_diag od;
	oled_display_get_session_diag(&od);
	const char mode_ch = oled_display_get_rec_mode_char();
	const uint32_t cause_sum =
		ses->fail_samples[BMI260_TS_FAIL_NO_ST] +
		ses->fail_samples[BMI260_TS_FAIL_INCOMPLETE] +
		ses->fail_samples[BMI260_TS_FAIL_DISC_FRAME] +
		ses->fail_samples[BMI260_TS_FAIL_DISC_MCU] +
		ses->fail_samples[BMI260_TS_FAIL_OTHER];
	uint32_t runs = ses->runs;
	uint32_t runs_1b = ses->runs_1b;
	uint32_t runs_mb = ses->runs_mb;
	uint32_t min_rb = ses->min_run_b;
	uint32_t max_rb = ses->max_run_b;
	uint32_t min_rs = ses->min_run_s;
	uint32_t max_rs = ses->max_run_s;
	if (ses->cur_run_b > 0U) {
		runs++;
		if (ses->cur_run_b == 1U) {
			runs_1b++;
		} else {
			runs_mb++;
		}
		min_rb = (min_rb == 0U) ? ses->cur_run_b : MIN(min_rb, ses->cur_run_b);
		max_rb = MAX(max_rb, ses->cur_run_b);
		min_rs = (min_rs == 0U) ? ses->cur_run_s : MIN(min_rs, ses->cur_run_s);
		max_rs = MAX(max_rs, ses->cur_run_s);
	}

	if (is_final) {
		LOG_INF("BMI260_SES_FINAL sid=%u oled=%c samp=%u valid=%u inv=%u vb=%u ib=%u no_st=%u/%u incomp=%u/%u disc_f=%u/%u disc_m=%u/%u other=%u/%u sum_ok=%u eagain=%u/%u eagain_inv=%u/%u",
			ses->session_id,
			mode_ch,
			ses->samples,
			ses->valid_samples,
			ses->inv_samples,
			ses->valid_batches,
			ses->inv_batches,
			ses->fail_batches[BMI260_TS_FAIL_NO_ST],
			ses->fail_samples[BMI260_TS_FAIL_NO_ST],
			ses->fail_batches[BMI260_TS_FAIL_INCOMPLETE],
			ses->fail_samples[BMI260_TS_FAIL_INCOMPLETE],
			ses->fail_batches[BMI260_TS_FAIL_DISC_FRAME],
			ses->fail_samples[BMI260_TS_FAIL_DISC_FRAME],
			ses->fail_batches[BMI260_TS_FAIL_DISC_MCU],
			ses->fail_samples[BMI260_TS_FAIL_DISC_MCU],
			ses->fail_batches[BMI260_TS_FAIL_OTHER],
			ses->fail_samples[BMI260_TS_FAIL_OTHER],
			(cause_sum == ses->inv_samples) ? 1U : 0U,
			ses->eagain_batches,
			ses->eagain_samples,
			ses->eagain_inv_batches,
			ses->eagain_inv_samples);

		LOG_INF("BMI260_SES_BUS_FINAL sid=%u oled=%c mid=%u/%u end=%u/%u runs=%u 1b=%u mb=%u run_b=%u..%u run_s=%u..%u max_b_s=%u fill=%u drn=%u i2c=%u irq=%u disc=%u ovf=%u i2c_err=%u ferr=%u oled_us=%u pg_max=%u fl=%u skip=%u",
			ses->session_id,
			mode_ch,
			ses->inter_incomp,
			ses->inter_no_st,
			ses->final_incomp,
			ses->final_no_st,
			runs,
			runs_1b,
			runs_mb,
			min_rb,
			max_rb,
			min_rs,
			max_rs,
			ses->max_batch_samples,
			ses->max_fill_bytes,
			ses->max_drain_ms,
			ses->max_i2c_us,
			ses->max_irq_us,
			ses->ts_disc,
			ses->overflow_count,
			ses->i2c_errors,
			ses->frame_errors,
			od.max_flush_us,
			od.dirty_pages_max,
			od.flush_count,
			od.paused_skips);
		return;
	}

	LOG_DBG("BMI260_SES_DIAG sid=%u oled=%c samp=%u valid=%u inv=%u vb=%u ib=%u no_st=%u/%u incomp=%u/%u disc_f=%u/%u disc_m=%u/%u other=%u/%u sum_ok=%u eagain=%u/%u eagain_inv=%u/%u",
		ses->session_id,
		mode_ch,
		ses->samples,
		ses->valid_samples,
		ses->inv_samples,
		ses->valid_batches,
		ses->inv_batches,
		ses->fail_batches[BMI260_TS_FAIL_NO_ST],
		ses->fail_samples[BMI260_TS_FAIL_NO_ST],
		ses->fail_batches[BMI260_TS_FAIL_INCOMPLETE],
		ses->fail_samples[BMI260_TS_FAIL_INCOMPLETE],
		ses->fail_batches[BMI260_TS_FAIL_DISC_FRAME],
		ses->fail_samples[BMI260_TS_FAIL_DISC_FRAME],
		ses->fail_batches[BMI260_TS_FAIL_DISC_MCU],
		ses->fail_samples[BMI260_TS_FAIL_DISC_MCU],
		ses->fail_batches[BMI260_TS_FAIL_OTHER],
		ses->fail_samples[BMI260_TS_FAIL_OTHER],
		(cause_sum == ses->inv_samples) ? 1U : 0U,
		ses->eagain_batches,
		ses->eagain_samples,
		ses->eagain_inv_batches,
		ses->eagain_inv_samples);

	LOG_DBG("BMI260_SES_BUS sid=%u oled=%c mid=%u/%u end=%u/%u runs=%u 1b=%u mb=%u run_b=%u..%u run_s=%u..%u max_b_s=%u fill=%u drn=%u i2c=%u irq=%u disc=%u ovf=%u i2c_err=%u ferr=%u oled_us=%u pg_max=%u fl=%u skip=%u",
		ses->session_id,
		mode_ch,
		ses->inter_incomp,
		ses->inter_no_st,
		ses->final_incomp,
		ses->final_no_st,
		runs,
		runs_1b,
		runs_mb,
		min_rb,
		max_rb,
		min_rs,
		max_rs,
		ses->max_batch_samples,
		ses->max_fill_bytes,
		ses->max_drain_ms,
		ses->max_i2c_us,
		ses->max_irq_us,
		ses->ts_disc,
		ses->overflow_count,
		ses->i2c_errors,
		ses->frame_errors,
		od.max_flush_us,
		od.dirty_pages_max,
		od.flush_count,
		od.paused_skips);
}

void bmi260_notify_session_start(uint16_t session_id)
{
	atomic_set(&bmi260_pending_session_id, (atomic_val_t)session_id);
	atomic_inc(&bmi260_session_start_seq);
}

void bmi260_notify_session_stop(uint16_t session_id)
{
	ARG_UNUSED(session_id);
	atomic_inc(&bmi260_session_stop_seq);
	k_sem_give(&bmi260_fifo_sem);
}

static void bmi260_cache_latest_fifo_sample(const struct bmi260_fifo_result *result)
{
	if (result->sample_count == 0U) {
		return;
	}
	const struct bmi260_fifo_sample *fifo_sample =
		&bmi260_fifo_samples[result->sample_count - 1U];
	k_spinlock_key_t key = k_spin_lock(&bmi260_latest_sample_lock);
	if ((fifo_sample->sensors & BMI260_FIFO_SAMPLE_ACC) != 0U) {
		bmi260_latest_sample.accel_x = fifo_sample->accel[0];
		bmi260_latest_sample.accel_y = fifo_sample->accel[1];
		bmi260_latest_sample.accel_z = fifo_sample->accel[2];
	}
	if ((fifo_sample->sensors & BMI260_FIFO_SAMPLE_GYR) != 0U) {
		bmi260_latest_sample.gyro_x = fifo_sample->gyro[0];
		bmi260_latest_sample.gyro_y = fifo_sample->gyro[1];
		bmi260_latest_sample.gyro_z = fifo_sample->gyro[2];
	}
	bmi260_latest_sample.sample_index = fifo_sample->sample_index;
	bmi260_latest_sample.sensor_time_ext = fifo_sample->sensor_time_ext;
	bmi260_latest_sample.timestamp_us = fifo_sample->timestamp_us;
	bmi260_latest_sample.timestamp_valid = fifo_sample->timestamp_valid;
	bmi260_latest_sample.sample_period_us =
		(uint32_t)atomic_get(&bmi260_fifo_sample_period_us);
	bmi260_latest_sample.int1_active = false;
	bmi260_latest_sample.int1_event_count =
		(uint32_t)atomic_get(&bmi260_int1_events);
	bmi260_latest_sample_valid = true;
	k_spin_unlock(&bmi260_latest_sample_lock, key);
}

static int bmi260_write_register(uint8_t reg, uint8_t value);
static int bmi260_read_register(uint8_t reg, uint8_t *value);
static void bmi260_fifo_consumer(void *arg1, void *arg2, void *arg3);
K_THREAD_DEFINE(bmi260_fifo_consumer_thread, BMI260_FIFO_THREAD_STACK_SIZE,
		bmi260_fifo_consumer, NULL, NULL, NULL, K_PRIO_PREEMPT(2), 0, 0);

static void bmi260_int1_isr(const struct device *port,
			    struct gpio_callback *callback, gpio_port_pins_t pins)
{
	ARG_UNUSED(port);
	ARG_UNUSED(callback);
	ARG_UNUSED(pins);
	atomic_inc(&bmi260_int1_events);
	k_spinlock_key_t key = k_spin_lock(&bmi260_irq_timestamp_lock);
	if (!bmi260_irq_timestamp_pending) {
		bmi260_pending_irq_cycle = k_cycle_get_32();
		bmi260_irq_timestamp_pending = true;
	}
	k_spin_unlock(&bmi260_irq_timestamp_lock, key);
	k_sem_give(&bmi260_fifo_sem);
}

static void bmi260_fifo_consumer(void *arg1, void *arg2, void *arg3)
{
	ARG_UNUSED(arg1);
	ARG_UNUSED(arg2);
	ARG_UNUSED(arg3);
	k_sem_give(&bmi260_fifo_consumer_ready_sem);
	(void)k_sem_take(&bmi260_fifo_start_sem, K_FOREVER);
	int64_t stats_start_ms = k_uptime_get();
	int64_t stats_log_ms = stats_start_ms;
	uint32_t previous_drain_ms = (uint32_t)stats_start_ms;
	uint32_t stats_last_sample_count = 0U;
	k_spinlock_key_t sync_init_key = k_spin_lock(&bmi260_time_sync_lock);
	(void)bmi260_time_sync_init(&bmi260_time_sync_state, CONFIG_WATCH_CLOCK_BMI260_ODR_HZ);
	k_spin_unlock(&bmi260_time_sync_lock, sync_init_key);
	atomic_set(&bmi260_fifo_sample_period_us,
		   (atomic_val_t)(1000000U / CONFIG_WATCH_CLOCK_BMI260_ODR_HZ));
	bool previous_fifo_full = false;
	bool previous_watermark = false;
	uint32_t cur_invalid_run_batches = 0U;
	uint32_t cur_invalid_run_samples = 0U;
	struct bmi260_session_diag ses;
	memset(&ses, 0, sizeof(ses));
	atomic_val_t seen_start_seq = atomic_get(&bmi260_session_start_seq);
	atomic_val_t seen_stop_seq = atomic_get(&bmi260_session_stop_seq);

	while (true) {
		(void)k_sem_take(&bmi260_fifo_sem, K_MSEC(BMI260_FIFO_STATS_PERIOD_MS));

		const atomic_val_t stop_seq_top = atomic_get(&bmi260_session_stop_seq);
		if (stop_seq_top != seen_stop_seq) {
			seen_stop_seq = stop_seq_top;
			if (ses.active) {
				bmi260_ses_close_run(&ses);
				bmi260_ses_log(&ses, true);
				ses.active = false;
			}
		}
		const atomic_val_t start_seq_top = atomic_get(&bmi260_session_start_seq);
		if (start_seq_top != seen_start_seq) {
			seen_start_seq = start_seq_top;
			bmi260_ses_reset(&ses, (uint16_t)atomic_get(&bmi260_pending_session_id));
		}

		const uint32_t drain_start_ms = k_uptime_get_32();
		if (previous_drain_ms != 0U) {
			bmi260_update_max(&bmi260_fifo_max_drain_interval_ms,
					  drain_start_ms - previous_drain_ms);
		}
		previous_drain_ms = drain_start_ms;
		uint32_t drain_interval_ses = 0U;
		if (ses.active) {
			if (ses.prev_drain_ms != 0U) {
				drain_interval_ses = drain_start_ms - ses.prev_drain_ms;
			}
			ses.prev_drain_ms = drain_start_ms;
		}

		k_spinlock_key_t irq_key = k_spin_lock(&bmi260_irq_timestamp_lock);
		const bool had_pending_irq = bmi260_irq_timestamp_pending;
		const uint32_t irq_cycle = bmi260_pending_irq_cycle;
		bmi260_irq_timestamp_pending = false;
		k_spin_unlock(&bmi260_irq_timestamp_lock, irq_key);
		uint32_t irq_latency_us = 0U;
		if (had_pending_irq) {
			irq_latency_us = k_cyc_to_us_floor32(k_cycle_get_32() - irq_cycle);
			bmi260_update_max(&bmi260_fifo_max_irq_latency_us, irq_latency_us);
		}

		uint8_t int_status = 0U;
		const uint32_t status_read_start = k_cycle_get_32();
		int ret = bmi260_read_register(BMI260_REG_INT_STATUS_1, &int_status);
		const uint32_t status_i2c_us = bmi260_update_max_read_us(status_read_start);
		if (ret != 0) {
			atomic_inc(&bmi260_fifo_i2c_errors);
			if (ses.active) {
				ses.i2c_errors++;
				ses.max_i2c_us = MAX(ses.max_i2c_us, status_i2c_us);
				ses.max_irq_us = MAX(ses.max_irq_us, irq_latency_us);
				ses.max_drain_ms = MAX(ses.max_drain_ms, drain_interval_ses);
			}
		} else {
			const bool fifo_full = (int_status & BMI260_INT_STATUS_FIFO_FULL) != 0U;
			const bool watermark =
				(int_status & BMI260_INT_STATUS_FIFO_WATERMARK) != 0U;
			if (fifo_full && !previous_fifo_full) {
				atomic_inc(&bmi260_fifo_full_events);
			}
			if (watermark && !previous_watermark) {
				atomic_inc(&bmi260_fifo_watermark_events);
			}
			previous_fifo_full = fifo_full;
			previous_watermark = watermark;

			struct bmi260_fifo_result result;
			ret = bmi260_fifo_read(bmi260_fifo_samples,
					       ARRAY_SIZE(bmi260_fifo_samples), &result);
			bool ses_batch_i2c_err = false;
			bool ses_batch_frame_err = false;
			if (ret == -EBADMSG) {
				if (result.invalid_frames == 0U) {
					atomic_inc(&bmi260_fifo_frame_errors);
					ses_batch_frame_err = true;
				}
			} else if (ret == -ENOSPC) {
				atomic_inc(&bmi260_fifo_capacity_errors);
			} else if (ret == -EAGAIN) {
				atomic_inc(&bmi260_fifo_drain_errors);
			} else if (ret != 0) {
				atomic_inc(&bmi260_fifo_i2c_errors);
				ses_batch_i2c_err = true;
			}
			if (ret == 0) {
				/* FIFO drained empty (below watermark and full thresholds). */
				previous_fifo_full = false;
				previous_watermark = false;
			}
			if (result.invalid_frames != 0U) {
				atomic_add(&bmi260_fifo_frame_errors,
					   (atomic_val_t)result.invalid_frames);
			}
			const uint64_t mcu_read_end_us = result.sensor_time_valid
				? k_cyc_to_us_floor64(result.sensor_time_cycle)
				: k_cyc_to_us_floor64(k_cycle_get_64());
			enum bmi260_sensor_time_event st_event = BMI260_ST_EVENT_OK;
			enum bmi260_ts_fail_cause ts_fail_cause = BMI260_TS_FAIL_NONE;
			struct bmi260_time_sync_snapshot sync_snap;
			k_spinlock_key_t sync_key = k_spin_lock(&bmi260_time_sync_lock);
			int sync_ret = bmi260_time_sync_process_batch(
				&bmi260_time_sync_state, bmi260_fifo_samples,
				&result, mcu_read_end_us, &st_event);
			if (result.sample_count != 0U) {
				ts_fail_cause = bmi260_ts_classify_failure(
					&bmi260_time_sync_state, bmi260_fifo_samples,
					&result, st_event, sync_ret);
			}
			bmi260_time_sync_get_snapshot(&bmi260_time_sync_state, &sync_snap);
			k_spin_unlock(&bmi260_time_sync_lock, sync_key);

			if (result.inter_chunk_incomplete != 0U) {
				atomic_add(&bmi260_inter_chunk_incomplete,
					   (atomic_val_t)result.inter_chunk_incomplete);
			}
			if (result.inter_chunk_no_st != 0U) {
				atomic_add(&bmi260_inter_chunk_no_st,
					   (atomic_val_t)result.inter_chunk_no_st);
			}
			if (result.chunk_count != 0U) {
				if (result.final_chunk_incomplete) {
					atomic_inc(&bmi260_final_chunk_incomplete);
				}
				if (!result.final_chunk_had_st) {
					atomic_inc(&bmi260_final_chunk_no_st);
				}
			}
			if (result.sample_count != 0U) {
				bmi260_update_max(&bmi260_max_batch_samples,
						  (uint32_t)result.sample_count);
			}

			const bool batch_ts_valid = (sync_ret == 0) &&
				(result.sample_count != 0U) &&
				bmi260_fifo_samples[0].timestamp_valid;
			if (batch_ts_valid) {
				atomic_inc(&bmi260_ts_valid_batches);
				atomic_add(&bmi260_fifo_timestamped_samples,
					   (atomic_val_t)result.sample_count);
				atomic_set(&bmi260_fifo_latest_t0_ms,
					   (atomic_val_t)(bmi260_fifo_samples[0].timestamp_us / 1000U));
				cur_invalid_run_batches = 0U;
				cur_invalid_run_samples = 0U;
			} else if (result.sample_count != 0U) {
				const atomic_val_t sc = (atomic_val_t)result.sample_count;
				atomic_inc(&bmi260_ts_invalid_batches);
				atomic_add(&bmi260_fifo_untimestamped_samples, sc);
				switch (ts_fail_cause) {
				case BMI260_TS_FAIL_NO_ST:
					atomic_inc(&bmi260_ts_fail_no_st_batches);
					atomic_add(&bmi260_ts_fail_no_st_samples, sc);
					break;
				case BMI260_TS_FAIL_INCOMPLETE:
					atomic_inc(&bmi260_ts_fail_incomp_batches);
					atomic_add(&bmi260_ts_fail_incomp_samples, sc);
					break;
				case BMI260_TS_FAIL_DISC_FRAME:
					atomic_inc(&bmi260_ts_fail_disc_frame_batches);
					atomic_add(&bmi260_ts_fail_disc_frame_samples, sc);
					break;
				case BMI260_TS_FAIL_DISC_MCU:
					atomic_inc(&bmi260_ts_fail_disc_mcu_batches);
					atomic_add(&bmi260_ts_fail_disc_mcu_samples, sc);
					break;
				default:
					atomic_inc(&bmi260_ts_fail_other_batches);
					atomic_add(&bmi260_ts_fail_other_samples, sc);
					break;
				}
				if (cur_invalid_run_batches == 0U) {
					atomic_inc(&bmi260_invalid_run_count);
				}
				cur_invalid_run_batches++;
				cur_invalid_run_samples += (uint32_t)result.sample_count;
				bmi260_update_max(&bmi260_max_invalid_run_batches,
						  cur_invalid_run_batches);
				bmi260_update_max(&bmi260_max_invalid_run_samples,
						  cur_invalid_run_samples);
			}
			if (ret == -EAGAIN && result.sample_count != 0U) {
				atomic_inc(&bmi260_eagain_batches);
				atomic_add(&bmi260_eagain_samples,
					   (atomic_val_t)result.sample_count);
				if (!batch_ts_valid) {
					atomic_inc(&bmi260_eagain_inv_batches);
					atomic_add(&bmi260_eagain_inv_samples,
						   (atomic_val_t)result.sample_count);
				}
			}

			/* Synchronize session boundaries right around batch_cb() so ses matches .bin. */
			const atomic_val_t stop_seq_now = atomic_get(&bmi260_session_stop_seq);
			if (stop_seq_now != seen_stop_seq) {
				seen_stop_seq = stop_seq_now;
				if (ses.active) {
					bmi260_ses_close_run(&ses);
					bmi260_ses_log(&ses, true);
					ses.active = false;
				}
			}
			const atomic_val_t start_seq_now = atomic_get(&bmi260_session_start_seq);
			if (start_seq_now != seen_start_seq) {
				seen_start_seq = start_seq_now;
				bmi260_ses_reset(&ses, (uint16_t)atomic_get(&bmi260_pending_session_id));
				drain_interval_ses = 0U;
				ses.prev_drain_ms = drain_start_ms;
			}
			if (ses.active) {
				const uint32_t batch_i2c_max = MAX(status_i2c_us, result.max_i2c_us);
				ses.max_i2c_us = MAX(ses.max_i2c_us, batch_i2c_max);
				ses.max_irq_us = MAX(ses.max_irq_us, irq_latency_us);
				ses.max_fill_bytes = MAX(ses.max_fill_bytes, result.max_fill_bytes);
				ses.max_drain_ms = MAX(ses.max_drain_ms, drain_interval_ses);
				ses.overflow_count += result.skip_frame_count;
				ses.frame_errors += result.invalid_frames + (ses_batch_frame_err ? 1U : 0U);
				if (ses_batch_i2c_err) {
					ses.i2c_errors++;
				}
				if (result.sensor_time_valid &&
				    (st_event == BMI260_ST_EVENT_DISCONTINUITY ||
				     st_event == BMI260_ST_EVENT_SENSOR_RESET)) {
					ses.ts_disc++;
				}
				ses.inter_incomp += result.inter_chunk_incomplete;
				ses.inter_no_st += result.inter_chunk_no_st;
				if (result.chunk_count != 0U) {
					if (result.final_chunk_incomplete) {
						ses.final_incomp++;
					}
					if (!result.final_chunk_had_st) {
						ses.final_no_st++;
					}
				}
				if (result.sample_count != 0U) {
					const uint32_t sc_u = (uint32_t)result.sample_count;
					ses.samples += sc_u;
					ses.max_batch_samples = MAX(ses.max_batch_samples, sc_u);
					if (batch_ts_valid) {
						ses.valid_batches++;
						ses.valid_samples += sc_u;
						bmi260_ses_close_run(&ses);
					} else {
						ses.inv_batches++;
						ses.inv_samples += sc_u;
						ses.fail_batches[ts_fail_cause]++;
						ses.fail_samples[ts_fail_cause] += sc_u;
						ses.cur_run_b++;
						ses.cur_run_s += sc_u;
					}
					if (ret == -EAGAIN) {
						ses.eagain_batches++;
						ses.eagain_samples += sc_u;
						if (!batch_ts_valid) {
							ses.eagain_inv_batches++;
							ses.eagain_inv_samples += sc_u;
						}
					}
				}
			}
			atomic_set(&bmi260_fifo_sample_period_us,
				   (atomic_val_t)sync_snap.mcu_sample_dt_us);
			if (result.sensor_time_valid) {
				if (st_event == BMI260_ST_EVENT_ROLLOVER) {
					LOG_INF("BMI260_SENSOR_TIME rollover #%u raw=0x%06x ext=%llu drift_ppm=%d",
						sync_snap.rollover_count, result.sensor_time,
						(unsigned long long)sync_snap.anchor_sensor_time,
						sync_snap.drift_ppm);
				} else if (st_event == BMI260_ST_EVENT_SENSOR_RESET) {
					LOG_WRN("BMI260_SENSOR_TIME reset #%u raw=0x%06x epoch=%u",
						sync_snap.reset_count, result.sensor_time,
						sync_snap.sync_epoch);
				} else if (st_event == BMI260_ST_EVENT_DISCONTINUITY) {
					LOG_WRN("BMI260_SENSOR_TIME discontinuity #%u raw=0x%06x",
						sync_snap.discontinuity_count, result.sensor_time);
				}
			}
			atomic_add(&bmi260_fifo_samples_total,
				   (atomic_val_t)result.sample_count);
			bmi260_cache_latest_fifo_sample(&result);
			atomic_add(&bmi260_fifo_skip_frames,
				   (atomic_val_t)result.skip_frame_count);
			atomic_add(&bmi260_fifo_skipped_samples,
				   (atomic_val_t)result.skipped_frames);
			/* Skip Frame reports dropped sensor frames; FIFO_FULL only reports a threshold. */
			if (result.skip_frame_count != 0U) {
				atomic_add(&bmi260_fifo_overflow_count,
					   (atomic_val_t)result.skip_frame_count);
			}
			bmi260_fifo_batch_cb_t batch_cb;
			{
				k_spinlock_key_t cb_key = k_spin_lock(&bmi260_batch_cb_lock);
				batch_cb = bmi260_fifo_batch_cb;
				k_spin_unlock(&bmi260_batch_cb_lock, cb_key);
			}
			if ((batch_cb != NULL) &&
			    ((result.sample_count > 0U) || (result.skip_frame_count != 0U))) {
				batch_cb(bmi260_fifo_samples, result.sample_count,
					 result.skip_frame_count != 0U);
			}
			if (result.sensor_time_valid) {
				atomic_set(&bmi260_fifo_last_sensor_time,
					   (atomic_val_t)result.sensor_time);
			}
			if (ret == -EAGAIN) {
				/* Recheck FIFO_LENGTH/status even if INT1 stayed active without a new edge. */
				k_sem_give(&bmi260_fifo_sem);
				k_msleep(1);
			}
		}

		const int64_t now_ms = k_uptime_get();
		if ((now_ms - stats_log_ms) >= BMI260_FIFO_STATS_PERIOD_MS) {
			const uint32_t sample_total =
				(uint32_t)atomic_get(&bmi260_fifo_samples_total);
			const uint32_t measured_odr = (uint32_t)(
				(uint64_t)(sample_total - stats_last_sample_count) * 1000U /
				(uint64_t)(now_ms - stats_log_ms));
			struct bmi260_time_sync_snapshot stats_snap;
			uint64_t st_ext_latest = 0ULL;
			k_spinlock_key_t stats_key = k_spin_lock(&bmi260_time_sync_lock);
			bmi260_time_sync_get_snapshot(&bmi260_time_sync_state, &stats_snap);
			st_ext_latest = bmi260_time_sync_state.st_tracker.extended_ticks;
			k_spin_unlock(&bmi260_time_sync_lock, stats_key);
			LOG_INF("BMI260_FIFO_STATS uptime_s=%u elapsed_s=%u odr_cfg=%u odr_meas=%u samples=%u frame_err=%d overflow=%d full=%d wtm=%d i2c_err=%d skip_frames=%d skipped=%d drain_budget=%d capacity_err=%d int1=%d max_fill=%d max_drain_ms=%d max_i2c_us=%d max_irq_us=%d sensor_time=0x%06x ts_valid=%d ts_invalid=%d sample_dt_us=%d t0_ms=%d st_ext=%llu st_wrap=%u st_rst=%u ts_disc=%u drift_ppm=%d st_dt_us=%u sync_epoch=%u",
				k_uptime_get_32() / 1000U,
				(uint32_t)((now_ms - stats_start_ms) / 1000),
				CONFIG_WATCH_CLOCK_BMI260_ODR_HZ,
				measured_odr,
				sample_total,
				(int)atomic_get(&bmi260_fifo_frame_errors),
				(int)atomic_get(&bmi260_fifo_overflow_count),
				(int)atomic_get(&bmi260_fifo_full_events),
				(int)atomic_get(&bmi260_fifo_watermark_events),
				(int)atomic_get(&bmi260_fifo_i2c_errors),
				(int)atomic_get(&bmi260_fifo_skip_frames),
				(int)atomic_get(&bmi260_fifo_skipped_samples),
				(int)atomic_get(&bmi260_fifo_drain_errors),
				(int)atomic_get(&bmi260_fifo_capacity_errors),
				(int)atomic_get(&bmi260_int1_events),
				(int)atomic_get(&bmi260_fifo_max_fill_bytes),
				(int)atomic_get(&bmi260_fifo_max_drain_interval_ms),
				(int)atomic_get(&bmi260_fifo_max_i2c_read_us),
				(int)atomic_get(&bmi260_fifo_max_irq_latency_us),
				(uint32_t)atomic_get(&bmi260_fifo_last_sensor_time),
				(int)atomic_get(&bmi260_fifo_timestamped_samples),
				(int)atomic_get(&bmi260_fifo_untimestamped_samples),
				(int)atomic_get(&bmi260_fifo_sample_period_us),
				(int)atomic_get(&bmi260_fifo_latest_t0_ms),
				(unsigned long long)st_ext_latest,
				stats_snap.rollover_count,
				stats_snap.reset_count,
				stats_snap.discontinuity_count,
				stats_snap.drift_ppm,
				stats_snap.st_sample_dt_us,
				stats_snap.sync_epoch);
			{
				struct oled_display_diag oled_diag;
				oled_display_get_diag(&oled_diag);
				const uint32_t ts_inv_tot =
					(uint32_t)atomic_get(&bmi260_fifo_untimestamped_samples);
				const uint32_t no_st_s =
					(uint32_t)atomic_get(&bmi260_ts_fail_no_st_samples);
				const uint32_t incomp_s =
					(uint32_t)atomic_get(&bmi260_ts_fail_incomp_samples);
				const uint32_t disc_f_s =
					(uint32_t)atomic_get(&bmi260_ts_fail_disc_frame_samples);
				const uint32_t disc_m_s =
					(uint32_t)atomic_get(&bmi260_ts_fail_disc_mcu_samples);
				const uint32_t other_s =
					(uint32_t)atomic_get(&bmi260_ts_fail_other_samples);
				const uint32_t cause_sum =
					no_st_s + incomp_s + disc_f_s + disc_m_s + other_s;
				LOG_DBG("BMI260_TS_DIAG valid_b=%u inv_b=%u no_st=%u/%u incomp=%u/%u disc_f=%u/%u disc_m=%u/%u other=%u/%u sum_ok=%u eagain=%u/%u eagain_inv=%u/%u mid_incomp=%u mid_no_st=%u end_incomp=%u end_no_st=%u max_b_s=%u runs=%u max_run=%u/%u oled=%c rec=%u oled_max_us=%u oled_pg_max=%u oled_skip=%u",
					(uint32_t)atomic_get(&bmi260_ts_valid_batches),
					(uint32_t)atomic_get(&bmi260_ts_invalid_batches),
					(uint32_t)atomic_get(&bmi260_ts_fail_no_st_batches),
					no_st_s,
					(uint32_t)atomic_get(&bmi260_ts_fail_incomp_batches),
					incomp_s,
					(uint32_t)atomic_get(&bmi260_ts_fail_disc_frame_batches),
					disc_f_s,
					(uint32_t)atomic_get(&bmi260_ts_fail_disc_mcu_batches),
					disc_m_s,
					(uint32_t)atomic_get(&bmi260_ts_fail_other_batches),
					other_s,
					(cause_sum == ts_inv_tot) ? 1U : 0U,
					(uint32_t)atomic_get(&bmi260_eagain_batches),
					(uint32_t)atomic_get(&bmi260_eagain_samples),
					(uint32_t)atomic_get(&bmi260_eagain_inv_batches),
					(uint32_t)atomic_get(&bmi260_eagain_inv_samples),
					(uint32_t)atomic_get(&bmi260_inter_chunk_incomplete),
					(uint32_t)atomic_get(&bmi260_inter_chunk_no_st),
					(uint32_t)atomic_get(&bmi260_final_chunk_incomplete),
					(uint32_t)atomic_get(&bmi260_final_chunk_no_st),
					(uint32_t)atomic_get(&bmi260_max_batch_samples),
					(uint32_t)atomic_get(&bmi260_invalid_run_count),
					(uint32_t)atomic_get(&bmi260_max_invalid_run_batches),
					(uint32_t)atomic_get(&bmi260_max_invalid_run_samples),
					oled_display_get_rec_mode_char(),
					watch_clock_ble_is_recording() ? 1U : 0U,
					oled_diag.max_flush_us,
					oled_diag.dirty_pages_max,
					oled_diag.paused_skips);
			}
			if (ses.active) {
				bmi260_ses_log(&ses, false);
			}
			stats_last_sample_count = sample_total;
			stats_log_ms = now_ms;
		}
	}
}

static int bmi260_write_register(uint8_t reg, uint8_t value)
{
	return i2c_reg_write_byte(bmi260_i2c, BMI260_I2C_ADDRESS, reg, value);
}

static int bmi260_read_register(uint8_t reg, uint8_t *value)
{
	return i2c_reg_read_byte(bmi260_i2c, BMI260_I2C_ADDRESS, reg, value);
}

static int bmi260_check_chip_id(void)
{
	uint8_t chip_id = 0U;
	int ret = bmi260_read_register(BMI260_REG_CHIP_ID, &chip_id);
	if (ret != 0) {
		LOG_ERR("I2C error reading BMI260 chip ID register: %d", ret);
		return ret;
	}
	if (chip_id != BMI260_CHIP_ID) {
		LOG_ERR("BMI260 chip ID mismatch: got 0x%02x, expected 0x%02x",
			chip_id, BMI260_CHIP_ID);
		return -ENODEV;
	}
	LOG_INF("BMI260 chip ID verified: 0x%02x", chip_id);
	return 0;
}

static int bmi260_upload_configuration(void)
{
	int ret = bmi260_write_register(BMI260_REG_PWR_CONF, 0x00U);
	if (ret != 0) {
		LOG_ERR("BMI260 error disabling advanced power save: %d", ret);
		return ret;
	}
	k_busy_wait(BMI260_REGISTER_ACCESS_DELAY_US);

	ret = bmi260_write_register(BMI260_REG_INIT_CTRL, BMI260_INIT_PREPARE);
	if (ret != 0) {
		LOG_ERR("BMI260 error preparing configuration load: %d", ret);
		return ret;
	}

	for (size_t offset = 0U; offset < sizeof(bmi260_init_data);) {
		const size_t remaining = sizeof(bmi260_init_data) - offset;
		const size_t chunk_size = MIN(remaining, BMI260_INIT_DATA_CHUNK_SIZE);
		const uint16_t word_address = (uint16_t)(offset / 2U);
		uint8_t addr_buf[3] = {
			BMI260_REG_INIT_ADDR_0,
			(uint8_t)(word_address & 0x0FU),
			(uint8_t)(word_address >> 4U),
		};
		uint8_t tx_buf[1U + BMI260_INIT_DATA_CHUNK_SIZE];

		ret = i2c_write(bmi260_i2c, addr_buf, sizeof(addr_buf), BMI260_I2C_ADDRESS);
		if (ret == 0) {
			k_busy_wait(BMI260_REGISTER_ACCESS_DELAY_US);
			tx_buf[0] = BMI260_REG_INIT_DATA;
			memcpy(&tx_buf[1], &bmi260_init_data[offset], chunk_size);
			ret = i2c_write(bmi260_i2c, tx_buf, 1U + chunk_size, BMI260_I2C_ADDRESS);
		}
		if (ret != 0) {
			LOG_ERR("BMI260 configuration upload failed at byte %u: %d",
				(uint32_t)offset, ret);
			return ret;
		}
		k_busy_wait(BMI260_REGISTER_ACCESS_DELAY_US);
		offset += chunk_size;
	}

	k_busy_wait(BMI260_REGISTER_ACCESS_DELAY_US);
	ret = bmi260_write_register(BMI260_REG_INIT_CTRL, BMI260_INIT_COMPLETE);
	if (ret != 0) {
		LOG_ERR("BMI260 error completing configuration load: %d", ret);
		return ret;
	}

	for (uint32_t elapsed_ms = 0U; elapsed_ms < BMI260_INIT_TIMEOUT_MS;
	     elapsed_ms += BMI260_INIT_POLL_INTERVAL_MS) {
		uint8_t init_status = 0U;
		ret = bmi260_read_register(BMI260_REG_INTERNAL_STATUS, &init_status);
		if (ret != 0) {
			LOG_ERR("BMI260 I2C error reading initialization status: %d", ret);
			return ret;
		}
		if ((init_status & BMI260_INIT_STATUS_MASK) == BMI260_INIT_STATUS_READY) {
			uint8_t internal_error = 0U;
			ret = bmi260_read_register(BMI260_REG_INTERNAL_ERROR, &internal_error);
			if (ret != 0) {
				LOG_ERR("BMI260 I2C error reading internal error flags: %d", ret);
				return ret;
			}
			if ((internal_error & BMI260_INTERNAL_ERROR_MASK) != 0U) {
				LOG_ERR("BMI260 initialization reports internal error 0x%02x",
					internal_error);
				return -EIO;
			}
			LOG_INF("BMI260 configuration initialized (%u bytes, raw_err_reg=0x%02x)",
				(uint32_t)sizeof(bmi260_init_data), internal_error);
			return 0;
		}
		k_msleep(BMI260_INIT_POLL_INTERVAL_MS);
	}

	LOG_ERR("BMI260 configuration timed out; INTERNAL_STATUS.message did not become 1");
	return -ETIMEDOUT;
}

static int bmi260_configure_measurement(void)
{
	struct {
		uint8_t reg;
		uint8_t value;
		const char *description;
	} const settings[] = {
		{BMI260_REG_ACC_CONF, BMI260_ACCEL_CONFIG, "accelerometer ODR/filter"},
		{BMI260_REG_ACC_RANGE, BMI260_ACCEL_RANGE_VAL, "accelerometer range"},
		{BMI260_REG_GYR_CONF, BMI260_GYRO_CONFIG, "gyroscope ODR/filter"},
		{BMI260_REG_GYR_RANGE, BMI260_GYRO_RANGE_VAL, "gyroscope range"},
		{BMI260_REG_FIFO_DOWNS,
		 BMI260_FIFO_DOWNS_FILTERED_NO_DOWNSAMPLING,
		 "FIFO filtered data/no downsampling"},
		{BMI260_REG_PWR_CTRL, BMI260_POWER_ENABLE_ACC_GYR_TEMP, "power control"},
		{BMI260_REG_INT1_IO_CTRL, BMI260_INT1_PUSH_PULL_ACTIVE_HIGH, "INT1 electrical mode"},
		{BMI260_REG_INT_LATCH, 0x00U, "INT1 pulse mode"},
		{BMI260_REG_PWR_CONF, BMI260_POWER_CONF_APS_DISABLED,
		 "power-save configuration"},
	};

	for (size_t i = 0U; i < ARRAY_SIZE(settings); i++) {
		int ret = bmi260_write_register(settings[i].reg, settings[i].value);
		if (ret != 0) {
			LOG_ERR("BMI260 failed %s (register 0x%02x): %d",
				settings[i].description, settings[i].reg, ret);
			return ret;
		}
	}

	uint8_t acc_conf = 0U;
	uint8_t gyr_conf = 0U;
	uint8_t acc_range = 0U;
	uint8_t gyr_range = 0U;
	int ret = bmi260_read_register(BMI260_REG_ACC_CONF, &acc_conf);
	if (ret == 0) {
		ret = bmi260_read_register(BMI260_REG_GYR_CONF, &gyr_conf);
	}
	if (ret == 0) {
		ret = bmi260_read_register(BMI260_REG_ACC_RANGE, &acc_range);
	}
	if (ret == 0) {
		ret = bmi260_read_register(BMI260_REG_GYR_RANGE, &gyr_range);
	}
	if (ret != 0) {
		LOG_ERR("BMI260 config readback failed: %d", ret);
		return ret;
	}
	if ((acc_conf & BMI260_ODR_MASK) != BMI260_CONFIGURED_ODR ||
	    (gyr_conf & BMI260_ODR_MASK) != BMI260_CONFIGURED_ODR) {
		LOG_ERR("BMI260 ODR readback mismatch: ACC=0x%02x GYR=0x%02x",
			acc_conf, gyr_conf);
		return -EIO;
	}
	if ((acc_range & BMI260_ACCEL_RANGE_MASK) != BMI260_ACCEL_RANGE_VAL ||
	    (gyr_range & BMI260_GYRO_RANGE_MASK) != BMI260_GYRO_RANGE_VAL) {
		LOG_ERR("BMI260 range readback mismatch: ACC_RANGE=0x%02x GYR_RANGE=0x%02x",
			acc_range, gyr_range);
		return -EIO;
	}
	LOG_INF("BMI260 ODR readback PASS: ACC=0x%02x GYR=0x%02x (%u Hz)",
		acc_conf, gyr_conf, CONFIG_WATCH_CLOCK_BMI260_ODR_HZ);
	LOG_INF("BMI260 range readback PASS: ACC_RANGE=0x%02x (+/-%ug, %u LSB/g) GYR_RANGE=0x%02x (+/-%u dps)",
		acc_range, CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G,
		BMI260_ACCEL_SENS_LSB_PER_G, gyr_range,
		CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS);

	k_msleep(BMI260_SENSOR_STARTUP_DELAY_MS);
	LOG_INF("BMI260 accel/gyro enabled: both %d Hz; accel +/-%d g; gyro +/-%d dps",
		CONFIG_WATCH_CLOCK_BMI260_ODR_HZ,
		CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G,
		CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS);
	return 0;
}

static int bmi260_configure_fifo(void)
{
	int ret = k_sem_take(&bmi260_fifo_consumer_ready_sem, K_SECONDS(1));
	if (ret != 0) {
		LOG_ERR("BMI260 FIFO consumer thread did not become ready");
		return ret;
	}
	ret = bmi260_write_register(BMI260_REG_FIFO_CONFIG_0,
				    BMI260_REG_FIFO_CONFIG_0_VALUE);
	if (ret == 0) {
		ret = bmi260_write_register(BMI260_REG_FIFO_CONFIG_1,
					    BMI260_FIFO_HEADER_MODE);
	}
	uint8_t watermark[3] = {
		BMI260_REG_FIFO_WTM_0,
		(uint8_t)(BMI260_FIFO_WATERMARK_BYTES & 0xFFU),
		(uint8_t)(BMI260_FIFO_WATERMARK_BYTES >> 8U),
	};
	if (ret == 0) {
		ret = i2c_write(bmi260_i2c, watermark, sizeof(watermark),
				BMI260_I2C_ADDRESS);
	}
	if (ret == 0) {
		ret = bmi260_write_register(BMI260_REG_INT_MAP_DATA,
					    BMI260_INT1_FIFO_FULL_WATERMARK_MAP);
	}
	if (ret == 0) {
		ret = bmi260_write_register(BMI260_REG_CMD, 0xB0U);
	}
	if (ret != 0) {
		LOG_ERR("BMI260 FIFO setup failed before producer enable: %d", ret);
		return ret;
	}

	ret = gpio_pin_interrupt_configure_dt(&bmi260_int1, GPIO_INT_EDGE_TO_ACTIVE);
	if (ret != 0) {
		LOG_ERR("BMI260 INT1 interrupt configuration failed: %d", ret);
		return ret;
	}
	/* Start ACC/GYR production only after the consumer and INT1 path are ready. */
	ret = bmi260_write_register(BMI260_REG_FIFO_CONFIG_1,
				    BMI260_FIFO_ACC_GYR_HEADER_MODE);
	if (ret != 0) {
		(void)gpio_pin_interrupt_configure_dt(&bmi260_int1, GPIO_INT_DISABLE);
		LOG_ERR("BMI260 FIFO producer enable failed: %d", ret);
		return ret;
	}

	uint8_t fifo_config = 0U;
	uint8_t fifo_downs = 0U;
	uint8_t int_map = 0U;
	uint8_t watermark_readback[2] = {0U, 0U};
	ret = bmi260_read_register(BMI260_REG_FIFO_CONFIG_1, &fifo_config);
	if (ret == 0) {
		ret = bmi260_read_register(BMI260_REG_FIFO_DOWNS, &fifo_downs);
	}
	if (ret == 0) {
		ret = bmi260_read_register(BMI260_REG_INT_MAP_DATA, &int_map);
	}
	if (ret == 0) {
		ret = i2c_burst_read(bmi260_i2c, BMI260_I2C_ADDRESS,
				     BMI260_REG_FIFO_WTM_0, watermark_readback,
				     sizeof(watermark_readback));
	}
	if (ret != 0) {
		LOG_ERR("BMI260 FIFO readback failed: %d", ret);
		(void)bmi260_write_register(BMI260_REG_FIFO_CONFIG_1,
					    BMI260_FIFO_HEADER_MODE);
		(void)gpio_pin_interrupt_configure_dt(&bmi260_int1, GPIO_INT_DISABLE);
		return ret;
	}
	const uint16_t watermark_value = (uint16_t)watermark_readback[0] |
		((uint16_t)(watermark_readback[1] & 0x07U) << 8U);
	if ((fifo_config & 0xD0U) != BMI260_FIFO_ACC_GYR_HEADER_MODE ||
	    fifo_downs != BMI260_FIFO_DOWNS_FILTERED_NO_DOWNSAMPLING ||
	    (int_map & BMI260_INT1_FIFO_FULL_WATERMARK_MAP) !=
		BMI260_INT1_FIFO_FULL_WATERMARK_MAP ||
	    watermark_value != BMI260_FIFO_WATERMARK_BYTES) {
		LOG_ERR("BMI260 FIFO readback mismatch: cfg=0x%02x downs=0x%02x map=0x%02x wtm=%u",
			fifo_config, fifo_downs, int_map, watermark_value);
		(void)bmi260_write_register(BMI260_REG_FIFO_CONFIG_1,
					    BMI260_FIFO_HEADER_MODE);
		(void)gpio_pin_interrupt_configure_dt(&bmi260_int1, GPIO_INT_DISABLE);
		return -EIO;
	}
	LOG_INF("BMI260 FIFO active: Header ACC+GYR, filtered/no-downsample=0x%02x, watermark=%u B, INT1 Full+Watermark",
		fifo_downs, watermark_value);
	atomic_set(&bmi260_fifo_runtime_active, 1);
	k_sem_give(&bmi260_fifo_start_sem);
	return 0;
}

int bmi260_init(void)
{
	int ret = bmi260_fifo_parser_selftest();
	if (ret != 0) {
		LOG_ERR("BMI260 FIFO parser self-test failed: %d", ret);
		return ret;
	}
	LOG_INF("BMI260 FIFO parser self-test passed (header, control, endian, partial, invalid)");

	if (!device_is_ready(bmi260_i2c)) {
		LOG_ERR("BMI260 I2C controller is not ready");
		return -ENODEV;
	}
	if (!gpio_is_ready_dt(&bmi260_int1)) {
		LOG_ERR("BMI260 INT1 GPIO controller is not ready");
		return -ENODEV;
	}
	ret = gpio_pin_configure_dt(&bmi260_int1, GPIO_INPUT);
	if (ret != 0) {
		LOG_ERR("BMI260 INT1 GPIO configuration failed: %d", ret);
		return ret;
	}
	gpio_init_callback(&bmi260_int1_callback, bmi260_int1_isr,
			   BIT(bmi260_int1.pin));
	ret = gpio_add_callback(bmi260_int1.port, &bmi260_int1_callback);
	if (ret != 0) {
		LOG_ERR("BMI260 INT1 callback registration failed: %d", ret);
		return ret;
	}
	ret = bmi260_check_chip_id();
	if (ret != 0) {
		return ret;
	}
	ret = bmi260_write_register(BMI260_REG_CMD, BMI260_SOFT_RESET_CMD);
	if (ret != 0) {
		LOG_ERR("BMI260 soft-reset command failed: %d", ret);
		return ret;
	}
	k_msleep(BMI260_RESET_ACCESS_DELAY_MS);
	k_busy_wait(BMI260_REGISTER_ACCESS_DELAY_US);
	ret = bmi260_check_chip_id();
	if (ret != 0) {
		LOG_ERR("BMI260 chip ID check after reset failed: %d", ret);
		return ret;
	}

	ret = bmi260_upload_configuration();
	if (ret != 0) {
		return ret;
	}
	ret = bmi260_configure_measurement();
	if (ret != 0) {
		return ret;
	}
	return bmi260_configure_fifo();
}

int bmi260_read_sample(struct bmi260_sample *sample)
{
	uint8_t status = 0U;
	int ret = bmi260_read_register(BMI260_REG_STATUS, &status);
	if (ret != 0) {
		LOG_ERR("BMI260 I2C error reading data-ready status: %d", ret);
		return ret;
	}
	if ((status & BMI260_STATUS_SIX_AXIS_READY) != BMI260_STATUS_SIX_AXIS_READY) {
		return -EAGAIN;
	}

	uint8_t data[BMI260_SAMPLE_BYTES];
	ret = i2c_burst_read(bmi260_i2c, BMI260_I2C_ADDRESS,
			     BMI260_REG_DATA_START, data, sizeof(data));
	if (ret != 0) {
		LOG_ERR("BMI260 I2C error reading six-axis data: %d", ret);
		return ret;
	}

	sample->accel_x = (int16_t)sys_get_le16(&data[0]);
	sample->accel_y = (int16_t)sys_get_le16(&data[2]);
	sample->accel_z = (int16_t)sys_get_le16(&data[4]);
	sample->gyro_x = (int16_t)sys_get_le16(&data[6]);
	sample->gyro_y = (int16_t)sys_get_le16(&data[8]);
	sample->gyro_z = (int16_t)sys_get_le16(&data[10]);
	sample->sample_index = 0ULL;
	sample->sensor_time_ext = 0ULL;
	sample->timestamp_us = 0U;
	sample->sample_period_us = 0U;
	sample->timestamp_valid = false;
	int int1_value = gpio_pin_get_dt(&bmi260_int1);
	if (int1_value < 0) {
		LOG_ERR("BMI260 INT1 GPIO read failed: %d", int1_value);
		return int1_value;
	}
	sample->int1_active = (int1_value != 0);
	sample->int1_event_count = (uint32_t)atomic_get(&bmi260_int1_events);
	return 0;
}

int bmi260_get_latest_sample(struct bmi260_sample *sample, uint32_t *sample_count)
{
	if ((sample == NULL) || (sample_count == NULL)) {
		return -EINVAL;
	}
	k_spinlock_key_t key = k_spin_lock(&bmi260_latest_sample_lock);
	if (!bmi260_latest_sample_valid) {
		k_spin_unlock(&bmi260_latest_sample_lock, key);
		return -EAGAIN;
	}
	*sample = bmi260_latest_sample;
	*sample_count = (uint32_t)atomic_get(&bmi260_fifo_samples_total);
	k_spin_unlock(&bmi260_latest_sample_lock, key);
	return 0;
}

int bmi260_register_fifo_batch_cb(bmi260_fifo_batch_cb_t cb)
{
	k_spinlock_key_t key = k_spin_lock(&bmi260_batch_cb_lock);
	bmi260_fifo_batch_cb = cb;
	k_spin_unlock(&bmi260_batch_cb_lock, key);
	return 0;
}

void bmi260_get_fifo_error_counts(uint32_t *fifo_overflow_out, uint32_t *i2c_errors_out)
{
	if (fifo_overflow_out != NULL) {
		*fifo_overflow_out = (uint32_t)atomic_get(&bmi260_fifo_overflow_count);
	}
	if (i2c_errors_out != NULL) {
		*i2c_errors_out = (uint32_t)atomic_get(&bmi260_fifo_i2c_errors);
	}
}

int bmi260_get_time_sync_snapshot(struct bmi260_time_sync_snapshot *snapshot)
{
	if (snapshot == NULL) {
		return -EINVAL;
	}
	k_spinlock_key_t key = k_spin_lock(&bmi260_time_sync_lock);
	bmi260_time_sync_get_snapshot(&bmi260_time_sync_state, snapshot);
	k_spin_unlock(&bmi260_time_sync_lock, key);
	return snapshot->valid ? 0 : -EAGAIN;
}

int bmi260_capture_sync_event(uint64_t *mcu_us_out,
			      uint64_t *est_sensor_time_ext_out,
			      struct bmi260_time_sync_snapshot *snapshot_out)
{
	const uint64_t mcu_us = k_cyc_to_us_floor64(k_cycle_get_64());
	struct bmi260_time_sync_snapshot snap;
	int ret = bmi260_get_time_sync_snapshot(&snap);
	if (mcu_us_out != NULL) {
		*mcu_us_out = mcu_us;
	}
	if (snapshot_out != NULL) {
		*snapshot_out = snap;
	}
	if (ret != 0) {
		return ret;
	}
	if (est_sensor_time_ext_out != NULL) {
		return bmi260_time_sync_map_mcu_to_st(&snap, mcu_us,
						      est_sensor_time_ext_out);
	}
	return 0;
}

int bmi260_fifo_read(struct bmi260_fifo_sample *samples, size_t sample_capacity,
		     struct bmi260_fifo_result *result)
{
	if (result == NULL || (samples == NULL && sample_capacity != 0U)) {
		return -EINVAL;
	}
	memset(result, 0, sizeof(*result));
	uint8_t fifo_data[BMI260_FIFO_READ_CHUNK_MAX];
	bool have_prev_chunk = false;
	bool prev_incomp = false;
	bool prev_no_st = false;
	int exit_ret = 0;

	for (size_t read_count = 0U; read_count < BMI260_FIFO_DRAIN_MAX_READS; ++read_count) {
		uint8_t length_registers[2] = {0U, 0U};
		const uint32_t length_read_start = k_cycle_get_32();
		int ret = i2c_burst_read(bmi260_i2c, BMI260_I2C_ADDRESS,
					 BMI260_REG_FIFO_LENGTH_0, length_registers,
					 sizeof(length_registers));
		const uint32_t len_us = bmi260_update_max_read_us(length_read_start);
		result->max_i2c_us = MAX(result->max_i2c_us, len_us);
		if (ret != 0) {
			exit_ret = ret;
			goto out_diag;
		}
		if ((length_registers[1] & 0xE0U) != 0U) {
			result->invalid_frames++;
			exit_ret = -EBADMSG;
			goto out_diag;
		}
		const size_t available = (size_t)length_registers[0] |
					 ((size_t)(length_registers[1] & 0x1FU) << 8);
		bmi260_update_max(&bmi260_fifo_max_fill_bytes, (uint32_t)available);
		result->max_fill_bytes = MAX(result->max_fill_bytes, (uint32_t)available);
		if (available == 0U) {
			exit_ret = 0;
			goto out_diag;
		}
		if (available > BMI260_FIFO_CAPACITY_BYTES) {
			result->invalid_frames++;
			exit_ret = -EBADMSG;
			goto out_diag;
		}
		if (result->sample_count >= sample_capacity) {
			exit_ret = -ENOSPC;
			goto out_diag;
		}

		/* The sensor-time control frame is returned only when the burst empties FIFO. */
		size_t read_length = MIN(available, BMI260_FIFO_READ_CHUNK_MAX);
		if (available <= (BMI260_FIFO_READ_CHUNK_MAX - BMI260_FIFO_SENSOR_TIME_BYTES)) {
			read_length = available + BMI260_FIFO_SENSOR_TIME_BYTES;
		}
		const uint32_t fifo_read_start = k_cycle_get_32();
		ret = i2c_burst_read(bmi260_i2c, BMI260_I2C_ADDRESS, BMI260_REG_FIFO_DATA,
				     fifo_data, (uint8_t)read_length);
		const uint64_t fifo_read_end_cycle = k_cycle_get_64();
		const uint32_t data_us = bmi260_update_max_read_us(fifo_read_start);
		result->max_i2c_us = MAX(result->max_i2c_us, data_us);
		if (ret != 0) {
			exit_ret = ret;
			goto out_diag;
		}

		struct bmi260_fifo_result chunk_result;
		const size_t remaining_capacity = sample_capacity - result->sample_count;
		struct bmi260_fifo_sample *chunk_samples = samples == NULL ? NULL :
			&samples[result->sample_count];
		ret = bmi260_fifo_parse(fifo_data, read_length, chunk_samples,
					remaining_capacity, &chunk_result);
		bool drain_done = false;
		int acc_ret = bmi260_fifo_accumulate_chunk(
			result, &chunk_result, ret, fifo_read_end_cycle,
			&have_prev_chunk, &prev_incomp, &prev_no_st,
			&drain_done, &exit_ret);
		if (acc_ret != 0) {
			exit_ret = acc_ret;
			goto out_diag;
		}
		if (drain_done) {
			goto out_diag;
		}
	}

	/* Confirm residual bytes; the final chunk may have emptied FIFO exactly at budget. */
	uint8_t length_registers[2] = {0U, 0U};
	const uint32_t length_read_start = k_cycle_get_32();
	int ret = i2c_burst_read(bmi260_i2c, BMI260_I2C_ADDRESS,
				 BMI260_REG_FIFO_LENGTH_0, length_registers,
				 sizeof(length_registers));
	const uint32_t rem_us = bmi260_update_max_read_us(length_read_start);
	result->max_i2c_us = MAX(result->max_i2c_us, rem_us);
	if (ret != 0) {
		exit_ret = ret;
		goto out_diag;
	}
	if ((length_registers[1] & 0xE0U) != 0U) {
		result->invalid_frames++;
		exit_ret = -EBADMSG;
		goto out_diag;
	}
	const size_t remaining = (size_t)length_registers[0] |
		((size_t)(length_registers[1] & 0x1FU) << 8);
	bmi260_update_max(&bmi260_fifo_max_fill_bytes, (uint32_t)remaining);
	result->max_fill_bytes = MAX(result->max_fill_bytes, (uint32_t)remaining);
	exit_ret = (remaining == 0U) ? 0 : -EAGAIN;

out_diag:
	if (have_prev_chunk) {
		result->final_chunk_incomplete = prev_incomp;
		result->final_chunk_had_st = !prev_no_st;
	}
	return exit_ret;
}
