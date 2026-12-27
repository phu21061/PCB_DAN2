#include "drivers/oled_display.h"

#include <errno.h>
#include <string.h>

#include <zephyr/device.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/util.h>

LOG_MODULE_REGISTER(oled_display, LOG_LEVEL_INF);

#define OLED_I2C_NODE DT_NODELABEL(i2c21)
#define OLED_WIDTH 128U
#define OLED_HEIGHT 64U
#define OLED_PAGES (OLED_HEIGHT / 8U)
#define OLED_MAX_RAM_COLS 132U
#define OLED_I2C_CHUNK_BYTES 32U

static const struct device *const oled_i2c = DEVICE_DT_GET(OLED_I2C_NODE);
static uint8_t oled_addr;
static uint8_t oled_col_offset;
static bool oled_ready;
static uint8_t fb[OLED_PAGES][OLED_WIDTH];
static uint8_t prev_fb[OLED_PAGES][OLED_WIDTH];
static bool first_frame = true;
#if IS_ENABLED(CONFIG_WATCH_CLOCK_MODE_COLLECT)
static atomic_t oled_rec_mode_state = ATOMIC_INIT(OLED_REC_MODE_PAUSED);
#else
static atomic_t oled_rec_mode_state = ATOMIC_INIT(OLED_REC_MODE_NORMAL);
#endif
static atomic_t oled_flush_count;
static atomic_t oled_dirty_pages_total;
static atomic_t oled_dirty_pages_max;
static atomic_t oled_max_flush_us;
static atomic_t oled_last_flush_us;
static atomic_t oled_paused_skips;
static atomic_t oled_ses_flush_count;
static atomic_t oled_ses_dirty_pages_total;
static atomic_t oled_ses_dirty_pages_max;
static atomic_t oled_ses_max_flush_us;
static atomic_t oled_ses_last_flush_us;
static atomic_t oled_ses_paused_skips;

static void oled_update_max(atomic_t *maximum, uint32_t value)
{
	atomic_val_t previous = atomic_get(maximum);
	while ((uint32_t)previous < value) {
		if (atomic_cas(maximum, previous, (atomic_val_t)value)) {
			break;
		}
		previous = atomic_get(maximum);
	}
}

