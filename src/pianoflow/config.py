"""Settings loaded from a TOML file."""
from __future__ import annotations

import socket
import hashlib
import os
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
    work_root: Path | None = None
    library_roots: tuple[Path, ...] = ()
    legacy_library_key: str = ""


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
    extra = data.get("additional_library_roots", [])
    if not isinstance(extra, list) or not all(isinstance(r, str) and r.strip() for r in extra):
        raise ValueError("Danh sách thư mục footage không hợp lệ.")
    return Settings(
        **paths,
        library_roots=(paths["library_root"], *(resolve(r) for r in extra)),
        legacy_library_key=data.get("legacy_library_key", ""),
        history_dir=(resolve(data["history_dir"]) if data.get("history_dir")
                     else paths["cache_db"].parent / HISTORY_SUBDIR),
        machine_name=data.get("machine_name") or socket.gethostname(),
        weights=Weights(**w),
        source_cache=resolve(data["source_cache"]) if data.get("source_cache") else None,
        work_root=resolve(data["work_root"]) if data.get("work_root") else None,
    )


def scratch_path(work_root: Path | None, target: Path, kind: str,
                 library: Path | tuple[Path, ...] | None) -> Path:
    """Project-specific temp directory. Never hand an editor-selected folder to cleanup."""
    if not work_root:
        if kind == "join":
            return target.parent / "_ghep-tam" / target.stem
        return target.parent / "_work"
    root = Path(work_root).resolve()
    dest = target.resolve()
    if not Path(work_root).is_absolute() or root == dest.parent:
        raise ValueError("Hãy chọn thư mục tạm riêng, khác thư mục xuất video.")
    roots = library if isinstance(library, tuple) else (library,)
    if any(p and root.is_relative_to(Path(p).resolve()) for p in roots):
        raise ValueError("Không dùng thư mục footage để lưu các đoạn tạm.")
    key = hashlib.sha256(os.path.normcase(str(dest)).encode("utf-8")).hexdigest()[:24]
    child = root / "_HM-work" / (kind + "-" + key)
    if child.resolve() != child or dest.is_relative_to(child):
        raise ValueError("Đường dẫn lưu đoạn tạm không an toàn. Hãy chọn thư mục khác.")
    return child
