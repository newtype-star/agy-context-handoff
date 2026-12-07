#!/usr/bin/env python3
"""Thin inner-plugin CLI for the Phase 3 (V2.2) Externalized Task Ledger & Breakpoint Verification.

Wraps lineage_db and _common to manage machine-readable task ledgers in SQLite WAL
(mirrored atomically to <handoffs_dir>/<root_lineage_id>/task_ledger.json) and perform
strictly read-only Step-0 workspace/git drift verification.

Exit codes:
  0 = success
  2 = deterministic validation / CAS conflict / completion-gate / path-safety error (JSON reason)
  1 = unexpected I/O error

Pure Python 3.10+ standard library only. Never executes shell commands stored in ledger JSON.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import (  # noqa: E402
    DEFAULT_LANG,
    collect_breakpoint_fingerprint,
    diff_breakpoint_fingerprints,
    get_brain_root,
    mutate_state_atomic,
    now_iso,
    resolve_runtime_lang,
)
from lineage_db import (  # noqa: E402
    CompletionGateError,
    RevisionConflictError,
    VALID_EXECUTION_MODES,
    get_default_db_path,
    get_default_handoffs_dir,
    get_task_ledger,
    init_task_ledger,
    reset_task_ledger_stall,
    resolve_root_lineage_id,
    update_task_ledger,
    validate_root_lineage_id,
)

_SAFE_SHORT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_REASON_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{1,64}$")


def _emit(obj: dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _extract_value_error_reason(exc: ValueError) -> str:
    msg = str(exc).strip()
    if not msg:
        return "validation_error"
    prefix = msg.split(":", 1)[0].strip()
    if _REASON_PREFIX_RE.fullmatch(prefix):
        return prefix
    return "validation_error"


def _parse_item_spec(spec: str) -> dict[str, Any]:
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("invalid_item_spec:empty")
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid_item_spec:invalid_json:{exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("invalid_item_spec:expected_json_object")
        return obj
    if ":" not in raw:
        raise ValueError(f"invalid_item_spec:expected '<id>:<title>' or JSON object, got {raw!r}")
    item_id, title = raw.split(":", 1)
    item_id = item_id.strip()
    title = title.strip()
    if not item_id:
        raise ValueError("empty_item_id")
    if not title:
        raise ValueError(f"empty_item_title:{item_id}")
    return {"id": item_id, "title": title}


def _parse_items_file(path_str: str) -> list[dict[str, Any]]:
    p = pathlib.Path(path_str)
    if not p.is_file():
        raise ValueError(f"invalid_items_file:not_found:{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff"))
    except Exception as exc:
        raise ValueError(f"invalid_items_file:invalid_json:{exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        raw_list = data["items"]
    elif isinstance(data, list):
        raw_list = data
    else:
        raise ValueError("invalid_items_file:expected_json_array_or_items_object")

    parsed: list[dict[str, Any]] = []
    for elem in raw_list:
        if isinstance(elem, dict):
            parsed.append(elem)
        elif isinstance(elem, str):
            parsed.append(_parse_item_spec(elem))
        else:
            raise ValueError("invalid_items_file:expected_object_or_string_entries")
    return parsed


def _parse_check_spec(spec: str, fallback_idx: int) -> dict[str, Any]:
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("invalid_check_spec:empty")
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid_check_spec:invalid_json:{exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError("invalid_check_spec:expected_json_object")
        return obj
    if ":" in raw:
        left, right = raw.split(":", 1)
        left_s = left.strip()
        right_s = right.strip()
        if left_s and right_s and _SAFE_SHORT_ID_RE.fullmatch(left_s):
            return {"id": left_s, "action": right_s}
    return {"id": f"chk_{fallback_idx}", "action": raw}


def _parse_kv_spec(spec: str, flag_name: str) -> tuple[str, str]:
    raw = str(spec or "")
    if "=" not in raw:
        raise ValueError(f"invalid_kv_spec:{flag_name}:expected '<id>=<value>'")
    left, right = raw.split("=", 1)
    key = left.strip()
    val = right.strip()
    if not key:
        raise ValueError(f"invalid_kv_spec:{flag_name}:empty_id")
    return key, val


def _resolve_target_ids(
    args: argparse.Namespace,
    db_path: pathlib.Path,
) -> tuple[str, str | None]:
    raw_cid = (getattr(args, "cid", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    cid: str | None = raw_cid or None
    explicit_root = getattr(args, "root_lineage_id", None)
    if explicit_root is not None:
        rid = validate_root_lineage_id(str(explicit_root))
        return rid, cid
    if cid:
        resolved = resolve_root_lineage_id(cid, db_path=db_path)
        rid = validate_root_lineage_id(resolved)
        return rid, cid
    raise ValueError("missing_target_id:Provide --root-lineage-id or --cid / ANTIGRAVITY_CONVERSATION_ID")


def _format_ledger_markdown(ledger: dict[str, Any], *, lang: str = DEFAULT_LANG) -> str:
    is_zh = lang == "zh-CN"
    summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
    lines: list[str] = []
    if is_zh:
        lines.append(f"# 任务台账 (`{ledger.get('root_lineage_id')}`)")
        lines.append("")
        lines.append(f"- **目标**：{ledger.get('goal')}")
        lines.append(
            f"- **执行模式**：`{ledger.get('execution_mode')}` | **版本**：`rev {ledger.get('revision')}` | "
            f"**进度**：`{summary.get('done', 0)}/{summary.get('total', 0)}` "
            f"（未完成 `{summary.get('unfinished_count', 0)}`，可执行 `{summary.get('actionable_count', 0)}`，"
            f"阻塞 `{summary.get('blocked', 0)}`）"
        )
        lines.append(f"- **当前项**：`{ledger.get('current_item_id') or 'none'}`")
        if ledger.get("mirror_path"):
            lines.append(f"- **镜像路径**：`{ledger.get('mirror_path')}`")
        lines.append("")
        lines.append("## 任务条目")
    else:
        lines.append(f"# Task Ledger (`{ledger.get('root_lineage_id')}`)")
        lines.append("")
        lines.append(f"- **Goal**: {ledger.get('goal')}")
        lines.append(
            f"- **Mode**: `{ledger.get('execution_mode')}` | **Revision**: `rev {ledger.get('revision')}` | "
            f"**Progress**: `{summary.get('done', 0)}/{summary.get('total', 0)}` "
            f"(unfinished `{summary.get('unfinished_count', 0)}`, actionable `{summary.get('actionable_count', 0)}`, "
            f"blocked `{summary.get('blocked', 0)}`)"
        )
        lines.append(f"- **Current Item**: `{ledger.get('current_item_id') or 'none'}`")
        if ledger.get("mirror_path"):
            lines.append(f"- **Mirror Path**: `{ledger.get('mirror_path')}`")
        lines.append("")
        lines.append("## Items")

    items = ledger.get("items") or []
    if not items:
        lines.append("- _(empty)_" if not is_zh else "- _（暂无条目）_")
    else:
        for it in items:
            if not isinstance(it, dict):
                continue
            st = str(it.get("status") or "pending")
            mark = "x" if st in ("done", "skipped") else " "
            line = f"- [{mark}] **{it.get('id')}** (`{st}`): {it.get('title')}"
            if it.get("dod"):
                line += f" | DoD: {it.get('dod')}"
            if it.get("evidence"):
                line += f" | Evidence: {it.get('evidence')}"
            lines.append(line)

    criteria = ledger.get("acceptance_criteria") or []
    if criteria:
        lines.append("")
        lines.append("## 验收标准" if is_zh else "## Acceptance Criteria")
        for c in criteria:
            lines.append(f"- {c}")

    checks = ledger.get("idempotency_checks") or []
    if checks:
        lines.append("")
        lines.append("## 幂等核验项" if is_zh else "## Idempotency Checks")
        for ck in checks:
            if not isinstance(ck, dict):
                continue
            lines.append(f"- `{ck.get('id')}` (`{ck.get('status')}`): {ck.get('action')}")

    bp = ledger.get("breakpoint")
    if isinstance(bp, dict) and bp:
        lines.append("")
        lines.append("## 断点指纹" if is_zh else "## Breakpoint Fingerprint")
        if bp.get("is_git_repo"):
            lines.append(
                f"- repo=`{bp.get('cwd_basename')}` | git=`{bp.get('git_branch')}@{bp.get('git_head')}` | "
                f"dirty=`{bp.get('dirty_count', 0)}`"
            )
        else:
            lines.append(f"- repo=`{bp.get('cwd_basename')}` | git=`none`")

    return "\n".join(lines) + "\n"


def _build_recommended_step0_actions(
    *,
    ledger: dict[str, Any],
    drift: dict[str, Any],
    checked_paths: list[dict[str, Any]],
    pending_checks: list[dict[str, Any]],
    unfinished_items: list[dict[str, Any]],
    lang: str = DEFAULT_LANG,
) -> list[str]:
    is_zh = lang == "zh-CN"
    actions: list[str] = []

    if drift.get("has_drift"):
        summary = str(drift.get("summary") or "")
        actions.append(
            f"检测到工作区/Git 相对交接前发生漂移（{summary}）：写文件或提交前请先核实变更来源，避免覆盖或重复修改。"
            if is_zh
            else f"Workspace/git drift detected since rollover ({summary}): inspect changes before editing or committing to avoid overwrites or duplicate edits."
        )
    elif drift.get("has_stored"):
        actions.append(
            "工作区与交接前断点指纹一致，未检测到外部漂移。"
            if is_zh
            else "Workspace matches the stored pre-rollover breakpoint with no external drift detected."
        )

    for ck in pending_checks:
        ck_id = str(ck.get("id") or "")
        ck_action = str(ck.get("action") or "")
        ck_cmd = ck.get("check_cmd")
        if is_zh:
            msg = f"核验待确认幂等项 `{ck_id}`：{ck_action}"
            if ck_cmd:
                msg += f"（参考检查：{ck_cmd}）"
            msg += "；确认后更新 --set-check-status。"
        else:
            msg = f"Verify pending idempotency check `{ck_id}`: {ck_action}"
            if ck_cmd:
                msg += f" (reference check: {ck_cmd})"
            msg += "; then mark status via --set-check-status."
        actions.append(msg)

    for cp in checked_paths:
        if not cp.get("exists"):
            actions.append(
                f"检查路径不存在：`{cp.get('path')}`。"
                if is_zh
                else f"Checked path does not exist: `{cp.get('path')}`."
            )

    mode = str(ledger.get("execution_mode") or "autonomous").strip().lower()
    summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
    active = summary.get("active_item") if isinstance(summary.get("active_item"), dict) else None
    if mode in ("awaiting_user", "paused"):
        actions.append(
            f"当前任务台账处于 `{mode}` 模式：请先向用户汇报状态并等待确认，切勿修改工作区。"
            if is_zh
            else f"Task ledger is in `{mode}` mode: report status and wait for user input before mutating the workspace."
        )
    elif unfinished_items and active:
        actions.append(
            f"完成上述核验后，立即继续推进当前项 `{active.get('id')}`（「{active.get('title')}」）。"
            if is_zh
            else f'After completing the checks above, resume active item `{active.get("id")}` ("{active.get("title")}").'
        )
    elif not unfinished_items:
        actions.append(
            "台账已无未完成项，可进行最终复核或汇总交付结果。"
            if is_zh
            else "No unfinished items remain in the task ledger; proceed to final review or summarize deliverables."
        )
    return actions


def _cmd_init(
    args: argparse.Namespace,
    *,
    root_lineage_id: str,
    cid: str | None,
    db_path: pathlib.Path,
    handoffs_dir: pathlib.Path,
    lang: str,
) -> int:
    _ = lang
    mode = str(args.mode or "autonomous").strip().lower()
    if mode not in VALID_EXECUTION_MODES:
        raise ValueError(f"invalid_execution_mode:{mode}")

    items: list[dict[str, Any]] = []
    if args.items_file:
        items.extend(_parse_items_file(args.items_file))
    for spec in args.item or []:
        items.append(_parse_item_spec(spec))

    checks: list[dict[str, Any]] = []
    for idx, cspec in enumerate(args.idempotency_check or [], start=1):
        checks.append(_parse_check_spec(cspec, fallback_idx=idx))

    criteria = [str(c) for c in (args.criterion or [])] if args.criterion else []

    bp: dict[str, Any] | None = None
    if args.capture_breakpoint:
        eff_cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path.cwd()
        preview_ledger = {
            "execution_mode": mode,
            "items": items,
            "idempotency_checks": checks,
        }
        bp = collect_breakpoint_fingerprint(cwd=eff_cwd, ledger=preview_ledger, cid=cid)

    ledger = init_task_ledger(
        root_lineage_id,
        goal=args.goal,
        items=items,
        execution_mode=mode,
        acceptance_criteria=criteria,
        idempotency_checks=checks,
        breakpoint=bp,
        updated_by_cid=cid,
        overwrite=bool(args.overwrite),
        force_complete=bool(args.force_complete),
        db_path=db_path,
        handoffs_dir=handoffs_dir,
    )
    _emit({
        "ok": True,
        "action": "init",
        "root_lineage_id": root_lineage_id,
        "ledger": ledger,
    })
    return 0


def _cmd_update(
    args: argparse.Namespace,
    *,
    root_lineage_id: str,
    cid: str | None,
    db_path: pathlib.Path,
    handoffs_dir: pathlib.Path,
    lang: str,
) -> int:
    _ = lang
    if args.mode is not None:
        mode_val = str(args.mode).strip().lower()
        if mode_val not in VALID_EXECUTION_MODES:
            raise ValueError(f"invalid_execution_mode:{mode_val}")
    else:
        mode_val = None

    add_items = [_parse_item_spec(s) for s in (args.add_item or [])]

    patch_by_id: dict[str, dict[str, Any]] = {}
    patch_order: list[str] = []

    def _get_item_patch(item_id: str) -> dict[str, Any]:
        if item_id not in patch_by_id:
            patch_by_id[item_id] = {"id": item_id}
            patch_order.append(item_id)
        return patch_by_id[item_id]

    for spec in args.set_status or []:
        iid, st = _parse_kv_spec(spec, "--set-status")
        _get_item_patch(iid)["status"] = st
    for spec in args.evidence or []:
        iid, ev = _parse_kv_spec(spec, "--evidence")
        _get_item_patch(iid)["evidence"] = ev
    for spec in args.dod or []:
        iid, dv = _parse_kv_spec(spec, "--dod")
        _get_item_patch(iid)["dod"] = dv
    item_updates = [patch_by_id[iid] for iid in patch_order] if patch_order else None

    add_checks = [
        _parse_check_spec(s, fallback_idx=idx)
        for idx, s in enumerate(args.add_idempotency_check or [], start=1)
    ]

    check_patch_by_id: dict[str, dict[str, Any]] = {}
    check_order: list[str] = []
    for spec in args.set_check_status or []:
        ck_id, cst = _parse_kv_spec(spec, "--set-check-status")
        if ck_id not in check_patch_by_id:
            check_patch_by_id[ck_id] = {"id": ck_id}
            check_order.append(ck_id)
        check_patch_by_id[ck_id]["status"] = cst
    check_updates = [check_patch_by_id[k] for k in check_order] if check_order else None

    has_substantive_args = any(
        [
            args.goal is not None,
            mode_val is not None,
            bool(add_items),
            bool(item_updates),
            args.current_item is not None,
            args.criterion is not None,
            bool(add_checks),
            bool(check_updates),
            bool(args.force_complete),
        ]
    )

    if has_substantive_args or not args.capture_breakpoint:
        ledger = update_task_ledger(
            root_lineage_id,
            expected_revision=args.expected_revision,
            goal=args.goal,
            execution_mode=mode_val,
            force_complete=bool(args.force_complete),
            add_items=add_items or None,
            item_updates=item_updates,
            current_item_id=args.current_item,
            acceptance_criteria=args.criterion,
            add_idempotency_checks=add_checks or None,
            idempotency_updates=check_updates,
            updated_by_cid=cid,
            db_path=db_path,
            handoffs_dir=handoffs_dir,
        )
        if args.capture_breakpoint:
            eff_cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path.cwd()
            bp = collect_breakpoint_fingerprint(cwd=eff_cwd, ledger=ledger, cid=cid)
            ledger = update_task_ledger(
                root_lineage_id,
                breakpoint=bp,
                bump_revision=False,
                updated_by_cid=cid,
                db_path=db_path,
                handoffs_dir=handoffs_dir,
            )
    else:
        existing = get_task_ledger(root_lineage_id, db_path=db_path, handoffs_dir=handoffs_dir)
        if existing is None:
            raise ValueError(f"task_ledger_not_found:{root_lineage_id}")
        eff_cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path.cwd()
        bp = collect_breakpoint_fingerprint(cwd=eff_cwd, ledger=existing, cid=cid)
        ledger = update_task_ledger(
            root_lineage_id,
            expected_revision=args.expected_revision,
            breakpoint=bp,
            bump_revision=False,
            updated_by_cid=cid,
            db_path=db_path,
            handoffs_dir=handoffs_dir,
        )

    _emit({
        "ok": True,
        "action": "update",
        "root_lineage_id": root_lineage_id,
        "ledger": ledger,
    })
    return 0


def _cmd_show(
    args: argparse.Namespace,
    *,
    root_lineage_id: str,
    cid: str | None,
    db_path: pathlib.Path,
    handoffs_dir: pathlib.Path,
    lang: str,
) -> int:
    _ = cid
    fmt = str(args.format or "json").strip().lower()
    if fmt not in ("json", "markdown"):
        raise ValueError(f"invalid_format:{fmt}")

    ledger = get_task_ledger(root_lineage_id, db_path=db_path, handoffs_dir=handoffs_dir)
    if ledger is None:
        if fmt == "markdown":
            msg = (
                f"未找到血缘链 `{root_lineage_id}` 的任务台账。"
                if lang == "zh-CN"
                else f"No task ledger found for lineage `{root_lineage_id}`."
            )
            print(msg)
            return 0
        _emit({
            "ok": True,
            "exists": False,
            "root_lineage_id": root_lineage_id,
        })
        return 0

    if fmt == "markdown":
        sys.stdout.write(_format_ledger_markdown(ledger, lang=lang))
        return 0

    _emit({
        "ok": True,
        "exists": True,
        "root_lineage_id": root_lineage_id,
        "ledger": ledger,
    })
    return 0


def _cmd_verify(
    args: argparse.Namespace,
    *,
    root_lineage_id: str,
    cid: str | None,
    db_path: pathlib.Path,
    handoffs_dir: pathlib.Path,
    lang: str,
) -> int:
    ledger = get_task_ledger(root_lineage_id, db_path=db_path, handoffs_dir=handoffs_dir)
    if ledger is None:
        raise ValueError(f"task_ledger_not_found:{root_lineage_id}")

    eff_cwd = pathlib.Path(args.cwd) if args.cwd else pathlib.Path.cwd()
    live_bp = collect_breakpoint_fingerprint(cwd=eff_cwd, ledger=ledger, cid=cid)
    stored_bp = ledger.get("breakpoint") if isinstance(ledger.get("breakpoint"), dict) else {}
    drift = diff_breakpoint_fingerprints(stored_bp, live_bp)

    checked_paths: list[dict[str, Any]] = []
    for raw_p in args.check_path or []:
        p = pathlib.Path(raw_p)
        resolved = p if p.is_absolute() else (eff_cwd / p)
        exists = resolved.exists()
        checked_paths.append({
            "path": raw_p,
            "exists": exists,
            "is_file": resolved.is_file() if exists else False,
            "is_dir": resolved.is_dir() if exists else False,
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
    recommended = _build_recommended_step0_actions(
        ledger=ledger,
        drift=drift,
        checked_paths=checked_paths,
        pending_checks=pending_checks,
        unfinished_items=unfinished_items,
        lang=lang,
    )

    _emit({
        "ok": True,
        "action": "verify",
        "read_only": True,
        "root_lineage_id": root_lineage_id,
        "execution_mode": ledger.get("execution_mode"),
        "revision": ledger.get("revision"),
        "stored_breakpoint": stored_bp,
        "live_breakpoint": live_bp,
        "drift": drift,
        "checked_paths": checked_paths,
        "pending_idempotency_checks": pending_checks,
        "unfinished_items": unfinished_items,
        "summary": ledger.get("summary") or {},
        "recommended_step0_actions": recommended,
    })
    return 0


def _cmd_reset_stall(
    args: argparse.Namespace,
    *,
    root_lineage_id: str,
    cid: str | None,
    db_path: pathlib.Path,
    handoffs_dir: pathlib.Path,
    lang: str,
) -> int:
    _ = lang
    ledger = reset_task_ledger_stall(
        root_lineage_id,
        db_path=db_path,
        handoffs_dir=handoffs_dir,
    )

    ctx_state_cleared = False
    ctx_state_path_str: str | None = None
    if args.also_clear_ctx_state and cid:
        brain_root = pathlib.Path(args.brain_root) if args.brain_root else get_brain_root()
        ctx_state_path = brain_root / cid / "scratch" / "ctx_state.json"
        ctx_state_path_str = str(ctx_state_path)
        if ctx_state_path.is_file():
            def _clear_mutator(state: dict[str, Any]) -> None:
                state["stall_continue_count"] = 0
                state["stall_continue_ledger_rev"] = ledger.get("revision")
                state["stall_continue_user_step"] = None
                state["stall_continue_total_in_gen"] = 0
                state["stall_continue_last_ts"] = None
                state["updated_at"] = now_iso()

            mutate_state_atomic(ctx_state_path, _clear_mutator, lock_timeout=2.0)
            ctx_state_cleared = True

    _emit({
        "ok": True,
        "action": "reset-stall",
        "root_lineage_id": root_lineage_id,
        "revision": ledger.get("revision"),
        "stall_state": ledger.get("stall_state"),
        "ctx_state_cleared": ctx_state_cleared,
        "ctx_state_path": ctx_state_path_str,
        "ledger": ledger,
    })
    return 0


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Externalized Task Ledger & Read-Only Breakpoint Verification CLI (agy-context-handoff V2.2)."
    )
    ap.add_argument("--cid", default=None, help="Conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")
    ap.add_argument("--root-lineage-id", default=None, help="Canonical root lineage ID")
    ap.add_argument("--db", default=None, help="Optional path to lineage.sqlite")
    ap.add_argument("--handoffs-dir", default=None, help="Optional canonical handoffs directory")
    ap.add_argument("--lang", default=None, help="Runtime output language (en or zh-CN)")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--cid", default=argparse.SUPPRESS, help="Conversation ID (defaults to ANTIGRAVITY_CONVERSATION_ID)")
    common.add_argument("--root-lineage-id", default=argparse.SUPPRESS, help="Canonical root lineage ID")
    common.add_argument("--db", default=argparse.SUPPRESS, help="Optional path to lineage.sqlite")
    common.add_argument("--handoffs-dir", default=argparse.SUPPRESS, help="Optional canonical handoffs directory")
    common.add_argument("--lang", default=argparse.SUPPRESS, help="Runtime output language (en or zh-CN)")

    sub = ap.add_subparsers(dest="subcommand", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize a new Task Ledger in SQLite + JSON mirror")
    p_init.add_argument("--goal", required=True, help="Primary task goal")
    p_init.add_argument("--mode", default="autonomous", help="Execution mode: autonomous|awaiting_user|paused|completed")
    p_init.add_argument("--item", action="append", default=[], help='Task item "<id>:<title>" or JSON object (repeatable)')
    p_init.add_argument("--items-file", default=None, help="Path to JSON file containing task items array")
    p_init.add_argument("--criterion", action="append", default=[], help="Acceptance criterion (repeatable)")
    p_init.add_argument(
        "--idempotency-check",
        action="append",
        default=[],
        help='Idempotency check "<id>:<action>" or JSON object (repeatable)',
    )
    p_init.add_argument("--capture-breakpoint", action="store_true", help="Capture read-only git/workspace breakpoint")
    p_init.add_argument("--cwd", default=None, help="Working directory for --capture-breakpoint")
    p_init.add_argument("--overwrite", action="store_true", help="Overwrite existing ledger (bumps revision)")
    p_init.add_argument("--force-complete", action="store_true", help="Bypass completion gate when initializing as completed")

    p_upd = sub.add_parser("update", parents=[common], help="Atomically update Task Ledger state with optional CAS")
    p_upd.add_argument("--expected-revision", type=int, default=None, help="Optimistic CAS expected revision number")
    p_upd.add_argument("--goal", default=None, help="Updated goal")
    p_upd.add_argument("--mode", default=None, help="Updated execution mode: autonomous|awaiting_user|paused|completed")
    p_upd.add_argument("--force-complete", action="store_true", help="Allow --mode completed with unfinished items")
    p_upd.add_argument("--add-item", action="append", default=[], help='Add item "<id>:<title>" or JSON object (repeatable)')
    p_upd.add_argument("--set-status", action="append", default=[], help='Set item status "<id>=<status>" (repeatable)')
    p_upd.add_argument("--evidence", action="append", default=[], help='Set item evidence "<id>=<text>" (repeatable)')
    p_upd.add_argument("--dod", action="append", default=[], help='Set item DoD "<id>=<text>" (repeatable)')
    p_upd.add_argument("--current-item", default=None, help="Explicitly set current_item_id")
    p_upd.add_argument("--criterion", action="append", default=None, help="Replace acceptance criteria (repeatable)")
    p_upd.add_argument(
        "--add-idempotency-check",
        action="append",
        default=[],
        help='Add idempotency check "<id>:<action>" or JSON object (repeatable)',
    )
    p_upd.add_argument(
        "--set-check-status",
        action="append",
        default=[],
        help='Set check status "<id>=<status>" (repeatable)',
    )
    p_upd.add_argument("--capture-breakpoint", action="store_true", help="Capture and store live read-only breakpoint")
    p_upd.add_argument("--cwd", default=None, help="Working directory for --capture-breakpoint")

    p_show = sub.add_parser("show", parents=[common], help="Read Task Ledger as JSON or Markdown")
    p_show.add_argument("--format", default="json", help="Output format: json|markdown (default: json)")

    p_ver = sub.add_parser(
        "verify",
        parents=[common],
        help="Strictly read-only Step-0 verification comparing stored breakpoint against live workspace",
    )
    p_ver.add_argument("--cwd", default=None, help="Working directory to inspect (defaults to os.getcwd())")
    p_ver.add_argument("--check-path", action="append", default=[], help="Read-only path existence check (repeatable)")

    p_rst = sub.add_parser("reset-stall", parents=[common], help="Reset stall counters without bumping revision")
    p_rst.add_argument(
        "--also-clear-ctx-state",
        action="store_true",
        help="Also reset stall_continue_* counters in <brain_root>/<cid>/scratch/ctx_state.json",
    )
    p_rst.add_argument("--brain-root", default=None, help="Optional Antigravity brain root directory")

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)

    db_path = pathlib.Path(args.db) if args.db else get_default_db_path()
    handoffs_dir = pathlib.Path(args.handoffs_dir) if args.handoffs_dir else get_default_handoffs_dir()
    lang = resolve_runtime_lang(args.lang, db_path=db_path)

    root_lineage_id = ""
    try:
        root_lineage_id, cid = _resolve_target_ids(args, db_path)
        handlers = {
            "init": _cmd_init,
            "update": _cmd_update,
            "show": _cmd_show,
            "verify": _cmd_verify,
            "reset-stall": _cmd_reset_stall,
        }
        return handlers[args.subcommand](
            args,
            root_lineage_id=root_lineage_id,
            cid=cid,
            db_path=db_path,
            handoffs_dir=handoffs_dir,
            lang=lang,
        )
    except RevisionConflictError as exc:
        _emit({
            "ok": False,
            "reason": "revision_conflict",
            "root_lineage_id": root_lineage_id,
            "detail": str(exc),
        })
        return 2
    except CompletionGateError as exc:
        _emit({
            "ok": False,
            "reason": "completion_gate_blocked",
            "root_lineage_id": root_lineage_id,
            "unfinished_ids": list(exc.unfinished_ids),
            "unfinished_items": list(exc.unfinished_items),
            "detail": str(exc),
        })
        return 2
    except ValueError as exc:
        _emit({
            "ok": False,
            "reason": _extract_value_error_reason(exc),
            "root_lineage_id": root_lineage_id,
            "detail": str(exc),
        })
        return 2
    except Exception as exc:
        _emit({
            "ok": False,
            "reason": "unexpected_error",
            "root_lineage_id": root_lineage_id,
            "detail": str(exc),
        })
        return 1


if __name__ == "__main__":
    sys.exit(main())