/* Compact 5x7 ASCII font for printable characters 0x20 (' ') .. 0x5F ('_') */
static const uint8_t font5x7[][5] = {
	{0x00, 0x00, 0x00, 0x00, 0x00}, /* 0x20 ' ' */
	{0x00, 0x00, 0x5F, 0x00, 0x00}, /* 0x21 '!' */
	{0x00, 0x07, 0x00, 0x07, 0x00}, /* 0x22 '"' */
	{0x14, 0x7F, 0x14, 0x7F, 0x14}, /* 0x23 '#' */
	{0x24, 0x2A, 0x7F, 0x2A, 0x12}, /* 0x24 '$' */
	{0x23, 0x13, 0x08, 0x64, 0x62}, /* 0x25 '%' */
	{0x36, 0x49, 0x55, 0x22, 0x50}, /* 0x26 '&' */
	{0x00, 0x05, 0x03, 0x00, 0x00}, /* 0x27 ''' */
	{0x00, 0x1C, 0x22, 0x41, 0x00}, /* 0x28 '(' */
	{0x00, 0x41, 0x22, 0x1C, 0x00}, /* 0x29 ')' */
	{0x14, 0x08, 0x3E, 0x08, 0x14}, /* 0x2A '*' */
	{0x08, 0x08, 0x3E, 0x08, 0x08}, /* 0x2B '+' */
	{0x00, 0x50, 0x30, 0x00, 0x00}, /* 0x2C ',' */
	{0x08, 0x08, 0x08, 0x08, 0x08}, /* 0x2D '-' */
	{0x00, 0x60, 0x60, 0x00, 0x00}, /* 0x2E '.' */
	{0x20, 0x10, 0x08, 0x04, 0x02}, /* 0x2F '/' */
	{0x3E, 0x51, 0x49, 0x45, 0x3E}, /* 0x30 '0' */
	{0x00, 0x42, 0x7F, 0x40, 0x00}, /* 0x31 '1' */
	{0x42, 0x61, 0x51, 0x49, 0x46}, /* 0x32 '2' */
	{0x21, 0x41, 0x45, 0x4B, 0x31}, /* 0x33 '3' */
	{0x18, 0x14, 0x12, 0x7F, 0x10}, /* 0x34 '4' */
	{0x27, 0x45, 0x45, 0x45, 0x39}, /* 0x35 '5' */
	{0x3C, 0x4A, 0x49, 0x49, 0x30}, /* 0x36 '6' */
	{0x01, 0x71, 0x09, 0x05, 0x03}, /* 0x37 '7' */
	{0x36, 0x49, 0x49, 0x49, 0x36}, /* 0x38 '8' */
	{0x06, 0x49, 0x49, 0x29, 0x1E}, /* 0x39 '9' */
	{0x00, 0x36, 0x36, 0x00, 0x00}, /* 0x3A ':' */
	{0x00, 0x56, 0x36, 0x00, 0x00}, /* 0x3B ';' */
	{0x08, 0x14, 0x22, 0x41, 0x00}, /* 0x3C '<' */
	{0x14, 0x14, 0x14, 0x14, 0x14}, /* 0x3D '=' */
	{0x00, 0x41, 0x22, 0x14, 0x08}, /* 0x3E '>' */
	{0x02, 0x01, 0x51, 0x09, 0x06}, /* 0x3F '?' */
	{0x32, 0x49, 0x79, 0x41, 0x3E}, /* 0x40 '@' */
	{0x7E, 0x11, 0x11, 0x11, 0x7E}, /* 0x41 'A' */
	{0x7F, 0x49, 0x49, 0x49, 0x36}, /* 0x42 'B' */
	{0x3E, 0x41, 0x41, 0x41, 0x22}, /* 0x43 'C' */
	{0x7F, 0x41, 0x41, 0x22, 0x1C}, /* 0x44 'D' */
	{0x7F, 0x49, 0x49, 0x49, 0x41}, /* 0x45 'E' */
	{0x7F, 0x09, 0x09, 0x09, 0x01}, /* 0x46 'F' */
	{0x3E, 0x41, 0x49, 0x49, 0x7A}, /* 0x47 'G' */
	{0x7F, 0x08, 0x08, 0x08, 0x7F}, /* 0x48 'H' */
	{0x00, 0x41, 0x7F, 0x41, 0x00}, /* 0x49 'I' */
	{0x20, 0x40, 0x41, 0x3F, 0x01}, /* 0x4A 'J' */
	{0x7F, 0x08, 0x14, 0x22, 0x41}, /* 0x4B 'K' */
	{0x7F, 0x40, 0x40, 0x40, 0x40}, /* 0x4C 'L' */
	{0x7F, 0x02, 0x0C, 0x02, 0x7F}, /* 0x4D 'M' */
	{0x7F, 0x04, 0x08, 0x10, 0x7F}, /* 0x4E 'N' */
	{0x3E, 0x41, 0x41, 0x41, 0x3E}, /* 0x4F 'O' */
	{0x7F, 0x09, 0x09, 0x09, 0x06}, /* 0x50 'P' */
	{0x3E, 0x41, 0x51, 0x21, 0x5E}, /* 0x51 'Q' */
	{0x7F, 0x09, 0x19, 0x29, 0x46}, /* 0x52 'R' */
	{0x46, 0x49, 0x49, 0x49, 0x31}, /* 0x53 'S' */
	{0x01, 0x01, 0x7F, 0x01, 0x01}, /* 0x54 'T' */
	{0x3F, 0x40, 0x40, 0x40, 0x3F}, /* 0x55 'U' */
	{0x1F, 0x20, 0x40, 0x20, 0x1F}, /* 0x56 'V' */
	{0x3F, 0x40, 0x38, 0x40, 0x3F}, /* 0x57 'W' */
	{0x63, 0x14, 0x08, 0x14, 0x63}, /* 0x58 'X' */
	{0x07, 0x08, 0x70, 0x08, 0x07}, /* 0x59 'Y' */
	{0x61, 0x51, 0x49, 0x45, 0x43}, /* 0x5A 'Z' */
	{0x00, 0x7F, 0x41, 0x41, 0x00}, /* 0x5B '[' */
	{0x02, 0x04, 0x08, 0x10, 0x20}, /* 0x5C '\' */
	{0x00, 0x41, 0x41, 0x7F, 0x00}, /* 0x5D ']' */
	{0x04, 0x02, 0x01, 0x02, 0x04}, /* 0x5E '^' */
	{0x40, 0x40, 0x40, 0x40, 0x40}, /* 0x5F '_' */
};

