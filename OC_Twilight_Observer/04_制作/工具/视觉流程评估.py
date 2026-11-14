#!/usr/bin/env python3
"""Read-only evaluation of visual generation workflow outcomes.

This tool separates transport, delivery, pixel review, and user acceptance.
It never calls a model and never treats a successful HTTP response as a
successful visual result.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


PROJECT_ROOT = Path(__file__).resolve().parents[2]
EVALUATION_SCHEMA = "twilight.visual-process-evaluation/v1"
STATE_NAME_RE = re.compile(r"^执行状态_v[0-9]{3,}\.json$")
BACKUP_MARKERS = ("backup", "备份", ".bak", ".tmp", "~")
EXCLUDED_PARTS = {"临时文件", "05_归档", "test", "tests", "测试", "运行夹具"}
FAILURE_FAMILIES = ("REQ", "SPEC", "REF", "MODEL", "REVIEW", "API")
RELATION_CATEGORIES = ("identity", "text", "topology", "relationship", "layout", "other")
QUALITY_BAR_VALUES = {"overall-usable", "strict"}
DEFAULT_QUALITY_BAR = "overall-usable"


class EvaluationError(RuntimeError):
    """Raised when an evaluation input is malformed."""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def relative_path(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise EvaluationError(f"路径不在项目目录内：{path}") from exc


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"无法读取 JSON：{path}") from exc
    if not isinstance(value, dict):
        raise EvaluationError(f"JSON 顶层必须是对象：{path}")
    return value


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise EvaluationError(f"无法读取 JSONL：{path}") from exc
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvaluationError(f"JSONL 第 {line_number} 行无效：{path}") from exc
        if not isinstance(value, dict):
            raise EvaluationError(f"JSONL 第 {line_number} 行顶层必须是对象：{path}")
        records.append(value)
    return records


def is_excluded_state(root: Path, path: Path) -> bool:
    relative = relative_path(root, path)
    parts = Path(relative).parts
    if any(part in EXCLUDED_PARTS for part in parts):
        return True
    lowered = relative.casefold()
    return any(marker.casefold() in lowered for marker in BACKUP_MARKERS)


def task_stream_id(logical_task_id: str) -> str:
    return re.sub(r"(?i)(?:[._-])v[0-9]{3,}$", "", logical_task_id) or logical_task_id


def resolve_project_path(root: Path, raw: object) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return candidate.resolve()


def related_task_and_audit(
    root: Path,
    state: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    issues: list[str] = []
    projections = state.get("projections")
    if not isinstance(projections, dict):
        return None, [], ["task-projection-missing"]
    task_path = resolve_project_path(root, projections.get("task_file"))
    if task_path is None:
        return None, [], ["task-file-missing-or-outside-project"]
    if not task_path.is_file():
        return None, [], ["task-file-not-found"]
    try:
        task = load_json(task_path)
    except EvaluationError:
        return None, [], ["task-file-invalid"]
    package_path = resolve_project_path(root, task.get("prompt_package_file"))
    if package_path is not None and package_path.is_file():
        try:
            task["prompt_package"] = load_json(package_path)
        except EvaluationError:
            issues.append("prompt-package-invalid")
    manifest_path = resolve_project_path(root, task.get("recovery_manifest"))
    if manifest_path is None:
        return task, [], ["recovery-manifest-missing-or-outside-project"]
    if not manifest_path.is_file():
        return task, [], ["recovery-manifest-not-found"]
    audit_name = manifest_path.name
    if audit_name.endswith("_下载恢复.json"):
        audit_name = audit_name[: -len("_下载恢复.json")] + "_请求审计.jsonl"
    else:
        audit_name = manifest_path.stem + "_请求审计.jsonl"
    audit_path = manifest_path.with_name(audit_name)
    if not audit_path.is_file():
        return task, [], ["request-audit-not-found"]
    try:
        audit_events = load_jsonl(audit_path)
    except EvaluationError:
        issues.append("request-audit-invalid")
        audit_events = []
    return task, audit_events, issues


def related_review(root: Path, state: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    review_required = state.get("state") in {"GENERATED", "REVIEWED", "CLOSED"} or state.get(
        "model_review_verdict"
    ) in {"passed", "blocked"}
    if not review_required:
        return None, []
    projections = state.get("projections")
    if not isinstance(projections, dict):
        return None, ["review-projection-missing"]
    review_path = resolve_project_path(root, projections.get("review_file"))
    if review_path is None:
        return None, ["review-file-missing-or-outside-project"]
    if not review_path.is_file():
        return None, ["review-file-not-found"]
    try:
        return load_json(review_path), []
    except EvaluationError:
        return None, ["review-file-invalid"]


def _user_evidence_text(state: dict[str, Any]) -> str:
    return " ".join(
        str(state.get(key) or "")
        for key in ("user_verdict_evidence", "reason", "last_stage")
    ).casefold()


def classify_user_return(state: dict[str, Any]) -> dict[str, str] | None:
    """Classify an explicit user rejection separately from the model review verdict."""

    if state.get("user_verdict") != "rejected":
        return None
    evidence = _user_evidence_text(state)
    rules = (
        ("REQ", "goal", ("目标", "需求", "方案", "故事", "改动不全", "不符合")),
        ("REF", "identity", ("参考", "身份", "角色", "人物对应", "用错了")),
        ("SPEC", "topology", ("结构", "几何", "连接", "挂点", "挂坠", "铰接", "开合", "穿模", "位置", "座位", "碗", "背包方式")),
        ("MODEL", "visual", ("模型", "画面", "生图", "多了个", "少了", "错误了")),
        ("REVIEW", "review-target", ("审核", "验收", "ai 同意", "像素")),
    )
    for layer, category, tokens in rules:
        if any(token.casefold() in evidence for token in tokens):
            return {"layer": layer, "category": category, "evidence": evidence[:600]}
    return {"layer": "REVIEW", "category": "other", "evidence": evidence[:600]}


def classify_task_type(task: dict[str, Any] | None) -> str:
    if not isinstance(task, dict):
        return "unknown"
    design_spec = task.get("design_spec")
    deliverable = " ".join(
        str(value or "")
        for value in (
            task.get("deliverable"),
            design_spec.get("deliverable") if isinstance(design_spec, dict) else None,
            task.get("logical_task_id"),
        )
    ).casefold()
    if any(token in deliverable for token in ("四格", "四分镜", "2×2", "2x2", "comic")):
        return "comic-page"
    if any(token in deliverable for token in ("三视图", "设计页", "产品", "asset-sheet")):
        return "asset-sheet"
    if "edit" in str(task.get("mode") or "").casefold():
        return "edit"
    return "other"


def task_quality_bar(task: dict[str, Any] | None) -> str:
    if not isinstance(task, dict):
        return DEFAULT_QUALITY_BAR
    package = task.get("prompt_package")
    value = task.get("quality_bar")
    if value is None and isinstance(package, dict):
        value = package.get("quality_bar")
    return value if isinstance(value, str) and value in QUALITY_BAR_VALUES else DEFAULT_QUALITY_BAR


def task_workflow_id(task: dict[str, Any] | None) -> str | None:
    if not isinstance(task, dict):
        return None
    package = task.get("prompt_package")
    value = task.get("workflow_id")
    if value is None and isinstance(package, dict):
        value = package.get("workflow_id")
    return value if isinstance(value, str) and value else None


def hard_check_ids_for_task(
    task: dict[str, Any] | None,
    failed_check_ids: Iterable[str],
) -> set[str]:
    failed_ids = {str(value) for value in failed_check_ids}
    package = task.get("prompt_package") if isinstance(task, dict) else None
    checks = package.get("binary_checks") if isinstance(package, dict) else None
    if not isinstance(checks, list):
        return failed_ids
    if task_quality_bar(task) == "strict":
        return failed_ids
    by_id = {
        str(item.get("id")): item
        for item in checks
        if isinstance(item, dict) and item.get("id")
    }
    return {
        check_id
        for check_id in failed_ids
        if by_id.get(check_id, {}).get("severity") != "soft"
    }


def relation_categories(
    task: dict[str, Any] | None,
    state: dict[str, Any],
    review: dict[str, Any] | None,
) -> list[str]:
    parts: list[str] = [_user_evidence_text(state)]
    if isinstance(review, dict):
        parts.extend(
            str(item.get(key) or "")
            for item in review.get("results", [])
            if isinstance(item, dict)
            for key in ("check_id", "visible_evidence")
        )
    if isinstance(task, dict):
        package = task.get("prompt_package")
        if isinstance(package, dict):
            parts.extend(
                str(item.get(key) or "")
                for item in package.get("binary_checks", [])
                if isinstance(item, dict)
                for key in ("id", "question", "pass_condition")
            )
    text = " ".join(parts).casefold()
    tokens = {
        "identity": ("身份", "人物", "角色", "对应", "同一人", "identity", "character"),
        "text": ("文字", "中文", "台词", "字幕", "caption", "text"),
        "topology": ("结构", "连接", "挂点", "铰接", "开合", "内部", "穿模", "拓扑", "geometry", "topology"),
        "relationship": ("指向", "动作", "承重", "归属", "碗", "座位", "肩带", "relationship", "action"),
        "layout": ("分镜", "四格", "版式", "边界", "panel", "layout"),
    }
    matched = [category for category in RELATION_CATEGORIES if category != "other" and any(token in text for token in tokens[category])]
    return matched or ["other"]


def classify_failure(
    state: dict[str, Any],
    audit_events: Iterable[dict[str, Any]] = (),
    review: dict[str, Any] | None = None,
    evidence_issues: Iterable[str] = (),
    *,
    task: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    """Return the first evidence-backed failure family, or None for success."""

    if state.get("state") == "RECONCILIATION_REQUIRED" or state.get("conflicts"):
        return {"family": "REVIEW", "reason": "状态或投影存在冲突，证据不能继续外发。"}

    events = list(audit_events)
    api_failures = [
        event
        for event in events
        if event.get("http_response_received") is False
        or (isinstance(event.get("status_code"), int) and event["status_code"] >= 400)
        or event.get("outcome") in {
            "invalid-json-response",
            "invalid-data-shape",
            "missing-result-url",
            "redirect-rejected",
            "transport-error",
        }
    ]
    if api_failures:
        return {
            "family": "API",
            "reason": f"请求审计中有 {len(api_failures)} 条传输或协议失败事件。",
        }

    issues = [str(issue) for issue in evidence_issues if str(issue)]
    if issues:
        return {
            "family": "REVIEW",
            "reason": "流程证据不完整：" + ", ".join(dict.fromkeys(issues)),
        }

    if review is not None:
        results = review.get("results")
        if isinstance(results, list):
            failed_checks = [
                str(item.get("check_id") or "unknown")
                for item in results
                if isinstance(item, dict) and item.get("result") not in {"pass", "passed"}
            ]
            hard_failures = hard_check_ids_for_task(task, failed_checks)
            if hard_failures:
                return {
                    "family": "MODEL",
                    "reason": "模型原图存在硬验收失败：" + ", ".join(sorted(hard_failures)),
                }
        if review.get("verdict") == "blocked":
            return {"family": "REVIEW", "reason": "独立像素审核被阻断，但没有可归因的像素失败项。"}

    user_return = classify_user_return(state)
    if user_return is not None:
        if user_return["layer"] == "REQ":
            return {"family": "REQ", "reason": "用户退回证据指向目标、需求或方案不一致。"}
        if user_return["layer"] in FAILURE_FAMILIES:
            return {
                "family": user_return["layer"],
                "reason": f"用户退回证据归因于 {user_return['layer']} 层。",
            }
        return {"family": "REVIEW", "reason": "用户已退回，但现有证据未指向具体需求层。"}

    if state.get("state") == "GENERATED" and state.get("model_review_verdict") == "not_run":
        return {"family": "REVIEW", "reason": "已取得模型原图，但尚未完成独立像素审核。"}
    return None


def summarize_task(root: Path, state_path: Path) -> dict[str, Any]:
    state = load_json(state_path)
    task, audit_events, evidence_issues = related_task_and_audit(root, state)
    review, review_issues = related_review(root, state)
    evidence_issues.extend(review_issues)
    review_results = review.get("results") if isinstance(review, dict) else []
    if not isinstance(review_results, list):
        evidence_issues.append("review-results-missing-or-invalid")
        review_results = []
    review_required = state.get("state") in {"GENERATED", "REVIEWED", "CLOSED"} or state.get(
        "model_review_verdict"
    ) in {"passed", "blocked"}
    if review_required and isinstance(review_results, list) and not review_results:
        evidence_issues.append("review-results-empty")
    if review_required and review is not None:
        review_verdict = review.get("verdict")
        state_verdict = state.get("model_review_verdict")
        if review_verdict not in {"passed", "blocked"}:
            evidence_issues.append("review-verdict-missing-or-invalid")
        elif state_verdict in {"passed", "blocked"} and review_verdict != state_verdict:
            evidence_issues.append("review-verdict-conflict")
    failed_checks = [
        str(item.get("check_id") or "unknown")
        for item in review_results
        if isinstance(item, dict) and item.get("result") not in {"pass", "passed"}
    ]
    hard_failed_checks = sorted(hard_check_ids_for_task(task, failed_checks))
    soft_issue_ids = sorted(set(failed_checks) - set(hard_failed_checks))
    output_path = state.get("projections", {}).get("output_path") if isinstance(state.get("projections"), dict) else None
    output_file = resolve_project_path(root, output_path)
    model_state_delivered = state.get("state") in {"GENERATED", "REVIEWED", "CLOSED"}
    if model_state_delivered and (output_file is None or not output_file.is_file()):
        evidence_issues.append("model-output-not-found")
    pixel_review_passed = (
        review_required
        and review is not None
        and bool(review_results)
        and state.get("model_review_verdict") == "passed"
        and not hard_failed_checks
        and not evidence_issues
    )
    user_return = classify_user_return(state)
    outcome = {
        "state_file": relative_path(root, state_path),
        "logical_task_id": state.get("binding", {}).get("logical_task_id"),
        "prompt_version": state.get("binding", {}).get("prompt_version"),
        "workflow_id": task_workflow_id(task),
        "quality_bar": task_quality_bar(task),
        "execution_state": state.get("state"),
        "model_review_verdict": state.get("model_review_verdict"),
        "user_verdict": state.get("user_verdict"),
        "task_type": classify_task_type(task),
        "attempts_completed": state.get("attempts_completed"),
        "output_path": output_path,
        "evidence_issues": list(dict.fromkeys(evidence_issues)),
        "request_events": len(audit_events),
        "http_response_events": sum(1 for event in audit_events if event.get("http_response_received") is True),
        "result_url_events": sum(1 for event in audit_events if event.get("outcome") == "result-url-received"),
        "failed_check_ids": failed_checks,
        "hard_failed_check_ids": hard_failed_checks,
        "soft_issue_ids": soft_issue_ids,
        "model_original_delivered": model_state_delivered and output_file is not None and output_file.is_file(),
        "pixel_review_passed": pixel_review_passed,
        "user_accepted": state.get("user_verdict") == "accepted",
        "user_return_attribution": user_return,
        "relation_categories": relation_categories(task, state, review),
        "ai_passed_user_rejected": pixel_review_passed and state.get("user_verdict") == "rejected",
        "failure_attribution": classify_failure(
            state,
            audit_events,
            review,
            evidence_issues,
            task=task,
        ),
    }
    if task is not None:
        outcome["provider_id"] = task.get("provider_id", "ai-pai-build-42")
        outcome["model"] = task.get("model")
    return outcome


def discover_state_paths(root: Path, explicit: list[Path], include_history: bool) -> list[Path]:
    if explicit:
        return [path.resolve() for path in explicit]
    candidates = [
        path
        for path in root.rglob("执行状态_v*.json")
        if STATE_NAME_RE.fullmatch(path.name) and not is_excluded_state(root, path)
    ]
    if include_history:
        return sorted(candidates)
    latest: dict[str, tuple[int, Path]] = {}
    for path in candidates:
        try:
            state = load_json(path)
        except EvaluationError:
            continue
        binding = state.get("binding")
        logical_task_id = str(binding.get("logical_task_id") or path.as_posix()) if isinstance(binding, dict) else path.as_posix()
        stream = task_stream_id(logical_task_id)
        match = re.search(r"v([0-9]{3,})", path.stem)
        version = int(match.group(1)) if match else -1
        current = latest.get(stream)
        if current is None or (version, path.as_posix()) > (current[0], current[1].as_posix()):
            latest[stream] = (version, path)
    return sorted(path for _, path in latest.values())


def evaluate(root: Path, state_paths: list[Path], *, include_history: bool = False) -> dict[str, Any]:
    paths = discover_state_paths(root, state_paths, include_history)
    tasks = [summarize_task(root, path) for path in paths if path.is_file()]
    failure_counts = {family: 0 for family in FAILURE_FAMILIES}
    by_task_type: dict[str, dict[str, int]] = defaultdict(lambda: {"tasks": 0, "user_accepted": 0, "user_rejected": 0, "ai_passed_user_rejected": 0})
    relation_counts = {category: 0 for category in RELATION_CATEGORIES}
    failure_relation_counts = {category: 0 for category in RELATION_CATEGORIES}
    user_return_layers = {layer: 0 for layer in FAILURE_FAMILIES}
    for task in tasks:
        attribution = task.get("failure_attribution")
        if isinstance(attribution, dict) and attribution.get("family") in failure_counts:
            failure_counts[str(attribution["family"])] += 1
        task_type = str(task.get("task_type") or "unknown")
        bucket = by_task_type[task_type]
        bucket["tasks"] += 1
        bucket["user_accepted"] += int(bool(task.get("user_accepted")))
        bucket["user_rejected"] += int(task.get("user_verdict") == "rejected")
        bucket["ai_passed_user_rejected"] += int(bool(task.get("ai_passed_user_rejected")))
        for category in task.get("relation_categories", []):
            if category in relation_counts:
                relation_counts[category] += 1
                if isinstance(attribution, dict):
                    failure_relation_counts[category] += 1
        user_return = task.get("user_return_attribution")
        if isinstance(user_return, dict) and user_return.get("layer") in user_return_layers:
            user_return_layers[str(user_return["layer"])] += 1
    decided = sum(1 for task in tasks if task.get("user_verdict") in {"accepted", "rejected"})
    accepted = sum(bool(task.get("user_accepted")) for task in tasks)
    delivered = sum(bool(task.get("model_original_delivered")) for task in tasks)
    hard_failures = sum(
        1
        for task in tasks
        if isinstance(task.get("failure_attribution"), dict)
        and task["failure_attribution"].get("family") in {"REQ", "SPEC", "REF", "MODEL"}
    )
    return {
        "schema": EVALUATION_SCHEMA,
        "generated_at": now_iso(),
        "scope": {
            "root": relative_path(root, root),
            "include_history": include_history,
            "state_count": len(tasks),
        },
        "summary": {
            "model_original_delivered": sum(bool(task["model_original_delivered"]) for task in tasks),
            "pixel_review_passed": sum(bool(task["pixel_review_passed"]) for task in tasks),
            "user_accepted": sum(bool(task["user_accepted"]) for task in tasks),
            "failure_counts": failure_counts,
            "user_acceptance_rate": (accepted / decided) if decided else None,
            "user_decision_count": decided,
            "hard_error_rate": (hard_failures / delivered) if delivered else None,
            "hard_error_denominator": delivered,
            "ai_passed_user_rejected": sum(bool(task.get("ai_passed_user_rejected")) for task in tasks),
            "by_task_type": dict(sorted(by_task_type.items())),
            "relation_category_counts": relation_counts,
            "failure_relation_category_counts": failure_relation_counts,
            "user_return_layers": user_return_layers,
        },
        "metric_definitions": {
            "user_acceptance_rate": "已明确用户接受数 / 已明确用户接受或退回数；未裁决任务不进入分母。",
            "hard_error_rate": "REQ/SPEC/REF/MODEL 归因任务数 / 已交付模型原图任务数；API 与未完成审核不混入。",
            "ai_passed_user_rejected": "独立像素审核通过但用户明确退回的假通过数量。",
            "failure_relation_category_counts": "带有失败归因的任务按其目标/审核文本中命中的关系类别计数；一个任务可属于多个类别。",
        },
        "tasks": tasks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--state", type=Path, action="append", default=[])
    parser.add_argument("--include-history", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        root = args.root.resolve()
        output = args.output.resolve()
        output.relative_to(root)
        explicit_states = []
        for raw in args.state:
            path = raw if raw.is_absolute() else root / raw
            path = path.resolve()
            path.relative_to(root)
            explicit_states.append(path)
        report = evaluate(root, explicit_states, include_history=args.include_history)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
        print(json.dumps({"status": "ok", "output": relative_path(root, output)}, ensure_ascii=False))
        return 0
    except (EvaluationError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
