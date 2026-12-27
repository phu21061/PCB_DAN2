#ifndef WATCH_CLOCK_OLED_DISPLAY_H_
#define WATCH_CLOCK_OLED_DISPLAY_H_

#include <stdbool.h>
#include <stdint.h>

struct oled_watch_view {
	/* Real-time clock (local time UTC+7) */
	uint16_t year;
	uint8_t month;
	uint8_t day;
	uint8_t hour;
	uint8_t minute;
	uint8_t second;
	bool clock_time_valid;
	bool gps_time_synced;
	bool ble_connected;

	/* BMI260 status & live 3-axis acceleration in 0.01 m/s^2 */
	bool bmi_ready;
	int bmi_err;
	int16_t ax_cms2;
	int16_t ay_cms2;
	int16_t az_cms2;
	uint32_t bmi_samples;

	/* GP-02 GNSS status */
	uint32_t gps_rx_bytes;
	uint32_t gps_valid_nmea;
	bool gps_has_fix;
	bool gps_fix_fresh;
	uint8_t gps_fix_quality;
	uint8_t gps_satellites_used;
	uint8_t gps_satellites_visible;
	bool gps_satellites_visible_valid;
	bool gps_position_stale;
	bool gps_speed_valid;
	uint16_t gps_speed_cms;
	bool gps_antenna_open;
};

enum oled_rec_mode {
	OLED_REC_MODE_NORMAL = 0,  /* A: standard 4 Hz dirty-page refresh */
	OLED_REC_MODE_PAUSED = 1,  /* B: stop all OLED I2C transactions while recording */
	OLED_REC_MODE_MINIMAL = 2, /* C: 1 Hz single-page minimal status while recording */
};

struct oled_display_diag {
	uint8_t rec_mode;
	uint32_t flush_count;
	uint32_t dirty_pages_total;
	uint32_t dirty_pages_max;
	uint32_t max_flush_us;
	uint32_t last_flush_us;
	uint32_t paused_skips;
};

int oled_display_init(void);
bool oled_display_is_ready(void);
uint8_t oled_display_get_i2c_addr(void);
void oled_display_set_rec_mode(uint8_t mode);
uint8_t oled_display_get_rec_mode(void);
char oled_display_get_rec_mode_char(void);
void oled_display_note_paused_skip(void);
void oled_display_get_diag(struct oled_display_diag *out);
void oled_display_reset_session_diag(void);
void oled_display_get_session_diag(struct oled_display_diag *out);
int oled_display_render(const struct oled_watch_view *view);
int oled_display_render_minimal(const struct oled_watch_view *view);
int oled_display_render_recording(uint16_t session_id, const struct oled_watch_view *view);

#endif
