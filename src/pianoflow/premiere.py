"""Read a timeline an editor changed in Premiere (File > Export > Final Cut Pro XML) and
turn it back into a plan the GPU render can build.

How Premiere writes a track (seen in a real export, 2026-12-06): clipitems and
transitionitems in timeline order; a clipitem next to a transition has start/end -1 and
its real extent reaches to the far side of that transition, with in/out covering the same
extent. All clip timing is in the sequence frame rate. A stereo music clip is a linked
pair of clipitems on two audio tracks.

What the render can build, and therefore what is accepted: one video track of clips that
follow each other without holes, every cut becoming the standard dissolve; one row of
music clips that follow each other without holes, each join with its own crossfade.
Anything else (speed changes, holes, a second video track, unknown files) is reported as
a list of problems and nothing is built.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from typing import Callable
from urllib.parse import unquote

from . import music
from .catalog import ClipRecord
from .planner import Plan, PlanItem, PlanRequest, item_for, timeline_length
from .review import refresh
from .spec import AUDIO_EXT, VIDEO_EXT

TAIL_SAFETY_S = 0.1                 # never ask for the very last frames of a clip
PROBLEMS_MAX = 25


class ImportProblems(ValueError):
    """The timeline cannot be built as it is; ``problems`` lists why (Vietnamese)."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        more = len(problems) - PROBLEMS_MAX
        shown = problems[:PROBLEMS_MAX] + ([f"... và {more} chỗ khác."] if more > 0 else [])
        super().__init__("\n".join(f"- {p}" for p in shown))


@dataclass
class Use:
    """One clip on a track. Frames are in the sequence rate. start/end: the whole extent
    on the timeline (transition handles included); cut_in/cut_out: the cut points."""
    name: str
    path: str
    start: int
    end: int
    src_in: int
    src_out: int
    cut_in: int
    cut_out: int
    level: float = 1.0


@dataclass
class Timeline:
    name: str
    fps: Fraction
    video: list[Use] = field(default_factory=list)
    music: list[Use] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _tc(frames: int, fps: Fraction) -> str:
    s = int(frames / fps)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def path_from_url(url: str) -> str:
    """file://localhost/Y%3a/a%20b.mov -> Y:/a b.mov ; file://host/share/x -> //host/share/x."""
    u = unquote(url.strip())
    if u.startswith("file://localhost/"):
        return u[len("file://localhost/"):]
    if u.startswith("file:///"):
        return u[len("file:///"):]
    if u.startswith("file://"):
        return "//" + u[len("file://"):]
    return u


def _int(el: ET.Element, tag: str, default: int = -1) -> int:
    try:
        return int(float(el.findtext(tag, "")))
    except ValueError:
        return default


def _fps(el: ET.Element) -> Fraction:
    tb = _int(el, "rate/timebase", 0)
    if tb <= 0:
        raise ImportProblems(["File XML không ghi tốc độ khung hình của sequence."])
    ntsc = (el.findtext("rate/ntsc") or "").strip().upper() == "TRUE"
    return Fraction(tb * 1000, 1001) if ntsc else Fraction(tb)


def _cut_of(tr: ET.Element) -> int:
    start, end = _int(tr, "start"), _int(tr, "end")
    align = (tr.findtext("alignment") or "center").strip().lower()
    if align.startswith("start"):
        return start
    if align.startswith("end"):
        return end
    return start + (end - start) // 2


