"""Shared metadata rules for render assets.

This module is intentionally independent from the API routers so asset publishers
and the render pipeline use one revision/hash contract without circular imports.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional


def asset_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_fast_finalize_render(path: Path) -> bool:
    name = path.name.lower()
    return "_fast_" in path.stem.lower() or ".fast-finalize-" in name


def resolve_master_render(meta: dict, renders_dir: Path) -> Optional[Path]:
    """Resolve a full render, never a derived fast-finalize output."""
    for key in ("master_render_filename", "latest_render_filename"):
        name = meta.get(key)
        if isinstance(name, str) and Path(name).name == name:
            candidate = renders_dir / name
            if candidate.is_file() and not is_fast_finalize_render(candidate):
                return candidate

    renders = (
        [
            path
            for path in renders_dir.glob("*.mp4")
            if path.is_file() and not is_fast_finalize_render(path)
        ]
        if renders_dir.is_dir()
        else []
    )
    if not renders:
        return None
    return max(renders, key=lambda path: (path.stat().st_mtime_ns, path.name))


def record_asset_change(meta: dict, dest: Path, asset_key: str) -> tuple[dict, bool]:
    """Return metadata updated for a newly published current asset.

    ``fast_finalize_asset_*`` is deliberately untouched: those fields describe
    the assets incorporated into the latest successful render, not current files.
    """
    updated = dict(meta)
    revisions = dict(updated.get("asset_revisions") or {})
    hashes = dict(updated.get("asset_hashes") or {})
    revisions[asset_key] = int(revisions.get(asset_key, 0) or 0) + 1
    hashes[asset_key] = asset_sha256(dest)
    updated["asset_revisions"] = revisions
    updated["asset_hashes"] = hashes

    master = resolve_master_render(updated, dest.parent.parent / "renders")
    if master is not None:
        if not updated.get("master_render_filename"):
            updated["master_render_filename"] = master.name
        if not updated.get("latest_render_filename"):
            updated["latest_render_filename"] = master.name
        updated["needs_fast_finalize"] = True

    return updated, bool(updated.get("needs_fast_finalize", False))
