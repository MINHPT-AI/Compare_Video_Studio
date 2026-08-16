"""Schedule API — auto-post DONE videos to connected Facebook Fanpages.

No background worker exists in this app (it only runs while the user has it
open), so:
  - "immediate"  → calls the Graph API right now, published=true.
  - "scheduled"  → calls the Graph API right now too, but with published=false
                   + scheduled_publish_time — Facebook itself holds and fires
                   the post later. Nothing here waits.
"""
import json
import uuid
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.facebook_client import FacebookAPIError, cancel_video, update_scheduled_time, upload_video
from api.fanpages import get_decrypted_token, read_fanpages
from api.paths import SCHEDULE_FILE, VIDEOS_DIR, get_schedule_lock
from api.pipeline import get_pipeline_lock
from api.video_deletion import is_delete_pending

router = APIRouter()

MIN_LEAD_MINUTES = 10
MAX_LEAD_DAYS = 75
FACEBOOK_MEDIA_LOCK_NOTICE = (
    "Video đã được tải lên Facebook ngay khi tạo lịch. Thay Thumbnail/CTA hoặc Fast Finalize "
    "sau đó chỉ cập nhật MP4 cục bộ, không thay thế video đã nằm trong lịch Facebook."
)


class ScheduleMediaConflict(RuntimeError):
    """The local video changed or is busy at the Facebook hand-off boundary."""


def _serialized_schedule_mutation(func):
    """Keep every schedule read-modify-write transaction mutually exclusive."""
    @wraps(func)
    async def wrapped(*args, **kwargs):
        async with get_schedule_lock():
            return await func(*args, **kwargs)
    return wrapped


async def _upload_current_render(
    *, video_slug: str, page_id: str, access_token: str, caption: str,
    published: bool, scheduled_unix: Optional[int], mark_posted_fanpage_id: Optional[str] = None,
) -> tuple[dict, Path]:
    """Hold the shared project lock from final validation through upload."""
    lock = get_pipeline_lock(video_slug)
    if lock.locked():
        raise ScheduleMediaConflict("Video đang được xử lý; chưa thể đăng lên Facebook")
    async with lock:
        render_path = _latest_render(video_slug)
        if not render_path:
            raise ScheduleMediaConflict("Video chưa có file render (.mp4)")
        fresh_meta = _load_video_meta(video_slug)
        if fresh_meta is None:
            raise ScheduleMediaConflict("Không thể kiểm tra trạng thái MP4 ngay trước khi đăng")
        if fresh_meta.get("needs_fast_finalize"):
            raise ScheduleMediaConflict(
                "MP4 đang dùng Thumbnail/CTA cũ; hãy chạy Cập nhật MP4 nhanh trước khi đăng"
            )
        result = await upload_video(
            page_id=page_id,
            access_token=access_token,
            file_path=render_path,
            caption=caption,
            published=published,
            scheduled_unix=scheduled_unix,
        )
        if mark_posted_fanpage_id:
            _mark_posted(video_slug, mark_posted_fanpage_id)
        return result, render_path


# ── Store helpers ─────────────────────────────────────────────────────────────
def read_schedule() -> list[dict]:
    if not SCHEDULE_FILE.exists():
        return []
    try:
        return json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def write_schedule(rows: list[dict]) -> None:
    SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULE_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


# ── Video helpers ─────────────────────────────────────────────────────────────
def _load_video_meta(slug: str) -> Optional[dict]:
    vdir = VIDEOS_DIR / slug
    meta_f = vdir / "meta.json"
    if not meta_f.exists():
        return None
    try:
        return json.loads(meta_f.read_text(encoding="utf-8"))
    except Exception:
        return None


def _latest_render(slug: str) -> Optional[Path]:
    renders_dir = VIDEOS_DIR / slug / "renders"
    if not renders_dir.exists():
        return None
    meta = _load_video_meta(slug) or {}
    latest_name = meta.get("latest_render_filename") or meta.get("latest_render")
    if isinstance(latest_name, str) and latest_name.strip():
        candidate = renders_dir / Path(latest_name.replace("\\", "/")).name
        if candidate.is_file() and candidate.suffix.lower() == ".mp4":
            return candidate
    files = list(renders_dir.glob("*.mp4"))
    return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name)) if files else None


