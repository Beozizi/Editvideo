import json
import os
import subprocess

# the apps under test must never look for a newer version on the internet
os.environ.setdefault("HM_UPDATE_URL", "off")
from pathlib import Path

import pytest


def _ffdir() -> Path:
    v = os.environ.get("PIANOFLOW_FFMPEG_DIR")
    if not v:
        pytest.skip("PIANOFLOW_FFMPEG_DIR not set")
    d = Path(v)
    if not (d / "ffmpeg.exe").exists():
        pytest.skip("ffmpeg.exe missing in PIANOFLOW_FFMPEG_DIR")
    return d


def _run(args):
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        cmd = " ".join(map(str, args))
        raise RuntimeError(f"ffmpeg failed ({r.returncode}): {cmd}\n{r.stderr}")


@pytest.fixture(scope="session")
def ff():
    from pianoflow.ffmpeg import FFmpeg

    return FFmpeg(_ffdir())


@pytest.fixture
def ffprobe_json():
    d = _ffdir()

    def probe(path: Path) -> dict:
        out = subprocess.run(
            [str(d / "ffprobe.exe"), "-v", "error", "-show_streams", "-show_format",
             "-of", "json", str(path)],
            check=True, capture_output=True, text=True,
        ).stdout
        return json.loads(out)

    return probe


@pytest.fixture
def make_clip(tmp_path):
    d = _ffdir()

    def make(name: str, seconds: float, fps: str = "30000/1001", size: str = "640x360",
             pattern: str = "testsrc2", color: str | None = None) -> Path:
        out = tmp_path / f"{name}.mp4"
        if pattern == "black":
            src = f"color=c={color or 'black'}:s={size}:r={fps}:d={seconds}"
        elif color is not None:
            src = f"color=c={color}:s={size}:r={fps}:d={seconds}"
        else:
            src = f"{pattern}=s={size}:r={fps}:d={seconds}"
        _run([d / "ffmpeg.exe", "-y", "-v", "error", "-f", "lavfi", "-i", src,
              "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
              "-x265-params", "log-level=error:colorprim=bt709:transfer=bt709:colormatrix=bt709",
              "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
              "-an", out])
        return out

    return make


@pytest.fixture
def make_tone(tmp_path):
    d = _ffdir()

    def make(name: str, seconds: float, freq: int = 440, volume_db: float = -20) -> Path:
        out = tmp_path / f"{name}.mp3"
        _run([d / "ffmpeg.exe", "-y", "-v", "error", "-f", "lavfi",
              "-i", f"sine=frequency={freq}:duration={seconds}:sample_rate=48000",
              "-af", f"volume={volume_db}dB", "-c:a", "libmp3lame", out])
        return out

    return make
