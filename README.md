# AGY Context Handoff (`agy-context-handoff` + `session-handoff-monitor`)

**English** | [简体中文](./README.zh-CN.md)

[![CI](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+ Stdlib Only](https://img.shields.io/badge/Python-3.10%2B%20Stdlib%20Only-green.svg)](#quick-install)

> Dual-layer context lifecycle management, cross-generation Task Ledgers, bounded anti-stall supervision, breakpoint idempotency, transactional zero-focus-steal session rollover, and on-demand multi-generation handoff & transcript search for **Google Antigravity** — pure Python 3 standard library, zero external dependencies.

Keep long-running **Google Antigravity** coding and research sessions reliable across multiple context windows without breaking Prompt Cache, losing unanswered user turns, stalling mid-task, repeating side effects, or stealing mouse/keyboard focus: **an inner 3-event fail-open plugin (`agy-context-handoff` C-Lite V2.2) + an outer zero-token sentinel (`session-handoff-monitor` V2.2) + a shared SQLite WAL lineage, Task Ledger & 3-phase CAS lease store + on-demand cross-generation handoff, transcript & child-session search (`search_lineage.py` V2.3)**.

---

## Core Features

- **3-Event Fail-Open Inner Plugin (`agy-context-handoff` V2.2)**:
  - Registers only `PreInvocation`, `PostInvocation`, and `Stop` (zero `PreToolUse`, zero `PostToolUse`, zero `SessionStart` — avoiding Antigravity's `PreToolUse` `{}` fail-closed denial behavior);
  - Short-circuits subagents / Swarm workers (`rootConversationId != conversationId`), monitor sessions (`monitor_role.flag`), and small `< 200 KB` transcripts with minimal overhead; on non-ledger sessions, `Stop` exits immediately with **zero DB auto-creation** and **zero `ctx_state.json` writes**;
  - Bounded discrete budget reminders (at most twice per generation: T1 soft recommendation, T2 mandatory wrap-up), cleanly separating active Swarm / Orchestrator read-only plan-turn (`in_plan_mode`) convergence alerts from formal rollover commands.
- **Unanswered User Question & Latest-Turn Intent Continuity (V2.2 Pillar 1)**:
  - When T1/T2 fires while a human question, stop/correction directive, or unacted latest turn has not been answered, `PreInvocation` injects an **Answer-First / Question-Preservation** notice;
  - During rollover (both `agy_new_context.py` and `handoff_helper.py build-prompt`), `detect_pending_user_turn(...)` ignores rollover housekeeping turns and hoists `[P0 UNANSWERED USER MESSAGE — ADDRESS FIRST]` (`<= 1,100` chars with 35%/65% head+tail overflow capping) **above `opening_prompt`** so the continuation session addresses it first.
- **Externalized Machine-Readable Task Ledger & DoD (V2.2 Pillar 2)**:
  - Persists structured `goal`, `execution_mode` (`autonomous | awaiting_user | paused | completed`), monotonic `revision` (optimistic CAS via `--expected-revision`, no-op protected), `items`, `acceptance_criteria`, `idempotency_checks`, `breakpoint`, and `stall_state` in `task_ledgers` inside `lineage.sqlite`, mirrored atomically to `<handoffs_dir>/<root_lineage_id>/task_ledger.json` via `.task_ledger.json.lock`;
  - Managed uniformly by inner `scripts/task_ledger.py` and outer `handoff_helper.py ledger` (`init`, `update`, `show`, `verify`, `reset-stall`);
  - Enforces a **completion gate** (rejects `--mode completed` while non-skipped items remain unfinished unless `--force-complete` is passed) and **authoritative `execution_mode` contract reconciliation** so custom handoff prose cannot accidentally stall `autonomous` work or override `awaiting_user` / `paused`.
- **Dual-Layer Bounded Anti-Stall Supervision (V2.2 Pillar 3)**:
  - **Inner `Stop` Hook**: 7-gate fail-open guard resumes premature stops on active `autonomous` ledgers while enforcing multi-layer loop caps that survive the empirically discovered `continuationActive=false` quirk (`<= 2` continues without `revision` advancing with `strict=True` atomic `ctx_state.json` writes, `executionNum < 4` intra-turn ceiling, `<= 8` per generation);
  - **Outer `sentinel.py` `TASK_STALLED_IDLE`**: emits bounded stall recovery events (`90s -> 180s -> 300s` backoff, max 3 attempts, auto-resetting on `ledger.revision` progress or new human `USER_INPUT`, never on `[stall-nudge:...]`) paired with `handoff_helper.py prepare-stall-nudge`;
  - Both layers enforce strict safety vetoes for `USER_CANCELED`, pending background `run_command`/`schedule` waits (`fullyIdle != true` / `has_pending_background_task`), manual `/handoff`, `ask_question`, Orchestrator `in_plan_mode`, active Swarm/subagents, terminal/quota errors, and active handoff locks.
- **Breakpoint Idempotency & Step-0 Pre-Mutation Verification (V2.2 Pillar 4)**:
  - Captures a strictly read-only, UTF-8/CJK-safe git workspace fingerprint (`GIT_OPTIONAL_LOCKS=0`, `-c core.quotePath=false`, `cwd_basename` only, `<= 10` dirty paths + `dirty_count`, zero secrets/full user paths) across rollovers (cross-project CWD-safe in `build-prompt`), injects a shell-portable `[Step-0 Pre-Mutation Verification]` command (`task_ledger.py verify --root-lineage-id "<root_lineage_id>"`), and renders a priority-budgeted `<= 4,000`-char `RUNTIME_ANCHOR` with zero Gen-2->Gen-3 directive leakage.
- **Zero-Focus-Steal Transactional Rollover & 3-Phase CAS Lease Lock**:
  - `agy_new_context.py` uses the local `ConversationService` HTTP API via `run_command` to preserve model identity, rotate pins, archive 6-section handoff docs (`handoff_schema: "2.1"` + ancestors), and spawn continuations while the screen is locked; `PostInvocation` terminates the old loop and renders `[Title](conversation://<new_cid>)` via `metadata.user_markdown` (never `errorMessage`);
  - Shared `lineage.sqlite` (`preparing (60s + PID)` -> `created` -> `committed`) coordinates inner and outer layers via `SLOT_ADOPT` transitive catch-up, lock backoff, 429 retry vs. weekly hard-quota separation, and revisit/branch protection.
- **On-Demand Cross-Generation Handoff & Transcript Search (`search_lineage.py` V2.3)**:
  - Zero daemon processes: searches both ancestor `gen*.md` handoff sections and merged `transcript_full.jsonl` streams (`--scope all|docs|transcripts`, deduplicated by resolved path; never touches non-line-aligned `chunks/*.jsonl`), ranked **`recent-first` by default** (newest generation and step first) with `--oldest-first`, `--gen <spec>` filtering (e.g. `3`, `18-23`, `1,3`), and `--offset <N>` pagination;
  - Defaults to multi-word single-step / single-section **`AND` matching** for space-separated queries, plus `--exact` for contiguous literal substring matching (mutually exclusive with `--regex`) and short `< 3`-char CJK support;
  - Automatically prunes **UI `Revert` abandoned branches and dangling higher-step tails** in both `search` and `read` (preserving mid-batch out-of-order `SYSTEM_MESSAGE` entries and `tool_name` alignment, with `--include-reverted` to inspect reverted history);
  - Searches ancestor **Swarm worker** transcripts (`.system_generated/swarm/members.json`, including completed `killed: true` workers) and **`invoke_subagent` child transcripts** on demand via `--include-children` and `--worker <filter>`, returning `cid` values directly usable with `search_lineage.py read --cid <child_cid>`.
- **English-by-Default with Optional Simplified Chinese (`zh-CN`)**:
  - Defaults to English (`"en"`) out of the box; switch runtime prompts, hooks, anchors, and templates to Simplified Chinese via `thresholds.json`, `AGY_CTX_LANG`, or `--lang`.
- **Pure Python 3 Standard Library**: Zero `pip install` packages and zero external binaries.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Inner["Inner Layer · agy-context-handoff Plugin V2.2"]
        H1["PreInvocation Hook: Exemptions + T1/T2 + Answer-First + Revisit Routing"]
        CLI["agy_new_context.py & task_ledger.py: Gates -> P0/Contract/Breakpoint -> CreateConversation"]
        H2["PostInvocation Hook: handed_off.lock -> Terminate Loop + Jump Card"]
        H3["Stop Hook: 7-Gate Bounded Anti-Stall + USER_CANCELED / Background Veto"]
        H1 --> CLI --> H2
        H2 --> H3
    end

    subgraph Shared["Shared State Bus (Stdlib SQLite WAL)"]
        DB["lineage.sqlite: lineage + handoff_locks CAS + task_ledgers"]
        DOC["handoffs/root/: genN.md + task_ledger.json + <=4000-char RUNTIME_ANCHOR"]
        SRCH["search_lineage.py V2.3: Recent-First Search Across genN.md, transcript_full.jsonl & Child Sessions"]
        DOC --> SRCH
    end

    subgraph Outer["Outer Layer · session-handoff-monitor V2.2 (Zero-Token)"]
        SENT["sentinel.py: 30s Poller · Lock Backoff · 450k/512k Fallback · TASK_STALLED_IDLE"]
        ADOPT["SLOT_ADOPT: Transitive Catch-Up to Latest Leaf Generation"]
        HELP["handoff_helper.py: prepare-handoff · prepare-stall-nudge · ledger · build-prompt · spawn"]
        SENT --> ADOPT --> HELP
    end

    CLI <--> DB
    H3 <--> DB
    CLI --> DOC
    DB <--> SENT
    DB --> ADOPT
    DOC <--> HELP
```

---

## Default Context Thresholds (512K Standard Window)

Context watermark is measured as `input_tokens + cache_read_tokens` from the latest `PLANNER_RESPONSE`. Defaults target standard **512K** Antigravity windows (calibrated against 1,406 real sessions and 40,378 turns):

| Stage / Gate | 512K Default | Env Var / Config Key | Purpose |
| :--- | :---: | :--- | :--- |
| **Hook Size Short-Circuit** | **`200 KB`** | `AGY_CTX_MIN_BYTES` / `min_bytes` | Skip `PreInvocation` immediately for small transcripts |
| **Min Rollover Floor** | **`220k`** | `AGY_CTX_MIN_FLOOR` / `min_floor` | Prevent premature rollovers from burning prompt cache (`--force-manual` overrides) |
| **Inner T1 Soft Notice** | **`350k`** (68%) | `AGY_CTX_TIER1` / `tier1` | Suggest rolling over only after completing a phase when substantial work remains |
| **Inner T2 Mandatory Wrap-Up** | **`420k`** (82%) | `AGY_CTX_TIER2` / `tier2` | Wrap up current atomic step and roll over immediately (30k buffer before outer) |
| **Outer Fallback Trigger** | **`450k`** (88%) | `AGY_CTX_OUTER_THRESHOLD` / `outer_threshold` | Outer sentinel triggers `/handoff` if inner did not roll over; monitor self-handoff point |
| **Outer Hard Force-Inject** | **`512k`** (100%) | `AGY_CTX_OUTER_FORCE_THRESHOLD` / `outer_force_inject_threshold` | Retryable force-inject (up to 3 attempts) if queued handoff is unconsumed |
| **Small-Window Auto-Scale** | `0.68 / 0.82` | `AGY_CTX_EFFECTIVE_LIMIT` / `effective_limit` | Automatically scales T1/T2 down proportionally for smaller models (e.g. 200k) |

---

## Language & Large-Window Configuration (`thresholds.json`)

Both runtime language and context thresholds can be customized **without editing any source files** via `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json`.

### Language Resolution Priority

1. Explicit CLI flag: `--lang en` or `--lang zh-CN` (aliases `zh`, `zh-cn`, `zh_cn`, `zh-hans`, `cn` all normalize to `zh-CN`)
2. Environment variable: `AGY_CTX_LANG=zh-CN` (or `en`)
3. Config file: `"lang": "zh-CN"` in `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json`
4. Built-in default: `"en"`

### Example: Simplified Chinese + 786K Window (e.g. Native Auto-Compaction Disabled)

Threshold resolution priority is `AGY_CTX_*` env vars > `thresholds.json` > built-in 512K defaults:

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

If you only want Simplified Chinese with the default 512K thresholds, write `{"lang": "zh-CN"}` to `thresholds.json`.

---

## Quick Install

Requirement: **Python 3.10+** (standard library only; no `pip install` required).

### 1. Install the Inner Plugin `agy-context-handoff` (Recommended)

Copy `agy-context-handoff/` to Antigravity's global plugins directory (excluding `__pycache__`):

**Windows (PowerShell):**
```powershell
Copy-Item -Recurse -Force ".\agy-context-handoff" "$env:USERPROFILE\.gemini\config\plugins\agy-context-handoff"
```

**macOS / Linux:**
```bash
mkdir -p ~/.gemini/config/plugins
cp -R ./agy-context-handoff ~/.gemini/config/plugins/agy-context-handoff
```

No restart is required. Toggle the plugin live via `customization://agy-context-handoff` in Antigravity (**never edit `~/.gemini/config/config.json` manually**).

### 2. Install the Outer Zero-Token Monitor Skill `session-handoff-monitor` (Optional Fallback)

For unattended overnight supervision, multi-session tracking, `TASK_STALLED_IDLE` recovery, HTTP 429 recovery, and 450k/512k fallback:

**Windows (PowerShell):**
```powershell
Copy-Item -Recurse -Force ".\session-handoff-monitor" "$env:USERPROFILE\.gemini\config\skills\session-handoff-monitor"
```

**macOS / Linux:**
```bash
mkdir -p ~/.gemini/config/skills
cp -R ./session-handoff-monitor ~/.gemini/config/skills/session-handoff-monitor
```

---

## Common CLI Examples

### Cross-Generation Task Ledger & Read-Only Step-0 Verification

```bash
# Initialize a Task Ledger for the current conversation lineage
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py init \
  --goal "Complete migration" --mode autonomous \
  --item "T1:Implement core" --item "T2:Run tests" --capture-breakpoint

# Update item progress with optimistic CAS revision check
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py update \
  --expected-revision 1 --set-status T1=done --evidence "T1=all tests passed"

# Run read-only Step-0 workspace/git drift & idempotency verification after rollover
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py verify \
  --root-lineage-id "<root_lineage_id>"

# Manage the exact same ledger from the outer monitor CLI by slot
python -X utf8 ~/.gemini/config/skills/session-handoff-monitor/scripts/handoff_helper.py ledger show \
  --state "<monitor-state.json>" --slot "<slot_name>" --format markdown
```

### Cross-Generation Handoff & Transcript Search (`search_lineage.py` V2.3)

```bash
# Default recent-first search across ancestor gen*.md docs + transcript_full.jsonl (multi-word AND per step/section)
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "KeyError lineage_db" --max-hits 20

# Filter specific generations, paginate results, or search handoff docs only with exact contiguous matching
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "3-phase CAS lease lock" --exact --scope docs --gen 1-3 --max-hits 10 --offset 0

# Search ancestor Swarm workers (including completed killed workers) and invoke_subagent children on demand
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --cid "<target_cid>" --query "assertion failed" --include-children --worker "verifier"

# Read an exact inclusive [start, end] step range from a main or child CID (Revert-pruned & thinking-stripped by default)
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<child_cid>" --start 12 --end 18 --max-chars 12000
```

| Subcommand | Flag | Default | Purpose |
| :--- | :--- | :---: | :--- |
| `search` | `--oldest-first` | `recent-first` | Sort oldest generation and step first instead of newest first |
| `search` | `--gen <spec>` | *(all)* | Filter ancestor generations (single `3`, range `18-23`, or list `1,3,5-7`) |
| `search` | `--offset <N>` | `0` | Skip the first `N` sorted hits for pagination (with `--max-hits`) |
| `search` | `--scope <mode>` | `all` | Search `all` (`gen*.md` + transcripts), `docs` only, or `transcripts` only |
| `search` | `--handoffs-dir <dir>` | `ANTIGRAVITY_HANDOFFS_DIR` | Override canonical handoff markdown archive root |
| `search` | `--exact` | `false` | Match literal contiguous substring (mutually exclusive with `--regex`; default splits multi-word queries into single-step / single-section `AND` terms) |
| `search` | `--include-children` | `false` | Also scan ancestor Swarm worker and `invoke_subagent` child transcripts |
| `search` | `--worker <filter>` | *(none)* | Auto-enable child search and return hits only from matching worker name or `<child_cid>` |
| `search` / `read` | `--include-reverted` | `false` | Retain UI `Revert` abandoned branches and dangling higher-step tails instead of pruning them |

### Manual Transactional Rollover

```bash
# Pass --force-manual to bypass the 220k floor; pass --lang zh-CN for Simplified Chinese output
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/agy_new_context.py \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" --force-manual
```

---

## Repository Layout

```text
.
├── README.md                          # English overview (default)
├── README.zh-CN.md                    # Simplified Chinese overview
├── agy-context-handoff/               # Inner C-Lite V2.2 plugin (copy to ~/.gemini/config/plugins/)
│   ├── plugin.json                    # Official whitelist plugin manifest
│   ├── hooks.json                     # 3-event hook config (PreInvocation + PostInvocation + Stop only)
│   ├── README.md / README.zh-CN.md    # Plugin documentation (English default + zh-CN)
│   ├── hooks/hook_entry.py            # Fail-open budget notice, Answer-First, jump card, revisit & Stop guard
│   ├── scripts/
│   │   ├── _common.py                 # Shared core (SHA-256 identical with outer skill)
│   │   ├── lineage_db.py              # SQLite WAL lineage, task_ledgers & 3-phase CAS lease lock
│   │   ├── agy_new_context.py         # Transactional inner rollover CLI
│   │   ├── task_ledger.py             # Cross-generation Task Ledger & read-only Step-0 verify CLI
│   │   └── search_lineage.py          # V2.3 cross-generation doc/transcript/child search & Revert-clean reader
│   └── skills/context-handoff/SKILL.md
├── session-handoff-monitor/           # Outer V2.2 zero-token monitor skill (copy to ~/.gemini/config/skills/)
│   ├── SKILL.md
│   ├── config/models.json             # Extensible UI label <-> API model ID catalog
│   └── scripts/
│       ├── _common.py
│       ├── lineage_db.py
│       ├── sentinel.py                # Zero-token background polling sentinel + TASK_STALLED_IDLE
│       └── handoff_helper.py          # State, templates, stall-nudge, ledger, anchors, adopt & spawn CLI
├── docs/
│   ├── phase0_verification_report.md        # Phase 0 + Phase 3 empirical boundary report (EN)
│   └── phase0_verification_report.zh-CN.md  # Phase 0 + Phase 3 empirical boundary report (zh-CN)
├── tests/
│   ├── test_phase1_suite.py           # Phase 1 isolated outer & shared-core test suite
│   ├── test_phase2_suite.py           # Phase 2 isolated plugin, hook, search & hygiene test suite
│   └── test_phase3_suite.py           # Phase 3 isolated intent, ledger, anti-stall & breakpoint suite
└── .github/workflows/ci.yml           # Ubuntu + Windows GitHub Actions CI (Phases 1, 2 & 3)
```

---

## Known Platform Boundaries & Maintenance Notes

1. **Hook Cold-Start Overhead**: On Windows, `PreInvocation` + `PostInvocation` spawn two synchronous Python processes per model turn (~160–300 ms combined); `Stop` fires only once when the execution loop ends (zero per-tool-call overhead and immediate short-circuit on non-ledger sessions).
2. **`Stop` Hook `continuationActive=false` Quirk**: Empirical probes on `agy.exe 1.5.25` confirmed `Stop` is fail-open on both `{}` and 0-byte stdout, `executionNum` is 0-indexed, and `continuationActive` stayed `false` on the 2nd `Stop` after `{"decision":"continue"}`. `hook_entry.py` enforces durable `ctx_state.json` + `executionNum` + per-generation caps instead of trusting `continuationActive` alone (see [docs/phase0_verification_report.md](./docs/phase0_verification_report.md) §7).
3. **Orchestrator Continuation Granularity**: API `CreateConversation` preserves `gemini-pro-orchestrator*` model IDs (no downgrade to `flash`), but exposes no `mode` parameter; newly spawned sessions start outside UI Plan mode. Toggle Plan mode manually in the UI if two-phase approval is required.
4. **Terminal Sandbox Graceful Degradation**: If Terminal Sandbox deterministically blocks local loopback HTTP, `agy_new_context.py` records `sandbox_blocked=true` and exits cleanly (`rc=0`) so the outer monitor takes over (never requests `BypassSandbox`).
5. **Shared Core Sync**: `config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` must remain 100% byte-identical between `agy-context-handoff/` and `session-handoff-monitor/` (enforced via SHA-256 checks in `test_phase2_suite.py`).

---

## Running Isolated Tests

All tests run inside `tempfile.TemporaryDirectory()` against an in-process Mock `ConversationService` without touching real conversations or `~/.gemini`:

```bash
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase1_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase2_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase3_suite.py
```

To also run optional read-only smoke checks against a local session transcript, set `AGY_SMOKE_TEST_CID=<conversation_id>`.

---

## License

[MIT](./LICENSE)
