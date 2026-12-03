"""room.toml and task.md loading with strict validation (unknown keys are errors)."""
from __future__ import annotations

import copy
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from . import tools
from .errors import ConfigError

_NUM = "number"
_TABLES = "tables"
_REQUIRED = object()

# sandbox: no command allow rules + toolPermission proceed-in-sandbox, so every command stays in the
#          sandbox and a bypass attempt ends the round (F17). allowlist: exact allow rules (bypassable).
PERMISSION_MODELS = ("sandbox", "allowlist")
# When room.py runs the verify commands itself (outside any sandbox).
ROOM_RUN_MODES = ("after_review", "after_round", "never")
SHADOW_MODES = ("inner_loop", "lessons_auto", "review_pass")

DEFAULT_ENV_SCRUB = ["*TOKEN*", "*SECRET*", "*PASSWORD*", "*API_KEY*", "*ACCESS_KEY*", "GITHUB_*",
                     "GH_*", "ANTHROPIC_*", "OPENAI_*", "AWS_*", "AZURE_*", "NPM_TOKEN"]
DEFAULT_DENIED_TOOLS = ["*browser*", "run_workflow", "*subagent*", "schedule", "manage_inbox", "send_message",
                        "generate_image", "search_marketplace", "search_web"]
DEFAULT_CONTEXT_FILES = ["AGENTS.md", "GEMINI.md"]
DEFAULT_SENSITIVE = [".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.ppk", "*.keystore",
                     "*.jks", "id_rsa*", "id_ed25519*", "credentials.json"]

# Paths whose change raises a round's risk to HIGH (fnmatch on the lower-case repo-relative path or its basename).
DEFAULT_HIGH_RISK = ["auth", "auth.*", "auth_*", "auth-*", "auth/*", "*/auth/*", "*_auth.*", "*-auth.*",
                     "*_auth_*", "*oauth*", "*authenticat*", "*authoriz*", "*authn*", "*authz*",
                     "*crypto*", "*migration*", "*schema*", ".github/*", ".gitlab-ci*", "*.lock",
                     "*lock.json", "*lock.yaml", "*lock.yml", "*lock.toml", "package.json", "requirements*.txt",
                     "pyproject.toml", "setup.py", "Pipfile", "Cargo.toml", "go.mod", "go.sum", "Gemfile",
                     "composer.json", "pom.xml", "build.gradle*", "*.csproj"]

ROOM_SCHEMA: dict[str, dict[str, tuple[Any, Any]]] = {
    "project": {
        "name": (str, _REQUIRED),
        "repo": (str, _REQUIRED),
        "base_branch": (str, "main"),
        "branch_prefix": (str, "room/"),
    },
    "agent": {
        "command": (str, _REQUIRED),
        "args_prefix": (list, []),
        "tested_version": (str, ""),
        "permission_model": (str, "sandbox"),
        "mode": (str, "accept-edits"),
        "model": (str, ""),
        "fallback_model": (str, ""),
        "ladder": (list, []),
        "effort": (str, ""),
        "sandbox": (bool, True),
        "settings_file": (str, "agy-settings.base.json"),
        "timeout_minutes": (_NUM, 45),
        "max_prompt_chars": (int, 24000),
        "env_scrub": (list, DEFAULT_ENV_SCRUB),
        "env_passthrough": (list, []),
        "isolate_home": (bool, True),
        "startup_snapshot": (bool, True),
        "self_verify_minutes": (int, 10),
        "slash_commands": (bool, False),
        "fan_out": (bool, False),
        "max_question_rounds": (int, 3),
        "denied_tools": (list, DEFAULT_DENIED_TOOLS),
        "context_files": (list, DEFAULT_CONTEXT_FILES),
    },
    "verify": {
        "default_commands": (list, []),
        "always_commands": (list, []),
        "timeout_minutes": (_NUM, 15),
        "room_run": (str, "after_review"),
        "rerun_failed": (int, 1),
        "inner_loop": (int, 0),
        "inner_loop_minutes": (_NUM, 30),
        "review_pass": (bool, False),
        "red_check": (bool, False),
    },
    "container": {
        "engine": (str, "docker"),
        "engine_args": (list, []),
        "image": (str, ""),
        "shell": (str, "sh"),
        "workdir": (str, "/work"),
        "user": (str, "1000:1000"),
        "memory": (str, "4g"),
        "cpus": (_NUM, 2),
        "pids_limit": (int, 512),
        "deps_volume": (str, ""),
        "deps_path": (str, ""),
        "env": (list, []),
        "services": (_TABLES, []),
    },
    "policy": {
        "max_rounds": (int, 3),
        "protected_paths": (list, []),
        "sensitive_patterns": (list, DEFAULT_SENSITIVE),
        "sensitive_exceptions": (list, [".env.example"]),
        "shadow": (list, []),
        "auto_accept": (bool, False),
        "high_risk_patterns": (list, DEFAULT_HIGH_RISK),
    },
}

