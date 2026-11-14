#!/usr/bin/env python3
"""Check visual-asset dependency hashes without silently accepting changes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    ACCEPTED_STATUSES,
    DEPENDENCY_STATES,
    VisualStatusError,
    classify_path,
    load_registry,
    now_iso,
    project_relative,
    resolve_project_root,
    resolve_project_path,
    save_registry,
    sha256_file,
    validate_registry,
)


def inspect_dependencies(root: Path, item: dict[str, Any]) -> dict[str, Any]:
    state = item.get("dependency_state", "unknown")
    dependencies = item.get("dependencies", [])
    result: dict[str, Any] = {
        "path": item.get("path"),
        "status": item.get("status"),
        "declared_state": state,
        "observed_state": state,
        "dependency_count": len(dependencies) if isinstance(dependencies, list) else 0,
        "issues": [],
    }
    if state not in DEPENDENCY_STATES:
        result["observed_state"] = "needs_recheck"
        result["issues"].append(f"非法 dependency_state={state!r}")
        return result
    if state in {"unknown", "untracked"}:
        result["issues"].append("历史记录没有完整依赖清单，禁止当作新任务输入。")
        return result
    if not isinstance(dependencies, list):
        result["observed_state"] = "needs_recheck"
        result["issues"].append("dependencies 不是数组。")
        return result
    for index, dependency in enumerate(dependencies):
        if not isinstance(dependency, dict):
            result["observed_state"] = "needs_recheck"
            result["issues"].append(f"dependency[{index}] 不是对象。")
            continue
        raw_path = dependency.get("path")
        expected = str(dependency.get("sha256") or "").upper()
        try:
            path = resolve_project_path(root, raw_path, must_exist=True)
        except VisualStatusError as exc:
            result["observed_state"] = "needs_recheck"
            result["issues"].append(str(exc))
            continue
        classification = classify_path(path)
        if classification and classification.startswith("legacy:"):
            result["observed_state"] = "needs_recheck"
            result["issues"].append(f"依赖仍位于旧状态目录：{project_relative(root, path)}")
            continue
        if classification == "rejected":
            result["observed_state"] = "needs_recheck"
            result["issues"].append(f"依赖指向拒绝图片：{project_relative(root, path)}")
            continue
        actual = sha256_file(path)
        if expected != actual:
            result["observed_state"] = "needs_recheck"
            result["issues"].append(
                f"依赖哈希变化：{project_relative(root, path)}，登记={expected or '<空>'}，当前={actual}。"
            )
    if result["observed_state"] == "current" and result["issues"]:
        result["observed_state"] = "needs_recheck"
    return result


def refresh_dependency_states(
    registry: dict[str, Any],
    dependency_results: list[dict[str, Any]],
    checked_at: str,
) -> list[dict[str, Any]]:
    """Project observed dependency failures and return an auditable change list."""

    changes: list[dict[str, Any]] = []
    result_index = 0
    for item in registry["assets"]:
        if not isinstance(item, dict):
            continue
        result = dependency_results[result_index]
        result_index += 1
        observed = result["observed_state"]
        declared = item.get("dependency_state", "unknown")
        if observed == "needs_recheck" and declared != observed:
            item["dependency_state"] = observed
            changes.append(
                {
                    "path": item.get("path"),
                    "from": declared,
                    "to": observed,
                    "issues": list(result["issues"]),
                }
            )
        item["dependency_last_checked_at"] = checked_at
        item["dependency_observed_state"] = observed
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument(
        "--refresh-states",
        action="store_true",
        help="只把已发现的 current/非法状态标为 needs_recheck，不替换旧哈希",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="历史未知、过期或注册表错误均以失败退出",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="健康检查报告路径，默认写入视觉生产协议目录",
    )
    args = parser.parse_args()
    try:
        root = resolve_project_root(args.project_root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return 1
    try:
        registry = load_registry(root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return 1

    checked_at = now_iso()
    dependency_results = [
        inspect_dependencies(root, item)
        for item in registry["assets"]
        if isinstance(item, dict)
    ]
    state_change_details: list[dict[str, Any]] = []
    if args.refresh_states:
        state_change_details = refresh_dependency_states(registry, dependency_results, checked_at)
        if state_change_details or dependency_results:
            save_registry(root, registry)
    registry_errors, registry_warnings = validate_registry(root, strict_dependencies=False)
    accepted_blocked = [
        result
        for result in dependency_results
        if result["status"] in ACCEPTED_STATUSES and result["observed_state"] != "current"
    ]
    errors = list(registry_errors)
    if args.strict:
        errors.extend(
            f"{item['path']}: {item['issues'][0] if item['issues'] else item['observed_state']}"
            for item in accepted_blocked
        )
    counts: dict[str, int] = {}
    for result in dependency_results:
        state = str(result["observed_state"])
        counts[state] = counts.get(state, 0) + 1
    output = {
        "status": "pass" if not errors else "fail",
        "project_root": str(root),
        "registry_path": str(root / "04_制作/协议/视觉生产/视觉状态注册表.json"),
        "checked_at": checked_at,
        "refresh_states": args.refresh_states,
        "state_changes": len(state_change_details),
        "state_change_details": state_change_details,
        "dependency_counts": counts,
        "accepted_blocked_count": len(accepted_blocked),
        "accepted_blocked": accepted_blocked[:50],
        "warnings": registry_warnings,
        "errors": errors,
    }
    report_path = args.report or (root / "04_制作/协议/视觉生产/依赖健康检查报告.json")
    report_path = resolve_project_path(root, str(report_path))
    output["report_path"] = project_relative(root, report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
