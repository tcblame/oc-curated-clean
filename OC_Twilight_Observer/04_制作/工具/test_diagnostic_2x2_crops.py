#!/usr/bin/env python3
"""Regression tests for the deterministic 2×2 diagnostic crop tool."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image


TOOL_PATH = Path(__file__).resolve().parent / "生成四格审核裁切.py"
SPEC = importlib.util.spec_from_file_location("diagnostic_2x2_crops", TOOL_PATH)
assert SPEC is not None and SPEC.loader is not None
TOOL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TOOL)

PROJECT_ROOT = TOOL_PATH.parents[2]


class DiagnosticCropTests(unittest.TestCase):
    def test_uses_actual_even_source_dimensions_and_records_hashes(self) -> None:
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT / "临时文件") as temp:
            root = Path(temp)
            source = root / "model-original.jpg"
            output = root / "crops"
            image = Image.new("RGB", (1254, 1254))
            pixels = image.load()
            for x in range(image.width):
                for y in range(image.height):
                    panel = (0 if x < 627 else 1) + (0 if y < 627 else 2)
                    pixels[x, y] = ((panel + 1) * 50, 20, 10)
            image.save(source, format="JPEG")

            manifest = TOOL.build_diagnostic_crops(
                source, output, project_root=PROJECT_ROOT
            )

            self.assertEqual(manifest["source"]["size"], [1254, 1254])
            self.assertEqual(manifest["split"]["x_split"], 627)
            self.assertEqual(manifest["split"]["y_split"], 627)
            self.assertTrue(manifest["diagnostic_crop_only"])
            self.assertEqual(
                [item["size"] for item in manifest["outputs"]],
                [[627, 627]] * 4,
            )
            self.assertEqual(
                json.loads(
                    (output / "2x2诊断裁切清单.json").read_text(encoding="utf-8")
                )["source"]["sha256"],
                manifest["source"]["sha256"],
            )
            with Image.open(output / "panel4.png") as panel4:
                self.assertEqual(panel4.size, (627, 627))
                # The source is JPEG to mirror the service response, so allow
                # its small compression delta while checking quadrant identity.
                red, green, blue = panel4.getpixel((10, 10))
                self.assertGreaterEqual(red, 190)
                self.assertLessEqual(green, 35)
                self.assertLessEqual(blue, 30)

    def test_rejects_odd_canvas_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory(dir=PROJECT_ROOT / "临时文件") as temp:
            root = Path(temp)
            source = root / "odd.png"
            Image.new("RGB", (1253, 1254), "white").save(source)
            with self.assertRaises(
                ValueError, msg="odd dimensions must not be silently rounded"
            ):
                TOOL.build_diagnostic_crops(
                    source, root / "odd-crops", project_root=PROJECT_ROOT
                )

            even_source = root / "even.png"
            Image.new("RGB", (1024, 1024), "white").save(even_source)
            output = root / "even-crops"
            TOOL.build_diagnostic_crops(
                even_source, output, project_root=PROJECT_ROOT
            )
            with self.assertRaises(
                ValueError, msg="a second run must not mix versions"
            ):
                TOOL.build_diagnostic_crops(
                    even_source, output, project_root=PROJECT_ROOT
                )


if __name__ == "__main__":
    unittest.main()
