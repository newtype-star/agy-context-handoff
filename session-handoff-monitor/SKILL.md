---
name: session-handoff-monitor
description: >-
  Supervise one or more Antigravity conversations with a zero-token background
  sentinel, SQLite lineage, Task Ledgers, and 3-phase CAS handoff locks,
  trigger /handoff at 450k tokens (retryable force-inject past 512k;
  customizable via thresholds.json), supervise autonomous task stalls via
  TASK_STALLED_IDLE with 90s->180s->300s backoff and safety vetoes, assemble
  deterministic prompts with P0 unanswered-turn hoisting, authoritative
  execution contracts, Step-0 verification, and runtime anchors, spawn pinned
  continuation sessions in the same project and true model (including
  Orchestrator), distinguish 429 rate limits from weekly quota exhaustion,
  guard active Swarm workers, recover RPC/API errors, handle server restarts,
  and self-handoff the monitor at 450k. Use when monitoring Antigravity
  sessions, configuring auto-handoff, managing cross-generation Task Ledgers,
  adding/pausing/resuming/adopting monitored slots, or switching daytime voice
  vs. overnight silent supervision.
---

# Session Handoff Monitor (V2.2)

Supervise local Antigravity conversations continuously across context resets and autonomous execution stalls before built-in compaction or premature idle stops degrade progress.

## Zero Global Hook Declaration

The outer `session-handoff-monitor` skill (V2.2) deploys **zero global or workspace `hooks.json`**. All outer supervision runs out-of-process via the zero-token `sentinel.py` poller, `handoff_helper.py` CLI, and SQLite lineage/lock/ledger coordination (`lineage.sqlite`), leaving Antigravity native `PreToolUse` behavior untouched. When the optional inner `agy-context-handoff` 3-event plugin (`PreInvocation`, `PostInvocation`, `Stop`) is also installed, both layers coordinate seamlessly through shared `lineage.sqlite` and read-only inspection of `ctx_state.json`.

## Files Beside This Skill

- Extensible UI model catalog: [models.json](./config/models.json)
- SQLite lineage ledger, `task_ledgers` & 3-phase CAS lock: [lineage_db.py](./scripts/lineage_db.py)
- Shared utilities, incremental transcript cache, P0 intent detection, execution-contract reconciliation, read-only git breakpoint fingerprints, anchors & Swarm guard: [_common.py](./scripts/_common.py)
- Zero-token background sentinel (with `TASK_STALLED_IDLE` anti-stall supervision): [sentinel.py](./scripts/sentinel.py)
- State, prepare, stall-nudge, ledger, extract, prompt assembly, adopt, spawn & pin CLI: [handoff_helper.py](./scripts/handoff_helper.py)

For all general Windows four-layer routing, tool flags, Chromium AXTree retry, minimized-window silent restore, `cua-driver` / `windows-mcp` usage, and physical mouse/keyboard voice redlines, **load and follow the `windows-computer-use` skill** (if installed in your environment; otherwise always prefer pure background UIA inspection before any foreground mouse/keyboard fallback).

---

## Core Invariants

1. **Context Metric & Fixed Guardrails**:
   - Context is `input_tokens + cache_read_tokens` of the latest `PLANNER_RESPONSE` in `transcript.jsonl` (matches UI `Ctx`), read via byte-offset incremental parsing in `TranscriptCache`.
   - Trigger `/handoff` at **450,000 tokens** (`450k`, overridable via `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` or `--threshold`).
   - **Retryable 512k Force-Inject**: If `[handoff-req:<request_id>]` (or legacy `/handoff`) has not landed in `transcript.jsonl` (`last_handoff_step <= sent_step`) while `ctx > force_inject_threshold` (default `512,000`), `sentinel.py` emits `HANDOFF_FORCE_INJECT` with `attempt: 1..3`. Retries are capped at **3 attempts**, gated by either **60 s cooldown** since `force_injected_at` or a **`>= 8,000` token jump** since `last_force_inject_ctx` with a **`>= 15 s` minimum debounce**. Hard quota exhaustion (`is_quota_error: true`) always takes priority over 450k/512k handoff nudges.

