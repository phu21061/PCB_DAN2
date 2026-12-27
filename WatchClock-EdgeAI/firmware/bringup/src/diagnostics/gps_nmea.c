#include "diagnostics/gps_nmea.h"

#include <string.h>

#define NMEA_START_CHAR '$'
#define NMEA_CHECKSUM_CHAR '*'
#define NMEA_CHECKSUM_HEX_DIGITS 2U

static int hex_nibble(char value)
{
	if ((value >= '0') && (value <= '9')) {
		return value - '0';
	}
	if ((value >= 'A') && (value <= 'F')) {
		return value - 'A' + 10;
	}
	if ((value >= 'a') && (value <= 'f')) {
		return value - 'a' + 10;
	}
	return -1;
}

static bool parse_checksum(const char *line, size_t length, size_t *star_index)
{
	if ((length < 5U) || (line[0] != NMEA_START_CHAR)) {
		return false;
	}

	size_t star = 1U;
	while ((star < length) && (line[star] != NMEA_CHECKSUM_CHAR)) {
		star++;
	}
	if ((star == length) || ((length - star - 1U) < NMEA_CHECKSUM_HEX_DIGITS)) {
		return false;
	}

	int high = hex_nibble(line[star + 1U]);
	int low = hex_nibble(line[star + 2U]);
	if ((high < 0) || (low < 0)) {
		return false;
	}

	uint8_t calculated = 0U;
	for (size_t i = 1U; i < star; i++) {
		calculated ^= (uint8_t)line[i];
	}
	*star_index = star;
	return calculated == (uint8_t)((high << 4) | low);
}

static bool get_field_span(const char *sentence, size_t length,
			   size_t field_index, size_t *out_start, size_t *out_len)
{
	size_t field = 0U;
	size_t start = 0U;
	for (size_t i = 0U; i <= length; i++) {
		if ((i == length) || (sentence[i] == ',')) {
			if (field == field_index) {
				*out_start = start;
				*out_len = i - start;
				return true;
			}
			field++;
			start = i + 1U;
		}
	}
	return false;
}

static bool parse_two_digits(const char *p, uint8_t *out)
{
	if ((p[0] < '0') || (p[0] > '9') || (p[1] < '0') || (p[1] > '9')) {
		return false;
	}
	*out = (uint8_t)((p[0] - '0') * 10 + (p[1] - '0'));
	return true;
}

static bool parse_coordinate(const char *sentence, size_t length, size_t value_field,
			    size_t hemisphere_field, uint8_t degree_digits,
			    int32_t *coordinate_e7)
{
	size_t start = 0U, value_len = 0U, hemi_start = 0U, hemi_len = 0U;
	if (!get_field_span(sentence, length, value_field, &start, &value_len) ||
	    !get_field_span(sentence, length, hemisphere_field, &hemi_start, &hemi_len) ||
	    (value_len < (size_t)degree_digits + 2U) || (hemi_len != 1U)) {
		return false;
	}

	uint32_t degrees = 0U;
	for (uint8_t i = 0U; i < degree_digits; ++i) {
		const char c = sentence[start + i];
		if ((c < '0') || (c > '9')) {
			return false;
		}
		degrees = degrees * 10U + (uint32_t)(c - '0');
	}
	uint8_t whole_minutes = 0U;
	if (!parse_two_digits(&sentence[start + degree_digits], &whole_minutes) ||
	    (whole_minutes >= 60U)) {
		return false;
	}

	uint32_t fractional_minutes = 0U;
	uint32_t fractional_scale = 1000000U;
	const size_t coordinate_integer_len = (size_t)degree_digits + 2U;
	if (value_len > coordinate_integer_len) {
		if (sentence[start + coordinate_integer_len] != '.') {
			return false;
		}
		for (size_t i = start + coordinate_integer_len + 1U;
		     i < start + value_len; ++i) {
			const char c = sentence[i];
			if ((c < '0') || (c > '9')) {
				return false;
			}
			if (fractional_scale > 1U) {
				fractional_minutes += (uint32_t)(c - '0') *
					(fractional_scale / 10U);
				fractional_scale /= 10U;
			}
		}
	}
	const uint32_t minutes_scaled = (uint32_t)whole_minutes * 1000000U +
		fractional_minutes;
	uint32_t max_degrees = (degree_digits == 2U) ? 90U : 180U;
	if ((degrees > max_degrees) ||
	    ((degrees == max_degrees) && (minutes_scaled != 0U))) {
		return false;
	}

	int64_t value = (int64_t)degrees * 10000000LL +
		((int64_t)minutes_scaled + 3LL) / 6LL;
	const char hemi = sentence[hemi_start];
	if ((hemi == 'S') || (hemi == 'W')) {
		value = -value;
	} else if (!((hemi == 'N') || (hemi == 'E'))) {
		return false;
	}
	*coordinate_e7 = (int32_t)value;
	return true;
}

