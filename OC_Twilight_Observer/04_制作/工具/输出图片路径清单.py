#!/usr/bin/env python3
"""Validate and print the user-facing image path contract.

The tool consumes a small JSON manifest with the five delivery categories and
prints one absolute, existing image path per line.  It never creates, edits,
or re-labels an image; missing categories are printed as ``无``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit


CATEGORIES = (
    ("模型原图", "model_original"),
    ("审核裁切", "review_crops"),
    ("局部合成", "local_composites"),
    ("四格拼接图", "panel_composite"),
    ("最终交付图", "final_delivery"),
)
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


def local_image_path(raw: str) -> Path:
    """Normalize local file URLs and Windows drive paths before Path.resolve."""
    value = raw.strip()
    if value.lower().startswith("file:"):
        url = urlsplit(value)
        if url.netloc.lower() not in {"", "localhost"} or url.query or url.fragment:
            raise ValueError("图片 file URL 必须是本地完整文件地址")
        value = unquote(url.path)
    # A Windows file URL/preview can expose /C:/... rather than C:/... .
    if re.match(r"^/[A-Za-z]:[/\\]", value):
        value = value[1:]
    if os.name != "nt":
        if value.startswith(("\\\\", "//")):
            raise ValueError("图片 UNC 地址请先转换为当前 WSL 内可读的 Linux 绝对路径，不混拼 Windows 盘符")
        if re.match(r"^[A-Za-z]:[/\\]", value):
            try:
                converted = subprocess.run(
                    ["wslpath", "-u", value],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError("无法转换 Windows 图片路径；请在 WSL 中使用 wslpath -u 核验") from exc
            if not converted.startswith("/"):
                raise ValueError("wslpath 未返回 Linux 绝对路径")
            value = converted
    return Path(value).expanduser().resolve()


def _paths(value: object, label: str) -> list[Path]:
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    result: list[Path] = []
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{label} 中存在空路径")
        path = local_image_path(raw)
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"{label} 不是图片文件：{path}")
        if not path.is_file():
            raise ValueError(f"{label} 文件不存在：{path}")
        with path.open("rb") as image:
            image.read(1)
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
