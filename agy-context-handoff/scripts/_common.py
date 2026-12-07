#!/usr/bin/env python3
"""Shared core utilities, model resolution, transcript caching, and handoff helpers (V2.1).

Pure Python 3 standard library implementation (zero third-party dependencies).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

DEFAULT_EFFECTIVE_LIMIT = 512000
DEFAULT_TIER1 = 350000
DEFAULT_TIER2 = 420000
DEFAULT_MIN_FLOOR = 220000
DEFAULT_MIN_BYTES = 200000
DEFAULT_THRESHOLD = 450000
DEFAULT_FORCE_INJECT_THRESHOLD = 512000
DEFAULT_MODEL_FALLBACK = "gemini-4-carbon-high"

DEFAULT_LANG = "en"
SUPPORTED_LANGS = ("en", "zh-CN")

VOICE_CLAUSE_DAYTIME_EN = "Daytime voice alerts enabled"
VOICE_CLAUSE_SILENT_EN = "Overnight silent mode, do not invoke voice alerts"
VOICE_CLAUSE_DAYTIME_ZH = "白天照常语音提醒"
VOICE_CLAUSE_SILENT_ZH = "夜间全程静音，不调用语音播报"

_VOICE_CLAUSE_ANY_RE = re.compile(
    r"白天照常语音提醒|夜间全程静音，不调用语音播报|"
    r"Daytime voice alerts enabled|Overnight silent mode,\s*do not invoke voice alerts",
    re.IGNORECASE,
)
_VOICE_SILENT_HINT_RE = re.compile(
    r"夜间全程静音(?:，不调用语音播报)?|全程静音[，,、 ]*不调用语音|禁止调用\s*voice-call\.ps1|"
    r"overnight\s+silent\s+mode(?:,\s*do\s+not\s+invoke\s+voice\s+alerts)?|"
    r"silent\s+mode[,\s]+do\s+not\s+(?:invoke|call|play)\s+voice",
    re.IGNORECASE,
)
_VOICE_DAYTIME_HINT_RE = re.compile(
    r"白天照常语音提醒|daytime\s+voice\s+alerts\s+enabled",
    re.IGNORECASE,
)
_CONT_SUFFIX_RE = re.compile(r"\s*\((?:续\s*\d+|Cont\.\s*\d+)\)\s*$", re.IGNORECASE)

HANDOFF_PROMPT_BEGIN = "<!-- HANDOFF_PROMPT_BEGIN -->"
HANDOFF_PROMPT_END = "<!-- HANDOFF_PROMPT_END -->"
RUNTIME_ANCHOR_BEGIN = "<!-- RUNTIME_ANCHOR_BEGIN -->"
RUNTIME_ANCHOR_END = "<!-- RUNTIME_ANCHOR_END -->"

# Embedded fallback catalog if config/models.json is unavailable
_FALLBACK_MODEL_CATALOG: dict[str, Any] = {
    "default_fallback": DEFAULT_MODEL_FALLBACK,
    "known_ids": [
        "gemini-4-carbon-low",
        "gemini-4-carbon-medium",
        "gemini-4-carbon-high",
        "gemini-4-neon-low",
        "gemini-4-neon-medium",
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-hydrogen-low",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-pro-orchestrator",
        "gemini-pro-orchestrator-argon",
        "gemini-pro-orchestrator-neon",
        "claude-opus-5-5-low",
        "claude-opus-5-5-medium",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-low",
        "claude-sonnet-5-5-medium",
        "claude-sonnet-5-5-high",
    ],
    "exact_map": {
        "orchestrator": "gemini-pro-orchestrator",
        "orchestrator (carbon)": "gemini-pro-orchestrator",
        "orchestrator gemini 4 carbon high": "gemini-pro-orchestrator",
        "orchestrator (argon)": "gemini-pro-orchestrator-argon",
        "orchestrator (neon)": "gemini-pro-orchestrator-neon",
        "gemini 4 carbon (low)": "gemini-4-carbon-low",
        "gemini 4 carbon (medium)": "gemini-4-carbon-medium",
        "gemini 4 carbon (high)": "gemini-4-carbon-high",
        "gemini 4 neon (low)": "gemini-4-neon-low",
        "gemini 4 neon (medium)": "gemini-4-neon-medium",
        "gemini 4 neon (high)": "gemini-4-neon-high",
        "gemini 4 neon (xhigh)": "gemini-4-neon-xhigh",
        "gemini 4 hydrogen (low)": "gemini-4-hydrogen-low",
        "gemini 4 hydrogen (medium)": "gemini-4-hydrogen-medium",
        "gemini 4 hydrogen (high)": "gemini-4-hydrogen-high",
        "gemini 4 hydrogen (xhigh)": "gemini-4-hydrogen-xhigh",
        "claude opus 5.5 (low)": "claude-opus-5-5-low",
        "claude opus 5.5 (medium)": "claude-opus-5-5-medium",
        "claude opus 5.5 (high)": "claude-opus-5-5-high",
        "claude sonnet 5.5 (low)": "claude-sonnet-5-5-low",
        "claude sonnet 5.5 (medium)": "claude-sonnet-5-5-medium",
        "claude sonnet 5.5 (high)": "claude-sonnet-5-5-high",
    },
    "patterns": [],
}

_MODEL_CATALOG_CACHE: tuple[str, int, dict[str, Any]] | None = None

# Heuristic patterns indicating a planner reply actually completed a /handoff
HANDOFF_HINT_PATTERNS = (
    re.compile(r"handoff", re.IGNORECASE),
    re.compile(r"交接文档|交接说明|会话交接"),
    re.compile(r"开场提示词|opening\s+prompt|ready-to-paste", re.IGNORECASE),
)

# Unconditional hard account/weekly/baseline quota exhaustion (never click Enable Overages)
_UNCONDITIONAL_HARD_QUOTA_PATTERNS = (
    re.compile(r"baseline\s+model\s+quota", re.IGNORECASE),
    re.compile(r"enable\s+overages", re.IGNORECASE),
    re.compile(r"see\s+plans", re.IGNORECASE),
    re.compile(r"weekly\s+quota", re.IGNORECASE),
    re.compile(r"third[-\s]?party\s+quota\s+(?:reached|exhausted|exceeded|limit)", re.IGNORECASE),
    re.compile(r"individual\s+quota\s+(?:reached|exhausted|exceeded|limit)", re.IGNORECASE),
    re.compile(r"resets?\s+in\s+\d+\s*(?:h|hr|hrs|hour|hours|d|day|days)\b", re.IGNORECASE),
)

# Conditional quota phrases: only hard exhaustion when NOT qualified by per-min/sec/short retry
_CONDITIONAL_HARD_QUOTA_PATTERNS = (
    re.compile(r"model\s+quota\s+(?:reached|exhausted|exceeded|limit)", re.IGNORECASE),
    re.compile(r"\bquota\s+(?:reached|exhausted|exceeded)\b", re.IGNORECASE),
)

HARD_QUOTA_ERROR_PATTERNS = _UNCONDITIONAL_HARD_QUOTA_PATTERNS + _CONDITIONAL_HARD_QUOTA_PATTERNS

# Signals that a "quota exceeded" message is actually a transient per-minute/second rate limit
_TRANSIENT_QUOTA_QUALIFIER_RE = re.compile(
    r"\b(?:per[\s-]*(?:minute|second|min|sec)|rpm|tpm|qps|requests?\s+per\s+(?:minute|second)|"
    r"generate_content_requests|tokens?\s+per\s+minute)\b|"
    r"(?:try\s+again|retry)\s+in\s+\d+\s*(?:ms|s|sec|secs|second|seconds)\b",
    re.IGNORECASE,
)

# Transient rate limits / 429 / capacity bursts (safe for exponential backoff recovery)
TRANSIENT_RATE_LIMIT_PATTERNS = (
    re.compile(r"\b429\b"),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"rate[\s_-]*limit", re.IGNORECASE),
    re.compile(r"resource[_\s-]+exhausted", re.IGNORECASE),
    re.compile(r"temporarily\s+overloaded|overloaded_error|capacity\s+exceeded", re.IGNORECASE),
    re.compile(r"(?:try\s+again|retry)\s+in\s+\d+\s*(?:ms|s|sec|secs|second|seconds)\b", re.IGNORECASE),
    re.compile(r"\b(?:per[\s-]*(?:minute|second|min|sec)|rpm|tpm|qps)\b", re.IGNORECASE),
)

# Backwards-compatible alias pointing to hard quota patterns
QUOTA_ERROR_PATTERNS = HARD_QUOTA_ERROR_PATTERNS

_SETTINGS_BLOCK_RE = re.compile(
    r"<USER_SETTINGS_CHANGE>(.*?)</USER_SETTINGS_CHANGE>",
    re.IGNORECASE | re.DOTALL,
)
_SETTINGS_MODEL_RE = re.compile(
    r"Model Selection`?\s+from\s+(.+?)\s+to\s+(.+?)(?=(?:\.(?:\s|$))|\r?\n|</USER_SETTINGS_CHANGE>|$)",
    re.IGNORECASE,
)
_SETTINGS_TO_FALLBACK_RE = re.compile(
    r"\bto\s+(.+?)(?=(?:\.(?:\s|$))|\r?\n|</USER_SETTINGS_CHANGE>|$)",
    re.IGNORECASE,
)
_CANONICAL_MODEL_SLUG_RE = re.compile(
    r"^(?:gemini|claude|gpt|o[1-9])-[a-z0-9]+(?:-[a-z0-9]+)+$"
)

# Markdown / path extractors (supporting spaces, backticks, quotes, and file:/// %20 URLs)
_MD_LINK_RE = re.compile(r"\]\(([^)\r\n]+?\.md)(?:#[^)\r\n]*)?\)", re.IGNORECASE)
_FILE_URL_RE = re.compile(r"file://+([^\s`\"'<>|)\]]+?\.md)(?:#[^\s`\"'<>|)\]]*)?", re.IGNORECASE)
_BACKTICK_MD_RE = re.compile(r"`([^`\r\n]+?\.md)`", re.IGNORECASE)
_DQUOTE_MD_RE = re.compile(r'"([^"\r\n]+?\.md)"', re.IGNORECASE)
_SQUOTE_MD_RE = re.compile(r"'([^'\r\n]+?\.md)'", re.IGNORECASE)
_WIN_SPACE_MD_RE = re.compile(
    r"[A-Za-z]:[\\/][^`\"'<>|\r\n\t;?*)\]（）【】、，；：]+?\.md",
    re.IGNORECASE,
)
_WIN_MD_RE = re.compile(r"[A-Za-z]:\\[^\s`\"'<>|)\]（）【】、，；：]+?\.md", re.IGNORECASE)
_WIN_SLASH_MD_RE = re.compile(r"[A-Za-z]:/[^\s`\"'<>|)\]（）【】、，；：]+?\.md", re.IGNORECASE)
_POSIX_MD_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])/[^\s`\"'<>|)\]（）【】、，；：]+?\.md",
    re.IGNORECASE,
)

# Loose 6-section header patterns (supports English & Chinese numbered and semantic headings)
_CN_NUM_MAP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6}
_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:#{1,4}\s*|\*\*\s*)?(?:第\s*|(?:section|part)\s+)?([1-6一二三四五六])(?:\s*[节部分章])?[\.\、\)\-—–\s：:]+(.*)$",
    re.IGNORECASE,
)
_MD_HEADING_ONLY_RE = re.compile(r"^\s*#{1,4}\s+(.+?)\s*#*\s*$")
_SEMANTIC_SECTION_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (
        1,
        re.compile(
            r"\b(?:issues?|problems?|challenges?|blockers?|difficult(?:y|ies)|obstacles?|pitfalls?|troubleshoot(?:ing)?)\b|"
            r"困难|问题|故障|报错|障碍|踩坑",
            re.IGNORECASE,
        ),
    ),
    (
        2,
        re.compile(
            r"\b(?:approaches?|options?|alternatives?|proposals?|trade[-\s]?offs?|rejected|deferred|considered)\b|"
            r"方案|选项|思路|搁置|取舍",
            re.IGNORECASE,
        ),
    ),
    (
        3,
        re.compile(
            r"\b(?:user\s+requirements?|requirements?|decisions?|preferences?|constraints?|boundar(?:y|ies)|redlines?|guardrails?|agreed|excluded)\b|"
            r"用户要求|决定|偏好|约束|边界|红线",
            re.IGNORECASE,
        ),
    ),
    (
        4,
        re.compile(
            r"\b(?:current\s+progress|progress|completed|covered|accomplished|implemented)\b|"
            r"当前进展|进展|已完成|已覆盖|已定",
            re.IGNORECASE,
        ),
    ),
    (
        5,
        re.compile(
            r"\b(?:pending|open\s+(?:items?|questions?|issues?|tasks?)|unresolved|next\s+steps?|commitments?|to[-\s]?do|remaining|upcoming)\b|"
            r"未决|未解决|已承诺|接下来|待办|后续",
            re.IGNORECASE,
        ),
    ),
    (
        6,
        re.compile(
            r"\b(?:hard[-\s]+to[-\s]+reconstruct|specific\s+details?|exact\s+(?:details?|wording)|details?|references?|paths?|links?|identifiers?|artifacts?|anchors?)\b|"
            r"难以重建|具体细节|确切措辞|路径|链接",
            re.IGNORECASE,
        ),
    ),
)

# Structured anchor extraction helpers
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.IGNORECASE | re.DOTALL)
_ADDITIONAL_META_RE = re.compile(
    r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>",
    re.IGNORECASE | re.DOTALL,
)
_RUNTIME_ANCHOR_BLOCK_RE = re.compile(
    re.escape(RUNTIME_ANCHOR_BEGIN) + r".*?" + re.escape(RUNTIME_ANCHOR_END),
    re.DOTALL,
)
_EMBEDDED_GEN0_RE = re.compile(
    r"###\s*Gen-0[^\n]*\r?\n(.*?)(?=\r?\n###\s|\r?\n" + re.escape(RUNTIME_ANCHOR_END) + r"|$)",
    re.DOTALL,
)
_HANDOFF_LEADING_RE = re.compile(r"^/handoff(?:\s|$)", re.IGNORECASE)
_CONTROL_SLASH_RE = re.compile(r"^/(?:handoff|compact|clear|new|btw)(?:\s|$)", re.IGNORECASE)
_MONITOR_NUDGE_MARKERS = (
    "[受用户委托的会话监控通知]",
    "[Session Monitor Notice]",
    "[Delegated Session Monitor Notice]",
    "[handoff-req:",
    "你上一步因 API/网络报错中断",
    "Your previous step was interrupted by an API/network error",
)
_CONSTRAINT_KEYWORD_RE = re.compile(
    r"不要|严禁|禁止|只读|必须|保留|不得|切勿|不能|勿|严防|红线|约束|边界|"
    r"\b(?:hard\s+boundary|must(?:\s+not)?|mustn't|never|do\s+not|don't|"
    r"forbid(?:den)?|prohibit(?:ed)?|read[-\s]?only|strictly|preserve|redline|constraint)\b",
    re.IGNORECASE,
)
# Action-authorization keywords per GEMINI.md ("用户说'启动'才动手执行") MUST NEVER be filtered
_AUTH_ACTION_KEYWORD_RE = re.compile(
    r"启动|批准|同意|动手|实施|改造|授权|"
    r"\b(?:approve|approved|start|launch|execute|authorize|authorized)\b",
    re.IGNORECASE,
)
# Pure conversational fillers / confirmations (deliberately excludes 启动/批准/同意/执行/确认/start/approve/launch/execute)
_PURE_ACK_WORDS = frozenset(
    {
        "继续",
        "继续吧",
        "继续刚才的",
        "好的",
        "好",
        "好吧",
        "行",
        "可以",
        "收到",
        "明白",
        "知道了",
        "ok",
        "okay",
        "k",
        "kk",
        "yes",
        "yep",
        "yup",
        "yeah",
        "sure",
        "y",
        "go",
        "go ahead",
        "proceed",
        "continue",
        "keep going",
        "carry on",
        "lgtm",
        "done",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "ack",
        "got it",
        "sounds good",
        "retry",
        "谢谢",
        "嗯",
        "嗯嗯",
        "没问题",
        "没有问题",
        "按这个来",
        "就这样",
        "重试",
    }
)
_PURE_ACK_TOKENS_DESC = tuple(sorted(_PURE_ACK_WORDS, key=len, reverse=True))

_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_EXPLICIT_SUBAGENT_CID_RE = re.compile(
    r"(?:conversation[_\s]?id|subagent[_\s]?id|child[_\s]?cid|id)[\"'`\s]*[:=][\"'`\s]*"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

# Standalone-line anchored BEGIN/END markers (prevents inline prose mentions like "BEGIN 与 END" from matching)
_OPENING_PROMPT_BLOCK_RE = re.compile(
    r"^[ \t]*"
    + re.escape(HANDOFF_PROMPT_BEGIN)
    + r"[ \t]*\r?\n(.*?)\r?\n[ \t]*"
    + re.escape(HANDOFF_PROMPT_END)
    + r"[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
_OPENING_PROMPT_FALLBACK_RE = re.compile(
    r"(?:开场提示词|opening\s+prompt|ready-to-paste)[\s\S]{0,400}?(`{3,4})[^\n]*\r?\n([\s\S]*?)\r?\n\1",
    re.IGNORECASE,
)
_SINGLE_FENCE_RE = re.compile(r"^\s*(`{3,4})[^\n]*\r?\n([\s\S]*?)\r?\n\1\s*$")


def get_brain_root() -> pathlib.Path:
    env_root = os.environ.get("ANTIGRAVITY_BRAIN_ROOT")
    if env_root and env_root.strip():
        return pathlib.Path(env_root.strip())
    return pathlib.Path.home() / ".gemini" / "antigravity" / "brain"


def _resolve_thresholds_file(db_path: pathlib.Path | None = None) -> pathlib.Path:
    env_file = os.environ.get("ANTIGRAVITY_THRESHOLDS_FILE", "").strip()
    if env_file:
        return pathlib.Path(env_file)
    if db_path is not None:
        return pathlib.Path(db_path).parent / "thresholds.json"
    env_db = os.environ.get("ANTIGRAVITY_LINEAGE_DB", "").strip()
    if env_db:
        return pathlib.Path(env_db).parent / "thresholds.json"
    return (
        pathlib.Path.home()
        / ".gemini"
        / "config"
        / "plugin-data"
        / "agy-context-handoff"
        / "thresholds.json"
    )


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return None
    return iv if iv > 0 else None


def load_threshold_profile(db_path: pathlib.Path | None = None) -> dict[str, int]:
    """Resolve effective inner/outer context thresholds.

    Priority: explicit AGY_CTX_* env vars > optional thresholds.json beside lineage.sqlite > built-in 512K defaults.
    """
    profile: dict[str, int] = {
        "effective_limit": DEFAULT_EFFECTIVE_LIMIT,
        "tier1": DEFAULT_TIER1,
        "tier2": DEFAULT_TIER2,
        "min_floor": DEFAULT_MIN_FLOOR,
        "min_bytes": DEFAULT_MIN_BYTES,
        "outer_threshold": DEFAULT_THRESHOLD,
        "outer_force_inject_threshold": DEFAULT_FORCE_INJECT_THRESHOLD,
    }
    cfg_path = _resolve_thresholds_file(db_path)
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff"))
            if isinstance(raw, dict):
                for key in list(profile.keys()):
                    val = _positive_int_or_none(raw.get(key))
                    if val is not None:
                        profile[key] = val
    except Exception:
        pass

    base_limit = profile["effective_limit"]
    env_map = {
        "AGY_CTX_EFFECTIVE_LIMIT": "effective_limit",
        "AGY_CTX_TIER1": "tier1",
        "AGY_CTX_TIER2": "tier2",
        "AGY_CTX_MIN_FLOOR": "min_floor",
        "AGY_CTX_MIN_BYTES": "min_bytes",
        "AGY_CTX_OUTER_THRESHOLD": "outer_threshold",
        "AGY_CTX_OUTER_FORCE_THRESHOLD": "outer_force_inject_threshold",
    }
    for env_key, prof_key in env_map.items():
        val = _positive_int_or_none(os.environ.get(env_key))
        if val is not None:
            profile[prof_key] = val

    if profile["effective_limit"] < base_limit:
        profile["tier1"] = min(int(0.68 * profile["effective_limit"]), profile["tier1"])
        profile["tier2"] = min(int(0.82 * profile["effective_limit"]), profile["tier2"])

    return profile


def get_default_outer_thresholds(db_path: pathlib.Path | None = None) -> tuple[int, int]:
    prof = load_threshold_profile(db_path)
    return prof["outer_threshold"], prof["outer_force_inject_threshold"]


def normalize_lang(val: str | None) -> str:
    """Normalize runtime language code to 'zh-CN' or 'en' (default)."""
    if not isinstance(val, str):
        return DEFAULT_LANG
    norm = val.strip().lower().replace("_", "-")
    if norm in {"zh", "zh-cn", "zh-hans", "cn"}:
        return "zh-CN"
    return DEFAULT_LANG


def resolve_runtime_lang(
    cli_lang: str | None = None,
    db_path: pathlib.Path | None = None,
) -> str:
    """Resolve runtime prompt/output language.

    Priority: explicit cli_lang > AGY_CTX_LANG env var > thresholds.json["lang"] > built-in "en".
    """
    if cli_lang is not None and str(cli_lang).strip():
        return normalize_lang(str(cli_lang))

    env_lang = os.environ.get("AGY_CTX_LANG", "").strip()
    if env_lang:
        return normalize_lang(env_lang)

    cfg_path = _resolve_thresholds_file(db_path)
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff"))
            if isinstance(raw, dict):
                raw_lang = raw.get("lang")
                if isinstance(raw_lang, str) and raw_lang.strip():
                    return normalize_lang(raw_lang)
    except Exception:
        pass

    return DEFAULT_LANG


def get_voice_clause(silent_mode: bool, lang: str = DEFAULT_LANG) -> str:
    """Return canonical daytime or silent voice clause in the target language."""
    if normalize_lang(lang) == "zh-CN":
        return VOICE_CLAUSE_SILENT_ZH if silent_mode else VOICE_CLAUSE_DAYTIME_ZH
    return VOICE_CLAUSE_SILENT_EN if silent_mode else VOICE_CLAUSE_DAYTIME_EN


def classify_voice_clause_mode(text: str | None) -> str | None:
    """Detect whether text declares 'silent' or 'daytime' voice policy (English or Chinese)."""
    if not text:
        return None
    s = str(text)
    last_silent = -1
    for m in _VOICE_SILENT_HINT_RE.finditer(s):
        last_silent = m.start()
    last_daytime = -1
    for m in _VOICE_DAYTIME_HINT_RE.finditer(s):
        last_daytime = m.start()
    if last_silent < 0 and last_daytime < 0:
        return None
    if last_silent >= 0 and last_daytime < 0:
        return "silent"
    if last_daytime >= 0 and last_silent < 0:
        return "daytime"
    return "silent" if last_silent >= last_daytime else "daytime"


def normalize_voice_clause_for_lang(
    clause_or_text: str | None,
    lang: str = DEFAULT_LANG,
) -> str | None:
    """Normalize a known English/Chinese voice clause into target language; preserve custom strings."""
    if not clause_or_text or not str(clause_or_text).strip():
        return None
    mode = classify_voice_clause_mode(clause_or_text)
    if mode is not None:
        return get_voice_clause(mode == "silent", lang)
    return str(clause_or_text).strip()


def reconcile_voice_clause(text: str, voice_clause: str) -> str:
    """Replace any stale English/Chinese daytime or silent voice clause with the authoritative clause."""
    if not text:
        return text
    return _VOICE_CLAUSE_ANY_RE.sub(voice_clause, text)


def strip_continuation_suffix(raw_title: str) -> str:
    """Strip trailing '(续N)' or '(Cont. N)' continuation suffixes (including stacked mixed suffixes)."""
    s = (raw_title or "").strip()
    while True:
        nxt = _CONT_SUFFIX_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    return s


def format_continuation_title(
    raw_base_title: str,
    next_gen: int,
    lang: str = DEFAULT_LANG,
    fallback: str = "",
) -> str:
    """Format continuation title with language-appropriate suffix: '(Cont. N)' or '(续N)'."""
    base = strip_continuation_suffix(raw_base_title) or fallback
    if normalize_lang(lang) == "zh-CN":
        return f"{base} (续{next_gen})"
    return f"{base} (Cont. {next_gen})"


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_iso_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def atomic_write_text(path: pathlib.Path, content: str, retries: int = 5) -> None:
    """Atomically write UTF-8 text via unique .pid.uuid.tmp + fsync + exponential retry os.replace."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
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
            os.replace(tmp, target)
            return
        except (PermissionError, OSError) as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(0.05 * (2**attempt))

    with contextlib.suppress(OSError):
        tmp.unlink(missing_ok=True)
    assert last_exc is not None
    raise last_exc


