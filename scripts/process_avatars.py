"""
Process avatar photos: remove white/light background, crop to content, clean edges.
Outputs 5 standard poses for video composition.

Usage:
  python process_avatars.py --avatar-dir "asset/Avatar/Orange Colour Avatar" --output-dir "videos/<slug>/assets/avatar"

CRITICAL: Avatar filenames MUST follow the standardized naming convention:
  - pose-left.*   = hand pointing to LEFT side of screen  → point-left.png
  - pose-right.*  = hand pointing to RIGHT side of screen → point-right.png
  - pose-both.*   = both hands up                         → shrug.png
  - pose-neutral.* = neutral/crossed arms                 → neutral.png
  - pose-neutral-2.* = explain/open palm                  → explain.png

See: references/avatar-naming-convention.md
"""
import os
import sys
import argparse
from pathlib import Path
from PIL import Image, ImageFilter

sys.stdout.reconfigure(encoding='utf-8')

# Standardized pose mapping: source filename prefix → output pose name
# pose-<screen direction> → point-<screen direction>
DEFAULT_MAPPING = {
    "pose-left":      "point-left",      # Tay chỉ về TRÁI màn hình → card bên TRÁI
    "pose-right":     "point-right",     # Tay chỉ về PHẢI màn hình → card bên PHẢI
    "pose-both":      "shrug",           # Giơ 2 tay
    "pose-neutral-2": "explain",         # Chắp tay / giải thích (biến thể 2)
    "pose-neutral":   "neutral",         # Khoanh tay trung lập
}

ASSET_SUFFIX = "-transparent-v2"
BG_THRESHOLD = 215  # Pixels with R,G,B all >= this are considered background


def find_source_file(avatar_dir, prefix):
    """Find source file matching prefix with any image extension."""
    for ext in ['.png', '.jpg', '.jpeg']:
        path = os.path.join(avatar_dir, f"{prefix}{ext}")
        if os.path.exists(path):
            return path
    # Also try numbered variants (pose-left-2, etc.)
    return None


def remove_background(img):
    """Remove white/light background from image."""
    img = img.convert("RGBA")
    width, height = img.size
    pixels = img.load()

    newData = []
    for y in range(height):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            is_white = (r >= BG_THRESHOLD) and (g >= BG_THRESHOLD) and (b >= BG_THRESHOLD)
            if is_white:
                newData.append((255, 255, 255, 0))
            else:
                newData.append((r, g, b, 255))

    img.putdata(newData)
    return img


def crop_and_clean(img):
    """Crop to bounding box and clean alpha edges."""
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)

    # Clean jagged alpha edges
    clean_alpha = img.getchannel("A").filter(ImageFilter.MinFilter(3))
    img.putalpha(clean_alpha)
    return img


def verify_pointing_direction(img, pose_name):
    """Verify that pointing direction matches filename.
    Returns True if correct, False if swapped."""
    if pose_name not in ("point-left", "point-right"):
        return True  # Only verify pointing poses

    width, height = img.size
    pixels = img.load()

    # Find highest non-transparent pixel (likely the pointing finger)
    highest_y = height
    highest_x = 0
    for y in range(int(height * 0.4)):
        for x in range(width):
            r, g, b, a = pixels[x, y]
            if a > 50:
                if y < highest_y:
                    highest_y = y
                    highest_x = x

    center = width / 2
    detected_side = "left" if highest_x < center else "right"
    expected_side = "left" if pose_name == "point-left" else "right"

    if detected_side != expected_side:
        print(f"  WARNING: {pose_name} has finger at x={highest_x} "
              f"(detected: {detected_side}, expected: {expected_side})")
        return False
    return True


def main():
    parser = argparse.ArgumentParser(description="Process avatar photos for video")
    parser.add_argument("--avatar-dir", required=True,
                        help="Path to source avatar folder (e.g., asset/Avatar/Orange Colour Avatar)")
    parser.add_argument("--output-dir", required=True,
                        help="Path to output directory (e.g., videos/<slug>/assets/avatar)")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    processed = {}
    needs_swap = []

    for prefix, pose_name in DEFAULT_MAPPING.items():
        src_path = find_source_file(args.avatar_dir, prefix)

        if not src_path:
            print(f"File not found for '{prefix}' in {args.avatar_dir}")
            print(f"  Available files: {os.listdir(args.avatar_dir)}")
            continue

        img = Image.open(src_path).convert("RGBA")
        img = remove_background(img)
        img = crop_and_clean(img)

        # Save both versions
        for dest_name in (f"{pose_name}.png", f"{pose_name}{ASSET_SUFFIX}.png"):
            dest_path = os.path.join(args.output_dir, dest_name)
            img.save(dest_path, "PNG")

        processed[pose_name] = img
        print(f"Processed {os.path.basename(src_path)} -> {pose_name}.png (Size: {img.size})")

        # Verify pointing direction
        if not verify_pointing_direction(img, pose_name):
            needs_swap.append(pose_name)

    # Auto-fix swapped pointing directions
    if "point-left" in needs_swap and "point-right" in needs_swap:
        print("\n  AUTO-FIX: Swapping point-left <-> point-right...")
        for suffix in ("", ASSET_SUFFIX):
            left_path = os.path.join(args.output_dir, f"point-left{suffix}.png")
            right_path = os.path.join(args.output_dir, f"point-right{suffix}.png")
            temp_path = os.path.join(args.output_dir, f"_temp_swap{suffix}.png")
            os.rename(left_path, temp_path)
            os.rename(right_path, left_path)
            os.rename(temp_path, right_path)
        print("  Swap complete! Pointing directions are now correct.")
    elif needs_swap:
        print(f"\n  WARNING: {needs_swap} may have incorrect direction.")
        print("  Please manually verify the avatar images.")

    print(f"\nAll avatars processed to: {args.output_dir}")


if __name__ == "__main__":
    main()
