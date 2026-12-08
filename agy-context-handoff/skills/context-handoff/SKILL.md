---
name: context-handoff
description: >-
  Write a complete 6-section handoff document, manage cross-generation Task
  Ledgers and Step-0 breakpoint verification via task_ledger.py, trigger
  transactional context rollover via agy_new_context.py at 350k/420k semantic
  breakpoints (default 512k window, customizable via thresholds.json; or on
  explicit user request), preserve unanswered user turns, and search/read
  multi-generation ancestor handoff docs, transcripts, and Swarm/subagent child
  sessions on demand via search_lineage.py. Use when
  approaching context limits, running autonomous multi-generation tasks,
  executing proactive handoffs, or recovering exact historical details from
  previous generations in the same session lineage.
---

# Context Handoff (C-Lite Inner Layer · V2.2)

This skill works alongside the `agy-context-handoff` plugin's **3-event fail-open lifecycle hooks** (`PreInvocation`, `PostInvocation`, `Stop` — zero `PreToolUse`, zero `PostToolUse`, zero `SessionStart`) to preserve unanswered user turns, track machine-readable cross-generation Task Ledgers & DoD, prevent premature autonomous stalls, verify workspace breakpoints before side effects, perform zero-focus-steal transactional rollovers, and search ancestor handoff documents, main transcripts, and child transcripts on demand.

## 1. Script Locations & Dual-Layer Coordination

All three core CLIs live under this plugin's `scripts/` directory (`../../scripts/` relative to this file; when a formal T1/T2 or Stop notice fires, the hook injects the exact absolute path):

- Transactional rollover CLI: `scripts/agy_new_context.py`
- Cross-generation Task Ledger & Step-0 verification CLI: `scripts/task_ledger.py`
- Cross-generation handoff, transcript & child-session search / reader (V2.3): `scripts/search_lineage.py`

> **Platform Constraint (Phase 0 Verification 3)**: Antigravity hook subprocesses inherit only `ANTIGRAVITY_CONVERSATION_ID`, never `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`. Rollovers must therefore be executed by the agent via `run_command` calling `agy_new_context.py`, not directly from inside a hook.

This plugin shares a single SQLite database (`~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` by default; tables: `lineage`, `handoff_locks`, `task_ledgers`) and 3-phase CAS lease lock with the outer fallback monitor (`session-handoff-monitor`, 450k default, customizable via `thresholds.json`):
- After a successful inner commit, `agy_new_context.py` writes `handed_off.lock`, `PostInvocation` immediately `terminate`s the old loop and renders a clickable jump card `[<title>](conversation://<new_cid>)` via `metadata.user_markdown`, and the outer monitor automatically adopts the new generation without double-spawning;
- If Terminal Sandbox deterministically blocks local loopback HTTP (HTTP 403 / `ConnectionRefused` / missing LS credentials), `agy_new_context.py` records `sandbox_blocked=true` and exits with `rc=0` returning `{"degraded_to_outer": true}`. **NEVER request `BypassSandbox`**; continue completing the task and let the outer monitor handle fallback. Single transient timeouts never lock `sandbox_blocked` and may be retried.
- **No-Ledger Zero-Impact Compatibility**: Sessions that do not initialize a Task Ledger keep exact V2.1 behavior (zero `Stop` hook continuation, zero SQLite DB auto-creation on fresh installs, zero `ctx_state.json` writes from `Stop`, and identical `RUNTIME_ANCHOR` output).

## 2. When to Roll Over & Pre-Flight Gates

| Watermark / Trigger | Required Action |
| :--- | :--- |
| `< 220k` tokens | Rejected by default by `agy_new_context.py` to avoid burning prompt cache. Pass `--force-manual` only when the user explicitly requests an immediate handoff. |
| `350k` tokens (default T1 soft notice; configurable via `thresholds.json`) | Roll over proactively **only if a self-contained phase just finished and substantial work remains**; if the task can wrap up naturally within ~50k tokens, finish it directly without rolling over. |
| `420k` tokens (default T2 mandatory wrap-up; configurable via `thresholds.json`) | **Wrap up only the current atomic step** (do not start a new phase), cancel active `schedule` timers, update the Task Ledger if active, write the handoff document, and execute `agy_new_context.py` immediately (overdue sessions fall back to the outer monitor). |

