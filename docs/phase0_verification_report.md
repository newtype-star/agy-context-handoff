# Phase 0 Isolated Platform Micro-Verification Report

**English** | [简体中文](./phase0_verification_report.zh-CN.md)

> **Test Date**: 2026-12-07 (UTC 2026-12-06T22:23–22:30)  
> **Environment**: Windows + Antigravity LS (`ANTIGRAVITY_LS_VERSION=hub-2.38.0`) + `agy.exe` (`%LOCALAPPDATA%\agy\bin\agy.exe`) + Python 3.12+  
> **Isolation & Cleanup Statement**: Zero modifications to `~/.gemini/config/`; `ListConversations` was never called; `ANTIGRAVITY_CSRF_TOKEN` was never printed or written to disk; all 11 temporary probe conversations were deleted inside `try...finally` via `DeleteConversation` and double-verified to return HTTP 404 on `GetConversation`; temporary workspace `.agents\` and `%TEMP%\agy_phase0_hook_*` directories were 100% removed.

---

## 0. Executive Summary

| ID | Verification Target | Verdict | Key Finding | Critical Impact on Phase 1 / Phase 2 |
| :--- | :--- | :--- | :--- | :--- |
| **V1** | `PreToolUse` fallback semantics for `{}`, non-zero exit, and 0-byte stdout | **Confirmed (Critical Inversion)** | `{}` (exit 0) = **fail-closed hard deny**; non-zero exit (exit 1) = **fail-closed step error**; **0-byte empty stdout (exit 0)** = **pass-through / no intervention** | Never emit `{}` or exit non-zero as a pass-through or error fallback in `PreToolUse`. Wrap every hook in top-level `try...except` and emit **0-byte stdout + exit 0** for pass-through (or explicit `{"decision":"allow"}` when bypassing confirmation). Phase 2 avoids registering `PreToolUse` altogether. |
| **V2** | Exact `PostInvocation` trigger timing | **Confirmed (PASS)** | Fires strictly **after** tool execution finishes: `PreInvocation` -> `PreToolUse` -> `PostToolUse` -> **`PostInvocation`**; both `PLANNER_RESPONSE` and tool-result (`GENERIC`) steps are already flushed to `transcript.jsonl` | Hooks can read `stdin.transcriptPath` immediately without polling or sleep to obtain the latest `input_tokens + cache_read_tokens` and tool results, and can inject steps cleanly via `injectSteps`. |
| **V3** | Hook subprocess environment inheritance | **Confirmed (Critical Constraint)** | Hook subprocesses inherit **only** `ANTIGRAVITY_CONVERSATION_ID` — **not** `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`. Workspace plugins (`.agents/plugins/<name>/`) additionally get `PLUGIN_ROOT` (`= cwd`), without `PLUGIN_DATA` | **Hooks cannot call `ConversationService` HTTP API directly.** Rollovers triggered from hooks must use **Hook `injectSteps` -> Agent executes helper CLI via `run_command`** (`run_command` inherits all four `ANTIGRAVITY_*` env vars), or an external process with LS credentials. |
| **V4** | Orchestrator model inheritance via `CreateConversation` | **Confirmed (Partial Inheritance)** | `CreateConversation` accepts `model="gemini-pro-orchestrator"` and `gemini-pro-orchestrator-neon` (HTTP 200) and keeps `PLANNER_RESPONSE.model` set to the Orchestrator ID across turns (no downgrade to `flash`); **does NOT enter Plan mode** (no `<plan_execute_protocol>`, no `Plan mode is off`, no switch to `orchestratorExecutorModel`) | API-spawned Orchestrator continuations retain model identity and routing without downgrading, but start outside UI Plan mode (API has no `mode` parameter). Both opening prompts and jump cards must note this so users can toggle Plan mode in UI if needed. |
| **V5A** | `CreateConversation` `metadata.tags` persistence | **Confirmed (PASS)** | Single and multiple tags (e.g. `["phase0-probe:orch", "phase0-probe:second"]`) persist verbatim in `metadata.tags` across creation and post-completion `GetConversation` | Safe to tag continuation sessions with lineage/parent/gen metadata and inspect via single-session `GetConversation` (never rely on slow `ListConversations` tag filtering). |
| **V5B** | Local HTTP sandbox connectivity & baseline environment | **Confirmed (PASS)** | `run_command` calling `http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` returns **HTTP 200** in `14.4–38.2 ms`; read-only inspection confirms `enableTerminalSandbox: false` and `permissionPreset: AGENT_PERMISSION_PRESET_TURBO` | Direct local API access works cleanly when Terminal Sandbox is off; scripts must still detect HTTP 403 / `Port ... not allowed for HTTP` / `ConnectionRefused` and degrade gracefully to the outer monitor on sandboxed hosts. |

---

## 1. Verification 1: `PreToolUse` Fallback Semantics (`{}`, Non-Zero Exit, 0-Byte Stdout)

### 1.1 Methodology
- Temporarily created `.agents\hooks.json` (with `"matcher": "*"`) in the workspace pointing to `%TEMP%\agy_phase0_hook_<uuid>\probe_hook.py`, matching only target probe sessions via a unique `PHASE0_HOOK_PROBE_<uuid>_<CASE>` token in `lastUserInput` (non-target sessions received `{"decision":"allow"}` for `PreToolUse` and `{}` for other events).
- Spawned 4 single-step `run_command` probe sessions using `model="gemini-4-neon-low"` comparing 4 `PreToolUse` outputs:
  1. `NORMAL`: `{"decision":"allow"}` + exit `0`;
  2. `EMPTY_OBJ`: `{}` (valid JSON missing `decision`) + exit `0`;
  3. `NONZERO_EXIT`: empty stdout + stderr `PHASE0_SIMULATED_HOOK_FAILURE` + exit `1`;
  4. `EMPTY_RAW`: 0-byte empty stdout + exit `0`.
- Inspected each session's `transcript.jsonl` and probe log, then removed each probe session via `DeleteConversation` in `finally`.

### 1.2 Observed Results

| Case | `PreToolUse` Output | Tool Step 2 Status | `PostToolUse` Fired? | `transcript.jsonl` Step 2 Summary |
| :--- | :--- | :--- | :--- | :--- |
| `NORMAL` | `{"decision":"allow"}` + exit `0` | `DONE` | Yes (8 events) | `Command exited with code 0. Command output: PHASE0_NORMAL_OK` |
| `EMPTY_OBJ` | `{}` + exit `0` | **`ERROR`** | **No** (7 events) | `Encountered error in step execution: tool call denied by pre-tool hook: ` |
| `NONZERO_EXIT` | empty stdout + stderr + exit `1` | **`ERROR`** | **No** (7 events) | `Encountered error in step execution: JSON hook "jsonhook__phase0-probe-workspace_PreToolUse_0_0" failed: command failed: exit status 1, stderr: PHASE0_SIMULATED...` |
| `EMPTY_RAW` | 0-byte stdout + exit `0` | **`DONE`** | **Yes** (8 events) | `Command exited with code 0. Command output: PHASE0_EMPTY_RAW_OK` |

### 1.3 Conclusions & Design Impact
- **Conclusions**:
  1. Emitting `{}` (without `decision`) from `PreToolUse` is **fail-closed (hard deny)**: the tool never runs and `PostToolUse` is skipped.
  2. Exiting non-zero from `PreToolUse` is also **fail-closed (step error)** and feeds truncated stderr back to the model.
  3. Emitting **0-byte stdout + exit 0** is **fail-open pass-through** (defers cleanly to Antigravity's native permission policy).
- **Design Impact**:
  - Never `print("{}")` as a pass-through or exception fallback in `PreToolUse`.
  - Phase 2 registers zero `PreToolUse` hooks (only `PreInvocation` and `PostInvocation`) to completely eliminate tool-execution blocking risk.

---

## 2. Verification 2: Exact `PostInvocation` Trigger Timing

### 2.1 Methodology
- Registered all 6 hook events (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, `Stop`) across the V1 probe sessions.
- Recorded high-resolution timestamps (`time.time_ns()` offset in ms), `invocationNum`, `initialNumSteps`, `stepIdx`, and `toolCall`, and synchronously read `stdin.transcriptPath` inside each hook to snapshot line counts and step states.

### 2.2 Observed Timeline (`NORMAL` Case)

```text
[0] +   0.0ms  SessionStart    inv=None initSteps=None  transcript=1 line:  [0:USER_INPUT(DONE)]
[1] +  96.6ms  PreInvocation   inv=0    initSteps=1
[2] +3638.7ms  PreToolUse      stepIdx=2 tool=run_command
               transcript=2 lines: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE, tools=['run_command'])]
