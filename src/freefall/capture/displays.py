"""Display enumeration and cursor position: Quartz on macOS, Win32 on Windows."""

from __future__ import annotations

import sys

from ..types import DisplayGeometry


def _quartz():
    import Quartz  # noqa: N813

    return Quartz


def _list_displays_quartz() -> list[DisplayGeometry]:
    Q = _quartz()
    err, ids, count = Q.CGGetActiveDisplayList(16, None, None)
    if err:
        return []
    main = Q.CGMainDisplayID()
    out = []
    for did in list(ids)[:count]:
        b = Q.CGDisplayBounds(did)
        mode = Q.CGDisplayCopyDisplayMode(did)
        scale = 1.0
        if mode is not None and Q.CGDisplayModeGetWidth(mode):
            scale = Q.CGDisplayModeGetPixelWidth(mode) / Q.CGDisplayModeGetWidth(mode)
        out.append(
            DisplayGeometry(
                display_id=int(did),
                x=float(b.origin.x),
                y=float(b.origin.y),
                width_pt=float(b.size.width),
                height_pt=float(b.size.height),
                scale=float(scale),
                is_main=int(did) == int(main),
            )
        )
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def _cursor_position_quartz() -> tuple[float, float]:
    Q = _quartz()
    p = Q.CGEventGetLocation(Q.CGEventCreate(None))
    return float(p.x), float(p.y)


def _list_displays_linux() -> list[DisplayGeometry]:
    """Best-effort Linux display enumeration via xrandr; falls back to session info."""
    import shutil
    import subprocess

    xrandr = shutil.which("xrandr")
    if xrandr:
        try:
            out = subprocess.check_output([xrandr, "--query"], text=True, timeout=3)
        except Exception:
            out = ""
        displays: list[DisplayGeometry] = []
        main = None
        for line in out.splitlines():
            if " connected " not in line:
                continue
            parts = line.split()
            name = parts[0]
            is_main = "primary" in line
            # Parse geometry like "1920x1080+0+0" or "1920x1080+0+0  (normal left inverted right x axis y axis)"
            geom = next((p for p in parts if "+" in p and "x" in p), None)
            if geom:
                size, off = geom.split("+", 1)
                w, h = size.split("x")
                xoff, yoff = off.split("+")
            else:
                w, h, xoff, yoff = "0", "0", "0", "0"
            displays.append(
                DisplayGeometry(
                    display_id=hash(name) & 0xFFFF,
                    x=float(xoff),
                    y=float(yoff),
                    width_pt=float(w),
                    height_pt=float(h),
                    scale=1.0,
                    is_main=is_main,
                )
            )
            if is_main:
                main = displays[-1]
        if not displays:
            # Single fallback display
            displays.append(DisplayGeometry(display_id=0, x=0, y=0, width_pt=1920, height_pt=1080, scale=1.0, is_main=True))
        displays.sort(key=lambda d: (not d.is_main, d.x, d.y))
        return displays
    # No xrandr (likely Wayland): report session type as one logical display
    session_type = __import__("os").environ.get("XDG_SESSION_TYPE", "unknown")
    return [DisplayGeometry(display_id=0, x=0, y=0, width_pt=1920, height_pt=1080, scale=1.0, is_main=True)]


def _cursor_position_linux() -> tuple[float, float]:
    import shutil
    import subprocess

    xdotool = shutil.which("xdotool")
    if xdotool:
        try:
            out = subprocess.check_output([xdotool, "getmouselocation", "--shell"], text=True, timeout=3)
        except Exception:
            return (0.0, 0.0)
        x = y = 0
        for line in out.splitlines():
            if line.startswith("X="):
                x = int(line.split("=", 1)[1])
            elif line.startswith("Y="):
                y = int(line.split("=", 1)[1])
        return (float(x), float(y))
    return (0.0, 0.0)


def list_displays() -> list[DisplayGeometry]:
    if sys.platform == "win32":
        from .displays_win import list_displays as _win_list

        return _win_list()
    if sys.platform == "linux":
        return _list_displays_linux()
    return _list_displays_quartz()


def cursor_position() -> tuple[float, float]:
    if sys.platform == "win32":
        from .displays_win import cursor_position as _win_cursor

        return _win_cursor()
    if sys.platform == "linux":
        return _cursor_position_linux()
    return _cursor_position_quartz()


def display_at(x: float, y: float, displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    for d in displays or list_displays():
        if d.x <= x < d.x + d.width_pt and d.y <= y < d.y + d.height_pt:
            return d
    return None


def pick_display(index: int = 0) -> DisplayGeometry:
    """index 0 = display under the cursor; 1..N = sorted list (main first)."""
    displays = list_displays()
    if not displays:
        raise RuntimeError("no active display: the screen is asleep or locked, wake it and retry")
    if index > 0:
        return displays[min(index, len(displays)) - 1]
    x, y = cursor_position()
    return display_at(x, y, displays) or displays[0]
