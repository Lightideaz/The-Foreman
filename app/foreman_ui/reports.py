"""Reports: read-only measures of how well the executor does, per room. Pure apart from an injected git reader.

Definitions (docs/UI-DESIGN.md §8.1):
- first pass: round 1 completed, its first verify passed, the verified head is the executor's snapshot
  (no manager commit before it), and the task needed one round. This is the headline.
- clean verify: round 1 completed and its first verify passed (the owner's baseline definition).
- manager commit: a commit on the task branch not made with the snapshot identity.
Fields added by later versions of run.json (model, effort, failure class, iterations) are optional.
"""
from __future__ import annotations

import json
import re
import statistics
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable

from connect_room import config, proc, render

from . import manager_cost

SNAPSHOT_EMAILS = ("foreman@localhost", "connect-room@localhost")
FINISHED = ("ACCEPTED", "REJECTED", "MERGED_MANUALLY")
RANGES = {"7d": 7, "30d": 30, "all": None}
CHECK_KINDS = (("typecheck", ("typecheck", "tsc", "mypy", "pyright")),
               ("format", ("format", "prettier", "black --check")),
               ("lint", ("lint", "ruff", "flake8", "eslint")),
               ("test", ("test", "pytest", "vitest", "jest", "coverage", "unittest")))
CLASSES = ("code", "environment", "flaky")
MIN_TREND_TASKS = 5
GROUP_SIZE = 5
WEEKLY_AFTER_DAYS = 21


class GitReader:
    """Read-only git access to the project repository."""

    def __init__(self, repo: Path, timeout: float = 30):
        self.repo, self.timeout = repo, timeout

    def _run(self, *args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(self.repo), *args], capture_output=True,
                               timeout=self.timeout, stdin=subprocess.DEVNULL, **proc.no_window())
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None

    def branch_commits(self, base: str, branch: str) -> list[dict] | None:
        out = self._run("log", f"{base}..{branch}", "--format=%H%x1f%ae%x1f%s")
        if out is None:
            return None
        rows = [line.split("\x1f", 2) for line in out.splitlines() if line]
        return [{"sha": r[0], "email": r[1], "subject": r[2] if len(r) > 2 else ""} for r in rows]

    def commits_between(self, older: str, newer: str) -> int | None:
        out = self._run("rev-list", "--count", f"{older}..{newer}")
        return int(out) if out and out.isdigit() else None


def check_kind(command: str) -> str:
    c = command.lower()
    for kind, words in CHECK_KINDS:
        if any(w in c for w in words):
            return kind
    return "other"


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _pos_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _verify_files(rdir: Path) -> list[dict]:
    def order(p: Path) -> int:
        tail = p.stem.rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else 0
    return [_read_json(p) for p in sorted(rdir.glob("verify-manual-*.json"), key=order)]


def _first_verify(run: dict, manual: list[dict]) -> dict | None:
    """The first verify of a round: The Foreman's own run when it ran, else the first manual verify."""
    v = run.get("verify") or {}
    if v.get("status") in ("PASSED", "FAILED") and v.get("source") == "room":
        return {"status": v["status"], "head": (run.get("git") or {}).get("snapshot_sha"), "commands": v.get("commands") or [],
                "failure_class": v.get("failure_class") or run.get("failure_class")}
    return manual[0] if manual else None


def _exit(cmd: dict) -> object:
    return cmd.get("room_exit_code", cmd.get("exit_code"))


def _limit_minutes(task_dir: Path, room_limit: int) -> int:
    try:
        meta, _ = config.parse_task((task_dir / "task.md").read_text(encoding="utf-8"))
        return int(meta.get("timeout_minutes") or room_limit)
    except (OSError, ValueError, TypeError, config.ConfigError):
        return room_limit


