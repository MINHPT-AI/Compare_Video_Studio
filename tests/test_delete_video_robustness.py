"""Regression tests for logical deletion and Facebook schedule safety."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from api import batch, paths, video_deletion, videos


def _response_json(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


class DeleteVideoRobustnessTests(unittest.TestCase):
    def test_delete_video_physically_removes_unlocked_project(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "test-video"
                project.mkdir()
                (project / "meta.json").write_text("{}", encoding="utf-8")
                with patch.object(videos, "VIDEOS_DIR", root):
                    response = await videos.delete_video("test-video")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(_response_json(response)["status"], "deleted")
                self.assertFalse(project.exists())

        asyncio.run(scenario())

    def test_locked_project_is_logically_deleted_and_returns_202(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "locked-video"
                project.mkdir()
                locked = PermissionError("locked")
                locked.winerror = 32
                with (
                    patch.object(videos, "VIDEOS_DIR", root),
                    patch.object(video_deletion, "_move_to_trash", side_effect=locked),
                    patch.object(video_deletion, "sync_safe_rmtree", side_effect=video_deletion.VideoDeleteBusyError("locked")),
                ):
                    response = await videos.delete_video("locked-video")

                self.assertEqual(response.status_code, 202)
                self.assertEqual(_response_json(response)["status"], "deletion_pending")
                self.assertTrue(video_deletion.is_delete_pending(project))
                with patch.object(videos, "VIDEOS_DIR", root):
                    self.assertEqual(videos.list_video_library()["items"], [])
                    with self.assertRaises(HTTPException) as raised:
                        videos.get_video("locked-video")
                self.assertEqual(raised.exception.status_code, 404)

        asyncio.run(scenario())

    def test_reaper_resumes_tombstoned_project_after_lock_closes(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "pending-video"
                project.mkdir()
                video_deletion._write_delete_marker(project, "pending-video")
                await video_deletion.sweep_pending_video_deletions(root)
                self.assertFalse(project.exists())
                trash = root / video_deletion.TRASH_DIR_NAME
                self.assertFalse(trash.exists() and any(trash.iterdir()))

        asyncio.run(scenario())

    def test_reaper_never_deletes_unowned_trash_or_invalid_marker(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manual = root / video_deletion.TRASH_DIR_NAME / "manual-backup"
                manual.mkdir(parents=True)
                (manual / "keep.txt").write_text("keep", encoding="utf-8")
                video_deletion._write_delete_marker(manual, "manual")
                invalid = root / "invalid-marker"
                invalid.mkdir()
                (invalid / paths.VIDEO_DELETE_MARKER).write_text("{}", encoding="utf-8")

                await video_deletion.sweep_pending_video_deletions(root)

                self.assertTrue((manual / "keep.txt").is_file())
                self.assertTrue(invalid.is_dir())

        asyncio.run(scenario())

    def test_marker_commit_failure_returns_clean_500_and_keeps_project_visible(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "marker-error"
                project.mkdir()
                with (
                    patch.object(videos, "VIDEOS_DIR", root),
                    patch.object(videos, "request_video_deletion", side_effect=OSError("private disk path")),
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await videos.delete_video("marker-error")
                self.assertEqual(raised.exception.status_code, 500)
                self.assertNotIn("private disk path", raised.exception.detail)
                self.assertTrue(project.exists())
                self.assertFalse(video_deletion.is_delete_pending(project))

        asyncio.run(scenario())

    def test_active_facebook_schedule_blocks_before_tombstone(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "scheduled-video"
                project.mkdir()
                schedule_file = root / "schedule.json"
                schedule_file.write_text(json.dumps([{
                    "video_slug": "scheduled-video", "facebook_post_id": "fb-id", "trang_thai": "scheduled",
                }]), encoding="utf-8")
                with patch.object(videos, "VIDEOS_DIR", root), patch.object(videos, "SCHEDULE_FILE", schedule_file):
                    with self.assertRaises(HTTPException) as raised:
                        await videos.delete_video("scheduled-video")
                self.assertEqual(raised.exception.status_code, 409)
                self.assertFalse(video_deletion.is_delete_pending(project))

        asyncio.run(scenario())

    def test_corrupt_schedule_fails_closed_before_tombstone(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "protected-video"
                project.mkdir()
                schedule_file = root / "schedule.json"
                schedule_file.write_text("{bad-json", encoding="utf-8")
                with patch.object(videos, "VIDEOS_DIR", root), patch.object(videos, "SCHEDULE_FILE", schedule_file):
                    with self.assertRaises(HTTPException) as raised:
                        await videos.delete_video("protected-video")
                self.assertEqual(raised.exception.status_code, 500)
                self.assertTrue(project.exists())
                self.assertFalse(video_deletion.is_delete_pending(project))

        asyncio.run(scenario())

    def test_posted_row_does_not_block_local_delete(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "posted-video").mkdir()
                schedule_file = root / "schedule.json"
                schedule_file.write_text(json.dumps([{
                    "video_slug": "posted-video", "facebook_post_id": "fb-id", "trang_thai": "posted",
                }]), encoding="utf-8")
                with patch.object(videos, "VIDEOS_DIR", root), patch.object(videos, "SCHEDULE_FILE", schedule_file):
                    response = await videos.delete_video("posted-video")
                self.assertEqual(response.status_code, 200)

        asyncio.run(scenario())

    def test_delete_waits_for_schedule_transaction(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "serialized-video").mkdir()
                schedule_file = root / "schedule.json"
                schedule_file.write_text("[]", encoding="utf-8")
                lock = paths.get_schedule_lock()
                await lock.acquire()
                try:
                    with patch.object(videos, "VIDEOS_DIR", root), patch.object(videos, "SCHEDULE_FILE", schedule_file):
                        task = asyncio.create_task(videos.delete_video("serialized-video"))
                        await asyncio.sleep(0)
                        self.assertFalse(task.done())
                finally:
                    lock.release()
                self.assertEqual((await task).status_code, 200)

        asyncio.run(scenario())

    def test_rmtree_callback_failure_is_propagated(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "callback-failure"
            project.mkdir()

            def fake_rmtree(path, onerror=None):
                first_error = PermissionError("access denied")
                first_error.winerror = 5

                def still_locked(_path):
                    error = PermissionError("still locked")
                    error.winerror = 32
                    raise error

                onerror(still_locked, str(path), (PermissionError, first_error, None))

            with patch.object(video_deletion.shutil, "rmtree", side_effect=fake_rmtree):
                with self.assertRaises(video_deletion.VideoDeleteBusyError):
                    video_deletion.sync_safe_rmtree(project, retries=1, base_delay=0)
            self.assertTrue(project.exists())

    def test_batch_write_guard_rejects_tombstoned_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "batch-video"
            project.mkdir()
            video_deletion._write_delete_marker(project, "batch-video")
            with patch.object(batch, "VIDEOS_DIR", root):
                with self.assertRaises(HTTPException) as raised:
                    batch._live_batch_project("batch-video")
            self.assertEqual(raised.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
