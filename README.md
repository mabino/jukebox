# jukebox

A family jukebox. Everyone searches YouTube from their phone, adds songs to one
shared queue, and votes on what plays next. The music comes out of a browser or
any number of AirPlay speakers on the LAN, kept in sync. A separate family
watchlist keeps YouTube videos and Shorts for later.

Inspired by [oiapeda](https://github.com/victorcarrico/oiapeda). jukebox adds
sign-in through an SSO gateway, AirPlay output, and server-side audio, so
listeners never load YouTube's player, ads or trackers.

## Features

- **Family contribution.** Search YouTube or paste any YouTube link (watch, youtu.be,
  Shorts, YouTube Music). Pick a display name; the queue shows who asked for what.
- **Shared watchlist.** In **Watchlist**, paste a YouTube video or Shorts link and
  tap **+**. The family can vote on what to watch next. Adding the same video
  again upvotes it. Tap the title or thumbnail to open YouTube in a new tab.
  The check mark moves the video to **Watched** for everyone, where anyone can
  restore it. Only the contributor or an admin can remove it. Video suggestions
  have no song length limit and never start audio downloads or enter Auto-DJ.
- **Up and down votes.** Everyone gets one vote per queued song, up or down. Songs
  are ordered by score (ups minus downs), then by who asked first. Adding a song
  that's already queued votes it up. You can't vote your own request down (remove
  it instead), and withdrawing your only vote on it removes it.
- **Song-only search.** Artist searches leave out "full album", "greatest hits",
  "playlist" and "hours non-stop" compilations and anything over the length limit.
- **Fair skipping.** Whoever added the song (or an admin) skips at once. Anyone
  else votes to skip; half of the people active in the last 10 minutes, rounded up,
  is enough.
- **Auto-DJ.** When the queue runs dry, it replays songs the family has played
  before (never the last 25, never songs an admin excluded). A real request
  replaces a waiting Auto-DJ pick.
- **Ad-free music playback.** yt-dlp fetches the audio on the server
  and Jukebox serves it. Pages load only Jukebox's own scripts and font, under a
  strict CSP.
  [SponsorBlock](https://sponsor.ajay.app) cuts the non-music intro, sponsor reads
  and "like and subscribe" segments out of each file.
- **Outputs.**
  - *A browser.* An admin taps "Play through this browser" on the device plugged
    into the speakers. A newer claim takes over; if the speaker tab goes away,
    the queue waits instead of racing ahead.
  - *AirPlay.* [OwnTone](https://owntone.github.io/owntone-server/) discovers
    AirPlay 1 and 2 speakers on the LAN and plays to every selected one in sync,
    with per-speaker volume and PIN pairing from the Speakers tab. If speakers drop
    out mid-song, jukebox retries twice, then pauses rather than skipping through the
    queue.
- **Live updates.** Server-sent events; every open phone sees votes and progress
  immediately.
- **Looks like a jukebox.** An arched neon cabinet with a spinning record, icon
  controls, and binolabs.com's light/dark convention (follows the system; the ◐
  button pins a choice).

## How it fits together

```
phones ──► SSO gateway (nginx + RBAC) ──X-Auth-Email/Roles──► jukebox :8080 ──► SQLite + audio cache
                                                                │  ▲  yt-dlp + deno + ffmpeg ──► YouTube
                                                       JSON API │  │ signed audio URLs (:8081)
                                                                ▼  │
                                                     OwnTone (LAN address) ══AirPlay══► speakers
```

- jukebox trusts identity headers only from `JUKEBOX_TRUSTED_PROXIES` (the gateway's
  network), and every write must be same-origin JSON.
- OwnTone needs a real LAN presence (macvlan or host networking) for mDNS and
  AirPlay. Its API trusts only jukebox's private audio network; LAN devices get 403.
- jukebox hands OwnTone one HMAC-signed, expiring URL per song on an internal port
  that the gateway never exposes.

## Running it

Local development (browser output, you are an admin):

```sh
mise install          # python 3.14, uv, deno (see mise.toml); ffmpeg from your package manager
make setup
make run              # http://127.0.0.1:8080
```

Container: `docker build -t jukebox .` The image runs as UID 1000 with a read-only
root filesystem. It needs a writable `/data` and a `/tmp` tmpfs. All settings,
with defaults, are in [`example.env`](example.env); a bad value stops startup
with a message naming it.

For a full deployment behind an SSO gateway with OwnTone on a LAN macvlan, see
[`deploy/compose.example.yaml`](deploy/compose.example.yaml) and
[`deploy/owntone.conf`](deploy/owntone.conf). The
[homelab](https://github.com/mabino/homelab) runs it as a git submodule (`docs/jukebox.md` there).

### Roles

| Who | Can |
| --- | --- |
| Anyone the gateway lets in | search, add, vote, vote to skip, skip/remove their own songs, set a display name, suggest videos, mark watched, restore videos, remove their own suggestions |
| Admins (`X-Auth-Roles` contains `admin`, or listed in `JUKEBOX_ADMIN_EMAILS`) | pause/play, skip or remove anything, choose browser vs AirPlay and which speakers, volumes, PINs, Auto-DJ settings, be the browser speaker |

## When YouTube pushes back

YouTube sometimes answers a burst of requests with "Sign in to confirm you're not
a bot". jukebox retries those automatically (after 8 s, then 30 s). If it keeps
happening:

1. Keep yt-dlp current: bump it in `pyproject.toml`, run `uv lock`, and rebuild.
   Most breakages are fixed upstream within days.
2. Set `JUKEBOX_YTDLP_COOKIES` to a `cookies.txt` exported from a **throwaway**
   Google account (see yt-dlp's
   [cookie FAQ](https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp)).
   Mount it read-only; jukebox works on a private copy.
3. `JUKEBOX_YTDLP_EXTRACTOR_ARGS` passes yt-dlp extractor arguments through, e.g.
   `youtube:player_client=default,web_safari`.

A failed download marks the song failed and tells the person who added it.
Adding it again retries.

## Checks

```sh
make check   # ruff, ruff format, node --check, mypy --strict, pytest
make e2e     # builds the image and plays real audio through real OwnTone to a fifo "speaker"
```

CI runs both on every push and pull request. Agents and contributors: start with
[`docs/AGENTS.md`](docs/AGENTS.md).