def _done_videos_oldest_first() -> list[dict]:
    """All DONE (status == rendered) videos, oldest-created first — the 'hàng đợi tự động'."""
    if not VIDEOS_DIR.exists():
        return []
    out = []
    for d in sorted(VIDEOS_DIR.iterdir(), key=lambda x: x.stat().st_mtime):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if is_delete_pending(d):
            continue
        meta = _load_video_meta(d.name) or {}
        # Never upload a stale MP4 after the user has replaced Thumbnail/CTA.
        # The video becomes publishable again after Fast Finalize clears this flag.
        if meta.get("needs_fast_finalize"):
            continue
        if not _latest_render(d.name):
            continue
        thumb = d / "assets" / "thumbnail.png"
        out.append({
            "slug": d.name,
            "topic_a": meta.get("topic_a", ""),
            "topic_b": meta.get("topic_b", ""),
            "hook_text": meta.get("hook_text", ""),
            "cta_text": meta.get("cta_text", ""),
            "thumbnail": f"/media/videos/{d.name}/assets/thumbnail.png" if thumb.exists() else None,
            "posted_fanpages": meta.get("posted_fanpages", []),
        })
    return out


def _mark_posted(slug: str, fanpage_id: str) -> None:
    meta_f = VIDEOS_DIR / slug / "meta.json"
    if not meta_f.exists():
        return
    try:
        meta = json.loads(meta_f.read_text(encoding="utf-8"))
    except Exception:
        return
    posted = set(meta.get("posted_fanpages", []))
    posted.add(fanpage_id)
    meta["posted_fanpages"] = sorted(posted)
    meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _default_caption(meta: dict) -> str:
    """Hook + CTA of the video, exactly as written during 'Tạo Video Mới' — no AI rewrite,
    the tone/style was already locked in at video-creation time."""
    hook = meta.get("hook_text", "").strip()
    cta = meta.get("cta_text", "").strip()
    return "\n".join(p for p in (hook, cta) if p)


# ── GET /sources ────────────────────────────────────────────────────────────
@router.get("/sources")
def get_sources():
    return _done_videos_oldest_first()


# ── GET / (status table) ───────────────────────────────────────────────────
@router.get("")
def list_schedule():
    rows = []
    for source in read_schedule():
        row = dict(source)
        if row.get("trang_thai") == "scheduled" and row.get("facebook_post_id"):
            row["media_locked_on_facebook"] = True
            row["media_version_notice"] = FACEBOOK_MEDIA_LOCK_NOTICE
        rows.append(row)
    return sorted(rows, key=lambda r: r.get("thoi_gian_du_kien", ""), reverse=True)


# ── POST /activate ──────────────────────────────────────────────────────────
class TimeSlot(BaseModel):
    hour: int
    minute: int = 0


class ActivateReq(BaseModel):
    source_mode: str                       # "auto_queue" | "manual"
    video_slugs: Optional[list[str]] = None
    tags: Optional[dict[str, str]] = None  # slug -> tag (manual mode)
    fanpage_ids: list[str]
    distribution_mode: str                 # "same_video" | "round_robin"
    post_method: str                       # "immediate" | "scheduled"
    schedule_type: Optional[str] = None    # "weekly" | "fixed_date"
    weekdays: Optional[list[int]] = None   # 0=Mon..6=Sun
    fixed_dates: Optional[list[str]] = None  # "YYYY-MM-DD"
    time_slots: list[TimeSlot] = []
    weeks_ahead: int = 8
    comments_enabled: bool = False
    comments_order: str = "sequential"       # "sequential" | "random"
    comments_interval_minutes: int = 5
    comments_texts: list[str] = []           # 1-5 items when comments_enabled


