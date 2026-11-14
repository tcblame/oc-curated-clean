#!/usr/bin/env python3
"""TaskSpec 的读取、哈希、可见性检查派生和路线能力门禁。

TaskSpec 是故事意图、逐格可见性和执行路线的单一真源。它不生成图，
也不替代模型原图审核；它只把容易在 PromptPackage、预检和审核表之间
漂移的要求编译成可验证的结构化契约。
"""

from __future__ import annotations

import hashlib
import copy
import json
import math
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROTOCOL_ROOT = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产"
TASK_SPEC_SCHEMA_PATH = PROTOCOL_ROOT / "TaskSpec.schema.json"
TASK_SPEC_SCHEMA = "twilight.visual-task-spec/v1"
VERSION_RE = re.compile(r"^v[0-9]{3,}$")
WORKFLOW_IDS = frozenset(
    {
        "new-canvas",
        "edit-existing",
        "capability-probe",
        "visual-review",
        "user-delivery",
    }
)
QUALITY_BAR_VALUES = frozenset({"overall-usable", "strict"})
DEFAULT_QUALITY_BAR = "overall-usable"
API_QUALITY_VALUES = frozenset({"auto", "low", "medium", "high", "standard", "hd"})
DEFAULT_QUALITY_COST_THRESHOLD = 0.02
DEFAULT_WORLD_CONTEXT = {
    "world_id": "寻常人间",
    "canon_refs": [
        "01_设定/世界观/世界观设定.md",
        "01_设定/世界观/世界资产规则.md",
    ],
    "rules": [
        "和平、当代、低魔；普通生活物件符合现实使用与受力。",
        "异世界经历只通过已登记的签名物件或明确剧情状态暗示。",
    ],
    "forbidden_drift": [
        "未经批准的魔法光效、赛博结构、夸张神器外观或额外世界体系。",
    ],
}


