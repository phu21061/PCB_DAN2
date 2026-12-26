# Hướng dẫn cho AI: xây app Android theo dõi tập luyện & cảnh báo té ngã

> Bạn (AI coding agent) đọc toàn bộ file này trước khi viết code. Đây là nguồn yêu cầu chính của dự án.

## 0. Vai trò và quy tắc

Bạn xây **app Android** (không build iOS, không làm web) kết nối với thiết bị đeo qua BLE, đồng bộ Firebase và hiển thị dashboard trong app.

**Luôn làm**
- Trả lời và giải thích bằng tiếng Việt; tên biến, hàm, file bằng tiếng Anh.
- Làm tuần tự theo mục 9, mỗi lần một task. Xong task thì chạy `flutter analyze` và `flutter test`, rồi báo cáo.
- Kiểm tra phiên bản thư viện, quyền và giới hạn Android hiện hành trong tài liệu chính thức trước khi dùng.
- Nói rõ phần nào đã test trên máy thật, phần nào chỉ test giả lập, phần nào chưa test.

**Không được**
- Không tự đổi stack, giao thức BLE hay cấu trúc dữ liệu khi chưa hỏi.
- Không commit khóa bí mật, service account, keystore.
- Không ghi từng điểm GPS thành một document Firestore.
- Không gọi điện hay gửi SMS thật khi test. Dùng chế độ giả lập (`DRY_RUN=true`, mặc định bật ở bản debug).
- Không báo "đã gửi cảnh báo" khi chưa có xác nhận gửi thành công.

**Phải hỏi người dùng trước khi**
- Viết parser BLE: firmware edge đã có cơ bản, hãy xin UUID và định dạng gói thật. Chỉ dùng mục 4 nếu firmware chưa định nghĩa.
- Kết nối project Firebase: xin `google-services.json` hoặc cách cấu hình; không tự tạo project.
- Bật tính năng tốn phí (Cloud Functions và Firestore TTL cần gói Blaze).
- Chốt tham số ở mục 8.

## 1. Bối cảnh hệ thống

| Khối | Thành phần | Trạng thái |
|---|---|---|
| Edge | `watch_clock`: nRF54L15 (ME54BS12), BMI270, GP-02 GPS; suy luận AI (ngã, bước) | Đã có cơ bản |
| App | Android | **Việc của bạn** |
| Cloud | Firebase | Dùng dịch vụ có sẵn, chỉ viết model, rules, functions |

Luồng: `Edge → BLE → Foreground service → DB local → Firebase` và `Firebase → app` (cấu hình, người thân, lịch sử).

## 2. Stack cố định

| Việc | Công nghệ |
|---|---|
| App | Flutter/Dart, `minSdk 29` (Android 10) |
| State | Riverpod |
| BLE | flutter_blue_plus |
| Chạy nền | flutter_foreground_task |
| DB local | Drift (SQLite) |
| Cloud | Firebase Auth, Firestore, FCM, Cloud Functions, Remote Config, App Check, Crashlytics |
| Bản đồ | flutter_map (tuân thủ điều khoản của máy chủ tile) |
| Biểu đồ | fl_chart |
| Gọi/SMS | Kotlin qua Platform Channel |

## 3. Kiến trúc

- **Service isolate** (foreground service) sở hữu: kết nối BLE, parse gói, ghi Drift, logic té ngã, đồng bộ.
- **UI isolate** chỉ đọc DB và gửi lệnh cho service. Đóng màn hình không làm mất kết nối.
- **Task đầu tiên là thử nghiệm kỹ thuật:** chứng minh BLE + Drift + gọi Platform Channel chạy được trong service isolate khi tắt màn hình. Nếu không đạt, báo người dùng và đề xuất chuyển phần BLE/cảnh báo sang service Kotlin.

```
lib/
  core/{ble,background,storage,sync,alerts,config}/
  features/{auth,pairing,session,dashboard,route,stats,alerts_history,settings}/
  shared/
android/app/src/main/kotlin/   # gọi điện, SMS, màn hình cảnh báo
functions/                     # aggregate, notify
firestore.rules
firestore.indexes.json
```

## 4. Giao thức BLE đề xuất (chỉ dùng nếu firmware chưa có)

