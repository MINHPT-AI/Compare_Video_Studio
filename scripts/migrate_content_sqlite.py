"""Import legacy database.csv into the canonical SQLite content library.

This command is intentionally non-destructive: it never writes to or removes the CSV
or Markdown sources.  Re-running it is safe because every source row has a unique
legacy key in SQLite.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


WEBAPP_DIR = Path(__file__).resolve().parents[1]
if str(WEBAPP_DIR) not in sys.path:
    sys.path.insert(0, str(WEBAPP_DIR))

from api.content_repository import ContentRepository  # noqa: E402
from api.paths import CONTENT_DIR  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate content database.csv to SQLite")
    parser.add_argument("--csv", type=Path, default=CONTENT_DIR / "database.csv")
    parser.add_argument("--db", type=Path, default=CONTENT_DIR / "content.db")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    repo = ContentRepository(args.db, content_root=args.csv.resolve().parent)
    report = repo.import_legacy_csv(args.csv, dry_run=args.dry_run)
    output = json.dumps(report, ensure_ascii=False, indent=2)
    print(output)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(output + "\n", encoding="utf-8")
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
