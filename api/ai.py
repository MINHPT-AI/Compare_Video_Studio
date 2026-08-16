"""AI API v2 — split Script AI and Image AI providers."""
import base64
import json
import re
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.paths import ENV_FILE, resolve_video_path

router = APIRouter()

DURATION_LINES = {30: 8, 40: 12, 60: 18, 90: 26}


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


def get_line_count(duration: int) -> int:
    return DURATION_LINES.get(duration, min(DURATION_LINES.values(), key=lambda x: abs(x - duration)))


def build_script_prompt(topic_a: str, topic_b: str, n: int, duration: int) -> str:
    half = max(2, (n - 4) // 2)
    reveal_a_end = 3 + half
    reveal_b_end = reveal_a_end + half

    return f"""Bạn là chuyên gia nội dung TikTok tiếng Việt. Viết kịch bản so sánh CHÍNH XÁC {n} DÒNG cho video ~{duration}s.

CHỦ ĐỀ: "{topic_a}" vs "{topic_b}"

PHÂN BỔ {n} DÒNG:
• Dòng 1–2: Hook — giới thiệu 2 chủ đề, câu hỏi thu hút
• Dòng 3: Câu hỏi trung tâm (kiểu "Cái nào tốt hơn?")
• Dòng 4–{reveal_a_end}: Phân tích "{topic_a}" (ưu + nhược)
• Dòng {reveal_a_end+1}–{reveal_b_end}: Phân tích "{topic_b}" (ưu + nhược)
• Dòng {reveal_b_end+1}–{n-1}: So sánh trực tiếp
• Dòng {n}: Kết luận + call-to-action

QUY TẮC:
1. Mỗi dòng tối đa 20 từ, ngắn gọn súc tích
2. ⚠️ BẮT BUỘC: Mỗi dòng PHẢI có 2-4 TỪ KHÓA VIẾT HOA TOÀN BỘ. Hệ thống dùng chữ HOA để hiển thị màu nhấn trên video. Dòng không có từ HOA = dòng lỗi!
   Ví dụ ĐÚNG: "Cardio HIIT ĐỐT CALO CỰC NHANH trong lúc tập"
   Ví dụ ĐÚNG: "Nhịn ăn 16/8 giúp KIỂM SOÁT CALO đầu vào"
   Ví dụ SAI: "Nhịn ăn sáng không tự động giúp giảm cân" (không có từ nào viết hoa)
3. Ngôn ngữ năng động, phù hợp TikTok
4. Mỗi dòng phải độc lập, dễ hiểu khi đọc riêng
5. PROMPT ẢNH (Bằng Tiếng Anh): Viết prompt tạo ảnh chi tiết cho Thumbnail, CTA, Card Trái ({topic_a}), Card Phải ({topic_b}) và từng dòng kịch bản.

CHỈ TRẢ VỀ JSON, không giải thích:
{{
  "lines": [
    {{"id": 1, "role": "hook_a", "text": "...", "image_prompt": "English prompt for image generation..."}},
    {{"id": 2, "role": "hook_b", "text": "...", "image_prompt": "..."}},
    ...
  ],
  "ghost_word": "2-3 TỪ TÓM TẮT VIẾT HOA",
  "hook_text": "Câu hook xuất hiện ở 3 giây đầu (VD: A vs B - Cái nào tốt hơn?)",
  "cta_text": "Câu kết kêu gọi hành động (VD: Follow kênh nhé!)",
  "thumbnail_prompt": "English image prompt for the thumbnail background...",
  "cta_prompt": "English image prompt for the ending CTA background...",
  "left_prompt": "English image prompt for the {topic_a} card...",
  "right_prompt": "English image prompt for the {topic_b} card..."
}}"""


def extract_json(text: str) -> dict:
    text = re.sub(r"```(?:json)?\s*", "", text).strip().rstrip("`")
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        return json.loads(m.group())
    raise ValueError("No JSON block found")


PROMPT_FIELDS = ("thumbnail_prompt", "cta_prompt", "left_prompt", "right_prompt")


def _prompt_value(data: dict, field: str) -> str:
    """Read the canonical prompt key, with compatibility for old nested payloads."""
    direct = data.get(field)
    if direct is not None and str(direct).strip():
        return str(direct)
    nested = data.get("image_prompts")
    if isinstance(nested, dict):
        short_name = field.removesuffix("_prompt")
        legacy_name = {"left": "card_left", "right": "card_right"}.get(short_name)
        candidates = (nested.get(field), nested.get(short_name), nested.get(legacy_name) if legacy_name else None)
        for value in candidates:
            if value is not None and str(value).strip():
                return str(value)
    return ""


# ── Script AI caller ──────────────────────────────────────────────────────────
async def call_script_ai(prompt: str, env: dict) -> str:
    provider = env.get("SCRIPT_AI_PROVIDER", env.get("AI_PROVIDER", "gemini"))
    api_key = env.get("SCRIPT_AI_API_KEY", env.get("AI_API_KEY", ""))

    if not api_key:
        raise HTTPException(400, "Script AI API key chưa cấu hình. Vào Settings → AI Tạo Nội Dung.")

    async with httpx.AsyncClient(timeout=90) as client:
        if provider == "gemini":
            model = env.get("SCRIPT_AI_MODEL") or "gemini-1.5-flash"
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"temperature": 0.75, "maxOutputTokens": 3000}},
            )
            if r.status_code != 200:
                raise HTTPException(502, f"Gemini error {r.status_code}: {r.text[:300]}")
            return r.json()["candidates"][0]["content"]["parts"][0]["text"]

        elif provider in ("openai", "openrouter"):
            base = "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
            model = (env.get("SCRIPT_OPENROUTER_MODEL") or "google/gemini-2.5-flash") if provider == "openrouter" else (env.get("SCRIPT_AI_MODEL") or "gpt-4o-mini")
            r = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.75, "max_tokens": 3000},
            )
            if r.status_code != 200:
                raise HTTPException(502, f"{provider} error {r.status_code}: {r.text[:300]}")
            return r.json()["choices"][0]["message"]["content"]

        elif provider == "claude":
            model = env.get("SCRIPT_AI_MODEL") or "claude-3-haiku-20240307"
            r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                json={"model": model, "max_tokens": 3000, "messages": [{"role": "user", "content": prompt}]},
            )
            if r.status_code != 200:
                raise HTTPException(502, f"Claude error {r.status_code}: {r.text[:300]}")
            return r.json()["content"][0]["text"]

    raise HTTPException(400, f"Unknown script AI provider: {provider}")


