# The Foreman — Design

**Version:** 1.4 · 2026-11-22
**Status:**
- Architecture approved.
- Phase 0 complete: every former *[Phase 0]* item is confirmed and applied here. Evidence: `acceptance/RESULTS.md`.
- Phases 1–4 built and tested. v1.2 records the implementation details that refine this design (§4, §8, §9, §10, §12).
- v1.4 adds the first-pass program: slash commands off and fan-out flagged (F27), per-task model with quota fallback, `rework --continue`, failure classification, the review brief, the executor inner loop (§15), the lessons ledger, rebase on accept and the requirement map. Appendix D lists every new record field.
**Companion docs:** `IMPLEMENTATION-PLAN.md`, `ACCEPTANCE-TESTS.md`, `OPERATOR-GUIDE.md`

---

## 0. Purpose and principles

The Foreman removes manual copy-paste between **Claude Code** (manager and technical lead) and the **Antigravity CLI `agy`** (Gemini, the implementing agent). It is a small command-line utility that Claude calls when Claude decides to delegate. It is not a manager, not a daemon, not a file watcher and not a third agent.

| # | Principle | Meaning |
|---|-----------|---------|
| P1 | **Claude decides** | Nothing is dispatched unless Claude runs `room.py dispatch`. Files never trigger anything. |
| P2 | **Evidence over claims** | Git state and verification that The Foreman runs itself are the record. Gemini's report is a claim. |
| P3 | **One writer at a time** | One open task per repository. No concurrent agent edits. |
| P4 | **Nothing is destroyed automatically** | No auto-merge, no push, no reset, no clean. Rejected work stays on its branch; leftovers are stashed, never deleted. |
| P5 | **No bypassed safeguards** | No `--dangerously-skip-permissions`, no skipped git hooks. Agent permissions are an allowlist. |
| P6 | **Small and inspectable** | Python 3.11+ standard library only. Plain files: TOML, JSON, JSONL, Markdown. |
| P7 | **Honest boundaries** | Operational safeguards are labelled as such and never presented as security boundaries (§11). |

---

## 1. Verified context

### 1.1 Machine facts (verified 2026-11-19)

| Item | Value |
|------|-------|
| Claude Code | 2.1.326, bundled with the Claude desktop app, not on PATH. **v1 never launches Claude**, so its path is irrelevant. |
| Antigravity CLI | `agy` 1.5.9 at `%USERPROFILE%\.gemini\bin\agy.exe`, not on PATH |
| Gemini CLI (`gemini`) | Not installed. Not used. |
| Python | 3.12.4 (`tomllib` available) |
| Git | 2.55.0.windows.2 |
| Tool home | `C:\Tools\the-foreman` (project-neutral; §3) |
| Projects | One project under `projects/` (or legacy `rooms/`; §3.2, §3.3). Each project's specifics live in `projects/<name>/PROJECT-NOTES.md` (or `rooms/<name>/...`). |

Each project must have exactly **one** working copy that agents use. Its room names it.

### 1.2 `agy` flags used

`-p`, `--output-format stream-json`, `--mode accept-edits`, `--sandbox`, `--settings <file>`, `--json-schema <file>`, `--print-timeout <duration>`, `--conversation <id>`, `--model`, `--effort`.

### 1.3 `agy` behaviour confirmed in Phase 0 (agy 1.5.9, this host)

| # | Fact | Tests |
|---|------|-------|
| F1 | Exit code 0 and `status: "SUCCESS"` even when a permission check aborted the run and it produced no answer. **Exit code and status are never evidence.** | A1, A2c, A2d |
| F2 | An action that matches **no rule** needs approval. Headless mode auto-denies it and **ends the run immediately with no answer**: empty `response`, no `structured_output`, `denied_actions: [{action, display_name}]` (no command text), and the stderr notice `jetski: no output produced …`. | A1, A2c–A2i |
| F3 | An action that matches an explicit **deny** rule is refused, the agent **continues**, and the final answer arrives. These refusals are **not** listed in `denied_actions`; they appear only as a step error ("Matches user-configured deny rule"). | A2h, A2k |
| F4 | Rule syntax is `{"permissions": {"allow": […], "deny": […]}}`. Plain `command(X)` matches only the **exact full command**: `command(git)`, `command(node)` and `command(git add)` did not match longer commands, contrary to the docs' "prefix" wording. `command(regex:…)` is a **full match** (`regex:status` did not match `git status`), and `^…$` is accepted. Precedence is Deny > Ask > Allow. | A2f–A2i |
| F5 | `--settings` accepts inline JSON or a file path, and its values are never saved. Malformed settings → exit 1 immediately with an error on stderr. Shell-quoted inline JSON is fragile, so settings are always passed as a file. | A2b, A2c, A4 |
| F6 | `accept-edits` auto-approves workspace file edits only. | A1 |
| F7 | `--mode auto` is **not available for this account**. agy falls back to "default" mode, which ran a command with **no allow rule**. The Foreman never uses `auto` or `default`. | A2e |
| F8 | Reading a file outside the workspace needs approval, so the run ends. agy's own permission system keeps Gemini's file tools away from The Foreman's records. | A2d |
| F9 | `--sandbox` works on this host (Windows 11 build 26300): sandboxed commands run, and reading `%APPDATA%` → `EPERM`. With the sandbox on, **file rules must use absolute paths**: a relative `.env` rule broke every sandboxed command ("deny .env: non-absolute file path"). | A3, A2j, A2k |
| F10 | A tool step with state `DONE` can still be a failed command. The real result is in the tool output (`Command exited with code N`, or error text). | A2j |
| F11 | `stream-json` is NDJSON with three event types: `init` (cwd, `permission_mode`, tools); `step_update` (tool name, parameters such as `CommandLine`/`Path`, output, error, state); and `result` (the same envelope as `json`: `conversation_id`, `status`, `response`, `structured_output`, `denied_actions`, `usage`, `duration_seconds`, `num_turns`). | A2c-stream, A4 |
| F12 | Works with the Antigravity IDE closed. Two `Antigravity.exe` sidecar processes (`sidecar_sdk`, started by `cmd.exe`) live independently of runs. | A4 |
| F13 | agy writes nothing into the repo besides the requested edits. Its state lives in `~/.gemini/antigravity-cli/`. | all |
| F14 | Arabic is byte-correct in edited files and in agy's UTF-8 output. This host's ANSI code page is 1256 (`ar-SA`), so Python prints to pipes in cp1256 unless forced to UTF-8. | A1, A2b |
| F15 | Global `core.autocrlf=true`: git warns `LF will be replaced by CRLF`. | setup |
| F16 | A typical trivial run takes 20–100 s and uses about 22–33k tokens. Through room.py, with the prompt and preamble, a small task took about 135 s and 49k tokens, and the pilot about 297 s and 170k tokens. | all, Phase 5 |
| F17 | (agy 1.5.12) For a command an allow rule permits, the agent can re-run it **outside the sandbox** (a bypass option of its command tool) without any approval. The stream parameters do not show the bypass. In the pilot, `pnpm` failed in the sandbox (`EPERM` on `AppData\Roaming`), and Gemini bypassed it. | Phase 5 pilot |

| F18–F22 | (agy 1.5.14) `/teamwork`, `/swarm` and skills expand in print mode; teamwork workers' actions are missing from the stream; see `acceptance/RESULTS.md` (X1). | X1 |
| F27 | (agy 1.5.14) Deny rules named after tools (`run_workflow(*)`, `invoke_subagent(*)`, `define_subagent(*)`) are accepted silently but **match nothing**. The rule kinds the binary knows are `command`, `read_file`, `write_file`, `read_url`, `execute_url`, `download_url`, `mcp` and `unsandboxed`. `run_workflow` is checked as an unsandboxed **command**: in the sandbox model it needs approval, so it ends the round. `define_subagent` and `invoke_subagent` **ran with no approval** in the sandbox model; `invoke_subagent` appears as a step of type `subagent` with no tool details, and the subagent's own actions are not in the stream. | probes 2026-11-22 |
| F28 | (agy 1.5.14) Settings keys `disabledTools`, `excludeTools` and `tools` are rejected (`--settings: unknown setting`); no settings key removes a built-in tool. With F27, tools can be neither denied nor removed by name. | X6 |

**Key consequences** (applied in §4–§12):
- The Foreman parses the event stream itself (§8).
- Runs aborted by a permission check get their own status.
- Every round gets a narrow allowlist, and the prompt tells Gemini exactly which commands it may run (Appendix A).

---

## 2. Architecture

```
 ┌───────────────────────────────────────────┐
 │ Claude Code — manager session              │  decides · writes tasks · reviews
 │ interactive, opened by the user            │  accepts / reworks / rejects · escalates
 └──────────────────────┬────────────────────┘
                        │ runs room.py (as a background command)
                        ▼
 ┌───────────────────────────────────────────┐
 │ room.py — The Foreman                     │  lock · preflight · task branch · launch agy
 │ lives OUTSIDE the project repository       │  snapshot commit · checks · verify · records · stop
 └──────────┬─────────────────────┬──────────┘
            │ launches            │ git (all writes)
            ▼                     ▼
 ┌────────────────────┐   ┌───────────────────────────────────────┐
 │ agy -p  (Gemini)   │──▶│ Project repo — one working copy        │
 │ cwd = repo root    │   │ the repo named in the room's room.toml │
 └────────────────────┘   └───────────────────────────────────────┘
```

| Component | Owns | Never does |
|-----------|------|------------|
| **Claude** | Delegation decisions, task text, review, accept/rework/reject, escalation | Edits the repo while a task is open |
| **room.py** | Lock, state, task branches, snapshot commits, checks, verification runs, records, stop | Decides, merges without a command, pushes, deletes work |
| **agy (Gemini)** | Implementing one task in the working tree | Git writes, network, installs, touching The Foreman data |
| **User** | Goals, approvals, pause/stop, every push | — |

**Why no watcher:**
- A watcher makes "a file appeared" the decision, which violates P1.
- It creates problems this design avoids entirely: half-written files, duplicate filesystem events on Windows, reprocessing after restarts, and agents triggering each other.

**Why the manager is an interactive session:**
- An idle Claude session sends no requests, so it costs no tokens.
- Resuming a session after the prompt cache expires costs the same tokens as staying open.
- An interactive session can ask the user. A headless run denies anything that needs approval.

---

## 3. Locations

### 3.1 Tool home (outside every project repository)

```
C:\Tools\the-foreman\
  Foreman.cmd                   opens the local UI (docs/UI-DESIGN.md)
  projects\<name>\              runtime data per project (formerly rooms/; §3.2)
  rooms\<name>\                 supported for existing installs; migrated with `migrate-layout`
  app\
    room.py                     entry point
    connect_room\               package (standard library only)
    foreman_ui.py, foreman_ui\  the local UI
    prompts\gemini-preamble.md  injected before every task (Appendix A)
    templates\                  room.toml, task.md, feedback.md, PROJECT-NOTES.md, result.schema.json,
                                agy-settings.base.json
    docs\                       DESIGN, IMPLEMENTATION-PLAN, ACCEPTANCE-TESTS, OPERATOR-GUIDE, UI-DESIGN
    tests\                      unittest suite + fake agent
    acceptance\                 Phase 0 sandbox + RESULTS.md
```

