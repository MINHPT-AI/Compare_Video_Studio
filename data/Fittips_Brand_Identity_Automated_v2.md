# CẨM NANG HUẤN LUYỆN AI VÀ TỰ ĐỘNG HÓA: HỆ SINH THÁI HÌNH ẢNH FITTIPS

**Mục đích:** Tài liệu này đóng vai trò là Hướng dẫn thiết kế (Design Guidelines) và quy trình chuẩn (SOP) để tích hợp AI sinh ảnh (Nano Banana Pro/2) với hệ thống hậu xử lý tự động của Webapp Fittips. Đảm bảo tốc độ sản xuất hàng loạt với độ chính xác thương hiệu 100%.

---

## 1. Bảng Màu Thương Hiệu (Brand Palette)

Hệ thống AI cần được định hướng bằng các mã màu cốt lõi để tạo ra hình ảnh nền nhất quán.

*   🟧 **CAM CHỦ ĐẠO (Main Orange):** `#FF6600` | RGB: 255, 102, 0
    *   *Sử dụng:* Màu nền chính, điểm nhấn trang phục, ánh sáng viền (rim light). Tạo cảm giác năng lượng, đốt mỡ.
*   🟩 **XANH LÁ NHẤN (Secondary Green):** `#33CC33` | RGB: 51, 204, 51
    *   *Sử dụng:* Các chủ đề Eat Clean, thiên nhiên, màu nhấn phụ.
*   ⬛ **THAN CHÌ (Charcoal):** `#333333` | RGB: 51, 51, 51
    *   *Sử dụng:* Bóng đổ, chi tiết tối, trang phục phụ trợ.
*   ⬜ **TRẮNG (Pure White):** `#FFFFFF` | RGB: 255, 255, 255

---

## 2. Nguyên Tắc Typography (Tối ưu Tự Động Hóa)

Để khắc phục hoàn toàn điểm yếu sinh sai chữ, lỗi dấu tiếng Việt của AI, hệ thống Fittips sử dụng phương pháp **Code Overlay** với phông chữ tiêu chuẩn:

*   **Phông chữ duy nhất:** `Be Vietnam Pro`
*   **Độ đậm ưu tiên:** `Bold` hoặc `Extra Bold`
*   **Ưu điểm:** Thiết kế riêng cho tiếng Việt, kerning (khoảng cách chữ) và diacritics (dấu) cực chuẩn. Khi code tự động thêm viền (stroke) hoặc bóng (shadow) sẽ không bị lem hay dính nét.
*   **Màu sắc quy chuẩn cho Text:** Chữ Trắng (`#FFFFFF`) viền Than Chì (`#333333`) HOẶC Chữ Cam (`#FF6600`) viền Trắng (`#FFFFFF`).

---

## 3. Hướng Dẫn Tự Động Hậu Xử Lý (Post-Processing Workflow)

Quy trình tự động hóa tốc độ cao (0.5s/ảnh) trên Backend Webapp sau khi nhận ảnh từ Flowkit:

1.  **Input:** Nhận ảnh nền không chữ từ AI (đã lưu vào `assets/`).
2.  **Branding:** Đè logo cố định của kênh (từ `static/assets/logo.png`) vào góc chuẩn.
3.  **Typography:** Lấy tiêu đề video (thumbnail_title), tự động render chữ Tiếng Việt bằng file `BeVietnamPro-Bold.ttf`.
4.  **Effect:** Code Python tự động thêm stroke (viền) để chữ nổi bật trên mọi nền ảnh AI.
5.  **Output:** Lưu thành phẩm cuối cùng hiển thị lên Webapp.

**Đoạn Code Mẫu Triển Khai (Pillow >= 6.2.0):**
```python
from PIL import Image, ImageDraw, ImageFont

def generate_final_thumbnail(bg_path, logo_path, title_text, output_path):
    # Nạp ảnh nền và Logo
    bg = Image.open(bg_path).convert("RGBA")
    logo = Image.open(logo_path).convert("RGBA")
    
    W, H = bg.size 
    
    # Đóng dấu Logo (Góc dưới trái)
    logo.thumbnail((200, 200)) 
    bg.paste(logo, (50, H - logo.height - 50), logo)

    # Render Text tự động
    draw = ImageDraw.Draw(bg)
    font = ImageFont.truetype("fonts/BeVietnamPro-Bold.ttf", size=85)
    
    # Thiết lập màu: Chữ trắng, viền than chì
    text_color = (255, 255, 255) 
    stroke_color = (51, 51, 51) 
    
    # Tọa độ chèn text (khu vực Negative Space)
    x, y = 50, 50 
    draw.text((x, y), title_text, font=font, fill=text_color, 
              stroke_width=5, stroke_fill=stroke_color)
    
    bg.convert("RGB").save(output_path)
```

---

## 4. Cấu Trúc Lệnh Prompt Cho AI (Dành cho Nano Banana Pro / 2)

Hệ thống AI giờ đây CHỈ làm nhiệm vụ sinh không gian nền và chủ thể. Yêu cầu bắt buộc trong mọi prompt là chừa lại **Negative Space** (Khoảng trống) để Webapp chèn chữ.

**Mẫu Prompt 1: Năng lượng / Thể hình**
> Create a highly detailed YouTube thumbnail background. On the right side: a fit Vietnamese fitness model performing a dumbbell squat, wearing dark charcoal activewear (#333333). Cinematic studio lighting. **On the left side: leave a massive solid vibrant orange (#FF6600) empty negative space.** Clean, modern, high-contrast fitness commercial style. Do not include any text.

**Mẫu Prompt 2: Eat Clean / Dinh dưỡng**
> Top-down photography of a fresh, healthy salad bowl on a clean white (#FFFFFF) kitchen counter. Bright, airy lighting. **Leave the top 50% of the image as empty white and vibrant green (#33CC33) gradient space.** Professional food photography style, highly detailed. Do not include any text.
