# WatchClock-EdgeAI

**Custom nRF54L15 Wrist-Worn Wearable for Edge TinyML Gait Biomechanics, Running Foot-Strike Classification, Step Counting, and Offline Fall Detection**

![Custom 50x50 mm PCB Top Render](watch_clock_50mm_release_2026-11-18/renders/watch_clock_top.png)

---

## 1. Project Overview

**WatchClock-EdgeAI** (`watch_clock`) is a full-stack embedded systems, custom PCB, mobile companion, and Edge AI research project built on a custom **50 × 50 mm** two-layer smartwatch board powered by a **Nordic nRF54L15 (`ME54BS12`)** SoC (`Cortex-M33 @ 128 MHz`, `256 KiB SRAM`, `1.5 MB RRAM`), a **Bosch BMI260** 6-axis IMU (`200 Hz` hardware FIFO), an **Ai-Thinker GP-02** GNSS module (`UART30`), a `128 × 64` I2C OLED display, and a low-side transistor-driven buzzer.

Rather than relying on cloud offloading, the system executes dual-mode **Zephyr RTOS / nRF Connect SDK v3.4.3** firmware:
- **`collect` mode**: Streams lossless raw `int16` 6-axis IMU batches (`±8g`, `±1000 dps`, `200 Hz`) over a custom `148 B` BLE GATT v2 protocol to either a Kotlin Android ForegroundService collector or a local FastAPI + Bleak web collector, while isolating OLED I2C transactions during active recording (`Mode B`) for zero-drop Sensor Time synchronization.
- **`inference` mode**: Executes **Full-Integer INT8 TensorFlow Lite Micro + ARM CMSIS-NN** neural networks (`EXP11A`: dual-branch `ACC 1D-SepCNN + GYR 1D-CNN`) directly on the nRF54L15 (`327,808 B FLASH`, `96,220 B RAM`), achieving **50/50 golden vector label parity** and **0 LSB end-to-end quantization divergence** against Python `TFLite INT8`.

This repository reflects verified checkpoint baseline **`a15dbc7`** (`Collect V1` + `M15` PCB TinyML benchmark + `M07` Android Companion + `M08` Video-IMU Ground Truth tooling).

---

## 2. Problem Statement & System Objectives

Classifying running foot-strike pattern (*Heel Strike* vs. *Forefoot Strike*) from a **single wrist-worn IMU**—as opposed to a shoe-mounted pod—is biomechanically challenging because impact transients are heavily attenuated and modulated by individual arm-swing kinematics. Simultaneously, a wearable sports & safety device must monitor gait metrics and detect severe falls under strict **SRAM (`256 KiB`)**, **battery**, and **`I2C` bus bandwidth** constraints.

| Priority | Capability | Method & Status at `a15dbc7` |
| :--- | :--- | :--- |
| **`P0`** | **Foot-Strike Classification (`HEEL` vs. `FOREFOOT`)** | **`EXP11A` Dual-Branch TinyML INT8** (`ACC 1D-SepCNN 100 Hz 1s` + `GYR 1D-CNN 200 Hz 2s`, `50/50` fusion). Evaluated via 3-subject LOSO + StrikeWatch cross-study and benchmarked live on `nRF54L15` (`M15` PCB `TEST_PASSED`). |
| **`P0`** *(Staged)* | **Fall Detection (`FALL` vs. `NON_FALL`)** | **Causal Axis-Invariant 4-ch FSM + Lightweight `1D-CNN @ 50 Hz`**. Evaluated offline on `WEDA-FALL` (14-fold LOSO) + hard-negative running segments (`M14`/`M15`); MCU firmware integration planned in `M20`. |
| **`P1`** | **Step Counter & Cadence (`IDLE` / `WALK` / `RUN`)** | **Causal `O(1)`-per-sample DSP Pedometer @ `50 Hz`** (`18 Hz` Butterworth anti-aliasing, adaptive threshold, 3-step periodicity gate). Benchmarked against `Clemson` (90 trials) and `6 × 30s` manual video clips (`MAPE = 1.67%`). |
| **Support** | **BLE Telemetry, GNSS, OLED, Buzzer** | Bidirectional GATT v2 (`CTRL / STREAM / STATUS`), `GP-02` outdoor 3D fix verified (`speed accuracy unverified`), I2C OLED (`Mode B` isolation), GPIO passive buzzer (`driver ready, HW burst pending safe measurement`). |

---

## 3. Hardware Architecture

All firmware pin definitions in [`firmware/bringup/boards/watch_clock/watch_clock_nrf54l15_cpuapp.dts`](firmware/bringup/boards/watch_clock/watch_clock_nrf54l15_cpuapp.dts) map directly to the custom `watch_clock_50mm_release_2026-11-18` PCB (`50 × 50 mm`, 2-layer FR-4 `1.0 mm`).

<p align="center">
  <img src="watch_clock_50mm_release_2026-11-18/renders/watch_clock_top.png" width="46%" alt="PCB Top View" />
  <img src="watch_clock_50mm_release_2026-11-18/renders/watch_clock_bottom.png" width="46%" alt="PCB Bottom View" />
