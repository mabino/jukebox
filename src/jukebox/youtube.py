"""YouTube search, metadata and audio extraction through yt-dlp.

Audio is fetched server-side and served from jukebox, so listeners never load a
YouTube page, player, ad or tracker. SponsorBlock segments (non-music intros,
sponsor reads, "like and subscribe") are cut out of the file before playback.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}
_PATH_PREFIXES = ("/shorts/", "/embed/", "/live/", "/v/", "/e/")


class YouTubeError(Exception):
    """A user-facing failure (unavailable video, network trouble, extraction error)."""

    @property
    def throttled(self) -> bool:
        """YouTube's anti-bot gate or rate limit: usually clears within a minute."""
        text = str(self).lower()
        return any(m in text for m in _THROTTLE_MARKERS)


_THROTTLE_MARKERS = ("confirm you", "not a bot", "429", "too many requests", "rate-limit")


def parse_extractor_args(raw: str) -> dict[str, dict[str, list[str]]]:
    """Parse yt-dlp's CLI form, e.g. "youtube:player_client=web,ios;lang=en"."""
    out: dict[str, dict[str, list[str]]] = {}
    for block in raw.split():
        ie, _, rest = block.partition(":")
        if not ie or not rest:
            raise ValueError(f"extractor args must look like 'ie:key=value', got {block!r}")
        for pair in rest.split(";"):
            key, eq, value = pair.partition("=")
            if not key or not eq:
                raise ValueError(f"extractor args must look like 'ie:key=value', got {block!r}")
            out.setdefault(ie.lower(), {})[key.strip()] = [v for v in value.split(",") if v]
    return out


@dataclass(frozen=True)
class VideoInfo:
    video_id: str
    title: str
    channel: str
    duration_s: int
    is_live: bool = False

    @property
    def thumbnail(self) -> str:
        return thumbnail_url(self.video_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "channel": self.channel,
            "duration_s": self.duration_s,
            "is_live": self.is_live,
            "thumbnail": self.thumbnail,
        }