static int oled_write_cmd(uint8_t cmd)
{
	uint8_t buf[2] = {0x00U, cmd};
	return i2c_write(oled_i2c, buf, sizeof(buf), oled_addr);
}

static int oled_write_data(const uint8_t *data, size_t len)
{
	uint8_t tx[1U + OLED_I2C_CHUNK_BYTES];
	tx[0] = 0x40U;

	size_t offset = 0U;
	while (offset < len) {
		size_t chunk = MIN(len - offset, OLED_I2C_CHUNK_BYTES);
		memcpy(&tx[1], &data[offset], chunk);
		int ret = i2c_write(oled_i2c, tx, 1U + chunk, oled_addr);
		if (ret != 0) {
			return ret;
		}
		offset += chunk;
	}
	return 0;
}

static int oled_set_page_col(uint8_t page, uint8_t col)
{
	int ret = oled_write_cmd((uint8_t)(0xB0U | (page & 0x07U)));
	if (ret != 0) {
		return ret;
	}
	ret = oled_write_cmd((uint8_t)(0x00U | (col & 0x0FU)));
	if (ret != 0) {
		return ret;
	}
	return oled_write_cmd((uint8_t)(0x10U | ((col >> 4U) & 0x0FU)));
}

static int oled_clear_full_gdram(void)
{
	uint8_t zeros[OLED_MAX_RAM_COLS];
	memset(zeros, 0, sizeof(zeros));

	for (uint8_t page = 0U; page < OLED_PAGES; page++) {
		int ret = oled_set_page_col(page, 0U);
		if (ret != 0) {
			return ret;
		}
		ret = oled_write_data(zeros, sizeof(zeros));
		if (ret != 0) {
			return ret;
		}
	}
	return 0;
}

static void fb_set_pixel(uint8_t x, uint8_t y)
{
	if (x >= OLED_WIDTH || y >= OLED_HEIGHT) {
		return;
	}
	fb[y >> 3U][x] |= (uint8_t)BIT(y & 0x07U);
}

static void fb_fill_rect(uint8_t x, uint8_t y, uint8_t w, uint8_t h)
{
	for (uint8_t dy = 0U; dy < h; dy++) {
		for (uint8_t dx = 0U; dx < w; dx++) {
			fb_set_pixel((uint8_t)(x + dx), (uint8_t)(y + dy));
		}
	}
}

static void fb_draw_char(uint8_t x, uint8_t y, char c)
{
	if (c >= 'a' && c <= 'z') {
		c = (char)(c - 'a' + 'A');
	}
	if (c < 0x20 || c > 0x5F) {
		c = '?';
	}
	const uint8_t *glyph = font5x7[(uint8_t)(c - 0x20)];
	for (uint8_t col = 0U; col < 5U; col++) {
		uint8_t bits = glyph[col];
		for (uint8_t row = 0U; row < 7U; row++) {
			if ((bits & BIT(row)) != 0U) {
				fb_set_pixel((uint8_t)(x + col), (uint8_t)(y + row));
			}
		}
	}
}

static void fb_draw_str(uint8_t x, uint8_t y, const char *s)
{
	uint8_t cur_x = x;
	while (*s != '\0' && (cur_x + 5U) < OLED_WIDTH) {
		fb_draw_char(cur_x, y, *s);
		cur_x = (uint8_t)(cur_x + 6U);
		s++;
	}
}

