# watch_clock — bản 50 × 50 mm, KiCad 10

Bản bàn giao ngày 18/11/2026: **50 × 50 mm, 2 lớp, FR-4 dày danh nghĩa 1,0 mm**, mask xanh. Kích thước được tăng theo yêu cầu ưu tiên độ chính xác. Giữ buzzer xuyên lỗ hiện tại; các cụm được bố trí lại để dành đủ khoảng hở anten, đường nguồn và vùng pin.

**Bản này thay thế bản 36,5 × 40 mm trước đó. Không dùng bộ Gerber cũ để sản xuất.** Bản cũ chỉ cấm đồng theo hình chữ nhật tọa độ ban đầu, chưa biến phần hướng dẫn “4 mm clearance” của footprint nRF thành quy tắc đầy đủ. Bản 50 mm đã sửa cả vị trí lẫn vùng cấm thực và kiểm tra độc lập hình học đồng.

## Mở dự án và kết quả kiểm tra

Mở `watch_clock.kicad_pro` trong thư mục này bằng KiCad 10. Các thư viện footprint/symbol/model đi kèm, dùng `${KIPRJMOD}`. Schematic gốc ở thư mục cha không bị ghi đè; bản chụp đầu vào nằm trong `source_original`.

| Kiểm tra | Kết quả |
|---|---:|
| DRC KiCad 10.0.3 sau refill zones | **0 violations** |
| Kết nối chưa đi dây | **0** |
| Sai lệch PCB–schematic | **0** |
| DRC exclusions | **Không có** |
| ERC đầu vào / bàn giao | **Giữ nguyên 24 errors + 13 warnings** |
| Footprint | 56 |
| Via tín hiệu SPI SD / via EPAD U3 | 4 / 4 |
| Via vô tình có lỗ giao land SMD | **0** |
| Via-in-pad chủ ý cần fill/cap | **6** |

Xem `reports/final_drc.rpt`, `final_drc.json`, `board_audit.json`, `electrical_comparison.json`. Các nhóm kiểm tra đang bỏ qua được liệt kê trong DRC JSON, giữ từ thiết lập dự án: thiếu courtyard, đầu track không ở tâm via, tuning profile, bộ lọc footprint và loại footprint. Không dùng DRC exclusions để che lỗi layout. Các lỗi ERC sẵn có vẫn cần đánh giá ở cấp sơ đồ trước khi chạy sản phẩm; DRC sạch không chứng minh mạch điện gốc hoạt động đúng.

Audit so sánh mọi tên net và kết nối pin ban đầu: giữ nguyên toàn bộ, chỉ thêm **SW2.MP → GND** cho vỏ kim loại. BATT_3.7 vẫn là alias thuộc B+ theo netlist gốc; giữ cả tên `/SWCKL`. ERC có thể chọn một trong hai đoạn bus MCU cùng nút khi báo lỗi; audit đã đối chiếu hình học/UUID bus và nhãn MCU trước khi chuẩn hóa lựa chọn này, cũng như cảnh báo alias nguồn. Chạy lại audit bằng Python có module `pcbnew`: `python verify_delivery.py <thư_mục_bàn_giao>`.

## Anten, pin và cơ khí

U4 có thân khoảng **X6–18 / Y34,1–49,9**. Phần anten nằm ở đầu trên, bắt đầu Y45,84. Vùng cấm thật `U4_ANTENNA_BOTH_LAYERS` là **X2–22 / Y45,84–53,9**, tạo khoảng hở 4 mm hai bên và phía đầu anten; phần vượt Y50 nằm ngoài bo. Cấm track, via, pad, đồng zone và linh kiện khác trên **cả hai mặt**, chỉ ngoại lệ chính U4. Hình vẽ hướng dẫn trên Dwgs.User vẫn được giữ. Kiểm tra độc lập giao hình học của track/via/pad và diện tích đồng zone đã xác nhận vùng này sạch.

Bottom dưới thân thực U4, U1 và đường RF chỉ có GND. Vùng pin Bottom **X17–35,5 / Y12,5–35** giữ trống linh kiện cao và chân xuyên lỗ; vẫn có dây phủ mask/via tented. Không mở rộng vùng pin theo kích thước bo mới khi chưa có kích thước pin thực.

Hai lỗ NPTH Ø2,1 mm giữ đúng **(3,3; 2,4)** và **(33,9; 37,4)**, vùng cấm đầu vít bán kính 2,3 mm ở cả hai mặt. Vì bo lớn hơn, H2 hiện nằm phía trong bo; vỏ phải theo các tọa độ này. Buzzer Ø9 mm vẫn xuyên lỗ, tâm thân **(6,5; 22)**, hở thân U4 khoảng **7,6 mm**, đã bỏ tình trạng sát 0,25 mm của bản cũ.

## Luật và routing

