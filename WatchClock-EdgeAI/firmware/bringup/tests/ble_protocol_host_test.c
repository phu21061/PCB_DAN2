#include <assert.h>
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "services/ble_protocol.h"

static void test_wire_layout_and_offsets(void)
{
	assert(sizeof(struct ble_imu_batch_pkt) == 148U);
	assert(offsetof(struct ble_imu_batch_pkt, seq_num) == 0U);
	assert(offsetof(struct ble_imu_batch_pkt, first_sample_index) == 4U);
	assert(offsetof(struct ble_imu_batch_pkt, t0_us) == 12U);
	assert(offsetof(struct ble_imu_batch_pkt, session_id) == 20U);
	assert(offsetof(struct ble_imu_batch_pkt, gps_speed_cms) == 22U);
	assert(offsetof(struct ble_imu_batch_pkt, label_id) == 24U);
	assert(offsetof(struct ble_imu_batch_pkt, sample_count) == 25U);
	assert(offsetof(struct ble_imu_batch_pkt, flags) == 26U);
	assert(offsetof(struct ble_imu_batch_pkt, dropped_batches) == 27U);
	assert(offsetof(struct ble_imu_batch_pkt, samples) == 28U);
	assert(sizeof(struct ble_frag_hdr) == 2U);
	assert(sizeof(struct ble_ctrl_cmd) == 12U);
	assert(sizeof(struct ble_ctrl_ack_pkt) == 16U);
	assert(sizeof(struct ble_session_meta_pkt) == 32U);
	assert(sizeof(struct ble_stop_summary_pkt) == 40U);
}

static void test_full_batch_raw_preservation_and_clipping(void)
{
	struct ble_imu_batch_pkt pkt;
	ble_imu_batch_init(&pkt, 42U, 0x1234U, BLE_LABEL_HEEL_STRIKE,
			   BLE_GPS_SPEED_INVALID, 300U, false, true);
	assert(pkt.dropped_batches == 255U);
	assert((pkt.flags & BLE_PROTO_VER_MASK) == BLE_PROTO_VER_BITS);
	assert((pkt.flags & BLE_BATCH_FLAG_EVENT_MARK) != 0U);

	for (uint32_t i = 0U; i < 10U; ++i) {
		struct bmi260_fifo_sample s = {0};
		s.sample_index = 100000ULL + (uint64_t)i;
		s.timestamp_us = 9876543210ULL + (uint64_t)i * 4950ULL;
		s.timestamp_valid = true;
		s.accel[0] = (int16_t)(100 + (int)i);
		s.accel[1] = (int16_t)(-200 - (int)i);
		s.accel[2] = (i == 4U) ? INT16_MIN : (int16_t)(16384);
		s.gyro[0] = (int16_t)(-300 + (int)i);
		s.gyro[1] = (i == 7U) ? 32760 : (int16_t)(400 + (int)i);
		s.gyro[2] = (int16_t)(-500);

		bool acc_clip = false;
		bool gyr_clip = false;
		assert(ble_imu_batch_append_sample(&pkt, &s, &acc_clip, &gyr_clip) == 0);
		assert(acc_clip == (i == 4U));
		assert(gyr_clip == (i == 7U));
	}
	assert(ble_imu_batch_finalize(&pkt, false) == 0);

	assert(pkt.seq_num == 42U);
	assert(pkt.first_sample_index == 100000ULL);
	assert(pkt.t0_us == 9876543210ULL);
	assert(pkt.sample_count == 10U);
	assert((pkt.flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) != 0U);
	assert((pkt.flags & BLE_BATCH_FLAG_ACC_CLIPPING) != 0U);
	assert((pkt.flags & BLE_BATCH_FLAG_GYR_CLIPPING) != 0U);
	assert((pkt.flags & BLE_BATCH_FLAG_TAIL_LAST_PKT) == 0U);
	assert(pkt.samples[4][2] == INT16_MIN);
	assert(pkt.samples[7][4] == 32760);
	assert(pkt.samples[0][0] == 100 && pkt.samples[0][1] == -200);
	assert(pkt.samples[0][3] == -300 && pkt.samples[0][5] == -500);

	/* Reject 11th sample. */
	struct bmi260_fifo_sample extra = {0};
	extra.sample_index = 100010ULL;
	extra.timestamp_valid = true;
	assert(ble_imu_batch_append_sample(&pkt, &extra, NULL, NULL) == -ENOSPC);
}