2. **Delivery Channel Split (Project Boundary)**:
   - **Same `projectId` (`delivery_mode = send_message`)**: Call `send_message` directly with Template A rendered by `prepare-handoff` / `prepare-stall-nudge` (zero UI disruption, works while screen is locked). Template A resolves `~/.gemini/config/plugins/mattpocock-skills/skills/handoff/SKILL.md` dynamically from `Path.home()` (when installed) because `<SYSTEM_MESSAGE>` does not expand slash commands, and explicitly overrides `/handoff`'s default `%TEMP%` path with the canonical handoff path.
   - **Different `projectId` (`delivery_mode = windows_mcp`)**: `send_message` is rejected across projects. Deliver single-line Template B via the **Cross-Project Delivery** procedure below.

3. **Model Fidelity, Unknown-Model Resilience & Phase 0 Orchestrator Scope**:
   - UI model labels resolve via `config/models.json` (`exact_map` + regex `patterns` + observed slug pass-through). Passing an unknown `--ui-model` to `mark`, `self-update`, or `spawn` **never exits with error**; it emits `model_mapping_warning` and preserves the existing model (or falls back to `resolve_latest_model`).
   - Bidirectional Orchestrator inference (`analyze_model_evidence`) reads model changes strictly from `USER_INPUT` / `USER_SETTINGS_CHANGE` (never tool output), survives trailing `/handoff` turns, respects explicit manual switches (including to unmapped models), and inherits `parent_orchestrator` from `lineage.sqlite`.
   - **Phase 0 Verification 4 Empirical Scope (`CreateConversation` with Orchestrator)**:
     - Live verification confirms `CreateConversation(model="gemini-pro-orchestrator")` and `gemini-pro-orchestrator-neon` return HTTP 200 and keep `PLANNER_RESPONSE.model` set to the Orchestrator model ID across execution turns (no silent downgrade to `flash`).
     - However, `CreateConversation` exposes no `mode` parameter and **does not automatically enable UI Plan mode** (no `<plan_execute_protocol>` injection, no `Plan mode is off` transition, and no automatic switch to `orchestratorExecutorModel`). When `spawn` reports `orchestrator_enabled: true`, include `orchestrator_plan_mode_note` in the handoff report so the user can toggle Plan mode in UI if two-phase planning is needed.

4. **SQLite Lineage, Task Ledgers, 3-Phase CAS Locks & Concurrency Safety**:
   - `lineage.sqlite` (`lineage`, `handoff_locks`, and `task_ledgers`, WAL mode, `BEGIN IMMEDIATE`, zero FTS5 tables) is the single authoritative multi-generation store; `monitor-state.json` stores slim active-slot pointers.
   - `task_ledgers` (keyed by `root_lineage_id`, serialized atomic mirror to `<handoffs_dir>/<root_lineage_id>/task_ledger.json` via `.task_ledger.json.lock`) stores structured `goal`, `execution_mode` (`autonomous | awaiting_user | paused | completed`), monotonic `revision` (optimistic CAS via `--expected-revision`, no-op protected), `items`, `acceptance_criteria`, `idempotency_checks`, read-only `breakpoint`, and `stall_state`. Setting `--mode completed` enforces a completion gate while non-skipped items remain unfinished unless `--force-complete` is explicitly passed.
   - All state mutations (`add`, `mode`, `mark`, `adopt`, `spawn`, `self-update`, and `sentinel --auto-adopt`) run through `_common.mutate_state_atomic` (short file lock around re-read -> in-memory patch -> atomic replace; zero HTTP RPC inside the lock) so concurrent updates never clobber each other.
   - `spawn` acquires a 3-phase CAS lease (`preparing` -> `created` -> `committed`, reverting to `aborted` if `CreateConversation` raises; `mark_lock_created` and `commit_handoff` enforce strict ownership CAS):
     - If `committed`: returns `already_committed` and adopts the leaf descendant without creating a duplicate window.
     - If `created` with `new_cid`: verifies `GetConversation(new_cid)` is not 404, inherits the lock's real `initiator` and title, skips `CreateConversation`, and completes pin rotation + `commit_handoff` + atomic state update.
     - If `preparing` with an active lease (`lease_active == true`): exits non-zero with `lock_busy`.
   - `sentinel.py` checks `resolve_leaf_descendant(cid)` and `inspect_lock(cid)` first: committed descendants trigger `SLOT_ADOPT`, while active `preparing` / `created` locks set `lock_deferred: true` and skip that cycle.
   - `CreateConversation` attaches `tags: ["lineage:<root_id>", "parent:<old_cid>", "gen:<N>"]` (verified persisted in `GetConversation` by Phase 0 Verification 5A; never use `ListConversations`).

