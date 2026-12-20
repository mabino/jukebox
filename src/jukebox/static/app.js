// Jukebox client: renders the shared state pushed over SSE, and, on the device
// chosen as the speaker, plays the audio that state describes.

const $ = (id) => document.getElementById(id);
let state = null;
let stateAt = 0;
let queuedById = new Map(); // video_id -> queue item (or { playing: true, my_vote: 1 })
let watchById = new Map(); // video_id -> unwatched watchlist item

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

const SVG = "http://www.w3.org/2000/svg";
function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

function setIcon(el, name) {
  el.querySelector("use").setAttribute("href", `#i-${name}`);
}

// An icon-only button: the label goes to aria-label and the tooltip.
function iconButton(name, label, onClick, cls = "round small") {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls;
  b.append(icon(name));
  b.setAttribute("aria-label", label);
  b.title = label;
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await onClick(); } catch (e) { toast(e.message); } finally { b.disabled = false; }
  });
  return b;
}

function button(label, onClick, cls = "btn small", iconName = "") {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls;
  if (iconName) b.append(icon(iconName));
  b.append(label);
  b.addEventListener("click", async () => {
    b.disabled = true;
    try { await onClick(); } catch (e) { toast(e.message); } finally { b.disabled = false; }
  });
  return b;
}

// ------------------------------------------------------------------ tabs

const tabs = ["queue", "watchlist", "add", "speakers"];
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
  $("now").classList.toggle("playing", Boolean(now) && state.status === "playing");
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

  // Transport: skip for everyone (a vote unless it's yours), play/pause for admins.
  const skip = $("skip");
  const badge = $("skip-badge");
  skip.hidden = !now;
  if (now) {
    let label;
    if (now.can_skip_now) {
      label = "Skip this song";
      badge.hidden = true;
      skip.disabled = false;
      skip.removeAttribute("aria-pressed");
    } else {
      label = now.i_voted_skip
        ? `You voted to skip (${now.skip_votes} of ${now.skip_needed})`
        : `Vote to skip (${now.skip_votes} of ${now.skip_needed} needed)`;
      badge.textContent = `${now.skip_votes}/${now.skip_needed}`;
      badge.hidden = false;
      skip.disabled = now.i_voted_skip;
      skip.setAttribute("aria-pressed", String(now.i_voted_skip));
    }
    skip.setAttribute("aria-label", label);
    skip.title = label;
  }
  const pause = $("pause");
  pause.hidden = !me.is_admin;
  setIcon(pause, state.paused ? "play" : "pause");
  pause.setAttribute("aria-label", state.paused ? "Play" : "Pause");
  pause.title = state.paused ? "Play" : "Pause";

  // Playlist & Watchlist membership maps (used by mode toggles & search results)
  queuedById = new Map(state.queue.map((q) => [q.video_id, q]));
  if (now) queuedById.set(now.video_id, { ...now, playing: true, my_vote: 1, can_remove: false });
  watchById = new Map(state.watchlist.filter((v) => !v.watched).map((v) => [v.video_id, v]));

  const list = $("queue");
  list.replaceChildren(...state.queue.map(queueRow));
  $("queue-empty").hidden = state.queue.length > 0;
  $("queue-count").textContent = state.queue.length ? `(${state.queue.length})` : "";

  renderWatchlist();
  renderSpeakers();
  speaker.sync();
  refreshResultButtons();
}

function statusLine() {
  const listeners = `${state.listeners} here`;
  if (state.status === "playing") return state.status_text || `Now playing · ${listeners}`;
  return state.status_text || state.status;
}

