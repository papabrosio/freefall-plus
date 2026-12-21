"""KDE Wayland desktop control for Freefall+ via xdg-desktop-portal.

Screen capture: org.freedesktop.portal.Screenshot (JPEG bytes for the brain).
Input dispatch: org.freedesktop.portal.RemoteDesktop (pointer/keyboard),
behind the portal's own consent dialog. AT-SPI presence check for status.

Everything degrades with a named PortalError — never a silent no-op.
No keys, no user text are logged here.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
import uuid

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"


class PortalError(RuntimeError):
    pass


def _dbus():
    try:
        from PySide6.QtDBus import QDBusConnection, QDBusInterface
    except Exception as exc:  # noqa: BLE001
        raise PortalError(f"QtDBus unavailable: {exc}") from exc
    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        raise PortalError("no D-Bus session bus — are you logged into KDE?")
    return bus, QDBusInterface


def atspi_available() -> bool:
    """True when the AT-SPI accessibility bus name is owned."""
    try:
        out = subprocess.run(
            ["gdbus", "call", "--session", "--dest", "org.freedesktop.DBus",
             "--object-path", "/org/freedesktop/DBus",
             "--method", "org.freedesktop.DBus.NameHasOwner",
             "org.a11y.Bus"],
            capture_output=True, text=True, timeout=5)
        return "(true,)" in out.stdout
    except Exception:  # noqa: BLE001
        return False


def capture_screenshot_jpeg() -> bytes:
    """One screenshot as JPEG bytes via the Screenshot portal.

    KDE may show a consent prompt the first time. Raises PortalError with a
    plain-language reason on decline/timeout/failure.
    """
    bus, QDBusInterface = _dbus()
    from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
    from PySide6.QtDBus import QDBusMessage

    iface = QDBusInterface(PORTAL, PORTAL_PATH,
                           "org.freedesktop.portal.Screenshot", bus)
    token = "freefall_" + uuid.uuid4().hex[:16]
    result: dict = {}

    def on_response(code, results):
        result["code"] = int(code)
        result["results"] = dict(results) if isinstance(results, dict) else {}
        loop.quit()

    sender = bus.baseService().lstrip(":").replace(".", "_")
    req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
    bus.connect(PORTAL, req_path, "org.freedesktop.portal.Request",
                "Response", on_response)
    opts = {"handle_token": token, "interactive": False, "modal": True}
    reply = iface.call("Screenshot", "", opts)
    if reply.type() == QDBusMessage.MessageType.ErrorMessage:
        raise PortalError(f"screenshot portal refused: {reply.errorMessage()}")
    loop = QEventLoop()
    QTimer.singleShot(60_000, loop.quit)
    loop.exec()
    bus.disconnect(PORTAL, req_path, "org.freedesktop.portal.Request",
                   "Response", on_response)
    if result.get("code") != 0:
        raise PortalError("screen sharing was declined — approve the KDE "
                          "dialog to let Freefall+ see the screen")
    uri = str(result.get("results", {}).get("uri", ""))
    if not uri.startswith("file://"):
        raise PortalError("screenshot portal returned no image")
    path = uri[7:]
    try:
        from PIL import Image
        import io
        with Image.open(path) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=82)
            return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        raise PortalError(f"could not read screenshot: {exc}") from exc
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


_KEYSYMS = {
    "enter": 0xFF0D, "return": 0xFF0D, "esc": 0xFF1B, "escape": 0xFF1B,
    "tab": 0xFF09, "space": 0x20, "backspace": 0xFF08, "delete": 0xFFFF,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56,
    "up": 0xFF52, "down": 0xFF54, "left": 0xFF51, "right": 0xFF53,
    "ctrl": 0xFFE3, "control": 0xFFE3, "alt": 0xFFE9, "shift": 0xFFE1,
    "super": 0xFFEB, "meta": 0xFFEB, "cmd": 0xFFEB,
}


def keysym_for(name: str) -> int | None:
    n = name.strip().lower()
    if n in _KEYSYMS:
        return _KEYSYMS[n]
    if len(n) == 1 and n.isprintable():
        return ord(n)
    if n.startswith("f") and n[1:].isdigit() and 1 <= int(n[1:]) <= 12:
        return 0xFFBD + int(n[1:])  # F1 = 0xFFBE
    return None


class RemoteDesktop:
    """One RemoteDesktop portal session (consent dialog on first start)."""

    def __init__(self):
        self.session_handle: str | None = None
        self._bus = None

    def _call(self, iface_name, method, *args):
        from PySide6.QtDBus import QDBusMessage
        _, QDBusInterface = _dbus()
        iface = QDBusInterface(PORTAL, PORTAL_PATH, iface_name, self._bus)
        reply = iface.call(method, *args)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            raise PortalError(f"{method} refused: {reply.errorMessage()}")
        return reply.arguments()

    def _request(self, iface_name, method, *args, timeout_ms=120_000):
        """Portal request/response round-trip; returns results dict."""
        from PySide6.QtCore import QEventLoop, QTimer
        bus, _ = _dbus()
        self._bus = bus
        token = "freefall_" + uuid.uuid4().hex[:16]
        sender = bus.baseService().lstrip(":").replace(".", "_")
        req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        result: dict = {}
        loop = QEventLoop()

        def on_response(code, results):
            result["code"] = int(code)
            result["results"] = dict(results) if isinstance(results, dict) else {}
            loop.quit()

        bus.connect(PORTAL, req_path, "org.freedesktop.portal.Request",
                    "Response", on_response)
        args = list(args)
        # options dict is last arg in every portal call we make
        args[-1] = {**args[-1], "handle_token": token}
        self._call(iface_name, method, *args)
        QTimer.singleShot(timeout_ms, loop.quit)
        loop.exec()
        bus.disconnect(PORTAL, req_path, "org.freedesktop.portal.Request",
                       "Response", on_response)
        if result.get("code") != 0:
            raise PortalError("desktop control was declined — approve the "
                              "KDE dialog to let Freefall+ click and type")
        return result["results"]

    def ensure_session(self) -> None:
        if self.session_handle:
            return
        rd = "org.freedesktop.portal.RemoteDesktop"
        created = self._request(rd, "CreateSession",
                                {"session_handle_token": "freefall_" + uuid.uuid4().hex[:12]})
        handle = created.get("session_handle")
        if not handle:
            raise PortalError("portal did not create a remote-desktop session")
        self.session_handle = str(handle)
        # devices: 1=keyboard, 2=pointer
        self._request(rd, "SelectDevices", self.session_handle,
                      {"types": 3, "persist_mode": 2})
        started = self._request(rd, "Start", self.session_handle, "", {})
        if not started:
            raise PortalError("remote-desktop session did not start")

    def close(self) -> None:
        if self.session_handle and self._bus is not None:
            try:
                from PySide6.QtDBus import QDBusInterface
                iface = QDBusInterface(PORTAL, self.session_handle,
                                       "org.freedesktop.portal.Session", self._bus)
                iface.call("Close")
            except Exception:  # noqa: BLE001
                pass
        self.session_handle = None

    # -- input primitives -------------------------------------------------
    def _notify(self, method, *args):
        self.ensure_session()
        self._call("org.freedesktop.portal.RemoteDesktop", method,
                   self.session_handle, {}, *args)

    def move(self, x: float, y: float, stream: int = 0):
        self._notify("NotifyPointerMotionAbsolute", stream, float(x), float(y))

    def button(self, btn: int, pressed: bool):
        # linux input codes: BTN_LEFT 0x110, BTN_RIGHT 0x111, BTN_MIDDLE 0x112
        self._notify("NotifyPointerButton", btn, 1 if pressed else 0)

    def axis(self, dx: float, dy: float):
        self._notify("NotifyPointerAxis", float(dx), float(dy))

    def keysym(self, sym: int, pressed: bool):
        self._notify("NotifyKeyboardKeysym", sym, 1 if pressed else 0)


def execute_command_line(rd: RemoteDesktop, line: str) -> dict:
    """Execute one brain command line via the portal. Returns ack dict."""
    parts = shlex.split(line)
    if not parts:
        return {"ok": False, "error": "empty command"}
    verb, args = parts[0].lower(), parts[1:]
    try:
        if verb in ("say", "done", "note", "task", "wait", "inspect",
                    "point_at", "highlight", "circle", "arrow", "point"):
            if verb == "wait" and args:
                time.sleep(min(float(args[0]) / 1000.0, 10.0))
            return {"ok": True, "at": time.time()}
        if verb == "move":
            rd.move(float(args[0]), float(args[1]))
        elif verb in ("click", "double"):
            x, y = float(args[0]), float(args[1])
            btn = 0x110
            if "right" in args:
                btn = 0x111
            elif "middle" in args:
                btn = 0x112
            rd.move(x, y)
            for _ in range(2 if verb == "double" else 1):
                rd.button(btn, True)
                rd.button(btn, False)
        elif verb == "drag":
            x1, y1, x2, y2 = (float(a) for a in args[:4])
            rd.move(x1, y1)
            rd.button(0x110, True)
            rd.move(x2, y2)
            rd.button(0x110, False)
        elif verb == "scroll":
            x, y, dx, dy = (float(a) for a in args[:4])
            rd.move(x, y)
            rd.axis(dx, dy)
        elif verb == "type":
            text = " ".join(args)
            for ch in text:
                sym = keysym_for(ch) or ord(ch)
                rd.keysym(sym, True)
                rd.keysym(sym, False)
        elif verb in ("press", "hold", "release"):
            keys = args[0].split("+") if args else []
            syms = [keysym_for(k) for k in keys]
            if any(s is None for s in syms):
                return {"ok": False, "error": f"unknown key in {line!r}"}
            if verb in ("press", "hold"):
                for s in syms:
                    rd.keysym(s, True)
            if verb in ("press", "release"):
                for s in reversed(syms):
                    rd.keysym(s, False)
        elif verb == "open":
            target = " ".join(args)
            subprocess.Popen(["xdg-open", target],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return {"ok": False, "error": f"unsupported on Linux yet: {verb}"}
        return {"ok": True, "at": time.time()}
    except PortalError:
        raise
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{verb} failed: {exc}"}
