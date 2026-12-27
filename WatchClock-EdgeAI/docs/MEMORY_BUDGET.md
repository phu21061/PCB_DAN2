# Ngân sách Bộ nhớ RAM & RRAM (`MEMORY_BUDGET.md`)

Tài liệu này quản lý chặt chẽ tài nguyên bộ nhớ của **Nordic nRF54L15 (`cpuapp`)** dựa trên thông số phần cứng thực tế và số liệu biên dịch đã đo được trên dự án.

---

## 1. Tài nguyên Phần cứng Thực tế & Số liệu Đo Cơ sở (Measured Baseline)

### 1.1. Dung lượng Vật lý trên `nRF54L15` (`cpuapp`)
- **SRAM (`cpuapp_sram`):** `256 KiB` (`262,144 bytes`, dải địa chỉ `0x20000000 – 0x2003FFFF`).
- **NVM / RRAM (`cpuapp_rram`):** Tổng dung lượng SoC là `1.5 MB`, trong đó vùng cấp cho `cpuapp_rram` trong Devicetree Zephyr là **`1,524 KiB` (`1,560,576 bytes`, `0x00000000 – 0x0017CFFF`)** *(36 KiB cuối dành cho vùng hệ thống/FLPR theo cấu trúc SoC)*.
- **Lưu ý phân vùng RRAM:** Không mặc định "còn trống 1.2 MB RRAM để ghi dữ liệu tùy ý". Nếu sau này bật `MCUBoot` hai phân vùng (`slot0` + `slot1` theo `nrf54l15_cpuapp_partition.dtsi`), mỗi slot ứng dụng chỉ có **`712 KiB`** và `storage_partition` chuẩn là **`36 KiB`**. Trong đồ án này, ta chạy **Single-slot không MCUBoot** nhưng **vẫn phải khai báo tường minh `storage_partition` cố định `64 KiB` ở cuối `cpuapp_rram` (`0x0016D000 – 0x0017CFFF`)** để cô lập hoàn toàn vùng ghi `NVS` khỏi vùng mã chương trình và trọng số TinyML!

### 1.2. Số liệu Biên dịch Thực tế Đã Đo (Measured Build Baseline — NCS v3.4.3)
| Phiên bản Image đã Build | RRAM / Flash Đã Dùng | % trên `1,524 KiB` | SRAM Đã Dùng | % trên `256 KiB` |
| :--- | ---: | ---: | ---: | ---: |
| Bản Bring-up gốc (BMI260 + GPS poll + BLE cơ bản) | `157,840 B` (`154.1 KiB`) | `10.11%` | `34,120 B` (`33.3 KiB`) | `13.02%` |
| Bản Bring-up mở rộng (UART30 ISR + MTU 247 + OLED + RTT 4KB) | `168,440 B` (`164.5 KiB`) | `10.79%` | `42,756 B` (`41.8 KiB`) | `16.31%` |
| Bring-up M01.5 (Kconfig mode, ODR 200 Hz ACC+GYR, buzzer inactive) | `169,084 B` (`165.1 KiB`) | `10.83%` | `43,924 B` (`42.9 KiB`) | `16.76%` |
| **`collect` M04.2 hiện tại** (`WATCH_CLOCK_BLE_STREAM=y`, `64 slots`) | **`215,564 B`** (`210.5 KiB`) | **`13.81%`** | **`74,292 B`** (`72.6 KiB`) | **`28.34%`** |
| **`inference` M04.2 hiện tại** (`WATCH_CLOCK_BLE_STREAM=n`) | **`179,992 B`** (`175.8 KiB`) | **`11.53%`** | **`55,748 B`** (`54.4 KiB`) | **`21.27%`** |

---

## 2. Dự toán Chi tiết Ngân sách RAM (`256 KiB` = `262,144 B`) theo Hai Chế độ Build

