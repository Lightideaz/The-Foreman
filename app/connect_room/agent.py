"""Everything specific to the agy CLI: permission settings, prompt, argv, environment,
event-stream parsing and result validation (facts F1-F16 in DESIGN.md)."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from . import gitops, proc, reqmap, tools
from .config import EFFORTS
from .errors import ConfigError

STREAM_FORMAT = "stream-json"
WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content",
               "multi_replace_file_content", "sed_file", "notebook_edit"}
# Tools that hand work to other agents, workflows or later runs. Their actions are not in the stream (F20),
# and agy has no permission rule kind that matches them by tool name (F27), so they are detected, not denied.
FAN_OUT_TOOLS = {"subagent", "define_subagent", "invoke_subagent", "manage_subagents", "browser_subagent",
                 "run_workflow", "send_message", "manage_inbox", "schedule"}
RESULT_STATUSES = ("DONE", "BLOCKED", "FAILED", "NEEDS_INPUT")
MAX_QUESTIONS = 5
MAX_QUESTION_CHARS = 500
QUESTIONS_START = "<!-- questions:start -->"
QUESTIONS_END = "<!-- questions:end -->"
OUTCOMES = ("passed", "failed", "denied", "not_run")
REQUIRED_KEYS = ("status", "summary", "files_changed", "commands_run", "questions", "open_issues")

_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|\bquota\b|\b429\b|rate[ -]?limit|too many requests", re.I)
_AUTH_RE = re.compile(r"Authentication required|Please visit the URL to log in|Waiting for authentication", re.I)
_FLAG_ERR_RE = re.compile(r"(--[a-z][a-z-]*)\s+(?:is\s+|are\s+)?not\s+supported|conflicts?\s+with\s+(--[a-z][a-z-]*)|"
                          r"unknown\s+(?:flag|option)\W+(--[a-z][a-z-]*)", re.I)
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_ANSI_RE = re.compile(r"\[[0-9;]*[A-Za-z]")
_MODEL_HEADER_WORDS = frozenset({"id", "model", "models", "name", "description", "status", "available",
                                 "default", "provider"})
# agy rejects --effort for these model families (seen in real use); other families still get it
NO_EFFORT_FAMILIES = ("claude", "gpt")
MODELS_TIMEOUT_S = 30
_EXIT_RE = re.compile(r"Command exited with code (-?\d+)")
_RE2_SPECIAL = set("\\.+*?()|[]{}^$")


# ---------------------------------------------------------------- permissions and prompt

def re2_escape(text: str) -> str:
    """Escape only RE2 metacharacters (Python's re.escape also escapes spaces, which RE2 rejects)."""
    return "".join("\\" + c if c in _RE2_SPECIAL else c for c in text)


def exact_rule(command: str) -> str:
    return f"command(regex:^{re2_escape(command.strip())}$)"


def locked_deny_rules(repo: Path, locked: list[str]) -> list[str]:
    """Deny rules that stop the executor writing each locked (manager-owned) file."""
    root = Path(repo).resolve().as_posix()
    return [f"{tool}({root}/{path})" for path in locked for tool in ("write_file", "edit_file")]


def build_settings(base_text: str, repo: Path, verify_cmds: list[str], extra_allow: list[str],
                   model: str = "sandbox", locked: list[str] | None = None) -> dict:
    repo_posix = json.dumps(Path(repo).resolve().as_posix())[1:-1]
    try:
        settings = json.loads(base_text.replace("{REPO}", repo_posix))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"agent settings file is not valid JSON: {exc}") from None
    perms = settings.setdefault("permissions", {})
    if not isinstance(perms, dict):
        raise ConfigError("agent settings: permissions must be an object")
    allow = perms.setdefault("allow", [])
    perms.setdefault("deny", [])
    if not isinstance(allow, list) or not isinstance(perms["deny"], list):
        raise ConfigError("agent settings: permissions.allow and permissions.deny must be lists")
    for rule in locked_deny_rules(repo, locked or []):
        if rule not in perms["deny"]:
            perms["deny"].append(rule)
    if model == "sandbox":
        # Any matching allow rule also approves running that command outside the sandbox (F17),
        # so the sandbox model keeps no command allow rules at all.
        bad = [r for r in extra_allow if r.startswith("command(")]
        if bad:
            raise ConfigError("extra_allow command rules are not allowed in the sandbox model (an allow rule "
                              f"lets the agent run that command outside the sandbox): {', '.join(bad)}")
        perms["allow"] = [r for r in allow if not r.startswith("command(")] + [
            r for r in extra_allow if r not in allow]
        settings["toolPermission"] = "proceed-in-sandbox"
        return settings
    for rule in [exact_rule(c) for c in verify_cmds] + list(extra_allow):
        if rule not in allow:
            allow.append(rule)
    return settings


