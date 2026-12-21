// Review screen of the render app: clip order, track order and the joins between tracks.
"use strict";

let rv = null;          // the timeline as the server last sent it
let rvName = "";
let rvBusy = false;
let rvJobRunning = false;     // this video is being rendered or laid out: no changes now
let rvRenderRunning = false;  // another video is being rendered: this one would wait its turn
let rvQueued = false;         // this video already waits in the render queue
const sel = new Set();  // selected clip positions
let anchor = -1;        // last clicked clip (for Shift ranges)
let dragKind = "";      // "clips" | "track"
let dragTrack = -1;
let candIndex = -1;
let lastXmlPath = "";
let srcClips = [];      // every usable source once (the picker of the opening)
let srcPicked = [];     // ticked source ids, in the order they open the video
let srcWant = 0;

const mmss = (s) => {
  s = Math.max(0, Math.round(s || 0));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};
const clock = (s) => (s >= 3600 ? hms(s) : mmss(s));
const secs = (x) => String(Math.round((x || 0) * 10) / 10);

function restoreDissolve(seconds) {
  const select = $("#f-dissolve");
  select.value = Number(seconds ?? 1);
  if (!select.value) select.value = "1";
}

async function openReview(name) {
  const r = await act(() => api("plan_view", { name }));
  if (!r) return false;
  rvName = name;
  anchor = -1;
  applyView(r.view, [], true);
  showView("review");
  return true;
}

function applyView(view, selected, opening = false) {
  // An intro edit, undo, or full XML import can change the saved layer.
  // Avoid resetting a separate project or reloading assets on each clip move.
  if (rv && rv.name === view.name && $("#f-name").value.trim() === view.name &&
      $("#f-beauty").checked && JSON.stringify(rv.intro) !== JSON.stringify(view.intro)) {
    introEditor.reset(view.intro);
    restoredIntroName = view.intro ? view.name : "";
  }
  if ($("#f-name").value.trim() === view.name) {
    if (opening || JSON.stringify(rv?.lighting) !== JSON.stringify(view.lighting)) {
      lightingEditor.reset(view.lighting);
    }
    if (opening || rv?.dissolve_s !== view.dissolve_s) restoreDissolve(view.dissolve_s);
  }
  rv = view;
  sel.clear();
  (selected || []).forEach((i) => sel.add(i));
  renderReview();
}

async function edit(op, extra) {
  if (rvBusy || !rv) return null;
  rvBusy = true;
  const r = await act(() => api("plan_edit", { name: rvName, op, ...(extra || {}) }));
  rvBusy = false;
  if (r) applyView(r.view, r.selected);
  return r;
}

// ---------------------------------------------------------------- drawing

// Only the saved timeline controls these actions, even when the new-video form differs.
function hasBeauty(view = rv) {
  return !!view && view.beauty_source !== "none" && view.beauty !== false;
}

function renderIntroSummary() {
  const visible = hasBeauty() && !!rv.beauty_count;
  $("#rv-card-intro").style.display = visible ? "" : "none";
  if (!visible) return;
  const v = rv.intro;
  const parts = [];
  if (v) {
    if (v.png) parts.push(introName(v.png));
    else if (v.text) parts.push("“" + introTitle(v) + "”");
    if (v.video) parts.push(introName(v.video));
    if (v.png || v.text) parts.push(introPositions[v.position], v.size + " %");
    parts.push(secs(Math.min(v.duration, rv.beauty_s)) + " giây");
  }
  $("#rv-intro-summary").textContent = v ? "Intro · " + parts.join(" · ") : "Intro đang tắt";
  $("#rv-intro-detail").textContent = v
    ? "Chỉ áp dụng khi dựng video. XML cho Premiere không chứa lớp intro."
    : "Thêm chữ, logo PNG hoặc video nền mà vẫn giữ thứ tự clip và nhạc.";
}

