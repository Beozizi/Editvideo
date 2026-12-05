"""Thin wrapper around ffmpeg/ffprobe: probe, run with progress + cancel, capability checks."""
from __future__ import annotations

import json
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class ProbeInfo:
    duration: float
    fps: Fraction
    width: int
    height: int
    codec: str
    pix_fmt: str
    transfer: str | None
    primaries: str | None
    bitrate: int | None
    has_audio: bool


class FFmpegError(RuntimeError):
    def __init__(self, message: str, stderr_tail: str = ""):
        super().__init__(message)
        self.stderr_tail = stderr_tail


class Cancelled(Exception):
    pass


def _tag(v: str | None) -> str | None:
    return None if v in (None, "", "unknown", "reserved") else v


def _frac(v: str | None) -> Fraction:
    try:
        f = Fraction(v or "0")
    except (ValueError, ZeroDivisionError):
        return Fraction(0)
    return f


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class FFmpeg:
    def __init__(self, bin_dir: Path):
        self.ffmpeg = Path(bin_dir) / "ffmpeg.exe"
        self.ffprobe = Path(bin_dir) / "ffprobe.exe"
        self._filters: set[str] | None = None
        self._encoders: set[str] | None = None

    def probe(self, path: Path) -> ProbeInfo:
        try:
            r = subprocess.run(
                [str(self.ffprobe), "-v", "error", "-show_streams", "-show_format",
                 "-of", "json", str(path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=_NO_WINDOW, timeout=60,
            )
        except subprocess.TimeoutExpired as e:
            raise FFmpegError(f"ffprobe timed out for {path}") from e
        except OSError as e:
            raise FFmpegError(f"ffprobe could not run for {path}: {e}") from e
        if r.returncode != 0:
            raise FFmpegError(f"ffprobe failed for {path}", "\n".join(r.stderr.splitlines()[-40:]))
        try:
            data = json.loads(r.stdout)
            streams = data.get("streams", [])
            v = next((s for s in streams if s.get("codec_type") == "video"), None)
            if v is None:
                raise FFmpegError(f"no video stream in {path}")
            fmt = data.get("format", {})
            dur = fmt.get("duration") or v.get("duration")
            if dur in (None, "", "N/A"):
                raise FFmpegError(f"no duration in {path}")
            return ProbeInfo(
                duration=float(dur),
                fps=_frac(v.get("r_frame_rate")),
                width=int(v["width"]),
                height=int(v["height"]),
                codec=v.get("codec_name", ""),
                pix_fmt=v.get("pix_fmt", ""),
                transfer=_tag(v.get("color_transfer")),
                primaries=_tag(v.get("color_primaries")),
                bitrate=_int(fmt.get("bit_rate")) or _int(v.get("bit_rate")),
                has_audio=any(s.get("codec_type") == "audio" for s in streams),
            )
        except FFmpegError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise FFmpegError(f"unreadable probe output for {path}: {e}") from e

    def run(self, args: list[str], *, duration_s: float | None = None,
            on_progress: Callable[[float], None] | None = None,
            cancel: threading.Event | None = None) -> str:
        cmd = [str(self.ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-y", "-progress", "pipe:1",
               *[str(a) for a in args]]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
        )
        stderr_lines: list[str] = []

        def drain():
            for line in proc.stderr:
                stderr_lines.append(line)

        t = threading.Thread(target=drain, daemon=True)
        t.start()

        cancelled = threading.Event()
        done = threading.Event()

        def watch():
            while not done.is_set():
                if cancel is not None and cancel.wait(0.05):
                    cancelled.set()
                    proc.kill()
                    return
                if cancel is None:
                    done.wait(0.5)

        w = threading.Thread(target=watch, daemon=True)
        w.start()
        try:
            for line in proc.stdout:
                if on_progress and duration_s and line.startswith("out_time_us="):
                    try:
                        us = int(line.split("=", 1)[1])
                    except ValueError:
                        continue
                    if us >= 0:
                        on_progress(min(1.0, us / 1e6 / duration_s))
            rc = proc.wait()
        finally:
            done.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            t.join(timeout=5)
            w.join(timeout=1)
        if cancelled.is_set():
            raise Cancelled()
        stderr = "".join(stderr_lines)
        if rc != 0:
            tail = "\n".join(deque(stderr.splitlines(), maxlen=40))
            raise FFmpegError(f"ffmpeg exited with code {rc}", tail)
        if on_progress and duration_s:
            on_progress(1.0)
        return stderr

    def _list(self, flag: str) -> set[str]:
        r = subprocess.run(
            [str(self.ffmpeg), "-hide_banner", flag],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW,
        )
        names: set[str] = set()
        for line in r.stdout.splitlines():
            parts = line.split()
            # data rows: "<flags> <name> ..." where flags is a short token like "T.C" or "V....D"
            if len(parts) >= 2 and len(parts[0]) >= 2 and not line.startswith(("Filters:", "Encoders:", " ---", "---")):
                names.add(parts[1])
        return names

    def has_filter(self, name: str) -> bool:
        if self._filters is None:
            self._filters = self._list("-filters")
        return name in self._filters

    def has_encoder(self, name: str) -> bool:
        if self._encoders is None:
            self._encoders = self._list("-encoders")
        return name in self._encoders
