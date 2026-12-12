import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 漫画生产清单 as gate
import Dot本轮待办 as planner
import test_漫画生产清单 as fixtures


class IndependentInitialTests(unittest.TestCase):
    def setUp(self):
        self.old = fixtures.GateTests()
        self.old.setUp()
        self.addCleanup(self.old.doCleanups)
        self.root, self.data = self.old.root, self.old.data
        workflow, _, self.records = self.old.incremental_pair()
        self.baseline = self.run_gate("plan", oid="reader")
        self.cycle = "WEIYANG-20261211"
        self.source = "OC_Twilight_Observer/04_制作/每日故事任务/2026-12-11.json"
        self.order = {"work_order_id": self.cycle, "cycle_id": self.cycle, "source_record": self.source,
                      "independent_initial": True, "image_ids": [], "rounds": []}
        workflow["incremental_work_orders"].append(self.order)
        handoff = {"one_time_user_approved_early_handoff": True, "cycle_id": self.cycle, "stories": []}
        self.images, self.refs, self.pages = {}, [], []
        for index, (pages, refs) in enumerate(((3, 3), (3, 2), (4, 5)), 1):
            sid = f"DS20261211-{index:02d}"
            handoff["stories"].append({"story_id": sid})
            pids = [f"{sid}-P{n+1:02d}" for n in range(pages)]
            rids = [f"{sid}-REF{n+1}" for n in range(refs)]
            self.refs.extend(rids)
            self.pages.extend(pids)
            self.data["stories"].append({"story_id": sid, "cycle_id": self.cycle, "handoff_ready": True,
                "handoff_source": self.source, "base_image_ids": pids, "reference_image_ids": rids,
                "native_request_fact_source": "facts.jsonl"})
            for iid in pids + rids:
                image = {"image_id": iid, "story_id": sid, "kind": "comic" if iid in pids else "reference",
                         "state": "awaiting_assets_and_new_render", "review_batch": None, "release_eligible": False,
                         "dot_reviews": [], "dot_repairs": []}
                self.images[iid] = image
                self.data["images"].append(image)
                self.order["image_ids"].append(iid)
        source = self.root / self.source
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps(handoff))

    def run_gate(self, step, oid="WEIYANG-20261211"):
        return gate.batch_gate(self.data, step, root=self.root, work_order=oid)

    def generate(self, ids):
        for iid in ids:
            image = self.images[iid]
            batch = copy.deepcopy(self.old.image["review_batch"])
            batch.update(work_order_id=self.cycle, budget_id=iid, presentation_id=iid, batch_id=iid)
            image.update(version=batch["start_image_version"], identity={"sha256": batch["start_image_sha256"]},
                         review_batch=batch)
            event = {"target_id": iid, "budget_id": iid, "attempt": 1, "state": "started",
                     "image_version": image["version"], "started_at": "2026-11-28T09:00:00+08:00",
                     "prompt_use": "reference" if iid in self.refs else "draft"}
            with (self.root / "facts.jsonl").open("a") as stream:
                print(json.dumps(event), file=stream)
                print(json.dumps(dict(event, state="completed", completed_at="2026-11-28T09:04:00+08:00",
                                      sha256=image["identity"]["sha256"], tool_receipt=iid)), file=stream)

    def open_wave(self, rid):
        errors, plan = self.run_gate("plan")
        self.assertFalse(errors)
        wave = {"round_id": rid, "opened_at": "2026-11-28T09:05:00+08:00", "members": plan["suggested_members"]}
        self.order["rounds"].append(wave)
        return wave

    def test_wake_dispatches_whole_reference_batch_and_only_missing_calls_on_restart(self):
        items = {iid: {"version": "v001", "prompt_path": iid + ".txt", "prompt_sha256": "a" * 64}
                 for iid in self.images}
        (self.root / "plan.json").write_text(json.dumps({"items": items}))
        for story in self.data["stories"]:
            if story.get("cycle_id") == self.cycle:
                story["initial_draft_plan"] = "plan.json"
        for image in self.images.values():
            image["native_budget_source"] = "budget.json"
        (self.root / "budget.json").write_text(json.dumps({
            "request_fact_source": "facts.jsonl",
            "images": {i: {"historical_started_count": 0, "budget_id": i,
                           "total_authorized_requests": 20} for i in items}}))
        (self.root / "facts.jsonl").write_text("")

        def dispatch(facts):
            q = planner.queue(self.data, self.root, work_order=self.cycle, local_facts=facts)
            self.assertEqual((q["cycle_id"], q["initial_phase"], q["stage"]), (self.cycle, "reference", "initial"))
            self.assertFalse(q["send_authorized"])
            group, = planner.dispatch_plan([q])["scopes"]
            self.assertFalse(group["parallel_review"])
            return [r["image_id"] for r in group["initial_preflight"]], q["pages"]

        self.assertEqual(dispatch([])[0], self.refs)
        start = {"attempt": 1, "state": "started", "budget_id": self.refs[0], "target_id": self.refs[0]}
        other = dict(start, budget_id=self.refs[1], target_id=self.refs[1])
        facts = [start, other, dict(other, state="completed", image_version="v001", sha256="b"*64)]
        ids, rows = dispatch(facts)
        self.assertEqual(ids, self.refs[2:])
        self.assertEqual([r["action"] for r in rows[:2]], ["reconcile_inflight", "reconcile_actual_call"])
        self.assertEqual(dispatch(facts)[0], ids)

        def collect(local):
            q = planner.queue(self.data, self.root, work_order=self.cycle, local_facts=local)
            return planner.dispatch_plan([q])["scopes"]

        finished = []
        for iid in self.refs:
            call = dict(start, budget_id=iid, target_id=iid)
            finished.extend([call, dict(call, state="completed", image_version="v001", sha256="b"*64)])
        self.assertEqual(collect(finished[:-1]), [])  # 末张在途
        self.assertEqual(collect(finished[:-1] + [dict(finished[-1], state="failed")]), [])
        self.assertEqual(collect(finished + [dict(finished[-1], sha256="a"*64)]), [])
        group, = collect(finished)
        self.assertFalse(group["initial_preflight"] or group["parallel_review"])
        self.assertEqual([r["image_id"] for r in group["collect_initial_outputs"]], self.refs)
        self.assertEqual(group["collect_initial_outputs"][0]["sha256"], "b"*64)
        self.assertEqual(collect(finished), [group])
        self.generate(self.refs[1:])
        self.assertFalse(self.run_gate("plan")[1]["suggested_members"])

    def test_pending_is_not_a_review_and_does_not_change_active_cycle(self):
        self.generate(self.refs[:-1])
        errors, plan = self.run_gate("plan")
        self.assertFalse(errors)
        self.assertEqual(plan["pending_initial_image_ids"], self.refs[-1:])
        self.assertEqual(plan["suggested_members"], {})
        self.assertTrue(self.run_gate("review")[0])
        self.assertEqual(self.run_gate("plan", oid="reader"), self.baseline)
        self.assertEqual(self.data["daily_production_policy"]["active_cycle_id"], "ten")

    def test_handoff_scope_and_real_receipts_are_required(self):
        self.order["image_ids"].remove(self.pages[-1])
        self.assertTrue(self.run_gate("plan")[0])
        self.order["image_ids"].append(self.pages[-1])
        self.generate(self.refs)
        (self.root / "facts.jsonl").write_text("")
        self.assertTrue(self.run_gate("plan")[0])
        (self.root / self.source).write_text("{}")
        self.assertIn("独立工单", str(self.run_gate("plan")[0]))

    def test_staged_first_original_requires_own_start_and_no_invented_repair(self):
        iid = self.refs[0]
        self.generate([iid])
        image = self.images[iid]
        story = next(s for s in self.data["stories"] if s["story_id"] == image["story_id"])
        base = "OC_Twilight_Observer/02_故事/fixture"
        story["source_story"] = base + "/正文.md"
        version = image["version"]
        path = f"{base}/制作素材/工作原图_待审/{iid}_{version}_模型原图.png"
        raw = b"\x89PNG\r\n\x1a\nfixture"
        identity = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "git_blob": "1" * 40}
        image["review_batch"]["start_image_sha256"] = identity["sha256"]
        image["work_order_candidate"] = {**identity, "version": version, "evidence": "proof.json", "release_eligible": False}
        start, end = [json.loads(line) for line in (self.root / "facts.jsonl").read_text().splitlines()]
        start.update(tool="OpenAI built-in imagegen")
        end.update(**identity, tool=start["tool"], has_image=True, tool_receipt="proof.json")
        staged = {path: raw, "proof.json": json.dumps({"tool_return": end}).encode()}

        def checkout(command, **kwargs):
            return identity["git_blob"] if command[1] == "rev-parse" else staged[command[-1][1:]]

        with patch.object(gate.subprocess, "check_output", side_effect=checkout):
            for rows, expected in (([start, end], {path: iid}), ([end], {})):
                staged["facts.jsonl"] = "\n".join(map(json.dumps, rows)).encode()
                owners, errors = gate.staged_working_originals(self.data, self.root, {path}, {self.cycle: self.order})
                self.assertEqual(owners, expected, errors)
                self.assertEqual(bool(errors), not expected)

    def test_complete_group_before_review_and_no_early_repair(self):
        self.generate(self.refs)
        wave = self.open_wave("reader-1")
        self.assertEqual(set(wave["members"]), set(self.refs))
        self.assertFalse(self.run_gate("review")[0])
        wave["opened_at"] = "2026-11-28T09:03:00+08:00"
        self.assertIn("最后一张", str(self.run_gate("review")[0]))
        wave["opened_at"] = "2026-11-28T09:05:00+08:00"
        for iid in self.refs:
            self.assertTrue(self.run_gate("repair")[0])
            read = copy.deepcopy(self.records["page"][0][0])
            read.update(batch_id=iid, evidence=f"receipt-{iid}")
            self.images[iid]["dot_reviews"].append(read)
        errors, result = self.run_gate("repair")
        self.assertFalse(errors, errors)
        self.assertEqual(result["repair_image_ids"], [])
        self.assertTrue(self.run_gate("rereview")[0])

    def test_private_batch_needs_committed_original_receipts_and_three_real_reads(self):
        import subprocess
        def git(*args):
            subprocess.check_call(["git", "-c", "user.name=Fixture", "-c", "user.email=test@invalid.example",
                                   *args], cwd=self.root)
        git("init", "-q")
        fresh = fixtures.GateTests()
        fresh.setUp()
        self.addCleanup(fresh.doCleanups)
        fresh.reader_impact_batch()
        proof = self.root / "OC_Twilight_Observer/04_制作/日志" / f"{self.cycle}_私档参考.json"
        proof.parent.mkdir(exist_ok=True)
        rows = []
        with (self.root / "facts.jsonl").open("w") as ledger:
            for iid in self.refs:
                row = copy.deepcopy(fresh.image)
                row.update(image_id=iid, version="v002", width=16, height=16, tool_receipt=f"{iid}.json")
                row["identity"]["git_blob"] = "e" * 40
                row["review_batch"].update(budget_id=iid, image_version="v002", start_image_version="v002")
                for n, review in enumerate(row["dot_reviews"]):
                    review.update(image_id=iid, image_version="v002", full_image_open_count=1,
                                  source_report_sha256=str(n)*64, opened_at=f"2026-11-25T08:0{n}:00+08:00",
                                  reviewed_at=f"2026-11-25T08:0{n}:20+08:00")
                row["dot_repairs"] = [self.old.no_repair(review) for review in row["dot_reviews"]]
                start = dict(target_id=iid, budget_id=iid, image_version="v002", attempt=1,
                             prompt_use="reference", tool="OpenAI built-in imagegen",
                             started_at="2026-11-25T07:00:00+08:00", state="started")
                end = dict(start, state="completed", output_git_present=False, tool_receipt=row["tool_receipt"],
                           completed_at="2026-11-25T07:01:00+08:00", output_path_or_error=f"{iid}_v002.png",
                           dimensions=[16,16], **row["identity"])
                print(json.dumps(start), file=ledger)
                print(json.dumps(end), file=ledger)
                (self.root / row["tool_receipt"]).write_text(json.dumps({"true_call_result": end}))
                rows.append(row)
        def write():
            proof.write_text(json.dumps({"cycle_id":self.cycle, "images":rows}))
        write()
        self.assertTrue(self.run_gate("plan")[0])  # 未进入 Git
        git("add", "--", "facts.jsonl", *[r["tool_receipt"] for r in rows], str(proof))
        git("commit", "-q", "-m", "fixture")
        errors, plan = self.run_gate("plan")
        self.assertFalse(errors)
        self.assertEqual(plan["initial_phase"], "draft")
        self.assertEqual(set(plan["pending_initial_image_ids"]), set(self.pages))
        self.assertFalse(any(self.images[i].get("release_eligible") for i in self.refs))
        first = rows[0]["dot_reviews"][0]
        for key, value in (("source_report_sha256", "1"*64), ("full_image_open_count", 2),
                           ("opened_at", "2026-11-25T06:00:00+08:00"), ("outcome", "fail")):
            with self.subTest(key=key), patch.dict(first, {key:value}):
                write()
                errors, _ = self.run_gate("plan")
                self.assertTrue(errors)
                self.assertNotIn("须来自当前生产提交", str(errors))
        write()
        (self.root / rows[0]["tool_receipt"]).write_text('{"true_call_result":{}}')
        self.assertIn("真实调用不一致", str(self.run_gate("plan")[0]))

    def test_qualified_unpublished_image_is_waiting_for_publication_not_a_fourth_read(self):
        self.generate(self.refs)
        wave = self.open_wave("reader-1")
        wave["closed_at"] = "2026-11-28T09:05:00+08:00"
        iid = self.refs[0]
        self.images[iid]["review_batch"]["status"] = "completed"
        self.images[iid]["main_review"] = {"evidence": "bound-review.json"}
        with patch.object(gate, "image_record_errors", return_value=[]), \
                patch.object(gate, "main_review_errors", return_value=[]):
            errors, plan = self.run_gate("plan")
            self.assertFalse(errors)
            self.assertNotIn(iid, plan["suggested_members"])
            self.assertIn(iid, plan["due_image_ids"])
            self.assertEqual(plan["suggested_blocked"][iid]["evidence"], "bound-review.json")
            self.assertEqual(plan["initial_phase"], "reference")
        self.assertIn(iid, self.run_gate("plan")[1]["suggested_members"])

    def test_only_published_references_unlock_a_separate_draft_wave(self):
        self.generate(self.refs)
        wave = self.open_wave("reader-1")
        wave["closed_at"] = "2026-11-28T09:05:00+08:00"
        for iid in self.refs:
            self.images[iid]["release_eligible"] = True
            self.images[iid]["review_batch"]["status"] = "completed"
        self.assertEqual(self.run_gate("plan")[1]["initial_phase"], "reference")
        with patch.object(gate, "published_versions", return_value=(set(self.refs), set(self.refs))):
            errors, plan = self.run_gate("plan")
            self.assertFalse(errors)
            self.assertEqual(plan["initial_phase"], "draft")
            self.assertEqual(plan["pending_initial_image_ids"], self.pages)
            self.generate(self.pages)
            wave = self.open_wave("draft-1")
            self.assertEqual(set(wave["members"]), set(self.pages))
            self.assertFalse(self.run_gate("review")[0])


if __name__ == "__main__":
    unittest.main()
