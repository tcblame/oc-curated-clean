#!/usr/bin/env python3
"""对用户的四格修改说法做确定性的路线判定。

这不是模型调用器，也不读取图片内容。它只把容易被误解的自然语言
压缩成可审计的三态事实：

* ``PANEL_COMPOSITE``：保留／替换既有面板的原像素，走固定坐标合成；
* ``MODEL_FULL_PAGE``：明确要求模型重绘一张完整页面；
* ``UNRESOLVED``：只有“组合”但缺乏面板／版本上下文，不能擅自猜路线。

用户对结果的“不错、全正确、保留”是另一条事实（``accepted``），
不会覆盖已经锁定的方法路线。
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


PANEL_COMPOSITE = "PANEL_COMPOSITE"
MODEL_FULL_PAGE = "MODEL_FULL_PAGE"
UNRESOLVED = "UNRESOLVED"
METHOD_VALUES = {PANEL_COMPOSITE, MODEL_FULL_PAGE, "not_provided"}

_PANEL_CONTEXT = (
    "图一",
    "图二",
    "图三",
    "图四",
    "p1",
    "p2",
    "p3",
    "p4",
    "panel 1",
    "panel 2",
    "panel 3",
    "panel 4",
    "第一版",
    "第二版",
    "上一版",
    "这一版",
    "版本",
    "四格",
    "面板",
)
_COMPOSITE_EXPLICIT = (
    "保留原图",
    "保留原像素",
    "替换进",
    "换进",
    "塞回",
    "拼图",
    "拼接",
    "组合原图",
    "组合面板",
    "不要重绘",
    "不要重新生一整页",
    "不要重新生成整页",
)
_COMPOSITE_ACTION = ("组合", "替换", "换入", "拼")
_FULL_PAGE_EXPLICIT = (
    "参考这个姿势重新画",
    "按这个构图重新生成",
    "重绘整页",
    "重新生成一张完整页面",
    "重新生成完整页面",
    "重新生一整页",
    "模型重绘",
)
_FULL_PAGE_ACTION = ("重新生成", "重绘", "再生一张")
_RESULT_ACCEPTED = (
    "不错",
    "很好",
    "很可以",
    "全正确",
    "完全正确",
    "通过",
    "接受",
    "满意",
)
_RESULT_REJECTED = ("不行", "不好", "错误", "退回", "拒绝", "不对")


@dataclass(frozen=True)
class RouteDecision:
    route: str
    user_method_decision: str
    user_result_verdict: str
    method_locked: bool
    evidence: tuple[str, ...]
    blocking_reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "evidence": list(self.evidence),
            "blocking_reasons": list(self.blocking_reasons),
        }


def _contains_any(text: str, terms: tuple[str, ...]) -> list[str]:
    return [term for term in terms if term.casefold() in text]


def _has_panel_context(text: str) -> list[str]:
    return _contains_any(text, _PANEL_CONTEXT)


def _result_verdict(text: str) -> str:
    accepted = _contains_any(text, _RESULT_ACCEPTED)
    rejected = _contains_any(text, _RESULT_REJECTED)
    if accepted and not rejected:
        return "accepted"
    if rejected and not accepted:
        return "rejected"
    return "not_provided"


def classify_user_instruction(
    instruction: str,
    *,
    locked_method: str | None = None,
    panel_sources: dict[str, object] | None = None,
) -> RouteDecision:
    """判定方法路线，并把结果评价与方法决定分开。

    ``locked_method`` 用于后续用户只评价结果的消息。例如先锁定
    ``PANEL_COMPOSITE``，之后收到“这张很可以，全正确，保留”，路线仍
    保持拼接，不会被结果评价改写。
    """

    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("用户指令必须是非空字符串")
    text = " ".join(instruction.casefold().split())
    context = _has_panel_context(text)
    explicit_composite = _contains_any(text, _COMPOSITE_EXPLICIT)
    composite_actions = _contains_any(text, _COMPOSITE_ACTION)
    explicit_full_page = _contains_any(text, _FULL_PAGE_EXPLICIT)
    full_page_actions = _contains_any(text, _FULL_PAGE_ACTION)
    result = _result_verdict(text)
    blockers: list[str] = []

    # “不要重绘／不要整页”是用户方法的硬否定，优先级最高。
    # 明确要求整页重绘时优先于“保留动作／内容”等弱语义；但“不要重绘”
    # 与整页重绘同时出现属于冲突，必须停在未决状态而不能猜。
    if explicit_composite and explicit_full_page:
        method = "not_provided"
        evidence = tuple(dict.fromkeys(explicit_composite + explicit_full_page + context))
        blockers = ["同时出现面板原像素合成与整页重绘要求，必须由用户明确选择方法。"]
    elif explicit_composite:
        method = PANEL_COMPOSITE
        evidence = tuple(dict.fromkeys(explicit_composite + context))
    elif explicit_full_page:
        method = MODEL_FULL_PAGE
        evidence = tuple(dict.fromkeys(explicit_full_page + full_page_actions))
    elif composite_actions and context:
        method = PANEL_COMPOSITE
        evidence = tuple(dict.fromkeys(composite_actions + context))
    elif full_page_actions:
        method = MODEL_FULL_PAGE
        evidence = tuple(dict.fromkeys(full_page_actions + context))
    elif locked_method in {PANEL_COMPOSITE, MODEL_FULL_PAGE}:
        # 结果评价消息不能悄悄改变已经锁定的方法。
        method = locked_method
        evidence = ("locked_method",)
    else:
        method = "not_provided"
        evidence = tuple(context)

    if method == "not_provided":
        route = UNRESOLVED
    else:
        route = method

    if route == PANEL_COMPOSITE:
        blockers.extend(validate_panel_sources(panel_sources))

    # 结果消息本身不应被误报成方法确认；未锁定时保留 not_provided。
    return RouteDecision(
        route=route,
        user_method_decision=method,
        user_result_verdict=result,
        method_locked=locked_method in {PANEL_COMPOSITE, MODEL_FULL_PAGE},
        evidence=evidence,
        blocking_reasons=tuple(blockers),
    )


def validate_panel_sources(panel_sources: dict[str, object] | None) -> list[str]:
    """检查拼接计划是否冻结 P1–P4；不完整时禁止输出完整页面。

    这里只检查计划字段与文件存在性／尺寸／哈希。它不修改文件，也不
    负责判断面板内容是否“好看”。
    """

    if not isinstance(panel_sources, dict):
        return ["PANEL_COMPOSITE 必须先冻结 P1_SOURCE、P2_SOURCE、P3_SOURCE、P4_SOURCE。"]
    missing = [panel for panel in ("P1", "P2", "P3", "P4") if not isinstance(panel_sources.get(panel), dict)]
    if missing:
        return ["缺少已冻结面板来源：" + ", ".join(missing)]
    blockers: list[str] = []
    dimensions: set[tuple[int, int]] = set()
    for panel in ("P1", "P2", "P3", "P4"):
        source = panel_sources[panel]
        assert isinstance(source, dict)
        if source.get("status") not in {None, "locked"}:
            blockers.append(f"{panel} 来源状态不是 locked。")
        path_value = source.get("path")
        if not isinstance(path_value, str) or not path_value.strip():
            blockers.append(f"{panel} 缺少 path。")
            continue
        path = Path(path_value).expanduser()
        if not path.is_file():
            blockers.append(f"{panel} 文件不存在：{path}")
            continue
        declared_sha = str(source.get("sha256") or "").upper()
        if not re.fullmatch(r"[A-F0-9]{64}", declared_sha):
            blockers.append(f"{panel} 缺少有效 SHA-256。")
        else:
            import hashlib

            actual_sha = hashlib.sha256(path.read_bytes()).hexdigest().upper()
            if actual_sha != declared_sha:
                blockers.append(f"{panel} SHA-256 与当前文件不一致。")
        raw_width, raw_height = source.get("width"), source.get("height")
        if isinstance(raw_width, bool) or not isinstance(raw_width, int) or raw_width <= 0:
            blockers.append(f"{panel} width 无效。")
        if isinstance(raw_height, bool) or not isinstance(raw_height, int) or raw_height <= 0:
            blockers.append(f"{panel} height 无效。")
        if isinstance(raw_width, int) and isinstance(raw_height, int) and raw_width > 0 and raw_height > 0:
            dimensions.add((raw_width, raw_height))
            if raw_width != raw_height:
                blockers.append(f"{panel} 不是正方形面板。")
    if len(dimensions) > 1:
        blockers.append("P1–P4 尺寸不一致，不能固定坐标合成。")
    return blockers


def assert_model_call_allowed(route: object, *, model_call_count: int = 1) -> None:
    """在真实模型入口执行路线硬断言。

    ``PANEL_COMPOSITE`` 是确定性原像素合成，必须是零模型调用；未决路线
    同样不能由工具替用户选择。模型整页路线由上层预算控制调用次数。
    """

    if isinstance(model_call_count, bool) or not isinstance(model_call_count, int) or model_call_count < 0:
        raise ValueError("model_call_count 必须是非负整数。")
    normalized = str(route or "").strip().upper()
    if normalized == PANEL_COMPOSITE and model_call_count != 0:
        raise ValueError("PANEL_COMPOSITE 路线禁止模型调用。")
    if normalized == UNRESOLVED and model_call_count != 0:
        raise ValueError("UNRESOLVED 路线未锁定，禁止模型调用。")
    if normalized == MODEL_FULL_PAGE and model_call_count < 1:
        raise ValueError("MODEL_FULL_PAGE 路线至少需要一次模型调用。")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instruction", help="用户关于保留、替换、拼接或重绘的原话")
    parser.add_argument("--locked-method", choices=(PANEL_COMPOSITE, MODEL_FULL_PAGE))
    parser.add_argument("--sources", type=Path, help="可选的 P1–P4 来源 JSON")
    args = parser.parse_args()
    sources = None
    if args.sources:
        sources = json.loads(args.sources.read_text(encoding="utf-8-sig"))
    print(json.dumps(classify_user_instruction(args.instruction, locked_method=args.locked_method, panel_sources=sources).as_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
