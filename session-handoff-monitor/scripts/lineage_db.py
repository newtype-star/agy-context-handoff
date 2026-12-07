#!/usr/bin/env python3
"""SQLite session lineage store, 3-phase CAS lease lock, and Task Ledger store (V2.2).

Pure Python 3 standard library implementation (zero third-party dependencies, no FTS5 tables).
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import sys
import threading
import time
import uuid
from typing import Any

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_MAX_DESCENDANT_HOPS = 50
_MAX_ANCESTOR_HOPS = 100

VALID_EXECUTION_MODES = ("autonomous", "awaiting_user", "paused", "completed")
VALID_ITEM_STATUSES = ("pending", "in_progress", "done", "blocked", "skipped")
VALID_CHECK_STATUSES = ("pending", "verified_done", "needed", "skipped")
_ROOT_LINEAGE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

_INIT_CACHE_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int]] = set()


class LeaseLostError(RuntimeError):
    """Raised when a handoff lease has been lost, expired, aborted, or already committed."""


class RevisionConflictError(RuntimeError):
    """Raised on optimistic CAS expected_revision mismatch in task_ledgers."""


class CompletionGateError(ValueError):
    """Raised when setting execution_mode='completed' while non-skipped items remain unfinished."""

    def __init__(
        self,
        message: str,
        *,
        unfinished_ids: list[str] | None = None,
        unfinished_items: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.unfinished_ids = list(unfinished_ids or [])
        self.unfinished_items = list(unfinished_items or [])


_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS lineage (
        cid                  TEXT PRIMARY KEY,
        root_lineage_id      TEXT NOT NULL,
        parent_cid           TEXT,
        generation           INTEGER NOT NULL,
        project_id           TEXT NOT NULL,
        role                 TEXT NOT NULL DEFAULT 'workspace',
        model_requested      TEXT NOT NULL,
        orchestrator_enabled INTEGER NOT NULL,
        root_anchor_text     TEXT,
        voice_clause         TEXT,
        handoff_doc_path     TEXT,
        handoff_initiator    TEXT,
        created_at           TEXT NOT NULL,
        handed_off_at        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_lineage_parent_cid ON lineage(parent_cid)",
    "CREATE INDEX IF NOT EXISTS idx_lineage_root_gen ON lineage(root_lineage_id, generation)",
    """
    CREATE TABLE IF NOT EXISTS handoff_locks (
        cid                  TEXT PRIMARY KEY,
        state                TEXT NOT NULL,
        initiator            TEXT NOT NULL,
        request_id           TEXT NOT NULL,
        pid                  INTEGER NOT NULL,
        lease_until          REAL NOT NULL,
        doc_path             TEXT,
        new_cid              TEXT,
        committed_step_index INTEGER,
        updated_at           REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_ledgers (
        root_lineage_id          TEXT PRIMARY KEY,
        schema_version           TEXT NOT NULL DEFAULT '1.0',
        goal                     TEXT NOT NULL,
        execution_mode           TEXT NOT NULL DEFAULT 'autonomous',
        revision                 INTEGER NOT NULL DEFAULT 1,
        current_item_id          TEXT,
        items_json               TEXT NOT NULL DEFAULT '[]',
        acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
        idempotency_checks_json  TEXT NOT NULL DEFAULT '[]',
        breakpoint_json          TEXT NOT NULL DEFAULT '{}',
        stall_state_json         TEXT NOT NULL DEFAULT '{}',
        created_at               TEXT NOT NULL,
        updated_at               TEXT NOT NULL,
        updated_by_cid           TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_ledgers_mode ON task_ledgers(execution_mode)",
)


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _get_brain_root() -> pathlib.Path:
    env_root = os.environ.get("ANTIGRAVITY_BRAIN_ROOT")
    if env_root and env_root.strip():
        return pathlib.Path(env_root.strip())
    return pathlib.Path.home() / ".gemini" / "antigravity" / "brain"


def _atomic_write_text(path: pathlib.Path, content: str, retries: int = 5) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise

    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            os.replace(tmp, path)
            return
        except (PermissionError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.05 * (2**attempt))

    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    assert last_exc is not None
    raise last_exc


def get_default_db_path() -> pathlib.Path:
    """Resolve lineage.sqlite path: ANTIGRAVITY_LINEAGE_DB > fixed default plugin-data path."""
    env_db = os.environ.get("ANTIGRAVITY_LINEAGE_DB")
    if env_db and env_db.strip():
        return pathlib.Path(env_db.strip())
    return (
        pathlib.Path.home()
        / ".gemini"
        / "config"
        / "plugin-data"
        / "agy-context-handoff"
        / "lineage.sqlite"
    )


def get_default_handoffs_dir() -> pathlib.Path:
    """Resolve canonical handoffs root directory."""
    env_dir = os.environ.get("ANTIGRAVITY_HANDOFFS_DIR")
    if env_dir and env_dir.strip():
        return pathlib.Path(env_dir.strip())
    return pathlib.Path.home() / ".gemini" / "antigravity" / "handoffs"


def connect_db(db_path: pathlib.Path | None = None) -> sqlite3.Connection:
    """Open lineage SQLite DB in WAL mode with manual transaction control (isolation_level=None)."""
    target = pathlib.Path(db_path) if db_path is not None else get_default_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    resolved_key = (str(target.resolve()), os.getpid())

    needs_init = True
    with _INIT_CACHE_LOCK:
        if resolved_key in _INITIALIZED_DBS:
            try:
                if target.exists() and target.stat().st_size > 0:
                    needs_init = False
                else:
                    _INITIALIZED_DBS.discard(resolved_key)
            except OSError:
                _INITIALIZED_DBS.discard(resolved_key)

    conn = sqlite3.connect(str(target), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if needs_init:
            for attempt in range(5):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    for stmt in _SCHEMA_SQL:
                        conn.execute(stmt)
                    break
                except sqlite3.OperationalError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            with _INIT_CACHE_LOCK:
                _INITIALIZED_DBS.add(resolved_key)
    except Exception:
        conn.close()
        raise
    return conn


def is_pid_alive(pid: int) -> bool:
    """Check whether a local OS process PID is alive using stdlib only."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False

    if os.name == "nt" or sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            return err == _ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return int(exit_code.value) == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _format_lock_row(row: sqlite3.Row, now_ts: float | None = None) -> dict[str, Any]:
    d = dict(row)
    now = time.time() if now_ts is None else now_ts
    d["lease_active"] = bool(
        d.get("state") == "preparing"
        and float(d.get("lease_until") or 0.0) > now
        and is_pid_alive(int(d.get("pid") or 0))
    )
    return d


def _format_lineage_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["generation"] = int(d["generation"])
    d["orchestrator_enabled"] = bool(d["orchestrator_enabled"])
    return d


def inspect_lock(cid: str, db_path: pathlib.Path | None = None) -> dict[str, Any] | None:
    """Read current handoff_locks row for cid, annotated with live lease_active status."""
    with contextlib.closing(connect_db(db_path)) as conn:
        row = conn.execute("SELECT * FROM handoff_locks WHERE cid = ?", (cid,)).fetchone()
        if row is None:
            return None
        return _format_lock_row(row)


def acquire_preparing_lease(
    cid: str,
    initiator: str,
    request_id: str,
    doc_path: str | None = None,
    ttl_sec: float = 60.0,
    db_path: pathlib.Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically claim a preparing lease via BEGIN IMMEDIATE CAS.

    Returns (True, lock_row) on successful claim, or (False, existing_lock_row) if already
    created, committed, or held by a live preparing lease.
    """
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = time.time()
            existing = conn.execute("SELECT * FROM handoff_locks WHERE cid = ?", (cid,)).fetchone()
            if existing is not None:
                info = _format_lock_row(existing, now_ts=now)
                st = info["state"]
                if st in ("created", "committed"):
                    conn.execute("ROLLBACK")
                    return False, info
                if st == "preparing" and info["lease_active"]:
                    conn.execute("ROLLBACK")
                    return False, info

            pid = os.getpid()
            lease_until = now + float(ttl_sec)
            conn.execute(
                """
                INSERT INTO handoff_locks (
                    cid, state, initiator, request_id, pid, lease_until,
                    doc_path, new_cid, committed_step_index, updated_at
                ) VALUES (?, 'preparing', ?, ?, ?, ?, ?, NULL, NULL, ?)
                ON CONFLICT(cid) DO UPDATE SET
                    state = 'preparing',
                    initiator = excluded.initiator,
                    request_id = excluded.request_id,
                    pid = excluded.pid,
                    lease_until = excluded.lease_until,
                    doc_path = excluded.doc_path,
                    new_cid = NULL,
                    committed_step_index = NULL,
                    updated_at = excluded.updated_at
                """,
                (cid, initiator, request_id, pid, lease_until, doc_path, now),
            )
            claimed = conn.execute("SELECT * FROM handoff_locks WHERE cid = ?", (cid,)).fetchone()
            conn.execute("COMMIT")
            assert claimed is not None
            return True, _format_lock_row(claimed, now_ts=now)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def mark_lock_created(
    cid: str,
    request_id: str,
    new_cid: str,
    db_path: pathlib.Path | None = None,
) -> None:
    """Record new_cid immediately after CreateConversation under strict preparing-lease CAS.

    Raises LeaseLostError if the preparing lease was lost, expired/reclaimed, aborted, or committed.
    """
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                UPDATE handoff_locks
                   SET state = 'created',
                       new_cid = ?,
                       updated_at = ?
                 WHERE cid = ?
                   AND request_id = ?
                   AND state = 'preparing'
                """,
                (new_cid, time.time(), cid, request_id),
            )
            if cur.rowcount != 1:
                existing = conn.execute(
                    "SELECT state, request_id, new_cid FROM handoff_locks WHERE cid = ?",
                    (cid,),
                ).fetchone()
                conn.execute("ROLLBACK")
                detail = dict(existing) if existing is not None else None
                raise LeaseLostError(
                    f"lease_lost_before_created: cid={cid}, request_id={request_id}, existing={detail}"
                )
            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def mark_lock_aborted(
    cid: str,
    request_id: str,
    db_path: pathlib.Path | None = None,
) -> None:
    """Abort an owned preparing lease (only when state == 'preparing' and request_id matches)."""
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE handoff_locks
                   SET state = 'aborted',
                       updated_at = ?
                 WHERE cid = ?
                   AND request_id = ?
                   AND state = 'preparing'
                """,
                (time.time(), cid, request_id),
            )
            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def mark_lock_revisited(
    cid: str,
    db_path: pathlib.Path | None = None,
) -> bool:
    """Mark a committed lock as 'revisited' when the user manually returns to an old session."""
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                UPDATE handoff_locks
                   SET state = 'revisited',
                       updated_at = ?
                 WHERE cid = ?
                   AND state = 'committed'
                """,
                (time.time(), cid),
            )
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def write_handed_off_lock_file(
    old_cid: str,
    new_cid: str,
    *,
    brain_root: pathlib.Path | None,
    request_id: str,
    root_lineage_id: str,
    generation: int,
    new_title: str | None = None,
    handoff_doc_path: str | None = None,
    handoff_initiator: str = "outer",
    committed_step_index: int = -1,
    committed_at: str | None = None,
    orchestrator_plan_mode_note: str | None = None,
) -> str | None:
    """Atomically write <brain_root>/<old_cid>/scratch/handed_off.lock if old_cid dir exists."""
    if brain_root is None:
        return None
    old_dir = pathlib.Path(brain_root) / old_cid
    if not (old_dir.exists() and old_dir.is_dir()):
        return None
    lock_target = old_dir / "scratch" / "handed_off.lock"
    lock_payload = {
        "old_cid": old_cid,
        "new_cid": new_cid,
        "request_id": request_id,
        "root_lineage_id": root_lineage_id,
        "generation": int(generation),
        "title": new_title,
        "handoff_doc_path": handoff_doc_path,
        "handoff_initiator": handoff_initiator,
        "committed_step_index": int(committed_step_index),
        "committed_at": committed_at or _now_iso(),
        "orchestrator_plan_mode_note": orchestrator_plan_mode_note,
    }
    _atomic_write_text(
        lock_target,
        json.dumps(lock_payload, ensure_ascii=False, indent=2) + "\n",
    )
    return str(lock_target)


def commit_handoff(
    old_cid: str,
    new_cid: str,
    request_id: str,
    *,
    root_lineage_id: str | None = None,
    generation: int,
    project_id: str,
    role: str = "workspace",
    model_requested: str,
    orchestrator_enabled: bool,
    root_anchor_text: str | None = None,
    voice_clause: str | None = None,
    handoff_doc_path: str | None = None,
    handoff_initiator: str | None = None,
    committed_step_index: int = -1,
    brain_root: pathlib.Path | None = None,
    new_title: str | None = None,
    orchestrator_plan_mode_note: str | None = None,
    db_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Commit handoff lineage transition + committed lock under strict CAS ownership guard.

    If a handoff_locks row exists for old_cid, commits ONLY when request_id matches and
    state IN ('preparing', 'created') (and when state == 'created', new_cid must match).
    Raises LeaseLostError without modifying lineage or writing handed_off.lock otherwise.
    Parent old_cid stores the outgoing handoff_doc_path; new_cid starts with handoff_doc_path=NULL.
    """
    now_str = _now_iso()
    now_ts = time.time()
    gen_int = int(generation)
    orch_int = 1 if orchestrator_enabled else 0
    step_int = int(committed_step_index)

    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            lock_row = conn.execute(
                "SELECT * FROM handoff_locks WHERE cid = ?", (old_cid,)
            ).fetchone()
            if lock_row is not None:
                lock_state = str(lock_row["state"])
                owner_req = str(lock_row["request_id"])
                existing_new_cid = lock_row["new_cid"]
                if owner_req != request_id or lock_state not in ("preparing", "created"):
                    conn.execute("ROLLBACK")
                    raise LeaseLostError(
                        f"commit_rejected_lock_conflict: cid={old_cid}, state={lock_state}, "
                        f"owner_request_id={owner_req}, caller_request_id={request_id}, "
                        f"existing_new_cid={existing_new_cid}"
                    )
                if lock_state == "created" and str(existing_new_cid or "") != str(new_cid):
                    conn.execute("ROLLBACK")
                    raise LeaseLostError(
                        f"commit_rejected_new_cid_mismatch: cid={old_cid}, "
                        f"created_new_cid={existing_new_cid}, caller_new_cid={new_cid}"
                    )
                eff_initiator = (
                    handoff_initiator
                    if handoff_initiator is not None and str(handoff_initiator).strip()
                    else str(lock_row["initiator"] or "outer")
                )
            else:
                eff_initiator = (
                    handoff_initiator
                    if handoff_initiator is not None and str(handoff_initiator).strip()
                    else "outer"
                )

            old_row = conn.execute("SELECT * FROM lineage WHERE cid = ?", (old_cid,)).fetchone()
            if old_row is not None:
                eff_root_id = old_row["root_lineage_id"] or root_lineage_id or old_cid
                eff_root_anchor = (
                    old_row["root_anchor_text"]
                    if old_row["root_anchor_text"] not in (None, "")
                    else root_anchor_text
                )
                eff_voice_clause = (
                    voice_clause if voice_clause is not None else old_row["voice_clause"]
                )
                conn.execute(
                    """
                    UPDATE lineage
                       SET handed_off_at = ?,
                           handoff_doc_path = CASE WHEN ? IS NOT NULL THEN ? ELSE handoff_doc_path END,
                           handoff_initiator = CASE WHEN ? IS NOT NULL THEN ? ELSE handoff_initiator END,
                           root_anchor_text = CASE
                               WHEN root_anchor_text IS NULL OR root_anchor_text = '' THEN ?
                               ELSE root_anchor_text
                           END,
                           voice_clause = COALESCE(?, voice_clause)
                     WHERE cid = ?
                    """,
                    (
                        now_str,
                        handoff_doc_path,
                        handoff_doc_path,
                        eff_initiator,
                        eff_initiator,
                        eff_root_anchor,
                        eff_voice_clause,
                        old_cid,
                    ),
                )
            else:
                eff_root_id = root_lineage_id or old_cid
                eff_root_anchor = root_anchor_text
                eff_voice_clause = voice_clause
                old_gen = max(1, gen_int - 1)
                conn.execute(
                    """
                    INSERT INTO lineage (
                        cid, root_lineage_id, parent_cid, generation, project_id, role,
                        model_requested, orchestrator_enabled, root_anchor_text, voice_clause,
                        handoff_doc_path, handoff_initiator, created_at, handed_off_at
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        old_cid,
                        eff_root_id,
                        old_gen,
                        project_id,
                        role,
                        model_requested,
                        orch_int,
                        eff_root_anchor,
                        eff_voice_clause,
                        handoff_doc_path,
                        eff_initiator,
                        now_str,
                        now_str,
                    ),
                )

            # New child generation has not handed off yet: keep its handoff_doc_path/initiator NULL
            conn.execute(
                """
                INSERT INTO lineage (
                    cid, root_lineage_id, parent_cid, generation, project_id, role,
                    model_requested, orchestrator_enabled, root_anchor_text, voice_clause,
                    handoff_doc_path, handoff_initiator, created_at, handed_off_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL)
                ON CONFLICT(cid) DO UPDATE SET
                    root_lineage_id = excluded.root_lineage_id,
                    parent_cid = COALESCE(lineage.parent_cid, excluded.parent_cid),
                    generation = MAX(lineage.generation, excluded.generation),
                    project_id = excluded.project_id,
                    role = excluded.role,
                    model_requested = excluded.model_requested,
                    orchestrator_enabled = excluded.orchestrator_enabled,
                    root_anchor_text = COALESCE(lineage.root_anchor_text, excluded.root_anchor_text),
                    voice_clause = COALESCE(excluded.voice_clause, lineage.voice_clause)
                """,
                (
                    new_cid,
                    eff_root_id,
                    old_cid,
                    gen_int,
                    project_id,
                    role,
                    model_requested,
                    orch_int,
                    eff_root_anchor,
                    eff_voice_clause,
                    now_str,
                ),
            )

            if lock_row is not None:
                cur_lock = conn.execute(
                    """
                    UPDATE handoff_locks
                       SET state = 'committed',
                           initiator = ?,
                           pid = ?,
                           lease_until = ?,
                           doc_path = COALESCE(?, doc_path),
                           new_cid = ?,
                           committed_step_index = ?,
                           updated_at = ?
                     WHERE cid = ?
                       AND request_id = ?
                       AND state IN ('preparing', 'created')
                    """,
                    (
                        eff_initiator,
                        os.getpid(),
                        now_ts,
                        handoff_doc_path,
                        new_cid,
                        step_int,
                        now_ts,
                        old_cid,
                        request_id,
                    ),
                )
                if cur_lock.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise LeaseLostError(
                        f"commit_lock_update_failed: cid={old_cid}, request_id={request_id}"
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO handoff_locks (
                        cid, state, initiator, request_id, pid, lease_until,
                        doc_path, new_cid, committed_step_index, updated_at
                    ) VALUES (?, 'committed', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        old_cid,
                        eff_initiator,
                        request_id,
                        os.getpid(),
                        now_ts,
                        handoff_doc_path,
                        new_cid,
                        step_int,
                        now_ts,
                    ),
                )

            conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    lock_file_path = write_handed_off_lock_file(
        old_cid,
        new_cid,
        brain_root=brain_root,
        request_id=request_id,
        root_lineage_id=eff_root_id,
        generation=gen_int,
        new_title=new_title,
        handoff_doc_path=handoff_doc_path,
        handoff_initiator=eff_initiator,
        committed_step_index=step_int,
        committed_at=now_str,
        orchestrator_plan_mode_note=orchestrator_plan_mode_note,
    )

    return {
        "old_cid": old_cid,
        "new_cid": new_cid,
        "request_id": request_id,
        "root_lineage_id": eff_root_id,
        "generation": gen_int,
        "project_id": project_id,
        "role": role,
        "model_requested": model_requested,
        "orchestrator_enabled": bool(orchestrator_enabled),
        "root_anchor_text": eff_root_anchor,
        "voice_clause": eff_voice_clause,
        "handoff_doc_path": handoff_doc_path,
        "handoff_initiator": eff_initiator,
        "committed_step_index": step_int,
        "new_title": new_title,
        "orchestrator_plan_mode_note": orchestrator_plan_mode_note,
        "handed_off_lock_path": lock_file_path,
        "committed_at": now_str,
    }


def upsert_session_lineage(
    cid: str,
    *,
    project_id: str,
    role: str = "workspace",
    model_requested: str,
    orchestrator_enabled: bool,
    root_anchor_text: str | None = None,
    voice_clause: str | None = None,
    generation: int = 1,
    root_lineage_id: str | None = None,
    parent_cid: str | None = None,
    handoff_doc_path: str | None = None,
    handoff_initiator: str | None = None,
    handed_off_at: str | None = None,
    db_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Insert or update a session row in lineage, preserving Gen-0 root fields and high generations."""
    now_str = _now_iso()
    gen_int = int(generation)
    orch_int = 1 if orchestrator_enabled else 0

    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute("SELECT * FROM lineage WHERE cid = ?", (cid,)).fetchone()
            parent_row = (
                conn.execute("SELECT * FROM lineage WHERE cid = ?", (parent_cid,)).fetchone()
                if parent_cid
                else None
            )

            eff_root_id = (
                (existing["root_lineage_id"] if existing and existing["root_lineage_id"] else None)
                or root_lineage_id
                or (parent_row["root_lineage_id"] if parent_row else None)
                or cid
            )
            eff_root_anchor = (
                (
                    existing["root_anchor_text"]
                    if existing and existing["root_anchor_text"] not in (None, "")
                    else None
                )
                or root_anchor_text
                or (parent_row["root_anchor_text"] if parent_row else None)
            )
            eff_voice_clause = (
                voice_clause
                if voice_clause is not None
                else (
                    existing["voice_clause"]
                    if existing and existing["voice_clause"] is not None
                    else (parent_row["voice_clause"] if parent_row else None)
                )
            )
            eff_parent = (
                existing["parent_cid"]
                if existing and existing["parent_cid"]
                else parent_cid
            )

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO lineage (
                        cid, root_lineage_id, parent_cid, generation, project_id, role,
                        model_requested, orchestrator_enabled, root_anchor_text, voice_clause,
                        handoff_doc_path, handoff_initiator, created_at, handed_off_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        eff_root_id,
                        eff_parent,
                        gen_int,
                        project_id,
                        role,
                        model_requested,
                        orch_int,
                        eff_root_anchor,
                        eff_voice_clause,
                        handoff_doc_path,
                        handoff_initiator,
                        now_str,
                        handed_off_at,
                    ),
                )
            else:
                eff_gen = max(int(existing["generation"]), gen_int)
                eff_doc = (
                    handoff_doc_path
                    if handoff_doc_path is not None
                    else existing["handoff_doc_path"]
                )
                eff_init = (
                    handoff_initiator
                    if handoff_initiator is not None
                    else existing["handoff_initiator"]
                )
                eff_handed = (
                    handed_off_at if handed_off_at is not None else existing["handed_off_at"]
                )
                conn.execute(
                    """
                    UPDATE lineage
                       SET root_lineage_id = ?,
                           parent_cid = ?,
                           generation = ?,
                           project_id = ?,
                           role = ?,
                           model_requested = ?,
                           orchestrator_enabled = ?,
                           root_anchor_text = ?,
                           voice_clause = ?,
                           handoff_doc_path = ?,
                           handoff_initiator = ?,
                           handed_off_at = ?
                     WHERE cid = ?
                    """,
                    (
                        eff_root_id,
                        eff_parent,
                        eff_gen,
                        project_id,
                        role,
                        model_requested,
                        orch_int,
                        eff_root_anchor,
                        eff_voice_clause,
                        eff_doc,
                        eff_init,
                        eff_handed,
                        cid,
                    ),
                )

            saved = conn.execute("SELECT * FROM lineage WHERE cid = ?", (cid,)).fetchone()
            conn.execute("COMMIT")
            assert saved is not None
            return _format_lineage_row(saved)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def update_voice_clause(
    cid: str,
    voice_clause: str | None,
    db_path: pathlib.Path | None = None,
) -> bool:
    """Update voice_clause on an existing lineage row (used when toggling daytime/silent mode)."""
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE lineage SET voice_clause = ? WHERE cid = ?",
                (voice_clause, cid),
            )
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def mark_monitor_handed_off(
    cid: str,
    db_path: pathlib.Path | None = None,
) -> bool:
    """Mark a retiring monitor lineage row as handed off (sets handed_off_at=now_iso())."""
    now_str = _now_iso()
    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE lineage SET handed_off_at = ? WHERE cid = ?",
                (now_str, cid),
            )
            conn.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