def _build_video_pool(req: ActivateReq) -> list[dict]:
    if req.source_mode == "manual":
        if not req.video_slugs:
            raise HTTPException(400, "Chưa chọn video nào ở chế độ 'Chọn tay & gắn nhãn'")
        by_slug = {v["slug"]: v for v in _done_videos_oldest_first()}
        pool = []
        for slug in req.video_slugs:
            v = by_slug.get(slug)
            if not v:
                raise HTTPException(400, f"Video '{slug}' không tồn tại hoặc chưa DONE")
            pool.append(v)
        return pool
    # auto_queue
    pool = _done_videos_oldest_first()
    if not pool:
        raise HTTPException(400, "Không có video nào ở trạng thái DONE để đưa vào hàng đợi")
    return pool


def _resolve_occurrences(req: ActivateReq) -> list[datetime]:
    """Concrete future datetimes (UTC) this activation should generate. Empty list = immediate mode."""
    if req.post_method == "immediate":
        return [datetime.now(timezone.utc)]

    if not req.time_slots:
        raise HTTPException(400, "Cần ít nhất 1 khung giờ đăng")

    dates: list[datetime.date] = []
    if req.schedule_type == "weekly":
        if not req.weekdays:
            raise HTTPException(400, "Chưa chọn Thứ nào cho lịch lặp lại theo tuần")
        weeks = max(1, min(10, req.weeks_ahead or 8))
        today = datetime.now(timezone.utc).date()
        monday = today - timedelta(days=today.weekday())
        for w in range(weeks):
            for wd in req.weekdays:
                dates.append(monday + timedelta(days=wd, weeks=w))
    elif req.schedule_type == "fixed_date":
        if not req.fixed_dates:
            raise HTTPException(400, "Chưa chọn Ngày cố định nào")
        for d in req.fixed_dates:
            dates.append(datetime.strptime(d, "%Y-%m-%d").date())
    else:
        raise HTTPException(400, "Thiếu chế độ lịch (Lặp lại theo tuần / Ngày cố định)")

    occurrences = []
    for d in dates:
        for slot in req.time_slots:
            occurrences.append(datetime(d.year, d.month, d.day, slot.hour, slot.minute, tzinfo=timezone.utc))
    return sorted(occurrences)


def _validate_lead_time(dt: datetime) -> Optional[str]:
    now = datetime.now(timezone.utc)
    if dt < now + timedelta(minutes=MIN_LEAD_MINUTES):
        return f"Giờ hẹn phải cách hiện tại tối thiểu {MIN_LEAD_MINUTES} phút"
    if dt > now + timedelta(days=MAX_LEAD_DAYS):
        return f"Giờ hẹn không được vượt quá {MAX_LEAD_DAYS} ngày kể từ bây giờ (giới hạn của Facebook)"
    return None


def _find_lead_time_violation(occurrences: list[datetime]) -> Optional[str]:
    """Checks the WHOLE batch of resolved occurrences up front. Returns a clear, actionable
    message if any occurrence breaks Facebook's real scheduling window (10min–75d), or None
    if the batch is entirely valid. Activation must be refused outright on any violation —
    never silently drop the offending occurrences and post the rest."""
    if not occurrences:
        return None
    now = datetime.now(timezone.utc)
    if any(o > now + timedelta(days=MAX_LEAD_DAYS) for o in occurrences):
        return (f"Một số mốc giờ trong lịch vượt quá {MAX_LEAD_DAYS} ngày cho phép của Facebook, "
                "vui lòng giảm số tuần lặp lại.")
    if any(o < now + timedelta(minutes=MIN_LEAD_MINUTES) for o in occurrences):
        return (f"Một số mốc giờ trong lịch cách hiện tại chưa đủ {MIN_LEAD_MINUTES} phút, "
                "vui lòng chọn khung giờ xa hơn.")
    return None


