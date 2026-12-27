#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/util.h>

#include "diagnostics/ble_diag.h"
#include "drivers/oled_display.h"
#include "services/ble_protocol.h"
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
#include "services/ble_stream.h"
#endif

LOG_MODULE_REGISTER(watch_clock_ble, LOG_LEVEL_INF);

#define WATCH_CLOCK_UUID_SERVICE \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef0)
#define WATCH_CLOCK_UUID_BUTTON \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef1)
#define WATCH_CLOCK_UUID_LED \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef2)
#define WATCH_CLOCK_UUID_BMI260 \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef3)
#define WATCH_CLOCK_UUID_GPS_NMEA \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef4)
#define WATCH_CLOCK_UUID_STATUS \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef5)
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
#define WATCH_CLOCK_UUID_STREAM \
	BT_UUID_128_ENCODE(0x12345678, 0x1234, 0x5678, 0x1234, 0x56789abcdef6)
#endif

#define WATCH_CLOCK_BMI_PAYLOAD_SIZE 12U
#define WATCH_CLOCK_NMEA_CAPACITY 128U
#define WATCH_CLOCK_STATUS_CAPACITY 160U
#if CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 2
#define WATCH_CLOCK_ACCEL_LSB_PER_G 16384
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 4
#define WATCH_CLOCK_ACCEL_LSB_PER_G 8192
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 8
#define WATCH_CLOCK_ACCEL_LSB_PER_G 4096
#elif CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G == 16
#define WATCH_CLOCK_ACCEL_LSB_PER_G 2048
#else
#error "Unsupported WATCH_CLOCK_BMI260_ACCEL_RANGE_G"
#endif

#if CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 500
#define WATCH_CLOCK_GYRO_LSB_PER_RAD_S 3755
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 1000
#define WATCH_CLOCK_GYRO_LSB_PER_RAD_S 1877
#elif CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS == 2000
#define WATCH_CLOCK_GYRO_LSB_PER_RAD_S 939
#else
#error "Unsupported WATCH_CLOCK_BMI260_GYRO_RANGE_DPS"
#endif
#define WATCH_CLOCK_MILLI_PER_UNIT 100

static struct bt_uuid_128 service_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_SERVICE);
static struct bt_uuid_128 button_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_BUTTON);
static struct bt_uuid_128 led_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_LED);
static struct bt_uuid_128 bmi260_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_BMI260);
static struct bt_uuid_128 gps_nmea_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_GPS_NMEA);
static struct bt_uuid_128 status_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_STATUS);
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
static struct bt_uuid_128 stream_uuid = BT_UUID_INIT_128(WATCH_CLOCK_UUID_STREAM);
#endif

static const struct bt_gatt_attr *ctrl_val_attr;
static const struct bt_gatt_attr *bmi_val_attr;
static const struct bt_gatt_attr *gps_val_attr;
static const struct bt_gatt_attr *status_val_attr;
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
static const struct bt_gatt_attr *stream_val_attr;
#endif

static K_MUTEX_DEFINE(state_mutex);
static struct bt_conn *current_conn;
static struct bt_gatt_exchange_params mtu_exchange_params;
static uint8_t bmi_payload[WATCH_CLOCK_BMI_PAYLOAD_SIZE];
static uint8_t latest_nmea[WATCH_CLOCK_NMEA_CAPACITY] = "WAITING_NMEA";
static uint16_t latest_nmea_length = 12U;
static uint8_t status_payload[WATCH_CLOCK_STATUS_CAPACITY];
static uint16_t status_payload_length;
static uint32_t gps_received_bytes;
static struct gps_nmea_status gps_state;
static bool bmi_initialized;
static int bmi_init_result = -EINPROGRESS;
static uint32_t bmi_sample_count;
static bool oled_ready_state;
static struct k_sem *main_wake_sem;

#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
static void wake_main_loop(void)
{
	if (main_wake_sem != NULL) {
		k_sem_give(main_wake_sem);
	}
}
#endif
static uint8_t oled_i2c_address;
static uint8_t clock_hh;
static uint8_t clock_mm;
static uint8_t clock_ss;
static bool pending_time_set;
static uint8_t pending_hh;
static uint8_t pending_mm;
static uint8_t pending_ss;
static uint32_t button_count;
static uint8_t virtual_led_state;
static atomic_t bmi_notify_enabled;
static atomic_t gps_notify_enabled;
static atomic_t status_notify_enabled;
static atomic_t ctrl_notify_enabled;

#define CTRL_RSP_RETRY_CAP 4U
#define CTRL_RSP_MAX_BYTES 48U
#define CTRL_RSP_RETRY_INTERVAL_MS 15U
#define CTRL_RSP_RETRY_MAX_ATTEMPTS 20U

struct ctrl_rsp_retry_slot {
	uint8_t data[CTRL_RSP_MAX_BYTES];
	uint16_t len;
	uint8_t attempts;
};

static struct ctrl_rsp_retry_slot ctrl_retry_slots[CTRL_RSP_RETRY_CAP];
static uint8_t ctrl_retry_head;
static uint8_t ctrl_retry_tail;
static uint8_t ctrl_retry_count;
static struct k_spinlock ctrl_retry_lock;
static void ctrl_retry_work_handler(struct k_work *work);
static K_WORK_DELAYABLE_DEFINE(ctrl_retry_work, ctrl_retry_work_handler);

static struct bt_conn *acquire_current_conn(void)
{
	struct bt_conn *conn = NULL;
	k_mutex_lock(&state_mutex, K_FOREVER);
	if (current_conn != NULL) {
		conn = bt_conn_ref(current_conn);
	}
	k_mutex_unlock(&state_mutex);
	return conn;
}

static bool ctrl_retry_is_transient_err(int ret)
{
	return (ret == -ENOMEM) || (ret == -ENOBUFS) || (ret == -EAGAIN);
}

static int ctrl_try_notify_once(const void *data, uint16_t length)
{
	if (atomic_get(&ctrl_notify_enabled) == 0 || ctrl_val_attr == NULL) {
		return -EACCES;
	}
	struct bt_conn *conn = acquire_current_conn();
	if (conn == NULL) {
		return -ENOTCONN;
	}
	int ret = 0;
	const uint16_t mtu = bt_gatt_get_mtu(conn);
	if (mtu <= BLE_ATT_OVERHEAD_BYTES ||
	    (mtu - BLE_ATT_OVERHEAD_BYTES) < length) {
		ret = -EMSGSIZE;
	} else {
		ret = bt_gatt_notify(conn, ctrl_val_attr, data, length);
	}
	bt_conn_unref(conn);
	return ret;
}

static void ctrl_retry_clear(void)
{
	(void)k_work_cancel_delayable(&ctrl_retry_work);
	k_spinlock_key_t key = k_spin_lock(&ctrl_retry_lock);
	ctrl_retry_head = 0U;
	ctrl_retry_tail = 0U;
	ctrl_retry_count = 0U;
	k_spin_unlock(&ctrl_retry_lock, key);
}

