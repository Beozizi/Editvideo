"""Plumbing of the desktop app.

The app is a tiny web server bound to 127.0.0.1 plus a page shown in an app-style browser
window. Long work is done by running the normal ``pianoflow`` command line as a child process
and reading its (Vietnamese) output, so the apps never duplicate engine logic.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import APP_VERSION

STATIC_DIR = Path(__file__).resolve().parent / "static"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PROGRESS_RE = re.compile(r"^\s*\[\s*(\d{1,3})%\]\s*(.*)$")
MAX_BODY = 1_000_000
MAX_DRAIN = 256 * 1024 * 1024   # most of an oversized body is read off the socket before 413
LOG_KEEP = 400
LOG_SEND = 200
_CONTENT_TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript",
                  ".svg": "image/svg+xml"}


class UserError(Exception):
    """A message (Vietnamese) to show to the person using the app."""


# ------------------------------------------------------------------ files

def home() -> Path:
    """Folder holding config.toml and app_state.json (the unpacked package folder)."""
    return Path(os.environ.get("PIANOFLOW_HOME") or Path.cwd()).resolve()


def config_path() -> Path:
    return home() / "config.toml"


def read_raw_config(path: Path) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def norm_path(text: str) -> str:
    """What a person typed or pasted -> a path string safe to store in TOML."""
    path = str(text or "").strip().strip('"').replace("\\", "/")
    if re.fullmatch(r"[a-zA-Z]:/+", path):
        return path[:3]
    return path.rstrip("/")


def _toml_str(value: str) -> str:
    return '"' + str(value).replace("\\", "/").replace('"', "") + '"'


def write_config(path: Path, paths: dict[str, str], *,
                 additional_library_roots: tuple[str, ...] = (),
                 machine_name: str | None = None) -> None:
    """Write config.toml from the app's settings, keeping an existing [weights] block."""
    old = ""
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        pass
    m = re.search(r"(?ms)^\[weights\].*", old)
    lines = ["# Cấu hình Render Video HM. File này do phần Cài đặt của ứng dụng ghi ra."]
    lines += [f"{k} = {_toml_str(v)}" for k, v in paths.items()]
    if additional_library_roots:
        lines.append("additional_library_roots = [" +
                     ", ".join(_toml_str(v) for v in additional_library_roots) + "]")
    if machine_name:
        lines.append(f"machine_name = {_toml_str(machine_name)}")
    text = "\n".join(lines) + "\n"
    if m:
        text += "\n" + m.group(0).rstrip() + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class StateFile:
    """Small JSON file for things the app remembers between launches."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(self.data, dict):
                self.data = {}
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str, default=None):
        with self._lock:
            return self.data.get(key, default)

    def set(self, key: str, value) -> None:
        with self._lock:
            self.data[key] = value
            try:
                self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
            except OSError:
                pass


def fmt_time(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M %d/%m/%Y") if ts else ""


# ------------------------------------------------------------------ jobs

def parse_progress(line: str) -> tuple[int, str] | None:
    """'  [ 48%] Đang dựng đoạn 185/386' -> (48, 'Đang dựng đoạn 185/386')."""
    m = PROGRESS_RE.match(line)
    if not m:
        return None
    return max(0, min(100, int(m.group(1)))), m.group(2).strip()


class Job:
    """State of the one long task an app can run at a time (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.title = ""
        self.stage = ""
        self.pct: int | None = None
        self.result: str | None = None      # ok | fail | cancelled | confirm
        self.message = ""
        self.started: float | None = None
        self.finished: float | None = None
        self.cancelled = False
        self._log: deque[str] = deque(maxlen=LOG_KEEP)
        self._log_total = 0
        self._proc: subprocess.Popen | None = None

    def begin(self, title: str) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running, self.title, self.stage, self.pct = True, title, "Đang chuẩn bị ...", None
            self.result, self.message, self.cancelled = None, "", False
            self.started, self.finished = time.time(), None
            self._log.clear()
            self._log_total = 0
            return True

    def finish(self, result: str, message: str = "") -> None:
        with self._lock:
            self.running, self.result, self.message = False, result, message
            self.finished = time.time()
            self._proc = None
            if result == "ok":
                self.pct = 100

    def log(self, line: str) -> None:
        with self._lock:
            self._log.append(line)
            self._log_total += 1

    def set_stage(self, stage: str, pct: int | None = None) -> None:
        with self._lock:
            self.stage, self.pct = stage, pct

    def feed(self, line: str) -> None:
        """One output line of the child process: keep it and update the progress display."""
        self.log(line)
        got = parse_progress(line)
        if got:
            self.set_stage(got[1], got[0])
        elif line.startswith("Đang "):
            self.set_stage(line.strip(), None)

    def attach(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            self._proc = proc

    def stop(self) -> None:
        with self._lock:
            self.cancelled = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            # the CLI starts ffmpeg children: end the whole tree
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, creationflags=_NO_WINDOW)

    def snapshot(self) -> dict:
        with self._lock:
            return {"running": self.running, "title": self.title, "stage": self.stage,
                    "pct": self.pct, "result": self.result, "message": self.message,
                    "started": self.started, "finished": self.finished,
                    "elapsed": ((self.finished or time.time()) - self.started)
                    if self.started else 0,
                    "log": list(self._log)[-LOG_SEND:], "log_total": self._log_total}


def python_exe() -> str:
    """Console python next to the running interpreter (the apps start under pythonw)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.with_name("python.exe")).is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def launch_app(module: str, folder: Path | None = None, *args: str) -> None:
    """Start another app of this package (its own process and window), as its launcher does.
    args: extra arguments for the app, e.g. "--no-window" after a self-update."""
    exe = Path(python_exe())
    windowless = exe.with_name("pythonw.exe")
    folder = folder or home()
    env = dict(os.environ, PIANOFLOW_HOME=str(folder), PYTHONUTF8="1")
    env.pop("PYTHONHOME", None)
    try:
        subprocess.Popen([str(windowless if windowless.is_file() else exe), "-I", "-B", "-X", "utf8",
                          "-m", module, *args],
                         cwd=str(folder), env=env, creationflags=_NO_WINDOW)
    except OSError as e:
        raise UserError(f"Không mở được ứng dụng: {e}") from e


def run_cli(job: Job, args: list[str], config: Path) -> tuple[int, list[str]]:
    """Run ``pianoflow <args> --config <config>``; feed its output to the job.

    Returns (exit code, output lines). Exit code -1 means it was stopped by the user.
    """
    cmd = [python_exe(), "-I", "-B", "-X", "utf8", "-m", "pianoflow", *args, "--config", str(config)]
    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8",
               PIANOFLOW_HOME=str(config.resolve().parent))
    env.pop("PYTHONHOME", None)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", cwd=str(config.resolve().parent), env=env,
                            creationflags=_NO_WINDOW)
    job.attach(proc)
    lines: list[str] = []
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if line.strip():
            lines.append(line)
            job.feed(line)
    rc = proc.wait()
    job.attach(None)
    return (-1 if job.cancelled else rc), lines


def error_text(lines: list[str], fallback: str) -> str:
    """The most useful failure lines of a CLI run, for showing in the app."""
    picked = [ln.strip() for ln in lines
              if ln.startswith("  - ")       # the failed checks listed under KHÔNG ĐẠT
              or ln.strip().startswith(("Lỗi", "KẾT QUẢ: KHÔNG ĐẠT", "CẢNH BÁO", "Chi tiết lỗi"))]
    return "\n".join(picked[-6:]) if picked else (lines[-1].strip() if lines else fallback)


# ------------------------------------------------------------------ native dialogs / shell

_PICK_SCRIPT = r'''
import sys, tkinter
from tkinter import filedialog
kind, initial = sys.argv[1], sys.argv[2]
try:
    root = tkinter.Tk()
except tkinter.TclError:
    from pianoflow.app.win_dialog import choose
    sys.stdout.buffer.write(choose(kind, initial).encode("utf-8"))
    sys.exit(0)
root.withdraw()
root.attributes("-topmost", True)
if kind in ("font", "video", "png"):
    title, pattern = {
        "font": ("Chọn font chữ", "*.ttf *.otf"),
        "png": ("Chọn ảnh PNG", "*.png"),
        "video": ("Chọn video intro", "*.mp4 *.mov *.m4v *.mkv"),
    }[kind]
    p = filedialog.askopenfilename(parent=root, initialdir=initial or None,
        title=title, filetypes=[(title, pattern)])
elif kind == "file":
    p = filedialog.askopenfilename(parent=root, initialdir=initial or None,
        title="Chọn file LUT", filetypes=[("LUT (.cube)", "*.cube"), ("Tất cả", "*.*")])
elif kind == "xml":
    p = filedialog.askopenfilename(parent=root, initialdir=initial or None,
        title="Chọn file XML xuất từ Premiere", filetypes=[("XML", "*.xml"), ("Tất cả", "*.*")])
elif kind == "videos":
    p = chr(10).join(filedialog.askopenfilenames(parent=root, initialdir=initial or None,
        title="Chọn các video cần ghép (giữ Ctrl để chọn nhiều)",
        filetypes=[("Video", "*.mp4 *.mov *.m4v *.mkv"), ("Tất cả", "*.*")]))
elif kind == "save":
    p = filedialog.asksaveasfilename(parent=root, initialdir=initial or None,
        title="Lưu video ghép thành", defaultextension=".mp4", filetypes=[("MP4", "*.mp4")])
else:
    p = filedialog.askdirectory(parent=root, initialdir=initial or None, title="Chọn thư mục")
sys.stdout.buffer.write((p or "").encode("utf-8"))
'''


def _pick(kind: str, initial: str) -> str:
    start = initial if initial and Path(initial).exists() else ""
    if start and Path(start).is_file():
        start = str(Path(start).parent)
    try:
        r = subprocess.run([python_exe(), "-I", "-B", "-X", "utf8", "-c", _PICK_SCRIPT, kind, start],
                           capture_output=True, timeout=600, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return ""
    except OSError as e:
        raise UserError(f"Không mở được hộp chọn: {e}") from e
    if r.returncode != 0:   # a chooser that cannot start must not look like "cancelled"
        last = (r.stderr.decode("utf-8", errors="replace").strip().splitlines() or ["?"])[-1]
        raise UserError(f"Không mở được hộp chọn ({last}). Hãy gõ hoặc dán đường dẫn vào ô.")
    return r.stdout.decode("utf-8", errors="replace")


def pick_path(kind: str, initial: str = "") -> str:
    """Native Windows chooser (folder, .cube file, .xml file, or "save": the name of a new
    .mp4). '' when cancelled or unavailable."""
    return norm_path(_pick(kind if kind in ("file", "xml", "save", "font", "png", "video") else "folder", initial))


def pick_videos(initial: str = "") -> list[str]:
    """Native chooser for several video files at once; [] when cancelled."""
    return [norm_path(p) for p in _pick("videos", initial).splitlines() if p.strip()]


def open_in_explorer(path: Path) -> None:
    if not Path(path).exists():
        raise UserError(f"Không tìm thấy: {path}")
    os.startfile(str(path))  # noqa: S606 - opens a folder/report the app itself produced


def _browser_exe() -> str | None:
    roots = [os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
             os.environ.get("LOCALAPPDATA")]
    for rel in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
        for root in roots:
            if root and (Path(root) / rel).is_file():
                return str(Path(root) / rel)
    return None


def open_window(url: str) -> None:
    """Show the app in a chrome-less browser window (Edge/Chrome), else the default browser."""
    exe = _browser_exe()
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}", "--window-size=1320,900"],
                             creationflags=_NO_WINDOW)
            return
        except OSError:
            pass
    webbrowser.open(url)


# ------------------------------------------------------------------ http

class _Handler(BaseHTTPRequestHandler):
    server_version = "PianoFlow"

    def log_message(self, *_args) -> None:
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        self.send_response(code)
        text = ctype.startswith("text/") or ctype == "application/json"
        self.send_header("Content-Type", ctype + "; charset=utf-8" if text else ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json")

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self) -> None:  # noqa: N802
        app = self.server.app
        if not self._host_ok():
            self._send(403, b"forbidden", "text/plain")
            return
        path = self.path.split("?", 1)[0]
        if path == "/api/ping":
            self._json({"app": app.app_id, "version": APP_VERSION, "home": str(home()),
                        "busy": bool(app.is_busy() if hasattr(app, "is_busy")
                                     else app.job.snapshot()["running"])})
        elif path == "/api/state":
            self._json({**app.state(), "version": APP_VERSION})
        elif path in ("/", "/index.html"):
            self._static(app.page)
        elif path.startswith("/static/"):
            self._static(path[len("/static/"):])
        else:
            extra = getattr(app, "get", None)  # app-specific files (thumbnails, previews)
            found = extra(path) if extra else None
            if found is None:
                self._send(404, b"not found", "text/plain")
            else:
                self._send(200, found[0], found[1], cache=found[2])

    def _static(self, name: str) -> None:
        f = STATIC_DIR / name
        if "/" in name or "\\" in name or f.suffix not in _CONTENT_TYPES or not f.is_file():
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, f.read_bytes(), _CONTENT_TYPES[f.suffix])

    def do_POST(self) -> None:  # noqa: N802
        app = self.server.app
        # always take the body off the socket first: answering before the client finished
        # sending makes Windows reset the connection instead of delivering the answer
        try:
            size = int(self.headers.get("Content-Length") or 0)
            # A full 4K RGBA PNG plus its base64 envelope. Keep other routes small.
            limit = (48 * 1024 * 1024 if self.path in ("/api/start", "/api/plan_edit")
                     and self._host_ok() and self.headers.get("X-PianoFlow") == "1" else MAX_BODY)
            if size < 0 or size > limit:
                # Drain (and drop) the body first, as above, else Windows resets the
                # connection and the page sees a network error instead of this answer.
                left = min(size, MAX_DRAIN)
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    left -= len(chunk)
                self._json({"ok": False, "error": "Dữ liệu quá lớn. Hãy thu nhỏ PNG intro."}, 413)
                return
        except ValueError:
            size = 0
        raw = self.rfile.read(size) if size else b""
        # the custom header cannot be sent by another website without a CORS preflight,
        # which this server never grants
        if not self._host_ok() or self.headers.get("X-PianoFlow") != "1":
            self._send(403, b"forbidden", "text/plain")
            return
        if not self.path.startswith("/api/"):
            self._send(404, b"not found", "text/plain")
            return
        try:
            data = json.loads(raw or b"{}")
            if not isinstance(data, dict):
                raise ValueError("body")
        except ValueError:
            self._json({"ok": False, "error": "Dữ liệu gửi lên không hợp lệ."}, 400)
            return
        try:
            out = app.post(self.path[len("/api/"):], data) or {}
            self._json({"ok": True, **out})
        except UserError as e:
            self._json({"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001 - never leave the page without an answer
            self._json({"ok": False, "error": f"Lỗi không mong muốn: {type(e).__name__}: {e}"})


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, port: int, app) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.app = app


def running_instance(port: int, app_id: str) -> dict | None:
    """Ping answer of an instance of this app already listening on the port, else None."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            info = json.loads(r.read())
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return info if isinstance(info, dict) and info.get("app") == app_id else None


def already_running(port: int, app_id: str) -> bool:
    return running_instance(port, app_id) is not None


def _same_install(info: dict) -> bool:
    try:
        same_home = Path(info.get("home", "")).resolve() == home()
    except OSError:
        same_home = False
    return info.get("version") == APP_VERSION and same_home


def _ask_to_quit(port: int, app_id: str, wait_s: float = 15.0) -> bool:
    """Tell another (older / other-folder) instance to exit; True once the port is free."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "X-PianoFlow": "1"})
    try:
        urllib.request.urlopen(req, timeout=5).read()
    except (OSError, urllib.error.URLError):
        pass
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if running_instance(port, app_id) is None:
            return True
        time.sleep(0.5)
    return False


APP_LOG_NAME = "pianoflow_app_loi.log"


def write_app_log(text: str) -> None:
    """The apps run without a console: startup problems go to a file next to the launcher."""
    try:
        (home() / APP_LOG_NAME).write_text(
            f"{datetime.now():%Y-%m-%d %H:%M:%S}\n{text}\n", encoding="utf-8")
    except OSError:
        pass


def run_app(make_app, port: int, argv: list[str]) -> int:
    try:
        return serve(make_app(), port, show="--no-window" not in argv)
    except Exception:  # noqa: BLE001 - nothing may be lost silently under pythonw
        write_app_log(traceback.format_exc())
        return 1


def serve(app, port: int, *, show: bool = True) -> int:
    """Run the app until it asks to exit. A second launch just shows the running one."""
    url = f"http://127.0.0.1:{port}/"
    other = running_instance(port, app.app_id)
    if other is not None:
        # same install, or another one that is in the middle of work: just show it.
        # An idle instance of another version/folder is replaced by this one, otherwise a
        # freshly unpacked update would silently keep showing the old program.
        if _same_install(other) or other.get("busy") or not _ask_to_quit(port, app.app_id):
            if show:
                open_window(url)
            return 0
        time.sleep(1.0)     # let the old process release the port
    try:
        server = AppServer(port, app)
    except OSError as e:
        write_app_log(f"Không mở được cổng {port} trên máy này (có chương trình khác đang "
                      f"dùng): {e}")
        return 1
    app.on_started(server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if show:
        open_window(url)
    try:
        while not app.should_exit():
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    app.job.stop()
    server.shutdown()
    return 0
