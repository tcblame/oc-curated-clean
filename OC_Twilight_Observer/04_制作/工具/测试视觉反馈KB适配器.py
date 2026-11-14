"""反馈 KB 窄适配层的故障隔离回归。"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import 视觉反馈KB适配器 as adapter  # noqa: E402


class _Loader:
    def __init__(self, action):
        self.action = action

    def exec_module(self, module):
        self.action(module)


class FeedbackKBAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "OC_Twilight_Observer"
        self.root.mkdir()
        (self.root.parent / ".agents/skills/personal-kb/scripts").mkdir(parents=True)
        self.script = self.root.parent / ".agents/skills/personal-kb/scripts/kb_outcome_event.py"
        self.script.write_text("# test module\n", encoding="utf-8")
        self.feedback = {
            "event_id": "feedback-1", "output_sha256": "A" * 64,
            "verdict": "accepted", "scope": ["PAGE"],
            "evidence": {"path": "证据.md", "quote": "用户确认"},
        }
        self.spec = {"task_id": "S001.task"}

    def tearDown(self):
        self.temp.cleanup()

    def _run(self, action):
        module_spec = mock.Mock(loader=_Loader(action))
        with mock.patch.object(adapter.importlib.util, "spec_from_file_location", return_value=module_spec):
            with mock.patch.object(adapter.importlib.util, "module_from_spec", return_value=mock.Mock()):
                return adapter.link_feedback(feedback=self.feedback, spec=self.spec, root=self.root)

    def test_missing_script_is_unavailable(self):
        self.script.unlink()
        self.assertEqual(adapter.link_feedback(feedback=self.feedback, spec=self.spec, root=self.root)["status"], "unavailable")

    def test_import_error_is_unavailable(self):
        result = self._run(lambda module: (_ for _ in ()).throw(ModuleNotFoundError("kb_evidence")))
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("kb import failed", result["reason"])

    def test_append_error_is_failed_and_never_success(self):
        def load(module):
            module.append_generation_feedback = mock.Mock(side_effect=OSError("read-only"))
        result = self._run(load)
        self.assertEqual(result["status"], "failed")
        self.assertIn("read-only", result["reason"])

    def test_missing_outcome_is_explicitly_skipped(self):
        def load(module):
            module.append_generation_feedback = mock.Mock(return_value=None)
        self.assertEqual(self._run(load)["status"], "skipped")

    def test_success_preserves_event_and_supersedes(self):
        def load(module):
            module.append_generation_feedback = mock.Mock(return_value={"event_id": "feedback-1", "supersedes_event_ids": ["generation-1"]})
        result = self._run(load)
        self.assertEqual(result, {"status": "linked", "event_id": "feedback-1", "supersedes": ["generation-1"]})

    def test_identity_conflict_is_explicit_without_fake_link(self):
        def load(module):
            module.append_generation_feedback = mock.Mock(side_effect=ValueError("already exists with different feedback identity"))
        result = self._run(load)
        self.assertEqual(result["status"], "conflict")
        self.assertNotEqual(result["status"], "linked")


if __name__ == "__main__":
    unittest.main()
