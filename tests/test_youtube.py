"""yt-dlp wrapper behaviour that doesn't need the network."""

from __future__ import annotations

from pathlib import Path

import pytest

from jukebox.config import Config, ConfigError
from jukebox.youtube import YouTubeError, YtDlpClient, parse_extractor_args

BOT = "download failed: [youtube] abc: Sign in to confirm you’re not a bot."  # noqa: RUF001 - YouTube sends a curly apostrophe


def client() -> YtDlpClient:
    return YtDlpClient(sponsorblock=frozenset(), retry_delays=(0.0, 0.0))


async def test_throttling_is_retried_then_succeeds() -> None:
    calls = []

    def flaky() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise YouTubeError(BOT)
        return "audio"

    assert await client()._with_retries("download x", flaky) == "audio"
    assert len(calls) == 3


async def test_throttling_gives_up_after_the_last_delay() -> None:
    calls = []

    def always_blocked() -> str:
        calls.append(1)
        raise YouTubeError("search failed: HTTP Error 429: Too Many Requests")

    with pytest.raises(YouTubeError, match="429"):
        await client()._with_retries("search", always_blocked)
    assert len(calls) == 3


async def test_permanent_errors_are_not_retried() -> None:
    calls = []

    def gone() -> str:
        calls.append(1)
        raise YouTubeError("could not load that video: Video unavailable")

    with pytest.raises(YouTubeError):
        await client()._with_retries("lookup", gone)
    assert calls == [1]


def test_extractor_args() -> None:
    assert parse_extractor_args("youtube:player_client=web,ios;lang=en") == {
        "youtube": {"player_client": ["web", "ios"], "lang": ["en"]}
    }
    assert parse_extractor_args("") == {}
    with pytest.raises(ValueError, match="ie:key=value"):
        parse_extractor_args("player_client=web")


def test_opts_carry_cookies_and_extractor_args(tmp_path: Path) -> None:
    jar = tmp_path / "c.txt"
    yt = YtDlpClient(
        sponsorblock=frozenset({"sponsor"}),
        cookies_file=jar,
        extractor_args={"youtube": {"player_client": ["web"]}},
    )
    opts = yt._base_opts()
    assert opts["cookiefile"] == str(jar)
    assert opts["extractor_args"] == {"youtube": {"player_client": ["web"]}}
    assert opts["js_runtimes"] == {"deno": {}}
    keys = [pp["key"] for pp in yt._postprocessors()]
    assert keys == ["SponsorBlock", "ModifyChapters"]


def test_config_validates_ytdlp_options(tmp_path: Path) -> None:
    base = {"JUKEBOX_DATA_DIR": str(tmp_path)}
    with pytest.raises(ConfigError, match="missing file"):
        Config.from_env(base | {"JUKEBOX_YTDLP_COOKIES": str(tmp_path / "nope.txt")})
    with pytest.raises(ConfigError, match="EXTRACTOR_ARGS"):
        Config.from_env(base | {"JUKEBOX_YTDLP_EXTRACTOR_ARGS": "nonsense"})
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n")
    cfg = Config.from_env(base | {"JUKEBOX_YTDLP_COOKIES": str(jar)})
    assert cfg.ytdlp_cookies == jar
