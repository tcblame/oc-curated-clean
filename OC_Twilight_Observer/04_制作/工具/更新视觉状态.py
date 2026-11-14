#!/usr/bin/env python3
"""Move one image between visual states and update its hash record."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    STATUS_TO_DIR,
    VisualStatusError,
    archive_asset,
    resolve_project_root,
)


def rewrite_reference_paths(root: Path, old: str, new: str) -> int:
    changed = 0
    suffixes = {".json", ".jsonl", ".md", ".txt", ".py", ".ps1", ".yml", ".yaml", ".toml"}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        if any(part in {".git", ".venv", "__pycache__"} for part in path.relative_to(root).parts):
            continue
        if (
            path.name in {"更新视觉状态.py", "视觉状态.py", "视觉执行状态.py"}
            or path.name.startswith("执行状态_v")
            or path.name == "视觉执行事件.jsonl"
        ):
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        updated = text.replace(old, new)
        if updated == text:
            continue
        path.write_text(updated, encoding="utf-8", newline="")
        changed += 1
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--path", required=True, type=Path)
    parser.add_argument("--status", choices=sorted(STATUS_TO_DIR), required=True)
    parser.add_argument("--destination", type=Path, help="源文件在临时文件/时的最终状态路径")
    parser.add_argument("--user-evidence", help="用户同意必填：明确用户原话或可追踪证据")
    parser.add_argument("--review-file")
    parser.add_argument("--source-task")
    parser.add_argument("--dependency", action="append", default=[], help="依赖项目内路径，可重复")
    args = parser.parse_args()
    try:
        root = resolve_project_root(args.project_root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    source = args.path.expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"文件不存在：{source}")
    classification = None
    for part in reversed(source.parts):
        if part in STATUS_TO_DIR.values() or part in {"AI同意", "拒绝", "approved", "rejected"}:
            classification = part
            break
    destination = args.destination.expanduser().resolve() if args.destination else None
    if classification is None and destination is None:
        raise SystemExit("临时文件必须提供 --destination，明确审核后归档位置。")
    try:
        target, rewritten = archive_asset(
            root,
            source,
            args.status,
            destination=destination,
            user_evidence=args.user_evidence,
            review_file=args.review_file,
            source_task=args.source_task,
            dependencies=args.dependency,
        )
    except VisualStatusError as exc:
        raise SystemExit(str(exc)) from exc
    print(
        json.dumps(
            {
                "status": "updated",
                "path": target.relative_to(root).as_posix(),
                "visual_status": args.status,
                "rewritten_files": rewritten,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except VisualStatusError as exc:
        raise SystemExit(str(exc))
