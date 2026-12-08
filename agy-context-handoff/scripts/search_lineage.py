#!/usr/bin/env python3
"""On-demand multi-generation lineage transcript & handoff doc search + step-range reader (V2.3).

Streams merged transcript_full.jsonl (falling back to transcript.jsonl; never touches chunks/*.jsonl)
and ancestor handoff markdown documents, with UI Revert branch pruning, Swarm/subagent child session
discovery, generation filtering, pagination, and single-step/section multi-word AND matching.
Pure Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
from typing import Any, Iterator

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import _common
from _common import get_brain_root, parse_yaml_frontmatter
from lineage_db import get_default_db_path, get_default_handoffs_dir, get_lineage_ancestors

_THINKING_KEYS = frozenset({"thinking", "thoughts", "reasoning"})
_TOOL_BATCH_RESET_TYPES = frozenset({"USER_INPUT", "ERROR_MESSAGE"})
_DEFAULT_TRANSCRIPT_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "GENERIC"})
_VALID_SCOPES = ("all", "docs", "transcripts")

_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_MD_HEADING_1_3_RE = re.compile(r"^\s{0,3}(#{1,3})\s+(.+?)\s*$")
_SAFE_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SUBAGENT_CID_KV_RE = re.compile(
    r"""(?:["']?(?:conversationId|conversation_id)["']?\s*[:=]\s*["'`]?|conversation\s+id\s*[:=]\s*["'`]?)([A-Za-z0-9_.-]{3,128})""",
    re.IGNORECASE,
)


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_step_index(value: Any) -> int:
    """Return non-negative integer step_index, or -1 if missing/invalid/negative."""
    if isinstance(value, bool) or value is None:
        return -1
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return -1
    return iv if iv >= 0 else -1


def _is_chunks_path(p: pathlib.Path) -> bool:
    if any(part.lower() == "chunks" for part in p.parts):
        return True
    try:
        return any(part.lower() == "chunks" for part in p.resolve().parts)
    except OSError:
        return False


def _safe_read_doc_file(p: pathlib.Path | None) -> str | None:
    """Safely read a handoff markdown file; strictly refuses chunks/ paths and guards OSError."""
    if p is None or _is_chunks_path(p):
        return None
    try:
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _resolve_transcript_file(
    cid: str,
    brain_root: pathlib.Path,
    explicit_full_path: str | None = None,
) -> pathlib.Path | None:
    """Resolve merged transcript_full.jsonl (fallback transcript.jsonl); strictly never reads chunks/."""
    if explicit_full_path:
        ep = pathlib.Path(explicit_full_path).expanduser()
        try:
            if not _is_chunks_path(ep) and ep.is_file():
                return ep
        except OSError:
            pass
    if (
        not cid
        or cid in (".", "..")
        or "/" in cid
        or "\\" in cid
        or not _SAFE_ID_TOKEN_RE.fullmatch(cid)
    ):
        return None
    logs_dir = brain_root / cid / ".system_generated" / "logs"
    try:
        full_p = logs_dir / "transcript_full.jsonl"
        if not _is_chunks_path(full_p) and full_p.is_file():
            return full_p
        compact_p = logs_dir / "transcript.jsonl"
        if not _is_chunks_path(compact_p) and compact_p.is_file():
            return compact_p
    except OSError:
        return None
    return None


def _resolve_handoffs_dir(explicit_dir: str | None = None) -> pathlib.Path:
    """Resolve handoffs root via explicit arg -> _common.get_handoffs_dir() -> env/default fallback."""
    if explicit_dir:
        return pathlib.Path(explicit_dir).expanduser()
    getter = getattr(_common, "get_handoffs_dir", None)
    if callable(getter):
        return pathlib.Path(getter()).expanduser()
    return get_default_handoffs_dir().expanduser()


def _parse_gen_filter(spec: str) -> list[tuple[int, int]] | None:
    """Parse --gen spec ('3', '18-23', '1,3,5-7') into validated inclusive (start, end) intervals."""
    if not isinstance(spec, str):
        return None
    stripped = spec.strip()
    if not stripped:
        return None
    intervals: list[tuple[int, int]] = []
    for raw_part in stripped.split(","):
        part = raw_part.strip()
        if not part:
            return None
        if "-" in part:
            if part.count("-") != 1:
                return None
            lo_s, hi_s = part.split("-", 1)
            lo_s = lo_s.strip()
            hi_s = hi_s.strip()
            if not (lo_s.isascii() and lo_s.isdigit() and hi_s.isascii() and hi_s.isdigit()):
                return None
            lo = int(lo_s)
            hi = int(hi_s)
            if lo < 1 or hi < 1 or lo > hi:
                return None
            intervals.append((lo, hi))
        else:
            if not (part.isascii() and part.isdigit()):
                return None
            g = int(part)
            if g < 1:
                return None
            intervals.append((g, g))
    return intervals


def _gen_matches(gen: int, intervals: list[tuple[int, int]] | None) -> bool:
    if intervals is None:
        return True
    return any(lo <= gen <= hi for lo, hi in intervals)


def _extract_tool_names(entry: dict[str, Any]) -> list[str]:
    names: list[str] = []
    tool_calls = entry.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if isinstance(tc, dict):
                n = str(tc.get("name") or "").strip()
                names.append(n)
            elif tc is not None:
                names.append(str(tc).strip())
    return names


def _iter_raw_entries_with_tool_names(
    transcript_path: pathlib.Path,
) -> Iterator[tuple[int, dict[str, Any], str | None]]:
    """Stream raw JSONL entries without Revert pruning, aligning GENERIC tool_name 1:1."""
    if _is_chunks_path(transcript_path):
        return
    pending_tools: list[str] = []
    generic_offset = 0
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                s = raw_line.strip()
                if not s or not s.endswith("}"):
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                step_idx = _parse_step_index(obj.get("step_index"))
                t = str(obj.get("type") or "")
                if t == "PLANNER_RESPONSE":
                    pending_tools = _extract_tool_names(obj)
                    generic_offset = 0
                    tool_name: str | None = None
                elif t == "GENERIC":
                    explicit = obj.get("tool_name")
                    if isinstance(explicit, str) and explicit.strip():
                        tool_name = explicit.strip()
                    elif generic_offset < len(pending_tools) and pending_tools[generic_offset]:
                        tool_name = pending_tools[generic_offset]
                    else:
                        tool_name = None
                    generic_offset += 1
                elif t in _TOOL_BATCH_RESET_TYPES:
                    pending_tools = []
                    generic_offset = 0
                    tool_name = None
                else:
                    # Preserve pending_tools across interleaved SYSTEM_MESSAGE / metadata notices
                    tool_name = None

                yield step_idx, obj, tool_name
    except OSError:
        return


def _load_transcript_timeline(
    transcript_path: pathlib.Path,
    *,
    include_reverted: bool = False,
) -> list[tuple[int, dict[str, Any], str | None]]:
    """Load transcript entries with aligned tool_name and optional UI Revert branch pruning.

    When include_reverted=False (default):
    - True UI Revert (entry_type == 'USER_INPUT' and 0 <= step_idx <= max_active_step) prunes all
      existing active entries with step_index >= step_idx (removing both the old step and any
      dangling higher-step tail from the abandoned branch), resets pending_tools / generic_offset,
      appends the new USER_INPUT, and recalculates max_active_step = step_idx.
    - Non-USER_INPUT out-of-order / mid-batch entries (e.g. interleaved higher-step SYSTEM_MESSAGE
      before lower-step GENERIC/PLANNER_RESPONSE) do NOT prune higher steps and do NOT wipe
      pending_tools; exact duplicate non-USER_INPUT step_idx replaces only that step in place.
    """
    if _is_chunks_path(transcript_path):
        return []
    if include_reverted:
        return list(_iter_raw_entries_with_tool_names(transcript_path))

    active_entries: list[tuple[int, dict[str, Any], str | None]] = []
    pos_by_step: dict[int, int] = {}
    max_active_step = -1
    pending_tools: list[str] = []
    generic_offset = 0

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                s = raw_line.strip()
                if not s or not s.endswith("}"):
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                entry_type = str(obj.get("type") or "")
                step_idx = _parse_step_index(obj.get("step_index"))

                if entry_type == "USER_INPUT" and step_idx >= 0 and step_idx <= max_active_step:
                    active_entries = [item for item in active_entries if not (item[0] >= step_idx)]
                    pending_tools = []
                    generic_offset = 0
                    active_entries.append((step_idx, obj, None))
                    pos_by_step = {
                        item[0]: idx for idx, item in enumerate(active_entries) if item[0] >= 0
                    }
                    max_active_step = step_idx
                    continue

                if entry_type == "PLANNER_RESPONSE":
                    pending_tools = _extract_tool_names(obj)
                    generic_offset = 0
                    tool_name: str | None = None
                elif entry_type == "GENERIC":
                    explicit = obj.get("tool_name")
                    if isinstance(explicit, str) and explicit.strip():
                        tool_name = explicit.strip()
                    elif generic_offset < len(pending_tools) and pending_tools[generic_offset]:
                        tool_name = pending_tools[generic_offset]
                    else:
                        tool_name = None
                    generic_offset += 1
                elif entry_type in _TOOL_BATCH_RESET_TYPES:
                    pending_tools = []
                    generic_offset = 0
                    tool_name = None
                else:
                    tool_name = None

                if step_idx >= 0 and step_idx in pos_by_step:
                    active_entries[pos_by_step[step_idx]] = (step_idx, obj, tool_name)
                else:
                    if step_idx >= 0:
                        pos_by_step[step_idx] = len(active_entries)
                        if step_idx > max_active_step:
                            max_active_step = step_idx
                    active_entries.append((step_idx, obj, tool_name))
    except OSError:
        return active_entries

    return active_entries


def _iter_entries_with_tool_names(
    transcript_path: pathlib.Path,
    *,
    include_reverted: bool = False,
) -> Iterator[tuple[dict[str, Any], str | None]]:
    """Yield (entry_dict, tool_name) pairs from the Revert-clean (or raw) transcript timeline."""
    for _, obj, tool_name in _load_transcript_timeline(
        transcript_path,
        include_reverted=include_reverted,
    ):
        yield obj, tool_name


def _build_ancestor_chain(
    *,
    doc_path: pathlib.Path | None,
    cid: str | None,
    db_path: pathlib.Path,
    brain_root: pathlib.Path,
) -> list[dict[str, Any]]:
    """Merge and deduplicate ordered ancestor entries from --doc YAML frontmatter and lineage.sqlite."""
    ordered_cids: list[str] = []
    by_cid: dict[str, dict[str, Any]] = {}

    def _merge(
        item_cid: str,
        generation: int | None = None,
        transcript_full: str | None = None,
        doc: str | None = None,
        root_lineage_id: str | None = None,
    ) -> None:
        c = str(item_cid or "").strip()
        if not c:
            return
        clean_doc = str(doc).strip() if doc and str(doc).strip() else None
        clean_root = (
            str(root_lineage_id).strip() if root_lineage_id and str(root_lineage_id).strip() else None
        )
        if c not in by_cid:
            ordered_cids.append(c)
            by_cid[c] = {
                "generation": generation if (generation is not None and generation > 0) else 0,
                "cid": c,
                "transcript_full": transcript_full,
                "doc": clean_doc,
                "handoff_doc_path": clean_doc,
                "doc_candidates": [clean_doc] if clean_doc else [],
                "root_lineage_id": clean_root,
            }
        else:
            rec = by_cid[c]
            if generation and (not rec["generation"] or generation < rec["generation"]):
                rec["generation"] = generation
            if transcript_full and not rec.get("transcript_full"):
                rec["transcript_full"] = transcript_full
            if clean_doc:
                if not rec.get("doc"):
                    rec["doc"] = clean_doc
                    rec["handoff_doc_path"] = clean_doc
                if clean_doc not in rec["doc_candidates"]:
                    rec["doc_candidates"].append(clean_doc)
            if clean_root and not rec.get("root_lineage_id"):
                rec["root_lineage_id"] = clean_root

    doc_from_cid: str | None = None
    doc_root_id: str | None = None
    doc_meta_gen = 0
    safe_doc_text = _safe_read_doc_file(doc_path)
    if doc_path is not None and safe_doc_text is not None:
        meta, _ = parse_yaml_frontmatter(safe_doc_text)
        if isinstance(meta, dict):
            raw_root = str(meta.get("root_lineage_id") or meta.get("lineage_id") or "").strip()
            if raw_root:
                doc_root_id = raw_root
            doc_meta_gen = _safe_int(meta.get("generation"), 0)
            anc_list = meta.get("ancestors")
            if isinstance(anc_list, list):
                for anc in anc_list:
                    if not isinstance(anc, dict):
                        continue
                    a_cid = str(anc.get("cid") or "").strip()
                    a_gen = _safe_int(
                        anc.get("generation") if anc.get("generation") is not None else anc.get("gen"),
                        0,
                    )
                    a_tf = anc.get("transcript_full") or anc.get("transcript_full_path")
                    a_doc = anc.get("doc") or anc.get("handoff_doc_path")
                    a_root = anc.get("root_lineage_id") or doc_root_id
                    _merge(
                        a_cid,
                        a_gen,
                        str(a_tf) if a_tf else None,
                        str(a_doc) if a_doc else None,
                        str(a_root) if a_root else None,
                    )
            raw_from = str(meta.get("from_cid") or "").strip()
            if raw_from:
                doc_from_cid = raw_from
                _merge(raw_from, doc_meta_gen, None, str(doc_path), doc_root_id)

    for seed_cid in [c for c in (doc_from_cid, cid) if c]:
        try:
            db_ancestors = get_lineage_ancestors(seed_cid, db_path=db_path, brain_root=brain_root)
        except Exception:
            db_ancestors = []
        for anc in db_ancestors:
            a_cid = str(anc.get("cid") or "").strip()
            a_gen = _safe_int(
                anc.get("generation") if anc.get("generation") is not None else anc.get("gen"),
                0,
            )
            a_tf = anc.get("transcript_full") or anc.get("transcript_full_path")
            a_doc = anc.get("doc") or anc.get("handoff_doc_path")
            a_root = anc.get("root_lineage_id")
            _merge(
                a_cid,
                a_gen,
                str(a_tf) if a_tf else None,
                str(a_doc) if a_doc else None,
                str(a_root) if a_root else None,
            )

    if cid and cid not in by_cid:
        max_gen = max((r["generation"] for r in by_cid.values()), default=0)
        _merge(cid, max_gen + 1 if max_gen > 0 else 1, None, None, doc_root_id)

    if not ordered_cids and doc_path is not None and safe_doc_text is not None:
        synth_cid = doc_from_cid or doc_root_id or doc_path.stem
        _merge(synth_cid, doc_meta_gen if doc_meta_gen > 0 else 1, None, str(doc_path), doc_root_id)

    chain = [by_cid[c] for c in ordered_cids]
    for idx, rec in enumerate(chain, start=1):
        if rec["generation"] <= 0:
            rec["generation"] = idx
    chain.sort(key=lambda r: (r["generation"], ordered_cids.index(r["cid"])))

    fallback_root = (
        next((r["root_lineage_id"] for r in chain if r.get("root_lineage_id")), None)
        or doc_root_id
        or (chain[0]["cid"] if chain else None)
    )
    if fallback_root:
        for rec in chain:
            if not rec.get("root_lineage_id"):
                rec["root_lineage_id"] = fallback_root

    return chain


def _split_markdown_sections(body: str) -> list[tuple[str, str]]:
    """Split frontmatter-stripped Markdown body into (section_title, section_body) sections on #/##/###."""
    if not body or not body.strip():
        return []

    sections: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body.splitlines():
        m_fence = _FENCE_OPEN_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                cur_lines.append(line)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                fence_char = ""
                fence_len = 0
                cur_lines.append(line)
                continue

        if not in_fence:
            m_hdr = _MD_HEADING_1_3_RE.match(line)
            if m_hdr:
                joined = "\n".join(cur_lines)
                if cur_title or joined.strip():
                    sections.append((cur_title, joined))
                cur_title = re.sub(r"\s+#+\s*$", "", m_hdr.group(2)).strip()
                cur_lines = []
                continue

        cur_lines.append(line)

    joined_tail = "\n".join(cur_lines)
    if cur_title or joined_tail.strip():
        sections.append((cur_title, joined_tail))

    return sections


