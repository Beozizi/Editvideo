// A single transparent drawing surface represents both the preview and the render layer.
// The preview gradient and its empty-state hint are CSS only.
"use strict";

const introPositions = {
  "top-left": "Trên trái", "top-center": "Trên giữa", "top-right": "Trên phải",
  "middle-left": "Giữa trái", "middle-center": "Chính giữa", "middle-right": "Giữa phải",
  "bottom-left": "Dưới trái", "bottom-center": "Dưới giữa", "bottom-right": "Dưới phải",
};
const introName = (path) => (path || "").split(/[\\/]/).pop();
const introTitle = (v) => v.uppercase ? v.text.toLocaleUpperCase("vi-VN") : v.text;
const introDefaultFont = "Segoe UI";
let introFonts = null;
let introFontId = 0;

// A screen is a flat, dominant background. A green shape inside a logo or
// an existing transparent cutout must not be mistaken for one.
function introScreenColor(data, w, h, mode) {
  if (mode === "off") return null;
  const border = [], all = [];
  let edges = 0;
  for (let y = 0, i = 0; y < h; y++) {
    for (let x = 0; x < w; x++, i += 4) {
      const edge = !x || !y || x === w - 1 || y === h - 1;
      if (edge) edges++;
      // The key mode also applies to a video behind the logo. Never key
      // through an existing transparent cutout when forcing video removal.
      if (data[i + 3] < 245) return null;
      const r = data[i], g = data[i + 1], b = data[i + 2];
      if (g < 60 || g - Math.max(r, b) < Math.max(32, g * .2)) continue;
      const rgb = [r, g, b];
      all.push(rgb);
      if (edge) border.push(rgb);
    }
  }
  if (!all.length) return null;
  const samples = border.length >= edges * .65 ? border : all;
  const key = [0, 1, 2].map(c =>
    samples.map(rgb => rgb[c]).sort((a, b) => a - b)[Math.floor(samples.length / 2)]);
  if (mode === "auto") {
    const near = rgb => rgb.every((v, c) => Math.abs(v - key[c]) <= 14);
    const flat = all.filter(near).length;
    if (border.filter(near).length < edges * .8 || flat < w * h * .45 || flat === w * h) return null;
  }
  return key;
}

// Recover foreground alpha before scaling the title. Unmixing the sampled
// green removes the green fringe on anti-aliased white letters and dark edges.
function introRemoveGreen(data, key) {
  const [kr, kg, kb] = key;
  for (let i = 0; i < data.length; i += 4) {
    const r = data[i], g = data[i + 1], b = data[i + 2];
    if (!data[i + 3] || g <= r || g <= b) continue;
    const rg = (g - r) / (kg - kr), bg = (g - b) / (kg - kb);
    const distance = Math.max(Math.abs(r - kr), Math.abs(g - kg), Math.abs(b - kb));
    if (distance <= 5) {
      data[i + 3] = 0;
      continue;
    }
    if (Math.abs(rg - bg) > .16) continue;
    // Bound the amount removed so saturated, differently coloured pixels
    // cannot be treated as a mixture with an impossible foreground colour.
    const screen = Math.min((rg + bg) * .5, (r + 2) / (kr + 2), (g + 2) / (kg + 2),
      (b + 2) / (kb + 2), (257 - r) / (257 - kr), (257 - g) / (257 - kg),
      (257 - b) / (257 - kb));
    const alpha = 1 - screen;
    if (alpha < .03) {
      data[i + 3] = 0;
      continue;
    }
    data[i] = (r - screen * kr) / alpha;
    data[i + 1] = (g - screen * kg) / alpha;
    data[i + 2] = (b - screen * kb) / alpha;
    data[i + 3] *= alpha;
  }
}

function introPngLayer(file, mode) {
  const image = file.asset;
  if (!image || mode === "off") return image;
  if (file.prepared?.mode === mode && file.prepared.image === image) return file.prepared.layer;
  const canvas = document.createElement("canvas");
  canvas.width = 64;
  canvas.height = 36;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(image, 0, 0, 64, 36);
  const key = introScreenColor(ctx.getImageData(0, 0, 64, 36).data, 64, 36, mode);
  let layer = image;
  if (key) {
    const scale = Math.min(1, 3840 / image.naturalWidth, 2160 / image.naturalHeight);
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height);
    introRemoveGreen(pixels.data, key);
    ctx.putImageData(pixels, 0, 0);
    layer = canvas;
  }
  // Sliders redraw the cached layer, never the source PNG.
  file.prepared = { image, mode, layer };
  return layer;
}

