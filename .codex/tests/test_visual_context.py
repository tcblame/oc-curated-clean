import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import visual_context as guard


def completed(turn_id):
    return {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id}}


def image_record(kind="response_item", size=128):
    return {
        "type": kind,
        "payload": {"items": [{"type": "input_image", "image_url": "data:image/png;base64," + "A" * size}]},
    }


class VisualContextTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "rollout.jsonl"

    def write(self, *records, **metadata):
        entries = [{"type": "session_meta", "payload": {"id": "thread", "cwd": str(guard.PROJECT), **metadata}}]
        entries.extend(records)
        self.file.write_text("".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")

    def test_stops_anchor_before_first_image(self):
        self.write(completed("older"), completed("before"), image_record(), completed("after"),
                   image_record("compacted"))
        record = guard.project_context(self.file)
        self.assertEqual((record.clean_anchor, record.images, record.image_bytes), ("before", 1, 128))

    def test_first_turn_image_asks_and_does_not_start_server(self):
        self.write(image_record(), completed("first"))
        with patch.object(guard, "AppServer") as server, contextlib.redirect_stdout(io.StringIO()) as output:
            guard.handoff(guard.read_context(self.file), "unused")
        server.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["action"], "ask_switch")

    def test_does_not_treat_a_forks_incremental_log_as_clean(self):
        self.write(completed("local_tail"), forked_from_id="parent")
        record = guard.read_context(self.file)
        self.assertIsNone(record.clean_anchor)
        self.assertTrue(guard.rotation_needed(record))

    def test_synthetic_prompt_and_next_image_budget(self):
        self.write(completed("before"), image_record(size=guard.IMAGE_BUDGET - 8))
        next_file = Path(self.temp.name, "second.png")
        next_file.write_bytes(b"test bytes")
        event = {
            "hook_event_name": "PreToolUse", "agent_id": "visual-child",
            "transcript_path": str(self.file), "cwd": str(guard.PROJECT),
            "tool_input": {"path": str(next_file)},
        }
        self.assertEqual(guard.hook(event)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(guard.hook({**event, "agent_id": None}), {})
        self.write()
        self.assertEqual(guard.hook(event), {})

    def test_retires_only_the_worker_that_fell_back(self):
        database = Path(self.temp.name, "logs.sqlite")
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE logs (thread_id TEXT, target TEXT, feedback_log_body TEXT)")
            db.execute("INSERT INTO logs VALUES ('worker', 'codex_core::client', 'falling back to HTTP')")
        self.assertTrue(guard.http_fallback("worker", database))
        self.assertFalse(guard.http_fallback("different-worker", database))

    def test_does_not_use_other_projects(self):
        self.write(cwd=self.temp.name)
        with self.assertRaises((ValueError, guard.subprocess.SubprocessError)):
            guard.project_context(self.file)


if __name__ == "__main__":
    unittest.main()
