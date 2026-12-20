"""Freefall+ GUI — modern desktop agent interface.

Catppuccin Mocha dark theme. Connects to the Freefall+ brain on
ws://127.0.0.1:8765/v1/session and lets the user talk, type, and watch
the agent act in real time.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog

try:
    import websockets
except ImportError:  # pragma: no cover - websockets is bundled in the AppImage
    websockets = None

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
MAUVE = "#cba6f7"
TEAL = "#94e2d5"
SAP = "#74c7ec"
TEXT_SELECT = "#45475a"

BRAIN_URL = "ws://127.0.0.1:8765/v1/session"
BRAIN_CMD = [sys.executable, "-m", "freefall.cli", "serve", "--host", "127.0.0.1"]


# ── Small helpers ────────────────────────────────────────────────────────

def _resource_path(relative: str) -> str:
    """Absolute path to a resource, works for dev and PyInstaller/AppImage."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, relative)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative)


class BrainProcess:
    """Starts/stops the Freefall brain subprocess."""

    def __init__(self, on_line):
        self.on_line = on_line
        self.proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> bool:
        if self.is_running():
            return True
        try:
            self.proc = subprocess.Popen(
                BRAIN_CMD,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError:
            self.on_line("error: freefall CLI not found on PATH", RED)
            return False
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()
        return True

    def _pump(self):
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            self.on_line(f"[brain] {line}", SUBTEXT)

    def stop(self):
        if self.proc and self.is_running():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


# ── Main window ──────────────────────────────────────────────────────────

class FreefallGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Freefall+")
        self.geometry("1100x700")
        self.minsize(900, 560)
        self.configure(bg=CRUST)

        self._apply_theme()
        self._build_ui()

        self.brain = BrainProcess(self.log)
        self.ws = None
        self._ws_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connected = False
        self._pending_inputs: list[str] = []

        self.after(100, self._startup_sequence)

    # ── theme & widgets ────────────────────────────────────────────────

    def _apply_theme(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=MANTLE)
        style.configure("TLabel", background=MANTLE, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Header.TLabel", background=MANTLE, foreground=TEXT, font=("Segoe UI Semibold", 13))
        style.configure("Status.TLabel", background=SURFACE, foreground=SUBTEXT, font=("Segoe UI", 9))
        style.configure("TButton", background=SURFACE, foreground=TEXT, font=("Segoe UI", 10),
                        borderwidth=0, focusthickness=0, padding=8)
        style.map("TButton", background=[("active", OVERLAY)])
        style.configure("Accent.TButton", background=BLUE, foreground=CRUST, font=("Segoe UI Semibold", 10))
        style.map("Accent.TButton", background=[("active", "#7dc4ff")])
        style.configure("Danger.TButton", background=RED, foreground=CRUST, font=("Segoe UI Semibold", 10))
        style.map("Danger.TButton", background=[("active", "#ef9f9f")])
        style.configure("TEntry", fieldbackground=BASE, foreground=TEXT, bordercolor=OVERLAY,
                        insertcolor=TEXT, font=("Segoe UI", 10))
        style.configure("TCheckbutton", background=MANTLE, foreground=TEXT, font=("Segoe UI", 9))

    def _build_ui(self):
        # Top bar
        top = tk.Frame(self, bg=MANTLE, height=56)
        top.pack(side="top", fill="x")
        top.pack_propagate(False)

        logo = tk.Label(top, text="◆ Freefall+", bg=MANTLE, fg=BLUE,
                        font=("Segoe UI Semibold", 14), cursor="hand2")
        logo.pack(side="left", padx=18, pady=12)

        self.status_dot = tk.Canvas(top, width=12, height=12, bg=MANTLE, highlightthickness=0)
        self.status_dot.pack(side="right", padx=16, pady=22)
        self.status_dot.create_oval(2, 2, 10, 10, fill=RED, outline="")
        self.status_lbl = tk.Label(top, text="disconnected", bg=MANTLE, fg=SUBTEXT,
                                   font=("Segoe UI", 9))
        self.status_lbl.pack(side="right", padx=6, pady=22)

        sep = tk.Frame(self, bg=OVERLAY, height=1)
        sep.pack(side="top", fill="x")

        # Main split
        body = tk.Frame(self, bg=CRUST)
        body.pack(side="top", fill="both", expand=True)

        # Left: transcript
        left = tk.Frame(body, bg=CRUST, width=700)
        left.pack(side="left", fill="both", expand=True)
        left.pack_propagate(False)

        bar = tk.Frame(left, bg=MANTLE, height=32)
        bar.pack(side="top", fill="x")
        bar.pack_propagate(False)
        tk.Label(bar, text="session", bg=MANTLE, fg=SUBTEXT, font=("Segoe UI Semibold", 9)).pack(side="left", padx=12, pady=6)

        self.transcript = tk.Text(left, bg=BASE, fg=TEXT, insertbackground=BLUE,
                                  font=("Consolas", 10), padx=12, pady=10,
                                  borderwidth=0, highlightthickness=0, wrap="word")
        self.transcript.pack(side="top", fill="both", expand=True)
        self.transcript.configure(state="disabled")
        self.transcript.tag_config("system", foreground=MAUVE)
        self.transcript.tag_config("user", foreground=BLUE)
        self.transcript.tag_config("agent", foreground=GREEN)
        self.transcript.tag_config("error", foreground=RED)
        self.transcript.tag_config("muted", foreground=SUBTEXT)
        self.transcript.tag_config("cmd", foreground=SAP, font=("Consolas", 10, "bold"))

        # Right: controls
        right = tk.Frame(body, bg=MANTLE, width=330)
        right.pack(side="right", fill="y")
        right.pack_propagate(False)

        pad = tk.Frame(right, bg=MANTLE)
        pad.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(pad, text="controls", bg=MANTLE, fg=SUBTEXT, font=("Segoe UI Semibold", 9)).pack(anchor="w", pady=(0, 12))

        self.btn_brain = ttk.Button(pad, text="start brain", style="Accent.TButton", command=self._toggle_brain)
        self.btn_brain.pack(fill="x", pady=3)

        self.btn_connect = ttk.Button(pad, text="connect", command=self._toggle_connect)
        self.btn_connect.pack(fill="x", pady=3)

        ttk.Separator(pad).pack(fill="x", pady=14)

        tk.Label(pad, text="provider", bg=MANTLE, fg=SUBTEXT, font=("Segoe UI Semibold", 9)).pack(anchor="w")
        self.provider_var = tk.StringVar(value="kilo")
        prov_frame = tk.Frame(pad, bg=MANTLE)
        prov_frame.pack(fill="x", pady=4)
        for label, value in (("kilo", "kilo"), ("openrouter", "openrouter"), ("demo", "fake:demo")):
            rb = tk.Radiobutton(prov_frame, text=label, variable=self.provider_var, value=value,
                                bg=MANTLE, fg=TEXT, selectcolor=SURFACE, activebackground=MANTLE,
                                activeforeground=TEXT, font=("Segoe UI", 9), command=self._on_provider_change)
            rb.pack(side="left", padx=(0, 10))

        ttk.Separator(pad).pack(fill="x", pady=14)

        tk.Label(pad, text="api key", bg=MANTLE, fg=SUBTEXT, font=("Segoe UI Semibold", 9)).pack(anchor="w")
        self.key_entry = tk.Entry(pad, show="*", bg=BASE, fg=TEXT, insertbackground=BLUE,
                                  borderwidth=0, highlightthickness=1, highlightbackground=OVERLAY,
                                  highlightcolor=BLUE, font=("Segoe UI", 10))
        self.key_entry.pack(fill="x", pady=4)
        self.key_entry.insert(0, os.environ.get("KILO_API_KEY", ""))
        tk.Label(pad, text="kilo_pat_…  (or set KILO_API_KEY)", bg=MANTLE, fg=SUBTEXT,
                 font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 8))

        self.btn_key = ttk.Button(pad, text="save key for session", command=self._save_key)
        self.btn_key.pack(fill="x", pady=3)

        ttk.Separator(pad).pack(fill="x", pady=14)

        tk.Label(pad, text="mode", bg=MANTLE, fg=SUBTEXT, font=("Segoe UI Semibold", 9)).pack(anchor="w")
        self.mode_var = tk.StringVar(value="dry-run")
        for label, value in (("dry-run (safe)", "dry-run"), ("live (acts)", "live")):
            rb = tk.Radiobutton(pad, text=label, variable=self.mode_var, value=value,
                                bg=MANTLE, fg=TEXT, selectcolor=SURFACE, activebackground=MANTLE,
                                activeforeground=TEXT, font=("Segoe UI", 9))
            rb.pack(anchor="w", pady=2)

        ttk.Separator(pad).pack(fill="x", pady=14)

        self.btn_clear = ttk.Button(pad, text="clear transcript", command=self._clear_transcript)
        self.btn_clear.pack(fill="x", pady=3)
        self.btn_quit = ttk.Button(pad, text="quit", style="Danger.TButton", command=self.destroy)
        self.btn_quit.pack(fill="x", pady=3)

        # Bottom: input
        bottom = tk.Frame(self, bg=SURFACE, height=60)
        bottom.pack(side="bottom", fill="x")
        bottom.pack_propagate(False)

        self.input_var = tk.StringVar()
        self.input = tk.Entry(bottom, textvariable=self.input_var, bg=BASE, fg=TEXT,
                              insertbackground=BLUE, borderwidth=0, highlightthickness=1,
                              highlightbackground=OVERLAY, highlightcolor=BLUE,
                              font=("Segoe UI", 11))
        self.input.pack(side="left", fill="x", expand=True, padx=14, pady=12)
        self.input.bind("<Return>", lambda _e: self._send())

        self.btn_send = tk.Button(bottom, text="send", bg=BLUE, fg=CRUST,
                                  activebackground="#7dc4ff", activeforeground=CRUST,
                                  borderwidth=0, font=("Segoe UI Semibold", 10),
                                  padx=18, pady=1, cursor="hand2", command=self._send)
        self.btn_send.pack(side="right", padx=14, pady=12)

        # Footer hint
        hint = tk.Label(bottom, text="Esc twice stops the agent   •   Shift+Enter newline",
                        bg=SURFACE, fg=SUBTEXT, font=("Segoe UI", 8))
        hint.place(relx=1.0, rely=1.0, x=-10, y=-4, anchor="se")

    # ── startup ────────────────────────────────────────────────────────

    def _startup_sequence(self):
        self.log("welcome to Freefall+", "system")
        self.log("starting brain…", "muted")
        if self.brain.start():
            self.log("brain started", "system")
        self.after(800, self._try_connect)

    def _try_connect(self):
        if websockets is None:
            self.log("error: websockets not installed", "error")
            return
        self._loop = asyncio.new_event_loop()
        self._ws_thread = threading.Thread(target=self._ws_run, daemon=True)
        self._ws_thread.start()

    def _ws_run(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._ws_loop())
        except Exception as exc:  # noqa: BLE001
            self.after(0, self.log, f"websocket error: {exc}", "error")

    async def _ws_loop(self):
        import websockets  # local import so module import is safe
        while True:
            try:
                async with websockets.connect(BRAIN_URL) as ws:
                    self.ws = ws
                    self._connected = True
                    self.after(0, self._set_status, True)
                    self.log("connected to brain", "system")
                    async for message in ws:
                        self._on_ws_message(message)
            except (ConnectionRefusedError, OSError):
                self._connected = False
                self.ws = None
                self.after(0, self._set_status, False)
                self.log("brain not reachable — retrying in 2s…", "muted")
                await asyncio.sleep(2)
            except Exception as exc:  # noqa: BLE001
                self._connected = False
                self.ws = None
                self.after(0, self._set_status, False)
                self.log(f"websocket error: {exc}", "error")
                await asyncio.sleep(2)

    def _on_ws_message(self, raw: str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            self.log(raw, "muted")
            return
        kind = data.get("type", "message")
        text = data.get("text", "")
        if kind == "text":
            self.log(text, "agent")
        elif kind == "command":
            self.log(f"$ {text}", "cmd")
        elif kind == "result":
            self.log(text, "agent")
        elif kind == "error":
            self.log(text, "error")
        else:
            self.log(json.dumps(data)[:200], "muted")

    # ── actions ────────────────────────────────────────────────────────

    def _toggle_brain(self):
        if self.brain.is_running():
            self.brain.stop()
            self.btn_brain.configure(text="start brain")
            self.log("brain stopped", "system")
        else:
            if self.brain.start():
                self.btn_brain.configure(text="stop brain")
                self.log("brain started", "system")

    def _toggle_connect(self):
        if self._connected:
            self.log("disconnecting…", "muted")
        else:
            self.log("connecting…", "muted")

    def _set_status(self, connected: bool):
        self._connected = connected
        self.status_dot.create_oval(2, 2, 10, 10, fill=GREEN if connected else RED, outline="")
        self.status_lbl.configure(text="connected" if connected else "disconnected",
                                  fg=GREEN if connected else RED)
        self.btn_connect.configure(text="disconnect" if connected else "connect")

    def _on_provider_change(self):
        prov = self.provider_var.get()
        if prov == "kilo":
            self.key_entry.configure(show="")
            self.key_entry.delete(0, "end")
            self.key_entry.insert(0, os.environ.get("KILO_API_KEY", ""))
        elif prov == "openrouter":
            self.key_entry.delete(0, "end")
            self.key_entry.insert(0, os.environ.get("OPENROUTER_API_KEY", ""))
        else:
            self.key_entry.delete(0, "end")

    def _save_key(self):
        prov = self.provider_var.get()
        val = self.key_entry.get().strip()
        if prov == "kilo":
            os.environ["KILO_API_KEY"] = val
        elif prov == "openrouter":
            os.environ["OPENROUTER_API_KEY"] = val
        self.log(f"key saved for session ({prov})", "system")

    def _send(self):
        text = self.input_var.get().strip()
        if not text:
            return
        self.input_var.set("")
        self.log(text, "user")
        if self._connected and self.ws:
            asyncio.run_coroutine_threadsafe(self.ws.send(json.dumps({"type": "text", "text": text})), self._loop)
        else:
            self.log("not connected — start brain and connect first", "error")

    def _clear_transcript(self):
        self.transcript.configure(state="normal")
        self.transcript.delete("1.0", "end")
        self.transcript.configure(state="disabled")

    def log(self, text: str, tag: str = "muted"):
        self.transcript.configure(state="normal")
        self.transcript.insert("end", text + "\n", tag)
        self.transcript.see("end")
        self.transcript.configure(state="disabled")


def main():
    app = FreefallGUI()
    app.mainloop()


if __name__ == "__main__":
    main()