TASK_SCHEMA = {
    "title": str,
    "allowed_paths": list,
    "verify": list,
    "timeout_minutes": _NUM,
    "extra_allow": list,
    "max_rounds": int,
    "model": str,
    "effort": str,
    "auto_accept": bool,
    "locked": list,
    "acceptance": list,
}
MAX_LOCKED = 20
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")

_RULE = re.compile(r"^[a-z_]+\(.+\)$", re.S)


def _type_ok(value: Any, expected: Any) -> bool:
    if expected is bool:
        return isinstance(value, bool)
    if expected is list:
        return isinstance(value, list) and all(isinstance(x, str) for x in value)
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == _TABLES:
        return isinstance(value, list) and all(isinstance(x, dict) for x in value)
    if expected == _NUM:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, expected)


def _type_name(expected: Any) -> str:
    return {bool: "true/false", list: "a list of strings", int: "an integer", str: "a string",
            _NUM: "a number", _TABLES: "a list of tables"}.get(expected, str(expected))


def load_room_config(path: Path) -> dict:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"missing {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name}: {exc}") from None
    unknown = sorted(set(raw) - set(ROOM_SCHEMA))
    if unknown:
        raise ConfigError(f"{path.name}: unknown section(s): {', '.join(unknown)}")
    out: dict[str, dict] = {}
    for section, fields in ROOM_SCHEMA.items():
        given = raw.get(section, {})
        if not isinstance(given, dict):
            raise ConfigError(f"{path.name}: [{section}] must be a table")
        extra = sorted(set(given) - set(fields))
        if extra:
            raise ConfigError(f"{path.name}: unknown key(s) in [{section}]: {', '.join(extra)}")
        out[section] = {}
        for key, (expected, default) in fields.items():
            if key in given:
                if not _type_ok(given[key], expected):
                    raise ConfigError(f"{path.name}: {section}.{key} must be {_type_name(expected)}")
                out[section][key] = given[key]
            elif default is _REQUIRED:
                raise ConfigError(f"{path.name}: {section}.{key} is required")
            else:
                out[section][key] = copy.deepcopy(default)
    _check_values(out, path.name)
    return out


