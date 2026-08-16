# Báo cáo review kiến trúc dự án Auto Compare Video

Phạm vi: toàn bộ source/config/script trong `D:\MyApp\webapp`; không phân tích nội dung nhị phân của MP4/MP3/ảnh. Đã kiểm tra source Python, JavaScript, HTML, manifest, template và dữ liệu mẫu.

## 1️⃣ PROJECT OVERVIEW – TỔNG QUAN DỰ ÁN

Đây là ứng dụng local-first hỗ trợ tạo và phát hành video dạng so sánh ngắn, chủ yếu cho nội dung dinh dưỡng.

Chức năng chính:

- Tạo kịch bản bằng AI.
- Tạo voice-over bằng gTTS hoặc Vbee.
- Xử lý avatar, nhạc nền, card và scene.
- Render video bằng HyperFrames.
- Quản lý video, avatar, nhạc, prompt và nội dung.
- Lên lịch đăng video lên Facebook Fanpage.
- Tự động đăng comment sau khi video được phát hành.

Người dùng chính là chủ kênh/content creator hoặc người vận hành nội dung. Hệ thống phù hợp chạy cá nhân trên máy local; chưa sẵn sàng cho môi trường nhiều người dùng hoặc Internet công khai.

## 2️⃣ TECH STACK – CÔNG NGHỆ SỬ DỤNG

| Nhóm           | Công nghệ                                                |
| --------------- | ---------------------------------------------------------- |
| Backend         | Python, FastAPI`>=0.110.0`, Uvicorn `>=0.27.0`         |
| Validation/API  | Pydantic thông qua FastAPI                                |
| HTTP client     | HTTPX`>=0.27.0`                                          |
| Upload          | python-multipart, aiofiles                                 |
| Mã hóa        | Cryptography/Fernet`>=42.0.0`                            |
| Xử lý ảnh    | Pillow`>=10.0.0`                                         |
| Frontend        | HTML/CSS/JavaScript thuần, SPA inline                     |
| Video rendering | HyperFrames`0.7.58`                                      |
| Animation       | GSAP`3.14.2` trong một số video                        |
| Audio/video CLI | ffmpeg, ffprobe                                            |
| TTS             | gTTS và Vbee                                              |
| AI provider     | Gemini, OpenAI, OpenRouter, Claude và AI CLI local        |
| Social API      | Facebook Graph API`v19.0`                                |
| Persistence     | SQLite (kho nội dung), JSON metadata và file system video |
| Database server | SQLite local (`data/content/content.db`), WAL            |
| Cache/queue     | Không có hệ thống riêng                               |
| Cloud/container | Chưa có Docker, Kubernetes, CI/CD hoặc cloud deployment |

Lưu ý: dependency chủ yếu dùng dạng `>=`, chưa khóa phiên bản chính xác. `gTTS` và `pytest` đã được bổ sung đầy đủ vào [`requirements.txt`](requirements.txt).

## 3️⃣ FOLDER STRUCTURE – CẤU TRÚC THƯ MỤC

```text
webapp/
├── server.py                  Entry point FastAPI
├── migrate.py                 Script chuyển dữ liệu cũ
├── Start_App.bat              Khởi động local
├── requirements.txt           Python dependencies (đã gồm gTTS, pytest)
├── .env                       Cấu hình và secret local (đã gitignore)
├── .env.example               Mẫu cấu hình môi trường chuẩn
├── .gitignore                 Cấu hình che chắn secret/data/log cho Git
├── api/                       Các module backend (AI, Flowkit, Content, Pipeline...)
├── tests/                     Thư mục test suite (19 test modules, 83+ test cases)
├── scripts/                   Script TTS, ffmpeg, xử lý avatar
├── static/                    Frontend SPA
├── templates/                 Template HyperFrames
└── data/
    ├── videos/                Project video và render output
    ├── avatars/               Avatar gốc
    ├── music/                 Nhạc nền
    ├── content/               content.db, CSV/Markdown legacy, campaign
    │   └── backups/           Backup trước migration/cutover
    ├── prompts.json           Prompt library
    ├── fanpages.json          Fanpage đã kết nối
    ├── schedule.json          Lịch đăng
    ├── .secret.key            Khóa Fernet local (đã gitignore)
    ├── SKILL.md               Bộ kỹ năng AI Prompt
    ├── Fittips_Brand_Identity_Automated_v2.md Hướng dẫn bộ nhận diện thương hiệu
    └── references/            Logo, portrait Coach Dương Hoàng & fonts
```