class TaskSpecError(ValueError):
    """TaskSpec 无法作为当前任务契约使用。"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def relative_project_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise TaskSpecError(f"TaskSpec 路径越出项目目录：{path}") from exc


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TaskSpecError(f"无法读取 TaskSpec：{path}：{exc}") from exc
    if not isinstance(value, dict):
        raise TaskSpecError("TaskSpec 顶层必须是对象。")
    return value


def validate_task_spec(spec: object, *, schema_path: Path = TASK_SPEC_SCHEMA_PATH) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise TaskSpecError("TaskSpec 顶层必须是对象。")
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TaskSpecError(f"TaskSpec schema 无法读取或无效：{schema_path}") from exc
    errors = sorted(
        Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(spec),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        details = []
        for error in errors:
            location = ".".join(str(part) for part in error.absolute_path) or "<root>"
            details.append(f"TaskSpec 不符合 schema（{location}）：{error.message}")
        raise TaskSpecError("\n".join(details))
    validate_page_brief(spec)
    return spec


def validate_task_spec_evidence(
    spec: dict[str, Any],
    *,
    project_root: Path = PROJECT_ROOT,
) -> None:
    """验证 TaskSpec 的证据路径和 SHA-256，避免规格引用漂移文件。

    ``source`` 文本可以是人类可读的职责说明；只有结构化 evidence 的
    ``path``/``sha256`` 对才参与这个确定性检查。
    """

    evidence_groups = [spec.get("approval_evidence", [])]
    provenance = spec.get("provenance")
    if isinstance(provenance, dict):
        evidence_groups.extend(provenance.get(key, []) for key in ("canon", "assets", "feedback"))
    checked: dict[str, str] = {}
    root = project_root.resolve()
    for group in evidence_groups:
        if not isinstance(group, list):
            continue
        for evidence in group:
            if not isinstance(evidence, dict):
                continue
            raw_path = evidence.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip() or raw_path != raw_path.strip() or "\\" in raw_path:
                raise TaskSpecError(f"TaskSpec 证据路径不是规范 POSIX 相对路径：{raw_path!r}")
            candidate = (root / raw_path).resolve()
            try:
                relative = candidate.relative_to(root).as_posix()
            except ValueError as exc:
                raise TaskSpecError(f"TaskSpec 证据路径越出项目目录：{raw_path}") from exc
            if relative != raw_path or not candidate.is_file():
                raise TaskSpecError(f"TaskSpec 证据文件不存在或路径不规范：{raw_path}")
            declared = str(evidence.get("sha256") or "").upper()
            if not re.fullmatch(r"[A-F0-9]{64}", declared):
                raise TaskSpecError(f"TaskSpec 证据 SHA-256 无效：{raw_path}")
            previous = checked.get(relative)
            if previous is not None and previous != declared:
                raise TaskSpecError(f"TaskSpec 同一路径存在冲突证据哈希：{raw_path}")
            actual = sha256_file(candidate)
            if actual != declared:
                raise TaskSpecError(f"TaskSpec 证据 SHA-256 与当前文件不一致：{raw_path}")
            checked[relative] = declared


def validate_kb_application(
    spec: dict[str, Any],
    *,
    project_root: Path = PROJECT_ROOT,
    check_ids: set[str] | None = None,
) -> None:
    """Validate the optional, source-owned KB adoption declaration.

    The declaration is deliberately advisory: its absence never blocks a
    task.  Once present, however, every claimed adoption must bind to the
    immutable receipt and an exact hit; plan/check links are checked locally
    without requiring a future ``after`` artifact.
    """
    declaration = spec.get("kb_application")
    if declaration is None:
        return
    if not isinstance(declaration, dict):
        raise TaskSpecError("TaskSpec.kb_application 必须是对象。")
    receipt_ref = declaration.get("retrieval_receipt")
    if not isinstance(receipt_ref, dict):
        raise TaskSpecError("KB 采用声明缺少 retrieval_receipt。")
    raw_path = receipt_ref.get("path")
    if not isinstance(raw_path, str) or raw_path != raw_path.strip() or not raw_path or "\\" in raw_path:
        raise TaskSpecError("KB 回执路径必须是规范 POSIX 相对路径。")
    receipt_path = (project_root.resolve() / raw_path).resolve()
    if not receipt_path.is_file() or receipt_path.relative_to(project_root.resolve()).as_posix() != raw_path:
        raise TaskSpecError(f"KB 回执文件不存在或路径越出项目：{raw_path}")
    declared_sha = str(receipt_ref.get("sha256") or "").upper()
    if not re.fullmatch(r"[A-F0-9]{64}", declared_sha) or sha256_file(receipt_path) != declared_sha:
        raise TaskSpecError("KB 回执 SHA-256 与当前文件不一致。")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TaskSpecError("KB 回执无法读取。") from exc
    if not isinstance(receipt, dict) or receipt.get("schema") != "personal-kb.retrieval-receipt/v1":
        raise TaskSpecError("KB 回执 schema 无效。")
    retrieval_id = receipt_ref.get("retrieval_id")
    if retrieval_id != receipt.get("retrieval_id"):
        raise TaskSpecError("KB 采用声明的 retrieval_id 与回执不一致。")
    hits = receipt.get("hits")
    if not isinstance(hits, list):
        raise TaskSpecError("KB 回执缺少 hits 数组。")
    hit_map: dict[str, dict[str, Any]] = {}
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get("entry_id"), str):
            raise TaskSpecError("KB 回执包含无效 hit。")
        entry_id = hit["entry_id"]
        if entry_id in hit_map and hit_map[entry_id] != hit:
            raise TaskSpecError(f"KB 回执存在冲突 hit：{entry_id}")
        hit_map[entry_id] = hit
    applications = declaration.get("applications")
    if not isinstance(applications, list):
        raise TaskSpecError("KB 采用声明的 applications 必须是数组。")
    if not applications:
        raise TaskSpecError("KB 采用声明至少需要 1 条实际用途。")
    seen: set[tuple[str, str]] = set()
    seen_entries: set[str] = set()
    allowed_checks = check_ids if check_ids is not None else {item["id"] for item in derive_binary_checks(spec)}
    for index, app in enumerate(applications):
        if not isinstance(app, dict):
            raise TaskSpecError(f"KB 采用项[{index}] 不是对象。")
        entry_id = app.get("entry_id")
        adoption = app.get("adoption")
        if not isinstance(entry_id, str) or entry_id not in hit_map:
            raise TaskSpecError(f"KB 采用项[{index}] 未精确命中回执 entry_id：{entry_id!r}")
        if entry_id in seen_entries:
            raise TaskSpecError(f"KB 采用声明重复引用 entry_id：{entry_id}")
        seen_entries.add(entry_id)
        key = (entry_id, str(app.get("record_rev") or app.get("entry_version") or ""))
        if key in seen:
            raise TaskSpecError(f"KB 采用项重复或冲突：{entry_id}")
        seen.add(key)
        declared_rev = app.get("record_rev", app.get("entry_version"))
        if declared_rev is not None and declared_rev != hit_map[entry_id].get("record_rev"):
            raise TaskSpecError(f"KB entry 版本与回执不一致：{entry_id}")
        if adoption in {"used-decide", "used-fix", "used-write"}:
            plan_ref = app.get("plan_change_ref")
            check_list = app.get("check_ids")
            if not isinstance(plan_ref, str) or not plan_ref.strip():
                raise TaskSpecError(f"KB {adoption} 必须有可定位的 plan_change_ref：{entry_id}")
            plan_ref = plan_ref.strip()
            if not _task_spec_field_exists(spec, plan_ref):
                raise TaskSpecError(f"KB {adoption} 的 plan_change_ref 未定位到当前 TaskSpec 字段：{plan_ref}")
            if not isinstance(check_list, list) or not check_list or not set(check_list).issubset(allowed_checks):
                raise TaskSpecError(f"KB {adoption} 的 check_ids 必须映射现有验收项：{entry_id}")
            if len(set(check_list)) != len(check_list):
                raise TaskSpecError(f"KB 采用声明重复映射验收项：{entry_id}")


def _task_spec_field_exists(spec: dict[str, Any], reference: str) -> bool:
    """Resolve a dotted plan reference against the current TaskSpec.

    List segments may use a numeric index or an item's stable ``id``/
    ``panel_id`` (``panels.P1.summary``), so a declaration cannot hide a
    made-up plan location behind an arbitrary non-empty string.
    """
    if not isinstance(reference, str) or not reference.strip():
        return False
    normalized = re.sub(r"\[([^]]+)\]", r".\1", reference.strip())
    parts = [part for part in normalized.split(".") if part]
    if not parts or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
        return False
    current: Any = spec
    for part in parts:
        if isinstance(current, dict):
            if part not in current:
                return False
            current = current[part]
        elif isinstance(current, list):
            if part.isdigit():
                index = int(part)
                if index >= len(current):
                    return False
                current = current[index]
                continue
            matches = [item for item in current if isinstance(item, dict) and part in {str(item.get("id")), str(item.get("panel_id"))}]
            if len(matches) != 1:
                return False
            current = matches[0]
        else:
            return False
    return True


def load_task_spec(
    path: Path,
    *,
    expected_task_id: str | None = None,
    expected_version: str | None = None,
    expected_sha256: str | None = None,
    project_root: Path = PROJECT_ROOT,
) -> tuple[dict[str, Any], str]:
    path = path.resolve()
    if not path.is_file():
        raise TaskSpecError(f"TaskSpec 不存在：{path}")
    actual_sha256 = sha256_file(path)
    if expected_sha256 is not None and actual_sha256 != expected_sha256.upper():
        raise TaskSpecError("TaskSpec SHA-256 与任务声明不一致。")
    spec = validate_task_spec(load_json(path))
    if expected_task_id is not None and spec.get("task_id") != expected_task_id:
        raise TaskSpecError("TaskSpec.task_id 与当前任务不一致。")
    if expected_version is not None and spec.get("version") != expected_version:
        raise TaskSpecError("TaskSpec.version 与当前任务不一致。")
    validate_task_spec_evidence(spec, project_root=project_root)
    return spec, actual_sha256


def validate_page_brief(spec: dict[str, Any]) -> None:
    """Opt-in free-panel page; never reinterpret historical panel inputs."""
    design = spec.get("prompt_design")
    if not isinstance(design, dict) or "page_brief" not in design:
        return
    brief = design["page_brief"]
    if not isinstance(brief, str) or not brief.strip():
        raise TaskSpecError("page_brief 必须是非空文字。")
    if design.get("profile") != "zh-comic-v2":
        raise TaskSpecError("page_brief 只支持显式 zh-comic-v2。")
    if spec.get("panels") != []:
        raise TaskSpecError("page_brief 必须使用空 panels；不能混合逐格设计。")
    if design.get("text_policy") not in {"silent", "exact_only", "natural_dialogue_and_sfx"}:
        raise TaskSpecError("page_brief 必须明确 text_policy。")
    if design.get("text_policy") == "silent" and design.get("text"):
        raise TaskSpecError("silent text_policy conflicts with specified text")
    if spec.get("workflow_id", "new-canvas") != "new-canvas" or spec.get("production", {}).get("method") == "edit-existing":
        raise TaskSpecError("page_brief 仅支持 new-canvas，不支持已有图编辑。")
    if spec.get("production", {}).get("mode") == "edit" and spec.get("production", {}).get("method") != "reference-multipart":
        raise TaskSpecError("page_brief 的 edit 载体仅支持 reference-multipart。")
    if design.get("story_logic"):
        raise TaskSpecError("page_brief 与 story_logic 不可并用；故事只写一次。")
    if spec.get("relations") or spec.get("allowed_state_changes"):
        raise TaskSpecError("page_brief 暂不支持 relations/allowed_state_changes；使用页级连续性约束。")
    contract = spec.get("request_contract", {})
    if contract.get("preserve") or contract.get("changes"):
        raise TaskSpecError("page_brief 不支持逐格 preserve/changes。")
    if design.get("continuity", {}).get("per_panel"):
        raise TaskSpecError("page_brief 不支持 continuity.per_panel。")
    def reject_panel_scope(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("panel_id") is not None or value.get("panel_ids") or value.get("allowed_panels"):
                raise TaskSpecError("page_brief 不支持 panel_id/panel_ids/allowed_panels 作用域。")
            for child in value.values():
                reject_panel_scope(child)
        elif isinstance(value, list):
            for child in value:
                reject_panel_scope(child)
    for value in (design, contract, *(spec.get(key, []) for key in ("must_show", "must_hide", "out_of_frame", "not_focus", "position_anchors"))):
        reject_panel_scope(value)


def normalize_task_spec(raw: dict[str, Any]) -> dict[str, Any]:
    """Expand defaults without inventing approval or design.

    A new canvas with multiple independent references must use the provider's
    multipart edit contract.  This is a transport default, not a claim that
    the provider has stable multi-reference production quality.
    """
    spec = copy.deepcopy(raw)
    for key in ("must_show", "must_hide", "out_of_frame", "not_focus", "position_anchors", "relations", "allowed_state_changes"):
        spec.setdefault(key, [])
    panels = spec.get("panels", [])
    for panel in panels if isinstance(panels, list) else []:
        if isinstance(panel, dict):
            for key in ("must_show", "must_hide", "out_of_frame", "not_focus", "relations", "allowed_state_changes"):
                panel.setdefault(key, [])
    spec.setdefault("quality_bar", DEFAULT_QUALITY_BAR)
    production = spec.get("production")
    mode = production.get("mode") if isinstance(production, dict) else None
    method = production.get("method") if isinstance(production, dict) else None
    references = production.get("references") if isinstance(production, dict) else None
    if isinstance(production, dict) and isinstance(references, list):
        if mode is None and method is None and len(references) >= 2:
            production["mode"] = "edit"
            production["method"] = "reference-multipart"
            mode = "edit"
            method = "reference-multipart"
        elif mode is None and method in {"edit-existing", "reference-multipart"}:
            production["mode"] = "edit"
            mode = "edit"
        elif method is None and mode == "edit" and len(references) >= 2:
            production["method"] = "reference-multipart"
            method = "reference-multipart"
    workflow_default = (
        "new-canvas"
        if method == "reference-multipart"
        else ("edit-existing" if mode == "edit" else "new-canvas")
    )
    spec.setdefault("workflow_id", workflow_default)
    spec.setdefault("provenance", {"canon": [], "assets": [], "feedback": [], "owner": "task-spec"})
    spec.setdefault("route", {
        "selected": "exploration",
        "exploration": {"purpose": "生成并审核当前画面", "allowed": True, "required_capabilities": [], "delivery_claim": "模型候选图须经像素审核与用户确认"},
        "controlled": {"purpose": "当前未声明精确受控能力", "allowed": False, "required_capabilities": [], "delivery_claim": "不宣称未经验证的逐像素保持能力"},
    })
    design = spec.get("prompt_design")
    if isinstance(design, dict) and any(value for value in design.values()):
        # New structured tasks always carry the project world boundary.  The
        # author may refine the rules, but an omitted world block must not
        # silently produce a context-free image prompt.
        world_key = "world_context" if isinstance(design.get("world_context"), dict) else "world_state"
        world = design.setdefault(world_key, {})
        if isinstance(world, dict):
            for key, value in DEFAULT_WORLD_CONTEXT.items():
                world.setdefault(key, copy.deepcopy(value))
    validate_page_brief(spec)
    return spec


def location_reference_is_omitted(design: dict[str, Any], location_id: object) -> bool:
    """Every declaration of this non-empty location must explicitly omit its image."""
    assets = design.get("assets", [])
    if not isinstance(location_id, str) or not location_id.strip() or not isinstance(assets, list):
        return False
    matching_assets = [
        item for item in assets
        if (item.get("id") if isinstance(item, dict) else item) == location_id
    ]
    return bool(matching_assets) and all(
        isinstance(item, dict) and item.get("reference") is False
        for item in matching_assets
    )


def validate_prompt_design_contract(spec: dict[str, Any], project_root: Path) -> None:
    """Validate the high-value structured prompt fields before preparation.

    Schema validation catches types.  This function catches project meaning:
    world references must exist, an approved location must have its spatial
    bible and an approved plate unless its asset explicitly omits a location
    reference, and a newly named location may only create a persistent
    provisional location asset when the TaskSpec explicitly authorizes it.
    Provisional controls approval, not whether the asset is retained for
    later reuse.
    """

    design = spec.get("prompt_design")
    if not isinstance(design, dict) or not any(value for value in design.values()):
        return
    high_risk = design.get("high_risk_boundaries", [])
    if isinstance(high_risk, list) and len(high_risk) > 5:
        raise TaskSpecError("prompt_design.high_risk_boundaries 最多 5 项；请保留可审核的高风险错误。")
    world = design.get("world_context") or design.get("world_state")
    if isinstance(world, dict):
        canon_refs = world.get("canon_refs", [])
        if not isinstance(canon_refs, list):
            raise TaskSpecError("prompt_design.world_context.canon_refs 必须是数组。")
        for raw_path in canon_refs:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise TaskSpecError("世界背景 canon_refs 必须是非空项目相对路径。")
            candidate = (project_root.resolve() / raw_path).resolve()
            try:
                canonical = candidate.relative_to(project_root.resolve()).as_posix()
            except ValueError as exc:
                raise TaskSpecError(f"世界背景 Canon 文件路径越出项目：{raw_path}") from exc
            if not candidate.is_file() or canonical != raw_path:
                raise TaskSpecError(f"世界背景 Canon 文件不存在或路径不规范：{raw_path}")
        if not str(world.get("world_id") or "").strip():
            raise TaskSpecError("结构化提示词必须明确 world_id。")
    gaps = design.get("reference_coverage_gaps", [])
    for item in gaps if isinstance(gaps, list) else []:
        if isinstance(item, dict) and item.get("blocks_generation"):
            raise TaskSpecError(f"参考覆盖缺口阻断生成：{item.get('description') or '<未说明>'}")
    binding = design.get("scene_binding")
    if not isinstance(binding, dict):
        return
    status = binding.get("location_status")
    location_id = binding.get("location_id")
    if status == "new":
        if binding.get("allow_new_location_scaffold") is not True:
            raise TaskSpecError("新地点必须显式设置 allow_new_location_scaffold=true；不会暗中创建地点资产。")
        if not str(binding.get("location_name") or "").strip():
            raise TaskSpecError("新地点必须填写 location_name，才能创建长期地点骨架。")
        if not str(binding.get("location_category") or "").strip():
            raise TaskSpecError("新地点必须填写 location_category。")
        return
    if status not in {"approved", "provisional"}:
        raise TaskSpecError(f"scene_binding.location_status 无效：{status!r}")
    for key in ("location_card", "space_bible") if status == "approved" else ():
        raw_path = binding.get(key)
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise TaskSpecError(f"{status} 地点必须绑定 {key}。")
        candidate = (project_root.resolve() / raw_path).resolve()
        try:
            canonical = candidate.relative_to(project_root.resolve()).as_posix()
        except ValueError as exc:
            raise TaskSpecError(f"地点 {key} 路径越出项目：{raw_path}") from exc
        if not candidate.is_file() or canonical != raw_path:
            raise TaskSpecError(f"地点 {key} 不存在或路径不规范：{raw_path}")
    omit_location_reference = location_reference_is_omitted(design, location_id)
    plate = binding.get("approved_plate")
    if omit_location_reference and "approved_plate" in binding:
        raise TaskSpecError("当前地点资产显式 reference=false 时不得同时声明 approved_plate。")
    if status == "approved" and not omit_location_reference and (not isinstance(plate, str) or not plate.strip()):
        raise TaskSpecError("approved 地点必须绑定 approved_plate；仅当前地点资产显式 reference=false 时可不附地点图。")
    if plate:
        candidate = (project_root.resolve() / str(plate)).resolve()
        try:
            canonical = candidate.relative_to(project_root.resolve()).as_posix()
        except ValueError as exc:
            raise TaskSpecError(f"approved_plate 路径越出项目：{plate}") from exc
        if not candidate.is_file() or canonical != plate:
            raise TaskSpecError(f"approved_plate 不存在或路径不规范：{plate}")
        production = spec.get("production") if isinstance(spec.get("production"), dict) else {}
        refs = production.get("references", [])
        scene_reference = any(isinstance(ref, dict) and ref.get("path") == plate and ref.get("role") == "scene-reference" for ref in refs)
        first_ref = refs[0] if isinstance(refs, list) and refs else None
        contract = spec.get("request_contract")
        edit_baseline = (
            spec.get("workflow_id") == "edit-existing"
            and production.get("method") == "edit-existing"
            and production.get("mode") == "edit"
            and isinstance(first_ref, dict)
            and first_ref.get("path") == plate
            and first_ref.get("role") == "edit-target"
            and isinstance(contract, dict)
            and contract.get("baseline_path") == plate
        )
        if not (scene_reference or edit_baseline):
            raise TaskSpecError(
                "approved_plate 必须作为 scene-reference 上传，或在 workflow_id/method 均为 edit-existing、mode=edit 时，"
                "作为匹配 request_contract.baseline_path 的首张 edit-target 上传。"
            )


def design_diagnostics(spec: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Check explicit visibility conflicts; prose risks are advisory, not new gates."""
    validate_page_brief(spec)
    errors: list[str] = []
    warnings: list[str] = []
    panel_ids = [panel["panel_id"] for panel in spec["panels"]]
    if len(panel_ids) != len(set(panel_ids)):
        errors.append("panel_id 重复；每个视图或分镜必须有唯一编号。")
    for key, scope_field in (("relations", "panel_ids"), ("allowed_state_changes", "allowed_panels")):
        definitions = {item["id"]: item for item in spec[key]}
        if len(definitions) != len(spec[key]):
            errors.append(f"{key} 存在重复 ID。")
        for item in spec[key]:
            if set(item.get(scope_field, [])) - set(panel_ids):
                errors.append(f"{item['id']} 引用了不存在的 panel_id。")
            if key == "allowed_state_changes" and not item[scope_field]:
                errors.append(f"{item['id']} 的允许变化必须指定适用分镜。")
        for panel in spec["panels"]:
            for ref in panel[key]:
                if ref not in definitions:
                    errors.append(f"{panel['panel_id']} 引用了不存在的 {key}：{ref}")
                elif definitions[ref].get(scope_field) and panel["panel_id"] not in definitions[ref][scope_field]:
                    errors.append(f"{ref} 的分镜引用与声明作用域冲突。")
        if key == "allowed_state_changes":
            for item in spec[key]:
                refs = {panel["panel_id"] for panel in spec["panels"] if item["id"] in panel[key]}
                if refs and refs != set(item[scope_field]):
                    errors.append(f"{item['id']} 的允许分镜与分镜引用不一致。")
    items = visibility_items(spec)
    if spec.get("production"):
        review_items(spec)  # Also reject relation/visibility ID collisions.
    visibility: dict[tuple[str, str], set[str]] = {}
    for item in items:
        panel = item.get("panel_id")
        if panel is not None and panel not in panel_ids:
            errors.append(f"{item['id']} 引用了不存在的 panel_id：{panel}")
        for scope in ([panel] if panel else (panel_ids or (["PAGE"] if "page_brief" in spec.get("prompt_design", {}) else []))):
            key = (scope, item.get("object_id", item["description"].strip()))
            visibility.setdefault(key, set()).add(item["visibility"])
        if item.get("severity") == "hard" and not item.get("severity_reason"):
            warnings.append(f"{item['id']} 为 hard；建议说明它如何影响用户目标，未自动降级。")
    for (panel, obj), values in visibility.items():
        if "must_show" in values and values & {"must_hide", "out_of_frame"}:
            errors.append(f"{panel} 的 {obj} 同时要求可见和不可见。")
    prose = json.dumps(spec, ensure_ascii=False).lower()
    if "front-readable" in prose or ("screen-right" in prose and len(panel_ids) > 1):
        warnings.append("检查物体坐标与画面坐标：侧面不必正面可读，同一固定装饰可因视角遮挡。")
    if len(items) > 8 and all(item.get("severity") == "hard" for item in items):
        warnings.append("全部细节均被设为 hard；核对是否确为用户要求，不以通过数量代替整体观感。")
    return errors, warnings