[3] +4270.5ms  PostToolUse     stepIdx=2 tool=run_command err=""
[4] +4391.4ms  PostInvocation  inv=0    initSteps=1
               transcript=3 lines: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE), 2:GENERIC(DONE)]
[5] +4507.4ms  PreInvocation   inv=1    initSteps=3
[6] +7304.9ms  PostInvocation  inv=1    initSteps=3
               transcript=4 lines: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE), 2:GENERIC(DONE), 3:PLANNER_RESPONSE(DONE)]
[7] +7405.1ms  Stop            terminationReason="NO_TOOL_CALL"
```

- Even when `PreToolUse` denied/errored (`EMPTY_OBJ`, `NONZERO_EXIT`) and skipped `PostToolUse`, `PostInvocation(inv=0)` still fired strictly after step 2 (`GENERIC ERROR`) was flushed to `transcript.jsonl` (3 lines).
- Additional observations:
  - `invocationNum` is **0-indexed**; `initialNumSteps` reflects the step count prior to the invocation (`1` -> `3`).
  - All 6 event payloads include `['artifactDirectoryPath', 'conversationId', 'cwd', 'hookEventName', 'lastUserInput', 'modelName', 'rootConversationId', 'transcriptPath', 'workspacePaths']`, where `rootConversationId` enables O(1) subagent/Swarm worker exemption.

### 2.3 Conclusions & Design Impact
- `PostInvocation` runs strictly after all tool calls in the invocation complete and both `PLANNER_RESPONSE` and `GENERIC` steps are on disk — ideal for zero-race lock detection and loop termination (`terminationBehavior: "terminate"` + `metadata.user_markdown` jump card).

---

## 3. Verification 3: Hook Subprocess Environment Variable Inheritance

### 3.1 Methodology
- Tested two temporary workspace configurations (never touching `~/.gemini/config/`):
  1. Standalone workspace hooks: `.agents\hooks.json` (all 6 events);
  2. Workspace plugin hooks: `.agents\plugins\phase0-probe-plugin\plugin.json` + `hooks.json`.
- Logged only boolean presence (`bool(os.environ.get(k))`) and variable names matching `ANTIGRAVITY_*`, `AGY_*`, `PLUGIN_*`, `HOOK_*` (never printing values), compared against a `run_command` baseline.

### 3.2 Observed Results (Boolean Presence & Variable Names Only)

| Environment Variable | `run_command` Shell (Control) | Workspace `.agents\hooks.json` | Workspace Plugin `.agents\plugins\<name>\hooks.json` |
| :--- | :---: | :---: | :---: |
| `PLUGIN_ROOT` | `False` | `False` | **`True`** (`= os.getcwd()`, plugin root dir) |
| `PLUGIN_DATA` | `False` | `False` | `False` (uninstalled workspace plugin; docs note *installed plugins* only) |
| `ANTIGRAVITY_LS_ADDRESS` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_CSRF_TOKEN` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_PROJECT_ID` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_CONVERSATION_ID` | `True` | **`True`** | **`True`** |

