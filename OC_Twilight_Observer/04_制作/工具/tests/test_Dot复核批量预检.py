import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import Dot复核批量预检 as guard


class RecheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = "story/原生调用事实.jsonl"
        self.file = self.root / self.path
        self.file.parent.mkdir()
        self.file.write_bytes(b"")
        self.git("init", "-q")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.base = self.commit()
        self.receipt = {"operation": "batch_preflight", "checked_commit": self.base, "status": "partial",
                        "job_id": "J", "work_order": "W", "round_id": "R", "pages": []}
        for iid in ("A", "B", "C"):
            self.receipt["pages"].append({"image": iid, "status": "failed" if iid == "C" else "passed",
                         "request": f"log/{iid}/input.json", "request_blob": "1" * 40, "attempt": 1,
                         "image_version": "v1", "prompt_sha256": "2" * 64, "ledger_path": self.path,
                         "ledger_blob": self.git("rev-parse", "HEAD:" + self.path)})

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def append(self, iid, state):
        base = self.git("rev-parse", "HEAD")
        event = {"target_id": iid, "budget_id": iid, "attempt": 1, "image_version": "v1", "batch_round_id": "R",
                 "work_order_id": "W", "prompt_sha256": "2" * 64, "state": state}
        with self.file.open("a") as f:
            f.write(json.dumps(event) + "\n")
        tip = self.commit()
        compare = {"status": "ahead", "total_commits": 1, "base_commit": {"sha": base},
                   "merge_base_commit": {"sha": base}, "commits": [{"sha": tip, "parents": [{"sha": base}]}],
                   "files": [{"filename": self.path, "status": "modified", "additions": 1, "deletions": 0,
                              "sha": self.git("rev-parse", "HEAD:" + self.path)}]}
        return tip, compare

    def test_head_and_append_only_sibling_with_real_git_blob_through_cli(self):
        first, c1 = self.append("B", "started")
        latest, c2 = self.append("B", "completed")
        receipt_file = self.root / "receipt.json"
        receipt_file.write_text(json.dumps(self.receipt))
        cmd = [sys.executable, str(TOOLS / "Dot复核批量预检.py"), "--image", "A", "--head", latest,
               "--receipt", str(receipt_file), "--ledger-root", str(self.root)]
        for n, compare in enumerate((c1, c2)):
            path = self.root / f"{n}.json"
            path.write_text(json.dumps(compare))
            cmd.extend(["--compare", str(path)])
        report = json.loads(subprocess.check_output(cmd))
        self.assertEqual(report["verified_commits"], 2)
        self.assertEqual(report["verified_commit"], latest)
        self.assertFalse(report["send_authorized"])
        self.assertEqual(guard.verify(self.receipt, "A", self.base, [], None)["verified_commits"], 0)
        for image, head, parts in (("C", self.base, []), ("A", first, []), ("A", latest, [c2]),
                                   ("A", latest, [c1]), ("B", latest, [c1, c2])):
            with self.subTest(image=image, head=head), self.assertRaises(ValueError):
                guard.verify(self.receipt, image, head, parts, self.root)

    def test_missing_or_changed_inputs_fail_closed(self):
        tip, compare = self.append("B", "started")
        changed = copy.deepcopy(compare)
        changed["files"].append({"filename": "production.json", "status": "modified"})
        with self.assertRaisesRegex(ValueError, "输入变化"):
            guard.verify(self.receipt, "A", tip, [changed], self.root)
        self.file.write_bytes(self.file.read_bytes().replace(b"started", b"failed"))
        with self.assertRaisesRegex(ValueError, "Git blob"):
            guard.verify(self.receipt, "A", tip, [compare], self.root)

    def test_rewritten_ledger_prefix_cannot_pass_as_sibling_append(self):
        tip, compare = self.append("B", "started")
        self.receipt["pages"][0]["ledger_blob"] = self.receipt["pages"][1]["ledger_blob"] = "3" * 40
        with self.assertRaisesRegex(ValueError, "追加前"):
            guard.verify(self.receipt, "A", tip, [compare], self.root)


if __name__ == "__main__":
    unittest.main()
