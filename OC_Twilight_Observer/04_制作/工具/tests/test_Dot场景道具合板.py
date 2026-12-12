"""用临时 Git 和小色块验证合板来源及两个上传位协议。"""
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot场景道具合板 as board
import Dot私档返修预检 as repair
from 漫画清单存储 import encode


class BoardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.git("init", "-q")
        self.write(".gitignore", b".cache/\n")
        self.scene, self.prop, self.second = "S-SCENE-DOOR", "S-PROP-KEYS", "S-SCENE-TABLE"
        self.assets = {key: self.asset(key, color) for key, color in
                       zip((self.scene, self.prop, self.second), ("red", "blue", "green"), strict=True)}
        self.page = dict(self.asset("S-P01", "yellow"), kind="comic", native_budget_source="budget.json",
                         initial_reference_preparation={"required_image_ids": [self.scene, self.prop],
                                                        "evidence": "evidence.json"})
        self.story = dict(story_id="S", cycle_id="W", reference_image_ids=list(self.assets), base_image_ids=["S-P01"])
        self.data = {"schema_version": 1, "images": [self.page, *self.assets.values()], "stories": [self.story],
                     "schedule": {"dot": {"batch_workflow": {"incremental_work_orders": [{"work_order_id": "W"}]}}}}

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgsign=false", *args], cwd=self.root)

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())

    def asset(self, key, color):
        path = f".cache/dot-private/{key}_v001.png"
        stream = io.BytesIO()
        Image.new("RGB", (24, 16), color).save(stream, format="PNG")
        self.write(path, stream.getvalue())
        return dict(story_id="S", image_id=key, kind="reference", version="v001", width=24, height=16,
                    path=path, identity=board.identity(stream.getvalue()))

    def prepare(self, second=None):
        with patch.object(board, "private_reference_batch", return_value=self.assets):
            return board.prepare(self.root, self.data, "S-P01", second)

    def verify(self, ref):
        board.verify_board(self.root, self.page, self.story, self.assets, ref, repair=True)

    def test_verified_second_scene_and_full_image_bounds(self):
        result, path = self.prepare(self.second)
        self.assertEqual(path.parent, self.root / ".cache/dot-private")
        self.assertEqual(self.git("ls-files", "--", ".cache"), b"")
        self.assertEqual(self.prepare(self.second), (result, path))
        ref = result["repair_reference"]
        self.verify(ref)
        parts = ref["input_board"]["sources"]
        self.assertEqual([r["image_id"] for r in parts], [self.scene, self.second, self.prop])
        self.assertEqual([r["region"] for r in parts], ["左上区", "左下区", "右区"])
        with Image.open(path) as image:
            for part, rgb in zip(parts, ((255, 0, 0), (0, 128, 0), (0, 0, 255)), strict=True):
                x, y, right, bottom = part["box_xyxy"]
                self.assertEqual(image.getpixel((x, y)), rgb)
                self.assertEqual(image.getpixel((right - 1, bottom - 1)), rgb)
                self.assertLessEqual(abs((right - x) - 1.5 * (bottom - y)), 1)
        self.assertNotEqual(self.prepare()[1], path)

    def test_rejects_wrong_sources_and_tampered_file_or_proof(self):
        for key in (self.scene, self.prop, "OTHER-SCENE-DOOR", "S-SCENE-MISSING", "S-P01", "S-OUTFIT-A"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.prepare(key)
        for key in ("S-PROP-WY-BAG-001", "S-OUTFIT-A", "S-P01", "OTHER-PROP-BAG"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                board.page_ids(dict(self.page, initial_reference_preparation={"required_image_ids": [self.scene, key]}),
                               dict(self.story, reference_image_ids=[self.scene, key]))
        result, path = self.prepare()
        ref = result["repair_reference"]
        for key, value in (("image_id", self.second), ("do_not_inherit", "任意"), ("box_xyxy", [0, 1, 2, 3]),
                           ("sha256", "0" * 64), ("path", self.assets[self.prop]["path"])):
            bad = deepcopy(ref)
            bad["input_board"]["sources"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify(bad)
        original = path.read_bytes()
        path.write_bytes(original[:-1] + b"!")
        with self.assertRaisesRegex(ValueError, "实际字节"):
            self.verify(ref)
        with self.assertRaisesRegex(ValueError, "实际字节"):
            self.prepare()
        path.write_bytes(original)
        self.write(self.assets[self.scene]["path"], b"wrong")
        with self.assertRaisesRegex(ValueError, "来源字节"):
            self.verify(ref)

    def test_published_legacy_sources_record_the_computed_blob(self):
        expected, _ = self.prepare()
        for key, asset in self.assets.items():
            name = f"published/{key}.png"
            self.write(name, (self.root / asset["path"]).read_bytes())
            asset["identity"].pop("git_blob")
            asset.update(path=name, release_eligible=True, review_batch={"status": "completed", "batch_id": key})
        self.write(repair.MANIFEST, self.data)
        self.git("add", "--", "published", repair.MANIFEST)
        self.git("commit", "-qm", "published")
        output = io.StringIO()
        with patch.object(board, "ROOT", self.root), patch.object(sys, "argv", ["board", "--image", "S-P01", "--slot", "4"]), \
                redirect_stdout(output):
            board.main()
        payload, path = output.getvalue().splitlines()
        result = json.loads(payload)
        self.assertEqual(Path(path), self.root / result["draft_reference"]["path"])
        self.assertTrue(Path(path).is_file())
        self.assertEqual((result["draft_reference"]["order"], result["repair_reference"]["index"]), (4, 4))
        self.assertIn("附件4", result["prompt_line"])
        self.assertIn("光线", result["prompt_line"])
        self.assertIn("相对尺寸", result["prompt_line"])
        self.assertEqual(result["draft_reference"]["sha256"], expected["draft_reference"]["sha256"])
        for record in result["draft_reference"]["input_board"]["sources"]:
            self.assertEqual(record["git_blob"], self.git("rev-parse", "HEAD:" + record["path"]).decode().strip())
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            board.prepare(self.root, self.data, "S-P01", scene=self.scene, prop=self.prop)
        old = deepcopy(self.data)
        old["stories"][0].pop("reference_image_ids")
        old["stories"][0]["reference_preparation_queue"] = [{"asset_id": self.scene}]
        old["images"][0].pop("initial_reference_preparation")
        old_result, old_path = board.prepare(self.root, old, "S-P01", slot=4, scene=self.scene, prop=self.prop)
        self.assertEqual((old_result, old_path), (result, Path(path)))
        for scene, prop in [(None, None), (self.scene, self.scene), (self.scene, "Z-PROP-KEYS"),
                            ("S-SCENE-ABSENT", self.prop)]:
            with self.assertRaises(ValueError):
                board.prepare(self.root, old, "S-P01", scene=scene, prop=prop)
        self.assets[self.scene]["release_eligible"] = False
        with self.assertRaisesRegex(ValueError, "审齐"):
            board.prepare(self.root, self.data, "S-P01")

    def test_cache_cannot_escape_or_be_tracked(self):
        self.write(".gitignore", b"")
        with self.assertRaisesRegex(ValueError, "Git"):
            self.prepare()
        self.write(".gitignore", b".cache/\n")
        result, path = self.prepare()
        path.unlink()
        path.symlink_to(self.root / self.assets[self.prop]["path"])
        with self.assertRaisesRegex(ValueError, "链接"):
            self.prepare()

    def test_private_repair_entry_preserves_edit_target_and_primary_identity(self):
        result, path = self.prepare()
        page = self.page
        refs = [dict(index=1, role="edit-target", image_id=page["image_id"], version="v001", path=page["path"],
                     do_not_inherit="layout", **page["identity"])]
        for n, name in enumerate(("未央", "友人", "单肩包"), 2):
            raw = name.encode()
            self.write(name + ".png", raw)
            refs.append(dict(index=n, role=name, path=name + ".png", do_not_inherit="layout", **board.identity(raw)))
        self.write("evidence.json", {"story_id": "S", "founded_refs": refs[1:]})
        refs.append(result["repair_reference"])
        index, parts = encode((json.dumps(self.data, ensure_ascii=False, indent=2) + "\n").encode())
        self.write(repair.MANIFEST, index)
        for name, raw in parts.items():
            self.write(name, raw)
        prompt = result["prompt_line"].encode()
        self.write("prompt.txt", prompt)
        self.write("ledger.json", {})
        self.write("budget.json", {})
        row = dict(image_id="S-P01", action="prepare_batch_preflight", batch_id="B", round=1, image_version="v001",
                   image_sha256=page["identity"]["sha256"], review_evidence="read.json",
                   ledger={"source": "ledger.json", "used": 1, "limit": 20, "inflight": []})
        request = dict(target_id="S-P01", budget_id="S-P01", work_order_id="W", batch_round_id="R1", review_batch_id="B",
                       review_round=1, review_evidence="read.json", dependencies_repairing=[], private_original_only=True,
                       ordered_references=refs, prompt_path="prompt.txt", prompt_sha256=board.identity(prompt)["sha256"],
                       image_version="v002", attempt=2)
        plan = {"stage": "repair", "round_id": "R1", "pages": [row]}

        def run():
            self.write("S-P01_v002_待正式预检.json", request)
            self.git("add", "--", "*.json", "*.txt", "*.png", repair.MANIFEST, *parts)
            self.git("commit", "-qm", "fixture")
            return repair.preflight(self.root, self.root, "W", "R1")["pages"][0]

        with patch.dict("os.environ", {"OC_DOT_PINNED_HISTORY": "fixture"}), \
                patch.object(repair, "private_reference_batch", return_value=self.assets), \
                patch.object(repair, "queue", return_value=plan), patch.object(repair, "run_checks"), \
                patch.object(repair, "work_order_read_stages", return_value={}):
            checked = run()
            self.assertEqual(checked["status"], "passed", checked)
            self.assertEqual(checked["ordered_references"], refs)
            self.assertEqual(self.root / refs[4]["path"], path)
            refs[1], refs[2] = dict(refs[2], index=2), dict(refs[1], index=3)
            self.assertIn("身份原件", run()["error"])
            refs[1], refs[2] = dict(refs[2], index=2), dict(refs[1], index=3)
            self.write("prompt.txt", b"old prompt")
            self.assertIn("prompt_line", run()["error"])
            refs.pop()
            self.assertIn("场景与关键道具", run()["error"])


if __name__ == "__main__":
    unittest.main()
