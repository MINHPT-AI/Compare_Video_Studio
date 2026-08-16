import unittest
from unittest.mock import AsyncMock, patch, MagicMock
from fastapi.testclient import TestClient

from server import app

class TestFlowkitDownloadApi(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    @patch("api.flowkit.httpx.AsyncClient")
    def test_download_images_optional_video_id(self, mock_async_client_cls):
        mock_client = AsyncMock()
        mock_async_client_cls.return_value.__aenter__.return_value = mock_client

        # Mock GET /projects
        resp_projects = MagicMock()
        resp_projects.status_code = 200
        resp_projects.json.return_value = [{"id": "proj-123", "name": "demo"}]

        # Mock GET /videos?project_id=proj-123
        resp_videos = MagicMock()
        resp_videos.status_code = 200
        resp_videos.json.return_value = [{"id": "vid-456"}]

        # Mock GET /scenes?video_id=vid-456
        resp_scenes = MagicMock()
        resp_scenes.status_code = 200
        resp_scenes.raise_for_status = MagicMock()
        resp_scenes.json.return_value = [
            {"id": "sc-1", "project_id": "proj-123", "vertical_image_url": "http://test/img1.png"},
            {"id": "sc-2", "project_id": "proj-123", "vertical_image_url": "http://test/img2.png"},
            {"id": "sc-3", "project_id": "proj-123", "vertical_image_url": "http://test/img3.png"},
            {"id": "sc-4", "project_id": "proj-123", "vertical_image_url": "http://test/img4.png"}
        ]

        # Mock GET /requests
        resp_reqs = MagicMock()
        resp_reqs.status_code = 200
        resp_reqs.json.return_value = []

        # Mock image download with valid PNG
        from io import BytesIO
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (1080, 1920), (30, 60, 90)).save(buf, format="PNG")
        valid_png = buf.getvalue()

        resp_img = MagicMock()
        resp_img.status_code = 200
        resp_img.content = valid_png

        mock_client.get.side_effect = [resp_projects, resp_videos, resp_scenes, resp_reqs, resp_img, resp_img, resp_img, resp_img]

        res = self.client.post("/api/flowkit/download-images", json={"video_slug": "demo"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "success")
        self.assertEqual(res.json()["downloaded"], 4)

if __name__ == "__main__":
    unittest.main()
