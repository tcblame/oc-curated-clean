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

    def test_structured_tool_metadata_does_not_hide_nested_image(self):
        metadata = {"type": {"format": "tool-metadata"}, "values": [image_record()["payload"]]}
        self.write(completed("before"), {"type": "response_item", "payload": metadata})
        record = guard.read_context(self.file)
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

    def test_continued_thread_can_reuse_verified_anchor_before_its_first_local_completion(self):
        self.write(image_record(), forked_from_id="parent")
        common = Path(self.temp.name)
        parent = guard.Context("parent", str(guard.PROJECT), clean_anchor="verified-prefix")
        self.assertTrue(guard.claim_handoff(common, parent))
        guard.save_handoff(common, parent.thread_id, "continued", "thread")
        with patch.object(guard, "git_common_dir", return_value=str(common)):
            context = guard.project_context(self.file)
        self.assertFalse(context.unresolved_prefix)
        self.assertEqual(context.clean_anchor, "verified-prefix")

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

    def test_main_stop_detects_attachment_and_does_not_repeat_continuation(self):
        self.write(completed("before"), image_record())
        event = {"hook_event_name": "Stop", "transcript_path": str(self.file), "session_id": "thread"}
        with patch.object(guard, "git_common_dir", return_value=self.temp.name):
            result = guard.hook(event)
            self.assertEqual(result["decision"], "block")
            self.assertIn("handoff", result["reason"])
            self.assertEqual(guard.hook({**event, "stop_hook_active": True}), {})
            self.assertEqual(guard.hook({**event, "agent_id": "child"}), {})
            self.assertEqual(guard.hook({**event, "session_id": "other"}), {})

    def test_verified_handoff_is_reused_and_sends_text_only(self):
        self.write(completed("before"), image_record())
        context = guard.read_context(self.file)
        progress = Path(self.temp.name) / "progress.md"
        progress.write_text("继续核对现有调用记录", encoding="utf-8")
        server_result = {"thread": {"id": "branch", "forkedFromId": "thread", "turns": [{"id": "before"}]}}
        with (patch.object(guard, "AppServer") as app,
              patch.object(guard, "git_common_dir", return_value=self.temp.name),
              contextlib.redirect_stdout(io.StringIO()) as output):
            server = app.return_value
            server.call.side_effect = [{}, server_result, {"turn": {"id": "new-turn"}}]
            server.wait_turn.return_value = "completed"
            guard.handoff(context, progress)
            guard.handoff(context, progress)
            app.assert_called_once()
            self.assertEqual([call.args[0] for call in server.call.call_args_list],
                             ["initialize", "thread/fork", "turn/start"])
            self.assertEqual(server.call.call_args_list[1].args[1]["lastTurnId"], "before")
            turn_input = server.call.call_args_list[2].args[1]["input"]
            self.assertEqual([item["type"] for item in turn_input], ["text"])
            self.assertEqual(guard.image_stats(turn_input), (0, 0))
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["action"], "already_continued")
            prompt = guard.hook({"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.file)})
            self.assertIn("already_continued", prompt["hookSpecificOutput"]["additionalContext"])

    def test_unverified_fork_receives_no_turn_and_is_not_retried(self):
        self.write(completed("before"), image_record())
        context = guard.read_context(self.file)
        progress = Path(self.temp.name) / "progress.md"
        progress.write_text("继续核对现有调用记录", encoding="utf-8")
        server_result = {"thread": {"id": "branch", "forkedFromId": "thread",
                                    "turns": [{"id": "before", "items": [{"type": "input_image"}]}]}}
        with (patch.object(guard, "AppServer") as app,
              patch.object(guard, "git_common_dir", return_value=self.temp.name),
              contextlib.redirect_stdout(io.StringIO()) as output):
            app.return_value.call.side_effect = [{}, server_result]
            guard.handoff(context, progress)
            guard.handoff(context, progress)
            app.assert_called_once()
            self.assertEqual([call.args[0] for call in app.return_value.call.call_args_list],
                             ["initialize", "thread/fork"])
            self.assertEqual([json.loads(line)["action"] for line in output.getvalue().splitlines()],
                             ["handoff_pending", "handoff_pending"])

    def test_only_one_claim_succeeds(self):
        common = Path(self.temp.name)
        context = guard.Context("thread", str(guard.PROJECT), clean_anchor="before")
        self.assertTrue(guard.claim_handoff(common, context))
        self.assertFalse(guard.claim_handoff(common, context))


if __name__ == "__main__":
    unittest.main()
