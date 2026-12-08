# AGY Context Handoff (C-Lite · V2.2)

**English** | [简体中文](./README.zh-CN.md)

`agy-context-handoff` is a lightweight context-budget awareness, cross-generation Task Ledger, bounded anti-stall, and transactional session-rollover plugin (C-Lite inner layer) for **Google Antigravity**. It coordinates seamlessly with the outer 450k monitor (`session-handoff-monitor`) via a shared SQLite lineage/ledger store (`lineage.sqlite`) and 3-phase CAS lease lock.

## Core Capabilities & Design Principles

- **3-Event Fail-Open Hook (`PreInvocation` + `PostInvocation` + `Stop` Only)**:
  - Never registers `PreToolUse` (avoiding the `{}` fail-closed denial behavior proved in Phase 0 Verification 1), `PostToolUse`, or `SessionStart`;
  - Strictly fail-open at the top level: any exception, malformed stdin, or lock contention silently emits `{}`, zero stderr, and exit code `0`;
  - Short-circuits monitor sessions (`monitor_role.flag`), Swarm workers / `invoke_subagent` child sessions (`rootConversationId != conversationId`), and small transcripts `< 200 KB` with zero injection;
  - On non-ledger sessions, `Stop` short-circuits immediately with **zero SQLite DB auto-creation** and **zero `ctx_state.json` disk writes**.
- **Unanswered User Question & Latest-Turn Intent Continuity (Pillar 1)**:
  - When a T1/T2 notice fires while an unanswered human question, stop/correction directive, or unacted latest turn is detected (with flush-lag guarded `stdin.lastUserInput` fallback), `PreInvocation` appends an **Answer-First / Question-Preservation** clause;
  - During rollover (`agy_new_context.py`), `detect_pending_user_turn(...)` ignores rollover housekeeping turns and hoists `[P0 UNANSWERED USER MESSAGE — ADDRESS FIRST]` (`<= 1,100` chars with 35%/65% head+tail overflow capping) **at position 0 above `opening_prompt`** so the continuation session answers it first.
- **Externalized Machine-Readable Task Ledger & DoD (Pillar 2)**:
  - Stores structured `goal`, `execution_mode` (`autonomous | awaiting_user | paused | completed`), monotonic `revision` (optimistic CAS via `--expected-revision`, no-op protected), `items`, `acceptance_criteria`, `idempotency_checks`, `breakpoint`, and `stall_state` in `task_ledgers` (`lineage.sqlite`), mirrored atomically to `<handoffs_dir>/<root_lineage_id>/task_ledger.json` under `.task_ledger.json.lock`;
  - Managed via `scripts/task_ledger.py` (`init`, `update`, `show`, `verify`, `reset-stall`);
  - Enforces a **completion gate** (blocks `--mode completed` while non-skipped items remain unfinished unless `--force-complete` is passed) and **authoritative `execution_mode` contract reconciliation** (`[AUTHORITATIVE EXECUTION CONTRACT · mode=<mode>]`) overriding conflicting prose in custom handoff prompts.
- **Bounded Loop-Safe `Stop` Hook Anti-Stall (Pillar 3)**:
  - Keeps active `autonomous` ledgers with actionable items progressing through a 7-gate fail-open guard when the model stops early (`terminationReason == "NO_TOOL_CALL"`, `fullyIdle == True`, `error == ""`);
  - Designed around the empirically observed `continuationActive=false` quirk on Antigravity CLI `1.5.25` (Phase 3 Addendum): enforces multi-layer loop caps — max `2` continues without `task_ledgers.revision` advancing (persisted via `strict=True` atomic write to `ctx_state.json`, aborting to `{}` on write error), `executionNum < 4` intra-turn ceiling, and `<= 8` per-generation ceiling;
  - Vetoes `USER_CANCELED` and `fullyIdle != true` (recording telemetry to `ctx_state.json` so the outer sentinel also honors the veto), `ctx >= tier2`, manual `/handoff` / `[handoff-req:]`, terminal/quota errors, `ask_question`, Orchestrator `in_plan_mode`, active Swarm, child/monitor sessions, and active locks/revisited sessions.
- **Bounded Discrete Budget Notices (Default 512k Window: 350k T1 / 420k T2; Customizable via `thresholds.json`)**:
  - Injects at most twice per generation (T1 soft recommendation, T2 mandatory wrap-up) to preserve prompt cache;
  - Strictly separates active Swarm and Orchestrator read-only Plan-turn (`in_plan_mode`) convergence alerts from formal rollover commands;
  - Enforces autonomous rollover execution (never calls `ask_question` to ask whether to roll over) and strictly forbids invoking `voice-call.ps1` for local-API inner rollovers in both daytime and overnight modes.
