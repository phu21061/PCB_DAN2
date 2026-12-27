# Kế hoạch Phát triển Tổng thể (`PLAN.md`)

- **Đề tài:** Nghiên cứu và thiết kế thiết bị đeo cổ tay ứng dụng TinyML trong nhận dạng kiểu tiếp đất khi chạy bộ (`watch_clock` · PCB `watch_clock_50mm_release_2026-11-18`).
- **Môi trường cố định:** Windows · **nRF Connect SDK v3.4.3 (Zephyr 4.4.2)** · Toolchain `5f5ef0cea0` · `pyOCD 0.47.0` (`CMSIS-DAP_LU`) · Python `3.13.7` (+ `.venv-ml` cho TFLite).

---

## 1. Phạm vi Ưu tiên (`P0 / P1 / P2`) & Nguyên tắc Nghiên cứu Đã Thống Nhất

### Phân nhóm ưu tiên (Tận dụng chung dataset cho 3 bài toán)
- **`P0` (Bắt buộc — Cốt lõi đồ án):**
  1. **Nhận dạng kiểu tiếp đất (`Heel Strike / Forefoot Strike`)** từ IMU cổ tay bằng TinyML (`INT8` trên `nRF54L15`), cùng toàn bộ chuỗi nền tảng (`BMI260 200 Hz` FIFO, BLE `148 B v2`, `Web/Python Collector`, chuẩn hóa metadata & đánh giá range ACC/GYR, `M08` đồng bộ video `120/240 FPS`, `M09` Pilot `3–5 người` đánh giá `LOSO` với `Random Forest` + `1D-CNN` trước khi thu `10–15 người`, `1D-SepCNN`, lượng tử hóa `INT8` đối chiếu 3 tầng).
  2. **Phát hiện té ngã (`M20`)** — thuộc `P0`, **triển khai theo giai đoạn sau** (dùng chung dữ liệu chạy/vung tay để kiểm soát `False Positive`, chỉ bổ sung mẫu rơi-va chạm đệm mềm an toàn).
- **`P1` (Nên hoàn thành):** **Đếm bước chân và Cadence** bằng DSP (dùng chung dữ liệu IMU cổ tay `200 Hz` và `sliding_window_buf`).
- **Chức năng hỗ trợ sản phẩm (`Supporting`):** **GPS (`GP-02`)**, **BLE**, **OLED 128×64** và **Buzzer** (đồng bộ, thu mẫu, hiển thị, cảnh báo/phản hồi, tốc độ/tọa độ, lưu thống kê `RRAM NVS`, quản lý năng lượng).
- **Android Mobile Collector & Companion App (`M07` — Nâng lên `P0` cho thu ngoài trời):** Ứng dụng Android Native Kotlin (`Jetpack Compose`, `MVVM`, `ForegroundService connectedDevice`) kết nối BLE trực tiếp với đồng hồ để thu dataset ngoài trời (`148 B v2`) và phát triển thành ứng dụng đồng hồ thông minh hoàn chỉnh ở các giai đoạn sau.
- **`P2` (Mở rộng — Chỉ làm khi `P0` đã `DONE`):** Lớp thứ 3 `Midfoot Strike`; phân loại từng bước chân / chân trái-phải (Mục tiêu B).

### Ràng buộc Khoa học & Kiến trúc Phần mềm Cốt lõi
1. **Bài toán đeo tại CỔ TAY (4 tầng):** Không giả định đỉnh gia tốc cổ tay trùng thời điểm bàn chân chạm đất. Dùng pipeline 4 tầng: `Tầng 1: Activity Gate (Idle vs Move)` → `Tầng 2: Running Detector (Walk vs Run 2.2–4.5 Hz)` → `Tầng 3: Foot-Strike TinyML (2 lớp chính Heel vs Forefoot)` → `Tầng 4: Post-processing (ngưỡng tự tin, làm mượt đa số, thống kê %)`. Ưu tiên **Mục tiêu A** (theo cửa sổ trượt, khởi đầu `1000 ms`, overlap `50%`). Không mặc định `Heel Strike` là sai kỹ thuật.
2. **Kiến trúc 2 chế độ Build tĩnh (`Kconfig`):**
   - `MODE 1 — DATA COLLECTION` (`overlay-collect.conf`): `BMI260 200 Hz`, truyền BLE thô `148 B` × `20 gói/s` (`2,960 B/s`), Ring Buffer tĩnh (`9.25 KB` hiện tại ở `M04.2`; mở rộng ở `M05` chỉ khi có bằng chứng nhu cầu), tắt TinyML (`CONFIG_WATCH_TINYML=n`).
   - `MODE 2 — REAL-TIME INFERENCE` (`overlay-inference.conf`): Bật DSP + `TFLite Micro / CMSIS-NN INT8` + `tensor_arena` tĩnh, Ring Buffer nhỏ (`2–4 KB`), BLE chỉ phát kết quả gọn `1 Hz` hoặc chạy độc lập không cần điện thoại.
3. **Thứ tự ưu tiên luồng Zephyr & bảo vệ `I2C21`:** `ISR (INT1 P1.13, UART30 P0.01) < 10 µs` → `imu_acq_thread (Prio 2)` → `ble_tx_thread (Prio 5)` → `ml_dsp_thread (Prio 7)` → `gnss_parse_thread (Prio 8)` → `ui_manager_thread (Prio 10, vẽ OLED từng page <= 128 B nhường bus cho FIFO BMI260)`.

---

## 2. Đường Găng & Phụ thuộc Milestone

- **Thứ tự ưu tiên hiện tại (`M08 → M07.6 → M09`):**
  `M00 → M01 (4/6) → M02/M03 (Collect V1 DONE — OLED Mode B + Sensor Time patch 0% ts_invalid qua 30 phút) → M04.1–M04.2 (BLE 148 B ổn định) → M06.6 (Web Collector + Pilot ±8g/±1000dps, còn dọn Ctrl+C/T004) → M07 (Android Native Kotlin BLE Collector offline: M07.1–M07.5 TEST_PASSED, chuẩn bị M07.6 ngoài trời) → M08 (Đồng bộ video + IMU tối thiểu) → M09 (Pilot Study 3–5 người + baseline RF & 1D-CNN LOSO) → M10–M16 (Dataset chính thức, 1D-SepCNN, INT8, TFLM nRF54L15) → M17–M20 (Step/Cadence DSP P1, Fall Detection P0 giai đoạn sau, GPS/OLED/Buzzer/RRAM/Pin hỗ trợ) → M21`.