</p>

### Key Subsystems & Pin Mapping

| Component | Part / Module | MCU Interface / Pins | Verified Configuration & Notes |
| :--- | :--- | :--- | :--- |
| **MCU & BLE** | MinewSemi `ME54BS12` (`nRF54L15`) | `Cortex-M33 @ 128 MHz`, HFXO `32 MHz`, internal LFRC | `256 KiB` SRAM, `1,524 KiB` app RRAM, internal LFRC (`no external 32.768 kHz XTAL`) |
| **6-Axis IMU** | **Bosch `BMI260`** *(CAD footprint called `BMI270`)* | `&i2c21` (`P1.11` SCL, `P1.12` SDA, `100 kHz`), `INT1` on `P1.13` | Addr `0x68`, `CHIP_ID = 0x27`, `8192 B` config blob, `200 Hz` Header FIFO, `±8g`, `±1000 dps`, 6-pose static ACC verified |
| **GNSS** | Ai-Thinker `GP-02` (`AT6558R`) | `&uart30` (`P0.00` TX, `P0.01` RX, `9600 bps`), `P0.02` `N/F` | Outdoor 3D fix verified (`P0.02=HIGH`); note `P3.3V` hardwired to `+3.3V` (`~5 mA` sleep when `P0.02=LOW`) |
| **OLED** | `128 × 64` I2C Monochrome (`J3`) | Shared `&i2c21` (`P1.11 / P1.12`) | Page-chunked TX (`<= 128 B/op`); isolated during `collect` recording (`Mode B`). Bench unit pad pending rework |
| **Buzzer** | `9056-TS` Passive via `MMBT2222A` (`Q1`) | `P0.03` (`&gpio0 3`) via `1 kΩ`, flyback `1N4148WS` | Kept inactive at boot; hardware acoustic test deferred |
| **Power & USB** | `USB-C` -> `TP4056` (`240 mA`) -> `DW01A`+`FS8205` -> `SW2` -> `ME6211` (`+3.3V`) | No `B+` ADC divider | Battery health inferred via internal `VDD` / `POFCON` brown-out threshold only |

### Standardized Left-Dorsal Wrist Axis Convention (Raw BMI260, No Firmware Remap)
- `+X` → toward **hand** (`J3` edge) | `-X` → toward **elbow** (`USB-C` edge)
- `+Y` → toward **pinky** (`Buzzer` edge) | `-Y` → toward **thumb** (`SW1/SW2` edge)
- `+Z` → **outward** from dorsal wrist (`OLED` face) | `-Z` → toward **skin** (PCB bottom)

---

## 4. System Architecture

```mermaid
flowchart TB
    subgraph HW["Custom Wearable PCB (50x50 mm nRF54L15)"]
        IMU["Bosch BMI260\n200 Hz Header FIFO\n±8g / ±1000 dps"]
        MCU["nRF54L15 (Cortex-M33 @ 128 MHz)\nZephyr RTOS + SoftDevice BLE\nMode 1: Collect | Mode 2: TFLM+CMSIS-NN"]
        GPS["GP-02 GNSS (UART30)"]
        OLED["128x64 OLED (I2C21)"]
        IMU -->|"INT1 P1.13 + I2C21"| MCU
        GPS -->|"NMEA 9600 bps"| MCU
        MCU <-->|"Shared I2C21 (Mode B Isolated)"| OLED
    end

    subgraph MOBILE["Companion & Field Acquisition"]
        ANDROID["Android Native App (Kotlin + Compose)\nBleConnectionManager + ForegroundService\nOffline .bin / _meta.json / _quality.json / .zip"]
        WEB["Local Web Collector (Python FastAPI + Bleak)\nLAN Wi-Fi UI + LAN Sync Server"]
    end

    subgraph PIPELINE["PC Ground Truth & Edge ML Pipeline"]
        GT["M08 Sync & Video GT Tooling\nFFmpeg/PyAV VFR PTS + OpenCV ROI Step Assist"]
        ML["ML Training & INT8 Export (tools/ml/)\nLOSO Zero-Leakage | EXP11A Dual-Branch\nWEDA-FALL HNM | Clemson DSP"]
        GV["3-Tier Verification\nFloat32 <-> Py INT8 <-> nRF54L15 RTT"]
    end

    MCU <-->|"BLE GATT v2\nCTRL / STREAM (148 B) / STATUS"| ANDROID
    MCU <-->|"BLE GATT v2"| WEB
    ANDROID -->|"LAN ZIP Sync (X-Collector-Token)"| WEB
    WEB --> GT
    GT -->|"Verified Segments & Holdout"| ML
    ML -->|"C Arrays (tflite + scaler_params + golden_vectors)"| GV
    GV -->|"Embedded INT8 Firmware (-Mode inference)"| MCU
```

---

## 5. End-to-End Firmware, TinyML & BLE Data Pipeline

