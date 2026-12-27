#include <errno.h>
#include <stdbool.h>
#include <stdint.h>

#include <nrfx.h>
#include <zephyr/device.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/init.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/ring_buffer.h>
#include <zephyr/sys/util.h>

#include "diagnostics/ble_diag.h"
#include "diagnostics/gps_nmea.h"
#include "drivers/bmi260.h"
#include "drivers/buzzer_drv.h"
#include "drivers/oled_display.h"
#if IS_ENABLED(CONFIG_WATCH_CLOCK_MODE_INFERENCE)
#include "ml/tinyml_runner.h"
#endif

LOG_MODULE_REGISTER(watch_clock_bringup, LOG_LEVEL_INF);

#define GPS_UART_NODE DT_NODELABEL(uart30)
#define GPS_NF_NODE DT_NODELABEL(gps_nf)
#define GPS_LINE_CAPACITY 192U
#define GPS_RX_RING_SIZE 2048U
#define GPS_REPORT_INTERVAL_MS 1000U
#define IMU_REPORT_INTERVAL_MS 100U
#define OLED_REFRESH_INTERVAL_MS 250U
#define OLED_MINIMAL_REFRESH_INTERVAL_MS 1000U
#define OLED_RETRY_INTERVAL_MS 3000U
#define GPS_POLL_INTERVAL_MS 10U
#define GPS_STATE_STALE_MS 3000U
#define GPS_TIME_BACKWARD_TOLERANCE_SEC 2U
#if CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 2
#define BMI260_ACCEL_LSB_PER_G 16384
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 4
#define BMI260_ACCEL_LSB_PER_G 8192
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 8
#define BMI260_ACCEL_LSB_PER_G 4096
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 16
#define BMI260_ACCEL_LSB_PER_G 2048
#else
#error "Unsupported WATCH_CLOCK_BMI260_ACCEL_RANGE_G"
#endif

#if CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 500
#define BMI260_GYRO_LSB_PER_DPS_NUMERATOR 655
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 1000
#define BMI260_GYRO_LSB_PER_DPS_NUMERATOR 328
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 2000
#define BMI260_GYRO_LSB_PER_DPS_NUMERATOR 164
#else
#error "Unsupported WATCH_CLOCK_BMI260_GYRO_RANGE_DPS"
#endif
#define VIETNAM_TZ_OFFSET_SEC (7 * 3600)

/* Set by SWD host with a valid Unix timestamp and incremented sync sequence. */
volatile uint32_t g_host_unix_time_utc = 0U;
volatile uint32_t g_host_sync_seq = 0U;
/* Set by SWD host to override OLED mode during recording (0=A, 1=B, 2=C). */
#if IS_ENABLED(CONFIG_WATCH_CLOCK_MODE_COLLECT)
volatile uint8_t g_host_oled_rec_mode = (uint8_t)OLED_REC_MODE_PAUSED;
#else
volatile uint8_t g_host_oled_rec_mode = (uint8_t)OLED_REC_MODE_NORMAL;
#endif
volatile uint32_t g_host_oled_mode_seq = 0U;
static K_SEM_DEFINE(main_wake_sem, 0, 1);

static const struct device *const gps_uart = DEVICE_DT_GET(GPS_UART_NODE);
static const struct gpio_dt_spec gps_nf = GPIO_DT_SPEC_GET(GPS_NF_NODE, gpios);

RING_BUF_DECLARE(gps_rx_ring, GPS_RX_RING_SIZE);
static atomic_t gps_rx_total_bytes;
static atomic_t gps_rx_dropped_bytes;

static int stop_persistent_non_rc_lfclk(void)
{
	if ((NRF_CLOCK_S->LFCLK.STAT & CLOCK_LFCLK_STAT_STATE_Msk) != 0U &&
	    ((NRF_CLOCK_S->LFCLK.STAT & CLOCK_LFCLK_STAT_SRC_Msk) !=
	     (CLOCK_LFCLK_STAT_SRC_LFRC << CLOCK_LFCLK_STAT_SRC_Pos))) {
		NRF_CLOCK_S->TASKS_LFCLKSTOP = 1U;
	}
	return 0;
}

