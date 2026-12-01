#!/usr/bin/env python3
"""一次性验证 AI-PAI 多参考图请求层的安全探针。

这个入口故意不复用正式生图客户端的生成端单图兼容门禁：
``json-data-uri`` 任务只用于复现旧的 /images/generations 合同；
``multipart`` 编辑任务按文档探测 2--10 张独立文件；生成端 multipart
仅允许当前 12 来源的显式猜测任务，不能解释为文档能力或服务上限。所有路线都把
“文档声称能接收”与“本次请求实际接受”分开记录。探针输出永远落在
``临时文件/``，不能直接成为角色、物件或故事的批准资产。

安全边界：
* 固定使用项目 .venv 解释器和项目默认 AI-PAI Base URL；Provider 返回的图片 URL
  不限主机或路径，但仍必须通过 HTTPS、默认端口、无凭据和无 fragment 校验；
* 每个版本最多一次模型请求，不自动重试，不把 4xx/5xx 混为同一类；
* 请求审计只保留哈希、数量、状态码、脱敏错误和 request id；multipart 路线不编码
  或落盘 Base64，旧 json-data-uri 路线只用于明确标记的历史兼容探针；
* 网络结果未知时进入 RECONCILIATION_REQUIRED，禁止盲目重发同一请求。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import PIL
from jsonschema import Draft202012Validator, FormatChecker
from PIL import Image, UnidentifiedImageError


from 生图配置 import DEFAULT_ENV_PATH


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROTOCOL_ROOT = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产"
TASK_SPEC_SCHEMA_PATH = PROTOCOL_ROOT / "TaskSpec.schema.json"
PROMPT_PACKAGE_SCHEMA_PATH = PROTOCOL_ROOT / "PromptPackage.schema.json"
MEMORY_APPLICATION_SCHEMA_PATH = PROTOCOL_ROOT / "MemoryApplication.schema.json"
RETRIEVAL_RECEIPT_SCHEMA_PATH = PROTOCOL_ROOT / "RetrievalReceipt.schema.json"
PROBE_SCHEMA = "twilight.multi-reference-probe/v1"
EXPECTED_PROVIDER = "ai-pai-build-42"
EXPECTED_MODEL = "gpt-image-2"
EXPECTED_API_HOST = "ai.yccc.me"
EXPECTED_DOWNLOAD_HOST = "free-api.yccc.me"
# The legacy probe only replays the existing 2/4-image samples. This is a
# probe-scope bound, not a provider/documentation limit for generations.
LEGACY_PROBE_MAX_REFERENCE_IMAGES = 4
EDIT_MULTIPART_MAX_REFERENCE_IMAGES = 10
# This is only the current experiment's 12-source manifest size.  The
# generations documentation does not declare multipart image fields or a
# provider limit, so this constant must never be reported as one.
GENERATION_MULTIPART_PROBE_MAX_REFERENCE_IMAGES = 12
MIN_REFERENCE_IMAGES = 2
MAX_IMAGE_BYTES = 24 * 1024 * 1024
EDIT_MULTIPART_MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
SUPPORTED_INPUT_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
OUTPUT_EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
DATED_REQUEST_RESPONSE_ROOT = PROJECT_ROOT / "04_制作" / "工具" / "自助生图" / "运行日志"

TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉执行状态 import (  # noqa: E402
    ExecutionStateConflict,
    ExecutionStateError,
    assert_model_call_allowed,
    derive_execution_state_path,
    record_task_stage,
    transition_task_state,
    verify_task_state,
)
from 视觉任务规格 import (  # noqa: E402
    TaskSpecError,
    load_task_spec,
    sha256_file as task_spec_sha256,
    validate_binary_check_coverage,
    validate_function_card_coverage,
)
from 视觉状态 import project_relative  # noqa: E402
from 视觉输出协议 import OutputReservationError, reserve_output_path  # noqa: E402
from 面板路线判定 import assert_model_call_allowed as assert_panel_route_model_call  # noqa: E402


class ProbeError(RuntimeError):
    """探针在本地门禁或可确定的远端错误处停止。"""


class ProbeOutcomeUnknown(ProbeError):
    """请求可能已到达远端，但本地无法确认最终结果。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def append_jsonl(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProbeError(f"无法读取{label}：{path}：{exc}") from exc
    if not isinstance(value, dict):
        raise ProbeError(f"{label}顶层必须是对象：{path}")
    return value


def validate_schema(value: dict[str, Any], schema_path: Path, label: str) -> None:
    schema = load_json(schema_path, f"{label} schema")
    try:
        Draft202012Validator.check_schema(schema)
    except Exception as exc:  # jsonschema 版本间 SchemaError 类型不同
        raise ProbeError(f"{label} schema 无效：{exc}") from exc
    errors = sorted(
        Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value),
        key=lambda item: tuple(str(part) for part in item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ProbeError(f"{label} 不符合 schema（{location}）：{error.message}")


def require_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Fa-f0-9]{64}", value) is None:
        raise ProbeError(f"{label} 必须是 64 位 SHA-256。")
    return value.upper()


def canonical_path(raw: object, label: str, *, must_exist: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip() or "\\" in raw:
        raise ProbeError(f"{label} 必须是规范 POSIX 相对路径。")
    candidate = (PROJECT_ROOT / raw).resolve()
    try:
        candidate.relative_to(PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise ProbeError(f"{label} 越出项目目录：{raw}") from exc
    if must_exist and not candidate.is_file():
        raise ProbeError(f"{label} 不存在：{raw}")
    if candidate.relative_to(PROJECT_ROOT).as_posix() != raw:
        raise ProbeError(f"{label} 不是规范路径：{raw}")
    return candidate


def artifact(raw: object, label: str) -> tuple[Path, str]:
    if not isinstance(raw, dict):
        raise ProbeError(f"{label} 必须是 artifact 对象。")
    path = canonical_path(raw.get("path"), f"{label}.path", must_exist=True)
    expected = require_sha(raw.get("sha256"), f"{label}.sha256")
    actual = sha256_path(path)
    if actual != expected:
        raise ProbeError(f"{label} SHA-256 与当前文件不一致：{path}")
    return path, expected


def parse_dotenv(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ProbeError(f"无法读取生图配置：{path}：{exc}") from exc
    values: dict[str, str] = {}
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ProbeError(f"配置第 {line_number} 行缺少等号。")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ProbeError(f"配置键名无效：{key}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def safe_text(value: object, *, limit: int = 500) -> str | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    rendered = re.sub(r"\s+", " ", str(value)).strip()
    lowered = rendered.casefold()
    if not rendered or "data:image/" in lowered or ";base64," in lowered or "authorization:" in lowered:
        return None
    if re.search(r"[A-Za-z0-9+/]{160,}={0,2}", rendered):
        return None
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def response_error_fields(response: requests.Response) -> dict[str, str]:
    try:
        body = response.json()
    except ValueError:
        body = None
    top = body if isinstance(body, dict) else {}
    nested = top.get("error") if isinstance(top.get("error"), dict) else {}
    fields: dict[str, str] = {}
    for key in ("message", "type", "code", "param", "detail"):
        value: object = nested.get(key) if isinstance(nested, dict) else None
        if value is None:
            value = top.get(key)
        if value is None and key == "message":
            value = top.get("msg")
        if value is None and key == "message" and body is None:
            value = response.text
        rendered = safe_text(value)
        if rendered:
            fields[key] = rendered
    return fields


def response_request_id(response: requests.Response) -> str | None:
    for key in ("x-request-id", "request-id", "openai-request-id"):
        value = safe_text(response.headers.get(key), limit=160)
        if value:
            return value
    return None


def classify_http_failure(response: requests.Response, fields: dict[str, str]) -> str:
    normalized = " ".join(fields.values()).casefold()
    if response.status_code in {400, 422} or any(
        marker in normalized
        for marker in ("base64", "图片 base64", "invalid_request", "参数不正确", "referenceimages")
    ):
        return "request-parameter-error"
    if response.status_code in {401, 403}:
        return "authentication-error"
    if response.status_code == 429:
        return "rate-limited-no-retry"
    if 500 <= response.status_code <= 599:
        return "server-error-no-retry"
    return "http-error"


def request_transport(task: dict[str, Any]) -> str:
    """Return the wire contract without inferring capability from the result."""

    return str(task.get("transport") or "json-data-uri").strip().lower()


def request_operation(task: dict[str, Any]) -> str:
    return str(task.get("operation") or "generate").strip().lower()


def request_endpoint(task: dict[str, Any]) -> str:
    declared = str(task.get("endpoint") or "").strip()
    if declared:
        if not declared.startswith("/") or "?" in declared or "#" in declared:
            raise ProbeError(f"探针 endpoint 必须是无查询参数的绝对路径：{declared}")
        return declared
    return "/images/edits" if request_transport(task) == "multipart" else "/images/generations"


def request_reference_field(task: dict[str, Any]) -> str:
    field = str(task.get("reference_field") or "referenceImages").strip()
    if field not in {"referenceImages", "image", "images"}:
        raise ProbeError(f"探针参考图字段只允许 referenceImages、image 或 images：{field}")
    return field


def mime_for(path: Path) -> str:
    try:
        return SUPPORTED_INPUT_MIME[path.suffix.lower()]
    except KeyError as exc:
        raise ProbeError(f"探针参考图格式不支持：{path}") from exc


def data_uri(path: Path) -> str:
    raw = path.read_bytes()
    if len(raw) > MAX_IMAGE_BYTES:
        raise ProbeError(f"探针参考图过大：{path}")
    encoded = base64.b64encode(raw).decode("ascii")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ProbeError(f"参考图 Base64 本地校验失败：{path}") from exc
    if decoded != raw:
        raise ProbeError(f"参考图 Base64 回读不一致：{path}")
    return f"data:{mime_for(path)};base64,{encoded}"


def validate_provider_url(raw: str, host: str, *, path: str | None = None) -> str:
    parsed = urlparse(raw.rstrip("/"))
    if parsed.scheme != "https" or parsed.hostname != host or parsed.port not in {None, 443}:
        raise ProbeError(f"URL 不在探针白名单内：{raw}")
    if parsed.username or parsed.password or parsed.fragment:
        raise ProbeError("URL 不能包含凭证或 fragment。")
    if path is not None and parsed.path != path:
        raise ProbeError(f"API Base URL 必须是 {path}。")
    return raw.rstrip("/")


def load_probe_task(path: Path) -> dict[str, Any]:
    raw = load_json(path, "多参考图探针任务")
    if raw.get("schema") != PROBE_SCHEMA:
        raise ProbeError(f"任务 schema 必须是 {PROBE_SCHEMA}。")
    if raw.get("provider_id") != EXPECTED_PROVIDER or raw.get("model") != EXPECTED_MODEL:
        raise ProbeError("探针只允许针对已登记的 ai-pai-build-42/gpt-image-2。")
    transport = request_transport(raw)
    operation = request_operation(raw)
    endpoint = request_endpoint(raw)
    reference_field = request_reference_field(raw)
    if transport == "multipart":
        if operation == "edit" and endpoint == "/images/edits":
            if reference_field not in {"image", "images"}:
                raise ProbeError("/images/edits multipart 探针的参考图字段必须是 image 或 images。")
            max_reference_images = EDIT_MULTIPART_MAX_REFERENCE_IMAGES
            max_image_bytes = EDIT_MULTIPART_MAX_IMAGE_BYTES
        elif operation == "generate" and endpoint == "/images/generations":
            if reference_field not in {"image", "images"}:
                raise ProbeError("/images/generations multipart 猜测合同的参考图字段必须是 image 或 images。")
            max_reference_images = GENERATION_MULTIPART_PROBE_MAX_REFERENCE_IMAGES
            max_image_bytes = MAX_IMAGE_BYTES
        else:
            raise ProbeError(
                "multipart 探针只允许 edit + /images/edits，或实验性的 generate + /images/generations。"
            )
    elif transport == "json-data-uri":
        if operation != "generate" or endpoint != "/images/generations":
            raise ProbeError("历史 json-data-uri 探针必须使用 generate 操作和 /images/generations endpoint。")
        if reference_field != "referenceImages":
            raise ProbeError("历史 json-data-uri 探针的参考图字段必须是 referenceImages。")
        max_reference_images = LEGACY_PROBE_MAX_REFERENCE_IMAGES
        max_image_bytes = MAX_IMAGE_BYTES
    else:
        raise ProbeError(f"探针 transport 不支持：{transport}")
    references_raw = raw.get("reference_images")
    if not isinstance(references_raw, list) or not MIN_REFERENCE_IMAGES <= len(references_raw) <= max_reference_images:
        if transport == "json-data-uri":
            scope = "历史样本复现范围"
        elif operation == "edit":
            scope = "编辑接口文档范围"
        else:
            scope = "当前12来源实验范围（不是文档上限）"
        raise ProbeError(f"reference_images 必须是 {MIN_REFERENCE_IMAGES}–{max_reference_images} 张独立图片（{scope}）。")
    references = [canonical_path(item, f"reference_images[{index}]", must_exist=True) for index, item in enumerate(references_raw)]
    if len({project_relative(PROJECT_ROOT, item) for item in references}) != len(references):
        raise ProbeError("reference_images 包含重复路径。")
    for reference in references:
        if reference.stat().st_size > max_image_bytes:
            raise ProbeError(f"探针参考图超过当前传输契约的单张大小上限（{max_image_bytes} bytes）：{reference}")
    expected_refs = raw.get("reference_sha256")
    if not isinstance(expected_refs, list) or len(expected_refs) != len(references):
        raise ProbeError("reference_sha256 必须与参考图一一对应。")
    normalized_reference_hashes: list[str] = []
    for index, (reference, expected) in enumerate(zip(references, expected_refs, strict=True)):
        actual_hash = sha256_path(reference)
        if actual_hash != require_sha(expected, f"reference_sha256[{index}]"):
            raise ProbeError(f"参考图 SHA-256 不一致：{reference}")
        normalized_reference_hashes.append(actual_hash)
    if len(normalized_reference_hashes) != len(set(normalized_reference_hashes)):
        raise ProbeError("同一逻辑请求不得重复附带同一内容的参考图。")

    prompt = canonical_path(raw.get("prompt_file"), "prompt_file", must_exist=True)
    prompt_sha = require_sha(raw.get("prompt_sha256"), "prompt_sha256")
    prompt_bytes = prompt.read_bytes()
    if sha256_bytes(prompt_bytes) != prompt_sha:
        raise ProbeError("Prompt SHA-256 与任务不一致。")
    preflight = canonical_path(raw.get("preflight_file"), "preflight_file", must_exist=True)
    output = canonical_path(raw.get("output"), "output")
    output_relative = project_relative(PROJECT_ROOT, output)
    if not output_relative.startswith("临时文件/"):
        raise ProbeError("探针模型原图必须位于临时文件/。")

    task_spec_path = canonical_path(raw.get("task_spec_file"), "task_spec_file", must_exist=True)
    task_spec_sha = require_sha(raw.get("task_spec_sha256"), "task_spec_sha256")
    if sha256_path(task_spec_path) != task_spec_sha:
        raise ProbeError("TaskSpec SHA-256 与任务不一致。")
    try:
        task_spec, _ = load_task_spec(
            task_spec_path,
            expected_task_id=str(raw.get("logical_task_id") or ""),
            expected_version=str(raw.get("prompt_version") or ""),
            expected_sha256=task_spec_sha,
        )
    except TaskSpecError as exc:
        raise ProbeError(str(exc)) from exc

    prompt_package_path, prompt_package_sha = artifact(
        {"path": raw.get("prompt_package_file"), "sha256": raw.get("prompt_package_sha256")},
        "PromptPackage",
    )
    prompt_package = load_json(prompt_package_path, "PromptPackage")
    validate_schema(prompt_package, PROMPT_PACKAGE_SCHEMA_PATH, "PromptPackage")
    if prompt_package.get("task_id") != raw.get("logical_task_id") or prompt_package.get("prompt_version") != raw.get("prompt_version"):
        raise ProbeError("PromptPackage task_id/version 与探针不一致。")
    package_spec_path, package_spec_sha = artifact(prompt_package.get("task_spec"), "PromptPackage.task_spec")
    if package_spec_path != task_spec_path or package_spec_sha != task_spec_sha:
        raise ProbeError("PromptPackage.task_spec 与任务 TaskSpec 不一致。")
    try:
        validate_binary_check_coverage(task_spec, prompt_package.get("binary_checks"))
    except TaskSpecError as exc:
        raise ProbeError(str(exc)) from exc
    roles = prompt_package.get("reference_roles")
    if not isinstance(roles, list) or len(roles) != len(references):
        raise ProbeError("PromptPackage.reference_roles 必须与独立参考图一一对应。")
    for index, role in enumerate(roles):
        if not isinstance(role, dict) or role.get("image_id") != f"Image {index + 1}":
            raise ProbeError(f"PromptPackage.reference_roles[{index}] 的 Image ID 不正确。")
        role_path, role_sha = artifact(role, f"PromptPackage.reference_roles[{index}]")
        if role_path != references[index] or role_sha != sha256_path(references[index]):
            raise ProbeError(f"PromptPackage.reference_roles[{index}] 与实际参考图不一致。")

    approved_path = canonical_path(raw.get("approved_function_card_file"), "approved_function_card_file", must_exist=True)
    approved_sha = require_sha(raw.get("approved_function_card_sha256"), "approved_function_card_sha256")
    if sha256_path(approved_path) != approved_sha:
        raise ProbeError("批准功能卡 SHA-256 与任务不一致。")
    approved = load_json(approved_path, "批准功能卡")
    approved_spec_path, approved_spec_sha = artifact(approved.get("task_spec"), "批准功能卡.task_spec")
    if approved_spec_path != task_spec_path or approved_spec_sha != task_spec_sha:
        raise ProbeError("批准功能卡.task_spec 与任务不一致。")
    try:
        validate_function_card_coverage(task_spec, approved)
    except TaskSpecError as exc:
        raise ProbeError(str(exc)) from exc

    memory_path, memory_sha = artifact(
        {"path": raw.get("memory_application_file"), "sha256": raw.get("memory_application_sha256")},
        "MemoryApplication",
    )
    memory = load_json(memory_path, "MemoryApplication")
    validate_schema(memory, MEMORY_APPLICATION_SCHEMA_PATH, "MemoryApplication")
    receipt_path, receipt_sha = artifact(
        {"path": raw.get("retrieval_receipt_file"), "sha256": raw.get("retrieval_receipt_sha256")},
        "RetrievalReceipt",
    )
    receipt = load_json(receipt_path, "RetrievalReceipt")
    validate_schema(receipt, RETRIEVAL_RECEIPT_SCHEMA_PATH, "RetrievalReceipt")
    if receipt.get("retrieval_id") != raw.get("retrieval_id"):
        raise ProbeError("RetrievalReceipt retrieval_id 与任务不一致。")

    state_path = derive_execution_state_path(preflight, raw.get("prompt_version"))
    declared_state = canonical_path(raw.get("execution_state_file"), "execution_state_file")
    if declared_state != state_path:
        raise ProbeError("执行状态路径不是由预检和版本规范派生的路径。")

    for key in ("request_audit_file", "probe_result_file"):
        value = canonical_path(raw.get(key), key)
        if not project_relative(PROJECT_ROOT, value).startswith("04_制作/能力探针/"):
            raise ProbeError(f"{key} 必须位于能力探针目录。")

    if raw.get("max_generation_attempts") != 1:
        raise ProbeError("多参考探针每个版本只允许一次模型请求。")
    return {
        **raw,
        "transport": transport,
        "operation": operation,
        "endpoint": endpoint,
        "reference_field": reference_field,
        "max_reference_images": max_reference_images,
        "max_image_bytes": max_image_bytes,
        "logical_request_budget": {
            "max_model_requests": 1,
            "max_references_per_request": len(references),
        },
        "task_path": path.resolve(),
        "prompt": prompt,
        "preflight": preflight,
        "output_path": output,
        "references": references,
        "task_spec_path": task_spec_path,
        "task_spec": task_spec,
        "prompt_package_path": prompt_package_path,
        "prompt_package": prompt_package,
        "approved_function_card": approved_path,
        "memory_application_path": memory_path,
        "memory_application": memory,
        "retrieval_receipt_path": receipt_path,
        "retrieval_receipt": receipt,
        "execution_state_path": state_path,
        "request_audit_path": canonical_path(raw.get("request_audit_file"), "request_audit_file"),
        "probe_result_path": canonical_path(raw.get("probe_result_file"), "probe_result_file"),
        "prompt_package_sha256": prompt_package_sha,
        "memory_application_sha256": memory_sha,
        "retrieval_receipt_sha256": receipt_sha,
        "approved_function_card_sha256": approved_sha,
        "task_spec_sha256": task_spec_sha,
    }


def state_task(task: dict[str, Any]) -> dict[str, Any]:
    """Map probe JSON to the execution-state machine's common task contract."""

    return {
        **task,
        "task_path": task["task_path"],
        "prompt_file": task["prompt"],
        "preflight_file": task["preflight"],
        "output": task["output_path"],
        "reference_images": task["references"],
        "task_spec_file": task["task_spec_path"],
        "approved_function_card_file": task["approved_function_card"],
        "prompt_package_file": task["prompt_package_path"],
        "memory_application_file": task["memory_application_path"],
        "retrieval_receipt_file": task["retrieval_receipt_path"],
        "preflight": task["preflight"],
        "prompt": task["prompt"],
        "references": task["references"],
        "max_generation_attempts": 1,
        "attempts_completed": 0,
        "require_user_acceptance": False,
    }


def load_config(task: dict[str, Any], env_path: Path) -> tuple[str, str]:
    values = parse_dotenv(env_path)
    base_name = str(task.get("base_url_env") or "AI_PAI_BASE_URL")
    key_name = str(task.get("api_key_env") or "AI_PAI_API_KEY")
    base_url = validate_provider_url(values.get(base_name, "").strip(), EXPECTED_API_HOST, path="/v1")
    api_key = values.get(key_name, "").strip()
    if not api_key:
        raise ProbeError(f"配置缺少 {key_name}。")
    expected_hash = require_sha(task.get("api_key_sha256"), "api_key_sha256").lower()
    if hashlib.sha256(api_key.encode("utf-8")).hexdigest() != expected_hash:
        raise ProbeError("API Key 指纹与任务白名单不一致。")
    return base_url, api_key


def request_id(task: dict[str, Any]) -> str:
    payload = {
        "task": str(task.get("logical_task_id") or ""),
        "version": str(task.get("prompt_version") or ""),
        "prompt_sha256": sha256_path(task["prompt"]),
        "reference_sha256": [sha256_path(path) for path in task["references"]],
    }
    return "twilight-probe-" + sha256_bytes(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))[:32].lower()


def dated_request_response_log_path(task: dict[str, Any], recorded_at: str | None = None) -> Path:
    timestamp = recorded_at or now_iso()
    try:
        date = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        date = datetime.now(timezone.utc).astimezone().date().isoformat()
    raw = str(task.get("logical_task_id") or task.get("task_path") or "multi-reference-probe")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._") or "multi-reference-probe"
    return DATED_REQUEST_RESPONSE_ROOT / "请求响应" / date / f"{stem[:120]}_请求响应.jsonl"


def append_dated_probe_event(
    task: dict[str, Any],
    *,
    event: str,
    request_id_value: str | None,
    request_summary: dict[str, Any] | None = None,
    response_summary: dict[str, Any] | None = None,
    result_url: str | None = None,
    outcome: str | None = None,
    recorded_at: str | None = None,
) -> None:
    timestamp = recorded_at or now_iso()
    entry: dict[str, Any] = {
        "schema": "twilight.multi-reference-request-response/v1",
        "recorded_at": timestamp,
        "event": event,
        "task_file": project_relative(PROJECT_ROOT, task["task_path"]),
        "logical_task_id": str(task.get("logical_task_id") or ""),
        "prompt_version": str(task.get("prompt_version") or ""),
        "provider_id": str(task.get("provider_id") or EXPECTED_PROVIDER),
        "model": str(task.get("model") or EXPECTED_MODEL),
        "client_request_id": request_id_value,
        "outcome": outcome,
    }
    if request_summary is not None:
        entry["request"] = request_summary
    if response_summary is not None:
        entry["response"] = response_summary
    if result_url is not None:
        entry["result_url"] = result_url
    append_jsonl(dated_request_response_log_path(task, timestamp), entry)


def append_audit(task: dict[str, Any], *, outcome: str, http_status: int | None, request_id_value: str, error_fields: dict[str, str] | None = None, remote_observation: str, response_bytes: int = 0, result_url: str | None = None, provider_request_id: str | None = None, content_type: str | None = None) -> None:
    recorded_at = now_iso()
    append_jsonl(
        task["request_audit_path"],
        {
            "schema": "twilight.multi-reference-probe-request-audit/v1",
            "recorded_at": recorded_at,
            "task_file": project_relative(PROJECT_ROOT, task["task_path"]),
            "provider_id": task["provider_id"],
            "model": task["model"],
            "endpoint": request_endpoint(task),
            "operation": request_operation(task),
            "transport": request_transport(task),
            "reference_field": request_reference_field(task),
            "reference_count": len(task["references"]),
            "reference_sha256": [sha256_path(path) for path in task["references"]],
            "logical_request_budget": dict(task.get("logical_request_budget", {})),
            "prompt_sha256": sha256_path(task["prompt"]),
            "base64_used": request_transport(task) == "json-data-uri",
            "http_response_received": http_status is not None,
            "status_code": http_status,
            "response_body_byte_count": response_bytes,
            "request_id": request_id_value,
            "provider_request_id": provider_request_id,
            "error_fields": error_fields or {},
            "remote_observation": remote_observation,
            "outcome": outcome,
            "retryable": False,
            "raw_request_persisted": False,
            "raw_response_persisted": False,
        },
    )
    append_dated_probe_event(
        task,
        event="probe-response",
        request_id_value=request_id_value,
        response_summary={
            "http_response_received": http_status is not None,
            "status_code": http_status,
            "content_type": content_type,
            "body_byte_count": response_bytes,
            "provider_request_id": provider_request_id,
            "error_fields": error_fields or {},
            "remote_observation": remote_observation,
            "outcome": outcome,
        },
        result_url=result_url,
        outcome=outcome,
        recorded_at=recorded_at,
    )


def write_result(task: dict[str, Any], result: dict[str, Any]) -> None:
    result.setdefault("schema", "twilight.multi-reference-probe-result/v1")
    result.setdefault("recorded_at", now_iso())
    result["task_file"] = project_relative(PROJECT_ROOT, task["task_path"])
    result["prompt_sha256"] = sha256_path(task["prompt"])
    result["reference_count"] = len(task["references"])
    result["reference_sha256"] = [sha256_path(path) for path in task["references"]]
    atomic_write_json(task["probe_result_path"], result)


def transition_design(task: dict[str, Any], reason: str) -> None:
    try:
        transition_task_state(
            PROJECT_ROOT,
            state_task(task),
            "DESIGN",
            reason=reason,
            authorization_status="absent",
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ProbeError(f"请求失败，但无法安全回收 DESIGN：{exc}") from exc


def transition_unknown(task: dict[str, Any], reason: str, request_id_value: str) -> None:
    try:
        transition_task_state(
            PROJECT_ROOT,
            state_task(task),
            "RECONCILIATION_REQUIRED",
            reason=reason,
            conflicts=[
                "多参考图探针请求结果未知，禁止无核对重发同一版本。",
                f"client_request_id={request_id_value}",
            ],
            output_path=task["output_path"],
        )
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ProbeError(f"请求结果未知，且无法写入隔离态：{exc}") from exc


def build_payload(task: dict[str, Any]) -> dict[str, Any]:
    prompt = task["prompt"].read_text(encoding="utf-8-sig")
    reference_hashes = [sha256_path(path) for path in task["references"]]
    if len(reference_hashes) != len(set(reference_hashes)):
        raise ProbeError("同一逻辑请求不得重复附带同一内容的参考图。")
    payload: dict[str, Any] = {
        "model": task["model"],
        "prompt": prompt,
        "n": 1,
        "size": task.get("size", "1024x1024"),
        "response_format": "url",
    }
    if request_transport(task) == "json-data-uri":
        payload["referenceImages"] = [data_uri(path) for path in task["references"]]
    else:
        # This object is only a dry-run description.  Actual multipart bytes
        # are streamed from file handles in execute() and are never encoded or
        # persisted as Base64.
        payload["multipart_reference_field"] = request_reference_field(task)
        payload["multipart_reference_sha256"] = reference_hashes
    return payload


def validate_download_url(raw: object, host: str | None = None) -> str:
    if not isinstance(raw, str) or not raw:
        raise ProbeOutcomeUnknown("响应缺少图片 URL，远端结果未知。")
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise ProbeError(f"模型返回的下载 URL 格式无效：{raw}") from exc
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ProbeError("模型返回的下载 URL 必须是包含主机的 HTTPS 地址。")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProbeError(f"模型返回的下载 URL 端口格式无效：{raw}") from exc
    if port not in {None, 443}:
        raise ProbeError("模型返回的下载 URL 必须使用 HTTPS 默认端口。")
    if parsed.username or parsed.password or parsed.fragment:
        raise ProbeError("下载 URL 包含不允许的凭证或 fragment。")
    return raw


def download_original(task: dict[str, Any], result_url: str, session: requests.Session) -> dict[str, Any]:
    output = task["output_path"]
    part = output.with_suffix(output.suffix + ".part")
    if output.exists() or part.exists():
        raise ProbeError(f"探针输出或 .part 已存在，拒绝覆盖：{output}")
    try:
        reservation = reserve_output_path(output, owner="multi-reference-probe")
    except OutputReservationError as exc:
        raise ProbeError(str(exc)) from exc
    try:
        return _download_original_reserved(task, result_url, session)
    finally:
        reservation.release()


def _download_original_reserved(task: dict[str, Any], result_url: str, session: requests.Session) -> dict[str, Any]:
    output = task["output_path"]
    part = output.with_suffix(output.suffix + ".part")
    response = session.get(result_url, headers={}, timeout=(10, 180), allow_redirects=False, stream=True)
    if 300 <= response.status_code < 400:
        raise ProbeError("模型图片下载返回重定向，已拒绝。")
    if response.status_code != 200:
        fields = response_error_fields(response)
        raise ProbeError(f"模型图片下载 HTTP {response.status_code}：{fields.get('message', '')}")
    total = 0
    part.parent.mkdir(parents=True, exist_ok=True)
    try:
        with part.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise ProbeError("模型原图超过探针大小上限。")
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            with Image.open(part) as image:
                image.verify()
            with Image.open(part) as image:
                fmt = str(image.format or "").upper()
                width, height = image.size
                mode = image.mode
        except (UnidentifiedImageError, OSError) as exc:
            raise ProbeError(f"下载内容不是可读图片：{exc}") from exc
        extension = OUTPUT_EXTENSIONS.get(fmt)
        if extension is None:
            raise ProbeError(f"模型返回了不支持的图片格式：{fmt}")
        actual_output = output.with_suffix(extension)
        actual_reservation = None
        if actual_output != output:
            try:
                actual_reservation = reserve_output_path(actual_output, owner="multi-reference-probe-format")
            except OutputReservationError as exc:
                raise ProbeError(str(exc)) from exc
        try:
            os.replace(part, actual_output)
        finally:
            if actual_reservation is not None:
                actual_reservation.release()
        if actual_output != output:
            raw_task = load_json(task["task_path"], "探针任务")
            raw_task["output"] = project_relative(PROJECT_ROOT, actual_output)
            atomic_write_json(task["task_path"], raw_task)
            task["output_path"] = actual_output
        return {
            "path": project_relative(PROJECT_ROOT, actual_output),
            "format": fmt,
            "width": width,
            "height": height,
            "mode": mode,
            "byte_count": total,
            "sha256": sha256_path(actual_output),
            "content_type": response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower(),
        }
    except Exception:
        if part.exists():
            part.unlink()
        raise


def execute(task: dict[str, Any], env_path: Path) -> dict[str, Any]:
    base_url, api_key = load_config(task, env_path)
    route = task.get("execution_route") or task.get("model_route")
    if route is None and isinstance(task.get("route"), str):
        route = task.get("route")
    if route is not None:
        try:
            assert_panel_route_model_call(route, model_call_count=1)
        except ValueError as exc:
            raise ProbeError(str(exc)) from exc
    canonical_task = state_task(task)
    state = assert_model_call_allowed(PROJECT_ROOT, canonical_task)
    if state.get("attempts_completed") != 0:
        raise ProbeError("探针版本已有请求记录，不允许重复外发。")
    if task["probe_result_path"].exists():
        raise ProbeError(f"探针结果文件已存在，拒绝重复请求：{task['probe_result_path']}")
    payload = build_payload(task)
    local_request_id = request_id(task)
    request_record = {
        "method": "POST",
        "base_url": base_url,
        "endpoint": request_endpoint(task),
        "transport": request_transport(task),
        "body_fields": sorted(payload),
        "parameters": {
            "n": 1,
            "size": str(task.get("size", "1024x1024")),
            "response_format": "url",
            "reference_count": len(task["references"]),
            "prompt_sha256": sha256_path(task["prompt"]),
            "reference_sha256": [sha256_path(path) for path in task["references"]],
            "logical_request_budget": dict(task.get("logical_request_budget", {})),
        },
    }
    append_dated_probe_event(
        task,
        event="probe-request",
        request_id_value=local_request_id,
        request_summary=request_record,
        outcome="sent",
    )
    # 预约窗口先落 canonical state；进程崩溃时不会留下可再次盲发的 READY。
    record_task_stage(
        PROJECT_ROOT,
        canonical_task,
        stage=str(task.get("active_stage") or "multi-reference-probe-request-active"),
        attempts_completed=1,
        action="multi-reference-probe-request-started",
        reason=(
            f"{len(task['references'])} independent {request_transport(task)} references "
            f"entered {request_endpoint(task)} provider request"
        ),
        model_call_in_flight=True,
    )
    session = requests.Session()
    session.trust_env = False
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        try:
            if request_transport(task) == "multipart":
                # requests creates the multipart boundary and Content-Type.
                # Keep every file as a separate repeated field; never build a
                # data URI or a composite material wall in this route.
                files: list[tuple[str, tuple[str, Any, str]]] = []
                handles: list[Any] = []
                try:
                    field = request_reference_field(task)
                    for path in task["references"]:
                        handle = path.open("rb")
                        handles.append(handle)
                        files.append((field, (path.name, handle, mime_for(path))))
                    form = {
                        "model": task["model"],
                        "prompt": task["prompt"].read_text(encoding="utf-8-sig"),
                        "n": "1",
                        "size": str(task.get("size", "1024x1024")),
                        "response_format": "url",
                    }
                    response = session.post(
                        f"{base_url}{request_endpoint(task)}",
                        headers=headers,
                        data=form,
                        files=files,
                        timeout=(10, 600),
                        allow_redirects=False,
                    )
                finally:
                    for handle in handles:
                        handle.close()
            else:
                response = session.post(
                    f"{base_url}{request_endpoint(task)}",
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                    timeout=(10, 600),
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            append_audit(task, outcome="connection-unknown", http_status=None, request_id_value=local_request_id, remote_observation="unknown")
            write_result(task, {"status": "connection-unknown", "client_request_id": local_request_id, "error_type": type(exc).__name__})
            transition_unknown(task, "多参考图探针未收到 HTTP 响应", local_request_id)
            raise ProbeOutcomeUnknown("请求未收到 HTTP 响应，远端结果未知；已进入隔离态。") from exc
        if 300 <= response.status_code < 400:
            fields = response_error_fields(response)
            append_audit(task, outcome="redirect-rejected", http_status=response.status_code, request_id_value=local_request_id, error_fields=fields, remote_observation="http-response-received", response_bytes=len(response.content), provider_request_id=response_request_id(response), content_type=response.headers.get("Content-Type"))
            write_result(task, {"status": "redirect-rejected", "client_request_id": local_request_id, "http_status": response.status_code, "error_fields": fields})
            transition_design(task, "multi-reference-probe-redirect-rejected")
            raise ProbeError("探针 API 返回重定向，已回收 DESIGN。")
        if response.status_code != 200:
            fields = response_error_fields(response)
            category = classify_http_failure(response, fields)
            append_audit(task, outcome=category, http_status=response.status_code, request_id_value=local_request_id, error_fields=fields, remote_observation="http-response-received", response_bytes=min(len(response.content), MAX_RESPONSE_BYTES), provider_request_id=response_request_id(response), content_type=response.headers.get("Content-Type"))
            write_result(task, {"status": category, "client_request_id": local_request_id, "http_status": response.status_code, "provider_request_id": response_request_id(response), "error_fields": fields})
            transition_design(task, f"multi-reference-probe-{category}")
            raise ProbeError(f"探针 API HTTP {response.status_code}：{fields.get('message', category)}")
        try:
            body = response.json()
        except ValueError as exc:
            append_audit(task, outcome="invalid-json-response", http_status=200, request_id_value=local_request_id, remote_observation="unknown", response_bytes=min(len(response.content), MAX_RESPONSE_BYTES), provider_request_id=response_request_id(response), content_type=response.headers.get("Content-Type"))
            write_result(task, {"status": "invalid-json-response", "client_request_id": local_request_id, "http_status": 200})
            transition_unknown(task, "探针 API 返回非 JSON", local_request_id)
            raise ProbeOutcomeUnknown("返回不是 JSON，已进入隔离态。") from exc
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            append_audit(task, outcome="invalid-data-shape", http_status=200, request_id_value=local_request_id, remote_observation="unknown", response_bytes=min(len(response.content), MAX_RESPONSE_BYTES), provider_request_id=response_request_id(response), content_type=response.headers.get("Content-Type"))
            write_result(task, {"status": "invalid-data-shape", "client_request_id": local_request_id, "http_status": 200})
            transition_unknown(task, "探针 API data 结构不可确认", local_request_id)
            raise ProbeOutcomeUnknown("返回 data 结构不可确认，已进入隔离态。")
        result_url = validate_download_url(data[0].get("url"), str(task.get("download_host") or EXPECTED_DOWNLOAD_HOST))
        provider_request_id = response_request_id(response)
        append_audit(task, outcome="result-url-received", http_status=200, request_id_value=local_request_id, remote_observation="result-url-received", response_bytes=min(len(response.content), MAX_RESPONSE_BYTES), result_url=result_url, provider_request_id=provider_request_id, content_type=response.headers.get("Content-Type"))
        write_result(task, {"status": "url-received", "client_request_id": local_request_id, "provider_request_id": provider_request_id, "http_status": 200, "result_url": result_url})
        transition_task_state(
            PROJECT_ROOT,
            canonical_task,
            "GENERATED",
            reason=str(task.get("url_received_stage") or "multi-reference-probe-url-received"),
            model_review_verdict="not_run",
            output_path=task["output_path"],
        )
        image = download_original(task, result_url, session)
        append_dated_probe_event(
            task,
            event="probe-download-result",
            request_id_value=local_request_id,
            response_summary={"http_response_received": True, "status_code": 200, "image": image},
            result_url=result_url,
            outcome="downloaded",
        )
        # If the service returned JPEG/WEBP while the task used a placeholder
        # .png, synchronize the canonical projection with the real file suffix.
        refreshed_task = state_task(task)
        record_task_stage(
            PROJECT_ROOT,
            refreshed_task,
            stage=str(task.get("downloaded_stage") or "multi-reference-probe-downloaded"),
            output_path=task["output_path"],
            action="multi-reference-probe-original-delivered",
            reason="model original downloaded; inspect with view_image before review",
        )
        result = {
            "status": "downloaded",
            "client_request_id": local_request_id,
            "provider_request_id": provider_request_id,
            "http_status": 200,
            "endpoint": request_endpoint(task),
            "operation": request_operation(task),
            "transport": request_transport(task),
            "reference_field": request_reference_field(task),
            "base64_used": request_transport(task) == "json-data-uri",
            "result_url": result_url,
            "image": image,
        }
        write_result(task, result)
        return result
    except (ProbeOutcomeUnknown, ProbeError):
        raise
    except (ExecutionStateError, ExecutionStateConflict) as exc:
        raise ProbeError(f"探针状态机写入失败：{exc}") from exc


def resume_download(task: dict[str, Any]) -> dict[str, Any]:
    result = load_json(task["probe_result_path"], "探针结果")
    result_url = result.get("result_url")
    if not isinstance(result_url, str):
        raise ProbeError("探针结果没有可恢复 URL。")
    state = verify_task_state(PROJECT_ROOT, state_task(task), require_projection=True)
    if state.get("state") != "GENERATED" or state.get("model_call_in_flight"):
        raise ProbeError("只有 GENERATED/NO 且不在请求中的探针才允许恢复下载。")
    result_url = validate_download_url(result_url, str(task.get("download_host") or EXPECTED_DOWNLOAD_HOST))
    session = requests.Session()
    session.trust_env = False
    image = download_original(task, result_url, session)
    append_dated_probe_event(
        task,
        event="probe-download-result",
        request_id_value=str(result.get("client_request_id") or request_id(task)),
        response_summary={"http_response_received": True, "status_code": 200, "image": image},
        result_url=result_url,
        outcome="downloaded-after-resume",
    )
    refreshed_task = state_task(task)
    record_task_stage(
        PROJECT_ROOT,
        refreshed_task,
        stage=str(task.get("downloaded_stage") or "multi-reference-probe-downloaded"),
        output_path=task["output_path"],
        action="multi-reference-probe-download-resumed",
        reason="static model URL download resumed without another model call",
    )
    result.update({"status": "downloaded-after-resume", "image": image})
    write_result(task, result)
    return result


def record_review(task: dict[str, Any], review_path: Path, verdict: str) -> dict[str, Any]:
    review = review_path.resolve()
    try:
        review.relative_to(PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise ProbeError(f"审核文件越出项目目录：{review}") from exc
    if not review.is_file():
        raise ProbeError(f"审核文件不存在：{review}")
    if verdict not in {"passed", "blocked"}:
        raise ProbeError("审核结论必须是 passed 或 blocked。")
    canonical_task = state_task(task)
    state = verify_task_state(PROJECT_ROOT, canonical_task, require_projection=True)
    if state.get("state") != "GENERATED" or state.get("model_call_in_flight"):
        raise ProbeError("只有 GENERATED/NO 且模型调用不在进行中的探针允许记录审核。")
    transition_task_state(
        PROJECT_ROOT,
        canonical_task,
        "REVIEWED",
        reason=f"multi-reference-probe-pixel-review-{verdict}",
        model_review_verdict=verdict,
        review_path=review,
        output_path=task["output_path"],
    )
    closed = transition_task_state(
        PROJECT_ROOT,
        canonical_task,
        "CLOSED",
        reason="multi-reference-probe-review-recorded-and-closed",
        model_review_verdict=verdict,
        output_path=task["output_path"],
    )
    return closed


def runtime_check() -> dict[str, str]:
    executable = Path(sys.executable).resolve()
    allowed = {(PROJECT_ROOT / ".venv" / "bin" / "python").resolve(), (PROJECT_ROOT / ".venv" / "Scripts" / "python.exe").resolve()}
    if executable not in allowed:
        raise ProbeError(f"探针必须使用项目 .venv 解释器，当前是：{executable}")
    return {"sys_executable": str(executable), "requests": requests.__version__, "pillow": PIL.__version__}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV_PATH)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--resume-download", action="store_true")
    mode.add_argument("--record-review", action="store_true")
    parser.add_argument("--review-file", type=Path)
    parser.add_argument("--review-verdict", choices=("passed", "blocked"))
    args = parser.parse_args()
    try:
        runtime = runtime_check()
        task = load_probe_task(args.task.resolve())
        if args.dry_run:
            load_config(task, args.env.resolve())
            build_payload(task)
            state = verify_task_state(PROJECT_ROOT, state_task(task), require_projection=True)
            if state.get("state") != "READY" or not state.get("model_call_allowed"):
                raise ProbeError("干运行只允许 READY/YES 状态。")
            print(json.dumps({"status": "dry-run-ok", "runtime": runtime, "reference_count": len(task["references"])}, ensure_ascii=False))
            return 0
        if args.resume_download:
            result = resume_download(task)
            print(json.dumps(result, ensure_ascii=False))
            # Keep the structured response for audit consumers, but expose the
            # actual local artifact as the final machine-readable line.  The
            # caller should never need to parse a JSON object to locate the
            # downloaded image.
            print(str(task["output_path"].resolve()))
            return 0
        if args.record_review:
            if args.review_file is None or args.review_verdict is None:
                raise ProbeError("--record-review 必须同时提供 --review-file 和 --review-verdict。")
            state = record_review(task, args.review_file, args.review_verdict)
            print(json.dumps({"status": "review-recorded", "state": state}, ensure_ascii=False))
            return 0
        result = execute(task, args.env.resolve())
        print(json.dumps(result, ensure_ascii=False))
        # ``download_original`` may replace a placeholder suffix (for
        # example .png) with the provider's real format (.jpg).  Print the
        # post-download path held by the task so the last line is always the
        # file that actually exists on disk.
        print(str(task["output_path"].resolve()))
        return 0
    except ProbeOutcomeUnknown as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 4
    except (ProbeError, ExecutionStateError, ExecutionStateConflict, OSError, requests.RequestException) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
