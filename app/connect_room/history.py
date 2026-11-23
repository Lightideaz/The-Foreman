"""What a room's own history says about its rounds (read-only, from run.json files).

usual_round(): the median duration of the final round of accepted tasks, once there are enough of them.
A running round that passes STUCK_FACTOR times that is "likely stuck": a notice for the manager, never a
kill. The hard timeout still applies.
"""
from __future__ import annotations

import statistics

from . import store

MIN_SAMPLES = 5
STUCK_FACTOR = 2.5
MAX_SAMPLES = 50  # the most recent accepted tasks only: a room's pace changes over time


def usual_round(room) -> dict | None:
    """{"median_s", "samples", "threshold_s"} or None when fewer than MIN_SAMPLES accepted rounds exist."""
    durations: list[float] = []
    for tid in reversed(room.task_ids()):
        task = store.read_json(room.task_dir(tid) / "task-state.json", default={}) or {}
        if task.get("status") != "ACCEPTED" or not task.get("rounds"):
            continue
        run = store.read_json(room.round_dir(tid, task["rounds"]) / "run.json", default={}) or {}
        if run.get("run_status") == "COMPLETED" and isinstance(run.get("duration_s"), (int, float)):
            durations.append(float(run["duration_s"]))
        if len(durations) >= MAX_SAMPLES:
            break
    if len(durations) < MIN_SAMPLES:
        return None
    median = statistics.median(durations)
    return {"median_s": round(median, 1), "samples": len(durations), "threshold_s": round(median * STUCK_FACTOR, 1)}
