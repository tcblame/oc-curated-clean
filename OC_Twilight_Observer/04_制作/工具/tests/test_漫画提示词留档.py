from contextlib import redirect_stdout
from copy import deepcopy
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
from pinned_historical_reads import PinnedHistoricalReads
from 漫画生产清单 import FOCUSES, READER_IMPACT_POLICY, main, staged_gate
from 漫画提示词留档 import DOT_WORKFLOW_POLICY, FACT_NAME, MANIFEST_PATH, following_review, prompt_archive_gate
import 漫画提示词留档 as archive
import 漫画清单存储 as storage


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class RejectedW08TrialTests(unittest.TestCase):
    def setUp(self):
        self.image_id, self.started_at = archive.W08_REJECTED_TRIAL_KEY
        self.start = {
            "target_id": self.image_id, "started_at": self.started_at, "attempt": 15,
            "image_version": "v015", "prompt_sha256": archive.W08_REJECTED_TRIAL_PROMPT_SHA256,
            "execution": "user_authorized_two_page_trial", "prompt_use": "repair", "state": "started",
        }
        self.end = dict(self.start, state="completed", bytes=2503140, sha256=archive.W08_REJECTED_TRIAL_SHA256)

    def errors(self, *, verified=True, image=None, start=None, end=None):
        start = self.start if start is None else start
        end = self.end if end is None else end
        key = archive.occurrence_key(start)
        image = {"image_id": key[0]} if image is None else image
        return archive.check_receipts(image, {key: (start, "revision")}, {key: {"completed": end}},
                                      archive.timestamp("2026-11-01T00:00:00+08:00"), True, {}, {}, {},
                                      rejected_trial_verified=verified)

    def test_only_verified_original_trial_can_be_archived_without_review(self):
        self.assertEqual(self.errors(), [])
        self.assertTrue(self.errors(verified=False))
        for changed in ({"started_at": "2026-12-01T10:13:30+08:00"}, {"image_version": "v017"},
                        {"target_id": "DS20261126-01-P07"}, {"attempt": 16}, {"prompt_sha256": "x"}):
            with self.subTest(changed=changed):
                self.assertTrue(self.errors(start=dict(self.start, **changed), end=dict(self.end, **changed)))
        self.assertTrue(self.errors(end=dict(self.end, sha256="x")))

    def test_requires_pinned_original_bytes_and_original_rejection(self):
        pixels = b"x" * self.end["bytes"]
        sha256 = hashlib.sha256(pixels).hexdigest()
        original = {archive.W08_REJECTED_TRIAL_OUTPUT: pixels,
                    archive.W08_REJECTED_TRIAL_DECISION: "两张试修候选均不放行".encode()}

        def pinned(_ref, path):
            return original[path]

        with patch.object(archive, "W08_REJECTED_TRIAL_SHA256", sha256):
            end = dict(self.end, sha256=sha256)
            self.assertEqual(archive.archive_w08_rejected_trial(self.start, end, pinned)["status"],
                             "rejected_historical_trial")
            original[archive.W08_REJECTED_TRIAL_OUTPUT] = b"z" * self.end["bytes"]
            with self.assertRaisesRegex(ValueError, "原图与实际调用输出不符"):
                archive.archive_w08_rejected_trial(self.start, end, pinned)
            original[archive.W08_REJECTED_TRIAL_DECISION] = b"no decision"
            with self.assertRaisesRegex(ValueError, "缺少原始不放行裁决"):
                archive.archive_w08_rejected_trial(self.start, end, pinned)

    def test_rejected_trial_cannot_be_selected_as_current_or_candidate(self):
        for binding in ({"version": "v015"},
                        {"identity": {"sha256": archive.W08_REJECTED_TRIAL_SHA256}},
                        {"work_order_candidate": {"version": "v015"}},
                        {"review_batch": {"start_image_version": "v015"}},
                        {"latest_candidate_handoff": {"path": archive.W08_REJECTED_TRIAL_OUTPUT}}):
            with self.subTest(binding=binding):
                self.assertIn("不能登记为当前版本", self.errors(image={"image_id": self.image_id, **binding})[0])


