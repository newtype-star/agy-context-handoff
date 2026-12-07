#!/usr/bin/env python3
"""Fail-open 3-event lifecycle hook entry for agy-context-handoff (C-Lite V2.2).

Handles ONLY PreInvocation, PostInvocation, and Stop (zero PreToolUse/PostToolUse/SessionStart):
- PostInvocation: immediately terminates the old loop once handed_off.lock is committed
  and renders a clickable conversation:// jump card (plus Orchestrator Plan-mode note if any)
  via metadata.user_markdown (never errorMessage).
- PreInvocation: intercepts background wakes on handed-off sessions (without errorMessage),
  unblocks explicit user revisits (marking lineage DB 'revisited' and recording state so
  transient Windows unlink failures never re-kill live sessions), short-circuits exempted
  or small (<200KB) sessions, and injects bounded discrete reminders at 350k / 420k (512k default
  window, customizable via thresholds.json or AGY_CTX_*) with separated blocking alerts
  (Swarm / in_plan_mode) vs formal rollover instructions plus Answer-First notices when an
  unanswered user turn is pending.
- Stop: bounded loop-safe anti-stall guard for active autonomous Task Ledger sessions (surviving
  Antigravity's continuationActive=false quirk with strict durable counters, zero DB auto-creation,
  zero disk writes on non-ledger sessions, and full safety vetoes).

Pure Python 3 standard library. Strict top-level fail-open: never writes stderr, always exits 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import sys
import time
from typing import Any

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
NEW_CTX_SCRIPT = SCRIPTS_DIR / "agy_new_context.py"
SEARCH_LINEAGE_SCRIPT = SCRIPTS_DIR / "search_lineage.py"
TASK_LEDGER_SCRIPT = SCRIPTS_DIR / "task_ledger.py"

MAX_STOP_CONTINUES_NO_PROGRESS = 2
MAX_STOP_EXECUTION_NUM_HARD = 4
MAX_STOP_CONTINUES_PER_GEN = 8
_STOP_REASON_MAX_CHARS = 450

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import _common
    import lineage_db
except BaseException:  # pragma: no cover - top-level fail-open guard
    _common = None  # type: ignore[assignment]
    lineage_db = None  # type: ignore[assignment]

_REAL_USER_SOURCES = frozenset({"", "USER", "USER_EXPLICIT"})
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.IGNORECASE | re.DOTALL)
_SUBAGENT_SYSTEM_MARKERS = (
    "[swarm]",
    "[swarm] new board message",
    "your assignment (recorded on the board",
    "you are a subagent",
    "[subagent]",
    "<swarm_worker>",
)
_HEAD_READ_MAX_BYTES = 262144
_HEAD_MAX_LINES = 10
_MAX_PLAN_FULL_SCAN_BYTES = 16 * 1024 * 1024
_LARGE_PLAN_TAIL_SCAN_BYTES = 4 * 1024 * 1024


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_json_safe(path: pathlib.Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _update_ctx_state(
    ctx_state_path: pathlib.Path,
    updates: dict[str, Any],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Concurrency-safe atomic merge-write for scratch/ctx_state.json.

    When strict=True (mandatory for Stop hook anti-stall counter persistence), any filesystem
    or lock exception propagates without suppression so Gate 6 aborts to fail-open '{}'.
    """
    if _common is None:
        if strict:
            raise RuntimeError("_common_unavailable")
        return dict(updates)

    def _mutator(state: dict[str, Any]) -> dict[str, Any]:
        for k, v in updates.items():
            if k in ("tier1_crossed_at", "tier2_crossed_at") and k in state and state[k] is not None:
                continue
            state[k] = v
        state["updated_at"] = _common.now_iso()
        return dict(state)

    if strict:
        if ctx_state_path.exists() and not ctx_state_path.is_file():
            raise OSError(f"ctx_state_path is not a regular file: {ctx_state_path}")
        res = _common.mutate_state_atomic(ctx_state_path, _mutator, lock_timeout=2.0)
        return res if isinstance(res, dict) else dict(updates)

    try:
        res = _common.mutate_state_atomic(ctx_state_path, _mutator, lock_timeout=2.0)
        return res if isinstance(res, dict) else dict(updates)
    except Exception:
        merged = _read_json_safe(ctx_state_path)
        for k, v in updates.items():
            if k in ("tier1_crossed_at", "tier2_crossed_at") and k in merged and merged[k] is not None:
                continue
            merged[k] = v
        merged["updated_at"] = _common.now_iso()
        with contextlib.suppress(Exception):
            _common.save_state_atomic(ctx_state_path, merged)
        return merged


def _unlink_with_retry(path: pathlib.Path, retries: int = 5) -> bool:
    for attempt in range(max(1, retries)):
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            if not path.exists():
                return True
            if attempt + 1 < retries:
                time.sleep(0.02 * (attempt + 1))
    return not path.exists()


def _is_real_user_input(entry: dict[str, Any]) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("type") != "USER_INPUT":
        return False
    src = str(entry.get("source") or "").strip().upper()
    return src in _REAL_USER_SOURCES


def _strip_user_request(content: str) -> str:
    text = content or ""
    m = _USER_REQUEST_RE.search(text)
    if m:
        return m.group(1).strip()
    return text.strip()


