# Ngân sách Năng lượng & Kế hoạch Quản lý Nguồn (`POWER_BUDGET.md`)

Tài liệu này phân tích kiến trúc cấp nguồn thực tế của PCB `watch_clock_50mm_release_2026-11-18`, dải điện áp làm việc của từng linh kiện, ước tính dòng tiêu thụ theo 5 chế độ vận hành và phương pháp đo kiểm thực nghiệm.

> **Nguyên tắc trung thực:** Không công bố bất kỳ con số "thời lượng pin X giờ" nào như kết quả chính thức khi chưa có phép đo dòng thực tế trên bo mạch và chưa xác nhận dung lượng danh định (`mAh`) của viên pin Li-Po đã hàn.

---

## 1. Phân tích Mạch Nguồn & Dải Điện áp Hoạt động của Linh kiện

### 1.1. Đường đi Nguồn trên PCB (Đã xác minh từ `final_netlist.xml`)
- **Sạc & Bảo vệ Pin:** Cổng USB-C `J1 (VBUS 5V)` → `U3 (TP4056-42-ESOP8)`, trở đặt dòng `R11 = 5 kΩ` → dòng sạc thiết kế **`I_CHG = 240 mA`** → nạp vào cực `B+` (`J5`). Cực âm pin qua cụm bảo vệ quá xả/quá dòng `U6 (DW01A)` + MOSFET kép `Q2 (FS8205)` về `GND`.
  - *Cảnh báo an toàn bắt buộc kiểm tra:* Nếu viên pin Li-Po vừa hàn có dung lượng `< 240 mAh`, cần thay `R11` lên `10 kΩ` (`120 mA`) để không sạc quá `1C`.
- **Công tắc Nguồn `SW2 (MSK-12C01-07)` & LDO `U2 (ME6211C33M5G)`:**
  - Chân `VIN` (`U2.1`) nối trực tiếp `B+`. Công tắc trượt `SW2` đóng/ngắt đường từ `B+` vào chân `CE` (`U2.3`, có trở kéo xuống `R7 = 100 kΩ` về `GND`).
  - Khi `SW2 = OFF`: `CE = 0V`, LDO ngắt hoàn toàn bus `+3.3V`, dòng rò tĩnh toàn mạch chỉ còn dòng nghỉ của `DW01A + TP4056 + ME6211_shutdown` (**`< 5 µA`** theo datasheet).
  - Khi `SW2 = ON`: `CE = B+`, phát sinh dòng tĩnh qua `R7`: $I_{R7} = V_{BAT} / 100\,\text{k}\Omega \approx 37\,\mu\text{A}$ cộng dòng tĩnh LDO `ME6211` (`~40–50 µA`) → **nền dòng tĩnh mạch nguồn $\approx 80 - 90\,\mu\text{A}$**.

### 1.2. Dải Điện áp Làm việc của Từng Linh kiện trên Bus `+3.3V`
| Linh kiện | Dải áp hoạt động (Datasheet) | Mức ngưỡng dưới giới hạn hệ thống | Ghi chú khi pin yếu (`B+ < 3.4V`) |
| :--- | :---: | :---: | :--- |
| **`ME54BS12` (`nRF54L15`)** | `1.7 V – 3.6 V` | `1.7 V` | Hoạt động rất rộng; có DCDC nội (`vregmain`) |
| **`Bosch BMI260`** | `VDD: 1.71–3.6 V`, `VDDIO: 1.2–3.6 V` | `1.71 V` | Rất bền vững khi sụt áp nhẹ |
| **`OLED 128×64` (Module I2C)** | `3.0 V – 3.3 V` (Charge pump nội) | `~2.8 V – 3.0 V` | Độ sáng giảm nhẹ khi `+3.3V` tụt dưới `3.0V` |
| **`Ai-Thinker GP-02`** | **`2.7 V – 3.6 V`** (Reset threshold: `2.35–2.6 V`) | **`2.7 V`** | **Linh kiện nhạy sụt áp nhất** (dòng đỉnh thu vệ tinh `> 25 mA`) |