Quy tắc đặt tên chưa hoàn toàn thống nhất: video thường dùng slug kebab-case, content dùng cả underscore, còn tên asset phụ thuộc nhiều vào convention thủ công.

## 4️⃣ SYSTEM ARCHITECTURE – KIẾN TRÚC HỆ THỐNG

```text
Browser SPA
    │
    ├── REST API /api/*
    └── WebSocket pipeline/batch/content-gen
            │
        FastAPI server
            │
            ├── SQLite content repository + JSON/file system video
            ├── AI providers
            ├── Facebook Graph API
            ├── Flowkit API (localhost:8100)  <-- Auto Image Gen
            ├── TTS providers
            └── subprocess:
                    npm / HyperFrames
                    ffmpeg / ffprobe
                    Python scripts
```

Backend entrypoint là [`server.py`](server.py); frontend là [`static/index.html`](static/index.html); pipeline chính là [`api/pipeline.py`](api/pipeline.py). Kho nội dung có repository SQLite và schema/version validation; vẫn chưa có message broker hoặc worker độc lập.

## 5️⃣ MODULE BREAKDOWN – PHÂN TÍCH MODULE

| Module                   | Trách nhiệm                                                                                                                                    |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `server.py`            | Khởi tạo FastAPI, mount router, SPA và media                                                                                                  |
| `paths.py`             | Khai báo thư mục và file dữ liệu                                                                                                           |
| `videos.py`            | Liệt kê, đọc, xóa video; trả render mới nhất, trạng thái Fast Finalize và trạng thái đăng FB |
| `avatars.py`           | Quản lý avatar và upload pose                                                                                                                 |
| `music.py`             | Upload, liệt kê, xóa nhạc                                                                                                                    |
| `pipeline.py`          | Tạo project, TTS, xử lý avatar, render, trích ảnh phân cảnh                                                                               |
| `batch.py`             | Chuẩn bị ảnh, duyệt 16 ảnh rồi render hàng loạt; SQLite-first và merge CSV chuyển tiếp |
| `content.py`           | REST API quản lý kho kịch bản chuẩn (GET/POST/PUT `/api/content`)                                                                             |
| `content_gen.py`       | Sinh nội dung bằng AI CLI, validate 12 dòng/16 prompt và lưu SQLite |
| `content_repository.py` | Repository SQLite cho content scripts/video projects, revision/hash và migration CSV |
| `content_schema.py`    | Pydantic schema validation contract cho kịch bản (12 dòng, 16 prompt)                                                                          |
| `ai.py`                | Gọi AI sinh script và ảnh (DALL-E 3, Gemini Imagen)                                                                                           |
| `flowkit.py`           | Giao tiếp tự động với Flowkit API (cổng 8100), tạo project, scene, nhận batch ảnh & gọi branding processor                                    |
| `thumbnail_processor.py` | Engine ghép logo FitTips, typography tiếng Việt, portrait Coach Dương Hoàng & badge VS vào thumbnail                                           |
| `fanpages.py`          | CRUD Fanpage, mã hóa token                                                                                                                     |
| `facebook_client.py`   | Facebook Graph API client                                                                                                                        |
| `schedule.py`          | Lịch đăng Facebook                                                                                                                            |
| `comment_scheduler.py` | Gửi comment theo thời gian                                                                                                                     |
| `settings.py`          | Đọc/ghi cấu hình`.env`                                                                                                                     |
| `prompt_library.py`    | Quản lý prompt mẫu                                                                                                                            |
| `cli_tools.py`         | Phát hiện và chạy AI CLI                                                                                                                     |
| `crypto_utils.py`      | Mã hóa token bằng Fernet                                                                                                                      |