def _read_track(track: ET.Element, files: dict[str, tuple[str, str]], fps: Fraction,
                label: str, problems: list[str]) -> list[Use]:
    kids = [c for c in track if c.tag in ("clipitem", "transitionitem")]
    uses: list[Use] = []
    for k, c in enumerate(kids):
        if c.tag != "clipitem":
            sides = [kids[j].tag == "clipitem" for j in (k - 1, k + 1) if 0 <= j < len(kids)]
            if len(sides) < 2 or not all(sides):
                problems.append(f"{label}: chuyển cảnh mờ từ/đến màn hình đen tại "
                                f"{_tc(_int(c, 'start'), fps)} chưa dựng được. Hãy bỏ nó đi.")
            continue
        fel = c.find("file")
        fid = fel.get("id", "") if fel is not None else ""
        name, path = files.get(fid, (c.findtext("name") or "", ""))
        prev = kids[k - 1] if k and kids[k - 1].tag == "transitionitem" else None
        nxt = kids[k + 1] if k + 1 < len(kids) and kids[k + 1].tag == "transitionitem" else None
        start, end = _int(c, "start"), _int(c, "end")
        if start < 0 and prev is not None:
            start = _int(prev, "start")
        if end < 0 and nxt is not None:
            end = _int(nxt, "end")
        src_in, src_out = _int(c, "in"), _int(c, "out")
        if start < 0 or end <= start or src_in < 0 or src_out <= src_in:
            problems.append(f"{label}: không đọc được vị trí của clip “{name}”.")
            continue
        where = f"{label} tại {_tc(start, fps)}, “{name}”"
        if (c.findtext("enabled") or "TRUE").strip().upper() != "TRUE":
            problems.append(f"{where}: clip đang bị tắt (Disable). Hãy bật lại hoặc xóa đi.")
            continue
        if abs((src_out - src_in) - (end - start)) > 1:
            problems.append(f"{where}: clip bị đổi tốc độ, tool không dựng được đổi tốc độ.")
            continue
        level = 1.0
        for eff in c.findall("filter/effect"):
            ename = (eff.findtext("name") or "").strip()
            if (eff.findtext("effectid") or "") == "audiolevels":
                try:
                    level = float(eff.findtext("parameter/value") or 1.0)
                except ValueError:
                    level = 1.0
            elif "remap" in ename.lower() or "speed" in ename.lower():
                problems.append(f"{where}: clip bị đổi tốc độ, tool không dựng được đổi tốc độ.")
        uses.append(Use(name, path, start, end, src_in, src_out,
                        _cut_of(prev) if prev is not None else start,
                        _cut_of(nxt) if nxt is not None else end, level))
    return uses


def read_timeline(xml_path: Path) -> Timeline:
    """Parse the XML. Raises ImportProblems when it is not a usable sequence."""
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as e:
        raise ImportProblems([f"Không đọc được file XML ({e}). Hãy xuất lại từ Premiere: "
                              "File > Export > Final Cut Pro XML."]) from e
    seqs = root.findall(".//sequence")
    if root.tag != "xmeml" or not seqs:
        raise ImportProblems(["File này không phải timeline xuất từ Premiere "
                              "(File > Export > Final Cut Pro XML)."])
    seq = seqs[0]
    fps = _fps(seq)
    files: dict[str, tuple[str, str]] = {}
    for f in root.iter("file"):
        url = f.findtext("pathurl")
        if f.get("id") and url:
            files[f.get("id")] = (f.findtext("name") or PureWindowsPath(path_from_url(url)).name,
                                  path_from_url(url))
    problems: list[str] = []
    tl = Timeline(seq.findtext("name") or "", fps)
    if len(seqs) > 1:
        tl.notes.append(f"File có {len(seqs)} sequence; chỉ dùng sequence đầu tiên “{tl.name}”.")

    video_rows = [u for u in (_read_track(t, files, fps, f"Hình V{i + 1}", problems)
                              for i, t in enumerate(seq.findall("media/video/track"))) if u]
    if len(video_rows) > 1:
        problems.append(f"Có clip trên {len(video_rows)} track hình. Tool chỉ dựng một track: "
                        "hãy dồn tất cả clip về V1.")
    tl.video = video_rows[0] if video_rows else []

    rows: list[list[Use]] = []
    footage_audio = 0
    for i, t in enumerate(seq.findall("media/audio/track")):
        if t.get("currentExplodedTrackIndex", "0") != "0":
            continue  # the right-hand half of a stereo pair repeats the left one
        uses = _read_track(t, files, fps, f"Nhạc A{len(rows) + 1}", problems)
        keep = [u for u in uses if PureWindowsPath(u.path or u.name).suffix.lower() in AUDIO_EXT]
        footage_audio += sum(1 for u in uses
                             if PureWindowsPath(u.path or u.name).suffix.lower() in VIDEO_EXT)
        if keep:
            rows.append(keep)
    if footage_audio:
        tl.notes.append(f"Bỏ tiếng gốc của {footage_audio} clip hình (video chỉ dùng nhạc).")
    if len(rows) > 1:
        problems.append(f"Nhạc nằm trên {len(rows)} track. Tool chỉ dựng một hàng nhạc nối "
                        "tiếp nhau: hãy dồn các bài về một track.")
    tl.music = rows[0] if rows else []
    if any(abs(u.level - 1.0) > 0.01 for u in tl.music):
        tl.notes.append("Âm lượng chỉnh trong Premiere không được dùng: tool tự cân âm lượng "
                        "các bài về cùng một mức.")
    _check_row(tl.video, fps, "Hình", problems)
    _check_row(tl.music, fps, "Nhạc", problems)
    if not tl.video:
        problems.append("Timeline không có clip hình nào.")
    if problems:
        raise ImportProblems(problems)
    return tl


