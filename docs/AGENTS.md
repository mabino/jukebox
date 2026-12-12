# Working on jukebox

## Module map (`src/jukebox/`)

| Module | Owns | Must not |
| --- | --- | --- |
| `config.py` | Every environment variable, validated at startup | read env anywhere else |
| `db.py` + `migrations/NNN_*.sql` | SQLite connection, ordered migrations, schema snapshot | edit an applied migration (add a new one) |
| `youtube.py` | yt-dlp search/lookup/download, throttling retries, ffmpeg normalization to faststart AAC m4a | know about the queue |
| `cache.py` | Download tasks, cache status, LRU eviction | evict anything queued or playing |
| `jukebox.py` | Queue ranking, votes, skips, Auto-DJ, position clock, output switching | talk HTTP |
| `outputs.py` | Browser speaker lease; OwnTone JSON API + polling; audio URL signing | decide what plays next |
| `web.py` | FastAPI apps: public (gateway-facing) and internal (OwnTone audio) | trust identity from anyone but the gateway |
| `static/` | The single-page UI (no build step) | use inline script/style (CSP forbids it) or `innerHTML` with data |

## Invariants

- **Identity** comes only from `X-Auth-Email` / `X-Auth-Roles`, and only from
  peers in `JUKEBOX_TRUSTED_PROXIES`. `JUKEBOX_AUTH_MODE=dev` (everyone is an
  admin) refuses to start when `JUKEBOX_TRUSTED_PROXIES` is set, i.e. behind a real gateway.
- **Writes** are JSON-only, with an `Origin` check (`web.guard`). SSO cookies are
  shared across sibling subdomains, so "same-site" isn't enough.
- **OwnTone's `trusted_networks`** are address *string prefixes* (`"10.77.11."`),
  not CIDR. A CIDR value silently matches nothing. The e2e suite catches this.
- **Outputs report, the engine decides.** Ended/interrupted callbacks carry the
  `seq` they were started with; stale reports are ignored.
- A song that stops more than 10 s early counts as an interruption, never as
  finished. Three in a row pause playback.
- Schema changes need a new migration, then `make schema`. `tests/test_db.py`
  fails on a stale snapshot.

## Gotchas found the hard way

- `web.py` must not use `from __future__ import annotations`: the `Me`/`Admin`
  dependency aliases live inside `create_app`, and string annotations turn them
  into query parameters (every endpoint returns 422).
- Docker Desktop on macOS can't bind-mount paths outside the shared folders
  (e.g. `/private/tmp/...`); the mount comes up empty. OwnTone then silently runs
  its default config. Keep e2e files in the repo.
- Headless Chrome on macOS enforces a ~500 px minimum window. For phone-width
  screenshots use Playwright's `chrome-headless-shell`.
- `--virtual-time-budget` never finishes on this page (SSE keeps it busy); use
  `--timeout=6000` for screenshots.
- OwnTone pause/resume on URL streams loses progress, so jukebox "pauses" with a
  stop and resumes by restarting at the remembered position.

## Commands

`make setup`, `make check`, `make e2e`, `make run`, `make schema`. Wrap long
local runs as the global instructions say:
`perl -e 'alarm shift; exec @ARGV' 600 make e2e`.
