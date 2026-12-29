import { setupNavigation, setupSettings, confirmAction, askText, clearable, cardMenu, icon, placeholders } from "./ui.js";
/* CTV web UI — vanilla JS, no build step. */
import { setupHome, captionTrack } from "./home.js";
import { setupQueue } from "./queue.js";

// ---------- helpers ----------
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  const init = { ...opts, headers: { "content-type": "application/json", ...(opts.headers || {}) } };
  if (init.body && typeof init.body !== "string") init.body = JSON.stringify(init.body);
  const r = await fetch(path, init);
  if (r.status === 401 && !path.startsWith("/api/auth/")) showAuth("login", { guestOk: state.role === "guest" });
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch {}
    throw new Error(msg);
  }
  return r.status === 204 ? null : r.json();
}

const fmt = {
  dur(s) {
    if (s == null || isNaN(s)) return "–";
    s = Math.round(s);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(sec).padStart(2, "0");
  },
  size(b) {
    if (!b) return "–";
    const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
    while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
    return b.toFixed(b < 10 && i ? 1 : 0) + " " + u[i];
  },
  date(iso) { if (!iso) return "–"; const d = new Date(iso); return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }); },
  datetime(iso) { if (!iso) return "–"; return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }); },
  ago(iso) {
    if (!iso) return "never";
    const s = (Date.now() - new Date(iso)) / 1000;
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + " min ago";
    if (s < 86400) return Math.floor(s / 3600) + " h ago";
    if (s < 86400 * 30) return Math.floor(s / 86400) + " d ago";
    return fmt.date(iso);
  },
  ymd(s) { return s && s.length === 8 ? `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6)}` : "–"; },
  res(v) {
    if (!v.height) return "";
    const h = v.height, w = v.width;
    // Classify by width when known, so 1920x804 (cinema scope) still reads as 1080p.
    const [w4k, w1440, w1080, w720] = [3800, 2500, 1900, 1260];
    if (w) { if (w >= w4k) return "4K"; if (w >= w1440) return "1440p"; if (w >= w1080) return "1080p"; if (w >= w720) return "720p"; return h + "p"; }
    if (h >= 1800) return "4K"; if (h >= 1300) return "1440p"; if (h >= 780) return "1080p"; if (h >= 540) return "720p"; return h + "p";
  },
};

function toast(message, level = "info", ms = 4500) {
  const el = document.createElement("div");
  el.className = "toast " + level;
  el.textContent = message;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), ms);
}

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const PLACEHOLDER = "/static/placeholder.svg";
// ?v= changes when the file does (a cut or its undo), so the browser doesn't show the old picture or video
const fileVer = (v) => `?v=${(v && v.filesize) || 0}`;
const thumbUrl = (v) => (v.thumb ? `/thumbs/${v.thumb}${fileVer(v)}` : PLACEHOLDER);
const ACTIVE = ["queued", "resolving", "downloading", "finalizing"];

// ---------- state ----------
const saved = JSON.parse(localStorage.getItem("ctv.view") || "{}");
// The selected video ids. Clearing it (another view, filter, select all, Esc, …) also bumps `gen`, so a selection
// still waiting for a playlist to load is dropped instead of coming back afterwards.
class Selection extends Set {
  clear() { this.gen = (this.gen || 0) + 1; super.clear(); }
}
const pendingSel = new Map();   // playlist id → the latest click on its checkbox while it loads (the last one wins)
const state = {
  me: null,          // the signed-in user (null = guest)
  role: "guest",     // admin | user | guest
  view: saved.view || "grid",
  treeBy: saved.treeBy || "folder",   // tree view: folder | channel | tag | playlist
  sort: saved.sort || "added",
  order: saved.order || "desc",
  qMatch: saved.qMatch || "words",   // search: words (start a word) | contains | phrase
  qIn: saved.qIn || "any",           // search in: any | title | channel | tags
  preSearch: null,                    // the sort before a search switched to Best match
  group: saved.group || "",
  filters: saved.filters || {},
  tvId: saved.tvId || null,
  q: "",
  items: [], total: 0, totalBytes: 0, totalSeconds: 0,
  libKey: "", libParams: "", libOffset: 0,   // the query state.items answers, and how many of its rows were fetched
  selected: new Selection(),
  browserWait: new Set(),   // links sent with "Play in browser" that are still downloading
  allMatching: false,
  allMatchingFilter: null,   // the filter "all matching" was selected under; bulk actions use it
  collapsed: new Set(),
  tvs: [],
  jobs: new Map(),
  player: {},
  videoCache: new Map(),
  views: [], viewId: null,   // saved views; the one applied (until something is changed)
  playlists: [],
  tagNames: [],              // [{value, n}] tags of the videos this viewer can see
  facets: null,              // last /api/facets answer (the tree sidebar is drawn from it)
  plItems: new Map(),        // tree view by playlist: playlist id → its videos (loaded when opened)
};
const persist = (changedView = true) => {
  localStorage.setItem("ctv.view", JSON.stringify({
    view: state.view, treeBy: state.treeBy, sort: state.sort === "relevance" ? state.preSearch?.sort || "added" : state.sort,
    order: state.sort === "relevance" ? state.preSearch?.order || "desc" : state.order, group: state.group, filters: state.filters,
    tvId: state.tvId, qMatch: state.qMatch, qIn: state.qIn }));
  if (changedView && state.viewId != null) { state.viewId = null; renderViewPick(); }   // changed: no longer exactly the saved view
};

// ---------- tabs ----------
setupNavigation($, $$);
clearable([...$$("dialog"), $("header.top"), $("main")]);   // ✕ in text fields (not sign-in, passwords, ✂ times)
setupSettings($, $$);
const memberTabs = ["help", "later", "history", "subscriptions"];
const validTab = name => $$(".tabs [data-tab]").some(b => b.dataset.tab === name);
const ADMIN_TABS = ["settings", "logs"];
// how: "push" adds a browser history entry (Back returns here), "replace" (boot, Back/Forward, redirects) doesn't
function showTab(name, how = "push") {
  if (ADMIN_TABS.includes(name) && state.role !== "admin" || memberTabs.includes(name) && !state.me) name = "library";
  // another page: its entry replaces the details panel's one; the same page: Back removes the panel's entry
  if (!$("#drawer").hidden) closeDrawer({ fromHistory: location.hash !== "#" + name });
  for (const b of $$(".tabs [data-tab], #mobile-nav [data-goto]")) {
    const active = (b.dataset.tab || b.dataset.goto) === name;
    b.classList.toggle("active", active);
    if (active) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  }
  window.scrollTo(0, 0);
  $$(".tab").forEach((t) => (t.hidden = t.id !== "tab-" + name));
  const remote = name === "remote";
  $("#np-title").title = $("#np-thumb").title = remote ? "Video details" : "Open remote";
  if (!remote && document.body.classList.contains("remote")) $("#np-queue-list").hidden = true;
  document.body.classList.toggle("remote", remote);
  document.body.classList.remove("nav-open");
  $("#nav-more").setAttribute("aria-expanded", "false");
  if (name === "subscriptions") home.feeds();
  if (name === "history" || name === "later") home.collection(name);
  if (name === "settings" || name === "tvs") {
    const dest = name === "settings" ? $("#settings-tvs") : $("#tab-tvs");
    const src = name === "settings" ? $("#tab-tvs") : $("#settings-tvs");
    dest.append(...src.children);
  }
  if (remote) {
    $("#np-queue").setAttribute("aria-expanded", "true");
    $("#np-queue-list").hidden = false;
    if (state.tvId) refreshPlayer(state.tvId);
  }
  renderPlayer();
  if (name === "home") home.refresh();
  if (name === "library" && ["later", "resumable", "watched"].some(filtersOn)) loadLibrary();
  if (name === "tvs") loadTvs(true);
  if (name === "settings") { loadStorage(); loadSettings(); loadSystem(); loadUpdates(); loadUsers(); }
  if (name === "logs") { loadLogs(true); startLogPolling(); } else stopLogPolling();
  if (remote) $("#remote-head button").focus({preventScroll: true});
  else if (!document.activeElement?.offsetWidth) {
    const panel = $("#tab-" + name);
    panel.tabIndex = -1;
    panel.focus({preventScroll: true});
  }
  if (location.hash !== "#" + name) {
    if (how === "push" && !history.state?.drawer) history.pushState(null, "", "#" + name);
    else history.replaceState(null, "", "#" + name);
  }
}
$("#nav-more").onclick = e => {
  const open = document.body.classList.toggle("nav-open");
  e.currentTarget.setAttribute("aria-expanded", String(open));
  if (open) $$(".tabs button").find(b => b.offsetWidth)?.focus({preventScroll:true});
};
document.addEventListener("click", e => {
  if (document.body.classList.contains("nav-open") && !e.target.closest(".tabs, #nav-more")) $("#nav-more").click();
});
$('[data-section="TVs"]').addEventListener("click", () => loadTvs(true));
$$(".tabs [data-tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
window.addEventListener("hashchange", () => { if (viewFromHash()) { showTab("library", "replace"); return; } const t = location.hash.slice(1); if (validTab(t)) showTab(t, "replace"); });
// Back closes the video details panel; Forward opens it again
window.addEventListener("popstate", (e) => {
  if (!$("#drawer").hidden && !e.state?.drawer) closeDrawer({ fromHistory: true });
  else if ($("#drawer").hidden && e.state?.drawer) openDrawer(e.state.drawer, { fromHistory: true });
});
document.addEventListener("click", (e) => { const g = e.target.closest("[data-goto]"); if (g) { e.preventDefault(); showTab(g.dataset.goto); } });

// ---------- sending links ----------
$("#send").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("#send-url").value.trim();
  const action = $("#send-action").value;
  try {
    // "Play in browser": download (browsers can't play the growing TV stream), then open the player when finished
    const priv = $("#send-private").checked;
    const r = await api("/api/submit", { method: "POST", body: { url, action: action === "browser" ? "download" : action, tv_id: tvIdOrNull($("#send-tv").value), private: priv, audio_only: $("#send-audio").checked } });
    if (priv) refreshMe();
    $("#send-url").value = "";
    if (action === "browser") { browserWhenDone(r.video_id); return; }
    toast(r.existing ? "Already in the library" + (action === "download" ? "" : " — sending to TV") :
      { play: "Sent — will start on the TV in a few seconds", queue: "Added to queue", download: "Downloading",
        stream: "Sent — will start on the TV in a few seconds (not saved)" }[action], "ok");
  } catch (err) { toast(err.message, "error"); }
});
const tvIdOrNull = (v) => (v ? Number(v) : null);

// phones: the send options (what to do, TV, 🎵, 🔒) and the toolbar's sort/filter part fold away
function foldable(btn, box, cls, key) {
  const set = (on) => { box.classList.toggle(cls, on); btn.setAttribute("aria-expanded", String(on)); localStorage.setItem(key, on ? "1" : ""); };
  set(localStorage.getItem(key) === "1");
  btn.addEventListener("click", () => set(!box.classList.contains(cls)));
}
foldable($("#send-more"), $("#send"), "opts-open", "ctv.sendOpts");
foldable($("#tb-more"), $(".toolbar"), "more-open", "ctv.toolbarMore");
// what the folded send options are set to, when it isn't the default
function sendSummary() {
  const a = $("#send-action"), parts = [];
  $("#send").classList.toggle("default-send", !a.selectedIndex && !$("#send-audio").checked && !$("#send-private").checked);
  $("#send-tv").hidden = !["play", "queue", "stream"].includes(a.value);
  if (!$("#send-tv").hidden) parts.push("TV · " + ($("#send-tv").selectedOptions[0]?.textContent || "No TV yet"));
  if (a.selectedIndex > 0) parts.push(a.selectedOptions[0].textContent.trim());
  if ($("#send-audio").checked) parts.push("🎵 sound only");
  if ($("#send-private").checked) parts.push("🔒 private");
  $("#send-sum").textContent = parts.join(" · ");
  $("#send-sum").hidden = !parts.length;
}
for (const el of [$("#send-action"), $("#send-audio"), $("#send-private")]) el.addEventListener("change", sendSummary);
sendSummary();

// ---------- preferences (per account; per browser for guests) ----------
const GUEST_PREFS = "ctv.prefs";
const prefs = () => (state.me ? state.me.prefs || {} : JSON.parse(localStorage.getItem(GUEST_PREFS) || "{}"));
const showStreams = () => prefs().show_stream_placeholders !== false;
async function setPref(key, value) {
  if (state.me) state.me.prefs = await api("/api/auth/prefs", { method: "PUT", body: { [key]: value } });
  else localStorage.setItem(GUEST_PREFS, JSON.stringify({ ...prefs(), [key]: value }));
}
// videos played without saving: left out of the library when the viewer turned them off
const streamsParam = () => (showStreams() ? {} : { streams: "hide" });
$("#show-streams").addEventListener("change", async (e) => {
  try { await setPref("show_stream_placeholders", e.target.checked); } catch (err) { toast(err.message, "error"); e.target.checked = showStreams(); return; }
  loadLibrary();
});

// ---------- library ----------
function lengthToSeconds(f) {
  if (f.length) { const [a, b] = f.length.split("-"); if (a) f.min_dur = a; if (b) f.max_dur = b; delete f.length; }
  return f;
}
// is this field filtered on, alone or as an OR alternative?
const filtersOn = (k) => !!state.filters[k] || (state.filters.any_of || []).some((g) => g.some((alt) => alt[k]));
function filterObj() {
  const f = { ...state.filters };
  if (state.q) {
    f.q = state.q;
    if (state.qMatch !== "words") f.match = state.qMatch;
    if (state.qIn !== "any") f.field = state.qIn;
  }
  lengthToSeconds(f);
  if (f.any_of) f.any_of = JSON.stringify(f.any_of.map((g) => g.map((alt) => lengthToSeconds({ ...alt }))));
  if (f.date_field && !f.date_from && !f.date_to) delete f.date_field;
  if (f.pinned === true) f.pinned = "true";   // the old "Pinned only" checkbox
  for (const k of Object.keys(f)) if (f[k] === "" || f[k] == null || f[k] === false) delete f[k];
  return f;
}
// which videos match (not their order): "all matching" holds only while this stays the same
const matchFilter = () => ({ ...filterObj(), ...streamsParam() });
const sameFilter = (a, b) => {
  const key = (f) => JSON.stringify(Object.keys(f).sort().map((k) => [k, String(f[k])]));
  return !!a && !!b && key(a) === key(b);
};

let loadSeq = 0;
let plGen = 0;   // bumped whenever state.plItems is cleared: answers to older playlist requests are dropped
const PAGE = 200, API_MAX = 2000;   // grid/list load this many at a time; the API returns at most API_MAX
// pages from offset 0 until `want` rows (Infinity = all of them) or the end; a video seen on an earlier page is dropped
async function fetchPages(params, want) {
  const items = [], seen = new Set();
  let res, offset = 0;
  for (;;) {
    const p = new URLSearchParams(params), n = Math.min(API_MAX, want - offset);
    p.set("limit", String(n)); p.set("offset", String(offset));
    res = await api("/api/videos?" + p);
    for (const v of res.items) if (!seen.has(v.id)) { seen.add(v.id); items.push(v); }
    offset += res.items.length;
    if (res.items.length < n || offset >= Math.min(want, res.total)) break;
  }
  return { ...res, items, offset };
}
const moreLeft = () => state.view !== "tree" && state.libOffset < state.total;
function setSummary() {
  $("#filters-done").textContent = `Show results (${state.total})`;
  $("#summary-text").textContent = `${state.total} video${state.total === 1 ? "" : "s"} · ${fmt.size(state.totalBytes)} · ${fmt.dur(state.totalSeconds)}` +
    (moreLeft() ? ` · ${state.items.length} loaded` : "");
}
async function loadLibrary() {
  home.refresh();
  const seq = ++loadSeq;
  const tree = state.view === "tree";
  const p = new URLSearchParams({ sort: state.sort, order: state.order, ...filterObj(), ...streamsParam() });
  if (state.group && !tree) p.set("group", state.group);
  // the same query again (a live update, a playlist move): keep what is loaded, so the page doesn't jump back to the top
  const key = (tree ? "tree|" : "flat|") + p;
  const want = tree ? Infinity : key === state.libKey ? Math.max(PAGE, state.items.length) : PAGE;
  const reloadPl = playlistTree() ? [...state.plItems.keys()] : [];   // their ticked videos must survive the reload
  state.plItems.clear(); plGen++;
  try {
    const res = await fetchPages(p, want);
    if (seq !== loadSeq) return;
    state.items = res.items; state.total = res.total; state.totalBytes = res.total_bytes; state.totalSeconds = res.total_seconds;
    state.libKey = key; state.libParams = p.toString(); state.libOffset = res.offset;
    res.items.forEach((v) => state.videoCache.set(v.id, v));
    const ids = new Set(res.items.map((v) => v.id));
    if (reloadPl.length) {   // a playlist can hold videos the library query leaves out (placeholders)
      await Promise.all(reloadPl.map((pid) => loadTreePlaylist(pid)));
      if (seq !== loadSeq) return;
      if (playlistTree()) playlistTreeIds().forEach((i) => ids.add(i));
    }
    for (const id of [...state.selected]) if (!ids.has(id)) state.selected.delete(id);
    // the filter changed since "select all" (cleared, playlist closed, …): that selection no longer applies
    if (state.allMatching && !sameFilter(state.allMatchingFilter, matchFilter())) state.allMatching = false;
    if (!state.allMatching) state.allMatchingFilter = null;
    setSummary();
    renderLibrary();
    renderPlayer();
  } catch (err) { toast("Library: " + err.message, "error"); }
}
// grid/list: the next page, when the end of the library comes near
let moreLoading = null;
function loadMore() {
  if (moreLoading) return moreLoading;
  if (!moreLeft()) return Promise.resolve();
  const seq = loadSeq;
  moreLoading = (async () => {
    renderMore();
    try {
      const p = new URLSearchParams(state.libParams);
      p.set("limit", String(PAGE)); p.set("offset", String(state.libOffset));
      const res = await api("/api/videos?" + p);
      if (seq !== loadSeq) return;   // reloaded meanwhile: that answer replaces this one
      const have = new Set(state.items.map((v) => v.id)), add = res.items.filter((v) => !have.has(v.id));
      add.forEach((v) => state.videoCache.set(v.id, v));
      state.items.push(...add);
      state.libOffset = res.items.length ? state.libOffset + res.items.length : res.total;
      state.total = res.total; state.totalBytes = res.total_bytes; state.totalSeconds = res.total_seconds;
      setSummary();
      renderLibrary();
    } catch (err) { toast("Library: " + err.message, "error"); }
    finally { moreLoading = null; renderMore(); }
  })();
  return moreLoading;
}
function renderMore() {
  const el = $("#lib-more"), left = moreLeft();
  el.hidden = !left;
  if (!left) return;
  el.innerHTML = moreLoading ? '<span class="muted">Loading…</span>'
    : `<button id="lib-more-btn">Load more (${state.total - state.libOffset} left)</button>`;
}
const nearEnd = () => { const el = $("#lib-more"); return !$("#tab-library").hidden && !el.hidden && el.getBoundingClientRect().top < innerHeight + 800; };
function checkMore() { renderMore(); if (!moreLoading && moreLeft() && nearEnd()) loadMore(); }
new IntersectionObserver((es) => { if (es.some((e) => e.isIntersecting)) checkMore(); }, { rootMargin: "800px 0px" }).observe($("#lib-more"));
$("#lib-more").addEventListener("click", (e) => { if (e.target.id === "lib-more-btn") loadMore(); });
let reloadTimer;
const scheduleReload = () => { clearTimeout(reloadTimer); reloadTimer = setTimeout(loadLibrary, 400); };

function currentPlayingId() { const p = state.player[state.tvId]; return p && ["PLAYING", "PAUSED", "TRANSITIONING"].includes(p.state) ? p.current : null; }

// touch screens (no hover): the hover buttons are off, this corner ▶ plays on the TV
const TOUCH_PLAY = '<button class="quick-touch" data-act="play" title="Play on TV" aria-label="Play on TV">▶</button>';
function cardState(v) {
  const j = state.jobs.get(v.id);
  if (ACTIVE.includes(v.status) || (j && ACTIVE.includes(j.state))) {
    const st = j ? j.state : v.status, pct = j && j.progress != null ? j.progress : 0;
    const streaming = j ? j.action === "stream" : v.stream_only;
    const label = { queued: "Queued…", resolving: "Getting video info…", downloading: `${streaming ? "Streaming" : "Downloading"} ${pct.toFixed(0)}%`, finalizing: "Creating preview…" }[st] || st;
    return `<div class="state"><div>${esc(label)}</div><div class="bar"><i style="width:${st === "downloading" ? pct : st === "finalizing" ? 100 : 3}%"></i></div></div>`;
  }
  if (v.status === "failed" || v.status === "cancelled")
    return `<div class="state failed"><div>⚠ ${esc(v.error || v.status)}</div>${v.can_change ? '<button data-act="retry">Retry</button>' : ""}</div>`;
  if (v.status === "linked")
    return `<div class="quick"><button data-act="play" title="Play on TV (not saved: it is streamed again)">▶</button><button data-act="queue" title="Add to TV queue">＋</button>${v.can_change ? '<button data-act="keep" title="Download it into the library">⤓</button>' : ""}</div>${TOUCH_PLAY}`;
  return `<div class="quick"><button data-act="play" title="Play on TV">▶</button><button data-act="browser" title="Play in the browser (the TV is not affected)">🖥</button><button data-act="queue" title="Add to TV queue">＋</button></div>${TOUCH_PLAY}`;
}
const keepVideo = (id) => api(`/api/videos/${id}/download`, { method: "POST" }).then(() => toast("Downloading into the library", "ok")).catch((err) => toast(err.message, "error"));
// played without saving: a placeholder (no file)
const streamBadge = (v) => (v.status === "linked" ? '<span class="badge stream" title="Played without saving: no file in the library. ▶ streams it again, ⤓ keeps it.">Not saved</span>' : "");

function cardHtml(v, playingId) {
  const sel = state.selected.has(v.id) || state.allMatching;
  const res = fmt.res(v);
  const meta = [v.channel, fmt.size(v.filesize), fmt.ago(v.created_at)].filter((x) => x && x !== "–").join(" · ");
  return `<div class="card${sel ? " sel" : ""}${playingId === v.id ? " playing" : ""}${v.status === "linked" ? " linked" : ""}" data-id="${v.id}">
    <div class="media"><img loading="lazy" src="${esc(thumbUrl(v))}" data-preview="${v.preview ? "/previews/" + esc(v.preview) : ""}" alt="">
      <label class="sel-hit" title="Select"><input type="checkbox" class="sel-box" ${sel ? "checked" : ""} aria-label="Select"></label>
      ${v.pinned ? '<span class="pin" title="Pinned">★</span>' : ""}
      <div class="badges">${audioBadge(v)}${streamBadge(v)}${lockBadge(v)}${trimBadge(v)}${v.my_play_count ? `<span class="badge" title="${state.me ? "You watched it" : "Watched"}">✓</span>` : ""}${res ? `<span class="badge">${res}</span>` : ""}${v.duration ? `<span class="badge">${fmt.dur(v.duration)}</span>` : ""}</div>
      ${v.my_resume_position > 30 && v.duration ? `<div class="resume" title="Stopped at ${fmt.dur(v.my_resume_position)}"><i style="width:${Math.min(100, v.my_resume_position / v.duration * 100).toFixed(1)}%"></i></div>` : ""}
      ${cardState(v)}
    </div>
    <div class="info">${cardMenu(v.id)}${plCtl()}<button class="title" title="${esc(v.title)}">${esc(v.title)}</button><div class="meta">${esc(meta)}${v.submitted_by ? " · " + esc(v.submitted_by) : ""}</div>${labelChips(v)}</div>
  </div>`;
}