@router.post("/activate")
@_serialized_schedule_mutation
async def activate_schedule(req: ActivateReq):
    fanpages = {f["id"]: f for f in read_fanpages()}
    missing = [fid for fid in req.fanpage_ids if fid not in fanpages]
    if missing:
        raise HTTPException(400, f"Fanpage không tồn tại: {', '.join(missing)}")
    if not req.fanpage_ids:
        raise HTTPException(400, "Chưa chọn Fanpage nào")

    comments_config = None
    if req.comments_enabled:
        texts = [t.strip() for t in req.comments_texts if t.strip()]
        if not texts:
            raise HTTPException(400, "Đã bật tự động comment nhưng chưa nhập nội dung comment nào")
        if len(texts) > 5:
            raise HTTPException(400, "Tối đa 5 comment tự động mỗi bài")
        comments_config = {
            "order": req.comments_order if req.comments_order in ("sequential", "random") else "sequential",
            "interval_minutes": max(1, min(60, req.comments_interval_minutes or 5)),
            "texts": texts,
        }

    pool = _build_video_pool(req)
    occurrences = _resolve_occurrences(req)

    if req.post_method == "scheduled":
        violation = _find_lead_time_violation(occurrences)
        if violation:
            raise HTTPException(400, violation)

    rows = read_schedule()
    created, failed = [], []

    # Global cursor for round_robin so distinct videos are handed out in order.
    pool_cursor = 0

    def _next_video_for(fanpage_id: str) -> Optional[dict]:
        nonlocal pool_cursor
        start = pool_cursor
        n = len(pool)
        for i in range(n):
            candidate = pool[(start + i) % n]
            if req.source_mode == "auto_queue" and fanpage_id in candidate.get("posted_fanpages", []):
                continue
            pool_cursor = (start + i + 1) % n
            return candidate
        return None

    def _pick_same_video() -> Optional[dict]:
        """First video in the pool not yet posted to EVERY selected fanpage (dedupe, auto_queue only)."""
        if req.source_mode != "auto_queue":
            return pool[0] if pool else None
        target = set(req.fanpage_ids)
        for v in pool:
            if not target.issubset(set(v.get("posted_fanpages", []))):
                return v
        return None  # every video already posted to all selected fanpages

    same_video = _pick_same_video() if req.distribution_mode == "same_video" else None

    for fanpage_id in req.fanpage_ids:
        fanpage = fanpages[fanpage_id]
        token = get_decrypted_token(fanpage_id)
        if not token:
            failed.append({"fanpage_id": fanpage_id, "reason": "Không giải mã được Access Token"})
            continue

        for occ in occurrences:
            if req.distribution_mode == "same_video":
                video = same_video
            else:
                video = _next_video_for(fanpage_id)

            row_id = str(uuid.uuid4())
            base_row = {
                "id": row_id,
                "fanpage_id": fanpage_id,
                "fanpage_name": fanpage["ten_hien_thi"],
                "cach_dang": "immediate" if req.post_method == "immediate" else "scheduled",
                "thoi_gian_du_kien": occ.isoformat(),
                "facebook_post_id": None,
                "loi": None,
                "tag": (req.tags or {}).get(video["slug"]) if video and req.source_mode == "manual" else None,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "comments_enabled": comments_config is not None,
                "comments_config": comments_config,
                # None = not yet initialized; comment_scheduler.py builds the actual queue
                # once this row is confirmed 'posted' (no comment is fired from here).
                "comments": None,
            }

            if not video:
                rows.append({**base_row, "video_slug": None, "video_topic": None,
                             "trang_thai": "failed",
                             "loi": "Hết video trong hàng đợi (không đủ video DONE để phân bổ)"})
                failed.append({"fanpage_id": fanpage_id, "reason": "Hết video trong hàng đợi"})
                continue

            base_row["video_slug"] = video["slug"]
            base_row["video_topic"] = f"{video['topic_a']} vs {video['topic_b']}"

            meta = _load_video_meta(video["slug"]) or {}
            caption = _default_caption(meta)

            render_path = _latest_render(video["slug"])
            if not render_path:
                rows.append({**base_row, "trang_thai": "failed", "loi": "Video chưa có file render (.mp4)"})
                failed.append({"fanpage_id": fanpage_id, "reason": "Video chưa có file render"})
                continue

            try:
                result, render_path = await _upload_current_render(
                    video_slug=video["slug"],
                    page_id=fanpage["page_id"],
                    access_token=token,
                    caption=caption,
                    published=(req.post_method == "immediate"),
                    scheduled_unix=int(occ.timestamp()) if req.post_method == "scheduled" else None,
                    mark_posted_fanpage_id=fanpage_id,
                )
                success_row = {
                    **base_row,
                    "trang_thai": "posted" if req.post_method == "immediate" else "scheduled",
                    "facebook_post_id": result["video_id"],
                    "uploaded_render_filename": render_path.name,
                    "media_locked_on_facebook": req.post_method == "scheduled",
                }
                if req.post_method == "scheduled":
                    success_row["media_version_notice"] = FACEBOOK_MEDIA_LOCK_NOTICE
                rows.append(success_row)
                created.append(row_id)
            except ScheduleMediaConflict as e:
                rows.append({**base_row, "trang_thai": "failed", "loi": str(e)})
                failed.append({"fanpage_id": fanpage_id, "reason": str(e)})
            except FacebookAPIError as e:
                rows.append({**base_row, "trang_thai": "failed", "loi": str(e)})
                failed.append({"fanpage_id": fanpage_id, "reason": str(e)})

    write_schedule(rows)
    response = {"created": len(created), "failed": len(failed), "failures": failed}
    if req.post_method == "scheduled":
        response["media_version_notice"] = FACEBOOK_MEDIA_LOCK_NOTICE
    return response


