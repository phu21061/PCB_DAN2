#pragma once
#include <stdint.h>

#define EXP11A_ACC_SEQ_LEN 100
#define EXP11A_ACC_CH 3
#define EXP11A_ACC_CLIP_G 2.0f
#define E7_GYR_SEQ_LEN 400
#define E7_GYR_CH 3
#define EXP11A_ACC_IN_SCALE 0.026035469f
#define EXP11A_ACC_IN_ZP (-7)
#define EXP11A_ACC_OUT_SCALE 0.003906250f
#define EXP11A_ACC_OUT_ZP (-128)
#define E7_GYR_IN_SCALE 0.042400990f
#define E7_GYR_IN_ZP (-1)
#define E7_GYR_OUT_SCALE 0.003906250f
#define E7_GYR_OUT_ZP (-128)

static const float EXP11A_ACC_MEAN[3] = { 0.23229440f, -0.76211995f, -0.10054636f };
static const float EXP11A_ACC_STD[3]  = { 0.98306954f, 0.99270469f, 0.60239494f };
static const float E7_GYR_MEAN[3]     = { -23.39326477f, 3.74505234f, -5.41767311f };
static const float E7_GYR_STD[3]      = { 121.27152252f, 178.83808899f, 152.88903809f };
// Scipy butter(4, 42.0, btype='lowpass', fs=202.04, output='sos') [2 biquads x 6] & sosfilt_zi [2x2]
static const float CAUSAL_LPF_42HZ_SOS[12] = { 0.052623989f, 0.105247978f, 0.052623989f, 1.000000000f, -0.276544546f, 0.057242369f, 1.000000000f, 2.000000000f, 1.000000000f, 1.000000000f, -0.382034787f, 0.460536354f };
static const float CAUSAL_LPF_42HZ_ZI[4]   = { 0.217001403f, 0.037189993f, 0.730374608f, -0.190910962f };
// Scipy butter(4, 18.0, btype='lowpass', fs=202.04, output='sos') for 50Hz branch anti-aliasing (-12.55dB @25Hz)
static const float CAUSAL_LPF_18HZ_SOS[12] = { 0.003247175f, 0.006494351f, 0.003247175f, 1.000000000f, -1.136973552f, 0.341761878f, 1.000000000f, 2.000000000f, 1.000000000f, 1.000000000f, -1.408528706f, 0.662228746f };
static const float CAUSAL_LPF_18HZ_ZI[4]   = { 0.060177835f, -0.018429075f, 0.936574990f, -0.598803736f };
