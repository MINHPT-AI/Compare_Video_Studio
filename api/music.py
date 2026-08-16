"""Music API — upload/list/delete BGM tracks."""
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import FileResponse

from api.paths import MUSIC_DIR

router = APIRouter()

ALLOWED_EXTS = {".mp3", ".wav", ".m4a", ".ogg", ".flac"}


def _track_info(f: Path) -> dict:
    return {
        "name": f.name,
        "stem": f.stem,
        "size": f.stat().st_size,
        "size_mb": round(f.stat().st_size / 1_048_576, 2),
        "url": f"/media/music/{f.name}",
        "ext": f.suffix.lower(),
    }


@router.get("")
def list_music():
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    return [
        _track_info(f)
        for f in sorted(MUSIC_DIR.iterdir())
        if f.is_file() and f.suffix.lower() in ALLOWED_EXTS
    ]


@router.post("/upload")
async def upload_music(file: UploadFile = File(...)):
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    original = file.filename or "track.mp3"
    # Sanitize filename
    name = re.sub(r"[^\w\s.\-]", "", original).strip().replace(" ", "-")
    if not name:
        name = "track.mp3"
    dest = MUSIC_DIR / name
    dest.write_bytes(await file.read())
    return {"status": "uploaded", **_track_info(dest)}


@router.delete("/{filename}")
def delete_music(filename: str):
    path = MUSIC_DIR / filename
    if not path.exists():
        raise HTTPException(404, "Track not found")
    path.unlink()
    return {"status": "deleted", "name": filename}
