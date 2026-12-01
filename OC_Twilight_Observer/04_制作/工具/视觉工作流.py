#!/usr/bin/env python3
"""从一份 TaskSpec 准备、执行、恢复和提交独立审核；默认只准备，不调用模型。"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 生图配置 import DEFAULT_ENV_PATH

from 视觉任务规格 import (
    API_QUALITY_VALUES, TaskSpecError, derive_binary_checks, design_diagnostics, normalize_task_spec,
    get_api_quality, get_quality_cost_threshold, location_reference_is_omitted,
    validate_task_spec, validate_task_spec_evidence, review_items,
    validate_request_contract, validate_prompt_design_contract,
)
from 视觉提示词编译器 import prompt_lint, prompt_metadata, render_prompt as compile_prompt
from 世界台账 import LedgerError, expand_assets
import 视觉执行状态 as state_machine
import 视觉请求预算 as request_budget
from 视觉生产策略 import (
    DEFAULT_API_HOST,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER_ID,
    DEFAULT_REQUEST_LIMIT,
    DEFAULT_SIZE_TIER,
)

PROJECT_ROOT = TOOL_DIR.parents[1]
COMPILER_VERSION = "twilight.visual-workflow/v1"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def within(root: Path, raw: str) -> Path:
    path = (root / raw).resolve()
    if not path.is_relative_to(root.resolve()):
        raise TaskSpecError(f"路径越出项目：{raw}")
    return path


def relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def scene_scaffold_plan(spec: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """Return the deterministic persistent location folder for a new scene."""

    design = spec.get("prompt_design") if isinstance(spec, dict) else None
    binding = design.get("scene_binding") if isinstance(design, dict) else None
    if not isinstance(binding, dict) or binding.get("location_status") != "new":
        return None
    location_id = str(binding.get("location_id") or "").strip()
    name = str(binding.get("location_name") or "").strip()
    category = str(binding.get("location_category") or "未分类地点").strip()
    raw_folder = str(binding.get("location_folder") or "").strip()
    if not raw_folder:
        category_folder = {
            "character_home": "角色住所",
            "school_interior": "校园",
            "school_semi_outdoor": "校园",
            "school_exterior": "校园",
            "city_public_space": "城市",
        }.get(category, "规划中")
        raw_folder = f"03_资产/地点/{category_folder}/{location_id}_{name}"
    folder = within(root, raw_folder)
    locations_root = (root / "03_资产" / "地点").resolve()
    if not folder.is_relative_to(locations_root):
        raise TaskSpecError("新地点 location_folder 必须位于 03_资产/地点 内。")
    if not location_id or not name:
        raise TaskSpecError("新地点必须有稳定 location_id 和 location_name。")
    return {
        "location_id": location_id,
        "location_name": name,
        "location_category": category,
        "folder": folder,
        "folder_rel": relative(root, folder),
    }


def ensure_scene_scaffold(spec: dict[str, Any], root: Path) -> list[Path]:
    """Create an idempotent, persistent location skeleton without approving it."""

    plan = scene_scaffold_plan(spec, root)
    if plan is None:
        return []
    created: list[Path] = []
    folder: Path = plan["folder"]
    required_dirs = [
        "源图/AI同意", "源图/拒绝", "场景板/AI同意", "场景板/拒绝",
        "透明层/AI同意", "透明层/拒绝", "单机位/AI同意", "单机位/拒绝",
        "提示词", "审核", "清单",
    ]
    for relative_dir in required_dirs:
        target = folder / relative_dir
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            marker = target / ".gitkeep"
            marker.write_text("", encoding="utf-8")
            created.append(marker)
    templates = {
        "地点卡.md": (
            f"# {plan['location_id']}｜{plan['location_name']}\n\n"
            "## 身份\n\n"
            "* 版本：provisional-001\n"
            "* 状态：provisional（项目资产，长期保留；尚未进入 Canon）\n"
            "* 保存策略：地点骨架与后续场景板可供本项目后续任务复用。\n"
            f"* 类型：{plan['location_category']}\n"
            "* 所属世界 / 城市：寻常人间\n\n"
            "## 空间结构\n\n"
            "* 平面关系：待场景控制板与用户接受后填写。\n"
            "* 固定结构：待填写。\n"
            "* 可移动物件：待填写。\n"
            "* 180 度摄影轴：待填写。\n"
            "* 消失点与光源：待填写。\n\n"
            "## 参考与审批\n\n"
            "* 当前状态：ai_proposal / provisional\n"
            "* 用户批准记录：待填写\n"
            "* 进入 Canon：必须经过 user_accepted。\n"
        ),
        "空间圣经.md": (
            f"# {plan['location_id']}｜空间圣经\n\n"
            "> 长期地点资产骨架。provisional 表示尚未用户接受，不表示临时文件；\n"
            "> 可供本项目后续任务复用，未经 user_accepted 仍不得作为跨故事 approved 地点。\n\n"
            "## 平面关系\n\n待填写。\n\n"
            "## 屏幕坐标与固定锚点\n\n待填写。\n\n"
            "## 180 度摄影轴\n\n待填写。\n\n"
            "## 消失点与光源方向\n\n待填写。\n\n"
            "## 不可移动结构\n\n待填写。\n\n"
            "## 可移动物件\n\n待填写。\n\n"
            "## 允许的时间与天气变化\n\n待填写。\n"
        ),
        "使用记录.md": (
            f"# {plan['location_id']}｜使用记录\n\n"
            "| 故事 | 任务 | 状态 | 参考图/场景板 | 备注 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| 当前任务 | 待审核 | provisional | 待生成 | --prepare 幂等创建并登记为长期项目资产，可供后续任务复用 |\n"
        ),
    }
    for filename, content in templates.items():
        target = folder / filename
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            created.append(target)
    return created


def ensure_persistent_location_asset(spec: dict[str, Any], root: Path) -> list[Path]:
    """Create and register a provisional location as one durable operation.

    The registry lock covers both the collision check and scaffold creation,
    so two independent ``--prepare`` processes cannot create an orphan folder
    or register the same location ID under different directories.
    """

    plan = scene_scaffold_plan(spec, root)
    if plan is None:
        return []
    registry_path = root / "03_资产" / "地点" / "_注册表" / "地点注册表.json"
    lock_path = root / "04_制作" / "工具" / "自助生图" / "运行日志" / "地点注册表.lock"
    with state_machine.file_lock(lock_path):
        if registry_path.is_file():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise TaskSpecError(f"地点注册表无法读取：{registry_path}") from exc
        else:
            registry = {"schema_version": "1.0.0", "locations": []}
        if not isinstance(registry, dict):
            raise TaskSpecError(f"地点注册表顶层必须是对象：{registry_path}")
        locations = registry.get("locations")
        if not isinstance(locations, list):
            raise TaskSpecError(f"地点注册表 locations 必须是数组：{registry_path}")
        existing = next(
            (item for item in locations if isinstance(item, dict) and item.get("id") == plan["location_id"]),
            None,
        )
        if existing is not None:
            existing_folder = str(existing.get("folder") or "").strip()
            if existing_folder and existing_folder != plan["folder_rel"]:
                raise TaskSpecError(
                    f"地点 ID 已绑定其他目录，拒绝覆盖：{plan['location_id']}"
                )
            if str(existing.get("status") or "") in {"approved", "user_accepted", "Canon"}:
                raise TaskSpecError(
                    f"新地点不能覆盖已批准地点：{plan['location_id']}"
                )
            return ensure_scene_scaffold(spec, root)
        created = ensure_scene_scaffold(spec, root)
        locations.append({
            "id": plan["location_id"],
            "name": plan["location_name"],
            "category": plan["location_category"],
            "status": "provisional",
            "folder": plan["folder_rel"],
        })
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = registry_path.with_suffix(registry_path.suffix + ".tmp")
        try:
            temporary.write_text(
                json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="",
            )
            os.replace(temporary, registry_path)
        except Exception:
            if temporary.exists():
                temporary.unlink()
            for target in reversed(created):
                if target.is_file():
                    target.unlink()
            raise
    return [*created, registry_path]


def task_stream_key(task_id: object) -> str:
    """Return the stable output/package key with a source-level error type."""

    try:
        stream = request_budget.identity({"logical_task_id": task_id})
    except request_budget.BudgetError as exc:
        raise TaskSpecError(str(exc)) from exc
    return digest(stream.encode("utf-8"))[:16]


def bind_registered_location(spec: dict[str, Any], root: Path) -> None:
    """Fill a structured scene binding from the stable location registry.

    The TaskSpec remains the source of intent.  Registry data only supplies
    omitted file paths so a caller cannot accidentally describe an approved
    location without its actual card and space bible.  The plate is optional
    only when this location asset explicitly omits its image reference.
    """

    design = spec.get("prompt_design")
    binding = design.get("scene_binding") if isinstance(design, dict) else None
    if not isinstance(binding, dict) or binding.get("location_status") == "new":
        return
    location_id = binding.get("location_id")
    if not isinstance(location_id, str) or not location_id:
        return
    registry_path = root / "03_资产" / "地点" / "_注册表" / "地点注册表.json"
    if not registry_path.is_file():
        return
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TaskSpecError(f"地点注册表无法读取：{registry_path}") from exc
    locations = registry.get("locations") if isinstance(registry, dict) else None
    record = next((item for item in locations or [] if isinstance(item, dict) and item.get("id") == location_id), None)
    if record is None:
        if binding.get("location_status") == "approved":
            raise TaskSpecError(f"approved 地点不在地点注册表中：{location_id}")
        return
    declared_status = str(binding.get("location_status") or "")
    registry_status = str(record.get("status") or "")
    if declared_status == "approved" and registry_status != "approved":
        raise TaskSpecError(f"地点状态冲突：TaskSpec 声明 approved，但注册表为 {registry_status or 'unknown'}：{location_id}")
    folder = str(record.get("folder") or "").strip()
    if folder:
        binding.setdefault("location_folder", folder)
        binding.setdefault("location_name", record.get("name") or "")
        binding.setdefault("location_category", record.get("category") or "")
        binding.setdefault("location_card", f"{folder}/地点卡.md")
        binding.setdefault("space_bible", f"{folder}/空间圣经.md")
    # Provisional assets and an explicit location reference:false must not
    # inherit a historical plate automatically.  Keep any explicit plate so
    # the prompt-design contract can reject contradictory declarations.
    if (declared_status == "approved" and record.get("approved_plate")
            and not location_reference_is_omitted(design, location_id)):
        binding.setdefault("approved_plate", record["approved_plate"])


def artifact(root: Path, path: Path, data: bytes | None = None, **extra: Any) -> dict[str, Any]:
    return {"path": relative(root, path), "sha256": digest(path.read_bytes() if data is None else data), **extra}


def client_module():
    name = "twilight_workflow_client"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, TOOL_DIR / "自助生图" / "AI-PAI直连生图.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


DEFAULT_COMIC_PROFILE = "zh-comic-v2"


def apply_default_prompt_profile(spec: dict[str, Any], root: Path) -> None:
    """新的多格任务默认使用中文逐格写法。

    只作用于尚未编译过的版本：已有执行状态的历史生产包保持原来的 Prompt
    字节，不会因为默认值变化而被判定为漂移。作者显式写了 profile 时尊重作者。
    """

    panels = spec.get("panels")
    production = spec.get("production")
    if not isinstance(panels, list) or len(panels) < 2 or not isinstance(production, dict):
        return
    design = spec.get("prompt_design")
    if isinstance(design, dict) and design.get("profile"):
        return
    try:
        if package_paths(spec, root)["state"].exists():
            return
    except (KeyError, TypeError, TaskSpecError):
        return
    spec["prompt_design"] = {**(design if isinstance(design, dict) else {}), "profile": DEFAULT_COMIC_PROFILE}
    # 与 normalize_task_spec 相同：结构化任务都带上世界边界。
    normalized = normalize_task_spec(spec)
    spec.clear()
    spec.update(normalized)


def apply_default_size_tier(spec: dict[str, Any], root: Path) -> None:
    """给尚未编译的新任务补上 AI-PAI 默认尺寸档位。

    已有执行状态的历史规格不能因为默认策略变化而漂移；显式写入的档位
    始终优先，因此历史 2K/4K 任务和用户指定的覆盖值都会保持不变。
    """

    production = spec.get("production")
    if not isinstance(production, dict) or production.get("size_tier") is not None:
        return
    try:
        paths = package_paths(spec, root)
    except (KeyError, TypeError, TaskSpecError):
        return
    if paths["state"].exists():
        # 首次准备时默认值已经写进不可变的派生 TaskSpec；后续读取源规格
        # 时把这个值带回来，避免同一版本因源文件未手填而发生漂移。旧包
        # 若本来没有 size_tier，则继续保持缺省，确保历史材料可恢复。
        try:
            compiled = json.loads(paths["spec"].read_text(encoding="utf-8"))
            compiled_production = compiled.get("production")
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(compiled_production, dict) and compiled_production.get("size_tier") is not None:
            production["size_tier"] = compiled_production["size_tier"]
        return
    production["size_tier"] = DEFAULT_SIZE_TIER


def _compiled_assets(spec: dict[str, Any], root: Path) -> list[dict[str, Any]] | None:
    """已编译版本返回快照里的台账展开结果；未编译或无 assets 时返回 None。"""

    design = spec.get("prompt_design")
    if not isinstance(design, dict) or not design.get("assets"):
        return None
    try:
        compiled = package_paths(spec, root)["spec"]
    except (KeyError, TypeError, TaskSpecError):
        return None
    if not compiled.is_file():
        return None
    snapshot = json.loads(compiled.read_text(encoding="utf-8"))
    return (snapshot.get("prompt_design") or {}).get("assets") or []


def read_spec(path: Path, root: Path) -> tuple[dict[str, Any], list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise TaskSpecError("任务规格顶层必须是对象。")
    spec = normalize_task_spec(raw)
    if isinstance(raw.get("prompt_design"), dict) and raw["prompt_design"].get("assets"):
        # 台账参考图要参与上传方式的默认推断（多图 → multipart），所以先在原始
        # 规格上展开再归一化；没有 assets 的旧规格走原路径，字节不变。
        expanded = copy.deepcopy(raw)
        try:
            expand_assets(expanded, root, frozen=_compiled_assets(normalize_task_spec(raw), root))
        except LedgerError as exc:
            raise TaskSpecError(str(exc)) from exc
        spec = normalize_task_spec(expanded)
    apply_default_prompt_profile(spec, root)
    apply_default_size_tier(spec, root)
    bind_registered_location(spec, root)
    errors: list[str] = []
    groups = [spec.get("approval_evidence", [])]
    provenance = spec.get("provenance", {})
    if isinstance(provenance, dict):
        groups.extend(provenance.get(key, []) for key in ("canon", "assets", "feedback"))
    for group in groups:
        for item in group if isinstance(group, list) else []:
            if isinstance(item, dict) and isinstance(item.get("path"), str) and "sha256" not in item:
                try:
                    item["sha256"] = digest(within(root, item["path"]).read_bytes())
                except (OSError, TaskSpecError) as exc:
                    errors.append(str(exc))
    try:
        validate_task_spec(spec)
    except TaskSpecError as exc:
        errors.append(str(exc))
    if errors:
        raise TaskSpecError("\n".join(errors))
    validate_task_spec_evidence(spec, project_root=root)
    errors, warnings = design_diagnostics(spec)
    try:
        validate_prompt_design_contract(spec, root)
    except TaskSpecError as exc:
        errors.append(str(exc))
    try:
        from 视觉任务规格 import validate_kb_application
        validate_kb_application(spec, project_root=root)
    except TaskSpecError as exc:
        errors.append(str(exc))
    production = spec.get("production")
    if not isinstance(production, dict):
        errors.append("新工作流需要 TaskSpec.production，至少包含 directory、filename、composition。")
    else:
        raw_directory = production.get("directory")
        directory: Path | None = None
        if not isinstance(raw_directory, str) or not raw_directory.strip():
            errors.append("production.directory 必须是非空项目内路径。")
        else:
            try:
                directory = within(root, raw_directory)
                if relative(root, directory).split("/")[0] not in {"02_故事", "03_资产"}:
                    errors.append("production.directory 必须位于当前故事或资产目录。")
            except TaskSpecError as exc:
                errors.append(str(exc))
        filename = production.get("filename")
        if not isinstance(filename, str) or not filename or Path(filename).name != filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
            errors.append("production.filename 只能是文件名，不含目录。")
        mode = production.get("mode", "generate")
        method = production.get("method", "single-pass")
        workflow_id = spec.get("workflow_id")
        valid_operation = (
            (mode == "generate" and method == "single-pass")
            or (mode == "edit" and method in {"edit-existing", "reference-multipart"})
        )
        if not valid_operation:
            errors.append(
                "单次整图使用 generate + single-pass；带目标修改使用 edit-existing + edit；"
                "无目标参考新画布使用 new-canvas + reference-multipart + edit。"
            )
        refs = production.get("references", [])
        if not isinstance(refs, list):
            errors.append("production.references 必须是数组。")
            refs = []
        if len(refs) > (1 if mode == "generate" else 10) or (mode == "edit" and not refs):
            errors.append(
                "当前 generate 路线最多发送 1 张参考图；多张独立参考必须切换为 "
                "mode=edit + method=reference-multipart，禁止先拼成一张参考板；"
                "edit 路线需要 1–10 张参考。"
            )
        for ref in refs:
            if not isinstance(ref, dict):
                errors.append("production.references 中每一项必须是对象。")
                continue
            try:
                candidate = within(root, ref["path"])
                if not candidate.is_file():
                    errors.append(f"参考图不存在：{ref['path']}")
                if method == "single-pass" and ref.get("role") == "edit-target":
                    errors.append("单次整图任务不能使用 edit-target。")
            except (KeyError, TaskSpecError) as exc:
                errors.append(str(exc) if isinstance(exc, TaskSpecError) else "production.references 缺少 path。")
        has_edit_target = any(isinstance(ref, dict) and ref.get("role") == "edit-target" for ref in refs)
        if mode == "edit" and method == "edit-existing" and not has_edit_target:
            errors.append("edit-existing 任务必须明确指定 edit-target，不能把身份参考误当编辑目标。")
        if method == "reference-multipart":
            if workflow_id != "new-canvas":
                errors.append("reference-multipart 只能用于 workflow_id=new-canvas 的无目标参考生成。")
            if has_edit_target:
                errors.append("reference-multipart 不得声明 edit-target；需要修正目标时改用 edit-existing。")
        if production.get("allow_rejected_edit_target") is True and (
            mode != "edit" or method != "edit-existing" or not has_edit_target
        ):
            errors.append("allow_rejected_edit_target 只能用于带 edit-target 的 edit 任务。")
        rejected_reference_paths = production.get("allow_rejected_reference_paths", [])
        if rejected_reference_paths is None:
            rejected_reference_paths = []
        if not isinstance(rejected_reference_paths, list) or any(
            not isinstance(item, str) or not item.strip() for item in rejected_reference_paths
        ):
            errors.append("allow_rejected_reference_paths 必须是非空路径字符串数组。")
            rejected_reference_paths = []
        reference_paths = {
            ref.get("path") for ref in refs if isinstance(ref, dict) and isinstance(ref.get("path"), str)
        }
        target_paths = {
            ref.get("path") for ref in refs
            if isinstance(ref, dict) and ref.get("role") == "edit-target" and isinstance(ref.get("path"), str)
        }
        # 用户逐条授权的拒绝目录参考（例如只借旧整页里的门体）也可用于无目标多图生成；
        # 把整张旧图当 edit-target 会让模型沿用旧构图，这正是 S008 v014 的失败原因。
        if rejected_reference_paths and (mode != "edit" or method not in {"edit-existing", "reference-multipart"}):
            errors.append("allow_rejected_reference_paths 只能用于 edit-existing 或 reference-multipart 的 edit 任务。")
        for raw_path in rejected_reference_paths:
            try:
                candidate = within(root, raw_path)
                canonical = relative(root, candidate)
                if canonical != raw_path:
                    errors.append(f"allow_rejected_reference_paths 路径不是规范项目相对路径：{raw_path}")
                if not candidate.is_file():
                    errors.append(f"授权拒绝参考不存在：{raw_path}")
                if raw_path not in reference_paths:
                    errors.append(f"授权拒绝参考未出现在 production.references：{raw_path}")
                if raw_path in target_paths:
                    errors.append(f"授权拒绝参考不能重复声明 edit-target：{raw_path}")
            except TaskSpecError as exc:
                errors.append(str(exc))
        try:
            api_quality = get_api_quality(spec)
            quality_cost_threshold = get_quality_cost_threshold(spec)
            if api_quality is not None and api_quality not in API_QUALITY_VALUES:
                errors.append(f"production.quality 无效：{api_quality!r}")
            if quality_cost_threshold < 0:
                errors.append("production.quality_cost_threshold 必须是非负数字。")
        except TaskSpecError as exc:
            errors.append(str(exc))
        try:
            request_budget.limit({"logical_request_budget": {"max_model_requests": production.get("max_model_requests", DEFAULT_REQUEST_LIMIT)},
                                  "budget_extension": production.get("budget_extension")})
        except request_budget.BudgetError as exc:
            errors.append(str(exc))
        extension = production.get("budget_extension")
        if extension is not None:
            if not isinstance(extension, dict):
                errors.append("production.budget_extension 必须是对象。")
            else:
                base_maximum = production.get("max_model_requests", 3)
                previous_maximum = extension.get("previous_maximum")
                previous_count = extension.get("previous_request_count")
                additional = extension.get("additional_requests")
                new_maximum = extension.get("new_maximum")
                evidence_path = extension.get("authorization_evidence")
                if (
                    isinstance(previous_count, bool) or not isinstance(previous_count, int)
                    or isinstance(additional, bool) or not isinstance(additional, int)
                    or isinstance(new_maximum, bool) or not isinstance(new_maximum, int)
                    or new_maximum != previous_count + additional
                    or new_maximum <= previous_count
                ):
                    errors.append("budget_extension 的请求计数必须满足 new_maximum=previous_request_count+additional_requests，且必须为增长。")
                if not isinstance(evidence_path, str) or not evidence_path.strip():
                    errors.append("budget_extension.authorization_evidence 必须是非空证据路径。")
                else:
                    evidence_paths = {
                        item.get("path")
                        for item in spec.get("approval_evidence", [])
                        if isinstance(item, dict)
                    }
                    if evidence_path not in evidence_paths:
                        errors.append("budget_extension.authorization_evidence 必须同时出现在 approval_evidence 中。")
    if errors:
        raise TaskSpecError("\n".join(errors))
    validate_request_contract(spec, root)
    warnings.extend(prompt_lint(spec, render_prompt(spec)))
    return spec, warnings


def render_prompt(spec: dict[str, Any]) -> str:
    """统一委托给可回放的 Prompt 编译器。"""
    return compile_prompt(spec)


def package_paths(spec: dict[str, Any], root: Path) -> dict[str, Path]:
    directory = within(root, spec["production"]["directory"])
    version = spec["version"]
    task_key = task_stream_key(spec["task_id"])
    bundle = directory / "审核" / f"生产包_{task_key}" / version
    return {
        "spec": bundle / f"任务规格_{version}.json",
        "prompt": bundle / f"生产提示词_{version}.txt",
        "card": bundle / f"批准功能卡_{version}.json",
        "package": bundle / f"PromptPackage_{version}.json",
        "task": bundle / f"AI-PAI任务_{version}.json",
        "preflight": bundle / f"生成预检_{version}.md",
        "state": bundle / f"执行状态_{version}.json",
    }


def derive_documents(spec: dict[str, Any], root: Path) -> tuple[dict[str, Path], dict[str, bytes]]:
    paths = package_paths(spec, root)
    spec_bytes = encoded(spec)
    spec_record = artifact(root, paths["spec"], spec_bytes)
    prompt = render_prompt(spec)
    prompt_bytes = prompt.encode("utf-8")
    production = spec["production"]
    mode = production.get("mode", "generate")
    api_quality = get_api_quality(spec)
    quality_cost_threshold = get_quality_cost_threshold(spec)
    prompt_info = prompt_metadata(spec)
    structured_prompt = bool(prompt_info.get("profile"))
    contract_refs = spec.get("request_contract", {}).get("required_references", [])
    refs: list[dict[str, Any]] = []
    for index, ref in enumerate(production.get("references", []), 1):
        contract_ref = contract_refs[index - 1] if index - 1 < len(contract_refs) and isinstance(contract_refs[index - 1], dict) else {}
        prohibited = ref.get("prohibited_inheritance") or contract_ref.get("prohibited_inheritance") or []
        entry = artifact(
            root,
            within(root, ref["path"]),
            image_id=f"Image {index}",
            role=ref["role"],
            approved=True,
            prohibited_inheritance=list(dict.fromkeys(str(item) for item in prohibited if str(item).strip())),
        )
        responsibilities = ref.get("responsibilities") or contract_ref.get("responsibilities")
        if responsibilities:
            entry["responsibilities"] = list(dict.fromkeys(str(item) for item in responsibilities if str(item).strip()))
        refs.append(entry)
    budget_extension = production.get("budget_extension")
    checks = [{
        "id": "CHK-OVERALL-GOAL", "question": f"完整原图是否整体符合用户目标：{spec['user_intent']['goal']}？",
        "pass_condition": "先看整体比例、观感和主要内容，符合目标及以下成功条件：" + "；".join(spec["user_intent"]["success_test"]),
        "function_requirement_ids": ["REQ-OVERALL-GOAL"], "evidence_source": "model-original-pixels", "severity": "hard",
    }, *derive_binary_checks(spec)]
    requirements = [{"id": "REQ-OVERALL-GOAL", "description": spec["user_intent"]["goal"], "severity": "hard"}]
    by_item = {item_id: check for check in checks for item_id in check.get("task_spec_item_ids", [])}
    requirements += [{"id": item["id"], "description": item["description"], "severity": by_item[item["id"]]["severity"]} for item in review_items(spec)]
    card = {"schema": "twilight.approved-function-card/v1", "task_id": spec["task_id"], "quality_bar": spec["quality_bar"],
            "task_spec": spec_record, "goal": spec["user_intent"]["goal"], "requirements": requirements, "binary_checks": checks,
            "approval_evidence": spec["approval_evidence"], "fixed_assets": [{"path": ref["path"], "sha256": ref["sha256"], "role": ref["role"]} for ref in refs]}
    card_bytes = encoded(card)
    anchors = [spec["task_id"]]
    if structured_prompt:
        anchors.extend([
            f"workflow:{spec['workflow_id']}",
            f"asset-scope:{production['directory']}",
            f"prompt-profile:{prompt_info['profile']}",
        ])
        anchors = list(dict.fromkeys(anchors))
    scope_hash = digest(json.dumps(sorted(anchors), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    carrier = "edit" if mode == "edit" else "reference" if refs else "prompt"
    package = {
        "schema": "twilight.visual-prompt-package/v1", "task_id": spec["task_id"], "prompt_version": spec["version"],
        "workflow_id": spec["workflow_id"], "quality_bar": spec["quality_bar"], "scope_anchors": anchors,
        "scope_fingerprint": scope_hash, "task_spec": spec_record,
        "approved_function_card": artifact(root, paths["card"], card_bytes), "reference_roles": refs,
        "design_spec": {
            "goal": spec["user_intent"]["goal"],
            "compiler": COMPILER_VERSION,
            **({"prompt_profile": prompt_info["profile"],
                "reference_role_count": len(refs),
                "preserve_count": len(spec.get("request_contract", {}).get("preserve", [])),
                "change_count": len(spec.get("request_contract", {}).get("changes", [])),
                **({"panel_count": None, "panel_count_policy": "model-chosen", "layout_mode": "page-brief"}
                   if "page_brief" in spec.get("prompt_design", {}) else {"panel_count": len(spec["panels"])}),
                "exact_text_count": len(spec.get("prompt_design", {}).get("text", [])),
                "reference_coverage_gap_count": len(prompt_info.get("reference_coverage_gaps", [])),
                **({"world_id": (spec.get("prompt_design", {}).get("world_context") or spec.get("prompt_design", {}).get("world_state") or {}).get("world_id")}
                   if isinstance(spec.get("prompt_design", {}).get("world_context") or spec.get("prompt_design", {}).get("world_state"), dict) else {}),
                **({"location_id": spec.get("prompt_design", {}).get("scene_binding", {}).get("location_id"),
                    "location_status": spec.get("prompt_design", {}).get("scene_binding", {}).get("location_status")}
                   if isinstance(spec.get("prompt_design", {}).get("scene_binding"), dict) else {}),
               } if structured_prompt else {}),
            **({"size_tier": production["size_tier"]} if production.get("size_tier") is not None else {}),
            **({"api_quality": api_quality} if api_quality is not None else {}),
            **({"quality_cost_threshold": quality_cost_threshold} if "quality_cost_threshold" in production else {}),
        },
        "image_prompt": prompt, "image_prompt_sha256": digest(prompt_bytes),
        "high_risk_boundaries": prompt_info["high_risk_boundaries"],
        # 只有结构化任务才有覆盖缺口；旧任务若也输出空数组，已编译的历史
        # PromptPackage 会被 --status 误判为漂移而无法恢复。
        **({"reference_coverage_gaps": prompt_info.get("reference_coverage_gaps", [])} if structured_prompt else {}),
        "execution_carrier": carrier,
        "carrier_artifacts": [artifact(root, paths["prompt"], prompt_bytes, role="prompt"),
                              *[{"path": ref["path"], "sha256": ref["sha256"], "role": "edit-target" if ref["role"] == "edit-target" else "approved-reference"} for ref in refs]],
        "binary_checks": checks, "uncertainties": prompt_info["uncertainties"],
    }
    if "kb_application" in spec:
        package["kb_application"] = copy.deepcopy(spec["kb_application"])
    package_bytes = encoded(package)
    # Keep the human filename while adding the stable task stream key.  The
    # previous filename+version-only convention let two different TaskSpecs
    # overwrite each other's temporary and archived outputs in one directory.
    task_key = task_stream_key(spec["task_id"])
    basename = Path(production["filename"]).stem + "_" + task_key + "_" + spec["version"]
    directory = within(root, production["directory"])
    budget_id = production.get("budget_id") or re.sub(r"(?i)[._-]v\d{3,}$", "", spec["task_id"])
    maximum = production.get("max_model_requests", DEFAULT_REQUEST_LIMIT)
    task = {
        "schema": "twilight.aipai-image-task/v1", "compiled_by": COMPILER_VERSION, "memory_policy": "advisory",
        **({"request_contract": spec["request_contract"]} if "request_contract" in spec else {}),
        "logical_task_id": spec["task_id"], "budget_id": budget_id, "prompt_version": spec["version"],
        "workflow_id": spec["workflow_id"], "quality_bar": spec["quality_bar"], "mode": mode,
        "task_spec_file": spec_record["path"], "task_spec_sha256": spec_record["sha256"],
        "prompt_file": relative(root, paths["prompt"]), "prompt_sha256": digest(prompt_bytes),
        "approved_function_card_file": relative(root, paths["card"]), "approved_function_card_sha256": digest(card_bytes),
        "prompt_package_file": relative(root, paths["package"]), "prompt_package_sha256": digest(package_bytes),
        "preflight_file": relative(root, paths["preflight"]), "execution_state_file": relative(root, paths["state"]),
        "output": relative(root, root / "临时文件" / relative(root, directory) / (basename + ".png")),
        "archive_output": relative(root, directory / "图片" / "AI同意" / (basename + ".png")),
        "recovery_manifest": relative(root, paths["task"].parent / "运行日志" / (basename + "_下载恢复.json")),
        "reference_images": [ref["path"] for ref in refs], "reference_sha256": [ref["sha256"] for ref in refs],
        "current_scope_anchors": anchors, "retrieval_id": "", "retrieval_max_age_hours": 48,
        "require_user_acceptance": False, "visual_status_protocol": "twilight.visual-asset-status/v1",
        "provider_id": DEFAULT_PROVIDER_ID, "api_host": DEFAULT_API_HOST, "base_url_env": "AI_PAI_BASE_URL",
        "api_key_env": "AI_PAI_API_KEY", "api_key_sha256": "0" * 64, "download_host": "free-api.yccc.me",
        "model": DEFAULT_MODEL, "size": production.get("size", "1024x1024"), "download_attempts": 4,
        **({"size_tier": production["size_tier"]} if production.get("size_tier") is not None else {}),
        **({"quality": api_quality} if api_quality is not None else {}),
        **({"quality_cost_threshold": quality_cost_threshold} if "quality_cost_threshold" in production else {}),
        **({"allow_rejected_edit_target": True} if production.get("allow_rejected_edit_target") is True else {}),
        "max_generation_attempts": maximum, "logical_request_budget": {"max_model_requests": maximum, "max_references_per_request": 1 if mode == "generate" else 10},
        **({"budget_extension": budget_extension} if budget_extension is not None else {}),
        **({"allow_rejected_reference_paths": list(production.get("allow_rejected_reference_paths", []))}
           if production.get("allow_rejected_reference_paths") else {}),
        **{key: f"workflow-{spec['version']}-{value}" for key, value in {
            "ready_stage": "ready", "active_stage": "request-active", "request_failed_stage": "request-failed",
            "url_received_stage": "url-received", "download_failed_stage": "download-incomplete", "downloaded_stage": "downloaded"}.items()},
    }
    if "kb_application" in spec:
        task["kb_application"] = copy.deepcopy(spec["kb_application"])
    return paths, {"spec": spec_bytes, "prompt": prompt_bytes, "card": card_bytes, "package": package_bytes, "task": encoded(task)}


def validate_compiled_task(task: dict[str, Any], root: Path) -> None:
    """Advisory KB requires a reproducible TaskSpec, never a fabricated receipt."""
    spec = task.get("task_spec")
    if task.get("compiled_by") != COMPILER_VERSION or not isinstance(spec, dict) or not spec.get("production"):
        raise TaskSpecError("advisory 模式只允许从 TaskSpec 自动编译的新任务。")
    from 视觉任务规格 import validate_kb_application
    validate_kb_application(spec, project_root=root)
    paths, documents = derive_documents(spec, root)
    for key in ("spec", "prompt", "card", "package"):
        if paths[key].read_bytes() != documents[key]:
            raise TaskSpecError(f"派生文件与 TaskSpec 不一致：{paths[key].name}；请修改源规格后重新准备。")
    expected = json.loads(documents["task"])
    # The transport/archiver owns the actual response extension and output path.
    mutable = {"output", "archive_output", "api_key_sha256"}
    for key, value in expected.items():
        if key not in mutable and task.get(key) != value:
            raise TaskSpecError(f"执行任务字段 {key} 与 TaskSpec 派生值不一致。")
    archive = Path(task["archive_output"])
    planned = Path(expected["archive_output"])
    archive_parents = {planned.parent.parent / name for name in ("AI同意", "用户同意", "拒绝")}
    production_filename = spec.get("production", {}).get("filename") if isinstance(spec.get("production"), dict) else None
    legacy_stem = (
        f"{Path(production_filename).stem}_{spec.get('version')}"
        if isinstance(production_filename, str) and isinstance(spec.get("version"), str)
        else None
    )
    allowed_stems = {planned.stem, legacy_stem} - {None}
    if archive.parent not in archive_parents or archive.stem not in allowed_stems or archive.suffix.lower() not in {".png", ".jpg", ".webp"}:
        raise TaskSpecError("归档位置与 TaskSpec 不一致。")
    output = Path(task["output"])
    original = Path(expected["output"])
    allowed_parents = {original.parent, *archive_parents}
    # 用户接受后允许按场景语义改成短文件名；归档目录、状态和扩展名
    # 仍由任务与视觉状态协议约束，模型执行阶段依旧只能使用规划文件名。
    custom_delivery_name = (
        str(task.get("visual_status") or "").strip() in {"user_accepted", "rejected"}
        and output.parent.name in {"用户同意", "拒绝"}
    )
    if (
        output.parent not in allowed_parents
        or output.suffix.lower() not in {".png", ".jpg", ".webp"}
        or (not custom_delivery_name and output.stem not in allowed_stems)
    ):
        raise TaskSpecError("原图路径不属于该任务的临时输出或审核归档。")


def prepare(path: Path, root: Path = PROJECT_ROOT, *, client=None) -> dict[str, Any]:
    spec, warnings = read_spec(path, root)
    paths, documents = derive_documents(spec, root)
    client = client or client_module()
    if not paths["state"].is_file() and "request_contract" not in spec:
        raise TaskSpecError("新任务必须填写 request_contract：用户证据、必需参考、保留内容与修改范围；旧生产包保持兼容。")
    if not paths["state"].is_file():
        from 视觉经验 import alignment_issue, promoted_rule_violations
        violations = promoted_rule_violations(root, spec)
        issue = alignment_issue(root, spec)
        if issue:
            violations.append(issue)
        from 世界台账 import missing_asset_references
        violations.extend(missing_asset_references(spec, root))
        if violations:
            raise TaskSpecError(" ".join(violations))
    client.validate_json_schema(json.loads(documents["package"]), client.PROMPT_PACKAGE_SCHEMA_PATH, "PromptPackage")
    with state_machine.file_lock(paths["task"].parent / "编译.lock"):
        # Only persist the location after the immutable TaskSpec, request
        # contract and compiled PromptPackage have passed validation.  The
        # scaffold and its registry record are both project assets; the
        # provisional status controls approval, not retention.
        scaffold_created = ensure_persistent_location_asset(spec, root)
        created = []
        existing = paths["state"].is_file()
        if existing:
            for key in ("spec", "prompt", "card", "package"):
                if not paths[key].is_file() or paths[key].read_bytes() != documents[key]:
                    raise TaskSpecError("该版本已编译，源规格或派生文件变化；保留旧结果并递增 version 后再准备。")
        else:
            for key, data in documents.items():
                target = paths[key]
                if target.exists() and target.read_bytes() != data:
                    raise TaskSpecError(f"存在不同内容的生产材料，拒绝覆盖：{target}")
            for key, data in documents.items():
                target = paths[key]
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    temporary = target.with_suffix(target.suffix + ".tmp")
                    temporary.write_bytes(data)
                    os.replace(temporary, target)
                    created.append(target)
            if not paths["preflight"].exists():
                paths["preflight"].write_text(
                    "# 自动生成预检\n\n本文件由状态机投影，不手工维护。\n"
                    "KB_MODE: advisory\n" + f"USER_GOAL: {spec['user_intent']['goal']}\n", encoding="utf-8")
                created.append(paths["preflight"])
        try:
            task = client.load_task(paths["task"], allow_archived_output=existing, require_archive_target=True)
            # A compiled TaskSpec may carry an explicit, auditable extension
            # of the shared delivery ceiling.  Apply that mutation before
            # registering the task identity; otherwise register_identity's
            # read-only check would reject a valid 11→15 chained extension
            # because the durable ledger still has the old ceiling.
            if task.get("budget_extension") is not None:
                request_budget.ensure_extension(client.RUNTIME_LOG_DIR, task)
            else:
                request_budget.register_identity(client.RUNTIME_LOG_DIR, task)
            if not existing:
                state_machine.initialize_task_state(root, task, reason="TaskSpec 自动编译完成；等待执行指令")
        except Exception:
            # Roll back only this failed compilation, never prior materials.
            if not paths["state"].exists():
                for target in created:
                    target.unlink()
            raise
    # A new prompt version may intentionally share the same structural route
    # (and therefore the same generation-attempt state) with an earlier
    # version.  Project the durable shared attempt count into this version's
    # preflight before any execute gate; otherwise a retry version would claim
    # ``0`` attempts while the ledger already contains the earlier request.
    try:
        attempt_state = client.load_attempt_state(task)
        try:
            canonical = state_machine.verify_task_state(root, task, allow_unhashed_output=True)
        except state_machine.ExecutionStateConflict:
            # A task may have been compiled before an explicitly authorized
            # budget extension was applied.  Repair only that one binding
            # field; any other drift remains a hard preparation failure.
            if task.get("budget_extension") is None:
                raise
            state_machine.repair_budget_binding(
                root,
                task,
                reason="追加额度已获用户授权；同步执行状态预算上限",
            )
            canonical = state_machine.verify_task_state(root, task, allow_unhashed_output=True)
        if canonical["attempts_completed"] != attempt_state["attempts_completed"]:
            state_machine.record_task_stage(
                root,
                task,
                stage=task["ready_stage"],
                attempts_completed=attempt_state["attempts_completed"],
                action="sync-shared-generation-attempts",
                reason="新版本沿用同一结构执行路线；同步已有生成尝试计数",
                model_call_in_flight=False,
            )
    except (client.ConfigError, state_machine.ExecutionStateError, state_machine.ExecutionStateConflict) as exc:
        raise TaskSpecError(str(exc)) from exc
    # Preparation is a read-only dispatcher used by status, resume and review
    # commands.  Permit the narrow unhashed-output crash window here; the
    # external client still uses the strict verifier before any model call,
    # while the explicit resume path validates and records the file identity.
    from 视觉经验 import relevant_lessons
    return {
        "task": task,
        "warnings": warnings,
        "lessons": relevant_lessons(root, spec),
        "scene_scaffold_created": [relative(root, item) for item in scaffold_created],
        "state": state_machine.verify_task_state(root, task, allow_unhashed_output=True),
    }


def next_version(spec_path: Path, root: Path = PROJECT_ROOT) -> Path:
    """从上一版源规格复制出下一版草稿：版本号 +1，自动带上用户对上一版的裁决原话。

    重来时 Agent 只改画面内容（panels / prompt_design），不再手抄规格、补证据；
    task_id、budget_id 与额度账本保持不变，仍在同一授权额度内。
    """
    raw = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    match = re.fullmatch(r"v(\d+)", str(raw.get("version") or ""))
    if not match:
        raise TaskSpecError("源规格 version 必须形如 v015。")
    old, new = raw["version"], f"v{int(match.group(1)) + 1:0{len(match.group(1))}d}"
    spec, _ = read_spec(spec_path, root)
    evidence = raw.setdefault("approval_evidence", [])
    known = {item.get("path") for item in evidence if isinstance(item, dict)}
    for receipt_path in sorted(package_paths(spec, root)["task"].parent.glob("用户裁决_*.json")):
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        feedback = receipt.get("feedback") or {}
        path = (feedback.get("evidence") or {}).get("path")
        if receipt.get("status") != "applied" or not path or path in known:
            continue
        known.add(path)
        evidence.append({"path": path, "kind": "user-feedback",
                         "claim": f"用户对 {old} 的裁决（{receipt['effective_verdict']}）：{feedback['evidence']['quote']}"})
    raw["version"] = new
    target = spec_path.with_name(spec_path.name.replace(old, new) if old in spec_path.name else f"{spec_path.stem}_{new}.json")
    if target.exists():
        raise TaskSpecError(f"下一版规格已存在：{target}")
    target.write_bytes(encoded(raw))
    return target


ROLE_LABELS = {"identity-reference": "人物身份", "object-reference": "物件外观", "scene-reference": "场景布局",
               "action-reference": "动作姿势", "geometry-guide": "几何位置", "edit-target": "要修改的底图"}


def reference_brief(spec: dict[str, Any], package: dict[str, Any], root: Path) -> list[str]:
    """给用户看的参考图清单：按上传顺序写第几张、管什么、不照搬什么、文件在哪。

    用户常常不知道这次到底传了哪些参考图；没有参考图时也要明说是纯文字生成，
    否则像 S009 第 3 格那样靠文字画错衣服，用户事后才发现。
    """

    contract = {item.get("path"): item for item in (spec.get("request_contract") or {}).get("required_references", [])
                if isinstance(item, dict)}
    roles = [ref for ref in package.get("reference_roles") or [] if isinstance(ref, dict) and ref.get("path")]
    if not roles:
        return ["本次没有上传任何参考图，画面完全靠文字生成。"]
    lines = []
    for index, ref in enumerate(roles, 1):
        info = contract.get(ref["path"], {})
        text = f"图{index}｜{ROLE_LABELS.get(ref.get('role'), ref.get('role'))}"
        if info.get("purpose"):
            text += f"｜{info['purpose']}"
        avoid = info.get("prohibited_inheritance") or ref.get("prohibited_inheritance") or []
        if avoid:
            text += f"｜不照搬：{'、'.join(avoid)}"
        lines.append(f"{text}｜{(root / ref['path']).resolve()}")
    return lines


def print_disclosure(result: dict[str, Any]) -> None:
    """命令行末尾的固定说明块，说明与图片路径分行，便于用户直接点击路径。"""

    if not result.get("references"):
        return
    print("本次上传的参考图（原样告诉用户）：")
    for line in result["references"]:
        marker = "｜/"
        split_at = line.rfind(marker)
        if split_at >= 0:
            print(f"  {line[:split_at]}")
            print(f"  {line[split_at + 1:]}")
        else:
            print(f"  {line}")
    print(f"提示词文件：{result['prompt_file']}（{result['prompt_chars']} 字）")


def status(spec_path: Path, root: Path = PROJECT_ROOT) -> dict[str, Any]:
    """Return a resumable view while detecting source/package drift first."""
    spec, _warnings = read_spec(spec_path, root)
    paths = package_paths(spec, root)
    if not paths["state"].exists():
        return {"state": "UNPREPARED", "next_action": "prepare", "model_call_allowed": False}
    # A status query must not silently claim that a changed source TaskSpec is
    # still runnable.  Re-derive the immutable documents in memory and compare
    # bytes without writing anything.
    _derived_paths, documents = derive_documents(spec, root)
    for key in ("spec", "prompt", "card", "package"):
        if not paths[key].is_file() or paths[key].read_bytes() != documents[key]:
            raise TaskSpecError(f"源 TaskSpec 与已编译生产材料不一致：{paths[key].name}；请递增 version 后重新准备。")
    client = client_module()
    task = client.load_task(
        paths["task"],
        enforce_retrieval_freshness=False,
        allow_archived_output=True,
        require_archive_target=True,
    )
    # Status is also the recovery dispatcher.  Permit the narrow crash window
    # where output bytes exist but the state projection has not recorded their
    # hash yet; ``--resume-download`` will validate those bytes and close the
    # projection.  All other hash conflicts remain fatal.
    state = state_machine.verify_task_state(root, task, allow_unhashed_output=True)
    next_action = {"DESIGN": "run-when-requested", "READY": "run-when-requested", "GENERATED": "show-user-or-pixel-review",
                   "REVIEWED": "close", "CLOSED": "ask-user-verdict", "RECONCILIATION_REQUIRED": "resolve-existing-evidence"}[state["state"]]
    if state.get("model_call_in_flight"):
        next_action = "resolve-existing-evidence"
    elif state["state"] == "GENERATED":
        projected_output = root / state["projections"]["output_path"]
        output_hash_pending = (
            "output_sha256" not in state["projections"]
            or state["projections"].get("output_sha256") is None
        )
        if not projected_output.is_file() or output_hash_pending:
            next_action = "resume-download"
    elif state["state"] == "CLOSED" and state["user_verdict"] != "not_provided":
        next_action = "complete" if state["user_verdict"] == "accepted" else "user-directed-revision"
    budget = request_budget.read(root / "04_制作/工具/自助生图/运行日志", task)
    used = len(budget["requests"])
    if state["state"] in {"DESIGN", "READY"}:
        if any(item.get("status") in request_budget.UNRESOLVED for item in budget["requests"]):
            next_action = "resolve-existing-evidence"
        elif used >= budget["maximum"]:
            next_action = "budget-exhausted"
    return {"state": state["state"], "next_action": next_action, "model_call_allowed": state["model_call_allowed"] and next_action == "run-when-requested",
            "budget": {"id": budget["budget_id"], "used": used, "maximum": budget["maximum"], "remaining": max(0, budget["maximum"] - used)},
            "model_call_in_flight": state.get("model_call_in_flight", False), "output": state["projections"]["output_path"],
            "review_verdict": state["model_review_verdict"], "user_verdict": state["user_verdict"], "state_file": relative(root, paths["state"]),
            "references": reference_brief(spec, task["prompt_package"], root),
            "prompt_file": str(paths["prompt"].resolve()), "prompt_chars": len(paths["prompt"].read_text(encoding="utf-8"))}


def run_prepared(prepared: dict[str, Any], dotenv: dict[str, str], root: Path, client) -> None:
    task = prepared["task"]
    try:
        # Refresh the snapshot before touching the task JSON.  This prevents a
        # stale prepare result (or a concurrent edit) from being overwritten
        # by the credential fingerprint update below.
        current = state_machine.verify_task_state(root, task, allow_unhashed_output=True)
    except (state_machine.ExecutionStateError, state_machine.ExecutionStateConflict) as exc:
        raise TaskSpecError(str(exc)) from exc
    if current.get("model_call_in_flight") or current["state"] == "RECONCILIATION_REQUIRED":
        raise TaskSpecError("已有请求尚未核对；先恢复下载或核对远端结果。")
    if current["state"] not in {"DESIGN", "READY"}:
        return
    key = dotenv.get(task["api_key_env"], "").strip()
    if not key:
        raise TaskSpecError("指定的本地凭据文件缺少 API Key。")
    # Check the delivery ledger before mutating the canonical lifecycle state.
    # If a previous request is unresolved, the operator must reconcile it; a
    # failed reserve must not leave the task stuck in READY/IN_FLIGHT.
    try:
        budget = request_budget.read(client.RUNTIME_LOG_DIR, task)
    except request_budget.BudgetError as exc:
        raise TaskSpecError(str(exc)) from exc
    if any(
        not isinstance(item.get("status"), str)
        or not item.get("status", "").strip()
        or item.get("status") in request_budget.UNRESOLVED
        for item in budget["requests"]
    ):
        raise TaskSpecError("已有请求尚未核对；先恢复下载或核对远端结果。")
    if len(budget["requests"]) >= budget["maximum"]:
        raise TaskSpecError(
            f"交付总预算已耗尽：{len(budget['requests'])}/{budget['maximum']}；不能再次外发。"
        )
    # Validate the prospective credentials before changing the task JSON.  The
    # compiled task initially carries a placeholder fingerprint, so validate a
    # copy with the candidate hash; a bad endpoint/model/key must not leave the
    # canonical task file or state projection half-updated.
    candidate = dict(task)
    candidate["api_key_sha256"] = digest(key.encode("utf-8"))
    try:
        client.validate_local_api_config(candidate, dotenv)
    except (client.ConfigError, OSError) as exc:
        raise TaskSpecError(str(exc)) from exc
    # Only after the budget gate passes do we update the task's credential
    # fingerprint.  A blocked retry must not leave the canonical task hash
    # detached from the execution-state projection.
    raw = client.load_json(task["task_path"])
    raw["api_key_sha256"] = candidate["api_key_sha256"]
    client.atomic_write_json(task["task_path"], raw)
    try:
        state_machine.refresh_task_projection(
            root,
            task,
            reason="本地凭据指纹已更新；保持 TaskSpec 生命周期不变",
        )
    except (state_machine.ExecutionStateError, state_machine.ExecutionStateConflict) as exc:
        raise TaskSpecError(str(exc)) from exc
    task = client.load_task(task["task_path"], require_archive_target=True)
    evidence = "; ".join(item["path"] + ": " + item["claim"] for item in task["task_spec"]["approval_evidence"])
    state_machine.transition_task_state(root, task, "READY", reason="执行当前已批准规格", authorization_status="confirmed", authorization_evidence=evidence)
    client.execute(task, dotenv)


def review_prepared(prepared: dict[str, Any], review_path: Path, root: Path, client) -> None:
    task = prepared["task"]
    try:
        # ``prepare`` may have returned a snapshot minutes ago.  Recheck the
        # canonical state and all projection hashes before accepting a review
        # or resuming dependency proof, so changed evidence cannot be attached
        # to a previously reviewed image.
        current = state_machine.verify_task_state(root, task)
    except (state_machine.ExecutionStateError, state_machine.ExecutionStateConflict) as exc:
        raise TaskSpecError(str(exc)) from exc
    if current["state"] == "CLOSED":
        return
    if current["state"] == "GENERATED":
        client.apply_fresh_context_review(task, review_path)
        task = client.load_task(task["task_path"], enforce_retrieval_freshness=False, allow_archived_output=True, require_archive_target=True)
    elif current["state"] != "REVIEWED":
        raise TaskSpecError("必须先取得模型原图，才能提交独立审核。")
    elif current["model_review_verdict"] == "passed":
        # A process may stop between the REVIEWED transition and the dependency
        # proof. Resume that proof from the bound review, never a new review.
        bound_review = current["projections"].get("review_file")
        if not bound_review:
            raise TaskSpecError("已审核状态缺少绑定的原始审核文件。")
        client.prove_and_apply_generation_dependencies(root, task["task_path"], within(root, bound_review))
    state_machine.transition_task_state(root, task, "CLOSED", reason="独立审核及依赖登记完成；用户裁决单独记录")


def resume_prepared(prepared: dict[str, Any], root: Path, client) -> None:
    task = prepared["task"]
    with request_budget.execution_lock(client.RUNTIME_LOG_DIR, task):
        lock = client.acquire_run_lock(task["run_lock"])
        try:
            refreshed = client.load_task(task["task_path"], enforce_retrieval_freshness=False, require_archive_target=True)
            if refreshed["generation_identity"] != task["generation_identity"]:
                raise TaskSpecError("恢复下载前任务身份已改变。")
            if request_budget.identity(refreshed) != request_budget.identity(task):
                raise TaskSpecError("恢复下载前交付预算身份已改变。")
            client.resume_download(refreshed)
        finally:
            client.release_run_lock(lock)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--prepare", action="store_true")
    modes.add_argument("--status", action="store_true")
    modes.add_argument("--run", action="store_true")
    modes.add_argument("--resume-download", action="store_true")
    modes.add_argument("--review-file", type=Path)
    modes.add_argument("--user-feedback", type=Path)
    modes.add_argument("--next-version", action="store_true", help="从本规格复制出下一版草稿，带上用户裁决原话")
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV_PATH)
    args = parser.parse_args()
    try:
        if args.status:
            result = status(args.spec)
            print(json.dumps(result, ensure_ascii=False))
            print_disclosure(result)
            return 0
        if args.next_version:
            print(next_version(args.spec).resolve())
            return 0
        client = client_module()
        client.validate_runtime()
        if args.user_feedback:
            from 视觉用户反馈 import apply_feedback
            apply_feedback(args.spec, args.user_feedback, PROJECT_ROOT, client)
            result = status(args.spec)
            print(json.dumps(result, ensure_ascii=False))
            print_disclosure(result)
            output = PROJECT_ROOT / result.get("output", "")
            if output.is_file():
                print(output.resolve())
            return 0
        prepared = prepare(args.spec, client=client)
        if args.run:
            run_prepared(prepared, client.load_dotenv(args.env), PROJECT_ROOT, client)
        elif args.resume_download:
            resume_prepared(prepared, PROJECT_ROOT, client)
        elif args.review_file:
            review_prepared(prepared, args.review_file, PROJECT_ROOT, client)
        result = status(args.spec)
        result["warnings"] = prepared["warnings"]
        result["lessons"] = prepared["lessons"]
        print(json.dumps(result, ensure_ascii=False))
        print_disclosure(result)
        output = PROJECT_ROOT / result.get("output", "")
        if output.is_file():
            print(output.resolve())
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