```mermaid
flowchart LR
    ISR["INT1 GPIO ISR\n(P1.13 @ 200 Hz)"] -->|"k_sem"| ACQ["imu_acq_thread\nFIFO Burst Read (bmi260_fifo.c)\nSensor Time Anchor + 64-bit idx"]

    ACQ -->|"-Mode collect"| RING["Bounded Static Batch Ring\n64 x 148 B = 9.25 KiB\n(Zero Dynamic Alloc)"]
    RING -->|"Backpressure Sem\n+ MTU Fragmenter"| TX["ble_tx_thread\nGATT Notify STREAM (...def6)"]

    ACQ -->|"-Mode inference"| LPF["Causal 4th-Order LPF\n42 Hz (AI) & 18 Hz (DSP 4:1)"]
    LPF -->|"50 Hz ACC Mag"| DSP["CausalStepDetector + Activity Gate\n(IDLE / WALK / RUN)"]
    LPF -->|"100 Hz ACC 1s + 200 Hz GYR 2s\n(Active when gated / bench)"| TFLM["TFLite Micro + CMSIS-NN\nACC SepCNN (6.5 KiB) -> GYR CNN (12.3 KiB)\n50/50 Probability Fusion"]
    LPF -.->|"50 Hz 4-ch Invariant (M20)"| FALL["Offline-Validated Fall FSM + CNN\n(Staged Integration)"]
```

---

## 6. BLE GATT Protocol v2 & Dual-Mode Capability Framing

Defined in [`firmware/bringup/include/services/ble_protocol.h`](firmware/bringup/include/services/ble_protocol.h) and [`docs/DATA_PROTOCOL.md`](docs/DATA_PROTOCOL.md), both `collect` and `inference` firmwares share the primary GATT service `12345678-1234-5678-1234-56789abcdef0` so one Android companion codebase can inspect capabilities dynamically without fragile reconnect loops.

```mermaid
sequenceDiagram
    participant App as Android / Python Client
    participant BLE as nRF54L15 GATT Server
    App->>BLE: Connect + Exchange MTU (target 247 B)
    App->>BLE: Discover Primary Service (...abcdef0)
    App->>BLE: Enable CCCD on CTRL (...abcdef2) & STATUS (...abcdef5)
    App->>BLE: Write CTRL GET_INFO (0x08) / Read STATUS
    BLE-->>App: Mode & Capabilities (;MODE=COLLECT or ;MODE=INFERENCE)
    alt MODE == COLLECT
        App->>BLE: Enable CCCD on STREAM (...abcdef6)
        App->>BLE: CTRL START (session_id, label_id) -> Pause OLED (Mode B)
        BLE-->>App: CTRL_ACK + SESSION_META (range ±8g/±1000dps, 200 Hz)
        loop 20 batches/s (50 ms/batch)
            BLE-->>App: STREAM Notify 148 B (proto_ver=2, 10 RAW samples) [or 2B frag if MTU < 151]
        end
        App->>BLE: CTRL STOP -> Flush tail (1..9 samples) -> Restore OLED
        BLE-->>App: STOP_SUMMARY (samples_produced, enqueued, sent, drops, overflows)
    else MODE == INFERENCE
        App->>App: STREAM not required for READY; stay on CTRL + STATUS
    end
```

### `148-Byte` Binary Batch Packet Layout (`proto_ver = 2`, Little-Endian)
- **`0..3` (`uint32_t`)**: `seq_num` (monotonic packet sequence per session)
- **`4..11` (`uint64_t`)**: `first_sample_index` (monotonic FIFO sample counter)
- **`12..19` (`uint64_t`)**: `t0_us` (`Sensor Time`-anchored microsecond timestamp of sample `0`, `0` if invalid)
- **`20..21` (`uint16_t`)**: `session_id` (host-assigned session key preventing cross-session mixing)
- **`22..23` (`uint16_t`)**: `gps_speed_cms` (`0xFFFF` if unavailable/unfixed)
- **`24` (`uint8_t`)**: `label_id` (`0=IDLE, 1=WALK, 2=HEEL, 3=FOREFOOT, 4=MIDFOOT, 5=SYNC, 6=TRANSITION`)
- **`25` (`uint8_t`)**: `sample_count` (`1..10`, supports short tail packets at `STOP`)
- **`26` (`uint8_t`)**: `flags` (`[7:6] proto_ver=2`, `[5] TAIL_LAST`, `[4] ACC_CLIP`, `[3] GYR_CLIP`, `[2] FIFO_OVF`, `[1] MARK`, `[0] TIMESTAMP_VALID`)
- **`27` (`uint8_t`)**: `dropped_batches` (saturating `uint8`, exact count in `STOP_SUMMARY`)
- **`28..147` (`int16_t[10][6]`)**: `10 × 6` raw sensor values `[ax, ay, az, gx, gy, gz]` without axis remapping

---

## 7. Causal Multi-Rate Signal Processing (`200 -> 100 -> 50 Hz`)

