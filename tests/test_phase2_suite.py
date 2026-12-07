#!/usr/bin/env python3
"""Phase 2 (C-Lite plugin) automated unit & simulated integration test suite.

Strict isolation & safety guarantees:
- Pure Python 3 standard library only (unittest, http.server, hashlib, tempfile, xml.etree, etc.).
- Every test runs inside tempfile.TemporaryDirectory() with explicit env overrides:
  ANTIGRAVITY_LINEAGE_DB, ANTIGRAVITY_HANDOFFS_DIR, ANTIGRAVITY_BRAIN_ROOT,
  ANTIGRAVITY_LS_ADDRESS, ANTIGRAVITY_CSRF_TOKEN.
- Zero writes to the user's real ~/.gemini directory or workspace .agents directory.
- Zero write requests to the real Antigravity Language Server (all RPC calls target an
  in-process ThreadingHTTPServer bound to 127.0.0.1:0).

Run directly with:
    python -X utf8 -W error::ResourceWarning tests\\test_phase2_suite.py
"""

from __future__ import annotations

import datetime as dt
import gc
import hashlib
import http.server
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from typing import Any

WORKSPACE_ROOT = pathlib.Path(__file__).resolve().parent.parent
PHASE1_SKILL_ROOT = WORKSPACE_ROOT / "session-handoff-monitor"
PHASE1_SCRIPTS_DIR = PHASE1_SKILL_ROOT / "scripts"
LIVE_SKILL_ROOT = pathlib.Path.home() / ".gemini" / "config" / "skills" / "session-handoff-monitor"
PLUGIN_ROOT = WORKSPACE_ROOT / "agy-context-handoff"
PLUGIN_SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
PLUGIN_HOOK_ENTRY = PLUGIN_ROOT / "hooks" / "hook_entry.py"
REAL_COORDINATOR_CID = os.environ.get("AGY_SMOKE_TEST_CID", "").strip()

OFFICIAL_PLUGIN_JSON_WHITELIST = frozenset({
    "name",
    "description",
    "logo",
    "suggestedPrompts",
    "displayName",
    "version",
    "author",
    "homepage",
    "repository",
    "disabled",
})

if str(PLUGIN_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_SCRIPTS_DIR))

import _common  # noqa: E402
import lineage_db  # noqa: E402


def _iso_utc(offset_seconds: float = 0.0) -> str:
    ts = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_seconds)
    return ts.isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sample_six_section_handoff_md(extra_body: str = "") -> str:
    return (
        "# 会话交接文档\n\n"
        "## 1. 遇到的困难或问题，以及如何处理或解决\n"
        "- Hook 子进程不继承 LS 地址与 CSRF，已改为 Hook 注入提示 + Agent 通过 `run_command` 调内层换窗器。\n\n"
        "## 2. 提出、尝试或搁置的方案、选项、思路，以及原因\n"
        "- 采纳 C-Lite 双事件插件架构；搁置常驻 FTS5 索引库与 `PreToolUse` 钩子以保零首轮开销。\n\n"
        "## 3. 用户要求、决定、同意、排除的事项，以及确立的偏好、约束、边界\n"
        "- 严禁修改 `config.json`；内层自发换窗严禁调用 `voice-call.ps1`；仅用 Python 3 标准库。\n\n"
        "## 4. 当前进展：已覆盖、已定、已完成的内容\n"
        "- Phase 1 已同步至现网并核验 SHA-256，Phase 2 插件骨架与核心脚本全部就绪。\n\n"
        "## 5. 未决、未解决、已承诺或预期接下来发生的事项\n"
        "- 下一代会话继续执行 Phase 2 全量验收与评审收尾。\n\n"
        "## 6. 难以重建的具体细节\n"
        "- 阈值：`350000` / `420000` / `450000` / `512000`；最小下限 `220000`；锁表 `handoff_locks`。\n"
        f"{extra_body}"
    )


