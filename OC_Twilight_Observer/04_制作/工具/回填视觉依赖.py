#!/usr/bin/env python3
"""Backfill one accepted visual asset only from a fully provable task chain."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉依赖 import (  # noqa: E402
    DependencyProofError,
    apply_dependency_proof,
    prove_generation_dependencies,
)
from 视觉状态 import VisualStatusError, resolve_project_root  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--review", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="校验通过后写入视觉状态注册表")
    parser.add_argument(
        "--require-current-manifest-sources",
        action="store_true",
        help="要求输入板每个来源本身也已具备 current 依赖状态",
    )
    args = parser.parse_args()
    try:
        root = resolve_project_root(args.project_root)
    except VisualStatusError as exc:
        print(json.dumps({"status": "fail", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    try:
        proof = prove_generation_dependencies(
            root,
            args.task,
            args.review,
            require_current_manifest_sources=args.require_current_manifest_sources,
        )
        if args.apply:
            apply_dependency_proof(root, proof)
    except DependencyProofError as exc:
        print(json.dumps({"status": "fail", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    output = proof.as_dict(root)
    output["status"] = "applied" if args.apply else "proved"
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
