# Third-Party Notices & Licensing Separation

This repository combines original project work with third-party software components, hardware library definitions, and external research dataset adapters. **No single blanket open-source license applies to every directory.** Refer to the component breakdown below before redistributing or deploying.

---

## 1. Original Project Software & Hardware Design
- **Scope:** Original source code under `firmware/bringup/src/`, `firmware/bringup/include/`, `firmware/bringup/boards/`, `android/app/src/`, `tools/collector/`, `tools/ground_truth/`, `tools/ml/`, documentation under `docs/`, and the custom KiCad board layout under `watch_clock_50mm_release_2026-11-18/` (excluding vendor library symbols/3D footprints governed by their original upstream terms).
- **Copyright:** Original project work by the repository author (`gialuong05`). Check with the author before commercial redistribution, as no blanket OSI license has been assigned across all custom modules.

---

## 2. Firmware & Embedded Dependencies (Linked Externally via SDK or Bundled Per-File)

| Component | Path / Origin | License | Notes |
| :--- | :--- | :--- | :--- |
| **Bosch Sensortec BMI260 Config Image** | `firmware/bringup/src/drivers/bmi260_init_data.fw`, `bmi260_init_data.h`, `firmware/bringup/LICENSE.bmi260` | **BSD-3-Clause** | Copyright (c) 2020 Bosch Sensortec GmbH. Original copyright notice and disclaimer are preserved in `firmware/bringup/LICENSE.bmi260`. |
| **Zephyr RTOS** | External build dependency (NCS v3.4.3 / Zephyr v4.4.2) | **Apache-2.0** | Linked at firmware build time via Nordic nRF Connect SDK toolchain; not vendored in this repo. |
| **Nordic nRF Connect SDK & nRFx / SoftDevice Controller** | External build dependency (NCS v3.4.3) | **Nordic 5-Clause / BSD-3-Clause** | Linked externally when running `build.ps1`; precompiled `.hex`/`.elf` outputs are excluded from Git. |
| **TensorFlow Lite Micro (TFLM) & ARM CMSIS-NN** | External build dependency (`CONFIG_TENSORFLOW_LITE_MICRO`, `CONFIG_TENSORFLOW_LITE_MICRO_CMSIS_NN_KERNELS`) | **Apache-2.0** | Linked externally at build time in `-Mode inference`. |

---

## 3. Android & Python Tooling Dependencies

| Component | Origin | License | Notes |
| :--- | :--- | :--- | :--- |
| **Gradle Wrapper** | `android/gradle/wrapper/` | **Apache-2.0** | Standard build wrapper; Android Gradle dependencies are fetched at build time from Google/Maven Central. |
| **AndroidX / Jetpack Compose / Kotlin Coroutines** | Declared in `android/app/build.gradle.kts` | **Apache-2.0** | Resolved dynamically by Gradle. |
| **Python Tooling Dependencies** | `tools/requirements.txt` (`bleak`, `fastapi`, `uvicorn`, `websockets`, `pytest`, plus ML packages `torch`, `tensorflow`, `scikit-learn`, `scipy`, `numpy`, `opencv-python`) | Various permissive (MIT / BSD / Apache-2.0 / PSF) | Installed externally into a local Python virtual environment. |

---

## 4. Reference Research Datasets & Model Weights

**No raw video, raw participant IMU recordings, or third-party datasets are redistributed in this repository.** Scripts in `tools/ml/` contain loaders/adapters that read external datasets after you obtain them directly under their respective upstream terms:

| Dataset | Upstream Source | License / Terms | Project Usage |
| :--- | :--- | :--- | :--- |
| **StrikeWatch** | Tianheng Ling et al. — [arXiv:2510.24738](https://arxiv.org/abs/2510.24738) / [GitHub](https://github.com/tianheng-ling/StrikeWatch) | **MIT License** (Copyright (c) 2025 Tianheng Ling) | Wrist accelerometer running data (`100 Hz`, `±2g` clipped scale) used for cross-subject generalization (`EXP01–EXP11A`). |
| **WEDA-FALL** | Joao J. T. Marques et al. — [GitHub](https://github.com/joaojtmarques/WEDA-FALL) | **ODC-By 1.0** (Open Data Commons Attribution) | Wrist IMU fall & ADL dataset resampled causally to `50 Hz` for offline Fall Detection (`CNN + FSM` baseline). Any derivative or model work using WEDA-FALL must preserve ODC-By 1.0 attribution. |
| **Clemson Pedometer Dataset** | Mattfeld et al., *"Evaluating pedometer algorithms on semi-regular and irregular gaits"*, IEEE BIBM 2017 | Academic citation only (no explicit OSI license file included in dataset archive) | Wrist IMU walking data (`15 Hz`, `56,668` video-marked steps) used strictly as an offline DSP benchmark (`step_clemson.py`). |
| **WatchClock Pilot V1** | Author-collected private pilot (`n = 3`, anonymized `P01–P03`) | Private / Excluded | Excluded from public repository for participant privacy. Exported model weights (`exp11a_models.h`), normalization constants (`scaler_params.h`), and numerical verification arrays (`golden_vectors.h`) do not contain raw subject identities or reconstructable PII. |
