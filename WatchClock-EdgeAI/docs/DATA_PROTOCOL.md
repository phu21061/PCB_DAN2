# Đặc tả Giao thức Dữ liệu & Truyền tải BLE (`DATA_PROTOCOL.md`)

Tài liệu này rà soát và chuẩn hóa giao thức nhị phân truyền dữ liệu IMU `200 Hz` từ `nRF54L15` qua Bluetooth Low Energy về công cụ thu mẫu (Python `Bleak` trên Windows và Web Bluetooth trên Chrome Android), cũng như định dạng lưu trữ file gốc `.bin`, `.csv`, `.json`.

---

## 1. Thông số Luồng Dữ liệu Mục tiêu (Target Data Stream)

- **Tần số lấy mẫu mục tiêu:** `200 samples/s` (`Δt = 5.0 ms` danh nghĩa; tốc độ thực tế được hiệu chuẩn qua timestamp `GRTC` và `SENSORTIME` của BMI260).
- **Số kênh cảm biến:** `6 kênh` (`ax, ay, az, gx, gy, gz`), mỗi kênh `int16_t` (`Little-Endian`) → **`12 bytes / sample`**.
- **Số mẫu gộp mỗi lô (Batch size):** Tối đa **`10 samples / batch`** (`50 ms / batch`). Gói cuối phiên khi nhấn `STOP` được phép có `1 <= sample_count < 10`.
- **Tốc độ gói ứng dụng:** **`20 batches/s`**.
- **Kích thước gói:** **`148 bytes / batch`** (`proto_ver = 2` trong `ble_protocol.h`: header `28 bytes` bảo toàn đủ `seq_num`, `first_sample_index` 64-bit, `t0_us` 64-bit, `TIMESTAMP_VALID`, `ACC/GYR_CLIPPING` + payload `120 bytes` `int16_t[10][6]` nguyên bản không remap; vẫn lọt gọn trong 1 gói ATT Notify `<= 244 B` khi `MTU = 247`).
- **Tổng băng thông ứng dụng:** `148 B × 20 = 2,960 bytes/s` (`~23.68 kbps`, `< 4%` thông lượng 1M PHY).

> **Nguyên tắc kiểm chứng:** Không mặc định khẳng định "đảm bảo 0% mất gói". Tỷ lệ nhận gói thành công (*Packet Delivery Ratio — PDR*), số gói truyền lại và số lần tràn bộ đệm phải được đo thực tế và xuất tự động trong báo cáo chất lượng mỗi phiên thu.

---

## 2. Bảng UUID Dịch vụ & Đặc tính BLE GATT

Primary Service UUID: `12345678-1234-5678-1234-56789abcdef0`

| Characteristic | UUID (`12345678-1234-5678-1234-...`) | Quyền | Vai trò trong kiến trúc mới |
| :--- | :--- | :--- | :--- |
| **Control & Command (`CTRL`)** | `...56789abcdef2` | `Write`, `Notify` | Nhận lệnh điều khiển phiên (`START`, `STOP`, `MARK`, `SET_LABEL`, `SET_TIME`, `ACK_BATCH`, `GET_INFO`) và gửi phản hồi `CMD_ACK` |
| **Legacy Preview IMU** | `...56789abcdef3` | `Read`, `Notify` | Gói 12-byte mẫu đơn lẻ tần số thấp (`2–10 Hz`) chỉ dùng khi debug nhanh bằng *nRF Connect* (tắt khi đang stream lô `...def6`) |
| **GNSS NMEA / Fix Summary** | `...56789abcdef4` | `Read`, `Notify` | Chuỗi NMEA / tóm tắt tốc độ & tọa độ GPS (`1 Hz`) |
| **System Diagnostic Status** | `...56789abcdef5` | `Read`, `Notify` | Chuỗi/cấu trúc chẩn đoán hệ thống (`1 Hz`: trạng thái BMI260, OLED, GPS, mức đầy Ring Buffer, số lỗi I2C/FIFO) |
| **IMU Batch Stream (`STREAM`)** | `...56789abcdef6` | `Notify` | **Kênh truyền dữ liệu chính `148 bytes` (`proto_ver=2`) @ `20 Hz` (hoặc phân mảnh nếu `MTU` thấp)** |

---

## 3. Khung Gói `148 Bytes` (`struct ble_imu_batch_pkt`, `proto_ver = 2`)

Mọi trường đa byte đều mã hóa theo chuẩn **`Little-Endian`** (`__packed`, `BUILD_ASSERT == 148`):

