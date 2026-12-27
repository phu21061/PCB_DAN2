# Hướng dẫn Xây dựng Dataset, Đồng bộ Video & Xác thực Ground Truth (`DATASET_GUIDE.md`)

Tài liệu này quy định quy trình khoa học bắt buộc để thu thập, đồng bộ hóa và xác thực nhãn dữ liệu chuyển động cổ tay cho đề tài nhận dạng kiểu tiếp đất, đảm bảo giá trị học thuật và độ tin cậy của đồ án tốt nghiệp.

---

## 1. Nguyên tắc Cốt lõi về Nhãn Dữ liệu (Label Taxonomy)

> **Quy định bắt buộc:** Nhãn mà người chạy được yêu cầu thực hiện hoặc tự bấm chọn trên phần mềm (**Requested Label**) **TUYỆT ĐỐI KHÔNG** được coi mặc nhiên là **Ground Truth** để đưa thẳng vào tập huấn luyện/đánh giá, vì người chạy rất dễ vô thức quay về kiểu tiếp đất quen thuộc khi mỏi hoặc khi thay đổi tốc độ.

Mọi đoạn dữ liệu trong Dataset đều phải lưu song song **2 cấp nhãn**:
1. **`requested_label`**: Kiểu chạy được hướng dẫn trong kịch bản thu (`HEEL_REQ`, `FOREFOOT_REQ`, `MIDFOOT_REQ`, `WALK_REQ`, `IDLE_REQ`).
2. **`verified_label`** (gán sau khi đối chiếu Video quay chậm `120 / 240 FPS`):
   - `VERIFIED_HEEL`: Gót giày chạm mặt đất rõ ràng trước phần giữa và mũi bàn chân trên video quay chậm.
   - `VERIFIED_FOREFOOT`: Phần ức/mũi bàn chân chạm mặt đất đầu tiên; gót chạm sau hoặc không chạm.
   - `VERIFIED_MIDFOOT`: Đế giày vùng gót và ức bàn chân tiếp xúc mặt đất gần như đồng thời *(ghi nhận riêng để phân tích mở rộng P2, không gộp bừa vào Heel hay Forefoot)*.
   - `UNCERTAIN`: Khó phân biệt bằng mắt trên video quay chậm hoặc bước chạy nửa vời → **Loại khỏi tập Train/Test 2 lớp chính**, lưu riêng để phân tích biên mờ.
   - `INVALID_SEGMENT`: Đoạn chuyển tiếp tăng/giảm tốc đầu và cuối lượt chạy, đoạn rớt gói BLE chưa khôi phục, đoạn người chạy dừng chỉnh dây/xem đồng hồ, hoặc bước khuất khỏi khung hình camera → **Bắt buộc cắt bỏ trước khi tạo cửa sổ**.

---

## 2. Phương pháp Đồng bộ Thời gian giữa Camera Quay chậm (120/240 FPS) và IMU Cổ tay

Vì đồng hồ hệ thống của điện thoại quay video và bộ đếm `k_uptime_get_32()` trên `nRF54L15` là hai miền thời gian độc lập, mỗi phiên ghi hình **phải thực hiện nghi thức đồng bộ kép ở ĐẦU phiên và CUỐI phiên** (giúp khử cả độ lệch mốc 0 *offset* lẫn độ trôi xung nhịp *clock drift*):

### Quy trình Đồng bộ 3 Tín hiệu (`Tri-Modal Sync Anchor`)
1. Người tham gia đứng trước ống kính camera quay chậm (`120 FPS` hoặc `240 FPS`, đặt ngang tầm thấp nhìn rõ cả **bàn chân tiếp đất** lẫn **cổ tay đeo thiết bị** ở đầu/cuối lượt).
2. Người điều khiển nhấn nút **`MARK_SYNC`** trên Collector:
   - **Tín hiệu BLE/IMU:** Firmware bật cờ `EVENT_MARK_ACTIVE` tại gói `seq_sync` (mốc `t_imu_sync_ms`).
   - **Tín hiệu Thị giác & Âm thanh:** Cùng mili-giây đó, màn hình **OLED đảo trắng toàn màn hình 200 ms** và **Buzzer phát tiếng bíp chuẩn 150 ms** (thu vào track âm thanh/hình ảnh của video).
3. Ngay sau tiếng bíp `1–2 giây`, người đeo thực hiện **Động tác Đồng bộ Cơ học (`3-Tap Sync Gesture`)**: dùng bàn tay kia gõ dứt khoát **3 nhịp cách nhau ~0.5 giây** trực tiếp lên vỏ thiết bị/cổ tay trước ống kính camera:
   - Trên video `240 FPS` (`4.17 ms / frame`), khung hình tay chạm thiết bị xác định được chính xác tới `±1–2 frames` (`< 10 ms`).
   - Trên dữ liệu IMU `200 Hz` (`5.0 ms / sample`), 3 đỉnh nhọn xung gia tốc $SVM$ xác định chính xác tới `±1 sample` (`5 ms`).
