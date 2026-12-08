#!/usr/bin/env python3
"""Phase 3 (V2.2) automated unit & simulated integration test suite.

Covers all 4 continuity pillars from phase3_spec.md (Rev 2) §8.2 across 6 test classes (27 tests):
  1. TestPillar1PendingUserTurn          (Tests 1-6)
  2. TestPillar2TaskLedgerAndContract    (Tests 7-13)
  3. TestPillar3InnerStopHook            (Tests 14-17)
  4. TestPillar3OuterSentinelStall       (Tests 18-21)
  5. TestPillar4BreakpointAndBudget      (Tests 22-26)
  6. TestPhase3BilingualAndE2E           (Test 27)

Strict isolation & safety guarantees:
- Pure Python 3.10+ standard library only.
- Every test runs inside tempfile.TemporaryDirectory() with explicit env overrides:
  ANTIGRAVITY_LINEAGE_DB, ANTIGRAVITY_HANDOFFS_DIR, ANTIGRAVITY_BRAIN_ROOT,
  ANTIGRAVITY_LS_ADDRESS, ANTIGRAVITY_CSRF_TOKEN.
- Zero writes to ~/.gemini, zero .agents/, zero voice-call.ps1, zero ResourceWarnings.
- Cross-platform safe on Windows 11 and Ubuntu CI.

Run directly with:
    PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase3_suite.py
"""

from __future__ import annotations

import contextlib
import datetime as dt
import gc
import http.server
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

WORKSPACE_ROOT = pathlib.Path(__file__).resolve().parent.parent
PHASE1_SKILL_ROOT = WORKSPACE_ROOT / "session-handoff-monitor"
PHASE1_SCRIPTS_DIR = PHASE1_SKILL_ROOT / "scripts"
PLUGIN_ROOT = WORKSPACE_ROOT / "agy-context-handoff"
PLUGIN_SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
PLUGIN_HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "hook_entry.py"

if str(PLUGIN_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SCRIPTS_DIR))

import _common  # noqa: E402
import lineage_db  # noqa: E402


def _iso_utc(offset_seconds: float = 0.0) -> str:
    ts = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_seconds)
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


def _sample_six_section_handoff_md(lang: str = "en", extra_body: str = "") -> str:
    if lang == "zh-CN":
        return (
            "# 会话交接文档\n\n"
            "## 1. 遇到的困难或问题，以及如何处理或解决\n"
            "- 已处理跨代锁租约与续推防环边界。\n\n"
            "## 2. 提出、尝试或搁置的方案、选项、思路，以及原因\n"
            "- 采纳 SQLite task_ledgers + 3 事件 Fail-Open 插件，放弃高开销轮询。\n\n"
            "## 3. 用户要求、决定、同意、排除的事项，以及确立的偏好、约束、边界\n"
            "- 仅使用 Python 3 标准库；严禁泄露个人路径或令牌；保留 512K 默认阈值。\n\n"
            "## 4. 当前进展：已覆盖、已定、已完成的内容\n"
            "- 已完成任务台账初始化与核心断点捕获。\n\n"
            "## 5. 未决、未解决、已承诺或预期接下来发生的事项\n"
            "- 下一代会话先完成 Step-0 核验并推进剩余台账条目。\n\n"
            "## 6. 难以重建的具体细节\n"
            "- 默认窗口 512000，内层 350000/420000，外层 450000/512000。\n"
            f"{extra_body}"
        )
    return (
        "# Handoff Document\n\n"
        "## 1. Issues Encountered and Resolutions\n"
        "- Resolved cross-generation lease locking and anti-stall loop boundaries.\n\n"
        "## 2. Approaches Considered and Decisions\n"
        "- Adopted SQLite task_ledgers with serialized mirror and 3-event fail-open hooks.\n\n"
        "## 3. User Requirements, Decisions & Hard Constraints\n"
        "- Pure Python 3 stdlib only; never leak personal paths or tokens; keep 512K defaults.\n\n"
        "## 4. Current Progress\n"
        "- Task ledger initialized and workspace breakpoint fingerprint captured.\n\n"
        "## 5. Pending Next Steps\n"
        "- Run Step-0 verification and complete remaining ledger items in next generation.\n\n"
        "## 6. Hard-to-Reconstruct Details\n"
        "- Defaults: effective_limit=512000, tier1=350000, tier2=420000, outer=450000/512000.\n"
        f"{extra_body}"
    )


def _get_dead_pid() -> int:
    """Spawn a trivial process and return its exited PID for cross-platform dead-PID tests."""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as proc:
        pid = int(proc.pid)
        proc.wait(timeout=10)
    return pid


class MockConversationService:
    """Lightweight local Connect-RPC ConversationService simulator on 127.0.0.1:0."""

    def __init__(self, expected_csrf: str = "test-csrf-phase3") -> None:
        self.expected_csrf = expected_csrf
        self._lock = threading.Lock()
        self.conversations: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self._next_id = 1
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"{host}:{port}"

    def start(self) -> None:
        service = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                prefix = "/product.v1.ConversationService/"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.end_headers()
                    return
                method = self.path[len(prefix) :]
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    payload = {}

                status, resp_obj = service._handle_rpc(method, payload, dict(self.headers))
                encoded = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                    return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def add_conversation(
        self,
        cid: str,
        *,
        project_id: str = "proj-phase3",
        title: str = "Phase 3 Task",
        run_state: str = "RUN_STATE_IDLE",
        pinned: bool = False,
        tags: list[str] | None = None,
        root_conversation_id: str | None = None,
        create_time: str | None = None,
        update_time: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            tag_list = list(tags or [])
            metadata: dict[str, Any] = {
                "projectId": project_id,
                "createTime": create_time or _iso_utc(-600),
                "tags": list(tag_list),
            }
            if root_conversation_id is not None:
                metadata["rootConversationId"] = root_conversation_id
            conv = {
                "id": cid,
                "metadata": metadata,
                "annotations": {
                    "title": title,
                    "pinned": pinned,
                    "tags": list(tag_list),
                },
                "state": {
                    "runState": run_state,
                    "updateTime": update_time or _iso_utc(-10),
                    "summary": title,
                },
            }
            self.conversations[cid] = conv
            return conv

    def set_conversation_update_time(self, cid: str, update_time: str) -> None:
        with self._lock:
            if cid in self.conversations:
                self.conversations[cid]["state"]["updateTime"] = update_time

    def get_calls(self, method: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if method is None:
                return list(self.calls)
            return [c for c in self.calls if c["method"] == method]

    def reset_calls(self) -> None:
        with self._lock:
            self.calls.clear()

    def _handle_rpc(
        self,
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self.calls.append(
                {
                    "method": method,
                    "payload": payload,
                    "headers": {k.lower(): v for k, v in headers.items()},
                    "ts": time.time(),
                }
            )
            lower_headers = {k.lower(): v for k, v in headers.items()}
            if lower_headers.get("x-antigravity-csrf-token") != self.expected_csrf:
                return 401, {"code": "unauthenticated", "message": "Invalid CSRF token"}

            cid = str(payload.get("conversationId") or "")
            if method == "GetConversation":
                conv = self.conversations.get(cid)
                if conv is None:
                    return 404, {"code": "not_found", "message": f"Conversation {cid} not found"}
                return 200, json.loads(json.dumps(conv))

            if method == "CreateConversation":
                new_cid = f"cid-p3-gen-{self._next_id:04d}"
                self._next_id += 1
                tags = list(payload.get("tags") or payload.get("metadata", {}).get("tags") or [])
                conv = {
                    "id": new_cid,
                    "metadata": {
                        "projectId": payload.get("projectId") or "proj-phase3",
                        "createTime": _iso_utc(0),
                        "tags": list(tags),
                        "model": payload.get("model"),
                    },
                    "annotations": {
                        "title": payload.get("title") or new_cid,
                        "pinned": False,
                        "tags": list(tags),
                    },
                    "state": {
                        "runState": "RUN_STATE_IDLE",
                        "updateTime": _iso_utc(0),
                        "summary": payload.get("title") or "",
                    },
                }
                self.conversations[new_cid] = conv
                return 200, {"conversation": json.loads(json.dumps(conv))}

            if method == "UpdateConversation":
                conv = self.conversations.get(cid)
                if conv is None:
                    return 404, {"code": "not_found", "message": f"Conversation {cid} not found"}
                ann_patch = payload.get("annotations") or {}
                conv["annotations"].update(ann_patch)
                conv["state"]["updateTime"] = _iso_utc(0)
                return 200, json.loads(json.dumps(conv))

            return 404, {"code": "unimplemented", "message": f"Unknown method {method}"}


class Phase3IsolatedTestCase(unittest.TestCase):
    """Base test case enforcing full temp-dir & env-var isolation for Phase 3."""

    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self._tmpdir_obj = tempfile.TemporaryDirectory(prefix="agy_phase3_test_")
        self.tmpdir = pathlib.Path(self._tmpdir_obj.name)
        self.brain_root = self.tmpdir / "brain"
        self.handoffs_dir = self.tmpdir / "handoffs"
        self.db_path = self.tmpdir / "lineage.sqlite"
        self.scratch_dir = self.tmpdir / "scratch"
        self.state_path = self.scratch_dir / "monitor-state.json"

        self.brain_root.mkdir(parents=True, exist_ok=True)
        self.handoffs_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)

        self.mock_ls = MockConversationService()
        self.mock_ls.start()

        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        os.environ["ANTIGRAVITY_LINEAGE_DB"] = str(self.db_path)
        os.environ["ANTIGRAVITY_HANDOFFS_DIR"] = str(self.handoffs_dir)
        os.environ["ANTIGRAVITY_BRAIN_ROOT"] = str(self.brain_root)
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = self.mock_ls.address
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.expected_csrf
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "cid-default-p3"
        os.environ["ANTIGRAVITY_PROJECT_ID"] = "proj-phase3"
        os.environ.pop("PLUGIN_DATA", None)
        for var in (
            "AGY_CTX_LANG",
            "AGY_CTX_VOICE_MODE",
            "AGY_CTX_MIN_BYTES",
            "AGY_CTX_EFFECTIVE_LIMIT",
            "AGY_CTX_TIER1",
            "AGY_CTX_TIER2",
            "AGY_CTX_MIN_FLOOR",
            "AGY_CTX_OUTER_THRESHOLD",
            "AGY_CTX_OUTER_FORCE_THRESHOLD",
            "ANTIGRAVITY_THRESHOLDS_FILE",
        ):
            os.environ.pop(var, None)

    def tearDown(self) -> None:
        try:
            self.mock_ls.stop()
        finally:
            os.environ.clear()
            os.environ.update(self._orig_env)
            gc.collect()
            self._tmpdir_obj.cleanup()

    def isolated_env(self, extra: dict[str, str | None] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["ANTIGRAVITY_LINEAGE_DB"] = str(self.db_path)
        env["ANTIGRAVITY_HANDOFFS_DIR"] = str(self.handoffs_dir)
        env["ANTIGRAVITY_BRAIN_ROOT"] = str(self.brain_root)
        env["ANTIGRAVITY_LS_ADDRESS"] = self.mock_ls.address
        env["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.expected_csrf
        env["ANTIGRAVITY_CONVERSATION_ID"] = "cid-default-p3"
        env["ANTIGRAVITY_PROJECT_ID"] = "proj-phase3"
        env.pop("PLUGIN_DATA", None)
        if extra:
            for k, v in extra.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return env

    def conv_dir(self, cid: str) -> pathlib.Path:
        d = self.brain_root / cid
        d.mkdir(parents=True, exist_ok=True)
        return d

    def transcript_path(self, cid: str, full: bool = False) -> pathlib.Path:
        fname = "transcript_full.jsonl" if full else "transcript.jsonl"
        p = self.brain_root / cid / ".system_generated" / "logs" / fname
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def write_transcript(
        self,
        cid: str,
        entries: list[dict[str, Any]],
        *,
        full_entries: list[dict[str, Any]] | None = None,
        pad_to_bytes: int = 0,
    ) -> pathlib.Path:
        actual_entries = list(entries)
        if pad_to_bytes > 0:
            raw_now = sum(len(json.dumps(e, ensure_ascii=False).encode("utf-8")) + 1 for e in actual_entries)
            if raw_now < pad_to_bytes:
                need = pad_to_bytes - raw_now + 2048
                insert_at = 1 if len(actual_entries) >= 1 else 0
                pad_step = 1
                if len(actual_entries) >= 2 and isinstance(actual_entries[0].get("step_index"), int):
                    pad_step = int(actual_entries[0]["step_index"])
                pad_entry = {
                    "step_index": pad_step,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": _iso_utc(-400),
                    "content": "PADDING_LOG_LINE " + ("X" * need),
                }
                actual_entries.insert(insert_at, pad_entry)

        p = self.transcript_path(cid, full=False)
        lines = [json.dumps(e, ensure_ascii=False) for e in actual_entries]
        p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        if full_entries is not None:
            fp = self.transcript_path(cid, full=True)
            flines = [json.dumps(e, ensure_ascii=False) for e in full_entries]
            fp.write_text("\n".join(flines) + ("\n" if flines else ""), encoding="utf-8")
        return p

    def ctx_state_path(self, cid: str) -> pathlib.Path:
        return self.conv_dir(cid) / "scratch" / "ctx_state.json"

    def write_ctx_state(self, cid: str, data: dict[str, Any]) -> pathlib.Path:
        p = self.ctx_state_path(cid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def read_ctx_state(self, cid: str) -> dict[str, Any]:
        p = self.ctx_state_path(cid)
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    def write_members_json(self, cid: str, members: dict[str, dict[str, Any]]) -> pathlib.Path:
        p = self.brain_root / cid / ".system_generated" / "swarm" / "members.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"title": "Phase 3 Swarm", "members": members}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return p

    def write_handoff_doc(
        self,
        path: pathlib.Path,
        content: str | None = None,
        *,
        lang: str = "en",
        mtime: float | None = None,
    ) -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            content if content is not None else _sample_six_section_handoff_md(lang=lang),
            encoding="utf-8",
        )
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def write_basic_state(
        self,
        *,
        self_cid: str = "cid-monitor-p3",
        slots: list[dict[str, Any]] | None = None,
        silent_mode: bool = False,
    ) -> dict[str, Any]:
        state = {
            "version": 2,
            "created_at": _iso_utc(-600),
            "silent_mode": silent_mode,
            "self": {
                "conversation_id": self_cid,
                "project_id": "proj-phase3",
                "model": "gemini-4-neon-xhigh",
                "threshold": 450000,
                "generation": 1,
                "previous_conversation_ids": [],
            },
            "slots": slots or [],
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return state

    def make_slot(
        self,
        *,
        name: str = "slot_target",
        cid: str = "cid-target-p3",
        root_lineage_id: str | None = None,
        project_id: str = "proj-phase3",
        model: str = "gemini-4-carbon-high",
        status: str = "watching",
        generation: int = 1,
        delivery_mode: str = "send_message",
        **extra: Any,
    ) -> dict[str, Any]:
        slot: dict[str, Any] = {
            "name": name,
            "label": "Phase 3 Supervised Task",
            "conversation_id": cid,
            "root_lineage_id": root_lineage_id or cid,
            "project_id": project_id,
            "model": model,
            "delivery_mode": delivery_mode,
            "threshold": 450000,
            "force_inject_threshold": 512000,
            "generation": generation,
            "status": status,
            "handoff_sent_after_step": None,
            "handoff_wait_after_step": None,
            "handoff_requested_at": None,
            "handoff_request_id": None,
            "force_injected_at": None,
            "force_inject_count": 0,
            "last_force_inject_ctx": 0,
            "consecutive_error_nudges": 0,
            "last_nudged_step": None,
            "consecutive_stall_nudges": 0,
            "last_stall_nudge_step": None,
            "last_stall_nudge_at": None,
            "last_stall_nudge_rev": None,
            "history": [
                {
                    "generation": generation,
                    "conversation_id": cid,
                    "started_at": _iso_utc(-600),
                }
            ],
        }
        slot.update(extra)
        return slot

    def run_hook(
        self,
        stdin_payload: dict[str, Any] | str,
        *,
        extra_env: dict[str, str | None] | None = None,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        # Real Antigravity hook subprocesses do NOT inherit LS_ADDRESS / CSRF / PROJECT_ID
        hook_env_overrides: dict[str, str | None] = {
            "ANTIGRAVITY_LS_ADDRESS": None,
            "ANTIGRAVITY_CSRF_TOKEN": None,
            "ANTIGRAVITY_PROJECT_ID": None,
        }
        if isinstance(stdin_payload, dict) and stdin_payload.get("conversationId"):
            hook_env_overrides["ANTIGRAVITY_CONVERSATION_ID"] = str(stdin_payload["conversationId"])
        if extra_env:
            hook_env_overrides.update(extra_env)

        stdin_text = (
            stdin_payload if isinstance(stdin_payload, str) else json.dumps(stdin_payload, ensure_ascii=False)
        )
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(PLUGIN_HOOK_ENTRY)],
            input=stdin_text,
            cwd=str(PLUGIN_ROOT),
            env=self.isolated_env(hook_env_overrides),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )

    def run_plugin_cli(
        self,
        script_name: str,
        args: list[str],
        *,
        extra_env: dict[str, str | None] | None = None,
        cwd: str | pathlib.Path | None = None,
        timeout: float = 20.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-X", "utf8", "-B", str(PLUGIN_SCRIPTS_DIR / script_name), *args]
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=self.isolated_env(extra_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )

    def run_phase1_cli(
        self,
        script_name: str,
        args: list[str],
        *,
        extra_env: dict[str, str | None] | None = None,
        cwd: str | pathlib.Path | None = None,
        timeout: float = 20.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-X", "utf8", "-B", str(PHASE1_SCRIPTS_DIR / script_name), *args]
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=self.isolated_env(extra_env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )

    def parse_json(self, proc: subprocess.CompletedProcess[str]) -> Any:
        out = (proc.stdout or "").strip()
        self.assertTrue(out, f"Empty stdout. rc={proc.returncode}, stderr={proc.stderr!r}")
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            self.fail(f"Non-JSON stdout: {exc}\nSTDOUT:\n{out}\nSTDERR:\n{proc.stderr}")

    def run_git(self, repo_dir: pathlib.Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            env=env,
        )

    def init_git_repo(self, name: str = "demo_repo") -> pathlib.Path:
        repo = self.tmpdir / name
        repo.mkdir(parents=True, exist_ok=True)
        for cmd in (
            ["init"],
            ["config", "user.name", "phase3-test"],
            ["config", "user.email", "phase3-test@example.com"],
            ["config", "core.autocrlf", "false"],
        ):
            r = self.run_git(repo, cmd)
            self.assertEqual(r.returncode, 0, f"git {cmd} failed: {r.stderr}")
        (repo / "README.txt").write_text("initial commit\n", encoding="utf-8")
        self.assertEqual(self.run_git(repo, ["add", "README.txt"]).returncode, 0)
        c = self.run_git(repo, ["commit", "-m", "init"])
        self.assertEqual(c.returncode, 0, f"git commit failed: {c.stderr}")
        return repo


# =============================================================================
# 1. Pillar 1: Unanswered User Question & Latest-Turn Intent Continuity (Tests 1-6)
# =============================================================================


class TestPillar1PendingUserTurn(Phase3IsolatedTestCase):
    def test_01_unanswered_question_and_rollover_housekeeping_hoisted_p0(self) -> None:
        question_text = "Why did the deployment script skip models.json verification?"
        housekeeping_entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-400),
                "content": "<USER_REQUEST>\nKeep pure Python stdlib and preserve 512K defaults.\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-350),
                "model": "gemini-4-carbon-high",
                "input_tokens": 20000,
                "cache_read_tokens": 390000,
                "output_tokens": 500,
                "content": "Finished implementing core module.",
            },
            {
                "step_index": 30,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-60),
                "content": f"<USER_REQUEST>\n{question_text}\n</USER_REQUEST>",
            },
            {
                "step_index": 31,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-50),
                "model": "gemini-4-carbon-high",
                "input_tokens": 22000,
                "cache_read_tokens": 405000,
                "output_tokens": 120,
                "content": "Updating ledger before rollover.",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "python -X utf8 task_ledger.py update --set-status T1=done"},
                    }
                ],
            },
            {
                "step_index": 32,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-40),
                "model": "gemini-4-carbon-high",
                "input_tokens": 22000,
                "cache_read_tokens": 406000,
                "output_tokens": 80,
                "content": "Stopping timer before rollover.",
                "tool_calls": [{"name": "manage_task", "args": {"Action": "kill", "TaskId": "t1"}}],
            },
            {
                "step_index": 33,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-30),
                "model": "gemini-4-carbon-high",
                "input_tokens": 22000,
                "cache_read_tokens": 407000,
                "output_tokens": 250,
                "content": "Writing handoff doc.",
                "tool_calls": [{"name": "write_file", "args": {"Path": "handoffs/gen1.md"}}],
            },
            {
                "step_index": 34,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-20),
                "model": "gemini-4-carbon-high",
                "input_tokens": 22000,
                "cache_read_tokens": 408000,
                "output_tokens": 100,
                "content": "Spawning continuation.",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "python -X utf8 agy_new_context.py --doc handoffs/gen1.md"},
                    }
                ],
            },
        ]

        for step_entry in housekeeping_entries[3:]:
            self.assertTrue(_common.is_rollover_only_tool_turn(step_entry))

        pending = _common.detect_pending_user_turn(housekeeping_entries, lang="en")
        self.assertTrue(pending["pending"])
        self.assertEqual(pending["intent_kind"], "question")
        self.assertEqual(pending["step_index"], 30)
        self.assertEqual(pending["non_rollover_tool_turns"], 0)
        self.assertEqual(pending["source"], "transcript")
        self.assertIn(question_text, pending["text"])

        # Inner rollover (agy_new_context.py) hoists [P0] above opening_prompt
        cid_in = "cid-p1-inner-q"
        self.mock_ls.add_conversation(cid_in, project_id="proj-phase3", title="Inner Q Task", pinned=True)
        self.write_transcript(cid_in, housekeeping_entries)
        doc_in = self.scratch_dir / "inner_q_gen1.md"
        self.write_handoff_doc(doc_in, lang="en")

        self.mock_ls.reset_calls()
        proc_in = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(doc_in), "--cid", cid_in, "--lang", "en"],
        )
        self.assertEqual(proc_in.returncode, 0, f"{proc_in.stderr}\n{proc_in.stdout}")
        inner_prompt = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        p0_idx = inner_prompt.find(_common.P0_UNANSWERED_HEADER_EN)
        open_idx = inner_prompt.find("Please read the handoff document")
        anchor_idx = inner_prompt.find(_common.RUNTIME_ANCHOR_BEGIN)
        self.assertEqual(p0_idx, 0, f"P0 banner must be hoisted to position 0:\n{inner_prompt[:400]}")
        self.assertGreater(open_idx, p0_idx)
        self.assertGreater(anchor_idx, open_idx)
        self.assertIn(question_text, inner_prompt[:open_idx])

        # Outer rollover (handoff_helper.py build-prompt) ALSO hoists [P0] above opening_prompt
        cid_out = "cid-p1-outer-q"
        self.mock_ls.add_conversation(cid_out, project_id="proj-phase3", title="Outer Q Task")
        doc_out = self.scratch_dir / "outer_q_gen1.md"
        self.write_handoff_doc(doc_out, lang="en")
        custom_opening = f"Read {doc_out} and continue outer pipeline verification."
        outer_entries = list(housekeeping_entries[:3]) + [
            {
                "step_index": 35,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-10),
                "model": "gemini-4-carbon-high",
                "input_tokens": 22000,
                "cache_read_tokens": 440000,
                "output_tokens": 200,
                "content": (
                    f"Handoff saved to `{doc_out}`.\n\n"
                    f"{_common.HANDOFF_PROMPT_BEGIN}\n{custom_opening}\n{_common.HANDOFF_PROMPT_END}\n"
                ),
            }
        ]
        self.write_transcript(cid_out, outer_entries)
        self.write_basic_state(slots=[self.make_slot(name="slot_q", cid=cid_out)])

        prompt_out = self.scratch_dir / "outer_q_prompt.txt"
        proc_out = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "build-prompt",
                "--state",
                str(self.state_path),
                "slot_q",
                "--out",
                str(prompt_out),
                "--handoff-doc",
                str(doc_out),
                "--lang",
                "en",
            ],
        )
        self.assertEqual(proc_out.returncode, 0, f"{proc_out.stderr}\n{proc_out.stdout}")
        outer_text = prompt_out.read_text(encoding="utf-8")
        out_p0_idx = outer_text.find(_common.P0_UNANSWERED_HEADER_EN)
        out_open_idx = outer_text.find(custom_opening)
        out_anchor_idx = outer_text.find(_common.RUNTIME_ANCHOR_BEGIN)
        self.assertEqual(out_p0_idx, 0, f"Outer P0 banner must start at position 0:\n{outer_text[:400]}")
        self.assertGreater(out_open_idx, out_p0_idx)
        self.assertGreater(out_anchor_idx, out_open_idx)
        self.assertIn(question_text, outer_text[:out_open_idx])

    def test_02_stop_or_correction_right_before_t2_hoisted_p0(self) -> None:
        stop_msg = "wait, stop, don't edit models.json"
        entries = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\nRefactor configuration loader.\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-carbon-high",
                "input_tokens": 20000,
                "cache_read_tokens": 405000,
                "output_tokens": 300,
                "content": "Preparing to edit models.json.",
                "tool_calls": [{"name": "read_file", "args": {"Path": "config/models.json"}}],
            },
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{stop_msg}\n</USER_REQUEST>",
            },
        ]
        res = _common.detect_pending_user_turn(entries, lang="en")
        self.assertTrue(res["pending"])
        self.assertEqual(res["intent_kind"], "correction_or_stop")
        self.assertEqual(res["step_index"], 2)

        # Chinese stop/correction before T2
        zh_entries = list(entries[:2]) + [
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\n先停一下，别改 models.json，换个方案。\n</USER_REQUEST>",
            }
        ]
        res_zh = _common.detect_pending_user_turn(zh_entries, lang="zh-CN")
        self.assertTrue(res_zh["pending"])
        self.assertEqual(res_zh["intent_kind"], "correction_or_stop")

        cid = "cid-p1-stop-t2"
        self.mock_ls.add_conversation(cid, project_id="proj-phase3", title="Stop Before T2")
        self.write_transcript(cid, entries)
        doc = self.scratch_dir / "stop_t2.md"
        self.write_handoff_doc(doc, lang="en")
        self.mock_ls.reset_calls()
        proc = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid, "--lang", "en"])
        self.assertEqual(proc.returncode, 0, f"{proc.stderr}\n{proc.stdout}")
        prompt_sent = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertTrue(prompt_sent.startswith(_common.P0_UNANSWERED_HEADER_EN))
        self.assertIn(stop_msg, prompt_sent)
        self.assertIn("intent: correction_or_stop", prompt_sent)

    def test_03_false_positive_rejection_p1_1(self) -> None:
        # (a) Declarative spec mentioning Stop hook / swarm_wait / relative clauses across 10 tool turns
        spec_entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": (
                    "<USER_REQUEST>\n"
                    "Implement the Stop hook and swarm_wait guard to handle cases where which file "
                    "changes when deployed across nodes. 请按规格说明如何实现并确认是否兼容旧版本，"
                    "然后直接编码落地。\n"
                    "</USER_REQUEST>"
                ),
            }
        ]
        for idx in range(1, 11):
            spec_entries.append(
                {
                    "step_index": idx,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": f"Applied edit step {idx}.",
                    "tool_calls": [{"name": "edit_file", "args": {"Path": f"src/mod_{idx}.py"}}],
                }
            )
        with self.subTest(case="declarative_spec_10_tool_turns"):
            res = _common.detect_pending_user_turn(spec_entries)
            self.assertFalse(res["pending"], f"Unexpected false positive: {res}")

        # (b) Normal Q&A reply mentioning agy_new_context.py in prose
        qa_reply = {
            "step_index": 2,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "content": "agy_new_context.py acquires a preparing lease before calling CreateConversation.",
        }
        with self.subTest(case="normal_qa_mentioning_rollover_cli"):
            self.assertFalse(_common.is_handoff_only_reply(qa_reply))
            res = _common.detect_pending_user_turn(
                [
                    {
                        "step_index": 1,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "content": "<USER_REQUEST>\nHow does agy_new_context.py prevent duplicate spawns?\n</USER_REQUEST>",
                    },
                    qa_reply,
                ]
            )
            self.assertFalse(res["pending"])
            self.assertEqual(res["reason"], "answered_by_final_reply")

        # (c) Answered question followed by pure acks ("继续" / "ok, thanks")
        for ack in ("继续", "ok, thanks", "好的，继续吧"):
            with self.subTest(case=f"pure_ack_{ack}"):
                res = _common.detect_pending_user_turn(
                    [
                        {
                            "step_index": 1,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "content": "<USER_REQUEST>\nIs SQLite WAL enabled?\n</USER_REQUEST>",
                        },
                        {
                            "step_index": 2,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "Yes, WAL mode is enabled in connect_db().",
                        },
                        {
                            "step_index": 3,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "status": "DONE",
                            "content": f"<USER_REQUEST>\n{ack}\n</USER_REQUEST>",
                        },
                    ]
                )
                self.assertFalse(res["pending"], f"Pure ack {ack!r} should not be pending: {res}")

        # (d) Monitor nudges & stall nudges
        nudge_samples = (
            "[Session Monitor Notice] Context reached 450k.",
            "[Delegated Session Monitor Notice] Please run /handoff.",
            "[受用户委托的会话监控通知] 请执行交接。",
            "[Session Monitor · Task Stall Recovery] [stall-nudge:sn_abcd1234] (Attempt 1/3)",
            "[会话监控 · 任务停顿恢复] [stall-nudge:sn_ef567890]（第 1/3 次）",
        )
        for sample in nudge_samples:
            with self.subTest(case=f"monitor_nudge_{sample[:24]}"):
                entry = {"step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": sample}
                self.assertFalse(_common.is_genuine_human_user_input(entry))
                self.assertFalse(_common.detect_pending_user_turn([entry])["pending"])

        # (e) /handoff and control slash commands
        for slash in ("/handoff", "/compact"):
            with self.subTest(case=f"slash_{slash}"):
                entry = {
                    "step_index": 5,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": f"<USER_REQUEST>\n{slash}\n</USER_REQUEST>",
                }
                self.assertFalse(_common.is_genuine_human_user_input(entry))
                self.assertFalse(_common.detect_pending_user_turn([entry])["pending"])

        # (f) Gen-2 step-0 continuation prompt containing RUNTIME_ANCHOR_BEGIN
        with self.subTest(case="gen2_step0_runtime_anchor"):
            gen2_step0 = {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "content": (
                    f"{_common.P0_UNANSWERED_HEADER_EN}\n"
                    "> Old question?\n\n"
                    f"{_common.RUNTIME_ANCHOR_BEGIN}\n"
                    "### Gen-0 Root Anchor (Non-Negotiable Constraints)\n"
                    "Keep pure stdlib.\n"
                    f"{_common.RUNTIME_ANCHOR_END}"
                ),
            }
            self.assertFalse(_common.is_genuine_human_user_input(gen2_step0))
            self.assertFalse(_common.detect_pending_user_turn([gen2_step0])["pending"])

    def test_04_flush_lag_stdin_last_user_input_guard_p2_2(self) -> None:
        base_entries = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Start task."},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Started."},
            {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Run tests."},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Tests passed."},
        ]

        # (a) Unflushed turn: invocationNum=0, initialNumSteps=5, max_entry_step=3 -> pending=True
        with self.subTest(case="unflushed_turn_synthesized"):
            res = _common.detect_pending_user_turn(
                base_entries,
                last_user_input="Why did the Windows CI check skip test_phase2?",
                invocation_num=0,
                initial_num_steps=5,
            )
            self.assertTrue(res["pending"])
            self.assertEqual(res["source"], "stdin_last_user_input")
            self.assertEqual(res["intent_kind"], "question")
            self.assertEqual(res["step_index"], 4)

        # (b) 30-entry tail window with invocationNum=3 and stale step-0 lastUserInput -> pending=False
        with self.subTest(case="stale_tail_window_invocation3"):
            tail_entries = [
                {
                    "step_index": 10 + i,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE" if i % 2 else "GENERIC",
                    "status": "DONE",
                    "content": f"Step {10 + i} output.",
                }
                for i in range(30)
            ]
            res = _common.detect_pending_user_turn(
                tail_entries,
                last_user_input="How should we design the initial module?",
                invocation_num=3,
                initial_num_steps=40,
            )
            self.assertFalse(res["pending"])

        # (c) Trailing SYSTEM_MESSAGE (background notification wakeup) skips fallback -> pending=False
        with self.subTest(case="trailing_system_message_skips_fallback"):
            sys_entries = list(base_entries) + [
                {
                    "step_index": 4,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "content": "Background task bg_123 completed with exit code 0.",
                }
            ]
            res = _common.detect_pending_user_turn(
                sys_entries,
                last_user_input="Why did step 1 print a warning?",
                invocation_num=0,
                initial_num_steps=6,
            )
            self.assertFalse(res["pending"])

    def test_05_pre_invocation_answer_first_clause_en_and_zh(self) -> None:
        # (a) EN at T1 with unanswered question
        cid_en = "cid-p1-preinv-en"
        tr_en = self.write_transcript(
            cid_en,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\nBuild module A.\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 345000,
                    "output_tokens": 400,
                    "content": "Module A ready.",
                },
                {
                    "step_index": 4,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\nCan we also support Ubuntu 24.04?\n</USER_REQUEST>",
                },
            ],
            pad_to_bytes=210000,
        )
        proc_en = self.run_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": cid_en,
                "rootConversationId": cid_en,
                "artifactDirectoryPath": str(self.conv_dir(cid_en)),
                "transcriptPath": str(tr_en),
                "invocationNum": 0,
                "initialNumSteps": 5,
            }
        )
        self.assertEqual(proc_en.returncode, 0)
        self.assertEqual(proc_en.stderr, "")
        msg_en = self.parse_json(proc_en)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[Answer-First / Question-Preservation Notice", msg_en)
        self.assertIn("step 4", msg_en)
        self.assertIn("question", msg_en)

        # (b) zh-CN at T2 with unanswered correction
        cid_zh = "cid-p1-preinv-zh"
        tr_zh = self.write_transcript(
            cid_zh,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\n重构同步脚本。\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 410000,
                    "output_tokens": 400,
                    "content": "已准备写入。",
                },
                {
                    "step_index": 6,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\n先停一下，别动 models.json！\n</USER_REQUEST>",
                },
            ],
            pad_to_bytes=210000,
        )
        proc_zh = self.run_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": cid_zh,
                "rootConversationId": cid_zh,
                "artifactDirectoryPath": str(self.conv_dir(cid_zh)),
                "transcriptPath": str(tr_zh),
                "invocationNum": 0,
                "initialNumSteps": 7,
            },
            extra_env={"AGY_CTX_LANG": "zh-CN"},
        )
        self.assertEqual(proc_zh.returncode, 0)
        self.assertEqual(proc_zh.stderr, "")
        msg_zh = self.parse_json(proc_zh)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("【优先回应 / 问题保留提醒", msg_zh)
        self.assertIn("step 6", msg_zh)

        # (c) Absent when no pending user turn exists
        cid_clean = "cid-p1-preinv-clean"
        tr_clean = self.write_transcript(
            cid_clean,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\nHow does lock lease work?\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 345000,
                    "output_tokens": 400,
                    "content": "The preparing lease uses SQLite BEGIN IMMEDIATE with TTL expiry.",
                },
            ],
            pad_to_bytes=210000,
        )
        proc_clean = self.run_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": cid_clean,
                "rootConversationId": cid_clean,
                "artifactDirectoryPath": str(self.conv_dir(cid_clean)),
                "transcriptPath": str(tr_clean),
                "invocationNum": 0,
                "initialNumSteps": 2,
            }
        )
        self.assertEqual(proc_clean.returncode, 0)
        msg_clean = self.parse_json(proc_clean)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("T1", msg_clean)
        self.assertNotIn("Answer-First", msg_clean)
        self.assertNotIn("优先回应", msg_clean)

    def test_06_head_tail_overflow_capping_p2_1(self) -> None:
        head_part = "HEAD_CONTEXT_MARKER: Investigating CI failure on Windows runner.\n"
        stack_trace = "\n".join(f"  File 'mod_{i:02d}.py', line {100 + i}, in run_step -> ValueError: sample trace" for i in range(30))
        trailing_q = "\n\nTRAILING_QUESTION_VERBATIM: Should we preserve V2.1 backwards compatibility when ledger is absent?"
        full_msg = head_part + stack_trace + trailing_q
        self.assertGreater(len(full_msg), 1500)

        anchors_dir = self.handoffs_dir / "cid-ovfl" / "anchors"
        entries = [
            {
                "step_index": 12,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{full_msg}\n</USER_REQUEST>",
            }
        ]
        res = _common.detect_pending_user_turn(
            entries,
            max_chars=800,
            overflow_dir=anchors_dir,
            cid="cid-ovfl-001",
            lang="en",
        )
        self.assertTrue(res["pending"])
        self.assertTrue(res["truncated"])
        self.assertEqual(res["raw_len"], len(full_msg))
        self.assertLessEqual(len(res["text"]), 800)
        self.assertIsNotNone(res["overflow_file"])
        ov_path = pathlib.Path(res["overflow_file"])
        self.assertTrue(ov_path.is_file())
        self.assertEqual(ov_path.read_text(encoding="utf-8"), full_msg)
        self.assertIn("HEAD_CONTEXT_MARKER", res["text"])
        self.assertIn(trailing_q.strip(), res["text"])

        banner_en = _common.render_p0_pending_banner(res, lang="en")
        assert banner_en is not None
        self.assertLessEqual(len(banner_en), 1100)
        self.assertIn(_common.P0_UNANSWERED_HEADER_EN, banner_en)
        self.assertIn("TRAILING_QUESTION_VERBATIM", banner_en)

        banner_zh = _common.render_p0_pending_banner(res, lang="zh-CN")
        assert banner_zh is not None
        self.assertLessEqual(len(banner_zh), 1100)
        self.assertIn(_common.P0_UNANSWERED_HEADER_ZH, banner_zh)
        self.assertIn("TRAILING_QUESTION_VERBATIM", banner_zh)


