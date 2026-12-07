# AGY Context Handoff (C-Lite)

**English** | [简体中文](./README.zh-CN.md)

`agy-context-handoff` is a lightweight context-budget awareness and transactional session-rollover plugin (C-Lite inner layer) for **Google Antigravity**. It coordinates seamlessly with the outer 450k monitor (`session-handoff-monitor`) via a shared SQLite lineage ledger and 3-phase CAS lease lock.

## Core Capabilities & Design Principles

- **2-Event Fail-Open Hook (`PreInvocation` + `PostInvocation` Only)**:
  - Never registers `PreToolUse` (avoiding the `{}` fail-closed denial behavior proved in Phase 0 Verification 1) or `SessionStart`;
  - Strictly fail-open at the top level: any exception, malformed stdin, or lock contention silently emits `{}`, zero stderr, and exit code `0`;
  - Short-circuits monitor sessions (`monitor_role.flag`), Swarm workers / `invoke_subagent` child sessions (`rootConversationId != conversationId`), and small transcripts `< 200 KB` with zero injection.
- **Bounded Discrete Budget Notices (Default 512k Window: 350k T1 / 420k T2; Customizable via `thresholds.json`)**:
  - Injects at most twice per generation (T1 soft recommendation, T2 mandatory wrap-up) to preserve prompt cache;
  - Strictly separates active Swarm and Orchestrator read-only Plan-turn (`in_plan_mode`) convergence alerts from formal rollover commands: while blocked, only convergence instructions are injected; once workers are killed or `exit_plan_mode` completes, the formal rollover command fires on the next turn;
  - Enforces autonomous execution (never calls `ask_question` to ask whether to roll over, never ends the turn early), and strictly forbids invoking `voice-call.ps1` for local-API inner rollovers in both daytime and overnight modes.
- **Zero-Focus-Steal Transactional Rollover & Cross-Generation Transcript Search**:
  - At semantic breakpoints, the agent runs `scripts/agy_new_context.py` via `run_command` to validate the 6-section handoff doc (accepts both English and Chinese section headings; passes at `>= 4/6` with missing-section `warnings`, rejects `< 4/6`), archive to the canonical path, inject unified YAML metadata (`handoff_schema: "2.1"`) and ancestors, acquire the 3-phase CAS lock, call `CreateConversation`, swap pins, and write `handed_off.lock`;
  - On commit, `PostInvocation` immediately `terminate`s the old loop and renders a clickable jump card `[<title>](conversation://<new_cid>)` via `metadata.user_markdown` (plus an Orchestrator non-Plan-mode note when applicable; never uses `errorMessage`);
  - Future background/timer wakeups on handed-off sessions are silently intercepted by `PreInvocation`; explicit human revisits automatically mark the lock `revisited`, delete the disk lock, permit read-only Q&A, and require `--allow-branch` before spawning a forked continuation;
  - Continuation sessions can search ancestor `transcript_full.jsonl` files and read exact step ranges via `scripts/search_lineage.py` (supports regex, short CJK queries, and `tool_calls` character budgets without touching non-line-aligned `chunks/`).

## Plugin Directory Layout

```text
agy-context-handoff/
├── plugin.json                        # Official whitelist plugin manifest
├── hooks.json                         # 2-event hook config (PreInvocation / PostInvocation)
├── README.md                          # English documentation (default; not auto-loaded by agents)
├── README.zh-CN.md                    # Simplified Chinese documentation
├── assets/
│   └── logo.svg                       # 128x128 high-contrast icon
├── config/
│   └── models.json                    # UI label <-> API model ID catalog (shared with outer skill)
├── hooks/
│   └── hook_entry.py                  # Fail-open 2-event hook entry
├── scripts/
│   ├── _common.py                     # Shared core utilities, i18n, model inference & Swarm guard
│   ├── lineage_db.py                  # SQLite WAL lineage ledger & 3-phase CAS lease lock
│   ├── agy_new_context.py             # Transactional inner rollover CLI
│   └── search_lineage.py              # Cross-generation transcript search & step-range reader CLI
└── skills/
    └── context-handoff/
        └── SKILL.md                   # On-demand inner rollover & lineage search skill
```

