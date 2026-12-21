"""Freefall+ GUI — modern desktop agent interface (Qt 6 / PySide6).

Catppuccin Mocha dark theme, native KDE look, system light/dark,
fractional scaling, system tray, accessibility labels, keyboard
navigation. Connects to the Freefall+ brain on
ws://127.0.0.1:8765/v1/session.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

from PySide6.QtCore import (
    QCoreApplication, QObject, QPoint, QSettings, QSize, QSocketNotifier, Qt,
    QTimer, Signal, Slot,
)
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPalette, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QDialog, QDialogButtonBox, QFrame,
    QComboBox, QCompleter, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPushButton, QScrollArea, QSystemTrayIcon, QTextEdit, QVBoxLayout, QWidget,
)

import qasync

from freefall import __version__ as APP_VERSION
from freefall.providers.kilo import validate_key

# ── faulthandler ──────────────────────────────────────────────────────────
# Dump a traceback to crash.log on any native (segfault) crash so we have
# evidence even when Python can't raise an exception. Never logs keys or
# user text — just version/platform/last-action info.
import faulthandler as _fh

_CRASH_LOG_DIR = os.path.expanduser("~/.local/state/freefall")
try:
    os.makedirs(_CRASH_LOG_DIR, exist_ok=True)
    _CRASH_LOG_PATH = os.path.join(_CRASH_LOG_DIR, "crash.log")
    _fh_crash_file = open(_CRASH_LOG_PATH, "a", buffering=1)
    _fh.enable(file=_fh_crash_file)
except OSError:
    _CRASH_LOG_PATH = None
    _fh_crash_file = None

# ── transcript text sanitization ─────────────────────────────────────────
# Strip NUL/control chars and lone surrogates that corrupt Qt text layout
# and can trigger libharfbuzz crashes during paint.
_CONTROL_CHARS = "".join(chr(i) for i in range(32) if i not in (9, 10, 13))


def _sanitize_transcript_text(text: str) -> str:
    """Return text safe to insert into a QTextEdit.

    Strips NUL/control characters (except tab/newline/carriage-return) and
    lone surrogates so Qt's text shaping never receives invalid input.
    """
    if not text:
        return ""
    text = text.translate({ord(c): None for c in _CONTROL_CHARS})
    # Drop lone surrogates (invalid UTF-16) that Qt/harfbuzz can choke on.
    text = "".join(ch for ch in text if not (0xD800 <= ord(ch) <= 0xDFFF))
    return text


# ── crash logging ─────────────────────────────────────────────────────────
# Log unhandled exceptions to the startup log so desktop crashes are
# visible even when launched from the app menu (no terminal).
def _log_crash(exc_type, exc_value, exc_tb):
    import traceback as _tb
    _log_dir = os.path.expanduser("~/.local/state/freefall")
    try:
        os.makedirs(_log_dir, exist_ok=True)
        with open(os.path.join(_log_dir, "startup.log"), "a") as _f:
            _f.write(f"\n=== CRASH {exc_type.__name__}: {exc_value} ===\n")
            _tb.print_exception(exc_type, exc_value, exc_tb, file=_f)
    except OSError:
        pass
    # Also print to stderr in case launched from terminal
    print(f"Freefall+ crash: {exc_type.__name__}: {exc_value}", file=sys.stderr)
    _tb.print_exception(exc_type, exc_value, exc_tb)

sys.excepthook = _log_crash

BRAIN_URL = "ws://127.0.0.1:8765/v1/session"
BRAIN_CMD = [sys.executable, "-m", "freefall.cli", "serve", "--host", "127.0.0.1"]
# Single-instance socket lives in the user's runtime dir (0700, user-only) so
# only this user can connect. Falls back to /tmp if XDG_RUNTIME_DIR is unset.
_XDG_RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
SINGLE_INSTANCE_SOCKET = os.path.join(_XDG_RUNTIME, "freefall-plus-gui.sock")

# ── single-instance / brain-port helpers (module-level, testable) ───────
def _listener_pid_on_port(port: int) -> int | None:
    """PID of the process listening on TCP 127.0.0.1:<port>, or None.

    Uses psutil when available, else parses `ss` (present on Kubuntu). Works
    for the current user's own processes.
    """
    try:
        import psutil  # type: ignore

        for conn in psutil.net_connections(kind="inet"):
            try:
                laddr = conn.laddr
            except Exception:
                continue
            if laddr and laddr.port == port and conn.status == psutil.CONN_LISTEN:
                return conn.pid
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["ss", "-ltnpH", f"sport = :{port}"],
            capture_output=True, text=True, timeout=5,
        )
        m = re.search(r"pid=(\d+)", out.stdout or "")
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def _is_freefall_process(pid: int) -> bool:
    """True if /proc/<pid>/cmdline looks like a Freefall brain or GUI."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        return False
    tokens = cmd.lower().split()
    return any(t in ("freefall.cli", "freefall.gui", "freefall-plus",
                     "freefall-plus-gui") or t.endswith("/freefall-plus")
               or t.endswith("/freefall-plus-gui")
               or t.rsplit("/", 1)[-1].startswith(("freefall_", "freefall-"))
               for t in tokens)


def _stop_freefall_brain_on_port(port: int = 8765) -> int | None:
    """Terminate a Freefall brain listening on `port`. Returns PID stopped.

    Never kills a non-Freefall process on the port, so an unrelated app
    holding 8765 is left alone (and reported, not killed).
    """
    pid = _listener_pid_on_port(port)
    if pid is None or not _is_freefall_process(pid):
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return None
    for _ in range(50):  # up to ~5s for a clean exit
        try:
            os.kill(pid, 0)
        except OSError:
            return pid
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return pid


def _socket_alive(path: str) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def _socket_holder_pids(path: str) -> list[int]:
    """PIDs with an open fd on the UNIX socket at `path` (the owning GUI)."""
    inodes: set[str] = set()
    try:
        with open("/proc/net/unix") as f:
            for line in f:
                parts = line.split()
                # Num RefCount Protocol Flags Type St Inode Path...
                if len(parts) >= 8 and parts[-1] == path:
                    inodes.add(parts[6])
    except OSError:
        return []
    if not inodes:
        return []
    pids = []
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        fddir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fddir):
                try:
                    target = os.readlink(f"{fddir}/{fd}")
                except OSError:
                    continue
                if target.startswith("socket:") and target[8:-1] in inodes:
                    pids.append(pid)
                    break
        except OSError:
            continue
    return pids


def _single_instance_action(
    socket_path: str = SINGLE_INSTANCE_SOCKET,
) -> tuple[str, str | None]:
    """Decide single-instance behavior.

    Returns (action, old_version): 'start' (no live instance / stale socket),
    'focus' (same version), or 'replace' (different/unknown version — the
    caller must confirm, then call _replace_running_instance). Never silently
    focuses a stale window after an upgrade.
    """
    if not os.path.exists(socket_path):
        return "start", None
    if not _socket_alive(socket_path):
        try:  # stale socket left by a crashed instance
            os.unlink(socket_path)
        except OSError:
            pass
        return "start", None
    old_ver = send_version(socket_path)
    if old_ver == APP_VERSION:
        return "focus", old_ver
    return "replace", old_ver


def _replace_running_instance(old_ver: str | None, socket_path: str = SINGLE_INSTANCE_SOCKET) -> bool:
    """Stop the running Freefall+ GUI (and any brain orphan on 8765) so the
    current build can start. Returns True when the socket/port are clear.

    Graceful 'quit' handshake when the running build understands it, then
    falls back to terminating the socket holder (covers older builds that
    never learned the protocol). Never kills a non-Freefall process on 8765.
    """
    if old_ver is not None:
        send_quit(socket_path)  # best-effort graceful quit
    _stop_freefall_brain_on_port(8765)
    for pid in _socket_holder_pids(socket_path):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 4
    while time.time() < deadline:
        if not _socket_holder_pids(socket_path):
            break
        time.sleep(0.1)
    for pid in _socket_holder_pids(socket_path):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.time() + 3
    while time.time() < deadline:
        if not os.path.exists(socket_path):
            break
        if not _socket_alive(socket_path):
            try:
                os.unlink(socket_path)
            except OSError:
                pass
            break
        time.sleep(0.1)
    if _listener_pid_on_port(8765) is not None:
        _stop_freefall_brain_on_port(8765)
    return True

# ── Catppuccin Mocha palette ─────────────────────────────────────────────
BASE = "#1e1e2e"
MANTLE = "#181825"
CRUST = "#11111b"
TEXT = "#cdd6f4"
SUBTEXT = "#a6adc8"
SURFACE = "#313244"
OVERLAY = "#585b70"
BLUE = "#89b4fa"
GREEN = "#a6e3a1"
RED = "#f38ba8"
YELLOW = "#f9e2af"
PINK = "#f5c2e7"
TEAL = "#94e2d5"
ACCENT = "#ff7a18"  # Freefall+ orange — the Plus pops
SKY = "#89dceb"
SAP = "#74c7ec"


