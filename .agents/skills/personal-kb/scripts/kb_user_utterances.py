#!/usr/bin/env python3
"""用户原话台账：从本地会话记录抽取用户说过的话，按故事号/关键词检索。

长期 KB 只保存经过整理的结论，用户在对话里随口说的纠正（“不是这个传送门”
“卧室用之前那两张”）大多没有进入 KB，于是新会话记不住。本工具直接把原话
建成台账，检索时返回原话、时间、会话号和上一条助手回复摘要，最新的在前。

- build：扫描 Codex 与 Claude Code 的本地会话，重建台账（幂等、离线）。
- search：所有关键词都命中才返回；故事号等锚点按原样匹配。

台账写在 ``storage/user_utterances/``，受 storage 的 Git 忽略规则保护；
写入前会屏蔽形如密钥、令牌的字符串。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kb_lib import personal_kb_root_dir  # noqa: E402

DEFAULT_WORKSPACE = "/home/tcbl/oc"
CODEX_SESSIONS = Path(os.path.expanduser("~/.codex/sessions"))
CLAUDE_PROJECTS = Path(os.path.expanduser("~/.claude/projects"))

SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\"?\s*[:=]\s*\"?)[^\s\",]{6,}"),
)
# 注入的规则文本、命令回显和中断提示不是用户原话。
NOISE_PREFIXES = ("<", "# AGENTS.md", "tcbl@", "■ ", "Caveat:", "[Request interrupted")
CORRECTION_MARKERS = ("不对", "不是", "错", "有问题", "不要", "别", "改为", "改成", "换成", "重新", "还是")
APPROVAL_MARKERS = ("可以", "对了", "没问题", "很好", "完美", "就这样", "对的", "这个就对", "合适")
ANCHOR_RE = re.compile(r"\b(?:S\d{3}|v\d{3}|P\d(?:-P\d)?)\b|图[一二三四五六1-6]", re.I)


def redact(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(lambda m: (m.group(1) if m.groups() else "") + "[已屏蔽]", text)
    return text


def is_noise(text: str) -> bool:
    stripped = text.strip()
    return not stripped or stripped.startswith(NOISE_PREFIXES) or len(stripped) > 6000


def own_words(text: str) -> str:
    """去掉用户粘贴回来的长段助手输出，只保留用户自己写的部分。

    用户常把助手回复或文件路径贴回来再补一句意见；粘贴段多为缩进行或
    Markdown 列表。只在前 400 字里判断态度，避免粘贴内容误打标签。
    """

    lines = [line for line in text.splitlines() if line.strip()]
    own = [line for line in lines if not line.startswith(("  ", "\t", "- ", "• ", "|", "#"))]
    return "\n".join(own)[:400]


def classify(text: str) -> list[str]:
    head = own_words(text)
    tags = []
    if any(marker in head for marker in CORRECTION_MARKERS):
        tags.append("correction")
    if any(marker in head for marker in APPROVAL_MARKERS):
        tags.append("approval")
    if len(text) > 600 and len(head) < len(text) * 0.3:
        tags.append("pasted")
    return tags


def _record(source: str, session: str, ts: str, text: str, context: str) -> dict[str, Any]:
    text = redact(text.strip())
    return {
        "ts": ts,
        "source": source,
        "session": session,
        "text": text,
        "anchors": sorted({match.group(0).upper() for match in ANCHOR_RE.finditer(text)}),
        "tags": classify(text),
        "context": redact(" ".join(context.split()))[-300:],
    }


def iter_codex(root: Path, workspace: str) -> Iterator[dict[str, Any]]:
    for path in sorted(glob.glob(str(root / "*/*/*/*.jsonl"))):
        try:
            handle = open(path, encoding="utf-8")
        except OSError:
            continue
        with handle:
            try:
                meta = json.loads(handle.readline()).get("payload", {})
            except (json.JSONDecodeError, AttributeError):
                continue
            # 只收用户亲自开的会话；子 Agent 的“用户消息”是父 Agent 写的任务单。
            if meta.get("thread_source") == "subagent" or not str(meta.get("cwd") or "").startswith(workspace):
                continue
            session = str(meta.get("id") or Path(path).stem)
            last_assistant = ""
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = row.get("payload") or {}
                if row.get("type") != "response_item" or payload.get("type") != "message":
                    continue
                texts = [c.get("text", "") for c in payload.get("content", []) if isinstance(c, dict)]
                if payload.get("role") == "assistant":
                    last_assistant = " ".join(texts) or last_assistant
                elif payload.get("role") == "user":
                    for text in texts:
                        if not is_noise(text):
                            yield _record("codex", session, str(row.get("timestamp") or ""), text, last_assistant)


def _claude_texts(content: Any) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    return []


def iter_claude(root: Path, workspace: str) -> Iterator[dict[str, Any]]:
    project_dir = root / ("-" + workspace.strip("/").replace("/", "-"))
    for path in sorted(project_dir.glob("*.jsonl")):
        last_assistant = ""
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("isSidechain"):
                    continue
                message = row.get("message") or {}
                texts = _claude_texts(message.get("content"))
                if row.get("type") == "assistant":
                    last_assistant = " ".join(texts) or last_assistant
                elif row.get("type") == "user":
                    for text in texts:
                        if not is_noise(text):
                            yield _record("claude", path.stem, str(row.get("timestamp") or ""), text, last_assistant)


def ledger_path(workspace: str) -> Path:
    name = Path(workspace).name or "workspace"
    return personal_kb_root_dir() / "user_utterances" / f"{name}.jsonl"


def build(workspace: str, *, codex_root: Path = CODEX_SESSIONS, claude_root: Path = CLAUDE_PROJECTS) -> tuple[Path, int]:
    records: dict[tuple[str, str], dict[str, Any]] = {}
    for record in (*iter_codex(codex_root, workspace), *iter_claude(claude_root, workspace)):
        # 同一句话在“重新继续”后常被重放，按原文+分钟去重。
        records.setdefault((record["text"], record["ts"][:16]), record)
    ordered = sorted(records.values(), key=lambda item: item["ts"])
    target = ledger_path(workspace)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        for record in ordered:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    os.replace(temporary, target)
    return target, len(ordered)


def search(records: Iterable[dict[str, Any]], terms: list[str], *, tag: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    lowered = [term.lower() for term in terms]
    hits = [
        record for record in records
        if all(term in record["text"].lower() for term in lowered)
        and (tag is None or tag in record.get("tags", []))
    ]
    # 用户亲口说的短句优先于粘贴回来的长段落，同类中最新在前。
    hits.sort(key=lambda item: ("pasted" in item.get("tags", []), _neg_ts(item["ts"])))
    return hits[:limit]


def _neg_ts(ts: str) -> tuple[int, ...]:
    return tuple(-ord(char) for char in ts)


def load(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", default=DEFAULT_WORKSPACE)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="从本地会话重建台账")
    finder = sub.add_parser("search", help="检索用户原话，最新在前")
    finder.add_argument("terms", nargs="+")
    finder.add_argument("--tag", choices=("correction", "approval"))
    finder.add_argument("--limit", type=int, default=20)
    finder.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "build":
        target, count = build(args.workspace)
        print(f"{count} 条用户原话 -> {target}")
        return 0
    records = load(ledger_path(args.workspace))
    if not records:
        print("台账为空；先运行 build。", file=sys.stderr)
        return 2
    hits = search(records, args.terms, tag=args.tag, limit=args.limit)
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0
    print(f"# {len(hits)} 条（台账共 {len(records)} 条，最新在前）")
    for record in hits:
        tags = ",".join(record.get("tags", [])) or "-"
        print(f"\n[{record['ts'][:16]}] {record['source']}:{record['session'][:8]} {tags}")
        print(record["text"][:800])
        if record.get("context"):
            print(f"  ↳ 上一条助手回复：…{record['context'][-160:]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
