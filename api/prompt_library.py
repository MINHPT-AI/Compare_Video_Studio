"""Saved prompt library for the 'Tạo Nội Dung' module — up to 10 reusable creative
prompts, independent of database.csv. Selecting one supplies the user-written
creative direction; api/content_gen.py always appends its own fixed JSON-format
instructions after it (never user-editable) when building the final CLI prompt.
"""
import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.paths import PROMPTS_FILE

router = APIRouter()

MAX_PROMPTS = 10


def read_prompts() -> list:
    if not PROMPTS_FILE.exists():
        return []
    try:
        return json.loads(PROMPTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def write_prompts(rows: list) -> None:
    PROMPTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROMPTS_FILE.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def get_prompt(prompt_id: str) -> Optional[dict]:
    return next((p for p in read_prompts() if p["id"] == prompt_id), None)


@router.get("")
def list_prompts():
    return read_prompts()


class PromptIn(BaseModel):
    name: str
    content: str
    preferred_tool: Optional[str] = None


@router.post("")
def create_prompt(req: PromptIn):
    if not req.name.strip() or not req.content.strip():
        raise HTTPException(400, "Vui lòng nhập đủ Tên gợi nhớ và Nội dung prompt")
    rows = read_prompts()
    if len(rows) >= MAX_PROMPTS:
        raise HTTPException(400, f"Đã đạt giới hạn {MAX_PROMPTS} prompt mẫu. Vui lòng xóa bớt trước khi thêm mới.")
    row = {
        "id": str(uuid.uuid4()),
        "name": req.name.strip(),
        "content": req.content.strip(),
        "preferred_tool": req.preferred_tool or None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    rows.append(row)
    write_prompts(rows)
    return row


class PromptUpdate(BaseModel):
    name: Optional[str] = None
    content: Optional[str] = None
    preferred_tool: Optional[str] = None
    clear_preferred_tool: bool = False


@router.put("/{prompt_id}")
def update_prompt(prompt_id: str, req: PromptUpdate):
    rows = read_prompts()
    row = next((r for r in rows if r["id"] == prompt_id), None)
    if not row:
        raise HTTPException(404, "Prompt mẫu không tồn tại")

    if req.name is not None:
        if not req.name.strip():
            raise HTTPException(400, "Tên gợi nhớ không được để trống")
        row["name"] = req.name.strip()
    if req.content is not None:
        if not req.content.strip():
            raise HTTPException(400, "Nội dung prompt không được để trống")
        row["content"] = req.content.strip()
    if req.clear_preferred_tool:
        row["preferred_tool"] = None
    elif req.preferred_tool is not None:
        row["preferred_tool"] = req.preferred_tool or None

    write_prompts(rows)
    return row


@router.delete("/{prompt_id}")
def delete_prompt(prompt_id: str):
    rows = read_prompts()
    remaining = [r for r in rows if r["id"] != prompt_id]
    if len(remaining) == len(rows):
        raise HTTPException(404, "Prompt mẫu không tồn tại")
    write_prompts(remaining)
    return {"status": "deleted", "id": prompt_id}
