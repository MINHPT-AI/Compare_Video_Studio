"""Videos API — list, get, delete."""
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Annotated, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from api.paths import SCHEDULE_FILE, VIDEOS_DIR, get_schedule_lock, resolve_video_path
from api.pipeline import get_pipeline_lock
from api.video_deletion import is_delete_pending, request_video_deletion

logger = logging.getLogger(__name__)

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
    if is_delete_pending(vdir):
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


def _created_sort_key(created_at: str, video_dir: Path) -> tuple[float, str]:
    raw = str(created_at or "").strip()
    if raw:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp(), video_dir.name
        except ValueError:
            pass
    try:
        return video_dir.stat().st_ctime_ns / 1_000_000_000, video_dir.name
    except OSError:
        return 0.0, video_dir.name


def _library_created_at(video_dir: Path) -> str:
    try:
        meta = json.loads((video_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(meta.get("created_at") or "") if isinstance(meta, dict) else ""


@router.get("/library")
def list_video_library(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 8,
):
    candidates: list[tuple[str, Path]] = []
    if VIDEOS_DIR.exists():
        for video_dir in VIDEOS_DIR.iterdir():
            if not video_dir.is_dir() or video_dir.name.startswith(".") or is_delete_pending(video_dir):
                continue
            candidates.append((_library_created_at(video_dir), video_dir))
    candidates.sort(key=lambda pair: _created_sort_key(pair[0], pair[1]), reverse=True)
    total = len(candidates)
    total_pages = max(1, (total + page_size - 1) // page_size)
    effective_page = min(page, total_pages)
    start = (effective_page - 1) * page_size
    page_items = []
    for _, video_dir in candidates[start:start + page_size]:
        info = _video_info(video_dir.name)
        if info:
            page_items.append(info)
    return {
        "items": page_items,
        "page": effective_page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


@router.get("/{slug}")
def get_video(slug: str):
    info = _video_info(slug, full=True)
    if not info:
        raise HTTPException(404, "Video not found")
    return info


@router.delete("/{slug}")
async def delete_video(slug: str):
    try:
        vdir = resolve_video_path(slug, videos_root=VIDEOS_DIR, allow_pending_delete=True)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not vdir.exists():
        raise HTTPException(404, "Video not found")
    # Lock ordering is always schedule -> video. Schedule activation uses the same
    # ordering, so a Facebook upload cannot slip between this check and deletion.
    async with get_schedule_lock():
        lock = get_pipeline_lock(slug)
        if lock.locked():
            raise HTTPException(409, "Video đang được xử lý; không thể xóa lúc này")
        async with lock:
            if not vdir.exists():
                raise HTTPException(404, "Video not found")

            if SCHEDULE_FILE.exists():
                try:
                    rows = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    logger.exception("Cannot verify Facebook schedule before deleting video '%s'", slug)
                    raise HTTPException(
                        500,
                        "Không thể kiểm tra lịch đăng Facebook; video chưa được xóa."
                    ) from exc
                if not isinstance(rows, list):
                    raise HTTPException(500, "Dữ liệu lịch đăng Facebook không hợp lệ; video chưa được xóa.")
                active = any(
                    isinstance(row, dict)
                    and row.get("video_slug") == slug
                    and row.get("facebook_post_id")
                    and row.get("trang_thai") == "scheduled"
                    for row in rows
                )
                if active:
                    raise HTTPException(
                        409,
                        "Video đang có lịch đăng Facebook đang hoạt động. Vui lòng hủy lịch đăng bài trên Facebook trước khi xóa video."
                    )

            try:
                result = await request_video_deletion(vdir, VIDEOS_DIR, slug)
            except OSError as exc:
                logger.exception("Error removing video directory for '%s'", slug)
                raise HTTPException(
                    500,
                    "Lỗi hệ thống khi xóa thư mục video; vui lòng kiểm tra nhật ký máy chủ."
                ) from exc

    return JSONResponse(status_code=202 if result["pending"] else 200, content=result)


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
