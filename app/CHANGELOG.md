# Changelog

The highlights of each release. The About page in the local UI shows this file.

## Unreleased

- Fewer executor turns: a preamble rule to batch reads and searches, never re-read a file and make one multi-part edit per file; a repository snapshot (at most 1.5 KB: layout, manifests, scripts, the task's files) in the first prompt (`agent.startup_snapshot`).
- Inner-loop fix prompts keep at most 8 KB of command output: the failing lines from the first root cause and the final summary, with the middle folded.
- `room report` adds a metrics line per round: agent turns, tool calls, duplicate reads, largest context, outputs that spilled to a file, and `run_command` calls that only searched.
- The executor runs with its own agy home per project (`agent.isolate_home`, on by default): your global agy plugins, MCP servers and hooks no longer load into rounds. Dispatch refuses and `doctor` fails if any appear in that home.

## 1.7.0 — 2026-12-03

- Fix: the control panel opened as a blank page (a script error in 1.6.0).
- `room.py report T [--round N]`: at most 15 lines per round (model, minutes, tokens, run status, verdict, verify and acceptance results, commits made after the agent, denied actions, warnings), so managers stop reading raw run.json and logs.
- The round snapshot commit runs no repo hooks (husky, lint-staged): a failing hook no longer loses the round's record and skips the inner loop, and no executor-editable config runs on the host before review. Repo checks belong to verify.
- The inner loop runs the task's `acceptance` commands first, then verify; acceptance commands alone start it.
- Dispatch notice `CHECK_DENIED_TO_EXECUTOR` (and a prompt line) when a verify or acceptance command matches a deny rule.
- `doctor` flags verify programs (and the `node` behind a script shim) under `%APPDATA%`, which the agy sandbox cannot read.

## 1.6.0 — 2026-11-30

- The executor can ask: a round may end with up to 5 questions (NEEDS_INPUT); `room.py answer T "..."` continues the same conversation without using a round.
- Locked manager tests: `locked = [...]` files the executor cannot edit, and `acceptance = [...]` commands that run first in every verify and gate accept.
- Model ladder: `agent.ladder` steps a failed task up to a stronger model you have; `room.py models` reads what is available; effort follows the model name, and a rejected flag is CONFIG_ERROR, not a crash.
- Risk score (LOW / MEDIUM / HIGH) per round with reasons; auto-accept only for LOW.
- Recovering an interrupted round stashes the owner's own edits instead of recording them as the executor's.
- `mark-merged` works for drafts done outside the executor.

## 1.5.3 — 2026-11-30

- The UI opens in its own app window (Microsoft Edge app mode), with a setting to use the normal browser instead.
- `check` shows Docker as optional unless the project uses the container loop.
- README: "Start with your own agent", step by step with an instruction block for your manager agent, and an Antivirus section.
- Token usage per round in the result line, review, PR receipt, reports and timeline.
- `room.py mark-merged` and the MERGED_MANUALLY status for work merged outside accept.
- Fewer false alarms: fixture secrets in tests, `...` inside strings; leftover files after a round are stashed and flagged; context files are read from the task's base.

## 1.5.2 — 2026-11-30

- A round that hits an Antigravity sign-in prompt stops within seconds as AUTH_REQUIRED, keeps no sign-in link, and does not count against the round cap.
- One tested agent version per room, set with `room.py agent-version --accept`; the version notice shows once.
- `agent.self_verify_minutes`: the executor stops waiting on its own slow test runs; the room re-runs verify on the host.
- TASK_LOOKS_BIG: a notice before launch when a task looks too big for its time limit.
- Tests no longer hang inside the executor's sandbox (taskkill and tasklist get no console input).

## 1.5.1 — 2026-11-30

- Dispatch stops in seconds when the task names repo files outside its allowed paths, with `--allow-mentioned` or `--ignore-mentioned` to go on; protected and sensitive files are never added.
- `verify.always_commands`: checks that run with every task, on dispatch and on manual verify.
- The requirement map finds tests cited as `Class.test_name` or already in the repo, so its warning means a real gap.

## 1.5.0 — 2026-11-30

- Settings page: automatic or manual updates, notifications, usage limits, models and optional sounds.
- Live view of the running round, dispatch and review from the UI, a task queue, a task wizard and a usage meter.
- Model suggestion per task and a fallback model when quota runs out; Gemini 4 Hydrogen by default.
- Red check: flags tests that pass without the change.
- Diff guards: weakened tests, placeholders, bloat, orphan code, new dependencies, phantom imports, and secrets (blocking).
- A canary secret in every round; touching it blocks the round.
- Project instruction files (AGENTS.md, GEMINI.md) in the prompt, and a PR receipt per task.
- Rewind a task to an earlier round, and record owner edits with `verify --owner-edit`.
- Opt-in auto-accept for fully clean rounds (off by default, at your own risk).
- Interface polish: live pulse, focus mode, verified stamp and a shareable proof card.
- Orange accent in the dark theme, an icon-only language switch, and right-to-left fixes.
- A new visual Guide, a timeline for past tasks, and a redesigned About page.
- No more flashing console windows on Windows.

## 1.4.0 — 2026-11-28

- Slash commands and skills off in every round to keep dispatches focused and safe.
- Per-task model and effort with fallback when quota runs out.
- Continuing a timed-out round in the same conversation without losing previous context.
- Failure classes (environment / code / flaky / timeout) to categorize verification issues accurately.
- A one-page review brief per round summarizing changes, verification evidence, and risk.
- The executor fix loop in a network-less container (off by default, shadow available) to repair code failures.
- The lessons file added to every prompt so executors avoid known pitfalls.
- Rebase on accept when the base moved during task execution.
- The requirement map connecting numbered specs to files and tests, with warnings for elided code and a stuck loop.
- Evidence pre-filled in rework feedback to streamline subsequent attempts.
- The Reports page, "Needs your attention", "Project" wording, the starter prompt and the projects/ layout with `--project`.

## 1.3.0 — 2026-11-21

- Get started: a seven-step guide from a fresh clone to your first delegated task, checking itself where it can.
- English and Arabic, right to left, with a language switch in the sidebar.
- An optional Docker check, and agy found on PATH after a winget install.
- Logos for Python, Git and Docker, and slots for step illustrations.

## 1.2.0 — 2026-11-21

- New look: a calm desktop-app layout with a sidebar, stat cards and hairline panels.
- Light and dark themes that follow your Windows setting, with a switch to pick one yourself.
- Redesigned About page with release notes and full credits.
- A page for every room: current task, its activity, last round evidence and settings.
- The app sits in a centered window, close to its sidebar, on large screens.
- Recent activity feed across all rooms, and a live timer while a round runs.
- Keyboard shortcuts: 1–4 switch views, N starts a new room.

## 1.1.0 — 2026-11-21

- Local control panel: double-click `Foreman.cmd` to set up and watch your rooms in the browser.
- Setup checks for Python, Git and the agy CLI, with links to the official downloads.
- Add-a-project wizard that detects the stack and suggests verify commands and executor rules.
- Machine-readable `list`, `doctor` and `show` output, and a room-less `check` command.
- One-folder layout: `app`, `rooms` and `Foreman.cmd`.

## 1.0.0 — 2026-11-21

- Supervised relay: one task at a time from a manager agent to the agy CLI.
- Evidence for every round: the diff, the commands that really ran, scope and secret checks.
- Sandbox by default; verification runs only after the manager has read the diff.
- Verify-gated accept: one squash commit per task, never pushed.
- Pause, stop and crash recovery built in.
