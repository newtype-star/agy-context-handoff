#!/usr/bin/env python3
"""On-demand multi-generation lineage transcript search & step-range reader (C-Lite Phase 2).

Streams merged transcript_full.jsonl (falling back to transcript.jsonl; never touches chunks/*.jsonl).
Pure Python 3 standard library.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any, Iterator

_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _common import get_brain_root, parse_yaml_frontmatter
from lineage_db import get_default_db_path, get_lineage_ancestors

_THINKING_KEYS = frozenset({"thinking", "thoughts", "reasoning"})
_TOOL_BATCH_RESET_TYPES = frozenset({"USER_INPUT", "ERROR_MESSAGE"})


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_chunks_path(p: pathlib.Path) -> bool:
    return any(part.lower() == "chunks" for part in p.parts)


def _resolve_transcript_file(
    cid: str,
    brain_root: pathlib.Path,
    explicit_full_path: str | None = None,
) -> pathlib.Path | None:
    """Resolve merged transcript_full.jsonl (fallback transcript.jsonl); strictly never reads chunks/."""
    if explicit_full_path:
        ep = pathlib.Path(explicit_full_path)
        if ep.is_file() and not _is_chunks_path(ep):
            return ep
    logs_dir = brain_root / cid / ".system_generated" / "logs"
    full_p = logs_dir / "transcript_full.jsonl"
    if full_p.is_file():
        return full_p
    compact_p = logs_dir / "transcript.jsonl"
    if compact_p.is_file():
        return compact_p
    return None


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


def _iter_entries_with_tool_names(
    transcript_path: pathlib.Path,
) -> Iterator[tuple[dict[str, Any], str | None]]:
    """Stream JSONL entries and align GENERIC steps 1:1 with preceding PLANNER_RESPONSE.tool_calls.

    Interleaved SYSTEM_MESSAGE notifications do NOT reset pending_tools so parallel tool batches
    preserve accurate tool_name alignment.
    """
    pending_tools: list[str] = []
    generic_offset = 0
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
    ) -> None:
        c = str(item_cid or "").strip()
        if not c:
            return
        if c not in by_cid:
            ordered_cids.append(c)
            by_cid[c] = {
                "generation": generation if (generation is not None and generation > 0) else 0,
                "cid": c,
                "transcript_full": transcript_full,
                "doc": doc,
            }
        else:
            rec = by_cid[c]
            if generation and (not rec["generation"] or generation < rec["generation"]):
                rec["generation"] = generation
            if transcript_full and not rec.get("transcript_full"):
                rec["transcript_full"] = transcript_full
            if doc and not rec.get("doc"):
                rec["doc"] = doc

    doc_from_cid: str | None = None
    if doc_path is not None and doc_path.is_file():
        meta, _ = parse_yaml_frontmatter(doc_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(meta, dict):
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
                    _merge(a_cid, a_gen, str(a_tf) if a_tf else None, str(a_doc) if a_doc else None)
            raw_from = str(meta.get("from_cid") or "").strip()
            if raw_from:
                doc_from_cid = raw_from
                doc_gen = _safe_int(meta.get("generation"), 0)
                _merge(raw_from, doc_gen, None, str(doc_path))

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
            _merge(a_cid, a_gen, str(a_tf) if a_tf else None, str(a_doc) if a_doc else None)

    if cid and cid not in by_cid:
        max_gen = max((r["generation"] for r in by_cid.values()), default=0)
        _merge(cid, max_gen + 1 if max_gen > 0 else 1)

    chain = [by_cid[c] for c in ordered_cids]
    for idx, rec in enumerate(chain, start=1):
        if rec["generation"] <= 0:
            rec["generation"] = idx
    chain.sort(key=lambda r: (r["generation"], ordered_cids.index(r["cid"])))
    return chain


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
        print(json.dumps({"error": "Provide at least one of --doc or --cid"}, ensure_ascii=False), file=sys.stderr)
        return 2
    if args.query == "":
        print(json.dumps({"error": "empty_query", "detail": "--query must not be empty"}, ensure_ascii=False), file=sys.stderr)
        return 2

    flags = 0 if args.case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(args.query if args.regex else re.escape(args.query), flags)
    except re.error as exc:
        print(json.dumps({"error": f"Invalid regex: {exc}", "query": args.query}, ensure_ascii=False), file=sys.stderr)
        return 2

    brain_root = pathlib.Path(args.brain_root) if args.brain_root else get_brain_root()
    db_path = pathlib.Path(args.db) if args.db else get_default_db_path()
    doc_path = pathlib.Path(args.doc) if args.doc else None
    allowed_types = {t.strip().upper() for t in (args.types or "").split(",") if t.strip()}
    max_hits = max(1, int(args.max_hits))
    context_chars = max(40, int(args.context_chars))

    chain = _build_ancestor_chain(doc_path=doc_path, cid=args.cid, db_path=db_path, brain_root=brain_root)
    ancestors_scanned: list[dict[str, Any]] = []
    hits: list[dict[str, Any]] = []
    total_hits = 0
    truncated = False

    for anc in chain:
        a_cid = anc["cid"]
        a_gen = anc["generation"]
        t_path = _resolve_transcript_file(a_cid, brain_root, anc.get("transcript_full"))
        ancestors_scanned.append({
            "generation": a_gen,
            "cid": a_cid,
            "transcript": str(t_path) if t_path else None,
        })
        if t_path is None:
            continue

        for obj, tool_name in _iter_entries_with_tool_names(t_path):
            entry_type = str(obj.get("type") or "")
            if allowed_types and entry_type.upper() not in allowed_types:
                continue

            text_candidates = [str(obj.get("content") or "")]
            if obj.get("error"):
                text_candidates.append(str(obj.get("error")))
            if entry_type == "PLANNER_RESPONSE" and obj.get("tool_calls"):
                text_candidates.append(json.dumps(obj.get("tool_calls"), ensure_ascii=False))

            matched_text: str | None = None
            match_obj: re.Match[str] | None = None
            for cand in text_candidates:
                if not cand:
                    continue
                m = pattern.search(cand)
                if m is not None:
                    matched_text = cand
                    match_obj = m
                    break

            if match_obj is None or matched_text is None:
                continue

            total_hits += 1
            if len(hits) < max_hits:
                hits.append({
                    "generation": a_gen,
                    "cid": a_cid,
                    "step_index": obj.get("step_index"),
                    "created_at": obj.get("created_at"),
                    "type": entry_type,
                    "tool_name": tool_name,
                    "snippet": _make_snippet(matched_text, match_obj.start(), match_obj.end(), context_chars),
                })
            else:
                truncated = True

    print(json.dumps({
        "query": args.query,
        "ancestors_scanned": ancestors_scanned,
        "total_hits": total_hits,
        "truncated": truncated,
        "hits": hits,
    }, ensure_ascii=False))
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

    brain_root = pathlib.Path(args.brain_root) if args.brain_root else get_brain_root()
    t_path = _resolve_transcript_file(args.cid, brain_root)
    if t_path is None:
        print(json.dumps({"error": "transcript_not_found", "cid": args.cid}, ensure_ascii=False), file=sys.stderr)
        return 1

    max_chars = max(1, int(args.max_chars))
    include_thinking = bool(args.include_thinking)

    # P1-5: scan full stream (do not break on step_idx > end_step) so Revert rewrites are captured accurately
    matched_by_step: dict[int, tuple[dict[str, Any], str | None]] = {}
    for obj, tool_name in _iter_entries_with_tool_names(t_path):
        step_idx = _safe_int(obj.get("step_index"), default=-1)
        if step_idx < start_step or step_idx > end_step:
            continue
        matched_by_step[step_idx] = (obj, tool_name)

    steps_out: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False

    for step_idx in sorted(matched_by_step.keys()):
        obj, tool_name = matched_by_step[step_idx]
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
                    step_rec["tool_calls"] = _trim_tool_calls_to_budget(step_rec["tool_calls"], tc_budget)
                    remaining = max(0, remaining - len(json.dumps(step_rec["tool_calls"], ensure_ascii=False)))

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

    print(json.dumps({
        "cid": args.cid,
        "transcript": str(t_path),
        "start": start_step,
        "end": end_step,
        "max_chars": max_chars,
        "total_chars": total_chars,
        "truncated": truncated,
        "steps": steps_out,
    }, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Search multi-generation lineage transcripts and read exact step ranges (C-Lite)."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="Stream-search ancestor transcript_full.jsonl files")
    p_search.add_argument("--doc", help="Handoff markdown path with YAML ancestors frontmatter")
    p_search.add_argument("--cid", help="Conversation ID (queries lineage.sqlite ancestors)")
    p_search.add_argument("--query", required=True, help="Search substring or regex pattern")
    p_search.add_argument("--regex", action="store_true", help="Treat --query as regular expression")
    p_search.add_argument("--case-sensitive", action="store_true", help="Case-sensitive match")
    p_search.add_argument(
        "--types",
        default="USER_INPUT,PLANNER_RESPONSE,GENERIC",
        help="Comma-separated step types to search (default: USER_INPUT,PLANNER_RESPONSE,GENERIC)",
    )
    p_search.add_argument("--max-hits", type=int, default=20, help="Maximum hits to return (default: 20)")
    p_search.add_argument("--context-chars", type=int, default=240, help="Snippet window size (default: 240)")
    p_search.add_argument("--db", help="Optional path to lineage.sqlite")
    p_search.add_argument("--brain-root", help="Optional Antigravity brain root directory")
    p_search.set_defaults(func=cmd_search)

    p_read = sub.add_parser("read", help="Read exact [start, end] step_index range from transcript_full.jsonl")
    p_read.add_argument("--cid", required=True, help="Target conversation ID")
    p_read.add_argument("--start", type=int, required=True, help="Start step_index (inclusive)")
    p_read.add_argument("--end", type=int, required=True, help="End step_index (inclusive)")
    p_read.add_argument("--max-chars", type=int, default=12000, help="Character budget cap (default: 12000)")
    p_read.add_argument("--include-thinking", action="store_true", help="Keep internal thinking fields")
    p_read.add_argument("--brain-root", help="Optional Antigravity brain root directory")
    p_read.set_defaults(func=cmd_read)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