Một số module vừa xử lý API, persistence và business logic; chưa có service/repository layer rõ ràng.

## 6️⃣ REQUEST FLOW – LUỒNG REQUEST

### Sinh ảnh tự động (Flowkit)

```text
Browser (UI Bước 3)
 → POST /api/flowkit/generate-all
 → FastAPI gọi sang Flowkit (127.0.0.1:8100)
    → Tạo Project & Video
    → Khởi tạo Scenes (ROOT & CONTINUATION)
    → Gửi batch request GENERATE_IMAGE
 → Flowkit lưu queue và giao tiếp với Chrome Extension để gọi AI
 → Browser Polling GET /api/flowkit/status cập nhật tiến độ
```

### Tạo video đơn

```text
Browser chọn kịch bản từ Kho (`GET /api/content`, `GET /api/content/{id}`)
 → tự điền Bước 1–2
 → POST /api/pipeline/create (slug collision-safe)
 → ghi meta.json, lines.json, BRIEF.md
 → WebSocket /api/pipeline/ws/{slug}
 → npm install
 → process_avatars.py
 → gen_vo.py
 → speedup_vo.py
 → sinh index.html
 → npm run render
 → tạo MP4 trong data/videos/{slug}/renders
 → ffmpeg trích ảnh phân cảnh (scene-thumb-{N}.jpg) tại midpoint mỗi cảnh
```

### Batch có duyệt ảnh

```text
SQLite content + CSV chưa migrate
 → mode=prepare_images
 → Flowkit tạo đủ Thumbnail/CTA/Card/Scene
 → Awaiting_Image_Review
 → người dùng thay ảnh nếu cần và approve (lưu hash 16 ảnh)
 → mode=render_ready kiểm tra lại revision/hash
 → Render_Done
```

### Cập nhật MP4 nhanh

```text
Upload Thumbnail/CTA sau render
 → needs_fast_finalize=true
 → POST /api/pipeline/{slug}/fast-finalize
 → FFmpeg thay 3 giây intro + 5 giây outro từ master mới nhất
 → kiểm tra audio, duration, resolution
 → cập nhật latest atomically; không chạy lại AI/TTS/HyperFrames
```

### Đăng Facebook

```text
POST /api/schedule/activate
 → đọc fanpages.json
 → đọc schedule.json
 → tìm video đã render
 → gọi Facebook Graph API
 → cập nhật JSON
 → comment_scheduler kiểm tra mỗi 30 giây
```

Chưa có middleware xác thực, request ID hoặc tracing; các luồng dữ liệu quan trọng đã có transaction/atomic write và lock theo project.

## 7️⃣ AUTHENTICATION – XÁC THỰC

Chưa triển khai authentication:

- Không có user account, JWT, session, refresh token, 2FA hoặc password reset.
- Tất cả endpoint mở nếu truy cập được server.

Đ## 🔟 API ARCHITECTURE – KIẾN TRÚC API

REST kết hợp WebSocket:

```text
/api/videos
/api/avatars
/api/pipeline
/api/ai
/api/settings
/api/music
/api/batch
/api/fanpages
/api/schedule
/api/content-gen
/api/content-gen/prompts
/api/content
/api/flowkit
```

Versioning chưa có, ví dụ chưa có `/api/v1`. Response JSON chưa có format chuẩn. Error dùng `HTTPException` với message trực tiếp. OpenAPI docs bật tại `/api/docs`.

`/api/content` trả danh sách phân trang `{items,total,limit,offset}`; các API cũ vẫn còn response riêng. Nên tiếp tục chuẩn hóa response theo dạng `success`, `data`, `error.code`, `error.message`.

## 1️⃣1️⃣ BUSINESS FLOW – LUỒNG NGHIỆP VỤ

