"""Human-readable output: report.md for a round and the short CLI summary."""
from __future__ import annotations

from typing import Any, Iterable

USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")


def _fmt_exit(value) -> str:
    return "-" if value is None else str(value)


def normalize_usage(raw: Any) -> dict[str, int | None] | None:
    """Normalize a usage dict to all five counters (missing/invalid -> None; None if all missing)."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, int | None] = {}
    has_any = False
    for key in USAGE_KEYS:
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
            has_any = True
        else:
            out[key] = None
    return out if has_any else None


def sum_usages(items: Iterable[Any]) -> dict[str, int | None] | None:
    """Sum normalized usage dicts per counter; a counter stays None unless at least one item provides it."""
    normalized = [u for u in (normalize_usage(item) for item in items) if u is not None]
    if not normalized:
        return None
    out: dict[str, int | None] = {}
    for key in USAGE_KEYS:
        vals = [u[key] for u in normalized if u[key] is not None]
        out[key] = sum(vals) if vals else None
    return out


def round_usage(run: dict | None) -> dict[str, int | None] | None:
    """Return the summed usage for a round, reading `run['usage']` or summing sub-blocks for older rounds."""
    if not isinstance(run, dict):
        return None
    direct = normalize_usage(run.get("usage"))
    if direct is not None:
        return direct
    parts: list[Any] = []
    agent_block = run.get("agent")
    if isinstance(agent_block, dict):
        attempts = agent_block.get("attempts")
        att_usages = [att.get("usage") for att in attempts if isinstance(att, dict) and att.get("usage") is not None] \
            if isinstance(attempts, list) else []
        if att_usages:
            parts.extend(att_usages)
        elif agent_block.get("usage") is not None:
            parts.append(agent_block.get("usage"))
    inner = run.get("inner_loop")
    if isinstance(inner, dict):
        it_usages = [
            it["agent"].get("usage")
            for it in (inner.get("iterations") or [])
            if isinstance(it, dict) and isinstance(it.get("agent"), dict) and it["agent"].get("usage") is not None
        ]
        if it_usages:
            parts.extend(it_usages)
        elif inner.get("usage") is not None:
            parts.append(inner.get("usage"))
    review_pass = run.get("review_pass")
    if isinstance(review_pass, dict) and review_pass.get("usage") is not None:
        parts.append(review_pass.get("usage"))
    return sum_usages(parts)


def usage_models(run: dict | None, default: str = "default") -> list[str]:
    """Collect distinct model names used in a round in order, falling back to `default`."""
    models: list[str] = []

    def add(raw: Any) -> None:
        if isinstance(raw, str):
            name = raw.strip()
            if name and name not in models:
                models.append(name)

    if isinstance(run, dict):
        ag = run.get("agent")
        if isinstance(ag, dict):
            attempts = ag.get("attempts")
            if isinstance(attempts, list) and attempts:
                for att in attempts:
                    if isinstance(att, dict):
                        m = att.get("model")
                        add(m if isinstance(m, str) and m.strip() else default)
            else:
                add(ag.get("model"))
        add(run.get("model"))
        rp = run.get("review_pass")
        if isinstance(rp, dict):
            add(rp.get("model"))
    return models or [default]


def format_tokens(value: Any) -> str:
    """Format a token count compactly (e.g. 282000 -> '282k', 6100000 -> '6.1M', None -> '-')."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return "-"
    n = int(value)
    if n >= 999_500:
        s = f"{n / 1_000_000:.1f}"
        return (s[:-2] if s.endswith(".0") else s) + "M"
    if n >= 10_000:
        return f"{round(n / 1_000)}k"
    if n >= 1_000:
        s = f"{n / 1_000:.1f}"
        return (s[:-2] if s.endswith(".0") else s) + "k"
    return str(n)


def format_usage(usage: Any, model: str | None = None) -> str:
    """Format usage counters as `in X | out Y | thinking Z | cache C (model)`, or `- (model)` when absent."""
    u = normalize_usage(usage)
    suffix = f" ({model})" if model else ""
    if u is None:
        return f"-{suffix}"
    core = (
        f"in {format_tokens(u['input_tokens'])} | out {format_tokens(u['output_tokens'])}"
        f" | thinking {format_tokens(u['thinking_tokens'])} | cache {format_tokens(u['cache_read_tokens'])}"
    )
    return f"{core}{suffix}"


CLASS_TAGS = {"environment": "FAIL env", "timeout": "FAIL timeout", "code": "FAIL code", "flaky": "ok flaky"}


def verify_tag(row: dict) -> str:
    """ok / FAIL / not run, with the failure class when The Foreman classified one."""
    code = row["room_exit_code"] if "room_exit_code" in row else row.get("agent_exit_code")
    if row.get("failure_class") in CLASS_TAGS:
        return CLASS_TAGS[row["failure_class"]]
    if code is None:
        return "not run"
    return "ok" if code == 0 and not row.get("timed_out") else "FAIL"


