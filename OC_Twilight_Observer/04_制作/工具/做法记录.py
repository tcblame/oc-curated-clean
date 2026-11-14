#!/usr/bin/env python3
"""做法记录：每生成一张图记下“怎么画的”，用户裁决后补上结果，统计哪种做法最容易被认可。

经验表（视觉经验.py）记的是“错在哪”；这里记的是“用了什么做法、结果如何”，
让自动推进在写新规格前先看统计：一次画几格、带哪些参考图、用哪种提示词写法，
选用户认可率最高的做法，失败了才换别的。

用法：
  做法记录.py 记 --task S008.xxx --version v016 --panels 2 --route 两格一张 \
      --refs 身份 服装 画风 场景 --writing zh-comic-v1 --ai 通过 --image 图片路径 [--note 一句话]
  做法记录.py 裁决 --task S008.xxx --version v016 --user 认可|退回|部分
  做法记录.py 统计 [--tag 关键词]
  做法记录.py 任务 <task_id>      # 这个任务历次做法和诊断，换做法前先看
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RECORDS_RELATIVE = Path("04_制作/经验/做法记录.jsonl")
SCHEMA = "twilight.visual-strategy/v1"
AI_RESULTS = ("通过", "未过", "未看")
USER_RESULTS = ("认可", "退回", "部分", "未看")
# 视觉用户反馈登记的 effective verdict → 做法记录里的用户结果
VERDICT_MAP = {"accepted": "认可", "rejected": "退回", "mixed": "部分"}


def records_path(root: Path) -> Path:
    return root.resolve() / RECORDS_RELATIVE


def load_records(root: Path) -> list[dict[str, Any]]:
    path = records_path(root)
    if not path.is_file():
        return []
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            if isinstance(item, dict) and item.get("schema") == SCHEMA:
                items.append(item)
    return items


def _append(root: Path, record: dict[str, Any]) -> dict[str, Any]:
    path = records_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"schema": SCHEMA, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record}
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def attempts(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """按 (task, version) 合并：做法来自“记”，用户结果取最后一次“裁决”。"""

    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in load_records(root):
        key = (item["task"], item["version"])
        if item["kind"] == "attempt":
            merged[key] = {**merged.get(key, {}), **item, "user": merged.get(key, {}).get("user", "未看")}
        elif item["kind"] == "verdict" and key in merged:
            merged[key]["user"] = item["user"]
    return merged


def record_attempt(root: Path, *, task: str, version: str, panels: int, route: str, refs: list[str],
                   writing: str, ai: str, image: str = "", note: str = "") -> dict[str, Any]:
    if ai not in AI_RESULTS:
        raise ValueError(f"--ai 只能是 {AI_RESULTS}")
    if panels < 1:
        raise ValueError("--panels 至少为 1")
    return _append(root, {"kind": "attempt", "task": task, "version": version, "panels": panels,
                          "route": route, "refs": sorted(set(refs)), "writing": writing, "ai": ai,
                          "image": image, "note": note})


def record_verdict(root: Path, *, task: str, version: str, user: str) -> dict[str, Any] | None:
    """登记用户结果；这次尝试没被“记”过就不补造做法，返回 None。"""

    if user not in USER_RESULTS:
        raise ValueError(f"--user 只能是 {USER_RESULTS}")
    if (task, version) not in attempts(root):
        return None
    return _append(root, {"kind": "verdict", "task": task, "version": version, "user": user})


def record_feedback(root: Path, spec: dict[str, Any], effective: str) -> dict[str, Any] | None:
    """视觉用户反馈登记完成后调用，把用户裁决自动接到做法记录上。"""

    user = VERDICT_MAP.get(effective)
    if user is None:
        return None
    return record_verdict(root, task=str(spec.get("task_id") or ""), version=str(spec.get("version") or ""), user=user)


def stats(root: Path, tag: str = "") -> list[dict[str, Any]]:
    """按“格数 + 路线 + 参考图组合”分组，给出 AI 通过率和用户认可率（部分算半个）。"""

    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for item in attempts(root).values():
        if tag and tag not in json.dumps(item, ensure_ascii=False):
            continue
        groups[(item["panels"], item["route"], "+".join(item["refs"]) or "无参考")].append(item)
    rows = []
    for (panels, route, refs), items in groups.items():
        judged = [item for item in items if item["user"] != "未看"]
        score = sum(1 if item["user"] == "认可" else 0.5 if item["user"] == "部分" else 0 for item in judged)
        rows.append({"panels": panels, "route": route, "refs": refs, "count": len(items),
                     "ai_pass": sum(item["ai"] == "通过" for item in items), "judged": len(judged),
                     "user_rate": round(score / len(judged), 2) if judged else None})
    rows.sort(key=lambda row: (-(row["user_rate"] if row["user_rate"] is not None else -1), -row["judged"]))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("记")
    rec.add_argument("--task", required=True)
    rec.add_argument("--version", required=True)
    rec.add_argument("--panels", type=int, required=True, help="这张图里画了几格")
    rec.add_argument("--route", required=True, help="例如：整页一次、两格一张、单格、三视图、方案对比页")
    rec.add_argument("--refs", nargs="*", default=[], help="上传了哪些参考：身份 服装 画风 场景 物件 修改目标")
    rec.add_argument("--writing", default="zh-comic-v1", help="提示词写法")
    rec.add_argument("--ai", required=True, choices=AI_RESULTS)
    rec.add_argument("--image", default="")
    rec.add_argument("--note", default="", help="一句话：这次换了什么、AI 自查看到什么")
    ver = sub.add_parser("裁决")
    ver.add_argument("--task", required=True)
    ver.add_argument("--version", required=True)
    ver.add_argument("--user", required=True, choices=USER_RESULTS)
    sta = sub.add_parser("统计")
    sta.add_argument("--tag", default="")
    one = sub.add_parser("任务")
    one.add_argument("task")
    args = parser.parse_args(argv)
    try:
        if args.command == "记":
            print(json.dumps(record_attempt(PROJECT_ROOT, task=args.task, version=args.version, panels=args.panels,
                                            route=args.route, refs=args.refs, writing=args.writing, ai=args.ai,
                                            image=args.image, note=args.note), ensure_ascii=False))
        elif args.command == "裁决":
            result = record_verdict(PROJECT_ROOT, task=args.task, version=args.version, user=args.user)
            print(json.dumps(result, ensure_ascii=False) if result else "这次尝试没有做法记录，未登记。")
        elif args.command == "统计":
            rows = stats(PROJECT_ROOT, args.tag)
            if not rows:
                print("还没有做法记录；按 AGENTS 默认：4 格一次成页，超过 4 格每张 2 格。")
            for row in rows:
                rate = "未有裁决" if row["user_rate"] is None else f"用户认可率 {row['user_rate']:.0%}（{row['judged']} 次裁决）"
                print(f"{row['panels']} 格｜{row['route']}｜参考：{row['refs']}｜共 {row['count']} 次，AI 通过 {row['ai_pass']}｜{rate}")
        else:
            for (task, version), item in sorted(attempts(PROJECT_ROOT).items()):
                if task == args.task:
                    print(f"{version}｜{item['panels']} 格 {item['route']}｜参考 {'+'.join(item['refs']) or '无'}"
                          f"｜AI {item['ai']}｜用户 {item['user']}｜{item.get('note', '')}")
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