def get_effective_voice_clause(
    cid: str,
    db_path: pathlib.Path | None = None,
    include_monitor_fallback: bool = True,
) -> str | None:
    """Resolve effective voice_clause for cid:

    1. cid's own non-empty voice_clause, then walk parent_cid upward within the same lineage;
    2. If include_monitor_fallback=True, fall back ONLY to active (handed_off_at IS NULL)
       handoff_monitor rows ordered by created_at DESC, rowid DESC, generation DESC.
    """
    with contextlib.closing(connect_db(db_path)) as conn:
        cur_cid: str | None = cid
        visited: set[str] = set()
        hops = 0
        while cur_cid and cur_cid not in visited and hops < _MAX_ANCESTOR_HOPS:
            visited.add(cur_cid)
            row = conn.execute(
                "SELECT parent_cid, voice_clause FROM lineage WHERE cid = ?",
                (cur_cid,),
            ).fetchone()
            if row is None:
                break
            vc = row["voice_clause"]
            if vc is not None and str(vc).strip():
                return str(vc)
            cur_cid = row["parent_cid"]
            hops += 1

        if not include_monitor_fallback:
            return None

        mon = conn.execute(
            """
            SELECT voice_clause
              FROM lineage
             WHERE role = 'handoff_monitor'
               AND handed_off_at IS NULL
               AND voice_clause IS NOT NULL
               AND TRIM(voice_clause) != ''
             ORDER BY created_at DESC,
                      rowid DESC,
                      generation DESC
             LIMIT 1
            """
        ).fetchone()
        if mon is not None:
            vc = mon["voice_clause"]
            if vc is not None and str(vc).strip():
                return str(vc)
        return None