def _round_usage_entries(run: dict) -> list[tuple[str, dict[str, int | None]]]:
    """Return [(model_label, normalized_usage)] for every execution in a round without double counting."""
    if not isinstance(run, dict):
        return []
    agent_block = run.get("agent") if isinstance(run.get("agent"), dict) else {}
    default_model = run.get("model") or agent_block.get("model")
    if not isinstance(default_model, str) or not default_model.strip():
        default_model = "agy default"
    else:
        default_model = default_model.strip()

    entries: list[tuple[str, dict[str, int | None]]] = []
    attempts = agent_block.get("attempts")
    att_entries: list[tuple[str, dict[str, int | None]]] = []
    if isinstance(attempts, list):
        for att in attempts:
            if not isinstance(att, dict):
                continue
            u = render.normalize_usage(att.get("usage"))
            if u is not None:
                m = att.get("model")
                m_name = m.strip() if isinstance(m, str) and m.strip() else default_model
                att_entries.append((m_name, u))
    if att_entries:
        entries.extend(att_entries)
    else:
        main_u = render.normalize_usage(agent_block.get("usage"))
        if main_u is not None:
            entries.append((default_model, main_u))

    inner = run.get("inner_loop")
    if isinstance(inner, dict):
        inner_entries: list[tuple[str, dict[str, int | None]]] = []
        for it in inner.get("iterations") or []:
            if isinstance(it, dict) and isinstance(it.get("agent"), dict):
                it_ag = it["agent"]
                u = render.normalize_usage(it_ag.get("usage"))
                if u is not None:
                    m = it_ag.get("model")
                    m_name = m.strip() if isinstance(m, str) and m.strip() else default_model
                    inner_entries.append((m_name, u))
        if inner_entries:
            entries.extend(inner_entries)
        else:
            iu = render.normalize_usage(inner.get("usage"))
            if iu is not None:
                entries.append((default_model, iu))

    rp = run.get("review_pass")
    if isinstance(rp, dict):
        sr_u = render.normalize_usage(rp.get("usage"))
        if sr_u is not None:
            m = rp.get("model")
            m_name = m.strip() if isinstance(m, str) and m.strip() else default_model
            entries.append((m_name, sr_u))

    if not entries:
        top_u = render.normalize_usage(run.get("usage"))
        if top_u is not None:
            entries.append((default_model, top_u))
    return entries


def _executor_usage(rounds: list[dict]) -> dict[str, int] | None:
    ex_in = ex_out = ex_total = 0
    has_usage = False
    for r in rounds:
        for _, u in _round_usage_entries(r["run"]):
            if any(u.get(k) is not None for k in ("input_tokens", "output_tokens", "total_tokens")):
                has_usage = True
                ui = _pos_int(u.get("input_tokens"))
                uo = _pos_int(u.get("output_tokens"))
                ut = _pos_int(u.get("total_tokens")) if u.get("total_tokens") is not None else (ui + uo)
                ex_in += ui
                ex_out += uo
                ex_total += ut
    return {"input": ex_in, "output": ex_out, "total": ex_total} if has_usage else None


def _aggregate_usage_details(details: list[dict]) -> dict[str, object] | None:
    if not details:
        return None
    total = render.sum_usages(details)
    if total is None:
        return None
    by_model_items: dict[str, list[dict]] = {}
    for d in details:
        for m_name, m_u in (d.get("by_model") or {}).items():
            by_model_items.setdefault(m_name, []).append(m_u)
    return {
        **total,
        "by_model": {
            m_name: summed
            for m_name in sorted(by_model_items)
            if (summed := render.sum_usages(by_model_items[m_name])) is not None
        },
    }


def _executor_usage_detail(rounds: list[dict]) -> dict[str, object] | None:
    by_model_items: dict[str, list[dict[str, int | None]]] = {}
    all_items: list[dict[str, int | None]] = []
    for r in rounds:
        for model_name, u in _round_usage_entries(r["run"]):
            all_items.append(u)
            by_model_items.setdefault(model_name, []).append(u)
    total = render.sum_usages(all_items)
    if total is None:
        return None
    by_model: dict[str, dict[str, int | None]] = {}
    for model_name in sorted(by_model_items):
        summed = render.sum_usages(by_model_items[model_name])
        if summed is not None:
            by_model[model_name] = summed
    return {**total, "by_model": by_model}


