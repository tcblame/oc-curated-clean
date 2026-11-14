"""Prove and register the exact dependencies of one generated visual asset."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from jsonschema import Draft202012Validator

from 视觉状态 import (
    ACCEPTED_STATUSES,
    IMAGE_SUFFIXES,
    VisualStatusError,
    classify_path,
    load_registry,
    now_iso,
    project_relative,
    registry_index,
    resolve_project_path,
    save_registry,
    sha256_file,
)
from 视觉任务规格 import DEFAULT_QUALITY_BAR, QUALITY_BAR_VALUES


TASK_SCHEMA = "twilight.aipai-image-task/v1"
PROMPT_PACKAGE_SCHEMA = "twilight.visual-prompt-package/v1"
MEMORY_APPLICATION_SCHEMA = "twilight.visual-memory-application/v1"
FRESH_REVIEW_SCHEMAS = {
    "twilight.fresh-context-visual-review/v1",
    "twilight.fresh-context-visual-review/v2",
}
PROOF_SCHEMA = "twilight.visual-dependency-proof/v1"
PROTOCOL_ROOT = Path(__file__).resolve().parents[1] / "协议" / "视觉生产"
SCHEMA_FILES = {
    "PromptPackage": PROTOCOL_ROOT / "PromptPackage.schema.json",
    "MemoryApplication": PROTOCOL_ROOT / "MemoryApplication.schema.json",
    "FreshContextReview": PROTOCOL_ROOT / "FreshContextReview.schema.json",
}
SHA256_RE = re.compile(r"^[0-9A-F]{64}$")
PREFLIGHT_LINE_RE = re.compile(r"^(?P<key>[A-Z][A-Z0-9_]*)\s*:\s*(?P<value>.*?)\s*$")


class DependencyProofError(VisualStatusError):
    """The dependency chain cannot be established without inference."""


@dataclass(frozen=True)
class DependencyProof:
    output_path: Path
    output_sha256: str
    task_path: Path
    review_path: Path
    dependencies: tuple[dict[str, str], ...]
    input_manifests: tuple[str, ...]
    review_check_total: int

    def as_dict(self, root: Path) -> dict[str, Any]:
        return {
            "schema": PROOF_SCHEMA,
            "output": project_relative(root, self.output_path),
            "output_sha256": self.output_sha256,
            "task": project_relative(root, self.task_path),
            "review": project_relative(root, self.review_path),
            "review_check_total": self.review_check_total,
            "input_manifests": list(self.input_manifests),
            "dependency_count": len(self.dependencies),
            "dependencies": list(self.dependencies),
        }


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DependencyProofError(f"{label} 必须是非空字符串。")
    return value.strip()


def _required_sha256(value: Any, label: str) -> str:
    normalized = _required_text(value, label).upper()
    if SHA256_RE.fullmatch(normalized) is None:
        raise DependencyProofError(f"{label} 必须是 64 位 SHA-256。")
    return normalized


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DependencyProofError(f"{label} 无法读取：{path}：{exc}") from exc
    if not isinstance(value, dict):
        raise DependencyProofError(f"{label} 必须是 JSON 对象：{path}")
    return value


def _validate_schema(value: dict[str, Any], label: str) -> None:
    schema_path = SCHEMA_FILES[label]
    schema = _load_json(schema_path, f"{label} schema")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        error = errors[0]
        location = "/".join(str(part) for part in error.absolute_path) or "<root>"
        raise DependencyProofError(f"{label} schema 校验失败：{location}: {error.message}")


def _candidate_path(root: Path, raw: str) -> Path:
    text = _required_text(raw, "artifact.path")
    candidate = Path(text)
    if not candidate.is_absolute():
        parts = candidate.parts
        if parts and parts[0].casefold() == root.name.casefold():
            candidate = Path(*parts[1:])
        candidate = root / candidate
    candidate = candidate.resolve(strict=False)
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise DependencyProofError(f"依赖路径越出项目目录：{raw}") from exc
    return candidate


def _registry_by_hash(registry: dict[str, Any], expected_sha256: str) -> list[dict[str, Any]]:
    return [
        item
        for item in registry.get("assets", [])
        if isinstance(item, dict)
        and str(item.get("image_sha256") or "").upper() == expected_sha256
        and item.get("status") in ACCEPTED_STATUSES
    ]


def resolve_artifact(
    root: Path,
    record: dict[str, Any],
    label: str,
    *,
    registry: dict[str, Any],
    require_accepted_image: bool = False,
    allow_rejected_historical: bool = False,
) -> Path:
    if not isinstance(record, dict):
        raise DependencyProofError(f"{label} 必须是对象。")
    raw_path = _required_text(record.get("path"), f"{label}.path")
    expected = _required_sha256(record.get("sha256"), f"{label}.sha256")
    candidate = _candidate_path(root, raw_path)

    if candidate.exists():
        if not candidate.is_file():
            raise DependencyProofError(f"{label} 不是文件：{raw_path}")
        actual = sha256_file(candidate)
        if actual != expected:
            raise DependencyProofError(
                f"{label} SHA-256 不一致：{project_relative(root, candidate)}"
            )
        resolved = candidate
    else:
        matches: list[Path] = []
        for item in _registry_by_hash(registry, expected):
            try:
                path = resolve_project_path(root, str(item.get("path") or ""), must_exist=True)
            except VisualStatusError:
                continue
            if sha256_file(path) == expected:
                matches.append(path)
        unique = {str(path.resolve()).casefold(): path.resolve() for path in matches}
        if len(unique) != 1:
            raise DependencyProofError(
                f"{label} 声明路径不存在，且不能由唯一的当前注册资产和 SHA-256 确定：{raw_path}"
            )
        resolved = next(iter(unique.values()))

    classification = classify_path(resolved)
    if classification and classification.startswith("legacy:"):
        raise DependencyProofError(f"{label} 仍在旧状态目录：{project_relative(root, resolved)}")
    if classification == "rejected" and not allow_rejected_historical:
        raise DependencyProofError(f"{label} 指向拒绝资产：{project_relative(root, resolved)}")
    if require_accepted_image and resolved.suffix.lower() in IMAGE_SUFFIXES:
        item = registry_index(registry).get(project_relative(root, resolved))
        if item is None or item.get("status") not in ACCEPTED_STATUSES:
            raise DependencyProofError(f"{label} 不是当前登记的接受资产：{project_relative(root, resolved)}")
        if str(item.get("image_sha256") or "").upper() != expected:
            raise DependencyProofError(f"{label} 与视觉状态注册表哈希不一致。")
    return resolved


class _Collector:
    def __init__(self, root: Path, output_path: Path) -> None:
        self.root = root.resolve()
        self.output_path = output_path.resolve()
        self._hashes: dict[str, str] = {}
        self.labels: dict[str, set[str]] = {}

    def add(self, path: Path, label: str) -> None:
        resolved = path.resolve()
        if resolved == self.output_path:
            raise DependencyProofError(f"输出文件不能成为自身依赖：{resolved}")
        relative = project_relative(self.root, resolved)
        digest = sha256_file(resolved)
        previous = self._hashes.get(relative)
        if previous is not None and previous != digest:
            raise DependencyProofError(f"同一路径出现冲突依赖哈希：{relative}")
        self._hashes[relative] = digest
        self.labels.setdefault(relative, set()).add(label)

    def add_record(
        self,
        record: dict[str, Any],
        label: str,
        *,
        registry: dict[str, Any],
        require_accepted_image: bool = False,
        allow_rejected_historical: bool = False,
    ) -> Path:
        path = resolve_artifact(
            self.root,
            record,
            label,
            registry=registry,
            require_accepted_image=require_accepted_image,
            allow_rejected_historical=allow_rejected_historical,
        )
        self.add(path, label)
        return path

    def records(self) -> tuple[dict[str, str], ...]:
        return tuple(
            {"path": path, "sha256": self._hashes[path]}
            for path in sorted(self._hashes)
        )


def _bound_file(
    root: Path,
    task: dict[str, Any],
    path_key: str,
    hash_key: str,
    label: str,
) -> Path:
    path = _candidate_path(root, _required_text(task.get(path_key), path_key))
    if not path.is_file():
        raise DependencyProofError(f"{label} 文件不存在：{path}")
    expected = _required_sha256(task.get(hash_key), hash_key)
    if sha256_file(path) != expected:
        raise DependencyProofError(f"{label} 文件 SHA-256 与任务 JSON 不一致：{path}")
    return path


def _artifact_identity(root: Path, path: Path) -> tuple[str, str]:
    return project_relative(root, path), sha256_file(path)


def _record_identities(
    root: Path,
    records: Any,
    label: str,
    *,
    registry: dict[str, Any],
    allow_rejected_historical: bool = False,
    allow_rejected_paths: set[str] | None = None,
) -> set[tuple[str, str]]:
    if not isinstance(records, list):
        raise DependencyProofError(f"{label} 必须是数组。")
    authorized_paths = allow_rejected_paths or set()
    identities: set[tuple[str, str]] = set()
    for index, record in enumerate(records):
        record_label = f"{label}[{index}]"
        declared_path = None
        if isinstance(record, dict):
            raw_path = _required_text(record.get("path"), f"{record_label}.path")
            declared_path = project_relative(root, _candidate_path(root, raw_path))
        path = resolve_artifact(
            root,
            record,
            record_label,
            registry=registry,
            allow_rejected_historical=(
                allow_rejected_historical or declared_path in authorized_paths
            ),
        )
        identity = _artifact_identity(root, path)
        if identity in identities:
            raise DependencyProofError(f"{label} 包含重复 artifact：{identity[0]}")
        identities.add(identity)
    return identities


def _parse_preflight(path: Path) -> dict[str, str]:
    values: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        match = PREFLIGHT_LINE_RE.match(line.strip())
        if match:
            values.setdefault(match.group("key"), []).append(match.group("value"))
    result: dict[str, str] = {}
    for key in ("EXECUTION_STATE", "MODEL_CALL_ALLOWED", "PREFLIGHT_OUTPUT_PATH"):
        unique = set(values.get(key, []))
        if len(unique) != 1:
            raise DependencyProofError(f"预检字段 {key} 必须存在且全文唯一。")
        result[key] = next(iter(unique))
    if result["EXECUTION_STATE"] not in {"REVIEWED", "CLOSED"}:
        raise DependencyProofError("依赖回填只接受 REVIEWED 或 CLOSED 的历史任务。")
    if result["MODEL_CALL_ALLOWED"] != "NO":
        raise DependencyProofError("依赖回填要求 MODEL_CALL_ALLOWED: NO。")
    return result


def _find_unique_task(root: Path, task_path: Path, output_path: Path) -> None:
    matches: list[Path] = []
    for path in root.rglob("AI-PAI任务*.json"):
        try:
            value = _load_json(path, "候选任务")
            if value.get("schema") != TASK_SCHEMA:
                continue
            candidate = _candidate_path(root, str(value.get("output") or ""))
        except (DependencyProofError, OSError):
            continue
        if candidate == output_path.resolve():
            matches.append(path.resolve())
    if matches != [task_path.resolve()]:
        rendered = [project_relative(root, path) for path in sorted(matches)]
        raise DependencyProofError(f"输出必须只由一个任务 JSON 声明，当前匹配：{rendered}")


def _validate_input_manifest(
    root: Path,
    reference: Path,
    collector: _Collector,
    *,
    registry: dict[str, Any],
    require_current_sources: bool,
) -> str:
    manifest_path = reference.with_suffix(".manifest.json")
    if not manifest_path.is_file():
        raise DependencyProofError(
            f"staged/input-board 参考图缺少同名 manifest：{project_relative(root, reference)}"
        )
    manifest = _load_json(manifest_path, "输入板 manifest")
    output_record = {
        "path": manifest.get("output"),
        "sha256": manifest.get("output_sha256"),
    }
    manifest_output = resolve_artifact(
        root,
        output_record,
        "input-manifest.output",
        registry=registry,
    )
    if manifest_output != reference.resolve():
        raise DependencyProofError("输入板 manifest.output 不是任务实际参考图。")
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise DependencyProofError("输入板 manifest.sources 必须是非空数组。")
    seen: set[tuple[str, str]] = set()
    for index, record in enumerate(sources):
        source = collector.add_record(
            record,
            f"input-manifest.sources[{index}]",
            registry=registry,
            require_accepted_image=True,
        )
        identity = _artifact_identity(root, source)
        if identity in seen:
            raise DependencyProofError("输入板 manifest.sources 包含重复来源。")
        seen.add(identity)
        if require_current_sources:
            item = registry_index(registry).get(identity[0])
            if item is None or item.get("dependency_state") != "current":
                raise DependencyProofError(f"输入板来源依赖不是 current：{identity[0]}")
    collector.add(manifest_path, "input-manifest")
    return project_relative(root, manifest_path)


def validate_staged_reference(
    root: Path,
    reference: Path,
    *,
    require_current_sources: bool = True,
) -> None:
    """Validate a staged model input and every manifest-declared source."""

    root = root.resolve()
    reference = reference.resolve()
    registry = load_registry(root)
    collector = _Collector(root, root / "__not_an_output__")
    _validate_input_manifest(
        root,
        reference,
        collector,
        registry=registry,
        require_current_sources=require_current_sources,
    )


def _validate_review(
    root: Path,
    review_path: Path,
    output_path: Path,
    output_sha256: str,
    function_card: Path,
    check_ids: set[str],
    hard_check_ids: set[str],
    *,
    registry: dict[str, Any],
) -> int:
    review = _load_json(review_path, "FreshContextReview")
    _validate_schema(review, "FreshContextReview")
    if review.get("schema") not in FRESH_REVIEW_SCHEMAS or review.get("verdict") != "passed":
        raise DependencyProofError("只允许为 FreshContextReview=passed 的输出回填 current 依赖。")
    original = review.get("original_image")
    reviewed_output = resolve_artifact(root, original, "review.original_image", registry=registry)
    if reviewed_output != output_path.resolve():
        raise DependencyProofError("FreshContextReview 原图不是任务输出。")
    if _required_sha256(original.get("sha256"), "review.original_image.sha256") != output_sha256:
        raise DependencyProofError("FreshContextReview 原图 SHA-256 与任务输出不一致。")
    reviewed_card = resolve_artifact(
        root,
        review.get("approved_function_card"),
        "review.approved_function_card",
        registry=registry,
    )
    if reviewed_card != function_card.resolve():
        raise DependencyProofError("FreshContextReview 功能卡不是任务绑定功能卡。")
    results = review.get("results")
    assert isinstance(results, list)
    result_ids = [str(item.get("check_id") or "") for item in results if isinstance(item, dict)]
    if len(result_ids) != len(results) or len(result_ids) != len(set(result_ids)):
        raise DependencyProofError("FreshContextReview 检查项无效或重复。")
    if set(result_ids) != check_ids:
        raise DependencyProofError("FreshContextReview 没有精确覆盖 PromptPackage binary_checks。")
    if any(
        item.get("result") != "pass"
        and str(item.get("check_id") or "") in hard_check_ids
        for item in results
        if isinstance(item, dict)
    ):
        raise DependencyProofError("FreshContextReview 含有未通过检查项。")
    return len(results)


def _collect_memory_evidence(
    root: Path,
    memory: dict[str, Any],
    collector: _Collector,
    direct_inputs: set[tuple[str, str]],
    *,
    registry: dict[str, Any],
) -> None:
    applications = memory.get("applications")
    if not isinstance(applications, list):
        raise DependencyProofError("MemoryApplication.applications 必须是数组。")
    for app_index, application in enumerate(applications):
        if not isinstance(application, dict):
            raise DependencyProofError(f"MemoryApplication.applications[{app_index}] 不是对象。")
        for evidence_index, record in enumerate(application.get("current_evidence") or []):
            collector.add_record(
                record,
                f"memory.applications[{app_index}].current_evidence[{evidence_index}]",
                registry=registry,
            )
        carrier = application.get("application_carrier")
        if carrier is not None:
            identities = _record_identities(
                root,
                carrier.get("artifacts") if isinstance(carrier, dict) else None,
                f"memory.applications[{app_index}].application_carrier.artifacts",
                registry=registry,
            )
            if not identities.issubset(direct_inputs):
                raise DependencyProofError("MemoryApplication 当前 application_carrier 含有非实际模型输入。")
        after = application.get("after_artifact")
        if after is not None:
            after_path = resolve_artifact(
                root,
                after,
                f"memory.applications[{app_index}].after_artifact",
                registry=registry,
            )
            if _artifact_identity(root, after_path) not in direct_inputs:
                raise DependencyProofError("MemoryApplication after_artifact 不是当前实际模型输入。")

    route = memory.get("route_gate")
    current_carrier = route.get("current_carrier") if isinstance(route, dict) else None
    if not isinstance(current_carrier, dict):
        raise DependencyProofError("MemoryApplication 缺少 route_gate.current_carrier。")
    current_identities = _record_identities(
        root,
        current_carrier.get("artifacts"),
        "memory.route_gate.current_carrier.artifacts",
        registry=registry,
    )
    if current_identities != direct_inputs:
        raise DependencyProofError("MemoryApplication 当前 carrier 未精确覆盖实际 Prompt 和参考图。")
    # before_artifact and previous_carrier are historical failures by definition.
    # They are deliberately validated by the production protocol, but never
    # registered as current dependencies of the accepted output.


def prove_generation_dependencies(
    root: Path,
    task_path: Path,
    review_path: Path,
    *,
    require_current_manifest_sources: bool = False,
) -> DependencyProof:
    root = root.expanduser().resolve()
    task_path = _candidate_path(root, str(task_path))
    review_path = _candidate_path(root, str(review_path))
    if not task_path.is_file():
        raise DependencyProofError(f"任务文件不存在：{task_path}")
    if not review_path.is_file():
        raise DependencyProofError(f"审核文件不存在：{review_path}")
    registry = load_registry(root)
    task = _load_json(task_path, "AI-PAI 任务")
    if task.get("schema") != TASK_SCHEMA:
        raise DependencyProofError(f"任务 schema 必须是 {TASK_SCHEMA}。")

    output_path = resolve_project_path(root, _required_text(task.get("output"), "task.output"), must_exist=True)
    output_sha256 = sha256_file(output_path)
    _find_unique_task(root, task_path, output_path)
    output_item = registry_index(registry).get(project_relative(root, output_path))
    if output_item is None:
        raise DependencyProofError("任务输出未登记到视觉状态注册表。")
    if output_item.get("status") not in ACCEPTED_STATUSES or output_item.get("review_verdict") != "passed":
        raise DependencyProofError("只有已登记且 AI 像素审核通过的接受资产可以回填。")
    if str(output_item.get("image_sha256") or "").upper() != output_sha256:
        raise DependencyProofError("任务输出与视觉状态注册表 SHA-256 不一致。")

    prompt = _bound_file(root, task, "prompt_file", "prompt_sha256", "Prompt")
    advisory = task.get("memory_policy") == "advisory"
    receipt = None if advisory else _bound_file(
        root, task, "retrieval_receipt_file", "retrieval_receipt_sha256", "RetrievalReceipt"
    )
    function_card = _bound_file(
        root, task, "approved_function_card_file", "approved_function_card_sha256", "批准功能卡"
    )
    package_path = _bound_file(
        root, task, "prompt_package_file", "prompt_package_sha256", "PromptPackage"
    )
    memory_path = None if advisory else _bound_file(
        root, task, "memory_application_file", "memory_application_sha256", "MemoryApplication"
    )
    preflight = resolve_project_path(root, _required_text(task.get("preflight_file"), "preflight_file"), must_exist=True)
    preflight_state = _parse_preflight(preflight)
    preflight_output = resolve_project_path(root, preflight_state["PREFLIGHT_OUTPUT_PATH"], must_exist=True)
    if preflight_output != output_path:
        raise DependencyProofError("预检 PREFLIGHT_OUTPUT_PATH 与任务输出不一致。")

    package = _load_json(package_path, "PromptPackage")
    memory = {} if advisory else _load_json(memory_path, "MemoryApplication")
    card = _load_json(function_card, "批准功能卡")
    _validate_schema(package, "PromptPackage")
    if not advisory:
        _validate_schema(memory, "MemoryApplication")
    if package.get("schema") != PROMPT_PACKAGE_SCHEMA:
        raise DependencyProofError("PromptPackage schema 无效。")
    if not advisory and memory.get("schema") != MEMORY_APPLICATION_SCHEMA:
        raise DependencyProofError("MemoryApplication schema 无效。")
    task_id = _required_text(task.get("logical_task_id"), "logical_task_id")
    prompt_version = _required_text(task.get("prompt_version"), "prompt_version")
    if package.get("task_id") != task_id or (not advisory and memory.get("task_id") != task_id):
        raise DependencyProofError("PromptPackage/MemoryApplication task_id 与任务不一致。")
    if package.get("prompt_version") != prompt_version or (not advisory and memory.get("prompt_version") != prompt_version):
        raise DependencyProofError("PromptPackage/MemoryApplication prompt_version 与任务不一致。")
    prompt_text = prompt.read_bytes().decode("utf-8-sig")
    if package.get("image_prompt") != prompt_text:
        raise DependencyProofError("PromptPackage.image_prompt 与 Prompt 文件内容不一致。")
    if _required_sha256(package.get("image_prompt_sha256"), "image_prompt_sha256") != sha256_file(prompt):
        raise DependencyProofError("PromptPackage.image_prompt_sha256 不一致。")

    collector = _Collector(root, output_path)
    allow_rejected_edit_target = bool(
        task.get("allow_rejected_edit_target") is True and task.get("mode") == "edit"
    )
    raw_allowed_rejected_paths = task.get("allow_rejected_reference_paths", [])
    if raw_allowed_rejected_paths is None:
        raw_allowed_rejected_paths = []
    if not isinstance(raw_allowed_rejected_paths, list):
        raise DependencyProofError("allow_rejected_reference_paths 必须是数组。")
    allow_rejected_reference_paths = {
        project_relative(
            root,
            _candidate_path(
                root,
                _required_text(item, "allow_rejected_reference_paths"),
            ),
        )
        for item in raw_allowed_rejected_paths
    }
    for path, label in (
        (prompt, "prompt"),
        (receipt, "retrieval-receipt"),
        (function_card, "approved-function-card"),
        (package_path, "prompt-package"),
        (memory_path, "memory-application"),
        (review_path, "fresh-context-review"),
    ):
        if path is not None:
            collector.add(path, label)

    if advisory:
        from 视觉工作流 import validate_compiled_task
        from 视觉任务规格 import load_task_spec, TaskSpecError
        spec_path = _bound_file(root, task, "task_spec_file", "task_spec_sha256", "TaskSpec")
        try:
            spec, _ = load_task_spec(spec_path, expected_task_id=task_id, expected_version=prompt_version, project_root=root)
            validate_compiled_task({**task, "task_spec": spec}, root)
        except TaskSpecError as exc:
            raise DependencyProofError(str(exc)) from exc
        collector.add(spec_path, "task-spec")
        for records in [spec["approval_evidence"], *(spec["provenance"][key] for key in ("canon", "assets", "feedback"))]:
            for record in records:
                collector.add_record(
                    record,
                    "task-spec-evidence",
                    registry=registry,
                    allow_rejected_historical=True,
                )

    function_record = package.get("approved_function_card")
    package_card = resolve_artifact(root, function_record, "package.approved_function_card", registry=registry)
    if package_card != function_card:
        raise DependencyProofError("PromptPackage 批准功能卡与任务不一致。")

    references_raw = task.get("reference_images")
    hashes_raw = task.get("reference_sha256")
    if not isinstance(references_raw, list) or not isinstance(hashes_raw, list):
        raise DependencyProofError("reference_images/reference_sha256 必须是数组。")
    if len(references_raw) != len(hashes_raw):
        raise DependencyProofError("任务参考图与哈希必须一一对应。")
    references: list[Path] = []
    manifests: list[str] = []
    for index, (raw_path, raw_sha) in enumerate(zip(references_raw, hashes_raw)):
        record = {"path": raw_path, "sha256": raw_sha}
        canonical_reference = project_relative(
            root,
            _candidate_path(
                root,
                _required_text(raw_path, f"task.reference_images[{index}].path"),
            ),
        )
        reference = collector.add_record(
            record,
            f"task.reference_images[{index}]",
            registry=registry,
            allow_rejected_historical=(
                (allow_rejected_edit_target and index == 0)
                or canonical_reference in allow_rejected_reference_paths
            ),
        )
        references.append(reference)
        classification = classify_path(reference)
        if classification is None:
            manifests.append(
                _validate_input_manifest(
                    root,
                    reference,
                    collector,
                    registry=registry,
                    require_current_sources=require_current_manifest_sources,
                )
            )

    direct_inputs = {_artifact_identity(root, prompt), *(_artifact_identity(root, ref) for ref in references)}
    package_refs = _record_identities(
        root,
        package.get("reference_roles"),
        "package.reference_roles",
        registry=registry,
        allow_rejected_historical=allow_rejected_edit_target,
        allow_rejected_paths=allow_rejected_reference_paths,
    )
    if package_refs != {_artifact_identity(root, ref) for ref in references}:
        raise DependencyProofError("PromptPackage.reference_roles 未精确覆盖任务参考图。")
    package_carrier = _record_identities(
        root,
        package.get("carrier_artifacts"),
        "package.carrier_artifacts",
        registry=registry,
        allow_rejected_historical=allow_rejected_edit_target,
        allow_rejected_paths=allow_rejected_reference_paths,
    )
    if package_carrier != direct_inputs:
        raise DependencyProofError("PromptPackage.carrier_artifacts 未精确覆盖实际 Prompt 和参考图。")

    if package.get("scope_anchors") != task.get("current_scope_anchors"):
        raise DependencyProofError("PromptPackage scope_anchors 与任务不一致。")
    if not advisory:
        receipt_record = memory.get("retrieval_receipt")
        memory_receipt = resolve_artifact(root, receipt_record, "memory.retrieval_receipt", registry=registry)
        if memory_receipt != receipt:
            raise DependencyProofError("MemoryApplication 检索回执与任务不一致。")
        if receipt_record.get("retrieval_id") != task.get("retrieval_id"):
            raise DependencyProofError("MemoryApplication retrieval_id 与任务不一致。")
        memory_scope = memory.get("current_scope")
        if not isinstance(memory_scope, dict) or memory_scope.get("anchors") != task.get("current_scope_anchors"):
            raise DependencyProofError("MemoryApplication current_scope 与任务不一致。")
        _collect_memory_evidence(root, memory, collector, direct_inputs, registry=registry)

    fixed_assets = card.get("fixed_assets")
    if not isinstance(fixed_assets, list):
        raise DependencyProofError("批准功能卡 fixed_assets 必须是数组。")
    prompt_only_without_inputs = (
        not references_raw
        and not fixed_assets
        and package.get("execution_carrier") == "prompt"
    )
    if not fixed_assets and not prompt_only_without_inputs:
        raise DependencyProofError("非 prompt-only 任务的批准功能卡 fixed_assets 必须是非空数组。")
    for index, record in enumerate(fixed_assets):
        label = f"approved-function-card.fixed_assets[{index}]"
        declared_path = None
        if isinstance(record, dict):
            raw_path = _required_text(record.get("path"), f"{label}.path")
            declared_path = project_relative(root, _candidate_path(root, raw_path))
        allow_rejected_fixed_asset = bool(
            (
                allow_rejected_edit_target
                and isinstance(record, dict)
                and record.get("role") == "edit-target"
            )
            or declared_path in allow_rejected_reference_paths
        )
        fixed_asset = resolve_artifact(
            root,
            record,
            label,
            registry=registry,
            require_accepted_image=False,
            allow_rejected_historical=allow_rejected_fixed_asset,
        )
        if (
            fixed_asset.suffix.lower() in IMAGE_SUFFIXES
            and classify_path(fixed_asset) is None
            and fixed_asset.with_suffix(".manifest.json").is_file()
        ):
            # Input-only reference boards are validated through their manifest;
            # the manifest sources, rather than the board composite, are the
            # accepted image assets that must be current.
            collector.add(fixed_asset, label)
            _validate_input_manifest(
                root,
                fixed_asset,
                collector,
                registry=registry,
                require_current_sources=require_current_manifest_sources,
            )
        else:
            collector.add_record(
                record,
                label,
                registry=registry,
                require_accepted_image=not allow_rejected_fixed_asset,
                allow_rejected_historical=allow_rejected_fixed_asset,
            )

    checks = package.get("binary_checks")
    if not isinstance(checks, list) or not checks:
        raise DependencyProofError("PromptPackage.binary_checks 必须是非空数组。")
    check_ids = {
        _required_text(item.get("id"), f"binary_checks[{index}].id")
        for index, item in enumerate(checks)
        if isinstance(item, dict)
    }
    if len(check_ids) != len(checks):
        raise DependencyProofError("PromptPackage.binary_checks 包含无效或重复 ID。")
    task_quality = task.get("quality_bar")
    package_quality = package.get("quality_bar")
    if task_quality is not None and package_quality is not None and task_quality != package_quality:
        raise DependencyProofError("任务与 PromptPackage 的 quality_bar 不一致。")
    quality_bar = package_quality if package_quality is not None else task_quality
    if quality_bar is None:
        quality_bar = DEFAULT_QUALITY_BAR
    if not isinstance(quality_bar, str) or quality_bar not in QUALITY_BAR_VALUES:
        raise DependencyProofError(f"quality_bar 无效：{quality_bar!r}")
    blocking_check_ids = (
        check_ids
        if quality_bar == "strict"
        else {
            str(item.get("id"))
            for item in checks
            if isinstance(item, dict) and item.get("severity") != "soft"
        }
    )
    review_total = _validate_review(
        root,
        review_path,
        output_path,
        output_sha256,
        function_card,
        check_ids,
        blocking_check_ids,
        registry=registry,
    )

    recovery_raw = task.get("recovery_manifest")
    if recovery_raw:
        recovery = resolve_project_path(root, _required_text(recovery_raw, "recovery_manifest"), must_exist=True)
        recovery_data = _load_json(recovery, "下载恢复清单")
        if recovery_data.get("schema") != "twilight.aipai-download-recovery/v1":
            raise DependencyProofError("下载恢复清单 schema 无效。")
        if recovery_data.get("output") != project_relative(root, output_path):
            raise DependencyProofError("下载恢复清单 output 与任务输出不一致。")
        if recovery_data.get("prompt_sha256") != sha256_file(prompt):
            raise DependencyProofError("下载恢复清单 prompt_sha256 与任务不一致。")
        if recovery_data.get("reference_sha256") != [sha256_file(path) for path in references]:
            raise DependencyProofError("下载恢复清单 reference_sha256 与任务不一致。")
        image = recovery_data.get("image")
        if isinstance(image, dict) and str(image.get("sha256") or "").upper() != output_sha256:
            raise DependencyProofError("下载恢复清单 image.sha256 与任务输出不一致。")
        collector.add(recovery, "download-recovery-manifest")

    return DependencyProof(
        output_path=output_path,
        output_sha256=output_sha256,
        task_path=task_path,
        review_path=review_path,
        dependencies=collector.records(),
        input_manifests=tuple(sorted(manifests)),
        review_check_total=review_total,
    )


def apply_dependency_proof(root: Path, proof: DependencyProof) -> dict[str, Any]:
    root = root.expanduser().resolve()
    registry = load_registry(root)
    item = registry_index(registry).get(project_relative(root, proof.output_path))
    if item is None:
        raise DependencyProofError("依赖证明对应的输出未登记。")
    if str(item.get("image_sha256") or "").upper() != proof.output_sha256:
        raise DependencyProofError("应用依赖证明时输出 SHA-256 已变化。")
    if item.get("status") not in ACCEPTED_STATUSES or item.get("review_verdict") != "passed":
        raise DependencyProofError("应用依赖证明时输出不再是 AI 审核通过状态。")
    checked_at = now_iso()
    item["dependencies"] = list(proof.dependencies)
    item["dependency_state"] = "current"
    item["dependency_observed_state"] = "current"
    item["dependency_last_checked_at"] = checked_at
    item["dependency_proof"] = {
        "schema": PROOF_SCHEMA,
        "task": project_relative(root, proof.task_path),
        "review": project_relative(root, proof.review_path),
        "review_check_total": proof.review_check_total,
        "input_manifests": list(proof.input_manifests),
        "proved_at": checked_at,
    }
    item["source_task"] = project_relative(root, proof.task_path)
    item["review_file"] = project_relative(root, proof.review_path)
    save_registry(root, registry)
    return item


def prove_and_apply_generation_dependencies(
    root: Path,
    task_path: Path,
    review_path: Path,
    *,
    require_current_manifest_sources: bool = False,
) -> DependencyProof:
    proof = prove_generation_dependencies(
        root,
        task_path,
        review_path,
        require_current_manifest_sources=require_current_manifest_sources,
    )
    apply_dependency_proof(root, proof)
    return proof
