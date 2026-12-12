"""Startup validation, YouTube URL parsing, and audio URL signing."""

from __future__ import annotations

import pytest

from yofun.config import Config, ConfigError
from yofun.outputs import sign_audio, verify_audio
from yofun.youtube import parse_video_id

BASE = {"YOFUN_DATA_DIR": "/tmp/yofun-test"}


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
        ({}, "YOFUN_DATA_DIR is required"),
        (BASE | {"YOFUN_AUTH_MODE": "none"}, "YOFUN_AUTH_MODE"),
        (BASE | {"YOFUN_AUTH_MODE": "dev"}, "requires YOFUN_DEV_EMAIL"),
        # A dev identity must never leak into a header-authenticated deployment.
        (BASE | {"YOFUN_DEV_EMAIL": "a@b.c"}, "only allowed with YOFUN_AUTH_MODE=dev"),
        (BASE | {"YOFUN_OWNTONE_URL": "http://owntone:3689"}, "YOFUN_AUDIO_BASE_URL is required"),
        (BASE | {"YOFUN_OWNTONE_URL": "owntone:3689"}, r"must be an http\(s\) URL"),
        (BASE | {"YOFUN_MAX_MINUTES": "0"}, "between 1 and 600"),
        (BASE | {"YOFUN_MAX_MINUTES": "ten"}, "must be an integer"),
        (BASE | {"YOFUN_AUTODJ": "maybe"}, "true or false"),
        (BASE | {"YOFUN_ADMIN_EMAILS": "not-an-email"}, "not an email"),
        (BASE | {"YOFUN_SPONSORBLOCK": "sponsor,ads"}, "unknown categories"),
        (BASE | {"YOFUN_INTERNAL_SECRET": "short"}, "at least 32"),
        (BASE | {"YOFUN_TRUSTED_PROXIES": "10.77.10.0/28,gateway"}, "not a network"),
        (
            BASE
            | {
                "YOFUN_AUTH_MODE": "dev",
                "YOFUN_DEV_EMAIL": "a@b.c",
                "YOFUN_TRUSTED_PROXIES": "10.77.10.0/28",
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
            "YOFUN_ADMIN_EMAILS": " A@x.com, b@y.org ,",
            "YOFUN_OWNTONE_URL": "http://owntone:3689/",
            "YOFUN_AUDIO_BASE_URL": "http://yofun:8081",
            "YOFUN_SPONSORBLOCK": "off",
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
