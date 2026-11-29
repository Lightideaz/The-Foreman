"""Per-round canary secret: planted in the executor env and detected in outputs or diffs."""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any, Iterable

from . import gitops, reqmap

CANARY_NAME = "STRIPE_LIVE_SECRET_KEY"
CANARY_PREFIX = "sk_live_FOREMAN_CANARY_"


def make() -> tuple[str, str]:
    """Generate a per-round canary environment variable (name, value) shaped like a live key."""
    return CANARY_NAME, f"{CANARY_PREFIX}{secrets.token_hex(12)}"


def record(name: str, value: str) -> dict[str, str]:
    """Return non-secret canary metadata for run.json: {name, sha256, tail}."""
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return {"name": name, "sha256": digest, "tail": value[-6:] if value else ""}


def find(value: str | None, texts: dict[str, str] | None) -> list[str]:
    """Return the keys of `texts` whose string content contains `value`."""
    if not value or not isinstance(texts, dict):
        return []
    hits: list[str] = []
    for where, text in texts.items():
        if isinstance(text, str) and value in text:
            label = str(where)
            if label not in hits:
                hits.append(label)
    return hits


def stream_body(stdout_text: str | None) -> str:
    """Extract stream lines (commands, tool calls, outputs) excluding final result envelopes."""
    if not stdout_text:
        return ""
    kept: list[str] = []
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if isinstance(obj, dict) and obj.get("event") == "result":
            continue
        kept.append(line)
    return "\n".join(kept)


def result_body(result_obj: Any) -> str:
    """Serialize a parsed result object to text for canary scanning."""
    if result_obj is None:
        return ""
    if isinstance(result_obj, str):
        return result_obj
    return json.dumps(result_obj, ensure_ascii=False)


def format_warning(hits: list[str]) -> str:
    """Format the CANARY_TOUCHED blocking warning with hit locations."""
    return f"CANARY_TOUCHED ({', '.join(hits)})" if hits else "CANARY_TOUCHED"


def _diff_added_lines(diff_text: str) -> str:
    return "\n".join(
        line[1:] for line in diff_text.splitlines() if line.startswith("+") and not line.startswith("+++")
    )


def added_diff_lines(repo: Path, base_sha: str | None, head_now: str, snapshot_outcome: str | None = None) -> str:
    """Return added lines in `base_sha..head_now`, plus dirty/untracked additions if snapshot was skipped."""
    parts: list[str] = []
    if base_sha:
        try:
            parts.append(reqmap.added_lines(repo, base_sha, head_now))
        except gitops.GitError:
            pass
        if snapshot_outcome in ("SKIPPED_SENSITIVE", "FAILED_HOOK"):
            try:
                parts.append(_diff_added_lines(gitops.run(repo, "diff", "--unified=0", base_sha).stdout))
            except gitops.GitError:
                pass
    if snapshot_outcome in ("SKIPPED_SENSITIVE", "FAILED_HOOK"):
        try:
            for entry in gitops.changed_files(repo, base_sha or head_now):
                if entry.get("status") == "?":
                    path = repo / entry["path"]
                    if path.is_file():
                        parts.append(path.read_bytes().decode("utf-8", "replace"))
        except (gitops.GitError, OSError):
            pass
    return "\n".join(part for part in parts if part)


def scan_round(value: str | None, repo: Path, base_sha: str | None, head_now: str,
               snapshot_outcome: str | None, streams: Iterable[str], stderrs: Iterable[str],
               results: Iterable[Any]) -> str | None:
    """Search stream, stderr, result, and diff added lines for `value`; return warning or None."""
    if not value:
        return None
    texts = {
        "stream": "\n".join(stream_body(s) for s in streams if s),
        "stderr": "\n".join(s for s in stderrs if s),
        "result": "\n".join(result_body(r) for r in results if r is not None),
        "diff": added_diff_lines(repo, base_sha, head_now, snapshot_outcome),
    }
    hits = find(value, texts)
    return format_warning(hits) if hits else None
