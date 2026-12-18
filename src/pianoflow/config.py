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

    nas_read_limit_mbps: average NAS read limit while cloning, in MB/s (MEGABYTES per
    second, 1 MB = 10^6 bytes) despite the "mbps" in the key name (ruling R22). Default 20.
    """
    ffmpeg_dir: Path
    library_root: Path
    clone_root: Path
    shared_dir: Path
    cache_db: Path
    output_root: Path
    machine_name: str
    nas_read_limit_mbps: float
    weights: Weights = field(default_factory=Weights)
    source_cache: Path | None = None  # local copies of the originals; None: below output_root


DEFAULT_NAS_READ_LIMIT_MB_S = 20.0

_PATH_KEYS = ("ffmpeg_dir", "library_root", "clone_root", "shared_dir", "cache_db", "output_root")


def load_settings(path: Path) -> Settings:
    path = Path(path)
    with path.open("rb") as f:
        data = tomllib.load(f)
    base = path.resolve().parent if not path.is_absolute() else path.parent

    def resolve(v: str) -> Path:
        p = Path(v)
        return p if p.is_absolute() else base / p

    weight_names = {f.name for f in fields(Weights)}
    w = {k: float(v) for k, v in data.get("weights", {}).items() if k in weight_names}
    return Settings(
        **{k: resolve(data[k]) for k in _PATH_KEYS},
        machine_name=data.get("machine_name") or socket.gethostname(),
        nas_read_limit_mbps=float(data.get("nas_read_limit_mbps", DEFAULT_NAS_READ_LIMIT_MB_S)),
        weights=Weights(**w),
        source_cache=resolve(data["source_cache"]) if data.get("source_cache") else None,
    )
