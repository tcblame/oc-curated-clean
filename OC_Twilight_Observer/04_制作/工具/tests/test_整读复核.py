"""只用临时文字夹具验证整读待办及放行，不代表任何实际图片通过。"""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot本轮待办 as planner
import 漫画生产清单 as gate
import test_漫画生产清单 as fixtures


class ReaderRecheckTests(unittest.TestCase):
    def setUp(self):
        self.base = fixtures.GateTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.data, self.root, self.image = self.base.data, self.base.root, self.base.image
        self.story = self.data["stories"][0]
        self.story["source_story"] = "story.md"
        self.page = {"image_id": "page", "version": "v2", "sha256": self.image["identity"]["sha256"],
                     "action": "verify", "note": "fixture"}
        self.entry = {"story_id": "story", "source_story": "story.md", "text_status": "retained", "pages": [self.page]}
        self.task = self.data["reader_recheck"] = {"opened_at": "2026-11-26T10:00:00Z",
                                                  "evidence": "recheck.json", "stories": [self.entry]}

    def resolve(self, at="2026-11-26T11:00:00Z"):
        self.image["main_review"].update(opened_at=at, reviewed_at=at, evidence="fixture-new-read",
                                         image_version=self.image["version"], image_sha256=self.image["identity"]["sha256"])
        self.page["resolution"] = {"version": self.image["version"], "sha256": self.image["identity"]["sha256"],
                                   "source_story": self.story["source_story"], "evidence": "fixture-new-read"}

    def gate(self, final=False):
        return gate.story_gate(self.data, "story", self.root, final=final)

    def test_only_new_independent_read_unlocks_4k_and_final_not_old_review_or_wrong_evidence(self):
        final = dict(self.image, image_id="4k", kind="4k", width=4096, height=4096,
                     render_method="model_rerender", source_base_image_id="page", main_review=None)
        self.data["images"].append(final)
        self.story["final_4k_image_ids"] = ["4k"]
        self.assertFalse(gate.check_manifest(self.data))
        self.assertFalse(gate.image_gate(self.data, self.image, self.root))
        for final_flag in (False, True):
            self.assertIn("整读复核", self.gate(final_flag)[0])
        self.resolve(self.task["opened_at"])
        self.assertTrue(self.gate())
        self.resolve()
        self.assertEqual(self.gate(True), [])
        for field in self.page["resolution"]:
            with patch.dict(self.page["resolution"], {field: "wrong"}):
                self.assertTrue(self.gate())
        with patch.dict(self.image["main_review"], opened_image=False):
            self.assertTrue(self.gate())

    def test_repair_requires_changed_pixels_and_version_and_current_read(self):
        self.page["action"] = "repair"
        self.resolve()
        self.assertTrue(self.gate())
        self.base.image_repair_in_round(1)
        self.assertTrue(self.gate())
        self.resolve()
        self.assertEqual(self.gate(), [])
        with patch.dict(self.page, sha256=self.image["identity"]["sha256"]):
            self.assertTrue(self.gate())

    def test_revised_story_must_be_reread_after_revision(self):
        self.entry["text_status"] = "revision_required"
        self.page["action"] = "text"
        self.resolve()
        self.assertTrue(self.gate())
        self.entry.update(text_status="revised", revised_at="2026-11-26T12:00:00Z", source_story="revision.md")
        self.story["source_story"] = "revision.md"
        self.page["resolution"]["source_story"] = "revision.md"
        self.assertTrue(self.gate())
        self.resolve("2026-11-26T13:00:00Z")
        self.assertEqual(self.gate(), [])
        self.story["source_story"] = "other.md"
        self.assertTrue(self.gate())

    def test_invalid_or_removed_scope_cannot_hide_issues(self):
        before = copy.deepcopy(self.task)
        self.resolve()
        self.assertEqual(gate.staged_reader_recheck_errors(before, self.task), [])
        self.page["action"] = "keep"
        self.assertTrue(gate.staged_reader_recheck_errors(before, self.task))
        self.assertTrue(gate.staged_reader_recheck_errors(before, {}))
        self.assertEqual(self.gate(), [])
        self.entry["text_status"] = "revision_required"
        self.assertTrue(self.gate())
        self.entry["pages"].append(self.page)
        self.assertTrue(gate.check_manifest(self.data))
        self.entry["pages"] = [dict(self.page, image_id="unknown")]
        self.assertTrue(gate.check_manifest(self.data))

    def test_independent_story_receives_reader_work_without_redirecting_main_cycle(self):
        self.data["schedule"] = {"dot": {"batch_workflow": {"cycle_id": "main", "rounds": []}}}
        self.story.update(cycle_id="early", handoff_source="handoff.json", handoff_ready=True)
        self.image.update(release_eligible=True, native_budget_source="budget.json")
        (self.root / "handoff.json").write_text(json.dumps({
            "cycle_id": "early", "one_time_user_approved_early_handoff": True, "stories": [{"story_id": "story"}]}))
        (self.root / "budget.json").write_text(json.dumps({"request_fact_source": "ledger.jsonl", "images": {
            "page": {"budget_id": "page", "historical_started_count": 0, "total_authorized_requests": 20}}}))
        (self.root / "ledger.jsonl").write_text("")
        with patch.object(planner, "published_versions", return_value=({"page"}, set())):
            def independent():
                plan = planner.all_queues(self.data, self.root)
                self.assertEqual(plan["active_stories"], [])
                self.assertEqual(plan["cycle_id"], "main")
                return plan["independent_initial_stories"][0]

            self.image["work_order_candidate"] = {"version": "v3", "sha256": "a" * 64}
            page, = independent()["reader_recheck"]["pages"]
            self.assertEqual(page["next_action"], "reconcile_actual_call")
            self.image.pop("work_order_candidate")
            self.assertNotIn("next_gate", independent())
            self.resolve()
            self.assertEqual(independent()["next_gate"]["gate"], "4k")

    def test_all_lists_published_problems_without_resending_or_changing_existing_order(self):
        self.base.incremental_pair()
        self.page["action"] = "repair"
        budget = {"request_fact_source": "ledger.jsonl", "images": {}}
        for image in self.data["images"]:
            iid = image["image_id"]
            image.update(release_eligible=True, native_budget_source="budget.json")
            budget["images"][iid] = {"budget_id": iid, "historical_started_count": 0, "total_authorized_requests": 20}
        (self.root / "budget.json").write_text(json.dumps(budget))
        (self.root / "ledger.jsonl").write_text("")
        original = copy.deepcopy(self.data)
        call = {"target_id": "page", "budget_id": "page", "attempt": 1, "state": "started", "image_version": "v3"}
        done = dict(call, state="completed", sha256="a" * 64)
        with patch.object(planner, "published_versions", return_value=({"page", "second"}, set())):
            for calls, expected in [([], "prepare_reader_repair"), ([call], "reconcile_inflight"),
                                    ([call, done], "reconcile_actual_call")]:
                plan = planner.all_queues(self.data, self.root, calls)
                story, = plan["active_stories"]
                self.assertNotIn("next_gate", story)
                page, = story["reader_recheck"]["pages"]
                self.assertEqual((page["next_action"], page["work_order"]), (expected, "reader"))
                self.assertFalse(plan["send_authorized"])
            self.assertEqual(self.data, original)
            self.page["action"] = "keep"
            story, = planner.all_queues(self.data, self.root)["active_stories"]
            self.assertEqual(story["next_gate"]["gate"], "4k")