> **Giới hạn đo pin của PCB hiện tại:** Do `B+` không nối vào chân ADC của `nRF54L15`, firmware sẽ dùng `SAADC` đo kênh nội `VDD` (hoặc bộ so sánh `POFCON` đặt ở `3.0V / 3.1V`) để phát cảnh báo **`LOW BATTERY`** khi pin cạn dưới mức giữ ổn áp của LDO (`B+ < ~3.35V`).

---

## 2. Ước tính Dòng Tiêu thụ Theo Thành phần (Từ Datasheet — Chờ Đo Thực nghiệm ở `M18`)

| Khối Phần cứng | Trạng thái Tắt / Ngủ sâu | Trạng thái Hoạt động | Phát hiện Kỹ thuật Quan trọng trên PCB Hiện tại |
| :--- | :---: | :---: | :--- |
| **`nRF54L15` (CPU + BLE)** | System ON Idle: `~3–10 µA` | BLE Streaming 20Hz: `~1.5–3.0 mA`; TinyML Inference bursts: `~4–6 mA` (theo chu kỳ duty-cycle) | Bật `NRF5X_REG_MODE_DCDC` trên `&vregmain` giúp giảm ~30–40% dòng MCU & Radio |
| **`BMI260` (6-axis IMU)** | Suspend: `~3.5 µA` | Normal 6-axis `200 Hz` (Gyro+Accel): **`~0.65 – 0.85 mA`** | Gyroscope chiếm >90% dòng của IMU; có thể tắt Gyro khi ở chế độ chờ `Idle` (chỉ bật Accel low-power `~15–50 µA` làm Activity Gate!) |
| **`OLED 128×64`** | Display OFF (`0xAE`): **`~10 – 20 µA`** | Hiển thị chữ (~15–25% điểm sáng): **`~3 – 8 mA`** | Tự động tắt màn hình (`0xAE`) sau `10–15 giây` không tương tác giúp tiết kiệm ngay `3–8 mA`! |
| **`Ai-Thinker GP-02`** | **`P0.02 (N/F) = 0`: `~5.0 mA`** *(Sleep mode datasheet trang 8!)* | Continuous BDS+GPS (`N/F = 1`): **`~23.0 mA`** (đỉnh `>30 mA`) | **Nút cổ chai năng lượng lớn nhất:** Vì chân nguồn chính `U5.8 (P3.3V)` nối cứng `+3.3V` (không có MOSFET cắt nguồn cao áp), ngay cả khi kéo `P0.02 = LOW`, `GP-02` vẫn tiêu thụ `~5 mA` theo datasheet! |
| **`Loa Buzzer` (`P0.03`)** | `P0.03 = 0`: `0 µA` | Khi phát tiếng bíp: **`~15 – 30 mA`** (chỉ kêu 100–200 ms) | Không ảnh hưởng dòng trung bình dài hạn, nhưng gây sụt áp tức thời nếu pin yếu |
| **Mạch nguồn (`U2 + R7 + U6`)** | `SW2 OFF`: `< 5 µA` | `SW2 ON`: `~80 – 90 µA` | Cố định theo phần cứng |

---

## 3. Năm Chế độ Quản lý Năng lượng của Hệ thống (`5 Power Profiles`)

