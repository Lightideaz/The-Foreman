"""Local web server for The Foreman UI: 127.0.0.1 only, a per-launch token on every request, no CORS.

Security model: docs/UI-DESIGN.md §3.3. All reads and writes go through room.py (commands.py).
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from connect_room import __version__, config, lock, proc, roomtoml_edit, store
from connect_room.errors import RoomError

from . import attention, live, model_suggest, notify, proof_card, reports, review_view, settings_store, setup, stacks, starter, task_wizard, token_economizer, usage_meter
from .commands import (DEFAULT_ROOMS_DIR, ROOM_NAME, TOOL_HOME, Commands, InvalidInput, agy_models,
                       console_python, line, repo_paths, run, start_detached, suggest_room_name, task_id)

STATIC = Path(__file__).with_name("static")
PICK_FOLDER = Path(__file__).with_name("pick_folder.py")
STATIC_NAME = re.compile(r"^((fonts|i18n|logos|setup)/)?[A-Za-z0-9][A-Za-z0-9._-]*\.(css|js|woff2|json|svg|png|webp)$")
TYPES = {"html": "text/html; charset=utf-8", "css": "text/css; charset=utf-8",
         "js": "text/javascript; charset=utf-8", "woff2": "font/woff2", "json": "application/json; charset=utf-8",
         "svg": "image/svg+xml", "png": "image/png", "webp": "image/webp"}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
MAX_BODY = 64 * 1024
TOKEN_HEADER = "X-Foreman-Token"
PREFS = TOOL_HOME / "ui-prefs.json"
SETTINGS_HOME: Path | None = None
CHECKS_MAX_AGE = 600   # seconds; machine checks change rarely (Docker started, agy updated)
ROUND_WATCH_INTERVAL = 20.0  # seconds; check for ended rounds
THEMES = ("system", "light", "dark")
LANGS = ("en", "ar")
PROJECT_SETTING_KEYS = (
    "agent.model",
    "agent.fallback_model",
    "agent.ladder",
    "agent.effort",
    "agent.timeout_minutes",
    "policy.max_rounds",
    "verify.room_run",
    "verify.inner_loop",
    "verify.review_pass",
    "policy.shadow",
    "policy.protected_paths",
    "policy.auto_accept",
)


def _project_settings_view(cfg: dict) -> dict[str, object]:
    return {full_key: cfg[sec][key] for full_key in PROJECT_SETTING_KEYS for sec, key in (full_key.split(".", 1),)}


def _validate_project_settings(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict) or not raw:
        raise InvalidInput("settings must be a non-empty JSON object")
    unknown = sorted(set(raw) - set(PROJECT_SETTING_KEYS))
    if unknown:
        raise InvalidInput(f"unsupported project setting(s): {', '.join(unknown)}")
    out: dict[str, object] = {}
    for key, val in raw.items():
        if key in ("agent.model", "agent.fallback_model"):
            out[key] = line(val, key, allow_empty=True)
        elif key == "agent.ladder":
            if not isinstance(val, list) or len(val) > 10:
                raise InvalidInput("agent.ladder must be a list of at most 10 model IDs")
            ladder: list[str] = []
            for item in val:
                if not isinstance(item, str) or not (1 <= len(item) <= 100):
                    raise InvalidInput("each agent.ladder entry must be 1-100 characters")
                if any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in item):
                    raise InvalidInput("agent.ladder entries must not contain whitespace or control characters")
                if item in ladder:
                    raise InvalidInput(f"duplicate model id in agent.ladder: {item}")
                ladder.append(item)
            out[key] = ladder
        elif key == "agent.effort":
            v = line(val, key, allow_empty=True)
            if v and v not in config.EFFORTS:
                raise InvalidInput(f"{key} must be empty or one of {', '.join(config.EFFORTS)}")
            out[key] = v
        elif key == "agent.timeout_minutes":
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val) or val <= 0:
                raise InvalidInput("agent.timeout_minutes must be a positive number")
            out[key] = val
        elif key == "policy.max_rounds":
            if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                raise InvalidInput("policy.max_rounds must be a positive integer")
            out[key] = val
        elif key == "verify.room_run":
            if not isinstance(val, str) or val not in config.ROOM_RUN_MODES:
                raise InvalidInput(f"verify.room_run must be one of {', '.join(config.ROOM_RUN_MODES)}")
            out[key] = val
        elif key == "verify.inner_loop":
            if not isinstance(val, int) or isinstance(val, bool) or not 0 <= val <= 5:
                raise InvalidInput("verify.inner_loop must be an integer from 0 to 5")
            out[key] = val
        elif key == "verify.review_pass":
            if not isinstance(val, bool):
                raise InvalidInput("verify.review_pass must be true or false")
            out[key] = val
        elif key == "policy.shadow":
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise InvalidInput("policy.shadow must be a list of strings")
            cleaned: list[str] = []
            for item in val:
                if item not in config.SHADOW_MODES:
                    raise InvalidInput(f"policy.shadow values must be one of {', '.join(config.SHADOW_MODES)}")
                if item not in cleaned:
                    cleaned.append(item)
            out[key] = cleaned
        elif key == "policy.protected_paths":
            out[key] = repo_paths(val)
        elif key == "policy.auto_accept":
            if not isinstance(val, bool):
                raise InvalidInput("policy.auto_accept must be true or false")
            out[key] = val
    return out


def _read_json_dict(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _cached_models(rooms_dir: Path | None) -> dict | None:
    """The newest model list that `room.py models` cached in a project's state, if any."""
    best: dict | None = None
    try:
        dirs = sorted(rooms_dir.iterdir()) if rooms_dir and rooms_dir.is_dir() else []
    except OSError:
        return None
    for d in dirs:
        cache = (_read_json_dict(d / "state.json") or {}).get("models")
        if not isinstance(cache, dict) or not isinstance(cache.get("list"), list):
            continue
        items = [m for m in cache["list"] if isinstance(m, str) and m]
        at = cache.get("at") if isinstance(cache.get("at"), str) else ""
        if items and (best is None or at > best["at"]):
            best = {"list": items, "at": at}
    return best


def _task_accepted_by(room_dir: Path, tid: str) -> str | None:
    if not isinstance(tid, str) or not tid:
        return None
    data = _read_json_dict(room_dir / "tasks" / tid / "task-state.json")
    ab = data.get("accepted_by") if data else None
    return ab if isinstance(ab, str) and ab else None


