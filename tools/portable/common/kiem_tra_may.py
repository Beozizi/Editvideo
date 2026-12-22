"""Kiểm tra nhanh một máy test: GPU, driver, ffmpeg, và thử dựng 2 giây 4K bằng GPU.

Không cần footage. Ghi kết quả ra kiem-tra-may.txt cạnh file này.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FFMPEG = HERE / "ffmpeg" / "ffmpeg.exe"
OUT = HERE / "kiem-tra-may.txt"
NEEDED_FILTERS = ("libplacebo", "xfade_vulkan", "zscale", "lut3d", "libvmaf", "blackdetect")
NEEDED_ENCODERS = ("h264_vulkan", "h264_nvenc")

lines: list[str] = []


def say(text: str = "") -> None:
    print(text)
    lines.append(text)


def run(cmd: list[str], timeout: int = 120) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        return r.returncode, (r.stdout + r.stderr)
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)


def encode_test(name: str, args: list[str], tmp: Path) -> bool:
    out = tmp / f"{name}.mp4"
    t0 = time.perf_counter()
    rc, log = run([str(FFMPEG), "-hide_banner", "-nostdin", "-y", *args, str(out)], timeout=300)
    dt = time.perf_counter() - t0
    ok = rc == 0 and out.is_file() and out.stat().st_size > 10_000
    say(f"  {name}: {'ĐƯỢC' if ok else 'KHÔNG ĐƯỢC'} ({dt:.1f} s)")
    if not ok:
        for ln in log.strip().splitlines()[-6:]:
            say(f"      {ln}")
    return ok


def main() -> int:
    say("KIỂM TRA MÁY CHO RENDER VIDEO HM")
    say(f"Máy: {platform.node()} | {platform.platform()}")
    ver = (HERE / "VERSION.txt")
    say(f"Bản: {ver.read_text(encoding='utf-8').strip() if ver.is_file() else '?'}")
    say()

    say("1. Card đồ họa")
    smi = shutil.which("nvidia-smi")
    if smi:
        rc, text = run([smi, "--query-gpu=name,driver_version,memory.total",
                        "--format=csv,noheader"])
        say(f"  {text.strip() if rc == 0 else 'nvidia-smi lỗi: ' + text.strip()[:200]}")
    else:
        say("  Không thấy nvidia-smi: máy chưa cài driver NVIDIA hoặc không có card NVIDIA.")
    say()

    say("2. ffmpeg đi kèm")
    if not FFMPEG.is_file():
        say(f"  Thiếu file {FFMPEG}")
        OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return 1
    _, filters = run([str(FFMPEG), "-hide_banner", "-filters"])
    _, encoders = run([str(FFMPEG), "-hide_banner", "-encoders"])
    for f in NEEDED_FILTERS:
        say(f"  filter {f}: {'có' if f' {f} ' in filters else 'THIẾU'}")
    for e in NEEDED_ENCODERS:
        say(f"  encoder {e}: {'có' if f' {e} ' in encoders else 'THIẾU'}")
    say()

    say("3. Thử dựng 2 giây 4K bằng GPU (không cần footage)")
    src = ["-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30000/1001:duration=2"]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        vulkan = encode_test("Vulkan (đường nhanh)", [
            "-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk", *src,
            "-vf", "format=yuv420p10le,hwupload,libplacebo=format=nv12",
            "-c:v", "h264_vulkan", "-profile:v", "high", "-b:v", "40M"], tmp)
        nvenc = encode_test("NVENC (đường dự phòng)", [
            *src, "-pix_fmt", "yuv420p", "-c:v", "h264_nvenc", "-profile:v", "high",
            "-b:v", "40M"], tmp)
    say()

    if vulkan:
        say("KẾT LUẬN: máy này chạy được đường nhanh (Vulkan).")
    elif nvenc:
        say("KẾT LUẬN: máy này chỉ chạy được đường dự phòng (NVENC + CPU), sẽ chậm hơn nhiều.")
        say("          Hãy cập nhật driver NVIDIA bản mới nhất rồi kiểm tra lại.")
    else:
        say("KẾT LUẬN: máy này CHƯA dựng được bằng GPU. Kiểm tra card và driver NVIDIA.")
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    say(f"Đã ghi kết quả vào: {OUT}")
    return 0 if (vulkan or nvenc) else 1


if __name__ == "__main__":
    sys.exit(main())
