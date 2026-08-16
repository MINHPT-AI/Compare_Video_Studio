from pathlib import Path

import pytest
from fastapi import HTTPException

from server import _safe_media_file


def test_safe_media_file_allows_nested_file_inside_root(tmp_path: Path):
    root = tmp_path / "media"
    target = root / "avatar" / "pose.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"image")

    assert _safe_media_file(root, "avatar", "pose.png") == target.resolve()


@pytest.mark.parametrize(
    "parts",
    [
        ("..", "outside.txt"),
        ("avatar", "..", "..", "outside.txt"),
    ],
)
def test_safe_media_file_rejects_parent_traversal_even_when_target_exists(
    tmp_path: Path, parts: tuple[str, ...]
):
    root = tmp_path / "media"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    with pytest.raises(HTTPException) as exc:
        _safe_media_file(root, *parts)

    assert exc.value.status_code == 404

