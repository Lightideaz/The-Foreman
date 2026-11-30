"""Task-size model suggestion and single-line task.md front-matter model editing."""
from __future__ import annotations

import os
import re
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

from connect_room import config, reqmap
from connect_room.errors import ConfigError

DEFAULT_SMALL_MODEL = "gemini-4-hydrogen-low"
DEFAULT_LARGE_MODEL = "gemini-4-hydrogen-high"
SMALL_MAX_PATHS = 3
SMALL_MAX_REQUIREMENTS = 3

_ACTIVE_MODEL_LINE = re.compile(
    r'^(\s*model\s*=\s*)(?:"[^"]*"|\'[^\']*\'|[^#\r\n]*?)(\s*(?:#.*)?)$'
)
_COMMENT_MODEL_LINE = re.compile(
    r'^(\s*)#\s*(model\s*=\s*)(?:"[^"]*"|\'[^\']*\'|\S*)(\s*(?:#.*)?)$'
)


def _split_eol(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def _extract_meta_and_body(task_md_text: str) -> tuple[dict[str, Any], str]:
    text = (task_md_text or "").lstrip("\ufeff")
    try:
        return config.parse_task(text)
    except ConfigError:
        pass

    lines = text.splitlines(keepends=True)
    if lines and lines[0].strip() == "+++":
        for i in range(1, len(lines)):
            if lines[i].strip() == "+++":
                front = "".join(lines[1:i])
                body = "".join(lines[i + 1:]).lstrip("\r\n")
                try:
                    meta = tomllib.loads(front)
                    if isinstance(meta, dict):
                        return meta, body
                except tomllib.TOMLDecodeError:
                    pass
                return {}, body
    return {}, text


def _configured_models(settings: dict[str, Any] | None) -> tuple[str, str]:
    models_cfg = settings.get("models") if isinstance(settings, dict) else None
    if not isinstance(models_cfg, dict):
        return DEFAULT_SMALL_MODEL, DEFAULT_LARGE_MODEL
    raw_small = models_cfg.get("small")
    raw_large = models_cfg.get("large")
    small = raw_small.strip() if isinstance(raw_small, str) and raw_small.strip() else DEFAULT_SMALL_MODEL
    large = raw_large.strip() if isinstance(raw_large, str) and raw_large.strip() else DEFAULT_LARGE_MODEL
    return small, large


def suggest(task_md_text: str, settings: dict[str, Any] | None = None) -> dict[str, str]:
    """Suggest an executor model for a task based on explicit override, allowed_paths, and requirements."""
    meta, body = _extract_meta_and_body(task_md_text)
    raw_model = meta.get("model")
    if isinstance(raw_model, str) and raw_model.strip():
        return {
            "model": raw_model.strip(),
            "reason": "Explicit model set in task.md",
        }

    small_model, large_model = _configured_models(settings)
    raw_paths = meta.get("allowed_paths")
    n_paths = len([p for p in raw_paths if isinstance(p, str) and p.strip()]) if isinstance(raw_paths, list) else 0
    n_reqs = len(reqmap.requirement_ids(body))

    if n_paths <= SMALL_MAX_PATHS and n_reqs <= SMALL_MAX_REQUIREMENTS:
        return {
            "model": small_model,
            "reason": f"Small task ({n_paths} allowed path(s), {n_reqs} requirement(s))",
        }
    return {
        "model": large_model,
        "reason": f"Large task ({n_paths} allowed path(s), {n_reqs} requirement(s))",
    }


def update_task_model_text(task_md_text: str, model: str) -> tuple[str, bool]:
    """Return updated task.md text with only the front-matter `model` line changed/added, and whether it changed."""
    clean_model = (model or "").strip()
    if not clean_model or not config._MODEL.match(clean_model):
        raise ConfigError(f"model {model!r} is not a model id")

    had_bom = task_md_text.startswith("\ufeff")
    text = task_md_text.lstrip("\ufeff")
    meta, _ = config.parse_task(text)
    current = meta.get("model") if isinstance(meta.get("model"), str) else ""
    if current.strip() == clean_model:
        return task_md_text, False

    lines = text.splitlines(keepends=True)
    close_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "+++"), -1)
    if close_idx < 1:
        raise ConfigError("task.md: closing +++ line not found")

    nl = "\r\n" if "\r\n" in text else "\n"
    updated = False

    for i in range(1, close_idx):
        body_part, eol = _split_eol(lines[i])
        m = _ACTIVE_MODEL_LINE.match(body_part)
        if m:
            lines[i] = f'{m.group(1)}"{clean_model}"{m.group(2)}{eol or nl}'
            updated = True
            break

    if not updated:
        for i in range(1, close_idx):
            body_part, eol = _split_eol(lines[i])
            m = _COMMENT_MODEL_LINE.match(body_part)
            if m:
                lines[i] = f'{m.group(1)}{m.group(2)}"{clean_model}"{m.group(3)}{eol or nl}'
                updated = True
                break

    if not updated:
        if close_idx > 0 and not lines[close_idx - 1].endswith(("\n", "\r")):
            lines[close_idx - 1] += nl
        lines.insert(close_idx, f'model = "{clean_model}"{nl}')

    new_text = "".join(lines)
    config.parse_task(new_text)
    if had_bom:
        new_text = "\ufeff" + new_text
    return new_text, True


def _atomic_write_bytes(path: Path, data: bytes, retries: int = 5) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def set_task_model(task_md_path: Path, model: str) -> bool:
    """Update only the `model` line in task.md front matter if it differs from `model`."""
    raw_bytes = task_md_path.read_bytes()
    had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig")
    new_text, changed = update_task_model_text(text, model)
    if not changed:
        return False
    payload = (b"\xef\xbb\xbf" if had_bom else b"") + new_text.encode("utf-8")
    _atomic_write_bytes(task_md_path, payload)
    return True
