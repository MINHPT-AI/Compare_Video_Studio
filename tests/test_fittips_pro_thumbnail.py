import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter

BASE_DIR = Path(__file__).parent.parent
REFERENCES_DIR = BASE_DIR / "data" / "references"
LOGO_PATH = REFERENCES_DIR / "logo" / "logo_fittips.png"
PORTRAIT_PATH = REFERENCES_DIR / "portraits" / "Coach_DuongHoang_front.png"

def get_font(size: int):
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\tahomabd.ttf"
    ]
    for p in candidates:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size=size)
            except Exception:
                pass
    return ImageFont.load_default()

def draw_pill_ribbon(draw, x1, y1, x2, y2, bg_color, text, font, text_color=(255, 255, 255, 255)):
    """Draw a modern rounded ribbon with centered Vietnamese text and drop shadow."""
    radius = (y2 - y1) // 2
    # Ribbon shadow
    draw.rounded_rectangle([x1 + 3, y1 + 4, x2 + 3, y2 + 4], radius=radius, fill=(0, 0, 0, 160))
    # Draw rounded rectangle
    draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=bg_color, outline=(255, 255, 255, 240), width=3)
    
    # Measure text
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x1 + (x2 - x1 - tw) // 2
    ty = y1 + (y2 - y1 - th) // 2 - int(th * 0.12)
    
    # Text shadow & text
    draw.text((tx + 2, ty + 2), text, font=font, fill=(0, 0, 0, 220))
    draw.text((tx, ty), text, font=font, fill=text_color)

