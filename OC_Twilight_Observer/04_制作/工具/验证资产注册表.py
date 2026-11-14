#!/usr/bin/env python3
"""Deterministically validate prop and location registries and their backlinks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import VisualStatusError, resolve_project_root  # noqa: E402


APPROVED_DIR_NAMES = {"用户同意"}
STATUS_DIRS = ("AI同意", "用户同意", "拒绝")
FORBIDDEN_STATUS_DIRS = ("候选", "candidates", "已批准", "已拒绝", "approved", "rejected")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
PROP_DIRS = ("提示词", "审核", "清单", "源图", "主图", "单视图")
LOCATION_DIRS = ("提示词", "审核", "清单", "源图", "场景板", "透明层", "单机位")


def load_json(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"registry root must be an object: {path}")
    return data


def resolve_project_path(project_root: Path, raw: str) -> Path:
    path = (project_root / raw).resolve()
    try:
        path.relative_to(project_root)
    except ValueError as exc:
        raise ValueError(f"path escapes project root: {raw}") from exc
    return path


def validate_status_container(
    folder: Path,
    asset_id: str,
    container_name: str,
    errors: list[str],
) -> None:
    """Require all three buckets once a container is used, and reject loose images."""

    container = folder / container_name
    status_dirs = [container / status_dir for status_dir in STATUS_DIRS if (container / status_dir).is_dir()]
    for path in container.rglob("*") if container.is_dir() else ():
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        relative_parts = path.relative_to(container).parts
        if not any(part in STATUS_DIRS for part in relative_parts):
            errors.append(f"{asset_id}: image is outside a status directory: {path}")
    for status_dir in FORBIDDEN_STATUS_DIRS:
        if (container / status_dir).exists():
            errors.append(
                f"{asset_id}: forbidden legacy status directory {container_name}/{status_dir}"
            )
    if not status_dirs:
        return
    for status_dir in STATUS_DIRS:
        if not (container / status_dir).is_dir():
            errors.append(f"{asset_id}: missing status directory {container_name}/{status_dir}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Twilight visual-asset registries.")
    parser.add_argument("--project-root", required=True, type=Path)
    args = parser.parse_args()

    try:
        root = resolve_project_root(args.project_root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return 1
    prop_registry_path = root / "03_资产/物件/_注册表/物件注册表.json"
    location_registry_path = root / "03_资产/地点/_注册表/地点注册表.json"
    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    try:
        props = load_json(prop_registry_path)
        locations = load_json(location_registry_path)
    except ValueError as exc:
        print(json.dumps({"status": "fail", "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return 1

    allowed_statuses = props.get("allowed_statuses", [])
    if not isinstance(allowed_statuses, list):
        errors.append("Prop_Registry allowed_statuses must be a list")
        allowed_statuses = []

    assets = props.get("assets", [])
    if not isinstance(assets, list):
        errors.append("Prop_Registry assets must be a list")
        assets = []
    for item in assets:
        if not isinstance(item, dict):
            errors.append("prop entry must be an object")
            continue
        asset_id = item.get("id")
        folder_raw = item.get("folder")
        status = item.get("status")
        if not isinstance(asset_id, str) or not asset_id:
            errors.append("prop entry missing id")
            continue
        if asset_id in seen_ids:
            errors.append(f"duplicate visual asset id: {asset_id}")
        seen_ids.add(asset_id)
        if status not in allowed_statuses:
            errors.append(f"{asset_id}: invalid status {status!r}")
        if not isinstance(folder_raw, str):
            errors.append(f"{asset_id}: folder must be a string")
            continue
        try:
            folder = resolve_project_path(root, folder_raw)
        except ValueError as exc:
            errors.append(f"{asset_id}: {exc}")
            continue
        if not folder.is_dir():
            errors.append(f"{asset_id}: folder does not exist: {folder}")
            continue
        for required in ("资产卡.md", "使用记录.md"):
            if not (folder / required).is_file():
                errors.append(f"{asset_id}: missing {required}")
        if status in {"deprecated", "provisional", "legacy-conflict"}:
            if approved_master := item.get("approved_master"):
                warnings.append(f"{asset_id}: non-current asset keeps approved_master={approved_master!r}")
            continue
        for required_dir in PROP_DIRS:
            if not (folder / required_dir).is_dir():
                errors.append(f"{asset_id}: missing directory {required_dir}")
        for container in ("源图", "主图", "单视图"):
            validate_status_container(folder, asset_id, container, errors)
        approved_master = item.get("approved_master")
        if status == "approved":
            if not isinstance(approved_master, str):
                errors.append(f"{asset_id}: approved status requires approved_master")
            else:
                master = resolve_project_path(root, approved_master)
                if not master.is_file() or not (
                    APPROVED_DIR_NAMES & {part.lower() for part in master.parts}
                ):
                    errors.append(f"{asset_id}: approved_master must exist under 用户同意")
        elif approved_master is not None:
            warnings.append(f"{asset_id}: non-approved asset has approved_master value")

    location_items = locations.get("locations", [])
    if not isinstance(location_items, list):
        errors.append("Location_Registry locations must be a list")
        location_items = []
    for item in location_items:
        if not isinstance(item, dict):
            errors.append("location entry must be an object")
            continue
        asset_id = item.get("id")
        folder_raw = item.get("folder")
        if not isinstance(asset_id, str) or not asset_id:
            errors.append("location entry missing id")
            continue
        if asset_id in seen_ids:
            errors.append(f"duplicate visual asset id: {asset_id}")
        seen_ids.add(asset_id)
        if not isinstance(folder_raw, str):
            errors.append(f"{asset_id}: folder must be a string")
            continue
        folder = resolve_project_path(root, folder_raw)
        if not folder.is_dir():
            errors.append(f"{asset_id}: folder does not exist: {folder}")
            continue
        for required in ("地点卡.md", "空间圣经.md", "使用记录.md"):
            if not (folder / required).is_file():
                errors.append(f"{asset_id}: missing {required}")
        for required_dir in LOCATION_DIRS:
            if not (folder / required_dir).is_dir():
                errors.append(f"{asset_id}: missing directory {required_dir}")
        for container in ("源图", "场景板", "透明层", "单机位"):
            validate_status_container(folder, asset_id, container, errors)

    result = {
        "status": "pass" if not errors else "fail",
        "project_root": str(root),
        "prop_count": len(assets),
        "location_count": len(location_items),
        "warnings": warnings,
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
