"""脚本核实交接只推进备图，不得自动发图、追认旧版或重复计入下一批。"""
import copy
import hashlib
import json
import unittest
from pathlib import Path

import Dot新稿接续 as handoff
from Dot本轮待办 import AUTHOR_RECORD, attach_storyboard_revisions
from 漫画生产清单 import reader_recheck_status, reader_impact_rereview_gate, reader_recheck_release_errors


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


class TestRevision(unittest.TestCase):
    def setUp(self):
        self.data = {"stories": [], "images": [], "reader_recheck": {
            "opened_at": "2026-12-10T01:00:00Z", "evidence": "report", "stories": []}}
        self.files, self.rows = {}, []
        for n in (1, 2):
            sid = f"DS20261126-{n:02}"
            iid = sid + "-P01"
            path = str(Path(AUTHOR_RECORD).parent / sid) + "/"
            row = dict(story_id=sid, title="本篇", cycle_id="day", text_owner="DS",
                       reviewed_at="2026-12-10T02:00:00Z", state="ready_for_dot_storyboard",
                       board_status="prepared_for_visual_reference_check", page_count=1, panel_count=1)
            self.rows.append(row)
            self.data["stories"].append(dict(story_id=sid, title="前稿", cycle_id="day", source_story="old.md",
                                             base_image_ids=[iid]))
            self.data["images"].append(dict(story_id=sid, image_id=iid, version="v001", identity={"sha256": "f"*64}))
            def save(key, raw):
                name = path + key
                self.files[name] = raw
                row[key + "_path"], row[key + "_sha256"] = name, hashlib.sha256(raw).hexdigest()
            save("story", "原句".encode())
            save("task", b"task")
            save("storyboard", b"storyboard")
            row["source_receipt"] = path + "receipt"
            self.files[row["source_receipt"]] = encoded(dict(story_id=sid, text_owner="DS",
                story_sha256=row["story_sha256"], task_sha256=row["task_sha256"],
                attempts=[dict(attempt=sid + "_v002", model="deepseek", content="原句",
                               completed_at="2026-12-10T01:59:00Z")]))
            save("task_spec", encoded(dict(task_id=sid, budget_id=sid, source_revision=sid + "_v002",
                story_title=row["title"], source_sha256=row["story_sha256"], source_prose_unchanged=True,
                quoted_source_text_complete=True, source_story=row["story_path"], author_task=row["task_path"],
                source_receipt=row["source_receipt"], total_panels=1, page_count=1,
                pages=[dict(image_id=iid, panels=[dict(dialogue=[dict(text="原句", source_line=1)], signs=[])])])))
            self.data["reader_recheck"]["stories"].append(dict(story_id=sid, text_status="revision_required",
                source_story="old.md", pages=[dict(image_id=iid, version="v001", sha256="f"*64, action="keep")],
                author_handoff=dict(repository="tcblame/oc-curated", commit="f"*40, record=AUTHOR_RECORD,
                                    story_id=sid, story_sha256=row["story_sha256"])))
        self.sid = self.rows[0]["story_id"]
        self.images = {i["image_id"]: i for i in self.data["images"]}

    def load(self, _, names):
        return [encoded({"stories": self.rows}) if n == AUTHOR_RECORD else self.files[n] for n in names]

    def test_bad_story_does_not_block_sibling_or_change_ledger(self):
        original = copy.deepcopy(self.data)
        self.files[self.rows[1]["story_path"]] = b"stale"
        result = handoff.advance(self.data, self.load)
        self.assertEqual(result["accepted"], [self.sid])
        self.assertEqual(len(result["blocked"]), 1)
        self.assertEqual(handoff.advance(self.data, self.load)["accepted"], [])
        self.assertEqual(self.data["images"], original["images"])
        self.assertEqual(self.data["stories"], original["stories"])
        self.assertEqual(self.data["reader_recheck"]["stories"][1], original["reader_recheck"]["stories"][1])

    def test_mismatched_quotes_and_wrong_story_fail_independently(self):
        row = self.rows[0]
        name = row["task_spec_path"]
        self.files[name] = self.files[name].replace("原句".encode(), "改句".encode())
        row["task_spec_sha256"] = hashlib.sha256(self.files[name]).hexdigest()
        self.rows[1]["source_receipt"] = row["source_receipt"]
        out = handoff.advance(self.data, self.load)
        self.assertEqual(len(out["blocked"]), 2)
        self.assertIn("指定行", out["blocked"][self.sid])

    def test_new_story_requires_repair_and_new_prompt_identity(self):
        handoff.advance(self.data, self.load)
        story = self.data["stories"][0]
        status = reader_recheck_status(self.data, story, self.images)
        self.assertFalse(status["text_blocked"])
        page = status["pages"][0]
        self.assertEqual(page["action"], "repair")
        iid = page["image_id"]
        self.assertTrue(reader_recheck_release_errors(self.data, self.images[iid], self.images))
        plan = {}
        page.update(next_action="prepare_reader_repair", work_order=None)
        attach_storyboard_revisions(self.data, [dict(story_id=self.sid, reader_recheck=status)], self.images, plan)
        binding = plan["revision_visuals"][0]["prompt_binding"]
        self.assertFalse(reader_impact_rereview_gate(Path.cwd(), self.data, iid, binding))
        for key in binding:
            bad = dict(binding, **{key: "stale"})
            self.assertTrue(reader_impact_rereview_gate(Path.cwd(), self.data, iid, bad))
        self.data["reader_recheck"]["stories"][0]["author_handoff"]["commit"] = "a"*40
        self.assertTrue(reader_recheck_status(self.data, story, self.images)["text_blocked"])