- **Giữ lại trong kế hoạch (triển khai khi thực nghiệm ngoài trời yêu cầu):** `M04.3–M04.6` (2M PHY/DLE/MTU thấp thực tế trên PCB) và `M05` (Ring Buffer lớn + `ACK_GROUP/NACK_RANGE` replay khi thu bỏ túi điện thoại vẫn mất gói). Không mặc định tăng I2C, Ring Buffer hay PHY khi chưa có bằng chứng cần thiết.

---

## 3. Checklist Milestone, Task & Acceptance Criteria (`M00` – `M21`)

### `M00` — Project Audit & Hardware Verification (`P0` · Phụ thuộc: `—` · Trạng thái: `DONE`)
- [x] `M00.1` Kiểm kê source `firmware/bringup/`, schematic, netlist, DRC/ERC.
- [x] `M00.2` Xác minh SDK `NCS v3.4.3`, toolchain `5f5ef0cea0`, `pyOCD 0.47.0`, Python packages.
- [x] `M00.3` Đối chiếu CAD vs PCB thật (`BMI260` vs `BMI270`, `UART30` qua `R10/R12`, bỏ `J7`, giới hạn đo pin & dòng ngủ `GP-02`).
- [x] `M00.4` Lưu trữ kế hoạch cũ vào `docs/archive/ORIGINAL_PLAN.md`.
- [x] `M00.5` Thiết lập hệ thống tài liệu quản lý dự án tinh gọn.
- **AC:** Đủ bằng chứng đối chiếu phần cứng, không còn giả định chân/linh kiện chưa kiểm tra.

### `M01` — Board Bring-up & Firmware Foundation (`P0` · Phụ thuộc: `M00` · Trạng thái: `IN_PROGRESS`)
- [x] `M01.1` Khởi tạo `git init` (`main`) và `.gitignore` chuẩn cho Zephyr/Python *(sẵn sàng `git commit` snapshot baseline khi người dùng cho phép)*.
- [x] `M01.2` Xác nhận `OLED J3` hiển thị chuẩn `128×64` trên PCB thật cùng `BMI260` (`I2C21`) & `GP-02` *(ghi bổ sung byte `0x3C/SSD1306` từ RTT khi nạp test `M01.4`)*.
- [x] `M01.3` Thêm node `buzzer_ctrl` (`P0.03`), `storage_partition` (`64 KiB` cuối `cpuapp_rram`) và kiểm tra `&vregmain` trong `watch_clock_nrf54l15_cpuapp.dts`; build/link thành công. `vregmain` giữ `disabled` theo DTS NCS và chưa bật khi chưa có căn cứ phần cứng.
  - [ ] `M01.4` Tích hợp driver `buzzer_drv` không chặn luồng IMU (`P0.03`); mặc định GPIO inactive, không tự chạy test khi boot. Chuỗi burst PWM phần mềm `2000/2200/2400/2700 Hz` (40 ms, nghỉ 180 ms) chỉ chạy theo gọi tường minh, tuyệt đối không giữ GPIO ở mức kích DC. PCB cần xác nhận thứ tự âm, tiếng kêu, dòng và nhiệt Q1/D1; 9056-TS/LK9776: người dùng báo 3 VDC định mức/100 mA/2700 Hz, nhưng mô tả sản phẩm ghi 4–6 VDC/2–2.4 kHz nên chờ test an toàn (`WAITING_FOR_HARDWARE_TEST`).
- [x] `M01.5` Tạo `Kconfig` + `overlay-collect.conf` & `overlay-inference.conf`, cập nhật `build.ps1 -Mode collect|inference`; cả hai mode build/link thành công.
- [ ] `M01.6` Cập nhật kết quả phần cứng & bộ nhớ vào `HARDWARE.md`, `MEMORY_BUDGET.md`, `STATUS.md`.
- **AC:** Cả 2 mode build `exit 0`; RTT xác nhận `OLED_INIT PASS` (`0` lỗi I2C/60s); nghe rõ tiếng bíp từ `buzzer1` trên pin.

### `M02` — BMI260 Driver & Raw Data Acquisition (`P0` · Phụ thuộc: `M01` · Trạng thái: `TEST_PASSED` cơ bản)
  - [ ] `M02.1` Đối chiếu tài liệu/SensorAPI chính thức Bosch **BMI260** cho `ACC/GYR_CONF`, `RANGE`, `STATUS`, `SENSORTIME`; datasheet `BST-BMI260-DS000-07` đã được rà soát, cần xác nhận thêm bằng SensorAPI/readback.
- [ ] `M02.2` Chuẩn hóa `bmi260_hal.c` hỗ trợ cấu hình thu mẫu ban đầu `±16g`, `±2000 dps`, `ODR = 200 Hz`, filter Normal.
- [ ] `M02.3` Cài đặt `bmi260_verify_config_readback()` đọc ngược thanh ghi xác nhận đúng thang đo và ODR.
- [ ] `M02.4` Đọc `SENSORTIME` (nếu xác nhận hỗ trợ), bổ sung bộ đếm `clipping_count` (`|raw| >= 32760`) và `i2c_err_count`.
- [ ] `M02.5` Kiểm thử nâng `&i2c21` từ `100 kHz` lên `400 kHz` chạy cùng OLED liên tục `10 phút`.
- [ ] `M02.6` Kiểm chứng vector trọng lực tĩnh `1g` (`~2048 LSB` ở `±16g`) trên 3 tư thế `+Z, -Z, +X/+Y`.
- **AC:** Readback khớp 100%; `i2c_err_count == 0` trong `10 phút` ở tốc độ bus đã chốt; sai số tĩnh `1g` trong chuẩn datasheet.