static void test_untimestamped_gap_and_tail_batch(void)
{
	struct ble_imu_batch_pkt pkt;
	ble_imu_batch_init(&pkt, 99U, 7U, BLE_LABEL_FOREFOOT_STRIKE, 315U, 0U, true, false);

	for (uint32_t i = 0U; i < 3U; ++i) {
		struct bmi260_fifo_sample s = {0};
		s.sample_index = 500ULL + (uint64_t)i;
		s.timestamp_us = 123456ULL; /* Must be cleared when timestamp_valid is false */
		s.timestamp_valid = false;
		s.accel[0] = (int16_t)(10 + (int)i);
		s.gyro[2] = (int16_t)(-20 - (int)i);
		assert(ble_imu_batch_append_sample(&pkt, &s, NULL, NULL) == 0);
	}

	/* Non-contiguous sample_index must be rejected cleanly to split batch. */
	struct bmi260_fifo_sample jumped = {0};
	jumped.sample_index = 505ULL;
	jumped.timestamp_valid = false;
	assert(ble_imu_batch_append_sample(&pkt, &jumped, NULL, NULL) == -EXDEV);

	/* Mixed timestamp_valid in same batch must also be rejected to preserve per-batch status. */
	struct bmi260_fifo_sample mixed_ts = {0};
	mixed_ts.sample_index = 503ULL;
	mixed_ts.timestamp_valid = true;
	assert(ble_imu_batch_append_sample(&pkt, &mixed_ts, NULL, NULL) == -EXDEV);

	assert(ble_imu_batch_finalize(&pkt, true) == 0);
	assert(pkt.sample_count == 3U);
	assert(pkt.t0_us == 0ULL);
	assert((pkt.flags & BLE_BATCH_FLAG_TIMESTAMP_VALID) == 0U);
	assert((pkt.flags & BLE_BATCH_FLAG_TAIL_LAST_PKT) != 0U);
	assert((pkt.flags & BLE_BATCH_FLAG_FIFO_OVERFLOW) != 0U);
	for (size_t i = 3U; i < BLE_IMU_BATCH_MAX_SAMPLES; ++i) {
		for (size_t ax = 0U; ax < BLE_IMU_AXES_PER_SAMPLE; ++ax) {
			assert(pkt.samples[i][ax] == 0);
		}
	}
}

static void test_session_meta_defaults(void)
{
	struct ble_session_meta_pkt meta;
	ble_session_meta_init_default(&meta, 55U, 200U, 256U, 247U, BLE_PHY_MODE_2M, 123456ULL);
	assert(meta.rsp_type == BLE_RSP_SESSION_META);
	assert(meta.proto_ver == BLE_PROTO_VERSION);
	assert(meta.chip_id == BLE_CHIP_ID_BMI260);
	assert(meta.axis_convention == BLE_AXIS_CONV_BMI260_RAW_NO_REMAP);
	assert(meta.accel_range_g == 2U);
	assert(meta.gyro_range_dps == 500U);
	assert(meta.odr_hz == 200U);
	assert(meta.accel_lsb_per_g == 16384U);
	assert(meta.gyro_lsb_per_1000dps == 65536U);
	assert(meta.clip_abs_threshold_lsb == 32760U);
	assert(meta.start_sample_index == 123456ULL);

	assert(ble_session_meta_set_imu_scaling(&meta, 8U, 1000U) == 0);
	assert(meta.accel_range_g == 8U);
	assert(meta.accel_lsb_per_g == 4096U);
	assert(meta.gyro_range_dps == 1000U);
	assert(meta.gyro_lsb_per_1000dps == 32768U);

	assert(ble_session_meta_set_imu_scaling(&meta, 16U, 2000U) == 0);
	assert(meta.accel_lsb_per_g == 2048U);
	assert(meta.gyro_lsb_per_1000dps == 16384U);

	assert(ble_session_meta_set_imu_scaling(&meta, 3U, 1000U) == -EINVAL);
	assert(ble_session_meta_set_imu_scaling(&meta, 8U, 250U) == -EINVAL);
}

int main(void)
{
	test_wire_layout_and_offsets();
	printf("[PASS] test_wire_layout_and_offsets (148B batch / 32B meta / 40B summary)\n");

	test_full_batch_raw_preservation_and_clipping();
	printf("[PASS] test_full_batch_raw_preservation_and_clipping\n");

	test_untimestamped_gap_and_tail_batch();
	printf("[PASS] test_untimestamped_gap_and_tail_batch\n");

	test_session_meta_defaults();
	printf("[PASS] test_session_meta_defaults (+/-2g, +/-500dps, 200Hz, raw axes)\n");

	printf("ALL M04.1 BLE PROTOCOL HOST TESTS PASSED\n");
	return 0;
}