def denied_commands(deny_rules: list[str], commands: list[str]) -> list[tuple[str, str]]:
    """(command, rule) for each command that a `command(regex:...)` deny rule refuses, so the
    executor would be told to run a check it cannot run. Rules Python cannot compile are skipped."""
    out: list[tuple[str, str]] = []
    for cmd in commands:
        for rule in deny_rules:
            m = re.fullmatch(r"command\(regex:(.*)\)", str(rule), re.S)
            if not m:
                continue
            try:
                hit = re.search(m.group(1), cmd.strip())
            except re.error:
                continue
            if hit:
                out.append((cmd, rule))
                break
    return out


def _unescape_exact(pattern: str) -> str | None:
    """The literal command behind ^escaped$, or None if the pattern is a real regex."""
    if len(pattern) < 2 or not (pattern.startswith("^") and pattern.endswith("$")):
        return None
    body, out, i = pattern[1:-1], [], 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body) and body[i + 1] in _RE2_SPECIAL:
            out.append(body[i + 1])
            i += 2
            continue
        if c in _RE2_SPECIAL:
            return None
        out.append(c)
        i += 1
    return "".join(out)


def describe_rule(rule: str) -> str:
    m = re.fullmatch(r"command\((.*)\)", rule, re.S)
    if not m:
        return rule
    inner = m.group(1)
    if not inner.startswith("regex:"):
        return inner
    pattern = inner[len("regex:"):]
    literal = _unescape_exact(pattern)
    return literal if literal is not None else f"any command matching the regular expression {pattern}"


SANDBOX_COMMANDS_TEXT = [
    "  - Any command, but only inside the sandbox (no network, no access to the user profile).",
    "  - Commands on the deny list are refused.",
    "  - Never run anything outside the sandbox: any attempt ends your run without a result.",
    "  - If a command fails because of the sandbox (for example EPERM), do not retry it outside;",
    "    report it as not_run with the error and carry on.",
]
MAX_CONTEXT_CHARS = 8000


def _norm_rel_path(raw: str) -> str:
    p = raw.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def read_context_files(repo: Path, paths: list[str] | None, ref: str | None = None) -> list[tuple[str, str]]:
    """Read existing repo-relative project instruction files; missing or unsafe paths are skipped silently.

    When `ref` is given, read each file from that git commit (`git show <ref>:<path>`) instead of the working tree.
    """
    if not paths or not repo.is_dir():
        return []
    repo_root = repo.resolve()
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            continue
        stripped = raw.strip()
        rel = _norm_rel_path(stripped)
        if not rel or rel in seen or re.match(r"^([A-Za-z]:|[\\/])", stripped) or ".." in re.split(r"[\\/]", stripped):
            continue
        seen.add(rel)
        try:
            candidate = (repo_root / rel).resolve()
            candidate.relative_to(repo_root)
        except (OSError, ValueError):
            continue
        if ref:
            try:
                r = gitops.run(repo, "show", f"{ref}:{rel}", check=False)
            except gitops.GitError:
                continue
            if r.returncode != 0:
                continue
            if r.stdout.startswith(f"tree {ref}:{rel}"):
                kind = gitops.run(repo, "cat-file", "-t", f"{ref}:{rel}", check=False)
                if kind.returncode != 0 or kind.stdout.strip() != "blob":
                    continue
            text = r.stdout.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()
        else:
            if not candidate.is_file():
                continue
            try:
                text = (candidate.read_bytes().decode("utf-8", "replace")
                        .replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip())
            except OSError:
                continue
        if text:
            items.append((rel, text))
    return items


