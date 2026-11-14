#!/usr/bin/env python3
"""登记一张部分认可视觉资产的局部复用授权。

部分认可（``user_verdict=mixed``）的图片默认保持 stale，不能直接作为新任务
输入。用户随后明确同意只复用其中一组几何锚点时，用本工具登记该次授权：

* 校验图片身份、状态、依赖哈希和用户证据引文；
* 只刷新依赖完整性状态，不改变图片的 user_verdict（mixed/pending 都保留）；
* 把复用范围、证据路径、证据 SHA-256 和用户原话写入注册表，供审计。

这不是把整张图片改判为用户同意，也不改变图片文件内容。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    ACCEPTED_STATUSES,
    VisualStatusError,
    classify_path,
    load_registry,
    now_iso,
    project_relative,
    registry_index,
    resolve_project_path,
    resolve_project_root,
    save_registry,
    sha256_file,
)


def _inside(root: Path, raw: str, *, must_exist: bool = False) -> Path:
    return resolve_project_path(root, raw, must_exist=must_exist)


def _refreshable_dependency_snapshot(root: Path, item: dict) -> tuple[list[dict], list[dict], list[str]]:
    """Check the old provenance without treating historical rejected inputs as live.

    A mixed asset may have been produced from a reference that was later moved to
    ``拒绝/``; that historical fact is not a new model input.  Text evidence can
    also receive an append-only update after the old generation.  Both cases are
    recorded in the authorization, while image/code dependency drift still blocks
    the refresh instead of being silently accepted.
    """

    dependencies = item.get("dependencies", [])
    if not isinstance(dependencies, list):
        raise VisualStatusError("复用资产 dependencies 不是数组。")
    refreshed: list[dict] = []
    changes: list[dict] = []
    historical_rejected: list[str] = []
    for index, dependency in enumerate(dependencies):
        if not isinstance(dependency, dict) or not isinstance(dependency.get("path"), str):
            raise VisualStatusError(f"复用资产 dependency[{index}] 格式无效。")
        path = _inside(root, dependency["path"], must_exist=True)
        expected = str(dependency.get("sha256") or "").upper()
        actual = sha256_file(path)
        classification = classify_path(path)
        if classification and classification.startswith("legacy:"):
            raise VisualStatusError(f"历史依赖仍位于旧状态目录：{dependency['path']}")
        if classification == "rejected":
            # This source was part of the old generation provenance, but is
            # explicitly out of scope for the newly authorized geometry-only
            # reuse. Keep the path in the audit record, not in live inputs.
            historical_rejected.append(dependency["path"])
            continue
        if expected != actual:
            if path.suffix.lower() not in {".md", ".txt", ".json", ".jsonl", ".yaml", ".yml", ".toml"}:
                raise VisualStatusError(f"图片或代码依赖已变化，不能局部复用：{dependency['path']}")
            changes.append({"path": dependency["path"], "previous_sha256": expected, "current_sha256": actual})
        refreshed.append({"path": dependency["path"], "sha256": actual})
    return refreshed, changes, historical_rejected


def authorize_partial_reuse(
    root: Path,
    asset_path: Path,
    evidence_path: Path,
    quote: str,
    scope: list[str],
) -> dict:
    """Apply one explicit, auditable local reuse authorization."""

    root = root.resolve()
    asset_path = asset_path.resolve()
    evidence_path = evidence_path.resolve()
    if not asset_path.is_file():
        raise VisualStatusError(f"复用资产不存在：{asset_path}")
    if not evidence_path.is_file():
        raise VisualStatusError(f"用户证据不存在：{evidence_path}")
    if not quote.strip():
        raise VisualStatusError("用户原话不能为空。")
    if not scope or len(scope) != len(set(scope)) or any(not item.strip() for item in scope):
        raise VisualStatusError("复用范围必须是非空且不重复的字符串列表。")
    evidence_text = evidence_path.read_text(encoding="utf-8-sig")
    if quote not in evidence_text:
        raise VisualStatusError("用户原话不在指定证据文件中。")

    relative_asset = project_relative(root, asset_path)
    relative_evidence = project_relative(root, evidence_path)
    registry = load_registry(root)
    item = registry_index(registry).get(relative_asset)
    if item is None:
        raise VisualStatusError(f"复用资产未登记：{relative_asset}")
    if item.get("status") not in ACCEPTED_STATUSES:
        raise VisualStatusError(f"复用资产不是接受状态：{relative_asset} -> {item.get('status')}")
    if item.get("user_verdict") not in {"mixed", "pending"}:
        raise VisualStatusError(
            f"局部复用入口只处理 user_verdict=mixed/pending 的资产：{relative_asset} -> {item.get('user_verdict')}"
        )
    expected_image_sha = str(item.get("image_sha256") or "").upper()
    actual_image_sha = sha256_file(asset_path)
    if not expected_image_sha or expected_image_sha != actual_image_sha:
        raise VisualStatusError(f"复用资产 SHA-256 与注册表不一致：{relative_asset}")
    refreshed_dependencies, dependency_changes, historical_rejected = _refreshable_dependency_snapshot(root, item)

    recorded_at = now_iso()
    authorization = {
        "schema": "twilight.visual-partial-reuse-authorization/v1",
        "authorized_at": recorded_at,
        "asset": relative_asset,
        "asset_sha256": actual_image_sha,
        "scope": list(scope),
        "evidence": {
            "path": relative_evidence,
            "sha256": sha256_file(evidence_path),
            "quote": quote,
        },
        "previous_user_verdict": item.get("user_verdict"),
        "dependency_refreshes": dependency_changes,
        "historical_rejected_dependencies": historical_rejected,
        "note": "仅允许按 scope 复用；不代表整张图片已被用户接受。",
    }
    authorizations = item.setdefault("partial_reuse_authorizations", [])
    if not isinstance(authorizations, list):
        raise VisualStatusError("视觉状态条目的 partial_reuse_authorizations 不是数组。")
    if not any(
        isinstance(existing, dict)
        and existing.get("evidence", {}).get("sha256") == authorization["evidence"]["sha256"]
        and existing.get("scope") == authorization["scope"]
        for existing in authorizations
    ):
        authorizations.append(authorization)
    item["dependency_state"] = "current"
    item["dependency_observed_state"] = "current"
    item["dependency_last_checked_at"] = recorded_at
    item["dependency_stale_reason"] = ""
    item["dependencies"] = refreshed_dependencies
    item["dependency_refresh"] = {
        "schema": "twilight.visual-partial-reuse-dependency-refresh/v1",
        "authorized_at": recorded_at,
        "changes": dependency_changes,
        "historical_rejected_dependencies": historical_rejected,
    }
    save_registry(root, registry)
    return {
        "status": "authorized",
        "asset": relative_asset,
        "asset_sha256": actual_image_sha,
        "scope": list(scope),
        "evidence": authorization["evidence"],
        "user_verdict": item.get("user_verdict"),
        "dependency_state": item.get("dependency_state"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path)
    parser.add_argument("--asset", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--quote", required=True)
    parser.add_argument("--scope", action="append", required=True, help="只允许复用的几何/职责范围，可重复")
    args = parser.parse_args(argv)
    try:
        root = resolve_project_root(args.project_root)
        asset = _inside(root, str(args.asset), must_exist=True)
        evidence = _inside(root, str(args.evidence), must_exist=True)
        result = authorize_partial_reuse(root, asset, evidence, args.quote, args.scope)
    except (OSError, VisualStatusError) as exc:
        print(json.dumps({"status": "fail", "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
