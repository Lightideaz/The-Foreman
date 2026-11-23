# The Foreman — Local UI design

**Status:** approved and built · 2026-11-21 (fonts: option B)
**Goal:** make first-time setup and day-to-day monitoring easy for a new user, without moving any decision
away from the manager agent.

---

## 1. Scope

| The UI does | The UI never does |
|---|---|
| Check this machine's prerequisites and explain fixes | Download or run an installer |
| Add a project: pick a folder, detect the stack, prefill settings, `init`, `doctor` | Create, dispatch, verify, rework, accept or reject tasks |
| Show every room: open task, round, running time, last evidence | Edit task files, room state or git |
| Pause / Unpause a room, Stop a running round, open a report or task folder | Handle passwords, tokens or the agy sign-in |
| Copy the manager-agent instructions | Talk to the network (no CDN, no fonts, no telemetry) |

Dispatch, review and accept stay with the manager agent. The UI is a window onto `room.py`, not a second
manager.

## 2. Screens

Since 1.2 the look is a calm desktop-app style: a sidebar (views, the rooms with a status dot, a machine
status card), a greeting header, three stat cards with dot-matrix numbers, hairline panels, uppercase mono
status chips. Light mode is a warm off-white; dark mode is near-black with one lime accent. The page follows
the Windows app theme through `prefers-color-scheme`; the button beside the name in the sidebar cycles
System → Light → Dark. The choice is saved in `app/ui-prefs.json` (git-ignored), not in browser storage,
because every launch gets a new port and so a new browser origin; the server writes it onto `<html>` before
the page loads, so there is no flash. The home page also shows a
**Recent activity** feed (the newest events of every room, from `list --json`), and a floating pill with a
live timer while a round runs. Keys `1`–`4` switch views and `N` opens the new-room wizard.
(1.0–1.1 used the light-coffee identity from the design canvas; it was replaced on 2026-11-21.)

### 2.1 Setup (machine checks)

One card per prerequisite, each with a status chip and, when not OK, one plain-language fix line and a link.

| Check | How | Fix hint when missing |
|---|---|---|
| Python ≥ 3.11 | `sys.version_info` | Link to python.org/downloads |
| Git ≥ 2.40 | `git --version` | Link to git-scm.com/downloads |
| agy CLI | file exists at the configured path, `agy --version` | Link to the official Antigravity download page; "set the path" field |
| agy version vs tested | compare with `tested_version` | "Works, but untested with this version" (amber) |
| agy sign-in | **Not checked automatically** (every known check costs a model call) | "Open a terminal and run `agy` once to sign in" |
| Antigravity IDE running | existing process check | Info only: keep its agent idle during dispatches |

Links open in the default browser only when the user clicks them. Nothing is fetched by the UI.

### 2.2 Rooms dashboard (home)

Matches the canvas layout: left column *This machine* summary + espresso *How it works* card; centre a card
per room; right column *Last round evidence* and *Your manager agent* (Copy instructions).

Room card: name, repo path and base branch (mono), status chip (Idle · Running · Awaiting review · Paused ·
Problem), open task id and title, round *n of max*, running time, and these actions:

| Action | Shown when | Runs | Guard |
|---|---|---|---|
| Pause room / Unpause | always | `room.py --room X pause "<reason>"` / `unpause` | reason field |
| Stop round | a round is running | `room.py --room X stop --reason "<reason>"` | confirm dialog: "Partial work is snapshotted; nothing is deleted" |
| Open report | a round has `report.md` | `room.py --room X show T-NNNN` → rendered in a side panel as escaped text | read-only |
| Open task folder | a task exists | Windows Explorer on that folder | path must resolve inside the room folder |
| Run doctor | always | `room.py --room X doctor --json` | results shown with fix hints |

The page refreshes every 5 s while a round runs, every 30 s otherwise.

### 2.3 Add-a-project wizard (4 steps)

1. **Folder.** "Browse…" opens the native Windows folder dialog (Python's built-in `tkinter.filedialog`, run
   in a short child process). A text field accepts a pasted path as a fallback. The folder must be a git
   repository; the base branch defaults to the current branch and is editable. Room name defaults to the
   folder name (lower-case, `[a-z0-9-]`).
