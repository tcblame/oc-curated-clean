#!/usr/bin/env python3
"""世界台账：让卧室、书包、魔法门这类反复出现的东西每次都长得一样。

一个条目 = 一段画面描述 + 一张固定参考图 + 一句世界观解释。TaskSpec 只写
``prompt_design.assets: [{"id": "LOC-WY-BEDROOM-001"}]``，``--prepare`` 就会：

* 把参考图按条目的 role/purpose/禁止继承 追加进上传列表（已手写的同一路径不重复）；
* 把画面描述编进 Prompt 的“固定设定”段，同一件东西不需要每个规格重写一遍。

遇到台账里没有的新地点/新物件，先 ``find`` 确认确实没有，再用 ``add`` 补一条
provisional 条目（写清它在世界观里为什么存在），生成出参考图并经用户认可后
``approve`` 升级。provisional 条目也可以被引用，这样同一个新场景在下一个故事
里仍然一致，但不会被当成已批准 Canon。

用法：
  世界台账.py find 卧室 门
  世界台账.py add --id LOC-XXX --kind location --name 名称 --look 画面描述 --world 世界观解释 [--alias 别名…]
  世界台账.py set-reference --id LOC-XXX --path 图片路径 --role scene-reference --purpose 用途
  世界台账.py approve --id LOC-XXX --evidence 用户认可的证据文件
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LEDGER_RELATIVE = "03_资产/世界台账.json"
SCHEMA = "twilight.world-ledger/v1"
KINDS = {"character", "outfit", "location", "object"}
REFERENCE_ROLES = {"identity-reference", "object-reference", "scene-reference"}
ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9-]{2,63}$")


class LedgerError(ValueError):
    pass


def ledger_path(root: Path) -> Path:
    return root.resolve() / LEDGER_RELATIVE


def load_ledger(root: Path) -> dict[str, Any]:
    path = ledger_path(root)
    if not path.is_file():
        return {"schema": SCHEMA, "entries": []}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("entries"), list):
        raise LedgerError(f"世界台账格式无效：{path}")
    return data


def save_ledger(root: Path, data: dict[str, Any]) -> None:
    path = ledger_path(root)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
    os.replace(temporary, path)


def index(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in data["entries"] if isinstance(entry, dict) and entry.get("id")}


def find(data: dict[str, Any], terms: list[str]) -> list[dict[str, Any]]:
    result = []
    for entry in data["entries"]:
        blob = " ".join([entry.get("id", ""), entry.get("name", ""), *entry.get("aliases", []), entry.get("look", "")])
        if all(term in blob for term in terms):
            result.append(entry)
    return result


FROZEN_KEYS = ("reference", "role", "purpose", "prohibited_inheritance", "allow_rejected_reference")


def _frozen_entry(item: dict[str, Any]) -> dict[str, Any]:
    """已编译快照里的展开记录还原成台账条目，用于状态查询时不受台账后续修改影响。"""

    entry = {key: item[key] for key in ("id", "kind", "name", "status", "look") if key in item}
    entry.update({key: item[f"frozen_{key}"] for key in FROZEN_KEYS if f"frozen_{key}" in item})
    return entry


def expand_assets(spec: dict[str, Any], root: Path, *, frozen: list[dict[str, Any]] | None = None) -> None:
    """把 prompt_design.assets 引用的台账条目展开成参考图与画面描述（就地修改）。

    只在规格显式列出 assets 时生效。``frozen`` 传入已编译版本快照里的展开结果，
    这样台账之后更新（换参考图、改描述）只影响新版本，不会让已生成的版本漂移。
    """

    design = spec.get("prompt_design")
    if not isinstance(design, dict) or not design.get("assets"):
        return
    if frozen is not None:
        entries = {item["id"]: _frozen_entry(item) for item in frozen if isinstance(item, dict) and item.get("id")}
    else:
        entries = index(load_ledger(root))
    production = spec.setdefault("production", {})
    references = production.setdefault("references", [])
    contract = spec.get("request_contract")
    required = contract.setdefault("required_references", []) if isinstance(contract, dict) else None
    existing = {ref.get("path") for ref in references if isinstance(ref, dict)}
    allowed_rejected = production.setdefault("allow_rejected_reference_paths", [])
    expanded = []
    for item in design["assets"]:
        asset_id = item.get("id") if isinstance(item, dict) else item
        entry = entries.get(asset_id)
        if entry is None:
            raise LedgerError(f"世界台账里没有 {asset_id}；先用 世界台账.py find 查，确实是新东西再 add。")
        if entry.get("status") == "deprecated":
            raise LedgerError(f"{asset_id} 已废弃，不能再引用。")
        use_reference = not (isinstance(item, dict) and item.get("reference") is False)
        path = entry.get("reference")
        if use_reference and path and path not in existing:
            candidate = (root / path).resolve()
            if not candidate.is_file():
                raise LedgerError(f"{asset_id} 的参考图不存在：{path}")
            ref = {"path": path, "role": entry["role"]}
            references.append(ref)
            if required is not None:
                required.append({
                    "path": path, "role": entry["role"], "purpose": entry.get("purpose") or entry["name"],
                    "prohibited_inheritance": list(entry.get("prohibited_inheritance", [])),
                })
            if entry.get("allow_rejected_reference") and path not in allowed_rejected:
                allowed_rejected.append(path)
            existing.add(path)
        note = item.get("note") if isinstance(item, dict) else None
        record = {
            "id": asset_id, "kind": entry["kind"], "name": entry["name"], "status": entry.get("status"),
            "look": entry.get("look", ""), **({"note": note} if note else {}),
            **({"reference": False} if not use_reference else {}),
        }
        if use_reference:
            record.update({f"frozen_{key}": entry[key] for key in FROZEN_KEYS if key in entry})
        expanded.append(record)
    if not allowed_rejected:
        production.pop("allow_rejected_reference_paths", None)
    design["assets"] = expanded


# 否定语境（“不拿书包”“没有魔法门”）不算提到；只看紧挨着的前几个字。
NEGATION = re.compile(r"(不|没|无|别|禁止|不要|不用|不拿|不带|去掉|没有)[^，。；、,.;\s]{0,2}$")


def _mentioned(text: str, word: str) -> bool:
    return any(not NEGATION.search(text[max(0, match.start() - 4):match.start()])
               for match in re.finditer(re.escape(word), text))


def _positive_text(spec: dict[str, Any]) -> str:
    """规格里描述“画面里有什么”的字段；避免项、禁止项和台词不算。"""

    intent = spec.get("user_intent") or {}
    production = spec.get("production") or {}
    design = spec.get("prompt_design") if isinstance(spec.get("prompt_design"), dict) else {}
    parts = [intent.get("goal"), production.get("composition")]
    for panel in spec.get("panels", []):
        if isinstance(panel, dict):
            parts += [panel.get("summary"), panel.get("action"), *(panel.get("layout") or [])]
    parts += list(design.get("scene_lock") or []) + list(design.get("story_logic") or [])
    if isinstance(design.get("page_brief"), str):
        parts.append(design["page_brief"])
    return "\n".join(str(part) for part in parts if part)


def missing_asset_references(spec: dict[str, Any], root: Path) -> list[str]:
    """规格提到了台账里有定稿图的地点/物件/服装，却没带上它的参考图时返回提示。

    同一件东西每次都靠 Agent 记得带图，就会出现 S009 衣服靠文字画错、卧室布局
    每次不一样。用户指定的替代参考图只要在用途里写明它管这件东西，也算带上了；
    确实不需要样子时在 assets 里写 {"id": ..., "reference": false} 明确跳过。
    """

    design = spec.get("prompt_design") if isinstance(spec.get("prompt_design"), dict) else {}
    listed = {item.get("id") if isinstance(item, dict) else item for item in design.get("assets") or []}
    references = [ref for ref in (spec.get("production") or {}).get("references", []) if isinstance(ref, dict)]
    paths = {ref.get("path") for ref in references}
    contract = spec.get("request_contract") if isinstance(spec.get("request_contract"), dict) else {}
    purposes = " ".join(str(item.get("purpose") or "") for item in contract.get("required_references", []) if isinstance(item, dict))
    text = _positive_text(spec)
    problems = []
    for entry in load_ledger(root)["entries"]:
        if entry.get("kind") == "character" or not entry.get("reference") or entry.get("status") == "deprecated":
            continue
        words = [word for word in [*entry.get("aliases", []), entry.get("name", "")] if len(word) >= 2]
        said = next((word for word in words if _mentioned(text, word)), None)
        if not said or entry["id"] in listed or entry["reference"] in paths or any(word in purposes for word in words):
            continue
        problems.append(f"规格提到了“{said}”，但没带世界台账 {entry['id']}（{entry['name']}）的定稿参考图："
                        f"在 prompt_design.assets 加上 {entry['id']}；确实不需要它的样子就写 "
                        f'{{"id": "{entry["id"]}", "reference": false}}。')
    return problems


def add_entry(root: Path, entry: dict[str, Any]) -> dict[str, Any]:
    data = load_ledger(root)
    if not ID_PATTERN.match(entry.get("id", "")):
        raise LedgerError("id 只能用大写字母、数字和连字符，例如 LOC-WY-BATH-001。")
    if entry["id"] in index(data):
        raise LedgerError(f"{entry['id']} 已存在；修改请直接编辑台账或用 set-reference。")
    if entry.get("kind") not in KINDS:
        raise LedgerError(f"kind 必须是 {sorted(KINDS)} 之一。")
    for key in ("name", "look", "world"):
        if not str(entry.get(key) or "").strip():
            raise LedgerError(f"新条目必须写 {key}：画面长什么样、在世界观里为什么存在。")
    record = {"status": "provisional", "aliases": [], **entry}
    data["entries"].append(record)
    save_ledger(root, data)
    return record


def set_reference(root: Path, asset_id: str, path: str, role: str, purpose: str, prohibited: list[str]) -> dict[str, Any]:
    if role not in REFERENCE_ROLES:
        raise LedgerError(f"role 必须是 {sorted(REFERENCE_ROLES)} 之一。")
    if not (root / path).is_file():
        raise LedgerError(f"图片不存在：{path}")
    data = load_ledger(root)
    entry = index(data).get(asset_id)
    if entry is None:
        raise LedgerError(f"世界台账里没有 {asset_id}")
    entry.update({"reference": path, "role": role, "purpose": purpose, "prohibited_inheritance": prohibited})
    entry.pop("note", None)
    save_ledger(root, data)
    return entry


def approve(root: Path, asset_id: str, evidence: str) -> dict[str, Any]:
    if not (root / evidence).is_file():
        raise LedgerError(f"用户认可证据文件不存在：{evidence}")
    data = load_ledger(root)
    entry = index(data).get(asset_id)
    if entry is None:
        raise LedgerError(f"世界台账里没有 {asset_id}")
    entry["status"] = "approved"
    entry.setdefault("sources", []).append(evidence)
    save_ledger(root, data)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    finder = sub.add_parser("find")
    finder.add_argument("terms", nargs="*")
    adder = sub.add_parser("add")
    adder.add_argument("--id", required=True)
    adder.add_argument("--kind", required=True, choices=sorted(KINDS))
    adder.add_argument("--name", required=True)
    adder.add_argument("--look", required=True, help="画面长什么样（写给图像模型看的中文描述）")
    adder.add_argument("--world", required=True, help="它在世界观里为什么存在、和哪些已有设定相连")
    adder.add_argument("--alias", nargs="*", default=[])
    adder.add_argument("--source", nargs="*", default=[])
    ref = sub.add_parser("set-reference")
    ref.add_argument("--id", required=True)
    ref.add_argument("--path", required=True)
    ref.add_argument("--role", required=True, choices=sorted(REFERENCE_ROLES))
    ref.add_argument("--purpose", required=True)
    ref.add_argument("--prohibit", nargs="*", default=[])
    approver = sub.add_parser("approve")
    approver.add_argument("--id", required=True)
    approver.add_argument("--evidence", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "find":
            for entry in find(load_ledger(PROJECT_ROOT), args.terms):
                ref = entry.get("reference") or "（无参考图，只用文字）"
                print(f"{entry['id']}  {entry['name']}  [{entry.get('status')}]\n  样子：{entry.get('look')}\n  参考：{ref}")
            return 0
        if args.command == "add":
            result = add_entry(PROJECT_ROOT, {"id": args.id, "kind": args.kind, "name": args.name, "aliases": args.alias,
                                             "look": args.look, "world": args.world, "sources": args.source})
        elif args.command == "set-reference":
            result = set_reference(PROJECT_ROOT, args.id, args.path, args.role, args.purpose, args.prohibit)
        else:
            result = approve(PROJECT_ROOT, args.id, args.evidence)
    except LedgerError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