def _discover_ancestor_docs(
    anc: dict[str, Any],
    *,
    handoffs_dir: pathlib.Path,
    chain_root_id: str | None,
    doc_path: pathlib.Path | None,
    doc_meta_gen: int,
    doc_meta_from: str | None,
    doc_unanchored: bool,
    seen_resolved_docs: set[str],
) -> list[pathlib.Path]:
    """Collect and globally deduplicate existing handoff .md files for ancestor (a_gen, a_cid)."""
    a_gen = int(anc["generation"])
    a_cid = str(anc["cid"])
    raw_candidates: list[pathlib.Path] = []

    # (a) anc.get("doc") / anc.get("handoff_doc_path") and merged candidates
    for key in ("doc", "handoff_doc_path"):
        val = anc.get(key)
        if isinstance(val, str) and val.strip():
            raw_candidates.append(pathlib.Path(val.strip()).expanduser())
    for cand_str in anc.get("doc_candidates") or []:
        if isinstance(cand_str, str) and cand_str.strip():
            raw_candidates.append(pathlib.Path(cand_str.strip()).expanduser())

    # (b) <handoffs_dir>/<root_lineage_id>/gen<a_gen>.md
    root_id = str(anc.get("root_lineage_id") or chain_root_id or "").strip()
    if root_id and _SAFE_ID_TOKEN_RE.fullmatch(root_id) and root_id not in (".", ".."):
        raw_candidates.append(handoffs_dir / root_id / f"gen{a_gen}.md")

    # (c) --doc itself if frontmatter generation == a_gen or from_cid == a_cid
    if doc_path is not None and not _is_chunks_path(doc_path):
        if (
            (doc_meta_gen > 0 and doc_meta_gen == a_gen)
            or (doc_meta_from and doc_meta_from == a_cid)
            or doc_unanchored
        ):
            raw_candidates.append(doc_path)

    unique_docs: list[pathlib.Path] = []
    for p in raw_candidates:
        try:
            if _is_chunks_path(p) or not p.is_file():
                continue
            resolved_key = os.path.normcase(str(p.resolve()))
        except OSError:
            continue
        if resolved_key in seen_resolved_docs:
            continue
        seen_resolved_docs.add(resolved_key)
        unique_docs.append(p)

    return unique_docs