2. **Stack.** The UI reads marker files (never runs anything in the repo) and shows what it found, each
   suggestion with a checkbox, unticked items dropped:

   | Marker | Suggested `verify.default_commands` | Extra executor deny rules |
   |---|---|---|
   | `package.json` + lockfile (npm and others) | `<pm> run typecheck`, `<pm> test`, `<pm> run lint` — only scripts that exist | the detected package manager, if not already denied |
   | `pyproject.toml` / `requirements*.txt` / `setup.py` | `python -m pytest` if pytest is configured, else `python -m unittest discover` | `poetry`, `pipenv` when present |
   | `gradlew.bat` | `.\gradlew.bat test` | none (the sandbox has no network) |
   | `mvnw.cmd` / `pom.xml` | `.\mvnw.cmd -q test` / `mvn -q test` | none (the sandbox has no network) |
   | `Cargo.toml` | `cargo test` | `cargo (add\|install\|update\|publish)` |
   | `go.mod` | `go test ./...` | `go (get\|install\|mod)` |
   | `*.sln` / `*.csproj` | `dotnet test` | `dotnet (add\|restore\|tool\|new)` |
   | `composer.json` | `composer test` if scripted | `composer` |

   Suggested `policy.protected_paths` (checkboxes, off by default): CI config (`.github/`), lockfiles,
   migrations folders when found. Commands stay editable text; the user confirms every line.
3. **Review.** A plain summary: "The manager will verify with: …", "The executor may not run: …",
   "These paths need your approval to change: …". Free-text verify commands are the user's own
   configuration; the screen says they will run outside the sandbox when the manager calls `verify`.
4. **Create and check.** Runs `init` with the confirmed values, then `doctor --json`, and shows each result
   with a fix hint. A green result ends with "Copy agent instructions" for this room.

## 3. Technical design

### 3.1 Shape

```text
Foreman.cmd                   (tool root) double-click launcher: runs app\foreman_ui.py with pythonw
app/foreman_ui.py             entry: start server, open the default browser, print the URL
app/foreman_ui/
  server.py                   http.server on 127.0.0.1, token checks, JSON API, static files
  commands.py                 builds argv lists for room.py from UI actions (pure, tested)
  stacks.py + stacks.toml     stack detection from marker files (pure, tested)
  pick_folder.py              tkinter folder dialog, prints the chosen path, exits
  static/index.html app.css app.js   vanilla HTML/CSS/JS, tokens as CSS variables
```

Python standard library only. No build step, no npm, no framework.

`room.py` stays the single source of truth: every read and write goes through it as a child process
(`subprocess.run([sys.executable, room.py, …])`, argument list, never a shell). The UI does not import
`connect_room` internals and never writes room files itself.

The stack catalogue names package managers, so it lives in `foreman_ui/stacks.toml`, outside the folders
the project-neutrality test scans. The neutrality test is extended to the rest of `foreman_ui/`.

### 3.2 Small `room.py` additions (so the UI never parses text or edits TOML)

| Addition | Why |
|---|---|
| `list --json [--rooms-dir DIR]` | dashboard rows: each room's status and its latest round's evidence |
| `doctor --json`, each result with a `hint` | structured results; hints help the manager agent too |
| `check [--json]` (no `--room`) | machine checks for the Setup screen before any room exists |
| `show T-NNNN --json` | evidence card: commands, exit codes, warnings |
| `init --verify CMD` (repeatable), `--protect PATH` (repeatable), `--deny RULE` (repeatable) | the wizard's confirmed values written by `init` itself |

All additions are backwards compatible; the existing 77 tests stay unchanged. The UI passes full room
paths to `--room`, so `foreman_ui.py --rooms-dir DIR` can point it at another rooms folder.

### 3.3 Security model

The UI is a local control panel for one user on one machine. It is **not** reachable from the network and
offers no remote access.