def _check_row(uses: list[Use], fps: Fraction, label: str, problems: list[str]) -> None:
    """Clips must start at 0 and follow each other: no hole, no pile-up."""
    if not uses:
        return
    if uses[0].cut_in != 0:
        problems.append(f"{label}: phải bắt đầu từ đầu timeline, hiện bắt đầu ở "
                        f"{_tc(uses[0].cut_in, fps)}.")
    for a, b in zip(uses, uses[1:]):
        if b.cut_in > a.cut_out:
            problems.append(f"{label}: có khoảng trống từ {_tc(a.cut_out, fps)} đến "
                            f"{_tc(b.cut_in, fps)} (sau “{a.name}”). Hãy đóng khoảng trống lại.")
        elif b.cut_in < a.cut_out:
            problems.append(f"{label}: hai clip chồng lên nhau tại {_tc(b.cut_in, fps)} "
                            f"(“{a.name}” và “{b.name}”).")


# ------------------------------------------------------------------ timeline -> plan

def _norm(p: str) -> str:
    return p.replace("\\", "/").rstrip("/").lower()


def _find_record(use: Use, library_root: Path, by_rel: dict[str, ClipRecord],
                 by_name: dict[str, list[ClipRecord]], *, exact_paths: bool = False
                 ) -> ClipRecord | None:
    root = _norm(str(library_root))
    path = _norm(use.path)
    # Absolute paths win even when the first source used to be the second one.
    # A removed source must never be replaced by a file of the same name.
    rec = by_rel.get(path)
    if rec is not None or exact_paths:
        return rec
    if path.startswith(root + "/"):
        rec = by_rel.get(path[len(root) + 1:])
        if rec is not None:
            return rec
    # relinked media or a proxy: the file name still names the clip
    name = PureWindowsPath(use.path or use.name).name.lower()
    for cand in (name, name[:-4] if name.endswith(".mp4") else None):
        hits = by_name.get(cand or "", [])
        if len(hits) == 1:
            return hits[0]
    return None