/* Crisp 11x19 7-segment clock digit renderer (segments A..G, thickness 2 px) */
static void fb_draw_clock_digit(uint8_t x, uint8_t y, uint8_t digit)
{
	/* Bitmask: bit0=A(top), bit1=B(top-right), bit2=C(bot-right),
	 *          bit3=D(bot), bit4=E(bot-left),  bit5=F(top-left), bit6=G(mid)
	 */
	static const uint8_t seg_map[10] = {
		0x3FU, /* 0 */
		0x06U, /* 1 */
		0x5BU, /* 2 */
		0x4FU, /* 3 */
		0x66U, /* 4 */
		0x6DU, /* 5 */
		0x7DU, /* 6 */
		0x07U, /* 7 */
		0x7FU, /* 8 */
		0x6FU, /* 9 */
	};
	if (digit > 9U) {
		return;
	}
	uint8_t m = seg_map[digit];
	if (m & BIT(0)) {
		fb_fill_rect((uint8_t)(x + 2U), y, 7U, 2U); /* A */
	}
	if (m & BIT(1)) {
		fb_fill_rect((uint8_t)(x + 9U), (uint8_t)(y + 2U), 2U, 7U); /* B */
	}
	if (m & BIT(2)) {
		fb_fill_rect((uint8_t)(x + 9U), (uint8_t)(y + 10U), 2U, 7U); /* C */
	}
	if (m & BIT(3)) {
		fb_fill_rect((uint8_t)(x + 2U), (uint8_t)(y + 17U), 7U, 2U); /* D */
	}
	if (m & BIT(4)) {
		fb_fill_rect(x, (uint8_t)(y + 10U), 2U, 7U); /* E */
	}
	if (m & BIT(5)) {
		fb_fill_rect(x, (uint8_t)(y + 2U), 2U, 7U); /* F */
	}
	if (m & BIT(6)) {
		fb_fill_rect((uint8_t)(x + 2U), (uint8_t)(y + 8U), 7U, 3U); /* G */
	}
}

static void fb_draw_clock_colon(uint8_t x, uint8_t y, bool visible)
{
	if (!visible) {
		return;
	}
	fb_fill_rect((uint8_t)(x + 1U), (uint8_t)(y + 5U), 2U, 3U);
	fb_fill_rect((uint8_t)(x + 1U), (uint8_t)(y + 12U), 2U, 3U);
}