class IntroEditor {
  constructor(root, prefix) {
    this.root = root;
    this.el = (key) => $("#" + prefix + "-" + key, root);
    const file = (kind, label) => `
      <div class="intro-file" data-asset="${kind}">
        <button type="button" class="btn sm" id="${prefix}-pick-${kind}">${label}…</button>
        <span id="${prefix}-${kind}-name"></span>
        <button type="button" class="btn sm ghost" id="${prefix}-remove-${kind}"
          aria-label="Bỏ ${label.toLowerCase()}" hidden>Bỏ</button>
      </div>`;
    root.innerHTML = `
      <div class="intro-head">
        <label for="${prefix}-enabled">Chữ và logo intro</label>
        <button type="button" class="intro-expand" id="${prefix}-expand" aria-controls="${prefix}-panel" hidden></button>
        <div class="switch">
          <input type="checkbox" id="${prefix}-enabled" role="switch"><span aria-hidden="true"></span>
        </div>
      </div>
      <div class="intro-panel" id="${prefix}-panel" hidden>
        <div class="intro-preview">
          <canvas id="${prefix}-canvas" width="16" height="9" aria-label="Vị trí chữ hoặc logo trên nền minh họa"></canvas>
          <span id="${prefix}-empty">Nhập chữ hoặc chọn logo PNG</span>
        </div>
        <div class="intro-caption"><span>Nền xanh dương chỉ để xem trước</span><span id="${prefix}-fit">Lớp phủ 4K</span></div>
        <fieldset id="${prefix}-typography">
          <label for="${prefix}-text">Chữ intro · Nền trong suốt</label>
          <input class="input" id="${prefix}-text" maxlength="240" placeholder="Ví dụ: canada" autocomplete="off">
          <div class="intro-type">
            <label><input type="checkbox" id="${prefix}-uppercase"> Viết hoa</label>
            <label><input type="checkbox" id="${prefix}-bold"> <strong>In đậm</strong></label>
            <label><input type="checkbox" id="${prefix}-italic"> <em>In nghiêng</em></label>
          </div>
          <label for="${prefix}-font">Phông chữ</label>
          <select class="input" id="${prefix}-font"></select>
          ${file("font", "Chọn phông")}
        </fieldset>
        <div id="${prefix}-png-note" class="intro-hint" hidden>Logo PNG thay cho chữ. Bỏ logo để hiện lại chữ.</div>
        <div class="intro-layout">
          <div class="intro-positions" role="group" aria-label="Vị trí chữ hoặc logo">
            ${Object.entries(introPositions).map(([key, label]) =>
              `<button type="button" data-position="${key}" aria-label="${label}" title="${label}"></button>`).join("")}
          </div>
          <div>
            <div class="intro-line"><label for="${prefix}-position">Vị trí</label>
              <select class="input" id="${prefix}-position">${Object.entries(introPositions).map(([key,label]) =>
                `<option value="${key}">${label}</option>`).join("")}</select>
            </div>
            <div class="intro-line"><label for="${prefix}-size">Cỡ</label>
              <input id="${prefix}-size" type="range" min="20" max="500" step="1">
              <output for="${prefix}-size" id="${prefix}-size-value"></output>
            </div>
            <div class="intro-line intro-type">
              <label><input type="checkbox" id="${prefix}-shadow"> <span id="${prefix}-shadow-label">Đổ bóng chữ</span></label>
            </div>
          </div>
        </div>
        <div class="intro-line"><label for="${prefix}-duration">Thời lượng intro</label>
          <input class="input mini" id="${prefix}-duration" type="number" min="1" max="30" step="0.1">
          <span>giây (1–30)</span>
        </div>
        <div class="intro-files">
          ${file("png", "Logo PNG")}
          ${file("video", "Video intro")}
        </div>
        <div class="intro-key" id="${prefix}-key-options" hidden>
          <div class="intro-line">
            <label for="${prefix}-key-mode">Nền intro</label>
            <select class="input" id="${prefix}-key-mode" aria-describedby="${prefix}-key-info">
              <option value="auto">Tự nhận diện</option>
              <option value="green">Xóa nền xanh lá</option>
              <option value="off">Giữ nền gốc</option>
            </select>
          </div>
          <div class="intro-hint" id="${prefix}-key-info" role="status"></div>
        </div>
        <div class="intro-hint">Chữ hiện trên cảnh mở đầu. Tool tắt tiếng video intro và giữ nhạc nền của timeline.</div>
        <div class="intro-status" id="${prefix}-status" role="status"></div>
        <div class="intro-problem" id="${prefix}-problem" role="alert"></div>
      </div>`;
    this.positions = $$("button[data-position]", root);
    this.el("enabled").onchange = () => {
      this.expand(this.active());
      this.refresh();
      if (this.active()) this.loadFonts();
    };
    this.el("expand").onclick = () => this.expand(this.el("panel").hidden);
    for (const b of this.positions) {
      b.onclick = () => {
        this.el("position").value = b.dataset.position;
        this.refresh();
      };
    }
    for (const key of ["text", "font", "uppercase", "bold", "italic", "duration", "size", "position",
                       "shadow", "key-mode"]) {
      this.el(key).oninput = () => this.refresh();
    }
    this.kinds = ["font", "png", "video"];
    this.files = {};
    for (const kind of this.kinds) {
      this.el("pick-" + kind).onclick = () => this.loadFile(kind);
      this.el("remove-" + kind).onclick = () => {
        this.clearFile(kind);
        this.refresh();
      };
    }
    this.reset(null);
  }