class W08P07HistoricalDispositionTests(unittest.TestCase):
    def setUp(self):
        self.dispositions = {}
        self.attempts = {}
        self.states = {}
        self.image = {"image_id": archive.W08_P07, "release_eligible": False,
                      "version": "v018", "review_batch": {"start_image_version": "v018", "image_version": "v019"}}
        for attempt, case in archive.W08_P07_ARCHIVES.items():
            key = (archive.W08_P07, case["started_at"])
            self.dispositions[key] = {
                "status": "rejected_historical_trial" if attempt == 17 else "reviewed_failed_not_released",
                "attempt": attempt, "image_version": case["version"], "prompt_sha256": case["prompt_sha256"],
                "output_sha256": case["sha256"], "output_bytes": case["bytes"], "archived_output": case["version"],
                "formal_review_credit": False,
            }
            self.attempts[key] = ({"attempt": attempt, "image_version": case["version"],
                                   "prompt_sha256": case["prompt_sha256"], "prompt_use": "repair"}, "revision")
            self.states[key] = {"completed": {"sha256": case["sha256"], "bytes": case["bytes"]}}

    def errors(self, *, image=None, dispositions=None):
        return archive.check_receipts(self.image if image is None else image, self.attempts, self.states,
                                      archive.timestamp("2026-11-01T00:00:00+08:00"), True, {}, {}, {},
                                      w08_p07_dispositions=self.dispositions if dispositions is None else dispositions)

    def test_exact_dispositions_only_satisfy_historical_receipt_branch(self):
        self.assertEqual(self.errors(), [])
        self.assertEqual(len(self.errors(dispositions={})), 2)
        key = (archive.W08_P07, archive.W08_P07_ARCHIVES[18]["started_at"])
        self.attempts[key] = (dict(self.attempts[key][0], prompt_sha256="changed"), "revision")
        self.assertEqual(len(self.errors()), 1)
        self.assertIn("缺少逐图返修回执", self.errors()[0])
        del self.attempts[key]
        del self.states[key]
        future = (archive.W08_P07, "2026-12-09T11:00:00+08:00")
        self.attempts[future] = ({"attempt": 20, "image_version": "v020", "prompt_use": "repair"}, "revision")
        self.states[future] = {"completed": {"sha256": "new", "bytes": 900}}
        self.assertEqual(len(self.errors()), 1)
        self.assertIn(future[1], self.errors()[0])

    def test_v017_rejected_and_v018_failed_pixels_cannot_be_released(self):
        self.assertIn("历史 v017 已不放行", self.errors(image=dict(self.image, version="v017"))[0])
        self.assertIn("历史 v018 已不放行", self.errors(image=dict(self.image, release_eligible=True))[0])
        reidentified = {"version": "v099", "sha256": archive.W08_P07_ARCHIVES[18]["sha256"],
                        "release_eligible": True}
        self.assertIn("历史 v018 已不放行",
                      self.errors(image=dict(self.image, work_order_candidate=reidentified))[0])
        later = dict(self.image, version="v020", release_eligible=True,
                     review_batch={"start_image_version": "v018", "image_version": "v020", "status": "completed"})
        self.assertEqual(self.errors(image=later), [])