int oled_display_init(void)
{
	if (!device_is_ready(oled_i2c)) {
		LOG_ERR("OLED I2C21 controller is not ready");
		return -ENODEV;
	}

	/* Allow OLED charge pump / VDD to stabilize after power-on */
	k_msleep(20);

	const uint8_t candidate_addrs[] = {0x3CU, 0x3DU};
	uint8_t status_byte = 0U;
	int ret = -ENODEV;

	for (size_t i = 0U; i < ARRAY_SIZE(candidate_addrs); i++) {
		uint8_t probe_cmd[2] = {0x00U, 0xE3U}; /* NOP command */
		ret = i2c_write(oled_i2c, probe_cmd, sizeof(probe_cmd), candidate_addrs[i]);
		if (ret == 0) {
			oled_addr = candidate_addrs[i];
			(void)i2c_read(oled_i2c, &status_byte, 1U, oled_addr);
			break;
		}
	}

	if (ret != 0) {
		char found_list[48] = "none";
		size_t pos = 0U;
		for (uint8_t addr = 0x08U; addr <= 0x77U; addr++) {
			uint8_t dummy = 0U;
			if (i2c_read(oled_i2c, &dummy, 1U, addr) == 0) {
				int n = snprintk(&found_list[pos], sizeof(found_list) - pos,
						 "%s0x%02x", (pos == 0U) ? "" : ",", addr);
				if (n > 0 && (pos + (size_t)n) < sizeof(found_list)) {
					pos += (size_t)n;
				}
			}
		}
		oled_ready = false;
		LOG_ERR("OLED_INIT FAIL: no ACK at 0x3C/0x3D (%d); I2C21 active addrs=[%s]",
			ret, found_list);
		return ret;
	}

	/* SH1106 status register low nibble ID is 0x08 (132-col RAM -> offset 2); SSD1306 is 128-col -> offset 0 */
	oled_col_offset = ((status_byte & 0x0FU) == 0x08U) ? 2U : 0U;

	/* Page-Addressing init sequence compatible with both SSD1306 and SH1106 */
	static const uint8_t init_cmds_common_pre[] = {
		0xAEU,       /* Display OFF */
		0xD5U, 0x80U,/* Clock divide ratio / oscillator freq */
		0xA8U, 0x3FU,/* Multiplex ratio = 64 (1/64 duty) */
		0xD3U, 0x00U,/* Display offset = 0 */
		0x40U,       /* Start line = 0 */
	};
	static const uint8_t init_cmds_ssd1306_pump[] = {
		0x8DU, 0x14U,/* Enable SSD1306 internal charge pump */
		0x20U, 0x02U,/* Memory Addressing Mode = Page Addressing Mode */
	};
	static const uint8_t init_cmds_sh1106_pump[] = {
		0xADU, 0x8BU,/* Enable SH1106 internal DC-DC */
	};
	static const uint8_t init_cmds_common_post[] = {
		0xA1U,       /* Segment re-map: column 127 mapped to SEG0 */
		0xC8U,       /* COM output scan direction: remapped */
		0xDAU, 0x12U,/* COM pins hardware configuration: alternative, 128x64 */
		0x81U, 0xCFU,/* Contrast = 0xCF */
		0xD9U, 0xF1U,/* Pre-charge period */
		0xDBU, 0x40U,/* VCOMH deselect level */
		0xA4U,       /* Entire display ON follows RAM */
		0xA6U,       /* Normal display (non-inverted) */
	};

	for (size_t i = 0U; i < ARRAY_SIZE(init_cmds_common_pre); i++) {
		ret = oled_write_cmd(init_cmds_common_pre[i]);
		if (ret != 0) {
			oled_ready = false;
			return ret;
		}
	}
	if (oled_col_offset == 2U) {
		for (size_t i = 0U; i < ARRAY_SIZE(init_cmds_sh1106_pump); i++) {
			ret = oled_write_cmd(init_cmds_sh1106_pump[i]);
			if (ret != 0) {
				oled_ready = false;
				return ret;
			}
		}
	} else {
		for (size_t i = 0U; i < ARRAY_SIZE(init_cmds_ssd1306_pump); i++) {
			ret = oled_write_cmd(init_cmds_ssd1306_pump[i]);
			if (ret != 0) {
				oled_ready = false;
				return ret;
			}
		}
	}
	for (size_t i = 0U; i < ARRAY_SIZE(init_cmds_common_post); i++) {
		ret = oled_write_cmd(init_cmds_common_post[i]);
		if (ret != 0) {
			oled_ready = false;
			LOG_ERR("OLED init command 0x%02x failed: %d", init_cmds_common_post[i], ret);
			return ret;
		}
	}

	ret = oled_clear_full_gdram();
	if (ret != 0) {
		oled_ready = false;
		LOG_ERR("OLED GDRAM clear failed: %d", ret);
		return ret;
	}

	ret = oled_write_cmd(0xAFU); /* Display ON */
	if (ret != 0) {
		oled_ready = false;
		LOG_ERR("OLED display-on failed: %d", ret);
		return ret;
	}

	first_frame = true;
	oled_ready = true;
	LOG_INF("OLED_INIT PASS: addr=0x%02x status=0x%02x col_offset=%u (%s)",
		oled_addr, status_byte, oled_col_offset,
		oled_col_offset == 2U ? "SH1106-132x64" : "SSD1306-128x64");
	return 0;
}

bool oled_display_is_ready(void)
{
	return oled_ready;
}

uint8_t oled_display_get_i2c_addr(void)
{
	return oled_ready ? oled_addr : 0U;
}

void oled_display_set_rec_mode(uint8_t mode)
{
	if (mode > (uint8_t)OLED_REC_MODE_MINIMAL) {
		mode = (uint8_t)OLED_REC_MODE_NORMAL;
	}
	atomic_set(&oled_rec_mode_state, (atomic_val_t)mode);
}

uint8_t oled_display_get_rec_mode(void)
{
	return (uint8_t)atomic_get(&oled_rec_mode_state);
}

