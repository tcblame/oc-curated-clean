import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot私档返修预检 import check_request


class PrivateRepairTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(image_id="page", batch_id="batch", round=1, image_version="v001", image_sha256="a"*64,
                        action="prepare_batch_preflight", review_evidence="read",
                        ledger=dict(inflight=[], used=1, limit=20))
        self.images = {}
        self.req = dict(target_id="page", budget_id="page", work_order_id="order", batch_round_id="R1",
                        review_batch_id="batch", review_round=1, review_evidence="read", attempt=2,
                        image_version="v002", private_original_only=True, dependencies_repairing=[],
                        ordered_references=[])
        for n, (key, role) in enumerate((("page", "edit-target"), ("other", "continuity")), 1):
            identity = dict(bytes=200, sha256="a"*64, git_blob="b"*40)
            path = f".cache/dot-private/{key}_v001.png"
            self.images[key] = dict(story_id="test", path=path, version="v001", identity=identity,
                                    dot_reviews=[dict(batch_round_id="R1", outcome="pass", image_sha256="a"*64)])
            self.req["ordered_references"].append(dict(index=n, image_id=key, role=role, path=path, version="v001",
                                                       do_not_inherit="layout", **identity))

    def check(self, check_file=lambda ref, private: None):
        check_request(self.req, self.row, "order", "R1", self.images, {}, check_file)

    def test_current_identity_and_all_originals_are_required(self):
        seen = []
        self.check(lambda ref, private: seen.append((ref["image_id"], private)))
        self.assertEqual(seen, [("page", True), ("other", True)])
        def missing(ref, private):
            if ref["image_id"] == "other":
                raise ValueError("missing")
        with self.assertRaisesRegex(ValueError, "missing"):
            self.check(missing)
        self.req["ordered_references"][0]["sha256"] = "0"*64
        with self.assertRaises(ValueError):
            self.check()

    def test_cross_scope_and_stale_ledger_block(self):
        for k, v in (("target_id", "else"), ("review_evidence", "old"), ("work_order_id", "old"),
                     ("batch_round_id", "old"), ("attempt", 1), ("dependencies_repairing", ["other"])):
            with self.subTest(key=k), self.assertRaises(ValueError):
                saved = copy.deepcopy(self.req)
                try:
                    self.req[k] = v
                    self.check()
                finally:
                    self.req = saved
        self.row["ledger"]["inflight"] = [{"attempt": 2}]
        with self.assertRaises(ValueError):
            self.check()

    def test_repairing_neighbor_and_six_files_block(self):
        self.images["other"]["dot_reviews"][0]["outcome"] = "fail"
        with self.assertRaisesRegex(ValueError, "邻页"):
            self.check()
        self.req["ordered_references"] *= 3
        with self.assertRaisesRegex(ValueError, "五张"):
            self.check()


if __name__ == "__main__":
    unittest.main()