class AdvisoryPromptFollowupTests(unittest.TestCase):
    def setUp(self):
        self.issue = {"severity": "blocking", "reader_impact": "旧报告把挎包换肩列为问题。"}
        self.followup = {
            "result": "still_present", "location": "G2–G3 左右肩",
            "observation": "挎包由左肩换到右肩，但相同方扣和外形在两格均看得见。",
            "severity": "advisory", "reader_impact": "两格可认出是同一只包，换肩不改变她从包里拿钥匙的顺序。",
            "user_required": False,
        }
        self.check = dict(self.followup, result="fail", question="是否仍能读出她从同一只包拿钥匙？",
                          issue_id="new-bag-check")
        self.review = {
            "outcome": "pass", "policy_version": READER_IMPACT_POLICY, "opened_image": True,
            "image_version": "v2", "image_sha256": digest("v2"), "evidence": "v2-review.json",
            "opened_at": "2026-12-12T02:00:00Z", "reviewed_at": "2026-12-12T02:03:00Z",
            "review_scope": "full_image", "checked_categories": sorted(FOCUSES),
            "decision_basis": "current_image_and_acceptance", "prior_verdict_used_as_evidence": False,
            "observations": "看完全部四格，拿钥匙和开门的动作衔接清楚。", "issues": [],
            "reviewer": "reviewer-v2", "reviewer_role": "independent_reviewer", "context_mode": "fresh_subagent",
            "context_id": "reader-v2", "context_evidence": "v2-review.json#created",
            "history_inherited": False, "memory_attached": False, "previous_reviews_visible": False, "kb_used": False,
            "challenge_checks": [self.check], "prompt_issue_results": {"old-bag": self.followup},
        }

    def errors(self, review=None, issue=None):
        return archive.prompt_issue_result_errors(
            self.review if review is None else review, {"old-bag"}, {"old-bag": self.issue if issue is None else issue})

    def test_retained_advisory_can_pass_when_confirmed_by_current_full_read(self):
        self.assertEqual(self.errors(), {})
        self.followup["result"] = "uncertain"
        self.check["result"] = "uncertain"
        self.assertEqual(self.errors(), {})
        self.review["issues"] = [dict(self.check)]
        self.check["result"] = "pass"
        self.assertEqual(self.errors(), {})

    def test_advisory_claim_needs_specific_matching_current_evidence_and_no_blockers(self):
        for field, value in (("user_required", None), ("reader_impact", ""), ("reader_impact", "与分镜不符"),
                             ("location", "G1"), ("observation", "同包")):
            with self.subTest(field=field, value=value):
                review = deepcopy(self.review)
                review["prompt_issue_results"]["old-bag"][field] = value
                self.assertIn("old-bag", self.errors(review))
        for field, value in (("opened_image", False), ("image_sha256", ""), ("policy_version", None),
                             ("prior_verdict_used_as_evidence", True), ("checked_categories", ["exact_text"])):
            with self.subTest(field=field):
                self.assertIn("old-bag", self.errors(dict(self.review, **{field: value})))
        self.check["severity"] = "blocking"
        self.assertIn("old-bag", self.errors())

    def test_user_required_issue_or_current_observation_still_blocks(self):
        for requirement in ({"user_required": True}, {"user_requirement_source": "用户确认附件"}):
            with self.subTest(requirement=requirement):
                self.assertIn("old-bag", self.errors(issue=dict(self.issue, **requirement)))
                self.assertIn("old-bag", self.errors(dict(self.review, challenge_checks=[dict(self.check, **requirement)])))