static bool parse_decimal_milli(const char *sentence, size_t length,
				 size_t field_index, uint32_t *value_milli)
{
	size_t start = 0U, field_len = 0U;
	if (!get_field_span(sentence, length, field_index, &start, &field_len) ||
	    (field_len == 0U)) {
		return false;
	}
	uint32_t whole = 0U;
	uint32_t fractional = 0U;
	uint8_t fractional_digits = 0U;
	bool after_dot = false;
	for (size_t i = 0U; i < field_len; ++i) {
		const char c = sentence[start + i];
		if (c == '.' && !after_dot) {
			after_dot = true;
			continue;
		}
		if ((c < '0') || (c > '9')) {
			return false;
		}
		if (!after_dot) {
			if (whole > 100000U) {
				return false;
			}
			whole = whole * 10U + (uint32_t)(c - '0');
		} else if (fractional_digits < 3U) {
			fractional = fractional * 10U + (uint32_t)(c - '0');
			fractional_digits++;
		}
	}
	while (fractional_digits < 3U) {
		fractional *= 10U;
		fractional_digits++;
	}
	*value_milli = whole * 1000U + fractional;
	return true;
}

static bool parse_position(struct gps_nmea_status *status, const char *sentence,
			   size_t length, size_t latitude_field, size_t latitude_hemi_field,
			   size_t longitude_field, size_t longitude_hemi_field)
{
	int32_t latitude = 0, longitude = 0;
	if (!parse_coordinate(sentence, length, latitude_field, latitude_hemi_field, 2U,
			       &latitude) ||
	    !parse_coordinate(sentence, length, longitude_field, longitude_hemi_field, 3U,
			       &longitude)) {
		return false;
	}
	status->latitude_e7 = latitude;
	status->longitude_e7 = longitude;
	status->has_position = true;
	status->position_updates++;
	return true;
}

static bool parse_utc_hhmmss(struct gps_nmea_status *status,
			     const char *sentence, size_t length, size_t field_index)
{
	size_t start = 0U;
	size_t flen = 0U;
	if (!get_field_span(sentence, length, field_index, &start, &flen) || (flen < 6U)) {
		return false;
	}
	if (flen > 6U) {
		if ((sentence[start + 6U] != '.') || (flen == 7U)) {
			return false;
		}
		for (size_t i = start + 7U; i < start + flen; ++i) {
			if ((sentence[i] < '0') || (sentence[i] > '9')) {
				return false;
			}
		}
	}
	uint8_t hh = 0U, mm = 0U, ss = 0U;
	if (parse_two_digits(&sentence[start], &hh) &&
	    parse_two_digits(&sentence[start + 2U], &mm) &&
	    parse_two_digits(&sentence[start + 4U], &ss)) {
		if ((hh < 24U) && (mm < 60U) && (ss <= 60U)) {
			status->utc_hour = hh;
			status->utc_minute = mm;
			status->utc_second = (ss == 60U) ? 59U : ss;
			status->has_utc_time = true;
			return true;
		}
	}
	return false;
}

