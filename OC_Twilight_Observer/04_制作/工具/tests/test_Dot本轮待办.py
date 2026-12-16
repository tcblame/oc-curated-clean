import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot本轮待办 as planner
import test_漫画生产清单 as fixtures


class HourlyWorkTests(unittest.TestCase):
    def test_zero_preflight_still_shows_read_and_prep_without_double_dispatch(self):
        pages = [{"image_id": i, "action": "independent_reader_review", "work_order": None}
                 for i in ("read", "unknown", "busy", "dup", "conflict", "publish", "read")]
        pages.extend([{"image_id": "draft", "action": "prepare_reader_repair", "work_order": None},
                      {"image_id": "unknown", "action": "reconcile_actual_call", "work_order": None}])
        plan = {"conflicting_image_ids": ["conflict"],
                "scopes": [{"parallel_review": [{"image_id": "dup"}]},
                           {"publish_base": {"sources": {"publish": "R07"}}}],
                "revision_visuals": [{"story_id": "s", "pages": pages}]}
        scopes = [{"pages": [{"image_id": "busy", "action": "blocked", "ledger": {"inflight": [1]}}]}]
        snapshot = json.dumps([plan, scopes])
        summary = planner.hourly_work(plan, scopes)
        self.assertEqual(summary["scope_counts"], {"publish_base": 1, "parallel_review": 1})
        self.assertEqual(summary["independent_reader_review"], ["read"])
        self.assertEqual(summary["prepare_reader_repair_by_story"], {"s": 1})
        self.assertEqual(summary["reconcile_count"], 2)
        self.assertEqual(json.dumps([plan, scopes]), snapshot)

    def test_inflight_only_is_not_review_or_preparation(self):
        plan = {"scopes": [], "conflicting_image_ids": [], "revision_visuals": [
            {"story_id": "s", "pages": [{"image_id": "x", "action": "reconcile_inflight"}]}]}
        summary = planner.hourly_work(plan, [])
        self.assertEqual(summary["independent_reader_review"], [])
        self.assertEqual(summary["prepare_reader_repair_by_story"], {})
        self.assertEqual(summary["reconcile_count"], 1)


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

        self.assertEqual(planner.dispatch_plan([plan])["scopes"], [])

    def test_review_preparation_is_text_only_and_does_not_dispatch(self):
        stories = [{"story_id": "book", "task_spec": "book/spec.json", "source_story": "book/story.md",
                    "main_review": "do not send", "state": "old verdict"}]
        imgs = {k: {"story_id": "book", "image_id": k, "path": "old.png"} for k in ("a", "b", "c")}
        rows = [{"image_id": key, "action": action} for key, action in
                (("a", "reconcile_inflight"), ("b", "reconcile_actual_call"), ("c", "blocked"))]
        self.assertEqual(planner.review_preparation(stories, imgs, rows),
                         [{"story_id": "book", "image_ids": ["a", "b"], "task_spec": "book/spec.json",
                           "source_story": "book/story.md"}])

    def test_one_repair_brief_keeps_all_evidence_offsets_and_candidate_slot(self):
        issue = {"severity": "blocking", "observation": "读序错", "location": "G2", "issue_id": "x"}
        read = {"issues": [issue, {**issue, "issue_id": "y"}, {**issue, "location": "G4"},
                           {**issue, "severity": "advisory"}, {**issue, "observation": "气泡归属不清"}]}
        groups = planner.repair_issue_groups(read)
        self.assertEqual(groups, [[0, 1], [2], [4]])
        self.assertEqual(len(read["issues"]), 5)
        page = {"image_id": "a", "ledger": {"inflight": []}, "action": "prepare_batch_preflight",
                "image_version": "v2", "image_sha256": "a" * 64, "review_evidence": "read.json",
                "repair_issue_groups": groups, "repair_candidate_slot": 2}
        scope = {"ok": True, "work_order": "reader", "round_id": "r", "stage": "repair", "pages": [page]}
        group, = planner.dispatch_plan([scope])["scopes"]
        row, = group["batch_preflight"]
        self.assertEqual(row["review_evidence"], "read.json")
        self.assertEqual(row["repair_issue_groups"], groups)
        self.assertEqual(row["repair_candidate_slot"], 2)
        self.assertEqual(planner.dispatch_plan([scope])["scopes"], [group])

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

    def test_only_approved_early_handoff_pages_join_the_independent_queue(self):
        baseline = planner.all_queues(self.data, self.root)
        source = "handoff.json"
        (self.root / source).write_text(json.dumps({
            "cycle_id": "early-cycle", "one_time_user_approved_early_handoff": True,
            "stories": [{"story_id": "early"}],
        }))
        for story_id in ("early", "ordinary"):
            page_ids = [f"{story_id}-p1", f"{story_id}-p2"]
            self.data["stories"].append({
                "story_id": story_id, "cycle_id": "early-cycle", "handoff_ready": True,
                "handoff_source": source, "page_count": 2, "base_image_ids": page_ids,
                "task_spec": f"{story_id}/task.json", "reference_preparation_queue": f"{story_id}/refs.json",
            })
            self.data["images"].extend({
                "image_id": iid, "story_id": story_id, "state": "awaiting_assets_and_new_render",
            } for iid in page_ids)
        in_flight = {"target_id": "early-p2", "attempt": 1, "state": "started"}
        plan = planner.all_queues(self.data, self.root, [in_flight])
        self.assertFalse(plan["send_authorized"])
        for key in ("cycle_id", "scopes", "active_stories", "dispatch_plan"):
            self.assertEqual(plan[key], baseline[key])
        [early] = plan["independent_initial_stories"]
        self.assertEqual(early["story_id"], "early")
        first, second = early["pending_pages"]
        self.assertEqual((first["image_id"], first["action"]), ("early-p1", "prepare_initial_references"))
        self.assertEqual(first["reference_plan"], "early/refs.json")
        self.assertEqual((second["image_id"], second["action"]), ("early-p2", "reconcile_ledger"))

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

    def test_pending_publication_precedes_another_round_without_reassigning_readers(self):
        scope = {"stage": "plan", "work_order": "w", "round_id": "r", "ok": True,
                 "publish_base": {"work_order": "w", "sources": {"p": "r0"}},
                 "pages": [{"image_id": "p", "action": "publish_base", "ledger": {}}]}
        group, = planner.dispatch_plan([scope])["scopes"]
        self.assertEqual(group["publish_base"]["sources"], {"p": "r0"})
        self.assertFalse(group["parallel_review"] or group["round_preparation"])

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

    def test_collect_only_after_last_output_in_repair_wave(self):
        def page(iid, action):
            return {"image_id": iid, "action": action, "attempts": [1],
                    "image_version": "v001", "image_sha256": "a"*64,
                    "ledger": {"inflight": [], "latest_terminal": {"state": "completed", "attempt": 1}}}

        pages = [page("a", "reconcile_actual_call"), page("b", "prepare_batch_preflight")]
        scope = {"ok": True, "work_order": "reader", "round_id": "reader-1", "stage": "repair", "pages": pages}
        self.assertNotIn("collect_repair_outputs", planner.dispatch_plan([scope])["scopes"][0])
        pages[1]["action"] = "reconcile_inflight"
        self.assertEqual(planner.dispatch_plan([scope])["scopes"], [])
        pages[1]["action"] = "reconcile_actual_call"
        group, = planner.dispatch_plan([scope])["scopes"]
        self.assertEqual([r["image_id"] for r in group["collect_repair_outputs"]], ["a", "b"])
        pages[0]["action"] = "verify_disposition"
        group, = planner.dispatch_plan([scope])["scopes"]
        self.assertEqual([r["image_id"] for r in group["collect_repair_outputs"]], ["b"])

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

    def test_comparison_inputs_are_frozen_in_both_queue_outputs(self):
        second = self.data["images"][1]
        issue = {"issue_id": "cross-page", "image_ids": ["page"], "severity": "blocking", "state": "open",
                 "dependency_image_ids": ["second"], "location": "下一页格一", "reader_impact": "读错同一台机器"}
        self.data["issues"].append(issue)
        page, sibling = self.queue()["pages"]
        self.assertEqual((page["action"], sibling["action"]), ("full_review", "full_review"))
        [comparison] = page["comparison_inputs"]
        self.assertEqual(comparison["issue_id"], issue["issue_id"])
        self.assertEqual(comparison["location"], issue["location"])
        self.assertIn("再做同版重复确认", page["comparison_instruction"])
        self.assertEqual(comparison["sources"], [{
            "image_id": "second", "image_version": second["version"], "image_sha256": second["identity"]["sha256"],
            "path": second["path"], "status": "ready",
        }])
        plan = planner.all_queues(self.data, self.root)
        [ours] = [scope for scope in plan["dispatch_plan"]["scopes"] if scope["work_order"] == "reader"]
        self.assertEqual(ours["parallel_review"][0]["comparison_inputs"], page["comparison_inputs"])
        self.assertFalse(plan["send_authorized"])

    def test_unavailable_comparison_holds_only_the_dependent_review(self):
        second = self.data["images"][1]
        self.data["issues"].append({"issue_id": "cross-page", "image_ids": ["second"], "severity": "blocking",
                                    "state": "open", "dependency_image_ids": ["evidence-page"]})
        evidence = {**second, "image_id": "evidence-page", "path": "evidence-page.webp",
                    "review_batch": {}}
        self.data["images"].append(evidence)
        workflow = self.data["schedule"]["dot"]["batch_workflow"]
        workflow["planned_image_ids"].append("evidence-page")
        workflow["initial_generated_image_ids"].append("evidence-page")
        budget_path = self.root / "budget.json"
        budget = json.loads(budget_path.read_bytes())
        budget["images"]["evidence-page"] = {**budget["images"]["page"], "budget_id": "evidence-page"}
        budget_path.write_text(json.dumps(budget))
        for state in ("missing_or_changed_file", "inflight"):
            with self.subTest(state=state):
                if state == "inflight":
                    (self.root / evidence["path"]).write_bytes((self.root / second["path"]).read_bytes())
                    start = {"budget_id": "evidence-page", "attempt": 1, "target_id": "evidence-page", "state": "started"}
                    local = [start]
                else:
                    local = []
                plan = self.queue(local_facts=local)
                page, sibling = plan["pages"]
                self.assertEqual((page["action"], sibling["action"]), ("full_review", "restore_comparison_evidence"))
                self.assertEqual(sibling["comparison_inputs"][0]["sources"][0]["status"], state)
                self.assertFalse(plan["send_authorized"])
                self.assertNotIn("next_gate", plan)
                all_plan = planner.all_queues(self.data, self.root, local)
                [ours] = [scope for scope in all_plan["dispatch_plan"]["scopes"] if scope["work_order"] == "reader"]
                self.assertEqual([row["image_id"] for row in ours["parallel_review"]], ["page"])

    def test_formal_rereview_waits_for_declared_comparison(self):
        for image in self.data["images"]:
            reads, fixes = self.records[image["image_id"]]
            image.update(dot_reviews=reads[:1], dot_repairs=fixes[:1])
        self.data["issues"].append({"issue_id": "cross-page", "image_ids": ["page"], "severity": "blocking",
                                    "status": "open", "dependency_image_ids": ["missing-record"]})
        plan = self.queue()
        page, second = plan["pages"]
        self.assertEqual(plan["stage"], "rereview")
        self.assertEqual((page["action"], second["action"]), ("restore_comparison_evidence", "formal_rereview"))
        self.assertEqual(page["comparison_inputs"][0]["sources"][0]["status"], "unresolved_identity")
        self.assertFalse(plan["send_authorized"])
        self.assertNotIn("next_gate", plan)

    def test_legacy_issue_uses_bound_neighbor_sha_without_parsing_prose(self):
        first, second = self.data["images"]
        self.data["issues"].append({
            "issue_id": "old-continuity", "image_ids": ["page"], "severity": "blocking", "state": "open",
            "version": first["version"], "evidence": "proof.json", "prompt_problem_key": "continuity:story",
            "location": "故意不写比较页编号",
        })
        target_sha, second_sha = (image["identity"]["sha256"] for image in (first, second))
        read = {"image_version": first["version"], "image_sha256": target_sha, "evidence": "proof.json",
                "input_manifest": {"target": {"image_id": "page", "sha256": target_sha},
                                   "acceptance_path": "acceptance.json"}}
        first["dot_reviews"].append(read)
        (self.root / "acceptance.json").write_text(json.dumps({
            "frozen_identity": {"version": first["version"], "sha256": target_sha},
            "image_input_bytes": {"neighbor.png": {"sha256": second_sha},
                                  "identity.png": {"sha256": "a" * 64}},
        }))
        comparison_for = planner.comparison_reader(
            self.data, self.root, {image["image_id"]: image for image in self.data["images"]},
            lambda iid: self.fail(f"已固定比较身份不须解释旧调用 {iid}"),
        )
        row = {"image_id": "page", "action": "full_review"}
        comparison_for(row)
        [item] = row["comparison_inputs"]
        self.assertEqual(item["source_record"], "acceptance.json")
        self.assertEqual(item["sources"], [{
            "image_id": "second", "image_version": second["version"], "image_sha256": second_sha,
            "path": second["path"], "status": "ready", "input_name": "neighbor.png",
        }])
        first["dot_reviews"][0]["input_manifest"]["target"]["sha256"] = "0" * 64
        row = {"image_id": "page", "action": "full_review"}
        comparison_for(row)
        self.assertNotIn("comparison_inputs", row)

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
