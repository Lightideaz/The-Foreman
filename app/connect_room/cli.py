"""Command-line interface: argument parsing, exit codes, and the read-only commands."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
import urllib.parse
from pathlib import Path

from . import __version__, agent, config, container, dispatch, gitops, lessons, lifecycle, lock, proc, queue, receipt, render, report, rewind, roomtoml_edit, store
from .errors import ConfigError, RoomError, UsageError, Refused
from .state import Room, new_room_state, resolve_room_dir

TEMPLATES = store.TOOL_HOME / "templates"
DEFAULT_AGENT = str(Path.home() / ".gemini" / "bin" / "agy.exe")
MIN_PYTHON, MIN_GIT = (3, 11), (2, 40)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="room.py", description="The Foreman: dispatch one task at a time "
                                "to the agy CLI and record the evidence.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--project", "--room", dest="room",
                   help="project name (under projects/) or a path to a project folder; "
                        "required for every command except `list` and `migrate-layout`")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")
    s = sub.add_parser("list", help="list the projects this tool knows")
    s.add_argument("--json", action="store_true", help="every project's status and latest round evidence")
    s.add_argument("--projects-dir", "--rooms-dir", dest="rooms_dir", type=Path,
                   help="look for projects here instead of the projects/ folder next to app/")
    s = sub.add_parser("check", help="check this machine (python, git, agent); uses the project's tested_version when --project is given")
    s.add_argument("--agent", default=None)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("init", help="create a project for a repository")
    s.add_argument("--repo", required=True)
    s.add_argument("--base", default="main")
    s.add_argument("--agent", default=DEFAULT_AGENT)
    s.add_argument("--verify", action="append", default=[], metavar="CMD",
                   help="a verify.default_commands entry (repeatable)")
    s.add_argument("--protect", action="append", default=[], metavar="PATH",
                   help="a policy.protected_paths entry (repeatable)")
    s.add_argument("--deny", action="append", default=[], metavar="RULE",
                   help="an extra executor deny rule for agy-settings.base.json (repeatable)")
    s = sub.add_parser("status", help="project state, open task, running round, problems")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("new", help="create a task and print the path of its task.md")
    s.add_argument("title")
    s = sub.add_parser("dispatch", help="run one round (blocking; run it as a background command)")
    s.add_argument("task")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--allow-mentioned", action="store_true",
                   help="add uncovered repo files mentioned in task.md to allowed_paths before dispatching")
    g.add_argument("--ignore-mentioned", action="store_true",
                   help="dispatch without adding uncovered repo files mentioned in task.md")
    s = sub.add_parser("show", help="print the review packet of a task round")
    s.add_argument("task")
    s.add_argument("--round", type=int)
    s.add_argument("--diff", action="store_true", help="append the task's diff stat")
    s.add_argument("--json", action="store_true", help="round evidence and report as JSON")
    s = sub.add_parser("report", help="short facts per round (model, tokens, verify, denied, warnings)")
    s.add_argument("task")
    s.add_argument("--round", type=int)
    s = sub.add_parser("receipt", help="print a Markdown PR receipt for a task")
    s.add_argument("task")
    s = sub.add_parser("verify", help="re-run the verify commands on the current tree")
    s.add_argument("task")
    s.add_argument("--owner-edit", metavar="REASON",
                   help="commit uncommitted changes on the task branch as an owner edit before running verify")
    s = sub.add_parser("rework", help="open the next round and its feedback.md")
    s.add_argument("task")
    s.add_argument("--override-cap", metavar="REASON")
    s.add_argument("--continue", dest="cont", action="store_true",
                   help="resume the executor conversation of a TIMED_OUT or INTERRUPTED round")
    s.add_argument("--same-model", action="store_true",
                   help="keep the failed round's model instead of stepping up the agent.ladder")
    s = sub.add_parser("models", help="list the models agy offers and cache the list in the project state")
    s = sub.add_parser("answer", help="answer the executor's questions (round ended NEEDS_INPUT) and prepare the next round")
    s.add_argument("task")
    s.add_argument("text", nargs="?", default=None, help="the answer; or use --file")
    s.add_argument("--file", metavar="PATH", help="read the answer from a UTF-8 text file")
    s = sub.add_parser("rewind", help="move the task branch back to an earlier round's snapshot")
    s.add_argument("task")
    s.add_argument("--round", type=int, required=True, help="round number to return to")
    s.add_argument("--override-cap", metavar="REASON")
    s = sub.add_parser("accept", help="squash-merge the task branch into the base branch")
    s.add_argument("task")
    s.add_argument("-m", "--message", required=True)
    s.add_argument("--skip-verify-gate", metavar="REASON",
                   help="accept without a passing verification of the branch head (logged)")
    s = sub.add_parser("reject", help="close the task without merging (the branch is kept)")
    s.add_argument("task")
    s.add_argument("--reason", default="")
    s.add_argument("--stash-leftovers", action="store_true")
    s = sub.add_parser("mark-merged",
                       help="mark a DRAFT, REJECTED or AWAITING_REVIEW task as merged manually on the base branch")
    s.add_argument("task")
    s.add_argument("--commit", required=True, metavar="SHA", help="commit SHA on the base branch")
    s.add_argument("--reason", required=True, metavar="REASON", help="why this task is marked merged manually")
    s = sub.add_parser("stop", help="kill the running round (it is recorded as INTERRUPTED)")
    s.add_argument("--reason", default="")
    s = sub.add_parser("pause", help="block new dispatches")
    s.add_argument("reason", nargs="?", default="")
    sub.add_parser("unpause", help="allow dispatches again")
    s = sub.add_parser("lesson", help="the project's known pitfalls, added to every executor prompt")
    s.add_argument("action", choices=["add", "list"])
    s.add_argument("text", nargs="?", default="")
    s = sub.add_parser("queue", help="manage the task queue for auto-dispatch")
    s.add_argument("action", choices=["list", "add", "remove", "up", "down", "autorun"])
    s.add_argument("target", nargs="?", default=None, help="task ID (add/remove/up/down) or on|off (auto)")
    s.add_argument("--json", action="store_true", help="queue state as JSON (with `list`)")
    s = sub.add_parser("doctor", help="check the project, repo, agent and environment")
    s.add_argument("--json", action="store_true", help="results with a fix hint each")
    s = sub.add_parser("agent-version", help="show or accept the installed agy version for this project")
    s.add_argument("--accept", action="store_true",
                   help="write the installed agy version into room.toml agent.tested_version")
    sub.add_parser("migrate-layout", help="rename rooms/ to projects/ atomically")
    return p


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command == "list":
        print(json.dumps(list_data(args.rooms_dir), ensure_ascii=False, indent=2) if args.json
              else "\n".join(cmd_list(args.rooms_dir)))
        return 0
    if args.command == "check":
        try:
            room = Room.open(resolve_room_dir(args.room)) if args.room else None
            results = machine_checks(args.agent, room=room)
        except RoomError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return exc.exit_code
        print(json.dumps(results, ensure_ascii=False, indent=2) if args.json else "\n".join(fmt_results(results)))
        return results_code(results)
    if args.command == "migrate-layout":
        try:
            lines = cmd_migrate_layout()
            print("\n".join(lines))
            return 0
        except RoomError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return exc.exit_code
        except Exception:
            traceback.print_exc()
            return 1
    if not args.room:
        print(f"error: --project is required for `{args.command}`", file=sys.stderr)
        return 2
    room_dir = resolve_room_dir(args.room)
    try:
        if args.command == "init":
            lines = cmd_init(room_dir, args)
        elif args.command == "doctor":
            results = doctor_results(room_dir)
            print(json.dumps(results, ensure_ascii=False, indent=2) if args.json
                  else "\n".join(fmt_results(results)))
            return results_code(results)
        elif args.command == "show" and args.json:
            print(json.dumps(show_data(Room.open(room_dir), args.task, args.round), ensure_ascii=False, indent=2))
            return 0
        else:
            lines = COMMANDS[args.command](Room.open(room_dir), args)
        print("\n".join(lines))
        return 0
    except RoomError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception:
        traceback.print_exc()
        return 1


# ---------------------------------------------------------------- read-only and setup commands

def cmd_init(room_dir: Path, args: argparse.Namespace) -> list[str]:
    if (room_dir / "room.toml").exists():
        raise Refused(f"a room already exists at {room_dir}")
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        raise UsageError(f"repo folder not found: {repo}")
    verify_cmds = _clean_list(getattr(args, "verify", []), "--verify")
    protected = _clean_list(getattr(args, "protect", []), "--protect")
    deny = _clean_list(getattr(args, "deny", []), "--deny")
    text = store.read_text(TEMPLATES / "room.toml")
    for key, value in {"@@NAME@@": room_dir.name, "@@REPO@@": str(repo), "@@BASE@@": args.base,
                       "@@AGENT@@": resolve_agent(args.agent)}.items():
        text = text.replace(key, config.toml_str(value))
    text = _set_list(text, "default_commands", verify_cmds)
    text = _set_list(text, "protected_paths", protected)
    settings_text = store.read_text(TEMPLATES / "agy-settings.base.json")
    if deny:
        settings = json.loads(settings_text)
        rules = settings["permissions"]["deny"]
        rules += [r for r in deny if r not in rules]
        settings_text = json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
    room_dir.mkdir(parents=True, exist_ok=True)
    store.atomic_write_text(room_dir / "room.toml", text)
    store.atomic_write_text(room_dir / "agy-settings.base.json", settings_text)
    notes = store.read_text(TEMPLATES / "PROJECT-NOTES.md")
    store.atomic_write_text(room_dir / "PROJECT-NOTES.md",
                            notes.replace("@@NAME@@", room_dir.name).replace("@@REPO@@", str(repo)))
    store.write_json(room_dir / "state.json", new_room_state())
    Room.open(room_dir)
    store.append_event(room_dir, "room_created", repo=str(repo))
    todo = [key for key, done in (("verify.default_commands", verify_cmds),
                                  ("policy.protected_paths", protected)) if not done]
    return [f"room created: {room_dir}",
            "next: " + (f"set {' and '.join(todo)} in room.toml, " if todo else "")
            + "fill in PROJECT-NOTES.md, then run `doctor`"]


def _clean_list(values: list[str], flag: str) -> list[str]:
    out: list[str] = []
    for value in values:
        value = value.strip()
        if not value or "\n" in value or "\r" in value:
            raise UsageError(f"{flag} needs a non-empty, single-line value")
        if value not in out:
            out.append(value)
    return out


def _set_list(text: str, key: str, values: list[str]) -> str:
    """Fill the template's one-line `key = []` with the given strings."""
    if not values:
        return text
    marker = re.compile(rf"^({re.escape(key)}\s*=\s*)\[\]", re.M)
    if not marker.search(text):
        raise UsageError(f"template room.toml has no empty `{key}` list")
    rendered = "[" + ", ".join(config.toml_str(v) for v in values) + "]"
    return marker.sub(lambda m: m.group(1) + rendered, text, count=1)


