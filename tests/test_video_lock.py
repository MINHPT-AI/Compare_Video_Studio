"""Regression tests for shared project locking on destructive operations."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api import pipeline, videos


class VideoLockTests(unittest.TestCase):
    def test_delete_returns_conflict_while_project_is_busy(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project = root / "demo"
                project.mkdir()
                lock = asyncio.Lock()
                await lock.acquire()
                try:
                    with (
                        patch.object(videos, "VIDEOS_DIR", root),
                        patch.object(videos, "resolve_video_path", lambda slug, videos_root=None: project),
                        patch.object(pipeline, "_PIPELINE_LOCKS", {"demo": lock}),
                    ):
                        with self.assertRaises(videos.HTTPException) as raised:
                            await videos.delete_video("demo")
                        self.assertEqual(409, raised.exception.status_code)
                        self.assertTrue(project.exists())
                finally:
                    lock.release()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
