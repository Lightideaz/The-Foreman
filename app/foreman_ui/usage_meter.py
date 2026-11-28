"""Usage meter: compute executor token usage per model over 5-hour and 7-day windows across all projects."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _pos_int(val: object) -> int:
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0


def parse_iso(value: object) -> datetime | None:
    """Parse an ISO timestamp and return a timezone-aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def extract_usages(run: dict[str, Any]) -> list[tuple[str, int, int, int]]:
    """Extract (model, total_tokens, input_tokens, output_tokens) records from a run.json dict."""
    default_model = run.get("model") or (run.get("agent") or {}).get("model") or "unknown"
    if not isinstance(default_model, str) or not default_model.strip():
        default_model = "unknown"

    records: list[tuple[str, int, int, int]] = []

    # 1. Main agent usage
    agent_block = run.get("agent") if isinstance(run.get("agent"), dict) else {}
    main_usage = agent_block.get("usage") or run.get("usage")
    if isinstance(main_usage, dict):
        inp = _pos_int(main_usage.get("input_tokens"))
        out = _pos_int(main_usage.get("output_tokens"))
        tot = _pos_int(main_usage.get("total_tokens")) if main_usage.get("total_tokens") is not None else (inp + out)
        if tot > 0 or inp > 0 or out > 0:
            records.append((default_model, tot, inp, out))

    # 2. Inner loop iterations
    inner = run.get("inner_loop")
    if isinstance(inner, dict):
        for it in inner.get("iterations") or []:
            if isinstance(it, dict) and isinstance(it.get("agent"), dict):
                it_agent = it["agent"]
                it_model = it_agent.get("model") or default_model
                if not isinstance(it_model, str) or not it_model.strip():
                    it_model = default_model
                u = it_agent.get("usage")
                if isinstance(u, dict):
                    inp = _pos_int(u.get("input_tokens"))
                    out = _pos_int(u.get("output_tokens"))
                    tot = _pos_int(u.get("total_tokens")) if u.get("total_tokens") is not None else (inp + out)
                    if tot > 0 or inp > 0 or out > 0:
                        records.append((it_model, tot, inp, out))

    return records


def scan_project_rounds(rooms_dir: Path | None) -> list[dict[str, Any]]:
    """Scan all project tasks and rounds under rooms_dir, returning records with timestamp and usages."""
    if rooms_dir is None or not rooms_dir.is_dir():
        return []

    collected: list[dict[str, Any]] = []
    try:
        project_dirs = sorted(rooms_dir.iterdir())
    except OSError:
        return []

    for pdir in project_dirs:
        if not pdir.is_dir():
            continue
        tasks_dir = pdir / "tasks"
        if not tasks_dir.is_dir():
            continue
        try:
            task_dirs = sorted(tasks_dir.iterdir())
        except OSError:
            continue
        for tdir in task_dirs:
            if not tdir.is_dir() or not tdir.name.startswith("T-"):
                continue
            rounds_dir = tdir / "rounds"
            if not rounds_dir.is_dir():
                continue
            try:
                round_dirs = sorted((p for p in rounds_dir.iterdir() if p.is_dir() and p.name.isdigit()),
                                    key=lambda p: int(p.name))
            except OSError:
                continue
            for rdir in round_dirs:
                run_path = rdir / "run.json"
                if not run_path.is_file():
                    continue
                try:
                    data = json.loads(run_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue

                ts = parse_iso(data.get("ended_at")) or parse_iso(data.get("started_at"))
                if ts is None:
                    continue

                usages = extract_usages(data)
                collected.append({
                    "project": pdir.name,
                    "task": tdir.name,
                    "round": int(rdir.name),
                    "ts": ts,
                    "usages": usages,
                })

    return collected


def compute_usage_windows(
    rounds: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute 5-hour and 7-day token totals and per-model breakdowns from round records."""
    if now is None:
        ref_now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        ref_now = now.replace(tzinfo=timezone.utc)
    else:
        ref_now = now.astimezone(timezone.utc)

    cutoff_5h = ref_now - timedelta(hours=5)
    cutoff_7d = ref_now - timedelta(days=7)

    res_5h_models: dict[str, int] = defaultdict(int)
    res_7d_models: dict[str, int] = defaultdict(int)
    tot_5h = in_5h = out_5h = 0
    tot_7d = in_7d = out_7d = 0

    for r in rounds:
        ts: datetime = r["ts"]
        if ts > ref_now:
            # Round from future: still include if within window or treat as recent
            pass
        in_5h_window = ts >= cutoff_5h
        in_7d_window = ts >= cutoff_7d

        if not (in_5h_window or in_7d_window):
            continue

        for model, tot, inp, out in r["usages"]:
            if in_5h_window:
                tot_5h += tot
                in_5h += inp
                out_5h += out
                res_5h_models[model] += tot

            if in_7d_window:
                tot_7d += tot
                in_7d += inp
                out_7d += out
                res_7d_models[model] += tot

    return {
        "5h": {
            "tokens": tot_5h,
            "total_tokens": tot_5h,
            "input_tokens": in_5h,
            "output_tokens": out_5h,
            "models": dict(sorted(res_5h_models.items())),
        },
        "7d": {
            "tokens": tot_7d,
            "total_tokens": tot_7d,
            "input_tokens": in_7d,
            "output_tokens": out_7d,
            "models": dict(sorted(res_7d_models.items())),
        },
    }


def meter(
    rooms_dir: Path | None,
    settings: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Calculate token usage across all projects for 5h and 7d windows and check alert thresholds."""
    rounds = scan_project_rounds(rooms_dir)
    windows = compute_usage_windows(rounds, now=now)

    cfg_usage = (settings or {}).get("usage") if isinstance((settings or {}).get("usage"), dict) else {}
    thresh_5h = _pos_int(cfg_usage.get("alert_tokens_5h"))
    thresh_7d = _pos_int(cfg_usage.get("alert_tokens_7d"))

    w5 = windows["5h"]
    w7 = windows["7d"]

    w5_exceeded = bool(thresh_5h > 0 and w5["total_tokens"] >= thresh_5h)
    w7_exceeded = bool(thresh_7d > 0 and w7["total_tokens"] >= thresh_7d)

    w5["threshold"] = thresh_5h
    w5["exceeded"] = w5_exceeded

    w7["threshold"] = thresh_7d
    w7["exceeded"] = w7_exceeded

    alerts: list[dict[str, Any]] = []
    if w5_exceeded:
        alerts.append({
            "window": "5h",
            "tokens": w5["total_tokens"],
            "threshold": thresh_5h,
        })
    if w7_exceeded:
        alerts.append({
            "window": "7d",
            "tokens": w7["total_tokens"],
            "threshold": thresh_7d,
        })

    return {
        "windows": {
            "5h": w5,
            "7d": w7,
        },
        "alerts": alerts,
    }