def _collect_projects(rooms_dir: Path | None = None) -> list[tuple[Path, bool]]:
    if rooms_dir is not None:
        is_legacy = (rooms_dir.resolve() == store.ROOMS_HOME.resolve()) if store.ROOMS_HOME.exists() else (rooms_dir.name == "rooms")
        dirs = sorted(p for p in rooms_dir.iterdir() if (p / "room.toml").exists()) if rooms_dir.is_dir() else []
        return [(d, is_legacy) for d in dirs]
    projects: dict[str, tuple[Path, bool]] = {}
    if store.ROOMS_HOME.is_dir():
        for p in sorted(store.ROOMS_HOME.iterdir()):
            if (p / "room.toml").exists():
                projects[p.name] = (p, True)
    if store.PROJECTS_HOME.is_dir():
        for p in sorted(store.PROJECTS_HOME.iterdir()):
            if (p / "room.toml").exists():
                projects[p.name] = (p, False)
    return [projects[name] for name in sorted(projects.keys())]


def cmd_list(rooms_dir: Path | None = None) -> list[str]:
    entries = _collect_projects(rooms_dir)
    rows = []
    for d, is_legacy in entries:
        try:
            room = Room.open(d)
            st = room.load_state()
            flags = []
            if is_legacy:
                flags.append("(under rooms/)")
            if st.get("running"):
                flags.append("running")
            if room.paused is not None:
                flags.append("paused")
            rows.append(f"{d.name}: {room.repo} | open task {st.get('open_task') or '-'}"
                        + (f" | {', '.join(flags)}" if flags else ""))
        except RoomError as exc:
            suffix = " | (under rooms/)" if is_legacy else ""
            rows.append(f"{d.name}: INVALID ({exc}){suffix}")
    return rows or ["no projects yet: run `room.py --project <name> init --repo <path>`"]