| Byte Offset | Tên trường | Kiểu C | Độ dài | Mô tả & Quy tắc kiểm tra |
| :---: | :--- | :--- | :---: | :--- |
| `0..3` | `seq_num` | `uint32_t` | `4 B` | Số thứ tự lô tăng đơn điệu từ `0` khi bắt đầu phiên `START`. Dùng phát hiện **missing** hoặc **duplicate packet**. |
| `4..11` | `first_sample_index` | `uint64_t` | `8 B` | Chỉ số mẫu FIFO `sample_index` đầu tiên (`samples[0]`). Các mẫu kế tiếp trong cùng gói đảm bảo liên tục `first_sample_index + i`. |
| `12..19` | `t0_us` | `uint64_t` | `8 B` | Mốc thời gian `timestamp_us` (microsecond, đã bù clock drift từ `M03`) của `samples[0]` khi bit `TIMESTAMP_VALID=1`, bằng `0` khi `TIMESTAMP_VALID=0`. |
| `20..21` | `session_id` | `uint16_t` | `2 B` | Định danh phiên thu do Collector cấp trong lệnh `START`. |
| `22..23` | `gps_speed_cms` | `uint16_t` | `2 B` | Tốc độ mặt đất từ `GP-02` (`cm/s`), `0xFFFF` nếu GPS chưa có fix hoặc đã cũ. |
| `24` | `label_id` | `uint8_t` | `1 B` | **Requested Label**: `0=UNLABELED/IDLE`, `1=WALK`, `2=HEEL_STRIKE`, `3=FOREFOOT_STRIKE`, `4=MIDFOOT_STRIKE`, `5=SYNC_GESTURE`, `6=TRANSITION`. |
| `25` | `sample_count` | `uint8_t` | `1 B` | Số mẫu hợp lệ (`1..10`); gói cuối `STOP` chứa `1..9` mẫu dư (phần thừa điền `0`). |
| `26` | `flags` | `uint8_t` | `1 B` | Bit `[7:6]`: `proto_ver` (`0b10` = v2); Bit `5`: `TAIL_LAST_PKT`; Bit `4`: `ACC_CLIPPING`; Bit `3`: `GYR_CLIPPING`; Bit `2`: `FIFO_OVERFLOW_SEEN`; Bit `1`: `EVENT_MARK_ACTIVE`; Bit `0`: `TIMESTAMP_VALID`. |
| `27` | `dropped_batches` | `uint8_t` | `1 B` | Số lô hủy tại nguồn do đầy Ring Buffer (bão hòa ở `255`, bản đầy đủ ở `STOP_SUMMARY`). |
| `28..147` | `samples[10][6]` | `int16_t[10][6]` | `120 B` | 10 mẫu RAW `[ax, ay, az, gx, gy, gz]` giữ nguyên hệ trục BMI260 (`±2 g`, `±500 °/s`, `200 Hz` tạm giữ tới khi kiểm tra clipping thực tế). Python Collector kiểm tra thêm clipping từng trục theo `clip_abs_threshold_lsb` (`32760`) trong `SESSION_META`. |

---

## 4. Thương lượng Kết nối BLE, Phân mảnh Dự phòng & Xử lý Đứt kết nối

### 4.1. Đàm phán Tham số Kết nối (`PHY`, `DLE`, `MTU`, `Connection Interval`)
1. Ngay khi kết nối (`connected` callback):
   - Yêu cầu **`bt_gatt_exchange_mtu()`** mục tiêu `247 bytes` (cho phép ATT Notify tối đa `244 bytes`).
   - Yêu cầu **`2M PHY`** (`bt_conn_le_phy_update`) và **Data Length Extension (`DLE = 251 bytes`)**.
   - Đề xuất `Connection Interval = 15 ms – 22.5 ms`, `Latency = 0`, `Supervision Timeout = 4000 ms`.
2. **Phương án Dự phòng `1M PHY` và Phân mảnh Gói (`Packet Fragmentation Fallback`):**
   - Nếu thiết bị thu (adapter Bluetooth cũ trên laptop) chỉ hỗ trợ **`1M PHY`**, băng thông `2,960 B/s` vẫn chỉ chiếm `< 4%` khả năng truyền của `1M PHY` → hoạt động hoàn toàn bình thường.
   - Nếu sau khi đàm phán, `effective_mtu < 151 bytes` (`148 B + 3 B` ATT overhead, ví dụ `MTU = 23` hoặc `MTU = 64`): firmware tự động chuyển sang chế độ **Phân mảnh Mức Ứng dụng (`FRAG_MODE`)** — tách gói `148 B` thành các mảnh `<= (effective_mtu - 3)` có gắn header phân mảnh 2 byte (`seq_low`, `frag_info`: 4-bit `frag_idx`, 4-bit `frag_total`), đã kiểm chứng trên host C & codec Python (`StreamReassembler`); chưa ép test MTU thấp trực tiếp trên PCB do Windows/nRF54L15 tự thương lượng lên `247 B`. *(Lưu ý: `2M PHY`, `DLE`, `Conn Interval` thuộc `M04.3`, chưa triển khai.)*