def format_context_files(items: list[tuple[str, str]] | dict[str, str] | None,
                         max_chars: int = MAX_CONTEXT_CHARS) -> str:
    """Render project instruction files under '## Project instructions (<file>)', capped at max_chars."""
    if not items:
        return ""
    pairs = list(items.items()) if isinstance(items, dict) else list(items)
    clean: list[tuple[str, str]] = []
    for path, content in pairs:
        if not isinstance(path, str) or not isinstance(content, str):
            continue
        rel = _norm_rel_path(path)
        body = content.lstrip("\ufeff").strip()
        if rel and body:
            clean.append((rel, body))
    if not clean or max_chars <= 0:
        return ""
    note = f"[trimmed: project instructions capped at {max_chars} chars]"
    sections: list[str] = []
    used = 0
    for path, body in clean:
        header = f"## Project instructions ({path})\n\n"
        sep = "\n\n" if sections else ""
        remaining = max_chars - used - len(sep)
        full = header + body
        if len(full) <= remaining:
            sections.append(full)
            used += len(sep) + len(full)
            continue
        avail_for_body = remaining - len(header) - 2 - len(note)
        if avail_for_body > 0:
            sections.append(header + body[:avail_for_body].rstrip() + "\n\n" + note)
        elif sections:
            extra = "\n\n" + note
            last = sections[-1]
            if used + len(extra) > max_chars:
                cut = (used + len(extra)) - max_chars
                last = last[:-cut].rstrip() if cut < len(last) else ""
            sections[-1] = (last + extra) if last else note[:max_chars]
        else:
            sections.append((header + note)[:max_chars])
        break
    return "\n\n".join(sections)


def build_prompt(preamble: str, tid: str, round_no: int, branch: str, meta: dict, body: str,
                 verify_cmds: list[str], allow_rules: list[str], feedback: str | None = None,
                 previous: str | None = None, model: str = "sandbox", fan_out: bool = False,
                 continuation: dict | None = None, lessons: list[str] | None = None,
                 requirement_ids: list[str] | None = None, denied_tools: list[str] | None = None,
                 context_files: list[tuple[str, str]] | dict[str, str] | None = None,
                 self_verify_minutes: int = 10, answers: str | None = None, task_title: str = "",
                 questions_enabled: bool = True, locked: list[str] | None = None,
                 denied_checks: list[str] | None = None, startup_snapshot: str = "") -> str:
    preamble = apply_questions_rule(preamble, questions_enabled)
    allowed = meta.get("allowed_paths") or []
    lines = [
        "## Task metadata",
        f"- Task id: {tid}",
        f"- Round: {round_no}",
        f"- Branch: {branch} (The Foreman manages git; never run git write commands)",
        "- Allowed paths: " + (", ".join(allowed) if allowed else "(not restricted; change only what the task needs)"),
        "- Verification commands (run after your last edit):",
    ]
    lines += [f"  - {c}" for c in verify_cmds] if verify_cmds else ["  - (none)"]
    if denied_checks:
        lines.append("- Checks the room rules deny you (do not try them; The Foreman runs them after your "
                     "round and reports the result): " + "; ".join(denied_checks))
    if locked:
        lines.append("- Locked files (manager tests: read, do not edit; edits are denied and flagged): "
                     + ", ".join(locked))
    if self_verify_minutes == 0:
        lines.append("- Self-verify: do not run verify commands yourself; report them as not_run. "
                     "The room re-runs verify on the host.")
    elif self_verify_minutes > 0 and verify_cmds:
        unit = "minute" if self_verify_minutes == 1 else "minutes"
        lines.append(f"- Self-verify: run each verify command at most once; if one runs longer than "
                     f"{self_verify_minutes} {unit}, stop waiting, list it under open_issues and "
                     "finish, because the room re-runs verify on the host.")
    if denied_tools:
        lines.append(tools.prompt_line(denied_tools))
    if requirement_ids:
        lines.append(reqmap.prompt_line(requirement_ids))
    if fan_out:
        lines.append("- Subagents and workflows: allowed by this room (say in your summary what each one did)")
    if model == "sandbox":
        lines.append("- Commands you may run (one at a time):")
        lines += SANDBOX_COMMANDS_TEXT
    else:
        lines.append("- Commands you may run (exactly as written, one at a time; anything else ends your run):")
        lines += [f"  - {describe_rule(r)}" for r in allow_rules] if allow_rules else ["  - (none)"]
    if continuation and continuation.get("kind") == "answer" and answers is not None:
        # The conversation already holds the preamble and the task: send the answers and a one-line reminder.
        head = (f"## Answers to your questions\n\nThis is the same task ({tid}"
                + (f": {task_title}" if task_title else "")
                + f"). Your questions from round {continuation['of_round']} are answered in the data block below. "
                "Continue the task from where you stopped; the rules from the start of this conversation still apply.")
        parts = [head, fenced_answer(answers), "\n".join(lines)]
    elif continuation:
        # The same conversation already holds the preamble and the task: send only what is new.
        head = (f"## Continue task {tid}\n\nRound {continuation['of_round']} stopped before you finished "
                f"({continuation['reason']}). The Foreman saved your partial work; it is in the working tree "
                "as you left it. Continue the same task from where you stopped. The rules from the start of "
                "this conversation still apply.")
        parts = [head, "\n".join(lines)]
    else:
        parts = [preamble.strip(), "\n".join(lines), "## Task\n\n" + body.strip()]
    if lessons:  # also on a continuation: a lesson may have been added since the round started
        parts.append("## Known pitfalls in this project (from earlier tasks; avoid them)\n\n"
                     + "\n".join(f"- {x}" for x in lessons))
    if startup_snapshot and not continuation:
        parts.append("## Repository snapshot (by The Foreman; use it instead of exploring)\n\n" + startup_snapshot)
    if context_files and not continuation:
        ctx_block = format_context_files(context_files)
        if ctx_block:
            parts.append(ctx_block)
    if previous:
        parts.append("## Previous round (facts recorded by The Foreman)\n\n" + previous.strip())
    if feedback:
        parts.append("## Feedback from Claude for this round\n\n" + feedback.strip())
    return "\n\n".join(parts) + "\n"


