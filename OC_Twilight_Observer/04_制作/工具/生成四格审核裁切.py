#!/usr/bin/env python3
"""从一张模型生成的完整 2×2 页面创建四格审核副本。

这是确定性的本地诊断工具：它只读取模型原图实际返回的像素尺寸，按画布
二等分裁出四个象限，并写出带源图哈希、坐标和输出哈希的清单。输出不是
新的模型生图、不是修复结果，也不能代替完整原图交付。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image


SCHEMA = "twilight.diagnostic-2x2-crops/v1"
WARNING = "仅用于验图的本地诊断裁切（DIAGNOSTIC CROP ONLY - NOT A MODEL OUTPUT）"
SUPPORTED_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def project_root_for(script_path: Path) -> Path:
    """Return the OC_Twilight_Observer root for this tool."""

    return script_path.resolve().parents[2]


def relative_project_path(path: Path, project_root: Path) -> str:
    return path.resolve().relative_to(project_root).as_posix()


def crop_box(width: int, height: int, panel: int) -> tuple[int, int, int, int]:
    """Return an exact equal-quadrant box for a 2×2 canvas."""

    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    if width % 2 or height % 2:
        raise ValueError(
            f"2x2 diagnostic crop requires even dimensions; got {width}x{height}"
        )
    mid_x, mid_y = width // 2, height // 2
    boxes = (
        (0, 0, mid_x, mid_y),
        (mid_x, 0, width, mid_y),
        (0, mid_y, mid_x, height),
        (mid_x, mid_y, width, height),
    )
    if not 1 <= panel <= 4:
        raise ValueError("panel must be 1, 2, 3 or 4")
    return boxes[panel - 1]


def _ensure_output_dir(output_dir: Path, project_root: Path) -> None:
    temporary_root = (project_root / "临时文件").resolve()
    try:
        output_dir.resolve().relative_to(temporary_root)
    except ValueError as exc:
        raise ValueError(
            "output-dir must be inside OC_Twilight_Observer/临时文件"
        ) from exc


def build_diagnostic_crops(
    source: Path,
    output_dir: Path,
    *,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Crop one source image and return the traceable manifest object."""

    source = source.resolve()
    output_dir = output_dir.resolve()
    project_root = (project_root or project_root_for(Path(__file__))).resolve()
    if not source.is_file() or source.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise ValueError(f"input must be an existing PNG, JPEG or WebP: {source}")
    _ensure_output_dir(output_dir, project_root)

    source_sha = sha256_file(source)
    manifest_path = output_dir / "2x2诊断裁切清单.json"
    expected_outputs = [output_dir / f"panel{panel}.png" for panel in range(1, 5)]
    existing = [path for path in [*expected_outputs, manifest_path] if path.exists()]
    if existing:
        joined = ", ".join(str(path) for path in existing)
        raise ValueError(f"refusing to overwrite existing diagnostic outputs: {joined}")

    outputs: list[dict[str, Any]] = []
    with Image.open(source) as image:
        width, height = image.size
        # Do not transpose, resize or otherwise alter the source before mapping
        # coordinates: each box must refer to the exact model-returned canvas.
        mode = image.mode
        image_format = (image.format or source.suffix.lstrip(".")).upper()
        boxes = [crop_box(width, height, panel) for panel in range(1, 5)]
        output_dir.mkdir(parents=True, exist_ok=True)
        for panel, (left, top, right, bottom) in enumerate(boxes, start=1):
            output = output_dir / f"panel{panel}.png"
            image.crop((left, top, right, bottom)).save(output, format="PNG")
            outputs.append(
                {
                    "panel": panel,
                    "row": 1 if panel <= 2 else 2,
                    "column": 1 if panel in (1, 3) else 2,
                    "path": relative_project_path(output, project_root),
                    "box": {
                        "x": left,
                        "y": top,
                        "width": right - left,
                        "height": bottom - top,
                    },
                    "size": [right - left, bottom - top],
                    "sha256": sha256_file(output),
                }
            )

    result: dict[str, Any] = {
        "schema": SCHEMA,
        "artifact_kind": "diagnostic_2x2_crops",
        "diagnostic_crop_only": True,
        "not_model_output": True,
        "not_final_delivery": True,
        "warning": WARNING,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "path": relative_project_path(source, project_root),
            "sha256": source_sha,
            "size": [width, height],
            "format": image_format,
            "mode": mode,
            "mime": mimetypes.guess_type(source.name)[0],
        },
        "split": {
            "rows": 2,
            "columns": 2,
            "method": "exact equal quadrants from the actual returned canvas",
            "x_split": width // 2,
            "y_split": height // 2,
        },
        "outputs": outputs,
        "manifest_path": relative_project_path(manifest_path, project_root),
    }
    manifest_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按模型原图实际尺寸生成 2x2 四格诊断裁切（不修改原图）"
    )
    parser.add_argument("--input", required=True, type=Path, help="模型原图路径")
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="临时文件下的审核裁切输出目录",
    )
    args = parser.parse_args()
    try:
        result = build_diagnostic_crops(args.input, args.output_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Wrote 4 diagnostic crops: {result['manifest_path']}")
    print(WARNING)
    for output in result["outputs"]:
        print(str((Path(__file__).resolve().parents[2] / output["path"]).resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
