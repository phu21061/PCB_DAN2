#include "ml/tinyml_runner.h"

#include <errno.h>
#include <math.h>
#include <new>
#include <stdint.h>
#include <string.h>

#include <nrfx.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>

#include <tensorflow/lite/micro/micro_mutable_op_resolver.h>
#include <tensorflow/lite/micro/recording_micro_allocator.h>
#include <tensorflow/lite/micro/recording_micro_interpreter.h>
#include <tensorflow/lite/micro/system_setup.h>
#include <tensorflow/lite/schema/schema_generated.h>

extern "C" {
#include "drivers/bmi260.h"
#include "drivers/oled_display.h"
#include "diagnostics/ble_diag.h"
}
#include "ml/exp11a_models.h"
#include "ml/scaler_params.h"

#if IS_ENABLED(CONFIG_WATCH_CLOCK_TFLM_GOLDEN_TEST)
#include "ml/golden_vectors.h"
#endif

LOG_MODULE_REGISTER(watch_clock_ml, LOG_LEVEL_INF);

/* Measured on nRF54L15 via RecordingMicroAllocator: ACC=6484 B, GYR=12260 B.
 * Reserve >=1.15x rounded up to 16 B (6484*1.15=7456.6->7472, 12260*1.15=14099->14112). */
#define ACC_ARENA_BYTES 7472U
#define GYR_ARENA_BYTES 14112U
#define ML_THREAD_STACK_BYTES 6144U
#define ML_THREAD_PRIO 7
#define IMU_INGEST_RING_CAP 256U
#define HOP_SAMPLES_200HZ 100U
#define WARMUP_RUNS 10U
#define LIVE_STATS_INTERVAL_MS 5000U

struct imu_ingest_item {
	int16_t a[3];
	int16_t g[3];
};

struct lpf42_state {
	float z[3][2][2]; /* [ch][section][d0..d1] */
	bool initialized;
};