SYS_INIT(stop_persistent_non_rc_lfclk, PRE_KERNEL_1, 0);

/* Howard Hinnant's civil-from-days algorithm for exact Gregorian calendar conversion */
static void unix_to_local_datetime(uint32_t unix_utc, int32_t tz_offset_sec,
				   uint16_t *year, uint8_t *month, uint8_t *day,
				   uint8_t *hour, uint8_t *minute, uint8_t *second)
{
	int64_t local_sec = (int64_t)unix_utc + (int64_t)tz_offset_sec;
	if (local_sec < 0) {
		local_sec = 0;
	}
	int64_t days = local_sec / 86400;
	uint32_t rem = (uint32_t)(local_sec % 86400);

	*hour = (uint8_t)(rem / 3600U);
	rem %= 3600U;
	*minute = (uint8_t)(rem / 60U);
	*second = (uint8_t)(rem % 60U);

	int64_t z = days + 719468;
	int64_t era = (z >= 0 ? z : z - 146096) / 146097;
	uint32_t doe = (uint32_t)(z - era * 146097);
	uint32_t yoe = (doe - doe / 1460U + doe / 36524U - doe / 146096U) / 365U;
	int64_t y = (int64_t)yoe + era * 400;
	uint32_t doy = doe - (365U * yoe + yoe / 4U - yoe / 100U);
	uint32_t mp = (5U * doy + 2U) / 153U;
	uint32_t d = doy - (153U * mp + 2U) / 5U + 1U;
	uint32_t m = mp + (mp < 10U ? 3U : -9U);
	y += (m <= 2U) ? 1 : 0;

	*year = (uint16_t)y;
	*month = (uint8_t)m;
	*day = (uint8_t)d;
}

static void populate_oled_watch_view(struct oled_watch_view *view,
				     bool rtc_datetime_valid,
				     uint32_t rtc_base_unix_utc,
				     int64_t rtc_base_uptime_ms,
				     bool gps_time_synced,
				     int bmi_ret,
				     int16_t ax_cms2,
				     int16_t ay_cms2,
				     int16_t az_cms2,
				     uint32_t bmi_samples,
				     const struct gps_nmea_status *gps_status,
				     uint32_t now,
				     uint32_t last_gps_fix_uptime_ms,
				     uint32_t last_gps_position_uptime_ms)
{
	memset(view, 0, sizeof(*view));
	if (rtc_datetime_valid) {
		uint32_t now_unix_utc = rtc_base_unix_utc +
			(uint32_t)((k_uptime_get() - rtc_base_uptime_ms) / 1000);
		unix_to_local_datetime(now_unix_utc, VIETNAM_TZ_OFFSET_SEC,
				       &view->year, &view->month, &view->day,
				       &view->hour, &view->minute, &view->second);
	}
	view->clock_time_valid = rtc_datetime_valid;
	view->gps_time_synced = gps_time_synced;
	view->ble_connected = watch_clock_ble_is_connected();
	view->bmi_ready = (bmi_ret == 0);
	view->bmi_err = bmi_ret;
	view->ax_cms2 = ax_cms2;
	view->ay_cms2 = ay_cms2;
	view->az_cms2 = az_cms2;
	view->bmi_samples = bmi_samples;
	view->gps_rx_bytes = (uint32_t)atomic_get(&gps_rx_total_bytes);
	view->gps_valid_nmea = gps_status->valid_sentences;
	view->gps_fix_fresh = gps_status->have_fix_state &&
		((uint32_t)(now - last_gps_fix_uptime_ms) <= GPS_STATE_STALE_MS);
	view->gps_has_fix = gps_status->has_fix && view->gps_fix_fresh;
	view->gps_fix_quality = gps_status->fix_quality;
	view->gps_satellites_used = gps_status->satellites_used;
	view->gps_satellites_visible = gps_status->satellites_visible;
	view->gps_satellites_visible_valid = gps_status->has_satellites_visible;
	view->gps_position_stale = !view->gps_has_fix || !gps_status->has_position ||
		((uint32_t)(now - last_gps_position_uptime_ms) > GPS_STATE_STALE_MS);
	view->gps_speed_valid = gps_status->has_speed && view->gps_has_fix &&
		!view->gps_position_stale;
	view->gps_speed_cms = gps_status->speed_cms;
	view->gps_antenna_open = gps_status->antenna_open;
}

