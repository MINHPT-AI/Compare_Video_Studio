"""Settings API v2 — channel color, gTTS voices, split AI (script vs image)."""
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter
from pydantic import BaseModel

from api.paths import ENV_FILE

router = APIRouter()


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


def write_env(updates: dict) -> None:
    env = read_env()
    env.update({k: v for k, v in updates.items() if v is not None})
    ENV_FILE.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n", encoding="utf-8")


def _m(val: str) -> str:
    return "***" if val else ""


# ── Endpoints ─────────────────────────────────────────────────────────────────
@router.get("")
def get_settings():
    env = read_env()
    return {
        # Channel
        "channel": env.get("CHANNEL", ""),
        "channel_color": env.get("CHANNEL_COLOR", "#37E6C4"),
        # gTTS
        "gtts_tld": env.get("GTTS_TLD", "com"),
        "tts_speed": env.get("TTS_SPEED", "1.25"),
        # Vbee
        "tts_engine": env.get("TTS_ENGINE", "gtts"),
        "vbee_app_id": env.get("VBEE_APP_ID", ""),
        "vbee_access_token": _m(env.get("VBEE_ACCESS_TOKEN", "")),
        "vbee_voice_code": env.get("VBEE_VOICE_CODE", "n_hanoi_male_protrainer_education_vc"),
        # Script AI
        "script_ai_provider": env.get("SCRIPT_AI_PROVIDER", env.get("AI_PROVIDER", "gemini")),
        "script_ai_key": _m(env.get("SCRIPT_AI_API_KEY", env.get("AI_API_KEY", ""))),
        "script_ai_model": env.get("SCRIPT_AI_MODEL", env.get("AI_MODEL", "")),
        "script_openrouter_model": env.get("SCRIPT_OPENROUTER_MODEL", env.get("OPENROUTER_MODEL", "google/gemini-2.5-flash")),
        # Image AI
        "image_ai_provider": env.get("IMAGE_AI_PROVIDER", "openai"),
        "image_ai_key": _m(env.get("IMAGE_AI_API_KEY", "")),
        "image_ai_model": env.get("IMAGE_AI_MODEL", "dall-e-3"),
    }


class SettingsIn(BaseModel):
    # Channel
    channel: Optional[str] = None
    channel_color: Optional[str] = None
    # gTTS
    gtts_tld: Optional[str] = None
    tts_speed: Optional[str] = None
    # Vbee
    tts_engine: Optional[str] = None
    vbee_app_id: Optional[str] = None
    vbee_access_token: Optional[str] = None
    vbee_voice_code: Optional[str] = None
    # Script AI
    script_ai_provider: Optional[str] = None
    script_ai_key: Optional[str] = None
    script_ai_model: Optional[str] = None
    script_openrouter_model: Optional[str] = None
    # Image AI
    image_ai_provider: Optional[str] = None
    image_ai_key: Optional[str] = None
    image_ai_model: Optional[str] = None


@router.put("")
def update_settings(data: SettingsIn):
    updates: dict = {}
    plain_map = {
        "channel": "CHANNEL",
        "channel_color": "CHANNEL_COLOR",
        "gtts_tld": "GTTS_TLD",
        "tts_speed": "TTS_SPEED",
        "tts_engine": "TTS_ENGINE",
        "vbee_app_id": "VBEE_APP_ID",
        "vbee_voice_code": "VBEE_VOICE_CODE",
        "script_ai_provider": "SCRIPT_AI_PROVIDER",
        "script_ai_model": "SCRIPT_AI_MODEL",
        "script_openrouter_model": "SCRIPT_OPENROUTER_MODEL",
        "image_ai_provider": "IMAGE_AI_PROVIDER",
        "image_ai_model": "IMAGE_AI_MODEL",
    }
    for field, key in plain_map.items():
        val = getattr(data, field)
        if val is not None:
            updates[key] = str(val)
    # tts_speed is handled by plain_map above
    # Secrets — skip if masked
    for field, key in [
        ("vbee_access_token", "VBEE_ACCESS_TOKEN"),
        ("script_ai_key", "SCRIPT_AI_API_KEY"),
        ("image_ai_key", "IMAGE_AI_API_KEY"),
    ]:
        val = getattr(data, field)
        if val and val != "***":
            updates[key] = val
    write_env(updates)
    return {"status": "saved"}


@router.post("/test-script-ai")
async def test_script_ai():
    env = read_env()
    provider = env.get("SCRIPT_AI_PROVIDER", env.get("AI_PROVIDER", "gemini"))
    api_key = env.get("SCRIPT_AI_API_KEY", env.get("AI_API_KEY", ""))
    return await _test_text_ai(provider, api_key, env)


@router.post("/test-image-ai")
async def test_image_ai():
    env = read_env()
    provider = env.get("IMAGE_AI_PROVIDER", "openai")
    api_key = env.get("IMAGE_AI_API_KEY", "")
    if not api_key:
        return {"success": False, "message": "Image AI API key chưa cấu hình"}
    # Just test as text to verify key validity
    return await _test_text_ai(provider, api_key, env)


async def _test_text_ai(provider: str, api_key: str, env: dict) -> dict:
    if not api_key:
        return {"success": False, "message": "API key chưa được cấu hình"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if provider == "gemini":
                model = env.get("SCRIPT_AI_MODEL") or "gemini-1.5-flash"
                r = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
                    json={"contents": [{"parts": [{"text": "Say OK"}]}]},
                )
                ok = r.status_code == 200
                return {"success": ok, "message": f"Gemini {'✅ OK' if ok else f'❌ {r.status_code}'}"}
            elif provider in ("openai", "openrouter", "dall-e"):
                base = "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
                model = env.get("SCRIPT_OPENROUTER_MODEL", "google/gemini-flash-1.5") if provider == "openrouter" else "gpt-4o-mini"
                r = await client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={"model": model, "messages": [{"role": "user", "content": "Say OK"}], "max_tokens": 5},
                )
                ok = r.status_code == 200
                return {"success": ok, "message": f"{provider.title()} {'✅ OK' if ok else f'❌ {r.status_code}'}"}
            elif provider == "claude":
                model = env.get("SCRIPT_AI_MODEL") or "claude-3-haiku-20240307"
                r = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                    json={"model": model, "max_tokens": 5, "messages": [{"role": "user", "content": "Say OK"}]},
                )
                ok = r.status_code == 200
                return {"success": ok, "message": f"Claude {'✅ OK' if ok else f'❌ {r.status_code}'}"}
    except Exception as e:
        return {"success": False, "message": str(e)}
    return {"success": False, "message": "Unknown provider"}
