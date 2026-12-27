#ifndef WATCH_CLOCK_GPS_NMEA_H_
#define WATCH_CLOCK_GPS_NMEA_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

struct gps_nmea_status {
	uint32_t valid_sentences;
	uint32_t invalid_checksums;
	uint32_t fix_sentences;
	uint32_t no_fix_sentences;
	uint32_t fix_updates;
	uint32_t position_updates;
	uint32_t utc_updates;
	bool have_fix_state;
	bool has_fix;
	uint8_t fix_quality;
	uint8_t satellites_used;
	uint8_t satellites_visible;
	uint8_t gsa_fix_type;
	uint8_t gsa_satellites_used;
	bool has_satellites_visible;
	bool has_gsa;
	bool has_antenna_status;
	bool has_position;
	int32_t latitude_e7;
	int32_t longitude_e7;
	bool has_speed;
	uint16_t speed_cms;
	bool antenna_open;
	bool has_utc_time;
	uint8_t utc_hour;
	uint8_t utc_minute;
	uint8_t utc_second;
	bool has_utc_date;
	uint8_t utc_day;
	uint8_t utc_month;
	uint16_t utc_year;
};

void gps_nmea_reset(struct gps_nmea_status *status);
void gps_nmea_consume_line(struct gps_nmea_status *status,
			   const char *line, size_t length);

#endif
