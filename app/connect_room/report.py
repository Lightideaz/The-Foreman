"""`room report <task>`: a short fact sheet per round (at most 15 lines each), so a manager reads this
instead of run.json, verify records and logs. Read-only: it never takes the lock or changes state."""
from __future__ import annotations

import json
from pathlib import Path

from . import gitops, render, store
from .errors import UsageError
from .state import Room

MAX_ROUND_LINES = 15
FOREMAN_AUTHOR = "The Foreman"
CUT = 90


def _cut(text, limit: int = CUT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _short(sha) -> str:
    return str(sha)[:7] if sha else "-"


def _read(path: Path) -> dict | None:
    try:
        data = store.read_json(path, default=None)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _latest_manual(rdir: Path) -> tuple[int, dict] | None:
    found = []
    for p in rdir.glob("verify-manual-*.json"):
        suffix = p.stem.rsplit("-", 1)[-1]
        if suffix.isdigit():
            found.append((int(suffix), p))
    for k, p in sorted(found, reverse=True):
        rec = _read(p)
        if rec is not None:
            return k, rec
    return None


def _rows(commands) -> str:
    parts = []
    for row in commands or []:
        if not isinstance(row, dict):
            continue
        tag = render.verify_tag(row)
        cmd = " ".join(str(row.get("command") or "").split())
        name = cmd if len(cmd) <= 44 else "…" + cmd[-43:]  # the end tells commands apart
        evidence = row.get("failure_evidence")
        parts.append(f"{name} {tag}" + (f" ({_cut(evidence, 60)})" if evidence and tag != "ok" else ""))
    return "; ".join(parts) or "no commands"


def _verify_line(label: str, rec: dict | None) -> str | None:
    if not isinstance(rec, dict) or not rec.get("status"):
        return None
    rows = [r for r in rec.get("commands") or [] if isinstance(r, dict)]
    if rows and not any("room_exit_code" in r for r in rows):
        label += ", executor's own runs"
    return f"{label}: {rec['status']} - {_rows(rows)}"


def _round_end(run: dict) -> str | None:
    inner = run.get("inner_loop") or {}
    final = inner.get("final") if isinstance(inner, dict) else None
    g = run.get("git") or {}
    return ((final or {}).get("head") if isinstance(final, dict) else None) or g.get("snapshot_sha") \
        or g.get("head_after_agent")


def _lead_commits(repo: Path, start: str | None, end: str | None) -> str:
    """Commits made after the agent's work in this round, by anyone but The Foreman."""
    if not start or not end:
        return "unknown"
    try:
        out = gitops.run(repo, "log", "--format=%h%x09%an%x09%s", f"{start}..{end}").stdout
    except gitops.GitError:
        return "unknown (commits not found)"
    rows = [line.split("\t", 2) for line in out.splitlines() if line.strip()]
    lead = [r for r in rows if len(r) == 3 and r[1] != FOREMAN_AUTHOR]
    if not lead:
        return "none"
    shown = ", ".join(f"{r[0]} {_cut(r[2], 40)}" for r in lead[:3])
    return f"{len(lead)}: {shown}" + (" …" if len(lead) > 3 else "")


def _denied(run: dict) -> str:
    act = run.get("activity") or {}
    items = [f"{r.get('tool')} {_cut(r.get('target'), 50)} ({r.get('kind')})"
             for r in act.get("refused") or [] if isinstance(r, dict)]
    aborted = act.get("aborted_on")
    if isinstance(aborted, dict):
        items.append(f"ENDED ROUND: {aborted.get('tool')} {_cut(aborted.get('target'), 50)}")
    if not items:
        return "none"
    return f"{len(items)}: " + "; ".join(items[:2]) + (" …" if len(items) > 2 else "")


SEARCH_PROGRAMS = {"rg", "grep", "findstr", "select-string", "sls", "get-childitem", "gci", "ls", "dir", "cat",
                   "type", "get-content", "gc", "find", "tree", "head", "tail", "wc", "where", "where-object"}
SPILL_MARK = "output was truncated"


def stream_metrics(texts: list[str]) -> dict | None:
    """Efficiency facts from agy's step stream(s): turns, tool calls, duplicate reads, largest context,
    outputs that spilled to a file, and run_command calls that only searched or listed."""
    m = {"turns": 0, "tools": 0, "by_tool": {}, "dup_reads": 0, "max_context": 0, "spills": 0,
         "run_commands": 0, "search_commands": 0}
    seen_reads: set[str] = set()
    found = False
    for text in texts:
        for raw in text.splitlines():
            try:
                step = (json.loads(raw) or {}).get("step_update") or {}
            except (ValueError, AttributeError):
                continue
            if step.get("state") != "DONE":
                continue
            found = True
            kind = step.get("step_type")
            if kind == "agent_response":
                m["turns"] += 1
                tokens = (step.get("usage") or {}).get("input_tokens")
                if isinstance(tokens, int):
                    m["max_context"] = max(m["max_context"], tokens)
            elif kind == "tool":
                name = step.get("tool_name") or "?"
                m["tools"] += 1
                m["by_tool"][name] = m["by_tool"].get(name, 0) + 1
                info = step.get("tool_info") or {}
                params = info.get("parameters") or {}
                if SPILL_MARK in str(info.get("output") or ""):
                    m["spills"] += 1
                if name == "read_file":
                    path = str(params.get("Path") or params.get("AbsolutePath") or "").lower()
                    if path in seen_reads:
                        m["dup_reads"] += 1
                    seen_reads.add(path)
                elif name == "run_command":
                    m["run_commands"] += 1
                    words = str(params.get("CommandLine") or "").strip().split()
                    if words and words[0].lower() in SEARCH_PROGRAMS:
                        m["search_commands"] += 1
    return m if found else None


def _metrics_line(rdir: Path) -> str | None:
    streams = [rdir / "agy-stdout.jsonl", *sorted(rdir.glob("inner/*/agy-stdout.jsonl"))]
    texts = []
    for p in streams:
        try:
            texts.append(p.read_bytes().decode("utf-8", "replace"))
        except OSError:
            continue
    m = stream_metrics(texts)
    if not m:
        return None
    top = ", ".join(f"{k} {v}" for k, v in sorted(m["by_tool"].items(), key=lambda kv: -kv[1])[:4])
    return (f"agent turns {m['turns']} | tool calls {m['tools']} ({top}) | duplicate reads {m['dup_reads']} | "
            f"max context {render.format_tokens(m['max_context'])} | spills {m['spills']} | "
            f"run_command searches {m['search_commands']}/{m['run_commands']}")


def round_lines(room: Room, tid: str, n: int, next_start: str | None) -> list[str]:
    rdir = room.round_dir(tid, n)
    run = _read(rdir / "run.json")
    if run is None:
        return [f"round {n}: no run.json (running, or the round never started)"]
    agent = run.get("agent") or {}
    usage = render.normalize_usage(render.round_usage(run)) or {}
    minutes = f"{run['duration_s'] / 60:.1f} min" if isinstance(run.get("duration_s"), (int, float)) else "- min"
    model = ", ".join(render.usage_models(run, default="agy default"))
    lines = [
        f"round {n} | {model} ({agent.get('model_source') or '-'}) | {minutes} | tokens in "
        f"{render.format_tokens(usage.get('input_tokens'))} / out {render.format_tokens(usage.get('output_tokens'))}"
        f" / thinking {render.format_tokens(usage.get('thinking_tokens'))}",
        f"run {run.get('run_status')} | result {run.get('result_status')} | agent {run.get('agent_status') or '-'} | "
        f"verdict {run.get('verdict_hint')} | risk {(run.get('risk') or {}).get('level', '-')}",
    ]
    metrics = _metrics_line(rdir)
    if metrics:
        lines.append(metrics)
    g = run.get("git") or {}
    lines.append(f"snapshot {g.get('snapshot')} {_short(g.get('snapshot_sha'))} | files {len(g.get('files') or [])}"
                 f" | +{g.get('insertions', 0)}/-{g.get('deletions', 0)}")
    v = run.get("verify") or {}
    lines.append(_verify_line("verify (round)", v) or "verify (round): -")
    container = v.get("container")
    inner = run.get("inner_loop")
    if isinstance(inner, dict):
        fixes = sum(1 for it in inner.get("iterations") or [] if isinstance(it, dict) and it.get("agent"))
        lines.append(f"inner loop: {inner.get('stopped_because')} after {fixes} fix(es)"
                     + (f", container {container.get('status')}" if isinstance(container, dict) else ""))
    manual = _latest_manual(rdir)
    acceptance = v.get("acceptance")
    if manual:
        k, rec = manual
        lines.append(_verify_line(f"verify (manual {k}, {_short(rec.get('head'))})", rec) or f"verify (manual {k}): -")
        acceptance = rec.get("acceptance") or acceptance
    if isinstance(acceptance, dict):
        lines.append(_verify_line("acceptance", acceptance) or "acceptance: -")
    lines.append(f"lead commits after the agent: {_lead_commits(room.repo, _round_end(run), next_start)}")
    lines.append(f"denied actions: {_denied(run)}")
    lines.append("warnings: " + (", ".join(_cut(w, 60) for w in run.get("warnings") or []) or "none"))
    notices = run.get("notices") or []
    if notices:
        lines.append("notices: " + ", ".join(_cut(x, 50) for x in notices[:4]) + (" …" if len(notices) > 4 else ""))
    if run.get("result_summary"):
        lines.append("summary: " + _cut(run["result_summary"], 140))
    return lines[:MAX_ROUND_LINES]


def build(room: Room, tid: str, only_round: int | None = None) -> list[str]:
    task = room.load_task(tid)
    total = int(task.get("rounds") or 0)
    if only_round is not None and not 1 <= only_round <= total:
        raise UsageError(f"{tid} has {total} round(s); --round {only_round} does not exist")
    status = task.get("status")
    done = task.get("accepted_commit")
    head = [f"{tid} | {status}" + (f" ({_short(done)})" if done else "") + f" | {total} round(s) | "
            + _cut(task.get("title"), 70)]
    branch = task.get("branch")
    tip = None
    if branch and gitops.branch_exists(room.repo, branch):
        tip = gitops.rev(room.repo, branch)
    rounds = [only_round] if only_round else list(range(1, total + 1))
    out = head
    for n in rounds:
        nxt = None
        if n < total:
            nxt = ((_read(room.round_dir(tid, n + 1) / "run.json") or {}).get("git") or {}).get("head_before")
        out += round_lines(room, tid, n, nxt or (tip if n == total else None))
    return out
