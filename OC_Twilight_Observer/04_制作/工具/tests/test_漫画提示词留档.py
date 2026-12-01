from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from 漫画生产清单 import main, staged_gate
from 漫画提示词留档 import FACT_NAME, MANIFEST_PATH, prompt_archive_gate


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class PromptArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "work"
        self.root.mkdir()
        self.git("init", "-q", "-b", "codex/curated")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        remote = self.root.parent / "origin.git"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.story_dir = Path("OC_Twilight_Observer/02_故事/story")
        (self.root / self.story_dir).mkdir(parents=True)
        self.facts = self.root / self.story_dir / FACT_NAME
        self.facts.write_text('{"state":"failed","attempt":1}\n')
        self.image = {"image_id": "P", "story_id": "story", "dot_reviews": [], "dot_repairs": []}
        self.data = {"schema_version": 1, "stories": [{"story_id": "story", "source_story": str(self.story_dir / "DS.md")}],
                     "images": [self.image], "issues": []}
        self.manifest = self.root / MANIFEST_PATH
        self.manifest.parent.mkdir(parents=True)
        self.save()
        self.commit()
        base = self.git("rev-parse", "HEAD")
        self.data["daily_production_policy"] = {"prompt_archive": {"effective_at": self.time(0), "baseline_commit": base}}
        self.save()
        self.commit(push=True)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True, stderr=subprocess.PIPE).strip()

    def save(self):
        self.manifest.write_text(json.dumps(self.data, ensure_ascii=False))

    def commit(self, push=False):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        if push:
            self.git("push", "-q", "origin", "HEAD:refs/heads/codex/curated")
        return self.git("rev-parse", "HEAD")

    @staticmethod
    def time(number):
        return f"2020-01-01T12:{number:02d}:00+08:00"

    def write_rows(self, *rows):
        with self.facts.open("a") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def start(self, n=1, body="画出两只手。\n", kind="draft"):
        path = self.story_dir / f"P-{n}.txt"
        (self.root / path).write_text(body)
        return {"task_id": "story", "target_id": "P", "budget_id": "P", "tool": "fixture-image-tool",
                "started_at": self.time(n * 4), "state": "started", "attempt": n, "image_version": f"v{n}",
                "prompt_path": str(path), "prompt_sha256": digest(body), "prompt_use": kind}

    def end(self, start, success=True):
        return dict(start, state="completed" if success else "failed", completed_at=self.time(start["attempt"] * 4 + 1),
                    tool_receipt="fixture-tool-receipt", output_path_or_error="private/P.png" if success else "fixture tool error",
                    sha256=digest(start["image_version"]) if success else None)

    def review(self, n, issue, *, issue_results=None):
        r = {"batch_id": "B", "round": n, "image_version": f"v{n}", "image_sha256": digest(f"v{n}"),
             "opened_image": True, "reviewed_at": self.time(n * 4 + 2), "evidence": f"real-read-fixture-{n}",
             "outcome": "fail" if issue else "pass", "issue_ids": [issue] if issue else []}
        if issue:
            self.data["issues"].append({"issue_id": issue, "prompt_problem_key": "P1-left-hand-contact", "image_ids": ["P"],
                                        "location": "P1 左手旁", "detail": "掌根挡住插口"})
        if issue_results is not None:
            r["prompt_issue_results"] = issue_results
        self.image["dot_reviews"].append(r)
        self.save()
        return r

    def repair(self, n, previous, issue, old, new):
        row = self.start(n, new, "repair")
        row["prompt_change"] = {"input_version": previous["image_version"], "input_sha256": digest(previous["image_version"]),
            "previous_prompt_path": previous["prompt_path"], "previous_prompt_sha256": previous["prompt_sha256"],
            "edits": [{"issue_id": issue, "before": old, "after": new, "reason": "拳头遮住接点，须让手掌与接点同时可见。"}]}
        return row

    def record_fix(self, row):
        change = row["prompt_change"]
        self.image["dot_repairs"].append({"action": "repaired", "target": "image", "round": row["attempt"] - 1,
            "batch_id": "B", "started_at": row["started_at"], "prompt_path": row["prompt_path"],
            "input_sha256": change["input_sha256"], "input_version": change["input_version"],
            "output_sha256": digest(row["image_version"]), "output_version": row["image_version"],
            "addressed_issue_ids": [e["issue_id"] for e in change["edits"]]})
        self.save()

    def audit(self, **kwargs):
        return prompt_archive_gate(self.root, self.data, **kwargs)

    def test_old_data_and_empty_new_scope(self):
        errors, report = self.audit()
        self.assertEqual((errors, report["prompt_attempt_count"]), ([], 0))
        self.assertTrue(self.audit(image_id="P", started_at=self.time(4))[0])

    def test_repair_can_use_legacy_completed_output_without_rewriting_its_ledger(self):
        before, after = "只画开关。", "保留开关，玻璃里看见对墙的窗。"
        previous = self.start(1, before)
        old_start = dict(previous, budget_id="story")
        old_end = self.end(old_start)
        for field in ("target_id", "started_at", "prompt_path", "prompt_sha256"):
            del old_end[field]
        self.write_rows(old_start, old_end)
        original = self.facts.read_bytes()
        baseline = self.commit()
        self.data["daily_production_policy"]["prompt_archive"].update(
            baseline_commit=baseline, effective_at=self.time(7))
        self.review(1, "issue-1")
        self.commit(push=True)

        proposal = self.repair(2, previous, "issue-1", before, after)
        self.assertEqual(self.audit(view="work", image_id="P", candidate=proposal)[0], [])
        proposal["prompt_change"]["input_sha256"] = digest("wrong output")
        self.assertTrue(self.audit(view="work", image_id="P", candidate=proposal)[0])
        self.assertEqual(self.facts.read_bytes(), original)

    def test_new_presentation_redraw_requires_real_first_review_without_in_batch_fix(self):
        old, new = "画出被手挡住的接口。", "把手移到接口下部，留开视线。"
        previous = self.start(1, old)
        self.write_rows(previous, self.end(previous))
        self.review(1, "issue-1")
        redraw = self.repair(2, previous, "issue-1", old, new)
        redraw.update(execution="next_day_presentation_redraw", source_description="new-description",
                      review_batch_id="new-batch")
        outcome = self.end(redraw)
        self.write_rows(redraw, outcome)
        self.image["review_batch"] = {"batch_id": "new-batch", "description_source_revision": "new-description",
                                      "start_image_version": "v2", "start_image_sha256": digest("v2")}
        self.image["presentation_iteration"] = {"source_revision_before": "old-description",
                                                 "source_revision_after": "new-description", "iterated_by": "main",
                                                 "abandoned_batch_id": "B", "abandoned_at": self.time(6),
                                                 "iterated_at": self.time(7), "issue_ids": ["issue-1"]}
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])
        review = self.review(2, None)
        review.update(batch_id="new-batch", round=1, review_scope="full_image",
                      reviewer_role="independent_reviewer", observations=["whole-page observations"],
                      checked_categories=["identity_outfit", "anatomy_position", "exact_text", "balloons_reading",
                                          "continuity_regression"], opened_at=self.time(9))
        self.save()
        self.assertEqual(self.audit(view="work", image_id="P", require_review=True)[0], [])
        review["image_sha256"] = digest("stale bytes")
        self.save()
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])
        review["image_sha256"] = digest("v2")
        review["opened_at"] = self.time(8)
        self.save()
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])

    def test_recovered_historical_fix_remains_logged_without_current_round_reread(self):
        old, new = "画出开关和手。", "改为手指停在开关上。"
        first = self.start(1, old)
        self.write_rows(first, self.end(first))
        self.review(1, "issue-1")
        fix_call = self.repair(2, first, "issue-1", old, new)
        self.write_rows(fix_call, self.end(fix_call))
        self.record_fix(fix_call)
        fix = self.image["dot_repairs"][0]
        known = {("P", fix_call["started_at"]): dict(fix)}
        self.assertTrue(self.audit(view="work", require_review=True)[0])
        errors, result = self.audit(view="work", require_review=True, historical_repairs=known)
        self.assertEqual(errors, [])
        self.assertEqual(result["prompt_attempts"][-1]["repair"]["edits"][0]["rereview"]["result"], "pending")
        fix["evidence"] = "changed from historical snapshot"
        self.save()
        self.assertTrue(self.audit(view="work", require_review=True, historical_repairs=known)[0])

    def test_local_unpublished_then_remote_inflight_failed_and_4k(self):
        row = self.start(kind="reference")
        self.write_rows(row)
        self.git("add", "-A")
        self.assertEqual(self.audit(view="staged")[0], [])
        self.assertTrue(self.audit(image_id="P", started_at=row["started_at"])[0])
        first = self.commit(push=True)
        errors, report = self.audit(image_id="P", started_at=row["started_at"])
        self.assertEqual(errors, [])
        self.assertEqual(report["prompt_attempts"][0]["prompt_commit"], first)
        self.assertEqual(report["prompt_attempts"][0]["state"], "started")
        self.write_rows(self.end(row, False))
        self.assertTrue(self.audit()[0])
        self.commit(push=True)
        four_k = self.start(2, "完整的 4K 提示词\n", "4k")
        self.write_rows(four_k, self.end(four_k))
        second = self.commit(push=True)
        errors, report = self.audit()
        self.assertEqual(errors, [])
        self.assertEqual([(r["state"], r["prompt_commit"]) for r in report["prompt_attempts"]],
                         [("failed", first), ("completed", second)])

    def test_missing_changed_blob_staged_bytes_and_external_local_facts(self):
        row = self.start()
        self.write_rows(row)
        self.git("add", str(self.facts))
        self.assertTrue(self.audit(view="staged")[0])
        self.git("add", row["prompt_path"])
        (self.root / row["prompt_path"]).write_text("未暂存的另一份提示词")
        self.assertEqual(self.audit(view="staged")[0], [])
        self.assertTrue(self.audit(view="work")[0])
        (self.root / row["prompt_path"]).write_text("画出两只手。\n")
        self.commit(push=True)
        extra = self.root.parent / "private.jsonl"
        extra.write_text(json.dumps(self.end(row, False)) + "\n")
        self.assertTrue(self.audit(local_facts=[extra])[0])
        (self.root / row["prompt_path"]).write_text("这与首次发布的原文不同")
        self.commit(push=True)
        self.assertTrue(self.audit()[0])

    def test_cutover_recovers_exact_input_without_rewriting_or_repeating_call(self):
        actual = "画出手和插口。"
        new = self.start(2, actual + "\n", "repair")
        old = self.end(new)
        for row in (new, old):
            for key in ("image_version", "prompt_sha256", "prompt_use"):
                del row[key]
        self.write_rows(new, old)
        before = self.git("rev-parse", "HEAD")
        self.git("add", "-A")
        stamp = self.time(11)
        subprocess.check_call(["git", "commit", "-qm", "旧会话尾批"], cwd=self.root,
                              env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
        started = self.git("rev-parse", "HEAD")
        original_facts = self.facts.read_bytes()

        receipt_path = str(self.story_dir / "receipt.json")
        (self.root / receipt_path).write_text(json.dumps({"started": new, "result": old}))
        prompt_path = str(self.story_dir / "exact.txt")
        (self.root / prompt_path).write_text(actual)
        evidence_path = str(self.story_dir / "cutover.json")
        (self.root / evidence_path).write_text(json.dumps({
            "policy_effective_at": self.time(0), "first_observed_new_prompt": self.time(12),
            "publication_with_multiple_started": started, "raw_results_after_cutoff": [{
                "id": "P", "started": new["started_at"], "completed": old["completed_at"],
                "original_start_commit": started, "attempt": 2, "sha": old["sha256"],
                "prompt": [new["prompt_path"], None], "receipt": [receipt_path, None],
                "exact_prompt_sidecar": prompt_path, "actual_prompt_sha256": digest(actual),
                "actual_prompt_utf8_bytes": len(actual.encode()), "published_prompt_has_extra_final_lf": True,
            }]}))
        exact = self.commit()
        policy = self.data["daily_production_policy"]["prompt_archive"]
        policy.update(cutover_evidence_path=evidence_path, cutover_evidence_commit=exact)
        self.image["dot_repairs"].append({
            "action": "repaired", "target": "image", "round": 1, "batch_id": "B",
            "input_version": "v1", "input_sha256": digest("v1"), "output_version": "v2",
            "output_sha256": old["sha256"], "prompt_path": new["prompt_path"],
            "tool_receipt": receipt_path, "started_at": new["started_at"],
            "completed_at": old["completed_at"], "addressed_issue_ids": ["I1"],
        })
        self.save()
        self.git("add", "-A")
        self.assertEqual(self.audit(view="staged")[0], [])
        self.commit(push=True)
        self.assertEqual(self.facts.read_bytes(), original_facts)
        self.assertEqual(self.git("rev-parse", started + "^"), before)
        errors, report = self.audit()
        self.assertEqual(errors, [])
        archived = report["prompt_attempts"][0]
        self.assertEqual((archived["original_started_commit"], archived["prompt_commit"],
                          archived["publication_status"]), (started, exact, "recovered_late"))
        self.assertTrue(any("复审" in error for error in self.audit(require_review=True)[0]))
        (self.root / prompt_path).write_text(actual + "\n")
        self.commit(push=True)
        self.assertTrue(self.audit()[0])

    def test_separate_publication_for_each_started(self):
        self.write_rows(self.start(), self.start(2))
        self.git("add", "-A")
        self.assertTrue(any("同一提交" in x for x in self.audit(view="staged")[0]))
        self.commit(push=True)
        self.assertTrue(any("同一提交" in x for x in self.audit()[0]))

    def test_issue_reappears_on_second_version_and_actual_rereview(self):
        old = "画出两只手。"
        new = "左掌心朝上，右手指向接点。"
        final = "改用侧面中景，左手托住插头，接点在两手之间可见。"
        one = self.start(1, old)
        self.write_rows(one, self.end(one))
        self.review(1, "issue-1")
        self.commit(push=True)
        two = self.repair(2, one, "issue-1", old, new)
        two["prompt_change"]["edits"][0]["before"] = "旧词里没有这一句"
        self.assertTrue(self.audit(view="work", image_id="P", candidate=two)[0])
        two["prompt_change"]["edits"][0]["before"] = old
        self.assertEqual(self.audit(view="work", image_id="P", candidate=two)[0], [])
        self.write_rows(two, self.end(two))
        self.record_fix(two)
        self.commit(push=True)
        self.assertEqual(self.audit()[0], [])
        self.assertTrue(self.audit(require_review=True)[0])
        self.review(2, "issue-2", issue_results={"issue-1": {"result": "still_present", "location": "P1 插头左侧",
                                                            "observation": "接点仍被掌根盖住。"}})
        self.commit(push=True)
        three = self.repair(3, two, "issue-2", new, final)
        self.assertTrue(any("两版图" in e for e in self.audit(view="work", image_id="P", candidate=three)[0]))
        three["prompt_change"]["edits"][0]["changed_approach"] = "俯拍换为侧面中景，两手分在插头两端。"
        self.assertEqual(self.audit(view="work", image_id="P", candidate=three)[0], [])
        self.write_rows(three, self.end(three))
        self.record_fix(three)
        self.review(3, None)
        self.commit(push=True)
        self.assertTrue(self.audit(require_review=True)[0])
        self.image["dot_reviews"][-1]["prompt_issue_results"] = {
            "issue-2": {"result": "resolved", "location": "P1 插头两侧", "observation": "侧面可见金属头与两指间隙。"}}
        self.save()
        self.commit(push=True)
        errors, report = self.audit(require_review=True, image_id="P", started_at=three["started_at"])
        self.assertEqual(errors, [])
        receipt = report["prompt_attempts"][0]
        self.assertEqual(receipt["prompt_commit"], self.git("rev-parse", "HEAD~1"))
        self.assertEqual(receipt["repair"]["rereview_evidence"], "real-read-fixture-3")
        item = receipt["repair"]["edits"][0]
        self.assertEqual((item["before"], item["after"], item["problem"], item["rereview"]["result"]),
                         (new, final, "掌根挡住插口", "resolved"))
        self.image["dot_reviews"][-1]["prompt_issue_results"]["issue-2"]["result"] = "uncertain"
        self.save()
        self.commit(push=True)
        self.assertTrue(self.audit()[0])

    def test_historical_prompt_recovered_from_real_private_source(self):
        row = self.start(kind="draft")
        row["started_at"] = "2019-12-31T12:00:00+08:00"
        end = self.end(row)
        end.update(completed_at="2019-12-31T12:10:00+08:00", prompt_path="/private/first.txt")
        row["prompt_path"] = end["prompt_path"]
        self.write_rows(row, end)
        self.review(1, "issue-1")
        self.commit(push=True)
        new = self.repair(2, row, "issue-1", "画出两只手。", "换侧面手部近景。")
        new["prompt_change"].update(previous_prompt_path=str(self.story_dir / "P-1.txt"),
                                    previous_prompt_source="/private/first.txt")
        self.assertEqual(self.audit(view="work", image_id="P", candidate=new)[0], [])
        new["prompt_change"]["previous_prompt_source"] = "/private/unrelated.txt"
        self.assertTrue(self.audit(view="work", image_id="P", candidate=new)[0])

    def test_new_current_pixels_with_no_call_and_completed_repair_without_receipt(self):
        self.image["identity"] = {"sha256": digest("v1")}
        self.save()
        self.git("add", str(self.manifest))
        self.assertTrue(any("真实调用输出" in e for e in self.audit(view="staged")[0]))
        first = self.start()
        self.write_rows(first, self.end(first))
        self.review(1, "issue-1")
        self.commit(push=True)
        next_row = self.repair(2, first, "issue-1", "画出两只手。", "改用侧面中景。")
        self.write_rows(next_row, self.end(next_row))
        self.commit(push=True)
        self.assertTrue(any("缺少逐图返修回执" in e for e in self.audit(require_review=True)[0]))

    def test_shared_problem_clause_across_pages_triggers_new_approach(self):
        one = self.start()
        self.write_rows(one, self.end(one))
        first = self.review(1, "left-hand")
        second = dict(first, issue_ids=["same-clause"], image_sha256=digest("another page"), evidence="page-Q-read")
        self.data["images"].append({"image_id": "Q", "story_id": "story", "dot_reviews": [second]})
        self.data["issues"][0]["shared_prompt_key"] = "双手插头构图"
        self.data["issues"].append(dict(self.data["issues"][0], issue_id="same-clause", image_ids=["Q"]))
        self.save()
        self.commit(push=True)
        repair = self.repair(2, one, "left-hand", "画出两只手。", "侧面分开两手，露出接点。")
        self.assertTrue(any("两版图" in e for e in self.audit(view="work", image_id="P", candidate=repair)[0]))
        repair["prompt_change"]["edits"][0]["changed_approach"] = "换侧面并分开两手。"
        self.assertEqual(self.audit(view="work", image_id="P", candidate=repair)[0], [])

    def test_stale_manifest_cannot_erase_new_release_baseline(self):
        del self.data["daily_production_policy"]["prompt_archive"]
        self.save()
        self.git("add", str(self.manifest))
        self.assertTrue(any("提示词基线" in error for error in staged_gate(self.data, self.root)))

    def stage_work_order(self):
        self.data["images"].extend({"image_id": i, "story_id": "story", "dot_reviews": [], "dot_repairs": []}
                                   for i in ("Q", "outside"))
        wf = {"cycle_id": "ten", "planned_image_ids": ["P", "Q", "outside"],
              "rounds": [{"round_id": "open-parent", "members": {}}]}
        self.data["schedule"] = {"dot": {"batch_workflow": wf}}
        self.data["daily_production_policy"]["active_cycle_id"] = "ten"
        self.write_rows({"target_id": "outside", "budget_id": "outside", "attempt": 1,
                         "state": "started", "started_at": self.time(1), "tool": "fixture"})
        self.save()
        self.commit()
        order = {"work_order_id": "reader", "cycle_id": "ten", "source_record": "order.json",
                 "parent_round_id": "open-parent", "image_ids": ["P", "Q"], "rounds": []}
        (self.root / "order.json").write_text(json.dumps({"work_order_id": "reader", "jobs": [{"image_id": i} for i in ("P", "Q")]}))
        wf["incremental_work_orders"] = [order]
        for image in self.data["images"][:2]:
            iid = image["image_id"]
            image["review_batch"] = {"work_order_id": "reader", "batch_id": "reader/" + iid, "budget_id": iid,
                "presentation_id": iid, "policy_version": "reader-impact-v1", "prior_actual_generation_rounds_in_same_presentation": 0,
                "maximum_total_actual_generation_rounds": 5}
        self.save()
        self.git("add", "order.json", str(self.manifest))
        return wf

    def staged_cli(self, *extra):
        with patch("漫画生产清单.ROOT", self.root), redirect_stdout(StringIO()) as output:
            code = main(["--manifest", str(self.manifest), "--gate", "staged", *extra])
        return code, json.loads(output.getvalue())

    def test_staged_cli_checks_whole_work_order_and_preserves_unscoped_history_errors(self):
        self.stage_work_order()
        self.assertTrue(self.staged_cli()[0])
        code, result = self.staged_cli("--work-order", "reader")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["archive_image_ids"], ["P", "Q"])
        self.write_rows({"target_id": "Q", "budget_id": "Q", "attempt": 1, "state": "started",
                         "started_at": self.time(2), "tool": "fixture"})
        self.git("add", str(self.facts))
        code, result = self.staged_cli("--work-order", "reader", "--image", "P", "--story", "elsewhere")
        self.assertEqual(code, 1)
        self.assertTrue(any(e.startswith("Q ") for e in result["errors"]))
        self.assertFalse(any(e.startswith("outside ") for e in result["errors"]))

    def test_staged_cli_scoped_archive_refuses_external_ledger_and_parent_changes(self):
        wf = self.stage_work_order()
        self.write_rows({"target_id": "outside", "budget_id": "outside", "attempt": 2, "state": "failed"})
        self.git("add", str(self.facts))
        code, result = self.staged_cli("--work-order", "reader")
        self.assertEqual(code, 1)
        self.assertTrue(any("工单以外图位的调用事实" in e for e in result["errors"]))
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "--", str(self.facts))
        wf["rounds"][0]["state"] = "other wave advanced"
        self.save()
        self.git("add", str(self.manifest))
        code, result = self.staged_cli("--work-order", "reader")
        self.assertEqual(code, 1)
        self.assertTrue(any("主批计划或轮次" in e for e in result["errors"]))
        wf["rounds"][0].pop("state")
        self.data["images"][2]["version"] = "unrelated-version"
        self.save()
        self.git("add", str(self.manifest))
        self.assertTrue(any(e.startswith("outside:") for e in self.staged_cli("--work-order", "reader")[1]["errors"]))

    def test_null_plan_cannot_pass_as_empty_remote_archive(self):
        candidate = self.root / "request.json"
        candidate.write_text("null")
        with redirect_stdout(StringIO()) as output:
            status = main(["--manifest", str(self.manifest), "--gate", "prompt-plan", "--request", str(candidate), "--image", "P"])
        self.assertEqual(status, 1)
        self.assertIn("拟发请求须为 JSON 对象", output.getvalue())

    def test_failure_for_new_request_without_timestamp_and_for_rewritten_history(self):
        row = self.start()
        del row["started_at"]
        self.write_rows(row)
        self.git("add", "-A")
        self.assertTrue(self.audit(view="staged")[0])
        self.facts.write_text("")
        self.git("add", str(self.facts))
        self.assertTrue(any("删除或改写" in e for e in self.audit(view="staged")[0]))


if __name__ == "__main__":
    unittest.main()