function voter(q, collection) {
  const box = document.createElement("div");
  box.className = "voter";
  const send = async (value) => {
    try { await api("POST", `/api/${collection}/${q.item_id}/vote`, { value }); } catch (e) { toast(e.message); }
  };
  const up = document.createElement("button");
  up.type = "button";
  up.className = "up";
  up.append(icon("up"));
  up.setAttribute("aria-pressed", String(q.my_vote === 1));
  up.setAttribute("aria-label", q.my_vote === 1 ? "Take back your upvote" : "Vote up");
  up.title = up.getAttribute("aria-label");
  up.addEventListener("click", () => send(q.my_vote === 1 ? 0 : 1));

  const score = document.createElement("span");
  score.className = `score${q.score > 0 ? " pos" : q.score < 0 ? " neg" : ""}`;
  score.textContent = q.score > 0 ? `+${q.score}` : String(q.score);
  score.title = `${q.ups} up · ${q.downs} down`;
  score.setAttribute("aria-label", `Score ${q.score}: ${q.ups} up, ${q.downs} down`);

  const down = document.createElement("button");
  down.type = "button";
  down.className = "down";
  down.append(icon("down"));
  down.setAttribute("aria-pressed", String(q.my_vote === -1));
  if (q.mine) {
    down.disabled = true;
    down.setAttribute("aria-label", "Your request: remove it instead");
  } else {
    down.setAttribute("aria-label", q.my_vote === -1 ? "Take back your downvote" : "Vote down");
    down.addEventListener("click", () => send(q.my_vote === -1 ? 0 : -1));
  }
  down.title = down.getAttribute("aria-label");
  box.append(up, score, down);
  return box;
}

function modeToggle(item) {
  const qItem = queuedById.get(item.video_id);
  const wItem = watchById.get(item.video_id);
  const inPlaylist = Boolean(qItem);
  const inWatchlist = Boolean(wItem);
  const current = inPlaylist && inWatchlist ? "both" : inPlaylist ? "song" : "video";
  const maxS = state ? state.settings.max_minutes * 60 : Infinity;
  const tooLong = item.duration_s > maxS;
  const noDuration = !item.duration_s || item.duration_s <= 0;

  const group = document.createElement("div");
  group.className = "mode-toggle";
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", "Item type");

  const choices = [
    { mode: "song", label: "Song" },
    { mode: "video", label: "Video" },
    { mode: "both", label: "Both" },
  ];

  for (const { mode, label } of choices) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    const active = current === mode;
    b.setAttribute("aria-pressed", String(active));

    let disabledReason = "";
    if (!active) {
      const needsSong = (mode === "song" || mode === "both") && !inPlaylist;
      const dropsSong = mode === "video" && inPlaylist;
      const dropsVideo = mode === "song" && inWatchlist;
      if (needsSong && noDuration) {
        disabledReason = "Videos without a known length can't be added to Playlist";
      } else if (needsSong && tooLong) {
        disabledReason = `Songs can be at most ${state.settings.max_minutes} minutes long`;
      } else if (dropsSong && qItem?.playing) {
        disabledReason = "Playing right now; skip it instead";
      } else if (dropsSong && !qItem?.can_remove) {
        disabledReason = "Only the person who added this song or an admin can remove it from Playlist";
      } else if (dropsVideo && !wItem?.can_remove) {
        disabledReason = "Only the person who added this video or an admin can remove it from Watchlist";
      }
    }

    if (disabledReason) {
      b.disabled = true;
      b.title = disabledReason;
    } else {
      b.title = active ? `Currently in ${label}` : `Switch to ${label}`;
      b.addEventListener("click", async () => {
        if (active) return;
        for (const btn of group.querySelectorAll("button")) btn.disabled = true;
        try {
          await api("POST", `/api/items/${item.video_id}/mode`, {
            mode,
            is_short: Boolean(item.is_short),
          });
          const msg = mode === "both"
            ? "Saved as both Song & Video."
            : mode === "song"
              ? "Moved to Playlist (Song only)."
              : "Moved to Watchlist (Video only).";
          toast(msg);
        } catch (e) {
          toast(e.message);
          render();
        }
      });
    }
    group.append(b);
  }
  return group;
}