class MockConversationService:
    """Lightweight local Connect-RPC ConversationService simulator on 127.0.0.1:0."""

    def __init__(self, expected_csrf: str = "test-csrf-phase2") -> None:
        self.expected_csrf = expected_csrf
        self._lock = threading.Lock()
        self.conversations: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.method_status_overrides: dict[str, int | list[int]] = {}
        self.cid_status_overrides: dict[tuple[str, str], int | list[int]] = {}
        self.method_delays: dict[str, float] = {}
        self.cid_delays: dict[tuple[str, str], float] = {}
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
                method = self.path[len(prefix):]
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
        project_id: str = "proj-phase2",
        title: str = "Phase 2 主线任务",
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

    def set_method_status(self, method: str, status: int | list[int] | None) -> None:
        with self._lock:
            if status is None:
                self.method_status_overrides.pop(method, None)
            else:
                self.method_status_overrides[method] = list(status) if isinstance(status, list) else int(status)

    def set_cid_status(self, method: str, cid: str, status: int | list[int] | None) -> None:
        with self._lock:
            key = (method, cid)
            if status is None:
                self.cid_status_overrides.pop(key, None)
            else:
                self.cid_status_overrides[key] = list(status) if isinstance(status, list) else int(status)

    def set_delay(self, method: str, delay_sec: float | None, cid: str | None = None) -> None:
        with self._lock:
            if cid is None:
                if delay_sec is None or delay_sec <= 0:
                    self.method_delays.pop(method, None)
                else:
                    self.method_delays[method] = float(delay_sec)
            else:
                key = (method, cid)
                if delay_sec is None or delay_sec <= 0:
                    self.cid_delays.pop(key, None)
                else:
                    self.cid_delays[key] = float(delay_sec)

    def get_calls(self, method: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if method is None:
                return list(self.calls)
            return [c for c in self.calls if c["method"] == method]

    def reset_calls(self) -> None:
        with self._lock:
            self.calls.clear()

    def _consume_override(self, store: dict[Any, int | list[int]], key: Any) -> int | None:
        if key not in store:
            return None
        val = store[key]
        if isinstance(val, list):
            if not val:
                store.pop(key, None)
                return None
            code = val.pop(0)
            if not val:
                store.pop(key, None)
            return code
        return val

    def _handle_rpc(
        self,
        method: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, dict[str, Any]]:
        cid_peek = str(payload.get("conversationId") or "")
        with self._lock:
            self.calls.append({
                "method": method,
                "payload": payload,
                "headers": {k.lower(): v for k, v in headers.items()},
                "ts": time.time(),
            })
            delay = self.cid_delays.get((method, cid_peek), self.method_delays.get(method, 0.0))
        if delay > 0:
            time.sleep(delay)

        with self._lock:
            lower_headers = {k.lower(): v for k, v in headers.items()}
            if lower_headers.get("x-antigravity-csrf-token") != self.expected_csrf:
                return 401, {"code": "unauthenticated", "message": "Invalid CSRF token"}

            cid = str(payload.get("conversationId") or "")
            forced = self._consume_override(self.cid_status_overrides, (method, cid))
            if forced is None:
                forced = self._consume_override(self.method_status_overrides, method)
            if forced is not None and forced != 200:
                if forced == 403:
                    return 403, {"code": "permission_denied", "message": "Port not allowed for HTTP"}
                return forced, {"code": f"http_{forced}", "message": f"Injected HTTP {forced}"}

            if method == "GetConversation":
                conv = self.conversations.get(cid)
                if conv is None:
                    return 404, {"code": "not_found", "message": f"Conversation {cid} not found"}
                return 200, json.loads(json.dumps(conv))

            if method == "CreateConversation":
                new_cid = f"cid-p2-gen-{self._next_id:04d}"
                self._next_id += 1
                tags = list(payload.get("tags") or payload.get("metadata", {}).get("tags") or [])
                conv = {
                    "id": new_cid,
                    "metadata": {
                        "projectId": payload.get("projectId") or "proj-phase2",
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
                # Real platform contract: UpdateConversation mutates annotations only; metadata.tags is immutable.
                conv["annotations"].update(ann_patch)
                conv["state"]["updateTime"] = _iso_utc(0)
                return 200, json.loads(json.dumps(conv))

            return 404, {"code": "unimplemented", "message": f"Unknown method {method}"}


class Phase2IsolatedTestCase(unittest.TestCase):
    """Base test case enforcing full temp-dir & env-var isolation for Phase 2."""

    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self._tmpdir_obj = tempfile.TemporaryDirectory(prefix="agy_phase2_test_")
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

        os.environ["ANTIGRAVITY_LINEAGE_DB"] = str(self.db_path)
        os.environ["ANTIGRAVITY_HANDOFFS_DIR"] = str(self.handoffs_dir)
        os.environ["ANTIGRAVITY_BRAIN_ROOT"] = str(self.brain_root)
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = self.mock_ls.address
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.expected_csrf
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "cid-default-p2"
        os.environ["ANTIGRAVITY_PROJECT_ID"] = "proj-phase2"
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
        env["ANTIGRAVITY_LINEAGE_DB"] = str(self.db_path)
        env["ANTIGRAVITY_HANDOFFS_DIR"] = str(self.handoffs_dir)
        env["ANTIGRAVITY_BRAIN_ROOT"] = str(self.brain_root)
        env["ANTIGRAVITY_LS_ADDRESS"] = self.mock_ls.address
        env["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.expected_csrf
        env["ANTIGRAVITY_CONVERSATION_ID"] = "cid-default-p2"
        env["ANTIGRAVITY_PROJECT_ID"] = "proj-phase2"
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
                # Insert padding GENERIC step AFTER step 0 (so head stays clean & tail stays at end)
                insert_at = 1 if len(actual_entries) >= 1 else 0
                pad_entry = {
                    "step_index": 99990,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": _iso_utc(-100),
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

    def write_members_json(self, cid: str, members: dict[str, dict[str, Any]]) -> pathlib.Path:
        p = self.brain_root / cid / ".system_generated" / "swarm" / "members.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"title": "Phase 2 Swarm", "members": members}, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def write_handoff_doc(
        self,
        path: pathlib.Path,
        content: str | None = None,
        mtime: float | None = None,
    ) -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if content is not None else _sample_six_section_handoff_md(), encoding="utf-8")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def run_hook(
        self,
        stdin_payload: dict[str, Any] | str,
        *,
        extra_env: dict[str, str | None] | None = None,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
        # Real Antigravity hook subprocesses do NOT inherit LS_ADDRESS / CSRF / PROJECT_ID (Phase 0 Verification 3)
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
            [sys.executable, "-X", "utf8", str(PLUGIN_HOOK_ENTRY)],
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
        timeout: float = 20.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-X", "utf8", str(PLUGIN_SCRIPTS_DIR / script_name), *args]
        return subprocess.run(
            cmd,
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
        timeout: float = 20.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-X", "utf8", str(PHASE1_SCRIPTS_DIR / script_name), *args]
        return subprocess.run(
            cmd,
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


# =============================================================================
# 1. Consistency, Plugin Manifest & Zero-Pollution Compliance
# =============================================================================


class TestPhase2ComplianceAndSync(Phase2IsolatedTestCase):
    def test_shared_files_sha256_identical_across_three_locations(self) -> None:
        rel_files = (
            pathlib.Path("config/models.json"),
            pathlib.Path("scripts/lineage_db.py"),
            pathlib.Path("scripts/_common.py"),
        )
        for rel in rel_files:
            with self.subTest(file=str(rel)):
                p_ws_p1 = PHASE1_SKILL_ROOT / rel
                p_live = LIVE_SKILL_ROOT / rel
                p_plugin = PLUGIN_ROOT / rel
                self.assertTrue(p_ws_p1.is_file(), f"Missing workspace Phase 1 file: {p_ws_p1}")
                self.assertTrue(p_plugin.is_file(), f"Missing Phase 2 plugin file: {p_plugin}")

                h1 = _sha256_file(p_ws_p1)
                h3 = _sha256_file(p_plugin)
                self.assertEqual(h1, h3, f"Workspace Phase 1 vs Phase 2 plugin SHA-256 mismatch for {rel}")
                if LIVE_SKILL_ROOT.exists():
                    self.assertTrue(p_live.is_file(), f"Missing live skill file: {p_live}")
                    h2 = _sha256_file(p_live)
                    self.assertEqual(h1, h2, f"Workspace Phase 1 vs Live SHA-256 mismatch for {rel}")

    def test_plugin_json_strict_official_whitelist(self) -> None:
        pj = PLUGIN_ROOT / "plugin.json"
        self.assertTrue(pj.is_file(), f"Missing {pj}")
        data = json.loads(pj.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

        unknown = set(data.keys()) - OFFICIAL_PLUGIN_JSON_WHITELIST
        self.assertEqual(unknown, set(), f"Forbidden unknown top-level keys in plugin.json: {unknown}")
        self.assertEqual(data.get("name"), "agy-context-handoff")
        self.assertTrue(str(data.get("displayName") or "").strip())
        self.assertTrue(str(data.get("description") or "").strip())
        self.assertEqual(data.get("logo"), "assets/logo.svg")
        prompts = data.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertTrue(1 <= len(prompts) <= 3)
        for p in prompts:
            self.assertIsInstance(p, str)
            self.assertTrue(p.strip())

    def test_hooks_json_only_pre_and_post_invocation(self) -> None:
        hj = PLUGIN_ROOT / "hooks.json"
        self.assertTrue(hj.is_file(), f"Missing {hj} at plugin root")
        data = json.loads(hj.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        self.assertIn("agy-context-handoff", data)

        spec = data["agy-context-handoff"]
        self.assertIsInstance(spec, dict)
        event_keys = set(spec.keys()) - {"enabled"}
        self.assertEqual(
            event_keys,
            {"PreInvocation", "PostInvocation"},
            f"hooks.json must ONLY register PreInvocation and PostInvocation, got: {event_keys}",
        )
        self.assertNotIn("SessionStart", spec)
        self.assertNotIn("PreToolUse", spec)
        self.assertNotIn("PostToolUse", spec)
        self.assertNotIn("Stop", spec)

        for ev_name in ("PreInvocation", "PostInvocation"):
            handlers = spec[ev_name]
            self.assertIsInstance(handlers, list)
            self.assertEqual(len(handlers), 1)
            h = handlers[0]
            self.assertEqual(h.get("type"), "command")
            self.assertIn("hooks/hook_entry.py", str(h.get("command") or ""))
            self.assertEqual(h.get("timeout"), 10)

    def test_logo_svg_and_docs_present_and_valid(self) -> None:
        logo_path = PLUGIN_ROOT / "assets" / "logo.svg"
        self.assertTrue(logo_path.is_file(), f"Missing {logo_path}")
        svg_text = logo_path.read_text(encoding="utf-8")
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith("svg"), f"Expected <svg> root element, got {root.tag}")
        self.assertNotIn("http://", svg_text.replace("http://www.w3.org/2000/svg", ""))
        self.assertNotIn("https://", svg_text)
        self.assertEqual(root.attrib.get("width"), "128")
        self.assertEqual(root.attrib.get("height"), "128")

        skill_md = PLUGIN_ROOT / "skills" / "context-handoff" / "SKILL.md"
        readme_md = PLUGIN_ROOT / "README.md"
        self.assertTrue(skill_md.is_file() and skill_md.stat().st_size > 200)
        self.assertTrue(readme_md.is_file() and readme_md.stat().st_size > 200)
        readme_text = readme_md.read_text(encoding="utf-8")
        self.assertIn("customization://agy-context-handoff", readme_text)

    def test_no_live_plugin_or_workspace_agents_pollution(self) -> None:
        live_plugin_dir = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "agy-context-handoff"
        if live_plugin_dir.exists():
            def _collect_plugin_files(root: pathlib.Path) -> dict[str, pathlib.Path]:
                files: dict[str, pathlib.Path] = {}
                for p in root.rglob("*"):
                    if not p.is_file():
                        continue
                    rel = p.relative_to(root)
                    if "__pycache__" in rel.parts or p.suffix.lower() == ".pyc":
                        continue
                    files[rel.as_posix()] = p
                return files

            ws_files = _collect_plugin_files(PLUGIN_ROOT)
            live_files = _collect_plugin_files(live_plugin_dir)
            self.assertEqual(
                set(ws_files.keys()),
                set(live_files.keys()),
                f"Workspace vs live plugin file set mismatch: ws_only={set(ws_files) - set(live_files)}, live_only={set(live_files) - set(ws_files)}",
            )
            for rel_key in sorted(ws_files.keys()):
                with self.subTest(installed_file=rel_key):
                    self.assertEqual(
                        _sha256_file(ws_files[rel_key]),
                        _sha256_file(live_files[rel_key]),
                        f"SHA-256 drift detected between workspace and live installed plugin for {rel_key}",
                    )

        ws_agents_plugins = WORKSPACE_ROOT / ".agents" / "plugins"
        self.assertFalse(ws_agents_plugins.exists(), f"Workspace .agents/plugins must not exist: {ws_agents_plugins}")
        self.assertFalse((WORKSPACE_ROOT / ".agents" / "hooks.json").exists())

    def test_privacy_and_secret_hygiene_across_repo(self) -> None:
        excluded_roots = {"backups", ".git", "__pycache__"}
        home_user = pathlib.Path.home().name
        check_home_user = (
            len(home_user) >= 3
            and home_user.lower() not in {"runner", "runneradmin", "root", "user", "admin", "ubuntu"}
        )
        win_user_re = re.compile(r"[cC]:[/\\]Users[/\\](?!<|demo\b|Public\b|runner)[A-Za-z0-9_.-]+")
        mac_user_re = re.compile(r"/Users/(?!<|demo\b|Shared\b|runner)[A-Za-z0-9_.-]+")
        secret_tokens = ("ghp" + "_", "gho" + "_", "github_pat" + "_", "AIza" + "Sy", "sk-" + "proj-")

        for p in sorted(WORKSPACE_ROOT.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(WORKSPACE_ROOT)
            if any(part in excluded_roots for part in rel.parts) or p.suffix.lower() in {".pyc", ".sqlite", ".db"}:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            rel_s = rel.as_posix()
            if check_home_user:
                self.assertNotIn(home_user, text, f"Personal OS username leaked in {rel_s}")
            self.assertIsNone(win_user_re.search(text), f"Hardcoded Windows user path leaked in {rel_s}")
            self.assertIsNone(mac_user_re.search(text), f"Hardcoded macOS user path leaked in {rel_s}")
            for tok in secret_tokens:
                self.assertNotIn(tok, text, f"Secret token prefix leaked in {rel_s}")


# =============================================================================
# 2. hook_entry.py Black-Box Subprocess Tests
# =============================================================================


class TestHookEntryBlackBox(Phase2IsolatedTestCase):
    def _make_top_level_entries(
        self,
        *,
        ctx: int,
        user_step: int = 0,
        planner_step: int = 1,
        model: str = "gemini-4-carbon-high",
        extra_entries: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = [
            {
                "step_index": user_step,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-300),
                "content": "<USER_REQUEST>\n实现 Phase 2 上下文自动换窗插件并保持严格只读边界。\n</USER_REQUEST>",
            },
            {
                "step_index": planner_step,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-20),
                "model": model,
                "input_tokens": 20000,
                "cache_read_tokens": max(0, ctx - 20000),
                "output_tokens": 600,
                "content": "已完成当前模块编码。",
            },
        ]
        if extra_entries:
            entries.extend(extra_entries)
        return entries

    def test_fail_open_malformed_stdin_and_missing_files(self) -> None:
        cases: list[str | dict[str, Any]] = [
            "",
            "   \n",
            "{not valid json",
            "[1, 2, 3]",
            {"hookEventName": "UnknownEvent", "conversationId": "cid-unknown"},
            {
                "hookEventName": "PreInvocation",
                "conversationId": "cid-missing",
                "artifactDirectoryPath": str(self.tmpdir / "does_not_exist"),
                "transcriptPath": str(self.tmpdir / "does_not_exist" / "transcript.jsonl"),
            },
            {
                "hookEventName": "PostInvocation",
                "conversationId": "cid-missing-post",
                "artifactDirectoryPath": str(self.tmpdir / "does_not_exist"),
                "transcriptPath": str(self.tmpdir / "does_not_exist" / "transcript.jsonl"),
            },
        ]
        for idx, inp in enumerate(cases):
            with self.subTest(case=idx):
                proc = self.run_hook(inp)
                self.assertEqual(proc.returncode, 0, f"Hook must always exit 0, got {proc.returncode}")
                self.assertEqual(proc.stderr, "", f"Hook must never write stderr, got {proc.stderr!r}")
                self.assertEqual(self.parse_json(proc), {})

    def test_monitor_role_flag_exemption(self) -> None:
        cid = "cid-hook-monitor"
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=430000), pad_to_bytes=210000)
        _common.write_monitor_role_flag(cid, self.brain_root)

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.parse_json(proc), {})

    def test_o1_root_conversation_id_subagent_exemption(self) -> None:
        cid = "cid-hook-sub-o1"
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=430000), pad_to_bytes=210000)

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": "cid-parent-root-999",
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(self.parse_json(proc), {})
        # O(1) short-circuit must not even write ctx_state.json
        self.assertFalse((self.conv_dir(cid) / "scratch" / "ctx_state.json").exists())

    def test_messages_json_swarm_and_invoke_subagent_exemption(self) -> None:
        for tool_name in ("swarm", "invoke_subagent"):
            with self.subTest(tool=tool_name):
                cid = f"cid-hook-msg-{tool_name}"
                tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=430000), pad_to_bytes=210000)
                msg_dir = self.conv_dir(cid) / ".system_generated" / "messages"
                msg_dir.mkdir(parents=True, exist_ok=True)
                # read.json must be skipped cleanly; real message JSON triggers exemption
                (msg_dir / "read.json").write_text('{"lastRead": 1}', encoding="utf-8")
                (msg_dir / "001_init.json").write_text(
                    json.dumps({
                        "sourceMetadata": {
                            "rootConversationId": "cid-real-root",
                            "tool": {"toolCall": {"name": tool_name}},
                        }
                    }),
                    encoding="utf-8",
                )

                proc = self.run_hook({
                    "hookEventName": "PreInvocation",
                    "conversationId": cid,
                    "artifactDirectoryPath": str(self.conv_dir(cid)),
                    "transcriptPath": str(tr_p),
                })
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(self.parse_json(proc), {})

                ctx_state = json.loads((self.conv_dir(cid) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
                self.assertTrue(ctx_state.get("exempt"))

    def test_size_short_circuit_default_200kb_and_env_override(self) -> None:
        cid = "cid-hook-small"
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=370000), pad_to_bytes=0)
        self.assertLess(tr_p.stat().st_size, 200000)

        payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        }
        # Default 200KB short-circuit -> returns {}
        p_default = self.run_hook(payload)
        self.assertEqual(p_default.returncode, 0)
        self.assertEqual(p_default.stderr, "")
        self.assertEqual(self.parse_json(p_default), {})

        # Override AGY_CTX_MIN_BYTES=100 -> bypasses 200KB short-circuit and triggers T1
        p_override = self.run_hook(payload, extra_env={"AGY_CTX_MIN_BYTES": "100"})
        self.assertEqual(p_override.returncode, 0)
        self.assertEqual(p_override.stderr, "")
        out = self.parse_json(p_override)
        self.assertTrue(out.get("injectSteps"), "Expected T1 injection when AGY_CTX_MIN_BYTES lowered")

    def test_tier1_350k_and_tier2_420k_dedup_reminders_and_thresholds_json_786k_override(self) -> None:
        cid = "cid-hook-tiers"
        # 320k under default 512k window must NOT trigger T1 (350k)
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=320000), pad_to_bytes=210000)
        payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        }
        p0 = self.run_hook(payload)
        self.assertEqual(p0.returncode, 0)
        self.assertEqual(p0.stderr, "")
        self.assertEqual(self.parse_json(p0), {})

        # 1st call at 360k -> T1 fired once with dynamic agy_new_context.py path & anti-voice rule
        self.write_transcript(cid, self._make_top_level_entries(ctx=360000), pad_to_bytes=210000)
        p1 = self.run_hook(payload)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        out1 = self.parse_json(p1)
        steps1 = out1.get("injectSteps") or []
        self.assertEqual(len(steps1), 1)
        msg1 = steps1[0]["systemMessage"]["systemMessage"]
        self.assertIn(str(PLUGIN_SCRIPTS_DIR / "agy_new_context.py"), msg1)
        self.assertIn("voice-call.ps1", msg1)
        self.assertIn("T1", msg1)
        self.assertIn("350k", msg1)
        self.assertIn("512k", msg1)

        ctx_state_path = self.conv_dir(cid) / "scratch" / "ctx_state.json"
        st1 = json.loads(ctx_state_path.read_text(encoding="utf-8"))
        self.assertTrue(st1.get("tier1_reminded"))
        self.assertIsInstance(st1.get("tier1_crossed_at"), (int, float))
        self.assertFalse(st1.get("tier2_reminded", False))

        # 2nd call at 380k -> T1 deduplicated -> {}
        self.write_transcript(cid, self._make_top_level_entries(ctx=380000), pad_to_bytes=210000)
        p2 = self.run_hook(payload)
        self.assertEqual(self.parse_json(p2), {})

        # 3rd call at 425k -> T2 fired once (references dynamic outer 450k backup)
        self.write_transcript(cid, self._make_top_level_entries(ctx=425000), pad_to_bytes=210000)
        p3 = self.run_hook(payload)
        out3 = self.parse_json(p3)
        steps3 = out3.get("injectSteps") or []
        self.assertEqual(len(steps3), 1)
        msg3 = steps3[0]["systemMessage"]["systemMessage"]
        self.assertIn("T2", msg3)
        self.assertIn("420k", msg3)
        self.assertIn("450k", msg3)
        self.assertIn("voice-call.ps1", msg3)

        # 4th call at 435k -> T2 deduplicated -> {}
        self.write_transcript(cid, self._make_top_level_entries(ctx=435000), pad_to_bytes=210000)
        p4 = self.run_hook(payload)
        self.assertEqual(self.parse_json(p4), {})

        # Direct jump to 426k without hitting T1 first -> marks BOTH tier1_reminded & tier2_reminded
        cid_jump = "cid-hook-jump-t2"
        tr_jump = self.write_transcript(cid_jump, self._make_top_level_entries(ctx=426000), pad_to_bytes=210000)
        pj = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid_jump,
            "rootConversationId": cid_jump,
            "artifactDirectoryPath": str(self.conv_dir(cid_jump)),
            "transcriptPath": str(tr_jump),
        })
        self.assertEqual(len(self.parse_json(pj).get("injectSteps") or []), 1)
        st_j = json.loads((self.conv_dir(cid_jump) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
        self.assertTrue(st_j.get("tier1_reminded"))
        self.assertTrue(st_j.get("tier2_reminded"))

        # Small-window scaling: AGY_CTX_EFFECTIVE_LIMIT=200000 scales T1/T2 down via 0.68 / 0.82 (136k / 164k)
        cid_small_win = "cid-hook-scale-200k"
        tr_sw = self.write_transcript(cid_small_win, self._make_top_level_entries(ctx=140000), pad_to_bytes=210000)
        sw_payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid_small_win,
            "rootConversationId": cid_small_win,
            "artifactDirectoryPath": str(self.conv_dir(cid_small_win)),
            "transcriptPath": str(tr_sw),
        }
        p_sw1 = self.run_hook(sw_payload, extra_env={"AGY_CTX_EFFECTIVE_LIMIT": "200000"})
        out_sw1 = self.parse_json(p_sw1)
        self.assertEqual(len(out_sw1.get("injectSteps") or []), 1)
        self.assertIn("T1", out_sw1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.write_transcript(cid_small_win, self._make_top_level_entries(ctx=170000), pad_to_bytes=210000)
        p_sw2 = self.run_hook(sw_payload, extra_env={"AGY_CTX_EFFECTIVE_LIMIT": "200000"})
        out_sw2 = self.parse_json(p_sw2)
        self.assertEqual(len(out_sw2.get("injectSteps") or []), 1)
        self.assertIn("T2", out_sw2["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Custom 786K profile via thresholds.json beside lineage.sqlite (450k T1 / 512k T2 / 560k outer)
        cfg_file = self.db_path.parent / "thresholds.json"
        cfg_file.write_text(
            json.dumps({
                "effective_limit": 786000,
                "tier1": 450000,
                "tier2": 512000,
                "outer_threshold": 560000,
                "outer_force_inject_threshold": 640000,
            }),
            encoding="utf-8",
        )
        cid_786 = "cid-hook-786k-profile"
        tr_786 = self.write_transcript(cid_786, self._make_top_level_entries(ctx=420000), pad_to_bytes=210000)
        p786_payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid_786,
            "rootConversationId": cid_786,
            "artifactDirectoryPath": str(self.conv_dir(cid_786)),
            "transcriptPath": str(tr_786),
        }
        # 420k must NOT trigger under 786K profile
        self.assertEqual(self.parse_json(self.run_hook(p786_payload)), {})
        # 460k triggers T1 (450k / 786k)
        self.write_transcript(cid_786, self._make_top_level_entries(ctx=460000), pad_to_bytes=210000)
        msg_786_t1 = self.parse_json(self.run_hook(p786_payload))["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("450k", msg_786_t1)
        self.assertIn("786k", msg_786_t1)
        # 520k triggers T2 (512k / 560k outer)
        self.write_transcript(cid_786, self._make_top_level_entries(ctx=520000), pad_to_bytes=210000)
        msg_786_t2 = self.parse_json(self.run_hook(p786_payload))["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("512k", msg_786_t2)
        self.assertIn("560k", msg_786_t2)

    def test_active_swarm_members_warning_injection(self) -> None:
        cid = "cid-hook-swarm"
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=370000), pad_to_bytes=210000)
        self.write_members_json(
            cid,
            {
                "coordinator": {"conversation_id": cid, "role": "coordinator", "killed": False},
                "worker-alpha": {"conversation_id": "cid-wa", "role": "worker", "phase": "RUNNING", "killed": False},
                "worker-done": {"conversation_id": "cid-wd", "role": "worker", "phase": "KILLED", "killed": True},
            },
        )

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(proc.returncode, 0)
        out = self.parse_json(proc)
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("worker-alpha", msg)
        self.assertNotIn("worker-done", msg)
        self.assertIn("kill", msg.lower())

    def test_orchestrator_in_plan_mode_guidance_injection(self) -> None:
        cid = "cid-hook-planmode"
        entries = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n重构模块\n</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-pro-orchestrator", "input_tokens": 20000, "cache_read_tokens": 200000, "output_tokens": 400, "content": "规划完成"},
            {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Plan mode is off."},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 350000, "output_tokens": 500, "content": "阶段一完成"},
            # New USER_INPUT after Plan mode is off -> Orchestrator re-enters in_plan_mode=True
            {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n开始设计阶段二方案\n</USER_REQUEST>"},
        ]
        tr_p = self.write_transcript(cid, entries, pad_to_bytes=210000)

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "modelName": "gemini-pro-orchestrator",
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(proc.returncode, 0)
        out = self.parse_json(proc)
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("exit_plan_mode", msg)
        self.assertIn("in_plan_mode", msg)

    def test_post_invocation_handed_off_lock_terminates_immediately(self) -> None:
        cid = "cid-hook-post-lock"
        tr_p = self.write_transcript(cid, self._make_top_level_entries(ctx=360000, user_step=5, planner_step=8))
        lock_path = self.conv_dir(cid) / "scratch" / "handed_off.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        orch_note = "Phase 0 验证 4 提示：API CreateConversation 不自动进入 UI Plan mode。"
        lock_path.write_text(
            json.dumps({
                "old_cid": cid,
                "new_cid": "cid-g2",
                "title": "主线 (续2)",
                "committed_step_index": 10,
                "orchestrator_plan_mode_note": orch_note,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # latest_user_step (5) <= committed_step_index (10) -> immediate terminate + clickable user_markdown card (zero errorMessage)!
        p1 = self.run_hook({
            "hookEventName": "PostInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        out1 = self.parse_json(p1)
        self.assertEqual(out1.get("terminationBehavior"), "terminate")
        self.assertNotIn("errorMessage", json.dumps(out1, ensure_ascii=False))
        steps1 = out1.get("injectSteps") or []
        self.assertEqual(len(steps1), 1)
        sm1 = steps1[0]["systemMessage"]
        self.assertEqual(sm1.get("systemMessage"), "")
        user_md = sm1.get("metadata", {}).get("user_markdown", "")
        self.assertIn("[主线 (续2)](conversation://cid-g2)", user_md)
        self.assertIn(orch_note, user_md)

        # If a newer real user input (step 12 > 10) exists -> PostInvocation returns {}
        entries = self._make_top_level_entries(ctx=360000, user_step=5, planner_step=8)
        entries.append({"step_index": 12, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n我回来查一下\n</USER_REQUEST>"})
        self.write_transcript(cid, entries)
        p2 = self.run_hook({
            "hookEventName": "PostInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(self.parse_json(p2), {})

    def test_pre_invocation_background_wakeup_terminates_with_user_markdown_zero_error(self) -> None:
        cid = "cid-hook-bg-wake"
        entries = self._make_top_level_entries(ctx=360000, user_step=4, planner_step=9)
        # Background task/schedule notification arrives as SYSTEM_MESSAGE at step 11 (NOT a real USER_INPUT!)
        entries.append({"step_index": 11, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "[Message] background timer fired"})
        tr_p = self.write_transcript(cid, entries)

        lock_path = self.conv_dir(cid) / "scratch" / "handed_off.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(
            json.dumps({"old_cid": cid, "new_cid": "cid-successor-99", "title": "核心重构 (续2)", "committed_step_index": 10}),
            encoding="utf-8",
        )

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        out = self.parse_json(proc)
        self.assertEqual(out.get("terminationBehavior"), "terminate")
        self.assertNotIn("errorMessage", json.dumps(out, ensure_ascii=False))

        steps = out.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        sm = steps[0]["systemMessage"]
        self.assertEqual(sm.get("systemMessage"), "")
        user_md = sm.get("metadata", {}).get("user_markdown", "")
        self.assertIn("[核心重构 (续2)](conversation://cid-successor-99)", user_md)
        # Disk lock remains intact for future background wakeups
        self.assertTrue(lock_path.exists())

    def test_pre_invocation_human_revisit_marks_revisited_deletes_lock_and_warns(self) -> None:
        cid = "cid-hook-revisit"
        new_cid = "cid-hook-revisit-g2"
        self.write_transcript(
            cid,
            self._make_top_level_entries(
                ctx=360000,
                user_step=2,
                planner_step=8,
                extra_entries=[
                    {
                        "step_index": 12,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "content": "<USER_REQUEST>\n我手动回到旧窗口想问一个历史问题\n</USER_REQUEST>",
                    }
                ],
            ),
        )
        # Seed committed lock in SQLite + handed_off.lock on disk with committed_step_index=10
        lineage_db.acquire_preparing_lease(cid, "inner", "hreq_revisit_01", db_path=self.db_path)
        lineage_db.mark_lock_created(cid, "hreq_revisit_01", new_cid, db_path=self.db_path)
        lineage_db.commit_handoff(
            cid,
            new_cid,
            "hreq_revisit_01",
            generation=2,
            project_id="proj-phase2",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            committed_step_index=10,
            brain_root=self.brain_root,
            new_title="研发主线 (续2)",
            db_path=self.db_path,
        )
        lock_path = self.conv_dir(cid) / "scratch" / "handed_off.lock"
        self.assertTrue(lock_path.exists())

        proc = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(self.transcript_path(cid)),
        })
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        out = self.parse_json(proc)
        self.assertEqual(out.get("terminationBehavior", ""), "")
        steps = out.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        warn_text = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn(new_cid, warn_text)
        self.assertIn("confirm", warn_text.lower())
        self.assertIn("revisited", warn_text.lower())

        # Disk lock deleted AND SQLite lock transitioned to 'revisited'
        self.assertFalse(lock_path.exists(), "Human revisit must delete handed_off.lock")
        lock_row = lineage_db.inspect_lock(cid, db_path=self.db_path)
        assert lock_row is not None
        self.assertEqual(lock_row["state"], "revisited")


# =============================================================================
# 3. agy_new_context.py Mock LS Transactions & Inner+Outer Joint Simulation
# =============================================================================


class TestAgyNewContextTransactions(Phase2IsolatedTestCase):
    def _seed_ready_session(
        self,
        cid: str,
        *,
        ctx: int = 360000,
        model: str = "gemini-pro-orchestrator",
        title: str = "Phase 2 核心开发",
        in_plan_mode: bool = False,
        root_conversation_id: str | None = None,
        extra_entries: list[dict[str, Any]] | None = None,
    ) -> pathlib.Path:
        self.mock_ls.add_conversation(
            cid,
            project_id="proj-phase2",
            title=title,
            run_state="RUN_STATE_RUNNING",
            pinned=True,
            root_conversation_id=root_conversation_id,
        )
        entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-500),
                "content": "<USER_REQUEST>\n严格遵守只读边界，严禁改写用户全局配置，仅用标准库实现。\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(-400),
                "model": model,
                "input_tokens": 20000,
                "cache_read_tokens": 180000,
                "output_tokens": 600,
                "content": "方案已确定。",
            },
        ]
        if "orchestrator" in model.lower():
            entries.append({"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Plan mode is off."})
        entries.append({
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": _iso_utc(-30),
            "model": "gemini-4-carbon-high" if "orchestrator" in model.lower() else model,
            "input_tokens": 20000,
            "cache_read_tokens": max(0, ctx - 20000),
            "output_tokens": 700,
            "content": "当前阶段任务已收尾。",
        })
        if in_plan_mode:
            entries.append({
                "step_index": 4,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-10),
                "content": "<USER_REQUEST>\n请先做下一阶段规划\n</USER_REQUEST>",
            })
        if extra_entries:
            entries.extend(extra_entries)

        self.write_transcript(cid, entries, full_entries=entries)
        doc = self.scratch_dir / f"{cid}_handoff.md"
        self.write_handoff_doc(doc)
        return doc

    def test_sandbox_probe_403_and_connection_refused_degrade_gracefully_rc0(self) -> None:
        # Subtest A: HTTP 403 (sandbox blocked) -> rc=0, degraded_to_outer=True, sandbox_blocked=True, no lock acquired
        cid_403 = "cid-sb-403"
        doc_403 = self._seed_ready_session(cid_403)
        self.mock_ls.set_cid_status("GetConversation", cid_403, 403)

        p403 = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(doc_403), "--cid", cid_403],
        )
        self.assertEqual(p403.returncode, 0, f"Sandbox block must exit rc=0: {p403.stderr}\n{p403.stdout}")
        d403 = self.parse_json(p403)
        self.assertFalse(d403["ok"])
        self.assertTrue(d403["degraded_to_outer"])
        self.assertIn("BypassSandbox", d403.get("instruction", ""))
        st403 = json.loads((self.conv_dir(cid_403) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
        self.assertTrue(st403.get("sandbox_blocked"))
        self.assertIsNone(lineage_db.inspect_lock(cid_403, db_path=self.db_path))

        # Subtest B: ConnectionRefused -> rc=0, sandbox_blocked=True
        cid_ref = "cid-sb-refused"
        doc_ref = self._seed_ready_session(cid_ref)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        pref = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(doc_ref), "--cid", cid_ref],
            extra_env={"ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{closed_port}"},
        )
        self.assertEqual(pref.returncode, 0, pref.stderr)
        dref = self.parse_json(pref)
        self.assertFalse(dref["ok"])
        self.assertTrue(dref["degraded_to_outer"])
        stref = json.loads((self.conv_dir(cid_ref) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
        self.assertTrue(stref.get("sandbox_blocked"))

        # Subtest C: Missing LS env -> rc=0, sandbox_blocked=True
        cid_miss = "cid-sb-noenv"
        doc_miss = self._seed_ready_session(cid_miss)
        pmiss = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(doc_miss), "--cid", cid_miss],
            extra_env={"ANTIGRAVITY_LS_ADDRESS": None, "ANTIGRAVITY_CSRF_TOKEN": None},
        )
        self.assertEqual(pmiss.returncode, 0, pmiss.stderr)
        self.assertTrue(self.parse_json(pmiss)["degraded_to_outer"])

    def test_min_floor_220k_rejects_and_force_manual_overrides(self) -> None:
        cid = "cid-floor-150k"
        doc = self._seed_ready_session(cid, ctx=150000, model="gemini-4-carbon-high")

        self.mock_ls.reset_calls()
        p_rej = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid])
        self.assertEqual(p_rej.returncode, 2, f"Expected rc=2 below 220k floor: {p_rej.stdout}")
        d_rej = self.parse_json(p_rej)
        self.assertFalse(d_rej["ok"])
        self.assertEqual(d_rej["reason"], "below_min_ctx_floor")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

        # --force-manual overrides floor cleanly
        p_ok = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid, "--force-manual"])
        self.assertEqual(p_ok.returncode, 0, f"Expected rc=0 with --force-manual: {p_ok.stderr}\n{p_ok.stdout}")
        self.assertTrue(self.parse_json(p_ok)["ok"])
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 1)

    def test_hard_gates_reject_subagent_monitor_swarm_invoke_subagent_and_plan_mode(self) -> None:
        # 1. Subagent via metadata.rootConversationId != self_cid
        cid_sub = "cid-gate-sub"
        doc_sub = self._seed_ready_session(cid_sub, root_conversation_id="cid-real-parent")
        self.mock_ls.reset_calls()
        p1 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_sub), "--cid", cid_sub])
        self.assertEqual(p1.returncode, 2)
        self.assertEqual(self.parse_json(p1)["reason"], "child_session_forbidden")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

        # 2. Monitor session via monitor_role.flag
        cid_mon = "cid-gate-monitor"
        doc_mon = self._seed_ready_session(cid_mon)
        _common.write_monitor_role_flag(cid_mon, self.brain_root)
        p2 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_mon), "--cid", cid_mon])
        self.assertEqual(p2.returncode, 2)
        self.assertEqual(self.parse_json(p2)["reason"], "monitor_session_forbidden")

        # 3. Active Swarm worker in members.json
        cid_sw = "cid-gate-swarm"
        doc_sw = self._seed_ready_session(cid_sw)
        self.write_members_json(
            cid_sw,
            {
                "coordinator": {"conversation_id": cid_sw, "role": "coordinator", "killed": False},
                "worker-busy": {"conversation_id": "cid-wb", "role": "worker", "killed": False},
            },
        )
        p3 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_sw), "--cid", cid_sw])
        self.assertEqual(p3.returncode, 2)
        d3 = self.parse_json(p3)
        self.assertEqual(d3["reason"], "active_swarm_or_subagents")
        self.assertTrue(d3["active_swarm_workers"])

        # 4. Running invoke_subagent child conversation
        cid_inv = "cid-gate-invsub"
        sub_child_uuid = "bbbb1111-cccc-2222-dddd-333344445555"
        self.mock_ls.add_conversation(sub_child_uuid, run_state="RUN_STATE_RUNNING")
        doc_inv = self._seed_ready_session(
            cid_inv,
            model="gemini-4-carbon-high",
            extra_entries=[
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 350000,
                    "tool_calls": [{"name": "invoke_subagent", "args": {"agent": "helper"}}],
                },
                {"step_index": 6, "type": "GENERIC", "status": "DONE", "content": f"Launched subagent conversation_id={sub_child_uuid}"},
            ],
        )
        p4 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_inv), "--cid", cid_inv])
        self.assertEqual(p4.returncode, 2)
        d4 = self.parse_json(p4)
        self.assertEqual(d4["reason"], "active_swarm_or_subagents")
        self.assertEqual([s["cid"] for s in d4["active_subagents"]], [sub_child_uuid])

        # 5. Orchestrator in_plan_mode=True
        cid_plan = "cid-gate-plan"
        doc_plan = self._seed_ready_session(cid_plan, model="gemini-pro-orchestrator", in_plan_mode=True)
        p5 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_plan), "--cid", cid_plan])
        self.assertEqual(p5.returncode, 2)
        self.assertEqual(self.parse_json(p5)["reason"], "in_plan_mode_forbidden")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

    def test_doc_validation_rejects_stale_and_missing_six_sections(self) -> None:
        cid = "cid-gate-doc"
        self._seed_ready_session(cid, model="gemini-4-carbon-high")

        # Stale doc (older than 600s)
        stale_doc = self.scratch_dir / "stale_doc.md"
        self.write_handoff_doc(stale_doc, mtime=time.time() - 3600)
        p1 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(stale_doc), "--cid", cid])
        self.assertEqual(p1.returncode, 2)
        self.assertEqual(self.parse_json(p1)["reason"], "invalid_handoff_doc")

        # Doc older than tier1_crossed_at - 5
        ctx_state_p = self.conv_dir(cid) / "scratch" / "ctx_state.json"
        ctx_state_p.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        ctx_state_p.write_text(json.dumps({"tier1_crossed_at": now - 10}), encoding="utf-8")
        pre_t1_doc = self.scratch_dir / "pre_t1_doc.md"
        self.write_handoff_doc(pre_t1_doc, mtime=now - 120)
        p2 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(pre_t1_doc), "--cid", cid])
        self.assertEqual(p2.returncode, 2)
        self.assertEqual(self.parse_json(p2)["reason"], "invalid_handoff_doc")

        # Incomplete doc missing sections 3..6
        short_doc = self.scratch_dir / "short_doc.md"
        self.write_handoff_doc(short_doc, "# 简略交接\n\n## 1. 遇到的困难\n无。\n", mtime=now)
        p3 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(short_doc), "--cid", cid])
        self.assertEqual(p3.returncode, 2)
        d3 = self.parse_json(p3)
        self.assertEqual(d3["reason"], "invalid_handoff_doc")
        self.assertTrue(d3.get("missing_sections"))

    def test_full_inner_handoff_success_tags_yaml_anchors_voice_pin_lock_zero_voice_call(self) -> None:
        # Static safety check: agy_new_context.py must NEVER invoke voice-call.ps1 or sleep(5)
        src_text = (PLUGIN_SCRIPTS_DIR / "agy_new_context.py").read_text(encoding="utf-8")
        self.assertNotIn("subprocess", src_text)
        self.assertNotIn("time.sleep(5", src_text)

        # Register active silent-mode monitor row in lineage.sqlite so inner rollover inherits silent voice clause!
        lineage_db.upsert_session_lineage(
            "cid-active-monitor",
            project_id="proj-phase2",
            role="handoff_monitor",
            model_requested="gemini-4-neon-xhigh",
            orchestrator_enabled=False,
            voice_clause="夜间全程静音，不调用语音播报",
            generation=1,
            db_path=self.db_path,
        )

        cid = "cid-inner-ok-g1"
        temp_doc = self._seed_ready_session(
            cid,
            ctx=365000,
            model="gemini-pro-orchestrator",
            title="C-Lite 内层开发",
            extra_entries=[
                {
                    "step_index": 5,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "content": "<USER_REQUEST>\n补充硬约束：必须通过全部 58 项 Phase 1 回归与 Phase 2 黑盒测试。\n</USER_REQUEST>",
                },
                {
                    "step_index": 6,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Plan mode is off.",
                },
                {
                    "step_index": 7,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-carbon-high",
                    "input_tokens": 20000,
                    "cache_read_tokens": 350000,
                    "output_tokens": 800,
                    "content": "已写出交接文档。",
                },
            ],
        )

        self.mock_ls.reset_calls()
        proc = self.run_plugin_cli("agy_new_context.py", ["--doc", str(temp_doc), "--cid", cid])
        self.assertEqual(proc.returncode, 0, f"agy_new_context failed: {proc.stderr}\n{proc.stdout}")
        out = self.parse_json(proc)
        self.assertTrue(out["ok"])
        new_cid = out["new_cid"]
        self.assertEqual(out["generation"], 2)
        self.assertEqual(out["model"], "gemini-pro-orchestrator")
        self.assertTrue(out["orchestrator_enabled"])
        self.assertIn("orchestrator_plan_mode_note", out)
        self.assertIn("Overnight silent mode", out["voice_clause"])
        self.assertLessEqual(out["anchor_block_chars"], 4000)

        # Verify CreateConversation payload (tags, model, title, prompt anchors & silent voice clause)
        create_calls = self.mock_ls.get_calls("CreateConversation")
        self.assertEqual(len(create_calls), 1)
        payload = create_calls[0]["payload"]
        self.assertEqual(payload["projectId"], "proj-phase2")
        self.assertEqual(payload["model"], "gemini-pro-orchestrator")
        self.assertIn("(Cont. 2)", payload["title"])
        tags = payload.get("tags") or []
        self.assertIn(f"lineage:{cid}", tags)
        self.assertIn(f"parent:{cid}", tags)
        self.assertIn("gen:2", tags)
        self.assertIn("initiator:inner", tags)

        prompt_text = payload["prompt"][0]["text"]
        self.assertIn(_common.RUNTIME_ANCHOR_BEGIN, prompt_text)
        self.assertIn(_common.RUNTIME_ANCHOR_END, prompt_text)
        self.assertIn("严格遵守只读边界", prompt_text)
        self.assertIn("必须通过全部 58 项 Phase 1 回归", prompt_text)
        self.assertIn("search_lineage.py", prompt_text)
        self.assertIn("Overnight silent mode", prompt_text)
        self.assertNotIn("Daytime voice alerts", prompt_text)
        self.assertNotIn("白天照常语音提醒", prompt_text)

        # Verify canonical archive doc AND original temp doc both have YAML metadata + ancestors + search_cli_path
        canonical_doc = pathlib.Path(out["canonical_doc"])
        self.assertTrue(canonical_doc.is_file())
        self.assertEqual(canonical_doc, self.handoffs_dir / cid / "gen1.md")
        for check_doc in (canonical_doc, temp_doc):
            meta, body = _common.parse_yaml_frontmatter(check_doc.read_text(encoding="utf-8"))
            self.assertEqual(meta.get("from_cid"), cid)
            self.assertEqual(meta.get("lineage_id"), cid)
            self.assertEqual(meta.get("generation"), 1)
            self.assertIn("search_lineage.py", str(meta.get("search_cli_path") or ""))
            self.assertTrue(meta.get("ancestors"))
            self.assertIn("## 1. 遇到的困难", body)

        # Verify bidirectional pin rotation
        self.assertTrue(self.mock_ls.conversations[new_cid]["annotations"]["pinned"])
        self.assertFalse(self.mock_ls.conversations[cid]["annotations"]["pinned"])

        # Verify SQLite lock committed + handed_off.lock written with committed_step_index
        lock_row = lineage_db.inspect_lock(cid, db_path=self.db_path)
        assert lock_row is not None
        self.assertEqual(lock_row["state"], "committed")
        self.assertEqual(lock_row["initiator"], "inner")
        self.assertEqual(lock_row["new_cid"], new_cid)

        lock_file = self.conv_dir(cid) / "scratch" / "handed_off.lock"
        self.assertTrue(lock_file.is_file())
        lock_data = json.loads(lock_file.read_text(encoding="utf-8"))
        self.assertEqual(lock_data["new_cid"], new_cid)
        self.assertEqual(lock_data["committed_step_index"], 7)
        self.assertEqual(lock_data["handoff_initiator"], "inner")

    def test_crash_recovery_created_idempotency_404_and_lock_busy(self) -> None:
        # Subtest A: state='created' recovery skips CreateConversation (0 calls) & preserves initiator='outer'
        cid_rec = "cid-p2-rec-ok"
        pre_new = "cid-p2-precreated"
        doc_rec = self._seed_ready_session(cid_rec, model="gemini-4-carbon-high")
        self.mock_ls.add_conversation(pre_new, project_id="proj-phase2", title="恢复续篇 (续2)", pinned=False)

        lineage_db.acquire_preparing_lease(cid_rec, "outer", "hreq_p2_rec", doc_path=str(doc_rec), db_path=self.db_path)
        lineage_db.mark_lock_created(cid_rec, "hreq_p2_rec", pre_new, db_path=self.db_path)

        self.mock_ls.reset_calls()
        p_rec = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_rec), "--cid", cid_rec])
        self.assertEqual(p_rec.returncode, 0, f"{p_rec.stderr}\n{p_rec.stdout}")
        d_rec = self.parse_json(p_rec)
        self.assertTrue(d_rec["ok"])
        self.assertTrue(d_rec["recovered_from_created"])
        self.assertEqual(d_rec["new_cid"], pre_new)
        self.assertEqual(d_rec["handoff_initiator"], "outer")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)
        self.assertTrue(self.mock_ls.conversations[pre_new]["annotations"]["pinned"])
        self.assertFalse(self.mock_ls.conversations[cid_rec]["annotations"]["pinned"])

        # Subtest B: Re-run after committed -> already_committed (rc=0, 0 CreateConversation, backfills deleted lock)
        lock_file = self.conv_dir(cid_rec) / "scratch" / "handed_off.lock"
        lock_file.unlink()
        self.mock_ls.reset_calls()
        p_dup = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_rec), "--cid", cid_rec])
        self.assertEqual(p_dup.returncode, 0, p_dup.stderr)
        d_dup = self.parse_json(p_dup)
        self.assertTrue(d_dup["already_committed"])
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)
        self.assertTrue(lock_file.is_file(), "already_committed must backfill missing handed_off.lock")

        # Subtest C: state='created' with deleted conversation (404) -> rc=2 created_conversation_not_found_404
        cid_404 = "cid-p2-rec-404"
        doc_404 = self._seed_ready_session(cid_404, model="gemini-4-carbon-high")
        lineage_db.acquire_preparing_lease(cid_404, "inner", "hreq_p2_404", db_path=self.db_path)
        lineage_db.mark_lock_created(cid_404, "hreq_p2_404", "cid-deleted-404", db_path=self.db_path)

        self.mock_ls.reset_calls()
        p_404 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_404), "--cid", cid_404])
        self.assertEqual(p_404.returncode, 2)
        self.assertEqual(self.parse_json(p_404)["reason"], "created_conversation_not_found_404")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)
        self.assertEqual(lineage_db.inspect_lock(cid_404, db_path=self.db_path)["state"], "created")

        # Subtest D: Active preparing lease held by live PID -> rc=2 lock_busy
        cid_busy = "cid-p2-busy"
        doc_busy = self._seed_ready_session(cid_busy, model="gemini-4-carbon-high")
        lineage_db.acquire_preparing_lease(cid_busy, "outer", "hreq_p2_busy", ttl_sec=60.0, db_path=self.db_path)

        self.mock_ls.reset_calls()
        p_busy = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_busy), "--cid", cid_busy])
        self.assertEqual(p_busy.returncode, 2)
        self.assertEqual(self.parse_json(p_busy)["reason"], "lock_busy")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

    def test_inner_outer_joint_simulation_gen1_to_gen3_and_sentinel_transitive_adopt(self) -> None:
        # Monitor session + Gen 1 workspace session registered via Phase 1 handoff_helper.py init
        mon_cid = "cid-joint-monitor"
        g1_cid = "cid-joint-g1"
        self.mock_ls.add_conversation(mon_cid, project_id="proj-phase2", title="Monitor", run_state="RUN_STATE_IDLE")
        self.write_transcript(mon_cid, [{"step_index": 0, "type": "USER_INPUT", "content": "monitor"}])
        doc_g1 = self._seed_ready_session(g1_cid, ctx=365000, model="gemini-pro-orchestrator", title="内外联合演练")

        p_init = self.run_phase1_cli(
            "handoff_helper.py",
            ["init", "--state", str(self.state_path), "--self-cid", mon_cid, "--cid", g1_cid],
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": mon_cid},
        )
        self.assertEqual(p_init.returncode, 0, f"Phase 1 init failed: {p_init.stderr}")
        slot_name = self.parse_json(p_init)["slots"][0]["name"]

        # Inner rollover #1: Gen 1 -> Gen 2 via agy_new_context.py
        p_g12 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_g1), "--cid", g1_cid])
        self.assertEqual(p_g12.returncode, 0, f"Gen 1->2 failed: {p_g12.stderr}\n{p_g12.stdout}")
        g2_cid = self.parse_json(p_g12)["new_cid"]
        self.assertTrue((self.conv_dir(g1_cid) / "scratch" / "handed_off.lock").is_file())

        # Populate Gen 2 transcript at 370k & write Gen 2 handoff doc
        self.write_transcript(
            g2_cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n接续第2代\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-pro-orchestrator", "input_tokens": 20000, "cache_read_tokens": 350000, "output_tokens": 800, "content": "第2代阶段完成"},
            ],
            full_entries=[
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n接续第2代\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-pro-orchestrator", "input_tokens": 20000, "cache_read_tokens": 350000, "output_tokens": 800, "content": "第2代阶段完成"},
            ],
        )
        doc_g2 = self.scratch_dir / "joint_g2_handoff.md"
        self.write_handoff_doc(doc_g2)

        # Inner rollover #2: Gen 2 -> Gen 3 via agy_new_context.py
        p_g23 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_g2), "--cid", g2_cid])
        self.assertEqual(p_g23.returncode, 0, f"Gen 2->3 failed: {p_g23.stderr}\n{p_g23.stdout}")
        g3_cid = self.parse_json(p_g23)["new_cid"]
        self.assertTrue((self.conv_dir(g2_cid) / "scratch" / "handed_off.lock").is_file())

        # Outer sentinel --once (monitor-state.json STILL points to Gen 1!) -> single-hop SLOT_ADOPT to Gen 3, zero double-spawn!
        self.mock_ls.reset_calls()
        p_sent = self.run_phase1_cli("sentinel.py", ["--state", str(self.state_path), "--once"])
        self.assertEqual(p_sent.returncode, 0, p_sent.stderr)
        sent_out = self.parse_json(p_sent)
        adopt_evs = [e for e in sent_out["events"] if e["event"] == "SLOT_ADOPT"]
        self.assertEqual(len(adopt_evs), 1, f"Expected single-hop SLOT_ADOPT, got: {sent_out['events']}")
        self.assertEqual(adopt_evs[0]["old_cid"], g1_cid)
        self.assertEqual(adopt_evs[0]["new_cid"], g3_cid)
        self.assertEqual(adopt_evs[0]["generation"], 3)
        self.assertNotIn("HANDOFF_NEEDED", [e["event"] for e in sent_out["events"]])
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

        # Outer handoff_helper.py adopt jumps monitor-state.json straight to Gen 3
        p_adopt = self.run_phase1_cli("handoff_helper.py", ["adopt", "--state", str(self.state_path), slot_name])
        self.assertEqual(p_adopt.returncode, 0, p_adopt.stderr)
        st_final = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(st_final["slots"][0]["conversation_id"], g3_cid)
        self.assertEqual(st_final["slots"][0]["generation"], 3)

        # Verify intact 3-gen lineage chain & preserved Gen-0 root anchor
        ancestors = lineage_db.get_lineage_ancestors(g3_cid, db_path=self.db_path, brain_root=self.brain_root)
        self.assertEqual([a["cid"] for a in ancestors], [g1_cid, g2_cid, g3_cid])
        self.assertEqual([a["generation"] for a in ancestors], [1, 2, 3])
        g3_lin = lineage_db.get_session_lineage(g3_cid, db_path=self.db_path)
        assert g3_lin is not None
        self.assertIn("严格遵守只读边界", g3_lin.get("root_anchor_text") or "")


