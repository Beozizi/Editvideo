"""Pick and order clips for one video.

Pure module: no ffmpeg, no file IO. Same inputs always give the same plan.
"""
from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from fractions import Fraction

import numpy as np

from .catalog import ClipRecord
from .config import Weights
from .shared import Rating
from .spec import (
    BEAUTY_MAX_FOOTAGE_FRACTION,
    DEFAULT_DURATION_S,
    DISSOLVE_S,
    MIN_CLIP_S,
    NORM_BRIGHTNESS_MAX,
    NORM_TEMP_MAX_K,
    OPENING_S,
    OUT_HEIGHT,
    OUT_WIDTH,
    TRIM_HEAD_S,
    TRIM_TAIL_S,
)

TEMP_K_PER_UV = 4000.0  # kelvin per unit of (v - u) difference
SIMILAR_COSINE = 0.92
SIMILAR_JACCARD = 0.5
_EPS = 1e-9
# Ruling R20: only true 4K (or larger) sources are eligible; never upscale.
MIN_SRC_WIDTH = OUT_WIDTH
MIN_SRC_HEIGHT = OUT_HEIGHT
BEAUTY_AUTO = "auto"          # the planner picked the beauty part
BEAUTY_PREMIERE = "premiere"  # the editor made it in Premiere
BEAUTY_PICKED = "picked"      # the editor ticked its clips in the app
BEAUTY_NONE = "none"          # version 2: the video has no beauty part
ROUND_TRIES = 24              # shuffles tried per round; the one repeating least is kept


def is_4k(rec: ClipRecord) -> bool:
    return (rec.width or 0) >= MIN_SRC_WIDTH and (rec.height or 0) >= MIN_SRC_HEIGHT


def count_low_res(clips: list[ClipRecord]) -> int:
    """Clips excluded from planning because they are smaller than 3840x2160."""
    return sum(1 for r in clips if not is_4k(r))


@dataclass
class PlanRequest:
    name: str
    topics: list[str]
    theme_text: str
    duration_s: float = DEFAULT_DURATION_S
    lut: str | None = None
    music_dir: str | None = None
    # False (version 2): no beauty part; the video is rounds over the footage only, the
    # editor renders the beauty part apart and joins the two videos afterwards
    beauty: bool = True


@dataclass
class PlanItem:
    clip_id: str
    rel_path: str
    clone_rel: str
    src_in: float
    src_out: float
    src_fps: Fraction
    score: float
    topic: str
    norm_brightness: float
    norm_temperature_k: float


