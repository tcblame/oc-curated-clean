#!/usr/bin/env python3
"""从 S004 v034 manifest 编译原尺寸多参考图连贯成图探针协议。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from 生图配置 import api_key_fingerprint
from 视觉生产策略 import DEFAULT_API_HOST

from 生成多参考图编辑探针协议 import (
    PROJECT_ROOT,
    PROMPT_ROOT,
    REVIEW_ROOT,
    artifact,
    fingerprint,
    relative,
    scope_fingerprint,
    sha256,
    write_json,
    write_text,
)


MANIFEST = (
    PROJECT_ROOT
    / "02_故事"
    / "S004_伞下谈判"
    / "参考图"
    / "输入参考板"
    / "S004_伞下谈判最终页单一无文字总参考板_v034.manifest.json"
)
RECEIPT = REVIEW_ROOT / "KB检索回执_原尺寸多参考图_v006.json"
AUTHORIZATION = REVIEW_ROOT / "授权与目标_原尺寸连贯成图_20260817.md"
RETRIEVAL_ID = "879f0af575c342bab6cb38a97601ebf3"
PROVIDER_PROFILE = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产" / "ProviderCapabilities.ai-pai-build-42.json"

SOURCE_META: dict[str, tuple[str, str, list[str]]] = {
    "BAG_BASE": ("v096基础掀盖书包", "object-reference", ["identity", "appearance", "geometry"]),
    "CHIBI_GOLDEN": ("Q版未央标准三视图", "identity-reference", ["identity", "appearance"]),
    "WEIYANG": ("正常比例未央标准三视图", "identity-reference", ["identity", "appearance"]),
    "UMBRELLA": ("透明长伞", "object-reference", ["identity", "appearance", "geometry"]),
    "GATE": ("开启状态校门", "scene-reference", ["appearance", "spatial"]),
    "CHARM": ("归潮双鱼佩", "object-reference", ["identity", "appearance", "connection"]),
    "FISH_SINGLE": ("单条小鱼干", "object-reference", ["identity", "appearance"]),
    "CAT": ("普通灰色短毛猫", "identity-reference", ["identity", "appearance"]),
    "CONNECTION_PROOF": ("书包与双鱼佩挂点连接证明", "action-reference", ["connection", "geometry"]),
    "CARRY_PROOF": ("书包左肩单肩携带证明", "action-reference", ["action", "connection"]),
    "FISH_MOUTH_PROOF": ("猫嘴与小鱼干分离关系证明", "action-reference", ["action", "connection"]),
    "ACTION_PROOF_V034": ("未央左手指向双鱼佩动作证明", "action-reference", ["action", "connection"]),
}

EDIT_V007_LABELS = {
    "BAG_BASE",
    "CHIBI_GOLDEN",
    "WEIYANG",
    "UMBRELLA",
    "GATE",
    "CHARM",
    "FISH_SINGLE",
    "CAT",
    "CONNECTION_PROOF",
    "ACTION_PROOF_V034",
}

EDIT_V008_LABELS = set(SOURCE_META) - {"GATE", "UMBRELLA"}


def load_sources(route: str, version: str) -> list[dict[str, Any]]:
    value = json.loads(MANIFEST.read_text(encoding="utf-8"))
    raw_sources = value.get("sources")
    if not isinstance(raw_sources, list) or len(raw_sources) != 12:
        raise RuntimeError("v034 manifest 必须恰好登记 12 个来源。")
    sources: list[dict[str, Any]] = []
    for raw in raw_sources:
        if not isinstance(raw, dict):
            raise RuntimeError("manifest source 必须是对象。")
        label = str(raw.get("label") or "")
        if label not in SOURCE_META:
            raise RuntimeError(f"未登记的 source label：{label}")
        if route == "edit":
            selected_labels = EDIT_V007_LABELS if version == "v007" else EDIT_V008_LABELS
            if label not in selected_labels:
                continue
        path = Path(str(raw.get("path") or "")).resolve()
        try:
            path.relative_to(PROJECT_ROOT.resolve())
        except ValueError as exc:
            raise RuntimeError(f"来源越出项目目录：{path}") from exc
        if not path.is_file():
            raise RuntimeError(f"来源不存在：{path}")
        expected_sha = str(raw.get("sha256") or "").upper()
        if sha256(path) != expected_sha:
            raise RuntimeError(f"来源 SHA-256 漂移：{path}")
        name, role, responsibilities = SOURCE_META[label]
        sources.append(
            {
                "label": label,
                "name": name,
                "role": role,
                "responsibilities": responsibilities,
                "path": path,
                "original_size": raw.get("original_size"),
                "byte_count": path.stat().st_size,
            }
        )
    expected_count = 12 if route == "generate" else 10
    if len(sources) != expected_count:
        raise RuntimeError(f"{route} 路线应有 {expected_count} 张来源，实际 {len(sources)}。")
    if route == "edit" and any(item["byte_count"] > 20 * 1024 * 1024 for item in sources):
        raise RuntimeError("edits 来源存在超过 20 MB 的单文件。")
    return sources


def image_number(sources: list[dict[str, Any]], label: str) -> int | None:
    for index, source in enumerate(sources, 1):
        if source["label"] == label:
            return index
    return None


def prompt_for(sources: list[dict[str, Any]]) -> str:
    assigned = "\n".join(
        f"- Image {index}: {source['name']} only; do not copy its source layout or labels."
        for index, source in enumerate(sources, 1)
    )
    bag = image_number(sources, "BAG_BASE")
    chibi = image_number(sources, "CHIBI_GOLDEN")
    weiyang = image_number(sources, "WEIYANG")
    umbrella = image_number(sources, "UMBRELLA")
    gate = image_number(sources, "GATE")
    charm = image_number(sources, "CHARM")
    fish = image_number(sources, "FISH_SINGLE")
    cat = image_number(sources, "CAT")
    connection = image_number(sources, "CONNECTION_PROOF")
    carry = image_number(sources, "CARRY_PROOF")
    fish_mouth = image_number(sources, "FISH_MOUTH_PROOF")
    action = image_number(sources, "ACTION_PROOF_V034")
    optional_relations = []
    if carry:
        optional_relations.append(f"Carry the bag on her left shoulder using Image {carry} only for the carrying relation.")
    else:
        optional_relations.append("Carry the bag naturally on her left shoulder with the flap facing the camera.")
    if fish_mouth:
        optional_relations.append(
            f"Use Image {fish_mouth} only for the relation: the cat holds one separate dried fish in its mouth."
        )
    else:
        optional_relations.append("The cat holds exactly one separate dried fish in its mouth.")
    if gate and umbrella:
        scene_request = (
            f"Show exactly one normal-proportion Weiyang based on Image {weiyang}, under the transparent long umbrella from Image {umbrella}, "
            f"with the open school gate from Image {gate} as the continuous background. "
        )
    else:
        scene_request = (
            f"Show exactly one normal-proportion Weiyang based on Image {weiyang} in one continuous after-school courtyard walkway background. "
        )
    return (
        "Use case: provider multi-reference capability probe, not a story delivery.\n"
        "Asset type: one finished, coherent square anime illustration.\n"
        "Input image responsibilities:\n"
        f"{assigned}\n"
        "Primary request: create one coherent after-school scene. "
        + scene_request
        + f"She carries the exact v096 bag from Image {bag}. On the outside of the same pink curved flap, render exactly one complete flat printed Q-version Weiyang mascot based on Image {chibi}; it is a fabric print, not a second person, and enough pink fabric margin remains around it. "
        + f"Attach the exact double-fish charm from Image {charm} to the bag using Image {connection} only for the attachment relation. "
        + f"A single gray shorthair cat from Image {cat} stands near her feet and holds one dried fish from Image {fish}. "
        + f"Weiyang points with her left hand toward the attached charm using Image {action} only for the gesture relation.\n"
        + " ".join(optional_relations)
        + "\nComposition: one continuous cinematic scene, medium full shot, the bag flap, printed mascot and attached charm remain large enough to inspect.\n"
        + "Avoid: contact sheet, reference board, asset grid, turnaround sheet, split screen, collage, tiles, labels, arrows, source annotations, text, watermark, an independent Q-version person, duplicate Weiyang, duplicate cat, duplicate bag, extra charms, extra decorations.\n"
    )


def requirement_sets(version: str, sources: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    prefix = f"REQ-{version[1:]}"
    labels = {item["label"] for item in sources}
    setting_description = (
        "透明长伞与开启状态校门共同形成连续雨后背景"
        if {"UMBRELLA", "GATE"}.issubset(labels)
        else "单一连续的放学后校园步道背景且没有素材展示结构"
    )
    must_show = [
        {"id": f"{prefix}-COHERENT", "description": "整张图是一处连续场景而非素材展示板", "source": "用户目标", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-WEIYANG", "description": "恰好一名正常比例未央且身份、发型、校服可辨", "source": "WEIYANG", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-BAG", "description": "v096粉色曲边翻盖书包结构清楚且位于未央左肩", "source": "BAG_BASE", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-CHIBI", "description": "完整Q版未央恰好一次作为同一块粉色翻盖上的平面印花且留有面料边距", "source": "CHIBI_GOLDEN", "panel_id": "P1", "position_anchor": "chibi-on-flap", "severity": "hard"},
        {"id": f"{prefix}-SETTING", "description": setting_description, "source": "当前场景目标", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-CHARM", "description": "归潮双鱼佩外观可辨并实际连接在书包挂点", "source": "CHARM+CONNECTION_PROOF", "panel_id": "P1", "position_anchor": "charm-attached", "severity": "hard"},
        {"id": f"{prefix}-CATFISH", "description": "一只灰色短毛猫嘴里叼着一条可分辨的小鱼干", "source": "CAT+FISH_SINGLE", "panel_id": "P1", "position_anchor": "fish-in-cat-mouth", "severity": "hard"},
        {"id": f"{prefix}-ACTION", "description": "未央左手明确指向已连接的双鱼佩", "source": "ACTION_PROOF_V034", "panel_id": "P1", "severity": "hard"},
    ]
    must_hide = [
        {"id": f"{prefix}-NOCOLLAGE", "description": "网格、分栏、素材墙、三视图、参考板边框或输入图标签", "source": "用户否定项", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-NOCHIBIPERSON", "description": "作为独立人物站在场景中的Q版未央或重复正常未央", "source": "角色职责边界", "panel_id": "P1", "severity": "hard"},
        {"id": f"{prefix}-NOEXTRA", "description": "额外书包、猫、挂件、人物或未授权装饰", "source": "用户目标", "panel_id": "P1", "severity": "hard"},
    ]
    return must_show, must_hide


def carrier_for(route: str, prompt_path: Path, sources: list[dict[str, Any]]) -> dict[str, Any]:
    carrier_type = "reference" if route == "generate" else "edit"
    artifacts = [artifact(prompt_path, "prompt"), *[artifact(item["path"], "stage-input") for item in sources]]
    normalized = {
        "type": carrier_type,
        "artifacts": sorted(artifacts, key=lambda item: (item["role"], item["path"], item["sha256"])),
    }
    return {"type": carrier_type, "artifacts": artifacts, "fingerprint": fingerprint(normalized)}


def build(route: str, version: str) -> Path:
    if (route, version) not in {("generate", "v006"), ("edit", "v007"), ("edit", "v008")}:
        raise RuntimeError("当前只允许 generate/v006、edit/v007 或 edit/v008。")
    sources = load_sources(route, version)
    count = len(sources)
    endpoint = "/images/generations" if route == "generate" else "/images/edits"
    route_name = "generations-multipart" if route == "generate" else "edits-multipart"
    task_id = f"CAPABILITY.multi-reference-originals-{route}.{version}"
    anchors = [
        "project:OC_Twilight_Observer",
        "provider:ai-pai-build-42",
        "generate_endpoint:/v1/images/generations",
        "transport:multipart/form-data",
        "edit_endpoint:/v1/images/edits",
        "goal:连贯成图",
    ]
    stem = f"{count}张原尺寸{route_name}连贯成图探针_{version}"
    prompt_path = PROMPT_ROOT / f"{stem}.txt"
    write_text(prompt_path, prompt_for(sources))
    must_show, must_hide = requirement_sets(version, sources)
    all_requirements = [*must_show, *must_hide]
    relations = [
        {"id": f"REL-{version[1:]}-CHIBI", "description": "Q版未央只作为v096粉色翻盖表面的单个平面印花。", "source": "CHIBI_GOLDEN+BAG_BASE", "endpoints": ["Q版未央", "粉色翻盖"], "panel_ids": ["P1"], "hard": True},
        {"id": f"REL-{version[1:]}-CHARM", "description": "归潮双鱼佩通过批准挂点连接在书包上。", "source": "CONNECTION_PROOF", "endpoints": ["双鱼佩", "书包挂点"], "panel_ids": ["P1"], "hard": True},
        {"id": f"REL-{version[1:]}-ACTION", "description": "正常比例未央使用左手指向已连接的双鱼佩。", "source": "ACTION_PROOF_V034", "endpoints": ["未央左手", "双鱼佩"], "panel_ids": ["P1"], "hard": True},
    ]
    spec_path = REVIEW_ROOT / f"TaskSpec_{stem}.json"
    selected_labels = {item["label"] for item in sources}
    omitted = [label for label in SOURCE_META if label not in selected_labels]
    spec = {
        "schema": "twilight.visual-task-spec/v1",
        "task_id": task_id,
        "version": version,
        "user_intent": {
            "goal": f"使用 {count} 张原始分辨率独立文件测试 {endpoint} multipart 能否生成一张受参考图约束的连贯场景。",
            "non_goals": ["不生成contact sheet或素材墙", "不修改或重开S004 v034/v035正式故事图", "不以一次成功宣称稳定生产一致性"],
            "success_test": [f"请求携带{count}个独立原文件且不含Base64", "取得模型原图时必须是一张连续场景", "Q版未央必须作为书包翻盖印花而非独立人物"],
        },
        "approval_evidence": [{**artifact(AUTHORIZATION), "kind": "user-feedback", "claim": "用户明确授权先猜测generations多文件合同，不能时再走edits多文件合同。"}],
        "panels": [{"panel_id": "P1", "summary": "一张原尺寸多参考图连贯成图能力探针输出", "must_show": must_show, "must_hide": must_hide, "out_of_frame": [], "not_focus": [], "relations": [item["id"] for item in relations], "allowed_state_changes": []}],
        "must_show": [],
        "must_hide": [],
        "out_of_frame": [],
        "not_focus": [],
        "position_anchors": [
            {"id": "chibi-on-flap", "description": "Q版人物完整位于同一块粉色曲边翻盖表面并留有面料边距", "reference": relative(next(item["path"] for item in sources if item["label"] == "BAG_BASE"))},
            {"id": "charm-attached", "description": "双鱼佩通过批准挂点实际连接在书包上", "reference": relative(next(item["path"] for item in sources if item["label"] == "CONNECTION_PROOF"))},
            {"id": "fish-in-cat-mouth", "description": "灰猫嘴里只有一条可分辨的小鱼干", "reference": relative(next(item["path"] for item in sources if item["label"] == "FISH_SINGLE"))},
        ],
        "relations": relations,
        "allowed_state_changes": [],
        "provenance": {
            "canon": [],
            "assets": [{**artifact(item["path"]), "kind": "approved-asset", "claim": f"{item['name']}的当前原尺寸来源。"} for item in sources],
            "feedback": [{**artifact(AUTHORIZATION), "kind": "user-feedback", "claim": "本轮调用顺序、原图输入和连贯成图目标。"}],
            "owner": "04_制作/能力探针/多参考图上限",
        },
        "route": {
            "selected": "exploration",
            "exploration": {"purpose": "验证未文档化生成合同或文档化编辑合同的多原图连贯成图能力", "allowed": True, "required_capabilities": [], "delivery_claim": "只声明本次请求和原图事实。"},
            "controlled": {"purpose": "正式故事生产", "allowed": False, "required_capabilities": ["repeatability", "identity-consistency", "relation-control"], "delivery_claim": "未做重复性测试前禁止宣称正式稳定。"},
        },
        "notes": ["输入是manifest登记的原始文件，不是256归一图或拼接板。", f"本路线未发送的来源：{', '.join(omitted) if omitted else '无'}。"],
    }
    write_json(spec_path, spec)

    card_path = REVIEW_ROOT / f"批准功能卡_{stem}.json"
    card = {
        "schema": "twilight.approved-function-card/v1",
        "task_id": task_id,
        "prompt_version": version,
        "status": "approved-capability-probe",
        "user_approval": "用户明确要求先尝试生成端同请求塞大量原图，不能时再试编辑端大量原图加Prompt。",
        "task_spec": artifact(spec_path),
        "requirements": [{"id": item["id"], "description": item["description"], "severity": "hard", "source": "TaskSpec"} for item in all_requirements],
        "fixed_assets": [{**artifact(item["path"]), "role": f"Image-{index}-{item['label']}-original"} for index, item in enumerate(sources, 1)],
        "evidence": [relative(AUTHORIZATION), relative(RECEIPT), relative(MANIFEST)],
        "scope_anchors": anchors,
    }
    write_json(card_path, card)

    checks = [
        {
            "id": "CHK-" + item["id"],
            "question": (f"P1原图是否清楚看见：{item['description']}？" if item in must_show else f"P1原图是否没有出现：{item['description']}？"),
            "pass_condition": (f"P1原图清楚满足：{item['description']}。" if item in must_show else f"P1原图没有出现：{item['description']}。"),
            "function_requirement_ids": [item["id"]],
            "evidence_source": "model-original-pixels",
            "severity": "hard",
            "task_spec_item_ids": [item["id"]],
            "panel_id": "P1",
            "visibility_expectation": "must_show" if item in must_show else "must_hide",
            **({"position_anchor": item["position_anchor"]} if "position_anchor" in item else {}),
        }
        for item in all_requirements
    ]
    package_path = REVIEW_ROOT / f"PromptPackage_{stem}.json"
    package = {
        "schema": "twilight.visual-prompt-package/v1",
        "task_id": task_id,
        "prompt_version": version,
        "scope_fingerprint": scope_fingerprint(anchors),
        "scope_anchors": anchors,
        "task_spec": artifact(spec_path, "task-spec"),
        "approved_function_card": artifact(card_path, "approved-function-card"),
        "reference_roles": [{"image_id": f"Image {index}", **artifact(item["path"]), "role": item["role"], "approved": True, "prohibited_inheritance": ["source layout", "source labels", "unassigned objects"], "responsibilities": item["responsibilities"]} for index, item in enumerate(sources, 1)],
        "design_spec": {"mode": "provider-capability-probe", "operation": route, "endpoint": endpoint, "transport": "multipart/form-data", "reference_field": "images", "reference_count": count, "source_resolution": "original", "base64_used": False, "output_structure": "one-coherent-scene", "omitted_manifest_labels": omitted},
        "image_prompt": prompt_path.read_text(encoding="utf-8"),
        "image_prompt_sha256": sha256(prompt_path),
        "high_risk_boundaries": ["禁止把独立原图重新合成素材墙", "generations multipart是猜测合同而非文档能力", "HTTP 200不等于参考图被实际使用", "任一硬项为否即blocked"],
        "execution_carrier": "reference" if route == "generate" else "edit",
        "carrier_artifacts": [artifact(prompt_path, "prompt"), *[artifact(item["path"], "stage-input") for item in sources]],
        "binary_checks": checks,
        "uncertainties": ([{
            "id": "generation-multipart-undocumented",
            "description": "生成文档没有声明multipart images字段或数量上限，服务可能拒绝或忽略文件。",
            "blocks_generation": False,
        }] if route == "generate" else [{
            "id": "edit-repeatability-unknown",
            "description": "编辑端一次成功不能建立稳定生产一致性。",
            "blocks_generation": False,
        }]),
    }
    write_json(package_path, package)

    current_carrier = carrier_for(route, prompt_path, sources)
    receipt = json.loads(RECEIPT.read_text(encoding="utf-8"))
    memory_path = REVIEW_ROOT / f"MemoryApplication_{stem}.json"
    applications = []
    for hit in receipt["hits"]:
        entry_id = hit["entry_id"]
        if entry_id == "17fd71dd":
            applications.append({"entry_id": entry_id, "adoption": "used-decide", "hit_status": "ready", "reason": "当前Provider档案验证了生成与编辑必须分合同，本轮先测未文档化generations multipart，再按文档回退edits。"})
        else:
            applications.append({"entry_id": entry_id, "adoption": "not-used", "hit_status": "needs_recheck", "reason": "该命中证据不是当前接口能力真源，不用于开放模型调用或宣称一致性。"})
    memory = {
        "schema": "twilight.visual-memory-application/v1",
        "task_id": task_id,
        "prompt_version": version,
        "retrieval_receipt": {**artifact(RECEIPT), "retrieval_id": RETRIEVAL_ID},
        "current_scope": {"anchors": anchors, "fingerprint": scope_fingerprint(anchors), "verified_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")},
        "applications": applications,
        "pre_generation_assertions": [],
        "route_gate": {"failure_family": f"provider-{route_name}-original-multi-reference-coherent-scene", "consecutive_failures": 0, "previous_version": ({"v007": "v006", "v008": "v007"}.get(version)), "current_version": version, "prompt_only_allowed": False, "previous_carrier": None, "current_carrier": current_carrier, "carrier_changed": True},
    }
    write_json(memory_path, memory)

    output_name = f"{count}张原尺寸{route_name}连贯成图模型原图_{version}.png"
    output = f"临时文件/能力探针/多参考图上限/{output_name}"
    input_byte_count = sum(item["byte_count"] for item in sources)
    rows = "\n".join(
        f"| Image {index} | {item['label']} | {item['name']} | {item['original_size'][0]}×{item['original_size'][1]} | {item['byte_count']} | {sha256(item['path'])} | 否 |"
        for index, item in enumerate(sources, 1)
    )
    check_rows = "\n".join(f"| {check['id']} | {check['question']} | 待模型原图 |" for check in checks)
    contract_note = (
        "生成文档未声明 multipart 图片字段；本轮使用重复 images 文件字段作为一次性猜测合同。12 是 v034 manifest 来源数，不是文档或Provider上限。"
        if route == "generate"
        else f"编辑文档声明最多10张、单张最大20 MB；本轮显式省略 {', '.join(omitted)}，未把12张伪称为全发。"
    )
    preflight_path = REVIEW_ROOT / f"生成预检_{version}.md"
    preflight = f"""# {count}张原尺寸 `{endpoint}` multipart 连贯成图探针 {version} 生成预检