### 4.2. Ring Buffer, Backpressure, Truyền lại theo Nhóm & Xử lý Mất Kết nối
1. **Kiến trúc Bộ đệm Vòng Có Khả năng Truyền lại (`Retransmittable Circular Batch Buffer`):**
   - Thay vì xóa ngay gói khỏi Ring Buffer vừa khi gọi `bt_gatt_notify()`, Ring Buffer quản lý 3 con trỏ:
     - `write_idx`: Vị trí luồng `imu_acq_thread` ghi lô mới vào.
     - `tx_idx`: Vị trí luồng `ble_tx_thread` đã gửi qua hàm `bt_gatt_notify()`.
     - `ack_idx`: Vị trí đã được Collector xác nhận qua bản tin **`ACK_GROUP(last_contiguous_seq)`** (gửi định kỳ mỗi `20 gói = 1 giây`, hoặc `NACK_RANGE(from_seq, to_seq)` khi Collector phát hiện nhảy cóc `seq_num`).
   - Vùng từ `ack_idx` đến `tx_idx` vẫn được giữ tạm trong RAM cho đến khi nhận `ACK_GROUP` (hoặc bị ghi đè theo chính sách ưu tiên mẫu mới khi bộ đệm đạt `90%` dung lượng trong lúc đứt kết nối dài).
2. **Backpressure với Stack BLE của Zephyr:**
   - Trước khi gửi, kiểm tra kết quả trả về của `bt_gatt_notify_cb()`. Nếu stack BLE báo đầy buffer TX (`-ENOMEM` / `-EAGAIN`), luồng `ble_tx_thread` chờ semaphore `tx_complete_sem` từ callback hoàn tất truyền của HCI thay vì spin-loop hay vứt bỏ gói.
3. **Kịch bản Đứt và Tái kết nối BLE (`Disconnect & Reconnect`):**
   - Nếu đang ở trạng thái `RECORDING` mà kết nối BLE bị rớt: `imu_acq_thread` **vẫn tiếp tục thu mẫu 200 Hz nạp vào Ring Buffer** (hiện `M04.2` dùng `64 slots × 148 B = 9,472 B` giữ `3.20 s` @ `200 Hz`; ở `M05` mới cân nhắc mở rộng theo nhu cầu thực tế nếu cần bù mất sóng dài `10–20 s`), đồng thời phát quảng bá nối lại tốc độ cao. *(Hiện trạng `M04.2` chưa có `ACK_GROUP`/`NACK_RANGE`/`RESUME_SYNC`: trong cửa sổ BLE Link Supervision Timeout khi ngắt kết nối đột ngột vẫn có thể mất gói trước khi `on_ble_disconnected` kích hoạt.)*
   - Khi Collector kết nối lại và gửi `RESUME_SYNC(last_received_seq)`, firmware tua `tx_idx` về `last_received_seq + 1` để xả bù toàn bộ dữ liệu thu được trong lúc rớt sóng. Nếu thời gian mất sóng vượt quá sức chứa Ring Buffer, cờ `RING_OVERFLOW` và biến `dropped_batches` ghi nhận chính xác số lô bị hụt để đánh dấu `Invalid Segment` trong dataset.

---

## 5. Đồng bộ Phiên (`START`, `MARK`, `STOP`) & Kiểm định Sau Phiên Thu

1. **Lệnh `START_SESSION`:** Collector gửi `(cmd=0x01, session_id, initial_label, sync_host_ms)` → MCU chốt `t_start_ms`, reset `seq_num = 0`, kích hoạt Buzzer + nháy khung đồng bộ trên OLED (phục vụ khớp video 240 FPS), và trả về bản tin **`SESSION_META`** chứa: `proto_ver`, `chip_id=0x27`, `accel_range_g`, `gyro_range_dps`, `odr_hz`, `ring_capacity_batches`, `effective_mtu`, `phy_mode`.
2. **Lệnh `MARK_EVENT` / `SET_LABEL`:** Collector gửi `(cmd=0x02/0x03, new_label_id, marker_code)` → MCU gắn cờ `EVENT_MARK_ACTIVE` ngay vào batch hiện tại, phát 1 tiếng bíp ngắn đánh dấu âm thanh cho camera, và gửi `CMD_ACK(applied_at_seq, applied_at_t_ms)`.
3. **Lệnh `STOP_SESSION` & Xả Mẫu Lẻ Cuối Phiên (`Tail Flush`):**
   - Khi nhận `STOP`, MCU đọc nốt số mẫu còn nằm trong FIFO phần cứng của BMI260 (`1..9` mẫu), đóng gói vào một gói cuối cùng có `sample_count = N_rem` và bật cờ `TAIL_LAST_PKT = 1`.
   - Sau khi gói cuối được gửi đi, MCU gửi bản tin tổng kết **`STOP_SUMMARY`** gồm: `total_batches_generated`, `total_samples_generated`, `total_dropped_batches`, `fifo_overflow_count`, `i2c_error_count`, `clipping_sample_count`, `duration_ms`.
4. **Kiểm tra Toàn vẹn Tự động ở Collector (`Post-Session Audit`):**
   - So khớp `received_unique_batches` với `total_batches_generated` từ `STOP_SUMMARY`.
   - Tính tốc độ lấy mẫu thực tế: $f_{\text{eff}} = \frac{N_{\text{samples}} - 1}{(t_{\text{last}} - t_0) / 1000}$. Cảnh báo nếu lệch quá $\pm 2\%$ so với `200 Hz`.