static uint32_t civil_to_unix_utc(uint16_t y_in, uint8_t m_in, uint8_t d_in,
				  uint8_t hh, uint8_t mm, uint8_t ss, int32_t tz_offset_sec)
{
	int32_t y = (int32_t)y_in - ((m_in <= 2U) ? 1 : 0);
	int32_t era = (y >= 0 ? y : y - 399) / 400;
	uint32_t yoe = (uint32_t)(y - era * 400);
	uint32_t mp = (uint32_t)((m_in > 2U) ? (m_in - 3U) : (m_in + 9U));
	uint32_t doy = (153U * mp + 2U) / 5U + (uint32_t)d_in - 1U;
	uint32_t doe = yoe * 365U + yoe / 4U - yoe / 100U + doy;
	int64_t days = (int64_t)era * 146097 + (int64_t)doe - 719468;
	int64_t local_sec = days * 86400 + (int64_t)hh * 3600 + (int64_t)mm * 60 + (int64_t)ss;
	int64_t utc_sec = local_sec - (int64_t)tz_offset_sec;
	return (utc_sec > 0) ? (uint32_t)utc_sec : 0U;
}

static void format_coordinate_e7(char *output, size_t output_size, int32_t value_e7)
{
	const bool negative = value_e7 < 0;
	const uint32_t magnitude = negative ? (uint32_t)(-(int64_t)value_e7) :
		(uint32_t)value_e7;
	snprintk(output, output_size, "%s%u.%07u", negative ? "-" : "",
		(unsigned int)(magnitude / 10000000U),
		(unsigned int)(magnitude % 10000000U));
}

static void gps_uart_isr(const struct device *dev, void *user_data)
{
	uint8_t buf[32];

	ARG_UNUSED(user_data);

	while (uart_irq_update(dev) && uart_irq_is_pending(dev)) {
		if (!uart_irq_rx_ready(dev)) {
			break;
		}
		int rx_len = uart_fifo_read(dev, buf, sizeof(buf));
		if (rx_len > 0) {
			atomic_add(&gps_rx_total_bytes, rx_len);
			uint32_t queued = ring_buf_put(&gps_rx_ring, buf, (uint32_t)rx_len);
			if (queued < (uint32_t)rx_len) {
				atomic_add(&gps_rx_dropped_bytes,
					   (int32_t)((uint32_t)rx_len - queued));
			}
		}
	}
}