def relation_panels(spec: dict[str, Any], relation: dict[str, Any]) -> list[str]:
    references = {panel["panel_id"] for panel in spec["panels"] if relation["id"] in panel["relations"]}
    selected = set(relation.get("panel_ids", [])) or references
    return [panel["panel_id"] for panel in spec["panels"] if not selected or panel["panel_id"] in selected]


def _structured_prompt_review_items(spec: dict[str, Any], known: set[str]) -> list[dict[str, Any]]:
    """把只存在于 Prompt 设计里的硬约束同步到审核功能卡。

    这些项目只对显式使用 ``prompt_design`` 的新任务生效，旧生产包的
    review/check ID 保持不变。模型无法被 Prompt 保证成功，但没有对应
    的审核项就连失败都不会被发现，因此文字、连续性和高风险边界必须
    至少进入同一份 fresh-context 审核清单。
    """

    design = spec.get("prompt_design")
    if not isinstance(design, dict) or not any(value for value in design.values()):
        return []
    result: list[dict[str, Any]] = []

    def add(item: dict[str, Any]) -> None:
        item_id = str(item["id"])
        if item_id in known:
            raise TaskSpecError(f"Prompt 设计审核项 ID 重复：{item_id}")
        known.add(item_id)
        result.append(item)

    validate_page_brief(spec)
    if "page_brief" in design:
        add({"id": "PROMPT-PAGE-BRIEF", "description": design["page_brief"],
             "visibility": "must_show", "panel_id": None, "severity": "hard", "check_type": "page-brief"})
    policy = design.get("text_policy")
    text_items = design.get("text", [])

    def extra_text_allowed(item: dict[str, Any]) -> bool:
        if policy is None:
            return item.get("allow_extra_text") is True
        if policy != "natural_dialogue_and_sfx":
            return False
        scope = item.get("panel_id")
        applicable = [entry for entry in text_items if isinstance(entry, dict)
                      and entry.get("panel_id") in {None, scope}]
        return not any(entry.get("allow_extra_text") is False for entry in applicable)
    if isinstance(text_items, list):
        for index, item in enumerate(text_items, 1):
            if not isinstance(item, dict) or not str(item.get("exact") or "").strip():
                continue
            panel = str(item.get("panel_id") or "PAGE")
            carrier = str(item.get("carrier") or "文字")
            if "page_brief" in design and item.get("placement"):
                carrier += "；位置与时机：" + str(item["placement"])
            exact = str(item["exact"]).strip()
            occurrences = item.get("occurrences", 1)
            if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 1:
                occurrences = 1
            count_text = "一次" if occurrences == 1 else f"{occurrences} 次"
            add({
                "id": f"PROMPT-TEXT-{panel}-{index:02d}",
                "description": f"{panel} 的 {carrier} 逐字显示“{exact}”，出现{count_text}",
                "visibility": "must_show",
                "panel_id": None if panel == "PAGE" else panel,
                "severity": item.get("severity") if item.get("severity") in {"hard", "soft"} else "hard",
                "check_type": "exact-text",
                "allow_extra_text": extra_text_allowed(item),
            })

    if policy is not None:
        policy_scopes = spec.get("panels", []) or ([{"panel_id": "PAGE"}] if "page_brief" in design else [])
        for panel in policy_scopes:
            panel_id = panel["panel_id"]
            allow_extra = extra_text_allowed({"panel_id": panel_id})
            instruction = (
                "无任何对白、拟声词或旁白"
                if policy == "silent" else
                ("允许少量自然对白或拟声词，指定文字仍须逐字保留，不用解释性旁白补画面"
                 if allow_extra else "仅允许本格适用的指定文字，不添加其它文字")
            )
            add({
                "id": f"PROMPT-TEXT-POLICY-{panel_id}",
                "description": instruction + "；禁止标题、页码、格号或水印。",
                "visibility": "must_show",
                "panel_id": None if panel_id == "PAGE" else panel_id,
                "severity": "hard",
                "check_type": "text-policy",
                "allow_extra_text": allow_extra,
            })

    continuity = design.get("continuity")
    if isinstance(continuity, dict):
        for index, invariant in enumerate(continuity.get("invariants", []), 1):
            if str(invariant).strip():
                add({
                    "id": f"PROMPT-CONTINUITY-INVARIANT-{index:02d}",
                    "description": str(invariant).strip(),
                    "visibility": "must_show",
                    "panel_id": None,
                    "severity": "hard",
                    "check_type": "continuity",
                })
        for index, state in enumerate(continuity.get("state_chain", []), 1):
            if str(state).strip():
                add({
                    "id": f"PROMPT-STATE-CHAIN-{index:02d}",
                    "description": str(state).strip(),
                    "visibility": "must_show",
                    "panel_id": None,
                    "severity": "hard",
                    "check_type": "continuity",
                })
        per_panel = continuity.get("per_panel", [])
        if isinstance(per_panel, list):
            for item in per_panel:
                if not isinstance(item, dict) or not str(item.get("state") or "").strip():
                    continue
                panel = str(item.get("panel_id") or "PAGE")
                add({
                    "id": f"PROMPT-PANEL-STATE-{panel}",
                    "description": str(item["state"]).strip(),
                    "visibility": "must_show",
                    "panel_id": None if panel == "PAGE" else panel,
                    "severity": "hard",
                    "check_type": "continuity",
                })

    boundaries = design.get("high_risk_boundaries", [])
    if isinstance(boundaries, list):
        for index, boundary in enumerate(boundaries, 1):
            value = str(boundary).strip()
            if value:
                add({
                    "id": f"PROMPT-HIGH-RISK-{index:02d}",
                    "description": value,
                    "visibility": "must_show",
                    "panel_id": None,
                    "severity": "hard",
                    "check_type": "high-risk",
                })

    # 用户最常退回的三类问题：场景不一致、前后逻辑打架、动作神态不对。
    # 写进 Prompt 的这些内容必须同时成为审核项，否则审核者不会去看。
    for key, prefix in (("scene_lock", "PROMPT-SCENE-LOCK"), ("story_logic", "PROMPT-STORY-LOGIC")):
        values = design.get(key, [])
        for index, value in enumerate(values if isinstance(values, list) else [], 1):
            if str(value).strip():
                add({
                    "id": f"{prefix}-{index:02d}",
                    "description": str(value).strip(),
                    "visibility": "must_show",
                    "panel_id": None,
                    "severity": "hard",
                    "check_type": "continuity",
                })
    for panel in spec.get("panels", []):
        for index, value in enumerate(panel.get("layout") or [], 1):
            if str(value).strip():
                add({
                    "id": f"PROMPT-PANEL-LAYOUT-{panel['panel_id']}-{index:02d}",
                    "description": f"位置：{str(value).strip()}",
                    "visibility": "must_show",
                    "panel_id": panel["panel_id"],
                    "severity": "hard",
                    "check_type": "continuity",
                })
        for key, label in (("action", "动作"), ("expression", "神态")):
            value = str(panel.get(key) or "").strip()
            if value:
                add({
                    "id": f"PROMPT-PANEL-{key.upper()}-{panel['panel_id']}",
                    "description": f"{label}：{value}",
                    "visibility": "must_show",
                    "panel_id": panel["panel_id"],
                    "severity": "hard" if key == "action" else "soft",
                })
    return result


