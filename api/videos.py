"""Videos API — list, get, delete."""
import json
import shutil
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.paths import VIDEOS_DIR, resolve_video_path
from api.pipeline import get_pipeline_lock

router = APIRouter()

PROMPT_FIELDS = ("thumbnail_prompt", "cta_prompt", "left_prompt", "right_prompt")


def _prompt_value(meta: dict, field: str) -> str:
    direct = meta.get(field)
    if direct is not None and str(direct).strip():
        return str(direct)
    nested = meta.get("image_prompts")
    if isinstance(nested, dict):
        short_name = field.removesuffix("_prompt")
        legacy_name = {"left": "card_left", "right": "card_right"}.get(short_name)
        candidates = (nested.get(field), nested.get(short_name), nested.get(legacy_name) if legacy_name else None)
        for value in candidates:
            if value is not None and str(value).strip():
                return str(value)
    return ""


# ── Helpers ───────────────────────────────────────────────────────────────────
def _video_info(slug: str, full: bool = False) -> Optional[dict]:
    try:
        vdir = resolve_video_path(slug, videos_root=VIDEOS_DIR)
    except ValueError:
        return None
    if not vdir.exists():
        return None

    meta: dict = {}
    meta_f = vdir / "meta.json"
    if meta_f.exists():
        try:
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
        except Exception:
            pass

    render_files: list[Path] = []
    renders_dir = vdir / "renders"
    if renders_dir.exists():
        render_files = list(renders_dir.glob("*.mp4"))
    renders = sorted(f.name for f in render_files)

    latest_file: Optional[Path] = None
    meta_latest = meta.get("latest_render_filename") or meta.get("latest_render")
    if isinstance(meta_latest, str) and meta_latest.strip():
        candidate = renders_dir / Path(meta_latest.replace("\\", "/")).name
        if candidate.is_file() and candidate.suffix.lower() == ".mp4":
            latest_file = candidate
    if latest_file is None and render_files:
        latest_file = max(render_files, key=lambda f: (f.stat().st_mtime_ns, f.name))

    # Thumbnail — ONLY thumbnail.png (no fallback to card-left)
    thumbnail = None
    thumb_file = vdir / "assets" / "thumbnail.png"
    if thumb_file.exists():
        thumbnail = f"/media/videos/{slug}/assets/thumbnail.png"

    info: dict = {
        "slug": slug,
        "name": meta.get("name", slug),
        "topic_a": meta.get("topic_a", ""),
        "topic_b": meta.get("topic_b", ""),
        "title_a": meta.get("title_a", ""),
        "title_b": meta.get("title_b", ""),
        "ghost_word": meta.get("ghost_word", ""),
        "hook_text": meta.get("hook_text", ""),
        "cta_text": meta.get("cta_text", ""),
        "duration": meta.get("duration", 40),
        "avatar_folder": meta.get("avatar_folder", ""),
        "tts_engine": meta.get("tts_engine", "gtts"),
        "bgm_file": meta.get("bgm_file", "bgm-energetic.mp3"),
        "thumbnail": thumbnail,
        "renders": renders,
        "latest_render": (
            f"/media/videos/{slug}/renders/{latest_file.name}" if latest_file else None
        ),
        "latest_render_filename": latest_file.name if latest_file else None,
        "master_render_filename": meta.get("master_render_filename"),
        "needs_fast_finalize": bool(meta.get("needs_fast_finalize", False)),
        "asset_revisions": meta.get("asset_revisions", {}),
        "rendered_asset_revisions": meta.get("rendered_asset_revisions", {}),
        "status": "rendered" if renders else "draft",
        "created_at": meta.get("created_at", ""),
        "line_count": meta.get("line_count", 12),
        "posted_fanpages": meta.get("posted_fanpages", []),
    }
    info.update({field: _prompt_value(meta, field) for field in PROMPT_FIELDS})

    if full:
        brief_f = vdir / "BRIEF.md"
        if brief_f.exists():
            info["brief"] = brief_f.read_text(encoding="utf-8")

        dur_f = vdir / "assets" / "vo" / "durations.json"
        if dur_f.exists():
            try:
                info["durations"] = json.loads(dur_f.read_text(encoding="utf-8"))
            except Exception:
                pass

        lines_f = vdir / "lines.json"
        if lines_f.exists():
            try:
                info["lines"] = json.loads(lines_f.read_text(encoding="utf-8"))
            except Exception:
                pass

        # Check processed avatars
        avatar_dir = vdir / "assets" / "avatar"
        if avatar_dir.exists():
            info["avatars"] = {
                p.stem: f"/media/videos/{slug}/assets/avatar/{p.name}"
                for p in avatar_dir.glob("*-transparent-v2.png")
            }

        # Scene images — scan for user-uploaded scene-{N}.png AND auto-generated scene-thumb-{N}.jpg
        # User uploads (scene-{N}.png) take priority over auto-generated thumbs.
        assets_dir = vdir / "assets"
        scene_images = {}
        # First pass: auto-generated thumbnails (lower priority)
        for p in sorted(assets_dir.glob("scene-thumb-*.jpg")):
            try:
                num = int(p.stem.split("-")[2])  # scene-thumb-1.jpg -> 1
                scene_images[num] = f"/media/videos/{slug}/assets/{p.name}"
            except (IndexError, ValueError):
                pass
        # Second pass: user-uploaded images override auto-generated
        for p in sorted(assets_dir.glob("scene-*.png")):
            try:
                num = int(p.stem.split("-")[1])  # scene-1.png -> 1
                scene_images[num] = f"/media/videos/{slug}/assets/{p.name}"
            except (IndexError, ValueError):
                pass
        if scene_images:
            info["scene_images"] = scene_images

    return info