def fenced_answer(text: str) -> str:
    """The manager's answer inside a fenced block that its own content cannot close."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text.strip()}\n{fence}"


def apply_questions_rule(preamble: str, enabled: bool) -> str:
    """Keep the optional NEEDS_INPUT rule (between the questions markers) or drop it; the markers never reach the prompt."""
    start, end = preamble.find(QUESTIONS_START), preamble.find(QUESTIONS_END)
    if start < 0 or end < start:
        return preamble
    tail = preamble[end + len(QUESTIONS_END):].lstrip("\n")
    if not enabled:
        return preamble[:start].rstrip() + "\n" + tail
    inner = preamble[start + len(QUESTIONS_START):end].strip("\n")
    return preamble[:start] + inner + "\n" + tail


def _fmt_minutes(minutes: float) -> str:
    return str(int(minutes)) if float(minutes).is_integer() else f"{minutes:g}"


def model_level(model: str) -> str:
    """The effort level a `<family>-<level>` model name carries (empty when the name has none)."""
    level = (model or "").rsplit("-", 1)[-1].lower()
    return level if "-" in (model or "") and level in EFFORTS else ""


def argv_effort(model: str, effort: str) -> str:
    """The value to send as --effort, or empty to send none. A model named `<family>-<level>` takes its effort
    from its name, and agy rejects the flag for the claude and gpt families."""
    if not effort or not model:
        return effort or ""
    if model_level(model) or model.split("-", 1)[0].lower() in NO_EFFORT_FAMILIES:
        return ""
    return effort


def build_argv(agent_cfg: dict, prompt: str, schema_path: Path, settings_path: Path,
               timeout_minutes: float, conversation: str | None = None) -> list[str]:
    argv = [agent_cfg["command"], *agent_cfg["args_prefix"], "-p", prompt,
            "--output-format", STREAM_FORMAT, "--mode", agent_cfg["mode"],
            "--json-schema", str(schema_path), "--settings", str(settings_path),
            "--print-timeout", f"{_fmt_minutes(timeout_minutes)}m"]
    if agent_cfg["sandbox"]:
        argv.append("--sandbox")
    if agent_cfg["model"]:
        argv += ["--model", agent_cfg["model"]]
    effort = argv_effort(agent_cfg["model"], agent_cfg["effort"])
    if effort:
        argv += ["--effort", effort]
    if not agent_cfg.get("slash_commands"):
        argv.append("--disable-slash-commands")  # /teamwork, /swarm and skills expand in print mode (F18)
    if conversation:
        argv += ["--conversation", conversation]
    return argv


def agent_env(base: dict[str, str], scrub: list[str], passthrough: list[str]) -> dict[str, str]:
    keep = {p.upper() for p in passthrough}
    patterns = [p.upper() for p in scrub]
    return {k: v for k, v in base.items()
            if k.upper() in keep or not any(fnmatch.fnmatchcase(k.upper(), p) for p in patterns)}


# ---------------------------------------------------------------- executor home (isolation from global agy config)

HOME_DIR = "agy-home"


def executor_home(room_dir: Path) -> Path:
    """The executor's own agy home: per project, stable across rounds so a conversation can continue."""
    return Path(room_dir) / HOME_DIR