All pre-flight gates must pass before calling `agy_new_context.py` (otherwise the script exits with `rc=2`):
1. **No Active Swarm / Running Subagents**: Never roll over with un-killed Swarm workers or running `invoke_subagent` children. While Swarm workers are active, `PreInvocation` injects only a convergence warning (no rollover command); once all workers are killed, the formal rollover command appears on the next turn.
2. **Not in Orchestrator Read-Only Plan Mode (`in_plan_mode`)**: If currently in a Plan turn, converge minimally and call `exit_plan_mode` to enter the execution turn before writing the handoff doc and rolling over.
3. **No Dangling `schedule` Timers**: Cancel any background `schedule` timers created by this session via `manage_task` so the handed-off session is not repeatedly woken up.
4. **Autonomous Execution (Never Stop Early or Prompt the User)**: T1/T2 rollovers are autonomous runtime decisions. **NEVER call `ask_question` to ask whether to roll over, and NEVER end your turn early because of a budget notice.**
5. **Revisited Sessions Block Accidental Branching**: Old sessions previously handed off and unlocked by an explicit user revisit (`revisited`) block inner rollover by default (`rc=2` / `revisited_session_branch_forbidden`); pass `--allow-branch` only if the user explicitly asks to fork a new branch.

## 3. Unanswered User Question & Latest-Turn Intent Continuity (Pillar 1)

Rollovers never silently bury a freshly sent user question, stop/correction directive, or unacted latest instruction:
- **Answer-First `PreInvocation` Notice**: When a T1/T2 reminder fires while an unanswered human question, stop/correction, or unacted directive is detected in the transcript (with guarded `stdin.lastUserInput` fallback for flush-lag safety), `PreInvocation` appends an **Answer-First / Question-Preservation** notice instructing you to answer quickly if feasible or preserve the exact user wording in Section 5 of the handoff doc.
- **Deterministic `[P0]` Hoisting**: During rollover (`agy_new_context.py`), `detect_pending_user_turn(...)` ignores rollover housekeeping turns (`agy_new_context.py`, `handoff_helper.py`, `task_ledger.py`, `gen<N>.md` edits, timer `manage_task(kill)`) and hoists `[P0 UNANSWERED USER MESSAGE — ADDRESS FIRST]` (or its `zh-CN` equivalent, strictly `<= 1,100` chars with 35%/65% head+tail overflow capping to preserve trailing questions after long logs) **at position 0 above `opening_prompt`** so the continuation session answers it FIRST before resuming prior tasks.

## 4. Externalized Task Ledger, DoD & Anti-Stall Guard (Pillars 2 & 3)

For multi-step or multi-generation autonomous tasks, store structured task state in SQLite (`task_ledgers` in `lineage.sqlite`, keyed by `root_lineage_id`, atomically mirrored to `<handoffs_dir>/<root_lineage_id>/task_ledger.json` under `.task_ledger.json.lock`) instead of relying solely on Markdown prose.

### 4.1 Task Ledger CLI (`scripts/task_ledger.py`)

Common flags on all subcommands: `--cid <cid>` (defaults to `ANTIGRAVITY_CONVERSATION_ID`), `--root-lineage-id <id>`, `--db <path>`, `--handoffs-dir <dir>`, `--lang en|zh-CN`. Exit codes: `0` = success, `2` = deterministic gate/CAS/validation rejection (JSON includes `reason`), `1` = unexpected I/O error.

```powershell
# 1. Initialize a Task Ledger for the current lineage
python -X utf8 "<PLUGIN_ROOT>\scripts\task_ledger.py" init `
  --goal "Ship V2.2 continuity upgrade" --mode autonomous `
  --item "T1:Implement core API" --item "T2:Verify test suites" `
  --criterion "All test suites pass on Windows and Ubuntu" `
  --idempotency-check "chk_sync:Verify shared core sync before copying" `
  --capture-breakpoint

# 2. Update item status, evidence, execution_mode, or idempotency checks (supports CAS --expected-revision)
python -X utf8 "<PLUGIN_ROOT>\scripts\task_ledger.py" update `
  --expected-revision 1 --set-status T1=done --evidence "T1=64/64 PASS" `
  --set-check-status chk_sync=verified_done --capture-breakpoint

