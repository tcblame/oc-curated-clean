"""只用临时文字夹具验证整读待办及放行，不代表任何实际图片通过。"""
import copy
import json
from pathlib import Path
import subprocess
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
        self.image["kind"] = "comic"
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

    def test_failed_revision_read_routes_only_matching_page_to_repair(self):
        rev = dict(commit="a"*40, story_sha256="b"*64, task_spec_sha256="c"*64,
                   story_path="s.md", storyboard_path="b.md", task_spec_path="t.json",
                   reviewed_at="2026-11-26T12:00:00Z")
        self.entry.update(text_status="revised", revised_at=rev["reviewed_at"],
                          author_handoff=rev.copy(), verified_revision=rev)
        self.page["action"] = "keep"
        read = dict(image_id="page", version="v2", sha256=self.page["sha256"],
                    commit=rev["commit"], story_sha256=rev["story_sha256"],
                    task_spec_sha256=rev["task_spec_sha256"], outcome="fail", opened_image=True,
                    opened_at="2026-11-26T13:00:00Z", reviewed_at="2026-11-26T13:01:00Z",
                    evidence_commit="d"*40, evidence_blob="e"*40, reason="text mismatch")
        images = {"page": self.image}
        def blocked():
            return gate.reader_recheck_generation_errors(self.data, self.image, images)
        self.assertTrue(blocked())
        self.page["revision_read_failures"] = [read]
        self.assertEqual(gate.reader_recheck_errors(self.data), [])
        self.assertFalse(blocked())
        self.assertTrue(gate.reader_recheck_release_errors(self.data, self.image, images))
        self.assertEqual(self.page["action"], "keep")
        with patch.dict(self.page, action="text"):
            self.assertEqual(gate.reader_recheck_errors(self.data), [])
            self.assertFalse(blocked())
            self.assertTrue(gate.reader_recheck_release_errors(self.data, self.image, images))
            self.assertEqual(self.page["action"], "text")
            with patch.dict(self.entry, text_status="revision_required"):
                self.assertTrue(blocked())
            with patch.dict(self.entry, verified_revision=None):
                self.assertTrue(blocked())
            with patch.dict(read, task_spec_sha256="0"*64):
                self.assertTrue(blocked())
        before = copy.deepcopy(self.task)
        for key, value in (("sha256", "0"*64), ("version", "v3"), ("commit", "0"*40),
                           ("task_spec_sha256", "f"*64), ("story_sha256", "0"*64),
                           ("outcome", "pass"), ("opened_image", False), ("evidence_blob", ""),
                           ("opened_at", rev["reviewed_at"])):
            with self.subTest(key=key), patch.dict(read, {key:value}):
                self.assertTrue(blocked())
                self.assertTrue(gate.staged_reader_recheck_errors(before, self.task))
        self.page.pop("revision_read_failures")
        self.assertTrue(gate.staged_reader_recheck_errors(before, self.task))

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

    def test_frozen_base_repair_and_prompt_respect_story_revision(self):
        _, order, records = self.base.incremental_pair()
        members = self.base.order_gate("plan")[1]["suggested_members"]
        order["rounds"].append({"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00",
                                "members": members})
        for image in self.data["images"]:
            image["kind"] = "comic"
            read = records[image["image_id"]][0][0]
            read.update(outcome="fail", issues=[{"location": "panel 1", "observation": "发言对象会被误认",
                                                "severity": "blocking", "reader_impact": "读者会误认说话人"}])
            image["dot_reviews"].append(read)
        self.page["action"] = "repair"
        request = {"target_id": "page", "prompt_use": "repair", "prompt_change": {
            "input_version": self.image["version"], "input_sha256": self.image["identity"]["sha256"]}}
        self.assertEqual(self.base.order_gate("repair", "page")[0], [])
        self.assertEqual(self.base.prompt_cli(request)[0], 0)
        self.entry["text_status"] = "revision_required"
        errors, result = self.base.order_gate("repair")
        self.assertEqual(errors, [])
        self.assertEqual(result["repair_image_ids"], [])
        self.assertIn("先确认正文", self.base.order_gate("repair", "page")[0][0])
        status, response, archive = self.base.prompt_cli(request)
        self.assertEqual(status, 1)
        self.assertIn("先确认正文", str(response))
        archive.assert_not_called()
        self.entry["text_status"] = "retained"
        self.page["action"] = "verify"
        self.assertIn("独立复读", self.base.order_gate("repair", "page")[0][0])

    def test_dispatch_does_not_send_while_candidate_or_text_is_pending(self):
        self.page["action"] = "repair"
        images = {"page": self.image}
        version, digest = self.image["version"], self.image["identity"]["sha256"]
        ledger = {"inflight": [], "latest_terminal": {}}
        row = {"image_id": "page", "image_version": version, "image_sha256": digest,
               "action": "prepare_batch_preflight", "ledger": ledger}
        scope = {"ok": True, "work_order": "reader", "round_id": "reader-1", "stage": "repair", "pages": [row]}

        def dispatched(expected_action):
            row["action"] = "prepare_batch_preflight"
            planner.apply_reader_recheck_to_scope(self.data, scope, images)
            self.assertEqual(row["action"], expected_action)
            return planner.dispatch_plan([scope])["scopes"]

        self.assertTrue(dispatched("prepare_batch_preflight"))
        ledger["latest_terminal"] = {"image_version": "v9", "sha256": "a" * 64, "state": "completed"}
        self.assertFalse(dispatched("reconcile_reader_candidate"))
        ledger["latest_terminal"] = {}
        self.entry["text_status"] = "revision_required"
        self.assertFalse(dispatched("await_reader_recheck"))
        self.entry["text_status"] = "retained"
        row["action"] = "formal_rereview"
        planner.apply_reader_recheck_to_scope(self.data, scope, images)
        self.assertEqual(row["action"], "formal_rereview")

    def test_batch_submit_excludes_unresolved_formal_page_but_can_close_internal_candidate(self):
        self.base.reader_impact_batch_pair()
        errors, detail = self.base.check_batch("submit")
        self.assertEqual(errors, [])
        self.assertEqual(detail["submit_image_ids"], ["second"])
        self.assertIn("整读复核未结", detail["reader_recheck_submit_blockers"]["page"][0])
        self.image["release_eligible"] = False
        errors, detail = self.base.check_batch("submit")
        self.assertEqual(errors, [])
        self.assertEqual(detail["submit_image_ids"], ["page", "second"])
        self.assertNotIn("reader_recheck_submit_blockers", detail)

    def test_staged_formal_base_rejects_old_recheck_but_working_version_can_be_reviewed(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.root)

        def stage_manifest():
            manifest.write_text(json.dumps(self.data))
            git("add", "--", manifest.relative_to(self.root))

        git("init", "-q")
        manifest = self.root / gate.MANIFEST_PATH
        manifest.parent.mkdir(parents=True)
        self.image["release_eligible"] = False
        stage_manifest()
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "source")
        git("add", "--", self.image["path"])
        self.assertEqual(gate.staged_gate(self.data, self.root), [])
        self.image["release_eligible"] = True
        stage_manifest()
        self.assertIn("整读复核未结", "\n".join(gate.staged_gate(self.data, self.root)))
        self.resolve()
        stage_manifest()
        self.assertEqual(gate.staged_gate(self.data, self.root), [])

    def test_pending_scope_does_not_dispatch_old_base_publication(self):
        images = {"page": self.image}
        row = {"image_id": "page", "action": "publish_base", "ledger": {"inflight": []}}
        scope = {"ok": True, "work_order": "reader", "round_id": "reader-1", "stage": "plan",
                 "publish_base": {"sources": {"page": "reader-1"}}, "pages": [row]}
        planner.apply_reader_recheck_to_scope(self.data, scope, images)
        self.assertNotIn("publish_base", scope)
        self.assertEqual(row["action"], "await_reader_recheck_publication")
        self.assertFalse(planner.dispatch_plan([scope])["scopes"])
        self.resolve()
        scope["publish_base"] = {"sources": {"page": "reader-1"}}
        planner.apply_reader_recheck_to_scope(self.data, scope, images)
        self.assertIn("publish_base", planner.dispatch_plan([scope])["scopes"][0])

    def author_queue_fixture(self):
        self.base.incremental_pair()
        sid = "DS20261126-01"
        self.story["story_id"] = sid
        self.entry.update(story_id=sid, text_status="revision_required")
        for image in self.data["images"]:
            image.update(story_id=sid, release_eligible=True, native_budget_source="budget.json")
        (self.root / "budget.json").write_text(json.dumps({"request_fact_source": "ledger.jsonl", "images": {
            iid: {"budget_id": iid, "historical_started_count": 0, "total_authorized_requests": 20}
            for iid in self.story["base_image_ids"]}}))
        (self.root / "ledger.jsonl").write_text("")
        return {"repository": "tcblame/oc-curated", "commit": "a1" * 20,
                "record": "OC_Twilight_Observer/04_制作/日志/20261212_DS整读返修/续修交接/交接.json",
                "story_id": sid, "story_sha256": "b2" * 32}

    def test_author_storyboard_dispatch_preserves_original_order_and_text_gate(self):
        handoff = self.author_queue_fixture()
        with patch.object(planner, "published_versions", return_value=({"page", "second"}, set())):
            old = planner.all_queues(self.data, self.root)
            self.assertNotIn("storyboard_revisions", old["dispatch_plan"])
            self.entry["author_handoff"] = handoff
            before = copy.deepcopy(self.data)
            plan = planner.all_queues(self.data, self.root)
            self.assertEqual(self.data, before)
            self.assertEqual(plan["scopes"], old["scopes"])
            self.assertEqual(plan["dispatch_plan"], {**old["dispatch_plan"], "storyboard_revisions": [
                {**handoff, "base_image_ids": ["page", "second"]}]})
            self.assertFalse(plan["send_authorized"])
            status = plan["active_stories"][0]["reader_recheck"]
            self.assertTrue(status["text_blocked"])
            self.assertEqual(status["pages"][0]["next_action"], "await_story_revision")
            self.assertTrue(gate.reader_recheck_generation_errors(
                self.data, self.image, {i["image_id"]: i for i in self.data["images"]}))
            for state in ("retained", "revised"):
                self.entry.update(text_status=state, revised_at="2026-11-27T12:00:00Z")
                self.assertEqual(planner.all_queues(self.data, self.root)["dispatch_plan"]["storyboard_revisions"], [])

    def test_invalid_author_handoff_is_not_dispatched_and_reports_why(self):
        handoff = self.author_queue_fixture()
        cases = [None, {}, dict(handoff, extra="ignored"), dict(handoff, repository="tcblame/oc-curated-clean"),
                 dict(handoff, record="../" + handoff["record"]), dict(handoff, story_id="DS20261126-02"),
                 dict(handoff, commit="A" * 40), dict(handoff, commit="a" * 39), dict(handoff, commit=None),
                 dict(handoff, story_sha256="0" * 64), dict(handoff, story_sha256="f" * 65)]
        with patch.object(planner, "published_versions", return_value=({"page", "second"}, set())):
            for bad in cases:
                with self.subTest(handoff=bad):
                    self.entry["author_handoff"] = bad
                    plan = planner.all_queues(self.data, self.root)["dispatch_plan"]
                    self.assertEqual(plan["storyboard_revisions"], [])
                    self.assertTrue(plan["storyboard_revision_blockers"][self.entry["story_id"]])
            self.entry.update(author_handoff=handoff, source_story="stale.md")
            plan = planner.all_queues(self.data, self.root)["dispatch_plan"]
            self.assertEqual(plan["storyboard_revisions"], [])
            self.assertIn("正文", plan["storyboard_revision_blockers"][self.entry["story_id"]])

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
