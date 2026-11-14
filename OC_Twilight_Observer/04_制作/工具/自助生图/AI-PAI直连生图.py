#!/usr/bin/env python3
"""Direct AI-PAI image generation/editing with recoverable static-image downloads."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
from decimal import Decimal, InvalidOperation
import os
import re
import site
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests
import urllib3
import PIL
import jsonschema
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from PIL import Image, ImageFile, UnidentifiedImageError


PROJECT_ROOT = Path(__file__).resolve().parents[3]
WORKSPACE_ROOT = PROJECT_ROOT.parent
PROJECT_PYTHON_RELATIVE_PATHS = (
    Path(".venv") / "Scripts" / "python.exe",
    Path(".venv") / "bin" / "python",
)
TASK_SCHEMA = "twilight.aipai-image-task/v1"
MANIFEST_SCHEMA = "twilight.aipai-download-recovery/v1"
REQUEST_AUDIT_SCHEMA = "twilight.aipai-request-audit/v1"
ATTEMPT_STATE_SCHEMA = "twilight.generation-attempt-state/v1"
PROTOCOL_ROOT = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产"
PROMPT_PACKAGE_SCHEMA_PATH = PROTOCOL_ROOT / "PromptPackage.schema.json"
PROVIDER_CAPABILITIES_SCHEMA_PATH = PROTOCOL_ROOT / "ProviderCapabilities.schema.json"
PROVIDER_CAPABILITY_RECORD_PATHS = {
    "ai-pai-build-42": PROTOCOL_ROOT / "ProviderCapabilities.ai-pai-build-42.json",
    "image2-4k-xingapi": PROTOCOL_ROOT / "ProviderCapabilities.image2-4k-xingapi.json",
    "boft-2k": PROTOCOL_ROOT / "ProviderCapabilities.boft-2k.json",
    "boft-4k": PROTOCOL_ROOT / "ProviderCapabilities.boft-4k.json",
}
MEMORY_APPLICATION_SCHEMA_PATH = PROTOCOL_ROOT / "MemoryApplication.schema.json"
RETRIEVAL_RECEIPT_SCHEMA_PATH = PROTOCOL_ROOT / "RetrievalReceipt.schema.json"
FRESH_CONTEXT_REVIEW_SCHEMA_PATH = PROTOCOL_ROOT / "FreshContextReview.schema.json"
IMAGE_HANDLE_SCHEMA_PATH = PROTOCOL_ROOT / "ImageHandle.schema.json"
PERSONAL_KB_REPOS_ROOT = WORKSPACE_ROOT / ".agents" / "skills" / "personal-kb" / "storage" / "repos"
CANONICAL_RETRIEVAL_RECEIPTS_PATH = PERSONAL_KB_REPOS_ROOT / "_meta" / "retrieval_receipts.jsonl"
RUNTIME_LOG_DIR = Path(__file__).resolve().parent / "运行日志"
REQUEST_RESPONSE_LOG_DIRNAME = "请求响应"
QUALITY_COST_GATE_FILENAME = "质量成本门禁.json"
BALANCE_QUERY_TIMEOUT = (10, 30)
OUTPUT_EXTENSIONS = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "WEBP": ".webp",
}
MAX_RETRIEVAL_AGE_HOURS = 168
MAX_REFERENCE_IMAGES = 1
# The current AI-PAI endpoint documents short transient outages.  The
# retry wrapper keeps the interval inside the user-authorized 5–15 second
# window; 10 seconds is the deterministic default used by the adapter gate.
MIN_GENERATION_INTERVAL_SECONDS = 10
OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PREFLIGHT_FIELDS = (
    "EXECUTION_STATE",
    "MODEL_CALL_ALLOWED",
    "RETRIEVAL_ID",
    "PREFLIGHT_PATH",
    "PREFLIGHT_OUTPUT_PATH",
    "MAX_GENERATION_ATTEMPTS",
    "GENERATION_ATTEMPTS_COMPLETED",
    "LAST_COMPLETED_STAGE",
)

VISUAL_TOOL_DIR = PROJECT_ROOT / "04_制作" / "工具"
if str(VISUAL_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_TOOL_DIR))

from 视觉生产策略 import DEFAULT_MODEL, DEFAULT_REQUEST_LIMIT

MAX_GENERATION_ATTEMPTS = DEFAULT_REQUEST_LIMIT

from 视觉状态 import (  # noqa: E402
    ACCEPTED_STATUSES,
    VisualStatusError,
    archive_asset,
    assert_unclassified_output,
    assert_usable_reference,
    change_status_path,
    classify_path,
    project_relative,
)
from 视觉依赖 import (  # noqa: E402
    DependencyProofError,
    prove_and_apply_generation_dependencies,
    validate_staged_reference,
)
from 视觉执行状态 import (  # noqa: E402
    ExecutionStateConflict,
    ExecutionStateError,
    assert_model_call_allowed as assert_canonical_model_call_allowed,
    derive_execution_state_path,
    record_task_stage,
    repair_delivery_path,
    refresh_task_projection,
    transition_task_state,
    verify_task_state,
)
from 视觉网络研究 import ResearchError, validate_task_research_gate  # noqa: E402
from 视觉任务规格 import (  # noqa: E402
    API_QUALITY_VALUES,
    DEFAULT_QUALITY_COST_THRESHOLD,
    DEFAULT_QUALITY_BAR,
    QUALITY_BAR_VALUES,
    TaskSpecError,
    WORKFLOW_IDS,
    get_quality_bar,
    get_api_quality,
    get_quality_cost_threshold,
    get_workflow_id,
    load_task_spec,
    validate_binary_check_coverage,
    validate_function_card_coverage,
    validate_route_for_provider,
)
import 视觉请求预算 as request_budget  # noqa: E402
from 图片句柄 import (  # noqa: E402
    ImageHandleError,
    build_image_handle,
    validate_image_handle as validate_registered_image_handle,
    write_image_handle,
)
from 视觉输出协议 import (  # noqa: E402
    OutputReservationError,
    reserve_output_path,
)
from 面板路线判定 import assert_model_call_allowed as assert_panel_route_model_call  # noqa: E402


class ConfigError(RuntimeError):
    """Raised before a network request when local gates are invalid."""


class TransferError(RuntimeError):
    """Raised when a remote response cannot be safely delivered."""


class RemoteUnknownError(TransferError):
    """Raised when a request may have reached the provider but its outcome is unknown."""

    def __init__(self, message: str, *, client_request_id: str, audit_persisted: bool = True) -> None:
        super().__init__(message)
        self.client_request_id = client_request_id
        self.audit_persisted = audit_persisted


class NonRetryableTransferError(TransferError):
    """Raised when retrying the same static URL cannot make the response safe."""


class DownloadFailure(TransferError):
    def __init__(self, message: str, attempts: list[dict[str, object]]) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True)
class ImageMetadata:
    format: str
    width: int
    height: int
    mode: str
    byte_count: int
    sha256: str

    def as_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "width": self.width,
            "height": self.height,
            "mode": self.mode,
            "byte_count": self.byte_count,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class ProviderCapabilities:
    """The explicit contract required by one image provider adapter."""

    provider_id: str
    model: str
    generate_endpoint: str
    edit_endpoint: str
    max_reference_images: int
    documented_max_reference_images: int | None
    observed_request_accepted_max_reference_images: int
    stable_production_max_reference_images: int
    multi_reference_probe_attempts: int
    multi_reference_probe_successes: int
    reference_production_adoption: str
    reference_field: str
    reference_encoding: str
    success_status_codes: tuple[int, ...]
    response_mode: str
    supports_async: bool
    polling_endpoint: str | None
    supports_webhook: bool
    supports_mask: bool
    mask_field: str | None
    supports_result_lookup: bool
    result_lookup_endpoint: str | None
    supports_idempotency_key: bool
    idempotency_header: str | None
    revised_prompt_path: str | None
    requested_size_control: str
    actual_size_source: str
    drift_detection: str
    edit_max_reference_images: int
    edit_documented_max_reference_images: int | None
    edit_observed_request_accepted_max_reference_images: int
    edit_stable_production_max_reference_images: int
    edit_reference_field: str
    edit_reference_encoding: str
    edit_content_type: str
    edit_max_image_bytes: int
    record_path: str
    record_sha256: str
    request_fixed_fields: tuple[tuple[str, str], ...] = ()
    supported_modes: tuple[str, ...] = ("generate", "edit")
    manual_only: bool = False
    quality_field: str | None = None
    generate_quality_values: tuple[str, ...] = ()
    edit_quality_values: tuple[str, ...] = ()
    balance_endpoint: str | None = "/balance"


def _enum_value(value: object, allowed: set[str] | frozenset[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ConfigError(f"{label} 无效：{value!r}")
    return value


def resolve_visual_workflow(
    raw_task: dict[str, Any],
    prompt_package: dict[str, Any],
    task_spec: dict[str, Any] | None,
    mode: str,
) -> tuple[str, str]:
    """Resolve task type, acceptance level, and their cross-file agreement.

    ``workflow_id`` describes the user task. ``mode`` remains the API operation
    and is intentionally kept separate so a task can use generate or edit
    without inventing names such as "original generation" as routes.
    """

    workflow_values: list[tuple[str, str]] = []
    for label, container in (
        ("任务", raw_task),
        ("PromptPackage", prompt_package),
        ("TaskSpec", task_spec),
    ):
        if not isinstance(container, dict) or container.get("workflow_id") is None:
            continue
        workflow_values.append(
            (label, _enum_value(container.get("workflow_id"), WORKFLOW_IDS, f"{label}.workflow_id"))
        )
    distinct_workflows = {value for _, value in workflow_values}
    if len(distinct_workflows) > 1:
        raise ConfigError("任务、PromptPackage 和 TaskSpec 的 workflow_id 不一致。")
    workflow_id = next(iter(distinct_workflows), "edit-existing" if mode == "edit" else "new-canvas")

    quality_values: list[tuple[str, str]] = []
    for label, container in (
        ("任务", raw_task),
        ("PromptPackage", prompt_package),
        ("TaskSpec", task_spec),
    ):
        if not isinstance(container, dict) or container.get("quality_bar") is None:
            continue
        quality_values.append(
            (label, _enum_value(container.get("quality_bar"), QUALITY_BAR_VALUES, f"{label}.quality_bar"))
        )
    distinct_quality = {value for _, value in quality_values}
    if len(distinct_quality) > 1:
        raise ConfigError("任务、PromptPackage 和 TaskSpec 的 quality_bar 不一致。")
    quality_bar = next(iter(distinct_quality), DEFAULT_QUALITY_BAR)
    return workflow_id, quality_bar


def resolve_api_quality(
    raw_task: dict[str, Any],
    prompt_package: dict[str, Any],
    task_spec: dict[str, Any] | None,
) -> str | None:
    """Resolve the provider quality field across the compiled documents."""

    candidates: list[tuple[str, str]] = []
    raw_value = raw_task.get("quality")
    if raw_value is not None:
        candidates.append(("任务.quality", _enum_value(raw_value, API_QUALITY_VALUES, "任务.quality")))
    design_spec = prompt_package.get("design_spec") if isinstance(prompt_package, dict) else None
    package_value = design_spec.get("api_quality") if isinstance(design_spec, dict) else None
    if package_value is None and isinstance(prompt_package, dict):
        package_value = prompt_package.get("api_quality")
    if package_value is not None:
        candidates.append(("PromptPackage.api_quality", _enum_value(package_value, API_QUALITY_VALUES, "PromptPackage.api_quality")))
    if isinstance(task_spec, dict):
        spec_value = get_api_quality(task_spec)
        if spec_value is not None:
            candidates.append(("TaskSpec.production.quality", spec_value))
    values = {value for _, value in candidates}
    if len(values) > 1:
        raise ConfigError("任务、PromptPackage 和 TaskSpec 的 API quality 不一致。")
    return next(iter(values), None)


def _decimal_amount(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value).strip()) if isinstance(value, str) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not amount.is_finite():
        return None
    return amount


def normalize_quality_cost_threshold(value: object) -> Decimal:
    if value is None:
        return DEFAULT_QUALITY_COST_THRESHOLD_DECIMAL
    amount = _decimal_amount(value)
    if amount is None or amount < 0:
        raise ConfigError("quality_cost_threshold 必须是非负有限数字。")
    return amount


DEFAULT_QUALITY_COST_THRESHOLD_DECIMAL = Decimal(str(DEFAULT_QUALITY_COST_THRESHOLD))


def resolve_quality_cost_threshold(
    raw_task: dict[str, Any],
    task_spec: dict[str, Any] | None,
) -> Decimal:
    candidates: list[Decimal] = []
    if "quality_cost_threshold" in raw_task:
        candidates.append(normalize_quality_cost_threshold(raw_task.get("quality_cost_threshold")))
    if isinstance(task_spec, dict) and isinstance(task_spec.get("production"), dict):
        production = task_spec["production"]
        if "quality_cost_threshold" in production:
            candidates.append(normalize_quality_cost_threshold(production.get("quality_cost_threshold")))
    if candidates and any(value != candidates[0] for value in candidates[1:]):
        raise ConfigError("任务与 TaskSpec 的 quality_cost_threshold 不一致。")
    return candidates[0] if candidates else DEFAULT_QUALITY_COST_THRESHOLD_DECIMAL


def hard_check_ids(
    checks: list[object],
    *,
    quality_bar: str = DEFAULT_QUALITY_BAR,
) -> set[str]:
    """Return blocking checks while retaining every check for audit coverage."""

    quality_bar = _enum_value(quality_bar, QUALITY_BAR_VALUES, "quality_bar")
    result: set[str] = set()
    for item in checks:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        check_id = str(item["id"])
        if quality_bar == "strict" or item.get("severity") != "soft":
            # Missing severity is treated as hard for historical packages.
            result.add(check_id)
    return result


def _provider_quality_contract(
    raw: object,
    *,
    label: str,
    record_path: Path,
) -> tuple[str | None, tuple[str, ...]]:
    """Normalize an optional provider quality-field declaration."""

    if raw is None:
        return None, ()
    if not isinstance(raw, dict):
        raise ConfigError(f"Provider 能力档案的 {label} 必须是对象：{record_path}")
    field = raw.get("field")
    values = raw.get("values")
    if (
        not isinstance(field, str)
        or not field.strip()
        or field in {"model", "prompt", "n", "size", "response_format"}
        or not isinstance(values, list)
        or not values
        or any(not isinstance(value, str) or not value.strip() for value in values)
        or len(values) != len(set(values))
    ):
        raise ConfigError(f"Provider 能力档案的 {label} 无效：{record_path}")
    return field.strip(), tuple(str(value).strip() for value in values)


def _load_provider_capabilities() -> dict[str, ProviderCapabilities]:
    try:
        schema = json.loads(PROVIDER_CAPABILITIES_SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Provider 能力档案 schema 无法读取：{PROVIDER_CAPABILITIES_SCHEMA_PATH}") from exc
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ConfigError("Provider 能力档案 schema 无效。") from exc

    records: dict[str, ProviderCapabilities] = {}
    for expected_provider_id, record_path in PROVIDER_CAPABILITY_RECORD_PATHS.items():
        # Optional provider profiles may be absent in a checkout that only
        # enables the registered AI-PAI route.  Do not make unrelated tasks
        # fail during module import; the selected provider is validated later.
        if not record_path.is_file():
            continue
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Provider 能力档案无法读取：{record_path}") from exc
        errors = list(Draft202012Validator(schema).iter_errors(record))
        if errors:
            detail = "; ".join(error.message for error in errors[:3])
            raise ConfigError(f"Provider 能力档案无效：{record_path}：{detail}")
        if record.get("provider_id") != expected_provider_id:
            raise ConfigError(f"Provider 能力档案 ID 与文件登记不一致：{record_path}")
        operations = record["operations"]
        request = record["request"]
        async_contract = record["async"]
        mask = record["mask"]
        result_lookup = record["result_lookup"]
        idempotency = record["idempotency"]
        response = record["response"]
        output = record["output"]
        reference_limits = request["reference_limits"]
        edit_request = record["edit_request"]
        edit_reference_limits = edit_request["reference_limits"]
        generate_quality_field, generate_quality_values = _provider_quality_contract(
            request.get("quality"), label="request.quality", record_path=record_path
        )
        edit_quality_field, edit_quality_values = _provider_quality_contract(
            edit_request.get("quality"), label="edit_request.quality", record_path=record_path
        )
        if generate_quality_field and edit_quality_field and generate_quality_field != edit_quality_field:
            raise ConfigError(f"Provider 能力档案的生成/编辑 quality 字段名不一致：{record_path}")
        quality_field = generate_quality_field or edit_quality_field
        balance_endpoint = record.get("balance_endpoint", "/balance")
        if (
            balance_endpoint is not None
            and (
                not isinstance(balance_endpoint, str)
                or not balance_endpoint.startswith("/")
                or "?" in balance_endpoint
                or "#" in balance_endpoint
            )
        ):
            raise ConfigError(f"Provider 能力档案的 balance_endpoint 无效：{record_path}")
        fixed_fields_raw = request.get("fixed_fields", {})
        if not isinstance(fixed_fields_raw, dict):
            raise ConfigError(f"Provider 能力档案的 request.fixed_fields 必须是对象：{record_path}")
        fixed_fields: list[tuple[str, str]] = []
        for field, value in fixed_fields_raw.items():
            if (
                not isinstance(field, str)
                or not field.strip()
                or not isinstance(value, str)
                or not value.strip()
            ):
                raise ConfigError(f"Provider 能力档案的 request.fixed_fields 必须是非空字符串映射：{record_path}")
            if field in {"model", "prompt", "n", "size", "response_format"}:
                raise ConfigError(f"Provider 能力档案不能固定覆盖基础请求字段 {field!r}：{record_path}")
            fixed_fields.append((field, value))
        supported_modes_raw = record.get("supported_modes", ["generate", "edit"])
        if (
            not isinstance(supported_modes_raw, list)
            or not supported_modes_raw
            or any(
                not isinstance(mode, str) or mode not in {"generate", "edit"}
                for mode in supported_modes_raw
            )
            or len(supported_modes_raw) != len(set(supported_modes_raw))
        ):
            raise ConfigError(f"Provider 能力档案的 supported_modes 无效：{record_path}")
        manual_only = record.get("manual_only", False)
        if not isinstance(manual_only, bool):
            raise ConfigError(f"Provider 能力档案的 manual_only 必须是布尔值：{record_path}")
        if int(request["max_reference_images"]) != int(reference_limits["stable_production_max_reference_images"]):
            raise ConfigError(
                f"Provider 能力档案的 max_reference_images 必须等于 stable_production_max_reference_images：{record_path}"
            )
        if int(reference_limits["stable_production_max_reference_images"]) > int(
            reference_limits["observed_request_accepted_max_reference_images"]
        ):
            raise ConfigError(
                f"Provider 能力档案的稳定生产上限不能超过请求层实测接受上限：{record_path}"
            )
        documented_max = reference_limits.get("documented_max_reference_images")
        if documented_max is not None and int(reference_limits["observed_request_accepted_max_reference_images"]) > int(
            documented_max
        ):
            raise ConfigError(
                f"Provider 能力档案的请求层实测上限不能超过文档声明上限：{record_path}"
            )
        if int(edit_request["max_reference_images"]) < int(edit_reference_limits["observed_request_accepted_max_reference_images"]):
            raise ConfigError(f"编辑请求合同上限不能低于已观察接受上限：{record_path}")
        edit_documented_max = edit_reference_limits.get("documented_max_reference_images")
        if edit_documented_max is not None and int(edit_reference_limits["observed_request_accepted_max_reference_images"]) > int(edit_documented_max):
            raise ConfigError(f"编辑请求层实测上限不能超过文档声明上限：{record_path}")
        record_sha256 = hashlib.sha256(record_path.read_bytes()).hexdigest().upper()
        records[expected_provider_id] = ProviderCapabilities(
            provider_id=expected_provider_id,
            model=str(record["model"]),
            generate_endpoint=str(operations["generate"]["endpoint"]),
            edit_endpoint=str(operations["edit"]["endpoint"]),
            max_reference_images=int(request["max_reference_images"]),
            documented_max_reference_images=(
                int(documented_max) if documented_max is not None else None
            ),
            observed_request_accepted_max_reference_images=int(
                reference_limits["observed_request_accepted_max_reference_images"]
            ),
            stable_production_max_reference_images=int(reference_limits["stable_production_max_reference_images"]),
            multi_reference_probe_attempts=int(reference_limits["repeatability_trials"]["multi_reference_attempts"]),
            multi_reference_probe_successes=int(reference_limits["repeatability_trials"]["multi_reference_successes"]),
            reference_production_adoption=str(reference_limits["production_adoption"]),
            reference_field=str(request["reference_field"]),
            reference_encoding=str(request["reference_encoding"]),
            success_status_codes=tuple(int(value) for value in response["success_status_codes"]),
            response_mode=str(response["mode"]),
            supports_async=bool(async_contract["supported"]),
            polling_endpoint=async_contract.get("polling_endpoint"),
            supports_webhook=bool(async_contract["webhook"]),
            supports_mask=bool(mask["supported"]),
            mask_field=mask.get("field"),
            supports_result_lookup=bool(result_lookup["supported"]),
            result_lookup_endpoint=result_lookup.get("endpoint"),
            supports_idempotency_key=bool(idempotency["supported"]),
            idempotency_header=idempotency.get("header"),
            revised_prompt_path=response.get("revised_prompt_path"),
            requested_size_control=str(output["requested_size_control"]),
            actual_size_source=str(output["actual_size_source"]),
            drift_detection=str(output["drift_detection"]),
            edit_max_reference_images=int(edit_request["max_reference_images"]),
            edit_documented_max_reference_images=(
                int(edit_documented_max) if edit_documented_max is not None else None
            ),
            edit_observed_request_accepted_max_reference_images=int(
                edit_reference_limits["observed_request_accepted_max_reference_images"]
            ),
            edit_stable_production_max_reference_images=int(
                edit_reference_limits["stable_production_max_reference_images"]
            ),
            edit_reference_field=str(edit_request["reference_field"]),
            edit_reference_encoding=str(edit_request["reference_encoding"]),
            edit_content_type=str(edit_request["content_type"]),
            edit_max_image_bytes=int(edit_request["max_image_bytes"]),
            record_path=record_path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix(),
            record_sha256=record_sha256,
            request_fixed_fields=tuple(sorted(fixed_fields)),
            supported_modes=tuple(str(mode) for mode in supported_modes_raw),
            manual_only=manual_only,
            quality_field=quality_field,
            generate_quality_values=generate_quality_values,
            edit_quality_values=edit_quality_values,
            balance_endpoint=balance_endpoint,
        )
    return records


PROVIDER_CAPABILITIES = _load_provider_capabilities()
AI_PAI_CAPABILITIES = PROVIDER_CAPABILITIES["ai-pai-build-42"]


def project_python_candidates(root: Path = PROJECT_ROOT) -> tuple[Path, ...]:
    """Return the only supported project interpreters, without PATH lookup."""

    return tuple((root / relative).resolve() for relative in PROJECT_PYTHON_RELATIVE_PATHS)


def existing_project_python_candidates(root: Path = PROJECT_ROOT) -> tuple[Path, ...]:
    return tuple(path for path in project_python_candidates(root) if path.is_file())


# Kept as a compatibility hint for callers that displayed the old Windows path.
EXPECTED_PYTHON = next(
    iter(existing_project_python_candidates()),
    project_python_candidates()[0],
)


def provider_capabilities(provider_id: str) -> ProviderCapabilities:
    normalized = provider_id.strip()
    try:
        return PROVIDER_CAPABILITIES[normalized]
    except KeyError as exc:
        raise ConfigError(f"未登记的图像 Provider：{normalized or '<empty>'}") from exc


@dataclass(frozen=True)
class ApiConfig:
    base_url: str
    api_key: str
    provider_id: str = AI_PAI_CAPABILITIES.provider_id


@dataclass(frozen=True)
class RequestSnapshot:
    prompt_text: str
    prompt_sha256: str
    reference_bytes: tuple[bytes, ...]
    reference_sha256: tuple[str, ...]


def utc_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def atomic_write_json(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )
    os.replace(temporary, path)


def append_json_line(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def acquire_run_lock(path: Path):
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
        raise ConfigError("同一版本已有直连任务正在运行，拒绝重复外发。") from exc
    return handle


def release_run_lock(handle) -> None:
    if handle is None or handle.closed:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"无法读取 JSON：{path}：{exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"JSON 顶层必须是对象：{path}")
    return value


def load_jsonl(path: Path, label: str) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ConfigError(f"{label} 不存在：{path}")
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"无法读取 {label}：{path}：{exc}") from exc
    for line_number, raw in enumerate(lines, 1):
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{label} 第 {line_number} 行不是有效 JSON：{exc}") from exc
        if not isinstance(value, dict):
            raise ConfigError(f"{label} 第 {line_number} 行顶层必须是对象。")
        records.append(value)
    return records


def validate_json_schema(value: dict[str, Any], schema_path: Path, label: str) -> None:
    schema = load_json(schema_path)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ConfigError(f"{label} 的项目 JSON Schema 无效：{exc.message}") from exc
    errors = sorted(
        Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value),
        key=lambda item: tuple(str(part) for part in item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ConfigError(f"{label} 不符合 JSON Schema（{location}）：{error.message}")


def require_sha256_value(value: object, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Fa-f0-9]{64}", value) is None:
        raise ConfigError(f"{label} 必须是 64 位 SHA-256。")
    return value.upper()


def require_opaque_id(value: object, label: str) -> str:
    if not isinstance(value, str) or OPAQUE_ID_RE.fullmatch(value) is None:
        raise ConfigError(
            f"{label} 必须是 1–128 位 opaque ID，只能使用字母、数字、点、下划线、冒号或连字符。"
        )
    return value


def canonical_retrieval_receipt(retrieval_id: str) -> dict[str, Any]:
    normalized_id = require_opaque_id(retrieval_id, "retrieval_id")
    matches = [
        record
        for record in load_jsonl(CANONICAL_RETRIEVAL_RECEIPTS_PATH, "Personal KB canonical receipts")
        if record.get("retrieval_id") == normalized_id
    ]
    if len(matches) != 1:
        raise ConfigError(
            f"retrieval_id {normalized_id!r} 必须在 canonical receipts 中恰好出现一次，实际 {len(matches)} 次。"
        )
    validate_json_schema(matches[0], RETRIEVAL_RECEIPT_SCHEMA_PATH, "canonical RetrievalReceipt")
    return matches[0]


def validate_canonical_retrieval_receipt(receipt: dict[str, Any], retrieval_id: str) -> None:
    canonical = canonical_retrieval_receipt(retrieval_id)
    if receipt != canonical:
        raise ConfigError("项目 RetrievalReceipt 与 Personal KB canonical receipt 不完全一致。")


def _safe_kb_storage_component(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{label} 不能为空。")
    if "\\" in value or value.startswith("/") or value.endswith("/") or "//" in value:
        raise ConfigError(f"{label} 不是安全的 KB 存储路径片段：{value!r}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ConfigError(f"{label} 不能包含路径别名或越界片段：{value!r}")
    return value


def current_kb_record(repo: object, branch: object, entry_id: str) -> dict[str, Any]:
    repo_name = _safe_kb_storage_component(repo, "检索回执 repo")
    branch_name = _safe_kb_storage_component(branch, "检索回执 branch")
    normalized_entry_id = require_opaque_id(entry_id, "entry_id")
    root = PERSONAL_KB_REPOS_ROOT.resolve()
    path = (root / repo_name / branch_name / "kb.jsonl").resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ConfigError("检索回执 repo/branch 指向 Personal KB 存储目录之外。") from exc
    matches = [
        record
        for record in load_jsonl(path, "Personal KB current records")
        if record.get("id") == normalized_entry_id
    ]
    if len(matches) != 1:
        raise ConfigError(
            f"采用的 entry_id {normalized_entry_id!r} 必须在当前 kb.jsonl 中恰好出现一次，实际 {len(matches)} 次。"
        )
    record = matches[0]
    if record.get("repo") != repo_name or record.get("branch") != branch_name:
        raise ConfigError(f"当前 KB 记录 {normalized_entry_id!r} 的 repo/branch 与检索回执不一致。")
    return record


def normalized_anchors(raw: object, label: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{label} 必须是非空数组。")
    anchors: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{label} 中每个锚点都必须是非空字符串。")
        anchor = item.strip()
        if anchor in anchors:
            raise ConfigError(f"{label} 包含重复锚点：{anchor}")
        anchors.append(anchor)
    return anchors


def scope_fingerprint(anchors: list[str]) -> str:
    canonical = json.dumps(sorted(anchors), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def parse_timestamp(raw: object, label: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} 必须是带时区的 ISO 8601 时间。")
    try:
        value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConfigError(f"{label} 不是有效 ISO 8601 时间。") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise ConfigError(f"{label} 必须包含时区。")
    return value


def load_dotenv(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ConfigError(f"无法读取本地配置：{path}：{exc}") from exc
    values: dict[str, str] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ConfigError(f"{path.name} 第 {number} 行缺少等号。")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"{path.name} 第 {number} 行键名无效。")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def read_prompt_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Prompt 必须是有效 UTF-8 文件：{path}：{exc}") from exc


def resolve_project_path(raw: object, label: str, *, must_exist: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} 必须是非空路径。")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(PROJECT_ROOT)
    except ValueError as exc:
        raise ConfigError(f"{label} 必须位于项目目录内：{candidate}") from exc
    if must_exist and not candidate.is_file():
        raise ConfigError(f"{label} 不存在：{candidate}")
    return candidate


def resolve_canonical_project_path(raw: object, label: str, *, must_exist: bool = False) -> Path:
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        raise ConfigError(f"{label} 必须是规范的项目内相对路径。")
    if "\\" in raw or Path(raw).is_absolute():
        raise ConfigError(f"{label} 必须使用项目内 POSIX 相对路径，不能使用绝对路径或反斜杠。")
    path = resolve_project_path(raw, label, must_exist=must_exist)
    canonical = path.relative_to(PROJECT_ROOT).as_posix()
    if raw != canonical:
        raise ConfigError(f"{label} 含有路径别名或非规范写法，应为：{canonical}")
    return path


def validate_artifact_record(record: object, label: str) -> Path:
    if not isinstance(record, dict):
        raise ConfigError(f"{label} 必须是 artifact 对象。")
    path = resolve_canonical_project_path(record.get("path"), f"{label}.path", must_exist=True)
    expected = require_sha256_value(record.get("sha256"), f"{label}.sha256")
    actual = sha256_file(path)
    if actual != expected:
        raise ConfigError(f"{label} 的 SHA-256 与当前磁盘文件不一致：{path}")
    return path


def reject_explicitly_rejected_asset(path: Path, label: str) -> None:
    if any(part.casefold() in {"拒绝", "rejected", "拒绝"} for part in path.parts):
        raise ConfigError(f"{label} 指向明确拒绝资产，禁止发送给模型：{path}")


def validate_visual_reference(
    path: Path,
    label: str,
    *,
    require_user_acceptance: bool = False,
    require_staged_manifest: bool = False,
    allow_rejected_edit_target: bool = False,
) -> None:
    """Allow only registered accepted assets or explicitly staged input boards."""

    classification = classify_path(path)
    if classification and classification.startswith("legacy:"):
        raise ConfigError(f"{label} 仍位于旧状态目录，必须先迁移：{path}")
    rejected = any(part.casefold() in {"拒绝", "rejected"} for part in path.parts)
    if rejected and allow_rejected_edit_target:
        return
    reject_explicitly_rejected_asset(path, label)
    if classification in ACCEPTED_STATUSES:
        try:
            assert_usable_reference(
                PROJECT_ROOT,
                path,
                require_user_acceptance=require_user_acceptance,
                allow_unclassified=False,
            )
        except VisualStatusError as exc:
            raise ConfigError(f"{label} 不满足三态依赖门禁：{exc}") from exc
        return
    relative = path.resolve().relative_to(PROJECT_ROOT).as_posix()
    if relative.startswith("临时文件/") or "输入参考板" in path.parts:
        if require_staged_manifest:
            try:
                validate_staged_reference(
                    PROJECT_ROOT,
                    path,
                    require_current_sources=True,
                )
            except DependencyProofError as exc:
                raise ConfigError(f"{label} 的输入板来源依赖无效：{exc}") from exc
        return
    raise ConfigError(f"{label} 必须来自 AI同意/用户同意，或明确登记为输入参考板：{path}")


def validate_visual_status_task(task: dict[str, Any], *, allow_archived_output: bool = False) -> None:
    require_user_acceptance = task.get("require_user_acceptance") is True
    allow_rejected_reference_paths = {
        str(item) for item in task.get("allow_rejected_reference_paths", [])
        if isinstance(item, str)
    }
    reference_roles = task.get("prompt_package", {}).get("reference_roles", []) if isinstance(task.get("prompt_package"), dict) else []
    for index, reference in enumerate(task["references"]):
        role = (
            reference_roles[index].get("role")
            if isinstance(reference_roles, list) and index < len(reference_roles) and isinstance(reference_roles[index], dict)
            else None
        )
        allow_rejected_target = bool(
            task.get("allow_rejected_edit_target") is True
            and task.get("mode") == "edit"
            and role == "edit-target"
        )
        allow_rejected_reference = relative_project_path(reference) in allow_rejected_reference_paths
        validate_visual_reference(
            reference,
            f"任务 reference_images[{index}]",
            require_user_acceptance=require_user_acceptance,
            require_staged_manifest=bool(task.get("require_archive_target")),
            allow_rejected_edit_target=allow_rejected_target or allow_rejected_reference,
        )
    archive_output = task.get("archive_output_path")
    if task.get("require_archive_target"):
        if not isinstance(archive_output, Path):
            raise ConfigError("正式任务必须提供 archive_output：审核前的最终归档基准路径。")
        archived_delivery = False
        if allow_archived_output and archive_output == task.get("output_path") and archive_output.is_file():
            state_path = task.get("execution_state_path")
            if isinstance(state_path, Path) and state_path.is_file():
                state = load_json(state_path)
                archived_delivery = state.get("state") == "CLOSED" and not state.get("model_call_in_flight")
        if classify_path(archive_output) != "ai_accepted" and not (
            archived_delivery and classify_path(archive_output) in {"user_accepted", "rejected"}
        ):
            raise ConfigError("archive_output 必须位于 AI同意/，审核失败时程序才会转入拒绝/。")
        if archive_output.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise ConfigError("archive_output 必须是图片路径。")


def validate_task_spec_contract(
    raw_task: dict[str, Any],
    prompt_package: dict[str, Any],
    approved_function_card_path: Path,
) -> tuple[Path, dict[str, Any]] | None:
    """Validate the optional TaskSpec and every downstream binding.

    Historical PromptPackages remain valid without this field.  Once a
    PromptPackage declares a TaskSpec, however, the task JSON, function card,
    PromptPackage and binary checks must all point to the same immutable file.
    This prevents the same requirement from drifting independently across
    handwritten protocol files.
    """

    package_record = prompt_package.get("task_spec")
    task_declares_spec = raw_task.get("task_spec_file") is not None or raw_task.get("task_spec_sha256") is not None
    if package_record is None:
        if task_declares_spec:
            raise ConfigError("Task JSON 已声明 TaskSpec，但 PromptPackage.task_spec 缺失。")
        return None

    package_path = validate_artifact_record(package_record, "PromptPackage.task_spec")
    declared_path = resolve_canonical_project_path(
        raw_task.get("task_spec_file"),
        "task_spec_file",
        must_exist=True,
    )
    declared_sha256 = require_sha256_value(raw_task.get("task_spec_sha256"), "task_spec_sha256")
    if declared_path != package_path:
        raise ConfigError("Task JSON 与 PromptPackage 的 TaskSpec 绑定不一致。")
    if sha256_file(declared_path) != declared_sha256:
        raise ConfigError("TaskSpec SHA-256 与当前文件不一致。")

    try:
        spec, _ = load_task_spec(
            package_path,
            expected_task_id=str(prompt_package.get("task_id") or ""),
            expected_version=str(prompt_package.get("prompt_version") or ""),
            expected_sha256=declared_sha256,
            project_root=PROJECT_ROOT,
        )
        if "workflow_id" in spec:
            get_workflow_id(spec)
        if "quality_bar" in spec:
            get_quality_bar(spec)
        get_api_quality(spec)
        get_quality_cost_threshold(spec)
        validate_binary_check_coverage(spec, prompt_package.get("binary_checks"))
    except TaskSpecError as exc:
        raise ConfigError(str(exc)) from exc

    function_card = load_json(approved_function_card_path)
    card_record = function_card.get("task_spec")
    card_path = validate_artifact_record(card_record, "批准功能卡.task_spec")
    if card_path != package_path:
        raise ConfigError("批准功能卡与 PromptPackage 未绑定同一 TaskSpec。")
    try:
        validate_function_card_coverage(spec, function_card)
    except TaskSpecError as exc:
        raise ConfigError(str(exc)) from exc
    return package_path, spec


def required_scope_anchor_families(function_card: dict[str, Any]) -> dict[str, set[str]]:
    """Derive observable scope families from the approved card, without guessing fixes."""
    families: dict[str, set[str]] = {}
    requirements = function_card.get("requirements") if isinstance(function_card, dict) else None
    if isinstance(requirements, list):
        for requirement in requirements:
            if not isinstance(requirement, dict):
                continue
            identifier = str(requirement.get("id") or "").upper()
            description = str(requirement.get("description") or "").lower()
            if any(token in description for token in ("人物", "角色", "脸", "高马尾", "眼", "头身比")):
                # Stable task anchors may use the canonical English family key.
                families.setdefault("character", set()).update({"人物", "角色", "身份", "character"})
            if any(token in description for token in ("卧室", "房间", "空间", "窗", "床", "书架", "木门")):
                families.setdefault("setting", set()).update({"卧室", "空间", "地点", "场景"})
            if any(token in description for token in ("动作", "手", "手臂", "放入", "触碰", "背在")):
                families.setdefault("action", set()).update({"动作", "手", "动作连续性"})
            if identifier.startswith("FUNC-TEXT") or "对白" in description or "气泡" in description:
                families.setdefault("dialogue", set()).update({"对白", "文字", "对话"})
            if any(token in description for token in ("四格", "四个", "2x2", "panel", "整页")):
                families.setdefault("delivery", set()).update({"四格", "漫画", "页面", "panel"})
            if identifier.startswith(("FUNC-BAG", "FUNC-HINGE", "FUNC-LAYER", "FUNC-ORGANIZER", "FUNC-CAVITY", "FUNC-ZIP", "FUNC-STRAP", "FUNC-EXPLODE", "FUNC-COORD", "FUNC-APPEAR")):
                families.setdefault("object", set()).update({"书包", "物件", "关系", "结构"})

    fixed_assets = function_card.get("fixed_assets") if isinstance(function_card, dict) else None
    if isinstance(fixed_assets, list):
        for asset in fixed_assets:
            if not isinstance(asset, dict):
                continue
            path = str(asset.get("path") or "")
            identifiers = re.findall(r"[A-Z][A-Z0-9]+(?:-[A-Z0-9]+){2,}", path)
            for identifier in identifiers:
                families.setdefault("asset:" + identifier, set()).add(identifier)
            role = str(asset.get("role") or "").lower()
            if "character" in role or "person" in role:
                families.setdefault("character", set()).update({"人物", "角色", "身份"})
            if "space" in role or "location" in role:
                families.setdefault("setting", set()).update({"卧室", "空间", "地点", "场景"})
    return families


def validate_scope_anchor_coverage(function_card: dict[str, Any], anchors: list[str]) -> None:
    normalized = " ".join(str(anchor).strip().lower() for anchor in anchors if str(anchor).strip())
    missing: list[str] = []
    for family, terms in required_scope_anchor_families(function_card).items():
        if not any(term.lower() in normalized for term in terms):
            missing.append(family)
    if missing:
        raise ConfigError(
            "当前检索范围未覆盖批准功能卡的可观察范围："
            + ", ".join(missing)
            + "；必须先为缺失范围建立新的 retrieval receipt。"
        )


def approved_function_requirement_ids(path: Path) -> set[str]:
    card = load_json(path)
    requirements = card.get("requirements")
    if not isinstance(requirements, list) or not requirements:
        raise ConfigError("批准功能卡 requirements 必须是非空数组。")
    identifiers: list[str] = []
    for index, requirement in enumerate(requirements):
        if isinstance(requirement, str):
            identifier = requirement.strip()
        elif isinstance(requirement, dict):
            identifier = str(requirement.get("id") or "").strip()
        else:
            identifier = ""
        if not identifier or re.fullmatch(r"[A-Za-z0-9._-]+", identifier) is None:
            raise ConfigError(f"批准功能卡 requirements[{index}] 缺少有效 id。")
        identifiers.append(identifier)
    if len(identifiers) != len(set(identifiers)):
        raise ConfigError("批准功能卡 requirements 包含重复 id。")
    return set(identifiers)


def load_protocol_document(
    task_data: dict[str, Any],
    *,
    path_key: str,
    hash_key: str,
    schema_path: Path,
    label: str,
) -> tuple[Path, dict[str, Any]]:
    path = resolve_project_path(task_data.get(path_key), path_key, must_exist=True)
    expected = require_sha256_value(task_data.get(hash_key), hash_key)
    if sha256_file(path) != expected:
        raise ConfigError(f"{label} 文件 SHA-256 与任务不一致：{path}")
    value = load_json(path)
    validate_json_schema(value, schema_path, label)
    return path, value


def normalized_carrier_core(carrier: object, label: str) -> dict[str, object]:
    if not isinstance(carrier, dict):
        raise ConfigError(f"{label} 必须是载体对象。")
    carrier_type = carrier.get("type")
    if not isinstance(carrier_type, str) or not carrier_type:
        raise ConfigError(f"{label}.type 必须是非空字符串。")
    artifacts_raw = carrier.get("artifacts")
    if not isinstance(artifacts_raw, list) or not artifacts_raw:
        raise ConfigError(f"{label} 必须包含至少一个 artifact。")
    artifacts: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for index, record in enumerate(artifacts_raw):
        if not isinstance(record, dict):
            raise ConfigError(f"{label}.artifacts[{index}] 格式无效。")
        path = validate_artifact_record(record, f"{label}.artifacts[{index}]")
        canonical_path = relative_project_path(path)
        if canonical_path in seen_paths:
            raise ConfigError(f"{label} 包含重复 artifact 路径：{canonical_path}")
        seen_paths.add(canonical_path)
        role = record.get("role")
        if not isinstance(role, str) or not role:
            raise ConfigError(f"{label}.artifacts[{index}].role 必须是非空字符串。")
        artifacts.append(
            {
                "path": canonical_path,
                "sha256": require_sha256_value(
                    record.get("sha256"), f"{label}.artifacts[{index}].sha256"
                ),
                "role": role,
            }
        )
    return {
        "type": carrier_type,
        "artifacts": sorted(artifacts, key=lambda item: (item["role"], item["path"], item["sha256"])),
    }


def carrier_fingerprint(carrier: dict[str, Any]) -> str:
    payload = normalized_carrier_core(carrier, "执行载体")
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def carrier_strategy_fingerprint(carrier: object, label: str = "执行载体") -> str:
    """Hash the structural carrier, excluding the editable Prompt artifact.

    A longer Prompt is still bound by its content hash, but it must not count
    as a new execution route after repeated failures. Changing a reference,
    geometry, edit target, or carrier type does count as a route change.
    """
    core = normalized_carrier_core(carrier, label)
    artifacts = core.get("artifacts")
    assert isinstance(artifacts, list)
    structural_artifacts = sorted(
        (
            {"role": str(item.get("role") or ""), "sha256": str(item.get("sha256") or "")}
            for item in artifacts
            if isinstance(item, dict) and item.get("role") != "prompt"
        ),
        key=lambda item: (item["role"], item["sha256"]),
    )
    payload = {
        "type": core.get("type"),
        "artifacts": structural_artifacts,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def validate_carrier(carrier: object, label: str) -> str:
    normalized = normalized_carrier_core(carrier, label)
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()
    assert isinstance(carrier, dict)
    declared = require_sha256_value(carrier.get("fingerprint"), f"{label}.fingerprint")
    if actual != declared:
        raise ConfigError(f"{label} fingerprint 与载体类型、路径和文件哈希不一致。")
    return actual


def _artifact_identity(record: dict[str, Any]) -> tuple[str, str]:
    path = resolve_canonical_project_path(record.get("path"), "artifact.path", must_exist=True)
    return (
        relative_project_path(path),
        require_sha256_value(record.get("sha256"), "artifact.sha256"),
    )


def validate_carrier_covers_request(
    task: dict[str, Any],
    carrier: dict[str, Any],
    label: str,
) -> dict[str, object]:
    core = normalized_carrier_core(carrier, label)
    artifacts = core["artifacts"]
    assert isinstance(artifacts, list)
    expected: dict[str, str] = {
        relative_project_path(task["prompt"]): sha256_file(task["prompt"]),
    }
    for reference in task["references"]:
        path = relative_project_path(reference)
        if path in expected:
            raise ConfigError(f"实际发送输入包含重复路径：{path}")
        expected[path] = sha256_file(reference)
    actual = {
        str(record["path"]): str(record["sha256"])
        for record in artifacts
        if isinstance(record, dict)
    }
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        unrelated = sorted(set(actual) - set(expected))
        wrong_hash = sorted(
            path for path in set(expected) & set(actual) if expected[path] != actual[path]
        )
        raise ConfigError(
            f"{label} 未精确覆盖实际发送的 Prompt 和参考图："
            f"missing={missing}, unrelated={unrelated}, wrong_hash={wrong_hash}"
        )
    prompt_path = relative_project_path(task["prompt"])
    prompt_records = [
        record
        for record in artifacts
        if isinstance(record, dict) and record.get("path") == prompt_path
    ]
    if len(prompt_records) != 1 or prompt_records[0].get("role") != "prompt":
        raise ConfigError(f"{label} 必须把实际 Prompt 文件唯一标记为 prompt。")
    return core


def indexed_receipt_hits(receipt: dict[str, Any]) -> dict[str, dict[str, Any]]:
    hits_raw = receipt.get("hits")
    if not isinstance(hits_raw, list):
        raise ConfigError("检索回执 hits 格式无效。")
    hits: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(hits_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"检索回执 hits[{index}] 必须是对象。")
        entry_id = require_opaque_id(item.get("entry_id"), f"检索回执 hits[{index}].entry_id")
        if entry_id in hits:
            raise ConfigError(f"检索回执包含重复 hit entry_id：{entry_id}")
        hits[entry_id] = item
    return hits


def validate_route_progression(route: object) -> None:
    if not isinstance(route, dict):
        raise ConfigError("MemoryApplication 缺少 route_gate。")
    current = route.get("current_carrier")
    current_fingerprint = validate_carrier(current, "route_gate.current_carrier")
    previous = route.get("previous_carrier")
    previous_fingerprint = None if previous is None else validate_carrier(previous, "route_gate.previous_carrier")
    current_strategy = carrier_strategy_fingerprint(current, "route_gate.current_carrier")
    previous_strategy = (
        None if previous is None else carrier_strategy_fingerprint(previous, "route_gate.previous_carrier")
    )
    actual_changed = previous_strategy is None or previous_strategy != current_strategy
    if (route.get("carrier_changed") is True) != actual_changed:
        raise ConfigError("route_gate.carrier_changed 与前后载体 fingerprint 不一致。")
    failures = route.get("consecutive_failures")
    if isinstance(failures, bool) or not isinstance(failures, int):
        raise ConfigError("route_gate.consecutive_failures 必须是整数。")
    current_version = route.get("current_version")
    previous_version = route.get("previous_version")
    if not isinstance(current_version, str) or re.fullmatch(r"v[0-9]{3,}", current_version) is None:
        raise ConfigError("route_gate.current_version 必须是 vNNN 版本号。")
    if previous_version is not None and (
        not isinstance(previous_version, str)
        or re.fullmatch(r"v[0-9]{3,}", previous_version) is None
        or int(previous_version[1:]) >= int(current_version[1:])
    ):
        raise ConfigError("route_gate.previous_version 必须严格早于 current_version。")
    if (previous_version is None) != (previous is None):
        raise ConfigError("route_gate.previous_version 与 previous_carrier 必须同时提供或同时为空。")
    if int(current_version[1:]) > 1 and previous_version is None:
        raise ConfigError("v002 及以后版本必须提供可核验的 previous_version 和 previous_carrier。")
    version_incremented = isinstance(previous_version, str)
    if failures >= 2 and version_incremented:
        if route.get("prompt_only_allowed") is not False:
            raise ConfigError("同一失败家族连续两次后必须关闭 Prompt-only。")
        if not actual_changed:
            raise ConfigError("同一失败家族连续两次后执行载体未变化，禁止递增版本。")
        assert isinstance(current, dict)
        if current.get("type") == "prompt":
            raise ConfigError("同一失败家族连续两次后不能继续使用 prompt-only 载体。")


def _read_coordinates_key(value: object, *, required: bool, label: str) -> tuple[int, ...] | str:
    if value is None:
        if required:
            raise ConfigError(f"{label} 必须提供裁切坐标。")
        return "full"
    if not required:
        raise ConfigError(f"{label} 完整图查看的 coordinates 必须为 null。")
    if not isinstance(value, dict):
        raise ConfigError(f"{label} 坐标必须是对象或 null。")
    expected = {"x", "y", "width", "height"}
    if set(value) != expected:
        raise ConfigError(f"{label} 坐标必须且只能包含 x/y/width/height。")
    coordinates: list[int] = []
    for field in ("x", "y", "width", "height"):
        raw = value.get(field)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(f"{label}.coordinates.{field} 必须是整数。")
        if raw < 0 or (field in {"width", "height"} and raw <= 0):
            raise ConfigError(f"{label}.coordinates.{field} 超出有效范围。")
        coordinates.append(raw)
    return tuple(coordinates)


def validate_image_read_budget(review: dict[str, Any], required_check_ids: set[str]) -> None:
    """Enforce bounded, deduplicated original-image reads for v2 reviews."""

    budget = review.get("image_read_budget")
    if not isinstance(budget, dict):
        raise ConfigError("v2 fresh-context 审核必须提供 image_read_budget。")
    original = review.get("original_image")
    if not isinstance(original, dict):
        raise ConfigError("v2 fresh-context 审核缺少 original_image。")
    source_sha256 = require_sha256_value(original.get("sha256"), "fresh-context.original_image.sha256")
    budget_sha256 = require_sha256_value(budget.get("source_sha256"), "image_read_budget.source_sha256")
    if budget_sha256 != source_sha256:
        raise ConfigError("image_read_budget.source_sha256 必须绑定模型原图 SHA-256。")

    groups = (
        ("full_image_reads", False, 1),
        ("grid_crops", True, 4),
        ("micro_crops", True, 3),
    )
    seen_read_ids: set[str] = set()
    seen_keys: set[tuple[str, tuple[int, ...] | str, str]] = set()
    covered_check_ids: set[str] = set()
    for field, coordinates_required, maximum in groups:
        entries = budget.get(field)
        if not isinstance(entries, list):
            raise ConfigError(f"image_read_budget.{field} 必须是数组。")
        if field == "full_image_reads" and len(entries) != 1:
            raise ConfigError("每张模型原图只允许记录一次完整图查看。")
        if len(entries) > maximum:
            raise ConfigError(f"image_read_budget.{field} 超过上限 {maximum}。")
        for index, item in enumerate(entries):
            label = f"image_read_budget.{field}[{index}]"
            if not isinstance(item, dict):
                raise ConfigError(f"{label} 必须是对象。")
            read_id = str(item.get("read_id") or "").strip()
            if not read_id:
                raise ConfigError(f"{label}.read_id 不能为空。")
            if read_id in seen_read_ids:
                raise ConfigError(f"image_read_budget.read_id 重复：{read_id}")
            seen_read_ids.add(read_id)
            read_sha256 = require_sha256_value(item.get("source_sha256"), f"{label}.source_sha256")
            if read_sha256 != source_sha256:
                raise ConfigError(f"{label}.source_sha256 与模型原图不一致。")
            check_ids = item.get("check_ids")
            if not isinstance(check_ids, list) or not check_ids:
                raise ConfigError(f"{label}.check_ids 必须是非空数组。")
            if len(check_ids) != len(set(check_ids)):
                raise ConfigError(f"{label}.check_ids 不能重复。")
            coordinates_key = _read_coordinates_key(
                item.get("coordinates"), required=coordinates_required, label=label
            )
            for check_id in check_ids:
                if not isinstance(check_id, str) or check_id not in required_check_ids:
                    raise ConfigError(f"{label}.check_ids 含未声明的检查 ID：{check_id!r}")
                dedupe_key = (read_sha256, coordinates_key, check_id)
                if dedupe_key in seen_keys:
                    raise ConfigError(
                        "读图记录重复：同一源图 SHA、坐标和 check ID 不得重复。"
                    )
                seen_keys.add(dedupe_key)
                covered_check_ids.add(check_id)
    image_handle = budget.get("image_handle")
    if image_handle is not None:
        try:
            validate_registered_image_handle(
                image_handle,
                expected_sha256=source_sha256,
                expected_read_count=sum(
                    len(budget.get(field, []))
                    for field, _coordinates_required, _maximum in groups
                ),
            )
        except ImageHandleError as exc:
            raise ConfigError(f"image_read_budget.image_handle 无效：{exc}") from exc
    missing = required_check_ids - covered_check_ids
    if missing:
        raise ConfigError(f"读图记录未覆盖全部检查 ID：{sorted(missing)}")


def validate_fresh_context_review(
    review: object,
    required_check_ids: set[str],
    hard_check_ids: set[str] | None = None,
) -> str:
    """Validate every review item, blocking only failed hard checks.

    The optional third argument preserves the historical two-argument helper
    contract: old callers had no severity metadata, so every check remains
    hard for them.
    """

    if not isinstance(review, dict):
        raise ConfigError("fresh-context 审核结果必须是对象。")
    allowed_fields = {
        "schema",
        "fresh_context",
        "prompt_visible",
        "quality_bar",
        "original_image",
        "approved_function_card",
        "results",
        "verdict",
        "image_read_budget",
    }
    unexpected = set(review) - allowed_fields
    if unexpected:
        raise ConfigError(f"fresh-context 审核含有禁止输入字段：{sorted(unexpected)}")
    if review.get("schema") not in {
        "twilight.fresh-context-visual-review/v1",
        "twilight.fresh-context-visual-review/v2",
    }:
        raise ConfigError("fresh-context 审核 schema 无效。")
    if review.get("fresh_context") is not True or review.get("prompt_visible") is not False:
        raise ConfigError("独立审核 Agent 必须 fresh-context 且不可看 Prompt。")
    validate_artifact_record(review.get("original_image"), "fresh-context.original_image")
    validate_artifact_record(review.get("approved_function_card"), "fresh-context.approved_function_card")
    if review.get("schema") == "twilight.fresh-context-visual-review/v2":
        validate_image_read_budget(review, required_check_ids)
    results = review.get("results")
    if not isinstance(results, list):
        raise ConfigError("fresh-context 审核 results 格式无效。")
    for index, item in enumerate(results):
        if not isinstance(item, dict):
            raise ConfigError(f"fresh-context 审核 results[{index}] 必须是对象。")
        unexpected_result_fields = set(item) - {"check_id", "result", "visible_evidence"}
        if unexpected_result_fields:
            raise ConfigError(
                f"fresh-context 审核 results[{index}] 含有禁止字段：{sorted(unexpected_result_fields)}"
            )
        if item.get("result") not in {"pass", "fail"}:
            raise ConfigError(f"fresh-context 审核 results[{index}].result 只能是 pass/fail。")
        if not isinstance(item.get("visible_evidence"), str) or not item["visible_evidence"].strip():
            raise ConfigError(f"fresh-context 审核 results[{index}] 缺少可见像素证据。")
    ids = [str(item.get("check_id") or "") for item in results]
    if set(ids) != required_check_ids or len(ids) != len(required_check_ids):
        raise ConfigError("fresh-context 审核没有逐项覆盖批准功能卡。")
    blocking_check_ids = required_check_ids if hard_check_ids is None else set(hard_check_ids)
    if not blocking_check_ids.issubset(required_check_ids):
        raise ConfigError("fresh-context 审核 hard 检查集合超出已声明检查项。")
    failures = [
        item
        for item in results
        if isinstance(item, dict)
        and item.get("result") != "pass"
        and str(item.get("check_id") or "") in blocking_check_ids
    ]
    expected_verdict = "blocked" if failures else "passed"
    if review.get("verdict") != expected_verdict:
        raise ConfigError("fresh-context 审核 verdict 与逐项结果矛盾。")
    return expected_verdict


def validate_pre_generation_assertions(
    image_prompt: str,
    assertions: object,
    usable_entry_ids: set[str],
) -> None:
    if not isinstance(assertions, list):
        raise ConfigError("MemoryApplication.pre_generation_assertions 格式无效。")
    for index, assertion in enumerate(assertions):
        if not isinstance(assertion, dict):
            raise ConfigError(f"pre_generation_assertions[{index}] 格式无效。")
        source_entry_id = str(assertion.get("source_entry_id") or "")
        if source_entry_id not in usable_entry_ids:
            raise ConfigError(
                f"pre_generation_assertions[{index}] 引用了未采用或非 fresh 的 KB entry：{source_entry_id}"
            )
        value = str(assertion.get("value") or "")
        haystack = image_prompt if assertion.get("case_sensitive") is True else image_prompt.casefold()
        needle = value if assertion.get("case_sensitive") is True else value.casefold()
        matched = needle in haystack
        rule = assertion.get("rule")
        if rule == "forbid-literal" and matched:
            raise ConfigError(
                f"调用前断言 {assertion.get('id')} 失败：image_prompt 命中禁止字面量 {value!r}"
            )
        if rule == "require-literal" and not matched:
            raise ConfigError(
                f"调用前断言 {assertion.get('id')} 失败：image_prompt 缺少必需字面量 {value!r}"
            )


REFERENCE_RESPONSIBILITY_VALUES = {
    "identity",
    "appearance",
    "action",
    "connection",
    "spatial",
    "text",
    "geometry",
    "cross-panel-state",
}
REFERENCE_RESPONSIBILITY_DEFAULTS = {
    "identity-reference": ("identity", "appearance"),
    "object-reference": ("identity", "appearance", "geometry"),
    "action-reference": ("action",),
    "scene-reference": ("spatial",),
    "geometry-guide": ("geometry", "connection", "spatial"),
    "edit-target": ("appearance", "geometry"),
}


def reference_responsibility_model(prompt_package: dict[str, Any]) -> list[dict[str, object]]:
    """Normalize reference roles into explicit duties without changing provider input shape."""

    roles = prompt_package.get("reference_roles")
    if not isinstance(roles, list):
        raise ConfigError("PromptPackage.reference_roles 必须是数组。")
    normalized: list[dict[str, object]] = []
    for index, record in enumerate(roles):
        if not isinstance(record, dict):
            raise ConfigError(f"PromptPackage.reference_roles[{index}] 必须是对象。")
        role = record.get("role")
        defaults = REFERENCE_RESPONSIBILITY_DEFAULTS.get(str(role))
        if defaults is None:
            raise ConfigError(f"PromptPackage.reference_roles[{index}].role 无法建立职责模型：{role!r}")
        raw_responsibilities = record.get("responsibilities")
        if raw_responsibilities is None:
            responsibilities = list(defaults)
        else:
            if (
                not isinstance(raw_responsibilities, list)
                or not raw_responsibilities
                or any(not isinstance(value, str) for value in raw_responsibilities)
                or len(raw_responsibilities) != len(set(raw_responsibilities))
            ):
                raise ConfigError(
                    f"PromptPackage.reference_roles[{index}].responsibilities 必须是非空且不重复的数组。"
                )
            responsibilities = [str(value) for value in raw_responsibilities]
            unknown = sorted(set(responsibilities) - REFERENCE_RESPONSIBILITY_VALUES)
            if unknown:
                raise ConfigError(
                    f"PromptPackage.reference_roles[{index}].responsibilities 含未知职责：{unknown}"
                )
        normalized.append(
            {
                "image_id": str(record.get("image_id") or ""),
                "path": str(record.get("path") or ""),
                "role": str(role),
                "responsibilities": responsibilities,
            }
        )
    return normalized


def validate_receipt_identity(receipt: object, retrieval_id: str, repo: str, branch: str) -> None:
    if not isinstance(receipt, dict):
        raise ConfigError("检索回执必须是对象。")
    normalized_retrieval_id = require_opaque_id(retrieval_id, "任务 retrieval_id")
    if require_opaque_id(receipt.get("retrieval_id"), "检索回执 retrieval_id") != normalized_retrieval_id:
        raise ConfigError("检索回执 retrieval_id 与任务不一致。")
    if receipt.get("repo") != repo:
        raise ConfigError("检索回执 repo 与当前任务不一致。")
    if receipt.get("branch") != branch:
        raise ConfigError("检索回执 branch 与当前任务不一致。")


def validate_visual_memory_gate(
    task: dict[str, Any],
    *,
    now: datetime | None = None,
    enforce_retrieval_freshness: bool = True,
) -> None:
    current_time = now or datetime.now(timezone.utc).astimezone()
    prompt_package = task["prompt_package"]
    memory_application = task["memory_application"]
    receipt = task["retrieval_receipt"]
    current_anchors = task["current_scope_anchors"]
    current_fingerprint = scope_fingerprint(current_anchors)
    if enforce_retrieval_freshness:
        validate_scope_anchor_coverage(load_json(task["approved_function_card"]), current_anchors)

    retrieval_id = require_opaque_id(require_string(task, "retrieval_id"), "任务 retrieval_id")
    validate_receipt_identity(
        receipt,
        retrieval_id,
        require_string(task, "kb_repo"),
        require_string(task, "kb_branch"),
    )
    validate_canonical_retrieval_receipt(receipt, retrieval_id)
    hits = indexed_receipt_hits(receipt)
    receipt_anchors = set(normalized_anchors(receipt.get("scope_anchors"), "检索回执 scope_anchors"))
    missing_anchors = [anchor for anchor in current_anchors if anchor not in receipt_anchors]
    if missing_anchors:
        raise ConfigError(f"检索回执未覆盖当前 scope anchors：{missing_anchors}")
    created_at = parse_timestamp(receipt.get("created_at"), "检索回执 created_at")
    if created_at > current_time + timedelta(minutes=5):
        raise ConfigError("检索回执 created_at 晚于当前时间。")
    max_age_hours = task["retrieval_max_age_hours"]
    if enforce_retrieval_freshness and current_time - created_at > timedelta(hours=max_age_hours):
        raise ConfigError(
            f"检索回执已过期：最大 {max_age_hours} 小时，created_at={created_at.isoformat()}"
        )

    task_id = require_string(task, "logical_task_id")
    prompt_version = require_string(task, "prompt_version")
    if prompt_package.get("task_id") != task_id or memory_application.get("task_id") != task_id:
        raise ConfigError("PromptPackage / MemoryApplication 的 task_id 与任务不一致。")
    if prompt_package.get("prompt_version") != prompt_version or memory_application.get("prompt_version") != prompt_version:
        raise ConfigError("PromptPackage / MemoryApplication 的 prompt_version 与任务不一致。")
    if prompt_package.get("scope_anchors") != current_anchors:
        raise ConfigError("PromptPackage scope_anchors 与当前任务锚点不一致。")
    if str(prompt_package.get("scope_fingerprint") or "").upper() != current_fingerprint:
        raise ConfigError("PromptPackage scope_fingerprint 不是当前 anchors 的规范哈希。")

    memory_scope = memory_application.get("current_scope")
    if not isinstance(memory_scope, dict):
        raise ConfigError("MemoryApplication 缺少 current_scope。")
    if memory_scope.get("anchors") != current_anchors:
        raise ConfigError("MemoryApplication current_scope.anchors 与当前任务不一致。")
    if str(memory_scope.get("fingerprint") or "").upper() != current_fingerprint:
        raise ConfigError("MemoryApplication current_scope.fingerprint 无效。")
    scope_verified_at = parse_timestamp(memory_scope.get("verified_at"), "MemoryApplication current_scope.verified_at")
    if scope_verified_at > current_time + timedelta(minutes=5):
        raise ConfigError("MemoryApplication scope 核验时间晚于当前时间。")
    if enforce_retrieval_freshness and current_time - scope_verified_at > timedelta(hours=max_age_hours):
        raise ConfigError("MemoryApplication 当前 scope 核验已经过期。")

    receipt_link = memory_application.get("retrieval_receipt")
    if not isinstance(receipt_link, dict):
        raise ConfigError("MemoryApplication 缺少 retrieval_receipt。")
    expected_receipt = (
        relative_project_path(task["retrieval_receipt_path"]),
        sha256_file(task["retrieval_receipt_path"]),
        retrieval_id,
    )
    actual_receipt = (
        str(receipt_link.get("path") or "").replace("\\", "/"),
        str(receipt_link.get("sha256") or "").upper(),
        receipt_link.get("retrieval_id"),
    )
    if actual_receipt != expected_receipt:
        raise ConfigError("MemoryApplication 未精确绑定当前检索回执路径、哈希和 retrieval_id。")

    prompt_text = read_prompt_text(task["prompt"])
    if prompt_package.get("image_prompt") != prompt_text:
        raise ConfigError("PromptPackage.image_prompt 不是 prompt_file 的精确文本。")
    if str(prompt_package.get("image_prompt_sha256") or "").upper() != sha256_file(task["prompt"]):
        raise ConfigError("PromptPackage.image_prompt_sha256 与 prompt_file 不一致。")
    function_card = prompt_package.get("approved_function_card")
    function_card_path = validate_artifact_record(function_card, "PromptPackage.approved_function_card")
    if function_card_path != task["approved_function_card"]:
        raise ConfigError("PromptPackage 绑定的批准功能卡与任务不一致。")
    function_requirement_ids = approved_function_requirement_ids(function_card_path)

    reference_roles = prompt_package.get("reference_roles")
    if not isinstance(reference_roles, list) or len(reference_roles) != len(task["references"]):
        raise ConfigError("PromptPackage.reference_roles 必须与任务参考图一一对应。")
    for index, (record, expected_path) in enumerate(zip(reference_roles, task["references"], strict=True)):
        actual_path = validate_artifact_record(record, f"PromptPackage.reference_roles[{index}]")
        if actual_path != expected_path:
            raise ConfigError(f"PromptPackage 第 {index + 1} 张参考图顺序或路径与任务不一致。")
        expected_image_id = f"Image {index + 1}"
        if record.get("image_id") != expected_image_id:
            raise ConfigError(
                f"PromptPackage.reference_roles[{index}].image_id 必须是 {expected_image_id}。"
            )
        reject_explicitly_rejected_asset(actual_path, f"PromptPackage {expected_image_id}")
    task["reference_responsibilities"] = reference_responsibility_model(prompt_package)

    package_carrier = {
        "type": prompt_package.get("execution_carrier"),
        "artifacts": prompt_package.get("carrier_artifacts"),
    }
    package_carrier["fingerprint"] = carrier_fingerprint(package_carrier)
    validate_carrier(package_carrier, "PromptPackage.execution_carrier")
    package_carrier_core = validate_carrier_covers_request(
        task,
        package_carrier,
        "PromptPackage.execution_carrier",
    )
    blocking = [
        item.get("id")
        for item in prompt_package.get("uncertainties", [])
        if isinstance(item, dict) and item.get("blocks_generation") is True
    ]
    if blocking:
        raise ConfigError(f"PromptPackage 仍有阻塞性不确定项：{blocking}")
    checks = prompt_package.get("binary_checks")
    if not isinstance(checks, list):
        raise ConfigError("PromptPackage.binary_checks 格式无效。")
    check_ids = [str(item.get("id")) for item in checks if isinstance(item, dict)]
    if len(check_ids) != len(set(check_ids)):
        raise ConfigError("PromptPackage.binary_checks 包含重复 ID。")
    mapped_function_ids: set[str] = set()
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            continue
        mapped = check.get("function_requirement_ids")
        if not isinstance(mapped, list):
            raise ConfigError(f"PromptPackage.binary_checks[{index}] 缺少功能需求映射。")
        mapped_function_ids.update(str(value) for value in mapped)
    unknown_function_ids = sorted(mapped_function_ids - function_requirement_ids)
    missing_function_ids = sorted(function_requirement_ids - mapped_function_ids)
    if unknown_function_ids or missing_function_ids:
        raise ConfigError(
            "PromptPackage.binary_checks 必须完整且只映射批准功能卡 requirements："
            f"missing={missing_function_ids}, unknown={unknown_function_ids}"
        )

    applications = memory_application.get("applications")
    if not isinstance(applications, list):
        raise ConfigError("MemoryApplication.applications 格式无效。")
    application_ids: set[str] = set()
    usable_entry_ids: set[str] = set()
    for index, application in enumerate(applications):
        if not isinstance(application, dict):
            raise ConfigError(f"MemoryApplication.applications[{index}] 格式无效。")
        adoption = application.get("adoption")
        entry_id = require_opaque_id(
            application.get("entry_id"), f"MemoryApplication.applications[{index}].entry_id"
        )
        if entry_id in application_ids:
            raise ConfigError(f"MemoryApplication 包含重复 entry_id：{entry_id}")
        application_ids.add(entry_id)
        hit = hits.get(entry_id)
        if hit is None:
            raise ConfigError(f"MemoryApplication 引用了不在检索回执中的 entry：{entry_id}")
        if isinstance(adoption, str) and adoption.startswith("used-"):
            if application.get("hit_status") != "ready":
                raise ConfigError(f"MemoryApplication 采用的 hit 必须为 ready：{entry_id}")
            if hit.get("freshness_state") not in {"fresh", "fresh_worktree"}:
                raise ConfigError(
                    f"MemoryApplication 不能采用非 fresh 命中：{entry_id}={hit.get('freshness_state')}"
                )
            if enforce_retrieval_freshness:
                current_record = current_kb_record(receipt.get("repo"), receipt.get("branch"), entry_id)
                current_rev = current_record.get("record_rev")
                if not isinstance(current_rev, str) or not current_rev:
                    raise ConfigError(f"当前 KB 记录 {entry_id} 缺少 record_rev。")
                if hit.get("record_rev") != current_rev:
                    raise ConfigError(f"采用的 KB hit {entry_id} record_rev 已过期。")
            usable_entry_ids.add(entry_id)
        if adoption != "used-fix":
            continue
        evidence = application.get("current_evidence")
        if not isinstance(evidence, list) or not evidence:
            raise ConfigError(f"used-fix {entry_id} 缺少当前证据。")
        for evidence_index, record in enumerate(evidence):
            validate_artifact_record(record, f"used-fix {entry_id}.current_evidence[{evidence_index}]")
        before = application.get("before_artifact")
        after = application.get("after_artifact")
        validate_artifact_record(before, f"used-fix {entry_id}.before_artifact")
        validate_artifact_record(after, f"used-fix {entry_id}.after_artifact")
        assert isinstance(before, dict) and isinstance(after, dict)
        if require_sha256_value(before.get("sha256"), "before_artifact.sha256") == require_sha256_value(
            after.get("sha256"), "after_artifact.sha256"
        ):
            raise ConfigError(f"used-fix {entry_id} 的修改前后 artifact 哈希未变化。")
        application_carrier = application.get("application_carrier")
        validate_carrier(application_carrier, f"used-fix {entry_id}.application_carrier")
        assert isinstance(application_carrier, dict)
        application_carrier_core = normalized_carrier_core(
            application_carrier,
            f"used-fix {entry_id}.application_carrier",
        )
        if application_carrier_core != package_carrier_core:
            raise ConfigError(
                f"used-fix {entry_id}.application_carrier 必须等于当前 PromptPackage carrier。"
            )
        carrier_artifacts = application_carrier.get("artifacts")
        assert isinstance(carrier_artifacts, list)
        if _artifact_identity(after) not in [
            _artifact_identity(record) for record in carrier_artifacts if isinstance(record, dict)
        ]:
            raise ConfigError(f"used-fix {entry_id} 的 after_artifact 没有进入实际执行载体。")
        mapped_checks = application.get("binary_check_ids")
        if not isinstance(mapped_checks, list) or any(item not in check_ids for item in mapped_checks):
            raise ConfigError(f"used-fix {entry_id} 的生成后二元验收项没有映射到 PromptPackage。")

    if application_ids != set(hits):
        missing = sorted(set(hits) - application_ids)
        extra = sorted(application_ids - set(hits))
        raise ConfigError(
            f"MemoryApplication 必须逐项覆盖检索回执 hits：missing={missing}, extra={extra}"
        )

    validate_pre_generation_assertions(
        prompt_text,
        memory_application.get("pre_generation_assertions"),
        usable_entry_ids,
    )

    route = memory_application.get("route_gate")
    validate_route_progression(route)
    if not isinstance(route, dict):
        raise ConfigError("MemoryApplication 缺少 route_gate。")
    if route.get("current_version") != prompt_version:
        raise ConfigError("route_gate.current_version 与 PromptPackage 版本不一致。")
    current_carrier = route.get("current_carrier")
    current_carrier_fingerprint = validate_carrier(current_carrier, "route_gate.current_carrier")
    assert isinstance(current_carrier, dict)
    if current_carrier.get("type") != prompt_package.get("execution_carrier"):
        raise ConfigError("route_gate.current_carrier 类型与 PromptPackage 执行载体不一致。")
    if current_carrier_fingerprint != package_carrier["fingerprint"]:
        raise ConfigError("route_gate.current_carrier 与 PromptPackage 的载体 artifact 不一致。")
    previous_carrier = route.get("previous_carrier")
    previous_fingerprint: str | None = None
    if previous_carrier is not None:
        previous_fingerprint = validate_carrier(previous_carrier, "route_gate.previous_carrier")
    current_strategy = carrier_strategy_fingerprint(current_carrier, "route_gate.current_carrier")
    previous_strategy = (
        None
        if previous_carrier is None
        else carrier_strategy_fingerprint(previous_carrier, "route_gate.previous_carrier")
    )
    declared_changed = route.get("carrier_changed") is True
    actual_changed = previous_strategy is None or previous_strategy != current_strategy
    if declared_changed != actual_changed:
        raise ConfigError("route_gate.carrier_changed 与前后载体 fingerprint 不一致。")
    failures = route.get("consecutive_failures")
    if not isinstance(failures, int) or isinstance(failures, bool):
        raise ConfigError("route_gate.consecutive_failures 必须是整数。")
    previous_version = route.get("previous_version")
    current_version_number = int(prompt_version[1:])
    if previous_version is not None and (
        not isinstance(previous_version, str)
        or re.fullmatch(r"v[0-9]{3,}", previous_version) is None
        or int(previous_version[1:]) >= current_version_number
    ):
        raise ConfigError("route_gate.previous_version 必须严格早于当前 prompt_version。")
    if current_version_number > 1 and previous_version is None:
        raise ConfigError("v002 及以后版本必须提供 previous_version 和 previous_carrier。")
    version_incremented = isinstance(previous_version, str)
    if failures >= 2 and version_incremented:
        if route.get("prompt_only_allowed") is not False:
            raise ConfigError("同一失败家族连续两次后必须关闭 Prompt-only。")
        if not actual_changed:
            raise ConfigError("同一失败家族连续两次后执行载体未变化，禁止递增版本。")
        if current_carrier.get("type") == "prompt":
            raise ConfigError("同一失败家族连续两次后不能继续使用 prompt-only 载体。")


def validate_runtime() -> dict[str, str]:
    candidates = existing_project_python_candidates()
    if not candidates:
        rendered = "、".join(str(path) for path in project_python_candidates())
        raise ConfigError(f"项目解释器不存在；只允许以下路径：{rendered}")
    current = Path(sys.executable).resolve()
    if current not in candidates:
        rendered = "、".join(str(path) for path in candidates)
        raise ConfigError(f"必须使用项目解释器；当前为 {current}，允许路径：{rendered}")
    if site.ENABLE_USER_SITE:
        raise ConfigError("项目解释器仍启用了用户 site-packages；拒绝联网。")
    module_paths = {
        "requests": Path(requests.__file__).resolve(),
        "urllib3": Path(urllib3.__file__).resolve(),
        "Pillow": Path(Image.__file__).resolve(),
        "jsonschema": Path(jsonschema.__file__).resolve(),
    }
    for name, path in module_paths.items():
        if "AppData\\Roaming\\Python" in str(path):
            raise ConfigError(f"{name} 意外来自用户 site-packages：{path}")
    return {
        "python": str(Path(sys.executable).resolve()),
        "requests": f"{requests.__version__}|{module_paths['requests']}",
        "urllib3": f"{urllib3.__version__}|{module_paths['urllib3']}",
        "Pillow": f"{PIL.__version__}|{module_paths['Pillow']}",
        "jsonschema": str(module_paths["jsonschema"]),
    }


def unique_preflight_field(path: Path, field: str) -> str:
    text = path.read_text(encoding="utf-8")
    values = re.findall(rf"(?m)^{re.escape(field)}:[ \t]*([^\r\n]*?)[ \t]*$", text)
    if not values:
        raise ConfigError(f"预检缺少字段 {field}：{path}")
    if len(set(values)) != 1:
        raise ConfigError(f"预检字段 {field} 存在互相矛盾的重复值：{values}")
    return values[0]


def read_preflight(path: Path) -> dict[str, str]:
    return {field: unique_preflight_field(path, field) for field in PREFLIGHT_FIELDS}


def update_preflight(path: Path, updates: dict[str, str]) -> None:
    text = path.read_text(encoding="utf-8")
    for field, value in updates.items():
        pattern = re.compile(rf"(?m)^{re.escape(field)}:[^\r\n]*")
        if not pattern.search(text):
            raise ConfigError(f"预检缺少字段 {field}，不能更新。")
        text = pattern.sub(f"{field}: {value}", text)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="")
    os.replace(temporary, path)


def validate_url(
    raw: str,
    *,
    allowed_host: str | None = None,
    require_https: bool = True,
    allowed_port: int | None = None,
    required_path_prefix: str | None = None,
) -> str:
    """Validate transport-safe URL syntax without provider-host allowlisting.

    ``allowed_host`` and ``required_path_prefix`` remain accepted for backwards
    compatibility with existing task callers, but are historical observations
    only. Provider result URLs may use any HTTPS host and path.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise TransferError("图片 URL 必须是非空字符串。")
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise TransferError(f"URL 格式无效：{raw}") from exc
    expected_scheme = "https" if require_https else "http"
    if parsed.scheme.lower() != expected_scheme:
        raise TransferError(f"URL 必须使用 {expected_scheme}：{raw}")
    if not parsed.hostname:
        raise TransferError("URL 必须包含主机。")
    if parsed.username or parsed.password or parsed.fragment:
        raise TransferError("URL 不得包含用户信息或片段。")
    try:
        actual_port = parsed.port
    except ValueError as exc:
        raise TransferError(f"URL 端口格式无效：{raw}") from exc
    if allowed_port is None:
        if actual_port not in {None, 443 if require_https else 80}:
            raise TransferError(f"URL 端口必须是默认端口：{actual_port}")
    elif actual_port != allowed_port:
        raise TransferError(f"URL 端口与当前传输配置不一致：{actual_port}")
    return raw