# ── Endpoints ─────────────────────────────────────────────────────────────────
@router.get("")
def list_videos():
    if not VIDEOS_DIR.exists():
        return []
    results = []
    for d in sorted(VIDEOS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if d.is_dir() and not d.name.startswith("."):
            info = _video_info(d.name)
            if info:
                results.append(info)
    return results


@router.get("/{slug}")
def get_video(slug: str):
    info = _video_info(slug, full=True)
    if not info:
        raise HTTPException(404, "Video not found")
    return info


@router.delete("/{slug}")
async def delete_video(slug: str):
    try:
        vdir = resolve_video_path(slug, videos_root=VIDEOS_DIR)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not vdir.exists():
        raise HTTPException(404, "Video not found")
    lock = get_pipeline_lock(slug)
    if lock.locked():
        raise HTTPException(409, "Video đang được xử lý; không thể xóa lúc này")
    async with lock:
        if not vdir.exists():
            raise HTTPException(404, "Video not found")
        shutil.rmtree(vdir)
    return {"status": "deleted", "slug": slug}


class LineUpdate(BaseModel):
    text: str


@router.patch("/{slug}/lines/{line_num}")
def update_line(slug: str, line_num: int, body: LineUpdate):
    """Update script text for a single line in lines.json."""
    try:
        vdir = resolve_video_path(slug, videos_root=VIDEOS_DIR)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    lines_f = vdir / "lines.json"
    if not lines_f.exists():
        raise HTTPException(404, "lines.json not found")

    lines = json.loads(lines_f.read_text(encoding="utf-8"))
    found = False
    for line in lines:
        if line.get("id") == line_num:
            line["text"] = body.text
            found = True
            break
    if not found:
        raise HTTPException(404, f"Line {line_num} not found")

    lines_f.write_text(json.dumps(lines, ensure_ascii=False, indent=2), encoding="utf-8")

    # Also update line count in meta.json
    meta_f = vdir / "meta.json"
    if meta_f.exists():
        try:
            meta = json.loads(meta_f.read_text(encoding="utf-8"))
            meta["line_count"] = len(lines)
            meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    return {"status": "updated", "line_num": line_num, "text": body.text}
