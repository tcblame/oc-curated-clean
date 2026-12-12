"""Exercise the private preflight entry with a small, committed fixture."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot私档返修预检 as preflight
from 漫画清单存储 import encode


class PrivateRepairPreflightTests(unittest.TestCase):
    def test_approved_neighbor_reaches_real_request_check_for_split_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()

            def write(name, raw):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)

            rows = []
            images = []
            refs = []
            for iid in ("P01", "P02"):
                path = f".cache/dot-private/{iid}_v001.png"
                raw = b"\x89PNG\r\n\x1a\n" + iid.encode()
                identity = {"bytes": len(raw), "sha256": sha256(raw).hexdigest(),
                            "git_blob": preflight.blob(raw)}
                write(path, raw)
                images.append({"image_id": iid, "story_id": "STORY", "version": "v001", "path": path,
                               "identity": identity, "native_budget_source": "budget.json"})
                rows.append({"image_id": iid, "batch_id": "B1", "round": 2, "image_version": "v001",
                             "image_sha256": identity["sha256"], "review_evidence": "review.json",
                             "ledger": {"source": "ledger.json"}})
                refs.append({"index": len(rows), "role": "edit-target" if iid == "P01" else "continuity",
                             "image_id": iid, "path": path, "version": "v001",
                             "do_not_inherit": "layout", **identity})
            rows[0]["action"] = "prepare_batch_preflight"
            rows[1]["action"] = "verify_disposition"
            rows[1]["ledger"]["latest_terminal"] = {
                "state": "completed", "image_version": "v001", "sha256": rows[1]["image_sha256"],
            }
            data = {"schema_version": 1, "images": images, "stories": [{"story_id": "STORY"}],
                    "schedule": {"dot": {"batch_workflow": {"incremental_work_orders": [
                        {"work_order_id": "W1"},
                    ]}}}}
            index, parts = encode((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())
            write(preflight.MANIFEST, index)
            for name, raw in parts.items():
                write(name, raw)
            request = {"target_id": "P01", "budget_id": "P01", "work_order_id": "W1", "batch_round_id": "R2",
                       "review_batch_id": "B1", "review_round": 2, "review_evidence": "review.json",
                       "dependencies_repairing": [], "private_original_only": True,
                       "ordered_references": refs, "prompt_path": "prompt.txt", "prompt_sha256": "0" * 64,
                       "image_version": "v002", "attempt": 1}
            request_name = "P01_v002_待正式预检.json"
            write(request_name, json.dumps(request).encode())
            for name in ("budget.json", "ledger.json", "prompt.txt"):
                write(name, b"fixture")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "--", preflight.MANIFEST, *parts, request_name,
                            "budget.json", "ledger.json", "prompt.txt"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "commit", "-qm", "fixture"], cwd=root, check=True)
            plan = {"stage": "repair", "round_id": "R2", "pages": rows}
            approved = {key: rows[1][key] for key in ("batch_id", "round", "image_version", "image_sha256")}
            approved["outcome"] = "pass"
            with patch.dict("os.environ", {"OC_DOT_PINNED_HISTORY": "fixture"}), \
                    patch.object(preflight, "private_reference_batch", return_value={"private": {}}), \
                    patch.object(preflight, "queue", return_value=plan), \
                    patch.object(preflight, "work_order_read_stages", return_value={}), \
                    patch.object(preflight, "formal_reviews", return_value=[approved]), \
                    patch.object(preflight, "run_checks"), \
                    patch.object(preflight, "attempt_preflight_error", return_value=None):
                report = preflight.preflight(root, root, "W1", "R2")
                self.assertEqual(report["status"], "passed", report)
                self.assertEqual(report["pages"][0]["request"], request_name)

                rows[0].update(repair_candidate_slot=1, prior_candidate_versions=[], prior_candidate_prompts=[])
                rows[0]["ledger"].update(used=0, limit=3)
                denied = preflight.preflight(root, root, "W1", "R2")
                self.assertEqual(denied["status"], "failed")
                names = []
                for slot in (1, 2, 3):
                    name = f"P01_v00{slot+1}_待正式预检.json"
                    names.append(name)
                    write(name, json.dumps(dict(request, attempt=slot, image_version=f"v00{slot+1}",
                                                prompt_sha256=str(slot)*64, repair_candidate_slot=slot)).encode())
                subprocess.run(["git", "add", "--", *names], cwd=root, check=True)
                subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-qm", "candidate fixtures"], cwd=root, check=True)
                for slot in (1, 2, 3):
                    rows[0]["repair_candidate_slot"] = slot
                    report = preflight.preflight(root, root, "W1", "R2")
                    self.assertEqual(report["status"], "passed", report)
                    page, = report["pages"]
                    self.assertEqual((page["request"], page["repair_candidate_slot"]), (names[slot-1], slot))
                    rows[0]["prior_candidate_prompts"].append(page["prompt_sha256"])
                    rows[0]["prior_candidate_versions"].append(page["image_version"])
                    rows[0]["ledger"]["used"] += 1

                name = next(iter(parts))
                write(name, parts[name] + b"\n")
                with self.assertRaisesRegex(ValueError, "内容与生产提交不符"):
                    preflight.preflight(root, root, "W1", "R2")
