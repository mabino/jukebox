"""Migrations apply cleanly, are idempotent, and match the tracked schema snapshot."""

from __future__ import annotations

from pathlib import Path

import pytest

from jukebox.db import Database, adopt_legacy_db, migrations

SNAPSHOT = Path(__file__).parents[1] / "src" / "jukebox" / "migrations" / "schema.sql"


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


def test_adopts_the_pre_rename_database_with_its_wal(tmp_path: Path) -> None:
    """Upgrading from yofun must keep the queue and history: the old app wrote
    yofun.sqlite (plus -wal/-shm) and the new one opens jukebox.sqlite. Without
    adoption a deploy silently starts from an empty database."""
    legacy = tmp_path / "yofun.sqlite"
    old = Database(legacy)
    old.migrate()
    old.conn.execute("PRAGMA wal_autocheckpoint = 0")  # keep the row in the WAL file
    old.run("INSERT INTO tracks (video_id, title, created_at) VALUES ('abcdefghijk', 'kept', 1)")
    assert (tmp_path / "yofun.sqlite-wal").stat().st_size > 0
    old.conn.close()  # sqlite checkpoints on close; copy state is still a valid upgrade
    new = tmp_path / "jukebox.sqlite"
    assert adopt_legacy_db(new)
    assert not legacy.exists()
    db = Database(new)
    assert db.migrate() == []
    assert db.one("SELECT title FROM tracks")["title"] == "kept"  # type: ignore[index]
    assert not adopt_legacy_db(new)  # idempotent once adopted


def test_adoption_never_overwrites_an_existing_database(tmp_path: Path) -> None:
    (tmp_path / "yofun.sqlite").write_bytes(b"old")
    (tmp_path / "jukebox.sqlite").write_bytes(b"new")
    assert not adopt_legacy_db(tmp_path / "jukebox.sqlite")
    assert (tmp_path / "jukebox.sqlite").read_bytes() == b"new"


def test_upgrade_from_v1_keeps_votes_as_upvotes(tmp_path: Path) -> None:
    """002 adds votes.value; votes cast before it existed must count as +1."""
    path = tmp_path / "v1.sqlite"
    db = Database(path)
    version, name, sql = migrations()[0]
    db.schema_version()  # creates schema_migrations
    db.conn.executescript(sql)
    db.run(
        "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, 0)",
        (version, name),
    )
    db.run("INSERT INTO tracks (video_id, title, created_at) VALUES ('abcdefghijk', 't', 1)")
    db.run(
        "INSERT INTO queue_items (video_id, added_by, added_at, status) "
        "VALUES ('abcdefghijk', 'a@x', 1, 'queued')"
    )
    db.run("INSERT INTO votes (item_id, email) VALUES (1, 'a@x')")
    assert db.migrate() == [name for _, name, _ in migrations()[1:]]
    assert db.one("SELECT value FROM votes")["value"] == 1  # type: ignore[index]
