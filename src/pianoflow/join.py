"""Join finished videos (minutes to many hours each) into one file.

In cut mode a video already in the format this machine's encoder writes is taken as it is: its
picture and sound are copied, which costs minutes and no quality. Any other video is encoded
once to that format first. The longest clip sets the frame size. Frame rate is selected
by total running time at each exact rate.

In dissolve mode each resumable part starts with the preceding clip's last frames
mixed into the new clip. Only two inputs are open at a time, even with long playlists.
The audio is mixed on the same frame grid, stored losslessly and encoded to AAC once.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Callable, Literal

from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .render import (HW_PIX_FMT, OUTPUT_COLOUR_ARGS, TO_8BIT, count_frames, detect_backend,
                     moov_reserve_bytes, output_encoder_args, write_concat_list)
from .spec import (AUDIO_BITRATE, AUDIO_CHANNELS, AUDIO_CODEC, AUDIO_RATE, OUT_BITRATE,
                   OUT_CODEC, OUT_HEIGHT, OUT_MAXRATE, OUT_PIX_FMT, OUT_PROFILE, OUT_WIDTH)

_OURS = (OUT_CODEC, OUT_PROFILE, OUT_PIX_FMT)   # what ffprobe says of a video the tool wrote

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
JoinBackend = Literal["vulkan", "cuda_cpu", "cpu"]
JOIN_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
MARGIN_BYTES = 2 * 2**30      # kept free on the output drive
JOIN_CHECK_S = 4.0            # seconds decoded on each side of a join after writing
ENCODE_WEIGHT = 12.0          # an encoded second costs about this many copied seconds
_MAX_BYTES_PER_S = 45_000_000 / 8 * 1.03 + 320_000 / 8
_MIX_BYTES_PER_S = _MAX_BYTES_PER_S + AUDIO_RATE * AUDIO_CHANNELS * 4


class JoinError(RuntimeError):
    """A join that cannot be done; the message is for the editor."""


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    size: int
    duration: float
    vcodec: str
    profile: str
    pix_fmt: str
    width: int
    height: int
    fps: Fraction
    vhash: str                 # hash of the decoder setup data: equal = same encoder setup
    acodec: str | None
    arate: int
    achannels: int
    ahash: str | None
    plain: bool                # picture first, then at most one sound track, nothing else
    stamp: tuple = ()
    video_duration: float = 0.0


@dataclass(frozen=True)
class Target:
    """What the encoder of this machine writes at this size and frame rate."""
    width: int
    height: int
    fps: Fraction
    vhash: str
    ahash: str
    chroma: str = "left"       # chroma position tag the encoder is given (see _pin_tags)


@dataclass(frozen=True)
class Mix:
    """A finished part excludes its outgoing overlap. Times are output frames."""
    frames: int
    start: int
    previous: VideoInfo | None
    tail_start: int
    overlap: int


@dataclass(frozen=True)
class Step:
    info: VideoInfo
    video: str                 # copy | encode
    audio: str                 # copy | encode | silence
    why: tuple[str, ...]       # for the editor: why the file is not taken as it is
    cached: Path | None = None
    mix: Mix | None = None

    @property
    def untouched(self) -> bool:
        return self.video == "copy" and self.audio == "copy" and self.info.plain

    def duration_s(self, target: Target) -> float:
        return float(self.mix.frames / target.fps) if self.mix else self.info.duration

    def space(self, target: Target) -> int:
        if self.mix:
            return int(self.duration_s(target) * _MIX_BYTES_PER_S)
        return int(self.info.duration * _MAX_BYTES_PER_S) if self.video == "encode" else self.info.size


@dataclass(frozen=True)
class JoinPlan:
    target: Target
    steps: list[Step]
    total_s: float
    encode_s: float
    out_bytes: int
    work_bytes: int
    transition_s: float = 0.0
    overlaps: tuple[float, ...] = ()


def _frac(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def _stamp(p: Path) -> tuple:
    s = p.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def probe(ff: FFmpeg, path: Path) -> VideoInfo:
    p = Path(path)
    try:
        stamp = _stamp(p)
        size = stamp[2]
    except OSError:
        raise JoinError(f"Không mở được file: {p}") from None
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-show_entries",
             "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,r_frame_rate,"
             "avg_frame_rate,sample_rate,channels,extradata_hash,duration:format=duration",
             "-show_data_hash", "md5", "-of", "json", str(p)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=300)
        if stamp != _stamp(p):
            raise JoinError(f"File thay đổi trong lúc kiểm tra: {p.name}. Hãy kiểm tra lại.")
        doc = json.loads(r.stdout or "{}")
        streams = doc.get("streams") or []
        duration = float((doc.get("format") or {}).get("duration") or 0.0)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise JoinError(f"Không đọc được file video: {p} ({e})") from e
    video = [s for s in streams if s.get("codec_type") == "video"]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        raise JoinError(f"File này không có hình, không ghép được: {p.name}")
    if duration <= 0:
        raise JoinError(f"Không đọc được độ dài của video: {p.name}")
    v, a = video[0], (audio[0] if audio else None)
    try:
        fps = Fraction(v.get("r_frame_rate") or "0/1")
        if fps <= 0:
            fps = Fraction(v.get("avg_frame_rate") or "0/1")
    except (ValueError, ZeroDivisionError):
        fps = Fraction(0)
    if fps <= 0:
        raise JoinError(f"Không đọc được tốc độ khung hình của video: {p.name}")
    plain = (len(streams) == 1 + bool(a) and int(v.get("index", -1)) == 0
             and (a is None or int(a.get("index", -1)) == 1))
    try:
        video_duration = float(v.get("duration") or 0)
    except (TypeError, ValueError):
        video_duration = 0.0
    return VideoInfo(
        path=p, size=size, duration=duration, vcodec=str(v.get("codec_name") or ""),
        profile=str(v.get("profile") or ""), pix_fmt=str(v.get("pix_fmt") or ""),
        width=int(v.get("width") or 0), height=int(v.get("height") or 0), fps=fps,
        vhash=str(v.get("extradata_hash") or ""),
        acodec=str(a.get("codec_name") or "") if a else None,
        arate=int(a.get("sample_rate") or 0) if a else 0,
        achannels=int(a.get("channels") or 0) if a else 0,
        ahash=str(a.get("extradata_hash") or "") if a else None, plain=plain, stamp=stamp,
        video_duration=video_duration if video_duration > 0 else 0.0)


def reference(infos: list[VideoInfo]) -> VideoInfo:
    """The joined video is always 3840x2160: a video of another size is brought to it
    (fitted inside, black bars where the shape differs). The frame rate with the most
    running time wins; ties favour the longest clip's rate."""
    longest = max(infos, key=lambda i: i.duration)
    durations: dict[Fraction, float] = {}
    for i in infos:
        durations[i.fps] = durations.get(i.fps, 0.0) + i.duration
    fps = max(durations, key=lambda f: (durations[f], f == longest.fps, f))
    matching = [i for i in infos if (i.width, i.height, i.fps) == (OUT_WIDTH, OUT_HEIGHT, fps)]
    if matching:
        return max(matching, key=lambda i: i.duration)
    # The encoder sample must not try to match setup data from another size or rate.
    return replace(longest, width=OUT_WIDTH, height=OUT_HEIGHT, fps=fps, vhash="", vcodec="")


