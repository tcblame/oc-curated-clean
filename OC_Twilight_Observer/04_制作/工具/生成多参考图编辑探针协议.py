#!/usr/bin/env python3
"""生成 `/images/edits` multipart 多参考图探针的可审计协议文件。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from 生图配置 import api_key_fingerprint
from 视觉生产策略 import DEFAULT_API_HOST


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROBE_ROOT = PROJECT_ROOT / "04_制作" / "能力探针" / "多参考图上限"
REVIEW_ROOT = PROBE_ROOT / "审核"
PROMPT_ROOT = PROBE_ROOT / "提示词"
INPUT_ROOT = PROBE_ROOT / "输入"
RECEIPT = PROJECT_ROOT / "04_制作" / "协议" / "视觉生产" / "KB检索回执_edits多参考图_20260816.json"
AUTHORIZATION = REVIEW_ROOT / "授权与目标_edits_20260816.md"
RETRIEVAL_ID = "1d5f957abd464853bd1dfbac64a691e3"

REFERENCES = [
    ("Q版三视图_256.png", "Q版未央", "identity-reference", ["identity", "appearance"]),
    ("书包v096_256.png", "v096书包", "object-reference", ["identity", "appearance", "geometry"]),
    ("双鱼佩v012_256.png", "双鱼佩", "object-reference", ["identity", "appearance", "connection"]),
    ("灰猫v001_256.png", "灰色短毛猫", "object-reference", ["identity", "appearance"]),
    ("十参考图_05校门_256.png", "开启校门", "scene-reference", ["spatial", "appearance"]),
    ("十参考图_06教室_256.png", "放学后教室", "scene-reference", ["spatial", "appearance"]),
    ("十参考图_07售货机_256.png", "校园售货机", "scene-reference", ["spatial", "appearance"]),
    ("十参考图_08卧室_256.png", "未央卧室", "scene-reference", ["spatial", "appearance"]),
    ("十参考图_09天桥_256.png", "黄昏人行天桥", "scene-reference", ["spatial", "appearance"]),
    ("十参考图_10笔记本_256.png", "黄昏观察笔记本", "object-reference", ["identity", "appearance", "geometry"]),
]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def relative(path: Path) -> str:
    return path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()


def fingerprint(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()


def scope_fingerprint(anchors: list[str]) -> str:
    raw = json.dumps(sorted(anchors), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()


def write_text(path: Path, text: str) -> None:
    if path.exists():
        raise RuntimeError(f"拒绝覆盖：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="")
    os.replace(temporary, path)


def write_json(path: Path, value: dict[str, Any]) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def artifact(path: Path, role: str | None = None) -> dict[str, str]:
    value = {"path": relative(path), "sha256": sha256(path)}
    if role is not None:
        value["role"] = role
    return value


def prompt_for(count: int) -> str:
    if count == 2:
        return (
            "Use case: compositing capability probe, not a story delivery.\n"
            "Input images: Image 1 supplies only the Q-version Weiyang identity; Image 2 supplies the exact v096 bag.\n"
            "Primary request: create one clean front-facing closed v096 bag. Put exactly one complete flat printed Q-version Weiyang from Image 1 on the outside of the same pink curved flap, with visible pink fabric margin around the print.\n"
            "Constraints: the Q-version figure is a flat surface print, never an independent person. Keep the bag as one object.\n"
            "Avoid: extra people, extra bags, duplicate prints, text, labels, watermark, reference-board borders.\n"
        )
    if count == 4:
        return (
            "Use case: compositing capability probe, not a story delivery.\n"
            "Input images: Image 1 supplies only the Q-version print identity; Image 2 the v096 bag; Image 3 the double-fish charm; Image 4 one gray shorthair cat.\n"
            "Primary request: create one clean catalog scene with exactly one closed v096 bag, one complete flat Q-version print on its pink flap, one double-fish charm connected to the bag, and one gray cat sitting beside it.\n"
            "Constraints: use each image only for its assigned role; the Q-version is a flat print, never an independent person.\n"
            "Avoid: extra people, duplicate bags, duplicate charms, duplicate cats, text, labels, watermark, collage borders.\n"
        )
    return (
        "Use case: compositing capability probe, not a story delivery.\n"
        "Input images: Images 1 through 10 are ten independent references in fixed order.\n"
        "Primary request: create one clean 2-by-5 visual contact sheet. Each tile must clearly reproduce the main subject of exactly one input image, in Image 1 through Image 10 order, with no merged tiles.\n"
        "Constraints: preserve each input subject's recognizable form and keep all ten tiles equally visible.\n"
        "Avoid: added text, labels, numbers, watermark, missing tiles, duplicated subjects, or invented eleventh subject.\n"
    )


def carrier(records: list[tuple[Path, str]]) -> dict[str, Any]:
    artifacts = [artifact(path, role) for path, role in records]
    normalized = {
        "type": "edit",
        "artifacts": sorted(artifacts, key=lambda item: (item["role"], item["path"], item["sha256"])),
    }
    return {"type": "edit", "artifacts": artifacts, "fingerprint": fingerprint(normalized)}


def build(version: str, count: int) -> Path:
    task_id = f"CAPABILITY.multi-reference-edits.{version}"
    selected = REFERENCES[:count]
    refs = [INPUT_ROOT / item[0] for item in selected]
    if any(not path.is_file() for path in refs):
        raise RuntimeError(f"{version} 输入不存在")
    anchors = [
        "project:OC_Twilight_Observer",
        "provider:ai-pai-build-42",
        "endpoint:/v1/images/edits",
        "transport:multipart/form-data",
        "capability:多参考图最多10张",
    ]
    prompt_path = PROMPT_ROOT / f"{count}张multipart编辑探针_{version}.txt"
    write_text(prompt_path, prompt_for(count))

    must_show: list[dict[str, Any]] = []
    for index, (_, name, _, _) in enumerate(selected, 1):
        description = f"参考 Image {index} 的{name}承担指定视觉职责"
        position_anchor = "v096_flap_print" if index == 1 and count in {2, 4} else None
        if position_anchor:
            description = "Q版未央完整作为同一块v096粉色翻盖上的平面印花"
        item: dict[str, Any] = {
            "id": f"REQ-EDIT-{version[1:]}-IMG{index:02d}",
            "description": description,
            "source": f"Image {index}",
            "panel_id": "P1",
            "severity": "hard",
        }
        if position_anchor:
            item["position_anchor"] = position_anchor
        must_show.append(item)
    hide_item = {
        "id": f"REQ-EDIT-{version[1:]}-NOEXTRA",
        "description": "未被输入职责要求的额外人物、物件或重复主体",
        "source": "用户测试边界",
        "panel_id": "P1",
        "severity": "hard",
    }
    relations = [{
        "id": f"REL-EDIT-{version[1:]}-ORDER",
        "description": "每张独立multipart输入只承担其声明的职责，不合成输入素材墙。",
        "source": "当前探针合同",
        "endpoints": ["multipart输入", "模型输出"],
        "panel_ids": ["P1"],
        "hard": True,
    }]
    spec_path = REVIEW_ROOT / f"TaskSpec_{count}张multipart编辑探针_{version}.json"
    spec = {
        "schema": "twilight.visual-task-spec/v1",
        "task_id": task_id,
        "version": version,
        "user_intent": {
            "goal": f"实测 /v1/images/edits 是否通过 multipart/form-data 接受 {count} 张独立 PNG，排除旧 Base64 路线干扰。",
            "non_goals": ["不修改S004正式故事图", "不把探针原图升级为批准资产", "不以一次成功宣称正式生产稳定"],
            "success_test": [f"请求携带{count}个独立images文件字段且不含Base64", "HTTP 200返回可下载URL并保存模型原图", "有原图时按职责逐项像素复核"],
        },
        "approval_evidence": [{**artifact(AUTHORIZATION), "kind": "user-feedback", "claim": "用户明确要求按 edits multipart 文档复测2、4、10张参考图。"}],
        "panels": [{
            "panel_id": "P1",
            "summary": f"{count}张独立参考图编辑能力探针输出",
            "must_show": must_show,
            "must_hide": [hide_item],
            "out_of_frame": [],
            "not_focus": [],
            "relations": [relations[0]["id"]],
            "allowed_state_changes": [],
        }],
        "must_show": [],
        "must_hide": [],
        "out_of_frame": [],
        "not_focus": [],
        "position_anchors": ([{
            "id": "v096_flap_print",
            "description": "Q版人物完整位于v096同一块粉色曲边翻盖表面并保留面料边距",
            "reference": relative(refs[1]),
        }] if count in {2, 4} else []),
        "relations": relations,
        "allowed_state_changes": [],
        "provenance": {
            "canon": [],
            "assets": [
                {**artifact(path.with_name(path.stem + "_尺寸归一清单.json")), "kind": "other", "claim": f"Image {index} 是本地等比归一派生资产且 not_model_output=true。"}
                for index, path in enumerate(refs, 1)
            ],
            "feedback": [{**artifact(AUTHORIZATION), "kind": "user-feedback", "claim": "当前复测接口、传输方式和数量档位的授权证据。"}],
            "owner": "04_制作/能力探针/多参考图上限",
        },
        "route": {
            "selected": "exploration",
            "exploration": {"purpose": "验证编辑接口multipart请求接受与参考职责读取", "allowed": True, "required_capabilities": [], "delivery_claim": "只声明本次请求与原图事实，不声明正式一致性。"},
            "controlled": {"purpose": "正式故事生产与跨场景身份一致性", "allowed": False, "required_capabilities": ["repeatability", "edit_scope"], "delivery_claim": "未完成重复性试验前禁止宣称正式稳定。"},
        },
        "notes": ["输入为独立PNG文件，未进行Base64编码。", "每版本最多一次模型请求。"],
    }
    write_json(spec_path, spec)

    card_path = REVIEW_ROOT / f"批准功能卡_{count}张multipart编辑探针_{version}.json"
    requirements = [
        {"id": item["id"], "description": item["description"], "severity": "hard", "source": "TaskSpec"}
        for item in [*must_show, hide_item]
    ]
    card = {
        "schema": "twilight.approved-function-card/v1",
        "task_id": task_id,
        "prompt_version": version,
        "status": "approved-capability-probe",
        "user_approval": "用户明确要求自行按 /v1/images/edits multipart 文档实测并写入 Markdown。",
        "task_spec": artifact(spec_path),
        "requirements": requirements,
        "fixed_assets": [{**artifact(path), "role": f"Image-{index}-local-normalized-not-model-output"} for index, path in enumerate(refs, 1)],
        "evidence": [relative(AUTHORIZATION), relative(RECEIPT)],
        "scope_anchors": anchors,
    }
    write_json(card_path, card)

    checks: list[dict[str, Any]] = []
    for item in must_show:
        check: dict[str, Any] = {
            "id": "CHK-" + item["id"],
            "question": f"P1原图是否清楚看见：{item['description']}？",
            "pass_condition": f"P1原图清楚可见且职责正确：{item['description']}。",
            "function_requirement_ids": [item["id"]],
            "evidence_source": "model-original-pixels",
            "severity": "hard",
            "task_spec_item_ids": [item["id"]],
            "panel_id": "P1",
            "visibility_expectation": "must_show",
        }
        if "position_anchor" in item:
            check["position_anchor"] = item["position_anchor"]
        checks.append(check)
    checks.append({
        "id": "CHK-" + hide_item["id"],
        "question": f"P1原图是否没有出现：{hide_item['description']}？",
        "pass_condition": f"P1原图没有出现：{hide_item['description']}。",
        "function_requirement_ids": [hide_item["id"]],
        "evidence_source": "model-original-pixels",
        "severity": "hard",
        "task_spec_item_ids": [hide_item["id"]],
        "panel_id": "P1",
        "visibility_expectation": "must_hide",
    })
    package_path = REVIEW_ROOT / f"PromptPackage_{count}张multipart编辑探针_{version}.json"
    prompt_artifact = artifact(prompt_path, "prompt")
    input_artifacts = [artifact(path, "stage-input") for path in refs]
    package = {
        "schema": "twilight.visual-prompt-package/v1",
        "task_id": task_id,
        "prompt_version": version,
        "scope_fingerprint": scope_fingerprint(anchors),
        "scope_anchors": anchors,
        "task_spec": artifact(spec_path, "task-spec"),
        "approved_function_card": artifact(card_path, "approved-function-card"),
        "reference_roles": [
            {
                "image_id": f"Image {index}",
                **artifact(path),
                "role": role,
                "approved": True,
                "prohibited_inheritance": ["source background", "source layout", "unassigned objects"],
                "responsibilities": responsibilities,
            }
            for index, (path, (_, _, role, responsibilities)) in enumerate(zip(refs, selected, strict=True), 1)
        ],
        "design_spec": {"mode": "provider-capability-probe", "operation": "edit", "endpoint": "/images/edits", "transport": "multipart/form-data", "reference_field": "images", "reference_count": count, "base64_used": False},
        "image_prompt": prompt_path.read_text(encoding="utf-8"),
        "image_prompt_sha256": sha256(prompt_path),
        "high_risk_boundaries": ["不得把旧generations data URI失败当作本接口结论", "一次成功只证明本次请求接受", "模型原图必须逐项复核"],
        "execution_carrier": "edit",
        "carrier_artifacts": [prompt_artifact, *input_artifacts],
        "binary_checks": checks,
        "uncertainties": [],
    }
    write_json(package_path, package)

    current_carrier = carrier([(prompt_path, "prompt"), *[(path, "stage-input") for path in refs]])
    memory_path = REVIEW_ROOT / f"MemoryApplication_{count}张multipart编辑探针_{version}.json"
    receipt_value = json.loads(RECEIPT.read_text(encoding="utf-8"))
    memory = {
        "schema": "twilight.visual-memory-application/v1",
        "task_id": task_id,
        "prompt_version": version,
        "retrieval_receipt": {**artifact(RECEIPT), "retrieval_id": RETRIEVAL_ID},
        "current_scope": {"anchors": anchors, "fingerprint": scope_fingerprint(anchors), "verified_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")},
        "applications": [
            {"entry_id": hit["entry_id"], "adoption": "not-used", "hit_status": "needs_recheck", "reason": "历史命中只用于流程排雷，当前接口能力以本次multipart请求和模型原图为准。"}
            for hit in receipt_value["hits"]
        ],
        "pre_generation_assertions": [],
        "route_gate": {"failure_family": "provider-edits-multipart-reference-capability", "consecutive_failures": 0, "previous_version": None, "current_version": version, "prompt_only_allowed": True, "previous_carrier": None, "current_carrier": current_carrier, "carrier_changed": True},
    }
    write_json(memory_path, memory)

    preflight_path = REVIEW_ROOT / f"生成预检_{version}.md"
    rows = "\n".join(f"| Image {i} | {name} | {sha256(path)} | 否 |" for i, (path, (_, name, _, _)) in enumerate(zip(refs, selected, strict=True), 1))
    check_rows = "\n".join(f"| {check['id']} | {check['question']} | 待模型原图 |" for check in checks)
    preflight = f"""# {count}张 `/images/edits` multipart 能力探针 {version} 生成预检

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
PREFLIGHT_OUTPUT_PATH: 临时文件/能力探针/多参考图上限/{count}张multipart模型原图_{version}.png
MAX_GENERATION_ATTEMPTS: 1
GENERATION_ATTEMPTS_COMPLETED: 0
LAST_COMPLETED_STAGE: multipart-probe-design-complete
EXECUTION_STATE_FILE: {relative(REVIEW_ROOT / f'执行状态_{version}.json')}
BASE_EXECUTION_STATE: DESIGN
STATE_REVISION: 1
STATE_CONSISTENCY: canonical
```

## 请求合同

* Endpoint：`POST https://aipais.de/v1/images/edits`
* Content-Type：由 `requests` 自动生成 multipart boundary；不手写 JSON Content-Type。
* 文件字段：重复 `{count}` 次 `images`；每个值是独立文件流。
* Base64：不编码、不发送、不落盘。
* 参考图：单张均小于 20 MB；输出只落 `临时文件/`。
* 重试：本版本最多一次模型请求；参数失败不自动重试。

