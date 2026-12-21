"""Music bed: pick tracks without repeats, normalise loudness, crossfade into one AAC file.

Every track may lose some seconds at its two ends (silence, by default) and every join has
its own crossfade length, so an editor can tune how one piece flows into the next.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

from . import spec
from .ffmpeg import FFmpeg, FFmpegError

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CMD_LIMIT = 30000  # Windows CreateProcess limit is 32767 chars
_LUFS_RE = re.compile(r"I:\s+(-?inf|-?\d+(?:\.\d+)?)\s+LUFS")
_SILENT_LUFS = -69.0  # ebur128 reports -70 for digital silence
_SIL_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SIL_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")
_MIN_XFADE_S = 0.05  # below this a join is a plain butt join


@dataclass(frozen=True)
class Track:
    """cut_head / cut_tail: seconds dropped from the two ends; xfade: crossfade into the
    NEXT track (0 = butt join)."""
    path: Path
    duration: float
    lufs: float
    cut_head: float = 0.0
    cut_tail: float = 0.0
    xfade: float = spec.MUSIC_XFADE_S


@dataclass
class MusicPlan:
    tracks: list[Track]
    total_s: float
    shortfall_s: float
    pool: list[Track] = field(default_factory=list)  # measured, not used (for the review screen)


def effective(t: Track) -> float:
    """Seconds of the track that are played."""
    return max(0.0, t.duration - t.cut_head - t.cut_tail)


def join_xfade(a: Track, b: Track) -> float:
    """Crossfade actually used between a and b: never more than half of either track."""
    return max(0.0, min(a.xfade, effective(a) / 2, effective(b) / 2))


def bed_length(tracks: list[Track]) -> float:
    if not tracks:
        return 0.0
    return (sum(effective(t) for t in tracks)
            - sum(join_xfade(a, b) for a, b in zip(tracks, tracks[1:])))


def track_starts(tracks: list[Track]) -> list[float]:
    """Bed time at which each track starts (its fade-in begins)."""
    out, acc = [], 0.0
    for k, t in enumerate(tracks):
        out.append(acc)
        if k + 1 < len(tracks):
            acc += effective(t) - join_xfade(t, tracks[k + 1])
    return out


def recount(plan: MusicPlan, need_s: float) -> MusicPlan:
    """Totals after the track list or a join was edited."""
    total = bed_length(plan.tracks)
    return MusicPlan(list(plan.tracks), total, max(0.0, need_s - total), list(plan.pool))


def track_to_dict(t: Track) -> dict:
    return {"path": str(t.path), "duration": t.duration, "lufs": t.lufs,
            "cut_head": t.cut_head, "cut_tail": t.cut_tail, "xfade": t.xfade}


def track_from_dict(d: dict) -> Track:
    # plans written before the join controls existed: no cuts, the fixed crossfade
    return Track(Path(d["path"]), float(d["duration"]), float(d["lufs"]),
                 float(d.get("cut_head", 0.0)), float(d.get("cut_tail", 0.0)),
                 float(d.get("xfade", spec.MUSIC_XFADE_S)))


def plan_to_dict(mp: MusicPlan) -> dict:
    return {"tracks": [track_to_dict(t) for t in mp.tracks],
            "pool": [track_to_dict(t) for t in mp.pool],
            "total_s": mp.total_s, "shortfall_s": mp.shortfall_s}


def plan_from_dict(d: dict) -> MusicPlan:
    return MusicPlan([track_from_dict(t) for t in d["tracks"]], float(d["total_s"]),
                     float(d["shortfall_s"]), [track_from_dict(t) for t in d.get("pool", [])])


def list_tracks(music_dir: Path) -> list[Path]:
    """Audio files of the folder and of its sub-folders (albums), in path order."""
    d = Path(music_dir)
    found = [Path(top) / name for top, _dirs, names in os.walk(d) for name in names
             if Path(name).suffix.lower() in spec.AUDIO_EXT]
    return sorted(found, key=lambda p: p.relative_to(d).as_posix().lower())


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


def end_silences(log: str, duration: float) -> tuple[float, float]:
    """(leading, trailing) silence in seconds from a silencedetect log."""
    starts = [float(x) for x in _SIL_START_RE.findall(log)]
    ends = [float(x) for x in _SIL_END_RE.findall(log)]
    head = ends[0] if starts and ends and starts[0] <= 0.05 else 0.0
    tail = 0.0
    if starts:
        closed = len(ends) >= len(starts)
        if not closed or ends[-1] >= duration - 0.05:
            tail = max(0.0, duration - starts[-1])
    if head + tail >= duration:  # one silence spanning the file: not a usable track anyway
        return 0.0, 0.0
    return head, tail


def _measure_track(ff: FFmpeg, path: Path) -> Track:
    duration = _audio_duration(ff, path)
    if duration <= 0:
        raise FFmpegError(f"empty audio: {path}")
    sil = f"silencedetect=noise={spec.MUSIC_SILENCE_DB:g}dB:d={spec.MUSIC_SILENCE_MIN_S:g}"
    err = ff.run(["-i", path, "-vn", "-af", f"ebur128=framelog=quiet,{sil}", "-f", "null", "-"])
    idx = err.rfind("Summary:")
    m = _LUFS_RE.search(err[idx:] if idx >= 0 else err)
    if not m:
        raise FFmpegError(f"no loudness measured for {path}")
    lufs = float(m.group(1))
    if lufs < _SILENT_LUFS:
        raise FFmpegError(f"silent audio: {path}")
    head, tail = end_silences(err, duration)
    return Track(Path(path), duration, lufs,
                 cut_head=round(max(0.0, head - spec.MUSIC_KEEP_HEAD_S), 3),
                 cut_tail=round(max(0.0, tail - spec.MUSIC_KEEP_TAIL_S), 3))


def _music_cache(path: Path) -> Path | None:
    """One record per track per Windows user. Never write alongside source files."""
    directory = os.environ.get("HM_ANALYSIS_DIR", "").strip()
    if directory.lower() == "off":
        return None
    if not directory:
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            return None
        directory = Path(local) / "RenderVideoHM" / "analysis-v1"
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(path.resolve())))).hexdigest()
    return Path(directory) / "music" / (key + ".json")


def _stamp(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _sample_content(path: Path, size: int) -> str:
    # Cheap extra check for files replaced with the same size and timestamp.
    block = 32 * 1024
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for offset in sorted({0, max(0, (size - block) // 2), max(0, size - block)}):
            f.seek(offset)
            digest.update(f.read(block))
    return digest.hexdigest()


@lru_cache(maxsize=8)
def _binary_key(path: Path, stamp: tuple) -> tuple:
    # Both portable installs carry the same binaries at different locations.
    return stamp[2:], _sample_content(path, stamp[2])


def _analysis_key(ff: FFmpeg, path: Path) -> str:
    stamp = _stamp(path)
    tools = [_binary_key(p, _stamp(p)) for p in (Path(ff.ffmpeg), Path(ff.ffprobe))]
    # Increment the first number if measurement or trimming semantics change.
    settings = (1, spec.MUSIC_SILENCE_DB, spec.MUSIC_SILENCE_MIN_S,
                spec.MUSIC_KEEP_HEAD_S, spec.MUSIC_KEEP_TAIL_S, _SILENT_LUFS)
    key = (settings, tools, stamp, _sample_content(path, stamp[2]))
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _read_track(cache: Path, key: str, path: Path) -> Track | None:
    try:
        with cache.open("rb") as f:
            saved, duration, lufs, head, tail = json.loads(f.read(1024))
        if (saved == key and all(type(x) in (int, float) and math.isfinite(x)
                                 for x in (duration, lufs, head, tail))
                and head >= 0 and tail >= 0 and head + tail < duration
                and _SILENT_LUFS <= lufs <= 100):
            return Track(path, duration, lufs, head, tail)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    return None


def _save_track(cache: Path, key: str, track: Track) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    data = [key, track.duration, track.lufs, track.cut_head, track.cut_tail]
    # Another process may be reading/writing this track. Publish complete files only.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(json.dumps(data, allow_nan=False).encode())
        os.replace(tmp, cache)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def measure_track(ff: FFmpeg, path: Path) -> Track:
    """Return EBU R128 loudness and default cuts. Cache failures never reject a track."""
    path = Path(path)
    try:
        cache = _music_cache(path)
        if cache is not None:
            key = _analysis_key(ff, path)
            track = _read_track(cache, key, path)
            if track is not None:
                return track
    except (OSError, ValueError, RuntimeError, AttributeError, TypeError):
        cache = None
    track = _measure_track(ff, path)
    if cache is not None:
        try:
            if _analysis_key(ff, path) == key:
                _save_track(cache, key, track)
        except (OSError, ValueError):
            pass
    return track


def plan_music(tracks: list[Track], duration_s: float, seed: int) -> MusicPlan:
    order = list(tracks)
    random.Random(seed).shuffle(order)
    chosen: list[Track] = []
    for t in order:
        if chosen and bed_length(chosen) >= duration_s:
            break
        chosen.append(t)
    return fill(MusicPlan(chosen, 0.0, 0.0, order[len(chosen):]), duration_s, seed)


def fill(plan: MusicPlan, need_s: float, seed: int) -> MusicPlan:
    """Lengthen the bed to need_s: first with the unused tracks of the pool, then by playing
    the tracks again, every pass in a new order and never one track twice in a row (unless
    it is the only one). A long video has more hours than a music folder."""
    tracks, pool = list(plan.tracks), list(plan.pool)
    while pool and bed_length(tracks) < need_s:
        tracks.append(pool.pop(0))
    distinct = list({t.path: t for t in tracks if effective(t) > 0}.values())
    passes = 0
    while distinct and bed_length(tracks) < need_s:
        passes += 1
        order = list(distinct)
        random.Random(seed + passes).shuffle(order)
        if len(order) > 1 and order[0].path == tracks[-1].path:
            order.append(order.pop(0))
        for t in order:
            if bed_length(tracks) >= need_s:
                break
            tracks.append(t)
    return recount(MusicPlan(tracks, 0.0, 0.0, pool), need_s)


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
    """Identity of a built music bed: track paths, durations, loudness, cuts and timing."""
    doc = {"tracks": [[str(t.path), round(t.duration, 6), round(t.lufs, 4),
                       round(t.cut_head, 3), round(t.cut_tail, 3), round(t.xfade, 3)]
                      for t in plan.tracks],
           "total": round(min(duration_s, plan.total_s), 6),
           "fade_end": None if fade_end_s is None else round(fade_end_s, 6),
           "v": 2}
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


def _track_chain(i: int, t: Track, start: float | None = None, end: float | None = None) -> str:
    """Resample, cut the ends and bring one input to the target loudness."""
    start = t.cut_head if start is None else start
    end = t.duration - t.cut_tail if end is None else end
    cut = ""
    if start > 0 or end < t.duration:
        cut = f"atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,"
    return (f"[{i}:a]aresample={spec.AUDIO_RATE},"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,{cut}"
            f"volume={spec.MUSIC_LUFS - t.lufs:.3f}dB[a{i}]")


def _join(prev: str, nxt: str, out: str, xfade: float) -> str:
    if xfade >= _MIN_XFADE_S:
        return f"[{prev}][{nxt}]acrossfade=d={xfade:.3f}:c1=tri:c2=tri[{out}]"
    return f"[{prev}][{nxt}]concat=n=2:v=0:a=1[{out}]"


def _filter_graph(plan: MusicPlan, out_len: float, fade_end: float | None = None) -> str:
    """fade_end: where the fade-out reaches silence (the video end); everything after it
    (the mux pad) is silent. Defaults to out_len."""
    parts = [_track_chain(i, t) for i, t in enumerate(plan.tracks)]
    prev = "a0"
    for i in range(1, len(plan.tracks)):
        parts.append(_join(prev, f"a{i}", f"x{i}",
                           join_xfade(plan.tracks[i - 1], plan.tracks[i])))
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


def build_join_preview(ff: FFmpeg, a: Track, b: Track, out: Path,
                       lead_s: float = spec.JOIN_PREVIEW_S) -> float:
    """Short audio file of the join a -> b exactly as the bed plays it (cuts, loudness,
    crossfade): the last lead_s of a into the first lead_s of b. Returns the time inside
    the file where b starts."""
    a_end = a.duration - a.cut_tail
    a_start = max(a.cut_head, a_end - lead_s)
    b_start = b.cut_head
    b_end = min(b.duration - b.cut_tail, b_start + lead_s)
    x = min(join_xfade(a, b), a_end - a_start, b_end - b_start)
    limit = 10 ** (spec.MUSIC_TRUE_PEAK / 20)
    graph = ";".join([_track_chain(0, a, a_start, a_end), _track_chain(1, b, b_start, b_end),
                      _join("a0", "a1", "j", x), f"[j]alimiter=limit={limit:.5f}:level=false[out]"])
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ff.run(["-i", str(a.path), "-i", str(b.path), "-filter_complex", graph, "-map", "[out]",
            "-c:a", spec.AUDIO_CODEC, "-b:a", "192k", "-ar", str(spec.AUDIO_RATE),
            "-ac", str(spec.AUDIO_CHANNELS), str(out)])
    return (a_end - a_start) - x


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
