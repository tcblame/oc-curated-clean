import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot私档返修预检 import approved_neighbors, check_request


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
                                    image_id=key, review_batch=dict(batch_id="other-batch", work_order_id="order"),
                                    dot_reviews=[dict(batch_id="other-batch", batch_round_id="R1", round=1,
                                                      image_version="v001", outcome="pass", image_sha256="a"*64)])
            self.req["ordered_references"].append(dict(index=n, image_id=key, role=role, path=path, version="v001",
                                                       do_not_inherit="layout", **identity))

        self.rid = "R1"
        self.neighbor = dict(image_id="other", batch_id="other-batch", round=1, action="record_disposition",
                             image_version="v001", image_sha256="a"*64,
                             ledger=dict(latest_terminal=dict(state="completed", image_version="v001", sha256="a"*64)))

    def check(self, check_file=lambda ref, private: None):
        neighbors = approved_neighbors({"pages": [self.neighbor]}, self.images, {})
        check_request(self.req, self.row, "order", self.rid, self.images, {}, check_file, neighbors)

    def test_candidate_only_checks_the_next_slot_on_the_frozen_original(self):
        self.row.update(repair_candidate_slot=2, prior_candidate_versions=["v002"], prior_candidate_prompts=["c"*64])
        self.row["ledger"].update(used=2, limit=4)
        self.req.update(attempt=3, repair_candidate_slot=2, image_version="v003", prompt_sha256="d"*64)
        self.check()
        for change in ({"repair_candidate_slot": 1}, {"repair_candidate_slot": 3}, {"repair_candidate_slot": None},
                       {"image_version": "v001"}, {"image_version": "v002"}, {"prompt_sha256": "c"*64}, {"attempt": 4}):
            with self.subTest(change=change):
                prior = self.req.copy()
                self.req.update(change)
                with self.assertRaises(ValueError):
                    self.check()
                self.req = prior
        for change in ({"inflight": [3]}, {"limit": 3}):
            with self.subTest(change=change):
                old = self.row["ledger"].copy()
                self.row["ledger"].update(change)
                with self.assertRaises(ValueError):
                    self.check()
                self.row["ledger"] = old
        self.row.update(repair_candidate_slot=1, prior_candidate_versions=[], prior_candidate_prompts=[])
        self.req.update(repair_candidate_slot=True)
        with self.assertRaisesRegex(ValueError, "序号"):
            self.check()

    def test_previous_final_read_must_match_current_frozen_slot_and_terminal(self):
        self.rid = self.req["batch_round_id"] = "R2"
        self.neighbor.update(round=2, action="verify_disposition")
        read = self.images["other"]["dot_reviews"][0]
        read.update(round=2, review_phase="batch_rereview")
        self.check()
        for field, value in (("round", 1), ("review_phase", "immediate"), ("image_version", "v002"),
                             ("image_sha256", "0"*64), ("outcome", "fail")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "邻页"):
                self.images["other"]["dot_reviews"] = [{**read, field:value}]
                self.check()
        self.images["other"]["dot_reviews"] = [read]
        self.neighbor["action"] = "prepare_batch_preflight"
        with self.assertRaisesRegex(ValueError, "邻页"):
            self.check()
        self.neighbor["action"] = "record_disposition"
        self.neighbor["ledger"]["latest_terminal"]["image_version"] = "v002"
        with self.assertRaisesRegex(ValueError, "邻页"):
            self.check()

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