function queueRow(q) {
  const actions = [voter(q, "queue")];
  if (q.can_remove) {
    actions.push(iconButton("close", "Remove from Playlist", async () => {
      await api("DELETE", `/api/queue/${q.item_id}`);
    }, "icon-btn"));
  }
  const tags = [];
  if (q.is_autodj) tags.push("auto-dj");
  if (!q.ready) tags.push("downloading");
  const li = row({
    thumbnail: q.thumbnail,
    title: q.title,
    meta: `${fmt(q.duration_s)} · ${q.mine ? "you" : q.added_by}`,
    tags,
    actions,
  });
  li.querySelector(".row-body").append(modeToggle(q));
  return li;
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
  const noDuration = !r.duration_s || r.duration_s <= 0;
  const songBlocked = tooLong || noDuration;

  const songBtn = button("Add Song", async () => {
    const res = await api("POST", "/api/queue", { video_id: r.video_id });
    toast(res.already_queued ? "Already in Playlist: you voted it up." : "Added to Playlist!");
  }, "btn small", "plus");
  songBtn.dataset.videoId = r.video_id;
  songBtn.dataset.action = "song";
  songBtn.dataset.blocked = songBlocked ? "1" : "";

  const videoBtn = button("Add Video", async () => {
    const res = await api("POST", "/api/watchlist", {
      video_id: r.video_id,
      is_short: Boolean(r.is_short),
    });
    toast(res.already_saved ? "Already on Watchlist: you voted it up." : "Added to Watchlist!");
  }, "btn small ghost", "video");
  videoBtn.dataset.videoId = r.video_id;
  videoBtn.dataset.action = "video";

  const bothBtn = button("Add as Both", async () => {
    await api("POST", `/api/items/${r.video_id}/mode`, {
      mode: "both",
      is_short: Boolean(r.is_short),
    });
    toast("Added to Playlist & Watchlist!");
  }, "btn small ghost", "plus");
  bothBtn.dataset.videoId = r.video_id;
  bothBtn.dataset.action = "both";
  bothBtn.dataset.blocked = songBlocked ? "1" : "";

  for (const b of [songBtn, videoBtn, bothBtn]) styleResultButton(b);

  if (songBlocked) {
    const reason = tooLong
      ? `Longer than ${state.settings.max_minutes} minutes`
      : "No known length";
    for (const b of [songBtn, bothBtn]) {
      b.disabled = true;
      b.title = reason;
      b.setAttribute("aria-label", `${b.textContent} (${reason})`);
    }
  }

  const tags = [];
  if (r.is_short) tags.push("Short");
  if (tooLong) tags.push("too long for Playlist");

  const li = row({
    thumbnail: r.thumbnail,
    title: r.title,
    meta: `${r.duration_s ? fmt(r.duration_s) + " · " : ""}${r.channel}`,
    tags,
    actions: [],
  });
  li.classList.add("result-row");
  const actionBar = li.querySelector(".row-actions");
  actionBar.classList.add("add-actions");
  actionBar.append(songBtn, videoBtn, bothBtn);
  return li;
}

function styleResultButton(b) {
  const id = b.dataset.videoId;
  const action = b.dataset.action;
  const inQueue = queuedById.has(id);
  const inWatch = watchById.has(id);
  let active = false;
  let iconName = action === "video" ? "video" : "plus";

  if (action === "song" && inQueue) {
    active = true;
    iconName = queuedById.get(id)?.my_vote === 1 ? "check" : "up";
  } else if (action === "video" && inWatch) {
    active = true;
    iconName = watchById.get(id)?.my_vote === 1 ? "check" : "up";
  } else if (action === "both" && inQueue && inWatch) {
    active = true;
    iconName = "check";
  }

  setIcon(b, iconName);
  b.classList.toggle("added", active);
}

function refreshResultButtons() {
  for (const b of $("results").querySelectorAll("button[data-video-id]")) {
    if (!b.dataset.blocked) styleResultButton(b);
  }
}

