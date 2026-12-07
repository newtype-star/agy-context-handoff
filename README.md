# AGY Context Handoff (`agy-context-handoff` + `session-handoff-monitor`)

**English** | [简体中文](./README.zh-CN.md)

[![CI](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+ Stdlib Only](https://img.shields.io/badge/Python-3.10%2B%20Stdlib%20Only-green.svg)](#quick-install)

> Dual-layer context lifecycle management, transactional zero-focus-steal session rollover, and on-demand multi-generation transcript search for **Google Antigravity** — pure Python 3 standard library, zero external dependencies.

Keep long-running **Google Antigravity** coding and research sessions reliable across multiple context windows without breaking Prompt Cache or stealing mouse/keyboard focus: **an inner semantic-breakpoint plugin (`agy-context-handoff` C-Lite) + an outer zero-token sentinel (`session-handoff-monitor` V2.1) + a shared SQLite WAL 3-phase CAS lease lock + on-demand cross-generation transcript search**.

---

## Core Features

- **2-Event Fail-Open Inner Plugin (`agy-context-handoff`)**:
  - Registers only `PreInvocation` and `PostInvocation` (zero `PreToolUse`, zero `SessionStart` — avoiding Antigravity's `{}` fail-closed denial behavior);
  - Short-circuits subagents / Swarm workers (`rootConversationId != conversationId`), monitor sessions (`monitor_role.flag`), and small `< 200 KB` transcripts with minimal overhead;
  - Bounded discrete budget reminders (at most twice per generation: T1 soft recommendation, T2 mandatory wrap-up), cleanly separating active Swarm / Orchestrator read-only plan-turn (`in_plan_mode`) convergence alerts from formal rollover commands.
- **Zero-Focus-Steal Transactional Rollover (`agy_new_context.py`)**:
  - Invoked by the agent via `run_command` against the local `ConversationService` HTTP API to preserve model identity, rotate pins, and spawn the continuation session — no physical mouse/keyboard automation, works while the screen is locked;
  - Archives the 6-section handoff document (supporting both English and Chinese section headings), injects unified `handoff_schema: "2.1"` YAML metadata + full ancestor chain, and appends a capped (<= 4,000 chars) structured runtime anchor block preserving Gen-0 constraints and recent directives;
  - After commit, `PostInvocation` terminates the old loop cleanly and renders a clickable jump card `[Title](conversation://<new_cid>)` via `metadata.user_markdown` (never `errorMessage`). Human revisits to old sessions automatically mark the lock `revisited`, unlock read-only Q&A, and block accidental branching unless `--allow-branch` is passed.
- **3-Phase CAS Lease Lock & Zero-Token Outer Fallback (`session-handoff-monitor` V2.1)**:
  - Both layers share `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` (SQLite WAL + `BEGIN IMMEDIATE` CAS: `preparing (60s + PID)` -> `created` -> `committed`) to eliminate duplicate windows and crash re-spawns;
  - Polls every 30 s with zero token usage: detects inner commits via `SLOT_ADOPT` transitive catch-up, backs off while inner locks are active, and steps in automatically for Terminal Sandbox blocks, stalled sessions, transient HTTP 429 retries, or weekly hard-quota alerts.
- **On-Demand Cross-Generation Transcript Search (`search_lineage.py`)**:
  - Zero daemon processes: streams merged `transcript_full.jsonl` files across all ancestor generations (supports regex, short CJK queries, and exact `[start, end]` step-range reads with character budget caps; never touches non-line-aligned `chunks/*.jsonl`).
- **English-by-Default with Optional Simplified Chinese (`zh-CN`)**:
  - Defaults to English (`"en"`) out of the box; switch runtime prompts, hooks, anchors, and templates to Simplified Chinese via `thresholds.json`, `AGY_CTX_LANG`, or `--lang`.
- **Pure Python 3 Standard Library**: Zero `pip install` packages and zero external binaries.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Inner["Inner Layer · agy-context-handoff Plugin (Proactive Breakpoint Rollover)"]
        H1["PreInvocation Hook: Exemptions + T1/T2 Reminders + Revisit Routing"]
        CLI["agy_new_context.py: Pre-Flight Gates -> 6-Section Check -> CreateConversation -> Pin Swap"]
        H2["PostInvocation Hook: Detect handed_off.lock -> Terminate Old Loop + Render Jump Card"]
        H1 --> CLI --> H2
    end

    subgraph Shared["Shared State Bus (Stdlib SQLite WAL)"]
        DB["lineage.sqlite: Multi-Gen Lineage Ledger + 3-Phase CAS Lease Lock"]
        DOC["handoffs/root/genN.md: YAML 2.1 + Ancestors + Structured Gen-0 Anchors"]
        SRCH["search_lineage.py: On-Demand Streaming Search Across Ancestor transcript_full.jsonl"]
        DOC --> SRCH
    end

    subgraph Outer["Outer Layer · session-handoff-monitor V2.1 (Zero-Token Fallback)"]
        SENT["sentinel.py: 30s Poller · Lock Backoff · Fallback Trigger · Force-Inject"]
        ADOPT["SLOT_ADOPT: Transitive Catch-Up to Latest Leaf Generation"]
        HELP["handoff_helper.py: Fallback /handoff · 429/Quota Handling · Monitor Self-Handoff"]
        SENT --> ADOPT --> HELP
    end

    CLI <--> DB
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

For unattended overnight supervision, multi-session tracking, HTTP 429 recovery, and 450k/512k fallback:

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

### Cross-Generation Transcript Search & Exact Step Read

```bash
# Stream-search across all ancestor generations linked from a handoff doc
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "KeyError" --max-hits 20

# Read an exact inclusive [start, end] step range (strips internal thinking by default)
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<target_cid>" --start 12 --end 18 --max-chars 12000
```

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
├── agy-context-handoff/               # Inner C-Lite plugin (copy to ~/.gemini/config/plugins/)
│   ├── plugin.json                    # Official whitelist plugin manifest
│   ├── hooks.json                     # 2-event hook config (PreInvocation + PostInvocation only)
│   ├── README.md / README.zh-CN.md    # Plugin documentation (English default + zh-CN)
│   ├── hooks/hook_entry.py            # Fail-open budget notice, jump card & revisit router
│   ├── scripts/
│   │   ├── _common.py                 # Shared core (SHA-256 identical with outer skill)
│   │   ├── lineage_db.py              # SQLite WAL lineage ledger & 3-phase CAS lease lock
│   │   ├── agy_new_context.py         # Transactional inner rollover CLI
│   │   └── search_lineage.py          # Cross-generation transcript search & step-range reader
│   └── skills/context-handoff/SKILL.md
├── session-handoff-monitor/           # Outer V2.1 zero-token monitor skill (copy to ~/.gemini/config/skills/)
│   ├── SKILL.md
│   ├── config/models.json             # Extensible UI label <-> API model ID catalog
│   └── scripts/
│       ├── _common.py
│       ├── lineage_db.py
│       ├── sentinel.py                # Zero-token background polling sentinel
│       └── handoff_helper.py          # State, template rendering, anchors, adopt & spawn CLI
├── docs/
│   ├── phase0_verification_report.md        # Empirical Antigravity runtime boundary report (EN)
│   └── phase0_verification_report.zh-CN.md  # Empirical Antigravity runtime boundary report (zh-CN)
├── tests/
│   ├── test_phase1_suite.py           # Phase 1 isolated outer & shared-core test suite
│   └── test_phase2_suite.py           # Phase 2 isolated plugin, hook, search & hygiene test suite
└── .github/workflows/ci.yml           # Ubuntu + Windows GitHub Actions CI
```

---

## Known Platform Boundaries & Maintenance Notes

1. **Hook Cold-Start Overhead**: On Windows, `PreInvocation` + `PostInvocation` spawn two synchronous Python processes per model turn (~160–300 ms combined).
2. **Orchestrator Continuation Granularity**: API `CreateConversation` preserves `gemini-pro-orchestrator*` model IDs (no downgrade to `flash`), but exposes no `mode` parameter; newly spawned sessions start outside UI Plan mode. Toggle Plan mode manually in the UI if two-phase approval is required.
3. **Terminal Sandbox Graceful Degradation**: If Terminal Sandbox deterministically blocks local loopback HTTP, `agy_new_context.py` records `sandbox_blocked=true` and exits cleanly (`rc=0`) so the outer monitor takes over (never requests `BypassSandbox`).
4. **Shared Core Sync**: `config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` must remain 100% byte-identical between `agy-context-handoff/` and `session-handoff-monitor/` (enforced via SHA-256 checks in `test_phase2_suite.py`).

---

## Running Isolated Tests

All tests run inside `tempfile.TemporaryDirectory()` against an in-process Mock `ConversationService` without touching real conversations or `~/.gemini`:

```bash
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase1_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase2_suite.py
```

To also run optional read-only smoke checks against a local session transcript, set `AGY_SMOKE_TEST_CID=<conversation_id>`.

---

## License

[MIT](./LICENSE)