- All matching variable names observed inside hook subprocesses:
  - Standalone `.agents\hooks.json`: `['AGY_BROWSER_ACTIVE_PORT_FILE', 'AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP', 'ANTIGRAVITY_CONVERSATION_ID']`
  - Workspace plugin: `['AGY_BROWSER_ACTIVE_PORT_FILE', 'AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP', 'ANTIGRAVITY_CONVERSATION_ID', 'PLUGIN_ROOT']`

### 3.3 Conclusions & Design Impact
- Hook subprocesses do **not** inherit `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`.
- **Architecture Decision**:
  - **Hook Layer** (`PreInvocation` / `PostInvocation`): reads `stdin` + local files (`transcript.jsonl`, `lineage.sqlite`, `ctx_state.json`, `handed_off.lock`) and injects bounded instructions via `injectSteps`.
  - **Agent / `run_command` Layer** (`agy_new_context.py`): runs with full `ANTIGRAVITY_*` env inheritance to execute `CreateConversation` and `UpdateConversation`.
  - **Shared DB Path**: `lineage_db.get_default_db_path()` intentionally ignores `PLUGIN_DATA` and defaults to `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` so hooks, inner CLI, and outer monitor always share one database.

---

## 4. Verification 4: Orchestrator `CreateConversation` Model Inheritance (Includes V5A)