### `M03` — BMI260 FIFO, Interrupt & Timestamp (`P0` · Phụ thuộc: `M02` · Trạng thái: **`TEST_PASSED` cho `MODE COLLECT` (`Collect V1`), `TASK A/B/C1/C2/D DONE`**)
- [ ] `M03.1` Chọn FIFO Header Mode theo `BST-BMI260-DS000-07`; parser giả lập đã xác minh cấu trúc ACC+GYR (header + GYR6 + ACC6 = `13 B`), control/skip/Sensor Time frames và thứ tự dữ liệu; còn xác minh frame thật trên PCB.
- [ ] `M03.2` Cấu hình FIFO ghi đồng bộ `ACC + GYR` cùng ODR compile-time `50/100/200 Hz` (mặc định nghiên cứu `200 Hz`); xác minh config/readback.
- [ ] `M03.3` Đặt `FIFO_WTM` `~10 mẫu` (`~130 B` ở Header Mode) và ánh xạ ngắt `Watermark + Full` ra `INT1` (`P1.13`).
- [ ] `M03.4` Viết ISR tối giản trên `P1.13` chốt `t_irq_us` (`k_cycle_get_64()`) và đánh thức `imu_acq_thread` (`Prio 2`) qua `k_sem`.
- [ ] `M03.5` Reader `bmi260_fifo_read()` đã đọc `FIFO_LENGTH`/burst `FIFO_DATA` theo chunk và parser đã qua fake-stream self-test; còn kiểm tra readout thật trên PCB và tích hợp acquisition thread.
- [ ] `M03.6` Nội suy `t0_ms` và chu kỳ thực tế $\hat{\Delta t} \approx 5.0\,\text{ms}$ từ `t_irq_us` / `SENSORTIME` chống trôi thời gian.
- [ ] `M03.7` Giám sát `fifo_overflow_cnt` và tự động `FIFO Flush` khôi phục khi nghẽn.
- [ ] `M03.8` Stress test `5 phút` (`60,000 mẫu`) khi `OLED` cập nhật `4 Hz` trên cùng `I2C21`.
- [x] `M03 TASK A` Audit đường FIFO → `Sensor Time` → `timestamp_us` → BLE và đối chiếu log 30–33 phút (`BMI260_FIFO_TEST_30MIN_V2.txt`, `m03_task4_30min.log`).
- [x] `M03 TASK B` (`TEST_PASSED`) Bổ sung `BMI260_TS_DIAG` và kiểm thử đối chứng 7 phiên 60s `A1/A2/B1/B2/C1/C2/A3` PCB + OPPO Reno7 Z 5G (`mcu_minus_pc = 0`, `sum_ok = 1`, `missing/ovf/clip = 0`). Chốt **Mode B** (`0.000% ts_invalid`, `max_irq_us <= 123 µs`) do OLED trên `I2C21 100 kHz` gây tranh chấp tạo cụm `incomp` + `disc_f` (`37–48` mẫu).
- [x] `M03 TASK C1` (`TEST_PASSED`) Tích hợp chính thức `OLED Mode B` cho `MODE COLLECT`: OLED bình thường khi idle; hiển thị `REC` và flush I2C xong trong `main()` trước khi thu; ngừng mọi I2C OLED khi recording (`oled_us=0`); tự khôi phục OLED khi `STOP`, `Auto Stop`, disconnect hoặc lỗi; không ảnh hưởng `MODE INFERENCE`; giữ `A/C` diagnostic (mặc định `B`); hạ log 1 Hz dư thừa xuống `LOG_DBG`.
- [x] `M03 TASK C2` (`TEST_PASSED`) Xử lý `START_ACK_TIMEOUT` (`T020`): tăng `BT_BUF_ACL_TX_COUNT=10`, `BT_CONN_TX_MAX=10`, `BT_BUF_EVT_RX_COUNT=12`, thêm `ctrl_retry_work` không chặn `15 ms` (`ble_diag.c`), fallback `SESSION_META` trên Android + xóa thư mục mồ côi `0` mẫu khi `START_FAILED`.
- [x] `M03 TASK D` (`TEST_PASSED` — chốt **Firmware Collect V1**, `zephyr.hex` SHA-256 `3AAF5831...352B0C6`) Sửa `bmi260_fifo_read()` qua hàm dùng chung [`bmi260_fifo_accumulate_chunk()`](firmware/bringup/src/drivers/bmi260_fifo.c) + host test `18/18 PASS`; kiểm thử PCB + OPPO: `5` phiên `START/STOP` ngắn + `3×60s` (`IDLE/WALK/RUN`, `T026–T033`, `43,656` mẫu) và `1` phiên **`30 phút` khóa màn hình (`T034`, `1800.3 s`, `363,677` mẫu qua `2` lần rollover `#4/#5`)** đều đạt **`0` `ts_invalid` (`0.000%`), `0` `disc_f`, `0` `eagain`, `0` mất mẫu, `hwm <= 4/64`, `sum_ok=1`**.
- **AC:** ODR thực đo `200 Hz ± 2%`; `fifo_overflow_cnt == 0`, `0` mẫu mất, `ts_invalid` triệt tiêu ở `Mode B`; `OLED` tự hiển thị `REC` trước phiên và khôi phục sau mọi đường kết thúc phiên; không tạo phiên mồ côi / mất đồng bộ `START/STOP` với Android.

### `M04` — BLE Service & Binary Protocol (`P0` · Phụ thuộc: `M01, M03` · Trạng thái: `IN_PROGRESS`)
- [x] `M04.1` Định nghĩa `ble_protocol.h` / `ble_protocol.c` (`ble_imu_batch_pkt` `148 B`, `proto_ver=2` bảo toàn RAW `int16_t` ACC/GYR không remap, `first_sample_index` 64-bit, `t0_us` 64-bit, `TIMESTAMP_VALID`, `ACC/GYR_CLIPPING`, `ble_session_meta_pkt` `32 B`, `ble_stop_summary_pkt` `40 B`, `ble_ctrl_cmd` `12 B`) kèm `BUILD_ASSERT` và host test `PASS`.
- [x] `M04.2` (`TEST_PASSED` trong điều kiện BLE ổn định `MTU=247`, Static/Swing `60s = 24,268 mẫu` 0 mất mẫu; còn hạn chế mất `640` mẫu khi disconnect đột ngột trong pha Supervision Timeout và chưa kiểm thử MTU thấp trực tiếp trên PCB) Mở Characteristic `STREAM` (`...9abcdef6`, `Notify`) và `CTRL` (`...9abcdef2`, `Write + Notify`), nối toàn bộ lô FIFO `200 Hz` từ `bmi260.c` qua Bounded Static Ring Buffer (`ble_stream.c/.h`, `64 slots` = `3.20 s`, `9,472 B`) sang `ble_stream_tx_thread` dùng `bt_gatt_notify_cb()` + `k_sem`, hỗ trợ fragmentation fallback khi MTU nhỏ, xả gói tail `< 10 mẫu` khi `STOP`, tách gói `-EXDEV` khi nhảy index/`timestamp_valid`, và đếm thống kê TX.
- [ ] `M04.3` Tự động đàm phán `ATT MTU 247`, `2M PHY` (dự phòng `1M PHY`), `DLE`, `Conn Interval 15–22.5 ms` *(chỉ bật khi có bằng chứng nhu cầu thực tế)*.
- [ ] `M04.4` Kiểm chứng nhánh phân mảnh dự phòng (`FRAG_MODE`) ở `effective_mtu < 151 B` trên PCB thật *(đã pass host C & Python codec)*.
- [ ] `M04.5` Cài đặt state machine `IDLE → RECORDING → FLUSHING → IDLE` xử lý `START`, `SET_LABEL`, `MARK`, `STOP` và xả gói lẻ cuối phiên (`1..9 mẫu`, `TAIL_LAST_PKT`).
- [ ] `M04.6` Kiểm thử lệnh điều khiển `MARK_EVENT`/`SET_LABEL` & payload `148 B` ở mọi tình huống biên.
- **AC:** Nhận đúng gói `148 B` (`20 gói/s`), gói lẻ cuối phiên không bỏ sót mẫu, `STOP_SUMMARY` khớp tổng mẫu đã phát.