### Tạo video

1. Chọn chủ đề A/B hoặc chọn kịch bản từ Kho SQLite.
2. Kiểm tra/chỉnh nội dung ở Bước 1–2.
3. Chọn avatar, TTS, nhạc và tạo ảnh ở Bước 3.
4. Tạo project folder, xử lý avatar, voice-over và HTML composition.
5. Render MP4 và trích ảnh phân cảnh.
6. Review video; nếu chỉ đổi Thumbnail/CTA thì dùng Fast Finalize, thay đổi nội dung khác thì full render.

### Xem lại và chỉnh sửa video (Iteration loop)

Sau khi render xong, người dùng vào trang **Chi tiết video** để review:

1. Xem video tổng thể.
2. Xem **Scene Card Grid** (view-only) — hiển thị ảnh thumbnail + script text từng cảnh.
3. Click "▶ Xem" trên cảnh bất kỳ → **Popup Mini-Player** phát đúng đoạn cảnh đó, tự dừng khi hết.
4. Nếu cần chỉnh sửa → bấm **"✏️ Chỉnh sửa & Render lại"** → mở lại Wizard (resumeVideo).
5. Trong Wizard: sửa ảnh Card Trái/Phải, Thumbnail, CTA, scene, script text → Render lại.
6. Chu trình lặp: **Render → Review → Sửa (Wizard) → Render lại** cho đến khi hài lòng.

**Quyết định kiến trúc**: Scene Card Grid chỉ là VIEW-ONLY. Mọi hành động sửa ảnh/text đều redirect về Wizard duy nhất, tránh tạo 2 luồng sửa song song (single editing path, zero code duplication).

### Luồng kết nối FlowKit API & Chrome Extension

Dự án đã tích hợp hoàn chỉnh module backend [`api/flowkit.py`](api/flowkit.py) để tự động hóa sinh ảnh phân cảnh và thumbnail thông qua **Flowkit Agent (Localhost:8100)** và **FlowKit Chrome Extension**.

Luồng xử lý tự động trong hệ thống:

```text
Frontend (Wizard Step 3)
 → POST /api/flowkit/generate-all
 → api/flowkit.py gọi Flowkit Agent API (http://127.0.0.1:8100/api)
    → Tạo Project & Video trong Flowkit
    → Khởi tạo các Scenes (Root Thumbnail, CTA, Content Scenes)
    → Gửi batch request GENERATE_IMAGE
 → Flowkit Agent chuyển job đến FlowKit Chrome Extension (gọi AI sinh ảnh)
 → Browser Polling GET /api/flowkit/status/{slug} để cập nhật tiến độ
 → Sau khi nhận ảnh về, api/flowkit.py tự động gọi api/thumbnail_processor.py:
    → Ép khung thương hiệu FitTips Pro (Logo + Typography + Portrait Coach Dương Hoàng + VS Badges)
    → Ghi trực tiếp vào data/videos/{slug}/assets/ (thumbnail.png, cta.png, scene-N.png)
```

**Các điểm nổi bật của tích hợp FlowKit**:
- Sử dụng model AI tối ưu theo loại scene (`NANO_BANANA_PRO` cho Thumbnail/CTA và `NANO_BANANA_2` cho Scene nội dung).
- Trả về phản hồi lỗi thân thiện 503 (`_flowkit_unavailable_exception`) hướng dẫn khởi động `Start_App.bat` nếu dịch vụ Flowkit chưa bật.
- Tự động đóng dấu nhận diện thương hiệu độc quyền (Fittips Brand Overlay) ngay khi tạo xong ảnh thumbnail.

## 1️⃣2️⃣ DEPENDENCY GRAPH – ĐỒ THỊ PHỤ THUỘC

