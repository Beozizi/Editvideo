"""Settings loaded from a TOML file."""
from __future__ import annotations

import socket
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass(frozen=True)
class Weights:
    tech: float = 1.0
    aesthetic: float = 1.0
    theme: float = 1.0
    stars: float = 1.0
    recency_half_life_days: float = 30.0
    recency_floor: float = 0.3
    min_tech_score: float = 40.0
    same_fps_bonus: float = 1.05


@dataclass(frozen=True)
class Settings:
    """Machine settings from config.toml.

    Everything but library_root (the footage on the NAS, only read) is on this machine.
    """
    ffmpeg_dir: Path
    library_root: Path
    cache_db: Path
    output_root: Path
    history_dir: Path   # ratings and usage history of this machine (<machine>.jsonl)
    machine_name: str
    weights: Weights = field(default_factory=Weights)
    source_cache: Path | None = None  # local copies of the originals; None: below output_root


HISTORY_SUBDIR = "lich-su"

_PATH_KEYS = ("ffmpeg_dir", "library_root", "cache_db", "output_root")


def load_settings(path: Path) -> Settings:
    """Keys of earlier versions (clone_root, shared_dir, nas_read_limit_mbps) are ignored:
    there is no server any more, so nothing of this machine may point at one."""
    path = Path(path)
    with path.open("rb") as f:
        data = tomllib.load(f)
    base = path.resolve().parent if not path.is_absolute() else path.parent

    def resolve(v: str) -> Path:
        p = Path(v)
        return p if p.is_absolute() else base / p

    weight_names = {f.name for f in fields(Weights)}
    w = {k: float(v) for k, v in data.get("weights", {}).items() if k in weight_names}
    paths = {k: resolve(data[k]) for k in _PATH_KEYS}
    return Settings(
        **paths,
        history_dir=(resolve(data["history_dir"]) if data.get("history_dir")
                     else paths["cache_db"].parent / HISTORY_SUBDIR),
        machine_name=data.get("machine_name") or socket.gethostname(),
        weights=Weights(**w),
        source_cache=resolve(data["source_cache"]) if data.get("source_cache") else None,
    )
