"""AI-assisted creation of canonical scripts stored in the SQLite content library.

The WebSocket event shape remains compatible with the previous CSV implementation,
but SQLite is now the authoritative store.  Legacy CSV and Markdown files are never
modified by this module.
"""
from __future__ import annotations

import asyncio
import json
import re

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.cli_tools import CLIToolError, detect_all, run_cli
from api.content_repository import get_content_repository
from api.content_schema import LINE_ROLES, normalize_content_payload
from api.paths import CONTENT_DIR, WEBAPP_DIR
from api.prompt_library import get_prompt


router = APIRouter()
SKILL_FILE = WEBAPP_DIR / "data" / "SKILL.md"
DEFAULT_DURATION = 40
MAX_TOPICS_PER_RUN = 10
PER_TOPIC_TIMEOUT_SEC = 240


def _extract_json(text: str) -> dict:
    cleaned = re.sub(r"```(?:json)?\s*", "", text).strip().rstrip("`")
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if not match:
        raise ValueError("Không tìm thấy khối JSON trong phản hồi của AI")
    value = json.loads(match.group())
    if not isinstance(value, dict):
        raise ValueError("Phản hồi AI phải là một JSON object")
    return value


def _build_user_direction_block(
    category: str,
    custom_content: str,
    existing_topics: list[str],
    topic_a: str = "",
    topic_b: str = "",
) -> str:
    topics_block = "\n".join(f"- {topic}" for topic in existing_topics) or "(chưa có)"
    if topic_a and topic_b:
        direction = (
            f"CHỦ ĐỀ BẮT BUỘC: {topic_a} vs {topic_b}. Không tự đổi sang chủ đề khác."
        )
    elif custom_content.strip():
        direction = (
            "ĐỊNH HƯỚNG SÁNG TẠO DO NGƯỜI DÙNG CUNG CẤP; phải bám sát nhưng "
            f"không được phá vỡ JSON contract:\n{custom_content.strip()}"
        )
    else:
        direction = "Tự nghĩ một chủ đề so sánh A vs B mới, hấp dẫn và đúng danh mục."
    return f"""Bạn là chuyên gia nội dung video ngắn FITTIPS.
DANH MỤC: {category}
{direction}

CHỦ ĐỀ ĐÃ CÓ (không lặp lại khi hệ thống yêu cầu tự nghĩ):
{topics_block}
"""


def _build_format_instructions(_line_count: int = 12) -> str:
    roles = ", ".join(f'{index}:{role}' for index, role in enumerate(LINE_ROLES, start=1))
    return f"""YÊU CẦU ĐẦU RA BẮT BUỘC:
- Chỉ trả về một JSON object hợp lệ, không giải thích, không markdown.
- Đúng 12 lines. Role theo đúng vị trí: {roles}.
- Mỗi line gồm id, role, text, image_prompt; image_prompt mô tả ảnh 9:16 photorealistic.
- Mỗi line text tối đa 18 từ và có 2-4 từ khóa VIẾT HOA.
- Có đủ bốn prompt gốc: thumbnail_prompt, cta_prompt, left_prompt, right_prompt.
- Mọi image prompt phải tránh chữ/logo: no text, no letters, no typography, no AI logo.

JSON SHAPE:
{{
  "topic_a": "...", "topic_b": "...",
  "title_a": "...", "title_b": "...", "ghost_word": "...",
  "hook_text": "...", "cta_text": "...",
  "lines": [
    {{"id": 1, "role": "hook_a", "text": "...", "image_prompt": "..."}}
  ],
  "thumbnail_prompt": "...", "cta_prompt": "...",
  "left_prompt": "...", "right_prompt": "..."
}}
"""


def _build_prompt(
    category: str,
    custom_content: str,
    existing_topics: list[str],
    line_count: int = 12,
    topic_a: str = "",
    topic_b: str = "",
) -> str:
    skill = SKILL_FILE.read_text(encoding="utf-8", errors="replace") if SKILL_FILE.is_file() else ""
    return (
        "SYSTEM SKILL (highest priority):\n"
        + skill
        + "\n\nCURRENT REQUEST:\n"
        + _build_user_direction_block(category, custom_content, existing_topics, topic_a, topic_b)
        + "\n"
        + _build_format_instructions(line_count)
    )


async def _safe_send(websocket: WebSocket, payload: dict) -> None:
    try:
        await websocket.send_json(payload)
    except Exception:
        pass


