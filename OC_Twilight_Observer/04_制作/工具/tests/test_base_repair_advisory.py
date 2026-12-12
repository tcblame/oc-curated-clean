"""本批 74 页按已出图、已实读结果切换画法的门禁回归。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from 漫画生产清单 import (
    FOCUSES, UNLIMITED_IMAGE_CYCLES, UNLIMITED_IMAGE_POLICY, abandon_action_eligible,
    base_expression_prompt_errors, description_change_valid,
    presentation_failed_outputs, presentation_iteration_errors, repair_limit_reached, thresholds_are_advisory,
    work_order_presentation_transition,
)

IID = "DS20261126-06-P08"
T0 = datetime(2026, 12, 8, 7, tzinfo=timezone.utc)


def at(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def sha(content):
    return hashlib.sha256(content.encode()).hexdigest()


class BaseExpressionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ledger = self.root / "ledger.jsonl"
        (self.root / "spec.json").write_text(json.dumps(
            {"request_fact_source": self.ledger.name, "images": {IID: {"budget_id": IID}}}))
        self.b = {"batch_id": "origin", "budget_id": IID, "presentation_id": "camera-A", "work_order_id": "order",
                  "image_id": IID, "opened_at": at(0), "maximum_total_actual_generation_rounds": 5,
                  "prior_actual_generation_rounds_in_same_presentation": 0, "description_source_revision": "source-A"}
        self.i = {"image_id": IID, "kind": "comic", "story_id": "DS20261126-06", "native_budget_source": "spec.json",
                  "review_batch": self.b, "dot_repairs": [], "dot_reviews": []}

    def read(self, n, version=None, digest=None, outcome="fail", *, delay=0, **more):
        version = version or f"v{n}"
        digest = digest or sha(version)
        r = {"batch_id": self.b["batch_id"], "image_version": version, "image_sha256": digest, "round": n,
             "opened_at": at(10*n+4+delay), "reviewed_at": at(10*n+5+delay),
             "opened_image": True, "reviewer_role": "independent_reviewer", "context_id": f"context-{n}-{delay}",
             "review_scope": "full_image", "checked_categories": sorted(FOCUSES), "evidence": f"read-{n}-{delay}",
             "outcome": outcome}
        r.update(more)
        self.i["dot_reviews"].append(r)
        return r

    def output(self, n, *, outcome="fail", state="completed", version=None, digest=None, batch_id="origin", emit=True):
        v = version or f"v{n}"
        digest = digest or sha(v)
        iid = self.i["image_id"]
        start = {"target_id": iid, "budget_id": iid, "attempt": n, "state": "started", "started_at": at(10*n),
                 "image_version": v, "review_batch_id": batch_id}
        end = {**start, "state": state, "completed_at": at(10*n+2), "sha256": digest, "bytes": 123,
               "tool_receipt": "actual-model-output"}
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(start) + "\n")
            if emit:
                f.write(json.dumps(end) + "\n")
        if outcome is not None:
            self.read(n, v, digest, outcome)

    def wrong_count(self, count):
        return len(presentation_failed_outputs(self.i, root=self.root)) != count

    def old_to_new(self, trigger="five_failed_outputs"):
        self.b.update(status="abandoned", presentation_status="abandoned", abandoned_at=at(70),
                      start_image_version="older", start_image_sha256=sha("older"))
        self.i["review_batch_history"] = [self.b]
        f = {**self.b, "batch_id": "next", "presentation_id": "camera-B", "opened_at": at(85), "status": "pending",
             "presentation_status": "active", "description_source_revision": "source-B",
             "description_iteration_evidence": "change.json"}
        self.i["review_batch"] = f
        before = "P08左下格从书顶俯视书页轮廓；保持逐字台词和全页构图。"
        after = "P08左下格贴着书脊从纸边向斜上看；保持逐字台词和全页构图。"
        (self.root / "old.txt").write_text(before)
        (self.root / "new.txt").write_text(after)
        shift = {"axis": "camera", "panel": "G3", "before": "从书顶俯视书页轮廓",
                 "after": "贴着书脊从纸边向斜上看", "expected_read": "折角和页边应分开，夹入处可独立追踪"}
        it = {"status": "description_ready", "abandoned_at": at(70), "abandoned_batch_id": "origin",
              "iterated_at": at(80), "iterated_by": "dot", "workflow_policy": "dot-independent-v1",
              "source_revision_before": "source-A", "source_revision_after": "source-B",
              "evidence": "change.json", "presentation_shift": shift}
        self.i["presentation_iteration"] = it
        proof = {**it, "image_id": self.i["image_id"], "trigger": trigger, "issue_family": "fold-edge",
                 "full_prompt_path": "new.txt", "full_prompt_sha256": sha(after),
                 "previous_full_prompt_path": "old.txt", "previous_full_prompt_sha256": sha(before)}
        (self.root / "change.json").write_text(json.dumps(proof))
        return f, it, proof

    def test_scope_exactly_74_original_comic_slots(self):
        scoped = [(s,p) for s in range(1,12) for p in range(1,12)
                  if thresholds_are_advisory({"image_id":f"DS20261126-{s:02}-P{p:02}",
                                               "story_id":f"DS20261126-{s:02}","kind":"comic"})]
        self.assertEqual(len(scoped),74)
        self.assertFalse(thresholds_are_advisory({**self.i, "kind":"4k"}))
        self.assertFalse(thresholds_are_advisory({**self.i, "image_id":"DS20261126-06-P08-4K"}))

    def test_five_real_failed_results_triggers_different_expression_even_without_fix_rows(self):
        for n in range(1,6):
            self.output(n)
        self.assertEqual([r["version"] for r in presentation_failed_outputs(self.i,root=self.root)],
                         ["v1","v2","v3","v4","v5"])
        self.assertFalse(repair_limit_reached(self.i, 4, root=self.root))
        self.assertTrue(repair_limit_reached(self.i, 5, root=self.root))

    def test_not_five_if_provider_failure_pending_or_unreviewed(self):
        self.output(1)
        self.output(2,state="failed")
        self.output(3,emit=False)
        self.output(4,outcome=None)
        self.output(5,batch_id="other-presentation")
        self.assertEqual(len(presentation_failed_outputs(self.i,root=self.root)),1)

    def test_repeated_review_and_same_pixels_never_count_extra(self):
        self.output(1)
        self.output(2,digest=sha("v1"))
        self.output(3,version="v1")
        for delta in range(1,6):
            self.read(1,delay=delta)
        self.assertFalse(self.wrong_count(1))

    def test_known_failure_remains_until_three_distinct_same_version_passes(self):
        self.output(1)
        for delta in (1,2):
            self.read(1,outcome="pass",delay=delta)
        self.assertFalse(self.wrong_count(1))
        self.read(1,outcome="pass",delay=3)
        self.assertFalse(self.wrong_count(0))

    def test_same_day_new_expression_requires_all_five_or_real_recurrence(self):
        for n in range(1,6):
            self.output(n)
        following, iteration, proof = self.old_to_new()
        self.assertFalse(presentation_iteration_errors(self.i,root=self.root))
        self.assertTrue(work_order_presentation_transition(self.i, self.b, following, self.root))
        self.assertEqual(base_expression_prompt_errors(self.root,self.i,{"prompt_path":"new.txt",
                         "prompt_sha256":proof["full_prompt_sha256"]}),[])
        self.assertTrue(base_expression_prompt_errors(self.root,self.i,{"prompt_path":"old.txt",
                         "prompt_sha256":proof["previous_full_prompt_sha256"]}))
        self.assertFalse(repair_limit_reached(self.i, 6, root=self.root))  # old outputs remain but never accrue to new scheme

    def test_same_expression_composite_successor_keeps_the_original_dispatch_history(self):
        for n in range(1, 6):
            self.output(n)
        following, _, _ = self.old_to_new()
        candidate = {"prompt_path": "candidate.txt", "prompt_sha256": sha("candidate")}
        self.assertTrue(base_expression_prompt_errors(self.root, self.i, candidate))
        source = {**following, "batch_id": "before-composite"}
        self.i["review_batch_history"].append(source)
        self.i["dot_repairs"].append({"batch_id": source["batch_id"], "action": "repaired", "target": "image",
                                      "tool_receipt": "terminal.json", "completed_at": "2026-12-09T07:00:00Z"})
        self.assertEqual(base_expression_prompt_errors(self.root, self.i, candidate), [])
        source["description_source_revision"] = "a-different-description"
        self.assertTrue(base_expression_prompt_errors(self.root, self.i, candidate))

    def test_new_name_same_full_prompt_is_not_new_expression(self):
        for n in range(1,6):
            self.output(n)
        _, it, proof = self.old_to_new()
        (self.root / "new.txt").write_bytes((self.root / "old.txt").read_bytes())
        self.assertFalse(description_change_valid(self.i,it,self.root))

    def test_early_switch_requires_two_independent_recorded_same_family_blockers(self):
        self.output(1)
        self.output(2)
        for r in self.i["dot_reviews"]:
            r["issues"]=[{"issue_id":"a"+str(r["round"]),"issue_family":"fold-edge","severity":"blocking"}]
        following, it, _ = self.old_to_new("repeated_observed_issue")
        self.assertTrue(description_change_valid(self.i,it,self.root,self.b))
        self.assertTrue(work_order_presentation_transition(self.i, self.b, following, self.root))
        cloned = deepcopy(self.i["dot_reviews"][1])
        self.i["dot_reviews"][1]["context_id"] = self.i["dot_reviews"][0]["context_id"]
        self.assertFalse(description_change_valid(self.i,it,self.root,self.b))
        cloned["image_version"] = self.i["dot_reviews"][0]["image_version"]
        cloned["image_sha256"] = self.i["dot_reviews"][0]["image_sha256"]
        self.i["dot_reviews"][1] = cloned
        self.assertFalse(description_change_valid(self.i,it,self.root,self.b))

    def test_early_stop_disposition_accepts_actual_recurrence_in_old_round(self):
        for n in (1,2):
            self.output(n)
        for r in self.i["dot_reviews"]:
            r["issues"]=[{"issue_family":"fold-edge","severity":"blocking"}]
        self.i["presentation_iteration"]={"status":"pending","trigger":"repeated_observed_issue",
            "issue_family":"fold-edge","abandoned_at":at(40)}
        self.assertTrue(abandon_action_eligible(self.i,2,root=self.root))
        self.i["presentation_iteration"]["issue_family"]="different"
        self.assertFalse(abandon_action_eligible(self.i,2,root=self.root))

    def test_historical_old_date_stays_accepted_but_new_next_day_cannot_bypass_real_shift(self):
        _, it, _=self.old_to_new()
        it.pop("presentation_shift")
        it["iterated_at"]=at(86400)
        self.assertFalse(description_change_valid(self.i,it,self.root))
        it["abandoned_at"]="2026-12-06T04:00:00Z"
        it["iterated_at"]="2026-12-07T04:00:00Z"
        self.assertTrue(description_change_valid(self.i,it,self.root))

    def test_outside_scope_still_uses_old_five_repair_limit_and_next_day(self):
        f=deepcopy(self.i)
        f["kind"]="4k"
        f["review_batch"]["prior_actual_generation_rounds_in_same_presentation"]=5
        self.assertTrue(repair_limit_reached(f,1,root=self.root))
        _, it, _=self.old_to_new("repeated_observed_issue")
        self.assertFalse(description_change_valid(f,it,self.root))
        it["iterated_at"]=at(86400)
        self.assertTrue(description_change_valid(f,it,self.root))

    def test_second_batch_can_switch_early_with_real_repeat_and_same_day_prompt_change(self):
        iid = "DS20261211-03-P04"
        self.i.update(image_id=iid, story_id="DS20261211-03")
        self.b.update(image_id=iid, budget_id=iid, prior_actual_generation_rounds_in_same_presentation=5)
        (self.root / "spec.json").write_text(json.dumps(
            {"request_fact_source": self.ledger.name, "images": {iid: {"budget_id": iid}}}))
        authorization = self.root / UNLIMITED_IMAGE_POLICY
        authorization.parent.mkdir(parents=True)
        authorization.write_text(json.dumps(
            {"authorization_status": "user_confirmed", "authorized_at": at(0), "evidence": "approval.md",
             "request_limit": None, "repair_round_limit": None,
             "cycles": {cycle: sorted(stories) for cycle, stories in UNLIMITED_IMAGE_CYCLES.items()}}))

        self.assertTrue(repair_limit_reached(self.i, 2, root=self.root, as_of=T0 - timedelta(seconds=1)))
        self.assertFalse(repair_limit_reached(self.i, 2, root=self.root))
        for n in (1, 2):
            self.output(n)
            last = self.i["dot_reviews"][-1]
            last["issues"] = [{"issue_family": "fold-edge", "severity": "blocking"}]
        self.assertFalse(repair_limit_reached(self.i, 2, root=self.root))

        following, iteration, proof = self.old_to_new("repeated_observed_issue")
        last["issues"][0]["issue_family"] = "different-problem"
        self.assertFalse(description_change_valid(self.i, iteration, self.root, self.b))
        last["issues"][0]["issue_family"] = "fold-edge"
        # 替换画法继承同一图位预算，但新画法从自己的实出和实读开始。
        following["prior_actual_generation_rounds_in_same_presentation"] = 0
        self.assertTrue(work_order_presentation_transition(self.i, self.b, following, self.root))
        self.assertFalse(repair_limit_reached(self.i, 1, root=self.root))
        self.assertFalse(base_expression_prompt_errors(self.root, self.i, {
            "prompt_path": "new.txt", "prompt_sha256": proof["full_prompt_sha256"]}))
        self.assertTrue(base_expression_prompt_errors(self.root, self.i, {
            "prompt_path": "old.txt", "prompt_sha256": proof["previous_full_prompt_sha256"]}))

    def test_immediate_partial_or_receiptless_reviews_do_not_inflate_count(self):
        self.output(1,outcome=None)
        self.read(1,review_phase="immediate")
        self.read(1,review_scope="panel_only",delay=1)
        self.read(1,evidence="",delay=2)
        self.assertFalse(self.wrong_count(0))


if __name__ == "__main__":
    unittest.main()
