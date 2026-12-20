"""HTTP surface: identity from the gateway, admin gates, CSRF guard, audio serving."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import uvicorn

from jukebox.config import Config
from jukebox.outputs import sign_audio
from jukebox.web import Services, build_services, create_app, create_internal_app
from jukebox.youtube import VideoInfo

from .conftest import FakeOwnTone, FakeYouTube, settle, vid

HOST = "jukebox.example.test"
MEMBER = {"X-Auth-Email": "Kid@X.com", "X-Auth-Roles": "member"}
ADMIN = {"X-Auth-Email": "mom@x.com", "X-Auth-Roles": "founder,admin"}
JSON = {"Content-Type": "application/json"}


@pytest.fixture
async def services(
    make_config: Callable[..., Config], fake_yt: FakeYouTube, fake_owntone: FakeOwnTone
) -> AsyncIterator[Services]:
    cfg = make_config(
        JUKEBOX_OWNTONE_URL="http://owntone:3689",
        JUKEBOX_AUDIO_BASE_URL="http://jukebox:8081",
        JUKEBOX_INTERNAL_SECRET="s" * 40,
    )
    svc = build_services(
        cfg, yt=fake_yt, owntone_transport=httpx.MockTransport(fake_owntone.handler)
    )
    yield svc
    await svc.jukebox.cache.close()
    if svc.http:
        await svc.http.aclose()


@pytest.fixture
async def client(services: Services) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(services, manage_lifecycle=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"https://{HOST}") as c:
        yield c


async def test_requires_gateway_identity(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/state")).status_code == 401
    assert (await client.get("/")).status_code == 401
    assert (await client.get("/api/state", headers={"X-Auth-Email": "nope"})).status_code == 401
    r = await client.get("/api/state", headers=MEMBER)
    assert r.status_code == 200
    me = r.json()["me"]
    assert me == {"email": "kid@x.com", "name": "kid", "nickname": "", "is_admin": False}


async def test_allowlist_is_enforced_in_app_too(
    make_config: Callable[..., Config], fake_yt: FakeYouTube
) -> None:
    """Defense in depth: even a forged/misrouted identity must be on the list."""
    svc = build_services(make_config(JUKEBOX_ALLOWED_EMAILS="mom@x.com"), yt=fake_yt)
    app = create_app(svc, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://h") as c:
        assert (await c.get("/api/state", headers=MEMBER)).status_code == 403
        assert (await c.get("/api/state", headers=ADMIN)).status_code == 200


async def test_admin_role_from_gateway_or_env(
    make_config: Callable[..., Config], fake_yt: FakeYouTube, client: httpx.AsyncClient
) -> None:
    assert (await client.get("/api/state", headers=ADMIN)).json()["me"]["is_admin"]
    for path in ("/api/player/pause", "/api/speaker/claim", "/api/output"):
        r = await client.post(path, headers=MEMBER | JSON, json={"mode": "browser"})
        assert r.status_code == 403, path
    svc = build_services(make_config(JUKEBOX_ADMIN_EMAILS="kid@x.com"), yt=fake_yt)
    app = create_app(svc, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://h") as c:
        assert (await c.get("/api/state", headers=MEMBER)).json()["me"]["is_admin"]


async def test_only_the_gateway_may_assert_identity(
    make_config: Callable[..., Config], fake_yt: FakeYouTube
) -> None:
    """OwnTone shares a network with jukebox; it must not be able to forge X-Auth-Email."""
    svc = build_services(make_config(JUKEBOX_TRUSTED_PROXIES="10.77.10.0/28"), yt=fake_yt)
    app = create_app(svc, manage_lifecycle=False)
    for peer, expected in (("10.77.10.2", 200), ("10.77.11.3", 403), ("127.0.0.1", 403)):
        transport = httpx.ASGITransport(app=app, client=(peer, 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://h") as c:
            assert (await c.get("/api/state", headers=ADMIN)).status_code == expected, peer
            assert (await c.get("/healthz")).status_code == 200


async def test_dev_mode_identity(make_config: Callable[..., Config], fake_yt: FakeYouTube) -> None:
    svc = build_services(
        make_config(JUKEBOX_AUTH_MODE="dev", JUKEBOX_DEV_EMAIL="dev@local.test"), yt=fake_yt
    )
    app = create_app(svc, manage_lifecycle=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://h") as c:
        assert (await c.get("/api/state")).json()["me"]["email"] == "dev@local.test"


async def test_writes_must_be_same_origin_json(client: httpx.AsyncClient) -> None:
    # A form post (no preflight) is refused outright.
    r = await client.post("/api/skip", headers=MEMBER, data={"x": "1"})
    assert r.status_code == 415
    # So is JSON from another origin, including sibling subdomains sharing the SSO cookie.
    r = await client.post(
        "/api/skip", headers=MEMBER | JSON | {"Origin": "https://evil.binolabs.com"}, json={}
    )
    assert r.status_code == 403
    r = await client.post(
        "/api/skip", headers=MEMBER | JSON | {"Origin": f"https://{HOST}"}, json={}
    )
    assert r.status_code == 409  # allowed through; nothing is playing


async def test_security_headers(client: httpx.AsyncClient) -> None:
    r = await client.get("/", headers=MEMBER)
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "youtube.com" not in csp  # no YouTube player, scripts or frames anywhere
    assert r.headers["referrer-policy"] == "no-referrer"
    assert (await client.get("/api/state", headers=MEMBER)).headers["cache-control"] == "no-store"
    assert "yt.player" not in r.text.lower() and "youtube.com/iframe_api" not in r.text


async def test_search_add_vote_flow(client: httpx.AsyncClient, fake_yt: FakeYouTube) -> None:
    r = await client.get("/api/search", params={"q": "song"}, headers=MEMBER)
    assert r.status_code == 200
    first = r.json()["results"][0]
    assert first["thumbnail"].startswith("https://i.ytimg.com/vi/")
    # Repeated searches come from cache.
    await client.get("/api/search", params={"q": "SONG"}, headers=MEMBER)
    assert fake_yt.searches == ["song"]

    r = await client.post("/api/queue", headers=MEMBER | JSON, json={"video_id": first["video_id"]})
    assert r.status_code == 200 and not r.json()["already_queued"]
    item = r.json()["item_id"]
    r = await client.post("/api/queue", headers=ADMIN | JSON, json={"video_id": first["video_id"]})
    assert r.json() == {"item_id": item, "already_queued": True}
    queue = (await client.get("/api/state", headers=MEMBER)).json()["queue"]
    assert queue[0]["score"] == 2 and queue[0]["mine"]
    r = await client.post(f"/api/queue/{item}/vote", headers=ADMIN | JSON, json={"value": -1})
    assert r.status_code == 200
    r = await client.post(f"/api/queue/{item}/vote", headers=ADMIN | JSON, json={"value": 2})
    assert r.status_code == 422
    queue = (await client.get("/api/state", headers=ADMIN)).json()["queue"]
    assert (queue[0]["score"], queue[0]["my_vote"]) == (0, -1)

    # A pasted link is looked up directly.
    r = await client.get("/api/search", params={"q": f"https://youtu.be/{vid(5)}"}, headers=MEMBER)
    assert [x["video_id"] for x in r.json()["results"]] == [vid(5)]
    r = await client.get(
        "/api/search", params={"q": "https://youtu.be/zzzzzzzzzzz"}, headers=MEMBER
    )
    assert r.status_code == 502 and "unavailable" in r.json()["error"]


async def test_search_hides_compilations_and_overlong_videos(
    client: httpx.AsyncClient, fake_yt: FakeYouTube
) -> None:
    """Regression: an artist search listed "Greatest Hits Full Album" and other
    long mixes, which can't be queued (over the length limit) and aren't songs."""
    fake_yt.catalog = {
        vid(1): VideoInfo(vid(1), "Band - Song (Official Video)", "Band", 200),
        vid(2): VideoInfo(vid(2), "BAND ~ Greatest Hits Full Album 2024", "Fan", 1785),
        vid(3): VideoInfo(vid(3), "Band Playlist - best songs", "Fan", 600),
        vid(4): VideoInfo(vid(4), "Band documentary", "TV", 5321),
        vid(5): VideoInfo(vid(5), "Band - Song (Club Remix)", "Band", 260),
        vid(6): VideoInfo(vid(6), "2 Hours Non-Stop Band", "Fan", 700),
        vid(7): VideoInfo(vid(7), "Band live now", "Band", 0, is_live=True),
    }
    r = await client.get("/api/search", params={"q": "band"}, headers=MEMBER)
    assert [x["video_id"] for x in r.json()["results"]] == [vid(1), vid(5)]


async def test_bad_input_rejected(client: httpx.AsyncClient) -> None:
    r = await client.post("/api/queue", headers=MEMBER | JSON, json={"video_id": "../../etc/pa"})
    assert r.status_code == 422
    r = await client.post("/api/me", headers=MEMBER | JSON, json={"nickname": "x" * 41})
    assert r.status_code == 422
    r = await client.post("/api/output/airplay/11/pin", headers=ADMIN | JSON, json={"pin": "12ab"})
    assert r.status_code == 422
    r = await client.get("/api/audio/..%2F..%2Fetc", headers=MEMBER)
    assert r.status_code == 404


async def test_search_rate_limit(client: httpx.AsyncClient) -> None:
    codes = [
        (await client.get("/api/search", params={"q": f"q{i}"}, headers=MEMBER)).status_code
        for i in range(12)
    ]
    assert codes[:8] == [200] * 8
    assert 429 in codes[8:]


async def test_audio_supports_range_requests(client: httpx.AsyncClient, services: Services) -> None:
    await client.post("/api/queue", headers=MEMBER | JSON, json={"video_id": vid(1)})
    await settle()
    r = await client.get(f"/api/audio/{vid(1)}", headers=MEMBER | {"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert len(r.content) == 100
    assert r.headers["content-type"] == "audio/mp4"
    assert (await client.get(f"/api/audio/{vid(2)}", headers=MEMBER)).status_code == 404


async def test_internal_audio_needs_a_valid_signature(services: Services) -> None:
    app = create_internal_app(services)
    await services.jukebox.add("kid@x.com", services.jukebox.yt.catalog[vid(1)])  # type: ignore[attr-defined]
    await settle()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://i") as c:
        exp = int(time.time()) + 60
        sig = sign_audio("s" * 40, vid(1), exp)
        ok = await c.get(f"/internal/audio/{vid(1)}.m4a", params={"exp": exp, "sig": sig})
        assert ok.status_code == 200 and ok.content[:8]
        bad = await c.get(f"/internal/audio/{vid(1)}.m4a", params={"exp": exp, "sig": "0" * 64})
        assert bad.status_code == 403
        old = int(time.time()) - 1
        stale = await c.get(
            f"/internal/audio/{vid(1)}.m4a",
            params={"exp": old, "sig": sign_audio("s" * 40, vid(1), old)},
        )
        assert stale.status_code == 403


async def test_airplay_controls(client: httpx.AsyncClient, fake_owntone: FakeOwnTone) -> None:
    r = await client.post("/api/output/airplay/refresh", headers=ADMIN | JSON, json={})
    assert [d["name"] for d in r.json()["devices"]] == ["Kitchen", "Den"]
    r = await client.post(
        "/api/output", headers=ADMIN | JSON, json={"mode": "airplay", "speakers": ["11", "22"]}
    )
    assert r.status_code == 200
    assert all(o["selected"] for o in fake_owntone.outputs)
    r = await client.post(
        "/api/output", headers=ADMIN | JSON, json={"mode": "airplay", "speakers": ["99"]}
    )
    assert r.status_code == 422
    r = await client.post(
        "/api/output/airplay/11/volume", headers=ADMIN | JSON, json={"volume": 70}
    )
    assert r.status_code == 200 and fake_owntone.outputs[0]["volume"] == 70
    r = await client.post("/api/output/airplay/22/pin", headers=ADMIN | JSON, json={"pin": "1234"})
    assert r.status_code == 200
    state = (await client.get("/api/state", headers=MEMBER)).json()["output"]
    assert state["mode"] == "airplay"
    assert {d["name"]: d["needs_pin"] for d in state["airplay"]["devices"]} == {
        "Kitchen": False,
        "Den": False,
    }


async def test_browser_speaker_flow(client: httpx.AsyncClient) -> None:
    token = (await client.post("/api/speaker/claim", headers=ADMIN | JSON, json={})).json()["token"]
    await client.post("/api/queue", headers=MEMBER | JSON, json={"video_id": vid(1)})
    await settle()
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert state["status"] == "playing" and state["now"]["video_id"] == vid(1)
    assert state["output"]["speaker"]["email"] == "mom@x.com"
    seq = state["now"]["seq"]
    r = await client.post(
        "/api/speaker/heartbeat",
        headers=ADMIN | JSON,
        json={"token": "wrong", "seq": seq, "position": 1, "playing": True},
    )
    assert r.status_code == 409
    await client.post("/api/speaker/ended", headers=ADMIN | JSON, json={"token": token, "seq": seq})
    await settle()
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert state["now"] is None or state["now"]["seq"] != seq


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_events_stream_pushes_state_changes(services: Services) -> None:
    """SSE needs a real server: the ASGI test transport buffers whole responses."""
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(services, manage_lifecycle=False), port=port, log_level="error")
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        events: list[tuple[str, Any]] = []
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            async with c.stream("GET", "/api/events", headers=MEMBER) as resp:
                assert resp.headers["content-type"].startswith("text/event-stream")
                lines = resp.aiter_lines()
                event = ""
                async for line in lines:
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: "):
                        events.append((event, json.loads(line[6:])))
                        if len(events) == 1:
                            await services.jukebox.add(
                                "mom@x.com",
                                services.jukebox.yt.catalog[vid(1)],  # type: ignore[attr-defined]
                            )
                        elif any(e == "state" and d["queue"] for e, d in events):
                            break
        assert events[0][0] == "state" and events[0][1]["queue"] == []
        assert events[-1][1]["queue"][0]["video_id"] == vid(1)
    finally:
        server.should_exit = True
        await task


async def test_shared_watchlist_is_independent_of_music(
    client: httpx.AsyncClient, services: Services, fake_yt: FakeYouTube
) -> None:
    fake_yt.catalog[vid(1)] = VideoInfo(vid(1), "Full documentary", "TV", 5000)
    await client.post("/api/me", headers=MEMBER, json={"nickname": "Sam"})
    url = f"https://www.youtube.com/watch?v={vid(1)}&list=PL123&t=10"
    r = await client.post("/api/watchlist", headers=MEMBER, json={"url": url})
    assert r.status_code == 200 and not r.json()["already_saved"]
    first_id = r.json()["item_id"]
    short = f"https://m.youtube.com/shorts/{vid(2)}?si=abc"
    r = await client.post("/api/watchlist", headers=ADMIN, json={"url": short})
    second_id = r.json()["item_id"]
    state = (await client.get("/api/state", headers=ADMIN)).json()
    first, second = state["watchlist"]
    assert first["item_id"] == first_id and first["added_by"] == "Sam"
    assert first["duration_s"] == 5000 and not first["is_short"]
    assert first["title"] == "Full documentary" and first["channel"] == "TV"
    assert first["can_remove"] and not first["mine"] and first["my_vote"] == 0
    assert second["is_short"] and second["mine"] and second["score"] == 1

    # Share and watch URLs for the same Short count as one suggestion and one vote each.
    for url in (f"youtu.be/{vid(2)}?si=abc", f"youtube.com/watch?v={vid(2)}"):
        r = await client.post("/api/watchlist", headers=MEMBER, json={"url": url})
        assert r.json() == {"item_id": second_id, "already_saved": True}
    state = (await client.get("/api/state", headers=MEMBER)).json()
    second, first = state["watchlist"]
    assert second["item_id"] == second_id and second["score"] == 2 and second["my_vote"] == 1
    assert second["is_short"] and not second["can_remove"]
    assert first["mine"] and first["can_remove"]
    assert not state["queue"] and state["now"] is None
    assert not fake_yt.downloads and not fake_yt.searches
    assert services.db.all("SELECT * FROM tracks") == []
    assert services.jukebox.history() == []

    path = f"/api/watchlist/{second_id}/vote"
    assert (await client.post(path, headers=ADMIN, json={"value": -1})).status_code == 409
    for value in (-1, 0):
        assert (await client.post(path, headers=MEMBER, json={"value": value})).status_code == 200
        first, second = (await client.get("/api/state", headers=MEMBER)).json()["watchlist"]
        assert second["score"] == 1 + value and second["my_vote"] == value


async def test_watchlist_watched_restore_and_remove(client: httpx.AsyncClient) -> None:
    other = {"X-Auth-Email": "other@x.com"}
    body = {"url": f"https://youtu.be/{vid(1)}"}
    r = await client.post("/api/watchlist", headers=MEMBER, json=body)
    path = f"/api/watchlist/{r.json()['item_id']}"
    assert (await client.delete(path, headers=other | JSON)).status_code == 403
    for watched in (True, False):
        r = await client.post(path + "/watched", headers=other, json={"watched": watched})
        assert r.status_code == 200
        item = (await client.get("/api/state", headers=MEMBER)).json()["watchlist"][0]
        assert item["watched"] is watched
        if watched:
            assert (
                await client.post("/api/watchlist", headers=other, json=body)
            ).status_code == 409

    assert (await client.delete(path, headers=MEMBER | JSON)).status_code == 200
    assert (await client.delete(path, headers=MEMBER | JSON)).status_code == 404
    r = await client.post("/api/watchlist", headers=MEMBER, json=body)
    path = f"/api/watchlist/{r.json()['item_id']}"
    assert (await client.delete(path, headers=ADMIN | JSON)).status_code == 200
    assert (await client.get("/api/state", headers=other)).json()["watchlist"] == []


async def test_watchlist_requires_identity_and_valid_youtube_link(
    client: httpx.AsyncClient,
) -> None:
    path = "/api/watchlist"
    body = {"url": f"https://youtu.be/{vid(1)}"}
    assert (await client.post(path, json=body)).status_code == 401
    for url in (
        "cat videos",
        "https://www.youtube.com/playlist?list=PL123",
        f"https://youtube.com.example.org/shorts/{vid(1)}",
        f"ftp://youtu.be/{vid(1)}",
        f"https://youtu.be/{vid(1)}/extra",
        "https://www.youtube.com/shorts/invalid",
    ):
        r = await client.post(path, headers=MEMBER, json={"url": url})
        assert r.status_code == 422
    r = await client.post(path, headers=MEMBER, json={"url": f"https://youtu.be/{vid(123)}"})
    assert r.status_code == 502
    assert (await client.get("/api/state", headers=MEMBER)).json()["watchlist"] == []


async def test_concurrent_watchlist_additions_survive_restart(
    client: httpx.AsyncClient,
    services: Services,
    fake_yt: FakeYouTube,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both_looking_up = asyncio.Barrier(2)

    async def lookup(video_id: str) -> VideoInfo:
        await asyncio.wait_for(both_looking_up.wait(), timeout=2)
        return fake_yt.catalog[video_id]

    monkeypatch.setattr(fake_yt, "lookup", lookup)
    responses = await asyncio.gather(
        client.post("/api/watchlist", headers=ADMIN, json={"url": f"youtu.be/{vid(3)}"}),
        client.post("/api/watchlist", headers=MEMBER, json={"url": f"youtube.com/shorts/{vid(3)}"}),
    )
    assert {r.json()["already_saved"] for r in responses} == {True, False}
    assert responses[0].json()["item_id"] == responses[1].json()["item_id"]

    reopened = build_services(services.cfg, yt=fake_yt)
    try:
        (video,) = reopened.jukebox.state_for("kid@x.com", False)["watchlist"]
        assert video["video_id"] == vid(3) and video["score"] == 2 and video["my_vote"] == 1
    finally:
        reopened.db.close()
        if reopened.http:
            await reopened.http.aclose()


async def test_add_video_by_id_and_toggle_item_modes(
    client: httpx.AsyncClient, fake_yt: FakeYouTube
) -> None:
    """Verify Add as Both and post-add toggling between Song, Video, and Both."""
    other = {"X-Auth-Email": "other@x.com"}
    fake_yt.catalog[vid(1)] = VideoInfo(vid(1), "Normal track", "Band", 180)
    fake_yt.catalog[vid(2)] = VideoInfo(vid(2), "Hour doc", "TV", 3600)

    # Search by Shorts URL preserves is_short flag
    r = await client.get(
        "/api/search", headers=MEMBER, params={"q": f"https://youtube.com/shorts/{vid(1)}"}
    )
    assert r.status_code == 200
    assert r.json()["results"][0]["is_short"] is True

    # Add Video directly by video_id
    r = await client.post(
        "/api/watchlist", headers=MEMBER, json={"video_id": vid(1), "is_short": True}
    )
    assert r.status_code == 200 and not r.json()["already_saved"]

    # Toggle Video -> Both (adds to Playlist, keeps in Watchlist)
    r = await client.post(f"/api/items/{vid(1)}/mode", headers=MEMBER, json={"mode": "both"})
    assert r.status_code == 200
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert [q["video_id"] for q in state["queue"]] == [vid(1)]
    assert [w["video_id"] for w in state["watchlist"] if not w["watched"]] == [vid(1)]

    # Non-owner cannot drop someone else's Playlist song or Watchlist video via mode toggle
    assert (
        await client.post(f"/api/items/{vid(1)}/mode", headers=other, json={"mode": "video"})
    ).status_code == 403
    assert (
        await client.post(f"/api/items/{vid(1)}/mode", headers=other, json={"mode": "song"})
    ).status_code == 403

    # Owner toggles Both -> Song (removes from Watchlist, keeps in Playlist)
    r = await client.post(f"/api/items/{vid(1)}/mode", headers=MEMBER, json={"mode": "song"})
    assert r.status_code == 200
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert [q["video_id"] for q in state["queue"]] == [vid(1)]
    assert state["watchlist"] == []

    # Owner toggles Song -> Video (adds to Watchlist, removes from Playlist)
    r = await client.post(f"/api/items/{vid(1)}/mode", headers=MEMBER, json={"mode": "video"})
    assert r.status_code == 200
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert state["queue"] == []
    assert [w["video_id"] for w in state["watchlist"] if not w["watched"]] == [vid(1)]

    # Overlong video can be added to Watchlist, but toggling to Song/Both fails without losing it
    r = await client.post("/api/watchlist", headers=MEMBER, json={"video_id": vid(2)})
    assert r.status_code == 200
    r = await client.post(f"/api/items/{vid(2)}/mode", headers=MEMBER, json={"mode": "song"})
    assert r.status_code == 400
    state = (await client.get("/api/state", headers=MEMBER)).json()
    assert vid(2) in [w["video_id"] for w in state["watchlist"] if not w["watched"]]
    assert state["queue"] == []


async def test_index_ui_layout_and_labels(client: httpx.AsyncClient) -> None:
    """Guard against regressions in header, tab order/labels, and Watchlist sections."""
    r = await client.get("/", headers=MEMBER)
    assert r.status_code == 200
    html = r.text
    assert 'class="marquee"' not in html
    playlist_pos = html.index("<span>Playlist</span>")
    watchlist_pos = html.index("<span>Watchlist</span>")
    add_pos = html.index("<span>Add Songs &amp; Videos</span>")
    speakers_pos = html.index("<span>Speakers</span>")
    assert playlist_pos < watchlist_pos < add_pos < speakers_pos
    assert "Up Next" in html
    assert "Recently played" in html
