"""Background comment scheduler — the only in-process polling loop in this app.

Facebook has no API to "post this comment N minutes after publish", so timing has to be
driven by us while the server process is running. Each tick:
  1. Detects when a 'scheduled' post has actually gone live on Facebook.
  2. Builds the ordered/shuffled comment queue for freshly-posted rows.
  3. Sends any comment whose scheduled_at time has passed.

Comments only fire while `python server.py` is running. If the app is closed, sending
resumes and catches up on all overdue comments the next time it's opened — nothing is
silently skipped.
"""
import asyncio
import random
from datetime import datetime, timedelta, timezone
from typing import Optional

from api.facebook_client import FacebookAPIError, check_post_published, post_comment
from api.fanpages import get_decrypted_token
from api.paths import get_schedule_lock
from api.schedule import read_schedule, write_schedule

POLL_INTERVAL_SECONDS = 30
# is_published / scheduled_publish_time are documented by Meta as unreliable on scheduled
# posts — if we still can't confirm publish this long after the due time, assume it fired.
PUBLISH_GRACE_PERIOD = timedelta(hours=1)


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _build_comment_queue(config: dict, published_at: datetime) -> list[dict]:
    texts = list(config.get("texts", []))
    if config.get("order") == "random":
        random.shuffle(texts)
    interval = timedelta(minutes=config.get("interval_minutes", 5))
    return [
        {
            "index": i,
            "text": text,
            "status": "pending",
            "scheduled_at": (published_at + i * interval).isoformat(),
            "sent_at": None,
            "facebook_comment_id": None,
            "error": None,
        }
        for i, text in enumerate(texts)
    ]


async def _detect_publish(row: dict, now: datetime) -> bool:
    """Returns True if this 'scheduled' row's status was flipped to 'posted'."""
    if row.get("trang_thai") != "scheduled" or not row.get("facebook_post_id"):
        return False
    due_at = _parse_iso(row.get("thoi_gian_du_kien"))
    if not due_at or now < due_at:
        return False

    token = get_decrypted_token(row.get("fanpage_id", ""))
    published = False
    if token:
        try:
            published = await check_post_published(row["facebook_post_id"], token)
        except FacebookAPIError:
            published = False

    if published or now >= due_at + PUBLISH_GRACE_PERIOD:
        row["trang_thai"] = "posted"
        return True
    return False


async def _send_due_comments(row: dict, now: datetime) -> bool:
    if row.get("trang_thai") != "posted" or not row.get("comments"):
        return False
    changed = False
    token = None
    for c in row["comments"]:
        if c["status"] != "pending":
            continue
        scheduled_at = _parse_iso(c.get("scheduled_at"))
        if not scheduled_at or now < scheduled_at:
            continue
        if token is None:
            token = get_decrypted_token(row.get("fanpage_id", "")) or ""
        if not token:
            c["status"], c["error"] = "failed", "Không giải mã được Access Token"
            changed = True
            continue
        try:
            c["facebook_comment_id"] = await post_comment(row["facebook_post_id"], token, c["text"])
            c["status"], c["sent_at"] = "sent", now.isoformat()
        except FacebookAPIError as e:
            c["status"], c["error"] = "failed", str(e)
        changed = True
    return changed


async def _tick() -> None:
    async with get_schedule_lock():
        rows = read_schedule()
        if not rows:
            return
        now = datetime.now(timezone.utc)
        changed = False

        for row in rows:
            if await _detect_publish(row, now):
                changed = True

            if row.get("trang_thai") == "posted" and row.get("comments_enabled") and row.get("comments") is None:
                config = row.get("comments_config")
                if config:
                    row["comments"] = _build_comment_queue(config, now)
                    changed = True

            if await _send_due_comments(row, now):
                changed = True

        if changed:
            write_schedule(rows)


async def run_scheduler_loop() -> None:
    """Runs forever. Started once via asyncio.create_task() on FastAPI startup (server.py)."""
    while True:
        try:
            await _tick()
        except Exception as e:
            # A single bad tick must never kill the whole background loop.
            print(f"[comment_scheduler] tick error: {e}")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
