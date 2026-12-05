"""Music bed: pick tracks without repeats, normalise loudness, crossfade into one AAC file."""
from __future__ import annotations

import hashlib
import json
import random
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import spec
from .ffmpeg import FFmpeg, FFmpegError

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CMD_LIMIT = 30000  # Windows CreateProcess limit is 32767 chars
_LUFS_RE = re.compile(r"I:\s+(-?inf|-?\d+(?:\.\d+)?)\s+LUFS")
_SILENT_LUFS = -69.0  # ebur128 reports -70 for digital silence


@dataclass(frozen=True)
class Track:
    path: Path
    duration: float
    lufs: float


@dataclass
class MusicPlan:
    tracks: list[Track]
    total_s: float
    shortfall_s: float


def list_tracks(music_dir: Path) -> list[Path]:
    d = Path(music_dir)
    return sorted((p for p in d.iterdir() if p.is_file() and p.suffix.lower() in spec.AUDIO_EXT),
                  key=lambda p: p.name.lower())


def _audio_duration(ff: FFmpeg, path: Path) -> float:
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=60)
        return float(r.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise FFmpegError(f"cannot read duration of {path}: {e}") from e


def measure_track(ff: FFmpeg, path: Path) -> Track:
    """Integrated loudness (EBU R128). Raises FFmpegError if unreadable or silent."""
    duration = _audio_duration(ff, path)
    if duration <= 0:
        raise FFmpegError(f"empty audio: {path}")
    err = ff.run(["-i", path, "-vn", "-af", "ebur128=framelog=quiet", "-f", "null", "-"])
    idx = err.rfind("Summary:")
    m = _LUFS_RE.search(err[idx:] if idx >= 0 else err)
    if not m:
        raise FFmpegError(f"no loudness measured for {path}")
    lufs = float(m.group(1))
    if lufs < _SILENT_LUFS:
        raise FFmpegError(f"silent audio: {path}")
    return Track(Path(path), duration, lufs)


def plan_music(tracks: list[Track], duration_s: float, seed: int) -> MusicPlan:
    order = list(tracks)
    random.Random(seed).shuffle(order)
    chosen: list[Track] = []
    total = 0.0
    for t in order:
        if chosen and total >= duration_s:
            break
        total += t.duration - (spec.MUSIC_XFADE_S if chosen else 0.0)
        chosen.append(t)
    if not chosen:
        total = 0.0
    return MusicPlan(chosen, total, max(0.0, duration_s - total))


def prepare_music(ff: FFmpeg, music_dir: Path, duration_s: float, seed: int,
                  log: Callable[[str], None]) -> MusicPlan:
    good: list[Track] = []
    for p in list_tracks(music_dir):
        try:
            good.append(measure_track(ff, p))
        except FFmpegError:
            log(f"Bỏ qua bài nhạc lỗi: {p.name}")
    return plan_music(good, duration_s, seed)


def bed_signature(plan: MusicPlan, duration_s: float, fade_end_s: float | None) -> str:
    """Identity of a built music bed: track paths, durations, loudness and the timing."""
    doc = {"tracks": [[str(t.path), round(t.duration, 6), round(t.lufs, 4)]
                      for t in plan.tracks],
           "total": round(min(duration_s, plan.total_s), 6),
           "fade_end": None if fade_end_s is None else round(fade_end_s, 6),
           "v": 1}
    return hashlib.sha256(json.dumps(doc, ensure_ascii=False).encode("utf-8")).hexdigest()


def _sig_path(out: Path) -> Path:
    return Path(out).with_name(Path(out).name + ".sig")


def reusable_bed(ff: FFmpeg, out: Path, sig: str, expected_s: float) -> bool:
    """True when out exists, its sidecar signature matches and its duration is within
    0.1 s of expected_s (a cut-short file from a crash is rebuilt)."""
    out = Path(out)
    try:
        if not out.is_file() or _sig_path(out).read_text(encoding="utf-8").strip() != sig:
            return False
        return abs(_audio_duration(ff, out) - expected_s) <= 0.1
    except (OSError, FFmpegError):
        return False


def write_bed_signature(out: Path, sig: str) -> None:
    _sig_path(out).write_text(sig, encoding="utf-8")


def _filter_graph(plan: MusicPlan, out_len: float, fade_end: float | None = None) -> str:
    """fade_end: where the fade-out reaches silence (the video end); everything after it
    (the mux pad) is silent. Defaults to out_len."""
    parts = []
    for i, t in enumerate(plan.tracks):
        gain = spec.MUSIC_LUFS - t.lufs
        parts.append(f"[{i}:a]aresample={spec.AUDIO_RATE},"
                     f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                     f"volume={gain:.3f}dB[a{i}]")
    prev = "a0"
    for i in range(1, len(plan.tracks)):
        parts.append(f"[{prev}][a{i}]acrossfade=d={spec.MUSIC_XFADE_S:g}:c1=tri:c2=tri[x{i}]")
        prev = f"x{i}"
    limit = 10 ** (spec.MUSIC_TRUE_PEAK / 20)
    end = out_len if fade_end is None else max(0.0, min(fade_end, out_len))
    fade_out_len = min(spec.FADE_OUT_S, end)
    fade_out_st = max(0.0, end - fade_out_len)
    # curve=cub: reaches < -70 dB in the last 0.3 s (a linear fade is still ~-40 dBFS there)
    parts.append(
        f"[{prev}]alimiter=limit={limit:.5f}:level=false,"
        f"afade=t=in:d={min(spec.FADE_IN_S, out_len):g},"
        f"afade=t=out:st={fade_out_st:.3f}:d={fade_out_len:.3f}:curve=cub,"
        f"apad,atrim=0:{out_len:.3f},asetpts=PTS-STARTPTS,aresample={spec.AUDIO_RATE}[out]")
    return ";".join(parts)


def build_audio(ff: FFmpeg, plan: MusicPlan, duration_s: float, out: Path, *,
                cancel: threading.Event | None = None,
                on_progress: Callable[[float], None] | None = None,
                fade_end_s: float | None = None) -> None:
    """fade_end_s: video end; the fade-out ends there and the rest (pad) is silent."""
    if not plan.tracks:
        raise FFmpegError("no music tracks to build audio from")
    out = Path(out)
    out_len = min(duration_s, plan.total_s)
    graph = _filter_graph(plan, out_len, fade_end_s)
    inputs: list[str] = []
    for t in plan.tracks:
        inputs += ["-i", str(t.path)]
    tail = ["-map", "[out]", "-c:a", spec.AUDIO_CODEC, "-b:a", spec.AUDIO_BITRATE,
            "-ar", str(spec.AUDIO_RATE), "-ac", str(spec.AUDIO_CHANNELS), str(out)]
    args = [*inputs, "-filter_complex", graph, *tail]
    script: Path | None = None
    if sum(len(a) + 1 for a in args) > _CMD_LIMIT:
        script = out.with_suffix(".filter.txt")
        script.write_text(graph, encoding="utf-8")
        args = [*inputs, "-/filter_complex", str(script), *tail]
    try:
        ff.run(args, duration_s=out_len, on_progress=on_progress, cancel=cancel)
    finally:
        if script is not None:
            script.unlink(missing_ok=True)