  active() { return !this.root.hidden && this.el("enabled").checked; }

  setVisible(visible) {
    this.root.hidden = !visible;
    this.refresh();
  }

  expand(open) {
    this.el("panel").hidden = !open;
    this.el("expand").setAttribute("aria-expanded", String(open));
    this.el("expand").textContent = open ? "Thu gọn" : "Chỉnh sửa";
  }

  reset(saved) {
    const v = saved || {};
    this.generation = (this.generation || 0) + 1;
    this.fontWarning = "";
    for (const kind of this.kinds) this.clearFile(kind);
    this.el("enabled").checked = !!saved;
    this.el("text").value = v.text || "";
    this.el("uppercase").checked = v.uppercase ?? true;
    this.el("bold").checked = v.bold ?? true;
    this.el("italic").checked = !!v.italic;
    this.el("shadow").checked = v.shadow ?? true;
    this.el("key-mode").value = ["green", "off"].includes(v.key_mode) ? v.key_mode : "auto";
    this.el("size").value = v.size ?? 100;
    this.el("duration").value = v.duration ?? 5;
    this.el("position").value = Object.hasOwn(introPositions, v.position) ? v.position : "top-left";
    this.setFonts([introDefaultFont, "Arial", "Georgia", v.font], v.font || introDefaultFont);
    this.expand(this.active());
    if (this.active()) {
      this.loadFonts();
      for (const kind of this.kinds) {
        const path = kind === "font" ? v.font_path : v[kind];
        if (path) this.loadFile(kind, path);
      }
    } else {
      // Release the 4K buffer when closing a review dialog or clearing an old project.
      this.el("canvas").width = 16;
      this.el("canvas").height = 9;
    }
    this.refresh();
  }

  setFonts(fonts, selected) {
    const options = [...new Set(fonts.filter(Boolean))].map((f) => new Option(f, f));
    this.el("font").replaceChildren(...options);
    this.el("font").value = selected;
  }

  async loadFonts() {
    const gen = this.generation;
    introFonts ||= api("intro_fonts", {});
    try {
      const { fonts } = await introFonts;
      if (gen !== this.generation) return;
      const selected = this.el("font").value;
      const choices = [introDefaultFont, ...fonts];
      this.fontWarning = choices.includes(selected) || this.files.font.path
        ? "" : "Không có phông đã lưu trên máy này. Đang dùng Segoe UI.";
      this.setFonts(choices, choices.includes(selected) ? selected : introDefaultFont);
    } catch {
      introFonts = null;
      if (gen !== this.generation) return;
      this.fontWarning = "Chưa đọc được danh sách phông trên máy. Bạn có thể chọn tệp TTF hoặc OTF.";
    }
    this.refresh();
  }