# =============================================================================
# 2. Pillar 2: Externalized Machine-Readable Task Ledger & Contract (Tests 7-13)
# =============================================================================


class TestPillar2TaskLedgerAndContract(Phase3IsolatedTestCase):
    def test_07_existing_v21_db_seamless_migration_no_fts5(self) -> None:
        # Pre-create a pure V2.1 database (lineage + handoff_locks ONLY, no task_ledgers)
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.executescript(
                """
                CREATE TABLE lineage (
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
                );
                CREATE TABLE handoff_locks (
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
                );
                INSERT INTO lineage (
                    cid, root_lineage_id, parent_cid, generation, project_id, role,
                    model_requested, orchestrator_enabled, root_anchor_text, created_at
                ) VALUES (
                    'cid-v21-g1', 'cid-v21-g1', NULL, 1, 'proj-v21', 'workspace',
                    'gemini-4-carbon-high', 0, 'Keep V2.1 rows intact', '2026-12-01T00:00:00Z'
                );
                INSERT INTO handoff_locks (
                    cid, state, initiator, request_id, pid, lease_until, new_cid, updated_at
                ) VALUES (
                    'cid-v21-g1', 'committed', 'inner', 'hreq_v21_001', 1234, 1700000000.0,
                    'cid-v21-g2', 1700000000.0
                );
                """
            )
            conn.commit()
            tables_before = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            self.assertNotIn("task_ledgers", tables_before)

        # Upgrade via lineage_db.connect_db()
        with contextlib.closing(lineage_db.connect_db(self.db_path)) as conn:
            master_rows = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
            tables_after = {r["name"] for r in master_rows if r["type"] == "table"}
            indexes_after = {r["name"] for r in master_rows if r["type"] == "index"}
            self.assertIn("task_ledgers", tables_after)
            self.assertIn("idx_task_ledgers_mode", indexes_after)
            for row in master_rows:
                self.assertNotIn("fts5", str(row["sql"] or "").lower())

            lin_row = conn.execute("SELECT * FROM lineage WHERE cid = 'cid-v21-g1'").fetchone()
            lock_row = conn.execute("SELECT * FROM handoff_locks WHERE cid = 'cid-v21-g1'").fetchone()
            self.assertIsNotNone(lin_row)
            self.assertEqual(lin_row["root_anchor_text"], "Keep V2.1 rows intact")
            self.assertIsNotNone(lock_row)
            self.assertEqual(lock_row["new_cid"], "cid-v21-g2")

        # Verify task ledger operations work seamlessly on migrated DB
        created = lineage_db.init_task_ledger(
            "cid-v21-g1",
            goal="Continue after V2.1 migration",
            items=[{"id": "T1", "title": "Verify upgraded DB"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        self.assertEqual(created["revision"], 1)
        self.assertEqual(created["root_lineage_id"], "cid-v21-g1")

    def test_08_gen1_gen2_gen3_lineage_resolution_and_pre_commit_race_p1_4(self) -> None:
        g1, g2, g3 = "cid-chain-g1", "cid-chain-g2", "cid-chain-g3"

        p_init = self.run_plugin_cli(
            "task_ledger.py",
            [
                "init",
                "--cid",
                g1,
                "--goal",
                "Multi-gen execution",
                "--item",
                "T1:Build core",
                "--item",
                "T2:Build hooks",
            ],
        )
        self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")
        init_data = self.parse_json(p_init)
        mirror_g1 = self.handoffs_dir / g1 / "task_ledger.json"
        self.assertTrue(mirror_g1.is_file())
        self.assertEqual(init_data["ledger"]["root_lineage_id"], g1)

        # Gen-1 -> Gen-2 pre-commit race: acquire_preparing_lease + mark_lock_created BEFORE commit_handoff
        ok, _ = lineage_db.acquire_preparing_lease(g1, "inner", "hreq_chain_12", db_path=self.db_path)
        self.assertTrue(ok)
        lineage_db.mark_lock_created(g1, "hreq_chain_12", g2, db_path=self.db_path)

        self.assertEqual(lineage_db.resolve_root_lineage_id(g2, db_path=self.db_path), g1)
        p_show_pre = self.run_plugin_cli("task_ledger.py", ["show", "--cid", g2])
        self.assertEqual(p_show_pre.returncode, 0, f"{p_show_pre.stderr}\n{p_show_pre.stdout}")
        pre_data = self.parse_json(p_show_pre)
        self.assertTrue(pre_data["exists"])
        self.assertEqual(pre_data["root_lineage_id"], g1)
        self.assertEqual(pre_data["ledger"]["mirror_path"], str(mirror_g1))

        # Commit Gen 1 -> Gen 2, then Gen 2 -> Gen 3
        lineage_db.commit_handoff(
            g1,
            g2,
            "hreq_chain_12",
            generation=2,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            brain_root=self.brain_root,
            db_path=self.db_path,
        )
        ok2, _ = lineage_db.acquire_preparing_lease(g2, "inner", "hreq_chain_23", db_path=self.db_path)
        self.assertTrue(ok2)
        lineage_db.mark_lock_created(g2, "hreq_chain_23", g3, db_path=self.db_path)
        lineage_db.commit_handoff(
            g2,
            g3,
            "hreq_chain_23",
            generation=3,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            brain_root=self.brain_root,
            db_path=self.db_path,
        )

        self.assertEqual(lineage_db.resolve_root_lineage_id(g3, db_path=self.db_path), g1)
        p_show_g3 = self.run_plugin_cli("task_ledger.py", ["show", "--cid", g3])
        self.assertEqual(p_show_g3.returncode, 0)
        g3_data = self.parse_json(p_show_g3)
        self.assertTrue(g3_data["exists"])
        self.assertEqual(g3_data["root_lineage_id"], g1)
        self.assertEqual(g3_data["ledger"]["mirror_path"], str(mirror_g1))

        # Updating via Gen 3 updates the exact same SQLite row and Gen-1 mirror file
        p_upd = self.run_plugin_cli("task_ledger.py", ["update", "--cid", g3, "--set-status", "T1=done"])
        self.assertEqual(p_upd.returncode, 0, f"{p_upd.stderr}\n{p_upd.stdout}")
        mirror_obj = json.loads(mirror_g1.read_text(encoding="utf-8"))
        self.assertEqual(mirror_obj["revision"], 2)
        self.assertEqual(mirror_obj["current_item_id"], "T2")

    def test_09_cas_noop_duplicate_id_autoadvance_parsing_and_mirror_serialization(self) -> None:
        rid = "cid-cas-mirror"
        title_with_colons = "Verify http://127.0.0.1:8080/health:v1 endpoint"
        evidence_with_equals = "resp=ok&token_len=32&url=https://example.com:443?a=1"

        p_init = self.run_plugin_cli(
            "task_ledger.py",
            [
                "init",
                "--root-lineage-id",
                rid,
                "--goal",
                "CAS and mirror integrity",
                "--item",
                f"T1:{title_with_colons}",
                "--item",
                "T2:Second step",
                "--idempotency-check",
                json.dumps({"id": "chk_sync", "action": "Sync 4-way files"}),
            ],
        )
        self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")
        d_init = self.parse_json(p_init)["ledger"]
        self.assertEqual(d_init["revision"], 1)
        self.assertEqual(d_init["current_item_id"], "T1")
        self.assertEqual(d_init["items"][0]["title"], title_with_colons)

        # Evidence with '=' preserved via split("=", 1) -> rev 2
        p_ev = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--evidence", f"T1={evidence_with_equals}"],
        )
        self.assertEqual(p_ev.returncode, 0, f"{p_ev.stderr}\n{p_ev.stdout}")
        d_ev = self.parse_json(p_ev)["ledger"]
        self.assertEqual(d_ev["revision"], 2)
        self.assertEqual(d_ev["items"][0]["evidence"], evidence_with_equals)

        # No-op repeat update MUST NOT bump revision
        p_noop = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--evidence", f"T1={evidence_with_equals}"],
        )
        self.assertEqual(p_noop.returncode, 0)
        self.assertEqual(self.parse_json(p_noop)["ledger"]["revision"], 2)

        # CAS mismatch exits rc=2 with reason="revision_conflict"
        p_cas = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--expected-revision", "1", "--set-status", "T1=done"],
        )
        self.assertEqual(p_cas.returncode, 2)
        cas_err = self.parse_json(p_cas)
        self.assertFalse(cas_err["ok"])
        self.assertEqual(cas_err["reason"], "revision_conflict")

        # Duplicate item ID exits rc=2
        p_dup_it = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--add-item", "T1:Duplicate item"],
        )
        self.assertEqual(p_dup_it.returncode, 2)
        self.assertEqual(self.parse_json(p_dup_it)["reason"], "duplicate_item_id")

        # Duplicate check ID exits rc=2
        p_dup_ck = self.run_plugin_cli(
            "task_ledger.py",
            [
                "update",
                "--root-lineage-id",
                rid,
                "--add-idempotency-check",
                json.dumps({"id": "chk_sync", "action": "Duplicate check"}),
            ],
        )
        self.assertEqual(p_dup_ck.returncode, 2)
        self.assertEqual(self.parse_json(p_dup_ck)["reason"], "duplicate_check_id")

        # Marking active item done auto-advances current_item_id -> T2 (rev 3)
        p_done = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--expected-revision", "2", "--set-status", "T1=done"],
        )
        self.assertEqual(p_done.returncode, 0, f"{p_done.stderr}\n{p_done.stdout}")
        d_done = self.parse_json(p_done)["ledger"]
        self.assertEqual(d_done["revision"], 3)
        self.assertEqual(d_done["current_item_id"], "T2")

        # stall_state_patch with bump_revision=False MUST NOT bump revision
        patched = lineage_db.update_task_ledger(
            rid,
            stall_state_patch={"inner_stop_continues": 1},
            bump_revision=False,
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        self.assertEqual(patched["revision"], 3)

        # Concurrent multi-thread mirror serialization (P1-3): mirror NEVER reverts to older revision
        errors: list[Exception] = []
        barrier = threading.Barrier(6)

        def _worker(tid: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for j in range(4):
                    lineage_db.update_task_ledger(
                        rid,
                        add_items=[{"id": f"W{tid}_{j}", "title": f"Concurrent item {tid}-{j}"}],
                        db_path=self.db_path,
                        handoffs_dir=self.handoffs_dir,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(t,)) for t in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20.0)

        self.assertEqual(errors, [], f"Concurrent mirror errors: {errors}")
        latest_db = lineage_db.get_task_ledger(rid, db_path=self.db_path, handoffs_dir=self.handoffs_dir)
        assert latest_db is not None
        self.assertEqual(latest_db["revision"], 27)
        mirror_disk = json.loads(pathlib.Path(latest_db["mirror_path"]).read_text(encoding="utf-8"))
        self.assertEqual(mirror_disk["revision"], latest_db["revision"])
        self.assertEqual(len(mirror_disk["items"]), len(latest_db["items"]))

    def test_10_completion_gate_and_force_complete(self) -> None:
        rid = "cid-comp-gate"
        # Cannot init directly as completed with unfinished items without --force-complete
        p_bad_init = self.run_plugin_cli(
            "task_ledger.py",
            ["init", "--root-lineage-id", rid, "--goal", "Gate test", "--mode", "completed", "--item", "T1:Open"],
        )
        self.assertEqual(p_bad_init.returncode, 2)
        self.assertEqual(self.parse_json(p_bad_init)["reason"], "completion_gate_blocked")

        # Normal init
        p_init = self.run_plugin_cli(
            "task_ledger.py",
            [
                "init",
                "--root-lineage-id",
                rid,
                "--goal",
                "Gate test",
                "--item",
                "T1:One",
                "--item",
                "T2:Two",
                "--item",
                "T3:Three",
            ],
        )
        self.assertEqual(p_init.returncode, 0)

        # Blocked when unfinished items exist
        p_blk = self.run_plugin_cli("task_ledger.py", ["update", "--root-lineage-id", rid, "--mode", "completed"])
        self.assertEqual(p_blk.returncode, 2)
        blk_data = self.parse_json(p_blk)
        self.assertEqual(blk_data["reason"], "completion_gate_blocked")
        self.assertEqual(blk_data["unfinished_ids"], ["T1", "T2", "T3"])

        # T1=done, T2=skipped, T3 still pending -> still blocked
        self.assertEqual(
            self.run_plugin_cli(
                "task_ledger.py",
                ["update", "--root-lineage-id", rid, "--set-status", "T1=done", "--set-status", "T2=skipped"],
            ).returncode,
            0,
        )
        p_blk2 = self.run_plugin_cli("task_ledger.py", ["update", "--root-lineage-id", rid, "--mode", "completed"])
        self.assertEqual(p_blk2.returncode, 2)
        self.assertEqual(self.parse_json(p_blk2)["unfinished_ids"], ["T3"])

        # T3=done -> completion gate passes
        p_ok = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid, "--set-status", "T3=done", "--mode", "completed"],
        )
        self.assertEqual(p_ok.returncode, 0, f"{p_ok.stderr}\n{p_ok.stdout}")
        d_ok = self.parse_json(p_ok)["ledger"]
        self.assertEqual(d_ok["execution_mode"], "completed")
        self.assertFalse(d_ok["stall_state"]["force_completed"])

        # --force-complete allows unfinished items and sets force_completed=True
        rid2 = "cid-comp-force"
        self.assertEqual(
            self.run_plugin_cli(
                "task_ledger.py",
                ["init", "--root-lineage-id", rid2, "--goal", "Force test", "--item", "U1:Unfinished"],
            ).returncode,
            0,
        )
        p_force = self.run_plugin_cli(
            "task_ledger.py",
            ["update", "--root-lineage-id", rid2, "--mode", "completed", "--force-complete"],
        )
        self.assertEqual(p_force.returncode, 0, f"{p_force.stderr}\n{p_force.stdout}")
        d_force = self.parse_json(p_force)["ledger"]
        self.assertEqual(d_force["execution_mode"], "completed")
        self.assertTrue(d_force["stall_state"]["force_completed"])

    def test_11_path_traversal_guard(self) -> None:
        bad_ids = ("../escape", "..\\escape", "a/b", "a\\b", "..", ".", "foo..bar", "", "bad\nid")
        for bad_id in bad_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError) as ctx:
                    lineage_db.validate_root_lineage_id(bad_id)
                self.assertIn("invalid_root_lineage_id", str(ctx.exception))

        proc = self.run_plugin_cli(
            "task_ledger.py",
            ["init", "--root-lineage-id", "../escape", "--goal", "Should fail"],
        )
        self.assertEqual(proc.returncode, 2)
        err = self.parse_json(proc)
        self.assertFalse(err["ok"])
        self.assertEqual(err["reason"], "invalid_root_lineage_id")
        self.assertFalse((self.tmpdir / "escape").exists())

    def test_12_authoritative_execution_mode_reconciliation_en_and_zh(self) -> None:
        # (a) autonomous ledger overrides standby custom prompt (EN & zh-CN)
        auto_ledger = lineage_db.init_task_ledger(
            "cid-rec-auto",
            goal="Keep shipping",
            execution_mode="autonomous",
            items=[{"id": "T1", "title": "Implement contract"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        standby_zh = "请先读取交接文档，汇报就绪并等待用户确认后再动手。"
        rec_zh, banner_zh = _common.reconcile_execution_contract(standby_zh, auto_ledger, lang="zh-CN")
        assert banner_zh is not None
        self.assertIn("[权威执行契约 · mode=autonomous]", banner_zh)
        self.assertTrue(rec_zh.startswith(banner_zh))
        self.assertIn(standby_zh, rec_zh)

        standby_en = "Read handoff doc, report ready, and wait for confirmation."
        rec_en, banner_en = _common.reconcile_execution_contract(standby_en, auto_ledger, lang="en")
        assert banner_en is not None
        self.assertIn("[AUTHORITATIVE EXECUTION CONTRACT · mode=autonomous]", banner_en)
        self.assertIn("OVERRIDES", banner_en)
        self.assertTrue(rec_en.startswith(banner_en))

        # End-to-end check in agy_new_context.py with conflicting custom prompt
        cid = "cid-rec-auto"
        self.mock_ls.add_conversation(cid, project_id="proj-phase3", title="Contract Override")
        doc = self.scratch_dir / "contract_auto.md"
        self.write_handoff_doc(
            doc,
            content=_sample_six_section_handoff_md(
                lang="zh-CN",
                extra_body=f"\n{_common.HANDOFF_PROMPT_BEGIN}\n{standby_zh}\n{_common.HANDOFF_PROMPT_END}\n",
            ),
        )
        self.write_transcript(
            cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "完成任务。"},
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 260000,
                    "content": "完成交接。",
                },
            ],
        )
        self.mock_ls.reset_calls()
        p_roll = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid, "--lang", "zh-CN"])
        self.assertEqual(p_roll.returncode, 0, f"{p_roll.stderr}\n{p_roll.stdout}")
        sent = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("[权威执行契约 · mode=autonomous]", sent)
        self.assertLess(sent.find("[权威执行契约 · mode=autonomous]"), sent.find(standby_zh))

        # (b) awaiting_user overrides autonomous-resume wording
        wait_ledger = lineage_db.init_task_ledger(
            "cid-rec-wait",
            goal="Wait for user choice",
            execution_mode="awaiting_user",
            items=[{"id": "T1", "title": "Pick release channel"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        rec_w_en, b_w_en = _common.reconcile_execution_contract(
            "Resume immediately without confirmation and edit files.", wait_ledger, lang="en"
        )
        assert b_w_en is not None
        self.assertIn("[AUTHORITATIVE EXECUTION CONTRACT · mode=awaiting_user]", b_w_en)
        self.assertIn("DO NOT edit workspace files", b_w_en)
        self.assertTrue(rec_w_en.startswith(b_w_en))

        _, b_w_zh = _common.reconcile_execution_contract("无需确认直接继续修改代码。", wait_ledger, lang="zh-CN")
        assert b_w_zh is not None
        self.assertIn("[权威执行契约 · mode=awaiting_user]", b_w_zh)
        self.assertIn("严禁修改工作区文件", b_w_zh)

        # Synthesized prompt (no custom HANDOFF_PROMPT_BEGIN/END) under awaiting_user has zero contradiction
        self.mock_ls.add_conversation("cid-rec-wait", project_id="proj-phase3", title="Awaiting User")
        doc_w = self.scratch_dir / "contract_wait.md"
        self.write_handoff_doc(doc_w, lang="en")
        self.write_transcript(
            "cid-rec-wait",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Analyze options."},
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 260000,
                    "content": "Options ready.",
                },
            ],
        )
        self.mock_ls.reset_calls()
        p_w = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_w), "--cid", "cid-rec-wait", "--lang", "en"])
        self.assertEqual(p_w.returncode, 0, f"{p_w.stderr}\n{p_w.stdout}")
        sent_w = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("[AUTHORITATIVE EXECUTION CONTRACT · mode=awaiting_user]", sent_w)
        self.assertNotIn("without asking for confirmation", sent_w.lower())
        self.assertNotIn("resume directly without confirmation", sent_w.lower())

        # (c) paused, completed, and autonomous/blocked modes
        paused_ledger = dict(wait_ledger, execution_mode="paused")
        _, b_p_en = _common.reconcile_execution_contract("Continue", paused_ledger, lang="en")
        _, b_p_zh = _common.reconcile_execution_contract("继续", paused_ledger, lang="zh-CN")
        assert b_p_en and b_p_zh
        self.assertIn("mode=paused", b_p_en)
        self.assertIn("mode=paused", b_p_zh)

        comp_ledger = lineage_db.init_task_ledger(
            "cid-rec-comp",
            goal="All done",
            execution_mode="completed",
            items=[{"id": "T1", "title": "Done", "status": "done"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        _, b_c_en = _common.reconcile_execution_contract("Wrap up", comp_ledger, lang="en")
        _, b_c_zh = _common.reconcile_execution_contract("收尾", comp_ledger, lang="zh-CN")
        assert b_c_en and b_c_zh
        self.assertIn("mode=completed", b_c_en)
        self.assertIn("mode=completed", b_c_zh)

        blocked_ledger = lineage_db.init_task_ledger(
            "cid-rec-blk",
            goal="Blocked",
            execution_mode="autonomous",
            items=[{"id": "T1", "title": "Needs token", "status": "blocked"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        _, b_b_en = _common.reconcile_execution_contract("Continue", blocked_ledger, lang="en")
        assert b_b_en
        self.assertIn("mode=autonomous/blocked", b_b_en)

        # (d) No ledger leaves prompt completely untouched
        unchanged, none_banner = _common.reconcile_execution_contract(standby_en, None, lang="en")
        self.assertEqual(unchanged, standby_en)
        self.assertIsNone(none_banner)

    def test_13_outer_handoff_helper_ledger_parity_p2_3(self) -> None:
        cid = "cid-outer-parity"
        slot = self.make_slot(name="slot_p2", cid=cid)
        self.write_basic_state(slots=[slot])
        self.write_ctx_state(cid, {"stall_continue_count": 2, "stall_continue_total_in_gen": 3})

        # init via outer handoff_helper.py ledger using unambiguous --state --slot
        p_init = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "ledger",
                "init",
                "--state",
                str(self.state_path),
                "--slot",
                "slot_p2",
                "--goal",
                "Outer parity goal",
                "--item",
                "T1:Alpha",
                "--item",
                "T2:Beta",
                "--criterion",
                "Zero drift",
                "--idempotency-check",
                json.dumps({"id": "c1", "action": "Deploy once"}),
            ],
        )
        self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")

        # show parity between outer handoff_helper.py ledger and inner task_ledger.py
        p_out_show = self.run_phase1_cli(
            "handoff_helper.py",
            ["ledger", "show", "--state", str(self.state_path), "--slot", "slot_p2"],
        )
        p_in_show = self.run_plugin_cli("task_ledger.py", ["show", "--cid", cid])
        self.assertEqual(p_out_show.returncode, 0, f"{p_out_show.stderr}\n{p_out_show.stdout}")
        self.assertEqual(p_in_show.returncode, 0, f"{p_in_show.stderr}\n{p_in_show.stdout}")
        d_out = self.parse_json(p_out_show)
        d_in = self.parse_json(p_in_show)
        self.assertEqual(d_out["root_lineage_id"], d_in["root_lineage_id"])
        self.assertEqual(d_out["ledger"]["goal"], d_in["ledger"]["goal"])
        self.assertEqual(d_out["ledger"]["items"], d_in["ledger"]["items"])
        self.assertEqual(d_out["ledger"]["summary"], d_in["ledger"]["summary"])

        # update + CAS conflict parity
        p_upd = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "ledger",
                "update",
                "--state",
                str(self.state_path),
                "--slot",
                "slot_p2",
                "--expected-revision",
                "1",
                "--set-status",
                "T1=done",
                "--evidence",
                "T1=passed",
            ],
        )
        self.assertEqual(p_upd.returncode, 0, f"{p_upd.stderr}\n{p_upd.stdout}")
        self.assertEqual(self.parse_json(p_upd)["ledger"]["revision"], 2)

        p_cas = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "ledger",
                "update",
                "--state",
                str(self.state_path),
                "--slot",
                "slot_p2",
                "--expected-revision",
                "1",
                "--set-status",
                "T2=done",
            ],
        )
        self.assertEqual(p_cas.returncode, 2)
        self.assertEqual(self.parse_json(p_cas)["reason"], "revision_conflict")

        # verify + reset-stall parity
        plain_dir = self.tmpdir / "outer_verify_dir"
        plain_dir.mkdir(exist_ok=True)
        p_ver = self.run_phase1_cli(
            "handoff_helper.py",
            ["ledger", "verify", "--state", str(self.state_path), "--slot", "slot_p2", "--cwd", str(plain_dir)],
        )
        self.assertEqual(p_ver.returncode, 0, f"{p_ver.stderr}\n{p_ver.stdout}")
        v_data = self.parse_json(p_ver)
        self.assertIn("drift", v_data)
        self.assertEqual(len(v_data["pending_idempotency_checks"]), 1)

        p_rst = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "ledger",
                "reset-stall",
                "--state",
                str(self.state_path),
                "--slot",
                "slot_p2",
                "--also-clear-ctx-state",
                "--brain-root",
                str(self.brain_root),
            ],
        )
        self.assertEqual(p_rst.returncode, 0, f"{p_rst.stderr}\n{p_rst.stdout}")
        self.assertEqual(self.parse_json(p_rst)["ledger"]["revision"], 2)
        self.assertEqual(self.read_ctx_state(cid).get("stall_continue_count", 0), 0)


