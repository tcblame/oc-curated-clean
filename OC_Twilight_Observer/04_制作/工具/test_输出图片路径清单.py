from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote


SCRIPT = Path(__file__).with_name("输出图片路径清单.py")


class PathManifestTests(unittest.TestCase):
    @unittest.skipUnless(os.name != "nt" and shutil.which("wslpath"), "需要 WSL 路径转换")
    def test_windows_drive_preview_and_file_uri_resolve_to_one_existing_image(self) -> None:
        # Use an actual mounted-drive file: this checks the Windows/WSL boundary,
        # including Chinese, spaces and a literal percent escape in the name.
        with tempfile.TemporaryDirectory(prefix="路径 空格_", dir=SCRIPT.parent) as tmp:
            image = Path(tmp) / "原图%20.png"
            image.write_bytes(b"path contract only")
            windows_path = subprocess.run(
                ["wslpath", "-w", str(image)], check=True, capture_output=True, text=True
            ).stdout.strip()
            if windows_path.startswith("\\\\"):
                self.skipTest("测试文件不在 Windows 挂载盘")
            slash_path = windows_path.replace("\\", "/")
            variants = [windows_path, slash_path, "/" + slash_path, "file:///" + quote(slash_path, safe="/:")]
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"model_original": variants}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(manifest)], check=True, capture_output=True, text=True
            )
            self.assertEqual(result.stdout.splitlines().count(str(image.resolve())), 1)
            self.assertNotIn("/C:/", result.stdout)
            self.assertNotIn("/D:/", result.stdout)

    def test_local_file_uri_keeps_escaped_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "原图 空格%20.png"
            image.write_bytes(b"path contract only")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"model_original": image.as_uri()}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(manifest)], check=True, capture_output=True, text=True
            )
            self.assertIn(str(image.resolve()), result.stdout.splitlines())

    @unittest.skipIf(os.name == "nt", "仅检查 Linux 下的混合 UNC 拒绝")
    def test_rejects_mixed_wsl_unc_and_windows_drive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(
                json.dumps({"model_original": r"\\wsl$\Ubuntu-24.04\C:\Users\15875\image.png"}),
                encoding="utf-8",
            )
            result = subprocess.run([sys.executable, str(SCRIPT), str(manifest)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("不混拼 Windows 盘符", result.stderr)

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
        if not composite.is_file():
            self.skipTest("当前精选仓库未包含历史拼接脚本；不属于路径转换回归")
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