def list_data(rooms_dir: Path | None = None) -> list[dict]:
    """Every project with its status and the evidence of its latest round (for dashboards)."""
    entries = _collect_projects(rooms_dir)
    rows = []
    for d, is_legacy in entries:
        row: dict = {"name": d.name, "dir": str(d), "under_rooms": is_legacy, "status": None, "latest": None, "error": None}
        try:
            room = Room.open(d)
            row["status"] = status_data(room)
            row["max_rounds"] = room.config["policy"]["max_rounds"]
            row["timeout_minutes"] = room.config["agent"]["timeout_minutes"]
            row["recent"] = recent_events(d)
            row["base_branch"] = room.config["project"]["base_branch"]
            ids = room.task_ids()
            if ids:
                row["latest"] = show_data(room, ids[-1], None)
        except RoomError as exc:
            row["error"] = str(exc)
        except (OSError, ValueError) as exc:
            row["error"] = f"unreadable room: {exc}"
        rows.append(row)
    return rows


def cmd_migrate_layout() -> list[str]:
    rooms_home = store.ROOMS_HOME
    projects_home = store.PROJECTS_HOME
    if not rooms_home.exists():
        raise Refused(f"cannot migrate: {rooms_home} does not exist")

    dirs_to_check: list[Path] = []
    if rooms_home.is_dir():
        dirs_to_check.extend([p for p in rooms_home.iterdir() if (p / "room.toml").exists()])
    if projects_home.is_dir():
        dirs_to_check.extend([p for p in projects_home.iterdir() if (p / "room.toml").exists()])

    for p in dirs_to_check:
        lock_path = p / lock.LOCK_NAME
        if lock_path.exists() and lock.holder_alive(lock_path):
            holder = lock.read_holder(lock_path) or {}
            raise Refused(f"cannot migrate: project {p.name} has a held lock (pid {holder.get('pid')})")
        st = store.read_json(p / "state.json", default={}) or {}
        running = st.get("running")
        if running:
            raise Refused(f"cannot migrate: project {p.name} has a running round ({running.get('task')})")

    if projects_home.exists():
        if any(projects_home.iterdir()):
            raise Refused(f"cannot migrate: {projects_home} already exists and is not empty")
        projects_home.rmdir()

    migrated_names = [p.name for p in rooms_home.iterdir() if (p / "room.toml").exists()] if rooms_home.is_dir() else []

    old_rooms_abs = rooms_home.resolve()
    new_projects_abs = projects_home.resolve()
    os.replace(rooms_home, projects_home)

    lines = [
        f"migrated layout: {old_rooms_abs} -> {new_projects_abs}",
        "paths that external notes should update:",
    ]
    for name in sorted(migrated_names):
        lines.append(f"  {old_rooms_abs / name} -> {new_projects_abs / name}")
        lines.append(f"  {old_rooms_abs / name / 'PROJECT-NOTES.md'} -> {new_projects_abs / name / 'PROJECT-NOTES.md'}")
    return lines


QUIET_EVENTS = {"agent_started", "stale_lock_removed"}
EVENT_FIELDS = ("title", "status", "reason", "verdict", "run_status")