function wireIntroReview() {
  const modal = $("#intro-modal");
  const editor = new IntroEditor($("#intro-review"), "rv-intro");
  let submitting = false;
  let name = "";
  function close() {
    if (submitting) return;
    modal.classList.remove("show");
    $(".shell").inert = false;
    editor.reset(null);
    $("#rv-edit-intro").focus();
  }
  $("#rv-edit-intro").onclick = () => {
    if (rvBusy || rvJobRunning || rvQueued || !hasBeauty() || !rv.beauty_count) return;
    name = rvName;
    $("#intro-modal-title").textContent = "Sửa intro · " + name;
    editor.reset(rv.intro);
    $(".shell").inert = true;
    modal.classList.add("show");
    $("#intro-review").scrollTop = 0;
    editor.el("enabled").focus();
  };
  $("#intro-cancel").onclick = close;
  modal.onkeydown = (e) => { if (e.key === "Escape") close(); };
  $("#intro-save").onclick = async () => {
    if (submitting) return;
    if (!rv || name !== rvName || rvBusy || rvJobRunning || rvQueued || !hasBeauty() || !rv.beauty_count) {
      toast("Timeline đã thay đổi hoặc đang được xử lý. Hãy đóng cửa sổ này và kiểm tra lại.", "fail");
      return;
    }
    const data = editor.payload();
    if (!data) return;
    submitting = true;
    $("#intro-review").inert = $("#intro-save").disabled = $("#intro-cancel").disabled = true;
    let result;
    try {
      result = await edit("intro", data);
    } finally {
      submitting = false;
      $("#intro-review").inert = $("#intro-save").disabled = $("#intro-cancel").disabled = false;
    }
    if (!result) return;
    close();
    toast(data.intro ? "Đã lưu intro. Thứ tự clip và nhạc giữ nguyên." : "Đã tắt intro cho timeline này.");
  };
}

function wireLightingReview() {
  const modal = $("#lighting-modal");
  const preview = new LightingPreview();
  const button = $("#rv-edit-lighting");
  const cancel = $("#lighting-cancel");
  const save = $("#lighting-save");
  let current = null;
  let submitting = false;
  function close() {
    if (submitting) return;
    current = null;
    preview.close();
    modal.classList.remove("show");
    $(".shell").inert = false;
    button.focus();
  }
  button.onclick = () => {
    if (rvBusy || rvJobRunning || rvQueued || !rv?.items.length) return;
    current = rv;
    $("#lighting-title").textContent = "Chỉnh ánh sáng · " + rv.name;
    preview.open(rv, sel.values().next().value);
    $(".shell").inert = true;
    modal.classList.add("show");
    $("#lighting-body").scrollTop = 0;
    preview.editor.mode.focus({preventScroll: true});
  };
  cancel.onclick = close;
  modal.onkeydown = (event) => { if (event.key === "Escape") close(); };
  save.onclick = async () => {
    if (submitting) return;
    if (!current || current !== rv || rvBusy || rvJobRunning || rvQueued) {
      toast("Timeline đã thay đổi hoặc đang được xử lý. Hãy đóng cửa sổ này và kiểm tra lại.", "fail");
      return;
    }
    const lighting = preview.payload();
    submitting = save.disabled = cancel.disabled = $("#lighting-body").inert = true;
    let result;
    try {
      result = await edit("lighting", {lighting});
    } finally {
      submitting = save.disabled = cancel.disabled = $("#lighting-body").inert = false;
    }
    if (!result) return;
    close();
    toast(lighting ? "Đã lưu ánh sáng cho cả timeline." : "Đã tắt chỉnh ánh sáng.");
  };
}

