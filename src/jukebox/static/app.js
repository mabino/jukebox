// jukebox client: renders the shared state pushed over SSE, and, on the device
// chosen as the speaker, plays the audio that state describes.

const $ = (id) => document.getElementById(id);
let state = null;
let stateAt = 0;
let queuedIds = new Set();

// ------------------------------------------------------------------ helpers

function fmt(seconds) {
  seconds = Math.max(0, Math.floor(seconds || 0));
  const m = Math.floor(seconds / 60);
  const s = String(seconds % 60).padStart(2, "0");
  if (m >= 60) return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}:${s}`;
  return `${m}:${s}`;
}

let toastTimer = 0;
function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4500);
}

async function api(method, path, body) {
  const opts = { method, headers: { Accept: "application/json" }, credentials: "same-origin" };
  if (body !== undefined || method !== "GET") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body ?? {});
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch {
    sessionProblem();
    throw new Error("network");
  }
  let data = {};
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) {
    const message = data.error || data.detail || `Request failed (${res.status})`;
    const err = new Error(typeof message === "string" ? message : "Request failed");
    err.status = res.status;
    throw err;
  }
  return data;
}

function sessionProblem() {
  $("status").textContent = "Connection lost. If this persists, reload to sign in again.";
}

function row(opts) {
  const li = $("row").content.firstElementChild.cloneNode(true);
  const img = li.querySelector(".thumb");
  if (opts.thumbnail) img.src = opts.thumbnail; else img.remove();
  li.querySelector(".row-title").textContent = opts.title;
  const meta = li.querySelector(".row-meta");
  meta.textContent = opts.meta;
  for (const tag of opts.tags || []) {
    const t = document.createElement("span");
    t.className = "tag";
    t.textContent = tag;
    meta.append(t);
  }
  const actions = li.querySelector(".row-actions");
  for (const a of opts.actions || []) actions.append(a);
  return li;
}

function button(label, onClick, cls = "btn small") {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls;
  b.textContent = label;
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await onClick(); } catch (e) { toast(e.message); } finally { b.disabled = false; }
  });
  return b;
}

// ------------------------------------------------------------------ tabs

const tabs = ["queue", "add", "speakers"];
function showTab(name) {
  for (const t of tabs) {
    $(`tab-${t}`).setAttribute("aria-selected", String(t === name));
    $(`panel-${t}`).hidden = t !== name;
  }
  if (name === "add") $("search-input").focus();
}
for (const t of tabs) $(`tab-${t}`).addEventListener("click", () => showTab(t));

// ------------------------------------------------------------------ render

function render() {
  if (!state) return;
  const me = state.me;
  $("me-button").textContent = me.name;

  // Now playing
  const now = state.now;
  $("status").textContent = statusLine();
  $("now-art").hidden = !now;
  if (now) {
    if ($("now-art").getAttribute("src") !== now.thumbnail) $("now-art").src = now.thumbnail;
    $("now-title").textContent = now.title;
    $("now-meta").textContent = `${now.channel} · added by ${now.added_by}`;
    $("now-dur").textContent = fmt(now.duration_s);
  } else {
    $("now-title").textContent = state.status === "idle" ? "Nothing playing" : "";
    $("now-meta").textContent = "";
    $("now-dur").textContent = "";
  }
  tick();

  const skip = $("skip");
  skip.hidden = !now;
  if (now) {
    if (now.can_skip_now) {
      skip.textContent = "Skip";
      skip.disabled = false;
    } else {
      skip.textContent = now.i_voted_skip
        ? `Skip vote counted (${now.skip_votes}/${now.skip_needed})`
        : `Vote to skip (${now.skip_votes}/${now.skip_needed})`;
      skip.disabled = now.i_voted_skip;
    }
  }
  const pause = $("pause");
  pause.hidden = !me.is_admin;
  pause.textContent = state.paused ? "Play" : "Pause";

  // Queue
  queuedIds = new Set(state.queue.map((q) => q.video_id));
  if (now) queuedIds.add(now.video_id);
  const list = $("queue");
  list.replaceChildren(...state.queue.map(queueRow));
  $("queue-empty").hidden = state.queue.length > 0;
  $("queue-count").textContent = state.queue.length ? `(${state.queue.length})` : "";

  renderSpeakers();
  speaker.sync();
  refreshResultButtons();
}

function statusLine() {
  const listeners = `${state.listeners} here`;
  if (state.status === "playing") return state.status_text || `Now playing · ${listeners}`;
  return state.status_text || state.status;
}

function queueRow(q) {
  const vote = document.createElement("button");
  vote.type = "button";
  vote.className = "vote";
  vote.setAttribute("aria-pressed", String(q.i_voted));
  vote.setAttribute("aria-label", q.i_voted ? "Remove your vote" : "Vote for this song");
  const arrow = document.createElement("span");
  arrow.textContent = "▲";
  const n = document.createElement("span");
  n.className = "n";
  n.textContent = q.votes;
  vote.append(arrow, n);
  vote.addEventListener("click", async () => {
    try { await api("POST", `/api/queue/${q.item_id}/vote`, { up: !q.i_voted }); } catch (e) { toast(e.message); }
  });
  const actions = [vote];
  if (q.can_remove) {
    actions.push(button("✕", async () => { await api("DELETE", `/api/queue/${q.item_id}`); }, "btn ghost small"));
    actions.at(-1).setAttribute("aria-label", "Remove from queue");
  }
  const tags = [];
  if (q.is_autodj) tags.push("auto-dj");
  if (!q.ready) tags.push("downloading");
  return row({
    thumbnail: q.thumbnail,
    title: q.title,
    meta: `${fmt(q.duration_s)} · ${q.mine ? "you" : q.added_by}`,
    tags,
    actions,
  });
}

function tick() {
  if (!state || !state.now) {
    $("now-bar").style.width = "0";
    $("now-pos").textContent = "";
    return;
  }
  let pos = state.now.position_s;
  if (state.status === "playing") pos += (performance.now() - stateAt) / 1000;
  pos = Math.min(pos, state.now.duration_s || pos);
  $("now-pos").textContent = fmt(pos);
  const pct = state.now.duration_s ? (100 * pos) / state.now.duration_s : 0;
  $("now-bar").style.width = `${Math.min(100, pct)}%`;
}
setInterval(tick, 1000);

// ------------------------------------------------------------------ controls

$("skip").addEventListener("click", async () => {
  try {
    const r = await api("POST", "/api/skip");
    if (!r.skipped) toast(`Skip vote counted: ${r.votes} of ${r.needed} needed.`);
  } catch (e) { toast(e.message); }
});

$("pause").addEventListener("click", async () => {
  try { await api("POST", state.paused ? "/api/player/resume" : "/api/player/pause"); } catch (e) { toast(e.message); }
});

$("me-button").addEventListener("click", async () => {
  const name = prompt("What should the family see as your name?", state?.me.nickname || "");
  if (name === null) return;
  try { await api("POST", "/api/me", { nickname: name }); } catch (e) { toast(e.message); }
});

// ------------------------------------------------------------------ search

let lastResults = [];
$("search-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const q = $("search-input").value.trim();
  if (!q) return;
  $("search-status").textContent = "Searching…";
  $("results").replaceChildren();
  try {
    const data = await api("GET", `/api/search?q=${encodeURIComponent(q)}`);
    lastResults = data.results;
    $("search-status").textContent = lastResults.length ? "" : "No results.";
    renderResults();
  } catch (e) {
    $("search-status").textContent = e.message;
  }
});

function renderResults() {
  $("results").replaceChildren(...lastResults.map(resultRow));
}

function resultRow(r) {
  const tooLong = state && r.duration_s > state.settings.max_minutes * 60;
  const add = button(addLabel(r), async () => {
    const res = await api("POST", "/api/queue", { video_id: r.video_id });
    toast(res.already_queued ? "Already queued: your vote was added." : "Added to the queue!");
  });
  add.dataset.videoId = r.video_id;
  if (tooLong) {
    add.disabled = true;
    add.title = `Longer than ${state.settings.max_minutes} minutes`;
  }
  return row({
    thumbnail: r.thumbnail,
    title: r.title,
    meta: `${fmt(r.duration_s)} · ${r.channel}`,
    tags: tooLong ? ["too long"] : [],
    actions: [add],
  });
}

function addLabel(r) {
  return queuedIds.has(r.video_id) ? "Vote" : "Add";
}

function refreshResultButtons() {
  for (const b of $("results").querySelectorAll("button[data-video-id]")) {
    b.textContent = queuedIds.has(b.dataset.videoId) ? "Vote" : "Add";
  }
}

// ------------------------------------------------------------------ history

$("history").closest("details").addEventListener("toggle", async (ev) => {
  if (!ev.target.open) return;
  try {
    const data = await api("GET", "/api/history");
    $("history").replaceChildren(...data.items.map(historyRow));
  } catch (e) { toast(e.message); }
});

function historyRow(h) {
  const actions = [button("Add", async () => {
    await api("POST", "/api/queue", { video_id: h.video_id });
    toast("Added to the queue!");
  })];
  if (state?.me.is_admin) {
    const label = h.autodj_banned ? "Allow auto-DJ" : "No auto-DJ";
    actions.push(button(label, async () => {
      await api("POST", `/api/tracks/${h.video_id}/autodj`, { enabled: h.autodj_banned });
      h.autodj_banned = !h.autodj_banned;
      actions[1].textContent = h.autodj_banned ? "Allow auto-DJ" : "No auto-DJ";
    }, "btn ghost small"));
  }
  return row({
    thumbnail: h.thumbnail,
    title: h.title,
    meta: `${fmt(h.duration_s)} · played ${h.play_count}×`,
    tags: h.autodj_banned ? ["no auto-dj"] : [],
    actions,
  });
}

// ------------------------------------------------------------------ speakers

function renderSpeakers() {
  const out = state.output;
  const admin = state.me.is_admin;
  $("speakers-admin").hidden = !admin;
  let summary;
  if (out.mode === "airplay") {
    const on = (out.airplay?.devices || []).filter((d) => d.selected).map((d) => d.name);
    summary = on.length ? `Playing on AirPlay: ${on.join(", ")}` : "AirPlay: no speakers selected.";
  } else {
    summary = out.speaker ? `Playing in ${out.speaker.name}'s browser.` : "No speaker connected yet.";
  }
  $("output-summary").textContent = summary + (admin ? "" : " (Admins choose the speakers.)");
  if (!admin) return;

  for (const radio of document.querySelectorAll('input[name="mode"]')) radio.checked = radio.value === out.mode;
  $("mode-airplay-label").hidden = !out.airplay_available;
  $("browser-panel").hidden = out.mode !== "browser";
  $("airplay-panel").hidden = out.mode !== "airplay";
  if (document.activeElement !== $("autodj")) $("autodj").checked = state.settings.autodj;

  const mine = speaker.token && out.speaker;
  $("speaker-status").textContent = summary;
  $("speaker-claim").hidden = Boolean(mine);
  $("speaker-release").hidden = !mine;

  if (out.mode === "airplay" && out.airplay) renderDevices(out.airplay);
}

