from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest.mock import patch
from Dot审核身份 import bind_review, verify_new_reviews, repair_identity, private_review_root
from Dot准备清单回写 import prepare
from 漫画生产清单 import FOCUSES, READER_IMPACT_POLICY, identity_errors


class PrivateGateTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=self.root)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "checkout"
        self.root.mkdir()
        self.cache = self.root.parent / "originals"
        self.cache.mkdir()
        self.git("init", "-q", "--template=")
        self.name = "page_v001.png"
        self.raw = bytes.fromhex("89504e470d0a1a0a0000000d494844520000000100000002")
        self.source = self.cache / self.name
        self.source.write_bytes(self.raw)
        identity = {"bytes": len(self.raw), "sha256": hashlib.sha256(self.raw).hexdigest(),
                    "git_blob": hashlib.sha1(f"blob {len(self.raw)}\0".encode() + self.raw).hexdigest()}
        self.image = {"image_id": "page", "version": "v001", "story_id": "s", "identity": identity,
                      "width": 1, "height": 2, "path": ".cache/dot-private/" + self.name,
                      "review_batch": {"work_order_id": "order"}}
        order = {"work_order_id": "order", "image_ids": ["page"]}
        stories = "OC_Twilight_Observer/02_故事/sample/"
        self.data = {"stories": [{"story_id": "s", "source_story": stories + "body.md"}],
                     "schedule": {"dot": {"batch_workflow": {"incremental_work_orders": [order]}}}}
        self.receipt = "OC_Twilight_Observer/04_制作/日志/read.json"
        self.end = dict(identity, state="completed", target_id="page", image_version="v001", cycle_id="order",
                        output_git_present=False, output_path_or_error=self.name, tool_receipt=self.receipt,
                        dimensions=[1, 2])
        self.ledger = stories + "原生调用事实.jsonl"
        self.archive([self.end], {"true_call_result": self.end})
        env = patch.dict("os.environ", OC_DOT_REPAIR_CACHE=str(self.cache))
        env.start()
        self.addCleanup(env.stop)

    def archive(self, rows, receipt):
        for relative, text in [(self.ledger, "\n".join(map(json.dumps, rows))), (self.receipt, json.dumps(receipt))]:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            self.git("add", "--", relative)
        self.git("commit", "-qm", "fixture")

    def open_copy(self):
        return private_review_root(self.root, self.data, self.image)

    def test_copy_for_check_only_and_cleanup_even_after_error(self):
        self.assertIn("当前图片不可读取", identity_errors(self.image, self.root))
        with self.open_copy() as temp:
            self.assertFalse(identity_errors(self.image, temp))
            self.assertNotEqual(temp, self.root)
        self.assertFalse(temp.exists())
        self.end.update(work_order_id="order")
        self.archive([self.end], {"result": self.end})
        with self.assertRaisesRegex(RuntimeError, "模拟审核失败"):
            with self.open_copy() as temp:
                self.assertFalse(identity_errors(self.image, temp))
                raise RuntimeError("模拟审核失败")
        self.assertFalse(temp.exists())
        self.assertEqual(self.source.read_bytes(), self.raw)
        self.assertFalse((self.root / self.image["path"]).exists())
        self.assertFalse(self.git("status", "--porcelain"))

    def test_rejects_mismatch_links_and_staged_work_original(self):
        for field, val in (("bytes", 1), ("sha256", "a" * 64), ("git_blob", "b" * 40)):
            with self.subTest(field=field), patch.dict(self.image["identity"], {field: val}):
                with self.assertRaises(ValueError), self.open_copy():
                    self.fail()
        self.source.write_bytes(b"z" * len(self.raw))
        with self.assertRaisesRegex(ValueError, "摘要"), self.open_copy():
            self.fail()
        self.source.unlink()
        self.source.symlink_to(self.root / self.receipt)
        with self.assertRaisesRegex(ValueError, "符号链接"), self.open_copy():
            self.fail()
        self.source.unlink()
        self.source.write_bytes(self.raw)
        local = self.root / self.image["path"]
        local.parent.mkdir(parents=True)
        local.write_text("conflict")
        with self.assertRaisesRegex(ValueError, "冲突"), self.open_copy():
            self.fail()
        self.git("add", "--", self.image["path"])
        with self.assertRaisesRegex(ValueError, "暂存"), self.open_copy():
            self.fail()

    def test_long_terminal_name_and_short_publication_cache(self):
        end = dict(self.end, output_path_or_error="page_v001_模型原图.png")
        self.archive([end], {"result": end})
        with self.open_copy() as temp:
            self.assertEqual((temp / self.image["path"]).read_bytes(), self.raw)
        for name in ("other_v001_模型原图.png", "page_v002_模型原图.png",
                     "../page_v001_模型原图.png", "page_v001_合成原图.png"):
            bad = dict(end, output_path_or_error=name)
            self.archive([bad], {"result": bad})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "同图同版"), self.open_copy():
                self.fail()
        self.archive([end], {"result": self.end})
        with self.assertRaisesRegex(ValueError, "工具回执"), self.open_copy():
            self.fail()

    def test_rejects_duplicate_or_different_committed_terminal(self):
        self.archive([self.end, self.end], {"result": self.end})
        with self.assertRaisesRegex(ValueError, "唯一"), self.open_copy():
            self.fail()
        self.archive([self.end], {"result": {**self.end, "image_version": "v002"}})
        with self.assertRaisesRegex(ValueError, "工具回执"), self.open_copy():
            self.fail()


class ReviewIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        raw = b"actual repair output"
        sha256 = hashlib.sha256(raw).hexdigest()
        blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        (self.root / "output.png").write_bytes(raw)
        start = {"target_id": "page", "budget_id": "page", "attempt": 18, "state": "started",
                 "prompt_use": "repair", "started_at": "2026-12-03T09:49:48.211Z",
                 "image_version": "v018", "review_batch_id": "batch",
                 "batch_round_id": "r11", "review_round": 5}
        end = {**start, "state": "completed", "completed_at": "2026-12-03T09:51:32.566Z",
               "tool_receipt": "tool.json", "output_path_or_error": "output.png",
               "sha256": sha256, "bytes": len(raw), "git_blob": blob}
        (self.root / "ledger.jsonl").write_text(
            "\n".join(json.dumps(row) for row in (start, end)) + "\n")
        self.save("budget.json", {"images": {"page": {"budget_id": "page"}}, "request_fact_source": "ledger.jsonl"})
        self.save("tool.json", {"result": end})
        repair = {"batch_id": "batch", "batch_round_id": "r11", "round": 5, "image_id": "page",
                  "action": "repaired", "target": "image", "budget_id": "page",
                  "output_version": "v018", "output_sha256": sha256, "started_at": start["started_at"],
                  "completed_at": end["completed_at"], "tool_receipt": "tool.json"}
        self.image = {"image_id": "page", "native_budget_source": "budget.json",
                      "review_batch": {"work_order_id": "order"}, "dot_repairs": [repair]}
        self.raw = {"image_id": "page", "image_version": "v016", "image_sha256": sha256,
                    "batch_id": "batch", "batch_round_id": "r11", "round": 6,
                    "review_phase": "immediate", "opened_image": True,
                    "evidence": "old.json", "context_evidence": "old.json#creation", "outcome": "fail",
                    "worker_report": {"outcome": "FAIL", "checks": ["retain original"]},
                    "input_manifest": {"target_opens": 1, "target": {
                        "image_id": "page", "version": "v016", "sha256": sha256,
                        "git_blob": blob, "bytes": len(raw)}}}
        self.save("old.json", self.raw)

    def save(self, path, value):
        (self.root / path).write_text(json.dumps(value))

    def apply(self, row):
        verify_new_reviews(self.root, {"images": [self.image]},
                           {"images": [{**self.image, "dot_reviews": [row]}]})

    def test_long_name_keeps_actual_terminal_identity(self):
        name = "page_v018_模型原图.png"
        end = dict(output_path_or_error=name, target_id="page", image_version="v018", work_order_id="order",
                   preflight_executor="Dot私档返修预检", output_git_present=False)
        folder = self.root / "cache"
        folder.mkdir()
        raw = b"\x89PNG\r\n\x1a\n" + b"fixture"
        (folder / name).write_bytes(raw)
        with patch.dict("os.environ", OC_DOT_REPAIR_CACHE=str(folder)):
            self.assertEqual(repair_identity(self.root, end)[0], hashlib.sha256(raw).hexdigest())
            for other in ["../" + name, "page_v019_模型原图.png", "page_v018_合成原图.png"]:
                with self.assertRaisesRegex(ValueError, "同图同版"):
                    repair_identity(self.root, {**end, "output_path_or_error": other})

    def test_private_repair_cache_is_qualified_and_read_only(self):
        folder = self.root / "private"
        folder.mkdir()
        name = "page_v018.png"
        end = dict(output_path_or_error=name, target_id="page", image_version="v018", work_order_id="order",
                   preflight_executor="Dot私档返修预检", output_git_present=False)
        raw = b"\x89PNG\r\n\x1a\n" + (self.root / "output.png").read_bytes()
        with patch.dict("os.environ", OC_DOT_REPAIR_CACHE=str(folder)):
            with self.assertRaisesRegex(ValueError, "缺少同版"):
                repair_identity(self.root, end)
            (folder / name).write_bytes(b"not png")
            with self.assertRaisesRegex(ValueError, "缺少原 PNG"):
                repair_identity(self.root, end)
            (folder / name).write_bytes(raw)
            self.assertEqual(repair_identity(self.root, end)[0], hashlib.sha256(raw).hexdigest())
            self.assertFalse((self.root / name).exists())
            for invalid in ({"image_version": "v019"}, {"output_path_or_error": "../" + name},
                            {"target_id": "../page", "output_path_or_error": "../" + name}):
                with self.assertRaisesRegex(ValueError, "同图同版"):
                    repair_identity(self.root, {**end, **invalid})
            for legacy in ({"work_order_id": None}, {"output_git_present": True}, {"preflight_executor": None}):
                with self.assertRaises(FileNotFoundError):
                    repair_identity(self.root, {**end, **legacy})
            (self.root / name).write_bytes(b"conflicting")
            with self.assertRaisesRegex(ValueError, "冲突"):
                repair_identity(self.root, end)
            (folder / name).unlink()
            (folder / name).symlink_to(self.root / "output.png")
            with self.assertRaisesRegex(ValueError, "符号链接"):
                repair_identity(self.root, end)

    def test_same_original_recovers_only_version_and_evidence(self):
        with self.assertRaisesRegex(ValueError, "旧版本标签"):
            bind_review(self.root, self.image, self.raw, "bound.json")
        recovered = bind_review(self.root, self.image, self.raw, "bound.json", "old.json")
        self.assertEqual(("v018", "v018", "fail"), (recovered["image_version"],
                         recovered["input_manifest"]["target"]["version"], recovered["outcome"]))
        self.assertEqual(self.raw["worker_report"], recovered["worker_report"])
        self.assertEqual("v016", self.raw["image_version"])
        self.save("bound.json", recovered)
        self.apply({key: recovered[key] for key in self.raw if key not in {"input_manifest", "worker_report"}})
        with self.assertRaisesRegex(ValueError, "兼容审核记录"):
            self.apply({**recovered, "image_version": "v016"})
        self.save("bound.json", {**recovered, "outcome": "pass"})
        with self.assertRaisesRegex(ValueError, "原始结论"):
            self.apply(recovered)

    def test_wrong_actual_read_or_output_is_never_recovered(self):
        for field, bad in (("sha256", "0" * 64), ("git_blob", "0" * 40), ("bytes", 1), ("image_id", "other")):
            review = deepcopy(self.raw)
            review["input_manifest"]["target"][field] = bad
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "实读目标"):
                bind_review(self.root, self.image, review, "bound.json", "old.json")
        (self.root / "output.png").write_bytes(b"changed output")
        with self.assertRaisesRegex(ValueError, "返修原图"):
            bind_review(self.root, self.image, self.raw, "bound.json", "old.json")

    def test_formal_review_fills_missing_version_from_actual_output(self):
        self.raw["review_phase"] = "batch_rereview"
        del self.raw["image_version"]
        del self.raw["input_manifest"]["target"]["version"]
        bound = bind_review(self.root, self.image, self.raw, "bound.json")
        self.save("bound.json", bound)
        self.apply(bound)
        self.assertEqual("v018", bound["image_version"])

    def test_model_repair_of_composite_uses_native_original_identity(self):
        self.image["review_batch"].update(batch_id="batch", deterministic_composition="composite.json")
        self.raw.update(image_version="v018")
        self.raw["input_manifest"]["target"]["version"] = "v018"
        bound = bind_review(self.root, self.image, self.raw, "bound.json")
        self.save("bound.json", bound)
        self.apply(bound)
        (self.root / "output.png").write_bytes(b"changed output")
        with self.assertRaisesRegex(ValueError, "返修原图"):
            self.apply(bound)

    def test_new_read_blocks_only_reader_impact_or_explicit_user_requirement(self):
        before = {"images": [{"image_id": "page"}]}
        detail = {"severity": "advisory", "reader_impact": "换手不影响理解挪碗的动作"}
        row = {"outcome": "fail", "policy_version": "reader-impact-v1", "issues": [detail]}
        after = {"images": [{"image_id": "page", "dot_reviews": [row]}]}
        with self.assertRaisesRegex(ValueError, "只有备注"):
            verify_new_reviews(self.root, before, after)
        verify_new_reviews(self.root, after, after)
        row["outcome"] = "pass"
        verify_new_reviews(self.root, before, after)
        detail.update(user_required=True, user_requirement_source="用户确认洗衣 P04 G4 左手松台沿")
        with self.assertRaisesRegex(ValueError, "用户明确"):
            verify_new_reviews(self.root, before, after)
        detail.update(severity="blocking", reader_impact="用户确认 G4 左手动作不可错")
        with self.assertRaisesRegex(ValueError, "阻断不能通过"):
            verify_new_reviews(self.root, before, after)
        row["outcome"] = "fail"
        verify_new_reviews(self.root, before, after)
        row.update(issues=[], challenge_checks=[{"result": "uncertain", "severity": "blocking"}])
        verify_new_reviews(self.root, before, after)

    def test_historical_review_enrichment_keeps_existing_worker_rules(self):
        prior = {**self.image, "dot_reviews": [self.raw]}
        updated = {**self.image, "dot_reviews": [{**self.raw, "new_context_note": "supplement"}]}
        verify_new_reviews(self.root, {"images": [prior]}, {"images": [updated]})

    def test_private_main_round_requires_a_new_formal_read_of_the_actual_output(self):
        self.image["review_batch"] = {}
        self.raw.update(image_version="v018", review_phase="batch_rereview")
        self.raw["input_manifest"]["target"]["version"] = "v018"
        original = {"image_id": "page", "round_id": "r11", "batch_id": "batch", "repair_round": 5, "version": "v018",
                    "sha256": self.raw["image_sha256"]}
        self.save("old.json", self.raw)
        before = {"images": [self.image]}

        def verify(row, *, prior=before):
            after = {"images": [{**self.image, "dot_reviews": [row]}]}
            verify_new_reviews(self.root, prior, after, private_batch_originals=[original])

        verify(self.raw)
        for row in ({**self.raw, "review_phase": "immediate"}, {**self.raw, "batch_round_id": "other"}):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "缺少新增正式实读"):
                verify(row)
        for row in ({**self.raw, "batch_id": "other"}, {**self.raw, "round": 7}):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "唯一同版正式实读"):
                verify(row)
        prior = {"images": [{**self.image, "dot_reviews": [self.raw]}]}
        with self.assertRaisesRegex(ValueError, "缺少新增正式实读"):
            verify(self.raw, prior=prior)
        misleading = deepcopy(self.raw)
        misleading["input_manifest"]["target"]["git_blob"] = "0" * 40
        self.save("old.json", misleading)
        with self.assertRaisesRegex(ValueError, "实读目标"):
            verify(misleading)
        verify_new_reviews(self.root, before, {"images": [{**self.image, "dot_reviews": [misleading]}]})

    def repair_issue_fixture(self):
        self.image["dot_repairs"][0]["addressed_issue_ids"] = ["old-landing", "old-light"]
        self.raw.update(image_version="v018", review_phase="batch_rereview", issue_ids=["current-landing"],
                        raw_evidence="original-reader.json")
        self.raw["input_manifest"]["target"]["version"] = "v018"
        issues = [{"issue_id": key, "prompt_problem_key": family} for key, family in (
            ("old-landing", "landing"), ("current-landing", "landing"), ("old-light", "light"))]
        repair_results = {"old-landing": {"location": "右梯近端", "observation": "矮墙仍截断踏面", "result": "still_present"},
                          "old-light": {"location": "窗边", "observation": "灯光未落在窗玻璃上", "result": "resolved"}}
        before = {"schema_version": 1, "images": [self.image], "issues": issues}
        return before, repair_results

    def run_prepare(self, before, after, job):
        self.save("before.json", before)
        self.save("after.json", after)
        args = [sys.executable, str(Path(__file__).resolve().parents[1] / "Dot准备清单回写.py"),
                "--base-commit", "a" * 40, "--base-file", str(self.root / "before.json"),
                "--updated-file", str(self.root / "after.json"), "--job-id", job,
                "--output-root", str(self.root / "out"), "--repo-root", str(self.root)]
        return subprocess.run(args, capture_output=True, text=True)

    def test_prepare_reports_missing_bound_results_before_creating_patch(self):
        before, results = self.repair_issue_fixture()
        bound = bind_review(self.root, self.image, self.raw, "bound.json")
        after = deepcopy(before)
        after["images"][0]["dot_reviews"] = [bound]
        result = self.run_prepare(before, after, "missing")
        self.assertEqual(1, result.returncode, result.stderr)
        for key in results:
            self.assertIn(f"{key}: location, observation, result", result.stderr)
        self.assertIn("original-reader.json", result.stderr)
        self.assertFalse((self.root / "out").exists())

        bound["prompt_issue_results"] = results
        self.save("bound.json", {**bound, "prompt_issue_results": {}})
        result = self.run_prepare(before, after, "archive-differs")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("逐问题证据与清单不符", result.stderr)
        self.assertFalse((self.root / "out").exists())

        self.save("bound.json", bound)
        result = self.run_prepare(before, after, "complete")
        self.assertEqual(0, result.returncode, result.stderr)
        request = json.loads(result.stdout)
        self.assertFalse(request["sent"])
        self.assertTrue(Path(request["patch"]).is_file())
        self.assertEqual("fail", bound["outcome"])

        # W15 老主队列的清单保留无相位格式，绑定报告已有正式相位。
        legacy = deepcopy(after)
        del legacy["images"][0]["review_batch"]["work_order_id"]
        del legacy["images"][0]["dot_reviews"][0]["review_phase"]
        result = self.run_prepare(before, legacy, "legacy-complete")
        self.assertEqual(0, result.returncode, result.stderr)
        del legacy["images"][0]["dot_reviews"][0]["prompt_issue_results"]
        result = self.run_prepare(before, legacy, "legacy-missing")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("old-landing: location, observation, result", result.stderr)

    def test_prepare_checks_formal_results_on_closing_current_wave(self):
        before, results = self.repair_issue_fixture()
        before["images"][0]["dot_reviews"] = [self.raw]
        wave = {"round_id": "r11", "members": {"page": {"batch_id": "batch", "round": 5}}}
        before["schedule"] = {"dot": {"batch_workflow": {"incremental_work_orders": [
            {"work_order_id": "order", "rounds": [wave]}]}}}
        result = self.run_prepare(before, {**before, "unrelated_change": 1}, "unrelated")
        self.assertEqual(0, result.returncode, result.stderr)

        confirming = deepcopy(before)
        confirming["images"][0]["dot_reviews"].append({**self.raw, "batch_round_id": "r12", "round": 7,
                                                        "evidence": "another-independent-read.json"})
        result = self.run_prepare(before, confirming, "same-version-confirmation")
        self.assertEqual(0, result.returncode, result.stderr)

        after = deepcopy(before)
        workflow = after["schedule"]["dot"]["batch_workflow"]
        workflow["incremental_work_orders"][0]["rounds"][0]["closed_at"] = "2026-12-03T10:00:00Z"
        result = self.run_prepare(before, after, "closing")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("old-landing: location, observation, result", result.stderr)

        row = after["images"][0]["dot_reviews"][0]
        row.update(prompt_issue_results=results, issue_ids=[])
        result = self.run_prepare(before, after, "missing-continuing-issue")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("issue_ids 缺少本轮仍在或不确定的问题", result.stderr)
        row["outcome"] = "pass"
        result = self.run_prepare(before, after, "changed-verdict")
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("须保留原裁决", result.stderr)

    def reopened_review(self):
        review = deepcopy(self.raw)
        review.update(image_version="v018", batch_round_id="r26", review_phase="deferred_replacement",
                      review_scope="full_image", checked_categories=sorted(FOCUSES), policy_version=READER_IMPACT_POLICY,
                      reviewer="fresh-reader", reviewer_role="independent_reviewer", context_mode="fresh_subagent",
                      context_id="fresh-slot-six", history_inherited=False, memory_attached=None,
                      previous_reviews_visible=False, kb_used=False, opened_at="2026-12-06T04:01:00Z",
                      reviewed_at="2026-12-06T04:02:00Z", observations="fixture: read the whole page",
                      decision_basis="current_image_and_acceptance", prior_verdict_used_as_evidence=False,
                      challenge_checks=[{"question": "关键错字是否一致", "location": "G2", "observation": "fixture",
                          "result": "fail", "severity": "blocking", "reader_impact": "错字改变笑点"}], issues=[])
        target = review["input_manifest"]["target"]
        target["version"] = "v018"
        self.image["review_batch"]["batch_id"] = "batch"
        self.image["work_order_candidate"] = {"path": "output.png", **target}
        wave = {"round_id": "r26", "opened_at": "2026-12-06T04:00:00Z", "members": {"page": {
            "batch_id": "batch", "round": 6, "image_version": "v018", "image_sha256": review["image_sha256"],
            "fresh_review_required": True}}}
        order = {"work_order_id": "order", "image_ids": ["page"], "rounds": [wave]}
        manifest = {"schema_version": 1, "images": [self.image], "schedule": {"dot": {"batch_workflow": {
            "incremental_work_orders": [order]}}}}
        return review, manifest

    def test_reopened_review_prepares_and_verifies_worker_readback_without_new_repair(self):
        raw, before = self.reopened_review()
        bound = bind_review(self.root, self.image, raw, "bound.json", manifest=before)
        self.save("bound.json", bound)
        after = deepcopy(before)
        after["images"][0]["dot_reviews"] = [bound]
        self.save("before.json", before)
        self.save("after.json", after)
        result = prepare("a" * 40, self.root / "before.json", self.root / "after.json", "reopen-test", self.root)
        self.assertFalse(result["sent"])
        verify_new_reviews(self.root, before, after)
        self.assertEqual(bound["outcome"], "fail")

        changed = after["images"][0]["dot_reviews"][0]
        del changed["review_phase"]
        with self.assertRaisesRegex(ValueError, "重开审核槽"):
            verify_new_reviews(self.root, before, after)
        changed["review_phase"] = "deferred_replacement"
        after["images"][0]["main_review"] = {"context_id": changed["context_id"]}
        with self.assertRaisesRegex(ValueError, "不可复用已有独立复核"):
            verify_new_reviews(self.root, before, after)

    def test_reopened_review_cannot_reset_version_or_substitute_wrong_slot_or_original(self):
        raw, manifest = self.reopened_review()
        with self.assertRaisesRegex(ValueError, "重新实读"):
            bind_review(self.root, self.image, raw, "bound.json", "old.json", manifest=manifest)
        for field, value in (("image_id", "second"), ("batch_round_id", "r11"), ("round", 5),
                             ("review_scope", "exact_text"), ("opened_at", "2026-12-06T03:59:59Z")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                bind_review(self.root, self.image, {**raw, field: value}, "bound.json", manifest=manifest)
        raw["input_manifest"]["target"]["image_id"] = "second"
        with self.assertRaisesRegex(ValueError, "实读目标"):
            bind_review(self.root, self.image, raw, "bound.json", manifest=manifest)
        raw["input_manifest"]["target"].update(image_id="page", version="v016")
        with self.assertRaisesRegex(ValueError, "精确对应冻结输入"):
            bind_review(self.root, self.image, raw, "bound.json", manifest=manifest)
        (self.root / "output.png").write_bytes(b"different frozen original")
        with self.assertRaisesRegex(ValueError, "冻结工单实际原图"):
            bind_review(self.root, self.image, raw, "bound.json", manifest=manifest)


if __name__ == "__main__":
    unittest.main()