def catppuccin_mocha_stylesheet(dark: bool = True) -> str:
    if dark:
        return f"""
        QMainWindow {{ background-color: {CRUST}; }}
        QWidget {{ background-color: {CRUST}; color: {TEXT};
                   font-family: 'Segoe UI', 'Noto Sans', sans-serif; font-size: 13px; }}
        QFrame#sidebar {{ background-color: {MANTLE};
                          border-top-right-radius: 12px; border-bottom-right-radius: 12px; }}
        QFrame#card {{ background-color: {BASE}; border: 1px solid {OVERLAY}; border-radius: 8px; }}
        QLabel {{ color: {TEXT}; background-color: transparent; }}
        QLabel#muted {{ color: {SUBTEXT}; }}
        QLabel#heading {{ color: {BLUE}; font-size: 16px; font-weight: 600; }}
        QLabel#subheading {{ color: {SUBTEXT}; font-size: 11px; font-weight: 600; letter-spacing: 0.5px; }}
        QLineEdit {{ background-color: {MANTLE}; color: {TEXT}; border: 1px solid {OVERLAY};
                     border-radius: 6px; padding: 6px 10px; selection-background-color: {BLUE}; }}
        QLineEdit:focus {{ border-color: {BLUE}; }}
        QTextEdit {{ background-color: {MANTLE}; color: {TEXT}; border: 1px solid {OVERLAY};
                     border-radius: 6px; padding: 8px; }}
        QPushButton {{ background-color: {OVERLAY}; color: {TEXT}; border: none;
                       border-radius: 6px; padding: 8px 14px; font-weight: 500; }}
        QPushButton:hover {{ background-color: {TEAL}; color: {CRUST}; }}
        QPushButton:pressed {{ background-color: {SAP}; }}
        QPushButton:disabled {{ background-color: {CRUST}; color: {OVERLAY}; }}
        QPushButton#primary {{ background-color: {BLUE}; color: {CRUST}; }}
        QPushButton#primary:hover {{ background-color: {SKY}; }}
        QPushButton#danger {{ background-color: {RED}; color: {CRUST}; }}
        QPushButton#danger:hover {{ background-color: {PINK}; }}
        QPushButton#chip {{ background-color: {BASE}; color: {TEXT}; border: 1px solid {OVERLAY};
                            border-radius: 6px; padding: 6px 12px; text-align: left; }}
        QPushButton#chip:checked {{ background-color: {BLUE}; color: {CRUST}; border-color: {BLUE}; }}
        QPushButton#chip:hover {{ border-color: {BLUE}; }}
        QCheckBox {{ color: {TEXT}; spacing: 8px; }}
        QCheckBox::indicator {{ width: 18px; height: 18px; border: 1px solid {OVERLAY};
                                border-radius: 4px; background: {MANTLE}; }}
        QCheckBox::indicator:checked {{ background-color: {BLUE}; border-color: {BLUE}; }}
        QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
        QScrollBar::handle:vertical {{ background: {OVERLAY}; border-radius: 5px; min-height: 20px; }}
        QScrollBar::handle:vertical:hover {{ background: {SUBTEXT}; }}
        QDialog {{ background-color: {CRUST}; }}
        QDialogButtonBox QPushButton {{ min-width: 90px; }}
        """
    return f"""
    QMainWindow {{ background-color: #eff1f5; }}
    QWidget {{ background-color: #eff1f5; color: {BASE};
               font-family: 'Segoe UI', 'Noto Sans', sans-serif; font-size: 13px; }}
    QFrame#sidebar {{ background-color: #e6e9ef;
                      border-top-right-radius: 12px; border-bottom-right-radius: 12px; }}
    QFrame#card {{ background-color: #ffffff; border: 1px solid {OVERLAY}; border-radius: 8px; }}
    QLabel {{ color: {BASE}; background-color: transparent; }}
    QLabel#muted {{ color: {SUBTEXT}; }}
    QLabel#heading {{ color: {BLUE}; font-size: 16px; font-weight: 600; }}
    QLabel#subheading {{ color: {SUBTEXT}; font-size: 11px; font-weight: 600; letter-spacing: 0.5px; }}
    QLineEdit {{ background-color: #ffffff; color: {BASE}; border: 1px solid {OVERLAY};
                 border-radius: 6px; padding: 6px 10px; }}
    QLineEdit:focus {{ border-color: {BLUE}; }}
    QTextEdit {{ background-color: #ffffff; color: {BASE}; border: 1px solid {OVERLAY};
                 border-radius: 6px; padding: 8px; }}
    QPushButton {{ background-color: {OVERLAY}; color: {TEXT}; border: none;
                   border-radius: 6px; padding: 8px 14px; font-weight: 500; }}
    QPushButton:hover {{ background-color: {TEAL}; color: {CRUST}; }}
    QPushButton:pressed {{ background-color: {SAP}; }}
    QPushButton:disabled {{ background-color: #e6e9ef; color: {OVERLAY}; }}
    QPushButton#primary {{ background-color: {BLUE}; color: {CRUST}; }}
    QPushButton#primary:hover {{ background-color: {SKY}; }}
    QPushButton#danger {{ background-color: {RED}; color: {CRUST}; }}
    QPushButton#danger:hover {{ background-color: {PINK}; }}
    QPushButton#chip {{ background-color: #ffffff; color: {BASE}; border: 1px solid {OVERLAY};
                        border-radius: 6px; padding: 6px 12px; text-align: left; }}
    QPushButton#chip:checked {{ background-color: {BLUE}; color: {CRUST}; border-color: {BLUE}; }}
    QPushButton#chip:hover {{ border-color: {BLUE}; }}
    QCheckBox {{ color: {BASE}; spacing: 8px; }}
    QCheckBox::indicator {{ width: 18px; height: 18px; border: 1px solid {OVERLAY};
                            border-radius: 4px; background: #ffffff; }}
    QCheckBox::indicator:checked {{ background-color: {BLUE}; border-color: {BLUE}; }}
    QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {OVERLAY}; border-radius: 5px; min-height: 20px; }}
    QScrollBar::handle:vertical:hover {{ background: {SUBTEXT}; }}
    QDialog {{ background-color: #eff1f5; }}
    QDialogButtonBox QPushButton {{ min-width: 90px; }}
    """



# ── provider model catalogs ──────────────────────────────────────────────
PROVIDER_CATALOGS = {
    "kilo": {
        "label": "Kilo",
        "base": "https://ai-gateway.kilo.ai/api/v1",
        "key_env": "KILO_API_KEY",
        "key_hint": "kilo_pat_…  (or set KILO_API_KEY)",
        "default": "nvidia/nemotron-3.5-super-vl:free",
        "bundled": [
            "nvidia/nemotron-3.5-super-vl:free",
            "openrouter/free",
            "prime-intellect/intellect-4:free",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
            "kilo-auto/free",
        ],
        "note": "Free models first. NVIDIA free models are a trial and prompts may be logged — no private data.",
    },
    "nvidia": {
        "label": "NVIDIA",
        "base": "https://integrate.api.nvidia.com/v1",
        "key_env": "NVIDIA_API_KEY",
        "key_hint": "nvapi-…  (or set NVIDIA_API_KEY)",
        "default": "nvidia/nemotron-3.5-super-vl",
        "bundled": ["nvidia/nemotron-3.5-super-vl", "nvidia/nemotron-3-ultra-550b-a55b"],
        "note": "Free trial tier. NVIDIA may log prompts — no private data.",
    },
    "google": {
        "label": "Google",
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_env": "GOOGLE_API_KEY",
        "key_hint": "AIza…  (or set GOOGLE_API_KEY)",
        "default": "gemini-3.5-flash",
        "bundled": ["gemini-3.5-flash"],
        "note": "Google AI Studio free tier has rate limits; prompts may be used to improve Google products on free tier.",
    },
    "ollama": {
        "label": "Ollama (local)",
        "base": "http://localhost:11434/v1",
        "key_env": "OLLAMA_API_KEY",
        "key_hint": "no key needed — local Ollama",
        "default": "qwen3-vl:2b",
        "bundled": ["qwen3-vl:2b"],
        "note": "Fully local: nothing leaves this computer. Needs Ollama running; small models plan less well.",
    },
    "openrouter": {
        "label": "OpenRouter",
        "base": "https://openrouter.ai/api/v1",
        "key_env": "OPENROUTER_API_KEY",
        "key_hint": "sk-or-…  (or set OPENROUTER_API_KEY)",
        "default": "openrouter/free",
        "bundled": ["openrouter/free"],
        "note": "Free models first (ids ending :free). Screenshots/prompts go to OpenRouter and the model host.",
    },
}


def parse_model_catalog(payload: dict) -> list[dict]:
    """Parse an OpenAI-style /models payload into sorted model entries.

    Free first, then vision+tools, then vision, then tools, then name.
    Each entry: {id, free, vision, tools, context}.
    """
    out = []
    for m in (payload or {}).get("data", []) or []:
        mid = m.get("id") or ""
        if not mid:
            continue
        pricing = m.get("pricing") or {}
        try:
            free = float(pricing.get("prompt", 1)) == 0 and float(pricing.get("completion", 1)) == 0
        except (TypeError, ValueError):
            free = mid.endswith(":free") or mid.endswith("/free")
        free = free or mid.endswith(":free") or mid.endswith("/free")
        arch = m.get("architecture") or {}
        inputs = arch.get("input_modalities") or []
        vision = "image" in inputs
        tools = "tools" in (m.get("supported_parameters") or [])
        out.append({"id": mid, "free": free, "vision": vision, "tools": tools,
                    "context": m.get("context_length") or 0})
    out.sort(key=lambda e: (not e["free"], not (e["vision"] and e["tools"]),
                            not e["vision"], not e["tools"], e["id"]))
    return out


def model_label(entry: dict) -> str:
    badges = []
    if entry.get("free"):
        badges.append("Free")
    if entry.get("vision"):
        badges.append("vision")
    if entry.get("tools"):
        badges.append("tools")
    ctx = entry.get("context") or 0
    if ctx:
        badges.append(f"{ctx // 1000}K ctx" if ctx < 1_000_000 else f"{ctx / 1_000_000:g}M ctx")
    return entry["id"] + (f"  ·  {' · '.join(badges)}" if badges else "")


def fetch_model_catalog(provider: str, key: str = "") -> list[dict]:
    """GET /models for a provider (sync; call from a worker thread)."""
    import httpx
    base = PROVIDER_CATALOGS[provider]["base"]
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(timeout=20) as client:
        resp = client.get(f"{base}/models", headers=headers)
        resp.raise_for_status()
        return parse_model_catalog(resp.json())


