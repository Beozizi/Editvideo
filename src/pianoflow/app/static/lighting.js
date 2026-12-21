"use strict";

const lightModes = {
  off: "Giữ nguyên",
  ai: "AI theo từng clip",
  auto: "Tự nâng clip tối",
  manual: "Chỉnh thủ công",
};

function lightingAmount(mode, strength) {
  return mode === "manual" ? (strength > 0 ? "+" : "") + strength : strength + "%";
}

function lightingSummary(setting) {
  return !setting || setting.mode === "off" ? lightModes.off :
    lightModes[setting.mode] + " · " + lightingAmount(setting.mode, setting.strength);
}

function lightingDetail(view) {
  const setting = view.lighting;
  if (setting?.mode !== "ai") return "Chọn clip ở mục Thứ tự hình rồi bấm Chỉnh ánh sáng để xem thử trước và sau.";
  if (!setting.strength) return "Cường độ AI bằng 0%. Tất cả clip giữ nguyên ánh sáng.";
  const skip = new Set(setting.skip);
  const sources = new Map();
  let up = 0, down = 0, same = 0, pending = 0;
  for (const {id, ai_gamma} of view.items) {
    if (!sources.has(id) || ai_gamma > 0) sources.set(id, ai_gamma);
  }
  for (const [id, base] of sources) {
    if (skip.has(id) || base === 1) same++;
    else if (!Number.isFinite(base) || base <= 0) pending++;
    else if (base > 1) up++;
    else down++;
  }
  return [num(sources.size) + " clip nguồn", num(up) + " tăng sáng", num(down) + " giảm sáng",
    num(same) + " giữ nguyên", pending ? num(pending) + " chờ phân tích" : ""].filter(Boolean).join(" · ");
}

// The same controls are used by the planning form and the review dialog.
class LightingEditor {
  constructor(root, onChange) {
    const id = root.id;
    root.innerHTML = `
      <label for="${id}-mode">Ánh sáng footage</label>
      <select id="${id}-mode" class="input" aria-describedby="${id}-hint">
        ${Object.entries(lightModes).map(([key, label]) => `<option value="${key}">${label}</option>`).join("")}
      </select>
      <div class="lighting-level" hidden>
        <label for="${id}-strength">Mức chỉnh</label>
        <input type="range" min="0" max="100" step="1" id="${id}-strength" aria-describedby="${id}-hint">
        <output for="${id}-strength"></output>
      </div>
      <span class="hint" id="${id}-hint"></span>`;
    this.mode = $("select", root);
    this.level = $(".lighting-level", root);
    this.levelLabel = $(".lighting-level label", root);
    this.range = $("input", root);
    this.amount = $("output", root);
    this.hint = $(".hint", root);
    this.mode.onchange = () => {
      this.refresh();
      if (onChange) onChange();
    };
    this.range.oninput = () => {
      const mode = this.mode.value;
      this.strengths[mode] = Number(this.range.value);
      this.amount.value = lightingAmount(mode, this.strengths[mode]);
      if (onChange) onChange();
    };
    this.reset(null);
  }

  reset(setting) {
    this.strengths = {ai: 70, auto: 60, manual: 30};
    const mode = setting?.mode;
    this.mode.value = Object.hasOwn(this.strengths, mode) ? mode : "off";
    if (this.mode.value !== "off" && Number.isFinite(setting.strength)) {
      this.strengths[mode] = Math.round(setting.strength);
    }
    this.refresh();
  }

  refresh() {
    const mode = this.mode.value;
    this.level.hidden = mode === "off";
    this.levelLabel.textContent = mode === "ai" ? "Cường độ AI" : "Mức chỉnh";
    this.hint.textContent = {
      off: "Không chỉnh độ sáng của footage.",
      ai: "AI phân tích nhiều khung hình trên máy rồi chọn mức tăng, giảm hoặc giữ nguyên độ sáng cho từng clip. Kéo đến 100% để áp dụng toàn bộ đề xuất.",
      auto: "Chỉ nâng các clip được nhận diện là tối. Clip đủ sáng hoặc không đo được sẽ được giữ nguyên.",
      manual: "Áp dụng cùng một mức cho tất cả clip. Kéo sang trái để làm tối, sang phải để tăng sáng. Mức 0 giữ nguyên.",
    }[mode];
    if (mode === "off") return;
    this.range.min = mode === "manual" ? -100 : 0;
    this.range.value = this.strengths[mode];
    this.amount.value = lightingAmount(mode, Number(this.range.value));
  }