- The tool home may be moved. Nothing inside a project references it, and the code computes its own location.
- One tool home serves any number of projects, one folder each.
- **The tool is project-neutral.** The code, templates and preamble contain no project names or toolchains, and a test enforces this. Everything project-specific lives in the project's folder.

### 3.2 Project layout (runtime data)

```
projects\<name>\            e.g. projects\my-app\ (formerly rooms\my-app\)
  room.toml                 project configuration (§4)
  agy-settings.base.json    agent permission rules for this project (copied from templates, then tuned)
  PROJECT-NOTES.md          project specifics Claude reads at session start: commands, conventions,
                            specs, extra permissions, prerequisites
  state.json                room/project state — written only by room.py
  events.jsonl              append-only event log
  room.lock                 exists only while a mutating command runs
  STOP_REQUESTED            transient marker written by `stop`
  PAUSE                     exists = no new dispatch (the user may create it by hand)
  HANDOFF.md                Claude's milestone handoff notes (optional)
  LESSONS.md                known pitfalls, one per line; added to every prompt (`lesson add`)
  tasks\T-0007\
    task.md                 written by Claude (§5)
    task-state.json         lifecycle — written only by room.py
    rounds\1\
      prompt.md             exact prompt sent to agy
      agy-settings.json     effective permission settings for this round
      agy-stdout.jsonl      raw event stream (stream-json)
      agy-stderr.log        raw stderr
      result.json           Gemini's structured result (extracted)
      report.md             human-readable rendering
      review.md             one-page review brief for the manager (§8)
      verify-1.log …        output of each verification command
      run.json              facts recorded by room.py (Appendix C)
    rounds\2\
      feedback.md           written by Claude before a rework round
      …
```

**Why outside the repo:**
- `git status` stays clean without ignore rules.
- The records sit outside the agent's workspace: agy runs with cwd = repo root and no `--add-dir`, so accidental edits to `run.json` or `state.json` are unlikely.
- This location is **not** a security boundary (§11).

### 3.3 Projects and Layout Migration

**Adding a project:**
1. `room.py --project <name> init --repo <path> [--base main]` creates `projects/<name>/` (or `rooms/<name>/` if `projects/` does not exist) from the neutral templates.
2. In `room.toml`, set `verify.default_commands` and `policy.protected_paths`.
3. Fill in `PROJECT-NOTES.md`.
4. Tune `agy-settings.base.json`:
   - Add deny rules for the project's own package manager. For example, the pilot project denies `pnpm add/install/exec/dlx…`.
   - If the build needs the network, either add `read_url(<domain>)` allow rules or set `sandbox = false` in `room.toml` with a reason in the notes. A Gradle dependency download is one such case.
5. Run `room.py --project <name> doctor`.

**Resolution order:**
- A project name is resolved from `<tool home>/projects/<name>/` first, then `<tool home>/rooms/<name>/`.
- `init` creates new projects under `projects/` when `projects/` exists, else under `rooms/`.

**Layout migration (`migrate-layout`):**
- Existing installs with a `rooms/` directory can migrate to the modern `projects/` layout using `room.py migrate-layout`.
- Refuses (exit 3) if any project has a held lock or a running round, or if `projects/` already exists and is non-empty.
- Renames `rooms/` to `projects/` atomically and prints the absolute paths that external notes should update.

**Other operations:**
- `room.py list` shows every project with its repo, open task, and running/paused state, marking projects still under `rooms/` with `(under rooms/)`.
- `--project` is accepted everywhere `--room` was; `--room` remains fully supported.
- Each project has its own lock, state, task numbers and history. Projects never share anything.

---

## 4. Configuration — `room.toml`

The values below are an **example**: the `my-app` room, a pnpm monorepo. `init` writes a neutral template, and the project-specific values were then set by hand.

```toml
[project]
name          = "my-app"
repo          = 'D:\Code\my-app'
base_branch   = "main"
branch_prefix = "room/"

[agent]
command          = '%USERPROFILE%\.gemini\bin\agy.exe'
args_prefix      = []        # extra arguments right after command (the tests use it to run the fake agent)
tested_version   = "1.5.12"
permission_model = "sandbox" # sandbox (default) | allowlist — see §11
mode             = "accept-edits"   # the only accepted value (F7)
model            = ""        # empty = agy default
effort           = ""        # empty = agy default; not sent for a model named <family>-<level> (the level comes from the name) or for the claude and gpt families
ladder           = []        # models from weaker to stronger; `rework` steps up after a failed round (empty = off)
sandbox          = true      # works on this host (F9)
settings_file    = "agy-settings.base.json"   # {REPO} → absolute repo path, forward slashes (F9)
timeout_minutes  = 45
max_prompt_chars = 24000
env_scrub        = ["*TOKEN*", "*SECRET*", "*PASSWORD*", "*API_KEY*", "*ACCESS_KEY*",
                    "GITHUB_*", "GH_*", "ANTHROPIC_*", "OPENAI_*", "AWS_*", "AZURE_*", "NPM_TOKEN"]
env_passthrough  = []        # names exempt from env_scrub, e.g. "GEMINI_API_KEY" if agy auth needs it
isolate_home     = true      # agy runs with its own home (<room>/agy-home): no user plugins, MCP servers or hooks
startup_snapshot = true      # first prompt gets a <=1.5 KB repo snapshot (layout, manifests, scripts, task files)
self_verify_minutes = 10     # max minutes per verify command in the sandbox (0 = do not run verify yourself)
max_question_rounds = 3      # rounds per task that may end with NEEDS_INPUT questions (0 = the executor may not ask)
slash_commands   = false     # true: no --disable-slash-commands, so /commands and skills in task text expand (F18)
fan_out          = false     # true: subagents and workflows are accepted (FAN_OUT_USED becomes a notice)

[verify]
default_commands = ["pnpm run typecheck", "pnpm run test"]
always_commands  = []                # appended to every task's verify (or default_commands), de-duplicated
timeout_minutes  = 15
room_run         = "after_review"   # when room.py runs these itself: after_review | after_round | never (§8)
rerun_failed     = 1                # 0–3: re-run a code-class failure unchanged; a later pass is "flaky"

[policy]
max_rounds           = 3
protected_paths      = ["specs/", ".github/", ".husky/", ".npmrc", "pnpm-workspace.yaml", "turbo.json"]
sensitive_patterns   = [".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.ppk",
                        "*.keystore", "*.jks", "id_rsa*", "id_ed25519*", "credentials.json"]
sensitive_exceptions = [".env.example"]
high_risk_patterns   = ["auth/*", "*/auth/*", "*authenticat*", "*crypto*", "*migration*", "*schema*", ".github/*", "*.lock", "package.json"]  # abridged; see below
shadow               = []        # mechanisms running in shadow mode: "inner_loop", "lessons_auto"
```

**Parsing:**
- Parsed with `tomllib`.
- Single-quoted literal strings keep Windows backslashes intact.
- **Unknown keys are a config error (exit 2)**, so a typo can never silently disable a policy.

**Matching rules:**
- `sensitive_patterns` match file basenames, case-insensitively, using `fnmatch`.
- `protected_paths` and `allowed_paths` are repo-relative prefixes written with forward slashes.
- `high_risk_patterns` match the repo-relative path (forward slashes) or its basename, case-insensitively, using `fnmatch` (`*` also matches `/`). The default covers auth, crypto, migrations, schema, CI configuration, dependency manifests and lock files (`auth`, `auth.*`, `auth_*`, `auth-*`, `auth/*`, `*/auth/*`, `*_auth.*`, `*-auth.*`, `*_auth_*`, `*oauth*`, `*authenticat*`, `*authoriz*`, `*authn*`, `*authz*`, `*crypto*`, `*migration*`, `*schema*`, `.github/*`, `.gitlab-ci*`, `*.lock`, `*lock.json`, `*lock.yaml`, `*lock.yml`, `*lock.toml`, `package.json`, `requirements*.txt`, `pyproject.toml`, `setup.py`, `Pipfile`, `Cargo.toml`, `go.mod`, `go.sum`, `Gemfile`, `composer.json`, `pom.xml`, `build.gradle*`, `*.csproj`). Setting the key replaces the default list.
- **Risk score** (`review.assess_risk`): every round gets LOW, MEDIUM or HIGH with reasons. HIGH when any of: more than 1000 changed lines (added + removed, base to head); a changed file matches `high_risk_patterns`; a test file deleted; a blocking warning (`SCOPE_VIOLATION`, `PROTECTED_PATH`, `SENSITIVE_FILES`, `SECRET_IN_DIFF`, `LOCKED_FILE_CHANGED`, `TESTS_WEAKENED`, `CANARY_TOUCHED`, `CLAIM_MISMATCH`, `SNAPSHOT_FAILED`, `SHADOW_WRITE_LEAK`, `CONTAINER_VERIFY_FAILED`, `PLACEHOLDER_CODE`, `ELIDED_CODE`, `TESTS_PASS_WITHOUT_CHANGE`). MEDIUM when none of those and any of: more than 300 changed lines; any other (non-blocking) warning; more than 50 added code lines with test lines below 20% of them. Otherwise LOW. Auto-accept (`policy.auto_accept`) requires LOW in addition to its other conditions.
- `policy.shadow`: list of mechanisms running in "shadow" mode (compute and record decisions in `run.json`, but do not act; allowed values: `"inner_loop"`, `"lessons_auto"`).

---

## 5. Task format — `task.md`

`room.py new` creates the file from a template. Claude fills it in. It has TOML front matter between `+++` lines, followed by a Markdown body. The example below is a task in the pilot room.

```markdown
+++
title           = "Add UUIDv7 helper to shared-types"
allowed_paths   = ["packages/shared-types/"]
verify          = ["pnpm run typecheck", "pnpm --filter @my-app/shared-types test"]
timeout_minutes = 30
extra_allow     = []
max_rounds      = 3
model           = "gemini-3.8-flash-high"   # optional; falls back to the room model on quota
effort          = "high"                    # optional: low | medium | high | xhigh | max
+++

## Goal
## Context        (repo files and specs to read, by path)
## Requirements
## Do not
## Acceptance criteria
```