def _check_values(cfg: dict, where: str) -> None:
    if cfg["agent"]["mode"] != "accept-edits":
        raise ConfigError(f"{where}: agent.mode must be \"accept-edits\" (auto/default are unsafe here)")
    if cfg["agent"]["permission_model"] not in PERMISSION_MODELS:
        raise ConfigError(f"{where}: agent.permission_model must be one of {', '.join(PERMISSION_MODELS)}")
    if cfg["agent"]["permission_model"] == "sandbox" and not cfg["agent"]["sandbox"]:
        raise ConfigError(f"{where}: permission_model \"sandbox\" needs agent.sandbox = true")
    if cfg["agent"]["effort"] and cfg["agent"]["effort"] not in EFFORTS:
        raise ConfigError(f"{where}: agent.effort must be empty or one of {', '.join(EFFORTS)}")
    for key in ("model", "fallback_model"):
        val = cfg["agent"][key]
        if val and not _MODEL.match(val):
            raise ConfigError(f"{where}: agent.{key} {val!r} is not a model id (see `agy models`)")
    for item in cfg["agent"]["ladder"]:
        if not isinstance(item, str) or not _MODEL.match(item):
            raise ConfigError(f"{where}: agent.ladder must list model ids (see `agy models`), got {item!r}")
    if cfg["verify"]["room_run"] not in ROOM_RUN_MODES:
        raise ConfigError(f"{where}: verify.room_run must be one of {', '.join(ROOM_RUN_MODES)}")
    for key in ("name", "repo", "base_branch", "branch_prefix"):
        if not cfg["project"][key].strip():
            raise ConfigError(f"{where}: project.{key} must not be empty")
    if not cfg["agent"]["command"].strip():
        raise ConfigError(f"{where}: agent.command must not be empty")
    _check_container(cfg, where)
    clash = tools.essential_conflicts(cfg["agent"]["denied_tools"])
    if clash:
        raise ConfigError(f"{where}: agent.denied_tools would deny tools the executor needs: {', '.join(clash)}")
    for item in cfg["agent"]["context_files"]:
        raw_item = item.strip()
        norm = _norm_path(raw_item)
        parts = re.split(r"[\\/]", raw_item)
        if not norm or re.match(r"^([A-Za-z]:|[\\/])", raw_item) or ".." in parts:
            raise ConfigError(f"{where}: agent.context_files entries must be repo-relative paths without '..'")
    if cfg["verify"]["rerun_failed"] < 0 or cfg["verify"]["rerun_failed"] > 3:
        raise ConfigError(f"{where}: verify.rerun_failed must be between 0 and 3")
    for item in cfg["policy"]["shadow"]:
        if item not in SHADOW_MODES:
            raise ConfigError(f"{where}: policy.shadow values must be one of {', '.join(SHADOW_MODES)}")
    for section, key in (("agent", "timeout_minutes"), ("verify", "timeout_minutes"),
                         ("agent", "max_prompt_chars"), ("policy", "max_rounds")):
        if cfg[section][key] <= 0:
            raise ConfigError(f"{where}: {section}.{key} must be greater than zero")
    if cfg["agent"]["self_verify_minutes"] < 0:
        raise ConfigError(f"{where}: agent.self_verify_minutes must be 0 or greater")
    if cfg["agent"]["max_question_rounds"] < 0:
        raise ConfigError(f"{where}: agent.max_question_rounds must be 0 or greater")


_ENV_ITEM = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.S)
_USER = re.compile(r"^(\d+)(?::(\d+))?$")
_WORKDIR = re.compile(r"^/[A-Za-z0-9._/-]+$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,40}$")


def _check_container(cfg: dict, where: str) -> None:
    n, ct = cfg["verify"]["inner_loop"], cfg["container"]
    if not 0 <= n <= 5:
        raise ConfigError(f"{where}: verify.inner_loop must be between 0 and 5")
    if cfg["verify"]["inner_loop_minutes"] <= 0:
        raise ConfigError(f"{where}: verify.inner_loop_minutes must be greater than zero")
    if n and not ct["image"].strip():
        raise ConfigError(f"{where}: verify.inner_loop needs container.image (the loop verifies only in a container)")
    m = _USER.match(ct["user"].strip())
    if not m or int(m.group(1)) == 0:
        raise ConfigError(f"{where}: container.user must be a numeric uid[:gid] other than 0 (never root)")
    if not _WORKDIR.match(ct["workdir"]) or ct["workdir"].rstrip("/") == "":
        raise ConfigError(f"{where}: container.workdir must be an absolute path like /work")
    if bool(ct["deps_volume"]) != bool(ct["deps_path"]):
        raise ConfigError(f"{where}: container.deps_volume and container.deps_path go together")
    for item in ct["env"]:
        if not _ENV_ITEM.match(item):
            raise ConfigError(f"{where}: container.env entries look like NAME=value ({item!r})")
    seen = set()
    for svc in ct["services"]:
        if (set(svc) - {"name", "image", "env"} or not isinstance(svc.get("name"), str)
                or not isinstance(svc.get("image"), str) or not svc["image"].strip()):
            raise ConfigError(f"{where}: each container.services entry needs name and image (and optional env)")
        if not _NAME.match(svc["name"]) or svc["name"] in seen:
            raise ConfigError(f"{where}: container service name {svc['name']!r} is invalid or repeated")
        seen.add(svc["name"])
        env = svc.get("env", [])
        if not (isinstance(env, list) and all(isinstance(e, str) and _ENV_ITEM.match(e) for e in env)):
            raise ConfigError(f"{where}: container service {svc['name']} env entries look like NAME=value")


