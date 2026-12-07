#!/usr/bin/env python3
"""State, extraction, prompt assembly, lineage adoption, continuation spawning, anti-stall, and task ledger helper (V2.2)."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import pathlib
import re
import sys
import tempfile
import urllib.error
import uuid
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import (
    DEFAULT_FORCE_INJECT_THRESHOLD,
    DEFAULT_LANG,
    DEFAULT_MODEL_FALLBACK,
    DEFAULT_THRESHOLD,
    HANDOFF_PROMPT_BEGIN,
    HANDOFF_PROMPT_END,
    RUNTIME_ANCHOR_BEGIN,
    RUNTIME_ANCHOR_END,
    VOICE_CLAUSE_DAYTIME_EN,
    VOICE_CLAUSE_SILENT_EN,
    TranscriptCache,
    analyze_model_evidence,
    atomic_write_text,
    call_conv_service,
    collect_breakpoint_fingerprint,
    detect_pending_user_turn,
    diff_breakpoint_fingerprints,
    extract_opening_prompt,
    extract_structured_anchors,
    format_continuation_title,
    get_brain_root,
    get_default_outer_thresholds,
    get_voice_clause,
    inject_handoff_metadata_and_ancestors,
    inspect_swarm_and_subagents,
    map_ui_model_name,
    mutate_state_atomic,
    now_iso,
    parse_iso_ts,
    parse_transcript_entries,
    read_entries_prefer_full,
    read_last_planner_full,
    read_state_safe,
    read_transcript_tail,
    reconcile_execution_contract,
    reconcile_voice_clause,
    render_p0_pending_banner,
    render_runtime_anchor_block,
    render_step0_verification_clause,
    resolve_runtime_lang,
    save_state_atomic,
    validate_handoff_doc,
    write_monitor_role_flag,
)
import lineage_db as _lineage_db
from lineage_db import (
    VALID_EXECUTION_MODES,
    CompletionGateError,
    RevisionConflictError,
    acquire_preparing_lease,
    commit_handoff,
    get_default_db_path,
    get_default_handoffs_dir,
    get_lineage_ancestors,
    get_session_lineage,
    get_task_ledger,
    get_task_ledger_for_cid,
    init_task_ledger,
    inspect_lock,
    mark_lock_aborted,
    mark_lock_created,
    reset_task_ledger_stall,
    resolve_leaf_descendant,
    resolve_root_lineage_id,
    update_task_ledger,
    update_voice_clause,
    upsert_session_lineage,
    validate_root_lineage_id,
)

VOICE_CLAUSE_DAYTIME = VOICE_CLAUSE_DAYTIME_EN
VOICE_CLAUSE_SILENT = VOICE_CLAUSE_SILENT_EN
_HARD_ANCHOR_BLOCK_CAP = 4000
MAX_STALL_NUDGES = 3
_SAFE_CHECK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ORCHESTRATOR_PLAN_MODE_NOTE_EN = (
    "Phase 0 Verification 4 Note: API CreateConversation preserves the Orchestrator model ID (no downgrade to flash), "
    "but does not automatically enable UI Plan mode; toggle Plan mode manually in the UI if two-phase Plan-Execute approval is required."
)
ORCHESTRATOR_PLAN_MODE_NOTE_ZH = (
    "Phase 0 验证 4 提示：API CreateConversation 保留了 Orchestrator 模型 ID（不会降级为 flash），"
    "但不会自动启用 UI Plan mode；若后续任务强依赖 Plan-Execute 双阶段协议，请在 UI 手动开启 Plan mode。"
)
ORCHESTRATOR_PLAN_MODE_NOTE = ORCHESTRATOR_PLAN_MODE_NOTE_EN


def _get_orchestrator_plan_mode_note(lang: str = DEFAULT_LANG) -> str:
    return ORCHESTRATOR_PLAN_MODE_NOTE_ZH if lang == "zh-CN" else ORCHESTRATOR_PLAN_MODE_NOTE_EN


def _resolve_lang(args: argparse.Namespace, db_path: pathlib.Path | None = None) -> str:
    cli_lang = (
        getattr(args, "lang", None)
        or getattr(args, "_ledger_lang", None)
        or getattr(args, "_top_lang", None)
    )
    return resolve_runtime_lang(cli_lang, db_path=db_path)


def _get_handoff_plugin_skill_path() -> pathlib.Path:
    return (
        pathlib.Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / "mattpocock-skills"
        / "skills"
        / "handoff"
        / "SKILL.md"
    )


def _detect_search_cli_path() -> str | None:
    """Auto-detect companion search_lineage.py from workspace or installed C-Lite plugin."""
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent.parent / "agy-context-handoff" / "scripts" / "search_lineage.py",
        pathlib.Path.home() / ".gemini" / "config" / "plugins" / "agy-context-handoff" / "scripts" / "search_lineage.py",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _detect_task_ledger_cli_path() -> str | None:
    """Auto-detect companion task_ledger.py from workspace or installed C-Lite plugin."""
    candidates = [
        pathlib.Path(__file__).resolve().parent.parent.parent / "agy-context-handoff" / "scripts" / "task_ledger.py",
        pathlib.Path.home() / ".gemini" / "config" / "plugins" / "agy-context-handoff" / "scripts" / "task_ledger.py",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def _read_ctx_state_safe(cid: str, brain_root: pathlib.Path) -> dict[str, Any]:
    path = pathlib.Path(brain_root) / cid / "scratch" / "ctx_state.json"
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _has_ctx_state_stop_veto(ctx_state: dict[str, Any], tr: dict[str, Any]) -> str | None:
    if not isinstance(ctx_state, dict) or not ctx_state:
        return None
    stop_reason = ctx_state.get("last_stop_reason")
    stop_fully_idle = ctx_state.get("last_stop_fully_idle")
    stop_step = ctx_state.get("last_stop_step")
    if not (isinstance(stop_step, int) and not isinstance(stop_step, bool)):
        return None
    last_step = int(tr.get("last_step") if tr.get("last_step") is not None else -1)
    last_human_step = int(
        tr.get("last_human_user_step") if tr.get("last_human_user_step") is not None else -1
    )
    if stop_step >= (last_step - 1) and last_human_step <= stop_step:
        if stop_reason == "USER_CANCELED":
            return "ctx_state_user_canceled"
        if stop_fully_idle is False:
            return "ctx_state_not_fully_idle"
    return None


def _load_slot_task_ledger(
    slot: dict[str, Any],
    cid: str,
    db_path: pathlib.Path | None,
    *,
    lin: dict[str, Any] | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> tuple[str, dict[str, Any] | None]:
    lin_root = str(lin.get("root_lineage_id") or "").strip() if isinstance(lin, dict) else ""
    slot_root = str(slot.get("root_lineage_id") or "").strip()
    preferred_root = lin_root or slot_root
    ledger: dict[str, Any] | None = None
    if preferred_root:
        try:
            ledger = get_task_ledger(preferred_root, db_path=db_path, handoffs_dir=handoffs_dir)
        except Exception:
            ledger = None
    if ledger is None:
        try:
            ledger = get_task_ledger_for_cid(cid, db_path=db_path, handoffs_dir=handoffs_dir)
        except Exception:
            ledger = None
    if ledger is not None and ledger.get("root_lineage_id"):
        return str(ledger["root_lineage_id"]), ledger
    if preferred_root:
        return preferred_root, None
    try:
        resolved = resolve_root_lineage_id(cid, db_path=db_path)
        return (resolved or cid), None
    except Exception:
        return cid, None


def _resolve_db_path(args: argparse.Namespace) -> pathlib.Path:
    raw = getattr(args, "db", None) or getattr(args, "_ledger_db", None)
    return pathlib.Path(raw) if raw else get_default_db_path()


def _is_orchestrator_model(model: str | None) -> bool:
    return bool(model and "orchestrator" in model.lower())


def _get_voice_clause(silent_mode: bool, lang: str = DEFAULT_LANG) -> str:
    return get_voice_clause(silent_mode, lang)


def _reconcile_voice_clause(text: str, voice_clause: str) -> str:
    """Replace any stale daytime/silent voice clause so only one authoritative clause exists."""
    return reconcile_voice_clause(text, voice_clause)


def _resolve_parent_orchestrator(cid: str, db_path: pathlib.Path | None) -> bool | None:
    try:
        lin = get_session_lineage(cid, db_path=db_path)
    except Exception:
        return None
    if not lin:
        return None
    if lin.get("orchestrator_enabled"):
        return True
    parent_cid = lin.get("parent_cid")
    if parent_cid:
        try:
            parent_lin = get_session_lineage(parent_cid, db_path=db_path)
            if parent_lin and parent_lin.get("orchestrator_enabled"):
                return True
        except Exception:
            pass
    return False


def _extract_active_swarm_workers(swarm_info: dict[str, Any] | None) -> list[Any]:
    if not isinstance(swarm_info, dict):
        return []
    workers = swarm_info.get("active_swarm_workers")
    if workers is None:
        workers = swarm_info.get("active_workers")
    return list(workers) if isinstance(workers, list) else []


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
    for key in ("rendered", "formatted", "block", "text", "anchor_text"):
        val = anchors_res.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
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


def _call_extract_structured_anchors(
    entries: list[dict[str, Any]],
    *,
    root_anchor_override: str | None = None,
    max_recent: int = 2,
    per_item_cap: int = 1500,
    total_cap: int = 4000,
    overflow_dir: pathlib.Path | None = None,
    cid: str | None = None,
    lang: str | None = None,
) -> Any:
    kwargs: dict[str, Any] = {
        "root_anchor_override": root_anchor_override,
        "max_recent": max_recent,
        "per_item_cap": per_item_cap,
        "total_cap": total_cap,
        "overflow_dir": overflow_dir,
    }
    try:
        params = inspect.signature(extract_structured_anchors).parameters
        if cid:
            if "cid" in params:
                kwargs["cid"] = cid
            elif "overflow_prefix" in params:
                kwargs["overflow_prefix"] = cid[:8]
            elif "session_id" in params:
                kwargs["session_id"] = cid
        if lang is not None and "lang" in params:
            kwargs["lang"] = lang
    except (TypeError, ValueError):
        pass
    return extract_structured_anchors(entries, **kwargs)


def _build_anchor_header_lines(
    *,
    root_lineage_id: str,
    generation: int,
    doc_path: pathlib.Path,
    voice_clause: str,
    search_cli_path: str | None = None,
    lang: str = DEFAULT_LANG,
) -> list[str]:
    if lang == "zh-CN":
        lines = [
            RUNTIME_ANCHOR_BEGIN,
            f"- 血缘链 ID：`{root_lineage_id}`（第 {generation} 代 -> 第 {generation + 1} 代）",
            f"- 交接文档：`{doc_path}`",
            f"- 语音与运行约束：{voice_clause}",
        ]
        if search_cli_path:
            search_cmd = f'python -X utf8 "{search_cli_path}" search --doc "{doc_path}" --query "<关键词>"'
            lines.append(f"- 跨代日志按需回查：`{search_cmd}`")
        return lines

    lines = [
        RUNTIME_ANCHOR_BEGIN,
        f"- Lineage ID: `{root_lineage_id}` (Gen {generation} -> Gen {generation + 1})",
        f"- Handoff Document: `{doc_path}`",
        f"- Voice & Runtime Policy: {voice_clause}",
    ]
    if search_cli_path:
        search_cmd = f'python -X utf8 "{search_cli_path}" search --doc "{doc_path}" --query "<keyword>"'
        lines.append(f"- Cross-Generation Transcript Search: `{search_cmd}`")
    return lines


def _format_runtime_anchor_block(
    anchors_res: Any,
    *,
    root_lineage_id: str,
    generation: int,
    doc_path: pathlib.Path,
    voice_clause: str,
    search_cli_path: str | None = None,
    root_anchor_fallback: str | None = None,
    hard_cap: int = _HARD_ANCHOR_BLOCK_CAP,
    lang: str = DEFAULT_LANG,
) -> str:
    """Assemble a single deterministic RUNTIME_ANCHOR block with header metadata, strictly <= hard_cap."""
    is_zh = lang == "zh-CN"
    header_lines = _build_anchor_header_lines(
        root_lineage_id=root_lineage_id,
        generation=generation,
        doc_path=doc_path,
        voice_clause=voice_clause,
        search_cli_path=search_cli_path,
        lang=lang,
    )
    footer_line = RUNTIME_ANCHOR_END
    header_text = "\n".join(header_lines)
    overhead = len(header_text) + 1 + len(footer_line) + 1
    body_budget = max(200, hard_cap - overhead)

    body_lines: list[str] = []
    root_text = _extract_root_anchor_text(anchors_res) or (root_anchor_fallback.strip() if root_anchor_fallback else None)
    recent_items = _extract_recent_directives(anchors_res)

    if root_text or recent_items:
        if root_text:
            body_lines.append(
                "### Gen-0 根锚点（不可遗忘约束）"
                if is_zh
                else "### Gen-0 Root Anchor (Non-Negotiable Constraints)"
            )
            body_lines.append(root_text)
        if recent_items:
            body_lines.append(
                "### 本代近期实质指令"
                if is_zh
                else "### Recent Substantive Directives"
            )
            for idx, item in enumerate(recent_items, start=1):
                formatted = _format_anchor_entry(item, lang=lang)
                if formatted:
                    body_lines.append(f"{idx}. {formatted}")
        body_text = "\n".join(body_lines).strip()
    else:
        # Fallback if anchors_res is a plain rendered string
        raw = ""
        if isinstance(anchors_res, str):
            raw = anchors_res
        elif isinstance(anchors_res, dict):
            for key in ("rendered_block", "anchor_block", "formatted_block", "rendered", "formatted", "block", "text"):
                val = anchors_res.get(key)
                if isinstance(val, str) and val.strip():
                    raw = val
                    break
        raw = raw.replace(RUNTIME_ANCHOR_BEGIN, "").replace(RUNTIME_ANCHOR_END, "").strip()
        body_text = raw

    if len(body_text) > body_budget:
        ellipsis = "\n...[已按 4000 字符上限截断]" if is_zh else "\n...[truncated at 4000-char cap]"
        cut = max(0, body_budget - len(ellipsis))
        body_text = body_text[:cut].rstrip() + ellipsis

    if body_text:
        block = f"{header_text}\n{body_text}\n{footer_line}"
    else:
        block = f"{header_text}\n{footer_line}"

    if len(block) > hard_cap:
        # Final defensive clamp preserving end marker
        reserve = len(footer_line) + 1
        block = block[: max(0, hard_cap - reserve)].rstrip() + "\n" + footer_line
    return block


def _select_handoff_doc_path(
    referenced_md_files: list[dict[str, Any]],
    *,
    explicit_path: str | None = None,
    planned_doc: str | None = None,
    handoffs_dir: pathlib.Path | None = None,
    root_lineage_id: str | None = None,
    generation: int | None = None,
) -> pathlib.Path | None:
    if explicit_path:
        return pathlib.Path(explicit_path)

    handoffs_root = (handoffs_dir or get_default_handoffs_dir()).resolve()
    temp_root = pathlib.Path(tempfile.gettempdir()).resolve()

    existing = [f for f in referenced_md_files if f.get("exists") and (f.get("size") or 0) > 0]

    def _is_entry_valid(entry: dict[str, Any]) -> bool:
        if "valid" in entry and entry["valid"] is not None:
            return bool(entry["valid"])
        if "fresh" in entry and entry["fresh"] is not None:
            return bool(entry["fresh"])
        return True

    def _score(entry: dict[str, Any]) -> tuple[int, int, float]:
        p_str = str(entry.get("path") or "")
        low = p_str.lower()
        try:
            resolved = pathlib.Path(p_str).resolve()
            in_known_dir = int(
                str(resolved).lower().startswith(str(handoffs_root).lower())
                or str(resolved).lower().startswith(str(temp_root).lower())
            )
            mtime = resolved.stat().st_mtime
        except OSError:
            in_known_dir = 0
            mtime = 0.0
        name_hit = int("handoff" in low or "交接" in p_str or bool(re.search(r"gen\d+\.md$", low)))
        valid_ok = int(_is_entry_valid(entry))
        return (valid_ok, in_known_dir + name_hit, mtime)

    if existing:
        valid_candidates = [e for e in existing if _is_entry_valid(e)]
        pool = valid_candidates if valid_candidates else existing
        best = max(pool, key=_score)
        return pathlib.Path(str(best["path"]))

    if planned_doc:
        pp = pathlib.Path(planned_doc)
        if pp.exists() and pp.stat().st_size > 0:
            return pp

    if root_lineage_id and generation is not None:
        canonical = handoffs_root / root_lineage_id / f"gen{generation}.md"
        if canonical.exists() and canonical.stat().st_size > 0:
            return canonical

    return None


def _migrate_slot_history_to_lineage(
    slot: dict[str, Any],
    db_path: pathlib.Path | None,
) -> bool:
    """Idempotently migrate legacy V2 slot['history'] entries into lineage.sqlite before popping."""
    history = slot.get("history")
    if not isinstance(history, list) or not history:
        return True
    ordered = sorted(
        (h for h in history if isinstance(h, dict) and h.get("conversation_id")),
        key=lambda item: int(item.get("generation") or 0),
    )
    if not ordered:
        return True

    proj_id = str(slot.get("project_id") or "")
    fallback_model = str(slot.get("model") or DEFAULT_MODEL_FALLBACK)
    root_id = str(slot.get("root_lineage_id") or ordered[0]["conversation_id"])
    prev_cid: str | None = None
    try:
        for idx, item in enumerate(ordered):
            h_cid = str(item["conversation_id"])
            h_gen = int(item.get("generation") or (idx + 1))
            h_parent = item.get("parent_conversation_id") or (prev_cid if h_cid != prev_cid else None)
            h_model = str(item.get("model") or fallback_model)
            is_handed_off = bool(item.get("handed_off_at")) or (idx < len(ordered) - 1)
            h_doc = (item.get("handoff_doc") or item.get("handoff_doc_path")) if is_handed_off else None
            h_handed_off_at = item.get("handed_off_at") if is_handed_off else None
            upsert_session_lineage(
                h_cid,
                project_id=proj_id,
                role="workspace",
                model_requested=h_model,
                orchestrator_enabled=_is_orchestrator_model(h_model),
                generation=h_gen,
                root_lineage_id=root_id,
                parent_cid=str(h_parent) if h_parent else None,
                handoff_doc_path=str(h_doc) if h_doc else None,
                handed_off_at=str(h_handed_off_at) if h_handed_off_at else None,
                db_path=db_path,
            )
            prev_cid = h_cid
        return True
    except Exception:
        return False


def _apply_slot_adoption_record(
    slot: dict[str, Any],
    leaf: dict[str, Any],
    *,
    db_path: pathlib.Path | None = None,
) -> None:
    migrated = _migrate_slot_history_to_lineage(slot, db_path)
    old_cid = slot["conversation_id"]
    new_cid = leaf["cid"]
    new_gen = int(leaf.get("generation") or ((slot.get("generation") or 1) + 1))
    new_model = leaf.get("model_requested") or slot.get("model")
    root_id = leaf.get("root_lineage_id") or slot.get("root_lineage_id") or old_cid

    slot["conversation_id"] = new_cid
    slot["root_lineage_id"] = root_id
    slot["generation"] = new_gen
    if new_model:
        slot["model"] = new_model
    slot["status"] = "watching"
    slot["handoff_sent_after_step"] = None
    slot["handoff_wait_after_step"] = None
    slot["handoff_requested_at"] = None
    slot["handoff_initial_requested_at"] = None
    slot["handoff_request_id"] = None
    slot["planned_handoff_doc"] = None
    if leaf.get("handoff_doc_path"):
        slot["last_handoff_doc"] = leaf.get("handoff_doc_path")
    slot["force_injected_at"] = None
    slot["force_inject_count"] = 0
    slot["last_force_inject_ctx"] = 0
    slot["consecutive_error_nudges"] = 0
    slot["last_nudged_step"] = None
    slot["consecutive_stall_nudges"] = 0
    slot["last_stall_nudge_step"] = None
    slot["last_stall_nudge_at"] = None
    slot["last_stall_nudge_rev"] = None
    if migrated:
        slot.pop("history", None)


def build_slot_record(
    cid: str,
    self_project_id: str,
    brain_root: pathlib.Path,
    slot_name: str | None = None,
    threshold: int | None = None,
    force_inject_threshold: int | None = None,
    *,
    voice_clause: str | None = None,
    db_path: pathlib.Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    def_th, def_force_th = get_default_outer_thresholds(db_path)
    eff_threshold = int(threshold) if threshold is not None else def_th
    eff_force_threshold = int(force_inject_threshold) if force_inject_threshold is not None else def_force_th
    conv = call_conv_service("GetConversation", {"conversationId": cid}, timeout=15)
    existing_lin = get_session_lineage(cid, db_path=db_path)
    parent_orch = bool(existing_lin.get("orchestrator_enabled")) if existing_lin else None
    tr = TranscriptCache().read_stats(cid, brain_root, parent_orchestrator=parent_orch)
    meta = conv.get("metadata", {})
    ann = conv.get("annotations", {})
    st = conv.get("state", {})
    proj_id = meta.get("projectId") or ""
    title = ann.get("title") or (st.get("summary", "")[:40].strip()) or cid[:8]
    model = tr["inferred_model"] or tr["model"] or DEFAULT_MODEL_FALLBACK
    orch_enabled = bool(tr.get("orchestrator_enabled")) or _is_orchestrator_model(model)
    delivery = "send_message" if (self_project_id and proj_id == self_project_id) else "windows_mcp"
    name = slot_name or f"slot_{cid[:8]}"

    # P0-2: prefer transcript_full.jsonl so Gen-0 root anchor is never truncated
    entries = read_entries_prefer_full(cid, brain_root)
    anchors_res = _call_extract_structured_anchors(entries, cid=cid) if entries else {}
    extracted_root_anchor = _extract_root_anchor_text(anchors_res)

    root_anchor_text = (
        (existing_lin.get("root_anchor_text") if existing_lin else None)
        or extracted_root_anchor
    )
    generation = int(existing_lin.get("generation")) if (existing_lin and existing_lin.get("generation")) else 1
    root_lineage_id = (existing_lin.get("root_lineage_id") if existing_lin else None) or cid
    parent_cid = existing_lin.get("parent_cid") if existing_lin else None

    lin_row = upsert_session_lineage(
        cid,
        project_id=proj_id,
        role="workspace",
        model_requested=model,
        orchestrator_enabled=orch_enabled,
        root_anchor_text=root_anchor_text,
        voice_clause=voice_clause,
        generation=generation,
        root_lineage_id=root_lineage_id,
        parent_cid=parent_cid,
        db_path=db_path,
    )
    if isinstance(lin_row, dict) and lin_row.get("root_lineage_id"):
        root_lineage_id = str(lin_row["root_lineage_id"])

    record = {
        "name": name,
        "label": title,
        "conversation_id": cid,
        "root_lineage_id": root_lineage_id,
        "project_id": proj_id,
        "model": model,
        "delivery_mode": delivery,
        "threshold": eff_threshold,
        "force_inject_threshold": eff_force_threshold,
        "generation": generation,
        "status": "watching",
        "handoff_sent_after_step": None,
        "handoff_wait_after_step": None,
        "handoff_requested_at": None,
        "handoff_initial_requested_at": None,
        "handoff_request_id": None,
        "planned_handoff_doc": None,
        "last_handoff_doc": existing_lin.get("handoff_doc_path") if existing_lin else None,
        "force_injected_at": None,
        "force_inject_count": 0,
        "last_force_inject_ctx": 0,
        "consecutive_error_nudges": 0,
        "last_nudged_step": None,
        "consecutive_stall_nudges": 0,
        "last_stall_nudge_step": None,
        "last_stall_nudge_at": None,
        "last_stall_nudge_rev": None,
    }
    runtime_info = {
        "runState": st.get("runState"),
        "ctx": tr["ctx"],
        "out": tr["out_tokens"],
        "last_step": tr["last_step"],
        "inference_reason": tr["inference_reason"],
        "orchestrator_enabled": orch_enabled,
        "root_anchor_extracted": bool(root_anchor_text),
    }
    return record, runtime_info


def cmd_init(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    self_cid = args.self_cid or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    if not self_cid:
        print("Missing --self-cid and ANTIGRAVITY_CONVERSATION_ID", file=sys.stderr)
        return 1
    try:
        self_conv = call_conv_service("GetConversation", {"conversationId": self_cid}, timeout=15)
    except Exception:
        self_conv = {}
    self_proj = self_conv.get("metadata", {}).get("projectId") or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
    self_tr = TranscriptCache().read_stats(self_cid, brain_root)
    self_model = args.self_model or self_tr["inferred_model"] or self_tr["model"] or DEFAULT_MODEL_FALLBACK
    voice_clause = _get_voice_clause(bool(args.silent), lang=lang)

    # Write monitor role flag & register monitor session in lineage.sqlite
    role_flag = write_monitor_role_flag(self_cid, brain_root)
    upsert_session_lineage(
        self_cid,
        project_id=self_proj,
        role="handoff_monitor",
        model_requested=self_model,
        orchestrator_enabled=bool(self_tr.get("orchestrator_enabled")) or _is_orchestrator_model(self_model),
        voice_clause=voice_clause,
        generation=args.generation,
        db_path=db_path,
    )

    def_th, def_force_th = get_default_outer_thresholds(db_path)
    eff_th = args.threshold if args.threshold is not None else def_th
    eff_force_th = args.force_inject_threshold if args.force_inject_threshold is not None else def_force_th
    eff_self_th = args.self_threshold if args.self_threshold is not None else eff_th

    slots = []
    summaries = []
    for cid in args.cid or []:
        rec, info = build_slot_record(
            cid,
            self_proj,
            brain_root,
            threshold=eff_th,
            force_inject_threshold=eff_force_th,
            voice_clause=voice_clause,
            db_path=db_path,
        )
        slots.append(rec)
        summaries.append({**rec, **info})

    state = {
        "version": 2,
        "schema_version": "2.1",
        "created_at": now_iso(),
        "silent_mode": bool(args.silent),
        "self": {
            "conversation_id": self_cid,
            "project_id": self_proj,
            "model": self_model,
            "threshold": eff_self_th,
            "generation": args.generation,
            "previous_conversation_ids": [],
        },
        "slots": slots,
    }
    save_state_atomic(pathlib.Path(args.state), state)
    print(json.dumps({
        "state_file": args.state,
        "lineage_db": str(db_path),
        "monitor_role_flag": str(role_flag),
        "silent_mode": state["silent_mode"],
        "self": state["self"],
        "slots": [
            {
                "name": s["name"],
                "cid": s["conversation_id"],
                "root_lineage_id": s["root_lineage_id"],
                "label": s["label"],
                "project_id": s["project_id"],
                "model": s["model"],
                "delivery_mode": s["delivery_mode"],
                "runState": s["runState"],
                "ctx": s["ctx"],
                "root_anchor_extracted": s["root_anchor_extracted"],
            }
            for s in summaries
        ],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    sp = pathlib.Path(args.state)
    snap = read_state_safe(sp)
    existing = next((s for s in snap.get("slots", []) if s["conversation_id"] == args.cid), None)
    if existing:
        print(json.dumps({"added": False, "reason": "already_monitored", "slot": existing}, ensure_ascii=False))
        return 0

    # Perform HTTP RPC & lineage DB work OUTSIDE the state lock
    lang = _resolve_lang(args, db_path)
    self_proj = snap["self"]["project_id"]
    voice_clause = _get_voice_clause(bool(snap.get("silent_mode")), lang=lang)
    rec, info = build_slot_record(
        args.cid,
        self_proj,
        brain_root,
        slot_name=args.name,
        threshold=args.threshold,
        force_inject_threshold=args.force_inject_threshold,
        voice_clause=voice_clause,
        db_path=db_path,
    )

    result_box: dict[str, Any] = {}

    def _append_slot(state: dict[str, Any]) -> None:
        dup = next((s for s in state.get("slots", []) if s["conversation_id"] == args.cid), None)
        if dup:
            result_box["added"] = False
            result_box["slot"] = dict(dup)
            return
        existing_names = {s["name"] for s in state.get("slots", [])}
        if rec["name"] in existing_names:
            rec["name"] = f"{rec['name']}_{len(existing_names) + 1}"
        state.setdefault("slots", []).append(rec)
        result_box["added"] = True
        result_box["slot"] = dict(rec)

    mutate_state_atomic(sp, _append_slot)
    if not result_box.get("added"):
        print(json.dumps({"added": False, "reason": "already_monitored", "slot": result_box["slot"]}, ensure_ascii=False))
        return 0

    print(json.dumps({"added": True, "slot": result_box["slot"], "runtime": info}, ensure_ascii=False, indent=2))
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    sp = pathlib.Path(args.state)
    new_silent = (args.mode == "silent")
    voice_clause = _get_voice_clause(new_silent, lang=lang)
    cids_to_sync: list[str] = []

    def _set_mode(state: dict[str, Any]) -> None:
        state["silent_mode"] = new_silent
        self_cid = state.get("self", {}).get("conversation_id")
        if self_cid:
            cids_to_sync.append(str(self_cid))
        for s in state.get("slots", []):
            if s.get("status") not in ("done",) and s.get("conversation_id"):
                cids_to_sync.append(str(s["conversation_id"]))

    mutate_state_atomic(sp, _set_mode)

    # P0-4 & P1-P2-2: sync voice_clause to monitor, active slots, AND any unadopted leaf descendants
    expanded_cids: list[str] = list(cids_to_sync)
    for cid in list(dict.fromkeys(cids_to_sync)):
        try:
            leaf = resolve_leaf_descendant(cid, db_path=db_path)
            if isinstance(leaf, dict):
                if leaf.get("cid"):
                    expanded_cids.append(str(leaf["cid"]))
                for ch_cid in leaf.get("chain") or []:
                    if ch_cid:
                        expanded_cids.append(str(ch_cid))
        except Exception:
            pass

    synced_cids: list[str] = []
    for cid in dict.fromkeys(expanded_cids):
        try:
            update_voice_clause(cid, voice_clause, db_path=db_path)
            synced_cids.append(cid)
        except Exception:
            pass

    print(json.dumps({
        "silent_mode": new_silent,
        "voice_clause": voice_clause,
        "lineage_voice_synced": synced_cids,
    }, ensure_ascii=False))
    return 0


def cmd_pin(args: argparse.Namespace) -> int:
    pinned = args.pinned == "true"
    res = call_conv_service(
        "UpdateConversation",
        {"conversationId": args.cid, "annotations": {"pinned": pinned}},
        timeout=15,
    )
    print(json.dumps({
        "id": res.get("id"),
        "title": res.get("annotations", {}).get("title"),
        "pinned": res.get("annotations", {}).get("pinned"),
    }, ensure_ascii=False))
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    state_model = None
    min_doc_mtime = args.min_mtime
    planned_doc = None
    root_lineage_id = None
    generation = None
    if args.state:
        try:
            st = read_state_safe(pathlib.Path(args.state))
            slot = next(
                (s for s in st.get("slots", []) if s["conversation_id"] == args.cid or s["name"] == args.cid),
                None,
            )
            if slot:
                state_model = slot.get("model")
                planned_doc = slot.get("planned_handoff_doc")
                root_lineage_id = slot.get("root_lineage_id")
                generation = slot.get("generation")
                if min_doc_mtime is None:
                    req_ts = parse_iso_ts(
                        slot.get("handoff_initial_requested_at") or slot.get("handoff_requested_at")
                    )
                    if req_ts is not None:
                        min_doc_mtime = req_ts - 5.0
        except Exception:
            pass

    res = read_last_planner_full(
        args.cid,
        brain_root,
        state_model=state_model,
        min_doc_mtime=min_doc_mtime,
    )
    if "error" in res:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    doc_path = _select_handoff_doc_path(
        res.get("referenced_md_files", []),
        planned_doc=planned_doc,
        root_lineage_id=root_lineage_id,
        generation=generation,
    )
    doc_content = ""
    if doc_path and doc_path.exists():
        try:
            doc_content = doc_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            doc_content = ""
        doc_validation = validate_handoff_doc(
            doc_path,
            min_mtime=min_doc_mtime,
            expected_from_cid=args.cid,
            require_six_sections=False,
        )
    else:
        doc_validation = {
            "valid": False,
            "exists": False,
            "reason": "no_existing_md_referenced",
        }

    opening_prompt = extract_opening_prompt(str(res.get("content") or ""), doc_content=doc_content)
    res["min_doc_mtime"] = min_doc_mtime
    res["primary_handoff_doc"] = str(doc_path) if doc_path else None
    res["handoff_doc_validation"] = doc_validation
    res["extracted_opening_prompt"] = opening_prompt
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    db_path = _resolve_db_path(args)
    res = read_transcript_tail(args.cid, get_brain_root(), n=args.n)
    try:
        res["lock"] = inspect_lock(args.cid, db_path=db_path)
    except Exception:
        res["lock"] = None
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    sp = pathlib.Path(args.state)
    if not args.all and not args.slot:
        print("Provide either a slot name or --all", file=sys.stderr)
        return 1

    # Defect 1 fix: unknown --ui-model warns and preserves existing model instead of failing
    model_mapping_warning: str | None = None
    resolved_model = args.model
    if not resolved_model and args.ui_model:
        resolved_model = map_ui_model_name(args.ui_model)
        if not resolved_model:
            model_mapping_warning = (
                f"Could not map --ui-model {args.ui_model!r}; keeping existing model"
            )

    # Pre-read current ctx and ledger revision outside state lock when needed
    ctx_by_cid: dict[str, int] = {}
    stall_ledger_by_cid: dict[str, tuple[str, int | None]] = {}
    need_ctx_preread = bool(args.force_injected and args.ctx is None)
    need_stall_preread = bool(args.stall_nudge_step is not None or args.reset_stall_nudges)
    if need_ctx_preread or need_stall_preread:
        try:
            snap = read_state_safe(sp)
            cand = snap.get("slots", []) if args.all else [s for s in snap.get("slots", []) if s["name"] == args.slot]
            cache = TranscriptCache() if need_ctx_preread else None
            for s in cand:
                c = s.get("conversation_id")
                if not c:
                    continue
                if cache is not None:
                    cur_ctx = int(cache.read_stats(c, brain_root).get("ctx") or 0)
                    if cur_ctx > 0:
                        ctx_by_cid[c] = cur_ctx
                if need_stall_preread:
                    root_id_s, ldg = _load_slot_task_ledger(s, c, db_path)
                    stall_ledger_by_cid[c] = (
                        root_id_s,
                        int(ldg["revision"]) if (ldg is not None and ldg.get("revision") is not None) else None,
                    )
        except Exception:
            pass

    result_box: dict[str, Any] = {"not_found": False, "targets": []}

    def _apply_mark(state: dict[str, Any]) -> None:
        if args.all:
            targets = state.get("slots", [])
        else:
            targets = [s for s in state.get("slots", []) if s["name"] == args.slot]
        if not targets:
            result_box["not_found"] = True
            return

        ts_now = now_iso()
        for slot in targets:
            if args.status:
                slot["status"] = args.status
            if resolved_model:
                slot["model"] = resolved_model
            if args.request_id is not None:
                slot["handoff_request_id"] = args.request_id
            if args.planned_doc is not None:
                slot["planned_handoff_doc"] = args.planned_doc
            if args.sent_step is not None:
                slot["handoff_sent_after_step"] = args.sent_step
                slot["handoff_wait_after_step"] = None
                slot["handoff_requested_at"] = ts_now
                # P1-2: anchor initial handoff request timestamp separately from timeout refreshes
                slot["handoff_initial_requested_at"] = ts_now
                slot["force_injected_at"] = None
                slot["force_inject_count"] = 0
                slot["last_force_inject_ctx"] = 0
            if args.wait_after_step is not None:
                slot["handoff_wait_after_step"] = args.wait_after_step
                if not args.clear_timeout:
                    if not slot.get("handoff_initial_requested_at") and slot.get("handoff_requested_at"):
                        slot["handoff_initial_requested_at"] = slot["handoff_requested_at"]
                    slot["handoff_requested_at"] = ts_now
            if args.refresh_timeout:
                if not slot.get("handoff_initial_requested_at") and slot.get("handoff_requested_at"):
                    slot["handoff_initial_requested_at"] = slot["handoff_requested_at"]
                slot["handoff_requested_at"] = ts_now
            if args.clear_timeout:
                if not slot.get("handoff_initial_requested_at") and slot.get("handoff_requested_at"):
                    slot["handoff_initial_requested_at"] = slot["handoff_requested_at"]
                slot["handoff_requested_at"] = None
            if args.force_injected:
                slot["force_injected_at"] = ts_now
                slot["force_inject_count"] = int(slot.get("force_inject_count") or 0) + 1
                if args.ctx is not None:
                    slot["last_force_inject_ctx"] = args.ctx
                else:
                    cur_ctx = ctx_by_cid.get(slot.get("conversation_id", ""), 0)
                    if cur_ctx > 0:
                        slot["last_force_inject_ctx"] = cur_ctx
            if args.reset_nudges:
                slot["consecutive_error_nudges"] = 0
                slot["last_nudged_step"] = None
            if args.nudge_step is not None:
                slot["last_nudged_step"] = args.nudge_step
                slot["consecutive_error_nudges"] = (slot.get("consecutive_error_nudges") or 0) + 1
            # Phase 3 Pillar 3: apply --reset-stall-nudges strictly BEFORE --stall-nudge-step
            if args.reset_stall_nudges:
                slot["consecutive_stall_nudges"] = 0
                slot["last_stall_nudge_step"] = None
                slot["last_stall_nudge_at"] = None
                slot["last_stall_nudge_rev"] = None
            if args.stall_nudge_step is not None:
                slot["last_stall_nudge_step"] = args.stall_nudge_step
                slot["last_stall_nudge_at"] = ts_now
                slot["consecutive_stall_nudges"] = int(slot.get("consecutive_stall_nudges") or 0) + 1
                if args.stall_nudge_rev is not None:
                    slot["last_stall_nudge_rev"] = args.stall_nudge_rev
                else:
                    cid_s = str(slot.get("conversation_id") or "")
                    _, ldg_rev = stall_ledger_by_cid.get(cid_s, ("", None))
                    slot["last_stall_nudge_rev"] = ldg_rev

        result_box["targets"] = [dict(s) for s in targets]

    mutate_state_atomic(sp, _apply_mark)
    if result_box["not_found"]:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    # Best-effort mirror outer stall telemetry into SQLite stall_state_json without bumping revision
    if need_stall_preread:
        for slot_out in result_box["targets"]:
            cid_s = str(slot_out.get("conversation_id") or "")
            rid_s, ldg_rev = stall_ledger_by_cid.get(
                cid_s,
                (str(slot_out.get("root_lineage_id") or ""), None),
            )
            if not rid_s:
                continue
            try:
                if ldg_rev is None and get_task_ledger(rid_s, db_path=db_path) is None:
                    continue
                patch = {
                    "outer_stall_nudges": int(slot_out.get("consecutive_stall_nudges") or 0),
                    "outer_last_nudge_at": slot_out.get("last_stall_nudge_at"),
                    "outer_last_nudge_step": slot_out.get("last_stall_nudge_step"),
                    "outer_last_nudge_rev": slot_out.get("last_stall_nudge_rev"),
                }
                update_task_ledger(
                    rid_s,
                    stall_state_patch=patch,
                    bump_revision=False,
                    updated_by_cid=cid_s or None,
                    db_path=db_path,
                )
            except Exception:
                pass

    targets_out = result_box["targets"]
    if len(targets_out) == 1 and not args.all:
        out_obj: Any = dict(targets_out[0])
        if model_mapping_warning:
            out_obj["model_mapping_warning"] = model_mapping_warning
    else:
        # Preserve list return shape for --all; emit warning to stderr
        out_obj = targets_out
        if model_mapping_warning:
            print(json.dumps({"model_mapping_warning": model_mapping_warning}, ensure_ascii=False), file=sys.stderr)
    print(json.dumps(out_obj, ensure_ascii=False))
    return 0


def cmd_self_update(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    sp = pathlib.Path(args.state)

    model_mapping_warning: str | None = None
    resolved_model = args.model
    if not resolved_model and args.ui_model:
        resolved_model = map_ui_model_name(args.ui_model)
        if not resolved_model:
            model_mapping_warning = (
                f"Could not map --ui-model {args.ui_model!r}; keeping existing model"
            )

    result_box: dict[str, Any] = {}

    def _update_self(state: dict[str, Any]) -> None:
        self_cfg = state["self"]
        old_cid = self_cfg.get("conversation_id")
        prevs = self_cfg.setdefault("previous_conversation_ids", [])
        if old_cid and old_cid != args.cid and old_cid not in prevs:
            prevs.append(old_cid)
        self_cfg["conversation_id"] = args.cid
        self_cfg["generation"] = (
            args.generation if args.generation is not None else (self_cfg.get("generation") or 1) + 1
        )
        if resolved_model:
            self_cfg["model"] = resolved_model
        result_box["old_cid"] = old_cid
        result_box["self_cfg"] = dict(self_cfg)
        result_box["silent_mode"] = bool(state.get("silent_mode"))

    mutate_state_atomic(sp, _update_self)

    self_cfg = result_box["self_cfg"]
    old_cid = result_box["old_cid"]
    role_flag = write_monitor_role_flag(args.cid, brain_root)
    old_lin = get_session_lineage(old_cid, db_path=db_path) if old_cid else None
    root_id = (old_lin.get("root_lineage_id") if old_lin else None) or old_cid or args.cid
    # P0-4: mark retired old monitor row with handed_off_at so stale monitors never override new ones
    if old_cid and old_cid != args.cid and hasattr(_lineage_db, "mark_monitor_handed_off"):
        try:
            _lineage_db.mark_monitor_handed_off(old_cid, db_path=db_path)
        except Exception:
            pass
    lang = _resolve_lang(args, db_path)
    upsert_session_lineage(
        args.cid,
        project_id=self_cfg.get("project_id", ""),
        role="handoff_monitor",
        model_requested=self_cfg.get("model") or DEFAULT_MODEL_FALLBACK,
        orchestrator_enabled=_is_orchestrator_model(self_cfg.get("model")),
        voice_clause=_get_voice_clause(result_box["silent_mode"], lang=lang),
        generation=int(self_cfg["generation"]),
        root_lineage_id=root_id,
        parent_cid=old_cid if old_cid and old_cid != args.cid else None,
        db_path=db_path,
    )

    out = dict(self_cfg)
    out["monitor_role_flag"] = str(role_flag)
    if model_mapping_warning:
        out["model_mapping_warning"] = model_mapping_warning
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _render_handoff_templates(
    *,
    ctx_k: int,
    request_id: str,
    planned_doc: pathlib.Path,
    voice_clause: str,
    active_swarm_workers: list[Any],
    threshold: int = DEFAULT_THRESHOLD,
    force_inject_threshold: int = DEFAULT_FORCE_INJECT_THRESHOLD,
    lang: str = DEFAULT_LANG,
) -> tuple[str, str]:
    is_zh = lang == "zh-CN"
    marker = f"[handoff-req:{request_id}]"
    threshold_k = max(1, int(round(threshold / 1000.0)))
    force_k = max(1, int(round(force_inject_threshold / 1000.0)))
    near_limit_k = max(threshold_k, force_k - 20)
    worker_labels = []
    for w in active_swarm_workers:
        if isinstance(w, dict):
            worker_labels.append(str(w.get("name") or w.get("id") or w))
        else:
            worker_labels.append(str(w))

    skill_path = _get_handoff_plugin_skill_path()

    if is_zh:
        near_limit_note = (
            f"（上下文接近 {force_k}k 强注上限，写交接时直接基于现有上下文，少读大文件避免超窗或缓存断崖。）"
            if ctx_k >= near_limit_k
            else ""
        )
        swarm_note_a = (
            f"\n[Swarm 安全收束提醒] 检测到活跃 Swarm Worker（{', '.join(worker_labels)}）。"
            "请先等待收尾并 `kill`，无法立即结束的请在交接文档中写明各 Worker 状态与分工。"
            if worker_labels
            else ""
        )
        # Template B MUST remain strictly single-line to avoid premature paste submission in desktop chat boxes
        swarm_note_b = (
            f"（活跃 Swarm Worker：{', '.join(worker_labels)}，请先收尾/kill 或记清状态）"
            if worker_labels
            else ""
        )
        path_override_clause = (
            f"交接文档路径以本指令指定的规范路径为准（覆盖 /handoff 默认 %TEMP% 约定）：`{planned_doc}`"
            "（仅当该目录不可写时回退 `%TEMP%`）。"
        )
        marker_hygiene_clause = (
            f"最终回复中请把给新会话的完整开场提示词严格包裹在各自独占一行的 `{HANDOFF_PROMPT_BEGIN}` 与 `{HANDOFF_PROMPT_END}` 标记之间"
            "（切勿在正文说明文字中复述这两个标记）；"
            f"开场提示词写明：读完交接文档后若有未完成步骤请直接从断点继续推进（遵循既有约束无需等待确认；{voice_clause}），若正等待用户决策则汇报就绪待命。"
        )
        skill_ref = (
            f"请读取 `{skill_path}`，按 `/handoff` 技能与全局六项交接规范生成交接文档。"
            if skill_path.exists()
            else "请按全局六项交接规范生成交接文档。"
        )
        template_a = (
            f"[受用户委托的会话监控通知] {marker} 你当前上下文已超过 {threshold_k}k tokens（当前约 {ctx_k}k）。"
            "请先完成手头当前这一步任务收尾再暂停，不要开启新的大步骤（确保正在写入的文件、脚本或进度状态干净完整，不要留在半截；"
            "如有未完成的 schedule 定时任务请一并取消，如有运行中的后台子任务/Swarm 请先收尾或记清状态避免与新会话冲突）。"
            f"{near_limit_note}{swarm_note_a}\n\n"
            f"当前步收尾完成后，{skill_ref}{path_override_clause}{marker_hygiene_clause}输出完开场提示词后请彻底暂停。"
        )
        template_b = (
            f"/handoff {marker} 当前上下文约 {ctx_k}k，请先收尾当前步再暂停、勿开新大步骤并取消未完成 schedule"
            f"{swarm_note_b}{near_limit_note}。按全局六项交接规范写文档，{path_override_clause}"
            f"{marker_hygiene_clause}输出完毕后彻底暂停。"
        ).replace("\r", " ").replace("\n", " ")
        return template_a, template_b

    near_limit_note = (
        f" (Context is approaching the {force_k}k force-inject limit; write the handoff directly from current context and avoid reading large files to prevent overflow or a cache cliff.)"
        if ctx_k >= near_limit_k
        else ""
    )
    swarm_note_a = (
        f"\n[Swarm Safe Wrap-Up Notice] Active Swarm workers detected ({', '.join(worker_labels)}). "
        "Wait for them to finish and `kill` them first; if any cannot stop immediately, record each worker's status and assignment in the handoff document."
        if worker_labels
        else ""
    )
    # Template B MUST remain strictly single-line to avoid premature paste submission in desktop chat boxes
    swarm_note_b = (
        f" (active Swarm workers: {', '.join(worker_labels)} — wrap up/kill first or document status)"
        if worker_labels
        else ""
    )
    path_override_clause = (
        f"Save the handoff document to this canonical path (overriding /handoff's default %TEMP% path): `{planned_doc}` "
        "(fall back to `%TEMP%` only if that directory is not writable). "
    )
    marker_hygiene_clause = (
        f"In your final reply, wrap the complete opening prompt for the continuation session strictly between standalone lines `{HANDOFF_PROMPT_BEGIN}` and `{HANDOFF_PROMPT_END}` "
        "(never repeat those two markers inline in explanatory prose). "
        f"State in the opening prompt: after reading the handoff document, resume directly from the breakpoint if unfinished steps remain "
        f"(follow established constraints without waiting for confirmation; {voice_clause}), or report ready and stand by if waiting on a user decision. "
    )
    skill_ref = (
        f"read `{skill_path}` and write a 6-section handoff document following `/handoff` and the 6-section specification. "
        if skill_path.exists()
        else "write a complete 6-section handoff document. "
    )
    template_a = (
        f"[Session Monitor Notice] {marker} Your context has exceeded {threshold_k}k tokens (currently ~{ctx_k}k). "
        "Finish your current atomic step cleanly and pause—do not start any new major phase (leave files, scripts, and state clean, "
        "cancel any pending `schedule` timers, and wrap up background subagents/Swarm workers to avoid conflicts with the continuation session)."
        f"{near_limit_note}{swarm_note_a}\n\n"
        f"Once the current step is wrapped up, {skill_ref}{path_override_clause}{marker_hygiene_clause}Stop completely after outputting the opening prompt."
    )
    template_b = (
        f"/handoff {marker} Context is ~{ctx_k}k: finish current step cleanly, do not start new phases, and cancel active schedule timers"
        f"{swarm_note_b}{near_limit_note}. Write a 6-section handoff document; {path_override_clause}"
        f"{marker_hygiene_clause}Stop completely after outputting."
    ).replace("\r", " ").replace("\n", " ")

    return template_a, template_b


def cmd_prepare_handoff(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    sp = pathlib.Path(args.state)
    state = read_state_safe(sp)
    slot = next((s for s in state["slots"] if s["name"] == args.slot), None)
    if not slot:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    cid = slot["conversation_id"]
    lock = inspect_lock(cid, db_path=db_path)
    leaf = resolve_leaf_descendant(cid, db_path=db_path)
    lock_state = lock.get("state") if lock else None
    lock_blocked = bool(
        lock
        and (
            (lock_state == "preparing" and bool(lock.get("lease_active")))
            or lock_state in ("created", "committed")
        )
    )

    swarm_info = inspect_swarm_and_subagents(cid, brain_root)
    active_swarm_workers = _extract_active_swarm_workers(swarm_info)

    parent_orch = _resolve_parent_orchestrator(cid, db_path)
    tr = TranscriptCache().read_stats(
        cid,
        brain_root,
        state_model=slot.get("model"),
        parent_orchestrator=parent_orch,
    )
    ctx = int(tr.get("ctx") or 0)
    ctx_k = int(round(ctx / 1000.0))
    last_step = int(tr.get("last_step") if tr.get("last_step") is not None else -1)

    lin = get_session_lineage(cid, db_path=db_path)
    root_lineage_id = (lin.get("root_lineage_id") if lin else None) or slot.get("root_lineage_id") or cid
    current_gen = int((lin.get("generation") if lin else None) or slot.get("generation") or 1)

    # P1-P1-5: compute canonical doc path without creating orphan empty directories upfront
    planned_doc = get_default_handoffs_dir() / root_lineage_id / f"gen{current_gen}.md"

    request_id = f"hreq_{uuid.uuid4().hex[:8]}"
    delivery_mode = args.delivery_mode or slot.get("delivery_mode") or "send_message"
    voice_clause = _get_voice_clause(bool(state.get("silent_mode")), lang=lang)

    def_th, def_force_th = get_default_outer_thresholds(db_path)
    slot_threshold = int(slot.get("threshold") or def_th)
    slot_force_threshold = int(slot.get("force_inject_threshold") or def_force_th)
    template_a, template_b = _render_handoff_templates(
        ctx_k=ctx_k,
        request_id=request_id,
        planned_doc=planned_doc,
        voice_clause=voice_clause,
        active_swarm_workers=active_swarm_workers,
        threshold=slot_threshold,
        force_inject_threshold=slot_force_threshold,
        lang=lang,
    )
    prompt_text = template_a if delivery_mode == "send_message" else template_b

    mark_args = [
        "mark",
        "--state",
        str(args.state),
        args.slot,
        "--status",
        "handoff_requested",
        "--sent-step",
        str(last_step),
        "--request-id",
        request_id,
        "--planned-doc",
        str(planned_doc),
    ]
    helper_script = str(pathlib.Path(__file__).resolve())
    mark_cmd = (
        f'python -X utf8 "{helper_script}" mark --state "{args.state}" {args.slot} '
        f'--status handoff_requested --sent-step {last_step} --request-id {request_id} '
        f'--planned-doc "{planned_doc}"'
    )

    print(json.dumps({
        "slot": args.slot,
        "cid": cid,
        "root_lineage_id": root_lineage_id,
        "generation": current_gen,
        "delivery_mode": delivery_mode,
        "lang": lang,
        "request_id": request_id,
        "marker": f"[handoff-req:{request_id}]",
        "planned_handoff_doc": str(planned_doc),
        "ctx": ctx,
        "ctx_k": ctx_k,
        "last_step": last_step,
        "voice_clause": voice_clause,
        "lock": lock,
        "lock_blocked": lock_blocked,
        "leaf_descendant": leaf,
        "swarm": swarm_info,
        "active_swarm_workers": active_swarm_workers,
        "prompt_text": prompt_text,
        "template_a": template_a,
        "template_b": template_b,
        "mark_args": mark_args,
        "mark_command": mark_cmd,
    }, ensure_ascii=False, indent=2))
    return 0


def _render_stall_nudge_templates(
    *,
    nudge_id: str,
    attempt: int,
    max_attempts: int,
    ledger_rev: int,
    unfinished_count: int,
    unfinished_items: list[dict[str, Any]],
    active_item: dict[str, Any] | None,
    lang: str = DEFAULT_LANG,
) -> tuple[str, str]:
    is_zh = lang == "zh-CN"
    marker = f"[stall-nudge:{nudge_id}]"
    eff_active = active_item or (unfinished_items[0] if unfinished_items else None)
    act_id = str((eff_active or {}).get("id") or "next").strip()
    act_title = (
        str((eff_active or {}).get("title") or "")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )
    if len(act_title) > 100:
        act_title = act_title[:97].rstrip() + "..."

    top_items = unfinished_items[:3]
    if is_zh:
        top3_str = "；".join(
            f"{str(it.get('id') or '')}「{str(it.get('title') or '').replace(chr(13), ' ').replace(chr(10), ' ').strip()}」（{str(it.get('status') or 'pending')}）"
            for it in top_items
        )
        template_a = (
            f"[会话监控 · 任务停顿恢复] {marker}（第 {attempt}/{max_attempts} 次）\n"
            f"检测到本自治会话已空闲停顿，但任务台账（rev {ledger_rev}）尚有 {unfinished_count} 项未完成：{top3_str}。\n"
            f"Step-0 核验：请先检查本地文件与 Git 实际状态以避免重复写入，再立即从当前项（{act_id}「{act_title}」）继续推进。\n"
            "完成条目后请更新台账；若当前确在等待用户决策或需暂停，请将台账切换为 `--mode awaiting_user` 或 `--mode paused` 以停止续推提醒。"
        )
        template_b = (
            f"[会话监控 · 任务停顿恢复] {marker}（第 {attempt}/{max_attempts} 次）"
            f"任务台账（rev {ledger_rev}）尚有 {unfinished_count} 项未完成（下一项：{act_id}「{act_title}」）。"
            "请先核验本地文件与 Git 状态防重复写入，再立即继续推进；"
            "若需等用户决策请将台账切为 --mode awaiting_user 或 --mode paused。"
        ).replace("\r", " ").replace("\n", " ")
        return template_a, template_b

    top3_str = "; ".join(
        f'{str(it.get("id") or "")} "{str(it.get("title") or "").replace(chr(13), " ").replace(chr(10), " ").strip()}" ({str(it.get("status") or "pending")})'
        for it in top_items
    )
    template_a = (
        f"[Session Monitor · Task Stall Recovery] {marker} (Attempt {attempt}/{max_attempts})\n"
        f"This autonomous session has been idle while the Task Ledger (rev {ledger_rev}) still has {unfinished_count} unfinished item(s): {top3_str}.\n"
        f'Step-0 check: inspect local file/git state first to avoid duplicate side effects, then immediately resume from the active item ({act_id} "{act_title}").\n'
        "After finishing items, update the Task Ledger; if you are intentionally waiting on a user decision or paused, update the ledger to `--mode awaiting_user` or `--mode paused` so supervision stops nudging."
    )
    template_b = (
        f"[Session Monitor · Task Stall Recovery] {marker} (Attempt {attempt}/{max_attempts}) "
        f'Task Ledger (rev {ledger_rev}) still has {unfinished_count} unfinished item(s) (next: {act_id} "{act_title}"). '
        "Check local workspace/git state first to avoid duplicate writes, then resume immediately; "
        "if waiting on user decision, switch ledger to --mode awaiting_user or --mode paused."
    ).replace("\r", " ").replace("\n", " ")
    return template_a, template_b


def cmd_prepare_stall_nudge(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    sp = pathlib.Path(args.state)
    state = read_state_safe(sp)
    slot = next((s for s in state.get("slots", []) if s["name"] == args.slot), None)
    if not slot:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    cid = slot["conversation_id"]
    delivery_mode = args.delivery_mode or slot.get("delivery_mode") or "send_message"
    lin = get_session_lineage(cid, db_path=db_path)
    root_lineage_id, ledger = _load_slot_task_ledger(slot, cid, db_path, lin=lin)

    lock = inspect_lock(cid, db_path=db_path)
    leaf = resolve_leaf_descendant(cid, db_path=db_path)
    lock_state = lock.get("state") if lock else None
    lock_blocked = bool(
        lock
        and (
            (lock_state == "preparing" and bool(lock.get("lease_active")))
            or lock_state in ("created", "committed", "revisited")
        )
    )

    swarm_info = inspect_swarm_and_subagents(cid, brain_root)
    active_swarm_workers = _extract_active_swarm_workers(swarm_info)

    parent_orch = _resolve_parent_orchestrator(cid, db_path)
    tr = TranscriptCache().read_stats(
        cid,
        brain_root,
        state_model=slot.get("model"),
        parent_orchestrator=parent_orch,
    )
    last_step = int(tr.get("last_step") if tr.get("last_step") is not None else -1)
    ctx_state = _read_ctx_state_safe(cid, brain_root)

    def _emit_skip(reason: str) -> int:
        print(json.dumps({
            "should_nudge": False,
            "skip_reason": reason,
            "slot": args.slot,
            "cid": cid,
            "root_lineage_id": root_lineage_id,
            "delivery_mode": delivery_mode,
            "lang": lang,
            "ledger_revision": int(ledger["revision"]) if ledger else None,
            "execution_mode": ledger.get("execution_mode") if ledger else None,
            "last_step": last_step,
            "lock_blocked": lock_blocked,
            "active_swarm_workers": active_swarm_workers,
        }, ensure_ascii=False, indent=2))
        return 0

    if slot.get("status", "watching") != "watching":
        return _emit_skip(f"slot_status_{slot.get('status')}")
    if leaf and leaf.get("cid") and leaf["cid"] != cid:
        return _emit_skip("leaf_descendant_exists")
    if lock_blocked:
        return _emit_skip("lock_blocked")
    if (brain_root / cid / "scratch" / "handed_off.lock").is_file():
        return _emit_skip("handed_off_lock_exists")
    if ledger is None:
        return _emit_skip("no_task_ledger")
    if str(ledger.get("execution_mode") or "") != "autonomous":
        return _emit_skip(f"ledger_mode_{ledger.get('execution_mode')}")

    summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
    if int(summary.get("actionable_count") or 0) <= 0:
        return _emit_skip("no_actionable_items")
    if active_swarm_workers:
        return _emit_skip("active_swarm_workers")
    if tr.get("has_terminal_error"):
        return _emit_skip("terminal_error")
    if tr.get("last_canceled"):
        return _emit_skip("last_canceled")
    if tr.get("has_pending_background_task"):
        return _emit_skip("pending_background_task")
    if tr.get("in_plan_mode"):
        return _emit_skip("in_plan_mode")
    if tr.get("last_planner_called_ask_question"):
        return _emit_skip("ask_question_pending")
    ctx_veto = _has_ctx_state_stop_veto(ctx_state, tr)
    if ctx_veto is not None:
        return _emit_skip(ctx_veto)

    # Recompute recovered identically to sentinel.py (P1-5)
    stored_nudges = int(slot.get("consecutive_stall_nudges") or 0)
    last_nudge_step = slot.get("last_stall_nudge_step")
    last_nudge_rev = slot.get("last_stall_nudge_rev")
    ledger_rev = int(ledger.get("revision") or 0)
    last_human_step = int(
        tr.get("last_human_user_step") if tr.get("last_human_user_step") is not None else -1
    )
    recovered = bool(
        stored_nudges > 0
        and (
            (last_nudge_rev is not None and ledger_rev > int(last_nudge_rev))
            or (last_nudge_step is not None and last_human_step > int(last_nudge_step))
        )
    )
    effective_nudges = 0 if recovered else stored_nudges
    if effective_nudges >= MAX_STALL_NUDGES:
        return _emit_skip("max_stall_nudges_reached")

    attempt = effective_nudges + 1
    nudge_id = f"sn_{uuid.uuid4().hex[:8]}"
    marker = f"[stall-nudge:{nudge_id}]"

    raw_items = ledger.get("items") if isinstance(ledger.get("items"), list) else []
    unfinished_items = [
        it
        for it in raw_items
        if isinstance(it, dict) and str(it.get("status") or "pending") not in ("done", "skipped")
    ]
    unfinished_count = int(summary.get("unfinished_count") or len(unfinished_items))
    active_item = summary.get("active_item") if isinstance(summary.get("active_item"), dict) else None

    template_a, template_b = _render_stall_nudge_templates(
        nudge_id=nudge_id,
        attempt=attempt,
        max_attempts=MAX_STALL_NUDGES,
        ledger_rev=ledger_rev,
        unfinished_count=unfinished_count,
        unfinished_items=unfinished_items,
        active_item=active_item,
        lang=lang,
    )
    prompt_text = template_a if delivery_mode == "send_message" else template_b

    mark_args: list[str] = ["mark", "--state", str(args.state), args.slot]
    if recovered:
        mark_args.append("--reset-stall-nudges")
    mark_args.extend([
        "--stall-nudge-step",
        str(last_step),
        "--stall-nudge-rev",
        str(ledger_rev),
    ])
    if args.db:
        mark_args.extend(["--db", str(args.db)])

    helper_script = str(pathlib.Path(__file__).resolve())
    reset_part = " --reset-stall-nudges" if recovered else ""
    db_part = f' --db "{args.db}"' if args.db else ""
    mark_cmd = (
        f'python -X utf8 "{helper_script}" mark --state "{args.state}" {args.slot}'
        f"{reset_part} --stall-nudge-step {last_step} --stall-nudge-rev {ledger_rev}{db_part}"
    )

    print(json.dumps({
        "should_nudge": True,
        "slot": args.slot,
        "cid": cid,
        "root_lineage_id": root_lineage_id,
        "delivery_mode": delivery_mode,
        "lang": lang,
        "nudge_id": nudge_id,
        "marker": marker,
        "attempt": attempt,
        "max_attempts": MAX_STALL_NUDGES,
        "recovered": recovered,
        "ledger_revision": ledger_rev,
        "unfinished_items": unfinished_items,
        "last_step": last_step,
        "lock_blocked": lock_blocked,
        "active_swarm_workers": active_swarm_workers,
        "prompt_text": prompt_text,
        "template_a": template_a,
        "template_b": template_b,
        "mark_args": mark_args,
        "mark_command": mark_cmd,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_build_prompt(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    is_zh = lang == "zh-CN"
    sp = pathlib.Path(args.state)
    state = read_state_safe(sp)
    slot = next((s for s in state["slots"] if s["name"] == args.slot), None)
    if not slot:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    cid = slot["conversation_id"]
    req_ts = parse_iso_ts(
        slot.get("handoff_initial_requested_at") or slot.get("handoff_requested_at")
    )
    min_doc_mtime = (req_ts - 5.0) if req_ts is not None else None

    full = read_last_planner_full(
        cid,
        brain_root,
        state_model=slot.get("model"),
        min_doc_mtime=min_doc_mtime,
    )
    if "error" in full:
        print(json.dumps(full, ensure_ascii=False), file=sys.stderr)
        return 1

    lin = get_session_lineage(cid, db_path=db_path)
    root_lineage_id, ledger = _load_slot_task_ledger(slot, cid, db_path, lin=lin)
    current_gen = int((lin.get("generation") if lin else None) or slot.get("generation") or 1)

    # Pillar 4 cross-project CWD safety: ONLY capture live git fingerprint when --cwd is explicitly passed
    explicit_cwd = getattr(args, "cwd", None)
    breakpoint_fp: dict[str, Any] | None = None
    if explicit_cwd:
        breakpoint_fp = collect_breakpoint_fingerprint(cwd=explicit_cwd, ledger=ledger, cid=cid)
        if ledger is not None:
            try:
                updated_ledger = update_task_ledger(
                    str(ledger["root_lineage_id"]),
                    breakpoint=breakpoint_fp,
                    bump_revision=False,
                    updated_by_cid=cid,
                    db_path=db_path,
                )
                ledger = updated_ledger
            except Exception:
                ledger = dict(ledger)
                ledger["breakpoint"] = breakpoint_fp
    elif isinstance(ledger, dict):
        stored_bp = ledger.get("breakpoint")
        if isinstance(stored_bp, dict) and stored_bp:
            breakpoint_fp = stored_bp

    doc_path = _select_handoff_doc_path(
        full.get("referenced_md_files", []),
        explicit_path=args.handoff_doc,
        planned_doc=slot.get("planned_handoff_doc"),
        root_lineage_id=root_lineage_id,
        generation=current_gen,
    )
    if doc_path is None or not doc_path.exists() or doc_path.stat().st_size == 0:
        print(
            json.dumps({
                "error": "Handoff markdown document not found or empty",
                "slot": args.slot,
                "cid": cid,
                "referenced_md_files": full.get("referenced_md_files", []),
            }, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1

    effective_min_mtime = None if args.handoff_doc else min_doc_mtime
    # P1-1: enforce consistent expected_from_cid=cid check
    doc_validation = validate_handoff_doc(
        doc_path,
        min_mtime=effective_min_mtime,
        expected_from_cid=cid,
        require_six_sections=False,
    )
    if not args.handoff_doc and isinstance(doc_validation, dict) and doc_validation.get("valid") is False:
        print(
            json.dumps({
                "error": "Handoff markdown validation failed",
                "handoff_doc": str(doc_path),
                "validation": doc_validation,
            }, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1

    raw_doc_content = doc_path.read_text(encoding="utf-8", errors="replace")
    model_ev = full.get("model_evidence") or {}
    inferred_model = (
        model_ev.get("inferred_model")
        or full.get("model")
        or slot.get("model")
        or DEFAULT_MODEL_FALLBACK
    )
    orch_enabled = bool(model_ev.get("orchestrator_enabled")) or _is_orchestrator_model(inferred_model)
    voice_clause = _get_voice_clause(bool(state.get("silent_mode")), lang=lang)

    # Inject unified YAML metadata + complete ancestor list idempotently (skip if inner lock owns doc)
    ancestors = get_lineage_ancestors(cid, db_path=db_path, brain_root=brain_root)
    search_cli_path = _detect_search_cli_path()
    task_ledger_cli_path = _detect_task_ledger_cli_path()
    metadata: dict[str, Any] = {
        "handoff_schema": "2.1",
        "lineage_id": root_lineage_id,
        "root_lineage_id": root_lineage_id,
        "from_cid": cid,
        "generation": current_gen,
        "next_generation": current_gen + 1,
        "project_id": slot.get("project_id", ""),
        "model_requested": inferred_model,
        "model": inferred_model,
        "orchestrator_enabled": orch_enabled,
        "request_id": slot.get("handoff_request_id") or "",
        "voice_clause": voice_clause,
        "created_at": now_iso(),
    }
    if search_cli_path:
        metadata["search_cli_path"] = search_cli_path
    if ledger is not None:
        if ledger.get("mirror_path"):
            metadata["task_ledger_path"] = str(ledger["mirror_path"])
        if ledger.get("execution_mode"):
            metadata["execution_mode"] = str(ledger["execution_mode"])

    active_lock = inspect_lock(cid, db_path=db_path)
    inner_lock_active = bool(
        active_lock
        and active_lock.get("initiator") == "inner"
        and (
            (active_lock.get("state") == "preparing" and active_lock.get("lease_active"))
            or active_lock.get("state") in ("created", "committed")
        )
    )
    if not inner_lock_active:
        inject_handoff_metadata_and_ancestors(doc_path, metadata, ancestors)

    # P0-2 + P2-1: read transcript_full.jsonl & isolate overflow_dir under canonical handoffs root
    entries = read_entries_prefer_full(cid, brain_root)
    root_anchor_override = lin.get("root_anchor_text") if lin else None
    overflow_dir = get_default_handoffs_dir() / root_lineage_id / "anchors"

    # Pillar 1: Detect unanswered user question / stop / unacted directive & hoist P0 banner above opening_prompt
    pending_turn = detect_pending_user_turn(
        entries,
        max_chars=800,
        overflow_dir=overflow_dir,
        cid=cid,
        lang=lang,
    )
    p0_banner = render_p0_pending_banner(pending_turn, lang=lang, max_total_chars=1100)

    # Extract opening prompt (strict line-anchored HANDOFF_PROMPT_BEGIN/END preferred)
    extracted_prompt = extract_opening_prompt(str(full.get("content") or ""), doc_content=raw_doc_content)
    ledger_mode_low = str(ledger.get("execution_mode") or "").lower() if ledger is not None else ""
    if extracted_prompt and extracted_prompt.strip():
        opening_prompt = _reconcile_voice_clause(extracted_prompt.strip(), voice_clause)
    elif ledger is not None and ledger_mode_low in ("awaiting_user", "paused"):
        if is_zh:
            opening_prompt = (
                f"请先完整读取交接文档 `{doc_path}`，核对当前进展、已定约束与未决项。"
                f"读完后请清晰汇总待用户决策或暂停状态并待命等待用户回复（{voice_clause}）。"
            )
        else:
            opening_prompt = (
                f"Please read the handoff document `{doc_path}` in full first to review current progress, established constraints, and pending items. "
                f"After reading the handoff document, clearly summarize the pending decision or paused state and stand by for the user ({voice_clause})."
            )
    elif is_zh:
        opening_prompt = (
            f"请先完整读取交接文档 `{doc_path}`，核对当前进展、已定约束与未决项。"
            f"读完交接文档后，若有未完成步骤请直接从断点继续推进（遵循既有方案与约束，无需停下来等待确认；{voice_clause}），"
            "若正等待用户决策则汇报就绪待命。"
        )
    else:
        opening_prompt = (
            f"Please read the handoff document `{doc_path}` in full first to review current progress, established constraints, and pending items. "
            f"After reading the handoff document, resume directly from the breakpoint if unfinished steps remain "
            f"(follow established decisions and constraints without stopping for confirmation; {voice_clause}), "
            "or report ready and stand by if waiting on a user decision."
        )

    # Pillar 2: Reconcile opening prompt against authoritative Task Ledger execution_mode
    reconciled_opening, contract_banner = reconcile_execution_contract(
        opening_prompt,
        ledger,
        lang=lang,
        task_ledger_cli_path=task_ledger_cli_path,
        cid_hint=cid,
    )

    # Pillar 4: Shell-portable Step-0 Pre-Mutation Verification clause (--root-lineage-id)
    has_bp_signal = bool(
        isinstance(breakpoint_fp, dict)
        and (breakpoint_fp.get("is_git_repo") or breakpoint_fp.get("pending_idempotency_checks"))
    )
    step0_clause: str | None = None
    if ledger is not None or has_bp_signal:
        step0_clause = render_step0_verification_clause(
            root_lineage_id=root_lineage_id,
            task_ledger_cli_path=task_ledger_cli_path,
            lang=lang,
        )

    # Reserve exact overhead for RUNTIME_ANCHOR header + footer so total block <= 4,000 chars
    header_lines = _build_anchor_header_lines(
        root_lineage_id=root_lineage_id,
        generation=current_gen,
        doc_path=doc_path,
        voice_clause=voice_clause,
        search_cli_path=search_cli_path,
        lang=lang,
    )
    header_probe = "\n".join(header_lines + [RUNTIME_ANCHOR_END])
    inner_budget = max(400, _HARD_ANCHOR_BLOCK_CAP - len(header_probe) - 80)

    anchors_res = _call_extract_structured_anchors(
        entries,
        root_anchor_override=root_anchor_override,
        max_recent=2,
        per_item_cap=min(1500, inner_budget),
        total_cap=inner_budget,
        overflow_dir=overflow_dir,
        cid=cid,
        lang=lang,
    )
    root_anchor_text = _extract_root_anchor_text(anchors_res) or (
        root_anchor_override.strip() if root_anchor_override else None
    )
    recent_directives = _extract_recent_directives(anchors_res)
    anchor_block = render_runtime_anchor_block(
        header_lines=header_lines,
        root_anchor=root_anchor_text,
        recent_directives=recent_directives,
        ledger=ledger,
        breakpoint_fp=breakpoint_fp,
        task_ledger_cli_path=task_ledger_cli_path,
        hard_cap=_HARD_ANCHOR_BLOCK_CAP,
        lang=lang,
    )

    # Deterministic continuation prompt order (P0 -> Execution Contract + opening_prompt -> Step-0 -> RUNTIME_ANCHOR)
    parts: list[str] = []
    if p0_banner:
        parts.append(p0_banner)
    parts.append(reconciled_opening)
    if step0_clause:
        parts.append(step0_clause)
    parts.append(anchor_block)
    final_prompt = "\n\n".join(p for p in parts if p).strip() + "\n"

    out_path = pathlib.Path(args.out)
    atomic_write_text(out_path, final_prompt)

    print(json.dumps({
        "slot": args.slot,
        "cid": cid,
        "lang": lang,
        "out_file": str(out_path),
        "handoff_doc": str(doc_path),
        "handoff_doc_validation": doc_validation,
        "root_lineage_id": root_lineage_id,
        "generation": current_gen,
        "ancestors_count": len(ancestors),
        "opening_prompt_extracted": bool(extracted_prompt),
        "opening_prompt_chars": len(opening_prompt),
        "anchor_block_chars": len(anchor_block),
        "total_prompt_chars": len(final_prompt),
        "voice_clause": voice_clause,
        "inferred_model": inferred_model,
        "orchestrator_enabled": orch_enabled,
        "model_evidence": model_ev,
        "anchors": anchors_res,
        "pending_user_turn": pending_turn,
        "p0_hoisted": bool(p0_banner),
        "task_ledger_present": ledger is not None,
        "task_ledger_path": str(ledger["mirror_path"]) if (ledger and ledger.get("mirror_path")) else None,
        "execution_mode": ledger.get("execution_mode") if ledger else None,
        "ledger_revision": ledger.get("revision") if ledger else None,
        "execution_contract_applied": bool(contract_banner),
        "breakpoint_captured": breakpoint_fp is not None,
        "breakpoint": breakpoint_fp,
        "step0_clause_applied": bool(step0_clause),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    db_path = _resolve_db_path(args)
    sp = pathlib.Path(args.state)
    snap = read_state_safe(sp)
    slot_snap = next((s for s in snap.get("slots", []) if s["name"] == args.slot), None)
    if not slot_snap:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    old_cid = slot_snap["conversation_id"]
    leaf = resolve_leaf_descendant(old_cid, db_path=db_path)
    if not leaf or not leaf.get("cid") or leaf["cid"] == old_cid:
        print(json.dumps({
            "adopted": False,
            "slot": args.slot,
            "cid": old_cid,
            "generation": slot_snap.get("generation"),
            "reason": "already_at_leaf",
        }, ensure_ascii=False))
        return 0

    result_box: dict[str, Any] = {}

    def _apply_adopt(state: dict[str, Any]) -> None:
        target = next((s for s in state.get("slots", []) if s["name"] == args.slot), None)
        if target is None:
            result_box["not_found"] = True
            return
        _apply_slot_adoption_record(target, leaf, db_path=db_path)
        result_box["slot"] = dict(target)

    mutate_state_atomic(sp, _apply_adopt)
    if result_box.get("not_found"):
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    updated = result_box["slot"]
    print(json.dumps({
        "adopted": True,
        "slot": args.slot,
        "old_cid": old_cid,
        "new_cid": updated["conversation_id"],
        "root_lineage_id": updated.get("root_lineage_id"),
        "generation": updated["generation"],
        "model": updated.get("model"),
        "chain": leaf.get("chain"),
    }, ensure_ascii=False))
    return 0


def resolve_latest_model(
    cli_model: str | None,
    ui_model: str | None,
    old_cid: str,
    state_model: str | None,
    brain_root: pathlib.Path,
    *,
    parent_orchestrator: bool | None = None,
) -> tuple[str, str, bool]:
    if cli_model:
        return cli_model, "cli", _is_orchestrator_model(cli_model)
    if ui_model:
        mapped = map_ui_model_name(ui_model)
        if mapped:
            return mapped, "ui_model", _is_orchestrator_model(mapped)
    p = brain_root / old_cid / ".system_generated" / "logs" / "transcript.jsonl"
    entries = parse_transcript_entries(p)
    ev = analyze_model_evidence(
        entries,
        state_model=state_model,
        parent_orchestrator=parent_orchestrator,
    )
    inferred = str(ev["inferred_model"])
    orch_enabled = bool(ev.get("orchestrator_enabled")) or _is_orchestrator_model(inferred)
    return inferred, str(ev["inference_reason"]), orch_enabled


def _ensure_handed_off_lock_file(
    brain_root: pathlib.Path,
    old_cid: str,
    new_cid: str,
    *,
    root_id: str,
    generation: int,
    request_id: str,
    handoff_doc: str | None,
    initiator: str,
) -> None:
    """Backfill handed_off.lock on already_committed recovery if missing on disk."""
    old_dir = brain_root / old_cid
    if not (old_dir.exists() and old_dir.is_dir()):
        return
    lock_target = old_dir / "scratch" / "handed_off.lock"
    if lock_target.exists():
        return
    payload = {
        "old_cid": old_cid,
        "new_cid": new_cid,
        "request_id": request_id,
        "root_lineage_id": root_id,
        "generation": generation,
        "handoff_doc_path": handoff_doc,
        "handoff_initiator": initiator,
        "committed_at": now_iso(),
    }
    try:
        atomic_write_text(lock_target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def cmd_spawn(args: argparse.Namespace) -> int:
    brain_root = get_brain_root()
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    sp = pathlib.Path(args.state)
    snap = read_state_safe(sp)
    slot = next((s for s in snap.get("slots", []) if s["name"] == args.slot), None)
    if not slot:
        print(f"Slot not found: {args.slot}", file=sys.stderr)
        return 1

    old_cid = slot["conversation_id"]
    # P0-3 (10): migrate any legacy V2 slot["history"] into lineage.sqlite BEFORE spawn/slimming
    history_migrated = _migrate_slot_history_to_lineage(slot, db_path)

    # P1-6: only require prompt_file upfront if lock is not already created/committed
    pre_lock = inspect_lock(old_cid, db_path=db_path)
    pre_state = pre_lock.get("state") if pre_lock else None
    prompt_text = ""
    prompt_path = pathlib.Path(args.prompt_file)
    if pre_state not in ("created", "committed"):
        if not prompt_path.exists():
            print(f"Prompt file not found: {args.prompt_file}", file=sys.stderr)
            return 1
        prompt_text = prompt_path.read_text(encoding="utf-8").strip()
        if not prompt_text:
            print("Prompt file is empty", file=sys.stderr)
            return 1

    # Defect 1 fix: unknown --ui-model warns and falls back to resolve_latest_model instead of failing
    model_mapping_warning: str | None = None
    if args.ui_model and not args.model and not map_ui_model_name(args.ui_model):
        model_mapping_warning = (
            f"Could not map --ui-model {args.ui_model!r}; falling back to resolve_latest_model"
        )

    lin = get_session_lineage(old_cid, db_path=db_path)
    root_id = (lin.get("root_lineage_id") if lin else None) or slot.get("root_lineage_id") or old_cid
    current_gen = int((lin.get("generation") if lin else None) or slot.get("generation") or 1)
    next_gen = current_gen + 1
    title = args.title or format_continuation_title(
        slot.get("label") or args.slot, next_gen, lang=lang, fallback=args.slot
    )

    parent_orch = _resolve_parent_orchestrator(old_cid, db_path)
    model, model_source, orch_enabled = resolve_latest_model(
        args.model,
        args.ui_model,
        old_cid,
        slot.get("model"),
        brain_root,
        parent_orchestrator=parent_orch,
    )

    root_anchor_text = lin.get("root_anchor_text") if lin else None
    if not root_anchor_text:
        old_entries = read_entries_prefer_full(old_cid, brain_root)
        if old_entries:
            root_anchor_text = _extract_root_anchor_text(_call_extract_structured_anchors(old_entries, cid=old_cid))

    req_id = args.request_id or slot.get("handoff_request_id") or f"hreq_{uuid.uuid4().hex[:8]}"
    effective_doc = args.handoff_doc or slot.get("planned_handoff_doc")

    # 3-phase CAS lease acquisition for race-free & crash-idempotent spawning
    acquired, lock_row = acquire_preparing_lease(
        old_cid,
        initiator="outer",
        request_id=req_id,
        doc_path=effective_doc,
        db_path=db_path,
    )

    reused_created_cid = False
    effective_req_id = req_id
    effective_initiator = "outer"
    tags = [f"lineage:{root_id}", f"parent:{old_cid}", f"gen:{next_gen}"]

    if not acquired:
        lock_state = lock_row.get("state")
        if lock_state == "committed":
            leaf = resolve_leaf_descendant(old_cid, db_path=db_path)
            adopt_leaf: dict[str, Any] | None = None
            if leaf and leaf.get("cid") and leaf["cid"] != old_cid:
                adopt_leaf = leaf
            elif lock_row.get("new_cid") and lock_row["new_cid"] != old_cid:
                adopt_leaf = {
                    "cid": lock_row["new_cid"],
                    "root_lineage_id": root_id,
                    "generation": next_gen,
                    "model_requested": model,
                    "handoff_doc_path": lock_row.get("doc_path") or effective_doc,
                }

            if adopt_leaf is not None:
                _ensure_handed_off_lock_file(
                    brain_root,
                    old_cid,
                    str(adopt_leaf["cid"]),
                    root_id=str(adopt_leaf.get("root_lineage_id") or root_id),
                    generation=int(adopt_leaf.get("generation") or next_gen),
                    request_id=str(lock_row.get("request_id") or req_id),
                    handoff_doc=lock_row.get("doc_path") or effective_doc,
                    initiator=str(lock_row.get("initiator") or "outer"),
                )

            result_box: dict[str, Any] = {}

            def _adopt_committed(latest_state: dict[str, Any]) -> None:
                target = next((s for s in latest_state.get("slots", []) if s["name"] == args.slot), None)
                if target is None:
                    return
                if adopt_leaf is not None:
                    _apply_slot_adoption_record(target, adopt_leaf, db_path=db_path)
                result_box["slot"] = dict(target)

            mutate_state_atomic(sp, _adopt_committed)
            updated_slot = result_box.get("slot") or slot

            out_already: dict[str, Any] = {
                "status": "already_committed",
                "already_committed": True,
                "slot": args.slot,
                "old_cid": old_cid,
                "new_cid": updated_slot["conversation_id"],
                "root_lineage_id": updated_slot.get("root_lineage_id") or root_id,
                "generation": updated_slot["generation"],
                "model": updated_slot.get("model"),
                "adopted": True,
            }
            if model_mapping_warning:
                out_already["model_mapping_warning"] = model_mapping_warning
            print(json.dumps(out_already, ensure_ascii=False))
            return 0

        if lock_state == "created" and lock_row.get("new_cid"):
            # P1-6: verify pre-created conversation still exists (not 404) & inherit real initiator/title
            reused_created_cid = True
            new_cid = str(lock_row["new_cid"])
            effective_req_id = str(lock_row.get("request_id") or req_id)
            effective_initiator = str(lock_row.get("initiator") or "outer")
            if not effective_doc and lock_row.get("doc_path"):
                effective_doc = str(lock_row["doc_path"])

            try:
                existing_conv = call_conv_service("GetConversation", {"conversationId": new_cid}, timeout=15)
                recovered_title = existing_conv.get("annotations", {}).get("title")
                if recovered_title:
                    title = str(recovered_title)
            except (urllib.error.HTTPError, RuntimeError) as exc:
                is_404 = (
                    (isinstance(exc, urllib.error.HTTPError) and exc.code == 404)
                    or (isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code == 404)
                    or "HTTP 404 " in str(exc)
                )
                if isinstance(exc, urllib.error.HTTPError):
                    try:
                        exc.close()
                    except Exception:
                        pass
                if is_404:
                    err_obj = {
                        "error": "created_conversation_not_found_404",
                        "slot": args.slot,
                        "old_cid": old_cid,
                        "new_cid": new_cid,
                        "detail": (
                            f"Pre-created conversation {new_cid} returned HTTP 404; "
                            "refusing to commit deleted session. Inspect or clear lock explicitly."
                        ),
                    }
                    print(json.dumps(err_obj, ensure_ascii=False))
                    print(err_obj["detail"], file=sys.stderr)
                    return 2
                raise
        else:
            out_busy = {
                "error": "lock_busy",
                "lock_busy": True,
                "slot": args.slot,
                "old_cid": old_cid,
                "lock": lock_row,
            }
            print(json.dumps(out_busy, ensure_ascii=False))
            print(f"Handoff lock busy for {old_cid} (state={lock_state})", file=sys.stderr)
            return 2
    else:
        # Ensure prompt_text is loaded (handles race where pre_lock disappeared before lease acquisition)
        if not prompt_text:
            if not prompt_path.exists():
                mark_lock_aborted(old_cid, req_id, db_path=db_path)
                print(f"Prompt file not found: {args.prompt_file}", file=sys.stderr)
                return 1
            prompt_text = prompt_path.read_text(encoding="utf-8").strip()
            if not prompt_text:
                mark_lock_aborted(old_cid, req_id, db_path=db_path)
                print("Prompt file is empty", file=sys.stderr)
                return 1

        payload = {
            "projectId": slot["project_id"],
            "model": model,
            "title": title,
            "prompt": [{"text": prompt_text}],
            "tags": tags,
        }
        try:
            resp = call_conv_service("CreateConversation", payload, timeout=20)
            new_cid = resp["conversation"]["id"]
        except Exception:
            try:
                mark_lock_aborted(old_cid, req_id, db_path=db_path)
            except Exception:
                pass
            raise
        # P0-1: mark_lock_created validates rowcount == 1 and raises if lease was lost
        mark_lock_created(old_cid, req_id, new_cid, db_path=db_path)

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
                {"conversationId": old_cid, "annotations": {"pinned": False}},
                timeout=15,
            )
            pin_results["old_unpinned"] = True
        except Exception as exc:
            pin_results["old_unpinned_err"] = str(exc)

    try:
        old_stats = TranscriptCache().read_stats(old_cid, brain_root)
        committed_step_index = int(old_stats.get("last_step") if old_stats.get("last_step") is not None else -1)
    except Exception:
        committed_step_index = -1

    # Re-read latest silent_mode right before commit so concurrent `mode` switch is honored
    try:
        fresh_silent = bool(read_state_safe(sp).get("silent_mode"))
    except Exception:
        fresh_silent = bool(snap.get("silent_mode"))
    voice_clause = _get_voice_clause(fresh_silent, lang=lang)
    orch_plan_note = _get_orchestrator_plan_mode_note(lang) if orch_enabled else None

    commit_res = commit_handoff(
        old_cid,
        new_cid,
        effective_req_id,
        root_lineage_id=root_id,
        generation=next_gen,
        project_id=slot["project_id"],
        role="workspace",
        model_requested=model,
        orchestrator_enabled=orch_enabled,
        root_anchor_text=root_anchor_text,
        voice_clause=voice_clause,
        handoff_doc_path=effective_doc,
        handoff_initiator=effective_initiator,
        committed_step_index=committed_step_index,
        brain_root=brain_root,
        new_title=title,
        orchestrator_plan_mode_note=orch_plan_note,
        db_path=db_path,
    )

    # P0-3 (09 & 10): patch ONLY target slot via short locked mutation; preserve concurrent edits & history migration
    def _patch_spawned_slot(latest_state: dict[str, Any]) -> None:
        target = next((s for s in latest_state.get("slots", []) if s["name"] == args.slot), None)
        if target is None:
            return
        migrated_here = history_migrated and _migrate_slot_history_to_lineage(target, db_path)
        target["conversation_id"] = new_cid
        target["root_lineage_id"] = root_id
        target["generation"] = next_gen
        target["model"] = model
        target["status"] = "watching"
        target["handoff_sent_after_step"] = None
        target["handoff_wait_after_step"] = None
        target["handoff_requested_at"] = None
        target["handoff_initial_requested_at"] = None
        target["handoff_request_id"] = None
        target["planned_handoff_doc"] = None
        target["last_handoff_doc"] = effective_doc
        target["force_injected_at"] = None
        target["force_inject_count"] = 0
        target["last_force_inject_ctx"] = 0
        target["consecutive_error_nudges"] = 0
        target["last_nudged_step"] = None
        target["consecutive_stall_nudges"] = 0
        target["last_stall_nudge_step"] = None
        target["last_stall_nudge_at"] = None
        target["last_stall_nudge_rev"] = None
        if migrated_here:
            target.pop("history", None)

    mutate_state_atomic(sp, _patch_spawned_slot)

    out: dict[str, Any] = {
        "slot": args.slot,
        "old_cid": old_cid,
        "new_cid": new_cid,
        "root_lineage_id": root_id,
        "generation": next_gen,
        "project_id": slot["project_id"],
        "model": model,
        "model_source": model_source,
        "orchestrator_enabled": orch_enabled,
        "title": title,
        "lang": lang,
        "tags": tags,
        "request_id": effective_req_id,
        "handoff_initiator": effective_initiator,
        "recovered_from_created": reused_created_cid,
        "pin_results": pin_results,
        "commit": commit_res,
    }
    if orch_plan_note:
        out["orchestrator_plan_mode_note"] = orch_plan_note
    if model_mapping_warning:
        out["model_mapping_warning"] = model_mapping_warning
    print(json.dumps(out, ensure_ascii=False))
    return 0


# =============================================================================
# Phase 3 Pillar 2: Outer `ledger` Subcommand Group (Parity with task_ledger.py)
# =============================================================================


def _emit_ledger_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _parse_ledger_item_spec(spec: str) -> dict[str, Any]:
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("invalid_item_spec:empty")
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("invalid_item_spec:expected_json_object")
        return parsed
    if ":" not in raw:
        raise ValueError(f"invalid_item_spec:expected '<id>:<title>' or JSON object, got {raw!r}")
    item_id, title = raw.split(":", 1)
    item_id = item_id.strip()
    title = title.strip()
    if not item_id or not title:
        raise ValueError(f"invalid_item_spec:empty id or title in {raw!r}")
    return {"id": item_id, "title": title}


def _parse_ledger_check_spec(spec: str, auto_idx: int) -> dict[str, Any]:
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("invalid_check_spec:empty")
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("invalid_check_spec:expected_json_object")
        return parsed
    if ":" in raw:
        left, right = raw.split(":", 1)
        left_s = left.strip()
        right_s = right.strip()
        if left_s and right_s and _SAFE_CHECK_ID_RE.fullmatch(left_s):
            return {"id": left_s, "action": right_s}
    return {"id": f"chk_{auto_idx}", "action": raw}


def _parse_ledger_kv_spec(spec: str, field_name: str) -> tuple[str, str]:
    raw = (spec or "").strip()
    if "=" not in raw:
        raise ValueError(f"invalid_{field_name}_spec:expected '<id>=<value>', got {raw!r}")
    key, val = raw.split("=", 1)
    key = key.strip()
    val = val.strip()
    if not key:
        raise ValueError(f"invalid_{field_name}_spec:empty id in {raw!r}")
    return key, val


def _resolve_ledger_context(
    args: argparse.Namespace,
) -> tuple[str, str | None, pathlib.Path, pathlib.Path | None, str]:
    db_path = _resolve_db_path(args)
    lang = _resolve_lang(args, db_path)
    raw_handoffs = getattr(args, "handoffs_dir", None) or getattr(args, "_ledger_handoffs_dir", None)
    handoffs_dir = pathlib.Path(raw_handoffs) if raw_handoffs else None

    state_arg = getattr(args, "state", None) or getattr(args, "_ledger_state", None)
    slot_arg = getattr(args, "slot", None) or getattr(args, "_ledger_slot", None)
    cid_arg = getattr(args, "cid", None) or getattr(args, "_ledger_cid", None)
    root_arg = getattr(args, "root_lineage_id", None) or getattr(args, "_ledger_root_lineage_id", None)

    slot_obj: dict[str, Any] | None = None
    if slot_arg or state_arg:
        if not state_arg or not slot_arg:
            raise ValueError("missing_state_or_slot:both --state and --slot must be provided together")
        st = read_state_safe(pathlib.Path(state_arg))
        slot_obj = next((s for s in st.get("slots", []) if s.get("name") == slot_arg), None)
        if slot_obj is None:
            raise ValueError(f"slot_not_found:{slot_arg}")

    cid: str | None = None
    if cid_arg and str(cid_arg).strip():
        cid = str(cid_arg).strip()
    elif slot_obj is not None and slot_obj.get("conversation_id"):
        cid = str(slot_obj["conversation_id"]).strip()
    elif not root_arg:
        env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if env_cid:
            cid = env_cid

    if root_arg and str(root_arg).strip():
        root_id = str(root_arg).strip()
    elif slot_obj is not None:
        slot_root = str(slot_obj.get("root_lineage_id") or "").strip()
        resolved_from_cid = resolve_root_lineage_id(cid, db_path=db_path) if cid else ""
        if resolved_from_cid and cid and resolved_from_cid != cid:
            root_id = resolved_from_cid
        else:
            root_id = slot_root or resolved_from_cid or (cid or "")
    elif cid:
        root_id = resolve_root_lineage_id(cid, db_path=db_path)
    else:
        raise ValueError(
            "missing_target:provide --root-lineage-id, --state with --slot, --cid, or ANTIGRAVITY_CONVERSATION_ID"
        )

    validated_root = validate_root_lineage_id(root_id)
    return validated_root, cid, db_path, handoffs_dir, lang


def _handle_ledger_exception(exc: Exception, root_lineage_id: str | None = None) -> int:
    if isinstance(exc, RevisionConflictError):
        payload: dict[str, Any] = {
            "ok": False,
            "reason": "revision_conflict",
            "detail": str(exc),
        }
        if root_lineage_id:
            payload["root_lineage_id"] = root_lineage_id
        _emit_ledger_json(payload)
        return 2
    if isinstance(exc, CompletionGateError):
        payload = {
            "ok": False,
            "reason": "completion_gate_blocked",
            "detail": str(exc),
            "unfinished_ids": exc.unfinished_ids,
            "unfinished_items": exc.unfinished_items,
        }
        if root_lineage_id:
            payload["root_lineage_id"] = root_lineage_id
        _emit_ledger_json(payload)
        return 2
    if isinstance(exc, json.JSONDecodeError):
        payload = {
            "ok": False,
            "reason": "invalid_json",
            "detail": str(exc),
        }
        if root_lineage_id:
            payload["root_lineage_id"] = root_lineage_id
        _emit_ledger_json(payload)
        return 2
    if isinstance(exc, ValueError):
        msg = str(exc)
        reason = msg.split(":", 1)[0].strip() or "validation_error"
        payload = {
            "ok": False,
            "reason": reason,
            "detail": msg,
        }
        if root_lineage_id:
            payload["root_lineage_id"] = root_lineage_id
        _emit_ledger_json(payload)
        return 2
    payload = {
        "ok": False,
        "reason": "io_error",
        "detail": str(exc),
    }
    if root_lineage_id:
        payload["root_lineage_id"] = root_lineage_id
    _emit_ledger_json(payload)
    return 1


def _render_ledger_markdown(ledger: dict[str, Any], *, lang: str = DEFAULT_LANG) -> str:
    is_zh = lang == "zh-CN"
    summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
    lines: list[str] = []
    if is_zh:
        lines.append(f"# 任务台账 `{ledger.get('root_lineage_id')}`")
        lines.append(
            f"- 模式：`{ledger.get('execution_mode')}` | 修订号：`{ledger.get('revision')}` | "
            f"进度：{summary.get('done', 0)}/{summary.get('total', 0)}（未完成 {summary.get('unfinished_count', 0)}，阻塞 {summary.get('blocked', 0)}）"
        )
        lines.append(f"- 目标：{ledger.get('goal')}")
        if ledger.get("mirror_path"):
            lines.append(f"- 镜像路径：`{ledger.get('mirror_path')}`")
        lines.append("\n## 任务条目")
    else:
        lines.append(f"# Task Ledger `{ledger.get('root_lineage_id')}`")
        lines.append(
            f"- Mode: `{ledger.get('execution_mode')}` | Revision: `{ledger.get('revision')}` | "
            f"Progress: {summary.get('done', 0)}/{summary.get('total', 0)} (unfinished={summary.get('unfinished_count', 0)}, blocked={summary.get('blocked', 0)})"
        )
        lines.append(f"- Goal: {ledger.get('goal')}")
        if ledger.get("mirror_path"):
            lines.append(f"- Mirror: `{ledger.get('mirror_path')}`")
        lines.append("\n## Items")

    for it in ledger.get("items") or []:
        if not isinstance(it, dict):
            continue
        st = str(it.get("status") or "pending")
        box = "x" if st == "done" else ("-" if st == "skipped" else " ")
        cur_mark = " *(current)*" if it.get("id") == ledger.get("current_item_id") else ""
        line = f"- [{box}] `{it.get('id')}` [{st}] {it.get('title')}{cur_mark}"
        if it.get("dod"):
            line += f" | DoD: {it.get('dod')}"
        if it.get("evidence"):
            line += f" | Evidence: {it.get('evidence')}"
        lines.append(line)

    criteria = ledger.get("acceptance_criteria") or []
    if criteria:
        lines.append("\n## 验收标准" if is_zh else "\n## Acceptance Criteria")
        for c in criteria:
            lines.append(f"- {c}")

    checks = ledger.get("idempotency_checks") or []
    if checks:
        lines.append("\n## 幂等核验项" if is_zh else "\n## Idempotency Checks")
        for ck in checks:
            if isinstance(ck, dict):
                lines.append(f"- [{ck.get('status')}] `{ck.get('id')}`: {ck.get('action')}")

    return "\n".join(lines)


def cmd_ledger_init(args: argparse.Namespace) -> int:
    root_id: str | None = None
    try:
        root_id, cid, db_path, handoffs_dir, _ = _resolve_ledger_context(args)
        mode = str(args.mode or "autonomous").strip().lower()
        if mode not in VALID_EXECUTION_MODES:
            raise ValueError(f"invalid_execution_mode:{mode}")

        items: list[dict[str, Any]] = []
        if args.items_file:
            fpath = pathlib.Path(args.items_file)
            if not fpath.is_file():
                raise ValueError(f"invalid_items_file:not_found:{fpath}")
            loaded = json.loads(fpath.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff"))
            if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                raw_list = loaded["items"]
            elif isinstance(loaded, list):
                raw_list = loaded
            else:
                raise ValueError("invalid_items_file:expected JSON list or object with 'items' list")
            for elem in raw_list:
                if isinstance(elem, str):
                    items.append(_parse_ledger_item_spec(elem))
                elif isinstance(elem, dict):
                    items.append(elem)
                else:
                    raise ValueError("invalid_items_file:elements must be dicts or strings")
        for spec in args.item or []:
            items.append(_parse_ledger_item_spec(spec))

        checks: list[dict[str, Any]] = []
        for idx, cspec in enumerate(args.idempotency_check or [], start=1):
            checks.append(_parse_ledger_check_spec(cspec, idx))

        bp: dict[str, Any] | None = None
        if args.capture_breakpoint:
            preview_ledger = {
                "execution_mode": mode,
                "items": items,
                "idempotency_checks": checks,
            }
            bp = collect_breakpoint_fingerprint(
                cwd=args.cwd or os.getcwd(),
                ledger=preview_ledger,
                cid=cid,
            )

        ledger = init_task_ledger(
            root_id,
            goal=args.goal,
            items=items,
            execution_mode=mode,
            acceptance_criteria=list(args.criterion or []),
            idempotency_checks=checks,
            breakpoint=bp,
            updated_by_cid=cid,
            overwrite=bool(args.overwrite),
            force_complete=bool(args.force_complete),
            db_path=db_path,
            handoffs_dir=handoffs_dir,
        )
        out: dict[str, Any] = {
            "ok": True,
            "action": "init",
            "root_lineage_id": ledger["root_lineage_id"],
            "revision": ledger["revision"],
            "mirror_path": ledger.get("mirror_path"),
            "ledger": ledger,
        }
        if ledger.get("mirror_warning"):
            out["mirror_warning"] = ledger["mirror_warning"]
        _emit_ledger_json(out)
        return 0
    except Exception as exc:
        return _handle_ledger_exception(exc, root_id)


def cmd_ledger_update(args: argparse.Namespace) -> int:
    root_id: str | None = None
    try:
        root_id, cid, db_path, handoffs_dir, _ = _resolve_ledger_context(args)
        mode_val: str | None = None
        if args.mode is not None:
            mode_val = str(args.mode).strip().lower()
            if mode_val not in VALID_EXECUTION_MODES:
                raise ValueError(f"invalid_execution_mode:{mode_val}")

        add_items = [_parse_ledger_item_spec(s) for s in (args.add_item or [])]

        updates_by_id: dict[str, dict[str, Any]] = {}
        for spec in args.set_status or []:
            iid, st = _parse_ledger_kv_spec(spec, "set_status")
            updates_by_id.setdefault(iid, {"id": iid})["status"] = st
        for spec in args.evidence or []:
            iid, ev = _parse_ledger_kv_spec(spec, "evidence")
            updates_by_id.setdefault(iid, {"id": iid})["evidence"] = ev
        for spec in args.dod or []:
            iid, dv = _parse_ledger_kv_spec(spec, "dod")
            updates_by_id.setdefault(iid, {"id": iid})["dod"] = dv
        item_updates = list(updates_by_id.values()) or None

        add_checks = [
            _parse_ledger_check_spec(cspec, idx)
            for idx, cspec in enumerate(args.add_idempotency_check or [], start=1)
        ] or None

        check_updates: list[dict[str, Any]] = []
        for spec in args.set_check_status or []:
            ck_id, cst = _parse_ledger_kv_spec(spec, "set_check_status")
            check_updates.append({"id": ck_id, "status": cst})

        criteria_arg = list(args.criterion) if args.criterion else None

        has_substantive_args = any(
            [
                args.goal is not None,
                mode_val is not None,
                bool(add_items),
                bool(item_updates),
                args.current_item is not None,
                criteria_arg is not None,
                bool(add_checks),
                bool(check_updates),
                bool(args.force_complete),
            ]
        )

        if has_substantive_args or not args.capture_breakpoint:
            ledger = update_task_ledger(
                root_id,
                expected_revision=args.expected_revision,
                goal=args.goal,
                execution_mode=mode_val,
                force_complete=bool(args.force_complete),
                add_items=add_items or None,
                item_updates=item_updates,
                current_item_id=args.current_item,
                acceptance_criteria=criteria_arg,
                add_idempotency_checks=add_checks,
                idempotency_updates=check_updates or None,
                updated_by_cid=cid,
                db_path=db_path,
                handoffs_dir=handoffs_dir,
            )
            if args.capture_breakpoint:
                bp = collect_breakpoint_fingerprint(
                    cwd=args.cwd or os.getcwd(),
                    ledger=ledger,
                    cid=cid,
                )
                ledger = update_task_ledger(
                    root_id,
                    breakpoint=bp,
                    bump_revision=False,
                    updated_by_cid=cid,
                    db_path=db_path,
                    handoffs_dir=handoffs_dir,
                )
        else:
            existing = get_task_ledger(root_id, db_path=db_path, handoffs_dir=handoffs_dir)
            if existing is None:
                raise ValueError(f"task_ledger_not_found:{root_id}")
            bp = collect_breakpoint_fingerprint(
                cwd=args.cwd or os.getcwd(),
                ledger=existing,
                cid=cid,
            )
            ledger = update_task_ledger(
                root_id,
                expected_revision=args.expected_revision,
                breakpoint=bp,
                bump_revision=False,
                updated_by_cid=cid,
                db_path=db_path,
                handoffs_dir=handoffs_dir,
            )

        out: dict[str, Any] = {
            "ok": True,
            "action": "update",
            "root_lineage_id": ledger["root_lineage_id"],
            "revision": ledger["revision"],
            "mirror_path": ledger.get("mirror_path"),
            "ledger": ledger,
        }
        if ledger.get("mirror_warning"):
            out["mirror_warning"] = ledger["mirror_warning"]
        _emit_ledger_json(out)
        return 0
    except Exception as exc:
        return _handle_ledger_exception(exc, root_id)


def cmd_ledger_show(args: argparse.Namespace) -> int:
    root_id: str | None = None
    try:
        root_id, _, db_path, handoffs_dir, lang = _resolve_ledger_context(args)
        fmt = str(args.format or "json").strip().lower()
        if fmt not in ("json", "markdown"):
            raise ValueError(f"invalid_format:{fmt}")
        ledger = get_task_ledger(root_id, db_path=db_path, handoffs_dir=handoffs_dir)
        if ledger is None:
            if fmt == "markdown":
                print(
                    f"未找到血缘链 `{root_id}` 的任务台账。"
                    if lang == "zh-CN"
                    else f"No task ledger found for lineage `{root_id}`."
                )
            else:
                _emit_ledger_json({"ok": True, "exists": False, "root_lineage_id": root_id})
            return 0
        if fmt == "markdown":
            print(_render_ledger_markdown(ledger, lang=lang))
        else:
            _emit_ledger_json({
                "ok": True,
                "exists": True,
                "root_lineage_id": ledger["root_lineage_id"],
                "ledger": ledger,
            })
        return 0
    except Exception as exc:
        return _handle_ledger_exception(exc, root_id)


def cmd_ledger_verify(args: argparse.Namespace) -> int:
    root_id: str | None = None
    try:
        root_id, cid, db_path, handoffs_dir, lang = _resolve_ledger_context(args)
        is_zh = lang == "zh-CN"
        eff_cwd = args.cwd or os.getcwd()
        ledger = get_task_ledger(root_id, db_path=db_path, handoffs_dir=handoffs_dir)
        if ledger is None:
            raise ValueError(f"task_ledger_not_found:{root_id}")

        live_bp = collect_breakpoint_fingerprint(cwd=eff_cwd, ledger=ledger, cid=cid)
        stored_bp = ledger.get("breakpoint") if isinstance(ledger.get("breakpoint"), dict) else {}
        drift = diff_breakpoint_fingerprints(stored_bp, live_bp)

        base_cwd = pathlib.Path(eff_cwd)
        checked_paths: list[dict[str, Any]] = []
        for raw_p in args.check_path or []:
            p = pathlib.Path(raw_p)
            resolved = p if p.is_absolute() else (base_cwd / p)
            exists = resolved.exists()
            checked_paths.append({
                "path": raw_p,
                "exists": exists,
                "is_file": resolved.is_file() if exists else False,
                "is_dir": resolved.is_dir() if exists else False,
                "size": resolved.stat().st_size if (exists and resolved.is_file()) else None,
            })

        pending_checks = [
            ck
            for ck in (ledger.get("idempotency_checks") or [])
            if isinstance(ck, dict) and str(ck.get("status") or "").lower() in ("pending", "needed")
        ]
        unfinished_items = [
            it
            for it in (ledger.get("items") or [])
            if isinstance(it, dict) and str(it.get("status") or "pending").lower() not in ("done", "skipped")
        ]

        recommended: list[str] = []
        if drift.get("has_drift"):
            recommended.append(
                f"检测到工作区状态漂移（{drift.get('summary')}），修改前请先核对本地 diff/git log。"
                if is_zh
                else f"Workspace drift detected ({drift.get('summary')}); inspect local diff/git log before mutating."
            )
        elif drift.get("has_stored"):
            recommended.append(
                "工作区与交接前断点指纹一致，未检测到外部漂移。"
                if is_zh
                else "Workspace matches the stored pre-rollover breakpoint with no external drift detected."
            )
        for ck in pending_checks:
            recommended.append(
                f"核验待确认幂等项 `{ck.get('id')}`：{ck.get('action')}"
                if is_zh
                else f"Verify pending idempotency check `{ck.get('id')}`: {ck.get('action')}"
            )
        missing_paths = [pc["path"] for pc in checked_paths if not pc["exists"]]
        if missing_paths:
            recommended.append(
                f"以下检查路径不存在：{', '.join(missing_paths)}"
                if is_zh
                else f"Checked path(s) missing: {', '.join(missing_paths)}"
            )
        if unfinished_items:
            first_u = unfinished_items[0]
            recommended.append(
                f"核验完成后继续执行未完成项 `{first_u.get('id')}`（{first_u.get('title')}）。"
                if is_zh
                else f"After verification, resume unfinished item `{first_u.get('id')}` ({first_u.get('title')})."
            )

        _emit_ledger_json({
            "ok": True,
            "action": "verify",
            "read_only": True,
            "exists": True,
            "root_lineage_id": root_id,
            "execution_mode": ledger.get("execution_mode"),
            "revision": ledger.get("revision"),
            "stored_breakpoint": stored_bp,
            "live_breakpoint": live_bp,
            "drift": drift,
            "checked_paths": checked_paths,
            "path_checks": checked_paths,
            "pending_idempotency_checks": pending_checks,
            "unfinished_items": unfinished_items,
            "summary": ledger.get("summary") or {},
            "recommended_step0_actions": recommended,
        })
        return 0
    except Exception as exc:
        return _handle_ledger_exception(exc, root_id)


def cmd_ledger_reset_stall(args: argparse.Namespace) -> int:
    root_id: str | None = None
    try:
        root_id, cid, db_path, handoffs_dir, _ = _resolve_ledger_context(args)
        ledger = reset_task_ledger_stall(root_id, db_path=db_path, handoffs_dir=handoffs_dir)
        ctx_state_cleared = False
        ctx_state_path_str: str | None = None
        if args.also_clear_ctx_state and cid:
            eff_brain = pathlib.Path(args.brain_root) if args.brain_root else get_brain_root()
            ctx_path = eff_brain / cid / "scratch" / "ctx_state.json"
            ctx_state_path_str = str(ctx_path)
            if ctx_path.is_file():
                def _clear_stall(st: dict[str, Any]) -> None:
                    st["stall_continue_count"] = 0
                    st["stall_continue_ledger_rev"] = ledger.get("revision")
                    st["stall_continue_user_step"] = None
                    st["stall_continue_total_in_gen"] = 0
                    st["stall_continue_last_ts"] = None
                    st["updated_at"] = now_iso()

                mutate_state_atomic(ctx_path, _clear_stall)
                ctx_state_cleared = True

        out: dict[str, Any] = {
            "ok": True,
            "action": "reset-stall",
            "root_lineage_id": ledger["root_lineage_id"],
            "revision": ledger["revision"],
            "stall_state": ledger.get("stall_state"),
            "ctx_state_cleared": ctx_state_cleared,
            "ctx_state_path": ctx_state_path_str,
            "ledger": ledger,
        }
        if ledger.get("mirror_warning"):
            out["mirror_warning"] = ledger["mirror_warning"]
        _emit_ledger_json(out)
        return 0
    except Exception as exc:
        return _handle_ledger_exception(exc, root_id)


def main() -> int:
    lang_parent = argparse.ArgumentParser(add_help=False)
    lang_parent.add_argument(
        "--lang",
        default=None,
        help="Runtime prompt/output language (en or zh-CN; overrides AGY_CTX_LANG and thresholds.json)",
    )

    ap = argparse.ArgumentParser(description="Helper for Antigravity session monitoring, auto-handoff, anti-stall, and task ledgers (V2.2).")
    ap.add_argument(
        "--lang",
        dest="_top_lang",
        default=None,
        help="Runtime prompt/output language (en or zh-CN; overrides AGY_CTX_LANG and thresholds.json)",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", parents=[lang_parent], help="Initialize monitor-state.json for one or more conversation IDs")
    p_init.add_argument("--state", required=True)
    p_init.add_argument("--cid", action="append", help="Target conversation ID (repeatable)")
    p_init.add_argument("--threshold", type=int, default=None)
    p_init.add_argument("--force-inject-threshold", type=int, default=None)
    p_init.add_argument("--self-threshold", type=int)
    p_init.add_argument("--self-cid")
    p_init.add_argument("--self-model")
    p_init.add_argument("--generation", type=int, default=1)
    p_init.add_argument("--silent", action="store_true", help="Enable overnight silent mode")
    p_init.add_argument("--db", help="Optional lineage.sqlite path")
    p_init.set_defaults(func=cmd_init)

    p_add = sub.add_parser("add", parents=[lang_parent], help="Add a conversation to an existing monitor-state.json")
    p_add.add_argument("--state", required=True)
    p_add.add_argument("cid")
    p_add.add_argument("--name")
    p_add.add_argument("--threshold", type=int, default=None)
    p_add.add_argument("--force-inject-threshold", type=int, default=None)
    p_add.add_argument("--db", help="Optional lineage.sqlite path")
    p_add.set_defaults(func=cmd_add)

    p_mode = sub.add_parser("mode", parents=[lang_parent], help="Switch silent_mode between daytime and silent (syncs lineage voice_clause)")
    p_mode.add_argument("--state", required=True)
    p_mode.add_argument("mode", choices=["daytime", "silent"])
    p_mode.add_argument("--db", help="Optional lineage.sqlite path")
    p_mode.set_defaults(func=cmd_mode)

    p_pin = sub.add_parser("pin", parents=[lang_parent], help="Pin or unpin a conversation via UpdateConversation")
    p_pin.add_argument("cid")
    p_pin.add_argument("--pinned", choices=["true", "false"], required=True)
    p_pin.set_defaults(func=cmd_pin)

    p_ex = sub.add_parser("extract", parents=[lang_parent], help="Extract the full last PLANNER_RESPONSE, model evidence, opening prompt, and doc validation")
    p_ex.add_argument("cid")
    p_ex.add_argument("--state", help="Optional monitor-state.json path for state_model & handoff_initial_requested_at context")
    p_ex.add_argument("--min-mtime", type=float, help="Optional override for handoff doc freshness min mtime")
    p_ex.add_argument("--db", help="Optional lineage.sqlite path")
    p_ex.set_defaults(func=cmd_extract)

    p_tl = sub.add_parser("tail", parents=[lang_parent], help="Inspect last N transcript entries, model evidence, and current lock status")
    p_tl.add_argument("cid")
    p_tl.add_argument("--n", type=int, default=5)
    p_tl.add_argument("--db", help="Optional lineage.sqlite path")
    p_tl.set_defaults(func=cmd_tail)

    p_mk = sub.add_parser("mark", parents=[lang_parent], help="Update slot status or tracking fields")
    p_mk.add_argument("--state", required=True)
    p_mk.add_argument("slot", nargs="?", help="Slot name (omit when passing --all)")
    p_mk.add_argument("--all", action="store_true", help="Apply update to all slots")
    p_mk.add_argument("--status", choices=["watching", "handoff_requested", "paused", "done"])
    p_mk.add_argument("--model", help="Override stored API model ID")
    p_mk.add_argument("--ui-model", help="Override stored model from readable UI label (warns on unknown label)")
    p_mk.add_argument("--sent-step", type=int)
    p_mk.add_argument("--request-id", help="Exact handoff request ID (e.g. hreq_1234abcd)")
    p_mk.add_argument("--planned-doc", help="Planned canonical handoff .md path")
    p_mk.add_argument("--wait-after-step", type=int, help="Advance wait baseline (auto-refreshes timeout without shifting initial min_mtime)")
    p_mk.add_argument("--refresh-timeout", action="store_true", help="Refresh handoff_requested_at to extend 900s window (preserves initial min_mtime)")
    p_mk.add_argument("--clear-timeout", action="store_true", help="Clear handoff_requested_at (e.g. while waiting on manual quota switch)")
    p_mk.add_argument("--force-injected", action="store_true", help="Record a force-inject attempt (past 512k default) and increment force_inject_count")
    p_mk.add_argument("--ctx", type=int, help="Context token count recorded alongside --force-injected")
    p_mk.add_argument("--nudge-step", type=int)
    p_mk.add_argument("--reset-nudges", action="store_true")
    p_mk.add_argument("--stall-nudge-step", type=int, help="Record an outer stall nudge at step and increment consecutive_stall_nudges")
    p_mk.add_argument("--stall-nudge-rev", type=int, help="Explicit Task Ledger revision snapshot recorded with --stall-nudge-step")
    p_mk.add_argument("--reset-stall-nudges", action="store_true", help="Reset outer stall-nudge tracking fields (applied before --stall-nudge-step)")
    p_mk.add_argument("--db", help="Optional lineage.sqlite path")
    p_mk.set_defaults(func=cmd_mark)

    p_su = sub.add_parser("self-update", parents=[lang_parent], help="Record successor monitor conversation_id, role flag, and lineage")
    p_su.add_argument("--state", required=True)
    p_su.add_argument("--cid", required=True)
    p_su.add_argument("--generation", type=int)
    p_su.add_argument("--model")
    p_su.add_argument("--ui-model")
    p_su.add_argument("--db", help="Optional lineage.sqlite path")
    p_su.set_defaults(func=cmd_self_update)

    p_ph = sub.add_parser("prepare-handoff", parents=[lang_parent], help="Inspect locks/Swarm, generate request_id, plan canonical doc path, and render Template A/B")
    p_ph.add_argument("--state", required=True)
    p_ph.add_argument("slot")
    p_ph.add_argument("--delivery-mode", choices=["send_message", "windows_mcp"])
    p_ph.add_argument("--db", help="Optional lineage.sqlite path")
    p_ph.set_defaults(func=cmd_prepare_handoff)

    p_psn = sub.add_parser("prepare-stall-nudge", parents=[lang_parent], help="Validate active autonomous ledger, compute recovery streak, and render stall-recovery Template A/B")
    p_psn.add_argument("--state", required=True)
    p_psn.add_argument("slot")
    p_psn.add_argument("--delivery-mode", choices=["send_message", "windows_mcp"])
    p_psn.add_argument("--db", help="Optional lineage.sqlite path")
    p_psn.set_defaults(func=cmd_prepare_stall_nudge)

    p_bp = sub.add_parser("build-prompt", parents=[lang_parent], help="Validate doc, inject YAML metadata/ancestors, assemble P0/contract/Step-0/runtime anchors into prompt file")
    p_bp.add_argument("--state", required=True)
    p_bp.add_argument("slot")
    p_bp.add_argument("--out", required=True, help="Output path for assembled opening prompt file")
    p_bp.add_argument("--handoff-doc", help="Optional explicit handoff .md path")
    p_bp.add_argument("--cwd", default=None, help="Optional workspace dir for live git breakpoint capture (omitting reuses stored ledger breakpoint)")
    p_bp.add_argument("--db", help="Optional lineage.sqlite path")
    p_bp.set_defaults(func=cmd_build_prompt)

    p_ad = sub.add_parser("adopt", parents=[lang_parent], help="Transitively follow lineage to the latest leaf generation and update monitor-state.json")
    p_ad.add_argument("--state", required=True)
    p_ad.add_argument("slot")
    p_ad.add_argument("--db", help="Optional lineage.sqlite path")
    p_ad.set_defaults(func=cmd_adopt)

    p_sp = sub.add_parser("spawn", parents=[lang_parent], help="Create continuation session with 3-phase CAS idempotency, tags, lineage commit, and pin switch")
    p_sp.add_argument("--state", required=True)
    p_sp.add_argument("slot")
    p_sp.add_argument("prompt_file")
    p_sp.add_argument("--model")
    p_sp.add_argument("--ui-model", help="Readable UI model label (warns and falls back if unmapped)")
    p_sp.add_argument("--title")
    p_sp.add_argument("--handoff-doc")
    p_sp.add_argument("--request-id", help="Optional explicit handoff request ID for lock coordination")
    p_sp.add_argument("--no-pin-switch", action="store_true")
    p_sp.add_argument("--db", help="Optional lineage.sqlite path")
    p_sp.set_defaults(func=cmd_spawn)

    # Phase 3 Pillar 2: Outer `ledger` subcommand group (unambiguous named options, parity with task_ledger.py)
    ledger_common = argparse.ArgumentParser(add_help=False)
    ledger_common.add_argument("--state", default=None, help="Optional monitor-state.json path (use with --slot)")
    ledger_common.add_argument("--slot", default=None, help="Optional slot name in --state to auto-resolve cid & root_lineage_id")
    ledger_common.add_argument("--cid", default=None, help="Conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")
    ledger_common.add_argument("--root-lineage-id", default=None, help="Explicit root_lineage_id")
    ledger_common.add_argument("--db", default=None, help="Optional lineage.sqlite path")
    ledger_common.add_argument("--handoffs-dir", default=None, help="Optional handoffs mirror root directory")

    p_lg = sub.add_parser("ledger", help="Manage externalized Task Ledgers (init, update, show, verify, reset-stall)")
    p_lg.add_argument("--state", dest="_ledger_state", default=None)
    p_lg.add_argument("--slot", dest="_ledger_slot", default=None)
    p_lg.add_argument("--cid", dest="_ledger_cid", default=None)
    p_lg.add_argument("--root-lineage-id", dest="_ledger_root_lineage_id", default=None)
    p_lg.add_argument("--db", dest="_ledger_db", default=None)
    p_lg.add_argument("--handoffs-dir", dest="_ledger_handoffs_dir", default=None)
    p_lg.add_argument("--lang", dest="_ledger_lang", default=None)
    lg_sub = p_lg.add_subparsers(dest="ledger_cmd", required=True)

    p_lg_init = lg_sub.add_parser("init", parents=[lang_parent, ledger_common], help="Create or overwrite a Task Ledger")
    p_lg_init.add_argument("--goal", required=True, help="High-level goal")
    p_lg_init.add_argument("--mode", default="autonomous", help="Execution mode: autonomous|awaiting_user|paused|completed")
    p_lg_init.add_argument("--item", action="append", help="Task item '<id>:<title>' or JSON object (repeatable)")
    p_lg_init.add_argument("--items-file", help="Path to JSON file containing task items")
    p_lg_init.add_argument("--criterion", action="append", help="Acceptance criterion (repeatable)")
    p_lg_init.add_argument("--idempotency-check", action="append", help="Idempotency check '<id>:<action>' or JSON object (repeatable)")
    p_lg_init.add_argument("--capture-breakpoint", action="store_true", help="Capture read-only git/workspace breakpoint")
    p_lg_init.add_argument("--cwd", help="Workspace directory for --capture-breakpoint (defaults to current working directory)")
    p_lg_init.add_argument("--overwrite", action="store_true", help="Overwrite an existing Task Ledger (bumps revision)")
    p_lg_init.add_argument("--force-complete", action="store_true", help="Allow --mode completed even if unfinished items exist")
    p_lg_init.set_defaults(func=cmd_ledger_init)

    p_lg_upd = lg_sub.add_parser("update", parents=[lang_parent, ledger_common], help="Atomically update a Task Ledger")
    p_lg_upd.add_argument("--expected-revision", type=int, help="Optimistic CAS expected revision")
    p_lg_upd.add_argument("--goal", help="Updated goal")
    p_lg_upd.add_argument("--mode", help="Updated execution_mode: autonomous|awaiting_user|paused|completed")
    p_lg_upd.add_argument("--force-complete", action="store_true", help="Allow --mode completed despite unfinished items")
    p_lg_upd.add_argument("--add-item", action="append", help="Add task item '<id>:<title>' or JSON object (repeatable)")
    p_lg_upd.add_argument("--set-status", action="append", help="Update item status '<id>=<status>' (repeatable)")
    p_lg_upd.add_argument("--evidence", action="append", help="Set item evidence '<id>=<text>' (repeatable)")
    p_lg_upd.add_argument("--dod", action="append", help="Set item DoD '<id>=<text>' (repeatable)")
    p_lg_upd.add_argument("--current-item", help="Set active current_item_id")
    p_lg_upd.add_argument("--criterion", action="append", help="Replace acceptance criteria list (repeatable)")
    p_lg_upd.add_argument("--add-idempotency-check", action="append", help="Add idempotency check '<id>:<action>' or JSON (repeatable)")
    p_lg_upd.add_argument("--set-check-status", action="append", help="Update idempotency check status '<id>=<status>' (repeatable)")
    p_lg_upd.add_argument("--capture-breakpoint", action="store_true", help="Capture read-only git/workspace breakpoint")
    p_lg_upd.add_argument("--cwd", help="Workspace directory for --capture-breakpoint")
    p_lg_upd.set_defaults(func=cmd_ledger_update)

    p_lg_show = lg_sub.add_parser("show", parents=[lang_parent, ledger_common], help="Show a Task Ledger")
    p_lg_show.add_argument("--format", default="json", help="Output format: json|markdown (default: json)")
    p_lg_show.set_defaults(func=cmd_ledger_show)

    p_lg_ver = lg_sub.add_parser("verify", parents=[lang_parent, ledger_common], help="Read-only breakpoint drift and Step-0 verification")
    p_lg_ver.add_argument("--cwd", help="Workspace directory to inspect (defaults to current working directory)")
    p_lg_ver.add_argument("--check-path", action="append", help="Read-only path existence check (repeatable)")
    p_lg_ver.set_defaults(func=cmd_ledger_verify)

    p_lg_rst = lg_sub.add_parser("reset-stall", parents=[lang_parent, ledger_common], help="Reset stall counters without bumping revision")
    p_lg_rst.add_argument("--also-clear-ctx-state", action="store_true", help="Also clear stall_continue_* counters in ctx_state.json")
    p_lg_rst.add_argument("--brain-root", help="Optional Antigravity brain root override")
    p_lg_rst.set_defaults(func=cmd_ledger_reset_stall)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
