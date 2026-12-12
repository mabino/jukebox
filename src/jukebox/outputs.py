"""Where audio comes out: a browser "speaker" page, or AirPlay speakers via OwnTone.

The jukebox engine owns *what* is playing and its position; an output only
renders it. Outputs report back through the callbacks the engine registers:
ended(seq) when a track finishes, interrupted(seq, position, reason) when
playback stops early (so a dropped speaker pauses the party instead of
skipping through the whole queue).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

EndedCallback = Callable[[int], Awaitable[None]]
InterruptedCallback = Callable[[int, float, str], Awaitable[None]]
ProgressCallback = Callable[[int, float], None]

SPEAKER_LEASE_S = 20.0


@dataclass(frozen=True)
class PlayRequest:
    seq: int
    video_id: str
    duration_s: int
    position_s: float


class Output(Protocol):
    mode: str

    def ready(self) -> bool: ...

    def not_ready_reason(self) -> str: ...

    async def start(self, req: PlayRequest) -> None: ...

    async def pause(self) -> None: ...

    async def stop(self) -> None: ...


# --------------------------------------------------------------------------- browser


@dataclass
class SpeakerLease:
    token: str
    email: str
    name: str
    expires: float


class BrowserOutput:
    """One browser tab at a time is the speaker; it follows the broadcast state.

    The page claims a lease, heartbeats its playback position, and reports when
    a track ends. A newer claim takes over (the old tab sees it lost the lease).
    """

    mode = "browser"

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.lease: SpeakerLease | None = None

    def ready(self) -> bool:
        return self.lease is not None and self.lease.expires > self.clock()

    def not_ready_reason(self) -> str:
        return "No speaker: open the Speaker tab on the device connected to your speakers."

    def claim(self, email: str, name: str) -> str:
        token = secrets.token_urlsafe(18)
        self.lease = SpeakerLease(token, email, name, self.clock() + SPEAKER_LEASE_S)
        return token

    def valid(self, token: str) -> bool:
        lease = self.lease
        return (
            lease is not None
            and hmac.compare_digest(lease.token, token)
            and lease.expires > self.clock()
        )

    def heartbeat(self, token: str) -> bool:
        if not self.valid(token) or self.lease is None:
            return False
        self.lease.expires = self.clock() + SPEAKER_LEASE_S
        return True

    def release(self, token: str) -> None:
        if self.lease and hmac.compare_digest(self.lease.token, token):
            self.lease = None

    def speaker(self) -> dict[str, Any] | None:
        if not self.ready() or self.lease is None:
            return None
        return {"name": self.lease.name, "email": self.lease.email}

    async def start(self, req: PlayRequest) -> None:
        return None  # the speaker page reacts to the broadcast state

    async def pause(self) -> None:
        return None

    async def stop(self) -> None:
        return None


# --------------------------------------------------------------------------- OwnTone


def sign_audio(secret: str, video_id: str, expires: int) -> str:
    msg = f"{video_id}:{expires}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_audio(secret: str, video_id: str, expires: int, sig: str, now: float) -> bool:
    if expires < now:
        return False
    return hmac.compare_digest(sign_audio(secret, video_id, expires), sig)


@dataclass
class _Playing:
    req: PlayRequest
    started_at: float
    seen_playing: bool = False
    last_progress_s: float = 0.0


@dataclass
class AirplayDevice:
    id: str
    name: str
    type: str
    selected: bool
    volume: int
    needs_pin: bool
    has_password: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "selected": self.selected,
            "volume": self.volume,
            "needs_pin": self.needs_pin,
            "has_password": self.has_password,
        }


@dataclass
class OwnToneOutput:
    """Drives OwnTone's JSON API. OwnTone handles mDNS discovery and keeps every
    selected AirPlay speaker in sync; jukebox hands it one signed HTTP URL per
    track and polls the player to learn when the track ends.
    """

    base_url: str
    audio_base_url: str
    secret: str
    client: httpx.AsyncClient
    on_ended: EndedCallback | None = None
    on_interrupted: InterruptedCallback | None = None
    on_progress: ProgressCallback | None = None
    on_devices: Callable[[], None] | None = None
    poll_interval: float = 1.0
    start_timeout: float = 45.0
    clock: Callable[[], float] = time.monotonic
    mode: str = "airplay"
    devices: list[AirplayDevice] = field(default_factory=list)
    reachable: bool = False
    last_error: str = ""
    _playing: _Playing | None = None
    # The song OwnTone was last handed and not told to stop. Unlike _playing it
    # survives a natural end, so a kick racing the end report can't replay it.
    handed_seq: int | None = None
    _task: asyncio.Task[None] | None = None
    _op_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _background: set[asyncio.Task[None]] = field(default_factory=set)

    # -- lifecycle

    def start_polling(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._poll_loop(), name="owntone-poll")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    # -- Output protocol

    def ready(self) -> bool:
        return self.reachable and any(d.selected for d in self.devices)

    def not_ready_reason(self) -> str:
        if not self.reachable:
            return "AirPlay service (OwnTone) is not reachable."
        return "No AirPlay speakers selected: pick some in the Speakers tab."

    def audio_url(self, video_id: str, ttl_s: int = 6 * 3600) -> str:
        expires = int(time.time()) + ttl_s
        sig = sign_audio(self.secret, video_id, expires)
        return f"{self.audio_base_url}/internal/audio/{quote(video_id)}.m4a?exp={expires}&sig={sig}"

    async def start(self, req: PlayRequest) -> None:
        async with self._op_lock:
            self._playing = None
            await self._put("/api/player/stop")
            await self._put("/api/queue/clear")
            url = self.audio_url(req.video_id)
            await self._request(
                "POST",
                "/api/queue/items/add",
                params={"uris": url, "clear": "true", "playback": "start"},
            )
            self._playing = _Playing(req=req, started_at=self.clock())
            self.handed_seq = req.seq
        if req.position_s >= 2:
            task = asyncio.create_task(self._seek_when_playing(req.seq, req.position_s))
            self._background.add(task)  # keep a reference so it isn't garbage-collected
            task.add_done_callback(self._background.discard)

    async def pause(self) -> None:
        # Resume restarts from the engine's position (OwnTone's own pause/resume of
        # URL streams loses track of progress), so pausing is a stop.
        async with self._op_lock:
            self._playing = None
            self.handed_seq = None
            await self._put("/api/player/stop")

    async def stop(self) -> None:
        async with self._op_lock:
            self._playing = None
            self.handed_seq = None
            with contextlib.suppress(httpx.HTTPError):
                await self._put("/api/player/stop")
                await self._put("/api/queue/clear")

    # -- speaker management

    async def refresh_devices(self) -> list[AirplayDevice]:
        data = (await self._request("GET", "/api/outputs")).json()
        self.devices = [
            AirplayDevice(
                id=str(o.get("id")),
                name=str(o.get("name") or "?"),
                type=str(o.get("type") or ""),
                selected=bool(o.get("selected")),
                volume=int(o.get("volume") or 0),
                needs_pin=bool(o.get("needs_auth_key") or o.get("requires_auth")),
                has_password=bool(o.get("has_password")),
            )
            for o in data.get("outputs", [])
        ]
        self.reachable = True
        return self.devices

    async def select(self, ids: list[str]) -> None:
        known = {d.id for d in self.devices}
        unknown = set(ids) - known
        if unknown:
            raise ValueError(f"unknown speaker ids: {sorted(unknown)}")
        await self._request("PUT", "/api/outputs/set", json={"outputs": ids})
        await self.refresh_devices()

    async def set_volume(self, output_id: str, volume: int) -> None:
        await self._request("PUT", f"/api/outputs/{quote(output_id)}", json={"volume": volume})
        await self.refresh_devices()

    async def send_pin(self, output_id: str, pin: str) -> None:
        await self._request("PUT", f"/api/outputs/{quote(output_id)}", json={"pin": pin})
        await self.refresh_devices()

    # -- internals

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        resp = await self.client.request(method, self.base_url + path, **kw)
        resp.raise_for_status()
        return resp

    async def _put(self, path: str) -> None:
        await self._request("PUT", path)

    async def _seek_when_playing(self, seq: int, position_s: float) -> None:
        deadline = self.clock() + 15
        while self.clock() < deadline:
            await asyncio.sleep(0.5)
            cur = self._playing
            if cur is None or cur.req.seq != seq:
                return
            try:
                state = (await self._request("GET", "/api/player")).json()
            except httpx.HTTPError:
                continue
            if state.get("state") == "play":
                with contextlib.suppress(httpx.HTTPError):
                    await self._request(
                        "PUT", "/api/player/seek", params={"position_ms": int(position_s * 1000)}
                    )
                return

    async def _poll_loop(self) -> None:
        tick = 0
        while True:
            try:
                if tick % 5 == 0:
                    before = [d.as_dict() for d in self.devices]
                    was = self.reachable
                    await self.refresh_devices()
                    if (before != [d.as_dict() for d in self.devices] or not was) and (
                        self.on_devices
                    ):
                        self.on_devices()
                await self.poll_once()
                self.last_error = ""
            except httpx.HTTPError as exc:
                if self.reachable and self.on_devices:
                    self.reachable = False
                    self.on_devices()
                self.reachable = False
                self.last_error = str(exc)[:200]
                log.warning("OwnTone poll failed: %s", self.last_error)
            except Exception:
                log.exception("OwnTone poll crashed")
            tick += 1
            await asyncio.sleep(self.poll_interval)

    async def poll_once(self) -> None:
        cur = self._playing
        if cur is None:
            return
        state = (await self._request("GET", "/api/player")).json()
        if self._playing is not cur:  # a start/stop raced the request
            return
        player_state = state.get("state")
        progress_s = int(state.get("item_progress_ms") or 0) / 1000
        if player_state == "play":
            cur.seen_playing = True
            cur.last_progress_s = progress_s
            if self.on_progress:
                self.on_progress(cur.req.seq, progress_s)
            return
        if player_state == "pause":  # buffering on start
            if not cur.seen_playing and self.clock() - cur.started_at > self.start_timeout:
                await self._interrupt(cur, "the speakers never started playing")
            return
        # stopped
        if not cur.seen_playing:
            if self.clock() - cur.started_at > self.start_timeout:
                await self._interrupt(cur, "the speakers never started playing")
            return
        self._playing = None
        remaining = cur.req.duration_s - cur.last_progress_s
        if cur.req.duration_s and remaining > 10:
            if self.on_interrupted:
                await self.on_interrupted(
                    cur.req.seq, cur.last_progress_s, "AirPlay playback stopped unexpectedly"
                )
        elif self.on_ended:
            await self.on_ended(cur.req.seq)

    async def _interrupt(self, cur: _Playing, reason: str) -> None:
        self._playing = None
        if self.on_interrupted:
            await self.on_interrupted(cur.req.seq, cur.last_progress_s, reason)