  payload() {
    const mode = this.mode.value;
    return mode === "off" ? null : {mode, strength: Number(this.range.value)};
  }
}

// Match the render curve on a thumbnail. The auto decision comes from the
// clip analysis, never from the particular frame chosen as its thumbnail.
function lightingGamma(setting, luma, base) {
  if (!setting) return 1;
  if (setting.mode === "ai") return Number.isFinite(base) && base > 0 ? base ** (setting.strength / 100) : 1;
  if (setting.mode === "manual") return Math.pow(2, setting.strength / 200);
  if (setting.mode !== "auto" || !Number.isFinite(luma) || luma <= 0.01 || luma >= 0.45) return 1;
  return Math.pow(Math.min(1.45, Math.log(luma) / Math.log(0.45)), setting.strength / 100);
}

function applyLightingPreview(pixels, gamma) {
  if (gamma === 1) return;
  const curve = new Uint8ClampedArray(256);
  for (let i = 0; i < 256; i++) curve[i] = 255 * Math.pow(i / 255, 1 / gamma);
  for (let i = 0; i < pixels.length; i += 4) {
    pixels[i] = curve[pixels[i]];
    pixels[i + 1] = curve[pixels[i + 1]];
    pixels[i + 2] = curve[pixels[i + 2]];
  }
}

class LightingPreview {
  constructor() {
    this.before = $("#lighting-before").getContext("2d", {willReadFrequently: true});
    this.after = $("#lighting-after").getContext("2d");
    this.status = $("#lighting-status");
    this.editor = new LightingEditor($("#rv-lighting"), () => this.draw());
    this.select = $("#lighting-clip");
    this.aiRow = $("#lighting-ai");
    this.keep = $("#lighting-keep");
    this.keep.onchange = () => {
      const item = this.items[this.select.selectedIndex];
      if (!item || this.editor.mode.value !== "ai") return;
      if (this.keep.checked) this.skip.add(item.id);
      else this.skip.delete(item.id);
      this.draw();
    };
    this.pending = new WeakMap();
    this.select.onchange = () => this.load(this.select.selectedIndex);
    $("#lighting-prev").onclick = () => this.load(this.select.selectedIndex - 1);
    $("#lighting-next").onclick = () => this.load(this.select.selectedIndex + 1);
  }

  open(view, index) {
    this.view = view;
    this.items = view.items;
    this.skip = new Set(view.lighting?.mode === "ai" ? view.lighting.skip : []);
    this.failed = new Set();
    if (!this.pending.has(view)) this.pending.set(view, new Set());
    this.editor.reset(view.lighting);
    this.select.innerHTML = this.items.map((item, i) =>
      `<option>${i + 1} · ${esc(item.file)}</option>`).join("");
    // Prefer a selected clip, then one where auto adjustment will be visible.
    const example = this.items.findIndex(item => view.lighting?.mode === "ai"
      ? item.ai_gamma > 0 && item.ai_gamma !== 1 && !this.skip.has(item.id)
      : item.luma > 0.01 && item.luma < 0.45);
    this.load(this.items[index] ? index : Math.max(0, example));
  }

  close() {
    this.view = null;
    this.image = null;
    this.items = [];
    this.select.replaceChildren();
  }

  payload() {
    const setting = this.editor.payload();
    // Only an edit to this timeline can carry its source-specific exceptions.
    if (setting?.mode === "ai" && this.skip.size) setting.skip = [...this.skip];
    return setting;
  }