def _extract_subagent_role(raw_args: Any) -> str | None:
    args_dict: dict[str, Any] | None = None
    if isinstance(raw_args, dict):
        args_dict = raw_args
    elif isinstance(raw_args, str) and raw_args.lstrip().startswith("{"):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                args_dict = parsed
        except json.JSONDecodeError:
            args_dict = None
    if not args_dict:
        return None
    for key in (
        "Role",
        "role",
        "TypeName",
        "type_name",
        "typeName",
        "SubagentName",
        "subagent_name",
        "subagentName",
        "AgentName",
        "agent_name",
        "Name",
        "name",
        "agent",
    ):
        val = args_dict.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _collect_cids_from_json_value(val: Any, out: list[str]) -> None:
    if isinstance(val, dict):
        for k, v in val.items():
            if k in ("conversationId", "conversation_id") and isinstance(v, str) and v.strip():
                out.append(v.strip())
            elif isinstance(v, (dict, list)):
                _collect_cids_from_json_value(v, out)
    elif isinstance(val, list):
        for item in val:
            if isinstance(item, (dict, list)):
                _collect_cids_from_json_value(item, out)


def _extract_candidate_child_cids(entry: dict[str, Any]) -> list[str]:
    found: list[str] = []
    _collect_cids_from_json_value(entry, found)

    content = str(entry.get("content") or "")
    if content:
        trimmed = content.strip()
        if trimmed.startswith(("{", "[")):
            try:
                parsed = json.loads(trimmed)
                _collect_cids_from_json_value(parsed, found)
            except json.JSONDecodeError:
                pass
        for m in _SUBAGENT_CID_KV_RE.finditer(content):
            cand = m.group(1).strip().rstrip(".,;)")
            if cand:
                found.append(cand)

    deduped: list[str] = []
    seen: set[str] = set()
    for cid_cand in found:
        if (
            cid_cand not in seen
            and cid_cand not in (".", "..")
            and _SAFE_ID_TOKEN_RE.fullmatch(cid_cand)
        ):
            seen.add(cid_cand)
            deduped.append(cid_cand)
    return deduped


