import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot本轮待办 as planner
import test_漫画生产清单 as fixtures


class WakeQueueTests(unittest.TestCase):
    def setUp(self):
        self.gates = fixtures.GateTests()
        self.gates.setUp()
        self.addCleanup(self.gates.doCleanups)
        self.root = self.gates.root
        self.data = self.gates.data
        _, order, self.records = self.gates.incremental_pair()
        self.wave = {"round_id": "reader-1", "opened_at": "2026-11-28T09:05:00+08:00",
                     "members": self.gates.order_gate("plan")[1]["suggested_members"]}
        order["rounds"].append(self.wave)
        self.data["github_scheduled_handoff"] = {"handoff_id": "reader"}
        budget = {"images": {}, "request_fact_source": "calls.jsonl"}
        for image in self.data["images"]:
            iid = image["image_id"]
            image["native_budget_source"] = "budget.json"
            budget["images"][iid] = {"budget_id": iid, "historical_started_count": 0, "total_authorized_requests": 20}
        (self.root / "budget.json").write_text(json.dumps(budget))
        (self.root / "calls.jsonl").write_text("")

    def queue(self, **kwargs):
        return planner.queue(self.data, self.root, **kwargs)

    def test_locked_round_and_work_order(self):
        for args in ({"round_id": "reader-2"}, {"work_order": "unknown"}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.queue(**args)

    def test_multiple_full_reads_and_page_local_inflight(self):
        self.assertEqual([p["action"] for p in self.queue()["pages"]], ["full_review", "full_review"])
        call = {"budget_id": "page", "attempt": 1, "target_id": "page", "started_at": self.wave["opened_at"],
                "state": "started", "batch_round_id": self.wave["round_id"]}
        plan = self.queue(local_facts=[call])
        self.assertFalse(plan["send_authorized"])
        self.assertEqual([p["action"] for p in plan["pages"]], ["reconcile_inflight", "full_review"])
        self.assertEqual(plan["pages"][0]["ledger"]["inflight"][0]["attempt"], 1)

    def test_all_scopes_keeps_work_order_and_story_queue_after_global_gate_blocks(self):
        workflow = self.data["schedule"]["dot"]["batch_workflow"]
        story = self.data["stories"][0]
        story["base_image_ids"].append("historical")
        story["page_count"] += 1
        historical = dict(self.gates.image, image_id="historical", next_action="取回旧请求终态")
        historical["review_batch"] = {}
        self.data["images"].append(historical)
        workflow["planned_image_ids"].append("historical")
        workflow["initial_generated_image_ids"].append("historical")
        budget_path = self.root / "budget.json"
        budget = json.loads(budget_path.read_bytes())
        budget["images"]["historical"] = {**budget["images"]["page"], "budget_id": "historical"}
        budget_path.write_text(json.dumps(budget))
        call = {"budget_id": "historical", "attempt": 1, "target_id": "historical", "state": "started"}
        plan = planner.all_queues(self.data, self.root, [call])
        main, order = plan["scopes"]
        self.assertFalse(main["ok"])
        self.assertEqual(main["round_id"], "old-wave")
        self.assertEqual([p["action"] for p in order["pages"]], ["full_review", "full_review"])
        self.assertFalse(plan["send_authorized"])
        [page] = plan["active_stories"][0]["pending_pages"]
        self.assertEqual((page["image_id"], page["action"]), ("historical", "reconcile_inflight"))
        self.assertEqual(page["ledger"]["inflight"][0]["attempt"], 1)
        self.assertTrue(page["resume_when"])

    def test_all_scopes_reports_follow_up_round_without_resending_inflight_page(self):
        self.wave["closed_at"] = "2026-11-28T09:30:00+08:00"
        start = {"budget_id": "page", "attempt": 1, "target_id": "page", "state": "started"}
        plan = planner.all_queues(self.data, self.root, [start])
        scope = plan["scopes"][1]
        self.assertEqual(scope["stage"], "plan")
        self.assertEqual([p["action"] for p in scope["pages"]], ["reconcile_inflight", "prepare_next_round"])
        self.assertTrue(all(p["resume_when"] for p in scope["pages"]))
        [group] = [g for g in plan["dispatch_plan"]["scopes"] if g["work_order"] == "reader"]
        self.assertEqual([p["image_id"] for p in group["round_preparation"]], [scope["pages"][1]["image_id"]])

    def test_dispatch_groups_same_round_and_conflicts_do_not_block_other_pages(self):
        def page(iid, action, *, inflight=False):
            return {"image_id": iid, "action": action, "image_version": "v2", "image_sha256": "a" * 64,
                    "ledger": {"inflight": [1] if inflight else []}}

        plan = planner.dispatch_plan([
            {"ok": True, "work_order": "first", "round_id": "round-1", "pages": [
                page("a", "prepare_batch_preflight"), page("b", "prepare_batch_preflight"),
                page("conflict", "full_review"), page("inflight", "full_review", inflight=True),
            ]},
            {"ok": True, "work_order": "second", "round_id": "round-2", "pages": [
                page("c", "prepare_batch_preflight"), page("d", "formal_rereview"),
                page("conflict", "prepare_batch_preflight"),
            ]},
            {"ok": False, "work_order": "broken", "round_id": "round-3", "pages": [page("e", "full_review")]},
        ])
        first, second = plan["scopes"]
        self.assertEqual([p["image_id"] for p in first["batch_preflight"]], ["a", "b"])
        self.assertEqual([p["image_id"] for p in second["batch_preflight"]], ["c"])
        self.assertFalse(first["parallel_review"])
        self.assertEqual([(p["image_id"], p["image_version"]) for p in second["parallel_review"]], [("d", "v2")])
        self.assertEqual(plan["conflicting_image_ids"], ["conflict"])

    def test_partial_formal_reads_reuse_and_do_not_finalize(self):
        for image in self.data["images"]:
            reads, fixes = self.records[image["image_id"]]
            image.update(dot_reviews=reads[:1], dot_repairs=fixes[:1])
        self.assertEqual([p["action"] for p in self.queue()["pages"]], ["formal_rereview", "formal_rereview"])
        self.gates.image["dot_reviews"].append(self.records["page"][0][1])
        plan = self.queue()
        self.assertEqual([p["action"] for p in plan["pages"]], ["reuse_formal_rereview", "formal_rereview"])
        self.assertNotIn("next_gate", plan)

    def test_bad_second_round_receipt_does_not_hide_another_ready_page(self):
        for image in self.data["images"]:
            reads, fixes = self.records[image["image_id"]]
            image.update(dot_reviews=reads[:1], dot_repairs=fixes[:1])
        read = dict(self.records["page"][0][1], image_sha256="wrong-file", review_phase="batch_rereview")
        self.gates.image["dot_reviews"].append(read)
        plan = self.queue()
        self.assertEqual([p["action"] for p in plan["pages"]], ["reconcile_formal_receipt", "formal_rereview"])
        self.assertTrue(plan["formal_receipt_errors"])
        self.assertNotIn("next_gate", plan)

    def test_registered_disposition_and_unsynced_terminal_never_offer_resend(self):
        for image in self.data["images"]:
            read = self.records[image["image_id"]][0][0]
            read["outcome"] = "fail"
            read["challenge_checks"][0].update(result="fail", reader_impact="读者会误认说话人")
            read["issues"] = [{"location": "格一", "observation": "气泡指错人", "severity": "blocking",
                               "reader_impact": "读者会误认说话人"}]
            image["dot_reviews"].append(read)
        start = {"budget_id": "page", "attempt": 1, "target_id": "page", "started_at": self.wave["opened_at"],
                 "state": "started", "batch_round_id": "reader-1"}
        end = dict(start, state="completed", image_version="v3")
        plan = self.queue(local_facts=[start, end])
        self.assertEqual([p["action"] for p in plan["pages"]], ["reconcile_actual_call", "prepare_batch_preflight"])
        self.assertEqual(plan["pages"][0]["attempts"], [1])
        self.assertFalse(plan["send_authorized"])


if __name__ == "__main__":
    unittest.main()
