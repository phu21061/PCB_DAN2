# Đặc tả Phần cứng & Pin Mapping (`HARDWARE.md`)

Tổng hợp cấu hình phần cứng bo mạch **`watch_clock_50mm_release_2026-11-18`**, phân biệt rõ thông tin **đã xác minh trên mạch thật**, **đã xác minh từ Netlist/Datasheet**, và **chưa xác minh**.

## 1. Linh kiện Trên Bo mạch

| Ký hiệu | Tên CAD | Thực tế trên PCB | Trạng thái xác minh | Ghi chú kỹ thuật |
| :--- | :--- | :--- | :--- | :--- |
| `U4` | `ME54BS12-nRF54L15` | **MinewSemi ME54BS12 (`nRF54L15`)** | **ĐÃ TEST TRÊN MẠCH** | Cortex-M33 @ 128 MHz, `256 KB` RAM, `1.5 MB` RRAM, `PART=0x00054B15`, `AAC0`, MAC `XX:XX:XX:XX:XX:XX` |
| `U1` | `BMI270` | **Bosch BMI260** | **ĐÃ TEST TRÊN MẠCH** | Khác tên CAD! I2C addr `0x68` (`SDO=GND`, `CSB=+3.3V`), `CHIP_ID = 0x27`, nạp blob 8192B `INTERNAL_STATUS=0x01`; giữ hệ trục RAW không remap, đã xác minh 6 tư thế tĩnh ACC |
| `U5` | `GP-02_C503596` | **Ai-Thinker GP-02 (`AT6558R`)** | **ĐÃ XÁC NHẬN 3D FIX NGOÀI TRỜI** | GNSS NMEA `9600 bps` trên `UART30`, cổng U.FL `J4`. Đã xác nhận `3D FIX` ngoài trời trong log `M03`; **chưa xác minh độ chính xác vận tốc (`speed_cms`) và quãng đường/Pace**. |
| `J3` | `LCD` (1×4) | **OLED 128×64 I2C** | **ĐÃ TEST TRÊN MẠCH** | Hiển thị rõ 5 dòng (`RTC ADV`, giờ, `BMI:OK`, `GP02:RX OK`, `NMEA:834 IMU:733`), không lệch cột, chạy êm cùng `BMI260` trên `I2C21` *(mã `0x3C/0x3D` & `SSD1306/SH1106` sẽ ghi thêm từ RTT ở `M01.4`)* |
| `buzzer1` | `Buzzer` + `Q1` | Linh kiện lắp thực tế do người dùng xác nhận: **9056-TS, LK9776**, passive buzzer ([trang LK9776](https://linhkienx.com/9056-ts-buzzer-passive-coi-chip-tan-so-9x4-2mm-80db-xuyen-lo)); netlist footprint vẫn ghi PUI `AT-0927-TT-6-R` | **NETLIST + DATASHEET Q1/D1; WAITING_FOR_HARDWARE_TEST** | Người dùng xác nhận `3 VDC` định mức, `100 mA`, `2700 Hz`; mô tả cùng trang ghi `4–6 VDC` và `2–2.4 kHz`, chưa nhất quán. Mạch cấp buzzer từ `+3.3V`, cực âm qua Q1 (`MMBT2222A`, NPN low-side); `P0.03` qua `R3 = 1 kΩ` tới base; `D1=1N4148WS` mắc dập xung. Giữ nguyên Q1/R3. Với `VDD=3.3V`, dòng base ước tính `~2.6mA`; datasheet Q1 nêu điều kiện bão hòa `IC=150mA, IB=15mA`, nên headroom ở tải 100mA chưa được chứng minh ([Nexperia MMBT2222A](https://assets.nexperia.com/documents/data-sheet/MMBT2222A.pdf)). D1 có định mức dòng chỉnh lưu trung bình 150mA trong điều kiện datasheet ([Vishay 1N4148WS](https://www.vishay.com/docs/85751/1n4148ws.pdf)); dòng cuộn/nhiệt độ PCB chưa đo. Firmware để GPIO inactive và không tự phát âm lúc khởi động; burst kiểm thử 40 ms cách nhau 180 ms chỉ chạy theo gọi tường minh sau khi điều kiện đo an toàn được xác nhận.
| `U2/U3/U6` | `ME6211` / `TP4056` / `DW01A` | Cụm sạc USB-C (`J1`), bảo vệ pin & LDO `+3.3V` | **ĐÃ TEST TRÊN MẠCH** | `R11 = 5 kΩ` → dòng sạc `240 mA`; công tắc trượt `SW2` điều khiển chân `CE` của LDO `ME6211` (`R7 = 100 kΩ` xuống `GND`) |
| `J7` | `microSD` | **Không gắn linh kiện** | **KHÔNG SỬ DỤNG** | Có sẵn trở kéo lên `+3.3V` (`R15..R18`) trên `P1.04..P1.07` |

### GP-02 RF / anten (netlist schematic)

Netlist `final_netlist.xml` nối tâm `J4.1` trực tiếp trên net `Net-(J4-In)` (class `RF_50ohm`) tới `U5.11 ANT`; `J4.2` nối `GND`. `U5.14 VCC_RF/VRF` là `no-connect`. Schematic có đường RF cho anten thụ động, nhưng không cấp nguồn VRF cho anten chủ động. Loại anten hiện người dùng gắn tại J4 chưa được xác minh; không suy ra nguyên nhân NOFIX chỉ từ việc anten đã cắm.

## 2. Bảng Pin Mapping Cố định (`nRF54L15` — Cấm Tự Ý Thay Đổi)

> Miền ngoại vi `20`-series (`i2c21`, `gpiote20`, `pwm20`) thuộc **Port `P1`**; miền `30`-series (`uart30`, `gpiote30`) thuộc **Port `P0`**.

| Chức năng | Net Schematic | Pad `U4` | Chân SoC | Kết nối Vật lý | Ngoại vi Zephyr | Trạng thái |
| :--- | :--- | :---: | :---: | :--- | :--- | :--- |
| **I2C SCL** | `SCL` | `2` | **`P1.11`** | `U1.13 (SCX)`, `J3.2`, pull-up `R2 (4.7 kΩ)` lên `+3.3V` | `&i2c21` | `TEST_PASSED` (`100 kHz`; chưa tăng `400 kHz` do chưa có nhu cầu) |
| **I2C SDA** | `SDA` | `3` | **`P1.12`** | `U1.14 (SDX)`, `J3.1`, pull-up `R1 (4.7 kΩ)` lên `+3.3V` | `&i2c21` | `TEST_PASSED` (`100 kHz`; chưa tăng `400 kHz` do chưa có nhu cầu) |
| **IMU INT1** | `INT1` | `4` | **`P1.13`** | `U1.4 (INT1)` | `&gpio1 13` | `TEST_PASSED` (`200 Hz` IRQ) |
| **MCU → GPS** | `RXD` | `12` | **`P0.00`** | Qua `R10 (22 Ω)` → `U5.3 (RXD1` của GP-02) | `&uart30` (`TX`) | `XÁC MINH NETLIST` |
| **GPS → MCU** | `TXD` | `13` | **`P0.01`** | Qua `R12 (22 Ω)` ← `U5.2 (TXD1` của GP-02) | `&uart30` (`RX`, pull-up) | `TEST_PASSED` (`9600 bps`, 0 CRC err) |
| **GPS ON/OFF** | `ON/OFF_GPS` | `14` | **`P0.02`** | `U5.5 (N/F)` (`HIGH` = Run, `LOW` = Sleep) | `&gpio0 2` | `TEST_PASSED` (mức `HIGH`) |
| **Buzzer** | `BUZZER` | `15` | **`P0.03`** | Qua `R3 (1 kΩ)` → cực B `Q1` (`MMBT2222A`) | `&gpio0 3` *(Port P0 không có PWM cứng)* | `CHƯA TEST TRÊN MẠCH` |
| **SWD** | `/SWCKL`, `/SWDIO` | `17, 16` | `SWCLK/DIO` | `J2` (`1:GND, 2:SWCLK, 3:SWDIO, 4:+3.3V VTref`) | Debug Port | `TEST_PASSED` (`pyOCD`, không có `nRESET` trên `J2`) |
| **Reset** | `NRESET` | `18` | `nRESET` | Nút `SW1` cạnh phải + `R4 (10 kΩ)` + `C1 (100 nF)` | HW Reset | `XÁC MINH NETLIST` |
| *(Bỏ trống)* | `SD J7` | `F2,9,8,F1` | `P1.04..07` | Nối `R15..R18` lên `+3.3V` | Để **Disconnected / High-Z** | Không bật pull-down để tránh rò dòng |

