import copy
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import DotP06合成门禁 as composite
from Dot审核身份 import verify_new_reviews
from Dot仓库执行器 import protect_manifest_history
from 漫画生产清单 import FOCUSES, review_errors


class P06CompositeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = composite.LOG + "proof.json"
        self.base = Image.new("RGBA", (1024, 1536), (10, 20, 30, 0))
        self.donor = Image.new("RGBA", self.base.size, (200, 20, 30, 0))
        self.output = self.base.copy()
        self.coords = [(20, 1190), (21, 1190), (31, 1194), (32, 1194)]
        for xy in self.coords:
            self.output.putpixel(xy, self.donor.getpixel(xy))
        mapping_path = composite.LOG + "mapping.jsonl"
        rows = [[20,1190,19,1191], [21,1190,20,1191], [31,1194,32,1194], [32,1194,33,1194]]
        mapping_file = self.root / mapping_path
        mapping_file.parent.mkdir(parents=True)
        mapping_file.write_text("".join(json.dumps(dict(zip(("target_x", "target_y", "donor_x", "donor_y"), row),
                                                              rgb=[200, 20, 30])) + "\n" for row in rows))
        mapping_id = composite.digest(mapping_file.read_bytes())
        self.proof = {
            "schema_version": 1, "image_id": composite.IMAGE, "work_order_id": composite.ORDER,
            "route": "PANEL_COMPOSITE", "model_call_count": 0, "formal_round_id": None,
            "formal_post_freeze_read_count": 0, "image_uploaded_to_git": False, "model_ledger_changed": False,
            "evidence": {"coordinate_map_path": mapping_path, "coordinate_map_sha256": mapping_id["sha256"],
                         "coordinate_map_git_blob": mapping_id["git_blob"], "coordinate_map_rows": len(rows),
                         "route_fact_path": composite.LOG + "route.json",
                         "zero_model_created_at": "2026-12-09T10:00:00Z"},
        }
        self.raw = {}
        for role, image, version in (("base", self.base, "v022"), ("donor", self.donor, "v025"),
                                      ("output", self.output, "v027")):
            self.raw[role] = self.encode(image)
            self.proof[role] = {"version": version, "width": 1024, "height": 1536,
                                **composite.digest(self.raw[role])}
        self.save(composite.AUTHORIZATION, {k: self.proof[k] for k in (
            "image_id", "work_order_id", "route", "model_call_count", "base", "donor")})
        self.proof["approval"] = {"path": composite.AUTHORIZATION,
            "source_git_blob": composite.digest((self.root / composite.AUTHORIZATION).read_bytes())["git_blob"]}
        self.save(self.proof["evidence"]["route_fact_path"], {**self.proof,
            "created_at": self.proof["evidence"]["zero_model_created_at"], "diff_assertions": {"changed_pixels": len(rows)},
            "shoe_masks": [{"donor_offset_xy": [-1,1], "actual_copied_pixels": 2,
                            "target_vertices": [[20,1190],[21,1190],[21,1191],[20,1191]]},
                           {"donor_offset_xy": [1,0], "actual_copied_pixels": 2,
                            "target_vertices": [[31,1194],[32,1194],[32,1195],[31,1195]]}]})
        self.save(self.path, self.proof)

    @staticmethod
    def encode(image):
        stream = BytesIO()
        image.save(stream, "PNG")
        return stream.getvalue()

    def save(self, name, result):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result), encoding="utf-8")

    def test_exact_two_masks_match_and_any_changed_outside_pixel_fails(self):
        proof = composite.read_receipt(self.root, self.path)
        composite.verify_pixels(proof, self.raw)
        self.output.putpixel((10, 10), (11, 20, 30, 0))
        self.raw["output"] = self.encode(self.output)
        proof["output"].update(composite.digest(self.raw["output"]))
        with self.assertRaisesRegex(ValueError, "掩膜外"):
            composite.verify_pixels(proof, self.raw)

    def test_mask_cannot_conceal_partial_donor_or_overlapping_components(self):
        proof = composite.read_receipt(self.root, self.path)
        self.output.putpixel(self.coords[0], (100, 20, 30, 0))
        self.raw["output"] = self.encode(self.output)
        proof["output"].update(composite.digest(self.raw["output"]))
        with self.assertRaisesRegex(ValueError, "掩膜内"):
            composite.verify_pixels(proof, self.raw)
        proof["pixel_map"].append([21,1190,25,1191])
        with self.assertRaisesRegex(ValueError, "目标唯一"):
            composite.verify_pixels(proof, self.raw)

    def test_authorization_uses_exact_source_bytes_not_just_version(self):
        invalid = copy.deepcopy(self.proof)
        invalid["base"]["git_blob"] = "a" * 40
        self.save(self.path, invalid)
        self.save(self.proof["evidence"]["route_fact_path"], {**invalid,
            "created_at": self.proof["evidence"]["zero_model_created_at"], "diff_assertions": {"changed_pixels": 4}})
        with self.assertRaisesRegex(ValueError, "用户确认的原件"):
            composite.read_receipt(self.root, self.path)

    def test_transition_keeps_history_presentation_budget_and_old_failure(self):
        donor, outcome = self.proof["donor"], self.proof["output"]
        previous = {"image_id": composite.IMAGE, "work_order_id": composite.ORDER, "budget_id": composite.IMAGE,
                    "image_version": donor["version"], "image_sha256": donor["sha256"], "presentation_id": "p1",
                    "batch_id": "b-old", "remaining_actual_presentation_generations": 4}
        current = {**previous, composite.KEY: self.path, "batch_id": "b-composite",
                   "image_version": outcome["version"], "image_sha256": outcome["sha256"],
                   "start_image_version": outcome["version"], "start_image_sha256": outcome["sha256"],
                   "opened_at": "2026-12-09T10:10:00Z"}
        failed = {"batch_id": "b-old", "batch_round_id": composite.SOURCE_ROUND, "review_phase": "batch_rereview",
                  "image_version": donor["version"], "image_sha256": donor["sha256"], "outcome": "fail"}
        image = {"image_id": composite.IMAGE, "dot_reviews": [failed], "review_batch": previous}
        after = {**image, "review_batch": current, "review_batch_history": [previous]}
        self.assertTrue(composite.valid_transition(self.root, after, previous, current))
        self.assertFalse(composite.valid_transition(self.root, after, previous, {**current, "presentation_id": "new"}))
        self.assertFalse(composite.valid_transition(self.root, {**after, "dot_reviews": []}, previous, current))
        self.assertFalse(composite.valid_transition(self.root, after, previous, {**current, "remaining_actual_presentation_generations": 5}))
        self.assertEqual(protect_manifest_history(
            {"images": [image], "stories": [], "issues": []}, {"images": [after], "stories": [], "issues": []}),
            [{"gate": "batch", "step": "plan", "work_order": composite.ORDER}])

    def test_composite_enters_existing_three_distinct_formal_pass_gate(self):
        output = self.proof["output"]
        version, sha = output["version"], output["sha256"]
        batch_id = "new-proof-batch"
        image = {"image_id": composite.IMAGE, "version": version, "identity": {"sha256": sha},
                 "dot_reviews": [], "dot_repairs": [], "review_batch": {
                     composite.KEY: self.path,
                     composite.KEY_BLOB: composite.digest((self.root / self.path).read_bytes())["git_blob"],
                     "work_order_id": composite.ORDER, "budget_id": composite.IMAGE,
                     "batch_id": batch_id, "image_version": version, "image_sha256": sha,
                     "start_image_version": version, "start_image_sha256": sha, "policy_version": "reader-impact-v1",
                     "execution_mode": "batch_review_repair", "status": "completed",
                     "opened_at": "2026-12-09T10:01:00Z", "completed_at": "2026-12-09T10:10:00Z"}}
        for number in range(1, 4):
            read, when = f"read-{number}.json", f"2026-12-09T10:0{number+1}:00Z"
            image["dot_reviews"].append({
                "batch_id": batch_id, "round": number, "image_version": version, "image_sha256": sha,
                "policy_version": "reader-impact-v1", "opened_image": True, "reviewed_at": when,
                "context_mode": "fresh_subagent", "context_id": f"id-{number}", "context_evidence": f"spawn-{number}",
                "history_inherited": False, "memory_attached": False, "previous_reviews_visible": False, "kb_used": False,
                "review_scope": "full_image", "checked_categories": list(FOCUSES), "outcome": "pass",
                "reviewer": "dot", "reviewer_role": "independent_reviewer", "evidence": read,
                "observations": "fixture", "issues": [], "decision_basis": "current_image_and_acceptance",
                "prior_verdict_used_as_evidence": False, "challenge_checks": [{
                    "question": "Shoes?", "location": "G3", "observation": "Fixture", "result": "pass",
                    "severity": "advisory", "reader_impact": "Fixture"}]})
            image["dot_repairs"].append({
                "batch_id": batch_id, "round": number, "action": "no_repair_needed", "input_version": version,
                "input_sha256": sha, "output_version": version, "output_sha256": sha, "completed_at": when,
                "review_evidence": read, "evidence": f"disposition-{number}.json"})
        self.assertEqual(review_errors(image, root=self.root), [])
        image["dot_reviews"][-1]["context_id"] = image["dot_reviews"][0]["context_id"]
        self.assertTrue(any("重复使用" in e for e in review_errors(image, root=self.root)))
        image["dot_reviews"].pop()
        image["dot_repairs"].pop()
        self.assertTrue(any("连续三次" in e for e in review_errors(image, root=self.root)))

    def test_composite_rejects_historical_prescope_reports_even_with_new_timestamp_labels(self):
        out = self.proof["output"]
        self.proof["evidence"]["prior_reads"] = [{"context_id": "historical", "path": "prior.json"}]
        self.save(self.path, self.proof)
        original = composite.archive_name(out["version"])
        (self.root / original).write_bytes(self.raw["output"])
        image = {"image_id": composite.IMAGE, "dot_reviews": [], "work_order_candidate": {"path": original},
                 "review_batch": {composite.KEY: self.path, "batch_id": "composite", "work_order_id": composite.ORDER}}
        target = {"image_id": composite.IMAGE, **out}
        raw = {"context_id": "current", "outcome": "PASS", "target": target,
               "utc_before": "2026-12-09T11:00:01Z", "utc_after": "2026-12-09T11:00:02Z"}
        self.save("current.json", raw)
        row = {"batch_id": "composite", "round": 1, "opened_image": True, "image_version": out["version"],
               "image_sha256": out["sha256"], "evidence": "formal.json", "raw_evidence": "current.json",
               "context_id": "current", "outcome": "pass", "opened_at": raw["utc_before"], "reviewed_at": raw["utc_after"],
               "input_manifest": {"target_opens": 1, "target": target}}
        def verify(value):
            self.save("formal.json", value)
            verify_new_reviews(self.root, {"images": [image]}, {"images": [{**image, "dot_reviews": [value]}]})
        verify(row)
        with self.assertRaisesRegex(ValueError, "仅作旁证"):
            verify({**row, "context_id": "historical"})
        with self.assertRaisesRegex(ValueError, "时间相符"):
            verify({**row, "opened_at": "2026-12-09T11:00:03Z"})