static int ctrl_retry_enqueue(const void *data, uint16_t length)
{
	if (length == 0U || length > CTRL_RSP_MAX_BYTES) {
		return -EMSGSIZE;
	}
	k_spinlock_key_t key = k_spin_lock(&ctrl_retry_lock);
	if (ctrl_retry_count >= CTRL_RSP_RETRY_CAP) {
		k_spin_unlock(&ctrl_retry_lock, key);
		return -ENOSPC;
	}
	struct ctrl_rsp_retry_slot *slot = &ctrl_retry_slots[ctrl_retry_tail];
	memcpy(slot->data, data, length);
	slot->len = length;
	slot->attempts = 0U;
	ctrl_retry_tail = (uint8_t)((ctrl_retry_tail + 1U) % CTRL_RSP_RETRY_CAP);
	ctrl_retry_count++;
	k_spin_unlock(&ctrl_retry_lock, key);
	(void)k_work_reschedule(&ctrl_retry_work, K_MSEC(CTRL_RSP_RETRY_INTERVAL_MS));
	return 0;
}

static void ctrl_retry_work_handler(struct k_work *work)
{
	ARG_UNUSED(work);
	while (true) {
		struct ctrl_rsp_retry_slot snap;
		bool has_item = false;
		k_spinlock_key_t key = k_spin_lock(&ctrl_retry_lock);
		if (ctrl_retry_count > 0U) {
			snap = ctrl_retry_slots[ctrl_retry_head];
			has_item = true;
		}
		k_spin_unlock(&ctrl_retry_lock, key);
		if (!has_item) {
			break;
		}

		const int ret = ctrl_try_notify_once(snap.data, snap.len);
		if (ret == 0) {
			key = k_spin_lock(&ctrl_retry_lock);
			if (ctrl_retry_count > 0U) {
				ctrl_retry_head = (uint8_t)((ctrl_retry_head + 1U) % CTRL_RSP_RETRY_CAP);
				ctrl_retry_count--;
			}
			k_spin_unlock(&ctrl_retry_lock, key);
			continue;
		}

		if (ctrl_retry_is_transient_err(ret) &&
		    (snap.attempts + 1U) < CTRL_RSP_RETRY_MAX_ATTEMPTS) {
			key = k_spin_lock(&ctrl_retry_lock);
			if (ctrl_retry_count > 0U) {
				ctrl_retry_slots[ctrl_retry_head].attempts++;
			}
			k_spin_unlock(&ctrl_retry_lock, key);
			(void)k_work_reschedule(&ctrl_retry_work,
						K_MSEC(CTRL_RSP_RETRY_INTERVAL_MS));
			break;
		}

		LOG_WRN("CTRL RSP retry exhausted (len=%u err=%d attempts=%u)",
			snap.len, ret, snap.attempts + 1U);
		key = k_spin_lock(&ctrl_retry_lock);
		if (ctrl_retry_count > 0U) {
			ctrl_retry_head = (uint8_t)((ctrl_retry_head + 1U) % CTRL_RSP_RETRY_CAP);
			ctrl_retry_count--;
		}
		k_spin_unlock(&ctrl_retry_lock, key);
	}
}

static int ctrl_send_rsp(const void *data, uint16_t length)
{
	k_spinlock_key_t key = k_spin_lock(&ctrl_retry_lock);
	const bool queue_busy = (ctrl_retry_count > 0U);
	k_spin_unlock(&ctrl_retry_lock, key);
	if (queue_busy) {
		return ctrl_retry_enqueue(data, length);
	}
	int ret = ctrl_try_notify_once(data, length);
	if (ctrl_retry_is_transient_err(ret)) {
		if (ctrl_retry_enqueue(data, length) == 0) {
			return 0;
		}
	}
	return ret;
}

static void ctrl_send_ack(uint8_t opcode, int16_t status, uint16_t session_id,
			  uint8_t label_id, uint32_t applied_seq)
{
	struct ble_ctrl_ack_pkt ack = {
		.rsp_type = BLE_RSP_CMD_ACK,
		.cmd_opcode = opcode,
		.status = status,
		.session_id = session_id,
		.label_id = label_id,
		.reserved = 0U,
		.applied_seq = applied_seq,
		.applied_t_ms = k_uptime_get_32(),
	};
	int ret = ctrl_send_rsp(&ack, sizeof(ack));
	if (ret != 0 && ret != -EACCES) {
		LOG_WRN("CTRL ACK notify failed (op=0x%02x err=%d)", opcode, ret);
	}
}

static void ctrl_send_session_meta(uint16_t session_id, uint64_t start_sample_idx)
{
	struct bt_conn *conn = acquire_current_conn();
	const uint16_t mtu = (conn != NULL) ? bt_gatt_get_mtu(conn) : 0U;
	if (conn != NULL) {
		bt_conn_unref(conn);
	}

#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	const uint16_t ring_cap = (uint16_t)CONFIG_WATCH_CLOCK_BLE_STREAM_SLOTS;
#else
	const uint16_t ring_cap = 0U;
#endif
	struct ble_session_meta_pkt meta;
	ble_session_meta_init_default(&meta, session_id,
				      (uint16_t)CONFIG_WATCH_CLOCK_BMI260_ODR_HZ,
				      ring_cap,
				      mtu, BLE_PHY_MODE_UNKNOWN,
				      start_sample_idx);
	(void)ble_session_meta_set_imu_scaling(
		&meta,
		(uint8_t)CONFIG_WATCH_CLOCK_BMI260_ACCEL_RANGE_G,
		(uint16_t)CONFIG_WATCH_CLOCK_BMI260_GYRO_RANGE_DPS);
	int ret = ctrl_send_rsp(&meta, sizeof(meta));
	if (ret != 0 && ret != -EACCES) {
		LOG_WRN("CTRL SESSION_META notify failed (sid=%u err=%d)", session_id, ret);
	}
}

#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
#define BLE_STREAM_TX_THREAD_STACK_SIZE 2048
#define BLE_STREAM_TX_THREAD_PRIORITY K_PRIO_PREEMPT(5)
#define BLE_STREAM_TX_DONE_TIMEOUT_MS 500
#define BLE_STREAM_STATS_LOG_PERIOD_MS 5000U