5. **Phase 3 Continuity Guarantees (`build-prompt` & `TASK_STALLED_IDLE`)**:
   - **P0 Unanswered User Message Hoisting**: `build-prompt` calls `detect_pending_user_turn(...)` and hoists `[P0 UNANSWERED USER MESSAGE — ADDRESS FIRST]` (`<= 1,100` chars, 35%/65% head+tail overflow capping) **above** `opening_prompt` so unanswered user questions, stop/correction directives, or unacted latest turns are answered FIRST in the continuation session.
   - **Authoritative `execution_mode` Contract**: When a Task Ledger exists, `reconcile_execution_contract(...)` prepends `[AUTHORITATIVE EXECUTION CONTRACT · mode=<mode>]` directly onto `opening_prompt`, overriding any conflicting standby/resume prose in custom handoff text.
   - **Cross-Project Breakpoint CWD Safety & Step-0 Verification**: `build-prompt` only captures a live read-only UTF-8/CJK-safe git fingerprint (`GIT_OPTIONAL_LOCKS=0`, `core.quotePath=false`, `cwd_basename` only, `<= 10` dirty paths) when `--cwd <workspace_dir>` is explicitly passed; omitting `--cwd` reuses the workspace's already-stored `ledger.breakpoint` so the monitor's own repo never poisons a monitored slot. Prompts inject a shell-portable `[Step-0 Pre-Mutation Verification]` command (`verify --root-lineage-id "<root_lineage_id>"`) and a priority-budgeted `<= 4,000`-char `RUNTIME_ANCHOR` (skipping Gen-2+ `step 0` machine prompts to prevent stale directive leakage).
   - **No-Ledger Zero-Impact**: When a monitored slot has no Task Ledger, `sentinel.py` emits zero `TASK_STALLED_IDLE` events and `build-prompt` preserves exact V2.1 output.

6. **429 Rate Limit vs. Weekly Quota Exhaustion, Freshness & Swarm Guard**:
   - **Transient 429 (`is_rate_limit: true, is_quota_error: false`)**: Keep normal exponential backoff recovery via `ERROR_IDLE` / `HANDOFF_ERROR_IDLE`.
   - **Hard / Weekly Quota Exhaustion (`is_quota_error: true`)**: Stop nudging immediately, **never click `Enable Overages`**, alert the user (voice in daytime) to switch models manually, and run `mark --state "<STATE>" <slot> --wait-after-step <last_step> --clear-timeout`.
   - **Freshness Anchor Separation**: `--sent-step` records `handoff_initial_requested_at` for handoff `.md` freshness (`min_mtime = handoff_initial_requested_at - 5s`). Subsequent `--wait-after-step` / `--refresh-timeout` calls advance only the timeout clock (`handoff_requested_at`) so valid handoff docs are never falsely rejected as stale.
   - **Swarm `members.json` Guard**: Before emitting `HANDOFF_NEEDED` or `TASK_STALLED_IDLE`, `sentinel.py` inspects `.system_generated/swarm/members.json` and checks active Swarm workers (`role != "coordinator"` and `not killed`) and running subagents.
   - **Non-blocking coordinator**: Never call `ask_question` inside the monitor itself; report decisions/alerts in plain text (plus daytime voice when urgent).

---

## Cross-Project Delivery (Delegated to `windows-computer-use` V2)

All four-layer routing, minimized-window silent restore (Layer 1), Chromium AXTree retry (Layer 3), `cua-driver` / `windows-mcp` tool options, and physical mouse/keyboard voice redlines are governed by the **`windows-computer-use`** skill (§一, §四, §五, §六). Apply those rules together with the **Antigravity-specific sequence and UI invariants** below:

1. **Layer 1 Pre-Flight (no voice)**:
   - Run `handoff_helper.py tail <target_cid> --n 4` and verify no parallel `RUN_STATE_RUNNING` slot is using host physical mouse/keyboard (isolated `exebox-*` sandboxes do not conflict; if host desktop is busy, defer 25–30 s via `schedule(DurationSeconds=30)`).
   - If Antigravity is minimized, restore it silently via Layer 1 per `windows-computer-use` §四.3 without stealing focus.

2. **Layer 3 `cua-driver` Pure Background Recon & Attempt (no voice)**:
   - Call `list_windows(app="Antigravity")` -> `get_window_state(pid, window_id, include_screenshot=false, tree_format="compact", query="Select model|Message input|Send now|Skip|Continue|<target_cid_or_title>")` (apply `windows-computer-use` §四.3 Chromium empty-shell retry if needed).
   - Capture `Btn "Select model, current: <label>"` for `--ui-model` fidelity.
   - **Antigravity Invariant — Unsent Draft Guard**: Inspect `Cmb "Message input"`. If non-empty, do **not** overwrite the user's draft; defer and report.
   - Attempt pure background interaction via `run_steps` with `observe:{}` (using shorthand step syntax and omitting default background parameters per `windows-computer-use` §四.1–§四.2). Only escalate when `run_steps` returns `background_unavailable` or verified `no_change` (`windows-computer-use` §四.4).

3. **Escalated Foreground / Layer 4 `windows-mcp` Fallback**:
   - **Voice & Physical Input Boundary (`windows-computer-use` §六 + `silent_mode`)**:
     - Pure Layer 1 and Layer 3 background operations never play voice alerts.
     - **Daytime (`silent_mode: false`)**: Before **any** foreground physical input — whether escalating `cua-driver` (`delivery_mode="foreground"`, `foreground_fallback=true`, or `bring_to_front`) or using Layer 4 `windows-mcp` — if a local TTS alert script (e.g. `voice-call.ps1`) is configured in your environment, play it and wait ~5 s after it returns (`windows-computer-use` §六.2). One alert covers one continuous sequence; play completion voice alert **only after dual verification succeeds and only when foreground input was actually used**.
     - **Overnight (`silent_mode: true`)**: Skip voice alerts (`voice-call.ps1`) completely and log in text only (still try Layer 1 / Layer 3 background first).
   - **Antigravity Foreground Sequence (Layer 4 `windows-mcp`)**:
     1. If Antigravity is not focused, switch via `App(mode="switch", name="<window title substring>")`.
     2. If another conversation is open, locate the target sidebar item via `Snapshot(active_only=True, use_vision=false, use_ui_tree=true)` (filter target match with a short Layer 1 script) and `Click` it.
     3. Capture only the bottom input band via `Screenshot(region=[int(W*0.20), int(H*0.72), W, H])` and locate the input box from the actual pixels.
     4. Load single-line Template B via `Clipboard(mode="set", text=<Template B>)`, then deliver in one `Batch`:
        `steps=[{"action":"click","loc":[x,y]}, {"action":"shortcut","shortcut":"ctrl+v"}, {"action":"shortcut","shortcut":"enter"}, {"action":"wait","duration":1.5}]` with `coord_space="image"`, `observe=True`, `observe_region=[int(W*0.20), int(H*0.72), W, H]`.
   - **Antigravity UI Invariants**:
     - **`/btw` pane offset**: Never hardcode input coordinates; an open `/btw` pane (`tab=side_question__`) shifts the main input box left and upward.
     - **`ask_question` popup interception**: Never click popup options or `Skip`. If the popup absorbs the first Enter (text stays in input box and orange send button `→` appears at bottom-right), click `→` in the same continuous UI sequence and re-verify.
     - **Swarm queued bubble `Send now`**: Queued `/handoff` bubbles do not auto-dequeue while waiting on Swarm workers (or when `ctx > force_inject_threshold`, default `512,000`); click the bubble's `Send now` (`→`) button and verify `USER_INPUT` lands in `transcript.jsonl`.
     - **Overages redline**: Never click `Enable Overages`.
   - **Mandatory Dual Verification**: Verify landing or queuing using both `handoff_helper.py tail <target_cid> --n 3` and post-action observation before returning control.

---

## Setup & Lifecycle