function renderDevices(airplay) {
  $("airplay-status").textContent = airplay.reachable
    ? "Tick the speakers to play on. They stay in sync."
    : "The AirPlay service isn't reachable right now.";
  const active = document.activeElement;
  if (active && active.closest && active.closest("#devices")) return; // don't yank a slider mid-drag
  $("devices").replaceChildren(...airplay.devices.map(deviceRow));
}

function deviceRow(d) {
  const li = document.createElement("li");
  li.className = "row";
  const label = document.createElement("label");
  label.className = "row-body";
  const box = document.createElement("input");
  box.type = "checkbox";
  box.checked = d.selected;
  box.addEventListener("change", () => setSpeakers(d.id, box.checked));
  const name = document.createElement("span");
  name.textContent = ` ${d.name}`;
  const kind = document.createElement("span");
  kind.className = "tag";
  kind.textContent = d.type;
  label.append(box, name, kind);
  const vol = document.createElement("input");
  vol.type = "range";
  vol.min = "0";
  vol.max = "100";
  vol.value = String(d.volume);
  vol.setAttribute("aria-label", `${d.name} volume`);
  vol.addEventListener("change", async () => {
    try { await api("POST", `/api/output/airplay/${encodeURIComponent(d.id)}/volume`, { volume: Number(vol.value) }); } catch (e) { toast(e.message); }
  });
  li.append(label, vol);
  if (d.needs_pin) {
    li.append(button("Enter PIN", async () => {
      const pin = prompt(`Enter the 4-digit code shown on ${d.name}`);
      if (!pin) return;
      await api("POST", `/api/output/airplay/${encodeURIComponent(d.id)}/pin`, { pin: pin.trim() });
      toast("PIN sent.");
    }, "btn ghost small"));
  }
  return li;
}

