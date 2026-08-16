"""Tests for thumbnail source separation, idempotent branding, prompt contracts, and frontend title rendering."""

import asyncio
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch, MagicMock

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

from api import ai, flowkit, paths, pipeline, thumbnail_processor, videos


def _create_test_image(width=1080, height=1920, color=(30, 80, 150)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


class ThumbnailIdempotencyTests(unittest.TestCase):
    def test_prompt_enrichment_contains_negative_contract_for_thumbnail(self):
        # When raw prompt is custom or default, thumbnail constraint must be included
        res = flowkit.enrich_prompt_for_character("Healthy food comparison", "thumbnail")
        self.assertIn("BACKGROUND IMAGE ONLY", res)
        self.assertIn("No text, no letters, no words, no numbers", res)
        self.assertIn("no typography, no logo, no watermark", res)
        self.assertIn("Coach_DuongHoang", res)

        # When Coach is already in raw prompt, negative constraint must still be enforced
        custom_with_coach = "Photo of Coach_DuongHoang presenting food"
        res_custom = flowkit.enrich_prompt_for_character(custom_with_coach, "thumbnail")
        self.assertIn("BACKGROUND IMAGE ONLY", res_custom)
        self.assertIn("Coach_DuongHoang", res_custom)

        # CTA prompt should NOT have the thumbnail background constraint
        res_cta = flowkit.enrich_prompt_for_character("Follow us for more", "cta")
        self.assertNotIn("BACKGROUND IMAGE ONLY", res_cta)
        self.assertIn("pointing DOWN", res_cta)

    def test_ai_generate_image_saves_thumbnail_source_and_brands_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "keto-vs-low-carb" / "assets"
            assets_dir.mkdir(parents=True)

            img_bytes = _create_test_image()

            def mock_branding(*args, **kwargs):
                out = kwargs.get("output_image_path") or args[1]
                Path(out).write_bytes(_create_test_image())
                return True

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(ai, "read_env", return_value={}),
                patch.object(ai, "call_image_ai", new=AsyncMock(return_value=img_bytes)),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", side_effect=mock_branding) as branding_mock,
            ):
                req = ai.ImageReq(topic="Keto vs Low Carb", side="thumbnail", slug="keto-vs-low-carb")
                res = asyncio.run(ai.generate_image(req))

            self.assertEqual(res["status"], "saved")
            self.assertEqual(res["filename"], "thumbnail.png")

            # Verify clean source was saved
            source_path = assets_dir / "thumbnail-source.png"
            self.assertTrue(source_path.exists())

            # Verify branding was called on staged source
            branding_mock.assert_called_once()
            call_source = Path(branding_mock.call_args.kwargs.get("bg_image_path") or branding_mock.call_args.args[0])
            self.assertTrue(call_source.name.startswith(".thumbnail-source.png.stage-"))

    def test_flowkit_download_saves_thumbnail_source_and_brands_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            assets_dir = videos_root / "demo-slug" / "assets"
            assets_dir.mkdir(parents=True)
            img_bytes = _create_test_image()

            def mock_branding(*args, **kwargs):
                out = kwargs.get("output_image_path") or args[1]
                Path(out).write_bytes(_create_test_image())
                return True

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", side_effect=mock_branding) as branding_mock,
            ):
                mock_client = AsyncMock()
                # Mock responses for projects, videos, scenes, requests, downloads
                resp_p = MagicMock(status_code=200, json=lambda: [{"id": "p1", "name": "demo-slug"}])
                resp_v = MagicMock(status_code=200, json=lambda: [{"id": "v1"}])
                resp_s = MagicMock(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: [
                        {"id": "sc0", "vertical_image_url": "http://test/thumb.png"},
                        {"id": "sc1", "vertical_image_url": "http://test/left.png"},
                    ],
                )
                resp_req = MagicMock(status_code=200, json=lambda: [])
                resp_dl_thumb = MagicMock(status_code=200, content=img_bytes)
                resp_dl_left = MagicMock(status_code=200, content=img_bytes)

                mock_client.get.side_effect = [
                    resp_p, resp_v, resp_s, resp_req, resp_dl_thumb, resp_dl_left
                ]

                with patch("api.flowkit.httpx.AsyncClient") as mock_async:
                    mock_async.return_value.__aenter__.return_value = mock_client
                    req = flowkit.DownloadImagesRequest(video_slug="demo-slug")
                    res = asyncio.run(flowkit.download_flowkit_images(req))

                self.assertEqual(res["status"], "success")
                self.assertEqual(res["downloaded"], 2)

                source_path = assets_dir / "thumbnail-source.png"
                self.assertTrue(source_path.exists())

                branding_mock.assert_called_once()
                call_source = Path(branding_mock.call_args.kwargs.get("bg_image_path") or branding_mock.call_args.args[0])
                self.assertTrue(call_source.name.startswith(".thumbnail-source.png.stage-"))

    def test_branding_is_idempotent_from_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_file = tmp_path / "thumbnail-source.png"
            dest_file = tmp_path / "thumbnail.png"

            # Create clean source image
            source_file.write_bytes(_create_test_image(1080, 1920, (50, 100, 150)))

            # 1st run
            ok1 = thumbnail_processor.process_thumbnail_branding(
                source_path=source_file,
                dest_path=dest_file,
                title_text="KETO vs EAT CLEAN",
                topic_a="KETO",
                topic_b="EAT CLEAN",
            )
            self.assertTrue(ok1)
            self.assertTrue(dest_file.exists())
            bytes_run_1 = dest_file.read_bytes()

            # 2nd run from same source
            ok2 = thumbnail_processor.process_thumbnail_branding(
                source_path=source_file,
                dest_path=dest_file,
                title_text="KETO vs EAT CLEAN",
                topic_a="KETO",
                topic_b="EAT CLEAN",
            )
            self.assertTrue(ok2)
            bytes_run_2 = dest_file.read_bytes()

            # Output should be generated from source and remain consistent
            self.assertEqual(len(bytes_run_1), len(bytes_run_2))
            with Image.open(dest_file) as img:
                self.assertEqual(img.size, (1080, 1920))

    def test_legacy_video_without_thumbnail_source_returns_properly(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_dir = Path(tmp)
            vdir = videos_dir / "legacy-video"
            vdir.mkdir(parents=True)
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            (assets_dir / "thumbnail.png").write_bytes(_create_test_image())

            meta_file = vdir / "meta.json"
            meta_file.write_text('{"name": "Legacy", "topic_a": "A", "topic_b": "B"}', encoding="utf-8")

            with patch.object(videos, "VIDEOS_DIR", videos_dir):
                info = videos._video_info("legacy-video")

            self.assertIsNotNone(info)
            self.assertEqual(info["slug"], "legacy-video")
            self.assertEqual(info["thumbnail"], "/media/videos/legacy-video/assets/thumbnail.png")


if __name__ == "__main__":
    unittest.main()
