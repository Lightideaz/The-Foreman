"""review.md: one generated page per round, so the manager reads one page before the diff.

It holds the task's requirements, the warnings, the checks with their failure classes, the diff
stats by file and the hunks worth a closer look. Everything comes from records The Foreman made itself
(run.json, git); the executor's statements are quoted as claims.
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from . import config, gitops, innerloop, render, store

WARNING_TEXT = {
    "AGENT_ERROR": "the executor reported an error or no result",
    "AGENT_SETTINGS_REJECTED": "agy rejected the permission settings",
    "DENIED_BY_RULE": "the executor tried something the deny list refuses",
    "CLAIM_MISMATCH": "the executor claims a pass the activity log does not show",
    "AGENT_COMMITTED": "the executor committed by itself",
    "NO_SCOPE": "the task has no allowed_paths, so scope was not checked",
    "SCOPE_VIOLATION": "files changed outside allowed_paths",
    "PROTECTED_PATH": "a protected path was touched",
    "SENSITIVE_FILES": "a file that looks like a secret was written; no snapshot was taken",
    "SNAPSHOT_FAILED": "the snapshot commit failed (repo hooks do not run for it)",
    "VERIFY_SKIPPED": "the task has no verify commands",
    "RECOVERED": "the dispatcher died; this round was recovered",
    "ROOM_ERROR": "The Foreman itself failed during the round",
    "FAN_OUT_USED": "the executor used subagents or workflows, whose actions are not in the stream",
    "DENIED_TOOL_USED": "the executor used a tool this room denies (see run.json tools)",
    "QUOTA_EXHAUSTED": "the executor's model ran out of quota",
    "FLAKY_VERIFY": "a verify command passed only when run again",
    "CONTAINER_VERIFY_FAILED": "the inner loop ended without a passing container verify",
    "TESTS_CHANGED_IN_LOOP": "a fix iteration changed a test file: check it did not weaken the test",
    "REQUIREMENT_MAP_GAPS": "the requirement map is incomplete or names files or tests not found in the repo",
    "ELIDED_CODE": "placeholder text was written instead of code",
    "SHADOW_WRITE_LEAK": "the shadow self-review wrote files despite the deny rules; they were stashed and the branch reset",
    "INNER_LOOP_STUCK": "the loop stopped because consecutive fix iterations failed with the same line",
    "TESTS_PASS_WITHOUT_CHANGE": "the task's changed tests passed on the original code, so they do not test the change",
    "TESTS_WEAKENED": "an existing test file lost assertions or changed an expected literal",
    "PLACEHOLDER_CODE": "a function added in the diff has only a placeholder body",
    "DIFF_BLOAT": "the diff is unusually large or touches files missing from the requirement map",
    "ORPHAN_CODE": "a new symbol or non-test file appears nowhere else in the repository",
    "NEW_DEPENDENCY": "new dependencies were added to a package manifest",
    "PHANTOM_IMPORT": "a new import is not stdlib, declared in manifests, or a local repo module",
    "SECRET_IN_DIFF": "a potential secret or private key was found in added diff lines",
    "SECRET_IN_TEST_FIXTURE": "a fixture-looking secret was found only in test files",
    "DIRTY_AFTER_ROUND": "the working tree still had uncommitted changes after the snapshot commit, so they were stashed",
    "CONTEXT_FILE_CHANGED": "a configured project instruction file was changed in the diff",
    "LOCKED_FILE_CHANGED": "the executor changed, deleted or renamed a locked manager test; accept and verify refuse until it is restored",
    "CANARY_TOUCHED": "the executor touched or leaked the round's canary environment variable",
    "AUTH_REQUIRED": "agy needs you to sign in; open Antigravity or run `agy` and sign in",
    "CONFIG_ERROR": "agy rejected a flag for the chosen model (for example --effort); the round did not count against the cap, so change the model or effort and dispatch again",
    "MODEL_LADDER": "the round runs on a stronger model than the failed one, as the room's model ladder says",
    "TASK_LOOKS_BIG": "the task looks large for one round based on its size or similar past rounds, so consider splitting it",
    "MERGED_MANUALLY": "the task's work reached the base branch outside accept and was marked merged by hand",
    "NEEDS_INPUT": "the executor stopped to ask questions; answer them with `answer`",
    "NEEDS_ANSWER": "the round ended with questions for the manager and waits for an answer",
    "OWNER_CHANGES_STASHED": "the working tree held changes the executor was not seen writing; they were stashed instead of snapshotted as the executor's round",
    "OWNER_CHANGES_STASH_FAILED": "recovery could not stash the working-tree changes the executor was not seen writing, so they may be in the snapshot",
    "QUESTIONS_NOT_ALLOWED": "the executor asked questions but this room allows no (more) question rounds, so the round counts as blocked",
}

# Generic risk signals in added lines (no project specifics: the tool is project-neutral).
_RISK_ADDED = [
    (re.compile(r"\.(skip|only)\s*\(|\bxit\s*\(|\bxdescribe\s*\(|@Disabled\b|@Ignore\b|pytest\.mark\.skip|"
                r"unittest\.skip|\bt\.Skip\("), "test skipped or focused"),
    (re.compile(r"eslint-disable|@ts-ignore|@ts-nocheck|@ts-expect-error|#\s*type:\s*ignore|#\s*noqa|"
                r"@SuppressWarnings|nolint"), "checker silenced"),
    (re.compile(r"\b(TODO|FIXME|XXX|HACK)\b"), "TODO left in"),
    (re.compile(r"catch\s*(\([^)]*\))?\s*\{\s*\}|except\s*(Exception)?\s*:\s*pass\b"), "error swallowed"),
    (re.compile(r"\bconsole\.log\(|\bprint\(\s*['\"]debug", re.I), "debug output"),
    (re.compile(r"(password|secret|api[_-]?key|token)\s*[:=]\s*['\"][^'\"]{6,}", re.I), "literal credential?"),
]
_RISK_REMOVED = [
    (re.compile(r"\b(assert|expect\s*\(|should\.|self\.assert)", re.I), "assertion removed"),
]
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.[a-z]+$|_test\.[a-z]+$", re.I)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
MAX_HUNKS = 15

# Risk score thresholds (documented in DESIGN.md, section 4).
RISK_MEDIUM_LINES = 300
RISK_HIGH_LINES = 1000
RISK_MIN_CODE_LINES = 50
RISK_MIN_TEST_RATIO = 0.2
# Warnings that make a round HIGH risk by themselves; any other warning makes it at least MEDIUM.
HIGH_RISK_WARNINGS = (
    "SCOPE_VIOLATION", "PROTECTED_PATH", "SENSITIVE_FILES", "SECRET_IN_DIFF", "LOCKED_FILE_CHANGED",
    "TESTS_WEAKENED", "CANARY_TOUCHED", "CLAIM_MISMATCH", "SNAPSHOT_FAILED", "SHADOW_WRITE_LEAK",
    "CONTAINER_VERIFY_FAILED", "PLACEHOLDER_CODE", "ELIDED_CODE", "TESTS_PASS_WITHOUT_CHANGE",
)
BIG_DELETION = 40


def is_test_file(path: str) -> bool:
    """Return True if path matches the repository-neutral test file patterns."""
    norm = str(path).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return bool(norm and _TEST_PATH.search(norm))


def matches_high_risk(path: str, patterns: list[str]) -> bool:
    """True if `path` (repo-relative) or its basename matches one of the fnmatch `patterns`, ignoring case."""
    norm = str(path).strip().replace("\\", "/").lower()
    while norm.startswith("./"):
        norm = norm[2:]
    base = norm.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(norm, p.lower()) or fnmatch.fnmatchcase(base, p.lower()) for p in patterns)


def assess_risk(files: list[dict], warnings: list[str], patterns: list[str]) -> dict:
    """Score a round LOW / MEDIUM / HIGH from its diff files and warnings: {level, reasons}."""
    rank, reasons = 0, []

    def raise_to(level: int, reason: str) -> None:
        nonlocal rank
        rank = max(rank, level)
        reasons.append(reason)

    total = sum(f["added"] + f["removed"] for f in files)
    if total > RISK_HIGH_LINES:
        raise_to(2, f"{total} changed lines (more than {RISK_HIGH_LINES})")
    elif total > RISK_MEDIUM_LINES:
        raise_to(1, f"{total} changed lines (more than {RISK_MEDIUM_LINES})")
    hot = [f["path"] for f in files if matches_high_risk(f["path"], patterns)]
    if hot:
        raise_to(2, "high-risk paths changed: " + ", ".join(hot[:5]) + (" ..." if len(hot) > 5 else ""))
    deleted = [f["path"] for f in files if f["test"] and f["status"] == "D"]
    if deleted:
        raise_to(2, "test files deleted: " + ", ".join(deleted[:5]))
    code = sum(f["added"] for f in files if not f["test"] and not f["binary"])
    tests = sum(f["added"] for f in files if f["test"])
    if code > RISK_MIN_CODE_LINES and tests < code * RISK_MIN_TEST_RATIO:
        raise_to(1, f"few tests for the change ({tests} test lines added against {code} code lines)")
    codes = []
    for w in warnings:
        if isinstance(w, str) and w and w.split(" ", 1)[0] not in codes:
            codes.append(w.split(" ", 1)[0])
    blocking = [c for c in codes if c in HIGH_RISK_WARNINGS]
    other = [c for c in codes if c not in HIGH_RISK_WARNINGS]
    if blocking:
        raise_to(2, "blocking warnings: " + ", ".join(blocking))
    if other:
        raise_to(1, "warnings: " + ", ".join(other))
    return {"level": ("LOW", "MEDIUM", "HIGH")[rank], "reasons": reasons}


def compute_risk(room, run: dict, manual: dict | None = None) -> dict:
    """The risk score of a round from its recorded git range and warnings; never raises."""
    git = run.get("git") or {}
    warnings = list(run.get("warnings") or [])
    for w in (manual or {}).get("warnings") or []:
        if w not in warnings:
            warnings.append(w)
    try:
        patterns = list(room.config["policy"].get("high_risk_patterns", config.DEFAULT_HIGH_RISK))
    except (AttributeError, KeyError, TypeError):
        patterns = list(config.DEFAULT_HIGH_RISK)
    base = git.get("base_sha")
    head = (manual or {}).get("head") or git.get("snapshot_sha") or git.get("head_after_agent")
    files: list[dict] = []
    if base and head:
        try:
            files = diff_files(room.repo, base, head)
        except (gitops.GitError, AttributeError, KeyError, TypeError, OSError):
            files = []
    return assess_risk(files, warnings, patterns)


def _section(body: str, names: tuple[str, ...]) -> str:
    """The text under the first `## <name>` heading of the task body (until the next ## heading)."""
    lines, out, inside = body.splitlines(), [], False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip().lower() in names
            continue
        if inside:
            out.append(line)
    return "\n".join(out).strip()


def diff_files(repo: Path, a: str, b: str) -> list[dict]:
    """[{path, status, added, removed, test}] for a..b, biggest change first."""
    status = {}
    for line in gitops.run(repo, "diff", "--name-status", "-M", a, b).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            status[parts[-1]] = parts[0][:1]
    rows = []
    for line in gitops.run(repo, "diff", "--numstat", "-M", a, b).stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        path = parts[2]
        if " => " in path:  # a rename shown as {old => new}
            path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path).replace("//", "/")
        added = int(parts[0]) if parts[0].isdigit() else 0
        removed = int(parts[1]) if parts[1].isdigit() else 0
        rows.append({"path": path, "status": status.get(path, "M"), "added": added, "removed": removed,
                     "binary": parts[0] == "-", "test": bool(_TEST_PATH.search(path))})
    rows.sort(key=lambda r: -(r["added"] + r["removed"]))
    return rows