def download_url_path_prefix(allowed_host: str) -> str:
    """Return a legacy observed path prefix; it is never used for validation."""

    if allowed_host.strip().lower().rstrip(".") == "disk.aipais.de":
        return "/"
    return "/images/"


def parse_content_length(value: str | None) -> int | None:
    if value is None:
        return None
    if not value.isdigit():
        raise TransferError(f"Content-Length 格式无效：{value!r}")
    result = int(value)
    if result < 0:
        raise TransferError("Content-Length 不能为负数。")
    return result


def parse_content_range(value: str | None) -> tuple[int, int, int]:
    if value is None:
        raise TransferError("206 响应缺少 Content-Range。")
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", value.strip())
    if not match:
        raise TransferError(f"Content-Range 格式无效：{value!r}")
    start, end, total = (int(item) for item in match.groups())
    if start > end or end >= total:
        raise TransferError(f"Content-Range 数值无效：{value!r}")
    return start, end, total


def image_signature(path: Path) -> str:
    with path.open("rb") as handle:
        head = handle.read(16)
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    raise TransferError("下载内容没有 JPEG、PNG 或 WebP 文件签名。")


def validate_image(path: Path, *, require_square: bool = True) -> ImageMetadata:
    signature = image_signature(path)
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    try:
        with Image.open(path) as image:
            detected = str(image.format or "").upper()
            image.verify()
        with Image.open(path) as image:
            image.load()
            width, height = image.size
            mode = image.mode
            detected = str(image.format or detected).upper()
    except (OSError, UnidentifiedImageError) as exc:
        raise TransferError(f"图片无法完整解码：{exc}") from exc
    if detected != signature:
        raise TransferError(f"图片签名与解码格式不一致：{signature} / {detected}")
    if width <= 0 or height <= 0:
        raise TransferError("图片尺寸无效。")
    if require_square and width != height:
        raise TransferError(f"图片不是正方形：{width}x{height}")
    return ImageMetadata(
        format=detected,
        width=width,
        height=height,
        mode=mode,
        byte_count=path.stat().st_size,
        sha256=sha256_file(path),
    )