def recent_events(room_dir: Path, limit: int = 12) -> list[dict]:
    """The newest meaningful events of a room, newest first, with a few short display fields."""
    try:
        lines = (room_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()[-300:]
    except OSError:
        return []
    out: list[dict] = []
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("event") in QUIET_EVENTS:
            continue
        data = e.get("data") if isinstance(e.get("data"), dict) else {}
        out.append({"ts": e.get("ts"), "event": e.get("event"), "task": e.get("task"), "round": e.get("round"),
                    **{k: str(data[k])[:160] for k in EVENT_FIELDS if data.get(k) not in (None, "")}})
        if len(out) >= limit:
            break
    return out


RUN_KEYS = ("run_status", "result_status", "agent_status", "verdict_hint", "warnings", "notices",
            "claim_mismatches", "duration_s", "open_issues_count", "questions_count", "usage")


def show_data(room: Room, tid: str, round_no: int | None) -> dict:
    task = room.load_task(tid)
    try:
        title = str(room.task_meta(tid)[0].get("title") or "")
    except (RoomError, OSError, ValueError):
        title = ""
    n = round_no or task["rounds"]
    history = task.get("history") or []
    out: dict = {"task": task["id"], "title": title, "status": task["status"], "rounds": task["rounds"],
                 "branch": task.get("branch"), "updated_at": history[-1].get("ts") if history else None, "task_dir": str(room.task_dir(task["id"])), "round": n,
                 "round_dir": None, "run": None, "report": None}
    if n == 0:
        return out
    rdir = room.round_dir(task["id"], n)
    out["round_dir"] = str(rdir)
    run = store.read_json(rdir / "run.json")
    if run is not None:
        summary = {k: run.get(k) for k in RUN_KEYS}
        if run.get("run_status") == "ROOM_ERROR":
            summary["error"] = run.get("error")
        checks, verify = run.get("checks") or {}, run.get("verify") or {}
        summary["checks"] = {k: checks.get(k) or [] for k in
                             ("scope_violations", "protected_paths_touched", "sensitive_files")}
        summary["verify"] = {"status": verify.get("status"), "commands": [
            {k: c.get(k) for k in ("command", "agent_exit_code", "room_exit_code", "timed_out")}
            for c in verify.get("commands") or []]}
        out["run"] = summary
    report = rdir / "report.md"
    if report.exists():
        out["report"] = store.read_text(report)
    brief = rdir / "review.md"
    out["review"] = store.read_text(brief) if brief.exists() else None
    return out


def _room_version_notice(room: Room) -> dict | None:
    acfg = room.config["agent"]
    tested = acfg["tested_version"]
    if not tested:
        return None
    cmd = acfg["command"]
    if not Path(cmd).exists() and not shutil.which(cmd):
        return None
    try:
        installed = agent.agent_version(acfg, timeout=5)
    except RoomError:
        return None
    if not installed or installed == tested:
        return None
    return {"installed": installed, "tested": tested}


def status_data(room: Room) -> dict:
    st = room.load_state()
    lock_path = room.dir / lock.LOCK_NAME
    lock_info = None
    if lock_path.exists():
        lock_info = {"holder": lock.read_holder(lock_path), "alive": lock.holder_alive(lock_path)}
    problems = []
    running = st.get("running")
    if running:
        running = dict(running)
        running["dispatcher_alive"] = proc.is_alive(running.get("dispatcher_pid"), running.get("dispatcher_image"))
        running["agent_alive"] = proc.is_alive(running.get("agent_pid"), running.get("agent_image"))
        if not running["dispatcher_alive"]:
            problems.append("orphaned agent: the dispatcher is gone but the agent is still running; run `stop`"
                            if running["agent_alive"] else
                            "the dispatcher is gone; the next command will recover the round as INTERRUPTED")
    if lock_info and not lock_info["alive"]:
        problems.append("stale lock: its holder is gone")
    counts: dict[str, int] = {}
    for tid in room.task_ids():
        t = store.read_json(room.task_dir(tid) / "task-state.json", default={}) or {}
        counts[t.get("status", "?")] = counts.get(t.get("status", "?"), 0) + 1
    open_task = None
    if st.get("open_task"):
        t = room.load_task(st["open_task"])
        open_task = {"id": t["id"], "status": t["status"], "rounds": t["rounds"], "branch": t.get("branch")}
    repo = room.repo
    repo_branch = gitops.current_branch(repo) if repo.is_dir() and gitops.is_repo(repo) else None
    version_info = _room_version_notice(room)
    notices = ([f"AGENT_VERSION_CHANGED ({version_info['installed']}; tested {version_info['tested']})"]
               if version_info else [])
    return {"room": room.config["project"]["name"], "dir": str(room.dir), "repo": str(repo),
            "repo_branch": repo_branch, "paused": room.paused, "open_task": open_task, "running": running,
            "lock": lock_info, "tasks": counts, "next_task_number": st["next_task_number"],
            "agent_version": version_info, "notices": notices, "problems": problems}


def cmd_status(room: Room, args: argparse.Namespace) -> list[str]:
    d = status_data(room)
    if args.json:
        return [json.dumps(d, ensure_ascii=False, indent=2)]
    lines = [f"room: {d['room']} ({d['dir']})",
             f"repo: {d['repo']} (on {d['repo_branch'] or '?'})",
             "paused: " + ("no" if d["paused"] is None else f"yes {d['paused']}".strip())]
    t = d["open_task"]
    lines.append("open task: none" if not t else f"open task: {t['id']} {t['status']} (round {t['rounds']}, {t['branch']})")
    r = d["running"]
    lines.append("running: none" if not r else
                 f"running: {r['task']} round {r['round']} | dispatcher pid {r['dispatcher_pid']} "
                 f"({'alive' if r['dispatcher_alive'] else 'gone'}) | agent pid {r.get('agent_pid')} "
                 f"({'alive' if r['agent_alive'] else 'gone'}) | since {r['started_at']}")
    if r and r.get("likely_stuck"):
        s = r["likely_stuck"]
        lines.append(f"LIKELY STUCK: running past {s['threshold_s']:g}s ({s['samples']} accepted rounds took a "
                     f"median of {s['median_s']:g}s); it is not killed: check it, or `stop` it")
    lk = d["lock"]
    lines.append("lock: free" if not lk else
                 f"lock: pid {(lk['holder'] or {}).get('pid')} `{(lk['holder'] or {}).get('command')}` "
                 f"({'alive' if lk['alive'] else 'stale'})")
    lines.append("tasks: " + (", ".join(f"{k} {v}" for k, v in sorted(d["tasks"].items())) or "none"))
    lines += [f"notice: {n} (run `agent-version --accept` to accept)" for n in d.get("notices") or []]
    lines += [f"PROBLEM: {p}" for p in d["problems"]]
    return lines


def cmd_show(room: Room, args: argparse.Namespace) -> list[str]:
    task = room.load_task(args.task)
    n = args.round or task["rounds"]
    lines = [f"{task['id']} {task['status']} | rounds {task['rounds']} | branch {task.get('branch') or '-'}"
             f" | {room.task_dir(task['id']) / 'task.md'}"]
    if n == 0:
        return lines + ["not dispatched yet"]
    rdir = room.round_dir(task["id"], n)
    run = store.read_json(rdir / "run.json")
    if run is None:
        return lines + [f"round {n}: no run.json yet (still running?)"]
    if run.get("run_status") == "ROOM_ERROR":
        lines.append(f"round {n}: ROOM_ERROR {run.get('error')}")
    else:
        lines += render.summary(run, str(rdir))
    report = rdir / "report.md"
    if report.exists():
        lines += ["", store.read_text(report).rstrip()]
    if args.diff and task.get("base_sha") and task.get("branch"):
        lines += ["", gitops.diff_stat(room.repo, task["base_sha"], task["branch"]) or "(no diff)"]
    return lines


def _antigravity_grants(repo: Path, home: Path | None = None) -> dict | None:
    """Permission grants Antigravity saved for this repo (they merge into headless runs); None = no entry.
    `home` is the home agy runs with (the executor home when isolated, else the user's)."""
    projects = (home or Path.home()) / ".gemini" / "config" / "projects"
    if not projects.is_dir():
        return None
    target = os.path.normcase(str(repo.resolve()))
    for f in projects.glob("*.json"):
        try:
            data = store.read_json(f, default={}) or {}
        except (ValueError, OSError):
            continue
        for res in (data.get("projectResources") or {}).get("resources") or []:
            path = urllib.parse.unquote(urllib.parse.urlparse(res.get("folderUri") or "").path).lstrip("/")
            if path and os.path.normcase(str(Path(path).resolve())) == target:
                grants = data.get("permissionGrants") or {}
                return {k: v for k, v in grants.items() if k != "v2Migrated" and v}
    return None


LINKS = {"python": "https://www.python.org/downloads/", "git": "https://git-scm.com/downloads",
         "agent": "https://antigravity.google/",
         "docker": "https://docs.docker.com/desktop/setup/install/windows-install/"}


def resolve_agent(command: str) -> str:
    """The default agy path, or agy found on PATH when the default is missing (a winget install may live
    elsewhere). A path the user chose is returned unchanged."""
    if command != DEFAULT_AGENT or Path(command).exists():
        return command
    found = shutil.which("agy")
    return found or command


class _Results(list):
    """Check results: dicts with level (OK, INFO, WARN, FAIL), check id, text, a plain fix hint and a link."""

    def add(self, level: str, check: str, text: str, hint: str = "", url: str = "") -> None:
        self.append({"level": level, "check": check, "text": text, "hint": hint, "url": url})


def fmt_results(results: list[dict]) -> list[str]:
    lines = []
    for r in results:
        lines.append(f"[{r['level']}] {r['text']}")
        if r.get("hint") and r["level"] in ("WARN", "FAIL"):
            lines.append(f"       fix: {r['hint']}" + (f" ({r['url']})" if r.get("url") else ""))
    return lines


def results_code(results: list[dict]) -> int:
    return 2 if any(r["level"] == "FAIL" for r in results) else 0


def _version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def _template_tested_version() -> str:
    m = re.search(r'^tested_version\s*=\s*["\']([^"\']*)["\']', store.read_text(TEMPLATES / "room.toml"), re.M)
    return m.group(1) if m else ""


def _check_tools(res: _Results) -> None:
    py = sys.version.split()[0]
    res.add("OK" if sys.version_info >= MIN_PYTHON else "FAIL", "python", f"python {py}",
            "" if sys.version_info >= MIN_PYTHON else "Install Python 3.11 or newer, then start The Foreman with it",
            "" if sys.version_info >= MIN_PYTHON else LINKS["python"])
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=30,
                             **proc.no_window()).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    if not out:
        res.add("FAIL", "git", "git not found", "Install Git for Windows, then open a new terminal", LINKS["git"])
    elif _version_tuple(out) < MIN_GIT:
        res.add("WARN", "git", out, "Git 2.40 or newer is recommended: update Git for Windows", LINKS["git"])
    else:
        res.add("OK", "git", out)