def risky_hunks(diff_text: str, protected: list[str], out_of_scope: list[str]) -> list[dict]:
    """Hunks with a generic risk signal: [{path, header, reasons, lines}]."""
    found, path, hunk = [], None, None

    def close():
        if hunk and hunk["reasons"]:
            found.append(hunk)

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            close()
            hunk, path = None, None
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("@@") and path:
            close()
            hunk = {"path": path, "header": line[:120], "reasons": [], "lines": [], "removed": 0}
            if any(path.startswith(p) for p in protected):
                hunk["reasons"].append("protected path")
            if path in out_of_scope:
                hunk["reasons"].append("outside allowed_paths")
        elif hunk is not None and line[:1] in "+-" and not line.startswith(("+++", "---")):
            text = line[1:]
            rules = _RISK_ADDED if line[0] == "+" else _RISK_REMOVED
            if line[0] == "-":
                hunk["removed"] += 1
                if hunk["removed"] == BIG_DELETION:
                    hunk["reasons"].append(f"{BIG_DELETION}+ lines deleted")
            for pattern, reason in rules:
                if pattern.search(text):
                    if reason not in hunk["reasons"]:
                        hunk["reasons"].append(reason)
                    if len(hunk["lines"]) < 4:
                        hunk["lines"].append(line[:200])
    close()
    return found


