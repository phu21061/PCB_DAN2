#ifndef WATCH_CLOCK_BLE_PROTOCOL_H_
#define WATCH_CLOCK_BLE_PROTOCOL_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "drivers/bmi260_fifo.h"

#ifdef __ZEPHYR__
#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#define WATCH_CLOCK_STATIC_ASSERT(cond, msg) BUILD_ASSERT(cond, msg)
#define WATCH_CLOCK_PACKED __packed
#else
#define WATCH_CLOCK_STATIC_ASSERT(cond, msg) _Static_assert(cond, msg)
#if defined(__GNUC__) || defined(__clang__)
#define WATCH_CLOCK_PACKED __attribute__((__packed__))
#else
#define WATCH_CLOCK_PACKED
#endif
#endif

/*
 * Protocol v2 preserves raw int16_t ACC/GYR (unremapped BMI260 axes),
 * 64-bit sample_index, 64-bit microsecond timestamp, timestamp validity state,
 * and per-batch ACC/GYR clipping flags within a 148-byte single ATT notify.
 */
#define BLE_PROTO_VERSION 2U
#define BLE_PROTO_VER_SHIFT 6U
#define BLE_PROTO_VER_MASK (0x03U << BLE_PROTO_VER_SHIFT)
#define BLE_PROTO_VER_BITS ((uint8_t)((BLE_PROTO_VERSION & 0x03U) << BLE_PROTO_VER_SHIFT))

#define BLE_IMU_BATCH_MAX_SAMPLES 10U
#define BLE_IMU_AXES_PER_SAMPLE 6U
#define BLE_IMU_BATCH_PKT_BYTES 148U
#define BLE_ATT_OVERHEAD_BYTES 3U
#define BLE_MIN_UNFRAGMENTED_MTU (BLE_IMU_BATCH_PKT_BYTES + BLE_ATT_OVERHEAD_BYTES)
#define BLE_GPS_SPEED_INVALID 0xFFFFU
#define BLE_CHIP_ID_BMI260 0x27U
#define BLE_AXIS_CONV_BMI260_RAW_NO_REMAP 0U
#define BLE_CLIPPING_ABS_THRESHOLD_LSB 32760

/* Bit flags inside ble_imu_batch_pkt.flags (bits [7:6] hold proto_ver). */
#define BLE_BATCH_FLAG_TIMESTAMP_VALID (1U << 0)
#define BLE_BATCH_FLAG_EVENT_MARK (1U << 1)
#define BLE_BATCH_FLAG_FIFO_OVERFLOW (1U << 2)
#define BLE_BATCH_FLAG_GYR_CLIPPING (1U << 3)
#define BLE_BATCH_FLAG_ACC_CLIPPING (1U << 4)
#define BLE_BATCH_FLAG_TAIL_LAST_PKT (1U << 5)

/* Requested labels during recording (ground truth verified later via video). */
enum ble_proto_label_id {
	BLE_LABEL_UNLABELED_IDLE = 0,
	BLE_LABEL_WALK = 1,
	BLE_LABEL_HEEL_STRIKE = 2,
	BLE_LABEL_FOREFOOT_STRIKE = 3,
	BLE_LABEL_MIDFOOT_STRIKE = 4,
	BLE_LABEL_SYNC_GESTURE = 5,
	BLE_LABEL_TRANSITION = 6,
};

enum ble_ctrl_opcode {
	BLE_CTRL_CMD_START_SESSION = 0x01,
	BLE_CTRL_CMD_SET_LABEL = 0x02,
	BLE_CTRL_CMD_MARK_EVENT = 0x03,
	BLE_CTRL_CMD_STOP_SESSION = 0x04,
	BLE_CTRL_CMD_ACK_GROUP = 0x05,
	BLE_CTRL_CMD_NACK_RANGE = 0x06,
	BLE_CTRL_CMD_RESUME_SYNC = 0x07,
	BLE_CTRL_CMD_GET_INFO = 0x08,
	BLE_CTRL_CMD_SET_TIME_HMS = 0x09,
};

enum ble_ctrl_rsp_type {
	BLE_RSP_CMD_ACK = 0x81,
	BLE_RSP_SESSION_META = 0x82,
	BLE_RSP_STOP_SUMMARY = 0x83,
};

enum ble_phy_mode {
	BLE_PHY_MODE_UNKNOWN = 0,
	BLE_PHY_MODE_1M = 1,
	BLE_PHY_MODE_2M = 2,
};

