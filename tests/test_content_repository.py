import csv
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from api.content_repository import (
    APPROVED_ASSET_NAMES, ContentRepository, merge_legacy_rows,
)
from api.content_schema import ContentValidationError, LINE_ROLES


def valid_payload(content_id="sample"):
    return {
        "id": content_id,
        "topic_a": "Topic A", "topic_b": "Topic B",
        "title_a": "A", "title_b": "B", "hook_text": "HOOK WORD",
        "cta_text": "CTA WORD",
        "lines": [
            {"id": i, "role": role, "text": f"LINE {i} KEY WORD", "image_prompt": f"scene {i}"}
            for i, role in enumerate(LINE_ROLES, start=1)
        ],
        "thumbnail_prompt": "thumb", "cta_prompt": "cta",
        "left_prompt": "left", "right_prompt": "right",
    }


class ContentRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = ContentRepository(self.root / "content.db", content_root=self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_save_get_filter_and_ready_validation(self):
        saved = self.repo.save_script(valid_payload(), status="Ready", channel="nutrition")
        self.assertEqual("sample", saved["id"])
        self.assertEqual("thumb", saved["thumbnail_prompt"])
        listed = self.repo.list_scripts(status="Ready", search="Topic A")
        self.assertEqual(1, listed["total"])
        self.assertEqual("sample", listed["items"][0]["id"])
        updated = self.repo.update_script("sample", valid_payload(), status="Ready")
        self.assertEqual(2, updated["revision"])
        self.assertEqual(
            "Awaiting_Image_Review",
            self.repo.update_content_status("sample", "Awaiting_Image_Review")["status"],
        )
        self.assertEqual(
            "Ready_To_Render",
            self.repo.update_content_status("sample", "Ready_To_Render")["status"],
        )

        invalid = valid_payload("invalid")
        invalid["cta_prompt"] = ""
        self.repo.save_script(invalid, status="Draft")
        with self.assertRaises(ContentValidationError):
            self.repo.update_content_status("invalid", "Ready")

    def test_concurrent_duplicate_ids_never_overwrite(self):
        ids, errors = [], []

        def save():
            try:
                ids.append(self.repo.save_script(valid_payload("same"))["id"])
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        workers = [threading.Thread(target=save) for _ in range(5)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual([], errors)
        self.assertEqual(5, len(set(ids)))
        self.assertEqual(5, self.repo.list_scripts()["total"])

    def test_legacy_import_is_idempotent_and_does_not_modify_csv(self):
        script_dir = self.root / "nutrition" / "scripts"
        script_dir.mkdir(parents=True)
        script = script_dir / "legacy.md"
        script.write_text(
            "# Script\n\n" + "\n".join(f"{i}. LINE {i}" for i in range(1, 13))
            + "\n\n## Prompts\n- **Thumbnail:** thumb\n"
              "- **Card Left (A):** left\n- **Card Right (B):** right\n",
            encoding="utf-8",
        )
        csv_path = self.root / "database.csv"
        header = ["id", "channel", "topic_a", "topic_b", "title_a", "title_b", "hook_text", "cta_text", "script_path", "status"]
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=header)
            writer.writeheader()
            writer.writerow({
                "id": "legacy", "channel": "nutrition", "topic_a": "A", "topic_b": "B",
                "title_a": "A", "title_b": "B", "hook_text": "hook", "cta_text": "cta",
                "script_path": "content_creator/nutrition/scripts/legacy.md", "status": "Draft",
            })
        before = csv_path.read_bytes()
        first = self.repo.import_legacy_csv(csv_path)
        second = self.repo.import_legacy_csv(csv_path)
        self.assertEqual((1, 0, 0), (first["imported"], first["skipped"], first["failed"]))
        self.assertEqual((0, 1, 0), (second["imported"], second["skipped"], second["failed"]))
        self.assertEqual(1, self.repo.list_scripts()["total"])
        self.assertEqual(before, csv_path.read_bytes())

    def test_legacy_path_escape_is_not_read(self):
        outside = self.root.parent / "outside-content-test.md"
        # The parser must reject the traversal path whether or not the file exists.
        row = {"channel": "nutrition", "id": "escape"}
        self.assertIsNone(self.repo._resolve_legacy_script("../outside-content-test.md", row))
        self.assertIsNone(self.repo._resolve_legacy_script(str(outside), row))

    def test_video_project_has_independent_state_and_snapshot(self):
        content = self.repo.save_script(valid_payload(), status="Ready")
        project = self.repo.save_prepared_video_project(
            content_id=content["id"], video_slug="topic-a-vs-topic-b-deadbeef",
            prepared_revision=content["revision"],
            prepared_content_hash=content["content_hash"], prepared_lines_hash="lines-v1",
        )
        self.assertEqual("Awaiting_Image_Review", project["status"])
        self.assertEqual("Ready", self.repo.get_script(content["id"])["status"])
        asset_hashes = {name: f"hash-{index}" for index, name in enumerate(APPROVED_ASSET_NAMES)}
        approved = self.repo.approve_video_project_assets(
            content["id"], asset_hashes, allowed_from={"Awaiting_Image_Review"}
        )
        self.assertEqual("Ready_To_Render", approved["status"])
        self.assertEqual(asset_hashes, approved["approved_asset_hashes"])
        self.assertEqual("Ready", self.repo.get_script(content["id"])["status"])
        invalidated = self.repo.invalidate_video_project_approval(content["id"])
        self.assertEqual("Awaiting_Image_Review", invalidated["status"])
        self.assertEqual({}, invalidated["approved_asset_hashes"])
        with self.assertRaises(ValueError):
            self.repo.save_prepared_video_project(
                content_id=content["id"], video_slug="another-slug",
                prepared_revision=1, prepared_content_hash="x", prepared_lines_hash="y",
            )

    def test_video_slug_is_unique_across_projects(self):
        first = self.repo.save_script(valid_payload("first"), status="Ready")
        second = self.repo.save_script(valid_payload("second"), status="Ready")
        self.repo.save_prepared_video_project(
            content_id=first["id"], video_slug="same-slug", prepared_revision=1,
            prepared_content_hash=first["content_hash"], prepared_lines_hash="one",
        )
        with self.assertRaises(ValueError):
            self.repo.save_prepared_video_project(
                content_id=second["id"], video_slug="same-slug", prepared_revision=1,
                prepared_content_hash=second["content_hash"], prepared_lines_hash="two",
            )

    def test_partial_migration_merge_keeps_sqlite_and_unmigrated_csv(self):
        csv_path = self.root / "database.csv"
        sqlite_item = {
            "id": "migrated", "topic_a": "SQLite wins",
            "legacy_source_key": f"csv:{csv_path.resolve().as_posix()}:migrated",
        }
        merged = merge_legacy_rows(
            [sqlite_item],
            [
                {"id": "migrated", "topic_a": "stale CSV"},
                {"id": "pending", "topic_a": "CSV remains"},
            ],
            csv_path,
        )
        self.assertEqual(["migrated", "pending"], [item["id"] for item in merged])
        self.assertEqual("SQLite wins", merged[0]["topic_a"])
        self.assertEqual("legacy_csv", merged[1]["_source"])

    def test_asset_snapshot_schema_migration_requires_legacy_reapproval(self):
        legacy_db = self.root / "legacy.db"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute(
                """CREATE TABLE video_projects (
                id TEXT PRIMARY KEY,content_id TEXT NOT NULL UNIQUE,
                video_slug TEXT NOT NULL UNIQUE,status TEXT NOT NULL,
                prepared_revision INTEGER,prepared_content_hash TEXT,
                prepared_lines_hash TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                """INSERT INTO video_projects VALUES
                ('p1','legacy','legacy-slug','Ready_To_Render',1,'content','lines','now','now')"""
            )
        migrated = ContentRepository(legacy_db, content_root=self.root)
        project = migrated.get_video_project(content_id="legacy")
        self.assertEqual("Awaiting_Image_Review", project["status"])
        self.assertEqual({}, project["approved_asset_hashes"])


if __name__ == "__main__":
    unittest.main()
