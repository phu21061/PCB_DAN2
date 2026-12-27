# Trạng thái dự án

- **Mục tiêu:** `P0` = Foot Strike (`EXP11A` TinyML) + Fall Detection (`M20`); `P1` = Step/Cadence (`DSP`); hỗ trợ BLE/OLED/GPS/Buzzer. `Collect V1` (`14efd95`) giữ nguyên (đã test biên dịch `FLASH 222,600 B`, `RAM 78 KB`, `ml_symbols_in_collect=0`).
- **BLE Collect/Inference (`TEST_PASSED`):** Dùng chung service `...abcdef0`; `CTRL (...abcdef2)` + `GET_INFO (0x08)` + `STATUS (...abcdef5)` hoạt động cả 2 mode (`;MODE=COLLECT`/`INFERENCE`), `STREAM (...abcdef6)` chỉ bắt buộc cho Collect. Android (`app-debug.apk`) xóa cache GATT khi đổi DB, nhận diện mode không yêu cầu `STREAM` khi `INFERENCE`, không retry lặp nếu thiếu service. Regression OPPO + PCB PASS (`READY #1..#6`, `MTU 247 B`, `GET_INFO`, Disconnect/Reconnect, Auto-Reconnect sau mất nguồn `2.63–5.06s`, giữ nguyên 68 phiên).
- **M15.6 TinyML PCB (`M15` `IN_PROGRESS`, `M15.1–M15.4 & M15.6 TEST_PASSED`):**
  - `inference-diag` thu gọn arena: `FLASH 414,060 B (26.53%)`, `RAM 110,980 B (42.34%)`, `50/50` golden + E2E `T052` PASS (`0 LSB`); `7/50` lệch `2–4 LSB` ở xác suất sau Softmax (`scale=1/256`) khớp `0 LSB` với `TFLite BUILTIN_REF` (làm tròn `±1 LSB` pre-Softmax).
  - `inference` production sạch (`_SEGGER_RTT=0x20001070`, `zephyr.hex` `3D302D1C...649C6D`): `FLASH 327,808 B (21.01%)`, `RAM 96,220 B (36.71%)`, `golden_symbols=0`, `cmsis_nn=5`. Boot PCB: `acc_arena=6,484/7,472 B`, `gyr_arena=12,260/14,112 B`, `ring_drop=0`, `ble=1`, `ovf=0`, `i2c_err=0`, `ml_stk_free=4,584`, `main_stk_free=2,680`. Vung tay live `inference-diag`: `n=538 (H=526, F=12)`, `ble=1`, `ring_drop=35` cố định lúc self-test.
  - Hạn chế: `OLED` hở chân (`no ACK -5`, từng có `1` cụm `ts_invalid=47` / `max_i2c_us=121400` khi dò OLED lỗi), `M15.5` chưa đo cùng đầu vào.
- **Step Counter `6 x 30s` ([clemson_step_results.json](../dataset/annotations/clemson_step_results.json), [step_6x30s_manual_gt.json](../dataset/annotations/step_6x30s_manual_gt.json)):** `MAE=1.50` bước, `MAPE=1.67%`, `Bias=-1.50` bước, `Cadence MAE=1.75 SPM` (9 km/h: `-1` bước; 11 km/h: `-2` bước).
- **Kiểm thử:** `pytest tools/ml/tests` (`9/9`), `pytest tools/collector/tests` (`9/9`), Android `testDebugUnitTest` (`34/34`), C host tests (`3/3`) **PASSED**.

## Bước tiếp theo
1. Hàn lại chân OLED (nếu cần test SSD1306 kết hợp) và chốt `M15.5` hoặc chuyển sang `M16` (Activity Gate + EMA/Majority post-processing + 1 Hz BLE Inference telemetry).
2. Tối ưu lại khởi động Step DSP nếu cần khử độ trễ `-1..-2` bước đầu đoạn (tùy chọn P1).