| Chế độ | Cấu hình Phần cứng & Phần mềm | Mức dòng Kỳ vọng (Ước tính lý thuyết — Cần đo xác nhận) |
| :--- | :--- | :--- |
| **1. `POWER_OFF / SHIP` (Gạt `SW2 = OFF`)** | Cắt chân `CE` của LDO `ME6211`, toàn bộ bus `+3.3V = 0V` | `< 10 µA` (chỉ còn mạch bảo vệ pin `DW01A`) |
| **2. `SLEEP / STANDBY` (`SW2 = ON`, Không chạy)** | OLED `OFF (0xAE)`, BMI260 chỉ bật Accel Low-Power (`25 Hz`), BLE quảng bá chậm (`1000 ms`), `GP-02` kéo `N/F = LOW`, tắt RTT | Phụ thuộc thực tế dòng ngủ `GP-02` (`~5.1 mA` nếu đúng spec trang 8; thấp hơn nếu module ngắt sâu hơn — **phải đo thực tế ở M18**) |
| **3. `IDLE_WATCH` (Xem giờ & Chờ chạy)** | OLED `ON` (tự tắt sau 15s), BLE kết nối/quảng bá, `GP-02` `N/F = LOW` | `~8 – 13 mA` khi sáng màn hình; giảm về mức `SLEEP` khi màn hình tắt |
| **4. `RECORDING_MODE` (`MODE 1` Thu Dataset)** | BMI260 `200 Hz` 6 trục, BLE `20 pkt/s`, OLED hiện `REC` (có thể giảm độ sáng `0x81, 0x30`), `GP-02` bật (`N/F = HIGH`) nếu thu ngoài trời hoặc tắt nếu chạy máy chạy bộ/trong sân ngắn | `~10 – 14 mA` (tắt GPS) hoặc `~30 – 36 mA` (bật GPS liên tục) |
| **5. `RUNNING_INFERENCE` (`MODE 2` TinyML độc lập)** | BMI260 `200 Hz` FIFO, Tầng 1..4 + TinyML INT8 chạy mỗi `0.5 s`, BLE chỉ phát tổng kết chu kỳ thưa hoặc tắt, OLED bật theo cử chỉ lắc cổ tay (*wrist-raise to wake*), `GP-02` tùy chọn (`OFF` hoặc chu kỳ) | `~7 – 12 mA` (GPS Sleep, OLED auto-dim) hoặc `~28 – 34 mA` (GPS Active) |
| **6. `EMERGENCY_SOS` (`P2` Tùy chọn)** | Buzzer hú chu kỳ, OLED nháy cảnh báo, BLE phát SOS công suất cao, chốt tọa độ GPS rồi đưa GPS về Sleep để giữ pin phát sóng BLE lâu nhất | `~20 – 35 mA` (trong 10s đếm ngược + chu kỳ còi định vị) |

---

## 4. Phương pháp Đo Dòng Thực nghiệm ở Milestone `M18`

1. **Thiết bị đo:** Đồng hồ vạn năng số có thang đo `mA / µA` (hoặc Nordic Power Profiler Kit II — `PPK2` / điện trở shunt `1.0 Ω ±1%` mắc nối tiếp vào dây dương `B+` của pin trước khi vào pad `J5`, tuyệt đối ngắt cáp USB-C và tháo dây nạp SWD `J2` khi đo để loại bỏ dòng rò qua mạch nạp!).
2. **Bảng phép đo bắt buộc ghi vào báo cáo đồ án:**
   - Dòng khi `SW2 = OFF`.
   - Dòng ở `SLEEP` (`OLED OFF`, `GP-02 N/F = LOW`, `SEGGER RTT` tắt) → Kiểm chứng trực tiếp dòng ngủ thực tế của `GP-02` trên mạch!
   - Dòng trung bình & dòng đỉnh ở `MODE 1 (DATA COLLECTION)` (có GPS và không GPS).
   - Dòng trung bình ở `MODE 2 (REAL-TIME INFERENCE)` (khi OLED sáng vs khi OLED tự tắt, chỉ chạy TinyML ngầm).
3. **Tính thời lượng pin có căn cứ:**
   $$T_{\text{est (hours)}} = \frac{0.85 \times C_{\text{battery (mAh)}}}{I_{\text{measured\_avg (mA)}}}$$
   *(Hệ số `0.85` tính đến ngưỡng cắt sớm tại `~3.35V` của LDO `3.3V`)*.