1. **Initialize** (new monitoring setup only; when inheriting an existing `monitor-state.json`, reuse it directly):
   ```powershell
   python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" init `
     --state "<STATE_PATH>" --cid "<cid1>" --cid "<cid2>" [--threshold 450000] [--silent] [--db "<LINEAGE_DB>"]
   ```
   `init` writes `<brain_root>/<self_cid>/scratch/monitor_role.flag`, registers the monitor as `role="handoff_monitor"`, extracts Gen-0 `root_anchor_text` from `transcript_full.jsonl` (fallback `transcript.jsonl`) for each slot, and registers each slot in `lineage.sqlite`.

2. **Baseline Check & Dual Guards**:
   - Run `sentinel.py --state "<STATE_PATH>" --once` and process any pending events first.
   - Start background sentinel (`run_command`, `WaitMsBeforeAsync=500`, `IsDaemon=false`, `NotificationTimeoutSeconds=11400`):
     ```powershell
     python -X utf8 "<SKILL_DIR>\scripts\sentinel.py" --state "<STATE_PATH>" --interval 30 --heartbeat 10800 [--db "<LINEAGE_DB>"]
     ```
     (Use `--interval 15` whenever any slot is `handoff_requested`. **Operational note on `--auto-adopt`**: when running only this external monitor, keep `--auto-adopt` **off** by default and run `handoff_helper.py adopt` explicitly upon `SLOT_ADOPT`; enable `--auto-adopt` only when concurrent inner-layer handoffs are running.)
   - Register 2-hour fallback cron via `schedule(CronExpression="15 */2 * * *", IsDaemon=false)` that runs `manage_task(Action="list")` and restarts `sentinel.py` if missing.
   - End the turn with no further tool calls so waiting costs zero tokens.

3. **Server Restart Self-Healing**: On `[Notice] All your background tasks have been stopped due to server restart`, immediately run `sentinel.py --once`, recreate the `15 */2 * * *` cron, handle any triggered events, and restart `sentinel.py`.

---

## Handling Sentinel Events

Process every item in `events`, verify completion criteria, and restart `sentinel.py` before ending the turn.

- **`SLOT_ADOPT` (committed successor detected in `lineage.sqlite`)**:
  - If `--auto-adopt` is not enabled, run:
    ```powershell
    python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" adopt --state "<STATE>" <slot>
    ```
  - Transitively catches up Gen `k -> ... -> N` to the leaf descendant, resets stall-nudge tracking fields, and updates `monitor-state.json` atomically. Report the adoption (`old_cid` -> `new_cid`, `generation`, `chain`) and restart `sentinel.py`.

- **`RPC_UNAVAILABLE` (3 consecutive `GetConversation` failures, missing LS env vars, or immediate HTTP 401/403/ConnectionRefused)**:
  - Inspect `error` and `consecutive_failures`:
    - `missing_ls_env`: check `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`.
    - `HTTP 403` / `Port ... not allowed for HTTP`: diagnose Terminal Sandbox restriction (Phase 0 Verification 5B; check `enableTerminalSandbox` or rerun in a non-sandbox channel).
    - `HTTP 401` / `ConnectionRefused`: Antigravity LS restarted or CSRF token rotated; alert the user (voice in daytime if sustained) and verify LS connectivity.
    - Transient `5xx`: retry `sentinel.py --once`; alert user if persistent.

- **`HANDOFF_NEEDED` (`ctx >= threshold`, default `450k`, includes `active_swarm_workers`)**:
  1. Run `prepare-handoff` to check locks/Swarm, generate `request_id` (`hreq_<8hex>`), plan `<handoffs_dir>/<root_lineage_id>/gen<N>.md`, and render Template A / single-line Template B:
     ```powershell
     python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" prepare-handoff --state "<STATE>" <slot>
     ```
     If `lock_blocked` is `true`, do not double-send; wait or `adopt` if `leaf_descendant` is already committed.
  2. Deliver `prompt_text` via `send_message` (Template A) or Cross-Project Delivery (Template B). Capture `Select model, current: ...` if visible.
  3. Run the emitted `mark` command (`--status handoff_requested --sent-step <last_step> --request-id <request_id> --planned-doc "<planned_doc>"`, plus `[--ui-model "<label>"]` and `[--force-injected --ctx <ctx>]` if immediately force-injected).
  4. **Done when**: state is `handoff_requested` with `handoff_request_id` and `handoff_initial_requested_at` recorded, and `sentinel.py` is running at `--interval 15`.

- **`HANDOFF_FORCE_INJECT` (unreceived at `ctx > force_inject_threshold`, default `512k`, `attempt: 1..3`)**:
  1. Check `handoff_helper.py tail <cid> --n 4` first — if `[handoff-req:...]` just landed, skip duplicate delivery and mark `--force-injected --ctx <ctx>`.
  2. For `windows_mcp` slots: follow Cross-Project Delivery (try Layer 3 `cua-driver` `get_window_state(query="Send now")` + background `run_steps` with `observe:{}` first; escalate to foreground with daytime voice + ~5 s wait only if background returns `background_unavailable`/`no_change`) -> click queued bubble's `Send now` (`→`) (or paste single-line Template B if bubble absent) -> dual-verify `USER_INPUT` in `transcript.jsonl`. Play completion voice alert **only if daytime (`silent_mode: false`) AND foreground physical mouse/keyboard input was actually used**.
  3. For `send_message` slots (still unreceived): resend Template A carrying the same `[handoff-req:<request_id>]`.
  4. Mark `handoff_helper.py mark --state "<STATE>" <slot> --force-injected --ctx <ctx>` and restart `sentinel.py --interval 15`. (After attempt 3, sentinel stops retrying automatically.)

- **`HANDOFF_READY` (freshness-verified handoff reply + `RUN_STATE_IDLE`)**:
  1. Assemble the verified continuation prompt (hoisting any P0 unanswered user message, reconciling authoritative `execution_mode`, adding Step-0 pre-mutation verification, reconciling voice clause, extracting full-transcript anchors within 4,000 chars, and injecting YAML metadata + full ancestor chain into the handoff `.md`):
     ```powershell
     python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" build-prompt `
       --state "<STATE>" <slot> --out "<SCRATCH>\prompt-<slot>-gen<N>.txt" [--handoff-doc "<path>"] [--cwd "<workspace_dir>"]
     ```
     Review the JSON summary (`handoff_doc_validation`, `inferred_model`, `model_evidence`, `opening_prompt_extracted`, `ancestors_count`, `pending_user_turn`, `ledger_mode`). Omit `--cwd` for cross-project slots so the stored workspace `ledger.breakpoint` is preserved untouched.
  2. Spawn & rotate pin (3-phase CAS idempotent; pass captured `--ui-model` or verified `--model` explicitly):
     ```powershell
     python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" spawn `
       --state "<STATE>" <slot> "<SCRATCH>\prompt-<slot>-gen<N>.txt" `
       --model "<verified_model_id>" --handoff-doc "<handoff_md_path>"
     ```
  3. **Done when**: `spawn` succeeds (or cleanly reports `already_committed` / `recovered_from_created`), `pin_results` succeeded (`new_pinned: true`, `old_unpinned: true`), `sentinel.py --once` confirms the new session is `RUN_STATE_RUNNING`, clickable `conversation://` links and the handoff `file:///` link are reported, **if `orchestrator_enabled: true` the `orchestrator_plan_mode_note` (Phase 0 Verification 4) is explicitly reported to the user**, and `sentinel.py` is restarted (`--interval 30` if all active slots are `watching`, else `--interval 15`).

