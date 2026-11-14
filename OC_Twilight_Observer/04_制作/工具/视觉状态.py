"""视觉资产三态协议的无第三方依赖实现。

状态是图片的生命周期，不是“看起来不错”的主观标签：
拒绝 -> AI同意 -> 用户同意。AI审核通过不能自动得到用户同意。
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


STATUS_SCHEMA = "twilight.visual-asset-status/v1"
REGISTRY_RELATIVE_PATH = "04_制作/协议/视觉生产/视觉状态注册表.json"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".py", ".ps1", ".yml", ".yaml", ".toml"}
STATUS_TO_DIR = {
    "rejected": "拒绝",
    "ai_accepted": "AI同意",
    "user_accepted": "用户同意",
}
DIR_TO_STATUS = {value: key for key, value in STATUS_TO_DIR.items()}
LEGACY_DIR_TO_STATUS = {
    "已拒绝": "rejected",
    "rejected": "rejected",
    "已批准": "ai_accepted",
    "approved": "ai_accepted",
}
ACCEPTED_STATUSES = {"ai_accepted", "user_accepted"}
DEPENDENCY_STATES = {"unknown", "untracked", "current", "needs_recheck"}
REVIEW_VERDICTS = {"not_run", "blocked", "passed", "user_rejected"}
USER_VERDICTS = {"pending", "not_provided", "accepted", "rejected", "mixed"}
STATUS_PARTS = set(STATUS_TO_DIR.values()) | set(LEGACY_DIR_TO_STATUS)
REFERENCE_TEXT_SUFFIXES = TEXT_SUFFIXES
CANONICAL_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class VisualStatusError(ValueError):
    """视觉状态或依赖登记不安全。"""


def resolve_project_root(raw: Path | str | None = None) -> Path:
    """Resolve the project root without depending on the caller's cwd."""

    raw_text = os.fspath(raw) if raw is not None else None
    supplied = Path(raw_text).expanduser() if raw_text is not None else CANONICAL_PROJECT_ROOT
    if raw_text is not None and "\\" in raw_text and os.name != "nt":
        supplied = Path(ntpath.normpath(raw_text).replace("\\", "/"))
    if supplied.is_absolute():
        candidates = [supplied.resolve()]
    else:
        candidates = [
            (Path.cwd() / supplied).resolve(),
            (CANONICAL_PROJECT_ROOT.parent / supplied).resolve(),
        ]
    unique_candidates = list(dict.fromkeys(candidates))
    for candidate in unique_candidates:
        if (candidate / "AGENTS.md").is_file() and (candidate / "04_制作").is_dir():
            return candidate
    attempted = "；".join(str(candidate) for candidate in unique_candidates)
    raise VisualStatusError(
        "project-root 不是寻常人间项目根目录（必须同时包含 AGENTS.md 和 04_制作/）："
        f"{attempted}"
    )


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def project_relative(root: Path, path: Path) -> str:
    root = root.resolve()
    path = path.resolve()
    try:
        return path.relative_to(root).as_posix()
    except ValueError as exc:
        raise VisualStatusError(f"路径不在项目内：{path}") from exc


