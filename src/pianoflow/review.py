"""Review of a plan before rendering: what earlier videos used, the edits an editor may
make to the clip order and to the music, and the view the app shows.

Pure module: no ffmpeg, no file IO. Every edit returns a new object.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import replace
from datetime import datetime
from fractions import Fraction
from pathlib import PureWindowsPath

from . import music
from .catalog import ClipRecord
from .planner import Plan, _usable, item_for, timeline_length, video_means
from .spec import AUDIO_PAD_S, DISSOLVE_S, OPENING_S

Usage = tuple[str, list[str], datetime]  # video name, clip ids in order, when

MIN_PLAYED_S = 5.0     # a track must keep at least this much after its cuts
MAX_XFADE_S = 30.0
SHUFFLE_TRIES = 12
THIS_VIDEO = "video này"  # a neighbour pair repeated inside the video itself
BALANCE_SHOWN = 8         # sources named when the repeats are uneven
_EPS = 1e-9


class EditError(ValueError):
    """An edit that cannot be applied; the message is shown to the editor (Vietnamese)."""


# ------------------------------------------------------------------ history

def past_pairs(history: list[Usage]) -> dict[tuple[str, str], str]:
    """(clip, next clip) -> name of the newest earlier video that has this neighbour pair."""
    out: dict[tuple[str, str], str] = {}
    for video, clips, _at in history:  # oldest first: a newer video overwrites
        for a, b in zip(clips, clips[1:]):
            out[(a, b)] = video
    return out


def used_in(history: list[Usage]) -> dict[str, list[str]]:
    """clip -> names of the videos that used it, newest first."""
    out: dict[str, list[str]] = {}
    for video, clips, _at in reversed(history):
        for c in dict.fromkeys(clips):
            names = out.setdefault(c, [])
            if video not in names:
                names.append(video)
    return out


def repeated_at(order: list[str], pairs: dict[tuple[str, str], str]) -> dict[int, str]:
    """index i -> earlier video in which order[i] was also followed by order[i + 1]."""
    return {i: pairs[(a, b)] for i, (a, b) in enumerate(zip(order, order[1:])) if (a, b) in pairs}


def repeated_inside(order: list[str]) -> set[int]:
    """Indices i whose neighbour pair (order[i], order[i + 1]) already occurs earlier in
    this same video (the footage is shown in several rounds), or shows one clip twice."""
    seen: set[tuple[str, str]] = set()
    out: set[int] = set()
    for i, pair in enumerate(zip(order, order[1:])):
        if pair in seen or pair[0] == pair[1]:
            out.add(i)
        seen.add(pair)
    return out


# ------------------------------------------------------------------ even repeats

def balance(plan: Plan, pool=None) -> dict:
    """How often every source is shown. The rule of a video: two sources never differ by
    more than one showing. pool: the usable sources of the chosen folders (ids, or a dict
    id -> file name); a source the video never shows counts as 0.

    even is that rule; when it is broken, over / under name the sources shown more than
    one time above / below the usual count (at most BALANCE_SHOWN each)."""
    counts = Counter(it.clip_id for it in plan.items)
    names = dict(pool) if isinstance(pool, dict) else {c: c for c in pool or ()}
    names.update({it.clip_id: _file_name(it.rel_path) for it in plan.items})
    if not names:
        return {"min": 0, "max": 0, "even": True, "over": [], "under": []}
    n = {c: counts.get(c, 0) for c in names}
    lo, hi = min(n.values()), max(n.values())
    out = {"min": lo, "max": hi, "even": hi - lo <= 1, "over": [], "under": []}
    if out["even"]:
        return out
    usual = sorted(n.values())[(len(n) - 1) // 2]
    over = [c for c in n if n[c] > usual + 1]
    under = [c for c in n if n[c] < usual - 1]
    if not over and not under:   # spread around the usual count: the two ends
        over, under = [c for c in n if n[c] == hi], [c for c in n if n[c] == lo]

    def rows(ids: list[str], sign: int) -> list[dict]:
        ids = sorted(ids, key=lambda c: (sign * n[c], names[c].lower(), c))
        return [{"id": c, "file": names[c], "n": n[c]} for c in ids[:BALANCE_SHOWN]]

    out["over"], out["under"] = rows(over, -1), rows(under, 1)
    return out


# ------------------------------------------------------------------ sections

def section_bounds(plan: Plan) -> list[tuple[int, int]]:
    """Item ranges of the beauty part (first, may be empty) and of every round."""
    n = len(plan.items)
    if plan.rounds:
        cuts = [0, *(min(max(0, r), n) for r in plan.rounds), n]
    else:  # no round: everything is the beauty part
        cuts = [0, min(plan.beauty_count, n) if plan.beauty_count else n, n]
    out = [(cuts[0], cuts[1])]
    out += [(a, b) for a, b in zip(cuts[1:], cuts[2:]) if b > a]
    return out


def section_ids(plan: Plan, index: int) -> set[str]:
    """Clips of the section (beauty part or round) item ``index`` is in."""
    for a, b in section_bounds(plan):
        if a <= index < b:
            return {it.clip_id for it in plan.items[a:b]}
    return set()


# ------------------------------------------------------------------ clip order

def refresh(plan: Plan) -> Plan:
    """Totals after the item list changed."""
    total = timeline_length(plan.items)
    short = max(0.0, float(plan.request.duration_s) - total)
    # the beauty part and the rounds are positions: an edit moves clips, not the borders
    beauty = min(plan.beauty_count, len(plan.items))
    return replace(plan, total_s=total, shortfall_s=0.0 if short <= 1e-6 else short,
                   opening_count=beauty, beauty_count=beauty)


def _positions(indices, n: int) -> list[int]:
    try:
        idx = sorted({int(i) for i in indices})
    except (TypeError, ValueError):
        raise EditError("Danh sách clip được chọn không hợp lệ.") from None
    if not idx:
        raise EditError("Chưa chọn clip nào.")
    if idx[0] < 0 or idx[-1] >= n:
        raise EditError("Clip được chọn không còn trong timeline. Hãy tải lại màn hình.")
    return idx


def _moved(seq: list, idx: list[int], to: int) -> list:
    """Take the entries at idx out and put them, in order, before original position ``to``."""
    chosen = set(idx)
    rest = [(i, x) for i, x in enumerate(seq) if i not in chosen]
    pos = sum(1 for i, _ in rest if i < to)
    block = [seq[i] for i in idx]
    return [x for _, x in rest[:pos]] + block + [x for _, x in rest[pos:]]


def move_items(plan: Plan, indices, to: int) -> Plan:
    """Move the chosen clips (kept in their current order) so they sit before the clip that
    is now at position ``to`` (``to`` == number of clips: the end)."""
    n = len(plan.items)
    idx = _positions(indices, n)
    if not 0 <= int(to) <= n:
        raise EditError(f"Vị trí phải từ 1 đến {n + 1}.")
    return refresh(replace(plan, items=_moved(plan.items, idx, int(to))))


def shuffle_items(plan: Plan, indices, seed: int,
                  pairs: dict[tuple[str, str], str] | None = None) -> Plan:
    """Shuffle the chosen clips among their own positions (no selection: every round on its
    own; the beauty part stays). Of a few shuffles, the one repeating the fewest neighbour
    pairs, of earlier videos or of this one, is kept."""
    n = len(plan.items)
    if indices:
        groups = [_positions(indices, n)]
    else:
        groups = [list(range(a, b)) for a, b in section_bounds(plan)[1:]]
    groups = [g for g in groups if len(g) >= 2]
    if not groups:
        raise EditError("Cần ít nhất 2 clip để xáo." if indices else
                        "Không có lượt trộn nào để xáo. Hãy chọn các clip cần xáo.")
    pairs = pairs or {}
    items = list(plan.items)
    for g, idx in enumerate(groups):
        best = None
        for k in range(SHUFFLE_TRIES):
            block = [items[i] for i in idx]
            random.Random((seed + g) * 1000003 + k).shuffle(block)
            trial = list(items)
            for i, it in zip(idx, block):
                trial[i] = it
            same = all(a is b for a, b in zip(trial, items))
            order = [it.clip_id for it in trial]
            key = (same, len(repeated_inside(order)), len(repeated_at(order, pairs)))
            if best is None or key < best[0]:
                best = (key, trial)
            if key == (False, 0, 0):
                break
        items = _separated(best[1], idx, random.Random(seed + g))
    return refresh(replace(plan, items=items))


def _separated(items: list, idx: list[int], rng: random.Random) -> list:
    """items with no clip next to itself, where swapping two of the positions ``idx`` can
    achieve it. A timeline holding a clip several times (rounds joined into one block) is
    rarely free of such neighbours after a plain shuffle."""
    items = list(items)
    n = len(items)

    def clash(i: int) -> bool:
        c = items[i].clip_id
        return (i > 0 and items[i - 1].clip_id == c) or (i + 1 < n and items[i + 1].clip_id == c)

    for _ in range(3):
        bad = [p for p in idx if clash(p)]
        if not bad:
            break
        for p in bad:
            if not clash(p):
                continue
            others = [q for q in idx if q != p]
            rng.shuffle(others)
            for q in others:
                items[p], items[q] = items[q], items[p]
                if not clash(p) and not clash(q):
                    break
                items[p], items[q] = items[q], items[p]
    return items


def replace_item(plan: Plan, index: int, rec: ClipRecord, score: float,
                 recs: dict[str, ClipRecord]) -> Plan:
    """Put another clip in place of item ``index``. It is shown for the same time when it is
    long enough, else for its whole usable length (the video gets that much shorter).
    recs: catalog records of the clips already in the plan (for the colour matching)."""
    n = len(plan.items)
    if not 0 <= index < n:
        raise EditError("Clip cần đổi không còn trong timeline. Hãy tải lại màn hình.")
    if rec.clip_id in section_ids(plan, index):
        raise EditError("Clip này đã có trong phần đẹp." if index < plan.beauty_count else
                        "Clip này đã có trong lượt này (mỗi lượt dùng một clip một lần).")
    old = plan.items[index]
    length = min(old.src_out - old.src_in, _usable(rec))
    others = [recs[it.clip_id] for i, it in enumerate(plan.items)
              if i != index and it.clip_id in recs]
    items = list(plan.items)
    items[index] = item_for(rec, length, score, video_means(others + [rec]))
    return refresh(replace(plan, items=items))


# ------------------------------------------------------------------ music

def music_need(plan: Plan) -> float:
    """Seconds of music the render asks for: the video (on its frame grid) plus the pad."""
    fps = Fraction(plan.fps)
    return max(plan.total_s, float(round(plan.total_s * fps) / fps)) + AUDIO_PAD_S


def _track_index(mp: music.MusicPlan, i) -> int:
    try:
        i = int(i)
    except (TypeError, ValueError):
        raise EditError("Bài nhạc được chọn không hợp lệ.") from None
    if not 0 <= i < len(mp.tracks):
        raise EditError("Bài nhạc không còn trong danh sách. Hãy tải lại màn hình.")
    return i


def move_track(mp: music.MusicPlan, i, to: int, need_s: float) -> music.MusicPlan:
    i = _track_index(mp, i)
    if not 0 <= int(to) <= len(mp.tracks):
        raise EditError(f"Vị trí phải từ 1 đến {len(mp.tracks) + 1}.")
    return music.recount(replace(mp, tracks=_moved(mp.tracks, [i], int(to))), need_s)


def remove_track(mp: music.MusicPlan, i, need_s: float) -> music.MusicPlan:
    i = _track_index(mp, i)
    if len(mp.tracks) == 1:
        raise EditError("Video cần ít nhất một bài nhạc.")
    tracks = list(mp.tracks)
    gone = tracks.pop(i)
    return music.recount(music.MusicPlan(tracks, 0.0, 0.0, [gone, *mp.pool]), need_s)


def add_track(mp: music.MusicPlan, pool_index, need_s: float) -> music.MusicPlan:
    """Append a track of the pool (measured, unused) to the end of the list."""
    try:
        k = int(pool_index)
        if not 0 <= k < len(mp.pool):
            raise ValueError
    except (TypeError, ValueError):
        raise EditError("Bài nhạc cần thêm không còn trong thư mục đã đo.") from None
    pool = list(mp.pool)
    tracks = [*mp.tracks, pool.pop(k)]
    return music.recount(music.MusicPlan(tracks, 0.0, 0.0, pool), need_s)


def _seconds(value, label: str, low: float, high: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise EditError(f"{label}: hãy nhập số giây.") from None
    if not low - _EPS <= v <= high + _EPS:
        raise EditError(f"{label}: phải từ {low:g} đến {high:.1f} giây.")
    return round(min(max(v, low), high), 3)


def set_join(mp: music.MusicPlan, i, need_s: float, *, cut_tail=None, xfade=None,
             cut_head=None) -> music.MusicPlan:
    """Tune track i: seconds cut from its end / start, crossfade into the next track."""
    i = _track_index(mp, i)
    t = mp.tracks[i]
    head, tail, x = t.cut_head, t.cut_tail, t.xfade
    if cut_head is not None:
        head = _seconds(cut_head, "Cắt đầu bài", 0.0, max(0.0, t.duration - tail - MIN_PLAYED_S))
    if cut_tail is not None:
        tail = _seconds(cut_tail, "Cắt đuôi bài", 0.0, max(0.0, t.duration - head - MIN_PLAYED_S))
    if xfade is not None:
        x = _seconds(xfade, "Hòa tiếng", 0.0, MAX_XFADE_S)
    tracks = list(mp.tracks)
    tracks[i] = replace(t, cut_head=head, cut_tail=tail, xfade=x)
    return music.recount(replace(mp, tracks=tracks), need_s)


# ------------------------------------------------------------------ view

def _file_name(rel_path: str) -> str:
    return PureWindowsPath(rel_path.replace("/", "\\")).name


def view(plan: Plan, mp: music.MusicPlan, history: list[Usage], pool=None) -> dict:
    """Everything the review screen shows (JSON-ready). history: earlier videos only.
    pool: the usable sources of the chosen folders (see balance)."""
    pairs = past_pairs(history)
    used = used_in(history)
    order = [it.clip_id for it in plan.items]
    repeats = repeated_at(order, pairs)
    for i in repeated_inside(order):
        repeats.setdefault(i, THIS_VIDEO)
    items, t = [], 0.0
    for i, it in enumerate(plan.items):
        length = it.src_out - it.src_in
        items.append({"i": i, "id": it.clip_id, "file": _file_name(it.rel_path),
                      "topic": it.topic, "start": t, "len": length,
                      "fps": round(float(it.src_fps), 3), "used": used.get(it.clip_id, []),
                      "repeat": repeats.get(i, "")})
        t += length - DISSOLVE_S
    sections = []
    for k, (a, b) in enumerate(section_bounds(plan)):
        end = items[b]["start"] if b < len(items) else plan.total_s
        sections.append({"at": a, "label": "Phần đẹp" if k == 0 else f"Lượt {k}",
                         "len_s": end - (items[a]["start"] if a < len(items) else end)})
    need = music_need(plan)
    starts = music.track_starts(mp.tracks)
    tracks = []
    for i, tr in enumerate(mp.tracks):
        last = i + 1 == len(mp.tracks)
        tracks.append({"i": i, "name": tr.path.name, "duration": tr.duration,
                       "played": music.effective(tr), "start": starts[i],
                       "cut_head": tr.cut_head, "cut_tail": tr.cut_tail, "xfade": tr.xfade,
                       "xfade_used": 0.0 if last else music.join_xfade(tr, mp.tracks[i + 1]),
                       "needed": starts[i] < need})
    total = music.bed_length(mp.tracks)
    return {"name": plan.request.name, "fps": round(float(plan.fps), 3),
            "total_s": plan.total_s, "want_s": float(plan.request.duration_s),
            "shortfall_s": plan.shortfall_s, "opening_count": plan.opening_count,
            "opening_s": float(OPENING_S), "items": items, "repeats": len(repeats),
            "beauty_count": plan.beauty_count, "beauty_source": plan.beauty_source,
            "beauty": plan.request.beauty,
            "beauty_s": sections[0]["len_s"], "sections": sections,
            "balance": balance(plan, pool),
            "music": {"tracks": tracks, "total_s": total, "need_s": need,
                      "short_s": max(0.0, need - total),
                      "pool": [{"i": k, "name": p.path.name, "duration": p.duration}
                               for k, p in enumerate(mp.pool)]}}