def thumbnail_url(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


def parse_video_id(text: str) -> str | None:
    """Extract a video id from a bare id or any common YouTube URL form."""
    text = text.strip()
    if VIDEO_ID.fullmatch(text):
        return text
    link = parse_video_link(text)
    return link[0] if link else None


def parse_video_link(text: str) -> tuple[str, bool] | None:
    """Return the video ID and whether the link uses YouTube's Shorts player."""
    text = text.strip()
    if "://" not in text:
        text = "https://" + text
    try:
        url = urlparse(text)
    except ValueError:
        return None
    if url.scheme not in ("http", "https"):
        return None
    host = url.netloc.lower()
    path = url.path.removesuffix("/")
    candidate: str | None = None
    if host == "youtu.be":
        candidate = path.removeprefix("/")
    elif host in _YT_HOSTS:
        if path == "/watch":
            candidate = (parse_qs(url.query).get("v") or [""])[0]
        else:
            for prefix in _PATH_PREFIXES:
                if path.startswith(prefix):
                    candidate = path[len(prefix) :]
                    break
    if candidate and VIDEO_ID.fullmatch(candidate):
        return candidate, path.startswith("/shorts/")
    return None


class YouTubeClient(Protocol):
    async def search(self, query: str, limit: int) -> list[VideoInfo]: ...

    async def lookup(self, video_id: str) -> VideoInfo: ...

    async def download(self, video_id: str, dest_dir: Path) -> Path: ...


# Titles of videos that are many songs strung together ("Greatest Hits Full Album",
# "Playlist 2024", "2 hours non-stop"). Searching an artist name surfaces these
# among the songs. Remixes, live takes and medley-titled singles stay.
_COMPILATION = re.compile(
    r"\b(full[ -]album|greatest hits|best songs|best of\b|playlist|non[- ]?stop|"
    r"compilation|mega ?mix|dj mix|top \d+ songs|\d+\s*(hours?|hrs?)\b|all songs)",
    re.IGNORECASE,
)


def is_single_song(info: VideoInfo, max_seconds: int) -> bool:
    """True for results worth offering: one song, not live, within the length
    limit (anything longer can't be queued anyway). Unknown durations (0) pass;
    adding them still checks the length."""
    if info.is_live or _COMPILATION.search(info.title):
        return False
    return not (max_seconds and info.duration_s > max_seconds)


def _info_from(entry: dict[str, Any]) -> VideoInfo | None:
    video_id = entry.get("id")
    if not isinstance(video_id, str) or not VIDEO_ID.match(video_id):
        return None
    live_status = entry.get("live_status") or ""
    return VideoInfo(
        video_id=video_id,
        title=str(entry.get("title") or video_id)[:300],
        channel=str(entry.get("channel") or entry.get("uploader") or "")[:200],
        duration_s=int(entry.get("duration") or 0),
        is_live=bool(entry.get("is_live")) or live_status in ("is_live", "is_upcoming"),
    )


class YtDlpClient:
    """The production client. yt-dlp is blocking, so every call runs in a thread."""

    def __init__(
        self,
        *,
        sponsorblock: frozenset[str],
        js_runtime: str = "deno",
        ffmpeg: str = "ffmpeg",
        max_concurrent: int = 2,
        cookies_file: Path | None = None,
        extractor_args: dict[str, dict[str, list[str]]] | None = None,
        retry_delays: tuple[float, ...] = (8.0, 30.0),
    ) -> None:
        self.sponsorblock = sponsorblock
        self.js_runtime = js_runtime
        self.ffmpeg = ffmpeg
        self.cookies_file = cookies_file
        self.extractor_args = extractor_args or {}
        self.retry_delays = retry_delays
        self._slots = asyncio.Semaphore(max_concurrent)

    def _base_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "js_runtimes": {self.js_runtime: {}},
            "socket_timeout": 20,
        }
        if self.cookies_file is not None:
            opts["cookiefile"] = str(self.cookies_file)
        if self.extractor_args:
            opts["extractor_args"] = self.extractor_args
        return opts

    async def _with_retries[T](self, what: str, fn: Callable[[], T]) -> T:
        """Run a blocking yt-dlp call; back off and retry when YouTube throttles us."""
        delays = list(self.retry_delays)
        while True:
            async with self._slots:
                try:
                    return await asyncio.to_thread(fn)
                except YouTubeError as exc:
                    if not exc.throttled or not delays:
                        raise
            delay = delays.pop(0)
            log.warning("YouTube throttled %s; retrying in %.0fs", what, delay)
            await asyncio.sleep(delay)

    async def search(self, query: str, limit: int) -> list[VideoInfo]:
        query = " ".join(query.split())[:200]
        if not query:
            return []

        def run() -> list[VideoInfo]:
            import yt_dlp  # heavy import: keep startup fast

            opts = self._base_opts() | {"extract_flat": "in_playlist", "skip_download": True}
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    result = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            except Exception as exc:
                raise YouTubeError(f"search failed: {_short(exc)}") from exc
            infos = (_info_from(e) for e in (result or {}).get("entries") or [] if e)
            return [i for i in infos if i is not None]

        return await self._with_retries("search", run)

    async def lookup(self, video_id: str) -> VideoInfo:
        def run() -> VideoInfo:
            import yt_dlp

            url = f"https://www.youtube.com/watch?v={video_id}"
            try:
                with yt_dlp.YoutubeDL(self._base_opts() | {"skip_download": True}) as ydl:
                    entry = ydl.extract_info(url, download=False, process=False)
            except Exception as exc:
                raise YouTubeError(f"could not load that video: {_short(exc)}") from exc
            info = _info_from(entry or {})
            if info is None:
                raise YouTubeError("could not read that video's details")
            return info

        return await self._with_retries(f"lookup {video_id}", run)

    async def download(self, video_id: str, dest_dir: Path) -> Path:
        """Fetch audio into dest_dir/<id>.m4a (AAC, faststart) and return the path."""

        def run() -> Path:
            import yt_dlp

            dest_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".dl-") as tmp:
                opts = self._base_opts() | {
                    "format": "bestaudio[ext=m4a]/bestaudio/best",
                    "outtmpl": str(Path(tmp) / "%(id)s.%(ext)s"),
                    "postprocessors": self._postprocessors(),
                }
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(
                            f"https://www.youtube.com/watch?v={video_id}", download=True
                        )
                except Exception as exc:
                    raise YouTubeError(f"download failed: {_short(exc)}") from exc
                downloads = (info or {}).get("requested_downloads") or []
                src = Path(downloads[0]["filepath"]) if downloads else None
                if src is None or not src.exists():
                    files = [p for p in Path(tmp).iterdir() if p.is_file()]
                    if not files:
                        raise YouTubeError("download produced no audio file")
                    src = files[0]
                staged = Path(tmp) / f"{video_id}.final.m4a"
                self._normalize(src, staged)
                final = dest_dir / f"{video_id}.m4a"
                staged.replace(final)
                return final

        return await self._with_retries(f"download {video_id}", run)

    def _postprocessors(self) -> list[dict[str, Any]]:
        if not self.sponsorblock:
            return []
        cats = set(self.sponsorblock)
        return [
            {"key": "SponsorBlock", "categories": cats, "when": "after_filter"},
            {
                "key": "ModifyChapters",
                "remove_sponsor_segments": cats,
                "remove_chapters_patterns": [],
                "remove_ranges": [],
                "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l",
                "force_keyframes": False,
            },
        ]

    def _normalize(self, src: Path, dst: Path) -> None:
        """Remux (or transcode non-AAC) to an m4a with the index up front.

        A faststart file starts playing in browsers and OwnTone before it is
        fully fetched, and seeks without reading to the end first.
        """
        codec = ["-c:a", "copy"] if src.suffix == ".m4a" else ["-c:a", "aac", "-b:a", "192k"]
        cmd = [self.ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(src)]
        cmd += ["-vn", "-map_metadata", "-1", *codec, "-movflags", "+faststart", str(dst)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=300)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stderr = getattr(exc, "stderr", b"") or b""
            raise YouTubeError(f"audio conversion failed: {stderr.decode()[-300:]}") from exc


def _short(exc: BaseException) -> str:
    text = str(exc).replace("ERROR: ", "").strip()
    return (text.splitlines() or ["unknown error"])[0][:200]


def ffmpeg_available(binary: str = "ffmpeg") -> bool:
    return shutil.which(binary) is not None
