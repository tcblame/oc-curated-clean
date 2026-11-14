#!/usr/bin/env python3
"""Regression tests for local edit crop/composite protection."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from PIL import Image


TOOL_PATH = Path(__file__).resolve().parent / "局部编辑裁剪回贴.py"
SPEC = importlib.util.spec_from_file_location("local_edit_crop_composite", TOOL_PATH)
assert SPEC is not None and SPEC.loader is not None
TOOL = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = TOOL
SPEC.loader.exec_module(TOOL)


class LocalEditCropCompositeTests(unittest.TestCase):
    def make_source(self, root: Path, size: tuple[int, int] = (40, 30)) -> Path:
        source = root / "source.png"
        image = Image.new("RGBA", size)
        pixels = image.load()
        for y in range(size[1]):
            for x in range(size[0]):
                pixels[x, y] = ((x * 7) % 256, (y * 11) % 256, (x + y) % 256, 255)
        image.save(source)
        return source

    def test_crop_padding_is_clipped_at_edges(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            crop = root / "crop.png"
            manifest = TOOL.prepare_edit_crop(source, crop, [0, 2, 8, 7], padding=5)
            self.assertEqual(manifest["crop"]["box"], {"x": 0, "y": 0, "width": 13, "height": 14})
            self.assertEqual(manifest["crop"]["padding_clipped"], {"left": 0, "top": 2, "right": 5, "bottom": 5})
            with Image.open(crop) as image:
                self.assertEqual(image.size, (13, 14))

    def test_rejects_out_of_bounds_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            with self.assertRaises(ValueError):
                TOOL.prepare_edit_crop(source, root / "crop.png", [35, 0, 8, 8], padding=2)

    def test_returned_size_drift_is_normalized_and_outside_is_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            edited = root / "edited.jpg"
            # Deliberately use a different size and format to model provider drift.
            Image.new("RGB", (17, 13), (230, 20, 40)).save(edited, quality=95)
            output = root / "composite.png"
            result = TOOL.composite_edit_result(
                source,
                edited,
                output,
                [10, 8, 12, 9],
                crop_box=[7, 5, 18, 15],
                feather=0,
            )
            self.assertTrue(result["pixel_integrity"]["outside_target_unchanged"])
            self.assertEqual(result["pixel_integrity"]["outside_target_changed_pixel_count"], 0)
            self.assertTrue(result["normalization"]["size_drift_corrected"])
            with Image.open(source) as before, Image.open(output) as after:
                self.assertEqual(before.size, after.size)
                for y in range(before.height):
                    for x in range(before.width):
                        if 10 <= x < 22 and 8 <= y < 17:
                            continue
                        self.assertEqual(before.convert("RGBA").getpixel((x, y)), after.convert("RGBA").getpixel((x, y)))

    def test_feather_never_writes_outside_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            edited = root / "edited.png"
            Image.new("RGBA", (12, 12), (10, 240, 50, 255)).save(edited)
            output = root / "composite.png"
            result = TOOL.composite_edit_result(
                source, edited, output, [12, 10, 8, 7], feather=3
            )
            self.assertTrue(result["pixel_integrity"]["outside_target_unchanged"])

    def test_integrity_check_includes_target_right_and_bottom_edges(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            with Image.open(source) as opened:
                before = opened.convert("RGBA")
            after = before.copy()
            after.putpixel((22, 17), (255, 0, 0, 255))
            unchanged, changed = TOOL._outside_equal(before, after, TOOL.Box(10, 8, 12, 9))
            self.assertFalse(unchanged)
            self.assertEqual(changed, 1)

    def test_rejects_lossy_or_mismatched_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            edited = root / "edited.png"
            Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(edited)
            with self.assertRaises(ValueError):
                TOOL.composite_edit_result(source, edited, root / "out.jpg", [2, 2, 4, 4])

    def test_lossless_webp_keeps_outside_pixels(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            edited = root / "edited.png"
            Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(edited)
            output = root / "out.webp"
            result = TOOL.composite_edit_result(
                source, edited, output, [2, 2, 4, 4], output_format="WEBP"
            )
            self.assertTrue(result["pixel_integrity"]["outside_target_unchanged"])

    def test_rgb_source_keeps_rgb_output_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.png"
            Image.new("RGB", (20, 16), (40, 50, 60)).save(source)
            edited = root / "edited.png"
            Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(edited)
            output = root / "out.png"
            result = TOOL.composite_edit_result(source, edited, output, [2, 2, 4, 4])
            self.assertEqual(result["composite"]["output_mode"], "RGB")
            self.assertTrue(result["pixel_integrity"]["outside_target_unchanged"])
            with Image.open(output) as opened:
                self.assertEqual(opened.mode, "RGB")

    def test_existing_outputs_are_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            crop = root / "crop.png"
            crop.write_bytes(b"keep")
            with self.assertRaises(ValueError):
                TOOL.prepare_edit_crop(source, crop, [2, 2, 4, 4])

    def test_crop_cli_prints_real_artifact_path_as_final_line(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            crop = root / "crop.png"
            manifest = root / "crop.json"
            argv = [
                "局部编辑裁剪回贴.py",
                "crop",
                "--input",
                str(source),
                "--output",
                str(crop),
                "--box",
                "2",
                "2",
                "8",
                "8",
                "--manifest",
                str(manifest),
            ]
            stdout = io.StringIO()
            with mock.patch.object(TOOL.sys, "argv", argv), redirect_stdout(stdout):
                self.assertEqual(TOOL.main(), 0)
            self.assertEqual(stdout.getvalue().splitlines()[-1], str(crop.resolve()))

    def test_composite_cli_prints_real_artifact_path_as_final_line(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.make_source(root)
            edited = root / "edited.png"
            Image.new("RGBA", (8, 8), (10, 20, 30, 255)).save(edited)
            output = root / "out.png"
            manifest = root / "out.json"
            argv = [
                "局部编辑裁剪回贴.py",
                "composite",
                "--input",
                str(source),
                "--edited-crop",
                str(edited),
                "--output",
                str(output),
                "--target-box",
                "2",
                "2",
                "8",
                "8",
                "--manifest",
                str(manifest),
            ]
            stdout = io.StringIO()
            with mock.patch.object(TOOL.sys, "argv", argv), redirect_stdout(stdout):
                self.assertEqual(TOOL.main(), 0)
            self.assertEqual(stdout.getvalue().splitlines()[-1], str(output.resolve()))


if __name__ == "__main__":
    unittest.main()
