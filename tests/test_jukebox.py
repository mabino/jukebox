"""Queue, voting, skipping, auto-DJ and output behaviour of the engine."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from jukebox.config import Config
from jukebox.db import Database
from jukebox.events import Hub
from jukebox.jukebox import AUTODJ, Jukebox, JukeboxError
from jukebox.outputs import OwnToneOutput

from .conftest import Clock, FakeOwnTone, FakeYouTube, settle, vid

MOM, DAD, KID, TEEN = "mom@x.com", "dad@x.com", "kid@x.com", "teen@x.com"


@pytest.fixture
async def make_box(
    make_config: Callable[..., Config], fake_yt: FakeYouTube
) -> AsyncIterator[Callable[..., Any]]:
    boxes: list[Jukebox] = []

    async def make(owntone: FakeOwnTone | None = None, **env: str) -> Jukebox:
        if owntone is not None:
            env = {
                "JUKEBOX_OWNTONE_URL": "http://owntone:3689",
                "JUKEBOX_AUDIO_BASE_URL": "http://jukebox:8081",
            } | env
        cfg = make_config(**env)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        db = Database(cfg.db_path)
        db.migrate()
        out = None
        if owntone is not None:
            client = httpx.AsyncClient(transport=httpx.MockTransport(owntone.handler))
            out = OwnToneOutput("http://owntone:3689", "http://jukebox:8081", "k" * 32, client)
        clock, mono = Clock(), Clock()
        box = Jukebox(cfg, db, fake_yt, Hub(), out, clock=clock, mono=mono)
        box.test_clock = clock  # type: ignore[attr-defined]
        box.test_mono = mono  # type: ignore[attr-defined]
        await box.cache.close()
        box.cache.recover()
        boxes.append(box)
        return box

    yield make
    for box in boxes:
        await box.cache.close()


async def with_speaker(box: Jukebox) -> str:
    token = await box.claim_speaker(MOM, "Mom")
    await settle()
    return token


def queue_titles(box: Jukebox, email: str = MOM) -> list[str]:
    return [q["title"] for q in box.state_for(email, False)["queue"]]


async def test_nothing_plays_without_a_speaker(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    assert box.now is None
    assert box.status()[0] == "waiting"
    assert fake_yt.downloads == [vid(1)]  # but the download starts right away

    await with_speaker(box)
    assert box.now is not None and box.now.video_id == vid(1)
    assert box.status()[0] == "playing"


async def test_votes_rank_the_queue(make_box: Callable[..., Any], fake_yt: FakeYouTube) -> None:
    box = await make_box()
    for n in (1, 2, 3):
        await box.add(MOM, fake_yt.catalog[vid(n)])
        box.test_clock.advance(1)
    items = {q["title"]: q["item_id"] for q in box.state_for(MOM, False)["queue"]}
    box.vote(DAD, items["Song 3"], 1)
    box.vote(KID, items["Song 3"], 1)
    box.vote(DAD, items["Song 2"], 1)
    assert queue_titles(box) == ["Song 3", "Song 2", "Song 1"]
    # Ties fall back to who asked first.
    box.vote(KID, items["Song 1"], 1)
    assert queue_titles(box) == ["Song 3", "Song 1", "Song 2"]


async def test_adding_a_queued_song_votes_for_it(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    first = await box.add(MOM, fake_yt.catalog[vid(1)])
    again = await box.add(DAD, fake_yt.catalog[vid(1)])
    assert again == {"item_id": first["item_id"], "already_queued": True}
    q = box.state_for(DAD, False)["queue"]
    assert len(q) == 1 and q[0]["score"] == 2 and q[0]["my_vote"] == 1


async def test_withdrawing_your_only_vote_removes_your_request(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    item = (await box.add(KID, fake_yt.catalog[vid(1)]))["item_id"]
    box.vote(KID, item, 0)
    assert queue_titles(box) == []


async def test_downvotes_sink_songs_and_votes_can_change(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    for n in (1, 2, 3):
        await box.add(MOM, fake_yt.catalog[vid(n)])
        box.test_clock.advance(1)
    items = {q["title"]: q["item_id"] for q in box.state_for(MOM, False)["queue"]}
    box.vote(DAD, items["Song 1"], -1)
    box.vote(KID, items["Song 1"], -1)
    assert queue_titles(box) == ["Song 2", "Song 3", "Song 1"]
    row = next(q for q in box.state_for(DAD, False)["queue"] if q["title"] == "Song 1")
    assert (row["score"], row["ups"], row["downs"], row["my_vote"]) == (-1, 1, 2, -1)

    box.vote(DAD, items["Song 1"], 1)  # changed their mind: one vote each, never two
    box.vote(KID, items["Song 1"], 0)
    assert queue_titles(box) == ["Song 1", "Song 2", "Song 3"]
    row = box.state_for(DAD, False)["queue"][0]
    assert (row["score"], row["ups"], row["downs"], row["my_vote"]) == (2, 2, 0, 1)

    # Re-adding a song you voted down counts as wanting it.
    box.vote(KID, items["Song 3"], -1)
    await box.add(KID, fake_yt.catalog[vid(3)])
    row = next(q for q in box.state_for(KID, False)["queue"] if q["title"] == "Song 3")
    assert (row["score"], row["my_vote"]) == (2, 1)


async def test_you_cannot_vote_down_your_own_request(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    item = (await box.add(KID, fake_yt.catalog[vid(1)]))["item_id"]
    with pytest.raises(JukeboxError, match="remove it instead"):
        box.vote(KID, item, -1)


async def test_limits(make_box: Callable[..., Any], fake_yt: FakeYouTube) -> None:
    box = await make_box(JUKEBOX_MAX_PER_PERSON="2", JUKEBOX_MAX_MINUTES="5")
    long_song = fake_yt.catalog[vid(9)].__class__(vid(9), "Epic", "Band", 6 * 60)
    with pytest.raises(JukeboxError, match="at most 5 minutes"):
        await box.add(KID, long_song)
    live = fake_yt.catalog[vid(8)].__class__(vid(8), "Live", "Cam", 100, is_live=True)
    with pytest.raises(JukeboxError, match="Live streams"):
        await box.add(KID, live)
    await box.add(KID, fake_yt.catalog[vid(1)])
    await box.add(KID, fake_yt.catalog[vid(2)])
    with pytest.raises(JukeboxError, match="already have 2 songs") as err:
        await box.add(KID, fake_yt.catalog[vid(3)])
    assert err.value.status == 429
    await box.add(KID, fake_yt.catalog[vid(1)])  # voting is never limited


async def test_only_owner_or_admin_removes(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    item = (await box.add(KID, fake_yt.catalog[vid(1)]))["item_id"]
    with pytest.raises(JukeboxError) as err:
        box.remove(TEEN, item, is_admin=False)
    assert err.value.status == 403
    box.remove(MOM, item, is_admin=True)
    assert queue_titles(box) == []


async def test_skip_rules(make_box: Callable[..., Any], fake_yt: FakeYouTube) -> None:
    box = await make_box()
    await with_speaker(box)
    for who in (MOM, DAD, KID, TEEN):
        box.touch(who)
    await box.add(KID, fake_yt.catalog[vid(1)])
    await box.add(KID, fake_yt.catalog[vid(2)])
    await settle()
    assert box.now is not None and box.now.video_id == vid(1)

    # 4 people active: half of them (2) must vote to skip someone else's song.
    assert box.skip_needed() == 2
    assert (await box.skip(TEEN, is_admin=False)) == {"skipped": False, "votes": 1, "needed": 2}
    assert (await box.skip(TEEN, is_admin=False))["votes"] == 1  # one vote per person
    assert (await box.skip(DAD, is_admin=False)) == {"skipped": True}
    await settle()
    assert box.now is not None and box.now.video_id == vid(2)

    # Whoever added the song can skip it alone.
    assert (await box.skip(KID, is_admin=False)) == {"skipped": True}
    await settle()
    assert box.now is None
    row = box.db.one("SELECT status FROM queue_items WHERE video_id = ?", (vid(2),))
    assert row is not None and row["status"] == "skipped"


async def test_admin_skips_at_once(make_box: Callable[..., Any], fake_yt: FakeYouTube) -> None:
    box = await make_box()
    await with_speaker(box)
    for who in (MOM, DAD, KID, TEEN):
        box.touch(who)
    await box.add(KID, fake_yt.catalog[vid(1)])
    await settle()
    assert (await box.skip(MOM, is_admin=True)) == {"skipped": True}


async def test_inactive_people_do_not_count_toward_skips(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    for who in (MOM, DAD, KID, TEEN):
        box.touch(who)
    box.test_clock.advance(601)
    box.touch(KID)
    assert box.active_listeners() == 1
    assert box.skip_needed() == 1


async def test_track_end_advances_and_counts_plays(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    token = await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await box.add(DAD, fake_yt.catalog[vid(2)])
    await settle()
    first = box.now
    assert first is not None
    await box.speaker_ended("stale-token", first.seq)  # ignored: not the speaker
    assert box.now is first
    await box.speaker_ended(token, first.seq - 1)  # ignored: an older track
    assert box.now is first
    await box.speaker_ended(token, first.seq)
    await settle()
    assert box.now is not None and box.now.video_id == vid(2)
    row = box.db.one("SELECT play_count FROM tracks WHERE video_id = ?", (vid(1),))
    assert row is not None and row["play_count"] == 1


async def test_failed_download_tells_the_requester(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    fake_yt.fail.add(vid(1))
    toasts: list[tuple[str, str | None]] = []
    box.hub.toast = lambda message, to=None: toasts.append((message, to))  # type: ignore[method-assign]
    await box.add(KID, fake_yt.catalog[vid(1)])
    await settle()
    assert queue_titles(box) == []
    assert toasts and toasts[0][1] == KID and "Song 1" in toasts[0][0]
    # Re-adding retries the download.
    fake_yt.fail.clear()
    await box.add(KID, fake_yt.catalog[vid(1)])
    await settle()
    assert fake_yt.downloads.count(vid(1)) == 2
    assert box.cache.status(vid(1)) == "ready"


async def test_waits_for_download_instead_of_skipping_ahead_of_votes(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    await with_speaker(box)
    import asyncio

    fake_yt.gate = asyncio.Event()
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    assert box.now is None and box.status()[0] == "loading"
    fake_yt.gate.set()
    await settle()
    assert box.now is not None


async def test_autodj_replays_history_behind_requests(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    token = await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await box.add(MOM, fake_yt.catalog[vid(2)])
    for _ in range(2):
        await settle()
        assert box.now is not None
        await box.speaker_ended(token, box.now.seq)
    await settle()
    # Queue empty -> Auto-DJ brings back a song the family played before, but never
    # the one that just finished.
    assert box.now is not None and box.now.video_id == vid(1)
    row = box.db.one("SELECT added_by FROM queue_items WHERE id = ?", (box.now.item_id,))
    assert row is not None and row["added_by"] == AUTODJ
    assert box.state_for(MOM, False)["now"]["added_by"] == "Auto-DJ"

    # A real request replaces any waiting Auto-DJ pick and plays next.
    await box.add(DAD, fake_yt.catalog[vid(3)])
    await box.speaker_ended(token, box.now.seq)
    await settle()
    assert box.now is not None and box.now.video_id == vid(3)


async def test_autodj_can_be_turned_off_and_songs_banned(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    token = await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    box.ban(vid(1))
    assert box.now is not None
    await box.speaker_ended(token, box.now.seq)
    await settle()
    assert box.now is None  # the only history song is banned

    box.ban(vid(1), banned=False)
    box.set_autodj(False)
    await box.kick()
    await settle()
    assert box.now is None


async def test_pause_freezes_position_and_resume_continues(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    box.test_mono.advance(30)
    assert box.position() == pytest.approx(30)
    await box.pause()
    box.test_mono.advance(100)
    assert box.position() == pytest.approx(30)
    assert box.status()[0] == "paused"
    await box.claim_speaker(MOM, "Mom")  # the old lease lapsed during the long pause
    assert box.position() == pytest.approx(30)
    await box.resume()
    box.test_mono.advance(5)
    assert box.position() == pytest.approx(35)


async def test_speaker_heartbeat_corrects_drift_and_lease_moves(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    box = await make_box()
    token = await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    assert box.now is not None
    assert box.speaker_heartbeat(token, box.now.seq, 50.0, playing=True)
    assert box.position() == pytest.approx(50)
    newer = await box.claim_speaker(DAD, "Dad")
    assert not box.speaker_heartbeat(token, box.now.seq, 1.0, playing=True)
    assert box.speaker_heartbeat(newer, box.now.seq, 51.0, playing=True)
    # The lease lapses without heartbeats, and the queue then waits.
    box.test_mono.advance(25)
    assert box.status()[0] == "waiting"


async def test_restart_requeues_the_playing_song(
    make_box: Callable[..., Any], fake_yt: FakeYouTube
) -> None:
    """A crash mid-song must not lose the song or leave a download stuck 'pending'."""
    box = await make_box()
    await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    assert box.now is not None
    box.db.run("UPDATE tracks SET cache_status = 'pending' WHERE video_id = ?", (vid(1),))
    revived = Jukebox(box.cfg, box.db, fake_yt, Hub())
    await revived.start()
    try:
        await settle()
        assert [q["title"] for q in revived.state_for(MOM, False)["queue"]] == ["Song 1"]
        assert fake_yt.downloads.count(vid(1)) == 2  # interrupted download restarted
    finally:
        await revived.close()


async def test_airplay_plays_through_owntone_and_advances(
    make_box: Callable[..., Any], fake_yt: FakeYouTube, fake_owntone: FakeOwnTone
) -> None:
    box = await make_box(owntone=fake_owntone)
    ot = box.owntone
    assert ot is not None
    await ot.refresh_devices()
    await box.set_output_mode("airplay")
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await box.add(DAD, fake_yt.catalog[vid(2)])
    await settle()
    assert box.now is None and "No AirPlay speakers selected" in box.status()[1]

    await ot.select(["11", "22"])
    await box.kick()
    await settle()
    assert box.now is not None and box.now.video_id == vid(1)
    url = fake_owntone.queue[0]
    assert url.startswith(f"http://jukebox:8081/internal/audio/{vid(1)}.m4a?exp=")

    fake_owntone.state, fake_owntone.progress_ms = "play", 175_000
    await ot.poll_once()
    assert box.position() == pytest.approx(175)
    fake_owntone.state = "stop"  # natural end, close to the duration
    await ot.poll_once()
    await settle()
    assert box.now is not None and box.now.video_id == vid(2)


async def test_airplay_dropout_retries_then_pauses_instead_of_skipping(
    make_box: Callable[..., Any], fake_yt: FakeYouTube, fake_owntone: FakeOwnTone
) -> None:
    box = await make_box(owntone=fake_owntone)
    ot = box.owntone
    assert ot is not None
    await ot.refresh_devices()
    await ot.select(["11"])
    await box.set_output_mode("airplay")
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await box.add(MOM, fake_yt.catalog[vid(2)])
    await settle()
    first = box.now
    assert first is not None
    for attempt in range(3):
        fake_owntone.state, fake_owntone.progress_ms = "play", 30_000
        await ot.poll_once()
        fake_owntone.state = "stop"  # stopped 150 s early: a speaker dropped out
        await ot.poll_once()
        await settle()
        assert box.now is not None and box.now.video_id == vid(1), attempt
    assert box.paused
    assert "stopped unexpectedly" in box.status()[1]
    assert box.position() == pytest.approx(30)


async def test_switching_output_keeps_the_song_and_position(
    make_box: Callable[..., Any], fake_yt: FakeYouTube, fake_owntone: FakeOwnTone
) -> None:
    box = await make_box(owntone=fake_owntone)
    ot = box.owntone
    assert ot is not None
    await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    box.test_mono.advance(40)
    await ot.refresh_devices()
    await ot.select(["11"])
    await box.set_output_mode("airplay")
    await settle()
    assert box.now is not None and box.now.video_id == vid(1)
    assert box.position() == pytest.approx(40)
    assert ("POST", "/api/queue/items/add") in fake_owntone.calls


async def test_airplay_mode_rejected_without_owntone(make_box: Callable[..., Any]) -> None:
    box = await make_box()
    with pytest.raises(JukeboxError, match="not configured"):
        await box.set_output_mode("airplay")


async def test_picking_speakers_after_switching_to_airplay_starts_the_current_song(
    make_box: Callable[..., Any], fake_yt: FakeYouTube, fake_owntone: FakeOwnTone
) -> None:
    """Regression: switching to AirPlay before ticking any speaker held the current
    song, and ticking a speaker afterwards never sent it to OwnTone, because kick()
    returned early whenever a song was current. Silence until the next song.
    """
    box = await make_box(owntone=fake_owntone)
    ot = box.owntone
    assert ot is not None
    await with_speaker(box)
    await box.add(MOM, fake_yt.catalog[vid(1)])
    await settle()
    box.test_mono.advance(40)
    await ot.refresh_devices()
    await box.set_output_mode("airplay")  # no speakers ticked yet
    await settle()
    assert ("POST", "/api/queue/items/add") not in fake_owntone.calls
    assert "No AirPlay speakers selected" in box.status()[1]

    await ot.select(["11"])
    await box.kick()  # what the web handler and the device-change hook do
    await settle()
    assert box.now is not None and box.now.video_id == vid(1)
    assert fake_owntone.calls.count(("POST", "/api/queue/items/add")) == 1
    assert fake_owntone.queue[0].startswith(f"http://jukebox:8081/internal/audio/{vid(1)}.m4a")
    assert box.position() == pytest.approx(40)

    # Further kicks (device polls, votes) must not restart a song OwnTone already has,
    # including one that just ended and is still being reported.
    fake_owntone.state, fake_owntone.progress_ms = "play", 179_000
    await ot.poll_once()
    await box.kick()
    fake_owntone.state = "stop"
    await box.kick()
    await settle()
    assert fake_owntone.calls.count(("POST", "/api/queue/items/add")) == 1
