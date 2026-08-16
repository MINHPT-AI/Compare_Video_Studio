"""
Migration script — Copy data from old repo structure into webapp/data/.

Run ONCE from the repo root:
    python webapp/migrate.py

This script COPIES (not moves) data, so the original repo stays intact.
After verifying the webapp works standalone, you can delete the old data manually.
"""
import shutil
import sys
from pathlib import Path

WEBAPP_DIR = Path(__file__).parent.resolve()
REPO_ROOT = WEBAPP_DIR.parent  # auto-compare-video-main/

# Target dirs inside webapp/
DATA_DIR = WEBAPP_DIR / "data"
VIDEOS_DIR = DATA_DIR / "videos"
AVATARS_DIR = DATA_DIR / "avatars"
MUSIC_DIR = DATA_DIR / "music"
CONTENT_DIR = DATA_DIR / "content"
SCRIPTS_DIR = WEBAPP_DIR / "scripts"
TEMPLATES_DIR = WEBAPP_DIR / "templates"

# Source dirs in old repo
OLD_VIDEOS = REPO_ROOT / "videos"
OLD_AVATARS = REPO_ROOT / "asset" / "Avatar"
OLD_MUSIC = REPO_ROOT / "asset" / "music"
OLD_CONTENT = REPO_ROOT / "content_creator"
OLD_SCRIPTS = REPO_ROOT / ".agents" / "skills" / "create-compare-video" / "scripts"
OLD_TEMPLATES = REPO_ROOT / ".agents" / "skills" / "create-compare-video" / "templates"
OLD_ENV = REPO_ROOT / ".env"

# Pipeline scripts that webapp actually uses
NEEDED_SCRIPTS = ["gen_vo.py", "speedup_vo.py", "process_avatars.py"]


def copy_dir(src: Path, dst: Path, label: str):
    """Copy a directory tree, skipping if destination already has content."""
    if not src.exists():
        print(f"  ⏭  {label}: nguồn không tồn tại ({src})")
        return
    dst.mkdir(parents=True, exist_ok=True)
    existing = list(dst.iterdir()) if dst.exists() else []
    if existing:
        print(f"  ⚠  {label}: đích đã có {len(existing)} items, merge thêm...")
    count = 0
    for item in src.iterdir():
        target = dst / item.name
        if target.exists():
            continue  # skip already-copied items
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)
        count += 1
    print(f"  ✅ {label}: copied {count} items → {dst}")


def copy_file(src: Path, dst: Path, label: str):
    """Copy a single file."""
    if not src.exists():
        print(f"  ⏭  {label}: nguồn không tồn tại ({src})")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        print(f"  ⚠  {label}: đích đã tồn tại, bỏ qua")
        return
    shutil.copy2(src, dst)
    print(f"  ✅ {label}: {src.name} → {dst}")


def main():
    print("=" * 60)
    print("  Migration: auto-compare-video-main → webapp/data")
    print("=" * 60)
    print(f"  Repo root: {REPO_ROOT}")
    print(f"  Webapp dir: {WEBAPP_DIR}")
    print()

    # 1. Videos
    print("[1/7] Videos...")
    copy_dir(OLD_VIDEOS, VIDEOS_DIR, "videos")

    # 2. Avatars
    print("[2/7] Avatars...")
    copy_dir(OLD_AVATARS, AVATARS_DIR, "avatars")

    # 3. Music
    print("[3/7] Music...")
    copy_dir(OLD_MUSIC, MUSIC_DIR, "music")

    # 4. Content (CSV database)
    print("[4/7] Content database...")
    CONTENT_DIR.mkdir(parents=True, exist_ok=True)
    csv_src = OLD_CONTENT / "database.csv"
    copy_file(csv_src, CONTENT_DIR / "database.csv", "database.csv")
    # Also copy script files referenced by CSV
    for subdir in ["nutrition", "workout", "business"]:
        src_scripts = OLD_CONTENT / subdir
        if src_scripts.exists():
            copy_dir(src_scripts, CONTENT_DIR / subdir, f"content/{subdir}")

    # 5. Pipeline scripts
    print("[5/7] Pipeline scripts...")
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for script_name in NEEDED_SCRIPTS:
        copy_file(OLD_SCRIPTS / script_name, SCRIPTS_DIR / script_name, script_name)

    # 6. Templates
    print("[6/7] HyperFrames templates...")
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    if OLD_TEMPLATES.exists():
        for item in OLD_TEMPLATES.iterdir():
            target = TEMPLATES_DIR / item.name
            if target.exists():
                continue
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
        print(f"  ✅ templates: → {TEMPLATES_DIR}")
    else:
        print(f"  ⏭  templates: nguồn không tồn tại")

    # 7. .env
    print("[7/7] .env file...")
    copy_file(OLD_ENV, WEBAPP_DIR / ".env", ".env")

    print()
    print("=" * 60)
    print("  Migration hoàn tất!")
    print("  Khởi động: python webapp/server.py")
    print("=" * 60)


if __name__ == "__main__":
    main()
