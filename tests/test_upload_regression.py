"""Regression tests for safe image uploads and canonical edit-mode slugs."""

import asyncio
import os
from io import BytesIO
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

from api import paths, pipeline, thumbnail_processor


def _image_bytes(image_format: str = "PNG") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 48), (25, 50, 75)).save(buffer, format=image_format)
    return buffer.getvalue()


def _upload(payload: bytes, filename: str, content_type: str) -> UploadFile:
    return UploadFile(
        filename=filename,
        file=BytesIO(payload),
        headers=Headers({"content-type": content_type}),
    )


class UploadRegressionTests(unittest.TestCase):
    def test_thumbnail_upload_mode_finished_normalizes_without_branding(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            dest = assets_dir / "thumbnail.png"
            uploaded = _upload(_image_bytes("JPEG"), "thumbnail.jpg", "image/jpeg")

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(
                    thumbnail_processor,
                    "apply_fittips_thumbnail_branding",
                    return_value=True,
                ) as branding,
            ):
                result = asyncio.run(
                    pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="finished")
                )

            self.assertEqual(result["status"], "saved")
            with Image.open(dest) as image:
                image.load()
                self.assertEqual(image.format, "PNG")
            branding.assert_not_called()

    def test_thumbnail_upload_mode_background_saves_source_and_brands(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "existing-video" / "assets"
            assets_dir.mkdir(parents=True)
            dest = assets_dir / "thumbnail.png"
            source_dest = assets_dir / "thumbnail-source.png"
            uploaded = _upload(_image_bytes("JPEG"), "thumbnail.jpg", "image/jpeg")

            def mock_branding(*args, **kwargs):
                out = kwargs.get("output_image_path") or args[1]
                Path(out).write_bytes(_image_bytes("PNG"))
                return True

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(
                    thumbnail_processor,
                    "apply_fittips_thumbnail_branding",
                    side_effect=mock_branding,
                ) as branding,
            ):
                result = asyncio.run(
                    pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="background")
                )

            self.assertEqual(result["status"], "saved")
            self.assertTrue(source_dest.exists())
            self.assertTrue(dest.exists())
            with Image.open(source_dest) as image:
                image.load()
                self.assertEqual(image.format, "PNG")
            branding.assert_called_once()

    def test_thumbnail_upload_invalid_mode_returns_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            (videos_root / "existing-video" / "assets").mkdir(parents=True)
            uploaded = _upload(_image_bytes("PNG"), "thumbnail.png", "image/png")
            with patch.object(paths, "VIDEOS_DIR", videos_root):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="invalid_mode")
                    )
            self.assertEqual(raised.exception.status_code, 400)

    def test_invalid_thumbnail_does_not_overwrite_existing_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "existing-video" / "assets"
            assets_dir.mkdir(parents=True)
            dest = assets_dir / "thumbnail.png"
            original = _image_bytes("PNG")
            dest.write_bytes(original)
            uploaded = _upload(b"not an image", "thumbnail.png", "image/png")

            with patch.object(paths, "VIDEOS_DIR", videos_root):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        pipeline.upload_card("existing-video", "thumbnail", uploaded)
                    )

            self.assertEqual(raised.exception.status_code, 422)
            self.assertEqual(dest.read_bytes(), original)
            self.assertEqual(list(dest.parent.glob(".*.stage-*")), [])

    def test_thumbnail_branding_failure_keeps_existing_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "existing-video" / "assets"
            assets_dir.mkdir(parents=True)
            dest = assets_dir / "thumbnail.png"
            original = _image_bytes("PNG")
            dest.write_bytes(original)
            uploaded = _upload(_image_bytes("PNG"), "thumbnail.png", "image/png")

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(
                    thumbnail_processor, "apply_fittips_thumbnail_branding", return_value=False
                ),
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(
                        pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="background")
                    )

            self.assertEqual(raised.exception.status_code, 500)
            self.assertEqual(dest.read_bytes(), original)

    def test_upload_boundaries_return_specific_errors(self):
        cases = (
            (_upload(b"text", "notes.txt", "text/plain"), 415),
            (_upload(b"", "empty.png", "image/png"), 422),
        )
        for uploaded, expected_status in cases:
            with self.subTest(expected_status=expected_status):
                with tempfile.TemporaryDirectory() as tmp:
                    dest = Path(tmp) / "video" / "assets" / "thumbnail.png"
                    with patch.object(pipeline, "resolve_video_path", return_value=dest):
                        with self.assertRaises(HTTPException) as raised:
                            asyncio.run(
                                pipeline.upload_card("video", "thumbnail", uploaded)
                            )
                    self.assertEqual(raised.exception.status_code, expected_status)
                    self.assertFalse(dest.exists())

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "video" / "assets" / "thumbnail.png"
            uploaded = _upload(b"12345", "large.png", "image/png")
            with (
                patch.object(pipeline, "resolve_video_path", return_value=dest),
                patch.object(pipeline, "MAX_IMAGE_UPLOAD_BYTES", 4),
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(pipeline.upload_card("video", "thumbnail", uploaded))
            self.assertEqual(raised.exception.status_code, 413)
            self.assertFalse(dest.exists())

    def test_upload_refuses_to_race_an_active_render(self):
        async def scenario():
            lock = paths.get_pipeline_lock("video")
            await lock.acquire()
            uploaded = _upload(_image_bytes(), "thumbnail.png", "image/png")
            try:
                with self.assertRaises(HTTPException) as raised:
                    await pipeline.upload_card("video", "thumbnail", uploaded)
                return raised.exception
            finally:
                lock.release()

        error = asyncio.run(scenario())
        self.assertEqual(error.status_code, 409)

    def test_windows_sharing_violation_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / ".thumbnail.png.upload-stage"
            dest = Path(tmp) / "thumbnail.png"
            stage.write_bytes(_image_bytes())
            busy = PermissionError("sharing violation")
            busy.winerror = 32

            with (
                patch.object(os, "replace", side_effect=[busy, busy, None]) as replace,
                patch.object(asyncio, "sleep", new=AsyncMock()) as sleep,
            ):
                asyncio.run(pipeline._replace_uploaded_asset(stage, dest))

            self.assertEqual(replace.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_exhausted_sharing_retries_keep_the_existing_asset(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "video" / "assets"
            assets_dir.mkdir(parents=True)
            dest = assets_dir / "thumbnail.png"
            original = _image_bytes()
            dest.write_bytes(original)
            uploaded = _upload(_image_bytes(), "thumbnail.png", "image/png")
            busy = PermissionError("sharing violation")
            busy.winerror = 32

            import time
            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(os, "replace", side_effect=busy),
                patch.object(time, "sleep"),
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(pipeline.upload_card("video", "thumbnail", uploaded))

            self.assertEqual(raised.exception.status_code, 409)
            self.assertEqual(dest.read_bytes(), original)
            self.assertEqual(list(dest.parent.glob(".*.stage-*")), [])

    def test_frontend_preserves_canonical_slug_for_edit_operations(self):
        html = Path("static/index.html").read_text(encoding="utf-8")

        self.assertIn("editingSlug: null", html)
        self.assertIn("function getActiveVideoSlug()", html)
        self.assertGreaterEqual(html.count("S.editingSlug = v.slug;"), 2)
        self.assertIn('onclick="startNewVideo(this)"', html)
        self.assertIn("const slug = getActiveVideoSlug();", html)
        for function_name in (
            "genSceneImage",
            "uploadSceneImage",
            "genImage",
            "handleUpload",
            "generateSingleFlowkit",
            "generateAllFlowkitImages",
            "syncFlowkitImages",
            "startPipeline",
        ):
            pattern = rf"async function {function_name}\([^)]*\) \{{[\s\S]{{0,2500}}?getActiveVideoSlug\(\)"
            self.assertRegex(html, pattern, function_name)
        resume_start = html.index("async function resumeVideo()")
        resume_end = html.index("async function renderDirectly()", resume_start)
        resume_source = html[resume_start:resume_end]
        self.assertLess(
            resume_source.index("S.editingSlug = v.slug;"),
            resume_source.index("applyScriptMetadata(v);"),
        )
        self.assertIn("wizardEpoch", resume_source)


if __name__ == "__main__":
    unittest.main()
