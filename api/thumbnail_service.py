"""Unified thumbnail publishing transaction service with atomic staging, validation, dual rollback, and metadata safety."""

import asyncio
import errno
import json
import logging
import os
import shutil
import time
from io import BytesIO
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

from api.asset_metadata import record_asset_change
from api.paths import get_pipeline_lock, resolve_video_path, validate_video_slug
from api import thumbnail_processor

logger = logging.getLogger(__name__)

MAX_THUMBNAIL_BYTES = 30 * 1024 * 1024
MAX_THUMBNAIL_PIXELS = 20_000_000


class ThumbnailBrandingError(RuntimeError):
    """Raised when branding post-processing fails."""


class ThumbnailValidationError(ValueError):
    """Raised when thumbnail image payload or dimensions fail validation."""


class AssetBusyError(OSError):
    """Raised when Windows temporarily prevents replacing a served asset."""


@dataclass
class RollbackResult:
    errors: list[str] = field(default_factory=list)
    retained_backups: list[Path] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.errors


def _safe_unlink(path: Optional[Path]) -> None:
    if path is not None and path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("Could not clean up thumbnail artifact %s: %s", path, exc)


def _required_unlink(path: Path, retries: int = 5, base_delay: float = 0.05) -> None:
    """Remove a public artifact or raise; used when absence is an invariant."""
    if not path.exists():
        return
    for attempt in range(retries):
        try:
            path.unlink()
            return
        except OSError as exc:
            is_busy = getattr(exc, "winerror", None) == 32 or exc.errno in (errno.EBUSY, errno.EACCES)
            if is_busy and attempt < retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            if is_busy:
                raise AssetBusyError("Tệp ảnh vẫn bị khóa khi cần xóa") from exc
            raise