static atomic_t stream_notify_enabled;
static atomic_t stream_recording_active;
static atomic_t stream_gps_speed_cms = ATOMIC_INIT(BLE_GPS_SPEED_INVALID);
static struct ble_imu_batch_pkt ble_stream_slots[CONFIG_WATCH_CLOCK_BLE_STREAM_SLOTS];
static struct ble_stream_ctx ble_stream_ctx_inst;
static struct k_spinlock ble_stream_lock;
static K_SEM_DEFINE(ble_tx_kick_sem, 0, 1);
static K_SEM_DEFINE(stream_tx_done_sem, 0, 1);
static atomic_t stream_tx_gen;
static atomic_t stream_tx_completed;
static struct bt_gatt_notify_params stream_notify_params;
static struct ble_imu_batch_pkt ble_tx_pkt_buf;
static uint8_t ble_tx_frag_buf[BLE_IMU_BATCH_PKT_BYTES];
static struct k_spinlock rec_prep_lock;
static bool rec_prep_pending;
static uint16_t rec_prep_sid;
static uint8_t rec_prep_label;
static uint64_t rec_prep_start_ms;

static void ble_tx_thread_entry(void *p1, void *p2, void *p3);
K_THREAD_DEFINE(ble_stream_tx_thread, BLE_STREAM_TX_THREAD_STACK_SIZE,
		ble_tx_thread_entry, NULL, NULL, NULL,
		BLE_STREAM_TX_THREAD_PRIORITY, 0, -1);

static int start_stream_session_now(uint16_t cmd_sid,
				    uint8_t label_id,
				    uint64_t now_ms,
				    uint16_t *rsp_sid_out,
				    uint8_t *rsp_label_out,
				    uint32_t *rsp_seq_out)
{
	k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
	int status = ble_stream_start_session(&ble_stream_ctx_inst, cmd_sid, label_id, now_ms);
	*rsp_sid_out = ble_stream_ctx_inst.session_id;
	*rsp_label_out = ble_stream_ctx_inst.current_label;
	*rsp_seq_out = ble_stream_ctx_inst.next_seq_num;
	k_spin_unlock(&ble_stream_lock, key);
	if (status != 0) {
		return status;
	}

	atomic_set(&stream_recording_active, 1);
	oled_display_reset_session_diag();
	bmi260_notify_session_start(*rsp_sid_out);
	struct bt_conn *conn = acquire_current_conn();
	const uint16_t mtu = (conn != NULL) ? bt_gatt_get_mtu(conn) : 0U;
	if (conn != NULL) {
		bt_conn_unref(conn);
	}
	const uint16_t att_pay = (mtu > BLE_ATT_OVERHEAD_BYTES)
					 ? (mtu - BLE_ATT_OVERHEAD_BYTES)
					 : 0U;
	LOG_INF("BLE_STREAM_START sid=%u label=%u mtu=%u mode=%s ring_cap=%u",
		*rsp_sid_out, *rsp_label_out, mtu,
		(att_pay >= BLE_IMU_BATCH_PKT_BYTES) ? "direct" : "frag",
		CONFIG_WATCH_CLOCK_BLE_STREAM_SLOTS);
	return 0;
}
#endif /* CONFIG_WATCH_CLOCK_BLE_STREAM */

static int handle_ble_ctrl_cmd(const struct ble_ctrl_cmd *cmd)
{
	int status = 0;
	uint16_t rsp_sid = cmd->session_id;
	uint8_t rsp_label = cmd->arg_u8;
	uint32_t rsp_seq = 0U;
	uint64_t start_idx_snap = 0ULL;
	bool send_meta = false;
	bool kick_tx = false;

	switch (cmd->opcode) {
	case BLE_CTRL_CMD_START_SESSION: {
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		if (atomic_get(&stream_notify_enabled) == 0) {
			status = -EACCES;
			LOG_WRN("BLE_STREAM START rejected: STREAM CCC not subscribed");
			break;
		}
		const uint64_t now_ms = (uint64_t)k_uptime_get();
		const bool need_oled_preflush =
			IS_ENABLED(CONFIG_WATCH_CLOCK_MODE_COLLECT) &&
			oled_display_is_ready() &&
			(oled_display_get_rec_mode() == OLED_REC_MODE_PAUSED);
		if (need_oled_preflush) {
			/* Pause any lingering session first so OLED pre-flush finishes before capture starts. */
			bool had_active = false;
			uint16_t prev_sid = 0U;
			k_spinlock_key_t skey = k_spin_lock(&ble_stream_lock);
			if (ble_stream_ctx_inst.state != BLE_STREAM_IDLE) {
				had_active = true;
				prev_sid = ble_stream_ctx_inst.session_id;
				ble_stream_abort_session(&ble_stream_ctx_inst);
			}
			k_spin_unlock(&ble_stream_lock, skey);
			atomic_set(&stream_recording_active, 0);
			if (had_active) {
				bmi260_notify_session_stop(prev_sid);
			}

			k_spinlock_key_t pkey = k_spin_lock(&rec_prep_lock);
			rec_prep_pending = true;
			rec_prep_sid = cmd->session_id;
			rec_prep_label = cmd->arg_u8;
			rec_prep_start_ms = now_ms;
			k_spin_unlock(&rec_prep_lock, pkey);
			wake_main_loop();
			return 0;
		}

		status = start_stream_session_now(cmd->session_id, cmd->arg_u8, now_ms,
						  &rsp_sid, &rsp_label, &rsp_seq);
		send_meta = (status == 0);
#else
		status = -ENOTSUP;
#endif
		break;
	}
	case BLE_CTRL_CMD_SET_LABEL: {
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
		status = ble_stream_set_label(&ble_stream_ctx_inst, cmd->arg_u8);
		rsp_sid = ble_stream_ctx_inst.session_id;
		rsp_label = ble_stream_ctx_inst.current_label;
		rsp_seq = ble_stream_ctx_inst.next_seq_num;
		kick_tx = (ble_stream_ctx_inst.count > 0U);
		k_spin_unlock(&ble_stream_lock, key);
#else
		status = -ENOTSUP;
#endif
		break;
	}
	case BLE_CTRL_CMD_MARK_EVENT: {
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
		status = ble_stream_mark_event(&ble_stream_ctx_inst);
		rsp_sid = ble_stream_ctx_inst.session_id;
		rsp_label = ble_stream_ctx_inst.current_label;
		rsp_seq = ble_stream_ctx_inst.next_seq_num;
		k_spin_unlock(&ble_stream_lock, key);
#else
		status = -ENOTSUP;
#endif
		break;
	}
	case BLE_CTRL_CMD_STOP_SESSION: {
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
		status = ble_stream_request_stop(&ble_stream_ctx_inst);
		rsp_sid = ble_stream_ctx_inst.session_id;
		rsp_label = ble_stream_ctx_inst.current_label;
		rsp_seq = ble_stream_ctx_inst.next_seq_num;
		kick_tx = true;
		k_spin_unlock(&ble_stream_lock, key);
		if (status == 0) {
			bmi260_notify_session_stop(rsp_sid);
		}
#else
		status = -ENOTSUP;
#endif
		break;
	}
	case BLE_CTRL_CMD_GET_INFO: {
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
		rsp_sid = ble_stream_ctx_inst.session_id;
		rsp_label = ble_stream_ctx_inst.current_label;
		rsp_seq = ble_stream_ctx_inst.next_seq_num;
		start_idx_snap = ble_stream_ctx_inst.session_start_sample_index;
		k_spin_unlock(&ble_stream_lock, key);
#else
		rsp_label = 0U;
		rsp_seq = 0U;
		start_idx_snap = 0ULL;
#endif
		send_meta = true;
		break;
	}
	case BLE_CTRL_CMD_ACK_GROUP:
	case BLE_CTRL_CMD_NACK_RANGE:
	case BLE_CTRL_CMD_RESUME_SYNC:
		status = -ENOTSUP;
		break;
	default:
		status = -EINVAL;
		break;
	}

	ctrl_send_ack(cmd->opcode, (int16_t)status, rsp_sid, rsp_label, rsp_seq);
	if (send_meta) {
		ctrl_send_session_meta(rsp_sid, start_idx_snap);
	}
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	if (kick_tx) {
		k_sem_give(&ble_tx_kick_sem);
	}
#else
	ARG_UNUSED(kick_tx);
#endif
	return 0;
}

