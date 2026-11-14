import tempfile
import unittest
from pathlib import Path

from PIL import Image

import 视觉状态 as assets
import 待裁决清单 as checklist


class PendingChecklistTests(unittest.TestCase):
    def test_list_then_batch_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets.save_registry(root, {"schema": assets.STATUS_SCHEMA, "assets": []})
            for name in ("a", "b"):
                path = root / "02_故事/S900_测试/图片/AI同意" / f"{name}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (4, 4), (len(name), 0, 0) if name == "a" else (0, 9, 0)).save(path)
                assets.archive_asset(root, path, "ai_accepted")
            probe = root / "04_制作/能力探针/图片/AI同意/p.png"
            probe.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (4, 4), (0, 0, 7)).save(probe)
            assets.archive_asset(root, probe, "ai_accepted")
            items = checklist.write_list(root)
            self.assertEqual([item["number"] for item in items], [1, 2])
            (root / "原话.md").write_text("1 可以，2 不行", encoding="utf-8")
            with self.assertRaises(ValueError):
                checklist.apply(root, Path("原话.md"), "都可以", [1], [])
            done = checklist.apply(root, Path("原话.md"), "1 可以，2 不行", [1], [2])
            self.assertIn("用户同意", done[0])
            self.assertIn("拒绝", done[1])
            self.assertEqual(checklist.pending_images(root), [])
            from 视觉经验 import load_lessons
            self.assertEqual([lesson["problem"] for lesson in load_lessons(root)], ["1 可以，2 不行"])

    def test_mixed_stays_in_place_and_becomes_lesson(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets.save_registry(root, {"schema": assets.STATUS_SCHEMA, "assets": []})
            path = root / "02_故事/S900_测试/图片/AI同意/a.png"
            path.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (4, 4), (1, 2, 3)).save(path)
            assets.archive_asset(root, path, "ai_accepted")
            checklist.write_list(root)
            (root / "原话.md").write_text("比较像，但是书桌风格有问题", encoding="utf-8")
            checklist.apply(root, Path("原话.md"), "比较像，但是书桌风格有问题", [], [], [1], rule="书桌样式先登记到台账")
            entry = assets.registry_index(assets.load_registry(root))["02_故事/S900_测试/图片/AI同意/a.png"]
            self.assertEqual((entry["user_verdict"], entry["dependency_state"]), ("mixed", "stale"))
            self.assertTrue(path.is_file())
            from 视觉经验 import load_lessons
            lesson = load_lessons(root)[0]
            self.assertEqual((lesson["verdict"], lesson["rule"]), ("mixed", "书桌样式先登记到台账"))
            self.assertIn("S900", lesson["tags"])


if __name__ == "__main__":
    unittest.main()