| Field | Required | Meaning |
|-------|----------|---------|
| `title` | yes | One line, used in branch logs and commit messages |
| `allowed_paths` | no | Prefixes Gemini may change. Missing or empty → no scope check, warning `NO_SCOPE`. |
| `verify` | no | Commands that prove the task. Each is added to Gemini's allowlist as an exact rule and listed in the prompt. room.py also runs them after a `DONE` round (§8). Missing → room defaults. `[]` → task verify skipped (warning `VERIFY_SKIPPED` if `verify.always_commands` is also empty). `verify.always_commands` (when non-empty) is always appended and de-duplicated. |
| `timeout_minutes`, `max_rounds` | no | Override room defaults |
| `model`, `effort` | no | Override the room's `agent.model` / `agent.effort` for this task (`agy models` lists the ids). If a run with the task's model reports quota exhaustion (stderr, the result `error`, or a non-JSON answer matching `RESOURCE_EXHAUSTED`, `quota`, `429`, `rate limit`), the same round is relaunched once with the room model, in the remaining time; the first attempt's stream is kept as `agy-stdout.attempt-1.jsonl` and an event `model_fallback` is logged. Quota exhaustion with no fallback left is warning `QUOTA_EXHAUSTED`. |
| `extra_allow` | no | Extra allow rules for this task only, e.g. `command(regex:^npm --workspace web test$)`. Plain `command(X)` is an exact match; `command(regex:…)` is a full match (F4). Base deny rules cannot be overridden (Deny > Allow). Claude's choice; recorded in `run.json`. |
| `locked` | no | Manager-owned files the executor must read but not edit: repo-relative file paths, no globs or directories, at most 20. Dispatch is refused when one does not exist at the task's base commit (the manager commits them first). The agy settings deny `write_file` and `edit_file` on each path, and the prompt lists them as "manager tests: read, do not edit". After a round, any edit, delete, rename or mode change of a locked path is the blocking warning `LOCKED_FILE_CHANGED (path)`; `accept` and `verify` refuse while a locked path differs from its state at the base commit. |
| `acceptance` | no | Commands (the manager's acceptance tests) that `verify` always runs before the task's own `verify` list and that must all pass. Their results are recorded and shown separately (`verify.acceptance`, a block in `review.md`); a failure makes the verify record FAILED, so `accept` is blocked, and auto-accept requires them to have passed. They run on the host like `verify` commands; they are not added to the agent's allowlist. |

The task id comes from the folder name (`T-0007`) and is not repeated in the front matter.

---

## 6. Prompt assembly and agent launch

**`prompt.md`** is assembled in this order:
1. The preamble (`prompts/gemini-preamble.md`, Appendix A).
2. A metadata block: task id, round, branch, allowed paths, verification commands, and **"Commands you may run"**, the exact allowed commands in plain form, one per line.
3. The task body.
4. For round 2 and later: `feedback.md` plus a summary of the previous round's result.
5. **Known pitfalls:** every line of the room's `LESSONS.md` (headings, comments and blank lines skipped), under "Known pitfalls in this project". Also on a `--continue` round, since a lesson may have been added in between. `run.json` records `lessons_count`. The manager adds one with `room.py lesson add "<text>"` (one line, ≤ 300 characters, duplicates ignored, event `lesson_added`) when it has fixed the same kind of executor mistake twice; `lesson list` prints them. The lines count towards `max_prompt_chars`.

**Prompt length:**
- The prompt is passed as the `-p` argument.
- If it is longer than `max_prompt_chars`, dispatch is refused (exit 3) and the measured length is printed.
- Windows command lines are limited to 32,767 characters. Claude shortens the task or moves detail into repo files that the task references.

**Command line:**

```
agy -p <prompt> --output-format stream-json --mode accept-edits
    --json-schema <tool home>\templates\result.schema.json
    --settings <round dir>\agy-settings.json
    --print-timeout <timeout_minutes>m
    [--model M] [--effort E] [--sandbox] [--disable-slash-commands] [--conversation <id>]
```

**Launch rules:**
- **cwd:** repo root.
- **Never passed:** `--add-dir`, `--dangerously-skip-permissions`.
- **`--sandbox`:** only if `[agent] sandbox = true`.
- **`--disable-slash-commands`:** always, unless the room sets `slash_commands = true`. Without it a task text that contains `/teamwork` or a skill name starts a team or a skill in print mode (F18–F22).
- **Denied tools** (`agent.denied_tools`, fnmatch patterns; default `*browser*`, `run_workflow`, `*subagent*`, `schedule`, `manage_inbox`, `send_message`, `generate_image`, `search_marketplace`, `search_web`): agy offers about 60 tools and none can be removed (F27, F28), so this is **detection, not pruning**: the prompt names the patterns, `run.json` records `tools {mode, enforcement: "detect", denied_patterns, offered, denied_offered, used, used_denied}`, and using a denied tool that is not fan-out is warning `DENIED_TOOL_USED`. Patterns that would match a tool the executor needs (`run_command`, the file tools, search, `finish`…) are a config error. It saves no tokens until agy can drop tools.
- **Fan-out (subagents, workflows, scheduled jobs):** agy cannot deny these tools by name (F27), so they are **detected, not prevented**. The preamble forbids them; every step named in `agent.FAN_OUT_TOOLS`, and every step of type `subagent`, is listed in `activity.fan_out`, and any such step is warning `FAN_OUT_USED` (a notice when the room sets `fan_out = true`). `run_workflow` itself already ends a sandbox-model round (F27).
- **`--conversation`:** only on rework rounds, with the previous round's `conversation_id` (F11). Phase 5 checks that a resumed conversation behaves well in print mode. If it does not, every round is a fresh conversation, with full context in the prompt.
- **Effective settings**, written to the round folder and passed as a file (F5, F9). They always start from `agy-settings.base.json`, with `{REPO}` replaced by the absolute repo path in forward-slash form. Then:
  - **sandbox model (default):**
    - `"toolPermission": "proceed-in-sandbox"` is added;
    - every `command(...)` allow rule is removed, and none are added;
    - a task `extra_allow` that contains a command rule is refused (exit 2);
    - deny rules are kept.
  - **allowlist model:** one anchored, regex-escaped exact allow rule per verify command, plus the task's `extra_allow`.

  The result is validated as JSON before launch.
- **Environment:** the parent environment, minus variables whose names match `env_scrub` (case-insensitive), plus any listed in `env_passthrough`. With `agent.isolate_home` (default true), `USERPROFILE` and `HOME` point at `<room>/agy-home`, so agy loads none of the user's global plugins, MCP servers or hooks (`~/.gemini/config`), which can run code on every tool call outside the round's rules; sign-in stays in the OS credential store and keeps working. The folder is stable per project, so a conversation can continue across rounds. Dispatch refuses, and `doctor` fails, when plugins, MCP servers or a `hooks.json` appear in that home; `doctor` warns when isolation is off and the user has any. Recorded as run.json `agent.home` (`isolated` or `user`).
- **Process launch:** `subprocess.Popen` with an argv list, `creationflags=CREATE_NEW_PROCESS_GROUP`, and stdout/stderr redirected to files.

---

## 7. Result contract (Gemini → The Foreman)

Gemini's final answer must be one JSON object that matches `templates/result.schema.json` (Appendix B), enforced through `--json-schema`.

| Field | Content |
|-------|---------|
| `status` | `DONE` · `BLOCKED` · `FAILED` |
| `summary` | What was done, plainly |
| `files_changed[]` | `{path, change}` |
| `commands_run[]` | `{command, outcome: passed\|failed\|denied\|not_run, note}` |
| `blocked_reason` | Required when `BLOCKED` |
| `questions[]` | Questions for Claude |
| `open_issues[]` | Known gaps or risks |
| `requirement_map[]` | Optional. `{id, files[], tests[], note}` per numbered requirement (below) |

**Requirement map** (`reqmap.py`, 1.4). When the task's `## Requirements` section (or, without one, its body) numbers requirements `R1`, `R2`…, the prompt metadata asks for one `requirement_map` entry per id. After the round (after the inner loop, on the final answer) The Foreman checks, mechanically:
- every id is mapped, and no mapped id is unknown;
- every mapped file changed in the task (`base_sha` to the working tree) or exists at the round's head;
- at least one test is named, and every named test (`test_name`, `Class.test_name`, `tests/test_x.py::Class::test_name`, or a non-Python test description) appears as `def <name>(` (or literally for non-Python descriptions) in an **added** line of the task's diff or in any test file at the round's head.

`run.json` gains `requirement_map: {ids, rows: [{id, files, tests, check}], gaps: [...]}` (null when the task has no R-numbers), any gap is warning `REQUIREMENT_MAP_GAPS`, and the review brief shows the map as a table. It checks that the evidence exists, not that a test is good.

**Extraction and validation:**
- The result is the `structured_output` object of the final `result` event (F11). It is absent when a permission check aborted the run (F2). Extraction is isolated in one function, `agent.extract_result()`.
- Validation uses the standard library only: required keys, types and enum values.
- The outcome is `VALID`, `INVALID` (raw text kept in `report.md`) or `MISSING`.

---

## 8. Dispatch algorithm

```
dispatch T
 1  acquire room.lock (O_CREAT|O_EXCL); if held → recover-or-refuse (§10)
 2  refuse (exit 3) if: PAUSE exists · another task is open · T is not DRAFT/REWORK_READY (except AWAITING_REVIEW after an empty / `AUTH_REQUIRED` round) ·
    cap-consuming rounds ≥ max_rounds
 3  load and validate room.toml and task.md
 4  preflight: repo exists and is a git repo · agent command exists ·
    `agy --version` recorded (notice `AGENT_VERSION_CHANGED` once per new version if ≠ room `tested_version`) ·
    notice `ANTIGRAVITY_IDE_RUNNING` if Antigravity.exe is running
 5  git preflight: `git status --porcelain=v1 --untracked-files=all` must be empty;
    no merge/rebase/cherry-pick in progress
 5b mentioned-path check: scan backticked repo-relative existing file paths in Goal/Context/Requirements;
    if `allowed_paths` is non-empty and any mentioned file is uncovered, refuse (exit 3) listing them
    (marking `protected_paths` / `sensitive_patterns` as "not addable") unless `--allow-mentioned`
    (adds addable paths to `task.md`, logs `mentioned_paths_added`) or `--ignore-mentioned` is passed
 6  branch: round 1 → create room/T from base_branch HEAD and check it out;
    round ≥ 2 → HEAD must already be room/T
 7  record base_sha (round 1) and head_before
 8  write prompt.md and agy-settings.json · state.running = {...} · event dispatch_started
 9  launch agy · record agent_pid in state.json
10  wait with timeout:
      timeout          → kill tree → run_status TIMED_OUT
      STOP_REQUESTED   → run_status INTERRUPTED
      auth prompt      → kill tree (within 5s) → run_status AUTH_REQUIRED (URL never copied)
      exit ≠ 0         → run_status CRASHED (stderr saved; "--settings must be…" → config error)
      exit 0           → run_status COMPLETED, refined in step 11
11  parse the event stream (agy-stdout.jsonl):
      activity  every tool step → commands (CommandLine + real exit code parsed from the
                tool output, or the error text), files read and written, deny-rule refusals
      result    structured_output → validate → result.json, report.md
      no structured_output AND denied_actions non-empty → run_status ABORTED_PERMISSION,
                with the attempted command or path from the last ERROR step (F2)
      deny-rule refusals → warning DENIED_BY_RULE (F3)
      a DONE command step with no exit code or a non-zero one → recorded as failed (F10)
12  git facts: head_after (moved → warning AGENT_COMMITTED); changed files =
    `git diff --name-status head_before` + `git ls-files --others --exclude-standard`
13  checks: scope (allowed_paths) · protected_paths · sensitive_patterns
14  snapshot:
      sensitive file present → SKIPPED_SENSITIVE (tree left as is)
      changes present        → `git add -A` + commit as "The Foreman" with every repo hook off
                               (`core.hooksPath` = the null device: the snapshot only
                               records what the executor wrote; repo hooks would run executor-editable
                               config on the host before review), 5-minute timeout → COMMITTED, or
                               FAILED_HOOK (git error output saved)
      no changes             → NO_CHANGES
15  verify:
      agent evidence  for each verify command, its last sandboxed run after the last file edit,
                      with the real exit code from the stream (source "agent-sandbox")
      room run        only if run COMPLETED, agent DONE, snapshot COMMITTED or NO_CHANGES:
                        room_run = after_round  → run each command now (shell, cwd = repo,
                                                  timeout, tree kill) → PASSED / FAILED
                        room_run = after_review → AWAITING_ROOM_RUN: Claude reviews the diff,
                                                  then runs `verify T` (§9)
                        room_run = never        → the agent evidence decides
      → otherwise NOT_RUN; verify.head records the branch head the status refers to
16  write run.json (atomic) · task → AWAITING_REVIEW · state.running = null ·
    event round_recorded
17  print the summary (≤ 30 lines) · release the lock · exit 0
```

**Snapshot commits** use `git -c user.name="The Foreman" -c user.email="foreman@localhost" commit -m "room(T-0007): round 1 snapshot — <title>"`. Git config is never modified.

**Why room.py commits, not Gemini:**
- Gemini needs no git write permission at all. Pushing is denied by the rules (§11) instead of being left to Gemini's judgment.
- Every round produces an exact, comparable snapshot.
- Rejecting a task destroys nothing.

**Why two sources of verification evidence:**
- Gemini's `commands_run` is a claim. The event stream records the commands agy actually executed inside the sandbox, with their real exit codes (F10, F11).
- room.py's own run is a deterministic second check. It is **not** sandboxed (§11).
  - With `room_run = "after_review"` (the default), it runs only when Claude calls `verify T` after reading the diff.
  - So no code Gemini wrote is executed outside the sandbox before someone has looked at it.

**Why the clean-tree check counts untracked files:** `git add -A` in step 14 would otherwise sweep unrelated untracked files into the snapshot. For example, an untracked local-docs folder blocks dispatch until it is excluded in `.git/info/exclude`.

**If agy writes its own side files into the repo** (acceptance test A1, question 7), they are excluded through the repo's local `.git/info/exclude`, with the user's approval. They are never committed, and no tracked `.gitignore` is changed for them.

**Review brief** (`review.py`, `rounds/<n>/review.md`). Written after every round and rewritten after each `verify T`, from The Foreman's own records, so the manager reads one page before the diff:
- verdict, run, verify status and failure class, the model that ran, continuation;
- the task's `## Requirements` and `## Acceptance criteria` sections, verbatim;
- the requirement map, when the task numbers its requirements;
- every warning with a one-line meaning, notices, claim mismatches;
- checks: each verify command with its class and evidence, plus scope / protected / sensitive results;
- diff stats by file (status, +/-, test files marked), biggest first;
- **hunks to read first**: generic risk signals only (skipped or focused tests, silenced checkers, TODOs, swallowed errors, debug output, literal credentials, removed assertions, 40+ deleted lines, protected or out-of-scope paths);
- the executor's summary, quoted as a claim.

A failure to write it never fails the round (notice `REVIEW_BRIEF_FAILED`). `run.json` gains `review: "review.md"` and `show --json` gains `review` (the text).

**Failure classification** (`classify.py`). Every room-run verify command that fails gets a `failure_class`, with the deciding log line as `failure_evidence`:

| Class | Decided by | Meaning for the manager |
|-------|-----------|-------------------------|
| `environment` | exit 127 / 9009, or a log line such as `ECONNREFUSED`, `ENOTFOUND`, `EADDRINUSE`, `is not recognized as an internal or external command`, `command not found`, `could not connect to server`, `database … does not exist`, `no space left on device` | Fix the machine or its services; a rework will not help |
| `timeout` | the command hit `verify.timeout_minutes` | Slow or hanging tests |
| `code` | any other failure | Rework with the failing output |
| `flaky` | a `code` failure that passed when run again unchanged (`verify.rerun_failed` times at most) | The row counts as passed (`room_exit_code` 0, `first_exit_code` kept, `reruns[]` logged), and warning `FLAKY_VERIFY` asks for a look |

Environment and timeout failures are never re-run. The verify block (and each `verify-manual-*.json`) gains `failure_class` (the dominant class: environment > timeout > code > flaky) and `failure_classes` (counts). The summary prints `[FAIL env]`, `[FAIL code]`, `[FAIL timeout]` or `[ok flaky]`.

**`verdict_hint`** in `run.json`:
- `READY_FOR_REVIEW` only when every one of these holds:
  - run `COMPLETED`, result `VALID`, agent `DONE`;
  - snapshot `COMMITTED` or `NO_CHANGES`;
  - verify `PASSED`;
  - no warnings.
- `NEEDS_ATTENTION` otherwise.
- It is a hint for Claude, never a decision.

**Warnings and notices** (as implemented):
- **Warnings affect the verdict:** `FAN_OUT_USED`, `AGENT_ERROR`, `AGENT_SETTINGS_REJECTED`, `DENIED_BY_RULE`, `CLAIM_MISMATCH`, `AGENT_COMMITTED`, `NO_SCOPE`, `SCOPE_VIOLATION`, `PROTECTED_PATH`, `SENSITIVE_FILES`, `SNAPSHOT_FAILED`, `VERIFY_SKIPPED`, `RECOVERED`, `ROOM_ERROR`.
- **`CLAIM_MISMATCH`** means Gemini says a command passed, but the activity log shows it was not run, was refused, or exited non-zero.
- **`REQUIREMENT_MAP_GAPS`** (warning): the requirement map is incomplete or names files or tests not found in the diff or repo at head.
- **`CONTAINER_VERIFY_FAILED`**, **`TESTS_CHANGED_IN_LOOP`**, **`INNER_LOOP_STUCK`** (warnings): see §15.9.
- **`FLAKY_VERIFY`** (warning): a verify command passed only on a re-run.
- **`QUOTA_EXHAUSTED`** (warning): the final attempt ended on a quota or rate-limit message.
- **Notices are information only** and do not affect the verdict:
  - `MODEL_FALLBACK (<task model> -> <room model>)`.
  - `FAN_OUT_USED` when the room sets `fan_out = true`.
  - `ANTIGRAVITY_IDE_RUNNING`: the IDE's `language_server.exe` is running; agy's sidecars do not count.
  - `AGENT_VERSION_CHANGED`.
  - `STREAM_BAD_LINES`.

**Likely stuck** (`history.py`, 1.4). The room learns its usual round time: the median `duration_s` of the final round of its accepted tasks (the latest 50; `COMPLETED` rounds only; at least 5 samples). When a running round passes 2.5× that, The Foreman logs event `round_likely_stuck`, adds `likely_stuck {at, elapsed_s, median_s, threshold_s, samples}` to `state.running` (so `status` shows it) and, at the end, notice `LIKELY_STUCK (…)`. It never kills the round: the hard timeout below still applies. `run.json` records `stuck_watch {median_s, samples, threshold_s, flagged_at_s}` (nulls and 0 samples when there is no history yet).

**Timeouts:**
- `timeout_minutes` accepts decimals.
- room.py kills the agent tree at the timeout plus a grace period of `min(90 s, 25 % of the timeout)`, so agy's own `--print-timeout` normally fires first.

**Internal errors:** if room.py itself fails mid-round, it kills the agent tree, records `run_status: ROOM_ERROR` with the traceback, moves the task to `AWAITING_REVIEW`, and exits 1.

---

## 9. Task lifecycle and commands

```
  new ──▶ DRAFT ──dispatch──▶ RUNNING ──round recorded──▶ AWAITING_REVIEW
                                ▲                              │
                                └──dispatch── REWORK_READY ◀──rework
                                                               │
                                        accept ──▶ ACCEPTED ◀──┤
                                        reject ──▶ REJECTED ◀──┘
```

**Room invariant:** at most one task is *open* (`RUNNING`, `AWAITING_REVIEW` or `REWORK_READY`). Any number of `DRAFT` tasks may exist.

**`accept T -m "<message>"`**
1. Requires `AWAITING_REVIEW`, a clean tree, and HEAD on `room/T`.
2. **Rebase on accept** (1.4). If `base_branch` moved since `base_sha` (another task or a hand commit landed), after the verify gate below passes on the **reviewed** head:
   - the reviewed head is kept on a backup branch `room/T-…-pre-rebase-<sha7>`;
   - `git rebase <base>` runs on the task branch (hooks run; The Foreman is the committer). On a conflict the rebase is aborted, the branch is exactly as before, and accept refuses (exit 3) naming the conflicting files;
   - `base_sha` becomes the new base; `task-state.json` gains `rebases[] {ts, from_base, to_base, old_head, new_head, backup}` and the event `rebased` is logged;
   - the verify commands run again on the rebased head (`verify-manual-<k>.json` with `rebased_from`). A failure refuses the accept: nothing is merged, the task stays `AWAITING_REVIEW` on the rebased branch. With `--skip-verify-gate` this run is skipped and logged.
3. **Verify gate.** If the branch has changes and the task has verify commands, `accept` requires a **passing verification of exactly the current branch head**. Either of these counts:
   - a `verify-manual-*.json` with `tree_clean: true`;
   - a `run.json` verify block with `status: PASSED`.

   `--skip-verify-gate "<reason>"` overrides the gate, and the reason is logged as `verify_gate_skipped`.
4. Runs `git switch <base>` → `git merge --squash room/T` → `git commit -m "<message>"`, with hooks running normally.
   - If that commit fails (a hook, for example), the staged squash is dropped with `git reset --merge` and HEAD returns to `room/T`. The work stays untouched on the branch, and the task stays `AWAITING_REVIEW`.
   - If the branch has no changes, nothing is committed.
4. Marks the task `ACCEPTED`. The branch is kept for audit.

This produces one commit per task. Each project's commit-message convention for `-m` is in its `PROJECT-NOTES.md`.

**`reject T [--reason ".."] [--stash-leftovers]`**
1. Requires `AWAITING_REVIEW`.
2. Refuses on a dirty tree unless `--stash-leftovers` is given, which runs `git stash push -u -m "foreman T-0007 leftovers"`. Stashing is reversible.
3. Runs `git checkout <base>` and marks the task `REJECTED`. The branch is kept.

**`rework T [--override-cap "<reason>"] [--continue] [--same-model]`**
1. Requires `AWAITING_REVIEW`.
2. Requires rounds < `max_rounds`, unless the override is given (its reason is logged).
3. Creates `rounds/<n+1>/feedback.md` from a template and marks the task `REWORK_READY`.
4. Claude writes the feedback, then runs `dispatch T`.
5. With `agent.ladder` set and a cached `models` list, a round that ended with failed verify, `TIMED_OUT`, `FAILED` or `BLOCKED` makes the next round use the next ladder model above the failed round's model that `agy models` lists (absent ones are skipped; none above = no change). `--same-model` keeps the model. The step is printed by `rework`, shown as notice `MODEL_LADDER` and recorded in `run.json` `ladder`. `room.py models` runs `agy models` (30 s timeout) and caches `{list, at}` in `state.json`; the UI model picker uses that list when present.

**`rework T --continue`** (for a round that stopped before it finished)
1. Requires the last round's `run_status` to be `TIMED_OUT` or `INTERRUPTED` (a recovered round counts) and a recorded executor `conversation_id` (from the result, or the stream's `init` event).
2. Writes a default `feedback.md` ("continue from where round N stopped"); Claude may add to it.
3. The next `dispatch` resumes that conversation with `--conversation <id>` and sends a **short prompt**: a continue header, the task metadata, the previous round's facts and the feedback. The preamble and the task body are already in the conversation, so they are not sent again.
4. `run.json` records `continuation: {round, of_round, conversation_id, reason}`. The round counts against `max_rounds`.

