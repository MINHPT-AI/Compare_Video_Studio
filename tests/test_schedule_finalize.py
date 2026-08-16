"""Scheduling guards for locally stale and already-uploaded Facebook media."""
import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from api import schedule


class ScheduleFinalizeTests(unittest.TestCase):
    def _request(self):
        return schedule.ActivateReq(
            source_mode="manual",
            video_slugs=["demo"],
            fanpage_ids=["fp"],
            distribution_mode="same_video",
            post_method="immediate",
            time_slots=[],
        )

    def test_activation_rechecks_stale_flag_immediately_before_upload(self):
        video = {
            "slug": "demo", "topic_a": "A", "topic_b": "B", "posted_fanpages": []
        }
        written = []
        with tempfile.TemporaryDirectory() as tmp:
            render = Path(tmp) / "full.mp4"
            render.write_bytes(b"video")
            with (
                patch.object(schedule, "read_fanpages", return_value=[{
                    "id": "fp", "page_id": "page", "ten_hien_thi": "Page"
                }]),
                patch.object(schedule, "get_decrypted_token", return_value="token"),
                patch.object(schedule, "_build_video_pool", return_value=[video]),
                patch.object(schedule, "_resolve_occurrences", return_value=[datetime.now(timezone.utc)]),
                patch.object(schedule, "read_schedule", return_value=[]),
                patch.object(schedule, "write_schedule", side_effect=lambda rows: written.extend(rows)),
                patch.object(schedule, "_latest_render", return_value=render),
                patch.object(schedule, "_load_video_meta", side_effect=[
                    {"hook_text": "Hook", "cta_text": "CTA", "needs_fast_finalize": False},
                    {"hook_text": "Hook", "cta_text": "CTA", "needs_fast_finalize": True},
                ]),
                patch.object(schedule, "upload_video", new=AsyncMock()) as upload,
            ):
                result = asyncio.run(schedule.activate_schedule(self._request()))

        upload.assert_not_awaited()
        self.assertEqual(1, result["failed"])
        self.assertIn("MP4", result["failures"][0]["reason"])
        self.assertEqual("failed", written[0]["trang_thai"])

    def test_scheduled_rows_disclose_that_facebook_media_is_already_locked(self):
        row = {
            "id": "row", "trang_thai": "scheduled", "facebook_post_id": "fb-video",
            "thoi_gian_du_kien": "2026-08-20T12:00:00+00:00",
        }
        with patch.object(schedule, "read_schedule", return_value=[row]):
            result = schedule.list_schedule()

        self.assertTrue(result[0]["media_locked_on_facebook"])
        self.assertIn("Facebook", result[0]["media_version_notice"])

    def test_facebook_upload_holds_shared_project_lock(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                render = Path(tmp) / "full.mp4"
                render.write_bytes(b"video")
                lock = asyncio.Lock()

                async def assert_locked(**kwargs):
                    self.assertTrue(lock.locked())
                    return {"video_id": "fb"}

                with (
                    patch.object(schedule, "get_pipeline_lock", return_value=lock),
                    patch.object(schedule, "_latest_render", return_value=render),
                    patch.object(schedule, "_load_video_meta", return_value={"needs_fast_finalize": False}),
                    patch.object(schedule, "upload_video", side_effect=assert_locked),
                ):
                    result, selected = await schedule._upload_current_render(
                        video_slug="demo", page_id="page", access_token="token",
                        caption="caption", published=True, scheduled_unix=None,
                    )
                self.assertEqual("fb", result["video_id"])
                self.assertEqual(render, selected)
                self.assertFalse(lock.locked())

        asyncio.run(scenario())

    def test_mark_posted_runs_under_lock_and_preserves_render_metadata(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "demo"
                renders = project / "renders"
                renders.mkdir(parents=True)
                render = renders / "full-v2.mp4"
                render.write_bytes(b"video")
                meta_file = project / "meta.json"
                meta_file.write_text(
                    '{"latest_render_filename":"full-v2.mp4",'
                    '"master_render_filename":"full-v2.mp4",'
                    '"asset_revision":"thumb-v3","posted_fanpages":[]}',
                    encoding="utf-8",
                )
                lock = asyncio.Lock()
                original_mark = schedule._mark_posted

                def checked_mark(slug, fanpage_id):
                    self.assertTrue(lock.locked())
                    original_mark(slug, fanpage_id)

                with (
                    patch.object(schedule, "VIDEOS_DIR", root),
                    patch.object(schedule, "get_pipeline_lock", return_value=lock),
                    patch.object(schedule, "upload_video", new=AsyncMock(return_value={"video_id": "fb"})),
                    patch.object(schedule, "_mark_posted", side_effect=checked_mark),
                ):
                    await schedule._upload_current_render(
                        video_slug="demo", page_id="page", access_token="token",
                        caption="caption", published=True, scheduled_unix=None,
                        mark_posted_fanpage_id="fp",
                    )

                saved = json.loads(meta_file.read_text(encoding="utf-8"))
                self.assertEqual("full-v2.mp4", saved["latest_render_filename"])
                self.assertEqual("full-v2.mp4", saved["master_render_filename"])
                self.assertEqual("thumb-v3", saved["asset_revision"])
                self.assertEqual(["fp"], saved["posted_fanpages"])

        asyncio.run(scenario())

    def test_editing_remote_schedule_time_discloses_media_is_not_reuploaded(self):
        row = {
            "id": "row", "trang_thai": "scheduled", "facebook_post_id": "fb-video",
            "fanpage_id": "fp", "thoi_gian_du_kien": "2026-08-20T12:00:00+00:00",
        }
        future = datetime.now(timezone.utc) + timedelta(days=2)
        with (
            patch.object(schedule, "read_schedule", return_value=[row]),
            patch.object(schedule, "write_schedule"),
            patch.object(schedule, "read_fanpages", return_value=[{"id": "fp"}]),
            patch.object(schedule, "get_decrypted_token", return_value="token"),
            patch.object(schedule, "update_scheduled_time", new=AsyncMock()),
        ):
            result = asyncio.run(schedule.edit_schedule_time(
                "row", schedule.EditTimeIn(thoi_gian_du_kien=future.isoformat())
            ))

        self.assertTrue(result["media_locked_on_facebook"])
        self.assertIn("không tải lại", result["media_version_notice"])


if __name__ == "__main__":
    unittest.main()
