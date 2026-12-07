#!/usr/bin/env python3
"""SQLite session lineage store and 3-phase CAS lease lock for session-handoff-monitor V2.1.

Pure Python 3 standard library implementation (zero third-party dependencies, no FTS5 tables).
"""

from __future__ import annotations

import contextlib
import ctypes
import datetime as dt
import json
import os
import pathlib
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

_INIT_CACHE_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int]] = set()


class LeaseLostError(RuntimeError):
    """Raised when a handoff lease has been lost, expired, aborted, or already committed."""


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
