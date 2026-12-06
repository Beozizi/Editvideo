"""Pick and order clips for one video.

Pure module: no ffmpeg, no file IO. Same inputs always give the same plan.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fractions import Fraction

import numpy as np

from .catalog import ClipRecord
from .config import Weights
from .shared import Rating
from .spec import (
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
        }
        return json.dumps(doc, ensure_ascii=False, indent=2)

    @staticmethod
    def from_json(s: str) -> Plan:
        d = json.loads(s)
        items = [PlanItem(**{**it, "src_fps": Fraction(it["src_fps"])}) for it in d["items"]]
        return Plan(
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
        if (r.topic in wanted and r.clone_rel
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
    return PlanItem(clip_id=rec.clip_id, rel_path=rec.rel_path, clone_rel=rec.clone_rel,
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

    def net(r: ClipRecord) -> float:
        return _usable(r) - DISSOLVE_S

    target = float(req.duration_s)
    # timeline length = sum(usable) - DISSOLVE*(n-1) = sum(usable - DISSOLVE) + DISSOLVE
    opening_goal = min(float(OPENING_S), target)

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
    return Plan(request=req, fps=fps, items=items, total_s=total, shortfall_s=shortfall,
                opening_count=_count_starting_before(items, OPENING_S), created=now)