def _discover_child_sessions(
    a_cid: str,
    main_entries: list[tuple[int, dict[str, Any], str | None]],
    *,
    brain_root: pathlib.Path,
    excluded_cids: set[str],
    seen_child_cids: set[str],
) -> list[dict[str, Any]]:
    """Discover Swarm workers (Source A) and invoke_subagent children (Source B) for ancestor a_cid."""
    discovered: list[dict[str, Any]] = []

    def _register(child_cid: str, worker_name: str, require_existing_transcript: bool) -> None:
        c_cid = child_cid.strip()
        if (
            not c_cid
            or c_cid in (".", "..")
            or not _SAFE_ID_TOKEN_RE.fullmatch(c_cid)
            or c_cid in excluded_cids
            or c_cid in seen_child_cids
        ):
            return
        t_path = _resolve_transcript_file(c_cid, brain_root)
        if require_existing_transcript and t_path is None:
            return
        seen_child_cids.add(c_cid)
        discovered.append({
            "cid": c_cid,
            "worker_name": worker_name.strip() if worker_name.strip() else c_cid,
            "transcript_path": t_path,
        })

    # Source A: <brain_root>/<a_cid>/.system_generated/swarm/members.json
    members_path = brain_root / a_cid / ".system_generated" / "swarm" / "members.json"
    try:
        has_members = members_path.is_file()
    except OSError:
        has_members = False

    if has_members:
        try:
            raw_data = json.loads(members_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            raw_data = None

        member_pairs: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_data, dict):
            if "members" in raw_data and isinstance(raw_data["members"], (dict, list)):
                m_container = raw_data["members"]
                if isinstance(m_container, dict):
                    for k, v in m_container.items():
                        if isinstance(v, dict):
                            member_pairs.append((str(k), v))
                else:
                    for idx, v in enumerate(m_container):
                        if isinstance(v, dict):
                            member_pairs.append((f"worker-{idx + 1}", v))
            else:
                for k, v in raw_data.items():
                    if isinstance(v, dict):
                        member_pairs.append((str(k), v))
        elif isinstance(raw_data, list):
            for idx, v in enumerate(raw_data):
                if isinstance(v, dict):
                    member_pairs.append((f"worker-{idx + 1}", v))

        for fallback_name, info in member_pairs:
            role = str(info.get("role") or "").strip().lower()
            w_name = str(
                info.get("worker_name")
                or info.get("name")
                or info.get("roster_name")
                or fallback_name
            ).strip()
            if role == "coordinator" or w_name.lower() == "coordinator":
                continue
            # Do NOT skip killed: true workers — completed workers hold the actual work transcripts
            c_cid = str(
                info.get("conversation_id")
                or info.get("conversationId")
                or info.get("cid")
                or info.get("id")
                or ""
            ).strip()
            if c_cid:
                _register(c_cid, w_name or fallback_name, require_existing_transcript=False)

    # Source B: invoke_subagent tool calls + GENERIC conversationId / conversation_id outputs
    def _is_invoke_subagent_tool(name: str) -> bool:
        n = name.strip()
        return n == "invoke_subagent" or n.endswith(":invoke_subagent")

    pending_calls: list[dict[str, Any]] = []
    call_offset = 0
    last_subagent_role: str | None = None

    for _, obj, tool_name in main_entries:
        et = str(obj.get("type") or "")
        if et == "PLANNER_RESPONSE":
            raw_tcs = obj.get("tool_calls")
            pending_calls = (
                [tc if isinstance(tc, dict) else {} for tc in raw_tcs]
                if isinstance(raw_tcs, list)
                else []
            )
            call_offset = 0
            for tc in pending_calls:
                if _is_invoke_subagent_tool(str(tc.get("name") or "")):
                    role = _extract_subagent_role(tc.get("args"))
                    if role:
                        last_subagent_role = role
                    if isinstance(tc.get("args"), dict):
                        for cand in _extract_candidate_child_cids(tc["args"]):
                            _register(cand, role or "subagent", require_existing_transcript=True)
        elif et == "GENERIC":
            has_aligned_tc = call_offset < len(pending_calls)
            aligned_tc = pending_calls[call_offset] if has_aligned_tc else {}
            call_offset += 1
            aligned_name = str(aligned_tc.get("name") or "").strip() or (tool_name or "")
            is_subagent_call = _is_invoke_subagent_tool(aligned_name)
            is_unaligned_bare_generic = not aligned_name and not pending_calls
            if is_subagent_call or is_unaligned_bare_generic:
                step_role = (
                    _extract_subagent_role(aligned_tc.get("args"))
                    if is_subagent_call
                    else None
                ) or last_subagent_role or "subagent"
                for cand in _extract_candidate_child_cids(obj):
                    _register(cand, step_role, require_existing_transcript=True)
        elif et in _TOOL_BATCH_RESET_TYPES:
            pending_calls = []
            call_offset = 0

    return discovered