async def validate_provider_key(provider: str, key: str) -> tuple[bool, str | None]:
    """Validate a key per provider without spending."""
    if provider == "kilo":
        return await validate_key(key)
    import httpx
    base = PROVIDER_CATALOGS[provider]["base"]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(f"{base}/models",
                                    headers={"Authorization": f"Bearer {key}"})
        if resp.status_code == 200:
            return True, None
        if resp.status_code in (401, 403):
            return False, f"key rejected by {provider} — check the key and try again"
        return False, f"{provider} returned HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"could not reach {provider}: {exc}"


# ── brain process ────────────────────────────────────────────────────────
class BrainProcess(QObject):
    """Starts/stops the Freefall brain subprocess, emits log lines.

    The brain is launched with the provider, model and API key the user
    selected in the GUI. The key goes only into the subprocess environment
    (never logged, never written to disk).
    """

    lineReceived = Signal(str, str)  # message, level

    def __init__(self, provider: str = "kilo", model: str | None = None, env: dict | None = None):
        super().__init__()
        self.proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self.provider = provider
        self.model = model
        self.extra_env = env or {}
        import secrets as _secrets
        self.owner_token = _secrets.token_hex(32)

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        if self.is_running():
            return True
        try:
            env = dict(os.environ)
            env.update(self.extra_env)
            # Brain subprocess must import freefall from the same tree as
            # this GUI (installed /usr/lib/freefall-plus/src or a checkout).
            _src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env["PYTHONPATH"] = _src + os.pathsep + env.get("PYTHONPATH", "")
            env["FREEFALL_OWNER_TOKEN"] = self.owner_token
            cmd = list(BRAIN_CMD)
            # Always pass --provider (even for kilo, the default). The brain
            # defaults to OpenRouter without it, which leaks the wrong model
            # and key requirement. Pass provider:model so the brain configures
            # the right provider and model.
            spec = self.model or self.provider
            if spec:
                # serve takes vendor:model via --provider; there is no
                # --model flag (passing one makes argparse kill the brain).
                cmd += ["--provider", spec]
            # Local decider needs no remote key and works offline for dry-run.
            cmd += ["--decider", "local"]
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
        except FileNotFoundError:
            self.lineReceived.emit("error: freefall CLI not found on PATH", "error")
            return False
        except OSError as exc:  # noqa: BLE001
            self.lineReceived.emit(f"error: cannot start brain: {exc}", "error")
            return False
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()
        return True

    def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            self.lineReceived.emit(f"[brain] {line}", "muted")

    def stop(self) -> None:
        if self.proc and self.is_running():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


# ── single-instance socket server ────────────────────────────────────────
class SingleInstanceServer(QObject):
    """Listens on a UNIX socket for 'focus' messages from second instances."""

    focusRequested = Signal()
    quitRequested = Signal()

    def __init__(self, socket_path: str = SINGLE_INSTANCE_SOCKET):
        super().__init__()
        self.socket_path = socket_path
        self._notifier: QSocketNotifier | None = None
        self._sock: socket.socket | None = None
        self._started = False

    def start(self) -> bool:
        if self._started:
            return True
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
            self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._sock.bind(self.socket_path)
            # 0600: only this user can connect to the single-instance socket.
            os.chmod(self.socket_path, 0o600)
            self._sock.listen(1)
            self._sock.setblocking(False)
            self._notifier = QSocketNotifier(self._sock.fileno(), QSocketNotifier.Type.Read)
            self._notifier.activated.connect(self._on_activated)
            self._started = True
            return True
        except OSError:
            return False

    def stop(self) -> None:
        if self._notifier:
            self._notifier.setEnabled(False)
            self._notifier = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
        except OSError:
            pass
        self._started = False

    @Slot()
    def _on_activated(self) -> None:
        if not self._sock:
            return
        try:
            conn, _ = self._sock.accept()
            with conn:
                data = conn.recv(1024)
                if data == b"focus":
                    self.focusRequested.emit()
                elif data.startswith(b"version"):
                    # reply while conn is still open (was closed too early)
                    conn.sendall(f"ver:{APP_VERSION}".encode())
                elif data == b"quit":
                    self.quitRequested.emit()
        except OSError:
            pass


def send_focus(socket_path: str = SINGLE_INSTANCE_SOCKET, timeout: float = 2.0) -> bool:
    """Send a 'focus' message to an already-running instance."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(b"focus")
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        sock.close()
        return True
    except OSError:
        return False


def send_version(socket_path: str = SINGLE_INSTANCE_SOCKET, timeout: float = 2.0) -> str | None:
    """Ask a running instance for its version. Returns 'x.y.z' or None."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(b"version")
        sock.shutdown(socket.SHUT_WR)
        data = sock.recv(1024)
        sock.close()
        if data.startswith(b"ver:"):
            return data[4:].decode("utf-8", "replace")
        return None
    except OSError:
        return None


def send_quit(socket_path: str = SINGLE_INSTANCE_SOCKET, timeout: float = 2.0) -> bool:
    """Ask a running instance to quit (stops its brain and exits)."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(b"quit")
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        sock.close()
        return True
    except OSError:
        return False


# Backward-compatible alias (tests import _send_focus)
_send_focus = send_focus


# ── cross-thread result carrier ──────────────────────────────────────────
class Bridge(QObject):
    """Signals for marshalling background-thread results to the GUI thread."""

    keyValidated = Signal(bool, str)      # ok, error_message
    setupDone = Signal(str, str)           # key, provider
    connected = Signal(bool)               # connected
    messageReceived = Signal(str)          # ws message text
    consentError = Signal()                # 1008 policy violation
    modelsRefreshed = Signal(str, object, str)  # provider, entries, error


# ── first-run setup dialog ──────────────────────────────────────────────
class FirstRunSetup(QDialog):
    """Modal first-run setup: provider chips, key entry, validation."""

    def __init__(self, parent: QWidget | None = None, bridge: Bridge | None = None):
        super().__init__(parent)
        self.setWindowTitle("Freefall+ — First-run setup")
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setObjectName("firstRunSetup")
        self.bridge = bridge or Bridge()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        heading = QLabel("Welcome to Freefall+")
        heading.setObjectName("heading")
        layout.addWidget(heading)

        sub = QLabel(
            "Choose a provider and enter your API key. The key is validated "
            "against the provider's model list and kept in memory only — "
            "never written to disk."
        )
        sub.setObjectName("subheading")
        sub.setWordWrap(True)
        layout.addWidget(sub)

        prov_label = QLabel("provider")
        prov_label.setObjectName("subheading")
        layout.addWidget(prov_label)

        self.provider_chips: dict[str, QPushButton] = {}
        self.selected_provider = "kilo"
        chip_group = QButtonGroup(self)
        chip_group.setExclusive(True)

        chips = [
            ("Kilo", "kilo", "kilo_pat_ key — free models first"),
            ("OpenRouter", "openrouter", "OPENROUTER_API_KEY"),
            ("Demo (no key)", "fake:demo", "no key required"),
        ]
        chip_row = QHBoxLayout()
        for label, value, desc in chips:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setObjectName("chip")
            btn.setProperty("provider", value)
            btn.setAccessibleName(f"{label} provider chip")
            btn.setAccessibleDescription(desc)
            if value == "kilo":
                btn.setChecked(True)
            chip_group.addButton(btn)
            self.provider_chips[value] = btn
            chip_row.addWidget(btn)
        chip_group.buttonToggled.connect(self._on_chip_toggled)
        layout.addLayout(chip_row)

        key_label = QLabel("api key")
        key_label.setObjectName("subheading")
        layout.addWidget(key_label)

        self.key_entry = QLineEdit()
        self.key_entry.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_entry.setPlaceholderText("kilo_pat_…  (or set KILO_API_KEY)")
        self.key_entry.setAccessibleName("API key entry")
        self.key_entry.setAccessibleDescription("Enter your Kilo API key starting with kilo_pat_")
        self.key_entry.textChanged.connect(lambda _: self.status_label.setText(""))
        layout.addWidget(self.key_entry)

        self.status_label = QLabel("")
        self.status_label.setObjectName("muted")
        layout.addWidget(self.status_label)

        self._validate_btn = QPushButton("validate & continue")
        self._validate_btn.setObjectName("primary")
        self._validate_btn.setAccessibleName("Validate key and continue")
        self._validate_btn.clicked.connect(self._validate)
        layout.addWidget(self._validate_btn)

        self._skip_btn = QPushButton("continue without key")
        self._skip_btn.setAccessibleName("Continue without API key")
        self._skip_btn.clicked.connect(lambda: self._done("", "fake:demo"))
        layout.addWidget(self._skip_btn)

        self._result: tuple[str, str] = ("", "fake:demo")
        self.bridge.keyValidated.connect(self._on_key_validated)

    def _on_chip_toggled(self, button: QPushButton, checked: bool) -> None:
        if not checked:
            return
        value = button.property("provider")
        if isinstance(value, str):
            self.selected_provider = value
        self._update_key_placeholder()

    def _update_key_placeholder(self) -> None:
        if self.selected_provider == "kilo":
            self.key_entry.setPlaceholderText("kilo_pat_…  (or set KILO_API_KEY env var)")
            self.key_entry.setText(os.environ.get("KILO_API_KEY", ""))
        elif self.selected_provider == "openrouter":
            self.key_entry.setPlaceholderText("sk-or-…  (or set OPENROUTER_API_KEY)")
            self.key_entry.setText(os.environ.get("OPENROUTER_API_KEY", ""))
        else:
            self.key_entry.setPlaceholderText("no key required")
            self.key_entry.setText("")

    def _validate(self) -> None:
        key = self.key_entry.text().strip()
        prov = self.selected_provider
        if prov == "fake:demo":
            self._done("", "fake:demo")
            return
        if not key:
            self.status_label.setText("enter a key")
            self.status_label.setStyleSheet(f"color: {RED};")
            return
        if prov == "kilo" and not key.startswith("kilo_pat_"):
            self.status_label.setText("key must start with kilo_pat_")
            self.status_label.setStyleSheet(f"color: {RED};")
            return

        self._validate_btn.setEnabled(False)
        self.status_label.setText("validating key…")
        self.status_label.setStyleSheet(f"color: {YELLOW};")

        def _run() -> None:
            try:
                ok, err = asyncio.run(validate_provider_key(prov, key))
                self.bridge.keyValidated.emit(ok, err or "unknown error")
            except Exception as exc:  # noqa: BLE001
                self.bridge.keyValidated.emit(False, str(exc))

        threading.Thread(target=_run, daemon=True).start()

    @Slot(bool, str)
    def _on_key_validated(self, ok: bool, error: str) -> None:
        self._validate_btn.setEnabled(True)
        if ok:
            os.environ["KILO_API_KEY"] = self.key_entry.text().strip()
            self._done(self.key_entry.text().strip(), self.selected_provider)
        else:
            self.status_label.setText(f"validation failed: {error}")
            self.status_label.setStyleSheet(f"color: {RED};")

    def _done(self, key: str, prov: str) -> None:
        self._result = (key, prov)
        self.accept()

    def result_pair(self) -> tuple[str, str]:
        return self._result


# ── 1008 consent error dialog ────────────────────────────────────────────
class ConsentErrorDialog(QDialog):
    """Shown on WebSocket 1008 policy violation. Offers retry or continue in dry-run."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Connection error — 1008")
        self.setModal(True)
        self.setMinimumWidth(400)
        self.setObjectName("consentErrorDialog")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(16)

        title = QLabel("1008 policy violation")
        title.setObjectName("heading")
        title.setStyleSheet(f"color: {RED};")
        layout.addWidget(title)

        msg = QLabel(
            "Missing consent or invalid session.create.\n"
            "Drive mode requires GUI consent (disabled until the consent dialog exists).\n"
            "Click Retry to attempt reconnection, or Close to keep using dry-run mode."
        )
        msg.setWordWrap(True)
        msg.setObjectName("muted")
        layout.addWidget(msg)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Retry | QDialogButtonBox.StandardButton.Close
        )
        retry_btn = buttons.button(QDialogButtonBox.StandardButton.Retry)
        retry_btn.setObjectName("primary")
        retry_btn.setAccessibleName("Retry connection")
        close_btn = buttons.button(QDialogButtonBox.StandardButton.Close)
        close_btn.setAccessibleName("Close and stay in dry-run")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


