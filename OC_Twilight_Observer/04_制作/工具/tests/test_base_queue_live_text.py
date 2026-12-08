import unittest
import Dot本轮待办 as planner


class LiveBaseQueueTests(unittest.TestCase):
    def setUp(self):
        self.story = {"story_id": "DS20261126-06", "page_count": 2,
                      "base_image_ids": ["DS20261126-06-P07", "DS20261126-06-P08"], "next_action": "基础图全部通过"}
        self.a, self.b = self.story["base_image_ids"]
        self.images = {iid: {"image_id": iid, "story_id": self.story["story_id"], "kind": "comic",
                             "next_action": "等次日最后一次额度"} for iid in (self.a, self.b)}
        self.images[self.a]["release_eligible"] = True
        self.images[self.b]["presentation_iteration"] = {"status": "pending"}
        self.ledger = {"used": 22, "limit": 20, "historical_limit_only": True, "inflight": [], "latest_terminal": {}}

    def read_ledger(self, _):
        return self.ledger, []

    def test_held_owned_page_is_still_visible_in_story_totals(self):
        ret = planner.active_story_queue(self.story, {self.b}, {}, self.images, self.read_ledger, {self.a})
        self.assertEqual(ret["base_unapproved_image_ids"], [self.b])
        self.assertEqual(ret["base_approved_in_git"], 1)
        self.assertEqual(ret["pending_pages"], [])
        self.assertEqual(ret["recorded_next_action"], "基础图全部通过")
        self.assertNotIn("next_gate", ret)

    def test_pending_presentation_has_live_text_and_retains_archive(self):
        ret = planner.active_story_queue(self.story, {}, {}, self.images, self.read_ledger, {self.a})
        [page] = ret["pending_pages"]
        self.assertEqual(page["action"], "resume_description")
        self.assertIn("更早反复", page["next_action"])
        self.assertNotIn("额度", page["next_action"])
        self.assertEqual(page["recorded_next_action"], "等次日最后一次额度")
        self.assertEqual(page["ledger"]["used"], 22)

    def test_prepared_base_keeps_duplicate_blocker(self):
        self.ledger["inflight"] = [{"attempt": 22}]
        [page] = planner.planned_pages({"suggested_members": {self.b: {"image_version": "v18"}}},
                                       self.images, self.read_ledger)
        self.assertEqual(page["action"], "reconcile_inflight")
        self.assertIn("终态", page["next_action"])
        self.assertEqual(page["recorded_next_action"], "等次日最后一次额度")

    def test_non_base_description_retains_historical_rule(self):
        self.images[self.b]["kind"] = "scene"
        ret = planner.active_story_queue(self.story, {}, {}, self.images, self.read_ledger, {self.a})
        [page] = ret["pending_pages"]
        self.assertIn("次日", page["resume_when"])
        self.assertNotIn("recorded_next_action", page)

    def test_newer_completed_output_is_a_reconcile_not_new_preparation(self):
        self.ledger["latest_terminal"] = {"attempt": 19, "state": "completed", "image_version": "v019", "sha256": "a" * 64}
        [page] = planner.planned_pages({"suggested_members": {self.b: {"image_version": "v018", "image_sha256": "b" * 64}}},
                                       self.images, self.read_ledger)
        self.assertEqual(page["action"], "reconcile_actual_call")
        self.assertEqual(page["image_version"], "v018")
        self.assertEqual(page["actual_output"]["image_version"], "v019")
        scope = {"ok": True, "round_id": "existing", "work_order": None, "pages": [page]}
        self.assertEqual(planner.dispatch_plan([scope])["scopes"], [])

    def test_older_or_failed_completion_does_not_override_frozen_version(self):
        for version, terminal_state in (("v012", "completed"), ("v018", "completed"), ("v019", "failed")):
            with self.subTest(version=version, terminal_state=terminal_state):
                self.ledger["latest_terminal"] = {"attempt": 19, "state": terminal_state, "image_version": version}
                [page] = planner.planned_pages({"suggested_members": {self.b: {"image_version": "v018"}}},
                                               self.images, self.read_ledger)
                self.assertEqual(page["action"], "prepare_next_round")

    def test_unsettled_request_still_has_priority_over_newer_completion(self):
        self.ledger["inflight"] = [{"attempt": 20}]
        self.ledger["latest_terminal"] = {"attempt": 19, "state": "completed", "image_version": "v019"}
        [page] = planner.planned_pages({"suggested_members": {self.b: {"image_version": "v018"}}},
                                       self.images, self.read_ledger)
        self.assertEqual(page["action"], "reconcile_inflight")
