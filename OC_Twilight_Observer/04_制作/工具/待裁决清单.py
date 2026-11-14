#!/usr/bin/env python3
"""AI 判通过、用户还没看过的图：列成编号清单，用户一句话批量裁决。

AI 审核通过后被用户看过的图大多被退回，没有用户裁决就无法判断哪种写法有效。
本工具把这些图集中列出，用户按编号回复“1 3 可以，2 5 不行”后一次登记。

用法：
  待裁决清单.py list [--scope 故事|资产]   # 写出 04_制作/待裁决清单.md 与编号索引；默认只列故事成图
  待裁决清单.py apply --evidence 证据.md --quote "用户原话" --accept 1 3 --reject 2 5 [--mixed 4] [--rule "下次怎么做"]

--mixed 表示“比较像但有问题”：图片留在原处，登记为部分认可且不可直接复用。
退回和部分认可的原话同时写入生图经验表，下次准备同类任务时提醒。
移动图片只改世界台账这类仍在使用的指针；旧任务的历史记录保持原样。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import hashlib

import 视觉状态 as assets
from 视觉经验 import BASE_VOCABULARY, append_lesson

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCOPES = {"故事": ("02_故事/",), "资产": ("03_资产/",)}
LIST_MD = Path("04_制作/待裁决清单.md")
LIST_INDEX = Path("04_制作/待裁决清单.json")


def pending_images(root: Path, scope: str = "故事") -> list[dict]:
    # 临时文件、参考板、能力探针、归档都是中间产物，不需要用户逐张裁决。
    items = []
    for entry in assets.load_registry(root)["assets"]:
        if entry.get("status") != "ai_accepted" or entry.get("user_verdict") not in (None, "", "pending"):
            continue
        if not entry["path"].startswith(SCOPES[scope]):
            continue
        path = root / entry["path"]
        if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            items.append({"path": entry["path"], "sha256": entry.get("image_sha256")})
    return sorted(items, key=lambda item: item["path"])


def write_list(root: Path, scope: str = "故事") -> list[dict]:
    items = pending_images(root, scope)
    for number, item in enumerate(items, 1):
        item["number"] = number
    lines = ["# 待你裁决的图（AI 判通过，你还没看过）", "",
             "按编号回复即可，例如：“1 3 可以，2 5 不行，其余先不管”。", ""]
    group = None
    for item in items:
        story = item["path"].split("/")[1] if "/" in item["path"] else ""
        if story != group:
            group = story
            lines += ["", f"## {story}"]
        lines.append(f"{item['number']}. {(root / item['path']).resolve()}")
    (root / LIST_MD).write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / LIST_INDEX).write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return items


def _mark_mixed(root: Path, relative: str, reason: str) -> None:
    registry = assets.load_registry(root)
    entry = assets.registry_index(registry)[relative]
    entry["user_verdict"] = "mixed"
    entry["user_evidence"] = reason
    entry["dependency_state"] = "stale"
    entry["dependency_stale_reason"] = "用户认为比较像但有问题；只可按反馈范围另行确认复用。"
    assets.save_registry(root, registry)


def apply(root: Path, evidence: Path, quote: str, accept: list[int], reject: list[int],
          mixed: list[int] = (), rule: str = "", tags: list[str] = ()) -> list[str]:
    evidence_path = (root / evidence).resolve()
    if quote not in evidence_path.read_text(encoding="utf-8"):
        raise ValueError("用户原话不在证据文件中。")
    if len(set(accept) | set(reject) | set(mixed)) != len(accept) + len(reject) + len(mixed):
        raise ValueError("同一编号只能有一种裁决。")
    index = {item["number"]: item for item in json.loads((root / LIST_INDEX).read_text(encoding="utf-8"))}
    reason = f"用户批量裁决：{quote}；证据 {assets.project_relative(root, evidence_path)}"
    live_pointers = [path for path in (root / "03_资产/世界台账.json",) if path.is_file()]
    done = []
    for number, status in ([(n, "user_accepted") for n in accept] + [(n, "rejected") for n in reject]
                           + [(n, "mixed") for n in mixed]):
        item = index.get(number)
        if item is None:
            raise ValueError(f"清单里没有编号 {number}。")
        source = root / item["path"]
        if not source.is_file() or assets.sha256_file(source) != item["sha256"]:
            raise ValueError(f"编号 {number} 的图片已变化或移动，请重新 list。")
        if status == "mixed":
            _mark_mixed(root, item["path"], reason)
            done.append(f"{number} → 部分认可，留在 {item['path']}")
            continue
        target, _ = assets.archive_asset(root, source, status, user_evidence=reason, reference_paths=live_pointers)
        done.append(f"{number} → {assets.project_relative(root, target)}")
    if reject or mixed:
        stories = {index[n]["path"].split("/")[1].split("_")[0] for n in list(reject) + list(mixed)}
        append_lesson(root, {
            "verdict": "rejected" if reject and not mixed else "mixed",
            "tags": [word for word in BASE_VOCABULARY if word in quote] + sorted(stories) + list(tags),
            "problem": quote, "rule": rule,
            "source": {"event_id": "checklist-" + hashlib.sha256(quote.encode("utf-8")).hexdigest()[:12],
                       "evidence": assets.project_relative(root, evidence_path)},
        })
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    lister = sub.add_parser("list")
    lister.add_argument("--scope", choices=sorted(SCOPES), default="故事")
    applier = sub.add_parser("apply")
    applier.add_argument("--evidence", type=Path, required=True, help="保存用户原话的项目内文件")
    applier.add_argument("--quote", required=True)
    applier.add_argument("--accept", type=int, nargs="*", default=[])
    applier.add_argument("--reject", type=int, nargs="*", default=[])
    applier.add_argument("--mixed", type=int, nargs="*", default=[], help="比较像但有问题：留在原处，登记部分认可")
    applier.add_argument("--rule", default="", help="下次怎么做，写入经验表")
    applier.add_argument("--tags", nargs="*", default=[])
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            items = write_list(PROJECT_ROOT, args.scope)
            print(f"{len(items)} 张待裁决")
            print((PROJECT_ROOT / LIST_MD).resolve())
        else:
            print("\n".join(apply(PROJECT_ROOT, args.evidence, args.quote, args.accept, args.reject,
                                  args.mixed, args.rule, args.tags)))
        return 0
    except (OSError, ValueError, assets.VisualStatusError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
