"""Live stream tailing for a running round (`agy-stdout.jsonl`)."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from connect_room import config
from connect_room.errors import RoomError

WRITE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "sed_file",
    "notebook_edit",
})
_INACTIVE_STATES = frozenset({"ACTIVE", "PENDING", "RUNNING", ""})
_TASK_ID = re.compile(r"^T-\d{4,}$")
_MAX_CMD_CHARS = 200


def _rel_to_repo(path: str, repo: Path | None) -> str:
    if not path:
        return ""
    if not os.path.isabs(path):
        cleaned = path.replace("\\", "/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        return cleaned
    if repo is None:
        return path.replace("\\", "/")
    try:
        p = os.path.abspath(path)
        r = os.path.abspath(repo)
        p_norm = os.path.normcase(p)
        r_norm = os.path.normcase(r).rstrip(os.sep)
        if p_norm == r_norm or p_norm.startswith(r_norm + os.sep):
            return os.path.relpath(p, r).replace("\\", "/")
    except ValueError:
        pass
    return path.replace("\\", "/")


def _infer_repo(round_dir: Path) -> Path | None:
    resolved = round_dir.resolve()
    if len(resolved.parents) < 4:
        return None
    toml_path = resolved.parents[3] / "room.toml"
    if not toml_path.is_file():
        return None
    try:
        cfg = config.load_room_config(toml_path)
        raw = cfg.get("project", {}).get("repo")
        return Path(raw) if raw else None
    except (RoomError, OSError, TypeError, ValueError):
        return None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _event_time(outer: dict, upd: dict) -> str:
    for raw in (upd.get("timestamp"), upd.get("ts"), upd.get("time"),
                outer.get("timestamp"), outer.get("ts"), outer.get("time")):
        if isinstance(raw, str) and raw.strip():
            s = raw.strip()
            if re.fullmatch(r"\d{2}:\d{2}:\d{2}", s):
                return s
            dt = _parse_iso(s)
            if dt is not None:
                return dt.astimezone().strftime("%H:%M:%S")
            return s[:19]
    return datetime.now().astimezone().strftime("%H:%M:%S")


def _refusal_message(info: dict) -> str:
    err = info.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or "")
    if isinstance(err, str):
        return err
    return ""


def _is_denied(message: str) -> bool:
    low = message.lower()
    return "deny rule" in low or "denied permission" in low


def _extract_path(params: dict) -> str:
    for key in ("Path", "TargetFile", "AbsolutePath", "FilePath",
                "DirectoryPath", "SearchDirectory", "SearchPath", "path"):
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _format_step(outer: dict, upd: dict, repo: Path | None) -> dict[str, str] | None:
    state = upd.get("state")
    if state is None or str(state).upper() in _INACTIVE_STATES:
        return None
    state_str = str(state).upper()
    info = upd.get("tool_info")
    if not isinstance(info, dict):
        info = {}
    name = str(upd.get("tool_name") or info.get("name") or "").strip()
    if not name:
        return None
    params = info.get("parameters")
    if not isinstance(params, dict):
        params = {}
    message = _refusal_message(info)
    ev_time = _event_time(outer, upd)

    if _is_denied(message):
        if name == "run_command":
            cmd = str(params.get("CommandLine") or params.get("command") or "").strip()
            text = cmd[:_MAX_CMD_CHARS] if cmd else (message[:_MAX_CMD_CHARS] or name)
        else:
            target = _rel_to_repo(_extract_path(params), repo)
            text = f"{name} {target}".strip()[:_MAX_CMD_CHARS] if target else (message[:_MAX_CMD_CHARS] or name)
        return {"time": ev_time, "kind": "denied", "text": text}

    if name in WRITE_TOOLS and state_str == "DONE":
        target = _rel_to_repo(_extract_path(params), repo)
        return {"time": ev_time, "kind": "file_written", "text": target or name}

    if name == "run_command":
        cmd = str(params.get("CommandLine") or params.get("command") or "").strip()
        return {"time": ev_time, "kind": "command", "text": cmd[:_MAX_CMD_CHARS] if cmd else name}

    target = _rel_to_repo(_extract_path(params), repo)
    if target:
        text = f"{name} {target}"
    else:
        extra = ""
        for key in ("Query", "Pattern", "Name", "Role", "Url"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                extra = val.strip()
                break
        text = f"{name} {extra}" if extra else name
    return {"time": ev_time, "kind": "tool", "text": text[:_MAX_CMD_CHARS]}


def tail(round_dir: Path | str, after_offset: int = 0, repo: Path | str | None = None) -> dict[str, Any]:
    """Read only new complete NDJSON lines from agy-stdout.jsonl after `after_offset`."""
    rdir = Path(round_dir)
    stream_path = rdir / "agy-stdout.jsonl"
    offset = max(0, int(after_offset))
    try:
        with stream_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if offset >= size:
                return {"offset": size, "events": []}
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return {"offset": 0, "events": []}

    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return {"offset": offset, "events": []}

    complete = chunk[:last_nl + 1]
    new_offset = offset + last_nl + 1
    repo_path = Path(repo) if repo is not None else _infer_repo(rdir)

    events: list[dict[str, str]] = []
    for raw_line in complete.decode("utf-8", "replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        upd = obj.get("step_update")
        if not isinstance(upd, dict):
            continue
        formatted = _format_step(obj, upd, repo_path)
        if formatted is not None:
            events.append(formatted)

    return {"offset": new_offset, "events": events}


def _round_timeout_minutes(room_dir: Path, task_id: str, default_minutes: float | int) -> float | int:
    task_md = room_dir / "tasks" / task_id / "task.md"
    if task_md.is_file():
        try:
            meta, _ = config.parse_task(task_md.read_text(encoding="utf-8-sig"))
            if "timeout_minutes" in meta:
                return meta["timeout_minutes"]
        except (RoomError, OSError, ValueError):
            pass
    return default_minutes


def live_status(room_dir: Path | str, after_offset: int = 0, now: datetime | None = None) -> dict[str, Any]:
    """Inspect a project's running round and tail its stream from `after_offset`."""
    rdir = Path(room_dir)
    try:
        st = json.loads((rdir / "state.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"running": False}
    if not isinstance(st, dict):
        return {"running": False}
    running = st.get("running")
    if not isinstance(running, dict):
        return {"running": False}

    task_id = running.get("task")
    round_no = running.get("round")
    if not isinstance(task_id, str) or not _TASK_ID.match(task_id):
        return {"running": False}
    if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no <= 0:
        return {"running": False}

    cfg = config.load_room_config(rdir / "room.toml")
    repo = Path(cfg["project"]["repo"])
    timeout_minutes = _round_timeout_minutes(rdir, task_id, cfg["agent"]["timeout_minutes"])
    timeout_s = round(float(timeout_minutes) * 60.0, 1)

    started_at = running.get("started_at")
    started_dt = _parse_iso(started_at)
    now_dt = now or datetime.now(timezone.utc)
    elapsed_s = round(max(0.0, (now_dt - started_dt).total_seconds()), 1) if started_dt else 0.0

    round_dir = rdir / "tasks" / task_id / "rounds" / str(round_no)
    tailed = tail(round_dir, after_offset, repo=repo)

    return {
        "running": True,
        "project": rdir.name,
        "task": task_id,
        "round": round_no,
        "started_at": started_at if isinstance(started_at, str) else None,
        "elapsed_s": elapsed_s,
        "timeout_s": timeout_s,
        "timeout_minutes": timeout_minutes,
        "offset": tailed["offset"],
        "events": tailed["events"],
    }
