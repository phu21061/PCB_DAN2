# Quy trình Huấn luyện Machine Learning & Triển khai TinyML (`ML_PIPELINE.md`)

Tài liệu này quy định chuẩn mực thực nghiệm cho toàn bộ quy trình xử lý tín hiệu số (DSP), huấn luyện mô hình học máy / học sâu trên PC, lượng tử hóa INT8 và kiểm chứng tương đương số học trên vi điều khiển **nRF54L15**.

---

## 1. Quy tắc Chống Rò rỉ Dữ liệu (`Zero Data Leakage Rules`)

Đây là tiêu chuẩn bắt buộc để kết quả đồ án có giá trị khoa học thực sự:

1. **Chia tập theo Người tham gia (`Subject-Independent Split`) TRƯỚC khi cắt cửa sổ chồng lấn:**
   - Toàn bộ các phiên chạy của một người `P_i` chỉ được nằm duy nhất trong **một** tập (`Train`, `Validation`, hoặc `Test`).
   - **Nghiêm cấm** trộn chung các cửa sổ trượt (`50% overlap`) rồi dùng `train_test_split(shuffle=True)`, vì hai cửa sổ kề nhau trùng `50%` dữ liệu sẽ làm độ chính xác ảo vọt lên `>98%` nhưng thất bại hoàn toàn trên người đeo mới.
2. **Chiến lược Đánh giá Chéo:**
   - Với Pilot (`3–5 người`): dùng **Leave-One-Subject-Out (LOSO)**.
   - Với Dataset chính thức (`10–15 người`): giữ cố định `2–3 người` làm tập **Hold-out Test** độc lập cuối cùng, phần còn lại dùng **Group K-Fold (`K = 4` hoặc `5`) theo `participant_id`** để chọn siêu tham số và kích thước cửa sổ.
3. **Tính Tham số Chuẩn hóa & Hiệu chuẩn INT8 Chỉ từ Tập `Train`:**
   - Mean $\mu_c$ và độ lệch chuẩn $\sigma_c$ (`c = 0..5`) cho chuẩn hóa Z-score:
     $$x'_{t,c} = \frac{x_{t,c} - \mu_c}{\sigma_c + \epsilon}$$
     chỉ được ước lượng trên tập `Train`, sau đó đóng băng để áp dụng cho `Val`, `Test` và nhúng cố định vào mảng hằng số C trên `nRF54L15`.
   - Tập `representative_dataset` dùng để hiệu chuẩn thang lượng tử hóa **Post-Training INT8 Quantization** chỉ được trích mẫu từ tập `Train`.

---

## 2. Thí nghiệm Khảo sát Kích thước Cửa sổ (`Window Size Ablation Study`)

Không áp đặt cứng cửa sổ `300 ms` (vốn chỉ phù hợp khi gắn IMU trực tiếp ở bàn chân). Trên dữ liệu cổ tay, ở Milestone `M11` & `M13`, thực hiện thí nghiệm có kiểm soát trên cùng một phân hoạch dữ liệu với `Overlap = 50%`, đầu vào `6 kênh (ax, ay, az, gx, gy, gz)` @ `200 Hz`:

| Mã Cấu hình | Độ dài Thời gian | Kích thước Tensor Đầu vào (`T × C`) | Đặc điểm Sinh cơ học Cổ tay |
| :---: | :---: | :---: | :--- |
| **`W300`** | `300 ms` | `60 × 6` | Chứa chưa đầy 1 bước chạy (~0.85 bước ở 170 SPM), độ trễ thấp nhất |
| **`W500`** | `500 ms` | `100 × 6` | Bao phủ trọn vẹn ~1.4 bước chân (1 nửa chu kỳ vung tay) |
| **`W1000`** *(Mặc định khởi đầu)* | **`1000 ms`** | **`200 × 6`** | **Bao phủ trọn 1 chu kỳ sải chân hoàn chỉnh (trái + phải, ~2.8 bước)** |
| **`W1500`** | `1500 ms` | `300 × 6` | Bao phủ ~4 bước chân, ổn định chu kỳ hơn nhưng tăng Tensor Arena |
| **`W2000`** | `2000 ms` | `400 × 6` | Bao phủ ~5–6 bước chân, độ trễ phản hồi 2 giây, tốn RAM nhất |