- **`TASK_STALLED_IDLE` (autonomous Task Ledger unfinished while `watching` slot is `RUN_STATE_IDLE` below `threshold`)**:
  - Emitted only after `90s -> 180s -> 300s` backoff (max 3 attempts; auto-resets on `ledger.revision` bump or new human `USER_INPUT`, never on `[stall-nudge:...]`) and ONLY when all safety vetoes pass (not `USER_CANCELED` via `last_canceled` or `ctx_state.json`, no pending background `run_command`/`schedule` via `has_pending_background_task` or `ctx_state.json` `last_stop_fully_idle=false`, not `ask_question`, not `in_plan_mode`, no active Swarm/subagent, no terminal/quota error, no active handoff lock).
  1. Run `prepare-stall-nudge` to re-verify freshness, ledger mode, locks, Swarm, and backoff cap:
     ```powershell
     python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" prepare-stall-nudge --state "<STATE>" <slot>
     ```
     If `"should_nudge": false`, skip delivery (log `skip_reason`) and restart `sentinel.py`.
  2. Deliver `prompt_text` via `send_message` (Template A) or Cross-Project Delivery (strictly single-line Template B), both carrying `[stall-nudge:<nudge_id>]` (automatically filtered from structured anchors).
  3. Run the emitted `mark` command (includes `--reset-stall-nudges` before `--stall-nudge-step <last_step> --stall-nudge-rev <rev>` automatically when `recovered=true`; updates slot fields and SQLite `stall_state_json` without bumping `ledger.revision`).
  4. Restart `sentinel.py`. If all 3 attempts are exhausted with no ledger progress, report the stall to the user instead of looping further.

