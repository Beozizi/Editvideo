"""Ratings and usage history of this machine, kept as JSONL files in its history folder.

The machine appends to its own ``<machine>.jsonl``; readers merge every ``*.jsonl`` file
of the folder (files copied in from another machine count too). A line that is half-written by another
machine (or otherwise corrupt) is skipped and never raises.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_INVALID_FILENAME_CHARS = '<>:"/\\|?*'


@dataclass(frozen=True)
class Rating:
    clip_id: str
    stars: int | None
    rejected: bool
    at: datetime
    machine: str


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _parse_at(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is not a string")
    return _utc(datetime.fromisoformat(value))


def _sanitise(machine: str) -> str:
    out = machine
    for ch in _INVALID_FILENAME_CHARS:
        out = out.replace(ch, "_")
    return out


class SharedStore:
    def __init__(self, shared_dir: Path, machine: str):
        self._dir = Path(shared_dir)
        self._machine = machine
        self._path = self._dir / f"{_sanitise(machine)}.jsonl"

    # ---- writing -------------------------------------------------------

    def add_rating(
        self,
        clip_id: str,
        *,
        stars: int | None = None,
        rejected: bool = False,
        at: datetime | None = None,
    ) -> None:
        when = _utc(at) if at is not None else datetime.now(timezone.utc)
        self._append({
            "t": "rating",
            "clip": clip_id,
            "stars": stars,
            "rejected": rejected,
            "at": when.isoformat(),
        })

    def add_usage(
        self,
        video_name: str,
        clip_ids: list[str],
        at: datetime | None = None,
    ) -> None:
        when = _utc(at) if at is not None else datetime.now(timezone.utc)
        self._append({
            "t": "usage",
            "video": video_name,
            "clips": list(clip_ids),
            "at": when.isoformat(),
        })

    def _append(self, obj: dict) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(obj, ensure_ascii=False) + "\n"
        with open(self._path, "ab") as f:
            # If a previous write was cut short (no trailing newline), start on a
            # fresh line so the truncated fragment cannot corrupt this record.
            if f.tell() > 0:
                with open(self._path, "rb") as r:
                    r.seek(-1, os.SEEK_END)
                    if r.read(1) != b"\n":
                        f.write(b"\n")
            f.write(payload.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())

    # ---- reading -------------------------------------------------------

    def _records(self):
        """Yield (machine, record_dict) for every parseable line in every file."""
        if not self._dir.is_dir():
            return
        for path in sorted(self._dir.glob("*.jsonl")):
            try:
                data = path.read_bytes()
            except OSError:
                continue
            machine = path.stem
            for raw in data.split(b"\n"):
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield machine, obj

    def ratings(self) -> dict[str, Rating]:
        latest: dict[str, Rating] = {}
        for machine, rec in self._records():
            try:
                if rec.get("t") != "rating":
                    continue
                clip = rec["clip"]
                stars = rec["stars"]
                rejected = rec["rejected"]
                if not isinstance(clip, str):
                    continue
                if stars is not None and type(stars) is not int:
                    continue
                if type(rejected) is not bool:
                    continue
                at = _parse_at(rec["at"])
            except (KeyError, ValueError, TypeError):
                continue
            cur = latest.get(clip)
            if cur is None or at > cur.at:
                latest[clip] = Rating(clip, stars, rejected, at, machine)
        return latest

    def usages(self) -> list[tuple[str, list[str], datetime]]:
        """(video name, clip ids in timeline order, time) of every finished video of the
        team, oldest first."""
        out: list[tuple[str, list[str], datetime]] = []
        for _machine, rec in self._records():
            try:
                if rec.get("t") != "usage":
                    continue
                clips = rec["clips"]
                video = rec["video"]
                if not isinstance(clips, list) or not isinstance(video, str):
                    continue
                at = _parse_at(rec["at"])
            except (KeyError, ValueError, TypeError):
                continue
            out.append((video, [c for c in clips if isinstance(c, str)], at))
        out.sort(key=lambda u: u[2])
        return out

    def last_used(self) -> dict[str, datetime]:
        result: dict[str, datetime] = {}
        for _machine, rec in self._records():
            try:
                if rec.get("t") != "usage":
                    continue
                clips = rec["clips"]
                if not isinstance(clips, list):
                    continue
                at = _parse_at(rec["at"])
            except (KeyError, ValueError, TypeError):
                continue
            for clip in clips:
                if not isinstance(clip, str):
                    continue
                if clip not in result or at > result[clip]:
                    result[clip] = at
        return result