def _find_latest_user_step(transcript_path: pathlib.Path | None) -> int:
    """Locate the latest real USER_INPUT step_index using progressive widening tail windows.

    Starts at 64KB (fast path) and doubles through 256KB -> 1MB -> 4MB -> full file until a real
    USER_INPUT is found or file start is reached, preventing >64KB tool/system-message bursts
    from returning -1 on a revisited session.
    """
    if transcript_path is None or not transcript_path.is_file():
        return -1
    try:
        with transcript_path.open("rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size <= 0:
                return -1

            windows = [65536, 262144, 1048576, 4194304, file_size]
            seen_windows: set[int] = set()
            for win in windows:
                eff_win = file_size if win >= file_size else win
                if eff_win in seen_windows:
                    continue
                seen_windows.add(eff_win)
                read_from_start = eff_win >= file_size
                start_pos = 0 if read_from_start else (file_size - eff_win)
                f.seek(start_pos)
                buf = f.read()

                raw_lines = buf.split(b"\n")
                if not read_from_start and len(raw_lines) > 1:
                    raw_lines = raw_lines[1:]

                for bline in reversed(raw_lines):
                    s = bline.strip()
                    if not s or not s.endswith(b"}"):
                        continue
                    if b'"USER_INPUT"' not in s:
                        continue
                    try:
                        obj = json.loads(s.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if _is_real_user_input(obj):
                        return _safe_int(obj.get("step_index"), default=-1)

                if read_from_start:
                    return -1
    except OSError:
        return -1
    return -1


def _scan_latest_user_and_handoff_steps(
    transcript_path: pathlib.Path | None,
) -> tuple[int, int]:
    """Progressively scan tail windows (64KB->256KB->1MB->4MB->full) for latest human & handoff steps.

    Returns (latest_human_step, last_handoff_step) using _common.is_genuine_human_user_input
    and _common._is_handoff_trigger_entry, eliminating 64KB tail-window flapping (-1 <-> N).
    """
    if transcript_path is None or _common is None or not transcript_path.is_file():
        return -1, -1

    latest_human_step = -1
    last_handoff_step = -1
    try:
        with transcript_path.open("rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size <= 0:
                return -1, -1

            windows = [65536, 262144, 1048576, 4194304, file_size]
            seen_windows: set[int] = set()
            for win in windows:
                eff_win = file_size if win >= file_size else win
                if eff_win in seen_windows:
                    continue
                seen_windows.add(eff_win)
                read_from_start = eff_win >= file_size
                start_pos = 0 if read_from_start else (file_size - eff_win)
                f.seek(start_pos)
                buf = f.read()

                raw_lines = buf.split(b"\n")
                if not read_from_start and len(raw_lines) > 1:
                    raw_lines = raw_lines[1:]

                for bline in reversed(raw_lines):
                    s = bline.strip()
                    if not s or not s.endswith(b"}"):
                        continue
                    if b'"USER_INPUT"' not in s and b'"SYSTEM_MESSAGE"' not in s:
                        continue
                    try:
                        obj = json.loads(s.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    step_val = _safe_int(obj.get("step_index"), default=-1)
                    if step_val > latest_human_step and _common.is_genuine_human_user_input(obj):
                        latest_human_step = step_val
                    if step_val > last_handoff_step and _common._is_handoff_trigger_entry(obj):
                        last_handoff_step = step_val

                if latest_human_step >= 0 or read_from_start:
                    return latest_human_step, last_handoff_step
    except OSError:
        return latest_human_step, last_handoff_step
    return latest_human_step, last_handoff_step


def _resolve_artifact_dir(
    payload: dict[str, Any],
    cid: str,
    transcript_path: pathlib.Path | None,
) -> pathlib.Path | None:
    raw_art = str(payload.get("artifactDirectoryPath") or "").strip()
    if raw_art:
        return pathlib.Path(raw_art)
    if transcript_path is not None:
        try:
            parent_logs = transcript_path.parent
            if parent_logs.name == "logs" and parent_logs.parent.name == ".system_generated":
                return parent_logs.parent.parent
        except Exception:
            pass
    if cid and _common is not None:
        return _common.get_brain_root() / cid
    return None


def _resolve_brain_root(cid: str, artifact_dir: pathlib.Path | None) -> pathlib.Path:
    if artifact_dir is not None and cid and artifact_dir.name == cid:
        return artifact_dir.parent
    if _common is not None:
        return _common.get_brain_root()
    return pathlib.Path.home() / ".gemini" / "antigravity" / "brain"


def _read_head_entries(
    transcript_path: pathlib.Path,
    max_lines: int = _HEAD_MAX_LINES,
    max_bytes: int = _HEAD_READ_MAX_BYTES,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    try:
        with transcript_path.open("rb") as f:
            buf = f.read(max_bytes)
    except OSError:
        return entries
    if not buf:
        return entries
    for bline in buf.split(b"\n")[:max_lines]:
        s = bline.strip()
        if not s or not s.endswith(b"}"):
            continue
        try:
            obj = json.loads(s.decode("utf-8"))
            if isinstance(obj, dict):
                entries.append(obj)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return entries


def _detect_exempt_via_messages(artifact_dir: pathlib.Path, cid: str) -> str | None:
    messages_dir = artifact_dir / ".system_generated" / "messages"
    try:
        if not messages_dir.is_dir():
            return None
        for msg_file in messages_dir.glob("*.json"):
            if msg_file.name.lower() == "read.json":
                continue
            try:
                if msg_file.stat().st_size > 2 * 1024 * 1024:
                    continue
                data = json.loads(msg_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            sm = data.get("sourceMetadata")
            if not isinstance(sm, dict):
                continue
            tool = sm.get("tool")
            tc = tool.get("toolCall") if isinstance(tool, dict) else None
            tc_name = str(tc.get("name") or "").strip() if isinstance(tc, dict) else ""
            if tc_name not in ("swarm", "invoke_subagent"):
                continue
            sm_root = str(
                sm.get("rootConversationId")
                or sm.get("conversationId")
                or (tool.get("conversationId") if isinstance(tool, dict) else "")
                or ""
            ).strip()
            if not cid or sm_root != cid:
                return f"message_source:{tc_name}"
    except OSError:
        return None
    return None


def _classify_session_head(transcript_path: pathlib.Path) -> tuple[bool | None, str]:
    """Inspect only the first 10 lines (<=256KB) to distinguish top-level vs child sessions.

    Never substring-matches <swarm_worker>/[subagent] inside human USER_EXPLICIT prose so a
    top-level conversation discussing swarms or subagents is never falsely exempted.

    Returns:
      (True, reason)  -> definitely child/subagent session (cache exempt=True)
      (False, reason) -> definitely top-level user session (cache exempt=False)
      (None, reason)  -> empty/inconclusive (do NOT cache exempt=False)
    """
    head = _read_head_entries(transcript_path)
    if not head:
        return None, "head_empty"

    has_real_top_user = False
    looks_like_child = False
    has_planner_response = False

    for obj in head:
        t = obj.get("type")
        src_upper = str(obj.get("source") or "").strip().upper()
        raw_content = str(obj.get("content") or "")
        lower_content = raw_content.lower()

        if t == "USER_INPUT" and src_upper == "USER_EXPLICIT":
            # Explicit human input in Antigravity always originates from a top-level user turn
            return False, "top_level_user_explicit"

        if _is_real_user_input(obj):
            body_l = _strip_user_request(raw_content).lower()
            if body_l.startswith("[swarm]") or body_l.startswith("[subagent]"):
                looks_like_child = True
            else:
                has_real_top_user = True
        elif t == "SYSTEM_MESSAGE":
            if any(m in lower_content for m in _SUBAGENT_SYSTEM_MARKERS):
                looks_like_child = True
        elif t == "PLANNER_RESPONSE":
            has_planner_response = True

    if has_real_top_user:
        return False, "top_level_user_input"
    if looks_like_child:
        return True, "transcript_child_marker"
    if has_planner_response:
        return True, "planner_without_user_input"
    return None, "inconclusive"


def _is_lock_already_revisited(
    cid: str,
    lock_data: dict[str, Any],
    ctx_state: dict[str, Any],
) -> bool:
    """Guard against stale handed_off.lock left behind by transient Windows unlink errors."""
    committed_step = _safe_int(lock_data.get("committed_step_index"), default=-1)
    lock_req = str(lock_data.get("request_id") or "").strip()
    lock_new_cid = str(lock_data.get("new_cid") or "").strip()

    rev_step = _safe_int(ctx_state.get("revisited_at_step"), default=-1)
    if rev_step > committed_step:
        rev_req = str(ctx_state.get("revisited_lock_request_id") or "").strip()
        rev_new = str(ctx_state.get("revisited_new_cid") or "").strip()
        if (lock_req and rev_req == lock_req) or (lock_new_cid and rev_new == lock_new_cid) or (
            not lock_req and not lock_new_cid
        ):
            return True

    if cid and lineage_db is not None:
        try:
            row = lineage_db.inspect_lock(cid)
            if isinstance(row, dict) and row.get("state") == "revisited":
                row_req = str(row.get("request_id") or "").strip()
                row_new = str(row.get("new_cid") or "").strip()
                if (
                    (lock_req and row_req == lock_req)
                    or (lock_new_cid and row_new == lock_new_cid)
                    or (not lock_req and not lock_new_cid)
                ):
                    return True
        except Exception:
            pass

    return False


def _format_conv_link(title: str, new_cid: str, lang: str = "en") -> str:
    safe_title = title.replace("[", "\\[").replace("]", "\\]") if title else new_cid
    if new_cid:
        return f"[{safe_title}](conversation://{new_cid})"
    fallback = "续篇会话" if lang == "zh-CN" else "Continuation Session"
    return f"**{title or fallback}**"


def _handle_post_invocation(
    cid: str,
    artifact_dir: pathlib.Path | None,
    transcript_path: pathlib.Path | None,
) -> dict[str, Any]:
    if artifact_dir is None:
        return {}
    scratch_dir = artifact_dir / "scratch"
    lock_path = scratch_dir / "handed_off.lock"
    if not lock_path.is_file():
        return {}
    lock_data = _read_json_safe(lock_path)
    if not lock_data:
        return {}

    ctx_state = _read_json_safe(scratch_dir / "ctx_state.json")
    if _is_lock_already_revisited(cid, lock_data, ctx_state):
        _unlink_with_retry(lock_path)
        return {}

    lang = _common.resolve_runtime_lang() if _common is not None else "en"
    is_zh = lang == "zh-CN"

    committed_step = _safe_int(lock_data.get("committed_step_index"), default=-1)
    latest_user_step = _find_latest_user_step(transcript_path)
    if latest_user_step <= committed_step:
        new_cid = str(lock_data.get("new_cid") or "").strip()
        default_title = "续篇会话" if is_zh else "Continuation Session"
        title = str(lock_data.get("title") or "").strip() or new_cid or default_title
        doc_path = str(lock_data.get("handoff_doc_path") or "").strip()
        orch_note = str(lock_data.get("orchestrator_plan_mode_note") or "").strip()

        link = _format_conv_link(title, new_cid, lang=lang)
        if is_zh:
            user_md = f"此会话已自动交接并续建新会话：{link}"
            if doc_path:
                user_md += f"（交接文档：`{doc_path}`）"
            user_md += "。"
        else:
            user_md = f"This session has been automatically handed off to a new continuation session: {link}"
            if doc_path:
                user_md += f" (handoff doc: `{doc_path}`)"
            user_md += "."
        if orch_note:
            user_md += f"\n\n> {orch_note}"

        return {
            "terminationBehavior": "terminate",
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": user_md,
                        },
                    }
                }
            ],
        }
    return {}


def _scan_orchestrator_plan_entries(transcript_path: pathlib.Path) -> list[dict[str, Any]]:
    """Fast line-filtered scan preserving chronological order for Orchestrator/Plan-mode evidence."""
    try:
        file_size = transcript_path.stat().st_size
    except OSError:
        return []
    if file_size <= 0:
        return []

    selected: list[tuple[int, bytes]] = []
    last_planner: tuple[int, bytes] | None = None

    try:
        with transcript_path.open("rb") as f:
            skipped_first_partial = False
            if file_size > _MAX_PLAN_FULL_SCAN_BYTES:
                f.seek(file_size - _LARGE_PLAN_TAIL_SCAN_BYTES)
                skipped_first_partial = True

            for line_no, raw_line in enumerate(f):
                if skipped_first_partial:
                    skipped_first_partial = False
                    continue
                s = raw_line.strip()
                if not s or not s.endswith(b"}"):
                    continue
                lower_s = s.lower()
                is_interesting = (
                    b"plan mode" in lower_s
                    or b"plan review" in lower_s
                    or b"orchestrator" in lower_s
                    or b"user_settings_change" in lower_s
                    or b'"user_input"' in lower_s
                )
                if is_interesting:
                    selected.append((line_no, s))
                elif b'"PLANNER_RESPONSE"' in s:
                    last_planner = (line_no, s)
    except OSError:
        return []

    if last_planner is not None:
        sel_lines = {ln for ln, _ in selected}
        if last_planner[0] not in sel_lines:
            selected.append(last_planner)
            selected.sort(key=lambda item: item[0])

    entries: list[dict[str, Any]] = []
    for _, bline in selected:
        try:
            obj = json.loads(bline.decode("utf-8"))
            if isinstance(obj, dict):
                entries.append(obj)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    return entries


def _detect_in_plan_mode(
    tail_entries: list[dict[str, Any]],
    transcript_path: pathlib.Path,
    model_name_hint: str,
    ctx_state: dict[str, Any],
    lineage_row: dict[str, Any] | None,
) -> tuple[bool, bool]:
    """Return (in_plan_mode, orchestrator_detected) without 64KB tail-window blind spots."""
    if _common is None:
        return False, bool(ctx_state.get("orchestrator_detected", False))

    parent_orch: bool | str | None = None
    if isinstance(lineage_row, dict):
        if lineage_row.get("orchestrator_enabled"):
            lin_model = str(lineage_row.get("model_requested") or "").strip()
            parent_orch = lin_model if _common.is_orchestrator_model_id(lin_model) else True

    tail_ev = _common.analyze_model_evidence(tail_entries, parent_orchestrator=parent_orch)
    has_tail_plan_events = (
        tail_ev.get("plan_off_count", 0) > 0 or tail_ev.get("plan_on_count", 0) > 0
    )
    if has_tail_plan_events:
        return bool(tail_ev.get("in_plan_mode")), bool(tail_ev.get("orchestrator_enabled"))

    cached_orch = ctx_state.get("orchestrator_detected")
    tail_has_settings_change = tail_ev.get("last_settings_change") is not None
    need_filtered_full_scan = (
        cached_orch is None
        or cached_orch is True
        or bool(tail_ev.get("orchestrator_enabled"))
        or bool(parent_orch)
        or ("orchestrator" in (model_name_hint or "").lower())
        or tail_has_settings_change
    )

    if need_filtered_full_scan:
        filtered_entries = _scan_orchestrator_plan_entries(transcript_path)
        if filtered_entries:
            full_ev = _common.analyze_model_evidence(
                filtered_entries, parent_orchestrator=parent_orch
            )
            return bool(full_ev.get("in_plan_mode")), bool(full_ev.get("orchestrator_enabled"))

    return bool(tail_ev.get("in_plan_mode")), bool(
        cached_orch if isinstance(cached_orch, bool) else tail_ev.get("orchestrator_enabled")
    )


def _inspect_active_swarm(cid: str, artifact_dir: pathlib.Path) -> list[dict[str, Any]]:
    if _common is None:
        return []
    try:
        if (artifact_dir / ".system_generated" / "swarm" / "members.json").is_file():
            info = _common.inspect_swarm_and_subagents(
                artifact_dir.name, artifact_dir.parent, check_subagent_rpc=False
            )
        else:
            brain_root = _resolve_brain_root(cid, artifact_dir)
            info = _common.inspect_swarm_and_subagents(
                cid, brain_root, check_subagent_rpc=False
            )
        workers = info.get("active_swarm_workers")
        return workers if isinstance(workers, list) else []
    except Exception:
        return []


def _resolve_suggested_doc_path(cid: str, lineage_row: dict[str, Any] | None) -> pathlib.Path:
    root_lineage_id = cid or "unknown"
    generation = 1
    if isinstance(lineage_row, dict):
        root_lineage_id = str(lineage_row.get("root_lineage_id") or root_lineage_id)
        generation = max(1, _safe_int(lineage_row.get("generation"), default=1))
    if lineage_db is not None:
        try:
            handoffs_dir = lineage_db.get_default_handoffs_dir()
        except Exception:
            handoffs_dir = pathlib.Path.home() / ".gemini" / "antigravity" / "handoffs"
    else:
        handoffs_dir = pathlib.Path.home() / ".gemini" / "antigravity" / "handoffs"
    return handoffs_dir / root_lineage_id / f"gen{generation}.md"


def _build_blocking_reminder_message(
    *,
    tier: int,
    ctx: int,
    l_eff: int,
    active_workers: list[dict[str, Any]],
    in_plan_mode: bool,
    lang: str = "en",
) -> str:
    """Emit ONLY pre-handoff convergence instructions (never contradicts with immediate rollover cmd)."""
    ctx_k = f"{ctx / 1000.0:.1f}k"
    lim_k = f"{l_eff / 1000.0:.0f}k"
    is_zh = lang == "zh-CN"

    if is_zh:
        lines: list[str] = [
            f"[上下文预算提醒 · T{tier} 前置收敛] 当前上下文约 {ctx_k} / {lim_k} tokens（精确值 {ctx}）。"
        ]
        if active_workers:
            worker_desc = ", ".join(
                f"{w.get('name', 'unknown')}({w.get('phase') or 'ACTIVE'})"
                for w in active_workers
            )
            lines.append(
                f"【阻塞警示 · 活跃 Swarm 未清理】检测到活跃未 kill 的 Swarm 成员：{worker_desc}。"
                "严禁现在换窗（换窗器会直接拒绝）。请先收束当前波次、验收并合入各 Worker 改动，"
                "逐一执行 swarm kill 结束全部 Worker；全部清理完成后，下一轮将自动给出正式换窗命令。"
            )
        if in_plan_mode:
            lines.append(
                "【状态警示 · Orchestrator 只读规划轮 (in_plan_mode)】当前处于只读规划轮，"
                "请勿新开冗长计划。请先完成最小收敛并调用 exit_plan_mode 进入执行轮"
                "（规划轮调用换窗器会被拒绝）；进入执行轮后将自动给出正式换窗命令。"
            )
        lines.append(
            "注意：这是自治运行决策，严禁调用 ask_question 向用户询问是否换窗，也严禁直接结轮停工；请直接推进上述前置收敛。"
        )
        return "\n".join(lines)

    lines = [
        f"[Context Budget Notice · T{tier} Pre-Handoff Convergence] Current context is ~{ctx_k} / {lim_k} tokens (exact: {ctx})."
    ]
    if active_workers:
        worker_desc = ", ".join(
            f"{w.get('name', 'unknown')}({w.get('phase') or 'ACTIVE'})"
            for w in active_workers
        )
        lines.append(
            f"[Blocking Alert · Active Swarm Workers] Active un-killed Swarm workers detected: {worker_desc}. "
            "Do NOT roll over yet (the rollover CLI will reject it). Wrap up the current wave, verify and integrate worker changes, "
            "and run `swarm` `kill` on every worker; once all workers are terminated, the formal rollover command will be provided on the next turn."
        )
    if in_plan_mode:
        lines.append(
            "[State Alert · Orchestrator Read-Only Plan Turn (in_plan_mode)] Currently in a read-only planning turn. "
            "Do not start a long new plan; converge minimally and call `exit_plan_mode` to enter the execution turn "
            "(calling the rollover CLI during plan mode will be rejected). The formal rollover command will be provided once in execution mode."
        )
    lines.append(
        "Note: This is an autonomous runtime decision. NEVER call `ask_question` to ask whether to hand off, "
        "and NEVER stop or end the turn prematurely; proceed directly with the convergence steps above."
    )
    return "\n".join(lines)


def _build_formal_reminder_message(
    *,
    tier: int,
    ctx: int,
    l_eff: int,
    tier1: int,
    tier2: int,
    suggested_doc_path: pathlib.Path,
    outer_threshold: int = 450000,
    lang: str = "en",
) -> str:
    """Emit concise, contradiction-free T1/T2 rollover guidance."""
    ctx_k = f"{ctx / 1000.0:.1f}k"
    lim_k = f"{l_eff / 1000.0:.0f}k"
    t1_k = f"{tier1 / 1000.0:.0f}k"
    t2_k = f"{tier2 / 1000.0:.0f}k"
    outer_k = f"{outer_threshold / 1000.0:.0f}k"
    cmd = f'python -X utf8 "{NEW_CTX_SCRIPT}" --doc "{suggested_doc_path}"'
    is_zh = lang == "zh-CN"

    if is_zh:
        if tier == 1:
            return "\n".join(
                [
                    f"[上下文预算提醒 · T1 软建议（阈值 {t1_k}）] 当前上下文约 {ctx_k} / {lim_k} tokens（精确值 {ctx}）。",
                    "仅在刚完成独立阶段且预计剩余工作量仍大时主动换窗；若约 50k 内可自然收尾请直接做完不换窗。"
                    "这是自治运行决策，严禁调用 ask_question 向用户询问是否换窗，也严禁因本提示直接结轮停工；"
                    "内层自发换窗走本地 API，白天与夜间均严禁调用 voice-call.ps1（单用插件且处于夜间静音时请加 --voice-mode silent）。",
                    f"如需在当前断点换窗：先按全局六项交接规范写入 `{suggested_doc_path}`，再经 run_command 执行：\n`{cmd}`",
                ]
            )
        return "\n".join(
            [
                f"[上下文预算提醒 · T2 强收尾（阈值 {t2_k}）] 当前上下文约 {ctx_k} / {lim_k} tokens（精确值 {ctx}）。",
                f"请仅收尾当前原子步骤（不再新开阶段），取消活跃 schedule 定时任务，按全局六项交接规范写入 `{suggested_doc_path}`，"
                f"并立即经 run_command 执行：\n`{cmd}`",
                "这是自治运行决策，严禁调用 ask_question 向用户询问是否换窗，也严禁直接结轮停工；"
                "内层换窗走本地 API，白天与夜间均严禁调用 voice-call.ps1（单用插件夜间静音请加 --voice-mode silent）；"
                f"逾期将由外层 {outer_k} 监控接管。",
            ]
        )

    if tier == 1:
        return "\n".join(
            [
                f"[Context Budget Notice · T1 Soft Recommendation (threshold {t1_k})] Current context is ~{ctx_k} / {lim_k} tokens (exact: {ctx}).",
                "Roll over proactively ONLY if you just finished a self-contained phase and substantial work remains; "
                "if the task can finish naturally within ~50k tokens, complete it directly without rolling over. "
                "This is an autonomous runtime decision: NEVER call `ask_question` to ask the user whether to roll over, "
                "and NEVER end your turn early because of this notice. "
                "Inner rollover uses the local HTTP API—NEVER invoke `voice-call.ps1` in daytime or overnight "
                "(pass `--voice-mode silent` if running standalone in overnight silent mode).",
                f"To roll over at this breakpoint: write a complete 6-section handoff document to `{suggested_doc_path}`, "
                f"then execute via `run_command`:\n`{cmd}`",
            ]
        )

    return "\n".join(
        [
            f"[Context Budget Notice · T2 Mandatory Wrap-Up (threshold {t2_k})] Current context is ~{ctx_k} / {lim_k} tokens (exact: {ctx}).",
            f"Finish ONLY your current atomic step (do not start a new phase), cancel any active `schedule` timers, "
            f"write a complete 6-section handoff document to `{suggested_doc_path}`, "
            f"and immediately execute via `run_command`:\n`{cmd}`",
            "This is an autonomous runtime decision: NEVER call `ask_question` to ask whether to roll over, "
            "and NEVER stop prematurely. "
            "Inner rollover uses the local HTTP API—NEVER invoke `voice-call.ps1` in daytime or overnight "
            "(pass `--voice-mode silent` for standalone overnight silent mode); "
            f"overdue sessions will be taken over by the outer {outer_k} monitor.",
        ]
    )


def _build_answer_first_clause(
    pending_turn: dict[str, Any] | None,
    *,
    lang: str = "en",
) -> str | None:
    if not isinstance(pending_turn, dict) or not pending_turn.get("pending"):
        return None
    step = pending_turn.get("step_index")
    step_str = str(step) if step is not None else "?"
    intent = str(pending_turn.get("intent_kind") or "directive")
    if lang == "zh-CN":
        return (
            f"【优先回应 / 问题保留提醒（step {step_str}，{intent}）】检测到用户最新消息尚未得到完整回复。"
            "若换窗前可快速回应，请先直接回复用户；若因 T2 必须立即换窗，请将该条未回复原话完整记入交接文档第 5 节，"
            "确保续篇最先响应后再继续先前任务。"
        )
    return (
        f"[Answer-First / Question-Preservation Notice (step {step_str}, {intent})] "
        "An unanswered user message was detected. If it can be answered quickly before rolling over, "
        "address the user directly first; if rolling over immediately at T2, preserve the user's exact "
        "unanswered question/request verbatim in Section 5 of the handoff doc so the continuation session "
        "addresses it FIRST before resuming prior tasks."
    )


def _detect_pre_invocation_answer_first(
    payload: dict[str, Any],
    tail_entries: list[dict[str, Any]],
    *,
    lang: str,
) -> str | None:
    if _common is None:
        return None
    inv_num = (
        _safe_int(payload.get("invocationNum"), default=-1)
        if payload.get("invocationNum") is not None
        else None
    )
    init_steps = (
        _safe_int(payload.get("initialNumSteps"), default=-1)
        if payload.get("initialNumSteps") is not None
        else None
    )
    try:
        pending_turn = _common.detect_pending_user_turn(
            tail_entries,
            last_user_input=payload.get("lastUserInput"),
            invocation_num=inv_num,
            initial_num_steps=init_steps,
            max_chars=400,
            lang=lang,
        )
    except Exception:
        return None
    return _build_answer_first_clause(pending_turn, lang=lang)


def _build_stop_continue_reason(
    *,
    attempt_k: int,
    max_k: int,
    ledger_rev: int,
    unfinished_count: int,
    item_id: str,
    item_title: str,
    lang: str = "en",
) -> str:
    """Build concise bilingual Stop continuation prompt strictly <= 450 chars."""
    is_zh = lang == "zh-CN"
    safe_id = item_id or "next"
    clean_title = " ".join((item_title or "").split())

    def _render(cli_ref: str, title_val: str) -> str:
        if is_zh:
            return (
                f"[防停顿续推 · 第 {attempt_k}/{max_k} 次] 自治任务台账（rev {ledger_rev}）尚有 {unfinished_count} 项未完成"
                f"（下一项：{safe_id}「{title_val}」）。请立即从断点继续执行，切勿中途停顿。"
                f'完成步骤后运行 `python -X utf8 "{cli_ref}" update --set-status {safe_id}=done` 更新台账；'
                "若确需等待用户决策，请先切换 `--mode awaiting_user` 或 `--mode paused` 再停轮。"
            )
        return (
            f"[Anti-Stall Guard · Continue {attempt_k}/{max_k}] Active autonomous Task Ledger (rev {ledger_rev}) "
            f'still has {unfinished_count} unfinished item(s) (next: {safe_id} "{title_val}"). '
            f'Resume execution immediately without stopping. Update completed items via `python -X utf8 "{cli_ref}" update --set-status {safe_id}=done`; '
            "if genuinely blocked waiting on the user, switch mode first via `--mode awaiting_user` or `--mode paused`."
        )

    for cli_candidate in (str(TASK_LEDGER_SCRIPT), TASK_LEDGER_SCRIPT.name):
        base_len = len(_render(cli_candidate, ""))
        title_budget = _STOP_REASON_MAX_CHARS - base_len
        if title_budget >= 16:
            if len(clean_title) > title_budget:
                trimmed = clean_title[: max(0, title_budget - 3)].rstrip() + "..."
            else:
                trimmed = clean_title
            out = _render(cli_candidate, trimmed)
            if len(out) <= _STOP_REASON_MAX_CHARS:
                return out

    fallback = _render(TASK_LEDGER_SCRIPT.name, clean_title[:24])
    if len(fallback) > _STOP_REASON_MAX_CHARS:
        return fallback[: _STOP_REASON_MAX_CHARS - 3].rstrip() + "..."
    return fallback


def _handle_stop(
    payload: dict[str, Any],
    cid: str,
    artifact_dir: pathlib.Path | None,
    transcript_path: pathlib.Path | None,
) -> dict[str, Any]:
    """Bounded loop-safe anti-stall guard for active autonomous Task Ledger sessions (7-gate chain)."""
    # Gate 1: Fast Termination Filter & Zero-DB-Creation Check
    term_reason = str(payload.get("terminationReason") or "").strip()
    fully_idle = payload.get("fullyIdle") is True
    if term_reason not in ("NO_TOOL_CALL", "USER_CANCELED") and fully_idle:
        return {}
    if artifact_dir is None or not cid:
        return {}

    scratch_dir = artifact_dir / "scratch"
    if (scratch_dir / "monitor_role.flag").exists():
        return {}
    root_cid = str(payload.get("rootConversationId") or "").strip()
    if root_cid and root_cid != cid:
        return {}
    if (scratch_dir / "handed_off.lock").is_file():
        return {}

    if _common is None or lineage_db is None:
        return {}
    try:
        db_path = lineage_db.get_default_db_path()
    except Exception:
        return {}
    if not db_path.is_file():
        return {}

    # Gate 2: Identity, Lock & Leaf Guard (strictly zero ctx_state.json writes here)
    ctx_state_path = scratch_dir / "ctx_state.json"
    ctx_state = _read_json_safe(ctx_state_path)
    if ctx_state.get("exempt") is True:
        return {}
    if "exempt" not in ctx_state or ctx_state.get("exempt") is None:
        if not (root_cid and root_cid == cid):
            if _detect_exempt_via_messages(artifact_dir, cid) is not None:
                return {}
            if transcript_path is not None and transcript_path.is_file():
                is_exempt, _ = _classify_session_head(transcript_path)
                if is_exempt is True:
                    return {}

    if ctx_state.get("revisited_at_step") is not None:
        return {}

    try:
        lock = lineage_db.inspect_lock(cid, db_path=db_path)
    except Exception:
        return {}
    if isinstance(lock, dict):
        l_state = str(lock.get("state") or "").strip().lower()
        if (l_state == "preparing" and bool(lock.get("lease_active"))) or l_state in (
            "created",
            "committed",
            "revisited",
        ):
            return {}

    try:
        leaf = lineage_db.resolve_leaf_descendant(cid, db_path=db_path)
    except Exception:
        return {}
    if isinstance(leaf, dict):
        leaf_cid = str(leaf.get("cid") or "").strip()
        if leaf_cid and leaf_cid != cid:
            return {}

    # Gate 3: Active Autonomous Task Ledger Gate (zero writes when absent/non-autonomous)
    try:
        root_lineage_id = lineage_db.resolve_root_lineage_id(cid, db_path=db_path)
        ledger = (
            lineage_db.get_task_ledger(root_lineage_id, db_path=db_path)
            if root_lineage_id
            else None
        )
    except Exception:
        return {}
    if not isinstance(ledger, dict):
        return {}
    if str(ledger.get("execution_mode") or "").strip().lower() != "autonomous":
        return {}
    summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
    actionable_count = _safe_int(summary.get("actionable_count"), default=0)
    if actionable_count <= 0:
        return {}

    # Read tail once for Gate 4 telemetry and Gate 5 transcript safety
    tail_entries = (
        _common.read_tail_entries_fast(transcript_path, min_entries=30)
        if transcript_path is not None and transcript_path.is_file()
        else []
    )
    latest_tail_step = (
        _safe_int(tail_entries[-1].get("step_index"), default=len(tail_entries) - 1)
        if tail_entries and isinstance(tail_entries[-1], dict)
        else -1
    )

    # Gate 4: USER_CANCELED & fullyIdle != True Veto + Outer Telemetry (P0-1(b))
    # Reached ONLY when an active autonomous Task Ledger exists.
    if term_reason == "USER_CANCELED" or not fully_idle:
        with contextlib.suppress(Exception):
            _update_ctx_state(
                ctx_state_path,
                {
                    "last_stop_reason": term_reason,
                    "last_stop_fully_idle": fully_idle,
                    "last_stop_step": latest_tail_step,
                    "last_stop_ts": time.time(),
                },
                strict=False,
            )
        return {}

    raw_err = payload.get("error")
    has_payload_error = bool(raw_err) if isinstance(raw_err, dict) else bool(str(raw_err or "").strip())
    if term_reason != "NO_TOOL_CALL" or has_payload_error:
        return {}

    # Gate 5: Transcript, Handoff & Runtime Safety (P0-2)
    if not tail_entries:
        return {}

    stats = _common._compute_stats_from_entries(tail_entries, exists=True)
    if (
        stats.get("has_terminal_error")
        or stats.get("is_quota_error")
        or stats.get("is_rate_limit")
        or stats.get("last_canceled")
    ):
        return {}
    err_blob = " ".join(
        str(x) for x in (stats.get("last_error"), stats.get("last_planner_error")) if x
    )
    if err_blob and (
        _common.is_hard_quota_exhausted(err_blob)
        or _common.is_transient_rate_limit(err_blob)
    ):
        return {}

    prof = _common.load_threshold_profile(db_path)
    if _safe_int(stats.get("ctx"), default=0) >= prof["tier2"]:
        return {}

    last_planner: dict[str, Any] | None = None
    for obj in reversed(tail_entries):
        if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
            last_planner = obj
            break
    if _common.is_handoff_only_reply(last_planner):
        return {}

    latest_human_step, last_handoff_step = _scan_latest_user_and_handoff_steps(transcript_path)
    if last_handoff_step >= 0 and last_handoff_step > latest_human_step:
        return {}

    if stats.get("last_planner_called_ask_question") is True:
        return {}

    lineage_row: dict[str, Any] | None = None
    with contextlib.suppress(Exception):
        lineage_row = lineage_db.get_session_lineage(cid, db_path=db_path)
    model_name_hint = str(payload.get("modelName") or "")
    in_plan_mode, _ = _detect_in_plan_mode(
        tail_entries, transcript_path, model_name_hint, ctx_state, lineage_row
    )
    if in_plan_mode:
        return {}

    if _inspect_active_swarm(cid, artifact_dir):
        return {}

    last_step_val = _safe_int(stats.get("last_step"), default=latest_tail_step)
    if (
        ctx_state.get("last_stop_reason") == "USER_CANCELED"
        or ctx_state.get("last_stop_fully_idle") is False
    ):
        with contextlib.suppress(Exception):
            _update_ctx_state(
                ctx_state_path,
                {
                    "last_stop_reason": "NO_TOOL_CALL",
                    "last_stop_fully_idle": True,
                    "last_stop_step": last_step_val,
                    "last_stop_ts": time.time(),
                },
                strict=False,
            )

    # Gate 6: Dual Loop Cap (survives continuationActive=false quirk, P0-3 & P1-2)
    raw_exec_num = payload.get("executionNum")
    cont_active = bool(payload.get("continuationActive"))
    if raw_exec_num is None and cont_active:
        return {}

    exec_num = _safe_int(raw_exec_num, default=0)
    if exec_num >= MAX_STOP_EXECUTION_NUM_HARD:
        return {}

    prev_rev_raw = ctx_state.get("stall_continue_ledger_rev")
    prev_rev = (
        int(prev_rev_raw)
        if isinstance(prev_rev_raw, int) and not isinstance(prev_rev_raw, bool)
        else None
    )
    prev_user_step_raw = ctx_state.get("stall_continue_user_step")
    prev_user_step = (
        int(prev_user_step_raw)
        if isinstance(prev_user_step_raw, int) and not isinstance(prev_user_step_raw, bool)
        else None
    )
    total_in_gen = _safe_int(ctx_state.get("stall_continue_total_in_gen"), default=0)
    if total_in_gen >= MAX_STOP_CONTINUES_PER_GEN:
        return {}

    ledger_rev = _safe_int(ledger.get("revision"), default=1)
    ledger_progressed = prev_rev is not None and ledger_rev > prev_rev
    human_intervened = prev_user_step is not None and latest_human_step > prev_user_step
    effective_count = (
        0
        if (ledger_progressed or human_intervened)
        else _safe_int(ctx_state.get("stall_continue_count"), default=0)
    )
    if effective_count >= MAX_STOP_CONTINUES_NO_PROGRESS or (
        not ledger_progressed and exec_num >= MAX_STOP_CONTINUES_NO_PROGRESS
    ):
        return {}

    new_count = effective_count + 1
    new_total_in_gen = total_in_gen + 1
    now_ts = time.time()

    # Strict Pre-Continue Persist (P0-3): abort to '{}' on ANY write error
    try:
        _update_ctx_state(
            ctx_state_path,
            {
                "stall_continue_count": new_count,
                "stall_continue_ledger_rev": ledger_rev,
                "stall_continue_user_step": latest_human_step,
                "stall_continue_total_in_gen": new_total_in_gen,
                "stall_continue_last_ts": now_ts,
                "last_stop_reason": "NO_TOOL_CALL",
                "last_stop_fully_idle": True,
                "last_stop_step": last_step_val,
                "last_stop_ts": now_ts,
            },
            strict=True,
        )
    except Exception:
        return {}

    # Gate 7: Best-effort SQLite stall_state sync (bump_revision=False) + emit bounded continue
    with contextlib.suppress(Exception):
        lineage_db.update_task_ledger(
            root_lineage_id,
            stall_state_patch={
                "inner_stop_continues": new_count,
                "inner_last_rev": ledger_rev,
                "inner_last_cid": cid,
            },
            bump_revision=False,
            updated_by_cid=cid,
            db_path=db_path,
        )

    lang = _common.resolve_runtime_lang(db_path=db_path)
    unfinished_count = _safe_int(summary.get("unfinished_count"), default=actionable_count)
    active_item = summary.get("active_item") if isinstance(summary.get("active_item"), dict) else {}
    item_id = str(active_item.get("id") or ledger.get("current_item_id") or "next").strip()
    item_title = str(active_item.get("title") or "").strip()

    reason = _build_stop_continue_reason(
        attempt_k=new_count,
        max_k=MAX_STOP_CONTINUES_NO_PROGRESS,
        ledger_rev=ledger_rev,
        unfinished_count=unfinished_count,
        item_id=item_id,
        item_title=item_title,
        lang=lang,
    )
    return {
        "decision": "continue",
        "reason": reason,
    }


def _handle_pre_invocation(
    payload: dict[str, Any],
    cid: str,
    artifact_dir: pathlib.Path | None,
    transcript_path: pathlib.Path | None,
) -> dict[str, Any]:
    if artifact_dir is None:
        return {}

    scratch_dir = artifact_dir / "scratch"
    ctx_state_path = scratch_dir / "ctx_state.json"
    lang = _common.resolve_runtime_lang() if _common is not None else "en"
    is_zh = lang == "zh-CN"

    # Fast Path 1: committed handoff lock & user revisit routing
    lock_path = scratch_dir / "handed_off.lock"
    if lock_path.is_file():
        lock_data = _read_json_safe(lock_path)
        if lock_data:
            ctx_state_lock = _read_json_safe(ctx_state_path)
            if _is_lock_already_revisited(cid, lock_data, ctx_state_lock):
                _unlink_with_retry(lock_path)
            else:
                new_cid = str(lock_data.get("new_cid") or "").strip()
                default_title = "续篇会话" if is_zh else "Continuation Session"
                title = str(lock_data.get("title") or "").strip() or new_cid or default_title
                doc_path = str(lock_data.get("handoff_doc_path") or "").strip()
                orch_note = str(lock_data.get("orchestrator_plan_mode_note") or "").strip()
                committed_step = _safe_int(lock_data.get("committed_step_index"), default=-1)
                latest_user_step = _find_latest_user_step(transcript_path)
                link = _format_conv_link(title, new_cid, lang=lang)

                if latest_user_step <= committed_step:
                    if is_zh:
                        user_md = f"此会话已交接至 {link}，后台唤醒已自动拦截。"
                    else:
                        user_md = f"This session was already handed off to {link}; background wakeup automatically intercepted."
                    if orch_note:
                        user_md += f"\n\n> {orch_note}"
                    return {
                        "terminationBehavior": "terminate",
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {
                                        "user_markdown": user_md,
                                    },
                                }
                            }
                        ],
                    }

                # Explicit user revisit: mark DB revisited, persist state fallback, remove disk lock, allow
                if cid and lineage_db is not None:
                    with contextlib.suppress(Exception):
                        lineage_db.mark_lock_revisited(cid)
                _update_ctx_state(
                    ctx_state_path,
                    {
                        "revisited_at_step": latest_user_step,
                        "revisited_lock_request_id": str(lock_data.get("request_id") or ""),
                        "revisited_new_cid": new_cid,
                    },
                )
                _unlink_with_retry(lock_path)

                if is_zh:
                    doc_note = f"（交接文档：`{doc_path}`）" if doc_path else ""
                    revisit_msg = (
                        f"[旧代会话回访提醒] 此会话此前已交接至 {link}{doc_note}，"
                        "检测到用户在旧代会话发起了新消息，已标记为 revisited 并解除交接锁。"
                        "若用户是纯只读追问或咨询，请直接正常回答，并在回复中顺带一句提示此会话已交接至上述新会话；"
                        "仅在准备修改工作区文件或继续推进原任务前，先向用户明确确认，避免与续篇并发覆盖。"
                    )
                else:
                    doc_note = f" (handoff doc: `{doc_path}`)" if doc_path else ""
                    revisit_msg = (
                        f"[Previous-Generation Session Revisit Notice] This session was previously handed off to {link}{doc_note}. "
                        "A new user message was detected here, so the session has been marked as 'revisited' and unlocked. "
                        "For read-only questions or consultations, answer normally and briefly mention that active work continues in the session above; "
                        "explicitly confirm with the user before modifying workspace files or resuming the original task to avoid concurrent overwrites."
                    )
                return {
                    "terminationBehavior": "",
                    "injectSteps": [
                        {
                            "systemMessage": {
                                "systemMessage": revisit_msg,
                            }
                        }
                    ],
                }

    # Fast Path 2: zero-intrusion exemptions & <200KB size short-circuit
    if (scratch_dir / "monitor_role.flag").exists():
        return {}

    root_cid = str(payload.get("rootConversationId") or "").strip()
    if root_cid and cid and root_cid != cid:
        return {}

    prof = (
        _common.load_threshold_profile()
        if _common is not None
        else {
            "effective_limit": 512000,
            "tier1": 350000,
            "tier2": 420000,
            "min_bytes": _safe_int(os.environ.get("AGY_CTX_MIN_BYTES"), default=200000),
            "outer_threshold": 450000,
        }
    )
    min_bytes = prof["min_bytes"]
    if transcript_path is None:
        return {}
    try:
        st_size = transcript_path.stat().st_size
    except OSError:
        return {}
    if st_size < min_bytes:
        return {}

    ctx_state = _read_json_safe(ctx_state_path)
    if ctx_state.get("sandbox_blocked") is True or ctx_state.get("exempt") is True:
        return {}

    if "exempt" not in ctx_state or ctx_state.get("exempt") is None:
        if root_cid and cid and root_cid == cid:
            # Platform already confirmed this is a top-level root conversation
            ctx_state = _update_ctx_state(
                ctx_state_path,
                {"exempt": False, "exempt_reason": "root_cid_matches_self"},
            )
        else:
            msg_reason = _detect_exempt_via_messages(artifact_dir, cid)
            if msg_reason is not None:
                _update_ctx_state(
                    ctx_state_path,
                    {"exempt": True, "exempt_reason": msg_reason},
                )
                return {}

            is_exempt, head_reason = _classify_session_head(transcript_path)
            if is_exempt is True:
                _update_ctx_state(
                    ctx_state_path,
                    {"exempt": True, "exempt_reason": head_reason},
                )
                return {}
            if is_exempt is False:
                ctx_state = _update_ctx_state(
                    ctx_state_path,
                    {"exempt": False, "exempt_reason": head_reason},
                )
            else:
                # Transcript head empty or inconclusive: skip without caching exempt=False
                return {}

    if _common is None:
        return {}

    # Watermark calculation & bounded discrete reminders (512k default window, customizable via thresholds.json / AGY_CTX_*)
    l_eff = prof["effective_limit"]
    tier1 = prof["tier1"]
    tier2 = prof["tier2"]
    outer_threshold = prof["outer_threshold"]

    tail_entries = _common.read_tail_entries_fast(transcript_path, min_entries=30)
    ctx = 0
    last_planner_step = -1
    for obj in reversed(tail_entries):
        if obj.get("type") == "PLANNER_RESPONSE":
            inp = _safe_int(obj.get("input_tokens"), default=0)
            cache = _safe_int(obj.get("cache_read_tokens"), default=0)
            ctx = inp + cache
            last_planner_step = _safe_int(obj.get("step_index"), default=-1)
            break

    if ctx < tier1:
        return {}

    triggered_tier = 2 if ctx >= tier2 else 1
    if ctx_state.get(f"tier{triggered_tier}_reminded") is True:
        return {}

    lineage_row: dict[str, Any] | None = None
    if cid and lineage_db is not None:
        with contextlib.suppress(Exception):
            lineage_row = lineage_db.get_session_lineage(cid)

    model_name_hint = str(payload.get("modelName") or "")
    in_plan_mode, orch_detected = _detect_in_plan_mode(
        tail_entries, transcript_path, model_name_hint, ctx_state, lineage_row
    )
    active_workers = _inspect_active_swarm(cid, artifact_dir)

    now_ts = time.time()
    state_updates: dict[str, Any] = {
        "last_ctx": ctx,
        "last_planner_step": last_planner_step,
        "orchestrator_detected": orch_detected,
    }
    if triggered_tier == 1:
        state_updates["tier1_crossed_at"] = now_ts
    else:
        state_updates["tier2_crossed_at"] = now_ts
        state_updates["tier1_crossed_at"] = now_ts

    # Branch A: Pre-handoff blocking condition active (Swarm / in_plan_mode)
    # Kept strictly separate from tier{k}_reminded so formal cmd fires once after unblocking.
    if active_workers or in_plan_mode:
        need_swarm_alert = bool(active_workers) and not bool(
            ctx_state.get(f"tier{triggered_tier}_swarm_reminded")
        )
        need_plan_alert = bool(in_plan_mode) and not bool(
            ctx_state.get(f"tier{triggered_tier}_plan_reminded")
        )
        if not need_swarm_alert and not need_plan_alert:
            if ctx_state.get("orchestrator_detected") != orch_detected:
                _update_ctx_state(ctx_state_path, {"orchestrator_detected": orch_detected})
            return {}

        if active_workers:
            state_updates[f"tier{triggered_tier}_swarm_reminded"] = True
            if triggered_tier == 2:
                state_updates["tier1_swarm_reminded"] = True
        if in_plan_mode:
            state_updates[f"tier{triggered_tier}_plan_reminded"] = True
            if triggered_tier == 2:
                state_updates["tier1_plan_reminded"] = True

        _update_ctx_state(ctx_state_path, state_updates)
        prompt_text = _build_blocking_reminder_message(
            tier=triggered_tier,
            ctx=ctx,
            l_eff=l_eff,
            active_workers=active_workers,
            in_plan_mode=in_plan_mode,
            lang=lang,
        )
        answer_first = _detect_pre_invocation_answer_first(payload, tail_entries, lang=lang)
        if answer_first:
            prompt_text = f"{prompt_text}\n{answer_first}"
        return {
            "terminationBehavior": "",
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": prompt_text,
                    }
                }
            ],
        }

    # Branch B: Clear to hand off -> emit one-shot formal T1/T2 rollover prompt
    suggested_doc_path = _resolve_suggested_doc_path(cid, lineage_row)
    if triggered_tier == 1:
        state_updates["tier1_reminded"] = True
    else:
        state_updates["tier2_reminded"] = True
        state_updates["tier1_reminded"] = True

    _update_ctx_state(ctx_state_path, state_updates)
    prompt_text = _build_formal_reminder_message(
        tier=triggered_tier,
        ctx=ctx,
        l_eff=l_eff,
        tier1=tier1,
        tier2=tier2,
        suggested_doc_path=suggested_doc_path,
        outer_threshold=outer_threshold,
        lang=lang,
    )
    answer_first = _detect_pre_invocation_answer_first(payload, tail_entries, lang=lang)
    if answer_first:
        prompt_text = f"{prompt_text}\n{answer_first}"
    return {
        "terminationBehavior": "",
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": prompt_text,
                }
            }
        ],
    }