def draw_vs_badge(img, cx, cy, size=130):
    """Draw an energetic glowing 3D VS emblem."""
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    
    r = size // 2
    # Outer shadow & glow
    draw.ellipse([cx - r - 12, cy - r - 10, cx + r + 12, cy + r + 14], fill=(0, 0, 0, 180))
    draw.ellipse([cx - r - 10, cy - r - 10, cx + r + 10, cy + r + 10], fill=(255, 102, 0, 220))
    # Main gold badge
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 195, 0, 255), outline=(255, 255, 255, 255), width=5)
    # Inner border
    draw.ellipse([cx - r + 6, cy - r + 6, cx + r - 6, cy + r - 6], outline=(230, 80, 0, 255), width=3)
    
    vs_font = get_font(int(size * 0.62))
    bbox = draw.textbbox((0, 0), "VS", font=vs_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = cx - tw // 2
    ty = cy - th // 2 - int(th * 0.15)
    
    # Drop shadow & 3D text
    draw.text((tx + 4, ty + 4), "VS", font=vs_font, fill=(60, 20, 0, 250))
    draw.text((tx, ty), "VS", font=vs_font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(210, 50, 0, 255))
    
    img.alpha_composite(overlay)

def create_fittips_master_thumbnail(
    bg_path: Path,
    output_path: Path,
    topic_a: str = "MỠ THỰC VẬT",
    topic_b: str = "MỠ ĐỘNG VẬT",
    portrait_path: Path = PORTRAIT_PATH,
    logo_path: Path = LOGO_PATH
):
    bg = Image.open(bg_path).convert("RGBA")
    W, H = bg.size

    # Soft ambient vignette on lower-left for text readability
    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    for y_idx in range(int(H * 0.45), H):
        factor = (y_idx - int(H * 0.45)) / (H * 0.55)
        alpha = int(190 * factor)
        gdraw.rectangle([0, y_idx, int(W * 0.60), y_idx + 1], fill=(0, 0, 0, alpha))
    grad = grad.filter(ImageFilter.GaussianBlur(30))
    bg.alpha_composite(grad)

    # 1. Overlay Coach Dương Hoàng (Lower Right Foreground, shifted safely to the right)
    if portrait_path and portrait_path.exists():
        try:
            portrait = Image.open(portrait_path).convert("RGBA")
            p_aspect = portrait.width / portrait.height
            p_h = int(H * 0.54)  # 54% height of vertical frame
            p_w = int(p_h * p_aspect)
            portrait = portrait.resize((p_w, p_h), Image.Resampling.LANCZOS)
            
            p_x = W - p_w + int(W * 0.08)  # Align cleanly on right edge with safe margin
            p_y = H - p_h
            bg.paste(portrait, (p_x, p_y), portrait)
        except Exception as e:
            print("Portrait error:", e)

    # 2. Draw Top Topic Ribbons
    draw = ImageDraw.Draw(bg)
    ribbon_h = int(H * 0.052)
    ribbon_y = int(H * 0.095)
    ribbon_font = get_font(int(ribbon_h * 0.50))
    
    # Left Ribbon: Mỡ Thực Vật
    rx1, rx2 = int(W * 0.03), int(W * 0.48)
    draw_pill_ribbon(draw, rx1, ribbon_y, rx2, ribbon_y + ribbon_h, bg_color=(20, 140, 30, 245), text=topic_a, font=ribbon_font)
    
    # Right Ribbon: Mỡ Động Vật
    rx3, rx4 = int(W * 0.52), int(W * 0.97)
    draw_pill_ribbon(draw, rx3, ribbon_y, rx4, ribbon_y + ribbon_h, bg_color=(220, 60, 15, 245), text=topic_b, font=ribbon_font)

    # 3. Draw VS Badge in the center split
    draw_vs_badge(bg, cx=W // 2, cy=int(H * 0.28), size=int(W * 0.17))

    # 4. Logo Fittips Top-Left Tag
    if logo_path and logo_path.exists():
        try:
            logo = Image.open(logo_path).convert("RGBA")
            logo_w = int(W * 0.14)
            aspect = logo.height / logo.width
            logo_h = int(logo_w * aspect)
            logo = logo.resize((logo_w, logo_h), Image.Resampling.LANCZOS)
            bg.paste(logo, (int(W * 0.03), int(H * 0.018)), logo)
        except Exception as e:
            print("Logo error:", e)

    # 5. Bold Impactful Typography strictly in the Left 46% Zone
    draw = ImageDraw.Draw(bg)
    text_x = int(W * 0.04)
    text_y = int(H * 0.50)
    max_text_w = int(W * 0.46)  # Strict 46% width limit
    
    # 3 Short Impactful Lines (No overlap with face)
    lines_info = [
        ("DÙNG", (255, 255, 255, 255), int(W * 0.110)),
        ("CÁI NÀO", (255, 255, 255, 255), int(W * 0.105)),
        ("TỐT HƠN?", (255, 230, 0, 255), int(W * 0.108))  # Neon Yellow
    ]
    
    curr_y = text_y
    for l_text, l_color, l_font_sz in lines_info:
        l_font = get_font(l_font_sz)
        bbox = draw.textbbox((0, 0), l_text, font=l_font)
        lw = bbox[2] - bbox[0]
        # Auto-scale down if exceeding 46% width
        if lw > max_text_w:
            scale = max_text_w / lw
            l_font = get_font(int(l_font_sz * scale))
            bbox = draw.textbbox((0, 0), l_text, font=l_font)
            
        lh = bbox[3] - bbox[1]
        stroke_w = max(5, int(l_font_sz * 0.08))
        
        # Shadow
        draw.text((text_x + 5, curr_y + 5), l_text, font=l_font, fill=(0, 0, 0, 250), stroke_width=stroke_w, stroke_fill=(0, 0, 0, 250))
        # Main text
        draw.text((text_x, curr_y), l_text, font=l_font, fill=l_color, stroke_width=stroke_w, stroke_fill=(20, 20, 20, 255))
        
        curr_y += lh + int(H * 0.015)

    # 6. Feature Bullets with vibrant badges
    bullets = ["Ít Calo Hơn?", "Tốt Cho Tim Mạch?", "Hỗ Trợ Giảm Mỡ?"]
    badge_y = curr_y + int(H * 0.025)
    b_font = get_font(int(W * 0.042))
    
    for idx, btext in enumerate(bullets):
        by = badge_y + idx * int(H * 0.042)
        # Circular Icon Badge (Orange)
        icon_sz = int(W * 0.042)
        draw.ellipse([text_x, by, text_x + icon_sz, by + icon_sz], fill=(255, 102, 0, 255), outline=(255, 255, 255, 255), width=2)
        # Checkmark/Dot text
        draw.text((text_x + int(W * 0.055), by - 1), btext, font=b_font, fill=(255, 255, 255, 255), stroke_width=3, stroke_fill=(0, 0, 0, 220))

    # Save output
    output_path.parent.mkdir(parents=True, exist_ok=True)
    bg.convert("RGB").save(output_path, "PNG", quality=95)
    print(f"Non-overlapping Master Fittips Thumbnail saved to: {output_path}")
    return True

if __name__ == "__main__":
    bg_p = Path(r"C:\Users\Admin\.gemini\antigravity-ide\brain\351edafd-edd4-4a61-ba7a-898b348ba11d\bg_fittips_split_full_1786771556562.jpg")
    out_p = Path(r"D:\MyApp\webapp\data\output_thumbnail_pro_fittips_9_16.png")
    create_fittips_master_thumbnail(bg_p, out_p)
