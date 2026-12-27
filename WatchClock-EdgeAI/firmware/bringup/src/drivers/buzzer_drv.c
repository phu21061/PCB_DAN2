#include <errno.h>
#include <string.h>
#include <stdbool.h>
#include <stdint.h>

#include <zephyr/device.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/util.h>
#ifdef CONFIG_SHELL
#include <zephyr/shell/shell.h>
#endif

#include "drivers/buzzer_drv.h"

#define BUZZER_NODE DT_NODELABEL(buzzer_ctrl)
#define BUZZER_MAX_DURATION_MS 100U
#define BUZZER_THREAD_STACK_SIZE 1024U
#define BUZZER_THREAD_PRIORITY K_PRIO_PREEMPT(8)
#define BUZZER_TEST_TONE_MS 40U
#define BUZZER_TEST_GAP_MS 180U

static const struct gpio_dt_spec buzzer_gpio = GPIO_DT_SPEC_GET(BUZZER_NODE, gpios);
static struct k_sem buzzer_request_sem;
static atomic_t buzzer_busy;
static bool buzzer_initialized;
static bool request_is_test_sequence;
static uint16_t request_frequency_hz;
static uint16_t request_duration_ms;
K_THREAD_STACK_DEFINE(buzzer_thread_stack, BUZZER_THREAD_STACK_SIZE);
static struct k_thread buzzer_thread;

static void buzzer_play_tone(uint16_t frequency_hz, uint16_t duration_ms)
{
	const uint32_t half_period_us = (500000U + (frequency_hz / 2U)) / frequency_hz;
	const uint32_t cycles = ((uint32_t)frequency_hz * duration_ms) / 1000U;

	for (uint32_t cycle = 0U; cycle < cycles; ++cycle) {
		(void)gpio_pin_set_dt(&buzzer_gpio, 1);
		k_busy_wait(half_period_us);
		(void)gpio_pin_set_dt(&buzzer_gpio, 0);
		k_busy_wait(half_period_us);
	}
	(void)gpio_pin_set_dt(&buzzer_gpio, 0);
}

static void buzzer_thread_entry(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	while (true) {
		k_sem_take(&buzzer_request_sem, K_FOREVER);

		if (request_is_test_sequence) {
			static const uint16_t test_frequencies[] = {2000U, 2200U, 2400U, 2700U};

			for (size_t i = 0U; i < ARRAY_SIZE(test_frequencies); ++i) {
				buzzer_play_tone(test_frequencies[i], BUZZER_TEST_TONE_MS);
				k_sleep(K_MSEC(BUZZER_TEST_GAP_MS));
			}
		} else {
			buzzer_play_tone(request_frequency_hz, request_duration_ms);
		}

		(void)gpio_pin_set_dt(&buzzer_gpio, 0);
		atomic_clear(&buzzer_busy);
	}
}

int buzzer_drv_init(void)
{
	if (buzzer_initialized) {
		return 0;
	}
	if (!gpio_is_ready_dt(&buzzer_gpio)) {
		return -ENODEV;
	}

	int ret = gpio_pin_configure_dt(&buzzer_gpio, GPIO_OUTPUT_INACTIVE);
	if (ret != 0) {
		return ret;
	}

	k_sem_init(&buzzer_request_sem, 0U, 1U);
	k_thread_create(&buzzer_thread, buzzer_thread_stack, K_THREAD_STACK_SIZEOF(buzzer_thread_stack),
			buzzer_thread_entry, NULL, NULL, NULL, BUZZER_THREAD_PRIORITY, 0U, K_NO_WAIT);
	k_thread_name_set(&buzzer_thread, "buzzer");
	buzzer_initialized = true;
	return 0;
}

int buzzer_drv_beep_async(uint16_t frequency_hz, uint16_t duration_ms)
{
	if (!buzzer_initialized) {
		return -EACCES;
	}
	if (frequency_hz < 1000U || frequency_hz > 4000U || duration_ms == 0U ||
	    duration_ms > BUZZER_MAX_DURATION_MS) {
		return -EINVAL;
	}
	if (!atomic_cas(&buzzer_busy, 0, 1)) {
		return -EBUSY;
	}

	request_is_test_sequence = false;
	request_frequency_hz = frequency_hz;
	request_duration_ms = duration_ms;
	k_sem_give(&buzzer_request_sem);
	return 0;
}

int buzzer_drv_start_test_sequence(void)
{
	if (!buzzer_initialized) {
		return -EACCES;
	}
	if (!atomic_cas(&buzzer_busy, 0, 1)) {
		return -EBUSY;
	}

	request_is_test_sequence = true;
	k_sem_give(&buzzer_request_sem);
	return 0;
}

#ifdef CONFIG_SHELL
static int cmd_buzzer_test(const struct shell *shell, size_t argc, char **argv)
{
	if (argc != 2U || strcmp(argv[1], "confirm-electrical-checks") != 0) {
		shell_error(shell,
			   "Before testing, prepare current measurement and confirm supply/Q1 conditions.");
		shell_print(shell, "Run: buztest confirm-electrical-checks");
		return -EINVAL;
	}

	int ret = buzzer_drv_start_test_sequence();
	if (ret != 0) {
		shell_error(shell, "Buzzer test request failed: %d", ret);
		return ret;
	}
	shell_print(shell,
		    "Buzzer burst queued: 2000/2200/2400/2700 Hz, 40 ms tones; FIFO/OLED keep running.");
	return 0;
}

SHELL_CMD_REGISTER(buztest, NULL,
		   "Manual short buzzer test after electrical checks", cmd_buzzer_test);
#endif