char oled_display_get_rec_mode_char(void)
{
	switch (oled_display_get_rec_mode()) {
	case OLED_REC_MODE_PAUSED:
		return 'B';
	case OLED_REC_MODE_MINIMAL:
		return 'C';
	default:
		return 'A';
	}
}

void oled_display_note_paused_skip(void)
{
	atomic_inc(&oled_paused_skips);
	atomic_inc(&oled_ses_paused_skips);
}

void oled_display_reset_session_diag(void)
{
	atomic_set(&oled_ses_flush_count, 0);
	atomic_set(&oled_ses_dirty_pages_total, 0);
	atomic_set(&oled_ses_dirty_pages_max, 0);
	atomic_set(&oled_ses_max_flush_us, 0);
	atomic_set(&oled_ses_last_flush_us, 0);
	atomic_set(&oled_ses_paused_skips, 0);
}

void oled_display_get_session_diag(struct oled_display_diag *out)
{
	if (out == NULL) {
		return;
	}
	out->rec_mode = oled_display_get_rec_mode();
	out->flush_count = (uint32_t)atomic_get(&oled_ses_flush_count);
	out->dirty_pages_total = (uint32_t)atomic_get(&oled_ses_dirty_pages_total);
	out->dirty_pages_max = (uint32_t)atomic_get(&oled_ses_dirty_pages_max);
	out->max_flush_us = (uint32_t)atomic_get(&oled_ses_max_flush_us);
	out->last_flush_us = (uint32_t)atomic_get(&oled_ses_last_flush_us);
	out->paused_skips = (uint32_t)atomic_get(&oled_ses_paused_skips);
}

void oled_display_get_diag(struct oled_display_diag *out)
{
	if (out == NULL) {
		return;
	}
	out->rec_mode = oled_display_get_rec_mode();
	out->flush_count = (uint32_t)atomic_get(&oled_flush_count);
	out->dirty_pages_total = (uint32_t)atomic_get(&oled_dirty_pages_total);
	out->dirty_pages_max = (uint32_t)atomic_get(&oled_dirty_pages_max);
	out->max_flush_us = (uint32_t)atomic_get(&oled_max_flush_us);
	out->last_flush_us = (uint32_t)atomic_get(&oled_last_flush_us);
	out->paused_skips = (uint32_t)atomic_get(&oled_paused_skips);
}

static int oled_flush_dirty_pages(void)
{
	const uint32_t start_cyc = k_cycle_get_32();
	uint32_t dirty_pages = 0U;

	for (uint8_t page = 0U; page < OLED_PAGES; page++) {
		if (!first_frame && memcmp(fb[page], prev_fb[page], OLED_WIDTH) == 0) {
			continue;
		}
		int ret = oled_set_page_col(page, oled_col_offset);
		if (ret == 0) {
			ret = oled_write_data(fb[page], OLED_WIDTH);
		}
		if (ret != 0) {
			LOG_WRN("OLED I2C flush error on page %u: %d", page, ret);
			oled_ready = false;
			return ret;
		}
		memcpy(prev_fb[page], fb[page], OLED_WIDTH);
		dirty_pages++;
	}

	first_frame = false;
	if (dirty_pages > 0U) {
		const uint32_t elapsed_us = k_cyc_to_us_floor32(k_cycle_get_32() - start_cyc);
		atomic_inc(&oled_flush_count);
		atomic_add(&oled_dirty_pages_total, (atomic_val_t)dirty_pages);
		oled_update_max(&oled_dirty_pages_max, dirty_pages);
		atomic_set(&oled_last_flush_us, (atomic_val_t)elapsed_us);
		oled_update_max(&oled_max_flush_us, elapsed_us);
		atomic_inc(&oled_ses_flush_count);
		atomic_add(&oled_ses_dirty_pages_total, (atomic_val_t)dirty_pages);
		oled_update_max(&oled_ses_dirty_pages_max, dirty_pages);
		atomic_set(&oled_ses_last_flush_us, (atomic_val_t)elapsed_us);
		oled_update_max(&oled_ses_max_flush_us, elapsed_us);
	}
	return 0;
}