| Threat | Control |
|---|---|
| Access from another machine | Server binds `127.0.0.1` only, never `0.0.0.0`. No option to change it. |
| Another local program or web page calling the API | Random port (OS-assigned) and a 32-byte per-launch token (`secrets.token_urlsafe`). The browser is opened at `/?t=<token>`. Every request, page and API, must carry the token (query on the page and static files, `X-Foreman-Token` header on API calls), compared with `hmac.compare_digest`. A missing or wrong token → 403 with no body. The token stays in the address bar so a reload works; it is worthless once the UI exits, and `Referrer-Policy: no-referrer` keeps it out of outgoing links. No cookies: they would be shared with every other port on 127.0.0.1. |
| A malicious web page in the same browser (CSRF, DNS rebinding) | No CORS headers at all. API calls need the custom header, which forces a preflight that is refused. `Host` must equal `127.0.0.1:<port>`; `Origin`, when present, must equal the UI's own origin. |
| Injected markup from reports or task files | Agent output is shown as text (`textContent`), never as HTML. Strict CSP: `default-src 'none'`, scripts, styles and fetches from `'self'` only, `frame-ancestors 'none'`. |
| Command injection | Fixed allowlist of `room.py` sub-commands (`check list status show doctor init pause unpause stop`). Argument lists, no shell. Room names match `^[a-z0-9][a-z0-9-]{0,39}$`. "Open folder" accepts only paths that resolve inside that room's folder. |
| Leaking the token | Never logged, never written to disk, gone when the process exits. The console prints the URL once. |
| Forgotten server | Exits on Ctrl+C, on the Quit button, or 10 minutes after the last page heartbeat. |
| Secrets | The UI never asks for, stores or displays passwords, tokens or API keys. agy sign-in happens in agy. |

### 3.4 Fonts

A local UI must not call a font service, so the fonts ship in `foreman_ui/static/fonts/`, all under the SIL
Open Font License 1.1 (license files beside them), about 115 KB in total:

| Font | Use | Source |
|---|---|---|
| Inter (variable, Latin) | all UI text | `@fontsource-variable/inter` 5.1.0 |
| IBM Plex Mono 400/500 (Latin-1) | paths, commands, chips | `@ibm/plex-mono` 2.5.0 |
| Doto 700 (Latin) | the big stat numbers and the round timer | `@fontsource/doto` 5.1.0 |

Characters outside these subsets fall back to Segoe UI / Consolas.

## 4. Tests (non-UI logic)

- `stacks.py`: each marker set → expected commands and deny rules; mixed repos; missing scripts not suggested;
  nothing executed in the repo.
- `commands.py`: each UI action → exact argv; room-name and path validation; refuses sub-commands outside the
  allowlist.
- `server.py` request checks: token required on every route, constant-time compare, wrong `Host` /
  foreign `Origin` refused, no CORS headers in any response, open-folder path containment.
- New `room.py` flags: `--json` outputs parse; `init --verify/--protect/--deny` write valid `room.toml` and
  settings that `doctor` accepts.

## 5. Out of scope for v1

Task authoring, any write to tasks, multi-user access, remote access, auto-update, an installer,
non-Windows support.

## 6. Decisions (2026-11-21)

1. Design approved.
2. Fonts: option B (bundled IBM Plex subsets).
3. Folder dialog: `tkinter` in a child process; a pasted path is the fallback.
4. 1.2: new look (sidebar layout, light and dark following Windows), replacing the light-coffee identity.

## 7. Get started page (1.3)

A calm "Get started" page takes a new user from a fresh clone to a first delegated task without other docs.
It replaces today's **Setup** page (its checks move into steps 1–4) and reuses the **New room** wizard in step 6.

### 7.1 Layout

- Page header, then a progress panel: "Step *n* of 7", seven segments (done = green, current = filled,
  future = hairline), and a quiet **Start over** link.
- One vertical list of accordion cards. Only the current step is open; done steps collapse to one line with
  a green check and either **VERIFIED BY CHECK** (and the detected version) or **MARKED DONE BY YOU**; future
  steps are dimmed but readable and can be opened to peek.
- Open card: one "why" sentence, the install command in a monospace box with a copy button that turns into
  "Copied", a quiet "Official download page ↗" link, then **Check again** (where a probe exists) and a
  checkbox **I've done this**. Right column: a 16:9 illustration slot (radius 20 px) showing the step number
  until an image is dropped in at `foreman_ui/static/setup/step-N.png` (no layout change).
- Ticking a step or a passing check opens the next step with a short height transition and scrolls it into
  view (no motion under `prefers-reduced-motion`).
- Keyboard: Tab reaches each step header; ↑ ↓ Home End move between headers; Enter/Space opens. Headers are
  buttons with `aria-expanded`; bodies are regions.

### 7.2 Steps, checks and commands

Install commands were checked against the winget catalog on 2026-11-21.