def requested_size_requires_square(task: dict[str, Any]) -> bool:
    requested = require_string(task, "size").strip().lower()
    match = re.fullmatch(r"(\d+)x(\d+)", requested)
    if not match or match.group(1) != match.group(2):
        return False
    # AI-PAI's capability record says requested size is not guaranteed and
    # aspect-ratio drift is record-only.  Enforce square output only for a
    # provider whose contract explicitly requires it.
    provider_id = str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    capabilities = provider_capabilities(provider_id)
    return capabilities.drift_detection != "record-only"


def synchronize_output_extension(
    task: dict[str, Any] | None,
    previous_output: Path,
    actual_output: Path,
) -> None:
    """Keep task/state projections aligned when a provider fixes the format."""

    if task is None or actual_output == previous_output:
        return
    task["output_path"] = actual_output
    try:
        previous_relative = relative_project_path(previous_output)
        actual_relative = relative_project_path(actual_output)
    except ValueError:
        # Standalone callers and unit fixtures may not be project tasks.
        return

    task_path = task.get("task_path")
    if not isinstance(task_path, (str, Path)):
        return
    task_path = Path(task_path).resolve()
    if not task_path.is_file():
        raise ConfigError(f"下载器无法同步任务输出路径，任务文件不存在：{task_path}")
    raw_task = load_json(task_path)
    raw_output = raw_task.get("output")
    if raw_output not in {previous_relative, actual_relative}:
        raise ConfigError("任务输出路径在下载期间发生变化，拒绝静默改写。")
    raw_task["output"] = actual_relative
    task["output"] = actual_relative

    archive_raw = raw_task.get("archive_output")
    if isinstance(archive_raw, str) and archive_raw.strip():
        archive_path = resolve_canonical_project_path(
            archive_raw,
            "archive_output",
            must_exist=False,
        )
        if archive_path.suffix.lower() == previous_output.suffix.lower():
            archive_path = archive_path.with_suffix(actual_output.suffix)
            raw_task["archive_output"] = relative_project_path(archive_path)
            task["archive_output_path"] = archive_path

    atomic_write_json(task_path, raw_task)
    state_path = task.get("execution_state_path")
    if isinstance(state_path, (str, Path)) and Path(state_path).is_file():
        try:
            repair_delivery_path(
                PROJECT_ROOT,
                task,
                output_path=actual_output,
                reason=(
                    "Provider 返回的图片格式与任务占位后缀不同，"
                    f"已将输出扩展名同步为 {actual_output.suffix}"
                ),
                actor="download-client",
            )
        except (ExecutionStateError, ExecutionStateConflict) as exc:
            raise ConfigError(f"输出扩展名已落盘，但状态投影同步失败：{exc}") from exc