static bool is_leap_year(uint16_t year)
{
	return ((year % 4U) == 0U) && (((year % 100U) != 0U) || ((year % 400U) == 0U));
}

static bool parse_rmc_date(struct gps_nmea_status *status,
			   const char *sentence, size_t length)
{
	size_t start = 0U;
	size_t flen = 0U;
	if (!get_field_span(sentence, length, 9U, &start, &flen) || (flen != 6U)) {
		return false;
	}
	uint8_t dd = 0U, mo = 0U, yy = 0U;
	if (parse_two_digits(&sentence[start], &dd) &&
	    parse_two_digits(&sentence[start + 2U], &mo) &&
	    parse_two_digits(&sentence[start + 4U], &yy)) {
		const uint16_t year = (yy >= 80U) ? (uint16_t)(1900U + yy) :
			(uint16_t)(2000U + yy);
		static const uint8_t month_days[] = {
			31U, 28U, 31U, 30U, 31U, 30U,
			31U, 31U, 30U, 31U, 30U, 31U,
		};
		if ((mo < 1U) || (mo > 12U)) {
			return false;
		}
		uint8_t max_day = month_days[mo - 1U];
		if ((mo == 2U) && is_leap_year(year)) {
			max_day++;
		}
		if ((dd < 1U) || (dd > max_day)) {
			return false;
		}
		status->utc_day = dd;
		status->utc_month = mo;
		status->utc_year = year;
		status->has_utc_date = true;
		return true;
	}
	return false;
}

static bool parse_u8_field(const char *sentence, size_t length,
			   size_t field_index, uint8_t *value)
{
	size_t start = 0U, field_len = 0U;
	if (!get_field_span(sentence, length, field_index, &start, &field_len) ||
	    (field_len == 0U)) {
		return false;
	}
	uint16_t parsed = 0U;
	for (size_t i = start; i < start + field_len; ++i) {
		const char c = sentence[i];
		if ((c < '0') || (c > '9')) {
			return false;
		}
		if (parsed > 25U || (parsed == 25U && (c - '0') > 5)) {
			return false;
		}
		parsed = parsed * 10U + (uint16_t)(c - '0');
	}
	*value = (uint8_t)parsed;
	return true;
}

static void parse_gsv(struct gps_nmea_status *status, const char *sentence, size_t length)
{
	uint8_t satellites_visible = 0U;
	if (parse_u8_field(sentence, length, 3U, &satellites_visible)) {
		status->satellites_visible = satellites_visible;
		status->has_satellites_visible = true;
	}
}

static void parse_gsa(struct gps_nmea_status *status, const char *sentence, size_t length)
{
	uint8_t fix_type = 0U;
	if (!parse_u8_field(sentence, length, 2U, &fix_type) || (fix_type > 3U)) {
		return;
	}
	uint8_t satellites_used = 0U;
	for (size_t field = 3U; field <= 14U; ++field) {
		size_t start = 0U, field_len = 0U;
		if (get_field_span(sentence, length, field, &start, &field_len) &&
		    (field_len > 0U)) {
			satellites_used++;
		}
	}
	status->gsa_fix_type = fix_type;
	status->gsa_satellites_used = satellites_used;
	status->has_gsa = true;
}

static bool is_rmc_active(const char *sentence, size_t length)
{
	size_t start = 0U;
	size_t flen = 0U;
	if (!get_field_span(sentence, length, 2U, &start, &flen)) {
		return false;
	}
	return (flen == 1U) && (sentence[start] == 'A');
}

static bool field_has_fix_mode(const char *sentence, size_t length,
			       size_t field_index)
{
	size_t start = 0U;
	size_t flen = 0U;
	if (!get_field_span(sentence, length, field_index, &start, &flen) || (flen == 0U)) {
		return false;
	}
	for (size_t j = start; j < (start + flen); j++) {
		if ((sentence[j] == 'N') || (sentence[j] == 'n')) {
			return false;
		}
	}
	return true;
}