namespace {

alignas(16) static uint8_t s_acc_arena[ACC_ARENA_BYTES];
alignas(16) static uint8_t s_gyr_arena[GYR_ARENA_BYTES];

static tflite::RecordingMicroInterpreter *s_acc_interp = nullptr;
static tflite::RecordingMicroInterpreter *s_gyr_interp = nullptr;
static TfLiteTensor *s_acc_in = nullptr;
static TfLiteTensor *s_acc_out = nullptr;
static TfLiteTensor *s_gyr_in = nullptr;
static TfLiteTensor *s_gyr_out = nullptr;

/* Placement-new static buffers: zero heap allocation after boot. */
alignas(tflite::RecordingMicroInterpreter) static uint8_t
	s_acc_interp_storage[sizeof(tflite::RecordingMicroInterpreter)];
alignas(tflite::RecordingMicroInterpreter) static uint8_t
	s_gyr_interp_storage[sizeof(tflite::RecordingMicroInterpreter)];

static struct k_spinlock s_ring_lock;
static struct imu_ingest_item s_imu_ring[IMU_INGEST_RING_CAP];
static uint32_t s_ring_head = 0U;
static uint32_t s_ring_tail = 0U;
static uint32_t s_ring_count = 0U;
static atomic_t s_ring_drops = ATOMIC_INIT(0);

static K_SEM_DEFINE(s_ml_sem, 0, 1);
K_THREAD_STACK_DEFINE(s_ml_stack, ML_THREAD_STACK_BYTES);
static struct k_thread s_ml_thread;
static k_tid_t s_ml_tid = nullptr;
static k_tid_t s_main_tid = nullptr;

/* Live sliding buffers at 100 Hz (ACC 1s) & 200 Hz (GYR 2s). */
static int8_t s_live_acc_q[EXP11A_ACC_SEQ_LEN * EXP11A_ACC_CH];
static int8_t s_live_gyr_q[E7_GYR_SEQ_LEN * E7_GYR_CH];
static uint32_t s_live_sample_200_count = 0U;
static struct lpf42_state s_live_lpf;

static struct tinyml_live_stats s_stats;
static struct k_spinlock s_stats_lock;

static bool dwt_cycles_init(void)
{
#if defined(DWT) && defined(CoreDebug)
	CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
	DWT->CYCCNT = 0U;
	DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
	uint32_t a = DWT->CYCCNT;
	__NOP();
	__NOP();
	__NOP();
	uint32_t b = DWT->CYCCNT;
	return (b != a);
#else
	return false;
#endif
}

static inline uint32_t read_dwt_cycles(void)
{
#if defined(DWT)
	return DWT->CYCCNT;
#else
	return 0U;
#endif
}

static inline int8_t quantize_norm(float x_norm, float scale, int32_t zp)
{
	long q = lrintf(x_norm / scale) + (long)zp;
	if (q < -128L) {
		q = -128L;
	} else if (q > 127L) {
		q = 127L;
	}
	return (int8_t)q;
}

static void lpf42_step(struct lpf42_state *st, const float in[3], float out[3])
{
	if (!st->initialized) {
		for (int c = 0; c < 3; ++c) {
			for (int s = 0; s < 2; ++s) {
				st->z[c][s][0] = CAUSAL_LPF_42HZ_ZI[s * 2 + 0] * in[c];
				st->z[c][s][1] = CAUSAL_LPF_42HZ_ZI[s * 2 + 1] * in[c];
			}
		}
		st->initialized = true;
	}
	for (int c = 0; c < 3; ++c) {
		float x = in[c];
		for (int s = 0; s < 2; ++s) {
			const float *k = &CAUSAL_LPF_42HZ_SOS[s * 6];
			const float y = k[0] * x + st->z[c][s][0];
			st->z[c][s][0] = k[1] * x - k[4] * y + st->z[c][s][1];
			st->z[c][s][1] = k[2] * x - k[5] * y;
			x = y;
		}
		out[c] = x;
	}
}

static void quantize_gyr_sample(const int16_t raw_g[3], int8_t out_q[3])
{
	for (int c = 0; c < 3; ++c) {
		const float dps = ((float)raw_g[c]) / 32.768f;
		const float norm = (dps - E7_GYR_MEAN[c]) / E7_GYR_STD[c];
		out_q[c] = quantize_norm(norm, E7_GYR_IN_SCALE, E7_GYR_IN_ZP);
	}
}

static void quantize_acc_sample(const float acc_g_lpf[3], int8_t out_q[3])
{
	for (int c = 0; c < 3; ++c) {
		float v = acc_g_lpf[c];
		if (v > EXP11A_ACC_CLIP_G) {
			v = EXP11A_ACC_CLIP_G;
		} else if (v < -EXP11A_ACC_CLIP_G) {
			v = -EXP11A_ACC_CLIP_G;
		}
		const float norm = (v - EXP11A_ACC_MEAN[c]) / EXP11A_ACC_STD[c];
		out_q[c] = quantize_norm(norm, EXP11A_ACC_IN_SCALE, EXP11A_ACC_IN_ZP);
	}
}

static bool validate_io_tensor(const char *tag, const TfLiteTensor *t,
			       const int expected_dims[], int n_dims,
			       float exp_scale, int32_t exp_zp)
{
	if (t == nullptr || t->type != kTfLiteInt8 || t->dims == nullptr || t->dims->size != n_dims) {
		LOG_ERR("TFLM_%s: invalid tensor type/rank", tag);
		return false;
	}
	for (int i = 0; i < n_dims; ++i) {
		if (t->dims->data[i] != expected_dims[i]) {
			LOG_ERR("TFLM_%s: dim[%d]=%d != %d", tag, i, t->dims->data[i], expected_dims[i]);
			return false;
		}
	}
	if (fabsf(t->params.scale - exp_scale) > 1e-6f || t->params.zero_point != exp_zp) {
		LOG_ERR("TFLM_%s: quant mismatch scale=%.9f vs %.9f zp=%d vs %d",
			tag, (double)t->params.scale, (double)exp_scale,
			t->params.zero_point, exp_zp);
		return false;
	}
	return true;
}

static int run_one_pair(const int8_t *acc_q_in, const int8_t *gyr_q_in,
			int8_t acc_q_out[2], int8_t gyr_q_out[2],
			float *p_acc_out, float *p_gyr_out, float *p_fuse_out,
			uint32_t *acc_us_out, uint32_t *gyr_us_out, uint32_t *fuse_us_out,
			uint32_t *acc_cyc_out, uint32_t *gyr_cyc_out, uint32_t *fuse_cyc_out = nullptr)
{
	memcpy(s_acc_in->data.int8, acc_q_in, EXP11A_ACC_SEQ_LEN * EXP11A_ACC_CH);
	memcpy(s_gyr_in->data.int8, gyr_q_in, E7_GYR_SEQ_LEN * E7_GYR_CH);

	const uint32_t k0 = k_cycle_get_32();
	const uint32_t c0 = read_dwt_cycles();
	if (s_acc_interp->Invoke() != kTfLiteOk) {
		return -EIO;
	}
	const uint32_t c1 = read_dwt_cycles();
	const uint32_t k1 = k_cycle_get_32();

	const uint32_t c2 = read_dwt_cycles();
	const uint32_t k2 = k_cycle_get_32();
	if (s_gyr_interp->Invoke() != kTfLiteOk) {
		return -EIO;
	}
	const uint32_t c3 = read_dwt_cycles();
	const uint32_t k3 = k_cycle_get_32();

	const uint32_t cf0 = read_dwt_cycles();
	const uint32_t kf0 = k_cycle_get_32();
	acc_q_out[0] = s_acc_out->data.int8[0];
	acc_q_out[1] = s_acc_out->data.int8[1];
	gyr_q_out[0] = s_gyr_out->data.int8[0];
	gyr_q_out[1] = s_gyr_out->data.int8[1];

	float pa = ((float)acc_q_out[1] - (float)EXP11A_ACC_OUT_ZP) * EXP11A_ACC_OUT_SCALE;
	float pg = ((float)gyr_q_out[1] - (float)E7_GYR_OUT_ZP) * E7_GYR_OUT_SCALE;
	if (pa < 0.0f) pa = 0.0f; else if (pa > 1.0f) pa = 1.0f;
	if (pg < 0.0f) pg = 0.0f; else if (pg > 1.0f) pg = 1.0f;
	const float pf = 0.5f * (pa + pg);
	const uint32_t cf1 = read_dwt_cycles();
	const uint32_t kf1 = k_cycle_get_32();

	if (p_acc_out) *p_acc_out = pa;
	if (p_gyr_out) *p_gyr_out = pg;
	if (p_fuse_out) *p_fuse_out = pf;
	if (acc_us_out) *acc_us_out = k_cyc_to_us_near32(k1 - k0);
	if (gyr_us_out) *gyr_us_out = k_cyc_to_us_near32(k3 - k2);
	if (fuse_us_out) *fuse_us_out = k_cyc_to_us_near32(kf1 - kf0);
	if (acc_cyc_out) *acc_cyc_out = (c1 - c0);
	if (gyr_cyc_out) *gyr_cyc_out = (c3 - c2);
	if (fuse_cyc_out) *fuse_cyc_out = (cf1 - cf0);
	return 0;
}

#if IS_ENABLED(CONFIG_WATCH_CLOCK_TFLM_GOLDEN_TEST)
static uint32_t s_gv_acc_us[M14_GOLDEN_COUNT];
static uint32_t s_gv_gyr_us[M14_GOLDEN_COUNT];
static uint32_t s_gv_fuse_us[M14_GOLDEN_COUNT];
static uint32_t s_gv_acc_cyc[M14_GOLDEN_COUNT];
static uint32_t s_gv_gyr_cyc[M14_GOLDEN_COUNT];
static uint32_t s_gv_fuse_cyc[M14_GOLDEN_COUNT];
static uint32_t s_pre_full_us[M14_GOLDEN_COUNT];
static uint32_t s_pre_hop_us[M14_GOLDEN_COUNT];
static uint32_t s_pre_full_cyc[M14_GOLDEN_COUNT];
static uint32_t s_pre_hop_cyc[M14_GOLDEN_COUNT];
static int8_t s_e2e_acc_q[EXP11A_ACC_SEQ_LEN * EXP11A_ACC_CH];
static int8_t s_e2e_gyr_q[E7_GYR_SEQ_LEN * E7_GYR_CH];

static int cmp_u32(const void *a, const void *b)
{
	const uint32_t ua = *(const uint32_t *)a;
	const uint32_t ub = *(const uint32_t *)b;
	return (ua > ub) - (ua < ub);
}

static void sort_u32(uint32_t *arr, size_t n)
{
	for (size_t i = 1U; i < n; ++i) {
		uint32_t v = arr[i];
		size_t j = i;
		while (j > 0U && arr[j - 1U] > v) {
			arr[j] = arr[j - 1U];
			--j;
		}
		arr[j] = v;
	}
	ARG_UNUSED(cmp_u32);
}

static void run_golden_and_e2e_self_test(bool dwt_ok)
{
	int8_t qa[2], qg[2];
	float pa = 0.0f, pg = 0.0f, pf = 0.0f;
	uint32_t au = 0U, gu = 0U, fu = 0U, ac = 0U, gc = 0U, fc = 0U;

	/* 1. Warm-up invocations (excluded from latency summary). */
	for (uint32_t w = 0U; w < WARMUP_RUNS; ++w) {
		(void)run_one_pair(g_golden_acc_in, g_golden_gyr_in, qa, qg,
				   &pa, &pg, &pf, &au, &gu, &fu, &ac, &gc, &fc);
	}

	uint64_t acc_sum_us = 0ULL, gyr_sum_us = 0ULL, fuse_sum_us = 0ULL;
	uint64_t acc_sum_cyc = 0ULL, gyr_sum_cyc = 0ULL, fuse_sum_cyc = 0ULL;
	uint32_t acc_match = 0U, gyr_match = 0U, fuse_match = 0U;
	int32_t max_dq_acc = 0, max_dq_gyr = 0;
	uint64_t sum_dq_acc = 0ULL, sum_dq_gyr = 0ULL;

	for (uint32_t i = 0U; i < M14_GOLDEN_COUNT; ++i) {
		const int8_t *x_a = &g_golden_acc_in[i * EXP11A_ACC_SEQ_LEN * EXP11A_ACC_CH];
		const int8_t *x_g = &g_golden_gyr_in[i * E7_GYR_SEQ_LEN * E7_GYR_CH];
		const int rc = run_one_pair(x_a, x_g, qa, qg, &pa, &pg, &pf,
					    &s_gv_acc_us[i], &s_gv_gyr_us[i], &s_gv_fuse_us[i],
					    &s_gv_acc_cyc[i], &s_gv_gyr_cyc[i], &s_gv_fuse_cyc[i]);
		if (rc != 0) {
			LOG_ERR("TFLM_GOLDEN[%u]: invoke failed %d", i, rc);
			return;
		}
		acc_sum_us += s_gv_acc_us[i];
		gyr_sum_us += s_gv_gyr_us[i];
		fuse_sum_us += s_gv_fuse_us[i];
		acc_sum_cyc += s_gv_acc_cyc[i];
		gyr_sum_cyc += s_gv_gyr_cyc[i];
		fuse_sum_cyc += s_gv_fuse_cyc[i];

		const int8_t *ref_qa = &g_golden_acc_qout[i * 2U];
		const int8_t *ref_qg = &g_golden_gyr_qout[i * 2U];
		for (int c = 0; c < 2; ++c) {
			int32_t da = (int32_t)qa[c] - (int32_t)ref_qa[c];
			int32_t dg = (int32_t)qg[c] - (int32_t)ref_qg[c];
			if (da < 0) da = -da;
			if (dg < 0) dg = -dg;
			sum_dq_acc += (uint64_t)da;
			sum_dq_gyr += (uint64_t)dg;
			if (da > max_dq_acc) max_dq_acc = da;
			if (dg > max_dq_gyr) max_dq_gyr = dg;
		}

		const uint8_t mcu_a_pred = (qa[1] >= qa[0]) ? 1U : 0U;
		const uint8_t py_a_pred = (ref_qa[1] >= ref_qa[0]) ? 1U : 0U;
		const uint8_t mcu_g_pred = (qg[1] >= qg[0]) ? 1U : 0U;
		const uint8_t py_g_pred = (ref_qg[1] >= ref_qg[0]) ? 1U : 0U;
		const uint8_t mcu_f_pred = (pf >= 0.5f) ? 1U : 0U;
		const uint8_t py_f_pred = g_golden_py_int8_pred[i];

		if (mcu_a_pred == py_a_pred) ++acc_match;
		if (mcu_g_pred == py_g_pred) ++gyr_match;
		if (mcu_f_pred == py_f_pred) ++fuse_match;

		if (mcu_f_pred != py_f_pred || mcu_a_pred != py_a_pred || mcu_g_pred != py_g_pred ||
		    (qa[1] - ref_qa[1]) > 1 || (qa[1] - ref_qa[1]) < -1 ||
		    (qg[1] - ref_qg[1]) > 1 || (qg[1] - ref_qg[1]) < -1) {
			LOG_WRN("TFLM_GV_DIFF idx=%u qa=[%d,%d] ref=[%d,%d] qg=[%d,%d] ref=[%d,%d] pred=%u py=%u",
				i, qa[0], qa[1], ref_qa[0], ref_qa[1],
				qg[0], qg[1], ref_qg[0], ref_qg[1], mcu_f_pred, py_f_pred);
			k_msleep(4);
		}
	}

	sort_u32(s_gv_acc_us, M14_GOLDEN_COUNT);
	sort_u32(s_gv_gyr_us, M14_GOLDEN_COUNT);
	sort_u32(s_gv_fuse_us, M14_GOLDEN_COUNT);
	sort_u32(s_gv_acc_cyc, M14_GOLDEN_COUNT);
	sort_u32(s_gv_gyr_cyc, M14_GOLDEN_COUNT);
	sort_u32(s_gv_fuse_cyc, M14_GOLDEN_COUNT);
	const size_t p95_idx = (M14_GOLDEN_COUNT * 95U) / 100U;

	LOG_INF("TFLM_GOLDEN_50 dwt=%s acc_match=%u/50 gyr_match=%u/50 fuse_match=%u/50 max_dq_acc=%d mean_dq_acc_milli=%u max_dq_gyr=%d mean_dq_gyr_milli=%u",
		dwt_ok ? "ON" : "OFF", acc_match, gyr_match, fuse_match,
		max_dq_acc, (uint32_t)((sum_dq_acc * 1000ULL) / (M14_GOLDEN_COUNT * 2U)),
		max_dq_gyr, (uint32_t)((sum_dq_gyr * 1000ULL) / (M14_GOLDEN_COUNT * 2U)));
	k_msleep(10);
	LOG_INF("TFLM_LATENCY_US acc=(%u/%u/%u) gyr=(%u/%u/%u) fuse_only=(%u/%u/%u)",
		(uint32_t)(acc_sum_us / M14_GOLDEN_COUNT), s_gv_acc_us[p95_idx], s_gv_acc_us[M14_GOLDEN_COUNT - 1U],
		(uint32_t)(gyr_sum_us / M14_GOLDEN_COUNT), s_gv_gyr_us[p95_idx], s_gv_gyr_us[M14_GOLDEN_COUNT - 1U],
		(uint32_t)(fuse_sum_us / M14_GOLDEN_COUNT), s_gv_fuse_us[p95_idx], s_gv_fuse_us[M14_GOLDEN_COUNT - 1U]);
	if (dwt_ok) {
		LOG_INF("TFLM_DWT_CYC acc=(%u/%u/%u) gyr=(%u/%u/%u) fuse_only=(%u/%u/%u)",
			(uint32_t)(acc_sum_cyc / M14_GOLDEN_COUNT), s_gv_acc_cyc[p95_idx], s_gv_acc_cyc[M14_GOLDEN_COUNT - 1U],
			(uint32_t)(gyr_sum_cyc / M14_GOLDEN_COUNT), s_gv_gyr_cyc[p95_idx], s_gv_gyr_cyc[M14_GOLDEN_COUNT - 1U],
			(uint32_t)(fuse_sum_cyc / M14_GOLDEN_COUNT), s_gv_fuse_cyc[p95_idx], s_gv_fuse_cyc[M14_GOLDEN_COUNT - 1U]);
	}
	k_msleep(10);

	/* 2. End-to-End RAW int16 -> Causal LPF42 -> 100Hz/200Hz -> Quantize benchmark + T052 parity check. */
	uint64_t pf_sum_us = 0ULL, ph_sum_us = 0ULL, pf_sum_cyc = 0ULL, ph_sum_cyc = 0ULL;

	for (uint32_t rep = 0U; rep < WARMUP_RUNS + M14_GOLDEN_COUNT; ++rep) {
		struct lpf42_state bench_lpf = {0};
		const uint32_t k_s = k_cycle_get_32();
		const uint32_t c_s = read_dwt_cycles();
		for (uint32_t k = 0U; k < M15_E2E_RAW_LEN; ++k) {
			float raw_g[3], filt_g[3];
			for (int c = 0; c < 3; ++c) {
				raw_g[c] = ((float)g_e2e_raw_acc[k * 3U + c]) / 4096.0f;
			}
			lpf42_step(&bench_lpf, raw_g, filt_g);
			quantize_gyr_sample(&g_e2e_raw_gyr[k * 3U], &s_e2e_gyr_q[k * 3U]);
			if (k >= 200U && (k % 2U) == 0U) {
				quantize_acc_sample(filt_g, &s_e2e_acc_q[((k - 200U) / 2U) * 3U]);
			}
		}
		const uint32_t c_e = read_dwt_cycles();
		const uint32_t k_e = k_cycle_get_32();

		/* Measure 0.5s runtime hop preprocessing (100 samples @ 200 Hz). */
		const uint32_t k_h0 = k_cycle_get_32();
		const uint32_t c_h0 = read_dwt_cycles();
		for (uint32_t k = 0U; k < HOP_SAMPLES_200HZ; ++k) {
			float raw_g[3], filt_g[3];
			for (int c = 0; c < 3; ++c) {
				raw_g[c] = ((float)g_e2e_raw_acc[k * 3U + c]) / 4096.0f;
			}
			lpf42_step(&bench_lpf, raw_g, filt_g);
			quantize_gyr_sample(&g_e2e_raw_gyr[k * 3U], &s_e2e_gyr_q[k * 3U]);
			if ((k % 2U) == 0U) {
				quantize_acc_sample(filt_g, &s_e2e_acc_q[(k / 2U) * 3U]);
			}
		}
		const uint32_t c_h1 = read_dwt_cycles();
		const uint32_t k_h1 = k_cycle_get_32();
		if (rep >= WARMUP_RUNS) {
			const uint32_t idx = rep - WARMUP_RUNS;
			s_pre_full_us[idx] = k_cyc_to_us_near32(k_e - k_s);
			s_pre_hop_us[idx] = k_cyc_to_us_near32(k_h1 - k_h0);
			s_pre_full_cyc[idx] = c_e - c_s;
			s_pre_hop_cyc[idx] = c_h1 - c_h0;
			pf_sum_us += s_pre_full_us[idx];
			ph_sum_us += s_pre_hop_us[idx];
			pf_sum_cyc += s_pre_full_cyc[idx];
			ph_sum_cyc += s_pre_hop_cyc[idx];
		}
	}
	sort_u32(s_pre_full_us, M14_GOLDEN_COUNT);
	sort_u32(s_pre_hop_us, M14_GOLDEN_COUNT);
	sort_u32(s_pre_full_cyc, M14_GOLDEN_COUNT);
	sort_u32(s_pre_hop_cyc, M14_GOLDEN_COUNT);
	LOG_INF("TFLM_PREPROC_US hop100=(%u/%u/%u) full400=(%u/%u/%u)",
		(uint32_t)(ph_sum_us / M14_GOLDEN_COUNT), s_pre_hop_us[p95_idx], s_pre_hop_us[M14_GOLDEN_COUNT - 1U],
		(uint32_t)(pf_sum_us / M14_GOLDEN_COUNT), s_pre_full_us[p95_idx], s_pre_full_us[M14_GOLDEN_COUNT - 1U]);
	if (dwt_ok) {
		LOG_INF("TFLM_PREPROC_CYC hop100=(%u/%u/%u) full400=(%u/%u/%u)",
			(uint32_t)(ph_sum_cyc / M14_GOLDEN_COUNT), s_pre_hop_cyc[p95_idx], s_pre_hop_cyc[M14_GOLDEN_COUNT - 1U],
			(uint32_t)(pf_sum_cyc / M14_GOLDEN_COUNT), s_pre_full_cyc[p95_idx], s_pre_full_cyc[M14_GOLDEN_COUNT - 1U]);
	}

	struct lpf42_state e2e_lpf = {0};
	int32_t max_in_dq_acc = 0, max_in_dq_gyr = 0;

	for (uint32_t k = 0U; k < M15_E2E_RAW_LEN; ++k) {
		float raw_g[3];
		float filt_g[3];
		for (int c = 0; c < 3; ++c) {
			raw_g[c] = ((float)g_e2e_raw_acc[k * 3U + c]) / 4096.0f;
		}
		lpf42_step(&e2e_lpf, raw_g, filt_g);
		quantize_gyr_sample(&g_e2e_raw_gyr[k * 3U], &s_e2e_gyr_q[k * 3U]);
		if (k >= 200U && (k % 2U) == 0U) {
			const uint32_t idx100 = (k - 200U) / 2U;
			quantize_acc_sample(filt_g, &s_e2e_acc_q[idx100 * 3U]);
		}
	}
	for (uint32_t i = 0U; i < EXP11A_ACC_SEQ_LEN * EXP11A_ACC_CH; ++i) {
		int32_t d = (int32_t)s_e2e_acc_q[i] - (int32_t)g_e2e_acc_qin_ref[i];
		if (d < 0) d = -d;
		if (d > max_in_dq_acc) max_in_dq_acc = d;
	}
	for (uint32_t i = 0U; i < E7_GYR_SEQ_LEN * E7_GYR_CH; ++i) {
		int32_t d = (int32_t)s_e2e_gyr_q[i] - (int32_t)g_e2e_gyr_qin_ref[i];
		if (d < 0) d = -d;
		if (d > max_in_dq_gyr) max_in_dq_gyr = d;
	}
	(void)run_one_pair(s_e2e_acc_q, s_e2e_gyr_q, qa, qg, &pa, &pg, &pf, &au, &gu, &fu, &ac, &gc, &fc);
	const uint8_t e2e_pred = (pf >= 0.5f) ? 1U : 0U;
	LOG_INF("TFLM_E2E_RAW in_dq_acc=%d in_dq_gyr=%d qa=[%d,%d] ref=[%d,%d] qg=[%d,%d] ref=[%d,%d] pf_permille=%u pred=%u ref_pred=%u",
		max_in_dq_acc, max_in_dq_gyr,
		qa[0], qa[1], g_e2e_acc_qout_ref[0], g_e2e_acc_qout_ref[1],
		qg[0], qg[1], g_e2e_gyr_qout_ref[0], g_e2e_gyr_qout_ref[1],
		(uint32_t)(pf * 1000.0f), e2e_pred, g_e2e_expected_pred);
	k_msleep(20);
}
#endif

static void ml_dsp_thread_fn(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	tflite::InitializeTarget();
	const bool dwt_ok = dwt_cycles_init();

	const tflite::Model *m_acc = tflite::GetModel(g_exp11a_acc_sepcnn_int8_tflite);
	const tflite::Model *m_gyr = tflite::GetModel(g_e7_gyr_cnn_int8_tflite);
	if (m_acc->version() != TFLITE_SCHEMA_VERSION || m_gyr->version() != TFLITE_SCHEMA_VERSION) {
		LOG_ERR("TFLM schema mismatch");
		return;
	}

	/* Only register the exact operators used by EXP11A ACC SepCNN (6) and GYR CNN (5). */
	static tflite::MicroMutableOpResolver<6> s_acc_resolver;
	s_acc_resolver.AddConv2D();
	s_acc_resolver.AddDepthwiseConv2D();
	s_acc_resolver.AddMaxPool2D();
	s_acc_resolver.AddMean();
	s_acc_resolver.AddFullyConnected();
	s_acc_resolver.AddSoftmax();

	static tflite::MicroMutableOpResolver<5> s_gyr_resolver;
	s_gyr_resolver.AddConv2D();
	s_gyr_resolver.AddMaxPool2D();
	s_gyr_resolver.AddMean();
	s_gyr_resolver.AddFullyConnected();
	s_gyr_resolver.AddSoftmax();

	s_acc_interp = new (s_acc_interp_storage) tflite::RecordingMicroInterpreter(
		m_acc, s_acc_resolver, s_acc_arena, sizeof(s_acc_arena));
	s_gyr_interp = new (s_gyr_interp_storage) tflite::RecordingMicroInterpreter(
		m_gyr, s_gyr_resolver, s_gyr_arena, sizeof(s_gyr_arena));

	if (s_acc_interp->AllocateTensors() != kTfLiteOk ||
	    s_gyr_interp->AllocateTensors() != kTfLiteOk) {
		LOG_ERR("TFLM AllocateTensors failed");
		return;
	}

	s_acc_in = s_acc_interp->input(0);
	s_acc_out = s_acc_interp->output(0);
	s_gyr_in = s_gyr_interp->input(0);
	s_gyr_out = s_gyr_interp->output(0);

	const int acc_in_d[4] = {1, 1, EXP11A_ACC_SEQ_LEN, EXP11A_ACC_CH};
	const int gyr_in_d[4] = {1, 1, E7_GYR_SEQ_LEN, E7_GYR_CH};
	const int out_d[2] = {1, 2};
	if (!validate_io_tensor("ACC_IN", s_acc_in, acc_in_d, 4, EXP11A_ACC_IN_SCALE, EXP11A_ACC_IN_ZP) ||
	    !validate_io_tensor("ACC_OUT", s_acc_out, out_d, 2, EXP11A_ACC_OUT_SCALE, EXP11A_ACC_OUT_ZP) ||
	    !validate_io_tensor("GYR_IN", s_gyr_in, gyr_in_d, 4, E7_GYR_IN_SCALE, E7_GYR_IN_ZP) ||
	    !validate_io_tensor("GYR_OUT", s_gyr_out, out_d, 2, E7_GYR_OUT_SCALE, E7_GYR_OUT_ZP)) {
		return;
	}

	const uint32_t acc_used = (uint32_t)s_acc_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetUsedBytes();
	const uint32_t acc_head = (uint32_t)s_acc_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetNonPersistentUsedBytes();
	const uint32_t acc_tail = (uint32_t)s_acc_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetPersistentUsedBytes();
	const uint32_t gyr_used = (uint32_t)s_gyr_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetUsedBytes();
	const uint32_t gyr_head = (uint32_t)s_gyr_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetNonPersistentUsedBytes();
	const uint32_t gyr_tail = (uint32_t)s_gyr_interp->GetMicroAllocator().GetSimpleMemoryAllocator()->GetPersistentUsedBytes();
	LOG_INF("TFLM_BOOT_PASS cmsis_nn=%d acc_arena=%u/%u B (h=%u,t=%u) gyr_arena=%u/%u B (h=%u,t=%u) models_bytes=%u+%u",
		IS_ENABLED(CONFIG_TENSORFLOW_LITE_MICRO_CMSIS_NN_KERNELS),
		acc_used, (uint32_t)sizeof(s_acc_arena), acc_head, acc_tail,
		gyr_used, (uint32_t)sizeof(s_gyr_arena), gyr_head, gyr_tail,
		(uint32_t)sizeof(g_exp11a_acc_sepcnn_int8_tflite),
		(uint32_t)sizeof(g_e7_gyr_cnn_int8_tflite));
	k_msleep(20);
#if IS_ENABLED(CONFIG_WATCH_CLOCK_TFLM_GOLDEN_TEST)
	{
		size_t st_ml = 0U, st_main = 0U;
#if IS_ENABLED(CONFIG_INIT_STACKS) && IS_ENABLED(CONFIG_THREAD_STACK_INFO)
		(void)k_thread_stack_space_get(s_ml_tid, &st_ml);
		if (s_main_tid != nullptr) {
			(void)k_thread_stack_space_get(s_main_tid, &st_main);
		}
#endif
		LOG_INF("TFLM_STACK_BOOT ml_stk_free=%u/%u main_stk_free=%u",
			(uint32_t)st_ml, (uint32_t)ML_THREAD_STACK_BYTES, (uint32_t)st_main);
	}
#endif

	k_spinlock_key_t skey = k_spin_lock(&s_stats_lock);
	s_stats.acc_arena_used_bytes = acc_used;
	s_stats.gyr_arena_used_bytes = gyr_used;
	s_stats.models_ready = true;
	k_spin_unlock(&s_stats_lock, skey);

#if IS_ENABLED(CONFIG_WATCH_CLOCK_TFLM_GOLDEN_TEST)
	run_golden_and_e2e_self_test(dwt_ok);
#endif

	uint32_t last_stats_ms = k_uptime_get_32();
	uint32_t live_acc_sum_us = 0U, live_gyr_sum_us = 0U, live_count_win = 0U;

	while (true) {
		(void)k_sem_take(&s_ml_sem, K_MSEC(500));

		while (true) {
			struct imu_ingest_item item;
			bool got = false;
			k_spinlock_key_t rkey = k_spin_lock(&s_ring_lock);
			if (s_ring_count > 0U) {
				item = s_imu_ring[s_ring_tail];
				s_ring_tail = (s_ring_tail + 1U) % IMU_INGEST_RING_CAP;
				--s_ring_count;
				got = true;
			}
			k_spin_unlock(&s_ring_lock, rkey);
			if (!got) {
				break;
			}

			float acc_raw_g[3];
			float acc_filt_g[3];
			for (int c = 0; c < 3; ++c) {
				acc_raw_g[c] = ((float)item.a[c]) / 4096.0f;
			}
			lpf42_step(&s_live_lpf, acc_raw_g, acc_filt_g);

			/* Shift 200 Hz GYR ring by 1 sample and push newest sample. */
			memmove(&s_live_gyr_q[0], &s_live_gyr_q[3], (E7_GYR_SEQ_LEN - 1U) * E7_GYR_CH);
			quantize_gyr_sample(item.g, &s_live_gyr_q[(E7_GYR_SEQ_LEN - 1U) * E7_GYR_CH]);

			if ((s_live_sample_200_count % 2U) == 0U) {
				memmove(&s_live_acc_q[0], &s_live_acc_q[3],
					(EXP11A_ACC_SEQ_LEN - 1U) * EXP11A_ACC_CH);
				quantize_acc_sample(acc_filt_g,
						    &s_live_acc_q[(EXP11A_ACC_SEQ_LEN - 1U) * EXP11A_ACC_CH]);
			}
			++s_live_sample_200_count;

			if (s_live_sample_200_count >= E7_GYR_SEQ_LEN &&
			    (s_live_sample_200_count % HOP_SAMPLES_200HZ) == 0U) {
				int8_t qa[2], qg[2];
				float pa = 0.0f, pg = 0.0f, pf = 0.0f;
				uint32_t au = 0U, gu = 0U, fu = 0U, ac = 0U, gc = 0U;
				if (run_one_pair(s_live_acc_q, s_live_gyr_q, qa, qg,
						 &pa, &pg, &pf, &au, &gu, &fu, &ac, &gc) == 0) {
					const uint8_t pred = (pf >= 0.5f) ? 1U : 0U;
					live_acc_sum_us += au;
					live_gyr_sum_us += gu;
					++live_count_win;

					k_spinlock_key_t st_key = k_spin_lock(&s_stats_lock);
					++s_stats.inferences_total;
					if (pred == 0U) {
						++s_stats.inferences_heel;
					} else {
						++s_stats.inferences_forefoot;
					}
					s_stats.acc_lat_us_last = au;
					s_stats.gyr_lat_us_last = gu;
					if (fu > s_stats.fuse_lat_us_max) {
						s_stats.fuse_lat_us_max = fu;
					}
					s_stats.ring_drop_count = (uint32_t)atomic_get(&s_ring_drops);
					s_stats.last_q_acc_ff = qa[1];
					s_stats.last_q_gyr_ff = qg[1];
					s_stats.last_p_fuse_permille = (uint16_t)(pf * 1000.0f);
					s_stats.last_pred = pred;
					k_spin_unlock(&s_stats_lock, st_key);
				}
			}
		}

		const uint32_t now_ms = k_uptime_get_32();
		if (((uint32_t)(now_ms - last_stats_ms)) >= LIVE_STATS_INTERVAL_MS) {
			last_stats_ms = now_ms;
			size_t unused_ml = 0U, unused_main = 0U;
#if IS_ENABLED(CONFIG_INIT_STACKS) && IS_ENABLED(CONFIG_THREAD_STACK_INFO)
			(void)k_thread_stack_space_get(s_ml_tid, &unused_ml);
			if (s_main_tid != nullptr) {
				(void)k_thread_stack_space_get(s_main_tid, &unused_main);
			}
#endif
			uint32_t fifo_ovf = 0U, i2c_err = 0U;
			bmi260_get_fifo_error_counts(&fifo_ovf, &i2c_err);

			k_spinlock_key_t st_key = k_spin_lock(&s_stats_lock);
			struct tinyml_live_stats snap = s_stats;
			k_spin_unlock(&s_stats_lock, st_key);

			struct oled_display_diag oled_diag;
			oled_display_get_diag(&oled_diag);
			const uint32_t avg_au = live_count_win ? (live_acc_sum_us / live_count_win) : 0U;
			const uint32_t avg_gu = live_count_win ? (live_gyr_sum_us / live_count_win) : 0U;
			LOG_INF("TFLM_LIVE n=%u H=%u F=%u last_pred=%s p=%u acc_avg_us=%u gyr_avg_us=%u max_fuse_us=%u ovf=%u i2c_err=%u ring_drop=%u ble=%d oled=%d(max_us=%u,pg=%u) ml_stk_free=%u main_stk_free=%u",
				snap.inferences_total, snap.inferences_heel, snap.inferences_forefoot,
				(snap.last_pred == 0U) ? "HEEL" : "FF", snap.last_p_fuse_permille,
				avg_au, avg_gu, snap.fuse_lat_us_max, fifo_ovf, i2c_err,
				(uint32_t)atomic_get(&s_ring_drops),
				watch_clock_ble_is_connected() ? 1 : 0,
				oled_display_is_ready() ? 1 : 0,
				oled_diag.max_flush_us, oled_diag.dirty_pages_max,
				(uint32_t)unused_ml, (uint32_t)unused_main);
		}
	}
}

} /* namespace */