function renderReview() {
  $("#rv-empty").style.display = rv ? "none" : "";
  $("#rv-body").style.display = rv ? "" : "none";
  if (!rv) return;
  const m = rv.music;
  const rounds = rv.sections.slice(1);
  const beauty = hasBeauty();
  $("#rv-name").textContent = rv.name;
  $("#rv-sub").textContent = rv.done ? "Video này đã dựng xong và ĐẠT. Dựng lại sẽ ghi đè bản cũ."
    : "Sửa xong bấm Dựng video. Mọi thay đổi được lưu ngay.";
  $("#rv-facts").innerHTML = [
    ["Clip", num(rv.items.length)],
    ["Độ dài video", clock(rv.total_s)],
    ["Tốc độ khung hình", rv.fps + " fps"],
    ["Chuyển cảnh giữa clip", "Hòa tan · " + num(rv.dissolve_s ?? 1) + " giây"],
    ["Nhạc", `${num(m.tracks.filter((t) => t.needed).length)} bài · ${clock(m.total_s)}`],
    ["Phần đẹp", !beauty ? "Tắt · chỉ trộn clip" : rv.beauty_count
      ? `Bật · ${clock(rv.beauty_s)} · ${{ premiere: "Premiere", picked: "tự chọn" }[rv.beauty_source] || "ứng dụng chọn"}`
      : "Bật · chưa tách đoạn mở đầu"],
    ["Số lần lặp", rv.balance.min === rv.balance.max ? `mỗi nguồn ${rv.balance.max} lần`
      : `mỗi nguồn ${rv.balance.min}–${rv.balance.max} lần`],
    ["Lượt trộn", num(rounds.length) + (rounds.length > 1 ? ` · mỗi lượt đủ ${clock(Math.max(...rounds.map((s) => s.len_s)))}` : "")],
    ["Cặp clip trùng", num(rv.repeats)],
  ].map(([k, v]) => `<div class="fact"><span>${k}</span><b>${esc(v)}</b></div>`).join("");

  const notes = [];
  if (rv.shortfall_s > 0.5) {
    notes.push(["warn", `Footage không đủ ${clock(rv.want_s)}: video sẽ dài ${clock(rv.total_s)} ` +
      `(thiếu ${clock(rv.shortfall_s)}). Muốn đủ thì quay lại chọn thêm thư mục rồi lập lại timeline.`]);
  }
  if (m.short_s > 0.05) {
    notes.push(["fail", `Nhạc thiếu ${clock(Math.ceil(m.short_s))} so với video. Hãy thêm bài ở phần Nhạc ` +
      "bên dưới, hoặc giảm số giây cắt đuôi / hòa tiếng. Chưa đủ nhạc thì chưa dựng được."]);
  }
  if (!rv.balance.even) notes.push(["fail", unevenText() + (beauty
    ? " Bấm “Chọn nguồn mở đầu…” rồi Áp dụng để xếp lại cho đều, hoặc bấm Hoàn tác."
    : " Hãy đổi clip hoặc lập lại timeline để cân bằng số lần xuất hiện.")]);
  if (beauty && rv.beauty_source === "picked" && !rounds.length) {
    notes.push(["warn", "Các nguồn mở đầu bạn tích đã chiếm gần hết hoặc quá thời lượng video, nên không còn " +
      "chỗ cho lượt trộn nào: video chỉ gồm phần mở đầu."]);
  }
  if (rv.repeats > 0) {
    notes.push(["", `Có ${num(rv.repeats)} cặp clip liền nhau đã xuất hiện ở một video đã làm hoặc ở ` +
      "một lượt trước của chính video này (ô có nhãn “Trùng cặp”). Kéo một trong hai clip đi " +
      "chỗ khác, hoặc chọn các clip đó rồi bấm Xáo lại."]);
  }
  $("#rv-notes").innerHTML = notes.map(([k, t]) => `<div class="note ${k}">${esc(t)}</div>`).join("");

  renderIntroSummary();
  $("#rv-lighting-summary").textContent = "Ánh sáng footage · " + lightingSummary(rv.lighting);
  $("#rv-lighting-detail").textContent = lightingDetail(rv);
  renderTiles();
  renderMusic();
  renderToolbar();
}

function unevenText(b = rv.balance) {
  const list = (rows) => rows.map((r) => `${r.file} (${r.n} lần)`).join(", ");
  let text = `Số lần xuất hiện của các nguồn đang lệch nhau quá 1 lần (ít nhất ${b.min}, nhiều nhất ${b.max}).`;
  if (b.over.length) text += ` Nhiều: ${list(b.over)}.`;
  if (b.under.length) text += ` Ít: ${list(b.under)}.`;
  return text;
}

function tileHtml(it) {
  const tags = [];
  if (it.repeat) {
    const where = it.repeat === "video này" ? "ở một chỗ trước đó của video này" : `trong video “${esc(it.repeat)}”`;
    tags.push(`<span class="tag warn" title="Sau clip này cũng là clip kế tiếp y như ${where}">Trùng cặp</span>`);
  }
  if (it.used.length) tags.push(`<span class="tag" title="Đã dùng trong: ${esc(it.used.join(", "))}">Đã dùng ${it.used.length}</span>`);
  return `<div class="tile${sel.has(it.i) ? " sel" : ""}" draggable="true" data-i="${it.i}" title="${esc(it.file)}&#10;${esc(it.topic)} · ${it.fps} fps">
    <div class="thumb"><img loading="lazy" src="/thumb/${esc(it.id)}.jpg" alt="" onerror="this.style.visibility='hidden'">
      <span class="no">${it.i + 1}</span><span class="len">${mmss(it.len)}</span></div>
    <div class="cap"><b>${clock(it.start)}</b><span>${esc(it.file)}</span></div>
    <div class="tags">${tags.join("")}</div></div>`;
}

