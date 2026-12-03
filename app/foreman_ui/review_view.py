"""Round review view: git diff parsing (capped at 400 KB) and review packet assembly."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from connect_room import config as room_config, gitops, lifecycle, proc, store
from connect_room.errors import RoomError, UsageError
from connect_room.state import Room, resolve_room_dir

MAX_DIFF_BYTES = 400 * 1024

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_BINARY_RE = re.compile(r"^Binary files (.+?) and (.+?) differ$")
_GIT_BASE = ["-c", "core.quotepath=false"]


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


def _resolve_task(room: Room, task: str | dict) -> dict:
    if isinstance(task, dict):
        return task
    if isinstance(task, str):
        return room.load_task(task)
    raise TypeError(f"unsupported task reference: {type(task).__name__}")


def _unquote_git_path(raw: str) -> str:
    """Decode C-style quoted git path if wrapped in double quotes."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in escapes:
                    out.append(escapes[nxt])
                    i += 2
                    continue
                if i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1:i + 4]):
                    out.append(int(inner[i + 1:i + 4], 8))
                    i += 4
                    continue
            out.extend(ch.encode("utf-8"))
            i += 1
        return out.decode("utf-8", "replace")
    return s


def _strip_ab_prefix(raw: str, prefix: str) -> str:
    p = _unquote_git_path(raw)
    if p == "/dev/null":
        return p
    if p.startswith(prefix):
        return p[len(prefix):]
    return p


def _split_diff_git_header(line: str) -> tuple[str | None, str | None]:
    """Extract (old_path, new_path) from a `diff --git a/... b/...` header."""
    rest = line[len("diff --git "):]
    if not rest:
        return None, None
    # Quoted form: "a/..." "b/..."
    if rest.startswith('"'):
        m = re.match(r'^("(?:[^"\\]|\\.)*")\s+("(?:[^"\\]|\\.)*")$', rest)
        if m:
            return _strip_ab_prefix(m.group(1), "a/"), _strip_ab_prefix(m.group(2), "b/")
    # Unquoted form: find `" b/"` where both sides match (common case, handles spaces in paths)
    if rest.startswith("a/"):
        pos = 2
        while True:
            idx = rest.find(" b/", pos)
            if idx < 0:
                break
            left = rest[2:idx]
            right = rest[idx + 3:]
            if left == right:
                return left, right
            pos = idx + 3
        idx = rest.find(" b/", 2)
        if idx >= 0:
            return rest[2:idx], rest[idx + 3:]
    return None, None