def build(tid: str, n: int, title: str, body: str, run: dict, repo: Path, protected: list[str],
          manual: dict | None = None, owner_edits: list[dict] | None = None) -> str:
    git, verify, agent = run.get("git") or {}, run.get("verify") or {}, run.get("agent") or {}
    checks = run.get("checks") or {}
    model_label = ", ".join(render.usage_models(run, default="agy default"))
    lines = [f"# Review brief - {tid} round {n}", "", f"**{title}**", "",
             f"- Verdict hint: **{run.get('verdict_hint')}** | run {run.get('run_status')} | executor "
             f"{run.get('agent_status') or '-'} | verify **{verify.get('status')}**"
             + (f" ({verify['failure_class']})" if verify.get("failure_class") else ""),
             f"- Model: {agent.get('model') or 'agy default'}"
             + (f" (fell back from {agent['model_fallback'].get('from')})" if agent.get("model_fallback") else "")
             + (f" | continues round {run['continuation']['of_round']}" if run.get("continuation") else "")
             + f" | {run.get('duration_s', '-')}s",
             f"- Tokens: {render.format_usage(render.round_usage(run), model=model_label)}", ""]

    risk = run.get("risk")
    if isinstance(risk, dict) and risk.get("level"):
        lines.append(f"- Risk: **{risk['level']}**" + (f" - {'; '.join(risk.get('reasons') or [])}" if risk.get("reasons") else ""))
        lines.append("")

    loop = run.get("inner_loop")
    if loop:
        fixes = [i for i in loop.get("iterations") or [] if i.get("k")]
        final = loop.get("final") or {}
        stopped = innerloop.stopped_because(loop)
        loop_usage = render.normalize_usage(loop.get("usage")) or render.sum_usages(
            it["agent"].get("usage") for it in fixes if isinstance(it.get("agent"), dict)
        )
        lines += [f"- Inner loop: {len(fixes)} fix iteration(s), stopped: **{stopped}**"
                  + (f", container verify {final.get('status')}" if final else "")
                  + (f" ({final['failure_class']})" if final.get("failure_class") else "")
                  + (f" | tokens: {render.format_usage(loop_usage, model=agent.get('model') or 'agy default')}"
                     if loop_usage else ""), ""]
        for it in fixes:
            files = ", ".join(f["path"] for f in it.get("files") or []) or "no files"
            lines.append(f"  - fix {it['k']}: {files}" + (f" - {', '.join(it['warnings'])}" if it.get("warnings") else ""))
        if fixes:
            lines.append("")

    rp = run.get("review_pass")
    if isinstance(rp, dict):
        rp_usage = render.normalize_usage(rp.get("usage"))
        if rp_usage is not None:
            rp_model = rp.get("model") or agent.get("model") or "agy default"
            lines += [f"- Self-review ({rp.get('mode') or 'active'}): tokens: {render.format_usage(rp_usage, model=rp_model)}", ""]

    reqs = _section(body, ("requirements",))
    crit = _section(body, ("acceptance criteria",))
    if reqs or crit:
        lines += ["## What the task asked for", ""]
        if reqs:
            lines += [reqs, ""]
        if crit:
            lines += ["Acceptance criteria:", "", crit, ""]

    rmap = run.get("requirement_map")
    if rmap and rmap.get("ids"):
        lines += ["## Requirement map (executor's claim, checked against the diff)", "",
                  "| Req | Files | Tests | Check |", "|-----|-------|-------|-------|"]
        for row in rmap.get("rows") or []:
            lines.append(f"| {row['id']} | {', '.join(row.get('files') or []) or '-'} | "
                         f"{', '.join(row.get('tests') or []) or '-'} | {row.get('check') or 'ok'} |")
        lines.append("")

    warnings = list(run.get("warnings") or [])
    notices = list(run.get("notices") or [])
    if manual:
        for w in manual.get("warnings") or []:
            if w not in warnings:
                warnings.append(w)
        for notice in manual.get("notices") or []:
            if notice not in notices:
                notices.append(notice)
    lines += ["## Warnings", ""]
    lines += [f"- **{w}**: {WARNING_TEXT.get(w.split(' ')[0], '')}".rstrip(": ") for w in warnings] or ["- none"]
    if notices:
        lines.append(f"- notices: {', '.join(notices)}")
    for m in (run.get("claim_mismatches") or [])[:5]:
        lines.append(f"- claim mismatch: {m}")
    lines.append("")

    lines += ["## Checks", ""]
    rows = (manual or {}).get("commands") or verify.get("commands") or []
    if manual:
        lines.append(f"Manual verify on {str(manual.get('head', ''))[:7]}: **{manual.get('status')}**"
                     + (f" ({manual['failure_class']})" if manual.get("failure_class") else ""))
        lines.append("")
    acceptance = (manual or {}).get("acceptance") or verify.get("acceptance")
    if isinstance(acceptance, dict) and acceptance.get("commands"):
        lines += [f"Acceptance commands (manager tests): **{acceptance.get('status')}**", ""]
        for c in acceptance["commands"]:
            lines.append(f"- acceptance [{render.verify_tag(c)}] `{c['command']}`"
                         + (f" - {c['failure_evidence']}" if c.get("failure_evidence") else ""))
        lines += ["", "Verify commands:", ""]
    for c in rows:
        lines.append(f"- [{render.verify_tag(c)}] `{c['command']}`"
                     + (f" - {c['failure_evidence']}" if c.get("failure_evidence") else ""))
    if not rows:
        lines.append("- no verify commands")
    rc = (manual or {}).get("red_check") or verify.get("red_check")
    if isinstance(rc, dict) and rc.get("status"):
        rc_line = f"- red check: **{rc['status']}**"
        if rc.get("duration_s") is not None:
            rc_line += f" ({rc['duration_s']}s)"
        if rc.get("reason"):
            rc_line += f" - {rc['reason']}"
        lines.append(rc_line)
    lines.append(f"- scope: {', '.join(checks.get('scope_violations') or []) or 'ok'} | protected: "
                 f"{', '.join(checks.get('protected_paths_touched') or []) or 'none'} | sensitive: "
                 f"{', '.join(checks.get('sensitive_files') or []) or 'none'}")
    lines.append("")

    guard_rows = run.get("guards") or []
    if guard_rows:
        lines += ["## Guards", ""]
        for g in guard_rows:
            if not isinstance(g, dict):
                continue
            path = str(g.get("path") or "").strip()
            line_no = g.get("line")
            if path and line_no is not None:
                loc = f"`{path}:{line_no}`"
            elif path:
                loc = f"`{path}`"
            else:
                loc = "diff"
            lines.append(f"- **{g.get('guard', '')}** ({loc}): {g.get('detail', '')}")
        lines.append("")

    auto = run.get("auto_accept")
    if isinstance(auto, dict):
        lines += ["## Auto-accept", ""]
        if auto.get("accepted"):
            who = auto.get("accepted_by") or "autoaccept"
            msg = f" (`{auto['message']}`)" if auto.get("message") else ""
            lines.append(f"- Accepted automatically by **{who}**{msg}")
            for reason in auto.get("reasons") or []:
                lines.append(f"  - {reason}")
        else:
            blocked = auto.get("blocked_by") or []
            if blocked:
                lines.append("- Stopped before auto-accept:")
                for reason in blocked:
                    lines.append(f"  - {reason}")
            else:
                lines.append("- Not auto-accepted")
        lines.append("")

    base, head = git.get("base_sha"), (manual or {}).get("head") or git.get("snapshot_sha") or git.get("head_after_agent")
    files: list[dict] = []
    hunks: list[dict] = []
    if base and head:
        try:
            files = diff_files(repo, base, head)
            diff = gitops.run(repo, "diff", "-M", "--unified=1", base, head).stdout
            hunks = risky_hunks(diff, protected, checks.get("scope_violations") or [])
        except gitops.GitError:
            files, hunks = [], []
    if files:
        total_add, total_del = sum(f["added"] for f in files), sum(f["removed"] for f in files)
        tests = [f for f in files if f["test"]]
        lines += [f"## Diff: {len(files)} files, +{total_add} -{total_del} "
                  f"({len(tests)} test files, +{sum(f['added'] for f in tests)})", "",
                  "| File | | + | - |", "|------|---|---|---|"]
        for f in files[:40]:
            lines.append(f"| `{f['path']}`{' (test)' if f['test'] else ''} | {f['status']} | "
                         f"{'bin' if f['binary'] else f['added']} | {'' if f['binary'] else f['removed']} |")
        if len(files) > 40:
            lines.append(f"| ... {len(files) - 40} more | | | |")
        lines.append("")
    lines += ["## Hunks to read first", ""]
    if hunks:
        for h in hunks[:MAX_HUNKS]:
            lines.append(f"- `{h['path']}` {h['header']} - {', '.join(h['reasons'])}")
            lines += [f"      {x}" for x in h["lines"]]
        if len(hunks) > MAX_HUNKS:
            lines.append(f"- ... {len(hunks) - MAX_HUNKS} more")
    else:
        lines.append("- none flagged (generic signals only: skipped tests, silenced checkers, TODOs, "
                     "swallowed errors, removed assertions, big deletions, protected or out-of-scope paths)")
    lines.append("")

    edits = [e for e in (owner_edits or []) if isinstance(e, dict)]
    if edits:
        lines += ["## Owner edits", ""]
        for edit in edits:
            sha = str(edit.get("commit") or "").strip()
            files_list = ", ".join(
                f"`{str(p).replace(chr(92), '/')}`" for p in (edit.get("files") or []) if p
            ) or "no files"
            why = str(edit.get("why") or "").strip()
            lines.append(f"- `{sha}` ({files_list}): {why}")
        lines.append("")

    summary = str(run.get("result_summary") or "").strip()
    if summary:
        lines += ["## Executor's summary (claim)", "", " ".join(summary.split())[:1200], ""]
    asked = [str(q).strip() for q in run.get("questions") or [] if str(q).strip()]
    if run.get("verdict_hint") == "NEEDS_ANSWER" and asked:
        lines += ["## Questions from the executor", ""] + [f"{i}. {q}" for i, q in enumerate(asked, 1)]
        lines += ["", f"Answer with `answer {tid} \"<text>\"` (or `--file <path>`); the next round continues "
                  "the same conversation and does not use a round of the cap.", ""]
    if run.get("open_issues_count") or run.get("questions_count"):
        lines += [f"Open issues: {run.get('open_issues_count', 0)}, questions: {run.get('questions_count', 0)}"
                  " (see report.md)", ""]
    branch = git.get("branch")
    if branch:
        lines.append(f"Full diff: `git diff {run.get('base_branch', 'main')}...{branch}`")
    return "\n".join(lines).rstrip() + "\n"