static void refresh_status_locked(void)
{
	const char *fix = !gps_state.have_fix_state ? "unknown" :
		(gps_state.has_fix ? "reported" : "no-fix");
	const char *bmi = bmi_initialized ? "ready" :
		(bmi_init_result == -EINPROGRESS ? "starting" : "error");
	const char *mode = IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM) ? "COLLECT" : "INFERENCE";
	char oled_buf[12];
	if (oled_ready_state) {
		snprintk(oled_buf, sizeof(oled_buf), "ok(0x%02x)", oled_i2c_address);
	} else {
		snprintk(oled_buf, sizeof(oled_buf), "err");
	}
	int len = snprintk((char *)status_payload, sizeof(status_payload),
			   "TIME=%02u:%02u:%02u;OLED=%s;BMI260=%s,id=%s,samples=%u;GPS=rx%u,valid%u,fix=%s;MODE=%s",
			   clock_hh, clock_mm, clock_ss, oled_buf,
			   bmi, bmi_initialized ? "27" : "--",
			   bmi_sample_count, gps_received_bytes,
			   gps_state.valid_sentences, fix, mode);
	status_payload_length = (uint16_t)MIN(MAX(len, 0), sizeof(status_payload));
}

static ssize_t read_button_count(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				void *buf, uint16_t len, uint16_t offset)
{
	ARG_UNUSED(attr);
	return bt_gatt_attr_read(conn, attr, buf, len, offset,
				 &button_count, sizeof(button_count));
}

static ssize_t read_virtual_led(struct bt_conn *conn,
				const struct bt_gatt_attr *attr,
				void *buf, uint16_t len, uint16_t offset)
{
	ARG_UNUSED(attr);
	return bt_gatt_attr_read(conn, attr, buf, len, offset,
				 &virtual_led_state, sizeof(virtual_led_state));
}

/*
 * Characteristic ...9abcdef2 accepts:
 * - 1 byte: legacy virtual LED control (0x00 / 0x01)
 * - 3 bytes [HH, MM, SS]: manual real-time clock sync from phone (e.g. 0x13 0x20 0x00 -> 19:32:00)
 */
static ssize_t write_virtual_led(struct bt_conn *conn,
				 const struct bt_gatt_attr *attr,
				 const void *buf, uint16_t len,
				 uint16_t offset, uint8_t flags)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(attr);
	ARG_UNUSED(flags);
	if (offset != 0U) {
		return BT_GATT_ERR(BT_ATT_ERR_INVALID_OFFSET);
	}
	const uint8_t *bytes = (const uint8_t *)buf;
	if (len == 1U) {
		virtual_led_state = (bytes[0] != 0U) ? 1U : 0U;
		return len;
	}
	if (len == 2U && (bytes[0] == (uint8_t)'O' || bytes[0] == (uint8_t)'o')) {
		uint8_t mode = (uint8_t)OLED_REC_MODE_NORMAL;
		if (bytes[1] == 1U || bytes[1] == (uint8_t)'1' ||
		    bytes[1] == (uint8_t)'B' || bytes[1] == (uint8_t)'b') {
			mode = (uint8_t)OLED_REC_MODE_PAUSED;
		} else if (bytes[1] == 2U || bytes[1] == (uint8_t)'2' ||
			   bytes[1] == (uint8_t)'C' || bytes[1] == (uint8_t)'c') {
			mode = (uint8_t)OLED_REC_MODE_MINIMAL;
		}
		oled_display_set_rec_mode(mode);
		LOG_INF("OLED_REC_MODE set via BLE: %c", oled_display_get_rec_mode_char());
		return len;
	}
	if (len == 3U && bytes[0] < 24U && bytes[1] < 60U && bytes[2] < 60U) {
		k_mutex_lock(&state_mutex, K_FOREVER);
		pending_hh = bytes[0];
		pending_mm = bytes[1];
		pending_ss = bytes[2];
		pending_time_set = true;
		k_mutex_unlock(&state_mutex);
		LOG_INF("BLE clock sync received: %02u:%02u:%02u", bytes[0], bytes[1], bytes[2]);
		return len;
	}
	if (len == sizeof(struct ble_ctrl_cmd)) {
		struct ble_ctrl_cmd cmd;
		memcpy(&cmd, bytes, sizeof(cmd));
		(void)handle_ble_ctrl_cmd(&cmd);
		return len;
	}
	return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
}

static ssize_t read_bmi260(struct bt_conn *conn,
			   const struct bt_gatt_attr *attr,
			   void *buf, uint16_t len, uint16_t offset)
{
	uint8_t snapshot[WATCH_CLOCK_BMI_PAYLOAD_SIZE];
	k_mutex_lock(&state_mutex, K_FOREVER);
	memcpy(snapshot, bmi_payload, sizeof(snapshot));
	k_mutex_unlock(&state_mutex);
	return bt_gatt_attr_read(conn, attr, buf, len, offset, snapshot, sizeof(snapshot));
}

static ssize_t read_gps_nmea(struct bt_conn *conn,
			     const struct bt_gatt_attr *attr,
			     void *buf, uint16_t len, uint16_t offset)
{
	uint8_t snapshot[WATCH_CLOCK_NMEA_CAPACITY];
	uint16_t snapshot_length;
	k_mutex_lock(&state_mutex, K_FOREVER);
	snapshot_length = latest_nmea_length;
	memcpy(snapshot, latest_nmea, snapshot_length);
	k_mutex_unlock(&state_mutex);
	return bt_gatt_attr_read(conn, attr, buf, len, offset,
				 snapshot, snapshot_length);
}