## Installation & Activation

Copy the entire `agy-context-handoff/` directory to Antigravity's global plugins directory (**exclude any `__pycache__/*.pyc` files**):

- **Generic path**: `~/.gemini/config/plugins/agy-context-handoff/`
- **Windows example**: `C:\Users\<username>\.gemini\config\plugins\agy-context-handoff\`

Antigravity discovers the plugin automatically without restarting.

## One-Click Toggle & Lossless Rollback

- **Enable / Disable / Uninstall**: Open **[agy-context-handoff](customization://agy-context-handoff)** in Antigravity chat or the Customizations panel to toggle live without restarting.
- **Configuration Safety**: Never edit `~/.gemini/config/config.json` manually.
- **Lossless Rollback**: Disabling or removing this plugin leaves the outer `session-handoff-monitor`, archived handoff docs, and `lineage.sqlite` intact.

## Before You Install & Known Limitations

1. **Windows Synchronous Hook Cold Start**: `hooks.json` runs `cmd /c python -X utf8 hooks/hook_entry.py` synchronously on Windows. Even on exempted or `< 200 KB` sessions, `PreInvocation` + `PostInvocation` spawn two Python processes per turn (~160–300 ms combined).
2. **Global Scope (No Per-Workspace Opt-Out Yet)**: Once installed in `~/.gemini/config/plugins/`, the plugin applies globally to all top-level conversations. Runtime language defaults to English (`"en"`) and can be switched to Simplified Chinese (`"zh-CN"`) via `thresholds.json` or `AGY_CTX_LANG`. Toggle globally via `[agy-context-handoff](customization://agy-context-handoff)`.
3. **Model Compliance Observation**: Base Gemini / Claude / Orchestrator models are not specifically post-trained on this handoff protocol; observe breakpoint judgment on real 350k+ sessions during initial rollout.
4. **Plaintext Gen-0 Anchor Storage**: Even when used standalone without the outer monitor, inner rollover persists the session chain's Gen-0 initial prompt (`root_anchor_text`), project ID, and handoff path in `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite`.
5. **Shared Core Multi-Copy Sync**: `config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` are mirrored in `session-handoff-monitor/`. Always synchronize both copies and verify identical SHA-256 hashes after any change.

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
| `ANTIGRAVITY_LINEAGE_DB` | `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` | Shared SQLite lineage & CAS lock path (intentionally ignores `PLUGIN_DATA`) |
| `ANTIGRAVITY_HANDOFFS_DIR` | `~/.gemini/antigravity/handoffs` | Canonical handoff archive root (`<root_lineage_id>/gen<N>.md`) |
| `ANTIGRAVITY_BRAIN_ROOT` | `~/.gemini/antigravity/brain` | Antigravity transcript and `scratch/` root directory |

## Known Platform Boundaries (Phase 0 Empirical Findings)

1. **Hook Environment Isolation**: Hook subprocesses do not inherit `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`; therefore rollover must run via the agent invoking `scripts/agy_new_context.py` in `run_command`.
2. **Terminal Sandbox Fallback**: When Terminal Sandbox deterministically rejects loopback HTTP (HTTP 403 / `ConnectionRefused` / missing LS env), `agy_new_context.py` persists `sandbox_blocked=true` and exits with `rc=0` so the outer monitor takes over (never requests `BypassSandbox`). Transient single timeouts never lock `sandbox_blocked`.
3. **Orchestrator Continuation Scope**: `CreateConversation` preserves `gemini-pro-orchestrator*` model IDs faithfully, but has no `mode` parameter; newly spawned sessions start outside UI Plan mode. Both the opening prompt and the old session's `PostInvocation` jump card remind the user to enable Plan mode in the UI if needed.

## Zero External Dependencies

All plugin scripts (`hook_entry.py`, `_common.py`, `lineage_db.py`, `agy_new_context.py`, `search_lineage.py`) use **pure Python 3 standard library** modules only (`sqlite3`, `urllib`, `json`, `pathlib`, `re`, etc.):
- Zero third-party Python packages (`pip install` not needed);
- Zero external binary or remote network dependencies;
- Local-only text and SVG assets with zero remote URLs.