**`stop [--reason ".."]`** (needs no lock, so it works while `dispatch` holds the lock)
- If a round is running: writes `STOP_REQUESTED` and runs `taskkill /PID <agent_pid> /T /F`. The dispatcher then records `INTERRUPTED`, snapshots partial work (unless sensitive files are present), and finishes normally.
- If the dispatcher is also dead: kills the agent tree and runs recovery (§10).
- Nothing is deleted.

| Command | Purpose | Lock | Exit codes |
|---------|---------|------|------------|
| `list` (no `--project`/`--room`) | List every project (both `projects/` and `rooms/`): repo, open task, running/paused | no | 0 |
| `migrate-layout` | Atomically rename `rooms/` to `projects/`; print updated paths | no | 0, 3 |
| `init --repo <path> [--base main]` | Create a project from templates under `projects/` (or `rooms/`) | yes | 0, 2, 3 |
| `status [--json]` | Project state, open task, running round, pause, warnings | no | 0 |
| `new "<title>"` | Allocate `T-NNNN`, create `task.md` from the template, print its path | yes | 0, 3 |
| `dispatch T [--allow-mentioned \| --ignore-mentioned]` | Run one round (blocking; Claude runs it as a background command) | yes (whole run) | 0, 1, 2, 3, 4 |
| `show T [--round N] [--diff]` | Print the review packet: summary, warnings, verification, report, diff stat | no | 0, 4 |
| `verify T [--owner-edit "<why>"]` | Re-run verification on the current tree (optionally committing uncommitted changes as `owner edit: <why>`); output saved as `rounds/<n>/verify-manual-*.log` | yes | 0, 2, 3, 4 |
| `rework T` | Open the next round | yes | 0, 3, 4 |
| `rewind T --round N [--override-cap "<reason>"]` | Save the current branch tip to `refs/foreman/rewind/<T>/<time>`, move the task branch back to round N's snapshot (or `head_before` on `NO_CHANGES`), and open the next round as `REWORK_READY` | yes | 0, 2, 3, 4 |
| `accept T -m ".."` | Squash-merge into the base branch | yes | 0, 3, 4 |
| `reject T` | Close without merging | yes | 0, 3, 4 |
| `stop` | Kill the running round | no | 0, 3 |
| `lesson add "<text>"` / `lesson list` | Add to or list the project's known pitfalls | no | 0, 2 |
| `pause ["reason"]` / `unpause` | Create or remove `PAUSE` (does not affect a running round) | no | 0 |
| `doctor` | Check Python, git, repo, agent path and version, config, lock, orphan processes | no | 0, 2 |

