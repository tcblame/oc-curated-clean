#!/usr/bin/env python3
"""Normalize a model/native visual source to a registered fixed canvas.

The operation is deterministic: EXIF transpose, color-mode conversion and one
aspect-ratio-preserving full-canvas resize. It does not invent, erase, repair,
crop or rearrange content. The result is a local derived asset, not a model
output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps


WARNING = "本地尺寸归一资产（LOCAL NORMALIZED ASSET - NOT A MODEL OUTPUT）"
REJECTED_NAMES = {"rejected", "拒绝"}
APPROVED_NAMES = {"approved", "AI同意"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Resize one PNG proportionally to a fixed registered canvas."
    )
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--width", required=True, type=int)
    parser.add_argument("--height", required=True, type=int)
    parser.add_argument(
        "--mode", choices=("preserve", "opaque", "transparent"), default="preserve"
    )
    args = parser.parse_args()

    source = args.input.expanduser().resolve()
    out = args.out.expanduser().resolve()
    supported_inputs = {".png", ".jpg", ".jpeg", ".webp"}
    if not source.is_file() or source.suffix.lower() not in supported_inputs:
        parser.error(f"input must be an existing PNG, JPEG, or WebP: {source}")
    if out.suffix.lower() != ".png":
        parser.error("output must be a PNG")
    if args.width < 256 or args.height < 256:
        parser.error("target dimensions must each be at least 256")
    if REJECTED_NAMES & {part.lower() for part in source.parts}:
        parser.error("rejected images may not be normalization sources")
    out_parts = {part.lower() for part in out.parts}
    if (APPROVED_NAMES | REJECTED_NAMES) & out_parts:
        parser.error("this tool never writes directly to approved or rejected")
    if out.exists():
        parser.error(f"output already exists: {out}")

    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened)
        source_size = [image.width, image.height]
        source_ratio = image.width / image.height
        target_ratio = args.width / args.height
        if abs(source_ratio - target_ratio) > 0.0001:
            parser.error(
                "input and target aspect ratios differ; cropping or padding is not allowed"
            )
        if args.mode == "opaque":
            image = image.convert("RGB")
        elif args.mode == "transparent":
            image = image.convert("RGBA")
        resized = image.resize((args.width, args.height), Image.Resampling.LANCZOS)
        out.parent.mkdir(parents=True, exist_ok=True)
        resized.save(out, format="PNG")

    manifest = out.with_name(f"{out.stem}_尺寸归一清单.json")
    if manifest.exists():
        out.unlink(missing_ok=True)
        parser.error(f"normalization manifest already exists: {manifest}")
    result = {
        "artifact_kind": "local_normalized_visual_asset",
        "not_model_output": True,
        "not_final_comic": True,
        "warning": WARNING,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": str(source),
        "source_sha256": sha256(source),
        "source_size": source_size,
        "output": str(out),
        "output_sha256": sha256(out),
        "output_size": [args.width, args.height],
        "mode_policy": args.mode,
        "operation": "EXIF transpose; aspect-ratio-preserving full-canvas Lanczos resize; no crop, padding, repair or rearrangement",
    }
    manifest.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Wrote local normalized asset: {out}")
    print(f"Wrote normalization manifest: {manifest}")
    print(WARNING)
    print(str(out.resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