def read_state_safe(state_path: pathlib.Path, retries: int = 5, delay: float = 0.15) -> dict[str, Any]:
    """Read JSON state with short retry to tolerate Windows atomic replace races."""
    sp = pathlib.Path(state_path)
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            return json.loads(sp.read_text(encoding="utf-8"))
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def save_state_atomic(state_path: pathlib.Path, state: dict[str, Any]) -> None:
    atomic_write_text(
        pathlib.Path(state_path),
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
    )


def _acquire_file_lock(fd: int, lock_timeout: float) -> None:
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
                    raise TimeoutError("Timed out acquiring Windows state lock")
                time.sleep(0.02)
        if os.fstat(fd).st_size == 0:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, b"0")
        return
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out acquiring POSIX state lock")
                time.sleep(0.02)


def _release_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def mutate_state_atomic(
    state_path: pathlib.Path,
    mutator: Callable[[dict[str, Any]], Any],
    lock_timeout: float = 5.0,
) -> Any:
    """Short critical-section read-modify-write for monitor-state.json using an OS file lock.

    Acquires a sibling ``<state_path>.lock`` via msvcrt.locking (Windows) or fcntl.flock (POSIX),
    reloads the latest JSON from disk, executes fast in-memory ``mutator(state)``, and saves via
    ``save_state_atomic``. Callers must never perform slow HTTP RPCs inside ``mutator``.
    Returns ``result`` if ``mutator`` returns a non-None value, otherwise returns the updated state.
    """
    sp = pathlib.Path(state_path)
    sp.parent.mkdir(parents=True, exist_ok=True)
    lock_path = sp.parent / f"{sp.name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        _acquire_file_lock(fd, lock_timeout)
        locked = True
        existed = sp.exists()
        state: dict[str, Any] = read_state_safe(sp) if existed else {}
        before_serialized = json.dumps(state, ensure_ascii=False, sort_keys=True) if existed else None

        result = mutator(state)

        after_serialized = json.dumps(state, ensure_ascii=False, sort_keys=True)
        if not existed or after_serialized != before_serialized:
            save_state_atomic(sp, state)
        return result if result is not None else state
    finally:
        if locked:
            _release_file_lock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)