static bool contains_substr(const char *buf, size_t len, const char *needle)
{
	size_t nlen = strlen(needle);
	if ((nlen == 0U) || (len < nlen)) {
		return false;
	}
	for (size_t i = 0U; (i + nlen) <= len; i++) {
		if (memcmp(&buf[i], needle, nlen) == 0) {
			return true;
		}
	}
	return false;
}

void gps_nmea_reset(struct gps_nmea_status *status)
{
	memset(status, 0, sizeof(*status));
}

void gps_nmea_consume_line(struct gps_nmea_status *status,
			   const char *line, size_t length)
{
	size_t star = 0U;

	if (!parse_checksum(line, length, &star)) {
		status->invalid_checksums++;
		return;
	}

	status->valid_sentences++;
	const size_t body_length = star;
	if ((body_length >= 6U) && (memcmp(line + 3U, "TXT", 3U) == 0)) {
		if (contains_substr(line, body_length, "ANTENNA OPEN")) {
			status->antenna_open = true;
			status->has_antenna_status = true;
		} else if (contains_substr(line, body_length, "ANTENNA OK")) {
			status->antenna_open = false;
			status->has_antenna_status = true;
		}
	} else if ((body_length >= 6U) && (memcmp(line + 3U, "GSV", 3U) == 0)) {
		parse_gsv(status, line, body_length);
	} else if ((body_length >= 6U) && (memcmp(line + 3U, "GSA", 3U) == 0)) {
		parse_gsa(status, line, body_length);
	} else if ((body_length >= 6U) && (memcmp(line + 3U, "GGA", 3U) == 0)) {
		uint8_t quality = 0U;
		uint8_t satellites = 0U;
		(void)parse_u8_field(line, body_length, 6U, &quality);
		(void)parse_u8_field(line, body_length, 7U, &satellites);
		status->fix_quality = quality;
		status->satellites_used = satellites;
		status->has_fix = (quality != 0U);
		status->have_fix_state = true;
		status->fix_updates++;
		if (status->has_fix) {
			status->fix_sentences++;
			(void)parse_utc_hhmmss(status, line, body_length, 1U);
			(void)parse_position(status, line, body_length, 2U, 3U, 4U, 5U);
		} else {
			status->no_fix_sentences++;
			status->has_speed = false;
			status->speed_cms = 0U;
		}
	} else if ((body_length >= 6U) && (memcmp(line + 3U, "GNS", 3U) == 0)) {
		status->has_fix = field_has_fix_mode(line, body_length, 6U);
		status->have_fix_state = true;
		status->fix_updates++;
		if (status->has_fix) {
			status->fix_sentences++;
			parse_utc_hhmmss(status, line, body_length, 1U);
		} else {
			status->no_fix_sentences++;
		}
	} else if ((body_length >= 6U) && (memcmp(line + 3U, "RMC", 3U) == 0)) {
		status->has_fix = is_rmc_active(line, body_length);
		status->have_fix_state = true;
		status->fix_updates++;
		if (status->has_fix) {
			if (status->fix_quality == 0U) {
				status->fix_quality = 1U;
			}
			status->fix_sentences++;
			const bool time_valid = parse_utc_hhmmss(status, line, body_length, 1U);
			const bool date_valid = parse_rmc_date(status, line, body_length);
			if (time_valid && date_valid) {
				status->utc_updates++;
			}
			status->has_speed = false;
			status->speed_cms = 0U;
			if (parse_position(status, line, body_length, 3U, 4U, 5U, 6U)) {
				uint32_t speed_milli_knots = 0U;
				if (parse_decimal_milli(line, body_length, 7U, &speed_milli_knots)) {
					const uint32_t speed_cms =
						(speed_milli_knots * 51444U + 500000U) / 1000000U;
					status->speed_cms = (speed_cms > UINT16_MAX) ? UINT16_MAX :
						(uint16_t)speed_cms;
					status->has_speed = true;
				}
			}
		} else {
			status->no_fix_sentences++;
			status->fix_quality = 0U;
			status->satellites_used = 0U;
			status->has_speed = false;
			status->speed_cms = 0U;
		}
	}
}
