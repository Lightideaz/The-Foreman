"""PR receipt: concise Markdown evidence summary for a task (no local absolute paths)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import config, gitops, render, review, store
from .errors import RoomError
from .state import Room


def _read_json_dict(path: Path) -> dict | None:
    try:
        data = store.read_json(path, default=None)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _latest_manual_verify(round_dir: Path) -> dict | None:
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
    rounded = round(total_s, 1)
    if rounded < 60:
        return f"{rounded:g}s"
    mins = int(rounded // 60)
    rem = round(rounded % 60, 1)
    return f"{mins}m {rem:g}s ({rounded:g}s)"


def _collect_models(runs: list[dict], meta: dict, room: Room) -> list[str]:
    models: list[str] = []

    def add(name: Any) -> None:
        label = str(name).strip() if name else "agy default"
        if label not in models:
            models.append(label)

    for run in runs:
        ag = run.get("agent")
        if not isinstance(ag, dict):
            continue
        attempts = ag.get("attempts")
        if isinstance(attempts, list) and attempts:
            for att in attempts:
                if isinstance(att, dict):
                    add(att.get("model"))
        else:
            fb = ag.get("model_fallback")
            if isinstance(fb, dict):
                add(fb.get("from"))
                add(fb.get("to"))
            if "model" in ag:
                add(ag.get("model"))
    if not models:
        add(meta.get("model") or room.config["agent"].get("model"))
    return models


def _collect_files(room: Room, task: dict, latest_run: dict | None) -> tuple[list[dict], int, int]:
    repo = room.repo
    status = task.get("status")
    accepted_commit = task.get("accepted_commit")
    base_sha = task.get("base_sha")
    branch = task.get("branch")
    snapshot_sha = ((latest_run or {}).get("git") or {}).get("snapshot_sha")

    diff_rows: list[dict] | None = None
    if repo.is_dir() and gitops.is_repo(repo):
        pairs: list[tuple[str, str]] = []
        if status == "ACCEPTED" and accepted_commit:
            try:
                gitops.rev(repo, f"{accepted_commit}^")
                pairs.append((f"{accepted_commit}^", accepted_commit))
            except gitops.GitError:
                pass
        if base_sha and branch and gitops.branch_exists(repo, branch):
            pairs.append((base_sha, branch))
        if base_sha and snapshot_sha:
            pairs.append((base_sha, snapshot_sha))
        merged_commit = task.get("merged_commit")
        if status == "MERGED_MANUALLY" and merged_commit:
            try:
                gitops.rev(repo, f"{merged_commit}^")
                pairs.append((f"{merged_commit}^", merged_commit))
            except gitops.GitError:
                pass
        for a, b in pairs:
            try:
                diff_rows = review.diff_files(repo, a, b)
                break
            except (gitops.GitError, OSError):
                continue

    if diff_rows is not None:
        files = [{
            "path": str(f.get("path") or "").replace("\\", "/"),
            "status": str(f.get("status") or "M"),
            "added": int(f.get("added") or 0),
            "removed": int(f.get("removed") or 0),
            "binary": bool(f.get("binary")),
        } for f in diff_rows if f.get("path")]
        total_add = sum(f["added"] for f in files)
        total_del = sum(f["removed"] for f in files)
        return files, total_add, total_del

    g = (latest_run or {}).get("git") or {}
    fallback_files = [{
        "path": str(f.get("path") or "").replace("\\", "/"),
        "status": str(f.get("status") or "M"),
        "added": None,
        "removed": None,
        "binary": False,
    } for f in (g.get("files") or []) if isinstance(f, dict) and f.get("path")]
    return fallback_files, int(g.get("insertions") or 0), int(g.get("deletions") or 0)


def _host_command_result(cmd_row: dict) -> str:
    if cmd_row.get("timed_out"):
        return "timed out"
    room_code = cmd_row.get("room_exit_code")
    if room_code is not None:
        fclass = cmd_row.get("failure_class")
        if fclass == "flaky":
            tag = "PASSED (flaky)"
        elif room_code == 0:
            tag = "PASSED"
        else:
            tag = "FAILED"
        return f"{tag} (exit {room_code})"
    agent_code = cmd_row.get("agent_exit_code")
    if agent_code is not None:
        return f"not run on host (agent exit {agent_code})"
    return "not run on host"


def build(room: Room, tid: str) -> str:
    """Build a Markdown PR receipt for task `tid` without any local absolute paths."""
    task = room.load_task(tid)
    try:
        meta, _ = room.task_meta(tid)
    except (RoomError, OSError, ValueError):
        meta = {}

    title = str(meta.get("title") or task.get("title") or tid).strip() or tid
    status = str(task.get("status") or "UNKNOWN")
    rounds_count = int(task.get("rounds") or 0)

    runs: list[dict] = []
    for round_no in range(1, rounds_count + 1):
        rec = _read_json_dict(room.round_dir(tid, round_no) / "run.json")
        if rec is not None:
            runs.append(rec)

    latest_run = runs[-1] if runs else None
    latest_manual = _latest_manual_verify(room.round_dir(tid, rounds_count)) if rounds_count > 0 else None

    models = _collect_models(runs, meta, room)
    total_usage = render.sum_usages(render.round_usage(run) for run in runs)

    total_duration = 0.0
    has_duration = False
    for run in runs:
        dur = run.get("duration_s")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            total_duration += float(dur)
            has_duration = True

    ag = (latest_run.get("agent") if latest_run else None) or {}
    sandbox = ag.get("sandbox")
    if sandbox is None:
        sandbox = room.config["agent"].get("sandbox", True)
    perm_model = ag.get("permission_model") or room.config["agent"].get("permission_model") or "sandbox"
    sandbox_text = f"{'enabled' if sandbox else 'disabled'} ({perm_model})"

    warnings: list[str] = []
    for src in ((latest_run or {}).get("warnings") or [], (latest_manual or {}).get("warnings") or []):
        for w in src:
            if w and w not in warnings:
                warnings.append(str(w))

    files, total_add, total_del = _collect_files(room, task, latest_run)

    run_verify = (latest_run.get("verify") if latest_run and isinstance(latest_run.get("verify"), dict) else None)
    if latest_manual is not None:
        verify_status = str(latest_manual.get("status") or "UNKNOWN")
        verify_source = "manual room run"
        verify_head = str(latest_manual.get("head") or "")
        verify_cmds = [c for c in (latest_manual.get("commands") or []) if isinstance(c, dict)]
    elif run_verify is not None:
        verify_status = str(run_verify.get("status") or "NOT_RUN")
        verify_source = run_verify.get("source")
        verify_head = str(run_verify.get("head") or ((latest_run or {}).get("git") or {}).get("snapshot_sha") or "")
        verify_cmds = [c for c in (run_verify.get("commands") or []) if isinstance(c, dict)]
    else:
        verify_status = "NOT_RUN"
        verify_source = None
        verify_head = ""
        raw_cmds = config.verify_commands(room.config, meta)
        verify_cmds = [{"command": c} for c in raw_cmds]

    if not verify_head:
        branch = task.get("branch")
        if branch and room.repo.is_dir() and gitops.is_repo(room.repo) and gitops.branch_exists(room.repo, branch):
            try:
                verify_head = gitops.rev(room.repo, branch)
            except gitops.GitError:
                verify_head = ""
    if not verify_head:
        verify_head = str(((latest_run or {}).get("git") or {}).get("snapshot_sha") or task.get("accepted_commit") or "")

    lines = [
        f"## {title} ({tid})",
        "",
        f"- **Task**: {tid} ({status})",
        f"- **Rounds**: {rounds_count}",
        f"- **Model(s)**: {', '.join(models)}",
        f"- **Tokens**: {render.format_usage(total_usage, model=', '.join(models))}",
        f"- **Duration**: {_fmt_duration(total_duration, has_duration)}",
        f"- **Sandbox**: {sandbox_text}",
        f"- **Warnings**: {', '.join(warnings) if warnings else 'none'}",
    ]
    if status == "ACCEPTED":
        accepted_commit = task.get("accepted_commit")
        lines.append(f"- **Squash commit**: `{accepted_commit}`" if accepted_commit
                     else "- **Squash commit**: none (no changes to merge)")
    elif status == "MERGED_MANUALLY":
        merged_commit = task.get("merged_commit")
        if merged_commit:
            lines.append(f"- **Merged commit**: `{merged_commit}`")

    lines += [
        "",
        "### Changes",
        "",
        f"- **Files**: {len(files)} file(s), +{total_add} -{total_del}",
    ]
    for f in files[:50]:
        if f.get("binary"):
            lines.append(f"- `{f['path']}` ({f['status']}, binary)")
        elif f.get("added") is not None:
            lines.append(f"- `{f['path']}` ({f['status']}, +{f['added']} -{f['removed']})")
        else:
            lines.append(f"- `{f['path']}` ({f['status']})")
    if len(files) > 50:
        lines.append(f"- ... and {len(files) - 50} more file(s)")

    owner_edits = [e for e in (task.get("owner_edits") or []) if isinstance(e, dict)]
    if owner_edits:
        lines += ["", "### Owner edits", ""]
        for edit in owner_edits:
            sha = str(edit.get("commit") or "").strip()
            files_str = ", ".join(
                f"`{str(p).replace(chr(92), '/')}`" for p in (edit.get("files") or []) if p
            ) or "no files"
            why = str(edit.get("why") or "").strip()
            lines.append(f"- `{sha}` ({files_str}): {why}")

    lines += [
        "",
        "### Verification",
        "",
        f"- **Host result**: {verify_status}" + (f" ({verify_source})" if verify_source else ""),
        f"- **Head commit**: `{verify_head}`" if verify_head else "- **Head commit**: none",
    ]
    if verify_cmds:
        for cmd in verify_cmds:
            lines.append(f"- `{cmd.get('command', '')}`: {_host_command_result(cmd)}")
    else:
        lines.append("- no verify commands")

    return "\n".join(lines) + "\n"
