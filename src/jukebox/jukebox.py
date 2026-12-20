"""The jukebox: one shared queue, ranked by votes, played through one output.

Rules (also shown in the app's help):
- Anyone can add a song; adding a song that is already queued votes for it.
- Each person votes a queued song up or down (one vote each). The queue is
  ordered by score (ups minus downs), then by who asked first. You can't vote
  down your own request; remove it instead. Auto-DJ picks (from songs the
  family played before) always sit behind requests.
- The person who added the playing song, or an admin, can skip it at once.
  Everyone else votes to skip; half the people active in the last 10 minutes
  (rounded up) skips it.
- The engine waits for the output: with no speaker connected, nothing starts
  and nothing is consumed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .cache import AudioCache
from .config import Config
from .db import Database
from .events import Hub
from .outputs import BrowserOutput, Output, OwnToneOutput, PlayRequest
from .youtube import VideoInfo, YouTubeClient, thumbnail_url

log = logging.getLogger(__name__)

AUTODJ = "auto-dj"
ACTIVE_WINDOW_S = 600
AUTODJ_RECENT_EXCLUDE = 25
PREFETCH_DEPTH = 3
MAX_CONSECUTIVE_FAILURES = 3


class JukeboxError(Exception):
    """A request the user should be told about (limit reached, not allowed...)."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class NowPlaying:
    item_id: int
    video_id: str
    seq: int
    duration_s: int


def display_name(email: str, nickname: str | None) -> str:
    if email == AUTODJ:
        return "Auto-DJ"
    if nickname:
        return nickname
    return email.split("@", 1)[0]