static ssize_t read_status(struct bt_conn *conn,
			   const struct bt_gatt_attr *attr,
			   void *buf, uint16_t len, uint16_t offset)
{
	uint8_t snapshot[WATCH_CLOCK_STATUS_CAPACITY];
	uint16_t snapshot_length;
	k_mutex_lock(&state_mutex, K_FOREVER);
	refresh_status_locked();
	snapshot_length = status_payload_length;
	memcpy(snapshot, status_payload, snapshot_length);
	k_mutex_unlock(&state_mutex);
	return bt_gatt_attr_read(conn, attr, buf, len, offset,
				 snapshot, snapshot_length);
}

static void bmi_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	atomic_set(&bmi_notify_enabled, value == BT_GATT_CCC_NOTIFY);
}

static void gps_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	atomic_set(&gps_notify_enabled, value == BT_GATT_CCC_NOTIFY);
}

static void status_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	atomic_set(&status_notify_enabled, value == BT_GATT_CCC_NOTIFY);
}

static void ctrl_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	atomic_set(&ctrl_notify_enabled, value == BT_GATT_CCC_NOTIFY);
}

#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
static void stream_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	const bool enabled = (value == BT_GATT_CCC_NOTIFY);
	atomic_set(&stream_notify_enabled, enabled ? 1 : 0);
	if (enabled) {
		k_sem_give(&ble_tx_kick_sem);
	}
}
#endif

static void notify_status(void);

BT_GATT_SERVICE_DEFINE(watch_clock_service,
	BT_GATT_PRIMARY_SERVICE(&service_uuid),
	BT_GATT_CHARACTERISTIC(&button_uuid.uuid,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ, read_button_count, NULL, &button_count),
	BT_GATT_CCC(NULL, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&led_uuid.uuid,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_WRITE | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ | BT_GATT_PERM_WRITE,
			       read_virtual_led, write_virtual_led, &virtual_led_state),
	BT_GATT_CCC(ctrl_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&bmi260_uuid.uuid,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ, read_bmi260, NULL, bmi_payload),
	BT_GATT_CCC(bmi_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&gps_nmea_uuid.uuid,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ, read_gps_nmea, NULL, latest_nmea),
	BT_GATT_CCC(gps_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&status_uuid.uuid,
			       BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ, read_status, NULL, status_payload),
	BT_GATT_CCC(status_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	,
	BT_GATT_CHARACTERISTIC(&stream_uuid.uuid,
			       BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_NONE, NULL, NULL, NULL),
	BT_GATT_CCC(stream_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
#endif
);

static const struct bt_data advertising_data[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR),
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME,
		sizeof(CONFIG_BT_DEVICE_NAME) - 1U),
};

static const struct bt_data scan_response_data[] = {
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, WATCH_CLOCK_UUID_SERVICE),
};

static void adv_restart_work_handler(struct k_work *work)
{
	ARG_UNUSED(work);
	int ret = bt_le_adv_start(BT_LE_ADV_CONN_FAST_2,
				  advertising_data, ARRAY_SIZE(advertising_data),
				  scan_response_data, ARRAY_SIZE(scan_response_data));
	if (ret != 0 && ret != -EALREADY) {
		LOG_WRN("BLE advertising restart returned %d", ret);
	}
}

K_WORK_DEFINE(adv_restart_work, adv_restart_work_handler);

static void mtu_exchange_cb(struct bt_conn *conn, uint8_t err,
			    struct bt_gatt_exchange_params *params)
{
	ARG_UNUSED(params);
	if (err == 0U) {
		LOG_INF("BLE ATT MTU updated to %u bytes", bt_gatt_get_mtu(conn));
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		k_sem_give(&ble_tx_kick_sem);
#endif
	} else {
		LOG_WRN("BLE ATT MTU exchange failed (err %u), current MTU=%u",
			err, bt_gatt_get_mtu(conn));
	}
}

static void on_ble_connected(struct bt_conn *conn, uint8_t err)
{
	if (err != 0U) {
		LOG_ERR("BLE connection failed (err 0x%02x)", err);
		k_work_submit(&adv_restart_work);
		return;
	}
	k_mutex_lock(&state_mutex, K_FOREVER);
	if (current_conn != NULL) {
		bt_conn_unref(current_conn);
	}
	current_conn = bt_conn_ref(conn);
	k_mutex_unlock(&state_mutex);

	LOG_INF("BLE phone connected; requesting larger ATT MTU");
	mtu_exchange_params.func = mtu_exchange_cb;
	int mtu_ret = bt_gatt_exchange_mtu(conn, &mtu_exchange_params);
	if (mtu_ret != 0 && mtu_ret != -EALREADY) {
		LOG_WRN("BLE MTU exchange request returned %d", mtu_ret);
	}
}

static void on_ble_disconnected(struct bt_conn *conn, uint8_t reason)
{
	ARG_UNUSED(conn);
	LOG_INF("BLE disconnected (reason 0x%02x)", reason);
	k_mutex_lock(&state_mutex, K_FOREVER);
	if (current_conn != NULL) {
		bt_conn_unref(current_conn);
		current_conn = NULL;
	}
	k_mutex_unlock(&state_mutex);
	atomic_set(&bmi_notify_enabled, 0);
	atomic_set(&gps_notify_enabled, 0);
	atomic_set(&status_notify_enabled, 0);
	atomic_set(&ctrl_notify_enabled, 0);
	ctrl_retry_clear();
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	atomic_set(&stream_notify_enabled, 0);
	{
		k_spinlock_key_t pkey = k_spin_lock(&rec_prep_lock);
		rec_prep_pending = false;
		k_spin_unlock(&rec_prep_lock, pkey);
	}
	bool had_active = false;
	uint16_t abort_sid = 0U;
	k_spinlock_key_t skey = k_spin_lock(&ble_stream_lock);
	if (ble_stream_ctx_inst.state != BLE_STREAM_IDLE) {
		had_active = true;
		abort_sid = ble_stream_ctx_inst.session_id;
		ble_stream_abort_session(&ble_stream_ctx_inst);
	}
	k_spin_unlock(&ble_stream_lock, skey);
	atomic_set(&stream_recording_active, 0);
	if (had_active) {
		bmi260_notify_session_stop(abort_sid);
		LOG_WRN("BLE_STREAM_ABORT sid=%u reason=disconnect(0x%02x)", abort_sid, reason);
	}
	k_sem_give(&stream_tx_done_sem);
	wake_main_loop();
#endif
	k_work_submit(&adv_restart_work);
}

BT_CONN_CB_DEFINE(watch_clock_conn_callbacks) = {
	.connected = on_ble_connected,
	.disconnected = on_ble_disconnected,
};

