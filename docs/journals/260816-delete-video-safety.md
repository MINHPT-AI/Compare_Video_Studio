---
date: 2026-08-16
session: delete-video-safety
---

# Journal: 2026-08-16 — Delete video safety

## Context

Xóa video có thể báo thành công giả vì callback `onerror` đã nuốt lỗi. Đồng thời, lịch đăng và thư mục video có thể bị thay đổi cạnh tranh, khiến quyết định cho phép xóa dựa trên trạng thái không còn nhất quán.

## What Happened

- Callback lỗi được sửa để re-raise; thao tác xóa còn kiểm tra hậu điều kiện rằng đường dẫn video thực sự không còn tồn tại.
- Retry chỉ áp dụng cho lỗi tạm thời phù hợp và thao tác filesystem blocking được chuyển qua `asyncio.to_thread`.
- Mutation lịch dùng chung một lock; thứ tự khóa thống nhất là `schedule -> video` để tránh deadlock.
- Đọc lịch áp dụng fail-closed: schedule hỏng hoặc không đọc được sẽ chặn xóa thay vì giả định an toàn.
- Chỉ mục lịch có trạng thái `scheduled` và có `facebook_post_id` mới chặn xóa video.
- Lịch sử inactive được bảo toàn; comment scheduler cũng dùng cùng lock để không ghi đè thay đổi đồng thời.

## Reflection

Success response chỉ đáng tin khi thao tác không ném lỗi và hậu điều kiện đã được xác minh. Với dữ liệu điều phối như schedule, fail-closed và một lock contract chung quan trọng hơn việc cố tiếp tục khi trạng thái không rõ ràng.

## Decisions Made

| Decision | Rationale | Impact |
|---|---|---|
| Re-raise lỗi và kiểm tra `exists` sau xóa | Loại bỏ false-success | API phản ánh đúng trạng thái filesystem |
| Retry có chọn lọc qua worker thread | Không retry lỗi vĩnh viễn, không block event loop | Xử lý tốt hơn file lock tạm thời |
| Khóa theo thứ tự `schedule -> video` | Tránh race và deadlock | Delete/scheduler/comment mutation nhất quán |
| Fail-closed khi schedule hỏng | Không xóa khi chưa chứng minh an toàn | Bảo vệ video trước metadata lỗi |
| Chỉ active scheduled Facebook post chặn xóa | Không để lịch sử cũ khóa tài nguyên vĩnh viễn | Inactive history vẫn được giữ nguyên |

## Verification

- Targeted delete/schedule tests: `17 passed`.
- Full test suite: `134 passed`.

## Next Steps

- Theo dõi log lỗi xóa và schedule corruption trong môi trường chạy thật.
- Duy trì cùng lock order cho mọi mutation schedule/video mới.