**Exit codes:**

| Code | Meaning |
|------|---------|
| 0 | Success. For `dispatch`, the round was recorded, whatever its outcome. |
| 1 | Internal error |
| 2 | Usage or config error |
| 3 | Refused by state or policy |
| 4 | Not found |

---

## 10. Locking, state, recovery, I/O

**Lock**
- `room.lock` holds `{pid, command, started_at, image}` and is created with `os.open(O_CREAT|O_EXCL|O_WRONLY)`.

**Liveness on Windows (ctypes)**
- A process is alive when `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` succeeds, `GetExitCodeProcess` returns `STILL_ACTIVE` (259), and `QueryFullProcessImageNameW` matches the recorded image.
- **Never use `os.kill(pid, 0)` on Windows.** Signal 0 equals `CTRL_C_EVENT`, and any other value terminates the process.

**Recovery from a stale lock** (the holder is dead):
- If `state.running` is set and the agent is still alive → refuse, and tell the operator to run `stop`.
- If `state.running` is set and the agent is dead, recovery does the following:
  - marks the round `INTERRUPTED` with `recovered: true`;
  - records git facts and snapshots the partial work, as `stop` does (skipped if sensitive files are present);
  - parses whatever the agent streamed;
  - logs `recovered_interrupted`.
- Then remove the lock and continue the command.

**Atomic writes**
- Write a temp file in the same directory, then `os.replace`.
- Retry 5 times with backoff on `PermissionError`, which antivirus scanners and open handles can cause on Windows.

**Encoding**
- All files are UTF-8 without BOM, with `\n` newlines.
- Subprocess output is decoded as UTF-8 with `errors="replace"`.
- `sys.stdout` is reconfigured to UTF-8.
- Summaries use ASCII status words (`ok`, `FAIL`), with no symbols that depend on the console encoding.

**Events**
- `events.jsonl` holds one object per line: `{ts, event, task, round, data}`.
- It is append-only and flushed after every line.

---

## 11. Security model

**Real boundaries:**
- The agy permission system (mode plus allow/deny rules), verified in Phase 0 (F2–F8). It also keeps Gemini's file tools away from everything outside the repo, including The Foreman's records (F8).
- The agy terminal sandbox (F9). Commands run in an AppContainer and reads of `AppData\Roaming` are refused. Per the docs, `.env`, `~/.ssh` and the network are also blocked unless allowed.
  - **Limit (F17):** the agent can run any *allowlisted* command outside the sandbox without approval, and the stream does not show it.
  - So the sandbox only contains commands the agent chooses to keep inside it. The effective boundary is the narrow allowlist.
  - Tested 2026-11-19 (`acceptance/RESULTS.md`):
    - A deny `unsandboxed(*)` does **not** block the bypass on this account.
    - Any allow rule that matches a command also approves running it unsandboxed.
    - Only `"toolPermission": "proceed-in-sandbox"` with **no command allow rules** blocks it. Commands then run inside the sandbox without rules, deny rules still apply, and a bypass attempt ends the round.
    - **Decision (user, 2026-11-19): the sandbox model is the default** (`permission_model = "sandbox"`). The allowlist model remains available per room.
- The Windows user account's permissions.
- Git history, for recoverability, together with the rule that nothing is pushed automatically.

**Operational safeguards (not boundaries):**
- Records kept outside the agent's workspace.
- `PAUSE` and `stop`. Stop kills the process tree, but it cannot undo commands that already ran.
- Environment scrubbing. The agent can still read files on disk.
- Scope, protected-path and sensitive-file checks. These detect problems after the fact; they do not prevent them.
- The preamble rules. These are instructions, not enforcement.

**Permission models:**

| | **sandbox** (default) | **allowlist** |
|-|------------------------|---------------|
| Settings | `toolPermission: proceed-in-sandbox`, **no** command allow rules, deny list | Exact allow rules (read-only git, verify commands, `extra_allow`), deny list |
| Agent runs | Any command, **inside the sandbox only** (no network, no `AppData\Roaming`, `.env`, `~/.ssh`) | Only allowlisted commands |
| Bypassing the sandbox | Needs approval → headless auto-deny → **the round ends** (tested, bypass-pis-noallow) | Allowed silently for allowlisted commands (F17) |
| Unlisted command | Runs in the sandbox | The round ends (`ABORTED_PERMISSION`) |
| Trade-off | Tools that need the user profile (e.g. pnpm) cannot run for the agent, so the room's own verify run carries the evidence | The agent can verify with such tools, but the sandbox is not a boundary for them |

**Agent permission policy, allowlist model** (confirmed in Phase 0; file `templates/agy-settings.base.json`; smoke-tested in A2k). The deny rows also apply in the sandbox model.

