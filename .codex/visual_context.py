#!/usr/bin/env python3
"""Keep image-heavy Codex turns out of subsequent OC review requests."""

import argparse
import contextlib
import json
import queue
import re
import sqlite3
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
IMAGE_BUDGET = 6 * 1024**2
ASK_SWITCH = "当前会话已经包含图片，继续长跑可能反复上传旧图。要切换到只带文字进度的新会话吗？"
IMAGE_TYPES = {"input_image", "output_image", "image_url", "image", "localImage", "local_image"}
INLINE_IMAGE = re.compile(r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=]{32,}", re.I)
MARKDOWN_IMAGE = re.compile(r"!\[[^\]\n]*\]\(")


def image_stats(value):
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in IMAGE_TYPES or kind == "image_generation_call" and value.get("result"):
            raw = value.get("image_url") or value.get("url") or value.get("data") or value.get("result")
            if isinstance(raw, dict):
                raw = raw.get("url") or raw.get("image_url")
            if isinstance(raw, str):
                if ";base64," in raw:
                    return 1, len(raw.rsplit(";base64,", 1)[1])
                if value.get("data") or value.get("result"):
                    return 1, len(raw)
            return 1, 0
        values = value.values()
    elif isinstance(value, list):
        values = value
    elif isinstance(value, str):
        images = list(INLINE_IMAGE.finditer(value))
        return len(images), sum(len(match[0].partition(",")[2]) for match in images)
    else:
        return 0, 0
    count = size = 0
    for item in values:
        item_count, item_size = image_stats(item)
        count += item_count
        size += item_size
    return count, size


@dataclass
class Context:
    thread_id: str
    cwd: str
    images: int = 0
    image_bytes: int = 0
    clean_anchor: str | None = None
    unresolved_prefix: bool = False


def read_context(path):
    with Path(path).open(encoding="utf-8") as lines:
        first = json.loads(next(lines))
        if first.get("type") != "session_meta":
            raise ValueError("缺少会话元数据")
        meta = first["payload"]
        result = Context(meta["id"], meta["cwd"], unresolved_prefix=bool(meta.get("forked_from_id")))
        for line in lines:
            record = json.loads(line)
            payload = record["payload"]
            if record["type"] in {"response_item", "compacted"}:
                count, size = image_stats(payload)
                # Compaction can contain a second copy of the same image history.
                if record["type"] == "response_item" or not result.images:
                    result.images += count
                    result.image_bytes += size
            if (record["type"] == "event_msg" and payload.get("type") == "task_complete"
                    and not result.images and not result.unresolved_prefix):
                result.clean_anchor = payload.get("turn_id")
        return result


def git_common_dir(cwd):
    return subprocess.check_output(
        ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True, stderr=subprocess.DEVNULL, timeout=3,
    ).strip()


def project_context(path):
    context = read_context(path)
    if Path(git_common_dir(context.cwd)).resolve() != Path(git_common_dir(PROJECT)).resolve():
        raise ValueError("来源会话不属于新 OC")
    return context


def http_fallback(thread_id, database=None):
    database = database or Path.home() / ".codex/sqlite/logs_2.sqlite"
    if not database.is_file():
        return False
    try:
        with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            return db.execute(
                "SELECT 1 FROM logs WHERE thread_id=? AND target='codex_core::client' "
                "AND feedback_log_body LIKE '%falling back to HTTP%' LIMIT 1",
                (thread_id,),
            ).fetchone() is not None
    except sqlite3.Error:
        return False


def rotation_needed(context, next_bytes=0):
    return context.unresolved_prefix or bool(context.images and (
        not context.image_bytes or context.image_bytes + next_bytes >= IMAGE_BUDGET
        or http_fallback(context.thread_id)
    ))


def hook(event):
    if event.get("hook_event_name") != "PreToolUse" or not event.get("agent_id"):
        return {}
    transcript = event.get("transcript_path")
    if not transcript or not Path(transcript).is_file():
        return {}
    context = project_context(transcript)
    target = event.get("tool_input", {}).get("path")
    next_bytes = 0
    if isinstance(target, str):
        path = Path(event.get("tool_cwd") or event["cwd"]) / target
        if path.is_file():
            next_bytes = ((path.stat().st_size + 2) // 3) * 4
    if rotation_needed(context, next_bytes):
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "rotate_visual_agent：本读图会话需要换新。把已完成项、图片路径、"
                "文字结论和待办交回主 Agent，由主 Agent 从空上下文派一个新子 Agent。"
            ),
        }}
    return {}


