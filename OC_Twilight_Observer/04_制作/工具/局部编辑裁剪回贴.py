#!/usr/bin/env python3
"""Prepare a padded local edit crop and safely paste the edited crop back.

The remote edit result is still model output.  This module only performs
deterministic local preparation and compositing.  By default the inner target
box is pasted while the surrounding context is used only to hide the seam.
It never overwrites an input and writes a JSON manifest with SHA-256 and an
explicit proof that pixels outside the target box are unchanged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps


SCHEMA = "twilight.local-edit-crop-composite/v1"
WARNING = (
    "本地裁剪/回贴是后处理（LOCAL CROP/COMPOSITE - NOT A MODEL OUTPUT）；"
    "只有远程编辑接口返回的裁剪图才是模型生成。"
)
SUPPORTED_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
BOX_KEYS = ("x", "y", "width", "height")


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def as_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}

    def tuple(self) -> tuple[int, int, int, int]:
        return self.x, self.y, self.right, self.bottom


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _read_box(raw: object, label: str) -> Box:
    if isinstance(raw, dict):
        if any(key not in raw for key in BOX_KEYS):
            raise ValueError(f"{label} 必须包含 x、y、width、height。")
        values = [raw[key] for key in BOX_KEYS]
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        values = list(raw)
    else:
        raise ValueError(f"{label} 必须是 [x, y, width, height] 或对象。")
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise ValueError(f"{label} 的坐标和尺寸必须是整数。")
    box = Box(*values)
    if box.width <= 0 or box.height <= 0:
        raise ValueError(f"{label} 的 width 和 height 必须大于 0。")
    return box


def _validate_inside(box: Box, size: tuple[int, int], label: str) -> None:
    width, height = size
    if box.x < 0 or box.y < 0 or box.right > width or box.bottom > height:
        raise ValueError(
            f"{label} 越界：{box.as_dict()}，画布为 {width}x{height}。"
        )


def _expand_and_clip(target: Box, padding: int, size: tuple[int, int]) -> Box:
    if isinstance(padding, bool) or not isinstance(padding, int) or padding < 0:
        raise ValueError("padding 必须是非负整数。")
    width, height = size
    left = max(0, target.x - padding)
    top = max(0, target.y - padding)
    right = min(width, target.right + padding)
    bottom = min(height, target.bottom + padding)
    return Box(left, top, right - left, bottom - top)


def _box_relative(inner: Box, outer: Box) -> Box:
    return Box(inner.x - outer.x, inner.y - outer.y, inner.width, inner.height)


def _resample_filter(name: str) -> Image.Resampling:
    values = {
        "nearest": Image.Resampling.NEAREST,
        "bilinear": Image.Resampling.BILINEAR,
        "bicubic": Image.Resampling.BICUBIC,
        "lanczos": Image.Resampling.LANCZOS,
    }
    try:
        return values[name.lower()]
    except KeyError as exc:
        raise ValueError("resample 只能是 nearest、bilinear、bicubic 或 lanczos。") from exc


def _validate_image_path(path: Path, label: str) -> None:
    if not path.is_file() or path.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise ValueError(f"{label} 必须是现有 PNG、JPEG 或 WebP：{path}")


def _draw_box(draw: ImageDraw.ImageDraw, box: Box, fill: int | tuple[int, ...]) -> None:
    """Draw a half-open pixel box with Pillow's inclusive rectangle API."""

    draw.rectangle(
        (box.x, box.y, box.right - 1, box.bottom - 1),
        fill=fill,
    )