def _task_window(state: dict, rounds: list[dict], created: datetime | None,
                 task_events: dict[str, dict[str, datetime]] | None,
                 now: datetime | None) -> tuple[datetime, datetime] | None:
    ev = (task_events or {}).get(state["id"], {})
    run_starts = [dt for dt in (_parse_ts(r["run"].get("started_at")) for r in rounds) if dt]
    run_ends = [dt for dt in (_parse_ts(r["run"].get("ended_at")) or _parse_ts(r["run"].get("started_at"))
                              for r in rounds) if dt]
    start = created or ev.get("created") or (min(run_starts) if run_starts else None)
    if start is None:
        return None
    if state.get("status") in FINISHED:
        hist_end = None
        for entry in reversed(state.get("history") or []):
            if isinstance(entry, dict) and entry.get("status") in FINISHED:
                hist_end = _parse_ts(entry.get("ts"))
                if hist_end is not None:
                    break
        end = ev.get("finished") or hist_end or (max(run_ends) if run_ends else start)
    else:
        end = now or datetime.now().astimezone()
    return (start, end)


def task_record(task_dir: Path, room_limit: int, git: GitReader | None,
                task_events: dict[str, dict[str, datetime]] | None = None,
                now: datetime | None = None) -> dict | None:
    state = _read_json(task_dir / "task-state.json")
    if not state.get("id"):
        return None
    limit = _limit_minutes(task_dir, room_limit)
    rounds = []
    rdirs = sorted((p for p in (task_dir / "rounds").glob("*") if p.name.isdigit()), key=lambda p: int(p.name)) \
        if (task_dir / "rounds").is_dir() else []
    for rd in rdirs:
        run = _read_json(rd / "run.json")
        manual = _verify_files(rd)
        status, dur = run.get("run_status"), run.get("duration_s")
        timed_out = status == "TIMED_OUT" or (status in ("CRASHED", "INTERRUPTED") and isinstance(dur, (int, float))
                                               and dur >= (limit - 1) * 60)
        rounds.append({"n": int(rd.name), "status": status, "duration_s": dur, "timed_out": timed_out, "run": run,
                       "manual": manual, "first": _first_verify(run, manual)})
    created = _parse_ts(state.get("created_at")) or _parse_ts(((state.get("history") or [{}])[0]).get("ts"))
    history = state.get("history") or []
    record = {"id": state["id"], "title": state.get("title", ""), "status": state.get("status", "?"),
              "rounds": state.get("rounds", len(rounds)), "created": created.isoformat() if created else None,
              "updated": history[-1].get("ts") if history else None,
              "accepted_commit": (state.get("accepted_commit") or state.get("merged_commit") or "")[:7] or None,
              "merged_commit": (state.get("merged_commit") or "")[:7] or None,
              "report_round": rounds[-1]["n"] if rounds else None}
    # Manager commits on the branch (read-only git).
    commits = git.branch_commits(state["base_sha"], state["branch"]) if git and state.get("base_sha") and state.get("branch") else None
    manager = [c for c in commits or [] if c["email"].lower() not in SNAPSHOT_EMAILS]
    record["git_known"] = commits is not None
    record["manager_commits"] = [{"sha": c["sha"][:7], "subject": c["subject"],
                                  "merge": c["subject"].startswith("Merge ")} for c in manager]
    r1 = rounds[0] if rounds else None
    first = r1["first"] if r1 else None
    completed = bool(r1 and r1["status"] == "COMPLETED")
    passed = bool(first and first.get("status") == "PASSED")
    snapshot = ((r1 or {}).get("run", {}).get("git") or {}).get("snapshot_sha")
    before = None
    if first and snapshot and first.get("head"):
        before = 0 if first["head"] == snapshot else (git.commits_between(snapshot, first["head"]) if git else None)
    record["clean_verify"] = completed and passed
    record["first_pass"] = completed and passed and before == 0 and record["rounds"] == 1
    failing = next((r["first"] for r in rounds if r["first"] and r["first"].get("status") == "FAILED"), None)
    record["failed_checks"] = sorted({check_kind(c.get("command", "")) for c in (failing or {}).get("commands") or []
                                      if _exit(c) not in (0, None) or c.get("timed_out")})
    cls = (failing or {}).get("failure_class") if failing else None
    record["failure_class"] = (cls if cls in CLASSES else "unknown") if failing else None
    durations = [r["duration_s"] for r in rounds if isinstance(r["duration_s"], (int, float))]
    record["duration_s"] = round(sum(durations), 1) if durations else None
    record["round_durations"] = durations
    record["timed_out"] = any(r["timed_out"] for r in rounds)
    record["interrupted"] = any(r["status"] in ("CRASHED", "INTERRUPTED") and not r["timed_out"] for r in rounds)
    record["aborted"] = any(r["status"] == "ABORTED_PERMISSION" for r in rounds)
    record["warnings"] = sorted({w for r in rounds for w in (r["run"].get("warnings") or []) if isinstance(w, str)})
    record["verify_runs"] = sum(len(r["manual"]) for r in rounds) + sum(
        1 for r in rounds if (r["run"].get("verify") or {}).get("source") == "room")
    def _run_model(run: dict) -> str | None:
        m = run.get("model") or (run.get("agent") if isinstance(run.get("agent"), dict) else {}).get("model")
        return m.strip() if isinstance(m, str) and m.strip() else None

    def _run_effort(run: dict) -> str | None:
        e = run.get("effort") or (run.get("agent") if isinstance(run.get("agent"), dict) else {}).get("effort")
        return e.strip() if isinstance(e, str) and e.strip() else None

    record["models"] = [m for m in (_run_model(r["run"]) for r in rounds) if m]
    record["efforts"] = [e for e in (_run_effort(r["run"]) for r in rounds) if e]
    record["denied"] = sum(len((r["run"].get("activity") or {}).get("refused") or []) for r in rounds)
    record["executor_usage"] = _executor_usage(rounds)
    record["executor_usage_detail"] = _executor_usage_detail(rounds)
    week_dt = created or next((dt for dt in (_parse_ts(r["run"].get("started_at")) for r in rounds) if dt), None)
    if week_dt is not None:
        day = week_dt.date()
        record["_usage_week"] = (day - timedelta(days=day.weekday())).isoformat()
    else:
        record["_usage_week"] = None
    record["_window"] = _task_window(state, rounds, created, task_events, now)
    return record


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def trend(tasks: list[dict]) -> dict:
    """First-pass and clean-verify rates over time: weekly once the data spans three weeks, else per five tasks."""
    done = sorted((t for t in tasks if t["status"] in FINISHED and t["created"]), key=lambda t: t["created"])
    if len(done) < MIN_TREND_TASKS:
        return {"unit": None, "points": [], "finished": len(done), "needed": MIN_TREND_TASKS}
    first, last = _parse_ts(done[0]["created"]), _parse_ts(done[-1]["created"])
    groups: list[tuple[str, list[dict]]] = []
    if first and last and (last - first).days >= WEEKLY_AFTER_DAYS:
        unit = "week"
        for t in done:
            day = _parse_ts(t["created"]).date()
            start = (day - timedelta(days=day.weekday())).isoformat()
            if not groups or groups[-1][0] != start:
                groups.append((start, []))
            groups[-1][1].append(t)
    else:
        unit = "group"
        for i in range(0, len(done), GROUP_SIZE):
            chunk = done[i:i + GROUP_SIZE]
            groups.append((f"{i + 1}-{i + len(chunk)}", chunk))
    # from/to: creation dates (YYYY-MM-DD as recorded) of the first and last task, for date markers.
    points = [{"label": label, "size": len(g), "small": len(g) < GROUP_SIZE,
               "from": g[0]["created"][:10], "to": g[-1]["created"][:10],
               "first_pass": _rate(sum(t["first_pass"] for t in g), len(g)),
               "clean_verify": _rate(sum(t["clean_verify"] for t in g), len(g))} for label, g in groups]
    return {"unit": unit, "points": points, "finished": len(done), "needed": MIN_TREND_TASKS}