# =============================================================================
# 3. Pillar 3 (Inner): Bounded Loop-Safe Stop Hook (Tests 14-17)
# =============================================================================


class TestPillar3InnerStopHook(Phase3IsolatedTestCase):
    def _make_clean_stop_session(
        self,
        cid: str,
        *,
        ctx: int = 120000,
        mode: str = "autonomous",
        items: list[dict[str, Any]] | None = None,
        extra_entries: list[dict[str, Any]] | None = None,
        model: str = "gemini-4-carbon-high",
        init_ledger: bool = True,
    ) -> pathlib.Path:
        entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-200),
                "content": "<USER_REQUEST>\nExecute all task ledger items autonomously.\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-30),
                "model": model,
                "input_tokens": 20000,
                "cache_read_tokens": max(0, ctx - 20000),
                "output_tokens": 300,
                "content": "Completed initial analysis.",
            },
        ]
        if extra_entries:
            entries.extend(extra_entries)
        tr_p = self.write_transcript(cid, entries)
        if init_ledger:
            lineage_db.init_task_ledger(
                cid,
                goal="Autonomous execution",
                execution_mode=mode,
                items=items
                if items is not None
                else [
                    {"id": "T1", "title": "Implement parser", "status": "in_progress"},
                    {"id": "T2", "title": "Run tests", "status": "pending"},
                ],
                db_path=self.db_path,
                handoffs_dir=self.handoffs_dir,
            )
        return tr_p

    def _stop_payload(
        self,
        cid: str,
        tr_p: pathlib.Path,
        *,
        execution_num: int | None = 0,
        continuation_active: bool = False,
        termination_reason: str = "NO_TOOL_CALL",
        fully_idle: bool = True,
        error: str = "",
        root_cid: str | None = None,
    ) -> dict[str, Any]:
        return {
            "hookEventName": "Stop",
            "conversationId": cid,
            "rootConversationId": root_cid if root_cid is not None else cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
            "cwd": str(self.tmpdir),
            "workspacePaths": [str(self.tmpdir)],
            "modelName": "gemini-4-carbon-high",
            "lastUserInput": "Execute all task ledger items autonomously.",
            "terminationReason": termination_reason,
            "fullyIdle": fully_idle,
            "error": error,
            "executionNum": execution_num,
            "continuationActive": continuation_active,
        }

    def test_14_stop_hook_autonomous_happy_path_and_cap_at_2_surviving_continuation_false(self) -> None:
        cid = "cid-stop-happy"
        tr_p = self._make_clean_stop_session(cid)

        # 1st Stop (executionNum=0, continuationActive=False) -> continue 1/2
        p1 = self.run_hook(self._stop_payload(cid, tr_p, execution_num=0, continuation_active=False))
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        d1 = self.parse_json(p1)
        self.assertEqual(d1.get("decision"), "continue")
        self.assertIn("1/2", d1.get("reason", ""))
        self.assertIn("T1", d1.get("reason", ""))
        self.assertIn("--mode awaiting_user", d1.get("reason", ""))
        st1 = self.read_ctx_state(cid)
        self.assertEqual(st1.get("stall_continue_count"), 1)
        self.assertEqual(st1.get("stall_continue_total_in_gen"), 1)
        self.assertEqual(st1.get("stall_continue_ledger_rev"), 1)

        # 2nd Stop (executionNum=1, continuationActive=False — platform quirk!) -> continue 2/2
        p2 = self.run_hook(self._stop_payload(cid, tr_p, execution_num=1, continuation_active=False))
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(p2.stderr, "")
        d2 = self.parse_json(p2)
        self.assertEqual(d2.get("decision"), "continue")
        self.assertIn("2/2", d2.get("reason", ""))
        st2 = self.read_ctx_state(cid)
        self.assertEqual(st2.get("stall_continue_count"), 2)
        self.assertEqual(st2.get("stall_continue_total_in_gen"), 2)

        # 3rd Stop (executionNum=2, continuationActive=False) -> hard-stopped ({})
        p3 = self.run_hook(self._stop_payload(cid, tr_p, execution_num=2, continuation_active=False))
        self.assertEqual(p3.returncode, 0)
        self.assertEqual(p3.stderr, "")
        self.assertEqual(self.parse_json(p3), {})

        # zh-CN template verification on fresh session
        cid_zh = "cid-stop-happy-zh"
        tr_zh = self._make_clean_stop_session(cid_zh)
        p_zh = self.run_hook(
            self._stop_payload(cid_zh, tr_zh, execution_num=0, continuation_active=False),
            extra_env={"AGY_CTX_LANG": "zh-CN"},
        )
        self.assertEqual(p_zh.returncode, 0)
        d_zh = self.parse_json(p_zh)
        self.assertEqual(d_zh.get("decision"), "continue")
        self.assertIn("防停顿续推", d_zh.get("reason", ""))
        self.assertIn("1/2", d_zh.get("reason", ""))

    def test_15_stop_hook_progress_reset_ceilings_and_missing_ctx_state_guard_p1_2(self) -> None:
        cid = "cid-stop-reset"
        tr_p = self._make_clean_stop_session(
            cid,
            items=[
                {"id": "T1", "title": "Part 1", "status": "in_progress"},
                {"id": "T2", "title": "Part 2", "status": "pending"},
                {"id": "T3", "title": "Part 3", "status": "pending"},
            ],
        )

        # Exhaust 2 continues at rev=1
        self.assertEqual(
            self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=0)))["decision"],
            "continue",
        )
        self.assertEqual(
            self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=1)))["decision"],
            "continue",
        )
        self.assertEqual(
            self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=2))),
            {},
        )

        # (a) Bumping ledger revision resets effective_count and allows continue even at executionNum=2
        lineage_db.update_task_ledger(
            cid,
            item_updates=[{"id": "T1", "status": "done"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        p_after_prog = self.run_hook(self._stop_payload(cid, tr_p, execution_num=2))
        d_prog = self.parse_json(p_after_prog)
        self.assertEqual(d_prog.get("decision"), "continue")
        self.assertIn("1/2", d_prog.get("reason", ""))

        # (b) Progressive tail scan beyond 64KB finds latest_human_step without flapping
        cid_big = "cid-stop-bigtail"
        big_entries = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Run pipeline."},
            {"step_index": 1, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "LOG " + ("A" * 80000)},
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-carbon-high",
                "input_tokens": 15000,
                "cache_read_tokens": 50000,
                "content": "Step 2 done.",
            },
        ]
        tr_big = self.write_transcript(cid_big, big_entries)
        lineage_db.init_task_ledger(
            cid_big,
            goal="Big transcript test",
            items=[{"id": "T1", "title": "Work"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        self.assertEqual(
            self.parse_json(self.run_hook(self._stop_payload(cid_big, tr_big, execution_num=0)))["decision"],
            "continue",
        )
        self.assertEqual(
            self.parse_json(self.run_hook(self._stop_payload(cid_big, tr_big, execution_num=1)))["decision"],
            "continue",
        )
        self.assertEqual(self.read_ctx_state(cid_big).get("stall_continue_user_step"), 0)

        # Append a new human USER_INPUT at step 3 followed by >80KB padding -> progressive scan sees step 3 > 0
        big_entries.extend(
            [
                {"step_index": 3, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Please continue with part 2."},
                {"step_index": 4, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "LOG " + ("B" * 80000)},
                {
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 15000,
                    "cache_read_tokens": 60000,
                    "content": "Pausing briefly.",
                },
            ]
        )
        self.write_transcript(cid_big, big_entries)
        p_human_reset = self.run_hook(self._stop_payload(cid_big, tr_big, execution_num=0))
        self.assertEqual(self.parse_json(p_human_reset).get("decision"), "continue")
        self.assertEqual(self.read_ctx_state(cid_big).get("stall_continue_user_step"), 3)

        # (c) Deleting ctx_state.json (prev_rev=None) MUST NOT bypass executionNum >= 2
        self.ctx_state_path(cid).unlink()
        self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=2))), {})

        # (d) Hard intra-turn ceiling executionNum >= 4 still hard-stops even with ledger progress
        self.write_ctx_state(cid, {"stall_continue_count": 0, "stall_continue_ledger_rev": 1, "stall_continue_total_in_gen": 1})
        self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=4))), {})

        # (e) Hard per-gen ceiling stall_continue_total_in_gen >= 8 hard-stops even at executionNum=0 with progress
        self.write_ctx_state(cid, {"stall_continue_count": 0, "stall_continue_ledger_rev": 1, "stall_continue_total_in_gen": 8})
        self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, execution_num=0))), {})

    def test_16_stop_hook_all_safety_vetoes_parametrized(self) -> None:
        # (a) Missing lineage.sqlite: MUST return {} and MUST NOT auto-create DB file
        with self.subTest(veto="missing_sqlite_no_autocreate"):
            cid = "cid-veto-nodb"
            tr_p = self._make_clean_stop_session(cid, init_ledger=False)
            if self.db_path.exists():
                self.db_path.unlink()
            proc = self.run_hook(self._stop_payload(cid, tr_p))
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(self.parse_json(proc), {})
            self.assertFalse(self.db_path.exists(), "Stop hook must NOT auto-create lineage.sqlite")

        # (b) DB exists, no ledger for cid: returns {} and writes ZERO ctx_state.json
        with self.subTest(veto="no_ledger_zero_ctx_state_write"):
            with contextlib.closing(lineage_db.connect_db(self.db_path)):
                pass
            cid = "cid-veto-noledger"
            tr_p = self._make_clean_stop_session(cid, init_ledger=False)
            proc = self.run_hook(self._stop_payload(cid, tr_p))
            self.assertEqual(self.parse_json(proc), {})
            self.assertFalse(self.ctx_state_path(cid).exists())

        # (c) awaiting_user / paused / completed / all-blocked ledger
        for label, mode, items in (
            ("awaiting_user", "awaiting_user", [{"id": "T1", "title": "Ask"}]),
            ("paused", "paused", [{"id": "T1", "title": "Hold"}]),
            ("completed", "completed", [{"id": "T1", "title": "Done", "status": "done"}]),
            ("all_blocked", "autonomous", [{"id": "T1", "title": "Stuck", "status": "blocked"}]),
        ):
            with self.subTest(veto=f"mode_{label}"):
                cid = f"cid-veto-{label}"
                tr_p = self._make_clean_stop_session(cid, mode=mode, items=items)
                self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (d) USER_CANCELED (persists last_stop_reason to ctx_state.json!), ERROR, MAX_INVOCATIONS, TERMINAL_CUSTOM_HOOK
        with self.subTest(veto="user_canceled_persists_telemetry"):
            cid = "cid-veto-canceled"
            tr_p = self._make_clean_stop_session(cid)
            proc = self.run_hook(self._stop_payload(cid, tr_p, termination_reason="USER_CANCELED"))
            self.assertEqual(self.parse_json(proc), {})
            st = self.read_ctx_state(cid)
            self.assertEqual(st.get("last_stop_reason"), "USER_CANCELED")
            self.assertIsInstance(st.get("last_stop_step"), int)

        for reason in ("ERROR", "MAX_INVOCATIONS", "TERMINAL_CUSTOM_HOOK"):
            with self.subTest(veto=f"termination_{reason}"):
                cid = f"cid-veto-tr-{reason.lower()}"
                tr_p = self._make_clean_stop_session(cid)
                self.assertEqual(
                    self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, termination_reason=reason))),
                    {},
                )

        # (e) fullyIdle=False persists last_stop_fully_idle=False for autonomous ledger
        with self.subTest(veto="fully_idle_false_persists_telemetry"):
            cid = "cid-veto-notidle"
            tr_p = self._make_clean_stop_session(cid)
            proc = self.run_hook(self._stop_payload(cid, tr_p, fully_idle=False))
            self.assertEqual(self.parse_json(proc), {})
            st = self.read_ctx_state(cid)
            self.assertIs(st.get("last_stop_fully_idle"), False)

        # (f) Non-empty error payload
        with self.subTest(veto="non_empty_error"):
            cid = "cid-veto-err"
            tr_p = self._make_clean_stop_session(cid)
            self.assertEqual(
                self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, error="network reset"))),
                {},
            )

        # (g) ctx >= tier2
        with self.subTest(veto="ctx_at_tier2"):
            cid = "cid-veto-t2"
            tr_p = self._make_clean_stop_session(cid, ctx=430000)
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (h) Manual /handoff, outer [handoff-req:] below T2, and is_handoff_only_reply (P0-2)
        with self.subTest(veto="manual_slash_handoff_below_t2"):
            cid = "cid-veto-handoff-cmd"
            tr_p = self._make_clean_stop_session(
                cid,
                ctx=150000,
                extra_entries=[
                    {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n/handoff\n</USER_REQUEST>"},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "content": "Handoff summary ready."},
                ],
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="outer_handoff_req_below_t2"):
            cid = "cid-veto-hreq"
            tr_p = self._make_clean_stop_session(
                cid,
                ctx=150000,
                extra_entries=[
                    {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "[Session Monitor Notice] [handoff-req:hreq_deadbeef] Please hand off."},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "content": "Prepared handoff doc."},
                ],
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="handoff_only_reply"):
            cid = "cid-veto-hreply"
            tr_p = self._make_clean_stop_session(
                cid,
                ctx=150000,
                extra_entries=[
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-carbon-high",
                        "content": (
                            f"{_common.HANDOFF_PROMPT_BEGIN}\n"
                            "Read handoff doc and continue.\n"
                            f"{_common.HANDOFF_PROMPT_END}"
                        ),
                    }
                ],
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (i) Quota error / terminal error / last_canceled in transcript
        for label, extra in (
            ("terminal_error", [{"step_index": 2, "type": "ERROR_MESSAGE", "status": "ERROR", "error": "RPC failed", "content": "RPC failed"}]),
            ("quota_error", [{"step_index": 2, "type": "ERROR_MESSAGE", "status": "ERROR", "error": "Quota exhausted for model", "content": "Weekly quota exhausted"}]),
            ("last_canceled", [{"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED", "model": "gemini-4-carbon-high", "content": ""}]),
        ):
            with self.subTest(veto=label):
                cid = f"cid-veto-{label}"
                tr_p = self._make_clean_stop_session(cid, extra_entries=extra)
                self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (j) ask_question on last PLANNER_RESPONSE
        with self.subTest(veto="ask_question"):
            cid = "cid-veto-askq"
            tr_p = self._make_clean_stop_session(
                cid,
                extra_entries=[
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-carbon-high",
                        "content": "Asking user to choose.",
                        "tool_calls": [{"name": "ask_question", "args": {"questions": []}}],
                    }
                ],
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (k) Orchestrator in_plan_mode=True
        with self.subTest(veto="in_plan_mode"):
            cid = "cid-veto-plan"
            tr_p = self._make_clean_stop_session(
                cid,
                model="gemini-pro-orchestrator",
                extra_entries=[
                    {"step_index": 2, "source": "SYSTEM", "type": "GENERIC", "status": "DONE", "content": "Plan mode is on"},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-pro-orchestrator", "content": "Awaiting plan approval."},
                ],
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (l) Active Swarm workers
        with self.subTest(veto="active_swarm_workers"):
            cid = "cid-veto-swarm"
            tr_p = self._make_clean_stop_session(cid)
            self.write_members_json(
                cid,
                {
                    "coordinator": {"role": "coordinator", "conversation_id": cid, "killed": False, "phase": "WAITING"},
                    "worker-a": {"role": "worker", "conversation_id": "cid-w-a", "killed": False, "phase": "WORKING"},
                },
            )
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (m) handed_off.lock, non-leaf, revisited, active preparing lock vs EXPIRED dead-PID preparing lock
        with self.subTest(veto="handed_off_lock"):
            cid = "cid-veto-hlock"
            tr_p = self._make_clean_stop_session(cid)
            (self.conv_dir(cid) / "scratch").mkdir(parents=True, exist_ok=True)
            (self.conv_dir(cid) / "scratch" / "handed_off.lock").write_text("{}", encoding="utf-8")
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="non_leaf_descendant"):
            cid = "cid-veto-nonleaf"
            tr_p = self._make_clean_stop_session(cid)
            lineage_db.upsert_session_lineage(cid, project_id="proj-phase3", model_requested="gemini-4-carbon-high", orchestrator_enabled=False, generation=1, db_path=self.db_path)
            lineage_db.upsert_session_lineage("cid-veto-nonleaf-g2", project_id="proj-phase3", model_requested="gemini-4-carbon-high", orchestrator_enabled=False, generation=2, root_lineage_id=cid, parent_cid=cid, db_path=self.db_path)
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="revisited_session"):
            cid = "cid-veto-revisited"
            tr_p = self._make_clean_stop_session(cid)
            self.write_ctx_state(cid, {"revisited_at_step": 1})
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="active_preparing_lock"):
            cid = "cid-veto-preplock"
            tr_p = self._make_clean_stop_session(cid)
            ok, _ = lineage_db.acquire_preparing_lease(cid, "inner", "hreq_active_1", ttl_sec=120.0, db_path=self.db_path)
            self.assertTrue(ok)
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        with self.subTest(veto="expired_dead_pid_preparing_lock_does_not_block"):
            cid = "cid-allow-expired-prep"
            tr_p = self._make_clean_stop_session(cid)
            ok, _ = lineage_db.acquire_preparing_lease(cid, "inner", "hreq_dead_1", ttl_sec=60.0, db_path=self.db_path)
            self.assertTrue(ok)
            dead_pid = _get_dead_pid()
            with contextlib.closing(lineage_db.connect_db(self.db_path)) as conn:
                conn.execute(
                    "UPDATE handoff_locks SET pid = ?, lease_until = ? WHERE cid = ?",
                    (dead_pid, time.time() - 120.0, cid),
                )
                conn.commit()
            d_exp = self.parse_json(self.run_hook(self._stop_payload(cid, tr_p)))
            self.assertEqual(d_exp.get("decision"), "continue", f"Expired dead-PID lock must NOT block: {d_exp}")

        # (n) Child/subagent (rootConversationId != cid) and monitor_role.flag
        with self.subTest(veto="subagent_o1_root_cid"):
            cid = "cid-veto-child"
            tr_p = self._make_clean_stop_session(cid)
            self.assertEqual(
                self.parse_json(self.run_hook(self._stop_payload(cid, tr_p, root_cid="cid-parent-other"))),
                {},
            )

        with self.subTest(veto="monitor_role_flag"):
            cid = "cid-veto-monitor"
            tr_p = self._make_clean_stop_session(cid)
            _common.write_monitor_role_flag(cid, self.brain_root)
            self.assertEqual(self.parse_json(self.run_hook(self._stop_payload(cid, tr_p))), {})

        # (o) executionNum=None with continuationActive=True
        with self.subTest(veto="exec_num_none_and_continuation_active"):
            cid = "cid-veto-execnone"
            tr_p = self._make_clean_stop_session(cid)
            self.assertEqual(
                self.parse_json(
                    self.run_hook(self._stop_payload(cid, tr_p, execution_num=None, continuation_active=True))
                ),
                {},
            )

    def test_17_stop_hook_fail_open_malformed_and_strict_unwritable_ctx_state_p0_3(self) -> None:
        # Malformed inputs always fail-open with rc=0, empty stderr, {}
        for bad_in in ("", "{invalid json", "[1, 2]", {"hookEventName": "Stop"}):
            with self.subTest(bad_in=str(bad_in)[:24]):
                p = self.run_hook(bad_in)
                self.assertEqual(p.returncode, 0)
                self.assertEqual(p.stderr, "")
                self.assertEqual(self.parse_json(p), {})

        # Cross-platform unwritable ctx_state.json: place a directory at ctx_state.json!
        cid = "cid-stop-unwritable"
        tr_p = self._make_clean_stop_session(cid)
        blocker_dir = self.ctx_state_path(cid)
        blocker_dir.mkdir(parents=True, exist_ok=True)
        (blocker_dir / "keep").write_text("dir-sentinel", encoding="utf-8")

        proc = self.run_hook(self._stop_payload(cid, tr_p, execution_num=0, continuation_active=False))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(
            self.parse_json(proc),
            {},
            "Strict persistence failure on ctx_state.json MUST abort continue and return {}",
        )


