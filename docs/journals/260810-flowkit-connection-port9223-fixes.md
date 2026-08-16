---
date: 2026-08-10
session: flowkit-connection-port9223-fixes
status: implemented-and-verified-live
---

# Journal: 2026-08-10 — Khắc phục lỗi kết nối Flowkit Agent & Lỗi không tự động tải/hiển thị ảnh về Webapp

## Bối cảnh
1. Chrome Extension báo lỗi kết nối `ws://127.0.0.1:9222/` (`403 Forbidden` / `net::ERR_CONNECTION_REFUSED`) và xuất hiện lỗi cú pháp `Uncaught SyntaxError: Identifier 'SITE_KEY' has already been declared`.
2. Khi sửa code chuyển sang cổng 9223, nút ON/OFF trên Extension bị trôi về OFF do tiến trình `python.exe` cũ ngầm giữ cổng 8100.
3. Khi Flowkit tạo xong 7/7 ảnh thành công trên Google Flow, Webapp không tự động tải về và không hiển thị ảnh lên giao diện.

## Nguyên nhân gốc rễ (Root Cause)
1. **Xung đột Cổng 9222**: Cổng `9222` bị chiếm bởi `chrome.exe --remote-debugging-port=9222`.
2. **Nút ON/OFF trôi về OFF**: Tiến trình `python.exe` cũ (PID `50284`) làm `Start_App.bat` bỏ qua khởi tạo Agent mới ở cổng `9223`.
3. **Ảnh không tự tải & hiển thị**:
   - `pollFlowkitStatus()` chỉ chạy đúng 1 lần duy nhất lúc vừa bấm nút (`0/7 completed`) rồi thoát ngay, không có vòng lặp `setInterval` để chờ Flowkit xong (1 phút sau) để gọi `/flowkit/download-images`.
   - Tìm sai tên file `left.png` & `right.png` (bị 404), tên file thực tế là `card-left.png` và `card-right.png`.
   - Dùng sai style `backgroundImage` thay vì hàm DOM `showImageInBox`.

## Giải pháp & Khắc phục
1. **Đổi cổng WebSocket sang `9223`**: Áp dụng nhất quán trên 13 vị trí mã nguồn và tài liệu (`config.py`, `background.js`, `translations.ts`, `README.md`, `PLAN.md`).
2. **Script Idempotency**: Bọc IIFE + guard `window.__FLOWKIT_INJECTED__` cho `injected.js` và `window.__FLOWKIT_CONTENT_INJECTED__` cho `content.js`.
3. **Fail-Fast WebSocket Server & Kill PID cũ**: Giải phóng PID `50284`, đưa `start_ws_server()` vào `lifespan` FastAPI.
4. **Vòng lặp Polling 3s & Chuẩn hóa Image Display (`static/index.html`)**:
   - `pollFlowkitStatus()` chạy lặp `setInterval` 3s tự động cho đến khi tạo xong đủ ảnh, tự gọi `/flowkit/download-images`.
   - Chuẩn hóa map file (`thumbnail.png`, `card-left.png`, `card-right.png`, `cta.png`, `scene-N.png`) và gọi `showImageInBox`.
5. **Nâng cấp API `/flowkit/download-images` (`api/flowkit.py`)**: Tự tìm `video_id` mới nhất của `video_slug` nếu không truyền.
6. **Bổ sung nút "⬇ Đồng Bộ Ảnh Flowkit" thủ công**: Cho phép bấm đồng bộ bộ ảnh đã tạo bất kỳ lúc nào trên Bước 3.

## Xác minh
- Unit Tests Webapp: 28/28 Pass.
- Unit Tests Flowkit: 6/6 Pass.
- Kiểm tra thực tế: `/health` báo `ws_listening: true`, `extension_connected: true`, active connections = 1.