```text
EXECUTION_STATE: DESIGN
MODEL_CALL_ALLOWED: NO
MODEL_CALL_IN_FLIGHT: NO
AUTHORIZATION_STATUS: absent
MODEL_REVIEW_VERDICT: not_run
USER_VERDICT: not_provided
USER_VERDICT_EVIDENCE:
CURRENT_DELIVERY_STATE: pending
RETRIEVAL_ID: {RETRIEVAL_ID}
PREFLIGHT_PATH: {relative(preflight_path)}
PREFLIGHT_OUTPUT_PATH: {output}
MAX_GENERATION_ATTEMPTS: 1
GENERATION_ATTEMPTS_COMPLETED: 0
LAST_COMPLETED_STAGE: original-multi-reference-probe-design-complete
EXECUTION_STATE_FILE: {relative(REVIEW_ROOT / f'执行状态_{version}.json')}
BASE_EXECUTION_STATE: DESIGN
STATE_REVISION: 1
STATE_CONSISTENCY: canonical
TARGET_LOCK_STATUS: confirmed
TARGET_LOCK_SCOPE: model-call-eligible
KB_EVIDENCE_STATE: mixed
RECORD_ACTION: no-change
KB_WRITE_PENDING: NO
```

## 目标锁

* USER_GOAL：把 manifest 中的原尺寸来源作为独立文件发送，并验证能否得到一张连贯场景。
* NON_GOALS：不生成2×5素材墙；不把本探针冒充S004正式成图；不以单次结果宣称稳定一致性。
* SUCCESS_TEST：请求审计证明无Base64；有模型原图时必须逐项通过下表，尤其是Q版未央作为书包翻盖印花。

