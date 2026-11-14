#!/usr/bin/env python3
"""Migrate legacy image folders to the three-level status protocol.

The migration is conservative: legacy 已批准 becomes AI同意, never 用户同意.
Run without --apply first. The apply operation moves files, rewrites textual
path references, repairs JSON hashes, and rebuilds the status registry.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    IMAGE_SUFFIXES,
    LEGACY_DIR_TO_STATUS,
    REGISTRY_RELATIVE_PATH,
    STATUS_TO_DIR,
    load_registry,
    now_iso,
    project_relative,
    registry_path,
    resolve_project_root,
    save_registry,
    sha256_file,
)


TEXT_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".py", ".ps1", ".yml", ".yaml", ".toml"}
EXCLUDED_PARTS = {".git", ".venv", "__pycache__"}
EXCLUDED_FILES = {"迁移视觉状态.py", "视觉状态.py"}
HASH_PATH_PAIRS = (
    ("prompt_file", "prompt_sha256"),
    ("preflight_file", "preflight_sha256"),
    ("retrieval_receipt_file", "retrieval_receipt_sha256"),
    ("approved_function_card_file", "approved_function_card_sha256"),
    ("prompt_package_file", "prompt_package_sha256"),
    ("memory_application_file", "memory_application_sha256"),
)


def iter_files(root: Path, suffixes: set[str]):
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        relative_parts = path.relative_to(root).parts
        if any(part in EXCLUDED_PARTS for part in relative_parts):
            continue
        if path.name in EXCLUDED_FILES:
            continue
        yield path


def replacement_path(root: Path, path: Path) -> Path | None:
    parts = list(path.relative_to(root).parts)
    changed = False
    for index, part in enumerate(parts):
        if part in LEGACY_DIR_TO_STATUS:
            status = LEGACY_DIR_TO_STATUS[part]
            parts[index] = STATUS_TO_DIR[status]
            changed = True
    return root.joinpath(*parts) if changed else None


def collect_moves(root: Path) -> list[tuple[Path, Path]]:
    moves: list[tuple[Path, Path]] = []
    # 旧状态目录里的 manifest/说明文件也必须迁移，否则“旧桶”仍会被继续写入。
    for path in iter_files(root, IMAGE_SUFFIXES | TEXT_SUFFIXES):
        target = replacement_path(root, path)
        if target is not None:
            moves.append((path, target))
    return sorted(moves, key=lambda pair: str(pair[0]))


def safe_json_load(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def update_artifact_hashes(value: object, root: Path) -> bool:
    changed = False
    if isinstance(value, dict):
        for key, child in list(value.items()):
            if key == "path" and isinstance(child, str):
                candidate = root / child
                if candidate.is_file() and isinstance(value.get("sha256"), str):
                    actual = sha256_file(candidate)
                    if value["sha256"].upper() != actual:
                        value["sha256"] = actual
                        changed = True
            if isinstance(child, str) and key == "image_prompt" and isinstance(value.get("image_prompt_sha256"), str):
                digest = hashlib.sha256(child.encode("utf-8")).hexdigest().upper()
                if value["image_prompt_sha256"].upper() != digest:
                    value["image_prompt_sha256"] = digest
                    changed = True
            if isinstance(child, (dict, list)) and update_artifact_hashes(child, root):
                changed = True
        for path_key, hash_key in HASH_PATH_PAIRS:
            raw_path = value.get(path_key)
            if isinstance(raw_path, str):
                candidate = root / raw_path
                if candidate.is_file() and isinstance(value.get(hash_key), str):
                    actual = sha256_file(candidate)
                    if value[hash_key].upper() != actual:
                        value[hash_key] = actual
                        changed = True
            elif path_key == "reference_images" and isinstance(raw_path, list) and isinstance(value.get("reference_sha256"), list):
                hashes = [sha256_file(root / item) for item in raw_path if isinstance(item, str) and (root / item).is_file()]
                if len(hashes) == len(raw_path) and value["reference_sha256"] != hashes:
                    value["reference_sha256"] = hashes
                    changed = True
        if isinstance(value.get("reference_images"), list) and isinstance(value.get("reference_sha256"), list):
            hashes = [sha256_file(root / item) for item in value["reference_images"] if isinstance(item, str) and (root / item).is_file()]
            if len(hashes) == len(value["reference_images"]) and value["reference_sha256"] != hashes:
                value["reference_sha256"] = hashes
                changed = True
    elif isinstance(value, list):
        for child in value:
            if update_artifact_hashes(child, root):
                changed = True
    return changed


def repair_json_hashes(root: Path) -> int:
    changed_files = 0
    json_paths = list(iter_files(root, {".json"}))
    for _ in range(6):
        pass_changed = False
        for path in json_paths:
            value = safe_json_load(path)
            if value is None:
                continue
            if not update_artifact_hashes(value, root):
                continue
            path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
            changed_files += 1
            pass_changed = True
        if not pass_changed:
            break
    return changed_files


def rewrite_text_references(root: Path) -> int:
    changed_files = 0
    for path in iter_files(root, TEXT_SUFFIXES):
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        updated = text
        # Rewrite only path segments. Plain status values such as
        # status="approved" and source-code constants must remain untouched.
        for legacy_name, status in LEGACY_DIR_TO_STATUS.items():
            target_name = STATUS_TO_DIR[status]
            updated = updated.replace(f"/{legacy_name}/", f"/{target_name}/")
            updated = updated.replace(f"\\{legacy_name}\\", f"\\{target_name}\\")
        if updated == text:
            continue
        path.write_text(updated, encoding="utf-8", newline="")
        changed_files += 1
    return changed_files


def remove_empty_legacy_dirs(root: Path) -> int:
    removed = 0
    candidates = sorted(
        (path for path in root.rglob("*") if path.is_dir() and path.name in LEGACY_DIR_TO_STATUS),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for path in candidates:
        # A legacy bucket can contain empty version folders or .gitkeep files.
        # Remove only those placeholders; never delete a real historical file.
        files = [child for child in path.rglob("*") if child.is_file() and child.name != ".gitkeep"]
        if files:
            continue
        for child in sorted(path.rglob("*"), key=lambda value: len(value.parts), reverse=True):
            try:
                if child.is_file() and child.name == ".gitkeep":
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            except OSError:
                pass
        try:
            path.rmdir()
            removed += 1
        except OSError:
            continue
    return removed


def ensure_status_dirs(root: Path) -> int:
    created = 0
    containers: set[Path] = set()
    for directory in root.rglob("*"):
        if directory.is_dir() and directory.name in STATUS_TO_DIR.values():
            containers.add(directory.parent)
    for container in sorted(containers, key=str):
        for status_dir in STATUS_TO_DIR.values():
            target = container / status_dir
            if not target.exists():
                target.mkdir(parents=True, exist_ok=True)
                created += 1
    return created


def build_registry(
    root: Path,
    *,
    previous_registry: dict[str, Any] | None = None,
    path_aliases: dict[str, str] | None = None,
) -> dict[str, Any]:
    previous_index = {
        item.get("path"): item
        for item in (previous_registry or {}).get("assets", [])
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    reverse_aliases = {
        new_path: old_path for old_path, new_path in (path_aliases or {}).items()
    }
    assets: list[dict[str, Any]] = []
    for base in root.rglob("*"):
        if not base.is_dir() or base.name not in STATUS_TO_DIR.values():
            continue
        status = next(key for key, value in STATUS_TO_DIR.items() if value == base.name)
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            relative = project_relative(root, path)
            item = previous_index.get(relative)
            if item is None:
                old_relative = reverse_aliases.get(relative)
                item = previous_index.get(old_relative) if old_relative else None
            item = dict(item) if isinstance(item, dict) else {}
            previous_review = str(item.get("review_verdict") or "").strip()
            previous_user_verdict = str(item.get("user_verdict") or "").strip()
            item.update(
                {
                    "path": relative,
                    "status": status,
                    "image_sha256": sha256_file(path),
                    "updated_at": now_iso(),
                }
            )
            if status == "rejected":
                item["review_verdict"] = (
                    previous_review if previous_review in {"blocked", "passed", "user_rejected"} else "blocked"
                )
                item["user_verdict"] = (
                    "rejected" if previous_user_verdict == "rejected" else "pending"
                )
                item.setdefault("user_evidence", None)
                item.setdefault("dependencies", [])
                item.setdefault("dependency_state", "current")
            elif status == "user_accepted":
                item["review_verdict"] = "passed"
                item.setdefault("user_verdict", "pending")
                item.setdefault("user_evidence", None)
                item.setdefault("dependencies", [])
                item.setdefault("dependency_state", "unknown")
            else:
                item["review_verdict"] = "passed"
                item["user_verdict"] = "pending"
                item["user_evidence"] = None
                item.setdefault("dependencies", [])
                item.setdefault("dependency_state", "unknown")
            item.setdefault("source_task", None)
            item.setdefault("review_file", None)
            item.setdefault("replaces", None)
            item.setdefault("supersedes", None)
            item.setdefault(
                "migration_note",
                "由旧双状态目录保守迁移；未把 AI 通过推断为用户同意。",
            )
            assets.append(item)
    return {
        "schema": "twilight.visual-asset-status/v1",
        "status_dirs": STATUS_TO_DIR,
        "rules": {
            "ai_acceptance_is_not_user_acceptance": True,
            "new_model_output_must_start_in_temp": True,
            "accepted_input_requires_current_dependency_hashes": True,
            "rejected_or_superseded_input_is_forbidden": True,
        },
        "assets": assets,
        "generated_at": now_iso(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="perform moves and rewrite references")
    args = parser.parse_args()
    root = resolve_project_root(args.project_root)
    moves = collect_moves(root)
    previous_registry = safe_json_load(registry_path(root))
    if not isinstance(previous_registry, dict):
        previous_registry = None
    path_aliases = {
        project_relative(root, source): project_relative(root, target)
        for source, target in moves
    }
    collisions = [(source, target) for source, target in moves if target.exists()]
    plan = {
        "schema": "twilight.visual-status-migration/v1",
        "generated_at": now_iso(),
        "apply": args.apply,
            "legacy_file_count": len(moves),
            "legacy_image_count": sum(1 for source, _ in moves if source.suffix.lower() in IMAGE_SUFFIXES),
        "collision_count": len(collisions),
        "legacy_dirs": sorted({project_relative(root, source.parent) for source, _ in moves}),
        "sample_moves": [
            {"from": project_relative(root, source), "to": project_relative(root, target)}
            for source, target in moves[:20]
        ],
    }
    if collisions:
        plan["collisions"] = [
            {"from": project_relative(root, source), "to": project_relative(root, target)}
            for source, target in collisions
        ]
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 2
    if not args.apply:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    for source, target in moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
    rewritten = rewrite_text_references(root)
    repaired = repair_json_hashes(root)
    created_status_dirs = ensure_status_dirs(root)
    removed_empty_dirs = remove_empty_legacy_dirs(root)
    registry = build_registry(
        root,
        previous_registry=previous_registry,
        path_aliases=path_aliases,
    )
    save_registry(root, registry)
    plan.update(
        {
            "rewritten_text_files": rewritten,
            "repaired_json_files": repaired,
            "created_status_dirs": created_status_dirs,
            "removed_empty_legacy_dirs": removed_empty_dirs,
            "registry_path": REGISTRY_RELATIVE_PATH,
            "final_image_count": len(registry["assets"]),
        }
    )
    report_path = root / "04_制作/协议/视觉生产/视觉状态迁移报告.json"
    report_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