- **`HANDOFF_IDLE_UNCONFIRMED` / `HANDOFF_TIMEOUT` / `HANDOFF_NO_ACK` / `HANDOFF_ERROR_IDLE`**:
  - `HANDOFF_IDLE_UNCONFIRMED`: inspect `extract <cid> --state "<STATE>"`. If it is a valid interim acknowledgement waiting on subagents/Swarm, run `mark --state "<STATE>" <slot> --wait-after-step <last_planner_step>` (extends timeout without shifting `handoff_initial_requested_at`) and restart `--interval 15`. If the doc failed freshness or the session stopped without writing a handoff, resend once.
  - `HANDOFF_TIMEOUT` (900 s): inspect `tail <cid> --n 6`. If actively progressing, extend via `mark --state "<STATE>" <slot> --refresh-timeout` (preserves `handoff_initial_requested_at`) and restart `--interval 15`.
  - `HANDOFF_NO_ACK` (180 s `IDLE` with `last_handoff_step <= sent_step`): on Swarm-active `windows_mcp` slots, queued bubbles do not auto-dequeue — verify bubble and click `Send now` (`→`) following Cross-Project Delivery (conditional voice only when escalating foreground in daytime), verify `USER_INPUT` lands, mark `--force-injected --ctx <ctx> --refresh-timeout`, and restart `--interval 15`.
  - `HANDOFF_ERROR_IDLE`: if `is_quota_error` is `true`, apply the hard quota guardrail; if `is_rate_limit` is `true` or transient error, nudge once via the slot's `delivery_mode` to finish writing the handoff.

- **`ERROR_IDLE` (unrecovered terminal error while `watching`)**:
  - If `is_quota_error` is `true`: apply the hard quota guardrail (do not nudge, never click `Enable Overages`).
  - Otherwise (including transient 429 `is_rate_limit: true`): send a short resume nudge (`Your previous step was interrupted by an API/network error. Please check local file and background task states first to avoid duplicate writes, then resume from the breakpoint.` — or the Simplified Chinese equivalent when operating in `zh-CN`; both are automatically filtered from structured anchors), update via `mark --state "<STATE>" <slot> [--reset-nudges] --nudge-step <last_step>`, and restart `sentinel.py`.

