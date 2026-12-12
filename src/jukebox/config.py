"""Runtime configuration, read once from the environment at startup.

Every setting is validated here so a bad deployment fails immediately with a
clear message instead of misbehaving later. See example.env for the full list.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

AUTH_MODES = ("headers", "dev")
SPONSORBLOCK_CATEGORIES = frozenset(
    {
        "sponsor",
        "intro",
        "outro",
        "selfpromo",
        "preview",
        "filler",
        "interaction",
        "music_offtopic",
        "hook",
    }
)
DEFAULT_SPONSORBLOCK = "music_offtopic,sponsor,selfpromo,interaction,intro,outro"


class ConfigError(ValueError):
    """Raised when an environment variable is missing or invalid."""


def _emails(raw: str) -> frozenset[str]:
    out = set()
    for part in raw.split(","):
        email = part.strip().lower()
        if not email:
            continue
        if "@" not in email or " " in email:
            raise ConfigError(f"not an email address: {email!r}")
        out.add(email)
    return frozenset(out)


def _networks(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise ConfigError(f"JUKEBOX_TRUSTED_PROXIES: not a network: {part!r}") from None
    return tuple(nets)


def _int(env: Mapping[str, str], key: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}, got {value}")
    return value


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = env.get(key, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{key} must be true or false, got {raw!r}")


def _http_url(key: str, raw: str) -> str:
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{key} must be an http(s) URL, got {raw!r}")
    return raw.rstrip("/")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    auth_mode: str = "headers"
    dev_email: str = ""
    allowed_emails: frozenset[str] = frozenset()
    admin_emails: frozenset[str] = frozenset()
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    port: int = 8080
    internal_port: int = 8081
    owntone_url: str = ""
    audio_base_url: str = ""
    internal_secret: str = field(default="", repr=False)
    max_minutes: int = 12
    max_per_person: int = 0
    autodj: bool = True
    cache_max_mb: int = 2048
    search_results: int = 12
    sponsorblock: frozenset[str] = frozenset()
    js_runtime: str = "deno"
    ytdlp_cookies: Path | None = None
    ytdlp_extractor_args: str = ""

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jukebox.sqlite"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def airplay_enabled(self) -> bool:
        return bool(self.owntone_url)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        data_dir = env.get("JUKEBOX_DATA_DIR", "").strip()
        if not data_dir:
            raise ConfigError("JUKEBOX_DATA_DIR is required (e.g. /data)")

        auth_mode = env.get("JUKEBOX_AUTH_MODE", "headers").strip() or "headers"
        if auth_mode not in AUTH_MODES:
            raise ConfigError(f"JUKEBOX_AUTH_MODE must be one of {AUTH_MODES}, got {auth_mode!r}")
        dev_email = env.get("JUKEBOX_DEV_EMAIL", "").strip().lower()
        if auth_mode == "dev":
            if not dev_email or "@" not in dev_email:
                raise ConfigError("JUKEBOX_AUTH_MODE=dev requires JUKEBOX_DEV_EMAIL")
        elif dev_email:
            raise ConfigError("JUKEBOX_DEV_EMAIL is only allowed with JUKEBOX_AUTH_MODE=dev")

        if auth_mode == "dev" and env.get("JUKEBOX_TRUSTED_PROXIES", "").strip():
            # A gateway is configured, so this is a real deployment: refuse to make
            # every visitor an admin by accident.
            raise ConfigError(
                "JUKEBOX_AUTH_MODE=dev cannot be combined with JUKEBOX_TRUSTED_PROXIES"
            )

        owntone_url = env.get("JUKEBOX_OWNTONE_URL", "").strip()
        audio_base_url = env.get("JUKEBOX_AUDIO_BASE_URL", "").strip()
        if owntone_url:
            owntone_url = _http_url("JUKEBOX_OWNTONE_URL", owntone_url)
            if not audio_base_url:
                raise ConfigError(
                    "JUKEBOX_AUDIO_BASE_URL is required with JUKEBOX_OWNTONE_URL: it is the "
                    "address OwnTone uses to fetch audio from jukebox's internal port"
                )
        if audio_base_url:
            audio_base_url = _http_url("JUKEBOX_AUDIO_BASE_URL", audio_base_url)

        secret = env.get("JUKEBOX_INTERNAL_SECRET", "").strip()
        if secret and len(secret) < 32:
            raise ConfigError("JUKEBOX_INTERNAL_SECRET must be at least 32 characters")

        sb_raw = env.get("JUKEBOX_SPONSORBLOCK", DEFAULT_SPONSORBLOCK).strip().lower()
        sponsorblock = frozenset(c.strip() for c in sb_raw.split(",") if c.strip())
        if sb_raw in ("off", "none", "false", "0"):
            sponsorblock = frozenset()
        unknown = sponsorblock - SPONSORBLOCK_CATEGORIES
        if unknown:
            raise ConfigError(
                f"JUKEBOX_SPONSORBLOCK has unknown categories {sorted(unknown)}; "
                f"choose from {sorted(SPONSORBLOCK_CATEGORIES)} or 'off'"
            )

        js_runtime = env.get("JUKEBOX_JS_RUNTIME", "deno").strip() or "deno"
        if js_runtime not in ("deno", "node", "bun", "quickjs"):
            raise ConfigError(
                f"JUKEBOX_JS_RUNTIME must be deno, node, bun or quickjs: {js_runtime}"
            )

        cookies_raw = env.get("JUKEBOX_YTDLP_COOKIES", "").strip()
        cookies = Path(cookies_raw) if cookies_raw else None
        if cookies is not None and not cookies.is_file():
            raise ConfigError(f"JUKEBOX_YTDLP_COOKIES points at a missing file: {cookies}")
        extractor_args = env.get("JUKEBOX_YTDLP_EXTRACTOR_ARGS", "").strip()
        if extractor_args:
            from .youtube import parse_extractor_args

            try:
                parse_extractor_args(extractor_args)
            except ValueError as exc:
                raise ConfigError(f"JUKEBOX_YTDLP_EXTRACTOR_ARGS: {exc}") from None

        return cls(
            data_dir=Path(data_dir),
            auth_mode=auth_mode,
            dev_email=dev_email,
            allowed_emails=_emails(env.get("JUKEBOX_ALLOWED_EMAILS", "")),
            admin_emails=_emails(env.get("JUKEBOX_ADMIN_EMAILS", "")),
            trusted_proxies=_networks(env.get("JUKEBOX_TRUSTED_PROXIES", "")),
            port=_int(env, "JUKEBOX_PORT", 8080, 1, 65535),
            internal_port=_int(env, "JUKEBOX_INTERNAL_PORT", 8081, 1, 65535),
            owntone_url=owntone_url,
            audio_base_url=audio_base_url,
            # Random per process unless pinned: only signs short-lived audio URLs for OwnTone.
            internal_secret=secret or secrets.token_urlsafe(32),
            max_minutes=_int(env, "JUKEBOX_MAX_MINUTES", 12, 1, 600),
            max_per_person=_int(env, "JUKEBOX_MAX_PER_PERSON", 0, 0, 1000),
            autodj=_bool(env, "JUKEBOX_AUTODJ", True),
            cache_max_mb=_int(env, "JUKEBOX_CACHE_MAX_MB", 2048, 50, 1_000_000),
            search_results=_int(env, "JUKEBOX_SEARCH_RESULTS", 12, 1, 50),
            sponsorblock=sponsorblock,
            js_runtime=js_runtime,
            ytdlp_cookies=cookies,
            ytdlp_extractor_args=extractor_args,
        )