All preprocessing on the MCU runs causally using exact Direct-Form I/II `scipy.signal.butter(4, ...)` SOS filter coefficients + step-response initial state (`zi`) exported in [`firmware/bringup/include/ml/scaler_params.h`](firmware/bringup/include/ml/scaler_params.h)—zero future-sample lookahead (`sosfiltfilt` is never used in inference paths).

```mermaid
flowchart TD
    RAW["Raw BMI260 FIFO @ ~202.04 Hz\nint16 -> g (±8g) & dps (±1000 dps)"] --> LPF42["Causal 4th-Order Butterworth LPF\nfc = 42.0 Hz (2 biquads SOS)"]
    RAW --> LPF18["Causal 4th-Order Butterworth LPF\nfc = 18.0 Hz (-12.55 dB @ 25 Hz)"]

    LPF42 -->|"Downsample 2:1 -> ~100 Hz"| CLIP2G["Clip ACC to ±2.0 g\n(Aligns BMI260 ±8g -> StrikeWatch ±2g)"]
    CLIP2G -->|"Z-score + INT8 Quant (100x3)"| ACCNET["ACC 1D-SepCNN"]

    LPF42 -->|"Full Rate ~200 Hz"| GYRBUF["400-Sample (2s) Gyro Buffer\n(No ±2g clipping needed)"]
    GYRBUF -->|"Z-score + INT8 Quant (400x3)"| GYRNET["GYR 1D-CNN"]

    LPF18 -->|"Decimate 4:1 -> ~50 Hz"| STEP["CausalStepDetector (O(1)/sample)\nActivity Gate: IDLE / WALK / RUN"]
    LPF18 -->|"Decimate 4:1 -> ~50 Hz"| FALLFSM["Causal 4-ch Gravity-Invariant\nFall FSM + CNN (M20 Staged)"]
```

---

## 8. Edge AI & TinyML Models (`EXP11A` + Auxiliary Baselines)

Selected via strict causal ablation (`E0–E8`, `StrikeWatch EXP01–EXP11`) in [`tools/ml/`](tools/ml/):

1. **Foot-Strike Classifier (`EXP11A`, Deployed on PCB):**
   - **Branch A (`ACC 1D-SepCNN`)**: Input `(1, 1, 100, 3)` INT8 (`1s @ 100 Hz`, `±2g` clipped), depthwise + pointwise separable convolutions (`2,001` params, `63,964` MACs, **`11,248 B` `.tflite`**).
   - **Branch B (`GYR 1D-CNN`)**: Input `(1, 1, 400, 3)` INT8 (`2s @ 200 Hz`, unclipped `±1000 dps`), standard 1D-CNN over `Conv2D(1xK)` (`6,098` params, `915,264` MACs, **`12,536 B` `.tflite`**).
   - **Fusion**: Causal end-time (`t_end`) synchronized `50/50` dequantized probability average. Combines gyroscope wrist swing stability with cross-dataset accelerometer morphology learned from `StrikeWatch` + `WatchClock Pilot`.
   - **TFLM Operators**: Restricted `MicroMutableOpResolver` (`CONV_2D`, `DEPTHWISE_CONV_2D`, `MAX_POOL_2D`, `MEAN`, `FULLY_CONNECTED`, `SOFTMAX`) backed by `ARM CMSIS-NN` (`arm_convolve_wrapper_s8`, `arm_depthwise_conv_wrapper_s8`).
2. **Fall Detection (`WEDA-FALL HNM`, Offline Validated for `M20`):**
   - Input `(1, 1, 200, 4)` (`4s @ 50 Hz`): vertical-aligned gravity-invariant acceleration projections + magnitude + gyroscope norm, gated by Stage-1 FSM (impact peak + posture tilt `deg_change` + post-impact stillness). Model size **`12,456 B` `.tflite`** (`6,178` params, `473,664` MACs).
3. **Step Counter & Cadence (`CausalStepDetector`, Offline Validated):**
   - Causal high/low-pass `||a||` envelope, adaptive hysteresis peak detector, `240 ms` (`RUN`) / `340 ms` (`WALK`) refractory guard, and 3-step periodicity gate preventing isolated arm gestures from counting as steps.

---

## 9. Subject-Independent Training, INT8 Quantization & 3-Tier Verification

Every ML experiment enforces **strict subject isolation (`Subject-Independent Split` BEFORE overlapping window generation)** so shared windows between `Train` and `Test` never inflate accuracy.

```mermaid
flowchart LR
    DATA["Verified Segments\n(WatchClock P01-P03 + StrikeWatch SW_P01-12)\nHoldout T051/T056/T062 Locked Out"] --> SPLIT["LOSO Fold Split by Participant\n(Train Scalers + Rep Dataset Fit on Train Only)"]
    SPLIT --> TRAIN["PyTorch Training\n(Seeds 42, 101, 2026)"]
    TRAIN --> KERAS["Exact Keras Rebuild\n(max |Delta p| <= 1.2e-6)"]
    KERAS --> QAT["Post-Training Full-INT8\n(int8 in / int8 out, scale=1/256)"]

    QAT --> T1["Tier 1: Python Float32\nReference Metrics"]
    QAT --> T2["Tier 2: Python TFLite INT8\n50 Golden Vectors + E2E RAW"]
    QAT -->|"Export C Header\nexp11a_models.h"| T3["Tier 3: nRF54L15 PCB RTT\nTFLM + CMSIS-NN Benchmark"]

    T2 <-->|"50/50 Label Match\n0 LSB E2E T052 Diff"| T3
```

