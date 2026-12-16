import copy
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
spec = importlib.util.spec_from_file_location("comic_manifest", Path(__file__).parents[1] / "漫画生产清单.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

import 漫画清单存储 as storage
from 漫画提示词留档 import DOT_WORKFLOW_POLICY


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
                "review_scope": "full_image", "checked_categories": sorted(gate.FOCUSES),
                "challenge_checks": [{"question": "fixture countercheck", "location": "panel 1",
                                      "observation": "fixture only, no visual quality asserted", "result": "pass"}]}

    @staticmethod
    def no_repair(review):
        return {"batch_id": review["batch_id"], "round": review["round"], "action": "no_repair_needed",
                "input_version": review["image_version"], "input_sha256": review["image_sha256"],
                "output_version": review["image_version"], "output_sha256": review["image_sha256"],
                "review_evidence": review["evidence"], "completed_at": review["reviewed_at"],
                "evidence": f"fixture-no-repair-{review['round']}"}

    def reader_impact_batch(self, count=3):
        self.image["review_batch"]["policy_version"] = gate.READER_IMPACT_POLICY
        self.image["dot_reviews"] = self.image["dot_reviews"][:count]
        self.image["dot_repairs"] = self.image["dot_repairs"][:count]
        for review in self.image["dot_reviews"] + [self.image["main_review"]]:
            if review is None:
                continue
            review.update(policy_version=gate.READER_IMPACT_POLICY, issues=[])
            for check in review["challenge_checks"]:
                check.update(severity="blocking", reader_impact="fixture: 未发现导致人物、动作或对白误读的风险")
        if self.image["main_review"]:
            self.image["main_review"]["reviewed_through_round"] = len(self.image["dot_reviews"])

    def existing_pixel_reassessment(self):
        self.image_repair_in_round(1)
        source = copy.deepcopy(self.image["review_batch"])
        source["presentation_status"] = "abandoned"
        self.image["review_batch_history"] = [source]
        self.image["presentation_iteration"] = {"status": "pending"}
        batch = self.image["review_batch"] = copy.deepcopy(source)
        batch.update(batch_id="reader-reassessment", policy_version=gate.READER_IMPACT_POLICY,
            policy_reassessment_source_batch_id=source["batch_id"], start_image_version=self.image["version"],
            start_image_sha256=self.image["identity"]["sha256"])
        original_reviews = list(self.image["dot_reviews"])
        original_repairs = list(self.image["dot_repairs"])
        self.image["dot_reviews"] = copy.deepcopy(original_reviews[-3:])
        self.image["dot_repairs"] = []
        self.reader_impact_batch()
        for number, review in enumerate(self.image["dot_reviews"], 1):
            review.update(round=number, batch_id=batch["batch_id"], evidence=f"reassessed-read-{number}",
                reviewed_at="2026-11-30T10:00:00+08:00", **self.fresh_context(f"reassessed-{number}"))
            self.image["dot_repairs"].append(self.no_repair(review))
        self.image["dot_reviews"] = original_reviews + self.image["dot_reviews"]
        self.image["dot_repairs"] = original_repairs + self.image["dot_repairs"]
        self.image["main_review"] = None
        self.image["policy_reassessment"] = {"policy_version": gate.READER_IMPACT_POLICY,
            "mode": "existing_pixels_only", "source_batch_id": source["batch_id"],
            "image_version": self.image["version"], "image_sha256": self.image["identity"]["sha256"],
            "preserved_budget_id": source["budget_id"], "repairs_used_before": 1,
            "authorized_at": "2026-11-30T09:00:00+08:00", "authorization_evidence": "fixture-user-confirmation"}
        return self.image["policy_reassessment"]

    def image_repair_in_round(self, number=1):
        old_digest = self.image["identity"]["sha256"]
        file = self.root / self.image["path"]
        file.write_bytes(b"repaired fixture, still no visual quality asserted")
        stat = file.stat()
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        self.image.update(version="v3", identity={"bytes": stat.st_size, "sha256": digest,
                          "host": socket.gethostname(), "mtime_ns": stat.st_mtime_ns})
        self.image["review_batch"].update(image_version="v3", image_sha256=digest)
        self.image["dot_reviews"][number - 1].update(outcome="fail", issue_ids=["repair-target"])
        self.image["dot_reviews"][number - 1]["challenge_checks"][0]["result"] = "fail"
        for r in self.image["dot_reviews"][number:]:
            r.update(image_version="v3", image_sha256=digest)
        self.image["dot_repairs"] = [self.no_repair(r) for r in self.image["dot_reviews"]]
        self.image["dot_repairs"][number - 1].update(action="repaired", target="image", output_version="v3",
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

    def test_resolution_history_list_is_rejected_at_manifest_boundary(self):
        self.data["issues"] = [{"issue_id": "user-hand", "image_ids": ["page"],
                                "resolutions": [{"state": "candidate_pending_user"}]}]
        original = copy.deepcopy(self.data)
        errors = gate.check_manifest(self.data)
        self.assertTrue(any("resolutions必须" in error for error in errors))
        self.assertEqual(self.data, original)
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(self.data))
        output = io.StringIO()
        with redirect_stdout(output):
            result = gate.main(["--manifest", str(manifest), "--gate", "dot-review", "--image", "page"])
        self.assertEqual(result, 1)
        self.assertTrue(any("resolutions必须" in error for error in json.loads(output.getvalue())["errors"]))

    def test_resolution_values_must_be_objects(self):
        self.data["issues"] = [{"issue_id": "user-hand", "image_ids": ["page"], "resolutions": {"page": []}}]
        self.assertTrue(any("resolutions必须" in error for error in gate.check_manifest(self.data)))

    def test_candidate_history_does_not_resolve_an_issue(self):
        self.data["issues"] = [{"issue_id": "user-hand", "image_ids": ["page"], "resolutions": {},
                                "resolution_history": [{"state": "candidate_pending_user"}]}]
        self.assertEqual(gate.check_manifest(self.data), [])
        self.assertTrue(any("user-hand" in error for error in gate.image_gate(self.data, self.image, self.root)))

    def test_changed_bytes_block_old_review(self):
        (self.root / self.image["path"]).write_bytes(b"different picture")
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_4k_requires_independent_main_review_and_complete_story(self):
        self.image["main_review"] = None
        self.assertTrue(gate.story_gate(self.data, "story", self.root))
        self.assertTrue(gate.story_gate(self.data, "story", self.root, final=True))

    def test_ds_supply_requires_every_story_in_the_active_batch_to_pass_final(self):
        active_stories = [
            {"story_id": f"previous-{slot}", "cycle_id": "previous", "page_count": 1}
            for slot in range(1, 11)
        ]
        self.data["stories"] = active_stories + [{"story_id": "next-01", "cycle_id": "next", "page_count": 1}]
        self.data["daily_production_policy"] = {
            "active_cycle_id": "previous",
            "story_supply_requires_previous_final": True,
        }

        with patch.object(gate, "story_gate", side_effect=[[]] * 9 + [["终版未齐"]]) as final_check:
            errors, detail = gate.ds_supply_gate(self.data, self.root)
        self.assertEqual(errors, ["previous-10: 终版未齐"])
        self.assertEqual(detail["final_pass_count"], 9)
        self.assertEqual([call.args[1] for call in final_check.call_args_list],
                         [story["story_id"] for story in active_stories])
        self.assertTrue(all(call.kwargs == {"final": True} for call in final_check.call_args_list))

        with patch.object(gate, "story_gate", return_value=[]):
            errors, detail = gate.ds_supply_gate(self.data, self.root)
        self.assertEqual(errors, [])
        self.assertEqual(detail["final_pass_count"], 10)

    def test_ds_supply_blocks_an_incomplete_active_batch(self):
        self.data["stories"][0]["cycle_id"] = "previous"
        self.data["daily_production_policy"] = {
            "active_cycle_id": "previous",
            "story_supply_requires_previous_final": True,
        }
        with patch.object(gate, "story_gate") as final_check:
            errors, detail = gate.ds_supply_gate(self.data, self.root)
        self.assertEqual(errors, ["活动批须有十篇故事，实际登记 1 篇"])
        self.assertEqual(detail["final_pass_count"], 0)
        final_check.assert_not_called()

    def test_dot_4k_requires_versioned_later_review_from_another_reader(self):
        self.reader_impact_batch()
        review = self.image["main_review"]
        review.update(reviewer="dot", reviewer_role="independent_reviewer",
                      opened_at="2026-11-25T09:01:00+08:00", reviewed_at="2026-11-25T09:02:00+08:00")
        self.assertTrue(gate.story_gate(self.data, "story", self.root))
        review["workflow_policy"] = DOT_WORKFLOW_POLICY
        self.assertEqual(gate.story_gate(self.data, "story", self.root), [])
        checks = {
            "reviewer": "other",
            "workflow_policy": "unknown",
            "reviewer_role": "production",
            "actual_reader": self.image["dot_reviews"][0]["reviewer"],
            "context_id": self.image["dot_reviews"][0]["context_id"],
            "context_evidence": self.image["dot_reviews"][0]["context_evidence"],
            "evidence": self.image["dot_reviews"][0]["evidence"],
            "image_version": "old-version",
            "image_sha256": "old-image",
            "reviewed_through_round": 2,
            "opened_at": "2026-11-25T08:59:59+08:00",
        }
        for key, invalid in checks.items():
            with self.subTest(key=key):
                valid, review[key] = review[key], invalid
                self.assertTrue(gate.story_gate(self.data, "story", self.root))
                review[key] = valid
        self.image["dot_reviews"] = self.image["dot_reviews"][:2]
        self.image["dot_repairs"] = self.image["dot_repairs"][:2]
        review["reviewed_through_round"] = 2
        self.assertTrue(gate.story_gate(self.data, "story", self.root))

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

    def test_reader_impact_three_complete_passes_do_not_require_five_focus_rounds(self):
        self.reader_impact_batch()
        for review in self.image["dot_reviews"]:
            review["focus"] = "balloons_reading"
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertEqual(gate.story_gate(self.data, "story", self.root), [])

    def test_reader_impact_advisory_checks_and_issues_do_not_block_pass(self):
        self.reader_impact_batch()
        review = self.image["dot_reviews"][0]
        for result in ("fail", "uncertain"):
            with self.subTest(result=result):
                review["challenge_checks"][0].update(result=result, severity="advisory",
                    reader_impact="发丝小偏差不影响身份、动作或阅读")
                review["issues"] = [{"severity": "advisory", "reader_impact": "发丝差异不影响阅读"}]
                self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_reader_impact_blocking_checks_or_issues_cannot_coexist_with_pass(self):
        self.reader_impact_batch()
        review = self.image["dot_reviews"][0]
        for result in ("fail", "uncertain"):
            with self.subTest(result=result):
                review["challenge_checks"][0]["result"] = result
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        review["challenge_checks"][0]["result"] = "pass"
        review["issues"] = [{"severity": "blocking", "reader_impact": "气泡尾指向别人，读者会误认说话者"}]
        self.assertTrue(any("issues仍有" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.image["main_review"]["issues"] = review["issues"]
        self.assertTrue(gate.main_review_errors(self.image))

    def test_reader_impact_requires_known_classification_and_actual_impact(self):
        self.reader_impact_batch()
        review = self.image["dot_reviews"][0]
        original = copy.deepcopy(review["challenge_checks"][0])
        for changes in ({"severity": None}, {"severity": "minor"}, {"reader_impact": ""},
                        {"reader_impact": "不符合分镜。"}):
            with self.subTest(changes=changes):
                review["challenge_checks"][0] = {**original, **changes}
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        review["challenge_checks"][0] = copy.deepcopy(original)
        review["challenge_checks"][0].pop("severity")
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        review["challenge_checks"][0] = copy.deepcopy(original)
        for issue in ({"reader_impact": "发丝不影响阅读"}, {"severity": "advisory"},
                      {"severity": "minor", "reader_impact": "发丝不影响阅读"}):
            with self.subTest(issue=issue):
                review["issues"] = [issue]
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_reader_impact_requires_explicit_full_scope_categories_and_issue_list(self):
        self.reader_impact_batch()
        review = self.image["dot_reviews"][0]
        for field in ("review_scope", "checked_categories", "issues"):
            with self.subTest(field=field):
                old = review.pop(field)
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))
                review[field] = old
        review["checked_categories"] = ["balloons_reading"]
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_new_policy_two_passes_or_mixed_old_policy_cannot_complete(self):
        self.reader_impact_batch(count=2)
        self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.setUp()
        self.reader_impact_batch()
        self.image["dot_reviews"][0].pop("policy_version")
        self.assertTrue(any("尺度" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.setUp()
        self.image["dot_reviews"] = self.image["dot_reviews"][:3]
        self.image["dot_repairs"] = self.image["dot_repairs"][:3]
        self.assertTrue(any("不足五轮" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_reader_impact_three_passes_still_need_distinct_actual_contexts(self):
        self.reader_impact_batch()
        for review in self.image["dot_reviews"]:
            review.update(context_mode="existing_session", batch_round_id="wave", context_id="one-actual-session")
        self.assertTrue(any("重复使用" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_unknown_policy_is_rejected_instead_of_falling_back_to_legacy(self):
        self.reader_impact_batch()
        self.image["review_batch"]["policy_version"] = "reader-impact-v2"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.image["review_batch"]["policy_version"] = gate.READER_IMPACT_POLICY
        self.image["dot_reviews"][0]["policy_version"] = "reader-impact-v2"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_historical_issue_needs_current_read_reassessment_not_global_advisory(self):
        self.reader_impact_batch()
        issue = {"issue_id": "old-hair", "image_ids": ["page"], "policy_version": gate.READER_IMPACT_POLICY,
                 "severity": "advisory", "reader_impact": "发丝差异不影响阅读", "resolutions": {}}
        self.data["issues"] = [issue]
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        reassessment = {"policy_version": gate.READER_IMPACT_POLICY, "severity": "advisory",
            "verified_version": self.image["version"], "evidence": self.image["dot_reviews"][0]["evidence"],
            "reader_impact": "当前发丝轮廓虽不同，但身份、动作和故事因果均清楚，不阻断阅读"}
        issue["reassessments"] = {"page": reassessment}
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertEqual(gate.check_manifest(self.data), [])
        self.assertFalse(issue["resolutions"])
        for field, value in (("verified_version", "v1"), ("evidence", "unbound-report"),
                             ("reader_impact", ""), ("severity", "minor"), ("policy_version", "unknown")):
            with self.subTest(field=field):
                old = reassessment[field]
                reassessment[field] = value
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))
                reassessment[field] = old
        issue.pop("severity")
        self.assertTrue(gate.check_manifest(self.data))
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_legacy_batch_cannot_use_advisory_reclassification_to_bypass_open_issue(self):
        self.data["issues"] = [{"issue_id": "old", "image_ids": ["page"], "reassessments": {"page": {
            "policy_version": gate.READER_IMPACT_POLICY, "severity": "advisory", "verified_version": "v2",
            "evidence": "fixture-read-1", "reader_impact": "不影响阅读"}}}]
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_original_pixel_reassessment_can_recheck_abandoned_history_without_resetting_usage(self):
        record = self.existing_pixel_reassessment()
        self.assertEqual(record["repairs_used_before"], 1)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertEqual(len(self.image["dot_reviews"]), 8)
        self.assertEqual(sum(r["action"] == "repaired" for r in self.image["dot_repairs"]), 1)

    def test_original_pixel_reassessment_requires_source_identity_budget_and_actual_usage(self):
        self.existing_pixel_reassessment()
        original = copy.deepcopy(self.image)
        mutations = (
            lambda: self.image.update(review_batch_history=[]),
            lambda: self.image["policy_reassessment"].update(preserved_budget_id="new-budget"),
            lambda: self.image["review_batch_history"][0].update(image_sha256="other-pixels"),
            lambda: self.image["policy_reassessment"].update(image_version="v1"),
            lambda: self.image["policy_reassessment"].update(repairs_used_before=0),
            lambda: self.image["policy_reassessment"].update(authorization_evidence=""),
            lambda: self.image["policy_reassessment"].update(authorized_at="2026-12-01T09:00:00+08:00"),
            lambda: self.image["review_batch"].update(policy_reassessment_source_batch_id="missing"),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                self.image.clear()
                self.image.update(copy.deepcopy(original))
                mutate()
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_original_pixel_reassessment_cannot_repair_acceptance_or_pixels(self):
        self.existing_pixel_reassessment()
        repair = self.image["dot_repairs"][-1]
        repair.update(action="repaired", target="acceptance", source_revision_before="old",
            source_revision_after="new", addressed_issue_ids=["real-problem"])
        self.assertTrue(any("不得返修" in e for e in gate.image_gate(self.data, self.image, self.root)))
        repair.update(action="no_repair_needed", output_version="v4", output_sha256="new-pixels")
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def reclassified_pixel_failure(self):
        self.existing_pixel_reassessment()
        batch_id = self.image["review_batch"]["batch_id"]
        follows = [r for r in self.image["dot_reviews"] if r["batch_id"] == batch_id]
        failed = copy.deepcopy(follows[0])
        failed.update(round=1, evidence="reassessed-original-fail", outcome="fail",
                      reviewed_at="2026-11-30T10:00:00+08:00", **self.fresh_context("reader-fail"))
        failed["issues"] = [{"issue_id": "reader-issue", "severity": "blocking", "location": "P2袖口",
                             "observation": "袖口动作阶段不完全符合分镜", "reader_impact": "袖口动作是否已完成尚待判断"}]
        failed["issue_ids"] = ["reader-issue"]
        failed["challenge_checks"][0].update(question="袖口动作是否完成？", observation="袖口静态只显示一个阶段",
                                              result="uncertain", reader_impact="袖口动作阶段需后续完整实读核对")
        for n, follow in enumerate(follows, 2):
            follow.update(round=n, reviewed_at=f"2026-11-30T10:0{n}:00+08:00")
            follow["challenge_checks"][0].update(question="袖口动作是否能自然读懂？",
                                                  observation="袖口处的手与白衫明确，静态动作阶段不影响理解")
        declaration = {"policy_version": gate.READER_IMPACT_POLICY, "severity": "advisory",
                       "verified_version": self.image["version"], "verified_sha256": self.image["identity"]["sha256"],
                       "evidence": follows[0]["evidence"], "reader_impact": "袖口只显示一个动作阶段，读者仍能理解借针线的动机",
                       "source_check_indices": [0], "followup_check_indices": [0], "object_anchor": "袖口",
                       "object_match_reason": "前后检查均实际核对P2袖口及手的静态动作，并非依赖整体通过"}
        failed["blocking_reassessments"] = {"reader-issue": declaration}
        self.image["dot_reviews"].append(failed)
        self.image["dot_repairs"] = [r for r in self.image["dot_repairs"] if r["batch_id"] != batch_id]
        self.image["dot_repairs"] += [self.no_repair(r) for r in follows]
        blocked = self.no_repair(failed)
        blocked["action"] = "blocked"
        self.image["dot_repairs"].append(blocked)
        self.data["issues"] = [{"issue_id": "reader-issue", "image_ids": ["page"],
                                "reassessments": {"page": copy.deepcopy(declaration)}, "resolutions": {}}]
        return failed, follows, declaration

    def test_original_pixel_failure_can_be_reclassified_by_specific_later_actual_read(self):
        failed, follows, declaration = self.reclassified_pixel_failure()
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertEqual(failed["outcome"], "fail")
        self.assertEqual(failed["issues"][0]["severity"], "blocking")
        self.assertEqual(failed["challenge_checks"][0]["result"], "uncertain")
        self.assertEqual(self.image["dot_repairs"][-1]["action"], "blocked")

    def test_reclassified_failure_never_counts_towards_three_actual_passes(self):
        failed, follows, declaration = self.reclassified_pixel_failure()
        self.image["dot_reviews"].remove(follows[-1])
        self.image["dot_repairs"] = [r for r in self.image["dot_repairs"]
                                     if r["batch_id"] != failed["batch_id"] or r["round"] != 4]
        self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_specific_single_character_chinese_object_can_bind_actual_checks(self):
        failed, follows, declaration = self.reclassified_pixel_failure()

        def replace_object(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(item, str):
                        value[key] = item.replace("袖口", "书")
                    else:
                        replace_object(item)
            elif isinstance(value, list):
                for item in value:
                    replace_object(item)

        replace_object(self.image)
        replace_object(self.data)
        self.assertEqual(declaration["object_anchor"], "书")
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        self.assertEqual(failed["outcome"], "fail")

    def test_generic_single_character_is_not_a_specific_object_anchor(self):
        for anchor in ("人", "图", "手", "物", "字", "", None):
            with self.subTest(anchor=anchor):
                self.assertFalse(gate.specific_object_anchor(anchor))

    def test_reclassification_rejects_missing_or_unrelated_issue_and_check_mapping(self):
        failed, follows, declaration = self.reclassified_pixel_failure()
        original = copy.deepcopy(self.image)
        mutations = (
            lambda r, d: r.pop("blocking_reassessments"),
            lambda r, d: r["issues"][0].pop("issue_id"),
            lambda r, d: r.update(issue_ids=[]),
            lambda r, d: r["blocking_reassessments"].update(other=copy.deepcopy(d)),
            lambda r, d: r["issues"].append({**copy.deepcopy(r["issues"][0]), "issue_id": "unreclassified"}),
            lambda r, d: d.update(source_check_indices=[]),
            lambda r, d: d.update(source_check_indices=[99]),
            lambda r, d: d.update(followup_check_indices=[]),
            lambda r, d: d.update(followup_check_indices=[99]),
            lambda r, d: d.update(object_anchor="气泡"),
            lambda r, d: d.update(object_anchor="人物"),
            lambda r, d: d.update(object_match_reason=""),
            lambda r, d: r["challenge_checks"][0].update(result="pass"),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                self.image.clear()
                self.image.update(copy.deepcopy(original))
                r = self.image["dot_reviews"][-1]
                mutate(r, r["blocking_reassessments"]["reader-issue"])
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_reclassification_rejects_fake_cross_version_partial_or_nonlater_evidence(self):
        failed, follows, declaration = self.reclassified_pixel_failure()
        original = copy.deepcopy(self.image)
        mutations = (
            lambda r, d, f: d.update(evidence="unbound-fake-pass"),
            lambda r, d, f: d.update(verified_sha256="other-pixels"),
            lambda r, d, f: d.update(verified_version="v1"),
            lambda r, d, f: d.update(reader_impact=""),
            lambda r, d, f: d.update(severity="blocking"),
            lambda r, d, f: f.update(image_sha256="other-pixels"),
            lambda r, d, f: f.update(reviewed_at=r["reviewed_at"]),
            lambda r, d, f: f.update(context_id=r["context_id"]),
            lambda r, d, f: f.update(context_evidence=r["context_evidence"]),
            lambda r, d, f: f.update(review_scope="partial"),
            lambda r, d, f: f.update(checked_categories=["identity_outfit"]),
            lambda r, d, f: f.update(opened_image=False),
            lambda r, d, f: f.update(observations=[]),
            lambda r, d, f: f["challenge_checks"][0].update(observation="另一个气泡的尾巴清楚", question="气泡归属是否清楚？"),
            lambda r, d, f: f["challenge_checks"][0].update(result="uncertain"),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(mutation=index):
                self.image.clear()
                self.image.update(copy.deepcopy(original))
                r = self.image["dot_reviews"][-1]
                d = r["blocking_reassessments"]["reader-issue"]
                follow = next(f for f in self.image["dot_reviews"] if f.get("evidence") == d["evidence"])
                mutate(r, d, follow)
                self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_reclassification_cannot_bypass_unrelated_legacy_or_mutated_pixel_batches(self):
        failed, follows, declaration = self.reclassified_pixel_failure()
        self.image.pop("policy_reassessment")
        self.image["review_batch"].pop("policy_reassessment_source_batch_id")
        self.assertTrue(gate.nonblocking_reassessment_errors(self.image, failed, follows))
        self.assertTrue(any("修复尚未完成" in e for e in gate.review_errors(self.image)))

    def original_pixel_batch_wave(self):
        self.existing_pixel_reassessment()
        batch_id = self.image["review_batch"]["batch_id"]
        reviews = [r for r in self.image["dot_reviews"] if r["batch_id"] == batch_id]
        for review in reviews:
            stamp = f'2026-11-30T10:0{review["round"]}:00+08:00'
            review.update(opened_at=stamp, reviewed_at=stamp,
                          batch_round_id="reassessment-wave" if review["round"] == 3 else "prior")
        for repair in self.image["dot_repairs"]:
            if repair["batch_id"] == batch_id:
                repair["completed_at"] = reviews[repair["round"] - 1]["reviewed_at"]
        self.data["stories"][0]["cycle_id"] = "ten"
        wave = {"round_id": "reassessment-wave", "opened_at": "2026-11-30T10:02:30+08:00",
                "members": {"page": {k: reviews[-1][k]
                            for k in ("round", "batch_id", "image_version", "image_sha256")}}}
        self.data.update(daily_production_policy={"active_cycle_id": "ten"}, schedule={"dot": {
            "batch_workflow": {"cycle_id": "ten", "planned_image_ids": ["page"],
                               "initial_generated_image_ids": ["page"], "rounds": [wave]}}})

    def test_batch_gate_includes_abandoned_original_pixels_after_explicit_reassessment(self):
        self.original_pixel_batch_wave()
        errors, scope = self.check_batch("submit")
        self.assertEqual(errors, [])
        self.assertEqual(scope["due_image_ids"], ["page"])
        self.assertEqual(scope["submit_image_ids"], ["page"])
        self.assertFalse(scope["recheck_image_ids"])

    def test_batch_gate_never_authorizes_repairs_during_original_pixel_reassessment(self):
        self.original_pixel_batch_wave()
        review = self.image["dot_reviews"][-1]
        review["outcome"] = "fail"
        review["challenge_checks"][0]["result"] = "fail"
        self.image["dot_repairs"].pop()
        errors, scope = self.check_batch("repair")
        self.assertTrue(any("原像素重审" in e and "禁止返修" in e for e in errors))
        self.assertFalse(scope["repair_image_ids"])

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
        self.image_repair_in_round()
        self.assertEqual(len(self.image["dot_reviews"]), 5)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_missing_repair_record_blocks_next_round(self):
        self.image["dot_repairs"].pop(0)
        self.assertTrue(gate.review_errors(self.image))

    def test_next_round_cannot_review_image_from_before_repair(self):
        old_digest = self.image_repair_in_round()
        self.image["dot_reviews"][1].update(image_version="v2", image_sha256=old_digest)
        self.assertTrue(gate.review_errors(self.image))

    def test_image_repair_requires_actual_model_receipt(self):
        self.image_repair_in_round()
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

    def append_current_pass(self):
        number = len(self.image["dot_reviews"]) + 1
        review = copy.deepcopy(self.image["dot_reviews"][-1])
        review.update(round=number, image_version=self.image["version"], image_sha256=self.image["identity"]["sha256"],
                      outcome="pass", evidence=f"fixture-read-{number}",
                      **self.fresh_context(number), **self.critical_check())
        if review.get("policy_version") == gate.READER_IMPACT_POLICY:
            review["issues"] = []
            for check in review["challenge_checks"]:
                check.update(severity="blocking", reader_impact="fixture: 本轮未发现影响身份、动作或对白理解的问题")
        review.pop("issue_ids", None)
        self.image["dot_reviews"].append(review)
        self.image["dot_repairs"].append(self.no_repair(review))

    def test_fifth_repair_needs_three_confirmation_reviews_without_more_repairs(self):
        self.image_repair_in_round(5)
        self.append_current_pass()
        self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.append_current_pass()
        self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.append_current_pass()
        self.assertEqual(len(self.image["dot_reviews"]), 8)
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_last_version_cannot_borrow_old_passes_for_its_three_passes(self):
        for repaired_in in (3, 4):
            with self.subTest(repaired_in=repaired_in):
                self.setUp()
                self.image_repair_in_round(repaired_in)
                self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_round_two_repair_then_three_full_current_passes_can_commit(self):
        self.image_repair_in_round(2)
        self.image["main_review"] = None
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_acceptance_change_also_resets_final_confirmation_streak(self):
        self.image["dot_reviews"][3].update(outcome="fail")
        self.image["dot_repairs"][3].update(action="repaired", target="acceptance",
            source_revision_before="brief-v1", source_revision_after="brief-v2",
            addressed_issue_ids=["uncertainty"], evidence="fixture-source-correction")
        self.assertTrue(any("连续三次" in e for e in gate.review_errors(self.image)))

    def test_sixth_repair_is_forbidden_even_when_followed_by_three_passes(self):
        self.append_current_pass()
        self.image_repair_in_round(6)
        for _ in range(3):
            self.append_current_pass()
        self.assertTrue(any("五轮返修上限" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_reader_impact_does_not_allow_sixth_repair_or_count_old_version_passes(self):
        self.reader_impact_batch(count=5)
        self.image_repair_in_round(3)
        self.assertTrue(any("连续三次" in e for e in gate.image_gate(self.data, self.image, self.root)))
        self.setUp()
        self.reader_impact_batch(count=5)
        self.append_current_pass()
        self.image_repair_in_round(6)
        for _ in range(3):
            self.append_current_pass()
        self.assertTrue(any("五轮返修上限" in e for e in gate.image_gate(self.data, self.image, self.root)))

    def test_problem_in_confirmation_after_five_abandons_the_approach(self):
        self.append_current_pass()
        self.image["dot_reviews"][-1]["outcome"] = "uncertain"
        self.image["dot_repairs"][-1]["action"] = "blocked"
        self.assertTrue(any("当前展示方案必须废弃" in e for e in gate.review_errors(self.image)))

    def test_partial_review_is_not_a_full_confirmation_pass(self):
        self.image["dot_reviews"][-1]["review_scope"] = "balloons_only"
        self.assertTrue(any("完整审核" in e for e in gate.review_errors(self.image)))
        self.image["dot_reviews"][-1]["review_scope"] = "full_image"
        self.image["dot_reviews"][-1]["checked_categories"] = ["balloons_reading"]
        self.assertTrue(any("五类验收项" in e for e in gate.review_errors(self.image)))

    def test_abandoned_presentation_cannot_be_published_with_old_passes(self):
        self.image["review_batch"]["presentation_status"] = "abandoned"
        self.assertTrue(any("已废弃" in e for e in gate.review_errors(self.image)))

    def next_day_iteration(self):
        iteration = {"status": "description_ready", "iterated_by": "main",
            "abandoned_at": "2026-11-25T17:00:00+08:00", "iterated_at": "2026-11-26T09:00:00+08:00",
            "abandoned_batch_id": "abandoned-batch", "source_revision_before": "description-v1",
            "source_revision_after": "description-v2", "evidence": "fixture-next-day-description"}
        self.image["presentation_iteration"] = iteration
        self.image["review_batch"].update(description_source_revision=iteration["source_revision_after"],
            description_iteration_evidence=iteration["evidence"])
        for review, repair in zip(self.image["dot_reviews"], self.image["dot_repairs"]):
            review["reviewed_at"] = "2026-11-26T10:00:00+08:00"
            repair["completed_at"] = review["reviewed_at"]
        return iteration

    def test_pending_description_iteration_cannot_be_bypassed_by_new_batch_id(self):
        self.next_day_iteration()["status"] = "pending"
        self.assertTrue(any("等待次日" in e for e in gate.review_errors(self.image)))

    def test_same_day_description_change_cannot_restart_abandoned_presentation(self):
        self.next_day_iteration()["iterated_at"] = "2026-11-25T19:00:00+08:00"
        self.assertTrue(any("不能当日换名重跑" in e for e in gate.review_errors(self.image)))

    def test_next_day_main_description_revision_allows_new_presentation(self):
        self.next_day_iteration()
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_versioned_dot_description_revision_preserves_next_day_checks(self):
        iteration = self.next_day_iteration()
        iteration["iterated_by"] = "dot"
        self.assertTrue(gate.review_errors(self.image))
        iteration["workflow_policy"] = DOT_WORKFLOW_POLICY
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        iteration["iterated_at"] = "2026-11-25T23:59:00+08:00"
        self.assertTrue(gate.review_errors(self.image))

    def test_old_reviews_cannot_be_reused_after_next_day_description_revision(self):
        self.next_day_iteration()
        self.image["dot_reviews"][0]["reviewed_at"] = "2026-11-25T18:00:00+08:00"
        self.assertTrue(any("描述实际修订后" in e for e in gate.review_errors(self.image)))

    def test_future_dated_iteration_cannot_approve_earlier_reviews(self):
        self.next_day_iteration()["iterated_at"] = "2026-11-27T09:00:00+08:00"
        self.assertTrue(any("未来修订日期" in e for e in gate.review_errors(self.image)))

    def test_iteration_requires_actual_changed_description_and_main_ownership(self):
        iteration = self.next_day_iteration()
        iteration["source_revision_after"] = iteration["source_revision_before"]
        self.assertTrue(gate.review_errors(self.image))
        iteration["source_revision_after"] = "description-v2"
        iteration["iterated_by"] = "Dot"
        self.assertTrue(gate.review_errors(self.image))

    def test_next_day_means_asia_shanghai_calendar_day(self):
        iteration = self.next_day_iteration()
        iteration.update(abandoned_at="2026-11-25T15:50:00Z", iterated_at="2026-11-25T16:10:00Z")
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])
        iteration.update(abandoned_at="2026-11-24T20:00:00Z", iterated_at="2026-11-25T01:00:00Z")
        self.assertTrue(any("不能当日换名重跑" in e for e in gate.review_errors(self.image)))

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

    def batch_pair(self, round_number=1):
        def stamp(minute):
            return f"2026-11-28T09:{minute:02}:00+08:00"

        if round_number == 1:
            self.image_repair_in_round(1)
            self.image["dot_reviews"] = self.image["dot_reviews"][:2]
            self.image["dot_repairs"] = self.image["dot_repairs"][:1]
            self.image["review_batch"]["status"] = "in_progress"
        second = copy.deepcopy(self.image)
        second.update(image_id="second", path="second.webp")
        (self.root / second["path"]).write_bytes((self.root / self.image["path"]).read_bytes())
        self.data["images"].append(second)
        self.data["stories"][0].update(cycle_id="ten", page_count=2, base_image_ids=["page", "second"])
        wave = {"round_id": "wave", "opened_at": stamp(5), "members": {}}
        for offset, image in enumerate(self.data["images"]):
            iid = image["image_id"]
            for r in image["dot_reviews"]:
                n = r["round"]
                minute = (10 if n == round_number else 25 if n > round_number else n) + offset
                r.update(evidence=f"{iid}-read-{n}", opened_at=stamp(minute), reviewed_at=stamp(minute),
                         context_mode="existing_session", context_id="actual-dot", context_evidence="task-run",
                         batch_round_id="wave" if n >= round_number else "prior")
            for fix in image["dot_repairs"]:
                r = image["dot_reviews"][fix["round"]-1]
                fix.update(review_evidence=r["evidence"], completed_at=r["reviewed_at"])
                if fix["action"] == "repaired":
                    fix.update(started_at=stamp(12+offset), completed_at=stamp(18+offset))
            current = image["dot_reviews"][round_number-1]
            wave["members"][iid] = {k: current[k] for k in ("round", "batch_id", "image_version", "image_sha256")}
        workflow = {"cycle_id": "ten", "planned_image_ids": ["page", "second"],
                    "initial_generated_image_ids": ["page", "second"], "rounds": [wave]}
        self.data.update(schedule={"dot": {"batch_workflow": workflow}}, daily_production_policy={"active_cycle_id": "ten"})
        return workflow, wave, second

    def check_batch(self, step, image=None):
        return gate.batch_gate(self.data, step, image, root=self.root)

    def published_fixture(self):
        manifest = self.root / "OC_Twilight_Observer/04_制作/漫画生产清单.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(self.data))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "--", self.image["path"], manifest.relative_to(self.root)], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "published fixture"], cwd=self.root, check=True)

    def test_sharded_staging_checks_only_indexed_new_parts_and_preserves_history(self):
        self.published_fixture()
        manifest = self.root / storage.MANIFEST
        index, parts = storage.encode(manifest.read_bytes())
        name, payload = next(iter(parts.items()))
        part = self.root / name
        part.parent.mkdir()
        part.write_bytes(payload)
        manifest.write_bytes(index)

        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True)

        git("add", "--", storage.MANIFEST)
        self.assertTrue(gate.staged_gate(self.data, self.root), "不能从工作树补齐漏暂存的块")
        part.write_bytes(b"broken")
        git("add", "--", name)
        part.write_bytes(payload)
        self.assertTrue(gate.staged_gate(self.data, self.root), "工作树修好不能替代暂存原件")
        git("add", "--", name)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "index")
        part.write_bytes(b"broken")
        self.assertEqual(gate.published_versions({"page": self.image}, self.root), ({"page"}, {"page"}))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(gate.main(["--manifest", str(manifest)]), 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])
        part.write_bytes(payload)
        _, unrelated = storage.encode(b'{"some":"other"}')
        other, raw = next(iter(unrelated.items()))
        (self.root / other).write_bytes(raw)
        git("add", "--", other)
        self.assertTrue(any("无关" in err for err in gate.staged_gate(self.data, self.root)))
        git("restore", "--staged", "--", other)
        changed = dict(self.data, extra="new")
        index, parts = storage.encode(json.dumps(changed).encode())
        manifest.write_bytes(index)
        for path, raw in parts.items():
            (self.root / path).write_bytes(raw)
        git("add", "--", storage.MANIFEST, *parts)
        self.assertEqual(gate.staged_gate(changed, self.root), [])
        self.assertTrue(gate.staged_gate(self.data, self.root))
        git("rm", "--cached", "-q", "--", name)
        self.assertTrue(any("移除旧块" in err for err in gate.staged_gate(changed, self.root)))

    def test_external_pending_candidates_do_not_break_published_lookup(self):
        self.published_fixture()
        external = copy.deepcopy(self.image)
        external.update(image_id="pending", path=str(self.root.parent / "external.webp"))
        pixels, batches = gate.published_versions({"page": self.image, "pending": external}, self.root)
        self.assertEqual(pixels, {"page"})
        self.assertEqual(batches, {"page"})
        for path in (str(self.root.parent / "external.webp"), "../external.webp"):
            with self.subTest(path=path):
                self.image["path"] = path
                self.assertEqual(gate.published_versions({"page": self.image}, self.root), (set(), set()))

    def test_absolute_path_inside_repository_keeps_committed_identity(self):
        self.published_fixture()
        self.image["path"] = str(self.root / self.image["path"])
        self.assertEqual(gate.published_versions({"page": self.image}, self.root), ({"page"}, {"page"}))
        self.image["version"] = "unpublished-new-version"
        self.assertEqual(gate.published_versions({"page": self.image}, self.root), (set(), set()))

    def test_committed_reader_impact_approval_skips_only_the_published_version(self):
        self.reader_impact_batch()
        self.batch_pair(round_number=3)
        self.image["state"] = "reader_impact_approved_committed"
        self.published_fixture()

        errors, scope = self.check_batch("plan")
        self.assertEqual(errors, [])
        self.assertEqual(scope["due_image_ids"], ["second"])

        self.image["version"] = "unpublished-new-version"
        errors, scope = self.check_batch("plan")
        self.assertEqual(errors, [])
        self.assertEqual(set(scope["due_image_ids"]), {"page", "second"})

    def test_two_failed_pages_must_be_reviewed_then_repaired_then_reread_together(self):
        _, _, second = self.batch_pair()
        r1, r2 = second["dot_reviews"]
        fix = second["dot_repairs"].pop()
        second["dot_reviews"].clear()
        self.assertTrue(self.check_batch("repair", "page")[0])
        second["dot_reviews"].append(r1)
        errors, scope = self.check_batch("repair", "second")
        self.assertEqual(errors, [])
        self.assertEqual(set(scope["repair_image_ids"]), {"page", "second"})
        self.assertTrue(self.check_batch("rereview")[0])
        second["dot_repairs"].append(fix)
        self.assertFalse(self.check_batch("rereview", "second")[0])
        self.assertTrue(self.check_batch("submit")[0])
        second["dot_reviews"].append(r2)
        self.assertEqual(self.check_batch("submit")[0], [])

    def test_late_records_do_not_hide_early_edits_or_rereads(self):
        self.batch_pair()
        fix = self.image["dot_repairs"][0]
        start = fix["started_at"]
        fix["started_at"] = self.image["dot_reviews"][0]["opened_at"]
        self.assertTrue(self.check_batch("rereview")[0])
        fix["started_at"] = start
        self.image["dot_reviews"][1]["opened_at"] = fix["completed_at"]
        self.assertTrue(self.check_batch("submit")[0])

    def test_missing_initial_and_omitted_wave_member_block_progress(self):
        workflow, wave, _ = self.batch_pair()
        del wave["members"]["second"]
        self.assertTrue(self.check_batch("repair")[0])
        workflow["initial_generated_image_ids"].remove("second")
        self.assertTrue(self.check_batch("plan")[0])
        workflow["blocked_images"] = [{"image_id": "second", "reason": "no interior", "dependency": "scene"}]
        self.assertEqual(self.check_batch("plan")[0], [])

    def test_reread_receipts_are_unique_even_when_the_reader_is_shared(self):
        _, _, second = self.batch_pair()
        second["dot_reviews"][1]["evidence"] = self.image["dot_reviews"][1]["evidence"]
        self.assertTrue(self.check_batch("submit")[0])
        self.image["dot_repairs"].append(dict(self.image["dot_repairs"][0], round=2))
        self.assertTrue(self.check_batch("repair")[0])

    def reader_impact_batch_pair(self, number=3):
        self.reader_impact_batch(count=number)
        workflow, wave, second = self.batch_pair(number)
        for image in self.data["images"]:
            for review in image["dot_reviews"]:
                review.update(self.fresh_context(f'{image["image_id"]}-{review["round"]}'))
        return workflow, wave, second

    def test_batch_gate_new_policy_can_finish_at_three_complete_current_passes(self):
        self.reader_impact_batch_pair()
        errors, scope = self.check_batch("submit")
        self.assertEqual(errors, [])
        self.assertEqual(scope["recheck_image_ids"], [])
        self.assertEqual(scope["submit_image_ids"], ["page", "second"])

    def test_batch_gate_two_new_passes_or_three_legacy_passes_still_need_rechecks(self):
        self.reader_impact_batch_pair(2)
        errors, scope = self.check_batch("rereview")
        self.assertEqual(errors, [])
        self.assertEqual(set(scope["recheck_image_ids"]), {"page", "second"})
        self.assertFalse(scope["submit_image_ids"])
        self.setUp()
        self.image["dot_reviews"] = self.image["dot_reviews"][:3]
        self.image["dot_repairs"] = self.image["dot_repairs"][:3]
        self.batch_pair(3)
        errors, scope = self.check_batch("rereview")
        self.assertEqual(errors, [])
        self.assertEqual(set(scope["recheck_image_ids"]), {"page", "second"})

    def test_batch_gate_rejects_reused_context_and_ungraded_new_record(self):
        self.reader_impact_batch_pair()
        old = self.image["dot_reviews"][1]["context_id"]
        self.image["dot_reviews"][1]["context_id"] = self.image["dot_reviews"][0]["context_id"]
        self.assertTrue(self.check_batch("submit")[0])
        self.image["dot_reviews"][1]["context_id"] = old
        self.image["dot_reviews"][-1]["challenge_checks"][0].pop("severity")
        self.assertTrue(self.check_batch("repair")[0])

    def test_staged_release_requires_all_eligible_pages_in_the_same_commit(self):
        _, wave, second = self.batch_pair(5)
        self.assertEqual(self.check_batch("submit")[1]["submit_image_ids"], ["page", "second"])
        manifest = self.root / "OC_Twilight_Observer/04_制作/漫画生产清单.json"
        manifest.parent.mkdir(parents=True)
        wave["closed_at"] = "2026-11-28T09:30:00+08:00"
        manifest.write_text(json.dumps(self.data))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "--", manifest.relative_to(self.root), self.image["path"]], cwd=self.root, check=True)
        self.assertTrue(gate.staged_gate(self.data, self.root))
        subprocess.run(["git", "add", "--", second["path"]], cwd=self.root, check=True)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])

    def test_resumes_open_wave_and_carries_only_its_actual_reread_to_next_wave(self):
        workflow, wave, _ = self.batch_pair()
        self.assertEqual(self.check_batch("plan")[1]["resume_round_id"], "wave")
        self.assertEqual(self.check_batch("submit")[0], [])
        wave["closed_at"] = "2026-11-28T09:30:00+08:00"
        old_version, old_identity = self.image["version"], self.image["identity"]
        self.image.update(version="v001", identity={**old_identity, "sha256": "old-registered-file"})
        members = self.check_batch("plan")[1]["suggested_members"]
        self.assertEqual({m["round"] for m in members.values()}, {2})
        self.assertEqual(members["page"]["image_version"], self.image["dot_repairs"][0]["output_version"])
        self.assertEqual(members["page"]["image_sha256"], self.image["dot_repairs"][0]["output_sha256"])
        self.image.update(version=old_version, identity=old_identity)
        workflow["rounds"].append({"round_id": "next", "members": members, "opened_at": wave["closed_at"]})
        self.assertEqual(self.check_batch("repair")[0], [])
        self.image["dot_reviews"][1]["batch_round_id"] = "unrelated-wave"
        self.assertTrue(self.check_batch("repair")[0])

    def test_recovery_preserves_open_round_and_carries_only_committed_full_reviews(self):
        workflow, old_wave, _ = self.batch_pair(5)
        old_wave["members"]["page"]["batch_id"] = "superseded"
        original = copy.deepcopy(old_wave)
        manifest = self.root / gate.MANIFEST.relative_to(gate.ROOT)
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(self.data))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "--", manifest.relative_to(self.root)], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "frozen"], cwd=self.root, check=True)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        proof = self.root / "recovery.json"
        proof.write_text(json.dumps({"source_revision": revision, "source_round_id": "wave",
                                     "continuation_round_id": "recovered", "frozen_input_ids": ["page", "second"]}))
        members = {}
        for image in self.data["images"]:
            review = image["dot_reviews"][-1]
            members[image["image_id"]] = {k: review[k]
                                         for k in ("round", "batch_id", "image_version", "image_sha256")}
            members[image["image_id"]]["carry_review_evidence"] = review["evidence"]
        successor = {"round_id": "recovered", "opened_at": "2026-11-28T09:20:00+08:00", "members": members,
                     "recovery": {"source_revision": revision, "source_round_id": "wave", "evidence": proof.name}}
        workflow["rounds"].append(successor)
        self.assertEqual(workflow["rounds"][0], original)
        self.assertEqual(self.check_batch("review")[0], [])
        self.assertEqual(self.check_batch("repair")[0], [])
        self.assertEqual(self.check_batch("submit")[1]["submit_image_ids"], ["page", "second"])
        manifest.write_text(json.dumps(self.data))
        subprocess.run(["git", "add", "--", manifest.relative_to(self.root), proof.name], cwd=self.root, check=True)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        self.image["dot_reviews"][-1]["evidence"] = "uncommitted-read"
        members["page"]["carry_review_evidence"] = "uncommitted-read"
        self.assertTrue(self.check_batch("review")[0])
        self.assertFalse(self.check_batch("submit")[1]["submit_image_ids"])
        old_wave["members"]["page"]["round"] = 1
        self.assertTrue(self.check_batch("plan")[0])

    def test_existing_session_does_not_replace_main_review_fresh_context(self):
        self.batch_pair(5)
        self.assertFalse(gate.image_gate(self.data, self.image, self.root))
        self.image["main_review"].update(context_mode="existing_session", batch_round_id="wave")
        self.assertTrue(gate.main_review_errors(self.image))

    def test_release_keeps_reviewed_bytes_already_in_git_and_includes_every_new_file(self):
        _, wave, second = self.batch_pair(5)
        manifest = self.root / "OC_Twilight_Observer/04_制作/漫画生产清单.json"
        manifest.parent.mkdir(parents=True)
        old = copy.deepcopy(self.data)
        old["schedule"]["dot"]["batch_workflow"]["rounds"] = []
        old["images"][0]["review_batch"]["batch_id"] = "previous-release"
        manifest.write_text(json.dumps(old))
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "--", self.image["path"], manifest.relative_to(self.root)], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "fixture"], cwd=self.root, check=True)
        second["state"] = "dot_review_passed_main_review_pending"
        self.assertIn("second", self.check_batch("plan")[1]["due_image_ids"])
        self.assertEqual(self.check_batch("submit")[1]["already_tracked_image_ids"], ["page"])
        wave["closed_at"] = "2026-11-28T09:30:00+08:00"
        manifest.write_text(json.dumps(self.data))
        subprocess.run(["git", "add", "--", second["path"], manifest.relative_to(self.root)], cwd=self.root, check=True)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])

    def incremental_pair(self):
        workflow, _, _ = self.reader_impact_batch_pair()
        order = {"work_order_id": "reader", "cycle_id": "ten", "parent_round_id": "old-wave",
                 "source_record": "order.json", "image_ids": ["page", "second"], "rounds": []}
        parent = {"round_id": "old-wave", "opened_at": "2026-11-27T09:00:00+08:00", "members": {}}
        workflow.update(incremental_work_orders=[order], rounds=[parent])
        (self.root / "order.json").write_text(json.dumps({"work_order_id": "reader",
            "jobs": [{"image_id": i} for i in order["image_ids"]]}))
        records = {}
        for image in self.data["images"]:
            iid = image["image_id"]
            image["review_batch"].update(work_order_id="reader", budget_id=iid, presentation_id=iid,
                status="in_progress", prior_actual_generation_rounds_in_same_presentation=0,
                maximum_total_actual_generation_rounds=5)
            reviews, repairs = image["dot_reviews"], image["dot_repairs"]
            for n, (read, fix) in enumerate(zip(reviews, repairs), 1):
                stamp = f"2026-11-28T09:{10 * n:02}:00+08:00"
                read.update(batch_round_id=f"reader-{max(n - 1, 1)}", opened_at=stamp, reviewed_at=stamp)
                fix["completed_at"] = stamp
            records[iid] = reviews, repairs
            image.update(dot_reviews=[], dot_repairs=[])
        return workflow, order, records

    def order_gate(self, step, image=None):
        return gate.batch_gate(self.data, step, image, root=self.root, work_order="reader")

    def test_last_confirmation_may_have_an_exact_committed_post_close_disposition(self):
        stamp = lambda m: f"2026-11-25T08:{m:02}:00+08:00"
        source = {"round_id": "R3", "opened_at": stamp(1), "closed_at": stamp(3)}
        last = {"batch_round_id": "R3", "round": 4, "review_phase": "batch_rereview",
                "reviewed_at": stamp(2), "image_version": "v2", "image_sha256": self.image["identity"]["sha256"],
                "evidence": "real-read.json"}
        fix = {"round": 4, "image_id": "page", "batch_id": "batch-v2", "batch_round_id": "R3",
               "model_call_count": 0, "action": "no_repair_needed", "completed_at": stamp(4),
               "input_version": "v2", "output_version": "v2", "review_evidence": last["evidence"],
               "input_sha256": last["image_sha256"], "output_sha256": last["image_sha256"],
               "evidence": "OC_Twilight_Observer/04_制作/日志/receipt.json#/rows/page"}
        self.image["dot_repairs"] = [fix]
        raw = json.dumps({"work_order_id": "w", "rows": {"page": fix}}).encode()
        def ok():
            return gate.sealed_confirmation_disposition(self.root, "a" * 40, "w", source,
                {"batch_id": "batch-v2"}, last, self.image, gate.review_time("2026-11-25T10:00:00+08:00"))
        with patch("subprocess.check_output", return_value=raw):
            self.assertTrue(ok())
            with patch.dict(fix, reason="changed"):
                self.assertFalse(ok())
            with patch.dict(last, reviewed_at=stamp(5)):
                self.assertFalse(ok())
            with patch.dict(last, image_version="v3"):
                self.assertFalse(ok())

    def test_qualification_follows_committed_disposition_without_republishing(self):
        _, order, records = self.incremental_pair()
        order["rounds"].extend([{"round_id": "reader-3"}, {"round_id": "published",
                                 "deferred_publication": {"sources": {"second": "reader-1"}}}])
        image = self.image
        image["kind"] = "comic"
        iid, version = image["image_id"], image["version"]
        identity = {"sha256": "a"*64, "git_blob": "b"*40, "bytes": 5}
        image["work_order_candidate"] = dict(identity, version=version)
        image["dot_repairs"] = [dict(records[iid][1][-1], batch_round_id="reader-3")]
        base = copy.deepcopy(self.data)
        images = {i["image_id"]: i for i in self.data["images"]}
        self.assertEqual(gate.qualification_sources(base, order, images), {})
        image.update(state="dot_review_passed_working_candidate", release_eligible=False,
                     path=f".cache/dot-private/{iid}_{version}.png", identity=identity)
        image["review_batch"]["status"] = "completed"
        self.assertEqual(gate.qualification_sources(base, order, images), {iid: "reader-3"})
        for obj, changes in [(identity, {"git_blob": "c"*40}), (image, {"dot_repairs": []}),
                             (order, {"rounds": order["rounds"][:-1]}), (image, {"release_eligible": True}),
                             (image, {"path": "AI同意/anything.png"}), (images["second"], {"state": "changed"})]:
            with patch.dict(obj, changes):
                self.assertEqual(gate.qualification_sources(base, order, images), {})

    def test_deferred_publication_stages_only_unchanged_approved_pages(self):
        _, order, records = self.incremental_pair()
        manifest = self.root / gate.MANIFEST.relative_to(gate.ROOT)
        manifest.parent.mkdir(parents=True)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

        git("init", "-q")
        for n in range(1, 4):
            members = {}
            order["rounds"].append({"round_id": f"reader-{n}", "members": members,
                "opened_at": f"2026-11-28T09:{10*n-5:02}:00+08:00",
                "closed_at": f"2026-11-28T09:{10*n+4:02}:00+08:00"})
            for image in self.data["images"]:
                iid = image["image_id"]
                reads, fixes = records[iid]
                read, fix = reads[n-1], fixes[n-1]
                members[iid] = {k: read[k] for k in ("batch_id", "round", "image_version", "image_sha256")}
                fix["batch_round_id"] = f"reader-{n}"
                image["dot_reviews"].append(read)
                image["dot_repairs"].append(fix)
        self.image.update(page=1, layout_source="layout.json", state="dot_review_passed_working_candidate",
                          release_eligible=False)
        self.image["review_batch"]["status"] = "completed"
        path = self.image["path"]
        self.image["work_order_candidate"] = {"path": path, "git_blob": git("hash-object", path),
            "version": self.image["version"], "sha256": self.image["identity"]["sha256"]}
        manifest.write_text(json.dumps(self.data))
        git("add", "--", manifest.relative_to(self.root), order["source_record"], path)
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
        selection = {"page": "reader-3"}
        publication = {"round_id": "delayed", "members": {}, "opened_at": "2026-11-28T09:40:00+08:00",
            "closed_at": "2026-11-28T09:41:00+08:00",
            "deferred_publication": {"source_revision": git("rev-parse", "HEAD"), "sources": selection}}
        order["rounds"].append(publication)
        target = self.root / "AI同意/P01_v2_阅读审核.png"
        target.parent.mkdir()
        target.write_bytes((self.root / path).read_bytes())
        self.image.update(path=target.relative_to(self.root).as_posix(), state="dot_review_passed_committed",
                          release_eligible=True)
        manifest.write_text(json.dumps(self.data))
        git("add", "--", manifest.relative_to(self.root))
        self.assertEqual(self.order_gate("review")[0], [])
        self.assertTrue(self.order_gate("review", "page")[0])
        self.assertEqual(self.order_gate("submit")[1]["submit_image_ids"], ["page"])
        self.assertTrue(gate.staged_gate(self.data, self.root, work_order="reader"))
        git("add", "--", target.relative_to(self.root))
        self.assertEqual(gate.staged_gate(self.data, self.root, work_order="reader"), [])
        self.assertEqual(self.order_gate("plan")[1]["suggested_members"]["second"]["round"], 4)
        with patch.dict(selection, {"page": "reader-2"}):
            self.assertTrue(self.order_gate("submit")[0])
        with patch.dict(self.image["dot_reviews"][-1], {"observations": "rewritten"}):
            self.assertTrue(self.order_gate("submit")[0])

    def test_immediate_history_and_formal_reread_share_a_slot_without_reusing_or_double_counting(self):
        self.image_repair_in_round()
        _, order, records = self.incremental_pair()
        members = {}
        wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00", "members": members}
        order["rounds"].append(wave)
        for image in self.data["images"]:
            iid = image["image_id"]
            reads, fixes = records[iid]
            first = reads[0]
            members[iid] = {k: first[k] for k in ("batch_id", "round", "image_version", "image_sha256")}
            fixes[0].update(budget_id=iid, started_at="2026-11-28T09:11:00+08:00",
                            completed_at=f"2026-11-28T09:{12 if iid == 'page' else 18}:00+08:00")
            when = f"2026-11-28T09:{13 if iid == 'page' else 19}:00+08:00"
            immediate = dict(reads[1], release_eligible=False, outcome="fail", evidence=iid + "-immediate",
                             opened_at=when, reviewed_at=when, **self.fresh_context(iid + "-immediate"))
            image.update(dot_reviews=[first, immediate], dot_repairs=[fixes[0]])

        errors, scope = self.order_gate("rereview", "page")
        self.assertEqual(errors, [])
        self.assertEqual(scope["pending_rereview_image_ids"], ["page"])
        self.assertEqual(scope["recorded_rereviews"]["second"]["outcome"], "fail")
        self.assertTrue(self.order_gate("submit")[0])
        second = self.data["images"][1]
        second["dot_reviews"][-1]["review_phase"] = "immediate"
        self.assertEqual(self.order_gate("rereview")[1]["pending_rereview_image_ids"], ["page", "second"])
        del second["dot_reviews"][-1]["review_phase"]
        second["dot_reviews"][-1]["outcome"] = "pass"
        self.assertEqual(self.order_gate("rereview")[1]["pending_rereview_image_ids"], ["page", "second"])
        original = copy.deepcopy(self.image["dot_reviews"])
        for image in self.data["images"]:
            read = records[image["image_id"]][0][1]
            read["review_phase"] = "batch_rereview"
            image["dot_reviews"].append(read)
        self.assertEqual(self.order_gate("submit")[0], [])
        self.assertEqual(self.image["dot_reviews"][:2], original)
        self.assertTrue(self.order_gate("rereview", "page")[0])
        formal = self.image["dot_reviews"][-1]
        for key in ("evidence", "context_id", "context_evidence"):
            with self.subTest(key=key):
                original_value = formal[key]
                formal[key] = self.image["dot_reviews"][1][key]
                self.assertTrue(self.order_gate("submit")[0])
                formal[key] = original_value
        formal["opened_at"] = "2026-11-28T09:17:00+08:00"
        self.assertTrue(self.order_gate("submit")[0])
        formal["opened_at"] = formal["reviewed_at"]
        second["dot_reviews"][1]["outcome"] = "fail"
        self.assertTrue(self.order_gate("submit")[0])  # 合规旧失败不得被同轮新通过盖掉。
        second["dot_reviews"][1]["outcome"] = "pass"
        wave["closed_at"] = "2026-11-28T09:21:00+08:00"
        members = self.order_gate("plan")[1]["suggested_members"]
        self.assertEqual({(m["round"], m["image_version"]) for m in members.values()}, {(2, "v3")})
        order["rounds"].append({"round_id": "reader-2", "opened_at": wave["closed_at"], "members": members})
        for image in self.data["images"]:
            reads, fixes = records[image["image_id"]]
            image["dot_reviews"].append(reads[2])
            image["dot_repairs"].extend(fixes[1:])
            image["review_batch"]["status"] = "completed"
        errors, scope = self.order_gate("submit")
        self.assertEqual(errors, [])
        self.assertEqual(scope["submit_image_ids"], [])  # 返修后的正式通过只有第2、3次，另有即时通过也不放行。

        second_wave = order["rounds"][-1]
        second_wave["closed_at"] = "2026-11-28T09:31:00+08:00"
        members = self.order_gate("plan")[1]["suggested_members"]
        order["rounds"].append({"round_id": "reader-3", "opened_at": second_wave["closed_at"], "members": members})
        for image in self.data["images"]:
            iid = image["image_id"]
            fourth = dict(records[iid][0][2], round=4, batch_round_id="reader-3", review_phase="batch_rereview",
                          evidence=iid + "-four", opened_at="2026-11-28T09:40:00+08:00",
                          reviewed_at="2026-11-28T09:40:00+08:00", **self.fresh_context(iid + "-four"))
            image["dot_reviews"].append(fourth)
            image["dot_repairs"].append(self.no_repair(fourth))
        errors, scope = self.order_gate("submit")
        self.assertEqual(errors, [])
        self.assertEqual(scope["submit_image_ids"], ["page", "second"])

    def test_blocked_old_reread_leaves_its_number_open_in_the_next_work_order_wave(self):
        _, order, records = self.incremental_pair()
        members = self.order_gate("plan")[1]["suggested_members"]
        wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00", "members": members,
                "blocked": {"page": {"blocked_at": "2026-11-28T09:19:00+08:00", "evidence": "old-read",
                    "reason": "当轮抢跑", "resume_when": "后继合法实读"}}}
        order["rounds"].append(wave)
        for image in self.data["images"]:
            reads, fixes = records[image["image_id"]]
            image.update(dot_reviews=reads[:2], dot_repairs=fixes[:1])
        wave["closed_at"] = "2026-11-28T09:21:00+08:00"
        self.assertEqual(self.order_gate("submit")[0], [])
        members = self.order_gate("plan")[1]["suggested_members"]
        order["rounds"].append({"round_id": "reader-2", "opened_at": wave["closed_at"], "members": members})
        self.assertEqual(self.order_gate("review", "page")[0], [])
        fresh = dict(records["page"][0][1], batch_round_id="reader-2", evidence="legal-reopen",
                     opened_at=wave["closed_at"], reviewed_at=wave["closed_at"], **self.fresh_context("new-context"))
        self.image["dot_reviews"].append(fresh)
        self.assertTrue(self.order_gate("review", "page")[0])
        self.assertEqual(self.order_gate("repair")[0], [])

    def test_held_work_order_member_resumes_same_slot_with_original_input_and_read(self):
        _, order, records = self.incremental_pair()
        _, plan = self.order_gate("plan")
        first_wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00",
                      "members": plan["suggested_members"], "closed_at": "2026-11-28T09:21:00+08:00"}
        order["rounds"].append(first_wave)
        for image in self.data["images"]:
            reads, fixes = records[image["image_id"]]
            image.update(dot_reviews=reads[:2], dot_repairs=fixes[:1])
        errors, plan = self.order_gate("plan")
        self.assertEqual(errors, [])
        held = {"reason": "等待核对候选和既有实读", "evidence": "deferred.json",
                "resume_when": "原版和前序实读均已确认", "blocked_at": "2026-11-28T09:23:00+08:00"}
        (self.root / held["evidence"]).write_text(json.dumps(held))
        second_wave = {"round_id": "reader-2", "opened_at": first_wave["closed_at"],
                       "members": plan["suggested_members"], "blocked": {"page": held},
                       "closed_at": "2026-11-28T09:30:00+08:00"}
        order["rounds"].append(second_wave)
        self.data["images"][1]["dot_repairs"].append(records["second"][1][1])
        original = second_wave["members"]["page"]
        self.assertEqual(original["round"], 2)
        path = self.root / "group.json"
        with patch.dict(held, evidence="group.json#/page"):
            report = {"round_id": "reader-2", "blocked": {"page": held}}
            path.write_text(json.dumps(report))
            self.assertEqual(self.order_gate("plan")[1]["suggested_members"]["page"], original)
            for invalid in ({"round_id": "wrong"}, {"blocked": {"other": held}},
                            {"blocked": {"page": {**held, "reason": "different"}}}):
                path.write_text(json.dumps({**report, **invalid}))
                scope = self.order_gate("plan")[1]
                self.assertNotIn("page", scope["suggested_members"])
                self.assertEqual(scope["suggested_blocked"]["page"], held)
            for anchor in ("#/second", "#", "#/blocked/other", "#/../page"):
                held["evidence"] = "group.json" + anchor
                path.write_text(json.dumps(report))
                self.assertIsNone(gate.deferred_work_order_member(self.image, second_wave, self.root))
        candidate = {"version": original["image_version"], "sha256": original["image_sha256"]}
        self.image["work_order_candidate"] = candidate
        with patch.dict(candidate, {"version": "different-candidate"}):
            errors, conflict = self.order_gate("plan")
            self.assertEqual(errors, [])
            self.assertNotIn("page", conflict["suggested_members"])
            self.assertEqual(conflict["suggested_blocked"]["page"], held)

        errors, plan = self.order_gate("plan")
        self.assertEqual(errors, [])
        self.assertEqual(plan["suggested_members"]["page"], original)
        successor = {"round_id": "reader-3", "opened_at": second_wave["closed_at"],
                     "members": copy.deepcopy(plan["suggested_members"])}
        order["rounds"].append(successor)
        self.assertEqual(self.order_gate("review")[0], [])
        self.assertTrue(self.order_gate("review", "page")[0])  # 上一轮已有正式实读，不能重复派审。
        # 单独验证原实读仍按其所属轮的时间与上下文接续，其他图保留真实待办。
        successor["blocked"] = {"second": dict(held, blocked_at=successor["opened_at"])}
        self.assertEqual(self.order_gate("repair")[0], [])
        read = self.image["dot_reviews"][1]
        for label, target, changes in (
            ("different frozen input", successor["members"]["page"], {"image_sha256": "9" * 64}),
            ("candidate no longer matches", candidate, {"sha256": "9" * 64}),
            ("missing prior block evidence", held, {"evidence": "missing.json"}),
            ("missing predecessor output", self.image["dot_repairs"][0], {"output_version": "other"}),
            ("wrong review wave", read, {"batch_round_id": "unknown-wave"}),
            ("late prior read", read, {"reviewed_at": "2026-11-28T10:00:00+08:00"}),
        ):
            with self.subTest(label=label), patch.dict(target, changes):
                self.assertTrue(self.order_gate("repair")[0])

    def reopened_work_order_slot(self, *, old_pass=True):
        workflow, order, records = self.incremental_pair()
        self.data["images"].pop()
        self.data["stories"][0]["base_image_ids"] = ["page"]
        workflow.update(planned_image_ids=["page"], initial_generated_image_ids=["page"])
        order["image_ids"] = ["page"]
        (self.root / "order.json").write_text(json.dumps({"work_order_id": "reader", "jobs": [{"image_id": "page"}]}))
        batch = self.image["review_batch"]
        original = ("v0", "0" * 64)
        batch.update(start_image_version=original[0], start_image_sha256=original[1], presentation_status="active")

        def timestamp(hour, minute):
            return f"2026-11-28T{hour:02}:{minute:02}:00+08:00"

        identity = original
        for n in range(1, 7):
            rid = f"reader-{n}"
            opened = timestamp(8 + n, 0)
            read_at = timestamp(8 + n, 10) if n == 1 else timestamp(7 + n, 45)
            member = {"batch_id": batch["batch_id"], "round": n,
                      "image_version": identity[0], "image_sha256": identity[1]}
            wave = {"round_id": rid, "opened_at": opened, "closed_at": timestamp(8 + n, 55), "members": {"page": member}}
            order["rounds"].append(wave)
            review = copy.deepcopy(records["page"][0][0])
            review.update(member, image_id="page", batch_round_id=f"reader-{max(1, n - 1)}", opened_at=read_at,
                          reviewed_at=read_at, evidence=f"read-{n}.json", **self.fresh_context(f"old-{n}"))
            if n > 1:
                review["review_phase"] = "batch_rereview"
            if n < 6 or old_pass:
                self.image["dot_reviews"].append(review)
            if n == 6:
                wave["blocked"] = {"page": {"reason": "prior pass awaiting disposition", "resume_when": "review evidence checked",
                                            "blocked_at": opened, "evidence": "held.json"}}
                (self.root / "held.json").write_text("{}")
                break
            fix = self.no_repair(review)
            fix["completed_at"] = timestamp(8 + n, 30)
            if n in (1, 3):
                review["outcome"] = "fail"
                identity = ("v1", "1" * 64) if n == 1 else (self.image["version"], self.image["identity"]["sha256"])
                fix.update(action="repaired", target="image", output_version=identity[0], output_sha256=identity[1],
                           started_at=timestamp(8 + n, 20), tool="imagegen", tool_receipt=f"attempt-{n}",
                           prompt_path=f"prompt-{n}.txt", budget_id="page", addressed_issue_ids=[f"issue-{n}"])
            self.image["dot_repairs"].append(fix)
        member = dict(member, fresh_review_required=True)
        if old_pass:
            member["supersedes_review_evidence"] = review["evidence"]
        order["rounds"].append({"round_id": "reader-7", "opened_at": timestamp(15, 0), "members": {"page": member}})
        fresh = copy.deepcopy(review)
        fresh.update(batch_round_id="reader-7", review_phase="deferred_replacement", outcome="fail",
                     evidence="new-full-read.json", opened_at=timestamp(15, 1), reviewed_at=timestamp(15, 2),
                     issues=[{"severity": "blocking", "reader_impact": "关键错字改变最后一页笑点"}],
                     **self.fresh_context("new"))
        return member, review, fresh

    def record_reopened_work_order_read(self, read):
        (self.root / read["evidence"]).write_text(json.dumps(read))
        self.image["dot_reviews"].append(read)

    def test_slot_six_with_two_or_three_actual_repairs_can_use_real_new_blocking_review(self):
        member, old, fresh = self.reopened_work_order_slot()
        snapshot = copy.deepcopy(old)
        self.assertEqual(self.order_gate("review", "page")[0], [])
        self.assertTrue(self.order_gate("repair", "page")[0])
        self.record_reopened_work_order_read(fresh)
        for prior in (0, 1):
            with self.subTest(prior=prior), patch.dict(self.image["review_batch"],
                                                      prior_actual_generation_rounds_in_same_presentation=prior):
                self.assertEqual(gate.actual_generation_rounds_before(self.image, 6), prior + 2)
                errors, result = self.order_gate("repair", "page")
                self.assertEqual(errors, [])
                self.assertEqual(result["repair_image_ids"], ["page"])
        self.assertEqual(old, snapshot)
        self.assertEqual(member["supersedes_review_evidence"], old["evidence"])
        self.assertTrue(self.order_gate("repair", "second")[0])
        with patch.dict(self.image["review_batch"], prior_actual_generation_rounds_in_same_presentation=3):
            self.assertTrue(self.order_gate("repair", "page")[0])
        with patch.dict(self.image["review_batch"], presentation_status="abandoned"):
            self.assertTrue(self.order_gate("repair", "page")[0])
        with patch.dict(self.image, policy_reassessment={}), patch.object(gate, "pixel_reassessment_errors", return_value=[]):
            self.assertTrue(any("原像素重审" in e for e in self.order_gate("repair", "page")[0]))
        fix = self.no_repair(fresh)
        fix.update(action="repaired", target="image", output_version="v3", output_sha256="3" * 64,
                   started_at="2026-11-28T15:03:00+08:00", completed_at="2026-11-28T15:04:00+08:00",
                   tool="imagegen", tool_receipt="slot-six-model-receipt", prompt_path="prompt-six.txt",
                   budget_id="page", addressed_issue_ids=["late-hard-error"])
        self.image["dot_repairs"].append(fix)
        errors, result = self.order_gate("rereview", "page")
        self.assertEqual(errors, [])
        self.assertEqual(result["pending_rereview_image_ids"], ["page"])
        self.assertTrue(self.order_gate("submit")[0])

    def test_historical_reopened_pass_uses_frozen_batch_after_next_day_transition(self):
        member, old, fresh = self.reopened_work_order_slot()
        order = self.data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"][0]
        old_waves = order["rounds"]
        stages = gate.work_order_read_stages({"rounds": old_waves[:-1]}, {"page": self.image})
        self.assertTrue(gate.valid_work_order_reopening(self.image, member, old_waves[-1], old_waves[-2], stages))
        self.image["review_batch_history"] = [copy.deepcopy(self.image["review_batch"])]
        self.image["review_batch"]["batch_id"] = "next-day-presentation"
        self.image["dot_reviews"].append(dict(old, batch_id="next-day-presentation", evidence="unrelated-pass.json"))
        self.assertTrue(gate.valid_work_order_reopening(self.image, member, old_waves[-1], old_waves[-2], stages))
        self.assertFalse(gate.valid_work_order_reopening(
            self.image, dict(member, supersedes_review_evidence="unrelated-pass.json"), old_waves[-1], old_waves[-2], stages))
        self.assertFalse(gate.valid_work_order_reopening(
            self.image, dict(member, supersedes_review_evidence="wrong.json"), old_waves[-1], old_waves[-2], stages))

    def test_reopened_slot_rejects_old_wrong_or_narrow_read_and_an_unbound_request(self):
        member, _, fresh = self.reopened_work_order_slot(old_pass=False)
        self.assertEqual(self.order_gate("review", "page")[0], [])
        self.record_reopened_work_order_read(fresh)
        receipt = self.root / fresh["evidence"]
        for changes in ({"image_id": "second"}, {"review_scope": "exact_text_only"}, {"outcome": "pass"},
                        {"context_id": "prior-later-audit"}, {"reviewed_at": "2026-11-28T14:01:00+08:00"}):
            with self.subTest(receipt_changes=changes):
                receipt.write_text(json.dumps({**fresh, **changes}))
                self.assertTrue(self.order_gate("repair", "page")[0])
        receipt.unlink()
        self.assertTrue(self.order_gate("repair", "page")[0])
        receipt.write_text(json.dumps(fresh))
        with patch.dict(fresh, issues=[{"severity": "advisory", "reader_impact": "minor"}]):
            receipt.write_text(json.dumps(fresh))
            self.assertTrue(any("阻断问题" in e for e in self.order_gate("repair", "page")[0]))
        receipt.write_text(json.dumps(fresh))
        with patch.dict(member, image_sha256="9" * 64):
            self.assertTrue(self.order_gate("repair", "page")[0])
        request = {"target_id": "page", "budget_id": "page", "work_order_id": "reader", "batch_round_id": "reader-7",
                   "review_batch_id": member["batch_id"], "review_round": 6, "review_evidence": fresh["evidence"],
                   "prompt_change": {"input_version": member["image_version"], "input_sha256": member["image_sha256"]}}
        self.assertEqual(self.prompt_cli(request)[0], 0)
        status, _, archive = self.prompt_cli({**request, "review_evidence": "prior-later-audit.json"})
        self.assertEqual(status, 1)
        archive.assert_not_called()

    def test_next_day_work_order_batch_restarts_from_last_actual_repair(self):
        self.image_repair_in_round()
        _, order, records = self.incremental_pair()
        members = {}
        for image in self.data["images"]:
            iid = image["image_id"]
            reads, repairs = records[iid]
            members[iid] = {key: reads[0][key] for key in ("batch_id", "round", "image_version", "image_sha256")}
            repairs[0].update(budget_id=iid, started_at="2026-11-28T09:11:00+08:00",
                              completed_at="2026-11-28T09:12:00+08:00")
            image.update(dot_reviews=reads[:2], dot_repairs=repairs[:1])
        old_wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00",
                    "closed_at": "2026-11-28T09:30:00+08:00", "members": members}
        order["rounds"].append(old_wave)
        old = self.image["review_batch"]
        old.update(image_id="page", status="abandoned", presentation_status="abandoned",
                   abandoned_at=old_wave["closed_at"], description_source_revision="description-v1")
        self.image["review_batch_history"] = [old]
        iteration = {"status": "description_ready", "abandoned_batch_id": old["batch_id"],
                     "abandoned_at": old["abandoned_at"], "iterated_at": "2026-11-29T08:00:00+08:00",
                     "iterated_by": "dot", "workflow_policy": DOT_WORKFLOW_POLICY,
                     "source_revision_before": "description-v1", "source_revision_after": "description-v2",
                     "evidence": "revised-description.json"}
        self.image["presentation_iteration"] = iteration
        (self.root / iteration["evidence"]).write_text(json.dumps(iteration))
        repair = self.image["dot_repairs"][0]
        new = dict(old, batch_id="new-page-batch", presentation_id="new-page-presentation",
                   status="in_progress", presentation_status="active", opened_at=iteration["iterated_at"],
                   start_image_version=repair["output_version"], start_image_sha256=repair["output_sha256"],
                   description_source_revision=iteration["source_revision_after"],
                   description_iteration_evidence=iteration["evidence"])
        del new["abandoned_at"]
        self.image["review_batch"] = new

        errors, plan = self.order_gate("plan")
        self.assertEqual(errors, [])
        member = plan["suggested_members"]["page"]
        self.assertEqual(member, {"batch_id": new["batch_id"], "round": 1, "image_version": "v3",
                                  "image_sha256": repair["output_sha256"]})
        for label, target, changes in (
            ("same-day", iteration, {"iterated_at": "2026-11-28T23:59:00+08:00"}),
            ("changed historical start", old, {"start_image_sha256": "9" * 64}),
            ("stale new start", new, {"start_image_sha256": old["start_image_sha256"]}),
            ("cross-budget", new, {"budget_id": "second"}),
            ("opened before revision", new, {"opened_at": "2026-11-29T07:59:59+08:00"}),
            ("unclosed history", old_wave, {"closed_at": None}),
        ):
            with self.subTest(label=label), patch.dict(target, changes):
                self.assertTrue(self.order_gate("plan")[0])

        order["rounds"].append({"round_id": "reader-2", "opened_at": new["opened_at"],
                                "members": plan["suggested_members"]})
        self.assertEqual(self.order_gate("review", "page")[0], [])
        self.assertTrue(self.order_gate("repair", "page")[0])
        with patch.dict(member, {"carry_review_evidence": self.image["dot_reviews"][0]["evidence"]}):
            self.assertTrue(self.order_gate("review", "page")[0])

    def test_candidate_sidecar_cannot_be_recounted_as_an_independent_formal_read(self):
        self.image["work_order_candidate"] = {"version": "v2", "sha256": self.image["identity"]["sha256"],
            "independent_first_rereview": {"path": "immediate.json", "formal_count_applied": False}}
        (self.root / "immediate.json").write_text(json.dumps({"reviewer": "first-reader"}))
        formal = dict(self.image["dot_reviews"][0], reviewer="other")
        self.assertFalse(gate.candidate_read_reuse(self.image, formal, self.root))
        self.assertTrue(gate.candidate_read_reuse(self.image, dict(formal, reviewer="first-reader"), self.root))
        self.assertTrue(gate.candidate_read_reuse(self.image, dict(formal, evidence="immediate.json"), self.root))

    def test_incremental_plan_keeps_frozen_main_round_and_rejects_scope_collision(self):
        wf, order, _ = self.incremental_pair()
        self.assertEqual(self.check_batch("plan")[1]["resume_round_id"], "old-wave")
        self.assertEqual(self.check_batch("plan")[1]["due_image_ids"], [])
        errors, plan = self.order_gate("plan")
        self.assertFalse(errors)
        self.assertEqual(set(plan["suggested_members"]), {"page", "second"})
        self.assertEqual({m["round"] for m in plan["suggested_members"].values()}, {1})
        self.assertTrue(self.order_gate("review")[0])
        self.assertTrue(gate.batch_gate(self.data, "plan", root=self.root, work_order="unknown")[0])
        for field in ("members", "blocked"):
            with self.subTest(field=field):
                wf["rounds"][0][field] = {"page": {}}
                self.assertTrue(self.order_gate("plan")[0])
                wf["rounds"][0][field] = {}
        wf["rounds"].insert(0, {"round_id": "superseded", "members": {"page": {}}})
        self.assertFalse(self.order_gate("plan")[0])
        wf["incremental_work_orders"].append(dict(order, work_order_id="duplicate"))
        self.assertTrue(self.order_gate("plan")[0])
        wf["incremental_work_orders"].pop()
        order["image_ids"].pop()
        self.assertTrue(self.order_gate("plan")[0])

    def test_incremental_review_and_prompt_require_all_pages_and_remaining_repair_allowance(self):
        _, order, records = self.incremental_pair()
        members = self.order_gate("plan")[1]["suggested_members"]
        stamp = "2026-11-28T09:05:00+08:00"
        order["rounds"].append({"round_id": "reader-1", "opened_at": stamp, "members": members})
        self.assertFalse(self.order_gate("review", "page")[0])
        self.assertTrue(self.order_gate("repair", "page")[0])
        for image in self.data["images"]:
            read = records[image["image_id"]][0][0]
            read["outcome"] = "fail"
            read["challenge_checks"][0].update(result="fail", reader_impact="画面说话人不明确")
            read["issues"] = [{"location": "panel 1", "observation": "发言对象会被误认", "severity": "blocking",
                               "reader_impact": "读者会误认说话人"}]
            image["dot_reviews"].append(read)
        self.assertFalse(self.order_gate("repair", "page")[0])
        self.image["review_batch"]["prior_actual_generation_rounds_in_same_presentation"] = 5
        self.assertTrue(self.order_gate("repair", "page")[0])
        self.assertEqual(self.order_gate("repair")[1]["repair_image_ids"], ["second"])
        request = {"target_id": "page", "prompt_use": "repair", "prompt_change": {
            "input_version": self.image["version"], "input_sha256": self.image["identity"]["sha256"]}}
        self.assertTrue(self.prompt_cli(request)[0])
        self.image["review_batch"]["prior_actual_generation_rounds_in_same_presentation"] = 4
        self.assertEqual(self.prompt_cli(request)[0], 0)
        self.assertTrue(self.prompt_cli({**request, "prompt_change": {"input_version": "old"}})[0])
        self.image["dot_reviews"][0]["issues"] = []
        self.image["dot_reviews"][0]["challenge_checks"][0]["severity"] = "advisory"
        self.assertTrue(self.order_gate("repair", "page")[0])
        self.image["dot_reviews"][0]["challenge_checks"][0]["severity"] = "blocking"
        self.image["dot_reviews"][0]["batch_round_id"] = "old-wave"
        self.assertTrue(self.order_gate("repair", "page")[0])

    def test_staged_working_original_requires_owned_path_index_and_completed_call(self):
        self.incremental_pair()
        story = self.data["stories"][0]
        materials = Path("OC_Twilight_Observer/02_故事/fixture/制作素材")
        story.update(source_story=str(materials.parent / "故事正文.md"), native_request_fact_source="ledger.jsonl")
        target = materials / "本轮/工作原图_待续审/page_v003_模型原图.png"
        manifest = gate.MANIFEST.relative_to(gate.ROOT)

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.root, stderr=subprocess.DEVNULL)

        def stage_json(path, record):
            path = Path(path)
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(json.dumps(record))
            git("add", "--", path)

        git("init", "-q")
        stage_json(manifest, self.data)
        git("add", "--", "order.json")
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline")
        raw = b"\x89PNG\r\n\x1a\nfixture payload"
        (self.root / target).parent.mkdir(parents=True)
        (self.root / target).write_bytes(raw)
        git("add", "--", target)
        blob = git("rev-parse", f":{target}").decode().strip()
        digest = hashlib.sha256(raw).hexdigest()
        batch_id = self.image["review_batch"]["batch_id"]
        candidate = {"version": "v003", "bytes": len(raw), "sha256": digest, "git_blob": blob,
                     "release_eligible": False, "evidence": "receipt.json"}
        self.image["work_order_candidate"] = candidate
        fix = {"image_id": "page", "batch_id": batch_id, "action": "repaired", "target": "image",
               "tool_receipt": "receipt.json", "output_version": "v003", "output_sha256": digest}
        self.image["dot_repairs"].append(fix)
        event = {"target_id": "page", "budget_id": "page", "review_batch_id": batch_id, "image_version": "v003",
                 "tool": "image_gen.imagegen", "attempt": 3, "has_image": True, "state": "completed",
                 "started_at": "2026-12-01T13:20:54Z", "completed_at": "2026-12-01T13:22:45Z",
                 "bytes": len(raw), "sha256": digest, "git_blob": blob}
        receipt = {"tool_return": event, "repair_record": fix}
        ledger = {**event, "tool_receipt": "receipt.json"}
        stage_json(manifest, self.data)
        stage_json("receipt.json", receipt)
        stage_json("ledger.jsonl", ledger)

        def errors():
            return gate.staged_gate(self.data, self.root, work_order="reader")

        self.assertEqual(errors(), [])
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        self.assertTrue(gate.image_record_errors(self.data, self.image))
        for field, value in (("state", "started"), ("target_id", "second"), ("image_version", "v004"),
                             ("sha256", "wrong"), ("git_blob", "wrong"), ("bytes", len(raw) + 1)):
            with self.subTest(receipt_field=field):
                stage_json("receipt.json", dict(receipt, tool_return={**event, field: value}))
                self.assertTrue(errors())
        stage_json("receipt.json", receipt)
        stage_json("ledger.jsonl", {**ledger, "state": "started"})
        self.assertTrue(errors())
        stage_json("ledger.jsonl", ledger)
        (self.root / target).write_bytes(raw + b"wrong staged bytes")
        git("add", "--", target)
        (self.root / target).write_bytes(raw)
        self.assertTrue(errors())
        git("add", "--", target)
        for wrong in (materials.parent / "AI同意" / target.name,
                      Path("OC_Twilight_Observer/02_故事/other/制作素材/本轮/工作原图_待续审") / target.name):
            (self.root / wrong).parent.mkdir(parents=True)
            (self.root / wrong).write_bytes(raw)
            git("add", "--", wrong)
            self.assertTrue(errors())
            git("rm", "--cached", "--", wrong)
        git("add", "--", self.image["path"])
        self.assertTrue(errors())

    def test_incremental_closure_and_staging_use_the_actual_image_owner(self):
        _, order, records = self.incremental_pair()
        manifest = self.root / gate.MANIFEST.relative_to(gate.ROOT)
        manifest.parent.mkdir(parents=True)
        def stage():
            manifest.write_text(json.dumps(self.data))
            subprocess.run(["git", "add", "--", str(manifest.relative_to(self.root)), "order.json"], cwd=self.root, check=True)
        def commit():
            subprocess.run(["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-qm", "checkpoint"], cwd=self.root, check=True)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        stage()
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        commit()
        wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00",
                "members": self.order_gate("plan")[1]["suggested_members"]}
        order["rounds"].append(wave)
        for image in self.data["images"]:
            reviews, fixes = records[image["image_id"]]
            image.update(dot_reviews=reviews[:1], dot_repairs=fixes[:1])
        self.assertEqual(self.order_gate("rereview", "page")[0], [])
        self.assertTrue(self.order_gate("submit")[0])
        for image in self.data["images"]:
            reviews, _ = records[image["image_id"]]
            image["dot_reviews"].append(reviews[1])
        wave["closed_at"] = "2026-11-28T09:21:00+08:00"
        self.assertEqual(self.order_gate("submit")[0], [])
        stage()
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        commit()
        second = {"round_id": "reader-2", "opened_at": wave["closed_at"],
                  "members": self.order_gate("plan")[1]["suggested_members"]}
        order["rounds"].append(second)
        for image in self.data["images"]:
            reviews, fixes = records[image["image_id"]]
            image.update(dot_reviews=reviews, dot_repairs=fixes)
            image["review_batch"]["status"] = "completed"
        self.assertEqual(self.order_gate("submit")[1]["submit_image_ids"], ["page", "second"])
        stage()
        self.assertTrue(gate.staged_gate(self.data, self.root))
        second["closed_at"] = "2026-11-28T09:31:00+08:00"
        stage()
        subprocess.run(["git", "add", "--", "page.webp"], cwd=self.root, check=True)
        self.assertTrue(gate.staged_gate(self.data, self.root))
        subprocess.run(["git", "add", "--", "second.webp"], cwd=self.root, check=True)
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        self.assertEqual(gate.staged_gate(self.data, self.root, work_order="reader"), [])
        self.assertTrue(gate.staged_gate(self.data, self.root, work_order="wrong"))
        self.data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"] = []
        stage()
        self.assertTrue(gate.staged_gate(self.data, self.root))

    def rereview_hold(self, *, confirmed=False):
        hold = {"policy_version": gate.READER_IMPACT_POLICY, "status": "reviewing", "page_ids": ["page"],
            "owner_thread_id": "current-coordinator", "authorization_evidence": "fixture-user-rereview-request",
            "confirmed_blocking": {}}
        self.data["review_policy"] = {"reader_impact_rereview": hold}
        request = {"target_id": "page", "prompt_use": "repair", "policy_version": gate.READER_IMPACT_POLICY,
            "prompt_change": {"input_version": self.image["version"], "input_sha256": self.image["identity"]["sha256"]}}
        report = copy.deepcopy(self.image["dot_reviews"][0])
        report.update(image_id="page", policy_version=gate.READER_IMPACT_POLICY, outcome="fail",
            issues=[{"severity": "blocking", "reader_impact": "气泡尾指向错误人物，读者会误认说话者"}])
        report["challenge_checks"][0].update(severity="blocking", reader_impact="需确认说话者是否清楚")
        if confirmed:
            (self.root / "blocking-review.json").write_text(json.dumps(report), encoding="utf-8")
            hold["confirmed_blocking"]["page"] = {"image_version": self.image["version"],
                "image_sha256": self.image["identity"]["sha256"], "evidence": "blocking-review.json"}
        return hold, request, report

    def prompt_cli(self, request, *, archive_errors=(), reread=False):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(self.data), encoding="utf-8")
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        argv = ["--manifest", str(manifest), "--gate", "prompts" if reread else "prompt-plan", "--image", "page"]
        if not reread:
            argv += ["--request", str(request_path)]
        output = io.StringIO()
        with patch.object(gate, "ROOT", self.root), patch.object(gate, "prompt_archive_gate",
                return_value=(list(archive_errors), {"original_archive_gate": True})) as archive, redirect_stdout(output):
            status = gate.main(argv)
        return status, json.loads(output.getvalue()), archive

    def test_rereview_hold_does_not_change_legacy_unrelated_or_completed_requests(self):
        request = {"target_id": "page"}
        self.assertEqual(gate.reader_impact_rereview_gate(self.root, self.data, "page", request), [])
        hold, request, _ = self.rereview_hold()
        self.assertEqual(gate.reader_impact_rereview_gate(self.root, self.data, "unrelated", request), [])
        hold["status"] = "complete"
        self.assertEqual(gate.reader_impact_rereview_gate(self.root, self.data, "page", request), [])

    def test_rereview_hold_blocks_unreviewed_page_before_original_prompt_plan_gate(self):
        _, request, _ = self.rereview_hold()
        status, result, archive = self.prompt_cli(request)
        self.assertEqual(status, 1)
        self.assertTrue(any("先重审74页" in e and "不能按旧标准继续返修" in e for e in result["errors"]))
        self.assertTrue(any("current-coordinator" in e for e in result["errors"]))
        archive.assert_not_called()

    def test_rereview_hold_requires_readable_evidence_inside_this_worktree(self):
        hold, request, _ = self.rereview_hold(confirmed=True)
        confirmation = hold["confirmed_blocking"]["page"]
        for evidence in ("missing.json", "", str(self.root.parent / "outside.json")):
            with self.subTest(evidence=evidence):
                confirmation["evidence"] = evidence
                self.assertTrue(gate.reader_impact_rereview_gate(self.root, self.data, "page", request))

    def test_rereview_hold_rejects_old_partial_unopened_or_nonblocking_evidence(self):
        _, request, report = self.rereview_hold(confirmed=True)
        changes = ({"policy_version": "old-policy"}, {"image_version": "v1"}, {"image_sha256": "old-pixels"},
                   {"opened_image": False}, {"outcome": "pass"}, {"checked_categories": ["exact_text"]},
                   {"issues": [{"severity": "advisory", "reader_impact": "装饰差异不影响阅读"}]},
                   {"issues": [{"reader_impact": "没有明确分级"}]}, {"image_id": "another-page"})
        for change in changes:
            with self.subTest(change=change):
                (self.root / "blocking-review.json").write_text(json.dumps({**report, **change}), encoding="utf-8")
                self.assertTrue(gate.reader_impact_rereview_gate(self.root, self.data, "page", request))

    def test_rereview_hold_accepts_real_blocker_or_blocking_uncertainty_only_for_matching_request(self):
        hold, request, report = self.rereview_hold(confirmed=True)
        self.assertEqual(gate.reader_impact_rereview_gate(self.root, self.data, "page", request), [])
        report.update(outcome="uncertain", issues=[])
        report["challenge_checks"][0]["result"] = "uncertain"
        (self.root / "blocking-review.json").write_text(json.dumps(report), encoding="utf-8")
        self.assertEqual(gate.reader_impact_rereview_gate(self.root, self.data, "page", request), [])
        original = copy.deepcopy(request)
        for change in ({"policy_version": "old-policy"}, {"prompt_change": {"input_version": "v1",
                            "input_sha256": self.image["identity"]["sha256"]}},
                       {"prompt_change": {"input_version": "v2", "input_sha256": "other-pixels"}}):
            with self.subTest(change=change):
                self.assertTrue(gate.reader_impact_rereview_gate(self.root, self.data, "page", {**original, **change}))
        hold["confirmed_blocking"]["page"]["image_version"] = "v1"
        self.assertTrue(gate.reader_impact_rereview_gate(self.root, self.data, "page", request))

    def test_rereview_hold_leaves_original_archive_and_inflight_gates_in_force(self):
        _, request, _ = self.rereview_hold(confirmed=True)
        status, result, archive = self.prompt_cli(request, archive_errors=["原有在途或预算条件未满足"])
        self.assertEqual(status, 1)
        self.assertEqual(result["errors"], ["原有在途或预算条件未满足"])
        archive.assert_called_once()
        self.assertEqual(archive.call_args.kwargs["candidate"], request)
        self.assertEqual(archive.call_args.kwargs["view"], "work")

    def test_rereview_hold_does_not_block_prompt_readback_or_terminal_archive_audit(self):
        _, request, _ = self.rereview_hold()
        status, result, archive = self.prompt_cli(request, reread=True)
        self.assertEqual(status, 0)
        self.assertTrue(result["original_archive_gate"])
        archive.assert_called_once()
        self.assertIsNone(archive.call_args.kwargs["candidate"])
        self.assertEqual(archive.call_args.kwargs["view"], "remote")


if __name__ == "__main__":
    unittest.main()