// ✂ on videos that play only a part (start and/or end point)
const trimmed = (v) => v.play_start != null || v.play_end != null;
const trimText = (v) => `Plays ${fmt.dur(v.play_start || 0)} – ${fmt.dur(v.play_end ?? v.duration)} (${fmt.dur((v.play_end ?? v.duration) - (v.play_start || 0))} of ${fmt.dur(v.duration)})`;
const audioBadge = (v) => (v.audio_only ? '<span class="badge" title="Sound only: the TV shows a black screen">🎵</span>' : "");
const trimBadge = (v) => (trimmed(v) ? `<span class="badge" title="${trimText(v)}">✂</span>` : "");
// 🔒 on private videos; admins also see whose it is
const lockBadge = (v) => (v.private ? `<span class="badge lock" title="Private: only ${v.mine ? "you" : esc(v.submitted_by)} and admins can see it">🔒${v.mine ? "" : " " + esc(v.submitted_by)}</span>` : "");
const LIST_COLS = [
  ["", null], ["", null], ["Title", "title"], ["Channel", "channel", "hide-sm"], ["Length", "duration", "num"], ["Quality", "resolution", "num hide-sm"],
  ["Size", "size", "num hide-sm"], ["Added", "added", "hide-sm"], ["Watched", "watched", "hide-sm"], ["Plays", "plays", "num hide-sm"], ["Sent by", null, "hide-sm"], ["Folder", null, "hide-sm"],
];
function rowHtml(v, playingId) {
  const sel = state.selected.has(v.id) || state.allMatching;
  const status = ACTIVE.includes(v.status) ? ` <span class="pill">${esc(v.status)}</span>` : v.status === "failed" ? ' <span class="pill" style="color:var(--err)">failed</span>' :
    v.status === "linked" ? ' <span class="pill" title="Played without saving: no file in the library">not saved</span>' : "";
  return `<tr class="item${sel ? " sel" : ""}${playingId === v.id ? " playing" : ""}" data-id="${v.id}">
    <td><input type="checkbox" class="sel-box" ${sel ? "checked" : ""}></td>
    <td><img loading="lazy" src="${esc(thumbUrl(v))}" data-preview="${v.preview ? "/previews/" + esc(v.preview) : ""}" alt=""></td>
    <td class="tt">${plCtl()}${v.private ? "🔒 " : ""}${trimmed(v) ? `<span title="${trimText(v)}">✂</span> ` : ""}${v.pinned ? "★ " : ""}<button class="item-title">${esc(v.title)}</button>${status}${labelChips(v, 4)}</td>
    <td class="hide-sm">${esc(v.channel)}</td>
    <td class="num">${fmt.dur(v.duration)}</td>
    <td class="num hide-sm">${fmt.res(v)}</td>
    <td class="num hide-sm">${fmt.size(v.filesize)}</td>
    <td class="hide-sm">${fmt.date(v.created_at)}</td>
    <td class="hide-sm">${fmt.ago(v.my_last_played_at)}</td>
    <td class="num hide-sm">${v.my_play_count}</td>
    <td class="hide-sm">${esc(v.submitted_by)}</td>
    <td class="hide-sm">${esc(v.folder || "")}</td>
  </tr>`;
}

function groupsOf(items) {
  const groups = [];
  for (const v of items) {
    const key = state.group ? v.group_key ?? "" : "";
    if (!groups.length || groups[groups.length - 1].key !== key) groups.push({ key, items: [] });
    groups[groups.length - 1].items.push(v);
  }
  for (const g of groups) g.n = String(g.items.length);
  if (groups.length && moreLeft()) groups[groups.length - 1].n += "+";   // it may go on in the next page
  return groups;
}

function renderLibrary() {
  const lib = $("#library"), playingId = currentPlayingId();
  const filtered = Object.keys(filterObj()).length > 0;
  $("#empty").hidden = state.items.length > 0 || filtered;
  $("#no-results").hidden = state.items.length > 0 || !filtered || playlistTree();
  lib.className = "grid" + (state.view === "list" ? " list" : "") + (state.selected.size ? " selecting" : "");
  if (state.view === "tree") { lib.className = "grid tree" + (state.selected.size ? " selecting" : ""); renderTreeView(); renderBulk(); renderMore(); return; }
  const groups = groupsOf(state.items);
  if (state.view === "grid") {
    lib.innerHTML = groups.map((g) => {
      const collapsed = state.collapsed.has(g.key);
      const head = state.group ? `<div class="group-h" data-group="${esc(g.key)}"><span class="chev">${collapsed ? "▸" : "▾"}</span><h3>${esc(g.key)}</h3><span class="muted">${g.n}</span></div>` : "";
      return head + (collapsed ? "" : g.items.map((v) => cardHtml(v, playingId)).join(""));
    }).join("");
  } else {
    const th = LIST_COLS.map(([label, sortKey, cls]) =>
      `<th class="${cls || ""}${sortKey === state.sort ? " sorted" : ""}" ${sortKey ? `data-sort="${sortKey}"` : ""}>${label}${sortKey === state.sort ? (state.order === "asc" ? " ↑" : " ↓") : ""}</th>`).join("");
    const body = groups.map((g) => {
      const collapsed = state.collapsed.has(g.key);
      const head = state.group ? `<tr class="group-row" data-group="${esc(g.key)}"><td colspan="${LIST_COLS.length}">${collapsed ? "▸" : "▾"} ${esc(g.key)} <span class="muted">${g.n}</span></td></tr>` : "";
      return head + (collapsed ? "" : g.items.map((v) => rowHtml(v, playingId)).join(""));
    }).join("");
    lib.innerHTML = `<table><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table>`;
  }
  renderBulk();
  checkMore();   // still near the end after this page (a tall screen): fetch the next one
}

function renderBulk() {
  const n = state.allMatching ? state.total : state.selected.size;
  $("#bulk").hidden = n === 0;
  $("#bulk-count").textContent = state.allMatching ? `All ${state.total} matching` : `${n} selected`;
  const all = $("#select-all");
  if (playlistTree()) {   // everything in every playlist, once they are all loaded
    const ids = playlistTreeIds();
    all.checked = state.playlists.every((p) => state.plItems.has(p.id)) && ids.size > 0 && [...ids].every((i) => state.selected.has(i));
  } else all.checked = state.allMatching || (state.items.length > 0 && !moreLeft() && state.selected.size === state.items.length);
  all.indeterminate = !all.checked && state.selected.size > 0;
}

// library interactions (event delegation)
$("#library").addEventListener("click", async (e) => {
  if (e.target.closest("[data-options]")) return;
  const gh = e.target.closest("[data-group]");
  if (gh) { const k = gh.dataset.group; state.collapsed.has(k) ? state.collapsed.delete(k) : state.collapsed.add(k); renderLibrary(); return; }
  const th = e.target.closest("th[data-sort]");
  if (th) { const s = th.dataset.sort; if (state.sort === s) state.order = state.order === "asc" ? "desc" : "asc"; else { state.sort = s; state.order = ["title", "channel"].includes(s) ? "asc" : "desc"; } syncToolbar(); persist(); loadLibrary(); return; }
  const chip = e.target.closest("[data-tag]");
  if (chip) { e.stopPropagation(); filterTag(chip.dataset.tag); return; }
  const tn = e.target.closest(".tnode");
  if (tn) { treeNodeClick(e, tn); return; }
  const el = e.target.closest("[data-id]");
  if (!el) return;
  const id = Number(el.dataset.id);
  const act = e.target.closest("[data-act]");
  if (act) {
    e.stopPropagation();
    if (act.dataset.act === "play") playOnTv(id);
    if (act.dataset.act === "queue") bulk("queue", [id]);
    if (act.dataset.act === "keep") keepVideo(id);
    if (act.dataset.act === "browser") browserPlay([id]);
    if (["up", "down", "plremove"].includes(act.dataset.act)) { playlistItem(act.dataset.act, id); return; }
    if (act.dataset.act === "retry") api(`/api/videos/${id}/retry`, { method: "POST" }).then(() => toast("Retrying", "ok")).catch((err) => toast(err.message, "error"));
    return;
  }
  if (e.target.classList.contains("sel-hit")) return;   // beside the checkbox: the browser now clicks the checkbox itself
  if (e.target.classList.contains("sel-box") || e.ctrlKey || e.metaKey) {
    if (state.allMatching) { state.allMatching = false; state.items.forEach((v) => state.selected.add(v.id)); }
    state.selected.has(id) ? state.selected.delete(id) : state.selected.add(id);
    if (e.target.type !== "checkbox") e.preventDefault();
    renderLibrary();
    return;
  }
  openDrawer(id);
});
// One native action dialog for all video grids, including cards near a screen edge.
const actions = $("#video-actions");
let optionsRequest = 0;
document.addEventListener("click", async e => {
  const button = e.target.closest("[data-options]");
  if (!button) return;
  const seq = ++optionsRequest;
  try {
    const v = await api("/api/videos/" + button.dataset.options);
    if (seq !== optionsRequest || !button.offsetWidth) return;
    $("#action-title").textContent = v.title;
    for (const b of $$("button", actions)) {
      if (b.value === "browser") b.hidden = v.status !== "done";
      if (["play","queue"].includes(b.value)) b.hidden = ["failed","cancelled"].includes(v.status);
      if (b.value === "later") b.textContent = v.later ? "Remove from Watch Later" : "Watch Later";
    }
    actions.returnValue = "";
    actions.showModal();
    actions.onclose = async () => {
      try {
        switch (actions.returnValue) {
          case "details": openDrawer(v.id); break;
          case "play": playOnTv(v.id); break;
          case "queue": bulk("queue", [v.id]); break;
          case "browser": browserPlay([v.id]); break;
          case "later": await home.later(v.id, v.later); if (filtersOn("later")) loadLibrary(); break;
        }
      } catch (err) { toast(err.message, "error"); }
    };
  } catch (err) { toast(err.message, "error"); }
});

document.addEventListener("error", e => {
  if (e.target instanceof HTMLImageElement && e.target.getAttribute("src") !== PLACEHOLDER) e.target.src = PLACEHOLDER;
}, true);
// animated preview on hover
document.addEventListener("mouseover", (e) => {
  const img = e.target.closest?.(".media, tr.item, .tleaf, .cover")?.querySelector("img[data-preview]");
  if (reducedMotion.matches) return;
  if (img && img.dataset.preview && !img.dataset.still) { img.dataset.still = img.src; img.src = img.dataset.preview; }
});
document.addEventListener("mouseout", (e) => {
  const box = e.target.closest?.(".media, tr.item, .tleaf, .cover");
  if (!box || box.contains(e.relatedTarget)) return;
  const img = box.querySelector("img[data-still]");
  if (img) { img.src = img.dataset.still; delete img.dataset.still; }
});

$("#select-all").addEventListener("change", async (e) => {
  state.selected.clear();
  if (playlistTree()) {   // the videos the tree holds, not the whole library: load every playlist first
    state.allMatching = false; state.allMatchingFilter = null;
    if (e.target.checked) {
      const gen = state.selected.gen;
      await Promise.all(state.playlists.map((p) => loadTreePlaylist(p.id)));
      if (!playlistTree() || gen !== state.selected.gen || !e.target.checked) return;   // changed meanwhile
      playlistTreeIds().forEach((i) => state.selected.add(i));
    }
    renderLibrary();
    return;
  }
  state.allMatching = e.target.checked;
  state.allMatchingFilter = state.allMatching ? matchFilter() : null;
  renderLibrary();
});
$("#bulk-clear").addEventListener("click", () => { state.selected.clear(); state.allMatching = false; renderLibrary(); });
$$("[data-bulk]").forEach((b) => b.addEventListener("click", () => bulk(b.dataset.bulk)));

async function bulk(action, ids) {
  const body = { action, sort: state.sort, order: state.order, filter: matchFilter(), tv_id: state.tvId };
  if (ids) body.ids = ids;
  else if (!state.allMatching) {   // only what the view shows, never a selection left over from another view
    const shown = playlistTree() ? playlistTreeIds() : new Set(state.items.map((v) => v.id));
    body.ids = [...state.selected].filter((i) => shown.has(i));
    if (!body.ids.length) { toast("Nothing selected", "error"); return; }
  }
  else if (!state.allMatchingFilter) { toast("Select the videos again", "error"); return; }
  else body.filter = state.allMatchingFilter;   // what was selected, even if the filter changed since
  const count = body.ids ? body.ids.length : state.total;
  if (action === "timer") body.action = "ids";   // the playable ones in order, then the timer dialog
  if (action === "delete" && !await confirmAction(`Delete ${count} video${count === 1 ? "" : "s"}?\n\nDownloaded videos: the file is deleted.\nVideos from server folders: only removed from the library (the file stays; a rescan adds it back unless you remove the folder in Settings).`)) return;
  if (action === "move") { const folder = await askFolder(); if (folder == null) return; body.folder = folder; }
  if (action === "share" && !confirm(`Share ${count} video${count === 1 ? "" : "s"} with everyone? All users (and guests, if guest mode is on) will see them.`)) return;
  if (action === "owner") {
    const users = await api("/api/users");
    const v = await pick({ title: `Owner of ${count} video${count === 1 ? "" : "s"}`, ok: "Set owner",
      options: [{ value: "0", label: "— nobody (admins only)" }, ...users.map((u) => ({ value: String(u.id), label: u.username }))] });
    if (v == null) return; body.owner_id = Number(v.value);
  }
  if (action === "tag" || action === "untag") {
    const v = await pick({ title: `${action === "tag" ? "Tag" : "Remove a tag from"} ${count} video${count === 1 ? "" : "s"}`, ok: action === "tag" ? "Tag" : "Remove",
      newPlaceholder: action === "tag" ? "…or a new tag" : "", options: state.tagNames.map((t) => ({ value: t.value, label: `${t.value} — ${t.n}` })) });
    if (v == null) return;
    body.tags = [cleanTag(v.name || v.value)];
  }
  if (action === "playlist") {
    const lists = (await api("/api/playlists")).filter((p) => p.can_change && !p.smart);
    const v = await pick({ title: `Add ${count} video${count === 1 ? "" : "s"} to playlist`, ok: "Add", newPlaceholder: "…or new playlist name",
      options: lists.map((p) => ({ value: String(p.id), label: `${p.name} — ${p.n}` })) });
    if (v == null) return;
    try { body.playlist_id = v.name ? (await api("/api/playlists", { method: "POST", body: { name: v.name } })).id : Number(v.value); }
    catch (err) { toast(err.message, "error"); return; }
    if (!body.playlist_id) return;
  }
  try {
    const r = await api("/api/videos/bulk", { method: "POST", body });
    if (action === "browser") { browserPlay(r.ids, r.skipped); return; }
    if (action === "timer") {
      if (!r.ids.length) { toast("Nothing playable selected", "error"); return; }
      const pl = currentPlaylist();
      if (pl && state.allMatching && state.sort === "position") { openTimers("start", { playlist_id: pl.id, label: `Playlist: ${pl.name}` }); return; }
      openTimers("start", { ids: r.ids, label: r.ids.length === 1 ? ((await videoInfo(r.ids[0]))?.title || "1 video") : `${r.ids.length} videos` });
      return;
    }
    const changes = ["delete", "move", "pin", "unpin", "private", "share", "owner"];
    toast({ play: `Playing ${r.count} video(s) in order`, queue: `Queued ${r.count}`, delete: `Deleted ${r.count}`, move: `Moved ${r.count}`, pin: `Pinned ${r.count}`, unpin: `Unpinned ${r.count}`,
      private: `${r.count} made private`, share: `${r.count} shared`, owner: `Owner set on ${r.count}`, watched: `${r.count} marked watched`, unwatched: `${r.count} marked unwatched`,
      playlist: `Added ${r.count} to the playlist`, tag: `Tagged ${r.count} with ${body.tags?.[0]}`, untag: `Removed ${body.tags?.[0]} from ${r.count}` }[action] +
      (r.skipped ? ` · ${r.skipped} skipped (${(r.errors || []).join("; ") || (changes.includes(action) ? "not yours, or private" : action === "playlist" ? "already in it" : "not available")})` : ""),
      r.skipped && !r.count ? "error" : "ok", r.errors?.length ? 8000 : 4500);
    if (["delete", "move"].includes(action)) { state.selected.clear(); state.allMatching = false; }
    if (["private", "share", "owner"].includes(action)) refreshMe();
    if (["playlist", "tag", "untag"].includes(action)) loadFacets();
    scheduleReload();
  } catch (err) { toast(err.message, "error"); }
}

// A small dialog: pick one of `options` ({value, label}) or, with newPlaceholder, type a new name.
// Resolves to {value, name} (name = the typed text, "" if none) or null when cancelled.
function pick({ title, options, ok = "OK", newPlaceholder = "" }) {
  $("#pick-title").textContent = title;
  $("#pick-ok").textContent = ok;
  const sel = $("#pick-select"), inp = $("#pick-new");
  sel.innerHTML = options.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("");
  sel.hidden = !options.length;
  inp.hidden = !newPlaceholder; inp.placeholder = newPlaceholder; inp.value = "";
  const dlg = $("#pick-dialog");
  dlg.showModal();
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" && (sel.value || inp.value.trim()) ? { value: sel.value, name: inp.value.trim() } : null), { once: true });
  });
}

async function askFolder() {
  const folders = await api("/api/folders");
  $("#move-folder").innerHTML = folders.map((f) => `<option value="${esc(f.value)}">${f.value ? esc(f.value) : "(library root)"} — ${f.n}</option>`).join("");
  $("#move-new").value = "";
  const dlg = $("#move-dialog");
  dlg.showModal();
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? ($("#move-new").value.trim() || $("#move-folder").value) : null), { once: true });
  });
}

// mode: undefined | "start" (from the start point) | "resume" (continue); dark: with the screen off (sound only)
async function playOnTv(id, mode, dark = false) {
  if (!state.tvId) { toast("Add a TV first (TVs tab)", "error"); return; }
  try {
    const q = new URLSearchParams();
    if (mode === "start") q.set("from_start", "true");
    if (mode === "resume") q.set("resume", "true");
    if (dark) q.set("screen_off", "true");
    await api(`/api/player/${state.tvId}/play/${id}${q.size ? "?" + q : ""}`, { method: "POST" });
    toast("Playing on TV", "ok");
  } catch (err) { toast(err.message, "error"); }
}

// ---------- toolbar / filters ----------
function syncToolbar() {
  $("#sort").value = state.sort;
  $("#order").textContent = state.order === "asc" ? "↑" : "↓";
  $("#group").value = state.group;
  for (const view of ["grid", "list", "tree"]) {
    const button = $("#view-" + view);
    button.classList.toggle("active", state.view === view);
    button.setAttribute("aria-pressed", String(state.view === view));
  }
  $("#group-label").hidden = state.view === "tree";
  $("#tree-by-label").hidden = $("#tree-expand").hidden = state.view !== "tree";
  $("#tree-by").value = state.treeBy;
  renderTree();
  syncRows();
  $("#sort option[value=position]").hidden = !state.filters.playlist;
  $("#sort option[value=relevance]").hidden = !state.q;
  $("#order").disabled = state.sort === "relevance";   // best first, always
  $("#q-opts").hidden = !state.q;
  $("#q-match").value = state.qMatch; $("#q-in").value = state.qIn;
  renderPlBar();
  renderCrumbs();
  $("#tf-smart").hidden = !state.filters.tags && !state.filters.tags_any;
  const n = finishedRows().length;
  $("#filter-count").hidden = !n; $("#filter-count").textContent = n;
  const m = n + (state.group ? 1 : 0);   // phone: what is set behind "Sort & filter"
  $("#tb-more-count").hidden = !m; $("#tb-more-count").textContent = m;
}
// A search sorts by Best match; clearing it brings back the sort from before (unless another one was picked meanwhile).
function setQuery(q) {
  const had = !!state.q;
  state.q = q; state.allMatching = false;
  if (!had && q && state.sort !== "relevance" && !state.filters.playlist) {
    state.preSearch = { sort: state.sort, order: state.order };
    state.sort = "relevance";
  } else if (had && !q && state.sort === "relevance") {
    ({ sort: state.sort, order: state.order } = state.preSearch || { sort: "added", order: "desc" });
    state.preSearch = null;
  }
}
for (const [id, key] of [["#q-match", "qMatch"], ["#q-in", "qIn"]])
  $(id).addEventListener("change", (e) => { state[key] = e.target.value; state.allMatching = false; persist(); loadLibrary(); });
let qTimer;
$("#q").addEventListener("input", (e) => { clearTimeout(qTimer); qTimer = setTimeout(() => {
  setQuery(e.target.value.trim());
  if (state.viewId != null) { state.viewId = null; renderViewPick(); }
  syncToolbar();
  loadLibrary();
}, 250); });
$("#sort").addEventListener("change", (e) => { state.sort = e.target.value; state.order = ["title", "channel"].includes(state.sort) ? "asc" : "desc"; syncToolbar(); persist(); loadLibrary(); });
$("#order").addEventListener("click", () => { state.order = state.order === "asc" ? "desc" : "asc"; syncToolbar(); persist(); loadLibrary(); });
$("#group").addEventListener("change", (e) => { state.group = e.target.value; state.collapsed.clear(); persist(); loadLibrary(); });
$("#view-grid").addEventListener("click", () => { const was = state.view; switchView(() => (state.view = "grid")); syncToolbar(); persist(); was === "tree" ? loadLibrary() : renderLibrary(); });
$("#view-list").addEventListener("click", () => { const was = state.view; switchView(() => (state.view = "list")); syncToolbar(); persist(); was === "tree" ? loadLibrary() : renderLibrary(); });
$("#view-tree").addEventListener("click", () => { switchView(() => (state.view = "tree")); syncToolbar(); persist(); loadLibrary(); });
$("#tree-by").addEventListener("change", (e) => { switchView(() => (state.treeBy = e.target.value)); persist(); renderLibrary(); });
function showFilters(open) {
  $("#filters").hidden = !open;
  $("#filters-toggle").setAttribute("aria-expanded", String(open));
}
$("#filters-toggle").onclick = () => showFilters($("#filters").hidden);
$("#filters-done").onclick = () => {
  showFilters(false);
  $("#q").focus({preventScroll: true});
  $(".toolbar").scrollIntoView();
};
$("#tb-more").addEventListener("click", () => {
  if (!$(".toolbar").classList.contains("more-open")) showFilters(false);
});
// ---------- the condition builder ----------
// rows: [[condition, …OR alternatives], …], joined with AND. A condition is { f: field, op, v, v2 }; one without a value
// is unfinished and filters nothing. state.filters stays the truth: a row without alternatives is kept in it as plain
// keys (channel, not_channel, …); one with alternatives, or whose key is taken, goes to state.filters.any_of.
const MAX_ROWS = 20, MAX_ALTERNATIVES = 10;   // as in library.py
const IS_NOT = [["is", "is"], ["not", "is not"]], IS = [["is", "is"]];
const DATE_OPS = [["on", "on"], ["after", "on or after"], ["before", "on or before"], ["between", "between"]];
const facetOptions = (key, rootLabel) => () => (state.facets?.[key] || []).filter((r) => r.value !== "" || rootLabel)
  .map((r) => (r.value === "" ? ["/", rootLabel, r.n] : [r.value, r.value, r.n]));
function folderTreeOptions() {
  const out = [], walk = (node) => [...node.children.values()].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }))
    .forEach((c) => { out.push([c.path, c.path, c.total]); walk(c); });
  walk(folderTree(state.facets?.folders || []));
  return out;
}
const dateField = (label, field) => ({ label, type: "date", ops: DATE_OPS, field });
const FIELDS = {
  folder: { label: "Folder", ops: [...IS_NOT, ["under", "is or is under"], ["not_under", "is not under"]], dynamic: true,
    options: (op) => (op.endsWith("under") ? folderTreeOptions() : facetOptions("folders", "(library root)")()) },
  channel: { label: "Channel", ops: IS_NOT, dynamic: true, options: facetOptions("channels") },
  tags: { label: "Tags", type: "tags", ops: [["tags", "has all of"], ["tags_any", "has any of"], ["tags_not", "has none of"]] },
  playlist: { label: "Playlist", ops: IS_NOT, member: true, dynamic: true, options: () => state.playlists.map((p) => [String(p.id), p.name, p.n]) },
  length: { label: "Length", ops: IS_NOT, options: () => [["0-300", "< 5 min"], ["300-1200", "5–20 min"], ["1200-3600", "20–60 min"], ["3600-", "> 1 h"]] },
  mylist: { label: "My list", ops: IS, member: true, options: () => [["later", "Watch Later"], ["resumable", "Continue watching"]] },
  watched: { label: "Watched", ops: IS, options: () => [["false", "Not by me"], ["true", "By me"], ["nobody", "By nobody"], ["anyone", "By anyone"]] },
  date_added: dateField("Date added", "added"),
  date_watched: dateField("Date watched by me", "watched"),
  date_watched_any: dateField("Date watched by anyone", "watched_any"),
  date_uploaded: dateField("Date uploaded", "uploaded"),
  min_height: { label: "Quality", ops: [["is", "at least"]], options: () => [["720", "720p"], ["1080", "1080p"], ["2160", "4K"]] },
  status: { label: "Status", ops: IS_NOT, options: () => [["done", "Downloaded"], ["active", "In progress"], ["linked", "Not saved (played without saving)"], ["failed", "Failed"]] },
  source: { label: "Source", ops: IS_NOT, dynamic: true, options: facetOptions("sources") },
  submitted_by: { label: "Sent by", ops: IS_NOT, dynamic: true, options: facetOptions("submitters") },
  owner: { label: "Owner", ops: IS_NOT, member: true, dynamic: true, options: () => [["me", "Me"], ...(state.role === "admin"
    ? [["none", "— no owner"], ...(state.facets?.owners || []).map((u) => [String(u.id), u.username, u.n])] : [])] },
  visibility: { label: "Visibility", ops: IS, member: true, options: () => [["private", "🔒 Private"], ["shared", "Shared"]] },
  pinned: { label: "Pinned", ops: IS, options: () => [["true", "★ Pinned"], ["false", "Not pinned"]] },
  external: { label: "File origin", ops: IS, options: () => [["false", "Downloaded by CTV"], ["true", "Server folder"]] },
};
const splitTags = (v) => String(v || "").split(",").filter(Boolean);

