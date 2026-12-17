import copy
import json
import hashlib
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import Dot复核批量预检 as guard

REPO = TOOLS.parents[2]
PRODUCTION_RECEIPT = "a2e9fb58e02df74ca15ba53bba55d883ccd844c4"
PRODUCTION_BASE = "875ff4c9e612e1f810bfd27ac6ed227d2ffa5ae2"
TRANSACTION_PATH = "transactions/oc-next-1212-nine-map-slot1-preflight-01.json"
PAGES = ("DS20261126-10-P02", "DS20261126-10-P06")


class TransactionRecheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        found = subprocess.run(
            ["git", "cat-file", "-e", f"{PRODUCTION_RECEIPT}:{TRANSACTION_PATH}"],
            cwd=REPO, capture_output=True, check=False,
        )
        if found.returncode:
            raise unittest.SkipTest("本地仓库没有地图首槽的真实生产归档")
        raw = subprocess.check_output(
            ["git", "show", f"{PRODUCTION_RECEIPT}:{TRANSACTION_PATH}"], cwd=REPO,
        )
        cls.receipt = json.loads(raw)

    def verify(self, receipt=None, *, image=PAGES[0], head=PRODUCTION_RECEIPT,
               receipt_commit=PRODUCTION_RECEIPT, compares=()):
        return guard.verify_transaction(
            self.receipt if receipt is None else receipt,
            image, head, list(compares), None, REPO, receipt_commit,
        )

    def test_archived_preflight_validates_both_pages_at_production_receipt(self):
        native = self.receipt["checks"]["native"]
        self.assertNotEqual(native["checked_commit"], PRODUCTION_BASE)
        self.assertNotEqual(native["checked_commit"], PRODUCTION_RECEIPT)
        for image, page in zip(PAGES, native["pages"], strict=True):
            with self.subTest(image=image):
                report = self.verify(image=image)
                self.assertTrue(report["ok"])
                self.assertEqual(report["image"], image)
                self.assertEqual(report["verified_commit"], PRODUCTION_RECEIPT)
                self.assertEqual(report["request_blob"], page["request_blob"])
                self.assertEqual(report["attempt"], page["attempt"])
                self.assertFalse(report["send_authorized"])

    def test_missing_or_wrong_production_archive_evidence_fails(self):
        detached = self.receipt["checks"]["native"]["checked_commit"]
        for anchor in (None, PRODUCTION_BASE, detached):
            with self.subTest(anchor=anchor), self.assertRaises(ValueError):
                self.verify(receipt_commit=anchor)

    def test_older_receipt_does_not_cover_unverified_live_head(self):
        latest = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO, text=True,
        ).strip()
        if latest == PRODUCTION_RECEIPT:
            self.skipTest("当前检出即归档提交，无更新生产头")
        with self.assertRaises(ValueError):
            self.verify(head=latest)

    def test_compare_cannot_hide_real_changes_behind_an_allowed_path(self):
        next_commit = "458b4b5805509d036fe52104a7f3429f1cf2b4f6"
        bridge_index = "OC_Twilight_Observer/04_制作/素材读取桥接/读取索引.txt"
        bridge_blob = subprocess.check_output(
            ["git", "rev-parse", f"{next_commit}:{bridge_index}"], cwd=REPO, text=True,
        ).strip()
        fake = {
            "status": "ahead",
            "total_commits": 1,
            "base_commit": {"sha": PRODUCTION_RECEIPT},
            "merge_base_commit": {"sha": PRODUCTION_RECEIPT},
            "commits": [{"sha": next_commit, "parents": [{"sha": PRODUCTION_RECEIPT}]}],
            "files": [{"filename": bridge_index, "status": "modified", "sha": bridge_blob,
                       "additions": 1, "deletions": 0}],
        }
        with self.assertRaises(ValueError):
            self.verify(head=next_commit, compares=(fake,))

    def test_an_unchecked_page_cannot_borrow_batch_evidence(self):
        with self.assertRaises(ValueError):
            self.verify(image="DS20261126-10-P05")

    def test_tampering_with_parent_request_or_ledger_evidence_fails(self):
        for location, value in (
            (("source_head",), "0" * 40),
            (("checks", "authority_base"), "1" * 40),
            (("request_sha256",), "2" * 64),
            (("checks", "native", "pages", 0, "request"), "unexpected.json"),
            (("checks", "native", "pages", 0, "request_blob"), "3" * 40),
            (("checks", "native", "pages", 0, "ledger_blob"), "4" * 40),
        ):
            with self.subTest(location=location):
                changed = copy.deepcopy(self.receipt)
                node = changed
                for key in location[:-1]:
                    node = node[key]
                node[location[-1]] = value
                with self.assertRaises(ValueError):
                    self.verify(changed)


class SingleRefRepairCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from Dot审核身份 import repair_identity, actual_output
        cls.identity = staticmethod(repair_identity)
        cls.actual_output = staticmethod(actual_output)
        path = REPO / "OC_Twilight_Observer/04_制作/日志/20261212_九页正式复读/地图R01实际调用/DS20261126-10-P02_v016_内置模型终态.json"
        if not path.is_file():
            raise unittest.SkipTest("本地仓库没有地图单引用实发终态")
        cls.end = json.loads(path.read_bytes())["result"]

    def cache(self, folder):
        name = self.end["output_path_or_error"]
        raw = b"\x89PNG\r\n\x1a\n" + b"private-batch-output-fixture"
        (Path(folder) / name).write_bytes(raw)
        return raw

    def test_cached_batch_preflight_output_does_not_need_legacy_relabel(self):
        self.assertNotIn("preflight_executor", self.end)
        with TemporaryDirectory() as folder, patch.dict("os.environ", OC_DOT_REPAIR_CACHE=folder):
            raw = self.cache(folder)
            actual = self.identity(REPO, self.end)
            self.assertEqual(actual, (hashlib.sha256(raw).hexdigest(),
                             guard.blob(raw), len(raw)))
            self.assertFalse((REPO / self.end["output_path_or_error"]).exists())

    def test_cached_batch_preflight_accepts_target_id_without_image_id_alias(self):
        end = dict(self.end)
        self.assertEqual(end.pop("image_id"), end["target_id"])
        with TemporaryDirectory() as folder, patch.dict("os.environ", OC_DOT_REPAIR_CACHE=folder):
            raw = self.cache(folder)
            self.assertEqual(self.identity(REPO, end), (hashlib.sha256(raw).hexdigest(),
                                                       guard.blob(raw), len(raw)))
            self.assertNotIn("image_id", end)
            for wrong_alias in ("DS20261126-10-P04", None):
                with self.subTest(wrong_alias=wrong_alias), self.assertRaises(ValueError):
                    self.identity(REPO, {**end, "image_id": wrong_alias})

    def test_cached_batch_preflight_requires_the_same_frozen_request(self):
        for fields in ({"attempt": 17}, {"image_version": "v017"},
                       {"work_order_id": "other"}, {"prompt_sha256": "0" * 64},
                       {"ordered_references": []},
                       {"preflight_job": "oc-next-missing"},
                       {"preflight_commit": PRODUCTION_BASE}):
            with self.subTest(fields=fields), TemporaryDirectory() as folder:
                self.cache(folder)
                with patch.dict("os.environ", OC_DOT_REPAIR_CACHE=folder), self.assertRaises(ValueError):
                    self.identity(REPO, {**self.end, **fields})

    def test_cached_bytes_still_have_to_match_the_completed_output(self):
        import 漫画清单存储 as storage
        data = json.loads(storage.read_bytes(REPO / storage.MANIFEST))
        image = next(i for i in data["images"] if i["image_id"] == self.end["target_id"])
        e = self.end
        fix = {"image_id": e["target_id"], "budget_id": e["budget_id"],
               "batch_id": e["review_batch_id"], "batch_round_id": e["batch_round_id"],
               "round": e["review_round"], "output_version": e["image_version"],
               "output_sha256": e["sha256"], "started_at": e["started_at"],
               "completed_at": e["completed_at"], "tool_receipt": e["tool_receipt"]}
        with TemporaryDirectory() as folder, patch.dict("os.environ", OC_DOT_REPAIR_CACHE=folder):
            self.cache(folder)
            with self.assertRaisesRegex(ValueError, "返修原图"):
                self.actual_output(REPO, image, fix)


if __name__ == "__main__":
    unittest.main()