# ── PUT /{id} — edit time ──────────────────────────────────────────────────
class EditTimeIn(BaseModel):
    thoi_gian_du_kien: str  # ISO datetime


@router.put("/{schedule_id}")
@_serialized_schedule_mutation
async def edit_schedule_time(schedule_id: str, req: EditTimeIn):
    rows = read_schedule()
    row = next((r for r in rows if r["id"] == schedule_id), None)
    if not row:
        raise HTTPException(404, "Lịch đăng không tồn tại")
    if row["trang_thai"] == "posted":
        raise HTTPException(400, "Bài đã đăng thật rồi, không thể sửa giờ")

    new_dt = datetime.fromisoformat(req.thoi_gian_du_kien)
    if new_dt.tzinfo is None:
        new_dt = new_dt.replace(tzinfo=timezone.utc)
    lead_error = _validate_lead_time(new_dt)
    if lead_error:
        raise HTTPException(400, lead_error)

    if row.get("facebook_post_id"):
        fanpage = next((f for f in read_fanpages() if f["id"] == row["fanpage_id"]), None)
        token = get_decrypted_token(row["fanpage_id"]) if fanpage else None
        if not token:
            raise HTTPException(400, "Không tìm thấy Access Token của Fanpage để cập nhật lịch trên Facebook")
        try:
            await update_scheduled_time(row["facebook_post_id"], token, int(new_dt.timestamp()))
        except FacebookAPIError as e:
            raise HTTPException(400, str(e))

    row["thoi_gian_du_kien"] = new_dt.isoformat()
    row["trang_thai"] = "scheduled"
    row["loi"] = None
    if row.get("facebook_post_id"):
        row["media_locked_on_facebook"] = True
        row["media_version_notice"] = (
            "Chỉ giờ đăng được cập nhật; hệ thống không tải lại MP4. "
            + FACEBOOK_MEDIA_LOCK_NOTICE
        )
    write_schedule(rows)
    return row


# ── DELETE /{id} ────────────────────────────────────────────────────────────
@router.delete("/{schedule_id}")
@_serialized_schedule_mutation
async def delete_schedule_row(schedule_id: str):
    rows = read_schedule()
    row = next((r for r in rows if r["id"] == schedule_id), None)
    if not row:
        raise HTTPException(404, "Lịch đăng không tồn tại")

    if row.get("trang_thai") == "scheduled" and row.get("facebook_post_id"):
        token = get_decrypted_token(row["fanpage_id"])
        if token:
            await cancel_video(row["facebook_post_id"], token)  # best-effort

    write_schedule([r for r in rows if r["id"] != schedule_id])
    return {"status": "deleted", "id": schedule_id}
