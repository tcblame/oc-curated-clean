#!/usr/bin/env python3
"""把已审核的三张两格模型页按统一外边框派生为六格交付图。

这是用户明确要求的格式统一后处理，不是模型生图：
只做同一内容窗口裁边、统一白色边距和固定坐标堆叠，不缩放、不重绘、不补字。
原始 JPEG 与旧版 PANEL_COMPOSITE 均保持不变。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image


SOURCE_SIZE = (1536, 1024)
CROP_BOX = (27, 25, 1509, 997)  # left, top, right, bottom; 1482x972
PASTE_AT = (27, 26)  # 26 px top/bottom margin after the same-window crop
ROW_SIZE = SOURCE_SIZE
CENTER_GUTTER = (759, 776)  # inclusive outer separator lines; white interior is x=760..775


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def abs_path(path: Path) -> str:
    return str(path.resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description="统一三行六格派生图的外边框与留白格式。")
    parser.add_argument("--row1", required=True, type=Path)
    parser.add_argument("--row2", required=True, type=Path)
    parser.add_argument("--row3", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--metadata", required=True, type=Path)
    args = parser.parse_args()

    rows = {"P1-P2": args.row1.resolve(), "P3-P4": args.row2.resolve(), "P5-P6": args.row3.resolve()}
    missing = [abs_path(path) for path in rows.values() if not path.is_file()]
    if missing:
        raise SystemExit(f"缺少阶段源图：{missing}")
    output = args.output.resolve()
    metadata_path = args.metadata.resolve()
    if output.exists() or metadata_path.exists():
        raise SystemExit("拒绝覆盖已有格式统一输出或元数据")

    images: dict[str, Image.Image] = {}
    records: dict[str, dict[str, object]] = {}
    try:
        for label, path in rows.items():
            image = Image.open(path)
            image.load()
            if image.size != SOURCE_SIZE:
                raise SystemExit(f"{label} 尺寸不是 {SOURCE_SIZE}：{image.size}")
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

        canvas = Image.new("RGB", (SOURCE_SIZE[0], SOURCE_SIZE[1] * 3), (255, 255, 255))
        for index, label in enumerate(("P1-P2", "P3-P4", "P5-P6")):
            normalized_row = Image.new("RGB", ROW_SIZE, (255, 255, 255))
            normalized_row.paste(images[label].crop(CROP_BOX), PASTE_AT)
            # Normalize the two-column separator without touching any panel
            # content outside the already removed source border.  The
            # separator is a derived-composite convention, not model output.
            content_top = PASTE_AT[1]
            content_bottom = content_top + (CROP_BOX[3] - CROP_BOX[1])
            for y in range(content_top, content_bottom):
                normalized_row.putpixel((CENTER_GUTTER[0], y), (0, 0, 0))
                normalized_row.putpixel((CENTER_GUTTER[1], y), (0, 0, 0))
                for x in range(CENTER_GUTTER[0] + 1, CENTER_GUTTER[1]):
                    normalized_row.putpixel((x, y), (255, 255, 255))
            canvas.paste(normalized_row, (0, index * ROW_SIZE[1]))
            normalized_row.close()

        output.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output, format="PNG")
        metadata = {
            "schema": "twilight.panel-composite-format-normalized/v1",
            "route": "PANEL_COMPOSITE",
            "not_model_output": True,
            "delivery_kind": "format-normalized-six-grid-derived-composite",
            "operation": "same-window-crop-white-padding-fixed-coordinate-stack",
            "source_order": ["P1-P2", "P3-P4", "P5-P6"],
            "source_images": records,
            "normalization": {
                "source_size": list(SOURCE_SIZE),
                "crop_box_xyxy": list(CROP_BOX),
                "crop_size": [CROP_BOX[2] - CROP_BOX[0], CROP_BOX[3] - CROP_BOX[1]],
                "paste_at": list(PASTE_AT),
                "row_background": "#FFFFFF",
                "source_border_window": {"left": 27, "top": 25, "right": 27, "bottom": 27},
                "uniform_outer_margin": {"left": 27, "top": 26, "right": 27, "bottom": 26},
                "center_divider": {
                    "left_line_x": CENTER_GUTTER[0],
                    "right_line_x": CENTER_GUTTER[1],
                    "interior_x": [CENTER_GUTTER[0] + 1, CENTER_GUTTER[1] - 1],
                    "line_color": "#000000",
                    "interior_color": "#FFFFFF",
                    "vertical_scope": [PASTE_AT[1], PASTE_AT[1] + (CROP_BOX[3] - CROP_BOX[1]) - 1],
                },
                "scaling": False,
                "content_redrawing": False,
                "text_insertion": False,
            },
            "layout": {
                "columns": 2,
                "rows": 3,
                "gutter": 0,
                "background": "#FFFFFF",
                "coordinates": {
                    "P1-P2": {"x": 0, "y": 0, "width": 1536, "height": 1024},
                    "P3-P4": {"x": 0, "y": 1024, "width": 1536, "height": 1024},
                    "P5-P6": {"x": 0, "y": 2048, "width": 1536, "height": 1024},
                },
            },
            "output": {
                "path": abs_path(output),
                "sha256": sha256(output),
                "width": canvas.width,
                "height": canvas.height,
                "format": "PNG",
                "mode": canvas.mode,
            },
            "prohibitions": ["no scaling", "no model claim", "no source overwrite", "no text insertion", "no redrawing"],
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