def get_session_lineage(cid: str, db_path: pathlib.Path | None = None) -> dict[str, Any] | None:
    """Fetch a single session's lineage row by cid."""
    with contextlib.closing(connect_db(db_path)) as conn:
        row = conn.execute("SELECT * FROM lineage WHERE cid = ?", (cid,)).fetchone()
        if row is None:
            return None
        return _format_lineage_row(row)


def get_lineage_ancestors(
    cid: str,
    db_path: pathlib.Path | None = None,
    brain_root: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return oldest-to-newest lineage chain ending at cid, annotated with transcript_full paths."""
    eff_brain = pathlib.Path(brain_root) if brain_root is not None else _get_brain_root()
    chain_rows: list[dict[str, Any]] = []
    visited: set[str] = set()

    with contextlib.closing(connect_db(db_path)) as conn:
        cur_cid: str | None = cid
        hops = 0
        while cur_cid and cur_cid not in visited and hops < _MAX_ANCESTOR_HOPS:
            visited.add(cur_cid)
            row = conn.execute("SELECT * FROM lineage WHERE cid = ?", (cur_cid,)).fetchone()
            if row is None:
                break
            d = _format_lineage_row(row)
            transcript_full = str(
                eff_brain / d["cid"] / ".system_generated" / "logs" / "transcript_full.jsonl"
            )
            chain_rows.append(
                {
                    "gen": d["generation"],
                    "generation": d["generation"],
                    "cid": d["cid"],
                    "parent_cid": d["parent_cid"],
                    "root_lineage_id": d["root_lineage_id"],
                    "doc": d["handoff_doc_path"],
                    "handoff_doc_path": d["handoff_doc_path"],
                    "transcript_full": transcript_full,
                    "transcript_full_path": transcript_full,
                    "model_requested": d["model_requested"],
                    "orchestrator_enabled": d["orchestrator_enabled"],
                    "created_at": d["created_at"],
                    "handed_off_at": d["handed_off_at"],
                }
            )
            cur_cid = d.get("parent_cid")
            hops += 1

    chain_rows.reverse()
    return chain_rows


def resolve_leaf_descendant(
    start_cid: str,
    db_path: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Transitively trace start_cid to the latest leaf descendant (cycle-guarded, max 50 hops).

    Returns None when start_cid has no descendant.
    """
    visited: set[str] = {start_cid}
    chain: list[str] = [start_cid]
    cur_cid = start_cid
    last_row: dict[str, Any] | None = None
    hops = 0

    with contextlib.closing(connect_db(db_path)) as conn:
        while hops < _MAX_DESCENDANT_HOPS:
            child = conn.execute(
                """
                SELECT * FROM lineage
                 WHERE parent_cid = ?
                 ORDER BY generation DESC, created_at DESC
                 LIMIT 1
                """,
                (cur_cid,),
            ).fetchone()

            next_dict: dict[str, Any] | None = None
            if child is not None:
                next_dict = _format_lineage_row(child)
            else:
                lock = conn.execute(
                    """
                    SELECT * FROM handoff_locks
                     WHERE cid = ?
                       AND state = 'committed'
                       AND new_cid IS NOT NULL
                       AND new_cid != ''
                    """,
                    (cur_cid,),
                ).fetchone()
                if lock is not None:
                    nxt_cid = str(lock["new_cid"])
                    nxt_row = conn.execute(
                        "SELECT * FROM lineage WHERE cid = ?", (nxt_cid,)
                    ).fetchone()
                    if nxt_row is not None:
                        next_dict = _format_lineage_row(nxt_row)
                    else:
                        parent_info = conn.execute(
                            "SELECT * FROM lineage WHERE cid = ?", (cur_cid,)
                        ).fetchone()
                        base_gen = int(parent_info["generation"]) if parent_info else 1
                        next_dict = {
                            "cid": nxt_cid,
                            "root_lineage_id": (
                                parent_info["root_lineage_id"] if parent_info else start_cid
                            ),
                            "parent_cid": cur_cid,
                            "generation": base_gen + 1,
                            "project_id": parent_info["project_id"] if parent_info else "",
                            "role": parent_info["role"] if parent_info else "workspace",
                            "model_requested": (
                                parent_info["model_requested"] if parent_info else ""
                            ),
                            "orchestrator_enabled": (
                                bool(parent_info["orchestrator_enabled"]) if parent_info else False
                            ),
                            "root_anchor_text": (
                                parent_info["root_anchor_text"] if parent_info else None
                            ),
                            "voice_clause": parent_info["voice_clause"] if parent_info else None,
                            "handoff_doc_path": None,
                            "handoff_initiator": None,
                            "created_at": _now_iso(),
                            "handed_off_at": None,
                        }

            if next_dict is None:
                break

            next_cid = str(next_dict["cid"])
            if next_cid in visited:
                break

            visited.add(next_cid)
            chain.append(next_cid)
            cur_cid = next_cid
            last_row = next_dict
            hops += 1

    if last_row is None:
        return None

    result = dict(last_row)
    result["chain"] = chain
    result["hops"] = hops
    return result


# =============================================================================
# Phase 3 (V2.2): Externalized Machine-Readable Task Ledger & Serialized Mirror
# =============================================================================


def _acquire_mirror_file_lock(fd: int, lock_timeout: float) -> None:
    deadline = time.monotonic() + max(0.1, float(lock_timeout))
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out acquiring Windows task ledger mirror lock")
                time.sleep(0.02)
        if os.fstat(fd).st_size == 0:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"0")
        return

    import fcntl

    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except (BlockingIOError, OSError):
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out acquiring POSIX task ledger mirror lock")
            time.sleep(0.02)