### `M05` — BLE Streaming, Ring Buffer & Data Integrity (`P0` · Phụ thuộc: `M03, M04` · Trạng thái: `NOT_STARTED` · Triển khai khi phương án thu thực tế yêu cầu)
- [ ] `M05.1` Chốt số slot `batch_ring_buffer` tĩnh (`256–450 slots × 148 B ≈ 38–67 KB`) qua `ram_report` (dư `>= 40%` RAM) nếu cần bù mất sóng dài.
- [ ] `M05.2` Cài đặt `batch_ring_buffer` đa luồng (`write_idx`, `tx_idx`, `ack_idx`) và đếm `dropped_batches` khi tràn.
- [ ] `M05.3` Xử lý backpressure bằng `bt_gatt_notify_cb()` + `k_sem` (không busy-wait, không rơi gói ngầm).
- [ ] `M05.4` Hỗ trợ `ACK_GROUP(last_seq)` và `NACK_REPLAY(from_seq)` để truyền bù gói thất lạc còn trong buffer.
- [ ] `M05.5` Xử lý mất kết nối tạm thời: tiếp tục ghi vào Ring Buffer và xả nhanh (`40–60 gói/s`) khi `RESUME_SYNC`.
- [ ] `M05.6` Stress test truyền `10 phút` + giả lập ngắt BLE `8 giây` rồi kết nối lại.
- **AC:** Phiên `10 phút` trong tầm gần đạt `missing_packets == 0` sau replay; ngắt BLE `<= 8 giây` khôi phục đủ chuỗi `seq_num`.

### `M06` — Python BLE Data Collector (`P0` · Phụ thuộc: `M04.2` · Trạng thái: `IN_PROGRESS` — Đẩy ưu tiên lên trước `M04.3`/`M05`)
- [x] `M06.1` Cài `bleak`, `fastapi`, `uvicorn`, `websockets`, `pytest` vào `tools/requirements.txt`, quét & kết nối `watch_clock` trên Windows.
- [x] `M06.2` Viết `tools/collector/ble_client.py` & `protocol.py`: nhận gói `148 B` (protocol v2) + ghép mảnh `2 B`, kiểm tra `seq_num`, khử gói trùng; các lệnh `ACK_GROUP`/`RESUME_SYNC` giữ sẵn chờ `M05`.
- [x] `M06.3` Viết `stream_writer.py` & `session_manager.py`: tách luồng BLE RX / luồng ghi đĩa riêng + `flush()` mỗi giây ra `.bin` và `.csv`, giữ nguyên dữ liệu đã thu khi mất kết nối bất thường, không ghi đè dataset cũ.
- [x] `M06.4` Giai đoạn 1 — Web Data Collector nội bộ (`web_server.py` + `static/index.html`): FastAPI + WebSocket + giao diện responsive offline trên laptop/điện thoại cùng Wi-Fi (xác thực PIN LAN, khóa 1 phiên, Participant/Trial tự tăng/nhãn/tốc độ/môi trường/thời lượng, countdown 5s, Auto Stop, biểu đồ ACC/GYR giảm tần ~25 Hz, tải CSV về điện thoại).
- [x] `M06.5` Viết `quality_auditor.py` & `assess_session_quality()`: xuất `_meta.json` và `_quality_report.json` đối soát `STOP_SUMMARY`, tự đánh dấu `ERROR` (`usable_for_training=false`) với phiên lỗi/thiếu mẫu/ngắt kết nối để loại khỏi training.
- [ ] `M06.6` (`IN_PROGRESS`) Đã nâng cấu hình Pilot `±8g / ±1000 dps / 200 Hz`, tách `signal_quality` vs `usable_for` 3 bài toán và chạy thử PCB: `T001–T002` tĩnh `60s` + đóng tab trình duyệt `PASS` (`0` mất mẫu); `T003/T005` đi bộ vung tay ra xa laptop ~10 bước ngắt do `BLE_DISCONNECTED_UNEXPECTEDLY` (đồng thời ghi nhận `gx` đạt `511.14 dps` xác nhận nâng range là đúng). Còn test `Ctrl+C` và fix thư mục mồ côi `T004`.
- **AC:** Khởi động 1 lệnh `python -m tools.collector web`; xuất đủ 4 file (`.bin`, `.csv`, `_meta.json`, `_quality_report.json`); ngắt đột ngột vẫn bảo toàn mẫu đã flush và đánh dấu `ERROR`.