struct WATCH_CLOCK_PACKED ble_imu_batch_pkt {
	uint32_t seq_num;
	uint64_t first_sample_index;
	uint64_t t0_us;
	uint16_t session_id;
	uint16_t gps_speed_cms;
	uint8_t label_id;
	uint8_t sample_count;
	uint8_t flags;
	uint8_t dropped_batches;
	int16_t samples[BLE_IMU_BATCH_MAX_SAMPLES][BLE_IMU_AXES_PER_SAMPLE];
};

struct WATCH_CLOCK_PACKED ble_frag_hdr {
	uint8_t seq_low;
	uint8_t frag_info;
};

struct WATCH_CLOCK_PACKED ble_ctrl_cmd {
	uint8_t opcode;
	uint8_t arg_u8;
	uint16_t session_id;
	uint32_t arg_u32_a;
	uint32_t arg_u32_b;
};

struct WATCH_CLOCK_PACKED ble_ctrl_ack_pkt {
	uint8_t rsp_type;
	uint8_t cmd_opcode;
	int16_t status;
	uint16_t session_id;
	uint8_t label_id;
	uint8_t reserved;
	uint32_t applied_seq;
	uint32_t applied_t_ms;
};

struct WATCH_CLOCK_PACKED ble_session_meta_pkt {
	uint8_t rsp_type;
	uint8_t proto_ver;
	uint8_t chip_id;
	uint8_t axis_convention;
	uint16_t session_id;
	uint16_t odr_hz;
	uint8_t accel_range_g;
	uint8_t phy_mode;
	uint16_t gyro_range_dps;
	uint16_t accel_lsb_per_g;
	uint16_t clip_abs_threshold_lsb;
	uint32_t gyro_lsb_per_1000dps;
	uint16_t ring_capacity_batches;
	uint16_t effective_mtu;
	uint64_t start_sample_index;
};

struct WATCH_CLOCK_PACKED ble_stop_summary_pkt {
	uint8_t rsp_type;
	uint8_t proto_ver;
	uint16_t session_id;
	uint32_t total_batches_generated;
	uint32_t total_samples_generated;
	uint32_t total_dropped_batches;
	uint32_t fifo_overflow_count;
	uint32_t i2c_error_count;
	uint32_t acc_clipping_samples;
	uint32_t gyr_clipping_samples;
	uint32_t untimestamped_samples;
	uint32_t duration_ms;
};

WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_imu_batch_pkt) == BLE_IMU_BATCH_PKT_BYTES,
			  "ble_imu_batch_pkt must be 148 bytes");
WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_frag_hdr) == 2U,
			  "ble_frag_hdr must be 2 bytes");
WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_ctrl_cmd) == 12U,
			  "ble_ctrl_cmd must be 12 bytes");
WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_ctrl_ack_pkt) == 16U,
			  "ble_ctrl_ack_pkt must be 16 bytes");
WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_session_meta_pkt) == 32U,
			  "ble_session_meta_pkt must be 32 bytes");
WATCH_CLOCK_STATIC_ASSERT(sizeof(struct ble_stop_summary_pkt) == 40U,
			  "ble_stop_summary_pkt must be 40 bytes");

static inline bool ble_proto_axis_clipped(int16_t raw)
{
	return (raw <= -BLE_CLIPPING_ABS_THRESHOLD_LSB) ||
	       (raw >= BLE_CLIPPING_ABS_THRESHOLD_LSB);
}

void ble_imu_batch_init(struct ble_imu_batch_pkt *pkt, uint32_t seq_num,
			uint16_t session_id, uint8_t label_id,
			uint16_t gps_speed_cms, uint32_t dropped_batches,
			bool fifo_overflow_seen, bool event_mark_active);

int ble_imu_batch_append_sample(struct ble_imu_batch_pkt *pkt,
				const struct bmi260_fifo_sample *sample,
				bool *acc_clipped_out,
				bool *gyr_clipped_out);

int ble_imu_batch_finalize(struct ble_imu_batch_pkt *pkt, bool is_tail_last_pkt);

void ble_session_meta_init_default(struct ble_session_meta_pkt *meta,
				   uint16_t session_id, uint16_t odr_hz,
				   uint16_t ring_capacity_batches,
				   uint16_t effective_mtu, uint8_t phy_mode,
				   uint64_t start_sample_index);

int ble_session_meta_set_imu_scaling(struct ble_session_meta_pkt *meta,
				     uint8_t accel_range_g,
				     uint16_t gyro_range_dps);

#endif /* WATCH_CLOCK_BLE_PROTOCOL_H_ */
