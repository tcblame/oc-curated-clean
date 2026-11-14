#!/usr/bin/env python3
"""Validate and print the user-facing image path contract.

The tool consumes a small JSON manifest with the five delivery categories and
prints one absolute, existing image path per line.  It never creates, edits,
or re-labels an image; missing categories are printed as ``无``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


CATEGORIES = (
    ("模型原图", "model_original"),
    ("审核裁切", "review_crops"),
    ("局部合成", "local_composites"),
    ("四格拼接图", "panel_composite"),
    ("最终交付图", "final_delivery"),
)
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


def _paths(value: object, label: str) -> list[Path]:
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    result: list[Path] = []
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{label} 中存在空路径")
        path = Path(raw).expanduser().resolve()
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"{label} 不是图片文件：{path}")
        if not path.is_file():
            raise ValueError(f"{label} 文件不存在：{path}")
        if path not in result:
            result.append(path)
    return result


def load_manifest(path: Path) -> dict[str, list[Path]]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("路径清单顶层必须是 JSON 对象")
    return {key: _paths(payload.get(key), title) for title, key in CATEGORIES}


def render(groups: dict[str, list[Path]]) -> str:
    rows: list[str] = []
    for title, key in CATEGORIES:
        rows.append(f"{title}：")
        paths = groups[key]
        rows.extend(str(path) for path in paths) if paths else rows.append("无")
        rows.append("")
    # The final blank line is deliberately removed so the last path/category
    # remains a clean single-line output for shell callers.
    return "\n".join(rows).rstrip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="JSON path manifest")
    args = parser.parse_args()
    try:
        print(render(load_manifest(args.manifest.resolve())))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