Vì `MODE 1 (DATA COLLECTION)` cần Ring Buffer lớn nhưng không chạy TinyML, còn `MODE 2 (REAL-TIME INFERENCE)` cần Tensor Arena nhưng không cần đệm truyền thô hàng chục giây, việc tách 2 cấu hình build Kconfig giúp cả 2 chế độ đều giữ mức biên an toàn RAM rất rộng (`> 35%` RAM dự phòng):

| Thành phần Bộ nhớ SRAM | Baseline hiện tại (Đo thực tế) | Dự kiến `MODE 1: DATA COLLECTION` (`M05–M10`) | Dự kiến `MODE 2: REAL-TIME INFERENCE` (`M15–M19`) | Ghi chú xác minh |
| :--- | ---: | ---: | ---: | :--- |
| **Zephyr Kernel, Drivers & Globals** | `~11.5 KiB` | `13.0 KiB` | `14.0 KiB` | Gồm mutex, workqueue, pinctrl, driver state |
| **Thread Stacks** (Main, SysWQ, Logging, App threads) | `~10.5 KiB` | `18.0 KiB` | `22.0 KiB` | `ml_dsp_thread` ở Mode 2 cấp `4–6 KiB` stack riêng |
| **BLE Host + SoftDevice Controller + ACL/ATT Buffers** | `~14.0 KiB` | `20.0 KiB` | `16.0 KiB` | Mode 1 tăng số buffer TX notifications cho `20 pkt/s` |
| **SEGGER RTT Buffer** | `4.0 KiB` | `4.0 KiB` | `4.0 KiB` (`0 KiB` ở bản tiết kiệm pin) | Tắt được qua `overlay-lowpower.conf` ở M18 |
| **IMU FIFO Raw Read Buffer** | `~0.1 KiB` | `2.0 KiB` | `2.0 KiB` | Đủ đọc burst toàn bộ FIFO phần cứng BMI260 |
| **BLE Stream Ring Buffer (`batch_ring_buf`)** | `72.6 KiB` *(64 slots)* / `54.4 KiB` *(Inf)* | **`9.25 – 52.0 KiB`** *(Hiện `64 × 148 B = 9.25 KiB`; mở rộng ở M05 nếu cần)* | **`0 KiB`** *(Tắt ở Mode 2)* | Không mặc định tăng Ring Buffer khi chưa có bằng chứng mất sóng dài cần bù |
| **OLED Framebuffer (`fb` + `prev_fb` dirty-page)** | `2.0 KiB` | `2.0 KiB` | `2.0 KiB` | `2 × 1024 B` (128×64 monochrome) |
| **GNSS UART Ring Buffer & Parser State** | `~0.7 KiB` | `1.5 KiB` | `1.5 KiB` | `512 B` ISR ring + line/state buffers |
| **DSP Sliding Window & Normalization Buffers** *(Dùng chung 3 tác vụ)* | `0 KiB` | `0 KiB` | `8.0 – 10.5 KiB` | Cửa sổ trượt `<= 400 × 6` dùng chung cho TinyML Foot-Strike + Step/Cadence DSP + Fall FSM (`< 1 KiB` thêm cho trạng thái bước/té) |
| **TinyML `tensor_arena` (TFLite Micro + CMSIS-NN)** | `0 KiB` | `0 KiB` | **`24.0 – 48.0 KiB`** *(Đo bằng RecordingMicroAllocator)* | **Không đoán cứng**: đo thực tế theo từng cửa sổ `W300..W2000` ở M14/M15 |
| **C++/TFLM Runtime Heap / Static Overhead** | `0 KiB` | `0 KiB` | `6.0 KiB` | Cấu trúc interpreter & op resolver tĩnh (`CONFIG_HEAP_MEM_POOL_SIZE` hạn chế tối đa) |
| **TỔNG RAM DỰ KIẾN SỬ DỤNG** | **`41.8 KiB` (`16.3%`)** | **`~108.5 KiB` (`42.4%`)** | **`~99.5 – 123.5 KiB` (`38.9% – 48.2%`)** | |
| **BIÊN AN TOÀN CÒN TRỐNG (`Safety Margin`)** | **`214.2 KiB` (`83.7%`)** | **`~147.5 KiB` (`57.6%`)** | **`~132.5 – 156.5 KiB` (`51.8% – 61.1%`)** | Yêu cầu nghiệm thu: **Luôn giữ trống $\ge 25\%$ (`64 KiB`) RAM** |

