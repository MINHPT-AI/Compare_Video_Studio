# Quy trình nội dung SQLite, Batch Review và Fast Finalize

## Tổng quan

Hệ thống hiện tách hai loại dữ liệu:

- Nội dung kịch bản chuẩn được lưu trong SQLite tại `data/content/content.db`.
- Project video, ảnh, voice và MP4 vẫn là file trong `data/videos/{video-slug}/`.

`data/content/database.csv` không còn là nguồn dữ liệu nội dung chính. File này được giữ nguyên để migration và đối chiếu. Trong giai đoạn chuyển tiếp, danh sách Batch merge các bản SQLite với những dòng CSV chưa migrate theo ID/source key; bản SQLite luôn thắng khi trùng. API `/api/content` chỉ đọc SQLite.

## Kiến trúc module

| Module | Trách nhiệm |
|---|---|
| `api/content_schema.py` | Chuẩn hóa và kiểm tra payload kịch bản 12 dòng, metadata và 16 prompt ảnh. |
| `api/content_repository.py` | Giao dịch SQLite, tìm kiếm, phân trang, revision, hash nội dung, trạng thái `video_projects` và import CSV cũ. |
| `api/content.py` | REST API danh sách, chi tiết, tạo, cập nhật và đổi trạng thái nội dung. |
| `api/content_gen.py` | Sinh nội dung qua AI CLI, chuẩn hóa payload rồi lưu vào repository. |
| `api/batch.py` | Chuẩn bị ảnh, review gate, render các bài đã duyệt và cập nhật trạng thái. |
| `api/pipeline.py` | Tạo project video, full render, upload ảnh an toàn và Fast Finalize. |
| `api/videos.py` | Đọc metadata video, MP4 mới nhất và trạng thái cần Fast Finalize. |
| `static/index.html` | Kho Kịch Bản, Wizard, giao diện Batch review và nút cập nhật MP4 nhanh. |

Luồng dữ liệu chính:

```text
AI / CSV cũ / REST API
          ↓
 content_schema.py
          ↓
 content_repository.py → content.db
          ↓
   Wizard hoặc Batch
          ↓
 data/videos/{slug}/ → Flowkit/TTS/HyperFrames/FFmpeg
```

SQLite chạy ở chế độ WAL, dùng transaction và `busy_timeout`. `payload_json` chứa payload canonical; các cột topic, channel, status và thời gian phục vụ lọc/index nhanh.

## Vòng đời trạng thái

Nhóm trạng thái biên tập:

- `Draft`: bản nháp hoặc dữ liệu legacy chưa đủ chuẩn.
- `Needs_Review`: AI đã sinh nhưng validation còn lỗi.
- `Ready`: đủ hợp đồng nội dung để chọn trong Kho Kịch Bản.
- `Archived`: ngừng sử dụng nhưng không xóa dữ liệu.

Nhóm trạng thái Batch được lưu riêng trong bảng `video_projects`, không ghi đè trạng thái biên tập của `content_scripts`:

```text
Draft / Needs_Review / Ready
          │ prepare_images
          ▼
Awaiting_Image_Review
          │ POST /api/batch/{content_id}/approve-images
          ▼
Ready_To_Render
          │ render_ready
          ▼
Render_Done
```

`render_ready` từ chối mọi bài chưa ở `Ready_To_Render`. Việc đổi trạng thái chỉ được thực hiện với các giá trị nằm trong danh sách cho phép của repository.

## Quy trình tạo một video

1. Mở Kho Kịch Bản trong Wizard. UI gọi `GET /api/content`, có thể lọc theo `status` và `search`.
2. Chọn một bài. UI gọi `GET /api/content/{content_id}`, dùng chung hàm mapping với luồng dán JSON và AI để điền metadata, 12 dòng và prompt.
3. Kiểm tra nội dung, ảnh và cấu hình Wizard.
4. Tạo project qua Pipeline, tạo/đồng bộ ảnh Flowkit nếu cần.
5. Full render chạy avatar, TTS, tăng tốc voice, tạo HTML và HyperFrames.
6. Sau mỗi full render thành công, output mới đồng thời trở thành `master_render_filename` và `latest_render_filename` của chu kỳ hiện tại.

Kịch bản do Content Gen tạo được lưu trực tiếp vào SQLite với trạng thái `Ready` nếu hợp lệ, ngược lại là `Needs_Review`.

## Quy trình Batch có review ảnh

Trang Batch vẫn gọi route tên cũ `GET /api/batch/csv-rows`; backend route này merge SQLite với các dòng CSV chưa migrate để cutover một phần không làm biến mất dữ liệu.

