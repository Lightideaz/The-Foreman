"""Task queue per project (<project>/queue.json) and auto-dispatch after accept/reject."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import store
from .errors import NotFound, Refused, RoomError, UsageError
from .state import TASK_ID, Room

FILE = "queue.json"


def _empty() -> dict:
    return {"autorun": False, "tasks": []}


def _normalize(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return _empty()
    auto = raw.get("autorun")
    auto_flag = auto if isinstance(auto, bool) else False
    tasks: list[str] = []
    raw_tasks = raw.get("tasks")
    if isinstance(raw_tasks, list):
        for item in raw_tasks:
            if isinstance(item, str) and TASK_ID.match(item) and item not in tasks:
                tasks.append(item)
    return {"autorun": auto_flag, "tasks": tasks}


def _validate_tid(tid: str) -> str:
    if not isinstance(tid, str) or not TASK_ID.match(tid):
        raise UsageError(f"bad task id {tid!r} (expected something like T-0001)")
    return tid


def load(room_dir: Path) -> dict:
    """Read <project>/queue.json, returning {'autorun': bool, 'tasks': [ids]}."""
    try:
        raw = store.read_json(room_dir / FILE, default=None)
    except (OSError, ValueError):
        return _empty()
    return _normalize(raw)


def save(room_dir: Path, data: dict) -> dict:
    """Atomically write <project>/queue.json with normalized schema."""
    clean = _normalize(data)
    store.write_json(room_dir / FILE, clean)
    return clean


def list_queue(room: Room) -> dict:
    return load(room.dir)


def add(room: Room, tid: str) -> tuple[dict, bool]:
    """Queue a DRAFT task at the end. Raises Refused if the task is not DRAFT."""
    tid = _validate_tid(tid)
    task = room.load_task(tid)
    if task.get("status") != "DRAFT":
        raise Refused(f"{tid} is {task.get('status')}; only DRAFT tasks can be queued")
    q = load(room.dir)
    if tid in q["tasks"]:
        return q, False
    q["tasks"].append(tid)
    return save(room.dir, q), True


def remove(room: Room, tid: str) -> tuple[dict, bool]:
    """Remove `tid` from the queue if present."""
    tid = _validate_tid(tid)
    q = load(room.dir)
    if tid not in q["tasks"]:
        return q, False
    q["tasks"] = [item for item in q["tasks"] if item != tid]
    return save(room.dir, q), True


def move_up(room: Room, tid: str) -> tuple[dict, bool]:
    """Move `tid` one slot toward the front of the queue."""
    tid = _validate_tid(tid)
    q = load(room.dir)
    if tid not in q["tasks"]:
        raise NotFound(f"{tid} is not in the queue")
    idx = q["tasks"].index(tid)
    if idx == 0:
        return q, False
    q["tasks"][idx - 1], q["tasks"][idx] = q["tasks"][idx], q["tasks"][idx - 1]
    return save(room.dir, q), True


def move_down(room: Room, tid: str) -> tuple[dict, bool]:
    """Move `tid` one slot toward the back of the queue."""
    tid = _validate_tid(tid)
    q = load(room.dir)
    if tid not in q["tasks"]:
        raise NotFound(f"{tid} is not in the queue")
    idx = q["tasks"].index(tid)
    if idx == len(q["tasks"]) - 1:
        return q, False
    q["tasks"][idx + 1], q["tasks"][idx] = q["tasks"][idx], q["tasks"][idx + 1]
    return save(room.dir, q), True


def set_auto(room: Room, enabled: bool) -> dict:
    """Enable or disable automatic dispatch of the next queued DRAFT task."""
    q = load(room.dir)
    q["autorun"] = bool(enabled)
    return save(room.dir, q)


def _task_title(room: Room, tid: str, fallback: str = "") -> str:
    try:
        meta, _ = room.task_meta(tid)
        if meta.get("title"):
            return str(meta["title"])
    except (RoomError, OSError, ValueError):
        pass
    return fallback


def status_data(room: Room) -> dict:
    """Queue state enriched with item titles/statuses and available DRAFT tasks for UI/JSON."""
    q = load(room.dir)
    items: list[dict] = []
    for tid in q["tasks"]:
        try:
            task = room.load_task(tid)
            items.append({
                "id": tid,
                "title": _task_title(room, tid, str(task.get("title") or "")),
                "status": task.get("status", "?"),
            })
        except RoomError:
            items.append({"id": tid, "title": "", "status": "MISSING"})
    queued = set(q["tasks"])
    drafts: list[dict] = []
    for tid in room.task_ids():
        if tid in queued:
            continue
        try:
            task = room.load_task(tid)
        except RoomError:
            continue
        if task.get("status") == "DRAFT":
            drafts.append({"id": tid, "title": _task_title(room, tid, str(task.get("title") or ""))})
    return {"autorun": q["autorun"], "tasks": q["tasks"], "items": items, "drafts": drafts}


def next_draft(room: Room) -> str | None:
    """Return the first queued task ID that exists and is still DRAFT, or None."""
    q = load(room.dir)
    for tid in q["tasks"]:
        try:
            task = room.load_task(tid)
        except RoomError:
            continue
        if task.get("status") == "DRAFT":
            return tid
    return None


def _console_python(executable: str = sys.executable) -> str:
    path = Path(executable)
    if path.name.lower() == "pythonw.exe":
        sibling = path.with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    return executable


def _start_detached(argv: list[str], log_path: Path) -> int:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_fh:
        p = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            cwd=str(store.TOOL_HOME),
            env=env,
            close_fds=True,
            **kwargs,
        )
    return p.pid


def auto_dispatch(room: Room) -> list[str]:
    """Start `room.py dispatch <next>` detached if auto is on, unpaused, and a DRAFT is queued."""
    if room.paused is not None:
        return []
    q = load(room.dir)
    if not q["autorun"]:
        return []
    next_tid = next_draft(room)
    if not next_tid:
        return []
    st = room.load_state()
    if st.get("open_task") or st.get("running"):
        return [f"queued: could not dispatch {next_tid}: project already has an open task"]
    argv = [_console_python(), str(store.TOOL_HOME / "room.py"), "--room", str(room.dir), "dispatch", next_tid]
    log_path = room.task_dir(next_tid) / "queue-dispatch.log"
    try:
        _start_detached(argv, log_path)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return [f"queued: could not dispatch {next_tid}: {exc}"]
    remove(room, next_tid)
    return [f"queued: dispatching {next_tid}"]
