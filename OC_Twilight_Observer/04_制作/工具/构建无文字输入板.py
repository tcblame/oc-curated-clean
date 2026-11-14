#!/usr/bin/env python3
"""Build a silent, input-only reference board from approved images.

The board deliberately has no visible title, role label, frame, or border. Its
manifest remains the source of truth for the inputs; the PNG is only a local
layout aid and is never model output or final artwork.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps


APPROVED_NAMES = {"approved", "AI同意", "用户同意", "user-approved"}
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def parse_item(value: str) -> tuple[str, Path]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("--item must use ROLE=PATH")
    role, raw_path = value.split("=", 1)
    if not LABEL_RE.fullmatch(role):
        raise argparse.ArgumentTypeError(
            "ROLE must contain only ASCII letters, digits, dot, underscore or hyphen"
        )
    path = Path(raw_path).expanduser().resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"input image does not exist: {path}")
    approved_parts = {name.casefold() for name in APPROVED_NAMES}
    if not approved_parts.intersection(part.casefold() for part in path.parts):
        raise argparse.ArgumentTypeError(f"input must come from an approved directory: {path}")
    return role, path


def output_is_allowed(path: Path) -> bool:
    parts = {part.casefold() for part in path.parts}
    return bool(parts.intersection({"参考板", "输入参考板", "reference-boards", "input-boards"}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--item", action="append", required=True, type=parse_item)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--columns", type=int, default=4)
    parser.add_argument("--cell-size", type=int, default=512)
    parser.add_argument("--gap", type=int, default=24)
    args = parser.parse_args()

    if not 2 <= len(args.item) <= 16:
        parser.error("reference board requires between 2 and 16 approved inputs")
    if not 1 <= args.columns <= 4:
        parser.error("--columns must be between 1 and 4")
    if args.cell_size < 256:
        parser.error("--cell-size must be at least 256")
    if args.gap < 0:
        parser.error("--gap must not be negative")

    out = args.out.expanduser().resolve()
    if out.suffix.lower() != ".png":
        parser.error("--out must use .png")
    if not output_is_allowed(out):
        parser.error("output must be inside a 参考板 or 输入参考板 directory")
    if out.exists():
        parser.error(f"output already exists: {out}")

    rows = math.ceil(len(args.item) / args.columns)
    board_width = args.columns * args.cell_size + (args.columns + 1) * args.gap
    board_height = rows * args.cell_size + (rows + 1) * args.gap
    board = Image.new("RGB", (board_width, board_height), (248, 248, 248))
    manifest_sources: list[dict[str, object]] = []

    for index, (role, path) in enumerate(args.item):
        row, column = divmod(index, args.columns)
        x = args.gap + column * (args.cell_size + args.gap)
        y = args.gap + row * (args.cell_size + args.gap)
        with Image.open(path) as source:
            source = ImageOps.exif_transpose(source).convert("RGB")
            original_size = [source.width, source.height]
            fitted = ImageOps.contain(
                source, (args.cell_size, args.cell_size), Image.Resampling.LANCZOS
            )
            paste_x = x + (args.cell_size - fitted.width) // 2
            paste_y = y + (args.cell_size - fitted.height) // 2
            board.paste(fitted, (paste_x, paste_y))
        manifest_sources.append(
            {
                "image_index": index + 1,
                "label": role,
                "path": str(path),
                "sha256": sha256(path),
                "original_size": original_size,
                "operation": "aspect-ratio-preserving contain; no crop; no content edit",
            }
        )

    out.parent.mkdir(parents=True, exist_ok=True)
    board.save(out, format="PNG")
    manifest = {
        "artifact_kind": "local_reference_board_input_only",
        "not_model_generated": True,
        "not_final_artwork": True,
        "warning": "LOCAL REFERENCE BOARD - INPUT ONLY - NOT MODEL OUTPUT; no visible text or borders",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "output": str(out),
        "output_sha256": sha256(out),
        "sources": manifest_sources,
    }
    out.with_suffix(".manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Wrote silent local input reference board: {out}")
    print(f"Wrote source manifest: {out.with_suffix('.manifest.json')}")
    print(str(out.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