def review_items(spec: dict[str, Any]) -> list[dict[str, Any]]:
    validate_page_brief(spec)
    items = visibility_items(spec)
    if not spec.get("production"):
        return items  # Preserve historical contracts, including old check IDs.
    known = {item["id"] for item in items}
    for relation in spec["relations"]:
        if relation["id"] in known:
            raise TaskSpecError(f"关系与验收项 ID 重复：{relation['id']}")
        known.add(relation["id"])
        scope = relation_panels(spec, relation)
        items.append({"id": relation["id"], "description": f"适用于 {'、'.join(scope)}：{relation['description']}",
                      "visibility": "must_show", "panel_id": scope[0] if len(scope) == 1 else None,
                      "severity": "hard" if relation.get("hard") else "soft"})
    contract = spec.get("request_contract", {})
    for kind, label in (("preserve", "必须保留已认可内容"), ("changes", "本次必须完成的修改")):
        for item in contract.get(kind, []):
            item_id = f"CONTRACT-{kind}-{item['id']}"
            if item_id in known:
                raise TaskSpecError(f"用户请求验收项 ID 重复：{item_id}")
            known.add(item_id)
            items.append({"id": item_id, "panel_id": item["panel_id"],
                          "description": f"{label}：{item['description']}",
                          "visibility": "must_show", "severity": "hard"})
    items.extend(_structured_prompt_review_items(spec, known))
    return items


