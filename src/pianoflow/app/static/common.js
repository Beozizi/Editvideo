// Shared helpers of the two PianoFlow app pages.
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (n) => Number(n || 0).toLocaleString("vi-VN");

function hms(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  const p = (x) => String(x).padStart(2, "0");
  return `${Math.floor(s / 3600)}:${p(Math.floor(s / 60) % 60)}:${p(s % 60)}`;
}

function parseHms(text) {
  const parts = String(text || "").trim().split(":").map(Number);
  if (!parts.length || parts.length > 3 || parts.some((x) => !Number.isFinite(x) || x < 0)) return NaN;
  return parts.reduce((acc, x) => acc * 60 + x, 0);
}

const ICONS = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  film: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-2.9 1.2V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-2.9-1.2l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0-1.2-2.9H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.2-2.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 2.9-1.2V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 2.9 1.2l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0 1.2 2.9h.1a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  help: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 1-1 1.7M12 17h.01"/>',
  power: '<path d="M12 3v9M6.3 6.3a8 8 0 1 0 11.4 0"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.6-6.4M21 4v5h-5"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  play: '<path d="M7 4l13 8-13 8z"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  home: '<path d="M3 11l9-8 9 8M5 10v10h14V10"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5"/>',
  moon: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  undo: '<path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
};
const icon = (name) => `<svg class="ic" viewBox="0 0 24 24">${ICONS[name] || ""}</svg>`;

function fillIcons(root = document) {
  $$("[data-ic]", root).forEach((el) => { el.outerHTML = icon(el.dataset.ic); });
}

async function api(action, data) {
  const body = data || {};
  const r = await fetch("/api/" + action, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-PianoFlow": "1" },
    body: JSON.stringify(body),
  });
  const j = await r.json();
  if (!j.ok) throw new Error(j.error || "Có lỗi xảy ra.");
  return j;
}

let toastTimer = null;
function toast(message, kind) {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast show" + (kind === "fail" ? " fail" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, kind === "fail" ? 7000 : 3500);
}

// run an action from a button; errors become a red toast
async function act(fn) {
  try { return await fn(); } catch (e) { toast(e.message, "fail"); return null; }
}

function showView(name) {
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + name));
  $$(".nav button[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  const active = $(`.nav button[data-view="${name}"]`);
  if (active) $("#page-title").textContent = active.dataset.title || active.textContent.trim();
  $(".content").scrollTop = 0;
}

function askConfirm(title, text, okLabel, cancelLabel) {
  return new Promise((resolve) => {
    const back = $("#modal");
    $("#modal-title").textContent = title;
    $("#modal-text").textContent = text;
    $("#modal-ok").textContent = okLabel || "Đồng ý";
    $("#modal-cancel").textContent = cancelLabel || "Hủy";
    back.classList.add("show");
    const done = (v) => { back.classList.remove("show"); resolve(v); };
    $("#modal-ok").onclick = () => done(true);
    $("#modal-cancel").onclick = () => done(false);
  });
}

async function pickInto(input, kind) {
  const r = await act(() => api("pick", { kind, initial: input.value }));
  if (r && r.path) { input.value = r.path; input.dispatchEvent(new Event("input")); }
}

// ---- the job card (progress of the one long task) ----
const lastLogTotals = {};
// opts.prefix: the ids of the card start with it ("job": laying out; "rj": rendering)
function renderJob(job, opts = {}) {
  const p = opts.prefix || "job";
  const el = (part) => $(`#${p}-${part}`);
  const has = !!job.title;
  el("card").style.display = has ? "" : "none";
  if (!has) return;
  el("title").textContent = job.title;
  const badge = el("badge");
  const states = {
    run: ["run", "Đang chạy"], ok: ["ok", opts.okLabel || "Hoàn tất"], fail: ["fail", "Có lỗi"],
    cancelled: ["warn", "Đã dừng"], confirm: ["warn", "Cần xác nhận"],
    review: ["ok", "Chờ duyệt"],
  };
  const st = states[job.running ? "run" : job.result] || ["", ""];
  badge.className = "badge " + st[0];
  badge.textContent = st[1];
  const bar = el("bar");
  bar.classList.toggle("busy", job.running && job.pct === null);
  const finished = !job.running && (job.result === "ok" || job.result === "review");
  bar.classList.toggle("done", finished);
  bar.firstElementChild.style.width = (finished ? 100 : job.pct ?? 0) + "%";
  el("stage").textContent = job.running ? job.stage : (finished ? "Xong" : "");
  el("meta").textContent = (job.running && job.pct !== null ? job.pct + "% · " : "") + "đã chạy " + hms(job.elapsed);
  const msg = el("message");
  const kind = { ok: "ok", fail: "fail", cancelled: "warn", confirm: "warn", review: "ok" }[job.result] || "";
  msg.style.display = !job.running && job.message ? "" : "none";
  msg.className = "note " + kind;
  msg.textContent = job.message || "";
  el("stop").style.display = job.running ? "" : "none";
  if (job.log_total !== lastLogTotals[p]) {
    lastLogTotals[p] = job.log_total;
    const log = el("log");
    const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
    log.textContent = job.log.join("\n");
    if (stick) log.scrollTop = log.scrollHeight;
  }
}

// the Stop button and the log switch of a job card; which: what "stop" stops on the server
function wireJobCard(prefix, which) {
  $(`#${prefix}-stop`).onclick = () => act(() => api("stop", { which }));
  $(`#${prefix}-log-toggle`).onclick = () => {
    const open = $(`#${prefix}-log`).classList.toggle("open");
    $(`#${prefix}-log-toggle`).textContent = open ? "Ẩn nhật ký" : "Xem nhật ký";
    if (open) $(`#${prefix}-log`).scrollTop = $(`#${prefix}-log`).scrollHeight;
  };
}

function startPolling(render) {
  let failures = 0;
  let version = null;
  async function tick() {
    try {
      const r = await fetch("/api/state");
      const state = await r.json();
      failures = 0;
      $("#offline").classList.remove("show");
      // a newer program took the port over (self-update): this page belongs to the old one
      if (version && state.version && state.version !== version) { location.reload(); return; }
      version = state.version || version;
      render(state);
    } catch (e) {
      if (++failures >= 3) $("#offline").classList.add("show");
    }
    setTimeout(tick, 1000);
  }
  tick();
}

function wireCommon() {
  fillIcons();
  $$(".nav button[data-view]").forEach((b) => { b.onclick = () => showView(b.dataset.view); });
  wireJobCard("job", "prepare");
  $("#quit").onclick = async () => {
    const text = document.body.dataset.quitText || "Đóng ứng dụng?";
    if (!(await askConfirm("Thoát Render Video HM", text, "Thoát"))) return;
    await act(() => api("quit"));
    window.close();
    $("#offline").classList.add("show");
  };
}
