#!/usr/bin/env python3
"""项目总览：每个故事、每个资产现在哪张算数，哪些图因为资产改版已经过时。

项目会不断迭代：书包改了几十版、同一故事画了几十张，靠记忆分不清哪张是
定稿、哪张图里还是旧书包。本工具只读汇总注册表与世界台账，写出一页总览：

- 故事：用户认可 / 待用户看 / 比较像但有问题 / 已退回 的数量；
- 过时：图里用到的物件或地点在台账里已换了定稿图（有依赖记录的按实际参考图判断，
  没有记录的旧图按“故事提到该物件且生成早于定稿日期”判断，标为“可能”）；
- 资产：台账每项当前定稿图、定稿日期和为它生成过多少张图。

用法：项目总览.py        # 写出 04_制作/项目总览.md，并打印路径
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
import json
from pathlib import Path

import 视觉状态 as assets

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LEDGER = Path("03_资产/世界台账.json")
OUTPUT = Path("04_制作/项目总览.md")
# 角色本人由用户直接看图判断；这里只追踪会被改版的物件、地点和服装。
TRACKED_KINDS = {"object", "location", "outfit"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def _day(path: Path) -> date | None:
    return date.fromtimestamp(path.stat().st_mtime) if path.is_file() else None


def ledger_assets(root: Path) -> list[dict]:
    result = []
    for entry in json.loads((root / LEDGER).read_text(encoding="utf-8"))["entries"]:
        if entry.get("kind") not in TRACKED_KINDS or not entry.get("reference"):
            continue
        reference = root / entry["reference"]
        # 资产目录：参考图路径里以台账 ID 开头的那一层；故事里的借用图没有独立目录。
        parts = Path(entry["reference"]).parts
        cut = next((i for i, part in enumerate(parts) if part.startswith(entry["id"])), None)
        directory = "/".join(parts[:cut + 1]) + "/" if cut is not None else None
        since = _day(reference)
        # 定稿图之前还画过更早的版本，才算“改过版”；只画过一版的资产不会让旧图过时。
        redesigned = bool(directory and since and any(
            path.suffix.lower() in IMAGE_SUFFIXES and _day(path) < since
            for path in (root / directory).rglob("*")))
        result.append({
            "id": entry["id"], "name": entry["name"], "status": entry.get("status", ""),
            "reference": entry["reference"],
            "reference_sha": assets.sha256_file(reference) if reference.is_file() else None,
            "since": since, "directory": directory, "redesigned": redesigned,
            "words": [entry["id"]] + [alias for alias in entry.get("aliases", []) if len(alias) >= 2],
        })
    return result


def _story_text(root: Path, story: str, cache: dict[str, str]) -> str:
    if story not in cache:
        folder = root / "02_故事" / story
        cache[story] = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in sorted(folder.glob("*.md")))
    return cache[story]


def outdated_assets(root: Path, entry: dict, tracked: list[dict], cache: dict[str, str]) -> list[str]:
    """返回这张图里已经过时的资产说明；空列表表示没发现过时。"""

    path = root / entry["path"]
    made = _day(path)
    deps = entry.get("dependencies") or []
    notes = []
    for asset in tracked:
        if asset["since"] is None or not asset["directory"]:
            continue
        if deps:
            used = [dep for dep in deps if str(dep.get("path", "")).startswith(asset["directory"])]
            current = any(dep.get("path") == asset["reference"]
                          or str(dep.get("sha256", "")).upper() == (asset["reference_sha"] or "") for dep in used)
            if used and not current:
                notes.append(f"{asset['name']}用的是旧版参考（现定稿 {asset['since']:%m-%d}）")
        elif asset["redesigned"] and made and made < asset["since"]:
            story = entry["path"].split("/")[1]
            if any(word in _story_text(root, story, cache) for word in asset["words"]):
                notes.append(f"{asset['name']}可能是旧设计（本图 {made:%m-%d}，定稿 {asset['since']:%m-%d}）")
    return notes


def build(root: Path) -> str:
    registry = assets.load_registry(root)["assets"]
    tracked = ledger_assets(root)
    cache: dict[str, str] = {}
    counts: dict[str, Counter] = defaultdict(Counter)
    details: dict[str, list[str]] = defaultdict(list)
    for entry in registry:
        parts = entry["path"].split("/")
        if parts[0] != "02_故事" or len(parts) < 3 or not (root / entry["path"]).is_file():
            continue
        story = parts[1]
        verdict = entry.get("user_verdict")
        if verdict == "accepted" or entry.get("status") == "user_accepted":
            kind = "用户认可"
        elif verdict == "mixed":
            kind = "有问题"
        elif entry.get("status") == "rejected" or verdict == "rejected":
            counts[story]["已退回"] += 1
            continue
        else:
            kind = "待你看"
        counts[story][kind] += 1
        for note in outdated_assets(root, entry, tracked, cache):
            details[story].append(f"{kind}｜{parts[-1]}：{note}")

    lines = ["# 项目总览", "",
             "由 `04_制作/工具/项目总览.py` 自动生成，只读汇总，不改任何图片。登记裁决或生成新图后重跑即可更新。", "",
             "## 故事", "", "| 故事 | 用户认可 | 待你看 | 比较像但有问题 | 已退回 | 图里有过时资产 |", "|---|---|---|---|---|---|"]
    for story in sorted(counts):
        c = counts[story]
        lines.append(f"| {story} | {c['用户认可']} | {c['待你看']} | {c['有问题']} | {c['已退回']} | {len(details.get(story, []))} |")
    lines += ["", "## 过时明细", "",
              "“旧版参考”按图的实际参考图判断；“可能”是没有参考记录的旧图，按故事提到该物件且生成早于定稿日期推断，需要看图确认。", ""]
    for story in sorted(details):
        lines.append(f"### {story}")
        lines.extend(f"- {item}" for item in details[story])
        lines.append("")
    lines += ["## 资产定稿（世界台账）", "", "| ID | 名称 | 台账状态 | 定稿图日期 | 为它生成过 | 当前定稿图 |", "|---|---|---|---|---|---|"]
    for asset in tracked:
        made = sum(1 for entry in registry if entry["path"].startswith(asset["directory"])) if asset["directory"] else "—"
        since = f"{asset['since']:%Y-%m-%d}" if asset["since"] else "无图"
        lines.append(f"| {asset['id']} | {asset['name']} | {asset['status']} | {since} | {made} | {Path(asset['reference']).name} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    (PROJECT_ROOT / OUTPUT).write_text(build(PROJECT_ROOT), encoding="utf-8")
    print((PROJECT_ROOT / OUTPUT).resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