**Tiêu chí chọn cửa sổ tối ưu:** Cân bằng Pareto giữa **Macro F1-score (Subject-independent)**, **Recall từng lớp (`Heel` & `Forefoot`)**, **Kích thước Tensor Arena (KB)**, **Số phép nhân-cộng (MACs)** và **Độ trễ suy luận thực tế trên nRF54L15 (ms)**.

---

## 3. Hệ thống Mô hình So sánh (`Model Benchmark Suite`)

### 3.1. Mô hình 1 — Baseline Machine Learning: **Random Forest** (`M12`)
- **Đầu vào:** Vector đặc trưng thống kê & phổ trích xuất từ cửa sổ `T × 6` (cho từng trục + độ lớn $\|a\|, \|\omega\|$: `Mean`, `STD`, `RMS`, `Min`, `Max`, `Peak-to-Peak`, `Skewness`, `Kurtosis`, `Zero-Crossing Rate`, `Dominant Frequency`, năng lượng 3 dải tần `0.5–2.5 Hz`, `2.5–6 Hz`, `6–25 Hz`).
- **Vai trò:** Thiết lập mốc chuẩn (*strong tabular baseline*), xếp hạng độ quan trọng đặc trưng (*Feature Importance*) để hiểu bản chất vật lý của tín hiệu cổ tay.

### 3.2. Mô hình 2 — Học sâu Chuẩn: **1D-CNN** (`M13`)
- **Đầu vào:** Tensor chuỗi thời gian chuẩn hóa `(1, T, 6)`.
- **Kiến trúc gọn nhẹ định hướng MCU:**
  - `Conv1D(filters=16, kernel_size=5, stride=1, padding='same') + BatchNorm + ReLU + MaxPool1D(2)`
  - `Conv1D(filters=32, kernel_size=5, stride=1, padding='same') + BatchNorm + ReLU + MaxPool1D(2)`
  - `Conv1D(filters=32, kernel_size=3, stride=1, padding='same') + BatchNorm + ReLU`
  - `GlobalAveragePooling1D` → `Dropout(0.3)` → `Dense(2, Softmax)` *(hoặc logits cho INT8)*.
- **Lưu ý tương thích TFLite Micro / CMSIS-NN:** Trong runtime TFLite Micro, `Conv1D` được biểu diễn nội bộ thành `Reshape -> Conv2D(height=1, width=T) -> Reshape`, tận dụng trực tiếp kernel tăng tốc **`arm_convolve_wrapper_s8`** của **ARM CMSIS-NN** trên Cortex-M33 DSP!

### 3.3. Mô hình 3 — Học sâu Tối ưu Nhúng: **1D-Separable CNN (`1D-SepCNN`)** (`M13`)
- Thay các khối `Conv1D` chuẩn bằng **`DepthwiseConv1D` (tách riêng từng kênh cảm biến) + `Pointwise Conv1D (1×1)`** (trộn tương quan liên trục Accel-Gyro):
  - Giảm đáng kể số lượng tham số (*Parameters*) và số phép tính (*MACs*), tận dụng kernel **`arm_depthwise_conv_wrapper_s8`** của **CMSIS-NN**.
- **Giá trị nghiên cứu cốt lõi của đồ án:** So sánh định lượng trực tiếp giữa **1D-CNN** và **1D-SepCNN** trên cả 6 trục đánh giá: *Macro F1, Model Size (KB), Peak Tensor Arena (KB), MACs, Inference Latency (ms trên nRF54L15), và Năng lượng tiêu thụ trên mỗi lần suy luận (µJ)*.