- **Thứ tự pad vật lý `J3` (Mặt Top, trái → phải):** `1 [Pad vuông]: SDA` · `2: SCL` · `3: GND` · `4: +3.3V`.

### Quy ước Hệ trục RAW `BMI260` & Cách Đeo Cố định (Đã kiểm thử 6 tư thế trên PCB)
- **Nguyên tắc firmware:** Giữ nguyên hệ trục RAW từ thanh ghi/FIFO `BMI260`, không remap hay đảo dấu trong firmware. Tạm giữ thang đo **`±2 g`** (`16,384 LSB/g`), **`±500 °/s`** (`65.536 LSB/dps`), **`ODR 200 Hz`** cho tới khi có kết quả kiểm tra clipping khi chạy thử.
- **Hướng trục thực tế trên PCB (ACC đã xác minh 6 tư thế `|a| = 0.980–1.002 g`; chiều quay GYR chưa kiểm thử động):**
  - **`+X`** = cạnh **`J3`** (hướng về phía bàn tay) · **`-X`** = cổng **`USB-C`** (hướng về phía khuỷu tay)
  - **`+Y`** = cạnh **`buzzer`** (hướng về phía ngón út) · **`-Y`** = cạnh **`SW1/SW2`** (hướng về phía ngón cái)
  - **`+Z`** = mặt **`OLED`** (hướng ra ngoài cổ tay) · **`-Z`** = mặt sau PCB (hướng vào da)