@router.get("/tools")
def list_tools():
    return detect_all()


@router.get("/categories")
def list_categories():
    if not CONTENT_DIR.exists():
        return []
    excluded = {"videos", "avatars", "music"}
    return sorted(
        directory.name for directory in CONTENT_DIR.iterdir()
        if directory.is_dir() and not directory.name.startswith(".") and directory.name not in excluded
    )


@router.get("/format-instructions")
def get_format_instructions():
    return {"text": _build_format_instructions(12)}


@router.websocket("/ws")
async def content_gen_ws(websocket: WebSocket):
    await websocket.accept()
    try:
        config = await websocket.receive_json()
    except WebSocketDisconnect:
        return

    category = str(config.get("category", "")).strip()
    try:
        count = max(1, min(MAX_TOPICS_PER_RUN, int(config.get("count") or 1)))
    except (TypeError, ValueError):
        count = 1
    tool = str(config.get("tool", ""))
    requested_topic_a = str(config.get("topic_a", "")).strip()
    requested_topic_b = str(config.get("topic_b", "")).strip()
    prompt_id = config.get("prompt_id") or None
    custom_content = ""
    if prompt_id:
        saved_prompt = get_prompt(prompt_id)
        if saved_prompt:
            custom_content = str(saved_prompt.get("content", ""))

    if not category:
        await _safe_send(websocket, {"type": "error", "msg": "Chưa chọn danh mục"})
        await websocket.close()
        return
    if bool(requested_topic_a) != bool(requested_topic_b):
        await _safe_send(websocket, {"type": "error", "msg": "Phải nhập cả Topic A và Topic B"})
        await websocket.close()
        return

    stop_event = asyncio.Event()

    async def _listen_for_stop():
        try:
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "stop":
                    stop_event.set()
                    return
        except Exception:
            stop_event.set()

    listener = asyncio.create_task(_listen_for_stop())
    completed, failed = 0, 0
    try:
        repo = get_content_repository()
        scripts = repo.list_scripts(limit=1000)
        existing_topics = [
            f"{item.get('topic_a', '')} vs {item.get('topic_b', '')}"
            for item in scripts.get("items", scripts) if item.get("channel") == category
        ]

        for index in range(count):
            if stop_event.is_set():
                break
            await _safe_send(websocket, {"type": "start", "current": index + 1, "total": count})
            prompt = _build_prompt(
                category, custom_content, existing_topics, 12,
                requested_topic_a, requested_topic_b,
            )
            generation = asyncio.create_task(run_cli(tool, prompt, PER_TOPIC_TIMEOUT_SEC))
            stop_wait = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {generation, stop_wait}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_wait in done and not generation.done():
                generation.cancel()
                for task in pending:
                    task.cancel()
                await _safe_send(websocket, {"type": "stopped", "current": index + 1, "total": count})
                break
            for task in pending:
                task.cancel()

            try:
                raw = generation.result()
                canonical = normalize_content_payload(_extract_json(raw), strict=False)
                if not canonical["topic_a"] or not canonical["topic_b"]:
                    raise ValueError("Phản hồi AI thiếu topic_a hoặc topic_b")
                content_status = "Ready" if canonical["is_valid"] else "Needs_Review"
                saved = repo.save_script(canonical, status=content_status, channel=category)
                existing_topics.append(f"{canonical['topic_a']} vs {canonical['topic_b']}")
                completed += 1
                await _safe_send(websocket, {
                    "type": "done", "current": index + 1, "total": count,
                    "topic": f"{canonical['topic_a']} vs {canonical['topic_b']}",
                    "id": saved["id"], "valid": saved["is_valid"],
                    "status": saved["status"],
                    "validation_status": "valid" if saved["is_valid"] else "needs_review",
                    "validation_errors": saved["validation_errors"],
                })
            except asyncio.CancelledError:
                break
            except (CLIToolError, ValueError, json.JSONDecodeError) as exc:
                failed += 1
                await _safe_send(websocket, {
                    "type": "error", "current": index + 1, "total": count, "msg": str(exc)
                })

        await _safe_send(websocket, {
            "type": "complete", "completed": completed, "failed": failed, "total": count
        })
    except WebSocketDisconnect:
        pass
    finally:
        listener.cancel()
        try:
            await websocket.close()
        except Exception:
            pass
