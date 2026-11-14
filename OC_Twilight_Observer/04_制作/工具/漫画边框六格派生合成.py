#!/usr/bin/env python3
"""把三张已审核的两格模型页统一为漫画边框六格派生图。

这是确定性后处理，不是模型生图。它分别抽取左右 panel，避开源页各自
不一致的模型边框，再以统一尺寸、统一黑色漫画框、窄中央中缝和窄行缝
排成 2×3 页面。三张模型原图保持不变。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw


SOURCE_SIZE = (1536, 1024)
PANEL_SOURCE_BOXES = {
    "P1": (27, 25, 759, 997),
    "P2": (778, 25, 1510, 997),
}
INNER_SIZE = (732, 990)
OUTER_PANEL_SIZE = (738, 996)
OUTER_MARGIN = {"left": 24, "top": 18, "right": 24, "bottom": 18}
CENTER_GUTTER = 12
ROW_GUTTER = 24
FRAME_WIDTH = 3
FRAME_COLOR = (0, 0, 0)
BACKGROUND = (255, 255, 255)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def abs_path(path: Path) -> str:
    return str(path.resolve())


def main() -> int:
    parser = argparse.ArgumentParser(description="统一漫画边框、窄中缝和窄行缝的六格派生图。")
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
        raise SystemExit("拒绝覆盖已有漫画边框输出或元数据")

    images: dict[str, Image.Image] = {}
    source_records: dict[str, dict[str, object]] = {}
    try:
        for label, path in rows.items():
            image = Image.open(path)
            image.load()
            if image.size != SOURCE_SIZE:
                raise SystemExit(f"{label} 尺寸不是 {SOURCE_SIZE}：{image.size}")
            images[label] = image.convert("RGB")
            source_records[label] = {
                "label": label,
                "path": abs_path(path),
                "sha256": sha256(path),
                "width": image.width,
                "height": image.height,
                "format": image.format or "unknown",
                "mode": image.mode,
            }

        canvas = Image.new("RGB", (1536, 3072), BACKGROUND)
        draw = ImageDraw.Draw(canvas)
        row_y = [18, 1038, 2058]
        panel_x = {"P1": 24, "P2": 774}
        panel_records: dict[str, dict[str, object]] = {}

        for index, row_label in enumerate(("P1-P2", "P3-P4", "P5-P6")):
            source = images[row_label]
            for panel in ("P1", "P2"):
                crop_box = PANEL_SOURCE_BOXES[panel]
                cropped = source.crop(crop_box)
                resized = cropped.resize(INNER_SIZE, Image.Resampling.LANCZOS)
                destination = (panel_x[panel] + FRAME_WIDTH, row_y[index] + FRAME_WIDTH)
                canvas.paste(resized, destination)
                cropped.close()
                resized.close()
                box = (
                    panel_x[panel],
                    row_y[index],
                    panel_x[panel] + OUTER_PANEL_SIZE[0] - 1,
                    row_y[index] + OUTER_PANEL_SIZE[1] - 1,
                )
                draw.rectangle(box, outline=FRAME_COLOR, width=FRAME_WIDTH)
                panel_records[f"{row_label}:{panel}"] = {
                    "source_box_xyxy": list(crop_box),
                    "source_box_size": [crop_box[2] - crop_box[0], crop_box[3] - crop_box[1]],
                    "inner_destination_xy": list(destination),
                    "inner_size": list(INNER_SIZE),
                    "outer_frame_xyxy_inclusive": list(box),
                    "frame_width": FRAME_WIDTH,
                }

        output.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(output, format="PNG")
        metadata = {
            "schema": "twilight.panel-composite-comic-frame/v1",
            "route": "PANEL_COMPOSITE",
            "not_model_output": True,
            "delivery_kind": "comic-framed-six-grid-derived-composite",
            "operation": "panel-extract-vertical-normalization-uniform-frame-fixed-grid",
            "source_order": ["P1-P2", "P3-P4", "P5-P6"],
            "source_images": source_records,
            "geometry": {
                "canvas": [1536, 3072],
                "outer_margin": OUTER_MARGIN,
                "outer_panel_size": list(OUTER_PANEL_SIZE),
                "inner_panel_size": list(INNER_SIZE),
                "center_gutter": {"x": [762, 774], "width": CENTER_GUTTER, "color": "#FFFFFF"},
                "row_gutters": {"y": [[1014, 1038], [2034, 2058]], "height": ROW_GUTTER, "color": "#FFFFFF"},
                "frame": {"width": FRAME_WIDTH, "color": "#000000", "style": "uniform-comic-panel-border"},
                "rows": {"P1-P2": {"y": 18}, "P3-P4": {"y": 1038}, "P5-P6": {"y": 2058}},
                "panels": {"P1": {"x": 24}, "P2": {"x": 774}},
            },
            "panel_operations": panel_records,
            "resampling": {"used": True, "method": "LANCZOS", "axis": "vertical-only", "source_inner": [732, 972], "target_inner": list(INNER_SIZE)},
            "prohibitions": ["no model claim", "no source overwrite", "no text insertion", "no content redraw outside frame", "no uneven panel borders"],
            "output": {
                "path": abs_path(output),
                "sha256": sha256(output),
                "width": canvas.width,
                "height": canvas.height,
                "format": "PNG",
                "mode": canvas.mode,
            },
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
