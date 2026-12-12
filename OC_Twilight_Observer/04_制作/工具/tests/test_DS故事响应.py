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
    def test_free_story_keeps_the_choice_with_the_author(self):
        q, identity = ds.request_for("未央是二中的学生。", "", "", free_story=True)
        content = q["messages"][0]["content"]
        self.assertEqual(content, "未央是二中的学生。\n\n" + ds.AUTHOR_BRIEF)
        self.assertNotIn("标题《", content)
        self.assertIn("制作任务单", content)
        self.assertEqual(q["reasoning_effort"], "high")
        self.assertGreater(q["max_tokens"], 12000)
        self.assertIn("tools", q)
        for text, title in (("只写汤", ""), ("", "给定题目"), ("内容", "标题")):
            with self.assertRaises(ValueError):
                ds.request_for("已有设定", text, title, free_story=True)

    def test_free_story_cli_invokes_an_independent_second_turn(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            key, canon = root / "key", root / "canon"
            key.write_text("private-test-key", encoding="utf-8")
            canon.write_text("当代。未央在二中读书。", encoding="utf-8")
            args = ["--free-story", "--prefix", str(canon), "--execute", "--output-dir"]
            with patch.object(ds, "PRIVATE_KEY", key), patch.object(ds.urllib.request, "build_opener") as opener:
                send = opener.return_value.open
                send.side_effect = [Response(json.dumps({"choices":[{"message":{"content": f"# 作品{i}\n正文\n## 制作任务单\n原文提取"},
                                                   "finish_reason":"stop"}]}).encode()) for i in (1, 2)]
                for n in (1, 2, 2):
                    self.assertEqual(ds.main([*args, str(root / str(n))]), 0)
                self.assertEqual(send.call_count, 2)
                msgs = json.loads(send.call_args.args[0].data)["messages"]
                self.assertEqual(msgs[1]["content"], "# 作品1\n正文\n## 制作任务单\n原文提取")
                self.assertEqual(msgs[2]["content"], ds.AUTHOR_BRIEF)
                with self.assertRaises(SystemExit):
                    ds.main([*args, str(root / "3"), "--title", "代拟标题"])
                self.assertEqual(send.call_count, 2)

    def test_incomplete_work_cannot_be_handed_to_artists(self):
        ds.check_free_story("## 借伞\n原文\n## 制作任务单\n交接")
        for text in ("# 借伞", "## 借伞\n正文", "正文\n## 制作任务单\n场景", "# 作品\n\n## 制作任务单\n标题"):
            with self.assertRaises(ValueError):
                ds.check_free_story(text)

    def test_truncated_reply_must_be_verified_and_is_not_a_story(self):
        payload = {"model": ds.SETTINGS["model"], "choices": [
            {"message": {"content": "未完"}, "finish_reason": "length"}]}
        code, folder, state = self.call(json.dumps(payload).encode())
        self.assertEqual((code, state["state"]), (1, "truncated"))
        self.assertFalse((folder / ds.STORY_NAME).exists())
        self.assertEqual(ds.check_batch(folder.parent, "new-limit"), [])
        payload["choices"][0]["finish_reason"] = "stop"
        ds.write_json(folder / ds.RESPONSE_NAME, payload)
        with self.assertRaises(ValueError):
            ds.check_batch(folder.parent, "new-limit")

    def test_only_confirmed_empty_stop_can_continue_without_replaying_reasoning(self):
        msg = {"role": "assistant", "reasoning_content": "test"}
        payload = {"model": ds.SETTINGS["model"], "id": "receipt", "usage": {"completion_tokens": 10},
                   "choices": [{"message": msg, "finish_reason": "stop"}]}
        code, folder, state = self.call(json.dumps(payload).encode())
        self.assertEqual((code, state["state"]), (1, "needs_verification"))
        self.assertEqual(ds.check_batch(folder.parent, "same-prefix"), [])
        for field in ("content", "refusal", "tool_calls"):
            msg[field] = "nonempty"
            ds.write_json(folder / ds.RESPONSE_NAME, payload)
            with self.assertRaises(ValueError):
                ds.check_batch(folder.parent, "same-prefix")
            del msg[field]
        ds.write_json(folder / ds.RESPONSE_NAME, payload)
        state["http_status"] = 524
        ds.write_json(folder / ds.STATE_NAME, state)
        with self.assertRaises(ValueError):
            ds.check_batch(folder.parent, "same-prefix")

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
        self.assertEqual((state["cache_status"], summary["cache_status"]), ("hit", "hit"))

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

    def test_serial_cli_replays_completed_turns_with_exact_prefix_and_provider_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prefix = root / "prefix.md"
            prefix.write_text("尽量有人味，说人话，贴合现实", encoding="utf-8")
            key = root / "key"
            key.write_text("private-test-key", encoding="utf-8")

            def args(slot):
                prompt = root / f"{slot}.md"
                prompt.write_text(f"需求{slot}。", encoding="utf-8")
                return ["--prefix", str(prefix), "--prompt", str(prompt), "--title", f"第{slot}篇",
                        "--output-dir", str(root / f"story-{slot}"), "--execute"]

            responses = []
            for slot, usage in enumerate(({}, {"prompt_cache_hit_tokens": 128}, {"prompt_cache_hit_tokens": 0}), 1):
                content = {"content": f"第{slot}篇完整原稿。", "reasoning_content": f"工具模式回传{slot}"}
                payload = {"choices": [{"message": content, "finish_reason": "stop"}], "usage": usage}
                responses.append(Response(json.dumps(payload).encode()))

            with patch.object(ds, "PRIVATE_KEY", key), patch.object(ds.urllib.request, "build_opener") as build:
                send = build.return_value.open
                send.side_effect = responses
                for slot in (1, 2, 2, 3):
                    self.assertEqual(ds.main(args(slot)), 0)
            self.assertEqual(send.call_count, 3)
            payloads = [json.loads(call.args[0].data) for call in send.call_args_list]
            histories = [payload["messages"] for payload in payloads]
            self.assertEqual([len(messages) for messages in histories], [1, 3, 5])
            for slot in (1, 2):
                prior, continuation = histories[slot - 1:slot + 1]
                self.assertEqual(continuation[:-2], prior)
                self.assertEqual(continuation[-2], {"role": "assistant", "content": f"第{slot}篇完整原稿。",
                                                     "reasoning_content": f"工具模式回传{slot}"})
                self.assertEqual(continuation[-1], {"role": "user", "content": f"需求{slot + 1}。\n\n标题《第{slot + 1}篇》"})
            self.assertEqual(histories[0][0]["content"], "尽量有人味，说人话，贴合现实\n\n需求1。\n\n标题《第1篇》")
            for slot, (status, count) in enumerate((("unknown", None), ("hit", 128), ("miss", 0)), 1):
                folder = root / f"story-{slot}"
                for name in (ds.STATE_NAME, "响应汇总.json"):
                    receipt = json.loads((folder / name).read_text())
                    self.assertEqual((receipt["cache_status"], receipt["cached_input_tokens"],
                                      receipt["conversation_turn"]), (status, count, slot))
                self.assertEqual(json.loads((folder / ds.REQUEST_NAME).read_text()), payloads[slot - 1])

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
                old_request, streamed = ds.request_for(prefix.read_text(), "写故事", "旧篇", text_only=True)
            new_request, current = ds.request_for(prefix.read_text(), "写故事", "今篇", text_only=True)
            old_state = root / "old" / ds.STATE_NAME
            new_state = root / "new" / ds.STATE_NAME
            entries = ((old_state, old_request, streamed, 162), (new_state, new_request, current, 0))
            for slot, (path, request, digest, hit) in enumerate(entries, 1):
                path.parent.mkdir()
                ds.write_json(path, {"state": "completed", "cache_prefix_sha256": digest,
                                     "completed_at": f"2026-12-03T09:00:0{slot}+08:00", "cached_input_tokens": hit})
                ds.write_json(path.parent / ds.REQUEST_NAME, request)
                (path.parent / ds.STORY_NAME).write_text(f"第{slot}篇原文。", encoding="utf-8")
            args = ["--prefix", str(prefix), "--prompt", str(prompt), "--title", "待写",
                    "--output-dir", str(root / "next"), "--text-only", "--execute"]
            with patch.object(ds, "PRIVATE_KEY", key), patch.object(ds, "run_request", return_value=0) as send:
                self.assertEqual(ds.main(args), 0)
                request = send.call_args.args[1]
                self.assertIs(request["stream"], False)
                self.assertEqual(request["messages"], [
                    old_request["messages"][0], {"role": "assistant", "content": "第1篇原文。"},
                    new_request["messages"][0], {"role": "assistant", "content": "第2篇原文。"},
                    {"role": "user", "content": "写故事\n\n标题《待写》"},
                ])
                old = json.loads(old_state.read_text())
                old["state"] = "needs_verification"
                ds.write_json(old_state, old)
                with self.assertRaises(SystemExit):
                    ds.main(args)
                send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