function renderTiles() {
  const parts = [];
  // a line before the first clip of the beauty part and of every round
  const marks = new Map(rv.sections.filter((s) => s.len_s > 0).map((s) => [s.at, s]));
  rv.items.forEach((it) => {
    const s = marks.get(it.i);
    if (s) parts.push(`<div class="grid-mark">${esc(s.label)} · ${clock(s.len_s)}</div>`);
    parts.push(tileHtml(it));
  });
  $("#rv-grid").innerHTML = parts.join("");
}

function renderToolbar() {
  const n = sel.size;
  $("#rv-selinfo").textContent = n ? `Đã chọn ${n} clip` : "Chưa chọn clip nào";
  $$("#rv-tools [data-need]").forEach((b) => {
    const need = b.dataset.need;
    b.disabled = rvJobRunning || (need === "one" ? n !== 1 : need === "some" ? n < 1 : false);
  });
  $("#rv-shuffle").textContent = n >= 2 ? "Xáo các clip đã chọn" : "Xáo lại";
  $("#rv-shuffle").disabled = rvJobRunning;
  $("#rv-undo").disabled = rvJobRunning || !rv.can_undo;
  $("#rv-import").disabled = rvJobRunning;
  const beauty = hasBeauty();
  $("#rv-edit-intro").disabled = !beauty || !rv.beauty_count || rvJobRunning || rvQueued;
  $("#rv-edit-lighting").disabled = !rv.items.length || rvJobRunning || rvQueued;
  $("#rv-import-beauty").disabled = !beauty || rvJobRunning;
  $("#rv-pick").disabled = !beauty || rvJobRunning;
  $("#rv-export-beauty").disabled = !beauty || !rv.beauty_count;
  $("#rv-card-pick").style.display = beauty ? "" : "none";
  $("#rv-card-beauty").style.display = beauty ? "" : "none";
  $("#rv-render").disabled = rvJobRunning || rvQueued || rv.music.short_s > 0.05;
  $("#rv-render-text").textContent = rvQueued ? "Đang trong hàng chờ"
    : rvRenderRunning ? "Thêm vào hàng chờ" : rv.done ? "Dựng lại video" : "Dựng video";
  $$("#rv-grid .tile").forEach((t) => t.classList.toggle("sel", sel.has(Number(t.dataset.i))));
}

function renderMusic() {
  const m = rv.music;
  const rows = [];
  m.tracks.forEach((t, k) => {
    const last = k === m.tracks.length - 1;
    rows.push(`<tr class="track${t.needed ? "" : " dim"}" draggable="true" data-t="${k}">
      <td class="num">${k + 1}</td>
      <td><span class="grip">⋮⋮</span> ${esc(t.name)}${t.needed ? "" : ' <span class="tag">Không dùng tới</span>'}</td>
      <td class="num">${clock(t.start)}</td>
      <td class="num" title="File dài ${mmss(t.duration)}; cắt đầu ${secs(t.cut_head)} s, cắt đuôi ${secs(t.cut_tail)} s">${mmss(t.played)}</td>
      <td class="num nowrap"><button class="btn sm ghost" data-up="${k}" ${k === 0 ? "disabled" : ""} title="Lên một bậc">↑</button>
        <button class="btn sm ghost" data-down="${k}" ${last ? "disabled" : ""} title="Xuống một bậc">↓</button>
        <button class="btn sm ghost" data-drop="${k}" title="Bỏ bài này khỏi video">Bỏ</button></td></tr>`);
    if (!last) {
      const clipped = t.xfade_used + 0.05 < t.xfade
        ? ` <span class="muted">(dùng ${secs(t.xfade_used)} s vì bài ngắn)</span>` : "";
      rows.push(`<tr class="join${t.needed ? "" : " dim"}" data-j="${k}"><td></td><td colspan="4">
        <span class="join-line">Nối sang bài ${k + 2}:
        <label>cắt đuôi <input class="input mini" type="number" min="0" step="0.5" value="${secs(t.cut_tail)}" data-f="cut_tail"> giây</label>
        <label>hòa tiếng <input class="input mini" type="number" min="0" max="30" step="0.5" value="${secs(t.xfade)}" data-f="xfade"> giây</label>${clipped}
        <button class="btn sm" data-listen="${k}">${icon("play")} Nghe thử</button></span></td></tr>`);
    }
  });
  $("#rv-tracks").innerHTML = rows.join("");
  $("#rv-music-sum").textContent = `${num(m.tracks.length)} bài · tổng ${clock(m.total_s)} · video cần ${clock(m.need_s)}`;
  const pool = $("#rv-pool");
  pool.innerHTML = m.pool.map((p) => `<option value="${p.i}">${esc(p.name)} (${mmss(p.duration)})</option>`).join("");
  $("#rv-pool-row").style.display = m.pool.length ? "" : "none";
  $("#rv-pool-empty").style.display = m.pool.length ? "none" : "";
}

