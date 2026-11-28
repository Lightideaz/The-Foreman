# Changelog

The highlights of each release. The About page in the local UI shows this file.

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
