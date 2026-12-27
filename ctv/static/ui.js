// SVG paths share a 24px viewBox. Accessible names live on the controls.
const paths = {
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  list: "M4 5h.2M4 12h.2M4 19h.2M9 5h12M9 12h12M9 19h12",
  tree: "M9 3h6v5H9zM3 16h6v5H3zM15 16h6v5h-6zM12 8v4M6 16v-4h12v4",
  home: "M3 10 12 3l9 7v11h-7v-7h-4v7H3z",
  library: "M3 4v16m5-16v16m5-16 6 16",
  remote: "M8 2h8q2 0 2 2v16q0 2-2 2H8q-2 0-2-2V4q0-2 2-2 M10 7a2 2 0 1 0 4 0 2 2 0 1 0-4 0M10 14h4m-4 4h4",
  tvs: "M2 4h20v14H2zM8 21h8",
  later: "M5 3h14v18l-7-5-7 5z",
  history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v6l3 2",
  subscriptions: "M4 20h.1M4 12a8 8 0 0 1 8 8M4 4a16 16 0 0 1 16 16",
  settings: "M3 7h3m4 0h11M3 17h11m4 0h3M6 4h4v6H6zM14 14h4v6h-4z",
  logs: "M3 5h18M3 12h12M3 19h15",
  help: "M7 3h10v18H7zM11 18h2",
  account: "M4 21a8 7 0 0 1 16 0M8 7a4 4 0 1 0 8 0 4 4 0 1 0-8 0",
  sidebar: "M3 4h18v16H3zM9 4v16",
  more: "M5 12h.2M12 12h.2M19 12h.2",
  play: "M6 4v16l13-8z", pause: "M8 5v14m8-14v14",
  stop: "M6 6h12v12H6z", next: "M5 5v14l11-7zM19 5v14",
  power: "M12 2v10M6 6a9 9 0 1 0 12 0",
  moon: "M21 14A9 9 0 0 1 10 3a9 9 0 1 0 11 11Z",
  clock: "M12 3a9 9 0 1 0 .01 0M12 7v6l3 2",
  up: "M5 12l7-7 7 7m-7-7v14", down: "M5 12l7 7 7-7m-7 7V5",
  plus: "M5 12h14M12 5v14", close: "M6 6l12 12M18 6 6 18",
  link: "M9 15l6-6m-5-3 2-2a5.66 5.66 0 0 1 8 8l-2 2m-4 4-2 2a5.66 5.66 0 0 1-8-8l2-2",
};
export function icon(name) {
  return `<svg class="glyph" aria-hidden="true" viewBox="0 0 24 24" fill="${["play","stop","next"].includes(name) ? "currentColor" : "none"}" stroke="currentColor" stroke-width="${name === "more" ? 4 : 1.8}" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name]}"/></svg>`;
}

export function setupNavigation($, $$) {
  for (const b of $$(".tabs [data-tab], #mobile-nav button")) {
    b.title = b.textContent;
    b.setAttribute("aria-label", b.title);
    b.innerHTML = icon(b.dataset.tab || b.dataset.goto || "more") + "<span>" + b.title + "</span>";
  }
  for (const [id, name] of Object.entries({
    "view-grid":"grid", "view-list":"list", "view-tree":"tree",
    collapse:"sidebar", "send-more":"settings", "np-stop":"stop", "np-next":"next",
    "np-screen":"moon", "np-off":"power", "np-expand":"remote", "drawer-close":"close"
  })) $("#" + id).innerHTML = icon(name);
  $("#np-timer").insertAdjacentHTML("afterbegin", icon("clock"));
  $("#send-url").insertAdjacentHTML("beforebegin", icon("link"));
  const collapse = $("#collapse");
  function resizeRail(compact) {
    document.body.classList.toggle("compact", compact);
    collapse.setAttribute("aria-expanded", String(!compact));
    collapse.title = compact ? "Expand sidebar" : "Collapse sidebar";
  }
  resizeRail(localStorage.getItem("ctv.compact") === "1");
  collapse.onclick = () => {
    resizeRail(!document.body.classList.contains("compact"));
    localStorage.setItem("ctv.compact", document.body.classList.contains("compact") ? "1" : "0");
  };
}

