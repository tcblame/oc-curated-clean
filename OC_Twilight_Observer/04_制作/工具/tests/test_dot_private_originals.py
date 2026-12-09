"""Two private originals: real detached Git worktree, synthetic bytes, no GitHub I/O."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "Dot仓库执行器.py"
sys.path.insert(0, str(TOOL.parent))
spec = importlib.util.spec_from_file_location("dot_executor_under_test", TOOL)
executor = importlib.util.module_from_spec(spec)
if not TOOL.with_name("Dot本轮待办.py").exists():
    dependency = types.ModuleType("Dot本轮待办")
    dependency.attempt_preflight_error = lambda *args, **kwargs: None
    with patch.dict(sys.modules, {dependency.__name__: dependency}):
        spec.loader.exec_module(executor)
else:
    spec.loader.exec_module(executor)


class PrivateOriginalsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main = self.root / "repo"
        self.main.mkdir()
        self.work = self.root / "detached"
        self.git("init", "-q")
        source = "OC_Twilight_Observer/02_故事/test/故事.txt"
        ledger = (self.main / source).with_name("原生调用事实.jsonl")
        ledger.parent.mkdir(parents=True)
        self.order = "reader-test"
        self.required = [{"gate": "batch", "step": "submit", "work_order": self.order}]
        self.items = [
            dict(image_id="TEST-P04", version="v010", work_order=self.order, release_id=10, asset_id=20),
            dict(image_id="TEST-P08", version="v019", work_order=self.order, release_id=11, asset_id=21),
        ]
        self.manifest = {
            "images": [dict(image_id=item["image_id"], story_id="TEST") for item in self.items],
            "stories": [dict(story_id="TEST", source_story=source)],
        }
        self.raw = {20: b"synthetic bytes of original one", 21: b"synthetic second original"}
        self.terminals = {}
        for row in self.items:
            raw = self.raw[row["asset_id"]]
            name = self.destination_name(row)
            self.terminals[row["asset_id"]] = dict(
                target_id=row["image_id"], image_version=row["version"], work_order_id=self.order,
                state="completed", output_git_present=False, output_path_or_error=name, bytes=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                git_blob=self.git("hash-object", "--stdin", data=raw).decode().strip(),
            )
        ledger.write_text("\n".join(map(json.dumps, self.terminals.values())), encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        self.tip = self.git("rev-parse", "HEAD").decode().strip()
        self.git("worktree", "add", "--detach", str(self.work), self.tip)
        self.addCleanup(self.git, "worktree", "remove", "--force", str(self.work))
        self.mock_repo = "fixtures/private"
        config = patch.dict(os.environ, {"GITHUB_REPOSITORY": self.mock_repo})
        config.start()
        self.addCleanup(config.stop)
        self.responses = patch.object(executor, "github_release_response", side_effect=self.github)
        self.remote = self.responses.start()
        self.addCleanup(self.responses.stop)
        self.draft = True
        self.tag = "dot-private-fixture"

    def git(self, *args, data=None):
        return executor.git(self.main, *args, data=data)

    @staticmethod
    def destination_name(row):
        return f'{row["image_id"]}_{row["version"]}_模型原图.png'

    def github(self, repo, resource, accept):
        self.assertEqual(repo, self.mock_repo)
        if accept == "application/vnd.github+json":
            item = next(row for row in self.items if row["release_id"] == resource)
            return json.dumps({"id": resource, "draft": self.draft, "tag_name": self.tag, "assets": [{
                "id": item["asset_id"], "name": f'{item["image_id"]}_{item["version"]}.png',
                "size": self.terminals[item["asset_id"]]["bytes"], "state": "uploaded",
            }]}).encode()
        self.assertEqual(accept, "application/octet-stream")
        return self.raw[int(resource.split("/")[1])]

    def materialize(self, items=None, required=None):
        return executor.materialize_private_originals(
            self.work, self.tip, self.items if items is None else items, self.manifest,
            self.required if required is None else required, False,
        )

    def test_same_order_two_originals_untracked(self):
        result = self.materialize()
        self.assertEqual([row["image_id"] for row in result], [row["image_id"] for row in self.items])
        for row in self.items:
            path = self.destination_name(row)
            self.assertEqual((self.work / path).read_bytes(), self.raw[row["asset_id"]])
            self.assertEqual(executor.git(self.work, "ls-files", "--", path), b"")
        self.assertEqual(executor.git(self.work, "diff", "--cached", "--name-only"), b"")
        self.assertEqual(self.remote.call_count, 4)

    def test_duplicate_page_and_asset_rejected_before_download(self):
        for extra, message in [({"image_id": "test-p04"}, "图位重复"), ({"asset_id": 20}, "附件重复")]:
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                self.materialize([self.items[0], {**self.items[1], **extra}])
        self.remote.assert_not_called()

    def test_mixed_order_rejected_even_if_both_are_submit_scoped(self):
        order2 = "second"
        scopes = self.required + [{"gate": "batch", "step": "submit", "work_order": order2}]
        with self.assertRaisesRegex(ValueError, "同一工单"):
            self.materialize([self.items[0], {**self.items[1], "work_order": order2}], scopes)
        self.remote.assert_not_called()

    def test_singular_remains_compatible(self):
        executor.check_private_original_operation({"private_original": self.items[0]}, "apply_manifest")
        result = executor.materialize_private_original(
            self.work, self.tip, self.items[0], self.manifest, self.required, False,
        )
        self.assertEqual(result["git_blob"], self.terminals[20]["git_blob"])
        self.assertEqual((self.work / self.destination_name(self.items[0])).read_bytes(), self.raw[20])

    def test_wrong_digest_never_materializes(self):
        self.raw[20] = self.raw[20][:-1] + b"!"
        with self.assertRaisesRegex(ValueError, "SHA-256 或 Git blob"):
            self.materialize()
        self.assertFalse((self.work / self.destination_name(self.items[0])).exists())

    def test_nondraft_rejected_before_binary_download(self):
        self.draft = False
        with self.assertRaisesRegex(ValueError, "私有封账草稿"):
            self.materialize()
        self.assertEqual(self.remote.call_count, 1)

    def test_scope_submit_required_and_length(self):
        with self.assertRaisesRegex(ValueError, "正式封账"):
            self.materialize(required=[{"gate": "batch", "step": "plan", "work_order": self.order}])
        for items in ([], self.items * 2, "not-an-array"):
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "一至两项"):
                self.materialize(items)
        self.remote.assert_not_called()

    def test_only_apply_manifest_and_mutual_exclusion(self):
        both = {"private_original": self.items[0], "private_originals": self.items}
        with self.assertRaisesRegex(ValueError, "不能并用"):
            executor.check_private_original_operation(both, "apply_manifest")
        for operation in ("gate", "publish", "work_queue", "batch_preflight"):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "仅供清单封账"):
                executor.check_private_original_operation({"private_originals": self.items}, operation)
        executor.check_private_original_operation({"private_originals": self.items}, "apply_manifest")
