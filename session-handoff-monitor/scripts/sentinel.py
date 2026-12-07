#!/usr/bin/env python3
"""Zero-token background sentinel for Antigravity session monitoring and auto-handoff (V2.2)."""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time
from typing import Any

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import (
    DEFAULT_FORCE_INJECT_THRESHOLD,
    DEFAULT_MODEL_FALLBACK,
    DEFAULT_THRESHOLD,
    TranscriptCache,
    get_brain_root,
    get_conversation_safe,
    get_default_outer_thresholds,
    inspect_swarm_and_subagents,
    looks_like_handoff_reply,
    mutate_state_atomic,
    now_iso,
    parse_iso_ts,
    read_last_planner_full,
    read_state_safe,
)
from lineage_db import (
    get_default_db_path,
    get_session_lineage,
    get_task_ledger,
    get_task_ledger_for_cid,
    inspect_lock,
    resolve_leaf_descendant,
    resolve_root_lineage_id,
    upsert_session_lineage,
)

MAX_FORCE_INJECT_ATTEMPTS = 3
FORCE_INJECT_COOLDOWN_SEC = 60.0
FORCE_INJECT_CTX_JUMP = 8000
FORCE_INJECT_MIN_DEBOUNCE_SEC = 15.0
RPC_FAILURE_THRESHOLD = 3
MAX_STALL_NUDGES = 3
STALL_NUDGE_BACKOFF_SECS = (90.0, 180.0, 300.0)

_IMMEDIATE_RPC_ERR_RE = re.compile(
    r"(?:\bHTTP\s+(?:Error\s+)?(?:401|403)\b|Unauthorized|Forbidden|"
    r"ConnectionRefused|connection\s+refused|actively\s+refused|积极拒绝|"
    r"WinError\s*10061|Errno\s*111|not\s+allowed\s+for\s+HTTP|missing_ls_env)",
    re.IGNORECASE,
)


def _is_immediate_rpc_error(error_text: str) -> bool:
    return bool(_IMMEDIATE_RPC_ERR_RE.search(error_text or ""))


def _is_orchestrator_model(model: str | None) -> bool:
    return bool(model and "orchestrator" in model.lower())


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


def _read_ctx_state_safe(cid: str, brain_root: pathlib.Path) -> dict[str, Any]:
    path = pathlib.Path(brain_root) / cid / "scratch" / "ctx_state.json"
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _has_ctx_state_stop_veto(ctx_state: dict[str, Any], tr: dict[str, Any]) -> bool:
    if not isinstance(ctx_state, dict) or not ctx_state:
        return False
    stop_reason = ctx_state.get("last_stop_reason")
    stop_fully_idle = ctx_state.get("last_stop_fully_idle")
    if stop_reason != "USER_CANCELED" and stop_fully_idle is not False:
        return False
    stop_step = ctx_state.get("last_stop_step")
    if not (isinstance(stop_step, int) and not isinstance(stop_step, bool)):
        return False
    last_step = int(tr.get("last_step") if tr.get("last_step") is not None else -1)
    last_human_step = int(
        tr.get("last_human_user_step") if tr.get("last_human_user_step") is not None else -1
    )
    return stop_step >= (last_step - 1) and last_human_step <= stop_step


def _load_slot_task_ledger(
    slot: dict[str, Any],
    cid: str,
    db_path: pathlib.Path | None,
) -> tuple[str, dict[str, Any] | None]:
    slot_root = str(slot.get("root_lineage_id") or "").strip()
    ledger: dict[str, Any] | None = None
    if slot_root:
        try:
            ledger = get_task_ledger(slot_root, db_path=db_path)
        except Exception:
            ledger = None
    if ledger is None:
        try:
            ledger = get_task_ledger_for_cid(cid, db_path=db_path)
        except Exception:
            ledger = None
    if ledger is not None and ledger.get("root_lineage_id"):
        return str(ledger["root_lineage_id"]), ledger
    if slot_root:
        return slot_root, None
    try:
        resolved = resolve_root_lineage_id(cid, db_path=db_path)
        return (resolved or cid), None
    except Exception:
        return cid, None