def _check_agent(res: _Results, agent_cfg: dict) -> None:
    command = agent_cfg["command"]
    if not Path(command).exists():
        res.add("FAIL", "agent", f"agent command not found: {command}",
                "Install the Antigravity CLI (agy), or point the room's agent.command at agy.exe", LINKS["agent"])
        return
    try:
        version = agent.agent_version(agent_cfg)
    except RoomError as exc:
        res.add("FAIL", "agent", str(exc), "Run `agy --version` in a terminal to see why it fails", LINKS["agent"])
        return
    tested = agent_cfg.get("tested_version") or ""
    same = not tested or version == tested
    res.add("OK" if same else "WARN", "agent_version", f"agent {version}" + ("" if same else
            f" (tested with {tested}; rerun acceptance tests A1-A2)"),
            "" if same else "It probably works; rerun the acceptance tests in docs/ACCEPTANCE-TESTS.md to be sure")


def _room_uses_container(room: Room | None) -> bool:
    if room is None:
        return False
    cfg = room.config
    return bool(
        cfg["verify"]["inner_loop"]
        or (cfg["container"].get("image") or "").strip()
        or cfg["container"].get("services")
    )


def _check_docker(res: _Results, timeout: float = 8, *, container_enabled: bool | None = None) -> None:
    """Optional: Docker is needed only for the container verify loop."""
    docker = shutil.which("docker")
    if not docker:
        if container_enabled is True:
            res.add("WARN", "docker", "docker not found (needed for the container verify loop)",
                    "Install and start Docker Desktop, or set verify.inner_loop = 0", LINKS["docker"])
        else:
            res.add("INFO", "docker",
                    "docker (optional): not found; only needed for the container verify loop",
                    "Install Docker Desktop if you enable the container verify loop", LINKS["docker"])
        return
    try:
        r = subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL, **proc.no_window())
        version = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        version = ""
    if version:
        res.add("OK", "docker", f"docker engine {version} running")
    elif container_enabled is False:
        res.add("INFO", "docker",
                "docker (optional): installed, engine not running; only needed for the container verify loop",
                "Start Docker Desktop if you enable the container verify loop", LINKS["docker"])
    else:
        res.add("WARN", "docker", "docker is installed but its engine is not running",
                "Start Docker Desktop and wait until it says the engine is running", LINKS["docker"])