// one condition → the filter keys it stands for; null = unfinished
function condFilter(c) {
  const F = FIELDS[c.f];
  if (!F || !c.v || (c.op === "between" && !c.v2)) return null;
  if (F.type === "tags") return { [c.op]: c.v };
  if (F.type === "date") return { date_field: F.field, ...(c.op !== "before" && { date_from: c.v }),
    ...(c.op !== "after" && { date_to: c.op === "between" ? c.v2 : c.v }) };
  if (c.f === "mylist") return { [c.v]: true };
  if (c.f === "folder" && c.op.endsWith("under")) return { [c.op === "under" ? "folder_tree" : "not_folder_tree"]: c.v };
  return { [c.op === "not" ? "not_" + c.f : c.f]: c.v };
}
// filter keys → conditions (a flat filter gives one for each)
function condsOf(f) {
  const out = [];
  for (const [key, val] of Object.entries(f)) {
    if (val === "" || val == null || val === false || key === "any_of") continue;
    const v = String(val), not = key.startsWith("not_"), k = not ? key.slice(4) : key;
    if (k === "folder_tree") out.push({ f: "folder", op: not ? "not_under" : "under", v });
    else if (["tags", "tags_any", "tags_not"].includes(key)) out.push({ f: "tags", op: key, v });
    else if (key === "later" || key === "resumable") out.push({ f: "mylist", op: "is", v: key });
    else if (key === "date_from" || key === "date_to") {
      if (key === "date_to" && f.date_from) continue;   // done with date_from
      const [a, b] = [f.date_from, f.date_to], op = a && b ? (a === b ? "on" : "between") : a ? "after" : "before";
      out.push({ f: "date_" + (f.date_field || "added"), op, v: a || b, v2: op === "between" ? b : "" });
    } else if (FIELDS[k]) out.push({ f: k, op: not ? "not" : "is", v });
  }
  return out;
}
const rowsFromFilters = (f) => [...condsOf(f).map((c) => [c]), ...(f.any_of || []).map((g) => g.flatMap(condsOf)).filter((g) => g.length)];
function filtersFromRows(list) {
  const flat = {}, groups = [];
  for (const row of list) {
    const alts = row.map(condFilter).filter(Boolean);
    if (!alts.length) continue;
    if (alts.length === 1 && !Object.keys(alts[0]).some((k) => k in flat)) Object.assign(flat, alts[0]);
    else groups.push(alts);
  }
  return groups.length ? { ...flat, any_of: groups } : flat;
}

let rows = [], rowsFor = null;   // rowsFor: the state.filters (as JSON) that `rows` stands for
const finishedRows = () => rows.map((row) => row.filter(condFilter)).filter((row) => row.length);
const blankCond = () => ({ f: "", op: "", v: "" });
// state.filters was changed elsewhere (tree, tag chip, saved view, …): take the rows from it, known ones in their old order
function syncRows() {
  const now = JSON.stringify(state.filters);
  if (now === rowsFor) return;
  const id = (row) => JSON.stringify(row.map(condFilter).filter(Boolean)), old = rows.map(id);
  const at = (row) => { const i = old.indexOf(id(row)); return i < 0 ? Infinity : i; };
  rows = rowsFromFilters(state.filters).map((row) => [at(row), row]).sort((a, b) => (a[0] === b[0] ? 0 : a[0] - b[0])).map((x) => x[1]);
  rowsFor = now;
  renderConditions();
}
// the rows were changed: reload only when that changes what is filtered (an unfinished row doesn't)
function applyRows(render = true) {
  const before = JSON.stringify(state.filters), playlist = String(state.filters.playlist || "");
  state.filters = filtersFromRows(rows);
  rowsFor = JSON.stringify(state.filters);
  if (render) renderConditions();
  if (rowsFor === before) return;
  if (String(state.filters.playlist || "") !== playlist) playlistSort();
  applyTagFilter();
}

const optionLabel = (c) => {
  const F = FIELDS[c.f], o = F.options(c.op).find((x) => x[0] === c.v);
  return o ? o[1] : c.f === "playlist" || c.f === "owner" ? "#" + c.v : c.v;
};
function valueHtml(c) {
  const F = FIELDS[c.f];
  if (F.type === "tags") return splitTags(c.v).map((t) => `<span class="chip">${esc(t)}<button type="button" data-tag-out="${esc(t)}" title="Remove" aria-label="Remove ${esc(t)}">✕</button></span>`).join("") +
    '<input data-part="tag" list="tag-list" placeholder="add tag" aria-label="Add a tag" autocomplete="off" data-noclear>';
  if (F.type === "date") return `<input type="date" data-part="v" aria-label="${c.op === "between" ? "From" : "Date"}" value="${esc(c.v)}">` +
    (c.op === "between" ? ` and <input type="date" data-part="v2" aria-label="To" value="${esc(c.v2)}">` : "");
  const options = F.options(c.op);
  // a value that is gone (a deleted channel, …) stays visible: it still filters
  const gone = c.v && !options.some((o) => o[0] === c.v) ? [[c.v, optionLabel(c), F.dynamic && state.facets ? 0 : null]] : [];
  return `<select data-part="v" aria-label="Value"><option value="">— choose —</option>${[...gone, ...options].map(([v, label, n]) =>
    `<option value="${esc(v)}"${v === c.v ? " selected" : ""}>${esc(label)}${n != null ? ` (${n})` : ""}</option>`).join("")}</select>`;
}
let condsStale = false;   // the choices changed while a control had the focus
function renderConditions() {
  const box = $("#conds"), el = box.contains(document.activeElement) ? document.activeElement : null;
  const at = el && [el.closest("[data-r]")?.dataset.r, el.closest("[data-c]")?.dataset.c, el.dataset.part];
  if (!rows.length) rows = [[blankCond()]];
  condsStale = false;
  box.innerHTML = rows.map((row, r) => `<div class="cond-group" data-r="${r}">` + row.map((c, i) => {
    const F = FIELDS[c.f];
    const fields = Object.entries(FIELDS).filter(([k, x]) => !x.member || state.me || k === c.f);
    return `<div class="cond${i ? " alt" : ""}" data-c="${i}"><span class="cond-join">${i ? "or" : r ? "and" : ""}</span>
      <select data-part="f" aria-label="Field"><option value="">— choose field —</option>${fields.map(([k, x]) => `<option value="${k}"${k === c.f ? " selected" : ""}>${x.label}</option>`).join("")}</select>
      ${F ? `<select data-part="op" aria-label="Operator">${F.ops.map(([k, label]) => `<option value="${k}"${k === c.op ? " selected" : ""}>${label}</option>`).join("")}</select>
      <span class="cond-val">${valueHtml(c)}</span>` : ""}
      ${i ? "" : `<button type="button" data-or title="Add an alternative: videos matching either one are shown"${F && row.length < MAX_ALTERNATIVES ? "" : " disabled"}>OR</button>`}
      <button type="button" class="link" data-cond-rm title="Remove this condition" aria-label="Remove this condition">✕</button></div>`;
  }).join("") + "</div>").join("");
  $("#cond-add").disabled = rows.length >= MAX_ROWS;
  if (at?.[2]) condPart(at[0], at[1], at[2])?.focus();
}
const condPart = (r, c, part) => $(`#conds [data-r="${r}"] [data-c="${c}"] [data-part="${part}"]`);
function refreshConditions() {   // new choices (facets, playlists): don't replace a control that is being used
  renderCrumbs();
  if ($("#conds").contains(document.activeElement)) condsStale = true; else renderConditions();
}
$("#conds").addEventListener("focusout", () => setTimeout(() => {
  if (condsStale && !$("#conds").contains(document.activeElement)) renderConditions();
}));
const condAt = (el) => {
  const r = Number(el.closest("[data-r]").dataset.r), i = Number(el.closest("[data-c]").dataset.c);
  return { r, i, c: rows[r][i] };
};
function addCondTag(input) {
  const name = cleanTag(input.value), { c } = condAt(input);
  input.value = "";
  if (!name) return;
  c.v = [...splitTags(c.v).filter((t) => !sameTag(t, name)), name].join(",");
  applyRows();
}
$("#conds").addEventListener("change", (e) => {
  const part = e.target.dataset.part;
  if (!part || !e.target.isConnected) return;
  if (part === "tag") { addCondTag(e.target); return; }   // picked from the suggestions
  const { c } = condAt(e.target), value = e.target.value;
  if (part === "f") {
    const F = FIELDS[value];
    Object.assign(c, { f: value, op: F ? F.ops[0][0] : "", v: "", v2: "" });
    if (value === "tags") c.op = includeKey();
  } else if (part === "op") {
    c.op = value;
    if (c.f === "folder" && value.endsWith("under") && c.v === "/") c.v = "";   // "under the root" is everything
    if (c.f === "tags" && value !== "tags_not") localStorage.setItem("ctv.tagMode", value === "tags_any" ? "any" : "all");
  } else c[part] = value;
  applyRows(part === "f" || part === "op");   // a value: its control stays as it is (a date may still be being typed)
});
$("#conds").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.dataset.part === "tag") { e.preventDefault(); addCondTag(e.target); }
});
$("#conds").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const { r, i, c } = condAt(b);
  if (b.dataset.tagOut !== undefined) { c.v = splitTags(c.v).filter((t) => t !== b.dataset.tagOut).join(","); applyRows(); condPart(r, i, "tag")?.focus(); }
  else if ("or" in b.dataset) { rows[r].push(blankCond()); renderConditions(); condPart(r, rows[r].length - 1, "f").focus(); }
  else if ("condRm" in b.dataset) {
    rows[r].splice(i, 1);
    if (!rows[r].length) rows.splice(r, 1);
    applyRows();
    (condPart(Math.min(r, rows.length - 1), 0, "f") || $("#cond-add")).focus();
  }
});
$("#cond-add").addEventListener("click", () => { rows.push([blankCond()]); renderConditions(); condPart(rows.length - 1, 0, "f").focus(); });
$("#filters-clear").addEventListener("click", () => { rows = []; applyRows(); });

// the breadcrumb line: All > Channel is X or Folder is Y > …
function condText(c) {
  const F = FIELDS[c.f], op = F.ops.find((o) => o[0] === c.op)[1];
  const value = F.type === "tags" ? splitTags(c.v).join(", ") : F.type === "date" ? c.v + (c.op === "between" ? " and " + c.v2 : "") : optionLabel(c);
  return `${F.label} ${op} ${value}`;
}
function renderCrumbs() {
  const list = finishedRows();
  $("#crumbs").hidden = !list.length;
  $("#crumbs").innerHTML = '<button class="link" data-crumb="-1" title="Clear all filters">All</button>' + list.map((row, i) => {
    const text = esc(row.map(condText).join(" or "));
    return `<span class="muted" aria-hidden="true">›</span><span class="crumb">${i < list.length - 1
      ? `<button class="link" data-crumb="${i}" title="Remove the conditions after this one">${text}</button>` : `<span>${text}</span>`}<button class="link crumb-x" data-crumb-rm="${i}" title="Remove this condition" aria-label="Remove: ${text}">✕</button></span>`;
  }).join("");
}
$("#crumbs").addEventListener("click", (e) => {
  const to = e.target.closest("[data-crumb]"), rm = e.target.closest("[data-crumb-rm]");
  if (to) rows = finishedRows().slice(0, Number(to.dataset.crumb) + 1);
  else if (rm) rows.splice(rows.indexOf(rows.filter((row) => row.some(condFilter))[Number(rm.dataset.crumbRm)]), 1);
  else return;
  applyRows();
});
// guests have no Watch Later or Continue watching: leave out such conditions kept in this browser
function dropMemberLists() {
  state.filters = filtersFromRows(rowsFromFilters(state.filters).map((row) => row.filter((c) => c.f !== "mylist")));
}

async function loadFacets() {
  try {
    const f = await api("/api/facets");
    state.tagNames = f.tags || [];
    state.facets = f;
    $("#tag-list").innerHTML = state.tagNames.map((t) => `<option value="${esc(t.value)}">`).join("");
    if (state.me) {
      state.playlists = await api("/api/playlists").catch(() => state.playlists);
      renderPlBar();
    }
    renderTree();
    refreshConditions();
  } catch {}
}

// ---------- playlists ----------
// Choosing a playlist shows it in its own order; leaving it goes back to the usual sort.
function playlistSort() {
  if (state.filters.playlist) { state.sort = "position"; state.order = "asc"; state.group = ""; }
  else if (state.sort === "position") { state.sort = "added"; state.order = "desc"; }
}
const currentPlaylist = () => state.playlists.find((p) => String(p.id) === String(state.filters.playlist || ""));
const plEditable = () => { const p = currentPlaylist(); return !!p && !p.smart && p.can_change && state.sort === "position" && state.order === "asc" && !state.group; };
const plCtl = () => (plEditable() ? '<span class="pl-ctl"><button data-act="up" title="Move up">↑</button><button data-act="down" title="Move down">↓</button><button data-act="plremove" title="Remove from this playlist (the video stays in the library)">✕</button></span>' : "");
function renderPlBar() {
  const p = currentPlaylist();
  $("#pl-bar").hidden = !p;
  if (!p) return;
  $("#pl-name").textContent = p.name;
  $("#pl-owner").textContent = `· ${p.n} video${p.n === 1 ? "" : "s"}${p.owner ? " · by " + p.owner : ""}` +
    (p.smart ? ` · smart: ${ruleText(p.rule)}` : p.can_change ? " · use ↑ ↓ ✕ to arrange it" : "");
  $("#pl-edit").hidden = !p.can_change;
  $("#pl-rule").hidden = !p.smart;
}
const ruleText = (r) => [r.all?.length && "has " + r.all.join(" + "), r.any?.length && (r.all?.length ? "and any of " : "any of ") + r.any.join(", "),
  r.none?.length && "not " + r.none.join(", ")].filter(Boolean).join(" · ");
$("#pl-timer").addEventListener("click", () => { const p = currentPlaylist(); if (p) openTimers("start", { playlist_id: p.id, label: `Playlist: ${p.name}` }); });
async function playlistItem(act, id) {
  const p = currentPlaylist(); if (!p) return;
  let i = state.items.findIndex((v) => v.id === id);
  try {
    // moving down needs the video after the next one: it may be on a page not loaded yet
    if (act === "down" && i + 2 >= state.items.length && moreLeft()) { await loadMore(); i = state.items.findIndex((v) => v.id === id); }
    if (act === "down" && i + 2 >= state.items.length && moreLeft()) return;
    if (act === "plremove") await api(`/api/playlists/${p.id}/remove`, { method: "POST", body: { ids: [id] } });
    else {
      if ((act === "up" && i <= 0) || (act === "down" && i >= state.items.length - 1)) return;
      const before = act === "up" ? state.items[i - 1].id : state.items[i + 2]?.id ?? null;
      await api(`/api/playlists/${p.id}/move`, { method: "POST", body: { video_id: id, before_id: before } });
    }
    await loadLibrary();
    if (act === "plremove") loadFacets();
  } catch (err) { toast(err.message, "error"); }
}
$("#pl-close").addEventListener("click", () => { delete state.filters.playlist; playlistSort(); syncToolbar(); persist(); loadLibrary(); });
$("#pl-rule").addEventListener("click", () => { const p = currentPlaylist(); if (p) openSmart(p); });
$("#pl-rename").addEventListener("click", async () => {
  const p = currentPlaylist(); if (!p) return;
  const name = await askText("New name of the playlist", p.name, { ok: "Rename" }); if (!name) return;
  try { await api(`/api/playlists/${p.id}`, { method: "PATCH", body: { name } }); await loadFacets(); } catch (err) { toast(err.message, "error"); }
});
$("#pl-delete").addEventListener("click", async () => {
  const p = currentPlaylist(); if (!p) return;
  if (!await confirmAction(`Delete the playlist "${p.name}"? Its videos stay in the library.`)) return;
  try {
    await api(`/api/playlists/${p.id}`, { method: "DELETE" });
    delete state.filters.playlist; playlistSort(); syncToolbar(); persist(); loadFacets(); loadLibrary();
  } catch (err) { toast(err.message, "error"); }
});

// ---------- tags ----------
const tagsIn = (k) => (state.filters[k] ? String(state.filters[k]).split(",").filter(Boolean) : []);
function setTags(k, names) { if (names.length) state.filters[k] = [...new Set(names)].join(","); else delete state.filters[k]; }
// "has all of" or "has any of": what the filter holds, else the mode last chosen
const includeKey = () => (state.filters.tags_any ? "tags_any" : state.filters.tags ? "tags" : localStorage.getItem("ctv.tagMode") === "any" ? "tags_any" : "tags");
const cleanTag = (t) => String(t || "").replace(/,/g, " ").trim().replace(/^#+/, "").replace(/\s+/g, " ").slice(0, 40).trim();
const sameTag = (a, b) => a.toLowerCase() === b.toLowerCase();
function applyTagFilter() { state.allMatching = false; syncToolbar(); persist(); loadLibrary(); }
// show videos with this tag (from a chip on a card or in the details)
function filterTag(name) {
  setTags("tags_not", tagsIn("tags_not").filter((t) => !sameTag(t, name)));
  const k = includeKey(), inc = tagsIn(k);
  if (!inc.some((t) => sameTag(t, name))) setTags(k, [...inc, name]);
  showFilters(true);
  showTab("library");
  applyTagFilter();
}
// chips on cards / list rows: up to `max`, then "+n"
function labelChips(v, max = 3) {
  const l = v.labels || [];
  if (!l.length) return "";
  return `<div class="ctags">${l.slice(0, max).map((t) => `<span class="chip sm ${t.source}" data-tag="${esc(t.name)}" title="Show videos tagged ${esc(t.name)}">${esc(t.name)}</span>`).join("")}${l.length > max ? `<span class="muted small" title="${esc(l.slice(max).map((t) => t.name).join(", "))}">+${l.length - max}</span>` : ""}</div>`;
}
const TAG_SOURCE = { user: "Added by someone", auto: "From the folder name, the video's category or the file's genre", rule: "Added by a rule (Manage tags…)" };

async function tagVideo(id, add, remove) {
  try {
    await api(`/api/videos/${id}/tags`, { method: "POST", body: { add, remove } });
    await openDrawer(id);
    loadFacetsSoon();
    return true;
  } catch (err) { toast(err.message, "error"); return false; }
}
$("#drawer-body").addEventListener("click", async (e) => {
  const id = Number($("#drawer").dataset.id);
  const rm = e.target.closest("[data-tag-rm]");
  if (rm) { e.stopPropagation(); tagVideo(id, [], [rm.dataset.tagRm]); return; }
  const t = e.target.closest("[data-tag]");
  if (t) filterTag(t.dataset.tag);
});
$("#drawer-body").addEventListener("keydown", async (e) => {
  if (e.target.id !== "d-tag-add" || e.key !== "Enter") return;
  e.preventDefault();
  const name = cleanTag(e.target.value);
  if (name && await tagVideo(Number($("#drawer").dataset.id), [name], [])) $("#d-tag-add")?.focus();
});

// smart playlists: a tag rule instead of a list of items
function openSmart(pl) {
  const r = pl ? pl.rule : { all: tagsIn("tags"), any: tagsIn("tags_any"), none: tagsIn("tags_not"),
    sort: state.sort === "position" ? "added" : state.sort, order: state.order };
  $("#smart-title").textContent = pl ? `Smart playlist: ${pl.name}` : "New smart playlist";
  $("#smart-name").value = pl ? pl.name : [...(r.all || []), ...(r.any || [])].join(" / ");
  $("#smart-all").value = (r.all || []).join(", ");
  $("#smart-any").value = (r.any || []).join(", ");
  $("#smart-none").value = (r.none || []).join(", ");
  $("#smart-sort").value = r.sort || "added";
  if (!$("#smart-sort").value) $("#smart-sort").value = "added";
  $("#smart-order").value = r.order || "desc";
  const dlg = $("#smart-dialog");
  dlg.showModal();
  dlg.addEventListener("close", async () => {
    if (dlg.returnValue !== "ok") return;
    const list = (id) => $(id).value.split(",").map(cleanTag).filter(Boolean);
    const rule = { all: list("#smart-all"), any: list("#smart-any"), none: list("#smart-none"), sort: $("#smart-sort").value, order: $("#smart-order").value };
    const name = $("#smart-name").value.trim();
    try {
      if (pl) await api(`/api/playlists/${pl.id}`, { method: "PATCH", body: { name, rule } });
      else {
        const made = await api("/api/playlists", { method: "POST", body: { name, rule } });
        state.filters = { playlist: String(made.id) }; playlistSort(); persist();
        toast(`Smart playlist made: ${made.n} video${made.n === 1 ? "" : "s"} now`, "ok");
      }
      await loadFacets(); syncToolbar(); loadLibrary();
    } catch (err) { toast(err.message, "error"); }
  }, { once: true });
}
$("#tf-smart").addEventListener("click", () => openSmart(null));

// managing tags and rules
async function loadTagsDialog() {
  const [tags, rules] = await Promise.all([api("/api/tags"), api("/api/tag-rules")]);
  $("#tags-table").innerHTML = tags.length ? "<tr><th>Tag</th><th class=num>Videos</th><th>Made by</th><th></th></tr>" + tags.map((t) => `<tr>
    <td><a href="#" data-tf-show="${esc(t.name)}">${esc(t.name)}</a>${t.rules ? ` <span class="muted small" title="Rules add this tag">⚙ ${t.rules}</span>` : ""}</td>
    <td class="num">${t.n}</td><td class="muted">${t.auto ? "CTV (folders, metadata)" : esc(t.creator || "—")}</td>
    <td>${t.can_change ? `<button type="button" class="link" data-tag-ren="${t.id}" data-name="${esc(t.name)}">Rename</button><button type="button" class="link danger" data-tag-del="${t.id}" data-name="${esc(t.name)}">Delete</button>` : ""}</td></tr>`).join("")
    : '<tr><td class="muted">No tags yet. Add some in a video\'s details, or select videos and use 🏷 Tag….</td></tr>';
  const FIELD = { any: "Anything", title: "Title", channel: "Channel", folder: "Folder", keywords: "Keywords", description: "Description" };
  $("#rules-table").innerHTML = rules.length ? rules.map((r) => `<tr><td>${FIELD[r.field] || r.field} contains “${esc(r.contains)}”</td><td>→ <b>${esc(r.tag)}</b></td>
    <td class="muted">${esc(r.creator || "")}</td><td>${r.can_change ? `<button type="button" class="link danger" data-rule-del="${r.id}">Delete</button>` : ""}</td></tr>`).join("")
    : '<tr><td class="muted">No rules yet.</td></tr>';
}
$("#tags-manage").addEventListener("click", async () => {
  try { await loadTagsDialog(); $("#tags-dialog").showModal(); } catch (err) { toast(err.message, "error"); }
});
const retagged = (msg) => { toast(msg, "ok"); setTimeout(() => { loadTagsDialog().catch(() => {}); loadFacets(); scheduleReload(); }, 1200); };
$("#tags-dialog").addEventListener("click", async (e) => {
  const show = e.target.closest("[data-tf-show]"), ren = e.target.closest("[data-tag-ren]"), del = e.target.closest("[data-tag-del]"), rdel = e.target.closest("[data-rule-del]");
  try {
    if (show) { e.preventDefault(); $("#tags-dialog").close(); filterTag(show.dataset.tfShow); return; }
    if (ren) {
      const name = await askText("New name (the name of another tag merges the two)", ren.dataset.name, { ok: "Rename" });
      if (!name || name === ren.dataset.name) return;
      const r = await api(`/api/tags/${ren.dataset.tagRen}`, { method: "PATCH", body: { name } });
      toast(r.merged ? `Merged into ${r.name}` : `Renamed to ${r.name}`, "ok");
    } else if (del) {
      if (!await confirmAction(`Delete the tag "${del.dataset.name}" from every video?\n\nIf CTV made it from folder names or metadata, it won't be made again.`)) return;
      await api(`/api/tags/${del.dataset.tagDel}`, { method: "DELETE" });
      for (const k of ["tags", "tags_any", "tags_not"]) setTags(k, tagsIn(k).filter((t) => !sameTag(t, del.dataset.name)));
      syncToolbar(); persist();
    } else if (rdel) {
      await api(`/api/tag-rules/${rdel.dataset.ruleDel}`, { method: "DELETE" });
      retagged("Rule deleted — its tag is being removed in the background");
      return;
    } else return;
    await loadTagsDialog(); loadFacets(); scheduleReload();
  } catch (err) { toast(err.message, "error"); }
});
$("#rule-add").addEventListener("click", async () => {
  try {
    const r = await api("/api/tag-rules", { method: "POST", body: { field: $("#rule-field").value, contains: $("#rule-text").value, tag: $("#rule-tag").value } });
    $("#rule-text").value = ""; $("#rule-tag").value = "";
    retagged(`Rule added — tagging videos with ${r.tag} in the background`);
  } catch (err) { toast(err.message, "error"); }
});
$("#tags-retag").addEventListener("click", async () => {
  try { await api("/api/tags/retag", { method: "POST" }); retagged("Re-tagging every video in the background"); } catch (err) { toast(err.message, "error"); }
});

// ---------- tree: sidebar and tree view ----------
const isPhone = () => window.matchMedia("(max-width: 700px)").matches;
const lsSet = (key) => new Set(JSON.parse(localStorage.getItem(key) || "[]"));
const lsSave = (key, set) => localStorage.setItem(key, JSON.stringify([...set]));
const sideOpen = lsSet("ctv.treeSide");        // sidebar: open folder nodes ("f/cook/RaymondBlanc")
const sideClosed = lsSet("ctv.treeSections");  // sidebar: closed sections
const treeOpen = lsSet("ctv.treeOpen");        // tree view: opened deeper branches ("folder:f/cook/x")
const treeClosed = lsSet("ctv.treeClosed");    // tree view: closed top-level branches
const searchClosed = new Set(); let searchFor = "";   // tree branches closed during the current search (not saved)
let channelsAll = false;

function setTreeSide(on) {
  $("#tree").hidden = !on;
  $("#tree-backdrop").hidden = !(on && isPhone());
  $("#tree-toggle").setAttribute("aria-pressed", String(on));
  $("#tree-toggle").classList.toggle("active", on);
  $(".lib-wrap").classList.toggle("with-tree", on);
  if (!isPhone()) localStorage.setItem("ctv.tree", on ? "1" : "");
  if (on) renderTree();
}
$("#tree-toggle").addEventListener("click", () => setTreeSide($("#tree").hidden));
$("#tree-backdrop").addEventListener("click", () => setTreeSide(false));
setTreeSide(localStorage.getItem("ctv.tree") === "1" && !isPhone());

// folders as nested nodes with counts including subfolders
function folderTree(rows) {
  const root = { children: new Map(), own: 0, total: 0 };
  for (const r of rows) {
    if (!r.value) continue;
    let n = root, path = "";
    for (const seg of r.value.split("/")) {
      path = path ? path + "/" + seg : seg;
      if (!n.children.has(seg)) n.children.set(seg, { name: seg, path, children: new Map(), own: 0, total: 0 });
      n = n.children.get(seg);
      n.total += r.n;
    }
    n.own += r.n;
  }
  return root;
}
const TREE_KEYS = ["folder_tree", "folder", "channel", "tags", "tags_any", "tags_not", "playlist",
  "not_folder_tree", "not_folder", "not_channel", "not_playlist"];
function renderTree() {
  const box = $("#tree"), f = state.facets;
  if (box.hidden || !f) return;
  const F = state.filters, none = !TREE_KEYS.some(filtersOn);
  const onlyTag = F.tags && !F.tags.includes(",") && !F.tags_any && !F.tags_not ? F.tags : null;
  const row = (attrs, label, n, active, extra = "", depth = 0, chev = "") =>
    `<li><div class="tside-row${active ? " active" : ""}" ${attrs} style="--d:${depth}"><span class="tchev">${chev}</span><button class="tname item-title">${label}</button>${n != null ? `<span class="tn">${n}</span>` : ""}${extra}</div>`;
  const folders = (node, depth) => [...node.children.values()].sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }))
    .filter((c) => c.total > 0).map((c) => {
      const kids = [...c.children.values()].some((k) => k.total > 0), open = sideOpen.has("f/" + c.path);
      return row(`data-side="folder" data-v="${esc(c.path)}"`, esc(c.name), c.total, F.folder_tree === c.path, "", depth,
        kids ? `<button class="tog" data-side-tog="f/${esc(c.path)}" aria-label="${open ? "Collapse" : "Expand"}">${open ? "▾" : "▸"}</button>` : "") +
        (kids && open ? `<ul>${folders(c, depth + 1)}</ul>` : "") + "</li>";
    }).join("");
  const section = (id, title, body, count) => {
    const closed = sideClosed.has(id);
    return `<section class="tsec"><h4><button class="item-title" data-sec="${id}" aria-expanded="${!closed}"><span class="tchev">${closed ? "▸" : "▾"}</span>${title}${count != null ? ` <span class="tn">${count}</span>` : ""}</button></h4>${closed ? "" : `<ul>${body}</ul>`}</section>`;
  };
  const rootN = (f.folders.find((r) => r.value === "") || {}).n || 0;
  const tree = folderTree(f.folders);
  const ch = f.channels || [], shown = channelsAll ? ch : ch.slice(0, 15);
  box.innerHTML = `<div class="tside-head"><b>Library</b><button class="link" id="tree-close" title="Hide the tree">✕</button></div>
    <ul><li><div class="tside-row${none ? " active" : ""}" data-side="all"><span class="tchev"></span><button class="tname item-title">All videos</button></div></li></ul>` +
    section("folders", "Folders", (rootN ? row('data-side="root"', "(library root)", rootN, F.folder === "/") + "</li>" : "") + folders(tree, 0)) +
    section("channels", "Channels", shown.map((c) => row(`data-side="channel" data-v="${esc(c.value)}"`, esc(c.value), c.n, F.channel === c.value) + "</li>").join("") +
      (ch.length > 15 ? `<li><button class="link" data-side-more>${channelsAll ? "Show fewer" : `Show all ${ch.length}`}</button></li>` : ""), ch.length) +
    section("tags", "Tags", (f.tags || []).map((t) => row(`data-side="tag" data-v="${esc(t.value)}" title="Click: only this tag · Ctrl-click: add it to the tag filter"`, esc(t.value), t.n, onlyTag && sameTag(onlyTag, t.value)) + "</li>").join("") ||
      '<li class="muted small">No tags yet</li>', (f.tags || []).length) +
    (state.me ? section("playlists", "Playlists", (f.playlists || []).map((p) => row(`data-side="playlist" data-v="${p.id}"`, (p.smart ? "⚡ " : "") + esc(p.name), p.n, String(F.playlist || "") === String(p.id)) + "</li>").join("") ||
      '<li class="muted small">No playlists yet</li>', (f.playlists || []).length) : "");
}
$("#tree").addEventListener("click", (e) => {
  if (e.target.closest("#tree-close")) { setTreeSide(false); return; }
  const tog = e.target.closest("[data-side-tog]");
  if (tog) { const k = tog.dataset.sideTog; sideOpen.has(k) ? sideOpen.delete(k) : sideOpen.add(k); lsSave("ctv.treeSide", sideOpen); renderTree(); return; }
  const sec = e.target.closest("[data-sec]");
  if (sec) { const k = sec.dataset.sec; sideClosed.has(k) ? sideClosed.delete(k) : sideClosed.add(k); lsSave("ctv.treeSections", sideClosed); renderTree(); return; }
  if (e.target.closest("[data-side-more]")) { channelsAll = !channelsAll; renderTree(); return; }
  const r = e.target.closest("[data-side]");
  if (!r) return;
  const kind = r.dataset.side, v = r.dataset.v, F = state.filters;
  if (kind === "tag" && (e.ctrlKey || e.metaKey)) { filterTag(v); }
  else {
    for (const k of TREE_KEYS) { delete F[k]; }   // one place in the tree at a time
    if (kind === "folder") F.folder_tree = v;
    else if (kind === "root") F.folder = "/";
    else if (kind === "channel") F.channel = v;
    else if (kind === "tag") F.tags = v;
    else if (kind === "playlist") F.playlist = v;
    playlistSort(); applyTagFilter();
  }
  if (isPhone()) setTreeSide(false);
});

