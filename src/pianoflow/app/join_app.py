"""Ghép video HM: the app that joins finished videos into one file (see pianoflow.join).

A tool of its own, beside the render app: pick the videos in order, see what will happen to
each (kept as it is, or encoded once to fit the others), join.
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

from .. import join
from ..ffmpeg import Cancelled, FFmpeg
from .core import (Job, StateFile, UserError, config_path, home, norm_path, open_in_explorer,
                   pick_path, pick_videos, read_raw_config, run_app)

PORT = 47823
IDLE_EXIT_S = 120.0          # no page open and nothing running -> the app closes itself
GPU_ENCODE_SPEED = 2.5       # encoded seconds per second, 4K on the GPU (a rough guide)
CPU_ENCODE_SPEED = 0.15
COPY_BYTES_PER_S = 120e6
BACKEND_NAMES = {"vulkan": "card màn hình (Vulkan)", "cuda_cpu": "card màn hình (NVENC)",
                 "cpu": "CPU, rất chậm"}


def _hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _action(st: join.Step) -> str:
    if st.untouched:
        return "Giữ nguyên"
    if st.video == "encode":
        return "Mã hóa lại"
    return {"silence": "Thêm tiếng im lặng", "encode": "Đổi lại tiếng"}.get(st.audio, "Chép lại")


class JoinApp:
    app_id = "pianoflow-join"
    page = "join.html"

    def __init__(self) -> None:
        self.job = Job()
        self.memory = StateFile(home() / "join_state.json")
        self.last_seen = time.time()
        self.quit = False
        self.last_out = ""
        self._cancel = threading.Event()
        # what this machine's encoder writes, per picture size and frame rate (a test encode)
        self._targets: dict[tuple, tuple[str, join.Target]] = {}

    # ---------------------------------------------------------------- state / actions

    def state(self) -> dict:
        self.last_seen = time.time()
        return {"app": "join", "machine": socket.gethostname(), "job": self.job.snapshot(),
                "form": self.memory.get("form", {"files": [], "out": ""}),
                "last_out": self.last_out}

    def post(self, action: str, data: dict) -> dict:
        self.last_seen = time.time()
        if action == "pick_videos":
            return {"paths": pick_videos(str(data.get("initial", "")))}
        if action == "pick_save":
            return {"path": pick_path("save", str(data.get("initial", "")))}
        if action == "quit":
            self.quit = True
            return {}
        if action == "stop":
            self._cancel.set()
            self.job.stop()
            return {}
        if action == "check":
            return self._check(data)
        if action == "start":
            return self._start(data)
        if action == "open":
            if not self.last_out:
                raise UserError("Chưa có video ghép nào.")
            open_in_explorer(Path(self.last_out).parent)
            return {}
        raise UserError(f"Không có thao tác: {action}")

    # ---------------------------------------------------------------- the join

    def _ffmpeg(self) -> FFmpeg:
        raw = (read_raw_config(config_path()).get("ffmpeg_dir")
               or os.environ.get("PIANOFLOW_FFMPEG_DIR") or "ffmpeg")
        folder = Path(str(raw))
        if not folder.is_absolute():
            folder = home() / folder
        ff = FFmpeg(folder)
        if not ff.ffmpeg.is_file() or not ff.ffprobe.is_file():
            raise UserError(f"Không thấy ffmpeg.exe / ffprobe.exe trong {folder}.")
        return ff

    def _plan(self, data: dict) -> tuple[FFmpeg, str, join.JoinPlan]:
        files = [norm_path(str(f)) for f in data.get("files") or [] if str(f).strip()]
        if len(files) < 2:
            raise UserError("Cần ít nhất hai video để ghép.")
        ff = self._ffmpeg()
        try:
            infos = [join.probe(ff, Path(f)) for f in files]
            ref = join.reference(infos)
            key = (ref.width, ref.height, ref.fps, ref.vhash)
            if key not in self._targets:
                work = Path(tempfile.mkdtemp(prefix="render-video-hm-ghep-"))
                try:
                    self._targets[key] = join.pick_target(
                        ff, ref, work, os.environ.get("PIANOFLOW_JOIN_BACKEND") or None)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
            backend, target = self._targets[key]
            return ff, backend, join.plan_join(infos, target)
        except join.JoinError as e:
            raise UserError(str(e)) from e

    def _check(self, data: dict) -> dict:
        _ff, backend, plan = self._plan(data)
        t = plan.target
        speed = CPU_ENCODE_SPEED if backend == "cpu" else GPU_ENCODE_SPEED
        est = plan.encode_s / speed + (plan.out_bytes + plan.work_bytes) / COPY_BYTES_PER_S
        return {"rows": [{"name": s.info.path.name, "path": norm_path(str(s.info.path)),
                          "duration": s.info.duration, "size": s.info.size,
                          "action": _action(s), "why": "; ".join(s.why)} for s in plan.steps],
                "target": f"{t.width}×{t.height} · {float(t.fps):.3f} fps",
                "total_s": plan.total_s, "encode_s": plan.encode_s,
                "out_gb": round(plan.out_bytes / 1e9, 1), "work_gb": round(plan.work_bytes / 1e9, 1),
                "backend": BACKEND_NAMES.get(backend, backend), "est_s": est}

    def _start(self, data: dict) -> dict:
        text = norm_path(str(data.get("out", "")))
        if not text:
            raise UserError("Chưa chọn nơi lưu video ghép.")
        out = Path(text)
        if out.suffix.lower() != ".mp4":
            out = out.with_name(out.name + ".mp4")
        if not out.parent.is_dir():
            raise UserError(f"Thư mục lưu không tồn tại: {out.parent}")
        ff, backend, plan = self._plan(data)
        if any(join._same_file(out, s.info.path) for s in plan.steps):
            raise UserError("File xuất trùng với một video nguồn. Hãy chọn tên file xuất khác.")
        workdir = out.parent / "_ghep-tam" / out.stem
        try:
            join.check_room(plan, out, workdir)
        except join.JoinError as e:
            raise UserError(str(e)) from e
        self.memory.set("form", {"files": [norm_path(str(s.info.path)) for s in plan.steps],
                                 "out": norm_path(str(out))})
        if out.exists() and not data.get("overwrite"):
            return {"exists": True}
        if not self.job.begin(f"Ghép {len(plan.steps)} video"):
            raise UserError("Đang ghép dở một video. Hãy chờ xong hoặc bấm Dừng.")
        self._cancel = threading.Event()
        threading.Thread(target=self._run, args=(ff, plan, out, workdir, backend),
                         daemon=True).start()
        return {}

    def _run(self, ff: FFmpeg, plan: join.JoinPlan, out: Path, workdir: Path,
             backend: str) -> None:
        job = self.job
        for k, st in enumerate(plan.steps):
            why = f" ({'; '.join(st.why)})" if st.why else ""
            job.log(f"{k + 1}. {st.info.path.name} · {_hms(st.info.duration)} · {_action(st)}{why}")
        job.log(f"Mã hóa bằng {BACKEND_NAMES.get(backend, backend)}.")
        try:
            join.join(ff, plan, out, workdir, backend, cancel=self._cancel,
                      on_progress=lambda f, m: job.set_stage(m, int(f * 100)))
            self.last_out = str(out)
            size = out.stat().st_size / 1e9
            job.finish("ok", f"Đã ghép xong: {out.name} · {_hms(plan.total_s)} · {size:.1f} GB.\n"
                             f"Lưu tại {out.parent}. Các video nguồn vẫn giữ nguyên.")
        except Cancelled:
            job.finish("cancelled", "Đã dừng. Các video đã mã hóa lại được giữ, bấm Ghép để "
                                    "làm tiếp từ chỗ đã xong.")
        except join.JoinError as e:
            job.finish("fail", str(e))
        except Exception as e:  # noqa: BLE001 - the page must always get a result
            job.finish("fail", f"Lỗi không mong muốn: {type(e).__name__}: {e}")
        try:   # the shared work folder, when this was its last join
            workdir.parent.rmdir()
        except OSError:
            pass

    # ---------------------------------------------------------------- lifetime

    def on_started(self, _server) -> None:
        pass

    def should_exit(self) -> bool:
        return self.quit or (not self.job.running and time.time() - self.last_seen > IDLE_EXIT_S)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    return run_app(JoinApp, PORT, argv)


if __name__ == "__main__":
    sys.exit(main())
