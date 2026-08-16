"""Pipeline API v2 — intro/outro sections, per-scene card image swap, music selection."""
import asyncio
import errno
import html
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

from api.paths import (
    WEBAPP_DIR, VIDEOS_DIR, SCRIPTS_DIR, TEMPLATES_DIR, AVATARS_DIR, MUSIC_DIR,
    ENV_FILE, resolve_video_path, validate_video_slug,
)
from api.thumbnail_processor import apply_fittips_thumbnail_branding

router = APIRouter()
logger = logging.getLogger(__name__)

_PIPELINE_LOCKS: dict[str, asyncio.Lock] = {}
INTRO_DUR = 3.0   # seconds for thumbnail + hook frame
OUTRO_DUR = 5.0   # seconds for CTA frame
MAX_IMAGE_UPLOAD_BYTES = 30 * 1024 * 1024
MAX_IMAGE_UPLOAD_PIXELS = 20_000_000
IMAGE_UPLOAD_CHUNK_BYTES = 1024 * 1024


def get_pipeline_lock(slug: str) -> asyncio.Lock:
    """Return the process-wide lock protecting one video's mutable state."""
    return _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())


class AssetPreflightError(ValueError):
    """Raised when local render assets cannot be decoded or normalized."""


class AssetBusyError(OSError):
    """Raised when Windows temporarily prevents replacing a served asset."""


class ThumbnailBrandingError(RuntimeError):
    """Raised when thumbnail post-processing cannot produce a valid output."""


class MediaProbeError(RuntimeError):
    """Raised when neither ffprobe nor ffmpeg can inspect a video safely."""


class FastFinalizeError(RuntimeError):
    """Raised when the lightweight FFmpeg finalization step fails."""


def _safe_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not clean temporary upload %s", path, exc_info=True)


def _normalize_png(path: Path) -> bool:
    """Validate a .png asset and atomically convert mislabeled images to real PNG.

    Some image providers return JPEG bytes while retaining the requested ``.png``
    filename. Chromium may decode those files inconsistently during frame capture.
    Pillow decoding here both validates the complete payload and gives the renderer
    a file whose container matches its extension.
    """
    try:
        with Image.open(path) as source:
            source.load()
            source_format = source.format
            if source_format == "PNG":
                return False
            normalized = source.convert("RGBA" if "A" in source.getbands() else "RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise AssetPreflightError(
            f"Asset '{path.name}' khong doc duoc ({exc}). "
            "Hay tao/tai lai anh nay truoc khi render."
        ) from exc

    temp_path = path.with_name(f".{path.name}.normalizing")
    try:
        normalized.save(temp_path, format="PNG")
        os.replace(temp_path, path)
    except OSError as exc:
        raise AssetPreflightError(
            f"Khong the chuan hoa '{path.name}' thanh PNG: {exc}"
        ) from exc
    finally:
        temp_path.unlink(missing_ok=True)
    return True


def preflight_render_assets(vdir: Path, required_poses: set[str]) -> list[Path]:
    """Validate required assets and normalize every declared PNG before render."""
    assets_dir = vdir / "assets"
    required = [assets_dir / "card-left.png", assets_dir / "card-right.png"]
    required.extend(
        assets_dir / "avatar" / f"{pose}-transparent-v2.png"
        for pose in sorted(required_poses | {"neutral"})
    )
    missing = [path.relative_to(vdir).as_posix() for path in required if not path.is_file()]
    if missing:
        raise AssetPreflightError(
            "Thieu asset bat buoc: " + ", ".join(missing) + ". "
            "Hay tao lai anh card/avatar truoc khi render."
        )

    normalized: list[Path] = []
    failures: list[str] = []
    for path in sorted(assets_dir.rglob("*.png")):
        try:
            if _normalize_png(path):
                normalized.append(path)
        except AssetPreflightError as exc:
            failures.append(str(exc))
    if failures:
        raise AssetPreflightError("; ".join(failures))
    return normalized


def snapshot_render_outputs(render_dir: Path) -> dict[Path, tuple[int, int]]:
    """Capture identity metadata used to distinguish a new render from stale files."""
    snapshot: dict[Path, tuple[int, int]] = {}
    if not render_dir.exists():
        return snapshot
    for path in render_dir.glob("*.mp4"):
        stat = path.stat()
        snapshot[path] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def select_render_output(
    render_dir: Path, before: dict[Path, tuple[int, int]]
) -> Path:
    """Return an MP4 created or modified by the just-completed render invocation."""
    changed: list[tuple[int, str, Path]] = []
    for path in render_dir.glob("*.mp4"):
        stat = path.stat()
        identity = (stat.st_mtime_ns, stat.st_size)
        if before.get(path) != identity:
            changed.append((stat.st_mtime_ns, path.name, path))
    if not changed:
        raise RuntimeError(
            "HyperFrames ket thuc nhung khong tao/cap nhat tep MP4 nao trong thu muc renders."
        )
    return max(changed)[2]


def _atomic_write_json(path: Path, payload: dict) -> None:
    """Replace a JSON document atomically so readers never observe partial data."""
    temp_path = path.with_name(f".{path.name}.tmp")
    try:
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def persist_latest_render(meta_path: Path, render_filename: str) -> dict:
    """Promote a successful full render to the master for its new cycle.

    Fast-finalized outputs never call this helper. Every later full render therefore
    replaces the previous master, while asset-only finalizations derive from the
    latest full-quality source.
    """
    if not render_filename or Path(render_filename).name != render_filename:
        raise ValueError("Invalid render filename")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["master_render_filename"] = render_filename
    meta["latest_render_filename"] = render_filename
    meta["needs_fast_finalize"] = False
    meta["fast_finalize_asset_revisions"] = dict(meta.get("asset_revisions") or {})
    meta["fast_finalize_asset_hashes"] = dict(meta.get("asset_hashes") or {})
    _atomic_write_json(meta_path, meta)
    return meta


