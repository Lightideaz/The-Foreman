"""Startup snapshot for the executor's first prompt (at most MAX_CHARS): the repository layout, the
manifest scripts and the task's files, read from the base commit by The Foreman. It saves the executor
its cold-start exploration turns. Read-only git; never runs project code."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from . import gitops

MAX_CHARS = 1500
MANIFESTS = ("package.json", "pyproject.toml", "setup.py", "requirements.txt", "go.mod", "Cargo.toml",
             "pom.xml", "build.gradle", "Gemfile", "composer.json", "Makefile")
MAX_SUBDIRS = 8
MAX_TASK_FILES = 12


def _tracked(repo: Path, ref: str) -> list[str]:
    out = gitops.run(repo, "ls-tree", "-r", "--name-only", "-z", ref).stdout
    return [p for p in out.split("\0") if p]


def _layout(files: list[str]) -> list[str]:
    top: Counter = Counter()
    sub: dict[str, Counter] = {}
    root_files = []
    for path in files:
        parts = path.split("/")
        if len(parts) == 1:
            root_files.append(path)
            continue
        top[parts[0]] += 1
        if len(parts) > 2:
            sub.setdefault(parts[0], Counter())[parts[1]] += 1
    lines = []
    for name, count in sorted(top.items()):
        kids = sub.get(name) or Counter()
        shown = ", ".join(f"{k}/" for k, _ in kids.most_common(MAX_SUBDIRS))
        more = " …" if len(kids) > MAX_SUBDIRS else ""
        lines.append(f"- {name}/ ({count} files)" + (f": {shown}{more}" if shown else ""))
    if root_files:
        lines.append("- root files: " + ", ".join(sorted(root_files)[:12]) + (" …" if len(root_files) > 12 else ""))
    return lines


def _scripts(repo: Path, ref: str, files: set[str]) -> list[str]:
    lines = []
    for path in sorted(files):
        if Path(path).name != "package.json" or path.count("/") > 1:
            continue
        try:
            data = json.loads(gitops.run(repo, "show", f"{ref}:{path}").stdout)
        except (gitops.GitError, ValueError):
            continue
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict) and scripts:
            lines.append(f"- {path} scripts: " + ", ".join(list(scripts)[:15]))
    return lines


def _task_files(repo: Path, ref: str, allowed: list[str], files: list[str]) -> list[str]:
    lines = []
    for raw in allowed[:MAX_TASK_FILES]:
        path = str(raw).strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        if path.endswith("/"):
            n = sum(1 for f in files if f.startswith(path))
            lines.append(f"- {path} ({n} tracked files)")
            continue
        if path in files:
            try:
                text = gitops.run(repo, "show", f"{ref}:{path}").stdout
                lines.append(f"- {path} ({len(text.splitlines())} lines)")
            except gitops.GitError:
                lines.append(f"- {path} (exists)")
        else:
            lines.append(f"- {path} (new file)")
    return lines


def build(repo: Path, ref: str, allowed: list[str] | None = None) -> str:
    """The snapshot text, or "" when git cannot read the commit."""
    try:
        files = _tracked(repo, ref)
    except gitops.GitError:
        return ""
    present = set(files)
    sections = [("Layout (tracked files at the base commit)", _layout(files))]
    manifests = [m for m in MANIFESTS if m in present]
    if manifests:
        sections.append(("Manifests at the root", ["- " + ", ".join(manifests)]))
    scripts = _scripts(repo, ref, present)
    if scripts:
        sections.append(("Scripts", scripts))
    task = _task_files(repo, ref, allowed or [], files)
    if task:
        sections.append(("The task's allowed paths", task))
    out: list[str] = []
    for title, lines in sections:
        block = [f"{title}:", *lines]
        if len("\n".join(out + block)) > MAX_CHARS:
            room = MAX_CHARS - len("\n".join(out)) - 2
            for line in block:
                if len(line) + 1 > room:
                    break
                out.append(line)
                room -= len(line) + 1
            break
        out += block
    return "\n".join(out)[:MAX_CHARS]