def validate_request_contract(spec: dict[str, Any], project_root: Path) -> None:
    """Bind explicit user requirements to transport inputs and review scope.

    Old compiled specs remain readable. New prepare calls require this contract;
    an empty reference list is an explicit declaration, never a fallback.
    """
    contract = spec.get("request_contract")
    if contract is None:
        return
    evidence = {item["path"] for item in spec["approval_evidence"]}
    if contract["evidence_path"] not in evidence:
        raise TaskSpecError("request_contract.evidence_path 必须绑定本任务的用户批准证据。")
    production = spec["production"]
    required = contract["required_references"]
    actual = production.get("references", [])
    expected_pairs = [(item["path"], item["role"]) for item in required]
    if expected_pairs != [(item["path"], item["role"]) for item in actual]:
        raise TaskSpecError("实际参考图及用途与用户必需参考清单不一致；不得漏传、替换或换序。")
    root = project_root.resolve()
    resolved = []
    for item in required:
        path = (root / item["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.relative_to(root).as_posix() != item["path"]:
            raise TaskSpecError(f"必需参考路径不存在或不规范：{item['path']}")
        if not item["purpose"].strip():
            raise TaskSpecError("必需参考必须说明具体用途。")
        resolved.append(path)
    if len(resolved) != len(set(resolved)):
        raise TaskSpecError("必需参考清单重复引用同一文件。")
    baseline = contract.get("baseline_path")
    if contract["preserve"] or production.get("method") == "edit-existing":
        if not baseline or not required or expected_pairs[0] != (baseline, "edit-target"):
            raise TaskSpecError("局部修改/保留要求必须绑定第一张 edit-target 作为认可基线。")
    if baseline and (not required or expected_pairs[0] != (baseline, "edit-target")):
        raise TaskSpecError("baseline_path 必须对应第一张 edit-target。")
    if production.get("method") == "edit-existing" and not contract["changes"]:
        raise TaskSpecError("编辑任务必须明确本次修改范围。")
    if sum(item["role"] == "edit-target" for item in required) > 1:
        raise TaskSpecError("只能有一张 edit-target。")
    design = spec.get("prompt_design")
    # zh-comic 是新任务默认写法：缺 prohibited_inheritance 只在体检提示里提醒，
    # 不阻断，否则默认值一改就会让所有旧式规格无法准备。
    strict_structured = not str((design or {}).get("profile") or "").startswith("zh-comic") if isinstance(design, dict) else False
    if isinstance(design, dict) and any(value for value in design.values()) and required:
        for index, item in enumerate(required, 1):
            if item.get("role") == "edit-target" or not strict_structured:
                continue
            prohibited = item.get("prohibited_inheritance")
            if not isinstance(prohibited, list) or not prohibited:
                raise TaskSpecError(f"结构化提示词的 Image {index} 必须填写 prohibited_inheritance，明确禁止继承的背景、动作或布局。")
        if len(required) > 3:
            evidence = design.get("reference_evidence", [])
            explained = {item.get("image_id") for item in evidence if isinstance(item, dict)} if isinstance(evidence, list) else set()
            missing = [f"Image {index}" for index in range(4, len(required) + 1) if f"Image {index}" not in explained]
            if missing:
                raise TaskSpecError("超过 3 张参考图时，必须说明新增证据：" + "、".join(missing))
    if isinstance(design, dict) and any(value for value in design.values()):
        iteration = design.get("iteration")
        if isinstance(iteration, dict) and iteration.get("change_scope") == "single-variable":
            if not str(iteration.get("variable_id") or "").strip():
                raise TaskSpecError("single-variable 迭代必须填写 variable_id。")
            if len(spec.get("request_contract", {}).get("changes", [])) > 1:
                raise TaskSpecError("single-variable 迭代只能有一项 request_contract.changes。")
    panels = {item["panel_id"] for item in spec["panels"]}
    scopes: dict[tuple[str, str], str] = {}
    ids = set()
    for kind in ("preserve", "changes"):
        for item in contract[kind]:
            key = (item["panel_id"], item["feature"].strip().casefold())
            if item["panel_id"] not in panels or not key[1]:
                raise TaskSpecError("保留/修改要求必须指定已有分镜和非空 feature。")
            if key in scopes:
                raise TaskSpecError("同一分镜的同一 feature 不能重复声明或同时保留与修改。")
            if item["id"] in ids:
                raise TaskSpecError("保留/修改要求的 id 必须唯一。")
            scopes[key] = kind
            ids.add(item["id"])


def validate_request_snapshot_contract(task: dict[str, Any], project_root: Path) -> None:
    """Check actual upload order/roles and mandatory review items before reserve."""
    spec = task.get("task_spec")
    if not isinstance(spec, dict) or "request_contract" not in spec:
        return
    validate_request_contract(spec, project_root)
    contract = spec["request_contract"]
    if task.get("request_contract") != contract:
        raise TaskSpecError("发送前用户请求契约丢失或发生变化。")
    expected = contract["required_references"]
    actual = task.get("references", [])
    if [relative_project_path(project_root, path) for path in actual] != [item["path"] for item in expected]:
        raise TaskSpecError("发送前实际上传文件与必需参考清单不一致。")
    roles = task["prompt_package"]["reference_roles"]
    if [(item["path"], item["role"]) for item in roles] != [(item["path"], item["role"]) for item in expected]:
        raise TaskSpecError("发送前参考用途发生变化。")
    checks = {item["id"]: item for item in task["prompt_package"]["binary_checks"]}
    for check in derive_binary_checks(spec):
        if any(item.startswith("CONTRACT-") for item in check["task_spec_item_ids"]):
            if checks.get(check["id"]) != check:
                raise TaskSpecError("发送前缺少或改写了保留/修改范围的硬验收项。")


def get_workflow_id(spec: dict[str, Any]) -> str | None:
    """Return the user-facing task flow without confusing it with API mode."""

    value = spec.get("workflow_id")
    if value is None:
        return None
    if not isinstance(value, str) or value not in WORKFLOW_IDS:
        raise TaskSpecError(f"TaskSpec.workflow_id 无效：{value!r}")
    return value


def get_quality_bar(spec: dict[str, Any]) -> str:
    """Return the acceptance level; old specs retain their explicit checks."""

    value = spec.get("quality_bar")
    if value is None:
        return DEFAULT_QUALITY_BAR
    if not isinstance(value, str) or value not in QUALITY_BAR_VALUES:
        raise TaskSpecError(f"TaskSpec.quality_bar 无效：{value!r}")
    return value


def get_api_quality(spec: dict[str, Any]) -> str | None:
    """Return the optional provider quality field, separate from quality_bar."""

    production = spec.get("production")
    if not isinstance(production, dict):
        return None
    value = production.get("quality")
    if value is None:
        return None
    if not isinstance(value, str) or value not in API_QUALITY_VALUES:
        raise TaskSpecError(f"TaskSpec.production.quality 无效：{value!r}")
    return value


def get_quality_cost_threshold(spec: dict[str, Any]) -> float:
    """Return the per-image threshold used by the high-quality cost gate."""

    production = spec.get("production")
    value = (
        production.get("quality_cost_threshold", DEFAULT_QUALITY_COST_THRESHOLD)
        if isinstance(production, dict)
        else DEFAULT_QUALITY_COST_THRESHOLD
    )
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaskSpecError("TaskSpec.production.quality_cost_threshold 必须是非负数字。")
    if not math.isfinite(float(value)) or float(value) < 0:
        raise TaskSpecError("TaskSpec.production.quality_cost_threshold 必须是非负有限数字。")
    return float(value)


def _items(spec: dict[str, Any], key: str, panel_id: str | None = None) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    raw = spec.get(key, [])
    if isinstance(raw, list):
        values.extend(item for item in raw if isinstance(item, dict))
    for panel in spec.get("panels", []):
        if not isinstance(panel, dict):
            continue
        current_panel = str(panel.get("panel_id") or "")
        if panel_id is not None and current_panel != panel_id:
            continue
        panel_items = panel.get(key, [])
        if isinstance(panel_items, list):
            for item in panel_items:
                if isinstance(item, dict):
                    copied = dict(item)
                    declared_panel = copied.get("panel_id")
                    if declared_panel is not None and str(declared_panel) != current_panel:
                        raise TaskSpecError(
                            f"{current_panel} 的 {key} 项 {copied.get('id') or '<unknown>'} "
                            f"声明了冲突的 panel_id：{declared_panel}。"
                        )
                    copied.setdefault("panel_id", current_panel)
                    values.append(copied)
    if panel_id is not None:
        values = [item for item in values if str(item.get("panel_id") or "") == panel_id]
    return values


def visibility_items(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """展开全局和逐格的可见性要求，并拒绝重复 ID。"""

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in ("must_show", "must_hide", "out_of_frame", "not_focus"):
        for item in _items(spec, key):
            normalized = dict(item)
            normalized["visibility"] = key
            item_id = str(normalized.get("id") or "")
            if not item_id:
                raise TaskSpecError(f"{key} 中存在缺少 id 的可见性要求。")
            # ID 是跨 PromptPackage、功能卡和审核结果的稳定键，不能在
            # 不同可见性集合或不同 panel 中复用，否则无法判定真实职责。
            if item_id in seen:
                raise TaskSpecError(f"TaskSpec 可见性要求重复：{item_id}")
            seen.add(item_id)
            result.append(normalized)
    return result


def derive_binary_checks(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """把可见性要求派生为带严重级别的二元检查。

    ``overall-usable`` 只把 TaskSpec 明确标成 hard 的核心要求作为硬门槛；
    没有明确标注的细节默认是 soft。``strict`` 会把所有检查提升为 hard。
    这些检查只描述“审核时要看什么”，不声称模型一定能做到。
    """

    checks: list[dict[str, Any]] = []
    check_ids: dict[str, str] = {}
    quality = get_quality_bar(spec)
    for item in review_items(spec):
        panel = str(item.get("panel_id") or "PAGE")
        visibility = str(item["visibility"])
        item_id = str(item["id"])
        check_id = re.sub(r"[^A-Za-z0-9.-]+", "-", f"CHK-TS-{panel}-{visibility}-{item_id}")
        previous_item = check_ids.get(check_id)
        if previous_item is not None:
            raise TaskSpecError(
                f"派生 binary_check ID 碰撞：{check_id}（TaskSpec 项 {previous_item} 与 {item_id}）。"
            )
        check_ids[check_id] = item_id
        description = str(item.get("description") or item_id)
        check_type = item.get("check_type")
        if check_type == "exact-text":
            question = f"{panel} 原图中的画内文字是否逐字符合：{description}？"
            extra = "，且没有未声明的额外文字" if not item.get("allow_extra_text") else ""
            condition = f"{panel} 中画内文字逐字符合 {description}{extra}。"
        elif check_type == "text-policy":
            question = f"{panel} 原图是否符合文字策略：{description}？"
            condition = f"{panel} 的画内文字符合策略：{description}。"
        elif check_type == "page-brief":
            question = f"整页是否按顺序实现简报中的必要事件与结果：{description}？"
            condition = f"整页叙事符合简报；分格数由画面决定，不按句数计格：{description}。"
        elif check_type == "continuity":
            question = f"原图各格是否保持连续性约束：{description}？"
            condition = f"所有适用分格都满足连续性约束：{description}。"
        elif check_type == "high-risk":
            question = f"原图是否满足高风险边界：{description}？"
            condition = f"原图没有违反高风险边界：{description}。"
        elif visibility == "must_show":
            question = f"{panel} 原图是否看见：{description}？"
            condition = f"{panel} 中清楚看见 {description}。"
        elif visibility in {"must_hide", "out_of_frame"}:
            question = f"{panel} 原图是否没有出现：{description}？"
            condition = f"{panel} 中没有看见 {description}，且没有以替身、重复物或地面图案出现。"
        else:
            question = f"{panel} 原图是否没有把 {description} 作为视觉焦点？"
            condition = f"{panel} 的主要视觉焦点不是 {description}。"
        requested_severity = item.get("severity")
        severity = (
            "hard"
            if quality == "strict"
            else requested_severity
            if requested_severity in {"hard", "soft"}
            else "soft"
        )
        record: dict[str, Any] = {
            "id": check_id,
            "question": question,
            "pass_condition": condition,
            "function_requirement_ids": [item_id],
            "evidence_source": "model-original-pixels",
            "severity": severity,
            "task_spec_item_ids": [item_id],
            "panel_id": panel if panel != "PAGE" else None,
            "visibility_expectation": visibility,
        }
        if item.get("position_anchor"):
            record["position_anchor"] = item["position_anchor"]
        if item.get("pixel_region"):
            record["pixel_region"] = item["pixel_region"]
        checks.append(record)
    return checks


def requirement_ids(spec: dict[str, Any]) -> set[str]:
    return {str(item.get("id")) for item in review_items(spec) if item.get("id")}


def validate_binary_check_coverage(spec: dict[str, Any], checks: object) -> None:
    if not isinstance(checks, list):
        raise TaskSpecError("PromptPackage.binary_checks 必须是数组。")
    expected = derive_binary_checks(spec)
    by_item: dict[str, set[str]] = {item_id: set() for item_id in requirement_ids(spec)}
    seen_check_ids: set[str] = set()
    for check in checks:
        if not isinstance(check, dict):
            continue
        check_id = str(check.get("id") or "")
        if check_id in seen_check_ids:
            raise TaskSpecError(f"PromptPackage.binary_checks ID 重复：{check_id}")
        if check_id:
            seen_check_ids.add(check_id)
        for item_id in check.get("task_spec_item_ids", []) if isinstance(check.get("task_spec_item_ids"), list) else []:
            by_item.setdefault(str(item_id), set()).add(str(check.get("id") or ""))
    missing = sorted(item_id for item_id, mapped in by_item.items() if not mapped)
    if missing:
        raise TaskSpecError(f"PromptPackage.binary_checks 未覆盖 TaskSpec 可见性要求：{missing}")
    expected_by_id = {
        str(item_id): item
        for item in expected
        for item_id in item.get("task_spec_item_ids", [])
    }
    enforce_severity = "quality_bar" in spec
    for check in checks:
        if not isinstance(check, dict):
            continue
        item_ids = check.get("task_spec_item_ids")
        if not isinstance(item_ids, list):
            continue
        for item_id in item_ids:
            expected_item = expected_by_id.get(str(item_id))
            if expected_item is None:
                raise TaskSpecError(f"binary_check {check.get('id')} 引用了未知 TaskSpec 项：{item_id}")
            for field in ("panel_id", "visibility_expectation", "position_anchor", "pixel_region"):
                if check.get(field) != expected_item.get(field):
                    raise TaskSpecError(f"binary_check {check.get('id')} 的 {field} 与 TaskSpec 不一致。")
            if enforce_severity and check.get("severity") != expected_item.get("severity"):
                raise TaskSpecError(f"binary_check {check.get('id')} 的 severity 与 TaskSpec 不一致。")


def validate_function_card_coverage(spec: dict[str, Any], function_card: object) -> None:
    """确保批准功能卡至少引用 TaskSpec 的每一条可见性要求。

    功能卡仍可包含额外的故事、文字或资产要求，但不能漏掉或重复
    TaskSpec 的稳定 ID；具体描述由 TaskSpec 和其派生二元检查负责。
    """

    expected = requirement_ids(spec)
    if not expected:
        return
    if not isinstance(function_card, dict) or not isinstance(function_card.get("requirements"), list):
        raise TaskSpecError("声明 TaskSpec 的批准功能卡必须包含 requirements 数组。")
    seen: set[str] = set()
    for requirement in function_card["requirements"]:
        if not isinstance(requirement, dict) or not isinstance(requirement.get("id"), str):
            raise TaskSpecError("声明 TaskSpec 的批准功能卡 requirements 必须使用带 id 的对象。")
        identifier = requirement["id"]
        if identifier in seen:
            raise TaskSpecError(f"批准功能卡 requirement ID 重复：{identifier}")
        seen.add(identifier)
    missing = sorted(expected - seen)
    if missing:
        raise TaskSpecError(f"批准功能卡未覆盖 TaskSpec 可见性要求：{missing}")


CAPABILITY_ALIASES = {
    "mask": "supports_mask",
    "mask_support": "supports_mask",
    "edit_scope": "supports_edit_scope_control",
    "seed": "supports_seed",
    "repeatability": "supports_repeatability_measurement",
    "multi_reference": "supports_multi_reference",
    "idempotency": "supports_idempotency_key",
}


def controlled_route_blockers(spec: dict[str, Any], capabilities: Any) -> list[str]:
    route = spec.get("route")
    if not isinstance(route, dict):
        return ["TaskSpec 缺少 route"]
    controlled = route.get("controlled")
    if not isinstance(controlled, dict) or controlled.get("allowed") is not True:
        return ["TaskSpec 未声明可用的 controlled route"]
    required = controlled.get("required_capabilities", [])
    blockers: list[str] = []
    for capability in required if isinstance(required, list) else []:
        attr = CAPABILITY_ALIASES.get(str(capability), f"supports_{capability}")
        if not bool(getattr(capabilities, attr, False)):
            blockers.append(str(capability))
    return blockers


def validate_route_for_provider(spec: dict[str, Any], capabilities: Any, *, selected: str | None = None) -> None:
    route = spec.get("route")
    if not isinstance(route, dict):
        raise TaskSpecError("TaskSpec 缺少 route。")
    choice = selected or str(route.get("selected") or "")
    if choice not in {"exploration", "controlled"}:
        raise TaskSpecError("TaskSpec.route.selected 必须是 exploration 或 controlled。")
    profile = route.get(choice)
    if not isinstance(profile, dict) or profile.get("allowed") is not True:
        raise TaskSpecError(f"当前 TaskSpec 不允许 {choice} route。")
    if choice == "controlled":
        blockers = controlled_route_blockers(spec, capabilities)
        if blockers:
            raise TaskSpecError(
                "当前 Provider 能力不足以宣称正式受控路线；只能使用 exploration 候选路线："
                + ", ".join(blockers)
            )
