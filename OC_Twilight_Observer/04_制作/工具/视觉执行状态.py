#!/usr/bin/env python3
"""Canonical execution state machine for visual generation tasks.

The Markdown preflight and production logs are projections.  This module owns
the lifecycle gate, authorization facts, stable task binding, and conflict
handling used by both image execution paths.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import VisualStatusError, resolve_project_root  # noqa: E402


STATE_SCHEMA = "twilight.visual-execution-state/v1"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
EVENT_LOG_RELATIVE = "04_制作/日志/视觉执行事件.jsonl"
READY_AUTHORIZATION_MAX_AGE_HOURS = 24
NON_EXECUTABLE_PATH_PREFIXES = ("临时文件/", "05_归档/")
BACKUP_NAME_MARKERS = ("backup", "备份", ".bak", ".tmp", "~")
TEST_PATH_COMPONENTS = {"test", "tests", "fixture", "fixtures", "测试", "测试夹具", "运行夹具"}
VERSION_RE = re.compile(r"^v[0-9]{3,}$")
PATH_VERSION_RE = re.compile(r"(?<![A-Za-z0-9])v[0-9]{3,}(?![A-Za-z0-9])")
CANONICAL_STATE_NAME_RE = re.compile(r"^执行状态_(v[0-9]{3,})\.json$")

LIFECYCLE_STATES = {"DESIGN", "READY", "GENERATED", "REVIEWED", "CLOSED"}
STATES = LIFECYCLE_STATES | {"RECONCILIATION_REQUIRED"}
AUTHORIZATION_STATUSES = {"confirmed", "absent", "conflicted"}
MODEL_REVIEW_VERDICTS = {"not_run", "passed", "blocked"}
USER_VERDICTS = {"not_provided", "accepted", "rejected", "mixed"}
DELIVERY_STATES = {"pending", "accepted", "rejected-not-delivered"}

ALLOWED_TRANSITIONS = {
    "DESIGN": {"DESIGN", "READY", "RECONCILIATION_REQUIRED"},
    "READY": {"READY", "GENERATED", "DESIGN", "RECONCILIATION_REQUIRED"},
    "GENERATED": {"GENERATED", "REVIEWED", "CLOSED", "DESIGN", "RECONCILIATION_REQUIRED"},
    "REVIEWED": {"REVIEWED", "CLOSED", "DESIGN", "RECONCILIATION_REQUIRED"},
    "CLOSED": {"CLOSED", "RECONCILIATION_REQUIRED"},
    "RECONCILIATION_REQUIRED": {"RECONCILIATION_REQUIRED", "DESIGN", "REVIEWED", "CLOSED"},
}


class ExecutionStateError(RuntimeError):
    """A state, binding, or projection violates the execution protocol."""


class ExecutionStateConflict(ExecutionStateError):
    """The canonical state and one or more projections disagree."""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def project_relative(root: Path, path: Path) -> str:
    root = root.resolve()
    path = path.resolve()
    try:
        return path.relative_to(root).as_posix()
    except ValueError as exc:
        raise ExecutionStateError(f"路径不在项目目录内：{path}") from exc


def resolve_project_path(root: Path, raw: object, label: str, *, must_exist: bool = False) -> Path:
    if isinstance(raw, Path):
        candidate = raw
    elif isinstance(raw, str) and raw.strip():
        candidate = Path(raw.strip())
    else:
        raise ExecutionStateError(f"{label} 必须是项目内路径。")
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ExecutionStateError(f"{label} 越出项目目录：{candidate}") from exc
    if must_exist and not candidate.is_file():
        raise ExecutionStateError(f"{label} 不存在：{candidate}")
    return candidate


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )
    os.replace(temporary, path)


def append_json_line(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize state transitions across independent Python processes."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    if handle.seek(0, os.SEEK_END) == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError) as exc:
        handle.close()
        raise ExecutionStateError(f"执行状态正在被另一个进程修改：{path}") from exc
    try:
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def state_lock_path(state_path: Path) -> Path:
    return state_path.with_suffix(state_path.suffix + ".lock")


def extract_version(preflight_path: Path, prompt_version: object = None) -> str:
    if isinstance(prompt_version, str) and VERSION_RE.fullmatch(prompt_version.strip()):
        return prompt_version.strip()
    match = PATH_VERSION_RE.search(preflight_path.name)
    if match:
        return match.group(0)
    raise ExecutionStateError(f"无法从预检或任务中确定 vNNN 版本：{preflight_path}")


def derive_execution_state_path(preflight_path: Path, prompt_version: object = None) -> Path:
    version = extract_version(preflight_path, prompt_version)
    return preflight_path.resolve().parent / f"执行状态_{version}.json"


def _non_executable_path_issue(root: Path, path: Path, label: str) -> str | None:
    relative = project_relative(root, path)
    if relative.startswith(NON_EXECUTABLE_PATH_PREFIXES):
        return f"{label} 位于临时或归档目录，不能作为当前 READY 任务：{relative}"
    for part in Path(relative).parts:
        lowered = part.casefold()
        if lowered in TEST_PATH_COMPONENTS or "夹具" in lowered:
            return f"{label} 位于测试夹具目录，不能作为当前 READY 任务：{relative}"
        if any(marker.casefold() in lowered for marker in BACKUP_NAME_MARKERS):
            return f"{label} 路径表明它是备份或临时副本，不能作为当前 READY 任务：{relative}"
    return None


def task_execution_location_issue(root: Path, task: dict[str, Any]) -> str | None:
    """Return a reason when a task file is not eligible to open a model call."""

    paths: list[tuple[str, Path | None]] = [
        ("task", _task_path_value(root, task, "task_path", "task_file")),
        ("preflight", _task_path_value(root, task, "preflight", "preflight_file")),
    ]
    for label, path in paths:
        if path is None:
            continue
        issue = _non_executable_path_issue(root, path, label)
        if issue:
            return issue
    return None


def ready_state_issue(
    root: Path,
    task: dict[str, Any],
    state: dict[str, Any],
    *,
    now: datetime | None = None,
) -> str | None:
    """Return a reason when a READY authorization is stale or detached."""

    location_issue = task_execution_location_issue(root, task)
    if location_issue:
        return location_issue
    projections = state.get("projections")
    if isinstance(projections, dict):
        task_path = _task_path_value(root, task, "task_path", "task_file")
        preflight = _task_path_value(root, task, "preflight", "preflight_file")
        if task_path is not None and projections.get("task_file") != project_relative(root, task_path):
            return "READY 状态绑定的 task_file 与当前任务副本不一致。"
        if preflight is not None and projections.get("preflight_file") != project_relative(root, preflight):
            return "READY 状态绑定的 preflight_file 与当前任务不一致。"
    raw_updated = state.get("updated_at")
    if not isinstance(raw_updated, str) or not raw_updated.strip():
        return "READY 状态缺少授权更新时间，必须重新授权。"
    try:
        updated = datetime.fromisoformat(raw_updated.replace("Z", "+00:00"))
    except ValueError:
        return "READY 状态授权更新时间无效，必须重新授权。"
    if updated.tzinfo is None or updated.utcoffset() is None:
        return "READY 状态授权更新时间缺少时区，必须重新授权。"
    current = now or datetime.now(timezone.utc)
    if current - updated.astimezone(timezone.utc) > timedelta(hours=READY_AUTHORIZATION_MAX_AGE_HOURS):
        return (
            f"READY 授权已超过 {READY_AUTHORIZATION_MAX_AGE_HOURS} 小时，"
            "必须重新完成预检并授权。"
        )
    return None


def _task_stream_id(logical_task_id: str) -> str:
    """Collapse versioned task ids into one deterministic task stream."""

    return re.sub(r"(?i)(?:[._-])v[0-9]{3,}$", "", logical_task_id) or logical_task_id


def _state_version_number(state: dict[str, Any], state_path: Path) -> int:
    raw = state.get("binding", {}).get("prompt_version")
    if isinstance(raw, str) and VERSION_RE.fullmatch(raw):
        return int(raw[1:])
    match = CANONICAL_STATE_NAME_RE.fullmatch(state_path.name)
    return int(match.group(1)[1:]) if match else -1


def _state_updated_timestamp(state: dict[str, Any]) -> float:
    raw = state.get("updated_at")
    if not isinstance(raw, str):
        return float("-inf")
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if value.tzinfo is None or value.utcoffset() is None:
        return float("-inf")
    return value.timestamp()


def _next_task_gate(state: dict[str, Any], ready_issue: str | None) -> str:
    if ready_issue:
        return "reauthorization-required"
    lifecycle = state["state"]
    if lifecycle == "READY":
        return "model-call-allowed"
    if lifecycle == "DESIGN":
        return "design-and-preflight-required"
    if lifecycle == "GENERATED":
        # 用户可直接看图裁决；AI 像素审核是可选的第二条路。
        return "user-verdict-or-pixel-review"
    if lifecycle == "REVIEWED":
        return "close-or-user-verdict-required"
    if lifecycle == "RECONCILIATION_REQUIRED":
        return "reconciliation-required"
    if state.get("user_verdict") == "accepted":
        return "complete"
    if state.get("user_verdict") == "rejected":
        return "new-user-approved-design-required"
    return "user-verdict-required"


def scan_current_task_view(
    root: Path,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return one current state per task stream and a strict executable set.

    The scan is read-only. Backups, temporary/archived records, and test
    fixtures never become candidates. An expired READY remains visible as the
    current state but is not executable, so operators see the required gate.
    """

    root = root.resolve()
    candidates: dict[str, list[dict[str, Any]]] = {}
    excluded: list[dict[str, str]] = []
    for state_path in sorted(root.rglob("执行状态_v*.json")):
        relative = project_relative(root, state_path)
        if CANONICAL_STATE_NAME_RE.fullmatch(state_path.name) is None:
            excluded.append({"state_file": relative, "reason": "状态文件名不是规范名称，视为备份或副本。"})
            continue
        path_issue = _non_executable_path_issue(root, state_path, "state")
        if path_issue:
            excluded.append({"state_file": relative, "reason": path_issue})
            continue
        try:
            state = load_state(state_path)
            if state.get("state_file") != relative:
                raise ExecutionStateError("状态文件内部 state_file 与实际路径不一致。")
            projections = state.get("projections", {})
            task = {
                "task_path": projections.get("task_file"),
                "preflight": projections.get("preflight_file"),
            }
            location_issue = task_execution_location_issue(root, task)
            if location_issue:
                raise ExecutionStateError(location_issue)
            logical_task_id = str(state.get("binding", {}).get("logical_task_id") or "").strip()
            if not logical_task_id:
                raise ExecutionStateError("执行状态缺少 logical_task_id。")
        except ExecutionStateError as exc:
            excluded.append({"state_file": relative, "reason": str(exc)})
            continue
        stream_id = _task_stream_id(logical_task_id)
        candidates.setdefault(stream_id, []).append(
            {
                "state_path": state_path,
                "state_file": relative,
                "logical_task_id": logical_task_id,
                "task_stream_id": stream_id,
                "version_number": _state_version_number(state, state_path),
                "updated_timestamp": _state_updated_timestamp(state),
                "state": state,
                "task": task,
            }
        )

    current_tasks: list[dict[str, Any]] = []
    executable_tasks: list[dict[str, Any]] = []
    for stream_id in sorted(candidates):
        records = sorted(
            candidates[stream_id],
            key=lambda item: (item["version_number"], item["updated_timestamp"], item["state_file"]),
            reverse=True,
        )
        selected = records[0]
        for superseded in records[1:]:
            excluded.append(
                {
                    "state_file": superseded["state_file"],
                    "reason": f"已被同一任务流的当前状态 {selected['state_file']} 取代。",
                }
            )
        state = selected["state"]
        stale_issue = (
            ready_state_issue(root, selected["task"], state, now=now)
            if state["state"] == "READY"
            else None
        )
        executable = stale_issue is None and model_call_allowed(state)
        view = {
            "task_stream_id": stream_id,
            "logical_task_id": selected["logical_task_id"],
            "prompt_version": state["binding"].get("prompt_version"),
            "state": state["state"],
            "state_file": selected["state_file"],
            "updated_at": state.get("updated_at"),
            "executable": executable,
            "next_gate": _next_task_gate(state, stale_issue),
            "blocking_reason": stale_issue,
        }
        current_tasks.append(view)
        if executable:
            executable_tasks.append(view)

    return {
        "schema": "twilight.visual-current-task-view/v1",
        "generated_at": (now or datetime.now(timezone.utc)).astimezone().isoformat(timespec="seconds"),
        "current_tasks": current_tasks,
        "executable_tasks": executable_tasks,
        "excluded": sorted(excluded, key=lambda item: item["state_file"]),
    }