export function setupSettings($, $$) {
  const tabs = $("#sections");
  function select(name) {
    for (const b of $$("[data-section]")) b.setAttribute("aria-pressed", String(b.dataset.section === name));
    for (const el of $$("[data-panel]")) el.hidden = !el.dataset.panel.split(" ").includes(name);
  }
  tabs.onclick = e => {
    const name = e.target.closest("button")?.dataset.section;
    if (name) select(name);
  };
  $("#settings").addEventListener("invalid", e => select(e.target.closest("[data-panel]").dataset.panel), true);
  select("Playback");
}

export function confirmAction(message, action = "Delete") {
  const box = document.querySelector("#confirm-action");
  if (box.open) return Promise.resolve(false);
  box.querySelector("h2").textContent = action + "?";
  box.querySelector("p").textContent = message;
  box.querySelector("[value=ok]").textContent = action;
  box.returnValue = "";
  box.showModal();
  return new Promise(resolve => box.addEventListener("close", () => resolve(box.returnValue === "ok"), { once:true }));
}

export const cardMenu = id => `<button class="card-menu" data-options="${id}" aria-label="Video actions" aria-haspopup="dialog">${icon("more")}</button>`;
export const placeholders = '<div class="shelf" role="status" aria-label="Loading videos">' + '<div class="skeleton"></div>'.repeat(6) + '</div>';

// A small ✕ in text fields that empties them. CSS shows it only when the field has text (:placeholder-shown).
const CLEARABLE = 'input:not([type]), input[type=text], input[type=url], input[type=search], textarea';
export function clearable(roots) {
  for (const root of roots) for (const el of root.querySelectorAll(CLEARABLE)) {
    if (el.dataset.clearable !== undefined || el.dataset.noclear !== undefined) continue;
    el.dataset.clearable = "";
    if (!el.placeholder) el.placeholder = " ";
    const wrap = document.createElement("span");
    wrap.className = "clearable" + (el.tagName === "TEXTAREA" ? " multi" : "");
    el.replaceWith(wrap);
    wrap.append(el);
    wrap.insertAdjacentHTML("beforeend", `<button type="button" class="clear-btn" aria-label="Clear" title="Clear" tabindex="-1">${icon("close")}</button>`);
  }
}
document.addEventListener("mousedown", e => { if (e.target.closest(".clear-btn")) e.preventDefault(); });   // keep focus in the field
document.addEventListener("click", e => {
  const b = e.target.closest(".clear-btn");
  if (!b) return;
  e.preventDefault();
  const el = b.previousElementSibling;
  el.value = "";
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
  el.focus();
});

// In-page replacement for prompt(): the text (or null when cancelled), with ✕ to empty the field.
export function askText(message, value = "", { type = "text", ok = "OK" } = {}) {
  const box = document.querySelector("#ask-text");
  if (box.open) return Promise.resolve(null);
  const input = box.querySelector("#ask-input"), pw = box.querySelector("#ask-pw");
  const field = type === "password" ? pw : input;
  input.parentElement.hidden = type === "password";
  pw.hidden = type !== "password";
  box.querySelector("p").textContent = message;
  box.querySelector("[value=ok]").textContent = ok;
  input.value = pw.value = "";
  field.value = value ?? "";
  box.returnValue = "";
  box.showModal();
  field.focus();
  field.select();
  return new Promise(resolve => box.addEventListener("close", () => {
    const v = box.returnValue === "ok" ? field.value : null;
    input.value = pw.value = "";
    resolve(v);
  }, { once: true }));
}
document.addEventListener("keydown", e => {   // Enter means OK (the form's first button is Cancel)
  if (e.key === "Enter" && !e.isComposing && e.target.closest?.("#ask-text input")) { e.preventDefault(); e.target.closest("dialog").close("ok"); }
});