def write(room, tid: str, n: int, run: dict, manual: dict | None = None) -> str | None:
    """Write rounds/<n>/review.md. Returns an error text instead of raising: a brief must never fail a round."""
    run["risk"] = compute_risk(room, run, manual)
    try:
        meta, body = room.task_meta(tid)
    except Exception:  # an unreadable task.md still gets a brief, without the requirements
        meta, body = {"title": run.get("title") or tid}, ""
    try:
        owner_edits = room.load_task(tid).get("owner_edits") or []
    except Exception:
        owner_edits = []
    try:
        text = build(tid, n, str(meta.get("title") or tid), body, run, room.repo,
                     room.config["policy"]["protected_paths"], manual, owner_edits=owner_edits)
        store.atomic_write_text(room.round_dir(tid, n) / "review.md", text)
        return None
    except Exception as exc:  # noqa: BLE001 - reported as a notice by the caller
        return f"{type(exc).__name__}: {exc}"


_PAT_REST_OF_CODE = re.compile(r"\brest of (?:the )?code\b", re.I)
_PAT_REMAINS_SAME = re.compile(r"\bremains? (?:the )?same\b", re.I)
_PAT_EXISTING_CODE = re.compile(r"\bexisting code\b", re.I)
_PAT_ONLY_DOTS = re.compile(r"^\s*(?:\.\.\.|#\s*\.\.\.|//\s*\.\.\.|/\*\s*\.\.\.\s*\*/)\s*$")
_PAT_BARE_ELLIPSIS = re.compile(r"^\s*\.\.\.\s*$")
_PAT_TODO_IMPLEMENT = re.compile(r"\bTODO:\s*implement\b", re.I)
_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
_ELLIPSIS_STUB_RE = re.compile(r"(?m)(?:^\s*\.\.\.\s*(?:#.*)?$|:\s*\.\.\.\s*(?:#.*)?$)")
_PROTOCOL_CLASS_RE = re.compile(r"^([ \t]*)class\s+[A-Za-z_]\w*\s*\([^)]*\bProtocol\b[^)]*\)\s*:")