# =============================================================================
# 4. Pillar 3 (Outer): Sentinel TASK_STALLED_IDLE & prepare-stall-nudge (Tests 18-21)
# =============================================================================


class TestPillar3OuterSentinelStall(Phase3IsolatedTestCase):
    def _setup_idle_autonomous_slot(
        self,
        *,
        slot_name: str = "slot_stall",
        cid: str = "cid-stall-1",
        idle_sec: float = 120.0,
        ctx: int = 120000,
        mode: str = "autonomous",
        items: list[dict[str, Any]] | None = None,
        extra_entries: list[dict[str, Any]] | None = None,
        slot_extra: dict[str, Any] | None = None,
        init_ledger: bool = True,
        model: str = "gemini-4-carbon-high",
    ) -> dict[str, Any]:
        ts_str = _iso_utc(-idle_sec)
        self.mock_ls.add_conversation(
            cid,
            project_id="proj-phase3",
            title=f"Session {cid}",
            run_state="RUN_STATE_IDLE",
            update_time=ts_str,
        )
        entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-(idle_sec + 100)),
                "content": "<USER_REQUEST>\nComplete all items autonomously.\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": ts_str,
                "model": model,
                "input_tokens": 20000,
                "cache_read_tokens": max(0, ctx - 20000),
                "output_tokens": 300,
                "content": "Paused mid-task.",
            },
        ]
        if extra_entries:
            entries.extend(extra_entries)
        self.write_transcript(cid, entries)
        if init_ledger:
            lineage_db.init_task_ledger(
                cid,
                goal="Outer stall supervision test",
                execution_mode=mode,
                items=items
                if items is not None
                else [
                    {"id": "T1", "title": "Implement outer check", "status": "in_progress"},
                    {"id": "T2", "title": "Verify backoff", "status": "pending"},
                ],
                db_path=self.db_path,
                handoffs_dir=self.handoffs_dir,
            )
        slot = self.make_slot(name=slot_name, cid=cid, model=model, **(slot_extra or {}))
        self.write_basic_state(slots=[slot])
        return slot

    def _run_sentinel_once(self) -> dict[str, Any]:
        proc = self.run_phase1_cli("sentinel.py", ["--state", str(self.state_path), "--once"])
        self.assertEqual(proc.returncode, 0, f"sentinel failed: {proc.stderr}\n{proc.stdout}")
        return self.parse_json(proc)

    def _stall_events(self, out: dict[str, Any]) -> list[dict[str, Any]]:
        return [e for e in out.get("events", []) if e.get("event") == "TASK_STALLED_IDLE"]

    def test_18_outer_sentinel_backoff_90_180_300_and_cap_at_3(self) -> None:
        cid = "cid-stall-backoff"
        # 60s idle -> does NOT fire (< 90s)
        self._setup_idle_autonomous_slot(cid=cid, idle_sec=60.0)
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # 95s idle -> attempt 1 fires (backoff 90s)
        self._setup_idle_autonomous_slot(cid=cid, idle_sec=95.0, init_ledger=False)
        ev1 = self._stall_events(self._run_sentinel_once())
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["next_attempt"], 1)
        self.assertEqual(ev1[0]["backoff_sec"], 90)
        self.assertEqual(ev1[0]["stall_nudges"], 0)
        self.assertEqual(ev1[0]["max_attempts"], 3)

        # After 1st nudge: 120s ago -> blocked (< 180s); 185s ago -> attempt 2 fires (backoff 180s)
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=300.0,
            init_ledger=False,
            slot_extra={
                "consecutive_stall_nudges": 1,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-120.0),
            },
        )
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=300.0,
            init_ledger=False,
            slot_extra={
                "consecutive_stall_nudges": 1,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-185.0),
            },
        )
        ev2 = self._stall_events(self._run_sentinel_once())
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0]["next_attempt"], 2)
        self.assertEqual(ev2[0]["backoff_sec"], 180)
        self.assertEqual(ev2[0]["stall_nudges"], 1)

        # After 2nd nudge: 250s ago -> blocked (< 300s); 305s ago -> attempt 3 fires (backoff 300s)
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=400.0,
            init_ledger=False,
            slot_extra={
                "consecutive_stall_nudges": 2,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-250.0),
            },
        )
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=400.0,
            init_ledger=False,
            slot_extra={
                "consecutive_stall_nudges": 2,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-305.0),
            },
        )
        ev3 = self._stall_events(self._run_sentinel_once())
        self.assertEqual(len(ev3), 1)
        self.assertEqual(ev3[0]["next_attempt"], 3)
        self.assertEqual(ev3[0]["backoff_sec"], 300)
        self.assertEqual(ev3[0]["stall_nudges"], 2)

        # After 3rd nudge: hard-capped even at 600s idle
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=600.0,
            init_ledger=False,
            slot_extra={
                "consecutive_stall_nudges": 3,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-600.0),
            },
        )
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

    def test_19_outer_stall_auto_reset_on_progress_or_human_input_not_on_nudge(self) -> None:
        cid = "cid-stall-autoreset"
        # Start capped at 3 nudges
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=120.0,
            slot_extra={
                "consecutive_stall_nudges": 3,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-120.0),
            },
        )
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (a) Monitor [stall-nudge:...] MUST NOT reset streak and MUST be filtered by extract_structured_anchors
        nudge_entries = [
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-130.0),
                "content": (
                    "<USER_REQUEST>\n"
                    "[Session Monitor · Task Stall Recovery] [stall-nudge:sn_11223344] (Attempt 3/3)\n"
                    "Please resume.\n"
                    "</USER_REQUEST>"
                ),
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-120.0),
                "model": "gemini-4-carbon-high",
                "input_tokens": 20000,
                "cache_read_tokens": 100000,
                "content": "Still idle.",
            },
        ]
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=120.0,
            init_ledger=False,
            extra_entries=nudge_entries,
            slot_extra={
                "consecutive_stall_nudges": 3,
                "last_stall_nudge_step": 1,
                "last_stall_nudge_rev": 1,
                "last_stall_nudge_at": _iso_utc(-120.0),
            },
        )
        self.assertEqual(self._stall_events(self._run_sentinel_once()), [])
        anchors = _common.extract_structured_anchors(_common.parse_transcript_entries(self.transcript_path(cid)))
        self.assertNotIn("stall-nudge:sn_11223344", anchors["rendered"])

        # (b) Ledger revision bump resets streak -> recovered_since_last_nudge=True, next_attempt=1
        lineage_db.update_task_ledger(
            cid,
            item_updates=[{"id": "T1", "status": "done"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        ev_prog = self._stall_events(self._run_sentinel_once())
        self.assertEqual(len(ev_prog), 1)
        self.assertTrue(ev_prog[0]["recovered_since_last_nudge"])
        self.assertEqual(ev_prog[0]["stall_nudges"], 0)
        self.assertEqual(ev_prog[0]["next_attempt"], 1)
        self.assertEqual(ev_prog[0]["backoff_sec"], 90)

        # (c) New genuine human USER_INPUT resets streak even when ledger rev matches last_stall_nudge_rev
        human_entries = list(nudge_entries) + [
            {
                "step_index": 4,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-130.0),
                "content": "<USER_REQUEST>\nAlso verify the Windows path edge case.\n</USER_REQUEST>",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-120.0),
                "model": "gemini-4-carbon-high",
                "input_tokens": 20000,
                "cache_read_tokens": 100000,
                "content": "Acknowledged.",
            },
        ]
        self._setup_idle_autonomous_slot(
            cid=cid,
            idle_sec=120.0,
            init_ledger=False,
            extra_entries=human_entries,
            slot_extra={
                "consecutive_stall_nudges": 3,
                "last_stall_nudge_step": 3,
                "last_stall_nudge_rev": 2,
                "last_stall_nudge_at": _iso_utc(-120.0),
            },
        )
        ev_hum = self._stall_events(self._run_sentinel_once())
        self.assertEqual(len(ev_hum), 1)
        self.assertTrue(ev_hum[0]["recovered_since_last_nudge"])
        self.assertEqual(ev_hum[0]["stall_nudges"], 0)
        self.assertEqual(ev_hum[0]["next_attempt"], 1)

    def test_20_outer_stall_vetoes_p0_1(self) -> None:
        # (a) No ledger
        with self.subTest(veto="no_ledger"):
            self._setup_idle_autonomous_slot(cid="cid-ov-noledger", idle_sec=200.0, init_ledger=False)
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (b) awaiting_user / paused / completed / all-blocked
        for label, mode, items in (
            ("awaiting_user", "awaiting_user", [{"id": "T1", "title": "Ask"}]),
            ("paused", "paused", [{"id": "T1", "title": "Hold"}]),
            ("completed", "completed", [{"id": "T1", "title": "Done", "status": "done"}]),
            ("all_blocked", "autonomous", [{"id": "T1", "title": "Blocked", "status": "blocked"}]),
        ):
            with self.subTest(veto=f"mode_{label}"):
                self._setup_idle_autonomous_slot(cid=f"cid-ov-{label}", idle_sec=200.0, mode=mode, items=items)
                self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (c) ctx >= threshold -> HANDOFF_NEEDED wins
        with self.subTest(veto="handoff_needed_wins"):
            self._setup_idle_autonomous_slot(cid="cid-ov-ctx", idle_sec=200.0, ctx=460000)
            out = self._run_sentinel_once()
            self.assertEqual(self._stall_events(out), [])
            self.assertTrue(any(e["event"] == "HANDOFF_NEEDED" for e in out["events"]))

        # (d) Terminal/quota error -> ERROR_IDLE wins
        with self.subTest(veto="error_idle_wins"):
            self._setup_idle_autonomous_slot(
                cid="cid-ov-err",
                idle_sec=200.0,
                extra_entries=[
                    {"step_index": 2, "type": "ERROR_MESSAGE", "status": "ERROR", "created_at": _iso_utc(-200.0), "error": "Weekly quota exhausted", "content": "Weekly quota exhausted"}
                ],
            )
            out = self._run_sentinel_once()
            self.assertEqual(self._stall_events(out), [])
            self.assertTrue(any(e["event"] == "ERROR_IDLE" for e in out["events"]))

        # (e) USER_CANCELED via last_canceled=True OR ctx_state.json (and expires on newer human USER_INPUT!)
        with self.subTest(veto="last_canceled_transcript"):
            self._setup_idle_autonomous_slot(
                cid="cid-ov-cancel1",
                idle_sec=200.0,
                extra_entries=[
                    {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED", "created_at": _iso_utc(-200.0), "model": "gemini-4-carbon-high", "content": ""}
                ],
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        with self.subTest(veto="user_canceled_ctx_state_and_expiry"):
            cid_c = "cid-ov-cancel2"
            self._setup_idle_autonomous_slot(cid=cid_c, idle_sec=200.0)
            self.write_ctx_state(cid_c, {"last_stop_reason": "USER_CANCELED", "last_stop_step": 1, "last_stop_ts": time.time()})
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

            # Newer human USER_INPUT arrives at step 2 -> veto expires!
            self._setup_idle_autonomous_slot(
                cid=cid_c,
                idle_sec=200.0,
                init_ledger=False,
                extra_entries=[
                    {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(-210.0), "content": "<USER_REQUEST>\nResume now please.\n</USER_REQUEST>"},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso_utc(-200.0), "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 100000, "content": "Resuming."},
                ],
            )
            self.assertEqual(len(self._stall_events(self._run_sentinel_once())), 1)

        # (f) Pending background run_command / schedule AND ctx_state last_stop_fully_idle=False (plus completion clears!)
        with self.subTest(veto="pending_bg_run_command_and_completion"):
            cid_bg = "cid-ov-bgcmd"
            bg_entries = [
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": _iso_utc(-205.0),
                    "model": "gemini-4-carbon-high",
                    "content": "Starting build in background.",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python build.py"}}],
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": _iso_utc(-200.0),
                    "content": "Command is running in the background. TaskId: bg_cmd_7788",
                },
            ]
            self._setup_idle_autonomous_slot(cid=cid_bg, idle_sec=200.0, extra_entries=bg_entries)
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

            # Completion SYSTEM_MESSAGE clears pending background task -> TASK_STALLED_IDLE fires!
            done_entries = list(bg_entries) + [
                {"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": _iso_utc(-205.0), "content": "Background task bg_cmd_7788 exited with code 0."},
                {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso_utc(-200.0), "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 100000, "content": "Noted build finished."},
            ]
            self._setup_idle_autonomous_slot(cid=cid_bg, idle_sec=200.0, init_ledger=False, extra_entries=done_entries)
            self.assertEqual(len(self._stall_events(self._run_sentinel_once())), 1)

        with self.subTest(veto="pending_schedule_and_ctx_state_not_idle"):
            cid_sc = "cid-ov-sched"
            self._setup_idle_autonomous_slot(
                cid=cid_sc,
                idle_sec=200.0,
                extra_entries=[
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": _iso_utc(-205.0),
                        "model": "gemini-4-carbon-high",
                        "content": "Setting timer.",
                        "tool_calls": [{"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "wake"}}],
                    },
                    {"step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": _iso_utc(-200.0), "content": "Scheduled timer task_id=tmr_5566"},
                ],
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

            cid_ni = "cid-ov-notidle"
            self._setup_idle_autonomous_slot(cid=cid_ni, idle_sec=200.0)
            self.write_ctx_state(cid_ni, {"last_stop_fully_idle": False, "last_stop_step": 1, "last_stop_ts": time.time()})
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (g) ask_question
        with self.subTest(veto="ask_question"):
            self._setup_idle_autonomous_slot(
                cid="cid-ov-askq",
                idle_sec=200.0,
                extra_entries=[
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": _iso_utc(-200.0),
                        "model": "gemini-4-carbon-high",
                        "content": "Waiting for user answer.",
                        "tool_calls": [{"name": "ask_question", "args": {"questions": []}}],
                    }
                ],
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (h) in_plan_mode=True
        with self.subTest(veto="in_plan_mode"):
            self._setup_idle_autonomous_slot(
                cid="cid-ov-plan",
                idle_sec=200.0,
                model="gemini-pro-orchestrator",
                extra_entries=[
                    {"step_index": 2, "source": "SYSTEM", "type": "GENERIC", "status": "DONE", "created_at": _iso_utc(-205.0), "content": "Plan mode is on"},
                    {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": _iso_utc(-200.0), "model": "gemini-pro-orchestrator", "content": "Plan ready for review."},
                ],
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (i) Active Swarm worker OR running invoke_subagent
        with self.subTest(veto="active_swarm"):
            cid_sw = "cid-ov-swarm"
            self._setup_idle_autonomous_slot(cid=cid_sw, idle_sec=200.0)
            self.write_members_json(
                cid_sw,
                {"worker-1": {"role": "worker", "conversation_id": "cid-sw-w1", "killed": False, "phase": "WORKING"}},
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        with self.subTest(veto="running_subagent"):
            cid_sub_parent = "cid-ov-subparent"
            sub_uuid = "11111111-2222-4333-8444-555555555555"
            self.mock_ls.add_conversation(sub_uuid, project_id="proj-phase3", title="Subagent", run_state="RUN_STATE_RUNNING")
            self.conv_dir(sub_uuid)
            self._setup_idle_autonomous_slot(
                cid=cid_sub_parent,
                idle_sec=200.0,
                extra_entries=[
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": _iso_utc(-205.0),
                        "model": "gemini-4-carbon-high",
                        "content": "Spawning subagent.",
                        "tool_calls": [{"name": "invoke_subagent", "args": {"name": "helper"}}],
                    },
                    {
                        "step_index": 3,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": _iso_utc(-200.0),
                        "content": f"Started subagent conversation_id: {sub_uuid}",
                    },
                ],
            )
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

        # (j) Committed leaf (SLOT_ADOPT wins) OR active preparing/created lock
        with self.subTest(veto="slot_adopt_wins"):
            cid_old, cid_new = "cid-ov-adopt-g1", "cid-ov-adopt-g2"
            self._setup_idle_autonomous_slot(cid=cid_old, idle_sec=200.0)
            self.mock_ls.add_conversation(cid_new, project_id="proj-phase3", title="Adopted G2")
            ok, _ = lineage_db.acquire_preparing_lease(cid_old, "inner", "hreq_ad1", db_path=self.db_path)
            self.assertTrue(ok)
            lineage_db.mark_lock_created(cid_old, "hreq_ad1", cid_new, db_path=self.db_path)
            lineage_db.commit_handoff(
                cid_old,
                cid_new,
                "hreq_ad1",
                generation=2,
                project_id="proj-phase3",
                model_requested="gemini-4-carbon-high",
                orchestrator_enabled=False,
                brain_root=self.brain_root,
                db_path=self.db_path,
            )
            out = self._run_sentinel_once()
            self.assertEqual(self._stall_events(out), [])
            self.assertTrue(any(e["event"] == "SLOT_ADOPT" for e in out["events"]))

        with self.subTest(veto="active_preparing_lock"):
            cid_lk = "cid-ov-lock"
            self._setup_idle_autonomous_slot(cid=cid_lk, idle_sec=200.0)
            ok, _ = lineage_db.acquire_preparing_lease(cid_lk, "inner", "hreq_lk1", ttl_sec=120.0, db_path=self.db_path)
            self.assertTrue(ok)
            self.assertEqual(self._stall_events(self._run_sentinel_once()), [])

    def test_21_prepare_stall_nudge_and_mark_en_zh_p1_5(self) -> None:
        cid = "cid-nudge-flow"
        self._setup_idle_autonomous_slot(slot_name="slot_nudge", cid=cid, idle_sec=200.0)

        # EN send_message prepare-stall-nudge
        p_en = self.run_phase1_cli(
            "handoff_helper.py",
            ["prepare-stall-nudge", "--state", str(self.state_path), "slot_nudge", "--lang", "en"],
        )
        self.assertEqual(p_en.returncode, 0, f"{p_en.stderr}\n{p_en.stdout}")
        d_en = self.parse_json(p_en)
        self.assertTrue(d_en["should_nudge"])
        self.assertEqual(d_en["attempt"], 1)
        self.assertEqual(d_en["max_attempts"], 3)
        self.assertFalse(d_en["recovered"])
        self.assertTrue(d_en["marker"].startswith("[stall-nudge:sn_"))
        self.assertIn(d_en["marker"], d_en["template_a"])
        self.assertIn(d_en["marker"], d_en["template_b"])
        self.assertNotIn("\n", d_en["template_b"])
        self.assertNotIn("\r", d_en["template_b"])
        self.assertTrue(any(m in d_en["template_a"] for m in _common._MONITOR_NUDGE_MARKERS))
        self.assertTrue(any(m in d_en["template_b"] for m in _common._MONITOR_NUDGE_MARKERS))

        # zh-CN windows_mcp -> prompt_text == single-line template_b
        p_zh = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "prepare-stall-nudge",
                "--state",
                str(self.state_path),
                "slot_nudge",
                "--delivery-mode",
                "windows_mcp",
                "--lang",
                "zh-CN",
            ],
        )
        self.assertEqual(p_zh.returncode, 0, f"{p_zh.stderr}\n{p_zh.stdout}")
        d_zh = self.parse_json(p_zh)
        self.assertEqual(d_zh["prompt_text"], d_zh["template_b"])
        self.assertNotIn("\n", d_zh["template_b"])
        self.assertNotIn("\r", d_zh["template_b"])
        self.assertIn("[会话监控 · 任务停顿恢复]", d_zh["template_b"])

        # Apply mark using returned mark_args -> updates slot WITHOUT bumping ledger revision
        p_mark1 = self.run_phase1_cli("handoff_helper.py", list(d_en["mark_args"]))
        self.assertEqual(p_mark1.returncode, 0, f"{p_mark1.stderr}\n{p_mark1.stdout}")
        state1 = json.loads(self.state_path.read_text(encoding="utf-8"))
        slot1 = state1["slots"][0]
        self.assertEqual(slot1["consecutive_stall_nudges"], 1)
        self.assertEqual(slot1["last_stall_nudge_step"], 1)
        self.assertEqual(slot1["last_stall_nudge_rev"], 1)
        self.assertTrue(slot1["last_stall_nudge_at"])
        led1 = lineage_db.get_task_ledger(cid, db_path=self.db_path, handoffs_dir=self.handoffs_dir)
        assert led1 is not None
        self.assertEqual(led1["revision"], 1, "mark --stall-nudge-step must NEVER bump ledger revision")

        # Recovery (P1-5): ledger rev bumps -> prepare-stall-nudge renders attempt=1 and puts --reset-stall-nudges BEFORE --stall-nudge-step
        lineage_db.update_task_ledger(
            cid,
            item_updates=[{"id": "T1", "status": "done"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        p_rec = self.run_phase1_cli(
            "handoff_helper.py",
            ["prepare-stall-nudge", "--state", str(self.state_path), "slot_nudge", "--lang", "en"],
        )
        self.assertEqual(p_rec.returncode, 0, f"{p_rec.stderr}\n{p_rec.stdout}")
        d_rec = self.parse_json(p_rec)
        self.assertTrue(d_rec["should_nudge"])
        self.assertTrue(d_rec["recovered"])
        self.assertEqual(d_rec["attempt"], 1)
        m_args = list(d_rec["mark_args"])
        self.assertIn("--reset-stall-nudges", m_args)
        self.assertIn("--stall-nudge-step", m_args)
        self.assertLess(m_args.index("--reset-stall-nudges"), m_args.index("--stall-nudge-step"))
        self.assertLess(
            d_rec["mark_command"].find("--reset-stall-nudges"),
            d_rec["mark_command"].find("--stall-nudge-step"),
        )

        # Executing mark with recovered mark_args resets then increments -> consecutive_stall_nudges == 1
        p_mark_rec = self.run_phase1_cli("handoff_helper.py", m_args)
        self.assertEqual(p_mark_rec.returncode, 0, f"{p_mark_rec.stderr}\n{p_mark_rec.stdout}")
        slot_rec = json.loads(self.state_path.read_text(encoding="utf-8"))["slots"][0]
        self.assertEqual(slot_rec["consecutive_stall_nudges"], 1)
        self.assertEqual(slot_rec["last_stall_nudge_rev"], 2)

        # Post-event mode change to awaiting_user -> should_nudge=False
        lineage_db.update_task_ledger(
            cid,
            execution_mode="awaiting_user",
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        p_skip = self.run_phase1_cli(
            "handoff_helper.py",
            ["prepare-stall-nudge", "--state", str(self.state_path), "slot_nudge"],
        )
        self.assertEqual(p_skip.returncode, 0)
        d_skip = self.parse_json(p_skip)
        self.assertFalse(d_skip["should_nudge"])
        self.assertTrue(d_skip.get("skip_reason"))

        # Max attempts reached -> should_nudge=False, skip_reason="max_stall_nudges_reached"
        lineage_db.update_task_ledger(
            cid,
            execution_mode="autonomous",
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        cur_led = lineage_db.get_task_ledger(cid, db_path=self.db_path, handoffs_dir=self.handoffs_dir)
        assert cur_led is not None
        st_cap = json.loads(self.state_path.read_text(encoding="utf-8"))
        st_cap["slots"][0]["consecutive_stall_nudges"] = 3
        st_cap["slots"][0]["last_stall_nudge_rev"] = cur_led["revision"]
        st_cap["slots"][0]["last_stall_nudge_step"] = 1
        self.state_path.write_text(json.dumps(st_cap, ensure_ascii=False, indent=2), encoding="utf-8")
        p_cap = self.run_phase1_cli(
            "handoff_helper.py",
            ["prepare-stall-nudge", "--state", str(self.state_path), "slot_nudge"],
        )
        self.assertEqual(p_cap.returncode, 0)
        d_cap = self.parse_json(p_cap)
        self.assertFalse(d_cap["should_nudge"])
        self.assertEqual(d_cap.get("skip_reason"), "max_stall_nudges_reached")

        # adopt & spawn both cleanly reset all stall nudge fields
        cid_g2 = "cid-nudge-g2"
        self.mock_ls.add_conversation(cid_g2, project_id="proj-phase3", title="Adopted G2")
        ok_ad, _ = lineage_db.acquire_preparing_lease(cid, "inner", "hreq_nudge_ad", db_path=self.db_path)
        self.assertTrue(ok_ad)
        lineage_db.mark_lock_created(cid, "hreq_nudge_ad", cid_g2, db_path=self.db_path)
        lineage_db.commit_handoff(
            cid,
            cid_g2,
            "hreq_nudge_ad",
            generation=2,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            brain_root=self.brain_root,
            db_path=self.db_path,
        )
        p_adopt = self.run_phase1_cli(
            "handoff_helper.py",
            ["adopt", "--state", str(self.state_path), "slot_nudge"],
        )
        self.assertEqual(p_adopt.returncode, 0, f"{p_adopt.stderr}\n{p_adopt.stdout}")
        slot_ad = json.loads(self.state_path.read_text(encoding="utf-8"))["slots"][0]
        self.assertEqual(slot_ad["conversation_id"], cid_g2)
        self.assertEqual(slot_ad["consecutive_stall_nudges"], 0)
        self.assertIsNone(slot_ad["last_stall_nudge_step"])
        self.assertIsNone(slot_ad["last_stall_nudge_at"])
        self.assertIsNone(slot_ad["last_stall_nudge_rev"])

        # Seed non-zero stall nudges again, then spawn -> must also reset all stall nudge fields
        self.write_transcript(
            cid_g2,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Task"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "content": "Done."},
            ],
        )
        p_m2 = self.run_phase1_cli(
            "handoff_helper.py",
            ["mark", "--state", str(self.state_path), "slot_nudge", "--stall-nudge-step", "1", "--stall-nudge-rev", "3"],
        )
        self.assertEqual(p_m2.returncode, 0)
        doc_sp = self.scratch_dir / "spawn_reset.md"
        self.write_handoff_doc(doc_sp, lang="en")
        pf_sp = self.scratch_dir / "spawn_prompt.txt"
        pf_sp.write_text("Continue task from handoff doc.", encoding="utf-8")
        p_sp = self.run_phase1_cli(
            "handoff_helper.py",
            ["spawn", "--state", str(self.state_path), "slot_nudge", str(pf_sp), "--handoff-doc", str(doc_sp)],
        )
        self.assertEqual(p_sp.returncode, 0, f"{p_sp.stderr}\n{p_sp.stdout}")
        slot_sp = json.loads(self.state_path.read_text(encoding="utf-8"))["slots"][0]
        self.assertEqual(slot_sp["consecutive_stall_nudges"], 0)
        self.assertIsNone(slot_sp["last_stall_nudge_step"])
        self.assertIsNone(slot_sp["last_stall_nudge_at"])
        self.assertIsNone(slot_sp["last_stall_nudge_rev"])


# =============================================================================
# 5. Pillar 4: Breakpoint Idempotency & RUNTIME_ANCHOR Budget (Tests 22-26)
# =============================================================================


class TestPillar4BreakpointAndBudget(Phase3IsolatedTestCase):
    def test_22_readonly_utf8_cjk_git_fingerprint_and_10_path_cap_p1_6(self) -> None:
        repo = self.init_git_repo("repo_cjk_demo")
        # Create 15 dirty files including a CJK filename sorting inside the top 10
        (repo / "00_测试文件.py").write_text("print('你好')\n", encoding="utf-8")
        for i in range(1, 15):
            (repo / f"file_{i:02d}.txt").write_text(f"dirty {i}\n", encoding="utf-8")

        before_status = self.run_git(repo, ["-c", "core.quotePath=false", "status", "--porcelain=v1"]).stdout
        expected_branch = self.run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        expected_head = self.run_git(repo, ["rev-parse", "--short=12", "HEAD"]).stdout.strip()

        ledger = lineage_db.init_task_ledger(
            "cid-bp-cjk",
            goal="UTF-8 fingerprint",
            items=[{"id": "T1", "title": "Check CJK", "status": "in_progress"}],
            idempotency_checks=[{"id": "chk1", "action": "Check once"}],
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        fp = _common.collect_breakpoint_fingerprint(repo, ledger=ledger, cid="cid-bp-cjk")

        self.assertTrue(fp["is_git_repo"])
        self.assertEqual(fp["git_branch"], expected_branch)
        self.assertEqual(fp["git_head"], expected_head)
        self.assertTrue(re.fullmatch(r"[0-9a-f]{7,12}", str(fp["git_head"])))
        self.assertTrue(fp["git_dirty"])
        self.assertEqual(fp["dirty_count"], 15)
        self.assertEqual(len(fp["dirty_files"]), 10)
        self.assertTrue(fp["dirty_truncated"])
        self.assertTrue(
            any("00_测试文件.py" in entry for entry in fp["dirty_files"]),
            f"Expected unescaped UTF-8 CJK filename in dirty_files: {fp['dirty_files']}",
        )
        self.assertEqual(fp["cwd_basename"], "repo_cjk_demo")
        self.assertNotIn(str(self.tmpdir), json.dumps(fp, ensure_ascii=False))
        self.assertEqual(fp["active_item_id"], "T1")
        self.assertEqual(len(fp["pending_idempotency_checks"]), 1)

        after_status = self.run_git(repo, ["-c", "core.quotePath=false", "status", "--porcelain=v1"]).stdout
        self.assertEqual(before_status, after_status, "collect_breakpoint_fingerprint must be strictly read-only")

    def test_23_non_git_directory_graceful_fallback(self) -> None:
        plain = self.tmpdir / "plain_nongit_dir"
        plain.mkdir(parents=True, exist_ok=True)
        fp = _common.collect_breakpoint_fingerprint(plain)
        self.assertFalse(fp["is_git_repo"])
        self.assertEqual(fp["cwd_basename"], "plain_nongit_dir")
        self.assertEqual(fp["dirty_files"], [])
        self.assertEqual(fp["dirty_count"], 0)
        self.assertFalse(fp["git_dirty"])

        missing = self.tmpdir / "does_not_exist_dir"
        fp_missing = _common.collect_breakpoint_fingerprint(missing)
        self.assertFalse(fp_missing["is_git_repo"])
        self.assertEqual(fp_missing.get("git_error"), "cwd_not_found")

    def test_24_task_ledger_verify_drift_detection_and_readonly_safety_p1_6(self) -> None:
        repo = self.init_git_repo("repo_drift_test")
        for i in range(1, 11):
            (repo / f"a_{i:02d}.txt").write_text(f"v1 {i}\n", encoding="utf-8")

        sentinel_marker = repo / "SHOULD_NEVER_BE_CREATED.txt"
        p_init = self.run_plugin_cli(
            "task_ledger.py",
            [
                "init",
                "--cid",
                "cid-drift-1",
                "--goal",
                "Verify drift detection",
                "--item",
                "T1:Apply patch",
                "--idempotency-check",
                json.dumps(
                    {
                        "id": "chk_readonly",
                        "action": "Never execute shell commands during verify",
                        "check_cmd": f'python -c "open({str(sentinel_marker)!r}, \'w\').write(\'bad\')"',
                        "expected": "file absent",
                    }
                ),
                "--capture-breakpoint",
                "--cwd",
                str(repo),
            ],
        )
        self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")

        # Initial verify: zero drift
        p_v0 = self.run_plugin_cli("task_ledger.py", ["verify", "--cid", "cid-drift-1", "--cwd", str(repo)])
        self.assertEqual(p_v0.returncode, 0, f"{p_v0.stderr}\n{p_v0.stdout}")
        v0 = self.parse_json(p_v0)
        self.assertFalse(v0["drift"]["has_drift"])
        self.assertFalse(v0["drift"]["dirty_count_changed"])
        self.assertFalse(v0["drift"]["git_head_changed"])

        # Add an 11th dirty file sorting AFTER a_01..a_10 -> top-10 list identical, dirty_count changes 10 -> 11!
        (repo / "z_11_extra.txt").write_text("past truncation cap\n", encoding="utf-8")
        p_v1 = self.run_plugin_cli("task_ledger.py", ["verify", "--cid", "cid-drift-1", "--cwd", str(repo)])
        self.assertEqual(p_v1.returncode, 0)
        v1 = self.parse_json(p_v1)
        self.assertTrue(v1["drift"]["dirty_count_changed"])
        self.assertTrue(v1["drift"]["has_drift"])

        # Modify README.txt and commit -> git_head_changed=True + check-path verification
        (repo / "README.txt").write_text("updated commit\n", encoding="utf-8")
        self.assertEqual(self.run_git(repo, ["add", "README.txt"]).returncode, 0)
        self.assertEqual(self.run_git(repo, ["commit", "-m", "second"]).returncode, 0)

        p_v2 = self.run_plugin_cli(
            "task_ledger.py",
            [
                "verify",
                "--cid",
                "cid-drift-1",
                "--cwd",
                str(repo),
                "--check-path",
                str(repo / "README.txt"),
                "--check-path",
                str(repo / "nonexistent.txt"),
            ],
        )
        self.assertEqual(p_v2.returncode, 0, f"{p_v2.stderr}\n{p_v2.stdout}")
        v2 = self.parse_json(p_v2)
        self.assertTrue(v2["drift"]["git_head_changed"])
        self.assertTrue(v2["drift"]["has_drift"])
        self.assertEqual(len(v2["pending_idempotency_checks"]), 1)
        self.assertEqual(v2["pending_idempotency_checks"][0]["id"], "chk_readonly")
        self.assertEqual(len(v2["unfinished_items"]), 1)
        self.assertTrue(v2.get("recommended_step0_actions"))
        self.assertFalse(sentinel_marker.exists(), "verify MUST NEVER execute check_cmd from ledger JSON")

    def test_25_outer_build_prompt_cross_project_cwd_safety_and_shell_portable_step0_p1_4(self) -> None:
        ws_repo = self.init_git_repo("workspace_target_repo")
        (ws_repo / "ws_feature.py").write_text("x = 1\n", encoding="utf-8")

        mon_repo = self.init_git_repo("unrelated_monitor_repo")
        (mon_repo / "monitor_private.py").write_text("y = 2\n", encoding="utf-8")

        cid = "cid-cross-cwd"
        self.mock_ls.add_conversation(cid, project_id="proj-phase3", title="Cross-Project Slot")
        self.write_transcript(
            cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "Ship workspace feature."},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "content": "Ready to roll over."},
            ],
        )
        # Capture workspace breakpoint in task ledger
        p_init = self.run_plugin_cli(
            "task_ledger.py",
            [
                "init",
                "--cid",
                cid,
                "--goal",
                "Cross-project safety",
                "--item",
                "T1:Implement ws_feature",
                "--idempotency-check",
                json.dumps({"id": "chk_ws", "action": "Verify ws_feature.py"}),
                "--capture-breakpoint",
                "--cwd",
                str(ws_repo),
            ],
        )
        self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")

        self.write_basic_state(slots=[self.make_slot(name="slot_ws", cid=cid)])
        doc = self.scratch_dir / "cross_cwd.md"
        self.write_handoff_doc(doc, lang="en")
        prompt_file = self.scratch_dir / "cross_cwd_prompt.txt"

        # Run build-prompt from unrelated_monitor_repo WITHOUT --cwd!
        p_build = self.run_phase1_cli(
            "handoff_helper.py",
            [
                "build-prompt",
                "--state",
                str(self.state_path),
                "slot_ws",
                "--out",
                str(prompt_file),
                "--handoff-doc",
                str(doc),
                "--lang",
                "en",
            ],
            cwd=mon_repo,
        )
        self.assertEqual(p_build.returncode, 0, f"{p_build.stderr}\n{p_build.stdout}")
        built = prompt_file.read_text(encoding="utf-8")
        self.assertIn("workspace_target_repo", built)
        self.assertIn("ws_feature.py", built)
        self.assertNotIn("unrelated_monitor_repo", built)
        self.assertNotIn("monitor_private.py", built)

        # Stored ledger breakpoint must remain workspace_target_repo
        stored = lineage_db.get_task_ledger(cid, db_path=self.db_path, handoffs_dir=self.handoffs_dir)
        assert stored is not None
        self.assertEqual(stored["breakpoint"]["cwd_basename"], "workspace_target_repo")

        # Shell-portable Step-0 clause uses --root-lineage-id "<cid>", zero $env:
        self.assertIn("[Step-0 Pre-Mutation Verification]", built)
        self.assertIn(f'--root-lineage-id "{cid}"', built)
        self.assertNotIn("$env:", built)

    def test_26_runtime_anchor_4000_stress_tight_clamp_and_gen2_gen3_zero_leakage_p0_4_p1_6(self) -> None:
        # Part A: 4,000-char stress test
        gen0_text = "GEN0_CORE_RULE: Always keep stdlib-only and 512K defaults. " + ("G" * 2450)
        recent = [
            {"step_index": 5, "text": "DIRECTIVE_OLD: " + ("D" * 1500)},
            {"step_index": 9, "text": "DIRECTIVE_NEW: " + ("N" * 1500)},
        ]
        items = [{"id": f"T{i}", "title": f"Implement subsystem component {i} with full verification", "status": "in_progress" if i == 1 else "pending"} for i in range(1, 11)]
        checks = [{"id": f"chk{i}", "action": f"Verify idempotent side effect number {i}", "status": "pending"} for i in range(1, 6)]
        ledger = lineage_db.init_task_ledger(
            "cid-stress-anchor",
            goal="Stress test RUNTIME_ANCHOR priority budgeting across all 5 tiers",
            items=items,
            idempotency_checks=checks,
            db_path=self.db_path,
            handoffs_dir=self.handoffs_dir,
        )
        bp = {
            "cwd_basename": "stress-repo",
            "is_git_repo": True,
            "git_branch": "main",
            "git_head": "abcdef123456",
            "git_dirty": True,
            "dirty_count": 10,
            "dirty_files": [f"M path/to/component_{i:02d}.py" for i in range(1, 11)],
            "active_item_id": "T1",
            "active_item_title": items[0]["title"],
            "active_item_status": "in_progress",
            "pending_idempotency_checks": checks,
        }
        headers = [
            _common.RUNTIME_ANCHOR_BEGIN,
            "- Lineage Root: `cid-stress-anchor` (Gen 2)",
            "- Handoff Doc: `C:\\Users\\demo\\workspace\\handoffs\\cid-stress-anchor\\gen1.md`",
        ]
        block = _common.render_runtime_anchor_block(
            header_lines=headers,
            root_anchor=gen0_text,
            recent_directives=recent,
            ledger=ledger,
            breakpoint_fp=bp,
            task_ledger_cli_path="C:\\Users\\demo\\plugins\\agy-context-handoff\\scripts\\task_ledger.py",
            hard_cap=4000,
            lang="en",
        )
        self.assertLessEqual(len(block), 4000)
        self.assertTrue(block.startswith(_common.RUNTIME_ANCHOR_BEGIN))
        self.assertTrue(block.endswith(_common.RUNTIME_ANCHOR_END))
        self.assertIn("### Task Ledger Snapshot", block)
        self.assertIn("### Breakpoint & Idempotency", block)
        self.assertIn("### Gen-0 Root Anchor", block)

        # Part B: Extreme tight hard_cap=600 with very long header paths
        long_headers = [
            _common.RUNTIME_ANCHOR_BEGIN,
            f"- PathA: `C:\\Users\\demo\\{'deep_nested_dir\\' * 18}gen1.md`",
            f"- PathB: `C:\\Users\\demo\\{'another_long_dir\\' * 18}lineage.sqlite`",
        ]
        tight = _common.render_runtime_anchor_block(
            header_lines=long_headers,
            root_anchor=gen0_text,
            recent_directives=recent,
            ledger=ledger,
            breakpoint_fp=bp,
            hard_cap=600,
            lang="en",
        )
        self.assertLessEqual(len(tight), 600)
        self.assertTrue(tight.startswith(_common.RUNTIME_ANCHOR_BEGIN))
        self.assertTrue(tight.endswith(_common.RUNTIME_ANCHOR_END))

        # Part C: Gen-2 -> Gen-3 zero-leakage via _EMBEDDED_GEN0_RE (P0-4)
        clean_gen0 = "GEN0_ONLY_SENTINEL: Never touch ~/.gemini during tests and preserve 512K window."
        gen2_anchor = _common.render_runtime_anchor_block(
            header_lines=headers,
            root_anchor=clean_gen0,
            recent_directives=[],
            ledger=ledger,
            breakpoint_fp=bp,
            hard_cap=4000,
            lang="en",
        )
        p0_banner = _common.render_p0_pending_banner(
            {
                "pending": True,
                "step_index": 12,
                "intent_kind": "question",
                "text": "LEAK_GUARD_P0: Must we never edit config.json?",
            },
            lang="en",
        )
        contract_prompt, _ = _common.reconcile_execution_contract(
            "Read gen1.md and execute immediately. Must never stall.", ledger, lang="en"
        )
        step0_clause = _common.render_step0_verification_clause(
            root_lineage_id="cid-stress-anchor",
            task_ledger_cli_path="task_ledger.py",
            lang="en",
        )
        gen2_step0_full = "\n\n".join([str(p0_banner), contract_prompt, step0_clause, gen2_anchor])

        gen3_anchors = _common.extract_structured_anchors(
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": f"<USER_REQUEST>\n{gen2_step0_full}\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "Completed Gen 2 items.",
                },
            ]
        )
        self.assertEqual(gen3_anchors["root_anchor"], clean_gen0)
        self.assertEqual(gen3_anchors["recent_directives"], [])
        self.assertNotIn("LEAK_GUARD_P0", gen3_anchors["rendered"])
        self.assertNotIn("AUTHORITATIVE EXECUTION CONTRACT", gen3_anchors["rendered"])


# =============================================================================
# 6. Full Cross-Generation Bilingual E2E (Test 27)
# =============================================================================


class TestPhase3BilingualAndE2E(Phase3IsolatedTestCase):
    def test_27_full_cross_generation_e2e_gen1_gen2_gen3_en_and_zh(self) -> None:
        for lang in ("en", "zh-CN"):
            with self.subTest(lang=lang):
                is_zh = lang == "zh-CN"
                tag = "zh" if is_zh else "en"
                repo = self.init_git_repo(f"e2e_repo_{tag}")
                (repo / f"work_{tag}.py").write_text("val = 1\n", encoding="utf-8")

                g1 = f"cid-e2e-{tag}-g1"
                self.mock_ls.add_conversation(g1, project_id="proj-phase3", title=f"E2E {tag}", pinned=True)

                # 1. Init autonomous Task Ledger in Gen 1 with breakpoint + idempotency check
                p_init = self.run_plugin_cli(
                    "task_ledger.py",
                    [
                        "init",
                        "--cid",
                        g1,
                        "--goal",
                        "完成跨代端到端闭环" if is_zh else "Complete cross-generation E2E loop",
                        "--item",
                        "T1:Build feature",
                        "--item",
                        "T2:Verify release",
                        "--idempotency-check",
                        json.dumps({"id": "chk_e2e", "action": "Verify single deployment"}),
                        "--capture-breakpoint",
                        "--cwd",
                        str(repo),
                        "--lang",
                        lang,
                    ],
                )
                self.assertEqual(p_init.returncode, 0, f"{p_init.stderr}\n{p_init.stdout}")

                # Register slot in outer monitor-state.json
                self.write_basic_state(slots=[self.make_slot(name=f"slot_{tag}", cid=g1)])

                # 2. Gen 1 reaches T2 with an unanswered user question
                gen0_directive = (
                    "GEN0_E2E_ANCHOR: 严禁破坏 512K 默认阈值且仅用标准库。"
                    if is_zh
                    else "GEN0_E2E_ANCHOR: Keep 512K defaults and pure Python stdlib only."
                )
                user_q = (
                    "换窗前确认一下：512K 默认阈值会保持不变吗？"
                    if is_zh
                    else "Before rolling over, will the 512K default threshold remain unchanged?"
                )
                tr_g1 = self.write_transcript(
                    g1,
                    [
                        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(-400), "content": f"<USER_REQUEST>\n{gen0_directive}\n</USER_REQUEST>"},
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": _iso_utc(-100),
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 20000,
                            "cache_read_tokens": 412000,
                            "output_tokens": 500,
                            "content": "Context approaching T2.",
                        },
                        {"step_index": 10, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(-20), "content": f"<USER_REQUEST>\n{user_q}\n</USER_REQUEST>"},
                    ],
                    pad_to_bytes=210000,
                )

                # PreInvocation injects T2 + Answer-First clause in target lang
                p_pre = self.run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": g1,
                        "rootConversationId": g1,
                        "artifactDirectoryPath": str(self.conv_dir(g1)),
                        "transcriptPath": str(tr_g1),
                        "invocationNum": 0,
                        "initialNumSteps": 11,
                    },
                    extra_env={"AGY_CTX_LANG": lang},
                )
                self.assertEqual(p_pre.returncode, 0)
                pre_msg = self.parse_json(p_pre)["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("【优先回应 / 问题保留提醒" if is_zh else "[Answer-First / Question-Preservation Notice", pre_msg)

                # 3. Gen 1 -> Gen 2 inner rollover via agy_new_context.py with conflicting standby custom prompt
                standby_custom = (
                    "请读完交接文档后先汇报就绪并等待用户确认。"
                    if is_zh
                    else "Read handoff doc, report ready, and wait for user confirmation."
                )
                doc_g1 = self.scratch_dir / f"e2e_{tag}_gen1.md"
                self.write_handoff_doc(
                    doc_g1,
                    content=_sample_six_section_handoff_md(
                        lang=lang,
                        extra_body=f"\n{_common.HANDOFF_PROMPT_BEGIN}\n{standby_custom}\n{_common.HANDOFF_PROMPT_END}\n",
                    ),
                )
                self.mock_ls.reset_calls()
                p_roll1 = self.run_plugin_cli(
                    "agy_new_context.py",
                    ["--doc", str(doc_g1), "--cid", g1, "--cwd", str(repo), "--lang", lang],
                )
                self.assertEqual(p_roll1.returncode, 0, f"{p_roll1.stderr}\n{p_roll1.stdout}")
                r1 = self.parse_json(p_roll1)
                g2 = r1["new_cid"]
                g2_prompt = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]

                expected_p0 = _common.P0_UNANSWERED_HEADER_ZH if is_zh else _common.P0_UNANSWERED_HEADER_EN
                expected_contract = "[权威执行契约 · mode=autonomous]" if is_zh else "[AUTHORITATIVE EXECUTION CONTRACT · mode=autonomous]"
                expected_step0 = "[Step-0 写前幂等核验]" if is_zh else "[Step-0 Pre-Mutation Verification]"
                self.assertTrue(g2_prompt.startswith(expected_p0))
                self.assertIn(user_q, g2_prompt)
                self.assertIn(expected_contract, g2_prompt)
                self.assertLess(g2_prompt.find(expected_p0), g2_prompt.find(expected_contract))
                self.assertLess(g2_prompt.find(expected_contract), g2_prompt.find(standby_custom))
                self.assertIn(expected_step0, g2_prompt)
                self.assertIn(f'--root-lineage-id "{g1}"', g2_prompt)
                self.assertNotIn("$env:", g2_prompt)

                # Extract RUNTIME_ANCHOR block and assert <= 4000 chars
                a_start = g2_prompt.index(_common.RUNTIME_ANCHOR_BEGIN)
                a_end = g2_prompt.index(_common.RUNTIME_ANCHOR_END) + len(_common.RUNTIME_ANCHOR_END)
                self.assertLessEqual(a_end - a_start, 4000)

                # YAML frontmatter carries task_ledger_path & execution_mode
                doc_g1_text = doc_g1.read_text(encoding="utf-8")
                self.assertIn("task_ledger_path:", doc_g1_text)
                self.assertIn("execution_mode: autonomous", doc_g1_text)

                # PostInvocation emits clean jump card (zero errorMessage)
                p_post = self.run_hook(
                    {
                        "hookEventName": "PostInvocation",
                        "conversationId": g1,
                        "artifactDirectoryPath": str(self.conv_dir(g1)),
                        "transcriptPath": str(tr_g1),
                    },
                    extra_env={"AGY_CTX_LANG": lang},
                )
                post_out = self.parse_json(p_post)
                self.assertEqual(post_out.get("terminationBehavior"), "terminate")
                self.assertNotIn("errorMessage", post_out)
                self.assertTrue(post_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

                # 4. Outer sentinel --auto-adopt adopts Gen 2 cleanly
                p_adopt = self.run_phase1_cli(
                    "sentinel.py",
                    ["--state", str(self.state_path), "--once", "--auto-adopt"],
                )
                self.assertEqual(p_adopt.returncode, 0, f"{p_adopt.stderr}\n{p_adopt.stdout}")
                adopt_out = self.parse_json(p_adopt)
                self.assertTrue(any(e["event"] == "SLOT_ADOPT" for e in adopt_out["events"]))
                st_after = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.assertEqual(st_after["slots"][0]["conversation_id"], g2)
                self.assertEqual(st_after["slots"][0]["consecutive_stall_nudges"], 0)

                # Gen 2 runs task_ledger.py verify + Stop hook anti-stall
                p_ver = self.run_plugin_cli(
                    "task_ledger.py",
                    ["verify", "--root-lineage-id", g1, "--cwd", str(repo), "--lang", lang],
                )
                self.assertEqual(p_ver.returncode, 0, f"{p_ver.stderr}\n{p_ver.stdout}")
                v_out = self.parse_json(p_ver)
                self.assertFalse(v_out["drift"]["has_drift"])
                self.assertEqual(len(v_out["pending_idempotency_checks"]), 1)

                tr_g2 = self.write_transcript(
                    g2,
                    [
                        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(-60), "content": f"<USER_REQUEST>\n{g2_prompt}\n</USER_REQUEST>"},
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": _iso_utc(-20),
                            "model": "gemini-4-carbon-high",
                            "input_tokens": 20000,
                            "cache_read_tokens": 260000,
                            "output_tokens": 400,
                            "content": "Answered user question and verified workspace.",
                        },
                    ],
                )
                p_stop_g2 = self.run_hook(
                    {
                        "hookEventName": "Stop",
                        "conversationId": g2,
                        "rootConversationId": g2,
                        "artifactDirectoryPath": str(self.conv_dir(g2)),
                        "transcriptPath": str(tr_g2),
                        "terminationReason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "error": "",
                        "executionNum": 0,
                        "continuationActive": False,
                    },
                    extra_env={"AGY_CTX_LANG": lang},
                )
                d_stop_g2 = self.parse_json(p_stop_g2)
                self.assertEqual(d_stop_g2.get("decision"), "continue")
                self.assertIn("防停顿续推" if is_zh else "Anti-Stall Guard", d_stop_g2.get("reason", ""))

                # Complete T1 in Gen 2, then roll over Gen 2 -> Gen 3
                self.assertEqual(
                    self.run_plugin_cli("task_ledger.py", ["update", "--cid", g2, "--set-status", "T1=done"]).returncode,
                    0,
                )
                doc_g2 = self.scratch_dir / f"e2e_{tag}_gen2.md"
                self.write_handoff_doc(doc_g2, lang=lang)
                self.mock_ls.reset_calls()
                p_roll2 = self.run_plugin_cli(
                    "agy_new_context.py",
                    ["--doc", str(doc_g2), "--cid", g2, "--cwd", str(repo), "--lang", lang],
                )
                self.assertEqual(p_roll2.returncode, 0, f"{p_roll2.stderr}\n{p_roll2.stdout}")
                g3 = self.parse_json(p_roll2)["new_cid"]
                g3_prompt = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]

                # Gen 3 must NOT leak stale Gen-1 P0 banner, and MUST preserve Gen-0 anchor!
                self.assertNotIn(expected_p0, g3_prompt)
                self.assertIn("GEN0_E2E_ANCHOR", g3_prompt)

                # 5. Gen 3 completion gate: blocked while T2 pending -> passes after T2=done -> Stop hook returns {}
                p_gate_blk = self.run_plugin_cli(
                    "task_ledger.py",
                    ["update", "--cid", g3, "--mode", "completed"],
                )
                self.assertEqual(p_gate_blk.returncode, 2)
                self.assertEqual(self.parse_json(p_gate_blk)["reason"], "completion_gate_blocked")

                p_gate_ok = self.run_plugin_cli(
                    "task_ledger.py",
                    ["update", "--cid", g3, "--set-status", "T2=done", "--mode", "completed"],
                )
                self.assertEqual(p_gate_ok.returncode, 0, f"{p_gate_ok.stderr}\n{p_gate_ok.stdout}")
                self.assertEqual(self.parse_json(p_gate_ok)["ledger"]["execution_mode"], "completed")

                tr_g3 = self.write_transcript(
                    g3,
                    [
                        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": f"<USER_REQUEST>\n{g3_prompt}\n</USER_REQUEST>"},
                        {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "content": "All items complete."},
                    ],
                )
                p_stop_g3 = self.run_hook(
                    {
                        "hookEventName": "Stop",
                        "conversationId": g3,
                        "rootConversationId": g3,
                        "artifactDirectoryPath": str(self.conv_dir(g3)),
                        "transcriptPath": str(tr_g3),
                        "terminationReason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "error": "",
                        "executionNum": 0,
                        "continuationActive": False,
                    },
                    extra_env={"AGY_CTX_LANG": lang},
                )
                self.assertEqual(self.parse_json(p_stop_g3), {})