class AppServer:
    def __init__(self, cwd):
        self.process = subprocess.Popen(
            ["codex", "app-server"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        )
        self.messages = queue.Queue()
        self.rpc_id = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                continue
        self.messages.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def receive(self, timeout):
        message = self.messages.get(timeout=timeout)
        if message is None:
            raise RuntimeError("App Server 已退出")
        return message

    def call(self, method, params):
        self.rpc_id += 1
        self.send({"id": self.rpc_id, "method": method, "params": params})
        while True:
            message = self.receive(20)
            if message.get("id") != self.rpc_id or "method" in message:
                continue
            if "error" in message:
                raise RuntimeError(f"{method} 失败：{message['error'].get('code')}")
            return message["result"]

    def wait_turn(self, turn_id):
        while True:
            message = self.receive(300)
            params = message.get("params", {})
            if "id" in message and "method" in message:
                self.send({
                    "id": message["id"],
                    "error": {"code": -32000, "message": "请在新会话中处理需要交互的请求"},
                })
            if message.get("method") == "turn/completed" and params.get("turn", {}).get("id") == turn_id:
                return params["turn"]["status"]

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=5)


def emit(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def handoff(context, progress):
    if not context.images and not context.unresolved_prefix:
        emit({"action": "keep"})
        return
    if not context.clean_anchor:
        emit({"action": "ask_switch", "message": ASK_SWITCH})
        return
    text = Path(progress).read_text(encoding="utf-8").strip()
    if not text or image_stats(text)[0] or MARKDOWN_IMAGE.search(text):
        raise ValueError("交接文件必须是非空文字，图片只列路径")
    server = AppServer(context.cwd)
    fork_id = None
    try:
        server.call("initialize", {"clientInfo": {"name": "oc_visual_context", "version": "1"}})
        server.send({"method": "initialized"})
        fork = server.call("thread/fork", {
            "threadId": context.thread_id, "lastTurnId": context.clean_anchor, "excludeTurns": False,
        })["thread"]
        fork_id = fork["id"]
        if fork.get("forkedFromId") != context.thread_id or fork_id == context.thread_id:
            raise ValueError("分支来源无法确认")
        turns = fork.get("turns", [])
        if not turns or turns[-1].get("id") != context.clean_anchor or image_stats(turns)[0]:
            raise ValueError("分支轮次无法确认无图")
        turn = server.call("turn/start", {
            "threadId": fork_id,
            "input": [
                {"type": "text", "text": "按以下文字进度继续原任务，沿用原授权范围。\n\n" + text,
                 "text_elements": []},
            ],
        })["turn"]
        emit({"action": "continued", "thread_id": fork_id, "anchor": context.clean_anchor})
        status = server.wait_turn(turn["id"])
        emit({"action": "continuation_result", "thread_id": fork_id, "status": status})
    except (RuntimeError, queue.Empty, OSError, ValueError):
        emit({"action": "ask_switch", "message": ASK_SWITCH, "fork_id": fork_id})
    finally:
        server.close()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("rollout")
    start = sub.add_parser("handoff")
    start.add_argument("rollout")
    start.add_argument("progress")
    sub.add_parser("hook")
    args = parser.parse_args()
    try:
        if args.command == "hook":
            emit(hook(json.load(sys.stdin)))
        else:
            context = project_context(args.rollout)
            if args.command == "handoff":
                handoff(context, args.progress)
            else:
                action = "fork_clean" if context.images and context.clean_anchor else "keep"
                if context.unresolved_prefix or context.images and not context.clean_anchor:
                    action = "ask_switch"
                emit({**asdict(context), "action": action, "rotate_visual_agent": rotation_needed(context)})
    except (KeyError, ValueError, OSError, StopIteration, subprocess.SubprocessError):
        if args.command == "hook":
            emit({})
        else:
            emit({"action": "ask_switch", "message": ASK_SWITCH})


if __name__ == "__main__":
    main()