### `M07` — Android Native Kotlin Collector & Smart Watch Companion (`P0` · Phụ thuộc: `M04.2, M06` · Trạng thái: `IN_PROGRESS` — Đẩy lên trước `M09`, không chặn bởi `M05`)
- [x] `M07.1` (`TEST_PASSED` trên OPPO Reno7 Z 5G Android 13 — `10/10` disconnect/reconnect thủ công & `5/5` auto-reconnect tắt/bật đồng hồ thành công) Android Foundation & BLE connection (`android/`, Compose + MVVM + Coroutines/Flow, `BleConnectionManager` singleton dùng chung toàn app, scan/connect/disconnect/reconnect, discover `CTRL/STREAM/STATUS`, permissions API 26–35, thao tác GATT tuần tự, đọc MTU động & build APK debug).
- [x] `M07.2` (`TEST_PASSED` trên OPPO Reno7 Z 5G Android 13 — probe 2s PCB `sid=100`: `42` gói `148 B`, `419/419` mẫu khớp `STOP_SUMMARY`, `miss=0/dup=0/err=0`, `SESSION_META ±8g/±1000dps@200Hz/MTU 247` + `18/18` JUnit golden vectors C/Python PASS) Protocol decoder `148 B` (`proto_ver=2`) + fragmentation (`MTU < 151`) + unit test đối chiếu tương thích 100% với Python Collector (`tools/collector/protocol.py`).
- [x] `M07.3` (`TEST_PASSED` trên OPPO Reno7 Z 5G Android 13 — `ForegroundService connectedDevice` + `PARTIAL_WAKE_LOCK`, kênh `watch_clock_recording_v2`/`watch_clock_results`, nút `MARK`/`STOP` trên Notification màn hình khóa; 9 phiên PCB thật `T001–T009` gồm `T005/T007/T008` 60s khóa màn hình/bỏ túi ngoài trời khớp 100% mẫu MCU `miss=0/dup=0/ooo=0/ovf=0`, tách `stop_reason` khỏi `signal_quality`, `+ 26/26` JUnit PASS & Python `quality_auditor` PASS; Room summary/CSV export triển khai ở `M07.4/M07.5`). Ghi chú: `ts_invalid` xuất phát từ firmware `bmi260_fifo.c` (`max_run=49`, khôi phục `< 1.7 ms` trên PC).
- [x] `M07.4` (`TEST_PASSED` trên OPPO Reno7 Z 5G Android 13) Collector UI (`Device / Collector / History`), countdown 5s, `START / STOP / MARK`, Auto Stop, biểu đồ rút gọn tần số, `MM:SS`, khóa Foot Strike chỉ cho `RUN`, Ground Truth UI đầy đủ và nút `Đồng bộ / Làm mới` `FlowRow` sạch trên màn hình nhỏ.
- [x] `M07.5` (`TEST_PASSED` trên OPPO Reno7 Z 5G + Laptop LAN) Export `.bin / .csv / _meta.json / _quality_report.json` + `_bundle.zip`, quality audit (`signal_quality` tách `usable_for`) và đồng bộ LAN `POST /api/sessions/import_bundle` (`X-Collector-Token`) + `sync-android`; đã xác minh đồng bộ `34` phiên Android (`T026–T034` SHA-256 `.bin` OPPO == Laptop 1:1, `0` bản ghi trùng khi đồng bộ lặp lại).
- [ ] `M07.6` Kiểm thử ngoài trời trên điện thoại thật khi khóa màn hình / bỏ túi (đi bộ & chạy bộ, đánh giá mất gói, mất sóng và quyết định có cần mở `M04.3/M05` hay không).
- **AC:** Điện thoại kết nối BLE trực tiếp đồng hồ ngoài trời không cần Wi-Fi/laptop; thu ổn định khi khóa màn hình bằng `ForegroundService`; `.bin/.csv/_meta.json` tương thích trực tiếp `quality_auditor.py`.

### `M08` — Video Synchronization & Ground Truth (`P0` · Phụ thuộc: `M04.2, M06/M07` · Trạng thái: `IN_PROGRESS` · Xem [`DATASET_GUIDE.md`](DATASET_GUIDE.md))
- [ ] `M08.1` Cài đặt lệnh `MARK_SYNC` trên firmware: gắn cờ `EVENT_MARK` vào mẫu IMU hiện tại + bíp `Buzzer 150 ms` + nháy trắng `OLED 200 ms`.
- [x] `M08.2` Đồng bộ Video–IMU theo PTS VFR (`stts/ctts`) và ước lượng đoạn chạy ổn định ([`tools/ground_truth/video_pts.py`](../tools/ground_truth/video_pts.py), `sync_engine.py`, `video_verifier.py`; mức đoạn `±0.5–2 s` cho lô hiện tại, `3-Tap` `<= ±15 ms` giữ kiểm chuẩn tại `M08.5`).
- [x] `M08.3` Công cụ Web GT + rà soát toàn đoạn `15` video ([`tools/ground_truth/store.py`](../tools/ground_truth/store.py), `web_app.py`, `video_step_counter.py`, [`ground_truth_annotations.csv`](../dataset/annotations/ground_truth_annotations.csv), [`dataset_v1_manifest.json`](../dataset/annotations/dataset_v1_manifest.json), nhãn `VIDEO_AI_REVIEWED`; chờ người dùng rà soát xác nhận `VIDEO_VERIFIED`).
- [ ] `M08.4` Soạn quy trình thu mẫu chuẩn (`SOP`), phiếu đồng thuận và mã ẩn danh `P01..P15`.
- [ ] `M08.5` Chạy `5` lượt kiểm chuẩn đồng bộ với camera `120/240 FPS`.
- **AC:** Sai số đồng bộ giữa trục thời gian IMU và Video `<= ±15 ms` (`<= 3–4 mẫu` ở `200 Hz`).

### `M09` — Pilot Study & Feasibility Validation (`P0` · Phụ thuộc: `M07, M08` · Trạng thái: `IN_PROGRESS`)
- [x] `M09.1` Cố định quy ước đeo cổ tay, hướng trục cảm biến và kiểm tra an toàn pin.
- [x] `M09.2` Thu Pilot `3` người (`P01, P02, P03`: `12` phiên kiểm soát `Heel/Forefoot` `9 & 11 km/h` + `3` phiên tự nhiên Holdout) kèm video `30 FPS VFR` xác thực (`VIDEO_AI_REVIEWED`).
- [x] `M09.3` Phân tích miền thời gian/phổ và chốt thang đo `±8g / ±1000 dps` (`0` clipping trong `15` đoạn ổn định).
- [ ] `M09.4` Đánh giá sâu ảnh hưởng tốc độ chạy, biên độ vung tay (`gy_rms`, `az_mean`) và tư thế cổ tay theo kết quả Pilot.
- [x] `M09.5` Huấn luyện **baseline `Random Forest` và `1D-CNN`** (`LOSO` `3` folds, `100/200 Hz` × `1s/2s`) + đánh giá `Natural Holdout` (`T051, T056, T062`) trước khi thu `M10`.
- [ ] `M09.6` Xuất báo cáo Pilot và xét cổng quyết định **`GO` / `REVISE` / `STOP-REDEFINE`** (theo tiêu chí trong `DATASET_GUIDE.md`).
- **AC:** Có báo cáo định lượng đầy đủ và đạt quyết định `GO` trước khi thu dataset lớn `M10`.