static void notify_attr_clamped(const struct bt_gatt_attr *attr,
				const void *data, uint16_t length)
{
	struct bt_conn *conn = NULL;

	k_mutex_lock(&state_mutex, K_FOREVER);
	if (current_conn != NULL) {
		conn = bt_conn_ref(current_conn);
	}
	k_mutex_unlock(&state_mutex);

	if (conn == NULL) {
		return;
	}

	uint16_t mtu = bt_gatt_get_mtu(conn);
	if (mtu > 3U) {
		uint16_t max_payload = mtu - 3U;
		uint16_t send_len = MIN(length, max_payload);
		(void)bt_gatt_notify(conn, attr, data, send_len);
	}
	bt_conn_unref(conn);
}

static void notify_status(void)
{
	uint8_t snapshot[WATCH_CLOCK_STATUS_CAPACITY];
	uint16_t length;
	if (atomic_get(&status_notify_enabled) == 0 || status_val_attr == NULL) {
		return;
	}
	k_mutex_lock(&state_mutex, K_FOREVER);
	refresh_status_locked();
	length = status_payload_length;
	memcpy(snapshot, status_payload, length);
	k_mutex_unlock(&state_mutex);
	notify_attr_clamped(status_val_attr, snapshot, length);
}

static void resolve_service_attrs(void)
{
	for (size_t i = 0U; i < watch_clock_service.attr_count; ++i) {
		const struct bt_gatt_attr *attr = &watch_clock_service.attrs[i];
		if (bt_uuid_cmp(attr->uuid, &led_uuid.uuid) == 0) {
			ctrl_val_attr = attr;
		} else if (bt_uuid_cmp(attr->uuid, &bmi260_uuid.uuid) == 0) {
			bmi_val_attr = attr;
		} else if (bt_uuid_cmp(attr->uuid, &gps_nmea_uuid.uuid) == 0) {
			gps_val_attr = attr;
		} else if (bt_uuid_cmp(attr->uuid, &status_uuid.uuid) == 0) {
			status_val_attr = attr;
		}
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
		else if (bt_uuid_cmp(attr->uuid, &stream_uuid.uuid) == 0) {
			stream_val_attr = attr;
		}
#endif
	}
}

#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
static void stream_tx_complete_cb(struct bt_conn *conn, void *user_data)
{
	ARG_UNUSED(conn);
	if ((uintptr_t)user_data == (uintptr_t)atomic_get(&stream_tx_gen)) {
		atomic_set(&stream_tx_completed, 1);
		k_sem_give(&stream_tx_done_sem);
	}
}

static int stream_send_notify_blocking(struct bt_conn *conn, const void *data, uint16_t len)
{
	const uint32_t gen = (uint32_t)atomic_inc(&stream_tx_gen) + 1U;
	atomic_set(&stream_tx_completed, 0);
	k_sem_reset(&stream_tx_done_sem);

	memset(&stream_notify_params, 0, sizeof(stream_notify_params));
	stream_notify_params.attr = stream_val_attr;
	stream_notify_params.data = data;
	stream_notify_params.len = len;
	stream_notify_params.func = stream_tx_complete_cb;
	stream_notify_params.user_data = (void *)(uintptr_t)gen;

	int ret = bt_gatt_notify_cb(conn, &stream_notify_params);
	if (ret != 0) {
		return ret;
	}
	ret = k_sem_take(&stream_tx_done_sem, K_MSEC(BLE_STREAM_TX_DONE_TIMEOUT_MS));
	if (ret != 0) {
		return ret;
	}
	return (atomic_get(&stream_tx_completed) != 0) ? 0 : -ECONNRESET;
}

static bool stream_batch_still_valid_locked(const struct ble_imu_batch_pkt *pkt)
{
	return (ble_stream_ctx_inst.state != BLE_STREAM_IDLE) &&
	       (ble_stream_ctx_inst.session_id == pkt->session_id) &&
	       (ble_stream_ctx_inst.count > 0U) &&
	       (ble_stream_ctx_inst.slots[ble_stream_ctx_inst.head].seq_num == pkt->seq_num);
}

static int stream_transmit_batch(struct bt_conn *conn, const struct ble_imu_batch_pkt *pkt)
{
	const uint16_t mtu = bt_gatt_get_mtu(conn);
	if (mtu <= BLE_ATT_OVERHEAD_BYTES) {
		return -EMSGSIZE;
	}
	const uint16_t att_payload = mtu - BLE_ATT_OVERHEAD_BYTES;
	if (att_payload >= BLE_IMU_BATCH_PKT_BYTES) {
		return stream_send_notify_blocking(conn, pkt, BLE_IMU_BATCH_PKT_BYTES);
	}

	uint8_t frag_total = 0U;
	uint16_t frag_len = 0U;
	for (uint8_t frag_idx = 0U;; ++frag_idx) {
		k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
		const bool valid = stream_batch_still_valid_locked(pkt);
		k_spin_unlock(&ble_stream_lock, key);
		if (!valid) {
			return -ECANCELED;
		}
		int ret = ble_stream_build_fragment(pkt, att_payload, frag_idx,
						    ble_tx_frag_buf, sizeof(ble_tx_frag_buf),
						    &frag_len, &frag_total);
		if (ret != 0) {
			return ret;
		}
		ret = stream_send_notify_blocking(conn, ble_tx_frag_buf, frag_len);
		if (ret != 0) {
			return ret;
		}
		if ((uint8_t)(frag_idx + 1U) >= frag_total) {
			break;
		}
	}
	return 0;
}

