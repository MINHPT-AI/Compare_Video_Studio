---
date: 2026-08-16
session: logical-delete-library-pagination
---

# Journal: 2026-08-16 — Logical delete and library pagination

## Context

Xóa video cần phản hồi nhanh nhưng vẫn phải ngăn video đã xóa xuất hiện lại, được phục vụ qua media, hoặc bị tác vụ nền tiếp tục sử dụng. Thư viện video đồng thời cần tải theo trang và cung cấp đủ thao tác trên từng card khi số lượng video tăng.

## What Happened

- Delete chuyển sang logical-delete: tạo tombstone, trả HTTP `202`, rồi reaper dọn dữ liệu vật lý ở nền.
- Tombstone tồn tại qua restart; reaper tiếp tục xử lý sau khi ứng dụng khởi động lại.
- Video đã tombstone bị loại khỏi API thư viện và bị từ chối ở media endpoint.
- Schedule và batch paths kiểm tra tombstone để không tiếp tục thao tác trên video đang chờ xóa.
- Trash ownership dùng UUID chính xác; reaper chỉ xóa entry thuộc đúng deletion job, không nhận diện bằng prefix hoặc tên gần giống.
- Endpoint thư viện hỗ trợ pagination, sắp newest-created trước và trả metadata trang ổn định.
- Mỗi video card hiển thị bốn action; giao diện có điều hướng trang bằng số và làm mới đúng trang sau thao tác.

## Reflection

Logical delete tách “biến mất khỏi hệ thống” khỏi “xóa filesystem hoàn tất”. Tombstone là nguồn sự thật trong khoảng chuyển tiếp; mọi reader và worker phải cùng tôn trọng nó. UUID ownership thu hẹp quyền của reaper, tránh một cleanup job xóa nhầm trash của job khác.

## Decisions Made

| Decision | Rationale | Impact |
|---|---|---|
| Tombstone trước, HTTP `202`, reaper sau | Xóa logic có thể hoàn tất ngay dù filesystem đang bận | UI phản hồi nhanh, cleanup vẫn retry được |
| Persist tombstone qua restart | Không làm video “sống lại” sau crash/restart | Trạng thái xóa nhất quán |
| Chặn media, schedule và batch theo tombstone | Đóng mọi đường truy cập/tác vụ phụ | Không phục vụ hoặc xử lý video đã xóa logic |
| Trash ownership bằng exact UUID | Giới hạn chính xác phạm vi cleanup | Reaper không xóa nhầm dữ liệu |
| Newest-created pagination và numeric controls | Thư viện lớn vẫn tải/điều hướng rõ ràng | Giảm payload, giữ video mới ở đầu |
| Bốn action trên từng card | Tập trung thao tác theo video | Giảm số bước điều hướng |

## Verification

- Targeted logical-delete/library tests: `41 passed`.
- Full test suite: `144 passed`.

## Residual Risks

- Lock hiện chỉ có hiệu lực trong một Python process; triển khai multi-worker cần interprocess lock hoặc ràng buộc single-worker.
- Offset pagination có thể dịch chuyển item giữa các trang nếu video được tạo/xóa đồng thời; cursor pagination là hướng nâng cấp khi tải lớn hoặc concurrency cao.

## Next Steps

- Theo dõi tombstone tồn lâu và lỗi reaper trong production logs.
- Cân nhắc cursor pagination nếu offset drift trở thành vấn đề thực tế.