def _video_why(i: VideoInfo, t: Target) -> list[str]:
    why = []
    if (i.width, i.height) != (t.width, t.height):
        why.append(f"khung hình {i.width}×{i.height}, cần {t.width}×{t.height}")
    if i.fps != t.fps:
        why.append(f"{float(i.fps):.3f} fps, cần {float(t.fps):.3f} fps")
    if (i.vcodec, i.profile, i.pix_fmt) != _OURS:
        why.append(f"hình mã hóa kiểu {i.vcodec or '?'} {i.profile} {i.pix_fmt}".strip()
                   + ", cần H.264 High 8-bit")
    elif not why and i.vhash != t.vhash:
        why.append("hình do phần mềm hoặc máy khác mã hóa (cùng H.264 nhưng khác thiết lập)")
    return why


def _audio_mode(i: VideoInfo, t: Target) -> tuple[str, list[str]]:
    if i.acodec is None:
        return "silence", ["không có tiếng: thêm một đường tiếng im lặng"]
    if (i.acodec, i.arate, i.achannels) != (AUDIO_CODEC, AUDIO_RATE, AUDIO_CHANNELS):
        return "encode", [f"tiếng {i.acodec} {i.arate} Hz {i.achannels} kênh, cần AAC "
                          f"{AUDIO_RATE} Hz {AUDIO_CHANNELS} kênh"]
    if i.ahash != t.ahash:
        return "encode", ["Thông số AAC cùng tần số và số kênh, nhưng cấu hình giải mã khác. "
                          "Cần mã hóa lại tiếng để ghép."]
    return "copy", []