static void ble_tx_thread_entry(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);
	uint32_t last_stats_log_ms = k_uptime_get_32();

	while (true) {
		(void)k_sem_take(&ble_tx_kick_sem, K_MSEC(500));

		while (true) {
			const uint32_t now_ms = k_uptime_get_32();
			struct ble_stop_summary_pkt stop_summary;
			struct ble_stream_stats stats_snap;
			bool stop_finished = false;
			bool has_pkt = false;
			uint16_t cur_count = 0U;
			uint16_t cur_cap = 0U;
			uint16_t cur_sid = 0U;
			enum ble_stream_session_state cur_state = BLE_STREAM_IDLE;

			uint32_t fifo_ovf = 0U;
			uint32_t i2c_err = 0U;
			bmi260_get_fifo_error_counts(&fifo_ovf, &i2c_err);

			k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
			const struct ble_imu_batch_pkt *peek =
				ble_stream_peek_tx(&ble_stream_ctx_inst);
			if (peek != NULL) {
				ble_tx_pkt_buf = *peek;
				has_pkt = true;
			} else {
				stop_finished = ble_stream_check_stop_complete(
					&ble_stream_ctx_inst, (uint64_t)now_ms,
					fifo_ovf, i2c_err, &stop_summary);
			}
			cur_state = ble_stream_ctx_inst.state;
			cur_count = ble_stream_ctx_inst.count;
			cur_cap = ble_stream_ctx_inst.capacity;
			cur_sid = ble_stream_ctx_inst.session_id;
			stats_snap = ble_stream_ctx_inst.stats;
			k_spin_unlock(&ble_stream_lock, key);

			if (stop_finished) {
				atomic_set(&stream_recording_active, 0);
				wake_main_loop();
				int rsp_ret = ctrl_send_rsp(&stop_summary, sizeof(stop_summary));
				if (rsp_ret != 0 && rsp_ret != -EACCES) {
					LOG_WRN("CTRL STOP_SUMMARY notify failed: %d", rsp_ret);
				}
				LOG_INF("BLE_STREAM_STOP sid=%u produced=%u enqueued=%u mcu_sent=%u dropped=%u q_ovf=%u hwm=%u tx_err=%u fifo_ovf=%u i2c_err=%u dur_ms=%u",
					stop_summary.session_id,
					stats_snap.samples_produced,
					stats_snap.samples_enqueued,
					stats_snap.samples_sent,
					stats_snap.dropped_samples,
					stats_snap.queue_overflow,
					stats_snap.high_watermark,
					stats_snap.tx_errors,
					stop_summary.fifo_overflow_count,
					stop_summary.i2c_error_count,
					stop_summary.duration_ms);
				last_stats_log_ms = now_ms;
				continue;
			}

			if (cur_state != BLE_STREAM_IDLE &&
			    ((uint32_t)(now_ms - last_stats_log_ms) >= BLE_STREAM_STATS_LOG_PERIOD_MS)) {
				last_stats_log_ms = now_ms;
				struct bt_conn *c_stat = acquire_current_conn();
				const uint16_t mtu_stat = (c_stat != NULL) ? bt_gatt_get_mtu(c_stat) : 0U;
				if (c_stat != NULL) {
					bt_conn_unref(c_stat);
				}
				LOG_INF("BLE_STREAM_STATS sid=%u st=%u q=%u/%u hwm=%u prod=%u enq=%u mcu_sent=%u drop=%u q_ovf=%u tx_err=%u mtu=%u",
					cur_sid, (unsigned int)cur_state, cur_count, cur_cap,
					stats_snap.high_watermark, stats_snap.samples_produced,
					stats_snap.samples_enqueued, stats_snap.samples_sent,
					stats_snap.dropped_samples, stats_snap.queue_overflow,
					stats_snap.tx_errors, mtu_stat);
			}

			if (!has_pkt) {
				break;
			}

			if (atomic_get(&stream_notify_enabled) == 0 || stream_val_attr == NULL) {
				if (cur_state == BLE_STREAM_FLUSHING) {
					key = k_spin_lock(&ble_stream_lock);
					ble_stream_abort_session(&ble_stream_ctx_inst);
					k_spin_unlock(&ble_stream_lock, key);
					atomic_set(&stream_recording_active, 0);
					bmi260_notify_session_stop(cur_sid);
					wake_main_loop();
					LOG_WRN("BLE_STREAM_ABORT sid=%u reason=ccc_disabled", cur_sid);
				}
				break;
			}
			struct bt_conn *conn = acquire_current_conn();
			if (conn == NULL) {
				if (cur_state == BLE_STREAM_FLUSHING) {
					key = k_spin_lock(&ble_stream_lock);
					ble_stream_abort_session(&ble_stream_ctx_inst);
					k_spin_unlock(&ble_stream_lock, key);
					atomic_set(&stream_recording_active, 0);
					bmi260_notify_session_stop(cur_sid);
					wake_main_loop();
					LOG_WRN("BLE_STREAM_ABORT sid=%u reason=no_conn", cur_sid);
				}
				break;
			}

			const int tx_ret = stream_transmit_batch(conn, &ble_tx_pkt_buf);
			bt_conn_unref(conn);

			if (tx_ret == 0) {
				key = k_spin_lock(&ble_stream_lock);
				ble_stream_commit_tx(&ble_stream_ctx_inst, ble_tx_pkt_buf.session_id);
				k_spin_unlock(&ble_stream_lock, key);
			} else if (tx_ret == -ECANCELED) {
				continue;
			} else {
				const bool link_up = watch_clock_ble_is_connected() &&
						     (atomic_get(&stream_notify_enabled) != 0);
				if (link_up) {
					key = k_spin_lock(&ble_stream_lock);
					ble_stream_record_tx_error(&ble_stream_ctx_inst);
					k_spin_unlock(&ble_stream_lock, key);
					k_msleep(5);
					continue;
				}
				break;
			}
		}
	}
}
#endif /* CONFIG_WATCH_CLOCK_BLE_STREAM */

int watch_clock_ble_init(void)
{
	resolve_service_attrs();
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	int stream_ret = ble_stream_init(&ble_stream_ctx_inst, ble_stream_slots,
					 (uint16_t)CONFIG_WATCH_CLOCK_BLE_STREAM_SLOTS);
	if (stream_ret != 0) {
		LOG_ERR("BLE stream init failed: %d", stream_ret);
		return stream_ret;
	}
	k_thread_start(ble_stream_tx_thread);
	k_thread_name_set(ble_stream_tx_thread, "ble_stream_tx");
#endif
	int ret = bt_enable(NULL);
	if (ret != 0) {
		LOG_ERR("Bluetooth stack init failed: %d", ret);
		return ret;
	}

	ret = bt_le_adv_start(BT_LE_ADV_CONN_FAST_2,
			      advertising_data, ARRAY_SIZE(advertising_data),
			      scan_response_data, ARRAY_SIZE(scan_response_data));
	if (ret != 0) {
		LOG_ERR("BLE advertising start failed: %d", ret);
		return ret;
	}
	LOG_INF("BLE diagnostic service advertising as %s", CONFIG_BT_DEVICE_NAME);
	return 0;
}

void watch_clock_ble_set_bmi_init(int result)
{
	k_mutex_lock(&state_mutex, K_FOREVER);
	bmi_init_result = result;
	bmi_initialized = (result == 0);
	refresh_status_locked();
	k_mutex_unlock(&state_mutex);
	notify_status();
}

void watch_clock_ble_set_bmi_sample(const struct bmi260_sample *sample)
{
	if (sample == NULL) {
		return;
	}

	/* Preserve the existing 12-byte BLE layout and fixed-point units. */
	const int32_t accel_raw[] = {sample->accel_x, sample->accel_y, sample->accel_z};
	const int32_t gyro_raw[] = {sample->gyro_x, sample->gyro_y, sample->gyro_z};
	uint8_t payload[WATCH_CLOCK_BMI_PAYLOAD_SIZE];
	for (size_t axis = 0U; axis < 3U; ++axis) {
		const int32_t accel_001_ms2 = accel_raw[axis] * 981 /
			WATCH_CLOCK_ACCEL_LSB_PER_G;
		const int32_t gyro_001_rad_s = gyro_raw[axis] * WATCH_CLOCK_MILLI_PER_UNIT /
			WATCH_CLOCK_GYRO_LSB_PER_RAD_S;
		sys_put_le16((uint16_t)(int16_t)accel_001_ms2, &payload[axis * 2U]);
		sys_put_le16((uint16_t)(int16_t)gyro_001_rad_s, &payload[6U + axis * 2U]);
	}

	uint32_t count_now;
	k_mutex_lock(&state_mutex, K_FOREVER);
	memcpy(bmi_payload, payload, sizeof(payload));
	bmi_sample_count++;
	count_now = bmi_sample_count;
	refresh_status_locked();
	k_mutex_unlock(&state_mutex);
	if (atomic_get(&bmi_notify_enabled) != 0 && bmi_val_attr != NULL) {
		notify_attr_clamped(bmi_val_attr, payload, sizeof(payload));
	}
	if ((count_now % 10U) == 0U) {
		notify_status();
	}
}