- **Quy chuẩn đeo:** Đeo cố định trên **mặt mu cổ tay trái** theo đúng hướng trên trong suốt quá trình thu dữ liệu & suy luận.

## 3. Cấu hình Giao tiếp & Giới hạn Mạch Nguồn
- **Bus chung `I2C21` (`BMI260` + `OLED`):** Cấp `+3.3V`, trở kéo `4.7 kΩ`. Luồng `OLED` bắt buộc chia nhỏ từng page (`<= 128 B`) ở ưu tiên thấp và bật Hardware FIFO trên `BMI260` để không gây trượt mẫu `200 Hz`.
- **BLE (`nRF54L15` Radio):** Dùng `HFXO 32 MHz` (`load-capacitors = internal`, `15000 fF`) và `LFRC` nội (`hook PRE_KERNEL_1` dừng `LFCLK` nếu treo ở `LFXO` sau soft-reset). Đã kiểm thử ổn định `ATT MTU = 247 B` trên PCB (`1M PHY` mặc định); `2M PHY`/`DLE` giữ ở `M04.3` chỉ bật khi có bằng chứng cần thêm thông lượng.
- **Giới hạn đo pin & dòng ngủ:**
  1. **Không có cầu phân áp `B+` về ADC MCU:** Không đo được `% pin Li-Po` tuyến tính; chỉ đọc kênh `VDD` nội (`+3.3V`) / `POFCON` để báo `LOW_BATT` khi LDO bắt đầu sụt áp (`< 3.20 V`).
  2. **Dòng ngủ `GP-02`:** Cả `U5.8 (P3.3V)` và `U5.6 (VBAT)` nối cứng `+3.3V`, nên kéo `P0.02 = LOW` chỉ đưa `GP-02` về *Sleep mode `~5 mA`* (theo GP-02 Spec V1.0 tr.8). Tắt máy hoàn toàn (`< 5 µA`) bằng công tắc trượt `SW2 = OFF`.
  3. **Chưa xác minh cần người dùng xác nhận:** Dung lượng `mAh` của pin Li-Po (đảm bảo `>= 240 mAh` cho dòng sạc `240 mA`); điện áp làm việc 9056-TS do trang nhà cung cấp có thông tin không nhất quán (người dùng xác nhận linh kiện lắp thực tế là `LK9776`); controller OLED (`SSD1306` hay `SH1106`).