def main() -> dict[str, Any]:
    raw_bytes = sys.stdin.buffer.read()
    if not raw_bytes or not raw_bytes.strip():
        return {}
    raw_text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
    if not raw_text.strip():
        return {}
    payload = json.loads(raw_text)
    if not isinstance(payload, dict):
        return {}

    event = str(payload.get("hookEventName") or "").strip()
    if event not in ("PreInvocation", "PostInvocation", "Stop"):
        return {}

    cid = str(
        payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or ""
    ).strip()

    raw_transcript = str(payload.get("transcriptPath") or "").strip()
    transcript_path = pathlib.Path(raw_transcript) if raw_transcript else None
    artifact_dir = _resolve_artifact_dir(payload, cid, transcript_path)

    if transcript_path is None and artifact_dir is not None:
        transcript_path = artifact_dir / ".system_generated" / "logs" / "transcript.jsonl"

    if event == "PostInvocation":
        return _handle_post_invocation(cid, artifact_dir, transcript_path)
    if event == "Stop":
        return _handle_stop(payload, cid, artifact_dir, transcript_path)
    return _handle_pre_invocation(payload, cid, artifact_dir, transcript_path)


def _emit_json(obj: dict[str, Any]) -> None:
    try:
        encoded = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()
    except BaseException:
        try:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        except BaseException:
            pass


if __name__ == "__main__":
    result: dict[str, Any] = {}
    try:
        maybe = main()
        if isinstance(maybe, dict):
            result = maybe
    except BaseException:
        result = {}
    _emit_json(result)
    sys.exit(0)
