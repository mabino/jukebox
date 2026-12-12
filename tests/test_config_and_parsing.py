"""Startup validation, YouTube URL parsing, and audio URL signing."""

from __future__ import annotations

import pytest

from jukebox.config import Config, ConfigError
from jukebox.outputs import sign_audio, verify_audio
from jukebox.youtube import parse_video_id

BASE = {"JUKEBOX_DATA_DIR": "/tmp/jukebox-test"}


def test_defaults() -> None:
    cfg = Config.from_env(BASE)
    assert cfg.auth_mode == "headers"
    assert not cfg.airplay_enabled
    assert "music_offtopic" in cfg.sponsorblock
    assert cfg.max_minutes == 12
    assert len(cfg.internal_secret) >= 32


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "JUKEBOX_DATA_DIR is required"),
        (BASE | {"JUKEBOX_AUTH_MODE": "none"}, "JUKEBOX_AUTH_MODE"),
        (BASE | {"JUKEBOX_AUTH_MODE": "dev"}, "requires JUKEBOX_DEV_EMAIL"),
        # A dev identity must never leak into a header-authenticated deployment.
        (BASE | {"JUKEBOX_DEV_EMAIL": "a@b.c"}, "only allowed with JUKEBOX_AUTH_MODE=dev"),
        (
            BASE | {"JUKEBOX_OWNTONE_URL": "http://owntone:3689"},
            "JUKEBOX_AUDIO_BASE_URL is required",
        ),
        (BASE | {"JUKEBOX_OWNTONE_URL": "owntone:3689"}, r"must be an http\(s\) URL"),
        (BASE | {"JUKEBOX_MAX_MINUTES": "0"}, "between 1 and 600"),
        (BASE | {"JUKEBOX_MAX_MINUTES": "ten"}, "must be an integer"),
        (BASE | {"JUKEBOX_AUTODJ": "maybe"}, "true or false"),
        (BASE | {"JUKEBOX_ADMIN_EMAILS": "not-an-email"}, "not an email"),
        (BASE | {"JUKEBOX_SPONSORBLOCK": "sponsor,ads"}, "unknown categories"),
        (BASE | {"JUKEBOX_INTERNAL_SECRET": "short"}, "at least 32"),
        (BASE | {"JUKEBOX_TRUSTED_PROXIES": "10.77.10.0/28,gateway"}, "not a network"),
        (
            BASE
            | {
                "JUKEBOX_AUTH_MODE": "dev",
                "JUKEBOX_DEV_EMAIL": "a@b.c",
                "JUKEBOX_TRUSTED_PROXIES": "10.77.10.0/28",
            },
            "cannot be combined",
        ),
    ],
)
def test_invalid_config_fails_fast(env: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        Config.from_env(env)


def test_lists_and_airplay() -> None:
    cfg = Config.from_env(
        BASE
        | {
            "JUKEBOX_ADMIN_EMAILS": " A@x.com, b@y.org ,",
            "JUKEBOX_OWNTONE_URL": "http://owntone:3689/",
            "JUKEBOX_AUDIO_BASE_URL": "http://jukebox:8081",
            "JUKEBOX_SPONSORBLOCK": "off",
        }
    )
    assert cfg.admin_emails == {"a@x.com", "b@y.org"}
    assert cfg.owntone_url == "http://owntone:3689"
    assert cfg.airplay_enabled
    assert cfg.sponsorblock == frozenset()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "dQw4w9WgXcQ"),
        ("youtu.be/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ?feature=share", "dQw4w9WgXcQ"),
        ("never gonna give you up", None),
        ("https://evil.example/watch?v=dQw4w9WgXcQ", None),
        ("https://www.youtube.com/watch?v=short", None),
        ("https://www.youtube.com/playlist?list=PL123", None),
    ],
)
def test_parse_video_id(text: str, expected: str | None) -> None:
    assert parse_video_id(text) == expected


def test_audio_signature() -> None:
    sig = sign_audio("s" * 32, "dQw4w9WgXcQ", 2000)
    assert verify_audio("s" * 32, "dQw4w9WgXcQ", 2000, sig, now=1000)
    assert not verify_audio("s" * 32, "dQw4w9WgXcQ", 2000, sig, now=3000)  # expired
    assert not verify_audio("s" * 32, "xxxxxxxxxxx", 2000, sig, now=1000)  # other video
    assert not verify_audio("t" * 32, "dQw4w9WgXcQ", 2000, sig, now=1000)  # other key