class Jukebox:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        yt: YouTubeClient,
        hub: Hub,
        owntone: OwnToneOutput | None = None,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.yt = yt
        self.hub = hub
        self.clock = clock
        self.mono = mono
        self.browser = BrowserOutput(clock=mono)
        self.owntone = owntone
        self.cache = AudioCache(
            db,
            yt,
            cfg.cache_dir,
            cfg.cache_max_mb * 1024 * 1024,
            on_ready=self._on_cache_ready,
            on_failed=self._on_cache_failed,
        )
        self.lock = asyncio.Lock()
        self.now: NowPlaying | None = None
        self.seq = 0
        self.paused = False
        self.notice = ""
        self._pos_base = 0.0
        self._pos_mono: float | None = None  # set while the position is advancing
        self._failures = 0
        self._watchdog: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[None]] = set()
        if owntone is not None:
            owntone.on_ended = self._on_output_ended
            owntone.on_interrupted = self._on_output_interrupted
            owntone.on_progress = self._on_output_progress
            owntone.on_devices = self._on_devices_changed

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self.cache.recover()
        # A song that was playing when we stopped goes back to the top of its rank.
        self.db.run("UPDATE queue_items SET status = 'queued' WHERE status = 'playing'")
        self.paused = self.db.get_setting("paused", "0") == "1"
        if self.output_mode == "airplay" and self.owntone is None:
            self.db.set_setting("output_mode", "browser")
        if self.owntone is not None:
            self.owntone.start_polling()
        self._watchdog = asyncio.create_task(self._watch_speaker(), name="speaker-watchdog")
        await self.kick()

    async def close(self) -> None:
        if self._watchdog:
            self._watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watchdog
        await self.cache.close()
        if self.owntone is not None:
            await self.owntone.stop()
            await self.owntone.close()

    # ------------------------------------------------------------------ output

    @property
    def output_mode(self) -> str:
        return self.db.get_setting("output_mode", "browser")

    @property
    def output(self) -> Output:
        if self.output_mode == "airplay" and self.owntone is not None:
            return self.owntone
        return self.browser

    async def set_output_mode(self, mode: str) -> None:
        if mode not in ("browser", "airplay"):
            raise JukeboxError("output must be 'browser' or 'airplay'")
        if mode == "airplay" and self.owntone is None:
            raise JukeboxError("AirPlay is not configured on this server", 409)
        async with self.lock:
            if mode == self.output_mode:
                return
            position = self.position()
            await self.output.stop()
            self.db.set_setting("output_mode", mode)
            self._freeze(position)
            if self.now is not None and not self.paused and self.output.ready():
                await self._play_current()
        self.hub.changed()
        await self.kick()

    # ------------------------------------------------------------------ position

    def position(self) -> float:
        if self.now is None:
            return 0.0
        if self._pos_mono is None:
            return self._pos_base
        pos = self._pos_base + (self.mono() - self._pos_mono)
        return min(pos, float(self.now.duration_s)) if self.now.duration_s else pos

    def _freeze(self, position: float) -> None:
        self._pos_base = max(0.0, position)
        self._pos_mono = None

    def _run_from(self, position: float) -> None:
        self._pos_base = max(0.0, position)
        self._pos_mono = self.mono()

    # ------------------------------------------------------------------ people

    def touch(self, email: str) -> None:
        self.db.run(
            "INSERT INTO users (email, last_seen) VALUES (?, ?) "
            "ON CONFLICT (email) DO UPDATE SET last_seen = excluded.last_seen",
            (email, self.clock()),
        )

    def set_nickname(self, email: str, nickname: str) -> None:
        nickname = " ".join(nickname.split())[:24]
        self.touch(email)
        self.db.run("UPDATE users SET nickname = ? WHERE email = ?", (nickname or None, email))
        self.hub.changed()

    def active_listeners(self) -> int:
        row = self.db.one(
            "SELECT COUNT(*) AS n FROM users WHERE last_seen >= ?",
            (self.clock() - ACTIVE_WINDOW_S,),
        )
        return int(row["n"]) if row else 0

    def skip_needed(self) -> int:
        return max(1, math.ceil(self.active_listeners() / 2))

    def _names(self) -> dict[str, str]:
        return {
            r["email"]: display_name(r["email"], r["nickname"])
            for r in self.db.all("SELECT email, nickname FROM users")
        }

    # ------------------------------------------------------------------ watchlist

    async def add_video(
        self, email: str, video_id: str, is_short: bool, info: VideoInfo | None = None
    ) -> dict[str, Any]:
        """Save a link or upvote an existing suggestion without starting playback."""
        existing = self.db.one("SELECT id FROM watchlist WHERE video_id = ?", (video_id,))
        if existing:
            item_id = existing["id"]
        else:
            video_info = info or self.known_track(video_id) or await self.yt.lookup(video_id)
            # Another phone may have saved the same video while lookup was in flight.
            cur = self.db.run(
                "INSERT INTO watchlist (video_id, is_short, title, channel, duration_s, added_by) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (video_id) DO NOTHING",
                (
                    video_id,
                    is_short,
                    video_info.title,
                    video_info.channel,
                    video_info.duration_s,
                    email,
                ),
            )
            if cur.rowcount:
                item_id = int(cur.lastrowid or 0)
            else:
                existing = self.db.one("SELECT id FROM watchlist WHERE video_id = ?", (video_id,))
                assert existing is not None
                item_id = existing["id"]
        self.vote_video(email, item_id, 1)
        return {"item_id": item_id, "already_saved": existing is not None}

    async def set_item_mode(
        self,
        email: str,
        is_admin: bool,
        video_id: str,
        mode: str,
        *,
        is_short: bool = False,
        info: VideoInfo | None = None,
    ) -> dict[str, Any]:
        """Set whether a video is in Playlist ('song'), Watchlist ('video'), or 'both'."""
        if mode not in ("song", "video", "both"):
            raise JukeboxError("mode must be song, video, or both", 422)
        self.touch(email)
        want_song = mode in ("song", "both")
        want_video = mode in ("video", "both")

        queued = self.db.one(
            "SELECT id, added_by FROM queue_items WHERE video_id = ? AND status = 'queued'",
            (video_id,),
        )
        playing = self.now is not None and self.now.video_id == video_id
        watch_row = self.db.one(
            "SELECT id, added_by, watched_at, title, channel, duration_s "
            "FROM watchlist WHERE video_id = ?",
            (video_id,),
        )
        in_watchlist = watch_row is not None and watch_row["watched_at"] is None

        # Validate removals before mutating so a failed check never leaves half-applied state.
        if not want_song:
            if playing:
                raise JukeboxError("That song is playing right now; skip it instead.", 409)
            if queued and not is_admin and queued["added_by"] not in (email, AUTODJ):
                raise JukeboxError(
                    "Only the person who added a song (or an admin) can remove it.", 403
                )
        if not want_video and in_watchlist:
            assert watch_row is not None
            if not is_admin and watch_row["added_by"] != email:
                raise JukeboxError(
                    "Only the person who added a video or an admin can remove it.", 403
                )

        resolved_info = info
        if want_song and not queued and not playing:
            if resolved_info is None:
                resolved_info = self.known_track(video_id)
            if resolved_info is None and watch_row is not None:
                resolved_info = VideoInfo(
                    video_id,
                    watch_row["title"],
                    watch_row["channel"],
                    int(watch_row["duration_s"]),
                )
            if resolved_info is None:
                resolved_info = await self.yt.lookup(video_id)
            await self.add(email, resolved_info)

        if want_video and not in_watchlist:
            if watch_row is not None:
                self.db.run(
                    "UPDATE watchlist SET watched_at = NULL WHERE id = ?",
                    (watch_row["id"],),
                )
                self.vote_video(email, int(watch_row["id"]), 1)
            else:
                await self.add_video(email, video_id, is_short, info=resolved_info)

        if not want_song and queued:
            self._set_status(int(queued["id"]), "removed")
        if not want_video and in_watchlist:
            assert watch_row is not None
            self.db.run("DELETE FROM watchlist WHERE id = ?", (watch_row["id"],))

        self.hub.changed()
        return {"ok": True, "mode": mode}

    def _watchlist_item(self, item_id: int) -> sqlite3.Row:
        item = self.db.one("SELECT added_by, watched_at FROM watchlist WHERE id = ?", (item_id,))
        if item is None:
            raise JukeboxError("That video is no longer on the watchlist.", 404)
        return item

    def vote_video(self, email: str, item_id: int, value: int) -> None:
        item = self._watchlist_item(item_id)
        if item["watched_at"] is not None:
            raise JukeboxError(
                "Already watched. Restore it under Recently played to vote again.", 409
            )
        if value == -1 and item["added_by"] == email:
            raise JukeboxError("You can remove your video instead of voting it down.", 409)
        if value:
            self.db.run(
                "INSERT INTO watchlist_votes (item_id, email, value) VALUES (?, ?, ?) "
                "ON CONFLICT (item_id, email) DO UPDATE SET value = excluded.value",
                (item_id, email, value),
            )
        else:
            self.db.run(
                "DELETE FROM watchlist_votes WHERE item_id = ? AND email = ?", (item_id, email)
            )
        self.hub.changed()

    def set_watched(self, item_id: int, watched: bool) -> None:
        self._watchlist_item(item_id)
        self.db.run(
            "UPDATE watchlist SET watched_at = ? WHERE id = ?",
            (self.clock() if watched else None, item_id),
        )
        self.hub.changed()

    def remove_video(self, email: str, item_id: int, is_admin: bool) -> None:
        item = self._watchlist_item(item_id)
        if not is_admin and item["added_by"] != email:
            raise JukeboxError("Only the person who added a video or an admin can remove it.", 403)
        self.db.run("DELETE FROM watchlist WHERE id = ?", (item_id,))
        self.hub.changed()

    def _watchlist(self, email: str, is_admin: bool, names: dict[str, str]) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT w.*, COALESCE(SUM(v.value), 0) AS score, "
            "COUNT(*) FILTER (WHERE v.value = 1) AS ups, "
            "COUNT(*) FILTER (WHERE v.value = -1) AS downs, "
            "COALESCE(MAX(v.value) FILTER (WHERE v.email = ?), 0) AS my_vote "
            "FROM watchlist w LEFT JOIN watchlist_votes v ON v.item_id = w.id "
            "GROUP BY w.id ORDER BY w.watched_at IS NOT NULL, w.watched_at DESC, score DESC, w.id",
            (email,),
        )
        return [
            {
                "item_id": r["id"],
                "video_id": r["video_id"],
                "is_short": bool(r["is_short"]),
                "title": r["title"],
                "channel": r["channel"],
                "duration_s": r["duration_s"],
                "thumbnail": thumbnail_url(r["video_id"]),
                "added_by": names.get(r["added_by"], display_name(r["added_by"], None)),
                "mine": r["added_by"] == email,
                "can_remove": is_admin or r["added_by"] == email,
                "watched": r["watched_at"] is not None,
                "score": r["score"],
                "ups": r["ups"],
                "downs": r["downs"],
                "my_vote": r["my_vote"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ queue ops

    async def add(self, email: str, info: VideoInfo) -> dict[str, Any]:
        """Queue a song (or vote for it if it is already queued)."""
        if info.is_live:
            raise JukeboxError("Live streams can't be queued.")
        if info.duration_s <= 0:
            raise JukeboxError("That video has no known length, so it can't be queued.")
        if info.duration_s > self.cfg.max_minutes * 60:
            raise JukeboxError(f"Songs can be at most {self.cfg.max_minutes} minutes long.")
        self.touch(email)
        async with self.lock:
            self._upsert_track(info)
            if self.cache.status(info.video_id) == "failed":
                self.cache.retry(info.video_id)
            existing = self.db.one(
                "SELECT id FROM queue_items WHERE video_id = ? AND status IN ('queued', 'playing')",
                (info.video_id,),
            )
            if existing:
                # Asking for it again is an upvote, even over an earlier downvote.
                self.db.run(
                    "INSERT INTO votes (item_id, email, value) VALUES (?, ?, 1) "
                    "ON CONFLICT (item_id, email) DO UPDATE SET value = 1",
                    (existing["id"], email),
                )
                result = {"item_id": existing["id"], "already_queued": True}
            else:
                if self.cfg.max_per_person:
                    mine = self.db.one(
                        "SELECT COUNT(*) AS n FROM queue_items "
                        "WHERE added_by = ? AND status = 'queued'",
                        (email,),
                    )
                    if mine and int(mine["n"]) >= self.cfg.max_per_person:
                        raise JukeboxError(
                            f"You already have {self.cfg.max_per_person} songs waiting; "
                            "add more once one has played.",
                            429,
                        )
                cur = self.db.run(
                    "INSERT INTO queue_items (video_id, added_by, added_at, status) "
                    "VALUES (?, ?, ?, 'queued')",
                    (info.video_id, email, self.clock()),
                )
                item_id = int(cur.lastrowid or 0)
                self.db.run("INSERT INTO votes (item_id, email) VALUES (?, ?)", (item_id, email))
                # A real request replaces any waiting Auto-DJ pick.
                self.db.run(
                    "UPDATE queue_items SET status = 'removed', finished_at = ? "
                    "WHERE added_by = ? AND status = 'queued'",
                    (self.clock(), AUTODJ),
                )
                result = {"item_id": item_id, "already_queued": False}
        self.hub.changed()
        await self.kick()
        return result

    def _upsert_track(self, info: VideoInfo) -> None:
        self.db.run(
            "INSERT INTO tracks (video_id, title, channel, duration_s, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (video_id) DO UPDATE SET "
            "title = excluded.title, channel = excluded.channel, "
            "duration_s = excluded.duration_s",
            (info.video_id, info.title, info.channel, info.duration_s, self.clock()),
        )

    def known_track(self, video_id: str) -> VideoInfo | None:
        row = self.db.one(
            "SELECT video_id, title, channel, duration_s FROM tracks WHERE video_id = ?",
            (video_id,),
        )
        if not row:
            return None
        return VideoInfo(row["video_id"], row["title"], row["channel"], int(row["duration_s"]))

    def vote(self, email: str, item_id: int, value: int) -> None:
        """Set this person's vote on a queued song: 1 up, -1 down, 0 none."""
        if value not in (-1, 0, 1):
            raise JukeboxError("vote must be -1, 0 or 1", 422)
        self.touch(email)
        item = self._queued_item(item_id)
        mine = item["added_by"] == email
        if value == -1 and mine:
            raise JukeboxError("That's your request: remove it instead of voting it down.", 409)
        if value:
            self.db.run(
                "INSERT INTO votes (item_id, email, value) VALUES (?, ?, ?) "
                "ON CONFLICT (item_id, email) DO UPDATE SET value = excluded.value",
                (item_id, email, value),
            )
        else:
            self.db.run("DELETE FROM votes WHERE item_id = ? AND email = ?", (item_id, email))
            left = self.db.one("SELECT COUNT(*) AS n FROM votes WHERE item_id = ?", (item_id,))
            # Taking back the only vote on your own request withdraws it.
            if mine and left and int(left["n"]) == 0:
                self._set_status(item_id, "removed")
        self.hub.changed()

    def remove(self, email: str, item_id: int, is_admin: bool) -> None:
        item = self._queued_item(item_id)
        if not is_admin and item["added_by"] not in (email, AUTODJ):
            raise JukeboxError("Only the person who added a song (or an admin) can remove it.", 403)
        self._set_status(item_id, "removed")
        self.hub.changed()

    def _queued_item(self, item_id: int) -> sqlite3.Row:
        item = self.db.one(
            "SELECT id, video_id, added_by FROM queue_items WHERE id = ? AND status = 'queued'",
            (item_id,),
        )
        if item is None:
            raise JukeboxError("That song is no longer in the queue.", 404)
        return item

    def _set_status(self, item_id: int, status: str) -> None:
        self.db.run(
            "UPDATE queue_items SET status = ?, finished_at = ? WHERE id = ?",
            (status, self.clock(), item_id),
        )

    async def skip(self, email: str, is_admin: bool) -> dict[str, Any]:
        self.touch(email)
        async with self.lock:
            now = self.now
            if now is None:
                raise JukeboxError("Nothing is playing.", 409)
            row = self.db.one("SELECT added_by FROM queue_items WHERE id = ?", (now.item_id,))
            owner = row["added_by"] if row else ""
            result: dict[str, Any]
            if is_admin or owner == email:
                await self._finish("skipped")
                result = {"skipped": True}
            else:
                self.db.run(
                    "INSERT OR IGNORE INTO skip_votes (item_id, email) VALUES (?, ?)",
                    (now.item_id, email),
                )
                votes = self._count("skip_votes", now.item_id)
                needed = self.skip_needed()
                if votes >= needed:
                    await self._finish("skipped")
                    result = {"skipped": True}
                else:
                    result = {"skipped": False, "votes": votes, "needed": needed}
        self.hub.changed()
        await self.kick()
        return result

    def _count(self, table: str, item_id: int) -> int:
        assert table in ("votes", "skip_votes")
        row = self.db.one(f"SELECT COUNT(*) AS n FROM {table} WHERE item_id = ?", (item_id,))  # noqa: S608
        return int(row["n"]) if row else 0

    def ban(self, video_id: str, banned: bool = True) -> None:
        self.db.run(
            "UPDATE tracks SET autodj_banned = ? WHERE video_id = ?", (int(banned), video_id)
        )
        if banned:
            self.db.run(
                "UPDATE queue_items SET status = 'removed', finished_at = ? "
                "WHERE video_id = ? AND added_by = ? AND status = 'queued'",
                (self.clock(), video_id, AUTODJ),
            )
        self.hub.changed()

    async def pause(self) -> None:
        async with self.lock:
            if self.paused:
                return
            self.paused = True
            self.db.set_setting("paused", "1")
            self._freeze(self.position())
            await self.output.pause()
        self.hub.changed()

    async def resume(self) -> None:
        async with self.lock:
            self.paused = False
            self.notice = ""
            self._failures = 0
            self.db.set_setting("paused", "0")
            if self.now is not None and self.output.ready():
                await self._play_current()
        self.hub.changed()
        await self.kick()

    # ------------------------------------------------------------------ engine

    def _ranked(self) -> list[sqlite3.Row]:
        return self.db.all(
            "SELECT q.id, q.video_id, q.added_by, q.added_at, t.cache_status, t.duration_s, "
            "  (SELECT COALESCE(SUM(v.value), 0) FROM votes v WHERE v.item_id = q.id) AS score, "
            "  (SELECT COUNT(*) FROM votes v WHERE v.item_id = q.id AND v.value > 0) AS ups, "
            "  (SELECT COUNT(*) FROM votes v WHERE v.item_id = q.id AND v.value < 0) AS downs "
            "FROM queue_items q JOIN tracks t ON t.video_id = q.video_id "
            "WHERE q.status = 'queued' "
            "ORDER BY (q.added_by = ?) ASC, score DESC, q.added_at ASC, q.id ASC",
            (AUTODJ,),
        )

    async def kick(self) -> None:
        """Reconcile: start the next song if possible, keep downloads ahead."""
        async with self.lock:
            await self._kick_locked()

    async def _kick_locked(self) -> None:
        ranked = self._ranked()
        for row in ranked[:PREFETCH_DEPTH]:
            self.cache.ensure(row["video_id"])
        if self.now is not None and not self.paused and self._airplay_missing_current():
            # AirPlay became ready (speakers ticked, OwnTone back) while a song was
            # current but never handed over: start it where it stands.
            await self._play_current()
            self.hub.changed()
            return
        if self.now is not None or self.paused:
            return
        if not ranked and self.cfg.autodj and self.db.get_setting("autodj", "1") == "1":
            if self._queue_autodj():
                ranked = self._ranked()
                for row in ranked[:1]:
                    self.cache.ensure(row["video_id"])
        if not self.output.ready():
            return
        nxt = next((r for r in ranked if r["cache_status"] == "ready"), None)
        if nxt is None:
            return
        self.seq += 1
        self.now = NowPlaying(
            item_id=int(nxt["id"]),
            video_id=str(nxt["video_id"]),
            seq=self.seq,
            duration_s=int(nxt["duration_s"]),
        )
        self._set_status(self.now.item_id, "playing")
        self.db.run("UPDATE queue_items SET finished_at = NULL WHERE id = ?", (self.now.item_id,))
        self._freeze(0.0)
        await self._play_current()
        self.hub.changed()

    def _airplay_missing_current(self) -> bool:
        ot = self.owntone
        return (
            self.now is not None
            and self.output_mode == "airplay"
            and ot is not None
            and ot.ready()
            and ot.handed_seq != self.now.seq
        )

    async def _play_current(self) -> None:
        now = self.now
        if now is None:
            return
        position = self._pos_base
        try:
            await self.output.start(PlayRequest(now.seq, now.video_id, now.duration_s, position))
        except Exception as exc:
            log.warning("output failed to start %s: %s", now.video_id, exc)
            self._freeze(position)
            self.paused = True
            self.notice = f"Couldn't start playback: {str(exc)[:120]}"
            return
        # Outputs start within a moment; heartbeats / polling correct any drift.
        self._run_from(position)

    async def _finish(self, status: str) -> None:
        """End the current song (lock held)."""
        now = self.now
        if now is None:
            return
        self.now = None
        self._freeze(0.0)
        self._set_status(now.item_id, status)
        if status == "played":
            self._failures = 0
            self.db.run(
                "UPDATE tracks SET play_count = play_count + 1, last_played_at = ? "
                "WHERE video_id = ?",
                (self.clock(), now.video_id),
            )
        if status in ("skipped", "failed"):
            with contextlib.suppress(Exception):
                await self.output.stop()

    def _queue_autodj(self) -> bool:
        recent = [
            r["video_id"]
            for r in self.db.all(
                "SELECT video_id FROM queue_items WHERE status IN ('played', 'skipped', 'playing') "
                "ORDER BY COALESCE(finished_at, added_at) DESC, id DESC LIMIT ?",
                (AUTODJ_RECENT_EXCLUDE,),
            )
        ]
        pool = self.db.all(
            "SELECT video_id FROM tracks WHERE play_count > 0 AND autodj_banned = 0 "
            "AND cache_status != 'failed'"
        )
        choices = [r["video_id"] for r in pool if r["video_id"] not in recent]
        if not choices:
            choices = [r["video_id"] for r in pool if r["video_id"] != (recent or [None])[0]]
        if not choices:
            return False
        pick = random.choice(choices)  # noqa: S311 - not security sensitive
        self.db.run(
            "INSERT INTO queue_items (video_id, added_by, added_at, status) "
            "VALUES (?, ?, ?, 'queued')",
            (pick, AUTODJ, self.clock()),
        )
        return True

    # ------------------------------------------------------------------ callbacks

    async def _on_cache_ready(self, video_id: str) -> None:
        self.hub.changed()
        await self.kick()

    async def _on_cache_failed(self, video_id: str, message: str) -> None:
        async with self.lock:
            rows = self.db.all(
                "SELECT id, added_by FROM queue_items WHERE video_id = ? AND status = 'queued'",
                (video_id,),
            )
            title_row = self.db.one("SELECT title FROM tracks WHERE video_id = ?", (video_id,))
            for row in rows:
                self._set_status(int(row["id"]), "failed")
                if row["added_by"] != AUTODJ:
                    title = title_row["title"] if title_row else video_id
                    self.hub.toast(f"Couldn't get “{title}”: {message}", to=row["added_by"])
        self.hub.changed()
        await self.kick()

    async def _on_output_ended(self, seq: int) -> None:
        async with self.lock:
            if self.now is None or self.now.seq != seq:
                return
            await self._finish("played")
        self.hub.changed()
        await self.kick()

    async def _on_output_interrupted(self, seq: int, position: float, reason: str) -> None:
        async with self.lock:
            if self.now is None or self.now.seq != seq:
                return
            self._failures += 1
            if self._failures >= MAX_CONSECUTIVE_FAILURES:
                self.paused = True
                self.db.set_setting("paused", "1")
                self._freeze(position)
                self.notice = f"Paused: {reason}. Press play to try again."
            else:
                # Try the same song again from where it stopped.
                self._freeze(position)
                self.notice = f"{reason}; retrying."
                await self._play_current()
        self.hub.changed()

    def _on_output_progress(self, seq: int, position: float) -> None:
        if self.now is not None and self.now.seq == seq and not self.paused:
            if abs(self.position() - position) > 2:
                self._run_from(position)
            # Don't reset the failure count here: a speaker that keeps dropping out
            # mid-song must eventually pause the party (only a finished song resets it).
            self.notice = ""

    def _on_devices_changed(self) -> None:
        self.hub.changed()
        task = asyncio.get_running_loop().create_task(self.kick())
        self._background.add(task)  # keep a reference so it isn't garbage-collected
        task.add_done_callback(self._background.discard)

    # ------------------------------------------------------------------ browser speaker

    async def claim_speaker(self, email: str, name: str) -> str:
        token = self.browser.claim(email, name)
        async with self.lock:
            # A fresh speaker picks the song up where it left off.
            if self.now is not None:
                self._freeze(self.position())
                if not self.paused and self.output_mode == "browser":
                    self._run_from(self._pos_base)
        self.hub.changed()
        await self.kick()
        return token

    def release_speaker(self, token: str) -> None:
        if self.browser.valid(token):
            self._freeze(self.position())
            self.browser.release(token)
            self.hub.changed()

    def speaker_heartbeat(self, token: str, seq: int, position: float, playing: bool) -> bool:
        if not self.browser.heartbeat(token):
            return False
        now = self.now
        if now is not None and now.seq == seq and self.output_mode == "browser" and not self.paused:
            if playing and abs(self.position() - position) > 2:
                self._run_from(position)
        return True

    async def speaker_ended(self, token: str, seq: int) -> None:
        if self.browser.valid(token) and self.output_mode == "browser":
            await self._on_output_ended(seq)

    async def speaker_error(self, token: str, seq: int, message: str) -> None:
        if not (self.browser.valid(token) and self.output_mode == "browser"):
            return
        async with self.lock:
            if self.now is None or self.now.seq != seq:
                return
            log.warning("speaker could not play %s: %s", self.now.video_id, message[:200])
            await self._finish("failed")
        self.hub.toast("The speaker couldn't play that song; skipped it.")
        self.hub.changed()
        await self.kick()

    async def _watch_speaker(self) -> None:
        was_ready = self.browser.ready()
        while True:
            await asyncio.sleep(2)
            ready = self.browser.ready()
            if was_ready and not ready and self.output_mode == "browser":
                async with self.lock:
                    self._freeze(self.position())
                self.hub.changed()
            was_ready = ready

    # ------------------------------------------------------------------ views

    def status(self) -> tuple[str, str]:
        if self.paused:
            return "paused", self.notice or "Paused."
        if not self.output.ready():
            return "waiting", self.output.not_ready_reason()
        if self.now is not None:
            return "playing", self.notice
        if self._ranked():
            return "loading", "Getting the next song ready…"
        return "idle", "The queue is empty. Add a song!"

    def state_for(self, email: str, is_admin: bool) -> dict[str, Any]:
        names = self._names()
        status, status_text = self.status()
        now_view = None
        if self.now is not None:
            row = self.db.one(
                "SELECT q.added_by, t.title, t.channel, t.duration_s FROM queue_items q "
                "JOIN tracks t ON t.video_id = q.video_id WHERE q.id = ?",
                (self.now.item_id,),
            )
            if row:
                skip_voters = {
                    r["email"]
                    for r in self.db.all(
                        "SELECT email FROM skip_votes WHERE item_id = ?", (self.now.item_id,)
                    )
                }
                now_view = {
                    "item_id": self.now.item_id,
                    "video_id": self.now.video_id,
                    "seq": self.now.seq,
                    "title": row["title"],
                    "channel": row["channel"],
                    "duration_s": row["duration_s"],
                    "thumbnail": thumbnail_url(self.now.video_id),
                    "added_by": names.get(row["added_by"], display_name(row["added_by"], None)),
                    "mine": row["added_by"] == email,
                    "is_autodj": row["added_by"] == AUTODJ,
                    "position_s": round(self.position(), 1),
                    "skip_votes": len(skip_voters),
                    "skip_needed": self.skip_needed(),
                    "i_voted_skip": email in skip_voters,
                    "can_skip_now": is_admin or row["added_by"] == email,
                }
        my_votes = {
            int(r["item_id"]): int(r["value"])
            for r in self.db.all("SELECT item_id, value FROM votes WHERE email = ?", (email,))
        }
        queue = []
        for r in self._ranked():
            track = self.db.one(
                "SELECT title, channel FROM tracks WHERE video_id = ?", (r["video_id"],)
            )
            queue.append(
                {
                    "item_id": r["id"],
                    "video_id": r["video_id"],
                    "title": track["title"] if track else r["video_id"],
                    "channel": track["channel"] if track else "",
                    "duration_s": r["duration_s"],
                    "thumbnail": thumbnail_url(r["video_id"]),
                    "added_by": names.get(r["added_by"], display_name(r["added_by"], None)),
                    "mine": r["added_by"] == email,
                    "is_autodj": r["added_by"] == AUTODJ,
                    "score": r["score"],
                    "ups": r["ups"],
                    "downs": r["downs"],
                    "my_vote": my_votes.get(int(r["id"]), 0),
                    "ready": r["cache_status"] == "ready",
                    "can_remove": is_admin or r["added_by"] in (email, AUTODJ),
                }
            )
        me_row = self.db.one("SELECT nickname FROM users WHERE email = ?", (email,))
        nickname = me_row["nickname"] if me_row else None
        output: dict[str, Any] = {
            "mode": self.output_mode,
            "airplay_available": self.owntone is not None,
            "speaker": self.browser.speaker(),
            "ready": self.output.ready(),
        }
        if self.owntone is not None:
            output["airplay"] = {
                "reachable": self.owntone.reachable,
                "devices": [d.as_dict() for d in self.owntone.devices],
            }
        return {
            "me": {
                "email": email,
                "name": display_name(email, nickname),
                "nickname": nickname or "",
                "is_admin": is_admin,
            },
            "status": status,
            "status_text": status_text,
            "paused": self.paused,
            "now": now_view,
            "queue": queue,
            "watchlist": self._watchlist(email, is_admin, names),
            "output": output,
            "listeners": self.active_listeners(),
            "settings": {
                "max_minutes": self.cfg.max_minutes,
                "max_per_person": self.cfg.max_per_person,
                "autodj": self.cfg.autodj and self.db.get_setting("autodj", "1") == "1",
            },
        }

    def history(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT t.video_id, t.title, t.channel, t.duration_s, t.play_count, t.autodj_banned, "
            "MAX(q.finished_at) AS last FROM queue_items q "
            "JOIN tracks t ON t.video_id = q.video_id "
            "WHERE q.status IN ('played', 'skipped') GROUP BY t.video_id "
            "ORDER BY last DESC LIMIT ?",
            (limit,),
        )
        return [
            {
                "video_id": r["video_id"],
                "title": r["title"],
                "channel": r["channel"],
                "duration_s": r["duration_s"],
                "play_count": r["play_count"],
                "autodj_banned": bool(r["autodj_banned"]),
                "thumbnail": thumbnail_url(r["video_id"]),
            }
            for r in rows
        ]

    def set_autodj(self, enabled: bool) -> None:
        self.db.set_setting("autodj", "1" if enabled else "0")
        if not enabled:
            self.db.run(
                "UPDATE queue_items SET status = 'removed', finished_at = ? "
                "WHERE added_by = ? AND status = 'queued'",
                (self.clock(), AUTODJ),
            )
        self.hub.changed()