def _frac_str(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


@dataclass
class Plan:
    request: PlanRequest
    fps: Fraction
    items: list[PlanItem] = field(default_factory=list)
    total_s: float = 0.0
    shortfall_s: float = 0.0
    opening_count: int = 0
    created: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    # The first beauty_count items are the "beauty part" (picked by the planner, or made in
    # Premiere); every entry of rounds is the index at which a pass over the footage starts.
    beauty_count: int = 0
    beauty_source: str = BEAUTY_AUTO
    rounds: list[int] = field(default_factory=list)

    def to_json(self) -> str:
        items = []
        for it in self.items:
            d = asdict(it)
            d["src_fps"] = _frac_str(it.src_fps)
            items.append(d)
        doc = {
            "request": asdict(self.request),
            "fps": _frac_str(self.fps),
            "items": items,
            "total_s": self.total_s,
            "shortfall_s": self.shortfall_s,
            "opening_count": self.opening_count,
            "created": self.created.isoformat(),
            "beauty_count": self.beauty_count,
            "beauty_source": self.beauty_source,
            "rounds": list(self.rounds),
        }
        return json.dumps(doc, ensure_ascii=False, indent=2)

    @staticmethod
    def from_json(s: str) -> Plan:
        d = json.loads(s)
        items = [PlanItem(**{**it, "src_fps": Fraction(it["src_fps"])}) for it in d["items"]]
        # plans written before the rounds existed: the opening, then one pass
        beauty = int(d.get("beauty_count", d["opening_count"]))
        return Plan(
            beauty_count=beauty,
            beauty_source=d.get("beauty_source", BEAUTY_AUTO),
            rounds=[int(i) for i in d.get("rounds", [beauty] if len(items) > beauty else [])],
            request=PlanRequest(**d["request"]),
            fps=Fraction(d["fps"]),
            items=items,
            total_s=d["total_s"],
            shortfall_s=d["shortfall_s"],
            opening_count=d["opening_count"],
            created=datetime.fromisoformat(d["created"]),
        )


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _usable(rec: ClipRecord) -> float:
    return rec.duration - TRIM_HEAD_S - TRIM_TAIL_S


def timeline_length(items: list[PlanItem]) -> float:
    if not items:
        return 0.0
    return sum(it.src_out - it.src_in for it in items) - DISSOLVE_S * (len(items) - 1)


def clip_score(rec: ClipRecord, rating: Rating | None, last_used: dict[str, datetime],
               now: datetime, weights: Weights, theme_sim: float | None,
               plan_fps: Fraction | None) -> float:
    tech = max(0.0, (rec.tech_score or 0.0) / 100.0) ** weights.tech
    aesthetic_term = 1.0  # no aesthetic model in phase 1
    if theme_sim is None:
        theme_term = 1.0
    else:
        sim = min(1.0, max(-1.0, float(theme_sim)))
        theme_term = (0.5 + 0.5 * sim) ** weights.theme
    stars = rating.stars if rating is not None else None
    stars_term = 1.0 if stars is None else 1.0 + 0.1 * (stars - 3) * weights.stars
    used = last_used.get(rec.clip_id)
    if used is None:
        recency_term = 1.0
    else:
        days = max(0.0, (_utc(now) - _utc(used)).total_seconds() / 86400.0)
        recency_term = 1.0 - (1.0 - weights.recency_floor) * 0.5 ** (
            days / weights.recency_half_life_days)
    fps_term = weights.same_fps_bonus if plan_fps is not None and rec.fps == plan_fps else 1.0
    return tech * aesthetic_term * theme_term * stars_term * recency_term * fps_term


def choose_fps(recs: list[ClipRecord]) -> Fraction:
    if not recs:
        raise ValueError("choose_fps needs at least one clip")
    totals: dict[Fraction, float] = {}
    for r in recs:
        totals[r.fps] = totals.get(r.fps, 0.0) + max(0.0, _usable(r))
    return max(totals, key=lambda f: (totals[f], f))


def _clamp(x: float, lim: float) -> float:
    return max(-lim, min(lim, x))


def normalisation(rec: ClipRecord, video_mean_luma: float | None, video_mean_u: float | None,
                  video_mean_v: float | None) -> tuple[float, float]:
    vals = (rec.mean_luma, rec.mean_u, rec.mean_v, video_mean_luma, video_mean_u, video_mean_v)
    if any(v is None for v in vals):
        return (0.0, 0.0)
    brightness = _clamp(video_mean_luma - rec.mean_luma, NORM_BRIGHTNESS_MAX)
    warmth_gap = (rec.mean_v - rec.mean_u) - (video_mean_v - video_mean_u)
    # Ruling R17: warmer than average -> POSITIVE kelvin offset. Measured on both backends:
    # a positive temperature offset (6500 K + k) cools the picture, a negative one warms it.
    temp_k = _clamp(TEMP_K_PER_UV * warmth_gap, NORM_TEMP_MAX_K)
    return (float(brightness), float(temp_k))


# ---------------------------------------------------------------- similarity


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    u = a | b
    return len(a & b) / len(u) if u else 0.0


class _Sim:
    """Pairwise similarity helpers; embeddings when present for both clips."""

    def __init__(self, recs: list[ClipRecord], embeddings: dict[str, np.ndarray] | None):
        self.kw = {r.clip_id: frozenset(r.keywords) for r in recs}
        self.topic = {r.clip_id: r.topic for r in recs}
        self.vec: dict[str, np.ndarray] = {}
        for r in recs:
            v = (embeddings or {}).get(r.clip_id)
            if v is None:
                continue
            v = np.asarray(v, dtype=np.float64).ravel()
            n = float(np.linalg.norm(v))
            if n > 0:
                self.vec[r.clip_id] = v / n

    def cosine(self, a: str, b: str) -> float | None:
        va, vb = self.vec.get(a), self.vec.get(b)
        if va is None or vb is None:
            return None
        return float(np.dot(va, vb))

    def similar(self, a: str, b: str) -> bool:
        c = self.cosine(a, b)
        if c is not None:
            return c >= SIMILAR_COSINE
        return self.topic[a] == self.topic[b] and _jaccard(self.kw[a], self.kw[b]) >= SIMILAR_JACCARD

    def dissimilarity(self, a: str, b: str) -> float:
        c = self.cosine(a, b)
        if c is not None:
            return 1.0 - c
        d = 1.0 - _jaccard(self.kw[a], self.kw[b])
        return d + (0.5 if self.topic[a] != self.topic[b] else 0.0)


# ---------------------------------------------------------------- build


def _theme_sims(recs: list[ClipRecord], embeddings: dict[str, np.ndarray] | None,
                theme_vec: np.ndarray | None) -> dict[str, float]:
    if embeddings is None or theme_vec is None:
        return {}
    t = np.asarray(theme_vec, dtype=np.float64).ravel()
    tn = float(np.linalg.norm(t))
    if tn == 0:
        return {}
    out: dict[str, float] = {}
    for r in recs:
        v = embeddings.get(r.clip_id)
        if v is None:
            continue
        v = np.asarray(v, dtype=np.float64).ravel()
        n = float(np.linalg.norm(v))
        if n > 0:
            out[r.clip_id] = float(np.dot(v, t) / (n * tn))
    return out


def _length_of(lengths: list[float]) -> float:
    return sum(lengths) - DISSOLVE_S * (len(lengths) - 1) if lengths else 0.0


def _trim(lengths: list[float], target: float) -> list[float] | None:
    """Shorten from the end so the timeline equals ``target``, keeping every clip
    >= MIN_CLIP_S. Returns the lengths unchanged when already <= target, or None
    when trimming alone cannot absorb the excess."""
    excess = _length_of(lengths) - target
    if excess <= _EPS:
        return list(lengths)
    trial = list(lengths)
    for i in range(len(trial) - 1, -1, -1):
        cut = min(excess, max(0.0, trial[i] - MIN_CLIP_S))
        trial[i] -= cut
        excess -= cut
        if excess <= _EPS:
            return trial
    return None


def _fit_to_duration(chosen: list[ClipRecord], unused: list[ClipRecord],
                     target: float) -> tuple[list[ClipRecord], list[float]]:
    """Make ``chosen`` land exactly on ``target`` (or as close as possible below it).

    When trimming cannot absorb the excess (clips already at MIN_CLIP_S), first try
    removing one clip (searching from the end) whose removal leaves an absorbable
    excess; otherwise drop the last clip and pull the next best ``unused`` clips back
    in. Every iteration permanently removes a clip, so this terminates; clips are
    never repeated.
    """
    chosen = list(chosen)
    unused = list(unused)
    while True:
        lens = [_usable(r) for r in chosen]
        fitted = _trim(lens, target)
        if fitted is not None:
            return chosen, fitted
        excess = _length_of(lens) - target
        slack = sum(max(0.0, ln - MIN_CLIP_S) for ln in lens)
        removed = False
        for i in range(len(lens) - 1, -1, -1):
            rest = lens[:i] + lens[i + 1:]
            new_excess = _length_of(rest) - target
            new_slack = slack - max(0.0, lens[i] - MIN_CLIP_S)
            if -_EPS <= new_excess <= new_slack + _EPS:
                chosen.pop(i)
                removed = True
                break
        if removed:
            continue
        chosen.pop()
        while unused and _length_of([_usable(r) for r in chosen]) < target:
            chosen.append(unused.pop(0))


def _count_starting_before(items: list[PlanItem], t: float) -> int:
    start, n = 0.0, 0
    for it in items:
        if start >= t:
            break
        n += 1
        start += (it.src_out - it.src_in) - DISSOLVE_S
    return n


def eligible_clips(topics: list[str], clips: list[ClipRecord], ratings: dict[str, Rating],
                   weights: Weights) -> list[ClipRecord]:
    """Clips a video on these topics may use, sorted by id."""
    wanted = set(topics)
    eligible: list[ClipRecord] = []
    for r in clips:
        rating = ratings.get(r.clip_id)
        if (r.topic in wanted
                and not (rating is not None and rating.rejected)
                and r.tech_score is not None and r.tech_score >= weights.min_tech_score
                and _usable(r) >= MIN_CLIP_S
                and is_4k(r)):
            eligible.append(r)
    eligible.sort(key=lambda r: r.clip_id)
    return eligible


def item_for(rec: ClipRecord, length: float, score: float, means) -> PlanItem:
    """Plan item showing ``length`` seconds of the clip from its trimmed head."""
    b, k = normalisation(rec, *means)
    return PlanItem(clip_id=rec.clip_id, rel_path=rec.rel_path, clone_rel=rec.clone_rel or "",
                    src_in=TRIM_HEAD_S, src_out=TRIM_HEAD_S + length, src_fps=rec.fps,
                    score=score, topic=rec.topic, norm_brightness=b, norm_temperature_k=k)


def video_means(recs: list[ClipRecord]) -> tuple[float | None, float | None, float | None]:
    """Mean luma / U / V of the clips of one video (None when no clip was measured)."""
    metric = [r for r in recs
              if r.mean_luma is not None and r.mean_u is not None and r.mean_v is not None]
    if not metric:
        return (None, None, None)
    n = len(metric)
    return (sum(r.mean_luma for r in metric) / n, sum(r.mean_u for r in metric) / n,
            sum(r.mean_v for r in metric) / n)


def build_plan(req: PlanRequest, clips: list[ClipRecord], ratings: dict[str, Rating],
               last_used: dict[str, datetime], weights: Weights, now: datetime,
               embeddings: dict[str, np.ndarray] | None = None,
               theme_vec: np.ndarray | None = None,
               past_pairs: set[tuple[str, str]] | None = None) -> Plan:
    """past_pairs: (clip, next clip) neighbours of earlier videos; the order avoids
    repeating them where another choice exists."""
    now = _utc(now)
    past = past_pairs or set()
    eligible = eligible_clips(req.topics, clips, ratings, weights)

    if not eligible:
        return Plan(request=req, fps=Fraction(30000, 1001), items=[], total_s=0.0,
                    shortfall_s=float(req.duration_s), opening_count=0, created=now)

    fps = choose_fps(eligible)
    theme = _theme_sims(eligible, embeddings, theme_vec)
    scores = {r.clip_id: clip_score(r, ratings.get(r.clip_id), last_used, now, weights,
                                    theme.get(r.clip_id), fps)
              for r in eligible}
    ranked = sorted(eligible, key=lambda r: (-scores[r.clip_id], r.clip_id))
    sim = _Sim(eligible, embeddings)

    if not req.beauty:
        return _with_rounds(req, fps, [], BEAUTY_NONE, eligible, ranked, scores, sim, past, now)

    def net(r: ClipRecord) -> float:
        return _usable(r) - DISSOLVE_S

    target = float(req.duration_s)
    # Footage shorter than the video: it is shown again and again, in rounds. The beauty
    # part then is a small share of it, so that the first round still has clips of its own.
    footage = _length_of([_usable(r) for r in eligible])
    looping = footage < target - _EPS
    # timeline length = sum(usable) - DISSOLVE*(n-1) = sum(usable - DISSOLVE) + DISSOLVE
    opening_goal = min(float(OPENING_S), target)
    if looping:
        opening_goal = min(opening_goal, BEAUTY_MAX_FOOTAGE_FRACTION * footage)

    # Opening: best scores, skipping a candidate similar to the previous pick.
    remaining = list(ranked)
    opening: list[ClipRecord] = []
    length = DISSOLVE_S  # empty-sum baseline (see identity above)
    # Keep adding while the NEXT clip would start before the goal (start = length - DISSOLVE),
    # so nothing outside the opening starts inside the first OPENING_S seconds.
    while remaining and (not opening or length - DISSOLVE_S < opening_goal):
        idx = 0
        if opening:
            prev = opening[-1].clip_id
            fresh = [i for i, c in enumerate(remaining) if not sim.similar(prev, c.clip_id)]
            # prefer a neighbour pair no earlier video has; else any dissimilar clip
            idx = next((i for i in fresh if (prev, remaining[i].clip_id) not in past),
                       fresh[0] if fresh else 0)
        pick = remaining.pop(idx)
        opening.append(pick)
        length += net(pick)

    if looping:
        means = video_means(eligible)
        beauty = [item_for(r, _usable(r), scores[r.clip_id], means) for r in opening]
        return _with_rounds(req, fps, beauty, BEAUTY_AUTO, eligible, ranked, scores, sim,
                            past, now)

    # Rest: next ranked clips until the timeline is long enough.
    rest: list[ClipRecord] = []
    for r in remaining:
        if length >= target:
            break
        rest.append(r)
        length += net(r)

    # Order rest by a greedy max-dissimilarity walk from the last opening clip.
    ordered: list[ClipRecord] = []
    cur = opening[-1].clip_id
    pool = list(rest)
    while pool:
        best_i = min(range(len(pool)),
                     key=lambda i: ((cur, pool[i].clip_id) in past,
                                    -sim.dissimilarity(cur, pool[i].clip_id),
                                    -scores[pool[i].clip_id], pool[i].clip_id))
        nxt = pool.pop(best_i)
        ordered.append(nxt)
        cur = nxt.clip_id

    chosen = opening + ordered
    unused = remaining[len(rest):]
    chosen, lengths = _fit_to_duration(chosen, unused, target)

    means = video_means(chosen)
    items = [item_for(r, ln, scores[r.clip_id], means) for r, ln in zip(chosen, lengths)]

    total = timeline_length(items)
    shortfall = max(0.0, target - total)
    if shortfall <= _EPS:
        shortfall = 0.0
    count = _count_starting_before(items, OPENING_S)
    return Plan(request=req, fps=fps, items=items, total_s=total, shortfall_s=shortfall,
                opening_count=count, created=now, beauty_count=count,
                rounds=[count] if len(items) > count else [])


# ---------------------------------------------------------------- rounds


def round_of(plan: Plan, index: int) -> int:
    """-1 for an item of the beauty part, else the number (from 0) of its round."""
    return sum(1 for start in plan.rounds if start <= index) - 1


def _order_round(pool: list[ClipRecord], prev: str | None, seen: set[tuple[str, str]],
                 past: set[tuple[str, str]], sim: _Sim, seed: str) -> list[ClipRecord]:
    """One pass over ``pool`` in a shuffled order. Of ROUND_TRIES shuffles the one is kept
    that least often shows a clip twice in a row, repeats a neighbour pair of this video
    (``seen``), repeats one of an earlier video (``past``) or puts look-alikes side by side."""
    best: tuple[tuple[int, int, int, int], list[ClipRecord]] | None = None
    for attempt in range(ROUND_TRIES):
        rng = random.Random(f"{seed}/{attempt}")
        left = list(pool)
        order: list[ClipRecord] = []
        cost = [0, 0, 0, 0]
        cur = prev
        while left:
            def key(i: int) -> tuple:
                c = left[i].clip_id
                if cur is None:
                    return (False, False, False, False)
                return (c == cur, (cur, c) in seen, (cur, c) in past,
                        cur in sim.kw and sim.similar(cur, c))
            keys = [(*key(i), rng.random(), i) for i in range(len(left))]
            k = min(keys)
            for n in range(4):
                cost[n] += bool(k[n])
            nxt = left.pop(k[-1])
            order.append(nxt)
            cur = nxt.clip_id
        if best is None or tuple(cost) < best[0]:
            best = (tuple(cost), order)
        if not any(cost):
            break
    return best[1] if best else []


def _append_rounds(req: PlanRequest, beauty: list[PlanItem], ranked: list[ClipRecord],
                   scores: dict[str, float], sim: _Sim, past: set[tuple[str, str]],
                   means) -> tuple[list[PlanItem], list[int]]:
    """Items after the beauty part: passes over the footage until the video is long enough.
    The first pass leaves out the clips of the beauty part; the last one stops where the
    video is long enough and is trimmed to land on the duration."""
    target = float(req.duration_s)
    ids = [it.clip_id for it in beauty]
    seen = set(zip(ids, ids[1:]))
    in_beauty = set(ids)
    cur = ids[-1] if ids else None
    total = timeline_length(beauty)
    chosen: list[ClipRecord] = []
    starts: list[int] = []
    k = 0
    while ranked and total < target - _EPS:
        pool = [r for r in ranked if not (k == 0 and r.clip_id in in_beauty)]
        k += 1
        if not pool:
            continue
        if not starts:
            # more footage than the video has room for (nothing is shown twice yet): the
            # best clips are kept, as in a video that does not repeat its footage
            keep: list[ClipRecord] = []
            room = total
            for r in pool:  # ranked, best first
                if room >= target - _EPS:
                    break
                keep.append(r)
                room += _usable(r) - (DISSOLVE_S if (beauty or keep[:-1]) else 0.0)
            pool = keep
        pool.sort(key=lambda r: r.clip_id)
        order: list[ClipRecord] = []
        length = total
        # the whole pass is ordered, then cut where the video is long enough: the last
        # pass is the start of a full one, which leaves the order free to avoid repeats
        for r in _order_round(pool, cur, seen, past, sim, f"{req.name}/{k - 1}"):
            if length >= target - _EPS:
                break
            order.append(r)
            length += _usable(r) - (DISSOLVE_S if (beauty or chosen or order[:-1]) else 0.0)
        starts.append(len(beauty) + len(chosen))
        for r in order:
            if cur is not None:
                seen.add((cur, r.clip_id))
            cur = r.clip_id
        chosen += order
        total = length
    lengths = [_usable(r) for r in chosen]
    room = target - timeline_length(beauty) + (DISSOLVE_S if beauty else 0.0)
    while lengths:
        fitted = _trim(lengths, room)
        if fitted is not None:
            lengths = fitted
            break
        lengths.pop()  # clips already at their shortest: drop the last one instead
        chosen.pop()
    starts = [s for s in starts if s < len(beauty) + len(chosen)]
    items = [item_for(r, ln, scores[r.clip_id], means) for r, ln in zip(chosen, lengths)]
    return items, starts


def _with_rounds(req: PlanRequest, fps: Fraction, beauty: list[PlanItem], source: str,
                 eligible: list[ClipRecord], ranked: list[ClipRecord],
                 scores: dict[str, float], sim: _Sim, past: set[tuple[str, str]],
                 now: datetime) -> Plan:
    rest, starts = _append_rounds(req, beauty, ranked, scores, sim, past, video_means(eligible))
    items = beauty + rest
    total = timeline_length(items)
    shortfall = max(0.0, float(req.duration_s) - total)
    return Plan(request=req, fps=fps, items=items, total_s=total,
                shortfall_s=0.0 if shortfall <= 1e-6 else shortfall,
                opening_count=len(beauty), created=now, beauty_count=len(beauty),
                beauty_source=source, rounds=starts)


def rebuild_rounds(plan: Plan, clips: list[ClipRecord], ratings: dict[str, Rating],
                   last_used: dict[str, datetime], weights: Weights, now: datetime,
                   embeddings: dict[str, np.ndarray] | None = None,
                   theme_vec: np.ndarray | None = None,
                   past_pairs: set[tuple[str, str]] | None = None) -> Plan:
    """The plan with its beauty part kept as it is and everything after it laid out anew
    for ``plan.request.duration_s``."""
    now = _utc(now)
    beauty = list(plan.items[:plan.beauty_count])
    eligible = eligible_clips(plan.request.topics, clips, ratings, weights)
    theme = _theme_sims(eligible, embeddings, theme_vec)
    scores = {r.clip_id: clip_score(r, ratings.get(r.clip_id), last_used, now, weights,
                                    theme.get(r.clip_id), plan.fps)
              for r in eligible}
    ranked = sorted(eligible, key=lambda r: (-scores[r.clip_id], r.clip_id))
    # one colour balance for the whole video: a clip of the beauty part looks the same
    # when a round shows it again
    means = video_means(eligible)
    by_id = {r.clip_id: r for r in eligible}
    for i, it in enumerate(beauty):
        if it.clip_id in by_id:
            b, k = normalisation(by_id[it.clip_id], *means)
            beauty[i] = replace(it, norm_brightness=b, norm_temperature_k=k)
    return _with_rounds(plan.request, plan.fps, beauty, plan.beauty_source, eligible, ranked,
                        scores, _Sim(eligible, embeddings), past_pairs or set(), now)


def pick_beauty(plan: Plan, clip_ids: list[str], clips: list[ClipRecord],
                ratings: dict[str, Rating], last_used: dict[str, datetime], weights: Weights,
                now: datetime, embeddings: dict[str, np.ndarray] | None = None,
                theme_vec: np.ndarray | None = None,
                past_pairs: set[tuple[str, str]] | None = None) -> Plan:
    """The plan with the clips the editor ticked as its beauty part: each once, in the given
    order, at its full length; everything after it is laid out anew. No clip ticked: the
    planner's own choice again. Raises ValueError (naming the clips) when a ticked clip is
    not usable footage of the plan's topics."""
    order = list(dict.fromkeys(str(c) for c in clip_ids))
    if not order:
        return build_plan(plan.request, clips, ratings, last_used, weights, now, embeddings,
                          theme_vec, past_pairs)
    eligible = eligible_clips(plan.request.topics, clips, ratings, weights)
    by_id = {r.clip_id: r for r in eligible}
    missing = [c for c in order if c not in by_id]
    if missing:
        raise ValueError(", ".join(missing))
    means = video_means(eligible)
    beauty = [item_for(by_id[c], _usable(by_id[c]), (by_id[c].tech_score or 0.0) / 100.0, means)
              for c in order]
    base = replace(plan, items=beauty, beauty_count=len(beauty), beauty_source=BEAUTY_PICKED,
                   rounds=[])
    return rebuild_rounds(base, clips, ratings, last_used, weights, now, embeddings, theme_vec,
                          past_pairs)