4. Khớp tuyến tính 2 mốc đồng bộ đầu phiên $(t_{\text{imu,1}}, t_{\text{vid,1}})$ và cuối phiên $(t_{\text{imu,2}}, t_{\text{vid,2}})$:
   $$t_{\text{imu}}(t_{\text{vid}}) = t_{\text{imu,1}} + \frac{t_{\text{imu,2}} - t_{\text{imu,1}}}{t_{\text{vid,2}} - t_{\text{vid,1}}} \cdot (t_{\text{vid}} - t_{\text{vid,1}})$$

---

## 3. Cấu trúc Lưu trữ Dữ liệu Chuẩn cho Mỗi Phiên Thu

Mỗi phiên thu tạo ra một thư mục độc lập theo quy ước đặt tên nhất quán, không chứa tên thật của người tham gia:

```text
dataset/
├── collected/ hoặc pilot/ / official/
│   └── P01/                                     # Mã người tham gia ẩn danh (P01..P15)
│       └── T001_20261221_160500_heel_strike/
│           ├── T001_...bin                      # Luồng nhị phân gốc 148 B/gói nhận từ BLE (append-only, flush tức thời)
│           ├── T001_...csv                      # sample_index, timestamp_us, timestamp_valid, ax..gz, session_id, seq_num, label_id, flags, gps_speed_cms, dropped_batches
│           ├── T001_..._meta.json               # Metadata chuẩn hóa: participant_id, trial_id, requested_label, speed_kmh, environment, wrist_side, strap_tightness, imu_acc_range_g, imu_gyr_range_dps, odr_hz, has_video_sync, usable_for_training
│           ├── T001_..._quality_report.json     # Báo cáo tự động: samples_received, throughput, missing/dup/ooo, clipping, ts_invalid, fifo_overflow, quality_status (VALID/ERROR)
│           └── ground_truth_annotations.csv     # Khung thời gian đối chiếu video 120/240 FPS: start_ms, end_ms, verified_label, step_count_gt, reviewer_note
```

### Tận dụng Chung Dataset cho 3 Bài toán
Một lần thu tín hiệu IMU cổ tay `200 Hz` có video xác thực và metadata chuẩn hóa được tái sử dụng cho cả 3 bài toán:
1. **`P0` — Phân loại Kiểu Tiếp đất (`Heel Strike` vs `Forefoot Strike`):** Dùng các đoạn chạy ổn định `VERIFIED_HEEL` / `VERIFIED_FOREFOOT` (từ Pilot `3–5 người` trước khi mở rộng `10–15 người`).
2. **`P1` — Đếm bước chân & Cadence (DSP):** Dùng chung toàn bộ các đoạn `WALK`, `VERIFIED_HEEL`, `VERIFIED_FOREFOOT`, `VERIFIED_MIDFOOT`; bổ sung cột `step_count_gt` đếm từ video `120/240 FPS` để kiểm chứng sai số đếm bước và nhịp bước (`SPM`) mà không phải thu bộ dữ liệu chạy riêng.
3. **`P0` (Giai đoạn sau) — Phát hiện Té ngã (`Fall Detection`):** Dùng chính tập chạy nhanh, vung tay mạnh (`swing`), `SYNC_GESTURE` (`3-Tap`), `WALK` và `IDLE` để đo tỷ lệ báo giả (*False Positive Rate*), chỉ bổ sung các kịch bản rơi-va chạm mô phỏng an toàn trên đệm mềm ở giai đoạn sau. Các phiên đánh dấu `usable_for_training = false` bị loại tự động khỏi cả 3 bài toán.

---

## 4. Giai đoạn Bắt buộc: Pilot Study (`M09`) Trước Khi Thu Dataset Lớn

### 4.1. Thiết kế Thí nghiệm Pilot (`3 – 5 người tham gia`)
- **Biến kiểm soát:**
  1. Cố định **hướng đeo thiết bị trên cổ tay**: đeo trên **mặt mu cổ tay trái**, giữ nguyên trục RAW `BMI260` (`+X` = `J3` hướng bàn tay, `-X` = `USB-C` hướng khuỷu tay, `+Y` = `buzzer` hướng ngón út, `-Y` = `SW1/SW2` hướng ngón cái, `+Z` = `OLED` hướng ra ngoài cổ tay, `-Z` = mặt sau PCB hướng vào da — ACC đã xác minh 6 tư thế tĩnh, chiều quay GYR cần kiểm thử động thêm khi vung tay). Thử nghiệm vung tay `60 s` cho thấy `ax` chạm `-32,567 LSB` (`99.4%` thang `±2 g`), nên trước khi vào Pilot chính thức phải **chuẩn hóa metadata và đánh giá chuyển thang đo ACC/GYR** (`±8 g` / `±16 g`, `±1000` / `±2000 °/s`).
  2. Kiểm tra **2 mức độ chặt dây đeo** (vừa khít chắc chắn vs hơi lỏng) để đo nhiễu trượt quán tính vỏ mạch trên xương cổ tay.
  3. Mỗi người chạy **cả 2 kiểu tiếp đất (`VERIFIED_HEEL` và `VERIFIED_FOREFOOT`)** ở **ít nhất 2 dải tốc độ giống nhau** (ví dụ: chạy chậm `~7–8 km/h` và chạy trung bình `~10–11 km/h`). *Bắt buộc thu đối xứng tốc độ trên cùng một người để mô hình không học nhầm tốc độ chạy thành kiểu tiếp đất!*

