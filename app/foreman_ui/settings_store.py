"""User-level settings and read-only update status under `<home>/.foreman/`.

Tests pass a temporary home directory; production defaults to `Path.home()`.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

DIR_NAME = ".foreman"
SETTINGS_FILE = "settings.json"
STATUS_FILE = "update-status.json"

MODES = ("auto", "manual")
DEFAULT_MODE = "auto"
DEFAULT_CHECK_HOURS = 24
MIN_CHECK_HOURS = 1
MAX_CHECK_HOURS = 168
UPDATE_STATES = ("idle", "installed", "failed", "rolled_back")


def foreman_dir(home: Path | str | None = None) -> Path:
    """Return `<home>/.foreman` (or `Path.home() / '.foreman'` when `home` is None)."""
    base = Path(home) if home is not None else Path.home()
    return base / DIR_NAME


def _read_dict(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _is_valid_hours(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_CHECK_HOURS <= value <= MAX_CHECK_HOURS
    )


def _atomic_write_json(path: Path, data: dict[str, Any], retries: int = 5) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load(home: Path | str | None = None) -> dict[str, Any]:
    """Load `<home>/.foreman/settings.json` with defaults and unknown keys preserved."""
    raw = _read_dict(foreman_dir(home) / SETTINGS_FILE) or {}
    out = dict(raw)
    raw_updates = raw.get("updates")
    updates = dict(raw_updates) if isinstance(raw_updates, dict) else {}
    mode = updates.get("mode")
    hours = updates.get("check_hours")
    updates["mode"] = mode if isinstance(mode, str) and mode in MODES else DEFAULT_MODE
    updates["check_hours"] = hours if _is_valid_hours(hours) else DEFAULT_CHECK_HOURS
    out["updates"] = updates
    return out


def save(home: Path | str | None, updates_mode: object, check_hours: object) -> dict[str, Any]:
    """Validate and atomically save `updates.mode` and `updates.check_hours`, keeping unknown keys."""
    if not isinstance(updates_mode, str) or updates_mode not in MODES:
        raise ValueError("updates mode must be 'auto' or 'manual'")
    if not _is_valid_hours(check_hours):
        raise ValueError(f"check_hours must be an integer from {MIN_CHECK_HOURS} to {MAX_CHECK_HOURS}")

    path = foreman_dir(home) / SETTINGS_FILE
    raw = _read_dict(path) or {}
    out = dict(raw)
    raw_updates = raw.get("updates")
    updates = dict(raw_updates) if isinstance(raw_updates, dict) else {}
    updates["mode"] = updates_mode
    updates["check_hours"] = check_hours
    out["updates"] = updates
    _atomic_write_json(path, out)
    return out


def update_status(home: Path | str | None = None) -> dict[str, Any] | None:
    """Read `<home>/.foreman/update-status.json` if present and valid, else return None."""
    raw = _read_dict(foreman_dir(home) / STATUS_FILE)
    if raw is None:
        return None
    checked_at = raw.get("checked_at")
    current = raw.get("current")
    latest = raw.get("latest")
    available = raw.get("available")
    state = raw.get("state")
    message = raw.get("message")
    return {
        "checked_at": checked_at if isinstance(checked_at, str) else None,
        "current": current if isinstance(current, str) else "",
        "latest": latest if isinstance(latest, str) else None,
        "available": available if isinstance(available, bool) else False,
        "state": state if isinstance(state, str) and state in UPDATE_STATES else "idle",
        "message": message if isinstance(message, str) else "",
    }
