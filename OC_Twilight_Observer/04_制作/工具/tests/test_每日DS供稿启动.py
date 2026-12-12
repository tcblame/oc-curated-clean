from argparse import Namespace
from datetime import date
import importlib.util
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("ds_supply_launcher", Path(__file__).parents[1] / "每日DS供稿启动.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class SupplyLauncherTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.args = Namespace(
            checkout=self.root, archive_checkout=self.root / "archive", state_dir=self.root / "state",
            proxy="http://127.0.0.1:7897", codex="codex",
        )
        self.args.archive_checkout.mkdir()

    def status(self):
        return json.loads((self.args.state_dir / "last-run.json").read_text())

    def test_pull_failure_stops_before_gate_or_model(self):
        with patch.object(launcher, "pull", side_effect=RuntimeError("代理拉取失败")), \
                patch.object(launcher, "read_gate") as gate, patch.object(launcher, "launch_luna") as launch:
            self.assertEqual(launcher.run(self.args), 1)
        gate.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(self.status()["status"], "ERROR")

    def test_gate_rejection_starts_no_model(self):
        receipt = {"ok": False, "active_cycle_id": "WEIYANG-20261126", "final_pass_count": 9}
        with patch.object(launcher, "pull", return_value="latest") as pull, \
                patch.object(launcher, "read_gate", return_value=receipt), \
                patch.object(launcher, "launch_luna") as launch:
            self.assertEqual(launcher.run(self.args), 0)
        pull.assert_called_once_with(self.root, self.args.proxy, "oc-curated-clean")
        launch.assert_not_called()
        self.assertEqual(self.status()["final_pass_count"], 9)
        self.assertEqual(self.status()["status"], "WAIT")

    def test_gate_exit_zero_still_requires_all_ten_story_finals(self):
        partial = {"gate": "ds-supply", "ok": True, "expected_count": 10, "final_pass_count": 9}
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(partial))
        with patch.object(launcher.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "通过数量"):
                launcher.read_gate(self.root)

    def test_successor_stays_fixed_when_another_daily_run_occurs(self):
        production = self.root / launcher.PRODUCTION
        (production / "每日故事任务").mkdir(parents=True)
        manifest = {
            "daily_production_policy": {},
            "stories": [{
                "cycle_id": "WEIYANG-20261202", "story_id": "DS20261202-01",
                "source_story": "已有正文.md",
            }],
        }
        launcher.write_json(production / "漫画生产清单.json", manifest)
        assignment = self.root / "successor.json"
        launcher.write_json(assignment, {
            "previous_cycle_id": "WEIYANG-20261126", "next_cycle_id": "WEIYANG-20261202",
        })
        archive = self.args.archive_checkout / launcher.PRODUCTION / "每日故事任务"
        archive.mkdir(parents=True)
        launcher.write_json(archive / "2026-12-02.json", {
            "cycle_id": "WEIYANG-20261202",
            "stories": [{"story_id": "DS20261202-02", "state": "ready_for_dot"}],
        })
        cycle, stories = launcher.next_batch(
            self.root, assignment, "WEIYANG-20261126", date(2026, 12, 4), archive=self.args.archive_checkout,
        )
        self.assertEqual(cycle, "WEIYANG-20261202")
        self.assertEqual(stories, {"DS20261202-01", "DS20261202-02"})

    def test_private_origin_cannot_supply_production_verdict(self):
        with patch.object(launcher, "git_text", return_value="https://github.com/tcblame/oc-curated.git"), \
                patch.object(launcher, "read_gate") as gate, patch.object(launcher, "launch_luna") as launch:
            self.assertEqual(launcher.run(self.args), 1)
        gate.assert_not_called()
        launch.assert_not_called()
        self.assertIn("oc-curated-clean", self.status()["reason"])

    def test_wrong_archive_stops_after_successful_production_gate(self):
        gate = {"ok": True, "active_cycle_id": "WEIYANG-20261126", "final_pass_count": 10}
        with patch.object(launcher, "pull", side_effect=["verified", RuntimeError("archive unavailable")]), \
                patch.object(launcher, "read_gate", return_value=gate), patch.object(launcher, "launch_luna") as launch:
            self.assertEqual(launcher.run(self.args), 1)
        self.assertEqual(self.status()["status"], "ERROR")
        launch.assert_not_called()

    def test_supply_dispatches_updated_ds_entry_for_existing_worker(self):
        worker = self.root / "existing-worktree"
        ds_entry = self.root / launcher.PRODUCTION / "工具/DS故事调用.py"
        gate = {"ok": True, "active_cycle_id": "WEIYANG-20261126", "final_pass_count": 10}
        with patch.object(launcher, "pull", side_effect=["new-head", "private-head"]) as sync, \
                patch.object(launcher, "read_gate", return_value=gate), \
                patch.object(launcher, "next_batch", return_value=("WEIYANG-20261203", set())), \
                patch.object(launcher, "worker_checkout", return_value=worker) as prepare, \
                patch.object(launcher, "launch_luna", return_value=0) as launch:
            self.assertEqual(launcher.run(self.args), 0)
        _, dispatched_worker, prompt, _ = launch.call_args.args
        self.assertEqual(dispatched_worker, worker)
        self.assertEqual(self.status()["source_commit"], "new-head")
        self.assertEqual(self.status()["archive_commit"], "private-head")
        self.assertEqual(sync.call_args.args, (self.args.archive_checkout, self.args.proxy, "oc-curated"))
        self.assertEqual(prepare.call_args.args[0], self.args.archive_checkout)
        self.assertEqual(prepare.call_args.args[2], "private-head")
        self.assertIn("private-head", prompt)
        self.assertIn(str(ds_entry), prompt)
        self.assertIn("尽量有人味，说人话，贴合现实", prompt)
        self.assertIn("命中、未命中或未知", prompt)
        self.assertIn("--free-story --prefix", prompt)
        self.assertIn("题目和情节由 DS 自定", prompt)
        self.assertNotIn("--title", prompt)
        self.assertIn("逐项回查本篇", prompt)

    def test_launcher_uses_luna_and_one_sol_max_worker(self):
        log = self.root / "luna.jsonl"
        result = subprocess.CompletedProcess([], 0)
        with patch.object(launcher.subprocess, "run", return_value=result) as run:
            self.assertEqual(launcher.launch_luna("codex", self.root, "交接", log), 0)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], "gpt-6-luna")
        self.assertIn('agents.default_subagent_model="gpt-6.2-sol"', command)
        self.assertIn('agents.default_subagent_reasoning_effort="max"', command)
        self.assertIn("agents.max_concurrent_threads_per_session=1", command)
        self.assertEqual(run.call_args.kwargs["input"], "交接")


if __name__ == "__main__":
    unittest.main()