static void format_cms2_1dp(char *out, size_t cap, int16_t cms2)
{
	int32_t tenths = ((cms2 >= 0) ? (cms2 + 5) : (cms2 - 5)) / 10;
	char sign = (tenths < 0) ? '-' : '+';
	int32_t abs_t = (tenths < 0) ? -tenths : tenths;
	snprintk(out, cap, "%c%d.%d", sign, (int)(abs_t / 10), (int)(abs_t % 10));
}

int oled_display_render(const struct oled_watch_view *view)
{
	if (view == NULL) {
		return -EINVAL;
	}
	if (!oled_ready) {
		return -ENODEV;
	}

	memset(fb, 0, sizeof(fb));

	/* Row 0 (y=0..7): trusted date/time source or explicit unsynced state */
	char top_line[24];
	if (view->clock_time_valid) {
		snprintk(top_line, sizeof(top_line), "%02u/%02u/%04u %s %s",
			 view->day, view->month, view->year,
			 view->gps_time_synced ? "GPS" : "RTC",
			 view->ble_connected ? "BLE*" : "ADV ");
	} else {
		snprintk(top_line, sizeof(top_line), "RTC UNSYNC %s",
			 view->ble_connected ? "BLE*" : "ADV");
	}
	fb_draw_str(4U, 0U, top_line);

	/* Rows 1..3 (y=10..28): Big 7-segment HH:MM:SS clock centered across x=14..113 */
	if (!view->clock_time_valid) {
		fb_draw_str(34U, 18U, "WAIT SYNC");
	} else {
		const uint8_t clk_y = 10U;
		uint8_t cx = 14U;
		fb_draw_clock_digit(cx, clk_y, (uint8_t)((view->hour / 10U) % 10U));
		cx = (uint8_t)(cx + 14U);
		fb_draw_clock_digit(cx, clk_y, (uint8_t)(view->hour % 10U));
		cx = (uint8_t)(cx + 13U);
		fb_draw_clock_colon(cx, clk_y, true);
		cx = (uint8_t)(cx + 7U);
		fb_draw_clock_digit(cx, clk_y, (uint8_t)((view->minute / 10U) % 10U));
		cx = (uint8_t)(cx + 14U);
		fb_draw_clock_digit(cx, clk_y, (uint8_t)(view->minute % 10U));
		cx = (uint8_t)(cx + 13U);
		fb_draw_clock_colon(cx, clk_y, (view->second & 1U) == 0U);
		cx = (uint8_t)(cx + 7U);
		fb_draw_clock_digit(cx, clk_y, (uint8_t)((view->second / 10U) % 10U));
		cx = (uint8_t)(cx + 14U);
		fb_draw_clock_digit(cx, clk_y, (uint8_t)(view->second % 10U));
	}

	/* Horizontal divider at y=32 */
	fb_fill_rect(3U, 32U, 122U, 1U);

	/* Sensor Line 1 (y=36..42): BMI260 status & live X/Y/Z acceleration (m/s^2) */
	char bmi_line[32];
	if (view->bmi_ready) {
		char sx[8], sy[8], sz[8];
		format_cms2_1dp(sx, sizeof(sx), view->ax_cms2);
		format_cms2_1dp(sy, sizeof(sy), view->ay_cms2);
		format_cms2_1dp(sz, sizeof(sz), view->az_cms2);
		snprintk(bmi_line, sizeof(bmi_line), "BMI:OK %s %s %s", sx, sy, sz);
	} else {
		snprintk(bmi_line, sizeof(bmi_line), "BMI260:ERR (%d)", view->bmi_err);
	}
	fb_draw_str(4U, 36U, bmi_line);

	/* Sensor Line 2 reports satellites used (U) separately from visible (V). */
	char gps_line[24];
	char visible[4] = "--";
	if (view->gps_satellites_visible_valid) {
		snprintk(visible, sizeof(visible), "%02u", view->gps_satellites_visible);
	}
	const char *position = view->gps_position_stale ? "P*" : "P";
	if (!view->gps_fix_fresh) {
		snprintk(gps_line, sizeof(gps_line), "GPS STALE %02uU/%sV %s",
			 view->gps_satellites_used,
			 visible, position);
	} else if (view->gps_has_fix) {
		snprintk(gps_line, sizeof(gps_line), "GPS Q%u %02uU/%sV %s",
			 view->gps_fix_quality, view->gps_satellites_used, visible, position);
	} else if (view->gps_valid_nmea > 0U && view->gps_antenna_open) {
		snprintk(gps_line, sizeof(gps_line), "GPS NO ANTENNA");
	} else if (view->gps_fix_fresh) {
		snprintk(gps_line, sizeof(gps_line), "GPS NOFIX %02uU/%sV %s",
			 view->gps_satellites_used, visible, position);
	} else if (view->gps_rx_bytes > 0U) {
		snprintk(gps_line, sizeof(gps_line), "GPS UART RX...");
	} else {
		snprintk(gps_line, sizeof(gps_line), "GPS WAIT UART...");
	}
	fb_draw_str(4U, 46U, gps_line);

	/* Sensor Line 3 (y=56..62): Ground speed and min/km pace. */
	char speed_line[24];
	if (view->gps_speed_valid && view->gps_has_fix && !view->gps_position_stale) {
		const uint32_t speed_tenths_kmh =
			((uint32_t)view->gps_speed_cms * 36U + 50U) / 100U;
		const uint32_t pace_seconds_km =
			(view->gps_speed_cms == 0U) ? UINT32_MAX :
			(100000U + (view->gps_speed_cms / 2U)) / view->gps_speed_cms;
		if ((pace_seconds_km == UINT32_MAX) || (pace_seconds_km > 5999U)) {
			snprintk(speed_line, sizeof(speed_line), "%u.%u km/h --:--/km",
				(unsigned int)(speed_tenths_kmh / 10U),
				(unsigned int)(speed_tenths_kmh % 10U));
		} else {
			snprintk(speed_line, sizeof(speed_line), "%u.%u km/h %02u:%02u/km",
				(unsigned int)(speed_tenths_kmh / 10U),
				(unsigned int)(speed_tenths_kmh % 10U),
				(unsigned int)(pace_seconds_km / 60U),
				(unsigned int)(pace_seconds_km % 60U));
		}
	} else {
		snprintk(speed_line, sizeof(speed_line), "--.- km/h --:--/km");
	}
	fb_draw_str(4U, 56U, speed_line);

	/* Flush only dirty pages over I2C21 for fast, low-overhead refresh */
	return oled_flush_dirty_pages();
}