def _make_snippet(text: str, start: int, end: int, max_chars: int) -> str:
    """Slice directly on original text offsets (CRLF-safe) before normalizing whitespace."""
    if not text:
        return ""
    match_len = max(1, end - start)
    if len(text) <= max_chars:
        return re.sub(r"\s+", " ", text).strip()
    pad = max(0, (max_chars - match_len) // 2)
    win_start = max(0, start - pad)
    win_end = min(len(text), max(end, win_start + max_chars))
    win_start = max(0, min(start, win_end - max_chars))
    snippet = re.sub(r"\s+", " ", text[win_start:win_end]).strip()
    if len(snippet) > max_chars:
        snippet = snippet[: max(1, max_chars)].rstrip()
    if win_start > 0:
        snippet = "..." + snippet
    if win_end < len(text):
        snippet = snippet + "..."
    return snippet


def _match_transcript_step(
    obj: dict[str, Any],
    entry_type: str,
    tool_name: str | None,
    *,
    multi_terms: list[re.Pattern[str]] | None,
    single_pattern: re.Pattern[str] | None,
    context_chars: int,
) -> str | None:
    """Match a single transcript step and return a context snippet if matched, else None."""
    primary_candidates: list[str] = []
    content_s = str(obj.get("content") or "")
    if content_s:
        primary_candidates.append(content_s)
    if obj.get("error"):
        primary_candidates.append(str(obj.get("error")))
    if entry_type == "PLANNER_RESPONSE" and obj.get("tool_calls"):
        primary_candidates.append(json.dumps(obj.get("tool_calls"), ensure_ascii=False))

    if multi_terms is not None:
        all_fields = list(primary_candidates)
        if tool_name:
            all_fields.append(tool_name)
        if not all_fields:
            return None

        for tp in multi_terms:
            if not any(tp.search(field) is not None for field in all_fields):
                return None

        # Build snippet around the first matched term in content / error / tool_calls
        for tp in multi_terms:
            for cand in primary_candidates:
                m = tp.search(cand)
                if m is not None:
                    return _make_snippet(cand, m.start(), m.end(), context_chars)

        # Fallback if terms matched only tool_name
        if primary_candidates:
            first_text = primary_candidates[0]
            return _make_snippet(first_text, 0, min(1, len(first_text)), context_chars)
        if tool_name:
            m_tn = multi_terms[0].search(tool_name)
            start = m_tn.start() if m_tn else 0
            end = m_tn.end() if m_tn else len(tool_name)
            return _make_snippet(tool_name, start, end, context_chars)
        return ""

    assert single_pattern is not None
    for cand in primary_candidates:
        m = single_pattern.search(cand)
        if m is not None:
            return _make_snippet(cand, m.start(), m.end(), context_chars)
    return None


def _match_doc_section(
    section_title: str,
    section_body: str,
    *,
    multi_terms: list[re.Pattern[str]] | None,
    single_pattern: re.Pattern[str] | None,
    context_chars: int,
) -> str | None:
    """Match a single HANDOFF_DOC heading section (section + '\\n' + section_body)."""
    combined = f"{section_title}\n{section_body}".strip() if section_title else section_body.strip()
    if not combined:
        return None

    if multi_terms is not None:
        first_match: re.Match[str] | None = None
        for idx, tp in enumerate(multi_terms):
            m = tp.search(combined)
            if m is None:
                return None
            if idx == 0:
                first_match = m
        assert first_match is not None
        return _make_snippet(combined, first_match.start(), first_match.end(), context_chars)

    assert single_pattern is not None
    m_single = single_pattern.search(combined)
    if m_single is None:
        return None
    return _make_snippet(combined, m_single.start(), m_single.end(), context_chars)


def _trim_tool_calls_to_budget(tool_calls: Any, budget: int) -> Any:
    """Safely truncate oversized tool_calls arguments so serialized JSON fits within budget."""
    serialized = json.dumps(tool_calls, ensure_ascii=False)
    if len(serialized) <= budget:
        return tool_calls
    if not isinstance(tool_calls, list):
        suffix = "...[truncated]"
        cut = max(0, budget - len(suffix))
        return serialized[:cut] + suffix

    per_call_val_cap = max(24, (budget // max(1, len(tool_calls))) // 2)
    trimmed: list[Any] = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            item: dict[str, Any] = {}
            if "name" in tc:
                item["name"] = tc["name"]
            args_val = tc.get("args")
            if isinstance(args_val, dict):
                t_args: dict[str, Any] = {}
                for k, v in args_val.items():
                    s_val = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                    if len(s_val) > per_call_val_cap:
                        t_args[k] = s_val[:per_call_val_cap] + "...[truncated]"
                    else:
                        t_args[k] = v
                item["args"] = t_args
            elif args_val is not None:
                s_val = str(args_val)
                item["args"] = (
                    s_val[:per_call_val_cap] + "...[truncated]"
                    if len(s_val) > per_call_val_cap
                    else args_val
                )
            trimmed.append(item)
        else:
            s_tc = str(tc)
            trimmed.append(s_tc[:per_call_val_cap] + "...[truncated]" if len(s_tc) > per_call_val_cap else tc)

    if len(json.dumps(trimmed, ensure_ascii=False)) <= budget:
        return trimmed

    # Tight budget fallback: keep only tool names with truncation marker
    minimal = [
        {"name": tc.get("name") if isinstance(tc, dict) else str(tc)[:32], "args_truncated": True}
        for tc in tool_calls
    ]
    if len(json.dumps(minimal, ensure_ascii=False)) <= budget:
        return minimal
    return [{"tool_calls_count": len(tool_calls), "args_truncated": True}]


def _measure_step_chars(step_rec: dict[str, Any]) -> int:
    total = len(str(step_rec.get("content") or ""))
    if step_rec.get("error"):
        total += len(str(step_rec["error"]))
    for k in _THINKING_KEYS:
        if k in step_rec and step_rec.get(k) is not None:
            total += len(str(step_rec[k]))
    if "tool_calls" in step_rec and step_rec["tool_calls"] is not None:
        total += len(json.dumps(step_rec["tool_calls"], ensure_ascii=False))
    return total


def cmd_search(args: argparse.Namespace) -> int:
    if not args.doc and not args.cid:
        print(
            json.dumps({"error": "Provide at least one of --doc or --cid"}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    if args.exact and args.regex:
        print(
            json.dumps(
                {
                    "error": "conflicting_query_flags",
                    "detail": "--exact and --regex cannot be used together",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    if args.query == "":
        print(
            json.dumps(
                {"error": "empty_query", "detail": "--query must not be empty"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    if not args.regex and not args.exact and not args.query.split():
        print(
            json.dumps(
                {"error": "empty_query", "detail": "--query must contain non-whitespace terms"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    scope = args.scope
    if scope not in _VALID_SCOPES:
        print(
            json.dumps({"error": "invalid_scope", "scope": scope}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    raw_offset = args.offset
    if isinstance(raw_offset, bool):
        print(
            json.dumps({"error": "invalid_offset", "offset": raw_offset}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    try:
        offset = int(str(raw_offset).strip())
    except (TypeError, ValueError):
        print(
            json.dumps({"error": "invalid_offset", "offset": raw_offset}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    if offset < 0:
        print(
            json.dumps({"error": "invalid_offset", "offset": offset}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2

    gen_intervals: list[tuple[int, int]] | None = None
    if args.gen is not None:
        gen_intervals = _parse_gen_filter(args.gen)
        if gen_intervals is None:
            print(
                json.dumps({"error": "invalid_gen_filter", "gen": args.gen}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2

    if args.worker is not None and not args.worker.strip():
        print(
            json.dumps(
                {"error": "invalid_worker_filter", "detail": "--worker must not be empty"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    worker_filter: str | None = args.worker.strip() if args.worker is not None else None
    include_children = bool(args.include_children) or (worker_filter is not None)
    include_reverted = bool(args.include_reverted)
    order = "oldest-first" if args.oldest_first else "recent-first"

    flags = 0 if args.case_sensitive else re.IGNORECASE
    single_pattern: re.Pattern[str] | None = None
    multi_terms: list[re.Pattern[str]] | None = None

    if args.regex:
        try:
            single_pattern = re.compile(args.query, flags)
        except re.error as exc:
            print(
                json.dumps({"error": f"Invalid regex: {exc}", "query": args.query}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 2
    elif args.exact:
        single_pattern = re.compile(re.escape(args.query), flags)
    else:
        terms = args.query.split()
        if len(terms) >= 2:
            multi_terms = [re.compile(re.escape(t), flags) for t in terms]
        else:
            single_pattern = re.compile(re.escape(terms[0]), flags)

    brain_root = pathlib.Path(args.brain_root).expanduser() if args.brain_root else get_brain_root()
    db_path = pathlib.Path(args.db).expanduser() if args.db else get_default_db_path()
    raw_doc_path = pathlib.Path(args.doc).expanduser() if args.doc else None
    doc_path = (
        None
        if (raw_doc_path is not None and _is_chunks_path(raw_doc_path))
        else raw_doc_path
    )
    handoffs_dir = _resolve_handoffs_dir(args.handoffs_dir)

    if args.types is None:
        allowed_transcript_types: set[str] | None = set(_DEFAULT_TRANSCRIPT_TYPES)
        search_docs = scope in ("all", "docs")
    else:
        explicit_types = {t.strip().upper() for t in args.types.split(",") if t.strip()}
        allowed_transcript_types = explicit_types if explicit_types else None
        search_docs = (scope == "docs") or (scope == "all" and "HANDOFF_DOC" in explicit_types)

    search_transcripts = scope in ("all", "transcripts")
    if worker_filter is not None:
        # --worker emits ONLY hits from matching child workers (never main-session or HANDOFF_DOC hits)
        search_docs = False

    max_hits = max(1, int(args.max_hits))
    context_chars = max(40, int(args.context_chars))

    # Build full ancestor chain first so generation numbers remain accurate
    chain = _build_ancestor_chain(
        doc_path=doc_path,
        cid=args.cid,
        db_path=db_path,
        brain_root=brain_root,
    )
    target_chain = [anc for anc in chain if _gen_matches(int(anc["generation"]), gen_intervals)]

    doc_meta_gen = 0
    doc_meta_from: str | None = None
    doc_meta_root: str | None = None
    safe_doc_raw = _safe_read_doc_file(doc_path)
    if doc_path is not None and safe_doc_raw is not None:
        meta, _ = parse_yaml_frontmatter(safe_doc_raw)
        if isinstance(meta, dict):
            doc_meta_gen = _safe_int(meta.get("generation"), 0)
            raw_from = str(meta.get("from_cid") or "").strip()
            if raw_from:
                doc_meta_from = raw_from
            raw_root = str(meta.get("root_lineage_id") or meta.get("lineage_id") or "").strip()
            if raw_root:
                doc_meta_root = raw_root
    doc_unanchored = bool(
        doc_path is not None
        and safe_doc_raw is not None
        and doc_meta_gen <= 0
        and not doc_meta_from
        and len(chain) == 1
    )

    chain_root_id = (
        next((str(r["root_lineage_id"]) for r in chain if r.get("root_lineage_id")), None)
        or doc_meta_root
        or (str(chain[0]["cid"]) if chain else None)
    )
    main_chain_cids = {str(r["cid"]) for r in chain if r.get("cid")}
    seen_resolved_docs: set[str] = set()
    seen_child_cids: set[str] = set()

    # Keep ancestors_scanned strictly in ascending generation order ([Gen 1 .. Gen N])
    ancestors_scanned: list[dict[str, Any]] = []
    docs_scanned: list[dict[str, Any]] = []
    children_scanned: list[dict[str, Any]] = []
    per_anc_buckets: list[tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]] = []

    for anc in target_chain:
        a_cid = str(anc["cid"])
        a_gen = int(anc["generation"])
        t_path = _resolve_transcript_file(a_cid, brain_root, anc.get("transcript_full"))
        ancestors_scanned.append({
            "generation": a_gen,
            "cid": a_cid,
            "transcript": str(t_path) if t_path else None,
        })

        gen_main_hits: list[dict[str, Any]] = []
        gen_child_hits: list[dict[str, Any]] = []
        gen_doc_hits: list[dict[str, Any]] = []

        # 1. Handoff markdown search
        if search_docs:
            anc_docs = _discover_ancestor_docs(
                anc,
                handoffs_dir=handoffs_dir,
                chain_root_id=chain_root_id,
                doc_path=doc_path,
                doc_meta_gen=doc_meta_gen,
                doc_meta_from=doc_meta_from,
                doc_unanchored=doc_unanchored,
                seen_resolved_docs=seen_resolved_docs,
            )
            for md_path in anc_docs:
                docs_scanned.append({
                    "generation": a_gen,
                    "cid": a_cid,
                    "doc_path": str(md_path),
                })
                try:
                    raw_md = md_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                _, md_body = parse_yaml_frontmatter(raw_md)
                for sec_title, sec_body in _split_markdown_sections(md_body):
                    snippet = _match_doc_section(
                        sec_title,
                        sec_body,
                        multi_terms=multi_terms,
                        single_pattern=single_pattern,
                        context_chars=context_chars,
                    )
                    if snippet is not None:
                        gen_doc_hits.append({
                            "generation": a_gen,
                            "cid": a_cid,
                            "step_index": None,
                            "created_at": None,
                            "type": "HANDOFF_DOC",
                            "tool_name": None,
                            "doc_path": str(md_path),
                            "section": sec_title,
                            "snippet": snippet,
                        })

        # 2. Main transcript & child session search
        if search_transcripts:
            main_entries: list[tuple[int, dict[str, Any], str | None]] = []
            if t_path is not None:
                main_entries = _load_transcript_timeline(
                    t_path,
                    include_reverted=include_reverted,
                )

            if worker_filter is None:
                for _, obj, tool_name in main_entries:
                    entry_type = str(obj.get("type") or "")
                    if (
                        allowed_transcript_types is not None
                        and entry_type.upper() not in allowed_transcript_types
                    ):
                        continue
                    snippet = _match_transcript_step(
                        obj,
                        entry_type,
                        tool_name,
                        multi_terms=multi_terms,
                        single_pattern=single_pattern,
                        context_chars=context_chars,
                    )
                    if snippet is not None:
                        gen_main_hits.append({
                            "generation": a_gen,
                            "cid": a_cid,
                            "step_index": obj.get("step_index"),
                            "created_at": obj.get("created_at"),
                            "type": entry_type,
                            "tool_name": tool_name,
                            "snippet": snippet,
                        })

            if include_children:
                child_specs = _discover_child_sessions(
                    a_cid,
                    main_entries,
                    brain_root=brain_root,
                    excluded_cids=main_chain_cids,
                    seen_child_cids=seen_child_cids,
                )
                wf_low = worker_filter.lower() if worker_filter is not None else None
                for c_spec in child_specs:
                    child_cid = str(c_spec["cid"])
                    worker_name = str(c_spec["worker_name"])
                    if wf_low is not None:
                        if not (wf_low in worker_name.lower() or wf_low == child_cid.lower()):
                            continue
                    c_t_path: pathlib.Path | None = c_spec["transcript_path"]
                    children_scanned.append({
                        "generation": a_gen,
                        "parent_cid": a_cid,
                        "cid": child_cid,
                        "worker_name": worker_name,
                        "transcript": str(c_t_path) if c_t_path else None,
                    })
                    if c_t_path is None:
                        continue
                    child_entries = _load_transcript_timeline(
                        c_t_path,
                        include_reverted=include_reverted,
                    )
                    for _, c_obj, c_tool_name in child_entries:
                        c_type = str(c_obj.get("type") or "")
                        if (
                            allowed_transcript_types is not None
                            and c_type.upper() not in allowed_transcript_types
                        ):
                            continue
                        c_snippet = _match_transcript_step(
                            c_obj,
                            c_type,
                            c_tool_name,
                            multi_terms=multi_terms,
                            single_pattern=single_pattern,
                            context_chars=context_chars,
                        )
                        if c_snippet is not None:
                            gen_child_hits.append({
                                "generation": a_gen,
                                "cid": child_cid,
                                "parent_cid": a_cid,
                                "is_child": True,
                                "worker_name": worker_name,
                                "step_index": c_obj.get("step_index"),
                                "created_at": c_obj.get("created_at"),
                                "type": c_type,
                                "tool_name": c_tool_name,
                                "snippet": c_snippet,
                            })

        per_anc_buckets.append((gen_main_hits, gen_child_hits, gen_doc_hits))

    all_hits: list[dict[str, Any]] = []
    if order == "oldest-first":
        for gen_main_hits, gen_child_hits, gen_doc_hits in per_anc_buckets:
            all_hits.extend(gen_main_hits)
            all_hits.extend(gen_child_hits)
            all_hits.extend(gen_doc_hits)
    else:
        for gen_main_hits, gen_child_hits, gen_doc_hits in reversed(per_anc_buckets):
            all_hits.extend(reversed(gen_doc_hits))
            all_hits.extend(reversed(gen_main_hits))
            all_hits.extend(reversed(gen_child_hits))

    total_hits = len(all_hits)
    hits = all_hits[offset : offset + max_hits]
    truncated = (offset + len(hits)) < total_hits

    print(
        json.dumps(
            {
                "query": args.query,
                "order": order,
                "offset": offset,
                "scope": scope,
                "ancestors_scanned": ancestors_scanned,
                "docs_scanned": docs_scanned,
                "children_scanned": children_scanned,
                "total_hits": total_hits,
                "truncated": truncated,
                "hits": hits,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    start_step = int(args.start)
    end_step = int(args.end)
    if start_step > end_step:
        print(
            json.dumps(
                {"error": "invalid_step_range", "start": start_step, "end": end_step},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    brain_root = pathlib.Path(args.brain_root).expanduser() if args.brain_root else get_brain_root()
    t_path = _resolve_transcript_file(args.cid, brain_root)
    if t_path is None:
        print(
            json.dumps({"error": "transcript_not_found", "cid": args.cid}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1

    max_chars = max(1, int(args.max_chars))
    include_thinking = bool(args.include_thinking)
    include_reverted = bool(args.include_reverted)

    timeline = _load_transcript_timeline(t_path, include_reverted=include_reverted)
    selected_entries: list[tuple[int, dict[str, Any], str | None]] = []

    if include_reverted:
        for step_idx, obj, tool_name in timeline:
            if start_step <= step_idx <= end_step:
                selected_entries.append((step_idx, obj, tool_name))
    else:
        matched_by_step: dict[int, tuple[dict[str, Any], str | None]] = {}
        for step_idx, obj, tool_name in timeline:
            if start_step <= step_idx <= end_step:
                matched_by_step[step_idx] = (obj, tool_name)
        for step_idx in sorted(matched_by_step.keys()):
            obj, tool_name = matched_by_step[step_idx]
            selected_entries.append((step_idx, obj, tool_name))

    steps_out: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False

    for step_idx, obj, tool_name in selected_entries:
        content = str(obj.get("content") or "")
        step_rec: dict[str, Any] = {
            "step_index": step_idx,
            "created_at": obj.get("created_at"),
            "type": obj.get("type"),
            "status": obj.get("status"),
            "tool_name": tool_name,
            "content": content,
        }
        if obj.get("model"):
            step_rec["model"] = obj.get("model")
        if obj.get("error"):
            step_rec["error"] = obj.get("error")
        if obj.get("tool_calls"):
            step_rec["tool_calls"] = obj.get("tool_calls")
        if include_thinking:
            for k in _THINKING_KEYS:
                if k in obj and obj.get(k) is not None:
                    step_rec[k] = obj.get(k)

        step_chars = _measure_step_chars(step_rec)
        if total_chars + step_chars > max_chars:
            truncated = True
            if not steps_out:
                # Single step alone exceeds max_chars: safely trim content, thinking, and tool_calls
                suffix = "...[truncated]"
                remaining = max_chars
                err_str = str(step_rec.get("error") or "")
                if err_str and len(err_str) > max(32, remaining // 4):
                    cap = max(0, max(32, remaining // 4) - len(suffix))
                    step_rec["error"] = err_str[:cap] + suffix
                remaining = max(0, remaining - len(str(step_rec.get("error") or "")))

                has_tc = "tool_calls" in step_rec and step_rec["tool_calls"] is not None
                has_th = include_thinking and any(k in step_rec for k in _THINKING_KEYS)
                # Split remaining budget cleanly across content, tool_calls, and thinking
                if has_tc:
                    content_cap = min(len(content), max(40, remaining // 2))
                else:
                    content_cap = min(len(content), max(40, remaining))
                if len(content) > content_cap:
                    step_rec["content"] = content[: max(0, content_cap - len(suffix))] + suffix
                remaining = max(0, remaining - len(step_rec["content"]))

                if has_tc:
                    tc_budget = max(40, remaining // 2 if has_th else remaining)
                    step_rec["tool_calls"] = _trim_tool_calls_to_budget(
                        step_rec["tool_calls"],
                        tc_budget,
                    )
                    remaining = max(
                        0,
                        remaining - len(json.dumps(step_rec["tool_calls"], ensure_ascii=False)),
                    )

                if has_th:
                    for k in list(_THINKING_KEYS):
                        if k in step_rec:
                            s_th = str(step_rec[k])
                            if len(s_th) > remaining:
                                step_rec[k] = s_th[: max(0, remaining - len(suffix))] + suffix
                            remaining = max(0, remaining - len(str(step_rec[k])))

                steps_out.append(step_rec)
                total_chars = _measure_step_chars(step_rec)
            break

        steps_out.append(step_rec)
        total_chars += step_chars

    print(
        json.dumps(
            {
                "cid": args.cid,
                "transcript": str(t_path),
                "start": start_step,
                "end": end_step,
                "max_chars": max_chars,
                "total_chars": total_chars,
                "truncated": truncated,
                "steps": steps_out,
            },
            ensure_ascii=False,
        )
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Search multi-generation lineage transcripts/handoff docs and read step ranges (C-Lite V2.3)."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser(
        "search",
        help="Stream-search ancestor handoff docs and transcript_full.jsonl files",
    )
    p_search.add_argument("--doc", help="Handoff markdown path with YAML ancestors frontmatter")
    p_search.add_argument("--cid", help="Conversation ID (queries lineage.sqlite ancestors)")
    p_search.add_argument("--query", required=True, help="Search terms, substring, or regex pattern")
    p_search.add_argument("--regex", action="store_true", help="Treat --query as regular expression")
    p_search.add_argument(
        "--exact",
        action="store_true",
        help="Match --query as a contiguous literal substring",
    )
    p_search.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    p_search.add_argument(
        "--oldest-first",
        action="store_true",
        help="Return hits in chronological oldest-first order (default: recent-first)",
    )
    p_search.add_argument(
        "--gen",
        default=None,
        help="Filter target generations (e.g. '3', '18-23', '1,3,5-7')",
    )
    p_search.add_argument(
        "--offset",
        default=0,
        help="Zero-based hit pagination offset (default: 0)",
    )
    p_search.add_argument(
        "--scope",
        default="all",
        help="Search scope: all, docs, or transcripts (default: all)",
    )
    p_search.add_argument(
        "--handoffs-dir",
        default=None,
        help="Optional root directory for <root_lineage_id>/gen<N>.md handoff docs",
    )
    p_search.add_argument(
        "--types",
        default=None,
        help="Comma-separated step types to search (default: USER_INPUT,PLANNER_RESPONSE,GENERIC)",
    )
    p_search.add_argument(
        "--include-reverted",
        action="store_true",
        help="Include UI Revert abandoned branches and dangling higher-step tails",
    )
    p_search.add_argument(
        "--include-children",
        action="store_true",
        help="Include Swarm worker and invoke_subagent child transcripts",
    )
    p_search.add_argument(
        "--worker",
        default=None,
        help="Filter to matching child worker name or child CID (auto-enables --include-children)",
    )
    p_search.add_argument(
        "--max-hits",
        type=int,
        default=20,
        help="Maximum hits to return (default: 20)",
    )
    p_search.add_argument(
        "--context-chars",
        type=int,
        default=240,
        help="Snippet window size (default: 240)",
    )
    p_search.add_argument("--db", help="Optional path to lineage.sqlite")
    p_search.add_argument("--brain-root", help="Optional Antigravity brain root directory")
    p_search.set_defaults(func=cmd_search)

    p_read = sub.add_parser(
        "read",
        help="Read exact [start, end] step_index range from transcript_full.jsonl",
    )
    p_read.add_argument("--cid", required=True, help="Target conversation ID")
    p_read.add_argument("--start", type=int, required=True, help="Start step_index (inclusive)")
    p_read.add_argument("--end", type=int, required=True, help="End step_index (inclusive)")
    p_read.add_argument(
        "--max-chars",
        type=int,
        default=12000,
        help="Character budget cap (default: 12000)",
    )
    p_read.add_argument(
        "--include-thinking",
        action="store_true",
        help="Keep internal thinking fields",
    )
    p_read.add_argument(
        "--include-reverted",
        action="store_true",
        help="Include UI Revert abandoned steps and dangling tails in stream order",
    )
    p_read.add_argument("--brain-root", help="Optional Antigravity brain root directory")
    p_read.set_defaults(func=cmd_read)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
