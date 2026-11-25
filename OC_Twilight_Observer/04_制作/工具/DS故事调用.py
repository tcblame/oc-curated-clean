#!/usr/bin/env python3
"""用户已授权的DS纯文字调用；默认只预检，密钥不写入请求记录。"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

PRIVATE_KEY = Path.home() / ".config/oc-curated/deepseek.key"
SETTINGS = {"model": "deepseek-flash", "thinking": {"type": "enabled"}, "reasoning_effort": "high",
            "tools": [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}],
            "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 12000}


def write_json(path: Path, value: dict):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not key and PRIVATE_KEY.is_file():
        key = PRIVATE_KEY.read_text(encoding="utf-8").strip()
    if args.check:
        print(json.dumps({"credential_available": bool(key), "credential_value_disclosed": False,
                          "settings": SETTINGS, "model_calls": 0}, ensure_ascii=False, indent=2))
        return 0 if key else 1
    if not args.prompt or not args.output_dir:
        parser.error("需要--prompt和--output-dir")
    prompt = args.prompt.read_text(encoding="utf-8").strip()
    if "尽量有人味，说人话，贴合现实" not in prompt:
        parser.error("提示词缺少用户确认的写作要求")
    if not prompt or (key and key in prompt):
        parser.error("提示词为空或误含凭据")
    request_body = {**SETTINGS, "messages": [{"role": "user", "content": prompt}]}
    if not args.execute:
        print(json.dumps({"mode": "dry_run", "settings": SETTINGS, "prompt_path": str(args.prompt.resolve()),
                          "output_dir": str(args.output_dir.resolve()), "credential_available": bool(key), "model_calls": 0}, ensure_ascii=False, indent=2))
        return 0
    if not key:
        parser.error("未找到已授权DS凭据；不要把密钥写入源码、任务说明或Git")
    folder = args.output_dir
    state_path = folder / "调用状态.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("state") == "completed":
            print(json.dumps({"reused_existing_result": True, "story_path": str((folder / "故事正文_DS原文.md").resolve()), "model_calls": 0}, ensure_ascii=False))
            return 0
        parser.error("已有未确认调用，先查原状态，不覆盖或重复请求")
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        parser.error("输出目录已有其他内容，先核实来源，不覆盖")
    started = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
    state = {"state": "started", "started_at": started, "model": SETTINGS["model"], "network_tools_enabled": True}
    write_json(folder / "请求.json", request_body)
    write_json(state_path, state)
    req = urllib.request.Request("https://api.deepseek.com/chat/completions",
        data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    content, finish, usage, tool_events = [], None, None, []
    reasoning_chars = 0
    try:
        with urllib.request.urlopen(req, timeout=300) as response:
            for raw in response:
                if not raw.startswith(b"data: ") or raw.strip() == b"data: [DONE]":
                    continue
                chunk = json.loads(raw[6:])
                if chunk.get("usage"):
                    usage = chunk["usage"]
                if chunk.get("error"):
                    raise ValueError("服务返回错误，响应未完成")
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta", {})
                    if delta.get("content"):
                        content.append(delta["content"])
                    reasoning_chars += len(delta.get("reasoning_content") or "")
                    for event_key in ("tool_calls", "server_tool_calls", "search_results"):
                        if delta.get(event_key):
                            tool_events.append({"field": event_key, "value": delta[event_key]})
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
        text = "".join(content)
        if not text.strip() or finish != "stop":
            raise ValueError("正文为空或响应未正常结束")
        (folder / "故事正文_DS原文.md").write_text(text, encoding="utf-8")
        write_json(folder / "响应汇总.json", {"model": SETTINGS["model"], "finish_reason": finish, "usage": usage,
            "reasoning_enabled": True, "reasoning_chars": reasoning_chars, "network_tools_enabled": True,
            "observed_tool_events": tool_events, "actual_search_status": "inspect_server_evidence" if tool_events else "not_confirmed_by_response",
            "content_unmodified": True})
        state.update(state="completed", completed_at=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat())
        write_json(state_path, state)
        print(json.dumps({"story_path": str((folder / "故事正文_DS原文.md").resolve()), "model_calls": 1,
                          "usage": usage, "finish_reason": finish}, ensure_ascii=False))
        return 0
    except Exception as exc:
        state.update(state="needs_verification", error_type=type(exc).__name__, http_status=getattr(exc, "code", None),
                     received_story_chars=sum(map(len, content)), message="原请求已发出，核实后再决定是否重试；不输出鉴权或原始错误正文")
        write_json(state_path, state)
        print(json.dumps(state, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