def report_md(tid: str, round_no: int, res: dict, run: dict) -> str:
    lines = [f"# {tid} - round {round_no}", "",
             f"- Run: {run['run_status']} | result {run['result_status']} | agent {run.get('agent_status') or '-'}",
             f"- Verdict hint: {run['verdict_hint']}",
             f"- Warnings: {', '.join(run['warnings']) or 'none'}", ""]
    data = res.get("data")
    if data:
        lines += ["## Summary (Gemini)", "", str(data.get("summary", "")).strip() or "-", ""]
        if data.get("blocked_reason"):
            lines += ["## Blocked reason", "", str(data["blocked_reason"]).strip(), ""]
        for title, key in (("Questions", "questions"), ("Open issues", "open_issues")):
            items = data.get(key) or []
            if items:
                lines += [f"## {title}", ""] + [f"- {x}" for x in items] + [""]
        if data.get("files_changed"):
            lines += ["## Files changed (claimed)", ""]
            lines += [f"- `{f.get('path')}`: {f.get('change')}" for f in data["files_changed"] if isinstance(f, dict)]
            lines.append("")
        if data.get("commands_run"):
            lines += ["## Commands run (claimed)", ""]
            lines += [f"- `{c.get('command')}`: {c.get('outcome')}" + (f" - {c['note']}" if c.get("note") else "")
                      for c in data["commands_run"] if isinstance(c, dict)]
            lines.append("")
    if res.get("status") != "VALID":
        lines += ["## Result problems", ""] + [f"- {p}" for p in res.get("problems", [])] + [""]
        if res.get("raw"):
            lines += ["## Raw agent answer", "", "```text", res["raw"][:20000], "```", ""]
    lines.append("_Gemini's statements are claims. The evidence is in run.json: activity, git and verify._")
    return "\n".join(lines) + "\n"


def summary(run: dict, round_dir: str) -> list[str]:
    git, checks, verify = run.get("git") or {}, run.get("checks") or {}, run.get("verify") or {}
    activity, agent = run.get("activity") or {}, run.get("agent") or {}
    model_label = ", ".join(usage_models(run, default="default"))
    lines = [
        f"{run['task_id']} round {run['round']}: {run['run_status']} / {run.get('agent_status') or '-'}"
        f" / verify {verify.get('status', '-')} -> {run['verdict_hint']}",
        f"duration {run.get('duration_s', '-')}s | agent exit {_fmt_exit(agent.get('exit_code'))}"
        f" | agy {agent.get('version') or '-'} | model {agent.get('model') or 'default'}"
        + (f" (fell back from {agent['model_fallback'].get('from')})" if agent.get("model_fallback") else "")
        + f" | conversation {str(agent.get('conversation_id') or '-')[:8]}",
        f"tokens: {format_usage(round_usage(run), model=model_label)}",
    ]
    risk = run.get("risk")
    if isinstance(risk, dict) and risk.get("level"):
        lines.append(f"risk: {risk['level']}" + (f" - {'; '.join(risk.get('reasons') or [])}"[:260] if risk.get("reasons") else ""))
    lines += [
        f"branch {git.get('branch')} | snapshot {git.get('snapshot')} {str(git.get('snapshot_sha') or '')[:7]}"
        f" | {len(git.get('files') or [])} files this round (+{git.get('insertions', 0)} -{git.get('deletions', 0)} task total)",
        f"checks: scope {', '.join(checks.get('scope_violations') or []) or 'ok'}"
        f" | protected {', '.join(checks.get('protected_paths_touched') or []) or 'none'}"
        f" | sensitive {', '.join(checks.get('sensitive_files') or []) or 'none'}",
    ]
    cmds = activity.get("commands") or []
    ok = sum(1 for c in cmds if c.get("state") == "DONE" and c.get("exit_code") == 0)
    lines.append(f"activity: {len(cmds)} commands ({ok} ok) | {len(activity.get('files_written') or [])} files written"
                 f" | refused by rule {sum(1 for r in activity.get('refused') or [] if r.get('kind') == 'rule')}")
    if activity.get("aborted_on"):
        a = activity["aborted_on"]
        lines.append(f"ABORTED on {a.get('tool')}: {a.get('target')}")
    for c in verify.get("commands") or []:
        lines.append(f"verify [{verify_tag(c)}] {c['command']} (agent {_fmt_exit(c.get('agent_exit_code'))},"
                     f" room {_fmt_exit(c.get('room_exit_code'))})")
        if c.get("failure_class") in ("environment", "timeout"):
            lines.append(f"  -> {c['failure_class']}, not the code: {c.get('failure_evidence')}")
    awaiting = verify.get("status") == "AWAITING_ROOM_RUN"
    if awaiting:
        lines.append(f"verify: not run by The Foreman yet - review the diff first, then run `verify {run['task_id']}`")
    lines.append(f"warnings: {', '.join(run.get('warnings') or []) or 'none'}"
                 f" | notices: {', '.join(run.get('notices') or []) or 'none'}")
    if run.get("claim_mismatches"):
        lines += [f"claim mismatch: {m}" for m in run["claim_mismatches"][:3]]
    data = run.get("result_summary") or ""
    if data:
        lines.append("gemini: " + " ".join(str(data).split())[:220])
    lines.append(f"open issues: {run.get('open_issues_count', 0)} | questions: {run.get('questions_count', 0)}")
    lines.append(f"details: {round_dir}" + (" | read review.md first" if run.get("review") else ""))
    if run.get("run_status") == "AUTH_REQUIRED":
        lines.append(f"next: open Antigravity (or run `agy`) and sign in, then dispatch {run['task_id']} again")
    elif run.get("verdict_hint") == "NEEDS_ANSWER":
        lines += [f"question: {' '.join(str(q).split())[:200]}" for q in (run.get("questions") or [])[:5]]
        lines.append(f"next: answer with `answer {run['task_id']} \"<text>\"`, then dispatch {run['task_id']} again")
    elif git.get("branch"):
        step = f", run `verify {run['task_id']}`" if awaiting else ""
        lines.append(f"next: review `git diff {run.get('base_branch', 'main')}...{git['branch']}`{step},"
                     " then accept / rework / reject")
    return lines[:30]