  clearFile(kind) {
    if (kind === "font" && this.files.font?.asset) document.fonts.delete(this.files.font.asset);
    this.files[kind] = { path: "", asset: null, pending: false, error: "" };
  }

  async loadFile(kind, path) {
    // A late response to a replaced file or a closed project must not change the next one.
    const previous = this.files[kind];
    if (previous.pending) return;
    const file = this.files[kind] = { ...previous, path: path || previous.path, pending: true };
    this.refresh();
    try {
      const result = await api("intro_file", path ? { kind, path } : { kind });
      if (this.files[kind] !== file) return;
      if (!result.path) {
        if (path) throw new Error("Không tìm thấy tệp đã lưu.");
        return;
      }
      let asset = null;
      if (kind === "png") {
        asset = new Image();
        asset.src = result.url;
        await asset.decode();
      } else if (kind === "font") {
        const family = "HMIntro" + (++introFontId);
        asset = new FontFace(family, "url(" + JSON.stringify(result.url) + ")");
        await asset.load();
      }
      if (this.files[kind] !== file) return;
      if (kind === "font") {
        if (file.asset) document.fonts.delete(file.asset);
        document.fonts.add(asset);
        this.fontWarning = "";
      }
      Object.assign(file, { path: result.path, asset, error: "", prepared: null });
    } catch (e) {
      if (this.files[kind] !== file) return;
      if (kind === "font") {
        this.clearFile(kind);
        this.el("font").value = introDefaultFont;
        this.fontWarning = "Không tải được phông tùy chỉnh. Đang dùng Segoe UI. " + e.message;
      } else {
        file.error = (kind === "png" ? "Không tải được logo PNG. " : "Không mở được video intro. ") +
          e.message + " Chọn lại hoặc bấm Bỏ.";
      }
    } finally {
      file.pending = false;
      this.refresh();
    }
  }

  settings() {
    const field = (name) => this.el(name);
    return {
      text: field("text").value.trim().normalize("NFC"),
      font: field("font").value || introDefaultFont,
      font_path: this.files.font.path, png: this.files.png.path, video: this.files.video.path,
      uppercase: field("uppercase").checked, bold: field("bold").checked, italic: field("italic").checked,
      shadow: field("shadow").checked, key_mode: field("key-mode").value,
      size: Number(field("size").value), duration: Number(field("duration").value),
      position: field("position").value,
    };
  }

  refresh() {
    this.el("expand").hidden = !this.active();
    if (!this.active()) return;
    const v = this.settings();
    for (const kind of this.kinds) {
      const file = this.files[kind];
      const name = this.el(kind + "-name");
      name.textContent = file.pending ? "Đang mở…" : introName(file.path) ||
        (kind === "font" ? "TTF hoặc OTF" : "Không bắt buộc");
      name.title = file.path;
      this.el("pick-" + kind).disabled = file.pending;
      this.el("remove-" + kind).hidden = !file.path && !file.error && !file.pending;
    }
    this.el("typography").hidden = !!v.png;
    this.el("png-note").hidden = !v.png;
    this.el("shadow-label").textContent = v.png ? "Đổ bóng logo" : "Đổ bóng chữ";
    this.el("key-options").hidden = !v.video && !v.png;
    this.el("font").disabled = !!v.font_path || this.files.font.pending;
    this.el("size-value").textContent = v.size + " %";
    for (const b of this.positions) b.setAttribute("aria-pressed", String(b.dataset.position === v.position));
    this.el("status").textContent = v.png ? "" : this.fontWarning;
    this.el("problem").textContent = this.files.png.error || this.files.video.error || "";
    try {
      this.draw(v);
    } catch {
      this.el("problem").textContent = "Không thể xem trước lớp intro. Thử ảnh PNG nhỏ hơn hoặc chọn Giữ nền gốc.";
    }
  }

