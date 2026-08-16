"""Transactional SQLite repository for scripts shared by single and batch video flows."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from api.content_schema import ContentValidationError, normalize_content_payload
from api.paths import CONTENT_DIR


DEFAULT_DB_PATH = CONTENT_DIR / "content.db"
CONTENT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,119}\Z")
ALLOWED_STATUSES = {
    "Draft", "Needs_Review", "Ready", "Archived",
    # Compatibility states used by the current batch implementation.  They remain
    # explicit so arbitrary client-provided status strings are still rejected.
    "Awaiting_Image_Review", "Ready_To_Render", "Render_Done",
}
PROJECT_STATUSES = {
    "Draft", "Awaiting_Image_Review", "Ready_To_Render", "Render_Done",
}
APPROVED_ASSET_NAMES = {
    "assets/thumbnail.png", "assets/cta.png",
    "assets/card-left.png", "assets/card-right.png",
    *(f"assets/scene-{index}.png" for index in range(1, 13)),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(value: str) -> str:
    ascii_value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    result = re.sub(r"[^a-z0-9]+", "_", ascii_value.lower()).strip("_")
    return result[:90] or "content"


def _validate_status(status: str) -> str:
    value = str(status or "Draft").strip()
    if value not in ALLOWED_STATUSES:
        raise ValueError(f"Unsupported content status: {value}")
    return value


def _validate_project_status(status: str) -> str:
    value = str(status or "Draft").strip()
    if value not in PROJECT_STATUSES:
        raise ValueError(f"Unsupported video project status: {value}")
    return value


def _safe_existing_id(value: Any) -> str | None:
    candidate = str(value or "").strip().lower()
    return candidate if CONTENT_ID_RE.fullmatch(candidate) else None


def merge_legacy_rows(
    sqlite_items: list[dict], legacy_rows: list[dict], csv_path: Path | str,
) -> list[dict]:
    """Merge a partially migrated CSV into SQLite results; SQLite always wins.

    Both the stable content ID and the migration source key are considered.  The
    latter matters when an invalid/duplicate legacy ID was renamed on import.
    """
    source = Path(csv_path).resolve()
    merged = [dict(item) for item in sqlite_items]
    sqlite_ids = {str(item.get("id") or "").strip().lower() for item in merged}
    source_keys = {
        str(item.get("legacy_source_key") or "").strip()
        for item in merged if item.get("legacy_source_key")
    }
    for index, raw in enumerate(legacy_rows, start=2):
        row = dict(raw)
        legacy_id = _safe_existing_id(row.get("id"))
        source_key = f"csv:{source.as_posix()}:{legacy_id or index}"
        if (legacy_id and legacy_id in sqlite_ids) or source_key in source_keys:
            continue
        row["legacy_source_key"] = source_key
        row["_source"] = "legacy_csv"
        merged.append(row)
    return merged


class ContentRepository:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH, *, content_root: Path | str | None = None):
        self.db_path = Path(db_path)
        self.content_root = Path(content_root) if content_root is not None else self.db_path.parent
        self._init_lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def initialize(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            with closing(self._connect()) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS content_scripts (
                        id TEXT PRIMARY KEY,
                        schema_version INTEGER NOT NULL DEFAULT 2,
                        channel TEXT NOT NULL DEFAULT '',
                        topic_a TEXT NOT NULL DEFAULT '',
                        topic_b TEXT NOT NULL DEFAULT '',
                        title_a TEXT NOT NULL DEFAULT '',
                        title_b TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'Draft',
                        revision INTEGER NOT NULL DEFAULT 1,
                        payload_json TEXT NOT NULL,
                        validation_errors_json TEXT NOT NULL DEFAULT '[]',
                        content_hash TEXT NOT NULL,
                        legacy_source_key TEXT UNIQUE,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_content_status_updated
                        ON content_scripts(status, updated_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_content_channel
                        ON content_scripts(channel);
                    CREATE INDEX IF NOT EXISTS idx_content_topics
                        ON content_scripts(topic_a, topic_b);
                    CREATE TABLE IF NOT EXISTS video_projects (
                        id TEXT PRIMARY KEY,
                        content_id TEXT NOT NULL UNIQUE,
                        video_slug TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL DEFAULT 'Draft',
                        prepared_revision INTEGER,
                        prepared_content_hash TEXT,
                        prepared_lines_hash TEXT,
                        approved_assets_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_video_projects_status_updated
                        ON video_projects(status, updated_at DESC);
                    """
                )
                # Forward-compatible bootstrap for databases created by an earlier
                # development build before the revision column was introduced.
                columns = {row[1] for row in conn.execute("PRAGMA table_info(content_scripts)")}
                if "revision" not in columns:
                    conn.execute(
                        "ALTER TABLE content_scripts ADD COLUMN revision INTEGER NOT NULL DEFAULT 1"
                    )
                project_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(video_projects)")
                }
                if "approved_assets_json" not in project_columns:
                    conn.execute(
                        "ALTER TABLE video_projects ADD COLUMN approved_assets_json TEXT NOT NULL DEFAULT '{}'"
                    )
                # A Ready_To_Render project created before asset snapshots existed
                # must be reviewed again; silently accepting it defeats the gate.
                conn.execute(
                    """UPDATE video_projects SET status='Awaiting_Image_Review',updated_at=?
                    WHERE status='Ready_To_Render' AND approved_assets_json='{}'""",
                    (_now(),),
                )
            self._initialized = True

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict:
        payload = json.loads(row["payload_json"])
        result = dict(row)
        result.pop("payload_json", None)
        result.pop("validation_errors_json", None)
        result["payload"] = payload
        # Flat aliases keep existing Wizard/Batch integration simple.
        result.update(payload)
        result["id"] = row["id"]
        result["status"] = row["status"]
        result["channel"] = row["channel"]
        return result

    def list_scripts(
        self, status: str | None = None, search: str | None = None,
        limit: int = 100, offset: int = 0,
    ) -> dict:
        self.initialize()
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(_validate_status(status))
        if search and str(search).strip():
            token = f"%{str(search).strip()}%"
            clauses.append("(id LIKE ? OR channel LIKE ? OR topic_a LIKE ? OR topic_b LIKE ? OR title_a LIKE ? OR title_b LIKE ?)")
            params.extend([token] * 6)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM content_scripts{where} ORDER BY updated_at DESC, id LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return {
            "items": [self._decode(row) for row in rows],
            "total": self.count_scripts(status=status, search=search),
            "limit": limit,
            "offset": offset,
        }

    def count_scripts(self, status: str | None = None, search: str | None = None) -> int:
        self.initialize()
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(_validate_status(status))
        if search and str(search).strip():
            token = f"%{str(search).strip()}%"
            clauses.append("(id LIKE ? OR channel LIKE ? OR topic_a LIKE ? OR topic_b LIKE ? OR title_a LIKE ? OR title_b LIKE ?)")
            params.extend([token] * 6)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM content_scripts{where}", params).fetchone()[0])

    def get_script(self, content_id: str) -> dict | None:
        self.initialize()
        safe_id = _safe_existing_id(content_id)
        if not safe_id:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM content_scripts WHERE id = ?", (safe_id,)).fetchone()
        return self._decode(row) if row else None

    def _insert(
        self, payload: Mapping[str, Any], status: str, channel: str,
        requested_id: str | None = None, legacy_source_key: str | None = None,
    ) -> dict:
        status = _validate_status(status)
        canonical = normalize_content_payload(payload, strict=(status == "Ready"))
        canonical_json = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        base = _safe_existing_id(requested_id) or _slug(f"{canonical['topic_a']}_{canonical['topic_b']}")
        now = _now()

        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if legacy_source_key:
                    existing = conn.execute(
                        "SELECT * FROM content_scripts WHERE legacy_source_key = ?", (legacy_source_key,)
                    ).fetchone()
                    if existing:
                        conn.commit()
                        return self._decode(existing)
                content_id = base
                suffix = 2
                while conn.execute("SELECT 1 FROM content_scripts WHERE id = ?", (content_id,)).fetchone():
                    content_id = f"{base[:110]}_{suffix}"
                    suffix += 1
                conn.execute(
                    """INSERT INTO content_scripts
                    (id,schema_version,channel,topic_a,topic_b,title_a,title_b,status,revision,payload_json,
                     validation_errors_json,content_hash,legacy_source_key,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        content_id, 2, str(channel or "").strip(), canonical["topic_a"],
                        canonical["topic_b"], canonical["title_a"], canonical["title_b"], status, 1,
                        canonical_json, json.dumps(canonical["validation_errors"], ensure_ascii=False),
                        digest, legacy_source_key, now, now,
                    ),
                )
                row = conn.execute("SELECT * FROM content_scripts WHERE id = ?", (content_id,)).fetchone()
                conn.commit()
                return self._decode(row)
            except Exception:
                conn.rollback()
                raise

    def save_script(self, payload: Mapping[str, Any], status: str = "Draft", channel: str = "") -> dict:
        requested = payload.get("id") if isinstance(payload, Mapping) else None
        return self._insert(payload, status, channel, requested_id=str(requested or "") or None)

    def update_script(
        self, content_id: str, payload: Mapping[str, Any], *,
        status: str | None = None, channel: str | None = None,
    ) -> dict | None:
        safe_id = _safe_existing_id(content_id)
        if not safe_id:
            return None
        current = self.get_script(safe_id)
        if not current:
            return None
        next_status = _validate_status(status or current["status"])
        canonical = normalize_content_payload(payload, strict=(next_status == "Ready"))
        canonical_json = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        now = _now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """UPDATE content_scripts SET schema_version=2,channel=?,topic_a=?,topic_b=?,
                    title_a=?,title_b=?,status=?,revision=revision+1,payload_json=?,validation_errors_json=?,
                    content_hash=?,updated_at=? WHERE id=?""",
                    (
                        current["channel"] if channel is None else str(channel).strip(),
                        canonical["topic_a"], canonical["topic_b"], canonical["title_a"],
                        canonical["title_b"], next_status, canonical_json,
                        json.dumps(canonical["validation_errors"], ensure_ascii=False), digest,
                        now, safe_id,
                    ),
                )
                row = conn.execute("SELECT * FROM content_scripts WHERE id = ?", (content_id,)).fetchone()
                conn.commit()
                return self._decode(row) if row else None
            except Exception:
                conn.rollback()
                raise

    def update_content_status(self, content_id: str, status: str) -> dict | None:
        safe_id = _safe_existing_id(content_id)
        if not safe_id:
            return None
        current = self.get_script(safe_id)
        if not current:
            return None
        if status == "Ready":
            # Re-normalize in strict mode before making the script selectable by render flows.
            normalize_content_payload(current["payload"], strict=True)
        status = _validate_status(status)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE content_scripts SET status=?, updated_at=? WHERE id=?",
                (status, _now(), safe_id),
            )
            row = conn.execute("SELECT * FROM content_scripts WHERE id=?", (safe_id,)).fetchone()
            conn.commit()
        return self._decode(row) if row else None

    @staticmethod
    def _decode_project(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        raw = result.pop("approved_assets_json", "{}")
        try:
            assets = json.loads(raw or "{}")
        except (TypeError, json.JSONDecodeError):
            assets = {}
        result["approved_asset_hashes"] = assets if isinstance(assets, dict) else {}
        return result

    def get_video_project(
        self, *, content_id: str | None = None, video_slug: str | None = None,
    ) -> dict | None:
        """Return the single compatibility project for a content item or slug."""
        self.initialize()
        if content_id:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
            return self._decode_project(row)
        if video_slug:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE video_slug=?", (str(video_slug),)
                ).fetchone()
            return self._decode_project(row)
        return None

    def list_video_projects(self) -> list[dict]:
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM video_projects ORDER BY updated_at DESC, id"
            ).fetchall()
        return [self._decode_project(row) for row in rows]

    def save_prepared_video_project(
        self, *, content_id: str, video_slug: str, prepared_revision: int | None,
        prepared_content_hash: str, prepared_lines_hash: str,
        allowed_existing_statuses: set[str] | None = None,
    ) -> dict:
        """Atomically create/update the one active project after prepare succeeds."""
        content_id = str(content_id or "").strip()
        video_slug = str(video_slug or "").strip()
        if not content_id or not video_slug:
            raise ValueError("content_id and video_slug are required")
        allowed = allowed_existing_statuses or {"Draft", "Render_Done"}
        if not allowed.issubset(PROJECT_STATUSES):
            raise ValueError("Unsupported existing video project status")
        now = _now()
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (content_id,)
                ).fetchone()
                slug_owner = conn.execute(
                    "SELECT content_id FROM video_projects WHERE video_slug=?", (video_slug,)
                ).fetchone()
                if slug_owner and slug_owner["content_id"] != content_id:
                    raise ValueError(f"Video slug already belongs to another content: {video_slug}")
                if current and current["status"] not in allowed:
                    raise ValueError(
                        f"Cannot prepare project from status {current['status']}"
                    )
                if current:
                    conn.execute(
                        """UPDATE video_projects SET video_slug=?,status='Awaiting_Image_Review',
                        prepared_revision=?,prepared_content_hash=?,prepared_lines_hash=?,
                        approved_assets_json='{}',updated_at=?
                        WHERE content_id=?""",
                        (
                            video_slug, prepared_revision, str(prepared_content_hash or ""),
                            str(prepared_lines_hash or ""), now, content_id,
                        ),
                    )
                else:
                    conn.execute(
                        """INSERT INTO video_projects
                        (id,content_id,video_slug,status,prepared_revision,prepared_content_hash,
                         prepared_lines_hash,approved_assets_json,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (
                            uuid.uuid4().hex, content_id, video_slug, "Awaiting_Image_Review",
                            prepared_revision, str(prepared_content_hash or ""),
                            str(prepared_lines_hash or ""), "{}", now, now,
                        ),
                    )
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (content_id,)
                ).fetchone()
                conn.commit()
                return self._decode_project(row)
            except Exception:
                conn.rollback()
                raise

    def transition_video_project(
        self, content_id: str, status: str, *, allowed_from: set[str],
    ) -> dict | None:
        """Compare-and-set a project status so concurrent actions cannot demote it."""
        status = _validate_project_status(status)
        if status == "Ready_To_Render":
            raise ValueError(
                "Ready_To_Render requires approve_video_project_assets with a 16-asset snapshot"
            )
        allowed = {_validate_project_status(value) for value in allowed_from}
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                if current is None:
                    conn.commit()
                    return None
                if current["status"] not in allowed:
                    raise ValueError(
                        f"Cannot transition video project from {current['status']} to {status}"
                    )
                conn.execute(
                    "UPDATE video_projects SET status=?,updated_at=? WHERE content_id=?",
                    (status, _now(), str(content_id)),
                )
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                conn.commit()
                return self._decode_project(row)
            except Exception:
                conn.rollback()
                raise

    def approve_video_project_assets(
        self, content_id: str, asset_hashes: Mapping[str, str], *,
        allowed_from: set[str] | None = None,
    ) -> dict | None:
        """Atomically persist the approved asset manifest and promote the project."""
        allowed = allowed_from or {"Awaiting_Image_Review"}
        allowed = {_validate_project_status(value) for value in allowed}
        manifest = {
            str(name): str(digest)
            for name, digest in sorted(dict(asset_hashes or {}).items())
            if str(name) and str(digest)
        }
        if set(manifest) != APPROVED_ASSET_NAMES:
            raise ValueError("Approval requires the canonical 16 project asset hashes")
        manifest_json = json.dumps(
            manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                if current is None:
                    conn.commit()
                    return None
                if current["status"] not in allowed:
                    raise ValueError(
                        f"Cannot approve video project from status {current['status']}"
                    )
                conn.execute(
                    """UPDATE video_projects
                    SET status='Ready_To_Render',approved_assets_json=?,updated_at=?
                    WHERE content_id=?""",
                    (manifest_json, _now(), str(content_id)),
                )
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                conn.commit()
                return self._decode_project(row)
            except Exception:
                conn.rollback()
                raise

    def invalidate_video_project_approval(self, content_id: str) -> dict | None:
        """Clear a stale approval and return the project to image review."""
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                current = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                if current is None:
                    conn.commit()
                    return None
                if current["status"] != "Ready_To_Render":
                    raise ValueError(
                        f"Cannot invalidate approval from status {current['status']}"
                    )
                conn.execute(
                    """UPDATE video_projects SET status='Awaiting_Image_Review',
                    approved_assets_json='{}',updated_at=? WHERE content_id=?""",
                    (_now(), str(content_id)),
                )
                row = conn.execute(
                    "SELECT * FROM video_projects WHERE content_id=?", (str(content_id),)
                ).fetchone()
                conn.commit()
                return self._decode_project(row)
            except Exception:
                conn.rollback()
                raise

    def _resolve_legacy_script(self, raw_path: str, row: Mapping[str, Any]) -> Path | None:
        value = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
        for prefix in ("content_creator/", "data/content/"):
            if value.startswith(prefix):
                value = value[len(prefix):]
        root = self.content_root.resolve()
        candidates = []
        if value and not Path(value).is_absolute():
            candidates.append((root / value).resolve())
        channel = _slug(str(row.get("channel") or ""))
        legacy_id = _safe_existing_id(row.get("id"))
        if channel and legacy_id:
            candidates.append((root / channel / "scripts" / f"{legacy_id}.md").resolve())
        for candidate in candidates:
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _parse_legacy_markdown(path: Path | None) -> tuple[list[dict], dict]:
        if not path:
            return [], {}
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = []
        for match in re.finditer(r"(?m)^\s*(\d{1,2})\.\s+(.+?)\s*$", text):
            line_id = int(match.group(1))
            if 1 <= line_id <= 12 and line_id not in {item["id"] for item in lines}:
                lines.append({"id": line_id, "text": match.group(2).strip(), "image_prompt": ""})
        prompts = {}
        patterns = {
            "thumbnail": r"(?mi)^\s*-\s*\*\*Thumbnail:\*\*\s*(.+)$",
            "card_left": r"(?mi)^\s*-\s*\*\*Card Left(?:\s*\([^)]*\))?:\*\*\s*(.+)$",
            "card_right": r"(?mi)^\s*-\s*\*\*Card Right(?:\s*\([^)]*\))?:\*\*\s*(.+)$",
            "cta": r"(?mi)^\s*-\s*\*\*CTA(?: Prompt)?:\*\*\s*(.+)$",
        }
        for key, pattern in patterns.items():
            match = re.search(pattern, text)
            if match:
                prompts[key] = match.group(1).strip()
        return sorted(lines, key=lambda item: item["id"]), prompts

    def import_legacy_csv(self, csv_path: Path | str | None = None, dry_run: bool = False) -> dict:
        source = Path(csv_path) if csv_path is not None else self.content_root / "database.csv"
        source = source.resolve()
        if not source.is_file():
            raise FileNotFoundError(source)
        report = {"source": str(source), "total": 0, "imported": 0, "skipped": 0, "failed": 0, "items": []}
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        report["total"] = len(rows)
        for index, row in enumerate(rows, start=2):
            legacy_id = _safe_existing_id(row.get("id"))
            source_key = f"csv:{source.as_posix()}:{legacy_id or index}"
            script = self._resolve_legacy_script(str(row.get("script_path") or ""), row)
            lines, prompts = self._parse_legacy_markdown(script)
            metadata = {key: value for key, value in row.items() if key.endswith("_path") and value}
            metadata.update({"legacy_script_found": bool(script), "legacy_csv_row": index})
            payload = {
                "id": legacy_id or "",
                "topic_a": row.get("topic_a", ""), "topic_b": row.get("topic_b", ""),
                "title_a": row.get("title_a", ""), "title_b": row.get("title_b", ""),
                "hook_text": row.get("hook_text", ""), "cta_text": row.get("cta_text", ""),
                "lines": lines, "image_prompts": prompts, "metadata": metadata,
            }
            item = {"row": index, "legacy_id": legacy_id, "script_found": bool(script)}
            if dry_run:
                canonical = normalize_content_payload(payload)
                item.update({"action": "would_import", "valid": canonical["is_valid"], "errors": canonical["validation_errors"]})
                report["imported"] += 1
            else:
                try:
                    self.initialize()
                    with closing(self._connect()) as conn:
                        already_imported = conn.execute(
                            "SELECT id FROM content_scripts WHERE legacy_source_key=?", (source_key,)
                        ).fetchone()
                    saved = self._insert(
                        payload, str(row.get("status") or "Draft"), str(row.get("channel") or ""),
                        requested_id=legacy_id, legacy_source_key=source_key,
                    )
                    # Existing ID alone does not imply this exact source was imported; the
                    # unique source key is the idempotence authority.
                    item.update({"id": saved["id"], "valid": saved["is_valid"], "errors": saved["validation_errors"]})
                    if already_imported:
                        item["action"] = "skipped"
                        report["skipped"] += 1
                    else:
                        item["action"] = "imported"
                        report["imported"] += 1
                except Exception as exc:
                    item.update({"action": "failed", "error": str(exc)})
                    report["failed"] += 1
            report["items"].append(item)
        return report


_repository: ContentRepository | None = None
_repository_lock = threading.Lock()


def get_content_repository() -> ContentRepository:
    global _repository
    if _repository is None:
        with _repository_lock:
            if _repository is None:
                _repository = ContentRepository()
                _repository.initialize()
    return _repository