class PromptArchiveTests(unittest.TestCase):
    def test_issue_followup_uses_formal_review_when_both_reviews_share_the_round(self):
        immediate = {"batch_id": "B", "round": 2, "outcome": "pass", "evidence": "immediate-read"}
        formal = {"batch_id": "B", "round": 2, "outcome": "fail", "evidence": "formal-read"}
        image = {"review_batch": {"batch_id": "B"}, "dot_reviews": [immediate, formal]}
        fix = {"batch_id": "B", "round": 1}
        self.assertEqual(following_review(image, fix, []), immediate)
        self.assertIsNone(following_review(image, fix, [], require_formal=True))
        self.assertEqual(following_review(image, fix, [formal], require_formal=True), formal)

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

    def test_sharded_archive_uses_requested_snapshot_and_protects_archive_baseline(self):
        index, parts = storage.encode(self.manifest.read_bytes())
        self.manifest.write_bytes(index)
        (self.root / storage.PART_DIR).mkdir()
        for path, raw in parts.items():
            (self.root / path).write_bytes(raw)
        self.commit(push=True)
        self.assertEqual(self.staged_cli()[0], 0)
        part = self.root / next(iter(parts))
        part.write_bytes(b"broken")
        self.assertTrue(self.audit(view="work")[0])
        self.assertEqual(self.audit(view="staged")[0], [])
        self.git("add", "--", str(part))
        self.assertTrue(self.audit(view="staged")[0])
        self.assertEqual(self.audit(view="remote")[0], [])
        self.git("restore", "--source=HEAD", "--staged", "--worktree", "--", str(part))
        del self.data["daily_production_policy"]["prompt_archive"]
        self.save()
        self.git("add", "--", MANIFEST_PATH)
        self.assertTrue(any("提示词基线" in error for error in staged_gate(self.data, self.root)))

    def test_pinned_manifest_cannot_fetch_unapproved_parts_from_git(self):
        index, parts = storage.encode(self.manifest.read_bytes())
        revision = self.git("rev-parse", "HEAD")
        history = unittest.mock.Mock()
        def read(commit, path):
            self.assertEqual(commit, revision)
            if path == MANIFEST_PATH:
                return index
            self.assertIn(path, parts)
            raise ValueError("historical file selector is outside the authorized whitelist")
        history.read.side_effect = read
        with self.assertRaisesRegex(ValueError, "outside the authorized whitelist"):
            archive.historical_manifest(self.root, revision, history)
        self.assertEqual(history.read.call_count, 2)

    def test_pinned_archive_distinguishes_new_ledger_from_missing_historical_pin(self):
        baseline = self.data["daily_production_policy"]["prompt_archive"]["baseline_commit"]
        old_path = self.facts.relative_to(self.root).as_posix()
        new_ledger = self.root / self.story_dir / "new-story" / FACT_NAME
        new_ledger.parent.mkdir()
        new_ledger.write_text("")
        self.commit()

        mapping = self.root.parent / "history-map"
        historical_baseline = "a" * 40
        mapping.write_text(f"old new{chr(10)}{historical_baseline} {baseline}{chr(10)}")
        self.data["daily_production_policy"]["prompt_archive"]["baseline_commit"] = historical_baseline
        self.save()
        head = self.commit()

        spec = self.root.parent / "history-selectors.json"
        def pin(path):
            source = f"{baseline}:{path}"
            original = subprocess.check_output(["git", "show", source], cwd=self.root)
            return {"old_commit": historical_baseline, "path": path,
                    "git_blob": self.git("rev-parse", source),
                    "sha256": hashlib.sha256(original).hexdigest()}

        manifest_pin = pin(MANIFEST_PATH)
        def history(reads):
            spec.write_text(json.dumps({"version": 1, "commits": [historical_baseline], "reads": [manifest_pin, *reads]}))
            return PinnedHistoricalReads(self.root, commit_map=mapping, map_sha256=digest(mapping.read_text()),
                                         trusted_tip=head, evidence_spec=spec, spec_sha256=digest(spec.read_text()))

        errors, _ = self.audit(view="staged", image_ids={"P"}, history=history([pin(old_path)]))
        self.assertEqual(errors, [])
        errors, _ = self.audit(view="staged", image_ids={"P"}, history=history([]))
        self.assertIn("historical file selector is outside the authorized whitelist: " + old_path, errors[0])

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
        iteration = self.image["presentation_iteration"]
        iteration.update(iterated_by="dot", status="description_ready", evidence="fixture-description",
                         abandoned_at="2020-01-01T15:59:00Z", iterated_at="2020-01-01T16:01:00Z")
        redraw["started_at"] = "2020-01-02T00:02:00+08:00"
        outcome.update(started_at=redraw["started_at"], completed_at="2020-01-02T00:03:00+08:00")
        review.update(opened_at="2020-01-02T00:04:00+08:00", reviewed_at="2020-01-02T00:05:00+08:00")
        self.image["review_batch"]["description_iteration_evidence"] = iteration["evidence"]
        rows = self.facts.read_text().splitlines()
        self.facts.write_text("\n".join(rows[:-2]) + "\n")
        self.write_rows(redraw, outcome)
        self.save()
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])
        iteration["workflow_policy"] = DOT_WORKFLOW_POLICY
        self.save()
        self.assertEqual(self.audit(view="work", image_id="P", require_review=True)[0], [])
        iteration["abandoned_at"] = "2020-01-01T16:00:30Z"
        self.save()
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])
        iteration["abandoned_at"] = "2020-01-01T15:59:00Z"
        self.image["review_batch"]["description_iteration_evidence"] = "other-description"
        self.save()
        self.assertTrue(self.audit(view="work", image_id="P", require_review=True)[0])
        self.image["review_batch"]["description_iteration_evidence"] = iteration["evidence"]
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

    def test_authorized_late_edits_use_frozen_git_and_keep_early_review_ineligible(self):
        old, new = "旧画法。", "明确画出接触点。"
        prior = self.start(8, old)
        self.write_rows(prior, self.end(prior))
        (self.root / "input.bin").write_bytes(b"v8")
        read = self.review(8, "issue")
        read.update(challenge_checks=[{"location": "panel 1", "observation": "接点模糊"}])
        (self.root / "before.json").write_text(json.dumps(read))
        self.save()
        prior_commit = self.commit()
        request = self.repair(9, prior, "issue", old, new)
        change = request.pop("prompt_change")
        prompt_commit = self.commit()
        ref = {"order": 1, "role": "edit-target", "source_path": "input.bin", "use": "保持构图", "do_not_inherit": "旧错误",
               "sha256": digest("v8"), "fixed_commit": prior_commit, "source_git_blob": self.git("rev-parse", prior_commit + ":input.bin"),
               "image_id": "P", "version": "v8"}
        request.update(prompt_git_blob=self.git("rev-parse", prompt_commit + ":" + request["prompt_path"]),
                       prompt_commit=prompt_commit, tool_receipt="started.json")
        actual_start = dict(request, ordered_references=[ref])
        (self.root / "started.json").write_text(json.dumps(actual_start))
        start_commit = self.commit()
        request["ordered_references"] = [{"index": 1, "path": "input.bin", "purpose": ref["use"],
            **{k: ref[k] for k in ("role", "do_not_inherit", "sha256", "source_git_blob", "fixed_commit")}}]
        (self.root / "output.bin").write_bytes(b"v9")
        end = dict(self.end(request), bytes=2, git_blob=self.git("hash-object", "output.bin"), tool_receipt="terminal.json")
        early = {"batch_id": "B", "round": 2, "image_version": "v9", "image_sha256": end["sha256"], "outcome": "pass",
                 "opened_image": True, "evidence": "early.json", "reviewed_at": self.time(39),
                 "prompt_issue_results": {"issue": {"location": "panel 1", "observation": "看清接点", "result": "resolved"}}}
        (self.root / "early.json").write_text(json.dumps(early))
        self.image["dot_reviews"].append(early)
        fix = {"batch_id": "B", "batch_round_id": "early-wave", "round": 1, "action": "repaired", "target": "image",
               "started_at": request["started_at"], "completed_at": end["completed_at"], "prompt_path": request["prompt_path"],
               "input_version": "v8", "input_sha256": digest("v8"), "output_version": "v9", "output_sha256": digest("v9"),
               "addressed_issue_ids": ["issue"]}
        self.image["dot_repairs"].append(fix)
        (self.root / "terminal.json").write_text(json.dumps({"tool_return": dict(end, ordered_references=[ref], has_image=True), "repair_record": fix}))
        self.write_rows(request, end)
        self.save()
        ledger_commit = self.commit()
        original_ledger = self.facts.read_bytes()
        auth = {"image_id": "P", "attempt": 9, "started_commit": start_commit, "ledger_commit": ledger_commit,
                "tool_receipt": "terminal.json", "previous_prompt": prior["prompt_path"], "previous_prompt_sha256": prior["prompt_sha256"],
                "actual_prompt": request["prompt_path"], "actual_prompt_sha256": request["prompt_sha256"], "original_working_file": "output.bin",
                "read_before": "before.json", "read_after": "early.json", "comparison": change["edits"]}
        (self.root / "auth.json").write_text(json.dumps(auth))
        (self.root / "output.bin").write_bytes(b"v9")
        auth_commit = self.commit(push=True)
        with patch.multiple("漫画提示词留档", P08_AUTHORIZATION=auth_commit, P08_AUTHORIZATION_PATH="auth.json",
                            P08_RECOVERY_KEY=("P", request["started_at"])):
            errors, result = self.audit(view="staged")
            self.assertFalse(errors)
            recovered = result["prompt_attempts"][-1]
            self.assertEqual(recovered["publication_status"], "recovered_late")
            self.assertEqual(recovered["repair"]["edits"][0]["rereview"], {"result": "pending"})
            self.assertFalse(recovered["compliant_rereview_recorded"])
            self.assertEqual(self.facts.read_bytes(), original_ledger)
            self.assertTrue(any("重新合规" in e for e in self.audit(view="staged", require_review=True)[0]))
            self.image["review_batch"] = {"batch_id": "B", "status": "completed"}
            self.save()
            self.git("add", str(self.manifest))
            self.assertTrue(any("重新合规" in e for e in self.audit(view="staged")[0]))
            fresh = dict(early, evidence="fresh.json", round=2, batch_round_id="later-wave", opened_at=self.time(42), reviewed_at=self.time(43),
                context_mode="fresh_subagent", reviewer="new reader", reviewer_role="independent_reviewer", context_id="new-reader",
                context_evidence="new reader creation", history_inherited=False, memory_attached=False, previous_reviews_visible=False,
                kb_used=False, policy_version="reader-impact-v1", checked_categories=["identity_outfit", "anatomy_position", "exact_text",
                "balloons_reading", "continuity_regression"], review_scope="full_image", observations="实际打开新版完整复核", issues=[],
                decision_basis="current_image_and_acceptance", prior_verdict_used_as_evidence=False, challenge_checks=[{"question": "接点是否可见？",
                "location": "panel 1", "observation": "可见", "result": "pass", "severity": "blocking", "reader_impact": "接点清楚。"}])
            self.image["dot_reviews"].remove(early)  # 原即时回执仍保存在 Git 的 early.json。
            self.image["dot_reviews"].append(fresh)
            member = {"P": {k: fresh[k] for k in ("batch_id", "round", "image_version", "image_sha256")}}
            self.data["schedule"] = {"dot": {"batch_workflow": {"incremental_work_orders": [{"work_order_id": "READER-20261201-SEVEN",
                "rounds": [{"round_id": "early-wave", "closed_at": self.time(41)}, {"round_id": "later-wave", "opened_at": self.time(42),
                            "members": member}]}]}}}
            self.save()
            (self.root / "fresh.json").write_text(json.dumps(fresh))
            self.git("add", str(self.manifest), "fresh.json")
            errors, result = self.audit(view="staged", require_review=True)
            self.assertEqual(errors, [])
            self.assertTrue(result["prompt_attempts"][-1]["compliant_rereview_recorded"])
            (self.root / "output.bin").write_bytes(b"different image")
            self.git("add", "output.bin")
            self.assertTrue(any("原图字节" in e for e in self.audit(view="staged")[0]))
            (self.root / "output.bin").write_bytes(b"v9")
            self.git("add", "output.bin")
            extra = dict(request, attempt=10, started_at=self.time(40), image_version="v10")
            self.write_rows(extra, self.end(extra))
            self.git("add", str(self.facts))
            self.assertTrue(any("返修缺少 prompt_change" in e for e in self.audit(view="staged")[0]))
            (self.root / "auth.json").write_text(json.dumps(dict(auth, attempt=10)))
            self.git("add", "auth.json")
            self.assertTrue(any("原始证据" in e for e in self.audit(view="staged")[0]))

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
