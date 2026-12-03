from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot审核身份 import bind_review, verify_new_reviews


class ReviewIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        raw = b"actual repair output"
        sha256 = hashlib.sha256(raw).hexdigest()
        blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
        (self.root / "output.png").write_bytes(raw)
        start = {"target_id": "page", "budget_id": "page", "attempt": 18, "state": "started",
                 "prompt_use": "repair", "started_at": "2026-12-03T09:49:48.211Z",
                 "image_version": "v018", "review_batch_id": "batch",
                 "batch_round_id": "r11", "review_round": 5}
        end = {**start, "state": "completed", "completed_at": "2026-12-03T09:51:32.566Z",
               "tool_receipt": "tool.json", "output_path_or_error": "output.png",
               "sha256": sha256, "bytes": len(raw), "git_blob": blob}
        (self.root / "ledger.jsonl").write_text(
            "\n".join(json.dumps(row) for row in (start, end)) + "\n")
        self.save("budget.json", {"images": {"page": {"budget_id": "page"}}, "request_fact_source": "ledger.jsonl"})
        self.save("tool.json", {"result": end})
        repair = {"batch_id": "batch", "batch_round_id": "r11", "round": 5, "image_id": "page",
                  "action": "repaired", "target": "image", "budget_id": "page",
                  "output_version": "v018", "output_sha256": sha256, "started_at": start["started_at"],
                  "completed_at": end["completed_at"], "tool_receipt": "tool.json"}
        self.image = {"image_id": "page", "native_budget_source": "budget.json",
                      "review_batch": {"work_order_id": "order"}, "dot_repairs": [repair]}
        self.raw = {"image_id": "page", "image_version": "v016", "image_sha256": sha256,
                    "batch_id": "batch", "batch_round_id": "r11", "round": 6,
                    "review_phase": "immediate", "opened_image": True,
                    "evidence": "old.json", "context_evidence": "old.json#creation", "outcome": "fail",
                    "worker_report": {"outcome": "FAIL", "checks": ["retain original"]},
                    "input_manifest": {"target_opens": 1, "target": {
                        "image_id": "page", "version": "v016", "sha256": sha256,
                        "git_blob": blob, "bytes": len(raw)}}}
        self.save("old.json", self.raw)

    def save(self, path, value):
        (self.root / path).write_text(json.dumps(value))

    def apply(self, row):
        verify_new_reviews(self.root, {"images": [self.image]},
                           {"images": [{**self.image, "dot_reviews": [row]}]})

    def test_same_original_recovers_only_version_and_evidence(self):
        with self.assertRaisesRegex(ValueError, "旧版本标签"):
            bind_review(self.root, self.image, self.raw, "bound.json")
        recovered = bind_review(self.root, self.image, self.raw, "bound.json", "old.json")
        self.assertEqual(("v018", "v018", "fail"), (recovered["image_version"],
                         recovered["input_manifest"]["target"]["version"], recovered["outcome"]))
        self.assertEqual(self.raw["worker_report"], recovered["worker_report"])
        self.assertEqual("v016", self.raw["image_version"])
        self.save("bound.json", recovered)
        self.apply({key: recovered[key] for key in self.raw if key not in {"input_manifest", "worker_report"}})
        with self.assertRaisesRegex(ValueError, "兼容审核记录"):
            self.apply({**recovered, "image_version": "v016"})
        self.save("bound.json", {**recovered, "outcome": "pass"})
        with self.assertRaisesRegex(ValueError, "原始结论"):
            self.apply(recovered)

    def test_wrong_actual_read_or_output_is_never_recovered(self):
        for field, bad in (("sha256", "0" * 64), ("git_blob", "0" * 40), ("bytes", 1), ("image_id", "other")):
            review = deepcopy(self.raw)
            review["input_manifest"]["target"][field] = bad
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "实读目标"):
                bind_review(self.root, self.image, review, "bound.json", "old.json")
        (self.root / "output.png").write_bytes(b"changed output")
        with self.assertRaisesRegex(ValueError, "返修原图"):
            bind_review(self.root, self.image, self.raw, "bound.json", "old.json")

    def test_formal_review_fills_missing_version_from_actual_output(self):
        self.raw["review_phase"] = "batch_rereview"
        del self.raw["image_version"]
        del self.raw["input_manifest"]["target"]["version"]
        bound = bind_review(self.root, self.image, self.raw, "bound.json")
        self.save("bound.json", bound)
        self.apply(bound)
        self.assertEqual("v018", bound["image_version"])

    def test_historical_review_enrichment_keeps_existing_worker_rules(self):
        prior = {**self.image, "dot_reviews": [self.raw]}
        updated = {**self.image, "dot_reviews": [{**self.raw, "new_context_note": "supplement"}]}
        verify_new_reviews(self.root, {"images": [prior]}, {"images": [updated]})


if __name__ == "__main__":
    unittest.main()