def machine_checks(agent_command: str | None = None, docker: bool = True, room: Room | None = None) -> list[dict]:
    """Checks for Python, Git, the agent binary and its version, and Docker (optional).
    When `room` is given, uses the room's agent config and tested_version; otherwise uses the template's."""
    res = _Results()
    _check_tools(res)
    if room is not None:
        if agent_command is None:
            agent_cfg = dict(room.config["agent"])
        else:
            agent_cfg = {
                "command": resolve_agent(agent_command),
                "args_prefix": [],
                "tested_version": room.config["agent"]["tested_version"],
            }
    else:
        cmd = DEFAULT_AGENT if agent_command is None else agent_command
        agent_cfg = {
            "command": resolve_agent(cmd),
            "args_prefix": [],
            "tested_version": _template_tested_version(),
        }
    _check_agent(res, agent_cfg)
    res.add("INFO", "agent_sign_in", "agy sign-in is not checked (every known check costs a model call)",
            "If agy has never run on this machine, run `agy` once in a terminal and sign in")
    if proc.antigravity_ide_running():
        res.add("INFO", "ide", "Antigravity IDE is running: keep its agent idle on a repo during dispatches")
    if docker:
        _check_docker(res, container_enabled=_room_uses_container(room))
    return res


SHIM_SUFFIXES = (".cmd", ".bat", ".ps1")


def sandbox_unreadable(commands: list[str]) -> list[tuple[str, str]]:
    """(program, path) for each verify program, or the `node` behind a script shim, that resolves under %APPDATA%
    (Roaming). The agy sandbox cannot read there (DESIGN F9), so such a command cannot start inside it."""
    roaming = os.environ.get("APPDATA", "")
    if not roaming:
        return []
    root = os.path.join(os.path.normcase(os.path.abspath(roaming)), "")
    names: list[str] = []
    for cmd in commands:
        text = cmd.strip()
        quote = text[:1] if text[:1] in ('"', "'") else ""
        first = text[1:].split(quote, 1)[0] if quote else text.split(" ", 1)[0]
        name = Path(first).stem.lower() if first else ""
        if name and name not in names:
            names.append(name)
    out = []
    for name in names:
        found = shutil.which(name)
        if found and Path(found).suffix.lower() in SHIM_SUFFIXES and "node" not in names:
            names.append("node")  # a script shim starts node, which must be readable too
        if found and os.path.normcase(os.path.abspath(found)).startswith(root):
            out.append((name, found))
    return out