def isolated_env(env: dict[str, str], home: Path) -> dict[str, str]:
    """agy reads ~/.gemini from the user profile; point it at the executor home. Sign-in stays in the OS
    credential store, so it still works, but the user's plugins, MCP servers and hooks are not loaded."""
    home.mkdir(parents=True, exist_ok=True)
    out = dict(env)
    out["USERPROFILE"] = out["HOME"] = str(home.resolve())
    return out


def extensions(gemini_dir: Path) -> list[str]:
    """Plugins, MCP servers and hook files agy would load from a `.gemini` folder (they can run code)."""
    config = Path(gemini_dir) / "config"
    found: list[str] = []
    plugins = config / "plugins"
    if plugins.is_dir():
        found += [f"plugin {p.name}" for p in sorted(plugins.iterdir()) if p.is_dir()]
    try:
        servers = json.loads((config / "mcp_config.json").read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        servers = {}
    if isinstance(servers, dict):
        found += [f"MCP server {name}" for name in sorted(servers)]
    if config.is_dir():  # user-level hook files (a plugin's own hooks are covered by "plugin <name>")
        hooks = [config / "hooks.json", *config.glob("*/hooks.json")]
        found += [f"hooks {h.relative_to(config).as_posix()}" for h in sorted(set(hooks))
                  if h.is_file() and h.parent.name not in ("plugins", "node_modules")]
    return found


def agent_version(agent_cfg: dict, timeout: float = 60) -> str:
    try:
        r = subprocess.run([agent_cfg["command"], *agent_cfg["args_prefix"], "--version"],
                           capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **proc.no_window())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"agent command failed to report its version: {exc}") from None
    text = r.stdout.decode("utf-8", "replace").strip()
    return text.splitlines()[0].strip() if text else ""


def parse_models(text: str) -> list[str]:
    """Model ids from `agy models` output: one id per line, extra columns, bullets and a header are tolerated."""
    out: list[str] = []
    for raw in _ANSI_RE.sub("", text or "").splitlines():
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", raw.strip()).strip()
        if not line or line.endswith(":") or set(line) <= set("-=_*|+"):
            continue
        token = re.split(r"[\s,|]+", line, maxsplit=1)[0].strip("`'\"")
        if token and token.lower() not in _MODEL_HEADER_WORDS and _MODEL_ID_RE.match(token) and token not in out:
            out.append(token)
    return out


def list_models(agent_cfg: dict, timeout: float = MODELS_TIMEOUT_S) -> list[str]:
    """Run `agy models` (stdin closed) and return the available model ids."""
    try:
        r = subprocess.run([agent_cfg["command"], *agent_cfg["args_prefix"], "models"],
                           capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **proc.no_window())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"`agy models` failed: {exc}") from None
    text = r.stdout.decode("utf-8", "replace")
    if r.returncode != 0:
        detail = (r.stderr.decode("utf-8", "replace").strip() or text.strip())[:200]
        raise ConfigError(f"`agy models` exited with code {r.returncode}: {detail}")
    models = parse_models(text)
    if not models:
        raise ConfigError("`agy models` listed no models")
    return models


# ---------------------------------------------------------------- stream parsing

def _refusal_kind(message: str) -> str | None:
    if "deny rule" in message:
        return "rule"   # explicit deny: the agent continues (F3)
    if "denied permission" in message:
        return "ask"    # no matching rule: headless auto-deny ends the run (F2)
    return None


def rel_to_repo(path: str, repo: Path) -> str:
    if not path:
        return path
    try:
        p, r = os.path.abspath(path), os.path.abspath(repo)
        if os.path.normcase(p) == os.path.normcase(r) or os.path.normcase(p).startswith(os.path.normcase(r) + os.sep):
            return os.path.relpath(p, r).replace("\\", "/")
    except ValueError:
        pass
    return path.replace("\\", "/")


