// Only submit permutations of the displayed snapshot. Another phone or auto-advance may win.
export function setupQueue({ $, state, videoInfo, fmt, esc, api, onPlayer, refreshPlayer, toast }) {
  const box = $("#np-queue-list");
  let snapshot = [], tvId, generation = 0, drag;
  async function move(from, to) {
    if (tvId !== state.tvId || from === to || !snapshot[from] || !snapshot[to]) return;
    const order = [...snapshot], target = tvId;
    order.splice(to, 0, ...order.splice(from, 1));
    try {
      onPlayer(await api(`/api/player/${target}/queue/order`, { method: "PUT", body: { expected: snapshot, order } }));
    } catch (e) {
      toast(e.message, "error");
      refreshPlayer(target);
    }
  }
  box.addEventListener("click", e => {
    const b = e.target.closest("[data-move]");
    if (b) {
      const i = Number(b.closest(".qi").dataset.index);
      move(i, i + Number(b.dataset.move));
    }
  });
  box.ondragstart = e => {
    const row = e.target.closest(".qi");
    if (!row) return;
    drag = { from: Number(row.dataset.index), snapshot };
    e.dataTransfer.setData("text/plain", row.dataset.index);
  };
  box.ondragover = e => { if (drag) e.preventDefault(); };
  box.ondragend = () => { drag = null; };
  box.ondrop = e => {
    e.preventDefault();
    const row = e.target.closest(".qi");
    if (row && drag?.snapshot === snapshot) move(drag.from, Number(row.dataset.index));
    drag = null;
  };
  return async function renderQueue() {
    const seq = ++generation, target = state.tvId, ids = state.player[target]?.queue || [];
    const items = await Promise.all(ids.map(videoInfo));
    if (seq !== generation || target !== state.tvId) return;
    let seconds = 0, unknown = false;
    const rows = items.map((v, i) => {
      const length = (v?.play_end || v?.duration || 0) - (v?.play_start || 0);
      if (length > 0) seconds += length; else unknown = true;
      return `<div class="qi" draggable="true" data-index="${i}">
        <span>${i+1}. ${esc(v?.title || "🔒 Private video")}</span>
        <button data-move="-1" aria-label="Move item ${i+1} up" ${i ? "" : "disabled"}>↑</button>
        <button data-move="1" aria-label="Move item ${i+1} down" ${i+1 < ids.length ? "" : "disabled"}>↓</button>
        <button class="link" data-qplay="${ids[i]}">Play now</button>
        <button class="link" data-qrm="${ids[i]}">Remove</button></div>`;
    });
    const html = rows.length ? `<p class="muted">Up next · ${seconds ? fmt.dur(seconds) + (unknown ? " + more" : " estimated") : "Length unknown"}</p>
      ${rows.join("")}<button class="link" data-qbrowser>▶ Play queue in browser</button><button class="link" data-qclear>Clear queue</button>`
      : '<p class="muted">Queue is empty.</p>';
    if (tvId === target && box.rendered === html) return;
    drag = null;
    snapshot = [...ids];
    tvId = target;
    box.rendered = html;
    box.innerHTML = html;
  };
}