def resolve_project_path(root: Path, raw: str, *, must_exist: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise VisualStatusError("项目路径不能为空。")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise VisualStatusError(f"路径越出项目目录：{raw}") from exc
    if must_exist and not candidate.is_file():
        raise VisualStatusError(f"文件不存在：{raw}")
    return candidate


def classify_path(path: Path) -> str | None:
    """返回路径中的状态；legacy 状态单独返回，便于阻断旧引用。"""

    for part in reversed(path.parts):
        if part in DIR_TO_STATUS:
            return DIR_TO_STATUS[part]
        if part in LEGACY_DIR_TO_STATUS:
            return f"legacy:{LEGACY_DIR_TO_STATUS[part]}"
    return None


def status_from_path(path: Path) -> str | None:
    classification = classify_path(path)
    if classification and classification.startswith("legacy:"):
        return classification.split(":", 1)[1]
    return classification


def registry_path(root: Path) -> Path:
    return root.resolve() / REGISTRY_RELATIVE_PATH


def load_registry(root: Path) -> dict[str, Any]:
    path = registry_path(root)
    if not path.is_file():
        raise VisualStatusError(f"视觉状态注册表不存在：{path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VisualStatusError(f"无法读取视觉状态注册表：{path}：{exc}") from exc
    if not isinstance(value, dict) or value.get("schema") != STATUS_SCHEMA:
        raise VisualStatusError(f"视觉状态注册表 schema 无效：{path}")
    if not isinstance(value.get("assets"), list):
        raise VisualStatusError("视觉状态注册表 assets 必须是数组。")
    return value


def save_registry(root: Path, registry: dict[str, Any]) -> None:
    path = registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )
    os.replace(temporary, path)


def registry_index(registry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in registry.get("assets", []):
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            result[item["path"]] = item
    return result


def dependency_records(root: Path, paths: Iterable[Path | str]) -> list[dict[str, str]]:
    """Create current dependency records without guessing undocumented inputs."""

    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_path in paths:
        path = raw_path if isinstance(raw_path, Path) else Path(raw_path)
        path = resolve_project_path(root, str(path), must_exist=True)
        relative = project_relative(root, path)
        if relative in seen:
            continue
        seen.add(relative)
        records.append({"path": relative, "sha256": sha256_file(path)})
    return records


def status_target_path(root: Path, source: Path, status: str, destination: Path | None = None) -> Path:
    if status not in STATUS_TO_DIR:
        raise VisualStatusError(f"无效视觉状态：{status}")
    source = source.resolve()
    if destination is not None:
        target = destination.resolve()
    else:
        parts = list(source.relative_to(root.resolve()).parts)
        state_index = next((index for index, part in enumerate(parts) if part in STATUS_PARTS), None)
        if state_index is None:
            raise VisualStatusError("未分类文件必须提供目标状态路径。")
        parts[state_index] = STATUS_TO_DIR[status]
        target = root.resolve().joinpath(*parts)
    if classify_path(target) != status:
        raise VisualStatusError(f"目标路径状态与目标参数不一致：{target} -> {status}")
    return target


def change_status_path(root: Path, source: Path, status: str) -> Path:
    """Return the same asset path with its status directory replaced."""

    return status_target_path(root, source, status)


def rewrite_path_references(root: Path, old: str, new: str, *, paths: Iterable[Path] | None = None) -> int:
    """Rewrite relative and absolute path spellings after a state move."""

    old_posix = old.replace("\\", "/")
    new_posix = new.replace("\\", "/")
    old_windows = old_posix.replace("/", "\\")
    new_windows = new_posix.replace("/", "\\")
    old_absolute = str((root.resolve() / Path(old_posix)).resolve())
    new_absolute = str((root.resolve() / Path(new_posix)).resolve())
    replacements = {
        old_posix: new_posix,
        old_windows: new_windows,
        old_absolute: new_absolute,
    }
    changed = 0
    for path in root.rglob("*") if paths is None else paths:
        if not path.is_file() or path.suffix.lower() not in REFERENCE_TEXT_SUFFIXES:
            continue
        relative_parts = path.relative_to(root).parts
        if any(part in {".git", ".venv", "__pycache__"} for part in relative_parts):
            continue
        if (
            path.name in {"视觉状态.py", "迁移视觉状态.py", "更新视觉状态.py", "视觉执行状态.py"}
            or path.name.startswith("执行状态_v")
            or path.name == "视觉执行事件.jsonl"
        ):
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        updated = text
        for source, target in replacements.items():
            updated = updated.replace(source, target)
        if updated != text:
            path.write_text(updated, encoding="utf-8", newline="")
            changed += 1
    return changed


def archive_asset(
    root: Path,
    source: Path,
    status: str,
    *,
    destination: Path | None = None,
    user_evidence: str | None = None,
    review_file: str | None = None,
    source_task: str | None = None,
    dependencies: Iterable[Path | str] = (),
    dependency_basis: str | None = None,
    reference_paths: Iterable[Path] | None = None,
) -> tuple[Path, int]:
    """Move an image into a status directory and upsert its registry record."""

    root = root.resolve()
    source = source.resolve()
    if not source.is_file():
        raise VisualStatusError(f"文件不存在：{source}")
    if status == "user_accepted" and not (user_evidence or "").strip():
        raise VisualStatusError("用户同意必须提供明确用户证据。")
    dependency_values = list(dependencies)
    prepared_dependencies = (
        dependency_records(root, dependency_values) if dependency_values else []
    )
    registry = load_registry(root)
    index = registry_index(registry)
    old_relative = project_relative(root, source)
    target = status_target_path(root, source, status, destination)
    new_relative = project_relative(root, target)
    item = index.pop(old_relative, None)
    if item is None:
        source_hash = sha256_file(source)
        hash_matches = [
            relative
            for relative, candidate in index.items()
            if candidate.get("image_sha256") == source_hash
        ]
        if len(hash_matches) == 1:
            item = index.pop(hash_matches[0])
    if item is None:
        item = index.get(new_relative, {})
    if target != source:
        if target.exists():
            raise VisualStatusError(f"目标已存在，拒绝覆盖：{target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        rewritten = rewrite_path_references(root, old_relative, new_relative, paths=reference_paths)
    else:
        rewritten = 0

    item["path"] = new_relative
    item["status"] = status

    # Directory state and the two verdicts are separate facts. A user can
    # reject an image after the independent AI pixel review passed, so moving
    # it to 拒绝/ must not erase that review result.
    previous_review = str(item.get("review_verdict") or "").strip()
    previous_user_verdict = str(item.get("user_verdict") or "").strip()
    if status == "rejected":
        if (user_evidence or "").strip():
            item["user_verdict"] = "rejected"
            item["user_evidence"] = user_evidence
            item["review_verdict"] = (
                previous_review if previous_review in REVIEW_VERDICTS else "user_rejected"
            )
        else:
            item["review_verdict"] = (
                previous_review if previous_review in REVIEW_VERDICTS else "blocked"
            )
            item["user_verdict"] = (
                "rejected" if previous_user_verdict == "rejected" else "pending"
            )
            item["user_evidence"] = item.get("user_evidence") if item["user_verdict"] == "rejected" else None
    elif status == "user_accepted":
        item["review_verdict"] = previous_review if previous_review in REVIEW_VERDICTS else "not_run"
        item["user_verdict"] = "accepted"
        item["user_evidence"] = user_evidence
    else:
        item["review_verdict"] = "passed"
        item["user_verdict"] = "pending"
        item["user_evidence"] = None
    if review_file is not None:
        item["review_file"] = review_file
    if source_task is not None:
        item["source_task"] = source_task
    if dependency_values:
        item["dependencies"] = prepared_dependencies
        item["dependency_state"] = "current"
    elif status == "rejected":
        item["dependencies"] = item.get("dependencies", [])
        item["dependency_state"] = "current"
    elif dependency_basis:
        item["dependency_basis"] = dependency_basis
        item["dependency_state"] = "current"
    else:
        item.setdefault("dependencies", [])
        item["dependency_state"] = item.get("dependency_state", "unknown")
    item["image_sha256"] = sha256_file(target)
    item["updated_at"] = now_iso()
    index[new_relative] = item
    registry["assets"] = sorted(index.values(), key=lambda value: str(value.get("path", "")))
    save_registry(root, registry)
    return target, rewritten


def dependency_errors(root: Path, item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    dependencies = item.get("dependencies", [])
    if not isinstance(dependencies, list):
        return [f"{item.get('path')}: dependencies 必须是数组"]
    for index, dependency in enumerate(dependencies):
        if not isinstance(dependency, dict):
            errors.append(f"{item.get('path')}: dependency[{index}] 不是对象")
            continue
        raw_path = dependency.get("path")
        expected = str(dependency.get("sha256") or "").upper()
        try:
            path = resolve_project_path(root, raw_path, must_exist=True)
        except VisualStatusError as exc:
            errors.append(f"{item.get('path')}: dependency[{index}] {exc}")
            continue
        classification = classify_path(path)
        if classification and classification.startswith("legacy:"):
            errors.append(
                f"{item.get('path')}: dependency[{index}] 仍位于旧状态目录：{project_relative(root, path)}"
            )
            continue
        if classification == "rejected":
            errors.append(
                f"{item.get('path')}: dependency[{index}] 指向拒绝图片：{project_relative(root, path)}"
            )
            continue
        actual = sha256_file(path)
        if expected != actual:
            errors.append(
                f"{item.get('path')}: 依赖已变化，需要重新审核：{project_relative(root, path)}"
            )
    return errors


def validate_registry(root: Path, *, strict_dependencies: bool = False) -> tuple[list[str], list[str]]:
    registry = load_registry(root)
    errors: list[str] = []
    warnings: list[str] = []
    index = registry_index(registry)
    if len(index) != len(registry["assets"]):
        errors.append("视觉状态注册表存在重复或无效 path。")
    for raw_item in registry["assets"]:
        if not isinstance(raw_item, dict):
            errors.append("视觉状态注册表条目必须是对象。")
            continue
        raw_path = raw_item.get("path")
        status = raw_item.get("status")
        if not isinstance(raw_path, str) or not raw_path:
            errors.append("视觉状态条目缺少 path。")
            continue
        try:
            path = resolve_project_path(root, raw_path, must_exist=True)
        except VisualStatusError as exc:
            errors.append(str(exc))
            continue
        canonical = project_relative(root, path)
        if canonical != raw_path:
            errors.append(f"{raw_path}: path 不是规范 POSIX 相对路径，应为 {canonical}")
        if status not in STATUS_TO_DIR:
            errors.append(f"{raw_path}: 无效 status={status!r}")
            continue
        path_status = classify_path(path)
        if path_status != status:
            errors.append(f"{raw_path}: 目录状态与登记不一致：{path_status} != {status}")
        expected_image_hash = str(raw_item.get("image_sha256") or "").upper()
        actual_image_hash = sha256_file(path)
        if expected_image_hash != actual_image_hash:
            errors.append(f"{raw_path}: 图片 SHA-256 与当前文件不一致。")
        review_verdict = raw_item.get("review_verdict")
        user_verdict = raw_item.get("user_verdict")
        if status == "rejected":
            if review_verdict not in {"blocked", "user_rejected"} and user_verdict != "rejected":
                errors.append(f"{raw_path}: 拒绝状态必须有 blocked 或 user_rejected 证据。")
        else:
            if review_verdict != "passed":
                errors.append(f"{raw_path}: 接受状态必须有 AI review_verdict=passed。")
            if status == "user_accepted":
                evidence = raw_item.get("user_evidence")
                if user_verdict != "accepted" or not isinstance(evidence, str) or not evidence.strip():
                    errors.append(f"{raw_path}: 用户同意必须记录明确用户证据。")
            elif user_verdict not in {None, "pending"}:
                warnings.append(f"{raw_path}: AI同意条目带有非 pending 用户结论。")
        dependency_state = raw_item.get("dependency_state", "unknown")
        if dependency_state in {"unknown", "untracked"}:
            message = f"{raw_path}: 依赖尚未完整登记，不能作为新任务输入。"
            (errors if strict_dependencies and status in ACCEPTED_STATUSES else warnings).append(message)
        if dependency_state == "needs_recheck":
            errors.append(f"{raw_path}: 依赖状态为 needs_recheck，不能继续引用。")
        errors.extend(dependency_errors(root, raw_item))

    actual_paths = {
        project_relative(root, path)
        for directory in root.rglob("*")
        if directory.is_dir() and directory.name in STATUS_TO_DIR.values()
        for path in directory.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    }
    missing = sorted(actual_paths - set(index))
    if missing:
        errors.extend(f"图片未登记：{path}" for path in missing)
    return errors, warnings


def assert_usable_reference(
    root: Path,
    path: Path,
    *,
    require_user_acceptance: bool = False,
    allow_unclassified: bool = True,
) -> str:
    """校验新任务输入，返回 accepted 或 staged。"""

    classification = classify_path(path)
    if classification and classification.startswith("legacy:"):
        raise VisualStatusError(f"输入仍使用旧状态目录，必须迁移：{path}")
    if classification == "rejected":
        raise VisualStatusError(f"输入指向拒绝图片：{path}")
    if classification is None:
        if allow_unclassified:
            return "staged"
        raise VisualStatusError(f"输入没有三态登记：{path}")
    registry = load_registry(root)
    item = registry_index(registry).get(project_relative(root, path))
    if item is None:
        raise VisualStatusError(f"输入图片未登记：{path}")
    status = item.get("status")
    if status not in ACCEPTED_STATUSES:
        raise VisualStatusError(f"输入图片状态不可用：{path} -> {status}")
    if require_user_acceptance and status != "user_accepted":
        raise VisualStatusError(f"本任务要求用户同意，但输入只有 AI同意：{path}")
    if item.get("dependency_state") != "current":
        raise VisualStatusError(f"输入图片依赖未验证或已过期：{path}")
    errors = dependency_errors(root, item)
    if errors:
        raise VisualStatusError(errors[0])
    expected = str(item.get("image_sha256") or "").upper()
    if expected != sha256_file(path):
        raise VisualStatusError(f"输入图片自身 SHA-256 已变化：{path}")
    return "accepted"


def assert_unclassified_output(root: Path, path: Path) -> None:
    classification = classify_path(path)
    if classification is not None:
        raise VisualStatusError(f"模型原图必须先写入未分类临时目录，不能直接写入状态目录：{path}")
    relative = project_relative(root, path)
    if not (relative.startswith("临时文件/") or relative.startswith("临时文件\\")):
        raise VisualStatusError(f"模型原图必须位于临时文件/ 下，审核后才能归档：{path}")


def iter_status_images(root: Path) -> Iterable[Path]:
    for base in root.rglob("*"):
        if not base.is_dir() or base.name not in STATUS_TO_DIR.values():
            continue
        for path in base.rglob("*"):
            if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
                yield path