### 4.1 Methodology
- Verified official local model IDs via `agy models` (`gemini-pro-orchestrator`, `gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator-argon`, `gemini-4-carbon-high`, etc.) and inspected `config.json` read-only (`orchestratorModel: MODEL_PLACEHOLDER_M427`, `orchestratorExecutorModel: MODEL_PLACEHOLDER_M535`).
- Ran 6 controlled `CreateConversation` probes with custom `tags` (cleaned up in `try...finally`), polling `GetConversation` to `RUN_STATE_IDLE` and checking `metadata.tags`, `transcript.jsonl`, `PLANNER_RESPONSE.model`, `input_tokens`, and Plan-mode markers:
  1. `gemini-pro-orchestrator` + minimal `"OK"` prompt + `tags=["phase0-probe:orch"]`;
  2. `gemini-4-carbon-high` + identical `"OK"` prompt + `tags=["phase0-probe:carbon-ok"]` (token baseline);
  3. `gemini-pro-orchestrator` + system-prompt/tool introspection JSON prompt + multi-tag `tags=["phase0-probe:orch", "phase0-probe:second"]`;
  4. `gemini-pro-orchestrator-neon` + identical introspection prompt + `tags=["phase0-probe:orch-neon"]`;
  5. `gemini-4-carbon-high` + identical introspection prompt + `tags=["phase0-probe:carbon"]`;
  6. `gemini-pro-orchestrator` + single-step `run_command` (`echo ORCH_EXEC_TEST`) + `tags=["phase0-probe:orch-tool"]`.

### 4.2 Observed Results

| Probe Case | Requested `model` | `Create` Status / Latency | `GetConversation` `metadata.tags` | `PLANNER_RESPONSE.model` | `input_tokens` | Plan Mode / Protocol Observations |
| :--- | :--- | :---: | :--- | :--- | :---: | :--- |
| 1. `orch-ok` | `gemini-pro-orchestrator` | HTTP 200 / `61.4 ms` | `["phase0-probe:orch"]` | `gemini-pro-orchestrator` | `19892` | No `<plan_execute_protocol>`, no `Plan mode is off` |
| 2. `carbon-ok` | `gemini-4-carbon-high` | HTTP 200 / `78.2 ms` | `["phase0-probe:carbon-ok"]` | `gemini-4-carbon-high` | `19897` | Only 5-token delta vs `orch-ok`, confirming no Plan protocol section was injected |
| 3. `orch-introspect` | `gemini-pro-orchestrator` | HTTP 200 / `50.9 ms` | `["phase0-probe:orch", "phase0-probe:second"]` | `gemini-pro-orchestrator` | `20018` | Self-reported: `has_plan_execute_protocol: false`, `plan_mode_phrase: null`, `plan_related_tools: []` |
| 4. `orch-neon-introspect` | `gemini-pro-orchestrator-neon` | HTTP 200 / `57.9 ms` | `["phase0-probe:orch-neon"]` | `gemini-pro-orchestrator-neon` | `20023` | Self-reported: `has_plan_execute_protocol: false`, `plan_mode_phrase: null` |
| 5. `carbon-introspect` | `gemini-4-carbon-high` | HTTP 200 / `43.9 ms` | `["phase0-probe:carbon"]` | *(45s poll timeout before cleanup)* | — | Creation & tag persistence both succeeded |
| 6. `orch-tool` | `gemini-pro-orchestrator` | HTTP 200 / `38.3 ms` | `["phase0-probe:orch-tool"]` | step 1: `gemini-pro-orchestrator`<br>step 3: `gemini-pro-orchestrator` | step 1: `19898`<br>step 3: `2343 + 17849 cache` | Ran `run_command` directly (`ORCH_EXEC_TEST`); never entered Plan mode, never emitted `Plan mode is off`, never switched to `gemini-4-carbon-high` |