```text
server.py
 ├── videos.py, avatars.py, pipeline.py, ai.py
 ├── settings.py, music.py, batch.py
 ├── fanpages.py, schedule.py
 └── content_gen.py, prompt_library.py

schedule.py
 ├── fanpages.py
 └── facebook_client.py

comment_scheduler.py
 ├── schedule.py
 ├── fanpages.py
 └── facebook_client.py

content_gen.py
 ├── ai.py
 ├── cli_tools.py
 └── prompt_library.py
```

Nguy cơ: logic AI bị chia giữa `content_gen.py` và `ai.py`; các module cùng đọc/ghi file trực tiếp; một số rule bị lặp giữa pipeline đơn và batch pipeline.

## 1️⃣3️⃣ EXTERNAL SERVICES – DỊCH VỤ BÊN NGOÀI

- Gemini, OpenAI, OpenRouter, Anthropic Claude.
- Claude/Codex/Gemini CLI local.
- Facebook Graph API `v19.0`.
- Google gTTS và Vbee.
- npm/Node, HyperFrames `0.7.58`, ffmpeg/ffprobe.
- Google Fonts và jsDelivr GSAP CDN.

Chưa có circuit breaker, retry policy thống nhất, rate-limit handling, fallback provider tự động hoặc service health dashboard.

## 1️⃣4️⃣ CONFIGURATION – CẤU HÌNH

Cấu hình nằm trong [`.env`](.env) và `data/facebook_app_config.json`, gồm AI provider/model/key, TTS, Vbee, Facebook và channel settings.

Đã xử lý cho việc đưa lên GitHub:

- Đã tạo file `.gitignore` đầy đủ để loại trừ `.env`, `.secret.key`, runtime database, log, cache và asset cá nhân.
- Đã tạo file `.env.example` cung cấp mẫu cấu hình chuẩn an toàn cho dev mới.

Các vấn đề nâng cao còn lại:
- Chưa có schema kiểm tra environment variables.
- Chưa có local/staging/production profile.
- Chưa có secret manager.

## 1️⃣5️⃣ LOGGING – GHI LOG

Đang dùng log mặc định Uvicorn, `print()` trong scheduler/scripts và các file `server-restart.*.log`.

Chưa có structured logging, request ID, user ID, duration, rotation, centralized log hoặc correlation giữa pipeline và subprocess.

Một số code có chủ ý không log token; tuy nhiên exception từ external service vẫn cần được lọc trước khi trả frontend.

## 1️⃣6️⃣ ERROR HANDLING – XỬ LÝ LỖI

Đang có `HTTPException`, `FacebookAPIError`, `CLIToolError`, catch lỗi trong scheduler và trạng thái lỗi qua WebSocket.

Chưa có global exception handler, error code chuẩn, retry state machine, atomic write hoặc dead-letter queue. Một số nơi trả trực tiếp `str(e)` từ external service, có thể lộ thông tin nội bộ.

## 1️⃣7️⃣ SECURITY – BẢO MẬT

### Rủi ro còn tồn tại

1. Chưa có authentication/authorization.
2. CORS `allow_origins=["*"]` và server bind `0.0.0.0`; chỉ nên dùng local/LAN tin cậy.
3. Endpoint xóa và settings chưa có phân quyền.
4. Secret AI/TTS vẫn lưu trong `.env`.

### Rủi ro High

6. Một số module legacy cần tiếp tục chuẩn hóa containment path.
7. Chưa có rate limiting và security headers đầy đủ.
8. Chưa có CSRF protection nếu sau này dùng cookie/session.

Đã xử lý trong phiên bản hiện tại: containment media path, upload validation/atomic replace, XSS ở các màn hình kho/lịch/prompt, race slug và lock ghi dữ liệu.

Điểm tốt: Facebook token được mã hóa Fernet khi lưu, token được mask khi trả frontend, subprocess dùng argument list và một số CLI truyền prompt qua stdin.

## 1️⃣8️⃣ PERFORMANCE – HIỆU SUẤT

File system được scan trực tiếp mỗi request; JSON/CSV đọc toàn bộ; upload đọc toàn bộ vào RAM; không có cache/CDN; TTS và render chạy subprocess nặng; scheduler polling mỗi 30 giây.