void watch_clock_ble_set_gps_status(uint32_t received_bytes,
				    const struct gps_nmea_status *status)
{
	if (status == NULL) {
		return;
	}
	k_mutex_lock(&state_mutex, K_FOREVER);
	gps_received_bytes = received_bytes;
	gps_state = *status;
	refresh_status_locked();
	k_mutex_unlock(&state_mutex);
	notify_status();
}

void watch_clock_ble_set_nmea(const char *sentence, size_t length)
{
	if (sentence == NULL || length == 0U || length >= sizeof(latest_nmea)) {
		return;
	}
	k_mutex_lock(&state_mutex, K_FOREVER);
	memcpy(latest_nmea, sentence, length);
	latest_nmea[length] = '\0';
	latest_nmea_length = (uint16_t)length;
	k_mutex_unlock(&state_mutex);
	if (atomic_get(&gps_notify_enabled) != 0 && gps_val_attr != NULL) {
		notify_attr_clamped(gps_val_attr, sentence, (uint16_t)length);
	}
}

bool watch_clock_ble_is_connected(void)
{
	bool connected;
	k_mutex_lock(&state_mutex, K_FOREVER);
	connected = (current_conn != NULL);
	k_mutex_unlock(&state_mutex);
	return connected;
}

bool watch_clock_ble_is_recording(void)
{
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	return atomic_get(&stream_recording_active) != 0;
#else
	return false;
#endif
}

void watch_clock_ble_set_wake_sem(struct k_sem *sem)
{
	main_wake_sem = sem;
}

bool watch_clock_ble_poll_rec_prepare(uint16_t *session_id_out)
{
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	bool pending = false;
	uint16_t sid = 0U;
	k_spinlock_key_t pkey = k_spin_lock(&rec_prep_lock);
	if (rec_prep_pending) {
		pending = true;
		sid = rec_prep_sid;
	}
	k_spin_unlock(&rec_prep_lock, pkey);
	if (pending && session_id_out != NULL) {
		*session_id_out = sid;
	}
	return pending;
#else
	ARG_UNUSED(session_id_out);
	return false;
#endif
}

void watch_clock_ble_complete_rec_prepare(uint16_t session_id, bool oled_ok)
{
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	ARG_UNUSED(oled_ok);
	bool matched = false;
	uint8_t label = 0U;
	uint64_t start_ms = 0ULL;
	k_spinlock_key_t pkey = k_spin_lock(&rec_prep_lock);
	if (rec_prep_pending && rec_prep_sid == session_id) {
		matched = true;
		label = rec_prep_label;
		start_ms = rec_prep_start_ms;
		rec_prep_pending = false;
	}
	k_spin_unlock(&rec_prep_lock, pkey);
	if (!matched) {
		return;
	}

	if (!watch_clock_ble_is_connected() || atomic_get(&stream_notify_enabled) == 0) {
		ctrl_send_ack(BLE_CTRL_CMD_START_SESSION, -EACCES, session_id, label, 0U);
		atomic_set(&stream_recording_active, 0);
		wake_main_loop();
		return;
	}

	uint16_t rsp_sid = session_id;
	uint8_t rsp_label = label;
	uint32_t rsp_seq = 0U;
	const int status = start_stream_session_now(session_id, label, start_ms,
						    &rsp_sid, &rsp_label, &rsp_seq);
	ctrl_send_ack(BLE_CTRL_CMD_START_SESSION, (int16_t)status, rsp_sid, rsp_label, rsp_seq);
	if (status == 0) {
		ctrl_send_session_meta(rsp_sid, 0ULL);
	} else {
		atomic_set(&stream_recording_active, 0);
		wake_main_loop();
	}
#else
	ARG_UNUSED(session_id);
	ARG_UNUSED(oled_ok);
#endif
}

void watch_clock_ble_set_oled_status(bool ready, uint8_t i2c_addr)
{
	k_mutex_lock(&state_mutex, K_FOREVER);
	oled_ready_state = ready;
	oled_i2c_address = i2c_addr;
	refresh_status_locked();
	k_mutex_unlock(&state_mutex);
	notify_status();
}

void watch_clock_ble_set_clock_hms(uint8_t hour, uint8_t minute, uint8_t second)
{
	k_mutex_lock(&state_mutex, K_FOREVER);
	clock_hh = hour;
	clock_mm = minute;
	clock_ss = second;
	refresh_status_locked();
	k_mutex_unlock(&state_mutex);
}

bool watch_clock_ble_consume_time_set(uint8_t *hour, uint8_t *minute, uint8_t *second)
{
	bool has_set = false;
	k_mutex_lock(&state_mutex, K_FOREVER);
	if (pending_time_set) {
		*hour = pending_hh;
		*minute = pending_mm;
		*second = pending_ss;
		pending_time_set = false;
		has_set = true;
	}
	k_mutex_unlock(&state_mutex);
	return has_set;
}

void watch_clock_ble_set_gps_speed_cms(uint16_t speed_cms)
{
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	atomic_set(&stream_gps_speed_cms, (atomic_val_t)speed_cms);
#else
	ARG_UNUSED(speed_cms);
#endif
}

void watch_clock_ble_on_imu_batch(const struct bmi260_fifo_sample *samples,
				  size_t sample_count,
				  bool fifo_overflow_seen)
{
#if IS_ENABLED(CONFIG_WATCH_CLOCK_BLE_STREAM)
	const uint16_t speed_cms = (uint16_t)atomic_get(&stream_gps_speed_cms);
	bool should_kick = false;
	k_spinlock_key_t key = k_spin_lock(&ble_stream_lock);
	(void)ble_stream_ingest_samples(&ble_stream_ctx_inst, samples, sample_count,
					speed_cms, fifo_overflow_seen);
	should_kick = (ble_stream_ctx_inst.count > 0U);
	k_spin_unlock(&ble_stream_lock, key);
	if (should_kick) {
		k_sem_give(&ble_tx_kick_sem);
	}
#else
	ARG_UNUSED(samples);
	ARG_UNUSED(sample_count);
	ARG_UNUSED(fifo_overflow_seen);
#endif
}
