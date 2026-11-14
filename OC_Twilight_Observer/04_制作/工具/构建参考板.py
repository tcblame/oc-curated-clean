#!/usr/bin/env python3
"""Build an input-only reference board from approved images.

This tool performs local layout only. Its output is NOT model-generated and must
never be used as a final illustration, current story image, or rejected story image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


HEADER = "LOCAL REFERENCE BOARD - INPUT ONLY - NOT MODEL OUTPUT"
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
APPROVED_NAMES = {"approved", "AI同意", "用户同意", "user-approved"}
REJECTED_NAMES = {"rejected", "拒绝"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def parse_item(value: str) -> tuple[str, Path]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("--item must use LABEL=PATH")
    label, raw_path = value.split("=", 1)
    if not LABEL_RE.fullmatch(label):
        raise argparse.ArgumentTypeError(
            "LABEL must contain only ASCII letters, digits, dot, underscore or hyphen"
        )
    path = Path(raw_path).expanduser().resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"input image does not exist: {path}")
    approved_parts = {name.casefold() for name in APPROVED_NAMES}
    if not (approved_parts & {part.casefold() for part in path.parts}):
        raise argparse.ArgumentTypeError(
            f"input must come from an approved directory: {path}"
        )
    return label, path


def output_is_allowed(path: Path) -> bool:
    lowered = [part.lower() for part in path.parts]
    return any(
        name in lowered
        for name in {"reference-boards", "input-boards", "参考板", "输入参考板"}
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Arrange approved images into a local input-only reference board."
    )
    parser.add_argument(
        "--item",
        action="append",
        required=True,
        type=parse_item,
        metavar="LABEL=PATH",
        help="Approved input image with an ASCII role label; repeat 2-16 times.",
    )
    parser.add_argument("--out", required=True, type=Path, help="Output PNG path.")
    parser.add_argument("--columns", type=int, default=2)
    parser.add_argument("--cell-width", type=int, default=800)
    parser.add_argument("--cell-height", type=int, default=600)
    parser.add_argument("--margin", type=int, default=32)
    args = parser.parse_args()

    if not 2 <= len(args.item) <= 16:
        parser.error("reference board requires between 2 and 16 approved inputs")
    if not 1 <= args.columns <= 4:
        parser.error("--columns must be between 1 and 4")
    if args.cell_width < 256 or args.cell_height < 256:
        parser.error("cell dimensions must each be at least 256 pixels")

    out = args.out.expanduser().resolve()
    if out.suffix.lower() != ".png":
        parser.error("--out must use .png")
    if not output_is_allowed(out):
        parser.error(
            "output must be inside a 参考板, 输入参考板, reference-boards or input-boards directory"
        )
    output_status_parts = {
        name.casefold() for name in (APPROVED_NAMES | REJECTED_NAMES)
    }
    if output_status_parts & {part.casefold() for part in out.parts}:
        parser.error("local reference boards may not be written into approved or rejected")
    if out.exists():
        parser.error(f"output already exists: {out}")

    rows = math.ceil(len(args.item) / args.columns)
    header_height = 72
    label_height = 36
    board_width = args.margin + args.columns * (args.cell_width + args.margin)
    board_height = (
        header_height
        + args.margin
        + rows * (args.cell_height + label_height + args.margin)
    )
    board = Image.new("RGB", (board_width, board_height), "white")
    draw = ImageDraw.Draw(board)
    font = ImageFont.load_default()
    draw.rectangle((0, 0, board_width, header_height), fill=(35, 38, 45))
    draw.text((args.margin, 26), HEADER, fill="white", font=font)

    manifest_sources: list[dict[str, object]] = []
    for index, (label, path) in enumerate(args.item):
        row, column = divmod(index, args.columns)
        x = args.margin + column * (args.cell_width + args.margin)
        y = header_height + args.margin + row * (
            args.cell_height + label_height + args.margin
        )

        with Image.open(path) as source:
            source = ImageOps.exif_transpose(source).convert("RGB")
            original_size = [source.width, source.height]
            fitted = ImageOps.contain(
                source, (args.cell_width, args.cell_height), Image.Resampling.LANCZOS
            )
            paste_x = x + (args.cell_width - fitted.width) // 2
            paste_y = y + (args.cell_height - fitted.height) // 2
            board.paste(fitted, (paste_x, paste_y))

        draw.rectangle(
            (x, y, x + args.cell_width, y + args.cell_height),
            outline=(70, 75, 84),
            width=2,
        )
        draw.text(
            (x, y + args.cell_height + 10),
            f"Image {index + 1}: {label}",
            fill=(20, 20, 20),
            font=font,
        )
        manifest_sources.append(
            {
                "image_index": index + 1,
                "label": label,
                "path": str(path),
                "sha256": sha256(path),
                "original_size": original_size,
                "operation": "aspect-ratio-preserving contain; no crop; no content edit",
            }
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    board.save(out, format="PNG")
    manifest_path = out.with_suffix(".manifest.json")
    manifest = {
        "artifact_kind": "local_reference_board_input_only",
        "not_model_generated": True,
        "not_final_artwork": True,
        "warning": HEADER,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "output": str(out),
        "output_sha256": sha256(out),
        "sources": manifest_sources,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print(f"Wrote local input reference board: {out}")
    print(f"Wrote source manifest: {manifest_path}")
    print(HEADER)
    print(str(out.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
