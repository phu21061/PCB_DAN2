# Kế hoạch Kiểm thử & Nghiệm thu Toàn Hệ thống (`TEST_PLAN.md`)

Tài liệu này định nghĩa phương pháp kiểm thử định lượng từ mức thanh ghi phần cứng, toàn vẹn giao thức truyền tải, chất lượng dataset, tương đương số học mô hình AI cho đến kiểm thử thực địa trên người chạy.

---

## 1. Ma trận Kiểm thử Theo Tầng (Verification Matrix)

| Mã Nhóm Test | Hạng mục Kiểm thử | Phương pháp & Công cụ Thực hiện | Tiêu chí Nghiệm thu Định lượng (`PASS` Threshold) | Milestone áp dụng |
| :--- | :--- | :--- | :--- | :---: |
| **`T-HW-01`** | Xác minh Bus I2C21 & Cấu hình BMI260 | Đọc đối chiếu lại (*read-back*) các thanh ghi `CHIP_ID (0x00)`, `ACC_CONF`, `ACC_RANGE`, `GYR_CONF`, `GYR_RANGE`, `FIFO_CONFIG` sau khi ghi; test ở `100 kHz` và `400 kHz` | `CHIP_ID == 0x27`, `100%` thanh ghi đọc lại khớp giá trị ghi; `i2c_error_count == 0` trong `10 phút` chạy liên tục | `M02` |
| **`T-FIFO-02`** | Tốc độ lấy mẫu FIFO, Timestamp & Đồng vận I2C với OLED | Thu liên tục `60,000 mẫu` (`5 phút` @ `200 Hz`) trong khi OLED cập nhật liên tục `4 Hz` trên cùng `I2C21` | $f_{\text{eff}} \in [197.0, 203.0]\,\text{Hz}$ (sai số $\le 1.5\%$); `fifo_overflow_count == 0`; không có khe hở $\Delta t > 8\,\text{ms}$ sau nội suy lô | `M03` |
| **`T-BLE-03`** | Độ tin cậy Truyền tải BLE & Xả bù Ring Buffer | Truyền `5 phút` ở khoảng cách `2 m` (điều kiện thường) và bài test **Rớt/Nghẽn sóng giả lập** (đưa máy thu ra xa `10–15 m` hoặc tạm dừng nhận `10 giây` rồi nối lại) | Ở `2 m`: `missing_packets == 0`, `duplicate_packets == 0`. Khi nghẽn `< 12 giây`: Ring Buffer xả bù đủ hoặc báo cáo chính xác `100%` số lô hụt trong `STOP_SUMMARY`; gói lẻ cuối phiên (`1..9` mẫu) được lưu đủ | `M04`, `M05`, `M06` |
| **`T-SYNC-04`** | Độ chính xác Đồng bộ Video 120/240 FPS & IMU | Thực hiện nghi thức `MARK_SYNC` (OLED flash + Buzzer) + `3-Tap Gesture` đầu và cuối phiên `60 giây` (lặp lại `5 lần`) | Độ lệch thời gian giữa đỉnh gia tốc gõ lần 3 trên IMU và khung hình va chạm trên video sau hiệu chuẩn tuyến tính **`<= 20 ms`** (`<= 4 mẫu IMU`) | `M08` |
| **`T-DATA-05`** | Kiểm định Chất lượng Dataset & Chống Rò rỉ | Script `validate_dataset.py` quét toàn bộ thư mục `dataset/`: kiểm tra `seq_num`, clipping, độ dài đoạn, và kiểm tra tập `Train ∩ Val ∩ Test` theo `participant_id` | `0` người chạy xuất hiện ở nhiều hơn 1 tập; `0` cửa sổ chứa mẫu `INVALID_SEGMENT`; tỷ lệ mẫu bão hòa thang đo `< 0.2%` | `M09`, `M10`, `M11` |
| **`T-ML-06`** | Tương đương Số học 3 Tầng (`Float -> Py INT8 -> MCU INT8`) | Nạp `50` cửa sổ chuẩn `golden_vectors` vào firmware test harness trên `nRF54L15`, xuất vector xác suất/logits INT8 qua RTT so với Python `tf.lite.Interpreter` | Sai số tuyệt đối từng logit đầu ra INT8 **`|q_mcu - q_py| <= 1 LSB`**; tỷ lệ khớp nhãn dự đoán giữa Python INT8 và MCU INT8 **`>= 98%`** (mục tiêu `100%` trên điểm xa biên) | `M14`, `M15` |
| **`T-RT-07`** | Thời gian thực, RAM Stack & Chạy Độc lập trên Pin | Chạy `MODE 2` độc lập bằng pin Li-Po (tháo hoàn toàn cáp SWD và USB-C) trong `15 phút` chạy bộ thực tế; lưu thống kê vào RRAM rồi đọc lại | `0` lần watchdog/hardfault reset; sử dụng Stack mọi thread `< 80%`; tổng RAM tĩnh `< 75%` (`< 192 KiB`); độ trễ 1 lần suy luận nhỏ hơn `20%` chu kỳ trượt cửa sổ (ví dụ `< 100 ms` cho bước trượt `500 ms`) | `M16`, `M18`, `M19` |
| **`T-STEP-08`** | Đếm bước chân & Cadence (`P1`, DSP) | Đối chiếu số bước & nhịp bước `SPM` tính bằng DSP trên cùng dữ liệu đi bộ/chạy có video `120/240 FPS` xác thực | Sai số đếm bước `MAPE <= 3.0%` và sai số Cadence `MAE <= 4 SPM` so với video | `M16`, `M17`, `M19` |
| **`T-FALL-09`** | Phát hiện té ngã & Hủy SOS (`P0` giai đoạn sau) | Đánh giá `FP/giờ` trên toàn bộ tập chạy nhanh/vung tay mạnh của dataset chung và test rơi-va chạm đệm mềm an toàn + nút hủy `10 s` | Kiểm chứng hủy SOS tin cậy `100%`, định lượng rõ `Sensitivity` (trên đệm mềm) và `False Positive Rate` trên tập chạy/sinh hoạt | `M20` |

---

## 2. Quy tắc Ghi nhận Bằng chứng Kiểm thử

Mọi kết quả kiểm thử khi cập nhật lên [`BUILD_AND_TEST_RESULTS.md`](BUILD_AND_TEST_RESULTS.md) và [`PROJECT_STATUS.md`](PROJECT_STATUS.md) phải đính kèm:
1. Ngày giờ chạy test và phiên bản firmware / mã băm SHA-256 của file `zephyr.hex`.
2. Lệnh thực thi chính xác đã gõ.
3. Đoạn log RTT / báo cáo JSON thực tế trích xuất từ phép đo.
4. Kết luận phân loại rõ: `PASS`, `FAIL` (kèm mã lỗi trong `KNOWN_ISSUES.md`), hoặc `WAITING_FOR_HARDWARE_TEST`.
