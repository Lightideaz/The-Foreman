"""Live stream tailing for a running round (`agy-stdout.jsonl`) and task timelines."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from connect_room import config, render
from connect_room.errors import RoomError, UsageError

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
TIMELINE_MAX_EVENTS = 500
_TIMELINE_EVENT_FIELDS = ("title", "status", "reason", "verdict", "run_status", "accepted_by")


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


def _room_repo(rdir: Path) -> Path | None:
    toml_path = rdir / "room.toml"
    if not toml_path.is_file():
        return None
    try:
        cfg = config.load_room_config(toml_path)
        raw = cfg.get("project", {}).get("repo")
        return Path(raw) if raw else None
    except (RoomError, OSError, TypeError, ValueError):
        return None


def _infer_repo(round_dir: Path) -> Path | None:
    resolved = round_dir.resolve()
    if len(resolved.parents) < 4:
        return None
    return _room_repo(resolved.parents[3])


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _format_hhmmss(raw: object, default: str = "") -> str:
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if re.fullmatch(r"\d{2}:\d{2}:\d{2}", s):
            return s
        dt = _parse_iso(s)
        if dt is not None:
            return dt.astimezone().strftime("%H:%M:%S")
        return s[:19]
    return default


def _event_time(outer: dict, upd: dict) -> str:
    for raw in (upd.get("timestamp"), upd.get("ts"), upd.get("time"),
                outer.get("timestamp"), outer.get("ts"), outer.get("time")):
        formatted = _format_hhmmss(raw)
        if formatted:
            return formatted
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


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _round_files(run_data: dict[str, Any], repo: Path | None) -> list[str]:
    files: list[str] = []
    git_block = run_data.get("git") if isinstance(run_data.get("git"), dict) else {}
    raw_files = git_block.get("files")
    if isinstance(raw_files, list):
        for item in raw_files:
            raw_path = item.get("path") if isinstance(item, dict) else item
            if isinstance(raw_path, str) and raw_path.strip():
                rel = _rel_to_repo(raw_path.strip(), repo)
                if rel and rel not in files:
                    files.append(rel)
    act_block = run_data.get("activity") if isinstance(run_data.get("activity"), dict) else {}
    written = act_block.get("files_written")
    if isinstance(written, list):
        for item in written:
            if isinstance(item, str) and item.strip():
                rel = _rel_to_repo(item.strip(), repo)
                if rel and rel not in files:
                    files.append(rel)
    return files


def _round_risk(run_data: dict[str, Any]) -> dict[str, Any] | None:
    risk = run_data.get("risk")
    if not isinstance(risk, dict) or risk.get("level") not in ("LOW", "MEDIUM", "HIGH"):
        return None
    reasons = risk.get("reasons")
    return {"level": risk["level"],
            "reasons": [str(x) for x in reasons if isinstance(x, str)][:10] if isinstance(reasons, list) else []}


def _round_summary(round_no: int, round_dir: Path, repo: Path | None) -> dict[str, Any]:
    run_data = _read_json_dict(round_dir / "run.json") or {}
    raw_dur = run_data.get("duration_s")
    duration_s = round(float(raw_dur), 1) if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool) else None
    raw_warn = run_data.get("warnings")
    warnings = [str(w) for w in raw_warn if isinstance(w, str) and w.strip()] if isinstance(raw_warn, list) else []
    raw_verify = run_data.get("verify") if isinstance(run_data.get("verify"), dict) else {}
    raw_cmds = raw_verify.get("commands")
    commands: list[dict[str, Any]] = []
    if isinstance(raw_cmds, list):
        for cmd in raw_cmds:
            if isinstance(cmd, dict):
                commands.append({
                    "command": str(cmd.get("command") or ""),
                    "agent_exit_code": cmd.get("agent_exit_code"),
                    "room_exit_code": cmd.get("room_exit_code"),
                    "timed_out": bool(cmd.get("timed_out", False)),
                })
    agent_block = run_data.get("agent") if isinstance(run_data.get("agent"), dict) else {}
    raw_model = agent_block.get("model") or run_data.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
    models = render.usage_models(run_data, default="agy default")
    usage = render.round_usage(run_data)
    inner_block = run_data.get("inner_loop") if isinstance(run_data.get("inner_loop"), dict) else None
    inner_usage = None
    if inner_block is not None:
        inner_usage = render.normalize_usage(inner_block.get("usage")) or render.sum_usages(
            it["agent"].get("usage")
            for it in (inner_block.get("iterations") or [])
            if isinstance(it, dict) and isinstance(it.get("agent"), dict)
        )
    rp_block = run_data.get("review_pass") if isinstance(run_data.get("review_pass"), dict) else None
    sr_usage = render.normalize_usage(rp_block.get("usage")) if rp_block is not None else None
    return {
        "round": round_no,
        "status": run_data.get("run_status") if isinstance(run_data.get("run_status"), str) else None,
        "agent_status": run_data.get("agent_status") if isinstance(run_data.get("agent_status"), str) else None,
        "verdict": run_data.get("verdict_hint") if isinstance(run_data.get("verdict_hint"), str) else None,
        "questions": [q for q in (run_data.get("questions") or []) if isinstance(q, str)][:5],
        "risk": _round_risk(run_data),
        "duration_s": duration_s,
        "started_at": run_data.get("started_at") if isinstance(run_data.get("started_at"), str) else None,
        "ended_at": run_data.get("ended_at") if isinstance(run_data.get("ended_at"), str) else None,
        "model": model,
        "models": models,
        "usage": usage,
        "inner_loop_usage": inner_usage,
        "review_pass_usage": sr_usage,
        "files": _round_files(run_data, repo),
        "warnings": warnings,
        "verify": {
            "status": raw_verify.get("status") if isinstance(raw_verify.get("status"), str) else None,
            "source": raw_verify.get("source") if isinstance(raw_verify.get("source"), str) else None,
            "commands": commands,
        },
    }


def _task_events(events_path: Path, tid: str) -> tuple[list[dict[str, Any]], bool]:
    try:
        raw_bytes = events_path.read_bytes()
    except OSError:
        return [], False
    events: list[dict[str, Any]] = []
    for raw_line in raw_bytes.decode("utf-8", "replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("task") != tid:
            continue
        ev_name = str(obj.get("event") or "").strip()
        if not ev_name:
            continue
        raw_ts = obj.get("ts")
        ts_str = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None
        raw_round = obj.get("round")
        round_no = raw_round if isinstance(raw_round, int) and not isinstance(raw_round, bool) else None
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        entry: dict[str, Any] = {
            "ts": ts_str,
            "time": _format_hhmmss(ts_str),
            "event": ev_name,
            "task": tid,
            "round": round_no,
            "data": data,
        }
        for key in _TIMELINE_EVENT_FIELDS:
            val = data.get(key)
            if val not in (None, ""):
                entry[key] = str(val)[:160]
        events.append(entry)
    truncated = len(events) > TIMELINE_MAX_EVENTS
    if truncated:
        events = events[-TIMELINE_MAX_EVENTS:]
    return events, truncated


def task_timeline(room_dir: Path | str, tid: str) -> dict[str, Any]:
    """Read-only chronological timeline for `tid` from events.jsonl and rounds/<n>/run.json."""
    if not isinstance(tid, str) or not _TASK_ID.match(tid):
        raise UsageError(f"bad task id {tid!r} (expected something like T-0001)")
    rdir = Path(room_dir)
    tdir = rdir / "tasks" / tid
    task_state = _read_json_dict(tdir / "task-state.json") or _read_json_dict(tdir / "state.json") or {}

    title = task_state.get("title") if isinstance(task_state.get("title"), str) else ""
    if not title:
        task_md = tdir / "task.md"
        if task_md.is_file():
            try:
                meta, _ = config.parse_task(task_md.read_text(encoding="utf-8-sig"))
                if isinstance(meta.get("title"), str):
                    title = meta["title"]
            except (RoomError, OSError, ValueError):
                pass

    status = task_state.get("status") if isinstance(task_state.get("status"), str) else None
    raw_rounds_count = task_state.get("rounds")
    rounds_count = raw_rounds_count if isinstance(raw_rounds_count, int) and not isinstance(raw_rounds_count, bool) else None

    repo = _room_repo(rdir)
    rounds_dir = tdir / "rounds"
    rounds: list[dict[str, Any]] = []
    if rounds_dir.is_dir():
        try:
            rdirs = sorted(
                (p for p in rounds_dir.iterdir() if p.is_dir() and p.name.isdigit()),
                key=lambda p: int(p.name),
            )
        except OSError:
            rdirs = []
        for rd in rdirs:
            rounds.append(_round_summary(int(rd.name), rd, repo))

    events, truncated = _task_events(rdir / "events.jsonl", tid)
    return {
        "project": rdir.name,
        "task": tid,
        "title": title,
        "status": status,
        "rounds_count": rounds_count if rounds_count is not None else len(rounds),
        "truncated": truncated,
        "events": events,
        "rounds": rounds,
    }
