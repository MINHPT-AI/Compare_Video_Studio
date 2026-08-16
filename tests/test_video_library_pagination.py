import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from api import video_deletion, videos


def _project(root: Path, slug: str, created_at: str, *, render: bool = False) -> Path:
    project = root / slug
    (project / "assets").mkdir(parents=True)
    (project / "meta.json").write_text(json.dumps({
        "name": slug,
        "created_at": created_at,
    }), encoding="utf-8")
    if render:
        renders = project / "renders"
        renders.mkdir()
        (renders / "final.mp4").write_bytes(b"mp4")
    return project


def test_library_orders_by_created_at_and_paginates_eight_items():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for index in range(10):
            _project(root, f"video-{index}", f"2026-08-{index + 1:02d}T10:00:00+00:00")

        with patch.object(videos, "VIDEOS_DIR", root):
            first = videos.list_video_library(page=1, page_size=8)
            second = videos.list_video_library(page=2, page_size=8)

        assert first["total"] == 10
        assert first["total_pages"] == 2
        assert [item["slug"] for item in first["items"]] == [f"video-{i}" for i in range(9, 1, -1)]
        assert [item["slug"] for item in second["items"]] == ["video-1", "video-0"]


def test_library_hides_tombstoned_projects_and_clamps_removed_last_page():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for index in range(9):
            _project(root, f"video-{index}", f"2026-08-{index + 1:02d}T10:00:00+00:00")
        deleted = root / "video-8"
        video_deletion._write_delete_marker(deleted, "video-8")

        with patch.object(videos, "VIDEOS_DIR", root):
            result = videos.list_video_library(page=2, page_size=8)

        assert result["total"] == 8
        assert result["total_pages"] == 1
        assert result["page"] == 1
        assert all(item["slug"] != "video-8" for item in result["items"])


def test_thumbnail_or_render_mtime_does_not_reorder_created_videos():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        older = _project(root, "older", "2026-08-01T10:00:00+00:00", render=True)
        _project(root, "newer", "2026-08-02T10:00:00+00:00", render=True)
        (older / "assets" / "thumbnail.png").write_bytes(b"new thumbnail bytes")

        with patch.object(videos, "VIDEOS_DIR", root):
            result = videos.list_video_library(page=1, page_size=8)

        assert [item["slug"] for item in result["items"]] == ["newer", "older"]


def test_library_only_hydrates_projects_on_requested_page():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for index in range(20):
            _project(root, f"video-{index}", f"2026-08-{(index % 28) + 1:02d}T10:00:00+00:00")

        real_video_info = videos._video_info
        with (
            patch.object(videos, "VIDEOS_DIR", root),
            patch.object(videos, "_video_info", wraps=real_video_info) as hydrate,
        ):
            result = videos.list_video_library(page=1, page_size=8)

        assert len(result["items"]) == 8
        assert hydrate.call_count == 8