### 4.2. Các Chỉ số Phân tích Khả thi trong Pilot Study
- Đồ thị miền thời gian `ax, ay, az, gx, gy, gz`, độ lớn $\|a\|$, $\|\omega\|$.
- Thống kê đặc trưng theo lớp: `RMS`, `STD`, `Peak-to-Peak`, `Kurtosis`, tỷ lệ mẫu chạm ngưỡng bão hòa (*Clipping ratio* để quyết định giữ `±16g / ±2000 dps` hay hạ xuống `±8g / ±1000 dps` nhằm tăng gấp đôi độ phân giải LSB!).
- Phổ tần số `FFT` và mật độ phổ công suất `PSD` (`Welch`): kiểm tra dải tần guồng tay (`1.2–2.2 Hz`), dải bước chân (`2.4–4.4 Hz`) và các hài bậc cao (`5–25 Hz`).
- Kết quả phân loại thử bằng mô hình **Random Forest baseline** theo đánh giá **Leave-One-Subject-Out (LOSO)** giữa các người chạy trong Pilot.

### 4.3. Tiêu chí Quyết định `GO / REVISE / STOP-REDEFINE`
- **`GO` (Chuyển sang `M10` thu Dataset chính thức 10–15 người):**
  - Tỷ lệ mất gói BLE sau khôi phục `< 0.5%`, `0` lỗi tràn FIFO không phát hiện, tỷ lệ clipping `< 0.1%`, đồng bộ video đạt sai số `< 25 ms`.
  - Mô hình baseline đánh giá chéo độc lập người chạy (*Subject-independent*) trên các đoạn `VERIFIED_HEEL` vs `VERIFIED_FOREFOOT` đạt **Macro F1-score $\ge 0.70$** (cao hơn rõ rệt mức ngẫu nhiên `0.50` và không bị sụp đổ khi đổi tốc độ chạy).
- **`REVISE` (Điều chỉnh cấu hình & thu bổ sung Pilot):**
  - Xảy ra lỏng dây đeo gây nhiễu, thang đo chưa tối ưu, mất gói BLE `> 0.5%`, hoặc Macro F1 nằm trong vùng `0.58 – 0.69` do lẫn tốc độ/tư thế tay → Cố định lại cơ khí dây đeo, điều chỉnh thang đo/bộ lọc và lặp lại Pilot nhỏ.
- **`STOP / REDEFINE` (Định nghĩa lại phạm vi bài toán cùng giảng viên hướng dẫn):**
  - Nếu dù dây đeo đã chắc, dữ liệu sạch và Ground Truth video chuẩn xác nhưng đánh giá độc lập người chạy chỉ đạt Macro F1 `< 0.58` (tín hiệu cổ tay của người mới hoàn toàn không tách được Heel vs Forefoot tổng quát) → Đề xuất chuyển sang bài toán khả thi hơn có căn cứ thực nghiệm (ví dụ: *mô hình cá nhân hóa hiệu chuẩn nhanh theo người đeo — Subject-calibrated TinyML*, hoặc đổi vị trí gắn sang cổ chân/mu giày với cùng phần cứng).

---

## 5. Đạo đức Nghiên cứu & An toàn Khi Thu Dữ liệu

1. Người tham gia tự nguyện, được giải thích rõ quy trình chạy và quay video phần chân/cổ tay, ký xác nhận đồng ý tham gia thí nghiệm đồ án.
2. Mọi file dữ liệu chỉ lưu mã ẩn danh (`P01`, `P02`...); video gốc có hình ảnh cá nhân không đưa lên kho mã nguồn công khai.
3. Khởi động kỹ trước khi chạy; chạy thử từng hiệp ngắn (`30 – 60 giây`), nghỉ giữa hiệp để tránh chấn thương khi chạy kiểu tiếp đất không quen. **Tuyệt đối không yêu cầu người tham gia thực hiện bất kỳ động tác té ngã nguy hiểm nào.**
