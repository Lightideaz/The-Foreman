"""SVG proof card generator for a task (pure stdlib, all text XML-escaped)."""
from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from connect_room import store
from connect_room.errors import RoomError
from connect_room.state import Room, resolve_room_dir

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _resolve_room(project: Path | str | Room) -> Room:
    if isinstance(project, Room):
        return project
    if isinstance(project, Path):
        return Room.open(project)
    if isinstance(project, str):
        candidate = Path(project)
        if (candidate / "room.toml").is_file():
            return Room.open(candidate)
        return Room.open(resolve_room_dir(project))
    raise TypeError(f"unsupported project reference: {type(project).__name__}")


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = store.read_json(path, default=None)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _latest_manual_verify(round_dir: Path) -> dict[str, Any] | None:
    manual: list[tuple[int, Path]] = []
    try:
        for p in round_dir.iterdir():
            if p.name.startswith("verify-manual-") and p.name.endswith(".json"):
                suffix = p.stem.rsplit("-", 1)[-1]
                if suffix.isdigit():
                    manual.append((int(suffix), p))
    except OSError:
        return None
    for _, path in sorted(manual, reverse=True):
        rec = _read_json_dict(path)
        if rec is not None:
            return rec
    return None


def _fmt_duration(total_s: float, has_duration: bool) -> str:
    if not has_duration:
        return "-"
    rounded = round(max(0.0, total_s), 1)
    if rounded < 60:
        return f"{rounded:g}s"
    mins = int(rounded // 60)
    rem = int(round(rounded % 60))
    if rem == 60:
        mins += 1
        rem = 0
    return f"{mins}m {rem:02d}s"


def _xml_escape(value: object) -> str:
    cleaned = _CTRL_RE.sub("", str(value if value is not None else ""))
    return html.escape(cleaned, quote=True)


def _truncate(text: str, limit: int = 58) -> str:
    s = " ".join(text.split())
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


def build_card_data(project: Path | str | Room, tid: str) -> dict[str, Any]:
    """Collect sanitized proof-card metrics for task `tid` in `project`."""
    room = _resolve_room(project)
    task = room.load_task(tid)
    try:
        meta, _ = room.task_meta(tid)
    except (RoomError, OSError, ValueError):
        meta = {}

    title = str(meta.get("title") or task.get("title") or tid).strip() or tid
    status = str(task.get("status") or "UNKNOWN")
    rounds_count = int(task.get("rounds") or 0)

    runs: list[dict[str, Any]] = []
    for round_no in range(1, rounds_count + 1):
        rec = _read_json_dict(room.round_dir(tid, round_no) / "run.json")
        if rec is not None:
            runs.append(rec)

    latest_run = runs[-1] if runs else None
    latest_manual = _latest_manual_verify(room.round_dir(tid, rounds_count)) if rounds_count > 0 else None

    default_sandbox = bool(room.config["agent"].get("sandbox", True))
    if runs:
        sandbox_kept = all(
            bool((r.get("agent") or {}).get("sandbox", default_sandbox))
            for r in runs
            if isinstance(r, dict)
        )
    else:
        sandbox_kept = default_sandbox

    total_duration = 0.0
    has_duration = False
    for run in runs:
        dur = run.get("duration_s")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            total_duration += float(dur)
            has_duration = True

    warnings: list[str] = []
    for src in ((latest_run or {}).get("warnings") or [], (latest_manual or {}).get("warnings") or []):
        for w in src:
            if w and str(w) not in warnings:
                warnings.append(str(w))

    run_verify = latest_run.get("verify") if latest_run and isinstance(latest_run.get("verify"), dict) else None
    if latest_manual is not None:
        verify_status = str(latest_manual.get("status") or "UNKNOWN")
        verify_cmds = [c for c in (latest_manual.get("commands") or []) if isinstance(c, dict)]
    elif run_verify is not None:
        verify_status = str(run_verify.get("status") or "NOT_RUN")
        verify_cmds = [c for c in (run_verify.get("commands") or []) if isinstance(c, dict)]
    else:
        verify_status = "NOT_RUN"
        verify_cmds = []

    host_cmds = [
        c for c in verify_cmds
        if c.get("room_exit_code") is not None or c.get("timed_out")
    ]
    host_passed = sum(
        1 for c in host_cmds
        if c.get("room_exit_code") == 0 and not c.get("timed_out")
    )
    host_total = len(host_cmds)

    if host_total > 0:
        tests_label = f"{host_passed}/{host_total}"
    elif verify_status == "PASSED":
        tests_label = "PASSED"
    else:
        tests_label = "0/0"

    accepted_commit = str(task.get("accepted_commit") or "").strip()

    return {
        "project": room.dir.name,
        "task": tid,
        "title": title,
        "status": status,
        "rounds": rounds_count,
        "sandbox_kept": sandbox_kept,
        "verify_status": verify_status,
        "host_passed": host_passed,
        "host_total": host_total,
        "tests_label": tests_label,
        "warnings_count": len(warnings),
        "warnings": warnings,
        "duration_s": round(total_duration, 1) if has_duration else None,
        "duration_text": _fmt_duration(total_duration, has_duration),
        "accepted_commit": accepted_commit[:7] if accepted_commit else "",
    }


def render_svg(card: dict[str, Any]) -> str:
    """Render a coffee-palette SVG proof card with all dynamic text escaped."""
    project = _xml_escape(card.get("project") or "")
    task_id = _xml_escape(card.get("task") or "")
    title = _xml_escape(_truncate(str(card.get("title") or task_id or "Task"), 56))
    status = str(card.get("status") or "UNKNOWN")
    status_esc = _xml_escape(status)
    rounds = _xml_escape(str(int(card.get("rounds") or 0)))
    sandbox_kept = bool(card.get("sandbox_kept"))
    sandbox_text = _xml_escape("Kept" if sandbox_kept else "Disabled")
    tests_text = _xml_escape(str(card.get("tests_label") or "0/0"))
    warnings_count = int(card.get("warnings_count") or 0)
    warnings_text = _xml_escape(str(warnings_count))
    duration_text = _xml_escape(str(card.get("duration_text") or "-"))
    commit = _xml_escape(str(card.get("accepted_commit") or ""))
    verify_status = str(card.get("verify_status") or "NOT_RUN")

    if status == "ACCEPTED":
        badge_bg, badge_fg = "#E3F0E6", "#2F7D4A"
    elif status == "REJECTED":
        badge_bg, badge_fg = "#F9E2DD", "#C2412D"
    else:
        badge_bg, badge_fg = "#F6EBD3", "#8A5A00"

    tests_fg = "#2F7D4A" if verify_status == "PASSED" else "#1C1C1A"
    warn_fg = "#2F7D4A" if warnings_count == 0 else "#8A5A00"
    sandbox_fg = "#2F7D4A" if sandbox_kept else "#C2412D"
    footer_right = f"Commit {commit}" if commit else "Local verification"

    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<svg xmlns="http://www.w3.org/2000/svg" width="680" height="340" viewBox="0 0 680 340" role="img" aria-label="The Foreman Proof Card">',
        '  <rect x="0" y="0" width="680" height="340" rx="18" fill="#E3E2DC"/>',
        '  <rect x="14" y="14" width="652" height="312" rx="14" fill="#FAFAF8" stroke="#D6D4CE" stroke-width="1"/>',
        '  <rect x="36" y="34" width="22" height="22" rx="6" fill="#F0583A"/>',
        '  <path d="M41 48a6 6 0 0 1 12 0M39.5 48h15v2h-15zM47 42v-2.5" fill="none" stroke="#FFFFFF" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>',
        '  <text x="68" y="49" font-family="IBM Plex Mono, Consolas, monospace" font-size="11.5" font-weight="500" letter-spacing="1.4" fill="#6F6E68">THE FOREMAN · PROOF CARD</text>',
        f'  <rect x="526" y="33" width="118" height="24" rx="12" fill="{badge_bg}"/>',
        f'  <text x="585" y="49" text-anchor="middle" font-family="IBM Plex Mono, Consolas, monospace" font-size="11" font-weight="600" letter-spacing="1" fill="{badge_fg}">{status_esc}</text>',
        f'  <text x="36" y="84" font-family="IBM Plex Mono, Consolas, monospace" font-size="12" fill="#6F6E68">{project} · {task_id}</text>',
        f'  <text x="36" y="114" font-family="Inter, Segoe UI, system-ui, sans-serif" font-size="22" font-weight="600" fill="#1C1C1A">{title}</text>',
        '  <line x1="36" y1="134" x2="644" y2="134" stroke="#E5E3DE" stroke-width="1"/>',
        '  <rect x="36" y="152" width="194" height="64" rx="10" fill="#EEEDE8" stroke="#E5E3DE" stroke-width="1"/>',
        '  <text x="50" y="173" font-family="IBM Plex Mono, Consolas, monospace" font-size="10.5" letter-spacing="1" fill="#6F6E68">ROUNDS</text>',
        f'  <text x="50" y="202" font-family="IBM Plex Mono, Consolas, monospace" font-size="22" font-weight="600" fill="#1C1C1A">{rounds}</text>',
        '  <rect x="243" y="152" width="194" height="64" rx="10" fill="#EEEDE8" stroke="#E5E3DE" stroke-width="1"/>',
        '  <text x="257" y="173" font-family="IBM Plex Mono, Consolas, monospace" font-size="10.5" letter-spacing="1" fill="#6F6E68">SANDBOX KEPT</text>',
        f'  <text x="257" y="202" font-family="IBM Plex Mono, Consolas, monospace" font-size="20" font-weight="600" fill="{sandbox_fg}">{sandbox_text}</text>',
        '  <rect x="450" y="152" width="194" height="64" rx="10" fill="#EEEDE8" stroke="#E5E3DE" stroke-width="1"/>',
        '  <text x="464" y="173" font-family="IBM Plex Mono, Consolas, monospace" font-size="10.5" letter-spacing="1" fill="#6F6E68">TESTS PASSED ON HOST</text>',
        f'  <text x="464" y="202" font-family="IBM Plex Mono, Consolas, monospace" font-size="22" font-weight="600" fill="{tests_fg}">{tests_text}</text>',
        '  <rect x="36" y="228" width="298" height="60" rx="10" fill="#EEEDE8" stroke="#E5E3DE" stroke-width="1"/>',
        '  <text x="50" y="249" font-family="IBM Plex Mono, Consolas, monospace" font-size="10.5" letter-spacing="1" fill="#6F6E68">WARNINGS</text>',
        f'  <text x="50" y="276" font-family="IBM Plex Mono, Consolas, monospace" font-size="20" font-weight="600" fill="{warn_fg}">{warnings_text}</text>',
        '  <rect x="346" y="228" width="298" height="60" rx="10" fill="#EEEDE8" stroke="#E5E3DE" stroke-width="1"/>',
        '  <text x="360" y="249" font-family="IBM Plex Mono, Consolas, monospace" font-size="10.5" letter-spacing="1" fill="#6F6E68">DURATION</text>',
        f'  <text x="360" y="276" font-family="IBM Plex Mono, Consolas, monospace" font-size="20" font-weight="600" fill="#1C1C1A">{duration_text}</text>',
        '  <text x="36" y="310" font-family="IBM Plex Mono, Consolas, monospace" font-size="11" fill="#9C9A93">Local only · No network · Verified on host</text>',
        f'  <text x="644" y="310" text-anchor="end" font-family="IBM Plex Mono, Consolas, monospace" font-size="11" fill="#6F6E68">{footer_right}</text>',
        '</svg>',
        "",
    ])


def build_svg(project: Path | str | Room, tid: str) -> str:
    """Build the escaped SVG proof card for task `tid` in `project`."""
    return render_svg(build_card_data(project, tid))
