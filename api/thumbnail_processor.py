"""
Thumbnail Post-Processing Engine for Fittips Webapp.
Applies brand identity overlay: Logo PNG + Vietnamese Typography + Coach Dương Hoàng Portrait + VS Badges.
Ensures zero overlap between text and portrait face.
"""
import os
import re
import uuid
import logging
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter

logger = logging.getLogger(__name__)

# Fittips Brand Color Palette
COLOR_ORANGE = (255, 102, 0, 255)     # #FF6600
COLOR_GREEN = (20, 140, 30, 255)      # #148C1E
COLOR_CHARCOAL = (30, 30, 30, 255)    # #1E1E1E
COLOR_WHITE = (255, 255, 255, 255)   # #FFFFFF
COLOR_YELLOW = (255, 230, 0, 255)    # #FFE600

BASE_DIR = Path(__file__).parent.parent
REFERENCES_DIR = BASE_DIR / "data" / "references"
LOGO_PATH = REFERENCES_DIR / "logo" / "logo_fittips.png"
DEFAULT_PORTRAIT_PATH = REFERENCES_DIR / "portraits" / "Coach_DuongHoang_front.png"
FONTS_DIR = BASE_DIR / "static" / "fonts"
PRIMARY_FONT_PATH = FONTS_DIR / "BeVietnamPro-Bold.ttf"


def get_font(font_size: int) -> ImageFont.ImageFont:
    """Load Arial Bold / Segoe UI Bold / Be Vietnam Pro with full Vietnamese diacritics support."""
    font_paths_to_try = [
        PRIMARY_FONT_PATH,
        Path("C:/Windows/Fonts/arialbd.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
        Path("C:/Windows/Fonts/tahomabd.ttf"),
        BASE_DIR / "fonts" / "BeVietnamPro-Bold.ttf",
    ]
    for fp in font_paths_to_try:
        if fp.exists():
            try:
                return ImageFont.truetype(str(fp), size=font_size)
            except Exception as exc:
                logger.warning(f"Could not load font {fp}: {exc}")
    return ImageFont.load_default()


def draw_pill_ribbon(draw: ImageDraw.ImageDraw, x1: int, y1: int, x2: int, y2: int, bg_color: tuple, text: str, font: ImageFont.ImageFont, text_color=(255, 255, 255, 255)):
    """Draw a modern rounded ribbon with centered Vietnamese text and drop shadow."""
    radius = (y2 - y1) // 2
    # Shadow
    draw.rounded_rectangle([x1 + 3, y1 + 4, x2 + 3, y2 + 4], radius=radius, fill=(0, 0, 0, 160))
    # Ribbon
    draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, fill=bg_color, outline=(255, 255, 255, 240), width=3)
    
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = x1 + (x2 - x1 - tw) // 2
    ty = y1 + (y2 - y1 - th) // 2 - int(th * 0.12)
    
    draw.text((tx + 2, ty + 2), text, font=font, fill=(0, 0, 0, 220))
    draw.text((tx, ty), text, font=font, fill=text_color)


