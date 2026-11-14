"""整个交付目标的模型请求账本；版本、参考图和执行载体不重置预算。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from 视觉执行状态 import atomic_write_json, file_lock
from 视觉生产策略 import DEFAULT_REQUEST_LIMIT

SCHEMA = "twilight.delivery-request-budget/v1"
UNRESOLVED = {"in-flight", "remote-unknown", "result-url-received", "download-incomplete"}
# Only these outcomes are terminal for a budget record.  A non-empty but
# unknown status is still unsafe: it may be a partially written or hand-edited
# record and must not be mistaken for a completed request.
RESOLVED = {"request-failed", "downloaded", "reservation-failed", "imported-from-preflight"}
KNOWN_STATUSES = UNRESOLVED | RESOLVED
RECONCILABLE_OUTCOMES = {"request-failed", "downloaded"}
# There is no task-specific global extension ceiling. Every increase requires
# evidence and an exact count checked under the existing ledger lock.


class BudgetError(ValueError):
    pass


def identity(task: dict[str, Any]) -> str:
    value = task.get("budget_id") or task.get("logical_task_id")
    if not isinstance(value, str) or not value.strip():
        raise BudgetError("交付预算缺少稳定的 budget_id/logical_task_id。")
    normalized = re.sub(r"(?i)[._-]v\d{3,}$", "", value.strip()).strip()
    # A version-only identifier (for example ``-v001``) used to collapse to
    # the empty string and consequently made unrelated deliveries share one
    # ledger.  Never hash an empty normalized identity.
    if not normalized:
        raise BudgetError("交付预算身份去除版本号后为空；请使用稳定的任务或 budget_id。")
    return normalized


def paths(log_dir: Path, task: dict[str, Any]) -> tuple[Path, Path, Path]:
    key = hashlib.sha256(identity(task).encode("utf-8")).hexdigest().upper()
    return tuple(log_dir / f"交付预算_{key}{suffix}" for suffix in (".json", ".lock", "_运行.lock"))


def identity_binding(log_dir: Path, task: dict[str, Any]) -> tuple[Path, dict[str, str]]:
    stream = identity({"logical_task_id": task.get("logical_task_id")})
    key = hashlib.sha256(stream.encode("utf-8")).hexdigest().upper()
    return log_dir / f"交付身份_{key}.json", {"schema": "twilight.delivery-budget-binding/v1", "logical_task_id": stream, "budget_id": identity(task)}


def validate_identity(log_dir: Path, task: dict[str, Any]) -> None:
    path, expected = identity_binding(log_dir, task)
    if path.exists():
        try:
            actual = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BudgetError(f"交付身份绑定文件损坏：{path}") from exc
        if actual != expected:
            raise BudgetError("同一任务的交付预算身份已冻结；不能在下一版本更换 budget_id。")


def _registration_lock(log_dir: Path) -> Path:
    """One lock serializes the reverse budget-id ownership check."""

    return log_dir / "交付身份_注册.lock"


def _validate_budget_id_ownership(log_dir: Path, expected: dict[str, str], current: Path) -> None:
    """Reject an explicit budget id that is already owned by another stream."""

    for candidate in sorted(log_dir.glob("交付身份_*.json")):
        if candidate == current:
            continue
        try:
            binding = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BudgetError(f"交付身份绑定文件损坏：{candidate}") from exc
        if not isinstance(binding, dict):
            raise BudgetError(f"交付身份绑定文件格式损坏：{candidate}")
        if binding.get("schema") != "twilight.delivery-budget-binding/v1":
            raise BudgetError(f"交付身份绑定 schema 无效：{candidate}")
        if binding.get("budget_id") == expected["budget_id"] and binding.get("logical_task_id") != expected["logical_task_id"]:
            raise BudgetError(
                f"budget_id {expected['budget_id']!r} 已绑定另一个逻辑任务，不能跨任务共享交付预算。"
            )
    ledger_key = hashlib.sha256(expected["budget_id"].encode("utf-8")).hexdigest().upper()
    ledger_path = log_dir / f"交付预算_{ledger_key}.json"
    if ledger_path.is_file():
        ledger = _load_record(ledger_path)
        if ledger.get("schema") != SCHEMA or ledger.get("budget_id") != expected["budget_id"]:
            raise BudgetError(f"交付预算账本身份或格式损坏：{ledger_path}")
        requests = ledger.get("requests")
        if not isinstance(requests, list):
            raise BudgetError(f"交付预算账本 requests 格式损坏：{ledger_path}")
        for request in requests:
            if not isinstance(request, dict):
                raise BudgetError(f"交付预算账本请求格式损坏：{ledger_path}")
            logical = request.get("logical_task_id")
            if logical is None:
                raise BudgetError(
                    f"budget_id {expected['budget_id']!r} 已有无法确认归属的历史请求；不能跨任务复用。"
                )
            if not _record_matches_stream(request, expected["logical_task_id"]):
                raise BudgetError(
                    f"budget_id {expected['budget_id']!r} 已绑定另一个逻辑任务，不能跨任务共享交付预算。"
                )


def _stream_has_existing_ledger_history(log_dir: Path, stream: str) -> bool:
    """Detect pre-binding ledger history for a logical stream.

    The first version of the budget ledger did not write ``交付身份_*.json``.
    When such a ledger exists, accepting a newly supplied explicit ``budget_id``
    would create a second three-request allowance for the same task stream.
    The default ledger filename is already a strong binding even when old
    request rows lack ``logical_task_id``; custom ledgers are matched only by
    their durable row identity.
    """

    default_key = hashlib.sha256(stream.encode("utf-8")).hexdigest().upper()
    default_path = log_dir / f"交付预算_{default_key}.json"
    if default_path.is_file():
        ledger = _load_record(default_path)
        if ledger.get("schema") != SCHEMA or ledger.get("budget_id") != stream:
            raise BudgetError(f"交付预算账本身份或格式损坏：{default_path}")
        requests = ledger.get("requests")
        if not isinstance(requests, list):
            raise BudgetError(f"交付预算账本 requests 格式损坏：{default_path}")
        if requests:
            return True

    for candidate in sorted(log_dir.glob("交付预算_*.json")):
        if candidate == default_path:
            continue
        try:
            ledger = _load_record(candidate)
        except BudgetError:
            # An unrelated malformed ledger must not prevent every other task
            # from registering.  If it is selected as the current budget, the
            # normal path validation below will still fail closed.
            continue
        if ledger.get("schema") != SCHEMA:
            continue
        requests = ledger.get("requests")
        if not isinstance(requests, list):
            continue
        if any(isinstance(item, dict) and _record_matches_stream(item, stream) for item in requests):
            return True
    return False


def register_identity(log_dir: Path, task: dict[str, Any]) -> None:
    path, expected = identity_binding(log_dir, task)
    # The per-stream lock protects its own binding; the registration lock
    # makes the reverse ownership scan atomic across two new streams.
    with file_lock(_registration_lock(log_dir)):
        with file_lock(path.with_suffix(".lock")):
            validate_identity(log_dir, task)
            _validate_budget_id_ownership(log_dir, expected, path)
            if not path.exists():
                # An older route without a binding already owns its default budget.
                if expected["budget_id"] != expected["logical_task_id"]:
                    if _stream_has_existing_ledger_history(log_dir, expected["logical_task_id"]):
                        raise BudgetError("该任务已有历史请求，不能通过另指定 budget_id 获得新预算。")
                    for legacy in sorted(log_dir.glob("生成尝试_*.json")):
                        record = _load_record(legacy)
                        if _record_matches_stream(record, expected["logical_task_id"]):
                            raise BudgetError("该任务已有历史请求，不能通过另指定 budget_id 获得新预算。")
                atomic_write_json(path, expected)


def execution_lock(log_dir: Path, task: dict[str, Any]):
    register_identity(log_dir, task)
    return file_lock(paths(log_dir, task)[2])


def _validated_budget_extension(task: dict[str, Any], base_maximum: int) -> dict[str, Any] | None:
    """Validate an explicit, user-authorized extension without erasing history.

    The normal allowance remains 1–3 requests.  A continuation may carry a
    separately recorded extension that raises the *same* ledger's maximum;
    the extension is intentionally part of the compiled task so a version or
    budget-id rename cannot silently create a fresh allowance.
    """

    extension = task.get("budget_extension")
    if extension is None:
        return None
    if not isinstance(extension, dict):
        raise BudgetError("budget_extension 必须是对象。")
    previous_maximum = extension.get("previous_maximum")
    previous_count = extension.get("previous_request_count")
    additional = extension.get("additional_requests")
    new_maximum = extension.get("new_maximum")
    evidence = extension.get("authorization_evidence")
    if isinstance(previous_maximum, bool) or not isinstance(previous_maximum, int) or previous_maximum < base_maximum:
        raise BudgetError("budget_extension.previous_maximum 必须是有效的既有请求上限。")
    if (
        isinstance(previous_count, bool) or not isinstance(previous_count, int) or previous_count < 0
        or isinstance(additional, bool) or not isinstance(additional, int) or additional < 1
        or isinstance(new_maximum, bool) or not isinstance(new_maximum, int)
        or new_maximum <= previous_maximum
        or new_maximum != previous_count + additional
        or new_maximum <= previous_count
        or not isinstance(evidence, str) or not evidence.strip()
    ):
        raise BudgetError("budget_extension 必须包含有效的请求计数和非空授权证据。")
    return extension


def limit(task: dict[str, Any]) -> int:
    raw_budget = task.get("logical_request_budget", {})
    if raw_budget is None:
        raw_budget = {}
    if not isinstance(raw_budget, dict):
        raise BudgetError("logical_request_budget 必须是对象。")
    value = raw_budget.get("max_model_requests", task.get("max_generation_attempts", DEFAULT_REQUEST_LIMIT))
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= DEFAULT_REQUEST_LIMIT:
        raise BudgetError("同一交付目标的原始请求预算必须是 1–3。")
    extension = _validated_budget_extension(task, value)
    return int(extension["new_maximum"]) if extension is not None else value


def _load_record(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BudgetError(f"历史请求记录无法读取：{path}") from exc
    if not isinstance(value, dict):
        raise BudgetError(f"历史请求记录顶层必须是对象：{path}")
    return value


def _record_matches_stream(record: dict[str, Any], stream: str) -> bool:
    logical = record.get("logical_task_id")
    if not isinstance(logical, str) or not logical.strip():
        return False
    try:
        return identity({"logical_task_id": logical}) == stream
    except BudgetError:
        return False


def _legacy_requests(log_dir: Path, task: dict[str, Any]) -> list[dict[str, Any]]:
    """Read legacy attempt files in a stable, deduplicatable form."""

    stream = identity({"logical_task_id": task.get("logical_task_id")})
    task_identity = identity(task)
    result: list[dict[str, Any]] = []
    for legacy in sorted(log_dir.glob("生成尝试_*.json")):
        record = _load_record(legacy)
        # Match by logical stream first.  This prevents a newly supplied
        # explicit budget_id from hiding history that belongs to the same
        # logical task but was written before budget ids existed.
        try:
            record_identity = identity(record)
        except BudgetError:
            record_identity = None
        has_logical_stream = isinstance(record.get("logical_task_id"), str) and bool(
            record.get("logical_task_id", "").strip()
        )
        # Prefer an explicit logical stream whenever the legacy record has
        # one.  Falling back to budget identity is only safe for very old
        # records that predate logical_task_id; otherwise a different task
        # that happens to reuse an explicit budget id could be imported here.
        if has_logical_stream:
            if not _record_matches_stream(record, stream):
                continue
        elif record_identity != task_identity:
            continue
        attempts = record.get("attempts")
        completed = record.get("attempts_completed")
        if isinstance(completed, bool) or not isinstance(completed, int) or not isinstance(attempts, list) or len(attempts) != completed:
            raise BudgetError(f"旧请求计数损坏，不能把它当作零次：{legacy}")
        for original_number, attempt in enumerate(attempts, 1):
            if not isinstance(attempt, dict):
                raise BudgetError(f"旧请求记录损坏：{legacy}")
            declared_number = attempt.get("number")
            if declared_number is not None and (
                isinstance(declared_number, bool)
                or not isinstance(declared_number, int)
                or declared_number != original_number
            ):
                raise BudgetError(f"旧请求序号损坏，不能把它当作零次：{legacy}")
            result.append({
                **attempt,
                "legacy_file": str(legacy),
                "legacy_attempt_number": original_number,
                "generation_identity": record.get("generation_identity", ""),
            })
    return result


def _normalize_legacy_markers(requests: list[dict[str, Any]]) -> None:
    counters: dict[str, int] = {}
    for item in requests:
        legacy = item.get("legacy_file")
        if not isinstance(legacy, str):
            continue
        counters[legacy] = counters.get(legacy, 0) + 1
        item.setdefault("legacy_attempt_number", counters[legacy])


def _request_is_unresolved(item: dict[str, Any]) -> bool:
    status = item.get("status")
    return not isinstance(status, str) or not status.strip() or status not in RESOLVED


def _merge_legacy_requests(state: dict[str, Any], log_dir: Path, task: dict[str, Any]) -> None:
    requests = state.get("requests")
    if not isinstance(requests, list):
        return
    _normalize_legacy_markers([item for item in requests if isinstance(item, dict)])
    existing = {
        (item.get("legacy_file"), item.get("legacy_attempt_number"))
        for item in requests
        if isinstance(item, dict) and isinstance(item.get("legacy_file"), str)
    }
    legacy_items = _legacy_requests(log_dir, task)
    existing_generation_identities = {
        request.get("generation_identity")
        for request in requests
        if isinstance(request, dict) and isinstance(request.get("generation_identity"), str)
    }
    for item in legacy_items:
        key = (item["legacy_file"], item["legacy_attempt_number"])
        # The formal client also stores its canonical attempt state under the
        # historical ``生成尝试_*.json`` name.  Once its attempt has already
        # been reserved in the delivery ledger, importing that same attempt as
        # a late legacy record would double-count the request.  Match by the
        # stable route identity and the original attempt number; the latter is
        # cumulative across versions for a shared route file.
        # A shared logical budget may contain different route identities
        # (for example one edit and one generate).  The canonical legacy
        # filename is therefore not necessarily the route currently being
        # read.  Once a route identity is already represented in the durable
        # ledger, its legacy attempt file is only a mirror and must not be
        # imported again (the ledger number is global, while the legacy
        # attempt number is local to that route).
        already_counted = bool(
            item.get("generation_identity")
            and item.get("generation_identity") in existing_generation_identities
        )
        if key in existing or already_counted:
            continue
        item["number"] = len(requests) + 1
        requests.append(item)
        existing.add(key)
        if isinstance(item.get("generation_identity"), str):
            existing_generation_identities.add(item["generation_identity"])


def read(log_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    """Read-only, including a conservative one-time import of legacy routes."""
    validate_identity(log_dir, task)
    path, _, _ = paths(log_dir, task)
    maximum = limit(task)
    if path.exists():
        state = _load_record(path)
        if not isinstance(state, dict) or state.get("schema") != SCHEMA or state.get("budget_id") != identity(task):
            raise BudgetError("交付预算身份或格式冲突。")
        stored_maximum = state.get("maximum")
        if isinstance(stored_maximum, bool) or not isinstance(stored_maximum, int):
            raise BudgetError("交付预算 maximum 格式损坏。")
        if stored_maximum != maximum:
            raise BudgetError("同一交付目标不能通过改版本或参数改变总预算。")
        _merge_legacy_requests(state, log_dir, task)
    else:
        if task.get("budget_extension") is not None:
            raise BudgetError("预算扩展尚未登记；必须先用 ensure_extension 核对授权与既有请求。")
        requests = []
        for item in _legacy_requests(log_dir, task):
            item["number"] = len(requests) + 1
            requests.append(item)
        state = {"schema": SCHEMA, "budget_id": identity(task), "maximum": maximum, "requests": requests}
    requests = state.get("requests")
    if not isinstance(requests, list) or any(not isinstance(item, dict) for item in requests):
        raise BudgetError("交付预算 requests 格式损坏。")
    for expected_number, item in enumerate(requests, 1):
        number = item.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number != expected_number:
            raise BudgetError("交付预算请求序号不连续或类型无效。")
    _normalize_legacy_markers(requests)
    for item in requests:
        status = item.get("status")
        if _request_is_unresolved(item) and (
            not isinstance(status, str) or not status.strip()
        ):
            raise BudgetError("交付预算存在缺少 status 或 status 为空的未知请求；先核对原请求，不能继续生图。")
        if isinstance(status, str) and status.strip() and status not in KNOWN_STATUSES:
            raise BudgetError(
                f"交付预算存在未知 status={status!r}；先核对原请求，不能继续生图。"
            )
    return state


def ensure_extension(log_dir: Path, task: dict[str, Any]) -> dict[str, Any]:
    """Apply an explicit TaskSpec budget extension to the existing ledger.

    ``budget_extension`` is deliberately not folded into ``read``: reading a
    ledger must remain a read-only operation, while changing its maximum is an
    auditable mutation.  The caller supplies a compiled task whose extension
    has already passed TaskSpec validation.  We still check the durable count,
    previous maximum and unresolved statuses here so a stale or hand-edited
    extension cannot silently grant a second allowance.
    """

    extension = task.get("budget_extension")
    if extension is None:
        return read(log_dir, task)
    raw_budget = task.get("logical_request_budget", {})
    if not isinstance(raw_budget, dict):
        raise BudgetError("logical_request_budget 必须是对象。")
    base_maximum = raw_budget.get("max_model_requests", task.get("max_generation_attempts", DEFAULT_REQUEST_LIMIT))
    if isinstance(base_maximum, bool) or not isinstance(base_maximum, int) or not 1 <= base_maximum <= DEFAULT_REQUEST_LIMIT:
        raise BudgetError("扩展前的原始请求预算必须是 1–3。")
    validated = _validated_budget_extension(task, base_maximum)
    assert validated is not None
    new_maximum = int(validated["new_maximum"])
    previous_maximum = int(validated["previous_maximum"])
    previous_count = int(validated["previous_request_count"])
    register_identity(log_dir, task)
    path, lock, _ = paths(log_dir, task)
    with file_lock(lock):
        if path.exists():
            state = _load_record(path)
            if state.get("schema") != SCHEMA or state.get("budget_id") != identity(task):
                raise BudgetError("交付预算身份或格式冲突。")
            current_maximum = state.get("maximum")
            if isinstance(current_maximum, bool) or not isinstance(current_maximum, int):
                raise BudgetError("交付预算 maximum 格式损坏。")
        else:
            # Import any already-recorded legacy attempts before changing the
            # ceiling; this path does not write the base state by itself.
            base_task = dict(task)
            base_task.pop("budget_extension", None)
            state = read(log_dir, base_task)
            current_maximum = int(state["maximum"])
        requests = state.get("requests")
        if not isinstance(requests, list) or any(not isinstance(item, dict) for item in requests):
            raise BudgetError("交付预算 requests 格式损坏。")
        if current_maximum == new_maximum:
            # Idempotent re-entry after an interrupted prepare.
            if not any(all(event.get(key) == value for key, value in validated.items())
                       for event in state.get("extensions", []) if isinstance(event, dict)):
                raise BudgetError("相同额度缺少匹配的授权扩展事件；不能把不同授权当作幂等重放。")
            return read(log_dir, task)
        if current_maximum != previous_maximum:
            # A single logical delivery may be extended more than once.  The
            # original contract used ``previous_maximum=3`` for every
            # extension, so after the first 3→6 extension a valid 6→9
            # continuation would otherwise be rejected before it could be
            # recorded.  Permit that chained case only when the durable
            # ledger's latest extension and request count prove the exact
            # prior ceiling; never accept an arbitrary ceiling rewrite.
            extensions = state.get("extensions", [])
            latest_maximum = None
            if isinstance(extensions, list) and extensions:
                latest = extensions[-1]
                if isinstance(latest, dict) and isinstance(latest.get("new_maximum"), int):
                    latest_maximum = int(latest["new_maximum"])
            chained = (
                latest_maximum == current_maximum
                and previous_maximum == base_maximum
                and current_maximum > previous_maximum
                and previous_count == len(requests)
            )
            if not chained:
                raise BudgetError(
                    f"预算扩展前账本上限为 {previous_maximum}，实际为 {current_maximum}；拒绝覆盖。"
                )
        if len(requests) != previous_count:
            raise BudgetError(
                f"预算扩展声明已有 {previous_count} 次请求，但账本实际为 {len(requests)} 次；拒绝扩展。"
            )
        if new_maximum <= current_maximum:
            raise BudgetError("预算追加必须增加当前账本上限，不能缩减或覆盖历史授权。")
        unresolved = [item.get("number") for item in requests if _request_is_unresolved(item)]
        if unresolved:
            raise BudgetError(f"预算扩展前仍有未核对请求：{unresolved}；先完成 reconciliation。")
        state["maximum"] = new_maximum
        extensions = state.setdefault("extensions", [])
        if not isinstance(extensions, list):
            raise BudgetError("交付预算 extensions 格式损坏。")
        extensions.append({
            "previous_maximum": previous_maximum,
            "previous_request_count": previous_count,
            "additional_requests": int(validated["additional_requests"]),
            "new_maximum": new_maximum,
            "authorization_evidence": str(validated["authorization_evidence"]),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        })
        atomic_write_json(path, state)
    return read(log_dir, task)


def reserve(log_dir: Path, task: dict[str, Any], *, minimum_interval: float = 10, prior_route_state: dict[str, Any] | None = None) -> int:
    if isinstance(minimum_interval, bool) or not isinstance(minimum_interval, (int, float)) or minimum_interval < 0:
        raise BudgetError("minimum_interval 必须是非负数字。")
    register_identity(log_dir, task)
    path, lock, _ = paths(log_dir, task)
    with file_lock(lock):
        state = read(log_dir, task)
        requests = state["requests"]
        if not path.exists() and prior_route_state and not any(
            item.get("generation_identity") == task.get("generation_identity")
            for item in requests
        ):
            prior_attempts = prior_route_state.get("attempts", [])
            if not isinstance(prior_attempts, list):
                raise BudgetError("旧执行状态 attempts 格式损坏，不能把它当作零次。")
            for item in prior_attempts:
                if not isinstance(item, dict):
                    raise BudgetError("旧执行状态 attempts 含有非对象记录，不能把它当作零次。")
                requests.append({
                    **item,
                    "number": len(requests) + 1,
                    "generation_identity": task.get("generation_identity"),
                    "logical_task_id": task.get("logical_task_id"),
                })
        if any(_request_is_unresolved(item) for item in requests):
            raise BudgetError("同一交付已有未核对请求或可恢复下载；先恢复原请求，不能换版本再生图。")
        if len(requests) >= state["maximum"]:
            raise BudgetError(f"交付总预算已耗尽：{len(requests)}/{state['maximum']}；改版本、参考或载体不会重置。")
        now = datetime.now(timezone.utc)
        starts: list[datetime] = []
        for item in requests:
            raw_started = item.get("started_at")
            if not raw_started:
                continue
            if not isinstance(raw_started, str):
                raise BudgetError("交付预算 started_at 格式损坏；先核对账本。")
            try:
                parsed = datetime.fromisoformat(raw_started.replace("Z", "+00:00"))
            except ValueError as exc:
                raise BudgetError("交付预算 started_at 时间戳损坏；先核对账本。") from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise BudgetError("交付预算 started_at 必须包含时区；先核对账本。")
            starts.append(parsed.astimezone(timezone.utc))
        if starts and minimum_interval > 0:
            remaining = minimum_interval - (now - max(starts)).total_seconds()
            if remaining > 0:
                raise BudgetError(f"交付目标的相邻模型请求间隔不足，还需等待 {remaining:.1f} 秒。")
        number = len(requests) + 1
        requests.append({"number": number, "status": "in-flight", "started_at": now.isoformat(),
                         "logical_task_id": task.get("logical_task_id"), "prompt_version": task.get("prompt_version"),
                         "generation_identity": task.get("generation_identity"), "mode": task.get("mode"),
                         "output": str(task.get("output", ""))})
        atomic_write_json(path, state)
        return number


def finish(log_dir: Path, task: dict[str, Any], number: int, outcome: str) -> None:
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise BudgetError("结束请求序号必须是正整数。")
    if not isinstance(outcome, str) or not outcome.strip():
        raise BudgetError("结束请求 outcome 必须是非空字符串。")
    if outcome not in KNOWN_STATUSES:
        raise BudgetError(f"结束请求 outcome 未知：{outcome!r}。")
    path, lock, _ = paths(log_dir, task)
    with file_lock(lock):
        state = read(log_dir, task)
        matching = [item for item in state["requests"] if item["number"] == number]
        if len(matching) != 1 or matching[0].get("generation_identity") != task.get("generation_identity"):
            raise BudgetError("结束请求时交付预算记录身份不一致。")
        matching[0].update(status=outcome, finished_at=datetime.now(timezone.utc).isoformat())
        atomic_write_json(path, state)


def rollback_reservation(
    log_dir: Path,
    task: dict[str, Any],
    number: int,
    *,
    evidence: str,
    network_request_emitted: bool = False,
) -> dict[str, Any]:
    """Remove one terminal local reservation that never reached the provider.

    A failed local state write is different from a provider failure: it did not
    consume a model request.  Only the last ``reservation-failed`` row may be
    removed, and the removed row is copied into an audit event before the
    ledger is persisted so the budget cannot be silently reset.
    """

    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise BudgetError("本地预约回滚序号必须是正整数。")
    if network_request_emitted:
        raise BudgetError("只能回滚已明确确认未发出网络请求的本地预约。")
    if not isinstance(evidence, str) or not evidence.strip():
        raise BudgetError("本地预约回滚必须提供非空 evidence。")
    register_identity(log_dir, task)
    path, lock, _ = paths(log_dir, task)
    with file_lock(lock):
        state = read(log_dir, task)
        requests = state["requests"]
        matching = [item for item in requests if item.get("number") == number]
        if len(matching) != 1:
            raise BudgetError(f"找不到唯一的交付预算请求：{number}")
        request = matching[0]
        if request.get("generation_identity") != task.get("generation_identity"):
            raise BudgetError("本地预约回滚的生成身份与当前任务不一致。")
        if request.get("status") != "reservation-failed":
            raise BudgetError(
                f"请求 {number} 当前不是可回滚的 reservation-failed：{request.get('status')!r}"
            )
        if number != len(requests):
            raise BudgetError("只能回滚交付预算中最后一条本地预约。")
        removed = dict(request)
        event = {
            "at": datetime.now(timezone.utc).isoformat(),
            "action": "rollback-reservation",
            "number": number,
            "network_request_emitted": False,
            "evidence": evidence.strip(),
            "removed_request": removed,
        }
        requests.pop()
        rollbacks = state.setdefault("reservation_rollbacks", [])
        if not isinstance(rollbacks, list):
            raise BudgetError("交付预算 reservation_rollbacks 格式损坏。")
        rollbacks.append(event)
        atomic_write_json(path, state)
        return event


def reconcile(
    log_dir: Path,
    task: dict[str, Any],
    number: int,
    outcome: str,
    *,
    evidence: str,
) -> None:
    """Close an unresolved remote attempt after an explicit operator check.

    State ``--resolve`` historically changed only the lifecycle JSON, leaving
    the delivery ledger permanently blocked.  This explicit companion keeps
    the conservative budget accounting while providing an auditable way to
    record that the provider was confirmed failed or the result was delivered.
    """

    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise BudgetError("预算核对请求序号必须是正整数。")
    if outcome not in RECONCILABLE_OUTCOMES:
        raise BudgetError(
            f"预算核对结果只能是 {', '.join(sorted(RECONCILABLE_OUTCOMES))}。"
        )
    if not isinstance(evidence, str) or not evidence.strip():
        raise BudgetError("预算核对必须提供非空 evidence。")
    register_identity(log_dir, task)
    path, lock, _ = paths(log_dir, task)
    with file_lock(lock):
        state = read(log_dir, task)
        matching = [item for item in state["requests"] if item.get("number") == number]
        if len(matching) != 1:
            raise BudgetError(f"找不到唯一的交付预算请求：{number}")
        request = matching[0]
        status = request.get("status")
        if status not in UNRESOLVED:
            if status == outcome:
                return
            raise BudgetError(f"请求 {number} 当前不是待核对状态：{status!r}")
        request.update(
            status=outcome,
            finished_at=datetime.now(timezone.utc).isoformat(),
            reconciliation_evidence=evidence.strip(),
        )
        atomic_write_json(path, state)
