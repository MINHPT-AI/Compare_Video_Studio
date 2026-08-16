import sys
from pathlib import Path

# Add parent dir to path so we can import thumbnail_processor
sys.path.append(str(Path(__file__).parent.parent))

from api.thumbnail_processor import apply_fittips_thumbnail_branding

def run_test():
    base_dir = Path(__file__).parent.parent
    # The generated image path:
    bg_path = Path(r"C:\Users\Admin\.gemini\antigravity-ide\brain\351edafd-edd4-4a61-ba7a-898b348ba11d\test_bg_1786763309138.jpg")
    portrait_path = base_dir / "data" / "references" / "portraits" / "dummy_portrait.png"
    output_path = base_dir / "data" / "output_test_thumbnail.png"
    
    title = "CÁCH TĂNG CƠ GIẢM MỠ\nHIỆU QUẢ TRONG 30 NGÀY"
    
    print(f"Testing with layout: text_left")
    success = apply_fittips_thumbnail_branding(
        bg_image_path=bg_path,
        output_image_path=output_path,
        title_text=title,
        portrait_path=portrait_path,
        layout_style="text_left"
    )
    
    if success:
        print(f"Success! Output saved to: {output_path}")
    else:
        print("Failed to generate thumbnail.")

if __name__ == "__main__":
    run_test()