// the tree view: the loaded results nested by folder / channel / tag / playlist
const ROOT_LABEL = "(library root)";
function treeNodes() {
  const by = state.treeBy, top = new Map();
  const add = (parent, name, key, extra) => {
    if (!parent.has(name)) parent.set(name, { name, key, children: new Map(), items: [], ...extra });
    return parent.get(name);
  };
  if (by === "playlist") {
    for (const p of state.playlists) {
      const n = add(top, p.name + "\u0000" + p.id, `p/${p.id}`, { label: (p.smart ? "⚡ " : "") + p.name, pid: p.id, n: p.n });
      n.items = state.plItems.get(p.id) || [];
      n.loaded = state.plItems.has(p.id);
    }
    return top;
  }
  for (const v of state.items) {
    if (by === "folder") {
      const parts = !v.folder ? [ROOT_LABEL] : v.private || v.folder.startsWith(".private") ? ["🔒 Private"] : v.folder.split("/");
      let level = top, key = "f", node;
      for (const seg of parts) { key += "/" + seg; node = add(level, seg, key); level = node.children; }
      node.items.push(v);
    } else if (by === "channel") add(top, v.channel || "(no channel)", "c/" + (v.channel || "")).items.push(v);
    else {
      const labels = v.labels && v.labels.length ? v.labels.map((t) => t.name) : ["(no tags)"];
      for (const t of labels) add(top, t, "t/" + t.toLowerCase()).items.push(v);
    }
  }
  return top;
}
const sortedNodes = (m) => [...m.values()].sort((a, b) => {
  const last = (n) => n.name === ROOT_LABEL ? -1 : /^\(no |^🔒/.test(n.name) ? 1 : 0;
  return last(a) - last(b) || (a.label || a.name).localeCompare(b.label || b.name, undefined, { sensitivity: "base", numeric: true });
});
function subtreeItems(n, out = new Map()) {
  for (const v of n.items) out.set(v.id, v);
  for (const c of n.children.values()) subtreeItems(c, out);
  return out;
}
// a search opens every branch; ones closed during it stay closed until the search text changes
const isOpen = (n, depth) => {
  const k = state.treeBy + ":" + n.key;
  if (state.q) { if (searchFor !== state.q) { searchClosed.clear(); searchFor = state.q; } return !searchClosed.has(k); }
  return depth === 0 ? !treeClosed.has(k) : treeOpen.has(k);
};
let treeIndex = new Map();   // key → node, for clicks
// tree by playlist: it shows only videos in playlists, so "all matching" (the whole library query) can't apply
function playlistTree() { return state.view === "tree" && state.treeBy === "playlist"; }
// the playlist tree shows a different set of videos than every other view: a selection doesn't carry across
function switchView(change) {
  const was = playlistTree(); change();
  if (was !== playlistTree()) { state.selected.clear(); state.allMatching = false; state.allMatchingFilter = null; }
}
function playlistTreeIds() {
  const ids = new Set();
  for (const list of state.plItems.values()) list.forEach((v) => ids.add(v.id));
  return ids;
}
function renderTreeView() {
  if (playlistTree() && state.allMatching) { state.allMatching = false; state.allMatchingFilter = null; }
  const lib = $("#library"), playingId = currentPlayingId(), top = treeNodes();
  treeIndex = new Map();
  const leaf = (v, depth) => {
    const sel = state.selected.has(v.id) || state.allMatching;
    return `<div class="tleaf item${sel ? " sel" : ""}${playingId === v.id ? " playing" : ""}" data-id="${v.id}" style="--d:${depth}">
      <input type="checkbox" class="sel-box" ${sel ? "checked" : ""} title="Select">
      <img loading="lazy" src="${esc(thumbUrl(v))}" data-preview="${v.preview ? "/previews/" + esc(v.preview) : ""}" alt="">
      <span class="tt">${v.private ? "🔒 " : ""}${v.pinned ? "★ " : ""}<button class="item-title">${esc(v.title)}</button>${streamBadge(v)}${labelChips(v)}</span>
      <span class="num muted">${fmt.dur(v.duration)}</span>
      <span class="tq"><button data-act="play" title="Play on TV">▶</button><button data-act="queue" title="Add to TV queue">＋</button></span></div>`;
  };
  const branch = (n, depth) => {
    treeIndex.set(n.key, n);
    const all = subtreeItems(n), ids = [...all.keys()], open = isOpen(n, depth);
    const count = n.pid && !n.loaded ? n.n : ids.length;
    const secs = [...all.values()].reduce((s, v) => s + (v.duration || 0), 0);
    const nsel = ids.filter((i) => state.selected.has(i)).length, allSel = state.allMatching || (ids.length && nsel === ids.length);
    if (n.pid && open && !n.loaded) loadTreePlaylist(n.pid);
    if (!count && !n.pid) return "";
    return `<div class="tnode" data-tkey="${esc(n.key)}" style="--d:${depth}">
      <span class="tchev">${open ? "▾" : "▸"}</span><input type="checkbox" class="tsel" ${allSel ? "checked" : ""} data-ind="${!allSel && nsel ? 1 : ""}" title="Select all in here">
      <button class="tname item-title" aria-expanded="${open}">${esc(n.label || n.name)}</button><span class="muted small">${count}${secs ? " · " + fmt.dur(secs) : ""}</span>
      <span class="tq"><button data-tplay="play" title="Play all in here on the TV, in order">▶</button><button data-tplay="queue" title="Add all in here to the TV queue">＋</button></span></div>` +
      (open ? sortedNodes(n.children).map((c) => branch(c, depth + 1)).join("") +
        (n.pid && !n.loaded ? `<div class="tleaf muted small" style="--d:${depth + 1}">Loading…</div>` : n.items.map((v) => leaf(v, depth + 1)).join("")) : "");
  };
  const html = sortedNodes(top).map((n) => branch(n, 0)).join("");
  lib.innerHTML = html || `<p class="muted">${state.treeBy === "playlist" ? "No playlists yet." : "Nothing here."}</p>`;
  $$("#library .tsel[data-ind='1']").forEach((c) => (c.indeterminate = true));
}
const plLoading = new Map();   // plGen|query → its request in flight (a second caller waits for the same one)
function loadTreePlaylist(pid) {
  const q = loadTreePlaylistQuery(pid), gen = plGen, key = gen + "|" + q;
  if (plLoading.has(key)) return plLoading.get(key);
  const run = (async () => {
    try {
      const res = await fetchPages(q, Infinity);
      // the library reloaded or the filter changed meanwhile: a newer request fills it
      if (gen !== plGen || q !== loadTreePlaylistQuery(pid)) return;
      res.items.forEach((v) => state.videoCache.set(v.id, v));
      state.plItems.set(pid, res.items);
      if (playlistTree()) renderLibrary();
    } catch (err) { toast(err.message, "error"); }
    finally { plLoading.delete(key); }
  })();
  plLoading.set(key, run);
  return run;
}
function loadTreePlaylistQuery(pid) {   // a playlist's videos under the current filter, in its order
  const f = filterObj(); delete f.playlist;
  return new URLSearchParams({ ...f, ...streamsParam(), playlist: pid, sort: "position", order: "asc" }).toString();
}
function treeNodeClick(e, el) {
  const n = treeIndex.get(el.dataset.tkey);
  if (!n) return;
  const ids = [...subtreeItems(n).keys()];
  const play = e.target.closest("[data-tplay]");
  if (play) {
    e.stopPropagation();
    if (n.pid) {   // a playlist plays in its own order (also a smart one, also not loaded yet)
      const f = filterObj(); delete f.playlist;
      api("/api/videos/bulk", { method: "POST", body: { action: play.dataset.tplay, filter: { ...f, ...streamsParam(), playlist: n.pid }, sort: "position", order: "asc", tv_id: state.tvId } })
        .then((r) => toast(play.dataset.tplay === "play" ? `Playing ${r.count} video(s) in order` : `Queued ${r.count}`, "ok")).catch((err) => toast(err.message, "error"));
    } else if (ids.length) bulk(play.dataset.tplay, ids);
    return;
  }
  if (e.target.classList.contains("tsel")) {
    const on = e.target.checked;
    if (n.pid && !n.loaded) {   // a collapsed playlist: its videos aren't loaded yet
      const click = { gen: state.selected.gen, q: loadTreePlaylistQuery(n.pid) };
      pendingSel.set(n.pid, click);
      loadTreePlaylist(n.pid).then(() => {
        if (pendingSel.get(n.pid) !== click) return;   // clicked again meanwhile: that click decides
        pendingSel.delete(n.pid);
        // the selection was cleared, the view or the filter changed: this click no longer applies
        if (click.gen !== state.selected.gen || !playlistTree() || click.q !== loadTreePlaylistQuery(n.pid)) return;
        (state.plItems.get(n.pid) || []).forEach((v) => (on ? state.selected.add(v.id) : state.selected.delete(v.id)));
        renderLibrary();
      });
      return;
    }
    if (state.allMatching) { state.allMatching = false; state.items.forEach((v) => state.selected.add(v.id)); }
    ids.forEach((i) => (on ? state.selected.add(i) : state.selected.delete(i)));
    renderLibrary();
    return;
  }
  const depth = Number(el.style.getPropertyValue("--d")), k = state.treeBy + ":" + n.key;
  if (state.q) searchClosed.has(k) ? searchClosed.delete(k) : searchClosed.add(k);
  else if (depth === 0) { treeClosed.has(k) ? treeClosed.delete(k) : treeClosed.add(k); lsSave("ctv.treeClosed", treeClosed); }
  else { treeOpen.has(k) ? treeOpen.delete(k) : treeOpen.add(k); lsSave("ctv.treeOpen", treeOpen); }
  renderLibrary();
}
$("#tree-open-all").addEventListener("click", () => {
  if (state.q) { searchClosed.clear(); renderLibrary(); return; }
  const walk = (m) => { for (const n of m.values()) { treeOpen.add(state.treeBy + ":" + n.key); treeClosed.delete(state.treeBy + ":" + n.key); walk(n.children); } };
  walk(treeNodes()); lsSave("ctv.treeOpen", treeOpen); lsSave("ctv.treeClosed", treeClosed); renderLibrary();
});
$("#tree-close-all").addEventListener("click", () => {
  if (state.q) {
    const walk = (m) => { for (const n of m.values()) { searchClosed.add(state.treeBy + ":" + n.key); walk(n.children); } };
    walk(treeNodes()); renderLibrary(); return;
  }
  for (const k of [...treeOpen]) if (k.startsWith(state.treeBy + ":")) treeOpen.delete(k);
  for (const n of treeNodes().values()) treeClosed.add(state.treeBy + ":" + n.key);
  lsSave("ctv.treeOpen", treeOpen); lsSave("ctv.treeClosed", treeClosed); renderLibrary();
});

// ---------- saved views ----------
const viewParams = () => ({ q: state.q, qMatch: state.qMatch, qIn: state.qIn, filters: state.filters, sort: state.sort, order: state.order, group: state.group, view: state.view, treeBy: state.treeBy });
async function loadViews() {
  if (!state.me) return;
  try { state.views = await api("/api/views"); } catch { state.views = []; }
  renderViewPick();
}
function renderViewPick() {
  const cur = state.views.find((v) => v.id === state.viewId);
  $("#view-pick").innerHTML = `<option value="">${cur ? "" : "Saved views"}</option>` +
    state.views.map((v) => `<option value="${v.id}">${esc(v.name)}</option>`).join("") +
    `<option disabled>──────</option><option value="save">＋ Save this view…</option>` +
    (cur ? `<option value="link">🔗 Copy link to "${esc(cur.name)}"</option><option value="delete">✕ Delete "${esc(cur.name)}"</option>` : "");
  $("#view-pick").value = cur ? String(cur.id) : "";
}
function applyView(v) {
  const p = v.params || {};
  state.q = p.q || ""; $("#q").value = state.q;
  state.qMatch = p.qMatch || "words"; state.qIn = p.qIn || "any"; state.preSearch = null;
  state.filters = { ...(p.filters || {}) };
  state.sort = p.sort || "added"; state.order = p.order || "desc"; state.group = p.group || ""; state.view = p.view || state.view; state.treeBy = p.treeBy || state.treeBy;
  state.selected.clear(); state.allMatching = false; state.collapsed.clear();
  syncToolbar(); persist();
  state.viewId = v.id; renderViewPick();
  loadLibrary();
}
$("#view-pick").addEventListener("change", async (e) => {
  const val = e.target.value, cur = state.views.find((v) => v.id === state.viewId);
  try {
    if (val === "save") {
      const name = await askText("Name of this view (search, filters, sort and grouping).\nThe same name replaces a saved view.", cur?.name || "", { ok: "Save" });
      if (name) { const r = await api("/api/views", { method: "POST", body: { name, params: viewParams() } }); await loadViews(); state.viewId = r.id; toast(`Saved "${r.name}"`, "ok"); }
    } else if (val === "delete" && cur) {
      if (await confirmAction(`Delete the view "${cur.name}"?`)) { await api(`/api/views/${cur.id}`, { method: "DELETE" }); state.viewId = null; await loadViews(); }
    } else if (val === "link" && cur) {
      const url = `${location.origin}/#view=${cur.id}`;
      try { await navigator.clipboard.writeText(url); toast("Link copied: open it, or add it to your phone's home screen", "ok"); } catch { await askText("Link to this view (copy it from here)", url, { ok: "Close" }); }
    } else if (val) {
      const v = state.views.find((x) => String(x.id) === val); if (v) applyView(v);
    }
  } catch (err) { toast(err.message, "error"); }
  renderViewPick();
});
function viewFromHash() {
  const m = location.hash.match(/^#view=(\d+)$/); if (!m) return false;
  const v = state.views.find((x) => x.id === Number(m[1]));
  if (v) applyView(v); else toast("That saved view does not exist (any more)", "error");
  return true;
}

// ---------- storage (admin) ----------
const sz = (b) => (b ? fmt.size(b) : "0 B");
async function loadStorage() {
  let st;
  try { st = await api(`/api/storage?days=${Number($("#st-days").value) || 0}`); } catch (err) { toast(err.message, "error"); return; }
  const pct = (b) => (st.disk_total ? (b / st.disk_total * 100).toFixed(2) : 0);
  const orig = st.originals || { n: 0, bytes: 0 };
  const other = Math.max(0, st.disk_used - st.library.bytes - orig.bytes);
  const ret = st.retention_gb > 0 ? st.retention_gb * 1024 ** 3 : 0;
  $("#st-bar").innerHTML = `<i class="lib" style="width:${pct(st.library.bytes)}%" title="Library"></i><i class="orig" style="width:${pct(orig.bytes)}%" title="Kept originals of cut videos"></i><i class="other" style="width:${pct(other)}%" title="Other files"></i>` +
    (ret ? `<b class="ret" style="left:${Math.min(100, pct(ret))}%" title="Keep library under ${st.retention_gb} GB"></b>` : "");
  $("#st-legend").innerHTML = `<span class="sw lib"></span>Library ${sz(st.library.bytes)} (${st.library.n} videos) · ` +
    (orig.n ? `<span class="sw orig"></span>Kept originals of cut videos ${sz(orig.bytes)} (${orig.n}) · ` : "") + `<span class="sw other"></span>Other files ${sz(other)} · ` +
    `<span class="sw free"></span>Free ${sz(st.disk_free)} of ${sz(st.disk_total)}` +
    (ret ? ` · <span class="sw ret"></span>Limit ${st.retention_gb} GB (oldest unpinned shared videos are removed above it)` : " · no library size limit (Settings → Library)") +
    (st.external.n ? ` · Server folders: ${st.external.n} videos, ${sz(st.external.bytes)} (not counted)` : "");
  const line = (kind, label, x) => `<div class="row">${label}: <b>${x.n}</b> video${x.n === 1 ? "" : "s"}, <b>${sz(x.bytes)}</b>
    ${x.n ? `<button data-clean="${kind}">Show in library</button>` : ""}</div>`;
  $("#st-clean").innerHTML = line("stale", `Watched, last played on or before ${st.cutoff}`, st.stale_watched) +
    line("never", `Never watched, added on or before ${st.cutoff}`, st.never_watched) +
    `<div class="row muted">Kept originals of cut videos (<code>__remove__…</code>): <b>${orig.n}</b>, <b>${sz(orig.bytes)}</b> — removed oldest first when
      free space drops below ${st.min_free_gb} GB, or the library limit or a private space is exceeded</div>`;
  $("#st-clean").dataset.cutoff = st.cutoff;
  const tbl = (rows, cols) => rows.map((r) => `<tr>${cols.map((c) => `<td class="${c[1] || ""}">${c[0](r)}</td>`).join("")}</tr>`).join("") || '<tr><td class="muted">–</td></tr>';
  $("#st-folder").innerHTML = tbl(st.by_folder, [[(r) => esc(r.name || "(library root)")], [(r) => r.n, "num"], [(r) => sz(r.bytes), "num"]]);
  $("#st-channel").innerHTML = tbl(st.by_channel, [[(r) => esc(r.name)], [(r) => r.n, "num"], [(r) => sz(r.bytes), "num"]]);
  $("#st-owner").innerHTML = tbl(st.by_owner, [[(r) => esc(r.name)], [(r) => (r.shared_n ? `${sz(r.shared_bytes)} shared` : ""), "num"],
    [(r) => (r.private_n ? `🔒 ${sz(r.private_bytes)}` : ""), "num"]]);
}
$("#st-days").addEventListener("change", loadStorage);
$("#st-clean").addEventListener("click", (e) => {
  const b = e.target.closest("[data-clean]"); if (!b) return;
  const stale = b.dataset.clean === "stale";
  state.filters = { status: "done", pinned: "false", visibility: "shared", external: "false", watched: stale ? "anyone" : "nobody",
    date_field: stale ? "watched_any" : "added", date_to: $("#st-clean").dataset.cutoff };
  state.q = ""; $("#q").value = ""; state.preSearch = null; state.sort = "size"; state.order = "desc"; state.group = "";
  state.selected.clear(); state.allMatching = false;
  syncToolbar(); persist(); loadLibrary();
  showTab("library");
  showFilters(true);
  toast("Select the videos to remove (or tick the box for all of them), then Delete", "info", 7000);
});

// ---------- jobs strip ----------
function renderJobs() {
  const rows = [...state.jobs.values()].filter((j) => ACTIVE.includes(j.state) || j.state === "failed");
  $("#jobs").hidden = rows.length === 0;
  $("#jobs").innerHTML = rows.map((j) => {
    const pct = j.progress ?? 0;
    const label = j.state === "failed" ? "⚠ " + j.error :
      j.state === "downloading" ? `${pct.toFixed(0)}% · ${fmt.size(j.bytes)}${j.speed ? ` · ${j.speed}× realtime` : ""}` :
      { queued: "queued", resolving: "getting video info…", finalizing: "creating preview…" }[j.state] || j.state;
    return `<div class="job ${j.state}" data-id="${j.video_id}"><span class="t">${esc(j.title)}</span>
      <div class="bar"><i style="width:${j.state === "finalizing" ? 100 : pct}%"></i></div><span class="muted">${esc(label)}</span>
      ${ACTIVE.includes(j.state) ? `<button class="link" data-cancel="${j.video_id}">Cancel</button>` : `<button class="link" data-dismiss="${j.video_id}">Dismiss</button>`}</div>`;
  }).join("");
}
$("#jobs").addEventListener("click", async (e) => {
  const c = e.target.closest("[data-cancel]"), d = e.target.closest("[data-dismiss]");
  if (c) { try { await api(`/api/jobs/${c.dataset.cancel}/cancel`, { method: "POST" }); } catch (err) { toast(err.message, "error"); } }
  if (d) { state.jobs.delete(Number(d.dataset.dismiss)); renderJobs(); }
});
function onJob(j) {
  const prev = state.jobs.get(j.video_id);
  if (state.browserWait.has(j.video_id) && ["done", "failed", "cancelled"].includes(j.state)) {
    state.browserWait.delete(j.video_id);
    state.videoCache.delete(j.video_id);
    if (j.state === "done") browserPlay([j.video_id]);
  }
  state.jobs.set(j.video_id, j);
  if (j.state === "done" || j.state === "cancelled") setTimeout(() => { state.jobs.delete(j.video_id); renderJobs(); }, 1500);
  if (j.state === "failed" && prev?.state !== "failed") toast(`Failed: ${j.title}\n${j.error}`, "error", 8000);
  renderJobs();
  renderDownload();
  if (j.video_id === state.player[state.tvId]?.current) renderPlayer();
  // live-update the card overlay without re-rendering the whole library
  const card = $(`.card[data-id="${j.video_id}"] .state`);
  const v = state.items.find((x) => x.id === j.video_id);
  if (card && v && ACTIVE.includes(j.state)) card.outerHTML = cardState({ ...v, status: j.state });
  if (!prev || prev.state !== j.state) scheduleReload();
}

// ---------- TVs ----------
async function loadTvs(withStatus = false) {
  try { state.tvs = await api("/api/tvs"); } catch (err) { toast(err.message, "error"); return; }
  if (!state.tvs.find((t) => t.id === state.tvId)) state.tvId = state.tvs[0]?.id ?? null;
  persist(false);
  const opts = state.tvs.length ? state.tvs.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join("") : '<option value="">No TV yet</option>';
  $$(".tv-select").forEach((s) => { s.innerHTML = opts; s.value = state.tvId ?? ""; });
  sendSummary();
  renderTvList();
  if (withStatus) for (const t of state.tvs) refreshPlayer(t.id);
}
const QUALITIES = [360, 480, 720, 1080, 1440, 2160];
function renderTvList() {
  $("#tv-list").innerHTML = state.tvs.length ? state.tvs.map((t) => {
    const p = state.player[t.id];
    const online = p ? (p.online ? "on" : "off") : "";
    return `<div class="tv" data-tv="${t.id}">
      <div><div class="name"><span class="dot ${online}"></span>${esc(t.name)} ${t.is_default ? '<span class="pill">default</span>' : ""}</div>
        <div class="muted">${t.kind === "lg_webos" ? "LG webOS" : "DLNA"} · ${esc(t.ip)}${t.mac ? " · " + esc(t.mac) : ""}${t.kind === "lg_webos" ? (t.paired ? " · paired" : " · not paired") : ""}${p && p.state ? " · " + esc(p.state) : ""}</div></div>
      <div class="acts">
        ${t.capabilities.includes("pair") ? `<button data-tv-act="pair" class="admin-only" title="Shows a prompt on the TV — accept it with the remote">${t.paired ? "Re-pair" : "Pair"}</button>` : ""}
        ${t.capabilities.includes("wake") ? '<button data-tv-act="wake">Turn on</button>' : ""}
        ${t.capabilities.includes("power_off") ? `<button data-tv-act="off"${t.paired ? "" : ' disabled title="Pair the TV first"'}>Turn off</button>` : ""}
        <button data-tv-act="test">Check</button>
        ${t.is_default ? "" : '<button data-tv-act="default" class="admin-only">Make default</button>'}
        <button data-tv-act="delete" class="danger admin-only">Remove</button>
      </div>
      <div class="fields admin-only">
        <label>Name <input data-field="name" value="${esc(t.name)}"></label>
        <label>Max quality <select data-field="max_height">${QUALITIES.map((q) => `<option value="${q}" ${q === t.max_height ? "selected" : ""}>${q === 2160 ? "4K (2160p)" : q + "p"}</option>`).join("")}</select></label>
        <label>Start playing <select data-field="stream_mode">
          <option value="stream" ${t.stream_mode === "stream" ? "selected" : ""}>while downloading (fast)</option>
          <option value="wait" ${t.stream_mode === "wait" ? "selected" : ""}>after download (full seeking)</option></select></label>
      </div></div>`;
  }).join("") : '<p class="muted">No TV saved yet — search the network or add one by IP below.</p>';
  clearable([$("#tv-list")]);
}
$("#tv-list").addEventListener("change", async (e) => {
  const f = e.target.closest("[data-field]"); if (!f) return;
  const id = Number(e.target.closest("[data-tv]").dataset.tv);
  const v = f.dataset.field === "max_height" ? Number(f.value) : f.value;
  if (f.dataset.field === "name" && !v.trim()) return;   // emptied (✕): save once a new name is typed
  try { await api(`/api/tvs/${id}`, { method: "PATCH", body: { [f.dataset.field]: v } }); toast("Saved", "ok", 1500); loadTvs(); } catch (err) { toast(err.message, "error"); }
});
$("#tv-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-tv-act]"); if (!b) return;
  const id = Number(e.target.closest("[data-tv]").dataset.tv), act = b.dataset.tvAct;
  try {
    if (act === "pair") { b.disabled = true; b.textContent = "Accept on TV…"; const r = await api(`/api/tvs/${id}/pair`, { method: "POST" }); toast(`Paired${r.model ? " with " + r.model : ""}${r.max_height ? ` (max ${r.max_height}p)` : ""}`, "ok"); }
    if (act === "wake") { await api(`/api/player/${id}/wake`, { method: "POST" }); toast("Wake signal sent", "ok"); }
    if (act === "off") await powerOff(id);
    if (act === "test") { const p = await refreshPlayer(id); toast(p.online ? `Online — ${p.state}` : `Offline: ${p.error || ""}`, p.online ? "ok" : "error"); }
    if (act === "default") await api(`/api/tvs/${id}`, { method: "PATCH", body: { is_default: true } });
    if (act === "delete") { if (!await confirmAction("Remove this TV from CTV?", "Remove TV")) return; await api(`/api/tvs/${id}`, { method: "DELETE" }); }
  } catch (err) { toast(err.message, "error"); }
  loadTvs();
});
$("#discover").addEventListener("click", async (e) => {
  const b = e.target; b.disabled = true; b.textContent = "Searching…";
  try {
    const found = await api("/api/tvs/discover", { method: "POST" });
    $("#discovered").innerHTML = found.length ? found.map((d, i) => `<div class="tv"><div><div class="name">${esc(d.name)}</div>
      <div class="muted">${esc(d.manufacturer)} ${esc(d.model)} · ${esc(d.ip)}${d.dlna_location ? "" : " · ⚠ DLNA not enabled on this TV"}</div></div>
      <div class="acts">${d.saved_id ? '<span class="pill">saved</span>' : `<button class="primary" data-add="${i}">Add</button>`}</div></div>`).join("")
      : '<p class="muted">Nothing found. Is the TV on and on the same network? You can also add it by IP.</p>';
    $("#discovered").onclick = async (ev) => {
      const a = ev.target.closest("[data-add]"); if (!a) return;
      try { await api("/api/tvs", { method: "POST", body: found[Number(a.dataset.add)] }); toast("TV added", "ok"); a.replaceWith(Object.assign(document.createElement("span"), { className: "pill", textContent: "saved" })); loadTvs(true); }
      catch (err) { toast(err.message, "error"); }
    };
  } catch (err) { toast(err.message, "error"); }
  b.disabled = false; b.textContent = "Search the network";
});
$("#add-ip").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { const t = await api("/api/tvs", { method: "POST", body: { ip: $("#add-ip-input").value.trim() } }); toast(`Added ${t.name}`, "ok"); $("#add-ip-input").value = ""; loadTvs(true); }
  catch (err) { toast(err.message, "error", 8000); }
});
$$(".tv-select").forEach((s) => s.addEventListener("change", () => { state.tvId = tvIdOrNull(s.value); $$(".tv-select").forEach((o) => (o.value = s.value)); persist(false); sendSummary(); renderPlayer(); refreshPlayer(state.tvId); }));