def doctor_results(room_dir: Path) -> list[dict]:
    res = _Results()
    _check_tools(res)
    try:
        room = Room.open(room_dir)
        res.add("OK", "room", f"room.toml valid ({room_dir})")
    except RoomError as exc:
        res.add("FAIL", "room", str(exc), "Fix the reported key in room.toml (unknown keys are rejected)")
        return res
    cfg, repo = room.config, room.repo
    if not repo.is_dir() or not gitops.is_repo(repo):
        res.add("FAIL", "repo", f"repo is not a git repository: {repo}",
                "Point project.repo in room.toml at the project's git working copy")
    else:
        res.add("OK", "repo", f"repo {repo} (on {gitops.current_branch(repo) or 'a detached HEAD'})")
        base = cfg["project"]["base_branch"]
        ok = gitops.branch_exists(repo, base)
        res.add("OK" if ok else "FAIL", "base_branch", f"base branch {base}",
                "" if ok else "Set project.base_branch in room.toml to a branch that exists")
        dirty = gitops.dirty_entries(repo)
        res.add("OK" if not dirty else "WARN", "clean_tree", "working tree clean" if not dirty else
                f"working tree not clean ({len(dirty)}): {'; '.join(dirty[:5])} - dispatch will refuse",
                "" if not dirty else "Commit or stash your changes in the project before a dispatch")
        operation = gitops.operation_in_progress(repo)
        if operation:
            res.add("WARN", "git_operation", f"a git {operation} is in progress",
                    f"Finish or abort the {operation} in the project first")
    _check_agent(res, cfg["agent"])
    model = cfg["agent"]["permission_model"]
    try:
        s = agent.build_settings(store.read_text(room.dir / cfg["agent"]["settings_file"]), repo, [], [], model)
        res.add("OK", "settings", f"agent settings valid ({len(s['permissions']['allow'])} allow, "
                                  f"{len(s['permissions']['deny'])} deny rules)")
    except (OSError, RoomError) as exc:
        res.add("FAIL", "settings", f"agent settings: {exc}",
                f"Fix {cfg['agent']['settings_file']} in the room folder (it must be valid JSON)")
    if model == "sandbox":
        res.add("OK", "permission_model",
                "permission model: sandbox (every agent command stays in the sandbox; a bypass ends the round)")
    else:
        res.add("WARN", "permission_model",
                "permission model: allowlist (the agent can run allowed commands outside the sandbox, F17)",
                "Use agent.permission_model = \"sandbox\" unless you have a documented reason")
    room_run = cfg["verify"]["room_run"]
    res.add("OK" if room_run == "after_review" else "INFO", "room_run",
            f"verify.room_run: {room_run}" + (" (The Foreman runs agent code unsandboxed only after review)"
                                              if room_run == "after_review" else ""))
    isolated = cfg["agent"]["isolate_home"]
    exec_home = agent.executor_home(room.dir) if isolated else None
    user_ext = agent.extensions(Path.home() / ".gemini")
    if isolated:
        own = agent.extensions(exec_home / ".gemini")
        if own:
            res.add("FAIL", "agent_extensions", "the executor's agy home has extensions that would run in rounds: "
                    + ", ".join(own), f"Remove them from {exec_home} (dispatch refuses until then)")
        else:
            res.add("OK", "agent_extensions", f"executor runs with its own agy home ({exec_home}); "
                    f"{len(user_ext)} of your global agy extensions are not loaded")
    elif user_ext:
        res.add("WARN", "agent_extensions", "the executor loads your global agy extensions (they can run code "
                "outside the round's rules): " + ", ".join(user_ext[:8]) + (" ..." if len(user_ext) > 8 else ""),
                "Set agent.isolate_home = true in room.toml")
    grants = _antigravity_grants(repo, exec_home)
    if grants is None:
        res.add("OK", "grants", "no Antigravity project entry for this repo")
    elif grants:
        res.add("WARN", "grants", "Antigravity has saved permission grants for this repo; they widen headless runs: "
                + json.dumps(grants, ensure_ascii=False)[:200],
                "Remove the saved grants for this folder in the Antigravity app's permission settings")
    else:
        res.add("OK", "grants", "Antigravity project entry has no permission grants")
    if cfg["verify"]["inner_loop"]:
        ct = cfg["container"]
        res.add("OK" if container.pinned(ct["image"]) else "WARN", "container_image",
                f"inner loop: up to {cfg['verify']['inner_loop']} fixes per round in {ct['image']}",
                "" if container.pinned(ct["image"]) else "Pin container.image by digest (image@sha256:...) so the "
                "loop always runs the image you checked")
        if not shutil.which(ct["engine"]) and not Path(ct["engine"]).exists():
            res.add("FAIL", "container_engine", f"container engine not found: {ct['engine']}",
                    "Install and start Docker Desktop, or set verify.inner_loop = 0", LINKS["docker"])
    if model == "sandbox":
        unreadable = sandbox_unreadable(cfg["verify"]["always_commands"] + cfg["verify"]["default_commands"])
        if unreadable:
            where = ", ".join(f"{name} ({path})" for name, path in unreadable)
            if cfg["verify"]["inner_loop"]:
                res.add("INFO", "sandbox_programs", f"the executor cannot run these in its sandbox (under %APPDATA%): "
                        f"{where}; the inner loop runs the checks in the container")
            else:
                res.add("WARN", "sandbox_programs", f"the executor cannot run verify in its sandbox: {where} is "
                        "under %APPDATA%, which the agy sandbox cannot read (F9)",
                        "Turn on the inner loop (verify.inner_loop and [container]) or install Node outside "
                        "%APPDATA% (for example FNM_DIR on another drive)")
    if not cfg["verify"]["default_commands"] and not cfg["verify"]["always_commands"]:
        res.add("WARN", "verify_commands",
                "verify.default_commands is empty: tasks without `verify` get no verification",
                "Add the commands that prove work (e.g. your test command) to verify.default_commands")
    if proc.antigravity_ide_running():
        res.add("INFO", "ide", "Antigravity IDE is running: keep its agent idle on this repo during dispatches")
    if room.paused is not None:
        res.add("INFO", "paused", "room is paused")
    for problem in status_data(room)["problems"]:
        res.add("WARN", "problem", problem, "Ask your manager agent to check the room: its next room command recovers the round")
    return res


# ---------------------------------------------------------------- command table

def _new(room: Room, args: argparse.Namespace) -> list[str]:
    tid, path = lifecycle.new_task(room, args.title)
    return [f"{tid} created: {path}", f"edit task.md, then run: dispatch {tid} (as a background command)"]


def _rework(room: Room, args: argparse.Namespace) -> list[str]:
    path = lifecycle.rework(room, args.task, args.override_cap, args.cont, args.same_model)
    step = room.load_task(args.task).get("ladder")
    ladder_line = ([f"model ladder: {step['from'] or 'agy default'} -> {step['to']} ({step['reason']})"]
                   if step else [])
    if args.cont:
        return [f"{args.task} will continue the same executor conversation. {path} holds a default note "
                f"(add to it if needed), then run: dispatch {args.task}", *ladder_line]
    return [f"{args.task} is ready for rework: write {path}, then run: dispatch {args.task}", *ladder_line]


