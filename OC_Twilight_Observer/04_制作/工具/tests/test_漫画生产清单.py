import copy
import hashlib
import importlib.util
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("comic_manifest", Path(__file__).parents[1] / "漫画生产清单.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        image = self.root / "page.webp"
        image.write_bytes(b"identity fixture, no visual quality asserted")
        stat = image.stat()
        self.image = {"image_id": "page", "story_id": "story", "version": "v2", "path": image.name,
                      "identity": {"bytes": stat.st_size, "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                                   "host": socket.gethostname(), "mtime_ns": stat.st_mtime_ns},
                      "dot_reviews": [], "dot_repairs": []}
        self.image["review_batch"] = {"batch_id": "batch-v2", "image_version": "v2",
            "image_sha256": self.image["identity"]["sha256"], "execution_mode": "continuous_review_repair",
            "start_image_version": "v2", "start_image_sha256": self.image["identity"]["sha256"], "budget_id": "fixture-budget",
            "status": "completed", "completed_at": "2026-11-25T09:00:00+08:00"}
        for number, focus in enumerate(sorted(gate.FOCUSES), 1):
            self.image["dot_reviews"].append({"round": number, "focus": focus, "reviewer": f"fixture-agent-{number}",
                "reviewer_role": "independent_reviewer", "batch_id": "batch-v2", **self.fresh_context(number),
                "image_version": "v2", "image_sha256": self.image["identity"]["sha256"],
                "opened_image": True, "reviewed_at": "2026-11-25T09:00:00+08:00",
                "evidence": f"fixture-read-{number}", "observations": "fixture only", "outcome": "pass", **self.critical_check()})
        self.image["dot_repairs"] = [self.no_repair(r) for r in self.image["dot_reviews"]]
        self.image["main_review"] = {"reviewer": "main", "actual_reader": "fixture-final-agent", "outcome": "pass",
            "batch_id": "batch-v2", "image_version": "v2", "image_sha256": self.image["identity"]["sha256"],
            "opened_image": True, "evidence": "fixture-final-read", "reviewed_at": "2026-11-25T09:00:00+08:00",
            "observations": "fixture only", "reviewed_through_round": 5, **self.fresh_context("final"), **self.critical_check()}
        self.image["release_decision"] = None
        self.data = {"schema_version": 1, "stories": [{"story_id": "story", "page_count": 1, "base_image_ids": ["page"], "final_4k_image_ids": []}],
                     "images": [self.image], "issues": []}

    @staticmethod
    def fresh_context(number):
        return {"context_mode": "fresh_subagent", "context_id": f"fixture-context-{number}",
                "context_evidence": f"fixture-spawn-{number}", "history_inherited": False,
                "memory_attached": False, "previous_reviews_visible": False, "kb_used": False}

    @staticmethod
    def critical_check():
        return {"decision_basis": "current_image_and_acceptance", "prior_verdict_used_as_evidence": False,
                "challenge_checks": [{"question": "fixture countercheck", "location": "panel 1",
                                      "observation": "fixture only, no visual quality asserted", "result": "pass"}]}

    @staticmethod
    def no_repair(review):
        return {"batch_id": review["batch_id"], "round": review["round"], "action": "no_repair_needed",
                "input_version": review["image_version"], "input_sha256": review["image_sha256"],
                "output_version": review["image_version"], "output_sha256": review["image_sha256"],
                "review_evidence": review["evidence"], "completed_at": review["reviewed_at"],
                "evidence": f"fixture-no-repair-{review['round']}"}

    def first_round_image_repair(self):
        old_digest = self.image["identity"]["sha256"]
        file = self.root / self.image["path"]
        file.write_bytes(b"repaired fixture, still no visual quality asserted")
        stat = file.stat()
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        self.image.update(version="v3", identity={"bytes": stat.st_size, "sha256": digest,
                          "host": socket.gethostname(), "mtime_ns": stat.st_mtime_ns})
        self.image["review_batch"].update(image_version="v3", image_sha256=digest)
        self.image["dot_reviews"][0].update(outcome="fail", issue_ids=["repair-target"])
        self.image["dot_reviews"][0]["challenge_checks"][0]["result"] = "fail"
        for r in self.image["dot_reviews"][1:]:
            r.update(image_version="v3", image_sha256=digest)
        self.image["dot_repairs"] = [self.no_repair(r) for r in self.image["dot_reviews"]]
        self.image["dot_repairs"][0].update(action="repaired", target="image", output_version="v3",
            output_sha256=digest, tool="imagegen", tool_receipt="fixture-model-call", prompt_path="fixture.txt",
            budget_id="fixture-budget", addressed_issue_ids=["repair-target"], evidence="fixture-repair")
        self.data["issues"] = [{"issue_id": "repair-target", "image_ids": ["page"], "resolutions": {
            "page": {"status": "resolved", "verified_version": "v3", "evidence": "fixture-final-review"}}}]
        return old_digest

    def test_complete_records_allow_base_image_gate_but_do_not_claim_visual_review(self):
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_five_labels_from_one_read_are_rejected(self):
        for review in self.image["dot_reviews"]:
            review["evidence"] = "one-read"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_old_version_reviews_do_not_transfer(self):
        self.image["version"] = "v3"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_open_problem_blocks_five_passes(self):
        self.data["issues"] = [{"issue_id": "wrong-speaker", "image_ids": ["page"], "resolutions": {}}]
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_changed_bytes_block_old_review(self):
        (self.root / self.image["path"]).write_bytes(b"different picture")
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_4k_requires_independent_main_review_and_complete_story(self):
        self.image["main_review"] = None
        self.assertTrue(gate.story_gate(self.data, "story", self.root))
        self.assertTrue(gate.story_gate(self.data, "story", self.root, final=True))

    def test_unknown_round_and_duplicate_id_are_rejected(self):
        self.image["dot_reviews"][-1]["outcome"] = "unknown"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.data["images"].append(copy.deepcopy(self.image))
        self.assertTrue(gate.check_manifest(self.data))

    def test_previous_batch_five_passes_cannot_complete_new_batch(self):
        self.image["review_batch"]["batch_id"] = "new-batch"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_running_batch_and_hourly_accumulation_do_not_allow_commit(self):
        self.image["review_batch"]["status"] = "running"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.image["review_batch"]["status"] = "completed"
        self.image["review_batch"]["execution_mode"] = "one_round_per_hour"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_reusing_a_context_with_different_read_ids_is_rejected(self):
        for review in self.image["dot_reviews"]:
            review["context_id"] = "shared-context"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_ambient_memory_or_visible_prior_verdict_does_not_block_actual_review(self):
        for field in ["history_inherited", "memory_attached", "previous_reviews_visible"]:
            with self.subTest(field=field):
                for value in (True, None):
                    self.image["dot_reviews"][0][field] = value
                    self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
                self.image["dot_reviews"][0][field] = False

    def test_active_kb_lookup_and_false_context_metadata_are_rejected(self):
        self.image["dot_reviews"][0]["kb_used"] = True
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.image["dot_reviews"][0]["kb_used"] = False
        self.image["dot_reviews"][0]["memory_attached"] = "false"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_agreeing_with_prior_pass_without_current_basis_is_rejected(self):
        self.image["dot_reviews"][0]["prior_verdict_used_as_evidence"] = True
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_challenge_requires_current_picture_location_and_observation(self):
        self.image["dot_reviews"][0]["challenge_checks"] = []
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.image["dot_reviews"][0].update(self.critical_check())
        self.image["dot_reviews"][0]["challenge_checks"][0]["observation"] = ""
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_pass_cannot_ignore_failed_or_uncertain_countercheck(self):
        for result in ("fail", "uncertain"):
            with self.subTest(result=result):
                self.image["dot_reviews"][0]["challenge_checks"][0]["result"] = result
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_claiming_fresh_context_without_creation_evidence_is_rejected(self):
        self.image["dot_reviews"][0]["context_evidence"] = ""
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_dot_five_passes_allow_commit_before_later_main_review(self):
        self.image["main_review"] = None
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertTrue(gate.story_gate(self.data, "story", self.root))

    def test_later_main_review_cannot_refer_to_another_batch_or_reuse_worker_context(self):
        self.image["main_review"]["batch_id"] = "old-batch"
        self.assertTrue(gate.story_gate(self.data, "story", self.root))
        self.image["main_review"]["batch_id"] = "batch-v2"
        self.image["main_review"]["context_id"] = self.image["dot_reviews"][0]["context_id"]
        self.assertTrue(gate.story_gate(self.data, "story", self.root))

    def test_acceptance_repair_keeps_failed_history_without_resetting_five_rounds(self):
        self.image["dot_reviews"][0].update(outcome="fail", issue_ids=["uncertainty"])
        self.image["dot_repairs"][0].update(action="repaired", target="acceptance",
            source_revision_before="brief-v1", source_revision_after="brief-v2",
            addressed_issue_ids=["uncertainty"], evidence="fixture-source-correction")
        self.data["issues"] = [{"issue_id": "uncertainty", "image_ids": ["page"], "resolutions": {
            "page": {"status": "resolved", "verified_version": "v2", "evidence": "fixture-resolution"}}}]
        self.assertEqual(len(self.image["dot_reviews"]), 5)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_image_repair_advances_next_input_without_resetting_rounds(self):
        self.first_round_image_repair()
        self.assertEqual(len(self.image["dot_reviews"]), 5)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_missing_repair_record_blocks_next_round(self):
        self.image["dot_repairs"].pop(0)
        self.assertTrue(gate.review_errors(self.image))

    def test_next_round_cannot_review_image_from_before_repair(self):
        old_digest = self.first_round_image_repair()
        self.image["dot_reviews"][1].update(image_version="v2", image_sha256=old_digest)
        self.assertTrue(gate.review_errors(self.image))

    def test_image_repair_requires_actual_model_receipt(self):
        self.first_round_image_repair()
        self.image["dot_repairs"][0].pop("tool_receipt")
        self.assertTrue(gate.review_errors(self.image))

    def test_next_review_must_wait_until_repair_finished(self):
        self.image["dot_repairs"][0]["completed_at"] = "2026-11-25T09:00:01+08:00"
        self.assertTrue(gate.review_errors(self.image))

    def test_fifth_round_repair_cannot_release_unreviewed_new_image(self):
        review = self.image["dot_reviews"][-1]
        review.update(outcome="fail")
        review["challenge_checks"][0]["result"] = "fail"
        digest = hashlib.sha256(b"unreviewed final fixture").hexdigest()
        self.image["dot_repairs"][-1].update(action="repaired", target="image", output_version="v3",
            output_sha256=digest, tool="imagegen", tool_receipt="fixture-last-repair", prompt_path="fixture.txt",
            budget_id="fixture-budget", addressed_issue_ids=["last-issue"])
        self.image["version"] = "v3"
        self.image["identity"]["sha256"] = digest
        self.image["review_batch"].update(image_version="v3", image_sha256=digest)
        self.assertTrue(any("最后修改" in e for e in gate.review_errors(self.image)))

    def test_extra_review_can_confirm_fifth_repair_without_restarting_five_rounds(self):
        last = self.image["dot_reviews"][-1]
        last.update(outcome="fail", issue_ids=["last-repair"])
        last["challenge_checks"][0]["result"] = "fail"
        file = self.root / self.image["path"]
        file.write_bytes(b"last repaired fixture, no visual assertion")
        stat = file.stat()
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        self.image.update(version="v3", identity={"bytes": stat.st_size, "sha256": digest,
            "host": socket.gethostname(), "mtime_ns": stat.st_mtime_ns})
        self.image["review_batch"].update(image_version="v3", image_sha256=digest)
        self.image["dot_repairs"][-1].update(action="repaired", target="image", output_version="v3",
            output_sha256=digest, tool="imagegen", tool_receipt="fixture-last-call", prompt_path="fixture.txt",
            budget_id="fixture-budget", addressed_issue_ids=["last-repair"])
        review = copy.deepcopy(last)
        review.update(round=6, image_version="v3", image_sha256=digest, outcome="pass",
                      evidence="fixture-read-6", **self.fresh_context(6), **self.critical_check())
        review.pop("issue_ids")
        self.image["dot_reviews"].append(review)
        self.image["dot_repairs"].append(self.no_repair(review))
        self.data["issues"] = [{"issue_id": "last-repair", "image_ids": ["page"], "resolutions": {
            "page": {"status": "resolved", "verified_version": "v3", "evidence": "fixture-read-6"}}}]
        self.assertEqual(len(self.image["dot_reviews"]), 6)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_later_main_review_must_cover_additional_round(self):
        review = copy.deepcopy(self.image["dot_reviews"][0])
        review.update(round=6, focus=self.image["dot_reviews"][0]["focus"],
                      evidence="fixture-read-6", **self.fresh_context(6))
        self.image["dot_reviews"].append(review)
        self.image["dot_repairs"].append(self.no_repair(review))
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertTrue(gate.story_gate(self.data, "story", self.root))

    def test_staged_gate_allows_dot_reviewed_image_without_main_signature(self):
        import json
        self.image["main_review"] = None
        manifest = self.root / "OC_Twilight_Observer/04_制作/漫画生产清单.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(self.data), encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "--", self.image["path"], str(manifest.relative_to(self.root))], cwd=self.root, check=True)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        self.image["dot_reviews"].pop()
        manifest.write_text(json.dumps(self.data), encoding="utf-8")
        subprocess.run(["git", "add", "--", str(manifest.relative_to(self.root))], cwd=self.root, check=True)
        self.assertTrue(gate.staged_gate(self.data, self.root))

    def test_final_4k_needs_dot_five_but_no_new_main_signature(self):
        final = copy.deepcopy(self.image)
        final.update(image_id="page-4k", kind="4k", width=4096, height=4096,
                     render_method="model_rerender", source_base_image_id="page", main_review=None)
        self.data["images"].append(final)
        self.data["stories"][0]["final_4k_image_ids"] = ["page-4k"]
        self.assertEqual(gate.story_gate(self.data, "story", self.root, final=True), [])
        self.image["main_review"] = None
        self.assertTrue(gate.story_gate(self.data, "story", self.root, final=True))

    def test_unlocated_failed_round_is_not_silently_ignored(self):
        self.image["dot_reviews"][0]["outcome"] = "fail"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))


if __name__ == "__main__":
    unittest.main()
