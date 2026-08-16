import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from api import flowkit
from api.paths import VIDEOS_DIR, resolve_video_path, validate_video_slug


ROOT = Path(__file__).resolve().parent.parent


class FlowkitErrorMappingTests(unittest.TestCase):
    def test_connection_error_is_actionable_503(self):
        request = httpx.Request("GET", "http://127.0.0.1:8100/health")
        error = httpx.ConnectError("All connection attempts failed", request=request)

        with patch.object(httpx, "AsyncClient", side_effect=error):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(flowkit.health_check())

        self.assertEqual(503, raised.exception.status_code)
        self.assertIn("Start_App.bat", raised.exception.detail)
        self.assertIn("flowkit-agent.err.log", raised.exception.detail)

    def test_timeout_is_503(self):
        request = httpx.Request("GET", "http://127.0.0.1:8100/api/requests")
        error = httpx.ReadTimeout("timed out", request=request)

        with patch.object(httpx, "AsyncClient", side_effect=error):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(flowkit.get_flowkit_generation_status("video-1"))

        self.assertEqual(503, raised.exception.status_code)

    def test_flowkit_http_status_is_preserved(self):
        request = httpx.Request("POST", "http://127.0.0.1:8100/api/videos")
        response = httpx.Response(422, request=request, text="invalid video")
        error = httpx.HTTPStatusError(
            "bad response", request=request, response=response
        )
        payload = flowkit.FlowkitSingleRequest(
            video_slug="sample",
            scene_type="thumbnail",
            prompt="sample prompt",
        )

        with patch.object(httpx, "AsyncClient", side_effect=error):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(flowkit.generate_single_image(payload))

        self.assertEqual(422, raised.exception.status_code)
        self.assertIn("invalid video", raised.exception.detail)


class FlowkitSlugValidationTests(unittest.TestCase):
    def test_accepts_canonical_ascii_slug(self):
        slug = "ca-phe-sua-da_2026"
        self.assertEqual(slug, validate_video_slug(slug))
        self.assertEqual(
            VIDEOS_DIR.resolve() / slug / "assets",
            resolve_video_path(slug, "assets"),
        )

    def test_rejects_traversal_absolute_and_noncanonical_slugs(self):
        invalid_slugs = (
            "../escape",
            "..",
            "/tmp/escape",
            r"C:\temp\escape",
            "safe/child",
            "Uppercase",
            "cà-phê",
            "-leading-hyphen",
            "",
        )
        for slug in invalid_slugs:
            with self.subTest(slug=slug):
                with self.assertRaises(ValueError):
                    validate_video_slug(slug)

    def test_resolved_path_cannot_escape_videos_root(self):
        with self.assertRaises(ValueError):
            resolve_video_path("safe-video", "..", "..", "outside.txt")

    def test_invalid_slug_is_rejected_before_contacting_flowkit(self):
        payload = flowkit.FlowkitSingleRequest(
            video_slug="../escape",
            scene_type="thumbnail",
            prompt="sample prompt",
        )
        with patch.object(httpx, "AsyncClient") as client:
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(flowkit.generate_single_image(payload))
        self.assertEqual(422, raised.exception.status_code)
        client.assert_not_called()

    def test_scene_type_cannot_escape_assets_directory(self):
        payload = flowkit.DownloadSingleRequest(
            video_slug="safe-video",
            scene_id="scene-id",
            video_id="video-id",
            scene_type="scene-../../outside",
        )
        with patch.object(httpx, "AsyncClient") as client:
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(flowkit.download_single_image(payload))
        self.assertEqual(400, raised.exception.status_code)
        client.assert_not_called()


class LauncherRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher = (ROOT / "Start_App.bat").read_text(encoding="utf-8")

    def test_launcher_starts_flowkit_as_module_from_configurable_root(self):
        self.assertIn("FLOWKIT_HOME", self.launcher)
        self.assertIn(r"D:\Clone Repository\flowkit-main\flowkit-main", self.launcher)
        self.assertIn("-m agent.main", self.launcher)
        self.assertIn('/d "%FLOWKIT_HOME%"', self.launcher)

    def test_launcher_works_from_webapp_or_parent_directory(self):
        self.assertIn('if not exist "%APP_DIR%server.py" set "APP_DIR=%~dp0webapp\\"', self.launcher)
        self.assertIn('cd /d "%APP_DIR%"', self.launcher)

    def test_launcher_guards_against_duplicate_agent_and_writes_logs(self):
        self.assertIn(":flowkit_is_healthy", self.launcher)
        self.assertIn(":flowkit_port_is_open", self.launcher)
        self.assertIn("flowkit-agent.log", self.launcher)
        self.assertIn("flowkit-agent.err.log", self.launcher)

    def test_silent_launcher_targets_colocated_batch_file(self):
        script = (ROOT / "Start_App_Silent.vbs").read_text(encoding="utf-8")
        self.assertIn('BuildPath(appDir, "Start_App.bat")', script)


if __name__ == "__main__":
    unittest.main()
