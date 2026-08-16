"""
Auto Compare Video — Web App Server
Run: python webapp/server.py
Access: http://localhost:8000
"""
import asyncio
import sys
import threading
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

# Ensure api/ is importable
sys.path.insert(0, str(Path(__file__).parent))

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from api.paths import WEBAPP_DIR, DATA_DIR, VIDEOS_DIR, AVATARS_DIR, MUSIC_DIR, ensure_dirs
from api.videos import router as videos_router
from api.avatars import router as avatars_router
from api.pipeline import router as pipeline_router
from api.ai import router as ai_router
from api.settings import router as settings_router
from api.music import router as music_router
from api.batch import router as batch_router
from api.fanpages import router as fanpages_router
from api.schedule import router as schedule_router
from api.comment_scheduler import run_scheduler_loop
from api.content_gen import router as content_gen_router
from api.content import router as content_router
from api.prompt_library import router as prompt_library_router
from api.flowkit import router as flowkit_router

STATIC_DIR = WEBAPP_DIR / "static"

# Ensure all data directories exist on startup
ensure_dirs()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The only background loop in the app — drives "auto first comments" timing,
    # since Facebook has no native API to schedule a comment N minutes after publish.
    asyncio.create_task(run_scheduler_loop())
    yield


app = FastAPI(title="Auto Compare Video", version="2.0.0", docs_url="/api/docs", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── API Routers ──────────────────────────────────────────────────────────────
app.include_router(videos_router,   prefix="/api/videos",   tags=["videos"])
app.include_router(avatars_router,  prefix="/api/avatars",  tags=["avatars"])
app.include_router(pipeline_router, prefix="/api/pipeline", tags=["pipeline"])
app.include_router(ai_router,       prefix="/api/ai",       tags=["ai"])
app.include_router(settings_router, prefix="/api/settings", tags=["settings"])
app.include_router(music_router,    prefix="/api/music",    tags=["music"])
app.include_router(batch_router,    prefix="/api/batch",    tags=["batch"])
app.include_router(fanpages_router, prefix="/api/fanpages", tags=["fanpages"])
app.include_router(schedule_router, prefix="/api/schedule", tags=["schedule"])
app.include_router(content_gen_router, prefix="/api/content-gen", tags=["content-gen"])
app.include_router(content_router, prefix="/api/content", tags=["content"])
app.include_router(prompt_library_router, prefix="/api/content-gen/prompts", tags=["prompt-library"])
app.include_router(flowkit_router, prefix="/api/flowkit", tags=["flowkit"])

# ── Static File Serving ──────────────────────────────────────────────────────
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _safe_media_file(root: Path, *parts: str) -> Path:
    """Resolve a requested media file while keeping it inside its canonical root."""
    root = root.resolve()
    try:
        candidate = root.joinpath(*parts).resolve()
        candidate.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(404, "Media file not found")
    if not candidate.is_file():
        raise HTTPException(404, "Media file not found")
    return candidate

@app.get("/media/videos/{slug}/renders/{filename}")
async def serve_render(slug: str, filename: str):
    path = _safe_media_file(VIDEOS_DIR, slug, "renders", filename)
    return FileResponse(str(path), media_type="video/mp4", headers={
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache"
    })

@app.get("/media/videos/{slug}/assets/{filename}")
async def serve_asset(slug: str, filename: str):
    path = _safe_media_file(VIDEOS_DIR, slug, "assets", filename)
    return FileResponse(str(path))

@app.get("/media/avatars/{folder}/{filename:path}")
async def serve_avatar(folder: str, filename: str):
    path = _safe_media_file(AVATARS_DIR, folder, filename)
    return FileResponse(str(path))


@app.get("/media/music/{filename}")
async def serve_music(filename: str):
    path = _safe_media_file(MUSIC_DIR, filename)
    return FileResponse(str(path), media_type="audio/mpeg", headers={
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache"
    })


@app.get("/media/references/characters/{filename}")
async def serve_character_reference(filename: str):
    path = _safe_media_file(DATA_DIR / "references" / "characters", filename)
    return FileResponse(str(path))

# ── SPA Fallback ─────────────────────────────────────────────────────────────
@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    idx = STATIC_DIR / "index.html"
    if idx.exists():
        return FileResponse(str(idx), headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        })
    return {"error": "Frontend not built yet. Run setup first."}


def _open_browser():
    import time; time.sleep(1.5)
    webbrowser.open("http://localhost:8000")


if __name__ == "__main__":
    import os
    os.environ.setdefault("PYTHONUTF8", "1")
    print("\n" + "="*50)
    print("  Auto Compare Video - Web App")
    print("  http://localhost:8000")
    print("  Data: " + str(DATA_DIR))
    print("="*50 + "\n")
    threading.Thread(target=_open_browser, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