int tinyml_runner_init(void)
{
	if (s_ml_tid != nullptr) {
		return 0;
	}
	s_main_tid = k_current_get();
	s_ml_tid = k_thread_create(&s_ml_thread, s_ml_stack, K_THREAD_STACK_SIZEOF(s_ml_stack),
				   ml_dsp_thread_fn, nullptr, nullptr, nullptr,
				   ML_THREAD_PRIO, 0, K_NO_WAIT);
	(void)k_thread_name_set(s_ml_tid, "ml_dsp");
	return 0;
}

void tinyml_runner_on_imu_batch(const struct bmi260_fifo_sample *samples,
				  size_t sample_count,
				  bool fifo_overflow_seen)
{
	ARG_UNUSED(fifo_overflow_seen);
	if (samples == nullptr || sample_count == 0U || s_ml_tid == nullptr) {
		return;
	}
	k_spinlock_key_t key = k_spin_lock(&s_ring_lock);
	for (size_t i = 0U; i < sample_count; ++i) {
		if (s_ring_count >= IMU_INGEST_RING_CAP) {
			atomic_inc(&s_ring_drops);
			continue;
		}
		for (int c = 0; c < 3; ++c) {
			s_imu_ring[s_ring_head].a[c] = samples[i].accel[c];
			s_imu_ring[s_ring_head].g[c] = samples[i].gyro[c];
		}
		s_ring_head = (s_ring_head + 1U) % IMU_INGEST_RING_CAP;
		++s_ring_count;
	}
	k_spin_unlock(&s_ring_lock, key);
	k_sem_give(&s_ml_sem);
}

void tinyml_runner_get_stats(struct tinyml_live_stats *stats_out)
{
	if (stats_out == nullptr) {
		return;
	}
	k_spinlock_key_t key = k_spin_lock(&s_stats_lock);
	*stats_out = s_stats;
	k_spin_unlock(&s_stats_lock, key);
}