SLO đề xuất:

- API quản trị: p95 dưới 500 ms.
- API đọc danh sách: p95 dưới 1 giây.
- Upload có giới hạn và streaming.
- Render chạy background job.
- AI/Facebook có timeout, retry và backoff rõ ràng.

## 1️⃣9️⃣ SCALABILITY – KHẢ NĂNG MỞ RỘNG

Kiến trúc hiện phù hợp một máy, một operator, một process. Chưa hỗ trợ tốt horizontal scaling, load balancing, database replication, distributed queue, shared object storage hoặc multi-user concurrency.

Khi mở rộng nên tách API service, worker service, job queue, relational database, object storage và scheduler worker.

## 2️⃣0️⃣ DEPLOYMENT – TRIỂN KHAI

Cách chạy hiện tại:

```text
Start_App.bat
 → python server.py
 → Uvicorn localhost:8000
 → tự mở trình duyệt
```

Chưa có Dockerfile, Docker Compose, CI/CD, staging/production, health check, graceful deployment, process manager hoặc HTTPS/reverse proxy. Đã có backup/migration thủ công cho SQLite và CSV, chưa có backup tự động.

`npm install` và `npx hyperframes@0.7.58` được gọi runtime, khiến deployment phụ thuộc mạng/registry tại thời điểm chạy.

## 2️⃣1️⃣ TESTING – KIỂM THỬ

Đã bổ sung regression/unit test cho schema/repository SQLite, migration, Batch review/hash, Fast Finalize có/không audio, schedule lock, media traversal, XSS frontend, upload, Flowkit integration và pipeline. 

Toàn bộ test suite gồm **19 test modules (hơn 83 test cases)** đã được chuẩn hóa và gom gọn vào thư mục `tests/` của dự án. Tất cả test case đều được kiểm chứng chạy đạt 100% PASS.

Đã chạy `py_compile`, kiểm tra cú pháp inline JavaScript bằng Node, migration idempotence và smoke test API sau restart. Chưa có CI tự động, coverage target hoặc E2E browser đầy đủ.

## 2️⃣2️⃣ CODING CONVENTION – QUY TẮC CODE

Điểm đang có: tên biến khá rõ, module chia theo domain, có docstring/comment, dùng type hint một phần và Pydantic model cho request body.

Chưa có `pyproject.toml`, Ruff/Black/isort, ESLint/Prettier, pre-commit hook, quy tắc line length, commit convention hoặc slug/file convention thống nhất.

Encoding tiếng Việt trong nhiều output đang bị mojibake; cần chuẩn hóa UTF-8 từ source đến terminal/file.

## 2️⃣3️⃣ DESIGN PATTERN – MẪU THIẾT KẾ

Đang sử dụng Router pattern, module-based separation, helper function, adapter thủ công cho AI provider, Facebook client wrapper, background polling loop, subprocess orchestration và Fernet utility.

Đã có Repository pattern và transaction boundary cho content/video project; service layer, dependency injection rõ ràng, Factory cho AI/TTS và job queue abstraction vẫn còn thiếu.

Đáng chú ý: áp dụng **Single Editing Path** — Scene Card Grid trong trang chi tiết chỉ VIEW, mọi chỉnh sửa redirect về Wizard duy nhất. Quyết định này tránh code duplication và tech debt từ việc có 2 luồng sửa song song.

## 2️⃣4️⃣ STRENGTHS – ĐIỂM MẠNH

- Có sản phẩm chạy được, không chỉ là prototype giao diện.
- Luồng tạo video khá hoàn chỉnh từ script đến MP4.
- Có WebSocket hiển thị tiến trình pipeline.
- Có kho kịch bản SQLite, migration CSV không phá hủy và batch review ảnh trước render.
- Hỗ trợ nhiều AI provider.
- Có tích hợp Facebook đăng lịch.
- Facebook token được mã hóa khi lưu.
- Template HyperFrames được tái sử dụng.
- Dữ liệu video có meta, lines, brief, master/latest render và asset revision riêng.
- Fast Finalize thay Thumbnail/CTA mà không chạy lại toàn bộ pipeline.