// ---------- now playing ----------
async function refreshPlayer(tvId) {
  if (!tvId) return {};
  loadTimers(tvId);
  try { const p = await api(`/api/player/${tvId}`); onPlayer(p); return p; } catch (err) { return { online: false, error: err.message }; }
}
let seeking = false, volTimer;
function onPlayer(p) {
  const prevCurrent = state.player[p.tv_id]?.current;
  state.player[p.tv_id] = { ...(state.player[p.tv_id] || {}), ...p };
  if (p.tv_id === state.tvId) renderPlayer();
  if ($("#tv-list").offsetWidth && !$("#tv-list").contains(document.activeElement)) renderTvList();
  if (prevCurrent !== p.current) { renderLibrary(); home.refresh(); }
}
async function videoInfo(id) {
  if (!state.videoCache.has(id)) { try { state.videoCache.set(id, await api(`/api/videos/${id}`)); } catch { return null; } }
  return state.videoCache.get(id);
}
function renderDownload() {
  const pending = [...state.jobs.values()].find(j => ACTIVE.includes(j.state) &&
    ["play", "stream", "queue"].includes(j.action) && (j.tv_id || state.tvs[0]?.id) === state.tvId);
  const p = state.player[state.tvId];
  const text = pending && p?.current !== pending.video_id
    ? [pending.title, pending.action === "queue" ? "For queue" : "Preparing playback",
       pending.progress == null ? pending.state : Math.round(pending.progress) + "%"].join(" · ") : "";
  const box = $("#remote-download");
  box.textContent = text;
  if (text) {
    const bar = document.createElement("progress");
    bar.max = 100;
    if (pending.progress != null) bar.value = pending.progress;
    box.append(bar);
  }
}
let playerSeq = 0;   // renderPlayer() waits for video details: an older call must not overwrite a newer one
async function renderPlayer() {
  renderDownload();
  const seq = ++playerSeq;
  const p = state.player[state.tvId] || {};
  // UNKNOWN: some TVs report odd states while loading; Stop must stay reachable then
  const active = p.current && (!p.state || ["PLAYING", "PAUSED", "TRANSITIONING", "UNKNOWN"].includes(p.state));
  const waiting = p && p.waiting;   // the TV couldn't start it while downloading: starts when the download is complete
  const timers = state.timers[state.tvId] || [];
  const show = document.body.classList.contains("remote") || (!!p && (active || waiting || (p.queue && p.queue.length))) || timers.length > 0;
  $("#np").hidden = !show;
  if (!show) return;
  $("#np-tnext").textContent = timers.length ? timerText(timers[0], true) + (timers.length > 1 ? ` +${timers.length - 1}` : "") : "";
  if (!state.player[state.tvId] && timers.length) p.state = "timer set";
  const id = waiting || p.current;
  const v = id ? await videoInfo(id) : null;
  if (seq !== playerSeq) return;
  $("#np").dataset.vid = v ? v.id : "";
  const next = (p.queue || []).length ? await videoInfo(p.queue[0]) : null;
  if (seq !== playerSeq) return;
  $("#np-nextup").hidden = !(p.queue || []).length;
  $("#np-nextup").textContent = `Next: ${next ? next.title : "🔒 Private video"}${p.queue?.length > 1 ? ` (+${p.queue.length - 1} more)` : ""}`;
  $("#np-title").textContent = v ? v.title : id ? "🔒 Private video" : active ? "Playing" : (p.queue || []).length ? "Queue ready" : "Nothing playing";
  const poster = v ? thumbUrl(v) : PLACEHOLDER;
  if ($("#np-thumb").dataset.poster !== poster) {
    $("#np-thumb").dataset.poster = poster;
    $("#np-thumb").src = poster;
  }
  $("#np-state").textContent = waiting ? "starts when the download is complete" :
    (p.state || "").toLowerCase() + (p.current_kind === "stream" ? " · streaming" : "");
  const tv = state.tvs.find(t => t.id === state.tvId);
  const supports = key => tv?.capabilities.includes(key);
  const offline = tv && p.online === false;
  const dur = p.duration || (v && v.duration) || 0;
  const job = state.jobs.get(id);
  if (job && ACTIVE.includes(job.state)) $("#np-state").textContent += " · " + (job.progress == null ? job.state : Math.round(job.progress) + "% downloaded");
  $("#np-seek").disabled = !active || !!waiting || offline || !supports("seek");
  $("#np-play").disabled = !active || offline || !supports("pause");
  $("#np-next").disabled = !p.queue?.length;
  $("#np-stop").disabled = !active && !waiting;
  if (!tv) $("#np-state").textContent = "Add a TV to begin";
  if (offline && !waiting) $("#np-state").textContent = "Offline";
  for (const b of $$(".skip")) {
    b.hidden = !supports("seek");
    b.disabled = $("#np-seek").disabled;
  }
  $("#np-dur").textContent = fmt.dur(dur);
  $("#np-pos").textContent = fmt.dur(p.position || 0);
  if (!seeking) { $("#np-seek").max = Math.max(1, Math.round(dur)); $("#np-seek").value = p.position || 0; }
  $("#np-play").innerHTML = icon(p.state === "PLAYING" ? "pause" : "play");
  $("#np-play").title = p.state === "PLAYING" ? "Pause" : "Resume";
  $(".np-ctl .vol").hidden = p.volume == null || !supports("volume") || offline;
  if (p.volume != null && document.activeElement !== $("#np-vol")) $("#np-vol").value = p.volume;
  $("#np-qcount").textContent = (p.queue || []).length;
  $("#np-timer").disabled = !tv;
  $("#np-off").hidden = !supports("power_off") || !tv.paired;
  $("#np-screen").hidden = !canDark(tv);
  $("#np-screen").classList.toggle("on", !!p.screen_off);
  $("#np-screen").title = p.screen_off ? "Screen is off: turn it back on" : "Screen off: keep listening with a black screen";
  if (!$("#np-queue-list").hidden) renderQueue();
}
const renderQueue = setupQueue({ $, state, thumbUrl, videoInfo, fmt, esc, api, onPlayer, refreshPlayer, toast });
async function powerOff(tvId) {
  const p = state.player[tvId], tv = state.tvs.find((t) => t.id === tvId);
  if (p && p.current && ["PLAYING", "PAUSED"].includes(p.state) && !confirm(`Stop playback and turn off ${tv ? tv.name : "the TV"}?`)) return;
  onPlayer(await api(`/api/player/${tvId}/power_off`, { method: "POST" }));
  toast(`${tv ? tv.name : "TV"} turned off`, "ok");
}
async function ctl(action, value) {
  if (!state.tvId) return;
  try { onPlayer(await api(`/api/player/${state.tvId}/${action}`, { method: "POST", body: value == null ? {} : { value } })); }
  catch (err) { toast(err.message, "error"); }
}
$$(".skip").forEach(b => b.onclick = () => {
  const pos = state.player[state.tvId]?.position || 0;
  const max = Number($("#np-seek").max);
  ctl("seek", Math.max(0, Math.min(max > 1 ? max : Infinity, pos + Number(b.dataset.jump))));
});
$("#np-play").addEventListener("click", () => ctl(state.player[state.tvId]?.state === "PLAYING" ? "pause" : "resume"));
$("#np-stop").addEventListener("click", () => ctl("stop"));
$("#np-off").addEventListener("click", () => powerOff(state.tvId).catch((err) => toast(err.message, "error")));
$("#np-next").addEventListener("click", () => ctl("next"));
const canDark = (tv) => !!(tv && tv.capabilities.includes("screen") && tv.paired);
$("#np-screen").addEventListener("click", () => ctl(state.player[state.tvId]?.screen_off ? "screen_on" : "screen_off"));
$("#np-seek").addEventListener("input", (e) => { seeking = true; $("#np-pos").textContent = fmt.dur(Number(e.target.value)); });
$("#np-seek").addEventListener("change", async (e) => { await ctl("seek", Number(e.target.value)); seeking = false; });
$("#np-vol").addEventListener("input", (e) => { clearTimeout(volTimer); volTimer = setTimeout(() => ctl("volume", Number(e.target.value)), 250); });
// The compact player and remote share transport controls.
for (const el of [$("#np-title"), $("#np-thumb"), $("#np-expand")]) {
  el.onclick = () => {
    if (!document.body.classList.contains("remote")) return showTab("remote");
    const id = Number($("#np").dataset.vid);
    if (id) openDrawer(id);
  };
}
{
  const np = $("#np");
  // keep the page's end clear of the bar, whatever its height
  new ResizeObserver(() => document.body.style.setProperty("--np-h", `${np.hidden ? 0 : np.offsetHeight}px`)).observe(np);
}
$("#np-queue").addEventListener("click", () => {
  const list = $("#np-queue-list");
  list.hidden = !list.hidden;
  $("#np-queue").setAttribute("aria-expanded", String(!list.hidden));
  if (!list.hidden) renderQueue();
});
$("#np-queue-list").addEventListener("click", e => {
  handleQueueClick(e).catch(err => toast(err.message, "error"));
});
async function handleQueueClick(e) {
  const rm = e.target.closest("[data-qrm]"), pl = e.target.closest("[data-qplay]");
  if (rm) onPlayer(await api(`/api/player/${state.tvId}/queue/remove/${rm.dataset.qrm}`, { method: "POST" }));
  if (pl) { await api(`/api/player/${state.tvId}/queue/remove/${pl.dataset.qplay}`, { method: "POST" }); playOnTv(Number(pl.dataset.qplay)); }
  if (e.target.closest("[data-qclear]")) {
    const target = state.tvId;
    if (await confirmAction("Remove all upcoming videos? The current video will keep playing.", "Clear queue") && target === state.tvId) ctl("clear_queue");
  }
  if (e.target.closest("[data-qbrowser]")) {
    const ids = state.player[state.tvId]?.queue || [];
    const infos = await Promise.all(ids.map(videoInfo));
    const done = ids.filter((id, i) => infos[i] && infos[i].status === "done");
    browserPlay(done, ids.length - done.length);
    return;
  }
  renderQueue();
}

