---
date: 2026-08-10
session: flowkit-prompts-render-fixes
status: implemented-and-unit-verified
---

# Journal: 2026-08-10 — Sửa Flowkit, prompt và pipeline render

## Bối cảnh

Phiên sửa lỗi tập trung vào ba biểu hiện: web không kết nối được Flowkit Agent ở cổng 8100, các prompt ảnh bị thiếu hoặc rỗng sau khi AI tạo kịch bản, và pipeline render có thể dùng ảnh hoặc tệp video không đúng trạng thái hiện tại.

## Điều đã xảy ra

- Launcher được bổ sung kiểm tra `/health`, phát hiện cổng 8100 bị chiếm, khởi động `agent.main` từ `FLOWKIT_HOME`, chờ tối đa 15 giây và ghi log riêng. API Flowkit chuyển lỗi kết nối hoặc timeout thành phản hồi 503 có hướng dẫn kiểm tra.
- Hợp đồng dữ liệu AI, API video và giao diện được đồng bộ cho `thumbnail_prompt`, `cta_prompt`, `left_prompt`, `right_prompt`; dữ liệu cũ `card_left` và `card_right` vẫn được đọc qua alias. Tab Kịch bản có trường nhập prompt trái/phải và đồng bộ với trường prompt ở bước tạo ảnh.
- Pipeline thêm bước kiểm tra asset trước render, chuẩn hóa nội dung ảnh mang đuôi `.png` thành PNG thật và yêu cầu đủ ảnh card/avatar cần dùng.
- HTML render tạo sẵn các lớp ảnh phân cảnh/avatar trong DOM rồi điều khiển opacity bằng timeline, thay vì đổi `src` trong lúc ghi hình.
- Việc chọn video đầu ra dựa trên snapshot trước/sau lệnh render, lưu chính xác tên MP4 vào metadata, sau đó dùng đúng đường dẫn đó cho API thư viện và thumbnail.
- Dòng nội dung sau khi bỏ Hook/CTA giữ `source_id`, nên mỗi scene tiếp tục tham chiếu đúng ảnh gốc. GSAP được pin và sao chép vào project để composition không phụ thuộc CDN lúc render.

## Quyết định kỹ thuật

| Quyết định | Lý do | Tác động |
|---|---|---|
| Launcher vừa kiểm tra health vừa kiểm tra cổng | Tránh khởi động trùng agent hoặc che khuất xung đột cổng | Lỗi khởi động có log và thông báo rõ hơn |
| Dùng whitelist bốn trường prompt và hỗ trợ alias legacy | Giữ hợp đồng API rõ ràng mà không làm mất dữ liệu cũ | Frontend, persistence và Flowkit nhận cùng một bộ prompt |
| Kiểm tra và chuẩn hóa asset trước HyperFrames | Chặn file thiếu/sai định dạng trước khi render | Pipeline thất bại sớm với lỗi có thể xử lý |
| Dùng lớp ảnh tĩnh, timeline chỉ đổi opacity | Giảm phụ thuộc vào thời điểm tải ảnh khi chụp frame | Không còn thay đổi `img.src` động trong timeline |
| Chọn render output theo thay đổi của filesystem | Tránh vô tình lấy video cũ chỉ vì tên file sắp xếp sau | Thumbnail và kết quả trả về bám theo render vừa chạy |

## Xác minh

- Đã chạy 28 bài kiểm thử trong `test_flowkit_launcher.py`, `test_prompt_contract.py` và `test_pipeline_render.py`; cả 28 đều đạt.
- Kiểm thử bao phủ ánh xạ lỗi Flowkit, cấu hình launcher, hợp đồng prompt và alias legacy, chuẩn hóa asset, HTML không đổi `src` động, persistence metadata và chọn đúng render output mới.
- Chưa thực hiện một lượt render E2E đầy đủ với Flowkit Agent, trình duyệt và HyperFrames thật.

## Rủi ro còn lại/Bước tiếp theo

- Chạy smoke test trên máy đích để xác nhận đường dẫn Flowkit thực tế, Python runtime, extension trình duyệt và quyền ghi log.
- Tạo một video ngắn bằng bộ asset thật để xác nhận hình xuất hiện ở mọi phân cảnh và thumbnail lấy đúng video mới.
- Nếu asset đầu vào có kích thước hoặc profile màu bất thường, kiểm tra thêm chất lượng sau bước chuyển mã PNG, không chỉ định dạng file.
