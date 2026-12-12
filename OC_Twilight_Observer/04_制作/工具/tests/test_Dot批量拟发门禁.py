"""同批共用固定清单，逐页收回正式结果。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import Dot仓库执行器 as executor
import Dot批量拟发门禁 as worker
import 漫画生产清单 as gate


class PromptBatchTests(unittest.TestCase):
    def test_page_failure_does_not_poison_other_pages_or_reuse_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            specs = []
            for iid in ("bad", "good", "other"):
                path = Path(folder) / (iid + ".json")
                path.write_text(json.dumps({"target_id": iid}), encoding="utf-8")
                specs.append({"gate": "prompt-plan", "image": iid, "request": str(path)})
            data = {"images": [], "stories": []}
            with patch.object(worker, "check_snapshot") as anchored, \
                    patch.object(gate.storage, "read_bytes", return_value=json.dumps(data).encode()) as read, \
                    patch.object(gate, "check_manifest", return_value=[]) as schema, \
                    patch.dict("os.environ", {"OC_DOT_PINNED_HISTORY": "fixture"}), \
                    patch("pinned_historical_reads.history_from_worker") as history, \
                    patch.object(gate, "reader_impact_rereview_gate", side_effect=[["暂缓"], [], []]) as reader, \
                    patch.object(gate, "base_expression_prompt_errors", return_value=[]), \
                    patch.object(gate, "prompt_archive_gate", side_effect=[([], {}), (["在途"], {})]) as audit:
                rows = worker.run("head", specs)
            self.assertEqual([row["exit_code"] for row in rows], [1, 0, 1])
            self.assertEqual([row["result"]["errors"] for row in rows], [["暂缓"], [], ["在途"]])
            self.assertEqual(anchored.call_count, 2)
            read.assert_called_once()
            schema.assert_called_once()
            history.assert_called_once()
            self.assertEqual([call.args[2] for call in reader.call_args_list], ["bad", "good", "other"])
            self.assertEqual([call.kwargs["candidate"]["target_id"] for call in audit.call_args_list], ["good", "other"])
            for call in audit.call_args_list:
                self.assertIs(call.kwargs["work_manifest"], schema.call_args.args[0])
                self.assertIs(call.kwargs["history"], history.return_value)

    def test_common_manifest_error_blocks_all_and_is_not_reused_next_time(self):
        specs = [{"image": iid, "request": "missing"} for iid in ("A", "B")]
        with patch.object(worker, "check_snapshot"), patch.object(worker, "load_gate_inputs", side_effect=[
                ({}, ["坏分块"], None, False), ({}, ["新错误"], None, False)]) as load:
            for tip, message in [("head", "坏分块"), ("next", "新错误")]:
                results = worker.run(tip, specs)
                self.assertEqual([r["result"]["errors"] for r in results], [[message], [message]])
        self.assertEqual(load.call_count, 2)

    def test_published_versions_are_shared_only_for_same_scope_and_invocation(self):
        specs = [{"image": iid, "request": "request.json"} for iid in ("A", "B", "C")]

        def exercise(args, data, errors, history, *, published_lookup):
            scope = {"A": {}, "B": {}} if args.image != "C" else {"C": {}}
            published_lookup(scope, worker.ROOT)
            return [], {}

        with patch.object(worker, "check_snapshot"), patch.object(worker, "prompt_gate", side_effect=exercise), \
                patch.object(worker, "load_gate_inputs", return_value=({}, [], None, False)), \
                patch.object(worker, "published_versions", return_value=(set(), set())) as lookup:
            worker.run("head", specs)
            worker.run("next", specs)
        self.assertEqual([set(call.args[0]) for call in lookup.call_args_list], [{"A", "B"}, {"C"}] * 2)

    def test_changed_tip_is_not_accepted(self):
        with patch.object(subprocess, "check_output", return_value="other\n"):
            with self.assertRaisesRegex(ValueError, "生产头"):
                worker.check_snapshot("original")

    def test_only_matching_passed_receipts_release_bound_fields(self):
        specs = [dict(gate="prompt-plan", image=k, request=k + ".json") for k in ("A", "B", "C", "D")]
        pages = [dict(checks=[], status="failed") for spec in specs]
        rows = [dict(check=spec, result=dict(ok=True, gate="prompt-plan", errors=[]), exit_code=0) for spec in specs]
        rows[0]["check"] = specs[1]
        rows[1]["exit_code"] = 1
        rows[2]["result"].update(ok=False, errors=["在途"])
        proc = subprocess.CompletedProcess([], 0, json.dumps(rows).encode(), b"")
        pending = [(spec, page, {"request": spec["request"]}) for spec, page in zip(specs, pages)]
        with patch.object(executor, "gate_command", return_value=["gate"]), patch.object(subprocess, "run", return_value=proc) as run:
            executor.run_prompt_plans(Path.cwd(), "head", pending, True)
        run.assert_called_once()
        self.assertEqual([page["status"] for page in pages], ["failed", "failed", "failed", "passed"])
        self.assertEqual([page.get("request") for page in pages], [None, None, None, "D.json"])
        self.assertEqual(pages[2]["checks"][0]["result"]["errors"], ["在途"])
