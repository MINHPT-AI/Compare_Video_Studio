"""Facebook Graph API client — page token verification and video publishing.

SECURITY: access tokens must never appear in raised exceptions, return values
logged to console, or anything sent back to the frontend beyond a masked form.
Every function here takes the token as a parameter and never persists it.
"""
from pathlib import Path
from typing import Optional

import httpx

GRAPH_API_VERSION = "v19.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

FRIENDLY_ERRORS = {
    190: "Access Token đã hết hạn hoặc không hợp lệ. Vào Cài Đặt để cập nhật token mới cho Fanpage này.",
    100: "Thiếu quyền hoặc tham số không hợp lệ khi gọi Facebook Graph API.",
    200: "Access Token không có đủ quyền (permission) để đăng bài lên Fanpage này.",
}


class FacebookAPIError(Exception):
    """Raised for any Graph API failure. Message is always safe to show the user / log."""
    pass


def _friendly_message(status_code: int, body: dict) -> str:
    err = body.get("error", {}) if isinstance(body, dict) else {}
    code = err.get("code")
    if code in FRIENDLY_ERRORS:
        return FRIENDLY_ERRORS[code]
    msg = err.get("message") or f"Facebook API lỗi (HTTP {status_code})"
    return str(msg)[:300]


async def verify_page_token(page_id: str, access_token: str) -> dict:
    """GET /{page-id}?fields=name,picture — returns {name, picture_url} or raises FacebookAPIError."""
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            r = await client.get(
                f"{GRAPH_BASE}/{page_id}",
                params={"fields": "name,picture{url}", "access_token": access_token},
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in data:
            raise FacebookAPIError(_friendly_message(r.status_code, data))

        picture_url = ((data.get("picture") or {}).get("data") or {}).get("url", "")
        return {"name": data.get("name", ""), "picture_url": picture_url}


async def upload_video(
    page_id: str,
    access_token: str,
    file_path: Path,
    caption: str,
    published: bool,
    scheduled_unix: Optional[int] = None,
) -> dict:
    """POST /{page-id}/videos — uploads a real video file (multipart), not a link.

    Returns {"video_id": "..."} on success. Raises FacebookAPIError on failure.
    """
    if not file_path.exists():
        raise FacebookAPIError(f"Không tìm thấy file video: {file_path.name}")

    data = {
        "access_token": access_token,
        "description": caption or "",
        "published": "true" if published else "false",
    }
    if not published and scheduled_unix:
        data["scheduled_publish_time"] = str(scheduled_unix)

    async with httpx.AsyncClient(timeout=180) as client:
        try:
            with open(file_path, "rb") as f:
                files = {"source": (file_path.name, f, "video/mp4")}
                r = await client.post(f"{GRAPH_BASE}/{page_id}/videos", data=data, files=files)
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in resp:
            raise FacebookAPIError(_friendly_message(r.status_code, resp))

        video_id = resp.get("id")
        if not video_id:
            raise FacebookAPIError("Facebook không trả về video ID sau khi đăng.")
        return {"video_id": video_id}


async def update_scheduled_time(video_id: str, access_token: str, scheduled_unix: int) -> None:
    """POST /{video-id} — reschedule an already-scheduled (unpublished) video post."""
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            r = await client.post(
                f"{GRAPH_BASE}/{video_id}",
                data={"access_token": access_token, "scheduled_publish_time": str(scheduled_unix)},
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in resp:
            raise FacebookAPIError(_friendly_message(r.status_code, resp))


async def cancel_video(video_id: str, access_token: str) -> bool:
    """DELETE /{video-id} — best-effort cancel of a still-pending scheduled post."""
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            r = await client.delete(f"{GRAPH_BASE}/{video_id}", params={"access_token": access_token})
            return r.status_code == 200
        except httpx.HTTPError:
            return False


async def exchange_long_lived_token(app_id: str, app_secret: str, short_lived_token: str) -> str:
    """GET /oauth/access_token?grant_type=fb_exchange_token — trades a token close to expiry
    for a fresh long-lived one. Requires the Facebook App ID/Secret (global app config)."""
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            r = await client.get(
                f"{GRAPH_BASE}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": app_id,
                    "client_secret": app_secret,
                    "fb_exchange_token": short_lived_token,
                },
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in resp:
            raise FacebookAPIError(_friendly_message(r.status_code, resp))

        new_token = resp.get("access_token")
        if not new_token:
            raise FacebookAPIError("Facebook không trả về Access Token mới sau khi gia hạn.")
        return new_token


async def post_comment(object_id: str, access_token: str, message: str) -> str:
    """POST /{object-id}/comments — returns the new comment's id."""
    async with httpx.AsyncClient(timeout=20) as client:
        try:
            r = await client.post(
                f"{GRAPH_BASE}/{object_id}/comments",
                data={"message": message, "access_token": access_token},
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in resp:
            raise FacebookAPIError(_friendly_message(r.status_code, resp))

        comment_id = resp.get("id")
        if not comment_id:
            raise FacebookAPIError("Facebook không trả về comment ID sau khi đăng.")
        return comment_id


async def check_post_published(video_id: str, access_token: str) -> bool:
    """GET /{video-id}?fields=is_published,scheduled_publish_time

    `is_published` is documented by Meta as unreliable for scheduled posts, so the more
    trustworthy signal used here is that `scheduled_publish_time` disappears from the
    response once the post actually fires. Raises FacebookAPIError on a hard API failure
    (caller should treat that as 'still unknown, try again later', not 'failed')."""
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            r = await client.get(
                f"{GRAPH_BASE}/{video_id}",
                params={"fields": "is_published,scheduled_publish_time", "access_token": access_token},
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in data:
            raise FacebookAPIError(_friendly_message(r.status_code, data))

        return bool(data.get("is_published")) or "scheduled_publish_time" not in data


async def debug_token(input_token: str, app_id: str, app_secret: str) -> dict:
    """GET /debug_token — inspects a token's expiry. Returns {is_valid, expires_at} where
    expires_at is a unix timestamp (0 means never-expiring). Requires App ID/Secret."""
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            r = await client.get(
                f"{GRAPH_BASE}/debug_token",
                params={"input_token": input_token, "access_token": f"{app_id}|{app_secret}"},
            )
        except httpx.HTTPError as e:
            raise FacebookAPIError(f"Không kết nối được tới Facebook: {e.__class__.__name__}")

        resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "error" in resp:
            raise FacebookAPIError(_friendly_message(r.status_code, resp))

        data = resp.get("data", {})
        return {"is_valid": bool(data.get("is_valid")), "expires_at": int(data.get("expires_at") or 0)}
