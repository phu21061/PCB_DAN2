#ifndef WATCH_CLOCK_BUZZER_DRV_H_
#define WATCH_CLOCK_BUZZER_DRV_H_

#include <stdint.h>

int buzzer_drv_init(void);
int buzzer_drv_beep_async(uint16_t frequency_hz, uint16_t duration_ms);
int buzzer_drv_start_test_sequence(void);

#endif /* WATCH_CLOCK_BUZZER_DRV_H_ */