def parse_stream(text: str, repo: Path) -> dict:
    events, bad_lines = [], 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad_lines += 1
            continue
        if isinstance(obj, dict):
            events.append(obj)

    init, result, conversation = {}, None, None
    steps: dict[int, dict] = {}
    fan_steps: dict[int, dict] = {}
    tools_used: set[str] = set()
    for e in events:
        conversation = conversation or e.get("conversation_id")
        if e.get("event") == "init":
            init = e.get("init") or {}
        elif e.get("event") == "result":
            result = e.get("result") or {}
        upd = e.get("step_update")
        if not (isinstance(upd, dict) and isinstance(upd.get("step_index"), int)):
            continue
        if upd.get("step_type") == "tool":
            steps[upd["step_index"]] = upd  # the last update of a step carries its final state
        if upd.get("tool_name"):
            tools_used.add(str(upd["tool_name"]))
        if upd.get("step_type") == "subagent" or upd.get("tool_name") in FAN_OUT_TOOLS:
            fan_steps[upd["step_index"]] = upd  # invoke_subagent is a "subagent" step, not a tool step

    commands, written, refused = [], [], []
    fan_out = [{"step": i, "tool": s.get("tool_name") or s.get("step_type"), "state": s.get("state")}
               for i, s in sorted(fan_steps.items())]
    last_write_step, last_error = -1, None
    for idx in sorted(steps):
        s = steps[idx]
        info = s.get("tool_info") or {}
        name = s.get("tool_name") or info.get("name") or ""
        params = info.get("parameters") or {}
        state = s.get("state")
        message = str((info.get("error") or {}).get("message") or "")
        kind = _refusal_kind(message)
        if name == "run_command":
            target = str(params.get("CommandLine") or "")
        else:
            target = rel_to_repo(str(params.get("Path") or params.get("TargetFile")
                                     or params.get("AbsolutePath") or ""), repo)
        if state == "ERROR":
            last_error = {"tool": name, "target": target, "message": message[:300]}
        if kind:
            refused.append({"step": idx, "tool": name, "target": target, "kind": kind, "message": message[:300]})
        if name == "run_command":
            entry: dict[str, Any] = {"step": idx, "command": target, "state": state, "exit_code": None}
            if state == "DONE":
                output = str(info.get("output") or "")
                m = _EXIT_RE.search(output)
                if m:
                    entry["exit_code"] = int(m.group(1))
                else:
                    entry["note"] = output[:300]  # DONE without an exit code is a failure (F10)
            elif kind:
                entry["state"] = "DENIED_BY_RULE" if kind == "rule" else "DENIED_ASK"
            else:
                entry["error"] = message[:300]
            commands.append(entry)
        elif name in WRITE_TOOLS and state == "DONE":
            if target not in written:
                written.append(target)
            last_write_step = idx

    structured = (result or {}).get("structured_output")
    denied = (result or {}).get("denied_actions") or []
    aborted_on = None
    if result is not None and not structured and denied:
        asks = [r for r in refused if r["kind"] == "ask"]
        source = asks[-1] if asks else last_error
        aborted_on = ({"tool": source["tool"], "target": source["target"]} if source
                      else {"tool": str(denied[-1].get("action", "?")), "target": "?"})
    return {
        "init": init, "result": result, "conversation_id": conversation, "bad_lines": bad_lines,
        "tools_used": sorted(tools_used),
        "commands": commands, "files_written": written, "last_write_step": last_write_step,
        "refused": refused, "denied_actions": denied, "aborted_on": aborted_on, "fan_out": fan_out,
    }


def auth_required(stderr_text: str) -> bool:
    """Return True if agy stderr prints an interactive authentication prompt."""
    return bool(stderr_text and _AUTH_RE.search(stderr_text))


def flag_error(stderr_text: str, parsed: dict, exit_code: int | None) -> str | None:
    """The flag (like `--effort`) that agy rejected in a failed launch, else None."""
    if exit_code in (0, None):
        return None
    envelope = (parsed or {}).get("result") or {}
    texts = [stderr_text[-4000:], json.dumps(envelope.get("error"), ensure_ascii=False) if envelope.get("error") else ""]
    for text in texts:
        m = _FLAG_ERR_RE.search(text or "")
        if m:
            return next(g for g in m.groups() if g).lower()
    return None


