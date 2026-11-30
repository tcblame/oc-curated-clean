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
HANDOFF_INTRO = "按以下文字进度继续原任务，沿用原授权范围。"
HANDOFF_GUIDE = (
    "仅当本轮涉及尚未完成且已获授权的长任务时自动续接；单次图片问答正常结束。"
    "先停在安全交接点，把目标、授权、当前工作树、已完成项、待办和在途调用写入独立文字文件，图片只写路径。"
    "用后台命令执行 python3 .codex/visual_context.py handoff <本会话日志> <交接文件>。"
    "如果返回 continued 或 already_continued，就把新会话链接交给用户并结束本轮。"
    "如果只收到待核对状态，保留现有会话并核对回执。没有安全锚点时先询问是否切换。"
    "接续前后都从账本核对在途与完成项，避免重复派发。"
)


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
    parent_id: str | None = None


def read_context(path, verified_prefix=False):
    with Path(path).open(encoding="utf-8") as lines:
        first = json.loads(next(lines))
        if first.get("type") != "session_meta":
            raise ValueError("缺少会话元数据")
        meta = first["payload"]
        parent = meta.get("forked_from_id")
        result = Context(meta["id"], meta["cwd"], unresolved_prefix=bool(parent and not verified_prefix),
                         parent_id=parent)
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
    common = Path(git_common_dir(context.cwd)).resolve()
    if common != Path(git_common_dir(PROJECT)).resolve():
        raise ValueError("来源会话不属于新 OC")
    if context.parent_id and verified_fork(common, context.parent_id, context.thread_id):
        return read_context(path, verified_prefix=True)
    return context