def _path_from_task(task: dict[str, Any], *keys: str) -> Path | None:
    for key in keys:
        value = task.get(key)
        if isinstance(value, Path):
            return value.resolve()
        if isinstance(value, str) and value.strip():
            return Path(value.strip()).resolve()
    return None


def _task_path_value(root: Path, task: dict[str, Any], *keys: str) -> Path | None:
    for key in keys:
        value = task.get(key)
        if isinstance(value, Path):
            return value.resolve()
        if isinstance(value, str) and value.strip():
            candidate = Path(value.strip())
            return (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    return None


def _ready_stage_for_task(task: dict[str, Any], fallback: str) -> str:
    """Return the task contract's READY marker when one is available."""

    configured = task.get("ready_stage")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return fallback


def _relative_artifact(root: Path, task: dict[str, Any], *keys: str) -> dict[str, str] | None:
    path = _path_from_task(task, *keys)
    if path is None or not path.is_file():
        return None
    return {"path": project_relative(root, path), "sha256": sha256_file(path)}


def _reference_records(root: Path, task: dict[str, Any]) -> list[dict[str, str]]:
    raw_paths = task.get("references")
    if not isinstance(raw_paths, list):
        raw_paths = task.get("reference_images", [])
    records: list[dict[str, str]] = []
    for raw in raw_paths:
        path = raw if isinstance(raw, Path) else Path(str(raw))
        if not path.is_absolute():
            path = root / path
        path = path.resolve()
        if path.is_file():
            records.append({"path": project_relative(root, path), "sha256": sha256_file(path)})
        else:
            records.append({"path": project_relative(root, path), "sha256": "MISSING"})
    return records


def task_binding(root: Path, task: dict[str, Any], preflight_path: Path | None = None) -> dict[str, Any]:
    preflight = preflight_path or _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file，无法建立状态绑定。")
    logical_task_id = str(task.get("logical_task_id") or task.get("task_name") or "").strip()
    if not logical_task_id:
        raise ExecutionStateError("任务缺少 logical_task_id/task_name，无法建立状态绑定。")
    prompt_version = str(task.get("prompt_version") or extract_version(preflight)).strip()
    prompt = _path_from_task(task, "prompt", "prompt_file")
    protocol_files: dict[str, Any] = {
        "retrieval_receipt": _relative_artifact(root, task, "retrieval_receipt_path", "retrieval_receipt_file"),
        "approved_function_card": _relative_artifact(root, task, "approved_function_card", "approved_function_card_file"),
        "prompt_package": _relative_artifact(root, task, "prompt_package_path", "prompt_package_file", "prompt_package"),
        "memory_application": _relative_artifact(root, task, "memory_application_path", "memory_application_file", "memory_application"),
    }
    # TaskSpec was introduced after the v1 execution-state format was already
    # in use.  Keep historical bindings byte-for-byte compatible when a task
    # has no TaskSpec, but make it a first-class immutable protocol artifact
    # for every newly compiled task that declares one.
    task_spec_artifact = _relative_artifact(root, task, "task_spec_path", "task_spec_file")
    if task_spec_artifact is not None:
        protocol_files["task_spec"] = task_spec_artifact

    max_generation_attempts = int(task.get("max_generation_attempts") or 0)
    budget_extension = task.get("budget_extension")
    if isinstance(budget_extension, dict):
        extended_limit = budget_extension.get("new_maximum")
        if isinstance(extended_limit, int) and extended_limit > max_generation_attempts:
            max_generation_attempts = extended_limit

    binding: dict[str, Any] = {
        "logical_task_id": logical_task_id,
        "prompt_version": prompt_version,
        "mode": str(task.get("mode") or "generate"),
        "model": str(task.get("model") or ""),
        "prompt": (
            {"path": project_relative(root, prompt), "sha256": sha256_file(prompt)}
            if prompt is not None and prompt.is_file()
            else {"path": project_relative(root, prompt) if prompt is not None else "", "sha256": "MISSING"}
        ),
        "preflight_path": project_relative(root, preflight),
        "archive_output": (
            project_relative(root, archive_path)
            if (archive_path := _task_path_value(root, task, "archive_output_path", "archive_output")) is not None
            else ""
        ),
        "references": _reference_records(root, task),
        "retrieval_id": str(task.get("retrieval_id") or ""),
        "protocol_files": protocol_files,
        "current_scope_anchors": list(task.get("current_scope_anchors") or []),
        "require_user_acceptance": bool(task.get("require_user_acceptance", True)),
        "max_generation_attempts": max_generation_attempts,
    }
    # Keep legacy fingerprints stable; new compiler policy and the cross-version
    # budget are immutable once explicitly declared by a task.
    for key in ("compiled_by", "memory_policy", "budget_id"):
        if key in task:
            binding[key] = task[key]
    if "compiled_by" in task:
        binding["logical_request_budget"] = task.get("logical_request_budget")
    research = task.get("network_research")
    if isinstance(research, dict):
        receipt_path = _task_path_value(root, research, "receipt_file")
        binding["network_research"] = {
            "required": bool(research.get("required", False)),
            "receipt_file": project_relative(root, receipt_path) if receipt_path else "",
            "receipt_sha256": str(research.get("receipt_sha256") or "").upper(),
            "max_age_hours": int(research.get("max_age_hours") or 0),
            "prompt_impact": str(research.get("prompt_impact") or "none"),
        }
    else:
        binding["network_research"] = None
    return binding


def binding_fingerprint(binding: dict[str, Any]) -> str:
    canonical = json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_bytes(canonical.encode("utf-8"))


def _read_unique_field(text: str, field: str, *, required: bool = True) -> str | None:
    values = re.findall(rf"(?m)^{re.escape(field)}:[ \t]*([^\r\n]*?)[ \t]*$", text)
    if not values:
        if required:
            raise ExecutionStateConflict(f"预检缺少字段 {field}。")
        return None
    if len(values) != 1:
        raise ExecutionStateConflict(f"预检字段 {field} 出现 {len(values)} 次，状态源不唯一。")
    return values[0]


def read_preflight_projection(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ExecutionStateConflict(f"无法读取预检投影：{path}") from exc
    fields = (
        "EXECUTION_STATE",
        "MODEL_CALL_ALLOWED",
        "RETRIEVAL_ID",
        "PREFLIGHT_PATH",
        "PREFLIGHT_OUTPUT_PATH",
        "MAX_GENERATION_ATTEMPTS",
        "GENERATION_ATTEMPTS_COMPLETED",
        "LAST_COMPLETED_STAGE",
    )
    values = {field: _read_unique_field(text, field) or "" for field in fields}
    for field in (
        "AUTHORIZATION_STATUS",
        "MODEL_REVIEW_VERDICT",
        "USER_VERDICT",
        "USER_VERDICT_EVIDENCE",
        "CURRENT_DELIVERY_STATE",
        "EXECUTION_STATE_FILE",
        "BASE_EXECUTION_STATE",
        "STATE_REVISION",
        "STATE_CONSISTENCY",
        "MODEL_CALL_IN_FLIGHT",
    ):
        value = _read_unique_field(text, field, required=False)
        if value is not None:
            values[field] = value
    return values


def _projection_values(root: Path, state: dict[str, Any]) -> dict[str, str]:
    binding = state["binding"]
    projections = state["projections"]
    allowed = "YES" if state["model_call_allowed"] is True else "NO"
    return {
        "EXECUTION_STATE": str(state["state"]),
        "MODEL_CALL_ALLOWED": allowed,
        "MODEL_CALL_IN_FLIGHT": "YES" if state.get("model_call_in_flight", False) else "NO",
        "RETRIEVAL_ID": str(binding.get("retrieval_id") or ""),
        "PREFLIGHT_PATH": str(binding["preflight_path"]),
        "PREFLIGHT_OUTPUT_PATH": str(projections["output_path"]),
        "MAX_GENERATION_ATTEMPTS": str(binding["max_generation_attempts"]),
        "GENERATION_ATTEMPTS_COMPLETED": str(state["attempts_completed"]),
        "LAST_COMPLETED_STAGE": str(state["last_stage"]),
        "AUTHORIZATION_STATUS": str(state["authorization_status"]),
        "MODEL_REVIEW_VERDICT": str(state["model_review_verdict"]),
        "USER_VERDICT": str(state["user_verdict"]),
        "USER_VERDICT_EVIDENCE": str(state.get("user_verdict_evidence") or ""),
        "CURRENT_DELIVERY_STATE": str(state["current_delivery_state"]),
        "EXECUTION_STATE_FILE": str(state["state_file"]),
        "BASE_EXECUTION_STATE": str(state["base_state"]),
        "STATE_REVISION": str(state["revision"]),
        "STATE_CONSISTENCY": "reconciliation-required"
        if state["state"] == "RECONCILIATION_REQUIRED"
        else "canonical",
    }


def model_call_allowed(state: dict[str, Any]) -> bool:
    return (
        state.get("state") == "READY"
        and state.get("authorization_status") == "confirmed"
        and not state.get("model_call_in_flight", False)
        and not state.get("conflicts")
    )


def validate_state_shape(state: dict[str, Any]) -> None:
    if state.get("schema") != STATE_SCHEMA:
        raise ExecutionStateError("执行状态 schema 无效。")
    if state.get("state") not in STATES:
        raise ExecutionStateError(f"执行状态无效：{state.get('state')!r}")
    if state.get("base_state") not in LIFECYCLE_STATES:
        raise ExecutionStateError("base_state 必须是生命周期状态。")
    if state.get("authorization_status") not in AUTHORIZATION_STATUSES:
        raise ExecutionStateError("authorization_status 无效。")
    if state.get("model_review_verdict") not in MODEL_REVIEW_VERDICTS:
        raise ExecutionStateError("model_review_verdict 无效。")
    if state.get("user_verdict") not in USER_VERDICTS:
        raise ExecutionStateError("user_verdict 无效。")
    if state.get("current_delivery_state") not in DELIVERY_STATES:
        raise ExecutionStateError("current_delivery_state 无效。")
    if not isinstance(state.get("model_call_allowed"), bool):
        raise ExecutionStateError("model_call_allowed 必须是布尔值。")
    if not isinstance(state.get("model_call_in_flight", False), bool):
        raise ExecutionStateError("model_call_in_flight 必须是布尔值。")
    if state.get("model_call_allowed") != model_call_allowed(state):
        raise ExecutionStateError("model_call_allowed 不是状态和授权事实的派生值。")
    revision = state.get("revision")
    attempts = state.get("attempts_completed")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ExecutionStateError("执行状态 revision 必须是正整数。")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts < 0:
        raise ExecutionStateError("执行状态 attempts_completed 必须是非负整数。")
    if not isinstance(state.get("binding"), dict) or not isinstance(state.get("projections"), dict):
        raise ExecutionStateError("执行状态缺少 binding/projections。")
    if state.get("binding_sha256") != binding_fingerprint(state["binding"]):
        raise ExecutionStateError("执行状态 binding_sha256 与 binding 不一致。")
    if not isinstance(state.get("conflicts"), list):
        raise ExecutionStateError("执行状态 conflicts 必须是数组。")
    if state["state"] == "RECONCILIATION_REQUIRED" and not state["conflicts"]:
        raise ExecutionStateError("RECONCILIATION_REQUIRED 必须记录冲突原因。")


def load_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ExecutionStateError(f"无法读取执行状态：{path}") from exc
    if not isinstance(state, dict):
        raise ExecutionStateError("执行状态顶层必须是对象。")
    # Older v1 states predate the in-flight guard; absence is equivalent to false.
    state.setdefault("model_call_in_flight", False)
    validate_state_shape(state)
    return state


def _state_projection_conflicts(root: Path, state: dict[str, Any], preflight_path: Path) -> list[str]:
    try:
        actual = read_preflight_projection(preflight_path)
    except ExecutionStateConflict as exc:
        return [str(exc)]
    expected = _projection_values(root, state)
    conflicts: list[str] = []
    for field, expected_value in expected.items():
        if field not in actual:
            if field in {
                "AUTHORIZATION_STATUS",
                "MODEL_REVIEW_VERDICT",
                "USER_VERDICT",
                "USER_VERDICT_EVIDENCE",
                "CURRENT_DELIVERY_STATE",
                "EXECUTION_STATE_FILE",
                "BASE_EXECUTION_STATE",
                "STATE_REVISION",
                "STATE_CONSISTENCY",
                "MODEL_CALL_IN_FLIGHT",
            }:
                continue
            conflicts.append(f"预检缺少投影字段 {field}")
        elif actual[field] != expected_value:
            conflicts.append(f"预检 {field}={actual[field]!r}，状态源为 {expected_value!r}")
    return conflicts


def _state_projection_hash_conflicts(
    root: Path,
    state: dict[str, Any],
    *,
    allow_unhashed_output: bool = False,
) -> list[str]:
    """Detect files that changed after their canonical projection was saved.

    Projection hashes are part of the state evidence, not merely a cache.  In
    particular, accepting a replaced output image would allow a review to be
    attached to pixels that were never generated by this task.
    """

    projections = state.get("projections")
    if not isinstance(projections, dict):
        return ["执行状态缺少 projections，无法核对文件身份。"]
    conflicts: list[str] = []
    for path_key, hash_key, label in (
        ("task_file", "task_sha256", "任务文件"),
        ("preflight_file", "preflight_sha256", "预检文件"),
        ("output_path", "output_sha256", "模型原图"),
        ("review_file", "review_sha256", "审核文件"),
    ):
        raw_path = projections.get(path_key)
        expected = projections.get(hash_key)
        # v1 historical states may predate one of the hash projections.  Keep
        # those files readable; once a hash key is present, however, a missing
        # value is an explicit (and auditable) absence rather than an old
        # schema omission.
        if hash_key not in projections:
            continue
        if raw_path is None or raw_path == "":
            if expected is not None:
                conflicts.append(f"执行状态 {hash_key} 有值但 {path_key} 为空")
            continue
        if not isinstance(raw_path, str) or not isinstance(expected, (str, type(None))):
            conflicts.append(f"执行状态 {path_key}/{hash_key} 格式无效")
            continue
        path = (root / Path(raw_path)).resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError:
            conflicts.append(f"执行状态 {path_key} 越出项目目录")
            continue
        if expected is None:
            # An output may legitimately be absent before GENERATION.  The
            # terminal-state pass below handles the stricter generated/reviewed
            # requirement without treating this recovery escape as global.
            continue
        if not re.fullmatch(r"[A-Fa-f0-9]{64}", expected):
            conflicts.append(f"执行状态 {hash_key} 不是有效 SHA-256")
            continue
        if not path.is_file():
            conflicts.append(f"{label} 不存在，无法核对 {hash_key}")
            continue
        try:
            actual = sha256_file(path)
        except OSError:
            conflicts.append(f"{label} 无法读取，无法核对 {hash_key}")
            continue
        if actual.upper() != expected.upper():
            conflicts.append(f"{label} 已改变，{hash_key} 与当前文件不一致")
    # A generated or reviewed state must have the evidence it claims.  The
    # explicit ``allow_unhashed_output`` escape is reserved for the narrow
    # crash window handled by static download recovery; ordinary review and
    # model-call gates stay strict and reject both missing bytes and missing
    # identity hashes.
    if not allow_unhashed_output and state.get("state") in {"GENERATED", "REVIEWED", "CLOSED"}:
        state_name = state["state"]
        for path_key, hash_key, label in (
            ("output_path", "output_sha256", "模型原图"),
            ("review_file", "review_sha256", "审核文件"),
        ):
            raw_path = projections.get(path_key)
            if not isinstance(raw_path, str) or not raw_path:
                # Historical CLOSED states may legitimately predate an
                # independent review file.  New REVIEWED states, and CLOSED
                # states that claim a review path, must retain review evidence.
                review_is_required = path_key == "review_file" and (
                    state_name == "REVIEWED" or projections.get("review_sha256") is not None
                )
                if path_key == "output_path" or review_is_required:
                    conflicts.append(f"{label} 路径缺失，不能维持 {state['state']} 状态")
                continue
            path = (root / Path(raw_path)).resolve()
            try:
                path.relative_to(root.resolve())
            except ValueError:
                continue  # Already reported above when the hash key is present.
            expected = projections.get(hash_key)
            if expected is None:
                # The review is optional for historical CLOSED records only
                # when no review path was ever bound.  Once a path is present,
                # its identity is required just like the output's.
                if path_key == "output_path" or path_key == "review_file":
                    if path.is_file():
                        conflicts.append(f"{label} 已存在但没有身份哈希，不能维持 {state['state']} 状态")
                    else:
                        conflicts.append(f"{label} 不存在，不能维持 {state['state']} 状态")
    return conflicts


def verify_task_state(
    root: Path,
    task: dict[str, Any],
    *,
    require_projection: bool = True,
    allow_unhashed_output: bool = False,
) -> dict[str, Any]:
    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少预检路径。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    declared = task.get("execution_state_file")
    if declared:
        declared_path = resolve_project_path(root, declared, "execution_state_file")
        if declared_path != state_path:
            raise ExecutionStateConflict("任务声明的 execution_state_file 不是规范派生路径。")
    if not state_path.is_file():
        raise ExecutionStateError(f"唯一执行状态文件不存在：{state_path}")
    state = load_state(state_path)
    expected_binding = task_binding(root, task, preflight)
    if state.get("binding_sha256") != binding_fingerprint(expected_binding):
        raise ExecutionStateConflict("任务稳定绑定与执行状态不一致，禁止继续。")
    if state.get("state_file") != project_relative(root, state_path):
        raise ExecutionStateConflict("执行状态 state_file 不是当前规范路径。")
    current_output = _task_path_value(root, task, "output_path", "output")
    projected_output = state.get("projections", {}).get("output_path")
    if current_output is not None and projected_output != project_relative(root, current_output):
        raise ExecutionStateConflict("任务当前输出路径与执行状态投影不一致，禁止继续。")
    hash_conflicts = _state_projection_hash_conflicts(
        root,
        state,
        allow_unhashed_output=allow_unhashed_output,
    )
    if hash_conflicts:
        raise ExecutionStateConflict("；".join(hash_conflicts))
    if require_projection:
        conflicts = _state_projection_conflicts(root, state, preflight)
        if conflicts:
            raise ExecutionStateConflict("；".join(conflicts))
    return state


def _projection_path(state: dict[str, Any], key: str) -> Path:
    raw = state.get("projections", {}).get(key)
    if not isinstance(raw, str) or not raw:
        raise ExecutionStateError(f"执行状态 projections.{key} 无效。")
    return PROJECT_ROOT / Path(raw)


def _write_projection(root: Path, state_path: Path, state: dict[str, Any], preflight_path: Path) -> None:
    path = preflight_path.resolve()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    values = _projection_values(root, state)
    for field, value in values.items():
        pattern = re.compile(rf"(?m)^{re.escape(field)}:[^\r\n]*$")
        replacement = f"{field}: {value}" if value else f"{field}:"
        if pattern.search(text):
            text = pattern.sub(replacement, text)
        else:
            text = replacement + "\n" + text
    temporary = path.with_suffix(path.suffix + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_text(text, encoding="utf-8", newline="")
    os.replace(temporary, path)


def _refresh_projection_hashes(root: Path, state: dict[str, Any], state_path: Path) -> None:
    projections = state["projections"]
    for key, hash_key in (
        ("task_file", "task_sha256"),
        ("preflight_file", "preflight_sha256"),
        ("output_path", "output_sha256"),
        ("review_file", "review_sha256"),
    ):
        raw = projections.get(key)
        if not isinstance(raw, str) or not raw:
            projections[hash_key] = None
            continue
        path = root / Path(raw)
        projections[hash_key] = sha256_file(path) if path.is_file() else None
    state["updated_at"] = now_iso()


def _append_state_event(state: dict[str, Any], *, action: str, from_state: str | None, reason: str, actor: str) -> None:
    events = state.setdefault("events", [])
    if not isinstance(events, list):
        raise ExecutionStateError("执行状态 events 必须是数组。")
    events.append(
        {
            "at": now_iso(),
            "action": action,
            "from": from_state,
            "to": state["state"],
            "reason": reason,
            "actor": actor,
            "revision": state["revision"],
        }
    )


def _persist_state(root: Path, state_path: Path, state: dict[str, Any], preflight_path: Path) -> None:
    validate_state_shape(state)
    _write_projection(root, state_path, state, preflight_path)
    _refresh_projection_hashes(root, state, state_path)
    atomic_write_json(state_path, state)
    append_json_line(root / EVENT_LOG_RELATIVE, {
        "schema": "twilight.visual-execution-event/v1",
        "state_file": project_relative(root, state_path),
        "task_id": state["binding"]["logical_task_id"],
        "revision": state["revision"],
        "event": state["events"][-1],
    })


def _initial_projection(root: Path, task: dict[str, Any], preflight: Path) -> dict[str, Any]:
    task_path = _path_from_task(task, "task_path")
    output_path = _path_from_task(task, "output_path", "output")
    review_path = _path_from_task(task, "review_file", "review_path")
    return {
        "task_file": project_relative(root, task_path) if task_path else "",
        "task_sha256": sha256_file(task_path) if task_path and task_path.is_file() else None,
        "preflight_file": project_relative(root, preflight),
        "preflight_sha256": sha256_file(preflight) if preflight.is_file() else None,
        "output_path": project_relative(root, output_path) if output_path else "",
        "output_sha256": sha256_file(output_path) if output_path and output_path.is_file() else None,
        "review_file": project_relative(root, review_path) if review_path else None,
        "review_sha256": sha256_file(review_path) if review_path and review_path.is_file() else None,
    }


def initialize_task_state(
    root: Path,
    task: dict[str, Any],
    *,
    initial_state: str = "DESIGN",
    base_state: str | None = None,
    authorization_status: str = "absent",
    authorization_evidence: str | None = None,
    user_verdict: str = "not_provided",
    user_verdict_evidence: str | None = None,
    model_review_verdict: str = "not_run",
    current_delivery_state: str = "pending",
    conflicts: list[str] | None = None,
    reason: str = "initialized from task contract",
    actor: str = "state-machine",
    overwrite: bool = False,
) -> Path:
    if initial_state not in STATES:
        raise ExecutionStateError(f"初始状态无效：{initial_state}")
    if base_state is None:
        base_state = "CLOSED" if initial_state == "RECONCILIATION_REQUIRED" else initial_state
    if base_state not in LIFECYCLE_STATES:
        raise ExecutionStateError("base_state 必须是生命周期状态。")
    if authorization_status not in AUTHORIZATION_STATUSES:
        raise ExecutionStateError("authorization_status 无效。")
    if initial_state == "READY" and (authorization_status != "confirmed" or not (authorization_evidence or "").strip()):
        raise ExecutionStateError("READY 必须同时有 confirmed 授权和授权证据。")
    if initial_state == "RECONCILIATION_REQUIRED" and not conflicts:
        raise ExecutionStateError("RECONCILIATION_REQUIRED 必须提供 conflicts。")
    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    if initial_state == "READY":
        location_issue = task_execution_location_issue(root, task)
        if location_issue:
            raise ExecutionStateError(location_issue)
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    binding = task_binding(root, task, preflight)
    state = {
        "schema": STATE_SCHEMA,
        "state_file": project_relative(root, state_path),
        "revision": 1,
        "state": initial_state,
        "base_state": base_state,
        "model_call_allowed": False,
        "model_call_in_flight": False,
        "authorization_status": authorization_status,
        "authorization_evidence": authorization_evidence or None,
        "model_review_verdict": model_review_verdict,
        "user_verdict": user_verdict,
        "user_verdict_evidence": user_verdict_evidence or None,
        "current_delivery_state": current_delivery_state,
        "attempts_completed": int(task.get("attempts_completed") or 0),
        "last_stage": "state-initialized",
        "conflicts": list(conflicts or []),
        "binding": binding,
        "binding_sha256": binding_fingerprint(binding),
        "projections": _initial_projection(root, task, preflight),
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "events": [],
    }
    state["model_call_allowed"] = model_call_allowed(state)
    validate_state_shape(state)
    _append_state_event(state, action="initialize", from_state=None, reason=reason, actor=actor)
    with file_lock(state_lock_path(state_path)):
        if state_path.exists() and not overwrite:
            raise ExecutionStateError(f"执行状态已存在，拒绝覆盖：{state_path}")
        _write_projection(root, state_path, state, preflight)
        _refresh_projection_hashes(root, state, state_path)
        atomic_write_json(state_path, state)
        append_json_line(root / EVENT_LOG_RELATIVE, {
            "schema": "twilight.visual-execution-event/v1",
            "state_file": project_relative(root, state_path),
            "task_id": binding["logical_task_id"],
            "revision": state["revision"],
            "event": state["events"][-1],
        })
    return state_path


def transition_task_state(
    root: Path,
    task: dict[str, Any],
    target_state: str,
    *,
    reason: str,
    actor: str = "state-machine",
    authorization_status: str | None = None,
    authorization_evidence: str | None = None,
    model_review_verdict: str | None = None,
    user_verdict: str | None = None,
    user_verdict_evidence: str | None = None,
    current_delivery_state: str | None = None,
    conflicts: list[str] | None = None,
    output_path: Path | None = None,
    review_path: Path | None = None,
    resolve_reconciliation: bool = False,
) -> dict[str, Any]:
    if target_state not in STATES:
        raise ExecutionStateError(f"目标状态无效：{target_state}")
    if target_state == "READY":
        location_issue = task_execution_location_issue(root, task)
        if location_issue:
            raise ExecutionStateError(location_issue)
    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        expected_binding = task_binding(root, task, preflight)
        if state["binding_sha256"] != binding_fingerprint(expected_binding):
            raise ExecutionStateConflict("任务稳定绑定漂移，拒绝状态迁移。")
        projection_conflicts = _state_projection_conflicts(root, state, preflight)
        if projection_conflicts and state["state"] != "RECONCILIATION_REQUIRED":
            raise ExecutionStateConflict("；".join(projection_conflicts))
        current = str(state["state"])
        if state.get("model_call_in_flight", False) and target_state == "READY":
            raise ExecutionStateConflict(
                "MODEL_CALL_IN_FLIGHT=YES：上一次模型请求结果未核对，"
                "不能直接重新授权；请先用 --resolve 写入核对依据。"
            )
        if current == "RECONCILIATION_REQUIRED" and target_state != "RECONCILIATION_REQUIRED" and not resolve_reconciliation:
            raise ExecutionStateConflict("当前需要人工确认冲突后才能恢复生命周期状态。")
        if target_state not in ALLOWED_TRANSITIONS[current]:
            raise ExecutionStateError(f"非法状态迁移：{current} -> {target_state}")
        if authorization_status is not None:
            if authorization_status not in AUTHORIZATION_STATUSES:
                raise ExecutionStateError("authorization_status 无效。")
            state["authorization_status"] = authorization_status
        if authorization_evidence is not None:
            state["authorization_evidence"] = authorization_evidence.strip() or None
        if target_state == "READY":
            if state["authorization_status"] != "confirmed" or not state.get("authorization_evidence"):
                raise ExecutionStateError("READY 必须有明确的 confirmed 授权证据。")
            if conflicts:
                raise ExecutionStateError("存在 conflicts 时不能开放 READY。")
        if target_state == "DESIGN" and authorization_status is None:
            state["authorization_status"] = "absent"
            state["authorization_evidence"] = None
        if target_state == "RECONCILIATION_REQUIRED":
            state["base_state"] = current if current in LIFECYCLE_STATES else state["base_state"]
            state["authorization_status"] = "conflicted"
            state["authorization_evidence"] = None
            state["conflicts"] = list(conflicts or projection_conflicts or [reason])
        elif target_state in LIFECYCLE_STATES:
            state["base_state"] = target_state
            if resolve_reconciliation:
                state["conflicts"] = []
        if model_review_verdict is not None:
            if model_review_verdict not in MODEL_REVIEW_VERDICTS:
                raise ExecutionStateError("model_review_verdict 无效。")
            state["model_review_verdict"] = model_review_verdict
        if user_verdict is not None:
            if user_verdict not in USER_VERDICTS:
                raise ExecutionStateError("user_verdict 无效。")
            state["user_verdict"] = user_verdict
        if user_verdict_evidence is not None:
            state["user_verdict_evidence"] = user_verdict_evidence.strip() or None
        if current_delivery_state is not None:
            if current_delivery_state not in DELIVERY_STATES:
                raise ExecutionStateError("current_delivery_state 无效。")
            state["current_delivery_state"] = current_delivery_state
        if output_path is not None:
            state["projections"]["output_path"] = project_relative(root, output_path)
        if review_path is not None:
            state["projections"]["review_file"] = project_relative(root, review_path)
        # Any explicit transition closes the external-call window. A new call
        # must opt in through record_task_stage(..., model_call_in_flight=True).
        state["model_call_in_flight"] = False
        state["state"] = target_state
        state["model_call_allowed"] = model_call_allowed(state)
        state["revision"] += 1
        # READY is validated against the task's immutable ready_stage marker.
        # Keep operator prose in the event record instead of projecting it as a
        # stage that the generation client cannot recognize.
        state["last_stage"] = (
            _ready_stage_for_task(task, reason) if target_state == "READY" else reason
        )
        _append_state_event(state, action="transition", from_state=current, reason=reason, actor=actor)
        _persist_state(root, state_path, state, preflight)
        return state


def record_task_stage(
    root: Path,
    task: dict[str, Any],
    *,
    stage: str,
    attempts_completed: int | None = None,
    output_path: Path | None = None,
    action: str = "stage",
    reason: str | None = None,
    model_call_in_flight: bool | None = None,
) -> dict[str, Any]:
    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        expected_binding = task_binding(root, task, preflight)
        if state["binding_sha256"] != binding_fingerprint(expected_binding):
            raise ExecutionStateConflict("任务稳定绑定漂移，拒绝写入执行阶段。")
        if _state_projection_conflicts(root, state, preflight):
            raise ExecutionStateConflict("预检投影与状态源不一致，拒绝写入执行阶段。")
        old_state = state["state"]
        if attempts_completed is not None:
            if attempts_completed < 0 or attempts_completed > int(state["binding"]["max_generation_attempts"]):
                raise ExecutionStateError("attempts_completed 超出任务预算。")
            state["attempts_completed"] = attempts_completed
        if output_path is not None:
            state["projections"]["output_path"] = project_relative(root, output_path)
        if model_call_in_flight is not None:
            if model_call_in_flight and state["state"] != "READY":
                raise ExecutionStateError("只有 READY 状态可以标记模型调用进行中。")
            if model_call_in_flight and state.get("model_call_in_flight", False):
                raise ExecutionStateError("已有模型调用处于进行中，拒绝重复预约。")
            state["model_call_in_flight"] = model_call_in_flight
        state["last_stage"] = stage
        state["model_call_allowed"] = model_call_allowed(state)
        state["revision"] += 1
        _append_state_event(state, action=action, from_state=old_state, reason=reason or stage, actor="state-machine")
        _persist_state(root, state_path, state, preflight)
        return state


def quarantine_task_state(
    root: Path,
    task: dict[str, Any],
    *,
    reason: str,
    actor: str = "state-machine",
) -> dict[str, Any]:
    """Persist a reconciliation quarantine after a verified gate conflict."""

    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        if state["state"] == "RECONCILIATION_REQUIRED":
            return state
        current = state["state"]
        projection_conflicts = _state_projection_conflicts(root, state, preflight)
        state["state"] = "RECONCILIATION_REQUIRED"
        state["base_state"] = current if current in LIFECYCLE_STATES else state["base_state"]
        state["authorization_status"] = "conflicted"
        state["authorization_evidence"] = None
        state["model_call_in_flight"] = False
        state["model_call_allowed"] = False
        state["conflicts"] = list(dict.fromkeys([reason, *projection_conflicts]))
        state["revision"] += 1
        state["last_stage"] = "automatic-reconciliation-quarantine"
        _append_state_event(
            state,
            action="quarantine",
            from_state=current,
            reason=reason,
            actor=actor,
        )
        _persist_state(root, state_path, state, preflight)
        return state


def assert_model_call_allowed(root: Path, task: dict[str, Any]) -> dict[str, Any]:
    try:
        state = verify_task_state(root, task, require_projection=True)
    except ExecutionStateConflict as exc:
        try:
            quarantine_task_state(
                root,
                task,
                reason=f"模型调用门禁发现状态冲突：{exc}",
                actor="model-call-gate",
            )
        except ExecutionStateError as quarantine_error:
            raise ExecutionStateConflict(
                f"模型调用门禁发现状态冲突，且无法写入隔离态：{exc}；{quarantine_error}"
            ) from quarantine_error
        raise
    stale_issue = ready_state_issue(root, task, state)
    if stale_issue:
        raise ExecutionStateError(stale_issue)
    if not model_call_allowed(state):
        raise ExecutionStateError(
            f"模型调用被状态机拒绝：state={state['state']}，authorization_status={state['authorization_status']}，"
            f"conflicts={state['conflicts']}"
        )
    if state["model_review_verdict"] != "not_run" or state["user_verdict"] != "not_provided":
        raise ExecutionStateError("已有审核或用户裁决的任务不能复用 READY 门禁。")
    return state


def refresh_task_projection(
    root: Path,
    task: dict[str, Any],
    *,
    output_path: Path | None = None,
    review_path: Path | None = None,
    reason: str = "refresh current task and evidence hashes",
) -> dict[str, Any]:
    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        expected_binding = task_binding(root, task, preflight)
        if state["binding_sha256"] != binding_fingerprint(expected_binding):
            raise ExecutionStateConflict("任务稳定绑定漂移，不能刷新状态投影。")
        if output_path is not None:
            state["projections"]["output_path"] = project_relative(root, output_path)
        if review_path is not None:
            state["projections"]["review_file"] = project_relative(root, review_path)
        state["revision"] += 1
        # Refresh is an audit/projection operation.  It must not replace the
        # lifecycle stage used by the external-call gate; the event keeps the
        # refresh reason for auditability.
        _append_state_event(
            state,
            action="refresh-projection",
            from_state=state["state"],
            reason=reason,
            actor="state-machine",
        )
        _persist_state(root, state_path, state, preflight)
        return state


def repair_budget_binding(
    root: Path,
    task: dict[str, Any],
    *,
    reason: str,
    actor: str = "budget-binding-repair",
) -> dict[str, Any]:
    """Apply only a declared budget-extension change to an existing state.

    A task compiled before an authorized extension can retain the old
    ``max_generation_attempts`` in its canonical binding.  This narrow repair
    keeps the lifecycle and evidence untouched while projecting the larger
    immutable ceiling.  Any other binding drift remains a hard conflict.
    """

    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少预检路径。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        if state.get("model_call_in_flight", False):
            raise ExecutionStateConflict("MODEL_CALL_IN_FLIGHT=YES：不能修复预算绑定。")
        expected_binding = task_binding(root, task, preflight)
        stored_binding = state.get("binding")
        if not isinstance(stored_binding, dict):
            raise ExecutionStateError("执行状态 binding 格式无效。")
        differing = {
            key
            for key in set(stored_binding) | set(expected_binding)
            if stored_binding.get(key) != expected_binding.get(key)
        }
        if not differing:
            return state
        if differing != {"max_generation_attempts"}:
            raise ExecutionStateConflict(
                "任务绑定漂移不只涉及 max_generation_attempts，不能自动修复。"
            )
        old_limit = stored_binding.get("max_generation_attempts")
        new_limit = expected_binding.get("max_generation_attempts")
        if (
            isinstance(old_limit, bool)
            or not isinstance(old_limit, int)
            or isinstance(new_limit, bool)
            or not isinstance(new_limit, int)
            or new_limit <= old_limit
        ):
            raise ExecutionStateConflict("预算绑定只能向上同步有效的追加额度。")
        extension = task.get("budget_extension")
        if not isinstance(extension, dict) or extension.get("new_maximum") != new_limit:
            raise ExecutionStateConflict("缺少与新预算上限匹配的用户授权扩展。")
        if state.get("attempts_completed", 0) > new_limit:
            raise ExecutionStateConflict("已有生成尝试数超过追加后的预算上限。")
        old_state = state["state"]
        state["binding"] = expected_binding
        state["binding_sha256"] = binding_fingerprint(expected_binding)
        state["model_call_allowed"] = model_call_allowed(state)
        state["revision"] += 1
        state["last_stage"] = "budget-binding-repaired"
        _append_state_event(
            state,
            action="repair-budget-binding",
            from_state=old_state,
            reason=reason,
            actor=actor,
        )
        _persist_state(root, state_path, state, preflight)
        return state


def rebind_reconciliation_state(
    root: Path,
    task: dict[str, Any],
    *,
    reason: str,
    actor: str = "state-machine",
) -> dict[str, Any]:
    """Refresh a conflicted state's task binding without opening execution."""

    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        if state["state"] != "RECONCILIATION_REQUIRED":
            raise ExecutionStateError("只有 RECONCILIATION_REQUIRED 状态允许重绑定。")
        expected_binding = task_binding(root, task, preflight)
        if state["binding_sha256"] == binding_fingerprint(expected_binding):
            return state
        state["binding"] = expected_binding
        state["binding_sha256"] = binding_fingerprint(expected_binding)
        state["revision"] += 1
        state["last_stage"] = "binding-reconciled"
        _append_state_event(
            state,
            action="rebind",
            from_state=state["state"],
            reason=reason,
            actor=actor,
        )
        _persist_state(root, state_path, state, preflight)
        return state


def repair_protocol_binding(
    root: Path,
    task: dict[str, Any],
    *,
    reason: str,
    actor: str = "reconciliation-repair",
) -> dict[str, Any]:
    """Repair protocol artifact hashes without reopening a completed task.

    This is intentionally narrower than reconciliation rebind: only the
    protocol_files portion may change, so a prompt, output, reference, or
    scope drift is still rejected by the normal state gate.
    """

    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        if state["state"] == "RECONCILIATION_REQUIRED":
            raise ExecutionStateError("当前已处于 RECONCILIATION_REQUIRED，请使用 --rebind。")
        if state.get("model_call_in_flight", False):
            raise ExecutionStateConflict("MODEL_CALL_IN_FLIGHT=YES：不能修复协议绑定。")
        expected_binding = task_binding(root, task, preflight)
        if state["binding_sha256"] == binding_fingerprint(expected_binding):
            return state
        stored_without_protocol = {
            key: value for key, value in state["binding"].items() if key != "protocol_files"
        }
        expected_without_protocol = {
            key: value for key, value in expected_binding.items() if key != "protocol_files"
        }
        if stored_without_protocol != expected_without_protocol:
            raise ExecutionStateConflict(
                "任务绑定漂移不只涉及 protocol_files，不能在已完成任务上自动修复。"
            )
        state["binding"] = expected_binding
        state["binding_sha256"] = binding_fingerprint(expected_binding)
        state["revision"] += 1
        state["last_stage"] = "protocol-binding-repaired"
        _append_state_event(
            state,
            action="repair-protocol-binding",
            from_state=state["state"],
            reason=reason,
            actor=actor,
        )
        _persist_state(root, state_path, state, preflight)
        return state


def repair_delivery_path(
    root: Path,
    task: dict[str, Any],
    *,
    output_path: Path,
    reason: str,
    actor: str = "reconciliation-repair",
) -> dict[str, Any]:
    """Sync a user-status move without reopening the execution lifecycle."""

    preflight = _path_from_task(task, "preflight", "preflight_file")
    if preflight is None:
        raise ExecutionStateError("任务缺少 preflight_file。")
    state_path = derive_execution_state_path(preflight, task.get("prompt_version"))
    output_path = output_path.resolve()
    with file_lock(state_lock_path(state_path)):
        state = load_state(state_path)
        if state["state"] == "RECONCILIATION_REQUIRED":
            raise ExecutionStateError("当前已处于 RECONCILIATION_REQUIRED，请先处理冲突。")
        if state.get("model_call_in_flight", False):
            raise ExecutionStateConflict("MODEL_CALL_IN_FLIGHT=YES：不能同步交付路径。")
        expected_output = _task_path_value(root, task, "output_path", "output")
        if expected_output != output_path:
            raise ExecutionStateConflict("任务声明的输出路径与交付路径不一致。")
        expected_binding = task_binding(root, task, preflight)
        stored_without_delivery = {
            key: value for key, value in state["binding"].items() if key != "archive_output"
        }
        expected_without_delivery = {
            key: value for key, value in expected_binding.items() if key != "archive_output"
        }
        if stored_without_delivery != expected_without_delivery:
            raise ExecutionStateConflict(
                "任务绑定漂移不只涉及 archive_output，不能在已完成任务上自动修复。"
            )
        projected_output = state.get("projections", {}).get("output_path")
        expected_output_relative = project_relative(root, output_path)
        if state["binding_sha256"] == binding_fingerprint(expected_binding) and projected_output == expected_output_relative:
            return state
        state["binding"] = expected_binding
        state["binding_sha256"] = binding_fingerprint(expected_binding)
        state["projections"]["output_path"] = expected_output_relative
        state["revision"] += 1
        state["last_stage"] = "delivery-path-repaired"
        _append_state_event(
            state,
            action="repair-delivery-path",
            from_state=state["state"],
            reason=reason,
            actor=actor,
        )
        _persist_state(root, state_path, state, preflight)
        return state


def _task_from_path(root: Path, path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ExecutionStateError(f"无法读取任务 JSON：{path}") from exc
    if not isinstance(value, dict):
        raise ExecutionStateError("任务 JSON 顶层必须是对象。")
    value["task_path"] = path.resolve()
    for key in (
        "preflight_file",
        "prompt_file",
        "output",
        "archive_output",
        "review_file",
        "retrieval_receipt_file",
        "approved_function_card_file",
        "prompt_package_file",
        "memory_application_file",
        "task_spec_file",
        "execution_state_file",
    ):
        raw = value.get(key)
        if isinstance(raw, str) and raw:
            value[key] = (root / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    if "prompt_version" not in value:
        preflight = value.get("preflight_file")
        if isinstance(preflight, Path):
            value["prompt_version"] = extract_version(preflight)
    if isinstance(value.get("prompt_file"), Path):
        value["prompt"] = value["prompt_file"]
    if isinstance(value.get("preflight_file"), Path):
        value["preflight"] = value["preflight_file"]
    if isinstance(value.get("output"), Path):
        value["output_path"] = value["output"]
    if "references" not in value:
        value["references"] = [
            item
            for item in value.get("reference_images", value.get("input_images", []))
            if isinstance(item, (str, Path))
        ]
    if "max_generation_attempts" not in value:
        retry = value.get("retry")
        requested = retry.get("max_attempts") if isinstance(retry, dict) else 1
        value["max_generation_attempts"] = max(1, min(int(requested or 1), 3))
    return value


def cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--task", type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--scan-current",
        action="store_true",
        help="只读扫描并输出每个逻辑任务流的唯一当前状态和可执行集合。",
    )
    modes.add_argument("--initialize", action="store_true")
    modes.add_argument(
        "--initialize-conflict",
        action="store_true",
        help="以历史事实初始化 RECONCILIATION_REQUIRED；不会开放模型调用。",
    )
    modes.add_argument(
        "--rebind",
        action="store_true",
        help="只在 RECONCILIATION_REQUIRED 中刷新任务绑定，不改变授权。",
    )
    modes.add_argument(
        "--repair-binding",
        action="store_true",
        help="只修复已完成任务缺失的 protocol_files 绑定，不改变生命周期状态。",
    )
    modes.add_argument(
        "--repair-delivery-path",
        action="store_true",
        help="同步用户状态迁移后的输出路径，不改变生命周期状态。",
    )
    modes.add_argument(
        "--refresh",
        action="store_true",
        help="刷新当前预检投影和证据哈希，不改变生命周期授权。",
    )
    modes.add_argument("--authorize", action="store_true")
    modes.add_argument("--resolve", action="store_true")
    modes.add_argument(
        "--restore-base-state",
        action="store_true",
        help="在证据修复后恢复冲突前的 REVIEWED/CLOSED 生命周期状态。",
    )
    modes.add_argument("--close", action="store_true")
    parser.add_argument("--authorization-evidence")
    parser.add_argument("--output-path", type=Path)
    parser.add_argument("--resolution", help="冲突处理依据；只用于 --resolve")
    parser.add_argument(
        "--budget-outcome",
        choices=["request-failed", "downloaded"],
        help="--resolve 时同步关闭同一交付预算中的待核对请求；必须同时提供 resolution。",
    )
    parser.add_argument(
        "--budget-number",
        type=int,
        help="待核对的交付预算请求序号；省略时使用当前执行状态的 attempts_completed。",
    )
    parser.add_argument(
        "--base-state",
        choices=sorted(LIFECYCLE_STATES),
        default="CLOSED",
        help="--initialize-conflict 的冲突前生命周期状态。",
    )
    parser.add_argument(
        "--conflict",
        action="append",
        default=[],
        help="--initialize-conflict 的冲突事实；可重复传入。",
    )
    parser.add_argument(
        "--model-review-verdict",
        choices=sorted(MODEL_REVIEW_VERDICTS),
        default="not_run",
    )
    parser.add_argument(
        "--user-verdict",
        choices=sorted(USER_VERDICTS),
        default="not_provided",
    )
    parser.add_argument("--user-verdict-evidence")
    parser.add_argument(
        "--delivery-state",
        choices=sorted(DELIVERY_STATES),
        default="pending",
    )
    parser.add_argument("--reason", default="operator state transition")
    args = parser.parse_args()
    try:
        root = resolve_project_root(args.project_root)
        if args.scan_current:
            print(json.dumps({"status": "ok", "view": scan_current_task_view(root)}, ensure_ascii=False))
            return 0
        if args.task is None:
            raise ExecutionStateError("除 --scan-current 外的操作必须提供 --task。")
        task_path = resolve_project_path(root, args.task, "task", must_exist=True)
        task = _task_from_path(root, task_path)
        if args.initialize:
            state_path = initialize_task_state(root, task, reason=args.reason)
            state = load_state(state_path)
        elif args.initialize_conflict:
            state_path = initialize_task_state(
                root,
                task,
                initial_state="RECONCILIATION_REQUIRED",
                base_state=args.base_state,
                authorization_status="conflicted",
                model_review_verdict=args.model_review_verdict,
                user_verdict=args.user_verdict,
                user_verdict_evidence=args.user_verdict_evidence,
                current_delivery_state=args.delivery_state,
                conflicts=args.conflict,
                reason=args.reason,
                actor="historical-reconciliation",
            )
            state = load_state(state_path)
        elif args.rebind:
            state = rebind_reconciliation_state(
                root,
                task,
                reason=args.reason,
                actor="reconciliation-repair",
            )
        elif args.repair_binding:
            state = repair_protocol_binding(
                root,
                task,
                reason=args.reason,
                actor="reconciliation-repair",
            )
        elif args.repair_delivery_path:
            if args.output_path is None:
                raise ExecutionStateError("--repair-delivery-path 必须提供 --output-path。")
            state = repair_delivery_path(
                root,
                task,
                output_path=resolve_project_path(root, args.output_path, "output_path"),
                reason=args.reason,
                actor="reconciliation-repair",
            )
        elif args.refresh:
            state = refresh_task_projection(root, task, reason=args.reason)
        elif args.authorize:
            evidence = (args.authorization_evidence or "").strip()
            if not evidence:
                raise ExecutionStateError("--authorize 必须提供 --authorization-evidence。")
            state = transition_task_state(
                root,
                task,
                "READY",
                reason=args.reason,
                authorization_status="confirmed",
                authorization_evidence=evidence,
            )
        elif args.resolve:
            resolution = (args.resolution or "").strip()
            if not resolution:
                raise ExecutionStateError("--resolve 必须提供 --resolution。")
            if args.budget_number is not None and args.budget_number < 1:
                raise ExecutionStateError("--budget-number 必须是正整数。")
            if args.budget_outcome is not None:
                # Import lazily to avoid the budget module's dependency on this
                # state module during normal library import.
                import 视觉请求预算 as request_budget  # noqa: WPS433

                current_state = load_state(
                    derive_execution_state_path(task["preflight_file"], task.get("prompt_version"))
                )
                number = args.budget_number or int(current_state.get("attempts_completed") or 0)
                if number < 1:
                    raise ExecutionStateError("无法从当前执行状态确定待核对预算请求序号，请显式提供 --budget-number。")
                try:
                    request_budget.reconcile(
                        root / "04_制作/工具/自助生图/运行日志",
                        task,
                        number,
                        args.budget_outcome,
                        evidence=resolution,
                    )
                except request_budget.BudgetError as exc:
                    raise ExecutionStateError(str(exc)) from exc
            # A confirmed provider delivery must stay on the static recovery
            # path.  Returning it to DESIGN would reopen the model-call gate
            # and could spend another request even though the remote result is
            # already available.  A confirmed request failure may safely go
            # back to DESIGN for a remaining-budget retry.
            target_state = "GENERATED" if args.budget_outcome == "downloaded" else "DESIGN"
            transition_kwargs: dict[str, Any] = {
                "reason": resolution,
                "authorization_status": "absent",
                "resolve_reconciliation": True,
            }
            if target_state == "GENERATED":
                transition_kwargs.update(
                    model_review_verdict="not_run",
                    output_path=_task_path_value(root, task, "output_path", "output"),
                )
            state = transition_task_state(
                root,
                task,
                target_state,
                **transition_kwargs,
            )
        elif args.restore_base_state:
            current = load_state(derive_execution_state_path(task["preflight_file"], task.get("prompt_version")))
            if current["state"] != "RECONCILIATION_REQUIRED":
                raise ExecutionStateError("只有 RECONCILIATION_REQUIRED 状态允许恢复冲突前生命周期状态。")
            if current["base_state"] not in {"REVIEWED", "CLOSED"}:
                raise ExecutionStateError("只有冲突前为 REVIEWED 或 CLOSED 的任务允许直接恢复。")
            state = transition_task_state(
                root,
                task,
                current["base_state"],
                reason=args.reason,
                authorization_status="absent",
                resolve_reconciliation=True,
            )
        else:
            state = transition_task_state(
                root,
                task,
                "CLOSED",
                reason=args.reason,
                model_review_verdict=(
                    args.model_review_verdict if args.model_review_verdict != "not_run" else None
                ),
                user_verdict=(
                    args.user_verdict if args.user_verdict != "not_provided" else None
                ),
                user_verdict_evidence=args.user_verdict_evidence,
                current_delivery_state=(
                    args.delivery_state if args.delivery_state != "pending" else None
                ),
            )
        print(json.dumps({"status": "ok", "state": state}, ensure_ascii=False))
        return 0
    except (ExecutionStateError, VisualStatusError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