// ---------- timers: start or stop playback on the TV later ----------
state.timers = {};   // tv id -> pending timers (soonest first)
const tm = { what: null };   // what a start timer plays: { ids, label }, or null = what is queued on the TV then
async function loadTimers(tvId) {
  if (!tvId) return;
  try { state.timers[tvId] = await api(`/api/timers?tv_id=${tvId}`); } catch { return; }
  if (tvId === state.tvId) { renderPlayer(); if ($("#timer-dialog").open) renderTimerList(); }
}
// weekday names, Monday first (0 = Mon … 6 = Sun, as the server counts)
const DAYS = [...Array(7)].map((_, i) => new Date(2024, 0, 1 + i).toLocaleDateString([], { weekday: "short" }));
function repeatText(days, time) {
  const d = String(days);
  const which = d === "0123456" ? "every day" : d === "01234" ? `${DAYS[0]}–${DAYS[4]}` : d === "56" ? `${DAYS[5]}–${DAYS[6]}` : [...d].map((x) => DAYS[x]).join(", ");
  return `${which} at ${time}`;
}
function dateText(ts) {
  const d = new Date(ts * 1000), today = new Date().toDateString() === d.toDateString();
  const clock = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return today ? clock : d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" }) + " " + clock;
}
function whenText(t, short = false) {
  if (!t.fire_at) return t.after === "video" ? "when the video ends" : "when the queue ends";
  if (t.repeat_days) return short ? "at " + dateText(t.fire_at) + " 🔁" : `${repeatText(t.repeat_days, t.time_of_day)} (next ${dateText(t.fire_at)})`;
  return "at " + dateText(t.fire_at);
}
// a saved timer's spec (as POST /api/timers takes it) in words
function specText(sp) {
  const when = sp.in_minutes != null ? `in ${sp.in_minutes} min` : sp.time ? (sp.days ? repeatText(sp.days.join(""), sp.time) : `at ${sp.time}`)
    : sp.after === "video" ? "when the video ends" : "when the queue ends";
  return sp.kind === "stop" ? `stop${sp.power_off ? " and turn off" : ""} ${when}` : `play ${sp.label || "the queue"}${sp.screen_off ? " (screen off)" : ""} ${when}`;
}
function timerText(t, short = false) {
  if (t.kind === "stop") return (t.power_off ? (short ? "off " : "stop and turn off ") : "stop ") + whenText(t, short);
  return short ? "start " + whenText(t, true) : `play ${t.label || "the queue"}${t.screen_off ? " (screen off)" : ""} ${whenText(t)}`;
}
function openTimers(kind, what) {
  if (!state.tvId) { toast("No TV yet: add one on the TVs page", "error"); return; }
  tm.what = what;
  $(`#timer-dialog [name=tm-kind][value=${kind}]`).checked = true;
  const at = new Date(Math.ceil((Date.now() + 3600e3) / 300e3) * 300e3);   // in an hour (on a 5-minute mark), local time for the input
  $("#tm-at").value = new Date(at - at.getTimezoneOffset() * 60e3).toISOString().slice(0, 16);
  $("#tm-time").value = $("#tm-at").value.slice(11, 16);
  $("#tm-repeat").value = "";
  if (!$("#tm-days").children.length)
    $("#tm-days").innerHTML = DAYS.map((d, i) => `<label class="check"><input type="checkbox" value="${i}"${i < 5 ? " checked" : ""}> ${d}</label>`).join("");
  $("#tm-tv").textContent = "· " + (state.tvs.find((t) => t.id === state.tvId)?.name || "");
  timerForm();
  renderTimerList();
  if (tm.mini) tmMinimize(false);
  else if (!$("#timer-dialog").open) $("#timer-dialog").showModal();
  loadTimers(state.tvId);
  loadPresets(state.tvId);
}
function timerForm() {
  const kind = $("#timer-dialog [name=tm-kind]:checked").value, sel = $("#tm-when");
  const p = state.player[state.tvId] || {}, playing = p.current != null && ["PLAYING", "PAUSED", "TRANSITIONING"].includes(p.state);
  for (const o of sel.options) if (o.dataset.stop != null) o.hidden = o.disabled = kind !== "stop" || !playing;
  if (sel.selectedOptions[0]?.disabled) sel.value = "in";
  const at = sel.value === "at", rep = $("#tm-repeat").value;
  $("#tm-in-box").hidden = sel.value !== "in";
  $("#tm-rep-row").hidden = !at;
  $("#tm-at").hidden = !at || !!rep;
  $("#tm-time").hidden = !at || !rep;
  $("#tm-days").hidden = !at || rep !== "custom";
  const tv = state.tvs.find((t) => t.id === state.tvId);
  $("#tm-off-row").hidden = kind !== "stop" || !(tv && tv.capabilities.includes("power_off"));
  $("#tm-screen-row").hidden = kind !== "start" || !canDark(tv);
  $("#tm-what").innerHTML = kind === "stop" ? '<span class="muted">Stops whatever is playing on the TV then.</span>'
    : tm.what ? `Plays <b>${esc(tm.what.label)}</b> <span class="muted">(${tm.what.playlist_id ? "as it is then; " : ""}replaces the TV queue)</span>`
    : `Plays what is queued on the TV then <span class="muted">(${(p.queue || []).length} now)</span>`;
}
function renderTimerList() {
  const list = state.timers[state.tvId] || [];
  $("#tm-count").textContent = list.length ? `· ${list.length} set` : "";
  $("#tm-list").innerHTML = list.length ? list.map((t) => `<div class="tmi"><span>${t.kind === "stop" ? "⏹" : "▶"} ${esc(timerText(t))}${t.user ? ` <span class="muted">· ${esc(t.user)}</span>` : ""}</span><button class="link" data-tmdel="${t.id}">Cancel</button></div>`).join("")
    : '<p class="muted">No timers.</p>';
}
$$("#timer-dialog [name=tm-kind]").forEach((r) => r.addEventListener("change", timerForm));
$("#tm-when").addEventListener("change", timerForm);
$("#tm-repeat").addEventListener("change", timerForm);
state.presets = {};   // tv id -> saved timers
async function loadPresets(tvId) {
  if (!tvId) return;
  try { state.presets[tvId] = await api(`/api/timer-presets?tv_id=${tvId}`); } catch { return; }
  if (tvId === state.tvId) renderPresets();
}
function renderPresets() {
  const list = state.presets[state.tvId] || [];
  $("#tm-presets").innerHTML = list.length ? list.map((p) => `<div class="tmi"><span><b>${esc(p.name)}</b> · ${esc(specText(p.spec))}</span>` +
    `<button class="link" data-tmuse="${p.id}" title="Set this timer now">Set</button>` +
    (state.me && (state.role === "admin" || p.user_id === state.me.id) ? `<button class="link" data-tmpdel="${p.id}" title="Delete this saved timer">✕</button>` : "") + "</div>").join("")
    : '<p class="muted">None yet: fill in a timer above and press Save….</p>';
}
$("#tm-presets").addEventListener("click", async (e) => {
  const use = e.target.closest("[data-tmuse]"), del = e.target.closest("[data-tmpdel]");
  try {
    if (use) { const t = await api(`/api/timer-presets/${use.dataset.tmuse}/use`, { method: "POST" }); toast("Timer set: " + timerText(t), "ok"); loadTimers(state.tvId); }
    if (del && confirm("Delete this saved timer?")) { await api(`/api/timer-presets/${del.dataset.tmpdel}`, { method: "DELETE" }); loadPresets(state.tvId); }
  } catch (err) { toast(err.message, "error"); }
});
const TM_MIN_TITLES = ["Minimize: keep the page usable", "Restore"];
function tmMinimize(on) { minimizeDialog($("#timer-dialog"), $("#tm-mini"), on, TM_MIN_TITLES); tm.mini = on; }
$("#tm-mini").addEventListener("click", () => tmMinimize(!tm.mini));
$("#tm-close").addEventListener("click", () => $("#timer-dialog").close());
$("#tm-x").addEventListener("click", () => $("#timer-dialog").close());
$("#timer-dialog").addEventListener("close", () => {
  if ($("#timer-dialog").open || !tm.mini) return;   // minimized or restored, not closed
  $("#timer-dialog").classList.remove("mini"); tm.mini = false;
  $("#tm-mini").textContent = "▁"; $("#tm-mini").title = TM_MIN_TITLES[0];
});
$("#np-timer").addEventListener("click", () => openTimers(currentPlayingId() ? "stop" : "start", null));
$("#tm-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-tmdel]"); if (!b) return;
  try { await api(`/api/timers/${b.dataset.tmdel}`, { method: "DELETE" }); loadTimers(state.tvId); } catch (err) { toast(err.message, "error"); }
});
function timerBody() {   // the form as POST /api/timers takes it; null (after a message) if something is missing
  const kind = $("#timer-dialog [name=tm-kind]:checked").value, when = $("#tm-when").value;
  const body = { tv_id: state.tvId, kind, power_off: kind === "stop" && !$("#tm-off-row").hidden && $("#tm-off").checked,
    screen_off: kind === "start" && !$("#tm-screen-row").hidden && $("#tm-screen").checked };
  if (when === "in") {
    const m = Number($("#tm-min").value);
    if (!(m > 0)) { toast("How many minutes?", "error"); return null; }
    body.in_minutes = m;
  } else if (when === "at" && !$("#tm-repeat").value) {
    const d = new Date($("#tm-at").value);   // the browser's local time
    if (isNaN(d)) { toast("Choose a date and time", "error"); return null; }
    body.at = d.getTime() / 1000;
  } else if (when === "at") {   // repeating: a time of day on chosen weekdays, in this browser's time zone
    const rep = $("#tm-repeat").value;
    body.time = $("#tm-time").value;
    if (!body.time) { toast("Choose a time", "error"); return null; }
    body.days = rep === "custom" ? $$("#tm-days input:checked").map((c) => Number(c.value)) : [...rep].map(Number);
    if (!body.days.length) { toast("Choose at least one day", "error"); return null; }
    body.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  } else body.after = when;
  if (kind === "start" && tm.what) { if (tm.what.playlist_id) body.playlist_id = tm.what.playlist_id; else body.video_ids = tm.what.ids; body.label = tm.what.label; }
  return body;
}
$("#tm-add").addEventListener("click", async () => {
  const body = timerBody(); if (!body) return;
  try {
    const t = await api("/api/timers", { method: "POST", body });
    toast("Timer set: " + timerText(t), "ok");
    loadTimers(state.tvId);
  } catch (err) { toast(err.message, "error"); }
});
$("#tm-save").addEventListener("click", async () => {
  const body = timerBody(); if (!body) return;
  if (body.at != null) {   // a saved timer keeps the time of day ("at 07:00": the next 07:00 when it is set)
    const d = new Date(body.at * 1000);
    body.time = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
    body.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    delete body.at;
  }
  const suggest = body.kind === "stop" ? (body.power_off ? "Sleep" : "Stop") : tm.what?.label || "Start the queue";
  const name = await askText("Save this timer as:", suggest, { ok: "Save" });
  if (!name || !name.trim()) return;
  try {
    await api("/api/timer-presets", { method: "POST", body: { name, timer: body } });
    toast(`Saved “${name.trim()}”: set it again from Saved timers`, "ok");
    loadPresets(state.tvId);
  } catch (err) { toast(err.message, "error"); }
});

// ---------- browser player: a list of finished videos, played in order here (the TV is not touched) ----------
const bp = { ids: [], i: 0 };
function browserPlay(ids, skipped = 0) {
  const note = skipped ? ` (${skipped} not downloaded yet, skipped)` : "";
  if (!ids.length) { toast("Nothing to play in the browser" + note + ": only finished downloads can play here", "error"); return; }
  if (skipped) toast(`Playing ${ids.length} in the browser${note}`, "info");
  closeDrawer();
  bp.ids = ids;
  if ($("#bp").open) bpMinimize(false); else $("#bp").showModal();
  bpGo(0);
}
async function bpGo(i) {
  if (i < 0 || i >= bp.ids.length) return;
  bp.i = i;
  const id = bp.ids[i], video = $("#bp-video");
  const v = await api("/api/videos/" + id).catch(() => null);
  if (bp.ids[bp.i] !== id || !$("#bp").open) return;
  $("#bp-error").hidden = true;
  $("#bp-title").textContent = v ? v.title : `#${id}`;
  $("#bp-count").textContent = `${i + 1} / ${bp.ids.length}`;
  $("#bp-prev").disabled = i === 0;
  $("#bp-next").disabled = i === bp.ids.length - 1;
  video.poster = v ? thumbUrl(v) : "";
  bp.v = v; bp.endDone = false;
  video.innerHTML = captionTrack(v);
  video.src = `/media/${id}${fileVer(v)}`;
  video.play().catch(() => {});   // autoplay may be blocked until the user presses play
  const titles = await Promise.all(bp.ids.map(videoInfo));
  $("#bp-list").innerHTML = bp.ids.map((x, k) => `<li data-bpi="${k}" class="${k === i ? "cur" : ""}">${esc(titles[k] ? titles[k].title : "#" + x)}${titles[k]?.duration ? ` <span class="muted">${fmt.dur(titles[k].duration)}</span>` : ""}</li>`).join("");
  $("#bp-list .cur")?.scrollIntoView({ block: "nearest" });
}
async function browserWhenDone(id) {
  state.browserWait.add(id);   // before the lookup, so a "done" event arriving meanwhile is not missed
  state.videoCache.delete(id);
  const v = await videoInfo(id);
  if (!state.browserWait.has(id)) return;   // the job event already handled it
  if (v && v.status === "done") { state.browserWait.delete(id); browserPlay([id]); return; }
  if (v && ["failed", "cancelled"].includes(v.status)) { state.browserWait.delete(id); toast(`Can't play: ${v.error || v.status}`, "error"); return; }
  toast("Downloading — the browser player opens when the download is finished", "ok");
}
function bpNext() { if ($("#bp-auto").checked && bp.i < bp.ids.length - 1) bpGo(bp.i + 1); }
$("#bp-video").addEventListener("ended", bpNext);
// start and end points of the video
$("#bp-video").addEventListener("loadedmetadata", (e) => { if (bp.v?.play_start) e.target.currentTime = bp.v.play_start; });
$("#bp-video").addEventListener("timeupdate", (e) => {
  const end = bp.v?.play_end;
  if (end && !bp.endDone && e.target.currentTime >= end) { bp.endDone = true; e.target.pause(); bpNext(); }
});
$("#bp-video").addEventListener("error", () => {
  if (!$("#bp-video").getAttribute("src")) return;
  const last = bp.i === bp.ids.length - 1;
  $("#bp-error").textContent = "This browser can't play this file (probably its video codec). Use ▶ Play on TV or Download file." +
    (!last && $("#bp-auto").checked ? " Skipping to the next one…" : "");
  $("#bp-error").hidden = false;
  if (!last && $("#bp-auto").checked) { const at = bp.i; setTimeout(() => { if (bp.i === at && $("#bp").open) bpGo(at + 1); }, 3000); }
});
$("#bp-prev").addEventListener("click", () => bpGo(bp.i - 1));
$("#bp-next").addEventListener("click", () => bpGo(bp.i + 1));
$("#bp-list").addEventListener("click", (e) => { const li = e.target.closest("[data-bpi]"); if (li) bpGo(Number(li.dataset.bpi)); });
$("#bp-close").addEventListener("click", () => $("#bp").close());
// minimized: a small non-modal player in a corner that keeps playing while the page stays usable
// a dialog shrunk to a corner: non-modal, so the page stays usable. Its "close" event comes after the reopen.
function minimizeDialog(dlg, btn, on, [minTitle, restoreTitle]) {
  dlg.close();
  dlg.classList.toggle("mini", on);
  if (on) dlg.show(); else dlg.showModal();
  btn.textContent = on ? "⤢" : "▁";
  btn.title = on ? restoreTitle : minTitle;
}
const BP_MIN_TITLES = ["Minimize: keep playing while you browse", "Restore the full player"];
function bpMinimize(on) {
  minimizeDialog($("#bp"), $("#bp-min"), on, BP_MIN_TITLES);
  bp.mini = on;
}
$("#bp-min").addEventListener("click", () => bpMinimize(!bp.mini));
$("#bp").addEventListener("close", () => {
  if ($("#bp").open) return;   // minimized or restored, not closed
  if (bp.mini) { $("#bp").classList.remove("mini"); bp.mini = false; $("#bp-min").textContent = "▁"; $("#bp-min").title = BP_MIN_TITLES[0]; }
  const v = $("#bp-video"); v.pause(); v.removeAttribute("src"); v.load(); });

// ---------- detail drawer ----------
// the details panel's "More ▾" menu (nothing to show: no button)
const moreMenu = (items) => (items.replace(/<hr>/g, "").trim()
  ? `<span class="more"><button data-more aria-haspopup="menu" aria-expanded="false">More ▾</button><div class="menu" role="menu" hidden>${items.replace(/^\s*<hr>/, "")}</div></span>` : "");
function closeMenus(except) {
  for (const m of $$(".menu:not([hidden])")) if (m !== except) { m.hidden = true; m.previousElementSibling?.setAttribute("aria-expanded", "false"); }
}
document.addEventListener("click", (e) => { if (!e.target.closest(".more")) closeMenus(); });
let drawerSeq = 0;   // only the latest openDrawer() fills the panel (answers can arrive out of order)
async function openDrawer(id, { fromHistory = false } = {}) {
  const seq = ++drawerSeq;
  let v;
  try { v = await api(`/api/videos/${id}`); } catch (err) { if (seq === drawerSeq) toast(err.message, "error"); return; }
  if (seq !== drawerSeq) return;
  state.videoCache.set(id, v);
  const done = v.status === "done", ch = v.can_change;
  const start = v.play_start || 0, end = v.play_end ?? v.duration ?? 0;
  const resumeAt = v.my_resume_position > Math.max(30, start + 1) && (!end || v.my_resume_position < end - 30) && done ? v.my_resume_position : 0;
  const editTrim = done && ch && v.duration > 2;
  if (state.trimOpen !== id) state.trimOpen = null;   // another video: the editor starts closed
  const trimOpen = editTrim && state.trimOpen === id;
  const row = (k, val) => (val == null || val === "" || val === "–" ? "" : `<dt>${k}</dt><dd>${val}</dd>`);
  $("#drawer-body").innerHTML = `
    <div class="hero">${done ? `<video controls preload="${editTrim ? "metadata" : "none"}" poster="${esc(thumbUrl(v))}" src="/media/${v.id}${fileVer(v)}">${captionTrack(v)}</video>` : `<img src="${v.preview && !reducedMotion.matches ? "/previews/" + esc(v.preview) : esc(thumbUrl(v))}" alt="">`}</div>
    <h2>${v.private ? "🔒 " : ""}${v.pinned ? "★ " : ""}${esc(v.title)}</h2>
    <div class="acts main">
      ${v.status === "failed" || v.status === "cancelled" ?  (ch ? `<button data-d="retry" class="primary">${v.stream_only ? "Retry" : "Retry download"}</button>` : "") : `<button data-d="play" class="primary">▶ Play on TV${v.status === "linked" ? " (not saved)" : start && done ? ` (from ${fmt.dur(start)})` : resumeAt ? ` (resume ${fmt.dur(resumeAt)})` : ""}</button>`}
      ${ch && v.stream_only && v.status !== "failed" ? '<button data-d="keep" title="Download it into the library">⤓ Download to library</button>' : ""}
      ${state.me ? `<button data-d="later" data-saved="${v.later}">${v.later ? "✓ Saved for later" : "＋ Watch later"}</button>` : ""}
      <button data-d="queue">＋ Queue</button>
      ${done ? '<button data-d="browser" title="Play in the browser player (the TV is not affected)">▶ Play in browser</button>' : ""}
      ${ch && ACTIVE.includes(v.status) ? `<button data-d="cancel">${v.stream_only ? "Stop streaming" : "Cancel download"}</button>` : ""}
    </div>
    ${!["failed","cancelled"].includes(v.status) ? `<details>
      <summary>More playback options</summary>
      <div class="acts">
        <button data-d="next">Play next</button>
        <button data-d="timer">Play later…</button>
        ${resumeAt ? (start ? `<button data-d="continue" title="Resume where you stopped">⏯ Continue at ${fmt.dur(resumeAt)}</button>` : '<button data-d="start">⏮ From start</button>') : ""}
        ${canDark(state.tvs.find((t) => t.id === state.tvId)) && !v.audio_only ? '<button data-d="dark" title="Play it on the TV with the screen off: sound only">🌑 Screen off</button>' : ""}
      </div>
    </details>` : ""}
    <div class="acts second">
      ${done && ch && !v.external ? `<button data-d="captions">Subtitles${v.caption ? " · " + esc(v.caption.language) : "…"}</button>` : ""}
      ${v.caption && ch ? '<button data-d="uncaption">Remove subtitles</button>' : ""}
      ${editTrim ? `<button data-d="edit" title="Choose start and end points, or cut the file">${trimOpen ? "✂ Close editor" : "✂ Edit"}</button>` : ""}
      ${v.url && !v.external ? `<a href="${esc(v.url)}" target="_blank" rel="noopener"><button>Original ↗</button></a>` : ""}
      ${moreMenu(`
      ${ch && !v.private ? '<button data-d="move">Move…</button>' : ""}
      ${ch ? `<button data-d="pin">${v.pinned ? "☆ Unpin" : "★ Pin"}</button><button data-d="rename">Rename</button>` : ""}
      ${ch && !v.external ? (v.private ? '<button data-d="share" title="Everyone can see it; it no longer uses your private space">Share with everyone</button>'
        : '<button data-d="private" title="Only you and admins can see it; it moves into your private space">🔒 Make private</button>') : ""}
      ${done ? `<a href="/media/${v.id}" download><button>Download file</button></a>` : ""}
      ${ch ? '<hr>' +  `<button data-d="delete" class="danger">${v.external ? "Remove from library" : "Delete"}</button>` : ""}
      `)}
    </div>
    ${editTrim ? `<div class="trim"${trimOpen ? "" : " hidden"}>
      <div class="trim-bar" id="trim-bar" title="Drag the handles to choose which part plays"><div class="trim-sel"></div>
        <span class="trim-h" data-h="s" tabindex="0" role="slider" aria-label="Start point"></span><span class="trim-h" data-h="e" tabindex="0" role="slider" aria-label="End point"></span></div>
      <div class="trim-row">
        <label>Start <input id="trim-s" data-noclear placeholder="0:00" size="7"></label><button data-trim="cur-s" title="Use the preview player's position">⇤ use current</button>
        <label>End <input id="trim-e" data-noclear placeholder="${fmt.dur(v.duration)}" size="7"></label><button data-trim="cur-e" title="Use the preview player's position">use current ⇥</button>
      </div>
      <div class="trim-row"><span id="trim-info" class="muted"></span><span style="flex:1"></span>
        ${v.external ? "" : `<button data-trim="cut" ${v.cutting ? "disabled" : ""} title="Replace the file with the chosen part (the original is kept until space runs low)">${v.cutting ? "✂ Cutting…" : "✂ Save cut…"}</button>`}
        <button data-trim="reset">Reset</button><button data-trim="save" class="primary" disabled>Save</button></div>
    </div>` : ""}
    <details><summary>Video information and ownership</summary><dl>
      ${trimmed(v) ? `<dt data-trim-info${trimOpen ? " hidden" : ""}>Part</dt><dd data-trim-info${trimOpen ? " hidden" : ""}>${trimText(v)}</dd>` : ""}
      ${v.cutting ? `<dt data-trim-info${trimOpen ? " hidden" : ""}>Cut</dt><dd data-trim-info${trimOpen ? " hidden" : ""}>✂ cutting…</dd>` : ""}
      ${v.original ? `<dt>Original</dt><dd>kept as <span class="muted">${esc(v.original.name)}</span>, ${fmt.size(v.original.filesize)} · removed first when space runs low
        ${ch ? '<button data-d="uncut" class="small">↶ Undo cut</button>' : ""}
        ${v.original.lead_in > 0 ? `<br><span class="muted">Cut at a keyframe ${v.original.lead_in.toFixed(1)} s before the start point (playback skips it)</span>` : ""}</dd>` : ""}
      ${row("Status", esc(v.status) + (v.error ? ` — <span style="color:var(--err)">${esc(v.error)}</span>` : ""))}
      ${row("Channel", v.channel_url ? `<a href="${esc(v.channel_url)}" target="_blank" rel="noopener">${esc(v.channel)}</a>` : esc(v.channel))}
      ${row("Uploaded", fmt.ymd(v.upload_date))}
      ${row("Length", fmt.dur(v.duration))}
      ${row("Resolution", v.width ? `${v.width}×${v.height}${v.fps ? " @ " + v.fps + " fps" : ""} (${fmt.res(v)})` : v.height ? v.height + "p" : "")}
      ${row("Codecs", [v.vcodec, v.acodec].filter(Boolean).map(esc).join(" + "))}
      ${row("Bitrate", v.bitrate ? (v.bitrate / 1e6).toFixed(1) + " Mbit/s" : "")}
      ${row("File size", fmt.size(v.filesize))}
      ${row("Folder", esc(v.folder || "(library root)") + (v.external ? ' <span class="muted">(label only — the file is not moved)</span>' : ""))}
      ${row(v.external ? "File (on server)" : "File", esc(v.path))}
      ${row(v.external ? "File date" : "Added", fmt.datetime(v.created_at))}
      ${row(v.external ? "" : "Sent by", v.external ? "" : esc(v.submitted_by))}
      ${row("Visibility", v.private ? `🔒 Private — only ${v.mine ? "you" : esc(v.submitted_by)} and admins can see it` : "Everyone")}
      ${state.role === "admin" ? `<dt>Owner</dt><dd><select id="d-owner"><option value="0">— nobody (admins only)</option></select></dd>` : row("Owner", v.owner_id == null ? "— (only admins can change it)" : "")}
      ${state.me ? row("You played it", v.my_play_count ? `${v.my_play_count}× · last ${fmt.ago(v.my_last_played_at)}` : "never") : ""}
      ${row(state.me ? "Everyone" : "Played", `${v.play_count}× · last ${fmt.ago(v.last_played_at)}`)}
      ${row("Resume at", v.my_resume_position > 0 ? fmt.dur(v.my_resume_position) : "")}
      ${row("Source", esc(v.source))}
    </dl></details>
    ${(v.labels || []).length || state.me ? `<h3>Tags</h3><div class="tags dtags">${(v.labels || []).map((t) =>
      `<span class="chip ${t.source}" data-tag="${esc(t.name)}" title="${TAG_SOURCE[t.source] || ""} — click to show videos tagged ${esc(t.name)}">${esc(t.name)}${state.me ? `<button data-tag-rm="${esc(t.name)}" title="Remove from this video" aria-label="Remove">✕</button>` : ""}</span>`).join("")}
      ${state.me ? '<input id="d-tag-add" list="tag-list" placeholder="+ add tag" maxlength="40" autocomplete="off" title="Type a tag and press Enter">' : ""}</div>` : ""}
    ${v.tags && v.tags.length ? `<details class="kw"><summary>Keywords (${v.tags.length})</summary><div class="tags">${v.tags.map((t) => `<span class="pill">${esc(t)}</span>`).join("")}</div></details>` : ""}
    ${v.description ? `<details><summary>Description</summary><div class="desc">${esc(v.description)}</div></details>` : ""}
    ${v.plays && v.plays.length ? `<details><summary>Play history</summary><table>${v.plays.map((p) => `<tr><td>${fmt.datetime(p.started_at)}</td><td>${esc(p.tv_name || "")}</td><td>${esc(p.user || "")}</td><td>up to ${fmt.dur(p.position)}</td></tr>`).join("")}</table></details>` : ""}`;
  if ($("#drawer").hidden) {
    if (!fromHistory) history.pushState({ drawer: id }, "", location.hash);   // Back closes it
    drawerTrigger = document.activeElement;
    $("#drawer").hidden = false;
    $("#drawer-close").focus({preventScroll:true});
    $("#drawer").scrollTop = 0;
  }
  else if (!fromHistory && history.state?.drawer && history.state.drawer !== id) history.replaceState({ drawer: id }, "", location.hash);
  clearable([$("#drawer-body")]);
  $("#drawer").dataset.id = id;
  $("#drawer").dataset.cutting = v.cutting ? "1" : "";
  if (state.role === "admin") fillOwnerSelect(v);
  if (editTrim) trimEditor(v);
}

