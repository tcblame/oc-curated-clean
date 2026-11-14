#!/usr/bin/env python3
from __future__ import annotations

import argparse
import collections
import json
import re
import shlex
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from kb_codex_tool_calls import custom_exec_commands, custom_exec_is_parseable
from kb_lib import kb_base_dir


KB_CALL_PATTERNS = {
    "kb_rag_context": "kb_rag_context.py",
    "kb_search": "kb_search.py",
    "kb_closeout": "kb_closeout.py",
    "kb_add": "kb_add.py",
    "kb_update": "kb_update.py",
}

FORBID_KB_RE = re.compile(
    r"禁止执行\s*(KB|kb)|不要执行\s*(KB|kb)|禁止运行\s*kb_|不要运行\s*kb_|"
    r"do not run personal-kb|do not run kb_|不要调用\s*personal-kb",
    re.I,
)
EXPLICIT_KB_RE = re.compile(r"personal-kb|\bKB\b|kb_|\bRAG\b|记忆系统|知识库|历史记录", re.I)
MEMORY_NEEDED_RE = re.compile(
    r"跨会话|历史记录|已有记录|记录过|确认过|以前|曾经|之前|历史|上次|"
    r"沿用.*(上次|之前|历史|已确认)|继续.*(上次|之前|历史|已确认|旧决定)",
    re.I,
)
RUNTIME_AUDIT_RE = re.compile(
    r"(?:personal-kb|\bKB\b|知识库).{0,24}(?:运行|runtime|会话|session|效果|质量|审计|telemetry)|"
    r"(?:运行|runtime|会话|session|效果|质量|审计|telemetry).{0,24}(?:personal-kb|\bKB\b|知识库)",
    re.I,
)
EXIT_RE = re.compile(r"(?:Process exited with code\s+|Exit code:\s*)(-?\d+)")
RAG_TEXT_RETRIEVAL_ID_RE = re.compile(r'retrieval_id="([A-Za-z0-9._:-]+)"')
RAG_TEXT_HITS_RE = re.compile(r"\bhits=(\d+)\b")
RETRIEVAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PYTHON_EXECUTABLE_RE = re.compile(r"(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?", re.I)
UUID_RE = re.compile(
    r"(?i)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
PARSER_VERSION = "codex-shell-v11"


def _json_loads(value: str) -> dict[str, Any]:
    try:
        obj = json.loads(value or "{}")
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def _output_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(part for item in value if (part := _output_text(item)))
    if isinstance(value, dict):
        for key in ("text", "output", "content"):
            if key in value:
                return _output_text(value.get(key))
    return ""


def _execution_success(output: str) -> bool | None:
    match = EXIT_RE.search(output or "")
    if match:
        try:
            return int(match.group(1)) == 0
        except ValueError:
            return None
    if re.search(r"\bScript completed\b", output or "", re.I):
        return True
    if re.search(r"\b(?:Script failed|command failed)\b", output or "", re.I):
        return False
    return None


def _json_dicts_from_output(output: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    rows: list[dict[str, Any]] = []
    cursor = 0
    text = output or ""
    while cursor < len(text):
        starts = [index for token in ("{", "[") if (index := text.find(token, cursor)) >= 0]
        if not starts:
            break
        start = min(starts)
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        if isinstance(value, dict):
            rows.append(value)
        elif isinstance(value, list):
            rows.extend(item for item in value if isinstance(item, dict))
        cursor = max(end, start + 1)
    return rows


def _retrieval_id_from_output(output: str) -> str:
    header_lines = [
        line.strip()
        for line in (output or "").splitlines()
        if line.strip().startswith("KB_RAG_CONTEXT ")
    ]
    matches = [
        match for line in header_lines for match in RAG_TEXT_RETRIEVAL_ID_RE.findall(line)
    ]
    if matches and RETRIEVAL_ID_RE.fullmatch(matches[-1]):
        return matches[-1]
    for payload in _json_dicts_from_output(output):
        if payload.get("mode") != "read_only_rag_context":
            continue
        retrieval_id = str(payload.get("retrieval_id") or "").strip()
        if RETRIEVAL_ID_RE.fullmatch(retrieval_id):
            return retrieval_id
    return ""


def _hit_count_from_output(output: str) -> int | None:
    """Read a canonical RAG hit count without trusting query text.

    A PTY wrapper may prepend ``Script completed`` even when argparse rejected
    the command.  Only the canonical text header or a JSON RAG payload proves
    that a retrieval actually produced a result.  This mirrors the durable
    effectiveness parser so runtime audits do not invent retrievals from an
    empty wrapper response.
    """
    header_lines = [
        line.strip()
        for line in (output or "").splitlines()
        if line.strip().startswith("KB_RAG_CONTEXT ")
    ]
    matches = [match for line in header_lines for match in RAG_TEXT_HITS_RE.findall(line)]
    if matches:
        return int(matches[-1])
    for payload in _json_dicts_from_output(output):
        if payload.get("mode") != "read_only_rag_context":
            continue
        if "hit_count" in payload:
            try:
                return int(payload.get("hit_count") or 0)
            except (TypeError, ValueError):
                return None
        items = payload.get("items")
        if isinstance(items, list):
            return len(items)
    return None


def _custom_exec_commands(source: str) -> list[str]:
    return custom_exec_commands(source)


def _call_commands(payload: dict[str, Any]) -> tuple[list[str], str]:
    if payload.get("type") == "function_call":
        args = _json_loads(str(payload.get("arguments") or "{}"))
        command = str(args.get("cmd") or args.get("command") or "")
        return ([command] if command else []), "function_call"
    if payload.get("type") == "custom_tool_call" and payload.get("name") == "exec":
        return _custom_exec_commands(str(payload.get("input") or "")), "custom_tool_call_exec"
    return [], ""


def _parse_cli_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _token_basename(token: str) -> str:
    # Session commands can come from Windows even when the audit runs on Linux.
    # Normalize separators before applying the host's Path implementation.
    normalized = str(token or "").strip().strip("\"'").replace("\\", "/")
    return Path(normalized).name


def _direct_script(tokens: list[str], script_name: str) -> bool:
    for index, token in enumerate(tokens):
        if _token_basename(token) != script_name:
            continue
        if index == 0:
            return True
        previous = tokens[index - 1]
        if previous in {"&&", ";", "||", "|"}:
            return True
        cursor = index - 1
        while cursor >= 0 and tokens[cursor].startswith("-") and tokens[cursor] != "-":
            cursor -= 1
        if cursor >= 0 and PYTHON_EXECUTABLE_RE.fullmatch(_token_basename(tokens[cursor])):
            return True
    return False


def _nested_script(command: str, script_name: str) -> bool:
    script = re.escape(script_name)
    patterns = [
        rf"subprocess\.(?:run|check_call|check_output|Popen)\s*\(\s*\[[^\]]{{0,1600}}?[\"']（历史路径 `?:python(?:\d+(?:\.\d+`；仅溯源，当前不可用）?)?|py)[\"'][^\]]{{0,1600}}?{script}",
        rf"os\.system\s*\([^\)]{{0,1600}}?(?:python(?:\d+(?:\.\d+)?)?|py)\s+[^\)]{{0,1600}}?{script}",
    ]
    return any(re.search(pattern, command, re.I | re.S) for pattern in patterns)


def _detected_scripts(command: str) -> list[str]:
    tokens = _parse_cli_tokens(command)
    return [
        key
        for key, script_name in KB_CALL_PATTERNS.items()
        if _direct_script(tokens, script_name) or (script_name in command and _nested_script(command, script_name))
    ]


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        return [value]
    return []


def _as_int(value: Any) -> int:
    if isinstance(value, list):
        total = 0
        for item in value:
            total += _as_int(item)
        return total
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _filename_session_id(path: Path) -> str:
    matches = UUID_RE.findall(path.stem)
    return matches[-1].lower() if matches else ""


def _select_session_meta(path: Path, rows: list[dict[str, Any]]) -> dict[str, Any]:
    metas = [
        payload
        for row in rows
        if row.get("type") == "session_meta"
        and isinstance((payload := row.get("payload")), dict)
    ]
    if not metas:
        return {}

    filename_id = _filename_session_id(path)
    if filename_id:
        for meta in metas:
            if str(meta.get("id") or "").lower() == filename_id:
                return meta

    # Old/non-rollout fixture names have no UUID. The first metadata row is the
    # rollout's own metadata; forked histories may append a parent row later.
    return metas[0]


def _is_subagent_meta(meta: dict[str, Any]) -> bool:
    thread_source = str(meta.get("thread_source") or "").lower()
    source = meta.get("source")
    source_text = json.dumps(source, ensure_ascii=False) if isinstance(source, dict) else str(source or "")
    return (
        thread_source == "subagent"
        or bool(meta.get("parent_thread_id"))
        or (isinstance(source, dict) and "subagent" in source)
        or "subagent" in source_text.lower()
    )


def _subagent_parent_thread_id(meta: dict[str, Any]) -> str:
    direct = str(meta.get("parent_thread_id") or "").strip()
    if direct:
        return direct
    source = meta.get("source")
    if not isinstance(source, dict):
        return ""
    subagent = source.get("subagent")
    if not isinstance(subagent, dict):
        return ""
    spawn = subagent.get("thread_spawn")
    return str(spawn.get("parent_thread_id") or "").strip() if isinstance(spawn, dict) else ""


def _source_bucket(meta: dict[str, Any]) -> str:
    if _is_subagent_meta(meta):
        return "subagent"
    return str(meta.get("thread_source") or "<empty>")


def _turn_id(payload: dict[str, Any], fallback: str = "") -> str:
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    if isinstance(metadata, dict) and metadata.get("turn_id"):
        return str(metadata["turn_id"])
    return str(payload.get("turn_id") or fallback)


def _script_index(tokens: list[str], script_name: str) -> int | None:
    for index, token in enumerate(tokens):
        if _token_basename(token) == script_name:
            return index
    return None


def _is_help_invocation(tokens: list[str], script_name: str) -> bool:
    index = _script_index(tokens, script_name)
    return index is not None and any(token in {"-h", "--help"} for token in tokens[index + 1 :])


def _rag_query(tokens: list[str], script_name: str) -> str:
    index = _script_index(tokens, script_name)
    if index is None or index + 1 >= len(tokens):
        return ""
    candidate = tokens[index + 1]
    return candidate if candidate and not candidate.startswith("-") else ""


def _flag_values(tokens: list[str], flag: str) -> list[str]:
    values: list[str] = []
    for index, token in enumerate(tokens):
        if token == flag and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith(flag + "="):
            values.append(token.split("=", 1)[1])
    return [value for value in values if value]


def _closeout_details(tokens: list[str]) -> tuple[list[str], int, list[str]]:
    inline_payloads = _flag_values(tokens, "--json")
    payload = _json_loads(inline_payloads[-1]) if inline_payloads else {}
    queries = [
        *[str(value) for value in _as_list(payload.get("queries")) if str(value)],
        *_flag_values(tokens, "--query"),
    ]
    linked_retrieval_ids = list(dict.fromkeys([
        *[str(value) for value in _as_list(payload.get("linked_retrieval_ids")) if str(value)],
        *_flag_values(tokens, "--linked-retrieval-id"),
    ]))
    rag_call_values = _flag_values(tokens, "--rag-calls")
    rag_calls = (
        _as_int(payload.get("rag_calls"))
        if "rag_calls" in payload
        else _as_int(rag_call_values[-1]) if rag_call_values else 0
    )
    lifecycle_flags = {
        "--query", "--hit-count", "--rag-calls", "--used", "--used-locate",
        "--used-decide", "--used-fix", "--used-write", "--written", "--updated",
        "--reason", "--json", "--json-file", "--closeout-id", "--linked-retrieval-id",
    }
    meaningful = bool(queries) or any(
        token in lifecycle_flags or any(token.startswith(flag + "=") for flag in lifecycle_flags)
        for token in tokens
    )
    if not meaningful:
        return queries, 0, linked_retrieval_ids
    return queries, rag_calls if rag_calls > 0 else max(len(queries), 1), linked_retrieval_ids


def _normalized_query(value: str) -> str:
    return " ".join(str(value or "").split()).casefold()


def _match_rag_closeouts(
    rag_events: list[dict[str, Any]],
    closeout_events: list[dict[str, Any]],
) -> tuple[int, list[dict[str, Any]]]:
    remaining = [max(0, _as_int(event.get("capacity"))) for event in closeout_events]
    linked_ids_by_closeout = [
        set(str(value) for value in _as_list(event.get("linked_retrieval_ids")) if str(value))
        for event in closeout_events
    ]
    matched_link_ids_by_closeout: list[set[str]] = [set() for _ in closeout_events]
    matched_indexes: set[int] = set()

    exact_candidates: list[tuple[int, int, int, int]] = []
    for rag_index, rag in enumerate(rag_events):
        retrieval_id = str(rag.get("retrieval_id") or "").strip()
        if not RETRIEVAL_ID_RE.fullmatch(retrieval_id):
            continue
        rag_turn = str(rag.get("turn_id") or "")
        rag_sequence = _as_int(rag.get("sequence"))
        for closeout_index, closeout in enumerate(closeout_events):
            closeout_sequence = _as_int(closeout.get("sequence"))
            if (
                remaining[closeout_index] <= 0
                or closeout_sequence <= rag_sequence
                or retrieval_id not in linked_ids_by_closeout[closeout_index]
            ):
                continue
            closeout_turn = str(closeout.get("turn_id") or "")
            same_turn_rank = 0 if rag_turn and rag_turn == closeout_turn else 1
            exact_candidates.append(
                (same_turn_rank, closeout_sequence - rag_sequence, rag_index, closeout_index)
            )

    for _same_turn_rank, _distance, rag_index, closeout_index in sorted(exact_candidates):
        if rag_index in matched_indexes or remaining[closeout_index] <= 0:
            continue
        retrieval_id = str(rag_events[rag_index].get("retrieval_id") or "").strip()
        matched_indexes.add(rag_index)
        remaining[closeout_index] -= 1
        matched_link_ids_by_closeout[closeout_index].add(retrieval_id)

    fallback_remaining = [
        max(0, remaining[index] - len(linked_ids - matched_link_ids_by_closeout[index]))
        for index, linked_ids in enumerate(linked_ids_by_closeout)
    ]

    for rag_index, rag in enumerate(rag_events):
        if rag_index in matched_indexes:
            continue
        rag_turn = str(rag.get("turn_id") or "")
        rag_query = _normalized_query(str(rag.get("query") or ""))
        retrieval_id = str(rag.get("retrieval_id") or "").strip()
        best_index: int | None = None
        best_score = 0
        for index, closeout in enumerate(closeout_events):
            if fallback_remaining[index] <= 0:
                continue
            if _as_int(closeout.get("sequence")) <= _as_int(rag.get("sequence")):
                continue
            if (
                retrieval_id
                and linked_ids_by_closeout[index]
                and retrieval_id not in linked_ids_by_closeout[index]
            ):
                continue
            closeout_turn = str(closeout.get("turn_id") or "")
            closeout_queries = {
                _normalized_query(str(query))
                for query in _as_list(closeout.get("queries"))
                if _normalized_query(str(query))
            }
            same_turn = bool(rag_turn and closeout_turn and rag_turn == closeout_turn)
            exact_query = bool(rag_query and rag_query in closeout_queries)
            score = (
                4 if same_turn and exact_query
                else 3 if exact_query
                else 2 if same_turn and (not rag_query or not closeout_queries)
                else 0
            )
            if score > best_score:
                best_index = index
                best_score = score
        if best_index is None:
            continue
        fallback_remaining[best_index] -= 1
        matched_indexes.add(rag_index)

    unmatched = [rag for index, rag in enumerate(rag_events) if index not in matched_indexes]
    return len(matched_indexes), unmatched


def _session_paths(root: Path, dates: list[str]) -> list[Path]:
    """Return candidate files without treating their directory as event time.

    Session files can be written under the UTC day while containing events on
    the next Shanghai day, and a long lived session can receive new events
    long after its filename was created.  The caller applies the timestamp
    window after parsing each file; this walk only finds candidates.
    """
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*.jsonl") if path.is_file())


def _boundary_today(boundary: str = "local") -> date:
    if boundary == "shanghai":
        return datetime.now(ZoneInfo("Asia/Shanghai")).date()
    return date.today()


def _default_dates(days: int, boundary: str = "local") -> list[str]:
    today = _boundary_today(boundary)
    return [f"{today - timedelta(days=i):%Y-%m-%d}" for i in range(max(1, days))]


def _normalize_cwd(value: str | Path | None) -> str:
    if value is None or not str(value).strip():
        return ""
    return str(Path(str(value)).expanduser().resolve(strict=False))


def _cwd_is_within(candidate: str, root: str) -> bool:
    if not root:
        return True
    candidate_path = Path(candidate)
    root_path = Path(root)
    try:
        candidate_path.relative_to(root_path)
    except ValueError:
        return False
    return True


def _event_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _report_timezone(boundary: str) -> Any:
    return ZoneInfo("Asia/Shanghai") if boundary == "shanghai" else datetime.now().astimezone().tzinfo


def _window_bounds(dates: list[str], boundary: str) -> tuple[datetime, datetime]:
    tz = _report_timezone(boundary)
    parsed = [datetime.strptime(raw, "%Y-%m-%d").date() for raw in dates]
    start = datetime.combine(min(parsed), time.min, tzinfo=tz)
    end = datetime.combine(max(parsed) + timedelta(days=1), time.min, tzinfo=tz)
    return start, end


def _session_in_window(session: dict[str, Any], dates: list[str], boundary: str) -> bool:
    start, end = _window_bounds(dates, boundary)
    timestamps = session.get("event_timestamps") or []
    if not timestamps:
        # Older exports have no per-row timestamp.  Keep them observable when
        # they are found in a candidate walk, while reporting the limitation.
        return True
    tz = _report_timezone(boundary)
    wanted = set(dates)
    for raw in timestamps:
        parsed = _event_timestamp(raw)
        if parsed is None:
            continue
        local_date = parsed.astimezone(tz).date().isoformat()
        if start <= parsed.astimezone(tz) < end and local_date in wanted:
            return True
    return False


def _parse_session(path: Path) -> dict[str, Any]:
    user_msgs: list[str] = []
    rows: list[dict[str, Any]] = []
    call_rows: list[dict[str, Any]] = []
    output_by_call_id: dict[str, str] = {}
    counters: collections.Counter[str] = collections.Counter()
    source_format_counts: collections.Counter[str] = collections.Counter()
    unparsed_exec_count = 0
    failed_kb_call_count = 0
    execution_unknown_kb_call_count = 0
    event_timestamps: list[str] = []

    for line in path.read_text(errors="replace").splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
            for candidate in (obj.get("timestamp"), (obj.get("payload") or {}).get("timestamp")):
                if _event_timestamp(candidate) is not None:
                    event_timestamps.append(str(candidate))

    meta = _select_session_meta(path, rows)
    current_turn_id = ""
    for obj in rows:
        payload = obj.get("payload") or {}
        if obj.get("type") == "turn_context" and isinstance(payload, dict):
            current_turn_id = _turn_id(payload, current_turn_id)
        if obj.get("type") == "event_msg" and payload.get("type") == "task_started":
            current_turn_id = _turn_id(payload, current_turn_id)
        if obj.get("type") == "event_msg" and payload.get("type") == "user_message":
            user_msgs.append(str(payload.get("message") or payload.get("text") or ""))
        if obj.get("type") == "response_item" and payload.get("type") in {"function_call_output", "custom_tool_call_output"}:
            call_id = str(payload.get("call_id") or "")
            if call_id:
                output_by_call_id[call_id] = _output_text(payload.get("output"))
        if obj.get("type") == "response_item" and payload.get("type") == "function_call":
            args = _json_loads(str(payload.get("arguments") or "{}"))
            if payload.get("name") in {"exec", "exec_command", "shell_command"} or any(
                key in args for key in ("cmd", "command")
            ):
                call_rows.append({
                    "row": obj,
                    "turn_id": _turn_id(payload, current_turn_id),
                    "sequence": len(call_rows),
                })
                source_format_counts["function_call"] += 1
                if not str(args.get("cmd") or args.get("command") or ""):
                    unparsed_exec_count += 1
        if obj.get("type") == "response_item" and payload.get("type") == "custom_tool_call" and payload.get("name") == "exec":
            call_rows.append({
                "row": obj,
                "turn_id": _turn_id(payload, current_turn_id),
                "sequence": len(call_rows),
            })
            source_format_counts["custom_tool_call_exec"] += 1
            if not custom_exec_is_parseable(str(payload.get("input") or "")):
                unparsed_exec_count += 1

    detected_kb_call_count = 0
    rag_events: list[dict[str, Any]] = []
    closeout_events: list[dict[str, Any]] = []
    for call_info in call_rows:
        call = call_info["row"]
        payload = call.get("payload") or {}
        commands, _ = _call_commands(payload)
        output = output_by_call_id.get(str(payload.get("call_id") or ""), "")
        success = _execution_success(output)
        for cmd in commands:
            tokens = _parse_cli_tokens(cmd)
            if "personal-kb/SKILL.md" in cmd and success is True:
                counters["skill_read"] += 1
            scripts = [
                key for key in _detected_scripts(cmd)
                if not _is_help_invocation(tokens, KB_CALL_PATTERNS[key])
            ]
            detected_kb_call_count += len(scripts)
            # ``exec`` PTY wrappers often say only ``Script completed``.  For
            # RAG that line is not enough: an argparse error has no retrieval
            # ID or canonical hit count and must remain unknown, not become a
            # fake retrieval that later creates a closeout deficit.
            effective_success = success
            if "kb_rag_context" in scripts and success is True:
                if not (
                    _retrieval_id_from_output(output)
                    or _hit_count_from_output(output) is not None
                    or any(
                        RETRIEVAL_ID_RE.fullmatch(value)
                        for value in _flag_values(tokens, "--retrieval-id")
                    )
                ):
                    effective_success = None
            if scripts and effective_success is False:
                failed_kb_call_count += len(scripts)
            if scripts and effective_success is None:
                execution_unknown_kb_call_count += len(scripts)
            if effective_success is not True:
                continue
            for key in scripts:
                counters[key] += 1
                if key in {"kb_rag_context", "kb_search"}:
                    rag_events.append({
                        "turn_id": call_info["turn_id"],
                        "sequence": call_info["sequence"],
                        "query": _rag_query(tokens, KB_CALL_PATTERNS[key]),
                        "script": key,
                        "retrieval_id": (
                            _retrieval_id_from_output(output)
                            or (_flag_values(tokens, "--retrieval-id")[-1] if _flag_values(tokens, "--retrieval-id") else "")
                        ) if key == "kb_rag_context" else "",
                    })
                elif key == "kb_closeout":
                    queries, capacity, linked_retrieval_ids = _closeout_details(tokens)
                    if capacity > 0:
                        closeout_events.append({
                            "turn_id": call_info["turn_id"],
                            "sequence": call_info["sequence"],
                            "queries": queries,
                            "capacity": capacity,
                            "linked_retrieval_ids": linked_retrieval_ids,
                        })
            if "kb_update" in scripts and re.search(r"\buse\b", cmd):
                counters["kb_update_use"] += 1

    matched_rag_calls, unmatched_rag_events = _match_rag_closeouts(rag_events, closeout_events)
    user_text = " ".join(user_msgs)
    source = _source_bucket(meta)
    is_subagent = _is_subagent_meta(meta)
    is_main = bool(meta) and not is_subagent
    forbid_kb = bool(FORBID_KB_RE.search(user_text))
    runtime_audit = bool(RUNTIME_AUDIT_RE.search(user_text))
    explicit_kb = bool(EXPLICIT_KB_RE.search(user_text)) and not runtime_audit
    memory_needed = bool(MEMORY_NEEDED_RE.search(user_text))
    rag_or_search = counters["kb_rag_context"] + counters["kb_search"]
    write_or_update = counters["kb_add"] + counters["kb_update"]

    return {
        "file": path.name,
        "path": str(path),
        "session_id": str(meta.get("id") or _filename_session_id(path) or path.stem),
        "cwd": _normalize_cwd(meta.get("cwd")),
        "event_timestamps": list(dict.fromkeys(event_timestamps)),
        "event_timestamp_count": len(event_timestamps),
        "source": source,
        "is_subagent": is_subagent,
        "is_main": is_main,
        "subagent_parent_thread_id": _subagent_parent_thread_id(meta),
        "user_excerpt": user_text[:180],
        "forbid_kb": forbid_kb,
        "runtime_audit": runtime_audit,
        "explicit_kb": explicit_kb,
        "memory_needed": memory_needed,
        "rag_or_search": rag_or_search,
        "rag_closeout_match_count": matched_rag_calls,
        "rag_calls_without_closeout": len(unmatched_rag_events),
        "rag_queries_without_closeout": [
            str(event.get("query") or "") for event in unmatched_rag_events[:10]
        ],
        "retrieval_events": [event for event in rag_events if event.get("retrieval_id")][:20],
        "retrieval_id_missing_count": sum(
            event.get("script") == "kb_rag_context" and not event.get("retrieval_id")
            for event in rag_events
        ),
        "closeout_linked_retrieval_ids": list(dict.fromkeys(
            str(retrieval_id)
            for event in closeout_events
            for retrieval_id in event.get("linked_retrieval_ids", [])
            if str(retrieval_id)
        ))[:20],
        "write_or_update": write_or_update,
        "counters": dict(counters),
        "call_count": len(call_rows),
        "parser_version": PARSER_VERSION,
        "source_format_counts": dict(source_format_counts),
        "parsed_shell_call_count": len(call_rows) - unparsed_exec_count,
        "unparsed_exec_count": unparsed_exec_count,
        "parser_coverage": round((len(call_rows) - unparsed_exec_count) / len(call_rows), 4) if call_rows else None,
        "detected_kb_call_count": detected_kb_call_count,
        "failed_kb_call_count": failed_kb_call_count,
        "execution_unknown_kb_call_count": execution_unknown_kb_call_count,
        "execution_status_coverage": round(
            (detected_kb_call_count - execution_unknown_kb_call_count) / detected_kb_call_count, 4
        ) if detected_kb_call_count else None,
    }


def _read_closeouts(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _read_retrieval_receipt_ids(path: Path) -> set[str]:
    """Return durable receipt IDs so recovery closeouts can span audit windows."""
    if not path.exists():
        return set()
    ids: set[str] = set()
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return set()
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        retrieval_id = str(row.get("retrieval_id") or "").strip()
        if RETRIEVAL_ID_RE.fullmatch(retrieval_id):
            ids.add(retrieval_id)
    return ids


def _closeout_date(row: dict[str, Any]) -> str:
    raw = str(row.get("ts") or "").strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    return match.group(1) if match else ""


def _adoption_effect_ids(row: dict[str, Any], effects: tuple[str, ...]) -> list[str]:
    payload = row.get("adoption_effects")
    if not isinstance(payload, dict):
        return []
    return [
        str(entry_id)
        for effect in effects
        for entry_id in _as_list(payload.get(effect))
        if str(entry_id)
    ]


def _closeout_has_action(row: dict[str, Any]) -> bool:
    return bool(
        _as_list(row.get("used_entry_ids"))
        or _as_list(row.get("written_entry_ids"))
        or _as_list(row.get("updated_entry_ids"))
        or _as_list(row.get("session_brief_used_entry_ids"))
        or _adoption_effect_ids(row, ("locate", "decide", "fix", "write"))
    )


def _required_heat_ids(row: dict[str, Any]) -> set[str]:
    session_brief_ids = {
        str(entry_id) for entry_id in _as_list(row.get("session_brief_used_entry_ids"))
    }
    return set(_adoption_effect_ids(row, ("decide", "fix", "write"))) - session_brief_ids


def _reconcile_parent_scout_sessions(
    sessions: list[dict[str, Any]],
    known_retrieval_ids: set[str] | None = None,
) -> dict[str, Any]:
    main_by_identity: dict[str, set[int]] = collections.defaultdict(set)
    parents_by_linked_id: dict[str, list[int]] = collections.defaultdict(list)
    retrievals_by_id: dict[str, list[tuple[int, dict[str, Any]]]] = collections.defaultdict(list)
    invalid_event_ids_by_child: dict[int, list[str]] = collections.defaultdict(list)

    for index, session in enumerate(sessions):
        if session.get("is_main"):
            for identity in (session.get("session_id"),):
                value = str(identity or "").strip()
                if value:
                    main_by_identity[value].add(index)
            for retrieval_id in session.get("closeout_linked_retrieval_ids") or []:
                value = str(retrieval_id or "").strip()
                if value:
                    parents_by_linked_id[value].append(index)
        for event in session.get("retrieval_events") or []:
            if not isinstance(event, dict):
                continue
            retrieval_id = str(event.get("retrieval_id") or "").strip()
            if RETRIEVAL_ID_RE.fullmatch(retrieval_id):
                retrievals_by_id[retrieval_id].append((index, event))
            elif retrieval_id and session.get("is_subagent"):
                invalid_event_ids_by_child[index].append(retrieval_id)

    duplicate_ids = {retrieval_id for retrieval_id, events in retrievals_by_id.items() if len(events) != 1}
    linked_by_child: dict[int, list[str]] = collections.defaultdict(list)
    orphan_by_child: dict[int, list[str]] = collections.defaultdict(list)
    invalid_by_child: dict[int, list[str]] = collections.defaultdict(list)
    for child_index, retrieval_ids in invalid_event_ids_by_child.items():
        invalid_by_child[child_index].extend(retrieval_ids)
    delegated_by_parent: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)

    for retrieval_id, events in retrievals_by_id.items():
        for child_index, event in events:
            child = sessions[child_index]
            if not child.get("is_subagent"):
                continue
            if child.get("forbid_kb") or retrieval_id in duplicate_ids:
                invalid_by_child[child_index].append(retrieval_id)
                continue
            parent_id = str(child.get("subagent_parent_thread_id") or "").strip()
            if not parent_id:
                orphan_by_child[child_index].append(retrieval_id)
                continue
            candidates = set(parents_by_linked_id.get(retrieval_id, []))
            candidates &= main_by_identity.get(parent_id, set())
            # A cwd-filtered report must never combine a parent and child from
            # different projects, even when their retrieval IDs are linked.
            candidates = {
                index for index in candidates
                if str(sessions[index].get("cwd") or "") == str(child.get("cwd") or "")
            }
            if len(candidates) != 1:
                orphan_by_child[child_index].append(retrieval_id)
                continue
            parent_index = next(iter(candidates))
            linked_by_child[child_index].append(retrieval_id)
            delegated_by_parent[parent_index].append(
                {
                    "retrieval_id": retrieval_id,
                    "scout_session_id": str(child.get("session_id") or ""),
                    "query": str(event.get("query") or ""),
                }
            )

    linked_count = 0
    orphan_count = 0
    invalid_count = 0
    missing_id_count = 0
    parent_session_count = 0
    for index, session in enumerate(sessions):
        if session.get("is_subagent"):
            linked = list(dict.fromkeys(linked_by_child.get(index, [])))
            orphan = list(dict.fromkeys(orphan_by_child.get(index, [])))
            invalid = list(dict.fromkeys(invalid_by_child.get(index, [])))
            session["parent_closeout_linked_retrieval_ids"] = linked
            session["orphan_scout_retrieval_ids"] = orphan
            session["invalid_scout_retrieval_ids"] = invalid
            session["effective_rag_calls_without_closeout"] = max(
                0,
                _as_int(session.get("rag_calls_without_closeout")) - len(linked),
            )
            linked_count += len(linked)
            orphan_count += len(orphan)
            invalid_count += len(invalid)
            missing_id_count += _as_int(session.get("retrieval_id_missing_count"))
            continue

        delegated = delegated_by_parent.get(index, [])
        session["delegated_retrieval_events"] = delegated[:20]
        session["delegated_retrieval_call_count"] = len(delegated)
        session["effective_rag_or_search"] = _as_int(session.get("rag_or_search")) + len(delegated)
        if delegated:
            parent_session_count += 1

    known_retrieval_ids = known_retrieval_ids or set()
    dangling_parent_link_ids = sorted(
        retrieval_id
        for retrieval_id in parents_by_linked_id
        if retrieval_id not in retrievals_by_id and retrieval_id not in known_retrieval_ids
    )

    return {
        "parent_sessions_with_delegated_retrieval": parent_session_count,
        "scout_retrieval_linked_to_parent_closeout_count": linked_count,
        "orphan_scout_retrieval_id_count": orphan_count,
        "invalid_scout_retrieval_id_count": invalid_count,
        "scout_retrieval_missing_id_count": missing_id_count,
        "duplicate_retrieval_id_count": len(duplicate_ids),
        "duplicate_retrieval_ids_sample": sorted(duplicate_ids)[:20],
        "known_retrieval_receipt_id_count": len(known_retrieval_ids),
        "dangling_parent_linked_retrieval_id_count": len(dangling_parent_link_ids),
        "dangling_parent_linked_retrieval_ids_sample": dangling_parent_link_ids[:20],
    }


def build_report(args: argparse.Namespace) -> dict[str, Any]:
    boundary = getattr(args, "date_boundary", "local")
    dates = args.date or _default_dates(args.last_days, boundary)
    cwd_filter = _normalize_cwd(getattr(args, "cwd", ""))
    paths = _session_paths(Path(args.sessions_root).expanduser(), dates)
    window_start, window_end = _window_bounds(dates, boundary)
    parsed_sessions = [session for path in paths if (session := _parse_session(path))]
    sessions = [
        session for session in parsed_sessions
        if _session_in_window(session, dates, boundary)
        and _cwd_is_within(session.get("cwd", ""), cwd_filter)
    ]
    known_retrieval_ids = _read_retrieval_receipt_ids(
        kb_base_dir() / "_meta" / "retrieval_receipts.jsonl"
    )
    parent_scout_stats = _reconcile_parent_scout_sessions(sessions, known_retrieval_ids)
    date_set = set(dates)
    closeouts = [
        row
        for row in _read_closeouts(Path(args.closeout).expanduser())
        if _closeout_date(row) in date_set
    ]

    def count(pred) -> int:
        return sum(1 for item in sessions if pred(item))

    kb_activity = [
        s for s in sessions
        if s["rag_or_search"] or s["write_or_update"] or s["counters"].get("kb_closeout")
    ]
    violations = [
        s for s in sessions
        if s["forbid_kb"] and (
            s["rag_or_search"] or s["write_or_update"] or s["counters"].get("kb_closeout")
        )
    ]
    missed_main = [
        s for s in sessions
        if s["is_main"]
        and not s["forbid_kb"]
        and (s["explicit_kb"] or s["memory_needed"])
        and not s.get("effective_rag_or_search", s["rag_or_search"])
    ]
    rag_no_closeout = [
        s for s in sessions
        if s.get("effective_rag_calls_without_closeout", s["rag_calls_without_closeout"]) > 0
    ]

    closeout_issues = {
        "rows": len(closeouts),
        "rag_calls_zero_with_query_or_hit": sum(
            _as_int(r.get("rag_calls")) == 0
            and (bool(_as_list(r.get("queries"))) or _as_int(r.get("hit_count")) > 0)
            for r in closeouts
        ),
        "hit_with_no_action": sum(
            _as_int(r.get("hit_count")) > 0
            and not _closeout_has_action(r)
            and not str(r.get("skipped_reason") or "").strip()
            for r in closeouts
        ),
        "written_latest": sum("latest" in _as_list(r.get("written_entry_ids")) for r in closeouts),
        "used_without_heat": sum(
            bool(
                _required_heat_ids(r)
                - set(str(entry_id) for entry_id in _as_list(r.get("heated_entry_ids")))
            )
            for r in closeouts
        ),
    }

    call_totals: collections.Counter[str] = collections.Counter()
    by_source: collections.Counter[str] = collections.Counter()
    source_format_counts: collections.Counter[str] = collections.Counter()
    shell_call_count = 0
    parsed_shell_call_count = 0
    unparsed_exec_count = 0
    detected_kb_call_count = 0
    failed_kb_call_count = 0
    execution_unknown_kb_call_count = 0
    for session in sessions:
        by_source[session["source"]] += 1
        call_totals.update(session["counters"])
        source_format_counts.update(session.get("source_format_counts") or {})
        shell_call_count += _as_int(session.get("call_count"))
        parsed_shell_call_count += _as_int(session.get("parsed_shell_call_count"))
        unparsed_exec_count += _as_int(session.get("unparsed_exec_count"))
        detected_kb_call_count += _as_int(session.get("detected_kb_call_count"))
        failed_kb_call_count += _as_int(session.get("failed_kb_call_count"))
        execution_unknown_kb_call_count += _as_int(session.get("execution_unknown_kb_call_count"))

    return {
        "dates": dates,
        "date_boundary": boundary,
        "window_days": len(dates),
        "window_kind": "natural_days",
        "window_timezone": str(_report_timezone(boundary)),
        "window_start": window_start.isoformat(),
        "window_end_exclusive": window_end.isoformat(),
        "event_time_filter": "row timestamps converted to window timezone; timestamp-less legacy files retained as unknown",
        "timestamp_less_candidate_count": sum(
            1 for session in parsed_sessions if not session.get("event_timestamps")
        ),
        "cwd_filter": cwd_filter,
        "cwd_filter_semantics": "normalized path; includes the selected directory and descendants; parent/child reconciliation requires the same cwd",
        "session_files": len(sessions),
        "sessions_by_source": dict(by_source),
        "kb_activity_sessions": len(kb_activity),
        "main_sessions": count(lambda s: s["is_main"]),
        "subagent_sessions": count(lambda s: s["is_subagent"]),
        "main_missed_rag_sessions": len(missed_main),
        "forbidden_kb_violation_sessions": len(violations),
        "rag_without_closeout_sessions": len(rag_no_closeout),
        **parent_scout_stats,
        "call_totals": dict(call_totals),
        "parser_version": PARSER_VERSION,
        "source_format_counts": dict(source_format_counts),
        "shell_call_count": shell_call_count,
        "parsed_shell_call_count": parsed_shell_call_count,
        "unparsed_exec_count": unparsed_exec_count,
        "parser_coverage": round(parsed_shell_call_count / shell_call_count, 4) if shell_call_count else None,
        "detected_kb_call_count": detected_kb_call_count,
        "failed_kb_call_count": failed_kb_call_count,
        "execution_unknown_kb_call_count": execution_unknown_kb_call_count,
        "execution_status_coverage": round(
            (detected_kb_call_count - execution_unknown_kb_call_count) / detected_kb_call_count, 4
        ) if detected_kb_call_count else None,
        "closeout_issues": closeout_issues,
        "examples": {
            "forbidden_kb_violations": violations[: args.examples],
            "main_missed_rag": missed_main[: args.examples],
            "rag_without_closeout": rag_no_closeout[: args.examples],
        },
    }


def _print_text(report: dict[str, Any]) -> None:
    print(f"KB_CODEX_SESSION_AUDIT dates={','.join(report['dates'])} session_files={report['session_files']}")
    print(
        f"- window: kind={report['window_kind']} days={report['window_days']} "
        f"date_boundary={report['date_boundary']} timezone={report['window_timezone']} "
        f"start={report['window_start']} end_exclusive={report['window_end_exclusive']} "
        f"cwd_filter={report['cwd_filter'] or '<none>'}"
    )
    print(f"- sessions_by_source: {report['sessions_by_source']}")
    print(f"- kb_activity_sessions: {report['kb_activity_sessions']}")
    print(f"- main_sessions: {report['main_sessions']}")
    print(f"- main_missed_rag_sessions: {report['main_missed_rag_sessions']}")
    print(f"- forbidden_kb_violation_sessions: {report['forbidden_kb_violation_sessions']}")
    print(f"- rag_without_closeout_sessions: {report['rag_without_closeout_sessions']}")
    print(f"- call_totals: {report['call_totals']}")
    print(
        f"- parser: version={report['parser_version']} formats={report['source_format_counts']} "
        f"coverage={report['parser_coverage']} unparsed_exec={report['unparsed_exec_count']} "
        f"execution_coverage={report['execution_status_coverage']}"
    )
    print(f"- closeout_issues: {report['closeout_issues']}")
    for group, rows in report["examples"].items():
        print(f"\n{group}:")
        if not rows:
            print("  none")
            continue
        for row in rows:
            counters = row.get("counters", {})
            print(f"  - {row['source']} {row['file']} counters={counters}")
            if row.get("user_excerpt"):
                print(f"    user: {row['user_excerpt']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only audit for Codex sessions and personal-kb runtime behavior.")
    parser.add_argument("--sessions-root", default="~/.codex/sessions", help="Codex sessions root")
    parser.add_argument("--date", action="append", default=[], help="Date to audit, YYYY-MM-DD; repeatable")
    parser.add_argument("--last-days", type=int, default=2, help="Audit today and previous N-1 days when --date is omitted")
    parser.add_argument(
        "--date-boundary", choices=("local", "shanghai"), default="local",
        help="Natural-date boundary for --last-days (default: local; use shanghai for Asia/Shanghai)",
    )
    parser.add_argument(
        "--cwd", default="",
        help="Optional project cwd filter; normalized path includes the directory and descendants",
    )
    parser.add_argument("--closeout", default=str(kb_base_dir() / "_meta" / "closeout.jsonl"))
    parser.add_argument("--examples", type=int, default=5, help="Examples per issue type")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    args = parser.parse_args(argv)

    report = build_report(args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_text(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