static bool consume_fifo_latest_sample(uint32_t *imu_log_divider,
				      int16_t *ax_cms2, int16_t *ay_cms2,
				      int16_t *az_cms2, uint32_t *sample_counter)
{
	struct bmi260_sample sample;
	uint32_t fifo_sample_count = 0U;
	int ret = bmi260_get_latest_sample(&sample, &fifo_sample_count);
	if (ret == -EAGAIN) {
		return false;
	}
	if (ret != 0) {
		LOG_ERR("BMI260 sample read failed: %d", ret);
		return false;
	}
	if (fifo_sample_count == *sample_counter) {
		return false;
	}
	const uint32_t new_samples = fifo_sample_count - *sample_counter;
	*sample_counter = fifo_sample_count;

	*ax_cms2 = (int16_t)(((int32_t)sample.accel_x * 981) / BMI260_ACCEL_LSB_PER_G);
	*ay_cms2 = (int16_t)(((int32_t)sample.accel_y * 981) / BMI260_ACCEL_LSB_PER_G);
	*az_cms2 = (int16_t)(((int32_t)sample.accel_z * 981) / BMI260_ACCEL_LSB_PER_G);
	watch_clock_ble_set_bmi_sample(&sample);

	*imu_log_divider += new_samples;
	if (*imu_log_divider >= CONFIG_WATCH_CLOCK_BMI260_ODR_HZ) {
		*imu_log_divider %= CONFIG_WATCH_CLOCK_BMI260_ODR_HZ;
		const int32_t ax_mg = ((int32_t)sample.accel_x * 1000) / BMI260_ACCEL_LSB_PER_G;
		const int32_t ay_mg = ((int32_t)sample.accel_y * 1000) / BMI260_ACCEL_LSB_PER_G;
		const int32_t az_mg = ((int32_t)sample.accel_z * 1000) / BMI260_ACCEL_LSB_PER_G;
		const int32_t gx_mdps = ((int32_t)sample.gyro_x * 10000) /
			BMI260_GYRO_LSB_PER_DPS_NUMERATOR;
		const int32_t gy_mdps = ((int32_t)sample.gyro_y * 10000) /
			BMI260_GYRO_LSB_PER_DPS_NUMERATOR;
		const int32_t gz_mdps = ((int32_t)sample.gyro_z * 10000) /
			BMI260_GYRO_LSB_PER_DPS_NUMERATOR;

		LOG_DBG("BMI260_SAMPLE t=%u ms dt=%u us valid=%u accel=%d,%d,%d mg gyro=%d,%d,%d mdps INT1=%d edges=%u",
			(uint32_t)(sample.timestamp_us / 1000U), sample.sample_period_us,
			sample.timestamp_valid, ax_mg, ay_mg, az_mg, gx_mdps, gy_mdps, gz_mdps,
			sample.int1_active, sample.int1_event_count);
	}
	return true;
}

static void drain_gps_ring(struct gps_nmea_status *status, char *line, size_t *line_length)
{
	uint8_t byte = 0U;
	while (ring_buf_get(&gps_rx_ring, &byte, 1U) == 1U) {
		if ((byte == '\n') || (byte == '\r')) {
			if (*line_length > 0U) {
				if (IS_ENABLED(CONFIG_WATCH_CLOCK_GPS_NMEA_RAW) &&
				    (*line_length >= 6U) && (line[0] == '$') &&
				    ((memcmp(line + 3U, "RMC", 3U) == 0) ||
				     (memcmp(line + 3U, "GGA", 3U) == 0) ||
				     (memcmp(line + 3U, "GSV", 3U) == 0) ||
				     (memcmp(line + 3U, "GSA", 3U) == 0))) {
					LOG_INF("GPS_NMEA_RAW %.*s", (int)*line_length, line);
				}
				const uint32_t previous_valid = status->valid_sentences;
				gps_nmea_consume_line(status, line, *line_length);
				if (status->valid_sentences != previous_valid) {
					watch_clock_ble_set_nmea(line, *line_length);
					watch_clock_ble_set_gps_status(
						(uint32_t)atomic_get(&gps_rx_total_bytes), status);
				}
				*line_length = 0U;
			}
			continue;
		}
		if (byte == '$') {
			*line_length = 0U;
			line[(*line_length)++] = (char)byte;
			continue;
		}
		if (*line_length == 0U) {
			continue;
		}
		if (*line_length < GPS_LINE_CAPACITY) {
			line[(*line_length)++] = (char)byte;
		} else {
			LOG_WRN("GPS NMEA line exceeded %u bytes; dropping line", GPS_LINE_CAPACITY);
			*line_length = 0U;
		}
	}
}

