#!/usr/bin/env python3
"""Validate fixed dimensions and transparency properties of visual assets."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageOps


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def parse_rgb(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) != 6:
        raise argparse.ArgumentTypeError("key color must use RRGGBB")
    try:
        return tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("key color must use hexadecimal RRGGBB") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a registered visual asset PNG.")
    parser.add_argument("--path", required=True, type=Path)
    parser.add_argument("--width", required=True, type=int)
    parser.add_argument("--height", required=True, type=int)
    parser.add_argument("--mode", choices=("transparent", "opaque", "source"), required=True)
    parser.add_argument("--key-color", type=parse_rgb)
    parser.add_argument("--key-tolerance", type=int, default=18)
    args = parser.parse_args()

    path = args.path.expanduser().resolve()
    errors: list[str] = []
    warnings: list[str] = []
    metrics: dict[str, object] = {}
    if not path.is_file() or path.suffix.lower() != ".png":
        errors.append("path must be an existing PNG")
    else:
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened)
            metrics["format"] = opened.format
            metrics["mode"] = image.mode
            metrics["size"] = [image.width, image.height]
            if (image.width, image.height) != (args.width, args.height):
                errors.append(
                    f"expected {args.width}x{args.height}, got {image.width}x{image.height}"
                )

            rgba = image.convert("RGBA")
            alpha = rgba.getchannel("A")
            alpha_values = list(alpha.getdata())
            opaque_pixels = sum(1 for value in alpha_values if value > 8)
            total_pixels = max(1, len(alpha_values))
            coverage = opaque_pixels / total_pixels
            metrics["nontransparent_coverage"] = round(coverage, 6)

            if args.mode == "transparent":
                if "A" not in image.getbands():
                    errors.append("transparent asset has no alpha channel")
                corners = [
                    alpha.getpixel((0, 0)),
                    alpha.getpixel((image.width - 1, 0)),
                    alpha.getpixel((0, image.height - 1)),
                    alpha.getpixel((image.width - 1, image.height - 1)),
                ]
                metrics["corner_alpha"] = corners
                if any(value > 8 for value in corners):
                    errors.append("all four corners must be transparent")
                if not 0.01 <= coverage <= 0.90:
                    errors.append("transparent subject coverage must be between 1% and 90%")
            elif args.mode == "opaque" and any(value < 250 for value in alpha_values):
                errors.append("opaque scene plate contains transparent pixels")

            if args.key_color is not None:
                key_r, key_g, key_b = args.key_color
                tolerance = max(0, min(255, args.key_tolerance))
                residual = 0
                for red, green, blue, alpha_value in rgba.getdata():
                    if alpha_value <= 8:
                        continue
                    if (
                        abs(red - key_r) <= tolerance
                        and abs(green - key_g) <= tolerance
                        and abs(blue - key_b) <= tolerance
                    ):
                        residual += 1
                residual_ratio = residual / total_pixels
                metrics["opaque_key_residual_ratio"] = round(residual_ratio, 8)
                if residual_ratio > 0.001:
                    errors.append("visible key-color residual exceeds 0.1% of canvas")

    result = {
        "status": "pass" if not errors else "fail",
        "path": str(path),
        "sha256": sha256(path) if path.is_file() else None,
        "metrics": metrics,
        "warnings": warnings,
        "errors": errors,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
