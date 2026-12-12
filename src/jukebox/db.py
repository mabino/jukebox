"""SQLite storage with versioned migrations.

The connection is used only from the asyncio event loop thread; every query is
small, so there is no need for a worker thread or a pool.
"""

from __future__ import annotations

import re
import sqlite3
import time
from importlib import resources
from pathlib import Path
from typing import Any

_MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def migrations() -> list[tuple[int, str, str]]:
    """Return (version, filename, sql) for every bundled migration, in order."""
    found = []
    for entry in resources.files("jukebox.migrations").iterdir():
        match = _MIGRATION_NAME.match(entry.name)
        if match:
            found.append((int(match.group(1)), entry.name, entry.read_text("utf-8")))
    found.sort()
    versions = [v for v, _, _ in found]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"migration versions must be contiguous from 001: {versions}")
    return found


LEGACY_DB_NAME = "yofun.sqlite"  # the app was called yofun until 2026-12


def adopt_legacy_db(path: Path) -> bool:
    """Rename a database left by the pre-rename app (yofun.sqlite, with its WAL
    and shared-memory files) to ``path``, so an upgrade keeps the queue, history
    and settings. Does nothing when ``path`` already exists. Returns True if moved.
    """
    legacy = path.with_name(LEGACY_DB_NAME)
    if path.exists() or not legacy.exists():
        return False
    for suffix in ("-wal", "-shm"):  # move the sidecars first: the main file marks completion
        side = legacy.with_name(legacy.name + suffix)
        if side.exists():
            side.rename(path.with_name(path.name + suffix))
    legacy.rename(path)
    return True


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = NORMAL")

    def close(self) -> None:
        self.conn.close()

    def schema_version(self) -> int:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)"
        )
        row = self.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0] or 0)

    def migrate(self) -> list[str]:
        """Apply pending migrations, each in its own transaction. Returns applied names."""
        current = self.schema_version()
        known = migrations()
        if current > len(known):
            raise RuntimeError(
                f"database schema v{current} is newer than this build (v{len(known)}); "
                "refusing to run an older jukebox against it"
            )
        applied = []
        for version, name, sql in known:
            if version <= current:
                continue
            self.conn.execute("BEGIN")
            try:
                for statement in _split_sql(sql):
                    self.conn.execute(statement)
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, time.time()),
                )
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            applied.append(name)
        return applied

    def schema_sql(self) -> str:
        """Canonical schema dump, compared against migrations/schema.sql in tests."""
        rows = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name"
        ).fetchall()
        return "".join(f"{row[0]};\n\n" for row in rows).rstrip() + "\n"

    # Small helpers so callers read naturally.
    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.conn.execute(sql, params).fetchone()
        return row

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def run(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.run(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _split_sql(sql: str) -> list[str]:
    """Split a migration into statements. Migrations must not put ';' inside literals."""
    cleaned = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    return [s.strip() for s in cleaned.split(";") if s.strip()]