# 3. Inspect current ledger (json or markdown)
python -X utf8 "<PLUGIN_ROOT>\scripts\task_ledger.py" show --format markdown

# 4. Read-only Step-0 workspace/git drift & idempotency check (never executes shell commands from JSON)
python -X utf8 "<PLUGIN_ROOT>\scripts\task_ledger.py" verify --root-lineage-id "<ROOT_LINEAGE_ID>"

# 5. Reset inner/outer stall counters manually if needed
python -X utf8 "<PLUGIN_ROOT>\scripts\task_ledger.py" reset-stall --also-clear-ctx-state
```

Key ledger invariants:
- **`execution_mode` Contract**: Valid values are `autonomous`, `awaiting_user`, `paused`, and `completed`. During rollover, `reconcile_execution_contract(...)` injects an `[AUTHORITATIVE EXECUTION CONTRACT · mode=<mode>]` banner directly above `opening_prompt` so custom handoff prose can never accidentally stall `autonomous` work or override `awaiting_user` / `paused`.
- **Completion Gate**: Setting `--mode completed` is rejected (`rc=2`, `reason="completion_gate_blocked"`) while any item remains `pending`, `in_progress`, or `blocked` unless `--force-complete` is explicitly passed.
- **Monotonic `revision` & Auto-Advance**: `revision` increments only when canonical substantive state changes (repeated no-ops and telemetry/breakpoint-only writes never bump `revision`), resets stall counters automatically, and auto-advances `current_item_id` when the active item finishes.

### 4.2 Bounded Loop-Safe `Stop` Hook Anti-Stall

When a session has an active `execution_mode == "autonomous"` Task Ledger with actionable (`pending` / `in_progress`) items and stops prematurely (`terminationReason == "NO_TOOL_CALL"`, `fullyIdle == True`, `error == ""`), the `Stop` hook enforces a **7-gate fail-open guard** before emitting `{"decision": "continue", "reason": "..."}`:
- **Survives `continuationActive=false` Quirk**: Because Antigravity CLI `1.5.25` was empirically observed keeping `continuationActive=false` on continued turns (`executionNum: 0 -> 1`), the hook enforces multi-layer loop caps: max **`2`** consecutive continues without `task_ledgers.revision` advancing (persisted atomically to `ctx_state.json` with `strict=True` — any write error aborts to `{}`), intra-turn hard ceiling `executionNum < 4`, and per-generation hard ceiling `<= 8`.
- **Mandatory Safety Vetoes** (always return `{}`): missing DB / no ledger / non-`autonomous` / all-blocked ledger; `USER_CANCELED` or `fullyIdle != true` (persisted to `ctx_state.json` when an autonomous ledger exists so the outer monitor also honors the veto); `ERROR` / `MAX_INVOCATIONS` / `TERMINAL_CUSTOM_HOOK`; `ctx >= tier2`; manual `/handoff`, `[handoff-req:]`, or handoff-only reply; terminal/quota error; `ask_question` tool call; Orchestrator `in_plan_mode`; active Swarm workers; child/subagent (`rootConversationId != cid`) or `monitor_role.flag`; `handed_off.lock`, `revisited`, non-leaf ancestor, or active `preparing` lease.
- **Switching Out Cleanly**: Whenever you intentionally pause for a user decision or stop autonomous work, update the ledger with `--mode awaiting_user` or `--mode paused` BEFORE ending your turn so neither inner `Stop` nor outer `sentinel.py` nudges you.

## 5. Breakpoint Idempotency & Step-0 Verification (Pillar 4)

- **Read-Only UTF-8/CJK-Safe Git Fingerprint**: At rollover, `agy_new_context.py` captures a strictly read-only workspace fingerprint via `_common.collect_breakpoint_fingerprint(...)` (`GIT_OPTIONAL_LOCKS=0`, `git -c core.quotePath=false status --porcelain=v1`, `cwd_basename` only, `<= 10` dirty paths + `dirty_count` + `dirty_truncated`, zero secrets/full user paths) and saves it to `task_ledgers` (`bump_revision=False`).
- **Shell-Portable Step-0 Pre-Mutation Verification**: Continuation prompts include `[Step-0 Pre-Mutation Verification]` pointing to `task_ledger.py verify --root-lineage-id "<root_lineage_id>"` (100% portable across PowerShell, cmd, and bash). Always run Step-0 inspection before editing files, committing, pushing, or re-running side-effecting commands after rollover.
- **Priority-Budgeted `RUNTIME_ANCHOR` (`<= 4,000` chars)**: Both `agy_new_context.py` and `handoff_helper.py build-prompt` render a bounded `RUNTIME_ANCHOR` prioritizing Envelope -> Task Ledger Snapshot -> Breakpoint & Idempotency -> Gen-0 Root Anchor -> Recent Substantive Directives, while skipping Gen-2+ `step 0` machine-generated prompts during re-extraction to prevent stale directive leakage.

## 6. Writing a Complete 6-Section Handoff Document

Write to the canonical path suggested by the hook: `<handoffs_dir>/<root_lineage_id>/gen<N>.md` (default `~/.gemini/antigravity/handoffs/<root_lineage_id>/gen<N>.md`). If written elsewhere, `agy_new_context.py` keeps the original file, archives a copy to the canonical path, and idempotently injects unified YAML frontmatter (`handoff_schema: "2.1"`, `lineage_id`, `from_cid`, `generation`, `search_cli_path`, `task_ledger_path` / `execution_mode` when a ledger exists, and the full `ancestors` list).

Cover all **6 sections** thoroughly (clear numbered headings `## 1.`–`## 6.` or semantic English/Chinese headings; err on the side of completeness for these 6 items):