// ---------------------------------------------------------------- clip actions

function moveTarget(position) {
  // "the block starts at this place (1-based) of the new order" -> index in the current order
  const others = rv.items.map((it) => it.i).filter((i) => !sel.has(i));
  const k = Math.max(0, Math.min(others.length, position - 1));
  return k >= others.length ? rv.items.length : others[k];
}

function pickTile(i, e) {
  if (e.shiftKey && anchor >= 0) {
    const [a, b] = anchor < i ? [anchor, i] : [i, anchor];
    if (!e.ctrlKey) sel.clear();
    for (let k = a; k <= b; k++) sel.add(k);
  } else if (e.ctrlKey || e.metaKey) {
    sel.has(i) ? sel.delete(i) : sel.add(i);
    anchor = i;
  } else {
    const only = sel.size === 1 && sel.has(i);
    sel.clear();
    if (!only) sel.add(i);
    anchor = i;
  }
  renderToolbar();
}

function clearDropMarks() {
  $$("#rv-grid .drop-before, #rv-grid .drop-after").forEach((t) => t.classList.remove("drop-before", "drop-after"));
  $$("#rv-tracks .drop-row").forEach((t) => t.classList.remove("drop-row"));
}

async function openCandidates() {
  if (sel.size !== 1) return;
  candIndex = [...sel][0];
  const r = await act(() => api("plan_candidates", { name: rvName, index: candIndex }));
  if (!r) return;
  const cur = rv.items[candIndex];
  $("#cand-title").textContent = `Đổi clip số ${candIndex + 1}`;
  $("#cand-text").textContent = r.clips.length
    ? `Chọn một clip chưa có trong phần này của video để thay cho “${cur.file}” (đang hiện ${mmss(cur.len)}). ` +
      `Có ${num(r.total)} clip thay được` + (r.total > r.clips.length ? `, hiển thị ${r.clips.length} clip ít dùng nhất.` : ".")
    : (r.note || "Không còn clip nào khác trong các thư mục đã chọn: mọi clip dùng được đều đã có trong phần này của video.");
  $("#cand-grid").innerHTML = r.clips.map((c) => {
    const short = c.usable + 0.05 < cur.len;
    return `<div class="tile" data-clip="${esc(c.id)}" title="${esc(c.file)}&#10;${esc(c.topic)}">
      <div class="thumb"><img loading="lazy" src="/thumb/${esc(c.id)}.jpg" alt="" onerror="this.style.visibility='hidden'">
        <span class="len">${mmss(c.usable)}</span></div>
      <div class="cap"><span>${esc(c.file)}</span></div>
      <div class="tags">${short ? `<span class="tag warn" title="Clip này ngắn hơn chỗ cần thay: video sẽ ngắn đi ${secs(cur.len - c.usable)} giây">Ngắn hơn</span>` : ""}
        ${c.used.length ? `<span class="tag" title="Đã dùng trong: ${esc(c.used.join(", "))}">Đã dùng ${c.used.length}</span>` : ""}</div></div>`;
  }).join("");
  $("#cand").classList.add("show");
}

// ---------------------------------------------------------------- sources that open the video

async function openSources() {
  if (!hasBeauty()) return;
  const r = await act(() => api("plan_sources", { name: rvName }));
  if (!r) return;
  srcClips = r.clips;
  srcPicked = [...r.picked];
  srcWant = r.want_s;
  $("#src-search").value = "";
  renderSources();
  $("#src").classList.add("show");
}