| # | Step | Automatic check (`room.py check --json`) | Install command | Official page |
|---|---|---|---|---|
| 1 | Python 3.11+ | version ≥ 3.11 | `winget install --id Python.Python.3.13 -e` | python.org/downloads/windows |
| 2 | Git | `git --version` | `winget install --id Git.Git -e` | git-scm.com/downloads/win |
| 3 | Docker Desktop *(optional)* | **new probe:** `docker` on PATH, then `docker info` (engine running) | `winget install --id Docker.DockerDesktop -e` | docs.docker.com/desktop/setup/install/windows-install |
| 4 | Antigravity CLI (agy) + sign-in | installed + version (existing); **sign-in has no check** that costs nothing, so it is ticked by the user | `winget install --id Google.AntigravityCLI -e`, then run `agy` once in a terminal | antigravity.google |
| 5 | Connect your manager agent | none (ticked) | "Copy agent instructions"; paste into `CLAUDE.md`, `AGENTS.md` or custom instructions | — |
| 6 | Add your first project | a room exists (`list --json`) | embedded wizard → `init` → `doctor` | — |
| 7 | Your first task | some room has a dispatched round | an example sentence to say to the manager | — |

- `check` also looks for `agy` on PATH when the default `~/.gemini/bin/agy.exe` is missing (a winget install
  may live elsewhere).
- Chips: Ready · Missing · Needs sign-in · Not running (Docker installed but stopped) · Optional · Skipped.
- Docker can be skipped ("My tests don't need it"); skipped counts as done.
- Step 5's text names `--room <your-room>` until a room exists; after step 6 the copy fills the real name.
- The UI still never downloads or runs an installer and never sees a password or token.

### 7.3 State

`app/ui-prefs.json` (git-ignored) gains `"setup": {"steps": {"1": "verified" | "marked" | "skipped"}}`.
The server validates it (step ids 1–7, those three values only). "Start over" clears it. Automatic results
are recomputed on every visit, so a passing check always wins and a failing one never hides behind an old tick.

### 7.4 Languages

- An **English / العربية** switch in the sidebar for the whole UI (not only this page), saved in
  `ui-prefs.json`; the page reloads in the new language. Arabic uses the Segoe UI system font (Inter has no
  Arabic). Output that comes from `room.py` (doctor lines, errors) and the agent instructions stay English. All copy moves to `static/i18n/en.json` and `static/i18n/ar.json`; JS reads strings by key.
- Arabic sets `dir="rtl"`; commands, paths, versions and the agent instructions stay LTR (`<bdi>`/isolated
  boxes). Latin digits in both languages.
- Arabic text never uses letter-spacing or the uppercase mono style (it breaks letter joining); chips and
  labels switch to the sans font.

### 7.5 Logos

Prerequisite cards show the tool's logo at 30 px, from these sources, kept unmodified apart from size (details and
exact changes in `static/logos/ATTRIBUTION.md`):

| Tool | Source | Terms |
|---|---|---|
| Python | python.org "Python logo" (two-colour mark) | PSF Trademark Usage Policy: allowed to refer to Python, unmodified |
| Git | git-scm.com/downloads/logos (Jason Long) | CC BY 3.0, attribution |
| Docker | docker.com brand resources (or Simple Icons `docker`, CC0 path data) | Docker brand guidelines; trademark of Docker Inc. |
| Antigravity CLI | **none in Simple Icons**; Google's brand terms restrict product logos | use a neutral terminal glyph unless you provide an asset Google allows |

### 7.6 Files and tests

- `foreman_ui/setup.py` (new, pure): step catalog (ids, probes, commands, URLs), status mapping from
  `check`/`list` JSON, prefs validation. Tests: each probe result → step status; verified beats marked;
  skipped only for optional steps; catalog sanity (winget id format, https URLs, every string key present
  in both catalogs).
- `connect_room/cli.py`: Docker probe and the `agy`-on-PATH fallback in `check`, with tests.
- Static: `index.html` (page + language switch), `app.js` (stepper, i18n), `app.css` (stepper, RTL rules),
  `i18n/*.json`, `logos/*`, `setup/` (illustration slots).

### 7.7 Decisions (2026-11-21)

