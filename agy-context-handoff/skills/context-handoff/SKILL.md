---
name: context-handoff
description: >-
  Write a complete 6-section handoff document, trigger transactional context
  rollover via agy_new_context.py at 350k/420k semantic breakpoints (default 512k
  window, customizable via thresholds.json; or on explicit user request), and
  search/read multi-generation ancestor transcripts on demand via
  search_lineage.py. Use when approaching context limits, executing proactive
  handoffs, or recovering exact historical details from previous generations in
  the same session lineage.
---

# Context Handoff (C-Lite Inner Layer)

This skill works alongside the `agy-context-handoff` plugin's 2-event lifecycle hooks (`PreInvocation` / `PostInvocation`) to perform zero-focus-steal transactional context rollovers at semantic breakpoints and recover historical transcript details on demand across session generations.

## 1. Script Locations & Dual-Layer Coordination

Both core CLIs live under this plugin's `scripts/` directory (`../../scripts/` relative to this file; when a formal T1/T2 notice fires, `PreInvocation` also injects the exact absolute path):

- Transactional rollover CLI: `scripts/agy_new_context.py`
- Cross-generation transcript search & step-range reader: `scripts/search_lineage.py`

> **Platform Constraint (Phase 0 Verification 3)**: Antigravity hook subprocesses inherit only `ANTIGRAVITY_CONVERSATION_ID`, never `ANTIGRAVITY_LS_ADDRESS`, `ANTIGRAVITY_CSRF_TOKEN`, or `ANTIGRAVITY_PROJECT_ID`. Rollovers must therefore be executed by the agent via `run_command` calling `agy_new_context.py`, not directly from inside a hook.

This plugin shares a single SQLite database (`~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` by default) and 3-phase CAS lease lock with the outer fallback monitor (`session-handoff-monitor`, 450k default, customizable via `thresholds.json`):
- After a successful inner commit, `agy_new_context.py` writes `handed_off.lock`, `PostInvocation` immediately `terminate`s the old loop and renders a clickable jump card `[<title>](conversation://<new_cid>)` via `metadata.user_markdown`, and the outer monitor automatically adopts the new generation without double-spawning;
- If Terminal Sandbox deterministically blocks local loopback HTTP (HTTP 403 / `ConnectionRefused` / missing LS credentials), `agy_new_context.py` records `sandbox_blocked=true` and exits with `rc=0` returning `{"degraded_to_outer": true}`. **NEVER request `BypassSandbox`**; continue completing the task and let the outer monitor handle fallback. Single transient timeouts never lock `sandbox_blocked` and may be retried.

## 2. When to Roll Over & Pre-Flight Gates

| Watermark / Trigger | Required Action |
| :--- | :--- |
| `< 220k` tokens | Rejected by default by `agy_new_context.py` to avoid burning prompt cache. Pass `--force-manual` only when the user explicitly requests an immediate handoff. |
| `350k` tokens (default T1 soft notice; configurable via `thresholds.json`) | Roll over proactively **only if a self-contained phase just finished and substantial work remains**; if the task can wrap up naturally within ~50k tokens, finish it directly without rolling over. |
| `420k` tokens (default T2 mandatory wrap-up; configurable via `thresholds.json`) | **Wrap up only the current atomic step** (do not start a new phase), cancel active `schedule` timers, write the handoff document, and execute `agy_new_context.py` immediately (overdue sessions fall back to the outer monitor). |

All pre-flight gates must pass before calling `agy_new_context.py` (otherwise the script exits with `rc=2`):
1. **No Active Swarm / Running Subagents**: Never roll over with un-killed Swarm workers or running `invoke_subagent` children. While Swarm workers are active, `PreInvocation` injects only a convergence warning (no rollover command); once all workers are killed, the formal rollover command appears on the next turn.
2. **Not in Orchestrator Read-Only Plan Mode (`in_plan_mode`)**: If currently in a Plan turn, converge minimally and call `exit_plan_mode` to enter the execution turn before writing the handoff doc and rolling over.
3. **No Dangling `schedule` Timers**: Cancel any background `schedule` timers created by this session via `manage_task` so the handed-off session is not repeatedly woken up.
4. **Autonomous Execution (Never Stop Early or Prompt the User)**: T1/T2 rollovers are autonomous runtime decisions. **NEVER call `ask_question` to ask whether to roll over, and NEVER end your turn early because of a budget notice.**
5. **Revisited Sessions Block Accidental Branching**: Old sessions previously handed off and unlocked by an explicit user revisit (`revisited`) block inner rollover by default (`rc=2` / `revisited_session_branch_forbidden`); pass `--allow-branch` only if the user explicitly asks to fork a new branch.

## 3. Writing a Complete 6-Section Handoff Document

Write to the canonical path suggested by the hook: `<handoffs_dir>/<root_lineage_id>/gen<N>.md` (default `~/.gemini/antigravity/handoffs/<root_lineage_id>/gen<N>.md`). If written elsewhere, `agy_new_context.py` keeps the original file, archives a copy to the canonical path, and idempotently injects unified YAML frontmatter (`handoff_schema: "2.1"`, `lineage_id`, `from_cid`, `generation`, `search_cli_path`, and the full `ancestors` list).