def handoffs(common):
    db = sqlite3.connect(common / "oc-visual-handoffs.sqlite3", timeout=3)
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS handoffs (
            source TEXT PRIMARY KEY, anchor TEXT NOT NULL,
            destination TEXT UNIQUE, state TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0
        )
    """)
    return contextlib.closing(db)


def saved_handoff(common, source):
    if not (common / "oc-visual-handoffs.sqlite3").is_file():
        return None
    with handoffs(common) as db:
        return db.execute("SELECT * FROM handoffs WHERE source=?", (source,)).fetchone()


def verified_fork(common, source, destination):
    saved = saved_handoff(common, source)
    return bool(saved and saved["destination"] == destination and saved["verified"])


def claim_handoff(common, context):
    with handoffs(common) as db, db:
        return db.execute(
            "INSERT OR IGNORE INTO handoffs(source, anchor, state) VALUES (?, ?, 'fork_pending')",
            (context.thread_id, context.clean_anchor),
        ).rowcount == 1


def save_handoff(common, source, state, destination):
    with handoffs(common) as db, db:
        db.execute(
            "UPDATE handoffs SET state=?, destination=?, verified=1 WHERE source=?",
            (state, destination, source),
        )


def handoff_status(saved):
    destination = saved["destination"]
    action = "already_continued" if saved["state"] in {"continued", "completed"} else "handoff_pending"
    return {"action": action, "thread_id": destination, "state": saved["state"], "anchor": saved["anchor"]}


def main_handoff_hook(event, context):
    if not context.images:
        return {}
    kind = event["hook_event_name"]
    saved = saved_handoff(Path(git_common_dir(context.cwd)).resolve(), context.thread_id)
    if saved:
        if kind == "Stop":
            return {}
        notice = (
            f"本会话已有交接记录 {json.dumps(handoff_status(saved), ensure_ascii=False)}。"
            "如用户要求继续原任务，先核对该分支和在途工作，避免从本会话再次派发。"
        )
    elif context.clean_anchor:
        notice = f"{HANDOFF_GUIDE}\n本会话日志：{event['transcript_path']}"
    else:
        notice = (
            "仅当本轮涉及未完成的长任务时告知用户没有可验证的无图锚点。"
            f"{ASK_SWITCH} 先等确认。若本轮只是图片问答，正常结束。"
        )
    if kind == "Stop":
        return {} if event.get("stop_hook_active") else {"decision": "block", "reason": notice}
    return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": notice}}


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
    kind = event.get("hook_event_name")
    if kind not in {"PreToolUse", "UserPromptSubmit", "Stop"}:
        return {}
    if bool(event.get("agent_id")) != (kind == "PreToolUse"):
        return {}
    transcript = event.get("transcript_path")
    if not transcript or not Path(transcript).is_file():
        return {}
    context = project_context(transcript)
    if event.get("session_id") and event["session_id"] != context.thread_id:
        return {}
    if kind != "PreToolUse":
        return main_handoff_hook(event, context)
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


def verified_turns(fork, context):
    turns = fork.get("turns", [])
    return (
        fork.get("forkedFromId") == context.thread_id
        and fork.get("id") != context.thread_id
        and bool(turns)
        and turns[-1].get("id") == context.clean_anchor
        and not image_stats(turns)[0]
    )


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
    common = Path(git_common_dir(context.cwd)).resolve()
    saved = saved_handoff(common, context.thread_id)
    if saved:
        emit(handoff_status(saved))
        return
    server = AppServer(context.cwd)
    fork_id = None
    try:
        server.call("initialize", {"clientInfo": {"name": "oc_visual_context", "version": "1"}})
        server.send({"method": "initialized"})
        if not claim_handoff(common, context):
            emit(handoff_status(saved_handoff(common, context.thread_id)))
            return
        fork = server.call("thread/fork", {
            "threadId": context.thread_id, "lastTurnId": context.clean_anchor, "excludeTurns": False,
        })["thread"]
        fork_id = fork["id"]
        if not verified_turns(fork, context):
            raise ValueError("分支轮次无法确认无图")
        save_handoff(common, context.thread_id, "turn_pending", fork_id)
        turn = server.call("turn/start", {
            "threadId": fork_id,
            "input": [
                {"type": "text", "text": HANDOFF_INTRO + "\n\n" + text,
                 "text_elements": []},
            ],
        })["turn"]
        save_handoff(common, context.thread_id, "continued", fork_id)
        emit({"action": "continued", "thread_id": fork_id, "anchor": context.clean_anchor})
        status = server.wait_turn(turn["id"])
        save_handoff(common, context.thread_id, status, fork_id)
        emit({"action": "continuation_result", "thread_id": fork_id, "status": status})
    except (RuntimeError, queue.Empty, OSError, ValueError):
        saved = saved_handoff(common, context.thread_id)
        if saved:
            emit({"action": "handoff_pending", "state": saved["state"], "thread_id": fork_id})
        else:
            emit({"action": "ask_switch", "message": ASK_SWITCH, "fork_id": fork_id})
    finally:
        server.close()


def adopt(context, destination):
    """Register a verified handoff started before the deduplication ledger existed."""
    if not context.clean_anchor or destination.parent_id != context.thread_id:
        raise ValueError("来源会话或续接点不匹配")
    common = Path(git_common_dir(context.cwd)).resolve()
    saved = saved_handoff(common, context.thread_id)
    if saved:
        if saved["destination"] != destination.thread_id:
            raise ValueError("已有其他续接记录")
        emit(handoff_status(saved))
        return
    server = AppServer(context.cwd)
    try:
        server.call("initialize", {"clientInfo": {"name": "oc_visual_context", "version": "1"}})
        server.send({"method": "initialized"})
        fork = server.call("thread/read", {"threadId": destination.thread_id, "includeTurns": True})["thread"]
        turns = fork.get("turns", [])
        anchor_index = next(i for i, turn in enumerate(turns) if turn.get("id") == context.clean_anchor)
        following = turns[anchor_index + 1]
        if (not verified_turns({**fork, "turns": turns[:anchor_index + 1]}, context)
                or image_stats(following)[0]
                or not any(c.get("type") == "text" and c.get("text", "").startswith(HANDOFF_INTRO)
                           for item in following.get("items", []) if item.get("type") == "userMessage"
                           for c in item.get("content", []))):
            raise ValueError("无法验证原有交接")
        with handoffs(common) as db, db:
            db.execute(
                "INSERT INTO handoffs(source, anchor, destination, state, verified) VALUES(?, ?, ?, 'continued', 1)",
                (context.thread_id, context.clean_anchor, destination.thread_id),
            )
        emit(handoff_status(saved_handoff(common, context.thread_id)))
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
    existing = sub.add_parser("adopt")
    existing.add_argument("rollout")
    existing.add_argument("destination")
    sub.add_parser("hook")
    args = parser.parse_args()
    try:
        if args.command == "hook":
            emit(hook(json.load(sys.stdin)))
        else:
            context = project_context(args.rollout)
            if args.command == "handoff":
                handoff(context, args.progress)
            elif args.command == "adopt":
                adopt(context, project_context(args.destination))
            else:
                action = "fork_clean" if context.images and context.clean_anchor else "keep"
                if context.unresolved_prefix or context.images and not context.clean_anchor:
                    action = "ask_switch"
                emit({**asdict(context), "action": action, "rotate_visual_agent": rotation_needed(context)})
    except (KeyError, IndexError, ValueError, OSError, StopIteration, RuntimeError,
            queue.Empty, sqlite3.Error, subprocess.SubprocessError):
        if args.command == "hook":
            emit({})
        else:
            emit({"action": "ask_switch", "message": ASK_SWITCH})


if __name__ == "__main__":
    main()