int oled_display_render_minimal(const struct oled_watch_view *view)
{
	if (view == NULL) {
		return -EINVAL;
	}
	if (!oled_ready) {
		return -ENODEV;
	}

	memset(fb, 0, sizeof(fb));

	/* Page 0 only (y=0..7) updates every 1 s; pages 1..7 clear once at mode entry. */
	char line0[24];
	if (view->clock_time_valid) {
		snprintk(line0, sizeof(line0), "REC %02u:%02u:%02u C",
			 view->hour, view->minute, view->second);
	} else {
		snprintk(line0, sizeof(line0), "REC %06u C",
			 (unsigned int)(view->bmi_samples % 1000000U));
	}
	fb_draw_str(4U, 0U, line0);
	fb_draw_str(4U, 16U, "OLED MINIMAL");

	return oled_flush_dirty_pages();
}

int oled_display_render_recording(uint16_t session_id, const struct oled_watch_view *view)
{
	if (!oled_ready) {
		return -ENODEV;
	}

	memset(fb, 0, sizeof(fb));

	char top_line[24];
	if (view != NULL && view->clock_time_valid) {
		snprintk(top_line, sizeof(top_line), "REC #%u %02u:%02u:%02u",
			 (unsigned int)session_id,
			 view->hour, view->minute, view->second);
	} else {
		snprintk(top_line, sizeof(top_line), "REC #%u  ACTIVE",
			 (unsigned int)session_id);
	}
	fb_draw_str(4U, 0U, top_line);
	fb_fill_rect(3U, 12U, 122U, 1U);
	fb_draw_str(12U, 24U, "RECORDING 200HZ");
	fb_draw_str(12U, 38U, "OLED I2C PAUSED");
	fb_draw_str(16U, 52U, "STOP ON PHONE");

	return oled_flush_dirty_pages();
}