def _media_binary(name: str) -> Optional[str]:
    """Locate FFmpeg tooling, including the legacy C:\\ffmpeg.exe install."""
    found = shutil.which(name)
    if found:
        return found
    suffix = ".exe" if sys.platform == "win32" else ""
    candidates = [WEBAPP_DIR / f"{name}{suffix}"]
    if sys.platform == "win32":
        candidates.append(Path(f"C:/{name}.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


async def _capture_process(cmd: list[str]) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise MediaProbeError(f"Không tìm thấy công cụ media: {cmd[0]}") from exc
    stdout, stderr = await proc.communicate()
    return (
        int(proc.returncode or 0),
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _parse_ffprobe_json(payload: str) -> dict:
    data = json.loads(payload)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise ValueError("video stream missing")
    duration = float((data.get("format") or {}).get("duration") or video.get("duration"))
    return {
        "duration": duration,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "has_audio": audio is not None,
        "audio_codec": (audio or {}).get("codec_name"),
    }


def _parse_ffmpeg_probe(stderr: str) -> dict:
    """Parse the stable summary emitted by ``ffmpeg -i`` (works with 4.2.x)."""
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    video_line = next((line for line in stderr.splitlines() if "Video:" in line), "")
    audio_line = next((line for line in stderr.splitlines() if "Audio:" in line), "")
    size_match = re.search(r"(?<![\d.])(\d{2,5})x(\d{2,5})(?![\d.])", video_line)
    if not duration_match or not size_match:
        raise ValueError("FFmpeg không trả về duration/resolution")
    hours, minutes, seconds = duration_match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    codec_match = re.search(r"Audio:\s*([^,\s]+)", audio_line)
    return {
        "duration": duration,
        "width": int(size_match.group(1)),
        "height": int(size_match.group(2)),
        "has_audio": bool(audio_line),
        "audio_codec": codec_match.group(1) if codec_match else None,
    }


async def _probe_video(path: Path) -> dict:
    """Inspect a video with ffprobe, falling back to FFmpeg's input summary."""
    errors: list[str] = []
    ffprobe = _media_binary("ffprobe")
    if ffprobe:
        rc, stdout, stderr = await _capture_process([
            ffprobe, "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height,duration",
            "-of", "json", str(path),
        ])
        try:
            if rc == 0:
                return _parse_ffprobe_json(stdout)
            errors.append(stderr.strip() or f"ffprobe exit {rc}")
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            errors.append(f"ffprobe: {exc}")

    ffmpeg = _media_binary("ffmpeg")
    if ffmpeg:
        _, _, stderr = await _capture_process([
            ffmpeg, "-hide_banner", "-i", str(path),
        ])
        try:
            return _parse_ffmpeg_probe(stderr)
        except (ValueError, TypeError) as exc:
            errors.append(f"ffmpeg: {exc}")

    detail = "; ".join(error for error in errors if error)
    if not ffprobe and not ffmpeg:
        detail = "chưa cài ffprobe và không tìm thấy ffmpeg"
    raise MediaProbeError(
        "Không thể đọc thông số video. Hãy cài ffprobe hoặc đặt ffmpeg.exe tại C:\\. "
        + detail
    )


def _asset_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_fast_finalize_render(path: Path) -> bool:
    """Identify public and staging filenames produced by Fast Finalize."""
    name = path.name.lower()
    return "_fast_" in path.stem.lower() or ".fast-finalize-" in name


def _resolve_master_render(meta: dict, renders_dir: Path) -> Optional[Path]:
    """Resolve the latest full render without ever chaining a fast output."""
    for key in ("master_render_filename", "latest_render_filename"):
        name = meta.get(key)
        if isinstance(name, str) and Path(name).name == name:
            candidate = renders_dir / name
            if candidate.is_file() and not _is_fast_finalize_render(candidate):
                return candidate
    renders = [
        path for path in renders_dir.glob("*.mp4")
        if path.is_file() and not _is_fast_finalize_render(path)
    ] if renders_dir.is_dir() else []
    if not renders:
        return None
    return max(renders, key=lambda path: (path.stat().st_mtime_ns, path.name))


def _record_fast_finalize_asset(dest: Path, asset_key: str) -> bool:
    """Record an intro/outro asset revision and dirty an existing render."""
    meta_path = dest.parent.parent / "meta.json"
    if not meta_path.is_file():
        return False
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    revisions = dict(meta.get("asset_revisions") or {})
    hashes = dict(meta.get("asset_hashes") or {})
    revisions[asset_key] = int(revisions.get(asset_key, 0) or 0) + 1
    hashes[asset_key] = _asset_sha256(dest)
    meta["asset_revisions"] = revisions
    meta["asset_hashes"] = hashes

    renders_dir = meta_path.parent / "renders"
    master = _resolve_master_render(meta, renders_dir)
    if master is not None:
        if not meta.get("master_render_filename"):
            meta["master_render_filename"] = master.name
        if not meta.get("latest_render_filename"):
            meta["latest_render_filename"] = master.name
        meta["needs_fast_finalize"] = True
    _atomic_write_json(meta_path, meta)
    return bool(meta.get("needs_fast_finalize"))


def _needs_fast_finalize_for_asset(dest: Path) -> bool:
    meta_path = dest.parent.parent / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(meta.get("needs_fast_finalize"))


async def _run_fast_finalize_ffmpeg(
    master: Path,
    thumbnail: Path,
    cta: Path,
    stage: Path,
    probe: dict,
) -> None:
    ffmpeg = _media_binary("ffmpeg")
    if not ffmpeg:
        raise MediaProbeError(
            "Không tìm thấy ffmpeg. Hãy đặt ffmpeg.exe tại C:\\ hoặc thêm FFmpeg vào PATH."
        )
    width, height = int(probe["width"]), int(probe["height"])
    duration = float(probe["duration"])
    outro_start = max(INTRO_DUR, duration - OUTRO_DUR)
    filter_graph = (
        f"[1:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1[thumb];"
        f"[2:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1[cta];"
        f"[0:v][thumb]overlay=0:0:enable='between(t,0,{INTRO_DUR})'[intro];"
        f"[intro][cta]overlay=0:0:enable='gte(t,{outro_start})'[vout]"
    )
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-i", str(master),
        "-loop", "1", "-i", str(thumbnail),
        "-loop", "1", "-i", str(cta),
        "-filter_complex", filter_graph,
        "-map", "[vout]",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p",
    ]
    if probe.get("has_audio"):
        command.extend(["-map", "0:a:0", "-c:a", "copy"])
    else:
        command.append("-an")
    command.extend([
        "-t", f"{duration:.6f}", "-movflags", "+faststart", "-y", str(stage),
    ])
    rc, _, stderr = await _capture_process(command)
    if rc != 0 or not stage.is_file() or stage.stat().st_size == 0:
        raise FastFinalizeError(stderr.strip() or f"FFmpeg kết thúc với mã {rc}")


def _validate_fast_finalize_output(source: dict, output: dict) -> None:
    if bool(output.get("has_audio")) != bool(source.get("has_audio")):
        raise FastFinalizeError("Trạng thái audio đầu ra không khớp master render")
    if (int(output.get("width") or 0), int(output.get("height") or 0)) != (
        int(source.get("width") or 0), int(source.get("height") or 0)
    ):
        raise FastFinalizeError("Độ phân giải đầu ra không khớp master render")
    if abs(float(output.get("duration") or 0) - float(source.get("duration") or 0)) > 0.75:
        raise FastFinalizeError("Thời lượng đầu ra không khớp master render")


# ── Helpers ───────────────────────────────────────────────────────────────────
def read_env() -> dict:
    env: dict = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def slugify(text: str) -> str:
    viet_map = str.maketrans(
        "àáâãäåăắặằẳẵấầẩẫậèéêëẽềếểễệìíîïĩịòóôõöøờớởỡợồốổỗộùúûüũụưừứửữựỳýỷỹỵđ"
        "ÀÁÂÃÄÅĂẮẶẰẲẴẤẦẨẪẬÈÉÊËẼỀẾỂỄỆÌÍÎÏĨỊÒÓÔÕÖØỜỚỞỠỢỒỐỔỖỘÙÚÛÜŨỤƯỪỨỬỮỰỲÝỶỸỴĐ",
        "aaaaaaaaaaaaaaaaaaeeeeeeeeeeiiiiiioooooooooooooooouuuuuuuuuuuyyyyyd"
        "aaaaaaaaaaaaaaaaaaeeeeeeeeeeiiiiiioooooooooooooooouuuuuuuuuuuyyyyyd",
    )
    text = text.lower().translate(viet_map)
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"\s+", "-", text.strip())
    text = re.sub(r"-+", "-", text)
    return text[:60]


def get_line_count(duration: int) -> int:
    closest = min(DURATION_LINES.keys(), key=lambda x: abs(x - duration))
    return DURATION_LINES[closest]


def _win_cmd(cmd: list) -> list:
    """On Windows, npm/npx are .cmd scripts and need shell or explicit .cmd suffix."""
    if sys.platform != "win32":
        return [str(c) for c in cmd]
    # Wrap in cmd /c so .cmd scripts resolve correctly
    return ["cmd", "/c"] + [str(c) for c in cmd]


async def run_proc(cmd: list, cwd: Path, ws: WebSocket, step_label: str) -> bool:
    # ── Safety guard: block unversioned 'npx hyperframes' calls ──────────────
    # BUG HISTORY (2026-08-02): Using ['npx', 'hyperframes', 'render'] without
    # a pinned version causes npm to download the latest hyperframes (e.g. @6.7.88)
    # on every render, adding 7-10 minutes of download time.
    # RULE: Always use ['npm', 'run', 'render'] to honour the version in package.json,
    # or pin explicitly e.g. ['npx', 'hyperframes@0.7.58', 'render'].
    str_cmd = [str(c) for c in cmd]
    if (
        "npx" in str_cmd
        and "hyperframes" in str_cmd
        and not any("hyperframes@" in c for c in str_cmd)
    ):
        await ws.send_json({
            "type": "error",
            "step": step_label,
            "msg": (
                "[SAFETY BLOCK] Unversioned 'npx hyperframes' detected — "
                "this would download the latest package from npm on every run (~10min). "
                "Use 'npm run render' (or pin a version: npx hyperframes@X.Y.Z) instead."
            ),
        })
        return False
    # ─────────────────────────────────────────────────────────────────────────
    try:
        resolved = _win_cmd(cmd)
        await ws.send_json({"type": "log", "step": step_label, "msg": f"▶ {' '.join(resolved)}"})
        proc = await asyncio.create_subprocess_exec(
            *resolved,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        async for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                await ws.send_json({"type": "log", "step": step_label, "msg": line})
        rc = await proc.wait()
        if rc != 0:
            await ws.send_json({"type": "error", "step": step_label, "msg": f"Process exited with code {rc}"})
            return False
        return True
    except Exception as e:
        await ws.send_json({"type": "error", "step": step_label, "msg": str(e)})
        return False


# ── Auto-keyword fallback ─────────────────────────────────────────────────────
# Vietnamese stop words — common function words that should NOT be highlighted
_VN_STOPS = frozenset({
    'và', 'là', 'có', 'của', 'để', 'cho', 'với', 'bạn', 'cũng',
    'nếu', 'nhưng', 'hay', 'hoặc', 'vào', 'từ', 'đến', 'khi',
    'được', 'sẽ', 'đã', 'đang', 'còn', 'thì', 'mà', 'nên', 'vì',
    'do', 'theo', 'về', 'trên', 'dưới', 'trong', 'ra',
    'này', 'đó', 'các', 'những', 'mỗi', 'tất', 'cả',
    'nhiều', 'ít', 'hơn', 'nhất', 'lại', 'đi',
    'mình', 'như', 'thế', 'rất', 'quá', 'không',
    'giúp', 'khiến', 'làm', 'thường', 'luôn', 'chỉ',
})


def _auto_keyword(text: str) -> str:
    """Auto-select and highlight a 2-4 word keyword phrase when no uppercase keywords exist.

    Uses Vietnamese stop-word filtering to find the most meaningful contiguous
    phrase, preferring longer phrases and later positions (which tend to be the
    conclusion / key point of the sentence).
    """
    clean = re.sub(r'[.,!?;:…"]+$', '', text.strip())

    # Split by comma — analyse the LAST clause (usually the key point)
    clauses = [c.strip() for c in clean.split(',') if c.strip()]
    target = clauses[-1] if len(clauses) > 1 else clean

    # Strip internal punctuation from words for analysis, but keep original text for output
    raw_words = target.split()
    if len(raw_words) < 2:
        # Last clause too short → use full sentence
        raw_words = clean.split()
    if len(raw_words) < 3:
        return text  # too short to highlight

    # Clean words (strip punctuation) for stop-word checking
    def _strip(w: str) -> str:
        return w.rstrip('.,!?;:')

    def _is_content(w: str) -> bool:
        stripped = _strip(w).lower()
        return stripped not in _VN_STOPS and len(stripped) > 1

    # Build runs of consecutive content words
    runs: list[list[int]] = []
    cur: list[int] = []
    for i, w in enumerate(raw_words):
        if _is_content(w):
            cur.append(i)
        else:
            if len(cur) >= 2:
                runs.append(cur)
            cur = []
    if len(cur) >= 2:
        runs.append(cur)

    if not runs:
        # No good content-word runs → take last 2-3 words as fallback
        start_idx = max(0, len(raw_words) - 3)
        kw_words = raw_words[start_idx:]
    else:
        # Score: prefer longer phrases (up to 4 words) + later position in sentence
        best = max(runs, key=lambda r: min(len(r), 4) + (r[0] / len(raw_words)) * 1.5)
        indices = best[:4]  # cap at 4 words
        kw_words = raw_words[indices[0]:indices[-1] + 1]

    # Build keyword text (strip trailing punctuation from each word)
    kw_text = ' '.join(_strip(w) for w in kw_words)

    # Find the phrase in original text and wrap in <span class="kw">
    idx = text.find(kw_text)
    if idx < 0:
        return text
    return text[:idx] + f'<span class="kw">{kw_text.upper()}</span>' + text[idx + len(kw_text):]


def _build_pose_map(n_lines: int, lines_data: list[dict]) -> dict[int, tuple[str, str]]:
    """Return ``line -> (avatar pose, card focus)`` for composition generation."""
    if any(line.get("pose") for line in lines_data):
        result = {}
        for i, line in enumerate(lines_data):
            pose = str(line.get("pose", "neutral"))
            if pose not in {"point-left", "point-right", "shrug", "neutral", "explain"}:
                pose = "neutral"
            focus = (
                "left" if pose == "point-left"
                else "right" if pose == "point-right"
                else "both" if pose == "shrug"
                else "reset"
            )
            result[i + 1] = (pose, focus)
        return result

    fixed = {
        8: {
            1: ("point-left", "left"), 2: ("point-right", "right"),
            3: ("point-left", "left"), 4: ("point-right", "right"),
            5: ("shrug", "both"), 6: ("neutral", "reset"),
            7: ("explain", "reset"), 8: ("neutral", "reset"),
        },
        12: {
            1: ("point-left", "left"), 2: ("point-right", "right"),
            3: ("point-left", "left"), 4: ("point-right", "right"),
            5: ("point-left", "left"), 6: ("shrug", "both"),
            7: ("neutral", "reset"), 8: ("point-right", "right"),
            9: ("explain", "reset"), 10: ("explain", "reset"),
            11: ("shrug", "both"), 12: ("neutral", "reset"),
        },
        18: {
            1: ("point-left", "left"), 2: ("point-right", "right"),
            3: ("point-left", "left"), 4: ("point-right", "right"),
            5: ("point-left", "left"), 6: ("point-right", "right"),
            7: ("shrug", "both"), 8: ("neutral", "reset"),
            9: ("point-right", "right"), 10: ("point-left", "left"),
            11: ("explain", "reset"), 12: ("explain", "reset"),
            13: ("explain", "reset"), 14: ("explain", "reset"),
            15: ("shrug", "both"), 16: ("shrug", "both"),
            17: ("neutral", "reset"), 18: ("neutral", "reset"),
        },
    }
    if n_lines in fixed:
        return fixed[n_lines]

    result = {}
    for i in range(1, n_lines + 1):
        if i == 1:
            result[i] = ("point-left", "left")
        elif i == 2:
            result[i] = ("point-right", "right")
        elif i == n_lines:
            result[i] = ("neutral", "reset")
        elif i == n_lines - 1 or i % 5 == 0:
            result[i] = ("shrug", "both")
        elif i % 3 == 0:
            result[i] = ("explain", "reset")
        elif i % 2 == 0:
            result[i] = ("point-right", "right")
        else:
            result[i] = ("point-left", "left")
    return result


def _reindex_content_lines(
    content_lines: list[dict], durations: dict
) -> tuple[list[dict], dict[str, float]]:
    """Reindex VO/captions while retaining the original line ID for scene assets."""
    reindexed_lines: list[dict] = []
    reindexed_durs: dict[str, float] = {}
    for i, line in enumerate(content_lines):
        new_idx = i + 1
        orig_id = line.get("id", new_idx)
        reindexed_lines.append({**line, "id": new_idx, "source_id": orig_id})
        for key in (f"line-{orig_id}", str(orig_id), f"line-{new_idx}", str(new_idx)):
            if key in durations:
                reindexed_durs[str(new_idx)] = durations[key]
                break
    return reindexed_lines, reindexed_durs


# ── HTML Generator ────────────────────────────────────────────────────────────
def generate_html(slug: str, meta: dict, lines: list, durations: dict, env: dict) -> str:
    """Generate index.html with intro (3s) + main + outro (5s) and per-scene card image swap."""
    esc = lambda value: html.escape(str(value or ""), quote=True)
    raw_topic_a = str(meta.get("topic_a", "") or "")
    raw_topic_b = str(meta.get("topic_b", "") or "")
    topic_a = esc(raw_topic_a)
    topic_b = esc(raw_topic_b)
    title_a = esc(meta.get("title_a", raw_topic_a.upper()))
    title_b = esc(meta.get("title_b", raw_topic_b.upper()))
    ghost_word = esc(meta.get("ghost_word", "VS"))
    channel = esc(env.get("CHANNEL", "YOUR CHANNEL"))
    raw_channel_color = str(env.get("CHANNEL_COLOR", "#37E6C4"))
    channel_color = raw_channel_color if re.fullmatch(r"#[0-9A-Fa-f]{6}", raw_channel_color) else "#37E6C4"
    hook_text = esc(meta.get("hook_text", ""))
    cta_text = esc(meta.get("cta_text", ""))
    bgm_file = esc(meta.get("bgm_file", "bgm-energetic.mp3"))
    bgm_volume = meta.get("bgm_volume", env.get("BGM_VOLUME", 0.2))
    try:
        bgm_volume = float(bgm_volume)
    except (ValueError, TypeError):
        bgm_volume = 0.2
    n = len(lines)

    # ── VO timing with INTRO offset ──────────────────────────────────────────
    def _parse_dur_key(k):
        """Extract int from duration key: 'line-1' -> 1, '1' -> 1."""
        m = re.search(r'(\d+)', str(k))
        return int(m.group(1)) if m else 0
    int_durs = {_parse_dur_key(k): v for k, v in durations.items()} if durations else {}
    vo_timing: dict[int, dict] = {}
    t = INTRO_DUR + 0.5  # start after intro + 0.5s pause
    for i in range(1, n + 1):
        dur = int_durs.get(i, 2.5)
        vo_timing[i] = {"start": round(t, 3), "dur": round(float(dur), 3)}
        t += float(dur) + 0.25

    main_end = t + 0.5
    total_dur = round(main_end + OUTRO_DUR, 1)

    # ── Scene images available ───────────────────────────────────────────────
    assets_dir = VIDEOS_DIR / slug / "assets"
    has_thumbnail = (assets_dir / "thumbnail.png").exists()
    has_cta = (assets_dir / "cta.png").exists()
    scene_imgs: dict[int, str] = {}
    for i in range(1, n + 1):
        source_id = lines[i - 1].get("source_id", lines[i - 1].get("id", i))
        p = assets_dir / f"scene-{source_id}.png"
        if p.exists():
            scene_imgs[i] = f"assets/scene-{source_id}.png"

    # ── Caption divs ─────────────────────────────────────────────────────────
    def kw_wrap(m):
        w = m.group(0)
        return f'<span class="kw">{w}</span>'

    caption_divs = ""
    for i, line in enumerate(lines):
        txt = esc(line.get("text", ""))
        processed = re.sub(
            r"\b[A-ZÀÁÂÃÄÅĂẮẶẰẲẴẤẦẨẪẬÈÉÊËẼỀẾỂỄỆÌÍÎÏĨỊÒÓÔÕÖØỜỚỞỠỢỒỐỔỖỘÙÚÛÜŨỤƯỪỨỬỮỰỲÝỶỸỴ][A-ZÀÁÂÃÄÅĂẮẶẰẲẴẤẦẨẪẬÈÉÊËẼỀẾỂỄỆÌÍÎÏĨỊÒÓÔÕÖØỜỚỞỠỢỒỐỔỖỘÙÚÛÜŨỤƯỪỨỬỮỰỲÝỶỸỴ]+(?:\s+[A-ZÀÁÂÃÄÅĂẮẶẰẲẴẤẦẨẪẬÈÉÊËẼỀẾỂỄỆÌÍÎÏĨỊÒÓÔÕÖØỜỚỞỠỢỒỐỔỖỘÙÚÛÜŨỤƯỪỨỬỮỰỲÝỶỸỴ][A-ZÀÁÂÃÄÅĂẮẶẰẲẴẤẦẨẪẬÈÉÊËẼỀẾỂỄỆÌÍÎÏĨỊÒÓÔÕÖØỜỚỞỠỢỒỐỔỖỘÙÚÛÜŨỤƯỪỨỬỮỰỲÝỶỸỴ]+)*",
            kw_wrap, txt,
        )
        # Fallback: if regex found no uppercase keywords, auto-select one
        if processed == txt:
            processed = _auto_keyword(txt)
        caption_divs += f'\n          <div class="caption-line" id="line-{i+1}"><span class="caption-line-text">{processed}</span></div>'

    # ── Audio elements (VO) ──────────────────────────────────────────────────
    audio_html = ""
    for i in range(1, n + 1):
        if i in vo_timing:
            vt = vo_timing[i]
            audio_html += f'\n      <audio id="vo-{i}" src="assets/vo/line-{i}.mp3" data-start="{vt["start"]}" data-duration="{vt["dur"]}" data-track-index="20"></audio>'

    # ── JS VO object ─────────────────────────────────────────────────────────
    vo_js = "const VO = {\n"
    for i in range(1, n + 1):
        if i in vo_timing:
            vt = vo_timing[i]
            vo_js += f"        {i}: {{ start: {vt['start']}, dur: {vt['dur']} }},\n"
    vo_js += "      };"

    # ── Fixed pose map (Option C) ──────────────────────────────────────────
    # RULE (2026-08-05): Old reveal_a/reveal_b produced wrong poses for 7/12 lines.
    # Now uses fixed tables from script_caption_guide.md (lines 1,3,5=left; 2,4,8=right;
    # 6,11=shrug; 7,12=neutral; 9,10=explain). Optional 'pose' field in lines.json
    # overrides per line (Option B/C hybrid).
    def _pose_map(n_lines, lines_data):
        """Returns {line_num: (pose_name, card_focus)} per script_caption_guide.md."""
        # Honour explicit pose field if provided (Option B/C)
        if any(l.get("pose") for l in lines_data):
            result = {}
            for i, l in enumerate(lines_data):
                p = str(l.get("pose", "neutral"))
                if p not in {"point-left", "point-right", "shrug", "neutral", "explain"}:
                    p = "neutral"
                c = ("left" if p == "point-left"
                     else "right" if p == "point-right"
                     else "both" if p == "shrug"
                     else "reset")
                result[i + 1] = (p, c)
            return result
        FIXED = {
            8: {
                1: ("point-left",  "left"),
                2: ("point-right", "right"),
                3: ("point-left",  "left"),
                4: ("point-right", "right"),
                5: ("shrug",       "both"),
                6: ("neutral",     "reset"),
                7: ("explain",     "reset"),
                8: ("neutral",     "reset"),
            },
            12: {
                1:  ("point-left",  "left"),
                2:  ("point-right", "right"),
                3:  ("point-left",  "left"),
                4:  ("point-right", "right"),
                5:  ("point-left",  "left"),
                6:  ("shrug",       "both"),
                7:  ("neutral",     "reset"),
                8:  ("point-right", "right"),
                9:  ("explain",     "reset"),
                10: ("explain",     "reset"),
                11: ("shrug",       "both"),
                12: ("neutral",     "reset"),
            },
            18: {
                1:  ("point-left",  "left"),
                2:  ("point-right", "right"),
                3:  ("point-left",  "left"),
                4:  ("point-right", "right"),
                5:  ("point-left",  "left"),
                6:  ("point-right", "right"),
                7:  ("shrug",       "both"),
                8:  ("neutral",     "reset"),
                9:  ("point-right", "right"),
                10: ("point-left",  "left"),
                11: ("explain",     "reset"),
                12: ("explain",     "reset"),
                13: ("explain",     "reset"),
                14: ("explain",     "reset"),
                15: ("shrug",       "both"),
                16: ("shrug",       "both"),
                17: ("neutral",     "reset"),
                18: ("neutral",     "reset"),
            },
        }
        if n_lines in FIXED:
            return FIXED[n_lines]
        # Auto-fallback for non-standard lengths
        result = {}
        for i in range(1, n_lines + 1):
            if i == 1:             result[i] = ("point-left",  "left")
            elif i == 2:           result[i] = ("point-right", "right")
            elif i == n_lines:     result[i] = ("neutral",     "reset")
            elif i == n_lines - 1: result[i] = ("shrug",       "both")
            elif i % 5 == 0:       result[i] = ("shrug",       "both")
            elif i % 3 == 0:       result[i] = ("explain",     "reset")
            elif i % 2 == 0:       result[i] = ("point-right", "right")
            else:                  result[i] = ("point-left",  "left")
        return result

    pose_map = _build_pose_map(n, lines)

    # Every render-critical image is declared up-front so HyperFrames can decode it
    # before capture. Scene focus "both" uses both cards; neutral/reset scenes
    # alternate cards instead of silently dropping their generated image.
    scene_layers = {"left": "", "right": ""}
    scene_targets: dict[int, list[str]] = {}
    for line_num, img_src in scene_imgs.items():
        _, focus = pose_map.get(line_num, ("neutral", "reset"))
        targets = ["left", "right"] if focus == "both" else [
            focus if focus in ("left", "right") else ("left" if line_num % 2 else "right")
        ]
        scene_targets[line_num] = targets
        for target in targets:
            scene_layers[target] += (
                f'\n        <img class="card-img scene-layer" id="scene-{line_num}-{target}" '
                f'src="{img_src}" alt="Scene {line_num}">'
            )

    avatar_dir = assets_dir / "avatar"
    available_poses = {
        path.name.removesuffix("-transparent-v2.png")
        for path in avatar_dir.glob("*-transparent-v2.png")
    }
    poses = sorted(available_poses | {pose for pose, _ in pose_map.values()} | {"neutral"})
    avatar_layers = "".join(
        f'\n      <img class="avatar-pose" id="avatar-{pose}" '
        f'src="assets/avatar/{pose}-transparent-v2.png" alt="Avatar {pose}" '
        f'style="opacity:{1 if pose == "neutral" else 0}">'
        for pose in poses
    )

    # \u2500\u2500 Animation JS \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    def scene_swap_js(line_num):
        """Generate deterministic opacity beats for predeclared scene layers."""
        if line_num not in scene_targets:
            return ""
        out_time = f"VO[{line_num}].start + VO[{line_num}].dur + 0.2"
        selectors = ",".join(f"#scene-{line_num}-{target}" for target in scene_targets[line_num])
        js = f"\n      // Predecoded scene layer for line {line_num}\n"
        js += f"      tl.set('{selectors}', {{opacity:1}}, VO[{line_num}].start);\n"
        js += f"      tl.set('{selectors}', {{opacity:0}}, {out_time});\n"
        return js

    anim = ""
    # Entrance
    anim += f"""      // Entrance (after intro at {INTRO_DUR}s)
      tl.fromTo('#card-left',  {{scale:0,opacity:0}}, {{scale:1,opacity:1,duration:0.5,ease:'power3.out'}}, {INTRO_DUR});
      tl.fromTo('#card-right', {{scale:0,opacity:0}}, {{scale:1,opacity:1,duration:0.5,ease:'power3.out'}}, {INTRO_DUR + 0.15});
      tl.fromTo('#vs-badge', {{scale:0,opacity:0}}, {{scale:1,opacity:1,duration:0.4,ease:'back.out(1.5)'}}, {INTRO_DUR + 0.45});
      tl.fromTo('#avatar-host', {{scale:0.85,opacity:0}}, {{scale:1,opacity:1,duration:0.5,ease:'power3.out'}}, {INTRO_DUR + 0.1});
      tl.fromTo('#eyebrow', {{y:12,opacity:0}}, {{y:0,opacity:1,duration:0.4,ease:'power3.out'}}, {INTRO_DUR + 0.2});
\n"""

    # Per-line: pose + card scale + caption — all driven by pose_map
    prev_card = None
    for line_num in range(1, n + 1):
        if line_num not in vo_timing:
            continue
        pose, card_focus = pose_map.get(line_num, ("neutral", "reset"))
        at = f"VO[{line_num}].start"
        # Card scale: emit only when focus changes (avoids redundant GSAP calls)
        if card_focus != prev_card:
            if card_focus == "left":
                anim += f"      tl.to('#card-left',  {{scale:1.05,opacity:1,duration:0.4}}, {at});\n"
                anim += f"      tl.to('#card-right', {{scale:0.95,opacity:0.5,duration:0.4}}, {at});\n"
            elif card_focus == "right":
                anim += f"      tl.to('#card-left',  {{scale:0.95,opacity:0.5,duration:0.4}}, {at});\n"
                anim += f"      tl.to('#card-right', {{scale:1.05,opacity:1,duration:0.4}}, {at});\n"
            elif card_focus == "both":
                anim += f"      tl.to('#card-left',  {{scale:1.02,opacity:1,duration:0.4}}, {at});\n"
                anim += f"      tl.to('#card-right', {{scale:1.02,opacity:1,duration:0.4}}, {at});\n"
            else:  # reset
                anim += f"      tl.to('#card-left',  {{scale:1,opacity:1,duration:0.4}}, {at});\n"
                anim += f"      tl.to('#card-right', {{scale:1,opacity:1,duration:0.4}}, {at});\n"
            prev_card = card_focus
        is_last = (line_num == n)
        out_at = "null" if is_last else f"VO[{line_num}].start + VO[{line_num}].dur + 0.15"
        anim += f"      setAvatar('{pose}', {at});\n"
        anim += f"      showLine('#line-{line_num}', {at}, {out_at});\n"
        anim += scene_swap_js(line_num)

    # Outro transition
    anim += f"""
      // Outro fade-in
      tl.to(['#card-left','#card-right','#vs-badge','#avatar-host','#caption-container','#eyebrow'], {{opacity:0,duration:0.5,ease:'power2.in'}}, {main_end});
      tl.fromTo('#outro-section', {{opacity:0}}, {{opacity:1,duration:0.5,ease:'power2.out'}}, {main_end});
      tl.fromTo('#outro-hook-text', {{y:20,opacity:0}}, {{y:0,opacity:1,duration:0.4,ease:'power3.out'}}, {main_end + 0.3});
      tl.to('#outro-section', {{opacity:0,duration:0.4,ease:'power2.in'}}, {total_dur - 0.5});

      window.__timelines["main"] = tl;
"""

    # ── Intro HTML ───────────────────────────────────────────────────────────
    intro_overlay = "" if has_thumbnail else f"""
        <div style="position:relative;z-index:1;padding:60px 80px;text-align:center">
          <div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:900;font-size:72px;color:#fff;line-height:1.2;text-shadow:0 4px 24px rgba(0,0,0,0.8)">{hook_text or topic_a + ' vs ' + topic_b}</div>
          <div style="margin-top:24px;font-weight:700;font-size:28px;color:{channel_color};letter-spacing:0.1em;text-transform:uppercase">{channel}</div>
        </div>"""

    intro_html = f"""
      <section id="intro-section" class="clip" style="opacity:0;position:absolute;inset:0;z-index:20;display:flex;flex-direction:column;align-items:center;justify-content:center;background:var(--bg);" data-start="0" data-duration="{INTRO_DUR}" data-track-index="2">
        {f'<img src="assets/thumbnail.png" style="width:100%;height:100%;object-fit:cover;position:absolute;inset:0;opacity:1">' if has_thumbnail else '<div style="position:absolute;inset:0;background:linear-gradient(135deg,#0D0A1A,#1e1035)"></div>'}
        {intro_overlay}
      </section>"""

    # ── Outro HTML ───────────────────────────────────────────────────────────
    outro_overlay = "" if has_cta else f"""
        <div style="position:relative;z-index:1;padding:60px 80px;text-align:center">
          <div id="outro-hook-text" style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:900;font-size:68px;color:#fff;line-height:1.25;text-shadow:0 4px 24px rgba(0,0,0,0.8)">{cta_text or 'Follow để học thêm!'}</div>
          <div style="margin-top:24px;font-weight:700;font-size:28px;color:{channel_color};letter-spacing:0.1em;text-transform:uppercase">{channel}</div>
        </div>"""

    outro_html = f"""
      <section id="outro-section" class="clip" style="position:absolute;inset:0;z-index:20;opacity:0;display:flex;flex-direction:column;align-items:center;justify-content:center;background:var(--bg);" data-start="{main_end}" data-duration="{OUTRO_DUR}" data-track-index="3">
        {f'<img src="assets/cta.png" style="width:100%;height:100%;object-fit:cover;position:absolute;inset:0;opacity:1">' if has_cta else '<div style="position:absolute;inset:0;background:linear-gradient(135deg,#0D0A1A,#1e1035)"></div>'}
        {outro_overlay}
      </section>"""

    # ── Intro animation JS ────────────────────────────────────────────────────
    intro_anim = f"""      // Intro (0 → {INTRO_DUR}s)
      tl.fromTo('#intro-section', {{opacity:0}}, {{opacity:1,duration:0.4,ease:'power2.out'}}, 0);
      tl.to('#intro-section', {{opacity:0,duration:0.4,ease:'power2.in'}}, {INTRO_DUR - 0.5});
"""

    # ── Aspect ratio / canvas ─────────────────────────────────────────────────
    aspect_ratio = meta.get("aspect_ratio", "9:16")
    is_landscape = aspect_ratio == "16:9"
    W = 1920 if is_landscape else 1080
    H = 1080 if is_landscape else 1920

    # ── Layout-specific CSS & HTML ───────────────────────────────────────────
    if is_landscape:
        layout_css = f"""    html,body{{width:{W}px;height:{H}px;overflow:hidden;background:var(--bg);font-family:"Be Vietnam Pro",sans-serif}}
    #root{{position:relative;width:{W}px;height:{H}px;overflow:hidden}}
    .glow{{position:absolute;border-radius:50%;filter:blur(80px);pointer-events:none}}
    #glow-top{{width:500px;height:500px;left:100px;top:-60px;background:radial-gradient(circle,rgba(255,79,163,0.25) 0%,transparent 70%)}}
    #glow-bot{{width:500px;height:500px;right:100px;top:400px;background:radial-gradient(circle,rgba(55,230,196,0.2) 0%,transparent 70%)}}
    #ghost-word{{position:absolute;top:420px;left:-40px;width:2000px;font-weight:900;font-size:160px;color:var(--pink);opacity:0.03;letter-spacing:8px;white-space:nowrap;pointer-events:none}}
    .card{{position:absolute;top:40px;width:300px;height:480px;border-radius:24px;background:var(--panel);border:2px solid var(--panel-edge);display:flex;flex-direction:column;align-items:center;justify-content:space-between;padding:20px 16px 28px;overflow:hidden;transform-origin:50% 50%;will-change:transform,opacity}}
    #card-left{{left:60px}}#card-right{{left:420px}}
    .card-media{{position:relative;width:260px;height:340px}}
    .card-img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;border-radius:14px}}
    .scene-layer{{opacity:0}}
    .card-label{{font-weight:900;font-size:26px;color:var(--cyan);text-transform:uppercase;text-align:center;letter-spacing:0.02em;line-height:1.2}}
    #vs-badge{{position:absolute;top:230px;left:340px;width:100px;height:100px;border-radius:50%;background:var(--bg);border:3px solid var(--pink);display:grid;place-items:center;font-weight:900;font-size:36px;color:var(--pink);z-index:10;box-shadow:0 0 24px rgba(255,79,163,0.4)}}
    #eyebrow{{position:absolute;top:540px;left:60px;width:660px;text-align:center;font-family:"JetBrains Mono",monospace;font-weight:700;font-size:18px;color:var(--cyan);letter-spacing:0.12em;text-transform:uppercase}}
    #caption-container{{position:absolute;top:580px;left:60px;width:660px;height:220px;display:grid;place-items:center}}
    .caption-line{{grid-area:1/1;width:100%;text-align:center;opacity:0;transform:translateY(18px);will-change:transform,opacity}}
    .caption-line-text{{font-weight:900;font-size:38px;color:var(--fg);line-height:1.35;letter-spacing:-0.01em;text-wrap:balance}}
    .kw{{color:var(--pink);display:inline-block}}
    #avatar-host{{position:absolute;top:100px;right:60px;width:1100px;height:940px;display:flex;justify-content:center;align-items:flex-end;pointer-events:none}}
    .avatar-pose{{position:absolute;bottom:0;width:800px;height:940px;object-fit:contain;object-position:bottom center;transform-origin:bottom center;will-change:transform,opacity}}"""
        layout_body = f"""  <section id="clip-main" class="clip" style="position:absolute;inset:0" data-start="0" data-duration="{total_dur}" data-track-index="1">
    <div class="glow" id="glow-top"></div>
    <div class="glow" id="glow-bot"></div>
    <div id="ghost-word">{ghost_word}</div>
    <div class="card" id="card-left">
      <div class="card-media"><img class="card-img" id="card-img-left" src="assets/card-left.png" alt="{topic_a}">{scene_layers['left']}
      </div>
      <div class="card-label">{title_a}</div>
    </div>
    <div id="vs-badge">VS</div>
    <div class="card" id="card-right">
      <div class="card-media"><img class="card-img" id="card-img-right" src="assets/card-right.png" alt="{topic_b}">{scene_layers['right']}
      </div>
      <div class="card-label">{title_b}</div>
    </div>
    <div id="eyebrow">{channel}</div>
    <div id="caption-container">{caption_divs}
    </div>
    <div id="avatar-host">
      {avatar_layers}
    </div>
  </section>"""
    else:
        layout_css = f"""    html,body{{width:{W}px;height:{H}px;overflow:hidden;background:var(--bg);font-family:"Be Vietnam Pro",sans-serif}}
    #root{{position:relative;width:{W}px;height:{H}px;overflow:hidden}}
    .glow{{position:absolute;border-radius:50%;filter:blur(80px);pointer-events:none}}
    #glow-top{{width:600px;height:600px;left:240px;top:80px;background:radial-gradient(circle,rgba(255,79,163,0.3) 0%,transparent 70%)}}
    #glow-bot{{width:640px;height:640px;left:220px;top:1100px;background:radial-gradient(circle,rgba(55,230,196,0.25) 0%,transparent 70%)}}
    #ghost-word{{position:absolute;top:800px;left:-80px;width:1240px;font-weight:900;font-size:220px;color:var(--pink);opacity:0.035;letter-spacing:8px;white-space:nowrap;pointer-events:none}}
    .card{{position:absolute;top:60px;width:400px;height:700px;border-radius:28px;background:var(--panel);border:2px solid var(--panel-edge);display:flex;flex-direction:column;align-items:center;justify-content:space-between;padding:28px 20px 36px;overflow:hidden;transform-origin:50% 50%;will-change:transform,opacity}}
    #card-left{{left:110px}}#card-right{{left:570px}}
    .card-media{{position:relative;width:340px;height:460px}}
    .card-img{{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;border-radius:18px}}
    .scene-layer{{opacity:0}}
    .card-label{{font-weight:900;font-size:32px;color:var(--cyan);text-transform:uppercase;text-align:center;letter-spacing:0.02em;line-height:1.2}}
    #vs-badge{{position:absolute;top:360px;left:480px;width:120px;height:120px;border-radius:50%;background:var(--bg);border:4px solid var(--pink);display:grid;place-items:center;font-weight:900;font-size:42px;color:var(--pink);z-index:10;box-shadow:0 0 30px rgba(255,79,163,0.4)}}
    #eyebrow{{position:absolute;top:856px;left:100px;width:880px;text-align:center;font-family:"JetBrains Mono",monospace;font-weight:700;font-size:22px;color:var(--cyan);letter-spacing:0.14em;text-transform:uppercase}}
    #caption-container{{position:absolute;top:900px;left:100px;width:880px;height:340px;display:grid;place-items:center}}
    .caption-line{{grid-area:1/1;width:100%;text-align:center;opacity:0;transform:translateY(24px);will-change:transform,opacity}}
    .caption-line-text{{font-weight:900;font-size:54px;color:var(--fg);line-height:1.35;letter-spacing:-0.01em;text-wrap:balance}}
    .kw{{color:var(--pink);display:inline-block}}
    #avatar-host{{position:absolute;top:1170px;left:230px;width:620px;height:750px;display:flex;justify-content:center;align-items:flex-end}}
    .avatar-pose{{position:absolute;bottom:0;width:620px;height:750px;object-fit:contain;object-position:bottom center;transform-origin:bottom center;will-change:transform,opacity}}"""
        layout_body = f"""  <section id="clip-main" class="clip" style="position:absolute;inset:0" data-start="0" data-duration="{total_dur}" data-track-index="1">
    <div class="glow" id="glow-top"></div>
    <div class="glow" id="glow-bot"></div>
    <div id="ghost-word">{ghost_word}</div>
    <div class="card" id="card-left">
      <div class="card-media"><img class="card-img" id="card-img-left" src="assets/card-left.png" alt="{topic_a}">{scene_layers['left']}
      </div>
      <div class="card-label">{title_a}</div>
    </div>
    <div id="vs-badge">VS</div>
    <div class="card" id="card-right">
      <div class="card-media"><img class="card-img" id="card-img-right" src="assets/card-right.png" alt="{topic_b}">{scene_layers['right']}
      </div>
      <div class="card-label">{title_b}</div>
    </div>
    <div id="eyebrow">{channel}</div>
    <div id="caption-container">{caption_divs}
    </div>
    <div id="avatar-host">
      {avatar_layers}
    </div>
  </section>"""

    return f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width={W}, height={H}">
  <title>{topic_a} vs {topic_b}</title>
  <script src="assets/vendor/gsap.min.js"></script>
  <style>
    @font-face{{font-family:"Be Vietnam Pro";font-style:normal;font-weight:900;font-display:swap;src:url(https://fonts.gstatic.com/s/bevietnampro/v12/QdVMSTAyLFyeg_IDWvOJmVES_HS0Im86Rb0bcw.woff2) format("woff2");unicode-range:U+0102-0103,U+0110-0111,U+0128-0129,U+0168-0169,U+01A0-01A1,U+01AF-01B0,U+0300-0301,U+0303-0304,U+0308-0309,U+0323,U+0329,U+1EA0-1EF9,U+20AB}}
    @font-face{{font-family:"Be Vietnam Pro";font-style:normal;font-weight:900;font-display:swap;src:url(https://fonts.gstatic.com/s/bevietnampro/v12/QdVMSTAyLFyeg_IDWvOJmVES_HS0Im81Rb0.woff2) format("woff2");unicode-range:U+0000-00FF}}
    @font-face{{font-family:"JetBrains Mono";font-style:normal;font-weight:700;font-display:swap;src:url(https://fonts.gstatic.com/s/jetbrainsmono/v24/tDbY2o-flEEny0FZhsfKu5WU4zr3E_BX0PnT8RD8L6tTOlOV.woff2) format("woff2");unicode-range:U+0000-00FF}}
    :root{{--bg:#0D0A1A;--panel:#17122C;--panel-edge:#2B2350;--fg:#F3F1FF;--fg-dim:#9089B0;--pink:#FF4FA3;--cyan:{channel_color}}}
    *{{margin:0;padding:0;box-sizing:border-box}}
{layout_css}
  </style>
</head>
<body>
<div id="root" data-composition-id="main" data-start="0" data-width="{W}" data-height="{H}" data-duration="{total_dur}">
{layout_body}

  {intro_html}
  {outro_html}

  <audio id="bgm" src="assets/{bgm_file}" data-start="0" data-duration="{total_dur}" data-track-index="10" data-hidden=""></audio>
  {audio_html}
</div>
<script>
  window.__timelines = window.__timelines || {{}};
  const tl = gsap.timeline({{paused: true}});
  function setAvatar(pose, at) {{
    const target = `#avatar-${{pose}}`;
    tl.set('.avatar-pose', {{opacity:0}}, at);
    tl.set(target, {{opacity:1}}, at);
    tl.fromTo(target, {{scale:0.94}}, {{scale:1,duration:0.2,ease:'back.out(2)'}}, at);
  }}
  function showLine(id, inAt, outAt) {{
    tl.fromTo(id, {{y:24,opacity:0}}, {{y:0,opacity:1,duration:0.3,ease:'power3.out'}}, inAt);
    if (outAt) tl.to(id, {{y:-16,opacity:0,duration:0.2,ease:'power2.in'}}, outAt);
    document.querySelectorAll(id + ' .kw').forEach((el, i) => {{
      tl.fromTo(el, {{scale:1}}, {{scale:1.12,duration:0.13,ease:'power2.out',yoyo:true,repeat:1}}, inAt + 0.2 + i * 0.06);
    }});
  }}
  {vo_js}

{intro_anim}
{anim}

  const bgm = document.getElementById('bgm');
  if (bgm) bgm.volume = {bgm_volume};
</script>
</body>
</html>"""


# ── Pipeline Create ───────────────────────────────────────────────────────────
class PipelineReq(BaseModel):
    topic_a: str
    topic_b: str
    title_a: str
    title_b: str
    ghost_word: str
    hook_text: str = ""
    cta_text: str = ""
    thumbnail_prompt: str = ""
    cta_prompt: str = ""
    left_prompt: str = ""
    right_prompt: str = ""
    duration: int
    avatar_folder: str
    tts_engine: str = "gtts"
    bgm_file: str = "bgm-energetic.mp3"
    bgm_volume: float = 0.2
    lines: list
    slug: Optional[str] = None
    aspect_ratio: str = "9:16"


@router.post("/create")
async def create_video_folder(req: PipelineReq):
    slug = req.slug or slugify(f"{req.topic_a}-vs-{req.topic_b}")
    try:
        slug = validate_video_slug(slug)
        vdir = resolve_video_path(slug)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    lock = get_pipeline_lock(slug)
    if lock.locked():
        raise HTTPException(status_code=409, detail="Video đang được xử lý; vui lòng thử lại sau")
    async with lock:
        if vdir.exists():
            meta_file = vdir / "meta.json"
            lines_file = vdir / "lines.json"
            if not meta_file.exists() and not lines_file.exists():
                unexpected = {p.name for p in vdir.iterdir()} - {"assets", "renders"}
                if not unexpected:
                    # Upload endpoints can create assets before Step 4 initializes
                    # the project. Preserve those files and complete the same slug.
                    return _create_video_folder_unlocked(req, slug, vdir, allow_existing=True)
            try:
                existing_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                existing_lines = json.loads(lines_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise HTTPException(
                    status_code=409,
                    detail="Video ID đã tồn tại nhưng project không hoàn chỉnh; không ghi đè dữ liệu cũ",
                )
            expected = {
                "topic_a": req.topic_a, "topic_b": req.topic_b,
                "title_a": req.title_a, "title_b": req.title_b,
                "ghost_word": req.ghost_word, "hook_text": req.hook_text,
                "cta_text": req.cta_text, "thumbnail_prompt": req.thumbnail_prompt,
                "cta_prompt": req.cta_prompt, "left_prompt": req.left_prompt,
                "right_prompt": req.right_prompt, "duration": req.duration,
                "avatar_folder": req.avatar_folder, "tts_engine": req.tts_engine,
                "bgm_file": req.bgm_file, "bgm_volume": req.bgm_volume,
                "aspect_ratio": req.aspect_ratio, "line_count": len(req.lines),
            }
            if existing_lines == req.lines and all(existing_meta.get(k) == v for k, v in expected.items()):
                return {"slug": slug, "status": "existing"}
            # A topic-derived ID can legitimately collide with another script.
            # Allocate a canonical numeric suffix while the base-ID lock is held,
            # so concurrent Wizard requests cannot choose the same directory.
            for suffix in range(2, 10_000):
                candidate_slug = validate_video_slug(f"{slug}-{suffix}")
                candidate_dir = resolve_video_path(candidate_slug)
                candidate_lock = get_pipeline_lock(candidate_slug)
                if candidate_dir.exists() or candidate_lock.locked():
                    continue
                async with candidate_lock:
                    if candidate_dir.exists():
                        continue
                    return _create_video_folder_unlocked(req, candidate_slug, candidate_dir)
            raise HTTPException(status_code=409, detail="Không thể cấp Video ID duy nhất")
        return _create_video_folder_unlocked(req, slug, vdir)


def _create_video_folder_unlocked(
    req: PipelineReq, slug: str, vdir: Path, *, allow_existing: bool = False,
) -> dict:
    """Initialize a new project. Caller must hold its pipeline lock."""
    vdir.mkdir(parents=True, exist_ok=allow_existing)
    (vdir / "assets" / "vo").mkdir(parents=True, exist_ok=True)
    (vdir / "assets" / "avatar").mkdir(parents=True, exist_ok=True)
    (vdir / "renders").mkdir(exist_ok=True)

    # Copy template files
    for tmpl in ["package.json", "hyperframes.json", "meta.json"]:
        src = TEMPLATES_DIR / tmpl
        dst = vdir / tmpl
        if src.exists() and not dst.exists():
            shutil.copy(src, dst)

    scripts_dst = vdir / "scripts"
    scripts_dst.mkdir(exist_ok=True)
    tmpl_scripts = TEMPLATES_DIR / "scripts"
    if tmpl_scripts.exists():
        for f in tmpl_scripts.glob("*"):
            dst = scripts_dst / f.name
            if not dst.exists():
                shutil.copy(f, dst)

    # Copy chosen bgm
    bgm_src = None
    # Try music library first
    music_candidate = MUSIC_DIR / req.bgm_file
    if music_candidate.exists():
        bgm_src = music_candidate
    else:
        # Fall back to existing video assets
        for v in VIDEOS_DIR.iterdir():
            candidate = v / "assets" / req.bgm_file
            if candidate.exists():
                bgm_src = candidate
                break
        if not bgm_src:
            for v in VIDEOS_DIR.iterdir():
                candidate = v / "assets" / "bgm-energetic.mp3"
                if candidate.exists():
                    bgm_src = candidate
                    break

    if bgm_src:
        dest_bgm = vdir / "assets" / req.bgm_file
        if bgm_src.resolve() != dest_bgm.resolve():
            shutil.copy(bgm_src, dest_bgm)

    meta = {
        "id": slug,
        "name": f"{req.topic_a} vs {req.topic_b}",
        "topic_a": req.topic_a,
        "topic_b": req.topic_b,
        "title_a": req.title_a,
        "title_b": req.title_b,
        "ghost_word": req.ghost_word,
        "hook_text": req.hook_text,
        "cta_text": req.cta_text,
        "thumbnail_prompt": req.thumbnail_prompt,
        "cta_prompt": req.cta_prompt,
        "left_prompt": req.left_prompt,
        "right_prompt": req.right_prompt,
        "duration": req.duration,
        "avatar_folder": req.avatar_folder,
        "tts_engine": req.tts_engine,
        "bgm_file": req.bgm_file,
        "bgm_volume": req.bgm_volume,
        "aspect_ratio": req.aspect_ratio,
        "line_count": len(req.lines),
        "created_at": datetime.now().isoformat(),
    }
    (vdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (vdir / "lines.json").write_text(json.dumps(req.lines, ensure_ascii=False, indent=2), encoding="utf-8")

    brief_body = "\n".join(f"{l['id']}. [{l.get('role','')}] {l['text']}" for l in req.lines)
    (vdir / "BRIEF.md").write_text(
        f"# {req.topic_a} vs {req.topic_b}\n\nHook: {req.hook_text}\nCTA: {req.cta_text}\n\n{brief_body}\n",
        encoding="utf-8",
    )
    return {"slug": slug, "status": "created"}


# ── WebSocket Pipeline ────────────────────────────────────────────────────────
@router.websocket("/ws/{slug}")
async def pipeline_ws(websocket: WebSocket, slug: str):
    await websocket.accept()
    try:
        slug = validate_video_slug(slug)
        vdir = resolve_video_path(slug)
    except ValueError as exc:
        await websocket.send_json({
            "type": "error", "step": "validation", "msg": str(exc)
        })
        await websocket.close(code=1008)
        return
    env = read_env()
    pipeline_lock = _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())
    if pipeline_lock.locked():
        await websocket.send_json({
            "type": "error",
            "step": "pipeline_lock",
            "msg": "Video nay dang duoc render o mot phien khac. Vui long cho den khi hoan tat.",
        })
        await websocket.close(code=1013)
        return
    await pipeline_lock.acquire()

    async def send(type: str, step: str, msg: str, progress: int = -1):
        payload = {"type": type, "step": step, "msg": msg}
        if progress >= 0:
            payload["progress"] = progress
        await websocket.send_json(payload)

    try:
        # STEP 1: npm install (Global cache for all videos)
        await send("step", "npm install", "Cai dat dependencies...", 0)
        videos_nm = VIDEOS_DIR / "node_modules"
        hyperframes_ready = (videos_nm / "hyperframes" / "package.json").is_file()
        gsap_source = videos_nm / "gsap" / "dist" / "gsap.min.js"
        if not hyperframes_ready or not gsap_source.is_file():
            (VIDEOS_DIR / "package.json").write_text(
                '{"private":true,"dependencies":{"hyperframes":"0.7.58","gsap":"3.14.2"}}',
                encoding="utf-8",
            )
            ok = await run_proc(["npm", "install", "--ignore-scripts"], VIDEOS_DIR, websocket, "npm install")
            if not ok:
                await send("error", "npm install", "npm install that bai")
                return
        if not gsap_source.is_file():
            await send("error", "npm install", "Khong tim thay gsap/dist/gsap.min.js sau npm install")
            return
        vendor_dir = vdir / "assets" / "vendor"
        vendor_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gsap_source, vendor_dir / "gsap.min.js")
        await send("done", "npm install", "Dependencies san sang", 17)

        # STEP 2: Process avatars
        await send("step", "process_avatars", "Xu ly Avatar...", 17)
        meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
        avatar_src = AVATARS_DIR / meta.get("avatar_folder", "")
        avatar_out = vdir / "assets" / "avatar"
        ok = await run_proc(
            [sys.executable, str(SCRIPTS_DIR / "process_avatars.py"),
             "--avatar-dir", str(avatar_src), "--output-dir", str(avatar_out)],
            WEBAPP_DIR, websocket, "process_avatars"
        )
        if not ok:
            await send("error", "process_avatars", "Xu ly avatar that bai")
            return
        await send("done", "process_avatars", "Avatar da xu ly", 33)

        # STEP 3: TTS
        await send("step", "gen_vo", "Tao Voiceover TTS...", 33)
        ok = await run_proc(
            [sys.executable, str(SCRIPTS_DIR / "gen_vo.py"),
             "--video-dir", str(vdir),
             "--tts", meta.get("tts_engine", "gtts"),
             "--lines-json", str(vdir / "lines.json")],
            WEBAPP_DIR, websocket, "gen_vo"
        )
        if not ok:
            await send("error", "gen_vo", "Tao voiceover that bai")
            return
        await send("done", "gen_vo", "Voiceover da tao", 50)

        # STEP 4: Speedup
        tts_speed = env.get("TTS_SPEED", "1.35")
        try:
            speed_val = float(tts_speed)
        except ValueError:
            speed_val = 1.35
        if speed_val == 1.0:
            await send("step", "speedup_vo", "Toc do = 1.0x — bo qua tang toc", 50)
            # Still need durations — measure raw VO files
            vo_dir_step = vdir / "assets" / "vo"
            raw_durs = {}
            for mp3 in sorted(vo_dir_step.glob("line-*.mp3")):
                try:
                    stdout = await asyncio.create_subprocess_exec(
                        "ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1", str(mp3),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    out, _ = await stdout.communicate()
                    raw_durs[mp3.stem] = round(float(out.decode().strip()), 3)
                except Exception:
                    pass
            if raw_durs:
                (vo_dir_step / "durations.json").write_text(
                    json.dumps(raw_durs, indent=2, ensure_ascii=False), encoding="utf-8")
            await send("done", "speedup_vo", "Bo qua tang toc (1.0x)", 66)
        else:
            await send("step", "speedup_vo", f"Tang toc audio {speed_val}x...", 50)
            ok = await run_proc(
                [sys.executable, str(SCRIPTS_DIR / "speedup_vo.py"),
                 "--video-dir", str(vdir), "--speed", str(speed_val)],
                WEBAPP_DIR, websocket, "speedup_vo"
            )
            if not ok:
                await send("error", "speedup_vo", "Tang toc audio that bai")
                return
            await send("done", "speedup_vo", "Audio da tang toc", 66)

        # STEP 5: Generate index.html
        await send("step", "generate_html", "Tao composition HTML...", 66)
        lines_data = json.loads((vdir / "lines.json").read_text(encoding="utf-8"))
        dur_file = vdir / "assets" / "vo" / "durations.json"
        durations: dict = {}
        if dur_file.exists():
            durations = json.loads(dur_file.read_text(encoding="utf-8"))

        # Filter out hook / CTA lines — they're rendered in intro/outro sections
        content_lines = [l for l in lines_data if l.get("role", "content") == "content"]
        if not content_lines:
            # Fallback: if no role tags, use all lines
            content_lines = lines_data

        # Re-index content lines 1..N and re-map durations
        reindexed_lines, reindexed_durs = _reindex_content_lines(content_lines, durations)

        # Copy VO files to match re-indexed line numbers
        vo_dir = vdir / "assets" / "vo"
        if vo_dir.exists():
            for i, l in enumerate(content_lines):
                orig_id = l.get("id", i + 1)
                new_idx = i + 1
                src_file = vo_dir / f"line-{orig_id}.mp3"
                dst_file = vo_dir / f"content-{new_idx}.mp3"
                if src_file.exists():
                    shutil.copy(src_file, dst_file)
            # Now replace content-N.mp3 → line-N.mp3 safely on Windows
            for i in range(1, len(content_lines) + 1):
                src = vo_dir / f"content-{i}.mp3"
                dst = vo_dir / f"line-{i}.mp3"
                if src.exists():
                    try:
                        shutil.copyfile(src, dst)
                        try:
                            src.unlink()
                        except Exception:
                            pass
                    except Exception as exc:
                        logger.warning(f"Could not update {dst}: {exc}")
            # Update durations.json with re-indexed keys
            if reindexed_durs:
                (vo_dir / "durations.json").write_text(
                    json.dumps(reindexed_durs, indent=2, ensure_ascii=False), encoding="utf-8")

        required_poses = {
            pose for pose, _ in _build_pose_map(len(reindexed_lines), reindexed_lines).values()
        }
        try:
            normalized_assets = preflight_render_assets(vdir, required_poses)
        except AssetPreflightError as exc:
            await send("error", "asset_preflight", f"Khong the render: {exc}")
            return
        if normalized_assets:
            await send(
                "log", "asset_preflight",
                f"Da chuan hoa {len(normalized_assets)} anh co duoi .png ve PNG that."
            )

        html_content = generate_html(slug, meta, reindexed_lines, reindexed_durs, env)
        (vdir / "index.html").write_text(html_content, encoding="utf-8")
        await send("done", "generate_html", "index.html da tao", 80)

        # STEP 6: Render
        # NOTE: Must use 'npm run render' — NOT 'npx hyperframes render'.
        # 'npm run render' uses the pinned version in package.json (hyperframes@0.7.58).
        # Using bare 'npx hyperframes render' downloads the latest version from npm
        # every single time (~10min extra). See bug log in AGENTS.md.
        await send("step", "render", "Render MP4...", 80)
        renders_before = snapshot_render_outputs(vdir / "renders")
        ok = await run_proc(["npm", "run", "render"], vdir, websocket, "render")
        if not ok:
            await send("error", "render", "Render that bai")
            return

        try:
            video_path = select_render_output(vdir / "renders", renders_before)
        except RuntimeError as exc:
            await send("error", "render", str(exc))
            return
        try:
            meta = persist_latest_render(vdir / "meta.json", video_path.name)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            await send("error", "render", f"Khong the luu ket qua render vao meta.json: {exc}")
            return
        render_url = f"/media/videos/{slug}/renders/{video_path.name}"

        await send("done", "render", "Render hoan tat!", 92)

        # STEP 7: Extract scene thumbnails from rendered video
        # Uses ffmpeg to grab one frame per scene at the midpoint timestamp.
        # These are displayed in the Scene Card Grid on the detail page.
        if video_path:
            await send("step", "scene_thumbs", "Trich anh phan canh...", 92)
            dur_file_step7 = vdir / "assets" / "vo" / "durations.json"
            thumb_durs: dict = {}
            if dur_file_step7.exists():
                try:
                    thumb_durs = json.loads(dur_file_step7.read_text(encoding="utf-8"))
                except Exception:
                    pass

            # Calculate timestamps (same logic as generate_html)
            t = INTRO_DUR + 0.5
            scene_times: list[tuple[int, float, float]] = []  # (line_num, start, dur)
            for i in range(1, len(reindexed_lines) + 1):
                key_candidates = [f"line-{i}", str(i)]
                dur_val = 2.5
                for dk in key_candidates:
                    if dk in thumb_durs:
                        dur_val = float(thumb_durs[dk])
                        break
                scene_times.append((i, t, dur_val))
                t += dur_val + 0.25

            thumb_count = 0
            assets_dir_step7 = vdir / "assets"
            for line_num, start, dur in scene_times:
                # Seek to midpoint of the scene
                mid = start + dur / 2
                out_path = assets_dir_step7 / f"scene-thumb-{line_num}.jpg"
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "ffmpeg", "-ss", str(round(mid, 2)),
                        "-i", str(video_path),
                        "-vframes", "1", "-update", "1",
                        "-q:v", "3", "-y", str(out_path),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await proc.wait()
                    if out_path.exists() and out_path.stat().st_size > 0:
                        thumb_count += 1
                except Exception:
                    pass  # Non-critical — skip failed frames

            await send("done", "scene_thumbs", f"Da trich {thumb_count}/{len(scene_times)} anh canh", 100)

        await websocket.send_json({
            "type": "complete",
            "msg": "Video da render thanh cong!",
            "render_url": render_url,
            "slug": slug,
        })

    except WebSocketDisconnect:
        pass
    except Exception as e:
        await websocket.send_json({"type": "error", "step": "unknown", "msg": str(e)})
    finally:
        pipeline_lock.release()
        try:
            await websocket.close()
        except Exception:
            pass


@router.post("/{slug}/fast-finalize")
async def fast_finalize(slug: str):
    """Replace only intro/outro visuals using the immutable master render."""
    try:
        slug = validate_video_slug(slug)
        vdir = resolve_video_path(slug)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    lock = _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())
    if lock.locked():
        raise HTTPException(409, "Video đang được xử lý; hãy thử lại sau")
    await lock.acquire()

    stage: Path | None = None
    final_path: Path | None = None
    try:
        meta_path = vdir / "meta.json"
        if not meta_path.is_file():
            raise HTTPException(404, "Không tìm thấy metadata của video")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(422, "meta.json không hợp lệ") from exc
        if not meta.get("needs_fast_finalize"):
            raise HTTPException(409, "Video không có thay đổi Thumbnail/CTA cần cập nhật nhanh")

        renders_dir = vdir / "renders"
        master = _resolve_master_render(meta, renders_dir)
        if master is None:
            raise HTTPException(422, "Chưa có master render hợp lệ để fast-finalize")
        master_name = master.name

        thumbnail = vdir / "assets" / "thumbnail.png"
        cta = vdir / "assets" / "cta.png"
        missing = [p.name for p in (thumbnail, cta) if not p.is_file()]
        if missing:
            raise HTTPException(422, "Thiếu ảnh bắt buộc: " + ", ".join(missing))

        try:
            source_probe = await _probe_video(master)
        except MediaProbeError as exc:
            raise HTTPException(503, str(exc)) from exc
        if float(source_probe.get("duration") or 0) <= INTRO_DUR + OUTRO_DUR:
            raise HTTPException(422, "Master render quá ngắn để thay Intro và Outro")
        if int(source_probe.get("width") or 0) <= 0 or int(source_probe.get("height") or 0) <= 0:
            raise HTTPException(422, "Không đọc được độ phân giải master render")

        token = uuid4().hex
        stage = renders_dir / f".{master.stem}.fast-finalize-{token}.mp4"
        revisions = dict(meta.get("asset_revisions") or {})
        revision_label = f"{int(revisions.get('thumbnail', 0) or 0)}-{int(revisions.get('cta', 0) or 0)}"
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        final_name = f"{master.stem}_fast_{revision_label}_{timestamp}_{token[:8]}.mp4"
        final_path = renders_dir / final_name

        try:
            await _run_fast_finalize_ffmpeg(master, thumbnail, cta, stage, source_probe)
            output_probe = await _probe_video(stage)
            _validate_fast_finalize_output(source_probe, output_probe)
        except MediaProbeError as exc:
            raise HTTPException(503, str(exc)) from exc
        except FastFinalizeError as exc:
            raise HTTPException(500, f"Fast-finalize thất bại: {exc}") from exc

        os.replace(stage, final_path)
        stage = None
        updated_meta = dict(meta)
        updated_meta["master_render_filename"] = master_name
        updated_meta["latest_render_filename"] = final_name
        updated_meta["needs_fast_finalize"] = False
        updated_meta["fast_finalize_asset_revisions"] = revisions
        updated_meta["fast_finalize_asset_hashes"] = dict(meta.get("asset_hashes") or {})
        updated_meta["fast_finalized_at"] = datetime.now().isoformat()
        try:
            _atomic_write_json(meta_path, updated_meta)
        except OSError as exc:
            _safe_unlink(final_path)
            final_path = None
            raise HTTPException(
                500,
                "Đã tạo video nhưng không thể cập nhật metadata; bản đang phát vẫn được giữ nguyên",
            ) from exc

        return {
            "status": "finalized",
            "slug": slug,
            "master_render_filename": master_name,
            "latest_render_filename": final_name,
            "render_url": f"/media/videos/{slug}/renders/{final_name}",
            "needs_fast_finalize": False,
        }
    finally:
        _safe_unlink(stage)
        lock.release()


# ── Upload endpoints ──────────────────────────────────────────────────────────
async def _read_image_upload(file: UploadFile) -> bytes:
    """Read a bounded image upload without trusting its filename or MIME alone."""
    content_type = (file.content_type or "").lower()
    if content_type and not (
        content_type.startswith("image/") or content_type == "application/octet-stream"
    ):
        raise HTTPException(415, "Tệp tải lên phải là hình ảnh")

    payload = bytearray()
    while True:
        chunk = await file.read(IMAGE_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        payload.extend(chunk)
        if len(payload) > MAX_IMAGE_UPLOAD_BYTES:
            raise HTTPException(413, "Ảnh vượt quá giới hạn 30 MB")
    if not payload:
        raise HTTPException(422, "Tệp ảnh rỗng")
    return bytes(payload)


def _stage_uploaded_png(dest: Path, payload: bytes) -> Path:
    """Decode an upload into a private PNG staging file next to its destination."""
    stage = dest.with_name(f".{dest.name}.upload-{uuid4().hex}")
    normalized_stage: Path | None = None
    try:
        stage.write_bytes(payload)
    except OSError:
        _safe_unlink(stage)
        raise

    try:
        with Image.open(stage) as source:
            width, height = source.size
            if width < 1 or height < 1 or width * height > MAX_IMAGE_UPLOAD_PIXELS:
                raise AssetPreflightError(
                    f"Kích thước ảnh không hợp lệ hoặc vượt quá {MAX_IMAGE_UPLOAD_PIXELS:,} pixel"
                )
            source.load()
            source_format = source.format
            normalized = None if source_format == "PNG" else source.convert(
                "RGBA" if "A" in source.getbands() else "RGB"
            )
    except AssetPreflightError:
        _safe_unlink(stage)
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
    ) as exc:
        _safe_unlink(stage)
        raise AssetPreflightError(
            "Tệp tải lên không phải ảnh hợp lệ hoặc không đọc được"
        ) from exc

    if normalized is None:
        return stage
    normalized_stage = stage.with_name(f"{stage.name}.png")
    try:
        normalized.save(normalized_stage, format="PNG")
        os.replace(normalized_stage, stage)
        return stage
    except OSError:
        _safe_unlink(stage)
        raise
    finally:
        _safe_unlink(normalized_stage)


async def _replace_uploaded_asset(stage: Path, dest: Path) -> None:
    """Retry transient Windows sharing violations before returning a conflict."""
    last_error: PermissionError | None = None
    for delay in (0.0, 0.05, 0.15, 0.30):
        if delay:
            await asyncio.sleep(delay)
        try:
            os.replace(stage, dest)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (32, 33):
                raise
            last_error = exc
    raise AssetBusyError("Asset is temporarily locked") from last_error


async def _save_uploaded_image(
    slug: str,
    filename: str,
    file: UploadFile,
    *,
    apply_thumbnail_branding: bool = False,
) -> Path:
    """Validate/process first, then atomically replace the public asset."""
    try:
        dest = resolve_video_path(slug, "assets", filename)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    render_lock = _PIPELINE_LOCKS.get(slug)
    if render_lock is None:
        render_lock = _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())
    if render_lock.locked():
        raise HTTPException(409, "Video đang render; hãy upload ảnh sau khi render hoàn tất")

    stage: Path | None = None
    backup: Path | None = None
    await render_lock.acquire()
    try:
        payload = await _read_image_upload(file)
        dest.parent.mkdir(parents=True, exist_ok=True)
        stage = _stage_uploaded_png(dest, payload)

        if apply_thumbnail_branding:
            title_text = ""
            try:
                from api.flowkit import _get_thumbnail_title
                title_text = _get_thumbnail_title(slug)
            except Exception:
                logger.warning(
                    "Could not load thumbnail title for video %s",
                    slug,
                    exc_info=True,
                )
            if not apply_fittips_thumbnail_branding(
                stage, stage, title_text=title_text
            ):
                raise ThumbnailBrandingError("Thumbnail branding failed")

        track_finalize = filename in ("thumbnail.png", "cta.png")
        if track_finalize and (dest.parent.parent / "meta.json").is_file() and dest.is_file():
            backup = dest.with_name(f".{dest.name}.backup-{uuid4().hex}")
            shutil.copy2(dest, backup)

        await _replace_uploaded_asset(stage, dest)
        stage = None
        if track_finalize:
            try:
                _record_fast_finalize_asset(dest, filename.removesuffix(".png"))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                try:
                    if backup and backup.is_file():
                        os.replace(backup, dest)
                        backup = None
                    else:
                        _safe_unlink(dest)
                except OSError:
                    logger.critical(
                        "Could not roll back asset after metadata failure: %s", dest,
                        exc_info=True,
                    )
                raise OSError("Không thể cập nhật revision ảnh trong meta.json") from exc
        return dest
    except HTTPException:
        raise
    except AssetPreflightError as exc:
        raise HTTPException(422, str(exc)) from exc
    except AssetBusyError as exc:
        logger.warning("Image asset remained busy after retries: %s", dest)
        raise HTTPException(
            409,
            "Không thể thay ảnh vì tệp đang được sử dụng; hãy chờ vài giây rồi thử lại",
        ) from exc
    except ThumbnailBrandingError as exc:
        logger.exception("Thumbnail post-processing failed for video %s", slug)
        raise HTTPException(500, "Không thể xử lý Thumbnail; ảnh cũ vẫn được giữ nguyên") from exc
    except PermissionError as exc:
        logger.exception("No permission to write image asset: %s", dest)
        raise HTTPException(500, "Ứng dụng không có quyền ghi vào thư mục ảnh") from exc
    except OSError as exc:
        logger.exception("Could not persist uploaded image for video %s", slug)
        if exc.errno == errno.ENOSPC:
            raise HTTPException(507, "Ổ đĩa không còn đủ dung lượng để lưu ảnh") from exc
        raise HTTPException(500, "Không thể lưu ảnh vào ổ đĩa") from exc
    finally:
        _safe_unlink(stage)
        _safe_unlink(backup)
        render_lock.release()


@router.post("/{slug}/upload-card/{side}")
async def upload_card(slug: str, side: str, file: UploadFile = File(...)):
    if side not in ("left", "right", "thumbnail", "cta"):
        raise HTTPException(400, "Invalid side")
    fn = f"card-{side}.png" if side in ("left", "right") else f"{side}.png"
    dest = await _save_uploaded_image(
        slug, fn, file, apply_thumbnail_branding=side == "thumbnail"
    )
    return {
        "status": "saved",
        "url": f"/media/videos/{slug}/assets/{fn}",
        "needs_fast_finalize": _needs_fast_finalize_for_asset(dest),
    }


@router.post("/{slug}/upload-scene/{line_num}")
async def upload_scene(slug: str, line_num: int, file: UploadFile = File(...)):
    if line_num < 1 or line_num > 1000:
        raise HTTPException(422, "line_num must be between 1 and 1000")
    await _save_uploaded_image(slug, f"scene-{line_num}.png", file)
    return {"status": "saved", "url": f"/media/videos/{slug}/assets/scene-{line_num}.png"}
