#!/usr/bin/env python3
"""生图经验表：把用户看图后的退回/认可沉淀成下次准备时的提醒。

KB 记录的是跨项目的长期结论；这里只记“这种写法/参考图在本项目画出来哪里不好、
下次该怎么做”。每条经验来自用户原话，``--user-feedback`` 登记裁决时自动追加，
``--prepare`` 按关键词挑出与当前任务相关的几条放进输出，编写规格的 Agent 看到后
先改规格再生成，而不是等用户第二次指出同一个问题。

用法：
  视觉经验.py list [关键词…]
  视觉经验.py rules            # 同类问题退回多次后自动升级的通用规则
  视觉经验.py brief <task_id|故事号>  # 按时间列出用户原话，连续退回 3 次时先拿它和用户对齐
  视觉经验.py add --problem "用户原话" --rule "下次怎么做" --tags 比例 三视图 [--cause ...]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LESSONS_RELATIVE = Path("04_制作/经验/生图经验.jsonl")
SCHEMA = "twilight.visual-lesson/v1"
MAX_LESSONS = 5

# 自动登记时从用户原话里识别标签；已有经验里出现过的标签也会加入词表。
BASE_VOCABULARY = (
    "比例", "腿", "小孩", "幼态", "三视图", "裙", "裙摆", "马尾", "发型", "帽子", "手", "手指",
    "脸", "眼睛", "正面", "背面", "侧面", "卧室", "厨房", "门", "传送门", "魔法门", "书包", "挂件",
    "双鱼佩", "背景", "场景", "布局", "机位", "字", "文字", "对白", "多格", "六格", "四格", "拼接",
    "参考图", "科技感", "漩涡", "方向", "左", "右", "服装", "校服", "魔法衣",
)


# 问题类型：同一类问题被用户退回达到 PROMOTE_AFTER 次，就不再只是“某张图的教训”，
# 而是升级为所有同类任务都要遵守的通用规则。requires 是升级后规格必须满足的写法。
PROMOTE_AFTER = 2
PATTERNS: dict[str, dict[str, Any]] = {
    "方位": {
        "match": r"左|右|背后|身后|前面|后面|方向|朝向|朝着|位置|正面与背面|中间|居中|边上",
        "rule": "多格页每一格都用 layout 写清每个主要人物和物件在画面的哪一侧、谁在谁前后、朝哪个方向（例：人物在画面右侧面朝右；传送门在人物身后、画面左侧）。",
        "requires": "layout",
    },
    "参考缺失": {
        "match": r"参考图少|少传|没传|纯文本|文字生成|传入了哪些参考图",
        "rule": "画面有未央的每张图都上传主用三视图作 identity-reference；换装前后分别上传对应服装参考；分批生成的多格，后一批也要上传前一批认可的图作服装和画风参考，不靠文字描述服装。",
        "requires": "identity-reference",
    },
    "比例": {
        "match": r"比例|腿|小孩|幼态|变长|变短",
        "rule": "画未央必须上传主用三视图作 identity-reference，并在人物段写头身比；单图格数不超过 4。",
    },
    "手部": {
        "match": r"手多|手错位|手指|多了只手|手臂",
        "rule": "action 写清每只手在做什么，避免项写“多余的手或手臂”；手指指向等细节设为 soft。",
    },
    "多余物件": {
        "match": r"不需要|不应该有|多了|不要.{0,6}(拿|带|有)",
        "rule": "用户说不要的物件写进 must_hide / 避免项，不只从描述里删掉。",
    },
    "一致性": {
        "match": r"一致|布局|同一|之前.{0,10}(成图|图)|复用",
        "rule": "已有地点/物件用世界台账 ID 带固定参考图，共用空间只写一次 scene_lock。",
    },
}


def classify(problem: str) -> list[str]:
    return [name for name, pattern in PATTERNS.items() if re.search(pattern["match"], problem or "")]


def promoted_rules(root: Path) -> list[dict[str, Any]]:
    """统计被退回/部分退回的经验属于哪类问题；次数达到阈值的类型升级为通用规则。"""

    counts: dict[str, list[str]] = {}
    for lesson in load_lessons(root):
        if lesson.get("verdict") == "accepted":
            continue
        for name in classify(str(lesson.get("problem") or "")):
            counts.setdefault(name, []).append(str(lesson["problem"]))
    return [
        {"type": name, "count": len(examples), "rule": PATTERNS[name]["rule"],
         "requires": PATTERNS[name].get("requires"), "examples": examples[-2:]}
        for name, examples in counts.items() if len(examples) >= PROMOTE_AFTER
    ]


def promoted_rule_violations(root: Path, spec: dict[str, Any]) -> list[str]:
    """新编译的规格必须满足已升级规则的写法要求；旧生产包不回溯。"""

    panels = [panel for panel in spec.get("panels", []) if isinstance(panel, dict)]
    errors = []
    for rule in promoted_rules(root):
        if rule["requires"] == "layout" and len(panels) > 1:
            missing = [panel["panel_id"] for panel in panels if not panel.get("layout")]
            if missing:
                errors.append(
                    f"“{rule['type']}”类问题已被退回 {rule['count']} 次，已升级为通用规则：{rule['rule']}"
                    f" 缺少 layout 的格：{'、'.join(missing)}。"
                )
        if rule["requires"] == "identity-reference":
            production = spec.get("production") or {}
            subject = " ".join([str((spec.get("user_intent") or {}).get("goal") or ""), str(production.get("composition") or "")]
                               + [str(panel.get("summary") or "") for panel in panels])
            design = spec.get("prompt_design")
            if isinstance(design, dict) and isinstance(design.get("page_brief"), str):
                subject += " " + design["page_brief"]
            refs = production.get("references") or []
            if "未央" in subject and not any(isinstance(ref, dict) and ref.get("role") == "identity-reference" for ref in refs):
                errors.append(f"“{rule['type']}”类问题已被退回 {rule['count']} 次，已升级为通用规则：{rule['rule']} 当前规格画未央却没有 identity-reference。")
    return errors


# 止损：同一任务连续被用户退回这么多次后，不再改提示词硬试，先和用户对齐要什么。
STOP_AFTER = 3


def rejection_streak(root: Path, task_id: str) -> tuple[int, str | None]:
    """同一 task_id 最近连续被退回（含部分认可）的次数，以及最后一次退回的时间。"""

    streak, last = 0, None
    for lesson in reversed([item for item in load_lessons(root) if (item.get("source") or {}).get("task_id") == task_id]):
        if lesson.get("verdict") == "accepted":
            break
        streak += 1
        last = last or lesson.get("ts")
    return streak, last


def alignment_issue(root: Path, spec: dict[str, Any]) -> str | None:
    """连续退回达到 STOP_AFTER 次时，新版本必须附上退回之后的用户对齐确认。"""

    streak, last = rejection_streak(root, str(spec.get("task_id") or ""))
    if streak < STOP_AFTER or not last:
        return None
    since = datetime.fromisoformat(last).timestamp()
    for item in spec.get("approval_evidence", []):
        if not isinstance(item, dict) or not str(item.get("claim", "")).startswith("对齐"):
            continue
        path = root.resolve() / str(item.get("path", ""))
        if path.is_file() and path.stat().st_mtime > since:
            return None
    return (f"这个任务已连续 {streak} 次被用户退回，先停下来对齐，不要再改提示词硬试。"
            f"用 `视觉经验.py brief {spec['task_id']}` 列出用户历次原话，整理成“我理解你要的是……”发给用户；"
            "用户确认后把确认原话存成文件，在 approval_evidence 加一项 kind=user-feedback、claim 以“对齐：”开头。"
            "如果问题是模型画不出来的结构，就向用户提议简化或改成文字设定。")


def lessons_path(root: Path) -> Path:
    return root.resolve() / LESSONS_RELATIVE


def load_lessons(root: Path) -> list[dict[str, Any]]:
    path = lessons_path(root)
    if not path.is_file():
        return []
    lessons = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            if isinstance(item, dict) and item.get("schema") == SCHEMA:
                lessons.append(item)
    return lessons


def _vocabulary(lessons: Iterable[dict[str, Any]]) -> set[str]:
    words = set(BASE_VOCABULARY)
    for lesson in lessons:
        words.update(str(tag) for tag in lesson.get("tags", []) if str(tag).strip())
    return words


def _story_tag(task_id: str) -> str | None:
    match = re.match(r"(S\d{3}|LOC-[A-Z0-9-]+|PROP-[A-Z0-9-]+)", task_id or "")
    return match.group(1) if match else None


def append_lesson(root: Path, lesson: dict[str, Any]) -> dict[str, Any] | None:
    """追加一条经验；同一来源事件只登记一次，返回写入的记录或 None。"""

    lessons = load_lessons(root)
    source = lesson.get("source") or {}
    if source.get("event_id") and any((item.get("source") or {}).get("event_id") == source["event_id"] for item in lessons):
        return None
    record = {
        "schema": SCHEMA,
        "id": lesson.get("id") or hashlib.sha256(
            json.dumps([lesson.get("problem"), source], ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12],
        "ts": lesson.get("ts") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "verdict": lesson.get("verdict", "rejected"),
        "tags": list(dict.fromkeys(str(tag) for tag in lesson.get("tags", []) if str(tag).strip())),
        "problem": str(lesson.get("problem") or "").strip(),
        "cause": str(lesson.get("cause") or "").strip(),
        "rule": str(lesson.get("rule") or "").strip(),
        "source": source,
    }
    if not record["problem"]:
        raise ValueError("经验必须包含用户原话 problem。")
    path = lessons_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def record_feedback_lesson(root: Path, spec: dict[str, Any], feedback: dict[str, Any], effective: str) -> dict[str, Any] | None:
    """用户裁决登记完成后调用：原话变成一条经验，规则可由反馈的 lesson 字段补充。

    没写 rule 的经验仍会在下次准备时提醒原话；写规格的 Agent 负责把它变成具体做法。
    """

    quote = str((feedback.get("evidence") or {}).get("quote") or "").strip()
    if not quote:
        return None
    extra = feedback.get("lesson") if isinstance(feedback.get("lesson"), dict) else {}
    tags = [tag for tag in _vocabulary(load_lessons(root)) if tag in quote]
    tags.extend(str(tag) for tag in extra.get("tags", []) if str(tag).strip())
    story = _story_tag(str(spec.get("task_id") or ""))
    if story:
        tags.append(story)
    for asset in (spec.get("prompt_design") or {}).get("assets", []) if isinstance(spec.get("prompt_design"), dict) else []:
        if isinstance(asset, dict) and asset.get("id"):
            tags.append(str(asset["id"]))
    return append_lesson(root, {
        "verdict": effective,
        "tags": tags,
        "problem": quote,
        "cause": extra.get("cause", ""),
        "rule": extra.get("rule", ""),
        "source": {
            "task_id": spec.get("task_id"),
            "version": spec.get("version"),
            "event_id": feedback.get("event_id"),
            "evidence": (feedback.get("evidence") or {}).get("path"),
        },
    })


def _task_text(spec: dict[str, Any]) -> str:
    parts: list[str] = [str(spec.get("task_id") or "")]
    intent = spec.get("user_intent") or {}
    parts.append(str(intent.get("goal") or ""))
    parts.extend(str(item) for item in intent.get("non_goals", []) + intent.get("success_test", []))
    production = spec.get("production") or {}
    parts.extend([str(production.get("composition") or ""), str(production.get("style") or "")])
    for panel in spec.get("panels", []):
        if isinstance(panel, dict):
            parts.extend(str(panel.get(key) or "") for key in ("summary", "shot", "action", "expression"))
    for ref in production.get("references", []):
        if isinstance(ref, dict):
            parts.append(str(ref.get("path") or ""))
    design = spec.get("prompt_design")
    if isinstance(design, dict):
        parts.append(json.dumps(design, ensure_ascii=False))
    if len(spec.get("panels", [])) > 1:
        parts.append("多格")
    return "\n".join(parts)


def relevant_lessons(root: Path, spec: dict[str, Any], limit: int = MAX_LESSONS) -> list[str]:
    """按标签命中数挑选经验；有具体做法的、最新的优先。只读，不写文件。"""

    text = _task_text(spec)
    general = [f"通用规则（“{rule['type']}”类问题已退回 {rule['count']} 次）：{rule['rule']}"
               for rule in promoted_rules(root)]
    scored = []
    for index, lesson in enumerate(load_lessons(root)):
        hits = [tag for tag in lesson.get("tags", []) if tag and tag in text]
        if not hits:
            continue
        scored.append((len(hits) + (1 if lesson.get("rule") else 0), index, lesson))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    result = []
    for _score, _index, lesson in scored[:limit]:
        line = f"用户说过“{lesson['problem']}”"
        if lesson.get("cause"):
            line += f"（原因：{lesson['cause']}）"
        line += f" → {lesson['rule']}" if lesson.get("rule") else " → 规格里要写明怎么避免。"
        result.append(line)
    return general + result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    lister = sub.add_parser("list", help="列出经验，可用关键词过滤")
    lister.add_argument("terms", nargs="*")
    sub.add_parser("rules", help="列出已升级的通用规则（同类问题被退回达到阈值）")
    briefer = sub.add_parser("brief", help="按时间列出某任务/故事的用户原话，用来和用户对齐")
    briefer.add_argument("terms", nargs="+", help="task_id、故事号或关键词")
    adder = sub.add_parser("add", help="手工补一条经验（例如用户在对话里总结的规律）")
    adder.add_argument("--problem", required=True, help="用户原话")
    adder.add_argument("--rule", required=True, help="下次怎么做")
    adder.add_argument("--cause", default="")
    adder.add_argument("--tags", nargs="+", required=True)
    adder.add_argument("--verdict", default="rejected", choices=("rejected", "accepted", "mixed"))
    adder.add_argument("--evidence", default="", help="原话出处，例如会话日期或证据文件")
    args = parser.parse_args(argv)
    if args.command == "brief":
        matched = [item for item in load_lessons(PROJECT_ROOT)
                   if all(term in json.dumps(item, ensure_ascii=False) for term in args.terms)]
        def said_on(lesson: dict[str, Any]) -> str:
            # 从聊天记录补登的旧经验，ts 是补登时间；用户实际说话的日期在证据里。
            found = re.search(r"20\d\d-\d\d-\d\d", str((lesson.get("source") or {}).get("evidence") or ""))
            return found.group(0) if found else lesson.get("ts", "")[:10]

        for item in sorted(matched, key=said_on):
            source = item.get("source") or {}
            print(f"{said_on(item)} [{item['verdict']}] {source.get('version') or ''} 用户说：{item['problem']}")
            if item.get("rule"):
                print(f"    当时的对策：{item['rule']}")
        streak, _ = rejection_streak(PROJECT_ROOT, args.terms[0])
        if streak:
            print(f"连续退回 {streak} 次（达到 {STOP_AFTER} 次必须先对齐）。")
        return 0
    if args.command == "rules":
        for rule in promoted_rules(PROJECT_ROOT):
            print(f"[{rule['type']}] 已退回 {rule['count']} 次：{rule['rule']}")
        return 0
    if args.command == "list":
        for lesson in load_lessons(PROJECT_ROOT):
            blob = json.dumps(lesson, ensure_ascii=False)
            if all(term in blob for term in args.terms):
                print(f"[{lesson['verdict']}] {'/'.join(lesson['tags'])}：{lesson['problem']}")
                if lesson.get("rule"):
                    print(f"    → {lesson['rule']}")
        return 0
    record = append_lesson(PROJECT_ROOT, {
        "verdict": args.verdict, "tags": args.tags, "problem": args.problem,
        "cause": args.cause, "rule": args.rule, "source": {"evidence": args.evidence},
    })
    print(json.dumps(record, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