# =============================================================================
# 4. search_lineage.py Multi-Generation Search, Exact Read & Real Smoke Test
# =============================================================================


class TestSearchLineageCli(Phase2IsolatedTestCase):
    def _seed_3gen_lineage(self) -> tuple[str, str, str, pathlib.Path]:
        g1, g2, g3 = "cid-srch-g1", "cid-srch-g2", "cid-srch-g3"
        doc_g1 = self.handoffs_dir / g1 / "gen1.md"
        doc_g2 = self.handoffs_dir / g1 / "gen2.md"
        self.write_handoff_doc(doc_g1)
        self.write_handoff_doc(doc_g2)

        lineage_db.upsert_session_lineage(
            g1, project_id="proj-phase2", model_requested="gemini-4-carbon-high", orchestrator_enabled=False, generation=1, db_path=self.db_path
        )
        lineage_db.acquire_preparing_lease(g1, "inner", "hreq_s12", db_path=self.db_path)
        lineage_db.mark_lock_created(g1, "hreq_s12", g2, db_path=self.db_path)
        lineage_db.commit_handoff(
            g1, g2, "hreq_s12", generation=2, project_id="proj-phase2", model_requested="gemini-4-carbon-high", orchestrator_enabled=False, handoff_doc_path=str(doc_g1), db_path=self.db_path
        )

        lineage_db.acquire_preparing_lease(g2, "inner", "hreq_s23", db_path=self.db_path)
        lineage_db.mark_lock_created(g2, "hreq_s23", g3, db_path=self.db_path)
        lineage_db.commit_handoff(
            g2, g3, "hreq_s23", generation=3, project_id="proj-phase2", model_requested="gemini-4-carbon-high", orchestrator_enabled=False, handoff_doc_path=str(doc_g2), db_path=self.db_path
        )

        # Inject YAML ancestors into doc_g2 so both --doc and --cid search work
        anc = lineage_db.get_lineage_ancestors(g3, db_path=self.db_path, brain_root=self.brain_root)
        _common.inject_handoff_metadata_and_ancestors(
            doc_g2,
            {"root_lineage_id": g1, "from_cid": g2, "generation": 2},
            anc[:2],
        )

        # Gen 1 full transcript + deliberately corrupted chunks/*.jsonl with poison token
        g1_entries = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-900), "content": "第一代讨论分布式锁设计"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-850), "content": "已记录 ERR-1001 报错详情", "thinking": "INTERNAL_THINK_G1"},
        ]
        self.write_transcript(g1, [{"step_index": 0, "type": "USER_INPUT", "content": "compact"}], full_entries=g1_entries)
        chunks_dir = self.brain_root / g1 / ".system_generated" / "logs" / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        (chunks_dir / "chunk_000.jsonl").write_text(
            '{"step_index": 99, "type": "GENERIC", "content": "POISON_CHUNK_ONLY_TOKEN 锁 交接"}\n{BROKEN_JSON_LINE\n',
            encoding="utf-8",
        )

        # Gen 2 full transcript with tool_calls -> GENERIC alignment
        g2_entries = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-500),
                "content": "开始第二代交接核验",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": "pytest"}},
                    {"name": "read_file", "args": {"Path": "lineage_db.py"}},
                ],
            },
            {"step_index": 1, "type": "GENERIC", "created_at": _iso_utc(-490), "content": "UNIQUE_CMD_HIT: 锁表 WAL 检查通过 ERR-2048"},
            {"step_index": 2, "type": "GENERIC", "created_at": _iso_utc(-480), "content": "UNIQUE_FILE_HIT: 交接文档校验逻辑"},
        ]
        self.write_transcript(g2, [], full_entries=g2_entries)

        # Gen 3 full transcript
        g3_entries = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": _iso_utc(-100), "content": "第三代确认交接完成并复核锁状态"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-80), "content": "CaseMarker vs casemarker 验证完成", "thinking": "SECRET_THINKING_G3"},
        ]
        self.write_transcript(g3, [], full_entries=g3_entries)
        return g1, g2, g3, doc_g2

    def test_search_across_3_generations_ignores_corrupted_chunks_and_short_cjk(self) -> None:
        g1, g2, g3, doc_g2 = self._seed_3gen_lineage()

        # 1. Single-char Chinese query "锁" (<3 chars!) across all 3 generations
        p_lock = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "锁"])
        self.assertEqual(p_lock.returncode, 0, p_lock.stderr)
        res_lock = self.parse_json(p_lock)
        self.assertEqual([a["cid"] for a in res_lock["ancestors_scanned"]], [g1, g2, g3])
        hit_gens = {h["generation"] for h in res_lock["hits"]}
        self.assertEqual(hit_gens, {1, 2, 3}, f"Expected hits across all 3 gens, got: {res_lock['hits']}")

        # 2. 2-char Chinese query "交接" via --doc + --cid
        p_ho = self.run_plugin_cli("search_lineage.py", ["search", "--doc", str(doc_g2), "--cid", g3, "--query", "交接"])
        self.assertEqual(p_ho.returncode, 0, p_ho.stderr)
        res_ho = self.parse_json(p_ho)
        self.assertGreaterEqual(res_ho["total_hits"], 3)

        # 3. Corrupted chunks/ file MUST NEVER be read (0 hits for POISON_CHUNK_ONLY_TOKEN)
        p_poison = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "POISON_CHUNK_ONLY_TOKEN"])
        self.assertEqual(p_poison.returncode, 0, p_poison.stderr)
        self.assertEqual(self.parse_json(p_poison)["total_hits"], 0)

        # 4. --regex & --types & --max-hits truncation
        p_re = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", r"ERR-[0-9]{4}", "--regex"])
        self.assertEqual(p_re.returncode, 0, p_re.stderr)
        res_re = self.parse_json(p_re)
        self.assertEqual(res_re["total_hits"], 2)

        p_gen = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", r"ERR-[0-9]{4}", "--regex", "--types", "GENERIC"])
        res_gen = self.parse_json(p_gen)
        self.assertEqual(res_gen["total_hits"], 1)
        self.assertEqual(res_gen["hits"][0]["type"], "GENERIC")

        p_cs = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "CaseMarker", "--case-sensitive"])
        self.assertEqual(self.parse_json(p_cs)["total_hits"], 1)
        p_cs_miss = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "CASEMARKER", "--case-sensitive"])
        self.assertEqual(self.parse_json(p_cs_miss)["total_hits"], 0)

        p_cap = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "锁", "--max-hits", "1"])
        res_cap = self.parse_json(p_cap)
        self.assertEqual(len(res_cap["hits"]), 1)
        self.assertTrue(res_cap["truncated"])
        self.assertGreaterEqual(res_cap["total_hits"], 3)

    def test_search_and_read_recover_generic_tool_name(self) -> None:
        _, g2, g3, _ = self._seed_3gen_lineage()

        p_cmd = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "UNIQUE_CMD_HIT"])
        self.assertEqual(p_cmd.returncode, 0, p_cmd.stderr)
        hits_cmd = self.parse_json(p_cmd)["hits"]
        self.assertEqual(len(hits_cmd), 1)
        self.assertEqual(hits_cmd[0]["tool_name"], "run_command")

        p_file = self.run_plugin_cli("search_lineage.py", ["search", "--cid", g3, "--query", "UNIQUE_FILE_HIT"])
        hits_file = self.parse_json(p_file)["hits"]
        self.assertEqual(len(hits_file), 1)
        self.assertEqual(hits_file[0]["tool_name"], "read_file")

        # read also recovers tool_name for GENERIC steps
        p_rd = self.run_plugin_cli("search_lineage.py", ["read", "--cid", g2, "--start", "0", "--end", "2"])
        self.assertEqual(p_rd.returncode, 0, p_rd.stderr)
        steps = self.parse_json(p_rd)["steps"]
        self.assertEqual([s["tool_name"] for s in steps], [None, "run_command", "read_file"])

    def test_read_step_range_strips_thinking_and_truncates_max_chars(self) -> None:
        cid = "cid-read-range"
        entries = [
            {"step_index": 0, "type": "USER_INPUT", "content": "step 0 text"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "step 1 body " + ("A" * 180), "thinking": "SECRET_THINKING_STEP_1"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "step 2 body " + ("B" * 180), "thinking": "SECRET_THINKING_STEP_2"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "step 3 body " + ("C" * 180), "thinking": "SECRET_THINKING_STEP_3"},
            {"step_index": 4, "type": "USER_INPUT", "content": "step 4 outside"},
        ]
        self.write_transcript(cid, [], full_entries=entries)

        # Default read strips thinking
        p_def = self.run_plugin_cli("search_lineage.py", ["read", "--cid", cid, "--start", "1", "--end", "3"])
        self.assertEqual(p_def.returncode, 0, p_def.stderr)
        res_def = self.parse_json(p_def)
        self.assertEqual([s["step_index"] for s in res_def["steps"]], [1, 2, 3])
        self.assertFalse(res_def["truncated"])
        self.assertNotIn("SECRET_THINKING_STEP_", json.dumps(res_def))

        # --include-thinking retains thinking
        p_thk = self.run_plugin_cli("search_lineage.py", ["read", "--cid", cid, "--start", "1", "--end", "2", "--include-thinking"])
        res_thk = self.parse_json(p_thk)
        self.assertEqual(res_thk["steps"][0].get("thinking"), "SECRET_THINKING_STEP_1")

        # --max-chars triggers safe truncation
        p_cap = self.run_plugin_cli("search_lineage.py", ["read", "--cid", cid, "--start", "1", "--end", "3", "--max-chars", "250"])
        res_cap = self.parse_json(p_cap)
        self.assertTrue(res_cap["truncated"])
        self.assertEqual(len(res_cap["steps"]), 1)

    def test_readonly_smoke_search_lineage_on_real_coordinator_session(self) -> None:
        if not REAL_COORDINATOR_CID:
            self.skipTest("Set AGY_SMOKE_TEST_CID to run optional local real-transcript smoke test")
        real_brain = pathlib.Path.home() / ".gemini" / "antigravity" / "brain"
        real_conv_dir = real_brain / REAL_COORDINATOR_CID
        real_logs = real_conv_dir / ".system_generated" / "logs"
        if not ((real_logs / "transcript_full.jsonl").is_file() or (real_logs / "transcript.jsonl").is_file()):
            self.skipTest(f"Real coordinator transcript not found under {real_logs}")

        real_scratch = real_conv_dir / "scratch"
        before_scratch = set(real_scratch.iterdir()) if real_scratch.exists() else set()

        p_srch = self.run_plugin_cli(
            "search_lineage.py",
            [
                "search",
                "--cid",
                REAL_COORDINATOR_CID,
                "--query",
                "交接",
                "--max-hits",
                "5",
                "--db",
                str(self.db_path),
                "--brain-root",
                str(real_brain),
            ],
        )
        self.assertEqual(p_srch.returncode, 0, f"search smoke failed: {p_srch.stderr}")
        res_srch = self.parse_json(p_srch)
        self.assertGreaterEqual(res_srch["total_hits"], 1)
        self.assertLessEqual(len(res_srch["hits"]), 5)

        p_rd = self.run_plugin_cli(
            "search_lineage.py",
            [
                "read",
                "--cid",
                REAL_COORDINATOR_CID,
                "--start",
                "0",
                "--end",
                "2",
                "--max-chars",
                "4000",
                "--brain-root",
                str(real_brain),
            ],
        )
        self.assertEqual(p_rd.returncode, 0, f"read smoke failed: {p_rd.stderr}")
        res_rd = self.parse_json(p_rd)
        self.assertGreaterEqual(len(res_rd["steps"]), 1)

        after_scratch = set(real_scratch.iterdir()) if real_scratch.exists() else set()
        self.assertEqual(before_scratch, after_scratch, "Read-only smoke must never modify real brain directory")


