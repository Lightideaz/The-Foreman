"""Red-check verification: run changed test files against the base commit to verify they fail without the fix."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

from . import classify, gitops, proc, review


def _normalize_path(path: str) -> str:
    norm = str(path).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_safe_relpath(rel: str) -> bool:
    if not rel or rel.startswith("/"):
        return False
    if len(rel) >= 2 and rel[1] == ":":
        return False
    p = PurePosixPath(rel)
    return not p.is_absolute() and ".." not in p.parts


def _has_shell_syntax(cmd: str) -> bool:
    """Return True if cmd uses shell operators or redirections outside quotes."""
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
    is_nt = os.name == "nt"
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single:
            if not is_nt or (i + 1 < n and cmd[i + 1] == '"'):
                i += 2
                continue
        if ch == "'" and not in_double and not is_nt:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in ("|", ";", ">", "<", "&", "\n", "\r"):
                return True
            if not is_nt and ch in ("$", "`"):
                return True
        i += 1
    return False


def _first_token(cmd: str) -> str:
    s = cmd.lstrip()
    if not s:
        return ""
    if s[0] == '"':
        end = s.find('"', 1)
        return s[1:end] if end != -1 else s[1:]
    return s.split(None, 1)[0]


def _popen_target(cmd: str) -> str | list[str]:
    """Build a Popen command without using shell=True."""
    if os.name == "nt":
        if not _has_shell_syntax(cmd):
            tok = _first_token(cmd)
            exe = tok if (tok and Path(tok).is_file()) else (shutil.which(tok) if tok else None)
            if exe and Path(exe).suffix.lower() not in (".cmd", ".bat"):
                return cmd
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", cmd]
    if not _has_shell_syntax(cmd):
        return shlex.split(cmd, posix=True)
    return ["/bin/sh", "-c", cmd]


def _kill_proc(p: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
                **proc.no_window(),
            )
            if r.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            if proc.kill_tree(p.pid):
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    p.kill()


def _run_command(cmd: str, cwd: Path, timeout_s: float) -> tuple[int, bool, str]:
    target = _popen_target(cmd)
    p = subprocess.Popen(
        target,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        **proc.popen_kwargs(),
    )
    try:
        out, _ = p.communicate(timeout=timeout_s)
        return p.returncode, False, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        _kill_proc(p)
        try:
            p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
        return 1, True, "timed out"


def _git_blob(repo: Path, ref: str, rel_path: str) -> bytes | None:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), "cat-file", "blob", f"{ref}:{rel_path}"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        env=env,
        timeout=30,
        **proc.no_window(),
    )
    return r.stdout if r.returncode == 0 else None


def _cleanup_worktree(repo: Path, worktree: Path, tmp_root: Path, added: bool) -> None:
    if added or worktree.exists():
        gitops.run(repo, "worktree", "remove", "--force", str(worktree), check=False)
    shutil.rmtree(tmp_root, ignore_errors=True)
    gitops.run(repo, "worktree", "prune", check=False)


def _result(status: str, passed_commands: list[str], started: float, reason: str) -> dict:
    return {
        "status": status,
        "passed_commands": passed_commands,
        "duration_s": round(time.monotonic() - started, 1),
        "reason": reason,
    }


def run(
    repo: Path | str,
    base_sha: str,
    head_sha: str,
    test_files: list[str] | None,
    commands: list[str] | None,
    timeout: float = 300,
) -> dict:
    """Run verify commands on a detached worktree at base_sha with test_files copied from head_sha."""
    t0 = time.monotonic()
    repo_path = Path(repo)
    cmds = [str(c).strip() for c in (commands or []) if str(c).strip()]

    selected: list[str] = []
    seen: set[str] = set()
    for raw in test_files or []:
        rel = _normalize_path(raw)
        if not rel or rel in seen:
            continue
        if not _is_safe_relpath(rel):
            return _result("error", [], t0, f"unsafe test file path: {raw}")
        if review.is_test_file(rel):
            seen.add(rel)
            selected.append(rel)

    if not selected:
        return _result("skipped", [], t0, "no test files changed")
    if not cmds:
        return _result("skipped", [], t0, "no verify commands")
    if not str(base_sha or "").strip() or not str(head_sha or "").strip():
        return _result("error", [], t0, "missing base_sha or head_sha")
    if timeout <= 0:
        return _result("error", [], t0, "timeout must be greater than zero")

    tmp_root = Path(tempfile.mkdtemp(prefix="foreman-redcheck-"))
    worktree = tmp_root / "wt"
    added = False
    passed_commands: list[str] = []
    try:
        gitops.run(repo_path, "worktree", "add", "--detach", str(worktree), base_sha)
        added = True

        copied = 0
        for rel in selected:
            blob = _git_blob(repo_path, head_sha, rel)
            if blob is not None:
                dest = worktree / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(blob)
                copied += 1
            elif _git_blob(repo_path, base_sha, rel) is not None:
                target = worktree / rel
                if target.exists():
                    target.unlink()
            else:
                return _result("error", [], t0, f"test file not found in {head_sha[:7]}: {rel}")

        if copied == 0:
            return _result("skipped", [], t0, "no test files added or modified in head")

        deadline = t0 + float(timeout)
        failed: list[tuple[str, int]] = []
        for cmd in cmds:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _result("error", passed_commands, t0, f"timed out after {timeout:g}s")
            code, timed_out, output = _run_command(cmd, worktree, remaining)
            if timed_out:
                return _result("error", passed_commands, t0, f"command timed out after {timeout:g}s: {cmd}")
            verdict = classify.classify(code, False, output)
            if verdict["class"] == "environment":
                detail = verdict.get("evidence") or f"environment error running {cmd}"
                return _result("error", passed_commands, t0, detail)
            if code == 0:
                passed_commands.append(cmd)
            else:
                failed.append((cmd, code))

        if failed:
            first_cmd, first_code = failed[0]
            return _result("caught", passed_commands, t0, f"failed on base: {first_cmd} (exit {first_code})")
        return _result(
            "not_caught",
            passed_commands,
            t0,
            "all verify commands passed on base with the changed test files",
        )
    except (gitops.GitError, OSError) as exc:
        return _result("error", passed_commands, t0, str(exc))
    finally:
        _cleanup_worktree(repo_path, worktree, tmp_root, added)
