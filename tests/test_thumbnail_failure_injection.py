"""Failure-injection, transaction rollback, and boundary tests for thumbnail operations."""

import asyncio
import io
import json
import hashlib
import os
import shutil
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException, UploadFile
from PIL import Image
from starlette.datastructures import Headers

from api import ai, flowkit, paths, pipeline, thumbnail_processor, thumbnail_service
from api.paths import resolve_video_path


def _image_bytes(format: str = "PNG", size: tuple[int, int] = (1080, 1920), color: tuple[int, int, int] = (40, 100, 160)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, format=format)
    return buffer.getvalue()


def _upload_file(payload: bytes, filename: str = "thumbnail.png", content_type: str = "image/png") -> UploadFile:
    file = UploadFile(filename=filename, file=BytesIO(payload), headers=Headers({"content-type": content_type}))
    return file


class ThumbnailFailureInjectionTests(unittest.TestCase):
    # ── AI / Flowkit Failure Injection ──────────────────────────────────────────

    def test_ai_branding_false_returns_500_and_keeps_old_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "test-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(10, 10, 10))
            old_source = _image_bytes(color=(20, 20, 20))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(ai, "read_env", return_value={}),
                patch.object(ai, "call_image_ai", new=AsyncMock(return_value=_image_bytes(color=(200, 200, 200)))),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", return_value=False),
            ):
                req = ai.ImageReq(topic="Keto vs Low Carb", side="thumbnail", slug="test-video")
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(ai.generate_image(req))

                self.assertEqual(ctx.exception.status_code, 500)
                # Old source and old final must remain completely untouched
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
                self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)

    def test_ai_branding_exception_returns_500_and_keeps_old_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "test-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(10, 10, 10))
            (assets_dir / "thumbnail.png").write_bytes(old_final)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(ai, "read_env", return_value={}),
                patch.object(ai, "call_image_ai", new=AsyncMock(return_value=_image_bytes())),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", side_effect=RuntimeError("Branding crashed")),
            ):
                req = ai.ImageReq(topic="Topic", side="thumbnail", slug="test-video")
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(ai.generate_image(req))

                self.assertEqual(ctx.exception.status_code, 500)
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)

    def test_ai_corrupt_provider_payload_returns_422_and_no_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "test-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            for bad_payload in [b"", b"<html>502 Bad Gateway</html>", b"\x89PNG\r\n\x1a\n\x00\x00corrupt"]:
                with (
                    patch.object(paths, "VIDEOS_DIR", videos_root),
                    patch.object(ai, "read_env", return_value={}),
                    patch.object(ai, "call_image_ai", new=AsyncMock(return_value=bad_payload)),
                ):
                    req = ai.ImageReq(topic="Topic", side="thumbnail", slug="test-video")
                    with self.assertRaises(HTTPException) as ctx:
                        asyncio.run(ai.generate_image(req))
                    self.assertEqual(ctx.exception.status_code, 422)
                    self.assertFalse((assets_dir / "thumbnail.png").exists())
                    self.assertFalse((assets_dir / "thumbnail-source.png").exists())

    def test_flowkit_batch_download_thumbnail_failure_does_not_increment_downloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "demo-slug"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(5, 5, 5))
            (assets_dir / "thumbnail.png").write_bytes(old_final)

            mock_client = AsyncMock()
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
            resp_dl_thumb = MagicMock(status_code=200, content=_image_bytes())
            resp_dl_left = MagicMock(status_code=200, content=_image_bytes())
            mock_client.get.side_effect = [resp_p, resp_v, resp_s, resp_req, resp_dl_thumb, resp_dl_left]

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch("api.flowkit.httpx.AsyncClient") as mock_async,
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", return_value=False),
            ):
                mock_async.return_value.__aenter__.return_value = mock_client
                req = flowkit.DownloadImagesRequest(video_slug="demo-slug")
                res = asyncio.run(flowkit.download_flowkit_images(req))

                # Downloaded count should only be 1 (left image), NOT thumbnail!
                self.assertEqual(res["downloaded"], 1)
                self.assertIn("thumbnail", res.get("failed_items", ["thumbnail"]))
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)

    # ── Upload Background Failure & Dual Rollback ───────────────────────────────

    def test_upload_background_branding_failure_restores_old_source_and_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 2, 3))
            old_source = _image_bytes(color=(4, 5, 6))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            uploaded = _upload_file(_image_bytes(color=(100, 100, 100)))

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", return_value=False),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="background"))
                self.assertEqual(ctx.exception.status_code, 500)
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
                self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)

    def test_upload_background_final_replace_failure_restores_old_source_and_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 2, 3))
            old_source = _image_bytes(color=(4, 5, 6))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            uploaded = _upload_file(_image_bytes(color=(100, 100, 100)))

            real_replace = os.replace
            replace_count = 0
            def flaky_replace(src, dst):
                nonlocal replace_count
                if str(dst).endswith("thumbnail.png"):
                    replace_count += 1
                    if replace_count == 1:
                        raise PermissionError("Simulated locked thumbnail.png during commit")
                return real_replace(src, dst)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch("os.replace", side_effect=flaky_replace),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="background"))
                self.assertEqual(ctx.exception.status_code, 500)
                # Verify BOTH old source and old final are restored
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
                self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)

    def test_upload_background_metadata_failure_restores_source_final_and_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 2, 3))
            old_source = _image_bytes(color=(4, 5, 6))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            meta_file = vdir / "meta.json"
            original_meta = '{"name": "Original Video", "fast_finalize_asset_revisions": {"thumbnail": 1}}'
            meta_file.write_text(original_meta, encoding="utf-8")

            uploaded = _upload_file(_image_bytes(color=(100, 100, 100)))

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_service, "_record_thumbnail_asset_metadata", side_effect=OSError("Disk write error during meta")),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="background"))
                self.assertEqual(ctx.exception.status_code, 500)
                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
                self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)
                self.assertEqual(meta_file.read_text(encoding="utf-8"), original_meta)

    def test_upload_background_rollback_cleans_new_files_when_none_existed_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "new-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            uploaded = _upload_file(_image_bytes())

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding", return_value=False),
            ):
                with self.assertRaises(HTTPException):
                    asyncio.run(pipeline.upload_card("new-video", "thumbnail", uploaded, mode="background"))

                # No partial files or leakages left
                self.assertFalse((assets_dir / "thumbnail.png").exists())
                self.assertFalse((assets_dir / "thumbnail-source.png").exists())
                staging_files = list(assets_dir.glob(".*"))
                self.assertEqual(staging_files, [])

    # ── Upload Finished Policy & Rollback ───────────────────────────────────────

    def test_upload_finished_deletes_old_source_in_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 2, 3))
            old_source = _image_bytes(color=(4, 5, 6))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            new_final = _image_bytes(color=(50, 50, 50))
            uploaded = _upload_file(new_final)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding") as mock_branding,
            ):
                res = asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="finished"))
                self.assertEqual(res["status"], "saved")
                mock_branding.assert_not_called()
                # Final is updated
                with Image.open(assets_dir / "thumbnail.png") as img:
                    self.assertEqual(img.size, (1080, 1920))
                # Old source is cleanly deleted to prevent mismatch
                self.assertFalse((assets_dir / "thumbnail-source.png").exists())

    def test_upload_finished_replace_failure_restores_old_source_and_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 2, 3))
            old_source = _image_bytes(color=(4, 5, 6))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            uploaded = _upload_file(_image_bytes())

            real_replace = os.replace
            replace_count = 0
            def flaky_replace(src, dst):
                nonlocal replace_count
                if str(dst).endswith("thumbnail.png"):
                    replace_count += 1
                    if replace_count == 1:
                        raise PermissionError("Locked thumbnail.png")
                return real_replace(src, dst)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch("os.replace", side_effect=flaky_replace),
            ):
                with self.assertRaises(HTTPException):
                    asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="finished"))

                self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
                self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)

    def test_upload_invalid_mode_returns_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            uploaded = _upload_file(_image_bytes())

            with patch.object(paths, "VIDEOS_DIR", videos_root):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card("existing-video", "thumbnail", uploaded, mode="invalid_xyz"))
                self.assertEqual(ctx.exception.status_code, 400)

    def test_upload_mode_param_for_non_thumbnail_side_rejected_with_400(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "existing-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            uploaded = _upload_file(_image_bytes(), filename="left.png")

            with patch.object(paths, "VIDEOS_DIR", videos_root):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card("existing-video", "left", uploaded, mode="finished"))
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("chỉ áp dụng cho upload thumbnail", ctx.exception.detail)

    # ── Idempotency & Determinism ───────────────────────────────────────────────

    def test_idempotency_two_runs_from_clean_source_produce_exact_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "demo-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            source_bytes = _image_bytes(color=(30, 70, 110))
            (assets_dir / "thumbnail-source.png").write_bytes(source_bytes)

            from api.thumbnail_processor import process_thumbnail_branding

            # Run 1
            ok1 = process_thumbnail_branding(
                source_path=assets_dir / "thumbnail-source.png",
                dest_path=assets_dir / "thumbnail.png",
                title_text="KETO vs EAT CLEAN",
                topic_a="KETO",
                topic_b="EAT CLEAN",
            )
            self.assertTrue(ok1)
            bytes1 = (assets_dir / "thumbnail.png").read_bytes()

            # Run 2
            ok2 = process_thumbnail_branding(
                source_path=assets_dir / "thumbnail-source.png",
                dest_path=assets_dir / "thumbnail.png",
                title_text="KETO vs EAT CLEAN",
                topic_a="KETO",
                topic_b="EAT CLEAN",
            )
            self.assertTrue(ok2)
            bytes2 = (assets_dir / "thumbnail.png").read_bytes()

            # Deterministic output verification
            self.assertEqual(bytes1, bytes2)

    # ── Concurrency & Locking ───────────────────────────────────────────────────

    def test_concurrency_upload_when_render_locked_returns_409(self):
        async def scenario():
            lock = paths.get_pipeline_lock("locked-video")
            await lock.acquire()
            uploaded = _upload_file(_image_bytes())
            with self.assertRaises(HTTPException) as ctx:
                await pipeline.upload_card("locked-video", "thumbnail", uploaded)
            lock.release()
            return ctx.exception

        err = asyncio.run(scenario())
        self.assertEqual(err.status_code, 409)

    # ── Prompt Constraint Deduplication ─────────────────────────────────────────

    def test_prompt_constraint_cannot_be_bypassed_by_substring(self):
        # A prompt with substring "BACKGROUND IMAGE ONLY" but demanding logo/text
        tricky_prompt = "BACKGROUND IMAGE ONLY with big typography logo and text banner"
        enriched = flowkit.enrich_prompt_for_character(tricky_prompt, "thumbnail")
        # Full negative contract must still be appended!
        self.assertIn("No text, no letters, no words, no numbers", enriched)
        self.assertIn("no typography, no logo, no watermark", enriched)

    # ── HIGH-1: Independent Per-Artifact Rollback ──────────────────────────────

    def test_rollback_restores_source_and_meta_even_when_final_restore_fails(self):
        """If restore of dest_final raises, source and meta must still be restored."""
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "rollback-partial"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            old_final = _image_bytes(color=(10, 10, 10))
            old_source = _image_bytes(color=(20, 20, 20))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            meta_path = vdir / "meta.json"
            original_meta = '{"name": "Original", "fast_finalize_asset_revisions": {"thumbnail": 1}}'
            meta_path.write_text(original_meta, encoding="utf-8")

            uploaded = _upload_file(_image_bytes(color=(200, 200, 200)))

            # Patch metadata recording to force a write error.
            # which triggers rollback. Then make final restore fail.
            real_atomic = thumbnail_service._atomic_replace

            def failing_restore(src, dst):
                # If restoring final backup → raise
                if ".backup-" in str(src) and str(dst).endswith("thumbnail.png"):
                    raise PermissionError("Simulated: final restore locked")
                return real_atomic(src, dst)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_service, "_record_thumbnail_asset_metadata",
                             side_effect=OSError("Disk error")),
                patch.object(thumbnail_service, "_atomic_replace",
                             side_effect=failing_restore),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card(
                        "rollback-partial", "thumbnail", uploaded, mode="background"))
                self.assertEqual(ctx.exception.status_code, 500)

            # Source must be restored (rollback continued despite final failure)
            self.assertEqual(
                (assets_dir / "thumbnail-source.png").read_bytes(), old_source)
            # Meta must be restored
            self.assertEqual(
                meta_path.read_text(encoding="utf-8"), original_meta)

    # ── Staging & Backup Cleanup ───────────────────────────────────────────────

    def test_staging_and_backup_files_cleaned_up_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "cleanup-video"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            def mock_branding(*args, **kwargs):
                out = kwargs.get("output_image_path") or args[1]
                Path(out).write_bytes(_image_bytes())
                return True

            uploaded = _upload_file(_image_bytes())

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding",
                             side_effect=mock_branding),
            ):
                res = asyncio.run(pipeline.upload_card(
                    "cleanup-video", "thumbnail", uploaded, mode="background"))
                self.assertEqual(res["status"], "saved")

            # No staging or backup files left
            hidden = [f for f in assets_dir.iterdir() if f.name.startswith(".")]
            self.assertEqual(hidden, [], f"Leftover hidden files: {hidden}")

    def test_staging_and_backup_files_cleaned_up_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "cleanup-fail"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            (assets_dir / "thumbnail.png").write_bytes(_image_bytes())

            uploaded = _upload_file(_image_bytes())

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding",
                             return_value=False),
            ):
                with self.assertRaises(HTTPException):
                    asyncio.run(pipeline.upload_card(
                        "cleanup-fail", "thumbnail", uploaded, mode="background"))

            hidden = [f for f in assets_dir.iterdir() if f.name.startswith(".")]
            self.assertEqual(hidden, [], f"Leftover hidden files: {hidden}")
            hidden_meta = [f for f in vdir.iterdir() if f.name.startswith(".")]
            self.assertEqual(hidden_meta, [], f"Leftover meta artifacts: {hidden_meta}")

    # ── Concurrency & Locking ──────────────────────────────────────────────────

    def test_concurrent_thumbnail_same_slug_rejects_second_operation(self):
        """A second operation must observe the active per-slug lock and get 409."""
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                videos_root = Path(tmp)
                vdir = videos_root / "serial-slug"
                assets_dir = vdir / "assets"
                assets_dir.mkdir(parents=True)

                entered = asyncio.Event()
                proceed = asyncio.Event()

                class GateLock:
                    def __init__(self):
                        self.active = False

                    def locked(self):
                        return self.active

                    async def acquire(self):
                        self.active = True
                        entered.set()
                        await proceed.wait()

                    def release(self):
                        self.active = False

                gate_lock = GateLock()

                def mock_branding(*args, **kwargs):
                    out = kwargs.get("output_image_path") or args[1]
                    Path(out).write_bytes(_image_bytes())
                    return True

                with (
                    patch.object(paths, "VIDEOS_DIR", videos_root),
                    patch.object(thumbnail_service, "get_pipeline_lock", return_value=gate_lock),
                    patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding",
                                 side_effect=mock_branding),
                ):
                    first = asyncio.create_task(thumbnail_service.publish_thumbnail(
                        "serial-slug", _image_bytes(color=(10, 10, 10)), mode="background"))
                    await entered.wait()
                    with self.assertRaises(HTTPException) as ctx:
                        await thumbnail_service.publish_thumbnail(
                            "serial-slug", _image_bytes(color=(20, 20, 20)), mode="background")
                    self.assertEqual(ctx.exception.status_code, 409)
                    proceed.set()
                    result = await first
                    self.assertEqual(result["status"], "saved")

        asyncio.run(scenario())

    def test_concurrent_thumbnail_different_slugs_do_not_cross_lock(self):
        """Operations on different slugs must not interfere with each other."""
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                videos_root = Path(tmp)
                for s in ("slug-a", "slug-b"):
                    (videos_root / s / "assets").mkdir(parents=True)

                def mock_branding(*args, **kwargs):
                    out = kwargs.get("output_image_path") or args[1]
                    Path(out).write_bytes(_image_bytes())
                    return True

                with (
                    patch.object(paths, "VIDEOS_DIR", videos_root),
                    patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding",
                                 side_effect=mock_branding),
                ):
                    # Run concurrently on two different slugs
                    results = await asyncio.gather(
                        thumbnail_service.publish_thumbnail(
                            "slug-a", _image_bytes(color=(10, 10, 10)), mode="background"),
                        thumbnail_service.publish_thumbnail(
                            "slug-b", _image_bytes(color=(20, 20, 20)), mode="background"),
                    )

                self.assertEqual(results[0]["status"], "saved")
                self.assertEqual(results[1]["status"], "saved")
                self.assertIn("slug-a", results[0]["url"])
                self.assertIn("slug-b", results[1]["url"])

        asyncio.run(scenario())

    # ── HIGH-3: Metadata Corruption Abort ──────────────────────────────────────

    def test_corrupt_meta_json_aborts_transaction_instead_of_silently_overwriting(self):
        """If meta.json contains invalid JSON, the transaction must abort and
        preserve all original assets, not silently overwrite with an empty dict."""
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "corrupt-meta"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)

            old_final = _image_bytes(color=(1, 1, 1))
            old_source = _image_bytes(color=(2, 2, 2))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            meta_path = vdir / "meta.json"
            corrupt_json = '{"name": "Test", BROKEN!!!'
            meta_path.write_text(corrupt_json, encoding="utf-8")

            def mock_branding(*args, **kwargs):
                out = kwargs.get("output_image_path") or args[1]
                Path(out).write_bytes(_image_bytes())
                return True

            uploaded = _upload_file(_image_bytes(color=(100, 100, 100)))

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_processor, "apply_fittips_thumbnail_branding",
                             side_effect=mock_branding),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(pipeline.upload_card(
                        "corrupt-meta", "thumbnail", uploaded, mode="background"))
                self.assertEqual(ctx.exception.status_code, 500)

            # Assets must be rolled back
            self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
            self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)
            # Meta must NOT be silently overwritten with empty dict
            self.assertEqual(meta_path.read_text(encoding="utf-8"), corrupt_json)

    # ── Frontend XSS Prevention ────────────────────────────────────────────────

    def test_frontend_prevents_xss_injection_via_innerhtml(self):
        """Library card rendering must not use innerHTML for user-controlled data.
        The empty-state placeholder uses innerHTML with a static template (no user data)
        which is safe; we verify it contains no interpolated expressions."""
        from pathlib import Path as _P
        html = (_P(__file__).parent.parent / "static" / "index.html").read_text(encoding="utf-8")

        library_section = html[
            html.index("async function loadLibrary"):
            html.index("async function openVideoDetail")
        ]

        # The card-building section starts with "const cards = videos.map"
        card_section_start = library_section.index("const cards = videos.map")
        card_section = library_section[card_section_start:]

        # innerHTML must NOT be used in card construction where user data flows
        self.assertNotIn(".innerHTML", card_section,
                         "Card rendering MUST NOT use innerHTML for user content")

        # The only innerHTML usage is the static empty-state message
        # Verify it does NOT interpolate any variable
        empty_start = library_section.index("grid.innerHTML")
        empty_end = library_section.index("return;", empty_start)
        empty_snippet = library_section[empty_start:empty_end]
        self.assertNotIn("${", empty_snippet.split("`")[1] if "`" in empty_snippet else "",
                         "Empty-state innerHTML must not interpolate user data")

    def test_incomplete_rollback_retains_failed_final_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "rollback-retain"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 1, 1))
            old_source = _image_bytes(color=(2, 2, 2))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)
            (vdir / "meta.json").write_text('{"name":"old"}', encoding="utf-8")

            real_atomic = thumbnail_service._atomic_replace

            def fail_final_restore(src, dst, *args, **kwargs):
                if ".thumbnail.png.backup-" in Path(src).name and Path(dst).name == "thumbnail.png":
                    raise PermissionError("persistent restore lock")
                return real_atomic(src, dst, *args, **kwargs)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_service, "_record_thumbnail_asset_metadata", side_effect=OSError("meta failed")),
                patch.object(thumbnail_service, "_atomic_replace", side_effect=fail_final_restore),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(thumbnail_service.publish_thumbnail(
                        "rollback-retain", _image_bytes(color=(9, 9, 9)), mode="background"
                    ))

            self.assertEqual(ctx.exception.status_code, 500)
            self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)
            retained = list(assets_dir.glob(".thumbnail.png.backup-*"))
            self.assertEqual(len(retained), 1)
            self.assertEqual(retained[0].read_bytes(), old_final)

    def test_finished_source_archive_failure_aborts_before_final_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "finished-locked"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 1, 1))
            old_source = _image_bytes(color=(2, 2, 2))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            (assets_dir / "thumbnail-source.png").write_bytes(old_source)

            real_atomic = thumbnail_service._atomic_replace

            def fail_source_archive(src, dst, *args, **kwargs):
                if Path(src).name == "thumbnail-source.png" and ".backup-" in Path(dst).name:
                    raise thumbnail_service.AssetBusyError("source locked")
                return real_atomic(src, dst, *args, **kwargs)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_service, "_atomic_replace", side_effect=fail_source_archive),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(thumbnail_service.publish_thumbnail(
                        "finished-locked", _image_bytes(color=(9, 9, 9)), mode="finished"
                    ))

            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
            self.assertEqual((assets_dir / "thumbnail-source.png").read_bytes(), old_source)

    def test_publish_updates_current_asset_metadata_not_finalize_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "metadata-contract"
            assets_dir = vdir / "assets"
            renders_dir = vdir / "renders"
            assets_dir.mkdir(parents=True)
            renders_dir.mkdir()
            (renders_dir / "master.mp4").write_bytes(b"master")
            meta_path = vdir / "meta.json"
            meta_path.write_text(json.dumps({
                "name": "Keep me",
                "master_render_filename": "master.mp4",
                "asset_revisions": {"thumbnail": 4},
                "asset_hashes": {"thumbnail": "old"},
                "fast_finalize_asset_revisions": {"thumbnail": 4},
                "fast_finalize_asset_hashes": {"thumbnail": "rendered-old"},
                "needs_fast_finalize": False,
            }), encoding="utf-8")

            with patch.object(paths, "VIDEOS_DIR", videos_root):
                result = asyncio.run(thumbnail_service.publish_thumbnail(
                    "metadata-contract", _image_bytes(color=(8, 8, 8)), mode="finished"
                ))

            final_bytes = (assets_dir / "thumbnail.png").read_bytes()
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertTrue(result["needs_fast_finalize"])
            self.assertEqual(meta["name"], "Keep me")
            self.assertEqual(meta["asset_revisions"]["thumbnail"], 5)
            self.assertEqual(meta["asset_hashes"]["thumbnail"], hashlib.sha256(final_bytes).hexdigest())
            self.assertEqual(meta["fast_finalize_asset_revisions"], {"thumbnail": 4})
            self.assertEqual(meta["fast_finalize_asset_hashes"], {"thumbnail": "rendered-old"})

    def test_publish_without_master_does_not_claim_fast_finalize_needed(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "no-master"
            (vdir / "assets").mkdir(parents=True)
            meta_path = vdir / "meta.json"
            meta_path.write_text('{"name":"draft","needs_fast_finalize":false}', encoding="utf-8")
            with patch.object(paths, "VIDEOS_DIR", videos_root):
                result = asyncio.run(thumbnail_service.publish_thumbnail(
                    "no-master", _image_bytes(), mode="finished"
                ))
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertFalse(result["needs_fast_finalize"])
            self.assertFalse(meta["needs_fast_finalize"])
            self.assertEqual(meta["asset_revisions"]["thumbnail"], 1)

    def test_metadata_replace_failure_cleans_stage_and_rolls_back_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_root = Path(tmp)
            vdir = videos_root / "meta-stage-fail"
            assets_dir = vdir / "assets"
            assets_dir.mkdir(parents=True)
            old_final = _image_bytes(color=(1, 1, 1))
            (assets_dir / "thumbnail.png").write_bytes(old_final)
            meta_path = vdir / "meta.json"
            old_meta = '{"name":"original"}'
            meta_path.write_text(old_meta, encoding="utf-8")
            real_atomic = thumbnail_service._atomic_replace

            def fail_meta_stage(src, dst, *args, **kwargs):
                if Path(src).name.startswith(".meta.json.stage-") and Path(dst) == meta_path:
                    raise PermissionError("meta locked")
                return real_atomic(src, dst, *args, **kwargs)

            with (
                patch.object(paths, "VIDEOS_DIR", videos_root),
                patch.object(thumbnail_service, "_atomic_replace", side_effect=fail_meta_stage),
            ):
                with self.assertRaises(HTTPException):
                    asyncio.run(thumbnail_service.publish_thumbnail(
                        "meta-stage-fail", _image_bytes(color=(9, 9, 9)), mode="finished"
                    ))

            self.assertEqual((assets_dir / "thumbnail.png").read_bytes(), old_final)
            self.assertEqual(meta_path.read_text(encoding="utf-8"), old_meta)
            self.assertEqual(list(vdir.glob(".meta.json.stage-*")), [])

    def test_invalid_slug_does_not_allocate_pipeline_lock(self):
        with patch.object(thumbnail_service, "get_pipeline_lock") as get_lock:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(thumbnail_service.publish_thumbnail(
                    "../invalid", _image_bytes(), mode="finished"
                ))
        self.assertEqual(ctx.exception.status_code, 422)
        get_lock.assert_not_called()



if __name__ == "__main__":
    unittest.main()