def _migrate_slot_history_to_lineage(
    slot: dict[str, Any],
    db_path: pathlib.Path | None,
) -> bool:
    """Persist legacy V2 slot['history'] entries to lineage.sqlite before slimming JSON."""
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


def _apply_slot_adoption(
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


def inspect_all(
    state: dict[str, Any],
    brain_root: pathlib.Path,
    cache: TranscriptCache,
    *,
    db_path: pathlib.Path | None = None,
    rpc_failures: dict[str, int] | None = None,
    auto_adopt: bool = False,
    state_path: pathlib.Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    snapshot: dict[str, Any] = {"ts": now_iso(), "self": {}, "slots": {}}
    if rpc_failures is None:
        rpc_failures = {}

    active_cids: set[str] = set()
    def_threshold, def_force_threshold = get_default_outer_thresholds(db_path)

    # 1. Monitor self context first for recursive monitor self-handoff
    self_cfg = state["self"]
    self_cid = self_cfg["conversation_id"]
    active_cids.add(self_cid)
    self_parent_orch = _resolve_parent_orchestrator(self_cid, db_path)
    self_stats = cache.read_stats(
        self_cid,
        brain_root,
        state_model=self_cfg.get("model"),
        parent_orchestrator=self_parent_orch,
    )
    self_threshold = self_cfg.get("threshold", def_threshold)
    self_lock = inspect_lock(self_cid, db_path=db_path)
    self_lock_state = self_lock.get("state") if self_lock else None
    self_lock_deferred = bool(
        self_lock
        and (
            (self_lock_state == "preparing" and bool(self_lock.get("lease_active")))
            or self_lock_state in ("created", "committed")
        )
    )
    snapshot["self"] = {
        "cid": self_cid,
        "ctx": self_stats["ctx"],
        "out": self_stats["out_tokens"],
        "model": self_stats["inferred_model"] or self_stats["model"] or self_cfg.get("model"),
        "threshold": self_threshold,
        "lock_deferred": self_lock_deferred,
    }
    if self_stats["ctx"] >= self_threshold and not self_lock_deferred:
        events.append({
            "event": "SELF_THRESHOLD",
            "cid": self_cid,
            "ctx": self_stats["ctx"],
            "threshold": self_threshold,
        })

    now_ts = time.time()
    pending_adoptions: list[tuple[str, str, dict[str, Any]]] = []

    # 2. Check each monitored slot
    for slot in state.get("slots", []):
        name = slot["name"]
        cid = slot["conversation_id"]
        active_cids.add(cid)
        status = slot.get("status", "watching")
        threshold = slot.get("threshold", def_threshold)

        # 2a. Check lineage leaf descendant & 3-phase handoff lock first
        lock = inspect_lock(cid, db_path=db_path)
        leaf = resolve_leaf_descendant(cid, db_path=db_path)
        if (
            leaf is None
            and lock
            and lock.get("state") == "committed"
            and lock.get("new_cid")
            and lock["new_cid"] != cid
        ):
            leaf = {
                "cid": lock["new_cid"],
                "generation": (slot.get("generation") or 1) + 1,
                "model_requested": slot.get("model"),
                "chain": [cid, lock["new_cid"]],
            }

        lock_state = lock.get("state") if lock else None
        lock_deferred = bool(
            lock
            and (
                (lock_state == "preparing" and bool(lock.get("lease_active")))
                or lock_state == "created"
            )
        )

        # If a committed successor already exists, emit SLOT_ADOPT (and optionally auto-adopt)
        if leaf and leaf.get("cid") and leaf["cid"] != cid:
            adopt_snap: dict[str, Any] = {
                "cid": cid,
                "status": status,
                "runState": None,
                "ctx": 0,
                "out": 0,
                "model": leaf.get("model_requested") or slot.get("model"),
                "inferred_model": leaf.get("model_requested") or slot.get("model"),
                "lock_state": lock_state,
                "lock_deferred": False,
                "leaf_cid": leaf["cid"],
            }
            snapshot["slots"][name] = adopt_snap
            if status in ("paused", "done"):
                continue

            adopt_event: dict[str, Any] = {
                "event": "SLOT_ADOPT",
                "slot": name,
                "old_cid": cid,
                "new_cid": leaf["cid"],
                "generation": leaf.get("generation"),
                "model": leaf.get("model_requested"),
                "chain": leaf.get("chain"),
            }
            if auto_adopt:
                pending_adoptions.append((name, cid, leaf))
                adopt_event["auto_adopted"] = True
                adopt_snap["adopted_to"] = leaf["cid"]
                active_cids.add(str(leaf["cid"]))
            events.append(adopt_event)
            rpc_failures.pop(name, None)
            continue

        # Read transcript stats with full Defect 2/4/5 context
        req_id = slot.get("handoff_request_id")
        expected_marker = f"[handoff-req:{req_id}]" if req_id else None
        parent_orch = _resolve_parent_orchestrator(cid, db_path)
        tr = cache.read_stats(
            cid,
            brain_root,
            state_model=slot.get("model"),
            parent_orchestrator=parent_orch,
            expected_handoff_marker=expected_marker,
        )

        # If lock is actively preparing or created, defer this slot to avoid dual-active races
        if lock_deferred:
            snapshot["slots"][name] = {
                "cid": cid,
                "status": status,
                "runState": None,
                "ctx": tr["ctx"],
                "out": tr["out_tokens"],
                "model": tr["model"] or slot.get("model"),
                "inferred_model": tr["inferred_model"] or slot.get("model"),
                "last_step": tr["last_step"],
                "last_handoff_step": tr["last_handoff_step"],
                "last_type": tr["last_type"],
                "last_status": tr["last_status"],
                "last_error": tr["last_error"],
                "is_quota_error": bool(tr.get("is_quota_error")),
                "is_rate_limit": bool(tr.get("is_rate_limit")),
                "lock_state": lock_state,
                "lock_deferred": True,
                "lock_initiator": lock.get("initiator") if lock else None,
                "updateTime": None,
            }
            continue

        # 2b. Query LS ConversationService/GetConversation with Defect 6 + P1-3 failure tracking
        conv = get_conversation_safe(cid)
        run_state = None
        update_time = None
        rpc_error: str | None = None
        if isinstance(conv, dict) and "_error" not in conv:
            run_state = conv.get("state", {}).get("runState")
            update_time = conv.get("state", {}).get("updateTime")
            rpc_failures[name] = 0
        else:
            if conv is None:
                rpc_error = "missing_ls_env: ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN not set"
            elif isinstance(conv, dict) and "_error" in conv:
                rpc_error = str(conv["_error"])
            else:
                rpc_error = f"unexpected_rpc_response: {type(conv).__name__}"

            if status not in ("paused", "done"):
                count = rpc_failures.get(name, 0) + 1
                rpc_failures[name] = count
                if count >= RPC_FAILURE_THRESHOLD or _is_immediate_rpc_error(rpc_error):
                    events.append({
                        "event": "RPC_UNAVAILABLE",
                        "slot": name,
                        "cid": cid,
                        "error": rpc_error,
                        "consecutive_failures": count,
                    })

        is_quota = bool(tr.get("is_quota_error"))
        is_rate_limit = bool(tr.get("is_rate_limit"))

        slot_snap: dict[str, Any] = {
            "cid": cid,
            "status": status,
            "runState": run_state,
            "ctx": tr["ctx"],
            "out": tr["out_tokens"],
            "model": tr["model"] or slot.get("model"),
            "inferred_model": tr["inferred_model"] or slot.get("model"),
            "last_step": tr["last_step"],
            "last_handoff_step": tr["last_handoff_step"],
            "last_type": tr["last_type"],
            "last_status": tr["last_status"],
            "last_error": tr["last_error"],
            "is_quota_error": is_quota,
            "is_rate_limit": is_rate_limit,
            "lock_state": lock_state,
            "lock_deferred": False,
            "updateTime": update_time,
        }
        if rpc_error:
            slot_snap["rpc_error"] = rpc_error
            slot_snap["rpc_consecutive_failures"] = rpc_failures.get(name, 0)
        snapshot["slots"][name] = slot_snap

        if status in ("paused", "done"):
            continue

        if status == "handoff_requested":
            sent_step = slot.get("handoff_sent_after_step")
            if sent_step is None:
                sent_step = -1
            wait_after = max(sent_step, slot.get("handoff_wait_after_step") or -1)
            # P1-2: keep initial request timestamp separate from timeout refresh clock
            req_ts = parse_iso_ts(slot.get("handoff_requested_at"))
            initial_req_ts = parse_iso_ts(
                slot.get("handoff_initial_requested_at") or slot.get("handoff_requested_at")
            )
            elapsed = (now_ts - req_ts) if req_ts else 0.0
            last_handoff_step = tr.get("last_handoff_step", -1)
            handoff_received = last_handoff_step > sent_step
            force_threshold = slot.get("force_inject_threshold", def_force_threshold)

            # P1-3: never swallow hard quota exhaustion under force-inject (512k default, customizable via thresholds.json)
            if run_state == "RUN_STATE_IDLE" and tr["has_terminal_error"] and is_quota:
                if tr["last_step"] > wait_after:
                    events.append({
                        "event": "HANDOFF_ERROR_IDLE",
                        "slot": name,
                        "cid": cid,
                        "last_step": tr["last_step"],
                        "last_error": tr["last_error"] or tr["last_planner_error"],
                        "is_quota_error": True,
                        "is_rate_limit": is_rate_limit,
                    })
                continue

            # Defect 8 + P1-3: retryable force-inject past force_threshold (512k default; max 3 attempts; 60s cooldown or >=8000 jump with 15s debounce)
            raw_force_count = int(slot.get("force_inject_count") or 0)
            force_injected_ts = parse_iso_ts(slot.get("force_injected_at"))
            force_inject_count = (
                raw_force_count if raw_force_count > 0 else (1 if force_injected_ts is not None else 0)
            )
            last_force_inject_ctx = int(slot.get("last_force_inject_ctx") or 0)
            is_first_force = force_inject_count == 0 and force_injected_ts is None
            cooldown_elapsed = (
                force_injected_ts is not None
                and (now_ts - force_injected_ts) >= FORCE_INJECT_COOLDOWN_SEC
            )
            min_debounce_ok = (
                force_injected_ts is None
                or (now_ts - force_injected_ts) >= FORCE_INJECT_MIN_DEBOUNCE_SEC
            )
            ctx_grew_enough = (
                last_force_inject_ctx > 0
                and (tr["ctx"] - last_force_inject_ctx) >= FORCE_INJECT_CTX_JUMP
                and min_debounce_ok
            )

            if (
                not handoff_received
                and tr["ctx"] > force_threshold
                and not (tr["has_terminal_error"] and is_quota)
                and force_inject_count < MAX_FORCE_INJECT_ATTEMPTS
                and (is_first_force or cooldown_elapsed or ctx_grew_enough)
            ):
                events.append({
                    "event": "HANDOFF_FORCE_INJECT",
                    "slot": name,
                    "cid": cid,
                    "ctx": tr["ctx"],
                    "force_threshold": force_threshold,
                    "attempt": force_inject_count + 1,
                    "runState": run_state,
                    "last_step": tr["last_step"],
                    "delivery_mode": slot.get("delivery_mode"),
                })
            elif (
                handoff_received
                and run_state == "RUN_STATE_IDLE"
                and tr["last_planner_step"] > max(wait_after, last_handoff_step)
                and not tr["has_terminal_error"]
            ):
                # Defect 4 + P1-1/P1-2: freshness against initial_req_ts + consistent expected_from_cid
                min_mtime = (initial_req_ts - 5.0) if initial_req_ts is not None else None
                is_handoff, _ = looks_like_handoff_reply(
                    tr["last_planner_content"],
                    min_mtime=min_mtime,
                    expected_from_cid=cid,
                )
                if not is_handoff:
                    full_reply = read_last_planner_full(
                        cid,
                        brain_root,
                        state_model=slot.get("model"),
                        min_doc_mtime=min_mtime,
                    )
                    is_handoff = bool(full_reply.get("looks_like_handoff"))

                if is_handoff:
                    events.append({
                        "event": "HANDOFF_READY",
                        "slot": name,
                        "cid": cid,
                        "last_planner_step": tr["last_planner_step"],
                        "ctx": tr["ctx"],
                        "model": tr["inferred_model"] or tr["model"] or slot.get("model"),
                    })
                else:
                    last_ts = parse_iso_ts(tr["last_time"]) or parse_iso_ts(update_time)
                    idle_age = (now_ts - last_ts) if last_ts else elapsed
                    if idle_age >= 180:
                        preview = tr["last_planner_content"][-220:] if tr["last_planner_content"] else ""
                        events.append({
                            "event": "HANDOFF_IDLE_UNCONFIRMED",
                            "slot": name,
                            "cid": cid,
                            "last_planner_step": tr["last_planner_step"],
                            "idle_sec": int(idle_age),
                            "ctx": tr["ctx"],
                            "tail_preview": preview,
                        })
            elif run_state == "RUN_STATE_IDLE" and tr["has_terminal_error"]:
                last_ts = parse_iso_ts(tr["last_time"]) or parse_iso_ts(update_time)
                if last_ts is None or (now_ts - last_ts) >= 45:
                    if tr["last_step"] > wait_after:
                        events.append({
                            "event": "HANDOFF_ERROR_IDLE",
                            "slot": name,
                            "cid": cid,
                            "last_step": tr["last_step"],
                            "last_error": tr["last_error"] or tr["last_planner_error"],
                            "is_quota_error": is_quota,
                            "is_rate_limit": is_rate_limit,
                        })
            elif not handoff_received and req_ts is not None and elapsed >= 180 and run_state == "RUN_STATE_IDLE":
                events.append({
                    "event": "HANDOFF_NO_ACK",
                    "slot": name,
                    "cid": cid,
                    "elapsed_sec": int(elapsed),
                })
            elif req_ts is not None and elapsed >= 900:
                events.append({
                    "event": "HANDOFF_TIMEOUT",
                    "slot": name,
                    "cid": cid,
                    "runState": run_state,
                    "elapsed_sec": int(elapsed),
                    "ctx": tr["ctx"],
                    "handoff_received": handoff_received,
                })
            continue

        # status == "watching"
        # P1-3: Hard quota exhaustion MUST take priority over HANDOFF_NEEDED (450k default)
        if tr["has_terminal_error"] and is_quota:
            if run_state == "RUN_STATE_IDLE":
                stored_nudges = slot.get("consecutive_error_nudges") or 0
                last_nudged = slot.get("last_nudged_step")
                recovered = (
                    stored_nudges > 0
                    and last_nudged is not None
                    and tr["last_planner_status"] == "DONE"
                    and tr["last_planner_step"] > last_nudged
                )
                effective_nudges = 0 if recovered else stored_nudges
                if tr["last_step"] != last_nudged and effective_nudges < 5:
                    events.append({
                        "event": "ERROR_IDLE",
                        "slot": name,
                        "cid": cid,
                        "last_step": tr["last_step"],
                        "last_error": tr["last_error"] or tr["last_planner_error"],
                        "is_quota_error": True,
                        "is_rate_limit": is_rate_limit,
                        "nudges": effective_nudges,
                        "recovered_since_last_nudge": recovered,
                        "delivery_mode": slot.get("delivery_mode"),
                    })
            continue

        if tr["ctx"] >= threshold:
            swarm_info = inspect_swarm_and_subagents(cid, brain_root)
            active_workers = _extract_active_swarm_workers(swarm_info)
            slot_snap["active_swarm_workers"] = active_workers
            events.append({
                "event": "HANDOFF_NEEDED",
                "slot": name,
                "cid": cid,
                "ctx": tr["ctx"],
                "out": tr["out_tokens"],
                "runState": run_state,
                "last_step": tr["last_step"],
                "model": tr["inferred_model"] or tr["model"] or slot.get("model"),
                "delivery_mode": slot.get("delivery_mode"),
                "active_swarm_workers": active_workers,
                "has_terminal_error": bool(tr["has_terminal_error"]),
                "is_quota_error": is_quota,
                "is_rate_limit": is_rate_limit,
            })
            continue

        if run_state == "RUN_STATE_IDLE" and tr["has_terminal_error"]:
            last_ts = parse_iso_ts(tr["last_time"]) or parse_iso_ts(update_time)
            age = (now_ts - last_ts) if last_ts else 999
            stored_nudges = slot.get("consecutive_error_nudges") or 0
            last_nudged = slot.get("last_nudged_step")
            # Auto-reset effective streak if the session successfully completed a turn after the last nudge
            recovered = (
                stored_nudges > 0
                and last_nudged is not None
                and tr["last_planner_status"] == "DONE"
                and tr["last_planner_step"] > last_nudged
            )
            effective_nudges = 0 if recovered else stored_nudges
            backoff = 60 if effective_nudges < 3 else 300
            if age >= backoff and tr["last_step"] != last_nudged and effective_nudges < 5:
                events.append({
                    "event": "ERROR_IDLE",
                    "slot": name,
                    "cid": cid,
                    "last_step": tr["last_step"],
                    "last_error": tr["last_error"] or tr["last_planner_error"],
                    "is_quota_error": is_quota,
                    "is_rate_limit": is_rate_limit,
                    "nudges": effective_nudges,
                    "recovered_since_last_nudge": recovered,
                    "delivery_mode": slot.get("delivery_mode"),
                })
            continue

        # Phase 3 Pillar 3: Outer anti-stall detection for idle autonomous task ledgers
        if run_state == "RUN_STATE_IDLE" and not tr["has_terminal_error"] and tr["ctx"] < threshold:
            if lock_state in ("committed", "revisited"):
                continue
            if (brain_root / cid / "scratch" / "handed_off.lock").is_file():
                continue

            root_id, ledger = _load_slot_task_ledger(slot, cid, db_path)
            if ledger is None:
                continue

            summary = ledger.get("summary") if isinstance(ledger.get("summary"), dict) else {}
            ledger_mode = str(ledger.get("execution_mode") or "")
            ledger_rev = int(ledger.get("revision") or 0)
            unfinished_count = int(summary.get("unfinished_count") or 0)
            actionable_count = int(summary.get("actionable_count") or 0)
            slot_snap["ledger_mode"] = ledger_mode
            slot_snap["ledger_revision"] = ledger_rev
            slot_snap["ledger_unfinished"] = unfinished_count

            if ledger_mode != "autonomous" or actionable_count <= 0:
                continue

            # P0/P1 safety vetoes: user cancel, pending background task, plan mode, ask_question, ctx_state stop flags
            if tr.get("last_canceled") is True:
                continue
            if tr.get("has_pending_background_task") is True:
                continue
            if tr.get("in_plan_mode") is True:
                continue
            if tr.get("last_planner_called_ask_question") is True:
                continue
            ctx_state = _read_ctx_state_safe(cid, brain_root)
            if _has_ctx_state_stop_veto(ctx_state, tr):
                continue

            # Fast disk Swarm check before backoff/RPC
            swarm_fast = inspect_swarm_and_subagents(cid, brain_root, check_subagent_rpc=False)
            active_workers_fast = _extract_active_swarm_workers(swarm_fast)
            if active_workers_fast:
                slot_snap["active_swarm_workers"] = active_workers_fast
                continue

            # Auto-reset & backoff (90s -> 180s -> 300s, cap 3; never reset by stall nudges)
            stored_stall_nudges = int(slot.get("consecutive_stall_nudges") or 0)
            last_nudge_step = slot.get("last_stall_nudge_step")
            last_nudge_rev = slot.get("last_stall_nudge_rev")
            last_nudge_ts = parse_iso_ts(slot.get("last_stall_nudge_at"))
            last_human_step = int(
                tr.get("last_human_user_step") if tr.get("last_human_user_step") is not None else -1
            )
            recovered = bool(
                stored_stall_nudges > 0
                and (
                    (last_nudge_rev is not None and ledger_rev > int(last_nudge_rev))
                    or (last_nudge_step is not None and last_human_step > int(last_nudge_step))
                )
            )
            effective_nudges = 0 if recovered else stored_stall_nudges
            if effective_nudges >= MAX_STALL_NUDGES:
                continue

            stall_backoff = STALL_NUDGE_BACKOFF_SECS[
                min(effective_nudges, len(STALL_NUDGE_BACKOFF_SECS) - 1)
            ]
            activity_ts_candidates = [
                t
                for t in (parse_iso_ts(tr.get("last_time")), parse_iso_ts(update_time))
                if t is not None
            ]
            if effective_nudges > 0 and last_nudge_ts is not None:
                activity_ts_candidates.append(last_nudge_ts)
            if not activity_ts_candidates:
                continue
            if (
                effective_nudges > 0
                and last_nudge_step is not None
                and tr["last_step"] == last_nudge_step
                and last_nudge_ts is None
            ):
                continue

            idle_age = now_ts - max(activity_ts_candidates)
            if idle_age < stall_backoff:
                continue

            # Final RPC subagent guard (invoked only once cheap checks + backoff pass)
            swarm_full = inspect_swarm_and_subagents(cid, brain_root, check_subagent_rpc=True)
            if not swarm_full.get("safe_to_handoff", True):
                active_workers_full = _extract_active_swarm_workers(swarm_full)
                if active_workers_full:
                    slot_snap["active_swarm_workers"] = active_workers_full
                continue

            active_item = (
                summary.get("active_item") if isinstance(summary.get("active_item"), dict) else None
            )
            events.append({
                "event": "TASK_STALLED_IDLE",
                "slot": name,
                "cid": cid,
                "root_lineage_id": root_id,
                "ledger_revision": ledger_rev,
                "unfinished_count": unfinished_count,
                "actionable_count": actionable_count,
                "active_item_id": active_item.get("id") if active_item else None,
                "active_item_title": active_item.get("title") if active_item else None,
                "idle_sec": int(idle_age),
                "backoff_sec": int(stall_backoff),
                "stall_nudges": effective_nudges,
                "next_attempt": effective_nudges + 1,
                "max_attempts": MAX_STALL_NUDGES,
                "recovered_since_last_nudge": recovered,
                "last_step": tr["last_step"],
                "ctx": tr["ctx"],
                "delivery_mode": slot.get("delivery_mode"),
            })

    # P0-3: Apply --auto-adopt via short locked critical section so concurrent edits are never clobbered
    if auto_adopt and pending_adoptions:
        if state_path is not None:
            def _apply_pending_on_latest(latest_state: dict[str, Any]) -> None:
                for slot_name, expected_old_cid, leaf_row in pending_adoptions:
                    target = next(
                        (
                            s
                            for s in latest_state.get("slots", [])
                            if s.get("name") == slot_name and s.get("conversation_id") == expected_old_cid
                        ),
                        None,
                    )
                    if target is not None:
                        _apply_slot_adoption(target, leaf_row, db_path=db_path)

            mutate_state_atomic(state_path, _apply_pending_on_latest)

        # Keep caller's in-memory state consistent as well
        for slot_name, expected_old_cid, leaf_row in pending_adoptions:
            mem_target = next(
                (
                    s
                    for s in state.get("slots", [])
                    if s.get("name") == slot_name and s.get("conversation_id") == expected_old_cid
                ),
                None,
            )
            if mem_target is not None:
                _apply_slot_adoption(mem_target, leaf_row, db_path=db_path)

    if hasattr(cache, "prune"):
        try:
            cache.prune(active_cids)
        except Exception:
            pass

    return events, snapshot


def append_log(log_path: pathlib.Path, record: dict[str, Any]) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-token sentinel for Antigravity sessions (V2.2).")
    ap.add_argument("--state", required=True, help="Path to monitor-state.json")
    ap.add_argument("--interval", type=float, default=30.0, help="Polling interval in seconds")
    ap.add_argument("--heartbeat", type=float, default=10800.0, help="Heartbeat exit interval in seconds (0 disables)")
    ap.add_argument("--once", action="store_true", help="Inspect once and exit")
    ap.add_argument("--db", help="Optional path to lineage.sqlite (overrides ANTIGRAVITY_LINEAGE_DB)")
    ap.add_argument(
        "--auto-adopt",
        action="store_true",
        help="Automatically update monitor-state.json (via locked atomic mutation) on SLOT_ADOPT",
    )
    args = ap.parse_args()

    brain_root = get_brain_root()
    state_path = pathlib.Path(args.state)
    db_path = pathlib.Path(args.db) if args.db else get_default_db_path()
    log_path = state_path.parent / "monitor-log.jsonl"
    cache = TranscriptCache()
    started = time.time()
    last_logged_ctx: dict[str, int] = {}
    last_logged_rs: dict[str, str | None] = {}
    rpc_failures: dict[str, int] = {}
    state_read_failures = 0

    while True:
        try:
            state = read_state_safe(state_path)
            state_read_failures = 0
        except Exception as exc:
            state_read_failures += 1
            append_log(log_path, {"ts": now_iso(), "state_read_error": str(exc), "count": state_read_failures})
            if args.once or state_read_failures >= 10:
                print(json.dumps({"mode": "error", "error": f"Failed to read state: {exc}"}, ensure_ascii=False))
                return 1
            time.sleep(min(args.interval, 10.0))
            continue

        events, snap = inspect_all(
            state,
            brain_root,
            cache,
            db_path=db_path,
            rpc_failures=rpc_failures,
            auto_adopt=bool(args.auto_adopt),
            state_path=state_path,
        )

        changed = False
        for k, v in snap["slots"].items():
            cur_ctx = int(v.get("ctx") or 0)
            prev_c = last_logged_ctx.get(k, -1)
            prev_r = last_logged_rs.get(k)
            if abs(cur_ctx - prev_c) >= 15000 or v.get("runState") != prev_r or events:
                changed = True
                last_logged_ctx[k] = cur_ctx
                last_logged_rs[k] = v.get("runState")
        if changed or args.once:
            append_log(log_path, {"snap": snap, "events": events})

        if args.once:
            print(json.dumps({"mode": "once", "events": events, "snapshot": snap}, ensure_ascii=False))
            return 0

        if events:
            print(json.dumps({"mode": "trigger", "events": events, "snapshot": snap}, ensure_ascii=False))
            return 0

        if args.heartbeat > 0 and (time.time() - started) >= args.heartbeat:
            print(json.dumps({"mode": "heartbeat", "events": [], "snapshot": snap}, ensure_ascii=False))
            return 0

        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