def _release_mirror_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def validate_root_lineage_id(root_lineage_id: str) -> str:
    """Validate root_lineage_id for safe filesystem path usage (no traversal/slashes/control chars)."""
    if not isinstance(root_lineage_id, str):
        raise ValueError(f"invalid_root_lineage_id:{root_lineage_id!r}")
    rid = root_lineage_id.strip()
    if (
        not rid
        or rid != root_lineage_id
        or rid in (".", "..")
        or ".." in rid
        or not _ROOT_LINEAGE_ID_RE.fullmatch(rid)
    ):
        raise ValueError(f"invalid_root_lineage_id:{root_lineage_id!r}")
    return rid


def resolve_root_lineage_id(cid: str, db_path: pathlib.Path | None = None) -> str:
    """Resolve canonical root_lineage_id for cid (including Gen-1->Gen-2 pre-commit race handling)."""
    if not isinstance(cid, str) or not cid.strip():
        return ""
    clean_cid = cid.strip()
    target = pathlib.Path(db_path) if db_path is not None else get_default_db_path()
    if not target.is_file():
        return clean_cid

    with contextlib.closing(connect_db(db_path)) as conn:
        row = conn.execute(
            "SELECT root_lineage_id FROM lineage WHERE cid = ?",
            (clean_cid,),
        ).fetchone()
        if row is not None:
            r_id = row["root_lineage_id"]
            if r_id is not None and str(r_id).strip():
                return str(r_id).strip()

        # Pre-commit fallback: CreateConversation + mark_lock_created before commit_handoff
        lock_row = conn.execute(
            "SELECT cid FROM handoff_locks WHERE new_cid = ? ORDER BY updated_at DESC LIMIT 1",
            (clean_cid,),
        ).fetchone()
        if lock_row is not None and lock_row["cid"] and str(lock_row["cid"]).strip():
            parent_cid = str(lock_row["cid"]).strip()
            cur_cid: str | None = parent_cid
            visited: set[str] = {clean_cid}
            hops = 0
            last_seen = parent_cid
            while cur_cid and cur_cid not in visited and hops < _MAX_ANCESTOR_HOPS:
                visited.add(cur_cid)
                last_seen = cur_cid
                prow = conn.execute(
                    "SELECT root_lineage_id, parent_cid FROM lineage WHERE cid = ?",
                    (cur_cid,),
                ).fetchone()
                if prow is None:
                    up_lock = conn.execute(
                        "SELECT cid FROM handoff_locks WHERE new_cid = ? ORDER BY updated_at DESC LIMIT 1",
                        (cur_cid,),
                    ).fetchone()
                    if (
                        up_lock is not None
                        and up_lock["cid"]
                        and str(up_lock["cid"]).strip() not in visited
                    ):
                        cur_cid = str(up_lock["cid"]).strip()
                        hops += 1
                        continue
                    return last_seen
                pr_id = prow["root_lineage_id"]
                if pr_id is not None and str(pr_id).strip():
                    return str(pr_id).strip()
                cur_cid = prow["parent_cid"]
                hops += 1
            return last_seen

        return clean_cid


