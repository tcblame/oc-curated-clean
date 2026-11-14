from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("输出图片路径清单.py")


class PathManifestTests(unittest.TestCase):
    def test_prints_existing_paths_one_per_line_and_missing_as_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "原图.png"
            image.write_bytes(b"not decoded; existence is enough for this contract test")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps({"model_original": str(image), "review_crops": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(manifest)],
                check=True,
                capture_output=True,
                text=True,
            )
            output = result.stdout.splitlines()
            self.assertIn(str(image.resolve()), output)
            self.assertIn("审核裁切：", output)
            self.assertIn("无", output)
            self.assertEqual(sum(line == str(image.resolve()) for line in output), 1)

    def test_rejects_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"model_original": str(Path(tmp) / "missing.png")}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(manifest)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)

    def test_client_contract_keeps_artifact_path_as_final_line(self) -> None:
        """The deterministic composite writer must expose its real path last."""
        composite = SCRIPT.parents[1] / "能力探针" / "四格拆分对照" / "拼接" / "固定坐标拼接.py"
        source_dir = Path(tempfile.mkdtemp())
        try:
            from PIL import Image

            sources = {}
            for panel in ("P1", "P2", "P3", "P4"):
                path = source_dir / f"{panel}.png"
                Image.new("RGB", (2, 2), (0, 0, 0)).save(path)
                sources[panel] = path
            output = source_dir / "拼接.png"
            metadata = source_dir / "拼接.json"
            result = subprocess.run(
                [
                    sys.executable,
                    str(composite),
                    "--p1",
                    str(sources["P1"]),
                    "--p2",
                    str(sources["P2"]),
                    "--p3",
                    str(sources["P3"]),
                    "--p4",
                    str(sources["P4"]),
                    "--output",
                    str(output),
                    "--metadata",
                    str(metadata),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout.splitlines()[-1], str(output.resolve()))
        finally:
            import shutil

            shutil.rmtree(source_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