  load(index) {
    const item = this.items[index];
    if (!item) return;
    this.select.selectedIndex = index;
    $("#lighting-prev").disabled = index === 0;
    $("#lighting-next").disabled = index === this.items.length - 1;
    this.status.textContent = "Đang tải ảnh xem thử…";
    this.loaded = false;
    this.draw();
    for (const ctx of [this.before, this.after]) ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
    const image = this.image = new Image();
    image.onload = () => {
      if (image !== this.image) return; // A newer request won, or the dialog closed.
      for (const ctx of [this.before, this.after]) {
        ctx.canvas.width = image.naturalWidth;
        ctx.canvas.height = image.naturalHeight;
      }
      this.before.drawImage(image, 0, 0);
      this.loaded = true;
      this.draw();
    };
    image.onerror = () => {
      if (image === this.image) this.status.textContent = "Không tải được ảnh của clip này. Hãy chọn clip khác để xem thử.";
    };
    image.src = "/thumb/" + encodeURIComponent(item.id) + ".jpg";
  }

  async analyze(index, id) {
    const view = this.view;
    const pending = this.pending.get(view);
    if (pending.has(id) || this.failed.has(id)) return;
    pending.add(id);
    let base;
    try {
      const result = await api("plan_light", {name: view.name, index, clip_id: id});
      base = result.ai_gamma;
    } catch {
      // Preview failure must not block work on other clips or trigger a retry loop.
    } finally {
      pending.delete(id);
    }
    if (this.view !== view || view.items[index]?.id !== id) return;
    if (Number.isFinite(base) && base > 0) {
      for (const item of view.items) if (item.id === id) item.ai_gamma = base;
      $("#rv-lighting-detail").textContent = lightingDetail(view);
    } else this.failed.add(id);
    if (this.items[this.select.selectedIndex]?.id === id) this.draw();
  }

  draw() {
    const index = this.select.selectedIndex;
    const item = this.items[index];
    if (!item) return;
    const setting = this.editor.payload();
    const ai = setting?.mode === "ai";
    this.aiRow.hidden = !ai;
    this.keep.checked = this.skip.has(item.id);
    if (!this.loaded || !this.image) return;
    const {id, luma, ai_gamma} = item;
    const kept = ai && this.keep.checked;
    const gamma = kept ? 1 : lightingGamma(setting, luma, ai_gamma);
    const {width, height} = this.before.canvas;
    const frame = this.before.getImageData(0, 0, width, height);
    applyLightingPreview(frame.data, gamma);
    this.after.putImageData(frame, 0, 0);
    if (ai) {
      if (kept) this.status.textContent = "Đã chọn giữ ánh sáng gốc ở mọi lần dùng clip này.";
      else if (!setting.strength) this.status.textContent = "Cường độ AI bằng 0%. Clip này giữ nguyên độ sáng.";
      else if (!Number.isFinite(ai_gamma) || ai_gamma <= 0) {
        this.status.textContent = this.failed.has(id)
          ? "Chưa phân tích được clip này. Ảnh xem thử giữ nguyên. Ứng dụng sẽ thử lại khi dựng."
          : "AI đang phân tích các khung hình của clip này…";
        this.analyze(index, id);
      } else if (gamma === 1) this.status.textContent = "AI giữ nguyên độ sáng của clip này.";
      else {
        const sample = num(Math.round(1000 * 0.5 ** (1 / gamma)) / 10);
        this.status.textContent = (gamma > 1 ? "AI tăng sáng" : "AI giảm sáng") +
          " · Tông xám 50% → " + sample + "%";
      }
      return;
    }
    this.status.textContent = gamma > 1 ? "Clip này được tăng sáng." : gamma < 1 ? "Clip này được giảm sáng."
      : setting?.mode === "auto" && setting.strength && !Number.isFinite(luma)
        ? "Chưa có dữ liệu đo. Ảnh xem thử giữ nguyên, ứng dụng sẽ đo clip khi dựng."
      : "Clip này giữ nguyên độ sáng.";
  }
}