def _read_room_events(room_dir: Path) -> tuple[dict[str, int], dict[str, dict[str, datetime]]]:
    skipped: dict[str, int] = {}
    times: dict[str, dict[str, datetime]] = {}
    try:
        lines = (room_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return skipped, times
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        ev, tid = e.get("event"), e.get("task")
        if not isinstance(tid, str) or not tid:
            continue
        if ev == "verify_gate_skipped":
            skipped[tid] = skipped.get(tid, 0) + 1
        elif ev == "task_created":
            ts = _parse_ts(e.get("ts"))
            if ts is not None and "created" not in times.setdefault(tid, {}):
                times[tid]["created"] = ts
        elif ev in ("task_accepted", "task_rejected", "task_merged_manually"):
            ts = _parse_ts(e.get("ts"))
            if ts is not None:
                times.setdefault(tid, {})["finished"] = ts
    return skipped, times


def _skipped_verify(room_dir: Path, ids: set[str]) -> int:
    skipped, _ = _read_room_events(room_dir)
    return sum(skipped.get(tid, 0) for tid in ids)


def _count(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


def build_report(room_dir: Path, range_key: str = "all", now: datetime | None = None,
                 git_factory: Callable[[Path], GitReader | None] = GitReader,
                 claude_home: Path | None = None) -> dict:
    if range_key not in RANGES:
        raise ValueError(f"range must be one of {', '.join(RANGES)}")
    cfg = config.load_room_config(room_dir / "room.toml")
    repo = Path(cfg["project"]["repo"])
    git = git_factory(repo) if repo.is_dir() else None
    room_limit = int(cfg["agent"].get("timeout_minutes") or 45)
    ref_now = now or datetime.now().astimezone()
    skipped_by_task, task_events = _read_room_events(room_dir)
    records = [r for r in (task_record(d, room_limit, git, task_events=task_events, now=ref_now)
                           for d in sorted((room_dir / "tasks").glob("T-*")) if d.is_dir()) if r]
    days = RANGES[range_key]
    if days is not None:
        cutoff = ref_now - timedelta(days=days)
        records = [r for r in records if r["created"] and _parse_ts(r["created"]) >= cutoff]
    transcripts_found, transcript_records = manager_cost.load_records(repo, home=claude_home)
    for r in records:
        win = r["_window"]
        if win is not None:
            mgr = manager_cost.summarize(manager_cost.aggregate_windows(transcript_records, [win]))
            mgr["window"] = {"start": win[0].isoformat(), "end": win[1].isoformat()}
        else:
            mgr = manager_cost.summarize({})
            mgr["window"] = None
        r["manager_usage"] = mgr
    windows = [r["_window"] for r in records if r["_window"] is not None]
    room_mgr = manager_cost.summarize(manager_cost.aggregate_windows(transcript_records, windows))
    room_mgr["transcripts_found"] = transcripts_found
    exec_tasks = [r["executor_usage"] for r in records if r["executor_usage"] is not None]
    room_exec = {
        "input": sum(u["input"] for u in exec_tasks),
        "output": sum(u["output"] for u in exec_tasks),
        "total": sum(u["total"] for u in exec_tasks),
        "tasks_with_usage": len(exec_tasks),
    }
    exec_details = [r["executor_usage_detail"] for r in records if r["executor_usage_detail"] is not None]
    room_exec_detail = _aggregate_usage_details(exec_details)

    weekly_buckets: dict[str, list[dict]] = {}
    for r in records:
        wk = r.get("_usage_week")
        if wk and r.get("executor_usage_detail") is not None:
            weekly_buckets.setdefault(wk, []).append(r["executor_usage_detail"])
    weekly_usage: list[dict] = []
    for wk in sorted(weekly_buckets):
        details = weekly_buckets[wk]
        agg = _aggregate_usage_details(details)
        if agg is None:
            continue
        wk_start = datetime.fromisoformat(wk).date()
        weekly_usage.append({
            "week": wk,
            "from": wk,
            "to": (wk_start + timedelta(days=6)).isoformat(),
            "tasks": len(details),
            **agg,
        })

    finished = [r for r in records if r["status"] in FINISHED]
    n = len(finished)
    durations = [d for r in records for d in r["round_durations"]]
    failing = [r for r in finished if r["failed_checks"]]
    by_check = {k: 0 for k in ("test", "typecheck", "lint", "format", "other")}
    for r in failing:
        for k in r["failed_checks"]:
            by_check[k] += 1
    by_class = {k: 0 for k in (*CLASSES, "unknown")}
    for r in failing:
        by_class[r["failure_class"] or "unknown"] += 1
    models = _count(m for r in records for m in r["models"])
    efforts = _count(e for r in records for e in r["efforts"])
    counts = {
        "tasks": len(records), "finished": n, "open": len(records) - n,
        "accepted": sum(r["status"] == "ACCEPTED" for r in records),
        "merged_manually": sum(r["status"] == "MERGED_MANUALLY" for r in records),
        "done": sum(r["status"] in ("ACCEPTED", "MERGED_MANUALLY") for r in records),
        "rejected": sum(r["status"] == "REJECTED" for r in records),
        "first_pass": sum(r["first_pass"] for r in finished), "clean_verify": sum(r["clean_verify"] for r in finished),
        "timeouts": sum(r["timed_out"] for r in finished), "interrupted": sum(r["interrupted"] for r in finished),
        "aborted": sum(r["aborted"] for r in finished),
        "with_manager_commits": sum(bool(r["manager_commits"]) for r in finished),
        "manager_commits": sum(len(r["manager_commits"]) for r in finished),
        "merges": sum(sum(c["merge"] for c in r["manager_commits"]) for r in finished),
        "skipped_verify": sum(skipped_by_task.get(r["id"], 0) for r in finished),
        "claim_mismatch": sum("CLAIM_MISMATCH" in r["warnings"] for r in finished),
        "denied_tasks": sum(("DENIED_BY_RULE" in r["warnings"]) or r["denied"] > 0 for r in finished),
        "git_unknown": sum(not r["git_known"] for r in finished),
    }
    return {
        "room": room_dir.name, "range": range_key,
        "generated_at": ref_now.isoformat(timespec="seconds"),
        "counts": counts,
        "rates": {"first_pass": _rate(counts["first_pass"], n), "clean_verify": _rate(counts["clean_verify"], n)},
        "rounds": {"median_s": round(statistics.median(durations), 1) if durations else None,
                   "longest_s": max(durations) if durations else None,
                   "per_task": round(sum(r["rounds"] for r in finished) / n, 2) if n else None,
                   "verify_runs_per_task": round(sum(r["verify_runs"] for r in finished) / n, 2) if n else None},
        "failures": {"tasks": len(failing), "by_check": by_check, "by_class": by_class},
        "trend": trend(records),
        "interventions": [{"task": r["id"], "title": r["title"], "commits": r["manager_commits"]}
                          for r in finished if r["manager_commits"]],
        "executor": {"models": models or ({cfg["agent"].get("model") or "default": 0}),
                     "efforts": efforts or ({cfg["agent"].get("effort") or "default": 0}),
                     "source": "rounds" if models else "room"},
        "tokens": {"executor": room_exec, "executor_detail": room_exec_detail, "weekly": weekly_usage, "manager": room_mgr},
        "tasks": [{k: r[k] for k in ("id", "title", "status", "rounds", "first_pass", "clean_verify", "duration_s",
                                     "timed_out", "interrupted", "aborted", "warnings", "failed_checks", "failure_class",
                                     "accepted_commit", "merged_commit", "report_round", "created", "executor_usage",
                                     "executor_usage_detail", "manager_usage")}
                  | {"models": list(dict.fromkeys(r["models"])), "manager_commits": len(r["manager_commits"])}
                  for r in records],
    }
