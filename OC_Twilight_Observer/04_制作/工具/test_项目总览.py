import json
import os
import tempfile
import unittest
from pathlib import Path

from PIL import Image

import 视觉状态 as assets
import 项目总览 as overview

BAG = "03_资产/物件/PROP-X-BAG_书包"


class OverviewTests(unittest.TestCase):
    def image(self, root, relative, color, day):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (4, 4), color).save(path)
        os.utime(path, (day * 86400 + 1_780_000_000,) * 2)
        return path

    def test_marks_images_made_with_old_asset_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = self.image(root, f"{BAG}/源图/拒绝/旧书包.png", (1, 0, 0), 0)
            new = self.image(root, f"{BAG}/源图/用户同意/新书包.png", (2, 0, 0), 10)
            (root / "03_资产").mkdir(exist_ok=True)
            (root / "03_资产/世界台账.json").write_text(json.dumps({"entries": [{
                "id": "PROP-X-BAG", "kind": "object", "name": "书包", "aliases": ["书包"], "status": "approved",
                "reference": f"{BAG}/源图/用户同意/新书包.png"}]}, ensure_ascii=False), encoding="utf-8")
            with_old = self.image(root, "02_故事/S1_测试/图片/AI同意/旧参考.png", (3, 0, 0), 12)
            with_new = self.image(root, "02_故事/S1_测试/图片/AI同意/新参考.png", (4, 0, 0), 12)
            legacy = self.image(root, "02_故事/S1_测试/图片/用户同意/早期.png", (5, 0, 0), 5)
            (root / "02_故事/S1_测试/脚本.md").write_text("未央背着书包出门", encoding="utf-8")
            dep = lambda path: [{"path": assets.project_relative(root, path), "sha256": assets.sha256_file(path)}]
            registry = {"schema": assets.STATUS_SCHEMA, "assets": [
                {"path": assets.project_relative(root, with_old), "status": "ai_accepted", "user_verdict": "pending", "dependencies": dep(old)},
                {"path": assets.project_relative(root, with_new), "status": "ai_accepted", "user_verdict": "pending", "dependencies": dep(new)},
                {"path": assets.project_relative(root, legacy), "status": "user_accepted", "user_verdict": "accepted", "dependencies": []},
            ]}
            assets.save_registry(root, registry)
            text = overview.build(root)
            self.assertIn("旧参考.png：书包用的是旧版参考", text)
            self.assertNotIn("新参考.png：", text)
            self.assertIn("早期.png：书包可能是旧设计", text)
            self.assertIn("| S1_测试 | 1 | 2 | 0 | 0 | 2 |", text)


if __name__ == "__main__":
    unittest.main()