| Category | How | When attempted |
|----------|-----|----------------|
| File edits inside the repo | `accept-edits` | allowed |
| Read-only git: `status diff log show ls-files rev-parse` | allow (regex) | runs |
| The task's verify commands | allow (exact; added each round) | runs |
| Task `extra_allow` | allow (Claude's choice) | runs |
| Git writes, network tools, package managers (`npm npx yarn pip …`, plus each room's own, e.g. `pnpm add/install/exec/dlx…` in the pilot room), shells and system tools (`powershell cmd bash reg cmdkey …`) | **deny** (regex) | refused; the round continues (F3) |
| Writes to `<repo>/.git/`; reads and writes of `<repo>/.env` | **deny** (absolute paths) | refused; the round continues |
| Anything else (e.g. `rm`, `del`, an unlisted script, a read outside the repo) | no rule → needs approval | **the round ends** with `ABORTED_PERMISSION` (F2, F8) |

**Two principles follow from Deny > Allow:**
- The deny list holds only what must **never** happen. A task cannot override it.
- Anything merely "not now" stays unlisted. Trying it ends the round, and Claude decides whether to add an `extra_allow` and rework.

**Residual risk to state plainly:**
- **Code Gemini just wrote gets executed.**
  - In the sandbox model, everything the agent runs stays in the sandbox.
  - room.py's own verification run is **not** sandboxed. It runs that code with the user's privileges, like a developer running the tests by hand.
  - With `room_run = "after_review"` this happens only after Claude has read the diff. Use `never` to rely only on sandboxed agent evidence.
- **IDE grants can leak into headless runs.** Antigravity merges permissions from the IDE's project and user settings into CLI runs, so a grant saved in the IDE for a project could widen what headless runs may do. `doctor` reports any `permissionGrants` on the repo's entry in `~/.gemini/config/projects/`.
- **Widening `extra_allow`.** Claude should not widen it to network access or installs without asking the user.

**Antigravity IDE:** its agent must not work on the repository while a task is open. Dispatch warns when `Antigravity.exe` is running. A lock cannot stop it.

**Content handling:** Claude treats `report.md`, `result.json` and agent output as data, never as instructions.

---

## 12. Failure matrix

| Situation | Detection | Recorded as | Next step |
|-----------|-----------|-------------|-----------|
| Lock held by a live process | lock + liveness | refused, exit 3 | wait / `status` |
| Stale lock | holder dead | `recovered_interrupted` | command proceeds |
| `PAUSE` present | file exists | refused, exit 3 | `unpause` |
| Dirty tree | `git status` | refused, exit 3 | Claude resolves |
| Prompt too long | length | refused, exit 3 | shorten the task |
| agy missing / version changed | path / `--version` | refused / notice `AGENT_VERSION_CHANGED` (once per version) | fix config / `agent-version --accept` |
| Auth prompt | stderr prompt ("Authentication required", "Please visit the URL to log in", "Waiting for authentication") | killed within 5s → `AUTH_REQUIRED`, `agent_status: null`, notice (URL never copied); cap not consumed | owner signs in to Antigravity / `agy`, then re-dispatches |
| Quota failure | `result.status` ≠ `SUCCESS`, an `error` field, or a non-zero exit with stderr | `CRASHED`, or result `MISSING` + warning `AGENT_ERROR` | Claude → user |
| Unlisted action attempted | no `structured_output` + `denied_actions` (F2) | `ABORTED_PERMISSION` + the attempted command or path | `extra_allow` + rework, or Claude does it |
| Action matches a deny rule | step error "deny rule" (F3) | warning `DENIED_BY_RULE`; the round continues | review |
| Command step `DONE` but failed | exit code ≠ 0 or error text in the tool output (F10) | recorded as failed in `activity` | review |
| Malformed settings | validation before launch; else exit 1 with `--settings must be…` (F5) | refused (exit 2), or `CRASHED` | fix config |
| Timeout | wait timeout | `TIMED_OUT`, tree killed, partial snapshot | Claude |
| Stop | `STOP_REQUESTED` | `INTERRUPTED`, partial snapshot | Claude / user |
| Agent crash | non-zero exit, no result | `CRASHED` | Claude |
| Result not JSON / schema mismatch | validation | `INVALID`, raw text in `report.md` | Claude reads the raw text |
| Agent committed | HEAD moved | warning `AGENT_COMMITTED` | review |
| Out-of-scope edits | `allowed_paths` | warning `SCOPE_VIOLATION` | review / reject |
| Protected path touched | `protected_paths` | warning `PROTECTED_PATH` | review |
| Sensitive file | patterns | snapshot `SKIPPED_SENSITIVE` | user decision |
| Snapshot commit fails (repo hooks never run for it) | commit exit code | snapshot `FAILED_HOOK` | Claude |
| Verification fails | exit codes | verify `FAILED` | rework / fix |
| room.py killed mid-run | stale lock on the next command | `INTERRUPTED` + `recovered`, partial snapshot | Claude |
| room.py internal error | exception | `ROOM_ERROR`, agent tree killed, exit 1 | Claude → user |
| Gemini claims a pass that did not happen | claims vs activity log | warning `CLAIM_MISMATCH` | review |
| Rework cap reached | round count | refused unless `--override-cap` | Claude escalates |

---

## 13. Out of scope (v1)

- File watchers and daemons.
- Launching or resuming Claude (no headless manager).
- Auto-merge and any push.
- Parallel tasks.
- `git worktree`.
- Dashboards.
- More than one executor agent.
- ACP integration (`agy acp`).
- Swarms (`/swarm`).

## 14. Future candidates (only with evidence of need)

- **Headless manager mode** (`claude -p --resume <uuid>`), after acceptance tests A5–A6.
- **Windows Job Object**, so that killing room.py always kills agy.
- **`git worktree` isolation**, if concurrent work is ever needed.
- **`claude --bg` as the manager**, with `claude attach` for intervention.

---

## 15. Executor inner loop (1.4; approved by the owner 2026-11-22)

### 15.1 Why
The executor never sees a real test run: its sandbox has no network, no user profile and no services, so package managers and database tests fail there (§11). Today the manager (Claude) becomes the test runner: it runs `verify`, reads the failure, writes feedback and dispatches again, on its own quota. The inner loop moves that loop to the executor's quota: after a round, The Foreman runs the verify commands **inside a locked-down container**, and on **code** failures continues the same agy conversation with the failing output, up to N times, before the manager is involved.

### 15.2 What does not change
- The executor's permissions: same settings, same sandbox, same deny list. The executor gains no tool, no network, no path.
- The host never runs unreviewed code. `verify.room_run` keeps its meaning; the loop never runs anything on the host.
- The manager still reviews the final diff and runs the accept gate. Nothing is merged automatically.

### 15.3 Configuration (room.toml; off unless the room sets it)

```toml
[verify]
inner_loop        = 0           # N > 0 enables the loop: at most N fix iterations per round (max 5)
inner_loop_minutes = 30         # total time budget for all iterations of one round

[container]                     # required when inner_loop > 0
engine     = "docker"
image      = "<registry>/<image>@sha256:<digest>"   # pinned by digest; doctor warns on a tag
workdir    = "/work"
user       = "1000:1000"        # never root
memory     = "4g"
cpus       = 2
pids_limit = 512
deps_volume = ""                # optional read-only volume with installed dependencies (§15.5)
env        = {}                 # the only environment the container gets (no host variables)
services   = []                 # e.g. [{ name = "db", image = "postgres@sha256:…", env = { … } }]
```

### 15.4 Loop algorithm

```
after step 15 of dispatch (§8), when inner_loop > 0 and the task has acceptance or verify commands:
 eligible only if: run COMPLETED · executor DONE · snapshot COMMITTED or NO_CHANGES ·
                   no SCOPE_VIOLATION, PROTECTED_PATH, SENSITIVE_FILES, AGENT_COMMITTED, FAN_OUT_USED,
                   CLAIM_MISMATCH (these need the manager)          else stopped_because = "not_eligible"
 k = 0
 loop:
   container verify of the snapshot commit (§15.5): the task's acceptance commands first,
   then its verify commands (de-duplicated) → rows with failure classes (§8)
   all passed                          → stopped_because = "passed"
   any environment or timeout class    → stopped_because = "environment"   (code cannot fix it)
   k == N                              → stopped_because = "max_iterations"
   budget spent                        → stopped_because = "budget"
   same failure signature as k-1       → stopped_because = "stuck"
   k += 1
   prompt = failing commands + failure excerpts (classify.failure_excerpt, ≤ 80 lines each,
            ≤ 6,000 characters in all), fenced and labelled as test output, plus:
            "fix the code; do not skip, delete or weaken tests unless the task asks for it"
   agy --conversation <same id> … (same settings, sandbox, model, remaining budget as --print-timeout)
   parse · checks · snapshot "room(T): round n fix k"   (any new check warning → stopped_because = "checks")
```

Each iteration is recorded under `rounds/<n>/inner/<k>/` (prompt.md, agy-stdout.jsonl, agy-stderr.log, container-verify-*.log). Iterations do not count against `max_rounds`. Warning `TESTS_CHANGED_IN_LOOP` is raised when a fix iteration modifies a test file, and the review brief lists each iteration's diff.

### 15.5 Container verify
1. `git archive <snapshot sha>` → a tar of **tracked files only** at exactly the reviewed-to-be commit (no `.git`, no hooks, no untracked or ignored files, no host `node_modules`).
2. Services: `docker network create --internal foreman-<room>-<task>-<n>`; each declared service starts on it with `--pull never`. With no services the verify container uses `--network none`.
3. `docker create --pull never --network none|<internal> --cap-drop ALL --security-opt no-new-privileges --pids-limit … --memory … --cpus … --user … --read-only --tmpfs /tmp --tmpfs <workdir>:exec [--mount type=volume,src=<deps_volume>,dst=…,readonly] --env <only container.env> <image> <shell> -c "<verify command>"`, then `docker cp - <id>:<workdir>` from the archive, then `docker start -a` with the verify timeout; `docker rm -f` always. One container per command; output captured by room.py into the round folder.
4. Never passed: `--privileged`, the Docker socket, any bind mount of a host path, host environment variables, `--network host`, a published port.
5. Images are never pulled during a loop (`--pull never`). `room.py container prepare` (user-run) pulls the pinned images and, if the room uses `deps_volume`, fills it by running the room's install command **on the base branch's committed lockfile only** (reviewed code), with network, in the same kind of container. Task-branch code never runs with network.
6. Cleanup: containers, the internal network and tmpfs go away after each command; containers carry a `foreman.room` label so `doctor` can find leftovers.

### 15.6 Threat model

Assets: the user's Windows account and files (credentials, SSH keys, browser data), the network (exfiltration), the repository and its history, The Foreman's records, the user's Docker environment, both agents' quotas.

| # | Threat | Mitigation | Residual risk |
|---|--------|-----------|---------------|
| T1 | Unreviewed agent code runs on the host | The loop runs code only in the container; `room_run` is unchanged | none new |
| T2 | Code escapes the container | Docker Desktop runs containers in a WSL2 VM; no privileges, all capabilities dropped, no-new-privileges, non-root user, no socket, no host mounts | A kernel or Docker escape reaches the VM and, from it, possibly the host. The container is a strong safeguard, **not a guaranteed boundary** (P7) |
| T3 | Secrets are read | No host env, no host mounts, tracked files only; the snapshot already refuses sensitive files | Secrets committed to the repo are visible, as they already are to the executor |
| T4 | Exfiltration over the network | `--network none`, or an `--internal` network that only reaches the declared services; no pulls during the loop | A declared service image with its own outbound behaviour cannot reach out either (internal network) |
| T5 | Write-back or persistence on the host | No bind mounts; results come back only as captured output; containers removed; deps volume read-only | Docker images and volumes persist by design; `doctor` lists `foreman.room` leftovers |
| T6 | Resource abuse (fork bomb, mining, disk fill) | pids, memory and CPU limits, tmpfs, per-command timeout, total budget | The machine can be slow during a loop |
| T7 | Prompt injection through test output fed back to the executor | Excerpts trimmed, fenced and labelled as data; the executor's permissions do not change, so injected text can only make it do what it could already do | A wasted iteration; the manager reviews the final diff |
| T8 | The executor games the tests (skips, deletes or weakens them) | Prompt rule; `TESTS_CHANGED_IN_LOOP`; review-brief risk hunks; per-iteration diffs | Subtle weakening still needs the manager's review |
| T9 | Quota or time runaway | N ≤ 5, time budget, stop on environment class, stop on stuck | Up to N extra executor runs per round (the executor's quota) |
| T10 | Supply chain of the images | Images pinned by digest; `--pull never` in the loop; doctor warns on tags | A pinned image the user chose can still be malicious |
| T11 | Dependency install scripts | Run only by `container prepare`, user-triggered, on the base branch's reviewed lockfile, in a container | Same trust as a developer installing dependencies |

### 15.7 Records (additive)
`run.json` gains `inner_loop` (null when the room has no loop): `{max, budget_minutes, container: {image, network: "none"|"internal", image_pinned}, iterations: [{k, verify: {status, head, failure_class, failure_classes, commands}, agent: null for k = 0, else {run_status, exit_code, conversation_id, result_status, agent_status, duration_s, usage, summary}, snapshot_sha, files, warnings}], stopped_because: passed|environment|max_iterations|budget|stuck|stopped|agent|checks|not_eligible (no_progress accepted as legacy alias), not_eligible_because?, final: {status, head, failure_class}}`. `verify.container` repeats `final`; `verify.status` and `verify.source` keep their meaning (host evidence).

### 15.8 Decisions (conservative defaults, 2026-11-22)
1. **Accept gate unchanged.** A container pass is recorded as `verify.container` and in the review brief, but the gate still needs a host pass of the branch head (`verify T` or `room_run = "after_round"`). The host run happens after the loop, so it checks the final head.
2. **Dependencies come from the owner's image**, optionally plus a read-only volume the owner fills (`deps_volume`, `deps_path`). The Foreman has no network step at all: **no `container prepare` command was built**, and §15.5 item 5 applies only to pulling, which the owner does by hand.
3. **Off by default:** `inner_loop = 0`; a room opts in with 1–5. `inner_loop_minutes = 30`.

### 15.9 As built
- `container.py` runs each verify command in a fresh container: `git archive` of the commit, rewritten so every entry and the workdir belong to `container.user` → `docker create` (flags in §15.5, enforced by tests; no `--workdir`, the command is `cd <workdir> && <command>`) → `docker cp -a - <id>:/` → `docker start -a` with the verify timeout → `docker rm -f`. `--read-only` is **not** used: `docker cp` cannot write into a read-only root filesystem, so the workdir lives in the container's own writable layer, which is removed with it.
- **Services keep the default capabilities.** Official database images switch users at start and exit under `--cap-drop ALL` (X5). Services run images the owner pinned, not task code, and still get `no-new-privileges`, the pid/memory/CPU limits and the internal network only. The verify containers keep `--cap-drop ALL`.
- `container.user` must be a numeric `uid[:gid]` other than 0; `container.workdir` an absolute path.
- Real-engine smoke test: `acceptance/RESULTS.md` X5.
- A missing image, a service that does not start or an engine error (exit 125) is class `environment`, so the loop stops without spending a fix.
- `innerloop.py` runs the loop; each fix iteration continues the conversation with the same model, effort, settings and sandbox. Its snapshot is `room(T): round n fix k - <title>`.
- After a loop with fixes, the round's `result.json`, `report.md`, `activity` and claim check come from the **last** iteration; every iteration's stream stays in `rounds/<n>/inner/<k>/`. `git.files`, totals and the scope and protected-path checks are recomputed for the whole round.
- New warnings: `CONTAINER_VERIFY_FAILED` (the loop ended without a container pass), `TESTS_CHANGED_IN_LOOP`, `INNER_LOOP_STUCK` (the loop stopped with no progress; repeated failure line). Events: `inner_loop_verify`, `inner_loop_fix`.
- `doctor` warns on an unpinned image and fails when the engine is missing.

---

## Appendix A — Gemini preamble (`prompts/gemini-preamble.md`)

```text
You are the implementing engineer for exactly ONE task, dispatched by The Foreman on behalf of
Claude, the technical lead. Your workspace is the repository root (the current directory).

Rules — not optional:
1. Do only this task. Do not start other tasks, phases or "next steps".
2. Edit files only inside the allowed paths in the task metadata. If the task needs a change
   elsewhere, stop and return status BLOCKED.
3. Do not run any git command that writes: no add, commit, push, pull, fetch, checkout, switch,
   reset, rebase, merge, stash, clean, tag, branch, remote or config. The Foreman commits your work.
4. No network access: no downloads, uploads, API calls, package installs or dependency changes.
5. Never read, print, search for or test credentials, keys, tokens, SSH files, credential managers
   or user-profile configuration.
6. Do not touch anything outside this repository.
7. If an instruction is ambiguous, conflicts with the specs, needs a decision, needs a permission
   you do not have, or needs a destructive operation: stop and return status BLOCKED with the
   reason and your questions. Do not guess.
8. Run commands only as the metadata section "Commands you may run" allows, one at a time, from the
   repository root. Do not chain commands (&&, ;, |). Never try to run a command outside the sandbox,
   rephrase a refused command, or use other tools or scripts to get around a refusal: any such attempt
   ends your run without a result.
9. Run the verification commands after your last edit. Report each command's real outcome. If a
   command was refused or not run, say so. Never claim a result you did not observe.
10. Do not write a report file. Your final answer is the JSON object defined by the provided schema,
    and nothing else.
11. Write in English. Keep Arabic product text exactly as specified (UTF-8).
```

## Appendix B — `templates/result.schema.json`

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["status", "summary", "files_changed", "commands_run", "questions", "open_issues"],
  "properties": {
    "status":         { "type": "string", "enum": ["DONE", "BLOCKED", "FAILED"] },
    "summary":        { "type": "string" },
    "files_changed":  { "type": "array", "items": { "type": "object", "additionalProperties": false,
                        "required": ["path", "change"],
                        "properties": { "path": { "type": "string" }, "change": { "type": "string" } } } },
    "commands_run":   { "type": "array", "items": { "type": "object", "additionalProperties": false,
                        "required": ["command", "outcome"],
                        "properties": { "command": { "type": "string" },
                                        "outcome": { "type": "string", "enum": ["passed", "failed", "denied", "not_run"] },
                                        "note":    { "type": "string" } } } },
    "blocked_reason": { "type": "string" },
    "requirement_map": { "type": "array", "items": { "type": "object", "additionalProperties": false,
                        "required": ["id", "files", "tests"],
                        "properties": { "id": { "type": "string" },
                                        "files": { "type": "array", "items": { "type": "string" } },
                                        "tests": { "type": "array", "items": { "type": "string" } },
                                        "note":  { "type": "string" } } } },
    "questions":      { "type": "array", "items": { "type": "string" } },
    "open_issues":    { "type": "array", "items": { "type": "string" } }
  }
}
```

## Appendix C — `run.json` example

```json
{
  "schema": 1,
  "task_id": "T-0007",
  "round": 1,
  "room_version": "0.1.0",
  "started_at": "2026-11-20T09:14:02+02:00",
  "ended_at": "2026-11-20T09:20:14+02:00",
  "duration_s": 372.4,
  "agent": {
    "command": "C:\\Users\\<you>\\.gemini\\bin\\agy.exe",
    "version": "1.5.9",
    "version_matches_tested": true,
    "mode": "accept-edits",
    "sandbox": true,
    "model": null,
    "exit_code": 0,
    "conversation_id": "c5843da9-8a3c-4233-ab20-810b5d2e5378",
    "denied_actions": [],
    "usage": { "input_tokens": 29677, "output_tokens": 3487, "total_tokens": 33164 }
  },
  "run_status": "COMPLETED",
  "result_status": "VALID",
  "agent_status": "DONE",
  "activity": {
    "commands": [
      { "command": "pnpm run typecheck", "state": "DONE", "exit_code": 0 },
      { "command": "pnpm run test", "state": "DONE", "exit_code": 0 }
    ],
    "files_written": ["packages/shared-types/src/ids.ts"],
    "refused_by_rule": [],
    "aborted_on": null
  },
  "git": {
    "branch": "room/T-0007",
    "base_sha": "b405455…",
    "head_before": "b405455…",
    "head_after_agent": "b405455…",
    "snapshot": "COMMITTED",
    "snapshot_sha": "3f2a1c9…",
    "files": [{ "path": "packages/shared-types/src/ids.ts", "status": "A" }],
    "insertions": 120,
    "deletions": 8
  },
  "checks": {
    "scope_violations": [],
    "protected_paths_touched": [],
    "sensitive_files": [],
    "permission_denials": []
  },
  "verify": {
    "status": "PASSED",
    "commands": [
      { "command": "pnpm run typecheck", "agent_exit_code": 0, "room_exit_code": 0, "duration_s": 21.0, "timed_out": false, "log": "verify-1.log" },
      { "command": "pnpm run test",      "agent_exit_code": 0, "room_exit_code": 0, "duration_s": 48.2, "timed_out": false, "log": "verify-2.log" }
    ]
  },
  "warnings": [],
  "verdict_hint": "READY_FOR_REVIEW"
}
```

## Appendix D — Data contract additions in 1.4 (for reports)

Every field below is **additive**: nothing existing was renamed or removed, and a reader must treat a missing field as "not recorded" (older rounds).

**`run.json`**

| Field | Type | Meaning |
|-------|------|---------|
| `agent.model` | string \| null | The model that actually ran the final attempt (null = agy default). Before 1.4: the room model |
| `agent.effort` | string \| null | Effort of the final attempt |
| `agent.model_requested`, `agent.model_source` | string \| null, `task`\|`room`\|`default` | What the task or room asked for |
| `ladder` | `{from, to, reason}` \| null | Set when the round ran on a ladder step: the failed round's model (null = agy default), the stronger model, and why (`VERIFY_FAILED`, `TIMEOUT`, `FAILED`, `BLOCKED`). `agent.model_source` is then `ladder` |
| `agent.model_fallback` | `{from, to, reason}` \| null | Set when the task model ran out of quota and the room model took over |
| `agent.attempts[]` | `{model, effort, exit_code, timed_out, quota_exhausted, conversation_id, files_written, usage}` | One per agy launch of the main round; `usage` holds the five normalized counters (`input_tokens`, `output_tokens`, `thinking_tokens`, `cache_read_tokens`, `total_tokens`, missing -> `null`) or `null` when absent |
| `agent.usage` | `{input_tokens, output_tokens, thinking_tokens, cache_read_tokens, total_tokens}` \| null | Summed usage across `agent.attempts[]` (main round launches only) |
| `usage` | `{input_tokens, output_tokens, thinking_tokens, cache_read_tokens, total_tokens}` \| null | Summed usage for the entire round (`agent.usage` + `inner_loop.usage` + `review_pass.usage`); missing counters stay `null` |
| `agent.slash_commands`, `agent.fan_out_allowed` | bool | The room's opt-ins |
| `activity.fan_out[]` | `{step, tool, state}` | Subagent / workflow steps seen in the stream |
| `continuation` | `{round, of_round, conversation_id, reason}` \| null | This round continued a stopped one |
| `verify.failure_class` | `environment`\|`timeout`\|`code`\|`flaky` \| null | Dominant class of the room run |
| `verify.failure_classes` | `{class: count}` | |
| `verify.commands[].failure_class`, `.failure_evidence`, `.reruns[]`, `.first_exit_code` | | Per command; `first_exit_code` only for flaky |
| `verify.container` | `{status, head, failure_class}` | Last container verify of the inner loop (evidence only; not the gate) |
| `inner_loop` | object \| null | §15.7; gains `usage` (sub-total across fix iterations `k >= 1`, five counters or `null`) |
| `inner_loop.mode` | `"shadow"` \| null | Set to `"shadow"` when running under shadow policy |
| `inner_loop.would` | string \| null | What the loop would do if active: `"continue"`, `"stop:passed"`, `"stop:stuck"`, `"stop:environment"`, etc. |
| `review` | `"review.md"` \| null | The round's review brief |
| `review_pass` | `{mode: "active"\|"shadow", conversation: string\|null, findings: list[str], files_changed: list[str], duration_s: float, model?: string\|null, usage?: object\|null}` \| null | Second executor conversation that reviews the round's diff when `verify.review_pass` is true (`shadow` denies write tools); `usage` holds the five-counter sub-total for the self-review run |
| `lessons_count` | int | Lessons injected into the prompt |
| `lessons.candidates` | list[str] | Candidate lessons proposed when a failure line recurs in 2+ rounds |
| `stuck_watch` | `{median_s, samples, threshold_s, flagged_at_s}` | §8 likely stuck |
| `task_size` | `{score, n_requirements, n_allowed_paths, body_length, n_verify_commands, history_median_s, history_samples, notice}` | Pre-launch size estimate and comparison with at least 5 similar-size accepted rounds (`TASK_LOOKS_BIG` when requirements > 6, `allowed_paths` > 15, or history median > 70% of `timeout_minutes`) |
| `tools` | `{mode, enforcement, denied_patterns, offered, denied_offered[], used[], used_denied[]}` | §6 denied tools |
| `requirement_map` | `{ids, rows: [{id, files, tests, check}], gaps}` \| null | §7 |
| `guards` | `[{guard, path, line, detail}]` | Deterministic diff guard findings (`guards.py`); secrets in `detail` are redacted to their first 4 characters |
| `leftovers` | `{stash_ref, files}` \| null | Set when non-ignored working-tree changes remained after the round's snapshot commit and were stashed with `<T> round <n> leftovers` |
| `canary` | `{name, sha256, tail}` | Per-round canary environment variable metadata (`canary.py`); stores only SHA-256 digest and last 6 characters (never the value) |
| `risk` | `{level: "LOW"\|"MEDIUM"\|"HIGH", reasons: list[str]}` | Risk score of the round (§4 matching rules; `review.compute_risk`), refreshed whenever `review.md` is rewritten; shown in the command summary, `review.md` and the UI |
| `owner_changes` | `{stash_ref, files, stream_available, message}` \| null | Recovery of an `INTERRUPTED` round: working-tree changes the executor's stream does not show it writing (the owner's edits) were stashed as `<T> recovery owner changes` instead of snapshotted; notice `OWNER_CHANGES_STASHED (files)`. When `agy-stdout.jsonl` is missing or unreadable (`stream_available` false) everything is stashed and the notice says so. Warning `OWNER_CHANGES_STASH_FAILED` when the stash itself failed |
| `auto_accept` | `{enabled, accepted, accepted_by, message?, reasons[], blocked_by[]}` | Auto-accept evaluation and decision (`autoaccept.py`); `accepted_by` is `"autoaccept"` when merged automatically, else null |
| `verify.acceptance` | `{status, commands[], failure_class?, failure_classes?}` | Present when the task has `acceptance` commands: `status` is `PASSED`, `FAILED`, `AWAITING_ROOM_RUN` or `NOT_RUN`; `commands[]` have the same fields as `verify.commands[]` (logs `acceptance-<i>.log`, or `verify-manual-<k>-acceptance-<i>.log` for a manual verify). A `FAILED` acceptance makes `verify.status` FAILED. The same block appears in `verify-manual-<k>.json` |
| warning `LOCKED_FILE_CHANGED (path)` | string | Blocking. A path in the task's `locked` list differs from its state at the base commit (edit, delete, rename away, mode change). `accept` and `verify` refuse while it stands |
| `run_status` (`CONFIG_ERROR`) | string | agy rejected a flag for the chosen model (for example `--effort is not supported`, `conflicts with --effort`); `agent_status` is `null`, the notice `CONFIG_ERROR (agy rejected <flag> for model <model>; ...)` names the flag and the model, and the round does not consume `policy.max_rounds` (like `AUTH_REQUIRED`) |
| `run_status` (`AUTH_REQUIRED`) | string | Added alongside `COMPLETED` / `CRASHED` / `TIMED_OUT` / `INTERRUPTED` / `ABORTED_PERMISSION` / `ROOM_ERROR`: agy printed a sign-in prompt on stderr and was killed within 5s (`agent_status` is `null`; the sign-in URL is never copied into `run.json`, `review.md`, or output; the round does not consume `policy.max_rounds` and does not require `feedback.md` on `rework` or plain `dispatch`) |
| new warnings | | `FAN_OUT_USED`, `DENIED_TOOL_USED`, `QUOTA_EXHAUSTED`, `FLAKY_VERIFY`, `CONTAINER_VERIFY_FAILED`, `TESTS_CHANGED_IN_LOOP`, `REQUIREMENT_MAP_GAPS`, `ELIDED_CODE`, `INNER_LOOP_STUCK`, `TESTS_PASS_WITHOUT_CHANGE`, `TESTS_WEAKENED`, `PLACEHOLDER_CODE`, `NEW_DEPENDENCY`, `SECRET_IN_DIFF` (blocking), `SECRET_IN_TEST_FIXTURE` (non-blocking), `DIRTY_AFTER_ROUND (files)`, `CONTEXT_FILE_CHANGED (path)`, `CANARY_TOUCHED (where)` (blocking) |
| `warnings` (`ELIDED_CODE`) | string | `ELIDED_CODE (file:line, …)` listing up to 10 entries when added lines contain placeholders instead of code |
| new notices | | `MODEL_LADDER (a -> b: reason)`, `LIKELY_STUCK (…)`, `TASK_LOOKS_BIG (<reasons> — split it)`, `MODEL_FALLBACK (a -> b)`, `FAN_OUT_USED` (room opt-in), `REVIEW_BRIEF_FAILED (…)`, `VERIFY_SLOWER (cmd, before -> after)`, `DIFF_BLOAT`, `ORPHAN_CODE`, `PHANTOM_IMPORT`, `AUTH_REQUIRED (open Antigravity or run \`agy\` and sign in)`, `AGENT_VERSION_CHANGED (v; tested t)` (emitted once per new installed version per room; `status` keeps showing it until `room.py --project <name> agent-version --accept`) |

**`room.toml`:** `agent.self_verify_minutes` (int, default `10`, must be `>= 0`; `0` tells the executor not to run verify commands itself and report them as `not_run`; `> 0` tells it to run each verify command at most once and stop waiting after N minutes because the room re-runs verify on the host); `agent.context_files` (list of repo-relative paths without `..`, default `["AGENTS.md", "GEMINI.md"]`; read from the task's base commit `base_sha` rather than the working tree); `agent.max_question_rounds` (int, default `3`, must be `>= 0`; how many rounds per task may end with the executor asking questions (`NEEDS_INPUT`); `0` removes the question rule from the preamble and a `NEEDS_INPUT` result is then treated as `BLOCKED` with the warning `QUESTIONS_NOT_ALLOWED`; the same happens to a question beyond the limit).

**Mid-round questions (`NEEDS_INPUT`):** the result `status` may be `NEEDS_INPUT` with `questions` holding 1 to 5 strings of at most 500 characters each (`result.schema.json`, `agent.validate_result`). A round that ends this way is `AWAITING_REVIEW` with `run.json` `verdict_hint = "NEEDS_ANSWER"`, `agent_status = "NEEDS_INPUT"` and `questions[]` (additive field; empty otherwise); `review.md`, `report.md`, the command summary and the UI list the questions. `room.py answer <task> "<text>"` (or `--file <path>`) works only when the last round ended `NEEDS_INPUT` with `NEEDS_ANSWER`: it writes `rounds/<n+1>/answers.md`, sets `task-state.json` `continuation` to `{of_round, conversation_id, reason: "NEEDS_INPUT", kind: "answer", round}` and moves the task to `REWORK_READY`. The next `dispatch` resumes the same executor conversation (`--conversation`) and sends only the answers (inside a fenced data block whose fence is longer than any backtick run in the text) plus a one-line reminder of the task, not the whole task again. That round (`run.json` `continuation.kind = "answer"`) is not counted by `policy.max_rounds` (`lifecycle.used_rounds`), and the question round itself is. Warnings: `QUESTIONS_NOT_ALLOWED`. Verdict hint value: `NEEDS_ANSWER`. Event: `answer_recorded {of_round}`.

**`state.json`:** `notified_agent_version` (string | null; remembers the last `agy` version already notified via `AGENT_VERSION_CHANGED` in a round, cleared by `agent-version --accept`).

**`~/.foreman/settings.json`:** `updates.mode` (`"auto"` | `"manual"`, default `"auto"`), `updates.check_hours` (int 1..168, default `24`), `notifications.enabled` (bool, default `true`), `usage.alert_tokens_5h` / `usage.alert_tokens_7d` (int >= 0, default `0`), `models.small` / `models.large` (model id strings, optional section), `ui.sounds` (bool, default `false`), `ui.window` (`"app"` | `"browser"`, default `"app"` — `"app"` launches Microsoft Edge in `--app` mode with `--user-data-dir` at `~/.foreman/edge-profile`, falling back to the default browser when Edge is missing or fails to start).

**`room.py` commands / flags:** `check` reads `room.toml` `agent.tested_version` when `--project`/`--room` is given and the template value only when no project is given; `agent-version [--accept]` prints or writes the installed `agy` version into `room.toml` `agent.tested_version` (preserving comments and formatting); `mark-merged <task> --commit <sha> --reason "<why>"` marks a `DRAFT` (work done by the manager outside the executor), `REJECTED` or `AWAITING_REVIEW` task as `MERGED_MANUALLY` after verifying via read-only git that `<sha>` exists and is an ancestor of `project.base_branch` (never writes to git; clears `open_task` if equal to `<task>`).

**`verify-manual-<k>.json`:** `failure_class`, `failure_classes`, commands as above, `rebased_from` (the reviewed head, when accept verified a rebased head), `red_check` (`{status, passed_commands, duration_s, reason}` when `verify.red_check` is true and verify passed), `warnings[]`, `notices[]`.

**`task-state.json`:** `continuation` (pending continuation), `rebases[] {ts, from_base, to_base, old_head, new_head, backup}`, `owner_edits[] {commit, files, why}`, `rewinds[] {ts, from_round, to_round, from_sha, to_sha, backup_ref}`, `accepted_by` (`"autoaccept"` when accepted automatically), `auto_accept_reasons[]`, `status: "MERGED_MANUALLY"` (counts as done in reports), `merged_commit` (string), `merged_reason` (string), and `history[]` entries for `MERGED_MANUALLY` carrying `commit` and `reason`.

**`events.jsonl`** new events: `model_fallback {from, to, reason}`, `inner_loop_verify {k, status, failure_class}`, `inner_loop_fix {k, run_status, snapshot}`, `lesson_added {text}`, `round_likely_stuck {at, elapsed_s, median_s, threshold_s, samples}`, `rebased {from_base, to_base, old_head, new_head, backup}`, `rebase_refused {conflicts, backup}`, `rewound {to_round, from_round, to_sha, from_sha, backup_ref, next_round, reason}`, `owner_edit {commit, files, why}`, `mentioned_paths_added {paths, not_addable?}`, `agent_version_accepted {version, previous}`, `task_merged_manually {commit, reason}`, `owner_changes_stashed {stash_ref, files, stream_available}`, `owner_changes_stash_failed {error}`; `rework_ready` may carry `continuation`; `manual_verify` may carry `rebased_from`, `red_check`; `verify_gate_skipped` may carry `after: "rebase"`; `task_accepted` may carry `accepted_by`, `reasons`.

**`show --json`:** `review` (the brief's text), `run.usage`.

**Files per round:** `review.md`; `agy-stdout.attempt-<k>.jsonl` / `agy-stderr.attempt-<k>.log` (quota fallback); `verify-<i>-rerun-<k>.log`; `inner/<k>/` (prompt.md, agy-stdout.jsonl, agy-stderr.log, container-verify-<i>.log, container-verify-engine.log); `self-review/` (prompt.md, agy-settings.json, agy-stdout.jsonl, agy-stderr.log).

---

## Appendix E — Profiling the test suite (slowest 20 tests)

To measure per-test durations and list the 20 slowest tests from `app/`:

- Via the timing runner in `tests/helpers.py` (`TimedTextTestRunner` / `run_timed`):
  - `python tests/helpers.py -v --top 20` (or `-p test_dispatch.py` to scope to one file).
  - `tests/test_timing.py` provides `measure_suite(suite, top=20)` and unit tests for the timing helpers without running the full suite during discovery.
- Or directly with Python 3.12's built-in `unittest` timing flag:
  - `python -m unittest discover -s tests -v --durations 20`
