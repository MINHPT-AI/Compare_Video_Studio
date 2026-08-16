from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from server import app
from api.paths import VIDEO_DELETE_MARKER


def test_video_asset_cache_policy_uses_versioned_immutable_urls(tmp_path: Path):
    asset = tmp_path / "demo" / "assets" / "thumbnail.png"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"thumbnail")

    with patch("server.VIDEOS_DIR", tmp_path):
        with TestClient(app) as client:
            legacy = client.get("/media/videos/demo/assets/thumbnail.png")
            versioned = client.get("/media/videos/demo/assets/thumbnail.png?v=7")

    assert legacy.status_code == 200
    assert legacy.headers["cache-control"] == "no-cache, must-revalidate"
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_tombstoned_video_assets_and_renders_are_not_served(tmp_path: Path):
    project = tmp_path / "demo"
    asset = project / "assets" / "thumbnail.png"
    render = project / "renders" / "final.mp4"
    asset.parent.mkdir(parents=True)
    render.parent.mkdir(parents=True)
    asset.write_bytes(b"thumbnail")
    render.write_bytes(b"mp4")
    (project / VIDEO_DELETE_MARKER).write_text("{}", encoding="utf-8")

    with patch("server.VIDEOS_DIR", tmp_path):
        with TestClient(app) as client:
            asset_response = client.get("/media/videos/demo/assets/thumbnail.png?v=9")
            render_response = client.get("/media/videos/demo/renders/final.mp4")

    assert asset_response.status_code == 404
    assert render_response.status_code == 404


def test_video_media_cannot_follow_cross_project_asset_symlink(tmp_path: Path):
    live_asset = tmp_path / "live" / "assets" / "thumbnail.png"
    live_asset.parent.mkdir(parents=True)
    live_asset.write_bytes(b"live")
    deleted = tmp_path / "deleted"
    deleted.mkdir()
    try:
        (deleted / "assets").symlink_to(live_asset.parent, target_is_directory=True)
    except OSError:
        return  # Windows may require Developer Mode/admin privilege for symlinks.
    (deleted / VIDEO_DELETE_MARKER).write_text("{}", encoding="utf-8")

    with patch("server.VIDEOS_DIR", tmp_path):
        with TestClient(app) as client:
            response = client.get("/media/videos/deleted/assets/thumbnail.png?v=1")

    assert response.status_code == 404
