"""Crash-safe logical deletion and deferred cleanup for video projects."""
import asyncio
import errno
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from api.paths import VIDEO_DELETE_MARKER, validate_video_slug


logger = logging.getLogger(__name__)

TRASH_DIR_NAME = ".trash"
REAPER_INTERVAL_SECONDS = 10
_DELETE_IO_LOCK = threading.Lock()


class VideoDeleteBusyError(RuntimeError):
    """The project could not yet be removed because an asset is locked."""


def is_delete_pending(video_dir: Path) -> bool:
    return os.path.lexists(video_dir / VIDEO_DELETE_MARKER)


def _remove_readonly(func, path, exc_info) -> None:
    error = exc_info[1]
    if not isinstance(error, PermissionError):
        raise error
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _is_retryable_delete_error(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) in (5, 32) or exc.errno in (errno.EBUSY, errno.EACCES)


def sync_safe_rmtree(path: Path, retries: int = 5, base_delay: float = 0.1) -> None:
    """Remove a directory, retrying only Windows sharing/access violations."""
    if not path.exists():
        return
    for attempt in range(retries):
        try:
            shutil.rmtree(path, onerror=_remove_readonly)
            if path.exists():
                raise PermissionError(errno.EACCES, "Directory still exists after removal", str(path))
            return
        except OSError as exc:
            if _is_retryable_delete_error(exc) and attempt < retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            if _is_retryable_delete_error(exc):
                raise VideoDeleteBusyError("Video assets are still locked") from exc
            raise


def _write_delete_marker(video_dir: Path, slug: str) -> None:
    marker = video_dir / VIDEO_DELETE_MARKER
    if marker.is_file() and _has_valid_delete_marker(video_dir):
        return
    stage = video_dir / f".{VIDEO_DELETE_MARKER}.stage-{uuid4().hex}"
    try:
        stage.write_text(json.dumps({
            "schema_version": 1,
            "slug": slug,
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(stage, marker)
    finally:
        try:
            stage.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not clean delete-marker stage %s", stage)


def _delete_marker_payload(video_dir: Path) -> dict | None:
    marker = video_dir / VIDEO_DELETE_MARKER
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not (
        isinstance(payload, dict)
        and payload.get("schema_version") == 1
        and isinstance(payload.get("slug"), str)
        and isinstance(payload.get("requested_at"), str)
    ):
        return None
    try:
        validate_video_slug(payload["slug"])
        datetime.fromisoformat(payload["requested_at"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    return payload


def _has_valid_delete_marker(video_dir: Path, expected_slug: str | None = None) -> bool:
    payload = _delete_marker_payload(video_dir)
    return payload is not None and payload.get("slug") == (expected_slug or video_dir.name)


def _is_owned_trash_target(target: Path, trash_root: Path) -> bool:
    if target.is_symlink() or not target.is_dir():
        return False
    try:
        target.resolve().relative_to(trash_root.resolve())
    except ValueError:
        return False
    payload = _delete_marker_payload(target)
    slug = str(payload.get("slug") if payload else "")
    return bool(slug) and re.fullmatch(rf"{re.escape(slug)}-[0-9a-f]{{32}}", target.name) is not None


def _move_to_trash(video_dir: Path, videos_root: Path) -> Path:
    trash_root = videos_root / TRASH_DIR_NAME
    trash_root.mkdir(parents=True, exist_ok=True)
    target = trash_root / f"{video_dir.name}-{uuid4().hex}"
    os.replace(video_dir, target)
    return target


def _commit_and_cleanup(video_dir: Path, videos_root: Path, slug: str) -> dict:
    """Commit logical deletion, then best-effort physical cleanup."""
    with _DELETE_IO_LOCK:
        _write_delete_marker(video_dir, slug)
        cleanup_target = video_dir
        try:
            cleanup_target = _move_to_trash(video_dir, videos_root)
        except OSError as exc:
            logger.info("Video '%s' remains tombstoned until its handles close: %s", slug, exc)

        try:
            sync_safe_rmtree(cleanup_target)
            return {"status": "deleted", "slug": slug, "pending": False}
        except (OSError, VideoDeleteBusyError) as exc:
            logger.info("Deferred cleanup scheduled for video '%s': %s", slug, exc)
            return {"status": "deletion_pending", "slug": slug, "pending": True}


async def request_video_deletion(video_dir: Path, videos_root: Path, slug: str) -> dict:
    return await asyncio.to_thread(_commit_and_cleanup, video_dir, videos_root, slug)


def _sweep_once(videos_root: Path) -> None:
    with _DELETE_IO_LOCK:
        if not videos_root.exists():
            return
        trash_root = videos_root / TRASH_DIR_NAME

        for video_dir in list(videos_root.iterdir()):
            if not video_dir.is_dir() or video_dir.name.startswith(".") or not is_delete_pending(video_dir):
                continue
            if not _has_valid_delete_marker(video_dir):
                logger.error("Invalid deletion marker retained for operator review: %s", video_dir)
                continue
            try:
                target = _move_to_trash(video_dir, videos_root)
                sync_safe_rmtree(target, retries=1)
            except (OSError, VideoDeleteBusyError):
                continue

        if trash_root.is_dir():
            for target in list(trash_root.iterdir()):
                if not _is_owned_trash_target(target, trash_root):
                    logger.error("Unowned trash entry retained for operator review: %s", target)
                    continue
                try:
                    sync_safe_rmtree(target, retries=1)
                except (OSError, VideoDeleteBusyError):
                    continue


async def sweep_pending_video_deletions(videos_root: Path) -> None:
    await asyncio.to_thread(_sweep_once, videos_root)


async def run_video_delete_reaper(videos_root: Path) -> None:
    """Resume tombstoned deletions at startup and periodically thereafter."""
    while True:
        try:
            await sweep_pending_video_deletions(videos_root)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected video deletion reaper failure")
        await asyncio.sleep(REAPER_INTERVAL_SECONDS)
