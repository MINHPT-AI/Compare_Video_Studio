"""Fanpages API — CRUD for connected Facebook Fanpages + connection test,
plus the global Facebook App ID/Secret config (shared by all fanpages).

Access tokens and the App Secret are encrypted at rest (api.crypto_utils) and
NEVER returned to the frontend in full — only a masked tail via mask_token().
"""
import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.crypto_utils import decrypt_token, encrypt_token, mask_token
from api.facebook_client import (
    FacebookAPIError,
    debug_token,
    exchange_long_lived_token,
    verify_page_token,
)
from api.paths import FANPAGES_FILE, FB_APP_CONFIG_FILE

router = APIRouter()

EXPIRY_WARNING_DAYS = 7  # show a "sắp hết hạn" badge once a token is under this many days out


# ── Store helpers ─────────────────────────────────────────────────────────────
def read_fanpages() -> list[dict]:
    if not FANPAGES_FILE.exists():
        return []
    try:
        return json.loads(FANPAGES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def write_fanpages(rows: list[dict]) -> None:
    FANPAGES_FILE.parent.mkdir(parents=True, exist_ok=True)
    FANPAGES_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def read_app_config() -> dict:
    if not FB_APP_CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(FB_APP_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_app_config(cfg: dict) -> None:
    FB_APP_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    FB_APP_CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _get_app_credentials() -> tuple[str, str]:
    cfg = read_app_config()
    app_id = cfg.get("app_id", "")
    app_secret = decrypt_token(cfg.get("app_secret_encrypted", "")) if cfg.get("app_secret_encrypted") else ""
    return app_id, app_secret


async def _maybe_fetch_expiry(access_token: str) -> Optional[int]:
    """Best-effort: only works if the global App ID/Secret is configured. Returns a unix
    timestamp, or None if unknown/unconfigured/never-expiring — never raises."""
    app_id, app_secret = _get_app_credentials()
    if not app_id or not app_secret:
        return None
    try:
        info = await debug_token(access_token, app_id, app_secret)
        return info["expires_at"] or None
    except FacebookAPIError:
        return None


def _public(row: dict) -> dict:
    """Strip the encrypted token from a row before it ever reaches the response."""
    expires_at = row.get("token_expires_at")
    expires_in_days, expires_soon = None, False
    if expires_at:
        remaining_seconds = expires_at - datetime.now(timezone.utc).timestamp()
        expires_in_days = max(0, int(remaining_seconds // 86400))
        expires_soon = remaining_seconds < EXPIRY_WARNING_DAYS * 86400

    return {
        "id": row["id"],
        "ten_hien_thi": row["ten_hien_thi"],
        "page_id": row["page_id"],
        "token_masked": mask_token(decrypt_token(row.get("access_token_encrypted", ""))),
        "trang_thai": row.get("trang_thai", "active"),
        "page_name": row.get("page_name", ""),
        "avatar_url": row.get("avatar_url", ""),
        "ngay_them": row.get("ngay_them", ""),
        "token_expires_in_days": expires_in_days,
        "token_expires_soon": expires_soon,
    }


def get_decrypted_token(fanpage_id: str) -> Optional[str]:
    """Used internally by the schedule module — never exposed via an endpoint."""
    row = next((r for r in read_fanpages() if r["id"] == fanpage_id), None)
    if not row:
        return None
    return decrypt_token(row.get("access_token_encrypted", ""))


# ── Global Facebook App config (App ID / App Secret) ──────────────────────────
# Registered before the "/{fanpage_id}" routes below so "/app-config" is never
# swallowed by the "{fanpage_id}" path parameter.
@router.get("/app-config")
def get_app_config():
    cfg = read_app_config()
    app_secret = decrypt_token(cfg.get("app_secret_encrypted", "")) if cfg.get("app_secret_encrypted") else ""
    return {
        "app_id": cfg.get("app_id", ""),
        "app_secret_masked": mask_token(app_secret),
        "configured": bool(cfg.get("app_id") and cfg.get("app_secret_encrypted")),
    }


class AppConfigIn(BaseModel):
    app_id: str
    app_secret: str


@router.put("/app-config")
def update_app_config(req: AppConfigIn):
    if not req.app_id.strip() or not req.app_secret.strip():
        raise HTTPException(400, "Vui lòng nhập đủ Facebook App ID và App Secret")
    write_app_config({
        "app_id": req.app_id.strip(),
        "app_secret_encrypted": encrypt_token(req.app_secret.strip()),
    })
    return {"status": "saved"}


# ── Endpoints ─────────────────────────────────────────────────────────────────
@router.get("")
def list_fanpages():
    return [_public(r) for r in read_fanpages()]


class FanpageIn(BaseModel):
    ten_hien_thi: str
    page_id: str
    access_token: str


@router.post("")
async def create_fanpage(req: FanpageIn):
    if not req.ten_hien_thi.strip() or not req.page_id.strip() or not req.access_token.strip():
        raise HTTPException(400, "Vui lòng nhập đủ Tên hiển thị, Page ID và Access Token")

    token = req.access_token.strip()
    try:
        profile = await verify_page_token(req.page_id.strip(), token)
    except FacebookAPIError as e:
        raise HTTPException(400, str(e))

    rows = read_fanpages()
    row = {
        "id": str(uuid.uuid4()),
        "ten_hien_thi": req.ten_hien_thi.strip(),
        "page_id": req.page_id.strip(),
        "access_token_encrypted": encrypt_token(token),
        "trang_thai": "active",
        "page_name": profile["name"],
        "avatar_url": profile["picture_url"],
        "ngay_them": datetime.now(timezone.utc).isoformat(),
        "token_expires_at": await _maybe_fetch_expiry(token),
    }
    rows.append(row)
    write_fanpages(rows)
    return _public(row)


class FanpageUpdate(BaseModel):
    ten_hien_thi: Optional[str] = None
    access_token: Optional[str] = None


@router.put("/{fanpage_id}")
async def update_fanpage(fanpage_id: str, req: FanpageUpdate):
    rows = read_fanpages()
    row = next((r for r in rows if r["id"] == fanpage_id), None)
    if not row:
        raise HTTPException(404, "Fanpage không tồn tại")

    if req.ten_hien_thi:
        row["ten_hien_thi"] = req.ten_hien_thi.strip()

    if req.access_token:
        token = req.access_token.strip()
        try:
            profile = await verify_page_token(row["page_id"], token)
        except FacebookAPIError as e:
            raise HTTPException(400, str(e))
        row["access_token_encrypted"] = encrypt_token(token)
        row["trang_thai"] = "active"
        row["page_name"] = profile["name"]
        row["avatar_url"] = profile["picture_url"]
        row["token_expires_at"] = await _maybe_fetch_expiry(token)

    write_fanpages(rows)
    return _public(row)


@router.delete("/{fanpage_id}")
def delete_fanpage(fanpage_id: str):
    rows = read_fanpages()
    remaining = [r for r in rows if r["id"] != fanpage_id]
    if len(remaining) == len(rows):
        raise HTTPException(404, "Fanpage không tồn tại")
    write_fanpages(remaining)
    return {"status": "deleted", "id": fanpage_id}


class TestConnectionIn(BaseModel):
    page_id: str
    access_token: str


@router.post("/test-connection")
async def test_connection(req: TestConnectionIn):
    """Test a Page ID + Access Token pair BEFORE saving (used by the '+ Thêm Fanpage' form)."""
    try:
        profile = await verify_page_token(req.page_id.strip(), req.access_token.strip())
        return {"success": True, "name": profile["name"], "picture_url": profile["picture_url"]}
    except FacebookAPIError as e:
        return {"success": False, "message": str(e)}


@router.post("/{fanpage_id}/test")
async def test_existing_fanpage(fanpage_id: str):
    """Re-check an already-saved fanpage's token validity, update trang_thai + expiry."""
    rows = read_fanpages()
    row = next((r for r in rows if r["id"] == fanpage_id), None)
    if not row:
        raise HTTPException(404, "Fanpage không tồn tại")

    token = decrypt_token(row.get("access_token_encrypted", ""))
    try:
        profile = await verify_page_token(row["page_id"], token)
        row["trang_thai"] = "active"
        row["page_name"] = profile["name"]
        row["avatar_url"] = profile["picture_url"]
        row["token_expires_at"] = await _maybe_fetch_expiry(token)
        write_fanpages(rows)
        return {"success": True, "name": profile["name"]}
    except FacebookAPIError as e:
        row["trang_thai"] = "token_expired"
        write_fanpages(rows)
        return {"success": False, "message": str(e)}


@router.post("/{fanpage_id}/renew")
async def renew_fanpage_token(fanpage_id: str):
    """Exchange the current Page Access Token for a fresh long-lived one via
    fb_exchange_token. Requires the global Facebook App ID/Secret to be configured."""
    app_id, app_secret = _get_app_credentials()
    if not app_id or not app_secret:
        raise HTTPException(400, "Chưa cấu hình Facebook App ID/App Secret — không thể tự gia hạn token.")

    rows = read_fanpages()
    row = next((r for r in rows if r["id"] == fanpage_id), None)
    if not row:
        raise HTTPException(404, "Fanpage không tồn tại")

    current_token = decrypt_token(row.get("access_token_encrypted", ""))
    if not current_token:
        raise HTTPException(400, "Không giải mã được Access Token hiện tại")

    try:
        new_token = await exchange_long_lived_token(app_id, app_secret, current_token)
        profile = await verify_page_token(row["page_id"], new_token)
    except FacebookAPIError as e:
        raise HTTPException(400, str(e))

    row["access_token_encrypted"] = encrypt_token(new_token)
    row["trang_thai"] = "active"
    row["page_name"] = profile["name"]
    row["avatar_url"] = profile["picture_url"]
    row["token_expires_at"] = await _maybe_fetch_expiry(new_token)
    write_fanpages(rows)
    return _public(row)
