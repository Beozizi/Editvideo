"""Freeze the exact 4K title layer chosen in the browser, alongside the timeline."""
from __future__ import annotations

import base64
import binascii
import hashlib
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib

import numpy as np

from .ffmpeg import FFmpeg, FFmpegError

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_PREFIX = "data:image/png;base64,"
MAX_LAYER = 34 * 1024 * 1024
VIDEOS = {".mp4", ".mov", ".m4v", ".mkv"}
POSITIONS = {f"{v}-{h}" for v in ("top", "middle", "bottom") for h in ("left", "center", "right")}
DISPLAY = ("text", "font", "font_path", "png", "video", "position", "size", "duration",
           "bold", "italic", "uppercase", "shadow", "key_mode")


def public(info: dict | None) -> dict | None:
    if not info:
        return None
    return {key: info[key] for key in DISPLAY if key in info}


def _number(value, minimum, maximum, label):
    if type(value) not in (float, int) or not minimum <= value <= maximum:
        raise ValueError(f"{label} phải từ {minimum} đến {maximum}.")
    return float(value)


def _controls(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Thông tin intro không hợp lệ.")
    info = {}
    for k in ("text", "font", "font_path", "png", "video", "position"):
        s = raw.get(k, "")
        if not isinstance(s, str) or "\x00" in s or len(s) > (240 if k == "text" else 2048):
            raise ValueError("Tên tệp hoặc nội dung intro không hợp lệ. Chữ intro tối đa 240 ký tự.")
        info[k] = s.strip()
    info["font"] = info["font"] or "Segoe UI"
    info["position"] = info["position"] or "top-left"
    if info["position"] not in POSITIONS:
        raise ValueError("Hãy chọn vị trí chữ hoặc logo.")
    for k, default in (("bold", True), ("italic", False), ("uppercase", True), ("shadow", True)):
        info[k] = raw.get(k, default)
        if type(info[k]) is not bool:
            raise ValueError("Kiểu chữ intro không hợp lệ.")
    info["duration"] = _number(raw.get("duration", 5), 1, 30, "Số giây intro")
    info["size"] = _number(raw.get("size", 100), 20, 500, "Cỡ chữ hoặc logo (%)")
    info["key_mode"] = raw.get("key_mode", "auto")
    if info["key_mode"] not in ("auto", "green", "off"):
        raise ValueError("Chế độ xóa phông intro không hợp lệ.")
    if not (info["text"] or info["png"] or info["video"]):
        raise ValueError("Hãy nhập chữ, chọn PNG, chọn video hoặc tắt intro.")
    if info["video"]:
        p = Path(info["video"])
        if not p.is_absolute() or p.suffix.lower() not in VIDEOS:
            raise ValueError("Hãy chọn video intro dạng MP4, MOV, M4V hoặc MKV.")
    return info


def _decode_layer(uri: str) -> bytes:
    bad = "Lớp chữ hoặc logo intro không hợp lệ. Hãy tải lại bản xem trước."
    if not isinstance(uri, str) or not uri.startswith(PNG_PREFIX):
        raise ValueError(bad)
    try:
        buf = base64.b64decode(uri[len(PNG_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(bad) from None
    if len(buf) > MAX_LAYER or not buf.startswith(PNG_MAGIC):
        raise ValueError(bad)
    # Only accept a single canvas PNG, never arbitrary files or animated input.
    offset = 8
    pixels = False
    while offset + 12 <= len(buf):
        length, kind = struct.unpack_from(">I4s", buf, offset)
        end = offset + 8 + length
        if end + 4 > len(buf) or kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError(bad)
        chunk = memoryview(buf)[offset + 4:end]
        if zlib.crc32(chunk) != struct.unpack_from(">I", buf, end)[0]:
            raise ValueError(bad)
        if offset == 8:
            if kind != b"IHDR" or length != 13 or struct.unpack_from(">IIBBBBB", buf, 16) != (
                    3840, 2160, 8, 6, 0, 0, 0):
                raise ValueError("Lớp chữ hoặc logo intro cần là PNG 3840 × 2160 có kênh alpha.")
        elif kind == b"IHDR":
            raise ValueError(bad)
        elif kind == b"IDAT" and length:
            pixels = True
        elif kind == b"IEND":
            if pixels and length == 0 and end + 4 == len(buf):
                return buf
            break
        offset = end + 4
    raise ValueError(bad)


def _stamp(path: Path):
    s = path.stat()
    return [s.st_size, s.st_mtime_ns]


def _green_sample(frame: np.ndarray, forced: bool) -> tuple[float, str] | None:
    """Find a single green plate, not arbitrary green detail in scenic footage."""
    if not forced and np.mean(frame[:, :, 3] < 250) > .01:
        return None  # Respect an existing alpha channel.
    rgb = frame[:, :, :3].astype(np.int16)
    r, g, b = rgb.transpose(2, 0, 1)
    green = (g >= 65) & (g - r >= 28) & (g - b >= 28)
    if green.mean() < (.015 if forced else .48):
        return None
    color = np.median(rgb[green], axis=0).astype(np.int16)
    # Near-uniform coverage on three outer edges plus most of the central
    # frame distinguishes a title card from a field, forest or green logo.
    uniform = np.max(np.abs(rgb - color), axis=2) <= 10
    coverage = float(uniform.mean())
    edges = (uniform[:6], uniform[-6:], uniform[:, :8], uniform[:, -8:])
    if not forced and (coverage < .48 or sum(e.mean() >= .60 for e in edges) < 3):
        return None
    # Prefer the vivid title plate over a slightly more uniform faded frame.
    strength = int(color.max()) - int(color.min())
    return coverage * strength, "".join(f"{v:02x}" for v in color)


def resolve_key(ff: FFmpeg, info: dict | None) -> None:
    """Freeze the sampled RGB key once, including when rendering pre-0.12.5 timelines."""
    if not info or not info.get("video") or "video_key" in info:
        return
    mode = info.get("key_mode", "auto")
    if mode == "off":
        info["video_key"] = ""
        return
    duration = min(float(info["video_duration"]), float(info["duration"]))
    samples = []
    decoded = False
    for time_s in (duration * .45, 0., duration * .8):
        # Seek independently so a long intro never needs to be decoded in full.
        cmd = [str(ff.ffmpeg), "-nostdin", "-v", "error", "-threads", "2",
               "-ss", f"{time_s:.6f}", "-i", info["video"], "-map", "0:v:0",
               "-vf", "scale=128:72:flags=neighbor", "-frames:v", "1", "-pix_fmt", "rgba",
               "-f", "rawvideo", "-"]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=12,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode or len(proc.stdout) != 128 * 72 * 4:
            continue
        decoded = True
        sample = _green_sample(np.frombuffer(proc.stdout, np.uint8).reshape(72, 128, 4),
                               mode == "green")
        if sample is not None:
            samples.append(sample)
    if not decoded:
        raise ValueError("Không lấy được mẫu video intro để xóa phông. "
                         "Hãy kiểm tra tệp hoặc tắt xóa phông.")
    info["video_key"] = max(samples)[1] if samples else ("00ff00" if mode == "green" else "")


def video_key(info: dict) -> str:
    """Only allow an RGB hex triplet into the FFmpeg graph."""
    key = info.get("video_key", "")
    if not isinstance(key, str) or (key and not re.fullmatch(r"[0-9a-fA-F]{6}", key)):
        raise ValueError("Thông tin phông intro không hợp lệ. Hãy mở Sửa intro rồi lưu lại.")
    return "" if info.get("key_mode") == "off" else key


def key_filter(key: str) -> str:
    """Use RGB distance to keep white lettering and black labels opaque."""
    if not key:
        return ""
    # FFmpeg normalizes RGB distance by 255*sqrt(3). The nearest neutral
    # grey is the mean of the three channels. Cap feathering at that
    # distance so a dark or muted plate doesn't cut through grey text.
    radius = min(.22, max(.04, float(np.std(bytearray.fromhex(key))) / 255))
    return (f"format=rgba,colorkey=0x{key}:{radius * 7/22:.5f}:{radius * 15/22:.5f},"
            "despill=type=green:mix=0.5:green=-1:alpha=0,")


def _store(folder: Path, data: bytes) -> tuple[str, str]:
    key = hashlib.sha256(data).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (key + ".png")
    if path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data:
        return str(path), key
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
        except Exception:
            tmp.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return str(path), key


def prepare(settings, data: dict) -> dict | None:
    raw = data.get("intro")
    if raw is None:
        return None
    info = _controls(raw)
    if info["video"]:
        video = Path(info["video"])
        if not video.is_file():
            raise ValueError(f"Không tìm thấy video intro. Hãy chọn lại tệp {video.name}.")
        try:
            stamp = _stamp(video)
            ff = FFmpeg(settings.ffmpeg_dir)
            probe = ff.probe(video)
        except (FFmpegError, OSError, ValueError) as e:
            raise ValueError(f"Không đọc được video intro {video.name}. Hãy chọn tệp khác.") from e
        if not math.isfinite(probe.duration) or probe.duration <= 0 or not probe.width or not probe.height:
            raise ValueError("Không xác định được kích thước hoặc thời lượng video intro.")
        info.update(video_stamp=stamp, video_duration=probe.duration)
        resolve_key(ff, info)
    if info["text"] or info["png"]:
        data_png = _decode_layer(data.get("intro_image", ""))
        folder = Path(settings.output_root).resolve() / "_kehoach" / "_intro"
        if folder.resolve() != folder:
            raise ValueError("Không lưu lớp intro qua liên kết thư mục. Hãy kiểm tra _kehoach.")
        info["png_path"], info["png_sha256"] = _store(folder, data_png)
    return info


def validate_saved(info: dict | None, beauty: bool) -> None:
    """Rendering uses the frozen pixels, never the original fonts or the external logo."""
    if info is None:
        return
    if not beauty:
        raise ValueError("Hãy bật Phần đẹp trước khi dùng intro.")
    c = _controls(info)
    if c["text"] or c["png"]:
        path = Path(info.get("png_path") or "")
        if (not path.is_absolute() or path.suffix.lower() != ".png" or not path.is_file()
                or path.stat().st_size > MAX_LAYER
                or hashlib.sha256(path.read_bytes()).hexdigest() != info.get("png_sha256")):
            raise ValueError("Thiếu hoặc sai lớp chữ/logo đã lưu. Mở Sửa intro rồi lưu lại.")
    elif info.get("png_path"):
        raise ValueError("Lớp hình intro không khớp. Hãy lưu lại intro.")
    if c["video"]:
        video_key(info)
        path = Path(c["video"])
        duration = info.get("video_duration")
        if (not path.is_file() or info.get("video_stamp") != _stamp(path)
                or type(duration) not in (float, int) or not math.isfinite(duration) or duration <= 0):
            raise ValueError("Video intro đã thay đổi hoặc bị di chuyển. Mở Sửa intro để chọn lại.")