function renderSources() {
  const q = $("#src-search").value.trim().toLowerCase();
  const at = new Map(srcPicked.map((id, k) => [id, k + 1]));
  const by = new Map(srcClips.map((c) => [c.id, c]));
  // Each dissolve overlaps adjacent clips by the saved timeline duration.
  const total = srcPicked.reduce((a, id) => a + (by.get(id) ? by.get(id).usable : 0), 0)
    - Math.max(0, srcPicked.length - 1) * (rv.dissolve_s ?? 1);
  let text = `Tích những nguồn đẹp sẽ mở đầu video, theo đúng thứ tự muốn chiếu (số trên ô là thứ tự). ` +
    `Bấm “Xem” trên ô để mở clip. Có ${num(srcClips.length)} nguồn dùng được. ` +
    (srcPicked.length ? `Đã tích ${num(srcPicked.length)} nguồn · khoảng ${clock(total)}.`
      : "Chưa tích nguồn nào: bấm Áp dụng thì app tự chọn phần mở đầu.");
  if (srcPicked.length && total >= srcWant) text += ` Đã dài hơn thời lượng video (${clock(srcWant)}): video sẽ chỉ gồm các nguồn này.`;
  $("#src-text").textContent = text;
  $("#src-grid").innerHTML = srcClips.filter((c) => !q || c.file.toLowerCase().includes(q)).map((c) =>
    `<div class="tile${at.has(c.id) ? " sel" : ""}" data-src="${esc(c.id)}" title="${esc(c.file)}&#10;${esc(c.topic)}">
      <div class="thumb"><img loading="lazy" src="/thumb/${esc(c.id)}.jpg" alt="" onerror="this.style.visibility='hidden'">
        ${at.has(c.id) ? `<span class="no">${at.get(c.id)}</span>` : ""}<span class="len">${mmss(c.usable)}</span></div>
      <div class="cap"><span>${esc(c.file)}</span></div>
      <div class="tags"><button class="btn sm ghost" data-view="${esc(c.id)}" title="Mở clip này để xem">Xem</button>
        ${c.used.length ? `<span class="tag" title="Đã dùng trong: ${esc(c.used.join(", "))}">Đã dùng ${c.used.length}</span>` : ""}</div></div>`).join("");
}

async function startRender(overwrite, unevenOk) {
  const r = await act(() => api("plan_render", { name: rvName, overwrite: !!overwrite, uneven_ok: !!unevenOk }));
  if (!r) return;
  if (r.uneven) {
    const yes = await askConfirm("Số lần lặp của các nguồn chưa đều", unevenText(r.balance) +
      "\n\nQuy tắc của video là các nguồn không lệch nhau quá 1 lần. Vẫn dựng như thế này?",
      "Vẫn dựng", "Quay lại sửa");
    if (yes) startRender(overwrite, true);
    return;
  }
  if (r.exists) {
    const yes = await askConfirm("Video này đã dựng xong", `“${rvName}” đã dựng xong và ĐẠT kiểm tra. ` +
      "Dựng lại sẽ ghi đè file cũ.", "Dựng lại, ghi đè", "Giữ bản cũ");
    if (yes) startRender(true, unevenOk);
    return;
  }
  if (r.queued) toast(`Đã thêm “${rvName}” vào hàng chờ dựng, vị trí ${r.position}.`);
  showView("make");
}

// ---------------------------------------------------------------- wiring

