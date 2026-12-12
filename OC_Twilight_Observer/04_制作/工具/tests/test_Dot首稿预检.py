import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot首稿预检 import IMAGEGEN, MANIFEST_PATH, preflight


class InitialDraftTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sid = "STORY"
        self.reference_ids = ["REFERENCE", "SECOND-REFERENCE"]
        cycle = "INDEPENDENT"
        self.plan = "daily.json"
        self.story = {
            "story_id": self.sid, "cycle_id": cycle, "handoff_source": self.plan, "handoff_ready": True,
            "page_count": 1, "base_image_ids": ["PAGE"], "reference_image_ids": self.reference_ids,
            "source_story": "story/prose.md", "source_receipt": "story/receipt.json", "task_spec": "story/spec.json",
            "initial_draft_plan": "story/inputs.json", "native_budget_source": "story/budget.json",
            "native_request_fact_source": "story/facts.jsonl",
        }
        self.images = {iid: {
            "image_id": iid, "story_id": self.sid, "kind": kind, "state": "awaiting_assets_and_new_render",
            "native_budget_source": "story/budget.json",
        } for iid, kind in [("PAGE", "comic"), *((iid, "reference") for iid in self.reference_ids)]}
        self.images["PAGE"].update(
            page=1, layout_source="story/spec.json",
            initial_reference_preparation={"required_image_ids": ["REFERENCE"], "evidence": "story/evidence.json"},
        )
        workflow = {"cycle_id": "ACTIVE", "rounds": [], "incremental_work_orders": [{
            "work_order_id": cycle, "cycle_id": cycle, "source_record": self.plan,
            "independent_initial": True, "image_ids": list(self.images), "rounds": [],
        }]}
        self.data = {"schema_version": 1, "stories": [self.story], "images": list(self.images.values()),
                     "issues": [], "schedule": {"dot": {"batch_workflow": workflow}}}
        self.write(self.plan, {"one_time_user_approved_early_handoff": True, "cycle_id": cycle,
                               "expected_count": 1, "stories": [{
                                   "story_id": self.sid, "story_path": "story/prose.md",
                                   "source_receipt": "story/receipt.json", "state": "ready_for_dot",
                               }]})
        self.write("story/spec.json", {
            "schema": "twilight.native-task-spec/v1", "task_id": self.sid, "route": "MODEL_FULL_PAGE",
            "source_story": "story/prose.md", "source_prose_unchanged": True, "quoted_source_text_complete": True,
            "pages": [{"image_id": "PAGE", "page": 1, "panels": [{"panel": 1, "dialogue": [{"text": "你好。"}]}]}],
        })
        self.write("story/prose.md", b"DS prose")
        self.write("story/facts.jsonl", b"")
        self.write("story/budget.json", {
            "schema": "twilight.native-image-request-budget/v2", "story_id": self.sid, "budget_scope": "image",
            "authorization_status": "user_confirmed", "authorization_source": "test fixture",
            "request_fact_source": "story/facts.jsonl", "images": {
                iid: {"budget_id": iid, "historical_started_count": 0, "total_authorized_requests": 20}
                for iid in self.images
            },
        })
        draft = "用一格画出指定站位，女生说「你好。」".encode()
        reference = "一张无字场景空镜。".encode()
        self.write("story/page.txt", draft)
        self.write("story/ref.txt", reference)
        self.frozen = self.png("approved.png")
        self.write("story/evidence.json", {
            "story_id": self.sid, "founded_refs": [{"path": "approved.png", **self.frozen}],
        })
        self.inputs = {"schema": "twilight.initial-draft-plan/v1", "story_id": self.sid, "cycle_id": cycle,
                       "source_record": self.plan, "preparation_evidence": "story/evidence.json", "items": {
            "REFERENCE": {"version": "v001", "prompt_path": "story/ref.txt",
                          "prompt_sha256": self.sha(reference), "references": [], "text_only": True},
            "SECOND-REFERENCE": {"version": "v001", "prompt_path": None, "prompt_sha256": None, "references": []},
            "PAGE": {"version": "v001", "prompt_path": "story/page.txt", "prompt_sha256": self.sha(draft),
                     "references": [
                         {"order": 1, "role": "身份", "inheritance": "不继承画框", "path": "approved.png", **self.frozen},
                         {"order": 2, "role": "场景", "inheritance": "不继承笔触", "image_id": "REFERENCE"},
                     ]},
        }}
        self.events = []

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode())

    def png(self, name):
        # 只验证预检的格式头和文件身份，夹具无需包含真实作品像素。
        raw = b"\x89PNG\r\n\x1a\n" + name.encode()
        self.write(name, raw)
        return {"bytes": len(raw), "sha256": self.sha(raw)}

    @staticmethod
    def sha(raw):
        return hashlib.sha256(raw).hexdigest()

    def run_check(self, *ids, local_facts=()):
        self.write("story/inputs.json", self.inputs)
        return preflight(self.data, self.root, self.plan, local_facts, ids)

    def complete_reference(self, iid):
        path = "story/" + iid + ".png"
        identity = self.png(path)
        image = self.images[iid]
        image.update(state="main_review_passed_reference", version="v001", path=path, identity=identity,
                     review_batch={"status": "completed", "batch_id": iid + "-READS"}, release_eligible=True)
        start = {"state": "started", "target_id": iid, "budget_id": iid, "attempt": 1, "tool": IMAGEGEN,
                 "image_version": "v001", "started_at": "2026-12-11T00:00:00Z", "prompt_use": "reference"}
        self.events += [start, {**start, **identity, "state": "completed", "completed_at": "2026-12-11T00:01:00Z",
                               "output_path_or_error": path, "tool_receipt": "story/receipt.json"}]
        self.write("story/facts.jsonl", b"\n".join(json.dumps(event).encode() for event in self.events))

    def publish(self, *names):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, capture_output=True, check=True)
        self.write(MANIFEST_PATH, self.data)
        git("init", "--quiet")
        git("add", "--", MANIFEST_PATH, *names)
        git("-c", "user.email=test@example.test", "-c", "user.name=Test",
            "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "test reference publication")

    def test_batched_reference_prompt_and_page_review_blockers(self):
        report = self.run_check()
        items = {r["image_id"]: r for r in report["items"]}
        self.assertEqual(report["status"], "partial")
        self.assertIs(report["send_authorized"], False)
        self.assertEqual(items["REFERENCE"]["prompt_use"], "reference")
        self.assertEqual(items["REFERENCE"]["ordered_references"], [])
        self.assertIn("拟发全文", items["SECOND-REFERENCE"]["blockers"][0])
        self.assertEqual(set(items["PAGE"]["pending_reference_image_ids"]), set(self.reference_ids))

    def test_existing_local_start_and_nonstandard_old_terminal_block_resend(self):
        ordinary = {"target_id": "REFERENCE", "budget_id": "REFERENCE", "attempt": 1, "state": "started"}
        self.assertIn("在途", self.run_check("REFERENCE", local_facts=[ordinary])["items"][0]["blockers"][0])
        legacy = {**ordinary, "budget_id": "OLD-PROSE-LEVEL-BUDGET"}
        facts = [legacy, {**legacy, "state": "failed"}]
        self.assertIn("已有调用", self.run_check("REFERENCE", local_facts=facts)["items"][0]["blockers"][0])

    def test_pages_require_whole_reference_batch_and_checked_original(self):
        self.complete_reference("REFERENCE")
        self.publish(self.images["REFERENCE"]["path"])
        page = self.run_check("PAGE")["items"][0]
        self.assertEqual(page["pending_reference_image_ids"], ["SECOND-REFERENCE"])
        self.complete_reference("SECOND-REFERENCE")
        self.publish(self.images["SECOND-REFERENCE"]["path"])
        page = self.run_check("PAGE")["items"][0]
        self.assertEqual(page["status"], "passed", page)
        self.assertEqual(page["prompt_use"], "draft")
        self.assertEqual(page["ordered_references"][1]["path"], self.images["REFERENCE"]["path"])
        self.root.joinpath(self.images["REFERENCE"]["path"]).unlink()
        page = self.run_check("PAGE")["items"][0]
        self.assertIn("取回同一文件", page["blockers"][0])

    def test_direct_cross_story_dependency_and_wrong_prompt_are_blocked(self):
        source = self.inputs["items"]["PAGE"]
        source["references"][1]["image_id"] = "OTHER"
        self.assertIn("超出本篇", self.run_check("PAGE")["items"][0]["blockers"][0])
        source["references"][1]["image_id"] = "REFERENCE"
        source["prompt_sha256"] = "a" * 64
        self.assertIn("摘要", self.run_check("PAGE")["items"][0]["blockers"][0])

    def test_stripping_frozen_identity_from_a_page_does_not_make_it_text_only(self):
        references = self.inputs["items"]["PAGE"]["references"]
        references.pop(0)
        references[0]["order"] = 1
        result = self.run_check("PAGE")["items"][0]
        self.assertIn("身份参考", result["blockers"][0])

    def test_missing_formal_work_order_blocks_batch(self):
        workflow = self.data["schedule"]["dot"]["batch_workflow"]
        workflow["incremental_work_orders"].clear()
        with self.assertRaisesRegex(ValueError, "缺少与正式交接身份相符"):
            self.run_check()

    def test_known_failure_and_completed_outputs_block_duplicate_first_call(self):
        start = {"target_id": "REFERENCE", "budget_id": "REFERENCE", "attempt": 1, "state": "started"}
        for state, message in (("failed", "已有失败"), ("completed", "已有完成")):
            with self.subTest(state=state):
                result = self.run_check("REFERENCE", local_facts=[start, {**start, "state": state}])
                self.assertIn(message, result["items"][0]["blockers"][0])

    def test_different_work_order_cannot_use_this_batch(self):
        workflow = self.data["schedule"]["dot"]["batch_workflow"]
        workflow["incremental_work_orders"].append({"work_order_id": "OTHER", "image_ids": ["PAGE"]})
        with self.assertRaisesRegex(ValueError, "另一个工单"):
            self.run_check()

    def test_missing_required_exact_task_spec_text_is_blocked(self):
        raw = b"unrelated new prompt"
        self.write("story/page.txt", raw)
        self.inputs["items"]["PAGE"]["prompt_sha256"] = self.sha(raw)
        self.assertIn("可见文字", self.run_check("PAGE")["items"][0]["blockers"][0])


if __name__ == "__main__":
    unittest.main()