def _plan_mix(infos: list[VideoInfo], target: Target, transition_s: float) -> JoinPlan:
    fps = target.fps
    frames = [round((i.video_duration or i.duration) * fps) for i in infos]
    wanted = round(transition_s * fps)
    # In a short middle clip, the incoming and outgoing dissolves must not overlap.
    fades = [min(wanted, a // 2, b // 2) for a, b in zip(frames, frames[1:])]
    if min(fades) < 2:
        raise JoinError("Video quá ngắn để chuyển cảnh. Hãy chọn cắt thẳng hoặc dùng đoạn dài hơn.")
    steps = []
    start = 0
    for k, i in enumerate(infos):
        overlap = fades[k-1] if k else 0
        duration = frames[k] - (fades[k] if k < len(fades) else 0)
        mix = Mix(duration, start, infos[k-1] if k else None,
                  frames[k-1] - overlap if k else 0, overlap)
        why = ["chuyển cảnh và hòa âm ở điểm nối"]
        if not i.acodec:
            why.append("nguồn không có tiếng, thêm khoảng lặng")
        steps.append(Step(i, "encode", "encode" if i.acodec else "silence", tuple(why), mix=mix))
        start += duration
    total = float(start / fps)
    return JoinPlan(target, steps, total, total, int(total * _MAX_BYTES_PER_S),
                    sum(st.space(target) for st in steps), transition_s,
                    tuple(float(n / fps) for n in fades))


def plan_join(infos: list[VideoInfo], target: Target, transition_s: float = 0.0) -> JoinPlan:
    if len(infos) < 2:
        raise JoinError("Cần ít nhất hai video để ghép.")
    if type(transition_s) not in (float, int) or transition_s not in (0, 0.5, 1):
        raise JoinError("Thời lượng chuyển cảnh không hợp lệ.")
    if transition_s:
        return _plan_mix(infos, target, transition_s)
    steps: list[Step] = []
    out_bytes = work_bytes = 0
    for i in infos:
        v_why = _video_why(i, target)
        audio, a_why = _audio_mode(i, target)
        why = [*v_why, *a_why]
        if not why and not i.plain:
            why.append("file có thêm đường dữ liệu khác: chép lại chỉ lấy hình và tiếng")
        st = Step(i, "encode" if v_why else "copy", audio, tuple(why))
        steps.append(st)
        size = st.space(target)
        out_bytes += size
        if not st.untouched:
            work_bytes += size
    return JoinPlan(target, steps, sum(i.duration for i in infos),
                    sum(s.info.duration for s in steps if s.video == "encode"),
                    out_bytes, work_bytes)


# ---------------------------------------------------------------- ffmpeg arguments

def _hw_init(backend: JoinBackend) -> list[str]:
    if backend == "vulkan":
        return ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
    if backend == "cuda_cpu":
        return ["-init_hw_device", "cuda=cu", "-filter_hw_device", "cu"]
    return []


# The encoder writes the frame's colour tags into its setup data (measured: the chroma
# position alone changes it). They are pinned, so that every source gives the same setup
# data and the results can be joined by copying. Most footage is "left"; a video rendered
# from footage without that tag is "unspecified".
CHROMA_TRY = ("left", "unspecified", "topleft")


def _pin_tags(chroma: str) -> str:
    return ("setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
            f":chroma_location={chroma}")


def _video_filter(size: tuple[int, int], t: Target, backend: JoinBackend) -> str:
    chain = []
    if size != (t.width, t.height):   # fit inside, black bars where the shape differs
        chain += [f"scale={t.width}:{t.height}:force_original_aspect_ratio=decrease",
                  f"pad={t.width}:{t.height}:(ow-iw)/2:(oh-ih)/2", "setsar=1"]
    if backend == "vulkan":
        chain.append(f"libplacebo=w={t.width}:h={t.height}:fps={_frac(t.fps)}:format={HW_PIX_FMT}"
                     ":colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv")
        chain.append(f"setparams=chroma_location={t.chroma}")
    elif backend == "cuda_cpu":
        chain += [f"fps={_frac(t.fps)}", TO_8BIT, _pin_tags(t.chroma), "hwupload_cuda"]
    else:
        chain += [f"fps={_frac(t.fps)}", TO_8BIT, _pin_tags(t.chroma)]
    return ",".join(chain)


def _video_encoder(backend: JoinBackend, fps: Fraction) -> list[str]:
    if backend == "cpu":   # no usable GPU encoder: slow, but the join still works
        return ["-c:v", "libx264", "-preset", "medium", "-b:v", OUT_BITRATE,
                "-maxrate", OUT_MAXRATE, "-bufsize", "90M", "-profile:v", "high",
                "-g", str(round(2 * fps)), "-x264-params", "log-level=error"]
    return output_encoder_args(backend, fps)


_AUDIO_ENCODE = ["-c:a", AUDIO_CODEC, "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE),
                 "-ac", str(AUDIO_CHANNELS)]


def _encode_tail(size: tuple[int, int], t: Target, backend: JoinBackend) -> list[str]:
    return ["-vf", _video_filter(size, t, backend), "-r", _frac(t.fps),
            *_video_encoder(backend, t.fps), *OUTPUT_COLOUR_ARGS]


def _mix_args(st: Step, t: Target, backend: JoinBackend, dst: Path) -> list[str]:
    m = st.mix
    assert m is not None
    args = _hw_init(backend)
    filters = []
    fps = t.fps

    def samples(n: int) -> int:
        return round(n * AUDIO_RATE / fps)

    def source(index: int, info: VideoInfo, frames: int, length: int, seek: int) -> None:
        if seek:
            args.extend(["-ss", f"{float(seek / fps):.8f}"])
        args.extend(["-t", f"{float(frames / fps) + 0.25:.8f}", "-i", str(info.path)])
        # xfade accepts software video on CPU/NVENC and Vulkan frames on Vulkan.
        chain = _video_filter((info.width, info.height), t,
                              "vulkan" if backend == "vulkan" else "cpu")
        filters.append(f"[{index}:v:0]setpts=PTS-STARTPTS,{chain},setsar=1,"
                       f"tpad=stop_mode=clone:stop=2,trim=end_frame={frames},"
                       f"settb={_frac(1 / fps)},setpts=N[v{index}]")
        audio = (f"[{index}:a:0]aresample={AUDIO_RATE}:first_pts=0" if info.acodec
                 else f"anullsrc=r={AUDIO_RATE}:cl=stereo")
        filters.append(f"{audio},aformat=sample_fmts=fltp:channel_layouts=stereo,"
                       f"apad=whole_len={length},atrim=end_sample={length},asetpts=N/SR/TB[a{index}]")

    # Round absolute boundaries, not clip durations, to avoid accumulating
    # sub-sample timing errors on long 23.976 and 29.97 fps playlists.
    audio_len = samples(m.start + m.frames) - samples(m.start)
    source(0, st.info, m.frames, audio_len, 0)
    video, sound = "v0", "a0"
    if m.previous:
        fade_samples = samples(m.start + m.overlap) - samples(m.start)
        source(1, m.previous, m.overlap, fade_samples, m.tail_start)
        xf = "xfade_vulkan" if backend == "vulkan" else "xfade"
        filters.append(f"[v1][v0]{xf}=transition=fade:duration={float(m.overlap / fps):.8f}:offset=0[vx]")
        filters.append(f"[a1][a0]acrossfade=ns={fade_samples}:c1=tri:c2=tri[ax]")
        video, sound = "vx", "ax"
    tail = {"vulkan": f"setparams=chroma_location={t.chroma}",
            "cuda_cpu": f"{TO_8BIT},{_pin_tags(t.chroma)},hwupload_cuda",
            "cpu": f"{TO_8BIT},{_pin_tags(t.chroma)}"}[backend]
    filters.append(f"[{video}]trim=end_frame={m.frames},setpts=N,{tail}[picture]")
    # ALAC in each part has no AAC priming/padding. The final mux transcodes
    # the continuous audio stream once, retaining video by stream copy.
    return [*args, "-filter_complex", ";".join(filters), "-map", "[picture]", "-map", f"[{sound}]",
            "-r", _frac(fps), *_video_encoder(backend, fps), *OUTPUT_COLOUR_ARGS,
            "-c:a", "alac", "-sample_fmt", "s32p", "-ar", str(AUDIO_RATE), "-ac", "2",
            "-movie_timescale", str(fps.numerator), "-map_metadata", "-1", "-f", "mp4", str(dst)]


def step_args(st: Step, t: Target, backend: JoinBackend, dst: Path) -> list[str]:
    """One file brought to the target format: only what differs is encoded."""
    if st.mix:
        return _mix_args(st, t, backend, dst)
    i = st.info
    args = _hw_init(backend) if st.video == "encode" else []
    args += ["-i", str(i.path)]
    if st.audio == "silence":
        args += ["-f", "lavfi", "-t", f"{i.duration:.6f}", "-i",
                 f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
    args += ["-map", "0:v:0", "-map", "1:a:0" if st.audio == "silence" else "0:a:0"]
    args += _encode_tail((i.width, i.height), t, backend) if st.video == "encode" \
        else ["-c:v", "copy"]
    args += ["-c:a", "copy"] if st.audio == "copy" else _AUDIO_ENCODE
    return [*args, "-map_metadata", "-1", "-f", "mp4", str(dst)]


def _sample(ff: FFmpeg, backend: JoinBackend, t: Target, workdir: Path) -> Target:
    """One second encoded the way a file is brought to ``t``: what the encoder writes."""
    sample = _temporary(Path(workdir), ".mp4")
    try:
        ff.run([*_hw_init(backend), "-f", "lavfi", "-t", "1", "-i",
                f"color=c=black:s={t.width}x{t.height}:r={_frac(t.fps)}",
                "-f", "lavfi", "-t", "1", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo",
                "-map", "0:v:0", "-map", "1:a:0",
                *_encode_tail((t.width, t.height), t, backend), *_AUDIO_ENCODE,
                "-map_metadata", "-1", "-f", "mp4", str(sample)])
        got = probe(ff, sample)
    except FFmpegError as e:
        raise JoinError("Máy này không mã hóa thử được video ở khung hình "
                        f"{t.width}×{t.height}: {e}\n{e.stderr_tail}") from e
    finally:
        _unlink(sample)
    return Target(t.width, t.height, t.fps, got.vhash, got.ahash or "", t.chroma)


def standard(ff: FFmpeg, backend: JoinBackend, ref: VideoInfo, workdir: Path) -> Target:
    """What this machine's encoder writes at the reference's size and frame rate: a video
    with the same setup data can be joined to the encoder's output by copying. When the
    reference is such a video, the chroma tag it was made with is found by trying."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    ours = (ref.vcodec, ref.profile, ref.pix_fmt) == _OURS
    first: Target | None = None
    for chroma in CHROMA_TRY:
        got = _sample(ff, backend, Target(ref.width, ref.height, ref.fps, "", "", chroma), workdir)
        first = first or got
        if not ours or got.vhash == ref.vhash:
            return got
    return first


# ---------------------------------------------------------------- the join itself

def _unlink(p: Path) -> None:
    try:
        Path(p).unlink()
    except OSError:
        pass


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.samefile(b):
            return True
    except OSError:
        pass
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def _drive(p: Path) -> str:
    return os.path.splitdrive(str(Path(p).resolve()))[0].upper() or "/"


def _free(p: Path) -> int:
    p = Path(p).resolve()
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(p).free


def check_room(plan: JoinPlan, out: Path, workdir: Path) -> None:
    need: dict[str, list] = {}
    for path, size in ((Path(out).parent, plan.out_bytes + MARGIN_BYTES),
                       (Path(workdir), plan.work_bytes)):
        row = need.setdefault(_drive(path), [path, 0])
        row[1] += size
    for drive, (path, size) in need.items():
        free = _free(path)
        if free < size:
            raise JoinError(f"Không đủ dung lượng trên ổ {drive}: cần khoảng "
                            f"{size / 1e9:.0f} GB, hiện còn {free / 1e9:.0f} GB.")


def _fits(got: VideoInfo, st: Step, t: Target) -> bool:
    if st.mix:
        return (got.vhash == t.vhash and got.acodec == "alac" and got.plain
                and (got.width, got.height, got.fps) == (t.width, t.height, t.fps)
                and (got.arate, got.achannels) == (AUDIO_RATE, AUDIO_CHANNELS)
                and abs(got.duration - st.duration_s(t)) < 0.05)
    return (got.vhash == t.vhash and got.ahash == t.ahash and got.plain
            and (got.width, got.height, got.fps) == (t.width, t.height, t.fps)
            and abs(got.duration - st.info.duration) <= 0.5)


def _temporary(folder: Path, suffix: str, prefix: str = "hm-") -> Path:
    fd, name = tempfile.mkstemp(dir=folder, prefix=prefix, suffix=suffix)
    os.close(fd)
    return Path(name)


KEY_CACHE_MAX = 512


def _source_key(st: Step, t: Target, backend: JoinBackend,
                cache: dict[tuple, str] | None = None) -> str:
    """Match the source, not its playlist position. Bound reads on large NAS files.

    cache (the app's repeated checks while the editor types): keys already computed for
    the same file, stamp and encode settings are reused instead of reading the file
    again. The join itself passes none, so it always samples the file."""
    i = st.info
    path = i.path
    try:
        stamp = _stamp(path)
        if i.stamp and stamp != i.stamp:
            raise JoinError(f"Video nguồn đã thay đổi: {path.name}. Hãy kiểm tra lại.")
        args = step_args(st, t, backend, Path("output.mp4"))[:-1]
        fields = [1, str(path.resolve()), stamp, t.vhash, t.ahash, t.chroma, backend, args]
        prev_key = ""
        if st.mix and st.mix.previous:
            # The incoming dissolve depends on the preceding original as well.
            prev = replace(st, info=st.mix.previous, mix=None)
            prev_key = _source_key(prev, t, backend, cache)
        memo = (json.dumps(fields, ensure_ascii=True), prev_key)
        if cache is not None and memo in cache:
            return cache[memo]
        key = hashlib.sha256(memo[0].encode())
        if prev_key:
            key.update(prev_key.encode())
        # Detect replacements even if a copy retained the timestamp and size.
        block = 128 * 1024
        with path.open("rb") as f:
            for pos in sorted({0, max(0, (i.size-block)//2), max(0, i.size-block)}):
                f.seek(pos)
                key.update(f.read(block))
        digest = key.hexdigest()[:32]
        if cache is not None:
            if len(cache) >= KEY_CACHE_MAX:
                cache.clear()
            cache[memo] = digest
        return digest
    except OSError as e:
        raise JoinError(f"Không đọc được nguồn {path}: {e}") from e


def _cached(ff: FFmpeg, workdir: Path, key: str, st: Step, target: Target,
            protected: set[Path]) -> Path | None:
    # Only an encoder that completed and passed validation creates the receipt.
    # Never infer provenance from legacy chuan-NN.mp4 files or decoder tags alone.
    for receipt in workdir.glob(f"hm-{key}-*.json"):
        dst = receipt.with_suffix(".mp4")
        try:
            if (receipt.is_symlink() or dst.is_symlink() or dst.resolve() in protected
                    or receipt.resolve() in protected or receipt.stat().st_size > 1024):
                continue
            data = json.loads(receipt.read_text(encoding="utf-8"))
            if data == {"source": key, "file": list(_stamp(dst))} and _fits(probe(ff, dst), st, target):
                return dst
        except (OSError, ValueError, JoinError):
            continue
    return None


def resume_plan(ff: FFmpeg, plan: JoinPlan, out: Path, workdir: Path,
                backend: JoinBackend, key_cache: dict[tuple, str] | None = None) -> JoinPlan:
    """Recompute from the inputs so repeat checks never subtract the same clip twice.
    key_cache: see _source_key (only the app's checks pass one)."""
    t = plan.target
    base = plan_join([s.info for s in plan.steps], t, plan.transition_s)
    if not workdir.is_dir():
        return base
    protected = {out.resolve(), *(s.info.path.resolve() for s in base.steps)}
    steps = []
    need = base.work_bytes
    for st in base.steps:
        if not st.untouched:
            dst = _cached(ff, workdir, _source_key(st, t, backend, key_cache), st, t, protected)
            if dst:
                need -= st.space(t)
                st = replace(st, cached=dst)
        steps.append(st)
    return replace(base, steps=steps, work_bytes=need, encode_s=sum(
        s.duration_s(t) for s in steps if not s.cached and s.video == "encode"))


def join(ff: FFmpeg, plan: JoinPlan, out: Path, workdir: Path, backend: JoinBackend, *,
         on_progress: Callable[[float, str], None] | None = None,
         cancel: threading.Event | None = None, overwrite: bool = False) -> None:
    """Write the joined video to ``out``. Files brought to the target format are kept in
    ``workdir`` until the join is done, so a stopped join does not encode them again."""
    out, workdir, t = Path(out), Path(workdir), plan.target
    if any(_same_file(out, s.info.path) for s in plan.steps):
        raise JoinError("File xuất trùng với một video nguồn. Hãy chọn tên file xuất khác.")
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    original = _stamp(out) if out.exists() else None
    if original is not None and not overwrite:
        raise JoinError("File xuất đã tồn tại. Hãy xác nhận ghi đè hoặc chọn tên khác.")
    plan = resume_plan(ff, plan, out, workdir, backend)
    check_room(plan, out, workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)

    def cost(st: Step) -> float:
        if st.untouched or st.cached:
            return 0.0
        return st.duration_s(t) * (ENCODE_WEIGHT if st.video == "encode" else 1.0)

    n = len(plan.steps)
    check_cost = 2 * JOIN_CHECK_S * n
    total = sum(cost(s) for s in plan.steps) + plan.total_s + check_cost
    done = 0.0

    def tell(frac_of: float, part: float, msg: str) -> None:
        if on_progress:
            on_progress(min(0.999, (done + part * frac_of) / total), msg)

    parts: list[Path] = []
    owned: set[Path] = set()
    for k, st in enumerate(plan.steps):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if st.untouched:
            parts.append(st.info.path)
            continue
        if st.cached:
            tell(0, 0, f"Dùng lại đoạn đã kiểm tra: {st.info.path.name}")
            parts.append(st.cached)
            owned.add(st.cached)
            continue
        key = _source_key(st, t, backend)
        dst = _temporary(workdir, ".mp4", f"hm-{key}-")
        verb = "Đang mã hóa lại" if st.video == "encode" else "Đang chép lại"
        if st.mix:
            verb = "Đang dựng chuyển cảnh và âm thanh cho"
        msg = f"{verb} {st.info.path.name} ({k + 1}/{n})"
        try:
            ff.run(step_args(st, t, backend, dst), duration_s=st.duration_s(t),
                   on_progress=lambda f, c=cost(st), m=msg: tell(f, c, m), cancel=cancel)
            if _source_key(st, t, backend) != key:
                raise JoinError(f"Video nguồn đã thay đổi lúc mã hóa: {st.info.path.name}.")
            if st.mix and count_frames(ff, dst) != st.mix.frames:
                raise JoinError(f"Số khung hình của đoạn ghép không khớp: {st.info.path.name}.")
            if not _fits(probe(ff, dst), st, t):
                raise JoinError(f"{st.info.path.name} sau khi mã hóa lại vẫn không khớp định "
                                "dạng với các video còn lại, không ghép được.")
            with dst.with_suffix(".json").open("x", encoding="utf-8") as receipt:
                json.dump({"source": key, "file": _stamp(dst)}, receipt)
            owned.add(dst)
        except FFmpegError as e:
            raise JoinError(f"Không chuẩn hóa được {st.info.path.name}: {e}\n"
                            f"{e.stderr_tail}") from e
        finally:
            if dst not in owned:
                _unlink(dst)
        done += cost(st)
        parts.append(dst)

    if cancel is not None and cancel.is_set():
        raise Cancelled()
    part = _temporary(out.parent, ".mp4")
    lst = None
    msg = f"Đang ghép {n} video thành một file"

    def copying(f: float) -> None:
        tell(f, plan.total_s, msg)

    try:
        lst = _temporary(workdir, ".txt")
        write_concat_list(parts, lst)
        codecs = (["-c:v", "copy", "-af", "asetpts=N/SR/TB", *_AUDIO_ENCODE]
                  if plan.transition_s else ["-c", "copy"])
        base = ["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0",
                *codecs, "-map_metadata", "-1"]
        try:
            # room for the index at the start: the file is written once (see render)
            reserve = moov_reserve_bytes(round(plan.total_s * t.fps), plan.total_s)
            ff.run([*base, "-moov_size", str(reserve), str(part)], duration_s=plan.total_s,
                   on_progress=copying, cancel=cancel)
        except FFmpegError as e:
            if "moov" not in (e.stderr_tail or "").lower():
                raise
            ff.run([*base, "-movflags", "+faststart", str(part)], duration_s=plan.total_s,
                   on_progress=copying, cancel=cancel)
        done += plan.total_s
        _check(ff, plan, part, lambda f: tell(f, check_cost, "Đang kiểm tra các chỗ nối"), cancel)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if any(s.info.stamp and _stamp(s.info.path) != s.info.stamp for s in plan.steps):
            raise JoinError("Video nguồn đã thay đổi trong khi ghép. Hãy kiểm tra lại.")
        if original is None:
            # Windows rename refuses to overwrite a file created during a long encode.
            if os.name == "nt":
                os.rename(part, out)
            else:
                os.link(part, out)
        elif not out.exists() or _stamp(out) != original:
            raise JoinError("File đích đã thay đổi trong khi ghép. Hãy chọn tên khác.")
        else:
            os.replace(part, out)
    except FFmpegError as e:
        raise JoinError(f"Lỗi khi ghép các video: {e}\n{e.stderr_tail}") from e
    finally:
        _unlink(part)
        if lst:
            _unlink(lst)
    for dst in owned:
        _unlink(dst.with_suffix(".json"))
        _unlink(dst)
    try:
        workdir.rmdir()
    except OSError:
        pass  # Other projects, older versions and user files are never recursively removed.
    if on_progress:
        on_progress(1.0, "Xong")


def _check(ff: FFmpeg, plan: JoinPlan, path: Path, on_progress: Callable[[float], None],
           cancel: threading.Event | None) -> None:
    """The written file has the expected length and decodes cleanly across every join."""
    got = probe(ff, path)
    slack = 0.5 + 0.2 * len(plan.steps)
    if plan.transition_s:
        slack = max(0.05, 1 / float(plan.target.fps))
        if (got.acodec != AUDIO_CODEC or got.arate != AUDIO_RATE or got.achannels != AUDIO_CHANNELS
                or count_frames(ff, path) != round(plan.total_s * plan.target.fps)):
            raise JoinError("File ghép thiếu âm thanh hoặc sai số khung hình. Hãy kiểm tra các nguồn.")
    if abs(got.duration - plan.total_s) > slack:
        raise JoinError(f"File ghép dài {got.duration:.1f} giây, phải là {plan.total_s:.1f} giây. "
                        "Có video nguồn bị hỏng hoặc bị đổi trong lúc ghép.")
    at = 0.0
    joins = []
    for k, st in enumerate(plan.steps[:-1]):
        at += st.duration_s(plan.target)
        joins.append(at + (plan.overlaps[k] / 2 if plan.overlaps else 0.0))
    for k, at in enumerate(joins):
        start = max(0.0, at - JOIN_CHECK_S)
        err = ff.run(["-v", "error", "-ss", f"{start:.3f}", "-t", f"{2 * JOIN_CHECK_S:.3f}",
                      "-i", str(path), "-f", "null", "-"], cancel=cancel)
        if err.strip():
            raise JoinError(f"Chỗ nối thứ {k + 1} (khoảng giây {at:.0f}) không giải mã sạch:\n"
                            + "\n".join(err.strip().splitlines()[-3:]))
        on_progress((k + 1) / len(joins))


def pick_target(ff: FFmpeg, ref: VideoInfo, workdir: Path,
                forced: str | None = None) -> tuple[JoinBackend, Target]:
    """The encoder this machine can use for the join (GPU first, CPU as the last resort)
    and what it writes at the reference's size and frame rate."""
    if forced:
        order = [forced]
    else:
        order = list(dict.fromkeys([detect_backend(ff, None), "cuda_cpu", "cpu"]))
    last: JoinError | None = None
    for backend in order:
        try:
            return backend, standard(ff, backend, ref, workdir)
        except JoinError as e:
            last = e
    raise last or JoinError("Không tìm được bộ mã hóa nào dùng được trên máy này.")
