"""Task wizard: validation, TOML-escaped task.md rendering, and tracked-file listing."""
from __future__ import annotations

import math
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from connect_room import config
from connect_room.errors import ConfigError

from .commands import InvalidInput

MAX_TITLE = 300
MAX_TEXT_BLOCK = 16000
MAX_PATH = 500
MAX_REQ = 2000
MAX_ITEMS = 100

_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_REQ_PREFIX = re.compile(r"^R\d+\s*[.:)]\s*", re.IGNORECASE)

STANDARD_RULES: tuple[str, ...] = (
    "Write complete files; never use placeholders such as `...`, `TODO`, or \"rest of the code\".",
    "Do not run any git write commands (add, commit, push, checkout, reset, rebase, merge, stash, clean).",
    "Do not modify files outside `allowed_paths`.",
    "Run only the verification commands listed in the front matter (or the project defaults), once after your final edit.",
    "Map each requirement (`R1`, `R2`, ...) in `requirement_map` to the files that implement it and the exact test names that prove it.",
)


def toml_escape(value: str) -> str:
    """Format a string as a double-quoted TOML basic string with full escaping."""
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(toml_escape(item) for item in items) + "]"


def _clean_single_line(value: object, what: str, limit: int = MAX_TITLE, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{what} must be text")
    cleaned = value.strip()
    if any(ch in cleaned for ch in "\r\n\x00"):
        raise InvalidInput(f"{what} must be a single line without control characters")
    if not cleaned:
        if allow_empty:
            return ""
        raise InvalidInput(f"{what} is required")
    if len(cleaned) > limit:
        raise InvalidInput(f"{what} must be at most {limit} characters")
    return cleaned


def _clean_block(value: object, what: str, limit: int = MAX_TEXT_BLOCK, required: bool = False) -> str:
    if value is None:
        if required:
            raise InvalidInput(f"{what} is required")
        return ""
    if not isinstance(value, str):
        raise InvalidInput(f"{what} must be text")
    if "\x00" in value:
        raise InvalidInput(f"{what} must not contain NUL bytes")
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if required and not cleaned:
        raise InvalidInput(f"{what} is required")
    if len(cleaned) > limit:
        raise InvalidInput(f"{what} must be at most {limit} characters")
    return cleaned


def validate_repo_path(value: object) -> str:
    """Validate and normalize a relative repository path (no drive, no leading slash, no '..')."""
    raw = _clean_single_line(value, "allowed path", limit=MAX_PATH)
    if _DRIVE_PREFIX.match(raw) or raw.startswith(("/", "\\")):
        raise InvalidInput(f"allowed path must be relative to the repository: {raw}")
    parts = re.split(r"[\\/]", raw)
    if ".." in parts:
        raise InvalidInput(f"allowed path must not contain '..': {raw}")
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm == ".":
        raise InvalidInput(f"allowed path is invalid: {raw}")
    if norm.startswith("/"):
        raise InvalidInput(f"allowed path must be relative to the repository: {raw}")
    return norm


def _validate_allowed_paths(raw: object) -> list[str]:
    if not isinstance(raw, list):
        raise InvalidInput("allowed_paths must be a list of relative paths")
    if len(raw) > MAX_ITEMS:
        raise InvalidInput(f"allowed_paths must have at most {MAX_ITEMS} entries")
    paths: list[str] = []
    for item in raw:
        norm = validate_repo_path(item)
        if norm not in paths:
            paths.append(norm)
    if not paths:
        raise InvalidInput("at least one allowed path is required")
    return paths


def _validate_requirements(raw: object) -> list[str]:
    if not isinstance(raw, list):
        raise InvalidInput("requirements must be a list")
    if len(raw) > MAX_ITEMS:
        raise InvalidInput(f"requirements must have at most {MAX_ITEMS} entries")
    reqs: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise InvalidInput("each requirement must be text")
        if "\x00" in item:
            raise InvalidInput("requirement must not contain NUL bytes")
        text = re.sub(r"\s*\r?\n\s*", " ", item).strip()
        text = _REQ_PREFIX.sub("", text).strip()
        if not text:
            continue
        if len(text) > MAX_REQ:
            raise InvalidInput(f"each requirement must be at most {MAX_REQ} characters")
        reqs.append(text)
    if not reqs:
        raise InvalidInput("at least one requirement is required")
    return reqs


def _validate_verify(raw: object) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise InvalidInput("verify must be a list of commands")
    if len(raw) > MAX_ITEMS:
        raise InvalidInput(f"verify must have at most {MAX_ITEMS} commands")
    cmds: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise InvalidInput("each verify command must be text")
        if not item.strip():
            continue
        cmd = _clean_single_line(item, "verify command", limit=MAX_TITLE)
        if cmd not in cmds:
            cmds.append(cmd)
    return cmds


def _validate_acceptance(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        lines = raw.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    elif isinstance(raw, list):
        lines = []
        for item in raw:
            if not isinstance(item, str):
                raise InvalidInput("each acceptance criterion must be text")
            lines.append(item)
    else:
        raise InvalidInput("acceptance_criteria must be text or a list of strings")

    out: list[str] = []
    for line in lines:
        if "\x00" in line:
            raise InvalidInput("acceptance criteria must not contain NUL bytes")
        cleaned = re.sub(r"^[-*]\s+", "", line.strip()).strip()
        if cleaned:
            if len(cleaned) > MAX_REQ:
                raise InvalidInput(f"each acceptance criterion must be at most {MAX_REQ} characters")
            out.append(cleaned)
    return out


def _validate_extra_allow(raw: object) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidInput("extra_allow must be a list")
    out: list[str] = []
    for item in raw:
        rule = _clean_single_line(item, "extra_allow rule", limit=MAX_PATH)
        if not config._RULE.match(rule):
            raise InvalidInput(f"extra_allow entry {rule!r} is not a rule like command(...)")
        if rule not in out:
            out.append(rule)
    return out


def _fmt_number(value: int | float) -> str:
    return str(value) if isinstance(value, int) else (str(int(value)) if float(value).is_integer() else f"{value:g}")


def render(fields: Mapping[str, Any]) -> str:
    """Validate wizard fields and render a complete task.md document."""
    if not isinstance(fields, Mapping):
        raise InvalidInput("task fields must be an object")

    title = _clean_single_line(fields.get("title"), "title", limit=MAX_TITLE)
    goal = _clean_block(fields.get("goal"), "goal", limit=MAX_TEXT_BLOCK, required=True)
    context = _clean_block(fields.get("context", ""), "context", limit=MAX_TEXT_BLOCK, required=False)
    allowed_paths = _validate_allowed_paths(fields.get("allowed_paths"))
    requirements = _validate_requirements(fields.get("requirements"))
    verify = _validate_verify(fields.get("verify"))
    acceptance = _validate_acceptance(
        fields.get("acceptance_criteria") if "acceptance_criteria" in fields else fields.get("acceptance")
    )
    extra_allow = _validate_extra_allow(fields.get("extra_allow"))

    timeout_minutes: int | float | None = None
    if fields.get("timeout_minutes") is not None:
        raw_t = fields.get("timeout_minutes")
        if not isinstance(raw_t, (int, float)) or isinstance(raw_t, bool) or not math.isfinite(raw_t) or raw_t <= 0:
            raise InvalidInput("timeout_minutes must be a positive number")
        timeout_minutes = raw_t

    max_rounds: int | None = None
    if fields.get("max_rounds") is not None:
        raw_r = fields.get("max_rounds")
        if not isinstance(raw_r, int) or isinstance(raw_r, bool) or raw_r <= 0:
            raise InvalidInput("max_rounds must be a positive integer")
        max_rounds = raw_r

    model = ""
    if fields.get("model") is not None:
        model = _clean_single_line(fields.get("model"), "model", limit=200, allow_empty=True)
        if model and not config._MODEL.match(model):
            raise InvalidInput(f"model {model!r} is not a valid model id")

    effort = ""
    if fields.get("effort") is not None:
        effort = _clean_single_line(fields.get("effort"), "effort", limit=50, allow_empty=True)
        if effort and effort not in config.EFFORTS:
            raise InvalidInput(f"effort must be one of {', '.join(config.EFFORTS)}")

    front: list[str] = [
        "+++",
        f"title = {toml_escape(title)}",
        f"allowed_paths = {_toml_list(allowed_paths)}",
    ]
    if verify is not None:
        front.append(f"verify = {_toml_list(verify)}")
    if timeout_minutes is not None:
        front.append(f"timeout_minutes = {_fmt_number(timeout_minutes)}")
    if model:
        front.append(f"model = {toml_escape(model)}")
    if effort:
        front.append(f"effort = {toml_escape(effort)}")
    if max_rounds is not None:
        front.append(f"max_rounds = {max_rounds}")
    front.append(f"extra_allow = {_toml_list(extra_allow)}")
    front.append("+++")

    if not acceptance:
        acceptance = [
            f"All requirements (R1-R{len(requirements)}) are implemented and covered by tests.",
        ]
        if verify is None or verify:
            acceptance.append("All verification commands pass after the final edit.")

    context_text = context if context else "Read the files listed in `allowed_paths` before making changes."
    req_lines = [f"R{i}. {req}" for i, req in enumerate(requirements, 1)]
    acc_lines = [f"- {item}" for item in acceptance]
    rule_lines = [f"- {rule}" for rule in STANDARD_RULES]

    sections = [
        "\n".join(front),
        "## Goal\n" + goal,
        "## Context\n" + context_text,
        "## Requirements\n" + "\n".join(req_lines),
        "## Acceptance criteria\n" + "\n".join(acc_lines),
        "## Rules\n" + "\n".join(rule_lines),
    ]
    rendered = "\n\n".join(sections) + "\n"

    try:
        config.parse_task(rendered)
    except ConfigError as exc:
        raise InvalidInput(str(exc)) from None
    return rendered


def list_tracked_files(repo: Path, timeout: float = 30) -> tuple[list[str], str]:
    """Return sorted relative POSIX paths of tracked files in `repo` via `git ls-files`."""
    if not repo.is_dir():
        return [], f"repository folder not found: {repo}"
    kwargs: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    argv = [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", "safe.directory=*",
        "-c", "core.quotepath=false",
        "-C", str(repo),
        "ls-files", "-z",
    ]
    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    except subprocess.TimeoutExpired:
        return [], "git ls-files timed out"
    except OSError as exc:
        return [], str(exc)

    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip()
        return [], err or f"git ls-files exited with code {res.returncode}"

    raw = res.stdout.decode("utf-8", "replace")
    paths: list[str] = []
    for entry in raw.split("\0"):
        norm = entry.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if norm and norm not in paths:
            paths.append(norm)
    paths.sort()
    return paths, ""