def parse_task(text: str) -> tuple[dict, str]:
    """Split task.md into (front matter, body). Front matter is TOML between two +++ lines."""
    lines = text.lstrip("﻿").splitlines(keepends=True)
    if not lines or lines[0].strip() != "+++":
        raise ConfigError("task.md must start with a line containing only +++")
    for i in range(1, len(lines)):
        if lines[i].strip() == "+++":
            front, body = "".join(lines[1:i]), "".join(lines[i + 1:])
            break
    else:
        raise ConfigError("task.md: closing +++ line not found")
    try:
        meta = tomllib.loads(front)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"task.md front matter: {exc}") from None
    unknown = sorted(set(meta) - set(TASK_SCHEMA))
    if unknown:
        raise ConfigError(f"task.md: unknown key(s): {', '.join(unknown)}")
    for key, expected in TASK_SCHEMA.items():
        if key in meta and not _type_ok(meta[key], expected):
            raise ConfigError(f"task.md: {key} must be {_type_name(expected)}")
    if not str(meta.get("title", "")).strip():
        raise ConfigError("task.md: title is required")
    for key in ("timeout_minutes", "max_rounds"):
        if key in meta and meta[key] <= 0:
            raise ConfigError(f"task.md: {key} must be greater than zero")
    for key in ("model", "effort"):
        if key in meta:
            meta[key] = meta[key].strip()
    if meta.get("model") and not _MODEL.match(meta["model"]):
        raise ConfigError(f"task.md: model {meta['model']!r} is not a model id (see `agy models`)")
    if meta.get("effort") and meta["effort"] not in EFFORTS:
        raise ConfigError(f"task.md: effort must be one of {', '.join(EFFORTS)}")
    for rule in meta.get("extra_allow", []):
        if not _RULE.match(rule):
            raise ConfigError(f"task.md: extra_allow entry {rule!r} is not a rule like command(...)")
    if "allowed_paths" in meta:
        meta["allowed_paths"] = [_norm_path(p) for p in meta["allowed_paths"] if p.strip()]
    if "verify" in meta:
        meta["verify"] = [c.strip() for c in meta["verify"] if c.strip()]
    if "acceptance" in meta:
        meta["acceptance"] = [c.strip() for c in meta["acceptance"] if c.strip()]
    if "locked" in meta:
        meta["locked"] = _check_locked(meta["locked"])
    return meta, body.lstrip("\r\n")


def _check_locked(items: list[str]) -> list[str]:
    """Repo-relative file paths the executor must not edit: no globs, no directories, at most MAX_LOCKED."""
    out: list[str] = []
    for raw in items:
        norm = _norm_path(raw)
        if not norm:
            continue
        if re.match(r"^([A-Za-z]:|/)", norm) or ".." in norm.split("/"):
            raise ConfigError(f"task.md: locked entry {raw!r} must be a repo-relative path without '..'")
        if any(ch in norm for ch in "*?[]") or norm.endswith("/"):
            raise ConfigError(f"task.md: locked entry {raw!r} must be a file path (no globs, no directories)")
        if norm not in out:
            out.append(norm)
    if len(out) > MAX_LOCKED:
        raise ConfigError(f"task.md: locked lists {len(out)} files; the limit is {MAX_LOCKED}")
    return out


def acceptance_commands(meta: dict) -> list[str]:
    """The task's acceptance commands (manager-written checks), de-duplicated, in order."""
    out: list[str] = []
    for raw in meta.get("acceptance") or []:
        cmd = str(raw).strip()
        if cmd and cmd not in out:
            out.append(cmd)
    return out


def _norm_path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def verify_commands(room_cfg: dict, meta: dict) -> list[str]:
    """Return effective verify commands: task verify (or room default_commands) plus always_commands, de-duplicated."""
    verify_cfg = room_cfg.get("verify") or {}
    base = meta["verify"] if "verify" in meta else list(verify_cfg.get("default_commands") or [])
    always = list(verify_cfg.get("always_commands") or [])
    out: list[str] = []
    seen: set[str] = set()
    for raw in [*base, *always]:
        cmd = str(raw).strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            out.append(cmd)
    return out


def toml_str(value: str) -> str:
    """A TOML string literal; single-quoted (no escapes) when possible, so Windows paths stay readable."""
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    return json.dumps(value, ensure_ascii=False)