def _save_png(image: Image.Image, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG")


def prepare_edit_crop(
    source: Path,
    crop_output: Path,
    target_box: Box | dict[str, int] | list[int] | tuple[int, int, int, int],
    *,
    padding: int = 64,
    project_root: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a padded crop and return its traceable manifest fragment."""

    source = source.resolve()
    crop_output = crop_output.resolve()
    target = target_box if isinstance(target_box, Box) else _read_box(target_box, "target_box")
    _validate_image_path(source, "source")
    if crop_output == source:
        raise ValueError("crop_output 不能覆盖 source。")
    if crop_output.suffix.lower() != ".png":
        raise ValueError("crop_output 必须使用 .png，避免文件扩展名与真实 PNG 格式不一致。")
    if not overwrite and crop_output.exists():
        raise ValueError(f"拒绝覆盖已有裁剪输入：{crop_output}")
    with Image.open(source) as opened:
        source_image = ImageOps.exif_transpose(opened).convert("RGBA")
        source_size = source_image.size
        _validate_inside(target, source_size, "target_box")
        context = _expand_and_clip(target, padding, source_size)
        crop = source_image.crop(context.tuple())
        _save_png(crop, crop_output)
        crop_size = crop.size
        source_mode = opened.mode
        source_format = (opened.format or source.suffix.lstrip(".")).upper()
    return {
        "source": {
            "path": str(source),
            "sha256": sha256_file(source),
            "size": list(source_size),
            "format": source_format,
            "mode": source_mode,
        },
        "crop": {
            "path": str(crop_output),
            "sha256": sha256_file(crop_output),
            "box": context.as_dict(),
            "size": list(crop_size),
            "padding_requested": padding,
            "padding_clipped": {
                "left": target.x - context.x,
                "top": target.y - context.y,
                "right": context.right - target.right,
                "bottom": context.bottom - target.bottom,
            },
        },
        "target_box": target.as_dict(),
        "warning": WARNING,
    }


def _feather_mask(size: tuple[int, int], target: Box, feather: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    _draw_box(draw, target, 255)
    if feather:
        # Blur the binary target mask, then restore full opacity in its inner
        # rectangle. This keeps the requested target fully editable while
        # limiting the blend to a narrow border around it.
        blurred = mask.filter(ImageFilter.GaussianBlur(feather))
        inner = Box(
            min(size[0], target.x + feather),
            min(size[1], target.y + feather),
            max(0, target.width - 2 * feather),
            max(0, target.height - 2 * feather),
        )
        if inner.width > 0 and inner.height > 0:
            _draw_box(ImageDraw.Draw(blurred), inner, 255)
        return blurred
    return mask


def _resize_to_box(image: Image.Image, size: tuple[int, int], resample: str) -> Image.Image:
    if image.size == size:
        return image.convert("RGBA")
    return image.convert("RGBA").resize(size, _resample_filter(resample))


def _outside_equal(before: Image.Image, after: Image.Image, target: Box) -> tuple[bool, int]:
    before_rgba = before.convert("RGBA")
    after_rgba = after.convert("RGBA")
    diff_rgb = ImageChops.difference(
        before_rgba.convert("RGB"), after_rgba.convert("RGB")
    )
    diff_alpha = ImageChops.difference(
        before_rgba.getchannel("A"), after_rgba.getchannel("A")
    )
    # Use separate RGB and alpha masks. Pillow's RGBA getbbox can ignore RGB
    # differences when the alpha channel is zero, which would hide a changed
    # opaque pixel whose alpha stayed equal.
    outside_mask_rgb = Image.new("RGB", before_rgba.size, (255, 255, 255))
    outside_mask_alpha = Image.new("L", before_rgba.size, 255)
    _draw_box(ImageDraw.Draw(outside_mask_rgb), target, (0, 0, 0))
    _draw_box(ImageDraw.Draw(outside_mask_alpha), target, 0)
    outside_rgb = ImageChops.multiply(diff_rgb, outside_mask_rgb)
    outside_alpha = ImageChops.multiply(diff_alpha, outside_mask_alpha)
    extrema = outside_rgb.getbbox() or outside_alpha.getbbox()
    if extrema is None:
        return True, 0
    count = 0
    for rgb_pixel, alpha_pixel in zip(outside_rgb.getdata(), outside_alpha.getdata()):
        if rgb_pixel != (0, 0, 0) or alpha_pixel != 0:
            count += 1
    return False, count


def composite_edit_result(
    source: Path,
    edited_crop: Path,
    output: Path,
    target_box: Box | dict[str, int] | list[int] | tuple[int, int, int, int],
    *,
    crop_box: Box | dict[str, int] | list[int] | tuple[int, int, int, int] | None = None,
    feather: int = 0,
    resample: str = "lanczos",
    output_format: str = "PNG",
    locked_boxes: list[Box | dict[str, int] | list[int] | tuple[int, int, int, int]] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Paste the target area from an edited crop back into an immutable source.

    ``edited_crop`` may be any returned size. It is normalized to the target
    dimensions deterministically. If ``crop_box`` is omitted, it is assumed to
    be the target box; callers using a padded crop should pass the original
    crop box so the target is mapped correctly.
    """

    source = source.resolve()
    edited_crop = edited_crop.resolve()
    output = output.resolve()
    target = target_box if isinstance(target_box, Box) else _read_box(target_box, "target_box")
    if crop_box is None:
        context = target
    else:
        context = crop_box if isinstance(crop_box, Box) else _read_box(crop_box, "crop_box")
    if feather < 0 or isinstance(feather, bool):
        raise ValueError("feather 必须是非负整数。")
    _validate_image_path(source, "source")
    _validate_image_path(edited_crop, "edited_crop")
    if output == source or output == edited_crop:
        raise ValueError("output 不能覆盖 source 或 edited_crop。")
    output_format = output_format.upper()
    if output_format not in {"PNG", "WEBP"}:
        raise ValueError("output_format 只能是无损 PNG 或 WEBP；JPEG 无法保证目标外像素逐像素不变。")
    expected_suffix = ".png" if output_format == "PNG" else ".webp"
    if output.suffix.lower() != expected_suffix:
        raise ValueError(f"output 使用 {output_format} 时必须使用 {expected_suffix} 扩展名。")
    if not overwrite and output.exists():
        raise ValueError(f"拒绝覆盖已有回贴输出：{output}")
    manifest_path = output.with_name(f"{output.stem}_局部编辑回贴清单.json")
    if not overwrite and manifest_path.exists():
        raise ValueError(f"拒绝覆盖已有回贴清单：{manifest_path}")

    with Image.open(source) as opened_source:
        source_image = ImageOps.exif_transpose(opened_source).convert("RGBA")
        source_size = source_image.size
        _validate_inside(target, source_size, "target_box")
        _validate_inside(context, source_size, "crop_box")
        if target.x < context.x or target.y < context.y or target.right > context.right or target.bottom > context.bottom:
            raise ValueError("target_box 必须完全位于 crop_box 内。")
        with Image.open(edited_crop) as opened_edit:
            edited = ImageOps.exif_transpose(opened_edit).convert("RGBA")
            edited_format = (opened_edit.format or edited_crop.suffix.lstrip(".")).upper()
            edited_size = edited.size
            target_in_crop = _box_relative(target, context)
            normalized = _resize_to_box(edited, (context.width, context.height), resample)
            patch = normalized.crop(target_in_crop.tuple())
        result = source_image.copy()
        mask = _feather_mask(source_size, target, feather)
        # Paste only within target. The alpha mask is intentionally clipped to
        # the target, so no context pixel can be modified by a padded crop.
        target_mask = Image.new("L", source_size, 0)
        target_mask.paste(mask.crop(target.tuple()), target.tuple())
        patch_canvas = Image.new("RGBA", source_size, (0, 0, 0, 0))
        patch_canvas.alpha_composite(patch, (target.x, target.y))
        result = Image.composite(patch_canvas, result, target_mask)
        normalized_locked_boxes: list[Box] = []
        for index, raw_box in enumerate(locked_boxes or []):
            lock = raw_box if isinstance(raw_box, Box) else _read_box(raw_box, f"locked_boxes[{index}]")
            _validate_inside(lock, source_size, f"locked_boxes[{index}]")
            normalized_locked_boxes.append(lock)
            # Restore source pixels after the model patch. This is the
            # deterministic guard for face, clothing, background and stars
            # that may fall inside a broad hair target rectangle.
            result.paste(source_image.crop(lock.tuple()), lock.tuple())
        output.parent.mkdir(parents=True, exist_ok=True)
        # Keep the common source modes. Less common palette/grayscale modes
        # stay RGBA so the edited pixels are not quantized unexpectedly.
        result_to_save = result.convert("RGB") if opened_source.mode == "RGB" else result
        save_kwargs = {"lossless": True} if output_format == "WEBP" else {}
        result_to_save.save(output, format=output_format, **save_kwargs)
        # Verify the encoded file, not only the in-memory image. This catches a
        # provider/library encoder that silently changes pixels despite the
        # lossless output policy.
        with Image.open(output) as saved_output:
            saved_image = ImageOps.exif_transpose(saved_output).convert("RGBA")
            unchanged, changed_pixels = _outside_equal(source_image, saved_image, target)
        if not unchanged:
            raise ValueError(
                "编码后的回贴输出改变了目标框外像素；已拒绝生成可交付清单，请使用无损 PNG。"
            )
        source_mode = opened_source.mode
        source_format = (opened_source.format or source.suffix.lstrip(".")).upper()

    manifest = {
        "schema": SCHEMA,
        "artifact_kind": "local_edit_composite",
        "not_model_output": True,
        "not_final_comic": True,
        "warning": WARNING,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "path": str(source),
            "sha256": sha256_file(source),
            "size": list(source_size),
            "format": source_format,
            "mode": source_mode,
        },
        "edited_crop": {
            "path": str(edited_crop),
            "sha256": sha256_file(edited_crop),
            "size": list(edited_size),
            "format": edited_format,
        },
        "crop_box": context.as_dict(),
        "target_box": target.as_dict(),
        "locked_boxes": [box.as_dict() for box in normalized_locked_boxes],
        "normalization": {
            "returned_crop_size": list(edited_size),
            "normalized_crop_size": [context.width, context.height],
            "resample": resample,
            "size_drift_corrected": edited.size != (context.width, context.height),
        },
        "composite": {
            "feather": feather,
            "operation": "replace target_box only; crop context never pasted",
            "output": str(output),
            "output_sha256": sha256_file(output),
            "output_size": list(source_size),
            "output_mode": result_to_save.mode,
            "output_format": output_format,
            "mode_policy": "preserve RGB/RGBA source mode; other modes use RGBA",
        },
        "pixel_integrity": {
            "outside_target_unchanged": unchanged,
            "outside_target_changed_pixel_count": changed_pixels,
            "target_area_pixel_count": target.width * target.height,
            "proof": "RGBA pixel comparison between source and composite outside target_box",
        },
    }
    locked_changed: list[dict[str, Any]] = []
    with Image.open(source) as source_opened, Image.open(output) as output_opened:
        source_rgba = ImageOps.exif_transpose(source_opened).convert("RGBA")
        output_rgba = ImageOps.exif_transpose(output_opened).convert("RGBA")
        for lock in normalized_locked_boxes:
            before = source_rgba.crop(lock.tuple())
            after = output_rgba.crop(lock.tuple())
            diff = ImageChops.difference(before, after)
            changed = 0
            for pixel in diff.getdata():
                if pixel != (0, 0, 0, 0):
                    changed += 1
            locked_changed.append({"box": lock.as_dict(), "changed_pixel_count": changed})
    manifest["pixel_integrity"]["locked_boxes_unchanged"] = all(item["changed_pixel_count"] == 0 for item in locked_changed)
    manifest["pixel_integrity"]["locked_box_checks"] = locked_changed
    manifest["manifest"] = str(manifest_path)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="局部编辑裁剪与安全回贴工具")
    sub = parser.add_subparsers(dest="command", required=True)

    crop_parser = sub.add_parser("crop", help="从原图创建带上下文的编辑裁剪输入")
    crop_parser.add_argument("--input", required=True, type=Path)
    crop_parser.add_argument("--output", required=True, type=Path)
    crop_parser.add_argument("--box", required=True, nargs=4, type=int, metavar=("X", "Y", "W", "H"))
    crop_parser.add_argument("--padding", type=int, default=64)
    crop_parser.add_argument("--manifest", type=Path)
    crop_parser.add_argument("--force", action="store_true")

    composite_parser = sub.add_parser("composite", help="把编辑结果只回贴到目标区域")
    composite_parser.add_argument("--input", required=True, type=Path)
    composite_parser.add_argument("--edited-crop", required=True, type=Path)
    composite_parser.add_argument("--output", required=True, type=Path)
    composite_parser.add_argument("--target-box", required=True, nargs=4, type=int, metavar=("X", "Y", "W", "H"))
    composite_parser.add_argument("--crop-box", nargs=4, type=int, metavar=("X", "Y", "W", "H"))
    composite_parser.add_argument("--feather", type=int, default=0)
    composite_parser.add_argument("--resample", choices=("nearest", "bilinear", "bicubic", "lanczos"), default="lanczos")
    composite_parser.add_argument("--format", dest="output_format", choices=("PNG", "WEBP"), default="PNG")
    composite_parser.add_argument("--locked-box", action="append", nargs=4, type=int, metavar=("X", "Y", "W", "H"), help="要从源图恢复的锁定矩形；可重复")
    composite_parser.add_argument("--manifest", type=Path)
    composite_parser.add_argument("--force", action="store_true")

    args = parser.parse_args()
    try:
        if args.command == "crop":
            result = prepare_edit_crop(args.input, args.output, args.box, padding=args.padding, overwrite=args.force)
            manifest_path = args.manifest or args.output.with_name(f"{args.output.stem}_编辑裁剪清单.json")
            if manifest_path.exists() and not args.force:
                raise ValueError(f"拒绝覆盖已有清单：{manifest_path}")
            manifest = {
                "schema": SCHEMA,
                "artifact_kind": "local_edit_crop",
                "not_model_output": True,
                "warning": WARNING,
                "created_at": datetime.now(timezone.utc).isoformat(),
                **result,
                "manifest": str(manifest_path.resolve()),
            }
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"编辑裁剪输入：{args.output.resolve()}")
            print(f"裁剪清单：{manifest_path.resolve()}")
            print(WARNING)
            # The crop is a local diagnostic/input artifact, not a model
            # output.  Still expose its real path as the final line so shell
            # callers can consume it without parsing labels.
            print(str(args.output.resolve()))
        else:
            result = composite_edit_result(
                args.input,
                args.edited_crop,
                args.output,
                args.target_box,
                crop_box=args.crop_box,
                feather=args.feather,
                resample=args.resample,
                output_format=args.output_format,
                locked_boxes=args.locked_box,
                overwrite=args.force,
            )
            manifest_path = Path(result["manifest"])
            if args.manifest:
                if args.manifest.exists() and not args.force:
                    raise ValueError(f"拒绝覆盖已有清单：{args.manifest}")
                args.manifest.parent.mkdir(parents=True, exist_ok=True)
                args.manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                manifest_path = args.manifest.resolve()
            print(f"局部编辑回贴输出：{args.output.resolve()}")
            print(f"回贴清单：{manifest_path}")
            print(f"目标外像素未改变：{'是' if result['pixel_integrity']['outside_target_unchanged'] else '否'}")
            print(WARNING)
            # Keep the local composite artifact path machine-readable and
            # unambiguous as the final stdout line.
            print(str(args.output.resolve()))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
