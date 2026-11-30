"""Shared test fixtures: temporary git repos, rooms wired to the fake agent, in-process CLI calls, timing."""
import argparse
import atexit
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL_HOME = Path(__file__).resolve().parent.parent
if str(TOOL_HOME) not in sys.path:
    sys.path.insert(0, str(TOOL_HOME))

from connect_room import cli, store  # noqa: E402
from connect_room.state import new_room_state  # noqa: E402

FAKE_AGENT = TOOL_HOME / "tests" / "fake_agent.py"
PY = sys.executable
OK_CMD = f'"{PY}" -c "print(1)"'
FAIL_CMD = f'"{PY}" -c "import sys; sys.exit(3)"'

_TEMPLATE_TMP: tempfile.TemporaryDirectory | None = None
_TEMPLATE_REPO: Path | None = None


def _cleanup_template_repo() -> None:
    global _TEMPLATE_TMP, _TEMPLATE_REPO
    if _TEMPLATE_TMP is not None:
        _TEMPLATE_TMP.cleanup()
        _TEMPLATE_TMP = None
    _TEMPLATE_REPO = None


atexit.register(_cleanup_template_repo)


def q(value) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def set_shadow(room, values) -> None:
    room_dir = room.dir if hasattr(room, "dir") else Path(room)
    toml_path = room_dir / "room.toml"
    text = toml_path.read_text(encoding="utf-8")
    formatted = f"shadow = [{', '.join(q(v) for v in values)}]"
    if re.search(r"^shadow\s*=.*$", text, flags=re.M):
        text = re.sub(r"^shadow\s*=.*$", formatted, text, flags=re.M)
    elif "[policy]" in text:
        text = text.replace("[policy]", f"[policy]\n{formatted}")
    else:
        text += f"\n[policy]\n{formatted}\n"
    toml_path.write_text(text, encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
    )
    if r.returncode != 0:
        raise AssertionError(f"git {args} failed: {r.stderr}")
    return r.stdout.strip()