Little-endian. App yêu cầu MTU 247. Edge gửi bằng GATT notify.

**Header (11 byte):** `type u8 | boot_id u16 | seq u32 | ts u32 (Unix giây)`

| type | Tên | Payload sau header |
|---|---|---|
| `0x01` | AI_RESULT | `label u8` (0 bình thường, 1 ngã, 2 đi bộ, 3 chạy) · `confidence u8` (0–100) · `steps_delta u16` |
| `0x02` | GPS_FIX | `lat i32` (×1e7) · `lon i32` (×1e7) · `speed u16` (cm/s) · `hdop u16` (×100). Chỉ gửi khi fix hợp lệ |
| `0x03` | HEARTBEAT | `battery u8` (%) · `buffered u16` |

**Characteristic điều khiển (app → edge):** `TIME_SYNC` (gửi Unix time ngay khi kết nối), `ACK(boot_id, seq)`, `RESEND_FROM(boot_id, seq)`.

Quy tắc: khóa chống trùng là `device_id + boot_id + seq`. Chỉ `ACK` sau khi đã ghi vào DB. Gói sai độ dài hoặc lạ thì ghi log và bỏ qua, không crash.

## 5. Dữ liệu

**Local (Drift)**
```
samples(device_id, boot_id, seq, ts, type, payload, synced)  -- PK: device_id, boot_id, seq
sessions(id, device_id, start, end, activity, steps, distance_m, kcal, synced)
alerts(id, ts, lat, lon, location_ts, state, sms_state, call_state, synced)
daily_cache(date, steps, kcal, distance_m, active_min)
```

**Firestore**
```
users/{uid}                      { weight_kg, height_cm, emergency_number }
users/{uid}/contacts/{id}        { name, phone, fcm_token? }
devices/{deviceId}               { owner_uid, last_seen, battery }
devices/{deviceId}/sessions/{id} { start, end, activity, steps, distance_m, kcal }
  .../route_chunks/{n}           { t0, t1, pts[≤100] }
devices/{deviceId}/alerts/{id}   { ts, lat, lon, state }
daily_stats/{uid}_{yyyy-mm-dd}   { uid, steps, kcal, distance_m, active_min }
```

- ID document phải xác định được từ dữ liệu, để gửi lại không tạo bản trùng.
- Rules: người dùng chỉ đọc/ghi dữ liệu của mình. Viết test rules bằng Emulator.
- Cloud Function `aggregate` phải idempotent (trigger có thể chạy lại).
- `calo = MET × cân nặng (kg) × giờ`.

## 6. Chức năng và tiêu chí nghiệm thu

### 6.1 Kết nối và chạy nền
- Ghép cặp theo service UUID; lưu thiết bị đã ghép.
- Foreground service loại `connectedDevice|location`, có notification thường trực.
- Xin quyền theo từng bước, giải thích lý do: Bluetooth, vị trí, thông báo, điện thoại, SMS.
- Hướng dẫn người dùng tắt tối ưu pin (một số hãng tự tắt app nền).
- Tự kết nối lại: 1, 2, 4… tối đa 30 s.
- **Đạt khi:** tắt màn hình 2 giờ, mất BLE rồi có lại vẫn tự nối, không mất bản ghi.

### 6.2 Cảnh báo té ngã (ưu tiên an toàn cao nhất)
Trạng thái: `DETECTED → COUNTDOWN → CANCELLED | ALERTING → SENT | FAILED`

1. `label = ngã` và `confidence ≥ ngưỡng` → lưu alert vào DB ngay.
2. Toàn màn hình + rung + âm thanh, đếm ngược 15 s, nút **"Tôi ổn"** (có cả trên notification).
3. Hết giờ: lấy tọa độ mới nhất (edge; nếu cũ quá 30 s thì lấy GPS điện thoại), gửi **SMS** kèm link bản đồ và thời điểm của tọa độ, rồi **gọi** số đã thiết lập.
4. Có mạng thì đẩy Firestore; Cloud Function gửi FCM ưu tiên cao tới người thân có app.
5. Bỏ qua sự kiện ngã lặp khi đang có alert mở. Gói ngã gửi bù đã cũ thì chỉ ghi lịch sử, không gọi.