- **Breakpoint Idempotency & Transactional Rollover (Pillar 4)**:
  - `scripts/agy_new_context.py` captures a strictly read-only UTF-8/CJK-safe git fingerprint (`GIT_OPTIONAL_LOCKS=0`, `-c core.quotePath=false`, `cwd_basename` only, `<= 10` dirty paths + `dirty_count`, zero secrets/full user paths; `--cwd` optional), injects shell-portable `[Step-0 Pre-Mutation Verification]` (`task_ledger.py verify --root-lineage-id "<root_lineage_id>"`), and renders a priority-budgeted `<= 4,000`-char `RUNTIME_ANCHOR` (skipping Gen-2+ `step 0` machine prompts during re-extraction);
  - Validates the 6-section handoff doc (English or Chinese headings; passes `>= 4/6` with `warnings`, rejects `< 4/6`), injects unified YAML (`handoff_schema: "2.1"` + `task_ledger_path` / `execution_mode` + `ancestors`), acquires the 3-phase CAS lock, calls `CreateConversation`, swaps pins, and writes `handed_off.lock`;
  - `PostInvocation` terminates the old loop cleanly and renders `[<title>](conversation://<new_cid>)` via `metadata.user_markdown` (never `errorMessage`); explicit human revisits mark `revisited`, unlock read-only Q&A, and require `--allow-branch` to fork.
- **Long-Horizon Cross-Generation Lineage Search (`scripts/search_lineage.py` · V2.3)**:
  - Searches both ancestor `gen*.md` handoff sections and `transcript_full.jsonl` streams (`--scope all|docs|transcripts`, deduplicated via `path.resolve()`; optional `--handoffs-dir`; never touches non-line-aligned `chunks/`), ranked **`recent-first` by default** (newest generation and step first) with `--oldest-first`, `--gen <spec>` filtering (e.g. `3`, `18-23`, `1,3`), and `--offset <N>` pagination;
  - Uses multi-word single-step / single-section **`AND` matching** by default for space-separated queries, plus `--exact` for contiguous literal substring matching (mutually exclusive with `--regex`);
  - Prunes **UI `Revert` abandoned branches and dangling higher-step tails** automatically in both `search` and `read` (preserving mid-batch out-of-order `SYSTEM_MESSAGE` entries and `tool_name` alignment), with `--include-reverted` to inspect reverted history;
  - Optionally scans ancestor **Swarm worker** transcripts (`.system_generated/swarm/members.json`, including completed `killed: true` workers) and **`invoke_subagent` child transcripts** via `--include-children` and `--worker <filter>`, returning `<child_cid>` values directly usable with `search_lineage.py read --cid <child_cid>`.

## Plugin Directory Layout

```text
agy-context-handoff/
├── plugin.json                        # Official whitelist plugin manifest
├── hooks.json                         # 3-event hook config (PreInvocation / PostInvocation / Stop)
├── README.md                          # English documentation (default; not auto-loaded by agents)
├── README.zh-CN.md                    # Simplified Chinese documentation
├── assets/
│   └── logo.svg                       # 128x128 high-contrast icon
├── config/
│   └── models.json                    # UI label <-> API model ID catalog (shared with outer skill)
├── hooks/
│   └── hook_entry.py                  # Fail-open 3-event hook entry (budget, jump card, revisit & Stop guard)
├── scripts/
│   ├── _common.py                     # Shared core: i18n, model inference, P0 detection, contract, git breakpoint & anchors
│   ├── lineage_db.py                  # SQLite WAL lineage, task_ledgers & 3-phase CAS lease lock
│   ├── agy_new_context.py             # Transactional inner rollover CLI
│   ├── task_ledger.py                 # Cross-generation Task Ledger & read-only Step-0 verify CLI
│   └── search_lineage.py              # V2.3 cross-generation doc/transcript/child search & Revert-clean reader CLI
└── skills/
    └── context-handoff/
        └── SKILL.md                   # On-demand inner rollover, Task Ledger & lineage search skill
```

## Installation & Activation

Copy the entire `agy-context-handoff/` directory to Antigravity's global plugins directory (**exclude any `__pycache__/*.pyc` files**):