---

## 10. Hardware Power Management & `I2C21` Bus Arbitration

A core real-world discovery during `M03 TASK B` (`7` controlled `60s` trials across `OLED A/B/C` modes) revealed why early BLE recordings suffered `0.69%–14.01%` `ts_invalid` bursts (`37–51` samples per cluster): full-screen OLED transactions on the shared `100 kHz` `I2C21` bus stalled BMI260 FIFO drains past header/Sensor-Time boundaries. Implementing **Mode B** reduced `ts_invalid` to **`0.000%`** over a **30-minute continuous locked-screen BLE session (`T034`, `363,677` samples)**.

```mermaid
stateDiagram-v2
    [*] --> IDLE_OLED_ON : Boot & BMI260 200Hz Init
    IDLE_OLED_ON --> REC_PREP : BLE CTRL START Received
    REC_PREP --> RECORDING_MODE_B : Show REC Banner & Flush OLED I2C TX
    RECORDING_MODE_B --> RECORDING_MODE_B : Halt All OLED I2C Transactions\nBMI260 Owns 100% of I2C21\n(0.000% ts_invalid verified)
    RECORDING_MODE_B --> IDLE_OLED_ON : CTRL STOP / Auto-Stop / Disconnect -> Restore OLED
```

---

## 11. Android Companion App (`android/`)

Built in **Kotlin + Jetpack Compose (Material 3) + MVVM + Coroutines/Flow** ([`android/app/src/main/java/com/watchclock/app/`](android/app/src/main/java/com/watchclock/app/)):
- **Singleton BLE Engine (`BleConnectionManager`)**: Serialized `GattOperationQueue`, `BleLifecycleGuard` preventing double-connect races, stale GATT callback rejection, GATT service-cache refresh across Collect/Inference mode switches, and bounded auto-reconnect (`2.63–5.06 s` verified across power cycles).
- **Offline Background Recording (`WatchClockRecordingService`)**: `ForegroundService(connectedDevice)` with optional `PARTIAL_WAKE_LOCK`, lock-screen notification `MARK`/`STOP` controls, decoupled bounded queue writing `.bin` raw streams (`148 B` records compatible with Python Collector), `_meta.json`, and `_quality_report.json` (`PASS` / `WARNING` / `ERROR` separating `stop_reason` from `usable_for`).
- **Research UI & LAN Sync**: `Device`, `Collector` (countdown timer, downsampled live IMU chart, `RUN`-gated foot-strike metadata, ground-truth verifier), and `History` screens with ZIP bundle upload (`POST /api/sessions/import_bundle`, token-protected via `X-Collector-Token`).

---

## 12. Python Data Collector & Video Ground Truth Tooling (`tools/`)

- **Local Web & BLE Collector ([`tools/collector/`](tools/collector/))**: `FastAPI` + `WebSocket` + `Bleak` local server allowing laptop or phone browser control over Wi-Fi, raw `.bin` + `.csv` archival, signal quality auditing (`quality_auditor.py`), SHA-256 deduplicated Android ZIP sync (`android_sync.py`), and comprehensive unit tests.
- **Video–IMU Sync & Ground Truth Annotator ([`tools/ground_truth/`](tools/ground_truth/))**: Browser workspace (`/gt` and `/gt/step_blind`) using exact container **VFR PTS** (`PyAV` / `ffprobe`) with rotation handling, 1x/2x/4x foot-region zoom/ROI, IMU playhead synchronization, blind review toggles, and an OpenCV ROI foot-strike cadence helper that preserves human verification authority without overwriting raw annotations.

---

## 13. Verified Experimental Results (Checkpoint `a15dbc7`)

### 13.1 Embedded Memory & On-Chip Performance (`nRF54L15`, NCS v3.4.3)

| Firmware Image / Benchmark | FLASH Used (`1,524 KiB`) | RAM Used (`256 KiB`) | Key Verified Hardware Evidence |
| :--- | ---: | ---: | :--- |
| **`collect` (`Collect V1`)** | `222,600 B` (`14.26%`) | `78 KB` (`30.47%`) | `0` ML symbols; `30-min` locked-screen PCB+Android test (`363,677` samples, `0.000% ts_invalid`, `0` missing) |
| **`inference` (Production)** | **`327,808 B` (`21.01%`)** | **`96,220 B` (`36.71%`)** | `0` golden test symbols, `5` CMSIS-NN kernel symbols; `ACC Arena = 6,484 / 7,472 B`, `GYR Arena = 12,260 / 14,112 B`; `ml_stk_free = 4,584 / 6,144 B` |
| **`inference-diag` (Golden + Shrunk Arena)** | `414,060 B` (`26.53%`) | `110,980 B` (`42.34%`) | **`50/50`** label match vs Python INT8 (`ACC max_dq=4 / mean=0.480 LSB`, `GYR max_dq=2 / mean=0.060 LSB`, `7/50` post-Softmax diffs match `TFLITE_BUILTIN_REF` at `0 LSB`); **E2E RAW `T052` = `0 LSB`**; live latency: **ACC `~6.23–6.77 ms`**, **GYR `~32.6–35.7 ms`** |

