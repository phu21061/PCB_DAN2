#include "services/ble_protocol.h"

#include <errno.h>
#include <string.h>

void ble_imu_batch_init(struct ble_imu_batch_pkt *pkt, uint32_t seq_num,
			uint16_t session_id, uint8_t label_id,
			uint16_t gps_speed_cms, uint32_t dropped_batches,
			bool fifo_overflow_seen, bool event_mark_active)
{
	if (pkt == NULL) {
		return;
	}
	memset(pkt, 0, sizeof(*pkt));
	pkt->seq_num = seq_num;
	pkt->session_id = session_id;
	pkt->gps_speed_cms = gps_speed_cms;
	pkt->label_id = label_id;
	pkt->dropped_batches = (dropped_batches > 255U) ? 255U : (uint8_t)dropped_batches;
	pkt->flags = BLE_PROTO_VER_BITS;
	if (fifo_overflow_seen) {
		pkt->flags |= BLE_BATCH_FLAG_FIFO_OVERFLOW;
	}
	if (event_mark_active) {
		pkt->flags |= BLE_BATCH_FLAG_EVENT_MARK;
	}
}

int ble_imu_batch_append_sample(struct ble_imu_batch_pkt *pkt,
				const struct bmi260_fifo_sample *sample,
				bool *acc_clipped_out,
				bool *gyr_clipped_out)
{
	if (pkt == NULL || sample == NULL) {
		return -EINVAL;
	}
	if (pkt->sample_count >= BLE_IMU_BATCH_MAX_SAMPLES) {
		return -ENOSPC;
	}

	const uint8_t idx = pkt->sample_count;
	if (idx == 0U) {
		pkt->first_sample_index = sample->sample_index;
		if (sample->timestamp_valid) {
			pkt->t0_us = sample->timestamp_us;
			pkt->flags |= BLE_BATCH_FLAG_TIMESTAMP_VALID;
		} else {
			pkt->t0_us = 0ULL;
			pkt->flags &= (uint8_t)~BLE_BATCH_FLAG_TIMESTAMP_VALID;
		}
	} else {
		if (sample->sample_index != (pkt->first_sample_index + (uint64_t)idx)) {
			return -EXDEV;
		}
		const bool batch_ts_valid =
			(pkt->flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) != 0U;
		if (sample->timestamp_valid != batch_ts_valid) {
			return -EXDEV;
		}
	}

	bool acc_clipped = false;
	bool gyr_clipped = false;
	for (size_t axis = 0U; axis < 3U; ++axis) {
		const int16_t a = sample->accel[axis];
		const int16_t g = sample->gyro[axis];
		pkt->samples[idx][axis] = a;
		pkt->samples[idx][3U + axis] = g;
		if (ble_proto_axis_clipped(a)) {
			acc_clipped = true;
		}
		if (ble_proto_axis_clipped(g)) {
			gyr_clipped = true;
		}
	}
	if (acc_clipped) {
		pkt->flags |= BLE_BATCH_FLAG_ACC_CLIPPING;
	}
	if (gyr_clipped) {
		pkt->flags |= BLE_BATCH_FLAG_GYR_CLIPPING;
	}
	if (acc_clipped_out != NULL) {
		*acc_clipped_out = acc_clipped;
	}
	if (gyr_clipped_out != NULL) {
		*gyr_clipped_out = gyr_clipped;
	}
	pkt->sample_count++;
	return 0;
}

int ble_imu_batch_finalize(struct ble_imu_batch_pkt *pkt, bool is_tail_last_pkt)
{
	if (pkt == NULL || pkt->sample_count == 0U ||
	    pkt->sample_count > BLE_IMU_BATCH_MAX_SAMPLES) {
		return -EINVAL;
	}
	for (size_t idx = pkt->sample_count; idx < BLE_IMU_BATCH_MAX_SAMPLES; ++idx) {
		memset(pkt->samples[idx], 0, sizeof(pkt->samples[idx]));
	}
	if (is_tail_last_pkt) {
		pkt->flags |= BLE_BATCH_FLAG_TAIL_LAST_PKT;
	} else {
		pkt->flags &= (uint8_t)~BLE_BATCH_FLAG_TAIL_LAST_PKT;
	}
	return 0;
}

void ble_session_meta_init_default(struct ble_session_meta_pkt *meta,
				   uint16_t session_id, uint16_t odr_hz,
				   uint16_t ring_capacity_batches,
				   uint16_t effective_mtu, uint8_t phy_mode,
				   uint64_t start_sample_index)
{
	if (meta == NULL) {
		return;
	}
	memset(meta, 0, sizeof(*meta));
	meta->rsp_type = BLE_RSP_SESSION_META;
	meta->proto_ver = BLE_PROTO_VERSION;
	meta->chip_id = BLE_CHIP_ID_BMI260;
	meta->axis_convention = BLE_AXIS_CONV_BMI260_RAW_NO_REMAP;
	meta->session_id = session_id;
	meta->odr_hz = odr_hz;
	meta->accel_range_g = 2U;
	meta->phy_mode = phy_mode;
	meta->gyro_range_dps = 500U;
	meta->accel_lsb_per_g = 16384U;
	meta->clip_abs_threshold_lsb = BLE_CLIPPING_ABS_THRESHOLD_LSB;
	meta->gyro_lsb_per_1000dps = 65536U;
	meta->ring_capacity_batches = ring_capacity_batches;
	meta->effective_mtu = effective_mtu;
	meta->start_sample_index = start_sample_index;
}

int ble_session_meta_set_imu_scaling(struct ble_session_meta_pkt *meta,
				     uint8_t accel_range_g,
				     uint16_t gyro_range_dps)
{
	if (meta == NULL) {
		return -EINVAL;
	}

	uint16_t accel_lsb = 0U;
	switch (accel_range_g) {
	case 2U:
		accel_lsb = 16384U;
		break;
	case 4U:
		accel_lsb = 8192U;
		break;
	case 8U:
		accel_lsb = 4096U;
		break;
	case 16U:
		accel_lsb = 2048U;
		break;
	default:
		return -EINVAL;
	}

	uint32_t gyro_lsb_1000 = 0U;
	switch (gyro_range_dps) {
	case 500U:
		gyro_lsb_1000 = 65536U;
		break;
	case 1000U:
		gyro_lsb_1000 = 32768U;
		break;
	case 2000U:
		gyro_lsb_1000 = 16384U;
		break;
	default:
		return -EINVAL;
	}

	meta->accel_range_g = accel_range_g;
	meta->accel_lsb_per_g = accel_lsb;
	meta->gyro_range_dps = gyro_range_dps;
	meta->gyro_lsb_per_1000dps = gyro_lsb_1000;
	return 0;
}
