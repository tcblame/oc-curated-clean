#!/usr/bin/env python3
"""把两张已生成的两格模型原图按固定坐标上下堆叠为四格页。

这是确定性 PANEL_COMPOSITE：只放置源像素，不缩放、裁剪、修补、补字或重绘。
最终文件不是模型输出；两张源图必须分别保留并在交付时标明用途。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def abs_path(path: Path) -> str:
    return str(path.resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description="PANEL_COMPOSITE: fixed-coordinate stack P1-P2 and P3-P4 rows.")
    parser.add_argument("--row1", required=True, type=Path, help="已生成并审核的 P1-P2 两格模型原图")
    parser.add_argument("--row2", required=True, type=Path, help="已生成并审核的 P3-P4 两格模型原图")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--metadata", required=True, type=Path)
    args = parser.parse_args()

    rows = {"P1-P2": args.row1.resolve(), "P3-P4": args.row2.resolve()}
    missing = [abs_path(path) for path in rows.values() if not path.is_file()]
    if missing:
        raise SystemExit(f"缺少阶段源图：{missing}")

    output = args.output.resolve()
    metadata_path = args.metadata.resolve()
    if output.exists() or metadata_path.exists():
        raise SystemExit("拒绝覆盖已有合成输出或元数据")

    images: dict[str, Image.Image] = {}
    records: dict[str, dict[str, object]] = {}
    try:
        for label, path in rows.items():
            image = Image.open(path)
            image.load()
            images[label] = image.convert("RGB")
            records[label] = {
                "label": label,
                "path": abs_path(path),
                "sha256": sha256(path),
                "width": image.width,
                "height": image.height,
                "format": image.format or "unknown",
                "mode": image.mode,
            }

        size = images["P1-P2"].size
        if any(image.size != size for image in images.values()):
            raise SystemExit(f"两张阶段页尺寸不一致：{ {label: image.size for label, image in images.items()} }")
        width, height = size
        coordinates = {
            "P1-P2": {"x": 0, "y": 0, "width": width, "height": height},
            "P3-P4": {"x": 0, "y": height, "width": width, "height": height},
        }

        canvas = Image.new("RGB", (width, height * 2), (255, 255, 255))
        for label in ("P1-P2", "P3-P4"):
            point = coordinates[label]
            canvas.paste(images[label], (point["x"], point["y"]))

        output.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output, format="PNG")
        metadata = {
            "schema": "twilight.panel-composite/v1",
            "route": "PANEL_COMPOSITE",
            "not_model_output": True,
            "delivery_kind": "final-four-grid-composite",
            "operation": "fixed-coordinate-placement-only",
            "source_order": ["P1-P2", "P3-P4"],
            "source_images": records,
            "layout": {
                "columns": 2,
                "rows": 2,
                "gutter": 0,
                "background": "#FFFFFF",
                "coordinates": coordinates,
            },
            "output": {
                "path": abs_path(output),
                "sha256": sha256(output),
                "width": canvas.width,
                "height": canvas.height,
                "format": "PNG",
                "mode": canvas.mode,
            },
            "prohibitions": [
                "no scaling",
                "no cropping",
                "no retouching",
                "no text insertion",
                "no color changes",
                "no hand repair",
                "no redrawing",
            ],
        }
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(metadata, ensure_ascii=False, indent=2))
        print(abs_path(output))
        return 0
    finally:
        for image in images.values():
            image.close()


if __name__ == "__main__":
    raise SystemExit(main())
