import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from api import ai, videos


PROMPT_FIELDS = ("thumbnail_prompt", "cta_prompt", "left_prompt", "right_prompt")


class PromptContractTests(unittest.TestCase):
    def test_script_prompt_requests_complete_contract(self):
        prompt = ai.build_script_prompt("A", "B", 8, 30)
        for field in ("hook_text", "cta_text", *PROMPT_FIELDS):
            self.assertIn(f'"{field}"', prompt)

    def test_generate_script_returns_text_and_nested_legacy_prompts(self):
        raw = json.dumps({
            "lines": [{"id": i, "text": f"Line {i}"} for i in range(1, 9)],
            "hook_text": "Hook",
            "cta_text": "CTA",
            "image_prompts": {
                "thumbnail": "thumb", "cta": "end",
                "card_left": "left", "card_right": "right"
            },
        })

        async def fake_call(_prompt, _env):
            return raw

        with patch.object(ai, "call_script_ai", fake_call), patch.object(ai, "read_env", return_value={}):
            result = asyncio.run(ai.generate_script(ai.ScriptReq(topic_a="A", topic_b="B", duration=30)))

        self.assertEqual(result["hook_text"], "Hook")
        self.assertEqual(result["cta_text"], "CTA")
        self.assertEqual([result[key] for key in PROMPT_FIELDS], ["thumb", "end", "left", "right"])

    def test_videos_api_exposes_canonical_prompts_from_legacy_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_dir = root / "demo"
            video_dir.mkdir()
            (video_dir / "meta.json").write_text(json.dumps({
                "image_prompts": {
                    "thumbnail": "thumb", "cta": "end",
                    "card_left": "left", "card_right": "right"
                }
            }), encoding="utf-8")
            with patch.object(videos, "VIDEOS_DIR", root):
                result = videos._video_info("demo", full=True)

        self.assertEqual([result[key] for key in PROMPT_FIELDS], ["thumb", "end", "left", "right"])

    def test_blank_canonical_prompt_falls_back_consistently_across_modules(self):
        data = {
            "left_prompt": "   ",
            "image_prompts": {"left_prompt": "", "left": "legacy left"},
        }
        self.assertEqual(ai._prompt_value(data, "left_prompt"), "legacy left")
        self.assertEqual(videos._prompt_value(data, "left_prompt"), "legacy left")

    def test_videos_api_prefers_exact_meta_latest_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video_dir = root / "demo"
            renders_dir = video_dir / "renders"
            renders_dir.mkdir(parents=True)
            exact = renders_dir / "exact.mp4"
            newer = renders_dir / "newer.mp4"
            exact.write_bytes(b"exact")
            newer.write_bytes(b"newer")
            os.utime(exact, ns=(1_000_000_000, 1_000_000_000))
            os.utime(newer, ns=(2_000_000_000, 2_000_000_000))
            (video_dir / "meta.json").write_text(
                json.dumps({"latest_render_filename": "exact.mp4"}), encoding="utf-8"
            )
            with patch.object(videos, "VIDEOS_DIR", root):
                result = videos._video_info("demo")

        self.assertEqual(result["latest_render"], "/media/videos/demo/renders/exact.mp4")

    def test_videos_api_falls_back_to_mtime_then_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            renders_dir = root / "demo" / "renders"
            renders_dir.mkdir(parents=True)
            for name in ("z-old.mp4", "a-new.mp4", "b-new.mp4"):
                (renders_dir / name).write_bytes(name.encode())
            os.utime(renders_dir / "z-old.mp4", ns=(1_000_000_000, 1_000_000_000))
            os.utime(renders_dir / "a-new.mp4", ns=(2_000_000_000, 2_000_000_000))
            os.utime(renders_dir / "b-new.mp4", ns=(2_000_000_000, 2_000_000_000))
            with patch.object(videos, "VIDEOS_DIR", root):
                result = videos._video_info("demo")

        self.assertEqual(result["latest_render"], "/media/videos/demo/renders/b-new.mp4")

    def test_frontend_uses_complete_contract_and_live_dom_values(self):
        html = Path("static/index.html").read_text(encoding="utf-8")
        for field in PROMPT_FIELDS:
            self.assertIn(f"{field}: getPromptValue('{field}')", html)
        self.assertIn("applyScriptMetadata(res)", html)
        self.assertIn("applyScriptMetadata(parsed)", html)
        self.assertIn("applyScriptMetadata(v)", html)
        self.assertNotIn("S.thumbnail_prompt || document.getElementById('thumbnail_prompt')", html)
        self.assertIn("candidates.find(candidate => candidate != null && String(candidate).trim())", html)

    def test_generate_image_rejects_unsafe_slug_and_side_before_provider(self):
        invalid = (
            ai.ImageReq(topic="x", slug="../../escape", side="scene-1"),
            ai.ImageReq(topic="x", slug="safe-video", side="../../outside"),
        )
        for payload in invalid:
            with self.subTest(slug=payload.slug, side=payload.side):
                with patch.object(ai, "call_image_ai") as provider:
                    with self.assertRaises(HTTPException) as raised:
                        asyncio.run(ai.generate_image(payload))
                self.assertEqual(422, raised.exception.status_code)
                provider.assert_not_called()

    def test_generate_image_saves_cta_under_canonical_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets"
            with (
                patch.object(ai, "resolve_video_path", return_value=assets),
                patch.object(ai, "read_env", return_value={}),
                patch.object(ai, "call_image_ai", AsyncMock(return_value=b"image")),
            ):
                result = asyncio.run(ai.generate_image(
                    ai.ImageReq(topic="x", slug="safe-video", side="cta")
                ))
            self.assertEqual("cta.png", result["filename"])
            self.assertEqual(b"image", (assets / "cta.png").read_bytes())


if __name__ == "__main__":
    unittest.main()