1. **Issues / Challenges Encountered and Resolutions**
2. **Approaches / Options Considered, Tried, or Shelved (and Why)**
3. **User Requirements, Decisions, Preferences, Constraints, and Boundaries** (verbatim & exact)
4. **Current Progress: Covered, Decided, and Completed**
5. **Pending, Unresolved, Committed, or Expected Next Steps** (include any unanswered user question verbatim)
6. **Hard-to-Reconstruct Specific Details**: exact names, numbers, dates, wording, paths, links, and references

> **Relaxed Validation Tolerance**: Aim for all 6 sections; to avoid false rejections at high watermarks, `agy_new_context.py` accepts `>= 4/6` matched sections (reporting missing section numbers in JSON `warnings`) and rejects `< 4/6` (`rc=2`). Both English and Chinese section headings are supported regardless of runtime language.

To supply a custom opening prompt for the continuation session, either:
- Append standalone marker lines at the end of the handoff document:
  ```markdown
  <!-- HANDOFF_PROMPT_BEGIN -->
  <opening prompt for continuation session>
  <!-- HANDOFF_PROMPT_END -->
  ```
- Or pass an external text file via `--prompt-file`.

## 7. Executing Transactional Rollover (`agy_new_context.py`)

After saving the handoff document, execute via `run_command`:

```powershell
python -X utf8 "<PLUGIN_ROOT>\scripts\agy_new_context.py" --doc "<HANDOFF_MD_PATH>"
```

Common optional flags:
- `--lang en|zh-CN`: Override runtime language for continuation prompts, anchors, title suffix (`(Cont. N)` vs `(续N)`), and voice clauses (precedence: `--lang` > `AGY_CTX_LANG` > `thresholds.json["lang"]` > `"en"`).
- `--cwd "<workspace_dir>"`: Optional workspace directory override for capturing the read-only git breakpoint fingerprint (defaults to `os.getcwd()`).
- `--voice-mode daytime|silent`: Explicitly set daytime or overnight silent voice policy for the continuation session (pass `--voice-mode silent` when running standalone overnight).
- `--title "<custom title>"`: Override the auto-generated continuation title.
- `--prompt-file "<opening_prompt.txt>"`: Supply an external opening prompt file.
- `--model "<api_model_id>"` / `--ui-model "<UI model label>"`: Explicitly override the continuation model.
- `--force-manual`: Bypass the 220k floor when the user explicitly requests an immediate handoff.
- `--allow-branch`: Explicitly allow spawning a new branch from a `revisited` old session.
- `--no-pin-switch`: Skip bidirectional `UpdateConversation` pin rotation.

Upon commit, `agy_new_context.py` writes `handed_off.lock`, and `PostInvocation` immediately renders the clickable jump card `[<title>](conversation://<new_cid>)` and `terminate`s the old loop — no extra farewell reply is needed.