# ── Image AI caller ───────────────────────────────────────────────────────────
async def call_image_ai(prompt: str, env: dict) -> bytes:
    provider = env.get("IMAGE_AI_PROVIDER", "openai")
    api_key = env.get("IMAGE_AI_API_KEY", "")

    if not api_key:
        raise HTTPException(400, "Image AI API key chưa cấu hình. Vào Settings → AI Tạo Ảnh.")

    async with httpx.AsyncClient(timeout=90) as client:
        if provider == "openai":
            model = env.get("IMAGE_AI_MODEL") or "dall-e-3"
            r = await client.post(
                "https://api.openai.com/v1/images/generations",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "prompt": prompt, "n": 1, "size": "1024x1024"},
            )
            if r.status_code != 200:
                raise HTTPException(502, f"DALL-E error: {r.text[:300]}")
            img_url = r.json()["data"][0]["url"]
            img_r = await client.get(img_url, timeout=30)
            return img_r.content

        elif provider == "gemini":
            img_model = env.get("IMAGE_AI_MODEL") or "imagen-3.0-generate-001"
            r = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{img_model}:predict?key={api_key}",
                json={"instances": [{"prompt": prompt}], "parameters": {"sampleCount": 1, "aspectRatio": "1:1"}},
            )
            if r.status_code != 200:
                raise HTTPException(502, f"Imagen error: {r.text[:300]}")
            b64 = r.json()["predictions"][0]["bytesBase64Encoded"]
            return base64.b64decode(b64)

        raise HTTPException(400, f"Image provider '{provider}' không hỗ trợ tạo ảnh. Chọn OpenAI hoặc Gemini.")


# ── Endpoints ─────────────────────────────────────────────────────────────────
class ScriptReq(BaseModel):
    topic_a: str
    topic_b: str
    duration: int = 40
    custom_prompt: Optional[str] = None


@router.post("/generate-script")
async def generate_script(req: ScriptReq):
    env = read_env()
    n = get_line_count(req.duration)
    prompt = req.custom_prompt or build_script_prompt(req.topic_a, req.topic_b, n, req.duration)
    raw = await call_script_ai(prompt, env)
    try:
        data = extract_json(raw)
    except Exception:
        raise HTTPException(422, f"AI không trả về JSON hợp lệ: {raw[:400]}")

    lines = data.get("lines", [])[:n]
    # Fill missing lines
    while len(lines) < n:
        lines.append({"id": len(lines) + 1, "role": "content", "text": f"Dòng {len(lines)+1}..."})

    result = {
        "lines": lines,
        "ghost_word": data.get("ghost_word", req.topic_a.upper()),
        "title_a": data.get("title_a", req.topic_a.upper()[:20]),
        "title_b": data.get("title_b", req.topic_b.upper()[:20]),
        "hook_text": data.get("hook_text", ""),
        "cta_text": data.get("cta_text", ""),
        "line_count": n,
        "duration": req.duration,
    }
    result.update({field: _prompt_value(data, field) for field in PROMPT_FIELDS})
    return result


class ImageReq(BaseModel):
    topic: str
    side: str          # "left" | "right" | "scene-{n}" | "thumbnail" | "cta"
    slug: str
    custom_prompt: Optional[str] = None


@router.post("/generate-image")
async def generate_image(req: ImageReq):
    if req.side in ("left", "right"):
        filename = f"card-{req.side}.png"
    elif req.side in ("thumbnail", "cta"):
        filename = f"{req.side}.png"
    elif re.fullmatch(r"scene-[1-9][0-9]{0,3}", req.side):
        filename = f"{req.side}.png"
    else:
        raise HTTPException(status_code=422, detail="Invalid image side")

    try:
        assets_dir = resolve_video_path(req.slug, "assets")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    env = read_env()
    from api.flowkit import enrich_prompt_for_character
    raw_p = req.custom_prompt or (
        f"Photorealistic professional photo of {req.topic}, "
        "clean white background, studio lighting, high resolution 4K. "
        "NOT illustration, NOT cartoon."
    )
    base_prompt = enrich_prompt_for_character(raw_p, req.side)

    image_bytes = await call_image_ai(base_prompt, env)

    assets_dir.mkdir(parents=True, exist_ok=True)

    dest = assets_dir / filename
    dest.write_bytes(image_bytes)

    if filename == "thumbnail.png":
        from api.thumbnail_processor import apply_fittips_thumbnail_branding
        from api.flowkit import _get_thumbnail_title
        title_text = _get_thumbnail_title(req.slug)
        apply_fittips_thumbnail_branding(dest, dest, title_text=title_text)

    return {
        "status": "saved",
        "url": f"/media/videos/{req.slug}/assets/{filename}",
        "filename": filename,
    }

