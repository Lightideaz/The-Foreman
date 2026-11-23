"""Get started: "Let your manager set it up for you".

Builds the starter prompt a new user pastes into their manager agent (Claude Code, Codex CLI, ...) opened in
their project folder. The text lives in the string catalogs (English and Arabic, following the page's
language); this module fills in the paths of this install and the project's name and folder, and reads which
flags the installed room.py understands, so the prompt never names a command that does not exist yet.
"""
from __future__ import annotations

import argparse
import json
from functools import lru_cache
from pathlib import Path

from connect_room import cli

from .commands import DEFAULT_ROOMS_DIR, ROOM_PY, TOOL_HOME, repo_folder, room_name

I18N = Path(__file__).with_name("static") / "i18n"
LANGS = ("en", "ar")


@lru_cache(maxsize=1)
def cli_features() -> dict[str, bool]:
    """What this room.py accepts: the `--project` alias and the `update` command (both added after 1.3)."""
    parser = cli._parser()
    subcommands: set[str] = set()
    for action in parser._actions:   # argparse keeps sub-commands on a private action; read-only use
        if isinstance(action, argparse._SubParsersAction):
            subcommands |= set(action.choices)
    return {"project_flag": "--project" in parser._option_string_actions, "update": "update" in subcommands}


def _posix(path: Path) -> str:
    return str(path).replace("\\", "/")


def foreman_command(name: str, rooms_dir: Path, features: dict[str, bool] | None = None) -> str:
    """`python "<room.py>" --project <name>` (or `--room` on an older CLI), with a path for a non-default folder."""
    features = features if features is not None else cli_features()
    flag = "--project" if features.get("project_flag") else "--room"
    target = name if Path(rooms_dir).resolve() == DEFAULT_ROOMS_DIR.resolve() else f'"{_posix(Path(rooms_dir) / name)}"'
    return f'python "{_posix(ROOM_PY)}" {flag} {target}'


def starter_prompt(lang: str, name: str, repo: str, rooms_dir: Path,
                   features: dict[str, bool] | None = None) -> dict:
    """{"text", "flag"}; raises InvalidInput for a bad project name or a folder that does not exist."""
    name = room_name(name)
    repo_path = repo_folder(repo)
    lang = lang if lang in LANGS else "en"
    template = json.loads((I18N / f"{lang}.json").read_text(encoding="utf-8"))["gs.manage.prompt"]
    command = foreman_command(name, rooms_dir, features)
    text = template.format(
        name=name, repo=_posix(repo_path), cmd=command,
        readme=_posix(TOOL_HOME.parent / ".github" / "README.md"),
        guide=_posix(TOOL_HOME / "docs" / "OPERATOR-GUIDE.md"),
        notes=_posix(Path(rooms_dir) / name / "PROJECT-NOTES.md"))
    return {"text": text, "flag": command.split()[2]}
