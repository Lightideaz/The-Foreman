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

from connect_room import config

DIR_NAME = ".foreman"
SETTINGS_FILE = "settings.json"
STATUS_FILE = "update-status.json"

MODES = ("auto", "manual")
DEFAULT_MODE = "auto"
DEFAULT_CHECK_HOURS = 24
MIN_CHECK_HOURS = 1
MAX_CHECK_HOURS = 168
UPDATE_STATES = ("idle", "installed", "failed", "rolled_back")

DEFAULT_NOTIFICATIONS_ENABLED = True
DEFAULT_ALERT_TOKENS_5H = 0
DEFAULT_ALERT_TOKENS_7D = 0
DEFAULT_SMALL_MODEL = "gemini-4-hydrogen-low"
DEFAULT_LARGE_MODEL = "gemini-4-hydrogen-high"
DEFAULT_UI_SOUNDS = False
UI_WINDOWS = ("app", "browser")
DEFAULT_UI_WINDOW = "app"
_UNSET = object()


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


def _is_valid_tokens(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= 0
    )


def _clean_model(value: object, default: str, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        return default
    if not config._MODEL.match(cleaned):
        raise ValueError(f"{field} {cleaned!r} is not a valid model id")
    return cleaned


def _valid_model_or_default(value: object, default: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and config._MODEL.match(cleaned):
            return cleaned
    return default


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

    raw_notif = raw.get("notifications")
    notifications = dict(raw_notif) if isinstance(raw_notif, dict) else {}
    enabled = notifications.get("enabled")
    notifications["enabled"] = enabled if isinstance(enabled, bool) else DEFAULT_NOTIFICATIONS_ENABLED
    out["notifications"] = notifications

    raw_usage = raw.get("usage")
    usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
    a5h = usage.get("alert_tokens_5h")
    a7d = usage.get("alert_tokens_7d")
    usage["alert_tokens_5h"] = a5h if _is_valid_tokens(a5h) else DEFAULT_ALERT_TOKENS_5H
    usage["alert_tokens_7d"] = a7d if _is_valid_tokens(a7d) else DEFAULT_ALERT_TOKENS_7D
    out["usage"] = usage

    raw_ui = raw.get("ui")
    ui = dict(raw_ui) if isinstance(raw_ui, dict) else {}
    sounds = ui.get("sounds")
    ui["sounds"] = sounds if isinstance(sounds, bool) else DEFAULT_UI_SOUNDS
    window = ui.get("window")
    ui["window"] = window if isinstance(window, str) and window in UI_WINDOWS else DEFAULT_UI_WINDOW
    out["ui"] = ui

    if "models" in raw:
        raw_models = raw.get("models")
        models = dict(raw_models) if isinstance(raw_models, dict) else {}
        models["small"] = _valid_model_or_default(models.get("small"), DEFAULT_SMALL_MODEL)
        models["large"] = _valid_model_or_default(models.get("large"), DEFAULT_LARGE_MODEL)
        out["models"] = models

    return out


def save(
    home: Path | str | None,
    updates_mode: object = _UNSET,
    check_hours: object = _UNSET,
    notifications_enabled: object = _UNSET,
    alert_tokens_5h: object = _UNSET,
    alert_tokens_7d: object = _UNSET,
    *,
    updates: dict[str, Any] | None = None,
    notifications: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    models: dict[str, Any] | None = None,
    ui: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and atomically save settings, preserving unknown keys."""
    if updates_mode is _UNSET and isinstance(updates, dict):
        updates_mode = updates.get("mode")
    if check_hours is _UNSET and isinstance(updates, dict):
        check_hours = updates.get("check_hours")
    if notifications_enabled is _UNSET and isinstance(notifications, dict):
        notifications_enabled = notifications.get("enabled")
    if alert_tokens_5h is _UNSET and isinstance(usage, dict):
        alert_tokens_5h = usage.get("alert_tokens_5h")
    if alert_tokens_7d is _UNSET and isinstance(usage, dict):
        alert_tokens_7d = usage.get("alert_tokens_7d")

    ui_sounds: object = _UNSET
    ui_window: object = _UNSET
    if ui is not None:
        if not isinstance(ui, dict):
            raise ValueError("ui must be an object")
        if "sounds" in ui:
            ui_sounds = ui.get("sounds")
        if "window" in ui:
            ui_window = ui.get("window")

    model_small: object = _UNSET
    model_large: object = _UNSET
    if models is not None:
        if not isinstance(models, dict):
            raise ValueError("models must be an object")
        if "small" in models:
            model_small = _clean_model(models.get("small"), DEFAULT_SMALL_MODEL, "models.small")
        if "large" in models:
            model_large = _clean_model(models.get("large"), DEFAULT_LARGE_MODEL, "models.large")

    if updates_mode is not _UNSET:
        if not isinstance(updates_mode, str) or updates_mode not in MODES:
            raise ValueError("updates mode must be 'auto' or 'manual'")
    if check_hours is not _UNSET:
        if not _is_valid_hours(check_hours):
            raise ValueError(f"check_hours must be an integer from {MIN_CHECK_HOURS} to {MAX_CHECK_HOURS}")
    if notifications_enabled is not _UNSET:
        if not isinstance(notifications_enabled, bool):
            raise ValueError("notifications.enabled must be a boolean")
    if alert_tokens_5h is not _UNSET:
        if not _is_valid_tokens(alert_tokens_5h):
            raise ValueError("usage.alert_tokens_5h must be an integer >= 0")
    if alert_tokens_7d is not _UNSET:
        if not _is_valid_tokens(alert_tokens_7d):
            raise ValueError("usage.alert_tokens_7d must be an integer >= 0")
    if ui_sounds is not _UNSET:
        if not isinstance(ui_sounds, bool):
            raise ValueError("ui.sounds must be a boolean")
    if ui_window is not _UNSET:
        if not isinstance(ui_window, str) or ui_window not in UI_WINDOWS:
            raise ValueError("ui.window must be 'app' or 'browser'")

    path = foreman_dir(home) / SETTINGS_FILE
    raw = _read_dict(path) or {}
    out = dict(raw)

    raw_updates = raw.get("updates")
    curr_updates = dict(raw_updates) if isinstance(raw_updates, dict) else {}
    if updates_mode is not _UNSET:
        curr_updates["mode"] = updates_mode
    elif "mode" not in curr_updates:
        curr_updates["mode"] = DEFAULT_MODE
    if check_hours is not _UNSET:
        curr_updates["check_hours"] = check_hours
    elif "check_hours" not in curr_updates:
        curr_updates["check_hours"] = DEFAULT_CHECK_HOURS
    out["updates"] = curr_updates

    raw_notif = raw.get("notifications")
    curr_notif = dict(raw_notif) if isinstance(raw_notif, dict) else {}
    if notifications_enabled is not _UNSET:
        curr_notif["enabled"] = notifications_enabled
    elif "enabled" not in curr_notif:
        curr_notif["enabled"] = DEFAULT_NOTIFICATIONS_ENABLED
    out["notifications"] = curr_notif

    raw_usage = raw.get("usage")
    curr_usage = dict(raw_usage) if isinstance(raw_usage, dict) else {}
    if alert_tokens_5h is not _UNSET:
        curr_usage["alert_tokens_5h"] = alert_tokens_5h
    elif "alert_tokens_5h" not in curr_usage:
        curr_usage["alert_tokens_5h"] = DEFAULT_ALERT_TOKENS_5H
    if alert_tokens_7d is not _UNSET:
        curr_usage["alert_tokens_7d"] = alert_tokens_7d
    elif "alert_tokens_7d" not in curr_usage:
        curr_usage["alert_tokens_7d"] = DEFAULT_ALERT_TOKENS_7D
    out["usage"] = curr_usage

    raw_ui = raw.get("ui")
    curr_ui = dict(raw_ui) if isinstance(raw_ui, dict) else {}
    if ui_sounds is not _UNSET:
        curr_ui["sounds"] = ui_sounds
    elif "sounds" not in curr_ui or not isinstance(curr_ui.get("sounds"), bool):
        curr_ui["sounds"] = DEFAULT_UI_SOUNDS
    if ui_window is not _UNSET:
        curr_ui["window"] = ui_window
    elif "window" not in curr_ui or not isinstance(curr_ui.get("window"), str) or curr_ui.get("window") not in UI_WINDOWS:
        curr_ui["window"] = DEFAULT_UI_WINDOW
    out["ui"] = curr_ui

    if models is not None or "models" in raw:
        raw_models = raw.get("models")
        curr_models = dict(raw_models) if isinstance(raw_models, dict) else {}
        if model_small is not _UNSET:
            curr_models["small"] = model_small
        else:
            curr_models["small"] = _valid_model_or_default(curr_models.get("small"), DEFAULT_SMALL_MODEL)
        if model_large is not _UNSET:
            curr_models["large"] = model_large
        else:
            curr_models["large"] = _valid_model_or_default(curr_models.get("large"), DEFAULT_LARGE_MODEL)
        out["models"] = curr_models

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