### `M10` — External Data Integration & Focused Collection (`P0` · Phụ thuộc: `M09` · Trạng thái: `IN_PROGRESS`)
- [x] `M10.1` Kiểm toán và tích hợp dataset công khai **`StrikeWatch` (`arXiv:2510.24738`, `CC BY-NC 4.0`, `12` người, `100 Hz` ACC `±2g` `m/s² → g`)** làm dữ liệu bổ sung không thương mại ([`tools/ml/external_strikewatch.py`](../tools/ml/external_strikewatch.py), bảo toàn nguyên RAW `Dataset V1`).
- [x] `M10.2` Kiểm chứng domain shift (`EXP06/EXP07`): xác nhận `±2g` clipping ở `StrikeWatch` là nguồn domain shift lớn (`EXP07a`: kẹp `WC` `±2g` nâng zero-shot `SW → WC` lên `F1=0.6957` CNN / `0.6929` SepCNN); `HPF 0.5 Hz` trên hỗn hợp `SW+WC` (`EXP06`) tụt xuống `0.6273`. Chỉ thu bổ sung ít người trên `watch_clock` nếu cần vượt ngưỡng cá nhân hóa/sản phẩm.
- [ ] `M10.3` Thu mẫu bổ sung (nếu triển khai), kiểm tra `quality_auditor.py` ngay tại sân (`missing_packets <= 0.5%`).
- [ ] `M10.4` Đồng bộ video quay chậm và gán nhãn `Verified / Uncertain / Invalid` cho phần thu mới.
- [ ] `M10.5` Kiểm định phân phối kết hợp `StrikeWatch + Watch_clock` và đóng băng manifest chính thức trước `M13/M14`.
- **AC:** Tách bạch rõ kết quả trên dữ liệu công khai, dữ liệu gộp và dữ liệu tự thu; không rò rỉ người chạy và mất gói `< 0.5%`.

### `M11` — DSP & Data Preprocessing (`P0` · Phụ thuộc: `M09/M10` · Trạng thái: `IN_PROGRESS` · Xem [`ML_PIPELINE.md`](ML_PIPELINE.md))
- [x] `M11.1` Viết [`tools/ml/dataset_v1.py`](../tools/ml/dataset_v1.py) chia `LOSO` `3` folds theo `participant` trước khi cắt cửa sổ (tách riêng `T051, T056, T062`).
- [x] `M11.2` Cắt cửa sổ trong đoạn sạch (`overlap = 50%`) + đối chứng resampling `200 → 100 Hz` **nhân quả (`sosfilt` 42 Hz + causal hold)** so với `sosfiltfilt` ([`final_eval.py`](../tools/ml/final_eval.py)); còn `300/500/1500 ms` nếu mở rộng sau.
- [ ] `M11.3` Thiết kế & kiểm chứng ngưỡng Tầng 1 (`Activity Gate`) và Tầng 2 (`Running Detector`, Recall đoạn chạy `>= 98%`).
- [x] `M11.4` Tính chuẩn hóa Z-score chỉ từ tập `Train` từng fold trong pipeline Python (chưa xuất `scaler_params.json` C vì cần thu thêm người ở `M10`).
- [ ] `M11.5` Đóng gói `.npz` cho 5 kích thước cửa sổ kèm thống kê mẫu.
- **AC:** Kiểm thử tự động [`test_ml_pipeline.py`](../tools/ml/tests/test_ml_pipeline.py) xác nhận `0` cửa sổ rò rỉ chéo người chạy và `0` cửa sổ cắt qua vùng lỗi.

### `M12` — Baseline Machine Learning (`P0` · Phụ thuộc: `M11` · Trạng thái: `IMPLEMENTED`)
- [x] `M12.1` Viết [`tools/ml/features.py`](../tools/ml/features.py) trích `14` đặc trưng thời gian/jerk/phổ `FFT` × `8` kênh (`112` đặc trưng).
- [x] `M12.2` Huấn luyện `Random Forest` `LOSO` (`100/200 Hz` × `1s/2s`) trong [`tools/ml/run_baseline.py`](../tools/ml/run_baseline.py); còn `300/500/1500 ms` khi mở rộng dataset.
- [x] `M12.3` Lưu đầy đủ `Accuracy`, `Balanced Acc`, `Precision/Recall` từng lớp, `Macro-F1`, `Confusion Matrix`, theo tốc độ & theo phiên vào `dataset/annotations/ml_baseline_results.json`.
- [x] `M12.4` Phân tích `Feature Importance` (phát hiện phụ thuộc `az_max, az_mean, gy_rms`).
- **AC:** Hoàn tất bảng chuẩn `Random Forest` trên Pilot `Dataset V1`; giữ mở cho `5` cửa sổ trên `M10`.

### `M13` — 1D-CNN & 1D-SepCNN Training (`P0` · Phụ thuộc: `M10, M11, M12` · Trạng thái: `DONE`)
- [x] `M13.1` Dựng `.venv-ml` tương thích `tensorflow 2.22.1 / TFLite`, kiểm chứng xuất mạng sang `.tflite` `Full-INT8`.
- [x] `M13.2` Thiết kế baseline [`TinyML1DCNN`](../tools/ml/models.py) (`6,338` params, `~6.19 KB` INT8 ước tính) chuẩn bị tương thích toán tử TFLM.
- [x] `M13.3` Thiết kế [`TinyML1DSepCNN`](../tools/ml/models.py) (`Depthwise + Pointwise 1×1`, `2,001` params, `63,964` MACs @ `100 Hz 1s`) đối sánh công bằng với `TinyML1DCNN` (`6,098` params).
- [x] `M13.4` Huấn luyện đối chứng `EXP01..EXP05` (`100 Hz W=1s`, `3` seeds) trên `StrikeWatch + Watch_clock` cho cả `1D-CNN` và `1D-SepCNN`.
- [x] `M13.5` Hoàn tất đợt thực nghiệm cuối Dataset V1 ([`final_eval.py`](../tools/ml/final_eval.py), `final_v1_eval_results.json`) và chốt **`EXP11A`** (`ACC EXP07a SepCNN + GYR E7 CNN`) kèm **`CAL_CENTROID` / `CAL_HEAD_FT` `@20s`**.
- **AC:** Hoàn tất so sánh công bằng trên `Dataset V1` & `StrikeWatch`; mở rộng nhiều cửa sổ hơn khi thu thêm người.

### `M14` — Model Comparison & INT8 Quantization (`P0` · Phụ thuộc: `M12, M13` · Trạng thái: `DONE`)
- [x] `M14.1` Lượng tử hóa toàn phần `Full-Integer INT8` (`int8` in/out) với `representative_dataset` **chỉ lấy từ tập `Train`** ([`export_int8.py`](../tools/ml/export_int8.py)).
- [x] `M14.2` Đánh giá `.tflite` INT8 trên `949` mốc `t_end` (`EXP11A`: `Delta FoldF1 = -0.28%` pooled / `-0.17%` `seed=42`, `<= 2.0%`) và kiểm chứng một lượt `Holdout (T051, T056, T062)`.
- [x] `M14.3` Kiểm tra operator (`CONV_2D, DEPTHWISE_CONV_2D, MAX_POOL_2D, MEAN, FULLY_CONNECTED, SOFTMAX`, `0` op ngoài chuẩn), `tensor shape`, `scale`, `zero_point`.
- [x] `M14.4` Chốt ứng viên **`EXP11A`** (`exp11a_acc_sepcnn_int8.tflite = 11,248 B`, `e7_gyr_cnn_int8.tflite = 12,536 B`), giữ `E7` đơn nhánh làm đối chứng.
- [x] `M14.5` Xuất `exp11a_models.h`, `scaler_params.h` (gồm SOS 42 Hz) & **`50` golden vectors (`golden_vectors.h/.bin`, `98%` khớp FP32/INT8 Python)** tại `dataset/annotations/m14_artifacts/`.
- **AC:** Đạt `Delta Macro-F1 <= 2.0%` và `100%` toán tử chuẩn `TFLITE_BUILTINS_INT8`.