# =============================================================================
# 5. Phase 2 Red-Team Regression Suite (#51, #52, #57)
# =============================================================================


class TestPhase2RedTeamRegressions(Phase2IsolatedTestCase):
    def test_custom_orchestrator_192kb_40plus_steps_plan_mode_beyond_64kb_and_deferred_handoff(self) -> None:
        """P0-1 (12) + P0-2 (13): Plan mode is off pushed beyond 64KB tail window across 45 steps."""
        cid = "cid-rt-custom-orch-192k"
        entries: list[dict[str, Any]] = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": _iso_utc(-600),
                "content": (
                    "<USER_REQUEST>\n自定义 Orchestrator 长任务开发\n</USER_REQUEST>\n"
                    "<USER_SETTINGS_CHANGE>\n"
                    "The user changed setting `Model Selection` from None to Gemini 4 Carbon (High).\n"
                    "</USER_SETTINGS_CHANGE>"
                ),
            },
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 18000, "cache_read_tokens": 20000, "output_tokens": 400, "content": "规划方案。"},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Plan mode is off."},
        ]
        # 42 realistic multi-KB execution steps pushing step 2 completely past the 64KB tail window (>210KB total)
        step_idx = 3
        for i in range(42):
            entries.append({
                "step_index": step_idx,
                "source": "MODEL",
                "type": "GENERIC" if i % 2 == 0 else "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-carbon-high" if i % 2 else None,
                "input_tokens": 20000 if i % 2 else None,
                "cache_read_tokens": (220000 + i * 3500) if i % 2 else None,
                "output_tokens": 300 if i % 2 else None,
                "content": f"Execution step {i}: " + ("代码修改与编译输出日志内容 " * 140),
            })
            step_idx += 1

        # Final planner step at 365k + new explicit USER_INPUT re-entering Plan mode!
        entries.append({
            "step_index": step_idx,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-4-carbon-high",
            "input_tokens": 20000,
            "cache_read_tokens": 345000,
            "output_tokens": 500,
            "content": "阶段一全部执行完毕。",
        })
        step_idx += 1
        entries.append({
            "step_index": step_idx,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "<USER_REQUEST>\n进入下一阶段详细设计\n</USER_REQUEST>",
        })
        tr_p = self.write_transcript(cid, entries)
        self.assertGreater(tr_p.stat().st_size, 200 * 1024, "Expected >200KB multi-step transcript")

        hook_payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "rootConversationId": cid,
            "modelName": "gemini-4-carbon-high",  # Custom Orchestrator has NO 'orchestrator' in modelName!
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        }

        # 1st PreInvocation: MUST detect in_plan_mode=True beyond 64KB, emit ONLY plan-mode exit guidance (NO contradictory command!)
        p1 = self.run_hook(hook_payload)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        out1 = self.parse_json(p1)
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("exit_plan_mode", msg1)
        self.assertNotIn("--doc", msg1, "Blocked plan-mode reminder must NOT embed contradictory immediate handoff command")

        st1 = json.loads((self.conv_dir(cid) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
        self.assertTrue(st1.get("orchestrator_detected"))
        self.assertTrue(st1.get("tier1_plan_reminded"))
        self.assertFalse(st1.get("tier1_reminded", False), "Plan-mode block must NOT burn tier1_reminded")

        # Exit plan mode -> 2nd PreInvocation MUST now emit formal one-shot T1 handoff command + ask_question ban!
        step_idx += 1
        entries.append({"step_index": step_idx, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "Plan mode is off."})
        step_idx += 1
        entries.append({
            "step_index": step_idx,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "model": "gemini-4-carbon-high",
            "input_tokens": 20000,
            "cache_read_tokens": 350000,
            "output_tokens": 500,
            "content": "已退出规划轮。",
        })
        self.write_transcript(cid, entries)

        p2 = self.run_hook(hook_payload)
        out2 = self.parse_json(p2)
        msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(str(PLUGIN_SCRIPTS_DIR / "agy_new_context.py"), msg2)
        self.assertIn("--doc", msg2)
        self.assertIn("ask_question", msg2)

        # 3rd PreInvocation -> deduplicated {}
        p3 = self.run_hook(hook_payload)
        self.assertEqual(self.parse_json(p3), {})

    def test_user_explicit_discussing_swarm_worker_not_exempt_and_swarm_block_does_not_burn_tier1(self) -> None:
        """P1-1 (12) + P0-2 (13) + P1-3 (12): USER_EXPLICIT discussing <swarm_worker> & pure Swarm block separation."""
        cid = "cid-rt-swarm-sep"
        entries = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "content": "<USER_REQUEST>\n请帮我检查 <swarm_worker> 和 [subagent] 标签在 hook_entry.py 中的豁免规则。\n</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-carbon-high",
                "input_tokens": 20000,
                "cache_read_tokens": 345000,
                "output_tokens": 600,
                "content": "正在分析。",
            },
        ]
        tr_p = self.write_transcript(cid, entries, pad_to_bytes=210000)
        self.write_members_json(
            cid,
            {
                "coordinator": {"conversation_id": cid, "role": "coordinator", "killed": False},
                "worker-live": {"conversation_id": "cid-wl", "role": "worker", "phase": "RUNNING", "killed": False},
            },
        )
        # Omit rootConversationId so _classify_session_head genuinely runs on step 0!
        payload = {
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        }

        # 1st PreInvocation: NOT exempted! Emits pure Swarm block (no contradictory --doc command), does NOT burn tier1_reminded!
        p1 = self.run_hook(payload)
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        out1 = self.parse_json(p1)
        self.assertTrue(out1.get("injectSteps"), "USER_EXPLICIT mentioning <swarm_worker> must NOT be exempted")
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("worker-live", msg1)
        self.assertNotIn("--doc", msg1, "Active Swarm block must NOT append contradictory immediate handoff command")

        st1 = json.loads((self.conv_dir(cid) / "scratch" / "ctx_state.json").read_text(encoding="utf-8"))
        self.assertFalse(st1.get("exempt"))
        self.assertTrue(st1.get("tier1_swarm_reminded"))
        self.assertFalse(st1.get("tier1_reminded", False))

        # Repeated PreInvocation while Swarm still active -> deduplicated {} (no spam!)
        p1_dup = self.run_hook(payload)
        self.assertEqual(self.parse_json(p1_dup), {})

        # Once all Swarm workers are killed -> formal T1 handoff command fires once with ask_question ban!
        self.write_members_json(
            cid,
            {
                "coordinator": {"conversation_id": cid, "role": "coordinator", "killed": False},
                "worker-live": {"conversation_id": "cid-wl", "role": "worker", "phase": "KILLED", "killed": True},
            },
        )
        p2 = self.run_hook(payload)
        out2 = self.parse_json(p2)
        msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(str(PLUGIN_SCRIPTS_DIR / "agy_new_context.py"), msg2)
        self.assertIn("--doc", msg2)
        self.assertIn("ask_question", msg2)

        # Next PreInvocation -> deduplicated {}
        p3 = self.run_hook(payload)
        self.assertEqual(self.parse_json(p3), {})

    def test_human_revisit_beyond_64kb_40plus_steps_and_unlink_failure_never_kills_live_session(self) -> None:
        """P1-2 (12): Revisit >64KB (45 steps) ago & lingering lock after revisit never terminates live session."""
        cid = "cid-rt-revisit-deep"
        new_cid = "cid-rt-revisit-g2"
        entries: list[dict[str, Any]] = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n原始任务\n</USER_REQUEST>"},
            {"step_index": 8, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 500, "content": "已换窗"},
            # User explicitly revisited at step 12 (> committed_step_index=10)
            {"step_index": 12, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n我回来继续问一个只读问题\n</USER_REQUEST>"},
        ]
        # Append 45 heavy tool/planner steps (>160KB) AFTER step 12 so step 12 is far outside the 64KB tail!
        for i in range(45):
            entries.append({
                "step_index": 13 + i,
                "source": "MODEL",
                "type": "GENERIC" if i % 2 == 0 else "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-carbon-high" if i % 2 else None,
                "input_tokens": 20000 if i % 2 else None,
                "cache_read_tokens": 250000 if i % 2 else None,
                "content": f"Post-revisit step {i}: " + ("历史排查输出细节 " * 150),
            })
        tr_p = self.write_transcript(cid, entries)
        self.assertGreater(tr_p.stat().st_size, 150 * 1024)

        # Commit lock (committed_step_index=10) -> writes handed_off.lock
        lineage_db.acquire_preparing_lease(cid, "inner", "hreq_deep_rev", db_path=self.db_path)
        lineage_db.mark_lock_created(cid, "hreq_deep_rev", new_cid, db_path=self.db_path)
        lineage_db.commit_handoff(
            cid, new_cid, "hreq_deep_rev", generation=2, project_id="proj-phase2",
            model_requested="gemini-4-carbon-high", orchestrator_enabled=False,
            committed_step_index=10, brain_root=self.brain_root, new_title="新会话 (续2)", db_path=self.db_path,
        )
        lock_path = self.conv_dir(cid) / "scratch" / "handed_off.lock"
        saved_lock_text = lock_path.read_text(encoding="utf-8")

        # 1st PreInvocation: progressive tail scan finds step 12 (>10), transitions DB to revisited, allows & warns!
        p1 = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        out1 = self.parse_json(p1)
        self.assertNotEqual(out1.get("terminationBehavior"), "terminate")
        self.assertIn(f"[新会话 (续2)](conversation://{new_cid})", out1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(lineage_db.inspect_lock(cid, db_path=self.db_path)["state"], "revisited")

        # Simulate Windows unlink failure leaving handed_off.lock behind on disk!
        # Neither PreInvocation nor PostInvocation may terminate the live revisited session!
        lock_path.write_text(saved_lock_text, encoding="utf-8")
        p_post = self.run_hook({
            "hookEventName": "PostInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertEqual(self.parse_json(p_post), {}, "PostInvocation must NOT kill an already-revisited live session")

        lock_path.write_text(saved_lock_text, encoding="utf-8")
        p_pre = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid,
            "artifactDirectoryPath": str(self.conv_dir(cid)),
            "transcriptPath": str(tr_p),
        })
        self.assertNotEqual(self.parse_json(p_pre).get("terminationBehavior"), "terminate")

    def test_agy_new_context_transient_timeout_retries_rc1_never_sets_sandbox_blocked(self) -> None:
        """P0-2 (12): Transient TimeoutError retries once, returns rc=1, and NEVER persists sandbox_blocked=True."""
        cid = "cid-rt-timeout"
        self.mock_ls.add_conversation(cid, project_id="proj-phase2", title="超时测试")
        self.write_transcript(
            cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n测试超时\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 400},
            ],
        )
        doc = self.scratch_dir / "timeout_doc.md"
        self.write_handoff_doc(doc)

        # Delay 3.5s exceeds both 1.0s initial probe and 2.5s/3.0s retry
        self.mock_ls.reset_calls()
        self.mock_ls.set_delay("GetConversation", 3.5, cid=cid)
        try:
            proc = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid], timeout=20.0)
        finally:
            self.mock_ls.set_delay("GetConversation", None, cid=cid)

        self.assertEqual(proc.returncode, 1, f"Transient timeout must exit rc=1 (retryable), got rc={proc.returncode}: {proc.stdout}\n{proc.stderr}")
        out = self.parse_json(proc)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "ls_probe_timeout")
        self.assertTrue(out.get("retryable"))
        self.assertEqual(len(self.mock_ls.get_calls("GetConversation")), 2, "Expected initial probe + 1 retry")

        ctx_state_path = self.conv_dir(cid) / "scratch" / "ctx_state.json"
        if ctx_state_path.exists():
            st = json.loads(ctx_state_path.read_text(encoding="utf-8"))
            self.assertFalse(st.get("sandbox_blocked", False), "Transient timeout must NEVER permanently set sandbox_blocked=True")

    def test_agy_new_context_created_recovery_skips_doc_overwrite_and_already_committed_ignores_stale_doc(self) -> None:
        """P0-3 (12) + P1-6 (12): created recovery skips Step 3b/5; already_committed bypasses stale min_mtime."""
        cid = "cid-rt-rec-skip"
        pre_new = "cid-rt-precreated-g2"
        self.mock_ls.add_conversation(cid, project_id="proj-phase2", title="恢复保护", pinned=True)
        self.mock_ls.add_conversation(pre_new, project_id="proj-phase2", title="恢复保护 (续2)", pinned=False)
        self.write_transcript(
            cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n原始任务\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 400},
            ],
        )
        canonical_doc = self.handoffs_dir / cid / "gen1.md"
        original_sentinel = _sample_six_section_handoff_md("\nORIGINAL_CANONICAL_DOC_MUST_NOT_BE_OVERWRITTEN\n")
        self.write_handoff_doc(canonical_doc, original_sentinel)
        original_bytes = canonical_doc.read_bytes()

        different_doc = self.scratch_dir / "different_doc.md"
        self.write_handoff_doc(different_doc, _sample_six_section_handoff_md("\nDIFFERENT_DOC_BODY\n"))

        lineage_db.acquire_preparing_lease(cid, "outer", "hreq_rt_skip", doc_path=str(canonical_doc), db_path=self.db_path)
        lineage_db.mark_lock_created(cid, "hreq_rt_skip", pre_new, db_path=self.db_path)

        # Call with a DIFFERENT --doc AND a MISSING --prompt-file -> must succeed & NOT touch canonical_doc!
        missing_pf = self.scratch_dir / "missing_prompt.txt"
        self.mock_ls.reset_calls()
        p_rec = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(different_doc), "--cid", cid, "--prompt-file", str(missing_pf)],
        )
        self.assertEqual(p_rec.returncode, 0, f"created recovery failed: {p_rec.stderr}\n{p_rec.stdout}")
        d_rec = self.parse_json(p_rec)
        self.assertTrue(d_rec["recovered_from_created"])
        self.assertEqual(d_rec["handoff_initiator"], "outer")
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)
        self.assertEqual(canonical_doc.read_bytes(), original_bytes, "created recovery MUST NOT overwrite canonical_doc!")

        # Now make different_doc 2 hours STALE -> already_committed MUST still exit rc=0!
        stale_ts = time.time() - 7200
        os.utime(different_doc, (stale_ts, stale_ts))
        p_stale = self.run_plugin_cli("agy_new_context.py", ["--doc", str(different_doc), "--cid", cid])
        self.assertEqual(p_stale.returncode, 0, f"already_committed must not be blocked by stale doc: {p_stale.stdout}")
        self.assertTrue(self.parse_json(p_stale)["already_committed"])

    def test_standalone_plugin_preserves_silent_voice_clause_and_voice_mode_cli_and_orch_dual_notice(self) -> None:
        """P0-1 (13) + P1-1 (13): Standalone silent doc preserved; --voice-mode silent works; Orchestrator dual notice."""
        # Subtest A: Standalone (no monitor in DB), doc explicitly declares silent mode -> MUST NOT overwrite to daytime!
        cid_a = "cid-rt-standalone-silent"
        self.mock_ls.add_conversation(cid_a, project_id="proj-phase2", title="独立夜间任务", pinned=True)
        self.write_transcript(
            cid_a,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n夜间自动执行测试\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 500},
            ],
        )
        doc_a = self.scratch_dir / "standalone_silent.md"
        doc_a_content = _sample_six_section_handoff_md(
            f"\n{_common.HANDOFF_PROMPT_BEGIN}\n"
            "请读完交接文档后直接从断点继续推进（夜间全程静音，不调用语音播报），切勿打扰用户。\n"
            f"{_common.HANDOFF_PROMPT_END}\n"
        )
        self.write_handoff_doc(doc_a, doc_a_content)

        self.mock_ls.reset_calls()
        p_a = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_a), "--cid", cid_a])
        self.assertEqual(p_a.returncode, 0, f"{p_a.stderr}\n{p_a.stdout}")
        out_a = self.parse_json(p_a)
        self.assertIn("Overnight silent mode", out_a["voice_clause"])
        prompt_a = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("Overnight silent mode", prompt_a)
        self.assertNotIn("Daytime voice alerts", prompt_a)
        self.assertNotIn("白天照常语音提醒", prompt_a)

        # Subtest B: --voice-mode silent + Orchestrator -> dual Phase 0 Verification 4 notice in final_prompt AND handed_off.lock!
        cid_b = "cid-rt-orch-dual"
        self.mock_ls.add_conversation(cid_b, project_id="proj-phase2", title="编排器任务", pinned=True)
        self.write_transcript(
            cid_b,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n架构开发\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-pro-orchestrator", "input_tokens": 20000, "cache_read_tokens": 200000, "output_tokens": 400},
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "Plan mode is off."},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 500},
            ],
        )
        doc_b = self.scratch_dir / "orch_dual.md"
        self.write_handoff_doc(doc_b)

        self.mock_ls.reset_calls()
        p_b = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_b), "--cid", cid_b, "--voice-mode", "silent"])
        self.assertEqual(p_b.returncode, 0, f"{p_b.stderr}\n{p_b.stdout}")
        out_b = self.parse_json(p_b)
        self.assertIn("Overnight silent mode", out_b["voice_clause"])

        prompt_b = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("Plan mode", prompt_b, "Orchestrator continuation final_prompt must include Phase 0 Verification 4 notice")
        self.assertIn("Overnight silent mode", prompt_b)

        lock_b = json.loads((self.conv_dir(cid_b) / "scratch" / "handed_off.lock").read_text(encoding="utf-8"))
        self.assertIn("Plan mode", lock_b.get("orchestrator_plan_mode_note") or "", "handed_off.lock must carry orchestrator_plan_mode_note for PostInvocation card")

    def test_search_lineage_max_chars_counts_tool_calls_system_msg_crlf_revert_and_bad_args(self) -> None:
        """P1-4 & P1-5 (12): tool_calls budget cap, SYSTEM_MESSAGE preservation, CRLF snippet, Revert ordering, bad args."""
        cid = "cid-rt-search-edge"
        big_arg = "BIG_WRITE_CONTENT_" + ("Z" * 40000)
        crlf_body = ("第一行说明文本\r\n" * 30) + "关键定位词：CRLF_TARGET_TOKEN_99\r\n" + ("尾部日志\r\n" * 20)

        # Includes: 40KB tool_calls, SYSTEM_MESSAGE between GENERIC steps, CRLF content, and Revert step_index (5 -> 2 -> 3)
        full_entries = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "created_at": _iso_utc(-500),
                "content": "写入超大文件并并行调用工具",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": "big.py", "Content": big_arg}},
                    {"name": "read_file", "args": {"Path": "cfg.json"}},
                ],
            },
            {"step_index": 1, "type": "GENERIC", "created_at": _iso_utc(-490), "content": "WRITE_STEP_DONE"},
            {"step_index": 5, "type": "SYSTEM_MESSAGE", "created_at": _iso_utc(-485), "content": "[Message] async notification arrived mid-batch"},
            # Revert / out-of-order step_index (2, 3 come AFTER step_index 5!)
            {"step_index": 2, "type": "GENERIC", "created_at": _iso_utc(-480), "content": "PARALLEL_READ_HIT: " + crlf_body},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": _iso_utc(-470), "content": "STEP_3_AFTER_REVERT_OK"},
        ]
        self.write_transcript(cid, [], full_entries=full_entries)

        # 1. read --max-chars 500 with 40KB tool_calls MUST cap output and set truncated=True
        p_cap = self.run_plugin_cli("search_lineage.py", ["read", "--cid", cid, "--start", "0", "--end", "1", "--max-chars", "500"])
        self.assertEqual(p_cap.returncode, 0, p_cap.stderr)
        res_cap = self.parse_json(p_cap)
        self.assertTrue(res_cap["truncated"], "40KB tool_calls must trigger truncated=True under --max-chars 500")
        self.assertLess(len(p_cap.stdout), 3000, f"Output exploded despite --max-chars 500: len={len(p_cap.stdout)}")

        # 2. SYSTEM_MESSAGE mid-batch must NOT clear pending tool_calls -> step 2 GENERIC recovers tool_name='read_file'
        #    AND CRLF snippet must contain exact matched token!
        p_crlf = self.run_plugin_cli("search_lineage.py", ["search", "--cid", cid, "--query", "CRLF_TARGET_TOKEN_99", "--context-chars", "80"])
        self.assertEqual(p_crlf.returncode, 0, p_crlf.stderr)
        hits = self.parse_json(p_crlf)["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["tool_name"], "read_file", "Mid-batch SYSTEM_MESSAGE must not wipe pending tool_name alignment")
        self.assertIn("CRLF_TARGET_TOKEN_99", hits[0]["snippet"], "CRLF offset bug dropped matched token from snippet")

        # 3. Revert non-monotonic step_index (0, 1, 5, 2, 3) -> read --start 0 --end 4 must NOT early-break at step 5!
        p_rev = self.run_plugin_cli("search_lineage.py", ["read", "--cid", cid, "--start", "1", "--end", "4"])
        self.assertEqual(p_rev.returncode, 0, p_rev.stderr)
        rev_steps = self.parse_json(p_rev)["steps"]
        self.assertEqual([s["step_index"] for s in rev_steps], [1, 2, 3])
        self.assertEqual(rev_steps[1]["tool_name"], "read_file")

        # 4. Bad args: invalid --regex, empty --query, and --start > --end -> rc=2 + structured JSON error
        for bad_args in (
            ["search", "--cid", cid, "--query", "[unclosed", "--regex"],
            ["search", "--cid", cid, "--query", ""],
            ["read", "--cid", cid, "--start", "5", "--end", "2"],
        ):
            with self.subTest(bad_args=bad_args):
                p_bad = self.run_plugin_cli("search_lineage.py", bad_args)
                self.assertEqual(p_bad.returncode, 2, f"Expected rc=2 for {bad_args}, got {p_bad.returncode}")
                err_obj = json.loads(p_bad.stderr.strip())
                self.assertIn("error", err_obj)

    def test_revisited_session_blocks_branch_by_default_and_allow_branch_permits(self) -> None:
        """#64/#67: revisited old session refuses accidental branch by default; --allow-branch explicitly permits."""
        cid = "cid-rt-rev-branch"
        prev_new_cid = "cid-rt-rev-prev-g2"
        self.mock_ls.add_conversation(cid, project_id="proj-phase2", title="旧代主线", pinned=True)
        self.mock_ls.add_conversation(prev_new_cid, project_id="proj-phase2", title="旧代主线 (续2)", pinned=True)
        self.write_transcript(
            cid,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n原始主线任务\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 500},
            ],
        )
        # Commit Gen 1 -> Gen 2, then mark revisited (simulating explicit human revisit)
        lineage_db.acquire_preparing_lease(cid, "inner", "hreq_rev_br0", db_path=self.db_path)
        lineage_db.mark_lock_created(cid, "hreq_rev_br0", prev_new_cid, db_path=self.db_path)
        lineage_db.commit_handoff(
            cid,
            prev_new_cid,
            "hreq_rev_br0",
            generation=2,
            project_id="proj-phase2",
            model_requested="gemini-4-carbon-high",
            orchestrator_enabled=False,
            db_path=self.db_path,
        )
        self.assertTrue(lineage_db.mark_lock_revisited(cid, db_path=self.db_path))

        doc = self.scratch_dir / "rev_branch_doc.md"
        self.write_handoff_doc(doc)

        # Default (without --allow-branch) -> rc=2 revisited_session_branch_forbidden, 0 CreateConversation calls
        self.mock_ls.reset_calls()
        p_blk = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid])
        self.assertEqual(p_blk.returncode, 2, f"Expected rc=2 on revisited session without --allow-branch: {p_blk.stdout}\n{p_blk.stderr}")
        d_blk = self.parse_json(p_blk)
        self.assertFalse(d_blk["ok"])
        self.assertEqual(d_blk["reason"], "revisited_session_branch_forbidden")
        self.assertEqual(d_blk.get("previous_new_cid"), prev_new_cid)
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

        # Explicit --allow-branch -> rc=0, spawns and commits new branch session cleanly
        p_ok = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc), "--cid", cid, "--allow-branch"])
        self.assertEqual(p_ok.returncode, 0, f"Expected rc=0 with --allow-branch: {p_ok.stderr}\n{p_ok.stdout}")
        d_ok = self.parse_json(p_ok)
        self.assertTrue(d_ok["ok"])
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 1)
        self.assertNotEqual(d_ok["new_cid"], prev_new_cid)
        lock_after = lineage_db.inspect_lock(cid, db_path=self.db_path)
        assert lock_after is not None
        self.assertEqual(lock_after["state"], "committed")
        self.assertEqual(lock_after["new_cid"], d_ok["new_cid"])

    def test_six_sections_relaxed_4of6_passes_with_warnings_and_under_4_rejected(self) -> None:
        """#64/#67: <4 sections rejected (rc=2); 4/6 & 5/6 pass (rc=0) with partial_six_sections warning; 6/6 warnings=[]."""
        def _seed_session(cid: str) -> None:
            self.mock_ls.add_conversation(cid, project_id="proj-phase2", title=f"Doc Check {cid}", pinned=True)
            self.write_transcript(
                cid,
                [
                    {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n测试六节校验\n</USER_REQUEST>"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 340000, "output_tokens": 400},
                ],
            )

        # 1. Only 3/6 sections -> rejected with rc=2 invalid_handoff_doc
        cid_3 = "cid-rt-sec-3of6"
        _seed_session(cid_3)
        doc_3 = self.scratch_dir / "sec_3of6.md"
        self.write_handoff_doc(
            doc_3,
            "# 交接文档（缺 3 节）\n\n"
            "## 1. 遇到的困难或问题，以及如何处理或解决\n- 已修复超时问题。\n\n"
            "## 2. 提出、尝试或搁置的方案、选项、思路，以及原因\n- 采纳 C-Lite。\n\n"
            "## 4. 当前进展：已覆盖、已定、已完成的内容\n- 已完成核心开发。\n",
        )
        self.mock_ls.reset_calls()
        p3 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_3), "--cid", cid_3])
        self.assertEqual(p3.returncode, 2, f"Expected rc=2 for 3/6 sections: {p3.stdout}")
        d3 = self.parse_json(p3)
        self.assertFalse(d3["ok"])
        self.assertEqual(d3["reason"], "invalid_handoff_doc")
        self.assertEqual(len(d3.get("sections_found") or []), 3)
        self.assertEqual(len(d3.get("missing_sections") or []), 3)
        self.assertEqual(len(self.mock_ls.get_calls("CreateConversation")), 0)

        # 2. 4/6 sections -> passes (rc=0) with partial_six_sections warning
        cid_4 = "cid-rt-sec-4of6"
        _seed_session(cid_4)
        doc_4 = self.scratch_dir / "sec_4of6.md"
        self.write_handoff_doc(
            doc_4,
            "# 交接文档（4/6 节）\n\n"
            "## 1. 遇到的困难或问题，以及如何处理或解决\n- 已修复超时问题。\n\n"
            "## 3. 用户要求、决定、同意、排除的事项，以及确立的偏好、约束、边界\n- 仅用标准库。\n\n"
            "## 4. 当前进展：已覆盖、已定、已完成的内容\n- 已完成核心开发。\n\n"
            "## 5. 未决、未解决、已承诺或预期接下来发生的事项\n- 跑回归测试。\n",
        )
        p4 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_4), "--cid", cid_4])
        self.assertEqual(p4.returncode, 0, f"Expected rc=0 for 4/6 sections: {p4.stderr}\n{p4.stdout}")
        d4 = self.parse_json(p4)
        self.assertTrue(d4["ok"])
        self.assertTrue(d4.get("warnings"), f"Expected non-empty warnings for 4/6 sections: {d4}")
        self.assertTrue(any("partial_six_sections" in str(w) for w in d4["warnings"]), f"Missing partial_six_sections in {d4['warnings']}")

        # 3. 5/6 sections -> passes (rc=0) with partial_six_sections warning
        cid_5 = "cid-rt-sec-5of6"
        _seed_session(cid_5)
        doc_5 = self.scratch_dir / "sec_5of6.md"
        self.write_handoff_doc(
            doc_5,
            "# 交接文档（5/6 节）\n\n"
            "## 1. 遇到的困难或问题，以及如何处理或解决\n- 已修复。\n\n"
            "## 2. 提出、尝试或搁置的方案、选项、思路，以及原因\n- 采纳 C-Lite。\n\n"
            "## 3. 用户要求、决定、同意、排除的事项，以及确立的偏好、约束、边界\n- 仅用标准库。\n\n"
            "## 4. 当前进展：已覆盖、已定、已完成的内容\n- 已完成核心开发。\n\n"
            "## 5. 未决、未解决、已承诺或预期接下来发生的事项\n- 跑回归测试。\n",
        )
        p5 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_5), "--cid", cid_5])
        self.assertEqual(p5.returncode, 0, f"Expected rc=0 for 5/6 sections: {p5.stderr}\n{p5.stdout}")
        d5 = self.parse_json(p5)
        self.assertTrue(d5["ok"])
        self.assertTrue(any("partial_six_sections" in str(w) for w in d5.get("warnings") or []))

        # 4. Complete 6/6 sections -> passes (rc=0) with warnings == []
        cid_6 = "cid-rt-sec-6of6"
        _seed_session(cid_6)
        doc_6 = self.scratch_dir / "sec_6of6.md"
        self.write_handoff_doc(doc_6)
        p6 = self.run_plugin_cli("agy_new_context.py", ["--doc", str(doc_6), "--cid", cid_6])
        self.assertEqual(p6.returncode, 0, f"Expected rc=0 for 6/6 sections: {p6.stderr}\n{p6.stdout}")
        d6 = self.parse_json(p6)
        self.assertTrue(d6["ok"])
        self.assertEqual(d6.get("warnings"), [])

    def test_bilingual_i18n_en_default_vs_zh_cn_hooks_rollover_and_docs(self) -> None:
        """Verify out-of-the-box English default, zh-CN via thresholds.json/env/CLI, English 6-section docs, and doc cross-links."""
        # 1. Repository bilingual doc cross-links
        doc_pairs = (
            (WORKSPACE_ROOT / "README.md", WORKSPACE_ROOT / "README.zh-CN.md", "README.zh-CN.md", "README.md"),
            (PLUGIN_ROOT / "README.md", PLUGIN_ROOT / "README.zh-CN.md", "README.zh-CN.md", "README.md"),
            (
                WORKSPACE_ROOT / "docs" / "phase0_verification_report.md",
                WORKSPACE_ROOT / "docs" / "phase0_verification_report.zh-CN.md",
                "phase0_verification_report.zh-CN.md",
                "phase0_verification_report.md",
            ),
        )
        for en_path, zh_path, en_expect_link, zh_expect_link in doc_pairs:
            with self.subTest(doc=en_path.name):
                self.assertTrue(en_path.is_file(), f"Missing English doc: {en_path}")
                self.assertTrue(zh_path.is_file(), f"Missing zh-CN doc: {zh_path}")
                self.assertIn(en_expect_link, en_path.read_text(encoding="utf-8"))
                self.assertIn(zh_expect_link, zh_path.read_text(encoding="utf-8"))

        # 2. Default English hooks (T1/T2 + PostInvocation jump card)
        cid_en = "cid-p2-i18n-en"
        tr_en = self.write_transcript(
            cid_en,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\nKeep pure stdlib.\n</USER_REQUEST>"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 345000, "output_tokens": 500, "content": "Done."},
            ],
            pad_to_bytes=210000,
        )
        p_t1_en = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid_en,
            "rootConversationId": cid_en,
            "artifactDirectoryPath": str(self.conv_dir(cid_en)),
            "transcriptPath": str(tr_en),
        })
        msg_t1_en = self.parse_json(p_t1_en)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[Context Budget Notice · T1 Soft Recommendation", msg_t1_en)
        self.assertIn("ask_question", msg_t1_en)
        self.assertIn("voice-call.ps1", msg_t1_en)

        # English 6-section handoff doc passes agy_new_context.py with warnings=[]
        self.mock_ls.add_conversation(cid_en, project_id="proj-phase2", title="Release Sprint", pinned=True)
        en_doc = self.scratch_dir / "en_six_section.md"
        en_doc.write_text(
            "# Handoff Document\n\n"
            "## 1. Issues Encountered and Resolutions\n- Fixed lock race.\n\n"
            "## 2. Approaches Considered\n- Stdlib only.\n\n"
            "## 3. User Requirements & Constraints\n- Never leak personal paths.\n\n"
            "## 4. Current Progress\n- Runtime i18n implemented.\n\n"
            "## 5. Pending Next Steps\n- Sync and push.\n\n"
            "## 6. Hard-to-Reconstruct Details\n- Default window: 512000.\n",
            encoding="utf-8",
        )
        self.mock_ls.reset_calls()
        p_roll_en = self.run_plugin_cli("agy_new_context.py", ["--doc", str(en_doc), "--cid", cid_en])
        self.assertEqual(p_roll_en.returncode, 0, f"{p_roll_en.stderr}\n{p_roll_en.stdout}")
        d_roll_en = self.parse_json(p_roll_en)
        self.assertEqual(d_roll_en["lang"], "en")
        self.assertEqual(d_roll_en["warnings"], [])
        self.assertEqual(d_roll_en["voice_clause"], _common.VOICE_CLAUSE_DAYTIME_EN)
        self.assertIn("(Cont. 2)", d_roll_en["title"])
        en_prompt_sent = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("### Gen-0 Root Anchor (Non-Negotiable Constraints)", en_prompt_sent)
        self.assertIn("Please read the handoff document", en_prompt_sent)

        # PostInvocation jump card in default English
        p_post_en = self.run_hook({
            "hookEventName": "PostInvocation",
            "conversationId": cid_en,
            "artifactDirectoryPath": str(self.conv_dir(cid_en)),
            "transcriptPath": str(tr_en),
        })
        out_post_en = self.parse_json(p_post_en)
        self.assertEqual(out_post_en["terminationBehavior"], "terminate")
        self.assertIn("automatically handed off", out_post_en["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

        # 3. Simplified Chinese via thresholds.json["lang"] = "zh-CN" and --lang zh-CN
        cfg_file = self.db_path.parent / "thresholds.json"
        cfg_file.write_text(json.dumps({"lang": "zh-CN"}), encoding="utf-8")

        cid_zh = "cid-p2-i18n-zh"
        tr_zh = self.write_transcript(
            cid_zh,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n保留中文提示体验。\n</USER_REQUEST>"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 410000, "output_tokens": 500, "content": "阶段完成。"},
            ],
            pad_to_bytes=210000,
        )
        p_t2_zh = self.run_hook({
            "hookEventName": "PreInvocation",
            "conversationId": cid_zh,
            "rootConversationId": cid_zh,
            "artifactDirectoryPath": str(self.conv_dir(cid_zh)),
            "transcriptPath": str(tr_zh),
        })
        msg_t2_zh = self.parse_json(p_t2_zh)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[上下文预算提醒 · T2 强收尾", msg_t2_zh)

        # Also test AGY_CTX_LANG=zh-CN overriding default and --lang zh-CN on agy_new_context.py (with a dedicated zh-CN 6-section doc)
        zh_doc = self.scratch_dir / "zh_six_section.md"
        self.write_handoff_doc(zh_doc)
        self.mock_ls.add_conversation(cid_zh, project_id="proj-phase2", title="中文主线", pinned=True)
        self.mock_ls.reset_calls()
        p_roll_zh = self.run_plugin_cli(
            "agy_new_context.py",
            ["--doc", str(zh_doc), "--cid", cid_zh, "--lang", "zh-CN", "--voice-mode", "silent"],
        )
        self.assertEqual(p_roll_zh.returncode, 0, f"{p_roll_zh.stderr}\n{p_roll_zh.stdout}")
        d_roll_zh = self.parse_json(p_roll_zh)
        self.assertEqual(d_roll_zh["lang"], "zh-CN")
        self.assertIn("(续2)", d_roll_zh["title"])
        self.assertEqual(d_roll_zh["voice_clause"], _common.VOICE_CLAUSE_SILENT_ZH)
        zh_prompt_sent = self.mock_ls.get_calls("CreateConversation")[0]["payload"]["prompt"][0]["text"]
        self.assertIn("请先完整读取交接文档", zh_prompt_sent)
        self.assertIn("### Gen-0 根锚点（不可遗忘约束）", zh_prompt_sent)
        self.assertIn("夜间全程静音，不调用语音播报", zh_prompt_sent)

        # PostInvocation jump card in zh-CN via thresholds.json
        p_post_zh = self.run_hook({
            "hookEventName": "PostInvocation",
            "conversationId": cid_zh,
            "artifactDirectoryPath": str(self.conv_dir(cid_zh)),
            "transcriptPath": str(tr_zh),
        })
        self.assertIn(
            "此会话已自动交接并续建新会话",
            self.parse_json(p_post_zh)["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
        )

        # PreInvocation revisit notice in zh-CN via AGY_CTX_LANG=zh-CN (step_index > pad_to_bytes committed_step 99990)
        cfg_file.unlink()
        self.write_transcript(
            cid_zh,
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n保留中文提示体验。\n</USER_REQUEST>"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-carbon-high", "input_tokens": 20000, "cache_read_tokens": 410000, "output_tokens": 500, "content": "阶段完成。"},
                {"step_index": 100005, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n我回来查一下历史\n</USER_REQUEST>"},
            ],
        )
        p_rev_zh = self.run_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": cid_zh,
                "artifactDirectoryPath": str(self.conv_dir(cid_zh)),
                "transcriptPath": str(self.transcript_path(cid_zh)),
            },
            extra_env={"AGY_CTX_LANG": "zh-CN"},
        )
        self.assertIn("确认", self.parse_json(p_rev_zh)["injectSteps"][0]["systemMessage"]["systemMessage"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