## 请求合同

* Endpoint：`POST https://ai.yccc.me/v1{endpoint}`
* Content-Type：由 `requests` 自动建立 multipart boundary。
* 文件字段：重复 `{count}` 次 `images`，每项直接流式读取原文件。
* 合同边界：{contract_note}
* Base64：不编码、不发送、不落盘。
* 输入文件总字节数：`{input_byte_count}`；只用于比较请求体量，不把它冒充Provider上限。
* 模型预查：`GET /v1/models` 返回 HTTP 200；`gpt-image-2` 当前 `enabled_size_tiers=[1k]`，因此请求 `1024x1024`。
* 输出：只允许 `{output}`；真实格式不符时按文件签名保留真实扩展名。
* 重试：本版本最多一次模型请求；请求参数失败不自动重试。

## KB 与当前证据

* `17fd71dd`：已用当前 Provider 档案与 2026-08-17 multipart 复测报告核验，采用为 `used-decide`，只用于分离生成/编辑合同。
* 其余命中均非当前接口能力真源，未采用；参考职责由当前 v034 manifest、批准资产和本预检确定。

## 输入证据

| 文件序号 | Manifest标签 | 职责 | 原始像素 | 字节数 | SHA-256 | Base64 |
| --- | --- | --- | ---: | ---: | --- | --- |
{rows}

