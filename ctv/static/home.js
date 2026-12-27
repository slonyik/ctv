export function captionTrack(v) {
  // The server accepts only language codes.
  const lang = v?.caption?.language;
  return lang && /^[a-zA-Z0-9-]+$/.test(lang)
    ? `<track kind="subtitles" label="${lang}" srclang="${lang}" src="/captions/${v.id}.vtt" default>` : "";
}

export function setupHome({ $, api, state, fmt, esc, thumbUrl, playOnTv, openDrawer, toast, openLibrary, refreshPlayer }) {
  const shelves = $("#shelves");
  let generation = 0;
  function shelf(title, videos, action) {
    if (!videos.length) return "";
    const cards = videos.map(v => {
      const pos = v.my_resume_position, end = v.play_end || v.duration;
      const resume = action === "resume";
      const label = resume ? end ? fmt.dur(end-pos) + " left" : "Resume " + fmt.dur(pos) : fmt.dur(end);
      return `<article>
        <button class="cover" data-${resume ? "resume" : "details"}="${v.id}" aria-label="${resume ? "Continue" : "Details"} ${esc(v.title)}">
          <img loading="lazy" src="${esc(thumbUrl(v))}" alt="">
          <small>${resume ? "▶ " : ""}${label}</small>
          ${resume && end ? `<progress value="${pos}" max="${end}"></progress>` : ""}
        </button>
        <div class="shelf-text"><button class="shelf-title" data-details="${v.id}">${esc(v.title)}</button>
          ${state.me ? `<button class="link" data-${action}btn="${v.id}" aria-label="${resume ? "Dismiss" : action === "remove" ? "Remove from Watch Later" : "Watch later"}">${action === "add" ? "＋" : "✕"}</button>` : ""}
        </div><div class="muted">${esc(v.channel || v.submitted_by)}</div></article>`;
    });
    const filter = action === "resume" ? "resumable" : action === "remove" ? "later" : "";
    const more = filter ? `<button class="link" data-all="${filter}">View all</button>` : "";
    return `<h2>${title} ${more}</h2><div class="shelf">${cards.join("")}</div>`;
  }
  async function refresh() {
    if ($("#tab-home").hidden) return;
    const seq = ++generation;
    try {
      const [recent, resume, saved, lists] = await Promise.all([
        api("/api/videos?status=done&limit=16"),
        state.me && api("/api/videos?resumable=true&sort=watched&limit=16"),
        state.me && api("/api/videos?later=true&limit=16"),
        state.me && api("/api/playlists")
      ]);
      if (seq !== generation) return;
      const mine = (lists || []).filter(p => p.owner_id === state.me.id);
      const offsets = new Map([...shelves.querySelectorAll(".shelf")].map(s => [s.previousElementSibling.textContent, s.scrollLeft]));
      shelves.innerHTML = shelf("Continue watching", resume?.items || [], "resume") +
        (recent.items.length ? shelf("Recently added", recent.items, "add") :
          '<div class="panel"><h2>Start your library</h2><p>Send a video link above or browse the library.</p><button data-goto="library">Open library</button></div>') +
        shelf("Watch Later", saved?.items || [], "remove") +
        (mine.length ? '<h2>Your playlists</h2><div class="shelf">' + mine.map(p =>
          `<button data-list="${p.id}">${esc(p.name)} · ${p.n}</button>`).join("") + "</div>" : "");
      for (const s of shelves.querySelectorAll(".shelf")) s.scrollLeft = offsets.get(s.previousElementSibling.textContent) || 0;
    } catch (e) { toast(e.message, "error"); }
  }
  async function later(id, remove) {
    await api("/api/videos/" + id + "/later", { method: remove ? "DELETE" : "PUT" });
    toast(remove ? "Removed from Watch Later" : "Saved for later");
    await refresh();
  }
  shelves.onclick = async e => {
    const d = e.target.closest("button")?.dataset;
    if (!d) return;
    try {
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
        ${r.entries.map(item => `<p><button data-save="${esc(item.url)}">Download</button> ${esc(item.title)}</p>`).join("")}</details>`).join("");
    } catch (e) { toast(e.message, "error"); }
  }
  $("#feeds").ontoggle = e => { if (e.target.open) feeds(); };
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
  return { refresh, later };
}
