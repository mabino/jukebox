"""Migrations apply cleanly, are idempotent, and match the tracked schema snapshot."""

from __future__ import annotations

from pathlib import Path

import pytest

from yofun.db import Database, migrations

SNAPSHOT = Path(__file__).parents[1] / "src" / "yofun" / "migrations" / "schema.sql"


def test_fresh_setup_matches_snapshot(tmp_path: Path) -> None:
    db = Database(tmp_path / "y.sqlite")
    applied = db.migrate()
    assert applied == [name for _, name, _ in migrations()]
    # Regenerate with: make schema
    assert db.schema_sql() == SNAPSHOT.read_text(), "schema.sql is stale: run `make schema`"


def test_migrate_is_idempotent_and_upgrades_in_place(tmp_path: Path) -> None:
    path = tmp_path / "y.sqlite"
    db = Database(path)
    db.migrate()
    db.run("INSERT INTO tracks (video_id, title, created_at) VALUES ('abcdefghijk', 't', 1)")
    db.close()
    again = Database(path)
    assert again.migrate() == []
    assert again.one("SELECT title FROM tracks")["title"] == "t"  # type: ignore[index]


def test_refuses_newer_schema(tmp_path: Path) -> None:
    db = Database(tmp_path / "y.sqlite")
    db.migrate()
    db.run("INSERT INTO schema_migrations VALUES (999, '999_future.sql', 0)")
    with pytest.raises(RuntimeError, match="newer than this build"):
        db.migrate()