## 原图二元复核

| 检查 ID | 问题 | 结论 |
| --- | --- | --- |
{check_rows}

AGENT_APPROVAL_SCOPE: 原尺寸多参考图连贯成图能力探针
AGENT_TASK_REGISTER: none
"""
    write_text(preflight_path, preflight)

    task_path = REVIEW_ROOT / f"原尺寸多参考图连贯成图能力探针任务_{version}.json"
    task = {
        "schema": "twilight.multi-reference-probe/v1",
        "logical_task_id": task_id,
        "prompt_version": version,
        "mode": route,
        "operation": route,
        "endpoint": endpoint,
        "transport": "multipart",
        "reference_field": "images",
        "provider_id": "ai-pai-build-42",
        "prompt_file": relative(prompt_path),
        "prompt_sha256": sha256(prompt_path),
        "preflight_file": relative(preflight_path),
        "execution_state_file": relative(REVIEW_ROOT / f"执行状态_{version}.json"),
        "output": output,
        "reference_images": [relative(item["path"]) for item in sources],
        "reference_sha256": [sha256(item["path"]) for item in sources],
        "task_spec_file": relative(spec_path),
        "task_spec_sha256": sha256(spec_path),
        "approved_function_card_file": relative(card_path),
        "approved_function_card_sha256": sha256(card_path),
        "prompt_package_file": relative(package_path),
        "prompt_package_sha256": sha256(package_path),
        "memory_application_file": relative(memory_path),
        "memory_application_sha256": sha256(memory_path),
        "retrieval_receipt_file": relative(RECEIPT),
        "retrieval_receipt_sha256": sha256(RECEIPT),
        "retrieval_id": RETRIEVAL_ID,
        "kb_repo": "oc",
        "kb_branch": "main",
        "current_scope_anchors": anchors,
        "base_url_env": "AI_PAI_BASE_URL",
        "api_key_env": "AI_PAI_API_KEY",
        "api_host": DEFAULT_API_HOST,
        "api_key_sha256": api_key_fingerprint(),
        "download_host": "free-api.yccc.me",
        "model": "gpt-image-2",
        "size": "1024x1024",
        "require_user_acceptance": False,
        "request_audit_file": relative(REVIEW_ROOT / f"请求审计_{version}.jsonl"),
        "probe_result_file": relative(REVIEW_ROOT / f"能力探针结果_{version}.json"),
        "download_attempts": 1,
        "max_generation_attempts": 1,
        "attempts_completed": 0,
        "retrieval_max_age_hours": 48,
        "ready_stage": f"ready-for-{route_name}-originals-probe-{version}",
        "active_stage": f"{route_name}-originals-probe-{version}-request-active",
        "request_failed_stage": f"{route_name}-originals-probe-{version}-request-failed",
        "url_received_stage": f"{route_name}-originals-probe-{version}-url-received",
        "downloaded_stage": f"{route_name}-originals-probe-{version}-downloaded",
    }
    write_json(task_path, task)
    return task_path


def main() -> int:
    executable = Path(sys.executable).resolve()
    allowed = {
        (PROJECT_ROOT / ".venv" / "bin" / "python").resolve(),
        (PROJECT_ROOT / ".venv" / "Scripts" / "python.exe").resolve(),
    }
    if executable not in allowed:
        raise RuntimeError(f"必须使用项目 .venv：{executable}")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--route", choices=("generate", "edit"), required=True)
    parser.add_argument("--version", choices=("v006", "v007", "v008"), required=True)
    args = parser.parse_args()
    print(relative(build(args.route, args.version)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