---

## 3. Dự toán Ngân sách RRAM (`1,524 KiB` = `1,560,576 B`) theo Phân vùng

| Vùng / Thành phần RRAM | Địa chỉ Dự kiến | Dung lượng Cấp phát / Dự kiến dùng | Ghi chú |
| :--- | :--- | ---: | :--- |
| **1. Phân vùng Mã chương trình (`code_partition`)** | `0x00000000 – 0x0016CFFF` | Cấp tối đa **`1,460 KiB`** | Đủ cho cả phương án Single-slot hoặc nâng cấp MCUBoot sau này |
| *— Trong đó: Zephyr OS + BLE Stack + Drivers + UI* | — | *`~175 – 210 KiB`* | *Đo thực tế hiện tại: `164.5 KiB`* |
| *— Trong đó: Bosch BMI260 Init Blob (`bmi260_init_data`)* | — | *`8.0 KiB` (`8,192 B`)* | *Đã bao gồm trong `164.5 KiB` hiện tại* |
| *— Trong đó: TFLite Micro Runtime + CMSIS-NN Kernels* | — | *`~55 – 95 KiB` (Chỉ Mode 2)* | *Phụ thuộc số toán tử đăng ký trong `MicroMutableOpResolver`* |
| *— Trong đó: INT8 Model FlatBuffer (`.tflite` C array)* | — | *`~10 – 45 KiB` (Chỉ Mode 2)* | *1D-SepCNN INT8 thường chỉ `8–20 KiB`; 1D-CNN INT8 `15–45 KiB`* |
| *— Trong đó: DSP Step/Cadence + Fall FSM (M16–M20)* | — | *`~3 – 6 KiB` (Chỉ Mode 2)* | *Chạy chung trên luồng `200 Hz`, không cần Tensor Arena riêng* |
| **Tổng RRAM Code thực dùng dự kiến (Mode 2)** | — | **`~255 – 360 KiB` (`~16.7% – 23.6%`)** | Còn dư `> 1,100 KiB` trong vùng `code_partition` |
| **2. Phân vùng Lưu trữ Dữ liệu (`storage_partition` — NVS)** | `0x0016D000 – 0x0017CFFF` | Cố định **`64 KiB`** | Lưu cấu hình người dùng & hàng trăm bản ghi thống kê buổi chạy (`~64–128 B/buổi`) |

---

## 4. Quy trình Đo Kiểm & Xác nhận Bộ nhớ ở Mỗi Milestone

Ở cuối các Milestone có thay đổi firmware (`M01..M05`, `M15..M19`), bắt buộc thực hiện:
1. Ghi nhận bảng `Memory region (FLASH / RAM)` trực tiếp từ đầu ra linker của `build.ps1`.
2. Chạy `cmake --build <build_dir> --target ram_report` và `rom_report` (công cụ chuẩn của Zephyr) để xác định chính xác từng symbol chiếm RAM/RRAM lớn nhất.
3. Bật `CONFIG_THREAD_ANALYZER=y` hoặc `CONFIG_INIT_STACKS=y` trong phiên kiểm thử để đo **High-Water Mark** thực tế của từng Thread Stack (đảm bảo không có thread nào dùng quá `80%` stack được cấp).
4. Ở `M15`, dùng `RecordingMicroAllocator` ghi log số byte `tensor_arena` thực tế lên RTT và lưu vào `MEMORY_BUDGET.md`.