def load_model_catalog(config_path: pathlib.Path | None = None) -> dict[str, Any]:
    """Load extensible model mapping catalog from ../config/models.json (cached by mtime)."""
    global _MODEL_CATALOG_CACHE
    target = (
        pathlib.Path(config_path)
        if config_path is not None
        else pathlib.Path(__file__).resolve().parent.parent / "config" / "models.json"
    )
    try:
        st = target.stat()
        key = str(target.resolve())
        if (
            _MODEL_CATALOG_CACHE is not None
            and _MODEL_CATALOG_CACHE[0] == key
            and _MODEL_CATALOG_CACHE[1] == st.st_mtime_ns
        ):
            return _MODEL_CATALOG_CACHE[2]
        data = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _MODEL_CATALOG_CACHE = (key, st.st_mtime_ns, data)
            return data
    except Exception:
        pass
    return _FALLBACK_MODEL_CATALOG


UI_MODEL_TO_ID: dict[str, str] = dict(load_model_catalog().get("exact_map") or {})


def is_orchestrator_model_id(model: str | None) -> bool:
    return bool(model and str(model).strip().lower().startswith("gemini-pro-orchestrator"))


def map_ui_model_name(
    name: str | None,
    observed_models: list[str] | None = None,
) -> str | None:
    """Map UI display name or API slug to canonical model ID using models.json + observed models."""
    if not name:
        return None
    cleaned = name.strip().strip("`\"'")
    cleaned = re.sub(r"^select\s+model,\s*current:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    norm = re.sub(r"\s+", " ", cleaned).lower()
    if not norm:
        return None

    # 1. Exact passthrough against observed transcript slugs
    if observed_models:
        obs_lookup = {str(m).strip().lower(): str(m).strip() for m in observed_models if m}
        if norm in obs_lookup:
            return obs_lookup[norm]

    catalog = load_model_catalog()
    exact_map: dict[str, str] = catalog.get("exact_map") or {}
    known_ids = {str(m).strip().lower(): str(m).strip() for m in (catalog.get("known_ids") or [])}

    # 2. Exact match in catalog exact_map
    if norm in exact_map:
        return str(exact_map[norm])

    # 3. Direct canonical API ID match in known_ids
    if norm in known_ids:
        return known_ids[norm]

    # 4. Ordered regex fallback from models.json
    for item in catalog.get("patterns") or []:
        pat = item.get("regex")
        target_model = item.get("model")
        if pat and target_model:
            try:
                if re.search(pat, norm, re.IGNORECASE):
                    return str(target_model)
            except re.error:
                continue

    # 5. Canonical API slug passthrough (known family prefix, no spaces)
    if _CANONICAL_MODEL_SLUG_RE.fullmatch(norm):
        return norm

    return None


def is_hard_quota_exhausted(text: str | None) -> bool:
    """Return True only for hard account/weekly/baseline quota exhaustion (never click Overages)."""
    if not text:
        return False
    # 1. Unconditional hard billing / weekly / long-reset quota signals win even if HTTP 429 appears
    for pat in _UNCONDITIONAL_HARD_QUOTA_PATTERNS:
        if pat.search(text):
            return True

    # 2. Explicit per-minute/second rate-limit qualifiers or short-second retries are transient
    if _TRANSIENT_QUOTA_QUALIFIER_RE.search(text):
        return False
    if re.search(r"\b429\b|resource[_\s-]+exhausted|rate[\s_-]*limit", text, re.IGNORECASE) and re.search(
        r"\b(?:metric|retry\s+in|try\s+again)\b", text, re.IGNORECASE
    ):
        return False

    # 3. Conditional quota exhaustion phrases (when no transient rate-limit qualifier is present)
    return any(pat.search(text) for pat in _CONDITIONAL_HARD_QUOTA_PATTERNS)


def is_transient_rate_limit(text: str | None) -> bool:
    """Return True for transient 429/rate-limit/capacity errors (excludes hard quota exhaustion)."""
    if not text:
        return False
    if is_hard_quota_exhausted(text):
        return False
    return any(pat.search(text) for pat in TRANSIENT_RATE_LIMIT_PATTERNS)


def is_quota_error_text(text: str | None) -> bool:
    """Alias for is_hard_quota_exhausted (fixes Defect 7: excludes transient 429 rate limits)."""
    return is_hard_quota_exhausted(text)


def call_conv_service(method: str, payload: dict[str, Any], timeout: int = 20) -> dict[str, Any]:
    ls_addr = os.environ["ANTIGRAVITY_LS_ADDRESS"]
    csrf = os.environ["ANTIGRAVITY_CSRF_TOKEN"]
    req = urllib.request.Request(
        f"http://{ls_addr}/product.v1.ConversationService/{method}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                exc.close()
        if exc.code == 403 or "not allowed for HTTP" in body:
            raise RuntimeError(
                f"HTTP {exc.code} [terminal_sandbox_blocked]: ConversationService/{method} rejected "
                f"(check enableTerminalSandbox or run outside sandbox): {body or exc.reason}"
            ) from exc
        raise RuntimeError(
            f"HTTP {exc.code} from ConversationService/{method}: {body or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            raise RuntimeError(
                f"ConnectionRefusedError calling ConversationService/{method} at {ls_addr}: {reason}"
            ) from exc
        raise RuntimeError(
            f"URLError ({type(reason).__name__}) calling ConversationService/{method}: {reason}"
        ) from exc


def get_conversation_safe(cid: str, timeout: int = 10) -> dict[str, Any] | None:
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS") or not os.environ.get("ANTIGRAVITY_CSRF_TOKEN"):
        return None
    try:
        return call_conv_service("GetConversation", {"conversationId": cid}, timeout=timeout)
    except Exception as exc:
        return {"_error": str(exc)}


def _normalize_md_candidate(raw: str) -> str | None:
    s = raw.strip().strip("`\"'")
    if not s:
        return None
    if s.lower().startswith("file://"):
        rest = re.sub(r"^file://", "", s, flags=re.IGNORECASE)
        if re.match(r"^/+[A-Za-z]:[\\/]", rest):
            rest = rest.lstrip("/")
        elif rest.startswith("//"):
            rest = "/" + rest.lstrip("/")
        s = urllib.parse.unquote(rest)
    elif "%" in s and re.search(r"%[0-9A-Fa-f]{2}", s):
        s = urllib.parse.unquote(s)
    s = re.sub(r"#[^\s]*$", "", s).strip()
    if not s.lower().endswith(".md"):
        return None
    if not (re.match(r"^[A-Za-z]:[\\/]", s) or s.startswith("/")):
        return None
    return s


def extract_referenced_md_files(content: str) -> list[dict[str, Any]]:
    """Extract absolute .md paths (supporting spaces, backticks, quotes, and file:/// URLs)."""
    text = content or ""
    raw_candidates: list[tuple[str, bool]] = []

    for pat in (_MD_LINK_RE, _FILE_URL_RE, _BACKTICK_MD_RE, _DQUOTE_MD_RE, _SQUOTE_MD_RE):
        for match in pat.findall(text):
            norm = _normalize_md_candidate(match)
            if norm:
                raw_candidates.append((norm, True))

    cleaned = re.sub(r"file://+", "", text)
    for pat in (_WIN_MD_RE, _WIN_SLASH_MD_RE, _POSIX_MD_RE):
        for match in pat.findall(cleaned):
            norm = _normalize_md_candidate(match)
            if norm:
                raw_candidates.append((norm, False))

    for match in _WIN_SPACE_MD_RE.findall(cleaned):
        if re.search(r"\.(?:py|js|ts|json|txt|log|yaml|yml|ps1|sh)\s", match, re.IGNORECASE):
            continue
        if len(re.findall(r"[A-Za-z]:[\\/]", match)) > 1:
            continue
        norm = _normalize_md_candidate(match)
        if norm:
            raw_candidates.append((norm, False))

    by_key: dict[str, dict[str, Any]] = {}
    for cand, is_delimited in raw_candidates:
        key = os.path.normcase(os.path.normpath(cand))
        pp = pathlib.Path(cand)
        try:
            exists = pp.exists() and pp.is_file()
            st = pp.stat() if exists else None
            size = st.st_size if st else 0
            mtime = st.st_mtime if st else None
        except OSError:
            exists = False
            size = 0
            mtime = None

        entry = {
            "path": cand,
            "exists": exists,
            "size": size,
            "mtime": mtime,
            "_delimited": is_delimited,
        }
        prev = by_key.get(key)
        if prev is None or (entry["exists"] and not prev["exists"]) or (
            entry["exists"] == prev["exists"] and is_delimited and not prev["_delimited"]
        ):
            by_key[key] = entry

    existing_keys = {k for k, v in by_key.items() if v["exists"]}
    results: list[dict[str, Any]] = []
    for k in sorted(by_key.keys()):
        item = by_key[k]
        if not item["exists"] and not item["_delimited"]:
            if any(
                ek != k and (ek.startswith(k[:-3]) or k.startswith(ek[:-3]))
                for ek in existing_keys
            ):
                continue
        results.append(
            {
                "path": item["path"],
                "exists": item["exists"],
                "size": item["size"],
                "mtime": item["mtime"],
            }
        )
    return results


def _yaml_parse_scalar(val: str) -> Any:
    s = val.strip()
    if s == "":
        return None
    if s.startswith('"'):
        # Double-quoted scalar: decode JSON string ignoring any trailing comment after closing quote
        try:
            decoded, _ = json.JSONDecoder().raw_decode(s)
            return decoded
        except Exception:
            if s.endswith('"') and len(s) >= 2:
                return s[1:-1]
            return s
    if s.startswith("'"):
        m_sq = re.match(r"^'((?:[^']|'')*)'(?:\s*(?:#.*)?)?$", s)
        if m_sq:
            return m_sq.group(1).replace("''", "'")
        if s.endswith("'") and len(s) >= 2:
            return s[1:-1].replace("''", "'")
        return s

    # Unquoted scalar: strip trailing inline "# comment"
    s = re.sub(r"\s+#.*$", "", s).strip()
    if s == "" or s.lower() in ("null", "~"):
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if s == "[]":
        return []
    if s == "{}":
        return {}
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            pass
    if re.fullmatch(r"-?\d+\.\d+", s):
        try:
            return float(s)
        except ValueError:
            pass
    return s


def _yaml_dump_scalar(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val)
    # Only emit unquoted bare scalars for safe identifiers (no ':', '#', '/', '\', whitespace, quotes, newlines)
    if (
        s
        and re.fullmatch(r"[A-Za-z0-9_.-]+", s)
        and s.lower() not in ("true", "false", "null", "yes", "no", "on", "off", "~")
        and not s.startswith(("-", "."))
        and not re.fullmatch(r"-?\d+(?:\.\d+)?", s)
    ):
        return s
    return json.dumps(s, ensure_ascii=False)


def parse_yaml_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """Parse leading YAML frontmatter block using pure stdlib. Returns (meta_dict, body)."""
    raw = text or ""
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    m = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", raw, re.DOTALL)
    if not m:
        m_empty = re.match(r"\A---[ \t]*\r?\n---[ \t]*(?:\r?\n|\Z)", raw)
        if m_empty:
            return {}, raw[m_empty.end() :]
        return None, raw

    yaml_text = m.group(1)
    body = raw[m.end() :]
    meta: dict[str, Any] = {}
    lines = yaml_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        kv = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
        if not kv:
            i += 1
            continue
        key, rest = kv.group(1), kv.group(2).strip()
        if rest != "" and not rest.startswith("#"):
            meta[key] = _yaml_parse_scalar(rest)
            i += 1
            continue

        # Block value (list of dicts/scalars or nested dict)
        i += 1
        block_lines: list[str] = []
        while i < len(lines):
            nxt = lines[i]
            if nxt.strip() == "" or nxt.strip().startswith("#"):
                i += 1
                continue
            if not nxt.startswith((" ", "\t")):
                break
            block_lines.append(nxt)
            i += 1

        if not block_lines:
            meta[key] = None
            continue

        first_trimmed = block_lines[0].lstrip()
        if first_trimmed.startswith("- "):
            items: list[Any] = []
            cur_dict: dict[str, Any] | None = None
            for bl in block_lines:
                bl_trim = bl.lstrip()
                if bl_trim.startswith("- "):
                    after_dash = bl_trim[2:].strip()
                    sub_kv = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", after_dash)
                    if sub_kv:
                        cur_dict = {sub_kv.group(1): _yaml_parse_scalar(sub_kv.group(2))}
                        items.append(cur_dict)
                    else:
                        cur_dict = None
                        items.append(_yaml_parse_scalar(after_dash))
                elif cur_dict is not None:
                    sub_kv = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", bl_trim)
                    if sub_kv:
                        cur_dict[sub_kv.group(1)] = _yaml_parse_scalar(sub_kv.group(2))
            meta[key] = items
        else:
            nested: dict[str, Any] = {}
            for bl in block_lines:
                sub_kv = re.match(r"^\s+([A-Za-z0-9_.-]+)\s*:\s*(.*)$", bl)
                if sub_kv:
                    nested[sub_kv.group(1)] = _yaml_parse_scalar(sub_kv.group(2))
            meta[key] = nested

    return meta, body


def validate_handoff_doc(
    path: str | pathlib.Path,
    *,
    min_mtime: float | None = None,
    expected_from_cid: str | None = None,
    require_six_sections: bool = False,
) -> dict[str, Any]:
    """Validate handoff markdown existence, freshness, optional YAML from_cid, and loose 1-6 sections."""
    pp = pathlib.Path(path)
    errors: list[str] = []
    warnings: list[str] = []

    try:
        exists = pp.exists() and pp.is_file()
    except OSError:
        exists = False

    if not exists:
        return {
            "ok": False,
            "valid": False,
            "path": str(pp),
            "exists": False,
            "size": 0,
            "mtime": None,
            "yaml_meta": None,
            "has_six_sections": False,
            "sections_found": [],
            "missing_sections": [1, 2, 3, 4, 5, 6],
            "errors": ["file_not_found"],
            "warnings": [],
        }

    st = pp.stat()
    size = st.st_size
    mtime = st.st_mtime
    if size <= 0:
        errors.append("empty_file")

    if min_mtime is not None and mtime < min_mtime:
        errors.append(f"stale_mtime:{mtime:.2f}<{min_mtime:.2f}")

    try:
        text = pp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        errors.append(f"read_error:{exc}")
        text = ""

    yaml_meta, body = parse_yaml_frontmatter(text)
    if expected_from_cid and isinstance(yaml_meta, dict):
        doc_from = yaml_meta.get("from_cid")
        if doc_from and str(doc_from) != str(expected_from_cid):
            errors.append(f"from_cid_mismatch:{doc_from}!={expected_from_cid}")

    body_lines = body.splitlines()
    section_starts: list[tuple[int, int, str]] = []
    in_code_fence = False
    for idx, line in enumerate(body_lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        m = _SECTION_HEADING_RE.match(line)
        if m:
            token = m.group(1)
            sec_num = _CN_NUM_MAP.get(token) if token in _CN_NUM_MAP else int(token)
            leading_spaces = len(line) - len(line.lstrip(" "))
            is_md_heading = stripped.startswith(("#", "**"))
            if is_md_heading or leading_spaces <= 2:
                section_starts.append((idx, sec_num, m.group(2).strip()))
            continue

        # Bilingual semantic Markdown heading fallback (unnumbered ## Headings)
        m_hdr = _MD_HEADING_ONLY_RE.match(line)
        if m_hdr:
            heading_text = m_hdr.group(1).strip()
            for sec_num, sem_re in _SEMANTIC_SECTION_PATTERNS:
                if sem_re.search(heading_text):
                    section_starts.append((idx, sec_num, ""))
                    break

    found_set: set[int] = set()
    for pos, (line_idx, sec_num, inline_tail) in enumerate(section_starts):
        next_idx = section_starts[pos + 1][0] if pos + 1 < len(section_starts) else len(body_lines)
        following = "\n".join(body_lines[line_idx + 1 : next_idx]).strip()
        if following or (inline_tail and not body_lines[line_idx].lstrip().startswith("#")):
            found_set.add(sec_num)

    sections_found = sorted(found_set)
    missing_sections = [n for n in range(1, 7) if n not in found_set]
    has_six_sections = len(missing_sections) == 0

    if not has_six_sections:
        msg = f"missing_sections:{missing_sections}"
        if require_six_sections:
            errors.append(msg)
        else:
            warnings.append(msg)

    ok = len(errors) == 0
    return {
        "ok": ok,
        "valid": ok,
        "path": str(pp),
        "exists": True,
        "size": size,
        "mtime": mtime,
        "yaml_meta": yaml_meta,
        "has_six_sections": has_six_sections,
        "sections_found": sections_found,
        "missing_sections": missing_sections,
        "errors": errors,
        "warnings": warnings,
    }


def looks_like_handoff_reply(
    content: str,
    *,
    min_mtime: float | None = None,
    expected_from_cid: str | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Verify whether a planner reply looks like a completed /handoff output with fresh .md doc."""
    text = content or ""
    files = extract_referenced_md_files(text)
    for f in files:
        if f["exists"] and f["size"] > 0:
            val = validate_handoff_doc(
                f["path"],
                min_mtime=min_mtime,
                expected_from_cid=expected_from_cid,
                require_six_sections=False,
            )
            f["valid"] = val["ok"]
            f["fresh"] = val["ok"]
            f["validation_errors"] = val["errors"]
            f["has_six_sections"] = val["has_six_sections"]
        else:
            f["valid"] = False
            f["fresh"] = False
            f["validation_errors"] = ["file_not_found_or_empty"]
            f["has_six_sections"] = False

    has_valid_handoff_doc = any(
        f["valid"]
        and (
            "handoff" in f["path"].lower()
            or "交接" in f["path"]
            or bool(re.search(r"[/\\]gen\d+\.md$", f["path"], re.IGNORECASE))
        )
        for f in files
    )
    has_any_valid_md = any(f["valid"] for f in files)
    hint_hits = sum(1 for pat in HANDOFF_HINT_PATTERNS if pat.search(text))
    has_prompt_block = (
        (HANDOFF_PROMPT_BEGIN in text)
        or ("```" in text)
        or ("开场提示词" in text)
        or ("opening prompt" in text.lower())
    )

    if has_valid_handoff_doc and (hint_hits >= 1 or has_prompt_block):
        return True, files
    if has_any_valid_md and hint_hits >= 2 and has_prompt_block:
        return True, files
    return False, files


def parse_transcript_entries(p: pathlib.Path) -> list[dict[str, Any]]:
    if not p.exists():
        return []
    try:
        raw = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw:
        line = line.strip()
        if not line or not line.endswith("}"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                entries.append(obj)
        except Exception:
            continue
    return entries


def read_entries_prefer_full(cid: str, brain_root: pathlib.Path) -> list[dict[str, Any]]:
    """Load transcript entries preferring untruncated transcript_full.jsonl over transcript.jsonl."""
    logs_dir = pathlib.Path(brain_root) / cid / ".system_generated" / "logs"
    full_p = logs_dir / "transcript_full.jsonl"
    if full_p.exists():
        full_entries = parse_transcript_entries(full_p)
        if full_entries:
            return full_entries
    compact_p = logs_dir / "transcript.jsonl"
    return parse_transcript_entries(compact_p)


def read_tail_entries_fast(p: pathlib.Path, min_entries: int = 20) -> list[dict[str, Any]]:
    """Read tail entries from transcript.jsonl using doubling binary windows (64KB->256KB->1MB->full).

    Binary slicing drops the first partial line fragment after non-zero seeks, preventing
    multi-byte UTF-8 tearing on CJK content.
    """
    target = pathlib.Path(p)
    if not target.exists():
        return []
    try:
        with target.open("rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size <= 0:
                return []

            windows = [65536, 262144, 1048576, file_size]
            last_entries: list[dict[str, Any]] = []
            for win in windows:
                read_from_start = win >= file_size
                start_pos = 0 if read_from_start else (file_size - win)
                f.seek(start_pos)
                buf = f.read()

                raw_lines = buf.split(b"\n")
                if not read_from_start and len(raw_lines) > 1:
                    raw_lines = raw_lines[1:]

                entries: list[dict[str, Any]] = []
                for bline in raw_lines:
                    s = bline.strip()
                    if not s or not s.endswith(b"}"):
                        continue
                    try:
                        obj = json.loads(s.decode("utf-8"))
                        if isinstance(obj, dict):
                            entries.append(obj)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue

                last_entries = entries
                if read_from_start or len(entries) >= min_entries:
                    return entries
            return last_entries
    except OSError:
        return []


def _extract_settings_change(
    obj: dict[str, Any],
    observed_models: list[str],
) -> dict[str, Any] | None:
    """Extract Model Selection change strictly from USER_INPUT or USER_SETTINGS_CHANGE steps."""
    t = obj.get("type")
    if t not in ("USER_INPUT", "USER_SETTINGS_CHANGE"):
        return None
    if t == "USER_INPUT" and obj.get("source") not in (None, "", "USER_EXPLICIT"):
        return None

    content = str(obj.get("content") or "")
    has_tag = "<USER_SETTINGS_CHANGE>" in content or "</USER_SETTINGS_CHANGE>" in content
    if t != "USER_SETTINGS_CHANGE" and not has_tag:
        return None

    search_area = content
    if t == "USER_INPUT":
        # Platform appends <USER_SETTINGS_CHANGE> AFTER </USER_REQUEST>; never parse user-pasted prose inside <USER_REQUEST>
        req_end = content.lower().rfind("</user_request>")
        if req_end >= 0:
            search_area = content[req_end + len("</user_request>") :]
            if "<user_settings_change>" not in search_area.lower():
                return None

    if "<user_settings_change>" in search_area.lower():
        blocks = _SETTINGS_BLOCK_RE.findall(search_area)
        if blocks:
            search_area = blocks[-1]
        else:
            idx = search_area.lower().rfind("<user_settings_change>")
            if idx >= 0:
                search_area = search_area[idx + len("<user_settings_change>") :]

    from_name = ""
    raw_name = ""
    m = _SETTINGS_MODEL_RE.search(search_area)
    if m:
        from_name = m.group(1).strip().strip("`")
        raw_name = m.group(2).strip().strip("`").rstrip(".")
    else:
        m2 = _SETTINGS_TO_FALLBACK_RE.search(search_area)
        if m2:
            raw_name = m2.group(1).strip().strip("`").rstrip(".")

    if not raw_name:
        return None

    return {
        "step_index": obj.get("step_index", -1),
        "from_name": from_name,
        "raw_name": raw_name,
        "mapped_model": map_ui_model_name(raw_name, observed_models=observed_models),
    }


def analyze_model_evidence(
    entries: list[dict[str, Any]],
    state_model: str | None = None,
    parent_orchestrator: bool | str | None = None,
) -> dict[str, Any]:
    """Bidirectional Orchestrator & model evidence resolution (aligned with Phase 0 Verification 4)."""
    models_seen: list[str] = []
    last_model: str | None = None
    last_model_step = -1
    last_orchestrator_step = -1
    last_orchestrator_model: str | None = None
    last_user_input_step = -1
    last_explicit_user_step = -1
    plan_off_count = 0
    last_plan_off_step = -1
    plan_on_count = 0
    last_plan_on_step = -1
    last_settings_change: dict[str, Any] | None = None

    for obj in entries:
        if obj.get("type") == "PLANNER_RESPONSE":
            m = obj.get("model")
            if m and m not in models_seen:
                models_seen.append(str(m))

    for obj in entries:
        step = obj.get("step_index", -1)
        if not isinstance(step, int):
            try:
                step = int(step)
            except Exception:
                step = -1
        t = obj.get("type")
        source = obj.get("source")
        content = str(obj.get("content") or "")

        if t == "USER_INPUT":
            last_user_input_step = step
            if source in (None, "", "USER_EXPLICIT"):
                last_explicit_user_step = step

        if t == "PLANNER_RESPONSE":
            m = obj.get("model")
            if m:
                m_str = str(m)
                if m_str not in models_seen:
                    models_seen.append(m_str)
                last_model = m_str
                last_model_step = step
                if is_orchestrator_model_id(m_str):
                    last_orchestrator_step = step
                    last_orchestrator_model = m_str

        if t in ("GENERIC", "SYSTEM_MESSAGE", "USER_SETTINGS_CHANGE", None):
            if "Plan mode is off" in content:
                plan_off_count += 1
                last_plan_off_step = step
            if "Plan mode is on" in content or "[plan review]" in content.lower():
                plan_on_count += 1
                last_plan_on_step = step

        sc = _extract_settings_change(obj, observed_models=models_seen)
        if sc is not None:
            last_settings_change = sc

    last_plan_transition_step = max(last_plan_off_step, last_plan_on_step)
    last_orch_evidence_step = max(last_orchestrator_step, last_plan_transition_step)
    settings_step = int(last_settings_change["step_index"]) if last_settings_change else -1
    settings_model = last_settings_change.get("mapped_model") if last_settings_change else None
    settings_raw_lower = str((last_settings_change or {}).get("raw_name") or "").strip().lower()
    settings_from = str((last_settings_change or {}).get("from_name") or "").strip().lower()
    is_initial_none_setting = bool(
        last_settings_change is not None and settings_step <= 0 and settings_from == "none"
    )
    settings_looks_orchestrator = bool(
        is_orchestrator_model_id(settings_model) or ("orchestrator" in settings_raw_lower)
    )

    parent_orch_model: str | None = (
        parent_orchestrator
        if isinstance(parent_orchestrator, str) and is_orchestrator_model_id(parent_orchestrator)
        else None
    )
    parent_orch_flag = bool(parent_orchestrator is True or parent_orch_model is not None)

    if is_orchestrator_model_id(settings_model) and settings_step >= last_orchestrator_step:
        preferred_orch_model = str(settings_model)
    elif last_orchestrator_model:
        preferred_orch_model = last_orchestrator_model
    elif is_orchestrator_model_id(state_model):
        preferred_orch_model = str(state_model)
    elif parent_orch_model:
        preferred_orch_model = parent_orch_model
    else:
        preferred_orch_model = "gemini-pro-orchestrator"

    # Explicit user switch to a single model (including unknown/unmapped future model names)
    explicit_switch_to_single = bool(
        settings_step >= 0 and not is_initial_none_setting and not settings_looks_orchestrator
    )

    orchestrator_enabled = False
    inferred_model: str | None = None
    inference_reason = "default_fallback"

    if is_orchestrator_model_id(settings_model) and settings_step >= last_orch_evidence_step:
        orchestrator_enabled = True
        inferred_model = str(settings_model)
        inference_reason = "user_settings_change_orchestrator"
    elif last_orch_evidence_step >= 0 and last_orch_evidence_step >= settings_step:
        orchestrator_enabled = True
        inferred_model = preferred_orch_model
        if last_orchestrator_step >= last_plan_transition_step:
            inference_reason = "transcript_orchestrator_model"
        else:
            inference_reason = "orchestrator_plan_mode_evidence"
    elif explicit_switch_to_single and settings_step > last_orch_evidence_step:
        orchestrator_enabled = False
        if settings_model is not None:
            inferred_model = str(settings_model)
            inference_reason = "user_settings_change"
        elif last_model and last_model_step >= settings_step and not is_orchestrator_model_id(last_model):
            inferred_model = last_model
            inference_reason = "user_settings_change_observed_slug"
        elif last_model and not is_orchestrator_model_id(last_model):
            inferred_model = last_model
            inference_reason = "user_settings_change_last_model"
        elif state_model and not is_orchestrator_model_id(state_model):
            inferred_model = state_model
            inference_reason = "user_settings_change_state_fallback"
        else:
            inferred_model = DEFAULT_MODEL_FALLBACK
            inference_reason = "user_settings_change_unknown_fallback"
    elif (parent_orch_flag or is_orchestrator_model_id(state_model)) and not explicit_switch_to_single:
        orchestrator_enabled = True
        inferred_model = preferred_orch_model
        inference_reason = (
            "parent_orchestrator_inherited" if parent_orch_flag else "state_orchestrator_inherited"
        )
    elif settings_model and (
        last_model is None or last_model == settings_model or last_model_step <= settings_step
    ):
        orchestrator_enabled = False
        inferred_model = str(settings_model)
        inference_reason = "user_settings_change"
    elif last_model:
        orchestrator_enabled = is_orchestrator_model_id(last_model)
        inferred_model = last_model
        inference_reason = "transcript_latest"
    elif settings_model:
        orchestrator_enabled = is_orchestrator_model_id(settings_model)
        inferred_model = str(settings_model)
        inference_reason = "user_settings_change_fallback"
    elif state_model:
        orchestrator_enabled = is_orchestrator_model_id(state_model)
        inferred_model = state_model
        inference_reason = "state_fallback"
    else:
        orchestrator_enabled = False
        inferred_model = DEFAULT_MODEL_FALLBACK
        inference_reason = "default_fallback"

    # Phase 0 Verification 4: CreateConversation(model="gemini-pro-orchestrator") runs without
    # UI Plan mode. Only compute Plan-mode state when actual Plan transitions were observed.
    has_plan_protocol_evidence = plan_off_count > 0 or plan_on_count > 0
    if orchestrator_enabled and has_plan_protocol_evidence:
        in_plan_mode = not (
            last_plan_off_step > max(last_explicit_user_step, last_plan_on_step)
        )
    else:
        in_plan_mode = False

    return {
        "last_model": last_model,
        "last_model_step": last_model_step,
        "last_orchestrator_step": last_orchestrator_step,
        "last_orchestrator_model": last_orchestrator_model,
        "last_orch_evidence_step": last_orch_evidence_step,
        "last_user_input_step": last_user_input_step,
        "last_explicit_user_step": last_explicit_user_step,
        "models_seen": models_seen,
        "plan_off_count": plan_off_count,
        "last_plan_off_step": last_plan_off_step,
        "plan_on_count": plan_on_count,
        "last_plan_on_step": last_plan_on_step,
        "last_plan_transition_step": last_plan_transition_step,
        "settings_step": settings_step,
        "last_settings_change": last_settings_change,
        "orchestrator_enabled": orchestrator_enabled,
        "in_plan_mode": in_plan_mode,
        "inferred_model": inferred_model,
        "inference_reason": inference_reason,
    }


def _strip_user_request_wrapper(content: str) -> str:
    text = _ADDITIONAL_META_RE.sub("", content or "")
    text = _SETTINGS_BLOCK_RE.sub("", text)
    m = _USER_REQUEST_RE.search(text)
    if m:
        return m.group(1).strip()
    if "<USER_REQUEST>" in text:
        return text.split("<USER_REQUEST>", 1)[1].strip()
    return text.strip()


def _is_handoff_trigger_entry(
    obj: dict[str, Any],
    expected_handoff_marker: str | None = None,
) -> bool:
    t = obj.get("type")
    if t not in ("USER_INPUT", "SYSTEM_MESSAGE"):
        return False
    c = str(obj.get("content") or "")
    if expected_handoff_marker:
        return expected_handoff_marker in c
    if (
        "[受用户委托的会话监控通知]" in c
        or "[Session Monitor Notice]" in c
        or "[Delegated Session Monitor Notice]" in c
        or "[handoff-req:" in c
    ):
        return True
    body = _strip_user_request_wrapper(c)
    return bool(_HANDOFF_LEADING_RE.match(body))


def _empty_transcript_stats() -> dict[str, Any]:
    return {
        "exists": False,
        "lines": 0,
        "ctx": 0,
        "in_tokens": 0,
        "cache_tokens": 0,
        "out_tokens": 0,
        "model": None,
        "models_seen": [],
        "plan_off_count": 0,
        "last_settings_change": None,
        "orchestrator_enabled": False,
        "in_plan_mode": False,
        "inferred_model": None,
        "inference_reason": None,
        "last_planner_step": -1,
        "last_planner_status": None,
        "last_planner_error": None,
        "last_planner_time": None,
        "last_planner_content": "",
        "last_handoff_step": -1,
        "last_step": -1,
        "last_type": None,
        "last_status": None,
        "last_error": None,
        "last_time": None,
        "has_terminal_error": False,
        "is_quota_error": False,
        "is_rate_limit": False,
    }


def _compute_stats_from_entries(
    entries: list[dict[str, Any]],
    *,
    exists: bool = True,
    state_model: str | None = None,
    parent_orchestrator: bool | str | None = None,
    expected_handoff_marker: str | None = None,
) -> dict[str, Any]:
    stats = _empty_transcript_stats()
    stats["exists"] = exists
    stats["lines"] = len(entries)
    if not entries:
        if state_model or parent_orchestrator is not None:
            ev = analyze_model_evidence(
                [],
                state_model=state_model,
                parent_orchestrator=parent_orchestrator,
            )
            stats["orchestrator_enabled"] = ev["orchestrator_enabled"]
            stats["in_plan_mode"] = ev["in_plan_mode"]
            stats["inferred_model"] = ev["inferred_model"]
            stats["inference_reason"] = ev["inference_reason"]
        return stats

    last = entries[-1]
    stats["last_step"] = last.get("step_index", len(entries) - 1)
    stats["last_type"] = last.get("type")
    stats["last_status"] = last.get("status")
    stats["last_error"] = last.get("error")
    stats["last_time"] = last.get("created_at")

    last_handoff_step = -1
    for obj in entries:
        if _is_handoff_trigger_entry(obj, expected_handoff_marker=expected_handoff_marker):
            last_handoff_step = obj.get("step_index", -1)
    stats["last_handoff_step"] = last_handoff_step

    for obj in reversed(entries):
        if obj.get("type") == "PLANNER_RESPONSE":
            inp = obj.get("input_tokens") or 0
            cache = obj.get("cache_read_tokens") or 0
            out = obj.get("output_tokens") or 0
            stats["in_tokens"] = inp
            stats["cache_tokens"] = cache
            stats["out_tokens"] = out
            stats["ctx"] = inp + cache
            stats["model"] = obj.get("model")
            stats["last_planner_step"] = obj.get("step_index", -1)
            stats["last_planner_status"] = obj.get("status")
            stats["last_planner_error"] = obj.get("error")
            stats["last_planner_time"] = obj.get("created_at")
            stats["last_planner_content"] = str(obj.get("content") or "")
            break

    evidence = analyze_model_evidence(
        entries,
        state_model=state_model,
        parent_orchestrator=parent_orchestrator,
    )
    stats["models_seen"] = evidence["models_seen"]
    stats["plan_off_count"] = evidence["plan_off_count"]
    stats["last_settings_change"] = evidence["last_settings_change"]
    stats["orchestrator_enabled"] = evidence["orchestrator_enabled"]
    stats["in_plan_mode"] = evidence["in_plan_mode"]
    stats["inferred_model"] = evidence["inferred_model"]
    stats["inference_reason"] = evidence["inference_reason"]

    if stats["last_type"] == "ERROR_MESSAGE" or stats["last_status"] == "ERROR":
        stats["has_terminal_error"] = True
    elif (
        stats["last_planner_status"] == "ERROR"
        and stats["last_planner_step"] >= stats["last_step"] - 1
    ):
        stats["has_terminal_error"] = True

    # Only include last.content when last step is ERROR_MESSAGE (never poison from GENERIC stdout)
    err_sources: list[Any] = [stats["last_error"], stats["last_planner_error"]]
    if stats["last_type"] == "ERROR_MESSAGE":
        err_sources.append(last.get("content"))
    err_blob = " ".join(str(x) for x in err_sources if x)
    stats["is_quota_error"] = bool(stats["has_terminal_error"] and is_hard_quota_exhausted(err_blob))
    stats["is_rate_limit"] = bool(stats["has_terminal_error"] and is_transient_rate_limit(err_blob))
    return stats


class TranscriptCache:
    """Incremental line-aligned (st_size, byte_offset) cache for transcript.jsonl files.

    Reads only complete newline-terminated bytes into committed state, tolerates partial trailing
    lines without dropping or failing, and automatically resets on file truncation/rewrite.
    """

    def __init__(self) -> None:
        self._files: dict[tuple[str, str], dict[str, Any]] = {}

    def prune(self, active_cids: set[str] | list[str]) -> int:
        """Evict cached transcript entries for retired conversation IDs."""
        keep = set(active_cids)
        stale_keys = [k for k in self._files if k[1] not in keep]
        for k in stale_keys:
            self._files.pop(k, None)
        return len(stale_keys)

    def read_stats(
        self,
        cid: str,
        brain_root: pathlib.Path,
        state_model: str | None = None,
        parent_orchestrator: bool | str | None = None,
        expected_handoff_marker: str | None = None,
    ) -> dict[str, Any]:
        root = pathlib.Path(brain_root)
        p = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        cache_key = (str(root), cid)
        try:
            st = p.stat()
        except OSError:
            self._files.pop(cache_key, None)
            return _empty_transcript_stats()

        file_size = st.st_size
        mtime_ns = st.st_mtime_ns
        rec = self._files.get(cache_key)

        params_key = (state_model, parent_orchestrator, expected_handoff_marker)
        if (
            rec is not None
            and rec["last_size"] == file_size
            and rec["last_mtime_ns"] == mtime_ns
            and rec["last_params"] == params_key
            and rec["last_stats"] is not None
        ):
            return dict(rec["last_stats"])

        need_reset = rec is None or file_size < rec["byte_offset"]
        if not need_reset and rec is not None and rec["byte_offset"] > 0:
            try:
                with p.open("rb") as hf:
                    head_sample = hf.read(len(rec["head_bytes"]))
                if head_sample != rec["head_bytes"]:
                    need_reset = True
            except OSError:
                need_reset = True

        if need_reset:
            rec = {
                "byte_offset": 0,
                "head_bytes": b"",
                "entries": [],
                "tail_entry": None,
                "last_size": -1,
                "last_mtime_ns": -1,
                "last_params": None,
                "last_stats": None,
            }
            self._files[cache_key] = rec

        assert rec is not None
        if file_size > rec["byte_offset"] or (
            file_size != rec["last_size"] or mtime_ns != rec["last_mtime_ns"]
        ):
            try:
                with p.open("rb") as f:
                    if rec["byte_offset"] == 0 and file_size > 0:
                        rec["head_bytes"] = f.read(min(64, file_size))
                    f.seek(rec["byte_offset"])
                    chunk = f.read()
                    fst = os.fstat(f.fileno())
                    file_size = fst.st_size
                    mtime_ns = fst.st_mtime_ns
            except OSError:
                self._files.pop(cache_key, None)
                return _empty_transcript_stats()

            last_nl = chunk.rfind(b"\n")
            if last_nl >= 0:
                complete_bytes = chunk[: last_nl + 1]
                for bline in complete_bytes.splitlines():
                    s = bline.strip()
                    if not s or not s.endswith(b"}"):
                        continue
                    try:
                        obj = json.loads(s.decode("utf-8", errors="replace"))
                        if isinstance(obj, dict):
                            rec["entries"].append(obj)
                    except Exception:
                        continue
                rec["byte_offset"] += last_nl + 1
                remainder = chunk[last_nl + 1 :]
            else:
                remainder = chunk

            tail_entry: dict[str, Any] | None = None
            rem_s = remainder.strip()
            if rem_s and rem_s.endswith(b"}"):
                try:
                    cand = json.loads(rem_s.decode("utf-8"))
                    if isinstance(cand, dict):
                        tail_entry = cand
                except (UnicodeDecodeError, json.JSONDecodeError):
                    tail_entry = None
            rec["tail_entry"] = tail_entry

        all_entries = (
            rec["entries"] + [rec["tail_entry"]]
            if rec["tail_entry"] is not None
            else rec["entries"]
        )
        stats = _compute_stats_from_entries(
            all_entries,
            exists=True,
            state_model=state_model,
            parent_orchestrator=parent_orchestrator,
            expected_handoff_marker=expected_handoff_marker,
        )
        rec["last_size"] = file_size
        rec["last_mtime_ns"] = mtime_ns
        rec["last_params"] = params_key
        rec["last_stats"] = stats
        return dict(stats)


def parse_transcript_file(
    p: pathlib.Path,
    *,
    state_model: str | None = None,
    parent_orchestrator: bool | str | None = None,
    expected_handoff_marker: str | None = None,
) -> dict[str, Any]:
    if not p.exists():
        return _empty_transcript_stats()
    entries = parse_transcript_entries(p)
    return _compute_stats_from_entries(
        entries,
        exists=True,
        state_model=state_model,
        parent_orchestrator=parent_orchestrator,
        expected_handoff_marker=expected_handoff_marker,
    )


def extract_opening_prompt(reply_content: str, doc_content: str = "") -> str | None:
    """Extract continuation opening prompt via standalone-line HANDOFF_PROMPT_BEGIN/END or fenced fallback.

    Requires BEGIN and END HTML comments on standalone lines to avoid capturing inline prose
    mentions (e.g. 'wrap between <!-- HANDOFF_PROMPT_BEGIN --> 与 <!-- HANDOFF_PROMPT_END -->').
    When multiple standalone blocks exist, selects the last substantive block.
    """
    for source in (reply_content or "", doc_content or ""):
        raw_blocks = _OPENING_PROMPT_BLOCK_RE.findall(source)
        if not raw_blocks:
            continue
        cleaned_blocks: list[str] = []
        for raw_inner in raw_blocks:
            inner = raw_inner.strip()
            fence = _SINGLE_FENCE_RE.match(inner)
            if fence:
                inner = fence.group(2).strip()
            if inner:
                cleaned_blocks.append(inner)
        if not cleaned_blocks:
            continue
        # Prefer the last substantive block (>= 30 chars, multiline, or references a path/.md)
        substantive = [
            b
            for b in cleaned_blocks
            if len(b) >= 30 or ("\n" in b) or (".md" in b.lower()) or ("/" in b) or ("\\" in b)
        ]
        if substantive:
            return substantive[-1]
        # Fallback to last non-trivial standalone block (>= 4 chars; never single char like "与")
        non_trivial = [b for b in cleaned_blocks if len(b) >= 4]
        if non_trivial:
            return non_trivial[-1]

    for source in (reply_content or "", doc_content or ""):
        matches = list(_OPENING_PROMPT_FALLBACK_RE.finditer(source))
        for m2 in reversed(matches):
            inner = m2.group(2).strip()
            if len(inner) >= 4:
                return inner

    return None


def read_last_planner_full(
    cid: str,
    brain_root: pathlib.Path,
    state_model: str | None = None,
    min_doc_mtime: float | None = None,
) -> dict[str, Any]:
    """Read the latest PLANNER_RESPONSE without truncation, verifying step_index in transcript_full."""
    logs_dir = pathlib.Path(brain_root) / cid / ".system_generated" / "logs"
    compact_p = logs_dir / "transcript.jsonl"
    full_p = logs_dir / "transcript_full.jsonl"
    if not compact_p.exists():
        return {"error": f"transcript.jsonl not found for {cid}"}

    raw_lines = compact_p.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[dict[str, Any]] = []
    target_idx: int | None = None
    target_obj: dict[str, Any] | None = None
    for i, line in enumerate(raw_lines):
        s = line.strip()
        if not s or not s.endswith("}"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        entries.append(obj)
        if obj.get("type") == "PLANNER_RESPONSE":
            target_idx = i
            target_obj = obj

    if target_obj is None:
        return {"error": "No PLANNER_RESPONSE found"}

    target_step = target_obj.get("step_index")
    if (target_obj.get("truncated_fields") or not target_obj.get("content")) and full_p.exists():
        matched_full: dict[str, Any] | None = None
        try:
            with full_p.open("r", encoding="utf-8", errors="replace") as f:
                for idx, fline in enumerate(f):
                    if idx == target_idx:
                        try:
                            cand = json.loads(fline)
                            if (
                                isinstance(cand, dict)
                                and cand.get("type") == "PLANNER_RESPONSE"
                                and cand.get("step_index") == target_step
                            ):
                                matched_full = cand
                        except Exception:
                            pass
                        break
            if matched_full is None:
                with full_p.open("r", encoding="utf-8", errors="replace") as f:
                    for fline in f:
                        s = fline.strip()
                        if not s or not s.endswith("}"):
                            continue
                        try:
                            cand = json.loads(s)
                        except Exception:
                            continue
                        if (
                            isinstance(cand, dict)
                            and cand.get("type") == "PLANNER_RESPONSE"
                            and cand.get("step_index") == target_step
                        ):
                            matched_full = cand
        except OSError:
            matched_full = None

        if matched_full is not None:
            target_obj = matched_full

    content = str(target_obj.get("content") or "")
    is_handoff, file_checks = looks_like_handoff_reply(
        content,
        min_mtime=min_doc_mtime,
        expected_from_cid=cid,
    )
    evidence = analyze_model_evidence(entries, state_model=state_model)
    opening_prompt = extract_opening_prompt(content)

    return {
        "cid": cid,
        "step_index": target_obj.get("step_index"),
        "status": target_obj.get("status"),
        "created_at": target_obj.get("created_at"),
        "model": target_obj.get("model"),
        "model_evidence": evidence,
        "looks_like_handoff": is_handoff,
        "content": content,
        "referenced_md_files": file_checks,
        "extracted_opening_prompt": opening_prompt,
    }


def read_transcript_tail(cid: str, brain_root: pathlib.Path, n: int = 5) -> dict[str, Any]:
    p = pathlib.Path(brain_root) / cid / ".system_generated" / "logs" / "transcript.jsonl"
    entries = parse_transcript_entries(p)
    evidence = analyze_model_evidence(entries)
    tail = []
    for e in entries[-max(1, n) :]:
        inp = e.get("input_tokens") or 0
        cache = e.get("cache_read_tokens") or 0
        tail.append(
            {
                "step_index": e.get("step_index"),
                "created_at": e.get("created_at"),
                "type": e.get("type"),
                "status": e.get("status"),
                "model": e.get("model"),
                "ctx": (inp + cache) if e.get("type") == "PLANNER_RESPONSE" else None,
                "error": e.get("error"),
                "preview": str(e.get("content") or "")[:240],
            }
        )
    return {
        "cid": cid,
        "total_entries": len(entries),
        "last_step": entries[-1].get("step_index") if entries else -1,
        "model_evidence": evidence,
        "tail": tail,
    }


def _is_pure_ack_noise(cleaned: str) -> bool:
    max_len = 32 if cleaned.isascii() else 15
    if len(cleaned) > max_len:
        return False
    if _CONSTRAINT_KEYWORD_RE.search(cleaned) or _AUTH_ACTION_KEYWORD_RE.search(cleaned):
        return False
    stripped = re.sub(r"[\s。！？.!?,，、~～:：;；]+$", "", cleaned).strip().lower()
    if not stripped:
        return True
    if stripped in _PURE_ACK_WORDS:
        return True

    # Handle compound short ack phrases such as "好，继续", "好的继续吧", "ok 继续", "thanks, go ahead"
    # Match multi-word ack phrases first before splitting individual words
    remaining = re.sub(r"[。！？.!?,，、~～:：;；]+", " ", stripped)
    remaining = re.sub(r"\s+", " ", remaining).strip()
    if remaining in _PURE_ACK_WORDS:
        return True
    for phrase in _PURE_ACK_TOKENS_DESC:
        if " " in phrase and phrase in remaining:
            remaining = re.sub(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", " ", remaining)
            remaining = re.sub(r"\s+", " ", remaining).strip()
    if not remaining:
        return True

    parts = [p for p in remaining.split() if p]
    if parts and all(p in _PURE_ACK_WORDS for p in parts):
        return True

    # Greedy segmentation of punctuation-stripped short string using pure ack vocabulary
    compact = "".join(parts)
    if compact:
        pos = 0
        while pos < len(compact):
            matched = False
            for tok in _PURE_ACK_TOKENS_DESC:
                if " " in tok:
                    continue
                if compact.startswith(tok, pos):
                    pos += len(tok)
                    matched = True
                    break
            if not matched:
                break
        if pos == len(compact):
            return True

    return False


def _cap_anchor_text(
    text: str,
    step_index: int,
    cap: int,
    overflow_dir: pathlib.Path | None,
    *,
    file_prefix: str = "",
    lang: str = DEFAULT_LANG,
) -> tuple[str, str | None]:
    if len(text) <= cap:
        return text, None

    overflow_path: str | None = None
    if overflow_dir is not None:
        od = pathlib.Path(overflow_dir)
        od.mkdir(parents=True, exist_ok=True)
        fname = (
            f"{file_prefix}_user_input_step{step_index}.txt"
            if file_prefix
            else f"user_input_step{step_index}.txt"
        )
        fpath = od / fname
        atomic_write_text(fpath, text)
        overflow_path = str(fpath)

    is_zh = normalize_lang(lang) == "zh-CN"
    if overflow_path:
        suffix = (
            f"\n...[已截断，原文共 {len(text)} 字，完整内容已转存: {overflow_path}]"
            if is_zh
            else f"\n...[truncated from {len(text)} chars; full text saved to: {overflow_path}]"
        )
    else:
        suffix = (
            f"\n...[已截断，原文共 {len(text)} 字]"
            if is_zh
            else f"\n...[truncated from {len(text)} chars]"
        )

    if cap <= len(suffix):
        return suffix[:cap], overflow_path
    keep = max(0, cap - len(suffix))
    return text[:keep].rstrip() + suffix, overflow_path


def extract_structured_anchors(
    entries: list[dict[str, Any]],
    *,
    root_anchor_override: str | None = None,
    max_recent: int = 2,
    per_item_cap: int = 1500,
    total_cap: int = 4000,
    overflow_dir: pathlib.Path | None = None,
    cid: str | None = None,
    cid_prefix: str | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """Extract Gen-0 root anchor + recent substantive user directives (strictly <= total_cap).

    Preserves GEMINI.md action-authorization turns (e.g. '启动', '批准', 'start', 'approve') while
    filtering monitor nudge templates, /handoff / control slash commands, and pure conversational acks.
    """
    eff_lang = normalize_lang(lang) if lang is not None else resolve_runtime_lang()
    is_zh = eff_lang == "zh-CN"
    raw_prefix = (cid_prefix or (cid[:8] if cid else "") or "").strip().rstrip("_")
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", raw_prefix) if raw_prefix else ""

    dedup_order: list[int] = []
    by_step: dict[int, dict[str, Any]] = {}
    fallback_step = 0
    for obj in entries:
        if obj.get("type") != "USER_INPUT":
            continue
        if obj.get("source") == "SYSTEM":
            continue
        raw_step = obj.get("step_index")
        step = raw_step if isinstance(raw_step, int) else fallback_step
        fallback_step = max(fallback_step, step + 1)
        if step not in by_step:
            dedup_order.append(step)
        by_step[step] = obj

    substantive: list[dict[str, Any]] = []
    embedded_root_anchor = ""
    filtered_count = 0

    for step in dedup_order:
        raw_content = str(by_step[step].get("content") or "")
        if any(marker in raw_content for marker in _MONITOR_NUDGE_MARKERS):
            filtered_count += 1
            continue

        # Recover embedded Gen-0 anchor from step 0 continuation prompt if DB override is absent
        if not embedded_root_anchor and step == 0 and RUNTIME_ANCHOR_BEGIN in raw_content:
            m_gen0 = _EMBEDDED_GEN0_RE.search(raw_content)
            if m_gen0:
                embedded_root_anchor = m_gen0.group(1).strip()

        cleaned = _strip_user_request_wrapper(raw_content)
        cleaned = _RUNTIME_ANCHOR_BLOCK_RE.sub("", cleaned).strip()
        if not cleaned:
            filtered_count += 1
            continue
        if _CONTROL_SLASH_RE.match(cleaned):
            filtered_count += 1
            continue
        if _is_pure_ack_noise(cleaned):
            filtered_count += 1
            continue

        substantive.append({"step_index": step, "text": cleaned})

    root_text_raw = ""
    root_step: int | None = None
    remaining: list[dict[str, Any]] = []
    if root_anchor_override and root_anchor_override.strip():
        root_text_raw = root_anchor_override.strip()
        root_step = 0
        remaining = [it for it in substantive if it["text"] != root_text_raw]
    elif embedded_root_anchor:
        root_text_raw = embedded_root_anchor
        root_step = 0
        remaining = [it for it in substantive if it["text"] != root_text_raw]
    elif substantive:
        root_text_raw = substantive[0]["text"]
        root_step = int(substantive[0]["step_index"])
        remaining = substantive[1:]

    chosen_recent: list[dict[str, Any]] = []
    if max_recent > 0 and remaining:
        if len(remaining) <= max_recent:
            chosen_recent = list(remaining)
        else:
            selected_indices: set[int] = {len(remaining) - 1}
            need = max_recent - 1
            if need > 0:
                priority_idxs = [
                    idx
                    for idx in range(len(remaining) - 2, -1, -1)
                    if _CONSTRAINT_KEYWORD_RE.search(remaining[idx]["text"])
                    or _AUTH_ACTION_KEYWORD_RE.search(remaining[idx]["text"])
                ]
                for idx in priority_idxs[:need]:
                    selected_indices.add(idx)
                if len(selected_indices) < max_recent:
                    for idx in range(len(remaining) - 2, -1, -1):
                        if idx not in selected_indices:
                            selected_indices.add(idx)
                            if len(selected_indices) >= max_recent:
                                break
            chosen_recent = [remaining[i] for i in sorted(selected_indices)]

    overflow_files: list[str] = []
    capped_root = ""
    if root_text_raw:
        capped_root, ov = _cap_anchor_text(
            root_text_raw,
            root_step if root_step is not None else 0,
            per_item_cap,
            overflow_dir,
            file_prefix=safe_prefix,
            lang=eff_lang,
        )
        if ov:
            overflow_files.append(ov)

    capped_recent: list[dict[str, Any]] = []
    for it in chosen_recent:
        ctext, ov = _cap_anchor_text(
            it["text"],
            int(it["step_index"]),
            per_item_cap,
            overflow_dir,
            file_prefix=safe_prefix,
            lang=eff_lang,
        )
        if ov:
            overflow_files.append(ov)
        capped_recent.append(
            {
                "step_index": int(it["step_index"]),
                "text": ctext,
                "overflow_file": ov,
            }
        )

    def _render_block(r_text: str, rec_items: list[dict[str, Any]]) -> str:
        if not r_text and not rec_items:
            return ""
        parts = [RUNTIME_ANCHOR_BEGIN]
        if r_text:
            parts.append(
                "### Gen-0 原始目标与硬约束（根锚点）"
                if is_zh
                else "### Gen-0 Root Anchor (Non-Negotiable Constraints)"
            )
            parts.append(r_text)
        if rec_items:
            parts.append(
                "### 本代近期实质用户指令"
                if is_zh
                else "### Recent Substantive Directives"
            )
            for item in rec_items:
                parts.append(f"- [step {item['step_index']}] {item['text']}")
        parts.append(RUNTIME_ANCHOR_END)
        return "\n".join(parts)

    rendered = _render_block(capped_root, capped_recent)

    if len(rendered) > total_cap:
        excess = len(rendered) - total_cap
        for item in reversed(capped_recent):
            if excess <= 0:
                break
            cur_txt = item["text"]
            min_keep = 80
            reducible = max(0, len(cur_txt) - min_keep)
            if reducible <= 0:
                continue
            cut = min(reducible, excess + 24)
            new_limit = max(min_keep, len(cur_txt) - cut)
            if item["overflow_file"]:
                note = (
                    f"...[转存: {item['overflow_file']}]"
                    if is_zh
                    else f"...[saved: {item['overflow_file']}]"
                )
                head_len = max(0, new_limit - len(note))
                item["text"] = cur_txt[:head_len].rstrip() + note
            else:
                item["text"] = cur_txt[: max(0, new_limit - 3)].rstrip() + "..."
            rendered = _render_block(capped_root, capped_recent)
            excess = len(rendered) - total_cap

        if len(rendered) > total_cap and capped_root:
            excess = len(rendered) - total_cap
            new_root_len = max(0, len(capped_root) - excess - 3)
            capped_root = capped_root[:new_root_len].rstrip() + "..."
            rendered = _render_block(capped_root, capped_recent)

        if len(rendered) > total_cap:
            end_tag = "\n" + RUNTIME_ANCHOR_END
            if total_cap > len(RUNTIME_ANCHOR_BEGIN) + len(end_tag) + 4:
                rendered = rendered[: total_cap - len(end_tag)].rstrip() + end_tag
            else:
                rendered = rendered[:total_cap]

    return {
        "root_anchor": capped_root,
        "root_step": root_step,
        "recent_directives": capped_recent,
        "recent_inputs": capped_recent,
        "overflow_files": overflow_files,
        "rendered": rendered,
        "total_chars": len(rendered),
        "filtered_count": filtered_count,
    }


def inject_handoff_metadata_and_ancestors(
    doc_path: str | pathlib.Path,
    metadata: dict[str, Any],
    ancestors: list[dict[str, Any]],
) -> str:
    """Idempotently write/update YAML frontmatter metadata and ancestor list.

    Preserves any existing custom YAML frontmatter keys, safely escapes special YAML scalars,
    and accepts both 'transcript_full' and 'transcript_full_path' in ancestor records.
    """
    target = pathlib.Path(doc_path)
    existing_text = ""
    if target.exists():
        existing_text = target.read_text(encoding="utf-8", errors="replace")

    old_meta, body = parse_yaml_frontmatter(existing_text)

    yaml_lines: list[str] = ["---"]
    meta_dict: dict[str, Any] = {}
    if isinstance(old_meta, dict):
        meta_dict.update(old_meta)
    meta_dict.update(metadata or {})
    meta_dict.setdefault("handoff_schema", "agy-handoff-v2.1")

    eff_ancestors = ancestors if ancestors is not None else meta_dict.get("ancestors") or []
    for k, v in meta_dict.items():
        if k == "ancestors":
            continue
        if isinstance(v, list):
            if not v:
                yaml_lines.append(f"{k}: []")
            else:
                yaml_lines.append(f"{k}:")
                for elem in v:
                    yaml_lines.append(f"  - {_yaml_dump_scalar(elem)}")
        elif isinstance(v, dict):
            if not v:
                yaml_lines.append(f"{k}: {{}}")
            else:
                yaml_lines.append(f"{k}:")
                for sk, sv in v.items():
                    yaml_lines.append(f"  {sk}: {_yaml_dump_scalar(sv)}")
        else:
            yaml_lines.append(f"{k}: {_yaml_dump_scalar(v)}")

    if not eff_ancestors:
        yaml_lines.append("ancestors: []")
    else:
        yaml_lines.append("ancestors:")
        for anc in eff_ancestors:
            if not isinstance(anc, dict):
                yaml_lines.append(f"  - {_yaml_dump_scalar(anc)}")
                continue
            gen_val = anc.get("gen") if anc.get("gen") is not None else anc.get("generation")
            cid_val = anc.get("cid")
            doc_val = anc.get("doc") if "doc" in anc else anc.get("handoff_doc_path")
            tr_val = anc.get("transcript_full") or anc.get("transcript_full_path")
            ordered = [
                ("gen", gen_val),
                ("cid", cid_val),
                ("doc", doc_val),
                ("transcript_full", tr_val),
            ]
            first = True
            for ak, av in ordered:
                prefix = "  - " if first else "    "
                yaml_lines.append(f"{prefix}{ak}: {_yaml_dump_scalar(av)}")
                first = False
    yaml_lines.append("---")

    clean_body = body.lstrip("\r\n")
    if clean_body:
        updated = "\n".join(yaml_lines) + "\n\n" + clean_body
        if not updated.endswith("\n"):
            updated += "\n"
    else:
        updated = "\n".join(yaml_lines) + "\n"

    atomic_write_text(target, updated)
    return updated


def inspect_swarm_and_subagents(
    cid: str,
    brain_root: pathlib.Path,
    check_subagent_rpc: bool = False,
) -> dict[str, Any]:
    """Fast (<1ms) disk check of swarm/members.json plus optional pending invoke_subagent probe."""
    root = pathlib.Path(brain_root)
    conv_dir = root / cid
    members_path = conv_dir / ".system_generated" / "swarm" / "members.json"
    active_workers: list[dict[str, Any]] = []
    swarm_member_cids: set[str] = set()
    has_swarm = members_path.exists()

    if has_swarm:
        try:
            data = json.loads(members_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            data = {}
        members_raw = data.get("members") if isinstance(data, dict) else None

        items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(members_raw, dict):
            for m_name, m_val in members_raw.items():
                if isinstance(m_val, dict):
                    items.append((str(m_name), m_val))
        elif isinstance(members_raw, list):
            for idx, m_val in enumerate(members_raw):
                if isinstance(m_val, dict):
                    items.append((str(m_val.get("name") or f"member_{idx}"), m_val))

        for m_name, m_val in items:
            m_cid = m_val.get("conversation_id")
            if m_cid:
                swarm_member_cids.add(str(m_cid))
            role = str(m_val.get("role") or "worker").lower()
            killed = bool(m_val.get("killed", False))
            phase = str(m_val.get("phase") or "").upper()
            if role != "coordinator" and not killed and phase != "KILLED":
                active_workers.append(
                    {
                        "name": m_name,
                        "conversation_id": m_cid,
                        "role": role,
                        "phase": m_val.get("phase"),
                        "wake_mode": m_val.get("wake_mode"),
                        "workspace_mode": m_val.get("workspace_mode", "inherit"),
                        "model": (
                            m_val.get("model")
                            or m_val.get("applied_model")
                            or m_val.get("desired_model")
                        ),
                    }
                )

    pending_subagent_cids: list[str] = []
    active_subagents: list[dict[str, Any]] = []

    if check_subagent_rpc:
        transcript_p = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        entries = parse_transcript_entries(transcript_p)
        subagents_dir = conv_dir / ".system_generated" / "subagents"
        invoked_cids: list[str] = []
        reported_cids: set[str] = set()

        def _record_subagent_cid(uid: str) -> None:
            if uid and uid != cid and uid not in swarm_member_cids and uid not in invoked_cids:
                invoked_cids.append(uid)

        for idx, obj in enumerate(entries):
            t = obj.get("type")
            if t == "PLANNER_RESPONSE":
                tool_calls = obj.get("tool_calls") or []
                subagent_tc_positions = [
                    tc_pos
                    for tc_pos, tc in enumerate(tool_calls)
                    if isinstance(tc, dict) and tc.get("name") == "invoke_subagent"
                ]
                if subagent_tc_positions:
                    # Align 1:1 with the immediately following GENERIC tool-result steps
                    generic_steps: list[dict[str, Any]] = []
                    j = idx + 1
                    while j < len(entries) and entries[j].get("type") == "GENERIC":
                        generic_steps.append(entries[j])
                        j += 1

                    for tc_pos in subagent_tc_positions:
                        if tc_pos >= len(generic_steps):
                            continue
                        g_content = str(generic_steps[tc_pos].get("content") or "")
                        explicit_hits = _EXPLICIT_SUBAGENT_CID_RE.findall(g_content)
                        if explicit_hits:
                            for uid in explicit_hits:
                                _record_subagent_cid(uid)
                        else:
                            for uid in _UUID_RE.findall(g_content):
                                if (root / uid).exists() or (subagents_dir / uid).exists():
                                    _record_subagent_cid(uid)
            elif t == "SYSTEM_MESSAGE":
                content = str(obj.get("content") or "")
                for uid in _UUID_RE.findall(content):
                    if f"sender={uid}" in content or "subagent" in content.lower():
                        reported_cids.add(uid)

        if subagents_dir.exists() and subagents_dir.is_dir():
            try:
                for child in subagents_dir.iterdir():
                    uid = child.name
                    if _UUID_RE.fullmatch(uid):
                        _record_subagent_cid(uid)
            except OSError:
                pass

        pending_subagent_cids = [u for u in invoked_cids if u not in reported_cids]
        for sub_cid in pending_subagent_cids:
            conv = get_conversation_safe(sub_cid, timeout=5)
            if isinstance(conv, dict) and "_error" not in conv:
                rs = conv.get("state", {}).get("runState")
                if rs == "RUN_STATE_RUNNING":
                    active_subagents.append({"cid": sub_cid, "runState": rs})

    return {
        "cid": cid,
        "has_swarm": has_swarm,
        "active_swarm_workers": active_workers,
        "has_active_swarm": len(active_workers) > 0,
        "pending_subagent_cids": pending_subagent_cids,
        "active_subagents": active_subagents,
        "has_active_subagents": len(active_subagents) > 0,
        "safe_to_handoff": len(active_workers) == 0 and len(active_subagents) == 0,
    }


def write_monitor_role_flag(cid: str, brain_root: pathlib.Path) -> pathlib.Path:
    """Write <brain_root>/<cid>/scratch/monitor_role.flag to exempt monitor sessions from hooks."""
    flag_path = pathlib.Path(brain_root) / cid / "scratch" / "monitor_role.flag"
    payload = {
        "role": "handoff_monitor",
        "cid": cid,
        "pid": os.getpid(),
        "updated_at": now_iso(),
    }
    atomic_write_text(flag_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return flag_path
