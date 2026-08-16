"""Focused tests for immutable-master thumbnail/CTA fast finalization."""

import asyncio
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

from api import pipeline


def _image_bytes(color=(30, 70, 110)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 48), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _write_image(path: Path, color=(30, 70, 110)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_image_bytes(color))


def _upload(payload: bytes, filename="image.png") -> UploadFile:
    return UploadFile(
        filename=filename,
        file=BytesIO(payload),
        headers=Headers({"content-type": "image/png"}),
    )


class FastFinalizeTests(unittest.TestCase):
    def _project(self, root: Path, *, legacy=False) -> tuple[Path, Path]:
        vdir = root / "demo"
        renders = vdir / "renders"
        renders.mkdir(parents=True)
        master = renders / "master.mp4"
        master.write_bytes(b"master video")
        _write_image(vdir / "assets" / "thumbnail.png")
        _write_image(vdir / "assets" / "cta.png", (110, 70, 30))
        meta = {
            "id": "demo",
            "needs_fast_finalize": True,
            "asset_revisions": {"thumbnail": 2, "cta": 3},
            "asset_hashes": {"thumbnail": "a", "cta": "b"},
        }
        if not legacy:
            meta.update({
                "master_render_filename": master.name,
                "latest_render_filename": master.name,
            })
        else:
            meta["asset_revisions"] = {}
            meta["asset_hashes"] = {}
        (vdir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return vdir, master

    def test_fast_finalize_updates_latest_only_after_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir, master = self._project(Path(tmp))
            source = {"duration": 40.0, "width": 1080, "height": 1920, "has_audio": True, "audio_codec": "aac"}
            output = dict(source)

            async def fake_finalize(_master, _thumbnail, _cta, stage, _probe):
                self.assertEqual(master, _master)
                stage.write_bytes(b"validated output")

            with (
                patch.object(pipeline, "resolve_video_path", return_value=vdir),
                patch.object(pipeline, "_probe_video", new=AsyncMock(side_effect=[source, output])),
                patch.object(pipeline, "_run_fast_finalize_ffmpeg", side_effect=fake_finalize),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                result = asyncio.run(pipeline.fast_finalize("demo"))

            meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(master.name, meta["master_render_filename"])
            self.assertEqual(result["latest_render_filename"], meta["latest_render_filename"])
            self.assertFalse(meta["needs_fast_finalize"])
            self.assertEqual(b"validated output", (vdir / "renders" / result["latest_render_filename"]).read_bytes())

    def test_failed_finalize_preserves_previous_latest_and_cleans_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir, master = self._project(Path(tmp))
            source = {"duration": 40.0, "width": 1080, "height": 1920, "has_audio": True}

            async def fail_finalize(_master, _thumbnail, _cta, stage, _probe):
                stage.write_bytes(b"partial")
                raise pipeline.FastFinalizeError("encoder failed")

            with (
                patch.object(pipeline, "resolve_video_path", return_value=vdir),
                patch.object(pipeline, "_probe_video", new=AsyncMock(return_value=source)),
                patch.object(pipeline, "_run_fast_finalize_ffmpeg", side_effect=fail_finalize),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(pipeline.fast_finalize("demo"))

            self.assertEqual(500, raised.exception.status_code)
            meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(master.name, meta["latest_render_filename"])
            self.assertTrue(meta["needs_fast_finalize"])
            self.assertEqual([], list((vdir / "renders").glob(".*.fast-finalize-*.mp4")))

    def test_no_audio_master_stays_no_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir, _ = self._project(Path(tmp))
            source = {"duration": 40.0, "width": 1080, "height": 1920, "has_audio": False}

            async def fake_finalize(_master, _thumbnail, _cta, stage, probe):
                self.assertFalse(probe["has_audio"])
                stage.write_bytes(b"silent output")

            with (
                patch.object(pipeline, "resolve_video_path", return_value=vdir),
                patch.object(pipeline, "_probe_video", new=AsyncMock(side_effect=[source, dict(source)])),
                patch.object(pipeline, "_run_fast_finalize_ffmpeg", side_effect=fake_finalize),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                result = asyncio.run(pipeline.fast_finalize("demo"))
            self.assertEqual("finalized", result["status"])

    def test_legacy_render_is_promoted_to_immutable_master_on_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir, master = self._project(Path(tmp), legacy=True)
            dest = vdir / "assets" / "cta.png"
            with (
                patch.object(pipeline, "resolve_video_path", return_value=dest),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                result = asyncio.run(pipeline.upload_card("demo", "cta", _upload(_image_bytes((5, 10, 15)))))

            meta = json.loads((vdir / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(result["needs_fast_finalize"])
            self.assertEqual(master.name, meta["master_render_filename"])
            self.assertEqual(master.name, meta["latest_render_filename"])
            self.assertEqual(1, meta["asset_revisions"]["cta"])
            self.assertEqual(64, len(meta["asset_hashes"]["cta"]))

    def test_ffmpeg_legacy_probe_parser(self):
        summary = """
Duration: 00:00:40.04, start: 0.000000, bitrate: 1000 kb/s
  Stream #0:0: Video: h264 (High), yuv420p, 1080x1920, 30 fps
  Stream #0:1: Audio: aac (LC), 48000 Hz, stereo
"""
        result = pipeline._parse_ffmpeg_probe(summary)
        self.assertAlmostEqual(40.04, result["duration"])
        self.assertEqual((1080, 1920), (result["width"], result["height"]))
        self.assertTrue(result["has_audio"])

    def test_full_v1_then_full_v2_fast_finalize_uses_v2_master(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "demo"
            renders = vdir / "renders"
            renders.mkdir(parents=True)
            full_v1 = renders / "full-v1.mp4"
            full_v2 = renders / "full-v2.mp4"
            full_v1.write_bytes(b"v1")
            full_v2.write_bytes(b"v2")
            _write_image(vdir / "assets" / "thumbnail.png")
            _write_image(vdir / "assets" / "cta.png")
            meta_path = vdir / "meta.json"
            meta_path.write_text(json.dumps({"id": "demo"}), encoding="utf-8")
            pipeline.persist_latest_render(meta_path, full_v1.name)
            pipeline.persist_latest_render(meta_path, full_v2.name)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta.update({
                "needs_fast_finalize": True,
                "asset_revisions": {"thumbnail": 2, "cta": 2},
                "asset_hashes": {"thumbnail": "a", "cta": "b"},
            })
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            probe = {"duration": 40.0, "width": 1080, "height": 1920, "has_audio": True}
            used_masters = []

            async def fake_finalize(master, _thumbnail, _cta, stage, _probe):
                used_masters.append(master)
                stage.write_bytes(b"fast from v2")

            with (
                patch.object(pipeline, "resolve_video_path", return_value=vdir),
                patch.object(pipeline, "_probe_video", new=AsyncMock(side_effect=[probe, dict(probe)])),
                patch.object(pipeline, "_run_fast_finalize_ffmpeg", side_effect=fake_finalize),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                result = asyncio.run(pipeline.fast_finalize("demo"))

            self.assertEqual([full_v2], used_masters)
            self.assertEqual(full_v2.name, result["master_render_filename"])


if __name__ == "__main__":
    unittest.main()
