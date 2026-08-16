"""Centralized path configuration for the webapp.

All API modules import paths from here instead of computing ROOT_DIR.
This makes the webapp fully self-contained — copy the webapp/ folder
to any machine and it works without the parent repo.
"""
import asyncio
import os
import re
from pathlib import Path

_PIPELINE_LOCKS: dict[str, asyncio.Lock] = {}
_SCHEDULE_LOCK = asyncio.Lock()


def get_pipeline_lock(slug: str) -> asyncio.Lock:
    """Return the process-wide lock protecting one video's mutable state."""
    return _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())


def get_schedule_lock() -> asyncio.Lock:
    """Serialize schedule read-modify-write operations within this server process."""
    return _SCHEDULE_LOCK

# webapp/ directory (this file lives in webapp/api/paths.py)
WEBAPP_DIR = Path(__file__).parent.parent.resolve()

# Data directory — all user data lives here
DATA_DIR = WEBAPP_DIR / "data"
VIDEOS_DIR = DATA_DIR / "videos"
AVATARS_DIR = DATA_DIR / "avatars"
MUSIC_DIR = DATA_DIR / "music"
CONTENT_DIR = DATA_DIR / "content"

# Pipeline scripts (gen_vo, speedup_vo, process_avatars)
SCRIPTS_DIR = WEBAPP_DIR / "scripts"

# HyperFrames templates (package.json, hyperframes.json, meta.json, etc.)
TEMPLATES_DIR = WEBAPP_DIR / "templates"

# Environment file
ENV_FILE = WEBAPP_DIR / ".env"

# Social scheduling — fanpages, schedule queue, encryption key
FANPAGES_FILE = DATA_DIR / "fanpages.json"
SCHEDULE_FILE = DATA_DIR / "schedule.json"
SECRET_KEY_FILE = DATA_DIR / ".secret.key"
FB_APP_CONFIG_FILE = DATA_DIR / "facebook_app_config.json"

# Content generation — saved prompt library (independent of database.csv)
PROMPTS_FILE = DATA_DIR / "prompts.json"

VIDEO_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
VIDEO_DELETE_MARKER = ".delete-pending.json"


def validate_video_slug(video_slug: str) -> str:
    """Validate the canonical, URL-safe identifier used for video directories."""
    if (
        not isinstance(video_slug, str)
        or not 1 <= len(video_slug) <= 120
        or VIDEO_SLUG_RE.fullmatch(video_slug) is None
    ):
        raise ValueError(
            "video_slug must be 1-120 lowercase ASCII letters, digits, hyphens, "
            "or underscores, and must start with a letter or digit"
        )
    return video_slug


def resolve_video_path(
    video_slug: str, *parts: str, videos_root: Path | None = None,
    allow_pending_delete: bool = False,
) -> Path:
    """Resolve a video path and guarantee it remains inside VIDEOS_DIR."""
    slug = validate_video_slug(video_slug)
    root = (VIDEOS_DIR if videos_root is None else videos_root).resolve()
    candidate = (root / slug).joinpath(*parts).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Resolved video path escapes VIDEOS_DIR") from exc
    project_dir = (root / slug).resolve()
    if not allow_pending_delete and os.path.lexists(project_dir / VIDEO_DELETE_MARKER):
        raise ValueError("Video is pending deletion")
    return candidate


def ensure_dirs():
    """Create all required directories if they don't exist."""
    for d in [DATA_DIR, VIDEOS_DIR, AVATARS_DIR, MUSIC_DIR, CONTENT_DIR,
              SCRIPTS_DIR, TEMPLATES_DIR]:
        d.mkdir(parents=True, exist_ok=True)
