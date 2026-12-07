#!/usr/bin/env python3
"""Transactional inner-layer context rollover CLI for agy-context-handoff (C-Lite Phase 2).

Executed by the agent via run_command (which inherits ANTIGRAVITY_LS_ADDRESS / CSRF / PROJECT_ID).
Never invokes voice-call.ps1 or sleep 5. Pure Python 3 standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import pathlib
import re
import socket
import sys
import time
import urllib.error
import uuid
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import (
    DEFAULT_LANG,
    DEFAULT_MODEL_FALLBACK,
    RUNTIME_ANCHOR_BEGIN,
    RUNTIME_ANCHOR_END,
    VOICE_CLAUSE_DAYTIME_EN,
    VOICE_CLAUSE_DAYTIME_ZH,
    VOICE_CLAUSE_SILENT_EN,
    VOICE_CLAUSE_SILENT_ZH,
    TranscriptCache,
    analyze_model_evidence,
    atomic_write_text,
    call_conv_service,
    classify_voice_clause_mode,
    collect_breakpoint_fingerprint,
    detect_pending_user_turn,
    extract_opening_prompt,
    extract_structured_anchors,
    format_continuation_title,
    get_brain_root,
    get_voice_clause,
    inject_handoff_metadata_and_ancestors,
    inspect_swarm_and_subagents,
    load_threshold_profile,
    map_ui_model_name,
    mutate_state_atomic,
    normalize_voice_clause_for_lang,
    now_iso,
    read_entries_prefer_full,
    reconcile_execution_contract,
    reconcile_voice_clause,
    render_p0_pending_banner,
    render_runtime_anchor_block,
    render_step0_verification_clause,
    resolve_runtime_lang,
    save_state_atomic,
    validate_handoff_doc,
)
from lineage_db import (
    acquire_preparing_lease,
    commit_handoff,
    get_default_db_path,
    get_default_handoffs_dir,
    get_effective_voice_clause,
    get_lineage_ancestors,
    get_session_lineage,
    get_task_ledger,
    inspect_lock,
    mark_lock_aborted,
    mark_lock_created,
    resolve_root_lineage_id,
    update_task_ledger,
    write_handed_off_lock_file,
)

VOICE_CLAUSE_DAYTIME = VOICE_CLAUSE_DAYTIME_EN
VOICE_CLAUSE_SILENT = VOICE_CLAUSE_SILENT_EN
_HARD_ANCHOR_BLOCK_CAP = 4000
_FRESHNESS_WINDOW_SEC = 1800.0

ORCHESTRATOR_PLAN_MODE_NOTE_EN = (
    "Phase 0 Verification 4 Note: API CreateConversation preserves the Orchestrator model ID (no downgrade to flash), "
    "but does not automatically enable UI Plan mode; toggle Plan mode manually in the UI if two-phase Plan-Execute approval is required."
)
ORCHESTRATOR_PLAN_MODE_NOTE_ZH = (
    "Phase 0 验证 4 提示：API CreateConversation 保留了 Orchestrator 模型 ID（不会降级为 flash），"
    "但不会自动启用 UI Plan mode；若后续任务强依赖 Plan-Execute 双阶段协议，请在 UI 手动开启 Plan mode。"
)
ORCHESTRATOR_PLAN_MODE_NOTE = ORCHESTRATOR_PLAN_MODE_NOTE_EN


def _build_sandbox_instruction(outer_threshold: int, lang: str = DEFAULT_LANG) -> str:
    outer_k = max(1, int(round(outer_threshold / 1000.0)))
    if lang == "zh-CN":
        return f"严禁申请 BypassSandbox；请继续正常完成任务，后续由外层 {outer_k}k 监控自动兜底。"
    return (
        f"NEVER request BypassSandbox; continue completing the task normally—"
        f"the outer {outer_k}k monitor will handle rollover automatically."
    )


def _get_orchestrator_plan_mode_note(lang: str = DEFAULT_LANG) -> str:
    return ORCHESTRATOR_PLAN_MODE_NOTE_ZH if lang == "zh-CN" else ORCHESTRATOR_PLAN_MODE_NOTE_EN


def _get_orchestrator_continuation_banner(lang: str = DEFAULT_LANG) -> str:
    if lang == "zh-CN":
        return (
            "[Orchestrator 续建提示] 本续篇经 API CreateConversation 续建，保留 Orchestrator 模型 ID"
            "（不降级为 flash），但不会自动启用 UI Plan mode；若后续任务强依赖 Plan-Execute 双阶段审批流，"
            "请在向用户汇报时提醒其于 UI 手动开启 Plan mode。"
        )
    return (
        "[Orchestrator Continuation Note] Spawned via API CreateConversation: preserves the Orchestrator model ID "
        "(no downgrade to flash), but does not automatically enable UI Plan mode. "
        "Remind the user to toggle Plan mode manually in the UI if two-phase Plan-Execute approval is required."
    )


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_orchestrator_model(model: str | None) -> bool:
    return bool(model and "orchestrator" in model.lower())


def _reconcile_voice_clause(text: str, voice_clause: str) -> str:
    return reconcile_voice_clause(text, voice_clause)


def _detect_explicit_voice_mode(*texts: str | None) -> str | None:
    """Detect whether the model/user explicitly declared 'silent' or 'daytime' (English or Chinese)."""
    for raw in texts:
        mode = classify_voice_clause_mode(raw)
        if mode is not None:
            return mode
    return None


def _read_json_safe(path: pathlib.Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _mark_sandbox_blocked(ctx_state_path: pathlib.Path, detail: str) -> None:
    def _patch(state: dict[str, Any]) -> None:
        state["sandbox_blocked"] = True
        state["sandbox_blocked_detail"] = detail
        state["sandbox_blocked_at"] = now_iso()
        state["updated_at"] = now_iso()

    try:
        if ctx_state_path.is_file():
            mutate_state_atomic(ctx_state_path, _patch)
        else:
            state: dict[str, Any] = {}
            _patch(state)
            save_state_atomic(ctx_state_path, state)
    except Exception:
        with contextlib.suppress(Exception):
            state = _read_json_safe(ctx_state_path)
            _patch(state)
            save_state_atomic(ctx_state_path, state)


def _is_timeout_error(exc: Exception) -> bool:
    cause = exc.__cause__
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(cause, (TimeoutError, socket.timeout)):
        return True
    if isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, (TimeoutError, socket.timeout)):
        return True
    msg_low = str(exc).lower()
    return "timed out" in msg_low or "timeouterror" in msg_low or "timeout" in msg_low


def _is_deterministic_sandbox_error(exc: Exception) -> bool:
    """Return True ONLY for deterministic sandbox/refused errors (HTTP 403 / ConnectionRefused)."""
    if _is_timeout_error(exc):
        return False
    cause = exc.__cause__
    msg_low = str(exc).lower()
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 403
    if isinstance(cause, urllib.error.HTTPError):
        return cause.code == 403 or "not allowed for http" in msg_low
    if isinstance(exc, ConnectionRefusedError) or isinstance(cause, ConnectionRefusedError):
        return True
    if isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, ConnectionRefusedError):
        return True
    return any(
        needle in msg_low
        for needle in (
            "terminal_sandbox_blocked",
            "http 403",
            "not allowed for http",
            "connectionrefused",
            "connection refused",
            "actively refused",
            "积极拒绝",
            "winerror 10061",
            "errno 111",
        )
    )


def _is_http_404_error(exc: Exception) -> bool:
    cause = exc.__cause__
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
        return True
    if isinstance(cause, urllib.error.HTTPError) and cause.code == 404:
        return True
    return "HTTP 404 " in str(exc)


def _call_commit_handoff_compat(
    old_cid: str,
    new_cid: str,
    request_id: str,
    *,
    orchestrator_plan_mode_note: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    try:
        params = inspect.signature(commit_handoff).parameters
        if "orchestrator_plan_mode_note" in params:
            kwargs["orchestrator_plan_mode_note"] = orchestrator_plan_mode_note
    except (TypeError, ValueError):
        pass
    return commit_handoff(old_cid, new_cid, request_id, **kwargs)


def _call_write_lock_compat(
    old_cid: str,
    new_cid: str,
    *,
    orchestrator_plan_mode_note: str | None = None,
    **kwargs: Any,
) -> str | None:
    try:
        params = inspect.signature(write_handed_off_lock_file).parameters
        if "orchestrator_plan_mode_note" in params:
            kwargs["orchestrator_plan_mode_note"] = orchestrator_plan_mode_note
    except (TypeError, ValueError):
        pass
    return write_handed_off_lock_file(old_cid, new_cid, **kwargs)


def _detect_child_via_messages(conv_dir: pathlib.Path, cid: str) -> str | None:
    messages_dir = conv_dir / ".system_generated" / "messages"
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


def _resolve_parent_orchestrator(
    lin: dict[str, Any] | None,
    db_path: pathlib.Path,
) -> bool | None:
    if not lin:
        return None
    if lin.get("orchestrator_enabled"):
        return True
    parent_cid = lin.get("parent_cid")
    if parent_cid:
        try:
            parent_lin = get_session_lineage(str(parent_cid), db_path=db_path)
            if parent_lin and parent_lin.get("orchestrator_enabled"):
                return True
        except Exception:
            pass
    return False


def _extract_root_anchor_text(anchors_res: Any) -> str | None:
    if isinstance(anchors_res, str):
        return anchors_res.strip() or None
    if not isinstance(anchors_res, dict):
        return None
    for key in ("root_anchor_text", "root_anchor", "gen0_anchor"):
        val = anchors_res.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            txt = val.get("text") or val.get("content")
            if isinstance(txt, str) and txt.strip():
                return txt.strip()
    return None


def _extract_recent_directives(anchors_res: Any) -> list[Any]:
    if not isinstance(anchors_res, dict):
        return []
    for key in ("recent_directives", "recent_inputs", "recent_anchors", "recent_instructions", "recent"):
        val = anchors_res.get(key)
        if isinstance(val, list):
            return val
    return []


def _format_anchor_entry(item: Any, lang: str = DEFAULT_LANG) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        step = item.get("step_index")
        text = str(item.get("text") or item.get("content") or "").strip()
        overflow = item.get("overflow_path") or item.get("overflow_file")
        prefix = f"[step {step}] " if step is not None else ""
        if overflow and str(overflow) not in text:
            suffix = (
                f" (完整原文已转存: {overflow})"
                if lang == "zh-CN"
                else f" (full text saved: {overflow})"
            )
        else:
            suffix = ""
        return f"{prefix}{text}{suffix}".strip()
    return str(item).strip()


def _build_anchor_header_lines(
    *,
    root_lineage_id: str,
    generation: int,
    canonical_doc: pathlib.Path,
    voice_clause: str,
    search_cli_path: str,
    lang: str = DEFAULT_LANG,
) -> list[str]:
    if lang == "zh-CN":
        search_cmd = f'python -X utf8 "{search_cli_path}" search --doc "{canonical_doc}" --query "<关键词>"'
        return [
            RUNTIME_ANCHOR_BEGIN,
            f"- 血缘链 ID：`{root_lineage_id}`（第 {generation} 代 -> 第 {generation + 1} 代）",
            f"- 交接文档：`{canonical_doc}`",
            f"- 语音与运行约束：{voice_clause}",
            f"- 跨代日志按需回查：`{search_cmd}`",
        ]
    search_cmd = f'python -X utf8 "{search_cli_path}" search --doc "{canonical_doc}" --query "<keyword>"'
    return [
        RUNTIME_ANCHOR_BEGIN,
        f"- Lineage ID: `{root_lineage_id}` (Gen {generation} -> Gen {generation + 1})",
        f"- Handoff Document: `{canonical_doc}`",
        f"- Voice & Runtime Policy: {voice_clause}",
        f"- Cross-Generation Transcript Search: `{search_cmd}`",
    ]


def _format_runtime_anchor_block(
    anchors_res: Any,
    *,
    root_lineage_id: str,
    generation: int,
    canonical_doc: pathlib.Path,
    voice_clause: str,
    search_cli_path: str,
    root_anchor_fallback: str | None = None,
    ledger: dict[str, Any] | None = None,
    breakpoint_fp: dict[str, Any] | None = None,
    task_ledger_cli_path: str | None = None,
    hard_cap: int = _HARD_ANCHOR_BLOCK_CAP,
    lang: str = DEFAULT_LANG,
) -> str:
    header_lines = _build_anchor_header_lines(
        root_lineage_id=root_lineage_id,
        generation=generation,
        canonical_doc=canonical_doc,
        voice_clause=voice_clause,
        search_cli_path=search_cli_path,
        lang=lang,
    )
    root_text = _extract_root_anchor_text(anchors_res) or (
        root_anchor_fallback.strip() if root_anchor_fallback else None
    )
    recent_items = _extract_recent_directives(anchors_res)
    return render_runtime_anchor_block(
        header_lines=header_lines,
        root_anchor=root_text,
        recent_directives=recent_items,
        ledger=ledger,
        breakpoint_fp=breakpoint_fp,
        task_ledger_cli_path=task_ledger_cli_path,
        hard_cap=hard_cap,
        lang=lang,
    )


def _paths_equal(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def _compute_ctx_and_last_step(
    self_cid: str,
    brain_root: pathlib.Path,
    full_entries: list[dict[str, Any]],
) -> tuple[int, int]:
    tr = TranscriptCache().read_stats(self_cid, brain_root)
    ctx = _safe_int(tr.get("ctx"), default=0)
    last_step = _safe_int(tr.get("last_step"), default=-1)
    if full_entries:
        full_last_step = max(_safe_int(e.get("step_index"), default=-1) for e in full_entries)
        last_step = max(last_step, full_last_step)
        if ctx <= 0:
            for obj in reversed(full_entries):
                if obj.get("type") == "PLANNER_RESPONSE":
                    inp = _safe_int(obj.get("input_tokens"), default=0)
                    cache = _safe_int(obj.get("cache_read_tokens"), default=0)
                    ctx = inp + cache
                    break
    return ctx, last_step


def _handle_already_committed(
    self_cid: str,
    lock_row: dict[str, Any],
    *,
    brain_root: pathlib.Path,
    db_path: pathlib.Path,
    fallback_root_id: str,
    fallback_gen: int,
    fallback_doc: str | None,
    fallback_title: str,
    fallback_step: int,
    model_mapping_warning: str | None = None,
    lang: str = DEFAULT_LANG,
) -> int:
    committed_new_cid = str(lock_row.get("new_cid") or "")
    committed_lin = get_session_lineage(committed_new_cid, db_path=db_path) if committed_new_cid else None
    eff_root_id = str((committed_lin.get("root_lineage_id") if committed_lin else None) or fallback_root_id)
    eff_gen = _safe_int(committed_lin.get("generation") if committed_lin else None, default=fallback_gen)
    eff_orch = bool(committed_lin.get("orchestrator_enabled")) if committed_lin else False
    eff_title = fallback_title
    orch_note = _get_orchestrator_plan_mode_note(lang) if eff_orch else None
    if committed_new_cid:
        with contextlib.suppress(Exception):
            conv_new = call_conv_service("GetConversation", {"conversationId": committed_new_cid}, timeout=5)
            t = str(conv_new.get("annotations", {}).get("title") or "").strip()
            if t:
                eff_title = t
        with contextlib.suppress(Exception):
            _call_write_lock_compat(
                self_cid,
                committed_new_cid,
                brain_root=brain_root,
                request_id=str(lock_row.get("request_id") or ""),
                root_lineage_id=eff_root_id,
                generation=eff_gen,
                new_title=eff_title,
                handoff_doc_path=str(lock_row.get("doc_path") or fallback_doc or ""),
                handoff_initiator=str(lock_row.get("initiator") or "inner"),
                committed_step_index=_safe_int(lock_row.get("committed_step_index"), default=fallback_step),
                orchestrator_plan_mode_note=orch_note,
            )

    out_already: dict[str, Any] = {
        "ok": True,
        "status": "already_committed",
        "already_committed": True,
        "old_cid": self_cid,
        "new_cid": committed_new_cid,
        "root_lineage_id": eff_root_id,
        "generation": eff_gen,
        "lang": lang,
    }
    if model_mapping_warning:
        out_already["model_mapping_warning"] = model_mapping_warning
    _emit(out_already)
    return 0


def _finish_created_recovery(
    self_cid: str,
    lock_row: dict[str, Any],
    *,
    args: argparse.Namespace,
    self_conv: dict[str, Any],
    brain_root: pathlib.Path,
    db_path: pathlib.Path,
    search_cli_path: str,
    model_mapping_warning: str | None = None,
    lang: str = DEFAULT_LANG,
) -> int:
    """Crash recovery for state == 'created': strictly skip Step 3b/5 and never overwrite canonical_doc."""
    is_zh = lang == "zh-CN"
    new_cid = str(lock_row.get("new_cid") or "")
    effective_req_id = str(lock_row.get("request_id") or "")
    effective_initiator = str(lock_row.get("initiator") or "inner")
    recovered_doc = str(lock_row.get("doc_path") or args.doc)

    meta = self_conv.get("metadata", {}) if isinstance(self_conv, dict) else {}
    ann = self_conv.get("annotations", {}) if isinstance(self_conv, dict) else {}
    st = self_conv.get("state", {}) if isinstance(self_conv, dict) else {}

    lin = get_session_lineage(self_cid, db_path=db_path)
    root_lineage_id = (lin.get("root_lineage_id") if lin else None) or self_cid
    current_gen = max(1, _safe_int(lin.get("generation") if lin else None, default=1))
    next_gen = current_gen + 1

    raw_base_title = str(ann.get("title") or "").strip() or str(st.get("summary") or "")[:40].strip() or self_cid[:8]
    title = (args.title or "").strip() or format_continuation_title(
        raw_base_title, next_gen, lang=lang, fallback=self_cid[:8]
    )

    try:
        existing_conv = call_conv_service("GetConversation", {"conversationId": new_cid}, timeout=15)
        rec_title = str(existing_conv.get("annotations", {}).get("title") or "").strip()
        if rec_title:
            title = rec_title
        rec_proj = str(existing_conv.get("metadata", {}).get("projectId") or "").strip()
        rec_model = str(existing_conv.get("metadata", {}).get("model") or "").strip()
    except Exception as exc:
        if _is_http_404_error(exc):
            detail_404 = (
                f"已创建待提交的续篇会话 {new_cid} 返回 HTTP 404（可能已被删除），拒绝提交；请人工核实并清理锁记录。"
                if is_zh
                else f"Pre-created continuation session {new_cid} returned HTTP 404 (possibly deleted); refusing to commit. Inspect and clear the lock manually."
            )
            _emit({
                "ok": False,
                "reason": "created_conversation_not_found_404",
                "error": "created_conversation_not_found_404",
                "old_cid": self_cid,
                "new_cid": new_cid,
                "detail": detail_404,
            })
            return 2
        _emit({
            "ok": False,
            "reason": "recovery_get_conversation_failed",
            "detail": str(exc),
        })
        return 2

    project_id = (
        (args.project_id or "").strip()
        or rec_proj
        or str(meta.get("projectId") or "").strip()
        or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    )
    full_entries = read_entries_prefer_full(self_cid, brain_root)
    _, last_step = _compute_ctx_and_last_step(self_cid, brain_root, full_entries)
    parent_orch = _resolve_parent_orchestrator(lin, db_path)
    model_ev = analyze_model_evidence(
        full_entries,
        state_model=(lin.get("model_requested") if lin else None),
        parent_orchestrator=parent_orch,
    )
    model = (
        (args.model or "").strip()
        or rec_model
        or str(model_ev.get("inferred_model") or DEFAULT_MODEL_FALLBACK)
    )
    orch_enabled = bool(model_ev.get("orchestrator_enabled")) or _is_orchestrator_model(model)
    orch_plan_note = _get_orchestrator_plan_mode_note(lang) if orch_enabled else None
    voice_clause = (
        normalize_voice_clause_for_lang(get_effective_voice_clause(self_cid, db_path=db_path), lang)
        or get_voice_clause(False, lang)
    )
    effective_root_anchor = lin.get("root_anchor_text") if lin else None

    pin_results: dict[str, Any] = {}
    if not args.no_pin_switch:
        try:
            call_conv_service(
                "UpdateConversation",
                {"conversationId": new_cid, "annotations": {"pinned": True}},
                timeout=15,
            )
            pin_results["new_pinned"] = True
        except Exception as exc:
            pin_results["new_pinned_err"] = str(exc)
        try:
            call_conv_service(
                "UpdateConversation",
                {"conversationId": self_cid, "annotations": {"pinned": False}},
                timeout=15,
            )
            pin_results["old_unpinned"] = True
        except Exception as exc:
            pin_results["old_unpinned_err"] = str(exc)

    try:
        commit_res = _call_commit_handoff_compat(
            self_cid,
            new_cid,
            effective_req_id,
            root_lineage_id=root_lineage_id,
            generation=next_gen,
            project_id=project_id,
            role="workspace",
            model_requested=model,
            orchestrator_enabled=orch_enabled,
            root_anchor_text=effective_root_anchor,
            voice_clause=voice_clause,
            handoff_doc_path=recovered_doc,
            handoff_initiator=effective_initiator,
            committed_step_index=last_step,
            brain_root=brain_root,
            new_title=title,
            orchestrator_plan_mode_note=orch_plan_note,
            db_path=db_path,
        )
    except Exception as exc:
        _emit({
            "ok": False,
            "reason": "commit_handoff_failed",
            "old_cid": self_cid,
            "new_cid": new_cid,
            "detail": str(exc),
        })
        return 2

    out: dict[str, Any] = {
        "ok": True,
        "old_cid": self_cid,
        "new_cid": new_cid,
        "root_lineage_id": root_lineage_id,
        "generation": next_gen,
        "project_id": project_id,
        "model": model,
        "model_source": "created_recovery",
        "orchestrator_enabled": orch_enabled,
        "title": title,
        "lang": lang,
        "request_id": effective_req_id,
        "handoff_initiator": effective_initiator,
        "canonical_doc": recovered_doc,
        "voice_clause": voice_clause,
        "search_cli_path": search_cli_path,
        "committed_step_index": last_step,
        "recovered_from_created": True,
        "pin_results": pin_results,
        "commit": commit_res,
    }
    if orch_plan_note:
        out["orchestrator_plan_mode_note"] = orch_plan_note
    if model_mapping_warning:
        out["model_mapping_warning"] = model_mapping_warning
    _emit(out)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Transactional inner-layer context rollover CLI for agy-context-handoff (C-Lite)."
    )
    ap.add_argument("--doc", required=True, help="Path to 6-section handoff markdown document")
    ap.add_argument("--cid", help="Current conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")
    ap.add_argument("--project-id", help="Project ID override (defaults to GetConversation or ANTIGRAVITY_PROJECT_ID)")
    ap.add_argument("--prompt-file", help="Optional opening prompt text file for the new session")
    ap.add_argument("--title", help="Optional custom title for the new session")
    ap.add_argument("--model", help="Optional explicit API model ID override")
    ap.add_argument("--ui-model", help="Optional readable UI model label override")
    ap.add_argument(
        "--voice-mode",
        choices=["daytime", "silent"],
        help="Explicit voice mode override for continuation session (daytime or silent)",
    )
    ap.add_argument(
        "--lang",
        help="Runtime prompt/output language (en or zh-CN; overrides AGY_CTX_LANG and thresholds.json)",
    )
    ap.add_argument("--force-manual", action="store_true", help="Bypass min context floor (<220k) for manual handoff")
    ap.add_argument(
        "--allow-branch",
        action="store_true",
        help="Explicitly allow spawning a new branch from a revisited (previously handed-off) session",
    )
    ap.add_argument("--no-pin-switch", action="store_true", help="Skip bidirectional UpdateConversation pin switch")
    ap.add_argument("--db", help="Optional path to lineage.sqlite")
    ap.add_argument("--handoffs-dir", help="Optional canonical handoffs directory")
    ap.add_argument("--brain-root", help="Optional Antigravity brain root directory")
    ap.add_argument(
        "--cwd",
        help="Optional workspace working directory for read-only breakpoint fingerprint (defaults to current working directory)",
    )
    args = ap.parse_args()

    brain_root = pathlib.Path(args.brain_root) if args.brain_root else get_brain_root()
    db_path = pathlib.Path(args.db) if args.db else get_default_db_path()
    handoffs_dir = pathlib.Path(args.handoffs_dir) if args.handoffs_dir else get_default_handoffs_dir()
    effective_cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path(os.getcwd())
    lang = resolve_runtime_lang(args.lang, db_path=db_path)
    is_zh = lang == "zh-CN"
    self_cid = (args.cid or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if not self_cid:
        _emit({
            "ok": False,
            "reason": "missing_cid",
            "detail": "Missing --cid and ANTIGRAVITY_CONVERSATION_ID",
        })
        return 2

    conv_dir = brain_root / self_cid
    scratch_dir = conv_dir / "scratch"
    ctx_state_path = scratch_dir / "ctx_state.json"
    search_cli_path = str(pathlib.Path(__file__).resolve().parent / "search_lineage.py")
    task_ledger_cli_path = str(pathlib.Path(__file__).resolve().parent / "task_ledger.py")
    threshold_prof = load_threshold_profile(db_path)
    sandbox_instruction = _build_sandbox_instruction(threshold_prof["outer_threshold"], lang=lang)

    # =========================================================================
    # Step 1: Sandbox / LS connectivity probe (splits deterministic block vs transient timeout)
    # =========================================================================
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        detail = "Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN"
        _mark_sandbox_blocked(ctx_state_path, detail)
        _emit({
            "ok": False,
            "degraded_to_outer": True,
            "reason": "sandbox_or_ls_unreachable",
            "detail": detail,
            "instruction": sandbox_instruction,
        })
        return 0

    self_conv: dict[str, Any] | None = None
    try:
        self_conv = call_conv_service("GetConversation", {"conversationId": self_cid}, timeout=1.0)
    except Exception as exc1:
        if _is_timeout_error(exc1):
            # P0-2: retry once with 3.0s (clears Windows ~2.06s loopback WSAECONNREFUSED SYN retry);
            # deterministic 403/ConnectionRefused marks sandbox_blocked, while true >3s timeout never locks sandbox_blocked
            try:
                self_conv = call_conv_service("GetConversation", {"conversationId": self_cid}, timeout=3.0)
            except Exception as exc2:
                if _is_deterministic_sandbox_error(exc2):
                    detail = str(exc2)
                    _mark_sandbox_blocked(ctx_state_path, detail)
                    _emit({
                        "ok": False,
                        "degraded_to_outer": True,
                        "reason": "sandbox_or_ls_unreachable",
                        "detail": detail,
                        "instruction": sandbox_instruction,
                    })
                    return 0
                if _is_timeout_error(exc2):
                    _emit({
                        "ok": False,
                        "reason": "ls_probe_timeout",
                        "retryable": True,
                        "detail": str(exc2),
                    })
                    return 1
                _emit({
                    "ok": False,
                    "reason": "get_conversation_failed",
                    "detail": str(exc2),
                })
                return 2
        elif _is_deterministic_sandbox_error(exc1):
            detail = str(exc1)
            _mark_sandbox_blocked(ctx_state_path, detail)
            _emit({
                "ok": False,
                "degraded_to_outer": True,
                "reason": "sandbox_or_ls_unreachable",
                "detail": detail,
                "instruction": sandbox_instruction,
            })
            return 0
        else:
            _emit({
                "ok": False,
                "reason": "get_conversation_failed",
                "detail": str(exc1),
            })
            return 2

    assert self_conv is not None
    meta = self_conv.get("metadata", {}) if isinstance(self_conv, dict) else {}
    ann = self_conv.get("annotations", {}) if isinstance(self_conv, dict) else {}
    st = self_conv.get("state", {}) if isinstance(self_conv, dict) else {}

    # =========================================================================
    # Early idempotency check (P0-3 & P1-6): committed / created recover cleanly
    # BEFORE doc freshness or --prompt-file checks, and NEVER overwrite canonical_doc
    # =========================================================================
    pre_lock = inspect_lock(self_cid, db_path=db_path)
    if pre_lock is not None:
        pre_state = pre_lock.get("state")
        if pre_state == "committed":
            pre_lin = get_session_lineage(self_cid, db_path=db_path)
            fb_root = (pre_lin.get("root_lineage_id") if pre_lin else None) or self_cid
            fb_gen = max(1, _safe_int(pre_lin.get("generation") if pre_lin else None, default=1)) + 1
            fb_title = str(ann.get("title") or self_cid[:8])
            return _handle_already_committed(
                self_cid,
                pre_lock,
                brain_root=brain_root,
                db_path=db_path,
                fallback_root_id=fb_root,
                fallback_gen=fb_gen,
                fallback_doc=args.doc,
                fallback_title=fb_title,
                fallback_step=-1,
                lang=lang,
            )
        if pre_state == "created" and pre_lock.get("new_cid"):
            return _finish_created_recovery(
                self_cid,
                pre_lock,
                args=args,
                self_conv=self_conv,
                brain_root=brain_root,
                db_path=db_path,
                search_cli_path=search_cli_path,
                lang=lang,
            )
        if pre_state == "revisited" and not args.allow_branch:
            _emit({
                "ok": False,
                "reason": "revisited_session_branch_forbidden",
                "cid": self_cid,
                "previous_new_cid": pre_lock.get("new_cid"),
                "detail": (
                    "当前旧会话先前已交接并处于人工回访（revisited）状态，默认禁止再次内层换窗以免并发分叉改写同一工作区；"
                    "如用户明确要求从旧代另开分支，请显式传入 --allow-branch。"
                    if is_zh
                    else "This previously handed-off session is in 'revisited' state; inner rollover is blocked by default to avoid concurrent workspace divergence. Pass --allow-branch explicitly if the user wants to fork a new branch."
                ),
            })
            return 2

    # =========================================================================
    # Step 2: Hard pre-flight gates (reject with JSON + rc=2)
    # =========================================================================
    # 2a. Child / monitor session rejection
    conv_root_cid = str(meta.get("rootConversationId") or "").strip()
    if conv_root_cid and conv_root_cid != self_cid:
        _emit({
            "ok": False,
            "reason": "child_session_forbidden",
            "cid": self_cid,
            "root_conversation_id": conv_root_cid,
            "detail": (
                "子会话不允许执行内层换窗，请直接完成分配任务并向父会话/协调器汇报。"
                if is_zh
                else "Child/subagent sessions are not allowed to trigger inner context rollover; finish your assigned task and report back to the parent/coordinator."
            ),
        })
        return 2

    if (scratch_dir / "monitor_role.flag").exists():
        _emit({
            "ok": False,
            "reason": "monitor_session_forbidden",
            "cid": self_cid,
            "detail": (
                "当前会话为外层监控会话（monitor_role.flag），请走 SELF_THRESHOLD 监控自续命流程。"
                if is_zh
                else "This session is an outer handoff monitor (monitor_role.flag); use the SELF_THRESHOLD monitor self-handoff flow instead."
            ),
        })
        return 2

    msg_child_reason = _detect_child_via_messages(conv_dir, self_cid)
    if msg_child_reason is not None:
        _emit({
            "ok": False,
            "reason": "child_session_forbidden",
            "cid": self_cid,
            "detected_via": msg_child_reason,
            "detail": (
                "检测到当前会话由 swarm/invoke_subagent 派生，子会话禁止执行内层换窗。"
                if is_zh
                else "Detected a child session spawned by swarm/invoke_subagent; inner context rollover is forbidden for child sessions."
            ),
        })
        return 2

    full_entries = read_entries_prefer_full(self_cid, brain_root)
    ctx, last_step = _compute_ctx_and_last_step(self_cid, brain_root, full_entries)

    # 2b. Minimum context floor (avoid burning prompt cache on tiny sessions)
    min_floor = threshold_prof["min_floor"]
    if ctx < min_floor and not args.force_manual:
        _emit({
            "ok": False,
            "reason": "below_min_ctx_floor",
            "cid": self_cid,
            "ctx": ctx,
            "min_floor": min_floor,
            "detail": (
                f"当前上下文 {ctx} 低于最小换窗下限 {min_floor}，过早换窗会损耗前缀缓存；"
                "若用户明确要求立即换窗，请传 --force-manual。"
                if is_zh
                else f"Current context ({ctx} tokens) is below the minimum rollover floor ({min_floor}); rolling over early degrades prompt cache. Pass --force-manual if the user explicitly requested an immediate handoff."
            ),
        })
        return 2

    # 2c. Active Swarm / running invoke_subagent guard
    swarm_info = inspect_swarm_and_subagents(self_cid, brain_root, check_subagent_rpc=True)
    active_swarm = swarm_info.get("active_swarm_workers") or []
    active_subagents = swarm_info.get("active_subagents") or []
    if active_swarm or active_subagents:
        _emit({
            "ok": False,
            "reason": "active_swarm_or_subagents",
            "cid": self_cid,
            "active_swarm_workers": active_swarm,
            "active_subagents": active_subagents,
            "detail": (
                "检测到活跃未 kill 的 Swarm Worker 或运行中的子代理，严禁换窗；请先收束并结束全部成员后再试。"
                if is_zh
                else "Active un-killed Swarm workers or running subagents detected; wrap up and terminate all of them before rolling over."
            ),
        })
        return 2

    # 2d. Orchestrator read-only Plan mode guard
    lin = get_session_lineage(self_cid, db_path=db_path)
    parent_orch = _resolve_parent_orchestrator(lin, db_path)
    state_model_hint = lin.get("model_requested") if lin else None
    model_ev = analyze_model_evidence(
        full_entries,
        state_model=state_model_hint,
        parent_orchestrator=parent_orch,
    )
    if model_ev.get("in_plan_mode") is True:
        _emit({
            "ok": False,
            "reason": "in_plan_mode_forbidden",
            "cid": self_cid,
            "model_evidence": model_ev,
            "detail": (
                "当前处于 Orchestrator 只读规划轮（in_plan_mode=True），请先调用 exit_plan_mode 进入执行轮后再写交接文档并换窗。"
                if is_zh
                else "Currently in an Orchestrator read-only Plan turn (in_plan_mode=True); call exit_plan_mode to enter execution mode before writing the handoff doc and rolling over."
            ),
        })
        return 2

    # =========================================================================
    # Step 3a: Validate 6-section handoff doc + relaxed freshness BEFORE taking lock
    # =========================================================================
    doc_path = pathlib.Path(args.doc)
    if not doc_path.is_file() or doc_path.stat().st_size == 0:
        _emit({
            "ok": False,
            "reason": "handoff_doc_missing_or_empty",
            "doc": str(doc_path),
            "detail": (
                f"交接文档不存在或为空：{doc_path}"
                if is_zh
                else f"Handoff document does not exist or is empty: {doc_path}"
            ),
        })
        return 2

    ctx_state = _read_json_safe(ctx_state_path)
    now_ts = time.time()
    if args.force_manual:
        min_mtime = now_ts - _FRESHNESS_WINDOW_SEC
    else:
        t1_ts = ctx_state.get("tier1_crossed_at")
        if isinstance(t1_ts, (int, float)) and not isinstance(t1_ts, bool):
            min_mtime = max(now_ts - _FRESHNESS_WINDOW_SEC, float(t1_ts) - 5.0)
        else:
            min_mtime = now_ts - _FRESHNESS_WINDOW_SEC

    doc_validation = validate_handoff_doc(
        doc_path,
        min_mtime=min_mtime,
        expected_from_cid=self_cid,
        require_six_sections=False,
    )
    sections_found = list(doc_validation.get("sections_found") or [])
    missing_sections = list(doc_validation.get("missing_sections") or [])
    doc_errors = list(doc_validation.get("errors") or [])
    if not doc_validation.get("valid") or len(sections_found) < 4:
        if len(sections_found) < 4:
            doc_errors.append(f"insufficient_sections:{len(sections_found)}<4")
        _emit({
            "ok": False,
            "reason": "invalid_handoff_doc",
            "doc": str(doc_path),
            "min_mtime": min_mtime,
            "sections_found": sections_found,
            "missing_sections": missing_sections,
            "errors": doc_errors,
            "validation": doc_validation,
            "detail": (
                "交接文档未通过宽松六项规范（至少须命中 4/6 节）或新鲜度校验，请补齐缺失章节并重新保存后再调用换窗器。"
                if is_zh
                else "Handoff document failed the 6-section specification (must match at least 4/6 sections) or freshness check; fill in the missing sections, re-save, and retry."
            ),
        })
        return 2

    warnings: list[str] = []
    if 4 <= len(sections_found) < 6:
        warnings.append(f"partial_six_sections:found={sections_found},missing={missing_sections}")

    # Resolve lineage coordinates, project_id, model, and canonical archive path
    root_lineage_id = (
        (lin.get("root_lineage_id") if lin else None)
        or resolve_root_lineage_id(self_cid, db_path=db_path)
        or self_cid
    )
    current_gen = max(1, _safe_int(lin.get("generation") if lin else None, default=1))
    next_gen = current_gen + 1
    canonical_doc = handoffs_dir / root_lineage_id / f"gen{current_gen}.md"

    project_id = (
        (args.project_id or "").strip()
        or str(meta.get("projectId") or "").strip()
        or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    )
    if not project_id:
        _emit({
            "ok": False,
            "reason": "missing_project_id",
            "cid": self_cid,
            "detail": (
                "无法解析 projectId（未在 --project-id、GetConversation.metadata.projectId 或 ANTIGRAVITY_PROJECT_ID 中找到）。"
                if is_zh
                else "Unable to resolve projectId (not found in --project-id, GetConversation.metadata.projectId, or ANTIGRAVITY_PROJECT_ID)."
            ),
        })
        return 2

    # Bidirectional model resolution (--model > --ui-model [warn on unknown] > analyze_model_evidence)
    model_mapping_warning: str | None = None
    if args.model:
        model = args.model.strip()
        model_source = "cli"
        orch_enabled = _is_orchestrator_model(model)
    elif args.ui_model:
        mapped = map_ui_model_name(args.ui_model)
        if mapped:
            model = mapped
            model_source = "ui_model"
            orch_enabled = _is_orchestrator_model(model)
        else:
            model_mapping_warning = (
                f"Could not map --ui-model {args.ui_model!r}; falling back to analyze_model_evidence"
            )
            model = str(model_ev.get("inferred_model") or DEFAULT_MODEL_FALLBACK)
            model_source = str(model_ev.get("inference_reason") or "evidence_fallback")
            orch_enabled = bool(model_ev.get("orchestrator_enabled")) or _is_orchestrator_model(model)
    else:
        model = str(model_ev.get("inferred_model") or DEFAULT_MODEL_FALLBACK)
        model_source = str(model_ev.get("inference_reason") or "evidence_fallback")
        orch_enabled = bool(model_ev.get("orchestrator_enabled")) or _is_orchestrator_model(model)

    raw_base_title = str(ann.get("title") or "").strip() or str(st.get("summary") or "")[:40].strip() or self_cid[:8]
    title = (args.title or "").strip() or format_continuation_title(
        raw_base_title, next_gen, lang=lang, fallback=self_cid[:8]
    )

    # =========================================================================
    # Step 4: 3-phase SQLite CAS lease lock (initiator="inner")
    # =========================================================================
    req_id = f"hreq_{uuid.uuid4().hex[:8]}"
    acquired, lock_row = acquire_preparing_lease(
        self_cid,
        initiator="inner",
        request_id=req_id,
        doc_path=str(canonical_doc),
        db_path=db_path,
    )

    if not acquired:
        lock_state = lock_row.get("state")
        if lock_state == "committed":
            return _handle_already_committed(
                self_cid,
                lock_row,
                brain_root=brain_root,
                db_path=db_path,
                fallback_root_id=root_lineage_id,
                fallback_gen=next_gen,
                fallback_doc=str(canonical_doc),
                fallback_title=title,
                fallback_step=last_step,
                model_mapping_warning=model_mapping_warning,
                lang=lang,
            )
        if lock_state == "created" and lock_row.get("new_cid"):
            return _finish_created_recovery(
                self_cid,
                lock_row,
                args=args,
                self_conv=self_conv,
                brain_root=brain_root,
                db_path=db_path,
                search_cli_path=search_cli_path,
                model_mapping_warning=model_mapping_warning,
                lang=lang,
            )
        _emit({
            "ok": False,
            "reason": "lock_busy",
            "error": "lock_busy",
            "lock_busy": True,
            "old_cid": self_cid,
            "lock": lock_row,
            "detail": (
                f"当前会话存在活跃交接锁（state={lock_state}，initiator={lock_row.get('initiator')}），拒绝并发双开。"
                if is_zh
                else f"Active handoff lock exists for this session (state={lock_state}, initiator={lock_row.get('initiator')}); refusing concurrent rollover."
            ),
        })
        return 2

    # =========================================================================
    # Step 5a: Resolve opening prompt & 4-tier <VOICE_CLAUSE> priority (P0-1)
    # 1) --voice-mode / AGY_CTX_VOICE_MODE
    # 2) Explicit voice clause in --prompt-file / extracted prompt / --doc
    # 3) lineage_db.get_effective_voice_clause(self_cid)
    # 4) Default daytime clause
    # =========================================================================
    raw_doc_text = doc_path.read_text(encoding="utf-8", errors="replace")
    raw_prompt_file_text: str | None = None
    if args.prompt_file:
        pf = pathlib.Path(args.prompt_file)
        if not pf.is_file() or not pf.read_text(encoding="utf-8", errors="replace").strip():
            with contextlib.suppress(Exception):
                mark_lock_aborted(self_cid, req_id, db_path=db_path)
            _emit({
                "ok": False,
                "reason": "prompt_file_missing_or_empty",
                "prompt_file": str(pf),
            })
            return 2
        raw_prompt_file_text = pf.read_text(encoding="utf-8", errors="replace").strip()

    extracted_doc_prompt = extract_opening_prompt("", doc_content=raw_doc_text) if raw_prompt_file_text is None else None
    cli_voice_mode = args.voice_mode or (os.environ.get("AGY_CTX_VOICE_MODE") or "").strip().lower()
    if cli_voice_mode not in ("daytime", "silent"):
        cli_voice_mode = ""

    if cli_voice_mode == "silent":
        voice_clause = get_voice_clause(True, lang)
        voice_source = "explicit_cli"
    elif cli_voice_mode == "daytime":
        voice_clause = get_voice_clause(False, lang)
        voice_source = "explicit_cli"
    else:
        doc_declared_mode = _detect_explicit_voice_mode(
            raw_prompt_file_text,
            extracted_doc_prompt,
            raw_doc_text,
        )
        if doc_declared_mode is not None:
            voice_clause = get_voice_clause(doc_declared_mode == "silent", lang)
            voice_source = "doc_or_prompt"
        else:
            db_voice = get_effective_voice_clause(self_cid, db_path=db_path)
            if db_voice:
                voice_clause = normalize_voice_clause_for_lang(db_voice, lang) or get_voice_clause(False, lang)
                voice_source = "lineage_db"
            else:
                voice_clause = get_voice_clause(False, lang)
                voice_source = "default_daytime"

    # =========================================================================
    # Step 3b: Archive to canonical path & inject unified YAML metadata + ancestors
    # =========================================================================
    if not _paths_equal(doc_path, canonical_doc):
        atomic_write_text(canonical_doc, raw_doc_text)

    ancestors = get_lineage_ancestors(self_cid, db_path=db_path, brain_root=brain_root)
    self_tf_path = str(brain_root / self_cid / ".system_generated" / "logs" / "transcript_full.jsonl")
    updated_ancestors: list[dict[str, Any]] = []
    seen_self = False
    for anc in ancestors:
        item = dict(anc)
        if item.get("cid") == self_cid:
            seen_self = True
            item["doc"] = str(canonical_doc)
            item["handoff_doc_path"] = str(canonical_doc)
            if not item.get("transcript_full"):
                item["transcript_full"] = self_tf_path
        updated_ancestors.append(item)
    if not seen_self:
        updated_ancestors.append({
            "gen": current_gen,
            "generation": current_gen,
            "cid": self_cid,
            "parent_cid": lin.get("parent_cid") if lin else None,
            "root_lineage_id": root_lineage_id,
            "doc": str(canonical_doc),
            "handoff_doc_path": str(canonical_doc),
            "transcript_full": self_tf_path,
            "model_requested": model,
            "orchestrator_enabled": orch_enabled,
        })

    # Phase 3: Load Task Ledger & capture read-only breakpoint fingerprint (bump_revision=False)
    ledger: dict[str, Any] | None = None
    with contextlib.suppress(Exception):
        ledger = get_task_ledger(root_lineage_id, db_path=db_path, handoffs_dir=handoffs_dir)

    breakpoint_fp: dict[str, Any] | None = None
    if ledger is not None:
        with contextlib.suppress(Exception):
            breakpoint_fp = collect_breakpoint_fingerprint(
                cwd=effective_cwd,
                ledger=ledger,
                cid=self_cid,
            )
        if breakpoint_fp is not None:
            with contextlib.suppress(Exception):
                ledger = update_task_ledger(
                    root_lineage_id,
                    breakpoint=breakpoint_fp,
                    bump_revision=False,
                    updated_by_cid=self_cid,
                    db_path=db_path,
                    handoffs_dir=handoffs_dir,
                )

    # Unified YAML schema shared between inner agy_new_context.py and outer handoff_helper.py
    yaml_metadata: dict[str, Any] = {
        "handoff_schema": "2.1",
        "lineage_id": root_lineage_id,
        "root_lineage_id": root_lineage_id,
        "from_cid": self_cid,
        "generation": current_gen,
        "next_generation": next_gen,
        "project_id": project_id,
        "created_at": now_iso(),
        "model_requested": model,
        "orchestrator_enabled": orch_enabled,
        "voice_clause": voice_clause,
        "search_cli_path": search_cli_path,
    }
    if ledger is not None:
        yaml_metadata["task_ledger_path"] = str(ledger.get("mirror_path") or "")
        yaml_metadata["execution_mode"] = str(ledger.get("execution_mode") or "")
    inject_handoff_metadata_and_ancestors(canonical_doc, yaml_metadata, updated_ancestors)
    if not _paths_equal(doc_path, canonical_doc):
        inject_handoff_metadata_and_ancestors(doc_path, yaml_metadata, updated_ancestors)

    # =========================================================================
    # Step 5b: Opening prompt assembly + P0 unanswered-turn hoisting + Execution Contract +
    # Step-0 verification + priority-budgeted RUNTIME_ANCHOR + Phase 0 Verification 4 note
    # =========================================================================
    ledger_mode = (
        str(ledger.get("execution_mode") or "").strip().lower()
        if ledger is not None
        else ""
    )
    if raw_prompt_file_text is not None:
        opening_prompt = _reconcile_voice_clause(raw_prompt_file_text, voice_clause)
        opening_source = "prompt_file"
    elif extracted_doc_prompt and extracted_doc_prompt.strip():
        opening_prompt = _reconcile_voice_clause(extracted_doc_prompt.strip(), voice_clause)
        opening_source = "doc_markers"
    else:
        if is_zh:
            search_example = f'python -X utf8 "{search_cli_path}" search --doc "{canonical_doc}" --query "<关键词>"'
            if ledger is not None and ledger_mode in ("awaiting_user", "paused"):
                opening_prompt = (
                    f"请先完整读取交接文档 `{canonical_doc}`，核对已定方案、约束边界、当前进展与未决事项。"
                    f"如需查证前代原始命令输出、报错堆栈或原文措辞，请按需运行 `{search_example}` 回查（切勿盲猜）。"
                    f"读完交接文档后，请先汇报当前状态与待确认事项并等待用户回复（{voice_clause}）。"
                )
            else:
                opening_prompt = (
                    f"请先完整读取交接文档 `{canonical_doc}`，核对已定方案、约束边界、当前进展与未决事项。"
                    f"如需查证前代原始命令输出、报错堆栈或原文措辞，请按需运行 `{search_example}` 回查（切勿盲猜）。"
                    f"读完交接文档后，若有未完成步骤请直接从断点继续推进（遵循既有方案与约束，无需停下来等待确认；{voice_clause}），"
                    "若正等待用户决策则汇报就绪待命。"
                )
        else:
            search_example = f'python -X utf8 "{search_cli_path}" search --doc "{canonical_doc}" --query "<keyword>"'
            if ledger is not None and ledger_mode in ("awaiting_user", "paused"):
                opening_prompt = (
                    f"Please read the handoff document `{canonical_doc}` in full first to review finalized decisions, constraints, current progress, and pending items. "
                    f"If you need to verify exact command outputs, stack traces, or verbatim wording from ancestor sessions, run `{search_example}` on demand (never guess). "
                    f"After reading the handoff document, summarize current status and pending decisions and wait for the user ({voice_clause})."
                )
            else:
                opening_prompt = (
                    f"Please read the handoff document `{canonical_doc}` in full first to review finalized decisions, constraints, current progress, and pending items. "
                    f"If you need to verify exact command outputs, stack traces, or verbatim wording from ancestor sessions, run `{search_example}` on demand (never guess). "
                    f"After reading the handoff document, resume directly from the breakpoint if unfinished steps remain (follow established decisions and constraints without stopping for confirmation; {voice_clause}), "
                    "or report ready and stand by if waiting on a user decision."
                )
        opening_source = "synthesized"

    reconciled_opening, contract_banner = reconcile_execution_contract(
        opening_prompt,
        ledger,
        lang=lang,
        task_ledger_cli_path=task_ledger_cli_path,
        cid_hint=self_cid,
    )

    lineage_root_anchor = lin.get("root_anchor_text") if lin else None
    overflow_dir = handoffs_dir / root_lineage_id / "anchors"
    pending_turn = detect_pending_user_turn(
        full_entries,
        max_chars=800,
        overflow_dir=overflow_dir,
        cid=self_cid,
        lang=lang,
    )
    p0_banner = render_p0_pending_banner(pending_turn, lang=lang, max_total_chars=1100)

    has_bp_data = bool(
        isinstance(breakpoint_fp, dict)
        and (breakpoint_fp.get("is_git_repo") or breakpoint_fp.get("pending_idempotency_checks"))
    )
    step0_clause: str | None = None
    if ledger is not None or has_bp_data:
        step0_clause = render_step0_verification_clause(
            root_lineage_id=root_lineage_id,
            task_ledger_cli_path=task_ledger_cli_path,
            lang=lang,
        )

    header_probe = "\n".join(
        _build_anchor_header_lines(
            root_lineage_id=root_lineage_id,
            generation=current_gen,
            canonical_doc=canonical_doc,
            voice_clause=voice_clause,
            search_cli_path=search_cli_path,
            lang=lang,
        )
        + [RUNTIME_ANCHOR_END]
    )
    inner_budget = max(400, _HARD_ANCHOR_BLOCK_CAP - len(header_probe) - 80)

    anchors_res = extract_structured_anchors(
        full_entries,
        root_anchor_override=lineage_root_anchor,
        max_recent=2,
        per_item_cap=min(1500, inner_budget),
        total_cap=inner_budget,
        overflow_dir=overflow_dir,
        cid=self_cid,
        lang=lang,
    )
    anchor_block = _format_runtime_anchor_block(
        anchors_res,
        root_lineage_id=root_lineage_id,
        generation=current_gen,
        canonical_doc=canonical_doc,
        voice_clause=voice_clause,
        search_cli_path=search_cli_path,
        root_anchor_fallback=lineage_root_anchor,
        ledger=ledger,
        breakpoint_fp=breakpoint_fp,
        task_ledger_cli_path=task_ledger_cli_path if ledger is not None else None,
        hard_cap=_HARD_ANCHOR_BLOCK_CAP,
        lang=lang,
    )
    effective_root_anchor = lineage_root_anchor or _extract_root_anchor_text(anchors_res)
    orch_plan_note = _get_orchestrator_plan_mode_note(lang) if orch_enabled else None

    prompt_sections: list[str] = []
    if p0_banner:
        prompt_sections.append(p0_banner)
    if orch_enabled:
        prompt_sections.append(_get_orchestrator_continuation_banner(lang))
    prompt_sections.append(reconciled_opening)
    if step0_clause:
        prompt_sections.append(step0_clause)
    prompt_sections.append(anchor_block)
    final_prompt = "\n\n".join(prompt_sections) + "\n"

    # =========================================================================
    # Step 6: CreateConversation -> mark_lock_created -> Pin -> commit_handoff
    # (Strictly zero voice-call.ps1, zero sleep 5)
    # =========================================================================
    tags = [
        f"lineage:{root_lineage_id}",
        f"parent:{self_cid}",
        f"gen:{next_gen}",
        "initiator:inner",
    ]
    payload = {
        "projectId": project_id,
        "model": model,
        "title": title,
        "prompt": [{"text": final_prompt}],
        "tags": tags,
    }
    try:
        resp = call_conv_service("CreateConversation", payload, timeout=20)
        new_cid = str(resp["conversation"]["id"])
    except Exception as exc:
        with contextlib.suppress(Exception):
            mark_lock_aborted(self_cid, req_id, db_path=db_path)
        _emit({
            "ok": False,
            "reason": "create_conversation_failed",
            "detail": str(exc),
        })
        return 2

    try:
        mark_lock_created(self_cid, req_id, new_cid, db_path=db_path)
    except Exception as exc:
        _emit({
            "ok": False,
            "reason": "mark_lock_created_failed",
            "old_cid": self_cid,
            "new_cid": new_cid,
            "detail": str(exc),
        })
        return 2

    pin_results: dict[str, Any] = {}
    if not args.no_pin_switch:
        try:
            call_conv_service(
                "UpdateConversation",
                {"conversationId": new_cid, "annotations": {"pinned": True}},
                timeout=15,
            )
            pin_results["new_pinned"] = True
        except Exception as exc:
            pin_results["new_pinned_err"] = str(exc)
        try:
            call_conv_service(
                "UpdateConversation",
                {"conversationId": self_cid, "annotations": {"pinned": False}},
                timeout=15,
            )
            pin_results["old_unpinned"] = True
        except Exception as exc:
            pin_results["old_unpinned_err"] = str(exc)

    try:
        commit_res = _call_commit_handoff_compat(
            self_cid,
            new_cid,
            req_id,
            root_lineage_id=root_lineage_id,
            generation=next_gen,
            project_id=project_id,
            role="workspace",
            model_requested=model,
            orchestrator_enabled=orch_enabled,
            root_anchor_text=effective_root_anchor,
            voice_clause=voice_clause,
            handoff_doc_path=str(canonical_doc),
            handoff_initiator="inner",
            committed_step_index=last_step,
            brain_root=brain_root,
            new_title=title,
            orchestrator_plan_mode_note=orch_plan_note,
            db_path=db_path,
        )
    except Exception as exc:
        _emit({
            "ok": False,
            "reason": "commit_handoff_failed",
            "old_cid": self_cid,
            "new_cid": new_cid,
            "detail": str(exc),
        })
        return 2

    out: dict[str, Any] = {
        "ok": True,
        "old_cid": self_cid,
        "new_cid": new_cid,
        "root_lineage_id": root_lineage_id,
        "generation": next_gen,
        "project_id": project_id,
        "model": model,
        "model_source": model_source,
        "orchestrator_enabled": orch_enabled,
        "title": title,
        "lang": lang,
        "tags": tags,
        "request_id": req_id,
        "handoff_initiator": "inner",
        "canonical_doc": str(canonical_doc),
        "voice_clause": voice_clause,
        "voice_source": voice_source,
        "opening_prompt_source": opening_source,
        "anchor_block_chars": len(anchor_block),
        "search_cli_path": search_cli_path,
        "task_ledger_cli_path": task_ledger_cli_path,
        "pending_user_turn": {
            "pending": bool(pending_turn.get("pending")),
            "reason": pending_turn.get("reason"),
            "intent_kind": pending_turn.get("intent_kind"),
            "step_index": pending_turn.get("step_index"),
            "overflow_file": pending_turn.get("overflow_file"),
        },
        "p0_hoisted": bool(p0_banner),
        "task_ledger_present": ledger is not None,
        "task_ledger_mode": ledger.get("execution_mode") if ledger is not None else None,
        "task_ledger_revision": ledger.get("revision") if ledger is not None else None,
        "task_ledger_path": ledger.get("mirror_path") if ledger is not None else None,
        "execution_contract_injected": bool(contract_banner),
        "step0_verification_injected": bool(step0_clause),
        "breakpoint_captured": breakpoint_fp is not None,
        "committed_step_index": last_step,
        "recovered_from_created": False,
        "pin_results": pin_results,
        "commit": commit_res,
        "warnings": warnings,
    }
    if orch_plan_note:
        out["orchestrator_plan_mode_note"] = orch_plan_note
    if model_mapping_warning:
        out["model_mapping_warning"] = model_mapping_warning
    _emit(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