def _build_repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "greet.js").write_text("module.exports = {};\n", encoding="utf-8", newline="\n")
    (repo / "README.md").write_text("# Test\n", encoding="utf-8", newline="\n")
    (repo / ".env.example").write_text("KEY=\n", encoding="utf-8", newline="\n")
    git(repo, "init", "-q", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@localhost"), ("core.autocrlf", "false")):
        git(repo, "config", key, value)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def _get_template_repo() -> Path:
    global _TEMPLATE_TMP, _TEMPLATE_REPO
    if _TEMPLATE_REPO is None or not (_TEMPLATE_REPO / ".git").is_dir():
        _cleanup_template_repo()
        _TEMPLATE_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        _TEMPLATE_REPO = _build_repo(Path(_TEMPLATE_TMP.name))
    return _TEMPLATE_REPO


def make_repo(root: Path) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    shutil.copytree(_get_template_repo(), repo)
    return repo


def make_room(root: Path, repo: Path, verify=(OK_CMD,), room_run="after_round", max_rounds=3,
              timeout_minutes=1, permission_model="sandbox") -> Path:
    room = root / "room"
    room.mkdir()
    toml = "\n".join([
        "[project]", 'name = "test"', f"repo = {q(repo)}", 'base_branch = "main"', 'branch_prefix = "room/"', "",
        "[agent]", f"command = {q(PY)}", f"args_prefix = [{q(FAKE_AGENT)}]", 'tested_version = "1.5.9"',
        f"permission_model = {q(permission_model)}",
        'mode = "accept-edits"', "sandbox = true", f"timeout_minutes = {timeout_minutes}", "",
        "[verify]", f"default_commands = [{', '.join(q(c) for c in verify)}]", "timeout_minutes = 1",
        f"room_run = {q(room_run)}", "",
        "[policy]", f"max_rounds = {max_rounds}", 'protected_paths = ["docs/"]', "shadow = []", "",
    ])
    (room / "room.toml").write_text(toml, encoding="utf-8")
    shutil.copyfile(TOOL_HOME / "templates" / "agy-settings.base.json", room / "agy-settings.base.json")
    store.write_json(room / "state.json", new_room_state())
    return room


def run_cli(*args) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def write_task(room: Path, tid: str, allowed=("src/",), verify=None, extra: str = "", title="Test task") -> None:
    lines = ["+++", f"title = {q(title)}", f"allowed_paths = [{', '.join(q(a) for a in allowed)}]"]
    if verify is not None:
        lines.append(f"verify = [{', '.join(q(c) for c in verify)}]")
    if extra:
        lines.append(extra)
    lines += ["+++", "", "## Goal", "Do the thing.", ""]
    (room / "tasks" / tid / "task.md").write_text("\n".join(lines), encoding="utf-8")


@contextlib.contextmanager
def scenario(name: str, **env):
    saved = {k: os.environ.get(k) for k in ["FAKE_AGENT_SCENARIO", *env]}
    os.environ["FAKE_AGENT_SCENARIO"] = name
    os.environ.update({k: str(v) for k, v in env.items()})
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def read_run(room: Path, tid: str, n: int = 1) -> dict:
    return json.loads((room / "tasks" / tid / "rounds" / str(n) / "run.json").read_text(encoding="utf-8"))


class RoomCase(unittest.TestCase):
    """A fresh repo (copied from a per-class template) and room per test."""
    verify = (OK_CMD,)
    room_run = "after_round"
    permission_model = "sandbox"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._template_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls._template_repo = make_repo(Path(cls._template_tmp.name))

    @classmethod
    def tearDownClass(cls):
        tmp = getattr(cls, "_template_tmp", None)
        if tmp is not None:
            tmp.cleanup()
            cls._template_tmp = None
        cls._template_repo = None
        super().tearDownClass()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        template = getattr(self.__class__, "_template_repo", None)
        if template is not None and (template / ".git").is_dir():
            self.repo = self.root / "repo"
            shutil.copytree(template, self.repo)
        else:
            self.repo = make_repo(self.root)
        self.room = make_room(self.root, self.repo, verify=self.verify, room_run=self.room_run,
                              permission_model=self.permission_model)

    def tearDown(self):
        self._tmp.cleanup()

    def cli(self, *args):
        return run_cli("--room", self.room, *args)

    def new_task(self, **task_kwargs) -> str:
        code, out, err = self.cli("new", task_kwargs.pop("title", "Test task"))
        self.assertEqual(code, 0, err)
        tid = out.split()[0]
        write_task(self.room, tid, **task_kwargs)
        return tid

    def dispatch(self, tid: str, name: str, **env) -> tuple[int, str, str]:
        with scenario(name, **env):
            return self.cli("dispatch", tid)


class TimedTestResult(unittest.TextTestResult):
    """TestResult that records per-test wall-clock elapsed seconds."""

    def __init__(self, stream, descriptions, verbosity):
        super().__init__(stream, descriptions, verbosity)
        self._started_at: dict[str, float] = {}
        self.timings: list[tuple[float, str]] = []

    def startTest(self, test):
        self._started_at[test.id()] = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        started = self._started_at.pop(test.id(), None)
        if started is not None:
            self.timings.append((max(0.0, time.perf_counter() - started), test.id()))
        super().stopTest(test)


class TimedTextTestRunner(unittest.TextTestRunner):
    """TextTestRunner that collects per-test elapsed durations via TimedTestResult."""

    resultclass = TimedTestResult


def slowest_tests(timings: list[tuple[float, str]] | None, limit: int = 20) -> list[tuple[float, str]]:
    """Return up to `limit` slowest (seconds, test_id) pairs sorted descending."""
    if not timings or limit <= 0:
        return []
    cleaned = [(float(dur), str(name)) for dur, name in timings if dur is not None and name]
    return sorted(cleaned, key=lambda item: (-item[0], item[1]))[:limit]


def format_slowest(timings: list[tuple[float, str]] | None, limit: int = 20) -> str:
    """Format the `limit` slowest test timings as a plain multi-line report."""
    top = slowest_tests(timings, limit=limit)
    if not top:
        return "No timed tests."
    lines = [f"Slowest {len(top)} tests:"]
    for dur, name in top:
        lines.append(f"  {dur:7.3f}s  {name}")
    return "\n".join(lines)


def run_timed(start_dir: Path | str | None = None, pattern: str = "test*.py",
              top_level_dir: Path | str | None = None, top: int = 20,
              verbosity: int = 2, stream=None) -> tuple[TimedTestResult, list[tuple[float, str]]]:
    """Discover and run tests under `start_dir`, returning (result, slowest_list)."""
    tests_dir = Path(start_dir) if start_dir is not None else Path(__file__).resolve().parent
    loader = unittest.TestLoader()
    suite = loader.discover(
        start_dir=str(tests_dir),
        pattern=pattern,
        top_level_dir=str(top_level_dir) if top_level_dir is not None else str(tests_dir),
    )
    runner = TimedTextTestRunner(stream=stream or sys.stderr, verbosity=verbosity)
    result = runner.run(suite)
    return result, slowest_tests(result.timings, limit=top)


def main(argv: list[str] | None = None, stream=None) -> int:
    """CLI entrypoint to run tests with timing and print the N slowest tests."""
    parser = argparse.ArgumentParser(description="Run unittest discovery and report the slowest tests.")
    parser.add_argument("-s", "--start-directory", default=str(Path(__file__).resolve().parent))
    parser.add_argument("-p", "--pattern", default="test*.py")
    parser.add_argument("-t", "--top-level-directory", default=None)
    parser.add_argument("--top", type=int, default=20, help="Number of slowest tests to list (default: 20)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    group.add_argument("-q", "--quiet", action="store_true", help="Quiet output")
    args = parser.parse_args(argv)
    verbosity = 2 if args.verbose else (0 if args.quiet else 1)
    out_stream = stream or sys.stderr
    result, _ = run_timed(
        start_dir=args.start_directory,
        pattern=args.pattern,
        top_level_dir=args.top_level_directory,
        top=args.top,
        verbosity=verbosity,
        stream=out_stream,
    )
    out_stream.write("\n" + format_slowest(result.timings, limit=args.top) + "\n")
    out_stream.flush()
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
