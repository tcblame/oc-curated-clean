import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "DS故事调用.py"
SPEC = importlib.util.spec_from_file_location("ds_response_under_test", SOURCE)
ds = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ds)


class Response(io.BytesIO):
    status = 200
    headers = {"Content-Type": "text/event-stream", "x-request-id": "business-response-1"}


class DSResponseTests(unittest.TestCase):
    def test_explicit_text_revision_mode_keeps_model_thinking_and_cache_identity(self):
        prefix = "尽量有人味，说人话，贴合现实"
        full, full_id = ds.request_for(prefix, "按提供正文修订", "还差一针")
        text, text_id = ds.request_for(prefix, "按提供正文修订", "还差一针", text_only=True)
        self.assertIn("tools", full)
        self.assertNotIn("tools", text)
        for key in ["model", "thinking", "reasoning_effort", "stream", "max_tokens", "messages"]:
            self.assertEqual(full[key], text[key])
        self.assertNotEqual(full_id, text_id)
        self.assertTrue(text["messages"][0]["content"].endswith("标题《还差一针》"))

    def call(self, raw):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name) / "attempt"
        response = Response(raw)
        with patch.object(ds.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = response
            code = ds.run_request(folder, {"messages": []}, "same-prefix", "private-test-key")
        return code, folder, json.loads((folder / ds.STATE_NAME).read_text())

    def test_sse_without_optional_space(self):
        code, folder, state = self.call(
            b'data:{"choices":[{"delta":{"content":"complete story"},"finish_reason":"stop"}]}\n'
            b'data:[DONE]\n')
        self.assertEqual((code, state["state"]), (0, "completed"))
        self.assertEqual((folder / ds.STORY_NAME).read_text(), "complete story")

    def test_json_gateway_response_despite_stream_request(self):
        raw = json.dumps({"choices": [{"message": {"content": "complete story"},
                                        "finish_reason": "stop"}]}).encode()
        code, folder, state = self.call(raw)
        self.assertEqual((code, state["state"]), (0, "completed"))
        self.assertEqual((folder / ds.STORY_NAME).read_text(), "complete story")

    def test_provider_error_is_preserved_and_secret_redacted(self):
        code, folder, state = self.call(
            b'data: {"error":{"code":"unsupported_tools","message":"private-test-key refused"}}\n')
        self.assertEqual((code, state["state"]), (1, "needs_verification"))
        self.assertEqual(state["provider_error"]["code"], "unsupported_tools")
        self.assertFalse((folder / ds.STORY_NAME).exists())
        for path in [folder / "原始响应.txt", folder / "服务错误.json", folder / ds.STATE_NAME]:
            self.assertNotIn("private-test-key", path.read_text())

    def test_partial_response_is_evidence_not_completed_story(self):
        raw = b'data: {"choices":[{"delta":{"content":"unfinished"}}]}\n'
        code, folder, state = self.call(raw)
        self.assertEqual((code, state["received_story_chars"]), (1, 10))
        self.assertEqual((folder / "原始响应.txt").read_bytes(), raw)
        self.assertFalse((folder / ds.STORY_NAME).exists())

    def test_only_confirmed_temporary_provider_failure_allows_next_attempt(self):
        code, folder, state = self.call(
            b'data: {"error":{"code":"service_unavailable","message":"try later"}}\n')
        self.assertEqual((code, state["state"]), (1, "failed"))
        self.assertTrue(state["retryable_provider_error"])
        ds.check_batch(folder.parent, "same-prefix")
        state.update(state="needs_verification", retryable_provider_error=False)
        (folder / ds.STATE_NAME).write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            ds.check_batch(folder.parent, "same-prefix")


if __name__ == "__main__":
    unittest.main()
