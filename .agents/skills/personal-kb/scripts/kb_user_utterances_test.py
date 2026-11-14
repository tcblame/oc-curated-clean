#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kb_user_utterances as ledger  # noqa: E402


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _codex_message(role: str, text: str, ts: str) -> dict:
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}}


def test_build_keeps_user_words_redacts_secrets_and_skips_subagents() -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        os.environ["PERSONAL_KB_ROOT"] = str(root / "kb")
        codex = root / "codex"
        _write(codex / "2026/09/22/user.jsonl", [
            {"type": "session_meta", "payload": {"id": "sess-user", "cwd": "/w/oc", "thread_source": "user"}},
            _codex_message("user", "<environment_context>注入内容</environment_context>", "2026-09-22T01:00:00Z"),
            _codex_message("assistant", "这是 S008 传送门控制 A v008。", "2026-09-22T01:01:00Z"),
            _codex_message("user", '不是这个传送门，不要。key 是 [REDACTED_AUTH]', "2026-09-22T01:02:00Z"),
            _codex_message("user", "S008 这个可以", "2026-09-22T02:00:00Z"),
        ])
        _write(codex / "2026/09/22/child.jsonl", [
            {"type": "session_meta", "payload": {"id": "sess-child", "cwd": "/w/oc", "thread_source": "subagent"}},
            _codex_message("user", "父 Agent 派发的任务单：不要改文件", "2026-09-22T01:03:00Z"),
        ])
        claude = root / "claude" / "-w-oc"
        _write(claude / "c1.jsonl", [
            {"type": "user", "timestamp": "2026-09-25T01:00:00Z", "message": {"content": "S008 卧室布局不对"}},
            {"type": "user", "isSidechain": True, "timestamp": "2026-09-25T01:01:00Z", "message": {"content": "侧链"}},
        ])
        try:
            target, count = ledger.build("/w/oc", codex_root=codex, claude_root=root / "claude")
            records = ledger.load(target)
        finally:
            os.environ.pop("PERSONAL_KB_ROOT", None)
        texts = [item["text"] for item in records]
        assert count == 3, texts
        assert not any("注入内容" in text or "任务单" in text or "侧链" in text for text in texts)
        rejection = next(item for item in records if "传送门" in item["text"])
        assert "sk-abc" not in rejection["text"] and "[已屏蔽]" in rejection["text"]
        assert "correction" in rejection["tags"]
        assert "v008" in rejection["context"]
        hits = ledger.search(records, ["S008"])
        assert [item["source"] for item in hits] == ["claude", "codex"]
        assert ledger.search(records, ["S008"], tag="approval")[0]["text"] == "S008 这个可以"


def main() -> int:
    test_build_keeps_user_words_redacts_secrets_and_skips_subagents()
    print("kb_user_utterances_test: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