### 4.3 Conclusions & Design Impact
- **V4 Conclusion**: `CreateConversation` faithfully preserves `gemini-pro-orchestrator` / `gemini-pro-orchestrator-neon` without silent fallback to `flash`, but exposes no `mode` parameter and starts outside UI Plan mode. Continuation prompts and jump cards therefore explicitly remind the user to toggle Plan mode manually if needed.
- **V5A Conclusion**: `tags` passed to `CreateConversation` persist 100% verbatim in `metadata.tags` and can be inspected cheaply via `GetConversation` (`2.8–28.0 ms`) without ever calling `ListConversations`.

---

## 5. Verification 5B: Local HTTP Sandbox Connectivity & Baseline Environment

### 5.1 Methodology
1. Sent 3 consecutive `POST` calls from `run_command` via Python `urllib.request` to `http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` with `Content-Type: application/json`, `Connect-Protocol-Version: 1`, and `x-antigravity-csrf-token`.
2. Read-only inspection of non-sensitive user settings in `~/.gemini/config/config.json`.

### 5.2 Observed Results
- **HTTP Connectivity & Latency**:
  - Loopback host: `localhost` (ephemeral LS port);
  - 3 consecutive `GetConversation` calls returned **HTTP 200** in **`38.2 ms`, `20.2 ms`, `14.4 ms`** (subsequent V4 measurements: `GetConversation` `2.8–28.0 ms`, `CreateConversation` `38.3–78.2 ms`, `DeleteConversation` `~47.3 ms`).
- **Baseline Host Settings** (`~/.gemini/config/config.json` -> `userSettings`):
  - `"enableTerminalSandbox": false`
  - `"sandboxEnabledAtV2Migration": false`
  - `"autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_EAGER"`
  - `"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"`
  - `"nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ALLOW"`

### 5.3 Conclusions & Design Impact
- Local `ConversationService` access from `run_command` is fast and unblocked when Terminal Sandbox is disabled.
- For sandboxed hosts where `enableTerminalSandbox: true` rejects loopback HTTP (HTTP 403 / `Port ... not allowed for HTTP` / `ConnectionRefused`), `agy_new_context.py` detects deterministic sandbox blocks, persists `sandbox_blocked=true`, and exits cleanly (`rc=0`) so the outer monitor handles rollover without ever requesting `BypassSandbox`.

---

## 6. Cleanup & Zero-Residue Audit

| Cleanup Target | Count / Path | Verification Result |
| :--- | :--- | :--- |
| Temporary probe sessions (V4 + V5A) | 6 (`<probe-cid-1>` .. `<probe-cid-6>`) | All `DeleteConversation` returned HTTP 200; follow-up `GetConversation` returned **HTTP 404** |
| Temporary probe sessions (V1/V2/V3) | 5 (`<probe-cid-7>` .. `<probe-cid-11>`) | All `DeleteConversation` returned HTTP 200; follow-up `GetConversation` returned **HTTP 404** |
| Temporary workspace `.agents` dir | `<workspace>/.agents` | Removed; `AGENTS_EXISTS=False` |
| Temporary probe temp dirs | `%TEMP%\agy_phase0_hook_*` | Removed; `TEMP_EXISTS=False` |
| Global config directory | `~/.gemini/config/` | Read-only inspection only; zero writes |

---

## 7. Phase 3 Empirical Addendum (V2.2 `Stop` Hook, `PreInvocation` Flush Timing & `projectId` Discovery Boundary)

> - **Probe Date**: 2026-12-08
> - **Environment**: Windows + Antigravity LS (`ANTIGRAVITY_LS_VERSION=hub-2.38.0`) + `agy.exe` (`1.5.25`) + Python 3.12+
> - **Isolation & Cleanup Statement**: Zero modifications to `~/.gemini/config/` or the project workspace (no `.agents/` created inside the repository); all temporary probes ran inside isolated `%TEMP%\agy_phase3_probe_<id>` directories with parent `ANTIGRAVITY_*` env vars stripped for CLI runs; zero secrets or tokens printed; all 3 LS probe sessions and 4 CLI probe sessions were deleted and verified absent (`HTTP 404` / `in_list_after_clean=false`) with all temporary directories removed.