def quota_exhausted(parsed: dict, stderr_text: str, exit_code: int | None) -> str | None:
    """The quota or rate-limit message of a run that produced no usable answer, else None.
    Only failed runs are examined, so a task that merely mentions quotas never matches."""
    envelope = parsed["result"] or {}
    failed = (exit_code not in (0, None) or parsed["result"] is None or bool(envelope.get("error"))
              or envelope.get("status") not in (None, "SUCCESS") or not envelope.get("structured_output"))
    if not failed:
        return None
    texts = [stderr_text[-4000:], json.dumps(envelope.get("error"), ensure_ascii=False) if envelope.get("error") else ""]
    if not envelope.get("structured_output"):
        texts.append(str(envelope.get("response") or "")[:4000])
    for text in texts:
        m = _QUOTA_RE.search(text or "")
        if m:
            line = next((ln for ln in text.splitlines() if m.group(0) in ln), m.group(0))
            return line.strip()[:300]
    return None


# ---------------------------------------------------------------- result contract

def validate_result(obj: Any) -> list[str]:
    if not isinstance(obj, dict):
        return ["the result is not a JSON object"]
    problems = [f"unexpected key {k!r}" for k in obj
                if k not in REQUIRED_KEYS and k not in ("blocked_reason", "requirement_map")]
    problems += [f"missing key {k!r}" for k in REQUIRED_KEYS if k not in obj]
    if obj.get("status") not in RESULT_STATUSES:
        problems.append("status must be DONE, BLOCKED, FAILED or NEEDS_INPUT")
    if not isinstance(obj.get("summary", ""), str):
        problems.append("summary must be a string")
    for item in obj.get("files_changed", []) if isinstance(obj.get("files_changed"), list) else [None]:
        if not (isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("change"), str)):
            problems.append("files_changed entries need string path and change")
            break
    for item in obj.get("commands_run", []) if isinstance(obj.get("commands_run"), list) else [None]:
        if not (isinstance(item, dict) and isinstance(item.get("command"), str)
                and item.get("outcome") in OUTCOMES and isinstance(item.get("note", ""), str)):
            problems.append("commands_run entries need a command and an outcome of passed/failed/denied/not_run")
            break
    for key in ("questions", "open_issues"):
        value = obj.get(key, [])
        if not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
            problems.append(f"{key} must be a list of strings")
    rmap = obj.get("requirement_map", [])
    if not (isinstance(rmap, list) and all(
            isinstance(e, dict) and isinstance(e.get("id"), str)
            and all(isinstance(e.get(k), list) and all(isinstance(x, str) for x in e.get(k)) for k in ("files", "tests"))
            for e in rmap)):
        problems.append("requirement_map entries need an id and lists of files and tests")
    if obj.get("status") == "NEEDS_INPUT":
        qs = obj.get("questions")
        if isinstance(qs, list) and all(isinstance(x, str) for x in qs):
            if not 1 <= len(qs) <= MAX_QUESTIONS:
                problems.append(f"status NEEDS_INPUT needs 1 to {MAX_QUESTIONS} questions")
            elif any(not x.strip() or len(x) > MAX_QUESTION_CHARS for x in qs):
                problems.append(f"each question must be 1 to {MAX_QUESTION_CHARS} characters")
    if obj.get("status") == "BLOCKED" and not str(obj.get("blocked_reason", "")).strip():
        problems.append("status BLOCKED needs blocked_reason")
    return problems


def extract_result(parsed: dict) -> dict:
    """Status VALID / INVALID / MISSING plus the data, raw text and validation problems."""
    result = parsed["result"]
    if result is None:
        return {"status": "MISSING", "data": None, "raw": "", "problems": ["no result event in the stream"]}
    obj = result.get("structured_output")
    raw = str(result.get("response") or "")
    if obj is None and raw.strip():
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return {"status": "INVALID", "data": None, "raw": raw, "problems": ["the answer is not JSON"]}
    if obj is None:
        return {"status": "MISSING", "data": None, "raw": raw, "problems": ["no structured output"]}
    problems = validate_result(obj)
    return {"status": "INVALID" if problems else "VALID", "data": obj if isinstance(obj, dict) else None,
            "raw": raw, "problems": problems}
