#ifndef WATCH_CLOCK_BLE_DIAG_H_
#define WATCH_CLOCK_BLE_DIAG_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "diagnostics/gps_nmea.h"
#include "drivers/bmi260.h"

struct k_sem;

int watch_clock_ble_init(void);
void watch_clock_ble_set_wake_sem(struct k_sem *sem);
bool watch_clock_ble_is_connected(void);
bool watch_clock_ble_is_recording(void);
bool watch_clock_ble_poll_rec_prepare(uint16_t *session_id_out);
void watch_clock_ble_complete_rec_prepare(uint16_t session_id, bool oled_ok);
void watch_clock_ble_set_oled_status(bool ready, uint8_t i2c_addr);
void watch_clock_ble_set_clock_hms(uint8_t hour, uint8_t minute, uint8_t second);
bool watch_clock_ble_consume_time_set(uint8_t *hour, uint8_t *minute, uint8_t *second);
void watch_clock_ble_set_bmi_init(int result);
void watch_clock_ble_set_bmi_sample(const struct bmi260_sample *sample);
void watch_clock_ble_set_gps_status(uint32_t received_bytes,
				    const struct gps_nmea_status *status);
void watch_clock_ble_set_nmea(const char *sentence, size_t length);
void watch_clock_ble_set_gps_speed_cms(uint16_t speed_cms);
void watch_clock_ble_on_imu_batch(const struct bmi260_fifo_sample *samples,
				  size_t sample_count,
				  bool fifo_overflow_seen);

#endif