- **Generic path**: `~/.gemini/config/plugins/agy-context-handoff/`
- **Windows example**: `C:\Users\<username>\.gemini\config\plugins\agy-context-handoff\`

Antigravity discovers the plugin automatically without restarting.

## One-Click Toggle & Lossless Rollback

- **Enable / Disable / Uninstall**: Open **[agy-context-handoff](customization://agy-context-handoff)** in Antigravity chat or the Customizations panel to toggle live without restarting.
- **Configuration Safety**: Never edit `~/.gemini/config/config.json` manually.
- **Lossless Rollback**: Disabling or removing this plugin leaves the outer `session-handoff-monitor`, archived handoff docs, `task_ledger.json` mirrors, and `lineage.sqlite` intact.

## Before You Install & Known Limitations

1. **Windows Synchronous Hook Cold Start**: `hooks.json` runs `cmd /c python -X utf8 hooks/hook_entry.py` synchronously on Windows. `PreInvocation` + `PostInvocation` spawn two Python processes per model turn (~160–300 ms combined); `Stop` fires only once when the execution loop terminates (zero per-tool-call overhead, and short-circuits immediately on non-ledger sessions).
2. **Global Scope (No Per-Workspace Opt-Out Yet)**: Once installed in `~/.gemini/config/plugins/`, the plugin applies globally to all top-level conversations. Runtime language defaults to English (`"en"`) and can be switched to Simplified Chinese (`"zh-CN"`) via `thresholds.json` or `AGY_CTX_LANG`. Toggle globally via `[agy-context-handoff](customization://agy-context-handoff)`.
3. **Model Compliance Observation**: Base Gemini / Claude / Orchestrator models are not specifically post-trained on this handoff protocol; observe breakpoint judgment and Task Ledger discipline on real 350k+ sessions during initial rollout.
4. **Plaintext Gen-0 Anchor & Ledger Storage**: Inner rollover persists the session chain's Gen-0 initial prompt (`root_anchor_text`), project ID, handoff path, and (when initialized) Task Ledger state in `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` plus `task_ledger.json`.
5. **Shared Core Multi-Copy Sync**: `config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` are mirrored in `session-handoff-monitor/`. Always synchronize both copies and verify identical SHA-256 hashes after any change.

## Cross-Generation Lineage Search (`search_lineage.py` V2.3)

```bash
# Default recent-first search across ancestor gen*.md docs + transcript_full.jsonl (multi-word single-step/section AND)
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "KeyError lineage_db" --gen 1-3 --max-hits 20 --offset 0

# Search ancestor Swarm workers / invoke_subagent child sessions and read the matched child transcript directly
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --cid "<target_cid>" --query "assertion failed" --include-children --worker "verifier"

python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<child_cid>" --start 12 --end 18 --max-chars 12000
```

| Subcommand | Flag | Default | Description |
| :--- | :--- | :---: | :--- |
| `search` | `--oldest-first` | `recent-first` | Rank oldest generation and step first (`ancestors_scanned` stays ascending by generation) |
| `search` | `--gen <spec>` | *(all)* | Filter target ancestor generations (`3`, `18-23`, or `1,3,5-7`) |
| `search` | `--offset <N>` | `0` | Pagination offset over sorted hits (use with `--max-hits <N>`) |
| `search` | `--scope <mode>` | `all` | `all` (`gen*.md` + transcripts), `docs` (`HANDOFF_DOC` sections only), or `transcripts` only |
| `search` | `--handoffs-dir <dir>` | `ANTIGRAVITY_HANDOFFS_DIR` | Override handoff archive directory for `gen*.md` discovery |
| `search` | `--exact` | `false` | Literal contiguous substring match (mutually exclusive with `--regex`; default does multi-word `AND` within one step or section) |
| `search` | `--include-children` | `false` | Scan ancestor Swarm worker (`members.json`, including `killed: true`) and `invoke_subagent` transcripts |
| `search` | `--worker <filter>` | *(none)* | Auto-enable `--include-children` and emit hits only from matching worker name or `<child_cid>` |
| `search` / `read` | `--include-reverted` | `false` | Include UI `Revert` abandoned branches and dangling higher-step tails pruned by default |

## Threshold & Language Configuration (`thresholds.json` & Env Overrides)

Out of the box, the plugin defaults to **English (`"en"`)** and a standard **512k context window** (`350k / 420k` inner, `450k / 512k` outer). To customize language or large-window thresholds (for example, `786k` with native auto-compaction disabled) **without modifying plugin source**, write `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json`:

```json
{
  "lang": "zh-CN",
  "effective_limit": 786000,
  "tier1": 450000,
  "tier2": 512000,
  "min_floor": 220000,
  "min_bytes": 200000,
  "outer_threshold": 560000,
  "outer_force_inject_threshold": 640000
}
```

Precedence: CLI flags (`--lang`) > `AGY_CTX_*` env vars > `thresholds.json` > built-in defaults (`"en"` / 512k).

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `AGY_CTX_LANG` | `en` | Runtime language (`en` or `zh-CN`; aliases `zh`, `zh-cn`, `zh_cn`, `zh-hans`, `cn` normalize to `zh-CN`) |
| `AGY_CTX_EFFECTIVE_LIMIT` | `512000` | Effective context window (tokens); when lower than baseline, T1/T2 auto-scale via `0.68` / `0.82` |
| `AGY_CTX_TIER1` | `350000` | T1 soft recommendation threshold (tokens) |
| `AGY_CTX_TIER2` | `420000` | T2 mandatory wrap-up threshold (tokens) |
| `AGY_CTX_OUTER_THRESHOLD` | `450000` | Outer sentinel fallback trigger threshold (tokens) |
| `AGY_CTX_OUTER_FORCE_THRESHOLD` | `512000` | Outer sentinel hard force-inject threshold (tokens) |
| `AGY_CTX_MIN_BYTES` | `200000` | `PreInvocation` transcript size short-circuit floor (bytes) |
| `AGY_CTX_MIN_FLOOR` | `220000` | Minimum token floor for `agy_new_context.py` (bypass with `--force-manual`) |
| `AGY_CTX_VOICE_MODE` | *(empty)* | Optional `daytime` / `silent` override for standalone continuation voice clause |
| `ANTIGRAVITY_THRESHOLDS_FILE` | `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` | Optional custom config file path (defaults beside `ANTIGRAVITY_LINEAGE_DB`) |
| `ANTIGRAVITY_LINEAGE_DB` | `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` | Shared SQLite lineage, Task Ledger & CAS lock path (intentionally ignores `PLUGIN_DATA`) |
| `ANTIGRAVITY_HANDOFFS_DIR` | `~/.gemini/antigravity/handoffs` | Canonical handoff & `task_ledger.json` archive root (`<root_lineage_id>/gen<N>.md`) |
| `ANTIGRAVITY_BRAIN_ROOT` | `~/.gemini/antigravity/brain` | Antigravity transcript and `scratch/` root directory |

## Known Platform Boundaries (Phase 0 & Phase 3 Empirical Findings)

1. **Hook Environment Isolation**: Hook subprocesses do not inherit `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`; therefore rollover must run via the agent invoking `scripts/agy_new_context.py` in `run_command`.
2. **Terminal Sandbox Fallback**: When Terminal Sandbox deterministically rejects loopback HTTP (HTTP 403 / `ConnectionRefused` / missing LS env), `agy_new_context.py` persists `sandbox_blocked=true` and exits with `rc=0` so the outer monitor takes over (never requests `BypassSandbox`). Transient single timeouts never lock `sandbox_blocked`.
3. **Orchestrator Continuation Scope**: `CreateConversation` preserves `gemini-pro-orchestrator*` model IDs faithfully, but has no `mode` parameter; newly spawned sessions start outside UI Plan mode. Both the opening prompt and the old session's `PostInvocation` jump card remind the user to enable Plan mode in the UI if needed.
4. **`Stop` Hook `continuationActive` Quirk**: Empirical probes on `agy.exe 1.5.25` confirmed `Stop` is fail-open on both `{}` and 0-byte stdout, `executionNum` is 0-indexed, and `continuationActive` stayed `false` even on the 2nd `Stop` (`executionNum=1`) after `{"decision":"continue"}`. `hook_entry.py` therefore enforces durable `ctx_state.json` + `executionNum` + per-generation caps instead of trusting `continuationActive` alone (details in `docs/phase0_verification_report.md` §7).

## Zero External Dependencies

All plugin scripts (`hook_entry.py`, `_common.py`, `lineage_db.py`, `agy_new_context.py`, `task_ledger.py`, `search_lineage.py`) use **pure Python 3 standard library** modules only (`sqlite3`, `urllib`, `json`, `pathlib`, `re`, etc.):
- Zero third-party Python packages (`pip install` not needed);
- Zero external binary or remote network dependencies (read-only `git` fingerprint degrades gracefully when `git` is absent);
- Local-only text and SVG assets with zero remote URLs.