def reliable_download(
    url: str,
    output: Path,
    *,
    task: dict[str, Any] | None = None,
    allowed_host: str | None = None,
    max_attempts: int = 4,
    connect_timeout: float = 10.0,
    read_timeout: float = 120.0,
    max_bytes: int = 50 * 1024 * 1024,
    require_square: bool = True,
    require_https: bool = True,
    allowed_port: int | None = None,
    required_path_prefix: str | None = None,
    on_attempt: Callable[[list[dict[str, object]]], None] | None = None,
    session: requests.Session | None = None,
) -> tuple[ImageMetadata, list[dict[str, object]]]:
    validate_url(
        url,
        allowed_host=allowed_host,
        require_https=require_https,
        allowed_port=allowed_port,
        required_path_prefix=required_path_prefix,
    )
    if max_attempts < 1 or max_attempts > 8:
        raise ConfigError("静态图片下载尝试次数必须在 1–8 之间。")
    try:
        output_reservation = reserve_output_path(output, owner="aipai-download")
    except OutputReservationError as exc:
        raise ConfigError(str(exc)) from exc
    part = output.with_suffix(output.suffix + ".part")
    attempts: list[dict[str, object]] = []
    owned_session = session is None
    client = session or requests.Session()
    client.trust_env = False

    try:
        for number in range(1, max_attempts + 1):
            before = part.stat().st_size if part.exists() else 0
            headers = {
                "Accept": "image/jpeg,image/png,image/webp",
                "Connection": "close",
            }
            if before:
                headers["Range"] = f"bytes={before}-"
            record: dict[str, object] = {
                "number": number,
                "started_at": utc_now(),
                "bytes_before": before,
                "range_requested": headers.get("Range"),
            }
            response: requests.Response | None = None
            reset_on_retry = False
            try:
                response = client.get(
                    url,
                    headers=headers,
                    stream=True,
                    timeout=(connect_timeout, read_timeout),
                    allow_redirects=False,
                )
                record["http_status"] = response.status_code
                if 300 <= response.status_code < 400:
                    raise TransferError("静态图片下载返回重定向，拒绝。")
                if response.status_code not in {200, 206}:
                    raise TransferError(f"静态图片下载 HTTP {response.status_code}。")
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                record["content_type"] = content_type
                if content_type not in {"image/jpeg", "image/png", "image/webp"}:
                    raise TransferError(f"静态下载 Content-Type 不是支持的图片：{content_type!r}")

                content_length = parse_content_length(response.headers.get("Content-Length"))
                if response.status_code == 206:
                    start, end, total = parse_content_range(response.headers.get("Content-Range"))
                    if start != before:
                        raise TransferError(f"续传起点不匹配：请求 {before}，响应 {start}。")
                    if content_length is not None and content_length != end - start + 1:
                        raise TransferError("206 的 Content-Length 与 Content-Range 不一致。")
                    mode = "ab"
                    expected_total = total
                    record["range_honored"] = True
                else:
                    mode = "wb"
                    expected_total = content_length
                    record["range_honored"] = False if before else None

                with part.open(mode) as handle:
                    for chunk in response.iter_content(chunk_size=8192):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        if handle.tell() > max_bytes:
                            raise TransferError(f"静态图片超过 {max_bytes} 字节上限。")
                    handle.flush()
                    os.fsync(handle.fileno())

                actual = part.stat().st_size
                record["bytes_after"] = actual
                record["expected_total"] = expected_total
                if expected_total is not None and actual != expected_total:
                    raise TransferError(f"下载字节数不完整：{actual} / {expected_total}。")
                try:
                    metadata = validate_image(part, require_square=require_square)
                except TransferError:
                    reset_on_retry = True
                    raise
                extension = OUTPUT_EXTENSIONS.get(metadata.format.upper())
                if extension is None:
                    raise TransferError(f"图片格式不支持真实扩展名落盘：{metadata.format}")
                actual_output = output.with_suffix(extension)
                actual_reservation = None
                if actual_output != output:
                    try:
                        actual_reservation = reserve_output_path(actual_output, owner="aipai-download-format")
                    except OutputReservationError as exc:
                        raise ConfigError(str(exc)) from exc
                try:
                    os.replace(part, actual_output)
                finally:
                    if actual_reservation is not None:
                        actual_reservation.release()
                synchronize_output_extension(task, output, actual_output)
                record["outcome"] = "success"
                attempts.append(record)
                if task is not None:
                    append_dated_download_event(task, url, record, metadata=metadata)
                if on_attempt:
                    on_attempt(attempts)
                return metadata, attempts
            except (requests.RequestException, TransferError, OSError) as exc:
                record["bytes_after"] = part.stat().st_size if part.exists() else 0
                record["outcome"] = "retryable-failure"
                record["error_type"] = type(exc).__name__
                record["error"] = str(exc)[:300]
                attempts.append(record)
                if task is not None:
                    append_dated_download_event(task, url, record)
                if reset_on_retry and part.exists():
                    part.unlink()
                    record["partial_reset"] = True
                if on_attempt:
                    on_attempt(attempts)
                if number == max_attempts:
                    raise DownloadFailure(
                        f"静态图片下载在 {max_attempts} 次尝试后仍失败：{type(exc).__name__}",
                        attempts,
                    ) from exc
                time.sleep(min(2 ** (number - 1), 5))
            finally:
                if response is not None:
                    response.close()
    finally:
        if owned_session:
            client.close()
        output_reservation.release()
    raise AssertionError("unreachable")


def require_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"任务字段 {key!r} 必须是非空字符串。")
    return value.strip()