1. Built in the current look (light and dark), not the earlier light-coffee tokens.
2. Version 1.3.0. One language switch for the whole UI; Arabic in Segoe UI (system font).
3. Logos: Python (python.org), Git (git-scm.com), Docker (Simple Icons); a neutral terminal glyph for agy.
4. Step illustrations drop in as `static/setup/step-N.png` or `.webp`; the server lists the ones that exist.

## 8. Reports page

Answers one question at a glance: *is the executor getting it right the first time, and is that improving?*
Read-only; a room picker and a range (7 days · 30 days · all, by task creation date).

### 8.1 Definitions (they decide every number)

| Measure | Definition |
|---|---|
| **First pass** (headline) | Round 1 completed; the first verify of round 1 (the room's own run in `run.json`, else the first `verify-manual-*.json`) passed; the verified head is the executor's snapshot, so the manager committed nothing before it; the task needed one round. |
| **Clean verify, round 1** | Round 1 completed and its first verify passed. This is what a manager usually counts by hand, so it is shown beside the headline. |
| Manager commit | A commit on `room/T-NNNN` not authored by the snapshot identity (`foreman@localhost`, or `connect-room@localhost` for older rounds). Merge commits count as hand integrations. Read with `git log base..branch` (read-only). |
| Timeout | `run_status` TIMED_OUT, or CRASHED/INTERRUPTED with a duration of at least the round limit minus one minute (older rounds recorded timeouts as CRASHED). |
| Failure by check | Commands that failed in the first failing verify, grouped by keyword: test (incl. coverage), typecheck, lint, format, other. |
| Failure class | `run.json` field from 1.4 (environment / code / flaky); absent = unknown. |
| Rates | Over finished tasks (accepted or rejected); open tasks are counted only in Outcome. |

### 8.2 Layout

1. **Tiles (5):** First pass, wide, with "after manager fixes" (clean verify) as a smaller second figure and
   one line on the gap · Outcome (accepted / rejected / open) · Median round time and rounds per task ·
   Timeouts, interruptions and permission aborts · Tasks with manager fixes.
2. **Trend line:** first pass (strong line) and clean verify (light line) with the baseline as a dashed
   amber rule; labels at the line ends, one axis 0–100%. Weekly once the data spans three weeks; before
   that, groups of five tasks. A group with fewer than five tasks is drawn hollow and labelled "(only n)".
   Under five finished tasks: "3 tasks so far — trends appear after 5."
3. **Where verify failures come from:** horizontal bars by check and by class; zero rows stay visible and
   faded; unknown is grey.
4. **Manager interventions:** counts (commits on task branches, hand integrations, accepted without verify,
   claim mismatches) and one row per task with its first manager commit subject; each row opens the task.
5. **Executor:** model and effort, median and longest round, timeouts, permission aborts, tasks with denied
   actions, verify runs per task. Per-round model/effort from 1.4; before that the room's setting.
6. **Task table:** id, title, rounds, first pass, time, warnings, outcome, accepted commit; sortable by any
   column; a row opens the task's report.
7. **Export:** Print (print CSS hides the sidebar and controls) and "Copy JSON for the manager". The JSON
   comes from `GET /api/report?room=&range=` now; a read-only `room.py report --json` follows after 1.4
   merges, sharing the same module.

Colour rule: series are neutral (text and grey); sage/amber/terracotta only for statuses; the baseline uses
amber as a reference mark. No pie charts, no 3D, inline SVG, no chart library.

### 8.3 Implementation

- `app/foreman_ui/reports.py` (new, pure): reads `task-state.json`, `run.json`, `verify-manual-*.json`,
  `events.jsonl` and branch commits through an injected git reader; every 1.4 field is optional. Fixture-room
  unit tests for each definition above, the range filter, small-data states and the 1.4 fields present/absent.
- Server: `GET /api/report` (read-only). UI: a **Reports** item in the sidebar (shortcut `R`), strings in the
  existing catalogs (English and Arabic, right to left), works at narrow widths.
- Does not touch `dispatch`, `agent`, `verify`, `lifecycle`, `cli` or `render` (being changed for 1.4).

### 8.4 Decisions

- **Headline is the strict first pass.** Clean verify is shown inside the same tile as "after manager fixes"
  and as the light line, so a manager can still compare with a hand-counted number; the gap between them is
  the manager's own fixing.
- **Baseline per room, set by the manager.** The dashed rule is drawn only when a baseline is set. It is typed
  in the trend panel and stored in `ui-prefs.json` under `baselines` (`room name → whole percent 0–100`);
  an empty field clears it. Nothing is guessed.
- **Program start per room.** A date typed in the trend panel (stored under `starts`, `room name → YYYY-MM-DD`)
  is drawn as a dotted vertical marker where it falls among the points, to compare before and after a change
  in how the room is run.
- **TokenEconomizer panel.** When the optional manager plugin is installed (its state folder exists), a small
  read-only panel shows its numbers for the room's repository: sessions, effective tokens, plugin overhead,
  loop-guard redirects, hidden tools, repository facts. They come from the plugin's own `status --json`, run
  through the launcher it writes (`~/.tokeneconomizer/bin/te.json`), with no model calls; any failure hides
  the panel. "Copy JSON" adds them under `tokeneconomizer`. See §9.
- **On a phone** the chart keeps a readable size and scrolls sideways, starting at the latest point.
- No version bump or changelog line with this page, to stay clear of the 1.4 branch; it ships with the next
  release. `room.py report --json` is added after 1.4 merges, on the same module.

## 9. Get started step 8: TokenEconomizer (optional)

An optional, recommended step for rooms whose manager is Claude Code:
[TokenEconomizer](https://github.com/microsoft/TokenEconomizer) (Microsoft Research, MIT). It hides tools the
manager does not use (through the project's `.claude/settings.local.json`, undone with
`/tokeneconomizer:toolprune restore`) and redirects a turn that loops. What it learns stays in
`~/.tokeneconomizer`. It is for the manager only, not for agy.

- The step shows the plugin's own three install commands in copy boxes (clone; `claude plugin marketplace
  add` with the clone's absolute path in forward slashes, written as a PowerShell expression run beside the
  clone; `claude plugin install tokeneconomizer@tokeneconomizer`) and the check `/tokeneconomizer:status`.
  The Foreman never runs them.
- Detected as installed when `~/.tokeneconomizer` exists or `claude plugin list` names it. It can be skipped
  like Docker, so the progress bar can still reach the end.
- It is step 8, after the first task, so the ids of steps 1–7 (and the marks saved against them) do not move.

## 10. Wording: "project", not "room"

The interface says **project / projects** (Arabic «مشروع / المشاريع») wherever it used to say room: navigation,
page titles, buttons, empty states, the Get started steps and Reports. This is text only. The `rooms/` folder,
`room.toml`, the `--room` flag, the API parameters and code identifiers keep their names; a `projects/` layout
and a `--project` alias come later, backward compatible. The per-room records folder is shown as "Records
folder", so it is not mistaken for the project's repository.

## 11. Sidebar: "Needs your attention"

Replaces the "Ready, with notes" card. A short live list across all projects, newest first (undated items last),
five at most with "Show all" (two on a phone). Each item has a coloured dot (red: something broke; amber:
waiting on you; grey: information), one line, the project and time, and one action. Copy actions copy a
ready `room.py` or PowerShell command and say so; nothing runs from the sidebar. When nothing needs the user
it shows one calm line: "All quiet" with the time and project of the last activity.

| Situation | Rule | Action |
|---|---|---|
| Waiting for review | open task `AWAITING_REVIEW`, no round running | Open review |
| Verify failed for an environment cause | newest verify of that round failed, and its failure class is `environment` (1.4) or a failed log ends with a known message (ECONNREFUSED, connection refused, Docker daemon unreachable) | Copy the Docker Desktop start command when the Docker check says the engine is stopped; else Open review |
| Executor newer than tested | machine check `agent_version` is WARN | Acceptance steps (docs/ACCEPTANCE-TESTS.md) |
| Round far longer than usual | the executor's `likely_stuck` flag (1.4), else elapsed > 2 × the project's median completed round (needs 3 rounds) | Open project (stop / continue) |
| Stale lock or interrupted round | lock holder gone, or the dispatcher is gone | Copy `stop` |
| Paused | `PAUSE` present | Copy `unpause` |

The rules are `foreman_ui/attention.py` (pure, tested on fixture projects) and come back with `GET /api/rooms`,
so the existing poll refreshes them. Machine checks are reused from the last check and re-run in the
background when older than ten minutes. The list is re-drawn only when it changes, inside a polite live
region. The tool versions moved to the Get started header and a "This computer" panel on About.