def _models(room: Room, args: argparse.Namespace) -> list[str]:
    models = lifecycle.refresh_models(room)
    return [f"{len(models)} models available (cached in the project state):", *[f"  {m}" for m in models]]


def _answer(room: Room, args: argparse.Namespace) -> list[str]:
    if (args.text is None) == (args.file is None):
        raise UsageError("answer needs the text or --file <path> (not both)")
    if args.file is not None:
        try:
            text = Path(args.file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise UsageError(f"cannot read {args.file}: {exc}") from None
    else:
        text = args.text
    path = lifecycle.answer(room, args.task, text)
    return [f"{args.task} answered ({path}); the next round continues the same executor conversation and does "
            f"not use a round of the cap. Run: dispatch {args.task}"]


def _lesson(room: Room, args: argparse.Namespace) -> list[str]:
    if args.action == "list":
        items = lessons.read(room.dir)
        return [f"{i}. {x}" for i, x in enumerate(items, 1)] or ["no lessons yet: lesson add \"<pitfall>\""]
    added, count = lessons.add(room.dir, args.text)
    if added:
        room.event("lesson_added", text=" ".join(args.text.split())[:300])
    return [("lesson added" if added else "that lesson is already there")
            + f"; {count} lesson(s) go into every prompt ({room.dir / lessons.FILE})"]


def _queue(room: Room, args: argparse.Namespace) -> list[str]:
    action = args.action
    target = (args.target or "").strip()
    if args.json and action != "list":
        raise UsageError("--json is only supported with `queue list`")
    if action == "list":
        if target:
            raise UsageError("`queue list` does not take a target argument")
        if args.json:
            return [json.dumps(queue.status_data(room), ensure_ascii=False, indent=2)]
        data = queue.status_data(room)
        lines = [f"autorun: {'on' if data['autorun'] else 'off'}"]
        if not data["items"]:
            lines.append("queue: empty")
        else:
            for i, item in enumerate(data["items"], 1):
                title = f" - {item['title']}" if item.get("title") else ""
                lines.append(f"{i}. {item['id']} ({item['status']}){title}")
        return lines
    if action == "autorun":
        mode = target.lower()
        if mode not in ("on", "off"):
            raise UsageError("`queue autorun` needs `on` or `off`")
        q = queue.set_auto(room, mode == "on")
        return [f"queue autorun: {'on' if q['autorun'] else 'off'}"]
    if not target:
        raise UsageError(f"`queue {action}` needs a task id (e.g. T-0001)")
    if action == "add":
        q, added = queue.add(room, target)
        return [f"{target} added to queue (position {q['tasks'].index(target) + 1})"
                if added else f"{target} is already in queue"]
    if action == "remove":
        q, removed = queue.remove(room, target)
        return [f"{target} removed from queue" if removed else f"{target} is not in queue"]
    if action == "up":
        q, moved = queue.move_up(room, target)
        return [f"{target} moved up to position {q['tasks'].index(target) + 1}"
                if moved else f"{target} is already first in queue"]
    q, moved = queue.move_down(room, target)
    return [f"{target} moved down to position {q['tasks'].index(target) + 1}"
            if moved else f"{target} is already last in queue"]


def _agent_version(room: Room, args: argparse.Namespace) -> list[str]:
    acfg = room.config["agent"]
    if not Path(acfg["command"]).exists() and not shutil.which(acfg["command"]):
        raise ConfigError(f"agent command not found: {acfg['command']}")
    installed = agent.agent_version(acfg)
    tested = acfg["tested_version"]
    if not args.accept:
        lines = [
            f"installed: {installed or '-'}",
            f"tested_version: {tested or '-'}",
        ]
        if tested and installed and installed != tested:
            lines.append("status: changed (run `agent-version --accept` to accept)")
        else:
            lines.append("status: matches")
        return lines
    if not installed:
        raise ConfigError("agent command reported an empty version")
    with lifecycle.locked(room, "agent-version --accept"):
        roomtoml_edit.set_values(room.dir / "room.toml", {"agent.tested_version": installed})
        st = room.load_state()
        st["notified_agent_version"] = None
        room.save_state(st)
        room.event("agent_version_accepted", version=installed, previous=tested)
    return [f"accepted agent version {installed} (was {tested or 'unset'}); updated {room.dir / 'room.toml'}"]


COMMANDS = {
    "status": cmd_status,
    "show": cmd_show,
    "receipt": lambda room, a: receipt.build(room, a.task).rstrip("\n").splitlines(),
    "report": lambda room, a: report.build(room, a.task, a.round),
    "new": _new,
    "dispatch": lambda room, a: dispatch.dispatch(room, a.task, a.allow_mentioned, a.ignore_mentioned),
    "verify": lambda room, a: lifecycle.manual_verify(room, a.task, a.owner_edit),
    "rework": _rework,
    "models": _models,
    "answer": _answer,
    "rewind": lambda room, a: rewind.rewind(room, a.task, a.round, a.override_cap),
    "accept": lambda room, a: lifecycle.accept(room, a.task, a.message, a.skip_verify_gate),
    "reject": lambda room, a: lifecycle.reject(room, a.task, a.reason, a.stash_leftovers),
    "mark-merged": lambda room, a: lifecycle.mark_merged(room, a.task, a.commit, a.reason),
    "stop": lambda room, a: lifecycle.stop(room, a.reason),
    "pause": lambda room, a: lifecycle.pause(room, a.reason),
    "unpause": lambda room, a: lifecycle.unpause(room),
    "lesson": _lesson,
    "queue": _queue,
    "agent-version": _agent_version,
}