async function setSpeakers(id, on) {
  const ids = new Set((state.output.airplay?.devices || []).filter((d) => d.selected).map((d) => d.id));
  if (on) ids.add(id); else ids.delete(id);
  try { await api("POST", "/api/output", { mode: "airplay", speakers: [...ids] }); } catch (e) { toast(e.message); }
}

for (const radio of document.querySelectorAll('input[name="mode"]')) {
  radio.addEventListener("change", async () => {
    try { await api("POST", "/api/output", { mode: radio.value }); } catch (e) { toast(e.message); render(); }
  });
}

$("devices-refresh").addEventListener("click", async () => {
  try { await api("POST", "/api/output/airplay/refresh"); } catch (e) { toast(e.message); }
});

$("autodj").addEventListener("change", async () => {
  try { await api("POST", "/api/settings/autodj", { enabled: $("autodj").checked }); } catch (e) { toast(e.message); }
});

// The browser speaker: follows the shared state while it holds the lease.
const speaker = {
  token: sessionStorage.getItem("jukebox-speaker") || "",
  audio: $("audio"),
  seq: 0,
  timer: 0,

  async claim() {
    // Playing something inside the tap unlocks audio for later automatic starts.
    this.audio.src = "/static/silence.m4a";
    try { await this.audio.play(); } catch { /* unlocked or not, keep going */ }
    const { token } = await api("POST", "/api/speaker/claim");
    this.setToken(token);
    this.seq = 0;
    this.sync();
  },

  async release() {
    const token = this.token;
    this.stopLocal();
    if (token) await api("POST", "/api/speaker/release", { token }).catch(() => {});
  },

  setToken(token) {
    this.token = token;
    if (token) sessionStorage.setItem("jukebox-speaker", token);
    else sessionStorage.removeItem("jukebox-speaker");
    clearInterval(this.timer);
    if (token) this.timer = setInterval(() => this.heartbeat(), 5000);
    if (state) renderSpeakers();
  },

  stopLocal() {
    this.audio.pause();
    this.audio.removeAttribute("src");
    this.audio.load();
    this.seq = 0;
    this.setToken("");
  },

  sync() {
    if (!this.token || !state) return;
    if (state.output.mode !== "browser") { this.stopLocal(); return; }
    const now = state.now;
    if (!now || state.paused) {
      if (!this.audio.paused) this.audio.pause();
      if (!now) this.seq = 0;
      return;
    }
    if (this.seq !== now.seq) {
      this.seq = now.seq;
      this.audio.src = `/api/audio/${encodeURIComponent(now.video_id)}`;
      const start = now.position_s > 2 ? now.position_s : 0;
      this.audio.addEventListener("loadedmetadata", () => {
        if (start) this.audio.currentTime = start;
      }, { once: true });
      this.play();
    } else if (this.audio.paused) {
      if (now.position_s > 2 && Math.abs(this.audio.currentTime - now.position_s) > 3) {
        this.audio.currentTime = now.position_s;
      }
      this.play();
    }
  },

  async play() {
    try {
      await this.audio.play();
    } catch (e) {
      if (e.name === "NotAllowedError") {
        toast("Tap “Play through this browser” to let this device play sound.");
        $("speaker-claim").hidden = false;
      }
    }
  },

  async heartbeat() {
    if (!this.token) return;
    try {
      await api("POST", "/api/speaker/heartbeat", {
        token: this.token,
        seq: this.seq,
        position: this.audio.currentTime || 0,
        playing: !this.audio.paused,
      });
    } catch (e) {
      if (e.status === 409 || e.status === 403) {
        this.stopLocal();
        toast("Another device is now the speaker.");
      }
    }
  },
};