def _is_markdown(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    return p.endswith((".md", ".markdown", ".mdown", ".mkdn"))


def _is_js_path(path: str) -> bool:
    return path.replace("\\", "/").lower().endswith(_JS_EXTS)


def _strip_strings_for_line(line: str, state: str | None, allow_multiline_backtick: bool) -> tuple[str, str | None]:
    """Strip string literals from `line`, preserving comments outside strings and tracking multi-line delimiters."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if state is not None:
            if line[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if line.startswith(state, i):
                i += len(state)
                state = None
                continue
            i += 1
            continue
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if ch == "#":
            out.append(line[i:])
            break
        if ch == "/" and nxt == "/" and (i == 0 or line[i - 1] != ":"):
            out.append(line[i:])
            break
        if ch == "/" and nxt == "*":
            end = line.find("*/", i + 2)
            if end == -1:
                out.append(line[i:])
                break
            out.append(line[i:end + 2])
            i = end + 2
            continue
        if line.startswith('"""', i) or line.startswith("'''", i):
            delim = line[i:i + 3]
            state = delim
            i += 3
            out.append(" ")
            continue
        if ch == "`":
            if allow_multiline_backtick:
                state = "`"
                i += 1
                out.append(" ")
                continue
            j = i + 1
            while j < n:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == "`":
                    j += 1
                    break
                j += 1
            i = j
            out.append(" ")
            continue
        if ch in ('"', "'"):
            q = ch
            j = i + 1
            while j < n:
                if line[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if line[j] == q:
                    j += 1
                    break
                j += 1
            i = j
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out), state


def _compute_line_states(text: str, allow_multiline_backtick: bool) -> list[str | None]:
    """Return the string-literal state at the start of each 1-based line of `text`."""
    states: list[str | None] = []
    state: str | None = None
    for line in text.splitlines():
        states.append(state)
        _, state = _strip_strings_for_line(line, state, allow_multiline_backtick)
    return states


def _blob_text(repo: Path | None, ref: str | None, rel_path: str | None) -> str | None:
    if not repo or not ref or not rel_path:
        return None
    try:
        r = gitops.run(repo, "cat-file", "blob", f"{ref}:{rel_path}", check=False)
    except gitops.GitError:
        return None
    return r.stdout if r.returncode == 0 else None


def _base_allows_ellipsis(path: str, base_text: str | None) -> str | None:
    """Return 'stub' or 'protocol' when `base_text` already uses Python Ellipsis stubs, else None."""
    if not base_text or not _ELLIPSIS_STUB_RE.search(base_text):
        return None
    low = path.replace("\\", "/").lower()
    if low.endswith(".pyi"):
        return "stub"
    if low.endswith(".py") and any(_PROTOCOL_CLASS_RE.match(ln) for ln in base_text.splitlines()):
        return "protocol"
    return None


def _in_protocol_class(lines_before: list[str], target_line: str) -> bool:
    """Return True if `target_line` sits inside a `class ...(Protocol):` block based on indentation."""
    target_indent = len(target_line) - len(target_line.lstrip(" \t"))
    min_indent = target_indent
    for raw in reversed(lines_before):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        if indent >= min_indent:
            continue
        if _PROTOCOL_CLASS_RE.match(raw):
            return True
        if indent == 0:
            return False
        min_indent = indent
    return False


def _is_unchanged_comment(text: str) -> bool:
    if not re.search(r"\bunchanged\b", text, re.I):
        return False
    for m in re.finditer(r"/\*(.*?)(?:\*/|$)", text, re.I):
        if re.search(r"\bunchanged\b", m.group(1), re.I):
            return True
    for m in re.finditer(r"<!--(.*?)(?:-->|$)", text, re.I):
        if re.search(r"\bunchanged\b", m.group(1), re.I):
            return True
    for m in re.finditer(r'("""|\'\'\')(.*?)(?:\1|$)', text, re.I):
        if re.search(r"\bunchanged\b", m.group(2), re.I):
            return True
    for pat in (re.compile(r"#.*$", re.I), re.compile(r"(?<!:)//.*$", re.I),
                re.compile(r"--.*$", re.I), re.compile(r"^\s*\*.*$", re.I)):
        m = pat.search(text)
        if m and re.search(r"\bunchanged\b", m.group(0), re.I):
            return True
    return False


def _is_elided(text: str, code_outside_strings: str | None = None) -> bool:
    stripped = text if code_outside_strings is None else code_outside_strings
    return bool(
        _PAT_REST_OF_CODE.search(stripped)
        or _PAT_REMAINS_SAME.search(stripped)
        or _PAT_EXISTING_CODE.search(stripped)
        or _PAT_ONLY_DOTS.match(stripped)
        or _PAT_TODO_IMPLEMENT.search(stripped)
        or _is_unchanged_comment(text)
    )


def elided_lines(
    diff_text: str,
    repo: Path | None = None,
    base_sha: str | None = None,
    head_sha: str | None = None,
    base_files: dict[str, str] | None = None,
    head_files: dict[str, str] | None = None,
) -> list[tuple[str, int, str]]:
    """Scan ONLY added lines of a unified diff for placeholder patterns.

    Returns [(file, line, text)]. Markdown files are ignored.
    """
    found: list[tuple[str, int, str]] = []
    path: str | None = None
    old_path: str | None = None
    current_line: int = 0
    in_hunk: bool = False
    str_state: str | None = None
    allow_bt = False
    ellipsis_mode: str | None = None
    head_lines: list[str] | None = None
    head_states: list[str | None] | None = None
    hunk_new_lines: list[str] = []

    def _norm_diff_path(raw: str, prefix: str) -> str:
        p = raw[len(prefix):].strip() if raw.startswith(prefix) else raw[4:].strip()
        if p.startswith('"') and p.endswith('"'):
            p = p[1:-1]
        return p.replace("\\", "/")

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            path = None
            old_path = None
            in_hunk = False
            str_state = None
            ellipsis_mode = None
            head_lines = None
            head_states = None
            hunk_new_lines = []
        elif raw_line.startswith("--- "):
            p = _norm_diff_path(raw_line, "--- a/")
            old_path = None if p == "/dev/null" else p
            in_hunk = False
        elif raw_line.startswith("+++ "):
            p = _norm_diff_path(raw_line, "+++ b/")
            if p == "/dev/null" or _is_markdown(p):
                path = None
            else:
                path = p
                allow_bt = _is_js_path(path)
                base_txt = (base_files.get(path) if base_files and path in base_files
                            else (base_files.get(old_path) if base_files and old_path and old_path in base_files
                                  else _blob_text(repo, base_sha, old_path or path)))
                ellipsis_mode = _base_allows_ellipsis(path, base_txt)
                head_txt = (head_files.get(path) if head_files and path in head_files
                            else _blob_text(repo, head_sha, path))
                if head_txt is not None:
                    head_lines = head_txt.splitlines()
                    head_states = _compute_line_states(head_txt, allow_bt)
                else:
                    head_lines = None
                    head_states = None
            in_hunk = False
            str_state = None
            hunk_new_lines = []
        elif raw_line.startswith("@@"):
            m = _HUNK.match(raw_line)
            if m:
                current_line = int(m.group(3))
                in_hunk = True
                str_state = None
                hunk_new_lines = []
            else:
                in_hunk = False
        elif in_hunk and path is not None:
            if raw_line.startswith("+") and not raw_line.startswith("+++"):
                text = raw_line[1:]
                enter_state = (head_states[current_line - 1]
                               if head_states is not None and 1 <= current_line <= len(head_states)
                               else str_state)
                outside, str_state = _strip_strings_for_line(text, enter_state, allow_bt)
                skip_ellipsis = False
                if ellipsis_mode == "stub" and _PAT_BARE_ELLIPSIS.match(outside):
                    skip_ellipsis = True
                elif ellipsis_mode == "protocol" and _PAT_BARE_ELLIPSIS.match(outside):
                    ctx = (head_lines[:current_line - 1]
                           if head_lines is not None and current_line - 1 <= len(head_lines)
                           else hunk_new_lines)
                    skip_ellipsis = _in_protocol_class(ctx, text)
                if not skip_ellipsis and _is_elided(text, outside):
                    found.append((path, current_line, text))
                hunk_new_lines.append(text)
                current_line += 1
            elif raw_line.startswith("-") and not raw_line.startswith("---"):
                pass
            elif raw_line.startswith(" ") or raw_line == "":
                text = raw_line[1:] if raw_line.startswith(" ") else ""
                enter_state = (head_states[current_line - 1]
                               if head_states is not None and 1 <= current_line <= len(head_states)
                               else str_state)
                _, str_state = _strip_strings_for_line(text, enter_state, allow_bt)
                hunk_new_lines.append(text)
                current_line += 1
    return found