### 7.1 Summary of Phase 3 Probe Findings

| ID | Verification Target | Verdict | Key Empirical Finding | Critical Impact on Phase 3 (V2.2) |
| :--- | :--- | :--- | :--- | :--- |
| **P3-A** | `CreateConversation` `projectId` / `.agents/` workspace discovery boundary (`hub-2.38.0`) | **Confirmed (Boundary)** | Omitting `projectId` sets `metadata.projectId: "outside-of-project"`. Passing an unregistered temp directory `%TEMP%\agy_phase3_probe_<id>` stores it verbatim in `metadata.projectId` (HTTP 200), but **`hook_fired: false`** — Antigravity LS does NOT mount unregistered paths as workspaces or discover `.agents/hooks.json` there (only registered workspace projects or `~/.gemini/config/`). | Keep isolated black-box tests executing `hook_entry.py` directly as subprocesses in `tempfile.TemporaryDirectory()`, never creating `.agents/` inside the repository. |
| **P3-B** | `Stop` hook `stdin` schema & fail-open semantics (`agy.exe 1.5.25`, 4 cases / 5 runs / 24 events) | **Confirmed (PASS)** | Exact **14 `stdin` keys**: `artifactDirectoryPath`, `continuationActive`, `conversationId`, `cwd`, `error`, `executionNum`, `fullyIdle`, `hookEventName`, `lastUserInput`, `modelName`, `rootConversationId`, `terminationReason`, `transcriptPath`, `workspacePaths` (`invocationNum` and `initialNumSteps` are absent on `Stop`; `rootConversationId` is present). Both **`{}` + exit 0** and **0-byte stdout + exit 0** are **fail-open** (`rc=0`, `status="SUCCESS"`, zero stderr). | Select **`Stop`** (over `PostInvocation` `force_continue`) for Pillar 3 inner anti-stall: zero per-tool-call overhead, O(1) child/Swarm exemption via `rootConversationId`, and native `terminationReason` / `fullyIdle` / `error` / `executionNum` fields. |
| **P3-C** | `Stop` hook continuation (`{"decision":"continue"}`) & **`continuationActive=false` quirk** | **Confirmed (CRITICAL QUIRK)** | `executionNum` is **0-indexed** (`0` on 1st `Stop`, not `1`). Returning `{"decision":"continue","reason":"..."}` injects a `SYSTEM_MESSAGE` (`source="SYSTEM"`), resumes `PreInvocation(invocationNum=1, initialNumSteps=3)` -> `PLANNER_RESPONSE` -> `PostInvocation(inv=1)` -> 2nd `Stop` (+82 ms after `PostInvocation`). On the 2nd `Stop`, `executionNum` incremented **`0 -> 1`**, **while `continuationActive` stayed `false`** (contradicting `hooks.md` §6; `hub-2.38.0` parity unverified due to P3-A). | **Never rely on `continuationActive` alone** (would cause an infinite token-burn loop). Enforce multi-layer loop protection: durable `ctx_state.json` counter (`stall_continue_count < 2` without `task_ledgers.revision` advancing, persisted with `strict=True` abort-on-write-error), independent `executionNum < 2` without progress + `executionNum < 4` hard intra-turn ceiling, `<= 8` per-generation cap, and block if `executionNum is None and continuationActive is True`. |
| **P3-D** | `PreInvocation` transcript flush timing (Turn 1 & Turn 2 `-r` resume) | **Confirmed (PASS)** | On both Turn 1 and Turn 2 (`-r <cid>`), `PreInvocation(inv=0)` already observed the new `USER_INPUT` step flushed on disk (`marker_in_transcript=true`), and `stdin.lastUserInput` also held the stripped prompt. CLI `1.5.25` sets `stdin.transcriptPath` to `transcript_full.jsonl` (vs. `transcript.jsonl` in `hub-2.38.0`). | Use disk `entries` as primary source in `detect_pending_user_turn(...)`, enabling `stdin.lastUserInput` fallback only under strict flush-lag guards (`not entries`, or `invocationNum == 0` with `max_entry_step < initialNumSteps - 1` and trailing step `!= SYSTEM_MESSAGE`). |
| **P3-E** | `PostInvocation` `force_continue` vs. `Stop` hook comparison | **Confirmed (Trade-off)** | Returning `{"terminationBehavior":"force_continue","injectSteps":[{"systemMessage":...}]}` on `PostInvocation(inv=0)` resumed 1 turn (`SYSTEM_MESSAGE`, `source="SYSTEM_SDK"`), but suppressed `Stop` on that turn (`executionNum` remained `0` on final `Stop`) and lacks `terminationReason`, `fullyIdle`, `error`, and `executionNum`. | Confirms `Stop` hook as the strictly safer anti-stall mechanism: fires only once when the loop terminates and cleanly vetoes `USER_CANCELED`, `ERROR`, `MAX_INVOCATIONS`, and `fullyIdle != true`. |