def build_plan(tl: Timeline, clips: list[ClipRecord], library_root: Path,
               request: PlanRequest, path_of=None, *, exact_paths: bool = False
               ) -> tuple[Plan, list[str]]:
    """Plan for the video part. clips: every catalog record that may be referenced.
    path_of (optional): rel_path -> the original as this machine reads it, so a path the
    XML carries in that form is recognised. Returns (plan, notes). Raises ImportProblems."""
    by_rel = {} if exact_paths else {_norm(r.rel_path): r for r in clips}
    if path_of is not None or exact_paths:
        for r in clips:
            src = path_of(r.rel_path) if path_of else library_root / r.rel_path
            by_rel.setdefault(_norm(str(src)), r)
    by_name: dict[str, list[ClipRecord]] = {}
    if not exact_paths:
        for r in clips:
            by_name.setdefault(PureWindowsPath(r.rel_path.replace("/", "\\")).name.lower(), []).append(r)
    fps = tl.fps
    # Handles around a cut: a whole number of frames before it and the rest of the dissolve
    # after it (25 fps: 12 + 13, as Premiere centres a 25-frame transition). Every clip then
    # starts on a whole frame; half-frame starts would make the dissolve offsets ambiguous.
    dissolve_s = request.dissolve_s
    lead = (round(dissolve_s * fps) // 2) / float(fps)
    tail = dissolve_s - lead
    min_item_s = 2 * dissolve_s + 0.5  # keep a plain body between two dissolves
    problems: list[str] = []
    notes: list[str] = []
    picked: list[tuple[ClipRecord, float, float]] = []
    n = len(tl.video)
    clamped = 0
    for k, u in enumerate(tl.video):
        where = f"Hình tại {_tc(u.cut_in, fps)}, “{u.name}”"
        rec = _find_record(u, library_root, by_rel, by_name, exact_paths=exact_paths)
        if rec is None:
            if exact_paths:
                problems.append(f"{where}: không có trong danh sách clip theo đường dẫn "
                                f"“{u.path or u.name}”. Kiểm tra nguồn footage trong Cài đặt "
                                "hoặc liên kết lại đúng clip gốc trong Premiere.")
            else:
                problems.append(f"{where}: không có trong danh sách clip của tool (file lạ, hoặc "
                                "thư mục của clip này chưa được quét).")
            continue
        body_in = (u.src_in + (u.cut_in - u.start)) / float(fps)
        body_out = (u.src_in + (u.cut_out - u.start)) / float(fps)
        src_in = body_in - (lead if k else 0.0)
        src_out = body_out + (tail if k + 1 < n else 0.0)
        lo, hi = 0.0, rec.duration - TAIL_SAFETY_S
        if src_in < lo - 1e-6 or src_out > hi + 1e-6:
            clamped += 1
        src_in, src_out = max(lo, src_in), min(hi, src_out)
        if src_out - src_in < min_item_s:
            problems.append(f"{where}: clip chỉ còn {max(0.0, src_out - src_in):.1f} giây, "
                            f"ngắn hơn mức tối thiểu {min_item_s:g} giây (cần chỗ cho hai "
                            "chuyển cảnh). Hãy kéo dài clip hoặc xóa đi.")
            continue
        picked.append((rec, src_in, src_out))
    # A long video shows its footage several times (rounds), so the same picture twice is
    # not a fault; it is only told to the editor.
    seen: dict[str, list[tuple[float, float]]] = {}
    again: set[str] = set()
    for rec, a, b in picked:
        if any(a < b2 and a2 < b for a2, b2 in seen.get(rec.clip_id, [])):
            again.add(rec.clip_id)
        seen.setdefault(rec.clip_id, []).append((a, b))
    twice = sum(1 for c, v in seen.items() if len(v) > 1 and c not in again)
    if problems:
        raise ImportProblems(problems)
    if again:
        notes.append(f"{len(again)} clip xuất hiện nhiều lần với cùng đoạn hình (video lặp "
                     "footage có chủ đích).")
    if twice:
        notes.append(f"{twice} clip được cắt thành nhiều đoạn và dùng nhiều chỗ (các đoạn "
                     "không trùng hình nhau).")
    if clamped:
        notes.append(f"{clamped} điểm cắt nằm sát đầu hoặc cuối file gốc nên chuyển cảnh ở đó "
                     "dùng ít hình hơn, làm video ngắn đi.")
    items: list[PlanItem] = []
    for rec, a, b in picked:
        it = item_for(rec, b - a, (rec.tech_score or 0.0) / 100.0)
        items.append(replace(it, src_in=a, src_out=b))
    total = timeline_length(items, dissolve_s)
    plan = Plan(request=replace(request, duration_s=total), fps=fps, items=items, total_s=total,
                shortfall_s=0.0)
    return refresh(plan), notes


def build_music(tl: Timeline, known: dict[str, music.Track],
                measure: Callable[[Path], music.Track], video_frames: int,
                pool: list[music.Track]) -> tuple[music.MusicPlan, list[str]]:
    """Music bed from the timeline. known: tracks already measured (by lower-case path);
    measure: measures a new file. Raises ImportProblems."""
    fps = float(tl.fps)
    problems: list[str] = []
    tracks: list[music.Track] = []
    n = len(tl.music)
    for k, u in enumerate(tl.music):
        base = known.get(_norm(u.path))
        if base is None:
            try:
                base = measure(Path(u.path))
            except Exception as e:  # noqa: BLE001 - any unreadable file is one clear line
                problems.append(f"Nhạc “{u.name}”: không đọc được file {u.path} ({e}).")
                continue
        cut_head = u.src_in / fps
        cut_tail = max(0.0, base.duration - u.src_out / fps)
        xfade = 0.0
        if k + 1 < n:
            xfade = max(0.0, (u.end - tl.music[k + 1].start) / fps)
        elif u.end >= video_frames - 1:
            # the last track is only cut by the end of the video: keep its own ending so
            # the bed outlasts the picture
            cut_tail = min(cut_tail, base.cut_tail)
        if base.duration - cut_head - cut_tail < 1.0:
            problems.append(f"Nhạc “{u.name}” tại {_tc(u.start, tl.fps)}: đoạn dùng quá ngắn.")
            continue
        tracks.append(replace(base, cut_head=round(cut_head, 3), cut_tail=round(cut_tail, 3),
                              xfade=round(xfade, 3)))
    if problems:
        raise ImportProblems(problems)
    used = {_norm(str(t.path)) for t in tracks}
    rest = [t for t in pool if _norm(str(t.path)) not in used]
    notes = [] if tracks else ["Timeline không có bài nhạc nào: giữ nguyên nhạc đã xếp trước đó."]
    return music.MusicPlan(tracks, 0.0, 0.0, rest), notes