## 输入证据

| 文件职责 | 主体 | SHA-256 | Base64 |
| --- | --- | --- | --- |
{rows}

## 原图二元复核

| 检查 ID | 问题 | 结论 |
| --- | --- | --- |
{check_rows}

AGENT_APPROVAL_SCOPE: edits multipart 多参考图能力探针
AGENT_TASK_REGISTER: none
"""
    write_text(preflight_path, preflight)

    task_path = REVIEW_ROOT / f"多参考图编辑能力探针任务_{version}.json"
    task = {
        "schema": "twilight.multi-reference-probe/v1",
        "logical_task_id": task_id,
        "prompt_version": version,
        "mode": "edit",
        "operation": "edit",
        "endpoint": "/images/edits",
        "transport": "multipart",
        "reference_field": "images",
        "provider_id": "ai-pai-build-42",
        "prompt_file": relative(prompt_path),
        "prompt_sha256": sha256(prompt_path),
        "preflight_file": relative(preflight_path),
        "execution_state_file": relative(REVIEW_ROOT / f"执行状态_{version}.json"),
        "output": f"临时文件/能力探针/多参考图上限/{count}张multipart模型原图_{version}.png",
        "reference_images": [relative(path) for path in refs],
        "reference_sha256": [sha256(path) for path in refs],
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
        "ready_stage": f"ready-for-edits-multipart-probe-{version}",
        "active_stage": f"edits-multipart-probe-{version}-request-active",
        "request_failed_stage": f"edits-multipart-probe-{version}-request-failed",
        "url_received_stage": f"edits-multipart-probe-{version}-url-received",
        "downloaded_stage": f"edits-multipart-probe-{version}-downloaded",
    }
    write_json(task_path, task)
    return task_path


def main() -> int:
    executable = Path(sys.executable).resolve()
    allowed = {(PROJECT_ROOT / ".venv" / "bin" / "python").resolve(), (PROJECT_ROOT / ".venv" / "Scripts" / "python.exe").resolve()}
    if executable not in allowed:
        raise RuntimeError(f"必须使用项目 .venv：{executable}")
    for version, count in (("v003", 2), ("v004", 4), ("v005", 10)):
        print(relative(build(version, count)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