### Giai đoạn 1: Chuẩn bị ảnh

Client mở WebSocket `/api/batch/ws` với `mode: "prepare_images"`.

Backend thực hiện:

1. Đọc payload canonical từ repository.
2. Tạo project, thư mục asset, `meta.json` và `lines.json`.
3. Sao chép asset legacy nếu có; gọi và tải ảnh Flowkit khi bộ ảnh chưa đầy đủ.
4. Kiểm tra đúng 12 dòng với ID duy nhất `1..12`.
5. Kiểm tra 16 file ảnh đọc được: Thumbnail, CTA, Card trái, Card phải và Scene 1..12.
6. Dừng trước npm, avatar, TTS, HTML và HyperFrames.
7. Đổi trạng thái thành `Awaiting_Image_Review` và phát event `batch_review_ready`.

Nếu thiếu hoặc hỏng một ảnh, bài không được chuyển sang trạng thái chờ duyệt.

### Giai đoạn 2: Duyệt và render

1. Nút “Duyệt ảnh” mở project đã chuẩn bị ở Bước 3 của Wizard.
2. Người vận hành có thể thay Thumbnail/CTA hoặc ảnh khác.
3. Nút “Duyệt” gọi `POST /api/batch/{content_id}/approve-images`.
4. Backend kiểm tra lại project, `meta.json`, `lines.json`, rồi lưu SHA-256 của toàn bộ 16 ảnh trong cùng transaction khi đặt `Ready_To_Render`.
5. Trước khi render, backend kiểm tra lại revision/hash nội dung và hash của cả 16 ảnh. Mọi thay đổi sau duyệt đều buộc duyệt lại.
6. WebSocket với `mode: "render_ready"` chỉ nhận bài đã duyệt, tái sử dụng asset hiện có rồi mới chạy các bước render tốn thời gian.
7. Thành công đặt trạng thái `Render_Done`.

Mode `legacy` vẫn được giữ trong backend để tương thích client cũ, nhưng giao diện hiện dùng quy trình hai giai đoạn trên.

## Fast Finalize Thumbnail/CTA

Upload thành công `thumbnail.png` hoặc `cta.png` sẽ:

- Tính SHA-256 của asset sau xử lý.
- Tăng revision tương ứng trong `meta.json`.
- Đặt `needs_fast_finalize: true` nếu project đã có MP4.
- Trả cờ `needs_fast_finalize` cho frontend.

Nút “Cập nhật MP4 nhanh” gọi:

```http
POST /api/pipeline/{slug}/fast-finalize
```

Endpoint luôn lấy nguồn từ `master_render_filename`, không lấy output Fast Finalize trước làm đầu vào. Với project legacy thiếu metadata, resolver bỏ qua các output `_fast_` và chọn full render hợp lệ mới nhất. Master tìm được sẽ được ghi lại khi upload Thumbnail/CTA.

FFmpeg thay hình trong `INTRO_DUR = 3 giây` đầu bằng Thumbnail và `OUTRO_DUR = 5 giây` cuối bằng CTA. Video được mã hóa lại H.264; audio gốc được stream-copy nếu có, còn video không audio vẫn giữ trạng thái không audio. Quy trình không gọi AI, Flowkit, TTS, xử lý avatar hoặc HyperFrames.

Trước khi công bố output, backend kiểm tra:

- Thời lượng gần bằng master.
- Độ phân giải bằng master.
- Trạng thái có/không audio giống master.
- File output tồn tại và không rỗng.

Backend ưu tiên `ffprobe`; nếu không có sẽ đọc summary từ `ffmpeg -i`. File được dựng vào tên tạm, sau đó di chuyển nguyên tử. `latest_render_filename` chỉ đổi sau khi validation thành công. Lỗi FFmpeg, probe hoặc ghi metadata giữ nguyên latest cũ và dọn file tạm.

### Giới hạn Fast Finalize

- Chỉ phản ánh thay đổi Thumbnail và CTA.
- Thay Card, Scene, text, voice, avatar, BGM hoặc timing phải full render.
- Master bất biến trong một chu kỳ Fast Finalize. Mỗi full render thành công sẽ mở chu kỳ mới và trở thành master mới, tránh phục hồi nhầm phần thân video cũ.
- Tạo project, upload, full render, Batch, xóa video, Fast Finalize và upload Facebook dùng chung khóa theo video để tránh ghi đè hoặc đọc trạng thái dở dang.

## Migration và rollback

Migration hiện là thao tác chủ động, không tự chạy khi khởi động server.

