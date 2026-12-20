"""HTTP surface: the family-facing app (behind the SSO gateway) and the internal
audio endpoint OwnTone fetches from (never exposed through the gateway).

No `from __future__ import annotations` here: endpoint parameters use aliases
(`Me`, `Admin`) defined inside create_app, and FastAPI must see them as real
objects. Python 3.14's deferred annotations keep that closure scope; string
annotations would silently turn them into query parameters (422 everywhere).
"""

import asyncio
import ipaddress
import json
import logging
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Config
from .db import Database, adopt_legacy_db
from .events import Hub
from .jukebox import Jukebox, JukeboxError, display_name
from .outputs import OwnToneOutput, verify_audio
from .youtube import (
    VIDEO_ID,
    VideoInfo,
    YouTubeClient,
    YouTubeError,
    YtDlpClient,
    is_single_song,
    parse_extractor_args,
    parse_video_id,
    parse_video_link,
)

log = logging.getLogger(__name__)

CSP = (
    "default-src 'self'; img-src 'self' https://i.ytimg.com data:; media-src 'self'; "
    "style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@dataclass(frozen=True)
class Identity:
    email: str
    is_admin: bool


class TokenBucket:
    """Per-key rate limit: `burst` requests, refilled at `rate` per second."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic):
        self.rate = rate
        self.burst = burst
        self.clock = clock
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str) -> bool:
        now = self.clock()
        tokens, last = self._state.get(key, (float(self.burst), now))
        tokens = min(float(self.burst), tokens + (now - last) * self.rate)
        if tokens < 1:
            self._state[key] = (tokens, now)
            return False
        self._state[key] = (tokens - 1, now)
        if len(self._state) > 10_000:
            self._state.clear()
        return True


# ---------------------------------------------------------------- request models


class AddBody(BaseModel):
    video_id: str = Field(min_length=11, max_length=11)


class WatchlistBody(BaseModel):
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    video_id: str | None = Field(default=None, min_length=11, max_length=11)
    is_short: bool = False


class ItemModeBody(BaseModel):
    mode: Literal["song", "video", "both"]
    is_short: bool = False


class WatchedBody(BaseModel):
    watched: bool


class VoteBody(BaseModel):
    value: Literal[-1, 0, 1]


class NicknameBody(BaseModel):
    nickname: str = Field(max_length=40)


class OutputBody(BaseModel):
    mode: str
    speakers: list[str] | None = None


class VolumeBody(BaseModel):
    volume: int = Field(ge=0, le=100)


class PinBody(BaseModel):
    pin: str = Field(pattern=r"^[0-9]{4}$")


class SpeakerBody(BaseModel):
    token: str = Field(max_length=64)
    seq: int = 0
    position: float = 0.0
    playing: bool = False
    message: str = Field(default="", max_length=300)


class ToggleBody(BaseModel):
    enabled: bool


# ---------------------------------------------------------------- app factory


@dataclass
class Services:
    cfg: Config
    db: Database
    hub: Hub
    jukebox: Jukebox
    http: httpx.AsyncClient | None


def build_services(
    cfg: Config,
    yt: YouTubeClient | None = None,
    owntone_transport: httpx.AsyncBaseTransport | None = None,
) -> Services:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    if adopt_legacy_db(cfg.db_path):
        log.info("adopted the database left by the pre-rename app (yofun.sqlite)")
    db = Database(cfg.db_path)
    db.migrate()
    hub = Hub()
    client = None
    owntone = None
    if cfg.airplay_enabled:
        client = httpx.AsyncClient(timeout=10.0, transport=owntone_transport)
        owntone = OwnToneOutput(
            base_url=cfg.owntone_url,
            audio_base_url=cfg.audio_base_url,
            secret=cfg.internal_secret,
            client=client,
        )
    if yt is None:
        yt = YtDlpClient(
            sponsorblock=cfg.sponsorblock,
            js_runtime=cfg.js_runtime,
            cookies_file=_writable_cookies(cfg),
            extractor_args=parse_extractor_args(cfg.ytdlp_extractor_args),
        )
    jukebox = Jukebox(cfg, db, yt, hub, owntone)
    return Services(cfg, db, hub, jukebox, client)


def _writable_cookies(cfg: Config) -> Path | None:
    """yt-dlp rewrites its cookie jar, so work on a private copy of the (read-only) file."""
    if cfg.ytdlp_cookies is None:
        return None
    copy = Path(tempfile.gettempdir()) / "jukebox-cookies.txt"
    shutil.copyfile(cfg.ytdlp_cookies, copy)
    copy.chmod(0o600)
    return copy


def create_app(services: Services, *, manage_lifecycle: bool = True) -> FastAPI:
    cfg, hub, jukebox = services.cfg, services.hub, services.jukebox
    search_limit = TokenBucket(rate=1.0, burst=8)
    write_limit = TokenBucket(rate=3.0, burst=20)
    search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if manage_lifecycle:
            await jukebox.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await jukebox.close()
                if services.http is not None:
                    await services.http.aclose()

    app = FastAPI(
        title="jukebox", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    # ------------------------------------------------------------ middleware

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if cfg.trusted_proxies and request.url.path != "/healthz":
            # Identity headers are only meaningful from the gateway. Anything else
            # that can reach this port (e.g. OwnTone on the audio network) is refused.
            peer = request.client.host if request.client else ""
            if not _peer_in(peer, cfg.trusted_proxies):
                return JSONResponse({"error": "requests must come through the gateway"}, 403)
        if request.method in UNSAFE_METHODS:
            # JSON-only writes force a CORS preflight that no other origin can pass,
            # and a present Origin must be this site (SSO cookies are shared across
            # *.binolabs.com, so "same-site" is not enough).
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse({"error": "JSON body required"}, status_code=415)
            origin = request.headers.get("origin")
            if origin:
                host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
                allowed = {f"https://{host}", f"http://{host}"}
                if origin not in allowed:
                    return JSONResponse({"error": "cross-origin request refused"}, 403)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(JukeboxError)
    async def jukebox_error(_: Request, exc: JukeboxError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)

    @app.exception_handler(YouTubeError)
    async def youtube_error(_: Request, exc: YouTubeError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=502)

    # ------------------------------------------------------------ identity

    def identity(request: Request) -> Identity:
        if cfg.auth_mode == "dev":
            return Identity(cfg.dev_email, True)
        email = request.headers.get("x-auth-email", "").strip().lower()
        if not email or "@" not in email:
            raise HTTPException(401, "not signed in")
        if cfg.allowed_emails and email not in cfg.allowed_emails:
            raise HTTPException(403, "not allowed")
        roles = {r.strip() for r in request.headers.get("x-auth-roles", "").split(",")}
        return Identity(email, "admin" in roles or email in cfg.admin_emails)

    Me = Annotated[Identity, Depends(identity)]

    def admin(me: Me) -> Identity:
        if not me.is_admin:
            raise HTTPException(403, "admins only")
        return me

    Admin = Annotated[Identity, Depends(admin)]

    def limited(bucket: TokenBucket, me: Identity) -> None:
        if not bucket.allow(me.email):
            raise HTTPException(429, "slow down a little")

    # ------------------------------------------------------------ pages

    static_dir = resources.files("jukebox") / "static"

    @app.get("/", include_in_schema=False)
    async def index(me: Me) -> FileResponse:
        jukebox.touch(me.email)
        return FileResponse(str(static_dir / "index.html"), headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "status": jukebox.status()[0]}

    # ------------------------------------------------------------ state

    @app.get("/api/state")
    async def state(me: Me) -> dict[str, Any]:
        jukebox.touch(me.email)
        return jukebox.state_for(me.email, me.is_admin)

    @app.get("/api/events")
    async def events(request: Request, me: Me) -> StreamingResponse:
        jukebox.touch(me.email)

        async def stream() -> AsyncIterator[str]:
            async with hub.subscribe() as queue:
                yield _sse("state", jukebox.state_for(me.email, me.is_admin))
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=20)
                    except TimeoutError:
                        if await request.is_disconnected():
                            return
                        jukebox.touch(me.email)
                        # Periodic refresh keeps listener counts and positions honest.
                        yield _sse("state", jukebox.state_for(me.email, me.is_admin))
                        continue
                    if event is None:
                        yield _sse("state", jukebox.state_for(me.email, me.is_admin))
                    elif event.get("to") in (None, me.email):
                        yield _sse("toast", {"message": event["message"]})

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/history")
    async def history(me: Me) -> dict[str, Any]:
        return {"items": jukebox.history()}

    # ------------------------------------------------------------ watchlist

    @app.post("/api/watchlist")
    async def add_video(body: WatchlistBody, me: Me) -> dict[str, Any]:
        limited(search_limit, me)
        if body.url is not None:
            link = parse_video_link(body.url)
            if link is None:
                raise HTTPException(422, "Paste a YouTube video or Shorts link.")
            video_id, is_short = link
        elif body.video_id is not None and VIDEO_ID.match(body.video_id):
            video_id, is_short = body.video_id, body.is_short
        else:
            raise HTTPException(422, "Paste a YouTube video or Shorts link.")
        info = _search_hit(search_cache, video_id)
        return await jukebox.add_video(me.email, video_id, is_short, info=info)

    @app.post("/api/items/{video_id}/mode")
    async def set_item_mode(video_id: str, body: ItemModeBody, me: Me) -> dict[str, Any]:
        limited(write_limit, me)
        if not VIDEO_ID.match(video_id):
            raise HTTPException(422, "bad video id")
        info = _search_hit(search_cache, video_id)
        return await jukebox.set_item_mode(
            me.email,
            me.is_admin,
            video_id,
            body.mode,
            is_short=body.is_short,
            info=info,
        )

    @app.post("/api/watchlist/{item_id}/vote")
    async def vote_video(item_id: int, body: VoteBody, me: Me) -> dict[str, bool]:
        limited(write_limit, me)
        jukebox.vote_video(me.email, item_id, body.value)
        return {"ok": True}

    @app.post("/api/watchlist/{item_id}/watched")
    async def watched(item_id: int, body: WatchedBody, me: Me) -> dict[str, bool]:
        limited(write_limit, me)
        jukebox.set_watched(item_id, body.watched)
        return {"ok": True}

    @app.delete("/api/watchlist/{item_id}")
    async def remove_video(item_id: int, me: Me) -> dict[str, bool]:
        limited(write_limit, me)
        jukebox.remove_video(me.email, item_id, me.is_admin)
        return {"ok": True}

    # ------------------------------------------------------------ search & queue

    @app.get("/api/search")
    async def search(q: str, me: Me) -> dict[str, Any]:
        q = " ".join(q.split())[:200]
        if not q:
            return {"results": []}
        limited(search_limit, me)
        link = parse_video_link(q)
        video_id = link[0] if link else parse_video_id(q)
        is_short = link[1] if link else False
        if video_id:
            info = jukebox.known_track(video_id) or await services.jukebox.yt.lookup(video_id)
            item = info.as_dict()
            item["is_short"] = is_short
            return {"results": [item]}
        key = q.lower()
        hit = search_cache.get(key)
        if hit and hit[0] > time.monotonic():
            return {"results": hit[1]}
        # Ask for extra so dropping compilations and over-long videos still
        # leaves a full page of songs.
        found = await services.jukebox.yt.search(q, cfg.search_results * 2)
        max_s = cfg.max_minutes * 60
        results = [i.as_dict() for i in found if is_single_song(i, max_s)][: cfg.search_results]
        if len(search_cache) > 500:
            search_cache.clear()
        search_cache[key] = (time.monotonic() + 600, results)
        return {"results": results}

    @app.post("/api/queue")
    async def add(body: AddBody, me: Me) -> dict[str, Any]:
        limited(write_limit, me)
        if not VIDEO_ID.match(body.video_id):
            raise HTTPException(422, "bad video id")
        info = _search_hit(search_cache, body.video_id) or jukebox.known_track(body.video_id)
        if info is None:
            info = await services.jukebox.yt.lookup(body.video_id)
        return await jukebox.add(me.email, info)

    @app.post("/api/queue/{item_id}/vote")
    async def vote(item_id: int, body: VoteBody, me: Me) -> dict[str, bool]:
        limited(write_limit, me)
        jukebox.vote(me.email, item_id, body.value)
        return {"ok": True}

    @app.delete("/api/queue/{item_id}")
    async def remove(item_id: int, me: Me) -> dict[str, bool]:
        jukebox.remove(me.email, item_id, me.is_admin)
        return {"ok": True}

    @app.post("/api/skip")
    async def skip(me: Me) -> dict[str, Any]:
        limited(write_limit, me)
        return await jukebox.skip(me.email, me.is_admin)

    @app.post("/api/me")
    async def set_me(body: NicknameBody, me: Me) -> dict[str, str]:
        jukebox.set_nickname(me.email, body.nickname)
        return {"name": display_name(me.email, body.nickname.strip() or None)}

    # ------------------------------------------------------------ admin controls

    @app.post("/api/player/pause")
    async def pause(me: Admin) -> dict[str, bool]:
        await jukebox.pause()
        return {"ok": True}

    @app.post("/api/player/resume")
    async def resume(me: Admin) -> dict[str, bool]:
        await jukebox.resume()
        return {"ok": True}

    @app.post("/api/tracks/{video_id}/autodj")
    async def autodj_track(video_id: str, body: ToggleBody, me: Admin) -> dict[str, bool]:
        if not VIDEO_ID.match(video_id):
            raise HTTPException(422, "bad video id")
        jukebox.ban(video_id, banned=not body.enabled)
        return {"ok": True}

    @app.post("/api/settings/autodj")
    async def autodj(body: ToggleBody, me: Admin) -> dict[str, bool]:
        jukebox.set_autodj(body.enabled)
        await jukebox.kick()
        return {"ok": True}

    @app.post("/api/output")
    async def set_output(body: OutputBody, me: Admin) -> dict[str, bool]:
        if body.speakers is not None:
            if jukebox.owntone is None:
                raise HTTPException(409, "AirPlay is not configured on this server")
            try:
                await jukebox.owntone.select(body.speakers)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(502, f"AirPlay service error: {exc}") from exc
        await jukebox.set_output_mode(body.mode)
        hub.changed()
        await jukebox.kick()
        return {"ok": True}

    @app.post("/api/output/airplay/refresh")
    async def refresh(me: Admin) -> dict[str, Any]:
        owntone = _require_owntone(jukebox)
        try:
            devices = await owntone.refresh_devices()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"AirPlay service error: {exc}") from exc
        hub.changed()
        return {"devices": [d.as_dict() for d in devices]}

    @app.post("/api/output/airplay/{output_id}/volume")
    async def volume(output_id: str, body: VolumeBody, me: Admin) -> dict[str, bool]:
        owntone = _require_owntone(jukebox)
        try:
            await owntone.set_volume(output_id, body.volume)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"AirPlay service error: {exc}") from exc
        hub.changed()
        return {"ok": True}

    @app.post("/api/output/airplay/{output_id}/pin")
    async def pin(output_id: str, body: PinBody, me: Admin) -> dict[str, bool]:
        owntone = _require_owntone(jukebox)
        try:
            await owntone.send_pin(output_id, body.pin)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"AirPlay service error: {exc}") from exc
        hub.changed()
        return {"ok": True}

    # ------------------------------------------------------------ browser speaker

    @app.post("/api/speaker/claim")
    async def claim(me: Admin) -> dict[str, str]:
        if jukebox.output_mode != "browser":
            raise HTTPException(409, "Switch the output to 'This browser' first.")
        name = jukebox.state_for(me.email, True)["me"]["name"]
        return {"token": await jukebox.claim_speaker(me.email, name)}

    @app.post("/api/speaker/heartbeat")
    async def heartbeat(body: SpeakerBody, me: Admin) -> dict[str, bool]:
        ok = jukebox.speaker_heartbeat(body.token, body.seq, body.position, body.playing)
        if not ok:
            raise HTTPException(409, "another device took over as the speaker")
        return {"ok": True}

    @app.post("/api/speaker/ended")
    async def ended(body: SpeakerBody, me: Admin) -> dict[str, bool]:
        await jukebox.speaker_ended(body.token, body.seq)
        return {"ok": True}

    @app.post("/api/speaker/error")
    async def speaker_error(body: SpeakerBody, me: Admin) -> dict[str, bool]:
        await jukebox.speaker_error(body.token, body.seq, body.message)
        return {"ok": True}

    @app.post("/api/speaker/release")
    async def release(body: SpeakerBody, me: Admin) -> dict[str, bool]:
        jukebox.release_speaker(body.token)
        return {"ok": True}

    @app.get("/api/audio/{video_id}")
    async def audio(video_id: str, me: Me) -> FileResponse:
        if not VIDEO_ID.match(video_id):
            raise HTTPException(404)
        path = jukebox.cache.path_for(video_id)
        if path is None:
            raise HTTPException(404, "not downloaded yet")
        return FileResponse(
            path, media_type="audio/mp4", headers={"Cache-Control": "private, max-age=3600"}
        )

    return app


def create_internal_app(services: Services) -> FastAPI:
    """Only OwnTone talks to this (internal network); URLs are HMAC-signed anyway."""
    app = FastAPI(title="jukebox-internal", docs_url=None, redoc_url=None, openapi_url=None)
    jukebox, cfg = services.jukebox, services.cfg

    @app.get("/internal/audio/{name}")
    async def internal_audio(name: str, exp: int, sig: str) -> FileResponse:
        video_id = name.removesuffix(".m4a")
        if not VIDEO_ID.match(video_id):
            raise HTTPException(404)
        if not verify_audio(cfg.internal_secret, video_id, exp, sig, time.time()):
            raise HTTPException(403, "bad or expired signature")
        path = jukebox.cache.path_for(video_id)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, media_type="audio/mp4")

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    return app


def _require_owntone(jukebox: Jukebox) -> OwnToneOutput:
    if jukebox.owntone is None:
        raise HTTPException(409, "AirPlay is not configured on this server")
    return jukebox.owntone


def _search_hit(
    cache: dict[str, tuple[float, list[dict[str, Any]]]], video_id: str
) -> VideoInfo | None:
    for _, results in cache.values():
        for r in results:
            if r["video_id"] == video_id:
                return VideoInfo(r["video_id"], r["title"], r["channel"], int(r["duration_s"]))
    return None


def _peer_in(peer: str, nets: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]) -> bool:
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in nets)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