### 7.2 Phase 3 Probe Matrix & Observations (`agy.exe 1.5.25`)

| Case | Hook Under Test | Hook Output | Observed Behavior |
| :--- | :--- | :--- | :--- |
| Case 1 (`STOP_EMPTY_OBJ`) | `Stop` | `{}` + exit `0` | Completed cleanly (`rc=0`, `status="SUCCESS"`, empty stderr) — fail-open confirmed |
| Case 2 (`STOP_EMPTY_RAW`) | `Stop` | 0-byte stdout + exit `0` | Completed cleanly (`rc=0`, `status="SUCCESS"`, empty stderr) — fail-open confirmed |
| Case 3 (`STOP_CONTINUE_ONCE`) | `Stop` | 1st `Stop`: `{"decision":"continue","reason":"..."}`; 2nd `Stop`: `{}` | 1st `Stop` had `executionNum=0, continuationActive=false, terminationReason="NO_TOOL_CALL", fullyIdle=true, error=""`; injected step 2 `SYSTEM_MESSAGE`, ran `PreInvocation(inv=1, initSteps=3)` -> `PLANNER_RESPONSE` -> `PostInvocation(inv=1)` -> 2nd `Stop` (+82 ms) with **`executionNum=1` and `continuationActive=false`** |
| Case 4 (`POST_FORCE_CONTINUE`) | `PostInvocation` | `inv=0`: `{"terminationBehavior":"force_continue","injectSteps":[...]}` | Resumed 1 turn via `SYSTEM_SDK` message; suppressed `Stop` on `inv=0` (`executionNum` stayed `0` on final `Stop`); no `terminationReason` / `fullyIdle` visibility |
| Turn 2 Resume (`-r <cid>`) | `PreInvocation` | `{}` + exit `0` | `PreInvocation(inv=0, initSteps=3)` saw all 3 lines including `[2: USER_INPUT(USER_EXPLICIT, DONE)]` already flushed on disk and reflected in `stdin.lastUserInput` |

### 7.3 Phase 3 Cleanup & Zero-Residue Audit

| Cleanup Target | Count / Path | Verification Result |
| :--- | :--- | :--- |
| Temporary LS probe sessions (P3-A) | 3 (`<probe-p3-ls-1>` .. `<probe-p3-ls-3>`) | All `DeleteConversation` returned HTTP 200; follow-up `GetConversation` returned **HTTP 404** |
| Temporary CLI probe sessions (P3-B..E) | 4 (`<probe-p3-cli-1>` .. `<probe-p3-cli-4>`) | Deleted via `agy.exe conversations clean -y` (`rc=0`, `in_list_after_clean=false`) and residual CLI brain dirs removed (`EXISTS=False`) |
| Temporary probe temp dirs | `%TEMP%\agy_phase3_probe_*` | Removed (`TEMP_DIR_EXISTS=False`, `REMAINING_PROBES=0`) |
| Workspace `.agents` & global `~/.gemini/config/` | `<workspace>/.agents`, `~/.gemini/config/` | Never created / never modified (`WS_AGENTS=False`) |