### 13.2 Foot-Strike Classification (`EXP11A`: `ACC 1D-SepCNN` + `GYR 1D-CNN`)
*(Evaluated via 3-subject `WatchClock` LOSO [`P01`, `P02`, `P03`, `949` aligned causal windows] + `12` `StrikeWatch` subjects)*

| Configuration | Deployable Single Seed (`seed=42`) | 3-Seed Ensemble Mean / Pool | Notes & Honest Generalization |
| :--- | :---: | :---: | :--- |
| **`EXP11A` Float32** | `71.71%` Macro F1 | `72.43%` ensemble (`69.32%` single-seed mean) | Subject F1 (`seed=42`): `P01 75.91%`, `P02 70.31%`, `P03 68.91%` |
| **`EXP11A` Full INT8** | **`71.54%` Macro F1** | **`72.93%`** ensemble (`69.04% ± 4.19%` across 3 seeds) | `-0.17` pts quantization drop (`seed=42`); `10/12` ensemble session accuracy; Natural Holdout (`T051`, `T056`, `T062`) reached `2/3` sessions correct (`T056` failed generalization: `2.22%` ensemble / `21.11%` `seed=42`) |

### 13.3 Step Counter & Cadence (`CausalStepDetector @ 50 Hz`)

| Benchmark | Sample Scope | Step Count Error | Cadence Error (`MAE`) | Notes |
| :--- | :--- | :--- | :---: | :--- |
| **In-House Manual GT (`6 × 30s`)** | `T052, T053, T058, T059, T063, T065` (`P01–P03`, `9 & 11 km/h`) | **`MAPE = 1.67%`**, `MAE = 1.50 steps`, `Bias = -1.50` | **`1.75 SPM`** | Startup lock-in latency of `-1..-2` steps at segment onset |
| **Clemson Pedometer (External)** | `30` subjects × `90` trials (`15 Hz`, `56,668` video-marked steps) | Regular **`MAPE = 6.46%`**, SemiRegular `11.71%`, Overall `17.68%` | `8.88 SPM` (Regular) | Irregular gaits (`34.86%` MAPE) include non-step weight shifts (`1,742`) |

### 13.4 Fall Detection Baseline (`WEDA-FALL` 14-fold LOSO + `WatchClock` HNM, Offline Only)

| Variant | WEDA-FALL Event Sensitivity | Event F1 | ADL `FP/hr` | Unseen WatchClock Running `FP/hr` | Status |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`HNM_4G_SOFT_CD8S`** *(Candidate)* | `80.00%` (`280/350`) | `76.50%` | `45.51` (`31.68` Elder) | `2.90` (`1` FP in `20.67 min`) | **Offline evaluated only** |
| **`BASE_GATE_055G`** *(Baseline)* | Higher gate threshold | — | Lower | `0.00` (`0` FPs) | Offline reference |

---

## 14. Hardware CAD & PCB Engineering (`watch_clock_50mm_release_2026-11-18/`)

- **Board Spec**: `50 × 50 mm`, 2-layer FR-4 (`1.0 mm`), KiCad 10 project (`watch_clock.kicad_pro`).
- **Automated Verification**: `final_drc.rpt` = **0 DRC violations**, `0` unrouted nets, `0` PCB–schematic mismatches (`verify_delivery.py`), `149` stitching vias on `3.5 mm` grid, clean `4 mm` keepout around `ME54BS12` antenna (`X2–22 / Y45.84–53.9`).
- **Known Manufacturing & Revision Notes**:
  1. `6` intentional via-in-pad holes (`4` on `TP4056` EPAD + `2` on USB-C VBUS) require VIPPO resin fill + copper cap (`pcbway/via_in_pad_locations.csv`).
  2. Schematic footprint `U1` says `BMI270`, whereas physical assembly uses **Bosch `BMI260`** (`0x27`).
  3. RF trace (`U5.11 -> J4.1`) impedance (`50 Ω`) is pending fab stackup confirmation; active GNSS antenna power (`VRF`) is `NC` (passive antenna path only).
  4. `J3` OLED physical solder pad suffered bench mechanical lift after assembly (`OLED=err -5` until resoldered).

---

## 15. Repository Structure

