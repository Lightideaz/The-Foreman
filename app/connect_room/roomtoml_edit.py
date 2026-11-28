"""Safe, comment-preserving editor for room.toml."""
from __future__ import annotations

import math
import os
import re
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

from . import config, store
from .errors import ConfigError

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_FULL_KEY = re.compile(r"^([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)$")


def _format_value(full_key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ConfigError(f"{full_key}: float value must be finite")
        return repr(value)
    if isinstance(value, str):
        return config.toml_str(value)
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return "[" + ", ".join(config.toml_str(x) for x in value) + "]"
    raise ConfigError(f"{full_key}: value must be str, int, float, bool, or list of str")


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    return pos


def _skip_line(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] != "\n":
        pos += 1
    return pos + 1 if pos < n else n


def _skip_string(text: str, pos: int) -> int:
    n = len(text)
    if text.startswith('"""', pos):
        pos += 3
        while pos < n:
            if text[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if text.startswith('"""', pos):
                pos += 3
                extra = 0
                while pos < n and text[pos] == '"' and extra < 2:
                    pos += 1
                    extra += 1
                return pos
            pos += 1
        return n
    if text.startswith("'''", pos):
        pos += 3
        while pos < n:
            if text.startswith("'''", pos):
                pos += 3
                extra = 0
                while pos < n and text[pos] == "'" and extra < 2:
                    pos += 1
                    extra += 1
                return pos
            pos += 1
        return n
    quote = text[pos]
    pos += 1
    while pos < n:
        ch = text[pos]
        if quote == '"' and ch == "\\" and pos + 1 < n:
            pos += 2
            continue
        if ch == quote:
            return pos + 1
        if ch in ("\r", "\n"):
            return pos
        pos += 1
    return n


def _parse_key(text: str, pos: int) -> tuple[str | None, int]:
    if pos >= len(text):
        return None, pos
    if text[pos] in ('"', "'"):
        end = _skip_string(text, pos)
        try:
            parsed = tomllib.loads(text[pos:end] + " = 1")
            return next(iter(parsed)), end
        except tomllib.TOMLDecodeError:
            return None, pos
    m = _BARE_KEY.match(text, pos)
    if not m:
        return None, pos
    return m.group(0), m.end()


def _scan_value(text: str, pos: int) -> int:
    n = len(text)
    if pos >= n:
        return pos
    if text[pos] in ('"', "'"):
        return _skip_string(text, pos)
    if text[pos] in ("[", "{"):
        depth = 0
        while pos < n:
            ch = text[pos]
            if ch in ('"', "'"):
                pos = _skip_string(text, pos)
            elif ch == "#":
                while pos < n and text[pos] not in ("\r", "\n"):
                    pos += 1
            elif ch in ("[", "{"):
                depth += 1
                pos += 1
            elif ch in ("]", "}"):
                depth -= 1
                pos += 1
                if depth == 0:
                    return pos
            else:
                pos += 1
        return pos
    while pos < n and text[pos] not in (" ", "\t", "\r", "\n", "#"):
        pos += 1
    return pos


def _scan_toml(text: str) -> tuple[dict[str, dict[str, int]], dict[tuple[str, str], tuple[int, int]]]:
    sections: dict[str, dict[str, int]] = {}
    entries: dict[tuple[str, str], tuple[int, int]] = {}
    current_section: str | None = None
    pos = 0
    n = len(text)

    while pos < n:
        p = _skip_ws(text, pos)
        if p >= n:
            break
        if text[p] in ("\r", "\n", "#"):
            pos = _skip_line(text, p)
            continue
        if text[p] == "[":
            if p + 1 < n and text[p + 1] == "[":
                current_section = None
                pos = _skip_line(text, p)
                continue
            hp = _skip_ws(text, p + 1)
            sec, hp = _parse_key(text, hp)
            hp = _skip_ws(text, hp)
            line_end = _skip_line(text, p)
            if sec is not None and hp < n and text[hp] == "]":
                current_section = sec
                if sec not in sections:
                    sections[sec] = {"header_end": line_end, "insert_pos": line_end}
            pos = line_end
            continue

        key, kp = _parse_key(text, p)
        if key is None:
            pos = _skip_line(text, p)
            continue
        kp = _skip_ws(text, kp)
        if kp >= n or text[kp] != "=":
            pos = _skip_line(text, p)
            continue
        val_start = _skip_ws(text, kp + 1)
        val_end = _scan_value(text, val_start)
        line_end = _skip_line(text, val_end)
        if current_section is not None:
            entries[(current_section, key)] = (val_start, val_end)
            sections[current_section]["insert_pos"] = line_end
        pos = line_end

    return sections, entries


def _apply_edits(text: str, values: dict[str, Any]) -> str:
    parsed_updates: list[tuple[str, str, str]] = []
    for full_key, value in values.items():
        if not isinstance(full_key, str):
            raise ConfigError(f"invalid config key {full_key!r}: expected section.key")
        m = _FULL_KEY.match(full_key)
        if not m:
            raise ConfigError(f"invalid config key {full_key!r}: expected section.key")
        sec, key = m.group(1), m.group(2)
        parsed_updates.append((sec, key, _format_value(full_key, value)))

    sections, entries = _scan_toml(text)
    nl = "\r\n" if "\r\n" in text else "\n"

    replacements: list[tuple[int, int, str]] = []
    section_adds: dict[str, list[str]] = {}
    new_sections: dict[str, list[str]] = {}

    for sec, key, formatted in parsed_updates:
        if (sec, key) in entries:
            start, end = entries[(sec, key)]
            replacements.append((start, end, formatted))
        elif sec in sections:
            section_adds.setdefault(sec, []).append(f"{key} = {formatted}{nl}")
        else:
            new_sections.setdefault(sec, []).append(f"{key} = {formatted}{nl}")

    for sec, lines in section_adds.items():
        pos = sections[sec]["insert_pos"]
        prefix = nl if pos > 0 and text[pos - 1] != "\n" else ""
        replacements.append((pos, pos, prefix + "".join(lines)))

    if new_sections:
        tail_parts: list[str] = []
        if text and not text.endswith("\n"):
            tail_parts.append(nl)
        if text.strip():
            tail_parts.append(nl)
        for sec, lines in new_sections.items():
            tail_parts.append(f"[{sec}]{nl}" + "".join(lines))
        replacements.append((len(text), len(text), "".join(tail_parts)))

    replacements.sort(key=lambda item: (item[0], item[1]), reverse=True)
    out = text
    for start, end, chunk in replacements:
        out = out[:start] + chunk + out[end:]
    return out


def _replace_with_retry(src: str | Path, dst: Path, retries: int = 5) -> None:
    for attempt in range(retries):
        try:
            store._replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.05 * 2 ** attempt)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _replace_with_retry(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def set_values(path: Path | str, values: dict[str, Any]) -> dict:
    """Update section.key entries in room.toml, keeping comments and other lines.

    Validates the resulting file with config.load_room_config before replacing it.
    On failure, raises ConfigError and leaves the original file (and .bak) untouched.
    On success, keeps the previous file as room.toml.bak and atomically replaces path.
    """
    if not isinstance(values, dict):
        raise ConfigError("values must be a dict of section.key -> value")
    target = Path(path)
    try:
        raw_bytes = target.read_bytes()
    except FileNotFoundError:
        raise ConfigError(f"missing {target}") from None

    had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8-sig")
    if not values:
        return config.load_room_config(target)

    new_text = _apply_edits(text, values)
    new_bytes = (b"\xef\xbb\xbf" if had_bom else b"") + new_text.encode("utf-8")

    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
        try:
            cfg = config.load_room_config(tmp_path)
        except ConfigError as exc:
            msg = str(exc).replace(tmp_path.name, target.name)
            raise ConfigError(msg) from None

        bak_path = target.with_name(f"{target.name}.bak")
        _atomic_write_bytes(bak_path, raw_bytes)
        _replace_with_retry(tmp, target)
        return cfg
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