## 8. On-Demand Cross-Generation Lineage Search (`search_lineage.py` · V2.3)

When you need exact stack traces, command outputs, omitted code, archived handoff notes, Swarm/subagent outputs, or verbatim wording from earlier generations, query the lineage via `search_cli_path` in the handoff YAML frontmatter (`scripts/search_lineage.py`) — **never guess historical details**.

### 8.1 Multi-Generation Search (`search`)

Searches both ancestor `gen*.md` handoff documents and merged `transcript_full.jsonl` streams (falling back to `transcript.jsonl`; **never** touches non-line-aligned `chunks/*.jsonl`), ranked **`recent-first` by default**:

```powershell
# 1. Default recent-first search across ancestor gen*.md + transcripts (multi-word single-step/section AND)
python -X utf8 "<SEARCH_CLI_PATH>" search --doc "<HANDOFF_MD_PATH>" --query "KeyError lineage_db" --max-hits 20

# 2. Filter specific generations, paginate results, or search handoff docs only with exact contiguous matching
python -X utf8 "<SEARCH_CLI_PATH>" search --doc "<HANDOFF_MD_PATH>" --query "3-phase CAS lease lock" `
  --exact --scope docs --gen 1-3 --max-hits 10 --offset 0

# 3. Search ancestor Swarm workers (including completed killed workers) and invoke_subagent children
python -X utf8 "<SEARCH_CLI_PATH>" search --cid "$env:ANTIGRAVITY_CONVERSATION_ID" `
  --query "assertion failed" --include-children --worker "verifier"
```

| Flag | Default | Behavior |
| :--- | :---: | :--- |
| `--doc <path>` / `--cid <id>` | *(at least one required)* | Seed ancestor chain from handoff YAML frontmatter and/or `lineage.sqlite` |
| `--query <text>` | *(required)* | Multi-word single-step/section `AND` query by default (supports `< 3`-char CJK) |
| `--exact` | `false` | Literal contiguous substring match (mutually exclusive with `--regex`; combining both returns `rc=2`) |
| `--regex` | `false` | Treat `--query` as a regular expression (mutually exclusive with `--exact`) |
| `--case-sensitive` | `false` | Enable case-sensitive matching (case-insensitive by default) |
| `--oldest-first` | `false` (`recent-first`) | Rank oldest generation and step first instead of newest first |
| `--gen <spec>` | *(all)* | Filter target generations: single (`3`), range (`18-23`), or list (`1,3,5-7`); invalid spec exits `rc=2` |
| `--offset <N>` | `0` | Skip the first `N` sorted hits for pagination (`total_hits` reflects pre-slice count; `< 0` exits `rc=2`) |
| `--max-hits <N>` | `20` | Maximum hits returned per page (`truncated` is `true` when `offset + len(hits) < total_hits`) |
| `--scope <mode>` | `all` | `all` (`gen*.md` + transcripts), `docs` (`HANDOFF_DOC` sections only), or `transcripts` only |
| `--handoffs-dir <dir>` | `ANTIGRAVITY_HANDOFFS_DIR` | Override canonical handoff archive root (`~/.gemini/antigravity/handoffs` fallback) |
| `--types <csv>` | `USER_INPUT,PLANNER_RESPONSE,GENERIC` (+ `HANDOFF_DOC` when `--types` omitted & `scope != transcripts`) | Filter transcript step types; if explicitly set, `gen*.md` docs are searched only when `HANDOFF_DOC` is listed or `--scope docs` is used |
| `--include-children` | `false` | Also scan ancestor Swarm worker (`.system_generated/swarm/members.json`) and `invoke_subagent` child transcripts |
| `--worker <filter>` | *(none)* | Auto-enable `--include-children` and emit hits **only** from matching worker name (substring) or `<child_cid>` |
| `--include-reverted` | `false` | Retain UI `Revert` abandoned branches and dangling higher-step tails pruned by default |
| `--context-chars <N>` | `240` | Snippet window size in characters |
| `--db <path>` / `--brain-root <dir>` | *(standard paths)* | Optional overrides for `lineage.sqlite` and Antigravity `brain` root |

