import copy
import hashlib
import importlib.util
from pathlib import Path
import socket
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("comic_manifest", Path(__file__).parents[1] / "漫画生产清单.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        image = self.root / "page.webp"
        image.write_bytes(b"identity fixture, no visual quality asserted")
        stat = image.stat()
        self.image = {"image_id": "page", "story_id": "story", "version": "v2", "path": image.name,
                      "identity": {"bytes": stat.st_size, "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                                   "host": socket.gethostname(), "mtime_ns": stat.st_mtime_ns},
                      "dot_reviews": []}
        for number, focus in enumerate(sorted(gate.FOCUSES), 1):
            self.image["dot_reviews"].append({"round": number, "focus": focus, "reviewer": "Dot",
                "image_version": "v2", "image_sha256": self.image["identity"]["sha256"],
                "opened_image": True, "reviewed_at": "2026-11-25T09:00:00+08:00",
                "evidence": f"fixture-read-{number}", "observations": "fixture only", "outcome": "pass"})
        self.data = {"schema_version": 1, "stories": [{"story_id": "story", "page_count": 1, "base_image_ids": ["page"], "final_4k_image_ids": []}],
                     "images": [self.image], "issues": []}

    def test_complete_records_allow_base_image_gate_but_do_not_claim_visual_review(self):
        self.assertEqual(gate.image_gate(self.data, self.image, self.root), [])

    def test_five_labels_from_one_read_are_rejected(self):
        for review in self.image["dot_reviews"]:
            review["evidence"] = "one-read"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_old_version_reviews_do_not_transfer(self):
        self.image["version"] = "v3"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_open_problem_blocks_five_passes(self):
        self.data["issues"] = [{"issue_id": "wrong-speaker", "image_ids": ["page"], "resolutions": {}}]
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_changed_bytes_block_old_review(self):
        (self.root / self.image["path"]).write_bytes(b"different picture")
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))

    def test_4k_requires_independent_main_review_and_complete_story(self):
        self.assertTrue(gate.story_gate(self.data, "story", self.root))
        self.assertTrue(gate.story_gate(self.data, "story", self.root, final=True))

    def test_unknown_round_and_duplicate_id_are_rejected(self):
        self.image["dot_reviews"][-1]["outcome"] = "unknown"
        self.assertTrue(gate.image_gate(self.data, self.image, self.root))
        self.data["images"].append(copy.deepcopy(self.image))
        self.assertTrue(gate.check_manifest(self.data))


if __name__ == "__main__":
    unittest.main()