- **`SELF_THRESHOLD` (monitor's own context `>= self.threshold`, default `450k`)**:
  1. Cancel this monitor's `schedule` cron and ensure no `sentinel.py` task remains running.
  2. Write a complete 6-part handoff document to `<handoffs_dir>/<monitor_root_id>/gen<N>.md` (or `%TEMP%` if unavailable), naming `<STATE_PATH>`, `<LINEAGE_DB>`, this `SKILL.md` path, and every active/paused slot snapshot.
  3. Create successor `Antigravity Session Monitor (Cont. <N+1>)` (or `Antigravity 会话监控与管理 (续<N+1>)` in `zh-CN`) via `ConversationService/CreateConversation` in the same `projectId` and current model, instructing it to read this `SKILL.md` and handoff doc and immediately resume monitoring without waiting for confirmation.
  4. Run `handoff_helper.py self-update --state "<STATE>" --cid <new_cid>` (writes `monitor_role.flag` and updates `lineage.sqlite` as `handoff_monitor`) and switch pins (`pin <new_cid> --pinned true` and `pin <self_cid> --pinned false`), then stop completely.

---

## V2.2 Disk Footprint & In-Place Upgrade Notes

Keep per-run monitor state (`monitor-state.json`, `monitor-log.jsonl`, prompt files) inside the monitor's `scratch/` directory, never inside a project workspace. Upgrading from V2 / V2.1 introduces the following disk paths and behaviors:

- **SQLite Lineage, Lock & Task Ledger Store**: `ANTIGRAVITY_LINEAGE_DB` -> `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` (fixed canonical path shared with `agy-context-handoff`, ignoring `PLUGIN_DATA`; WAL mode, zero FTS5 tables; existing V2.1 databases upgrade seamlessly in place with `CREATE TABLE IF NOT EXISTS task_ledgers`).
- **Canonical Handoff & Ledger Mirror Directory**: `ANTIGRAVITY_HANDOFFS_DIR` -> `~/.gemini/antigravity/handoffs/<root_lineage_id>/gen<N>.md`, `task_ledger.json` (serialized atomic mirror written only when a ledger exists), and `anchors/` (for >1,500-char overflow excerpts and >800-char pending user turns), with full compatibility for `%TEMP%` handoff docs.
- **Scratch Markers**: `<brain_root>/<self_cid>/scratch/monitor_role.flag` (monitor identity), `<brain_root>/<old_cid>/scratch/handed_off.lock` (written on `commit_handoff`), and optional inner plugin `<brain_root>/<cid>/scratch/ctx_state.json` (read-only telemetry for `USER_CANCELED` and `fullyIdle=false` vetoes).
- **Zero-Loss Upgrade Migration**: Legacy V2 `monitor-state.json` `slot["history"]` entries are idempotently migrated into `lineage.sqlite` before slimming JSON fields.

---

## Routine Operations

- **Add slot live** (if already `>= threshold`, default `450k`, kill running sentinel first, add, `prepare-handoff` + deliver + `mark`, then start `--interval 15`):
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" add --state "<STATE>" <cid>`
- **Manage a slot's Task Ledger** (unambiguous `--state <STATE> --slot <slot>`, or `--cid <cid>` / `--root-lineage-id <id>`):
  ```powershell
  python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" ledger init --state "<STATE>" --slot <slot> --goal "<goal>" --item "T1:<title>"
  python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" ledger update --state "<STATE>" --slot <slot> --set-status T1=done --evidence "T1=<proof>"
  python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" ledger show --state "<STATE>" --slot <slot> --format markdown
  python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" ledger verify --state "<STATE>" --slot <slot> --cwd "<workspace_dir>"
  python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" ledger reset-stall --state "<STATE>" --slot <slot> --also-clear-ctx-state
  ```
- **Prepare handoff / stall-nudge templates**:
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" prepare-handoff --state "<STATE>" <slot> [--delivery-mode send_message|windows_mcp]`
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" prepare-stall-nudge --state "<STATE>" <slot> [--delivery-mode send_message|windows_mcp]`
- **Assemble verified prompt + P0/contract/Step-0 + YAML/ancestors + runtime anchors**:
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" build-prompt --state "<STATE>" <slot> --out "<PROMPT_FILE>" [--handoff-doc "<DOC>"] [--cwd "<WORKSPACE_DIR>"]`
- **Adopt latest leaf descendant**:
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" adopt --state "<STATE>" <slot>`
- **Inspect tail / extract**:
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" tail <cid> --n 5`
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" extract <cid> --state "<STATE>"`
- **Switch daytime / overnight silent mode** (also syncs `lineage.sqlite` `voice_clause`):
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" mode --state "<STATE>" daytime|silent`
- **Switch runtime language (`en` default / `zh-CN` optional)**:
  Pass `--lang zh-CN` (or `--lang en`) to `handoff_helper.py` subcommands, set `AGY_CTX_LANG=zh-CN`, or set `"lang": "zh-CN"` in `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` (precedence: `--lang` > `AGY_CTX_LANG` > `thresholds.json["lang"]` > `"en"`).
- **Pause / resume all**:
  `python -X utf8 "<SKILL_DIR>\scripts\handoff_helper.py" mark --state "<STATE>" --all --status paused|watching`