# =============================================================================
# 7. Phase 3 / V2.3: search_lineage.py Long-Horizon Retrieval Enhancements
# =============================================================================


class TestSearchLineageV23Enhancements(Phase3IsolatedTestCase):
    """Isolated tests covering all 4 V2.3 search_lineage.py enhancements and CLI edge cases."""

    def _assert_rc2_json_error(
        self,
        args: list[str],
        expected_error: str | None = None,
    ) -> dict[str, Any]:
        proc = self.run_plugin_cli("search_lineage.py", args)
        self.assertEqual(
            proc.returncode,
            2,
            f"Expected rc=2 for {args}, got rc={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        raw_err = (proc.stderr or "").strip()
        self.assertTrue(raw_err, f"Expected JSON error on stderr for {args}, got empty stderr")
        err_obj = json.loads(raw_err)
        self.assertIn("error", err_obj)
        if expected_error is not None:
            self.assertEqual(err_obj["error"], expected_error)
        return err_obj

    def _seed_v23_3gen_lineage(self) -> tuple[str, str, str, pathlib.Path, pathlib.Path]:
        g1, g2, g3 = "cid-v23-ord-g1", "cid-v23-ord-g2", "cid-v23-ord-g3"
        doc_g1 = self.handoffs_dir / g1 / "gen1.md"
        doc_g2 = self.handoffs_dir / g1 / "gen2.md"

        self.write_handoff_doc(
            doc_g1,
            content=(
                "# Handoff Document Gen 1\n\n"
                "## 1. Issues Encountered and Resolutions\n"
                "- Gen1 doc note without marker.\n\n"
                "## 2. Approaches Considered and Decisions\n"
                "- Selected ORDER_PAGE_MARKER and DOC_ONLY_DEDUP_TOKEN_G1 and SHARED_SCOPE_MARKER.\n"
            ),
        )
        self.write_handoff_doc(
            doc_g2,
            content=(
                "# Handoff Document Gen 2\n\n"
                "## 4. Current Progress\n"
                "- Completed stage two.\n\n"
                "## 6. Hard-to-Reconstruct Details\n"
                "- Preserved ORDER_PAGE_MARKER and DOC_ONLY_DEDUP_TOKEN_G2 and SHARED_SCOPE_MARKER.\n"
            ),
        )

        # Store non-canonical dot-segment doc path in SQLite for g1 to test path.resolve() dedup
        non_canonical_doc_g1 = self.handoffs_dir / g1 / "." / "gen1.md"
        lineage_db.upsert_session_lineage(
            g1,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            generation=1,
            db_path=self.db_path,
        )
        lineage_db.acquire_preparing_lease(g1, "inner", "hreq_v23_12", db_path=self.db_path)
        lineage_db.mark_lock_created(g1, "hreq_v23_12", g2, db_path=self.db_path)
        lineage_db.commit_handoff(
            g1,
            g2,
            "hreq_v23_12",
            generation=2,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            handoff_doc_path=str(non_canonical_doc_g1),
            db_path=self.db_path,
        )

        lineage_db.acquire_preparing_lease(g2, "inner", "hreq_v23_23", db_path=self.db_path)
        lineage_db.mark_lock_created(g2, "hreq_v23_23", g3, db_path=self.db_path)
        lineage_db.commit_handoff(
            g2,
            g3,
            "hreq_v23_23",
            generation=3,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            handoff_doc_path=str(doc_g2),
            db_path=self.db_path,
        )

        # Inject YAML frontmatter into doc_g2 pointing to canonical doc_g1 and non-canonical doc_g2
        anc = lineage_db.get_lineage_ancestors(g3, db_path=self.db_path, brain_root=self.brain_root)
        anc_for_yaml = [dict(a) for a in anc[:2]]
        anc_for_yaml[0]["doc"] = str(doc_g1)
        anc_for_yaml[1]["doc"] = str(self.handoffs_dir / g1 / "." / "gen2.md")
        _common.inject_handoff_metadata_and_ancestors(
            doc_g2,
            {
                "root_lineage_id": g1,
                "from_cid": g2,
                "generation": 2,
                "frontmatter_only_note": "FRONTMATTER_ONLY_POISON_TOKEN",
            },
            anc_for_yaml,
        )

        self.write_transcript(
            g1,
            [],
            full_entries=[
                {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-900), "content": "G1 step0 ORDER_PAGE_MARKER"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-890),
                    "content": "G1 step1 running check",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo g1"}}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-880),
                    "content": "G1 step2 ORDER_PAGE_MARKER and SHARED_SCOPE_MARKER",
                },
            ],
        )
        self.write_transcript(
            g2,
            [],
            full_entries=[
                {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-500), "content": "G2 step0 ORDER_PAGE_MARKER"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-490),
                    "content": "G2 step1 ORDER_PAGE_MARKER and SHARED_SCOPE_MARKER",
                },
            ],
        )
        self.write_transcript(
            g3,
            [],
            full_entries=[
                {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-100), "content": "G3 step0 ORDER_PAGE_MARKER"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-90), "content": "G3 step1 ORDER_PAGE_MARKER"},
            ],
        )
        return g1, g2, g3, doc_g1, doc_g2

    def test_v23_01_ordering_gen_filter_and_offset_pagination(self) -> None:
        g1, g2, g3, _, _ = self._seed_v23_3gen_lineage()

        # 1. Default recent-first vs --oldest-first
        p_recent = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER"],
        )
        self.assertEqual(p_recent.returncode, 0, p_recent.stderr)
        res_recent = self.parse_json(p_recent)
        for key in (
            "query",
            "order",
            "offset",
            "scope",
            "ancestors_scanned",
            "docs_scanned",
            "children_scanned",
            "total_hits",
            "truncated",
            "hits",
        ):
            self.assertIn(key, res_recent)

        self.assertEqual(res_recent["order"], "recent-first")
        self.assertEqual(res_recent["offset"], 0)
        self.assertEqual([a["generation"] for a in res_recent["ancestors_scanned"]], [1, 2, 3])
        self.assertEqual([a["cid"] for a in res_recent["ancestors_scanned"]], [g1, g2, g3])
        self.assertEqual(res_recent["total_hits"], 8)
        self.assertFalse(res_recent["truncated"])

        recent_hits = res_recent["hits"]
        self.assertEqual([h["generation"] for h in recent_hits], [3, 3, 2, 2, 2, 1, 1, 1])
        # Within Gen 3 (no gen3.md): reverse transcript step order [1, 0]
        self.assertEqual([h["step_index"] for h in recent_hits[0:2]], [1, 0])
        # Within Gen 2: HANDOFF_DOC first, then reverse transcript step order [1, 0]
        self.assertEqual([h["type"] for h in recent_hits[2:5]], ["HANDOFF_DOC", "PLANNER_RESPONSE", "USER_INPUT"])
        self.assertEqual([h["step_index"] for h in recent_hits[2:5]], [None, 1, 0])
        # Within Gen 1: HANDOFF_DOC first, then reverse transcript step order [2, 0]
        self.assertEqual([h["type"] for h in recent_hits[5:8]], ["HANDOFF_DOC", "GENERIC", "USER_INPUT"])
        self.assertEqual([h["step_index"] for h in recent_hits[5:8]], [None, 2, 0])

        p_oldest = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--oldest-first"],
        )
        self.assertEqual(p_oldest.returncode, 0, p_oldest.stderr)
        res_oldest = self.parse_json(p_oldest)
        self.assertEqual(res_oldest["order"], "oldest-first")
        self.assertEqual([a["generation"] for a in res_oldest["ancestors_scanned"]], [1, 2, 3])
        oldest_hits = res_oldest["hits"]
        self.assertEqual([h["generation"] for h in oldest_hits], [1, 1, 1, 2, 2, 2, 3, 3])
        # Within Gen 1: forward transcript steps [0, 2], then HANDOFF_DOC
        self.assertEqual([h["step_index"] for h in oldest_hits[0:3]], [0, 2, None])
        self.assertEqual(oldest_hits[2]["type"], "HANDOFF_DOC")
        # Within Gen 2: forward transcript steps [0, 1], then HANDOFF_DOC
        self.assertEqual([h["step_index"] for h in oldest_hits[3:6]], [0, 1, None])
        self.assertEqual(oldest_hits[5]["type"], "HANDOFF_DOC")
        # Within Gen 3: forward transcript steps [0, 1]
        self.assertEqual([h["step_index"] for h in oldest_hits[6:8]], [0, 1])

        # 2. --gen filter (2, 2-3, 1,3) keeping ancestors_scanned ascending + invalid specs -> rc=2 JSON
        for gen_spec, expected_gens, expected_count in (
            ("2", [2, 2, 2], 3),
            ("2-3", [3, 3, 2, 2, 2], 5),
            ("1,3", [3, 3, 1, 1, 1], 5),
        ):
            with self.subTest(gen_spec=gen_spec):
                p_gen = self.run_plugin_cli(
                    "search_lineage.py",
                    ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--gen", gen_spec],
                )
                self.assertEqual(p_gen.returncode, 0, p_gen.stderr)
                res_gen = self.parse_json(p_gen)
                anc_gens = [a["generation"] for a in res_gen["ancestors_scanned"]]
                self.assertEqual(anc_gens, sorted(anc_gens), "ancestors_scanned must remain ascending by generation")
                self.assertEqual(res_gen["total_hits"], expected_count)
                self.assertEqual([h["generation"] for h in res_gen["hits"]], expected_gens)

        for bad_gen in ("0", "3-1", "bad"):
            with self.subTest(bad_gen=bad_gen):
                self._assert_rc2_json_error(
                    ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--gen", bad_gen],
                    expected_error="invalid_gen_filter",
                )

        # 3. --offset pagination (--max-hits 2 --offset 0, --offset 2, --offset 50, --offset -1)
        p_page0 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--max-hits", "2", "--offset", "0"],
        )
        self.assertEqual(p_page0.returncode, 0, p_page0.stderr)
        res_page0 = self.parse_json(p_page0)
        self.assertEqual(res_page0["offset"], 0)
        self.assertEqual(res_page0["total_hits"], 8)
        self.assertTrue(res_page0["truncated"])
        self.assertEqual(res_page0["hits"], recent_hits[0:2])
        self.assertEqual([a["generation"] for a in res_page0["ancestors_scanned"]], [1, 2, 3])

        p_page2 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--max-hits", "2", "--offset", "2"],
        )
        self.assertEqual(p_page2.returncode, 0, p_page2.stderr)
        res_page2 = self.parse_json(p_page2)
        self.assertEqual(res_page2["offset"], 2)
        self.assertEqual(res_page2["total_hits"], 8)
        self.assertTrue(res_page2["truncated"])
        self.assertEqual(res_page2["hits"], recent_hits[2:4])

        p_page_end = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--max-hits", "2", "--offset", "6"],
        )
        res_page_end = self.parse_json(p_page_end)
        self.assertFalse(res_page_end["truncated"])
        self.assertEqual(res_page_end["hits"], recent_hits[6:8])

        p_page50 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--max-hits", "2", "--offset", "50"],
        )
        self.assertEqual(p_page50.returncode, 0, p_page50.stderr)
        res_page50 = self.parse_json(p_page50)
        self.assertEqual(res_page50["offset"], 50)
        self.assertEqual(res_page50["total_hits"], 8)
        self.assertFalse(res_page50["truncated"])
        self.assertEqual(res_page50["hits"], [])
        self.assertEqual([a["generation"] for a in res_page50["ancestors_scanned"]], [1, 2, 3])

        self._assert_rc2_json_error(
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--offset", "-1"],
            expected_error="invalid_offset",
        )
        self._assert_rc2_json_error(
            ["search", "--cid", g3, "--query", "ORDER_PAGE_MARKER", "--offset", "bad"],
            expected_error="invalid_offset",
        )

    def test_v23_02_scope_handoff_doc_dedup_and_types_isolation(self) -> None:
        g1, g2, g3, doc_g1, doc_g2 = self._seed_v23_3gen_lineage()
        non_canonical_doc_g2 = self.handoffs_dir / g1 / "." / "gen2.md"

        # 1. All 3 sources (YAML frontmatter, lineage.sqlite, --handoffs-dir) point to physical gen1.md / gen2.md
        p_dedup1 = self.run_plugin_cli(
            "search_lineage.py",
            [
                "search",
                "--doc",
                str(non_canonical_doc_g2),
                "--cid",
                g3,
                "--handoffs-dir",
                str(self.handoffs_dir),
                "--query",
                "DOC_ONLY_DEDUP_TOKEN_G1",
            ],
        )
        self.assertEqual(p_dedup1.returncode, 0, p_dedup1.stderr)
        res_dedup1 = self.parse_json(p_dedup1)
        self.assertEqual(res_dedup1["total_hits"], 1, f"Expected deduplicated single doc hit, got: {res_dedup1['hits']}")
        resolved_docs = [pathlib.Path(d["doc_path"]).resolve() for d in res_dedup1["docs_scanned"]]
        self.assertEqual(len(resolved_docs), len(set(resolved_docs)), f"Duplicate docs_scanned: {res_dedup1['docs_scanned']}")
        self.assertEqual(set(resolved_docs), {doc_g1.resolve(), doc_g2.resolve()})

        hit1 = res_dedup1["hits"][0]
        self.assertEqual(hit1["type"], "HANDOFF_DOC")
        self.assertEqual(hit1["generation"], 1)
        self.assertEqual(hit1["cid"], g1)
        self.assertIsNone(hit1["step_index"])
        self.assertIsNone(hit1["tool_name"])
        self.assertEqual(pathlib.Path(hit1["doc_path"]).resolve(), doc_g1.resolve())
        self.assertIn("Approaches Considered", str(hit1["section"]))
        self.assertIn("DOC_ONLY_DEDUP_TOKEN_G1", hit1["snippet"])

        p_dedup2 = self.run_plugin_cli(
            "search_lineage.py",
            [
                "search",
                "--doc",
                str(non_canonical_doc_g2),
                "--cid",
                g3,
                "--handoffs-dir",
                str(self.handoffs_dir),
                "--query",
                "DOC_ONLY_DEDUP_TOKEN_G2",
            ],
        )
        res_dedup2 = self.parse_json(p_dedup2)
        self.assertEqual(res_dedup2["total_hits"], 1)
        self.assertEqual(res_dedup2["hits"][0]["generation"], 2)
        self.assertEqual(res_dedup2["hits"][0]["cid"], g2)
        self.assertEqual(pathlib.Path(res_dedup2["hits"][0]["doc_path"]).resolve(), doc_g2.resolve())
        self.assertIn("Hard-to-Reconstruct", str(res_dedup2["hits"][0]["section"]))

        # YAML frontmatter must be stripped before scanning markdown sections
        p_fm = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "FRONTMATTER_ONLY_POISON_TOKEN"],
        )
        self.assertEqual(self.parse_json(p_fm)["total_hits"], 0)

        # 2. --scope all (default) vs explicit --types GENERIC vs --scope docs vs --scope transcripts
        p_all = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "SHARED_SCOPE_MARKER"],
        )
        res_all = self.parse_json(p_all)
        self.assertEqual(res_all["scope"], "all")
        self.assertEqual(res_all["total_hits"], 4)
        self.assertEqual(
            sorted(h["type"] for h in res_all["hits"]),
            ["GENERIC", "HANDOFF_DOC", "HANDOFF_DOC", "PLANNER_RESPONSE"],
        )

        # Explicit --types GENERIC under default --scope all MUST NOT leak HANDOFF_DOC hits
        p_generic_only = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "SHARED_SCOPE_MARKER", "--types", "GENERIC"],
        )
        self.assertEqual(p_generic_only.returncode, 0, p_generic_only.stderr)
        res_generic_only = self.parse_json(p_generic_only)
        self.assertEqual(res_generic_only["total_hits"], 1)
        self.assertEqual([h["type"] for h in res_generic_only["hits"]], ["GENERIC"])

        p_docs = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "SHARED_SCOPE_MARKER", "--scope", "docs"],
        )
        self.assertEqual(p_docs.returncode, 0, p_docs.stderr)
        res_docs = self.parse_json(p_docs)
        self.assertEqual(res_docs["scope"], "docs")
        self.assertEqual(res_docs["total_hits"], 2)
        self.assertTrue(all(h["type"] == "HANDOFF_DOC" for h in res_docs["hits"]))

        p_trans = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "SHARED_SCOPE_MARKER", "--scope", "transcripts"],
        )
        self.assertEqual(p_trans.returncode, 0, p_trans.stderr)
        res_trans = self.parse_json(p_trans)
        self.assertEqual(res_trans["scope"], "transcripts")
        self.assertEqual(res_trans["total_hits"], 2)
        self.assertEqual(sorted(h["type"] for h in res_trans["hits"]), ["GENERIC", "PLANNER_RESPONSE"])
        self.assertEqual(res_trans["docs_scanned"], [])

        # 3. Invalid --scope foo -> rc=2 JSON stderr
        self._assert_rc2_json_error(
            ["search", "--cid", g3, "--query", "SHARED_SCOPE_MARKER", "--scope", "foo"],
            expected_error="invalid_scope",
        )

        # 4. Explicit --doc pointing inside .system_generated/logs/chunks/*.jsonl is NEVER opened or parsed
        chunk_doc_cid = "cid-v23-chunkdoc"
        chunk_doc_file = (
            self.brain_root / chunk_doc_cid / ".system_generated" / "logs" / "chunks" / "chunk_000.jsonl"
        )
        chunk_doc_file.parent.mkdir(parents=True, exist_ok=True)
        chunk_doc_file.write_text(
            (
                "---\n"
                f"from_cid: {chunk_doc_cid}\n"
                "generation: 1\n"
                "---\n"
                "# Poisoned Chunk Doc\n"
                "CHUNK_DOC_ARG_POISON_TOKEN\n"
            ),
            encoding="utf-8",
        )
        for bad_chunk_doc in (
            chunk_doc_file,
            chunk_doc_file.parent / ".." / "chunks" / "chunk_000.jsonl",
        ):
            with self.subTest(bad_chunk_doc=str(bad_chunk_doc)):
                p_chunk_doc = self.run_plugin_cli(
                    "search_lineage.py",
                    ["search", "--doc", str(bad_chunk_doc), "--query", "CHUNK_DOC_ARG_POISON_TOKEN"],
                )
                self.assertEqual(p_chunk_doc.returncode, 0, p_chunk_doc.stderr)
                res_chunk_doc = self.parse_json(p_chunk_doc)
                self.assertEqual(res_chunk_doc["ancestors_scanned"], [])
                self.assertEqual(res_chunk_doc["docs_scanned"], [])
                self.assertEqual(res_chunk_doc["total_hits"], 0)

    def test_v23_03_ui_revert_branch_pruning_and_midbatch_system_message(self) -> None:
        # 1. True UI Revert (USER_INPUT rewinding step_index 5 -> 2) prunes abandoned branch & dangling tail
        cid_rev = "cid-v23-revert"
        revert_entries = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-600), "content": "Initial task request"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-590), "content": "Step 1 baseline response"},
            {"step_index": 2, "type": "USER_INPUT", "created_at": _iso_utc(-580), "content": "Old branch REVERTED_STEP2_POISON"},
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-570),
                "content": "Old branch step 3 tool call",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo old"}}],
            },
            {"step_index": 4, "type": "GENERIC", "created_at": _iso_utc(-560), "content": "Old branch step 4 tool result"},
            {"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-550), "content": "Abandoned DANGLING_TAIL_STEP5_POISON"},
            # True UI Revert back to step_index=2 followed by clean branch steps 2..3
            {"step_index": 2, "type": "USER_INPUT", "created_at": _iso_utc(-400), "content": "Reverted user prompt v2"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-390), "content": "Active branch CLEAN_BRANCH_V2_TOKEN"},
        ]
        self.write_transcript(cid_rev, [], full_entries=revert_entries)

        for poison in ("REVERTED_STEP2_POISON", "DANGLING_TAIL_STEP5_POISON"):
            with self.subTest(default_pruned_poison=poison):
                p_miss = self.run_plugin_cli("search_lineage.py", ["search", "--cid", cid_rev, "--query", poison])
                self.assertEqual(p_miss.returncode, 0, p_miss.stderr)
                self.assertEqual(self.parse_json(p_miss)["total_hits"], 0)

        p_clean = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_rev, "--query", "CLEAN_BRANCH_V2_TOKEN"],
        )
        self.assertEqual(p_clean.returncode, 0, p_clean.stderr)
        res_clean = self.parse_json(p_clean)
        self.assertEqual(res_clean["total_hits"], 1)
        self.assertEqual(res_clean["hits"][0]["step_index"], 3)

        p_read_clean = self.run_plugin_cli(
            "search_lineage.py",
            ["read", "--cid", cid_rev, "--start", "0", "--end", "6"],
        )
        self.assertEqual(p_read_clean.returncode, 0, p_read_clean.stderr)
        clean_steps = self.parse_json(p_read_clean)["steps"]
        self.assertEqual([s["step_index"] for s in clean_steps], [0, 1, 2, 3])
        clean_dump = json.dumps(clean_steps, ensure_ascii=False)
        self.assertNotIn("REVERTED_STEP2_POISON", clean_dump)
        self.assertNotIn("DANGLING_TAIL_STEP5_POISON", clean_dump)
        self.assertIn("CLEAN_BRANCH_V2_TOKEN", clean_steps[3]["content"])

        # 2. --include-reverted recovers reverted step 2 and dangling step 5 in BOTH search and read
        for token, expected_step in (
            ("REVERTED_STEP2_POISON", 2),
            ("DANGLING_TAIL_STEP5_POISON", 5),
            ("CLEAN_BRANCH_V2_TOKEN", 3),
        ):
            with self.subTest(include_reverted_search=token):
                p_inc = self.run_plugin_cli(
                    "search_lineage.py",
                    ["search", "--cid", cid_rev, "--query", token, "--include-reverted"],
                )
                self.assertEqual(p_inc.returncode, 0, p_inc.stderr)
                res_inc = self.parse_json(p_inc)
                self.assertEqual(res_inc["total_hits"], 1)
                self.assertEqual(res_inc["hits"][0]["step_index"], expected_step)

        p_read_inc = self.run_plugin_cli(
            "search_lineage.py",
            ["read", "--cid", cid_rev, "--start", "0", "--end", "6", "--include-reverted"],
        )
        self.assertEqual(p_read_inc.returncode, 0, p_read_inc.stderr)
        inc_steps = self.parse_json(p_read_inc)["steps"]
        inc_dump = json.dumps(inc_steps, ensure_ascii=False)
        self.assertIn("REVERTED_STEP2_POISON", inc_dump)
        self.assertIn("DANGLING_TAIL_STEP5_POISON", inc_dump)
        self.assertIn("CLEAN_BRANCH_V2_TOKEN", inc_dump)

        # 3. Mid-batch out-of-order SYSTEM_MESSAGE (0 -> 1 -> 5 -> 2 -> 3) is NOT pruned and preserves tool_name
        cid_mid = "cid-v23-midbatch"
        midbatch_entries = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-300),
                "content": "Parallel tool batch",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": "a.txt", "Content": "hello"}},
                    {"name": "read_file", "args": {"Path": "b.txt"}},
                ],
            },
            {"step_index": 1, "type": "GENERIC", "created_at": _iso_utc(-290), "content": "MIDBATCH_WRITE_DONE"},
            {"step_index": 5, "type": "SYSTEM_MESSAGE", "created_at": _iso_utc(-285), "content": "[Message] async notice"},
            {"step_index": 2, "type": "GENERIC", "created_at": _iso_utc(-280), "content": "MIDBATCH_SECOND_GENERIC_OK"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-270), "content": "MIDBATCH_STEP3_PLANNER_OK"},
        ]
        self.write_transcript(cid_mid, [], full_entries=midbatch_entries)

        p_mid2 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_mid, "--query", "MIDBATCH_SECOND_GENERIC_OK"],
        )
        self.assertEqual(p_mid2.returncode, 0, p_mid2.stderr)
        hits_mid2 = self.parse_json(p_mid2)["hits"]
        self.assertEqual(len(hits_mid2), 1)
        self.assertEqual(hits_mid2[0]["step_index"], 2)
        self.assertEqual(hits_mid2[0]["tool_name"], "read_file")

        p_mid3 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_mid, "--query", "MIDBATCH_STEP3_PLANNER_OK"],
        )
        self.assertEqual(self.parse_json(p_mid3)["total_hits"], 1)

        p_mid_read = self.run_plugin_cli(
            "search_lineage.py",
            ["read", "--cid", cid_mid, "--start", "0", "--end", "4"],
        )
        self.assertEqual(p_mid_read.returncode, 0, p_mid_read.stderr)
        mid_steps = self.parse_json(p_mid_read)["steps"]
        self.assertEqual([s["step_index"] for s in mid_steps], [0, 1, 2, 3])
        self.assertEqual([s["tool_name"] for s in mid_steps], [None, "write_file", "read_file", None])

        # 4. Chained double revert (step 5 -> step 2, then step 4 -> step 0) preserves pre-0 step without
        #    step_index, resets pending_tools, and excludes invoke_subagent children from reverted branches
        cid_chain_rev = "cid-v23-chained-revert"
        reverted_subagent_cid = "cid-v23-reverted-subagent"
        self.write_transcript(
            reverted_subagent_cid,
            [],
            full_entries=[
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-540),
                    "content": "Abandoned child REVERTED_SUBAGENT_SECRET_55",
                },
            ],
        )
        chained_entries: list[dict[str, Any]] = [
            {"type": "PLANNER_RESPONSE", "created_at": _iso_utc(-600), "content": "Header PRE_ZERO_NO_STEP_INDEX_SURVIVOR"},
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-590), "content": "v1 REVERT_V1_STEP0_POISON"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-580),
                "content": "v1 spawning subagent",
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "abandoned-helper"}}],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "created_at": _iso_utc(-570),
                "content": json.dumps({"conversationId": reverted_subagent_cid, "status": "done"}),
            },
            {"step_index": 3, "type": "USER_INPUT", "created_at": _iso_utc(-560), "content": "v1 step 3"},
            {"step_index": 4, "type": "GENERIC", "created_at": _iso_utc(-555), "content": "v1 step 4"},
            {
                "step_index": 5,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-550),
                "content": "v1 REVERT_V1_STEP5_POISON",
                "tool_calls": [{"name": "stale_v1_tool", "args": {}}],
            },
            # Revert #1: step 5 -> step 2
            {"step_index": 2, "type": "USER_INPUT", "created_at": _iso_utc(-500), "content": "v2 REVERT_V2_STEP2_POISON"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-490), "content": "v2 step 3"},
            {
                "step_index": 4,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-480),
                "content": "v2 REVERT_V2_STEP4_POISON",
                "tool_calls": [{"name": "stale_v2_dangling_tool", "args": {}}],
            },
            # Revert #2: step 4 -> step 0 (all the way back to step_index=0!)
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-400), "content": "v3 FINAL_V3_STEP0_OK"},
            {"step_index": 1, "type": "GENERIC", "created_at": _iso_utc(-390), "content": "v3 STEP1_NO_STALE_TOOL"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-380), "content": "v3 FINAL_V3_STEP2_OK"},
        ]
        self.write_transcript(cid_chain_rev, [], full_entries=chained_entries)

        p_pre0 = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_chain_rev, "--query", "PRE_ZERO_NO_STEP_INDEX_SURVIVOR"],
        )
        self.assertEqual(p_pre0.returncode, 0, p_pre0.stderr)
        res_pre0 = self.parse_json(p_pre0)
        self.assertEqual(res_pre0["total_hits"], 1)
        self.assertIsNone(res_pre0["hits"][0]["step_index"])

        for rev_poison in (
            "REVERT_V1_STEP0_POISON",
            "REVERT_V1_STEP5_POISON",
            "REVERT_V2_STEP2_POISON",
            "REVERT_V2_STEP4_POISON",
        ):
            with self.subTest(chained_revert_poison=rev_poison):
                p_rp = self.run_plugin_cli("search_lineage.py", ["search", "--cid", cid_chain_rev, "--query", rev_poison])
                self.assertEqual(self.parse_json(p_rp)["total_hits"], 0)

        p_no_stale = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_chain_rev, "--query", "STEP1_NO_STALE_TOOL"],
        )
        res_no_stale = self.parse_json(p_no_stale)
        self.assertEqual(res_no_stale["total_hits"], 1)
        self.assertIsNone(res_no_stale["hits"][0]["tool_name"])

        p_chain_read = self.run_plugin_cli(
            "search_lineage.py",
            ["read", "--cid", cid_chain_rev, "--start", "0", "--end", "5"],
        )
        chain_steps = self.parse_json(p_chain_read)["steps"]
        self.assertEqual([s["step_index"] for s in chain_steps], [0, 1, 2])
        self.assertIsNone(chain_steps[1]["tool_name"])

        p_rev_child = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", cid_chain_rev, "--query", "REVERTED_SUBAGENT_SECRET_55", "--include-children"],
        )
        self.assertEqual(p_rev_child.returncode, 0, p_rev_child.stderr)
        res_rev_child = self.parse_json(p_rev_child)
        self.assertEqual(res_rev_child["children_scanned"], [])
        self.assertEqual(res_rev_child["total_hits"], 0)

    def test_v23_04_include_children_swarm_killed_subagent_and_worker_filter(self) -> None:
        g1, g2 = "cid-v23-parent-g1", "cid-v23-parent-g2"
        child_verifier = "cid-v23-child-verifier"
        child_core = "cid-v23-child-core"
        child_subagent = "cid-v23-child-subagent"
        child_chunks_only = "cid-v23-child-chunksonly"
        unrelated_read_cid = "cid-v23-unrelated-readfile"
        doc_g1 = self.handoffs_dir / g1 / "gen1.md"
        self.write_handoff_doc(
            doc_g1,
            content=(
                "# Handoff Parent Gen 1\n\n"
                "## 4. Current Progress\n"
                "- Parent handoff doc containing CROSS_NODE_SHARED_TOKEN.\n"
            ),
        )

        lineage_db.upsert_session_lineage(
            g1,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            generation=1,
            db_path=self.db_path,
        )
        lineage_db.acquire_preparing_lease(g1, "inner", "hreq_v23_child", db_path=self.db_path)
        lineage_db.mark_lock_created(g1, "hreq_v23_child", g2, db_path=self.db_path)
        lineage_db.commit_handoff(
            g1,
            g2,
            "hreq_v23_child",
            generation=2,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            handoff_doc_path=str(doc_g1),
            db_path=self.db_path,
        )

        # Seed swarm members.json on g1: coordinator (skip!), killed verifier (MUST scan!), active core-author
        self.write_members_json(
            g1,
            {
                "coordinator": {"role": "coordinator", "conversation_id": g1, "killed": False},
                "verifier": {"role": "worker", "name": "verifier", "conversation_id": child_verifier, "killed": True},
                "core-author": {"role": "worker", "name": "core-author", "conversation_id": child_core, "killed": False},
            },
        )

        # Seed g1 main transcript with invoke_subagent tool calls + a subsequent read_file GENERIC step
        # containing {"conversation_id": unrelated_read_cid} that MUST NOT be hijacked as a subagent child!
        self.write_transcript(
            g1,
            [],
            full_entries=[
                {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-500), "content": "Main g1 CROSS_NODE_SHARED_TOKEN"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-480),
                    "content": "Delegating subagent audit",
                    "tool_calls": [
                        {"name": "invoke_subagent", "args": {"Role": "sec-auditor", "Task": "audit auth"}},
                        {"name": "invoke_subagent", "args": {"Role": "ghost-chunks", "Task": "chunks only"}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-470),
                    "content": json.dumps({"conversationId": child_subagent, "status": "done"}),
                },
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-465),
                    "content": json.dumps({"conversationId": child_chunks_only, "status": "done"}),
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-460),
                    "content": "Reading unrelated state JSON",
                    "tool_calls": [{"name": "read_file", "args": {"Path": "monitor-state.json"}}],
                },
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-455),
                    "content": json.dumps({"conversation_id": unrelated_read_cid, "status": "watching"}),
                },
            ],
        )
        self.write_transcript(
            g2,
            [],
            full_entries=[
                {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-100), "content": "Main g2 CROSS_NODE_SHARED_TOKEN"},
            ],
        )

        # Seed child transcripts + poisoned chunks/chunk_000.jsonl inside child_verifier and child_chunks_only
        self.write_transcript(
            child_verifier,
            [],
            full_entries=[
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-450),
                    "content": "Killed verifier report VERIFIER_KILLED_FINDING_42 and CROSS_NODE_SHARED_TOKEN",
                },
            ],
        )
        verifier_chunks = self.brain_root / child_verifier / ".system_generated" / "logs" / "chunks"
        verifier_chunks.mkdir(parents=True, exist_ok=True)
        (verifier_chunks / "chunk_000.jsonl").write_text(
            '{"step_index": 9, "type": "GENERIC", "content": "CHILD_CHUNK_POISON_TOKEN CROSS_NODE_SHARED_TOKEN"}\n{BROKEN_JSON\n',
            encoding="utf-8",
        )

        self.write_transcript(
            child_core,
            [],
            full_entries=[
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-440),
                    "content": "Core author implementation CORE_AUTHOR_PATCH_99 and CROSS_NODE_SHARED_TOKEN",
                },
            ],
        )
        self.write_transcript(
            child_subagent,
            [
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-430),
                    "content": "Subagent finding SUBAGENT_AUDIT_77 and CROSS_NODE_SHARED_TOKEN",
                },
            ],
        )
        ghost_chunks = self.brain_root / child_chunks_only / ".system_generated" / "logs" / "chunks"
        ghost_chunks.mkdir(parents=True, exist_ok=True)
        (ghost_chunks / "chunk_000.jsonl").write_text(
            '{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "GHOST_CHUNKS_ONLY_POISON CROSS_NODE_SHARED_TOKEN"}\n',
            encoding="utf-8",
        )
        self.write_transcript(
            unrelated_read_cid,
            [],
            full_entries=[
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-425),
                    "content": "Unrelated session UNRELATED_READFILE_HIJACK_POISON and CROSS_NODE_SHARED_TOKEN",
                },
            ],
        )

        # 1. Default search does NOT scan children (hits g1 transcript, g2 transcript, and gen1.md HANDOFF_DOC)
        p_def = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g2, "--query", "CROSS_NODE_SHARED_TOKEN"])
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        res_def = self.parse_json(p_def)
        self.assertEqual(res_def["children_scanned"], [])
        self.assertEqual(res_def["total_hits"], 3)
        self.assertTrue(any(h["type"] == "HANDOFF_DOC" for h in res_def["hits"]))
        self.assertTrue(all("is_child" not in h for h in res_def["hits"]))

        p_def_miss = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g2, "--query", "VERIFIER_KILLED_FINDING_42"],
        )
        self.assertEqual(self.parse_json(p_def_miss)["total_hits"], 0)

        # 2. --include-children scans killed verifier, core-author, and subagent; skips coordinator, chunks/, and read_file CIDs
        p_child_ver = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g2, "--query", "VERIFIER_KILLED_FINDING_42", "--include-children"],
        )
        self.assertEqual(p_child_ver.returncode, 0, p_child_ver.stderr)
        res_child_ver = self.parse_json(p_child_ver)
        scanned_cids = {c["cid"] for c in res_child_ver["children_scanned"]}
        self.assertEqual(scanned_cids, {child_verifier, child_core, child_subagent})
        self.assertNotIn(g1, scanned_cids)
        self.assertNotIn(child_chunks_only, scanned_cids)
        self.assertNotIn(unrelated_read_cid, scanned_cids)

        self.assertEqual(res_child_ver["total_hits"], 1)
        ver_hit = res_child_ver["hits"][0]
        self.assertIs(ver_hit.get("is_child"), True)
        self.assertEqual(ver_hit["parent_cid"], g1)
        self.assertEqual(ver_hit["worker_name"], "verifier")
        self.assertEqual(ver_hit["cid"], child_verifier)
        self.assertEqual(ver_hit["generation"], 1)

        # Direct read via hit["cid"] works out-of-the-box on child transcript
        p_read_child = self.run_plugin_cli(
            "search_lineage.py",
            ["read", "--cid", ver_hit["cid"], "--start", "0", "--end", "2"],
        )
        self.assertEqual(p_read_child.returncode, 0, p_read_child.stderr)
        read_child_steps = self.parse_json(p_read_child)["steps"]
        self.assertEqual(len(read_child_steps), 1)
        self.assertIn("VERIFIER_KILLED_FINDING_42", read_child_steps[0]["content"])

        # Subagent discovered via invoke_subagent + GENERIC conversationId is searchable
        p_sub = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g2, "--query", "SUBAGENT_AUDIT_77", "--include-children"],
        )
        self.assertEqual(p_sub.returncode, 0, p_sub.stderr)
        res_sub = self.parse_json(p_sub)
        self.assertEqual(res_sub["total_hits"], 1)
        self.assertIs(res_sub["hits"][0].get("is_child"), True)
        self.assertEqual(res_sub["hits"][0]["cid"], child_subagent)
        self.assertEqual(res_sub["hits"][0]["parent_cid"], g1)

        # Poisoned chunks/*.jsonl inside child sessions and unrelated read_file CIDs must NEVER be read
        for chunk_poison in ("CHILD_CHUNK_POISON_TOKEN", "GHOST_CHUNKS_ONLY_POISON", "UNRELATED_READFILE_HIJACK_POISON"):
            with self.subTest(chunk_poison=chunk_poison):
                p_cp = self.run_plugin_cli(
                    "search_lineage.py",
                    ["search", "--cid", g2, "--query", chunk_poison, "--include-children"],
                )
                self.assertEqual(p_cp.returncode, 0, p_cp.stderr)
                self.assertEqual(self.parse_json(p_cp)["total_hits"], 0)

        # 3. --worker verifier auto-enables child search and returns ONLY verifier hits (0 HANDOFF_DOC leaks)
        p_worker = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g2, "--query", "CROSS_NODE_SHARED_TOKEN", "--worker", "verifier"],
        )
        self.assertEqual(p_worker.returncode, 0, p_worker.stderr)
        res_worker = self.parse_json(p_worker)
        self.assertEqual(res_worker["docs_scanned"], [])
        self.assertEqual(res_worker["total_hits"], 1)
        self.assertTrue(all(h["type"] != "HANDOFF_DOC" for h in res_worker["hits"]))
        self.assertEqual(res_worker["hits"][0]["cid"], child_verifier)
        self.assertEqual(res_worker["hits"][0]["worker_name"], "verifier")
        self.assertIs(res_worker["hits"][0].get("is_child"), True)

        # 4. Empty --worker "" -> rc=2 JSON stderr
        self._assert_rc2_json_error(
            ["search", "--cid", g2, "--query", "CROSS_NODE_SHARED_TOKEN", "--worker", ""],
            expected_error="invalid_worker_filter",
        )

    def test_v23_05_multiword_and_match_and_exact_mode(self) -> None:
        g1 = "cid-v23-multiword"
        lineage_db.upsert_session_lineage(
            g1,
            project_id="proj-phase3",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            generation=1,
            db_path=self.db_path,
        )
        doc_g1 = self.handoffs_dir / g1 / "gen1.md"
        self.write_handoff_doc(
            doc_g1,
            content=(
                "# Handoff Multiword Doc\n\n"
                "## 1. Issues Encountered\n"
                "- Resolved SQLITE_WAL_DEADLOCK during high concurrency rollover.\n\n"
                "## 2. Approaches Considered\n"
                "- Rejected EXTERNAL_REDIS_BROKER due to zero-dependency constraint.\n"
            ),
        )
        self.write_transcript(
            g1,
            [],
            full_entries=[
                {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-200), "content": "Only SPLIT_ALPHA_TOKEN here"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-190), "content": "Only SPLIT_BETA_TOKEN there"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-180),
                    "content": "Verified lease renewal contention under load",
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "scripts/lineage_db.py"}}],
                },
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-170),
                    "content": "Applied CAS_ATOMIC_PATCH cleanly",
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(-160),
                    "content": "Applying oversized file edit",
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "scripts/long_module.py"}}],
                },
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "created_at": _iso_utc(-150),
                    "content": "LONG_PREFIX_START " + ("x" * 680) + " TAIL_ANCHOR_TERM_789",
                },
            ],
        )

        # 1. Reversed / non-adjacent words within a single step content
        p_rev_words = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "contention lease"],
        )
        self.assertEqual(p_rev_words.returncode, 0, p_rev_words.stderr)
        res_rev_words = self.parse_json(p_rev_words)
        self.assertEqual(res_rev_words["total_hits"], 1)
        self.assertEqual(res_rev_words["hits"][0]["step_index"], 2)

        # 2. One term in tool_calls + one term in content
        p_tc_and = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "lineage_db.py contention"],
        )
        self.assertEqual(p_tc_and.returncode, 0, p_tc_and.stderr)
        res_tc_and = self.parse_json(p_tc_and)
        self.assertEqual(res_tc_and["total_hits"], 1)
        self.assertEqual(res_tc_and["hits"][0]["step_index"], 2)

        # 3. One term in aligned GENERIC tool_name ("edit_file") + one term in content ("CAS_ATOMIC_PATCH"),
        #    plus >600-char content tail term ("TAIL_ANCHOR_TERM_789") verifying snippet centers on term 2
        p_tn_and = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "edit_file CAS_ATOMIC_PATCH"],
        )
        self.assertEqual(p_tn_and.returncode, 0, p_tn_and.stderr)
        res_tn_and = self.parse_json(p_tn_and)
        self.assertEqual(res_tn_and["total_hits"], 1)
        self.assertEqual(res_tn_and["hits"][0]["step_index"], 3)
        self.assertEqual(res_tn_and["hits"][0]["tool_name"], "edit_file")
        self.assertIn("CAS_ATOMIC_PATCH", res_tn_and["hits"][0]["snippet"])

        p_tn_long = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "edit_file TAIL_ANCHOR_TERM_789", "--context-chars", "120"],
        )
        self.assertEqual(p_tn_long.returncode, 0, p_tn_long.stderr)
        res_tn_long = self.parse_json(p_tn_long)
        self.assertEqual(res_tn_long["total_hits"], 1)
        self.assertEqual(res_tn_long["hits"][0]["step_index"], 5)
        self.assertEqual(res_tn_long["hits"][0]["tool_name"], "edit_file")
        self.assertIn("TAIL_ANCHOR_TERM_789", res_tn_long["hits"][0]["snippet"])

        # 4. Multi-word within a single HANDOFF_DOC section (reversed order & heading + body)
        p_doc_and = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--handoffs-dir", str(self.handoffs_dir), "--query", "rollover SQLITE_WAL_DEADLOCK"],
        )
        self.assertEqual(p_doc_and.returncode, 0, p_doc_and.stderr)
        res_doc_and = self.parse_json(p_doc_and)
        self.assertEqual(res_doc_and["total_hits"], 1)
        self.assertEqual(res_doc_and["hits"][0]["type"], "HANDOFF_DOC")

        # 5. Words split across different steps or different HANDOFF_DOC sections do NOT match
        p_split_steps = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "SPLIT_ALPHA_TOKEN SPLIT_BETA_TOKEN"],
        )
        self.assertEqual(self.parse_json(p_split_steps)["total_hits"], 0)

        p_split_sections = self.run_plugin_cli(
            "search_lineage.py",
            [
                "search",
                "--cid",
                g1,
                "--handoffs-dir",
                str(self.handoffs_dir),
                "--query",
                "SQLITE_WAL_DEADLOCK EXTERNAL_REDIS_BROKER",
            ],
        )
        self.assertEqual(self.parse_json(p_split_sections)["total_hits"], 0)

        # 6. --exact enforces contiguous substring match
        p_exact_hit = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "lease renewal contention", "--exact"],
        )
        self.assertEqual(p_exact_hit.returncode, 0, p_exact_hit.stderr)
        self.assertEqual(self.parse_json(p_exact_hit)["total_hits"], 1)

        p_exact_miss = self.run_plugin_cli(
            "search_lineage.py",
            ["search", "--cid", g1, "--query", "contention lease", "--exact"],
        )
        self.assertEqual(p_exact_miss.returncode, 0, p_exact_miss.stderr)
        self.assertEqual(self.parse_json(p_exact_miss)["total_hits"], 0)

        # 7. --exact --regex conflict and whitespace-only --query "   " (without --exact) -> rc=2 JSON stderr
        self._assert_rc2_json_error(
            ["search", "--cid", g1, "--query", "lease", "--exact", "--regex"],
            expected_error="conflicting_query_flags",
        )
        self._assert_rc2_json_error(
            ["search", "--cid", g1, "--query", "   "],
            expected_error="empty_query",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