def _room_tasks_summary(room_dir: Path) -> list[dict]:
    tasks_dir = room_dir / "tasks"
    if not tasks_dir.is_dir():
        return []
    try:
        entries = sorted(
            (p for p in tasks_dir.iterdir() if p.is_dir() and live._TASK_ID.match(p.name)),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return []
    out: list[dict] = []
    for tdir in entries:
        tid = tdir.name
        data = _read_json_dict(tdir / "task-state.json") or _read_json_dict(tdir / "state.json") or {}
        title = data.get("title") if isinstance(data.get("title"), str) else ""
        if not title and (tdir / "task.md").is_file():
            try:
                meta, _ = config.parse_task((tdir / "task.md").read_text(encoding="utf-8-sig"))
                if isinstance(meta.get("title"), str):
                    title = meta["title"]
            except (RoomError, OSError, ValueError):
                pass
        history = data.get("history") if isinstance(data.get("history"), list) else []
        last_hist = history[-1] if history and isinstance(history[-1], dict) else {}
        rounds = data.get("rounds")
        if not isinstance(rounds, int) or isinstance(rounds, bool):
            rounds = 0
        item: dict[str, object] = {
            "id": tid,
            "title": title,
            "status": data.get("status") if isinstance(data.get("status"), str) else "",
            "rounds": rounds,
            "created_at": data.get("created_at") if isinstance(data.get("created_at"), str) else None,
            "updated_at": last_hist.get("ts") if isinstance(last_hist.get("ts"), str) else None,
        }
        ab = data.get("accepted_by")
        if isinstance(ab, str) and ab:
            item["accepted_by"] = ab
        out.append(item)
    return out


def load_prefs(path: Path | None = None) -> dict:
    """UI preferences kept beside the app (a new port each launch means browser storage would forget them)."""
    path = path or PREFS
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    theme, lang = data.get("theme"), data.get("lang")
    return {"theme": theme if theme in THEMES else "system", "lang": lang if lang in LANGS else "en",
            "setup": setup.clean_marks(data.get("setup")), "baselines": clean_baselines(data.get("baselines")),
            "starts": clean_starts(data.get("starts"))}


def valid_day(value: object) -> bool:
    """A real calendar date written YYYY-MM-DD."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def clean_starts(raw: object) -> dict[str, str]:
    """Per-room program start dates (YYYY-MM-DD), drawn as a marker on the Reports trend."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and ROOM_NAME.match(k) and valid_day(v)}


def clean_baselines(raw: object) -> dict[str, int]:
    """Per-room first-pass baselines in percent (0-100), keyed by valid room names."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and ROOM_NAME.match(k)
            and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100}


def save_prefs(changes: dict, path: Path | None = None) -> dict:
    """Merge validated changes (theme, lang, setup) into the saved preferences."""
    path = path or PREFS
    prefs = load_prefs(path)
    if not changes or not set(changes) & {"theme", "lang", "setup", "baseline", "start"}:
        raise InvalidInput("nothing to save: send theme, lang, setup, baseline or start")
    if "theme" in changes:
        if changes["theme"] not in THEMES:
            raise InvalidInput(f"theme must be one of {', '.join(THEMES)}")
        prefs["theme"] = changes["theme"]
    if "lang" in changes:
        if changes["lang"] not in LANGS:
            raise InvalidInput(f"lang must be one of {', '.join(LANGS)}")
        prefs["lang"] = changes["lang"]
    if "setup" in changes:
        prefs["setup"] = setup.clean_marks(changes["setup"])
    if "baseline" in changes:
        b = changes["baseline"]
        if not isinstance(b, dict) or not ROOM_NAME.match(str(b.get("room", ""))):
            raise InvalidInput("baseline needs a room and a value")
        value = b.get("value")
        if value is None:
            prefs["baselines"].pop(b["room"], None)
        elif isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 100:
            prefs["baselines"][b["room"]] = value
        else:
            raise InvalidInput("baseline must be a whole percent from 0 to 100")
    if "start" in changes:
        b = changes["start"]
        if not isinstance(b, dict) or not ROOM_NAME.match(str(b.get("room", ""))):
            raise InvalidInput("start needs a room and a value")
        value = b.get("value")
        if value is None:
            prefs["starts"].pop(b["room"], None)
        elif valid_day(value):
            prefs["starts"][b["room"]] = value
        else:
            raise InvalidInput("start must be a date written YYYY-MM-DD")
    path.write_text(json.dumps(prefs) + "\n", encoding="utf-8")
    return prefs


def theme_attr(theme: str) -> bytes:
    return f' data-theme="{theme}"'.encode("ascii") if theme in ("light", "dark") else b""


def html_attrs(prefs: dict) -> bytes:
    """lang, dir and data-theme for <html>, from fixed values only."""
    lang = prefs.get("lang") if prefs.get("lang") in LANGS else "en"
    return (f' lang="{lang}" dir="{"rtl" if lang == "ar" else "ltr"}"'.encode("ascii")
            + theme_attr(prefs.get("theme", "system")))


def same_token(given: str | None, token: str) -> bool:
    if not given:
        return False
    return hmac.compare_digest(given.encode("utf-8", "replace"), token.encode("utf-8"))


def check_request(method: str, path: str, query_token: str | None, headers: dict[str, str | None],
                  token: str, port: int) -> str | None:
    """Why a request is refused, or None when it may proceed. Pure, so it is unit-tested."""
    if method not in ("GET", "POST", "PUT"):
        return "method not allowed"
    if headers.get("host") != f"127.0.0.1:{port}":
        return "wrong host"
    origin = headers.get("origin")
    if origin is not None and origin != f"http://127.0.0.1:{port}":
        return "foreign origin"
    if headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        return "cross-site request"
    if path.startswith("/api/"):
        if not same_token(headers.get(TOKEN_HEADER.lower()), token):
            return "missing or wrong token"
        if method in ("POST", "PUT") and (headers.get("content-type") or "").split(";")[0].strip() != "application/json":
            return f"{method} needs application/json"
        return None
    if method != "GET":
        return "method not allowed"
    if not same_token(query_token, token):
        return "missing or wrong token"
    return None


RELEASE = re.compile(r"^##\s+(\d+\.\d+\.\d+)\s+[—-]\s+(\d{4}-\d{2}-\d{2})\s*$")


def parse_changelog(text: str, limit: int = 10) -> list[dict]:
    """`## 1.1.0 — 2026-11-21` headings with `- item` bullets → [{version, date, items}], newest first."""
    releases: list[dict] = []
    for line in text.splitlines():
        m = RELEASE.match(line.strip())
        if m:
            releases.append({"version": m.group(1), "date": m.group(2), "items": []})
        elif releases and line.startswith("- "):
            releases[-1]["items"].append(line[2:].strip().replace("`", ""))
    return releases[:limit]


def copyright_line(license_text: str) -> str:
    m = re.search(r"^Copyright \(c\) (.+)$", license_text, re.M)
    return f"© {m.group(1).strip()}" if m else ""


def inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _git(repo: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "safe.directory=*", "-C", str(repo), *args],
                           capture_output=True, timeout=30, stdin=subprocess.DEVNULL, **proc.no_window())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else None


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, rooms_dir: Path | None = None, idle_minutes: float = 10, settings_home: Path | None = None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.token = secrets.token_urlsafe(32)
        self.port = self.server_address[1]
        self.commands = Commands(rooms_dir) if rooms_dir else Commands()
        self.settings_home = settings_home
        self.idle_s = idle_minutes * 60
        self.last_seen = time.monotonic()
        self._stopping = threading.Event()
        # Machine checks for the attention list: kept from the last check, refreshed in the background.
        self.checks: list | None = None
        self.checks_at = 0.0
        self._checks_busy = threading.Lock()
        # Round watcher: check every 20s for newly ended rounds
        self.last_round_check: datetime | None = datetime.now(timezone.utc)
        self._alerted_rounds: set[tuple[str, str, int]] = set()
        self._watcher_thread = threading.Thread(target=self._watch_rounds, daemon=True)
        self._watcher_thread.start()

    def remember_checks(self, data: object) -> None:
        if isinstance(data, list):
            self.checks, self.checks_at = data, time.monotonic()

    def refresh_checks_soon(self) -> None:
        """Re-run `room.py check` in the background when the kept result is missing or old."""
        if self.checks is not None and time.monotonic() - self.checks_at < CHECKS_MAX_AGE:
            return
        if not self._checks_busy.acquire(blocking=False):
            return

        def work() -> None:
            try:
                code, out, _ = run(self.commands.check())
                try:
                    self.remember_checks(json.loads(out) if out.strip() else None)
                except json.JSONDecodeError:
                    pass
            finally:
                self._checks_busy.release()
        threading.Thread(target=work, daemon=True).start()

    def _settings_home(self) -> Path | None:
        return self.settings_home if self.settings_home is not None else SETTINGS_HOME

    def check_ended_rounds(self) -> list[str]:
        """Check for rounds that ended since the last check and show toast notifications."""
        now = datetime.now(timezone.utc)
        settings = settings_store.load(self._settings_home())
        notif_cfg = settings.get("notifications") if isinstance(settings.get("notifications"), dict) else {}
        enabled = notif_cfg.get("enabled", True)

        rooms_dir = self.commands.rooms_dir
        if not rooms_dir or not rooms_dir.is_dir():
            self.last_round_check = now
            return []

        alerted: list[str] = []
        try:
            pdirs = sorted(rooms_dir.iterdir())
        except OSError:
            self.last_round_check = now
            return []

        for pdir in pdirs:
            if not pdir.is_dir():
                continue
            tasks_dir = pdir / "tasks"
            if not tasks_dir.is_dir():
                continue
            try:
                tdirs = sorted(tasks_dir.iterdir())
            except OSError:
                continue
            for tdir in tdirs:
                if not tdir.is_dir() or not tdir.name.startswith("T-"):
                    continue
                rounds_subdir = tdir / "rounds"
                if not rounds_subdir.is_dir():
                    continue
                try:
                    rdirs = sorted(
                        (p for p in rounds_subdir.iterdir() if p.is_dir() and p.name.isdigit()),
                        key=lambda p: int(p.name),
                    )
                except OSError:
                    continue
                for rdir in rdirs:
                    run_file = rdir / "run.json"
                    if not run_file.is_file():
                        continue
                    try:
                        data = json.loads(run_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not isinstance(data, dict):
                        continue

                    ts = usage_meter.parse_iso(data.get("ended_at"))
                    if ts is None:
                        continue
                    if self.last_round_check is not None and ts <= self.last_round_check:
                        continue

                    key = (pdir.name, tdir.name, int(rdir.name))
                    if key in self._alerted_rounds:
                        continue
                    self._alerted_rounds.add(key)

                    hint = data.get("verdict_hint")
                    if not hint or hint not in ("READY_FOR_REVIEW", "NEEDS_ATTENTION", "NEEDS_ANSWER"):
                        hint = "READY_FOR_REVIEW" if data.get("run_status") == "COMPLETED" and not data.get("warnings") else "NEEDS_ATTENTION"

                    msg = f"{tdir.name} finished: {hint}"
                    alerted.append(msg)
                    if enabled:
                        notify.toast(msg)

        self.last_round_check = now
        return alerted

    def _watch_rounds(self, interval: float = ROUND_WATCH_INTERVAL) -> None:
        while not self._stopping.wait(interval):
            try:
                self.check_ended_rounds()
            except Exception:
                pass

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def watch_idle(self) -> None:
        while not self._stopping.wait(15):
            if time.monotonic() - self.last_seen > self.idle_s:
                self.stop()

    def stop(self) -> None:
        if not self._stopping.is_set():
            self._stopping.set()
            threading.Thread(target=self.shutdown, daemon=True).start()

    def server_close(self) -> None:
        self._stopping.set()
        super().server_close()


class _RawResponse:
    def __init__(self, body: bytes, ctype: str):
        self.body = body
        self.ctype = ctype


class Handler(BaseHTTPRequestHandler):
    server: UIServer
    server_version = "Foreman"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:   # noqa: A002 - never log URLs (they carry the token)
        return

    # ------------------------------------------------------------------ plumbing

    def _headers(self) -> dict[str, str | None]:
        return {k: self.headers.get(k) for k in ("host", "origin", "sec-fetch-site", "content-type",
                                                 TOKEN_HEADER.lower())}

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: object, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), TYPES["json"])

    def _drain_small_body(self) -> None:
        if self.command not in ("POST", "PUT"):
            return
        try:
            length = int(self.headers.get("content-length") or 0)
        except ValueError:
            return
        if 0 < length <= MAX_BODY:
            try:
                self.connection.settimeout(0.05)
                self.rfile.read(length)
            except OSError:
                pass
            finally:
                self.connection.settimeout(None)

    def _refuse(self, status: int = 403) -> None:
        self._drain_small_body()
        self.close_connection = True
        self._send(status, b"", "text/plain")

    def _guard(self) -> tuple[str, dict] | None:
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        reason = check_request(self.command, parts.path, (query.get("t") or [None])[0], self._headers(),
                               self.server.token, self.server.port)
        if reason:
            self._refuse(405 if reason == "method not allowed" else 403)
            return None
        self.server.touch()
        return parts.path, query

    def _body(self) -> dict:
        length = int(self.headers.get("content-length") or 0)
        if length > MAX_BODY:
            raise InvalidInput("request too large")
        data = json.loads(self.rfile.read(length) or b"{}") if length else {}
        if not isinstance(data, dict):
            raise InvalidInput("request body must be a JSON object")
        return data

    # ------------------------------------------------------------------ verbs

    def do_GET(self) -> None:   # noqa: N802
        guarded = self._guard()
        if not guarded:
            return
        path, query = guarded
        if path == "/":
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        self._api("GET", path, query, {})

    def do_POST(self) -> None:   # noqa: N802
        guarded = self._guard()
        if not guarded:
            return
        path, query = guarded
        try:
            body = self._body()
        except (InvalidInput, ValueError) as exc:
            return self._json({"error": str(exc)}, 400)
        self._api("POST", path, query, body)

    def do_PUT(self) -> None:   # noqa: N802
        guarded = self._guard()
        if not guarded:
            return
        path, query = guarded
        try:
            body = self._body()
        except (InvalidInput, ValueError) as exc:
            return self._json({"error": str(exc)}, 400)
        self._api("PUT", path, query, body)

    def do_OPTIONS(self) -> None:   # noqa: N802 - no CORS, ever
        self._refuse(405)

    do_DELETE = do_PATCH = do_OPTIONS

    def _static(self, name: str) -> None:
        if name != "index.html" and not STATIC_NAME.match(name):
            return self._refuse(404)
        path = STATIC / name
        if not path.is_file() or not inside(path, STATIC):
            return self._refuse(404)
        ext = name.rsplit(".", 1)[1]
        data = path.read_bytes()
        if ext in ("html", "css", "js"):
            data = data.replace(b"{{TOKEN}}", self.server.token.encode("ascii"))
        if name == "index.html":
            data = data.replace(b"{{HTML_ATTRS}}", html_attrs(load_prefs()))
        self._send(200, data, TYPES[ext])

    # ------------------------------------------------------------------ API

    def _api(self, method: str, path: str, query: dict, body: dict) -> None:
        route = ROUTES.get((method, path))
        if not route:
            return self._json({"error": "not found"}, 404)
        try:
            result = route(self, query, body)
            if isinstance(result, _RawResponse):
                self._send(200, result.body, result.ctype)
            else:
                self._json(result)
        except InvalidInput as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:   # noqa: BLE001 - report, keep serving
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _room_json(self, argv: list[str], timeout: float = 120) -> dict:
        code, out, err = run(argv, timeout)
        try:
            data = json.loads(out) if out.strip() else None
        except json.JSONDecodeError:
            data = None
        return {"code": code, "data": data, "output": out if data is None else "", "error": err.strip()}

    def api_info(self, query: dict, body: dict) -> dict:
        c = self.server.commands
        return {"tool_home": str(TOOL_HOME), "room_py": str(TOOL_HOME / "room.py"), "rooms_dir": str(c.rooms_dir),
                "readme": str(TOOL_HOME.parent / ".github" / "README.md"),
                "python": sys.executable, "default_rooms_dir": c.rooms_dir == DEFAULT_ROOMS_DIR.resolve()}

    def api_about(self, query: dict, body: dict) -> dict:
        def read(name: str) -> str:
            try:
                return (TOOL_HOME / name).read_text(encoding="utf-8")
            except OSError:
                return ""
        license_text = read("LICENSE")
        changelog = parse_changelog(read("CHANGELOG.md"))
        version = __version__
        released = next((r["date"] for r in changelog if r["version"] == version), "")
        return {"version": version, "released": released, "copyright": copyright_line(license_text),
                "license": license_text.splitlines()[0].strip() if license_text else "",
                "changelog": changelog}

    def api_machine(self, query: dict, body: dict) -> dict:
        res = self._room_json(self.server.commands.check())
        self.server.remember_checks(res["data"])
        return res

    def api_rooms(self, query: dict, body: dict) -> dict:
        res = self._room_json(self.server.commands.list())
        if isinstance(res["data"], list):
            for row in res["data"]:
                if not isinstance(row, dict) or row.get("error") or not row.get("name"):
                    continue
                try:
                    room_dir = self.server.commands.room_dir(str(row["name"]))
                except InvalidInput:
                    continue
                latest = row.get("latest")
                if isinstance(latest, dict) and latest.get("task"):
                    ab = _task_accepted_by(room_dir, str(latest["task"]))
                    if ab:
                        latest["accepted_by"] = ab
                for ev in row.get("recent") or []:
                    if isinstance(ev, dict) and ev.get("event") == "task_accepted" and ev.get("task"):
                        ab = _task_accepted_by(room_dir, str(ev["task"]))
                        if ab:
                            ev["accepted_by"] = ab
                row["tasks"] = _room_tasks_summary(room_dir)
            self.server.refresh_checks_soon()
            res["attention"] = attention.collect(res["data"], self.server.checks)
        return res

    def api_show(self, query: dict, body: dict) -> dict:
        room, tid = (query.get("room") or [""])[0], (query.get("task") or [""])[0]
        res = self._room_json(self.server.commands.show(room, tid))
        if isinstance(res.get("data"), dict) and res["data"].get("task"):
            try:
                room_dir = self.server.commands.room_dir(room)
            except InvalidInput:
                return res
            ab = _task_accepted_by(room_dir, str(res["data"]["task"]))
            if ab:
                res["data"]["accepted_by"] = ab
        return res

    def api_doctor(self, query: dict, body: dict) -> dict:
        return self._room_json(self.server.commands.doctor(str(body.get("room", ""))))

    def api_detect(self, query: dict, body: dict) -> dict:
        folder = Path(str(body.get("path") or "").strip())
        if not folder.is_absolute() or not folder.is_dir():
            raise InvalidInput("choose an existing folder (a full path such as D:\\Code\\my-app)")
        top = _git(folder, "rev-parse", "--show-toplevel")
        if top is None:
            return {"is_repo": False, "path": str(folder.resolve())}
        repo = Path(top).resolve()
        dirty = _git(repo, "status", "--porcelain")
        name = suggest_room_name(str(repo))
        return {"is_repo": True, "path": str(repo), "picked_subfolder": repo != folder.resolve(),
                "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "main",
                "dirty": len(dirty.splitlines()) if dirty else 0, "name": name,
                "name_taken": (self.server.commands.room_dir(name) / "room.toml").exists(),
                **stacks.detect(repo)}

    def api_pick_folder(self, query: dict, body: dict) -> dict:
        code, out, err = run([console_python(), str(PICK_FOLDER)], timeout=600)
        path = out.strip()
        return {"path": path or None, "available": code != 3, "error": err.strip() if code not in (0, 3) else ""}

    def api_init(self, query: dict, body: dict) -> dict:
        c = self.server.commands
        argv = c.init(str(body.get("room", "")), str(body.get("repo", "")), str(body.get("base", "")),
                      body.get("verify"), body.get("protect"), body.get("deny"))
        code, out, err = run(argv)
        result = {"init": {"code": code, "output": out.strip(), "error": err.strip()}, "doctor": None}
        if code == 0:
            result["doctor"] = self._room_json(c.doctor(str(body["room"])))
        return result

    def _simple(self, argv: list[str]) -> dict:
        code, out, err = run(argv)
        return {"code": code, "output": out.strip(), "error": err.strip()}

    def api_pause(self, query: dict, body: dict) -> dict:
        return self._simple(self.server.commands.pause(str(body.get("room", "")), str(body.get("reason", ""))))

    def api_unpause(self, query: dict, body: dict) -> dict:
        return self._simple(self.server.commands.unpause(str(body.get("room", ""))))

    def api_stop(self, query: dict, body: dict) -> dict:
        name = body.get("room") if "room" in body else body.get("project", "")
        return self._simple(self.server.commands.stop(str(name), str(body.get("reason", ""))))

    def api_live(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or [""])[0]
        room_dir = self._project_dir_checked(name)
        raw_offset = (query.get("offset") or ["0"])[0]
        try:
            offset = int(raw_offset)
        except ValueError:
            raise InvalidInput("offset must be a non-negative integer") from None
        if offset < 0:
            raise InvalidInput("offset must be a non-negative integer")
        try:
            return live.live_status(room_dir, offset)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None

    def api_task_timeline(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or query.get("room") or [""])[0]
        raw_tid = (query.get("task") or [""])[0]
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, raw_tid)
        try:
            return live.task_timeline(room_dir, tid)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None

    def api_open_folder(self, query: dict, body: dict) -> dict:
        room_dir = self.server.commands.room_dir(str(body.get("room", "")))
        target = room_dir / "tasks" / task_id(str(body["task"])) if body.get("task") else room_dir
        if not target.is_dir() or not inside(target, room_dir):
            raise InvalidInput("folder not found")
        if not hasattr(os, "startfile"):
            raise InvalidInput("opening folders is supported on Windows only")
        os.startfile(str(target.resolve()))   # noqa: S606 - a folder inside the room, opened in Explorer
        return {"opened": str(target.resolve())}

    def api_prefs(self, query: dict, body: dict) -> dict:
        return save_prefs(body)

    def _setup_view(self, marks: dict) -> dict:
        check = self._room_json(self.server.commands.check())
        rooms = self._room_json(self.server.commands.list())
        checks = check["data"] if isinstance(check["data"], list) else []
        checks = checks + [{"check": "tokeneconomizer", "level": "OK" if token_economizer.detect() else "FAIL", "text": ""}]
        room_rows = rooms["data"] if isinstance(rooms["data"], list) else []
        return {"catalog": setup.catalog(), "checks": checks, "images": setup.illustrations(STATIC / "setup"),
                **setup.statuses(checks, room_rows, marks)}

    def api_report(self, query: dict, body: dict) -> dict:
        """Read-only report for one room (docs/UI-DESIGN.md §8)."""
        room_dir = self.server.commands.room_dir((query.get("room") or [""])[0])
        if not (room_dir / "room.toml").is_file():
            raise InvalidInput("project not found")
        try:
            report = reports.build_report(room_dir, (query.get("range") or ["all"])[0])
            for t in report.get("tasks") or []:
                if isinstance(t, dict) and t.get("id"):
                    ab = _task_accepted_by(room_dir, str(t["id"]))
                    if ab:
                        t["accepted_by"] = ab
            if isinstance(report.get("counts"), dict):
                report["counts"]["auto_accepted"] = sum(
                    1 for t in (report.get("tasks") or [])
                    if isinstance(t, dict) and t.get("accepted_by") == "autoaccept"
                )
            prefs = load_prefs()
            report["baseline"] = prefs["baselines"].get(room_dir.name)
            report["start"] = prefs["starts"].get(room_dir.name)
            return report
        except (ValueError, RoomError) as exc:
            raise InvalidInput(str(exc)) from None

    def api_report_tokens(self, query: dict, body: dict) -> dict:
        """TokenEconomizer's numbers for the room's repository, read-only; status None when unavailable."""
        room_dir = self.server.commands.room_dir((query.get("room") or [""])[0])
        if not (room_dir / "room.toml").is_file():
            raise InvalidInput("project not found")
        if not token_economizer.state_dir().is_dir():
            return {"installed": False, "status": None}
        try:
            repo = Path(config.load_room_config(room_dir / "room.toml")["project"]["repo"])
        except (RoomError, KeyError, TypeError):
            return {"installed": True, "status": None}
        return {"installed": True, "status": token_economizer.status(repo)}

    def api_setup_prompt(self, query: dict, body: dict) -> dict:
        """The starter prompt for "Let your manager set it up for you", in the page's language."""
        return starter.starter_prompt(load_prefs()["lang"], (query.get("name") or [""])[0],
                                      (query.get("repo") or [""])[0], self.server.commands.rooms_dir)

    def api_setup(self, query: dict, body: dict) -> dict:
        return self._setup_view(load_prefs()["setup"])

    def api_setup_mark(self, query: dict, body: dict) -> dict:
        if body.get("reset") is True:
            marks: dict = {}
        else:
            try:
                marks = setup.apply_mark(load_prefs()["setup"], body.get("step"), body.get("mark"))
            except ValueError as exc:
                raise InvalidInput(str(exc)) from None
        save_prefs({"setup": marks})
        return self._setup_view(marks)

    def _settings_home(self) -> Path | None:
        return self.server.settings_home if self.server.settings_home is not None else SETTINGS_HOME

    def api_settings_get(self, query: dict, body: dict) -> dict:
        return settings_store.load(self._settings_home())

    def api_settings_put(self, query: dict, body: dict) -> dict:
        updates = body.get("updates")
        notifications = body.get("notifications")
        usage = body.get("usage")
        models = body.get("models")
        ui = body.get("ui")
        if updates is not None and not isinstance(updates, dict):
            raise InvalidInput("updates must be a JSON object")
        if notifications is not None and not isinstance(notifications, dict):
            raise InvalidInput("notifications must be a JSON object")
        if usage is not None and not isinstance(usage, dict):
            raise InvalidInput("usage must be a JSON object")
        if models is not None and not isinstance(models, dict):
            raise InvalidInput("models must be a JSON object")
        if ui is not None and not isinstance(ui, dict):
            raise InvalidInput("ui must be a JSON object")
        if updates is None and notifications is None and usage is None and models is None and ui is None:
            raise InvalidInput("nothing to save: send updates, notifications, usage, models, or ui")
        try:
            return settings_store.save(
                self._settings_home(),
                updates=updates,
                notifications=notifications,
                usage=usage,
                models=models,
                ui=ui,
            )
        except ValueError as exc:
            raise InvalidInput(str(exc)) from None

    def api_usage(self, query: dict, body: dict) -> dict:
        return usage_meter.meter(self.server.commands.rooms_dir, settings_store.load(self._settings_home()))

    def api_update_status(self, query: dict, body: dict) -> dict:
        return {"status": settings_store.update_status(self._settings_home()), "current": __version__}

    def api_models(self, query: dict, body: dict) -> dict:
        if (query.get("refresh") or [""])[0] != "1":
            cached = _cached_models(self.server.commands.rooms_dir)
            if cached:
                return {"ok": True, "models": cached["list"], "error": "", "cached_at": cached["at"]}
        return agy_models(timeout=30)

    def _project_dir_checked(self, name: object) -> Path:
        if not isinstance(name, str):
            raise InvalidInput("project name: use 1-40 lower-case letters, digits and dashes")
        room_dir = self.server.commands.room_dir(name)
        if not (room_dir / "room.toml").is_file():
            raise InvalidInput("project not found")
        return room_dir

    def _task_dir_checked(self, room_dir: Path, raw_tid: object) -> tuple[str, Path, Path]:
        if not isinstance(raw_tid, str):
            raise InvalidInput("task id must look like T-0001")
        tid = task_id(raw_tid)
        tdir = room_dir / "tasks" / tid
        task_md = tdir / "task.md"
        if not inside(tdir, room_dir) or not task_md.is_file():
            raise InvalidInput("task not found")
        return tid, tdir, task_md

    def _project_status_data(self, name: str) -> dict:
        res = self._room_json(self.server.commands.status(name))
        data = res["data"]
        if res["code"] != 0 or not isinstance(data, dict):
            raise InvalidInput(res["error"] or "could not check project status")
        return data

    def _project_is_running(self, name: str) -> bool:
        """Check whether a round is running or the room lock is held, the same way `status` does."""
        data = self._project_status_data(name)
        lock_info = data.get("lock")
        if isinstance(lock_info, dict) and lock_info.get("alive"):
            return True
        running = data.get("running")
        if isinstance(running, dict) and (running.get("dispatcher_alive") or running.get("agent_alive")):
            return True
        return False

    def api_suggest(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or [""])[0]
        raw_tid = (query.get("task") or [""])[0]
        room_dir = self._project_dir_checked(name)
        tid, _, task_md_path = self._task_dir_checked(room_dir, raw_tid)
        task_md_text = task_md_path.read_text(encoding="utf-8-sig")
        settings = settings_store.load(self._settings_home())
        suggestion = model_suggest.suggest(task_md_text, settings)
        return {
            "project": room_dir.name,
            "task": tid,
            "model": suggestion["model"],
            "reason": suggestion["reason"],
        }

    def api_dispatch(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, tdir, task_md_path = self._task_dir_checked(room_dir, body.get("task"))

        state_path = tdir / "task-state.json"
        if not state_path.is_file():
            raise InvalidInput("task state not found")
        try:
            task_state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raise InvalidInput("could not read task state") from None
        if not isinstance(task_state, dict):
            raise InvalidInput("could not read task state")

        status = task_state.get("status")
        if status not in ("DRAFT", "REWORK_READY"):
            raise InvalidInput(f"{tid} is {status}; dispatch needs DRAFT or REWORK_READY")

        if (room_dir / "PAUSE").exists():
            raise InvalidInput("project is paused; unpause it before dispatching")

        lock_path = room_dir / lock.LOCK_NAME
        if lock_path.exists() and lock.holder_alive(lock_path):
            raise InvalidInput("cannot dispatch while a round is running")

        room_state_path = room_dir / "state.json"
        if room_state_path.is_file():
            try:
                room_state = json.loads(room_state_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                room_state = {}
            if isinstance(room_state, dict):
                running = room_state.get("running")
                if isinstance(running, dict) and (
                    proc.is_alive(running.get("dispatcher_pid"), running.get("dispatcher_image"))
                    or proc.is_alive(running.get("agent_pid"), running.get("agent_image"))
                ):
                    raise InvalidInput("cannot dispatch while a round is running")
                open_task = room_state.get("open_task")
                if isinstance(open_task, str) and open_task and open_task != tid:
                    raise InvalidInput(f"task {open_task} is open; accept or reject it first")

        raw_model = body.get("model")
        req_model = ""
        if raw_model is not None:
            if not isinstance(raw_model, str):
                raise InvalidInput("model must be a string")
            req_model = raw_model.strip()
            if req_model and not config._MODEL.match(req_model):
                raise InvalidInput(f"invalid model id: {req_model}")

        task_md_text = task_md_path.read_text(encoding="utf-8-sig")
        try:
            meta, _ = config.parse_task(task_md_text)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None

        if req_model:
            chosen_model = req_model
        else:
            settings = settings_store.load(self._settings_home())
            chosen_model = model_suggest.suggest(task_md_text, settings)["model"]

        current_model = (meta.get("model") or "").strip() if isinstance(meta.get("model"), str) else ""
        if chosen_model and chosen_model != current_model:
            try:
                model_suggest.set_task_model(task_md_path, chosen_model)
            except RoomError as exc:
                raise InvalidInput(str(exc)) from None

        argv = self.server.commands.dispatch(room_dir.name, tid)
        log_path = tdir / "ui-dispatch.log"
        try:
            raw_pid = start_detached(argv, log_path)
        except OSError as exc:
            raise InvalidInput(f"could not start dispatch: {exc}") from None

        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        return {
            "ok": True,
            "project": room_dir.name,
            "task": tid,
            "model": chosen_model,
            "pid": pid,
            "log": str(log_path),
        }

    def api_project_settings_get(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or [""])[0]
        room_dir = self._project_dir_checked(name)
        try:
            cfg = config.load_room_config(room_dir / "room.toml")
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None
        return {
            "project": room_dir.name,
            "running": self._project_is_running(room_dir.name),
            "settings": _project_settings_view(cfg),
        }

    def api_project_settings_put(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else (query.get("project") or [""])[0]
        room_dir = self._project_dir_checked(name)
        if self._project_is_running(room_dir.name):
            raise InvalidInput("cannot change project settings while a round is running")
        updates = _validate_project_settings(body.get("settings"))
        try:
            cfg = roomtoml_edit.set_values(room_dir / "room.toml", updates)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None
        return {
            "project": room_dir.name,
            "running": False,
            "settings": _project_settings_view(cfg),
        }

    def api_review(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or [""])[0]
        raw_tid = (query.get("task") or [""])[0]
        raw_round = (query.get("round") or [""])[0].strip()
        round_no: int | None = None
        if raw_round:
            try:
                round_no = int(raw_round)
            except ValueError:
                raise InvalidInput("round must be a positive integer") from None
            if round_no < 1:
                raise InvalidInput("round must be a positive integer")
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, raw_tid)
        try:
            data = review_view.review_data(room_dir, tid, round_no=round_no)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None
        code, out, _ = run(self.server.commands.receipt(room_dir.name, tid))
        data["receipt_md"] = out if code == 0 else ""
        ab = _task_accepted_by(room_dir, tid)
        if ab:
            data["accepted_by"] = ab
        if data.get("round"):
            r_data = _read_json_dict(room_dir / "tasks" / tid / "rounds" / str(data["round"]) / "run.json")
            if r_data and isinstance(r_data.get("auto_accept"), dict):
                data["auto_accept"] = r_data["auto_accept"]
        tree_clean = False
        try:
            repo = Path(config.load_room_config(room_dir / "room.toml")["project"]["repo"])
            if repo.is_dir():
                porcelain = _git(repo, "status", "--porcelain")
                verify_block = data.get("verify") if isinstance(data.get("verify"), dict) else {}
                tree_clean = (porcelain == "") and (verify_block.get("tree_clean") is not False)
        except (RoomError, KeyError, TypeError, OSError):
            tree_clean = False
        data["tree_clean"] = tree_clean
        return data

    def api_proof_card(self, query: dict, body: dict) -> _RawResponse:
        name = (query.get("project") or query.get("room") or [""])[0]
        raw_tid = (query.get("task") or [""])[0]
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, raw_tid)
        try:
            svg = proof_card.build_svg(room_dir, tid)
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None
        return _RawResponse(svg.encode("utf-8"), f"{TYPES['svg']}; charset=utf-8")

    def api_review_receipt(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or [""])[0]
        raw_tid = (query.get("task") or [""])[0]
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, raw_tid)
        code, out, err = run(self.server.commands.receipt(room_dir.name, tid))
        if code != 0:
            raise InvalidInput(err.strip() or out.strip() or f"receipt failed (exit {code})")
        return {"project": room_dir.name, "task": tid, "receipt_md": out}

    def api_review_verify(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, body.get("task"))
        argv = self.server.commands.verify(room_dir.name, tid)
        code, out, err = run(argv, timeout=300)
        return {"code": code, "output": out.strip(), "error": err.strip()}

    def api_review_accept(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, body.get("task"))
        argv = self.server.commands.accept(room_dir.name, tid, body.get("message"))
        return self._simple(argv)

    def api_review_rework(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, tdir, _ = self._task_dir_checked(room_dir, body.get("task"))
        raw_feedback = body.get("feedback", "")
        if raw_feedback is None:
            raw_feedback = ""
        if not isinstance(raw_feedback, str):
            raise InvalidInput("feedback must be text")
        if "\x00" in raw_feedback or len(raw_feedback) > 32768:
            raise InvalidInput("feedback must be at most 32768 characters")
        feedback_text = raw_feedback.strip()
        argv = self.server.commands.rework(room_dir.name, tid)
        res = self._simple(argv)
        if res["code"] == 0 and feedback_text:
            try:
                tstate = json.loads((tdir / "task-state.json").read_text(encoding="utf-8-sig"))
                nxt = int(tstate.get("rounds", 0)) + 1
                fb_path = tdir / "rounds" / str(nxt) / "feedback.md"
                if inside(fb_path, room_dir) and fb_path.is_file():
                    existing = fb_path.read_text(encoding="utf-8-sig")
                    if existing.startswith("## Manager notes"):
                        rest = existing[len("## Manager notes"):].lstrip("\r\n")
                        new_content = f"## Manager notes\n\n{feedback_text}\n"
                        if rest:
                            new_content += f"\n{rest}"
                    else:
                        new_content = f"## Manager notes\n\n{feedback_text}\n\n{existing}"
                    fb_path.write_text(new_content, encoding="utf-8")
                    res["feedback_path"] = str(fb_path)
            except (OSError, ValueError, TypeError):
                pass
        return res

    def api_review_reject(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, body.get("task"))
        raw_reason = body.get("reason", "")
        if raw_reason is None:
            raw_reason = ""
        argv = self.server.commands.reject(room_dir.name, tid, raw_reason)
        return self._simple(argv)

    def api_review_answer(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, tdir, _ = self._task_dir_checked(room_dir, body.get("task"))
        raw_answer = body.get("answer")
        if not isinstance(raw_answer, str):
            raise InvalidInput("answer must be text")
        if "\x00" in raw_answer:
            raise InvalidInput("answer must not contain NUL bytes")
        answer_text = raw_answer.strip()
        if not answer_text or len(answer_text) > 32768:
            raise InvalidInput("answer must be 1-32768 characters")
        draft_path = tdir / "answer-draft.txt"
        if not inside(draft_path, tdir):
            raise InvalidInput("invalid answer draft path")
        argv = self.server.commands.answer(room_dir.name, tid, draft_path)
        store.atomic_write_text(draft_path, answer_text)
        try:
            return self._simple(argv)
        finally:
            try:
                draft_path.unlink(missing_ok=True)
            except OSError:
                pass

    def api_review_rewind(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        tid, _, _ = self._task_dir_checked(room_dir, body.get("task"))
        round_no = body.get("round")
        if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1:
            raise InvalidInput("round must be a positive integer")
        argv = self.server.commands.rewind(room_dir.name, tid, round_no)
        return self._simple(argv)

    def api_queue_get(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or query.get("room") or [""])[0]
        room_dir = self._project_dir_checked(name)
        res = self._room_json(self.server.commands.queue_list(room_dir.name))
        if res["code"] != 0 or not isinstance(res["data"], dict):
            raise InvalidInput(res["error"] or "could not read queue")
        return {"project": room_dir.name, **res["data"]}

    def api_queue_post(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        action = body.get("action")
        if action in ("add", "remove", "up", "down"):
            tid = task_id(body.get("task", ""))
            builder = getattr(self.server.commands, f"queue_{action}")
            argv = builder(room_dir.name, tid)
        elif action == "autorun":
            enabled = body.get("autorun")
            if not isinstance(enabled, bool):
                raise InvalidInput("autorun must be true or false")
            argv = self.server.commands.queue_auto(room_dir.name, enabled)
        else:
            raise InvalidInput("action must be add, remove, up, down, or autorun")
        res = self._simple(argv)
        if res["code"] != 0:
            raise InvalidInput(res["error"] or res["output"] or "queue update failed")
        lst = self._room_json(self.server.commands.queue_list(room_dir.name))
        if lst["code"] != 0 or not isinstance(lst["data"], dict):
            raise InvalidInput(lst["error"] or "could not read queue")
        return {"project": room_dir.name, **lst["data"], "message": res["output"]}

    def api_heartbeat(self, query: dict, body: dict) -> dict:
        return {"ok": True}

    def _task_wizard_fields(self, body: dict, room_dir: Path | None) -> dict:
        fields = {
            "title": body.get("title"),
            "goal": body.get("goal"),
            "context": body.get("context", ""),
            "allowed_paths": body.get("allowed_paths"),
            "requirements": body.get("requirements"),
            "verify": body.get("verify"),
            "acceptance_criteria": (
                body.get("acceptance_criteria") if "acceptance_criteria" in body else body.get("acceptance")
            ),
            "timeout_minutes": body.get("timeout_minutes"),
            "model": body.get("model"),
            "effort": body.get("effort"),
            "max_rounds": body.get("max_rounds"),
            "extra_allow": body.get("extra_allow"),
        }
        if room_dir is not None and fields["timeout_minutes"] is None:
            try:
                cfg = config.load_room_config(room_dir / "room.toml")
            except RoomError as exc:
                raise InvalidInput(str(exc)) from None
            fields["timeout_minutes"] = cfg["agent"]["timeout_minutes"]
        return fields

    @staticmethod
    def _parse_new_task_output(out: str, room_dir: Path) -> tuple[str, Path]:
        for raw_line in (out or "").splitlines():
            m = re.match(r"^(T-\d{4,})\s+created:\s+(.+?)\s*$", raw_line.strip())
            if m:
                tid = task_id(m.group(1))
                path = Path(m.group(2).strip())
                if not inside(path, room_dir) or path.name != "task.md":
                    raise InvalidInput("unexpected task.md path returned by room.py new")
                return tid, path
        raise InvalidInput("could not read created task.md path from room.py new")

    def api_task_context(self, query: dict, body: dict) -> dict:
        name = (query.get("project") or query.get("room") or [""])[0]
        room_dir = self._project_dir_checked(name)
        try:
            cfg = config.load_room_config(room_dir / "room.toml")
        except RoomError as exc:
            raise InvalidInput(str(exc)) from None
        repo = Path(cfg["project"]["repo"])
        files, files_error = task_wizard.list_tracked_files(repo)
        return {
            "project": room_dir.name,
            "files": files,
            "files_error": files_error,
            "verify": list(cfg["verify"]["default_commands"]),
            "timeout_minutes": cfg["agent"]["timeout_minutes"],
            "room_model": cfg["agent"]["model"],
        }

    def api_task_preview(self, query: dict, body: dict) -> dict:
        raw_proj = body.get("project") if "project" in body else body.get("room")
        room_dir = self._project_dir_checked(raw_proj) if raw_proj else None
        fields = self._task_wizard_fields(body, room_dir)
        markdown = task_wizard.render(fields)
        settings = settings_store.load(self._settings_home())
        suggestion = model_suggest.suggest(markdown, settings)
        return {"markdown": markdown, "suggestion": suggestion}

    def api_task_create(self, query: dict, body: dict) -> dict:
        name = body.get("project") if "project" in body else body.get("room", "")
        room_dir = self._project_dir_checked(name)
        fields = self._task_wizard_fields(body, room_dir)
        rendered = task_wizard.render(fields)
        meta, _ = config.parse_task(rendered)
        argv = self.server.commands.new(room_dir.name, meta["title"])
        code, out, err = run(argv)
        if code != 0:
            raise InvalidInput(err.strip() or out.strip() or f"room.py new failed (exit {code})")
        tid, task_md_path = self._parse_new_task_output(out, room_dir)
        store.atomic_write_text(task_md_path, rendered)
        return {
            "ok": True,
            "project": room_dir.name,
            "task": tid,
            "path": str(task_md_path),
            "markdown": rendered,
        }

    def api_quit(self, query: dict, body: dict) -> dict:
        self.server.stop()
        return {"ok": True}


ROUTES = {
    ("GET", "/api/info"): Handler.api_info,
    ("GET", "/api/about"): Handler.api_about,
    ("GET", "/api/machine"): Handler.api_machine,
    ("GET", "/api/rooms"): Handler.api_rooms,
    ("GET", "/api/show"): Handler.api_show,
    ("POST", "/api/doctor"): Handler.api_doctor,
    ("POST", "/api/detect"): Handler.api_detect,
    ("POST", "/api/pick-folder"): Handler.api_pick_folder,
    ("POST", "/api/init"): Handler.api_init,
    ("POST", "/api/pause"): Handler.api_pause,
    ("POST", "/api/unpause"): Handler.api_unpause,
    ("POST", "/api/stop"): Handler.api_stop,
    ("GET", "/api/live"): Handler.api_live,
    ("GET", "/api/task-timeline"): Handler.api_task_timeline,
    ("POST", "/api/open-folder"): Handler.api_open_folder,
    ("POST", "/api/prefs"): Handler.api_prefs,
    ("GET", "/api/report"): Handler.api_report,
    ("GET", "/api/setup/prompt"): Handler.api_setup_prompt,
    ("GET", "/api/report/tokens"): Handler.api_report_tokens,
    ("GET", "/api/setup"): Handler.api_setup,
    ("POST", "/api/setup"): Handler.api_setup_mark,
    ("GET", "/api/settings"): Handler.api_settings_get,
    ("PUT", "/api/settings"): Handler.api_settings_put,
    ("GET", "/api/usage"): Handler.api_usage,
    ("GET", "/api/update-status"): Handler.api_update_status,
    ("GET", "/api/models"): Handler.api_models,
    ("GET", "/api/suggest"): Handler.api_suggest,
    ("POST", "/api/dispatch"): Handler.api_dispatch,
    ("GET", "/api/task/context"): Handler.api_task_context,
    ("POST", "/api/task/preview"): Handler.api_task_preview,
    ("POST", "/api/task"): Handler.api_task_create,
    ("GET", "/api/project-settings"): Handler.api_project_settings_get,
    ("PUT", "/api/project-settings"): Handler.api_project_settings_put,
    ("GET", "/api/review"): Handler.api_review,
    ("GET", "/api/proof-card"): Handler.api_proof_card,
    ("GET", "/api/review/receipt"): Handler.api_review_receipt,
    ("POST", "/api/review/verify"): Handler.api_review_verify,
    ("POST", "/api/review/accept"): Handler.api_review_accept,
    ("POST", "/api/review/rework"): Handler.api_review_rework,
    ("POST", "/api/review/rewind"): Handler.api_review_rewind,
    ("POST", "/api/review/reject"): Handler.api_review_reject,
    ("POST", "/api/review/answer"): Handler.api_review_answer,
    ("GET", "/api/queue"): Handler.api_queue_get,
    ("POST", "/api/queue"): Handler.api_queue_post,
    ("POST", "/api/heartbeat"): Handler.api_heartbeat,
    ("POST", "/api/quit"): Handler.api_quit,
}