// ------------------------------------------------------------------ watchlist

$("watch-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const input = $("watch-input");
  const submit = ev.currentTarget.querySelector("button");
  const url = input.value.trim();
  if (!url || submit.disabled) return;
  submit.disabled = true;
  $("watch-status").textContent = "Looking up video…";
  try {
    const res = await api("POST", "/api/watchlist", { url });
    if (input.value.trim() === url) input.value = "";
    $("watch-status").textContent = "";
    toast(res.already_saved ? "Already on the watchlist. You voted it up." : "Added to the watchlist!");
  } catch (e) {
    $("watch-status").textContent = e.message;
  } finally {
    submit.disabled = false;
  }
});

function renderWatchlist() {
  const pending = state.watchlist.filter((v) => !v.watched);
  const watched = state.watchlist.filter((v) => v.watched);
  $("watchlist-count").textContent = pending.length ? `(${pending.length})` : "";
  $("watch-upnext-count").textContent = pending.length ? `(${pending.length})` : "";
  $("watch-empty").hidden = pending.length > 0;
  $("watchlist").replaceChildren(...pending.map(videoRow));
  $("watched-count").textContent = watched.length ? `(${watched.length})` : "";
  $("watched-empty").hidden = watched.length > 0;
  $("watched-list").replaceChildren(...watched.map(videoRow));
}

function videoRow(v) {
  const path = `/api/watchlist/${v.item_id}`;
  const actions = v.watched ? [] : [voter(v, "watchlist")];
  actions.push(iconButton(v.watched ? "refresh" : "check",
    v.watched ? "Restore to Up Next" : "Move to Recently played for everyone", async () => {
      await api("POST", `${path}/watched`, { watched: !v.watched });
    }));
  if (v.can_remove) {
    actions.push(iconButton("close", "Remove from Watchlist", async () => {
      await api("DELETE", path);
    }, "icon-btn"));
  }
  const li = row({
    thumbnail: v.thumbnail,
    title: v.title,
    meta: [v.duration_s ? fmt(v.duration_s) : "", v.channel, `added by ${v.mine ? "you" : v.added_by}`]
      .filter(Boolean).join(" · "),
    tags: v.is_short ? ["Short"] : [],
    actions,
  });
  const link = document.createElement("a");
  link.className = "watch-link";
  link.href = `https://www.youtube.com/${v.is_short ? "shorts/" : "watch?v="}${v.video_id}`;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.title = `Open on YouTube — ${v.title}`;
  link.append(li.querySelector(".thumb"), li.querySelector(".row-body"));
  const main = document.createElement("div");
  main.className = "watch-main";
  main.append(link);
  if (!v.watched) main.append(modeToggle(v));
  li.prepend(main);
  return li;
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
  const actions = [iconButton("plus", "Add to the queue again", async () => {
    await api("POST", "/api/queue", { video_id: h.video_id });
    toast("Added to the queue!");
  }, "round small accent")];
  if (state?.me.is_admin) {
    const ban = iconButton("block", "", async () => {
      await api("POST", `/api/tracks/${h.video_id}/autodj`, { enabled: h.autodj_banned });
      h.autodj_banned = !h.autodj_banned;
      label();
    }, "icon-btn");
    const label = () => {
      const text = h.autodj_banned ? "Let auto-DJ play this again" : "Keep auto-DJ from playing this";
      ban.setAttribute("aria-label", text);
      ban.title = text;
      ban.setAttribute("aria-pressed", String(h.autodj_banned));
    };
    label();
    actions.push(ban);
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
    li.append(button("PIN", async () => {
      const pin = prompt(`Enter the 4-digit code shown on ${d.name}`);
      if (!pin) return;
      await api("POST", `/api/output/airplay/${encodeURIComponent(d.id)}/pin`, { pin: pin.trim() });
      toast("PIN sent.");
    }, "btn ghost small", "lock"));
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