def draw_vs_badge(img: Image.Image, cx: int, cy: int, size: int = 130):
    """Draw an energetic glowing 3D VS emblem in the center."""
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    
    r = size // 2
    draw.ellipse([cx - r - 12, cy - r - 10, cx + r + 12, cy + r + 14], fill=(0, 0, 0, 180))
    draw.ellipse([cx - r - 10, cy - r - 10, cx + r + 10, cy + r + 10], fill=(255, 102, 0, 220))
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 195, 0, 255), outline=(255, 255, 255, 255), width=5)
    draw.ellipse([cx - r + 6, cy - r + 6, cx + r - 6, cy + r - 6], outline=(230, 80, 0, 255), width=3)
    
    vs_font = get_font(int(size * 0.62))
    bbox = draw.textbbox((0, 0), "VS", font=vs_font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    tx = cx - tw // 2
    ty = cy - th // 2 - int(th * 0.15)
    
    draw.text((tx + 4, ty + 4), "VS", font=vs_font, fill=(60, 20, 0, 250))
    draw.text((tx, ty), "VS", font=vs_font, fill=(255, 255, 255, 255), stroke_width=4, stroke_fill=(210, 50, 0, 255))
    
    img.alpha_composite(overlay)


def apply_fittips_thumbnail_branding(
    bg_image_path: Path,
    output_image_path: Path,
    title_text: str = "",
    portrait_path: Path = None,
    logo_path: Path = None,
    layout_style: str = "text_left",
    topic_a: str = "",
    topic_b: str = ""
) -> bool:
    """
    Master Fittips Thumbnail Engine: Supports 9:16 Vertical & 16:9 Landscape.
    Ensures safe spacing between typography and presenter face.
    """
    if not bg_image_path.exists():
        logger.error(f"Thumbnail background not found: {bg_image_path}")
        return False

    try:
        bg = Image.open(bg_image_path).convert("RGBA")
        W, H = bg.size
        is_vertical = H > W

        # Parse topics if title contains "vs" or "VS"
        if not topic_a and not topic_b and title_text:
            parts = re.split(r"\s+[vV][sS]\s+|\s*\n\s*[vV][sS]\s*|\s*[vV][sS]\s*\n\s*", title_text.strip())
            if len(parts) >= 2:
                topic_a = parts[0].strip()
                topic_b = parts[1].strip()

        # 1. Soft ambient vignette on lower-left for text readability
        if is_vertical:
            grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            gdraw = ImageDraw.Draw(grad)
            for y_idx in range(int(H * 0.45), H):
                factor = (y_idx - int(H * 0.45)) / (H * 0.55)
                alpha = int(190 * factor)
                gdraw.rectangle([0, y_idx, int(W * 0.60), y_idx + 1], fill=(0, 0, 0, alpha))
            grad = grad.filter(ImageFilter.GaussianBlur(30))
            bg.alpha_composite(grad)

        # 2. Overlay Portrait (Shifted safely to the right margin)
        target_portrait = portrait_path if portrait_path is not None else DEFAULT_PORTRAIT_PATH
        if target_portrait and target_portrait.exists():
            try:
                portrait = Image.open(target_portrait).convert("RGBA")
                p_aspect = portrait.width / portrait.height

                if is_vertical:
                    p_h = int(H * 0.54)
                    p_w = int(p_h * p_aspect)
                    portrait = portrait.resize((p_w, p_h), Image.Resampling.LANCZOS)
                    p_y = H - p_h
                    p_x = W - p_w + int(W * 0.08) # Safe right alignment
                else:
                    p_h = int(H * 0.92)
                    p_w = int(p_h * p_aspect)
                    portrait = portrait.resize((p_w, p_h), Image.Resampling.LANCZOS)
                    p_y = H - p_h
                    p_x = W - p_w - int(W * 0.03) if layout_style == "text_left" else int(W * 0.03)
                
                bg.paste(portrait, (p_x, p_y), portrait)
                logger.info(f"Pasted portrait from {target_portrait}")
            except Exception as e:
                logger.warning(f"Failed to paste portrait: {e}")

        # 3. Draw Split Topic Ribbons & VS Badge if in Vertical 9:16 with comparison topics
        if is_vertical and (topic_a or topic_b):
            draw = ImageDraw.Draw(bg)
            ribbon_h = int(H * 0.052)
            ribbon_y = int(H * 0.095)
            ribbon_font = get_font(int(ribbon_h * 0.50))
            
            ta_text = (topic_a or "MỠ THỰC VẬT").upper()
            tb_text = (topic_b or "MỠ ĐỘNG VẬT").upper()
            
            draw_pill_ribbon(draw, int(W * 0.03), ribbon_y, int(W * 0.48), ribbon_y + ribbon_h, bg_color=COLOR_GREEN, text=ta_text, font=ribbon_font)
            draw_pill_ribbon(draw, int(W * 0.52), ribbon_y, int(W * 0.97), ribbon_y + ribbon_h, bg_color=COLOR_ORANGE, text=tb_text, font=ribbon_font)
            draw_vs_badge(bg, cx=W // 2, cy=int(H * 0.28), size=int(W * 0.17))

        # 4. Overlay Logo Fittips
        target_logo = logo_path or LOGO_PATH
        if target_logo and target_logo.exists():
            try:
                logo = Image.open(target_logo).convert("RGBA")
                logo_w = int(W * 0.14) if is_vertical else int(W * 0.09)
                aspect = logo.height / logo.width
                logo_h = int(logo_w * aspect)
                logo = logo.resize((logo_w, logo_h), Image.Resampling.LANCZOS)
                
                if is_vertical:
                    bg.paste(logo, (int(W * 0.03), int(H * 0.018)), logo)
                else:
                    bg.paste(logo, (int(W * 0.03), H - logo_h - int(W * 0.03)), logo)
                logger.info(f"Pasted logo from {target_logo}")
            except Exception as e:
                logger.warning(f"Failed to paste logo: {e}")

        # 5. Render Main Punchy Typography strictly in the Left 46% Zone
        draw = ImageDraw.Draw(bg)
        if is_vertical:
            text_x = int(W * 0.04)
            text_y = int(H * 0.50)
            max_text_w = int(W * 0.46) # Strict 46% width limit
            
            lines_info = [
                ("DÙNG", COLOR_WHITE, int(W * 0.110)),
                ("CÁI NÀO", COLOR_WHITE, int(W * 0.105)),
                ("TỐT HƠN?", COLOR_YELLOW, int(W * 0.108))
            ]
            
            curr_y = text_y
            for l_text, l_color, l_font_sz in lines_info:
                l_font = get_font(l_font_sz)
                bbox = draw.textbbox((0, 0), l_text, font=l_font)
                lw = bbox[2] - bbox[0]
                if lw > max_text_w:
                    scale = max_text_w / lw
                    l_font = get_font(int(l_font_sz * scale))
                    bbox = draw.textbbox((0, 0), l_text, font=l_font)
                    
                lh = bbox[3] - bbox[1]
                stroke_w = max(5, int(l_font_sz * 0.08))
                
                draw.text((text_x + 5, curr_y + 5), l_text, font=l_font, fill=(0, 0, 0, 250), stroke_width=stroke_w, stroke_fill=(0, 0, 0, 250))
                draw.text((text_x, curr_y), l_text, font=l_font, fill=l_color, stroke_width=stroke_w, stroke_fill=(20, 20, 20, 255))
                curr_y += lh + int(H * 0.015)

            # Feature Bullets
            bullets = ["Ít Calo Hơn?", "Tốt Cho Tim Mạch?", "Hỗ Trợ Giảm Mỡ?"]
            badge_y = curr_y + int(H * 0.025)
            b_font = get_font(int(W * 0.042))
            for idx, btext in enumerate(bullets):
                by = badge_y + idx * int(H * 0.042)
                icon_sz = int(W * 0.042)
                draw.ellipse([text_x, by, text_x + icon_sz, by + icon_sz], fill=COLOR_ORANGE, outline=(255, 255, 255, 255), width=2)
                draw.text((text_x + int(W * 0.055), by - 1), btext, font=b_font, fill=COLOR_WHITE, stroke_width=3, stroke_fill=(0, 0, 0, 220))

        # Save output image
        output_image_path.parent.mkdir(parents=True, exist_ok=True)
        bg.convert("RGB").save(output_image_path, "PNG", quality=95)
        logger.info(f"Successfully processed master thumbnail from {bg_image_path} to {output_image_path}")
        return True

    except Exception as exc:
        logger.error(f"Error processing thumbnail branding: {exc}", exc_info=True)
        return False


def process_thumbnail_branding(
    source_path: Path,
    dest_path: Path,
    title_text: str = "",
    topic_a: str = "",
    topic_b: str = "",
    portrait_path: Path = None,
    logo_path: Path = None,
) -> bool:
    """
    Standard idempotent branding helper:
    Reads clean source, writes to an atomic stage file, validates, and replaces dest_path.
    """
    if not source_path.exists():
        logger.error(f"Cannot brand thumbnail: source not found at {source_path}")
        return False

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    staging_file = dest_path.parent / f".{dest_path.name}.brand-stage-{uuid.uuid4().hex}"

    try:
        ok = apply_fittips_thumbnail_branding(
            bg_image_path=source_path,
            output_image_path=staging_file,
            title_text=title_text,
            topic_a=topic_a,
            topic_b=topic_b,
            portrait_path=portrait_path,
            logo_path=logo_path,
        )
        if not ok or not staging_file.exists():
            logger.error(f"Thumbnail branding generation failed for {source_path}")
            return False

        # Validate that output is a valid readable PNG
        with Image.open(staging_file) as test_img:
            test_img.verify()

        os.replace(staging_file, dest_path)
        logger.info(f"Atomically updated branded thumbnail from {source_path} to {dest_path}")
        return True
    except Exception as exc:
        logger.error(f"Failed to atomically process thumbnail branding: {exc}", exc_info=True)
        return False
    finally:
        if staging_file.exists():
            try:
                staging_file.unlink()
            except OSError:
                pass
