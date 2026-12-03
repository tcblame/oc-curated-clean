#!/usr/bin/env python3
"""DS 执笔的 BOFT 专用入口。默认预检，保留真实前缀命中和未确认回执。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

PRIVATE_KEY = Path.home() / ".config/opencode/boft.key"
ENDPOINT = "https://api.boft.ai/v1/chat/completions"
SETTINGS = {"model": "deepseek-v4.1-flash", "thinking": {"type": "enabled"}, "reasoning_effort": "high",
            "tools": [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}],
            "stream": False, "max_tokens": 12000}
REQUEST_TIMEOUT_SECONDS = 900
STATE_NAME = "调用状态.json"
STORY_NAME = "故事正文_DS原文.md"
MAX_WARMUP_STORIES = 3


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ProviderResponseError(ValueError):
    def __init__(self, details):
        self.details = details
        super().__init__("服务明确返回错误；原始响应已保留")


def save_response(response, folder: Path, key: str) -> bytes:
    headers = getattr(response, "headers", None) or {}
    write_json(folder / "响应元数据.json", {
        "http_status": getattr(response, "status", None),
        "content_type": headers.get("Content-Type"),
        "request_id": headers.get("x-request-id"),
    })
    evidence = folder / "原始响应.txt"
    key_bytes = key.encode("utf-8")
    try:
        body = response.read()
    except IncompleteRead as exc:
        evidence.write_bytes(exc.partial.replace(key_bytes, b"[REDACTED]"))
        raise
    evidence.write_bytes(body.replace(key_bytes, b"[REDACTED]"))
    return body


def now() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cache_prefix_sha256(settings: dict, common: str) -> str:
    identity = json.dumps([ENDPOINT, settings, common], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def request_for(prefix: str, content: str, title: str, *, text_only: bool = False) -> tuple[dict, str]:
    title = title.strip().strip("《》")
    if not prefix.strip() or not content.strip() or not title or len(title.splitlines()) != 1:
        raise ValueError("需要非空公共前缀、本篇需求和单行标题")
    if "尽量有人味，说人话，贴合现实" not in prefix:
        raise ValueError("公共前缀缺少已确认的 DS 写作要求")
    common = prefix + "\n\n"
    prompt = f"{common}{content.strip()}\n\n标题《{title}》"
    settings = dict(SETTINGS)
    if text_only:
        settings.pop("tools")
    request = {**settings, "messages": [{"role": "user", "content": prompt}]}
    return request, cache_prefix_sha256(settings, common)


def cached_input_tokens(usage) -> int | None:
    if not isinstance(usage, dict):
        return None
    fields = [usage.get("prompt_cache_hit_tokens")]
    for name in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(name)
        if isinstance(details, dict):
            fields.append(details.get("cached_tokens"))
    reported = {n for n in fields if type(n) is int and n >= 0}
    return reported.pop() if len(reported) == 1 else None


@contextmanager
def lock_batch(batch_dir: Path):
    batch_dir.mkdir(parents=True, exist_ok=True)
    lock = batch_dir / ".ds-cache-request.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ValueError("同批已有请求或未确认锁，先核对原进程和回执") from exc
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
        yield
    finally:
        lock.unlink()


def check_batch(batch_dir: Path, prefix_id: str, *, legacy_prefix_id: str | None = None) -> None:
    completed = []
    for path in batch_dir.glob(f"*/{STATE_NAME}"):
        state = json.loads(path.read_text(encoding="utf-8"))
        existing = state.get("cache_prefix_sha256")
        if existing is None:
            if state.get("state") != "completed":
                raise ValueError("同批有旧入口未确认请求，先核对原调用")
            continue
        if existing not in (prefix_id, legacy_prefix_id):
            raise ValueError("同批公共前缀、模型和请求设置须沿用原绑定")
        if state.get("state") == "failed" and state.get("retryable_provider_error") is True:
            continue
        if state.get("state") != "completed":
            raise ValueError("同批有未确认请求，先核对原调用")
        # 旧流式稿件可以复用，切换后的缓存命中由非流式请求重新验证。
        if existing == prefix_id:
            completed.append(state)
    completed.sort(key=lambda state: state["completed_at"])
    hits = [bool(state.get("cached_input_tokens")) for state in completed]
    # 第二个共前缀请求也可能只触发落盘。样本全部来自实际要写的故事。
    if hits and not hits[-1] and (len(hits) >= MAX_WARMUP_STORIES or any(hits)):
        raise ValueError("当前批次缺少可核验缓存命中，暂停扩大调用")


def run_request(folder: Path, request_body: dict, prefix_id: str, key: str) -> int:
    state_path = folder / STATE_NAME
    folder.mkdir(parents=True, exist_ok=True)
    if any(folder.iterdir()):
        raise ValueError("输出目录已有内容，先核实旧稿来源")
    model = request_body.get("model", SETTINGS["model"])
    network_tools_requested = bool(request_body.get("tools"))
    state = {"state": "started", "started_at": now(), "provider": "boft",
             "model": model, "cache_prefix_sha256": prefix_id,
             "network_tools_requested": network_tools_requested}
    write_json(state_path, state)
    write_json(folder / "请求.json", request_body)
    req = urllib.request.Request(ENDPOINT,
        data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "oc-curated-ds/1.0"}, method="POST")
    content, finish, tool_events = [], None, []
    reasoning_chars = 0
    http_status = None
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            http_status = response.status
            raw = save_response(response, folder, key)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("响应并非单个 JSON 对象")
        if payload.get("error"):
            details = json.loads(json.dumps(payload["error"], ensure_ascii=False).replace(key, "[REDACTED]"))
            write_json(folder / "服务错误.json", details)
            raise ProviderResponseError(details)
        if key.encode("utf-8") in raw:
            raise ValueError("模型响应包含私有凭据，原始回执已脱敏")
        usage = payload.get("usage")
        for choice in payload.get("choices", []):
            message = choice.get("message") or {}
            if message.get("content"):
                content.append(message["content"])
            reasoning_chars += len(message.get("reasoning_content") or "")
            for event_key in ("tool_calls", "server_tool_calls", "search_results"):
                if message.get(event_key):
                    tool_events.append({"field": event_key, "value": message[event_key]})
            finish = choice.get("finish_reason") or finish
        text = "".join(content)
        if not text.strip() or finish != "stop":
            raise ValueError("正文为空或响应未正常结束")
        cached = cached_input_tokens(usage)
        (folder / STORY_NAME).write_text(text, encoding="utf-8")
        write_json(folder / "响应汇总.json", {
            "provider": "boft", "model": model, "finish_reason": finish, "usage": usage,
            "cached_input_tokens": cached, "reasoning_enabled": True, "reasoning_chars": reasoning_chars,
            "network_tools_requested": network_tools_requested, "observed_tool_events": tool_events,
            "actual_search_status": "inspect_server_evidence" if tool_events else "not_confirmed_by_response",
            "content_unmodified": True,
        })
        state.update(state="completed", completed_at=now(), cached_input_tokens=cached)
        write_json(state_path, state)
        print(json.dumps({"story_path": str(folder / STORY_NAME), "model_calls": 1,
                          "usage": usage, "finish_reason": finish, "cached_input_tokens": cached}, ensure_ascii=False))
        return 0
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError):
            http_status = exc.code
            with exc:
                try:
                    save_response(exc, folder, key)
                except (IncompleteRead, OSError):
                    pass
        state.update(state="needs_verification", error_type=type(exc).__name__, http_status=http_status,
                     finish_reason=finish,
                     received_story_chars=sum(map(len, content)), message="原请求已发出，核实后再决定是否补作")
        if isinstance(exc, ProviderResponseError):
            state["provider_error"] = exc.details
            if isinstance(exc.details, dict) and exc.details.get("code") == "service_unavailable":
                state.update(state="failed", retryable_provider_error=True,
                             message="服务明确返回暂时不可用；保留本次请求，有限等待后可在同批新增一次业务尝试")
        write_json(state_path, state)
        print(json.dumps(state, ensure_ascii=False), file=sys.stderr)
        return 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, help="同批逐字复用的公共前缀文件")
    parser.add_argument("--prompt", type=Path, help="本篇的必要需求或修订片段")
    parser.add_argument("--title", help="放在请求末尾的篇名")
    parser.add_argument("--output-dir", type=Path, help="该批目录下本篇独立输出目录")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--text-only", action="store_true",
                        help="素材已提供的纯文本写作/作者修订；不请求服务端联网工具，保留模型与high思考")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    key = PRIVATE_KEY.read_text(encoding="utf-8").strip() if PRIVATE_KEY.is_file() else ""
    if args.check:
        settings = {k: v for k, v in SETTINGS.items() if not (args.text_only and k == "tools")}
        print(json.dumps({"provider": "boft", "credential_available": bool(key), "settings": settings,
                          "model_calls": 0}, ensure_ascii=False, indent=2))
        return 0 if key else 1
    if args.output_dir is None:
        parser.error("需要--output-dir")
    folder = args.output_dir.resolve()
    state_path = folder / STATE_NAME
    try:
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("state") != "completed" or not (folder / STORY_NAME).is_file():
                raise ValueError("已有未确认调用或缺少原文，先核对原状态")
            print(json.dumps({"reused_existing_result": True, "story_path": str(folder / STORY_NAME),
                              "model_calls": 0}, ensure_ascii=False))
            return 0
        if not (args.prefix and args.prompt and args.title):
            raise ValueError("新请求需提供--prefix、--prompt和--title")
        prefix = args.prefix.read_bytes().decode("utf-8")
        request, prefix_id = request_for(prefix, args.prompt.read_text(encoding="utf-8"), args.title,
                                         text_only=args.text_only)
        if key and key in request["messages"][0]["content"]:
            raise ValueError("输入误含凭据")
        if not args.execute:
            print(json.dumps({"mode": "dry_run", "provider": "boft",
                              "settings": {k: v for k, v in request.items() if k != "messages"},
                              "cache_prefix_sha256": prefix_id, "title_at_end": True,
                              "credential_available": bool(key), "model_calls": 0}, ensure_ascii=False, indent=2))
            return 0
        if not key:
            raise ValueError("未找到已授权的 BOFT DS 凭据")
        legacy_settings = {k: v for k, v in request.items() if k != "messages"}
        legacy_settings.update(stream=True, stream_options={"include_usage": True})
        legacy_prefix_id = cache_prefix_sha256(legacy_settings, prefix + "\n\n")
        with lock_batch(folder.parent):
            check_batch(folder.parent, prefix_id, legacy_prefix_id=legacy_prefix_id)
            return run_request(folder, request, prefix_id, key)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