### 3.4. Tiêu chí Đánh giá Cho Cả 3 Bài toán Dùng Chung Dataset
1. **`P0` — Foot-Strike TinyML (`Heel` vs `Forefoot`):** Đánh giá chéo `LOSO` / `Group K-Fold` độc lập người chạy; Pilot gate đạt **Macro F1 `>= 0.70`**, độ sụt lượng tử hóa `INT8 <= 2.0%`, đối chiếu 3 tầng `nRF54L15` khớp `>= 98%` (sai số logit `<= 1 LSB`).
2. **`P1` — Step Counter & Cadence (`DSP`):** Kiểm chứng trên cùng phân đoạn `WALK` + `RUN` có `step_count_gt` từ video `120/240 FPS`; mục tiêu sai số đếm bước `MAPE <= 3.0%` và sai số nhịp bước Cadence `MAE <= 4 SPM`.
3. **`P0` (Giai đoạn sau) — Fall Detection:** Đánh giá `Sensitivity / Recall` trên tập kịch bản rơi-va chạm đệm mềm an toàn và đo **`False Positive Rate` (`FP/giờ`)** trên toàn bộ tập chạy nhanh/vung tay mạnh của dataset chung (kết hợp xác minh hủy SOS).

---

## 4. Lượng tử hóa INT8 & Quy trình Đối chiếu Tương đương 3 Tầng (`3-Tier Equivalence Verification`)

Không bao giờ dừng lại ở việc xuất file `.tflite` sang mảng C `const unsigned char model_data[]`! Mọi mô hình đưa xuống MCU ở `M14` – `M15` bắt buộc phải đi qua quy trình kiểm chứng 3 tầng trên **cùng một bộ `N = 50` cửa sổ IMU chuẩn (`golden_vectors.bin`)**:

```mermaid
flowchart LR
    GV["50 Cửa sổ IMU Chuẩn\n(golden_vectors)"] --> E1["Tầng 1: Python Float32\n(Keras / PyTorch Reference)"]
    GV --> E2["Tầng 2: Python INT8\n(TFLite Interpreter INT8\nFull Integer in/out)"]
    GV --> E3["Tầng 3: nRF54L15 INT8\n(TFLite Micro + CMSIS-NN\nChạy thật trên PCB qua RTT)"]

    E1 -->|"Đo độ suy giảm lượng tử hóa\n(Delta Macro-F1 <= 2.0%)"| CMP1["Báo cáo Quantization Drop"]
    E2 <-->|"Đối chiếu từng phần tử\n(|q_mcu - q_py| <= 1 LSB\nNhãn khớp >= 98-100%)"| E3
```

### Danh sách Kiểm tra Kỹ thuật Bắt buộc khi Nhúng (`M15` Checklist)
1. **Kiểm tra Toán tử (`MicroMutableOpResolver`):** Chỉ đăng ký đúng danh sách toán tử mô hình sử dụng (`Reshape`, `Conv2D`, `DepthwiseConv2D`, `MaxPool2D`, `Mean` cho GlobalAveragePooling, `FullyConnected`, `Softmax`), xác nhận không có toán tử nào rơi vào nhánh unsupported.
2. **Kiểm tra Tham số Lượng tử hóa Đầu vào / Đầu ra:**
   - Đọc trực tiếp `input->params.scale` và `input->params.zero_point` tại lúc khởi tạo trên MCU, in ra log RTT để đối chiếu khớp 100% với thông số xuất từ Python:
     $$q_{\text{in}} = \text{clamp}\left(\text{round}\left(\frac{x'_{\text{norm}}}{\text{scale}_{\text{in}}}\right) + \text{zp}_{\text{in}}, -128, 127\right)$$
3. **Đo Dung lượng `Tensor Arena` Thực tế:** Sử dụng `tflite::RecordingMicroAllocator` in ra chính xác số byte Arena đã cấp phát cho *Head* và *Tail*, từ đó đặt kích thước `tensor_arena` tĩnh có biên an toàn `+15%` (không đoán mò con số 64 KB).
4. **Đo Thời gian Suy luận Thực tế (`Inference Latency`):** Dùng bộ đếm chu kỳ phần cứng Cortex-M33 **`DWT->CYCCNT`** (hoặc `k_cycle_get_32()`) đo trên 100 lần chạy liên tiếp trên chip nRF54L15 ở 128 MHz, báo cáo đầy đủ `Min / Mean / Max / P99 (µs / ms)`.