### `M15` — TinyML Integration trên nRF54L15 (`P0` · Phụ thuộc: `M03, M14` · Trạng thái: `IN_PROGRESS`)
- [x] `M15.1` Tích hợp nguồn `tflite-micro` đúng revision của `NCS v3.4.3` (`fcc760a`) và bật `CMSIS-NN` trong `overlay-inference.conf` / `overlay-inference-diag.conf` *(TEST_PASSED trên PCB: `cmsis_nn=1`)*.
- [x] `M15.2` Viết `tinyml_runner.cc` dùng `MicroMutableOpResolver<N>` (chỉ đăng ký op cần dùng), `RecordingMicroAllocator`, 2 arena tĩnh độc lập (khởi đầu `24+36 KiB`, thu gọn xuống `7,472 + 14,112 B`) và luồng `ml_dsp_thread` (`6144 B` stack, `0` lỗi) *(TEST_PASSED)*.
- [x] `M15.3` Tự kiểm tra lúc boot trên PCB thật: `tensor shape`, `kTfLiteInt8`, `scale`, `zero_point` *(TEST_PASSED: `TFLM_BOOT_PASS`)*.
- [x] `M15.4` Chạy `Golden Vector Self-Test` (`50` cửa sổ) + E2E RAW `T052` trực tiếp trên `nRF54L15`, đo sai lệch logit `LSB`, `Tensor Arena` thực tế (`ACC 6,484 B`, `GYR 12,260 B`) và chu kỳ `DWT->CYCCNT` (`128 MHz`: `ACC 868k..1.08M`, `GYR 4.57M..5.37M`, `hop100 71.4k..84.8k`, `E2E 0 LSB`, nhãn `50/50`, post-Softmax `max_dq_acc=4 / gyr=2 LSB`) *(TEST_PASSED: khớp `50/50` với `TFLite BUILTIN_REF`; `7/50` lệch `2–4 LSB` so với `BUILTIN_WITHOUT_DEFAULT_DELEGATES` do làm tròn `±1 LSB` tầng pre-Softmax khuếch đại qua Softmax `scale=1/256`, không đổi nhãn)*.
- [ ] `M15.5` Benchmark đối sánh trực tiếp trên chip `nRF54L15` giữa `1D-CNN INT8` và `1D-SepCNN INT8` cùng đầu vào (hiện mới có `ACC SepCNN 100 Hz 1s = 6.77 ms` vs `GYR CNN 200 Hz 2s = 35.69 ms`).
- [x] `M15.6` Thu gọn `tensor_arena` tĩnh về `used_bytes * 1.15` (căn `16 B`: `ACC 7,472 B`, `GYR 14,112 B`, tiết kiệm `39,568 B` RAM) và tách sạch `golden_vectors.h` trên bản `inference` production (`FLASH 327,808 B = 21.01%`, `RAM 96,220 B = 36.71%`, `golden_symbols_in_inference=0`, `ring_drop=0`) *(TEST_PASSED trên PCB)*.
- **AC:** Khớp nhãn dự đoán `>= 98%` (và sai lệch logit `<= ±1 LSB`) giữa `Python INT8` và `nRF54L15 INT8` trên `50` golden vectors; đo được số thật `Latency / RAM / RRAM`. *(Ghi chú thực nghiệm PCB: nhãn khớp `50/50 = 100%`, E2E RAW `T052` khớp `0 LSB`, `50/50` khớp `TFLite BUILTIN_REF`, và pre-Softmax `<= ±1 LSB` so với `BUILTIN_WITHOUT_DEFAULT_DELEGATES`; chỉ phần xác suất lượng tử hóa sau Softmax có `7/50` vector lệch `2–4 LSB = <= 1.56%` xác suất. Chưa đóng AC `M15` thành `DONE` vì `M15.5` chưa đo cùng đầu vào và `OLED` còn hở chân phần cứng nên chưa test tranh chấp SSD1306 kết hợp.)*

### `M16` — Real-time Inference & Post-processing (`P0` · Phụ thuộc: `M15` · Trạng thái: `NOT_STARTED`)
- [ ] `M16.1` Cài đặt `sliding_window_buf` nhận lô `10 mẫu (50 ms)` từ FIFO và kích hoạt suy luận mỗi bước trượt `50%`.
- [ ] `M16.2` Nhúng Tầng 1 (`Activity Gate`) & Tầng 2 (`Running Detector`), tự động bỏ qua gọi CNN khi đang `IDLE / WALKING`.
- [ ] `M16.3` Thực thi chuẩn hóa + lượng tử hóa đầu vào + `tinyml_runner` trong `ml_dsp_thread` (`Prio 7`, không chặn `imu_acq_thread`).
- [ ] `M16.4` Cài đặt Tầng 4 (`Post-processing`): ngưỡng độ tự tin, làm mượt đa số `3–5` cửa sổ, cộng dồn `% Heel / % Forefoot / Cadence`.
- [ ] `M16.5` Phát BLE Telemetry gọn `1 Hz` khi có kết nối, đồng thời chạy hoàn toàn độc lập khi ngắt BLE.
- [ ] `M16.6` Kiểm thử trực tiếp trên cổ tay qua chuỗi chuyển trạng thái `Đứng → Đi bộ → Chạy gót → Chạy mũi → Dừng`.
- **AC:** Suy luận thời gian thực ổn định trên pin với `fifo_overflow_cnt == 0`, độ trễ suy luận nhỏ hơn nhiều lần bước trượt cửa sổ.