def normalize_logical_request_budget(
    raw: object,
    *,
    max_generation_attempts: int,
    provider_reference_limit: int,
    reference_count: int,
) -> dict[str, int]:
    """为一个逻辑任务建立请求次数和单请求参考图上限。"""

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("logical_request_budget 必须是对象。")
    max_requests = raw.get("max_model_requests", max_generation_attempts)
    max_references = raw.get("max_references_per_request", provider_reference_limit)
    for value, label, maximum in (
        (max_requests, "max_model_requests", MAX_GENERATION_ATTEMPTS),
        (max_references, "max_references_per_request", provider_reference_limit),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise ConfigError(f"logical_request_budget.{label} 必须是 1–{maximum} 的整数。")
    if max_requests < max_generation_attempts:
        raise ConfigError("logical_request_budget.max_model_requests 不能小于 max_generation_attempts。")
    if max_references < reference_count:
        raise ConfigError("logical_request_budget.max_references_per_request 小于当前请求参考图数量。")
    return {
        "max_model_requests": int(max_requests),
        "max_references_per_request": int(max_references),
    }


def load_task(
    path: Path,
    *,
    enforce_retrieval_freshness: bool = True,
    allow_archived_output: bool = False,
    require_archive_target: bool = False,
) -> dict[str, Any]:
    raw = load_json(path)
    if raw.get("schema") != TASK_SCHEMA:
        raise ConfigError(f"任务 schema 必须是 {TASK_SCHEMA}。")
    mode = str(raw.get("mode") or "generate").strip().lower()
    if mode not in {"generate", "edit"}:
        raise ConfigError("任务 mode 只能是 generate 或 edit。")
    raw_provider_id = raw.get("provider_id")
    provider_explicit = isinstance(raw_provider_id, str) and bool(raw_provider_id.strip())
    provider_id = (
        raw_provider_id.strip()
        if provider_explicit
        else AI_PAI_CAPABILITIES.provider_id
    )
    capabilities = provider_capabilities(provider_id)
    if capabilities.manual_only and not provider_explicit:
        raise ConfigError(
            f"Provider {provider_id} 仅允许在任务 JSON 明确填写 provider_id 后使用；"
            "不会作为默认渠道自动调用。"
        )
    if mode not in capabilities.supported_modes:
        supported = ", ".join(capabilities.supported_modes)
        raise ConfigError(f"Provider {provider_id} 不支持 {mode} 模式；已登记模式：{supported}。")
    prompt = resolve_project_path(raw.get("prompt_file"), "prompt_file", must_exist=True)
    preflight = resolve_project_path(raw.get("preflight_file"), "preflight_file", must_exist=True)
    output = resolve_project_path(raw.get("output"), "output")
    archive_output_raw = raw.get("archive_output")
    archive_output = (
        resolve_canonical_project_path(archive_output_raw, "archive_output", must_exist=False)
        if archive_output_raw is not None
        else None
    )
    manifest = resolve_project_path(raw.get("recovery_manifest"), "recovery_manifest")
    if "运行日志" not in manifest.parts or manifest.suffix.lower() != ".json":
        raise ConfigError("recovery_manifest 必须是项目内“运行日志”目录中的 JSON。")
    references_raw = raw.get("reference_images")
    if not isinstance(references_raw, list):
        raise ConfigError("reference_images 必须是数组。")
    references = [
        resolve_project_path(item, "reference_images", must_exist=True)
        for item in references_raw
    ]
    normalized_reference_paths = [relative_project_path(path) for path in references]
    if len(normalized_reference_paths) != len(set(normalized_reference_paths)):
        raise ConfigError("reference_images 包含重复或别名指向同一文件的项目。")
    rejected_reference_paths_raw = raw.get("allow_rejected_reference_paths", [])
    if rejected_reference_paths_raw is None:
        rejected_reference_paths_raw = []
    if not isinstance(rejected_reference_paths_raw, list) or any(
        not isinstance(item, str) or not item.strip() for item in rejected_reference_paths_raw
    ):
        raise ConfigError("allow_rejected_reference_paths 必须是非空路径字符串数组。")
    rejected_reference_paths: list[str] = []
    for raw_reference in rejected_reference_paths_raw:
        candidate = resolve_canonical_project_path(raw_reference, "allow_rejected_reference_paths", must_exist=True)
        canonical = relative_project_path(candidate)
        if canonical not in normalized_reference_paths:
            raise ConfigError(
                f"allow_rejected_reference_paths 未出现在 reference_images：{canonical}"
            )
        rejected_reference_paths.append(canonical)
    if len(rejected_reference_paths) != len(set(rejected_reference_paths)):
        raise ConfigError("allow_rejected_reference_paths 不得重复。")
    reference_limit = (
        capabilities.edit_max_reference_images
        if mode == "edit"
        else capabilities.max_reference_images
    )
    if len(references) > reference_limit:
        raise ConfigError(
            f"当前 {provider_id} {mode} 路线最多发送 {reference_limit} 张参考图；"
            + (
                "多张独立来源必须切换为 mode=edit + method=reference-multipart，"
                "通过 /images/edits multipart 逐张上传；不得把多张来源拼成一张参考板。"
                if mode == "generate"
                else "编辑任务应使用 /images/edits multipart 文件字段。"
            )
        )
    if mode == "edit" and not 1 <= len(references) <= capabilities.edit_max_reference_images:
        raise ConfigError(
            f"AI-PAI edit 任务必须提供 1–{capabilities.edit_max_reference_images} 张参考图。"
        )
    expected_reference_hashes = raw.get("reference_sha256")
    if not isinstance(expected_reference_hashes, list) or len(expected_reference_hashes) != len(references):
        raise ConfigError("reference_sha256 必须与 reference_images 一一对应。")
    prompt_hash = require_string(raw, "prompt_sha256").upper()
    if sha256_file(prompt) != prompt_hash:
        raise ConfigError("Prompt SHA-256 与任务文件不一致。")
    for image, expected in zip(references, expected_reference_hashes, strict=True):
        if not isinstance(expected, str) or sha256_file(image) != expected.upper():
            raise ConfigError(f"参考图 SHA-256 与任务文件不一致：{image}")
    reference_hashes = [str(value).upper() for value in expected_reference_hashes]
    if len(reference_hashes) != len(set(reference_hashes)):
        raise ConfigError("同一逻辑请求不得重复附带同一内容的参考图。")
    size_tier = raw.get("size_tier")
    if size_tier is not None and (
        not isinstance(size_tier, str) or size_tier.strip().lower() not in {"1k", "2k", "4k"}
    ):
        raise ConfigError("size_tier 必须是 1k、2k 或 4k。")
    if isinstance(size_tier, str):
        size_tier = size_tier.strip().lower()
    attempts = raw.get("download_attempts", 4)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 8:
        raise ConfigError("download_attempts 必须是 1–8 的整数。")
    max_generation_attempts = raw.get("max_generation_attempts")
    if (
        isinstance(max_generation_attempts, bool)
        or not isinstance(max_generation_attempts, int)
        or not 1 <= max_generation_attempts <= MAX_GENERATION_ATTEMPTS
    ):
        raise ConfigError(f"max_generation_attempts 必须是 1–{MAX_GENERATION_ATTEMPTS} 的整数。")
    logical_request_budget = normalize_logical_request_budget(
        raw.get("logical_request_budget"),
        max_generation_attempts=max_generation_attempts,
        provider_reference_limit=reference_limit,
        reference_count=len(references),
    )
    attempts_completed = raw.get("attempts_completed", 0)
    if (
        isinstance(attempts_completed, bool)
        or not isinstance(attempts_completed, int)
        or not 0 <= attempts_completed <= request_budget.limit(raw)
    ):
        raise ConfigError("attempts_completed 必须是 0 到 max_generation_attempts 的整数。")
    if not allow_archived_output:
        try:
            assert_unclassified_output(PROJECT_ROOT, output)
        except VisualStatusError as exc:
            raise ConfigError(str(exc)) from exc
    if "generation_attempt_state_file" in raw:
        raise ConfigError(
            "generation_attempt_state_file 不得由任务 JSON 指定；状态路径由输出和逻辑任务身份确定性派生。"
        )
    current_scope_anchors = normalized_anchors(raw.get("current_scope_anchors"), "current_scope_anchors")
    retrieval_max_age_hours = raw.get("retrieval_max_age_hours")
    if (
        isinstance(retrieval_max_age_hours, bool)
        or not isinstance(retrieval_max_age_hours, int)
        or not 1 <= retrieval_max_age_hours <= MAX_RETRIEVAL_AGE_HOURS
    ):
        raise ConfigError(f"retrieval_max_age_hours 必须是 1–{MAX_RETRIEVAL_AGE_HOURS} 的整数。")
    approved_function_card = resolve_project_path(
        raw.get("approved_function_card_file"),
        "approved_function_card_file",
        must_exist=True,
    )
    if sha256_file(approved_function_card) != require_sha256_value(
        raw.get("approved_function_card_sha256"), "approved_function_card_sha256"
    ):
        raise ConfigError("批准功能卡 SHA-256 与任务文件不一致。")
    prompt_package_path, prompt_package = load_protocol_document(
        raw,
        path_key="prompt_package_file",
        hash_key="prompt_package_sha256",
        schema_path=PROMPT_PACKAGE_SCHEMA_PATH,
        label="PromptPackage",
    )
    memory_policy = raw.get("memory_policy", "required")
    if memory_policy not in {"required", "advisory"}:
        raise ConfigError("memory_policy 只能是 required 或 advisory。")
    compiled_declaration = (
        raw.get("task_spec_file") is not None
        or raw.get("task_spec_sha256") is not None
        or raw.get("compiled_by") == "twilight.visual-workflow/v1"
    )
    if compiled_declaration and memory_policy != "advisory":
        raise ConfigError("TaskSpec 自动编译任务必须使用 memory_policy=advisory；不能切回 required 绕过编译门禁。")
    memory_application_path = retrieval_receipt_path = None
    memory_application, retrieval_receipt = {}, {}
    if memory_policy == "required":
        memory_application_path, memory_application = load_protocol_document(
            raw, path_key="memory_application_file", hash_key="memory_application_sha256",
            schema_path=MEMORY_APPLICATION_SCHEMA_PATH, label="MemoryApplication",
        )
        retrieval_receipt_path, retrieval_receipt = load_protocol_document(
            raw, path_key="retrieval_receipt_file", hash_key="retrieval_receipt_sha256",
            schema_path=RETRIEVAL_RECEIPT_SCHEMA_PATH, label="Personal KB 检索回执",
        )
    task_spec_contract = validate_task_spec_contract(
        raw,
        prompt_package,
        approved_function_card,
    )
    task_spec = task_spec_contract[1] if task_spec_contract is not None else None
    workflow_id, quality_bar = resolve_visual_workflow(
        raw,
        prompt_package,
        task_spec,
        mode,
    )
    api_quality = resolve_api_quality(raw, prompt_package, task_spec)
    quality_cost_threshold = resolve_quality_cost_threshold(raw, task_spec)
    quality_values = (
        capabilities.edit_quality_values
        if mode == "edit"
        else capabilities.generate_quality_values
    )
    if api_quality is not None:
        if not capabilities.quality_field or api_quality not in quality_values:
            supported_quality = ", ".join(quality_values) or "未登记"
            raise ConfigError(
                f"Provider {provider_id} 的 {mode} 路线不接受 quality={api_quality!r}；"
                f"已登记值：{supported_quality}。"
            )
    task = dict(raw)
    task.update(
        {
            "task_path": path.resolve(),
            "mode": mode,
            "workflow_id": workflow_id,
            "quality_bar": quality_bar,
            "quality": api_quality,
            "quality_cost_threshold": float(quality_cost_threshold),
            "provider_id": provider_id,
            "prompt": prompt,
            "preflight": preflight,
            "output_path": output,
            "archive_output_path": archive_output,
            "manifest": manifest,
            "references": references,
            "allow_rejected_reference_paths": rejected_reference_paths,
            "size_tier": size_tier,
            "download_attempts": attempts,
            "max_generation_attempts": max_generation_attempts,
            "logical_request_budget": logical_request_budget,
            "attempts_completed": attempts_completed,
            "current_scope_anchors": current_scope_anchors,
            "retrieval_max_age_hours": retrieval_max_age_hours,
            "approved_function_card": approved_function_card,
            "prompt_package_path": prompt_package_path,
            "prompt_package": prompt_package,
            "memory_application_path": memory_application_path,
            "memory_application": memory_application,
            "retrieval_receipt_path": retrieval_receipt_path,
            "retrieval_receipt": retrieval_receipt,
            "require_archive_target": require_archive_target,
            "execution_state_path": derive_execution_state_path(
                preflight, raw.get("prompt_version")
            ),
        }
    )
    if task_spec_contract is not None:
        task["task_spec_path"], task["task_spec"] = task_spec_contract
    try:
        task["network_research_receipt"] = validate_task_research_gate(
            PROJECT_ROOT,
            task,
            enforce_freshness=enforce_retrieval_freshness,
        )
    except ResearchError as exc:
        raise ConfigError(str(exc)) from exc
    if memory_policy == "required":
        validate_visual_memory_gate(task, enforce_retrieval_freshness=enforce_retrieval_freshness)
    else:
        from 视觉工作流 import validate_compiled_task
        try:
            validate_compiled_task(task, PROJECT_ROOT)
            validate_route_for_provider(task["task_spec"], capabilities)
        except TaskSpecError as exc:
            raise ConfigError(str(exc)) from exc
        task["reference_responsibilities"] = reference_responsibility_model(prompt_package)
    validate_visual_status_task(task, allow_archived_output=allow_archived_output)
    task["route_strategy_fingerprint"] = route_strategy_fingerprint(task)
    task["generation_identity"] = generation_attempt_identity(task)
    task["attempt_state"] = derived_attempt_state_path(task)
    task["run_lock"] = derived_run_lock_path(task)
    return task


def image_endpoint(
    task: dict[str, Any],
    capabilities: ProviderCapabilities | None = None,
) -> str:
    mode = str(task.get("mode") or "generate").strip().lower()
    selected = capabilities or provider_capabilities(
        str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    )
    if mode not in selected.supported_modes:
        supported = ", ".join(selected.supported_modes)
        raise ConfigError(
            f"Provider {selected.provider_id} 不支持 {mode} 模式；已登记模式：{supported}。"
        )
    if mode == "generate":
        return selected.generate_endpoint
    if mode == "edit":
        return selected.edit_endpoint
    raise ConfigError("任务 mode 只能是 generate 或 edit。")


def image_operation_label(task: dict[str, Any]) -> str:
    return "编辑" if image_endpoint(task) == "/images/edits" else "生成"


def validate_model_execution_route(task: dict[str, Any], *, model_call_count: int = 1) -> None:
    route = task.get("execution_route") or task.get("model_route")
    if route is None and isinstance(task.get("route"), str):
        route = task.get("route")
    if route is None:
        return
    try:
        assert_panel_route_model_call(route, model_call_count=model_call_count)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def relative_project_path(path: Path) -> str:
    return path.resolve().relative_to(PROJECT_ROOT).as_posix()


def _request_response_log_stem(task: dict[str, Any]) -> str:
    raw = str(task.get("logical_task_id") or "image-task")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")
    stem = stem or "image-task"
    # New TaskSpec streams may intentionally use the same human filename or a
    # long common prefix.  Keep legacy log names byte-for-byte compatible, but
    # bind compiled-task logs to the normalized delivery stream so unrelated
    # requests cannot append to one another's audit file.
    if task.get("compiled_by") == "twilight.visual-workflow/v1":
        try:
            stream = request_budget.identity(task)
        except request_budget.BudgetError:
            stream = raw
        suffix = hashlib.sha256(stream.encode("utf-8")).hexdigest().upper()[:16]
        stem = f"{stem[: max(1, 120 - len(suffix) - 1)]}_{suffix}"
    return stem[:120]


def request_response_log_path(
    task: dict[str, Any], recorded_at: str | None = None
) -> Path | None:
    """Return the local-date request/response log path for a production task.

    Unit fixtures may use temporary manifests outside the project; those calls
    deliberately skip the project log so tests do not mutate the worktree.
    """

    configured = task.get("request_response_log_dir")
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            root = PROJECT_ROOT / root
    else:
        manifest = task.get("manifest")
        if not isinstance(manifest, (str, Path)):
            return None
        manifest_path = Path(manifest).resolve()
        try:
            manifest_path.relative_to(PROJECT_ROOT.resolve())
        except ValueError:
            return None
        root = RUNTIME_LOG_DIR
    root = root.resolve()
    try:
        root.relative_to(PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise ConfigError(f"请求/响应日志目录必须位于项目目录内：{root}") from exc
    try:
        moment = datetime.fromisoformat(
            (recorded_at or utc_now()).replace("Z", "+00:00")
        )
    except ValueError:
        moment = datetime.now(timezone.utc).astimezone()
    moment = moment.astimezone()
    return root / REQUEST_RESPONSE_LOG_DIRNAME / moment.date().isoformat() / (
        f"{_request_response_log_stem(task)}_请求响应.jsonl"
    )


def append_dated_request_response_log(
    task: dict[str, Any],
    *,
    event: str,
    client_request_id: str | None,
    request: dict[str, object] | None = None,
    response: dict[str, object] | None = None,
    result_url: str | None = None,
    outcome: str | None = None,
    recorded_at: str | None = None,
) -> None:
    """Persist a redacted request/response event under the local calendar date."""

    timestamp = recorded_at or utc_now()
    path = request_response_log_path(task, timestamp)
    if path is None:
        return
    task_path = task.get("task_path")
    if isinstance(task_path, (str, Path)):
        task_path_value = Path(task_path).resolve()
        try:
            task_file = relative_project_path(task_path_value)
        except ValueError:
            task_file = task_path_value.name
    else:
        task_file = None
    entry: dict[str, object] = {
        "schema": "twilight.aipai-request-response/v1",
        "recorded_at": timestamp,
        "event": event,
        "task_file": task_file,
        "logical_task_id": str(task.get("logical_task_id") or ""),
        "prompt_version": str(task.get("prompt_version") or ""),
        "provider_id": str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id),
        "model": str(task.get("model") or ""),
        "client_request_id": client_request_id,
        "outcome": outcome,
    }
    if request is not None:
        entry["request"] = request
    if response is not None:
        entry["response"] = response
    if result_url is not None:
        entry["result_url"] = result_url
    append_json_line(path, entry)


def request_event_summary(
    task: dict[str, Any],
    api_config: ApiConfig,
    snapshot: RequestSnapshot,
    endpoint: str,
    mode: str,
    payload: dict[str, object] | None,
) -> dict[str, object]:
    parameters: dict[str, object] = {
        "model": require_string(task, "model"),
        "n": 1,
        "size": require_string(task, "size"),
        "response_format": "url",
        "reference_count": len(snapshot.reference_bytes),
        "prompt_sha256": snapshot.prompt_sha256,
        "reference_sha256": list(snapshot.reference_sha256),
        "logical_request_budget": dict(
            task.get(
                "logical_request_budget",
                {
                    "max_model_requests": task.get("max_generation_attempts", MAX_GENERATION_ATTEMPTS),
                    "max_references_per_request": len(snapshot.reference_bytes),
                },
            )
        ),
    }
    capabilities = provider_capabilities(api_config.provider_id)
    requested_quality = requested_provider_quality(task)
    effective_quality, suppression_reason = effective_provider_quality(
        task, capabilities, mode=mode
    )
    if requested_quality is not None:
        parameters["quality_requested"] = requested_quality
        parameters["quality_effective"] = effective_quality
    if suppression_reason:
        parameters["quality_suppressed_reason"] = suppression_reason
    for field, value in capabilities.request_fixed_fields:
        parameters[field] = value
    return {
        "method": "POST",
        "base_url": api_config.base_url,
        "endpoint": endpoint,
        "transport": "multipart" if mode == "edit" else "json",
        "body_fields": sorted(payload) if isinstance(payload, dict) else ["multipart-form", "files"],
        "parameters": parameters,
    }


def response_event_summary(
    response: requests.Response,
    *,
    outcome: str,
    detail: str | None,
    result_url: str | None = None,
) -> dict[str, object]:
    content = getattr(response, "content", b"")
    if not isinstance(content, bytes):
        content = b""
    headers = getattr(response, "headers", {})
    content_type = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
    summary: dict[str, object] = {
        "http_response_received": True,
        "status_code": response.status_code,
        "content_type": str(content_type).split(";", 1)[0].strip().lower(),
        "body_byte_count": len(content),
        "provider_request_id": safe_response_request_id(response),
        "error_fields": safe_api_error_fields(response),
        "safe_error_detail": detail,
        "revised_prompt_sha256": safe_revised_prompt_sha256(response),
        "outcome": outcome,
    }
    if result_url is not None:
        summary["result_url"] = result_url
    return summary


def append_dated_download_event(
    task: dict[str, Any],
    result_url: str,
    attempt: dict[str, object],
    *,
    metadata: ImageMetadata | None = None,
) -> None:
    response: dict[str, object] = {
        "http_response_received": "http_status" in attempt,
        "status_code": attempt.get("http_status"),
        "content_type": attempt.get("content_type"),
        "body_byte_count": attempt.get("bytes_after", 0),
        "range_requested": attempt.get("range_requested"),
        "range_honored": attempt.get("range_honored"),
        "expected_total": attempt.get("expected_total"),
        "error_type": attempt.get("error_type"),
        "safe_error_detail": attempt.get("error"),
        "outcome": attempt.get("outcome"),
    }
    if metadata is not None:
        response["image"] = metadata.as_dict()
    append_dated_request_response_log(
        task,
        event="download-response",
        client_request_id=None,
        response=response,
        result_url=result_url,
        outcome=str(attempt.get("outcome") or "download-result"),
        recorded_at=str(attempt.get("started_at") or utc_now()),
    )


def route_strategy_fingerprint(task: dict[str, Any]) -> str:
    memory = task.get("memory_application")
    route = memory.get("route_gate") if isinstance(memory, dict) else None
    carrier = route.get("current_carrier") if isinstance(route, dict) else None
    if isinstance(carrier, dict):
        strategy = carrier_strategy_fingerprint(carrier, "route_gate.current_carrier")
    else:
        # Small unit fixtures may omit protocol documents; real tasks never do.
        strategy_payload = {
            "type": str(task.get("execution_carrier") or "unknown"),
            "prompt": str(task.get("prompt_sha256") or ""),
        }
        strategy = hashlib.sha256(
            json.dumps(strategy_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest().upper()
    payload = {
        "logical_task_id": require_string(task, "logical_task_id"),
        "mode": str(task.get("mode") or "generate"),
        "model": str(task.get("model") or ""),
        "carrier_strategy": strategy,
    }
    provider_id = str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id).strip()
    if provider_id != AI_PAI_CAPABILITIES.provider_id:
        # A manually selected channel is a distinct execution route and must
        # never share the default provider's generation budget.
        payload["provider_id"] = provider_id
    if task.get("size_tier") is not None:
        payload["size_tier"] = str(task["size_tier"])
    if task.get("quality") is not None:
        payload["quality"] = str(task["quality"])
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest().upper()


def generation_attempt_identity(task: dict[str, Any]) -> str:
    return route_strategy_fingerprint(task)


def _runtime_log_path(filename: str) -> Path:
    root = RUNTIME_LOG_DIR.resolve()
    try:
        root.relative_to(PROJECT_ROOT)
    except ValueError as exc:
        raise ConfigError(f"运行日志目录必须位于项目内：{root}") from exc
    return root / filename


def derived_attempt_state_path(task: dict[str, Any]) -> Path:
    identity = str(task.get("generation_identity") or generation_attempt_identity(task))
    return _runtime_log_path(f"生成尝试_{identity}.json")


def derived_run_lock_path(task: dict[str, Any]) -> Path:
    identity = str(task.get("generation_identity") or generation_attempt_identity(task))
    return _runtime_log_path(f"生成任务_{identity}.lock")


def effective_attempt_limit(task: dict[str, Any]) -> int:
    """基础配置保持不变；已登记的追加额度由共享账本决定。"""
    if task.get("budget_extension") is None:
        return task["max_generation_attempts"]
    try:
        return request_budget.read(RUNTIME_LOG_DIR, task)["maximum"]
    except request_budget.BudgetError as exc:
        raise ConfigError(str(exc)) from exc


def _preflight_attempt_count(task: dict[str, Any]) -> int:
    raw = unique_preflight_field(task["preflight"], "GENERATION_ATTEMPTS_COMPLETED")
    if re.fullmatch(r"[0-9]+", raw) is None:
        raise ConfigError("预检 GENERATION_ATTEMPTS_COMPLETED 必须是非负整数。")
    value = int(raw)
    if value > effective_attempt_limit(task):
        raise ConfigError("预检生成尝试计数超过最大预算。")
    return value


def initial_attempt_state(task: dict[str, Any]) -> dict[str, Any]:
    completed = _preflight_attempt_count(task)
    return {
        "schema": ATTEMPT_STATE_SCHEMA,
        "generation_identity": task["generation_identity"],
        "logical_task_id": require_string(task, "logical_task_id"),
        "route_strategy_fingerprint": route_strategy_fingerprint(task),
        "mode": str(task.get("mode") or "generate"),
        "model": str(task.get("model") or ""),
        "initial_output": relative_project_path(task["output_path"]),
        "max_generation_attempts": task["max_generation_attempts"],
        "attempts_completed": completed,
        "attempts": [
            {
                "number": number,
                "status": "imported-from-preflight",
            }
            for number in range(1, completed + 1)
        ],
    }


def load_attempt_state(task: dict[str, Any]) -> dict[str, Any]:
    path = task["attempt_state"]
    state = load_json(path) if path.exists() else initial_attempt_state(task)
    expected = {
        "schema": ATTEMPT_STATE_SCHEMA,
        "generation_identity": task["generation_identity"],
        "logical_task_id": require_string(task, "logical_task_id"),
        "route_strategy_fingerprint": route_strategy_fingerprint(task),
        "mode": str(task.get("mode") or "generate"),
        "model": str(task.get("model") or ""),
        "max_generation_attempts": task["max_generation_attempts"],
    }
    for field, expected_value in expected.items():
        if state.get(field) != expected_value:
            raise ConfigError(f"生成尝试状态字段 {field} 与当前任务不一致。")
    completed = state.get("attempts_completed")
    if isinstance(completed, bool) or not isinstance(completed, int):
        raise ConfigError("生成尝试状态 attempts_completed 必须是整数。")
    if not 0 <= completed <= effective_attempt_limit(task):
        raise ConfigError("生成尝试状态计数超出最大预算。")
    attempts = state.get("attempts")
    if not isinstance(attempts, list):
        raise ConfigError("生成尝试状态 attempts 必须是数组。")
    numbers = [
        item.get("number")
        for item in attempts
        if isinstance(item, dict) and isinstance(item.get("number"), int)
    ]
    if numbers != list(range(1, completed + 1)) or len(attempts) != completed:
        raise ConfigError("生成尝试状态 attempts 必须完整且按 1..attempts_completed 排列。")
    return state


def reserve_generation_attempt(task: dict[str, Any]) -> tuple[dict[str, Any], int]:
    state = load_attempt_state(task)
    completed = state["attempts_completed"]
    maximum = effective_attempt_limit(task)
    if completed >= maximum:
        raise ConfigError(
            f"生成尝试预算已耗尽：{completed}/{maximum}，拒绝模型调用。"
        )
    attempts = state.get("attempts")
    assert isinstance(attempts, list)
    previous_started_at = next(
        (
            item.get("started_at")
            for item in reversed(attempts)
            if isinstance(item, dict) and isinstance(item.get("started_at"), str)
        ),
        None,
    )
    if previous_started_at and MIN_GENERATION_INTERVAL_SECONDS > 0:
        previous_start = parse_timestamp(previous_started_at, "上一次生成 started_at")
        elapsed = (datetime.now(timezone.utc).astimezone() - previous_start).total_seconds()
        remaining = MIN_GENERATION_INTERVAL_SECONDS - elapsed
        if remaining > 0:
            raise ConfigError(
                f"相邻模型请求至少间隔 {MIN_GENERATION_INTERVAL_SECONDS:g} 秒；还需等待 {remaining:.1f} 秒。"
            )
    number = completed + 1
    # Reserve against the entire deliverable before the request. Versions,
    # prompts, references and transport routes cannot reset this ledger.
    try:
        budget_number = request_budget.reserve(
            RUNTIME_LOG_DIR, task, minimum_interval=MIN_GENERATION_INTERVAL_SECONDS, prior_route_state=state
        )
    except request_budget.BudgetError as exc:
        raise ConfigError(str(exc)) from exc
    state["attempts_completed"] = number
    state["updated_at"] = utc_now()
    state["attempts"].append(
        {
            "number": number,
            "budget_number": budget_number,
            "started_at": state["updated_at"],
            "status": "in-flight",
            "prompt_version": str(task.get("prompt_version") or ""),
            "prompt_sha256": sha256_file(task["prompt"]),
            "output": relative_project_path(task["output_path"]),
        }
    )
    try:
        # Persist the attempt record first.  If the canonical state update
        # below fails, the record can be marked as a failed reservation and the
        # delivery ledger can be closed without leaving an in-flight gate.
        atomic_write_json(task["attempt_state"], state)
        record_task_stage(
            PROJECT_ROOT,
            task,
            stage=require_string(task, "ready_stage"),
            attempts_completed=number,
            action="attempt-reserved",
            reason=f"generation attempt {number} reserved before network",
            model_call_in_flight=True,
        )
    except (ExecutionStateError, ExecutionStateConflict, OSError) as exc:
        # Reservation happened before any network call.  Close that ledger
        # entry explicitly so a local persistence failure cannot strand the
        # entire delivery in ``in-flight`` forever.
        matching = state["attempts"][-1]
        matching["status"] = "reservation-failed"
        matching["finished_at"] = utc_now()
        try:
            atomic_write_json(task["attempt_state"], state)
        except OSError as attempt_error:
            raise ConfigError(
                f"模型调用尚未发出，但生成尝试状态和预算均无法收口：{attempt_error}"
            ) from exc
        try:
            request_budget.finish(RUNTIME_LOG_DIR, task, budget_number, "reservation-failed")
        except request_budget.BudgetError as budget_error:
            raise ConfigError(
                f"模型调用尚未发出，但交付预算仍待核对：{budget_error}"
            ) from exc
        try:
            # If record_task_stage had already persisted its first half, close
            # the canonical in-flight flag as well.  This is best effort: the
            # original persistence error remains the actionable failure.
            record_task_stage(
                PROJECT_ROOT,
                task,
                stage=require_string(task, "ready_stage"),
                attempts_completed=number,
                action="reservation-failed",
                reason="local persistence failed before model request",
                model_call_in_flight=False,
            )
        except Exception:
            pass
        raise ConfigError(str(exc)) from exc
    return state, number


def finish_generation_attempt(
    task: dict[str, Any],
    state: dict[str, Any],
    number: int,
    outcome: str,
    *,
    remote_observation: str | None = None,
    client_request_id: str | None = None,
) -> None:
    attempts = state.get("attempts")
    if not isinstance(attempts, list):
        raise ConfigError("生成尝试状态 attempts 格式无效。")
    matching = [item for item in attempts if isinstance(item, dict) and item.get("number") == number]
    if len(matching) != 1:
        raise ConfigError(f"生成尝试状态找不到唯一 attempt {number}。")
    matching[0]["status"] = outcome
    matching[0]["finished_at"] = utc_now()
    if remote_observation is not None:
        matching[0]["remote_observation"] = remote_observation
    if client_request_id is not None:
        matching[0]["client_request_id"] = client_request_id
    state["updated_at"] = matching[0]["finished_at"]
    atomic_write_json(task["attempt_state"], state)
    if "budget_number" in matching[0]:
        try:
            request_budget.finish(RUNTIME_LOG_DIR, task, matching[0]["budget_number"], outcome)
        except Exception as exc:
            # Keep an explicit retry marker in the attempt state.  The budget
            # ledger remains conservatively unresolved, and a later static
            # recovery can call this function again without a model request.
            matching[0]["status"] = "budget-finish-pending"
            matching[0]["budget_finish_error"] = type(exc).__name__
            state["updated_at"] = utc_now()
            try:
                atomic_write_json(task["attempt_state"], state)
            except OSError:
                pass
            raise ConfigError(f"生成结果已记录，但交付预算未能收口：{exc}") from exc


def rollback_local_reservation(task: dict[str, Any], *, evidence: str) -> dict[str, Any]:
    """Roll back the last reservation that failed before any network call."""

    if not isinstance(evidence, str) or not evidence.strip():
        raise ConfigError("本地预约回滚必须提供非空 evidence。")
    audit_path = task["task_path"].parent / "运行日志" / f"{task['task_path'].stem}_本地预约回滚审计.json"
    if audit_path.exists():
        raise ConfigError(f"本地预约回滚审计已存在，拒绝覆盖：{audit_path}")
    with request_budget.execution_lock(RUNTIME_LOG_DIR, task):
        canonical = verify_task_state(PROJECT_ROOT, task, allow_unhashed_output=True)
        if canonical.get("model_call_in_flight"):
            raise ConfigError("执行状态仍标记模型调用进行中，不能回滚本地预约。")
        state = load_attempt_state(task)
        attempts = state.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            raise ConfigError("生成尝试状态没有可回滚的记录。")
        latest = attempts[-1]
        if not isinstance(latest, dict):
            raise ConfigError("生成尝试状态最后一条记录格式无效。")
        if latest.get("status") != "reservation-failed":
            raise ConfigError(
                "只有 status=reservation-failed 且确认未发网的最后一条预约可以回滚。"
            )
        for field in ("result_url", "client_request_id", "remote_observation"):
            if latest.get(field):
                raise ConfigError(f"本地预约记录已包含 {field}，拒绝按未发网处理。")
        attempt_number = latest.get("number")
        budget_number = latest.get("budget_number")
        if attempt_number != state.get("attempts_completed"):
            raise ConfigError("最后一条本地预约不是 attempts_completed 对应的记录。")
        if isinstance(budget_number, bool) or not isinstance(budget_number, int):
            raise ConfigError("本地预约缺少有效的交付预算序号。")
        if latest.get("generation_identity") not in (None, task.get("generation_identity")):
            raise ConfigError("本地预约记录的 generation_identity 与当前任务不一致。")
        event = request_budget.rollback_reservation(
            RUNTIME_LOG_DIR,
            task,
            budget_number,
            evidence=evidence,
            network_request_emitted=False,
        )
        attempts.pop()
        state["attempts_completed"] = int(attempt_number) - 1
        state["updated_at"] = utc_now()
        rollback_events = state.setdefault("reservation_rollbacks", [])
        if not isinstance(rollback_events, list):
            raise ConfigError("生成尝试状态 reservation_rollbacks 格式损坏。")
        rollback_events.append({
            "at": state["updated_at"],
            "attempt_number": attempt_number,
            "budget_number": budget_number,
            "network_request_emitted": False,
            "evidence": evidence.strip(),
        })
        atomic_write_json(task["attempt_state"], state)
        if canonical["attempts_completed"] != state["attempts_completed"]:
            record_task_stage(
                PROJECT_ROOT,
                task,
                stage=require_string(task, "ready_stage"),
                attempts_completed=state["attempts_completed"],
                action="rollback-reservation",
                reason="本地状态写入失败且确认模型请求尚未发出",
                model_call_in_flight=False,
            )
        audit = {
            "schema": "twilight.local-reservation-rollback/v1",
            "status": "completed",
            "recorded_at": state["updated_at"],
            "task_id": require_string(task, "logical_task_id"),
            "generation_identity": task["generation_identity"],
            "prompt_version": str(task.get("prompt_version") or ""),
            "attempt_number": attempt_number,
            "budget_number": budget_number,
            "network_request_emitted": False,
            "evidence": evidence.strip(),
            "removed_attempt": latest,
            "budget_event": event,
        }
        atomic_write_json(audit_path, audit)
        return audit


def validate_preflight_for_execute(task: dict[str, Any]) -> dict[str, str]:
    try:
        canonical_state = assert_canonical_model_call_allowed(PROJECT_ROOT, task)
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(str(exc)) from exc
    values = read_preflight(task["preflight"])
    expected_path = relative_project_path(task["preflight"])
    expected_output = relative_project_path(task["output_path"])
    if values["EXECUTION_STATE"] != "READY" or values["MODEL_CALL_ALLOWED"] != "YES":
        raise ConfigError("预检不是 READY/YES，拒绝模型调用。")
    retrieval_id = str(task.get("retrieval_id") or "") if task.get("memory_policy") == "advisory" else require_string(task, "retrieval_id")
    if values["RETRIEVAL_ID"] != retrieval_id:
        raise ConfigError("预检 retrieval ID 与任务不一致。")
    if values["PREFLIGHT_PATH"] != expected_path:
        raise ConfigError("预检中的 PREFLIGHT_PATH 与任务不一致。")
    if values["PREFLIGHT_OUTPUT_PATH"] != expected_output:
        raise ConfigError("预检中的输出路径与任务不一致。")
    state = load_attempt_state(task)
    if values["MAX_GENERATION_ATTEMPTS"] != str(effective_attempt_limit(task)):
        raise ConfigError("预检 max_generation_attempts 与任务不一致。")
    if values["GENERATION_ATTEMPTS_COMPLETED"] != str(state["attempts_completed"]):
        raise ConfigError("预检 attempts_completed 与持久化生成尝试状态不一致。")
    if values["GENERATION_ATTEMPTS_COMPLETED"] != str(canonical_state["attempts_completed"]):
        raise ConfigError("预检 attempts_completed 与唯一执行状态不一致。")
    if state["attempts_completed"] >= effective_attempt_limit(task):
        raise ConfigError("生成尝试预算已耗尽，拒绝模型调用。")
    if values["LAST_COMPLETED_STAGE"] != require_string(task, "ready_stage"):
        raise ConfigError("预检最后阶段与任务 ready_stage 不一致。")
    return values


def mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    values = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    if suffix not in values:
        raise ConfigError(f"不支持的参考图类型：{path}")
    return values[suffix]


def make_reference_data_uri(path: Path, source: bytes | None = None) -> str:
    if source is None:
        source = path.read_bytes()
    encoded = base64.b64encode(source).decode("ascii")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ConfigError(f"参考图 Base64 本地校验失败：{path}") from exc
    if decoded != source:
        raise ConfigError(f"参考图 Base64 本地回读不一致：{path}")
    return f"data:{mime_type(path)};base64,{encoded}"


def capture_request_snapshot(task: dict[str, Any]) -> RequestSnapshot:
    from 视觉任务规格 import validate_request_snapshot_contract
    try:
        validate_request_snapshot_contract(task, PROJECT_ROOT)
    except (TaskSpecError, KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"发送前请求契约校验失败：{exc}") from exc
    try:
        prompt_bytes = task["prompt"].read_bytes()
        reference_bytes = tuple(path.read_bytes() for path in task["references"])
    except OSError as exc:
        raise ConfigError(f"调用前无法读取 Prompt 或参考图：{exc}") from exc
    prompt_sha256 = sha256_bytes(prompt_bytes)
    expected_prompt_sha256 = require_sha256_value(task.get("prompt_sha256"), "prompt_sha256")
    if prompt_sha256 != expected_prompt_sha256:
        raise ConfigError("调用前重读发现 Prompt 文件已被替换。")
    try:
        prompt_text = prompt_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError("调用前重读发现 Prompt 不是有效 UTF-8。") from exc
    prompt_package = task["prompt_package"]
    if prompt_package.get("image_prompt") != prompt_text:
        raise ConfigError("调用前重读发现 PromptPackage.image_prompt 与实际发送文本不一致。")
    if require_sha256_value(
        prompt_package.get("image_prompt_sha256"), "PromptPackage.image_prompt_sha256"
    ) != prompt_sha256:
        raise ConfigError("调用前重读发现 PromptPackage 的 Prompt 哈希失效。")

    expected_reference_hashes = task.get("reference_sha256")
    if not isinstance(expected_reference_hashes, list) or len(expected_reference_hashes) != len(reference_bytes):
        raise ConfigError("调用前 reference_sha256 与参考图数量不一致。")
    reference_hashes = tuple(sha256_bytes(value) for value in reference_bytes)
    normalized_expected = tuple(
        require_sha256_value(value, f"reference_sha256[{index}]")
        for index, value in enumerate(expected_reference_hashes)
    )
    if reference_hashes != normalized_expected:
        raise ConfigError("调用前重读发现参考图已被替换。")
    if len(reference_hashes) != len(set(reference_hashes)):
        raise ConfigError("同一逻辑请求不得重复附带同一内容的参考图。")
    return RequestSnapshot(
        prompt_text=prompt_text,
        prompt_sha256=prompt_sha256,
        reference_bytes=reference_bytes,
        reference_sha256=reference_hashes,
    )


def _safe_api_error_value(value: object, *, limit: int = 300) -> str | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    rendered = re.sub(r"\s+", " ", str(value)).strip()
    if not rendered:
        return None
    lowered = rendered.lower()
    if any(marker in lowered for marker in ("data:image/", ";base64,", "authorization:", '"prompt"')):
        return None
    if re.search(r"[A-Za-z0-9+/]{160,}={0,2}", rendered):
        return None
    if len(rendered) > limit:
        return rendered[: limit - 1] + "…"
    return rendered


def safe_api_error_fields(response: requests.Response) -> dict[str, str]:
    """Extract structured, redacted API error fields without echoing request data."""

    try:
        body = response.json()
    except ValueError:
        body = None

    top_level: dict[str, object] = body if isinstance(body, dict) else {}
    error = top_level.get("error")
    nested: dict[str, object] = error if isinstance(error, dict) else {}
    fields: dict[str, str] = {}
    for key in ("message", "type", "code", "param", "detail"):
        candidate = nested.get(key)
        if candidate is None:
            candidate = top_level.get(key)
        if candidate is None and key == "message":
            candidate = nested.get("msg", top_level.get("msg"))
        if candidate is None and key == "message" and error is not None and not isinstance(error, dict):
            candidate = error
        if candidate is None and key == "message" and body is not None and not isinstance(body, dict):
            candidate = body
        if candidate is None and key == "message" and body is None:
            candidate = response.text
        rendered = _safe_api_error_value(candidate)
        if rendered:
            fields[key] = rendered
    return fields


def safe_api_error_detail(response: requests.Response) -> str | None:
    """Extract a short server error without echoing the request, prompt, key, or image data."""

    fields = safe_api_error_fields(response)
    details: list[str] = []
    for key in ("message", "type", "code", "param", "detail"):
        rendered = fields.get(key)
        if rendered and rendered not in details:
            details.append(rendered)
    if not details:
        return None
    return "；".join(details)[:600]


def safe_response_request_id(response: requests.Response) -> str | None:
    """Return a provider request ID when exposed, without persisting arbitrary headers."""

    headers = getattr(response, "headers", {})
    if not hasattr(headers, "get"):
        return None
    for key in ("x-request-id", "request-id", "openai-request-id"):
        value = _safe_api_error_value(headers.get(key), limit=200)
        if value:
            return value
    return None


@dataclass(frozen=True)
class BalanceObservation:
    phase: str
    status_code: int | None
    balance: Decimal | None
    reported_cost: Decimal | None
    usage: dict[str, str]
    body_byte_count: int
    error: str | None = None

    def as_dict(self, *, reveal_details: bool = False) -> dict[str, object]:
        value: dict[str, object] = {
            "phase": self.phase,
            "status_code": self.status_code,
            "body_byte_count": self.body_byte_count,
            "error": self.error,
            "details_released": reveal_details,
        }
        if reveal_details:
            value.update(
                {
                    "balance": str(self.balance) if self.balance is not None else None,
                    "reported_cost": str(self.reported_cost) if self.reported_cost is not None else None,
                    "usage": dict(self.usage),
                }
            )
        return value


def _find_numeric_value(payload: object, keys: set[str]) -> Decimal | None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            normalized = str(key).strip().casefold()
            if normalized in keys:
                amount = _decimal_amount(value)
                if amount is not None:
                    return amount
        for value in payload.values():
            found = _find_numeric_value(value, keys)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _find_numeric_value(value, keys)
            if found is not None:
                return found
    return None


def _find_safe_usage(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict):
        return {}
    usage: object = payload.get("usage")
    if usage is None:
        usage = payload.get("data", {}).get("usage") if isinstance(payload.get("data"), dict) else None
    if not isinstance(usage, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in usage.items():
        amount = _decimal_amount(value)
        if amount is not None:
            result[str(key)] = str(amount)
    return result


def query_balance(
    task: dict[str, Any],
    api_config: ApiConfig,
    *,
    phase: str,
    session: requests.Session,
) -> BalanceObservation:
    """Query the provider balance without persisting its raw response body."""

    capabilities = provider_capabilities(api_config.provider_id)
    endpoint = capabilities.balance_endpoint
    if endpoint is None:
        return BalanceObservation(
            phase=phase,
            status_code=None,
            balance=None,
            reported_cost=None,
            usage={},
            body_byte_count=0,
            error="provider-balance-endpoint-not-documented",
        )
    try:
        response = session.get(
            f"{api_config.base_url}{endpoint}",
            headers={"Authorization": f"Bearer {api_config.api_key}", "Accept": "application/json"},
            timeout=BALANCE_QUERY_TIMEOUT,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        return BalanceObservation(
            phase=phase,
            status_code=None,
            balance=None,
            reported_cost=None,
            usage={},
            body_byte_count=0,
            error=_safe_api_error_value(str(exc)),
        )
    try:
        content = getattr(response, "content", b"")
        body_byte_count = len(content) if isinstance(content, bytes) else 0
        status_code = response.status_code if isinstance(response.status_code, int) else None
        try:
            body = response.json()
        except (TypeError, ValueError):
            body = None
        error = None
        if status_code is None or not 200 <= status_code < 300:
            error = safe_api_error_detail(response)
            if error is None and status_code is not None:
                error = f"balance HTTP {status_code}"
        return BalanceObservation(
            phase=phase,
            status_code=status_code,
            balance=_find_numeric_value(
                body,
                {"balance", "available_balance", "remaining_balance", "credit", "credits"},
            ),
            reported_cost=_find_numeric_value(
                body,
                {"cost", "charge", "debit", "fee", "spent", "total_cost", "amount_charged"},
            ),
            usage=_find_safe_usage(body),
            body_byte_count=body_byte_count,
            error=error,
        )
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def balance_request_summary(
    observation: BalanceObservation,
    *,
    reveal_details: bool = False,
) -> dict[str, object]:
    return observation.as_dict(reveal_details=reveal_details)


def _observed_debit(
    before: BalanceObservation | None,
    after: BalanceObservation | None,
) -> Decimal | None:
    if before is not None and after is not None and before.balance is not None and after.balance is not None:
        delta = before.balance - after.balance
        if delta >= 0:
            return delta
    return after.reported_cost if after is not None else None


def settle_quality_cost(
    task: dict[str, Any],
    *,
    before: BalanceObservation | None,
    after: BalanceObservation | None,
) -> dict[str, object]:
    """Record a local usage settlement and disable future high quality when needed."""

    threshold = normalize_quality_cost_threshold(task.get("quality_cost_threshold"))
    debit = _observed_debit(before, after)
    over_threshold = debit is not None and debit > threshold
    if over_threshold:
        gate = {
            "schema": "twilight.quality-cost-gate/v1",
            "high_quality_allowed": False,
            "reason": "quality-cost-threshold-exceeded",
            "threshold": str(threshold),
            "last_debit": str(debit),
            "last_task": str(task.get("logical_task_id") or ""),
            "last_model": str(task.get("model") or ""),
            "last_provider": str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id),
            "updated_at": utc_now(),
        }
        atomic_write_json(quality_cost_gate_path(), gate)
    details_released = bool(over_threshold)
    settlement: dict[str, object] = {
        "schema": "twilight.aipai-balance-audit/v1",
        "recorded_at": utc_now(),
        "task_file": relative_project_path(task["task_path"]),
        "logical_task_id": str(task.get("logical_task_id") or ""),
        "provider_id": str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id),
        "model": str(task.get("model") or ""),
        "threshold": str(threshold),
        "debit": str(debit) if details_released and debit is not None else None,
        "details_released": details_released,
        "balance_before": before.as_dict(reveal_details=details_released) if before is not None else None,
        "balance_after": after.as_dict(reveal_details=details_released) if after is not None else None,
        "high_quality_allowed_for_next_request": read_quality_cost_gate().get("high_quality_allowed") is True,
        "response_body_persisted": False,
    }
    append_json_line(balance_audit_path(task), settlement)
    append_dated_request_response_log(
        task,
        event="balance-settlement",
        client_request_id=None,
        response=settlement,
        outcome="threshold-exceeded" if over_threshold else "below-threshold-or-unavailable",
    )
    return settlement


def safe_revised_prompt_sha256(response: requests.Response) -> str | None:
    """Hash a provider-rewritten prompt without persisting the prompt text."""

    try:
        body = response.json()
    except (TypeError, ValueError):
        return None
    data = body.get("data") if isinstance(body, dict) else None
    candidate: object = None
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        candidate = data[0].get("revised_prompt")
    if candidate is None and isinstance(body, dict):
        candidate = body.get("revised_prompt")
    if not isinstance(candidate, str) or not candidate.strip():
        return None
    return sha256_bytes(candidate.encode("utf-8"))


def _is_retryable_request_exception(exc: requests.RequestException) -> bool:
    return isinstance(exc, (requests.Timeout, requests.ConnectionError))


def generation_response_error(response: requests.Response, *, operation_label: str = "生成") -> TransferError:
    detail = safe_api_error_detail(response)
    message = f"{operation_label} API HTTP {response.status_code}"
    if detail:
        message += f"：{detail}"
    message += "。"

    normalized = " ".join(safe_api_error_fields(response).values()).casefold()
    request_data_markers = (
        "图片 base64 数据不正确",
        "invalid base64",
        "base64 data is invalid",
        "invalid_request_error",
        "请求参数不正确",
    )
    non_retryable_status = 400 <= response.status_code < 500 and response.status_code not in {408, 429}
    if non_retryable_status or any(marker in normalized for marker in request_data_markers):
        return NonRetryableTransferError(message)
    return TransferError(message)


def raise_generation_response_error(response: requests.Response) -> None:
    raise generation_response_error(response)


def request_audit_path(task: dict[str, Any]) -> Path:
    manifest: Path = task["manifest"]
    suffix = "_下载恢复.json"
    if manifest.name.endswith(suffix):
        name = manifest.name[: -len(suffix)] + "_请求审计.jsonl"
    else:
        name = manifest.stem + "_请求审计.jsonl"
    return manifest.with_name(name)


def balance_audit_path(task: dict[str, Any]) -> Path:
    manifest: Path = task["manifest"]
    suffix = "_下载恢复.json"
    if manifest.name.endswith(suffix):
        name = manifest.name[: -len(suffix)] + "_余额审计.jsonl"
    else:
        name = manifest.stem + "_余额审计.jsonl"
    return manifest.with_name(name)


def request_input_hashes(
    task: dict[str, Any],
    snapshot: RequestSnapshot | None,
) -> tuple[str, list[str]]:
    if snapshot is not None:
        return snapshot.prompt_sha256, list(snapshot.reference_sha256)
    return sha256_file(task["prompt"]), [sha256_file(path) for path in task["references"]]


def generation_client_request_id(
    task: dict[str, Any],
    snapshot: RequestSnapshot | None = None,
) -> str:
    """Create a stable local correlation ID for retries of the same route."""

    prompt_sha256, reference_sha256 = request_input_hashes(task, snapshot)
    payload = {
        "logical_task_id": str(task.get("logical_task_id") or task.get("task_path") or "unknown"),
        "generation_identity": str(task.get("generation_identity") or "unknown"),
        "prompt_sha256": prompt_sha256,
        "reference_sha256": reference_sha256,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"twilight-{sha256_bytes(canonical.encode('utf-8')).lower()[:32]}"


def request_uses_base64(
    task: dict[str, Any],
    snapshot: RequestSnapshot | None = None,
) -> bool:
    """Report whether the concrete request body contains Base64 image data."""

    mode = str(task.get("mode") or "generate").strip().lower()
    if mode != "generate":
        return False
    if snapshot is not None:
        return bool(snapshot.reference_bytes)
    references = task.get("references")
    if not isinstance(references, (list, tuple)):
        references = task.get("reference_images")
    return bool(references) if isinstance(references, (list, tuple)) else False


def append_generation_exception_audit(
    task: dict[str, Any],
    exc: BaseException,
    *,
    outcome: str = "transport-error",
    retryable: bool,
    snapshot: RequestSnapshot | None = None,
    client_request_id: str | None = None,
    remote_observation: str = "unknown",
) -> None:
    """Persist a no-response event so transport failures are not lost between retries."""

    detail = _safe_api_error_value(str(exc))
    prompt_sha256, reference_sha256 = request_input_hashes(task, snapshot)
    client_request_id = client_request_id or generation_client_request_id(task, snapshot)
    capabilities = provider_capabilities(
        str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    )
    entry: dict[str, object] = {
        "schema": REQUEST_AUDIT_SCHEMA,
        "recorded_at": utc_now(),
        "task_file": relative_project_path(task["task_path"]),
        "endpoint": image_endpoint(task),
        "operation": str(task.get("mode") or "generate"),
        "transport": "multipart" if str(task.get("mode") or "generate") == "edit" else "json",
        "base64_used": request_uses_base64(task, snapshot),
        "model": require_string(task, "model"),
        "provider_id": capabilities.provider_id,
        "provider_capabilities_file": capabilities.record_path,
        "provider_capabilities_sha256": capabilities.record_sha256,
        "requested_size": str(task.get("size") or ""),
        **quality_audit_fields(task, capabilities),
        "http_response_received": False,
        "status_code": None,
        "response_body_byte_count": 0,
        "response_content_type": None,
        "error_type": type(exc).__name__,
        "error_code": None,
        "error_param": None,
        "safe_error_detail": detail,
        "client_request_id": client_request_id,
        "request_id": None,
        "revised_prompt_available": False,
        "revised_prompt_sha256": None,
        "remote_observation": remote_observation,
        "reference_responsibilities": task.get("reference_responsibilities", []),
        "reference_count": len(reference_sha256),
        "logical_request_budget": task.get("logical_request_budget"),
        "raw_response_body_persisted": False,
        "outcome": outcome,
        "retryable": retryable,
        "prompt_sha256": prompt_sha256,
        "reference_sha256": reference_sha256,
    }
    append_json_line(request_audit_path(task), entry)


def append_generation_response_audit(
    task: dict[str, Any],
    response: requests.Response,
    *,
    outcome: str,
    detail: str | None,
    retryable: bool,
    snapshot: RequestSnapshot | None = None,
    client_request_id: str | None = None,
    remote_observation: str | None = None,
) -> None:
    content = getattr(response, "content", b"")
    if not isinstance(content, bytes):
        content = b""
    headers = getattr(response, "headers", {})
    content_type = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
    error_fields = safe_api_error_fields(response)
    prompt_sha256, reference_sha256 = request_input_hashes(task, snapshot)
    client_request_id = client_request_id or generation_client_request_id(task, snapshot)
    capabilities = provider_capabilities(
        str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    )
    revised_prompt_sha256 = safe_revised_prompt_sha256(response)
    observation = remote_observation or (
        "result-url-received" if outcome == "result-url-received" else "http-response-received"
    )
    entry: dict[str, object] = {
        "schema": REQUEST_AUDIT_SCHEMA,
        "recorded_at": utc_now(),
        "task_file": relative_project_path(task["task_path"]),
        "endpoint": image_endpoint(task),
        "operation": str(task.get("mode") or "generate"),
        "transport": "multipart" if str(task.get("mode") or "generate") == "edit" else "json",
        "base64_used": request_uses_base64(task, snapshot),
        "model": require_string(task, "model"),
        "provider_id": capabilities.provider_id,
        "provider_capabilities_file": capabilities.record_path,
        "provider_capabilities_sha256": capabilities.record_sha256,
        "requested_size": str(task.get("size") or ""),
        **quality_audit_fields(task, capabilities),
        "http_response_received": True,
        "status_code": response.status_code,
        "response_body_byte_count": len(content),
        "response_content_type": str(content_type).split(";", 1)[0].strip().lower(),
        "error_type": error_fields.get("type"),
        "error_code": error_fields.get("code"),
        "error_param": error_fields.get("param"),
        "safe_error_detail": detail,
        "client_request_id": client_request_id,
        "request_id": safe_response_request_id(response),
        "revised_prompt_available": revised_prompt_sha256 is not None,
        "revised_prompt_sha256": revised_prompt_sha256,
        "remote_observation": observation,
        "reference_responsibilities": task.get("reference_responsibilities", []),
        "reference_count": len(reference_sha256),
        "logical_request_budget": task.get("logical_request_budget"),
        "raw_response_body_persisted": False,
        "outcome": outcome,
        "retryable": retryable,
        "prompt_sha256": prompt_sha256,
        "reference_sha256": reference_sha256,
    }
    append_json_line(request_audit_path(task), entry)


def audit_response_or_raise(
    task: dict[str, Any],
    response: requests.Response,
    *,
    error: TransferError,
    outcome: str,
    detail: str | None,
    snapshot: RequestSnapshot | None = None,
    client_request_id: str | None = None,
    remote_observation: str | None = None,
) -> None:
    try:
        append_generation_response_audit(
            task,
            response,
            outcome=outcome,
            detail=detail,
            retryable=not isinstance(error, (NonRetryableTransferError, RemoteUnknownError)),
            snapshot=snapshot,
            client_request_id=client_request_id,
            remote_observation=remote_observation,
        )
    except OSError as audit_error:
        raise TransferError(f"{error} 安全响应审计写入失败：{audit_error}") from audit_error
    raise error


def validate_api_base_url(raw: str, expected_host: str) -> str:
    parsed = urlparse(raw.rstrip("/"))
    if parsed.scheme != "https" or parsed.hostname != expected_host or parsed.port not in {None, 443}:
        raise ConfigError("API Base URL 与任务白名单不一致。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError("API Base URL 不得包含凭证、查询或片段。")
    if parsed.path != "/v1":
        raise ConfigError("API Base URL 路径必须是 /v1。")
    return raw.rstrip("/")


def validate_local_api_config(task: dict[str, Any], dotenv: dict[str, str]) -> ApiConfig:
    base_key = require_string(task, "base_url_env")
    key_key = require_string(task, "api_key_env")
    base_url = validate_api_base_url(
        dotenv.get(base_key, "").strip(), require_string(task, "api_host")
    )
    api_key = dotenv.get(key_key, "").strip()
    if not api_key:
        raise ConfigError(f"本地配置缺少 {key_key}。")
    expected_key_hash = require_string(task, "api_key_sha256").lower()
    actual_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    if actual_key_hash != expected_key_hash:
        raise ConfigError("API Key 指纹与任务白名单不一致。")
    provider_id = str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id).strip()
    capabilities = provider_capabilities(provider_id)
    task_model = require_string(task, "model")
    allowed_models = {capabilities.model}
    if provider_id == AI_PAI_CAPABILITIES.provider_id:
        # Keep the capability profile's historical model as a recovery
        # baseline while allowing new tasks to use the strategy default.
        allowed_models.add(DEFAULT_MODEL)
    if task_model not in allowed_models:
        allowed_models_text = "、".join(sorted(allowed_models))
        raise ConfigError(
            f"任务模型 {task_model} 未登记在 Provider 能力档案中；"
            f"当前 {provider_id} 允许 {allowed_models_text}。"
        )
    return ApiConfig(base_url=base_url, api_key=api_key, provider_id=provider_id)


def quality_cost_gate_path() -> Path:
    return _runtime_log_path(QUALITY_COST_GATE_FILENAME)


def read_quality_cost_gate() -> dict[str, Any]:
    """Read the durable high-quality switch; malformed state fails closed."""

    path = quality_cost_gate_path()
    if not path.is_file():
        return {
            "high_quality_allowed": True,
            "reason": "no-observed-charge-over-threshold",
        }
    try:
        value = load_json(path)
    except (ConfigError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "high_quality_allowed": False,
            "reason": f"quality-cost-gate-unreadable:{type(exc).__name__}",
        }
    if value.get("high_quality_allowed") is not True:
        return {
            **value,
            "high_quality_allowed": False,
            "reason": str(value.get("reason") or "quality-cost-threshold-exceeded"),
        }
    return value


def requested_provider_quality(task: dict[str, Any]) -> str | None:
    value = task.get("quality")
    if value is None:
        return None
    return _enum_value(value, API_QUALITY_VALUES, "quality")


def effective_provider_quality(
    task: dict[str, Any],
    capabilities: ProviderCapabilities,
    *,
    mode: str | None = None,
) -> tuple[str | None, str | None]:
    """Return (requested/effective quality, suppression reason)."""

    requested = requested_provider_quality(task)
    if requested is None:
        return None, None
    selected_mode = mode or str(task.get("mode") or "generate").strip().lower()
    values = capabilities.edit_quality_values if selected_mode == "edit" else capabilities.generate_quality_values
    if not capabilities.quality_field or requested not in values:
        supported = ", ".join(values) or "未登记"
        raise ConfigError(
            f"Provider {capabilities.provider_id} 的 {selected_mode} 路线不接受 quality={requested!r}；"
            f"已登记值：{supported}。"
        )
    if requested == "high" and read_quality_cost_gate().get("high_quality_allowed") is not True:
        return None, "quality-cost-threshold-exceeded"
    return requested, None


def quality_audit_fields(
    task: dict[str, Any],
    capabilities: ProviderCapabilities | None = None,
) -> dict[str, object]:
    selected = capabilities or provider_capabilities(
        str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    )
    requested = requested_provider_quality(task)
    effective, reason = effective_provider_quality(task, selected)
    return {
        "quality_requested": requested,
        "quality_effective": effective,
        "quality_suppressed": reason is not None,
        "quality_suppressed_reason": reason,
    }


def build_generation_payload(
    task: dict[str, Any],
    snapshot: RequestSnapshot,
    capabilities: ProviderCapabilities,
) -> dict[str, object]:
    """Build only the payload supported by the selected provider contract."""

    if len(snapshot.reference_sha256) != len(set(snapshot.reference_sha256)):
        raise ConfigError("同一逻辑请求不得重复附带同一内容的参考图。")
    budget = task.get("logical_request_budget")
    if isinstance(budget, dict):
        limit = budget.get("max_references_per_request")
        if isinstance(limit, int) and len(snapshot.reference_bytes) > limit:
            raise ConfigError("当前请求超过 logical_request_budget.max_references_per_request。")
    if len(snapshot.reference_bytes) > capabilities.max_reference_images:
        raise ConfigError(
            f"Provider {capabilities.provider_id} 最多接受 "
            f"{capabilities.max_reference_images} 张参考图，当前为 {len(snapshot.reference_bytes)} 张。"
        )
    if snapshot.reference_bytes and capabilities.reference_encoding != "data-uri":
        raise ConfigError(
            f"Provider {capabilities.provider_id} 的参考图编码 {capabilities.reference_encoding}"
            " 尚未接入安全适配器。"
        )
    payload: dict[str, object] = {
        "model": require_string(task, "model"),
        "prompt": snapshot.prompt_text,
        "n": 1,
        "size": require_string(task, "size"),
        "response_format": "url",
    }
    # TaskSpec 的清晰度档位必须进入生成端请求。此前它只被记录在任务
    # 指纹和编辑表单，生成路线会静默落回 Provider 默认的 1K。
    if task.get("size_tier") is not None:
        payload["size_tier"] = str(task["size_tier"])
    effective_quality, _suppression_reason = effective_provider_quality(
        task, capabilities, mode="generate"
    )
    if effective_quality is not None:
        assert capabilities.quality_field is not None
        payload[capabilities.quality_field] = effective_quality
    for field, value in capabilities.request_fixed_fields:
        # BOFT documents ``resolution`` as effective only for ratio sizes;
        # explicit WxH requests must not receive that field.
        if field == "resolution" and ":" not in str(payload["size"]):
            continue
        payload[field] = value
    if snapshot.reference_bytes:
        payload[capabilities.reference_field] = [
            make_reference_data_uri(path, source)
            for path, source in zip(task["references"], snapshot.reference_bytes, strict=True)
        ]
    return payload


def build_edit_multipart_request(
    task: dict[str, Any],
    snapshot: RequestSnapshot,
    capabilities: ProviderCapabilities,
) -> tuple[dict[str, str], list[tuple[str, tuple[str, bytes, str]]]]:
    """Build the documented edit contract without converting files to Base64."""

    if len(snapshot.reference_sha256) != len(set(snapshot.reference_sha256)):
        raise ConfigError("同一逻辑请求不得重复附带同一内容的参考图。")
    budget = task.get("logical_request_budget")
    if isinstance(budget, dict):
        limit = budget.get("max_references_per_request")
        if isinstance(limit, int) and len(snapshot.reference_bytes) > limit:
            raise ConfigError("当前请求超过 logical_request_budget.max_references_per_request。")
    if capabilities.edit_reference_encoding != "multipart":
        raise ConfigError(
            f"Provider {capabilities.provider_id} 的编辑参考图编码尚未登记为 multipart。"
        )
    if len(snapshot.reference_bytes) > capabilities.edit_max_reference_images:
        raise ConfigError(
            f"Provider {capabilities.provider_id} 编辑路线最多接受 "
            f"{capabilities.edit_max_reference_images} 张参考图，当前为 {len(snapshot.reference_bytes)} 张。"
        )
    for path, source in zip(task["references"], snapshot.reference_bytes, strict=True):
        if len(source) > capabilities.edit_max_image_bytes:
            raise ConfigError(
                f"编辑参考图超过 {capabilities.edit_max_image_bytes} bytes 单张上限：{path}"
            )
    form = {
        "model": require_string(task, "model"),
        "prompt": snapshot.prompt_text,
        "n": "1",
        "size": require_string(task, "size"),
        "response_format": "url",
    }
    if task.get("size_tier") is not None:
        form["size_tier"] = str(task["size_tier"])
    effective_quality, _suppression_reason = effective_provider_quality(
        task, capabilities, mode="edit"
    )
    if effective_quality is not None:
        assert capabilities.quality_field is not None
        form[capabilities.quality_field] = effective_quality
    files = [
        (
            capabilities.edit_reference_field,
            (path.name, source, mime_type(path)),
        )
        for path, source in zip(task["references"], snapshot.reference_bytes, strict=True)
    ]
    return form, files


def build_provider_headers(
    api_config: ApiConfig,
    client_request_id: str,
    *,
    mode: str = "generate",
) -> dict[str, str]:
    capabilities = provider_capabilities(api_config.provider_id)
    headers = {
        "Authorization": f"Bearer {api_config.api_key}",
    }
    if mode == "generate":
        headers["Content-Type"] = "application/json"
    elif mode != "edit":
        raise ConfigError(f"未知请求模式：{mode}")
    if capabilities.supports_idempotency_key:
        if not capabilities.idempotency_header:
            raise ConfigError(f"Provider {capabilities.provider_id} 声明幂等键支持但未登记请求头。")
        headers[capabilities.idempotency_header] = client_request_id
    return headers


def request_generation(
    task: dict[str, Any],
    api_config: ApiConfig,
    snapshot: RequestSnapshot,
) -> str:
    capabilities = provider_capabilities(api_config.provider_id)
    mode = str(task.get("mode") or "generate").strip().lower()
    payload = build_generation_payload(task, snapshot, capabilities) if mode == "generate" else None
    form: dict[str, str] | None = None
    files: list[tuple[str, tuple[str, bytes, str]]] | None = None
    if mode == "edit":
        form, files = build_edit_multipart_request(task, snapshot, capabilities)
    client_request_id = generation_client_request_id(task, snapshot)
    session = requests.Session()
    session.trust_env = False
    endpoint = image_endpoint(task)
    operation_label = image_operation_label(task)
    balance_before = query_balance(
        task,
        api_config,
        phase="before",
        session=session,
    )
    append_dated_request_response_log(
        task,
        event="balance-before",
        client_request_id=client_request_id,
        response=balance_request_summary(balance_before),
        outcome="balance-queried" if balance_before.status_code is not None else "balance-unavailable",
    )
    dated_request = request_event_summary(task, api_config, snapshot, endpoint, mode, payload)
    append_dated_request_response_log(
        task,
        event="generation-request",
        client_request_id=client_request_id,
        request=dated_request,
        outcome="sent",
    )
    try:
        try:
            request_kwargs: dict[str, Any] = {
                "headers": build_provider_headers(api_config, client_request_id, mode=mode),
                "timeout": (10, 600),
                "allow_redirects": False,
            }
            if mode == "generate":
                request_kwargs["json"] = payload
            else:
                request_kwargs["data"] = form
                request_kwargs["files"] = files
            response = session.post(f"{api_config.base_url}{endpoint}", **request_kwargs)
        except requests.RequestException as exc:
            try:
                append_generation_exception_audit(
                    task,
                    exc,
                    retryable=False,
                    snapshot=snapshot,
                    client_request_id=client_request_id,
                    remote_observation="unknown",
                )
            except OSError as audit_error:
                raise RemoteUnknownError(
                    f"{operation_label} 请求未收到响应，且安全请求审计写入失败：{audit_error}",
                    client_request_id=client_request_id,
                    audit_persisted=False,
                ) from audit_error
            append_dated_request_response_log(
                task,
                event="generation-transport-error",
                client_request_id=client_request_id,
                response={
                    "http_response_received": False,
                    "status_code": None,
                    "error_type": type(exc).__name__,
                    "safe_error_detail": _safe_api_error_value(str(exc)),
                    "outcome": "transport-error",
                },
                outcome="transport-error",
            )
            raise RemoteUnknownError(
                f"{operation_label} 请求未收到 HTTP 响应；远端是否已生成未知，必须先核对后才能重试。",
                client_request_id=client_request_id,
            ) from exc
        if 300 <= response.status_code < 400:
            error = TransferError(f"{operation_label} API 返回重定向，拒绝。")
            response_summary = response_event_summary(response, outcome="redirect-rejected", detail=f"{operation_label} API 返回重定向，拒绝")
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="redirect-rejected")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="redirect-rejected",
                detail=f"{operation_label} API 返回重定向，拒绝",
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="http-response-received",
            )
        if response.status_code not in capabilities.success_status_codes:
            detail = safe_api_error_detail(response)
            error = generation_response_error(response, operation_label=operation_label)
            response_summary = response_event_summary(response, outcome="http-error", detail=detail)
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="http-error")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="http-error",
                detail=detail,
                snapshot=snapshot,
                client_request_id=client_request_id,
            )
        try:
            body = response.json()
        except ValueError as exc:
            error = RemoteUnknownError(
                f"{operation_label} API HTTP 200，但响应不是 JSON；远端结果未知。",
                client_request_id=client_request_id,
            )
            response_summary = response_event_summary(response, outcome="invalid-json-response", detail=str(error))
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="invalid-json-response")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="invalid-json-response",
                detail=str(error),
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="unknown",
            )
            raise error from exc
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            error = RemoteUnknownError(
                f"{operation_label}响应 data 必须恰好包含一项；远端结果未知。",
                client_request_id=client_request_id,
            )
            response_summary = response_event_summary(response, outcome="invalid-data-shape", detail=str(error))
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="invalid-data-shape")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="invalid-data-shape",
                detail=str(error),
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="unknown",
            )
        result_url = data[0].get("url")
        if not isinstance(result_url, str) or not result_url:
            error = RemoteUnknownError(
                f"{operation_label}响应缺少图片 URL；远端结果未知。",
                client_request_id=client_request_id,
            )
            response_summary = response_event_summary(response, outcome="missing-result-url", detail=str(error))
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="missing-result-url")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="missing-result-url",
                detail=str(error),
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="unknown",
            )
        try:
            validated_url = validate_url(
                result_url,
                # Keep the task field as historical observation metadata; it
                # must not constrain a provider's result host or path.
                allowed_host=str(task.get("download_host") or "").strip() or None,
            )
        except TransferError as exc:
            error = RemoteUnknownError(
                f"{operation_label}响应的图片 URL 未通过传输安全校验；远端结果未知。",
                client_request_id=client_request_id,
            )
            response_summary = response_event_summary(response, outcome="invalid-result-url", detail=str(exc))
            append_dated_request_response_log(task, event="generation-response", client_request_id=client_request_id, response=response_summary, outcome="invalid-result-url")
            audit_response_or_raise(
                task,
                response,
                error=error,
                outcome="invalid-result-url",
                detail=str(exc),
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="unknown",
            )
            raise error from exc
        try:
            append_generation_response_audit(
                task,
                response,
                outcome="result-url-received",
                detail=None,
                retryable=False,
                snapshot=snapshot,
                client_request_id=client_request_id,
                remote_observation="result-url-received",
            )
        except OSError as audit_error:
            raise TransferError(f"{operation_label} 成功响应安全请求审计写入失败：{audit_error}") from audit_error
        response_summary = response_event_summary(
            response,
            outcome="result-url-received",
            detail=None,
            result_url=validated_url,
        )
        append_dated_request_response_log(
            task,
            event="generation-response",
            client_request_id=client_request_id,
            response=response_summary,
            result_url=validated_url,
            outcome="result-url-received",
        )
        return validated_url
    finally:
        balance_after: BalanceObservation | None = None
        try:
            balance_after = query_balance(
                task,
                api_config,
                phase="after",
                session=session,
            )
            append_dated_request_response_log(
                task,
                event="balance-after",
                client_request_id=client_request_id,
                response=balance_request_summary(balance_after),
                outcome="balance-queried" if balance_after.status_code is not None else "balance-unavailable",
            )
        except Exception as exc:  # pragma: no cover - defensive finalization path
            balance_after = BalanceObservation(
                phase="after",
                status_code=None,
                balance=None,
                reported_cost=None,
                usage={},
                body_byte_count=0,
                error=_safe_api_error_value(str(exc)) or type(exc).__name__,
            )
            try:
                append_dated_request_response_log(
                    task,
                    event="balance-after",
                    client_request_id=client_request_id,
                    response=balance_request_summary(balance_after),
                    outcome="balance-unavailable",
                )
            except OSError:
                pass
        try:
            settle_quality_cost(task, before=balance_before, after=balance_after)
        except Exception as exc:  # pragma: no cover - billing audit must not corrupt delivery state
            try:
                append_dated_request_response_log(
                    task,
                    event="balance-settlement-error",
                    client_request_id=client_request_id,
                    response={
                        "details_released": False,
                        "error": _safe_api_error_value(str(exc)) or type(exc).__name__,
                        "response_body_persisted": False,
                    },
                    outcome="billing-audit-error",
                )
            except OSError:
                pass
        session.close()