def get_task_ledger_mirror_path(
    root_lineage_id: str,
    handoffs_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    """Return <handoffs_dir>/<root_lineage_id>/task_ledger.json without creating directories."""
    rid = validate_root_lineage_id(root_lineage_id)
    base = pathlib.Path(handoffs_dir) if handoffs_dir is not None else get_default_handoffs_dir()
    return base / rid / "task_ledger.json"


def _default_stall_state(revision: int | None = None) -> dict[str, Any]:
    return {
        "inner_stop_continues": 0,
        "inner_last_rev": revision,
        "inner_last_cid": None,
        "outer_stall_nudges": 0,
        "outer_last_nudge_at": None,
        "outer_last_nudge_step": None,
        "outer_last_nudge_rev": None,
        "force_completed": False,
    }


def _safe_json_loads(raw: Any, fallback: Any) -> Any:
    if isinstance(raw, type(fallback)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return fallback
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, type(fallback)):
            return parsed
    except Exception:
        pass
    return fallback


def _auto_select_current_item_id(items: list[dict[str, Any]]) -> str | None:
    for wanted in ("in_progress", "pending"):
        for it in items:
            if it.get("status") == wanted and it.get("id"):
                return str(it["id"])
    return None


def compute_ledger_summary(ledger: dict[str, Any] | None) -> dict[str, Any]:
    """Compute item counts, actionable/unfinished status, and active item for a task ledger."""
    if not isinstance(ledger, dict):
        return {
            "total": 0,
            "done": 0,
            "in_progress": 0,
            "pending": 0,
            "blocked": 0,
            "skipped": 0,
            "unfinished_count": 0,
            "actionable_count": 0,
            "unfinished_ids": [],
            "has_unfinished": False,
            "is_autonomous_active": False,
            "active_item": None,
        }

    raw_items = ledger.get("items")
    items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
    counts = {st: 0 for st in VALID_ITEM_STATUSES}
    unfinished_ids: list[str] = []
    for it in items:
        st = str(it.get("status") or "pending").strip().lower()
        if st in counts:
            counts[st] += 1
        else:
            counts["pending"] += 1
            st = "pending"
        if st not in ("done", "skipped"):
            iid = it.get("id")
            if iid is not None:
                unfinished_ids.append(str(iid))

    unfinished_count = counts["pending"] + counts["in_progress"] + counts["blocked"]
    actionable_count = counts["pending"] + counts["in_progress"]
    mode = str(ledger.get("execution_mode") or "").strip().lower()

    active_obj: dict[str, Any] | None = None
    cur_id = ledger.get("current_item_id")
    if cur_id:
        for it in items:
            if str(it.get("id") or "") == str(cur_id) and str(it.get("status") or "") not in (
                "done",
                "skipped",
            ):
                active_obj = it
                break
    if active_obj is None:
        for wanted in ("in_progress", "pending", "blocked"):
            for it in items:
                if str(it.get("status") or "") == wanted:
                    active_obj = it
                    break
            if active_obj is not None:
                break

    active_item = (
        {
            "id": str(active_obj.get("id") or ""),
            "title": str(active_obj.get("title") or ""),
            "status": str(active_obj.get("status") or "pending"),
        }
        if active_obj is not None
        else None
    )

    return {
        "total": len(items),
        "done": counts["done"],
        "in_progress": counts["in_progress"],
        "pending": counts["pending"],
        "blocked": counts["blocked"],
        "skipped": counts["skipped"],
        "unfinished_count": unfinished_count,
        "actionable_count": actionable_count,
        "unfinished_ids": unfinished_ids,
        "has_unfinished": unfinished_count > 0,
        "is_autonomous_active": bool(mode == "autonomous" and actionable_count > 0),
        "active_item": active_item,
    }


def _normalize_item(raw: dict[str, Any], *, now_str: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("invalid_item:expected_object")
    item_id = str(raw.get("id") or "").strip()
    if not item_id:
        raise ValueError("empty_item_id")
    title = str(raw.get("title") or "").strip()
    if not title:
        raise ValueError(f"empty_item_title:{item_id}")
    status = str(raw.get("status") or "pending").strip().lower()
    if status not in VALID_ITEM_STATUSES:
        raise ValueError(f"invalid_item_status:{status}")
    dod_val = raw.get("dod")
    dod = str(dod_val).strip() if dod_val is not None and str(dod_val).strip() else None
    ev_val = raw.get("evidence")
    evidence = str(ev_val).strip() if ev_val is not None and str(ev_val).strip() else None
    upd_val = raw.get("updated_at")
    updated_at = str(upd_val).strip() if upd_val is not None and str(upd_val).strip() else now_str
    return {
        "id": item_id,
        "title": title,
        "status": status,
        "dod": dod,
        "evidence": evidence,
        "updated_at": updated_at,
    }


def _normalize_check(raw: dict[str, Any], *, now_str: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("invalid_check:expected_object")
    check_id = str(raw.get("id") or "").strip()
    if not check_id:
        raise ValueError("empty_check_id")
    action = str(raw.get("action") or "").strip()
    if not action:
        raise ValueError(f"empty_check_action:{check_id}")
    status = str(raw.get("status") or "pending").strip().lower()
    if status not in VALID_CHECK_STATUSES:
        raise ValueError(f"invalid_check_status:{status}")
    cmd_val = raw.get("check_cmd")
    check_cmd = str(cmd_val).strip() if cmd_val is not None and str(cmd_val).strip() else None
    exp_val = raw.get("expected")
    expected = str(exp_val).strip() if exp_val is not None and str(exp_val).strip() else None
    ver_val = raw.get("verified_at")
    if ver_val is not None and str(ver_val).strip():
        verified_at: str | None = str(ver_val).strip()
    elif status == "verified_done":
        verified_at = now_str
    else:
        verified_at = None
    return {
        "id": check_id,
        "action": action,
        "check_cmd": check_cmd,
        "expected": expected,
        "status": status,
        "verified_at": verified_at,
    }


def _normalize_criteria(raw: list[Any] | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for elem in raw:
        s = str(elem).strip()
        if s:
            out.append(s)
    return out


def _canonical_substantive_snapshot(
    *,
    goal: str,
    execution_mode: str,
    current_item_id: str | None,
    items: list[dict[str, Any]],
    acceptance_criteria: list[str],
    idempotency_checks: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build canonical substantive state ignoring per-item updated_at and check verified_at."""
    return {
        "goal": goal,
        "execution_mode": execution_mode,
        "current_item_id": current_item_id,
        "items": [
            {
                "id": it.get("id"),
                "title": it.get("title"),
                "status": it.get("status"),
                "dod": it.get("dod"),
                "evidence": it.get("evidence"),
            }
            for it in items
        ],
        "acceptance_criteria": list(acceptance_criteria),
        "idempotency_checks": [
            {
                "id": ck.get("id"),
                "action": ck.get("action"),
                "check_cmd": ck.get("check_cmd"),
                "expected": ck.get("expected"),
                "status": ck.get("status"),
            }
            for ck in idempotency_checks
        ],
    }


def _check_completion_gate(items: list[dict[str, Any]]) -> None:
    unfinished = [it for it in items if str(it.get("status") or "pending") not in ("done", "skipped")]
    if unfinished:
        unfinished_ids = [str(it.get("id") or "") for it in unfinished]
        raise CompletionGateError(
            f"completion_gate_blocked: {len(unfinished_ids)} unfinished item(s): {', '.join(unfinished_ids)}",
            unfinished_ids=unfinished_ids,
            unfinished_items=[dict(it) for it in unfinished],
        )


def _format_task_ledger_row(row: sqlite3.Row, *, mirror_path: pathlib.Path) -> dict[str, Any]:
    rev = int(row["revision"])
    items = _safe_json_loads(row["items_json"], [])
    criteria = _safe_json_loads(row["acceptance_criteria_json"], [])
    checks = _safe_json_loads(row["idempotency_checks_json"], [])
    breakpoint_obj = _safe_json_loads(row["breakpoint_json"], {})
    raw_stall = _safe_json_loads(row["stall_state_json"], {})
    stall_state = _default_stall_state(revision=rev)
    if isinstance(raw_stall, dict):
        stall_state.update(raw_stall)

    ledger: dict[str, Any] = {
        "root_lineage_id": str(row["root_lineage_id"]),
        "schema_version": str(row["schema_version"] or "1.0"),
        "goal": str(row["goal"]),
        "execution_mode": str(row["execution_mode"]),
        "revision": rev,
        "current_item_id": row["current_item_id"],
        "items": items,
        "acceptance_criteria": criteria,
        "idempotency_checks": checks,
        "breakpoint": breakpoint_obj,
        "stall_state": stall_state,
    }
    ledger["summary"] = compute_ledger_summary(ledger)
    ledger["mirror_path"] = str(mirror_path)
    ledger["created_at"] = str(row["created_at"])
    ledger["updated_at"] = str(row["updated_at"])
    ledger["updated_by_cid"] = row["updated_by_cid"]
    return ledger


def _sync_task_ledger_mirror(
    root_lineage_id: str,
    *,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
    lock_timeout: float = 5.0,
) -> str | None:
    """Serialize mirror writes via .task_ledger.json.lock, re-reading latest committed SQLite row."""
    mirror_path = get_task_ledger_mirror_path(root_lineage_id, handoffs_dir=handoffs_dir)
    fd: int | None = None
    locked = False
    try:
        mirror_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = mirror_path.parent / f".{mirror_path.name}.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        _acquire_mirror_file_lock(fd, lock_timeout)
        locked = True

        with contextlib.closing(connect_db(db_path)) as conn:
            row = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (root_lineage_id,),
            ).fetchone()
        if row is None:
            return None

        latest = _format_task_ledger_row(row, mirror_path=mirror_path)
        _atomic_write_text(
            mirror_path,
            json.dumps(latest, ensure_ascii=False, indent=2) + "\n",
        )
        return None
    except Exception as exc:
        return str(exc)
    finally:
        if locked and fd is not None:
            _release_mirror_file_lock(fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def get_task_ledger(
    root_lineage_id: str,
    *,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Read task ledger by root_lineage_id without auto-creating DB files or mirror directories."""
    rid = validate_root_lineage_id(root_lineage_id)
    mirror_path = get_task_ledger_mirror_path(rid, handoffs_dir=handoffs_dir)
    target = pathlib.Path(db_path) if db_path is not None else get_default_db_path()
    if not target.is_file():
        return None

    with contextlib.closing(connect_db(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
            (rid,),
        ).fetchone()
        if row is None:
            return None
        return _format_task_ledger_row(row, mirror_path=mirror_path)


def get_task_ledger_for_cid(
    cid: str,
    *,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Resolve cid -> root_lineage_id and fetch the associated task ledger (or None)."""
    root_id = resolve_root_lineage_id(cid, db_path=db_path)
    if not root_id:
        return None
    return get_task_ledger(root_id, db_path=db_path, handoffs_dir=handoffs_dir)


def init_task_ledger(
    root_lineage_id: str,
    *,
    goal: str,
    items: list[dict[str, Any]] | None = None,
    execution_mode: str = "autonomous",
    acceptance_criteria: list[str] | None = None,
    idempotency_checks: list[dict[str, Any]] | None = None,
    breakpoint: dict[str, Any] | None = None,
    updated_by_cid: str | None = None,
    overwrite: bool = False,
    force_complete: bool = False,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Create (or overwrite) a task ledger row in SQLite and sync task_ledger.json mirror."""
    rid = validate_root_lineage_id(root_lineage_id)
    clean_goal = str(goal or "").strip()
    if not clean_goal:
        raise ValueError("empty_goal")
    mode = str(execution_mode or "autonomous").strip().lower()
    if mode not in VALID_EXECUTION_MODES:
        raise ValueError(f"invalid_execution_mode:{mode}")

    now_str = _now_iso()
    norm_items: list[dict[str, Any]] = []
    seen_item_ids: set[str] = set()
    for raw_item in items or []:
        it = _normalize_item(raw_item, now_str=now_str)
        if it["id"] in seen_item_ids:
            raise ValueError(f"duplicate_item_id:{it['id']}")
        seen_item_ids.add(it["id"])
        norm_items.append(it)

    norm_checks: list[dict[str, Any]] = []
    seen_check_ids: set[str] = set()
    for raw_chk in idempotency_checks or []:
        ck = _normalize_check(raw_chk, now_str=now_str)
        if ck["id"] in seen_check_ids:
            raise ValueError(f"duplicate_check_id:{ck['id']}")
        seen_check_ids.add(ck["id"])
        norm_checks.append(ck)

    norm_criteria = _normalize_criteria(acceptance_criteria)
    norm_bp = dict(breakpoint) if isinstance(breakpoint, dict) else {}

    if mode == "completed" and not force_complete:
        _check_completion_gate(norm_items)

    cur_item_id = _auto_select_current_item_id(norm_items)
    mirror_path = get_task_ledger_mirror_path(rid, handoffs_dir=handoffs_dir)

    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT revision, created_at FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            if existing is not None:
                if not overwrite:
                    conn.execute("ROLLBACK")
                    raise ValueError(f"task_ledger_already_exists:{rid}")
                new_rev = int(existing["revision"]) + 1
                created_at = str(existing["created_at"] or now_str)
            else:
                new_rev = 1
                created_at = now_str

            stall_state = _default_stall_state(revision=new_rev)
            if mode == "completed" and force_complete:
                stall_state["force_completed"] = True

            conn.execute(
                """
                INSERT INTO task_ledgers (
                    root_lineage_id, schema_version, goal, execution_mode, revision,
                    current_item_id, items_json, acceptance_criteria_json,
                    idempotency_checks_json, breakpoint_json, stall_state_json,
                    created_at, updated_at, updated_by_cid
                ) VALUES (?, '1.0', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root_lineage_id) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    goal = excluded.goal,
                    execution_mode = excluded.execution_mode,
                    revision = excluded.revision,
                    current_item_id = excluded.current_item_id,
                    items_json = excluded.items_json,
                    acceptance_criteria_json = excluded.acceptance_criteria_json,
                    idempotency_checks_json = excluded.idempotency_checks_json,
                    breakpoint_json = excluded.breakpoint_json,
                    stall_state_json = excluded.stall_state_json,
                    updated_at = excluded.updated_at,
                    updated_by_cid = excluded.updated_by_cid
                """,
                (
                    rid,
                    clean_goal,
                    mode,
                    new_rev,
                    cur_item_id,
                    json.dumps(norm_items, ensure_ascii=False),
                    json.dumps(norm_criteria, ensure_ascii=False),
                    json.dumps(norm_checks, ensure_ascii=False),
                    json.dumps(norm_bp, ensure_ascii=False),
                    json.dumps(stall_state, ensure_ascii=False),
                    created_at,
                    now_str,
                    updated_by_cid,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            conn.execute("COMMIT")
            assert saved is not None
            result = _format_task_ledger_row(saved, mirror_path=mirror_path)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    mirror_warn = _sync_task_ledger_mirror(rid, db_path=db_path, handoffs_dir=handoffs_dir)
    if mirror_warn:
        result["mirror_warning"] = mirror_warn
    return result


def update_task_ledger(
    root_lineage_id: str,
    *,
    expected_revision: int | None = None,
    goal: str | None = None,
    execution_mode: str | None = None,
    force_complete: bool = False,
    add_items: list[dict[str, Any]] | None = None,
    item_updates: list[dict[str, Any]] | None = None,
    current_item_id: str | None = None,
    acceptance_criteria: list[str] | None = None,
    add_idempotency_checks: list[dict[str, Any]] | None = None,
    idempotency_updates: list[dict[str, Any]] | None = None,
    breakpoint: dict[str, Any] | None = None,
    stall_state_patch: dict[str, Any] | None = None,
    bump_revision: bool = True,
    updated_by_cid: str | None = None,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Atomically update a task ledger with optimistic CAS, canonical no-op guard, and completion gate."""
    rid = validate_root_lineage_id(root_lineage_id)
    new_mode_req: str | None = None
    if execution_mode is not None:
        new_mode_req = str(execution_mode).strip().lower()
        if new_mode_req not in VALID_EXECUTION_MODES:
            raise ValueError(f"invalid_execution_mode:{new_mode_req}")
    if goal is not None and not str(goal).strip():
        raise ValueError("empty_goal")

    now_str = _now_iso()
    mirror_path = get_task_ledger_mirror_path(rid, handoffs_dir=handoffs_dir)

    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ValueError(f"task_ledger_not_found:{rid}")

            cur_rev = int(row["revision"])
            if expected_revision is not None and cur_rev != int(expected_revision):
                conn.execute("ROLLBACK")
                raise RevisionConflictError(
                    f"revision_conflict: expected={int(expected_revision)}, actual={cur_rev}"
                )

            cur_goal = str(row["goal"])
            cur_mode = str(row["execution_mode"])
            cur_item_id = row["current_item_id"]
            cur_items = [
                dict(it) for it in _safe_json_loads(row["items_json"], []) if isinstance(it, dict)
            ]
            cur_criteria = list(_safe_json_loads(row["acceptance_criteria_json"], []))
            cur_checks = [
                dict(ck)
                for ck in _safe_json_loads(row["idempotency_checks_json"], [])
                if isinstance(ck, dict)
            ]
            cur_bp = dict(_safe_json_loads(row["breakpoint_json"], {}))
            raw_stall = _safe_json_loads(row["stall_state_json"], {})
            cur_stall = _default_stall_state(revision=cur_rev)
            if isinstance(raw_stall, dict):
                cur_stall.update(raw_stall)

            before_snap = _canonical_substantive_snapshot(
                goal=cur_goal,
                execution_mode=cur_mode,
                current_item_id=cur_item_id,
                items=cur_items,
                acceptance_criteria=cur_criteria,
                idempotency_checks=cur_checks,
            )

            new_goal = str(goal).strip() if goal is not None else cur_goal
            new_mode = new_mode_req if new_mode_req is not None else cur_mode
            new_items = [dict(it) for it in cur_items]
            item_index_by_id = {str(it.get("id") or ""): i for i, it in enumerate(new_items)}

            if add_items:
                for raw_add in add_items:
                    it = _normalize_item(raw_add, now_str=now_str)
                    if it["id"] in item_index_by_id:
                        raise ValueError(f"duplicate_item_id:{it['id']}")
                    item_index_by_id[it["id"]] = len(new_items)
                    new_items.append(it)

            if item_updates:
                for patch in item_updates:
                    if not isinstance(patch, dict):
                        raise ValueError("invalid_item_update:expected_object")
                    pid = str(patch.get("id") or "").strip()
                    if not pid:
                        raise ValueError("empty_item_id")
                    if pid not in item_index_by_id:
                        raise ValueError(f"unknown_item_id:{pid}")
                    target_it = new_items[item_index_by_id[pid]]
                    before_item = (
                        target_it.get("title"),
                        target_it.get("status"),
                        target_it.get("dod"),
                        target_it.get("evidence"),
                    )
                    if "title" in patch and patch["title"] is not None:
                        t_val = str(patch["title"]).strip()
                        if not t_val:
                            raise ValueError(f"empty_item_title:{pid}")
                        target_it["title"] = t_val
                    if "status" in patch and patch["status"] is not None:
                        st_val = str(patch["status"]).strip().lower()
                        if st_val not in VALID_ITEM_STATUSES:
                            raise ValueError(f"invalid_item_status:{st_val}")
                        target_it["status"] = st_val
                    if "dod" in patch:
                        dv = patch["dod"]
                        target_it["dod"] = (
                            str(dv).strip() if dv is not None and str(dv).strip() else None
                        )
                    if "evidence" in patch:
                        ev = patch["evidence"]
                        target_it["evidence"] = (
                            str(ev).strip() if ev is not None and str(ev).strip() else None
                        )
                    after_item = (
                        target_it.get("title"),
                        target_it.get("status"),
                        target_it.get("dod"),
                        target_it.get("evidence"),
                    )
                    if after_item != before_item:
                        target_it["updated_at"] = now_str

            if current_item_id is not None:
                req_cid = str(current_item_id).strip()
                if not req_cid:
                    new_cur_item_id: str | None = None
                else:
                    if req_cid not in item_index_by_id:
                        raise ValueError(f"unknown_item_id:{req_cid}")
                    new_cur_item_id = req_cid
            else:
                if cur_item_id is None or str(cur_item_id) not in item_index_by_id:
                    new_cur_item_id = _auto_select_current_item_id(new_items)
                else:
                    active_cur = new_items[item_index_by_id[str(cur_item_id)]]
                    if str(active_cur.get("status") or "") in ("done", "skipped"):
                        new_cur_item_id = _auto_select_current_item_id(new_items)
                    else:
                        new_cur_item_id = str(cur_item_id)

            new_criteria = (
                _normalize_criteria(acceptance_criteria)
                if acceptance_criteria is not None
                else cur_criteria
            )

            new_checks = [dict(ck) for ck in cur_checks]
            check_index_by_id = {str(ck.get("id") or ""): i for i, ck in enumerate(new_checks)}

            if add_idempotency_checks:
                for raw_ck in add_idempotency_checks:
                    ck = _normalize_check(raw_ck, now_str=now_str)
                    if ck["id"] in check_index_by_id:
                        raise ValueError(f"duplicate_check_id:{ck['id']}")
                    check_index_by_id[ck["id"]] = len(new_checks)
                    new_checks.append(ck)

            if idempotency_updates:
                for cpatch in idempotency_updates:
                    if not isinstance(cpatch, dict):
                        raise ValueError("invalid_check_update:expected_object")
                    ck_id = str(cpatch.get("id") or "").strip()
                    if not ck_id:
                        raise ValueError("empty_check_id")
                    if ck_id not in check_index_by_id:
                        raise ValueError(f"unknown_check_id:{ck_id}")
                    target_ck = new_checks[check_index_by_id[ck_id]]
                    old_status = target_ck.get("status")
                    if "action" in cpatch and cpatch["action"] is not None:
                        act_v = str(cpatch["action"]).strip()
                        if not act_v:
                            raise ValueError(f"empty_check_action:{ck_id}")
                        target_ck["action"] = act_v
                    if "check_cmd" in cpatch:
                        cv = cpatch["check_cmd"]
                        target_ck["check_cmd"] = (
                            str(cv).strip() if cv is not None and str(cv).strip() else None
                        )
                    if "expected" in cpatch:
                        exv = cpatch["expected"]
                        target_ck["expected"] = (
                            str(exv).strip() if exv is not None and str(exv).strip() else None
                        )
                    if "status" in cpatch and cpatch["status"] is not None:
                        cst = str(cpatch["status"]).strip().lower()
                        if cst not in VALID_CHECK_STATUSES:
                            raise ValueError(f"invalid_check_status:{cst}")
                        target_ck["status"] = cst
                        if cst == "verified_done" and old_status != "verified_done":
                            ver_explicit = cpatch.get("verified_at")
                            target_ck["verified_at"] = (
                                str(ver_explicit).strip()
                                if ver_explicit is not None and str(ver_explicit).strip()
                                else now_str
                            )
                        elif cst != "verified_done" and "verified_at" in cpatch:
                            ver_explicit = cpatch.get("verified_at")
                            target_ck["verified_at"] = (
                                str(ver_explicit).strip()
                                if ver_explicit is not None and str(ver_explicit).strip()
                                else None
                            )

            if (
                new_mode == "completed"
                and not force_complete
                and (new_mode_req == "completed" or not cur_stall.get("force_completed"))
            ):
                _check_completion_gate(new_items)

            after_snap = _canonical_substantive_snapshot(
                goal=new_goal,
                execution_mode=new_mode,
                current_item_id=new_cur_item_id,
                items=new_items,
                acceptance_criteria=new_criteria,
                idempotency_checks=new_checks,
            )
            substantive_changed = after_snap != before_snap
            did_bump = bool(bump_revision and substantive_changed)
            new_rev = cur_rev + 1 if did_bump else cur_rev

            new_bp = dict(breakpoint) if isinstance(breakpoint, dict) else cur_bp
            new_stall = dict(cur_stall)
            if did_bump:
                new_stall["inner_stop_continues"] = 0
                new_stall["outer_stall_nudges"] = 0
                new_stall["inner_last_rev"] = new_rev
            if new_mode == "completed" and force_complete:
                new_stall["force_completed"] = True
            if isinstance(stall_state_patch, dict) and stall_state_patch:
                new_stall.update(stall_state_patch)

            eff_updated_by = updated_by_cid if updated_by_cid is not None else row["updated_by_cid"]
            conn.execute(
                """
                UPDATE task_ledgers
                   SET goal = ?,
                       execution_mode = ?,
                       revision = ?,
                       current_item_id = ?,
                       items_json = ?,
                       acceptance_criteria_json = ?,
                       idempotency_checks_json = ?,
                       breakpoint_json = ?,
                       stall_state_json = ?,
                       updated_at = ?,
                       updated_by_cid = ?
                 WHERE root_lineage_id = ?
                """,
                (
                    new_goal,
                    new_mode,
                    new_rev,
                    new_cur_item_id,
                    json.dumps(new_items, ensure_ascii=False),
                    json.dumps(new_criteria, ensure_ascii=False),
                    json.dumps(new_checks, ensure_ascii=False),
                    json.dumps(new_bp, ensure_ascii=False),
                    json.dumps(new_stall, ensure_ascii=False),
                    now_str,
                    eff_updated_by,
                    rid,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            conn.execute("COMMIT")
            assert saved is not None
            result = _format_task_ledger_row(saved, mirror_path=mirror_path)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    mirror_warn = _sync_task_ledger_mirror(rid, db_path=db_path, handoffs_dir=handoffs_dir)
    if mirror_warn:
        result["mirror_warning"] = mirror_warn
    return result


def reset_task_ledger_stall(
    root_lineage_id: str,
    *,
    db_path: pathlib.Path | None = None,
    handoffs_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Reset inner/outer stall counters in SQLite without bumping revision, and sync mirror."""
    rid = validate_root_lineage_id(root_lineage_id)
    now_str = _now_iso()
    mirror_path = get_task_ledger_mirror_path(rid, handoffs_dir=handoffs_dir)

    with contextlib.closing(connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise ValueError(f"task_ledger_not_found:{rid}")

            cur_rev = int(row["revision"])
            raw_stall = _safe_json_loads(row["stall_state_json"], {})
            force_completed = bool(raw_stall.get("force_completed")) if isinstance(raw_stall, dict) else False
            new_stall = _default_stall_state(revision=cur_rev)
            new_stall["force_completed"] = force_completed

            conn.execute(
                """
                UPDATE task_ledgers
                   SET stall_state_json = ?,
                       updated_at = ?
                 WHERE root_lineage_id = ?
                """,
                (
                    json.dumps(new_stall, ensure_ascii=False),
                    now_str,
                    rid,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM task_ledgers WHERE root_lineage_id = ?",
                (rid,),
            ).fetchone()
            conn.execute("COMMIT")
            assert saved is not None
            result = _format_task_ledger_row(saved, mirror_path=mirror_path)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise

    mirror_warn = _sync_task_ledger_mirror(rid, db_path=db_path, handoffs_dir=handoffs_dir)
    if mirror_warn:
        result["mirror_warning"] = mirror_warn
    return result
