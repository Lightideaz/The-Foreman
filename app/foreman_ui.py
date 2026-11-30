"""The Foreman UI: a local control panel in an app window or your browser.

Double-click Foreman.cmd, or run: python foreman_ui.py

It listens on 127.0.0.1 only, on a random port, and every request must carry a token that exists only
for this launch. Close it with Ctrl+C or the Quit button; it also exits after 10 idle minutes.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

try:
    import winreg
except ImportError:
    winreg = None  # type: ignore[assignment]

if sys.version_info < (3, 11):
    sys.exit("The Foreman needs Python 3.11 or newer: https://www.python.org/downloads/")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from connect_room import proc  # noqa: E402
from foreman_ui import settings_store  # noqa: E402
from foreman_ui.server import UIServer  # noqa: E402

EDGE_APP_PATHS_SUBKEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"
EDGE_PROFILE_DIRNAME = "edge-profile"


def _standard_edge_paths() -> list[Path]:
    bases: list[str] = []
    for var, fallback in (
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramFiles", r"C:\Program Files"),
        ("LocalAppData", ""),
    ):
        val = os.environ.get(var) or fallback
        if val and val not in bases:
            bases.append(val)
    return [Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe" for base in bases]


def _registry_edge_path() -> Path | None:
    if winreg is None:
        return None
    roots = [getattr(winreg, "HKEY_CURRENT_USER", None), getattr(winreg, "HKEY_LOCAL_MACHINE", None)]
    for root in roots:
        if root is None:
            continue
        try:
            with winreg.OpenKey(root, EDGE_APP_PATHS_SUBKEY) as key:
                value, _ = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        if not isinstance(value, str):
            continue
        cleaned = os.path.expandvars(value.strip().strip('"'))
        if cleaned:
            candidate = Path(cleaned)
            if candidate.is_file():
                return candidate
    return None


def find_edge() -> Path | None:
    """Locate Microsoft Edge via the Windows App Paths registry key or standard install paths."""
    reg_path = _registry_edge_path()
    if reg_path is not None:
        return reg_path
    for candidate in _standard_edge_paths():
        if candidate.is_file():
            return candidate
    return None


def edge_profile_dir(home: Path | str | None = None) -> Path:
    """Return the dedicated Edge user-data directory under `~/.foreman`."""
    return settings_store.foreman_dir(home) / EDGE_PROFILE_DIRNAME


def open_ui(url: str, *, home: Path | str | None = None) -> str:
    """Open the UI in Edge app mode or the default browser according to `ui.window`."""
    settings = settings_store.load(home)
    ui_cfg = settings.get("ui") if isinstance(settings.get("ui"), dict) else {}
    mode = ui_cfg.get("window", settings_store.DEFAULT_UI_WINDOW)
    if mode == "app":
        edge = find_edge()
        if edge is not None:
            profile_dir = edge_profile_dir(home)
            try:
                profile_dir.mkdir(parents=True, exist_ok=True)
                subprocess.Popen(
                    [str(edge), f"--app={url}", f"--user-data-dir={profile_dir}", "--no-first-run"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    **proc.detached(),
                )
                return "app"
            except OSError:
                pass
    webbrowser.open(url)
    return "browser"


def main() -> int:
    p = argparse.ArgumentParser(description="Open The Foreman's local control panel in your browser.")
    p.add_argument("--rooms-dir", type=Path, help="rooms folder (default: rooms/ next to the app folder)")
    p.add_argument("--no-browser", action="store_true", help="print the address instead of opening it")
    p.add_argument("--idle-minutes", type=float, default=10, help="exit after this long without a visit")
    args = p.parse_args()
    server = UIServer(args.rooms_dir, args.idle_minutes)
    threading.Thread(target=server.watch_idle, daemon=True).start()
    print("The Foreman UI is running on this computer only.")
    print(f"Open: {server.url}")
    print("Keep this window open. Press Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        open_ui(server.url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print("The Foreman UI stopped.")
    return 0


def _run_windowless() -> int:
    """Under pythonw (Foreman.cmd) there is no console: record a crash in foreman_ui.log and say where."""
    try:
        return main()
    except Exception:
        log = Path(__file__).resolve().parent / "foreman_ui.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"The Foreman UI could not start.\nDetails: {log}",
                                             "The Foreman", 0x10)
        except (AttributeError, OSError):
            pass
        return 1


if __name__ == "__main__":
    sys.exit(_run_windowless() if sys.stderr is None else main())