  draw(v) {
    const canvas = this.el("canvas");
    const width = 3840, height = 2160;
    if (canvas.width !== width) {
      canvas.width = width;
      canvas.height = height;
    }
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, width, height);
    const logo = this.files.png.asset;
    const layer = introPngLayer(this.files.png, v.key_mode);
    const hint = [];
    if (logo) hint.push(layer === logo ? "PNG giữ nguyên nền." : "Đã xóa nền xanh lá của PNG.");
    if (v.video) {
      if (v.key_mode === "auto") hint.push("Khi dựng, tool tự xóa nền xanh lá đồng nhất để hiện footage phía sau.");
      else if (v.key_mode === "green") hint.push("Khi dựng, vùng xanh lá của video intro sẽ hiện footage phía sau.");
      else hint.push("Video intro sẽ che cảnh mở đầu trong thời gian phát.");
    }
    this.el("key-info").textContent = hint.join(" ");
    const visible = v.png ? !!logo : !!v.text;
    this.el("empty").hidden = visible;
    this.el("empty").textContent = v.video ? "Video intro được ghép khi dựng" : "Nhập chữ hoặc chọn logo PNG";
    this.el("fit").textContent = "Lớp phủ 4K";
    if (!visible) return;

    const padX = width * 0.05, padY = height * 0.07;
    const px = height * 0.08 * v.size / 100;
    const text = introTitle(v);
    ctx.save();
    let w, h, metrics;
    if (logo) {
      h = px;
      w = h * logo.naturalWidth / logo.naturalHeight;
    } else {
      const family = this.files.font.asset?.family || v.font;
      ctx.font = `${v.italic ? "italic " : ""}${v.bold ? 700 : 400} ${px}px ${JSON.stringify(family)}, "Segoe UI", sans-serif`;
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
      metrics = ctx.measureText(text);
      // Actual ink bounds include italic overhangs and Vietnamese diacritics.
      w = metrics.actualBoundingBoxLeft + metrics.actualBoundingBoxRight || metrics.width;
      h = metrics.actualBoundingBoxAscent + metrics.actualBoundingBoxDescent || px;
    }
    const scale = Math.min(1, (width - 2 * padX) / w, (height - 2 * padY) / h);
    if (scale < 1) this.el("fit").textContent = "Đã thu nhỏ để vừa khung";
    const [row, col] = v.position.split("-");
    const x = col === "left" ? padX : col === "right" ? width - padX - w * scale : (width - w * scale) / 2;
    const y = row === "top" ? padY : row === "bottom" ? height - padY - h * scale : (height - h * scale) / 2;
    ctx.translate(x, y);
    ctx.scale(scale, scale);
    if (v.shadow) {
      const size = Math.max(48, px * scale);
      ctx.shadowColor = "rgba(5, 14, 26, 0.74)";
      ctx.shadowBlur = Math.max(6, size * .028);
      ctx.shadowOffsetX = size * .052;
      ctx.shadowOffsetY = size * .019;
    }
    if (logo) {
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(layer, 0, 0, w, h);
    } else {
      ctx.fillStyle = "#fff";
      ctx.fillText(text, metrics.actualBoundingBoxLeft, metrics.actualBoundingBoxAscent);
    }
    ctx.restore();
  }

  payload() {
    if (!this.active()) return { intro: null };
    const v = this.settings();
    const fail = (message) => {
      this.expand(true);
      this.el("problem").textContent = message;
      this.el("problem").scrollIntoView({ block: "nearest" });
      return null;
    };
    if (this.kinds.some((k) => this.files[k].pending))
      return fail("Đang tải tệp intro. Vui lòng chờ rồi thử lại.");
    const error = this.files.png.error || this.files.video.error;
    if (error) return fail(error);
    if (!v.text && !v.png && !v.video) return fail("Nhập chữ, chọn logo PNG hoặc chọn video nền. Nếu không cần intro, hãy tắt công tắc.");
    if (!Number.isFinite(v.duration) || v.duration < 1 || v.duration > 30)
      return fail("Chọn thời lượng intro từ 1 đến 30 giây.");
    const data = { intro: v };
    if (v.png || v.text) {
      try {
        this.draw(v);
        data.intro_image = this.el("canvas").toDataURL("image/png");
        if (!data.intro_image.startsWith("data:image/png;base64,")) throw new Error();
      } catch {
        return fail("Không tạo được lớp phủ 4K. Hãy chọn lại ảnh hoặc phông chữ rồi thử lại.");
      }
    }
    return data;
  }
}