def new_manifest(
    task: dict[str, Any],
    result_url: str,
    snapshot: RequestSnapshot | None = None,
) -> dict[str, object]:
    prompt_sha256, reference_sha256 = request_input_hashes(task, snapshot)
    capabilities = provider_capabilities(
        str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
    )
    return {
        "schema": MANIFEST_SCHEMA,
        "created_at": utc_now(),
        "task_file": relative_project_path(task["task_path"]),
        "mode": str(task.get("mode") or "generate"),
        "provider_id": capabilities.provider_id,
        "model": require_string(task, "model"),
        "provider_capabilities_file": capabilities.record_path,
        "provider_capabilities_sha256": capabilities.record_sha256,
        "endpoint": image_endpoint(task),
        "preflight_file": relative_project_path(task["preflight"]),
        "output": relative_project_path(task["output_path"]),
        "result_url": result_url,
        "requested_size": require_string(task, "size"),
        "actual_output": None,
        "output_size_observation": {
            "requested_size": require_string(task, "size"),
            "actual_size": None,
            "matches_requested": None,
            "source": capabilities.actual_size_source,
            "drift_policy": capabilities.drift_detection,
        },
        "prompt_sha256": prompt_sha256,
        "reference_sha256": reference_sha256,
        "download_attempts": [],
        "status": "url-received",
    }


