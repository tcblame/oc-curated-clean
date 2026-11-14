#!/usr/bin/env python3
"""Validate the three-level visual status registry and active references."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    IMAGE_SUFFIXES,
    LEGACY_DIR_TO_STATUS,
    STATUS_TO_DIR,
    VisualStatusError,
    assert_usable_reference,
    classify_path,
    iter_status_images,
    project_relative,
    resolve_project_root,
    resolve_project_path,
    validate_registry,
)
from 视觉执行状态 import (  # noqa: E402
    ExecutionStateError,
    derive_execution_state_path,
    load_state,
    ready_state_issue,
)


TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".py", ".ps1", ".yml", ".yaml", ".toml"}
EXCLUDED_PARTS = {".git", ".venv", "__pycache__", "模板"}
EXCLUDED_FILES = {
    "验证视觉状态.py",
    "迁移视觉状态.py",
    "视觉状态.py",
    "视觉状态迁移报告.json",
}
REFERENCE_KEYS = {
    "reference_images",
    "input_images",
    "reference_roles",
    "carrier_artifacts",
    "application_carrier",
    "approved_master",
}
MODEL_INPUT_KEYS = REFERENCE_KEYS
FAILURE_EVIDENCE_KEYS = {
    "current_evidence",
    "failure_evidence",
    "review_evidence",
    "evidence_images",
}
TASK_RECORD_SCHEMA = "twilight.aipai-image-task/v1"
TASK_RECORD_PREFIX = "AI-PAI任务"
HISTORICAL_PREFLIGHT_STATES = {
    "DESIGN",
    "GENERATED",
    "REVIEWED",
    "CLOSED",
    "RECONCILIATION_REQUIRED",
}


def iter_project_files(root: Path, suffixes: set[str]):
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        if any(part in EXCLUDED_PARTS for part in path.relative_to(root).parts):
            continue
        if path.name in EXCLUDED_FILES:
            continue
        yield path


def scan_legacy_paths(root: Path) -> list[str]:
    findings: list[str] = []
    for path in root.rglob("*"):
        if path.is_dir() and path.name in LEGACY_DIR_TO_STATUS:
            findings.append(f"旧状态目录仍存在：{project_relative(root, path)}")
    for path in iter_project_files(root, TEXT_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        legacy_tokens = tuple(
            token
            for name in LEGACY_DIR_TO_STATUS
            for token in (f"/{name}/", f"\\{name}\\")
        )
        if any(token in text for token in legacy_tokens):
            findings.append(f"文本仍引用旧状态路径：{project_relative(root, path)}")
    return findings


def classify_task_record(
    root: Path, source: Path, value: object
) -> tuple[str, str | None]:
    """Distinguish an active task from a task file kept as historical evidence.

    A task JSON can keep old model inputs for reproducibility. Those paths must
    not be treated as today's model inputs after the source asset or dependency
    baseline has changed. Only a task whose preflight explicitly says
    READY + YES is active.
    """

    if (
        not source.name.startswith(TASK_RECORD_PREFIX)
        or not isinstance(value, dict)
        or value.get("schema") != TASK_RECORD_SCHEMA
    ):
        return "regular", None

    raw_preflight = value.get("preflight_file")
    if not isinstance(raw_preflight, str) or not raw_preflight.strip():
        return "invalid", "AI-PAI 任务缺少 preflight_file，无法确认是否为当前输入"
    try:
        preflight = resolve_project_path(root, raw_preflight, must_exist=True)
        text = preflight.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError, VisualStatusError) as exc:
        return "invalid", f"AI-PAI 任务预检不可读：{raw_preflight}：{exc}"

    state_match = re.search(r"^EXECUTION_STATE:\s*([^\r\n]+)", text, re.MULTILINE)
    allowed_match = re.search(r"^MODEL_CALL_ALLOWED:\s*([^\r\n]+)", text, re.MULTILINE)
    state = state_match.group(1).strip() if state_match else ""
    allowed = allowed_match.group(1).strip() if allowed_match else ""
    if state == "READY" and allowed == "YES":
        try:
            state_path = derive_execution_state_path(preflight, value.get("prompt_version"))
            canonical_state = load_state(state_path)
        except ExecutionStateError as exc:
            return "invalid", f"READY/YES 缺少有效的唯一执行状态：{exc}"
        if canonical_state.get("state") != "READY" or canonical_state.get("model_call_allowed") is not True:
            return "invalid", "预检写为 READY/YES，但唯一执行状态没有开放模型调用"
        current_task = dict(value)
        current_task["task_path"] = source.resolve()
        current_task["preflight_file"] = preflight.resolve()
        issue = ready_state_issue(root, current_task, canonical_state)
        if issue:
            return "historical", None
        return "active", None
    if allowed == "NO" and state in HISTORICAL_PREFLIGHT_STATES:
        return "historical", None
    return (
        "invalid",
        f"AI-PAI 任务预检状态不能作为当前输入：EXECUTION_STATE={state or '<缺失>'}，"
        f"MODEL_CALL_ALLOWED={allowed or '<缺失>'}",
    )


def task_record_counts(root: Path) -> dict[str, int]:
    counts = {"active": 0, "historical": 0, "invalid": 0}
    for source in iter_project_files(root, {".json"}):
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        mode, _ = classify_task_record(root, source, value)
        if mode in counts:
            counts[mode] += 1
    return counts


def scan_json_references(root: Path) -> list[str]:
    findings: list[str] = []

    def visit(value: object, key: str | None, source: Path) -> None:
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                visit(child_value, str(child_key), source)
            return
        if isinstance(value, list):
            for child in value:
                visit(child, key, source)
            return
        if not isinstance(value, str) or key not in (REFERENCE_KEYS | FAILURE_EVIDENCE_KEYS):
            return
        if not any(value.lower().endswith(suffix) for suffix in IMAGE_SUFFIXES):
            return
        try:
            path = resolve_project_path(root, value, must_exist=True)
        except VisualStatusError as exc:
            findings.append(f"{project_relative(root, source)}::{key}: {exc}")
            return
        classification = classify_path(path)
        if classification and classification.startswith("legacy:"):
            findings.append(f"{project_relative(root, source)}::{key}: 仍引用旧状态目录 {value}")
        elif classification == "rejected" and key not in FAILURE_EVIDENCE_KEYS:
            findings.append(f"{project_relative(root, source)}::{key}: 模型输入禁止引用拒绝图片 {value}")
        elif key in MODEL_INPUT_KEYS and classification in {"ai_accepted", "user_accepted"}:
            try:
                assert_usable_reference(root, path, allow_unclassified=False)
            except VisualStatusError as exc:
                findings.append(f"{project_relative(root, source)}::{key}: {exc}")
        elif classification is None and "输入参考板" not in value and not value.startswith("临时文件/"):
            findings.append(f"{project_relative(root, source)}::{key}: 图片没有三态目录或临时载体 {value}")

    for source in iter_project_files(root, {".json"}):
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        task_mode, task_issue = classify_task_record(root, source, value)
        if task_issue:
            findings.append(f"{project_relative(root, source)}: {task_issue}")
        if task_mode == "historical":
            continue
        visit(value, None, source)
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--strict-dependencies", action="store_true")
    args = parser.parse_args()
    try:
        root = resolve_project_root(args.project_root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return 1
    errors: list[str] = []
    warnings: list[str] = []
    try:
        registry_errors, registry_warnings = validate_registry(
            root, strict_dependencies=args.strict_dependencies
        )
        errors.extend(registry_errors)
        warnings.extend(registry_warnings)
    except VisualStatusError as exc:
        errors.append(str(exc))
    errors.extend(scan_legacy_paths(root))
    errors.extend(scan_json_references(root))
    result = {
        "status": "pass" if not errors else "fail",
        "project_root": str(root),
        "status_dirs": STATUS_TO_DIR,
        "image_count": sum(1 for _ in iter_status_images(root)),
        "task_records": task_record_counts(root),
        "warnings": warnings,
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
