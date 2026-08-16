---
date: 2026-08-11
session: thumbnail-upload-root-cause-fix
---

# Journal: 2026-08-11 — Sửa triệt để lỗi upload thumbnail khi sửa video cũ

## Context

Luồng tái hiện: mở video đã render, chọn sửa/render lại, thay thumbnail và nhận `500 Internal Server Error`. Chẩn đoán cũ cho rằng `slug_preview` rỗng, tạo URL `/api/pipeline//upload-card/thumbnail`, nhưng bằng chứng thực tế không khớp: slug rỗng cho 404/405, còn request lỗi 500 vẫn ghi được file thumbnail xuống đĩa.

## What Happened

- Backend đang chạy là tiến trình cũ (PID 41516), khởi động trước các lần sửa source. Request upload thật đã gửi đủ bytes, ghi file thành công rồi mới trả 500; frontend mới và backend stale chạy lệch phiên bản khiến lỗi lặp lại dù code đã được sửa.
- Khi resume video cũ, frontend gán slug chuẩn từ thư viện rồi `applyScriptMetadata()` lại suy diễn slug từ `topic_a/topic_b` và ghi đè. Vì slug mới vẫn không rỗng, cơ chế “khôi phục khi rỗng” không phát hiện được; thumbnail, scene, Flowkit và render lại đều có thể trỏ sai project.
- Frontend được đổi sang resolver ưu tiên canonical edit slug, đồng bộ state/DOM và encode URL. `wizardEpoch` chặn callback async từ phiên cũ; reset trạng thái/nút khi mở wizard mới; Flowkit polling giữ job ID cục bộ để tránh race và không xóa job mới.
- Backend áp dụng chuỗi `validate → stage → decode/normalize PNG → brand → atomic replace`: giới hạn MIME/kích thước/pixel, khóa chung với render theo slug, retry lỗi sharing violation trên Windows và ánh xạ lỗi rõ ràng (409/413/415/422/500/507). Ảnh cũ chỉ bị thay sau khi toàn bộ bước xử lý thành công.
- Backend live đã được restart bằng source mới, PID 59304.

## Reflection

Sửa riêng việc sinh slug không thể giải quyết lỗi vì bỏ qua hai tín hiệu quan trọng: response 500 xuất hiện sau khi file đã được ghi, và tiến trình server chưa hề reload code backend. Phòng vệ đúng cần giữ định danh canonical xuyên suốt phiên sửa, cô lập callback async, đồng thời bảo đảm upload backend có tính giao dịch để lỗi giữa chừng không phá tài sản đang dùng.

## Decisions Made

| Decision | Rationale | Impact |
|----------|-----------|--------|
| Canonical slug là nguồn sự thật khi sửa video | Topic chỉ là metadata, không phải định danh ổn định | Mọi upload/generate/render tiếp tục ghi đúng project cũ |
| Dùng epoch và ID cục bộ cho tác vụ async | Callback cũ có thể hoàn tất sau khi người dùng đổi wizard/job | Ngăn UI và state của phiên mới bị ghi đè |
| Stage và atomic replace dưới lock | Không được ghi đè ảnh tốt trước khi validate/brand hoàn tất | Upload lỗi giữ nguyên thumbnail cũ; tránh race với render |
| Kiểm tra cả tiến trình runtime khi debug | Source trên đĩa không chứng minh server đang chạy source đó | Loại bỏ lỗi lệch phiên bản sau deploy/sửa nóng |

## Verification

- 36 test regression/integration đều pass.
- API live: ảnh hợp lệ trả 200; ảnh sai trả 422 và hash/file cũ được giữ nguyên.
- Chrome E2E: resume video có canonical slug khác slug suy diễn, upload vẫn gọi đúng canonical URL và preview cập nhật thành công.
- Tiến trình test và dữ liệu tạm đã được dọn sau kiểm tra.

## Next Steps

- Khi sửa backend, bắt buộc restart tiến trình và kiểm tra start time/PID trước khi xác nhận hoàn tất.
- Giữ test canonical edit slug, rollback ảnh cũ và Chrome E2E trong bộ regression cho các thay đổi upload/render sau này.
