import copy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import Dot仓库执行器 as worker


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.git("init", "-q", "-b", "codex/curated")
        self.git("config", "user.email", "worker@example.invalid")
        self.git("config", "user.name", "Worker fixture")
        self.manifest = self.root / worker.MANIFEST
        self.manifest.parent.mkdir(parents=True)
        self.data = {"schema_version": 1, "stories": [], "images": [], "issues": []}
        self.manifest.write_bytes(self.encode(self.data))
        for name in ("漫画清单存储.py", "漫画生产清单.py", "漫画提示词留档.py", "GitHub原件读取桥接.py", "DotP06合成门禁.py"):
            dest = self.root / worker.AREA / "工具" / name
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(TOOLS / name, dest)
        subprocess.run([sys.executable, worker.EXPORT, "export", "--repo-root", ".", "--bridge-dir",
                        worker.BRIDGE, "--asset", "production_manifest=" + worker.MANIFEST],
                       cwd=self.root, check=True, capture_output=True)
        self.commit("initial")
        self.base = self.sha("HEAD")
        (self.root / worker.QUEUE).mkdir()

    @staticmethod
    def encode(data):
        return (json.dumps(data, indent=2) + "\n").encode()

    def git(self, *args):
        return worker.git(self.root, *args)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def sha(self, ref):
        return worker.oid(self.root, ref)

    def request(self, checks=None):
        return {"schema_version": 1, "job_id": "job1", "operation": "gate",
                "base_commit": self.base, "checks": [{"gate": "structure"}] if checks is None else checks}

    def patch_spec(self, new, target=None):
        target = self.manifest if target is None else target
        original = target.read_bytes()
        target.write_bytes(new)
        patch = self.git("diff", "--full-index", "--", str(target))
        target.write_bytes(original)
        name = worker.QUEUE + "/job1.patch"
        (self.root / name).write_bytes(patch)
        spec = self.request([])
        spec.update(operation="apply_manifest",
                    patch={"path": name, "sha256": hashlib.sha256(patch).hexdigest(),
                           "base_manifest_blob": self.sha(self.base + ":" + worker.MANIFEST),
                           "result_sha256": hashlib.sha256(new).hexdigest()})
        return spec

    def submit(self, spec):
        file = self.root / worker.QUEUE / "job1.json"
        file.write_bytes(self.encode(spec))
        self.commit("submit")

    def receipt(self, repo=None):
        raw = worker.git(repo or self.root, "show", worker.RUNTIME + ":jobs/job1.json")
        return json.loads(raw)

    def process(self):
        worker.process(self.root, local=True)
        return self.receipt()

    def test_gate_and_duplicate_are_idempotent(self):
        self.submit(self.request())
        checked = self.sha("HEAD")
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
            receipt = self.process()
        self.assertEqual(receipt["status"], "passed")
        observed = datetime.fromisoformat(receipt["observed_at"].replace("Z", "+00:00"))
        completed = datetime.fromisoformat(receipt["completed_at"].replace("Z", "+00:00"))
        self.assertLessEqual(observed, completed)
        self.assertEqual(observed.utcoffset(), timedelta(0))
        self.assertEqual(completed.utcoffset(), timedelta(0))
        for key in ("github_run_id", "github_run_attempt", "github_run_url"):
            self.assertIsNone(receipt[key])
        self.assertEqual(receipt["checks"][0]["result"]["gate"], "structure")
        self.assertEqual(receipt["checks"][0]["exit_code"], 0)
        self.assertEqual(receipt["checked_commit"], checked)
        self.assertEqual(receipt["job_blob"], self.sha(checked + ":" + worker.QUEUE + "/job1.json"))
        previous = self.sha(worker.RUNTIME)
        self.assertEqual(self.process(), receipt)
        changed = self.request([{"gate": "final", "story": "unrelated"}])
        self.submit(changed)
        self.assertEqual(self.process(), receipt)
        self.assertEqual(self.sha(worker.RUNTIME), previous)

    def seed_work_queue(self):
        from test_Dot本轮待办 import WakeQueueTests

        fixture = WakeQueueTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        shutil.copyfile(TOOLS / "Dot本轮待办.py", self.root / worker.WORK_QUEUE)
        for path in fixture.root.iterdir():
            if path.is_file():
                shutil.copyfile(path, self.root / path.name)
        self.manifest.write_bytes(self.encode(fixture.data))

    def test_work_queue_reports_both_pages_through_local_worker(self):
        self.seed_work_queue()
        spec = {**self.request([]), "operation": "work_queue", "work_order": "reader", "round_id": "reader-1"}
        self.submit(spec)
        receipt = self.process()
        self.assertEqual(receipt["status"], "passed", receipt)
        result = receipt["checks"][0]["result"]
        self.assertEqual([p["action"] for p in result["pages"]], ["full_review", "full_review"])
        self.assertFalse(result["send_authorized"])
        self.assertIsNone(receipt["production_commit"])

    def test_unscoped_work_queue_reports_all_scopes_through_local_worker(self):
        self.seed_work_queue()
        self.submit({**self.request([]), "operation": "work_queue"})
        receipt = self.process()
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertIsNone(receipt["production_commit"])
        check = receipt["checks"][0]
        self.assertEqual(check["exit_code"], 0)
        result = check["result"]
        self.assertFalse(result["send_authorized"])
        main, order = result["scopes"]
        self.assertEqual((main["work_order"], main["round_id"], main["ok"]), (None, "old-wave", False))
        self.assertEqual((order["work_order"], order["round_id"]), ("reader", "reader-1"))
        self.assertEqual([p["action"] for p in order["pages"]], ["full_review", "full_review"])

    def test_work_queue_rejects_partial_scope(self):
        self.submit({**self.request([]), "operation": "work_queue", "round_id": "reader-1"})
        receipt = self.process()
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("工单范围字段不符", receipt["error"])

    def test_original_batch_preflight_accepts_null_order_and_checks_round(self):
        self.seed_work_queue()
        self.submit({**self.request([]), "operation": "batch_preflight", "work_order": None,
                     "round_id": "reader-1", "pages": [{"image": "page", "request": "unused.json"}]})
        receipt = self.process()
        self.assertEqual(receipt["status"], "failed")
        self.assertIsNone(receipt["work_order"])
        self.assertIn("指定轮次已过期", receipt["error"])
        self.assertIn("--all", receipt["checks"][0]["command"])

    def test_prompt_plan_gate_cannot_authorize_dispatch_without_queue(self):
        path = worker.AREA + "/日志/request.json"
        request = self.root / path
        request.parent.mkdir()
        request.write_bytes(self.encode({"repair_candidate_slot": 1}))
        self.submit(self.request([{"gate": "batch", "step": "repair"},
                                  {"gate": "prompt-plan", "image": "page", "request": path}]))
        receipt = self.process()
        self.assertEqual(receipt["status"], "failed")
        self.assertIn("须使用 batch_preflight", receipt["error"])

    def test_new_phase_and_release_eligibility_cannot_reclassify_recorded_read(self):
        old = self.seed_history()
        for key, value in (("review_phase", "immediate"), ("release_eligible", False)):
            with self.subTest(key=key):
                new = copy.deepcopy(old)
                new["images"][0]["dot_reviews"][0][key] = value
                with self.assertRaisesRegex(ValueError, key):
                    worker.protect_manifest_history(old, new)

    def publish_reviewed_base_page(self, checks):
        import test_Dot候选发布 as publication
        import test_漫画生产清单 as production

        fixture = production.GateTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        raw = publication.png(bytes((10, 20, 30, 255)))
        original = self.root / publication.ORIGINAL
        original.parent.mkdir(parents=True)
        original.write_bytes(raw)
        image = fixture.image
        image.update(path=publication.ORIGINAL, width=1, height=1,
                     identity={"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)})
        digest = image["identity"]["sha256"]
        image["review_batch"].update(image_sha256=digest, start_image_sha256=digest)
        for review in [*image["dot_reviews"], image["main_review"]]:
            review["image_sha256"] = digest
        image["dot_repairs"] = [fixture.no_repair(review) for review in image["dot_reviews"]]
        story = fixture.data["stories"][0]
        story.update(source_story=publication.ROOT + "/故事正文_DS原文.md", title="第一篇")
        self.manifest.write_bytes(self.encode(fixture.data))
        self.commit("reviewed base page in working archive")
        self.base = self.sha("HEAD")
        image["path"] = publication.STORY_TARGET
        spec = self.patch_spec(self.encode(fixture.data))
        spec.update(operation="publish", stories=["story"], checks=checks,
                    files=[{"source": publication.ORIGINAL, "target": publication.STORY_TARGET,
                            "source_blob": self.sha(self.base + ":" + publication.ORIGINAL)}])
        self.submit(spec)
        return self.process(), raw, story

    def test_scoped_base_publication_runs_the_requested_gate_and_rejects_unknown_order(self):
        result, _, _ = self.publish_reviewed_base_page([{"gate": "staged", "work_order": "unknown"}])
        self.assertEqual(result["status"], "failed", result)
        self.assertIsNone(result["production_commit"])
        structure, staged = result["checks"]
        self.assertEqual(structure["result"]["gate"], "structure")
        self.assertEqual(staged["command"][-4:], ["--gate", "staged", "--work-order", "unknown"])
        self.assertIn("找不到指定增量工单", staged["result"]["errors"])

    def test_published_base_page_passes_real_staged_before_4k_exists(self):
        import test_Dot候选发布 as publication

        result, raw, story = self.publish_reviewed_base_page([])
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual([c["result"]["gate"] for c in result["checks"]], ["structure", "staged"])
        self.assertEqual(self.git("show", worker.PROD + ":" + publication.STORY_TARGET), raw)
        with worker.checkout(self.root, self.sha(worker.PROD)) as published:
            final = subprocess.run([sys.executable, worker.GATE, "--gate", "final", "--story", "story"],
                                   cwd=published, capture_output=True)
        self.assertEqual(final.returncode, 1)
        self.assertEqual(story["final_4k_image_ids"], [])
        self.assertIn("整篇最新页图未齐或页号重复", json.loads(final.stdout)["errors"])

    def test_prompt_path_escape_and_cli_option_rejected(self):
        self.submit(self.request([{"gate": "prompt-plan", "image": "page",
                                   "request": worker.AREA + "/日志/../../secret.json"}]))
        result = self.process()
        self.assertIn("超出范围", result["error"])
        self.assertFalse(result["checks"])
        with self.assertRaises(ValueError):
            worker.gate_command(self.root, self.base, {"gate": "batch", "image": "--help"})

    def test_index_receives_logical_patch_and_only_the_new_parts(self):
        previous = self.encode({**self.data, "fixture": ["kept"] * 180000})
        new = self.encode({**self.data, "fixture": ["kept"] * 180000, "progress": 1})
        first = worker.stage_manifest(self.root, previous)
        worker.refresh_manifest_bridge(self.root)
        self.commit("index")
        self.base = self.sha("HEAD")
        updated = self.root.parent / "updated.json"
        updated.write_bytes(new)
        subprocess.run([sys.executable, str(TOOLS / "Dot准备清单回写.py"), "--base-commit", self.base,
                        "--base-file", str(self.manifest), "--updated-file", str(updated), "--job-id", "job1",
                        "--output-root", str(self.root)], capture_output=True, check=True)
        self.commit("logical request")
        result = self.process()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["logical_manifest"]["sha256"], hashlib.sha256(new).hexdigest())
        self.assertEqual(worker.store.read_git(self.root, worker.PROD), new)
        self.assertEqual(worker.store.read_git(self.root, self.base), previous)
        index = self.git("show", worker.PROD + ":" + worker.MANIFEST)
        self.assertTrue(worker.store.is_index(index))
        added = worker.store.part_names(index) - first
        self.assertEqual(len(added), result["logical_manifest"]["added_parts"])
        self.assertTrue(added)
        for name in first:
            self.assertEqual(self.sha(self.base + ":" + name), self.sha(worker.PROD + ":" + name))

    def test_manifest_mirror_and_fast_forward_pair_on_bare_remote(self):
        new = self.encode({**self.data, "fixture": 1})
        updated = self.root.parent / "updated.json"
        updated.write_bytes(new)
        subprocess.run([sys.executable, str(TOOLS / "Dot准备清单回写.py"), "--base-commit", self.base,
                        "--base-file", str(self.manifest), "--updated-file", str(updated), "--job-id", "job1",
                        "--output-root", str(self.root)], capture_output=True, check=True)
        self.commit("submit prepared patch")
        remote = self.root.parent / "remote.git"
        self.git("clone", "--quiet", "--bare", ".", str(remote))
        self.git("remote", "add", "origin", str(remote))
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_SERVER_URL": "https://github.com",
                                     "GITHUB_REPOSITORY": "org/fixture", "GITHUB_RUN_ID": "123",
                                     "GITHUB_RUN_ATTEMPT": "2"}):
            worker.process(self.root)
        receipt = self.receipt(remote)
        self.assertEqual(receipt["status"], "passed", receipt)
        self.assertEqual(receipt["github_run_id"], "123")
        self.assertEqual(receipt["github_run_attempt"], "2")
        self.assertEqual(receipt["github_run_url"], "https://github.com/org/fixture/actions/runs/123/attempts/2")
        production = worker.oid(remote, worker.PROD)
        self.assertEqual(production, receipt["production_commit"])
        self.assertEqual(worker.git(remote, "show", production + ":" + worker.MANIFEST), new)
        index = worker.git(remote, "show", production + ":" + worker.BRIDGE + "/读取索引.txt")
        entry = json.loads(index.splitlines()[1])["entries"]["production_manifest"]
        self.assertEqual(entry["sha256"], hashlib.sha256(new).hexdigest())
        self.assertTrue(entry["parts"])
        for part in entry["parts"]:
            self.assertTrue(part["path"].startswith("production_manifest/"))
            source = production + ":" + worker.BRIDGE + "/" + part["path"]
            actual = json.loads(worker.git(remote, "show", source).splitlines()[1])
            self.assertEqual(actual["entry"], "production_manifest")
            self.assertEqual(len(actual["data"]), part["chars"])
        self.assertEqual(worker.oid(remote, production + "^"), receipt["checked_commit"])

    def test_wrong_sha_fails_before_writing(self):
        spec = self.patch_spec(self.encode({**self.data, "fixture": 2}))
        spec["patch"]["sha256"] = "0" * 64
        self.submit(spec)
        current = self.sha("HEAD")
        receipt = self.process()
        self.assertIn("SHA-256", receipt["error"])
        self.assertEqual(self.sha(worker.PROD), current)
        self.assertIsNone(receipt["production_commit"])

    def test_other_patch_target_rejected(self):
        other = self.root / "other.txt"
        other.write_bytes(b"old")
        self.commit("other")
        self.base = self.sha("HEAD")
        self.submit(self.patch_spec(b"new", other))
        self.assertIn("只能修改生产清单", self.process()["error"])

    def test_concurrent_manifest_change_preserved(self):
        self.submit(self.patch_spec(self.encode({**self.data, "fixture": 3})))
        concurrent = self.encode({**self.data, "concurrent": True})
        self.manifest.write_bytes(concurrent)
        self.commit("concurrent manifest")
        current = self.sha("HEAD")
        receipt = self.process()
        self.assertIn("基线 blob", receipt["error"])
        self.assertEqual(self.sha(worker.PROD), current)
        self.assertEqual(self.git("show", worker.PROD + ":" + worker.MANIFEST), concurrent)

    def seed_history(self):
        self.data.update(images=[{"image_id": "P10", "budget_id": "original-budget",
            "budget_reconciliation": {"committed_started_count": 6, "remaining_after_local_merge": 14},
            "dot_reviews": [
            {"round": 1, "observations": "原始实读全文", "issue_ids": ["one"]}],
            "dot_repairs": [{"round": 1, "evidence": "真实工具回执"}]}],
            issues=[{"issue_id": "one", "image_ids": ["P10"], "observation": "已登记的问题"}],
            schedule={"dot": {"batch_workflow": {"rounds": [{"round_id": "r1",
                      "members": {"P10": {"round": 1}}}]}}})
        self.manifest.write_bytes(self.encode(self.data))
        self.commit("registered history")
        self.base = self.sha("HEAD")
        return copy.deepcopy(self.data)

    def assert_history_rejected(self, new, expected):
        self.submit(self.patch_spec(self.encode(new)))
        current = self.sha("HEAD")
        result = self.process()
        self.assertEqual(result["status"], "failed")
        self.assertIn(expected, result["error"])
        self.assertEqual(self.sha(worker.PROD), current)

    def test_story_scope_cannot_shrink_but_4k_registration_can_grow(self):
        old = copy.deepcopy(self.data)
        old["stories"] = [{"story_id": "story", "page_count": 2, "source_story": "original.md",
                           "base_image_ids": ["p1", "p2"],
                           "final_4k_image_ids": ["k1"]}]
        new = copy.deepcopy(old)
        new["stories"][0]["final_4k_image_ids"].append("k2")
        self.assertEqual(worker.protect_manifest_history(old, new), [])
        new["stories"][0].update(page_count=3, source_story="revision.md", source_story_history=["original.md"])
        self.assertEqual(worker.protect_manifest_history(old, new), [])
        new["stories"][0]["page_count"] = 1
        with self.assertRaisesRegex(ValueError, "page_count"):
            worker.protect_manifest_history(old, new)
        new["stories"][0]["page_count"] = 3
        new["stories"][0]["base_image_ids"].pop()
        with self.assertRaisesRegex(ValueError, "base_image_ids"):
            worker.protect_manifest_history(old, new)

    def test_issue_rereview_preserves_old_resolution(self):
        new = self.seed_history()
        resolution = {"status": "resolved", "evidence": "prior-read"}
        new["issues"][0]["resolutions"] = {"P10": resolution}
        old = copy.deepcopy(new)
        new["issues"][0]["resolutions"]["P10"] = {"status": "reopened", "evidence": "new-read"}
        with self.assertRaisesRegex(ValueError, "resolutions.P10"):
            worker.protect_manifest_history(old, new)
        new["issues"][0]["resolution_history"] = [{"image_id": "P10", "resolutions": resolution}]
        self.assertEqual(worker.protect_manifest_history(old, new), [])

    def test_cannot_reset_image_budget(self):
        new = self.seed_history()
        new["images"][0]["budget_id"] = "refilled"
        self.assert_history_rejected(new, "budget_id")

    def test_cannot_replenish_consumed_requests(self):
        new = self.seed_history()
        new["images"][0]["budget_reconciliation"]["committed_started_count"] = 0
        new["images"][0]["budget_reconciliation"]["remaining_after_local_merge"] = 20
        self.assert_history_rejected(new, "committed_started_count")

    def test_cannot_change_frozen_round_members(self):
        new = self.seed_history()
        new["schedule"]["dot"]["batch_workflow"]["rounds"][0]["members"] = {}
        self.assert_history_rejected(new, "冻结轮次.members")

    def test_cannot_rewrite_actual_review(self):
        new = self.seed_history()
        new["images"][0]["dot_reviews"][0]["observations"] = "覆盖原记录"
        self.assert_history_rejected(new, "observations")

    def test_can_append_real_issue_and_fix_missing_review_links(self):
        new = self.seed_history()
        new["issues"][0]["prompt_problem_key"] = "family"
        new["issues"].append({"issue_id": "two", "image_ids": ["P10"]})
        new["images"][0]["dot_reviews"][0]["issue_ids"].append("two")
        self.submit(self.patch_spec(self.encode(new)))
        result = self.process()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(json.loads(self.git("show", worker.PROD + ":" + worker.MANIFEST)), new)

    def test_cannot_publish_using_only_manifest_path(self):
        new = self.seed_history()
        new["images"][0]["path"] = "OC_Twilight_Observer/02_故事/篇目/AI同意/P10.png"
        self.assert_history_rejected(new, "须走 publish")

    def test_apply_rejects_remote_only_prompt_check(self):
        new = self.seed_history()
        new["updated_at"] = "fixture"
        spec = self.patch_spec(self.encode(new))
        spec["checks"] = [{"gate": "prompts"}]
        self.submit(spec)
        result = self.process()
        self.assertIn("读取已发布远端", result["error"])
        self.assertIsNone(result["production_commit"])

    def private_original_fixture(self, *, output="page_v010_模型原图.png", state="completed"):
        raw = b"private original fixture"
        identity = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "git_blob": hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(),
            "bytes": len(raw),
        }
        request = {"image_id": "page", "version": "v010", "work_order": "order",
                   "release_id": 20, "asset_id": 30}
        submit = {"gate": "batch", "step": "submit", "work_order": "order"}
        start = {"target_id": "page", "image_version": "v010", "work_order_id": "order", "state": "started"}
        end = {**start, **identity, "state": state, "output_path_or_error": output, "output_git_present": False}
        story = Path("OC_Twilight_Observer/02_故事/fixture")
        manifest = {**self.data,
                    "stories": [{"story_id": "story", "source_story": (story / "story.md").as_posix()}],
                    "images": [{"image_id": "page", "story_id": "story"}]}
        (self.root / story).mkdir(parents=True)
        (self.root / story / "story.md").write_text("Fixture story\n", encoding="utf-8")
        (self.root / story / "原生调用事实.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in (start, end)), encoding="utf-8"
        )
        self.manifest.write_bytes(self.encode(manifest))
        self.commit("private original lookup fixture")
        return raw, identity, request, manifest, [submit]

    def test_private_original_uses_ledger_identity_without_staging_png(self):
        raw, identity, request, manifest, required = self.private_original_fixture()
        with patch.object(worker, "download_private_original", return_value=raw) as download:
            result = worker.materialize_private_original(self.root, self.sha("HEAD"), request,
                                                         manifest, required, local=False)
        download.assert_called_once_with(20, 30, "page_v010.png", len(raw))
        self.assertEqual({key: result[key] for key in identity}, identity)
        destination = "page_v010_模型原图.png"
        self.assertEqual((self.root / destination).read_bytes(), raw)
        self.assertEqual(self.git("status", "--short", "-z").decode(), f"?? {destination}\0")

    def test_private_original_rejects_same_size_content_with_wrong_hash(self):
        raw, _, request, manifest, required = self.private_original_fixture()
        with patch.object(worker, "download_private_original", return_value=b"x" * len(raw)) as download:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                worker.materialize_private_original(self.root, self.sha("HEAD"), request,
                                                    manifest, required, local=False)
        download.assert_called_once()
        self.assertEqual(self.git("status", "--short"), b"")

    def test_private_original_requires_submit_for_its_original_work_order(self):
        _, _, request, manifest, _ = self.private_original_fixture()
        wrong_submit = [{"gate": "batch", "step": "submit", "work_order": "another-order"}]
        with patch.object(worker, "download_private_original") as download:
            with self.assertRaisesRegex(ValueError, "该工单的正式封账"):
                worker.materialize_private_original(self.root, self.sha("HEAD"), request,
                                                    manifest, wrong_submit, local=False)
        download.assert_not_called()
        self.assertEqual(self.git("status", "--short"), b"")

    def test_private_original_rejects_ledger_path_outside_checkout(self):
        _, _, request, manifest, required = self.private_original_fixture(output="../escaped.png")
        with patch.object(worker, "download_private_original") as download:
            with self.assertRaisesRegex(ValueError, "终态不是可核验的 Git 外原图"):
                worker.materialize_private_original(self.root, self.sha("HEAD"), request,
                                                    manifest, required, local=False)
        download.assert_not_called()
        self.assertFalse((self.root.parent / "escaped.png").exists())
        self.assertEqual(self.git("status", "--short"), b"")

    def test_private_original_rejects_a_failed_ledger_event_as_a_source(self):
        _, _, request, manifest, required = self.private_original_fixture(state="failed")
        with patch.object(worker, "download_private_original") as download:
            with self.assertRaisesRegex(ValueError, "需要唯一、已经完成的该版本工单终态"):
                worker.materialize_private_original(self.root, self.sha("HEAD"), request,
                                                    manifest, required, local=False)
        download.assert_not_called()
        self.assertEqual(self.git("status", "--short"), b"")

    def test_staged_rejects_deletions(self):
        path = self.root / "approved.png"
        path.write_bytes(b"historic fixture")
        self.commit("existing tracked file")
        self.base = self.sha("HEAD")
        path.unlink()
        self.submit(self.request([{"gate": "staged"}]))
        result = self.process()
        self.assertEqual(result["status"], "failed")
        self.assertIn("包含删除", result["error"])

    def test_production_advance_during_atomic_push_only_publishes_failure(self):
        self.submit(self.patch_spec(self.encode({**self.data, "fixture": 9})))
        remote = self.root.parent / "racing.git"
        self.git("clone", "--quiet", "--bare", ".", str(remote))
        self.git("remote", "add", "origin", str(remote))
        original = worker.save
        concurrent = []

        def advance_then_save(root, local, tip, runtime, receipt):
            if not concurrent:
                (self.root / "concurrent.txt").write_text("preserve")
                self.commit("unrelated concurrent change")
                self.git("push", "origin", "HEAD:" + worker.PROD)
                concurrent.append(self.sha("HEAD"))
            original(root, local, tip, runtime, receipt)

        with patch.object(worker, "save", advance_then_save):
            worker.process(self.root)
        receipt = self.receipt(remote)
        self.assertEqual(receipt["status"], "failed")
        self.assertIsNone(receipt["production_commit"])
        self.assertIn("推送前已变化", receipt["error"])
        self.assertEqual(worker.oid(remote, worker.PROD), concurrent[0])
        self.assertEqual(worker.oid(remote, worker.PROD + ":" + worker.MANIFEST),
                         self.sha(self.base + ":" + worker.MANIFEST))

    def test_failed_formal_gate_does_not_publish_manifest(self):
        spec = self.patch_spec(self.encode({**self.data, "fixture": 4}))
        spec["checks"].append({"gate": "dot-review", "image": "unknown"})
        self.submit(spec)
        current = self.sha("HEAD")
        receipt = self.process()
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual([c["exit_code"] for c in receipt["checks"]], [0, 1])
        self.assertIn("找不到待核对图片", receipt["checks"][1]["result"]["errors"])
        self.assertEqual(current, self.sha(worker.PROD))

    def test_staged_uses_real_changes_against_base(self):
        file = self.root / "unregistered.png"
        file.write_bytes(b"fixture, no image evidence")
        self.commit("candidate")
        self.submit(self.request([{"gate": "staged"}]))
        result = self.process()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["checks"][0]["exit_code"], 1)
        self.assertIn("unregistered.png", str(result["checks"][0]["result"]["errors"]))


if __name__ == "__main__":
    unittest.main()