// ---------- start / end points (details panel) ----------
function parseTime(text) {   // "1:02:03", "2:05", "75" → seconds; "" → null; anything else → NaN
  const t = String(text).trim();
  if (!t) return null;
  if (!/^\d+(:\d{1,2}){0,2}(\.\d+)?$/.test(t)) return NaN;
  return t.split(":").reduce((acc, p) => acc * 60 + Number(p), 0);
}
function trimEditor(v) {
  const dur = v.duration, bar = $("#trim-bar"), video = $("#drawer .hero video");
  const saved = { s: v.play_start || 0, e: v.play_end ?? dur };
  const t = { ...saved };
  if (video && saved.s) video.addEventListener("loadedmetadata", () => { if (!video.currentTime) video.currentTime = saved.s; }, { once: true });
  const render = () => {
    const ps = t.s / dur * 100, pe = t.e / dur * 100;
    $(".trim-h[data-h=s]", bar).style.left = ps + "%";
    $(".trim-h[data-h=e]", bar).style.left = pe + "%";
    Object.assign($(".trim-sel", bar).style, { left: ps + "%", width: pe - ps + "%" });
    for (const [h, val] of [["s", t.s], ["e", t.e]]) $(`.trim-h[data-h=${h}]`, bar).setAttribute("aria-valuetext", fmt.dur(val));
    if (document.activeElement !== $("#trim-s")) $("#trim-s").value = t.s > 0 ? fmt.dur(t.s) : "";
    if (document.activeElement !== $("#trim-e")) $("#trim-e").value = t.e < dur ? fmt.dur(t.e) : "";
    $("#trim-info").textContent = t.s > 0 || t.e < dur ? `Plays ${fmt.dur(t.e - t.s)} of ${fmt.dur(dur)}` : "Plays the whole video";
    $("[data-trim=save]").disabled = t.s === saved.s && t.e === saved.e;
  };
  const set = (h, val, seek = true) => {
    val = Math.round(Math.max(0, Math.min(dur, val)));
    if (h === "s") t.s = Math.min(val, t.e - 1); else t.e = Math.max(val, t.s + 1);
    if (seek && video) { try { video.currentTime = h === "s" ? t.s : t.e; } catch {} }
    render();
  };
  const at = (e) => { const r = bar.getBoundingClientRect(); return (e.clientX - r.left) / r.width * dur; };
  let drag = null;
  bar.addEventListener("pointerdown", (e) => {
    const handle = e.target.closest(".trim-h");
    const x = at(e);
    drag = handle ? handle.dataset.h : Math.abs(x - t.s) <= Math.abs(x - t.e) ? "s" : "e";   // a click moves the nearer one
    bar.setPointerCapture(e.pointerId);
    set(drag, x);
    e.preventDefault();
  });
  bar.addEventListener("pointermove", (e) => { if (drag) set(drag, at(e)); });
  const stop = () => { drag = null; };
  bar.addEventListener("pointerup", stop);
  bar.addEventListener("pointercancel", stop);
  bar.addEventListener("keydown", (e) => {
    const h = e.target.dataset?.h; if (!h) return;
    const step = { ArrowLeft: -1, ArrowRight: 1, PageDown: -10, PageUp: 10 }[e.key];
    if (step) { e.preventDefault(); set(h, (h === "s" ? t.s : t.e) + step); }
  });
  for (const [id, h] of [["#trim-s", "s"], ["#trim-e", "e"]]) {
    $(id).addEventListener("change", (e) => {
      const val = parseTime(e.target.value);
      if (Number.isNaN(val)) { toast("Write the time as 1:23 or 1:02:03", "error"); render(); return; }
      set(h, val ?? (h === "s" ? 0 : dur));
      e.target.blur(); render();
    });
  }
  $(".trim").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-trim]"); if (!b) return;
    const act = b.dataset.trim;
    if (act === "cur-s" || act === "cur-e") { if (video) set(act === "cur-s" ? "s" : "e", video.currentTime, false); return; }
    if (act === "cut") {
      if (!(t.s > 0 || t.e < dur)) { toast("Choose a start or end point first", "error"); return; }
      const est = v.filesize ? ` (≈ ${fmt.size(v.filesize * (t.e - t.s) / dur)})` : "";
      if (!confirm(`Replace the file with ${fmt.dur(t.s)}–${fmt.dur(t.e)}${est}?\n\n` +
        "The original is kept as __remove__… next to it and removed first when space runs low. " +
        "“Undo cut” puts it back while it exists." +
        (v.space_low ? "\n\nThe disk is already below the free-space setting, so the original will be removed right away and the cut can't be undone." : ""))) return;
      try {
        if (t.s !== saved.s || t.e !== saved.e)
          await api(`/api/videos/${v.id}`, { method: "PATCH", body: { play_start: t.s > 0 ? t.s : null, play_end: t.e < dur ? t.e : null } });
        await api(`/api/videos/${v.id}/cut`, { method: "POST" });
        toast("Cutting… (the file is replaced when it's done)", "ok", 3000);
        state.videoCache.delete(v.id); openDrawer(v.id);
      } catch (err) { toast(err.message, "error"); }
      return;
    }
    const body = act === "reset" ? { play_start: null, play_end: null } : { play_start: t.s > 0 ? t.s : null, play_end: t.e < dur ? t.e : null };
    try {
      await api(`/api/videos/${v.id}`, { method: "PATCH", body });
      toast(act === "reset" ? "Plays the whole video again" : "Start and end saved", "ok", 2000);
      state.videoCache.delete(v.id); openDrawer(v.id); scheduleReload();
    } catch (err) { toast(err.message, "error"); }
  });
  render();
}
$("#drawer-close").addEventListener("click", () => closeDrawer());
let drawerTrigger;
function closeDrawer({ fromHistory = false } = {}) {
  drawerSeq++;
  state.trimOpen = null;
  $("#drawer video")?.pause();
  const wasOpen = !$("#drawer").hidden;
  $("#drawer").hidden = true;
  if (wasOpen && !fromHistory && history.state?.drawer) history.back();   // drop the panel's history entry
  drawerTrigger?.focus({preventScroll:true});
}
$("#drawer-body").addEventListener("click", async (e) => {
  const more = e.target.closest("[data-more]");
  if (more) {
    const menu = more.nextElementSibling;
    closeMenus(menu);
    menu.hidden = !menu.hidden;
    more.setAttribute("aria-expanded", String(!menu.hidden));
    if (!menu.hidden) menu.querySelector("button")?.focus();
    return;
  }
  if (e.target.closest(".menu")) closeMenus();
  const b = e.target.closest("[data-d]"); if (!b) return;
  const id = Number($("#drawer").dataset.id), v = state.videoCache.get(id);
  try {
    switch (b.dataset.d) {
      case "play": await playOnTv(id); break;
      case "start": await playOnTv(id, "start"); break;
      case "continue": await playOnTv(id, "resume"); break;
      case "dark": await playOnTv(id, undefined, true); break;
      case "later":
        await home.later(id, b.dataset.saved === 'true');
        if (filtersOn("later")) loadLibrary();
        if (!$("#drawer").hidden && $("#drawer").dataset.id == id) openDrawer(id);
        return;
      case "next":
        if (!state.tvId) throw new Error("Select a TV first");
        onPlayer(await api(`/api/player/${state.tvId}/queue/next/${id}`, {method:"POST"}));
        toast("Sent to the front of the queue"); break;
      case "captions":
      case "uncaption": {
        const remove = b.dataset.d === "uncaption";
        b.disabled = true;
        try {
          let lang = "";
          if (!remove) {
            b.textContent = "Checking tracks…";
            const tracks = await api(`/api/videos/${id}/captions`);
            if (!tracks.length) throw new Error("No subtitle tracks available");
            if ($("#drawer").hidden || $("#drawer").dataset.id != id) return;
            const picker = $("#caption-picker"), options = $("#caption-options");
            options.replaceChildren(...tracks.map(t => new Option(
              t.name + " (" + t.code + ")" + (t.automatic ? " · automatic" : ""), t.code)));
            const preferred = v?.caption?.language || navigator.language.split("-")[0];
            if (tracks.some(t => t.code === preferred)) options.value = preferred;
            picker.returnValue = "";
            picker.showModal();
            await new Promise(resolve => picker.addEventListener("close", resolve, {once:true}));
            if (picker.returnValue !== "save") return;
            lang = options.value;
            b.textContent = "Saving…";
          }
          await api(`/api/videos/${id}/captions?language=${encodeURIComponent(lang)}`, {method:remove ? "DELETE" : "PUT"});
          if (!$("#drawer").hidden && $("#drawer").dataset.id == id) openDrawer(id);
        } finally {
          b.disabled = false;
          if (!remove) b.textContent = "Subtitles…";
        }
        return;
      }
      case "queue": await bulk("queue", [id]); break;
      case "keep": await keepVideo(id); openDrawer(id); return;
      case "edit": {
        state.trimOpen = state.trimOpen === id ? null : id;
        const open = state.trimOpen === id;
        $("#drawer .trim").hidden = !open;
        $$("#drawer [data-trim-info]").forEach((el) => (el.hidden = open));
        b.textContent = open ? "✂ Close editor" : "✂ Edit";
        if (open) $("#drawer .trim").scrollIntoView({ block: "nearest", behavior: reducedMotion.matches ? "instant" : "smooth" });
        return;
      }
      case "browser": browserPlay([id]); return;
      case "timer": openTimers("start", { ids: [id], label: v ? v.title : `#${id}` }); return;
      case "cancel": await api(`/api/jobs/${id}/cancel`, { method: "POST" }); break;
      case "retry": await api(`/api/videos/${id}/retry`, { method: "POST" }); closeDrawer(); toast("Retrying", "ok"); return;
      case "move": { const folder = await askFolder(); if (folder == null) return; await api(`/api/videos/${id}`, { method: "PATCH", body: { folder } }); break; }
      case "pin": await api(`/api/videos/${id}`, { method: "PATCH", body: { pinned: !v.pinned } }); break;
      case "rename": { const t = await askText("New title", v.title, { ok: "Rename" }); if (!t) return; await api(`/api/videos/${id}`, { method: "PATCH", body: { title: t } }); break; }
      case "private": await api(`/api/videos/${id}`, { method: "PATCH", body: { private: true } }); refreshMe(); break;
      case "share": if (!confirm("Share this video with everyone? All users (and guests, if guest mode is on) will see it.")) return;
        await api(`/api/videos/${id}`, { method: "PATCH", body: { private: false } }); refreshMe(); break;
      case "uncut": if (!confirm("Put the original file back? The cut file is deleted; the start and end points from before the cut are restored.")) return;
        await api(`/api/videos/${id}/uncut`, { method: "POST" }); toast("Original restored", "ok", 2000); break;
      case "delete": if (!await confirmAction(v.external ? "Remove from the library? The file on the server is kept (a rescan adds it back)." : v.status === "linked" ? "Remove this video from the library? It was played without saving, so there is no file." : "Delete this video and its file?")) return; await api(`/api/videos/${id}`, { method: "DELETE" }); closeDrawer(); scheduleReload(); return;
    }
    if (["move", "pin", "rename", "cancel", "private", "share"].includes(b.dataset.d)) { openDrawer(id); scheduleReload(); }
  } catch (err) { toast(err.message, "error"); }
});

let userList = null;
async function fillOwnerSelect(v) {
  try { userList = userList || await api("/api/users"); } catch { return; }
  const sel = $("#d-owner"); if (!sel) return;
  sel.innerHTML += userList.map((u) => `<option value="${u.id}">${esc(u.username)}</option>`).join("");
  sel.value = String(v.owner_id ?? 0);
  sel.onchange = async () => {
    try { await api(`/api/videos/${v.id}`, { method: "PATCH", body: { owner_id: Number(sel.value) } }); toast("Owner changed", "ok", 1500); openDrawer(v.id); scheduleReload(); }
    catch (err) { toast(err.message, "error"); sel.value = String(v.owner_id ?? 0); }
  };
}

// ---------- settings ----------
async function loadSettings() {
  try {
    const [s, st] = await Promise.all([api("/api/settings"), api("/api/stats")]);
    const form = $("#settings");
    for (const sel of ["min_height", "max_height"]) form[sel].innerHTML = [144, 240, ...QUALITIES].map((q) => `<option value="${q}">${q === 2160 ? "4K (2160p)" : q + "p"}</option>`).join("");
    for (const [k, v] of Object.entries(s)) { const el = form.elements[k]; if (!el) continue; if (el.type === "checkbox") el.checked = !!v; else el.value = Array.isArray(v) ? v.join("\n") : v; }
    renderScan(await api("/api/scan"));
    $("#disk").textContent = `Library: ${st.n} videos, ${fmt.size(st.bytes)} (${fmt.dur(st.secs)}) · Disk free: ${fmt.size(st.disk_free)} of ${fmt.size(st.disk_total)} · Data folder: ${s._data_dir}`;
  } catch (err) { toast(err.message, "error"); }
}
$("#settings").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target, body = {};
  for (const el of form.elements) { if (!el.name) continue; body[el.name] = el.type === "checkbox" ? el.checked : el.value; }
  if (Number(body.min_height) > Number(body.max_height)) { toast("Minimum quality is higher than maximum", "error"); return; }
  try { await api("/api/settings", { method: "PUT", body }); $("#settings-saved").hidden = false; setTimeout(() => ($("#settings-saved").hidden = true), 2000); loadSettings(); }
  catch (err) { toast(err.message, "error"); }
});

// ---------- server folder scan ----------
function renderScan(st) {
  const s = $("#scan-status");
  if (!s) return;
  s.textContent = st.running
    ? `Scanning… ${st.processed}/${st.pending} processed · ${st.added} new · ${st.updated} changed · ${st.removed} removed`
    : st.last_scan ? `Last scan ${fmt.ago(st.last_scan)}: ${st.added} new, ${st.updated} changed, ${st.removed} removed` : "Not scanned yet";
  $("#scan-roots").innerHTML = (st.roots || []).map((r) =>
    `<div class="${r.ok ? "" : "bad"}">${r.ok ? "✓" : "⚠"} <code>${esc(r.path)}</code> — ${r.ok ? `${r.files} video file(s)` : esc(r.error)}</div>` +
    ((r.skipped || []).length ? `<div class="bad">⚠ Skipped ${r.skipped.length} file(s) whose name has unsupported characters — rename them:` +
      r.skipped.map((n) => `<br><code>${esc(n)}</code>`).join("") + `</div>` : "")).join("");
}
let scanWasRunning = false;
function onScan(st) {
  renderScan(st);
  if (scanWasRunning && !st.running && (st.added || st.removed || st.updated))
    toast(`Folder scan: ${st.added} added, ${st.updated} updated, ${st.removed} removed`, "ok");
  scanWasRunning = st.running;
}
$("#scan-now").addEventListener("click", async () => {
  try {
    const form = $("#settings");   // save folder changes first so "Scan now" uses what is on screen
    await api("/api/settings", { method: "PUT", body: { scan_folders: form.scan_folders.value, scan_interval_minutes: form.scan_interval_minutes.value } });
    const r = await api("/api/scan", { method: "POST" });
    onScan(r);
    if (!r.started) toast("A scan is already running", "info");
  } catch (err) { toast(err.message, "error"); }
});

// ---------- full backup / restore ----------
$("#bk-download").addEventListener("click", () => { location.href = "/api/backup/download"; });
$("#bk-restore").addEventListener("click", () => { $("#bk-file").value = ""; $("#bk-file").click(); });
$("#bk-file").addEventListener("change", async () => {
  const file = $("#bk-file").files[0]; if (!file) return;
  const form = () => { const fd = new FormData(); fd.append("file", file); return fd; };
  const send = async (url, fd) => {
    const r = await fetch(url, { method: "POST", body: fd });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : r.statusText);
    return j;
  };
  let sum;
  try { sum = await send("/api/backup/restore?dry_run=true", form()); } catch (err) { toast("Can't restore: " + err.message, "error", 8000); return; }
  $("#bk-summary").innerHTML = `<p><b>${esc(file.name)}</b> (${fmt.size(file.size)})</p><ul>
    <li>${sum.videos} videos${sum.newest_video ? `, newest added ${esc(fmt.datetime(sum.newest_video + "Z"))}` : ""}</li>
    <li>${sum.users} user(s)${sum.admins.length ? ` · admins: ${sum.admins.map(esc).join(", ")}` : sum.users ? "" : " (you will create the first admin again)"}</li>
    <li>${sum.tvs} TV(s) · ${sum.playlists} playlist(s) · ${sum.plays} plays in the history</li>
    ${sum.version < sum.current_version ? `<li>From an older CTV (database version ${sum.version}): it is upgraded when it starts</li>` : ""}</ul>`;
  $("#bk-confirm").value = ""; $("#bk-go").disabled = true;
  const dlg = $("#bk-dialog");
  dlg.showModal();
  dlg.addEventListener("close", async () => {
    if (dlg.returnValue !== "ok") return;
    const fd = form(); fd.append("confirm", $("#bk-confirm").value);
    try { const r = await send("/api/backup/restore", fd); showRestartOverlay(r.boot_id); }
    catch (err) { toast("Restore refused: " + err.message, "error", 8000); }
  }, { once: true });
});
$("#bk-confirm").addEventListener("input", (e) => { $("#bk-go").disabled = e.target.value.trim() !== "RESTORE"; });

// ---------- configuration export / import ----------
$("#cfg-export").addEventListener("click", () => { location.href = `/api/config/export?keys=${$("#cfg-keys").checked}`; });
$("#cfg-import").addEventListener("click", () => { $("#cfg-file").value = ""; $("#cfg-file").click(); });
let cfgData = null;
const CFG_LABELS = { min_height: "Minimum quality", max_height: "Maximum quality", buffer_seconds: "Buffer (s)", preview_format: "Preview animation",
  preview_seconds: "Preview length (s)", completed_days: "Remove completed downloads after (days)", retention_gb: "Keep library under (GB)", min_free_gb: "Keep free (GB)", default_folder: "Default folder", resume_playback: "Resume videos",
  notify_on_tv: "\"Now playing\" message", auto_wake: "Turn TV on automatically", scan_folders: "Server folders", scan_interval_minutes: "Rescan every (min)", update_policy: "Automatic updates" };
const cfgVal = (v) => esc(Array.isArray(v) ? (v.join(", ") || "(none)") : v === "" ? "(empty)" : String(v));
async function cfgPreview() {
  const r = await api(`/api/config/import?dry_run=true&replace_tvs=${$("#cfg-replace").checked}`, { method: "POST", body: cfgData });
  const list = (title, items) => items.length ? `<p><b>${title}:</b> ${items.map(esc).join(", ")}</p>` : "";
  const ch = Object.entries(r.settings_changed);
  $("#cfg-summary").innerHTML =
    `<p class="muted">File exported ${esc(r.exported_at ? fmt.ago(r.exported_at) : "at an unknown time")}${r.ctv_version ? ` from CTV ${esc(r.ctv_version)}` : ""}.</p>` +
    (ch.length ? `<p><b>Settings that change:</b></p><ul>${ch.map(([k, d]) => `<li>${esc(CFG_LABELS[k] || k)}: ${cfgVal(d.from)} → <b>${cfgVal(d.to)}</b></li>`).join("")}</ul>` : "<p>No settings change.</p>") +
    list("New TVs", r.tvs_added) + list("Updated TVs", r.tvs_updated) + list("Unchanged TVs", r.tvs_unchanged) +
    (r.tvs_removed.length ? `<p class="bad"><b>Removed TVs:</b> ${r.tvs_removed.map(esc).join(", ")}</p>` : "") +
    list("New library folders", r.folders_added) +
    (r.pairing_keys ? `<p class="muted">Includes ${r.pairing_keys} LG pairing key(s).</p>` : "") +
    r.warnings.map((w) => `<p class="bad">⚠ ${esc(w)}</p>`).join("");
}
$("#cfg-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try { cfgData = JSON.parse(await file.text()); } catch { toast("This file is not valid JSON", "error"); return; }
  $("#cfg-replace").checked = false;
  try { await cfgPreview(); $("#cfg-dialog").showModal(); } catch (err) { toast(err.message, "error"); }
});
$("#cfg-replace").addEventListener("change", () => cfgPreview().catch((err) => toast(err.message, "error")));
$("#cfg-dialog").addEventListener("close", async () => {
  if ($("#cfg-dialog").returnValue !== "ok" || !cfgData) return;
  try {
    const r = await api(`/api/config/import?replace_tvs=${$("#cfg-replace").checked}`, { method: "POST", body: cfgData });
    toast(`Configuration imported: ${Object.keys(r.settings_changed).length} setting(s), ${r.tvs_added.length + r.tvs_updated.length} TV(s) added or updated`, "ok");
    cfgData = null;
    loadSettings(); loadUpdates(); loadTvs(true);
  } catch (err) { toast(err.message, "error"); }
});

// ---------- full restart (danger zone) ----------
const MODE_TEXT = {
  docker: "Running in <b>Docker</b>: the CTV process restarts inside the container (the container itself keeps running). If CTV fails to come back, Docker's restart policy restarts the container; check with <code>docker compose logs ctv</code>.",
  systemd: "Running as a <b>systemd service</b>: the service process restarts in place. If CTV fails to come back, systemd restarts it; check with <code>journalctl -u ctv</code>.",
  manual: "Running <b>manually</b> (no Docker/systemd): the process restarts in the same terminal. If it fails to come back, nothing restarts it; start it again by hand.",
};
const fmtUptime = (s) => (s >= 86400 ? `${Math.floor(s / 86400)} d ` : "") + fmt.dur(s % 86400);
async function loadSystem() {
  try {
    const i = await api("/api/system");
    $("#sys-info").textContent = `CTV ${i.ctv_version} · yt-dlp ${i.ytdlp_version} · Python ${i.python} · up ${fmtUptime(i.uptime_seconds)} · PID ${i.pid}`;
    $("#restart-mode").innerHTML = MODE_TEXT[i.mode] || "";
    return i;
  } catch (err) { $("#sys-info").textContent = "System info unavailable: " + err.message; return null; }
}
$("#restart-open").addEventListener("click", async () => {
  const i = await loadSystem();
  if (!i) return;
  const items = [
    i.active_downloads ? `<li><b>Cancel ${i.active_downloads} download(s) in progress</b> (they can be retried afterwards)</li>` : "<li>No downloads in progress</li>",
    i.playing_tvs ? `<li><b>Possibly interrupt playback on ${i.playing_tvs} TV(s)</b></li>` : "<li>Nothing is playing</li>",
    i.scan_running ? "<li>Stop the running folder scan (it resumes after restart)</li>" : "",
    "<li>Disconnect everyone using the web UI for a few seconds</li>",
  ];
  $("#restart-impact").innerHTML = items.join("");
  $("#restart-word").textContent = i.confirm_word;
  $("#restart-confirm").value = "";
  $("#restart-go").disabled = true;
  const dlg = $("#restart-dialog");
  dlg.showModal();
  $("#restart-confirm").focus();
  dlg.addEventListener("close", () => { if (dlg.returnValue === "ok") doRestart(i); }, { once: true });
});
$("#restart-confirm").addEventListener("input", (e) => { $("#restart-go").disabled = e.target.value.trim() !== $("#restart-word").textContent; });
async function doRestart(before) {
  try {
    await api("/api/system/restart", { method: "POST", body: { confirm: $("#restart-confirm").value } });
  } catch (err) { toast("Restart refused: " + err.message, "error"); return; }
  showRestartOverlay(before.boot_id);
}
function showRestartOverlay(oldBoot) {
  if (!$("#restart-overlay").hidden) return;   // already waiting (event and POST response can race)
  $("#restart-overlay").hidden = false;
  const t0 = Date.now();
  const poll = async () => {
    const secs = Math.round((Date.now() - t0) / 1000);
    try {
      const r = await fetch("/api/system", { cache: "no-store" });
      if (r.ok && (await r.json()).boot_id !== oldBoot) { $("#restart-msg").textContent = "Back up — reloading…"; setTimeout(() => location.reload(), 500); return; }
    } catch {}
    $("#restart-msg").textContent = secs < 90 ? `Waiting for the server… ${secs}s` :
      `Still not back after ${secs}s. Check the logs (docker compose logs ctv / journalctl -u ctv). This page keeps trying.`;
    setTimeout(poll, 1500);
  };
  setTimeout(poll, 1500);
}