```text
WatchClock-EdgeAI/
├── firmware/bringup/                  # Zephyr / NCS v3.4.3 firmware (collect & inference)
│   ├── boards/watch_clock/            # Custom board DTS, Kconfig, defconfig
│   ├── include/                       # Drivers, BLE protocol v2, exported TFLM/scaler headers
│   ├── src/                           # main.c, drivers/ (BMI260 FIFO, OLED, Buzzer), services/, ml/
│   ├── tests/                         # Standalone C host tests (protocol, ring stream, FIFO)
│   ├── build.ps1                      # Staging builder (Collect / Inference / Inference-Diag)
│   └── LICENSE.bmi260                 # Bosch Sensortec BSD-3-Clause notice
├── android/                           # Native Android Kotlin Jetpack Compose companion app
│   └── app/src/{main,test}/           # BLE engine, ForegroundService, offline BIN storage, 34 unit tests
├── tools/
│   ├── collector/                     # Python Bleak + FastAPI Web Collector & Android ZIP LAN sync
│   ├── ground_truth/                  # M08 Video (PyAV/VFR PTS) + IMU verification & OpenCV step UI
│   ├── ml/                            # LOSO training, E0-E8 ablation, StrikeWatch, WEDA-FALL, Clemson, INT8 export
│   └── requirements.txt
├── watch_clock_50mm_release_2026-11-18/ # Complete KiCad 10 hardware package, 3D renders, Gerbers, audit reports
├── docs/                              # Technical specs (DATA_PROTOCOL, HARDWARE, MEMORY/POWER BUDGET, ML_PIPELINE, PLAN, STATUS)
├── THIRD_PARTY_NOTICES.md             # Explicit per-component code, firmware & dataset license map
└── README.md
```

---

## 16. Excluded Artifacts, Privacy Sanitization & Regeneration Guide

To protect participant privacy, hardware identifiers, and third-party licensing boundaries, the public repository intentionally excludes:
- **Participant Recordings & Videos (`dataset/`)**: Raw `.bin`/`.csv` IMU streams, raw iPhone `.MOV` videos, participant manifests, and real participant names (anonymized across all public files as `P01`, `P02`, and `P03`).
- **Device & Network Identifiers**: Physical BLE MAC (`XX:XX:XX:XX:XX:XX`), ADB phone serial, DAPLink probe UID, internal LAN IPs (`192.168.x.x`), and local filesystem paths (`C:\...`) sanitized to neutral test fixtures (`02:00:00:00:00:01`).
- **Third-Party External Datasets**: `StrikeWatch`, `WEDA-FALL`, and `Clemson` raw archives are **not redistributed** (obtain upstream under their own licenses).
- **Build Outputs & Vendor PDFs**: Compiled `.hex`/`.elf`/`.apk`, `.venv`, `.gradle/`, `.vscode/`, keystores, and vendor datasheet PDFs.

### Verification Checksums (Local Reference Artifacts from Checkpoint `a15dbc7`)
- **`inference` production `zephyr.hex`** (`327,808 B FLASH`, `96,220 B RAM`):
  `SHA-256 = 3D302D1C829BC0308A81F941FD5635B7F74FFFDA48FB9F8BB7DD0BF960649C6D`
- **`collect` `Collect V1` `zephyr.hex`** (`14efd95` baseline):
  `SHA-256 = 3AAF5831...352B0C6` *(reproducible via `-Mode collect`)*

Regenerating artifacts locally:
- Firmware `.hex`/`.elf`: Run `firmware/bringup/build.ps1 -Mode collect` or `-Mode inference` in nRF Connect SDK v3.4.3 toolchain terminal.
- Android `.apk`: Run `./gradlew assembleDebug` inside `android/` with Android SDK API 35 & JDK 17.
- INT8 `.tflite` headers: Run `python -m tools.ml.export_int8` with external datasets staged under `dataset/`.

---

## 17. Quick Start

### 1. Run Software Regression Tests (No Hardware Required)
```bash
# Python dependencies
pip install -r tools/requirements.txt

# Web Collector + Android LAN Sync unit tests
pytest tools/collector/tests -v

# ML pipeline, causal filters, INT8 parity & FSM/Step unit tests
pytest tools/ml/tests -v

# Android Kotlin unit tests (from android/)
./gradlew testDebugUnitTest
```

### 2. Build nRF54L15 Firmware (Requires nRF Connect SDK v3.4.3)
```powershell
# Launch NCS v3.4.3 toolchain environment, then:
powershell -ExecutionPolicy Bypass -File firmware/bringup/build.ps1 -Mode collect
powershell -ExecutionPolicy Bypass -File firmware/bringup/build.ps1 -Mode inference
powershell -ExecutionPolicy Bypass -File firmware/bringup/build.ps1 -Mode inference-diag
```

### 3. Launch Local Web Collector
```bash
python -m tools.collector web --host 0.0.0.0 --port 8000
```

---

## 18. Testing & Verification Matrix

