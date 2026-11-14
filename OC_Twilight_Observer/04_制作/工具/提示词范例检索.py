#!/usr/bin/env python3
"""从本地 Labnana 公开提示词快照中找相似写法，供编写 TaskSpec 时借鉴。

快照在工作区 ``tmp/``（Git 忽略），只读；本工具不联网、不调用模型。
输出的是别人的公开写法，借鉴结构和措辞，不整段照抄进生产 Prompt。

用法：
  提示词范例检索.py 四格 表情 眼神
  提示词范例检索.py 分镜 同一角色 --min-refs 1 --top 3
  提示词范例检索.py --type 三视图 裙摆
  提示词范例检索.py --type 编辑 --top 3

按类型套用的模板见 .agents/skills/visual-production/references/生图写法手册.md。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
# 纳入 Git 的全字段快照；tmp/ 下的副本可能被清理，只作兜底。
DEFAULT_CORPUS = (Path(__file__).resolve().parents[1] / "能力探针" / "生图方法与提示词研究_20260901"
                  / "Labnana_GPT-Image-2.5-Sunburst_20260922" / "全字段快照.jsonl")
FALLBACK_CORPUS = WORKSPACE / "tmp" / "labnana_gpt_image_2_5_sunburst_20260922.jsonl"
# 与写法手册的分类统计一致。
TYPES = {
    "多格": r"四格|分镜|漫画|分格|宫格",
    "三视图": r"三视图|设定图|正视图|多视图",
    "编辑": r"(对|把|将)图[一1].{0,20}(修改|改为|改成|替换)|只修改|仅修改|保持.{0,12}不变",
    "场景": r"场景|背景|房间|卧室|室内|街道",
    "表情包": r"表情包|Q版|q版",
}
# 这些尾巴在快照里重复出现数百次，不代表该条写法有特色。
BOILERPLATE = re.compile(r"请规避繁复的细微纹理.*?打造干净的画面观感。", re.S)


def load_corpus(path: Path) -> list[dict]:
    seen: set[str] = set()
    items: list[dict] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            prompt = str(row.get("prompt") or "").strip()
            if not prompt or prompt in seen:
                continue
            seen.add(prompt)
            items.append({
                "id": row.get("id"),
                "prompt": prompt,
                "refs": len(row.get("referenceImageUrls") or []),
                "aspect": row.get("aspectRatio"),
            })
    return items


def score(prompt: str, terms: list[str]) -> int:
    """每个查询词都命中才入选；命中次数越多越靠前，过长的样本略降权。"""

    lowered = prompt.lower()
    counts = [lowered.count(term.lower()) for term in terms]
    if not all(counts):
        return 0
    return sum(min(count, 5) for count in counts) * 100 - len(prompt) // 100


def search(items: list[dict], terms: list[str], *, top: int, min_refs: int, kind: str | None = None) -> list[dict]:
    ranked = []
    pattern = re.compile(TYPES[kind]) if kind else None
    for item in items:
        if item["refs"] < min_refs:
            continue
        if pattern and not pattern.search(item["prompt"]):
            continue
        value = score(item["prompt"], terms) if terms else 100 - len(item["prompt"]) // 100
        if value > 0:
            ranked.append((value, item))
    ranked.sort(key=lambda pair: -pair[0])
    return [item for _, item in ranked[:top]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("terms", nargs="*", help="全部命中的关键词，例如：四格 表情")
    parser.add_argument("--type", choices=sorted(TYPES), help="只看某一类样本")
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("--min-refs", type=int, default=0, help="至少带几张参考图")
    parser.add_argument("--chars", type=int, default=900, help="每条最多显示字数")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    args = parser.parse_args(argv)
    if not args.terms and not args.type:
        parser.error("至少给一个关键词或 --type")
    if not args.corpus.is_file() and args.corpus == DEFAULT_CORPUS and FALLBACK_CORPUS.is_file():
        args.corpus = FALLBACK_CORPUS
    if not args.corpus.is_file():
        print(f"错误：找不到提示词快照 {args.corpus}", file=sys.stderr)
        return 2
    items = load_corpus(args.corpus)
    results = search(items, args.terms, top=args.top, min_refs=args.min_refs, kind=args.type)
    print(f"# {len(results)} 条（共 {len(items)} 条去重样本）")
    for item in results:
        body = BOILERPLATE.sub("", item["prompt"]).strip()
        clipped = body if len(body) <= args.chars else body[: args.chars] + "……"
        print(f"\n## {item['id']}  参考图 {item['refs']} 张  比例 {item['aspect']}  {len(item['prompt'])} 字")
        print(clipped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
