"""Read-only Claude Code transcript reader for manager token counts and API-equivalent cost estimates."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

# USD per 1M tokens (API-equivalent estimate).
MODEL_PRICES_PER_1M: dict[str, tuple[float, float]] = {
    "opus-5.5": (4.0, 20.0),
    "sonnet-5.5": (2.0, 10.0),
    "haiku-5.5": (0.10, 0.50),
}
CACHE_READ_MULT = 0.05
CACHE_WRITE_MULT = 1.25
COST_LABEL = "API-equivalent estimate"

_FAMILY_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:(opus|sonnet|haiku)[-\s_]*5[.-]5|5[.-]5[-\s_]*(opus|sonnet|haiku))(?:$|[^a-z0-9])",
    re.IGNORECASE,
)


def encode_project_dir(project_dir: Path | str) -> str:
    """Encode a project's absolute path the way Claude Code names ~/.claude/projects/<folder>."""
    raw = os.path.abspath(str(project_dir))
    return re.sub(r"[^A-Za-z0-9]", "-", raw)


def transcript_dir(project_dir: Path | str, home: Path | None = None) -> Path:
    """Path to the Claude Code transcript folder for a project directory."""
    base = Path(home) if home is not None else Path.home()
    return base / ".claude" / "projects" / encode_project_dir(project_dir)


def _resolve_transcript_dir(project_dir: Path | str, home: Path | None = None) -> Path:
    primary = transcript_dir(project_dir, home)
    if primary.is_dir():
        return primary
    try:
        resolved = Path(project_dir).resolve()
    except OSError:
        return primary
    alt = transcript_dir(resolved, home)
    return alt if alt.is_dir() else primary


def _pos_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return _to_utc(dt)


def pricing_key(model: str) -> str | None:
    """Map a transcript model id to a key in MODEL_PRICES_PER_1M, or None if unknown."""
    if not isinstance(model, str):
        return None
    m = _FAMILY_RE.search(model)
    if not m:
        return None
    family = (m.group(1) or m.group(2)).lower()
    return f"{family}-5.5"


def model_cost_usd(model: str, counts: dict[str, int]) -> float | None:
    """API-equivalent estimate in USD for one model's token counts, or None for unknown models."""
    key = pricing_key(model)
    if key is None:
        return None
    in_price, out_price = MODEL_PRICES_PER_1M[key]
    cost = (
        _pos_int(counts.get("input")) * in_price
        + _pos_int(counts.get("output")) * out_price
        + _pos_int(counts.get("cache_read")) * (in_price * CACHE_READ_MULT)
        + _pos_int(counts.get("cache_write")) * (in_price * CACHE_WRITE_MULT)
    ) / 1_000_000
    return round(cost, 6)


def load_records(
    project_dir: Path | str, home: Path | None = None
) -> tuple[bool, list[tuple[datetime, str | None, str, dict[str, int]]]]:
    """Read assistant usage records from all *.jsonl transcripts in the project's folder."""
    tdir = _resolve_transcript_dir(project_dir, home)
    if not tdir.is_dir():
        return False, []
    files = sorted(tdir.glob("*.jsonl"))
    records: list[tuple[datetime, str | None, str, dict[str, int]]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "assistant":
                continue
            ts = _parse_ts(obj.get("timestamp"))
            if ts is None:
                continue
            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue
            raw_id = msg.get("id")
            msg_id = raw_id if isinstance(raw_id, str) and raw_id else None
            raw_model = msg.get("model")
            model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else "unknown"
            counts = {
                "input": _pos_int(usage.get("input_tokens")),
                "output": _pos_int(usage.get("output_tokens")),
                "cache_write": _pos_int(usage.get("cache_creation_input_tokens")),
                "cache_read": _pos_int(usage.get("cache_read_input_tokens")),
            }
            records.append((ts, msg_id, model, counts))
    return bool(files), records


def aggregate_windows(
    records: list[tuple[datetime, str | None, str, dict[str, int]]],
    windows: Iterable[tuple[datetime, datetime]],
) -> dict[str, dict[str, int]]:
    """Aggregate usage across one or more [start, end] windows, counting each message.id once."""
    norm_windows = [(_to_utc(s), _to_utc(e)) for s, e in windows]
    norm_windows = [(s, e) for s, e in norm_windows if e >= s]
    if not norm_windows or not records:
        return {}
    deduped: dict[str, tuple[str, dict[str, int]]] = {}
    anon: list[tuple[str, dict[str, int]]] = []
    for ts, msg_id, model, counts in records:
        if not any(s <= ts <= e for s, e in norm_windows):
            continue
        if msg_id is not None:
            deduped[msg_id] = (model, counts)
        else:
            anon.append((model, counts))
    totals: dict[str, dict[str, int]] = {}
    for model, counts in [*deduped.values(), *anon]:
        bucket = totals.setdefault(
            model,
            {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "requests": 0},
        )
        bucket["input"] += counts["input"]
        bucket["output"] += counts["output"]
        bucket["cache_write"] += counts["cache_write"]
        bucket["cache_read"] += counts["cache_read"]
        bucket["requests"] += 1
    return totals


def usage_between(
    project_dir: Path, start: datetime, end: datetime, home: Path | None = None
) -> dict[str, dict[str, int]]:
    """Totals per model {input, output, cache_write, cache_read, requests} within [start, end]."""
    _, records = load_records(project_dir, home=home)
    return aggregate_windows(records, [(start, end)])


def summarize(by_model: dict[str, dict[str, int]]) -> dict:
    """Total token counts and API-equivalent USD estimate across models."""
    total_in = total_out = total_cw = total_cr = total_req = 0
    total_cost = 0.0
    has_priced = False
    unpriced_models: list[str] = []
    models_out: dict[str, dict] = {}
    for model, c in sorted(by_model.items()):
        inp = _pos_int(c.get("input"))
        out = _pos_int(c.get("output"))
        cw = _pos_int(c.get("cache_write"))
        cr = _pos_int(c.get("cache_read"))
        req = _pos_int(c.get("requests"))
        cost = model_cost_usd(model, {"input": inp, "output": out, "cache_write": cw, "cache_read": cr})
        if cost is not None:
            has_priced = True
            total_cost += cost
        elif req > 0 or (inp + out + cw + cr) > 0:
            unpriced_models.append(model)
        total_in += inp
        total_out += out
        total_cw += cw
        total_cr += cr
        total_req += req
        models_out[model] = {
            "input": inp,
            "output": out,
            "cache_write": cw,
            "cache_read": cr,
            "requests": req,
            "cost_usd": cost,
        }
    return {
        "input": total_in,
        "output": total_out,
        "cache_write": total_cw,
        "cache_read": total_cr,
        "total": total_in + total_out + total_cw + total_cr,
        "requests": total_req,
        "cost_usd": round(total_cost, 6) if has_priced else None,
        "cost_partial": has_priced and bool(unpriced_models),
        "unpriced_models": unpriced_models,
        "cost_label": COST_LABEL,
        "by_model": models_out,
    }