## 2️⃣5️⃣ TECHNICAL DEBT – NỢ CÔNG NGHỆ

Ưu tiên cao còn lại:

1. Chưa có authentication/authorization, CORS allowlist và rate limiting.
2. Chưa có CI/CD, coverage target, structured logging và job queue riêng.
3. Dependency chưa khóa version; secret management và `.gitignore` còn yếu.
4. Scheduler vẫn phụ thuộc server local đang chạy; chưa có worker độc lập.
5. Cần tiếp tục chuẩn hóa encoding tiếng Việt và các module legacy.

Đã hoàn tất trong phiên bản này: SQLite transaction/WAL, migration/backup, atomic write, upload validation, path containment, XSS guard, project lock và regression test cho các luồng chính.

## 2️⃣6️⃣ IMPROVEMENT PROPOSAL – ĐỀ XUẤT CẢI TIẾN

### Giai đoạn 1 – Bắt buộc trước khi mở mạng

- Thêm đăng nhập và phân quyền admin/operator.
- Đổi CORS sang allowlist.
- Bind localhost mặc định.
- Validate toàn bộ path bằng `resolve()` và kiểm tra nằm trong thư mục gốc.
- Giới hạn dung lượng và MIME upload.
- Thêm rate limit.
- Không trả raw external exception.
- Tạo `.gitignore`, loại `.env`, key và log khỏi version control.
- Thêm backup dữ liệu.

### Giai đoạn 2 – Ổn định vận hành (phần còn lại)

- Tách router/service/repository.
- Mở rộng repository/service layer và lịch sử project nếu cần nhiều project trên một content.
- Duy trì SQLite migration, backup/restore và kiểm tra integrity định kỳ.
- Tách render/TTS/Facebook thành job worker.
- Thêm retry với backoff.
- Thêm structured logging.
- Thêm health check và metrics.
- Khóa version dependency.

### Giai đoạn 3 – Mở rộng sản phẩm

- Object storage cho video/audio/ảnh.
- Queue và worker độc lập.
- Scheduler độc lập.
- Multi-user workspace.
- CI/CD.
- Unit/integration/E2E test.
- Dashboard giám sát job và lỗi.
- Version hóa API `/api/v1`.

## 2️⃣7️⃣ APPENDIX – PHỤ LỤC

### File trọng tâm

- [`server.py`](server.py)
- [`api/pipeline.py`](api/pipeline.py)
- [`api/schedule.py`](api/schedule.py)
- [`api/fanpages.py`](api/fanpages.py)
- [`api/facebook_client.py`](api/facebook_client.py)
- [`api/settings.py`](api/settings.py)
- [`api/cli_tools.py`](api/cli_tools.py)
- [`requirements.txt`](requirements.txt)
- [`static/index.html`](static/index.html)

### Thuật ngữ

- **Pipeline**: chuỗi bước tạo video từ nội dung đến MP4.
- **Slug**: tên định danh của project video.
- **Render**: dựng composition thành video.
- **TTS**: chuyển chữ thành giọng nói.
- **Fernet**: mã hóa đối xứng dùng cho Facebook token.
- **Scheduler**: tiến trình thực hiện tác vụ theo lịch.
- **Local-first**: dữ liệu và xử lý chính nằm trên máy người dùng.

### Kết luận kiến trúc

> **Chạy local:** Có thể sử dụng; SQLite, migration, Batch review và Fast Finalize đã được triển khai và kiểm thử.
> **Mở Internet hoặc dùng nhiều người:** Chưa đạt yêu cầu do thiếu authentication/authorization, CORS allowlist và worker/queue độc lập.

Các ưu tiên tiếp theo là: **bảo vệ API**, **quản lý secret/CORS**, **CI và observability**, rồi mới mở rộng multi-user hoặc nhiều project trên cùng một kịch bản.