Trace/clearance thường 0,15 mm; +3.3V 0,4 mm; `/VCC`, B+, B− và nhánh common-drain Q2 0,5 mm. Nguồn 3V3 chia nhánh hình sao tại **(40; 27)** tới MCU, BMI270, GPS, OLED, SD và buzzer. GND track 0,5 mm cùng đổ đồng hai mặt, loại bỏ đảo đồng không nối. **Ba đoạn thoát chân GND U1 là ngoại lệ:** hai đoạn rộng 0,25 mm dài 0,510/0,500 mm và một đoạn rộng 0,4 mm dài 0,400 mm; đây là các chân IC dòng thấp, không phải đường hồi sạc. Không dùng trace 0,127 mm. SW2/CE rộng 0,2 mm.

Via đều drill 0,30 / đồng 0,65 mm; hole–hole ≥0,30 mm; đồng–biên ≥0,30 mm; đồng–NPTH ≥0,25 mm. Khoảng hở mép lỗ via–via đo thêm nhỏ nhất khoảng 0,502 mm. Slot USB plated có bề nhỏ 0,60 mm; không có slot NPTH. Mask bridge ≥0,10 mm; silk cao ≥0,8 mm, nét ≥0,15 mm, cách pad ≥0,15 mm, không chồng nhau.

GND được bổ sung 149 via khâu trên lưới mục tiêu 3,5 mm, thêm một via nối vùng GND SD; các via chức năng tính riêng. Có 26 ô lưới không đặt được do vùng cấm, linh kiện hoặc đường dây, vì vậy khoảng cách khâu không đều tuyệt đối. Tọa độ và các ô bỏ qua nằm trong `reports/stitch_density.json`. SPI được gom phía trái, qua đúng 4 via rồi đi Bottom tới SD; UART GPS đi phía phải để tách khỏi bó SPI. Tụ bypass giữ cùng mặt với IC tương ứng. Kiểm tra riêng khi vô hiệu hóa kết nối nội bộ shield J1 vẫn có **0 dây chưa nối**: GND không còn phụ thuộc vào vỏ USB để nối hai vùng đồng.

## Vị trí thực và các thỏa hiệp

Tọa độ mm, gốc dưới-trái, nhìn từ Top cho cả hai mặt. Origin footprint không nhất thiết là tâm thân. **CSV `assembly/placement_top_coordinates.csv` liệt kê toàn bộ 56 footprint, mọi R/C và góc xoay thực**, là bảng chi tiết cho mọi dịch chuyển.

| Cụm | Vị trí thực | Thay đổi so với mặt bằng ban đầu |
|---|---|---|
| U4 | Top, origin (12; 42) | Dịch lên và sang phải, anten sát mép trên; mở đủ vùng hở 4 mm. |
| buzzer1 / Q1 / R3 / D1 | Top, tâm buzzer (6,5; 22); Q1 (15; 24), R3 (18; 24), D1 (13; 20) | Buzzer dịch lên 6,5 mm. Nhóm driver giãn sang phải để tránh THT/SD. |
| U1 | Top, tâm (27; 34) | Dịch khỏi (22; 21), nằm phía trên vùng pin. |
| U5 / J4 | Top, (40,2; 14,5) / (48,6; 11,2) | Cụm GPS chuyển sang mép phải bo lớn; J4 sát chân ANT. |
| J1 USB-C | Top, (25; 3,4) | Giữa mép dưới, miệng nhô khỏi outline. Cần đổi cửa USB trên vỏ. |
| J3 OLED | Top, (38; 43), 90° | Chuyển hẳn từ vùng dưới lên trên-phải, cần đổi chiều dài/hướng kết nối màn hình. |
| J2 | Top, tâm (24,5; 42) | Bỏ header, 4 pad Ø1 pitch 1,5 mm, trong 10 mm quanh nhóm SWD của U4. |
| SW2 / SW1 | Top, (47,7; 31) / (48,7; 24), đều 90° | Tác động qua cạnh phải; RESET cao hơn khoảng Y17–21 ban đầu. |
| J7 microSD | Bottom, (6,6; 11,9), 90° | Mở về trái; thân X0,875–13,575 / Y5,475–18,275, vượt hộp X12 ban đầu. Không đụng chân buzzer. |
| J5 B+ / J6 B− | Bottom, (15,3; 21,5) / (15,3; 24,5) | Hai pad hàn Ø2 mm. J6 cao hơn giới hạn Y23,5 ban đầu. |
| U3 | Bottom, (25; 9,6) | Hết nằm dưới thân USB; có 4 via EPAD GND. Mép thân trên Y12,05 cách vùng pin 0,45 mm. |
| U2 / U6 / Q2 | Bottom, (37; 2,6) / (33; 7,2) / (38,1; 6,6) | U2/Q2 vượt dải X35,5 cũ để tăng khoảng đi nguồn. |

Các dịch chuyển và thay đổi bổ sung:

1. **RESET SW1 đổi từ footprint C&K PTS636 sang Omron B3U-3000P** để đáp ứng nút nhấn ngang cạnh phải. Đây là nút momentary SPST-NO; pin 1 GND, pin 2 NRESET, giữ nguyên chức năng/net. Khi mua linh kiện dùng đúng B3U-3000P. [Datasheet Omron](https://omronfs.omron.com/en_US/ecb/products/pdf/en-b3u.pdf).
2. **SW2 dùng đúng MSK-12C01-07** theo [bản vẽ SWITECH](https://www.switech.net/msk-c--mini-small-smt--pins--ways-metal-slide-switch-for-electronics-429.html), bản chụp trong `reports`: thân 6,2 × 2,8 × 1,4 mm; pin 2 common; khoảng chân 1–2 là 3 mm, 2–3 là 1,5 mm; hai lỗ định vị Ø0,9 mm cách 3 mm; land vỏ rộng 1 mm, mép trong cách 6,3 mm. Bổ sung MP nối GND, giữ nguyên 3 chân tín hiệu.
3. **J2 nguyên bản không có RESET**. Từ trên xuống là GND, `/SWCKL`, `/SWDIO`, +3.3V. RESET vẫn ở U4 pin 18/SW1/C1; không đổi một pad debug sang RESET vì sẽ thay kết nối schematic.
4. **Các linh kiện vốn muốn ở Bottom chuyển lên Top:** R5/R6 CC tại (32; 7)/(18; 3,5); R8/R9 tại (14,5; 6)/(14,5; 8,5); C14/C15 tại (3,4; 11,5)/(6,8; 11,5); R15–R18 ở Y29, X4,3/6,2/8,1/10. Các pull-up SD nằm dưới U4, không nằm trong anten. D2/D3 tại (17,5; 6)/(17,5; 8,5), bên trái USB. C15 giữ nguyên 10 µF.
5. **Nhóm bypass và pull-up dịch cùng IC:** C7/C8/C9 ở X21,5, Y33,5/36/39; C3/C5 tại (25; 31)/(30; 31); R1/R2 tại (33; 31)/(33; 33,5); C10/C11 tại (32,1; 11,2)/(32,1; 13,2). Khoảng cách bypass không tối thiểu tuyệt đối vì hành lang dây/ground-only; toàn bộ giá trị và net giữ nguyên. Vị trí R/C Bottom còn lại nằm trong CSV, một số vượt dải X35,5 cũ (C6, R7, R14).
6. **GND có ba đoạn IC hẹp và 26 ô không khâu được**, chi tiết ở phần routing. Footprint custom kế thừa điều chỉnh courtyard theo thân ở buzzer/U4/R15–R18; không coi courtyard hoặc model tham chiếu là chứng nhận dung sai linh kiện mua thực.
7. **6 via-in-pad cần quy trình gia công riêng:** 4 via U3 EPAD và 2 via USB VBUS. Đã bỏ các via giao pad không cần thiết ở IC/R/C/LED khác. Không thể chỉ tenting các lỗ đang nằm trong cửa sổ mask của pad; yêu cầu resin fill + copper cap (VIPPO), xem [PCBWay](https://www.pcbway.com/pcb_prototype/PCB_Via_in_Pad.html). Danh sách chính xác trong `pcbway/via_in_pad_locations.csv`. Đây là yêu cầu có thể làm tăng chi phí.
8. **RF chưa được chứng nhận 50 Ω:** đoạn U5 pin 11 → J4 pin 1 dài 2,125 mm giữa tâm pad, có phần rộng danh nghĩa 1,8 mm, launch 0,5 mm và taper ngắn. Bottom là GND, GND Top lùi 1 mm. Không thể giữ 1,8 mm trên toàn đoạn giữa hai land nhỏ. PCBWay cần xác nhận Dk/stackup/chiều dày mask và bề rộng/tolerance cho 50 Ω; DRC không đo được trở kháng.

## Tệp sản xuất và ảnh 3D

`watch_clock_PCBWay.zip` chứa 7 Gerber, job, drill PTH/NPTH, ghi chú tiếng Anh và CSV 6 via VIPPO. `pcbway/` có thêm bản đồ/báo cáo khoan. Kích thước job đã sửa về 50 × 50 mm danh nghĩa, không cộng độ dày nét Edge.Cuts. Chưa chọn surface finish và chưa đặt đơn PCBWay. Nhà máy cần phản hồi về **6 via VIPPO và RF 50 Ω theo stackup thực** trước khi sản xuất có kiểm soát trở kháng.

`assembly/watch_clock_positions.csv` là tọa độ KiCad xuất trực tiếp; file `placement_top_coordinates.csv` dùng quy ước Top của người dùng. Khi lắp ráp cần xác nhận quy ước góc xoay với nhà máy và BOM linh kiện mua thực.

`renders/watch_clock_top.png` và `watch_clock_bottom.png` là ảnh hai mặt của chính bản bàn giao. U4/buzzer/SW2 dùng khối bao tham chiếu, U3 là SOIC8 tổng quát; các loại model được ghi trong `reports/models_3d.json`. Chưa có model pin/OLED/vỏ thực để xác nhận va chạm khi lắp hoàn chỉnh hoặc thao tác rút thẻ. File `SHA256SUMS.txt` dùng kiểm tra tính toàn vẹn toàn bộ bộ bàn giao.
