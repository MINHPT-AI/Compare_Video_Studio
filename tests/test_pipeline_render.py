"""Regression tests for deterministic pipeline assets and render selection."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from api import pipeline


def _image(path: Path, image_format: str = "PNG") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), (25, 50, 75)).save(path, format=image_format)


class PipelineRenderRegressionTests(unittest.TestCase):
    def test_reindex_retains_nonconsecutive_source_ids_for_scene_assets(self):
        reindexed, durations = pipeline._reindex_content_lines(
            [
                {"id": 2, "role": "content", "text": "First content"},
                {"id": 5, "role": "content", "text": "Second content"},
            ],
            {"line-2": 1.25, "line-5": 2.5},
        )

        self.assertEqual([line["id"] for line in reindexed], [1, 2])
        self.assertEqual([line["source_id"] for line in reindexed], [2, 5])
        self.assertEqual(durations, {"1": 1.25, "2": 2.5})

    def test_png_preflight_normalizes_mislabeled_jpeg_and_checks_required_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "video"
            _image(vdir / "assets" / "card-left.png", "JPEG")
            _image(vdir / "assets" / "card-right.png")
            _image(vdir / "assets" / "avatar" / "neutral-transparent-v2.png")
            _image(vdir / "assets" / "avatar" / "point-left-transparent-v2.png")

            normalized = pipeline.preflight_render_assets(vdir, {"point-left"})

            self.assertIn(vdir / "assets" / "card-left.png", normalized)
            with Image.open(vdir / "assets" / "card-left.png") as image:
                self.assertEqual(image.format, "PNG")

    def test_static_scene_and_avatar_layers_cover_both_and_reset_focus(self):
        with tempfile.TemporaryDirectory() as tmp:
            videos_dir = Path(tmp)
            slug = "fixture"
            assets = videos_dir / slug / "assets"
            for name in ("scene-2.png", "scene-4.png", "scene-6.png", "scene-8.png"):
                _image(assets / name)
            lines = [
                {"id": 1, "source_id": 2, "text": "One", "pose": "point-left"},
                {"id": 2, "source_id": 4, "text": "Two", "pose": "point-right"},
                {"id": 3, "source_id": 6, "text": "Three", "pose": "shrug"},
                {"id": 4, "source_id": 8, "text": "Four", "pose": "neutral"},
            ]
            meta = {"topic_a": "A", "topic_b": "B"}
            with patch.object(pipeline, "VIDEOS_DIR", videos_dir):
                html = pipeline.generate_html(slug, meta, lines, {}, {})

            self.assertIn('id="scene-1-left"', html)
            self.assertIn('id="scene-2-right"', html)
            self.assertIn('id="scene-3-left"', html)
            self.assertIn('id="scene-3-right"', html)
            self.assertIn('id="scene-4-right"', html)
            self.assertIn('src="assets/scene-2.png"', html)
            self.assertIn('src="assets/scene-4.png"', html)
            self.assertIn('src="assets/scene-6.png"', html)
            self.assertIn('src="assets/scene-8.png"', html)
            self.assertIn('id="avatar-point-left"', html)
            self.assertNotIn("el.src =", html)
            self.assertNotIn("tl.call(() =>", html)
            self.assertIn('<script src="assets/vendor/gsap.min.js"></script>', html)
            self.assertNotIn('<script src="https://cdn.jsdelivr.net/npm/gsap', html)

    def test_render_selection_never_falls_back_to_stale_sorted_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            render_dir = Path(tmp)
            stale = render_dir / "zzz-stale.mp4"
            stale.write_bytes(b"stale")
            before = pipeline.snapshot_render_outputs(render_dir)
            fresh = render_dir / "aaa-fresh.mp4"
            fresh.write_bytes(b"fresh")

            self.assertEqual(pipeline.select_render_output(render_dir, before), fresh)

    def test_selected_render_filename_is_persisted_atomically_without_losing_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "meta.json"
            meta_path.write_text(
                json.dumps({"name": "Fixture", "posted_fanpages": ["page-1"]}),
                encoding="utf-8",
            )

            updated = pipeline.persist_latest_render(meta_path, "fresh-output.mp4")
            persisted = json.loads(meta_path.read_text(encoding="utf-8"))

            self.assertEqual(updated, persisted)
            self.assertEqual(persisted["latest_render_filename"], "fresh-output.mp4")
            self.assertEqual(persisted["posted_fanpages"], ["page-1"])
            self.assertFalse((Path(tmp) / ".meta.json.tmp").exists())

    def test_each_full_render_replaces_master_for_the_new_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "meta.json"
            meta_path.write_text(json.dumps({"name": "Fixture"}), encoding="utf-8")

            pipeline.persist_latest_render(meta_path, "full-v1.mp4")
            result = pipeline.persist_latest_render(meta_path, "full-v2.mp4")

            self.assertEqual("full-v2.mp4", result["master_render_filename"])
            self.assertEqual("full-v2.mp4", result["latest_render_filename"])

    def test_legacy_master_resolver_ignores_fast_output_when_full_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            renders = Path(tmp)
            full_v1 = renders / "full-v1.mp4"
            full_v2 = renders / "full-v2.mp4"
            fast = renders / "full-v1_fast_1-1_20260101.mp4"
            for path in (full_v1, full_v2, fast):
                path.write_bytes(path.name.encode())
            os.utime(full_v1, (1, 1))
            os.utime(full_v2, (2, 2))
            os.utime(fast, (3, 3))

            selected = pipeline._resolve_master_render(
                {"latest_render_filename": fast.name}, renders
            )

            self.assertEqual(full_v2, selected)
            full_v1.unlink()
            full_v2.unlink()
            self.assertIsNone(pipeline._resolve_master_render(
                {"latest_render_filename": fast.name}, renders
            ))

    def test_create_persists_all_image_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos = root / "videos"
            templates = root / "templates"
            music = root / "music"
            videos.mkdir()
            templates.mkdir()
            music.mkdir()
            req = pipeline.PipelineReq(
                topic_a="A", topic_b="B", title_a="A", title_b="B", ghost_word="VS",
                duration=30, avatar_folder="avatar", lines=[{"id": 1, "text": "Line"}],
                thumbnail_prompt="thumb", cta_prompt="cta",
                left_prompt="left", right_prompt="right",
            )
            with (
                patch.object(pipeline, "VIDEOS_DIR", videos),
                patch.object(pipeline, "TEMPLATES_DIR", templates),
                patch.object(pipeline, "MUSIC_DIR", music),
                patch.object(pipeline, "resolve_video_path", lambda slug: videos / slug),
            ):
                asyncio.run(pipeline.create_video_folder(req))

            meta = json.loads((videos / "a-vs-b" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(
                {key: meta[key] for key in (
                    "thumbnail_prompt", "cta_prompt", "left_prompt", "right_prompt"
                )},
                {
                    "thumbnail_prompt": "thumb", "cta_prompt": "cta",
                    "left_prompt": "left", "right_prompt": "right",
                },
            )

    def test_create_rejects_traversal_slug(self):
        req = pipeline.PipelineReq(
            topic_a="A", topic_b="B", title_a="A", title_b="B", ghost_word="VS",
            duration=30, avatar_folder="avatar", lines=[{"id": 1, "text": "Line"}],
            slug="../../outside",
        )

        with self.assertRaises(pipeline.HTTPException) as raised:
            asyncio.run(pipeline.create_video_folder(req))

        self.assertEqual(raised.exception.status_code, 422)

    def test_create_is_idempotent_but_never_overwrites_slug_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos, templates, music = root / "videos", root / "templates", root / "music"
            for folder in (videos, templates, music):
                folder.mkdir()
            req = pipeline.PipelineReq(
                topic_a="A", topic_b="B", title_a="A", title_b="B", ghost_word="VS",
                duration=30, avatar_folder="avatar", lines=[{"id": 1, "text": "Original"}],
            )
            with (
                patch.object(pipeline, "VIDEOS_DIR", videos),
                patch.object(pipeline, "TEMPLATES_DIR", templates),
                patch.object(pipeline, "MUSIC_DIR", music),
                patch.object(pipeline, "resolve_video_path", lambda slug: videos / slug),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                first = asyncio.run(pipeline.create_video_folder(req))
                second = asyncio.run(pipeline.create_video_folder(req))
                changed = req.model_copy(deep=True)
                changed.lines = [{"id": 1, "text": "Unrelated replacement"}]
                collision = asyncio.run(pipeline.create_video_folder(changed))

            self.assertEqual("created", first["status"])
            self.assertEqual("existing", second["status"])
            self.assertEqual("a-vs-b-2", collision["slug"])
            persisted = json.loads((videos / "a-vs-b" / "lines.json").read_text(encoding="utf-8"))
            self.assertEqual("Original", persisted[0]["text"])
            replacement = json.loads((videos / "a-vs-b-2" / "lines.json").read_text(encoding="utf-8"))
            self.assertEqual("Unrelated replacement", replacement[0]["text"])

    def test_create_completes_asset_only_upload_directory_without_losing_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            videos, templates, music = root / "videos", root / "templates", root / "music"
            for folder in (videos, templates, music):
                folder.mkdir()
            uploaded = videos / "a-vs-b" / "assets" / "thumbnail.png"
            uploaded.parent.mkdir(parents=True)
            uploaded.write_bytes(b"pre-created-thumbnail")
            req = pipeline.PipelineReq(
                topic_a="A", topic_b="B", title_a="A", title_b="B", ghost_word="VS",
                duration=30, avatar_folder="avatar", lines=[{"id": 1, "text": "Line"}],
            )
            with (
                patch.object(pipeline, "VIDEOS_DIR", videos),
                patch.object(pipeline, "TEMPLATES_DIR", templates),
                patch.object(pipeline, "MUSIC_DIR", music),
                patch.object(pipeline, "resolve_video_path", lambda slug: videos / slug),
                patch.object(pipeline, "_PIPELINE_LOCKS", {}),
            ):
                result = asyncio.run(pipeline.create_video_folder(req))

            self.assertEqual("a-vs-b", result["slug"])
            self.assertEqual(b"pre-created-thumbnail", uploaded.read_bytes())
            self.assertTrue((videos / "a-vs-b" / "meta.json").exists())
            self.assertTrue((videos / "a-vs-b" / "lines.json").exists())

    def test_generate_html_escapes_imported_content_and_metadata(self):
        attack = '</div><script>window.pwned=1</script><div title="x">'
        rendered = pipeline.generate_html(
            "safe", {
                "topic_a": attack, "topic_b": "B", "title_a": attack,
                "title_b": "B", "ghost_word": attack, "hook_text": attack,
                "cta_text": attack, "bgm_file": 'x.mp3\" onerror=\"alert(1)',
            },
            [{"id": 1, "role": attack, "text": attack, "pose": attack}],
            {}, {"CHANNEL": attack, "CHANNEL_COLOR": "red;}body{display:none}"},
        )

        self.assertNotIn("<script>window.pwned", rendered)
        self.assertNotIn('onerror="alert(1)', rendered)
        self.assertIn("&lt;script&gt;window.pwned=1&lt;/script&gt;", rendered)
        self.assertIn("--cyan:#37E6C4", rendered)


if __name__ == "__main__":
    unittest.main()