Cover all **6 sections** thoroughly (clear numbered headings `## 1.`–`## 6.` or semantic English/Chinese headings; err on the side of completeness for these 6 items):

1. **Issues / Challenges Encountered and Resolutions**
2. **Approaches / Options Considered, Tried, or Shelved (and Why)**
3. **User Requirements, Decisions, Preferences, Constraints, and Boundaries** (verbatim & exact)
4. **Current Progress: Covered, Decided, and Completed**
5. **Pending, Unresolved, Committed, or Expected Next Steps**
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

## 4. Executing Transactional Rollover (`agy_new_context.py`)

After saving the handoff document, execute via `run_command`:

```powershell
python -X utf8 "<PLUGIN_ROOT>\scripts\agy_new_context.py" --doc "<HANDOFF_MD_PATH>"
```

Common optional flags:
- `--lang en|zh-CN`: Override runtime language for continuation prompts, anchors, title suffix (`(Cont. N)` vs `(续N)`), and voice clauses (default resolves `--lang` > `AGY_CTX_LANG` > `thresholds.json["lang"]` > `"en"`).
- `--voice-mode daytime|silent`: Explicitly set daytime or overnight silent voice policy for the continuation session (pass `--voice-mode silent` when running standalone overnight).
- `--title "<custom title>"`: Override the auto-generated continuation title.
- `--prompt-file "<opening_prompt.txt>"`: Supply an external opening prompt file.
- `--model "<api_model_id>"` / `--ui-model "<UI model label>"`: Explicitly override the continuation model.
- `--force-manual`: Bypass the 220k floor when the user explicitly requests an immediate handoff.
- `--allow-branch`: Explicitly allow spawning a new branch from a `revisited` old session.
- `--no-pin-switch`: Skip bidirectional `UpdateConversation` pin rotation.

Upon commit, `agy_new_context.py` writes `handed_off.lock`, and `PostInvocation` immediately renders the clickable jump card `[<title>](conversation://<new_cid>)` and `terminate`s the old loop — no extra farewell reply is needed.

## 5. On-Demand Cross-Generation Transcript Search (`search_lineage.py`)

When you need exact stack traces, command outputs, omitted code, or verbatim wording from earlier generations, query ancestor transcripts via `search_cli_path` in the handoff YAML frontmatter (`scripts/search_lineage.py`) — **never guess historical details**.

### 5.1 Multi-Generation Search (`search`)

Streams every ancestor's `transcript_full.jsonl` (supports regex and short `< 3`-char CJK queries, recovers `tool_name` for `GENERIC` steps, and never touches non-line-aligned `chunks/`):

```powershell
# Option A: pass the handoff markdown path (recommended)
python -X utf8 "<SEARCH_CLI_PATH>" search --doc "<HANDOFF_MD_PATH>" --query "<keyword>" --max-hits 20

# Option B: pass current or ancestor conversation ID to look up lineage.sqlite
python -X utf8 "<SEARCH_CLI_PATH>" search --cid "$env:ANTIGRAVITY_CONVERSATION_ID" --query "<keyword>" --max-hits 20
```

Optional filters: `--regex`, `--case-sensitive`, `--types USER_INPUT,PLANNER_RESPONSE,GENERIC`, `--max-hits <N>`.

### 5.2 Exact Step-Range Read (`read`)

Read an inclusive `[start, end]` `step_index` range for any `cid` returned by `search`:

```powershell
python -X utf8 "<SEARCH_CLI_PATH>" read --cid "<TARGET_CID>" --start 12 --end 18 --max-chars 12000
```

- Strips internal `thinking` fields by default (pass `--include-thinking` only when needed).
- `--max-chars` accounts for `content`, `error`, and `tool_calls` JSON size; if `"truncated": true`, narrow the `[start, end]` range.

## 6. Key Boundaries & Maintenance Notes

### 6.1 Zero-Voice Inner Boundary & Voice Clause Priority
- Inner rollovers run entirely over the local `ConversationService` HTTP API without touching physical mouse/keyboard or requiring user action.
- **NEVER invoke `voice-call.ps1` before or after an inner rollover (daytime or overnight).**
- Continuation `<VOICE_CLAUSE>` precedence: **explicit `--voice-mode` / `AGY_CTX_VOICE_MODE` > explicit daytime/silent clause in prompt/doc > `lineage.sqlite` active clause > default daytime clause** (normalized into the active runtime language `en` or `zh-CN`).

### 6.2 Orchestrator Continuation Scope (Phase 0 Verification 4)
- `ConversationService/CreateConversation` accepts `gemini-pro-orchestrator`, `gemini-pro-orchestrator-neon`, and `gemini-pro-orchestrator-argon` and preserves the Orchestrator model ID across execution turns (no downgrade to `flash`).
- However, the API exposes no `mode` parameter, so **API-spawned sessions start outside UI Plan mode**. Both the continuation opening prompt and the old session's jump card remind the user to enable Plan mode in the UI if two-phase approval is needed.

### 6.3 Shared Core Sync Reminder
`config/models.json`, `scripts/_common.py`, and `scripts/lineage_db.py` are mirrored in `session-handoff-monitor/`. Keep all copies SHA-256 identical whenever editing shared code.