# ── main window ──────────────────────────────────────────────────────────
class FreefallGUI(QMainWindow):
    """Main Freefall+ window.

    All transcript writes go through logSignal so that background threads
    (brain pump, websocket runner) can call log() safely — the slot runs on
    the GUI thread via a queued connection. Widgets are NEVER touched from
    a non-GUI thread.
    """

    logSignal = Signal(str, str)  # message, level — queued to GUI thread

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Freefall+ {APP_VERSION}")
        self.setObjectName("freefallPlusMainWindow")
        self.setMinimumSize(900, 600)

        self.bridge = Bridge()

        # State
        self.brain: BrainProcess | None = None
        self.ws = None
        self._connected = False
        self._ws_thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._last_session_create: dict | None = None
        self.settings = QSettings("FreefallPlus", "FreefallPlus")
        self._models_by_provider: dict[str, list[dict]] = {}

        # Single-instance
        self.instance_server = SingleInstanceServer()
        self.instance_server.focusRequested.connect(self._bring_to_front)
        self.instance_server.quitRequested.connect(self._quit_app)
        self.instance_server.start()
        self._start_pending = False

        # UI
        self._build_ui()
        self._apply_theme()

        # Tray (after UI build so self.transcript exists for logging)
        self.tray: QSystemTrayIcon | None = None
        self._setup_tray()

        # Wire bridge signals to main window slots
        b = self.bridge
        b.keyValidated.connect(self._on_key_validated_main)
        b.connected.connect(self._on_connected)
        b.messageReceived.connect(self._on_message)
        b.consentError.connect(self._on_consent_error)
        b.modelsRefreshed.connect(self._on_models_refreshed)

        # Marshal log() calls onto the GUI thread (auto-connection:
        # direct when called from GUI thread, queued when called from
        # a background thread). This prevents cross-thread QWidget access
        # that corrupts Qt text layout and crashes libharfbuzz.
        self.logSignal.connect(self._do_log)

        # Shortcuts
        QShortcut(QKeySequence("Ctrl+Q"), self, self._quit_app)
        QShortcut(QKeySequence("Escape"), self, self._stop_brain_esc)
        QShortcut(QKeySequence("Ctrl+L"), self, self._focus_transcript)

        # Startup
        QTimer.singleShot(100, self._startup_sequence)

    # ── theme ────────────────────────────────────────────────────────────
    def _apply_theme(self) -> None:
        app = QApplication.instance()
        if app is None or not isinstance(app, QApplication):
            return
        oled = str(self.settings.value("theme", "system")) == "oled"
        dark = oled or self._is_system_dark(app)
        sheet = catppuccin_mocha_stylesheet(dark=dark)
        if oled:
            sheet = sheet.replace(CRUST, "#000000").replace(MANTLE, "#050505")
        self.setStyleSheet(sheet)
        palette = QPalette()
        if dark:
            palette.setColor(QPalette.ColorRole.Window, QColor(CRUST))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(TEXT))
            palette.setColor(QPalette.ColorRole.Base, QColor(MANTLE))
            palette.setColor(QPalette.ColorRole.Text, QColor(TEXT))
        else:
            palette.setColor(QPalette.ColorRole.Window, QColor("#eff1f5"))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(BASE))
            palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
            palette.setColor(QPalette.ColorRole.Text, QColor(BASE))
        app.setPalette(palette)

    def _is_system_dark(self, app: QApplication) -> bool:
        palette = app.palette()
        bg = palette.color(QPalette.ColorRole.Window)
        return bg.lightness() < 128

    # ── tray ─────────────────────────────────────────────────────────────
    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            self.log("system tray not available — window-only mode", "system")
            return
        self.tray = QSystemTrayIcon(self)
        self.tray.setToolTip("Freefall+")
        show_action = QAction("Show", self)
        show_action.triggered.connect(self._bring_to_front)
        stop_action = QAction("Stop", self)
        stop_action.triggered.connect(self._tray_stop)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit_app)
        menu = QMenu()
        menu.addAction(show_action)
        menu.addAction(stop_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _tray_stop(self) -> None:
        """Stop the brain from the tray (like clicking stop brain)."""
        if self.brain and self.brain.is_running():
            self.brain.stop()
            self.brain = None
            self.btn_brain.setText("start brain")
            self.btn_brain.setObjectName("primary")
            self.btn_brain.style().unpolish(self.btn_brain)
            self.btn_brain.style().polish(self.btn_brain)
            self.log("brain stopped (tray)", "system")
            self._on_connected(False)
        else:
            self.log("brain not running", "system")

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._bring_to_front()

    def _bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _cleanup_on_quit(self) -> None:
        """Stop the brain so no orphan keeps port 8765 after quit/crash/close.

        Safe to call repeatedly and when no brain is running.
        """
        try:
            if self.brain and self.brain.is_running():
                self.brain.stop()
            self.brain = None
            if getattr(self, "btn_brain", None) is not None:
                self.btn_brain.setText("start brain")
                self.btn_brain.setObjectName("primary")
        except Exception:  # noqa: BLE001
            pass

    def _quit_app(self) -> None:
        """Quit the app: stop the brain (no orphan) then exit."""
        self._cleanup_on_quit()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def closeEvent(self, event) -> None:
        # Stop the brain first so nothing is left holding port 8765 when we
        # hide to the tray or quit. With no tray, actually quit.
        event.ignore()
        self._cleanup_on_quit()
        if self.tray is not None:
            self.hide()
            self.tray.showMessage(
                "Freefall+", "Still running in the system tray.",
                QSystemTrayIcon.MessageIcon.Information, 2000,
            )
        else:
            self._quit_app()

    # ── UI build ─────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        hbox = QHBoxLayout(central)
        hbox.setContentsMargins(0, 0, 0, 0)
        hbox.setSpacing(0)

        # Sidebar
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(300)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(16, 20, 16, 20)
        side_layout.setSpacing(12)

        app_label = QLabel(f'Freefall<span style="color:{ACCENT}">+</span>')
        app_label.setObjectName("heading")
        app_label.setAccessibleName("Freefall Plus")
        app_label.setStyleSheet(f"color: {BLUE}; font-size: 22px; font-weight: 800;")
        side_layout.addWidget(app_label)
        tagline = QLabel("Linux desktop agent · free models first")
        tagline.setObjectName("muted")
        tagline.setWordWrap(True)
        tagline.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(tagline)
        self.setup_checklist = QLabel("Setup: ① provider  ② key  ③ model  ④ start brain")
        self.setup_checklist.setObjectName("muted")
        self.setup_checklist.setWordWrap(True)
        self.setup_checklist.setAccessibleName("Setup checklist")
        self.setup_checklist.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(self.setup_checklist)
        side_layout.addSpacing(8)

        self.status_pill = QLabel("disconnected")
        self.status_pill.setObjectName("muted")
        self.status_pill.setAccessibleName("connection status")
        self.status_pill.setStyleSheet(
            f"background-color: {OVERLAY}; color: {TEXT}; padding: 4px 10px; border-radius: 12px; font-size: 11px;"
        )
        side_layout.addWidget(self.status_pill)
        side_layout.addSpacing(16)

        prov_label = QLabel("provider")
        prov_label.setObjectName("subheading")
        side_layout.addWidget(prov_label)

        self.provider_chips: dict[str, QPushButton] = {}
        self.selected_provider = "kilo"
        chip_group = QButtonGroup(self)
        chip_group.setExclusive(True)

        for label, value in (("Kilo", "kilo"), ("OpenRouter", "openrouter"),
                             ("NVIDIA", "nvidia"), ("Google", "google"),
                             ("Ollama (local)", "ollama"), ("Demo", "fake:demo")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setObjectName("chip")
            btn.setProperty("provider", value)
            btn.setAccessibleName(f"{label} provider")
            if value == "kilo":
                btn.setChecked(True)
            chip_group.addButton(btn)
            self.provider_chips[value] = btn
            side_layout.addWidget(btn)
        chip_group.buttonToggled.connect(self._on_provider_chip_toggled)
        side_layout.addSpacing(8)

        model_label_w = QLabel("model")
        model_label_w.setObjectName("subheading")
        side_layout.addWidget(model_label_w)
        model_row = QHBoxLayout()
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.model_combo.setAccessibleName("Model selector")
        self.model_combo.setAccessibleDescription(
            "Choose a model. Free models are listed first. Type to search.")
        completer = QCompleter(self.model_combo.model(), self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self.model_combo.setCompleter(completer)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        model_row.addWidget(self.model_combo, stretch=1)
        self.btn_refresh_models = QPushButton("↻")
        self.btn_refresh_models.setAccessibleName("Refresh model list")
        self.btn_refresh_models.setToolTip("Refresh the model list from the provider")
        self.btn_refresh_models.clicked.connect(self._refresh_models)
        model_row.addWidget(self.btn_refresh_models)
        side_layout.addLayout(model_row)
        self.model_status = QLabel("")
        self.model_status.setObjectName("muted")
        self.model_status.setWordWrap(True)
        self.model_status.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(self.model_status)
        side_layout.addSpacing(8)

        mode_label = QLabel("mode")
        mode_label.setObjectName("subheading")
        side_layout.addWidget(mode_label)

        self.btn_dryrun = QPushButton("dry-run (safe)")
        self.btn_dryrun.setCheckable(True)
        self.btn_dryrun.setChecked(True)
        self.btn_dryrun.setObjectName("chip")
        self.btn_dryrun.setAccessibleName("Dry-run mode")
        self.btn_dryrun.setAccessibleDescription("Safe mode — no actions are taken")
        side_layout.addWidget(self.btn_dryrun)

        self.btn_live = QPushButton("guide (shows you)")
        self.btn_live.setCheckable(True)
        self.btn_live.setObjectName("chip")
        self.btn_live.setAccessibleName("Guide mode")
        self.btn_live.setAccessibleDescription("Guide mode — shows where to act, never clicks")
        side_layout.addWidget(self.btn_live)

        self.btn_drive = QPushButton("drive (acts on screen)")
        self.btn_drive.setCheckable(True)
        self.btn_drive.setEnabled(True)
        self.btn_drive.setObjectName("chip")
        self.btn_drive.setAccessibleName("Drive mode")
        self.btn_drive.setAccessibleDescription("Drive mode — acts on screen after your consent")
        side_layout.addWidget(self.btn_drive)

        drive_hint = QLabel(
            "Drive asks your consent first, then KDE\n"
            "asks again. Esc stops anytime."
        )
        drive_hint.setObjectName("muted")
        drive_hint.setWordWrap(True)
        drive_hint.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(drive_hint)
        self.selected_mode = "dry-run"
        self.drive_consented = False
        mode_group = QButtonGroup(self)
        mode_group.setExclusive(True)
        for _b in (self.btn_dryrun, self.btn_live, self.btn_drive):
            mode_group.addButton(_b)
        self.btn_dryrun.clicked.connect(lambda: self._set_mode("dry-run"))
        self.btn_live.clicked.connect(lambda: self._set_mode("guide"))
        self.btn_drive.clicked.connect(lambda: self._set_mode("drive"))
        side_layout.addSpacing(16)

        key_label = QLabel("api key")
        key_label.setObjectName("subheading")
        side_layout.addWidget(key_label)

        key_row = QHBoxLayout()
        self.key_entry = QLineEdit()
        self.key_entry.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_entry.setPlaceholderText("kilo_pat_…")
        self.key_entry.setAccessibleName("API key")
        self.key_entry.setAccessibleDescription("Enter your Kilo API key starting with kilo_pat_")
        self.key_entry.setText(os.environ.get("KILO_API_KEY", ""))
        key_row.addWidget(self.key_entry)

        self.btn_validate = QPushButton("validate")
        self.btn_validate.setObjectName("primary")
        self.btn_validate.setAccessibleName("Validate API key")
        self.btn_validate.clicked.connect(self._validate_key)
        key_row.addWidget(self.btn_validate)
        side_layout.addLayout(key_row)

        key_hint = QLabel("kilo_pat_…  (or set KILO_API_KEY)")
        key_hint.setObjectName("muted")
        key_hint.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(key_hint)

        self.key_status = QLabel("no key set")
        self.key_status.setObjectName("muted")
        self.key_status.setWordWrap(True)
        self.key_status.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(self.key_status)
        side_layout.addSpacing(16)

        safety_label = QLabel("safety & voice")
        safety_label.setObjectName("subheading")
        side_layout.addWidget(safety_label)

        self.safety_status = QLabel("safety checker: offline (local)")
        self.safety_status.setObjectName("muted")
        self.safety_status.setWordWrap(True)
        self.safety_status.setAccessibleName("Safety checker status")
        side_layout.addWidget(self.safety_status)

        self.health_status = QLabel("brain: stopped · key: not checked")
        self.health_status.setObjectName("muted")
        self.health_status.setWordWrap(True)
        self.health_status.setAccessibleName("Connection health")
        side_layout.addWidget(self.health_status)
        self.ptt_status = QLabel("voice: type, or hold-to-talk when a speech model is set — text always works")
        self.ptt_status.setObjectName("muted")
        self.ptt_status.setWordWrap(True)
        self.ptt_status.setAccessibleName("Push-to-talk status")
        side_layout.addWidget(self.ptt_status)
        side_layout.addSpacing(16)

        self.btn_theme = QPushButton("theme: system")
        self.btn_theme.setAccessibleName("Toggle OLED black theme")
        self.btn_theme.clicked.connect(self._toggle_theme)
        side_layout.addWidget(self.btn_theme)
        self.btn_help = QPushButton("shortcuts & about")
        self.btn_help.setAccessibleName("Keyboard shortcuts and about Freefall+")
        self.btn_help.clicked.connect(self._show_help)
        side_layout.addWidget(self.btn_help)
        self.btn_export = QPushButton("export activity log")
        self.btn_export.setAccessibleName("Export activity log")
        self.btn_export.clicked.connect(self._export_log)
        side_layout.addWidget(self.btn_export)
        self.btn_clear = QPushButton("clear transcript")
        self.btn_clear.setAccessibleName("Clear transcript")
        self.btn_clear.clicked.connect(self._clear_transcript)
        side_layout.addWidget(self.btn_clear)

        self.btn_quit = QPushButton("quit")
        self.btn_quit.setObjectName("danger")
        self.btn_quit.setAccessibleName("Quit Freefall+")
        self.btn_quit.clicked.connect(self._quit_app)
        side_layout.addWidget(self.btn_quit)

        version_label = QLabel(f"v{APP_VERSION}")
        version_label.setObjectName("muted")
        version_label.setStyleSheet(f"font-size: 10px; color: {SUBTEXT};")
        side_layout.addWidget(version_label)

        side_layout.addStretch()
        hbox.addWidget(sidebar)

        # Main content
        content = QFrame()
        content.setObjectName("card")
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(24, 24, 24, 24)
        content_layout.setSpacing(16)

        header = QHBoxLayout()
        self.btn_brain = QPushButton("start brain")
        self.btn_brain.setObjectName("primary")
        self.btn_brain.setAccessibleName("Start brain")
        self.btn_brain.clicked.connect(self._toggle_brain)
        header.addWidget(self.btn_brain)

        self.btn_connect = QPushButton("connect")
        self.btn_connect.setAccessibleName("Connect to brain")
        self.btn_connect.clicked.connect(self._try_connect)
        header.addWidget(self.btn_connect)

        header.addStretch()
        content_layout.addLayout(header)

        self.transcript = QTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setAccessibleName("Conversation transcript")
        self.transcript.setAccessibleDescription("Read-only transcript of brain messages and user input")
        content_layout.addWidget(self.transcript, stretch=1)

        input_row = QHBoxLayout()
        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("type a message…")
        self.input_field.setAccessibleName("Message input")
        self.input_field.returnPressed.connect(self._send)
        input_row.addWidget(self.input_field, stretch=1)

        self.btn_send = QPushButton("send")
        self.btn_send.setObjectName("primary")
        self.btn_send.setAccessibleName("Send message")
        self.btn_send.clicked.connect(self._send)
        input_row.addWidget(self.btn_send)
        content_layout.addLayout(input_row)

        hbox.addWidget(content, stretch=1)

        self._update_key_status(self.key_entry.text().strip())
        saved_prov = str(self.settings.value("provider", "kilo"))
        if saved_prov in self.provider_chips:
            self.selected_provider = saved_prov
            self._refresh_provider_chips()
        self._on_provider_change()

    # ── provider chip ────────────────────────────────────────────────────
    def _on_provider_chip_toggled(self, button: QPushButton, checked: bool) -> None:
        try:
            if not checked:
                return
            value = button.property("provider")
            if isinstance(value, str):
                self.selected_provider = value
            self._refresh_provider_chips()
            self._on_provider_change()
        except Exception as exc:  # noqa: BLE001
            self.log(f"provider change error: {exc}", "error")

    def _refresh_provider_chips(self) -> None:
        selected = self.selected_provider
        for value, btn in self.provider_chips.items():
            btn.setChecked(value == selected)

    def _on_provider_change(self) -> None:
        prov = self.selected_provider
        self.settings.setValue("provider", prov)
        cat = PROVIDER_CATALOGS.get(prov)
        if cat:
            self.key_entry.setPlaceholderText(cat["key_hint"])
            self.key_entry.setText(os.environ.get(cat["key_env"], ""))
            self.key_entry.setEnabled(True)
            self.btn_validate.setEnabled(True)
            self.model_combo.setEnabled(True)
            self.btn_refresh_models.setEnabled(True)
            self._populate_models(prov)
        else:
            self.key_entry.setPlaceholderText("no key required")
            self.key_entry.setText("")
            self.key_entry.setEnabled(False)
            self.btn_validate.setEnabled(False)
            self.model_combo.setEnabled(False)
            self.btn_refresh_models.setEnabled(False)
            self.model_status.setText("Demo mode — no model or key needed.")
        self._update_health()

    # ── model selector ───────────────────────────────────────────────────
    def _populate_models(self, prov: str) -> None:
        cat = PROVIDER_CATALOGS[prov]
        entries = self._models_by_provider.get(prov)
        if not entries:
            entries = [{"id": m, "free": m.endswith(":free") or m.endswith("/free"),
                        "vision": m == cat["default"], "tools": True, "context": 0}
                       for m in cat["bundled"]]
            self.model_status.setText(cat["note"] + " Bundled list — tap ↻ to refresh.")
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for e in entries:
            self.model_combo.addItem(model_label(e), e["id"])
        wanted = str(self.settings.value(f"model/{prov}", cat["default"]))
        idx = self.model_combo.findData(wanted)
        self.model_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.model_combo.blockSignals(False)

    def selected_model_id(self, prov: str | None = None) -> str:
        prov = prov or getattr(self, 'selected_provider', 'kilo')
        if prov not in PROVIDER_CATALOGS:
            return ""
        if not hasattr(self, "model_combo"):
            return PROVIDER_CATALOGS[prov]["default"]
        data = self.model_combo.currentData()
        text = self.model_combo.currentText().strip()
        # Editable combo: typed text wins if it looks like a model id.
        typed = text.split("·")[0].strip()
        if typed and "/" in typed:
            return typed
        return str(data or PROVIDER_CATALOGS[prov]["default"])

    def _on_model_changed(self, _idx: int) -> None:
        prov = self.selected_provider
        if prov in PROVIDER_CATALOGS:
            self.settings.setValue(f"model/{prov}", self.selected_model_id())
        self._update_health()

    def _refresh_models(self) -> None:
        prov = self.selected_provider
        if prov not in PROVIDER_CATALOGS:
            return
        self.btn_refresh_models.setEnabled(False)
        self.model_status.setText(f"refreshing {PROVIDER_CATALOGS[prov]['label']} models…")
        key = self.key_entry.text().strip()

        def _run() -> None:
            try:
                entries = fetch_model_catalog(prov, key)
                self.bridge.modelsRefreshed.emit(prov, entries, "")
            except Exception as exc:  # noqa: BLE001
                self.bridge.modelsRefreshed.emit(prov, [], str(exc))

        threading.Thread(target=_run, daemon=True).start()

    @Slot(str, object, str)
    def _on_models_refreshed(self, prov: str, entries: object, error: str) -> None:
        self.btn_refresh_models.setEnabled(True)
        if error or not entries:
            self.model_status.setText(
                "Couldn't refresh — showing the bundled list. "
                f"({error or 'empty list'})")
            self.log(f"model refresh failed for {prov}: {error}", "error")
            return
        self._models_by_provider[prov] = list(entries)  # type: ignore[arg-type]
        if prov == self.selected_provider:
            self._populate_models(prov)
            import datetime
            stamp = datetime.datetime.now().strftime("%H:%M")
            free_n = sum(1 for e in entries if e.get("free"))  # type: ignore[union-attr]
            self.model_status.setText(
                f"{len(entries)} models · {free_n} free · refreshed {stamp}. "  # type: ignore[arg-type]
                + PROVIDER_CATALOGS[prov]["note"])
        self.log(f"model list refreshed for {prov}: {len(entries)} models", "system")  # type: ignore[arg-type]

    def _update_health(self) -> None:
        if not hasattr(self, "health_status"):
            return
        brain = "running" if (self.brain and self.brain.is_running()) else "stopped"
        conn = "connected" if self._connected else "not connected"
        prov = self.selected_provider
        model = self.selected_model_id() if prov in PROVIDER_CATALOGS else "demo"
        self.health_status.setText(
            f"brain: {brain} · {conn} · {prov} · {model} · "
            f"mode: {getattr(self, 'selected_mode', 'dry-run')}")
        if hasattr(self, "setup_checklist"):
            key_ok = bool(getattr(self, "key_entry", None) and self.key_entry.text().strip()) or prov == "ollama" or prov not in PROVIDER_CATALOGS
            self.setup_checklist.setText(
                f"Setup: ✓ provider  {'✓' if key_ok else '②'} key  ✓ model  "
                f"{'✓ connected' if self._connected else '④ start brain'}")

    def _toggle_theme(self) -> None:
        oled = str(self.settings.value("theme", "system")) != "oled"
        self.settings.setValue("theme", "oled" if oled else "system")
        self.btn_theme.setText("theme: OLED black" if oled else "theme: system")
        self._apply_theme()

    def _show_help(self) -> None:
        self.log(
            "Freefall+ — the Linux desktop agent (the + is Linux-native "
            "control, free models first, Kilo/OpenRouter/NVIDIA/Google/"
            "Ollama built in). Shortcuts: Esc stop · Ctrl+Q quit · Ctrl+L "
            "transcript · Enter send. Privacy: prompts/screenshots go only "
            "to the provider you pick; NVIDIA/Google free tiers may log "
            "prompts; Ollama stays on this computer; your key lives in "
            "memory only, never on disk, wallet never required. Drive "
            "acts only after your consent here + KDE's dialog, with "
            "Approve/Reject on risky actions. Crash log: "
            "~/.local/state/freefall/crash.log", "system")

    # ── key validation ───────────────────────────────────────────────────
    def _update_key_status(self, key: str) -> None:
        if not key:
            self.key_status.setText("no key set")
            self.key_status.setStyleSheet(f"color: {SUBTEXT};")
            return
        prefix = key[:8] + "…" if len(key) > 8 else key
        self.key_status.setText(f"key entered ({prefix}) — validate to confirm")
        self.key_status.setStyleSheet(f"color: {YELLOW};")

    def _validate_key(self) -> None:
        key = self.key_entry.text().strip()
        if not key:
            self.key_status.setText("no key entered")
            self.key_status.setStyleSheet(f"color: {RED};")
            return
        prov = self.selected_provider
        if prov == "kilo" and not key.startswith("kilo_pat_"):
            msg = ("legacy JWT keys are not accepted — create a kilo_pat_ "
                   "Personal Access Token at kilo.ai" if key.startswith("eyJ")
                   else "key must start with kilo_pat_")
            self.key_status.setText(msg)
            self.key_status.setStyleSheet(f"color: {RED};")
            return
        if prov == "openrouter" and not key.startswith("sk-or-"):
            self.key_status.setText("OpenRouter keys start with sk-or-")
            self.key_status.setStyleSheet(f"color: {RED};")
            return

        self.btn_validate.setEnabled(False)
        self.key_status.setText("validating key…")
        self.key_status.setStyleSheet(f"color: {YELLOW};")

        def _run() -> None:
            try:
                ok, err = asyncio.run(validate_provider_key(prov, key))
                self.bridge.keyValidated.emit(ok, err or "unknown error")
            except Exception as exc:  # noqa: BLE001
                self.bridge.keyValidated.emit(False, str(exc))

        threading.Thread(target=_run, daemon=True).start()

    @Slot(bool, str)
    def _on_key_validated_main(self, ok: bool, error: str) -> None:
        self.btn_validate.setEnabled(True)
        if ok:
            prov = self.selected_provider
            label = PROVIDER_CATALOGS.get(prov, {}).get("label", prov)
            self.key_status.setText(f"key accepted by {label}")
            self.key_status.setStyleSheet(f"color: {GREEN};")
            if prov in PROVIDER_CATALOGS:
                os.environ[PROVIDER_CATALOGS[prov]["key_env"]] = self.key_entry.text().strip()
            self._update_health()
            self.log("key validated against GET /models — accepted", "system")
            if self._start_pending and not (self.brain and self.brain.is_running()):
                # User clicked Start brain before validating; now start it.
                self._start_pending = False
                self._start_brain()
            else:
                self.log("Key accepted — click Start brain.", "system")
        else:
            self.key_status.setText(f"validation failed: {error}")
            self.key_status.setStyleSheet(f"color: {RED};")
            self.log(f"key validation failed: {error}", "error")

    # ── modes / consent / log ────────────────────────────────────────────
    def _set_mode(self, mode: str) -> None:
        if mode == "drive" and not getattr(self, "drive_consented", False):
            answer = QMessageBox.question(
                self, "Allow Drive mode?",
                "Drive mode lets Freefall+ click and type on your screen "
                "after KDE's own sharing dialog. Risky actions still ask "
                "Approve/Reject first, and Esc stops everything instantly.\n\n"
                "Allow Drive for this session?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self.btn_dryrun.setChecked(True)
                self.selected_mode = "dry-run"
                self.log("Drive not consented — staying in dry-run", "system")
                return
            self.drive_consented = True
        self.selected_mode = mode
        self.log(f"mode: {mode}", "system")
        self._update_health()
        if self._connected:
            self.log("mode applies on next connect — stop/start brain to switch", "muted")

    def _export_log(self) -> None:
        try:
            import datetime, pathlib
            dest = pathlib.Path.home() / "Downloads" / (
                "freefall-plus-activity-" +
                datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".txt")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(self.transcript.toPlainText(), encoding="utf-8")
            self.log(f"activity log saved to {dest}", "system")
        except Exception as exc:  # noqa: BLE001
            self.log(f"could not export log: {exc}", "error")

    # ── brain ────────────────────────────────────────────────────────────
    def _model_for_provider(self, prov: str) -> str:
        """Default provider:model spec for the selected provider.

        Kilo uses its free vision+tool model; OpenRouter keeps its default
        (config already sets it); fake:demo needs no model.
        """
        if prov in PROVIDER_CATALOGS:
            vendor = "gemini" if prov == "google" else prov
            return f"{vendor}:{self.selected_model_id(prov)}"
        return ""

    def _start_brain(self) -> bool:
        """Start a brain with a key check and one-click port recovery.

        If a Freefall brain (not ours) is already listening on 8765, ask once
        to stop it and start a fresh one — no dead end, no lsof hints. If the
        port is held by a non-Freefall process, say so instead of killing it.
        Returns True if the brain was started.
        """
        # Build the env the brain needs: the API key goes only into the
        # subprocess environment (never logged, never written to disk).
        extra_env = {}
        prov = self.selected_provider
        key_required = prov in ("kilo", "openrouter", "nvidia", "google")
        key = ""
        cat = PROVIDER_CATALOGS.get(prov)
        if cat:
            key = self.key_entry.text().strip() or os.environ.get(cat["key_env"], "")
            if key:
                extra_env[cat["key_env"]] = key

        if key_required and not key:
            self.log(
                f"cannot start brain — {prov} needs an API key. "
                "Enter it above and validate, or set it in the environment, "
                "then click Start brain.",
                "error",
            )
            self._start_pending = True  # auto-start once a key validates
            return False

        # Port conflict: something else on 8765. If it's a Freefall brain we
        # don't own, offer one-click recovery; if it's not ours to kill, say so.
        holder = _listener_pid_on_port(8765)
        if holder is not None and not (self.brain and self.brain.is_running()):
            if _is_freefall_process(holder):
                answer = QMessageBox.question(
                    self,
                    "Another brain is running",
                    f"Freefall+ brain (PID {holder}) is already running on port 8765. Stop it and start a fresh brain?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    self.log("start cancelled — other brain left running", "system")
                    return False
                stopped = _stop_freefall_brain_on_port(8765)
                if stopped is None:
                    self.log("could not stop the other brain", "error")
                    return False
                self.log(f"stopped the other brain (PID {stopped})", "system")
            else:
                self.log(
                    f"port 8765 is in use by a non-Freefall process (PID {holder}); "
                    "Freefall+ needs it free — close that app and try again.",
                    "error",
                )
                return False

        self.brain = BrainProcess(provider=prov, env=extra_env, model=self._model_for_provider(prov))
        self.brain.lineReceived.connect(self._on_brain_line)
        if self.brain.start():
            self.btn_brain.setText("stop brain")
            self.btn_brain.setObjectName("danger")
            self.btn_brain.style().unpolish(self.btn_brain)
            self.btn_brain.style().polish(self.btn_brain)
            self.log(f"brain started — provider={prov}", "system")
            self._start_pending = False
            return True
        self.log("failed to start brain", "error")
        return False

    def _toggle_brain(self) -> None:
        if self.brain and self.brain.is_running():
            self.brain.stop()
            self.brain = None
            self.btn_brain.setText("start brain")
            self.btn_brain.setObjectName("primary")
            self.btn_brain.style().unpolish(self.btn_brain)
            self.btn_brain.style().polish(self.btn_brain)
            self.log("brain stopped", "system")
            self._on_connected(False)
        else:
            self._start_brain()

    def _stop_brain_esc(self) -> None:
        """Esc stops the running brain/task immediately, from anywhere.

        If no brain is running, Esc is a no-op (focus transcript moved to
        Ctrl+L). This is a hard stop: terminate then kill if needed.
        """
        if self.brain and self.brain.is_running():
            self.brain.stop()
            self.brain = None
            self.btn_brain.setText("start brain")
            self.btn_brain.setObjectName("primary")
            self.btn_brain.style().unpolish(self.btn_brain)
            self.btn_brain.style().polish(self.btn_brain)
            self.log("brain stopped (Esc)", "system")
            self._on_connected(False)

    @Slot(str, str)
    def _on_brain_line(self, message: str, level: str) -> None:
        self.log(message, level)

    # ── websocket ────────────────────────────────────────────────────────
    def _try_connect(self) -> None:
        if self._connected:
            self._disconnect()
            return
        self._last_session_create = None
        self._start_ws_thread()

    def _start_ws_thread(self) -> None:
        self._ws_thread = threading.Thread(target=self._ws_runner, daemon=True)
        self._ws_thread.start()

    def _ws_runner(self) -> None:
        self._ws_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._ws_loop)
        try:
            self._ws_loop.run_until_complete(self._ws_loop_main())
        finally:
            self._ws_loop.close()

    async def _ws_loop_main(self) -> None:
        import websockets
        while True:
            try:
                async with websockets.connect(BRAIN_URL) as ws:
                    self.ws = ws
                    self._connected = True
                    self.bridge.connected.emit(True)
                    self.log("connected to brain", "system")
                    # Send session.create (modes/platform/consent/owner).
                    await self._send_session_create(ws)
                    async for message in ws:
                        self.bridge.messageReceived.emit(message)
            except websockets.exceptions.ConnectionClosedError as exc:
                self._connected = False
                self.ws = None
                self.bridge.connected.emit(False)
                if exc.code == 1008:
                    self.bridge.consentError.emit()
                    return
                self.log(f"websocket closed (code {exc.code}): {exc}", "error")
                await asyncio.sleep(2)
            except ConnectionRefusedError:
                self._connected = False
                self.ws = None
                self.bridge.connected.emit(False)
                self.log(
                    "brain port already in use — another brain may be running. "
                    "Click Stop brain or quit the other instance, then retry.",
                    "error",
                )
                return
            except (ConnectionRefusedError, OSError):
                self._connected = False
                self.ws = None
                self.bridge.connected.emit(False)
                self.log("brain not reachable — retrying in 2s…", "muted")
                await asyncio.sleep(2)
            except Exception as exc:  # noqa: BLE001
                self._connected = False
                self.ws = None
                self.bridge.connected.emit(False)
                self.log(f"websocket error: {exc}", "error")
                await asyncio.sleep(2)

    async def _send_session_create(self, ws) -> None:
        """Send session.create to the brain after connecting.

        Advertises dry-run/guide/background/drive; drive_consent is true
        only after the in-app consent dialog. Logs a redacted payload.
        """
        import json as _json

        mode = getattr(self, "selected_mode", "dry-run")
        payload = {
            "mode": mode,
            "modes": ["dry-run", "guide", "background", "drive"],
            "platform": "linux",
            "displays": [{"id": 0}],
            "capabilities": [],
            "capture": "screen",
            "target_app": None,
            "drive_consent": bool(getattr(self, "drive_consented", False)),
            "confirmations": True,
            "app_notes": True,
        }
        # Owner proof: this GUI started the brain, so it may consent to
        # Drive. Token itself never crosses the socket (HMAC + nonce).
        if self.brain is not None and getattr(self.brain, "owner_token", None):
            import hashlib, hmac, secrets as _secrets
            nonce = _secrets.token_hex(24)
            payload["owner_nonce"] = nonce
            payload["owner_proof"] = hmac.new(
                self.brain.owner_token.encode(),
                b"freefall owner app\n" + nonce.encode(),
                hashlib.sha256).hexdigest()
        # Redact any key-like fields before logging.
        redacted = {k: ("[REDACTED]" if "key" in k.lower() or "token" in k.lower() else v) for k, v in payload.items()}
        self.log(f"session.create payload: {_json.dumps(redacted)}", "muted")
        self._last_session_create = payload
        # The brain's websocket handler expects {"type": "session.create",
        # "data": {...}}. Sending payload fields at the top level (no "data"
        # key) makes first["data"] raise KeyError, which the server turns
        # into ws.close(1008, "invalid session.create or missing consent").
        await ws.send(_json.dumps({"type": "session.create", "data": payload}))

    @Slot(bool)
    def _on_connected(self, connected: bool) -> None:
        self._connected = connected
        self.btn_connect.setText("disconnect" if connected else "connect")
        self.status_pill.setText("connected" if connected else "disconnected")
        if connected:
            self.status_pill.setStyleSheet(
                f"background-color: {GREEN}; color: {CRUST}; padding: 4px 10px; border-radius: 12px; font-size: 11px;"
            )
        else:
            self.status_pill.setStyleSheet(
                f"background-color: {RED}; color: {TEXT}; padding: 4px 10px; border-radius: 12px; font-size: 11px;"
            )

    @Slot(str)
    def _on_message(self, message: str) -> None:
        try:
            event = json.loads(message)
            kind = event.get("type", "")
            data = event.get("data") or {}
        except Exception:  # noqa: BLE001
            self.log(message[:300], "muted")
            return
        if kind == "session.created":
            self.log(f"session ready · {data.get('provider','')} · "
                     f"mode {getattr(self,'selected_mode','dry-run')}", "system")
        elif kind == "say":
            self.log(str(data.get("text", "")), "system")
        elif kind == "computer.label.updated":
            self.log(str(data.get("label", "")), "muted")
        elif kind == "error":
            self.log(f"error: {data.get('message') or data.get('code','')}", "error")
        elif kind == "confirm.request":
            self._ask_confirm(data)
        elif kind == "computer.commands":
            self._run_commands(data.get("cmds") or [])
        elif kind in ("task.updated", "computer.safety.started",
                      "computer.safety.finished", "live.state"):
            detail = data.get("title") or data.get("summary") or data.get("outcome") or ""
            self.log(f"{kind} {detail}".strip(), "muted")
        else:
            self.log(kind or message[:200], "muted")

    def _ask_confirm(self, data: dict) -> None:
        summary = str(data.get("summary") or "Risky action")
        answer = QMessageBox.question(
            self, "Approve this action?", summary,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        approved = answer == QMessageBox.StandardButton.Yes
        self.log(f"{'approved' if approved else 'rejected'}: {summary}", "system")
        if self.ws and self._ws_loop is not None:
            payload = json.dumps({"type": "confirm.reply", "data": {
                "confirm_id": data.get("confirm_id"), "approved": approved}})
            asyncio.run_coroutine_threadsafe(self.ws.send(payload), self._ws_loop)

    def _run_commands(self, cmds: list) -> None:
        mode = getattr(self, "selected_mode", "dry-run")
        results = []
        for item in cmds:
            line = str(item.get("line", ""))
            if mode in ("dry-run", "guide"):
                self.log(f"plan: {line}", "system")
                results.append({"cmd_id": item.get("cmd_id"), "ok": True,
                                "at": time.time()})
                continue
            try:
                from freefall.portal_linux import RemoteDesktop, execute_command_line
                if getattr(self, "_portal_rd", None) is None:
                    self._portal_rd = RemoteDesktop()
                ack = execute_command_line(self._portal_rd, line)
            except Exception as exc:  # noqa: BLE001
                ack = {"ok": False, "error": str(exc)}
                self.log(f"desktop control: {exc}", "error")
            self.log(f"{'did' if ack.get('ok') else 'failed'}: {line}", "system")
            results.append({"cmd_id": item.get("cmd_id"), **ack})
        if self.ws and self._ws_loop is not None and results:
            payload = json.dumps({"type": "computer.command.results",
                                  "data": {"results": results}})
            asyncio.run_coroutine_threadsafe(self.ws.send(payload), self._ws_loop)

    async def _send_task(self, text: str) -> None:
        # Send a fresh screenshot frame first (vision), then the task.
        try:
            from freefall.portal_linux import capture_screenshot_jpeg
            jpeg = await asyncio.to_thread(capture_screenshot_jpeg)
            import struct as _struct
            self._frame_seq = getattr(self, "_frame_seq", 0) + 1
            header = _struct.pack(">BdI", 1, time.time(), self._frame_seq)
            await self.ws.send(header + jpeg)
        except Exception as exc:  # noqa: BLE001
            self.log(f"no screenshot sent ({exc}) — task continues text-only",
                     "muted")
        await self.ws.send(json.dumps(
            {"type": "input.text.append", "data": {"text": text}}))

    def _disconnect(self) -> None:
        self._connected = False
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        self.bridge.connected.emit(False)
        self.log("disconnected", "system")

    @Slot()
    def _on_consent_error(self) -> None:
        dlg = ConsentErrorDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            # Retry only if the user changed something (provider/key/mode).
            # If the same session.create payload is rejected again, stop.
            self._retry_connect()
        else:
            self.log("staying in dry-run mode (1008 dismissed)", "system")
            if self.brain and self.brain.is_running():
                self.brain.stop()
                self.brain = None
                self.btn_brain.setText("start brain")
                self.btn_brain.setObjectName("primary")
                self.btn_brain.style().unpolish(self.btn_brain)
                self.btn_brain.style().polish(self.btn_brain)
                self.log("brain stopped — dry-run mode", "system")
            self._on_connected(False)

    def _retry_connect(self) -> None:
        """Retry connecting to the brain.

        If the same session.create payload was already rejected with 1008,
        retrying with the same payload would loop forever. Instead, show the
        user what to change.
        """
        if self._last_session_create is not None:
            self.log(
                "1008 retry blocked — same session.create was already rejected. "
                "Change provider, key, or mode, then click Connect again.",
                "error",
            )
            return
        self._try_connect()

    # ── input / transcript ───────────────────────────────────────────────
    def _focus_transcript(self) -> None:
        self.transcript.setFocus()

    def _clear_transcript(self) -> None:
        self.transcript.clear()
        self.log("transcript cleared", "system")

    def log(self, message: str, level: str = "system") -> None:
        # Route through a signal so cross-thread callers (websocket,
        # brain pump) are queued onto the GUI thread. Same-thread callers
        # run synchronously via AutoConnection.
        self.logSignal.emit(message, level)

    @Slot(str, str)
    def _do_log(self, message: str, level: str) -> None:
        """Append a line to the transcript (GUI thread only)."""
        color = {"system": BLUE, "muted": SUBTEXT, "error": RED, "warning": YELLOW}.get(level, TEXT)
        transcript = getattr(self, "transcript", None)
        if transcript is None:
            return
        transcript.setTextColor(QColor(color))
        transcript.append(_sanitize_transcript_text(message))

    def _send(self) -> None:
        text = self.input_field.text().strip()
        if not text:
            return
        self.input_field.clear()
        self.log(f"> {text}", "user")
        if self.ws and self._connected and self._ws_loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._send_task(text), self._ws_loop)
            except Exception as exc:  # noqa: BLE001
                self.log(f"send error: {exc}", "error")
        else:
            self.log("not connected — message not sent", "error")

    # ── startup ──────────────────────────────────────────────────────────
    def _startup_sequence(self) -> None:
        try:
            self.log("welcome to Freefall+", "system")
            key = os.environ.get("KILO_API_KEY", "").strip()
            if key:
                if self.brain and self.brain.is_running():
                    self._update_key_status(key)
                else:
                    self._start_brain()  # with one-click port recovery
            else:
                self._toggle_brain()  # logs "needs API key", stays off
                self._show_first_run_setup()
        except Exception as exc:  # noqa: BLE001
            self.log(f"startup error: {exc}", "error")

    def _show_first_run_setup(self) -> None:
        try:
            dlg = FirstRunSetup(self)  # dialog has its own bridge
            if dlg.exec() == QDialog.DialogCode.Accepted:
                key, prov = dlg.result_pair()
                self.selected_provider = prov
                self._refresh_provider_chips()
                self._on_provider_change()
                if key:
                    self.key_entry.setText(key)
                    os.environ["KILO_API_KEY"] = key
                    self._update_key_status(key)
                    self.log(f"first-run setup complete — {prov} provider configured", "system")
                    if not (self.brain and self.brain.is_running()):
                        self._start_brain()
                else:
                    self.log("first-run setup complete — demo mode (no key)", "system")
            else:
                self.log("first-run setup skipped — demo mode", "system")
        except Exception as exc:  # noqa: BLE001
            self.log(f"first-run setup error: {exc}", "error")

    # ── events ───────────────────────────────────────────────────────────
    def event(self, ev) -> bool:
        return super().event(ev)


# ── entry point ──────────────────────────────────────────────────────────
async def _amain() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("freefall-plus-gui")
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName("papabrosio")

    # Use a simple font to avoid harfbuzz text-shaping crashes on KDE Wayland.
    try:
        app.setFont(QFont("Sans Serif"))
    except Exception:  # noqa: BLE001
        pass

    # High-DPI / fractional scaling is on by default in Qt 6.

    # Startup logging for desktop debugging
    import os as _os
    import platform as _platform
    _log_dir = _os.path.expanduser("~/.local/state/freefall")
    _os.makedirs(_log_dir, exist_ok=True)
    with open(_os.path.join(_log_dir, "startup.log"), "a") as _f:
        _f.write(f"gui starting pid={_os.getpid()}\n")
        _f.write(f"  platform={_platform.system()} {_platform.release()}\n")
        _f.write(f"  python={_platform.python_version()}\n")
        try:
            from PySide6 import __version__ as _pyside_ver
            _f.write(f"  pyside6={_pyside_ver}\n")
        except Exception:
            pass
        _f.write(f"  qt_qpa_platform={_os.environ.get('QT_QPA_PLATFORM','<default>')}\n")

    # Single-instance handoff with version awareness: never silently focus a
    # stale window after an upgrade. If the running build differs (or its
    # version can't be read), offer to replace it.
    action, old_ver = _single_instance_action()
    if action == "focus":
        send_focus()
        return 0
    if action == "replace":
        shown = old_ver or "an unknown version"
        answer = QMessageBox.question(
            None,
            "Older Freefall+ is running",
            f"An older Freefall+ ({shown}) is already running. Quit it and start {APP_VERSION}? Its window and any brain will be closed.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return 0
        if not _replace_running_instance(old_ver):
            QMessageBox.warning(
                None,
                "Could not stop the other instance",
                "Freefall+ could not stop the running instance. Nothing was started.",
            )
            return 0
    # action == "start" (nothing, or a stale socket cleared) falls through to
    # create the new window.

    window = FreefallGUI()
    window.show()
    window.raise_()
    window.activateWindow()
    # Safety net: stop the brain on ANY app quit (crash, last window, etc.)
    app.aboutToQuit.connect(window._cleanup_on_quit)

    # Keep running until the application quits (window closed, tray Quit,
    # Esc stop, etc.). Returning here would stop the event loop before the
    # window is ever mapped on a real display.
    quit_future = asyncio.get_running_loop().create_future()
    app.aboutToQuit.connect(quit_future.set_result)
    try:
        await quit_future
    except asyncio.CancelledError:
        pass

    return 0


def main() -> int:
    return qasync.run(_amain())


if __name__ == "__main__":
    sys.exit(main())
