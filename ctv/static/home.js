import { icon, cardMenu, placeholders } from "./ui.js";

export function captionTrack(v) {
  // The server accepts only language codes.
  const lang = v?.caption?.language;
  return lang && /^[a-zA-Z0-9-]+$/.test(lang)
    ? `<track kind="subtitles" label="${lang}" srclang="${lang}" src="/captions/${v.id}.vtt" default>` : "";
}

export function setupHome({ $, fetchPages, api, state, fmt, esc, thumbUrl, playOnTv, openDrawer, toast, openLibrary, refreshPlayer, queue, browserPlay }) {
  const shelves = $("#shelves");
  let generation = 0;
  // the Library's hover buttons: ▶ play on the TV (resumes in Keep watching), 🖥 in the browser, ＋ queue
  function quick(v, resume) {
    if (["failed", "cancelled"].includes(v.status)) return "";
    const btn = (act, title, text, cls = "") => `<button${cls} data-act="${act}" data-id="${v.id}"${act === "play" && resume ? ' data-mode="resume"' : ""} title="${title}" aria-label="${title}">${text}</button>`;
    return `<div class="quick">${btn("play", "Play on TV", "▶")}` +
      (v.status === "done" ? btn("browser", "Play in the browser (the TV is not affected)", "🖥") : "") +
      btn("queue", "Add to TV queue", "＋") + "</div>" + btn("play", "Play on TV", "▶", ' class="quick-touch"');
  }
  function cards(videos, action) {
    return videos.map(v => {
      const pos = v.my_resume_position, end = v.play_end || v.duration;
      const resume = action === "resume";
      const label = resume ? end ? fmt.dur(end-pos) + " left" : "Resume " + fmt.dur(pos) : fmt.dur(end);
      return `<article>
        <div class="cover-wrap"><button class="cover" data-${resume ? "resume" : "details"}="${v.id}" aria-label="${resume ? "Continue" : "Details"} ${esc(v.title)}">
          <img data-preview="${v.preview ? "/previews/" + esc(v.preview) : ""}" loading="lazy" src="${esc(thumbUrl(v))}" alt="">
          <small>${label}</small>
          ${pos && end ? `<progress value="${pos}" max="${end}"></progress>` : ""}
        </button>${quick(v, resume)}</div>
        <div class="shelf-text"><button class="shelf-title" data-details="${v.id}">${esc(v.title)}</button>
          ${state.me && action ? `<button class="link" data-${action}btn="${v.id}" aria-label="${resume ? "Dismiss" : action === "remove" ? "Remove from Watch Later" : "Watch later"}">${icon(action === "add" ? "plus" : "close")}</button>` : ""}
          ${cardMenu(v.id)}
        </div><div class="muted">${esc(v.channel || v.submitted_by)}</div></article>`;
    }).join("");
  }
  function shelf(title, videos, action) {
    if (!videos.length) return "";
    const more = action === "resume" ? 'data-all="resumable"' : `data-goto="${action === "remove" ? "later" : "library"}"`;
    return `<h2>${title}<button class="link" ${more}>View all →</button></h2>
      <div class="shelf">${cards(videos, action)}</div>`;
  }
  function featured([v, ...rest]) {
    if (!v) return "";
    const end = v.play_end || v.duration, pos = v.my_resume_position;
    return `<article class="feature">
      <button class="cover" data-details="${v.id}" aria-label="Video details"><img data-preview="${v.preview ? "/previews/" + esc(v.preview) : ""}" src="${esc(thumbUrl(v))}" alt=""></button>
      <div class="feature-copy">
        <button class="eyebrow link" data-all="resumable">Continue watching →</button>
        <h1>${esc(v.title)}</h1>
        <div class="muted">${[esc(v.channel), end ? fmt.dur(end-pos) + " left" : fmt.dur(pos)].filter(Boolean).join(" · ")}</div>
        ${end ? `<progress value="${pos}" max="${end}"></progress>` : ""}
        <div class="row"><button class="primary" data-resume="${v.id}">${icon("play")} Resume on TV</button>
        ${cardMenu(v.id)}<button class="link" data-resumebtn="${v.id}" title="Dismiss">${icon("close")}</button></div>
      </div></article>` + shelf("Keep watching", rest, "resume");
  }

  let limit = 48;
  async function collection(name, more = false) {
    const box = $("#tab-" + name + " .collection");
    if (!more) limit = 48;
    const seq = ++generation;
    if (!box.childElementCount) box.innerHTML = placeholders;
    const query = name === "later" ? "later=true" : "watched=true&sort=watched&order=desc";
    try {
      const {items, total} = await fetchPages(new URLSearchParams(query), limit);
      if (seq !== generation) return;
      box.innerHTML = items.length ? `<div class="shelf">${cards(items, name === "later" ? "remove" : "")}</div>` +
        (items.length < total ? '<button data-next>Show more</button>' : "") :
        `<div class="empty">${name === "later" ? "Save videos here with Watch Later." : "Videos you watch will appear here."}</div>`;
    } catch (e) { if (seq === generation) box.textContent = e.message; }
  }

  async function refresh() {
    for (const name of ["later", "history"]) {
      if (!$("#tab-" + name).hidden) return collection(name, true);
    }
    if ($("#tab-home").hidden) return;
    const seq = ++generation;
    if (!shelves.childElementCount) shelves.innerHTML = placeholders;
    try {
      const [recent, resume, saved, lists] = await Promise.all([
        api("/api/videos?status=done&limit=16"),
        state.me && api("/api/videos?resumable=true&sort=watched&limit=16"),
        state.me && api("/api/videos?later=true&limit=16"),
        state.me && api("/api/playlists")
      ]);
      if (seq !== generation) return;
      const mine = (lists || []).filter(p => p.owner_id === state.me.id);
      shelves.innerHTML = featured(resume?.items || []) +
        (recent.items.length ? shelf("Recently added", recent.items.slice(0, 8), "add") :
          '<div class="panel"><h2>Start your library</h2><p>Send a video link above or browse the library.</p><button data-goto="library">Open library</button></div>') +
        shelf("Watch Later", saved?.items?.slice(0, 4) || [], "remove") +
        (mine.length ? '<h2>Your playlists</h2><div class="shelf">' + mine.map(p =>
          `<button data-list="${p.id}">${esc(p.name)} · ${p.n}</button>`).join("") + "</div>" : "");
    } catch (e) { if (seq === generation) shelves.textContent = e.message; }
  }
  async function later(id, remove) {
    await api("/api/videos/" + id + "/later", { method: remove ? "DELETE" : "PUT" });
    toast(remove ? "Removed from Watch Later" : "Saved for later");
    await refresh();
  }
  for (const box of [shelves, $("#tab-later"), $("#tab-history")]) box.onclick = async e => {
    const d = e.target.closest("button")?.dataset;
    if (!d) return;
    try {
      if (d.next !== undefined) {
        limit += 48;
        return collection(box.id.slice(4), true);
      }
      if (d.act === "play") playOnTv(+d.id, d.mode);
      if (d.act === "queue") queue(+d.id);
      if (d.act === "browser") browserPlay([+d.id]);
      if (d.resume) playOnTv(+d.resume, "resume");
      if (d.details) openDrawer(+d.details);
      if (d.list) openLibrary({ playlist: +d.list });
      if (d.all) openLibrary({ [d.all]: true });
      if (d.removebtn || d.addbtn) await later(d.removebtn || d.addbtn, !!d.removebtn);
      if (d.resumebtn) {
        await api("/api/videos/" + d.resumebtn + "/dismiss", { method: "POST" });
        refresh();
      }
    } catch (err) { toast(err.message, "error"); }
  };

  async function feeds() {
    try {
      const rows = await api("/api/subscriptions");
      $("#feed-list").innerHTML = rows.map(r => `<details>
        <summary>${esc(r.title || r.url)} · ${r.auto ? "Auto-download" : "Following"}</summary>
        <button data-unfollow="${r.id}">Unfollow</button>
        <p class="muted">${esc(r.error || (r.checked ? "Checked " + fmt.ago(r.checked) : "Checking…"))}</p>
        ${r.entries.map(item => `<p><button data-save="${esc(item.url)}">Download</button> ${esc(item.title)}</p>`).join("")}</details>`).join("") || '<p class="muted">No subscriptions yet.</p>';
    } catch (e) { toast(e.message, "error"); }
  }

  $("#follow").onsubmit = async e => {
    e.preventDefault();
    const [url, auto, button] = e.target.elements;
    button.disabled = true;
    button.textContent = "Checking…";
    try {
      await api("/api/subscriptions", {method:"POST", body:{url:url.value, auto:auto.checked}});
      e.target.reset();
      await feeds();
    } catch (err) { toast(err.message, "error"); }
    finally { button.disabled = false; button.textContent = "Follow"; }
  };
  $("#feed-list").onclick = async e => {
    const { unfollow, save } = e.target.dataset;
    try {
      if (unfollow) { await api("/api/subscriptions/" + unfollow, {method:"DELETE"}); feeds(); }
      if (save) {
        await api("/api/submit", {method:"POST", body:{url:save, action:"download"}});
        toast("Sent to library");
      }
    } catch (err) { toast(err.message, "error"); }
  };

  async function check() {
    const box = $("#health-result");
    box.textContent = "Checking TVs and server…";
    try {
      const [report, disk, players] = await Promise.all([api("/api/diagnostics"), api("/api/stats"),
        Promise.all(state.tvs.map(t => refreshPlayer(t.id)))]);
      box.innerHTML = "<h3>TVs</h3>" + (players.map((p,i) =>
        `<p>${esc(state.tvs[i]?.name)} · ${esc(p.online ? p.state || "Online" : p.error || "Offline")}</p>`).join("") || "No TV configured") +
        `<h3>Server</h3><p>${fmt.size(disk.disk_free)} free of ${fmt.size(disk.disk_total)}</p>` +
        report.components.map(c => esc(c.name + " " + (c.installed || "missing"))).join(" · ") +
        "<h3>Recent download failures</h3>" + (report.failures.map(v =>
          `<p><button class="link" data-failure="${v.id}">${esc(v.title)}</button> ${esc(v.error)}</p>`).join("") || "None");
    } catch (err) { box.textContent = err.message; }
  }
  $("#health-result").onclick = e => { if (e.target.dataset.failure) openDrawer(+e.target.dataset.failure); };
  $("#diagnostics").ontoggle = e => { if (e.target.open) check(); };
  $("#check-health").onclick = check;
  return { refresh, later, feeds, collection };
}
