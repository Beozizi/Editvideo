"""Join finished videos (minutes to many hours each) into one file.

A video that is already in the format this machine's encoder writes is taken as it is: its
picture and sound are copied, which costs minutes and no quality. Any other video is encoded
once to that format first (the beauty part made in another program, say). The longest video
sets picture size and frame rate, so the big one is the one that is never encoded again.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Literal

from .ffmpeg import Cancelled, FFmpeg, FFmpegError
from .render import (OUTPUT_COLOUR_ARGS, detect_backend, moov_reserve_bytes, output_encoder_args,
                     write_concat_list)
from .spec import (AUDIO_BITRATE, AUDIO_CHANNELS, AUDIO_CODEC, AUDIO_RATE, OUT_BITRATE,
                   OUT_MAXRATE)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
JoinBackend = Literal["vulkan", "cuda_cpu", "cpu"]
JOIN_EXT = {".mp4", ".mov", ".m4v", ".mkv"}
MARGIN_BYTES = 2 * 2**30      # kept free on the output drive
JOIN_CHECK_S = 4.0            # seconds decoded on each side of a join after writing
ENCODE_WEIGHT = 12.0          # an encoded second costs about this many copied seconds
_MAX_BYTES_PER_S = 45_000_000 / 8 * 1.03 + 320_000 / 8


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
class Step:
    info: VideoInfo
    video: str                 # copy | encode
    audio: str                 # copy | encode | silence
    why: tuple[str, ...]       # for the editor: why the file is not taken as it is

    @property
    def untouched(self) -> bool:
        return self.video == "copy" and self.audio == "copy" and self.info.plain


@dataclass(frozen=True)
class JoinPlan:
    target: Target
    steps: list[Step]
    total_s: float
    encode_s: float
    out_bytes: int
    work_bytes: int


def _frac(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def probe(ff: FFmpeg, path: Path) -> VideoInfo:
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        raise JoinError(f"Không mở được file: {p}") from None
    try:
        r = subprocess.run(
            [str(ff.ffprobe), "-v", "error", "-show_entries",
             "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,r_frame_rate,"
             "avg_frame_rate,sample_rate,channels,extradata_hash:format=duration",
             "-show_data_hash", "md5", "-of", "json", str(p)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=_NO_WINDOW, timeout=300)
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
    return VideoInfo(
        path=p, size=size, duration=duration, vcodec=str(v.get("codec_name") or ""),
        profile=str(v.get("profile") or ""), pix_fmt=str(v.get("pix_fmt") or ""),
        width=int(v.get("width") or 0), height=int(v.get("height") or 0), fps=fps,
        vhash=str(v.get("extradata_hash") or ""),
        acodec=str(a.get("codec_name") or "") if a else None,
        arate=int(a.get("sample_rate") or 0) if a else 0,
        achannels=int(a.get("channels") or 0) if a else 0,
        ahash=str(a.get("extradata_hash") or "") if a else None, plain=plain)


def reference(infos: list[VideoInfo]) -> VideoInfo:
    """The longest video: the others are brought to its picture size and frame rate."""
    return max(infos, key=lambda i: i.duration)


def _video_why(i: VideoInfo, t: Target) -> list[str]:
    why = []
    if (i.width, i.height) != (t.width, t.height):
        why.append(f"khung hình {i.width}×{i.height}, cần {t.width}×{t.height}")
    if i.fps != t.fps:
        why.append(f"{float(i.fps):.3f} fps, cần {float(t.fps):.3f} fps")
    if (i.vcodec, i.profile, i.pix_fmt) != ("hevc", "Main 10", "yuv420p10le"):
        why.append(f"hình mã hóa kiểu {i.vcodec or '?'} {i.profile}".strip() + ", cần HEVC 10-bit")
    elif not why and i.vhash != t.vhash:
        why.append("hình do phần mềm hoặc máy khác mã hóa (cùng HEVC 10-bit nhưng khác thiết lập)")
    return why


def _audio_mode(i: VideoInfo, t: Target) -> tuple[str, list[str]]:
    if i.acodec is None:
        return "silence", ["không có tiếng: thêm một đường tiếng im lặng"]
    if (i.acodec, i.arate, i.achannels) != (AUDIO_CODEC, AUDIO_RATE, AUDIO_CHANNELS) \
            or i.ahash != t.ahash:
        return "encode", [f"tiếng {i.acodec} {i.arate} Hz {i.achannels} kênh, cần AAC "
                          f"{AUDIO_RATE} Hz {AUDIO_CHANNELS} kênh"]
    return "copy", []


def plan_join(infos: list[VideoInfo], target: Target) -> JoinPlan:
    if len(infos) < 2:
        raise JoinError("Cần ít nhất hai video để ghép.")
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
        size = int(i.duration * _MAX_BYTES_PER_S) if st.video == "encode" else i.size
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
        chain.append(f"libplacebo=w={t.width}:h={t.height}:fps={_frac(t.fps)}:format=p010le"
                     ":colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv")
        chain.append(f"setparams=chroma_location={t.chroma}")
    elif backend == "cuda_cpu":
        chain += [f"fps={_frac(t.fps)}", "format=p010le", _pin_tags(t.chroma), "hwupload_cuda"]
    else:
        chain += [f"fps={_frac(t.fps)}", "format=yuv420p10le", _pin_tags(t.chroma)]
    return ",".join(chain)


def _video_encoder(backend: JoinBackend, fps: Fraction) -> list[str]:
    if backend == "cpu":   # no usable GPU encoder: slow, but the join still works
        return ["-c:v", "libx265", "-preset", "medium", "-b:v", OUT_BITRATE,
                "-maxrate", OUT_MAXRATE, "-bufsize", "90M", "-profile:v", "main10",
                "-g", str(round(2 * fps)), "-x265-params", "log-level=error:info=0", "-tag:v", "hev1"]
    return output_encoder_args(backend, fps)


_AUDIO_ENCODE = ["-c:a", AUDIO_CODEC, "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE),
                 "-ac", str(AUDIO_CHANNELS)]


def _encode_tail(size: tuple[int, int], t: Target, backend: JoinBackend) -> list[str]:
    return ["-vf", _video_filter(size, t, backend), "-r", _frac(t.fps),
            *_video_encoder(backend, t.fps), *OUTPUT_COLOUR_ARGS]


def step_args(st: Step, t: Target, backend: JoinBackend, dst: Path) -> list[str]:
    """One file brought to the target format: only what differs is encoded."""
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
    sample = Path(workdir) / "_mau-chuan.mp4"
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
    ours = (ref.vcodec, ref.profile, ref.pix_fmt) == ("hevc", "Main 10", "yuv420p10le")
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
    return (got.vhash == t.vhash and got.ahash == t.ahash and got.plain
            and (got.width, got.height, got.fps) == (t.width, t.height, t.fps)
            and abs(got.duration - st.info.duration) <= 0.5)


def join(ff: FFmpeg, plan: JoinPlan, out: Path, workdir: Path, backend: JoinBackend, *,
         on_progress: Callable[[float, str], None] | None = None,
         cancel: threading.Event | None = None) -> None:
    """Write the joined video to ``out``. Files brought to the target format are kept in
    ``workdir`` until the join is done, so a stopped join does not encode them again."""
    out, workdir, t = Path(out), Path(workdir), plan.target
    if any(_same_file(out, s.info.path) for s in plan.steps):
        raise JoinError("File xuất trùng với một video nguồn. Hãy chọn tên file xuất khác.")
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    workdir.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)

    def cost(st: Step) -> float:
        if st.untouched:
            return 0.0
        return st.info.duration * (ENCODE_WEIGHT if st.video == "encode" else 1.0)

    n = len(plan.steps)
    check_cost = 2 * JOIN_CHECK_S * n
    total = sum(cost(s) for s in plan.steps) + plan.total_s + check_cost
    done = 0.0

    def tell(frac_of: float, part: float, msg: str) -> None:
        if on_progress:
            on_progress(min(0.999, (done + part * frac_of) / total), msg)

    parts: list[Path] = []
    for k, st in enumerate(plan.steps):
        if st.untouched:
            parts.append(st.info.path)
            continue
        dst = workdir / f"chuan-{k + 1:02d}.mp4"
        verb = "Đang mã hóa lại" if st.video == "encode" else "Đang chép lại"
        msg = f"{verb} {st.info.path.name} ({k + 1}/{n})"
        reuse = False
        if dst.is_file():
            try:
                reuse = _fits(probe(ff, dst), st, t)
            except JoinError:
                reuse = False
        if not reuse:
            part = dst.with_name(dst.stem + ".part.mp4")
            _unlink(part)
            try:
                ff.run(step_args(st, t, backend, part), duration_s=st.info.duration,
                       on_progress=lambda f, c=cost(st), m=msg: tell(f, c, m), cancel=cancel)
                os.replace(part, dst)
            except FFmpegError as e:
                raise JoinError(f"Không chuẩn hóa được {st.info.path.name}: {e}\n"
                                f"{e.stderr_tail}") from e
            finally:
                _unlink(part)
            if not _fits(probe(ff, dst), st, t):
                raise JoinError(f"{st.info.path.name} sau khi mã hóa lại vẫn không khớp định "
                                "dạng với các video còn lại, không ghép được.")
        done += cost(st)
        parts.append(dst)

    lst = workdir / "ghep.txt"
    write_concat_list(parts, lst)
    part = out.with_name(out.stem + ".part.mp4")
    _unlink(part)
    base = ["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0",
            "-c", "copy", "-map_metadata", "-1"]
    msg = f"Đang ghép {n} video thành một file"

    def copying(f: float) -> None:
        tell(f, plan.total_s, msg)

    try:
        try:
            # room for the index at the start: the file is written once (see render)
            reserve = moov_reserve_bytes(round(plan.total_s * t.fps), plan.total_s)
            ff.run([*base, "-moov_size", str(reserve), str(part)], duration_s=plan.total_s,
                   on_progress=copying, cancel=cancel)
        except FFmpegError as e:
            if "moov" not in (e.stderr_tail or "").lower():
                raise
            _unlink(part)
            ff.run([*base, "-movflags", "+faststart", str(part)], duration_s=plan.total_s,
                   on_progress=copying, cancel=cancel)
        done += plan.total_s
        _check(ff, plan, part, lambda f: tell(f, check_cost, "Đang kiểm tra các chỗ nối"), cancel)
        os.replace(part, out)
    except FFmpegError as e:
        raise JoinError(f"Lỗi khi ghép các video: {e}\n{e.stderr_tail}") from e
    finally:
        _unlink(part)
    shutil.rmtree(workdir, ignore_errors=True)
    if on_progress:
        on_progress(1.0, "Xong")


def _check(ff: FFmpeg, plan: JoinPlan, path: Path, on_progress: Callable[[float], None],
           cancel: threading.Event | None) -> None:
    """The written file has the expected length and decodes cleanly across every join."""
    got = probe(ff, path)
    slack = 0.5 + 0.2 * len(plan.steps)
    if abs(got.duration - plan.total_s) > slack:
        raise JoinError(f"File ghép dài {got.duration:.1f} giây, phải là {plan.total_s:.1f} giây. "
                        "Có video nguồn bị hỏng hoặc bị đổi trong lúc ghép.")
    at = 0.0
    joins = []
    for st in plan.steps[:-1]:
        at += st.info.duration
        joins.append(at)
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