### `M17` — OLED, GPS, Buzzer & User Interface (`P1` · Phụ thuộc: `M01, M16` · Trạng thái: `NOT_STARTED`)
- [ ] `M17.1` Mở rộng `gnss_service.c` giải mã tốc độ, tính `Pace (phút:giây/km)` có lọc mượt và đồng bộ giờ `UTC+7`.
- [ ] `M17.2` Thiết kế màn hình `OLED` hiển thị rõ kiểu tiếp đất chủ đạo, `% Heel/Forefoot`, `Cadence`, `Pace/Giờ`.
- [ ] `M17.3` Bổ sung cử chỉ nâng cổ tay bật màn hình (*Wrist-Raise to Wake*) và tự tắt OLED sau `12 giây` hạ tay.
- [ ] `M17.4` Cài đặt phản hồi Buzzer trung lập theo `target_strike_pref` (`NONE / FOREFOOT / HEEL`) do người dùng chọn.
- [ ] `M17.5` Kiểm chứng độ chính xác **vận tốc (`speed_cms`) và quãng đường/Pace** ngoài trời của `GP-02` *(đã xác nhận `3D FIX` ngoài trời trong log `M03`)*.
- **AC:** OLED/Buzzer/GPS hoạt động mượt ngoài trời mà không gây bất kỳ lỗi tràn FIFO nào trên `BMI260`.

### `M18` — RRAM Storage & Power Management (`P1` · Phụ thuộc: `M16, M17` · Trạng thái: `NOT_STARTED` · Xem [`MEMORY_BUDGET.md`](MEMORY_BUDGET.md), [`POWER_BUDGET.md`](POWER_BUDGET.md))
- [ ] `M18.1` Bật `NVS` trên `storage_partition` (`64 KiB` RRAM tại `0x0016D000`).
- [ ] `M18.2` Lưu bản ghi tổng kết cuối mỗi buổi chạy (`run_session_record` có `CRC16`, không ghi liên tục mỗi bước).
- [ ] `M18.3` Cho phép đọc lại lịch sử các buổi chạy qua BLE sau khi chạy không mang điện thoại.
- [ ] `M18.4` Tối ưu năng lượng theo 5 chế độ (`Sleep`, `Idle`, `Recording`, `Running`, `Emergency`), tắt OLED & đưa `GP-02` về Sleep khi không dùng, cảnh báo `LOW_BATT` qua `VDD`.
- [ ] `M18.5` Build bản tắt RTT debug, đo dòng thực tế trên đường `B+` cho từng chế độ và tính thời lượng pin thực nghiệm.
- **AC:** Dữ liệu lịch sử RRAM bảo toàn qua thao tác tắt/bật công tắc nguồn `SW2`; có bảng đo dòng thực tế cho đủ các chế độ.

### `M19` — System Integration & Field Testing (`P0` · Phụ thuộc: `M16` *(+`M17/M18`)* · Trạng thái: `NOT_STARTED` · Xem [`TEST_PLAN.md`](TEST_PLAN.md))
- [ ] `M19.1` Kiểm tra tổng thể Stack, RAM, RRAM và cơ chế tự phục hồi lỗi bus cho bản tích hợp `MODE 2`.
- [ ] `M19.2` Chạy kiểm thử độ bền đeo tay độc lập bằng pin liên tục `30 phút` không dây nạp.
- [ ] `M19.3` Kiểm thử thực địa trực tuyến có quay video `240 FPS` đối chứng trên `>= 2–3 người chạy` (có người ngoài tập Train), gồm cả kịch bản chuyển đổi kiểu tiếp đất giữa chừng.
- [ ] `M19.4` Tính `Online Accuracy / Macro-F1` và độ trễ bắt kịp khi đổi kiểu chạy, đối chiếu với kết quả Offline `M14`.
- [ ] `M19.5` Lưu kết quả nghiệm thu thực địa.
- **AC:** `30 phút` chạy độc lập bằng pin `0` lần treo/reset; có số liệu đánh giá trực tuyến đối chứng với Ground Truth video.

### `M20` — Fall Detection & SOS (`P0` Giai đoạn sau · Phụ thuộc: `M16, M19` · Trạng thái: `NOT_STARTED`)
- [ ] `M20.1` Cài đặt `fall_detector.c` theo hướng nhẹ (`Free-fall < 0.45g` → `Impact > 5.5g` → `Đổi góc > 60°` → `Bất động 2.5 s` hoặc bộ phân loại dùng chung buffer `200 Hz`, `< 0.5 KiB` RAM).
- [ ] `M20.2` Đếm ngược `10 giây` trên OLED + Buzzer kèm thao tác **Hủy SOS** trực tiếp hoặc qua BLE.
- [ ] `M20.3` Gửi cảnh báo SOS (chức năng hỗ trợ BLE/GPS) xử lý đủ biên: mất kết nối BLE, GPS chưa fix hoặc tọa độ cũ (`coord_age_sec`).
- [ ] `M20.4` Tận dụng chung dữ liệu chạy nhanh & vung tay mạnh (`M09`/`M10`) và xem xét đối chứng với **`WEDA-FALL`** (`50 Hz`, `ODC-By 1.0`, có `ACC/GYR` người cao tuổi & trẻ, lưu ý lệch tần số `50 vs 200 Hz` và biên độ người trẻ/già) để đo tỷ lệ **`False Positive Rate` (`FP/giờ`)**.
- **Tham khảo nguồn `P1` Step Counter:** [**Clemson Pedometer Dataset**](https://cecas.clemson.edu/~ahoover/pedometer/) (`30` người, `>60,000` bước, `15 Hz` đồng bộ 3 vị trí + `277 MB` RAW `ACC/GYR/MAG`, phù hợp benchmark `Step Counter` sau khi chốt `P0` Foot Strike).
- [ ] `M20.5` Kiểm thử mô phỏng an toàn trên đệm mềm (**cấm thực hiện động tác té ngã nguy hiểm cho người**; ghi rõ thiết bị không phải hệ thống cứu hộ chứng nhận).
- **AC:** Có thống kê trung thực `False Positive / False Negative` và cơ chế hủy SOS hoạt động tin cậy.

### `M21` — Final Validation & Technical Documentation (`P0` · Phụ thuộc: `M19` · Trạng thái: `NOT_STARTED`)
- [ ] `M21.1` Clean build từ đầu cho cả `MODE 1` & `MODE 2`, chốt bảng `RAM / RRAM` và SHA-256 firmware cuối cùng.
- [ ] `M21.2` Chạy kiểm chứng tái lập trọn bộ pipeline huấn luyện → lượng tử hóa `INT8` → `50 golden vectors`.
- [ ] `M21.3` Rà soát giấy phép mã nguồn mở (`LICENSE.bmi260`, Zephyr, TFLM, CMSIS-NN).
- [ ] `M21.4` Tổng hợp báo cáo kỹ thuật & bảng biểu thực nghiệm phục vụ quyển đồ án tốt nghiệp.
- [ ] `M21.5` Hoàn tất kịch bản chạy demo bảo vệ đồ án và chốt `STATUS.md`.
- **AC:** Toàn bộ firmware và pipeline AI tái lập sạch `100%`, số liệu báo cáo khớp tuyệt đối với kết quả thực nghiệm.
