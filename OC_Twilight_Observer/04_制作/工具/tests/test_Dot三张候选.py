import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot本轮待办 import page_ledger, repair_action
from 漫画提示词留档 import repair_candidate_receipts


class RepairCandidateTests(unittest.TestCase):
    def setUp(self):
        self.image = {"kind": "comic", "image_id": "page", "dot_repairs": [
            {"action": "repaired", "target": "image", "tool_receipt": f"call-{n}",
             "started_at": f"old-{n}", "input_sha256": str(n - 1), "output_sha256": str(n)}
            for n in range(1, 4)
        ]}
        self.ledger = {"historical_limit_only": True, "used": 4, "limit": 20}
        self.starts, self.ends = [], []
        for slot in range(1, 4):
            start = {"repair_candidate_slot": slot, "state": "started", "image_version": f"v{slot + 4}",
                     "prompt_sha256": f"prompt-{slot}", "prompt_use": "repair", "review_batch_id": "batch",
                     "batch_round_id": "wave", "review_round": 4, "review_evidence": "old-review",
                     "started_at": f"2026-12-09T08:0{slot}:00+00:00", "attempt": slot,
                     "target_id": "page", "budget_id": "page",
                     "prompt_change": {"input_version": "v4", "input_sha256": "source"}}
            self.starts.append(start)
            self.ends.append({**start, "state": "completed", "sha256": f"output-{slot}",
                              "completed_at": f"2026-12-09T08:0{slot}:30+00:00",
                              "git_blob": f"blob-{slot}", "bytes": 100})

    def test_third_actual_edit_enables_three_candidates_on_any_comic_page(self):
        image = {**self.image, "dot_repairs": self.image["dot_repairs"][:2] + [
            {"action": "repaired", "target": "acceptance", "tool_receipt": "no-pixels", "output_sha256": "4"}
        ]}
        self.assertNotIn("repair_candidate_slot", repair_action(image, self.ledger, [], [], "old-review"))
        plan = repair_action(self.image, self.ledger, [], [], "old-review")
        self.assertEqual(plan["repair_candidate_slot"], 1)
        self.assertEqual(plan["action"], "prepare_batch_preflight")

    def test_resume_only_next_missing_candidate_and_pick_after_three(self):
        calls = [{**start, "terminal": end} for start, end in zip(self.starts, self.ends)]
        pending = repair_action(self.image, self.ledger, calls[:2], calls[:2], "old-review")
        self.assertEqual(pending["repair_candidate_slot"], 3)
        self.assertEqual(pending["prior_candidate_versions"], ["v5", "v6"])
        failed = {**calls[2], "terminal": {"state": "failed"}}
        retry = repair_action(self.image, self.ledger, calls, [*calls[:2], failed], "old-review")
        self.assertEqual(retry["repair_candidate_slot"], 3)
        pick = repair_action(self.image, self.ledger, calls, calls, "old-review")
        self.assertEqual(pick["repair_candidate_attempts"], [1, 2, 3])

    def test_chosen_earlier_version_stays_current_without_discarding_calls(self):
        self.image["dot_repairs"].append({"action": "repaired", "target": "image", "tool_receipt": "call-1",
                                          "input_sha256": "source", "output_sha256": "output-1",
                                          "started_at": self.starts[0]["started_at"]})
        budget = {"images": {"page": {"budget_id": "page", "historical_started_count": 0,
                                     "total_authorized_requests": 20}}, "request_fact_source": "facts.jsonl"}
        ledger, calls = page_ledger(self.image, budget, self.starts + self.ends)
        self.assertEqual(ledger["used"], 3)
        self.assertEqual(ledger["latest_terminal"]["image_version"], "v5")
        self.assertNotIn("repair_candidate_slot", repair_action(self.image, ledger, calls, [], "or-next"))

    def test_confirmed_followup_can_start_after_a_prior_group_has_a_selected_repair(self):
        self.image["dot_repairs"].append({"action": "repaired", "target": "image", "tool_receipt": "call-1",
                                          "input_sha256": "source", "output_sha256": "output-1",
                                          "started_at": self.starts[0]["started_at"]})
        self.assertNotIn("repair_candidate_slot", repair_action(self.image, self.ledger, self.starts, [], "old-review"))
        self.assertEqual(repair_action(self.image, self.ledger, self.starts, [], "old-review",
                                       approved_followup=True)["repair_candidate_slot"], 1)

    def test_receipts_require_three_different_originals_and_independent_reviews(self):
        attempts, states, reports = {}, {}, {}
        paths = [f"review-{n}.json" for n in range(1, 4)]
        for start, end, path in zip(self.starts, self.ends, paths):
            slot = start["repair_candidate_slot"]
            key = ("page", start["started_at"])
            attempts[key] = start, None
            states[key] = {"completed": end}
            reports[path] = {
                "image_id": "page", "image_version": start["image_version"], "image_sha256": end["sha256"],
                "batch_id": "batch", "batch_round_id": "wave", "round": 5, "repair_candidate_slot": slot,
                "review_phase": "immediate", "review_scope": "full_image", "opened_image": True,
                "input_manifest": {"target_opens": 1, "target": {"image_id": "page", "version": start["image_version"],
                                   "sha256": end["sha256"], "git_blob": end["git_blob"], "bytes": end["bytes"]}},
                "reviewer_role": "independent_reviewer", "reviewer": f"reader-{slot}",
                "context_id": f"reader-{slot}", "context_mode": "fresh_subagent",
                "history_inherited": False, "memory_attached": None, "previous_reviews_visible": False,
                "kb_used": False, "decision_basis": "current_image_and_acceptance", "prior_verdict_used_as_evidence": False,
                "policy_version": "reader-impact-v1", "issues": [],
                "challenge_checks": [{"question": "Does the speaker match the action?", "location": "P3",
                                      "observation": "The bubble tail points to the speaker", "result": "pass",
                                      "severity": "blocking", "reader_impact": "Names the correct speaker"}],
                "context_evidence": f"created-{slot}", "outcome": "pass" if slot == 1 else "fail",
                "checked_categories": ["identity_outfit", "anatomy_position", "exact_text", "balloons_reading",
                                       "continuity_regression"], "observations": ["first to last"],
                "opened_at": "2026-12-09T08:08:00+00:00", "reviewed_at": "2026-12-09T08:09:00+00:00",
            }
        fix = {"batch_id": "batch", "round": 4, "review_evidence": "old-review", "input_version": "v4",
               "input_sha256": "source", "candidate_review_paths": paths}

        def check(selected=0):
            return repair_candidate_receipts(
                self.image, attempts, states, {self.starts[selected]["started_at"]: fix},
                True, {}, lambda path: json.dumps(reports.get(path)))

        self.assertEqual(check(), ({start["started_at"] for start in self.starts[1:]}, []))
        self.assertTrue(check(selected=1)[1])
        original = reports[paths[2]].pop("input_manifest")
        self.assertTrue(check()[1])
        reports[paths[2]]["input_manifest"] = original
        reports[paths[2]]["context_id"] = reports[paths[1]]["context_id"]
        self.assertTrue(check()[1])