function wireReview() {
  wireIntroReview();
  wireLightingReview();
  const grid = $("#rv-grid");
  grid.onclick = (e) => {
    const t = e.target.closest(".tile");
    if (t) pickTile(Number(t.dataset.i), e);
  };
  grid.ondblclick = (e) => {
    const t = e.target.closest(".tile");
    if (t) act(() => api("plan_open_clip", { name: rvName, index: Number(t.dataset.i) }));
  };
  grid.ondragstart = (e) => {
    const t = e.target.closest(".tile");
    if (!t || rvJobRunning) { e.preventDefault(); return; }
    const i = Number(t.dataset.i);
    if (!sel.has(i)) { sel.clear(); sel.add(i); anchor = i; renderToolbar(); }
    dragKind = "clips";
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", "clips");
  };
  grid.ondragover = (e) => {
    const t = e.target.closest(".tile");
    if (dragKind !== "clips" || !t) return;
    e.preventDefault();
    const box = t.getBoundingClientRect();
    const after = e.clientX > box.left + box.width / 2;
    clearDropMarks();
    t.classList.add(after ? "drop-after" : "drop-before");
  };
  grid.ondrop = (e) => {
    const t = e.target.closest(".tile");
    if (dragKind !== "clips" || !t) return;
    e.preventDefault();
    const box = t.getBoundingClientRect();
    const to = Number(t.dataset.i) + (e.clientX > box.left + box.width / 2 ? 1 : 0);
    clearDropMarks();
    edit("move", { indices: [...sel], to });
  };
  grid.ondragend = () => { dragKind = ""; clearDropMarks(); };

  $("#rv-move").onclick = () => {
    const pos = Number($("#rv-pos").value);
    if (!Number.isInteger(pos) || pos < 1) { toast("Hãy gõ vị trí là một số từ 1 trở lên.", "fail"); return; }
    edit("move", { indices: [...sel], to: moveTarget(pos) });
  };
  $("#rv-pos").onkeydown = (e) => { if (e.key === "Enter") $("#rv-move").click(); };
  $("#rv-first").onclick = () => edit("move", { indices: [...sel], to: 0 });
  $("#rv-last").onclick = () => edit("move", { indices: [...sel], to: rv.items.length });
  $("#rv-clear").onclick = () => { sel.clear(); renderToolbar(); };
  $("#rv-open").onclick = () => act(() => api("plan_open_clip", { name: rvName, index: [...sel][0] }));
  $("#rv-swap").onclick = openCandidates;
  $("#rv-shuffle").onclick = async () => {
    if (sel.size >= 2) { edit("shuffle", { indices: [...sel] }); return; }
    const yes = await askConfirm("Xáo lại thứ tự", "Xáo lại thứ tự clip trong từng lượt trộn? " +
      (hasBeauty() && rv.beauty_count ? "Phần đẹp giữ nguyên. " : "") + "Bạn có thể hoàn tác sau đó.", "Xáo lại");
    if (yes) edit("shuffle", { indices: [] });
  };
  $("#rv-undo").onclick = () => edit("undo");
  $("#rv-export").onclick = async () => {
    const r = await act(() => api("plan_export_xml", { name: rvName }));
    if (r) toast("Đã xuất file XML: " + r.path + "\nTrong Premiere: File › Import, chọn file này.");
  };
  $("#rv-import").onclick = async () => {
    const pick = await act(() => api("pick", { kind: "xml", initial: lastXmlPath }));
    if (!pick || !pick.path) return;
    lastXmlPath = pick.path;
    let r;
    try {
      r = await api("plan_import", { name: rvName, path: pick.path });
    } catch (e) {
      await askConfirm("Chưa dựng được từ file này", e.message, "Đã hiểu", "Đóng");
      return;
    }
    applyView(r.view, []);
    const notes = r.notes.length ? "\n\nLưu ý:\n" + r.notes.map((n) => "• " + n).join("\n") : "";
    await askConfirm("Đã nhập timeline từ Premiere", `Tool đọc được ${r.summary}, video dài ` +
      `${clock(r.view.total_s)}. Kiểm tra lại bên dưới rồi bấm Dựng video. Bấm Hoàn tác nếu ` +
      "muốn quay về timeline trước đó." + notes, "Xem timeline", "Đóng");
  };
  $("#rv-export-beauty").onclick = async () => {
    if (!hasBeauty() || !rv.beauty_count) return;
    const r = await act(() => api("plan_export_beauty", { name: rvName }));
    if (r) toast("Đã xuất phần đẹp: " + r.path + "\nTrong Premiere: File › Import, chọn file này.");
  };
  $("#rv-import-beauty").onclick = async () => {
    if (!hasBeauty()) return;
    const pick = await act(() => api("pick", { kind: "xml", initial: lastXmlPath }));
    if (!pick || !pick.path) return;
    lastXmlPath = pick.path;
    let r;
    try {
      r = await api("plan_import_beauty", { name: rvName, path: pick.path });
    } catch (e) {
      await askConfirm("Chưa dựng được phần đẹp từ file này", e.message, "Đã hiểu", "Đóng");
      return;
    }
    applyView(r.view, []);
    const notes = r.notes.length ? "\n\nLưu ý:\n" + r.notes.map((n) => "• " + n).join("\n") : "";
    await askConfirm("Đã nhập phần đẹp từ Premiere", `${r.summary}; video dài ` +
      `${clock(r.view.total_s)}. Các lượt trộn phía sau đã được lập lại. Bấm Hoàn tác nếu ` +
      "muốn quay về timeline trước đó." + notes, "Xem timeline", "Đóng");
  };
  $("#rv-render").onclick = () => startRender(false);
  $("#rv-back").onclick = () => showView("make");

  $("#rv-pick").onclick = openSources;
  $("#src-search").oninput = renderSources;
  $("#src-cancel").onclick = () => $("#src").classList.remove("show");
  $("#src-none").onclick = () => { srcPicked = []; renderSources(); };
  $("#src-grid").onclick = (e) => {
    const see = e.target.closest("[data-view]");
    if (see) { act(() => api("plan_open_clip", { name: rvName, clip: see.dataset.view })); return; }
    const t = e.target.closest(".tile[data-src]");
    if (!t) return;
    const id = t.dataset.src;
    const k = srcPicked.indexOf(id);
    if (k >= 0) srcPicked.splice(k, 1); else srcPicked.push(id);
    const top = $("#src-grid").scrollTop;
    renderSources();
    $("#src-grid").scrollTop = top;
  };
  $("#src-apply").onclick = async () => {
    if (!hasBeauty()) return;
    if (rv.beauty_source === "premiere") {
      const yes = await askConfirm("Thay phần đã dựng trong Premiere?", rv.beauty_count
        ? "Phần đẹp của video này được dựng trong Premiere. Áp dụng sẽ thay nó bằng các nguồn đã tích: " +
          "mỗi nguồn một lần, đủ độ dài, không giữ các chỗ cắt làm trong Premiere."
        : "Timeline này được nhập nguyên từ Premiere. Áp dụng sẽ thay cả timeline bằng cách xếp của tool.",
        "Thay", "Giữ nguyên");
      if (!yes) return;
    }
    $("#src").classList.remove("show");
    const r = await edit("beauty", { clips: srcPicked });
    if (r) toast(srcPicked.length ? `Đã đặt ${srcPicked.length} nguồn mở đầu và lập lại các lượt trộn. Bấm Hoàn tác nếu không ưng.`
      : "App đã tự chọn lại phần mở đầu.");
  };

  $("#cand-close").onclick = () => $("#cand").classList.remove("show");
  $("#cand-grid").onclick = async (e) => {
    const t = e.target.closest(".tile[data-clip]");
    if (!t) return;
    $("#cand").classList.remove("show");
    await edit("replace", { index: candIndex, clip: t.dataset.clip });
  };

  const tracks = $("#rv-tracks");
  tracks.onclick = async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.up) edit("m_move", { i: Number(b.dataset.up), to: Number(b.dataset.up) - 1 });
    else if (b.dataset.down) edit("m_move", { i: Number(b.dataset.down), to: Number(b.dataset.down) + 2 });
    else if (b.dataset.drop) edit("m_remove", { i: Number(b.dataset.drop) });
    else if (b.dataset.listen) {
      b.disabled = true;
      const r = await act(() => api("plan_join_preview", { name: rvName, i: Number(b.dataset.listen) }));
      b.disabled = false;
      if (!r) return;
      const audio = $("#rv-audio");
      $("#rv-player").style.display = "";
      $("#rv-playing").textContent = `${r.from}  →  ${r.to} (bài sau vào ở giây ${secs(r.at)})`;
      audio.src = r.url + "?t=" + Date.now();
      audio.play().catch(() => {});
    }
  };
  tracks.onchange = (e) => {
    const input = e.target.closest("input[data-f]");
    if (!input) return;
    const row = input.closest("tr[data-j]");
    edit("m_join", { i: Number(row.dataset.j), [input.dataset.f]: input.value });
  };
  tracks.ondragstart = (e) => {
    const tr = e.target.closest("tr.track");
    if (!tr || rvJobRunning || e.target.closest("input")) { e.preventDefault(); return; }
    dragKind = "track";
    dragTrack = Number(tr.dataset.t);
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", "track");
  };
  tracks.ondragover = (e) => {
    const tr = e.target.closest("tr.track");
    if (dragKind !== "track" || !tr) return;
    e.preventDefault();
    clearDropMarks();
    tr.classList.add("drop-row");
  };
  tracks.ondrop = (e) => {
    const tr = e.target.closest("tr.track");
    if (dragKind !== "track" || !tr) return;
    e.preventDefault();
    clearDropMarks();
    const to = Number(tr.dataset.t);
    if (to !== dragTrack) edit("m_move", { i: dragTrack, to: to > dragTrack ? to + 1 : to });
  };
  tracks.ondragend = () => { dragKind = ""; clearDropMarks(); };
  $("#rv-add").onclick = () => edit("m_add", { pool: Number($("#rv-pool").value) });
}

// called by the page on every state poll
function reviewOnState(s) {
  const busy = (s.render.running && s.rendering === rvName) || (s.job.running && s.last_name === rvName);
  const other = s.render.running && s.rendering !== rvName;
  const queued = s.queue.some((q) => q.name === rvName);
  if (busy === rvJobRunning && other === rvRenderRunning && queued === rvQueued) return;
  rvJobRunning = busy;
  rvRenderRunning = other;
  rvQueued = queued;
  if (rv) renderToolbar();
}