Lưu ý Android, bắt buộc kiểm tra trên máy thật:
- App nền bị hạn chế mở màn hình và cuộc gọi; kiểm tra full-screen intent và quyền "hiển thị trên ứng dụng khác".
- App thường không gọi trực tiếp được số khẩn cấp công cộng (115); số thiết lập nên là người thân.
- Google Play hạn chế quyền SMS. Cài APK nội bộ thì dùng được; muốn lên Play phải xét lại.

**Đạt khi:** hoạt động lúc khóa màn hình và lúc không có Internet (SMS + gọi); hiện cảnh báo < 2 s sau khi nhận gói.

### 6.3 Đồng bộ
- Ghi local trước, `synced=false`; chỉ đánh dấu khi server xác nhận.
- Gửi theo lô, có backoff. Dọn dữ liệu đã đồng bộ quá 7 ngày; không xóa dữ liệu chưa đồng bộ.
- **Đạt khi:** tắt mạng, ghi 1 buổi tập, bật lại: đủ dữ liệu, không trùng.

### 6.4 Dashboard trong app

| Màn hình | Nội dung |
|---|---|
| Tổng quan | Bước, calo, quãng đường hôm nay; kết nối; pin edge; số bản ghi chờ đồng bộ |
| Buổi tập | Bắt đầu/dừng, chọn đi bộ/chạy |
| Lộ trình | Polyline theo buổi; lọc điểm nhiễu |
| Thống kê | Biểu đồ ngày/tuần/tháng |
| Lịch sử cảnh báo | Thời gian, vị trí, trạng thái gửi |
| Cài đặt | Số khẩn cấp, người thân, cân nặng, chiều cao, nút **Thử cảnh báo** (không gọi thật) |

**Đạt khi:** xem được khi offline; lộ trình 2 giờ cuộn/zoom mượt.

## 7. Điểm cần tối ưu

| Ở đâu | Làm gì |
|---|---|
| `core/ble` | Chỉ scan khi mất kết nối, lọc theo service UUID |
| `core/storage` | Ghi theo transaction, có index theo `ts` và `synced` |
| `core/sync` | Gom lô, route chunk ≤ 100 điểm |
| `features/route` | Rút gọn điểm (Douglas–Peucker) trước khi vẽ |
| `features/stats` | Đọc `daily_stats` đã tổng hợp |
| Build | Chia APK theo ABI, bật R8, đo bằng `--analyze-size`; mục tiêu < 25 MB |
| Pin | Không bật GPS điện thoại liên tục |

## 8. Tham số (đề xuất, chưa chốt)

Đặt tất cả trong một file cấu hình; tham số của app có thể ghi đè bằng Remote Config và phải có giá trị mặc định khi offline.

| Tham số | Mặc định | Bên chỉnh |
|---|---|---|
| IMU | 50 Hz | Edge |
| GPS | 1 Hz khi chạy, 0.2 Hz khi đi chậm | Edge |
| Ngưỡng ngã | 85 | App |
| Đếm ngược | 15 s | App |
| Đồng bộ cloud | 60 s | App |
| Heartbeat | 30 s | Edge |

## 9. Thứ tự công việc

- [ ] T0. Hỏi người dùng các mục ở phần 0; thử nghiệm kỹ thuật ở mục 3.
- [ ] T1. Khung project, theme, điều hướng, lint.
- [ ] T2. Parser BLE + unit test + bộ giả lập gói (chạy được khi chưa có edge).
- [ ] T3. Drift + chống trùng.
- [ ] T4. Ghép cặp, kết nối, foreground service.
- [ ] T5. **Cảnh báo té ngã** (DRY_RUN), sau đó test thật khi người dùng đồng ý.
- [ ] T6. Auth, Firestore, rules, đồng bộ offline.
- [ ] T7. Cloud Functions: tổng hợp và FCM.
- [ ] T8. Dashboard và cài đặt.
- [ ] T9. Tối ưu pin, dung lượng; thử ngoài trời.

## 10. Mẫu báo cáo sau mỗi task

```
Task: T?
Đã làm:
File thay đổi:
Kết quả test (lệnh + kết quả):
Chưa test / hạn chế:
Cần người dùng quyết định:
```
