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
    headers = {"Content-Type": "application/json", "x-request-id": "business-response-1"}


class DSResponseTests(unittest.TestCase):
    def test_explicit_text_revision_mode_keeps_model_thinking_and_cache_identity(self):
        prefix = "尽量有人味，说人话，贴合现实"
        full, full_id = ds.request_for(prefix, "按提供正文修订", "还差一针")
        text, text_id = ds.request_for(prefix, "按提供正文修订", "还差一针", text_only=True)
        self.assertIn("tools", full)
        self.assertNotIn("tools", text)
        for request in (full, text):
            self.assertIs(request["stream"], False)
            self.assertNotIn("stream_options", request)
        for key in ["model", "thinking", "reasoning_effort", "stream", "max_tokens", "messages"]:
            self.assertEqual(full[key], text[key])
        self.assertNotEqual(full_id, text_id)
        self.assertTrue(text["messages"][0]["content"].endswith("标题《还差一针》"))

    def call(self, response):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name) / "attempt"
        if isinstance(response, bytes):
            response = Response(response)
        request, _ = ds.request_for("尽量有人味，说人话，贴合现实", "写故事", "篇名")
        with patch.object(ds.urllib.request, "build_opener") as build:
            send = build.return_value.open
            if isinstance(response, ds.urllib.error.HTTPError):
                send.side_effect = response
            else:
                send.return_value = response
            code = ds.run_request(folder, request, "same-prefix", "private-test-key")
        send.assert_called_once()
        sent = send.call_args.args[0]
        self.assertEqual((sent.full_url, sent.get_method()), (ds.ENDPOINT, "POST"))
        self.assertEqual(sent.get_header("Accept"), "application/json")
        self.assertIs(json.loads(sent.data)["stream"], False)
        self.assertEqual(send.call_args.kwargs["timeout"], ds.REQUEST_TIMEOUT_SECONDS)
        return code, folder, json.loads((folder / ds.STATE_NAME).read_text())

    def test_complete_json_keeps_verbatim_story_usage_and_tool_evidence(self):
        story = "完整正文。\n\n## 制作任务单\n任务。\n"
        server_calls = [{"calls": [{"type": "deepseek_web_search", "status": "completed"}]}]
        usage = {"prompt_tokens": 420, "prompt_tokens_details": {"cached_tokens": 162}}
        raw = json.dumps({
            "choices": [{"message": {"content": story, "reasoning_content": "思考",
                                     "server_tool_calls": server_calls}, "finish_reason": "stop"}],
            "usage": usage,
        }, ensure_ascii=False).encode()
        code, folder, state = self.call(raw)
        self.assertEqual((code, state["state"], state["cached_input_tokens"]), (0, "completed", 162))
        self.assertEqual((folder / ds.STORY_NAME).read_bytes(), story.encode())
        self.assertEqual((folder / "原始响应.txt").read_bytes(), raw)
        summary = json.loads((folder / "响应汇总.json").read_text())
        self.assertEqual(summary["observed_tool_events"], [{"field": "server_tool_calls", "value": server_calls}])
        self.assertEqual(summary["usage"], usage)

    def test_unexpected_sse_is_kept_as_evidence(self):
        raw = (b'data:{"choices":[{"delta":{"content":"complete story"},"finish_reason":"stop"}]}\n'
               b'data:[DONE]\n')
        code, folder, state = self.call(raw)
        self.assertEqual((code, state["state"]), (1, "needs_verification"))
        self.assertEqual((folder / "原始响应.txt").read_bytes(), raw)
        self.assertFalse((folder / ds.STORY_NAME).exists())

    def test_provider_error_is_preserved_and_secret_redacted(self):
        code, folder, state = self.call(
            b'{"error":{"code":"unsupported_tools","message":"private-test-key refused"}}')
        self.assertEqual((code, state["state"]), (1, "needs_verification"))
        self.assertEqual(state["provider_error"]["code"], "unsupported_tools")
        self.assertFalse((folder / ds.STORY_NAME).exists())
        for path in [folder / "原始响应.txt", folder / "服务错误.json", folder / ds.STATE_NAME]:
            self.assertNotIn("private-test-key", path.read_text())

    def test_missing_finish_is_evidence_not_completed_story(self):
        raw = b'{"choices":[{"message":{"content":"unfinished"}}]}'
        code, folder, state = self.call(raw)
        self.assertEqual((code, state["received_story_chars"]), (1, 10))
        self.assertEqual((folder / "原始响应.txt").read_bytes(), raw)
        self.assertFalse((folder / ds.STORY_NAME).exists())

    def test_incomplete_http_body_keeps_partial_bytes_and_unknown_state(self):
        raw = b'{"choices": [{"message": {"content": "unfinish'
        response = Response(raw)
        with patch.object(response, "read", side_effect=ds.IncompleteRead(raw, 40)):
            code, folder, state = self.call(response)
        self.assertEqual((code, state["state"], state["error_type"], state["http_status"]),
                         (1, "needs_verification", "IncompleteRead", 200))
        self.assertEqual((folder / "原始响应.txt").read_bytes(), raw)
        self.assertFalse((folder / ds.STORY_NAME).exists())

    def test_http_error_retains_request_id_and_redacts_response(self):
        error = ds.urllib.error.HTTPError(
            ds.ENDPOINT, 403, "Forbidden", Response.headers, Response(b"private-test-key refused"))
        code, folder, state = self.call(error)
        self.assertEqual((code, state["state"], state["http_status"]), (1, "needs_verification", 403))
        meta = json.loads((folder / "响应元数据.json").read_text())
        self.assertEqual(meta["request_id"], "business-response-1")
        self.assertEqual((folder / "原始响应.txt").read_bytes(), b"[REDACTED] refused")

    def test_only_confirmed_temporary_provider_failure_allows_next_attempt(self):
        code, folder, state = self.call(b'{"error":{"code":"service_unavailable","message":"try later"}}')
        self.assertEqual((code, state["state"]), (1, "failed"))
        self.assertTrue(state["retryable_provider_error"])
        ds.check_batch(folder.parent, "same-prefix")
        state.update(state="needs_verification", retryable_provider_error=False)
        (folder / ds.STATE_NAME).write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            ds.check_batch(folder.parent, "same-prefix")

    def test_completed_streamed_stories_can_resume_using_new_cache_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prefix = root / "prefix"
            prefix.write_text("尽量有人味，说人话，贴合现实", encoding="utf-8")
            prompt = root / "prompt"
            prompt.write_text("写故事", encoding="utf-8")
            key = root / "key"
            key.write_text("private-test-key", encoding="utf-8")
            with patch.dict(ds.SETTINGS, {"stream": True, "stream_options": {"include_usage": True}}):
                _, streamed = ds.request_for(prefix.read_text(), "写故事", "旧篇", text_only=True)
            _, current = ds.request_for(prefix.read_text(), "写故事", "今篇", text_only=True)
            old_state = root / "old" / ds.STATE_NAME
            new_state = root / "new" / ds.STATE_NAME
            for path, digest, hit in ((old_state, streamed, 162), (new_state, current, 0)):
                path.parent.mkdir()
                ds.write_json(path, {"state": "completed", "cache_prefix_sha256": digest,
                                     "completed_at": "2026-12-03", "cached_input_tokens": hit})
            args = ["--prefix", str(prefix), "--prompt", str(prompt), "--title", "待写",
                    "--output-dir", str(root / "next"), "--text-only", "--execute"]
            with patch.object(ds, "PRIVATE_KEY", key), patch.object(ds, "run_request", return_value=0) as send:
                self.assertEqual(ds.main(args), 0)
                self.assertIs(send.call_args.args[1]["stream"], False)
                old = json.loads(old_state.read_text())
                old["state"] = "needs_verification"
                ds.write_json(old_state, old)
                with self.assertRaises(SystemExit):
                    ds.main(args)
                send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