speaker.audio.addEventListener("ended", () => {
  if (speaker.token && speaker.seq) {
    api("POST", "/api/speaker/ended", { token: speaker.token, seq: speaker.seq }).catch(() => {});
  }
});
speaker.audio.addEventListener("error", () => {
  const src = speaker.audio.getAttribute("src") || "";
  if (speaker.token && speaker.seq && src.startsWith("/api/audio/")) {
    const message = speaker.audio.error ? `media error ${speaker.audio.error.code}` : "media error";
    api("POST", "/api/speaker/error", { token: speaker.token, seq: speaker.seq, message }).catch(() => {});
  }
});
$("browser-volume").addEventListener("input", () => { speaker.audio.volume = Number($("browser-volume").value) / 100; });
speaker.audio.volume = 0.8;
$("speaker-claim").addEventListener("click", () => speaker.claim().catch((e) => toast(e.message)));
$("speaker-release").addEventListener("click", () => speaker.release());
if (speaker.token) speaker.setToken(speaker.token); // resume heartbeats after a reload

// ------------------------------------------------------------------ live updates

function connect() {
  const es = new EventSource("/api/events");
  let failures = 0;
  es.addEventListener("state", (ev) => {
    failures = 0;
    state = JSON.parse(ev.data);
    stateAt = performance.now();
    render();
  });
  es.addEventListener("toast", (ev) => toast(JSON.parse(ev.data).message));
  es.addEventListener("error", () => {
    failures += 1;
    if (failures >= 3) {
      es.close();
      sessionProblem();
      setTimeout(connect, 10000);
    }
  });
}
connect();
