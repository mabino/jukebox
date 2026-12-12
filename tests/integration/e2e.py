"""End-to-end check against the compose.e2e.yaml stack (stdlib only).

Proves: OwnTone accepts jukebox's signed audio URLs, plays a song to the end on a
(fifo) speaker, jukebox notices and advances to the next song by itself, and the
trust boundaries hold (LAN can't drive OwnTone; OwnTone can't call jukebox's app).
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:18080"
COMPOSE = ["docker", "compose", "-f", "tests/integration/compose.e2e.yaml"]
PASSED = 0


def step(msg: str) -> None:
    global PASSED
    PASSED += 1
    print(f"ok {PASSED} - {msg}", flush=True)


def api(method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("X-Auth-Email", "e2e@example.test")
    req.add_header("X-Auth-Roles", "founder,admin")
    if data is not None or method != "GET":
        req.add_header("Content-Type", "application/json")
        req.data = data or b"{}"
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read() or b"{}")


def wait_for(desc: str, check, timeout: float = 60.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = check()
            if last:
                return last
        except (urllib.error.URLError, ConnectionError, KeyError, TypeError) as exc:
            last = exc
        time.sleep(0.5)
    raise SystemExit(f"not ok - timed out waiting for {desc} (last: {last!r})")


def compose_exec(service: str, *cmd: str) -> str:
    out = subprocess.run([*COMPOSE, "exec", "-T", service, *cmd], capture_output=True, text=True)
    return out.stdout.strip()


def main() -> int:
    wait_for("jukebox to start", lambda: api("GET", "/healthz")["ok"])
    me = api("GET", "/api/state")["me"]
    assert me["email"] == "e2e@example.test" and me["is_admin"], me
    step("jukebox is up and accepts gateway identity headers")

    for vid, title in (("e2eTrack001", "E2E One"), ("e2eTrack002", "E2E Two")):
        out = compose_exec(
            "jukebox",
            "python",
            "-m",
            "jukebox.importfile",
            "/fixtures/e2e-tone.m4a",
            vid,
            title,
            "Fixture",
        )
        assert "imported" in out, out
    step("imported two fixture songs")

    devices = wait_for(
        "OwnTone fifo speaker",
        lambda: [
            d for d in api("POST", "/api/output/airplay/refresh")["devices"] if d["type"] == "fifo"
        ],
    )
    api("POST", "/api/output", {"mode": "airplay", "speakers": [devices[0]["id"]]})
    state = api("GET", "/api/state")
    assert state["output"]["mode"] == "airplay" and state["output"]["ready"], state["output"]
    step("selected the fifo speaker through jukebox")

    api("POST", "/api/queue", {"video_id": "e2eTrack001"})
    api("POST", "/api/queue", {"video_id": "e2eTrack002"})
    first = wait_for(
        "first song to play",
        lambda: (
            (s := api("GET", "/api/state"))["now"]
            and s["now"]["video_id"] == "e2eTrack001"
            and s["now"]["position_s"] >= 1
            and s
        ),
    )
    step(f"OwnTone is playing song 1 (position {first['now']['position_s']}s)")

    wait_for(
        "automatic advance to song 2",
        lambda: (s := api("GET", "/api/state"))["now"] and s["now"]["video_id"] == "e2eTrack002",
        timeout=40,
    )
    step("song 1 ended on the speaker and jukebox advanced to song 2 by itself")

    api("POST", "/api/player/pause")
    time.sleep(3)
    paused = api("GET", "/api/state")
    assert paused["status"] == "paused", paused["status"]
    api("POST", "/api/player/resume")
    wait_for("resume", lambda: api("GET", "/api/state")["status"] == "playing")
    step("pause and resume")

    wait_for(
        "song 2 to finish",
        lambda: any(
            h["video_id"] == "e2eTrack002" and h["play_count"] == 1
            for h in api("GET", "/api/history")["items"]
        ),
        timeout=40,
    )
    step("both songs recorded as played")

    code = compose_exec(
        "lan-probe",
        "curl",
        "-s",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "http://owntone:3689/api/outputs",
    )
    assert code == "403", f"LAN reached OwnTone's API: {code}"
    step("a LAN device gets 403 from OwnTone's API")

    probe = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "owntone",
            "wget",
            "-q",
            "-O",
            "-",
            "--header",
            "X-Auth-Email: mallory@example.test",
            "http://jukebox:8080/api/state",
        ],
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0 and "403" in probe.stderr, (probe.returncode, probe.stderr)
    step("OwnTone's network cannot assert an identity to jukebox (403)")

    unsigned = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "owntone",
            "wget",
            "-q",
            "-O",
            "-",
            "http://jukebox:8081/internal/audio/e2eTrack001.m4a?exp=9999999999&sig=00",
        ],
        capture_output=True,
        text=True,
    )
    assert unsigned.returncode != 0 and "403" in unsigned.stderr, unsigned.stderr
    step("unsigned internal audio URLs are refused")

    print(f"1..{PASSED}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
