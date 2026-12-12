"""On-disk audio cache: background downloads, status tracking, LRU eviction."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from .db import Database
from .youtube import YouTubeClient, YouTubeError

log = logging.getLogger(__name__)

ReadyCallback = Callable[[str], Awaitable[None]]
FailedCallback = Callable[[str, str], Awaitable[None]]


class AudioCache:
    def __init__(
        self,
        db: Database,
        yt: YouTubeClient,
        cache_dir: Path,
        max_bytes: int,
        on_ready: ReadyCallback,
        on_failed: FailedCallback,
    ) -> None:
        self.db = db
        self.yt = yt
        self.dir = cache_dir
        self.max_bytes = max_bytes
        self.on_ready = on_ready
        self.on_failed = on_failed
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def recover(self) -> None:
        """After a restart: forget interrupted downloads and files that vanished."""
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db.run("UPDATE tracks SET cache_status = 'none' WHERE cache_status = 'pending'")
        for row in self.db.all(
            "SELECT video_id, cache_file FROM tracks WHERE cache_status = 'ready'"
        ):
            if not row["cache_file"] or not (self.dir / row["cache_file"]).is_file():
                self.db.run(
                    "UPDATE tracks SET cache_status = 'none', cache_file = NULL, cache_bytes = 0 "
                    "WHERE video_id = ?",
                    (row["video_id"],),
                )
        for stale in self.dir.glob(".dl-*"):
            if stale.is_dir():
                for f in stale.iterdir():
                    f.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    stale.rmdir()

    def path_for(self, video_id: str) -> Path | None:
        row = self.db.one(
            "SELECT cache_file FROM tracks WHERE video_id = ? AND cache_status = 'ready'",
            (video_id,),
        )
        if not row or not row["cache_file"]:
            return None
        path = self.dir / row["cache_file"]
        return path if path.is_file() else None

    def status(self, video_id: str) -> str:
        row = self.db.one("SELECT cache_status FROM tracks WHERE video_id = ?", (video_id,))
        return str(row["cache_status"]) if row else "none"

    def ensure(self, video_id: str) -> None:
        """Start a download unless the audio is cached, in flight, or known-bad."""
        if video_id in self._tasks or self.status(video_id) in ("ready", "failed"):
            return
        self.db.run(
            "UPDATE tracks SET cache_status = 'pending', cache_error = NULL WHERE video_id = ?",
            (video_id,),
        )
        self._tasks[video_id] = asyncio.create_task(self._fetch(video_id), name=f"dl-{video_id}")

    def retry(self, video_id: str) -> None:
        if self.status(video_id) == "failed":
            self.db.run("UPDATE tracks SET cache_status = 'none' WHERE video_id = ?", (video_id,))
        self.ensure(video_id)

    async def close(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    async def _fetch(self, video_id: str) -> None:
        try:
            path = await self.yt.download(video_id, self.dir)
        except asyncio.CancelledError:
            self.db.run("UPDATE tracks SET cache_status = 'none' WHERE video_id = ?", (video_id,))
            raise
        except YouTubeError as exc:
            await self._fail(video_id, str(exc))
            return
        except Exception as exc:
            log.exception("download of %s crashed", video_id)
            await self._fail(video_id, f"download crashed: {type(exc).__name__}")
            return
        finally:
            self._tasks.pop(video_id, None)
        self.db.run(
            "UPDATE tracks SET cache_status = 'ready', cache_file = ?, cache_bytes = ?, "
            "cache_error = NULL WHERE video_id = ?",
            (path.name, path.stat().st_size, video_id),
        )
        self.evict()
        await self.on_ready(video_id)

    async def _fail(self, video_id: str, message: str) -> None:
        log.warning("download of %s failed: %s", video_id, message)
        self.db.run(
            "UPDATE tracks SET cache_status = 'failed', cache_error = ? WHERE video_id = ?",
            (message[:500], video_id),
        )
        await self.on_failed(video_id, message)

    def evict(self) -> list[str]:
        """Delete least-recently-played files until under the size cap.

        Never evicts anything queued or playing.
        """
        total_row = self.db.one(
            "SELECT COALESCE(SUM(cache_bytes), 0) AS total FROM tracks WHERE cache_status = 'ready'"
        )
        total = int(total_row["total"]) if total_row else 0
        if total <= self.max_bytes:
            return []
        candidates = self.db.all(
            "SELECT video_id, cache_file, cache_bytes FROM tracks t "
            "WHERE cache_status = 'ready' AND NOT EXISTS ("
            "  SELECT 1 FROM queue_items q WHERE q.video_id = t.video_id "
            "  AND q.status IN ('queued', 'playing')) "
            "ORDER BY COALESCE(last_played_at, created_at) ASC"
        )
        evicted = []
        for row in candidates:
            if total <= self.max_bytes:
                break
            if row["cache_file"]:
                (self.dir / row["cache_file"]).unlink(missing_ok=True)
            self.db.run(
                "UPDATE tracks SET cache_status = 'none', cache_file = NULL, cache_bytes = 0 "
                "WHERE video_id = ?",
                (row["video_id"],),
            )
            total -= int(row["cache_bytes"])
            evicted.append(str(row["video_id"]))
        return evicted