def _atomic_replace(src: Path, dst: Path, retries: int = 5, base_delay: float = 0.05) -> None:
    """Atomically replace dst with src with exponential backoff for Windows file locks."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            is_busy = getattr(exc, "winerror", None) == 32 or exc.errno in (errno.EBUSY, errno.EACCES)
            if is_busy and attempt < retries - 1:
                time.sleep(base_delay * (2 ** attempt))
                continue
            if is_busy:
                raise AssetBusyError("Tệp ảnh đang được sử dụng sau nhiều lần thử") from exc
            raise


def validate_and_normalize_image_payload(payload: bytes) -> bytes:
    """Validate raw image bytes and normalize to PNG."""
    if not isinstance(payload, (bytes, bytearray)) or len(payload) == 0:
        raise ThumbnailValidationError("Dữ liệu ảnh rỗng")
    if len(payload) > MAX_THUMBNAIL_BYTES:
        raise ThumbnailValidationError(f"Dung lượng ảnh vượt quá giới hạn ({len(payload)} > {MAX_THUMBNAIL_BYTES} bytes)")

    try:
        with Image.open(BytesIO(payload)) as img:
            img.verify()
        with Image.open(BytesIO(payload)) as img:
            w, h = img.size
            if w * h > MAX_THUMBNAIL_PIXELS:
                raise ThumbnailValidationError(f"Kích thước ảnh quá lớn ({w}x{h} = {w*h} pixels)")
            if w < 10 or h < 10:
                raise ThumbnailValidationError(f"Kích thước ảnh quá nhỏ ({w}x{h} pixels)")

            # Normalize to PNG format in memory
            out_buf = BytesIO()
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                img.convert("RGBA").save(out_buf, format="PNG", optimize=True)
            else:
                img.convert("RGB").save(out_buf, format="PNG", optimize=True)
            return out_buf.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ThumbnailValidationError(f"Không thể giải mã tệp ảnh: {exc}") from exc


def resolve_thumbnail_title(video_slug: str, title_override: str = "") -> str:
    """Đọc meta.json của dự án để lấy tiêu đề tiếng Việt hiển thị trên thumbnail, có fallback slug."""
    if title_override and title_override.strip():
        return title_override.strip()
    try:
        meta_path = resolve_video_path(video_slug, "meta.json")
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            val = meta.get("name") or (f"{meta.get('topic_a', '')} vs {meta.get('topic_b', '')}".strip() if meta.get("topic_a") else "")
            if val:
                return val
    except Exception:
        pass
    if "-vs-" in video_slug:
        parts = video_slug.split("-vs-")
        if len(parts) == 2:
            a = parts[0].replace("-", " ").strip().title()
            b = parts[1].replace("-", " ").strip().title()
            return f"{a} vs {b}"
    return video_slug.replace("-", " ").strip().title()


def _record_thumbnail_asset_metadata(dest_final: Path, mode: str) -> bool:
    """Record asset revisions, sha256 hash, and thumbnail mode in meta.json atomically.

    Raises on JSON read/parse failure to prevent silently overwriting
    with an empty dict — which would erase the entire metadata.
    """
    meta_path = dest_final.parent.parent / "meta.json"
    if not meta_path.is_file():
        return False

    raw_text = meta_path.read_text(encoding="utf-8")
    meta = json.loads(raw_text)  # raises ValueError/JSONDecodeError on corrupt data
    if not isinstance(meta, dict):
        raise ValueError(f"meta.json chứa kiểu dữ liệu không hợp lệ: {type(meta).__name__}")

    updated, needs_fast_finalize = record_asset_change(meta, dest_final, "thumbnail")
    updated["thumbnail_mode"] = mode

    stage_meta = meta_path.with_name(f".meta.json.stage-{uuid4().hex}")
    try:
        stage_meta.write_text(json.dumps(updated, indent=2, ensure_ascii=False), encoding="utf-8")
        _atomic_replace(stage_meta, meta_path)
        return needs_fast_finalize
    finally:
        _safe_unlink(stage_meta)


async def publish_thumbnail(
    slug: str,
    payload: bytes,
    *,
    mode: str = "finished",
    title_text: str = "",
    topic_a: str = "",
    topic_b: str = "",
) -> dict:
    """Unified transaction publisher for video thumbnails with dual-rollback safety.

    Modes:
      - 'finished': Uploaded thumbnail is treated as ready-to-use without branding.
                    Deletes old source to prevent mismatched state.
      - 'background': Uploaded/generated image is saved to thumbnail-source.png and
                      FITTIPS branding is applied to generate thumbnail.png.
    """
    raw_mode = (mode or "finished").strip().lower()
    if raw_mode not in ("finished", "background"):
        raise HTTPException(
            400,
            f"Chế độ upload thumbnail không hợp lệ: '{mode}'. Chỉ chấp nhận 'finished' hoặc 'background'.",
        )

    try:
        slug = validate_video_slug(slug)
        assets_dir = resolve_video_path(slug, "assets")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    lock = get_pipeline_lock(slug)
    if lock.locked():
        raise HTTPException(409, "Video đang render hoặc đang được xử lý; vui lòng thử lại sau.")

    await lock.acquire()

    stage_source: Optional[Path] = None
    stage_final: Optional[Path] = None
    backup_final: Optional[Path] = None
    backup_source: Optional[Path] = None
    backup_meta: Optional[Path] = None

    dest_final: Optional[Path] = None
    dest_source: Optional[Path] = None
    meta_path: Optional[Path] = None

    had_final = False
    had_source = False
    had_meta = False
    changed_final = False
    changed_source = False
    changed_meta = False
    committed = False
    needs_fast_finalize = False

    try:
        # 1. Validation & normalization
        try:
            normalized_bytes = validate_and_normalize_image_payload(payload)
        except ThumbnailValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

        # 2. Canonical paths were resolved before creating the lock entry.
        assets_dir.mkdir(parents=True, exist_ok=True)
        dest_final = assets_dir / "thumbnail.png"
        dest_source = assets_dir / "thumbnail-source.png"
        meta_path = assets_dir.parent / "meta.json"

        had_final = dest_final.is_file()
        had_source = dest_source.is_file()
        had_meta = meta_path.is_file()

        stage_final = assets_dir / f".thumbnail.png.stage-{uuid4().hex}"

        # 3. Processing by mode
        if raw_mode == "background":
            stage_source = assets_dir / f".thumbnail-source.png.stage-{uuid4().hex}"
            stage_source.write_bytes(normalized_bytes)

            # Validate source staging
            with Image.open(stage_source) as img:
                img.verify()

            effective_title = title_text or resolve_thumbnail_title(slug)
            try:
                branding_ok = thumbnail_processor.apply_fittips_thumbnail_branding(
                    bg_image_path=stage_source,
                    output_image_path=stage_final,
                    title_text=effective_title,
                    topic_a=topic_a,
                    topic_b=topic_b,
                )
            except Exception as exc:
                logger.error(f"Thumbnail branding exception for {slug}: {exc}", exc_info=True)
                branding_ok = False

            if not branding_ok or not stage_final.exists():
                raise ThumbnailBrandingError("Quá trình đóng branding cho Thumbnail thất bại")

            # Validate final branded staging with Pillow
            try:
                with Image.open(stage_final) as img:
                    img.verify()
                with Image.open(stage_final) as img:
                    img.load()
                    if img.size[0] < 10 or img.size[1] < 10:
                        raise ThumbnailValidationError("Kích thước branded thumbnail không hợp lệ")
            except Exception as exc:
                raise ThumbnailBrandingError(f"Branded thumbnail bị hỏng hoặc không giải mã được: {exc}") from exc
        else:
            # Mode 'finished'
            stage_final.write_bytes(normalized_bytes)
            with Image.open(stage_final) as img:
                img.verify()

        # 4. Backup Phase
        if had_final:
            backup_final = assets_dir / f".thumbnail.png.backup-{uuid4().hex}"
            shutil.copy2(dest_final, backup_final)
        if had_meta:
            backup_meta = meta_path.with_name(f".meta.json.backup-{uuid4().hex}")
            shutil.copy2(meta_path, backup_meta)
        if had_source:
            backup_source = assets_dir / f".thumbnail-source.png.backup-{uuid4().hex}"
            if raw_mode == "background":
                shutil.copy2(dest_source, backup_source)
            else:
                # Source absence is part of the finished-mode invariant. Moving
                # it to the recovery backup is atomic and must succeed before
                # the new final image is published.
                _atomic_replace(dest_source, backup_source)
                changed_source = True

        # 5. Atomic Commit Phase
        if raw_mode == "background":
            _atomic_replace(stage_source, dest_source)
            stage_source = None  # moved
            changed_source = True
            _atomic_replace(stage_final, dest_final)
            stage_final = None  # moved
            changed_final = True
        else:
            _atomic_replace(stage_final, dest_final)
            stage_final = None  # moved
            changed_final = True

        # 6. Metadata & revision update
        if had_meta:
            try:
                needs_fast_finalize = _record_thumbnail_asset_metadata(dest_final, raw_mode)
                changed_meta = True
            except Exception as exc:
                logger.error(f"Metadata revision update failed for {slug}: {exc}", exc_info=True)
                raise OSError("Không thể cập nhật revision ảnh trong meta.json") from exc

        # 7. Commit Success: remove backups
        committed = True
        _safe_unlink(backup_final)
        _safe_unlink(backup_source)
        _safe_unlink(backup_meta)
        backup_final = None
        backup_source = None
        backup_meta = None

        return {
            "status": "saved",
            "url": f"/media/videos/{slug}/assets/thumbnail.png",
            "filename": "thumbnail.png",
            "mode": raw_mode,
            "needs_fast_finalize": needs_fast_finalize,
        }

    except Exception as exc:
        rollback = _rollback_transaction(
            dest_final, dest_source, meta_path,
            backup_final, backup_source, backup_meta,
            had_final, had_source, had_meta,
            changed_final, changed_source, changed_meta,
        )
        if not rollback.complete:
            logger.critical(
                "Thumbnail transaction failed and rollback is incomplete for %s; retained backups: %s",
                slug,
                [str(path) for path in rollback.retained_backups],
            )
            raise HTTPException(500, "Thumbnail failed and recovery was incomplete; safety backups were retained.") from exc
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, ThumbnailBrandingError):
            raise HTTPException(500, f"Cannot process Thumbnail: {exc}") from exc
        if isinstance(exc, AssetBusyError):
            raise HTTPException(409, "Thumbnail file is busy; wait a moment and try again.") from exc
        if isinstance(exc, OSError):
            if exc.errno == errno.ENOSPC:
                raise HTTPException(507, "Not enough disk space to save the image") from exc
            logger.exception("Thumbnail filesystem transaction failed for %s", slug)
            raise HTTPException(500, "Không thể lưu Thumbnail vào ổ đĩa") from exc
        logger.exception("Unexpected thumbnail transaction error for %s", slug)
        raise HTTPException(500, "Không thể hoàn tất xử lý Thumbnail") from exc
    finally:
        _safe_unlink(stage_source)
        _safe_unlink(stage_final)
        if committed:
            _safe_unlink(backup_final)
            _safe_unlink(backup_source)
            _safe_unlink(backup_meta)
        lock.release()


def _rollback_transaction(
    dest_final: Optional[Path],
    dest_source: Optional[Path],
    meta_path: Optional[Path],
    backup_final: Optional[Path],
    backup_source: Optional[Path],
    backup_meta: Optional[Path],
    had_final: bool,
    had_source: bool,
    had_meta: bool,
    changed_final: bool = True,
    changed_source: bool = True,
    changed_meta: bool = True,
) -> RollbackResult:
    """Restore old state or remove newly created files during failed commit.

    Each artifact is restored independently so that a failure to restore
    one (e.g. final) does not prevent restoring the others (source, meta).
    All errors are collected and logged critically.
    """
    result = RollbackResult()

    def restore(label: str, changed: bool, had_old: bool, dest: Optional[Path], backup: Optional[Path]) -> None:
        if not changed:
            return
        try:
            if dest is None:
                raise RuntimeError("destination path is unavailable")
            if had_old:
                if backup is None or not backup.is_file():
                    raise RuntimeError("recovery backup is missing")
                _atomic_replace(backup, dest)
            elif dest.is_file():
                _required_unlink(dest)
        except Exception as exc:
            result.errors.append(f"{label}: {exc}")
            if backup is not None and backup.is_file():
                result.retained_backups.append(backup)

    # Each restore is attempted independently even if another one fails.
    restore("final", changed_final, had_final, dest_final, backup_final)
    restore("source", changed_source, had_source, dest_source, backup_source)
    restore("meta", changed_meta, had_meta, meta_path, backup_meta)

    if result.errors:
        logger.critical(
            "Thumbnail rollback encountered errors (some artifacts may not be restored): %s",
            "; ".join(result.errors),
        )
        # Preserve every remaining recovery copy for manual/automatic recovery.
        for backup in (backup_final, backup_source, backup_meta):
            if backup is not None and backup.is_file() and backup not in result.retained_backups:
                result.retained_backups.append(backup)
    else:
        # Backups for artifacts that were never changed are no longer needed.
        _safe_unlink(backup_final)
        _safe_unlink(backup_source)
        _safe_unlink(backup_meta)

    return result