def update_manifest_attempts(path: Path, manifest: dict[str, object], attempts: list[dict[str, object]]) -> None:
    manifest["download_attempts"] = attempts
    manifest["updated_at"] = utc_now()
    atomic_write_json(path, manifest)


def ensure_recovery_manifest(task: dict[str, Any]) -> dict[str, object]:
    """Rebuild a missing manifest from the durably stored result URL.

    The URL is persisted in the attempt state before the manifest is written,
    so an interruption between those two writes remains recoverable without a
    second provider request.
    """

    manifest_path = task["manifest"]
    if manifest_path.is_file():
        return load_json(manifest_path)
    try:
        attempt_state = load_attempt_state(task)
    except (ConfigError, OSError) as exc:
        raise ConfigError(f"缺少恢复清单，且无法读取生成尝试状态：{exc}") from exc
    attempts = attempt_state.get("attempts", [])
    result_url = next(
        (
            item.get("result_url")
            for item in reversed(attempts)
            if isinstance(item, dict)
            and isinstance(item.get("result_url"), str)
            and item.get("result_url")
        ),
        None,
    )
    if not isinstance(result_url, str):
        raise ConfigError("恢复清单不存在，生成尝试状态也没有可恢复的图片 URL。")
    manifest = new_manifest(task, result_url)
    atomic_write_json(manifest_path, manifest)
    return manifest


def execute(task: dict[str, Any], dotenv: dict[str, str]) -> ImageMetadata:
    with request_budget.execution_lock(RUNTIME_LOG_DIR, task):
        return _execute_with_delivery_lock(task, dotenv)