int main(void)
{
	LOG_INF("SYSTEM_BOOT uptime_ms=%u", k_uptime_get_32());
	LOG_INF("watch_clock started: MCU=nRF54L15, IMU=BMI260, GPS=GP-02(UART30), OLED=I2C21(J3)");
	int buzzer_ret = buzzer_drv_init();
	if (buzzer_ret == 0) {
		LOG_INF("BUZZER initialized inactive; no startup tone");
	} else {
		LOG_ERR("BUZZER init failed: %d", buzzer_ret);
	}

	const int ble_ret = watch_clock_ble_init();
	if (ble_ret != 0) {
		LOG_ERR("BLE diagnostics unavailable: %d", ble_ret);
	} else {
		watch_clock_ble_set_wake_sem(&main_wake_sem);
	}

	if (!gpio_is_ready_dt(&gps_nf)) {
		LOG_ERR("GP-02 N/F control GPIO controller is not ready");
	} else {
		int ret = gpio_pin_configure_dt(&gps_nf, GPIO_OUTPUT_HIGH);
		if (ret != 0) {
			LOG_ERR("GP-02 N/F normal-operation GPIO setup failed: %d", ret);
		} else {
			LOG_INF("GP-02 N/F (P0.02) held high for normal operation");
		}
	}

	if (!device_is_ready(gps_uart)) {
		LOG_ERR("GPS UART30 controller is not ready");
	} else {
		uart_irq_callback_user_data_set(gps_uart, gps_uart_isr, NULL);
		uart_irq_rx_enable(gps_uart);
		LOG_INF("GPS UART30 interrupt RX enabled at 9600 baud (TX=P0.00->RXD1, RX=P0.01<-TXD1)");
	}

	/* Lower UI/GPS/init thread below BMI260 FIFO consumer (priority 2) before starting FIFO. */
	k_thread_priority_set(k_current_get(), K_PRIO_PREEMPT(6));
	LOG_INF("Main UI/GPS thread priority lowered to 6; BMI260 FIFO consumer remains priority 2");

#if IS_ENABLED(CONFIG_WATCH_CLOCK_MODE_INFERENCE)
	(void)tinyml_runner_init();
	(void)bmi260_register_fifo_batch_cb(tinyml_runner_on_imu_batch);
#else
	(void)bmi260_register_fifo_batch_cb(watch_clock_ble_on_imu_batch);
#endif

	int bmi_ret = bmi260_init();
	if (bmi_ret == 0) {
		LOG_INF("BMI260_INIT PASS: chip ID 0x27, 8192-byte config upload, and accel/gyro setup completed");
	} else {
		LOG_ERR("BMI260_INIT FAIL: initialization returned %d", bmi_ret);
	}
	watch_clock_ble_set_bmi_init(bmi_ret);

	int oled_ret = oled_display_init();
	watch_clock_ble_set_oled_status(oled_display_is_ready(), oled_display_get_i2c_addr());

	struct gps_nmea_status gps_status;
	gps_nmea_reset(&gps_status);
	char gps_line[GPS_LINE_CAPACITY];
	size_t gps_line_length = 0U;

	int64_t rtc_base_uptime_ms = k_uptime_get();
	uint32_t rtc_base_unix_utc = g_host_unix_time_utc;
	uint32_t last_host_sync_seq = g_host_sync_seq;
	uint32_t last_host_oled_seq = g_host_oled_mode_seq;
	uint32_t last_gps_fix_updates = gps_status.fix_updates;
	uint32_t last_gps_position_updates = gps_status.position_updates;
	uint32_t last_gps_utc_updates = gps_status.utc_updates;
	uint32_t last_gps_fix_uptime_ms = 0U;
	uint32_t last_gps_position_uptime_ms = 0U;
	bool rtc_datetime_valid = false;
	bool gps_time_synced = false;

	int16_t ax_cms2 = 0, ay_cms2 = 0, az_cms2 = 0;
	uint32_t bmi_samples = 0U;
	uint32_t imu_log_divider = 0U;
	uint32_t last_imu_report = k_uptime_get_32();
	uint32_t last_oled_refresh = last_imu_report - OLED_REFRESH_INTERVAL_MS;
	uint32_t last_oled_retry = last_imu_report;
	uint32_t last_gps_report = last_imu_report;
	bool was_rec_active = false;

	while (true) {
		drain_gps_ring(&gps_status, gps_line, &gps_line_length);
		const uint32_t loop_uptime_ms = k_uptime_get_32();
		if (gps_status.fix_updates != last_gps_fix_updates) {
			last_gps_fix_updates = gps_status.fix_updates;
			last_gps_fix_uptime_ms = loop_uptime_ms;
		}
		if (gps_status.position_updates != last_gps_position_updates) {
			last_gps_position_updates = gps_status.position_updates;
			last_gps_position_uptime_ms = loop_uptime_ms;
		}

		/* Check SWD host clock sync */
		if (g_host_sync_seq != last_host_sync_seq) {
			last_host_sync_seq = g_host_sync_seq;
			rtc_base_unix_utc = g_host_unix_time_utc;
			rtc_base_uptime_ms = k_uptime_get();
			rtc_datetime_valid = true;
			gps_time_synced = false;
			LOG_INF("RTC synced from host SWD: unix_utc=%u", rtc_base_unix_utc);
		}

		/* Synchronize UTC only from a checksum-valid active RMC date/time pair. */
		if ((gps_status.utc_updates != last_gps_utc_updates) &&
		    gps_status.has_utc_time && gps_status.has_utc_date) {
			last_gps_utc_updates = gps_status.utc_updates;
			const uint32_t candidate_utc = civil_to_unix_utc(
				gps_status.utc_year, gps_status.utc_month, gps_status.utc_day,
				gps_status.utc_hour, gps_status.utc_minute, gps_status.utc_second, 0);
			const uint32_t rtc_now_utc = rtc_datetime_valid ? rtc_base_unix_utc +
				(uint32_t)((k_uptime_get() - rtc_base_uptime_ms) / 1000) : 0U;
			const bool stale_gps_time = rtc_datetime_valid &&
				(candidate_utc < rtc_now_utc) &&
				((rtc_now_utc - candidate_utc) > GPS_TIME_BACKWARD_TOLERANCE_SEC);
			if (stale_gps_time) {
				LOG_WRN("GPS UTC rejected as older than trusted RTC: candidate=%u rtc=%u",
					candidate_utc, rtc_now_utc);
			} else {
				rtc_base_unix_utc = candidate_utc;
				rtc_base_uptime_ms = k_uptime_get();
				rtc_datetime_valid = true;
				gps_time_synced = true;
				LOG_INF("GPS UTC synchronized: %04u-%02u-%02u %02u:%02u:%02u",
					gps_status.utc_year, gps_status.utc_month,
					gps_status.utc_day, gps_status.utc_hour,
					gps_status.utc_minute, gps_status.utc_second);
			}
		}

		/* Check manual BLE time override (...9abcdef2 3-byte [HH,MM,SS] local UTC+7) */
		uint8_t ble_hh = 0U, ble_mm = 0U, ble_ss = 0U;
		if (watch_clock_ble_consume_time_set(&ble_hh, &ble_mm, &ble_ss)) {
			if (!rtc_datetime_valid) {
				LOG_WRN("RTC UNSYNC: ignored BLE time-only update until date/time sync");
			} else {
				uint16_t cur_y;
				uint8_t cur_mo, cur_d, dummy_h, dummy_m, dummy_s;
				uint32_t est_utc = rtc_base_unix_utc +
					(uint32_t)((k_uptime_get() - rtc_base_uptime_ms) / 1000);
				unix_to_local_datetime(est_utc, VIETNAM_TZ_OFFSET_SEC,
						       &cur_y, &cur_mo, &cur_d,
						       &dummy_h, &dummy_m, &dummy_s);
				rtc_base_unix_utc = civil_to_unix_utc(
					cur_y, cur_mo, cur_d, ble_hh, ble_mm, ble_ss,
					VIETNAM_TZ_OFFSET_SEC);
				rtc_base_uptime_ms = k_uptime_get();
				gps_time_synced = false;
			}
		}

		if (g_host_oled_mode_seq != last_host_oled_seq) {
			last_host_oled_seq = g_host_oled_mode_seq;
			oled_display_set_rec_mode(g_host_oled_rec_mode);
			LOG_INF("OLED_REC_MODE set via host: %c",
				oled_display_get_rec_mode_char());
		}

		const uint32_t now = k_uptime_get_32();
		if (((uint32_t)(now - last_imu_report)) >= IMU_REPORT_INTERVAL_MS) {
			last_imu_report = now;
			if (bmi_ret == 0) {
				(void)consume_fifo_latest_sample(&imu_log_divider,
							 &ax_cms2, &ay_cms2,
							 &az_cms2, &bmi_samples);
			}
		}

		uint16_t prep_sid = 0U;
		if (watch_clock_ble_poll_rec_prepare(&prep_sid)) {
			if (oled_display_is_ready()) {
				struct oled_watch_view rec_view;
				populate_oled_watch_view(&rec_view, rtc_datetime_valid,
							 rtc_base_unix_utc, rtc_base_uptime_ms,
							 gps_time_synced, bmi_ret,
							 ax_cms2, ay_cms2, az_cms2, bmi_samples,
							 &gps_status, now,
							 last_gps_fix_uptime_ms,
							 last_gps_position_uptime_ms);
				int rec_render_ret = oled_display_render_recording(prep_sid, &rec_view);
				if (rec_render_ret != 0) {
					watch_clock_ble_set_oled_status(false, 0U);
				}
			}
			watch_clock_ble_complete_rec_prepare(prep_sid, oled_display_is_ready());
			last_oled_refresh = now;
			was_rec_active = watch_clock_ble_is_recording();
		} else {
			const bool rec_active = watch_clock_ble_is_recording();
			const bool rec_just_ended = (was_rec_active && !rec_active);
			was_rec_active = rec_active;

			const uint8_t oled_mode = oled_display_get_rec_mode();
			const uint32_t oled_interval_ms =
				(rec_active && (oled_mode == OLED_REC_MODE_MINIMAL))
					? OLED_MINIMAL_REFRESH_INTERVAL_MS
					: OLED_REFRESH_INTERVAL_MS;

			if (rec_just_ended ||
			    (((uint32_t)(now - last_oled_refresh)) >= oled_interval_ms)) {
				last_oled_refresh = now;

				if (rec_active && (oled_mode == OLED_REC_MODE_PAUSED)) {
					oled_display_note_paused_skip();
				} else {
					struct oled_watch_view view;
					populate_oled_watch_view(&view, rtc_datetime_valid,
								 rtc_base_unix_utc, rtc_base_uptime_ms,
								 gps_time_synced, bmi_ret,
								 ax_cms2, ay_cms2, az_cms2, bmi_samples,
								 &gps_status, now,
								 last_gps_fix_uptime_ms,
								 last_gps_position_uptime_ms);

					if (rtc_datetime_valid) {
						watch_clock_ble_set_clock_hms(view.hour, view.minute, view.second);
					}

					if (!oled_display_is_ready()) {
						if (rec_just_ended ||
						    (((uint32_t)(now - last_oled_retry)) >= OLED_RETRY_INTERVAL_MS)) {
							last_oled_retry = now;
							oled_ret = oled_display_init();
							ARG_UNUSED(oled_ret);
							watch_clock_ble_set_oled_status(
								oled_display_is_ready(),
								oled_display_get_i2c_addr());
						}
					}
					if (oled_display_is_ready()) {
						int render_ret = (rec_active && (oled_mode == OLED_REC_MODE_MINIMAL))
							? oled_display_render_minimal(&view)
							: oled_display_render(&view);
						if (render_ret != 0) {
							watch_clock_ble_set_oled_status(false, 0U);
						}
					}
				}
			}
		}

		if (((uint32_t)(now - last_gps_report)) >= GPS_REPORT_INTERVAL_MS) {
			last_gps_report = now;
			const uint32_t rx_bytes = (uint32_t)atomic_get(&gps_rx_total_bytes);
			const uint32_t dropped = (uint32_t)atomic_get(&gps_rx_dropped_bytes);
			const bool fix_fresh = gps_status.have_fix_state &&
				((uint32_t)(now - last_gps_fix_uptime_ms) <= GPS_STATE_STALE_MS);
			const bool position_current = fix_fresh && gps_status.has_fix &&
				gps_status.has_position &&
				((uint32_t)(now - last_gps_position_uptime_ms) <= GPS_STATE_STALE_MS);
			const bool speed_current = position_current && gps_status.has_speed;
			const char *fix_state = !fix_fresh ? "STALE" :
				(gps_status.has_fix ? "FIX" : "NOFIX");
			const char *position_state = position_current ? "FRESH" : "OLD";
			char latitude[16] = "n/a";
			char longitude[16] = "n/a";
			if (position_current) {
				format_coordinate_e7(latitude, sizeof(latitude),
						     gps_status.latitude_e7);
				format_coordinate_e7(longitude, sizeof(longitude),
						     gps_status.longitude_e7);
			}
			uint32_t local_unix = rtc_datetime_valid ? rtc_base_unix_utc +
				(uint32_t)((k_uptime_get() - rtc_base_uptime_ms) / 1000) : 0U;
			const uint32_t pace_seconds_km = (speed_current &&
				(gps_status.speed_cms != 0U)) ?
				(100000U + (gps_status.speed_cms / 2U)) /
				gps_status.speed_cms : 0U;
			char utc_text[32] = "UNSYNC";
			char local_text[32] = "UNSYNC";
			if (rtc_datetime_valid) {
				uint16_t utc_year, local_year;
				uint8_t utc_month, utc_day, utc_hour, utc_minute, utc_second;
				uint8_t local_month, local_day, local_hour, local_minute, local_second;
				unix_to_local_datetime(local_unix, 0, &utc_year, &utc_month,
						       &utc_day, &utc_hour, &utc_minute, &utc_second);
				unix_to_local_datetime(local_unix, VIETNAM_TZ_OFFSET_SEC,
						       &local_year, &local_month, &local_day,
						       &local_hour, &local_minute, &local_second);
				snprintk(utc_text, sizeof(utc_text), "%04u-%02u-%02uT%02u:%02u:%02u",
					 utc_year, utc_month, utc_day, utc_hour, utc_minute, utc_second);
				snprintk(local_text, sizeof(local_text), "%04u-%02u-%02uT%02u:%02u:%02u",
					 local_year, local_month, local_day, local_hour, local_minute,
					 local_second);
			}
			const char *antenna_state = !gps_status.has_antenna_status ? "UNKNOWN" :
				(gps_status.antenna_open ? "OPEN" : "OK");
			char visible_count[4] = "n/a";
			char speed_text[8] = "n/a";
			char pace_text[8] = "n/a";
			if (gps_status.has_satellites_visible) {
				snprintk(visible_count, sizeof(visible_count), "%u",
					 gps_status.satellites_visible);
			}
			if (speed_current) {
				snprintk(speed_text, sizeof(speed_text), "%u", gps_status.speed_cms);
				snprintk(pace_text, sizeof(pace_text), "%u", pace_seconds_km);
			}
			LOG_INF("GPS_1HZ OLED=%s(0x%02x) UTC=%s local=%s time_sync=%s fix=%s quality=%u sv_used=%u sv_visible=%s gsa_fix=%u gsa_used=%u antenna=%s pos=%s lat=%s lon=%s speed_cms=%s pace_s_km=%s rx=%u gps_drop=%u valid=%u crc_err=%u",
				oled_display_is_ready() ? "ok" : "err",
				oled_display_get_i2c_addr(),
				utc_text, local_text,
				!rtc_datetime_valid ? "UNSYNC" : (gps_time_synced ? "GPS" : "RTC"),
				fix_state, gps_status.fix_quality, gps_status.satellites_used,
				visible_count, gps_status.gsa_fix_type, gps_status.gsa_satellites_used,
				antenna_state, position_state,
				latitude, longitude,
				speed_text, pace_text, rx_bytes, dropped, gps_status.valid_sentences,
				gps_status.invalid_checksums);
			watch_clock_ble_set_gps_speed_cms(speed_current ? gps_status.speed_cms : 0xFFFFU);
			watch_clock_ble_set_gps_status(rx_bytes, &gps_status);
		}

		(void)k_sem_take(&main_wake_sem, K_MSEC(GPS_POLL_INTERVAL_MS));
	}
}