def _json_bytes(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def parse_name_status_z(raw: str) -> dict[str, dict[str, str | None]]:
    """Parse `git diff --name-status -z -M` output keyed by current path."""
    parts = raw.split("\0")
    out: dict[str, dict[str, str | None]] = {}
    i = 0
    while i < len(parts):
        code = parts[i]
        if not code:
            i += 1
            continue
        letter = code[0]
        if letter in ("R", "C") and i + 2 < len(parts):
            old_path, new_path = parts[i + 1], parts[i + 2]
            out[new_path] = {"status": letter, "old_path": old_path, "path": new_path}
            i += 3
        elif i + 1 < len(parts):
            path = parts[i + 1]
            out[path] = {"status": letter, "old_path": None, "path": path}
            i += 2
        else:
            break
    return out


def parse_numstat_z(raw: str) -> dict[str, dict[str, Any]]:
    """Parse `git diff --numstat -z -M` output keyed by current path."""
    parts = raw.split("\0")
    out: dict[str, dict[str, Any]] = {}
    i = 0
    while i < len(parts):
        entry = parts[i]
        if not entry:
            i += 1
            continue
        cols = entry.split("\t", 2)
        if len(cols) < 3:
            i += 1
            continue
        add_s, rem_s, rest = cols
        if rest == "" and i + 2 < len(parts):
            old_path, new_path = parts[i + 1], parts[i + 2]
            i += 3
        else:
            old_path, new_path = None, rest
            i += 1
        binary = add_s == "-" or rem_s == "-"
        out[new_path] = {
            "path": new_path,
            "old_path": old_path,
            "binary": binary,
            "added": int(add_s) if add_s.isdigit() else 0,
            "removed": int(rem_s) if rem_s.isdigit() else 0,
        }
    return out


class _DiffAccumulator:
    """Incremental unified-diff parser enforcing a strict serialized byte cap."""

    def __init__(
        self,
        max_bytes: int = MAX_DIFF_BYTES,
        name_status: dict[str, dict[str, str | None]] | None = None,
        numstat: dict[str, dict[str, Any]] | None = None,
        base: str | None = None,
        branch: str | None = None,
    ) -> None:
        self.max_bytes = max(256, int(max_bytes))
        self.name_status = name_status or {}
        self.numstat = numstat or {}
        self.base = base
        self.branch = branch
        self.files: list[dict[str, Any]] = []
        self.truncated = False
        # Reserve overhead for outer JSON envelope + truncation flag + totals
        self.used_bytes = _json_bytes({
            "files": [],
            "truncated": True,
            "base": base,
            "branch": branch,
            "total_added": 1000000,
            "total_removed": 1000000,
        }) + 16
        self._cur: dict[str, Any] | None = None
        self._cur_committed = False
        self._hunk: dict[str, Any] | None = None
        self._hunk_committed = False
        self._in_hunk = False

    def _flush_hunk(self) -> None:
        self._hunk = None
        self._hunk_committed = False
        self._in_hunk = False

    def _ensure_file_committed(self) -> bool:
        if self._cur is None:
            return False
        if self._cur_committed:
            return True
        if self.truncated:
            return False
        f = self._cur
        # Reconcile metadata from name_status and numstat if available
        path = f["path"] or ""
        ns = self.name_status.get(path)
        if ns:
            f["status"] = ns["status"] or f["status"]
            if ns.get("old_path") and not f.get("old_path"):
                f["old_path"] = ns["old_path"]
        nst = self.numstat.get(path)
        if nst:
            f["binary"] = bool(f["binary"] or nst["binary"])
            f["added"] = nst["added"]
            f["removed"] = nst["removed"]
            if nst.get("old_path") and not f.get("old_path"):
                f["old_path"] = nst["old_path"]

        cost = _json_bytes(f) + 2
        if self.used_bytes + cost > self.max_bytes:
            self.truncated = True
            return False
        self.used_bytes += cost
        self.files.append(f)
        self._cur_committed = True
        return True

    def _flush_file(self) -> None:
        self._flush_hunk()
        if self._cur is not None and not self._cur_committed and not self.truncated:
            self._ensure_file_committed()
        self._cur = None
        self._cur_committed = False

    def _ensure_hunk_committed(self) -> bool:
        if self._hunk is None:
            return False
        if self._hunk_committed:
            return True
        if not self._ensure_file_committed() or self.truncated:
            return False
        cost = _json_bytes(self._hunk) + 2
        if self.used_bytes + cost > self.max_bytes:
            self.truncated = True
            return False
        self.used_bytes += cost
        self._cur["hunks"].append(self._hunk)
        self._hunk_committed = True
        return True

    def feed(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r\n")
        if line.startswith("diff --git "):
            self._flush_file()
            if self.truncated:
                return
            old_p, new_p = _split_diff_git_header(line)
            self._cur = {
                "path": new_p or old_p or "",
                "old_path": None,
                "status": "M",
                "binary": False,
                "added": 0,
                "removed": 0,
                "hunks": [],
            }
            self._cur_committed = False
            return

        if self._cur is None:
            return

        if not self._in_hunk:
            if line.startswith("new file mode "):
                self._cur["status"] = "A"
                return
            if line.startswith("deleted file mode "):
                self._cur["status"] = "D"
                return
            if line.startswith("rename from "):
                self._cur["status"] = "R"
                self._cur["old_path"] = _unquote_git_path(line[len("rename from "):])
                return
            if line.startswith("rename to "):
                self._cur["status"] = "R"
                self._cur["path"] = _unquote_git_path(line[len("rename to "):])
                return
            if line.startswith("copy from "):
                self._cur["status"] = "C"
                self._cur["old_path"] = _unquote_git_path(line[len("copy from "):])
                return
            if line.startswith("copy to "):
                self._cur["status"] = "C"
                self._cur["path"] = _unquote_git_path(line[len("copy to "):])
                return
            if line == "GIT binary patch":
                self._cur["binary"] = True
                return
            m_bin = _BINARY_RE.match(line)
            if m_bin:
                self._cur["binary"] = True
                left = _strip_ab_prefix(m_bin.group(1), "a/")
                right = _strip_ab_prefix(m_bin.group(2), "b/")
                if left == "/dev/null" and right != "/dev/null":
                    self._cur["status"] = "A"
                    self._cur["path"] = right
                elif right == "/dev/null" and left != "/dev/null":
                    self._cur["status"] = "D"
                    self._cur["path"] = left
                else:
                    if right != "/dev/null":
                        self._cur["path"] = right
                    if left != "/dev/null" and left != self._cur["path"]:
                        self._cur["old_path"] = left
                return
            if line.startswith("--- "):
                old_p = _strip_ab_prefix(line[4:], "a/")
                if old_p != "/dev/null":
                    self._cur["_minus_path"] = old_p
                return
            if line.startswith("+++ "):
                new_p = _strip_ab_prefix(line[4:], "b/")
                if new_p == "/dev/null":
                    self._cur["status"] = "D"
                    if self._cur.get("_minus_path"):
                        self._cur["path"] = self._cur["_minus_path"]
                else:
                    self._cur["path"] = new_p
                self._cur.pop("_minus_path", None)
                return

        if line.startswith("@@"):
            m = _HUNK_RE.match(line)
            if m:
                self._flush_hunk()
                if self.truncated:
                    return
                self._cur.pop("_minus_path", None)
                self._in_hunk = True
                self._hunk = {
                    "header": line,
                    "old_start": int(m.group(1)),
                    "old_count": int(m.group(2) if m.group(2) is not None else 1),
                    "new_start": int(m.group(3)),
                    "new_count": int(m.group(4) if m.group(4) is not None else 1),
                    "lines": [],
                }
                self._hunk_committed = False
                return

        if self._in_hunk and self._hunk is not None:
            prefix = line[:1]
            if prefix in ("+", "-", " ", "\\"):
                if prefix == "+" and not line.startswith("+++"):
                    if self._cur["path"] not in self.numstat:
                        self._cur["added"] += 1
                elif prefix == "-" and not line.startswith("---"):
                    if self._cur["path"] not in self.numstat:
                        self._cur["removed"] += 1
                if self.truncated:
                    return
                if not self._ensure_hunk_committed():
                    return
                cost = _json_bytes(line) + 2
                if self.used_bytes + cost > self.max_bytes:
                    self.truncated = True
                    return
                self.used_bytes += cost
                self._hunk["lines"].append(line)

    def finish(self) -> dict[str, Any]:
        self._flush_file()
        for f in self.files:
            f.pop("_minus_path", None)
        return {
            "files": self.files,
            "truncated": self.truncated,
            "base": self.base,
            "branch": self.branch,
            "total_added": sum(int(f.get("added", 0)) for f in self.files),
            "total_removed": sum(int(f.get("removed", 0)) for f in self.files),
        }


def parse_diff(
    diff_text: str,
    name_status_text: str = "",
    numstat_text: str = "",
    max_bytes: int = MAX_DIFF_BYTES,
    base: str | None = None,
    branch: str | None = None,
) -> dict[str, Any]:
    """Parse unified `git diff` output into structured files/hunks capped at `max_bytes`."""
    ns = parse_name_status_z(name_status_text) if name_status_text else {}
    nst = parse_numstat_z(numstat_text) if numstat_text else {}
    acc = _DiffAccumulator(max_bytes=max_bytes, name_status=ns, numstat=nst, base=base, branch=branch)
    for line in (diff_text or "").splitlines():
        acc.feed(line)
    return acc.finish()


def _stream_git_diff(
    repo: Path,
    revspec: str,
    name_status: dict[str, dict[str, str | None]],
    numstat: dict[str, dict[str, Any]],
    max_bytes: int,
    base_label: str,
    branch: str,
) -> tuple[int, dict[str, Any]]:
    cmd = ["git", *_GIT_BASE, "-C", str(repo), "diff", "-M", "--no-ext-diff", "--no-color", revspec]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         env=env, **proc.popen_kwargs())
    acc = _DiffAccumulator(max_bytes=max_bytes, name_status=name_status, numstat=numstat,
                           base=base_label, branch=branch)
    line_limit = max(max_bytes + 1024, 4096)
    terminated_early = False
    try:
        assert p.stdout is not None
        while True:
            raw = p.stdout.readline(line_limit)
            if not raw:
                break
            # If a single line exceeded line_limit without a newline, force truncation cleanly.
            if len(raw) >= line_limit and not raw.endswith(b"\n"):
                acc.truncated = True
                terminated_early = True
                break
            acc.feed(raw.decode("utf-8", "replace"))
            if acc.truncated:
                terminated_early = True
                break
    finally:
        if terminated_early:
            p.terminate()
        if p.stdout is not None:
            try:
                p.stdout.close()
            except OSError:
                pass
        try:
            p.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill_tree(p.pid)
            p.wait()
    rc = 0 if terminated_early else (p.returncode or 0)
    return rc, acc.finish()


def diff(
    project: Path | str | Room,
    task: str | dict,
    max_bytes: int = MAX_DIFF_BYTES,
    target_sha: str | None = None,
) -> dict[str, Any]:
    """Return structured diff `{files[], truncated, base, branch, total_added, total_removed}` for `<base>...<branch>`."""
    room = _resolve_room(project)
    task_data = _resolve_task(room, task)
    repo = room.repo
    base_branch = room.config["project"]["base_branch"]
    branch = task_data.get("branch")
    base_sha = task_data.get("base_sha")

    if not repo.is_dir() or not gitops.is_repo(repo) or (not target_sha and (not branch or not gitops.branch_exists(repo, branch))):
        return {
            "files": [],
            "truncated": False,
            "base": base_branch,
            "branch": branch,
            "total_added": 0,
            "total_removed": 0,
        }

    candidates: list[tuple[str, str]] = []
    if target_sha:
        if base_sha:
            candidates.append((f"{base_sha}..{target_sha}", base_sha))
        elif gitops.branch_exists(repo, base_branch):
            candidates.append((f"{base_branch}...{target_sha}", base_branch))
    else:
        if gitops.branch_exists(repo, base_branch):
            candidates.append((f"{base_branch}...{branch}", base_branch))
        if base_sha:
            candidates.append((f"{base_sha}..{branch}", base_sha))

    for revspec, base_label in candidates:
        ns_res = gitops.run(repo, "diff", "--name-status", "-z", "-M", revspec, check=False)
        if ns_res.returncode != 0:
            continue
        nst_res = gitops.run(repo, "diff", "--numstat", "-z", "-M", revspec, check=False)
        ns = parse_name_status_z(ns_res.stdout)
        nst = parse_numstat_z(nst_res.stdout) if nst_res.returncode == 0 else {}
        rc, parsed = _stream_git_diff(repo, revspec, ns, nst, max_bytes, base_label, branch or "")
        if rc == 0:
            return parsed

    return {
        "files": [],
        "truncated": False,
        "base": base_branch,
        "branch": branch,
        "total_added": 0,
        "total_removed": 0,
    }


def _read_json_dict(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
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


def _round_risk(run_data: dict | None) -> dict[str, Any] | None:
    if not isinstance(run_data, dict):
        return None
    risk = run_data.get("risk")
    if not isinstance(risk, dict) or risk.get("level") not in ("LOW", "MEDIUM", "HIGH"):
        return None
    reasons = risk.get("reasons")
    return {
        "level": risk["level"],
        "reasons": [str(x) for x in reasons if isinstance(x, str)][:10] if isinstance(reasons, list) else [],
    }


def review_data(project: Path | str | Room, task: str | dict, round_no: int | None = None) -> dict[str, Any]:
    """Assemble full review payload for GET /api/review."""
    room = _resolve_room(project)
    task_data = _resolve_task(room, task)
    tid = task_data["id"]

    try:
        meta, _ = room.task_meta(tid)
        title = str(meta.get("title") or task_data.get("title") or "")
    except (RoomError, OSError, ValueError):
        meta = {}
        title = str(task_data.get("title") or "")

    total_rounds = int(task_data.get("rounds") or 0)
    if round_no is not None:
        if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1 or round_no > total_rounds:
            raise UsageError(f"round {round_no} not found (task has {total_rounds} round(s))")
        n = round_no
    else:
        n = total_rounds

    rounds_list: list[dict[str, Any]] = []
    for r_no in range(1, total_rounds + 1):
        r_run = _read_json_dict(room.round_dir(tid, r_no) / "run.json")
        r_git = r_run.get("git") if isinstance(r_run, dict) and isinstance(r_run.get("git"), dict) else {}
        r_sha = r_git.get("snapshot_sha") or r_git.get("head_before")
        rounds_list.append({
            "round": r_no,
            "run_status": r_run.get("run_status") if isinstance(r_run, dict) else None,
            "verdict": r_run.get("verdict_hint") if isinstance(r_run, dict) else None,
            "snapshot": r_git.get("snapshot"),
            "snapshot_sha": str(r_sha) if r_sha else None,
            "can_rewind": bool(isinstance(r_run, dict) and r_run.get("run_status") != "ROOM_ERROR" and r_sha),
        })

    review_md = ""
    run_data: dict | None = None
    manual_data: dict | None = None
    if n > 0:
        rdir = room.round_dir(tid, n)
        brief = rdir / "review.md"
        if brief.is_file():
            try:
                review_md = store.read_text(brief)
            except OSError:
                review_md = ""
        run_data = _read_json_dict(rdir / "run.json")
        manual_data = _latest_manual_verify(rdir)

    verdict = run_data.get("verdict_hint") if run_data else None
    run_status = run_data.get("run_status") if run_data else None
    agent_status = run_data.get("agent_status") if run_data else None
    raw_questions = run_data.get("questions") if isinstance(run_data, dict) else None
    questions = [q for q in raw_questions if isinstance(q, str)] if isinstance(raw_questions, list) else []
    risk = _round_risk(run_data)
    warnings = list(run_data.get("warnings") or []) if run_data else []
    checks = dict(run_data.get("checks") or {}) if run_data else {}

    run_verify = run_data.get("verify") if run_data and isinstance(run_data.get("verify"), dict) else None
    if manual_data is not None:
        verify_info = {
            "status": manual_data.get("status"),
            "source": "manual",
            "ts": manual_data.get("ts"),
            "head": manual_data.get("head"),
            "tree_clean": manual_data.get("tree_clean"),
            "failure_class": manual_data.get("failure_class"),
            "commands": list(manual_data.get("commands") or []),
        }
    elif run_verify is not None:
        verify_info = {
            "status": run_verify.get("status"),
            "source": run_verify.get("source"),
            "head": run_verify.get("head"),
            "failure_class": run_verify.get("failure_class"),
            "commands": list(run_verify.get("commands") or []),
        }
    else:
        verify_info = {"status": "NOT_RUN", "source": None, "commands": []}

    repo = room.repo
    branch = task_data.get("branch")
    base_branch = room.config["project"]["base_branch"]
    current_head: str | None = None
    has_diff = False
    if branch and repo.is_dir() and gitops.is_repo(repo) and gitops.branch_exists(repo, branch):
        current_head = gitops.rev(repo, branch)
        if task_data.get("base_sha"):
            has_diff = gitops.has_diff(repo, task_data["base_sha"], branch)

    verify_cmds = room_config.verify_commands(room.config, meta)

    verify_required = bool(verify_cmds and has_diff)
    verify_passed_on_head = bool(
        total_rounds > 0 and current_head and lifecycle.passing_verification(room, task_data, current_head) is not None
    )
    can_decide = task_data.get("status") == "AWAITING_REVIEW"
    can_answer = bool(
        can_decide
        and total_rounds > 0
        and n == total_rounds
        and agent_status == "NEEDS_INPUT"
        and verdict == "NEEDS_ANSWER"
    )
    can_accept = bool(
        can_decide and current_head and task_data.get("base_sha") and (not verify_required or verify_passed_on_head)
    )
    room_state = room.load_state()
    can_rewind_task = bool(
        not room_state.get("running")
        and total_rounds > 0
        and task_data.get("status") in ("AWAITING_REVIEW", "REWORK_READY")
        and room_state.get("open_task") in (None, tid)
    )

    if 0 < n < total_rounds and isinstance(run_data, dict):
        r_git = run_data.get("git") if isinstance(run_data.get("git"), dict) else {}
        target_sha = r_git.get("snapshot_sha") or r_git.get("head_before")
        diff_payload = (
            diff(room, task_data, target_sha=str(target_sha))
            if target_sha
            else {
                "files": [],
                "truncated": False,
                "base": base_branch,
                "branch": branch,
                "total_added": 0,
                "total_removed": 0,
            }
        )
    else:
        diff_payload = diff(room, task_data)

    return {
        "project": room.dir.name,
        "task": tid,
        "title": title,
        "status": task_data.get("status"),
        "round": n,
        "total_rounds": total_rounds,
        "rounds": rounds_list,
        "branch": branch,
        "base_branch": base_branch,
        "head": current_head,
        "review_md": review_md,
        "verdict": verdict,
        "run_status": run_status,
        "agent_status": agent_status,
        "questions": questions,
        "risk": risk,
        "warnings": warnings,
        "verify": verify_info,
        "checks": checks,
        "owner_edits": list(task_data.get("owner_edits") or []),
        "verify_required": verify_required,
        "verify_passed_on_head": verify_passed_on_head,
        "can_decide": can_decide,
        "can_answer": can_answer,
        "can_accept": can_accept,
        "can_rewind_task": can_rewind_task,
        "diff": diff_payload,
    }
