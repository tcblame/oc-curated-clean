"""Exercise the scoped work queue and formal batch-preflight entry after legacy limits."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import Dot本轮待办 as queue
import Dot仓库执行器 as runner
from 漫画生产清单 import UNLIMITED_IMAGE_CYCLES, UNLIMITED_IMAGE_POLICY

P = "DS20261126-06-P08"
ASSET = "DS20261126-06-SCENE-LIBRARY-ENTRY"
ORDER, ROUND, BATCH = "books", "books-R41", "books-P08-A"
PATH, SOURCE, REF = "draft.json", "facts.jsonl", "approved.png"
D = "1" * 40
SHA256 = "2" * 64


def attempts(iid, through, unfinished=None, failed=None):
    rows = []
    for n in range(1, through + 1):
        started = {"budget_id": iid, "target_id": iid, "attempt": n, "state": "started",
                   "started_at": "2026-11-27T12:00:00Z", "image_version": f"v{n:03}"}
        rows.append(started)
        if n != unfinished:
            rows.append(dict(started, state="failed" if n == failed else "completed"))
    return rows


def ledger(iid=P, through=20, unfinished=None, limit=20, kind=None, failed=None, *, root=queue.ROOT):
    budget = {"images": {iid: {"budget_id": iid, "historical_started_count": 0,
                               "total_authorized_requests": limit}}, "request_fact_source": SOURCE}
    image = {"image_id": iid, "story_id": "-".join(iid.split("-")[:2]),
             "kind": kind or ("comic" if iid == P else "asset")}
    return queue.page_ledger(image, budget, attempts(iid, through, unfinished, failed), root=root)[0]


def isolated_queue(iid, register, old_attempts=()):
    member = {"batch_id": BATCH, "round": 1, "image_version": "v020", "image_sha256": SHA256}
    wave = {"round_id": ROUND, "members": {iid: member}, "opened_at": "2026-12-08T05:00:00Z"}
    orders = {ORDER: {"rounds": [wave]}}
    wf = {"cycle_id": "WEIYANG-20261126"}
    evidence = {"batch_id": BATCH, "round": 1, "evidence": "independent.json"}

    def gate(_data, stage, **_unused):
        return (["处置尚未登记"], {}) if stage == "rereview" else ([], {"repair_image_ids": [iid]})

    with (patch.object(queue, "batch_gate", side_effect=gate),
          patch.object(queue, "work_order_read_stages", return_value=[]),
          patch.object(queue, "formal_reviews", return_value=[evidence])):
        return queue.scoped_queue({"stories": []}, Path("."), wf, orders,
                                  {iid: {"image_id": iid, "story_id": "-".join(iid.split("-")[:2])}},
                                  lambda _: (register, old_attempts), lambda _: None, ORDER, ROUND)


class Attempts(unittest.TestCase):
    def test_legacy_cap_is_historical_only_for_current_base(self):
        s = ledger(limit=40, through=40, failed=26)
        self.assertEqual((s["used"], s["limit"], s["historical_limit_only"]), (40, 40, True))
        self.assertFalse(queue.budget_blocks_attempt(s))
        self.assertIsNone(queue.attempt_preflight_error(s, {"attempt": 41}))
        self.assertIsNone(queue.attempt_preflight_error(ledger(), {"attempt": 21}))

    def test_attempt_cannot_skip_duplicate_or_be_bool(self):
        s = ledger(through=23)
        for invalid in (True, False, 22, 23, 25, "24", None):
            with self.subTest(invalid=invalid):
                self.assertIsNotNone(queue.attempt_preflight_error(s, {"attempt": invalid}))
        self.assertIsNotNone(queue.attempt_preflight_error(ledger(through=24, unfinished=24), {"attempt": 25}))

    def test_limit_kept_for_non_base_and_4k(self):
        for iid, kind in ((ASSET, "scene"), (P, "4k"), ("DS20261123-06-P08", "comic")):
            with self.subTest(iid=iid, kind=kind):
                s = ledger(iid, kind=kind)
                self.assertNotIn("historical_limit_only", s)
                self.assertTrue(queue.budget_blocks_attempt(s))
                self.assertIsNotNone(queue.attempt_preflight_error(s, {"attempt": 21}))

    def test_authorized_two_batches_exceed_past_limits_without_skipping_or_duplicating(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / UNLIMITED_IMAGE_POLICY
            path.parent.mkdir(parents=True)
            policy = {"authorization_status": "user_confirmed", "authorized_at": "2026-12-12T13:00:00+08:00",
                      "evidence": "authorization.md", "request_limit": None, "repair_round_limit": None,
                      "cycles": {cycle: sorted(stories) for cycle, stories in UNLIMITED_IMAGE_CYCLES.items()}}
            path.write_text(json.dumps(policy))
            for iid, kind in ((ASSET, "reference"), ("DS20261211-03-P04", "comic"),
                              ("DS20261211-02-PROP-SOUP-TRAYS", "reference")):
                with self.subTest(iid=iid):
                    s = ledger(iid, kind=kind, through=24, failed=21, root=root)
                    self.assertEqual((s["used"], s["limit"]), (24, 20))
                    self.assertIsNone(queue.attempt_preflight_error(s, {"attempt": 25}))
                    self.assertIsNotNone(queue.attempt_preflight_error(s, {"attempt": 24}))
                    active = ledger(iid, kind=kind, through=25, unfinished=25, root=root)
                    self.assertIsNotNone(queue.attempt_preflight_error(active, {"attempt": 26}))

            for iid, kind in (("DS20261127-01-P01", "comic"), ("DS20261211-04-P01", "comic"),
                              ("DS20261126-06-P08-4K", "4k")):
                with self.subTest(iid=iid):
                    self.assertTrue(queue.budget_blocks_attempt(ledger(iid, kind=kind, root=root)))
            policy["cycles"]["WEIYANG-20261211"].append("DS20261211-04")
            path.write_text(json.dumps(policy))
            self.assertTrue(queue.budget_blocks_attempt(ledger(ASSET, kind="reference", root=root)))

    def test_queue_respects_gates_not_total_and_dispatches_when_ready(self):
        scope = isolated_queue(P, ledger())
        self.assertEqual(scope["pages"][0]["action"], "prepare_batch_preflight")
        self.assertEqual(queue.dispatch_plan([scope])["scopes"][0]["batch_preflight"][0]["image_id"], P)
        outside = isolated_queue(ASSET, ledger(ASSET))
        self.assertEqual(outside["pages"][0]["action"], "record_exhausted_budget")
        pending = isolated_queue(P, ledger(unfinished=20))
        self.assertEqual(pending["pages"][0]["action"], "reconcile_inflight")
        self.assertFalse(queue.dispatch_plan([pending])["scopes"])
        actual = [{"attempt": 20, "batch_round_id": ROUND}]
        self.assertEqual(isolated_queue(P, ledger(), actual)["pages"][0]["action"], "reconcile_actual_call")

    def test_repository_batch_preflight_still_runs_actual_check_entries(self):
        candidates = {"work_order": ORDER, "round_id": ROUND,
                      "pages": [{"image": P, "request": PATH}]}
        request = {"target_id": P, "budget_id": P, "work_order_id": ORDER, "batch_round_id": ROUND,
                   "review_batch_id": BATCH, "review_round": 1, "review_evidence": "independent.json",
                   "dependencies_repairing": [], "ordered_references": [{"index": 1, "path": REF, "git_blob": D}],
                   "image_version": "v021", "prompt_sha256": SHA256, "attempt": 21}

        def probe(request, cap, prompt_ok=True, work_order=ORDER):
            receipt = {"checks": []}
            formal = isolated_queue(P, cap)

            def get_work_queue(work, order, rid, receipt):
                receipt["checks"].append({"result": formal})
                return formal

            def gates(work, tip, base, checks, evidence, local):
                gate = checks[0]
                evidence.append({"exit_code": 1 if gate["gate"] == "prompt-plan" and not prompt_ok else 0})
                if gate["gate"] == "prompt-plan" and not prompt_ok:
                    raise ValueError("prompt-plan 未通过")

            with (patch.object(runner, "read_work_queue", side_effect=get_work_queue),
                  patch.object(runner, "gate_command"),
                  patch.object(runner, "tree_entry", return_value=D),
                  patch.object(runner, "bounded_blob", return_value=json.dumps(request).encode()),
                  patch.object(runner, "run_checks", side_effect=gates) as checks):
                runner.batch_preflight(Path("."), D, {**candidates, "work_order": work_order}, receipt, [])
            return receipt, [call.args[3][0] for call in checks.call_args_list]

        good, checks = probe(request, ledger())
        self.assertEqual((good["status"], good["pages"][0]["attempt"]), ("passed", 21))
        self.assertEqual([q["gate"] for q in checks], ["batch", "prompt-plan"])
        bad, checks = probe(request, ledger(), prompt_ok=False)
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(bad["pages"][0]["error"], "prompt-plan 未通过")
        fenced, checks = probe(dict(request, attempt=22), ledger())
        self.assertEqual(fenced["status"], "failed")
        self.assertEqual([q["gate"] for q in checks], ["batch"])

        original = dict(request, work_order_id=None)
        good, checks = probe(original, ledger(), work_order=None)
        self.assertEqual(good["status"], "passed")
        self.assertNotIn("work_order", checks[0])
        wrong_slot, checks = probe(dict(original, repair_candidate_slot=1), ledger(), work_order=None)
        self.assertEqual(wrong_slot["status"], "failed")
        self.assertIn("待办的候选序号", wrong_slot["pages"][0]["error"])
        self.assertEqual([q["gate"] for q in checks], ["batch"])


if __name__ == "__main__":
    unittest.main()
