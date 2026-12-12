"""Import a local audio file as a ready-to-play track.

Used by the end-to-end test (CI runners cannot rely on reaching YouTube), and
handy for pre-loading a song by hand:

    python -m jukebox.importfile song.m4a <11-char-id> "Title" "Artist"
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

from .config import Config
from .db import Database
from .youtube import VIDEO_ID


def main(argv: list[str]) -> int:
    if len(argv) not in (3, 4):
        print(__doc__, file=sys.stderr)
        return 2
    src, video_id, title = argv[0], argv[1], argv[2]
    channel = argv[3] if len(argv) == 4 else ""
    if not VIDEO_ID.match(video_id):
        print("video id must be 11 characters of [A-Za-z0-9_-]", file=sys.stderr)
        return 2
    cfg = Config.from_env()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
        capture_output=True,
        text=True,
        check=True,
    )
    duration = round(float(probe.stdout.strip()))
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cfg.cache_dir / f"{video_id}.m4a"
    shutil.copyfile(src, dest)
    db = Database(cfg.db_path)
    db.migrate()
    db.run(
        "INSERT INTO tracks (video_id, title, channel, duration_s, cache_file, cache_bytes, "
        "cache_status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'ready', ?) "
        "ON CONFLICT (video_id) DO UPDATE SET title = excluded.title, "
        "channel = excluded.channel, duration_s = excluded.duration_s, "
        "cache_file = excluded.cache_file, cache_bytes = excluded.cache_bytes, "
        "cache_status = 'ready', cache_error = NULL",
        (video_id, title, channel, duration, dest.name, dest.stat().st_size, time.time()),
    )
    db.close()
    print(f"imported {video_id} ({duration}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