def _execute_with_delivery_lock(task: dict[str, Any], dotenv: dict[str, str]) -> ImageMetadata:
    lock_path = task["run_lock"]
    lock = acquire_run_lock(lock_path)
    try:
        refreshed = load_task(
            task["task_path"],
            require_archive_target=bool(task.get("require_archive_target")),
        )
        if refreshed["generation_identity"] != task["generation_identity"]:
            raise ConfigError("任务 JSON 在加锁前后改变了逻辑任务、模型或结构执行路线，拒绝外发。")
        if refreshed["run_lock"] != lock_path:
            raise ConfigError("任务 JSON 在加锁前后派生出不同锁路径，拒绝外发。")
        if request_budget.identity(refreshed) != request_budget.identity(task):
            raise ConfigError("加锁后交付预算身份改变，拒绝外发。")
        validate_preflight_for_execute(refreshed)
        api_config = validate_local_api_config(refreshed, dotenv)
        snapshot = capture_request_snapshot(refreshed)
        return _execute_locked(refreshed, api_config, snapshot)
    finally:
        release_run_lock(lock)


def _execute_locked(
    task: dict[str, Any],
    api_config: ApiConfig,
    snapshot: RequestSnapshot,
) -> ImageMetadata:
    validate_preflight_for_execute(task)
    output = task["output_path"]
    part = output.with_suffix(output.suffix + ".part")
    for path, label in ((output, "正式输出"), (part, ".part"), (task["manifest"], "恢复清单")):
        if path.exists():
            raise ConfigError(f"{label} 已存在，拒绝重复模型调用：{path}")
    validate_model_execution_route(task)
    attempt_state, attempt_number = reserve_generation_attempt(task)
    try:
        record_task_stage(
            PROJECT_ROOT,
            task,
            stage=require_string(task, "active_stage"),
            attempts_completed=attempt_number,
            action="model-call-started",
            reason="model request entered the active stage",
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(str(exc)) from exc
    try:
        result_url = request_generation(task, api_config, snapshot)
    except RemoteUnknownError as exc:
        finish_generation_attempt(
            task,
            attempt_state,
            attempt_number,
            "remote-unknown",
            remote_observation="unknown",
            client_request_id=exc.client_request_id,
        )
        try:
            transition_task_state(
                PROJECT_ROOT,
                task,
                "RECONCILIATION_REQUIRED",
                reason="remote generation outcome unknown; provider result must be reconciled",
                conflicts=[
                    "模型请求没有可确认的最终结果；禁止直接重新提交相同路线。",
                    f"client_request_id={exc.client_request_id}",
                    str(exc),
                ],
                output_path=output,
            )
        except (ExecutionStateError, ExecutionStateConflict) as state_error:
            raise ConfigError(
                f"模型请求结果未知，且无法写入 RECONCILIATION_REQUIRED：{state_error}"
            ) from state_error
        raise
    except Exception:
        finish_generation_attempt(task, attempt_state, attempt_number, "request-failed")
        try:
            transition_task_state(
                PROJECT_ROOT,
                task,
                "DESIGN",
                reason=require_string(task, "request_failed_stage"),
                authorization_status="absent",
            )
        except (ExecutionStateError, ExecutionStateConflict) as state_error:
            raise ConfigError(
                f"模型请求失败，且无法安全回收执行状态：{state_error}"
            ) from state_error
        raise
    # Persist the provider URL and recovery manifest before closing the
    # network attempt.  A process stop in this window leaves enough durable
    # information for ``--resume-download`` to continue without another model
    # request.
    latest_attempt = attempt_state["attempts"][-1]
    latest_attempt["result_url"] = result_url
    latest_attempt["status"] = "result-url-received"
    attempt_state["updated_at"] = utc_now()
    atomic_write_json(task["attempt_state"], attempt_state)
    manifest = new_manifest(task, result_url, snapshot)
    atomic_write_json(task["manifest"], manifest)
    finish_generation_attempt(task, attempt_state, attempt_number, "result-url-received")
    try:
        transition_task_state(
            PROJECT_ROOT,
            task,
            "GENERATED",
            reason=require_string(task, "url_received_stage"),
            model_review_verdict="not_run",
            output_path=output,
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(f"已收到模型 URL，但无法安全推进 GENERATED：{exc}") from exc
    def callback(attempts: list[dict[str, object]]) -> None:
        update_manifest_attempts(task["manifest"], manifest, attempts)

    try:
        metadata, attempts = reliable_download(
            result_url,
            output,
            task=task,
            allowed_host=str(task.get("download_host") or "").strip() or None,
            max_attempts=task["download_attempts"],
            require_square=requested_size_requires_square(task),
            on_attempt=callback,
        )
    except DownloadFailure:
        finish_generation_attempt(task, attempt_state, attempt_number, "download-incomplete")
        manifest["status"] = "download-incomplete"
        atomic_write_json(task["manifest"], manifest)
        try:
            record_task_stage(
                PROJECT_ROOT,
                task,
                stage=require_string(task, "download_failed_stage"),
                output_path=output,
                action="download-incomplete",
                reason="model URL exists but local original image was not delivered",
            )
        except (ExecutionStateError, ExecutionStateConflict) as exc:
            raise ConfigError(f"下载失败且无法写入执行阶段：{exc}") from exc
        raise
    output = task["output_path"]
    manifest["output"] = relative_project_path(output)
    manifest["status"] = "downloaded"
    manifest["image"] = metadata.as_dict()
    requested_size = require_string(task, "size").lower()
    actual_size = f"{metadata.width}x{metadata.height}"
    manifest["actual_output"] = metadata.as_dict()
    manifest["output_size_observation"] = {
        "requested_size": requested_size,
        "actual_size": actual_size,
        "matches_requested": requested_size == actual_size,
        "source": provider_capabilities(
            str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
        ).actual_size_source,
        "drift_policy": provider_capabilities(
            str(task.get("provider_id") or AI_PAI_CAPABILITIES.provider_id)
        ).drift_detection,
    }
    manifest["download_attempts"] = attempts
    atomic_write_json(task["manifest"], manifest)
    finish_generation_attempt(task, attempt_state, attempt_number, "downloaded")
    try:
        record_task_stage(
            PROJECT_ROOT,
            task,
            stage=require_string(task, "downloaded_stage"),
            output_path=output,
            action="model-original-delivered",
            reason="local model original image is complete and awaiting view_image review",
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(f"原图已落盘，但无法写入执行阶段：{exc}") from exc
    return metadata


def resume_download(task: dict[str, Any]) -> ImageMetadata:
    manifest = ensure_recovery_manifest(task)
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ConfigError("恢复清单 schema 无效。")
    if manifest.get("task_file") != relative_project_path(task["task_path"]):
        raise ConfigError("恢复清单不属于当前任务文件。")
    if manifest.get("preflight_file") != relative_project_path(task["preflight"]):
        raise ConfigError("恢复清单的预检路径不一致。")
    if manifest.get("output") != relative_project_path(task["output_path"]):
        raise ConfigError("恢复清单的输出路径不一致。")
    if manifest.get("prompt_sha256") != sha256_file(task["prompt"]):
        raise ConfigError("恢复清单的 Prompt SHA-256 不一致。")
    result_url = manifest.get("result_url")
    if not isinstance(result_url, str):
        raise ConfigError("恢复清单缺少图片 URL。")
    try:
        # Validate the URL even when a complete output already exists.  The
        # existing-output branch intentionally skips network I/O, but it must
        # not silently accept a tampered or malformed recovery manifest.
        validate_url(
            result_url,
            allowed_host=str(task.get("download_host") or "").strip() or None,
        )
    except TransferError as exc:
        raise ConfigError(f"恢复清单图片 URL 不安全：{exc}") from exc
    expected_references = [str(value).upper() for value in task.get("reference_sha256", [])]
    manifest_references = manifest.get("reference_sha256")
    if manifest_references is not None and manifest_references != expected_references:
        raise ConfigError("恢复清单的参考图 SHA-256 与当前任务不一致。")
    try:
        # A process may stop after the validated bytes were atomically moved
        # into the final output but before the state projection recorded their
        # SHA-256.  Recovery is the only path allowed to adopt that output;
        # it validates the complete image below and then refreshes the state
        # hash through record_task_stage.
        state = verify_task_state(
            PROJECT_ROOT,
            task,
            require_projection=True,
            allow_unhashed_output=True,
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(str(exc)) from exc
    if state["state"] == "READY" and state.get("model_call_in_flight") and manifest.get("status") == "url-received":
        try:
            state = transition_task_state(
                PROJECT_ROOT,
                task,
                "GENERATED",
                reason="恢复模型 URL 后进入静态下载；未发起新的模型调用",
                model_review_verdict="not_run",
                output_path=task["output_path"],
            )
        except (ExecutionStateError, ExecutionStateConflict) as exc:
            raise ConfigError(f"恢复下载前无法收口 GENERATED 状态：{exc}") from exc
    if state["state"] != "GENERATED" or state["model_call_allowed"] is not False:
        raise ConfigError("只有 GENERATED/NO 状态允许恢复静态下载。")

    prior_attempts = manifest.get("download_attempts", [])
    if not isinstance(prior_attempts, list):
        raise ConfigError("恢复清单的 download_attempts 格式无效。")

    output = task["output_path"]
    part = output.with_suffix(output.suffix + ".part")
    if output.is_file():
        if part.exists():
            raise ConfigError("正式输出与 .part 临时文件同时存在，无法安全判断恢复结果。")
        try:
            metadata = validate_image(output, require_square=requested_size_requires_square(task))
        except TransferError as exc:
            raise ConfigError(f"已有输出文件无法通过完整图片校验，拒绝覆盖或重新下载：{exc}") from exc
        manifest_image = manifest.get("image")
        if isinstance(manifest_image, dict) and manifest_image.get("sha256") is not None:
            expected_output_sha256 = require_sha256_value(
                manifest_image.get("sha256"),
                "恢复清单.image.sha256",
            )
            if metadata.sha256 != expected_output_sha256:
                raise ConfigError("已有输出文件与恢复清单记录的图片 SHA-256 不一致。")
        attempts = []
    else:
        def callback(attempts: list[dict[str, object]]) -> None:
            update_manifest_attempts(task["manifest"], manifest, prior_attempts + attempts)

        metadata, attempts = reliable_download(
            result_url,
            output,
            task=task,
            allowed_host=str(task.get("download_host") or "").strip() or None,
            max_attempts=task["download_attempts"],
            require_square=requested_size_requires_square(task),
            on_attempt=callback,
        )
    manifest["output"] = relative_project_path(task["output_path"])
    manifest["status"] = "downloaded-after-resume"
    manifest["image"] = metadata.as_dict()
    manifest["download_attempts"] = prior_attempts + attempts
    atomic_write_json(task["manifest"], manifest)
    attempt_state = load_attempt_state(task)
    if attempt_state["attempts_completed"]:
        finish_generation_attempt(task, attempt_state, attempt_state["attempts_completed"], "downloaded")
    try:
        record_task_stage(
            PROJECT_ROOT,
            task,
            stage=require_string(task, "downloaded_stage"),
            output_path=task["output_path"],
            action="download-resumed",
            reason="static image URL download resumed without a new model call",
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(f"恢复下载完成，但无法写入执行阶段：{exc}") from exc
    return metadata


def _fresh_context_image_dimensions(path: Path) -> dict[str, int]:
    try:
        with Image.open(path) as image:
            width, height = image.size
    except (UnidentifiedImageError, OSError) as exc:
        raise ConfigError(f"无法读取模型原图尺寸，不能建立图片句柄：{path}") from exc
    if width <= 0 or height <= 0:
        raise ConfigError(f"模型原图尺寸无效，不能建立图片句柄：{path}")
    return {"width": int(width), "height": int(height)}


def _prepare_fresh_context_image_handle(
    task: dict[str, Any],
    review: dict[str, Any],
) -> dict[str, Any]:
    """把审核读图声明绑定到真实输出文件的不可变元数据。"""

    budget = review.get("image_read_budget")
    original = review.get("original_image")
    if not isinstance(budget, dict) or not isinstance(original, dict):
        raise ConfigError("v2 fresh-context 审核缺少图片句柄所需字段。")
    source_sha256 = require_sha256_value(original.get("sha256"), "fresh-context.original_image.sha256")
    read_count = sum(
        len(budget.get(field, []))
        for field in ("full_image_reads", "grid_crops", "micro_crops")
    )
    declared = budget.get("image_handle")
    if declared is not None:
        if not isinstance(declared, dict):
            raise ConfigError("image_read_budget.image_handle 必须是对象。")
        validate_json_schema(declared, IMAGE_HANDLE_SCHEMA_PATH, "ImageHandle")
        try:
            normalized = validate_registered_image_handle(
                declared,
                expected_path=task["output_path"],
                expected_sha256=source_sha256,
                expected_read_count=read_count,
            )
        except ImageHandleError as exc:
            raise ConfigError(f"image_read_budget.image_handle 无效：{exc}") from exc
        return normalized

    handle = build_image_handle(
        task["output_path"],
        purpose="model-original-pixel-review",
        reader="fresh-context-review",
        read_count=read_count,
        dimensions=_fresh_context_image_dimensions(task["output_path"]),
        sha256=source_sha256,
    )
    budget["image_handle"] = handle
    return handle


def apply_fresh_context_review(task: dict[str, Any], review_path: Path) -> str:
    # Validate and canonicalize the review path before reading it or creating
    # the adjacent image-handle sidecar.  Resolving only after the write let a
    # project-external path (including a symlink) cause an external write
    # before the safety check rejected the review.
    review_path = review_path.resolve()
    try:
        relative_review_path = relative_project_path(review_path)
    except ValueError as exc:
        raise ConfigError("review_file 必须位于项目目录内。") from exc
    try:
        execution_state = verify_task_state(PROJECT_ROOT, task, require_projection=True)
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(str(exc)) from exc
    if execution_state["state"] != "GENERATED" or execution_state["model_call_allowed"] is not False:
        raise ConfigError("只有 GENERATED/NO 状态允许写入独立像素审核。")
    if not task["output_path"].is_file():
        raise ConfigError("独立像素审核前必须存在本地模型原图。")
    review = load_json(review_path)
    validate_json_schema(review, FRESH_CONTEXT_REVIEW_SCHEMA_PATH, "FreshContextReview")
    if review.get("schema") != "twilight.fresh-context-visual-review/v2":
        raise ConfigError("新审核必须使用 twilight.fresh-context-visual-review/v2；历史 v1 仅兼容读取。")
    image_handle = _prepare_fresh_context_image_handle(task, review)
    checks = task["prompt_package"].get("binary_checks")
    if not isinstance(checks, list):
        raise ConfigError("PromptPackage.binary_checks 格式无效。")
    quality_bar = task.get("quality_bar")
    if quality_bar is None:
        quality_bar = task["prompt_package"].get("quality_bar", DEFAULT_QUALITY_BAR)
    quality_bar = _enum_value(quality_bar, QUALITY_BAR_VALUES, "quality_bar")
    review_quality_bar = review.get("quality_bar")
    if review_quality_bar is not None and review_quality_bar != quality_bar:
        raise ConfigError("FreshContextReview.quality_bar 与当前任务不一致。")
    required_check_ids = {
        str(item.get("id")) for item in checks if isinstance(item, dict) and item.get("id")
    }
    verdict = validate_fresh_context_review(
        review,
        required_check_ids,
        hard_check_ids(checks, quality_bar=quality_bar),
    )
    original_image = review.get("original_image")
    approved_card = review.get("approved_function_card")
    assert isinstance(original_image, dict) and isinstance(approved_card, dict)
    reviewed_output = resolve_canonical_project_path(
        original_image.get("path"), "fresh-context.original_image.path", must_exist=True
    )
    reviewed_card = resolve_canonical_project_path(
        approved_card.get("path"), "fresh-context.approved_function_card.path", must_exist=True
    )
    if reviewed_output != task["output_path"]:
        raise ConfigError("fresh-context 审核原图不是当前任务输出。")
    if reviewed_card != task["approved_function_card"]:
        raise ConfigError("fresh-context 审核功能卡不是当前任务批准卡。")
    reviewed_output_sha256 = require_sha256_value(
        original_image.get("sha256"), "fresh-context.original_image.sha256"
    )
    if sha256_file(reviewed_output) != reviewed_output_sha256:
        raise ConfigError("fresh-context 审核原图 SHA-256 与磁盘模型原图不一致。")
    reviewed_card_sha256 = require_sha256_value(
        approved_card.get("sha256"), "fresh-context.approved_function_card.sha256"
    )
    if sha256_file(reviewed_card) != reviewed_card_sha256:
        raise ConfigError("fresh-context 审核功能卡 SHA-256 与磁盘批准卡不一致。")
    try:
        handle_path = review_path.with_name(f"{review_path.stem}_图片句柄.json")
        write_image_handle(handle_path, image_handle)
    except (ImageHandleError, OSError) as exc:
        raise ConfigError(f"图片句柄登记写入失败：{exc}") from exc
    archive_output = task.get("archive_output_path")
    if archive_output is not None:
        if not isinstance(archive_output, Path):
            raise ConfigError("archive_output_path 格式无效。")
        visual_status = "ai_accepted" if verdict == "passed" else "rejected"
        try:
            final_output = (
                archive_output
                if visual_status == "ai_accepted"
                else change_status_path(PROJECT_ROOT, archive_output, visual_status)
            )
        except VisualStatusError as exc:
            raise ConfigError(str(exc)) from exc
        try:
            final_output, rewritten = archive_asset(
                PROJECT_ROOT,
                task["output_path"],
                visual_status,
                destination=final_output,
                review_file=relative_review_path,
                source_task=relative_project_path(task["task_path"]),
            )
        except VisualStatusError as exc:
            raise ConfigError(str(exc)) from exc
        task_file = load_json(task["task_path"])
        task_file["output"] = relative_project_path(final_output)
        task_file["visual_status"] = visual_status
        task_file["review_file"] = relative_review_path
        atomic_write_json(task["task_path"], task_file)
        if task["manifest"].is_file():
            manifest = load_json(task["manifest"])
            manifest["output"] = relative_project_path(final_output)
            manifest["visual_status"] = visual_status
            manifest["review_file"] = relative_review_path
            manifest["status"] = f"reviewed-{visual_status}"
            atomic_write_json(task["manifest"], manifest)
        task["output_path"] = final_output
        task["visual_status"] = visual_status
        task["rewritten_files"] = rewritten
        try:
            repair_delivery_path(
                PROJECT_ROOT,
                task,
                output_path=final_output,
                reason=f"review archive path synchronized before {verdict}",
                actor="model-review",
            )
            transition_task_state(
                PROJECT_ROOT,
                task,
                "REVIEWED",
                reason=f"fresh-context-review-{verdict}-{task['prompt_version']}",
                model_review_verdict=verdict,
                user_verdict="not_provided",
                current_delivery_state=(
                    "pending" if verdict == "passed" else "rejected-not-delivered"
                ),
                output_path=final_output,
                review_path=review_path,
            )
        except (ExecutionStateError, ExecutionStateConflict) as exc:
            raise ConfigError(f"审核归档完成，但无法同步路径并推进 REVIEWED：{exc}") from exc
        if visual_status == "ai_accepted":
            try:
                prove_and_apply_generation_dependencies(
                    PROJECT_ROOT,
                    task["task_path"],
                    review_path,
                    require_current_manifest_sources=True,
                )
            except DependencyProofError as exc:
                try:
                    transition_task_state(
                        PROJECT_ROOT,
                        task,
                        "RECONCILIATION_REQUIRED",
                        reason=f"dependency proof failed after review: {exc}",
                        conflicts=[f"模型原图已归档，但依赖证明失败：{exc}"],
                        output_path=final_output,
                        review_path=review_path,
                    )
                except (ExecutionStateError, ExecutionStateConflict) as state_error:
                    raise ConfigError(
                        f"模型原图已归档，依赖证明和冲突收口均失败：{state_error}"
                    ) from state_error
                raise ConfigError(
                    "模型原图已安全归档，但完整依赖证明失败，资产保持不可复用状态："
                    f"{exc}"
                ) from exc
        return verdict
    try:
        transition_task_state(
            PROJECT_ROOT,
            task,
            "REVIEWED",
            reason=f"fresh-context-review-{verdict}-{task['prompt_version']}",
            model_review_verdict=verdict,
            user_verdict="not_provided",
            current_delivery_state=(
                "pending" if verdict == "passed" else "rejected-not-delivered"
            ),
            output_path=task["output_path"],
            review_path=review_path,
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ConfigError(f"审核完成，但无法推进 REVIEWED：{exc}") from exc
    return verdict


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--env", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--resume-download", action="store_true")
    mode.add_argument("--review", action="store_true")
    mode.add_argument(
        "--rollback-local-reservation",
        action="store_true",
        help="回滚确认未发出网络请求的最后一条本地预约",
    )
    parser.add_argument("--review-file", type=Path)
    parser.add_argument("--rollback-evidence")
    args = parser.parse_args()
    try:
        runtime = validate_runtime()
        task_path = args.task.resolve()
        task = load_task(
            task_path,
            enforce_retrieval_freshness=not (args.resume_download or args.review or args.rollback_local_reservation),
            allow_archived_output=args.review,
            require_archive_target=True,
        )
        if args.review:
            if args.review_file is None:
                raise ConfigError("review 模式必须提供 --review-file。")
            verdict = apply_fresh_context_review(task, args.review_file.resolve())
            print(json.dumps({"status": "reviewed", "verdict": verdict}, ensure_ascii=False))
            return 0 if verdict == "passed" else 3
        if args.rollback_local_reservation:
            if not args.rollback_evidence:
                raise ConfigError("--rollback-local-reservation 必须同时提供 --rollback-evidence。")
            audit = rollback_local_reservation(task, evidence=args.rollback_evidence)
            print(json.dumps({"status": "reservation-rolled-back", "audit": audit}, ensure_ascii=False))
            print(str((task["task_path"].parent / "运行日志" / f"{task['task_path'].stem}_本地预约回滚审计.json").resolve()))
            return 0
        if args.resume_download:
            # Static recovery closes the same delivery ledger as generation;
            # hold both locks so a concurrent version or route cannot reserve
            # another request while this attempt is being finalized.
            with request_budget.execution_lock(RUNTIME_LOG_DIR, task):
                lock = acquire_run_lock(task["run_lock"])
                try:
                    refreshed = load_task(
                        task_path,
                        enforce_retrieval_freshness=False,
                        require_archive_target=bool(task.get("require_archive_target")),
                    )
                    if refreshed["generation_identity"] != task["generation_identity"]:
                        raise ConfigError("恢复任务在加锁前后改变了稳定身份。")
                    if request_budget.identity(refreshed) != request_budget.identity(task):
                        raise ConfigError("恢复任务在加锁前后改变了交付预算身份。")
                    metadata = resume_download(refreshed)
                finally:
                    release_run_lock(lock)
            # Keep the machine-readable response for callers, but make the
            # actual local artifact path explicit as the final single line.
            print(json.dumps({"status": "downloaded-after-resume", "image": metadata.as_dict()}, ensure_ascii=False))
            print(str(refreshed["output_path"].resolve()))
            return 0
        if args.env is None:
            raise ConfigError("dry-run 和 execute 必须提供 --env。")
        dotenv = load_dotenv(args.env.resolve())
        if args.dry_run:
            validate_preflight_for_execute(task)
            validate_local_api_config(task, dotenv)
            capture_request_snapshot(task)
            print(json.dumps({"status": "dry-run-ok", "runtime": runtime}, ensure_ascii=False))
            return 0
        metadata = execute(task, dotenv)
        print(json.dumps({"status": "downloaded", "image": metadata.as_dict()}, ensure_ascii=False))
        print(str(task["output_path"].resolve()))
        return 0
    except (ConfigError, TransferError, requests.RequestException, OSError, request_budget.BudgetError, ExecutionStateError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