// ---------- updates ----------
let updState = null;
async function loadUpdates() {
  try { renderUpdates(await api("/api/updates")); } catch (err) { $("#upd-status").textContent = "Unavailable: " + err.message; }
}
function renderUpdates(st) {
  updState = { ...(updState || {}), ...st };
  st = updState;
  const busy = st.busy;
  const comps = st.components || [];
  const avail = comps.filter((c) => c.update_available);
  $("#upd-policy").value = st.policy;
  $("#upd-check").disabled = !!busy;
  $("#upd-all").disabled = !!busy || !avail.length;
  $("#upd-all").textContent = avail.length ? `Update all (${avail.length})` : "Update all";
  $("#upd-undo").disabled = !!busy || !st.can_undo;
  $("#upd-status").innerHTML = busy ? `<b>${{ check: "Checking for updates…", update: "Updating — see log below…", rollback: "Rolling back…" }[busy]}</b>`
    : (st.check_error ? `<span class="res-bad">Check failed: ${esc(st.check_error)}</span>` : "") +
      (st.last_check ? ` Last checked ${fmt.ago(st.last_check)}.` : " Never checked.") +
      (st.pending_verification ? " Waiting to confirm the last update works after a restart." : "");
  if (busy) $("#upd-log-box").open = true;
  const rn = st.restart_needed;
  $("#upd-restart").hidden = !rn;
  if (rn) $("#upd-restart-text").textContent = rn.reason === "rollback"
    ? "The previous versions are reinstalled. Restart CTV to use them."
    : `New versions are installed and self-tested. Restart CTV to start using them${rn.auto && st.policy === "auto_ytdlp" ? " (happens automatically when nothing is playing or downloading)" : ""}.`;
  $("#upd-rows").innerHTML = comps.map((c) => `<tr>
      <td><b>${esc(c.name)}</b>${c.critical ? ' <span class="pill">important</span>' : ""}<div class="desc">${esc(c.description)}</div></td>
      <td>${esc(c.installed || "–")}</td>
      <td>${!c.updatable ? `<span class="desc">${esc(c.hint || "")}</span>` : c.update_available ? `<span class="new">${esc(c.latest)}</span>${c.blocked ? '<div class="desc res-warn">rolled back before: not installed automatically</div>' : ""}` : c.latest ? "up to date" : "–"}</td>
      <td>${c.updatable && c.update_available ? `<button data-upd="${esc(c.name)}" ${busy ? "disabled" : ""}>Update</button>` : ""}</td></tr>`).join("");
  const resCls = { ok: "res-ok", rolled_back: "res-warn", failed: "res-bad" };
  $("#upd-history").innerHTML = (st.history || []).map((h) => {
    const pk = Object.entries(h.packages || {}).map(([n, [a, b]]) => `${esc(n)} ${esc(a || "?")}${b && b !== a ? " → " + esc(b) : ""}`).join(", ");
    return `<div>${fmt.datetime(h.time)} · ${esc(h.action)}${h.auto ? " (automatic)" : ""} · <span class="${resCls[h.result] || ""}">${esc(h.result)}</span> · ${pk}<div class="muted">${esc(h.detail || "")}</div></div>`;
  }).join("") || '<p class="muted">No updates yet.</p>';
  if (st.log) $("#upd-log").textContent = st.log.join("\n");
  const tab = $('.tabs [data-tab="settings"]');
  tab.classList.toggle("has-updates", !!(avail.length || rn));
}
$("#upd-policy").addEventListener("change", async (e) => {
  try { await api("/api/settings", { method: "PUT", body: { update_policy: e.target.value } }); toast("Saved", "ok", 1500); loadUpdates(); }
  catch (err) { toast(err.message, "error"); }
});
$("#upd-check").addEventListener("click", async () => {
  try { renderUpdates(await api("/api/updates/check", { method: "POST" })); } catch (err) { toast(err.message, "error"); }
});
async function startUpdate(packages) {
  const names = packages ? packages.join(", ") : "all components with an update";
  if (!confirm(`Update ${names}?\n\nCTV checks the new versions work, and rolls back automatically if they don't. Takes a few minutes. Playback and downloads continue; a restart is needed afterwards.`)) return;
  try { await api("/api/updates/install", { method: "POST", body: { packages } }); $("#upd-log").textContent = ""; $("#upd-log-box").open = true; }
  catch (err) { toast(err.message, "error"); }
}
$("#upd-all").addEventListener("click", () => startUpdate(null));
$("#upd-rows").addEventListener("click", (e) => { const b = e.target.closest("[data-upd]"); if (b) startUpdate([b.dataset.upd]); });
$("#upd-undo").addEventListener("click", async () => {
  if (!confirm("Reinstall the versions from before the last update? A restart is needed afterwards.")) return;
  try { await api("/api/updates/undo", { method: "POST" }); $("#upd-log-box").open = true; } catch (err) { toast(err.message, "error"); }
});
$("#upd-restart-btn").addEventListener("click", async () => {
  const i = await loadSystem(); if (!i) return;
  const impact = [i.active_downloads ? `• ${i.active_downloads} download(s) in progress will be cancelled` : "", i.playing_tvs ? `• playback on ${i.playing_tvs} TV(s) may stop` : ""].filter(Boolean).join("\n");
  if (!confirm(`Restart CTV now to use the new versions?\n\n${impact || "Nothing is playing or downloading."}\nThe web UI reconnects automatically.`)) return;
  try { await api("/api/system/restart", { method: "POST", body: { confirm: i.confirm_word } }); showRestartOverlay(i.boot_id); }
  catch (err) { toast(err.message, "error"); }
});

// ---------- logs ----------
const logState = { after: 0, base: 0, timer: null, rows: 0, lastPrev: null, busy: false };
const MAX_LOG_ROWS = 3000;
const LOGGER_NAMES = { "uvicorn.error": "web server", "uvicorn.access": "http", "uvicorn": "web server" };   // uvicorn.error is its normal log
const loggerLabel = (n) => LOGGER_NAMES[n] || n.replace(/^ctv\./, "");
function logQuery(after) {
  const p = new URLSearchParams({ after, level: $("#log-level").value, area: $("#log-area").value,
    q: $("#log-q").value.trim(), access: $("#log-access").checked, limit: 2000 });
  return "/api/logs?" + p;
}
function logRowHtml(r) {
  const d = new Date(r.time * 1000);
  const t = d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + " " + d.toLocaleTimeString(undefined, { hour12: false });
  let sep = "";
  if (logState.lastPrev === true && !r.previous) sep = '<div class="log-sep">── current run ──</div>';
  logState.lastPrev = r.previous;
  return `${sep}<div class="log-row ${esc(r.level)}${r.previous ? " prev" : ""}"><span class="lt">${t}</span><span class="ll">${esc(r.level)}</span>` +
    `<span class="lg" title="${esc(r.logger)}">${esc(loggerLabel(r.logger))}</span><span class="lm">${esc(r.message)}</span></div>`;
}
async function loadLogs(reset) {
  if (logState.busy) return;
  logState.busy = true;
  try {
    const view = $("#log-view");
    if (reset) { logState.after = logState.base; logState.rows = 0; logState.lastPrev = null; view.innerHTML = ""; }
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 40;
    const res = await api(logQuery(logState.after));
    logState.after = Math.max(logState.after, res.last_id);
    $("#log-debug").textContent = "Debug logging: " + (res.debug ? "ON" : "off");
    $("#log-debug").classList.toggle("on", res.debug);
    if (res.records.length) {
      view.insertAdjacentHTML("beforeend", res.records.map(logRowHtml).join(""));
      logState.rows += res.records.length;
      while (logState.rows > MAX_LOG_ROWS && view.firstElementChild) { if (view.firstElementChild.classList.contains("log-row")) logState.rows--; view.firstElementChild.remove(); }
      if (reset || ($("#log-follow").checked && atBottom)) view.scrollTop = view.scrollHeight;
    }
    if (reset && !logState.rows) view.innerHTML = '<p class="muted" style="padding:10px">No log entries match.</p>';
    $("#log-count").textContent = `${logState.rows} entr${logState.rows === 1 ? "y" : "ies"} shown` + ($("#log-follow").checked ? " · following live" : "");
  } catch (err) { $("#log-count").textContent = "Cannot load log: " + err.message; }
  finally { logState.busy = false; }
}
function startLogPolling() {
  stopLogPolling();
  logState.timer = setInterval(() => { if ($("#log-follow").checked && !document.hidden) loadLogs(false); }, 2000);
}
function stopLogPolling() { clearInterval(logState.timer); logState.timer = null; }
["#log-level", "#log-area", "#log-access"].forEach((s) => $(s).addEventListener("change", () => loadLogs(true)));
$("#log-follow").addEventListener("change", () => loadLogs(false));
let logQTimer;
$("#log-q").addEventListener("input", () => { clearTimeout(logQTimer); logQTimer = setTimeout(() => loadLogs(true), 300); });
$("#log-clear").addEventListener("click", () => { logState.base = logState.after; loadLogs(true); });
$("#log-debug").addEventListener("click", async () => {
  const on = !$("#log-debug").classList.contains("on");
  try { await api("/api/logs/debug", { method: "POST", body: { enabled: on } }); toast(on ? "Debug logging on until the next restart" : "Debug logging off", "ok"); loadLogs(false); }
  catch (err) { toast(err.message, "error"); }
});

// ---------- help ----------
function initHelp() {
  const o = location.origin, token = state.me?.api_token || "";
  $("#api-token").textContent = token;
  $("#bookmarklet").href = `javascript:(()=>{window.open('${o}/api/submit?url='+encodeURIComponent(location.href),'ctv','width=460,height=240')})()`;
  $("#android-url").textContent = `${o}/api/submit/form`;
  $("#ios-url").textContent = `${o}/api/submit/form`;
  $("#curl-example").textContent = `curl -H 'Authorization: Bearer ${token}' -d url='https://youtu.be/VIDEO_ID' ${o}/api/submit/form\n` +
    `curl -d token=${token} -d url='https://youtu.be/VIDEO_ID' -d action=download ${o}/api/submit/form\n# action = play | stream (play without saving) | queue | download\n` +
    `curl -X POST '${o}/api/tv/on?token=${token}'     # or /api/tv/off`;
  for (const [id, path, label] of [["#tv-on-url", "/api/tv/on", "⏻ Turn TV on"], ["#tv-off-url", "/api/tv/off", "⏻ Turn TV off"]]) {
    const url = `${o}${path}?token=${encodeURIComponent(token)}`;
    $(id).href = url; $(id).textContent = `${label} · ${o}${path}?token=…`; $(id).target = "_blank";
  }
}
$("#token-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText(state.me.api_token); toast("Copied", "ok", 1500); }
  catch { getSelection().selectAllChildren($("#api-token")); toast("Selected — copy it with Ctrl+C / long-press", "info"); }
});
$("#token-new").addEventListener("click", async () => {
  if (!confirm("Make a new API token?\n\nShortcuts and links that use the current one stop working until you update them.")) return;
  try { state.me.api_token = (await api("/api/auth/token", { method: "POST" })).api_token; initHelp(); toast("New token made", "ok"); }
  catch (err) { toast(err.message, "error"); }
});

// ---------- sign-in, your account ----------
let authMode = null;
function showAuth(mode, { guestOk = false } = {}) {
  if (authMode) return;
  authMode = mode;
  const setup = mode === "setup";
  $("#auth-title").textContent = setup ? "Welcome — create the admin account" : "Sign in";
  $("#auth-intro").textContent = setup ? "This account manages CTV: settings, TVs, updates and the other users. You can add more users afterwards." : "";
  $("#auth-intro").hidden = !setup;
  $("#auth-pass").autocomplete = setup ? "new-password" : "current-password";
  $("#auth-pass").minLength = setup ? 6 : 0;
  $("#auth-pass2-row").hidden = !setup;
  $("#auth-go").textContent = setup ? "Create account" : "Sign in";
  $("#auth-guest").hidden = !guestOk;
  $("#auth-error").hidden = true;
  $("#auth").hidden = false;
  $("#auth-name").focus();
}
$("#auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { username: $("#auth-name").value.trim(), password: $("#auth-pass").value };
  const err = (m) => { $("#auth-error").textContent = m; $("#auth-error").hidden = false; };
  if (authMode === "setup" && body.password !== $("#auth-pass2").value) return err("The passwords differ");
  $("#auth-go").disabled = true;
  try { await api(authMode === "setup" ? "/api/auth/setup" : "/api/auth/login", { method: "POST", body }); location.reload(); }
  catch (e2) { err(e2.message); $("#auth-go").disabled = false; }
});
$("#auth-guest").addEventListener("click", () => { $("#auth").hidden = true; authMode = null; });

const fmtMB = (b) => fmt.size(b);
function usage(q) {
  if (!q) return "";
  const pct = q.limit ? Math.min(100, Math.round(q.used / q.limit * 100)) : 100;
  return `<span class="usage-bar${pct >= 100 ? " full" : ""}"><span style="width:${pct}%"></span></span>${fmtMB(q.used) === "–" ? "0 B" : fmtMB(q.used)} of ${fmt.size(q.limit) === "–" ? "0 B" : fmt.size(q.limit)}`;
}
function showMyUsage() {
  const q = state.me?.private; if (!q) return;
  const text = `Private space: ${(fmt.size(q.used) === "–" ? "0 B" : fmt.size(q.used))} of ${fmt.size(q.limit) === "–" ? "0 B" : fmt.size(q.limit)} used`;
  $("#me-private").innerHTML = usage(q) + " private space used";
  $("#send-private-label").title = `Keep it private: only you (and admins) can see it. ${text}.`;
}
async function refreshMe() {
  try { const st = await api("/api/auth/status"); if (st.user) { state.me = { ...state.me, ...st.user }; showMyUsage(); } } catch {}
}
$("#me-btn").addEventListener("click", () => {
  if (!state.me) { showAuth("login", { guestOk: true }); return; }
  refreshMe();
  $("#me-name").textContent = state.me.username;
  $("#me-role").textContent = state.me.is_admin ? "Admin" : "User";
  for (const id of ["#me-cur", "#me-new", "#me-new2"]) $(id).value = "";
  $("#me-dialog").showModal();
  loadSiteLogins();
});

// ---------- site sign-ins (cookies / username+password for downloads) ----------
const sl = { list: [], edit: null, clear: { cookies: false, password: false } };
async function loadSiteLogins() {
  try { sl.list = await api("/api/site-logins"); } catch { sl.list = []; }
  $("#sl-list").innerHTML = sl.list.length ? sl.list.map((r) => `<div class="sl-row"><div><b>${esc(r.name)}</b>${r.shared ? ' <span class="pill">for everyone</span>' : ""}
      <div class="muted">${esc(r.domains.join(", "))}${r.cookies_count ? ` · 🍪 ${r.cookies_count} cookie${r.cookies_count > 1 ? "s" : ""}` : ""}${r.username ? ` · 👤 ${esc(r.username)}` : ""}${r.has_password ? " · 🔑 password" : ""}${!r.mine && r.owner ? ` · by ${esc(r.owner)}` : ""}</div></div>
      ${r.can_edit ? `<button type="button" class="link" data-sl-edit="${r.id}">Edit</button><button type="button" class="link danger" data-sl-del="${r.id}">Delete</button>` : ""}</div>`).join("")
    : '<p class="muted">None yet.</p>';
}
function slStates() {
  const e = sl.edit;
  $("#sl-cookie-state").textContent = sl.clear.cookies ? "— saved cookies will be removed" : e && e.cookies_count ? `— ${e.cookies_count} saved; paste new ones to replace them` : "";
  $("#sl-pass-state").textContent = sl.clear.password ? "— will be removed" : e && e.has_password ? "— saved; type a new one to replace it" : "";
  $("#sl-clear-cookies").hidden = !(e && e.cookies_count) || sl.clear.cookies;
  $("#sl-clear-pass").hidden = !(e && e.has_password) || sl.clear.password;
}
function openSiteLogin(entry) {
  sl.edit = entry || null;
  sl.clear = { cookies: false, password: false };
  $("#sl-title").textContent = entry ? `Edit sign-in: ${entry.name}` : "Add sign-in";
  $("#sl-name").value = entry ? entry.name : "";
  $("#sl-domains").value = entry ? entry.domains.join(" ") : "";
  $("#sl-cookies").value = ""; $("#sl-pass").value = "";
  $("#sl-user").value = entry ? entry.username : "";
  $("#sl-shared").checked = !!(entry && entry.shared);
  $("#sl-test-out").textContent = ""; $("#sl-test-out").className = "sl-test-out";
  slStates();
  $("#sl-dialog").showModal();
}
async function saveSiteLogin() {
  const body = { name: $("#sl-name").value.trim(), domains: $("#sl-domains").value, username: $("#sl-user").value.trim() };
  if ($("#sl-cookies").value.trim()) body.cookies = $("#sl-cookies").value;
  if ($("#sl-pass").value) body.password = $("#sl-pass").value;
  if (state.me && state.me.is_admin) body.shared = $("#sl-shared").checked;
  if (sl.edit) { body.clear_cookies = sl.clear.cookies && !body.cookies; body.clear_password = sl.clear.password && !body.password; }
  const r = await api(sl.edit ? `/api/site-logins/${sl.edit.id}` : "/api/site-logins", { method: sl.edit ? "PATCH" : "POST", body });
  sl.edit = r; sl.clear = { cookies: false, password: false };
  $("#sl-cookies").value = ""; $("#sl-pass").value = "";
  $("#sl-title").textContent = `Edit sign-in: ${r.name}`;
  slStates();
  loadSiteLogins();
  return r;
}
$("#sl-add").addEventListener("click", () => openSiteLogin(null));
$("#sl-list").addEventListener("click", async (e) => {
  const ed = e.target.closest("[data-sl-edit]"), del = e.target.closest("[data-sl-del]");
  if (ed) openSiteLogin(sl.list.find((r) => r.id === Number(ed.dataset.slEdit)));
  if (del) {
    const r = sl.list.find((x) => x.id === Number(del.dataset.slDel));
    if (!confirm(`Delete the sign-in "${r.name}"?`)) return;
    try { await api(`/api/site-logins/${r.id}`, { method: "DELETE" }); toast("Sign-in deleted", "ok"); loadSiteLogins(); }
    catch (err) { toast(err.message, "error"); }
  }
});
$("#sl-file").addEventListener("change", async (e) => {
  const f = e.target.files[0]; if (!f) return;
  if (f.size > 1_000_000) { toast("That file is too big for a cookies.txt", "error"); return; }
  $("#sl-cookies").value = await f.text();
  e.target.value = "";
});
$("#sl-clear-cookies").addEventListener("click", () => { sl.clear.cookies = true; slStates(); });
$("#sl-clear-pass").addEventListener("click", () => { sl.clear.password = true; slStates(); });
$("#sl-save").addEventListener("click", async () => {
  try { const r = await saveSiteLogin(); $("#sl-dialog").close(); toast(`Sign-in "${r.name}" saved`, "ok"); }
  catch (err) { toast(err.message, "error"); }
});
$("#sl-test").addEventListener("click", async () => {
  const url = $("#sl-test-url").value.trim(), out = $("#sl-test-out");
  if (!url) { toast("Paste a link to test with", "error"); return; }
  out.className = "sl-test-out"; out.textContent = "Saving and testing…";
  try {
    const r = await saveSiteLogin();   // test what is in the form
    const t = await api(`/api/site-logins/${r.id}/test?url=${encodeURIComponent(url)}`, { method: "POST" });
    out.className = "sl-test-out " + (t.ok ? "ok" : "err");
    out.textContent = t.ok ? `✓ Works: "${t.title}"` : `✗ ${t.error}`;
  } catch (err) { out.className = "sl-test-out err"; out.textContent = err.message; }
});
$("#me-save").addEventListener("click", async () => {
  if ($("#me-new").value !== $("#me-new2").value) { toast("The new passwords differ", "error"); return; }
  try {
    await api("/api/auth/password", { method: "PUT", body: { current: $("#me-cur").value, new: $("#me-new").value } });
    $("#me-dialog").close(); toast("Password changed. Your other devices are signed out.", "ok");
  } catch (err) { toast(err.message, "error"); }
});
$("#me-logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch {}
  location.reload();
});

// ---------- users (admin) ----------
async function loadUsers() {
  let users;
  try { users = await api("/api/users"); } catch (err) { toast(err.message, "error"); return; }
  $("#users-rows").innerHTML = users.map((u) => `<tr data-user="${u.id}" data-name="${esc(u.username)}" data-admin="${u.is_admin ? 1 : 0}">
    <td>${esc(u.username)}${u.id === state.me.id ? ' <span class="pill">you</span>' : ""}</td>
    <td>${u.is_admin ? "Admin" : "User"}</td>
    <td>${usage(u.private)}${u.private_quota_mb == null ? "" : ' <span class="pill" title="Set for this user">custom</span>'}</td>
    <td>${u.last_login ? fmt.ago(u.last_login) : '<span class="muted">never</span>'}</td>
    <td><button data-u="quota">Set space…</button><button data-u="password">Set password…</button><button data-u="role">${u.is_admin ? "Make user" : "Make admin"}</button><button data-u="delete" class="danger">Remove</button></td>
  </tr>`).join("");
}
$("#users-rows").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-u]"); if (!b) return;
  const tr = b.closest("[data-user]"), id = Number(tr.dataset.user), name = tr.dataset.name, admin = tr.dataset.admin === "1";
  const self = id === state.me.id;
  try {
    if (b.dataset.u === "quota") {
      const v = await askText(`Private space for ${name}, in MB.\nLeave empty for the default (Settings → Advanced → Access).`, "", { ok: "Save" }); if (v === null) return;
      const mb = v.trim() === "" ? -1 : Math.round(Number(v));
      if (Number.isNaN(mb) || mb < -1) { toast("Enter a number of MB", "error"); return; }
      await api(`/api/users/${id}`, { method: "PATCH", body: { private_quota_mb: mb } });
    }
    if (b.dataset.u === "password") {
      const pw = await askText(`New password for ${name} (6+ characters).\nThey are signed out on all their devices.`, "", { type: "password", ok: "Set password" }); if (!pw) return;
      await api(`/api/users/${id}`, { method: "PATCH", body: { password: pw } }); toast(`Password of ${name} changed`, "ok");
    }
    if (b.dataset.u === "role") {
      if (self && admin && !confirm("Remove your own admin rights? You will lose access to this page.")) return;
      await api(`/api/users/${id}`, { method: "PATCH", body: { is_admin: !admin } });
      if (self) { location.reload(); return; }
    }
    if (b.dataset.u === "delete") {
      if (!await confirmAction((self ? "Remove your own account? You will be signed out." : `Remove ${name}?`) +
        "\n\nTheir 🔒 private videos are deleted. Their shared videos stay in the library (then only admins can change them).", "Remove user")) return;
      await api(`/api/users/${id}`, { method: "DELETE" });
      if (self) { location.reload(); return; }
    }
  } catch (err) { toast(err.message, "error"); }
  loadUsers();
});
$("#user-add").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const u = await api("/api/users", { method: "POST", body: { username: $("#user-add-name").value.trim(), password: $("#user-add-pass").value, is_admin: $("#user-add-admin").checked } });
    toast(`Added ${u.username}`, "ok"); e.target.reset(); loadUsers();
  } catch (err) { toast(err.message, "error"); }
});

// ---------- live events ----------
function connectEvents() {
  const es = new EventSource("/api/events");
  let connected = false;
  es.onopen = () => {
    if (connected && state.tvId) refreshPlayer(state.tvId);
    connected = true;
  };
  es.onmessage = (e) => {
    const m = JSON.parse(e.data);
    if (m.type === "job") onJob(m);
    else if (m.type === "player") onPlayer(m);
    else if (m.type === "toast") toast(m.message, m.level || "info");
    else if (m.type === "timers") { loadTimers(m.tv_id); if ($("#timer-dialog").open) loadPresets(m.tv_id); }
    else if (m.type === "scan") onScan(m);
    else if (m.type === "update") renderUpdates(m);
    else if (m.type === "update_log") { const l = $("#upd-log"); l.textContent += (l.textContent ? "\n" : "") + m.line; l.scrollTop = l.scrollHeight; if (updState) updState.log = null; }
    else if (m.type === "restarting" && $("#restart-overlay").hidden) api("/api/system").then((i) => showRestartOverlay(i.boot_id)).catch(() => showRestartOverlay(null));
    else if (m.type === "video_updated" || m.type === "video_removed") {
      if (m.video_id == null) state.videoCache.clear(); else state.videoCache.delete(m.video_id);
      const d = $("#drawer");   // a cut finished: show the new file in the open details
      if (m.type === "video_updated" && !d.hidden && d.dataset.cutting && d.dataset.id == m.video_id) openDrawer(m.video_id);
      scheduleReload(); loadFacetsSoon();
    }
  };
}
let facetTimer;
const loadFacetsSoon = () => { clearTimeout(facetTimer); facetTimer = setTimeout(loadFacets, 1500); };

// ---------- keyboard ----------
document.addEventListener("keydown", (e) => {
  if (document.querySelector("dialog[open]")) return;   // Esc closes the dialog itself
  if (e.key === "Escape" && document.body.classList.contains("nav-open")) {
    $("#nav-more").click();
    $("#nav-more").focus();
    return;
  }
  if (e.key === "Escape") {
    const menu = $(".menu:not([hidden])");
    if (menu) { closeMenus(); menu.previousElementSibling.focus(); }
    else if (!$("#drawer").hidden) closeDrawer();
    else if (!$("#tree").hidden && isPhone()) { setTreeSide(false); $("#tree-toggle").focus(); }
    else if (state.selected.size || state.allMatching) { state.selected.clear(); state.allMatching = false; renderLibrary(); }
  }
  if (e.key === "/" && !["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) { e.preventDefault(); showTab("library"); $("#q").focus(); }
});

// ---------- boot ----------
const home = setupHome({ $, fetchPages, api, state, fmt, esc, thumbUrl, playOnTv, openDrawer, toast, refreshPlayer,
  queue: (id) => bulk("queue", [id]), browserPlay,
  openLibrary(filters) {
    state.filters = filters; state.allMatching = false;
    setQuery(""); $("#q").value = ""; playlistSort(); syncToolbar(); persist(); showTab("library"); if (filters.playlist) loadLibrary();
  }
});
(async function boot() {
  let st;
  try { st = await api("/api/auth/status"); } catch (err) { toast(err.message, "error"); return; }
  if (st.needs_setup) { showAuth("setup"); return; }
  if (!st.user && !st.guest_access) { showAuth("login"); return; }
  state.me = st.user;
  if (!state.me) dropMemberLists();
  $("#show-streams").checked = showStreams();
  state.role = st.user ? (st.user.is_admin ? "admin" : "user") : "guest";
  document.body.dataset.role = state.role;
  const account = $("#me-btn");
  account.title = st.user ? st.user.username : "Sign in";
  account.setAttribute("aria-label", account.title);
  account.innerHTML = icon("account") + "<span>" + esc(account.title) + "</span>";
  showMyUsage();
  syncToolbar();
  initHelp();
  connectEvents();
  $("main").insertAdjacentHTML("afterbegin", '<div id="loading">' + placeholders + '</div>');
  await loadTvs();
  const jobs = await api("/api/jobs").catch(() => []);
  jobs.forEach((j) => state.jobs.set(j.video_id, j));
  renderJobs();
  loadFacets();
  await loadViews();
  const fromHash = viewFromHash();
  if (!fromHash) await loadLibrary();
  if (state.tvId) refreshPlayer(state.tvId);
  if (state.role === "admin") loadUpdates();
  $("#loading").remove();
  const tab = location.hash.slice(1);
  showTab(!fromHash && validTab(tab) ? tab : fromHash ? "library" : "home", "replace");
})();
