"""Avatars API — list avatar folders and poses, upload new sets."""
import shutil
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, UploadFile, File
from pydantic import BaseModel

from api.paths import AVATARS_DIR

router = APIRouter()

POSE_NAMES = ["pose-left", "pose-right", "pose-both", "pose-neutral", "pose-neutral-2"]
IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp"]


def _find_pose(folder: Path, pose: str) -> Optional[str]:
    for ext in IMAGE_EXTS:
        f = folder / f"{pose}{ext}"
        if f.exists():
            return f"/media/avatars/{folder.name}/{f.name}"
    return None


def _folder_info(folder: Path) -> dict:
    poses = {p: _find_pose(folder, p) for p in POSE_NAMES}
    return {
        "name": folder.name,
        "poses": {k: v for k, v in poses.items() if v},
        "pose_count": sum(1 for v in poses.values() if v),
        "ready": all(v for v in poses.values()),
    }


@router.get("")
def list_avatars():
    if not AVATARS_DIR.exists():
        return []
    return [
        _folder_info(d)
        for d in sorted(AVATARS_DIR.iterdir())
        if d.is_dir() and not d.name.startswith(".")
    ]


@router.get("/{folder}")
def get_avatar(folder: str):
    avatar_dir = AVATARS_DIR / folder
    if not avatar_dir.exists():
        raise HTTPException(404, "Avatar folder not found")
    return _folder_info(avatar_dir)


class FolderCreateReq(BaseModel):
    folder: str


@router.post("")
def create_avatar_folder(req: FolderCreateReq):
    """Create a new empty avatar folder."""
    name = req.folder.strip().replace(" ", "-")
    if not name:
        raise HTTPException(400, "Folder name is required")
    target = AVATARS_DIR / name
    target.mkdir(parents=True, exist_ok=True)
    return {"status": "created", "folder": name}



@router.post("/{folder}/upload/{pose_name}")
async def upload_pose(
    folder: str, pose_name: str, file: UploadFile = File(...)
):
    """Upload a single pose image into an avatar folder."""
    if pose_name not in POSE_NAMES:
        raise HTTPException(400, f"Invalid pose. Must be one of: {POSE_NAMES}")

    target_dir = AVATARS_DIR / folder
    target_dir.mkdir(parents=True, exist_ok=True)

    ext = Path(file.filename or "upload.jpg").suffix.lower() or ".jpg"
    target = target_dir / f"{pose_name}{ext}"

    contents = await file.read()
    target.write_bytes(contents)

    return {
        "status": "uploaded",
        "pose": pose_name,
        "url": f"/media/avatars/{folder}/{target.name}",
    }


@router.delete("/{folder}")
def delete_avatar_folder(folder: str):
    avatar_dir = AVATARS_DIR / folder
    if not avatar_dir.exists():
        raise HTTPException(404, "Avatar folder not found")
    shutil.rmtree(avatar_dir)
    return {"status": "deleted"}
