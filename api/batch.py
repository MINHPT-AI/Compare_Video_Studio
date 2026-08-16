"""Batch API — read CSV database, validate, and batch-render videos."""
import asyncio
import csv
import hashlib
import json
import logging
import re
import shutil
import sys
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

from api.paths import (
    WEBAPP_DIR, VIDEOS_DIR, AVATARS_DIR, MUSIC_DIR,
    SCRIPTS_DIR, TEMPLATES_DIR, CONTENT_DIR, ENV_FILE, resolve_video_path,
)
from api.video_deletion import is_delete_pending

router = APIRouter()
logger = logging.getLogger(__name__)

CSV_FILE = CONTENT_DIR / "database.csv"


def _live_batch_project(slug: str) -> Path:
    try:
        project = resolve_video_path(
            slug, videos_root=VIDEOS_DIR, allow_pending_delete=True
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if is_delete_pending(project):
        raise HTTPException(409, "Video đang chờ xóa; không thể tiếp tục ghi dữ liệu vào project này")
    return project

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


def parse_csv() -> list[dict]:
    """Read database.csv and return list of row dicts."""
    if not CSV_FILE.exists():
        return []
    rows = []
    with open(CSV_FILE, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)
    return rows


def _as_record_dict(record) -> dict:
    """Normalize repository DTOs and merge their canonical JSON payload."""
    if record is None:
        return {}
    if hasattr(record, "model_dump"):
        record = record.model_dump()
    elif hasattr(record, "dict") and not isinstance(record, dict):
        record = record.dict()
    if not isinstance(record, dict):
        return {}
    merged = dict(record)
    for key in ("payload", "payload_json", "script", "data"):
        payload = record.get(key)
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                continue
        if isinstance(payload, dict):
            merged.update(payload)
    # Repository columns remain authoritative over duplicated payload fields.
    for key in ("id", "status", "channel"):
        if record.get(key) is not None:
            merged[key] = record[key]
    return merged


def _content_repository_module():
    try:
        from api import content_repository
        return content_repository
    except (ImportError, AttributeError):
        return None


def _content_repository():
    module = _content_repository_module()
    if module is None or not hasattr(module, "get_content_repository"):
        return None
    try:
        return module.get_content_repository()
    except Exception:
        logger.warning("Content repository unavailable; using transitional CSV", exc_info=True)
        return None


def _repository_list(repo) -> list[dict]:
    try:
        result = repo.list_scripts(limit=10_000, offset=0)
    except TypeError:
        result = repo.list_scripts()
    items = result.get("items", []) if isinstance(result, dict) else result
    if not isinstance(items, list):
        return []
    return [item for item in (_as_record_dict(value) for value in items) if item.get("id")]


def _load_batch_rows() -> list[dict]:
    repo = _content_repository()
    sqlite_items = []
    if repo is not None:
        try:
            sqlite_items = _repository_list(repo)
        except Exception:
            logger.warning("Could not list repository scripts; using CSV", exc_info=True)
    legacy_rows = parse_csv()
    module = _content_repository_module()
    merger = getattr(module, "merge_legacy_rows", None) if module else None
    rows = merger(sqlite_items, legacy_rows, CSV_FILE) if callable(merger) else sqlite_items or legacy_rows
    if repo is not None:
        getter = getattr(repo, "get_video_project", None)
        if callable(getter):
            for row in rows:
                try:
                    project = getter(content_id=str(row.get("id") or ""))
                except Exception:
                    project = None
                if project:
                    row["project_id"] = project.get("id")
                    row["project_status"] = project.get("status")
                    row["project_video_slug"] = project.get("video_slug")
                    row["prepared_revision"] = project.get("prepared_revision")
                    row["prepared_content_hash"] = project.get("prepared_content_hash")
                    row["prepared_lines_hash"] = project.get("prepared_lines_hash")
                    row["approved_asset_hashes"] = project.get("approved_asset_hashes", {})
    return rows


def _get_content_record(content_id: str) -> dict:
    repo = _content_repository()
    if repo is not None:
        try:
            record = _as_record_dict(repo.get_script(content_id))
            if record:
                return record
        except Exception:
            logger.warning("Could not read '%s' from repository", content_id, exc_info=True)
    return next((row for row in parse_csv() if row.get("id") == content_id), {})


def _set_content_status(content_id: str, status: str) -> None:
    """Prefer the repository status contract; retain CSV as a transition only."""
    module = _content_repository_module()
    repo = _content_repository() if module is not None else None
    if repo is not None:
        updater = getattr(repo, "update_content_status", None)
        if callable(updater):
            if updater(content_id, status) is not None:
                return
    module_updater = getattr(module, "update_content_status", None) if module else None
    if callable(module_updater):
        if module_updater(content_id, status) is not None:
            return
    update_csv_status(content_id, status)


def _get_video_project(content_id: str) -> dict:
    repo = _content_repository()
    getter = getattr(repo, "get_video_project", None) if repo is not None else None
    if callable(getter):
        return getter(content_id=content_id) or {}
    return {}


def _save_prepared_project(
    content_id: str, slug: str, revision: int | None, content_hash: str, lines_hash: str,
) -> dict:
    repo = _content_repository()
    saver = getattr(repo, "save_prepared_video_project", None) if repo is not None else None
    if not callable(saver):
        raise RuntimeError("SQLite video_projects repository is unavailable")
    return saver(
        content_id=content_id,
        video_slug=slug,
        prepared_revision=revision,
        prepared_content_hash=content_hash,
        prepared_lines_hash=lines_hash,
        allowed_existing_statuses={"Draft", "Render_Done"},
    )


def _transition_video_project(content_id: str, status: str, allowed_from: set[str]) -> dict:
    repo = _content_repository()
    transition = getattr(repo, "transition_video_project", None) if repo is not None else None
    if not callable(transition):
        raise RuntimeError("SQLite video_projects repository is unavailable")
    result = transition(content_id, status, allowed_from=allowed_from)
    if result is None:
        raise RuntimeError("Video project does not exist")
    return result


def _approve_video_project(content_id: str, asset_hashes: dict[str, str]) -> dict:
    repo = _content_repository()
    approve = getattr(repo, "approve_video_project_assets", None) if repo is not None else None
    if not callable(approve):
        raise RuntimeError("SQLite asset-approval repository is unavailable")
    result = approve(
        content_id, asset_hashes, allowed_from={"Awaiting_Image_Review"}
    )
    if result is None:
        raise RuntimeError("Video project does not exist")
    return result


def _invalidate_video_project_approval(content_id: str) -> None:
    repo = _content_repository()
    invalidate = (
        getattr(repo, "invalidate_video_project_approval", None)
        if repo is not None else None
    )
    if not callable(invalidate):
        raise RuntimeError("SQLite asset-approval repository is unavailable")
    if invalidate(content_id) is None:
        raise RuntimeError("Video project does not exist")


def _record_video_slug(record: dict) -> str:
    prepared = record.get("project_video_slug") or record.get("prepared_video_slug")
    if isinstance(prepared, str) and prepared.strip():
        return slugify(prepared.strip())
    content_id = str(record.get("id") or "").strip()
    if content_id and VIDEOS_DIR.is_dir():
        for project_dir in VIDEOS_DIR.iterdir():
            meta_path = project_dir / "meta.json"
            if not project_dir.is_dir() or is_delete_pending(project_dir) or not meta_path.is_file():
                continue
            try:
                owner = str(json.loads(meta_path.read_text(encoding="utf-8")).get("content_id") or "")
            except (OSError, json.JSONDecodeError, AttributeError):
                continue
            if owner == content_id:
                return slugify(project_dir.name)
    explicit = record.get("video_slug") or record.get("slug")
    if isinstance(explicit, str) and explicit.strip():
        explicit_slug = slugify(explicit.strip())
        explicit_dir = VIDEOS_DIR / explicit_slug
        if explicit_dir.is_dir() and not is_delete_pending(explicit_dir):
            try:
                owner = str(json.loads(
                    (explicit_dir / "meta.json").read_text(encoding="utf-8")
                ).get("content_id") or "")
            except (OSError, json.JSONDecodeError, AttributeError):
                owner = ""
            if not owner or owner == content_id:
                return explicit_slug
    else:
        explicit_slug = ""
    legacy = explicit_slug or slugify(
        f"{record.get('topic_a', '')}-vs-{record.get('topic_b', '')}"
    )
    legacy_dir = VIDEOS_DIR / legacy
    if legacy and legacy_dir.is_dir() and not is_delete_pending(legacy_dir):
        meta_path = legacy_dir / "meta.json"
        try:
            owner = str(json.loads(meta_path.read_text(encoding="utf-8")).get("content_id") or "")
        except (OSError, json.JSONDecodeError, AttributeError):
            owner = ""
        if not owner or owner == content_id:
            return legacy
    digest = hashlib.sha256((content_id or legacy or "video").encode("utf-8")).hexdigest()[:8]
    base = legacy or "video"
    return f"{base[:51].rstrip('-')}-{digest}"


def _json_hash(value) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _content_snapshot(record: dict) -> tuple[int | None, str]:
    revision = record.get("revision")
    try:
        revision = int(revision) if revision is not None else None
    except (TypeError, ValueError):
        revision = None
    content_hash = str(record.get("content_hash") or "").strip()
    if not content_hash:
        ignored = {
            "status", "project_status", "project_id", "project_video_slug",
            "prepared_revision", "prepared_content_hash", "prepared_lines_hash",
        }
        content_hash = _json_hash({k: v for k, v in record.items() if k not in ignored})
    return revision, content_hash


def _read_prepared_project(vdir: Path) -> tuple[dict, list[dict]]:
    try:
        meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
        lines = json.loads((vdir / "lines.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("Project chưa được prepare hoặc JSON không hợp lệ") from exc
    if not isinstance(meta, dict) or not isinstance(lines, list):
        raise RuntimeError("Project meta/lines không đúng định dạng")
    return meta, lines


def _assert_prepared_snapshot(record: dict, project: dict, meta: dict, lines: list[dict]) -> None:
    revision, content_hash = _content_snapshot(record)
    prepared_revision = project.get("prepared_revision", meta.get("prepared_content_revision"))
    prepared_content_hash = str(
        project.get("prepared_content_hash") or meta.get("prepared_content_hash") or ""
    )
    prepared_lines_hash = str(
        project.get("prepared_lines_hash") or meta.get("prepared_lines_hash") or ""
    )
    if str(meta.get("content_id") or "") != str(record.get("id") or ""):
        raise RuntimeError("Project không thuộc content hiện tại")
    if prepared_revision is not None and revision is not None and int(prepared_revision) != revision:
        raise RuntimeError("Nội dung đã thay đổi sau khi prepare; cần prepare ảnh lại")
    if not prepared_content_hash or prepared_content_hash != content_hash:
        raise RuntimeError("Nội dung đã thay đổi sau khi prepare; cần prepare ảnh lại")
    if not prepared_lines_hash or prepared_lines_hash != _json_hash(lines):
        raise RuntimeError("lines.json đã thay đổi sau khi prepare; cần prepare ảnh lại")


def _validate_review_image(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise HTTPException(422, f"Thiếu ảnh review bắt buộc: {path.name}")
    try:
        with Image.open(path) as image:
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise HTTPException(422, f"Ảnh review không hợp lệ: {path.name}") from exc


def _required_project_images(vdir: Path, lines: list[dict]) -> list[Path]:
    if len(lines) != 12:
        raise HTTPException(422, f"Kịch bản phải có đúng 12 dòng, hiện có {len(lines)}")
    try:
        line_ids = [int(line.get("id")) for line in lines]
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, "ID dòng kịch bản phải là số từ 1 đến 12") from exc
    if sorted(line_ids) != list(range(1, 13)):
        raise HTTPException(422, "ID dòng kịch bản phải duy nhất và đủ từ 1 đến 12")
    assets = vdir / "assets"
    required = [
        assets / "thumbnail.png", assets / "cta.png",
        assets / "card-left.png", assets / "card-right.png",
    ]
    required.extend(
        assets / f"scene-{line_id}.png"
        for line_id in line_ids
    )
    return required


def _validate_prepared_project(vdir: Path, lines: list[dict]) -> None:
    if not vdir.is_dir() or not (vdir / "meta.json").is_file() or not (vdir / "lines.json").is_file():
        raise HTTPException(422, "Project video chưa được prepare đầy đủ")
    for path in _required_project_images(vdir, lines):
        _validate_review_image(path)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _asset_hash_manifest(vdir: Path, lines: list[dict]) -> dict[str, str]:
    _validate_prepared_project(vdir, lines)
    return {
        path.relative_to(vdir).as_posix(): _file_sha256(path)
        for path in _required_project_images(vdir, lines)
    }


def _assert_approved_assets(
    project: dict, vdir: Path, lines: list[dict], *, content_id: str | None = None,
) -> None:
    def invalidate() -> None:
        if not content_id:
            return
        try:
            _invalidate_video_project_approval(content_id)
        except Exception:
            logger.exception("Could not invalidate stale asset approval for %s", content_id)

    approved = project.get("approved_asset_hashes")
    if not isinstance(approved, dict) or len(approved) != 16:
        invalidate()
        raise RuntimeError("Project chưa có snapshot 16 ảnh đã duyệt; cần duyệt ảnh lại")
    try:
        current = _asset_hash_manifest(vdir, lines)
    except HTTPException:
        invalidate()
        raise
    if current != approved:
        invalidate()
        raise RuntimeError("Ảnh đã thay đổi sau khi duyệt; cần duyệt ảnh lại")


def _project_images_ready(vdir: Path) -> bool:
    if not vdir.is_dir():
        return False
    try:
        _, lines = _read_prepared_project(vdir)
        _validate_prepared_project(vdir, lines)
        return True
    except (HTTPException, RuntimeError):
        return False


def load_script_data(script_path: str) -> dict:
    """Parse a script file (.json or .md with JSON or numbered list) into a full data dict."""
    p = Path(script_path)
    if not p.is_absolute():
        candidates = [CONTENT_DIR / p, WEBAPP_DIR / p, CONTENT_DIR.parent / p]
        p = next((c for c in candidates if c.exists()), p)
    
    if not p.exists():
        return {}
    
    text = p.read_text(encoding="utf-8").strip()
    
    # Try parsing JSON
    try:
        clean_text = re.sub(r"```(?:json)?\s*", "", text).strip().rstrip("`")
        m = re.search(r"\{[\s\S]*\}", clean_text)
        if m:
            data = json.loads(m.group())
            if isinstance(data, dict) and "lines" in data:
                return data
    except Exception:
        pass

    # Fallback to numbered list parsing
    lines = []
    for raw_line in text.split("\n"):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        m = re.match(r"^(\d+)[.\)]\s+(.+)$", raw_line)
        if m:
            idx = int(m.group(1))
            txt = m.group(2).strip()
            lines.append({"id": len(lines) + 1, "text": txt, "role": "content"})
    
    return {"lines": lines}


def parse_script_md(script_path: str) -> list[dict]:
    """Parse a script file into lines JSON format [{id, text, role}]."""
    data = load_script_data(script_path)
    return data.get("lines", [])


def resolve_image_path(img_path: str) -> Optional[Path]:
    """Resolve an image path from CSV (could be absolute or relative)."""
    if not img_path or not img_path.strip():
        return None
    p = Path(img_path.strip())
    # Absolute path
    if p.is_absolute() and p.exists():
        return p
    # Relative to webapp data
    candidates = [
        WEBAPP_DIR / p,
        WEBAPP_DIR / "data" / p,
        CONTENT_DIR / p,
        CONTENT_DIR.parent / p,
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def update_csv_status(row_id: str, new_status: str):
    """Update a row's status in the CSV file."""
    if not CSV_FILE.exists():
        return
    rows = []
    with open(CSV_FILE, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        for row in reader:
            if row.get("id") == row_id:
                row["status"] = new_status
            rows.append(row)
    with open(CSV_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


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


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("/csv-rows")
def get_csv_rows(status: Optional[str] = None):
    """Transitional list route backed by SQLite first, then legacy CSV."""
    rows = _load_batch_rows()
    result = []
    for row in rows:
        content_status = str(row.get("status") or "Draft").strip()
        project_status = str(row.get("project_status") or "").strip()
        display_status = project_status or content_status
        if status and display_status.lower() != status.lower():
            continue
        video_slug = _record_video_slug(row)
        project_dir = VIDEOS_DIR / video_slug
        project_pending_delete = is_delete_pending(project_dir)
        project_assets = project_dir / "assets"
        # Prepared/reviewed project assets take precedence; CSV paths remain a
        # migration fallback for projects that have not been prepared yet.
        has_thumbnail = (not project_pending_delete and (project_assets / "thumbnail.png").is_file()) or resolve_image_path(row.get("thumbnail_path", "")) is not None
        has_cta = (not project_pending_delete and (project_assets / "cta.png").is_file()) or resolve_image_path(row.get("cta_path", "")) is not None
        has_card_left = (not project_pending_delete and (project_assets / "card-left.png").is_file()) or resolve_image_path(row.get("card_left_path", "")) is not None
        has_card_right = (not project_pending_delete and (project_assets / "card-right.png").is_file()) or resolve_image_path(row.get("card_right_path", "")) is not None
        has_script = isinstance(row.get("lines"), list) and bool(row.get("lines"))
        has_script = has_script or bool(str(row.get("script_path") or "").strip())
        
        result.append({
            "id": row.get("id", ""),
            "video_slug": video_slug,
            "channel": row.get("channel", ""),
            "topic_a": row.get("topic_a", ""),
            "topic_b": row.get("topic_b", ""),
            "title_a": row.get("title_a", ""),
            "title_b": row.get("title_b", ""),
            "hook_text": row.get("hook_text", ""),
            "cta_text": row.get("cta_text", ""),
            "status": display_status,
            "content_status": content_status,
            "project_status": project_status or None,
            "has_script": has_script,
            "has_thumbnail": has_thumbnail,
            "has_cta": has_cta,
            "has_card_left": has_card_left,
            "has_card_right": has_card_right,
            "images_ready": (
                _project_images_ready(project_dir) if project_dir.is_dir() and not project_pending_delete
                else has_thumbnail and has_cta and has_card_left and has_card_right
            ),
        })
    return result


def _approve_batch_images_unlocked(content_id: str):
    """Promote a prepared project only after its intro/outro images pass review."""
    record = _get_content_record(content_id)
    if not record:
        raise HTTPException(404, "Không tìm thấy nội dung")
    project = _get_video_project(content_id)
    if project and str(project.get("status") or "").strip() != "Awaiting_Image_Review":
        raise HTTPException(
            409,
            "Chỉ project ở trạng thái Awaiting_Image_Review mới được duyệt ảnh",
        )
    slug = _record_video_slug(record)
    vdir = _live_batch_project(slug)
    try:
        lines = json.loads((vdir / "lines.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(422, "Project video chưa có lines.json hợp lệ") from exc
    if not isinstance(lines, list) or not lines:
        raise HTTPException(422, "Project video chưa có dòng kịch bản")
    _validate_prepared_project(vdir, lines)
    if not project:
        meta, lines = _read_prepared_project(vdir)
        revision, content_hash = _content_snapshot(record)
        lines_hash = _json_hash(lines)
        project = _save_prepared_project(
            content_id, slug, revision, content_hash, lines_hash
        )
        meta.update({
            "content_id": content_id,
            "prepared_content_revision": revision,
            "prepared_content_hash": content_hash,
            "prepared_lines_hash": lines_hash,
        })
        (vdir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    meta, lines = _read_prepared_project(vdir)
    try:
        _assert_prepared_snapshot(record, project, meta, lines)
        approved_assets = _asset_hash_manifest(vdir, lines)
        _approve_video_project(content_id, approved_assets)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "status": "Ready_To_Render",
        "content_id": content_id,
        "slug": slug,
        "thumbnail_url": f"/media/videos/{slug}/assets/thumbnail.png",
        "cta_url": f"/media/videos/{slug}/assets/cta.png",
    }


@router.post("/{content_id}/approve-images")
async def approve_batch_images(content_id: str):
    record = _get_content_record(content_id)
    if not record:
        raise HTTPException(404, "Không tìm thấy nội dung")
    slug = _record_video_slug(record)
    from api.pipeline import _PIPELINE_LOCKS
    project_lock = _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())
    if project_lock.locked():
        raise HTTPException(409, "Project đang được upload/render ở tác vụ khác")
    async with project_lock:
        return _approve_batch_images_unlocked(content_id)


class BatchPrepareReq(BaseModel):
    row_ids: list[str]
    avatar_folder: str = "Orange Colour Avatar"
    tts_engine: str = "gtts"
    bgm_file: str = "bgm-energetic.mp3"


@router.post("/prepare")
def prepare_batch(req: BatchPrepareReq):
    """Validate selected rows before batch render."""
    rows = parse_csv()
    row_map = {r["id"]: r for r in rows}
    
    results = []
    for rid in req.row_ids:
        row = row_map.get(rid)
        if not row:
            results.append({"id": rid, "valid": False, "reason": "Row not found in CSV"})
            continue
        
        # Check script
        script_path = row.get("script_path", "").strip()
        lines = parse_script_md(script_path) if script_path else []
        
        # Check avatar
        avatar_dir = AVATARS_DIR / req.avatar_folder
        has_avatar = avatar_dir.exists()
        
        valid = len(lines) >= 4 and has_avatar
        reason = ""
        if len(lines) < 4:
            reason = f"Script chi co {len(lines)} dong (can it nhat 4)"
        elif not has_avatar:
            reason = f"Avatar folder '{req.avatar_folder}' khong ton tai"
        
        results.append({
            "id": rid,
            "valid": valid,
            "reason": reason,
            "line_count": len(lines),
            "has_avatar": has_avatar,
            "topic": f"{row.get('topic_a', '')} vs {row.get('topic_b', '')}",
        })
    
    return {
        "total": len(req.row_ids),
        "valid": sum(1 for r in results if r["valid"]),
        "items": results,
    }


# ── Batch WebSocket Pipeline ─────────────────────────────────────────────────

async def _run_proc(cmd: list, cwd: Path, ws: WebSocket, step_label: str) -> bool:
    """Run a subprocess, streaming output to WebSocket."""
    if sys.platform == "win32":
        resolved = ["cmd", "/c"] + [str(c) for c in cmd]
    else:
        resolved = [str(c) for c in cmd]
    try:
        await ws.send_json({"type": "log", "step": step_label, "msg": f"$ {' '.join(str(c) for c in cmd)}"})
        proc = await asyncio.create_subprocess_exec(
            *resolved, cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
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


@router.websocket("/ws")
async def batch_ws(websocket: WebSocket):
    """Batch pipeline WebSocket — renders multiple videos sequentially."""
    await websocket.accept()
    
    try:
        # Receive config from client
        config = await websocket.receive_json()
        row_ids = config.get("row_ids", [])
        mode = str(config.get("mode") or "legacy").strip().lower()
        if mode not in {"legacy", "prepare_images", "render_ready"}:
            await websocket.send_json({
                "type": "error",
                "step": "validation",
                "msg": f"Batch mode không hợp lệ: {mode}",
            })
            return
        avatar_folder = config.get("avatar_folder", "Orange Colour Avatar")
        tts_engine = config.get("tts_engine", "gtts")
        bgm_file = config.get("bgm_file", "bgm-energetic.mp3")
        bgm_volume = config.get("bgm_volume", 0.2)
        try:
            bgm_volume = float(bgm_volume)
        except (ValueError, TypeError):
            bgm_volume = 0.2
        
        rows = _load_batch_rows()
        row_map = {r["id"]: r for r in rows}
        env = read_env()
        total = len(row_ids)
        completed = 0
        failed = 0
        
        # Find existing node_modules to reuse
        existing_nm = None
        for v in VIDEOS_DIR.iterdir():
            nm = v / "node_modules"
            if nm.exists():
                existing_nm = nm
                break
        
        for idx, rid in enumerate(row_ids):
            row = row_map.get(rid)
            if not row:
                await websocket.send_json({
                    "type": "batch_skip", "row_id": rid,
                    "msg": f"Row '{rid}' not found", "current": idx + 1, "total": total
                })
                failed += 1
                continue

            # Fetch the complete canonical payload; list endpoints may return summaries.
            detailed = _get_content_record(rid)
            if detailed:
                row = {**row, **detailed}
            row_status = str(row.get("status") or "Draft").strip()
            project = _get_video_project(rid)
            project_status = str(project.get("status") or "").strip()
            if mode == "prepare_images" and row_status not in {"Ready", "Draft"}:
                await websocket.send_json({
                    "type": "batch_skip", "row_id": rid,
                    "msg": "Chỉ content Ready hoặc Draft mới được prepare ảnh",
                    "current": idx + 1, "total": total,
                })
                failed += 1
                continue
            if mode == "prepare_images" and project_status in {
                "Awaiting_Image_Review", "Ready_To_Render"
            }:
                await websocket.send_json({
                    "type": "batch_skip", "row_id": rid,
                    "msg": f"Project đang ở {project_status}; không được hạ trạng thái bằng prepare lại",
                    "current": idx + 1, "total": total,
                })
                failed += 1
                continue
            if mode == "render_ready" and project_status != "Ready_To_Render":
                await websocket.send_json({
                    "type": "batch_skip", "row_id": rid,
                    "msg": "Project chưa được duyệt ảnh (cần Ready_To_Render)",
                    "current": idx + 1, "total": total,
                })
                failed += 1
                continue
            
            topic_a = row.get("topic_a", "")
            topic_b = row.get("topic_b", "")
            slug = _record_video_slug(row)
            
            await websocket.send_json({
                "type": "batch_start", "row_id": rid, "slug": slug,
                "topic": f"{topic_a} vs {topic_b}",
                "current": idx + 1, "total": total
            })
            
            project_lock = None
            lock_acquired = False
            try:
                from api.pipeline import _PIPELINE_LOCKS
                project_lock = _PIPELINE_LOCKS.setdefault(slug, asyncio.Lock())
                if project_lock.locked():
                    await websocket.send_json({
                        "type": "batch_skip", "row_id": rid, "slug": slug,
                        "msg": "Project đang được upload/render ở tác vụ khác",
                        "current": idx + 1, "total": total,
                    })
                    failed += 1
                    continue
                await project_lock.acquire()
                lock_acquired = True
                # ── Setup video directory ────────────────────────────────
                vdir = _live_batch_project(slug)
                if mode == "render_ready" and (
                    not (vdir / "meta.json").is_file()
                    or not (vdir / "lines.json").is_file()
                ):
                    raise RuntimeError("Project chưa được prepare; hãy chạy prepare_images trước")
                vdir.mkdir(parents=True, exist_ok=True)
                assets_dir = vdir / "assets"
                (assets_dir / "vo").mkdir(parents=True, exist_ok=True)
                (assets_dir / "avatar").mkdir(parents=True, exist_ok=True)
                (vdir / "renders").mkdir(exist_ok=True)
                
                # Copy templates
                for tmpl in ["package.json", "hyperframes.json", "meta.json"]:
                    if mode == "render_ready":
                        continue
                    src = TEMPLATES_DIR / tmpl
                    dst = vdir / tmpl
                    if src.exists() and not dst.exists():
                        shutil.copy(src, dst)
                
                scripts_dst = vdir / "scripts"
                scripts_dst.mkdir(exist_ok=True)
                tmpl_scripts = TEMPLATES_DIR / "scripts"
                if mode != "render_ready" and tmpl_scripts.exists():
                    for f in tmpl_scripts.glob("*"):
                        dst = scripts_dst / f.name
                        if not dst.exists():
                            shutil.copy(f, dst)
                
                # Copy images from CSV paths
                for csv_key, asset_name in [
                    ("thumbnail_path", "thumbnail.png"),
                    ("card_left_path", "card-left.png"),
                    ("card_right_path", "card-right.png"),
                ]:
                    if mode == "render_ready":
                        continue
                    img = resolve_image_path(row.get(csv_key, ""))
                    if img:
                        dest = assets_dir / asset_name
                        if not dest.exists() or dest.stat().st_size == 0:
                            shutil.copy(img, dest)
                
                # Copy scene images
                for csv_key in ["scene_4_path", "scene_5_path", "scene_6_path", "scene_7_path"]:
                    if mode == "render_ready":
                        continue
                    img = resolve_image_path(row.get(csv_key, ""))
                    if img:
                        # Extract scene number from key: scene_4_path → scene-4.png
                        num = csv_key.split("_")[1]
                        dest = assets_dir / f"scene-{num}.png"
                        if not dest.exists():
                            shutil.copy(img, dest)
                
                # Copy BGM
                bgm_src = MUSIC_DIR / bgm_file
                if mode != "render_ready" and bgm_src.exists():
                    dest_bgm = assets_dir / bgm_file
                    if not dest_bgm.exists():
                        shutil.copy(bgm_src, dest_bgm)
                
                # Parse script (JSON or Markdown)
                script_path = str(row.get("script_path") or "").strip()
                existing_project_meta = {}
                if mode == "render_ready":
                    existing_project_meta, prepared_lines = _read_prepared_project(vdir)
                    project = _get_video_project(rid)
                    _assert_prepared_snapshot(row, project, existing_project_meta, prepared_lines)
                    _assert_approved_assets(
                        project, vdir, prepared_lines, content_id=rid
                    )
                    script_data = {**existing_project_meta, "lines": prepared_lines}
                    avatar_folder = str(existing_project_meta.get("avatar_folder") or avatar_folder)
                    tts_engine = str(existing_project_meta.get("tts_engine") or tts_engine)
                    bgm_file = str(existing_project_meta.get("bgm_file") or bgm_file)
                    bgm_volume = existing_project_meta.get("bgm_volume", bgm_volume)
                elif isinstance(row.get("lines"), list):
                    script_data = row
                else:
                    script_data = load_script_data(script_path) if script_path else {}
                lines = script_data.get("lines", [])
                if not lines:
                    await websocket.send_json({
                        "type": "batch_error", "row_id": rid, "slug": slug,
                        "msg": f"Khong parse duoc script: {script_path}",
                        "current": idx + 1, "total": total
                    })
                    failed += 1
                    continue

                # ── Auto Flowkit image generation if images are missing ──
                core_images = [
                    assets_dir / "thumbnail.png", assets_dir / "cta.png",
                    assets_dir / "card-left.png", assets_dir / "card-right.png",
                ]
                scene_images = [
                    assets_dir / f"scene-{line.get('id', i + 1)}.png"
                    for i, line in enumerate(lines)
                ]
                has_key_imgs = all(path.is_file() and path.stat().st_size > 0 for path in core_images[:3])
                has_all_review_images = all(
                    path.is_file() and path.stat().st_size > 0
                    for path in core_images + scene_images
                )
                needs_flowkit = (
                    mode == "prepare_images" and not has_all_review_images
                ) or (mode == "legacy" and not has_key_imgs)
                if needs_flowkit:
                    await websocket.send_json({
                        "type": "batch_step", "row_id": rid, "step": "flowkit_check",
                        "msg": f"Thieu anh card/thumbnail cho {slug}. Dang tu dong goi Flowkit sinh 16 anh..."
                    })
                    try:
                        from api.flowkit import generate_all_images, download_flowkit_images, FlowkitGenerateRequest, DownloadImagesRequest, FLOWKIT_API
                        import httpx
                        
                        thumb_p = script_data.get("thumbnail_prompt") or f"Photorealistic vertical comparison thumbnail for {topic_a} vs {topic_b}"
                        cta_p = script_data.get("cta_prompt") or f"Photorealistic vertical CTA scene for {topic_a} vs {topic_b}"
                        left_p = script_data.get("left_prompt") or f"Photorealistic vertical card representing {topic_a}"
                        right_p = script_data.get("right_prompt") or f"Photorealistic vertical card representing {topic_b}"
                        
                        fk_req = FlowkitGenerateRequest(
                            video_slug=slug,
                            topic_a=topic_a,
                            topic_b=topic_b,
                            thumbnail_prompt=thumb_p,
                            cta_prompt=cta_p,
                            left_prompt=left_p,
                            right_prompt=right_p,
                            scenes=[{"id": l.get("id", i+1), "image_prompt": l.get("image_prompt", "") or f"Scene for line {i+1}"} for i, l in enumerate(lines)]
                        )
                        
                        gen_res = await generate_all_images(fk_req)
                        fk_vid_id = gen_res.get("video_id")
                        if fk_vid_id:
                            await websocket.send_json({
                                "type": "batch_step", "row_id": rid, "step": "flowkit_poll",
                                "msg": f"Da gui request sang Flowkit (video_id={fk_vid_id}). Dang cho sinh anh..."
                            })
                            poll_start = asyncio.get_event_loop().time()
                            while asyncio.get_event_loop().time() - poll_start < 180:
                                await asyncio.sleep(4)
                                try:
                                    async with httpx.AsyncClient(verify=False) as client:
                                        st_resp = await client.get(f"{FLOWKIT_API}/requests/batch-status?video_id={fk_vid_id}&type=GENERATE_IMAGE", timeout=5.0)
                                        if st_resp.status_code == 200:
                                            st_data = st_resp.json()
                                            tot = st_data.get("total", 0)
                                            comp = st_data.get("completed", 0)
                                            await websocket.send_json({"type": "log", "step": f"[{rid}] flowkit", "msg": f"Flowkit progress: {comp}/{tot}"})
                                            if tot > 0 and comp >= tot:
                                                break
                                except Exception:
                                    pass
                            
                            await websocket.send_json({
                                "type": "batch_step", "row_id": rid, "step": "flowkit_download",
                                "msg": "Tai anh tu Flowkit ve thu muc assets..."
                            })
                            dl_req = DownloadImagesRequest(video_slug=slug, video_id=fk_vid_id)
                            await download_flowkit_images(dl_req)
                        elif mode == "prepare_images":
                            raise RuntimeError("Flowkit không trả về video_id")
                    except Exception as fk_err:
                        if mode == "prepare_images":
                            raise RuntimeError(f"Không thể prepare ảnh bằng Flowkit: {fk_err}") from fk_err
                        await websocket.send_json({
                            "type": "log", "step": f"[{rid}] flowkit_warning",
                            "msg": f"Canh bao Flowkit: {fk_err}. Tiep tuc render voi anh hien co..."
                        })
                
                # Write meta.json and lines.json
                ghost_word = script_data.get("ghost_word") or row.get("ghost_word") or "VS"
                hook_text = script_data.get("hook_text") or row.get("hook_text", "")
                cta_text = script_data.get("cta_text") or row.get("cta_text", "")
                
                existing_meta = {}
                meta_path = vdir / "meta.json"
                if meta_path.is_file():
                    try:
                        existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        existing_meta = {}
                if mode == "render_ready":
                    meta = existing_project_meta
                else:
                    revision, content_hash = _content_snapshot(row)
                    lines_hash = _json_hash(lines)
                    meta = {
                        **existing_meta,
                        "id": slug,
                        "content_id": rid,
                        "name": f"{topic_a} vs {topic_b}",
                        "topic_a": topic_a,
                        "topic_b": topic_b,
                        "title_a": row.get("title_a", topic_a.upper()),
                        "title_b": row.get("title_b", topic_b.upper()),
                        "ghost_word": ghost_word,
                        "hook_text": hook_text,
                        "cta_text": cta_text,
                        "duration": 40,
                        "avatar_folder": avatar_folder,
                        "tts_engine": tts_engine,
                        "bgm_file": bgm_file,
                        "bgm_volume": bgm_volume,
                        "aspect_ratio": "9:16",
                        "line_count": len(lines),
                    }
                    if mode == "prepare_images":
                        meta.update({
                            "prepared_content_revision": revision,
                            "prepared_content_hash": content_hash,
                            "prepared_lines_hash": lines_hash,
                        })
                    (vdir / "meta.json").write_text(
                        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                    (vdir / "lines.json").write_text(
                        json.dumps(lines, ensure_ascii=False, indent=2), encoding="utf-8")
                
                await websocket.send_json({
                    "type": "batch_step", "row_id": rid, "step": "setup",
                    "msg": f"Setup done: {len(lines)} lines, slug={slug}"
                })

                if mode == "prepare_images":
                    try:
                        _validate_prepared_project(vdir, lines)
                    except HTTPException as exc:
                        raise RuntimeError(
                            f"Ảnh prepare chưa đầy đủ/hợp lệ: {exc.detail}"
                        ) from exc
                    _save_prepared_project(
                        rid, slug, revision, content_hash, lines_hash
                    )
                    completed += 1
                    available = [
                        path.name for path in core_images + scene_images
                        if path.is_file() and path.stat().st_size > 0
                    ]
                    await websocket.send_json({
                        "type": "batch_review_ready",
                        "row_id": rid,
                        "slug": slug,
                        "status": "Awaiting_Image_Review",
                        "available_images": available,
                        "current": idx + 1,
                        "total": total,
                        "msg": "Ảnh đã được prepare; hãy duyệt Thumbnail/CTA trước khi render",
                    })
                    continue
                
                # ── STEP 1: npm install ──────────────────────────────────
                if not (vdir / "node_modules").exists():
                    if existing_nm:
                        await websocket.send_json({
                            "type": "batch_step", "row_id": rid, "step": "npm_copy",
                            "msg": "Copying node_modules from existing video..."
                        })
                        shutil.copytree(existing_nm, vdir / "node_modules")
                    else:
                        ok = await _run_proc(
                            ["npm", "install", "--ignore-scripts"],
                            vdir, websocket, f"[{rid}] npm install"
                        )
                        if not ok:
                            failed += 1
                            continue
                        existing_nm = vdir / "node_modules"
                
                # ── STEP 2: Process avatars ──────────────────────────────
                avatar_src = AVATARS_DIR / avatar_folder
                avatar_out = vdir / "assets" / "avatar"
                ok = await _run_proc(
                    [sys.executable, str(SCRIPTS_DIR / "process_avatars.py"),
                     "--avatar-dir", str(avatar_src), "--output-dir", str(avatar_out)],
                    WEBAPP_DIR, websocket, f"[{rid}] avatars"
                )
                if not ok:
                    failed += 1
                    continue
                
                # ── STEP 3: TTS ──────────────────────────────────────────
                ok = await _run_proc(
                    [sys.executable, str(SCRIPTS_DIR / "gen_vo.py"),
                     "--video-dir", str(vdir),
                     "--tts", tts_engine,
                     "--lines-json", str(vdir / "lines.json")],
                    WEBAPP_DIR, websocket, f"[{rid}] tts"
                )
                if not ok:
                    failed += 1
                    continue
                
                # ── STEP 4: Speedup ──────────────────────────────────────
                tts_speed = env.get("TTS_SPEED", "1.25")
                try:
                    speed_val = float(tts_speed)
                except ValueError:
                    speed_val = 1.25
                
                if speed_val != 1.0:
                    ok = await _run_proc(
                        [sys.executable, str(SCRIPTS_DIR / "speedup_vo.py"),
                         "--video-dir", str(vdir), "--speed", str(speed_val)],
                        WEBAPP_DIR, websocket, f"[{rid}] speedup"
                    )
                    if not ok:
                        failed += 1
                        continue
                else:
                    # Measure durations for raw VO
                    vo_dir = vdir / "assets" / "vo"
                    raw_durs = {}
                    for mp3 in sorted(vo_dir.glob("line-*.mp3")):
                        try:
                            proc = await asyncio.create_subprocess_exec(
                                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "default=noprint_wrappers=1:nokey=1", str(mp3),
                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                            )
                            out, _ = await proc.communicate()
                            raw_durs[mp3.stem] = round(float(out.decode().strip()), 3)
                        except Exception:
                            pass
                    if raw_durs:
                        (vo_dir / "durations.json").write_text(
                            json.dumps(raw_durs, indent=2), encoding="utf-8")
                
                # ── STEP 5: Generate HTML ────────────────────────────────
                # Import generate_html from pipeline module
                from api.pipeline import generate_html
                
                lines_data = json.loads((vdir / "lines.json").read_text(encoding="utf-8"))
                dur_file = vdir / "assets" / "vo" / "durations.json"
                durations = {}
                if dur_file.exists():
                    durations = json.loads(dur_file.read_text(encoding="utf-8"))
                
                content_lines = [l for l in lines_data if l.get("role", "content") == "content"]
                if not content_lines:
                    content_lines = lines_data
                
                reindexed_lines = []
                reindexed_durs = {}
                for i, l in enumerate(content_lines):
                    reindexed_lines.append({**l, "id": i + 1})
                    orig_id = l.get("id", i + 1)
                    for dkey in [f"line-{orig_id}", str(orig_id), f"line-{i+1}", str(i+1)]:
                        if dkey in durations:
                            reindexed_durs[str(i + 1)] = durations[dkey]
                            break
                
                # Re-index VO files
                vo_dir = vdir / "assets" / "vo"
                if vo_dir.exists():
                    for i, l in enumerate(content_lines):
                        orig_id = l.get("id", i + 1)
                        new_idx = i + 1
                        src_file = vo_dir / f"line-{orig_id}.mp3"
                        dst_file = vo_dir / f"content-{new_idx}.mp3"
                        if src_file.exists():
                            shutil.copy(src_file, dst_file)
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
                    if reindexed_durs:
                        (vo_dir / "durations.json").write_text(
                            json.dumps(reindexed_durs, indent=2), encoding="utf-8")
                
                html_content = generate_html(slug, meta, reindexed_lines, reindexed_durs, env)
                (vdir / "index.html").write_text(html_content, encoding="utf-8")
                
                await websocket.send_json({
                    "type": "batch_step", "row_id": rid, "step": "html",
                    "msg": "HTML composition generated"
                })
                
                # ── STEP 6: Render ───────────────────────────────────────
                from api.pipeline import snapshot_render_outputs, select_render_output, persist_latest_render
                if mode == "render_ready":
                    latest_record = _get_content_record(rid)
                    latest_project = _get_video_project(rid)
                    latest_meta, latest_lines = _read_prepared_project(vdir)
                    _assert_prepared_snapshot(
                        latest_record, latest_project, latest_meta, latest_lines
                    )
                    try:
                        _assert_approved_assets(
                            latest_project, vdir, latest_lines, content_id=rid
                        )
                    except HTTPException as exc:
                        raise RuntimeError(
                            f"Asset render đã thiếu/hỏng sau khi duyệt: {exc.detail}"
                        ) from exc
                renders_before = snapshot_render_outputs(vdir / "renders")
                ok = await _run_proc(
                    ["npm", "run", "render"], vdir, websocket, f"[{rid}] render"
                )
                if not ok:
                    failed += 1
                    continue
                
                render_path = select_render_output(vdir / "renders", renders_before)
                persist_latest_render(vdir / "meta.json", render_path.name)
                if mode == "render_ready":
                    _transition_video_project(rid, "Render_Done", {"Ready_To_Render"})
                completed += 1
                
                render_url = f"/media/videos/{slug}/renders/{render_path.name}"
                
                await websocket.send_json({
                    "type": "batch_done", "row_id": rid, "slug": slug,
                    "render_url": render_url,
                    "current": idx + 1, "total": total,
                    "msg": f"Video {idx + 1}/{total} hoan tat!"
                })
                
            except Exception as e:
                await websocket.send_json({
                    "type": "batch_error", "row_id": rid, "slug": slug if 'slug' in dir() else rid,
                    "msg": str(e), "current": idx + 1, "total": total
                })
                failed += 1
            finally:
                if lock_acquired and project_lock is not None:
                    project_lock.release()
        
        # All done
        await websocket.send_json({
            "type": "batch_complete",
            "total": total, "completed": completed, "failed": failed,
            "msg": f"Batch hoan tat! {completed}/{total} thanh cong, {failed} loi."
        })
        
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "msg": str(e)})
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
