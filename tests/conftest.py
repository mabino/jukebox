"""Shared fixtures: a fake YouTube, a fake OwnTone, and controllable clocks."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from jukebox.config import Config
from jukebox.youtube import VideoInfo, YouTubeError

FIXTURE_AUDIO = Path(__file__).parent / "fixtures" / "tone.m4a"


def vid(n: int) -> str:
    """Deterministic valid 11-character video ids."""
    return f"vid{n:08d}"


class FakeYouTube:
    def __init__(self) -> None:
        self.catalog: dict[str, VideoInfo] = {
            vid(i): VideoInfo(vid(i), f"Song {i}", f"Artist {i}", 180) for i in range(1, 30)
        }
        self.fail: set[str] = set()
        self.gate: asyncio.Event | None = None  # when set, downloads wait for it
        self.downloads: list[str] = []
        self.searches: list[str] = []

    async def search(self, query: str, limit: int) -> list[VideoInfo]:
        self.searches.append(query)
        return list(self.catalog.values())[:limit]

    async def lookup(self, video_id: str) -> VideoInfo:
        if video_id not in self.catalog:
            raise YouTubeError("could not load that video: unavailable")
        return self.catalog[video_id]

    async def download(self, video_id: str, dest_dir: Path) -> Path:
        self.downloads.append(video_id)
        if self.gate is not None:
            await self.gate.wait()
        if video_id in self.fail:
            raise YouTubeError("download failed: video unavailable")
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / f"{video_id}.m4a"
        out.write_bytes(FIXTURE_AUDIO.read_bytes())
        return out


class FakeOwnTone:
    """Just enough of OwnTone's JSON API, recorded for assertions."""

    def __init__(self) -> None:
        self.outputs: list[dict[str, Any]] = [
            {"id": "11", "name": "Kitchen", "type": "AirPlay 2", "selected": False, "volume": 40},
            {
                "id": "22",
                "name": "Den",
                "type": "AirPlay",
                "selected": False,
                "volume": 55,
                "needs_auth_key": True,
            },
        ]
        self.state = "stop"
        self.progress_ms = 0
        self.queue: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/api/outputs" and request.method == "GET":
            return httpx.Response(200, json={"outputs": self.outputs})
        if path == "/api/outputs/set":
            ids = set(json.loads(request.content)["outputs"])
            for o in self.outputs:
                o["selected"] = o["id"] in ids
            return httpx.Response(204)
        if path.startswith("/api/outputs/") and request.method == "PUT":
            body = json.loads(request.content)
            for o in self.outputs:
                if o["id"] == path.rsplit("/", 1)[1]:
                    if "volume" in body:
                        o["volume"] = body["volume"]
                    if "pin" in body:
                        o["needs_auth_key"] = False
            return httpx.Response(204)
        if path == "/api/player":
            return httpx.Response(
                200, json={"state": self.state, "item_progress_ms": self.progress_ms}
            )
        if path == "/api/queue/items/add":
            self.queue = [request.url.params["uris"]]
            self.state = "pause"  # buffering
            self.progress_ms = 0
            return httpx.Response(200, json={"count": 1})
        if path in ("/api/queue/clear",):
            self.queue = []
            return httpx.Response(204)
        if path == "/api/player/stop":
            self.state = "stop"
            return httpx.Response(204)
        if path == "/api/player/seek":
            self.progress_ms = int(request.url.params["position_ms"])
            return httpx.Response(204)
        return httpx.Response(404)


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def fake_yt() -> FakeYouTube:
    return FakeYouTube()


@pytest.fixture
def fake_owntone() -> FakeOwnTone:
    return FakeOwnTone()


@pytest.fixture
def make_config(tmp_path: Path) -> Callable[..., Config]:
    def make(**env: str) -> Config:
        base = {"JUKEBOX_DATA_DIR": str(tmp_path / "data"), "JUKEBOX_SPONSORBLOCK": "off"}
        return Config.from_env(base | env)

    return make


async def settle(rounds: int = 20) -> None:
    """Let background tasks (downloads, kicks) run to completion."""
    for _ in range(rounds):
        await asyncio.sleep(0)