Key V2.3 `search` semantics:
- **Deterministic Ordering & Dedup**: Under default `recent-first`, results sort by `generation` descending; within each generation, `HANDOFF_DOC` section hits appear first (written at generation end), followed by main transcript hits in reverse stream order (newest step first), then child transcript hits in reverse stream order (`--oldest-first` sorts `generation` ascending with main -> child -> `HANDOFF_DOC` in forward order). Top-level `ancestors_scanned` always remains sorted ascending (`Gen 1 .. Gen N`). Candidate `gen*.md` paths are deduplicated via `path.resolve()` and recorded in `docs_scanned`.
- **Single-Step / Single-Section Multi-Word `AND`**: Space-separated queries (without `--exact` or `--regex`) match a transcript step iff **all** terms appear across that single step's combined fields (`content`, `error`, `PLANNER_RESPONSE.tool_calls` JSON, and `tool_name`), or match a `HANDOFF_DOC` section iff **all** terms appear within `section` heading + body. Terms split across different steps do not match.
- **UI `Revert` Abandoned-Branch Pruning**: By default, whenever a `USER_INPUT` entry appears with a non-negative `step_index <=` the highest active step seen so far, `search_lineage.py` prunes all prior active entries with `step_index >=` that reverted index (removing overwritten steps and dangling higher-step tails) while keeping mid-batch out-of-order `SYSTEM_MESSAGE` entries and 1:1 `tool_name` alignment intact.
- **Swarm & Subagent Child Hits**: Child discovery skips `role == "coordinator"` in `members.json` but **includes** completed `killed: true` workers. Child hits include `"is_child": true`, `"parent_cid"`, `"worker_name"`, and `"cid": "<child_cid>"` (also summarized in `children_scanned`), so `hit["cid"]` can be passed straight to `read --cid`.

### 8.2 Exact Step-Range Read (`read`)

Read an inclusive `[start, end]` `step_index` range for any main-chain `<TARGET_CID>` or child `<CHILD_CID>` returned by `search`:

```powershell
# Read clean active steps (UI Revert branches & dangling tails pruned automatically; internal thinking stripped)
python -X utf8 "<SEARCH_CLI_PATH>" read --cid "<CHILD_CID>" --start 12 --end 18 --max-chars 12000

# Inspect historical steps from an abandoned UI Revert branch when needed
python -X utf8 "<SEARCH_CLI_PATH>" read --cid "<TARGET_CID>" --start 0 --end 10 --include-reverted
```

- Applies the same UI `Revert` abandoned-branch and dangling-tail pruning by default (preserving mid-batch out-of-order `SYSTEM_MESSAGE` steps and `tool_name` alignment); pass `--include-reverted` to retain all raw stream entries in `[start, end]`.
- Strips internal `thinking` / `thoughts` / `reasoning` fields by default (pass `--include-thinking` only when needed).
- `--max-chars` accounts for `content`, `error`, and `tool_calls` JSON size; if `"truncated": true`, narrow the `[start, end]` range.

## 9. Key Boundaries & Maintenance Notes

### 9.1 Zero-Voice Inner Boundary & Voice Clause Priority
- Inner rollovers run entirely over the local `ConversationService` HTTP API without touching physical mouse/keyboard or requiring user action.
- **NEVER invoke `voice-call.ps1` before or after an inner rollover (daytime or overnight).**
- Continuation `<VOICE_CLAUSE>` precedence: **explicit `--voice-mode` / `AGY_CTX_VOICE_MODE` > explicit daytime/silent clause in prompt/doc > `lineage.sqlite` active clause > default daytime clause** (normalized into the active runtime language `en` or `zh-CN`).

### 9.2 Orchestrator Continuation Scope (Phase 0 Verification 4)
- `ConversationService/CreateConversation` accepts `gemini-pro-orchestrator`, `gemini-pro-orchestrator-neon`, and `gemini-pro-orchestrator-argon` and preserves the Orchestrator model ID across execution turns (no downgrade to `flash`).
- However, the API exposes no `mode` parameter, so **API-spawned sessions start outside UI Plan mode**. Both the continuation opening prompt and the old session's jump card remind the user to enable Plan mode in the UI if two-phase approval is needed.

### 9.3 Shared Core Sync Reminder
`config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` are mirrored in `session-handoff-monitor/`. Keep all copies SHA-256 identical whenever editing shared code.