Dry-run trước:

```powershell
python scripts/migrate_content_sqlite.py --dry-run --report logs/content-migration-dry-run.json
```

Import thật:

```powershell
python scripts/migrate_content_sqlite.py --report logs/content-migration.json
```

Script không sửa hoặc xóa CSV/Markdown cũ. Import có `legacy_source_key` duy nhất nên có thể chạy lại; bản ghi cùng nguồn được bỏ qua thay vì nhân đôi.

Repository tự áp dụng migration schema cộng thêm khi mở DB, bao gồm bảng `video_projects` và manifest hash ảnh đã duyệt. Project legacy ở `Ready_To_Render` nhưng chưa có manifest đủ 16 hash sẽ tự quay về `Awaiting_Image_Review` để tránh render bộ ảnh chưa được xác nhận.

Giới hạn hiện tại: mỗi content có một project hoạt động (`video_projects.content_id` là duy nhất). Có thể tạo lại/cập nhật project đó, nhưng chưa lưu lịch sử nhiều project độc lập cho cùng một kịch bản.

Trước migration hoặc nâng cấp lớn:

1. Dừng webapp để SQLite flush WAL.
2. Sao lưu `data/content/content.db` và giữ nguyên `data/content/database.csv` cùng các file Markdown legacy.
3. Chạy dry-run, kiểm tra `total`, `failed`, từng `validation_errors`.
4. Chỉ chạy import thật khi báo cáo chấp nhận được.

Rollback ưu tiên khôi phục bản sao `content.db` khi server đang dừng. Nếu không có bản DB tốt, tạo lại DB từ CSV bằng script migration. CSV chỉ là nguồn phục hồi/migration; không bảo đảm thay thế đầy đủ API `/api/content` trong lúc server đang chạy.

## Vận hành và restart

Backend không chạy chế độ hot reload. Sau khi sửa Python hoặc thay đổi schema/module:

1. Dừng tiến trình webapp cũ ở cổng `8000`.
2. Chạy lại `Start_App.bat` hoặc `python server.py` từ thư mục dự án.
3. `Start_App.bat` tái sử dụng Flowkit khỏe ở cổng `8100`, tránh khởi động trùng.
4. Kiểm tra log trong `logs/`, đặc biệt `flowkit-agent.err.log` khi ảnh không sinh được.
5. Mở lại trang hoặc nhấn `Ctrl+F5` để loại cache frontend cũ.

Không sao chép trực tiếp file SQLite đang có writer hoạt động. Khi cần backup nóng, phải dùng cơ chế backup SQLite chuyên dụng; quy trình hiện tại an toàn nhất là dừng server trước khi copy.

## Acceptance tests

Chạy bộ kiểm tra cốt lõi:

```powershell
python -m pytest -q -p no:cacheprovider `
  test_content_schema.py `
  test_content_repository.py `
  test_batch_review.py `
  test_fast_finalize.py `
  test_schedule_finalize.py `
  test_server_media_security.py `
  test_frontend_security.py `
  test_video_lock.py `
  test_upload_regression.py `
  test_pipeline_render.py `
  test_prompt_contract.py
```

Tiêu chí chấp nhận:

- Migration dry-run không có `failed` ngoài các dòng đã được xác nhận thủ công.
- `GET /api/content` trả cấu trúc `{items,total,limit,offset}`; các bài trạng thái `Ready` có payload đủ 12 dòng/16 prompt.
- `prepare_images` không chạy TTS/HyperFrames và không phát `batch_review_ready` khi thiếu một trong 16 ảnh.
- Approve chỉ chuyển sang `Ready_To_Render` sau khi project và toàn bộ ảnh hợp lệ.
- `render_ready` từ chối bài chưa duyệt và đặt `Render_Done` khi render thành công.
- Upload Thumbnail/CTA của video đã render đặt cờ `needs_fast_finalize`.
- Fast Finalize luôn đọc master, giữ đúng audio/no-audio, duration và resolution; lỗi không đổi latest cũ.
- Các regression test upload ảnh và full render tiếp tục đạt.

## Tham chiếu

- `api/content_schema.py`
- `api/content_repository.py`
- `api/content.py`
- `api/batch.py`
- `api/pipeline.py`
- `scripts/migrate_content_sqlite.py`
- `test_content_schema.py`
- `test_content_repository.py`
- `test_batch_review.py`
- `test_fast_finalize.py`
- `test_schedule_finalize.py`
- `test_server_media_security.py`
- `test_frontend_security.py`
- `test_video_lock.py`
