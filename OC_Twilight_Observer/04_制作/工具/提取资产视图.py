#!/usr/bin/env python3
"""Create traceable fixed-canvas views from one model-generated source image.

This tool only crops, scales proportionally and centers pixels. Outputs are local
derived assets, NOT separate model generations and never become approved by the
act of running this script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps


LABEL_RE = re.compile(r"^[\w.-]+$", re.UNICODE)
WARNING = "本地派生视图（LOCAL DERIVED VIEW - NOT A SEPARATE MODEL OUTPUT）"
REJECTED_NAMES = {"rejected", "拒绝"}
SOURCE_CONTAINER_NAMES = {
    "sources",
    "masters",
    "plates",
    "layers",
    "源图",
    "主图",
    "场景板",
    "透明层",
}
VIEW_CONTAINER_NAMES = {"views", "单视图", "单机位"}
APPROVED_NAMES = {"approved", "AI同意"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read crop manifest: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("crop manifest root must be an object")
    return data


def resolve_inside(base: Path, raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = base / path
    return path.expanduser().resolve()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Crop model source views into fixed local-derived canvases."
    )
    parser.add_argument("--manifest", required=True, type=Path)
    args = parser.parse_args()

    manifest_path = args.manifest.expanduser().resolve()
    data = load_manifest(manifest_path)
    base = manifest_path.parent

    source_raw = data.get("source")
    output_raw = data.get("output_root")
    canvas_raw = data.get("canvas")
    views_raw = data.get("views")
    padding_ratio = float(data.get("padding_ratio", 0.08))
    if not isinstance(source_raw, str) or not isinstance(output_raw, str):
        parser.error("manifest source and output_root must be strings")
    if (
        not isinstance(canvas_raw, list)
        or len(canvas_raw) != 2
        or not all(isinstance(v, int) for v in canvas_raw)
    ):
        parser.error("manifest canvas must be [width, height]")
    if not isinstance(views_raw, list) or not views_raw:
        parser.error("manifest views must be a non-empty list")
    if not 0 <= padding_ratio < 0.25:
        parser.error("padding_ratio must be between 0 and 0.25")

    source = resolve_inside(base, source_raw)
    output_root = resolve_inside(base, output_raw)
    if not source.is_file() or source.suffix.lower() != ".png":
        parser.error(f"source must be an existing PNG: {source}")

    source_parts = {part.lower() for part in source.parts}
    if REJECTED_NAMES & source_parts:
        parser.error("rejected images may not be used as crop sources")
    if not (SOURCE_CONTAINER_NAMES & source_parts):
        parser.error("source must come from a registered visual-asset directory")

    output_parts = [part.lower() for part in output_root.parts]
    output_part_set = set(output_parts)
    if not (VIEW_CONTAINER_NAMES & output_part_set) or not (
        APPROVED_NAMES & output_part_set
    ):
        parser.error("派生视图必须直接写入 单视图/AI同意 或 单机位/AI同意")
    if REJECTED_NAMES & output_part_set:
        parser.error("派生视图不能直接写入拒绝目录")

    canvas_width, canvas_height = canvas_raw
    if canvas_width < 256 or canvas_height < 256:
        parser.error("canvas dimensions must each be at least 256")
    inner_width = max(1, round(canvas_width * (1 - 2 * padding_ratio)))
    inner_height = max(1, round(canvas_height * (1 - 2 * padding_ratio)))

    outputs: list[dict[str, object]] = []
    with Image.open(source) as opened:
        source_image = ImageOps.exif_transpose(opened).convert("RGBA")
        source_size = [source_image.width, source_image.height]

        for view in views_raw:
            if not isinstance(view, dict):
                parser.error("each view must be an object")
            view_id = view.get("id")
            box = view.get("box")
            if not isinstance(view_id, str) or not LABEL_RE.fullmatch(view_id):
                parser.error(
                    "view id may use Chinese/Unicode letters, digits, dot, underscore or hyphen"
                )
            if (
                not isinstance(box, list)
                or len(box) != 4
                or not all(isinstance(value, int) for value in box)
            ):
                parser.error(f"view {view_id} box must be [left, top, right, bottom]")
            left, top, right, bottom = box
            if not (0 <= left < right <= source_image.width):
                parser.error(f"view {view_id} horizontal box is out of bounds")
            if not (0 <= top < bottom <= source_image.height):
                parser.error(f"view {view_id} vertical box is out of bounds")

            out = output_root / f"{source.stem}_{view_id}_本地派生.png"
            if out.exists():
                parser.error(f"output already exists: {out}")
            crop = source_image.crop((left, top, right, bottom))
            fitted = ImageOps.contain(
                crop, (inner_width, inner_height), Image.Resampling.LANCZOS
            )
            canvas = Image.new("RGBA", (canvas_width, canvas_height), (0, 0, 0, 0))
            paste_x = (canvas_width - fitted.width) // 2
            paste_y = (canvas_height - fitted.height) // 2
            canvas.alpha_composite(fitted, (paste_x, paste_y))
            out.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(out, format="PNG")
            outputs.append(
                {
                    "view_id": view_id,
                    "output": str(out),
                    "output_sha256": sha256(out),
                    "crop_box": box,
                    "crop_size": [right - left, bottom - top],
                    "canvas": [canvas_width, canvas_height],
                    "padding_ratio": padding_ratio,
                    "operation": "rectangular crop; aspect-ratio-preserving contain; center on transparent canvas; no content edit",
                    "warning": WARNING,
                }
            )

    result_manifest = output_root / f"{source.stem}_派生视图清单.json"
    if result_manifest.exists():
        parser.error(f"result manifest already exists: {result_manifest}")
    result = {
        "artifact_kind": "local_derived_asset_views",
        "not_separate_model_outputs": True,
        "not_final_comic": True,
        "warning": WARNING,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": str(source),
        "source_sha256": sha256(source),
        "source_size": source_size,
        "input_manifest": str(manifest_path),
        "outputs": outputs,
    }
    result_manifest.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Wrote {len(outputs)} local-derived view(s) to: {output_root}")
    print(f"Wrote derivation manifest: {result_manifest}")
    print(WARNING)
    for output in outputs:
        print(str(Path(output["output"]).resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
