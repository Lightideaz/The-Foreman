"""What needs the user now, across all projects (docs/UI-DESIGN.md §11).

Pure rules over the rows `room.py list --json` returns, the machine checks, and a few read-only files in
each room folder (run.json durations, the latest verify record and the tail of its failed logs). One item
per situation, each with one action; the page draws the newest five and keeps the rest behind "show all".
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

# A failed verify that could not reach a service is the machine's problem, not the executor's.
ENV_PATTERN = re.compile(r"ECONNREFUSED|connection refused|Cannot connect to the Docker daemon|"
                         r"docker daemon is not running|error during connect", re.IGNORECASE)
LOG_TAIL = 64 * 1024
MIN_SAMPLES = 3          # completed rounds needed before "far longer than usual" means anything
STUCK_FACTOR = 2         # until the executor reports "likely stuck" itself
VERSION = re.compile(r"(\d+\.\d+(?:\.\d+)?)\D+tested with (\d+\.\d+(?:\.\d+)?)")
MANUAL = re.compile(r"^verify-manual-(\d+)\.json$")


def _ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def round_durations(room_dir: Path) -> list[float]:
    """Durations of completed rounds in this room (seconds)."""
    out = []
    for run in room_dir.glob("tasks/*/rounds/*/run.json"):
        data = _read_json(run)
        d = data.get("duration_s")
        if data.get("run_status") == "COMPLETED" and isinstance(d, (int, float)) and not isinstance(d, bool) and d > 0:
            out.append(float(d))
    return out


def last_verify(round_dir: Path) -> dict | None:
    """The newest verify of a round: the latest verify-manual-<n>.json, else the room's own run in run.json."""
    manual = []
    try:
        for p in round_dir.iterdir():
            m = MANUAL.match(p.name)
            if m:
                manual.append((int(m.group(1)), p))
    except OSError:
        return None
    if manual:
        data = _read_json(max(manual)[1])
        return data or None
    verify = _read_json(round_dir / "run.json").get("verify")
    if isinstance(verify, dict) and verify.get("status") in ("PASSED", "FAILED"):
        return verify
    return None


def environment_cause(verify: dict, round_dir: Path) -> str | None:
    """Why a failed verify looks environmental: the 1.4 failure class, or a known message in a failed log."""
    if verify.get("failure_class") == "environment":
        return "environment"
    for cmd in verify.get("commands") or []:
        if not isinstance(cmd, dict) or cmd.get("room_exit_code") in (0, None):
            continue
        cls = cmd.get("failure_class")
        if cls == "environment":
            return "environment"
        log = cmd.get("log")
        if not isinstance(log, str) or "/" in log or "\\" in log:
            continue
        try:
            with (round_dir / log).open("rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - LOG_TAIL))
                tail = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        m = ENV_PATTERN.search(tail)
        if m:
            return m.group(0)
    return None


def _item(kind: str, tone: str, action: str, room: str | None = None, task: str | None = None,
          ts: datetime | None = None, **values: object) -> dict:
    return {"kind": kind, "tone": tone, "action": action, "room": room, "task": task,
            "ts": ts.isoformat() if ts else None, "vars": values}


def _task_ts(recent: list, task: str) -> datetime | None:
    for e in recent:   # newest first
        if isinstance(e, dict) and e.get("task") == task and e.get("event") in ("round_recorded", "manual_verify"):
            return _ts(e.get("ts"))
    return None


def room_items(row: dict, now: datetime, docker_stopped: bool) -> list[dict]:
    st = row.get("status")
    if row.get("error") or not isinstance(st, dict):
        return []
    name, room_dir = row.get("name"), Path(str(row.get("dir") or st.get("dir") or ""))
    recent = row.get("recent") if isinstance(row.get("recent"), list) else []
    items = []
    if st.get("paused") is not None:
        since = next((_ts(e.get("ts")) for e in recent if isinstance(e, dict) and e.get("event") == "paused"), None)
        items.append(_item("paused", "neutral", "unpause", name, ts=since, reason=str(st["paused"])[:120]))
    running = st.get("running") if isinstance(st.get("running"), dict) else None
    lock = st.get("lock") if isinstance(st.get("lock"), dict) else None
    if (running and running.get("dispatcher_alive") is False) or (lock and lock.get("alive") is False):
        task = running.get("task") if running else None
        items.append(_item("stale", "crit", "stop", name, task, _ts(running.get("started_at")) if running else None))
    elif running:
        started = _ts(running.get("started_at"))
        elapsed = (now - started).total_seconds() if started else None
        samples = round_durations(room_dir) if elapsed is not None else []
        usual = median(samples) if len(samples) >= MIN_SAMPLES else None
        if running.get("likely_stuck") is True or (usual and elapsed and elapsed > STUCK_FACTOR * usual):
            items.append(_item("long", "warn", "open", name, running.get("task"), started,
                               elapsed_s=round(elapsed or 0), usual_s=round(usual) if usual else None,
                               stuck=running.get("likely_stuck") is True))
    open_task = st.get("open_task") if isinstance(st.get("open_task"), dict) else None
    if open_task and not running and open_task.get("status") == "AWAITING_REVIEW":
        tid, rounds = str(open_task.get("id")), open_task.get("rounds")
        round_dir = room_dir / "tasks" / tid / "rounds" / str(rounds)
        verify = last_verify(round_dir) if isinstance(rounds, int) else None
        cause = environment_cause(verify, round_dir) if verify and verify.get("status") == "FAILED" else None
        ts = _task_ts(recent, tid) or _ts((verify or {}).get("ts"))
        if cause:
            items.append(_item("env", "crit", "docker" if docker_stopped else "report", name, tid, ts,
                               cause=cause, docker=docker_stopped))
        else:
            items.append(_item("review", "warn", "report", name, tid, ts))
    return items


def collect(rows: list, checks: list | None, now: datetime | None = None) -> dict:
    """{"items": newest first (undated last), "last_activity": {"ts", "room"} or None}."""
    now = now or datetime.now(timezone.utc)
    checks = checks or []
    by = {c.get("check"): c for c in checks if isinstance(c, dict)}
    docker_stopped = (by.get("docker") or {}).get("level") == "WARN"
    items: list[dict] = []
    last: tuple[datetime, str] | None = None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        items += room_items(row, now, docker_stopped)
        for e in row.get("recent") or []:
            ts = _ts(e.get("ts")) if isinstance(e, dict) else None
            if ts and (last is None or ts > last[0]):
                last = (ts, str(row.get("name")))
    agent = by.get("agent_version") or {}
    m = VERSION.search(str(agent.get("text") or ""))
    if agent.get("level") == "WARN" and m:
        items.append(_item("version", "neutral", "acceptance", installed=m.group(1), tested=m.group(2)))
    dated = sorted((i for i in items if i["ts"]), key=lambda i: _ts(i["ts"]), reverse=True)
    return {"items": dated + [i for i in items if not i["ts"]],
            "last_activity": {"ts": last[0].isoformat(), "room": last[1]} if last else None}
