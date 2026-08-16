"""Focused tests for the two-stage Batch image review contract."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from PIL import Image

from api import batch


def _write_image(path: Path, color=(20, 80, 120)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 48), color).save(path, format="PNG")


def _record(status="Draft") -> dict:
    return {
        "id": "review_item",
        "status": status,
        "revision": 1,
        "content_hash": "content-v1",
        "channel": "nutrition",
        "topic_a": "Topic A",
        "topic_b": "Topic B",
        "title_a": "A",
        "title_b": "B",
        "ghost_word": "VS",
        "hook_text": "Hook",
        "cta_text": "CTA",
        "thumbnail_prompt": "thumb",
        "cta_prompt": "cta",
        "left_prompt": "left",
        "right_prompt": "right",
        "lines": [
            {"id": i, "role": "content", "text": f"Line {i}", "image_prompt": f"scene {i}"}
            for i in range(1, 13)
        ],
    }


def _project(record: dict, status="Awaiting_Image_Review", approved=None) -> dict:
    return {
        "id": "project-1", "content_id": record["id"],
        "video_slug": batch._record_video_slug(record), "status": status,
        "prepared_revision": record.get("revision"),
        "prepared_content_hash": record.get("content_hash"),
        "prepared_lines_hash": batch._json_hash(record["lines"]),
        "approved_asset_hashes": approved or {},
    }


def _write_project(vdir: Path, record: dict, *, complete=True) -> None:
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "meta.json").write_text(json.dumps({
        "id": vdir.name, "content_id": record["id"],
        "topic_a": record["topic_a"], "topic_b": record["topic_b"],
        "prepared_content_revision": record.get("revision"),
        "prepared_content_hash": record.get("content_hash"),
        "prepared_lines_hash": batch._json_hash(record["lines"]),
    }), encoding="utf-8")
    (vdir / "lines.json").write_text(json.dumps(record["lines"]), encoding="utf-8")
    names = [
        "thumbnail.png", "cta.png", "card-left.png", "card-right.png",
        *(f"scene-{i}.png" for i in range(1, 13)),
    ]
    if not complete:
        names.remove("scene-12.png")
    for name in names:
        _write_image(vdir / "assets" / name)


class _FakeWebSocket:
    def __init__(self, config):
        self.config = config
        self.events = []
        self.closed = False

    async def accept(self):
        return None

    async def receive_json(self):
        return self.config

    async def send_json(self, payload):
        self.events.append(payload)

    async def close(self, *args, **kwargs):
        self.closed = True


class BatchReviewTests(unittest.TestCase):
    def setUp(self):
        from api.pipeline import _PIPELINE_LOCKS
        _PIPELINE_LOCKS.clear()

    def test_approve_requires_valid_project_thumbnail_and_cta(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos = Path(tmp) / "videos"
            record = _record("Awaiting_Image_Review")
            slug = batch._record_video_slug(record)
            vdir = videos / slug
            vdir.mkdir(parents=True)
            project = _project(record)
            (vdir / "meta.json").write_text(json.dumps({
                "content_id": record["id"],
                "prepared_content_revision": 1,
                "prepared_content_hash": "content-v1",
                "prepared_lines_hash": batch._json_hash(record["lines"]),
            }), encoding="utf-8")
            (vdir / "lines.json").write_text(
                json.dumps(record["lines"]), encoding="utf-8"
            )
            _write_image(vdir / "assets" / "thumbnail.png")

            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value=project),
                patch.object(batch, "_approve_video_project") as approve,
            ):
                with self.assertRaises(HTTPException) as raised:
                    asyncio.run(batch.approve_batch_images(record["id"]))

            self.assertEqual(422, raised.exception.status_code)
            approve.assert_not_called()

            for name in (
                "cta.png", "card-left.png", "card-right.png",
                *(f"scene-{i}.png" for i in range(1, 13)),
            ):
                _write_image(vdir / "assets" / name, (120, 40, 20))
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value=project),
                patch.object(batch, "_approve_video_project") as approve,
            ):
                result = asyncio.run(batch.approve_batch_images(record["id"]))

            self.assertEqual("Ready_To_Render", result["status"])
            approve.assert_called_once()
            self.assertEqual(record["id"], approve.call_args.args[0])
            self.assertEqual(16, len(approve.call_args.args[1]))

    def test_prepare_images_stops_before_expensive_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            videos.mkdir()
            record = _record()
            slug = batch._record_video_slug(record)
            assets = videos / slug / "assets"
            for name in (
                "thumbnail.png", "cta.png", "card-left.png", "card-right.png",
                *(f"scene-{i}.png" for i in range(1, 13)),
            ):
                _write_image(assets / name)

            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "prepare_images"})
            projects = []
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "TEMPLATES_DIR", root / "templates"),
                patch.object(batch, "MUSIC_DIR", root / "music"),
                patch.object(batch, "_load_batch_rows", return_value=[record]),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value={}),
                patch.object(batch, "_save_prepared_project", side_effect=lambda *args: projects.append(args)),
                patch.object(batch, "_run_proc", new=AsyncMock()) as run_proc,
            ):
                asyncio.run(batch.batch_ws(ws))

            run_proc.assert_not_awaited()
            self.assertEqual(record["id"], projects[0][0])
            review = [event for event in ws.events if event.get("type") == "batch_review_ready"]
            self.assertEqual(1, len(review))
            self.assertEqual("Awaiting_Image_Review", review[0]["status"])
            self.assertTrue((videos / slug / "meta.json").is_file())
            self.assertTrue((videos / slug / "lines.json").is_file())

    def test_render_ready_rejects_unapproved_content(self):
        record = _record("Awaiting_Image_Review")
        ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "render_ready"})
        with (
            patch.object(batch, "_load_batch_rows", return_value=[record]),
            patch.object(batch, "_get_content_record", return_value=record),
            patch.object(batch, "_get_video_project", return_value=_project(record)),
            patch.object(batch, "_run_proc", new=AsyncMock()) as run_proc,
        ):
            asyncio.run(batch.batch_ws(ws))
        run_proc.assert_not_awaited()
        skipped = [event for event in ws.events if event.get("type") == "batch_skip"]
        self.assertEqual(1, len(skipped))
        self.assertIn("Ready_To_Render", skipped[0]["msg"])

    def test_prepare_does_not_publish_review_status_with_invalid_scene(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            videos.mkdir()
            record = _record()
            slug = batch._record_video_slug(record)
            assets = videos / slug / "assets"
            for name in ("thumbnail.png", "cta.png", "card-left.png", "card-right.png"):
                _write_image(assets / name)
            for i in range(1, 12):
                _write_image(assets / f"scene-{i}.png")
            (assets / "scene-12.png").write_bytes(b"not an image")
            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "prepare_images"})
            projects = []
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "TEMPLATES_DIR", root / "templates"),
                patch.object(batch, "MUSIC_DIR", root / "music"),
                patch.object(batch, "_load_batch_rows", return_value=[record]),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value={}),
                patch.object(batch, "_save_prepared_project", side_effect=lambda *args: projects.append(args)),
                patch.object(batch, "_run_proc", new=AsyncMock()),
            ):
                asyncio.run(batch.batch_ws(ws))

            self.assertEqual([], projects)
            self.assertFalse(any(event.get("type") == "batch_review_ready" for event in ws.events))
            errors = [event for event in ws.events if event.get("type") == "batch_error"]
            self.assertEqual(1, len(errors))
            self.assertIn("scene-12.png", errors[0]["msg"])

    def test_transitional_list_uses_prepared_project_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos = Path(tmp) / "videos"
            record = _record("Awaiting_Image_Review")
            slug = batch._record_video_slug(record)
            _write_project(videos / slug, record)
            listed = {**record, "project_status": "Awaiting_Image_Review", "project_video_slug": slug}
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_load_batch_rows", return_value=[listed]),
            ):
                result = batch.get_csv_rows()
            self.assertEqual(slug, result[0]["video_slug"])
            self.assertTrue(result[0]["images_ready"])
            (videos / slug / "assets" / "scene-12.png").unlink()
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_load_batch_rows", return_value=[listed]),
            ):
                result = batch.get_csv_rows()
            self.assertFalse(result[0]["images_ready"])

    def test_video_slug_is_stable_and_collision_safe(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(batch, "VIDEOS_DIR", Path(tmp)):
            first = _record()
            second = {**_record(), "id": "review_item_2"}
            slug_one = batch._record_video_slug(first)
            self.assertEqual(slug_one, batch._record_video_slug(first))
            self.assertNotEqual(slug_one, batch._record_video_slug(second))
            self.assertLessEqual(len(slug_one), 60)

    def test_prepare_does_not_demote_review_or_ready_project(self):
        for project_status in ("Awaiting_Image_Review", "Ready_To_Render"):
            record = _record("Ready")
            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "prepare_images"})
            with (
                patch.object(batch, "_load_batch_rows", return_value=[record]),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value=_project(record, project_status)),
                patch.object(batch, "_save_prepared_project") as save_project,
                patch.object(batch, "_run_proc", new=AsyncMock()) as run_proc,
            ):
                asyncio.run(batch.batch_ws(ws))
            save_project.assert_not_called()
            run_proc.assert_not_awaited()
            self.assertTrue(any(event.get("type") == "batch_skip" for event in ws.events))

    def test_render_ready_rejects_stale_content_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            videos.mkdir()
            record = _record("Ready")
            slug = batch._record_video_slug(record)
            _write_project(videos / slug, record)
            project = _project(record, "Ready_To_Render")
            stale_record = {**record, "revision": 2, "content_hash": "content-v2"}
            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "render_ready"})
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_load_batch_rows", return_value=[stale_record]),
                patch.object(batch, "_get_content_record", return_value=stale_record),
                patch.object(batch, "_get_video_project", return_value=project),
                patch.object(batch, "_run_proc", new=AsyncMock()) as run_proc,
            ):
                asyncio.run(batch.batch_ws(ws))
            run_proc.assert_not_awaited()
            errors = [event for event in ws.events if event.get("type") == "batch_error"]
            self.assertEqual(1, len(errors))
            self.assertIn("thay đổi sau khi prepare", errors[0]["msg"])

    def test_render_ready_revalidates_deleted_asset_before_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            videos.mkdir()
            record = _record("Ready")
            slug = batch._record_video_slug(record)
            vdir = videos / slug
            _write_project(vdir, record)
            approved = batch._asset_hash_manifest(vdir, record["lines"])
            (vdir / "assets" / "scene-12.png").unlink()
            (vdir / "node_modules").mkdir()
            project = _project(record, "Ready_To_Render", approved)
            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "render_ready"})
            run_proc = AsyncMock(return_value=True)
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "TEMPLATES_DIR", root / "templates"),
                patch.object(batch, "MUSIC_DIR", root / "music"),
                patch.object(batch, "_load_batch_rows", return_value=[record]),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value=project),
                patch.object(batch, "_invalidate_video_project_approval") as invalidate,
                patch.object(batch, "_run_proc", new=run_proc),
                patch("api.pipeline.generate_html", return_value="<html></html>"),
            ):
                asyncio.run(batch.batch_ws(ws))
            commands = [call.args[0] for call in run_proc.await_args_list]
            self.assertNotIn(["npm", "run", "render"], commands)
            errors = [event for event in ws.events if event.get("type") == "batch_error"]
            self.assertEqual(1, len(errors))
            self.assertIn("scene-12.png", errors[0]["msg"])
            invalidate.assert_called_once_with(record["id"])

    def test_render_ready_rejects_valid_thumbnail_changed_after_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            videos.mkdir()
            record = _record("Ready")
            slug = batch._record_video_slug(record)
            vdir = videos / slug
            _write_project(vdir, record)
            approved = batch._asset_hash_manifest(vdir, record["lines"])
            project = _project(record, "Ready_To_Render", approved)
            # Still a valid PNG, but it is not the image that was approved.
            _write_image(vdir / "assets" / "thumbnail.png", (240, 20, 30))
            ws = _FakeWebSocket({"row_ids": [record["id"]], "mode": "render_ready"})
            with (
                patch.object(batch, "VIDEOS_DIR", videos),
                patch.object(batch, "_load_batch_rows", return_value=[record]),
                patch.object(batch, "_get_content_record", return_value=record),
                patch.object(batch, "_get_video_project", return_value=project),
                patch.object(batch, "_invalidate_video_project_approval") as invalidate,
                patch.object(batch, "_run_proc", new=AsyncMock()) as run_proc,
            ):
                asyncio.run(batch.batch_ws(ws))
            run_proc.assert_not_awaited()
            errors = [event for event in ws.events if event.get("type") == "batch_error"]
            self.assertEqual(1, len(errors))
            self.assertIn("thay đổi sau khi duyệt", errors[0]["msg"])
            invalidate.assert_called_once_with(record["id"])


if __name__ == "__main__":
    unittest.main()