| Test Suite / Check | Scope | Execution Environment | Latest Verified Result |
| :--- | :--- | :--- | :--- |
| **`pytest tools/collector/tests`** | Protocol v2 codec, reassembler, quality auditor, FastAPI + Android ZIP sync | Host Python | **`9/9` PASSED** |
| **`pytest tools/ml/tests`** | Windowing zero-leakage, causal LPF/HPF, INT8 TFLite parity, Fall FSM, Step DSP | Host Python (`.venv-ml`) | **`7` passed, `2` skipped** in clean clone (`9/9` passed when `dataset/` & StrikeWatch are staged) |
| **`pytest tools/ground_truth/tests`** | VFR PTS metadata, OpenCV step assist, multi-segment GT roundtrip | Host Python | **`2` skipped** cleanly in clean clone without raw videos |
| **`./gradlew testDebugUnitTest`** | BLE lifecycle guard, GATT queue, MTU negotiation, 148 B decoder, storage/history | JVM / JUnit 4 | **`34/34` PASSED** |
| **C Host Tests (`firmware/bringup/tests/`)** | `ble_protocol_host_test`, `ble_stream_host_test`, `bmi260_fifo_host_test` | Host C compiler (`gcc`) | **`3/3` suites PASSED** |
| **`firmware/bringup/build.ps1`** | `collect`, `inference`, `inference-diag` images | nRF Connect SDK v3.4.3 | **BUILD_PASSED** |
| **PCB Hardware + Android OPPO** | `collect` 30-min Mode B (`363,677` samples), `inference` BLE discovery & RTT `50/50` golden + E2E `T052` | nRF54L15 PCB + Android 13 | **TEST_PASSED** *(within pilot & OLED rework constraints)* |

---

## 19. Current Limitations & Engineering Roadmap

### Explicit Technical Limitations
1. **Small In-House Pilot Sample Size**: Pilot V1 comprises `n = 3` anonymized runners (`P01–P03`: `12` controlled + `3` natural holdout trials) and `6 × 30s` video-verified step clips. Larger multi-subject field collection is required before clinical or commercial claims.
2. **Cross-Subject Variance & Speed Gap**: `EXP11A` exhibits substantial variance across unseen runners (`T056` holdout generalization failure) and lower heel recall at `11 km/h` (`53.62%` vs. `80.58%` at `9 km/h` 3-seed ensemble).
3. **Offline-Only Fall Detection**: `WEDA-FALL` + HNM pipeline (`HNM_4G_SOFT_CD8S`) has not yet been integrated or safety-tested on live MCU firmware.
4. **Golden Parity ≠ Real-World Accuracy**: `50/50` PCB golden vector agreement proves numerical equivalence between MCU `TFLM+CMSIS-NN` and Python `INT8`, not end-to-end field accuracy.
5. **Hardware Revision Constraints**: `GP-02` `P3.3V` hardwiring causes `~5 mA` hardware sleep even when `P0.02=LOW`; PCB lacks a `B+` battery ADC divider; bench `OLED` pad requires resoldering (`OLED=err -5`); `M16` live MCU Activity Gate, EMA/Majority temporal smoothing, and 1 Hz inference telemetry are next.

### Roadmap (`M16–M21`)
- **`M16`**: On-device `CausalStepDetector` Activity Gate, causal EMA/Majority temporal smoothing (`UNKNOWN` rejection), and 1 Hz BLE Inference telemetry.
- **`M17`**: Live Step/Cadence end-to-end verification + Android User Mode dashboard.
- **`M18`**: `SW2`/`PPK2` current profiling, `GP-02` sleep optimization verification, OLED auto-off (`0xAE`).
- **`M19`**: Persistent `NVS` session history on `64 KiB` `storage_partition`.
- **`M20`**: Safe Stage-1+2 Fall Detection integration (`3rd` INT8 arena sharing / sequential scheduling) + buzzer/SOS countdown cancellation.
- **`M21`**: Extended subject recruitment (`10–15` runners) + personalized calibration (`CAL_CENTROID`).

---

## 20. References, Dataset Attribution & Licensing

- **Licensing Separation**: See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for the exact breakdown across original project modules, Bosch Sensortec BMI260 BSD-3-Clause config data ([`firmware/bringup/LICENSE.bmi260`](firmware/bringup/LICENSE.bmi260)), Zephyr / NCS / TFLite Micro / CMSIS-NN build dependencies, and excluded upstream datasets.
- **StrikeWatch Dataset**: Tianheng Ling et al., *"Wrist-Worn IMU Foot-Strike Classification"* — [arXiv:2510.24738](https://arxiv.org/abs/2510.24738) / [GitHub](https://github.com/tianheng-ling/StrikeWatch) (`MIT License`, excluded from repo).
- **WEDA-FALL Dataset**: Joao J. T. Marques et al., *"WEDA-FALL: Wrist Elderly Daily Activities and Fall Dataset"* — [GitHub](https://github.com/joaojtmarques/WEDA-FALL) (`ODC-By 1.0`, excluded from repo).
- **Clemson Pedometer Dataset**: R. Mattfeld, E. Jesch, and A. Hoover, *"Evaluating pedometer algorithms on semi-regular and irregular gaits"*, IEEE BIBM 2017 (academic citation, excluded from repo).
- **Hardware & Firmware Specs**: Nordic Semiconductor `nRF54L15` Product Specification / nRF Connect SDK v3.4.3, Bosch Sensortec `BMI260` Datasheet (`BST-BMI260-DS000-07`), Ai-Thinker `GP-02` Specification V1.0.
