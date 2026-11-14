from __future__ import annotations

import importlib.util
import io
import os
import random
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "自助生图.py"
SPEC = importlib.util.spec_from_file_location("self_service_image_runner", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
RUNNER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RUNNER
SPEC.loader.exec_module(RUNNER)


class RetryBudgetTests(unittest.TestCase):
    def make_task(self) -> dict[str, object]:
        return {
            "retry": {
                "enabled": True,
                "max_attempts": 10,
                "max_external_requests": 10,
                "sdk_requests_per_cli_attempt": 3,
                "max_total_seconds": 0,
                "min_start_interval_seconds": 60,
                "max_retry_delay_seconds": 180,
                "attempt_timeout_seconds": 900,
                "poll_interval_seconds": 1,
                "random_seed": None,
            }
        }

    def test_external_budget_caps_ten_requested_cli_attempts_to_three(self) -> None:
        settings = RUNNER.retry_settings(self.make_task())
        self.assertEqual(settings["requested_max_attempts"], 10)
        self.assertEqual(settings["max_attempts"], 3)
        self.assertEqual(settings["worst_case_external_requests"], 9)
        self.assertEqual(settings["unused_external_request_budget"], 1)

    def test_zero_attempt_timeout_is_rejected(self) -> None:
        task = self.make_task()
        task["retry"]["attempt_timeout_seconds"] = 0
        with self.assertRaises(RUNNER.ConfigError):
            RUNNER.retry_settings(task)

    def test_installed_sdk_budget_matches_task_assumption(self) -> None:
        self.assertEqual(RUNNER.detect_sdk_requests_per_cli_attempt(), 3)

    def test_fast_failure_preserves_minimum_start_interval(self) -> None:
        settings = RUNNER.retry_settings(self.make_task())
        delay = RUNNER.compute_retry_delay(settings, 18.0, random.Random(7))
        self.assertGreaterEqual(18.0 + delay, 60.0)
        self.assertLessEqual(18.0 + delay, 180.0)

    def test_slow_failure_waits_only_after_failure(self) -> None:
        settings = RUNNER.retry_settings(self.make_task())
        delay = RUNNER.compute_retry_delay(settings, 120.0, random.Random(7))
        self.assertGreaterEqual(delay, 0.0)
        self.assertLessEqual(delay, 180.0)

    def test_only_first_attempt_opens_external_call_window(self) -> None:
        self.assertIs(
            RUNNER.model_call_in_flight_for_attempt(1, 1),
            True,
        )
        self.assertIsNone(RUNNER.model_call_in_flight_for_attempt(2, 1))
        self.assertIsNone(RUNNER.model_call_in_flight_for_attempt(3, 1))


class CommandValidationTests(unittest.TestCase):
    def test_build_command_rejects_duplicate_reference_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "prompt.txt"
            preflight = root / "preflight.md"
            audit_log = root / "audit.jsonl"
            first = root / "first.png"
            second = root / "second.png"
            prompt.write_text("prompt", encoding="utf-8")
            preflight.write_text("preflight", encoding="utf-8")
            first.write_bytes(b"same-image-bytes")
            second.write_bytes(b"same-image-bytes")
            task = {
                "mode": "edit",
                "model": "gpt-image-2",
                "prompt_file": str(prompt),
                "preflight_file": str(preflight),
                "audit_log": str(audit_log),
                "output": str(root / "output.png"),
                "input_images": [str(first), str(second)],
                "model_parameters": {
                    "size": "1024x1024",
                    "quality": "high",
                    "output_format": "png",
                    "n": 1,
                },
            }
            with self.assertRaisesRegex(RUNNER.ConfigError, "重复附带"):
                RUNNER.build_command(root / "image_gen.py", task, root, dry_run=True)


class ProcessControlTests(unittest.TestCase):
    def test_tool_output_summary_omits_image_data_and_long_base64(self) -> None:
        encoded = "A" * 512
        rendered = RUNNER.summarize_tool_output(
            f"Calling Image API\ndata:image/png;base64,{encoded}\n{{\"type\":\"input_image\"}}\n",
            [],
        )
        self.assertIn("Calling Image API", rendered)
        self.assertNotIn(encoded, rendered)
        self.assertNotIn("data:image/png;base64", rendered)
        self.assertIn("IMAGE_DATA_OMITTED", rendered)
        self.assertIn("IMAGE_BLOCK_OMITTED", rendered)

    def test_tool_output_summary_omits_wrapped_base64_and_image_blocks(self) -> None:
        wrapped = "\n".join("A" * 76 for _ in range(8))
        rendered = RUNNER.summarize_tool_output(
            f"{wrapped}\n{{\"type\":\"image\",\"source\":{{\"bytes\":\"hidden\"}}}}\n",
            [],
        )
        self.assertNotIn("A" * 76, rendered)
        self.assertIn("BASE64_OMITTED", rendered)
        self.assertIn("IMAGE_BLOCK_OMITTED", rendered)

    def test_child_output_is_written_before_child_exits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "not-created.png"
            log = io.StringIO()
            result_box: list[object] = []
            code = (
                "import time; "
                "print('Calling Image API (stream test)', flush=True); "
                "time.sleep(1.5)"
            )

            def target() -> None:
                result_box.append(
                    RUNNER.run_attempt(
                        [sys.executable, "-c", code],
                        os.environ.copy(),
                        output,
                        number=1,
                        scheduled_seconds=0.0,
                        task_start=time.monotonic(),
                        attempt_timeout_seconds=5,
                        poll_interval_seconds=0.05,
                        sdk_http_request_budget=3,
                        log=log,
                        secrets=[],
                    )
                )

            worker = threading.Thread(target=target)
            worker.start()
            deadline = time.monotonic() + 1.0
            while "stream test" not in log.getvalue() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIn("stream test", log.getvalue())
            self.assertTrue(worker.is_alive())
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(result_box), 1)

    def test_success_streams_markers_and_confirms_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "result.png"
            log = io.StringIO()
            code = (
                "from pathlib import Path; import sys; "
                "print('Calling Image API (offline test)', flush=True); "
                "p=Path(sys.argv[1]); p.write_bytes(b'png-test'); "
                "print('Wrote '+str(p), flush=True)"
            )
            result = RUNNER.run_attempt(
                [sys.executable, "-c", code, str(output)],
                os.environ.copy(),
                output,
                number=1,
                scheduled_seconds=0.0,
                task_start=time.monotonic(),
                attempt_timeout_seconds=5,
                poll_interval_seconds=0.1,
                sdk_http_request_budget=3,
                log=log,
                secrets=[],
            )
            self.assertTrue(result.calling_marker)
            self.assertTrue(result.wrote_marker)
            self.assertTrue(result.delivery_confirmed)
            self.assertFalse(result.timed_out)
            self.assertIn("Calling Image API", log.getvalue())
            self.assertIn("Wrote ", log.getvalue())

    def test_timeout_terminates_parent_and_child_process_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "never-created.png"
            log = io.StringIO()
            code = (
                "import subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                "print('CHILD_PID='+str(p.pid), flush=True); time.sleep(60)"
            )
            result = RUNNER.run_attempt(
                [sys.executable, "-c", code],
                os.environ.copy(),
                output,
                number=1,
                scheduled_seconds=0.0,
                task_start=time.monotonic(),
                attempt_timeout_seconds=1,
                poll_interval_seconds=0.1,
                sdk_http_request_budget=3,
                log=log,
                secrets=[],
            )
            self.assertTrue(result.timed_out)
            self.assertTrue(result.process_tree_terminated)
            self.assertFalse(result.delivery_confirmed)
            child_match = re.search(r"CHILD_PID=(\d+)", log.getvalue())
            self.assertIsNotNone(child_match)
            child_pid = int(child_match.group(1))
            with self.assertRaises(OSError):
                os.kill(child_pid, 0)


class LockTests(unittest.TestCase):
    def test_second_execute_lock_is_rejected_and_release_allows_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            lock_path = Path(temporary) / ".runner.lock"
            first = RUNNER.acquire_run_lock(lock_path)
            try:
                with self.assertRaises(RUNNER.ConfigError):
                    RUNNER.acquire_run_lock(lock_path)
            finally:
                RUNNER.release_run_lock(first)
            second = RUNNER.acquire_run_lock(lock_path)
            RUNNER.release_run_lock(second)


if __name__ == "__main__":
    unittest.main()
