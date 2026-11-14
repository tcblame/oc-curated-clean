"""把 TaskSpec 的结构化视觉约束编译成模型可读的自然语言 Prompt。

旧 TaskSpec 没有 ``prompt_design`` 时继续使用 v1 字节布局，避免历史生产包
因为编译器升级而被判定为漂移。新任务显式提供 ``prompt_design`` 后，使用
真实可复用提示词中验证过的顺序：最终画面、参考图职责、只改什么/保持什么、
主体与场景、跨格连续性、逐格画面与文字、关系、少量硬边界和具体排除项。

这里输出的是给模型的自然语言，不把接口、哈希、KB 或审核协议混进画面
Prompt。结构化字段仍保留在 TaskSpec/PromptPackage 中，便于复核和重编译。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from 视觉任务规格 import relation_panels, visibility_items, validate_page_brief


# 运行时客户端也使用这组默认职责。把默认值投影进 Prompt，避免
# 参考图只写 role 时模型仍需猜测它应该继承哪些内容。
DEFAULT_REFERENCE_RESPONSIBILITIES: dict[str, tuple[str, ...]] = {
    "identity-reference": ("identity", "appearance"),
    "object-reference": ("identity", "appearance", "geometry"),
    "action-reference": ("action",),
    "scene-reference": ("spatial",),
    "geometry-guide": ("geometry", "connection", "spatial"),
    "edit-target": ("appearance", "geometry"),
}


def _clean(value: object) -> str:
    return " ".join(str(value or "").split()).strip()


def _exact_text(value: object) -> str:
    """清理画内文字的首尾空白，但保留模型需要照抄的内部布局。"""

    return str(value or "").strip()


def _items(value: object) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [_clean(item) for item in value if _clean(item)]


def _unique(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        value = _clean(value)
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _add_fact(
    lines: list[str], seen: set[str], text: object, prefix: str | None = None, *, preserve_layout: bool = False
) -> bool:
    """Add one fact once without collapsing distinct labelled facts.

    The same sentence may be valid in two panels or for two reference images.
    De-duplicate only when both its label and body are identical.
    """

    fact = _exact_text(text) if preserve_layout else _clean(text)
    key = f"{_clean(prefix).casefold()}\x00{fact.casefold()}" if prefix else fact.casefold()
    if not fact or key in seen:
        return False
    seen.add(key)
    lines.append(f"{prefix}: {fact}" if prefix else fact)
    return True


def _section(
    lines: list[str],
    seen: set[str],
    title: str,
    facts: Iterable[tuple[str | None, object]],
    *,
    preserve_layout: bool = False,
) -> bool:
    rendered: list[str] = []
    for prefix, fact in facts:
        _add_fact(rendered, seen, fact, prefix, preserve_layout=preserve_layout)
    if not rendered:
        return False
    lines.extend(["", title, *rendered])
    return True


def _panel_detail_suffix(panel: dict[str, Any]) -> str:
    """逐格镜头/动作/神态；旧规格没有这些字段时返回空串，历史字节布局不变。"""

    parts = [f"{label}：{_clean(panel.get(key))}" for key, label in
             (("shot", "镜头"), ("action", "动作"), ("expression", "神态")) if _clean(panel.get(key))]
    if _items(panel.get("layout")):
        parts.insert(1 if _clean(panel.get("shot")) else 0, f"位置：{_zh_list(panel.get('layout'))}")
    return f"（{'；'.join(parts)}）" if parts else ""


def _render_legacy_prompt(spec: dict[str, Any]) -> str:
    """保留旧规格的原始布局，历史生产包因此仍可恢复。"""

    production = spec["production"]
    lines = ["PRIMARY REQUEST", spec["user_intent"]["goal"], "", "COMPOSITION", production["composition"]]
    if production.get("style"):
        lines += ["", "STYLE", production["style"]]
    refs = production.get("references", [])
    if refs:
        lines += ["", "REFERENCE ROLES"]
        contract_refs = spec.get("request_contract", {}).get("required_references")
        lines += [
            f"Image {index}: {contract_refs[index - 1]['purpose'] if contract_refs is not None else ref.get('prompt_role', ref['role'])}."
            for index, ref in enumerate(refs, 1)
        ]
    contract = spec.get("request_contract", {})
    for kind, title in (("preserve", "PRESERVE APPROVED BASELINE"), ("changes", "CHANGE ONLY THESE FEATURES")):
        if contract.get(kind):
            lines += ["", title]
            lines += [f"{item['panel_id']} / {item['feature']}: {item['description']}" for item in contract[kind]]
    lines += ["", "VIEWS / PANELS"]
    lines += [f"{panel['panel_id']}: {panel['summary']}{_panel_detail_suffix(panel)}" for panel in spec["panels"]]
    items = visibility_items(spec)
    if items:
        lines += ["", "VISIBLE RELATIONSHIPS"]
        labels = {"must_show": "Show", "must_hide": "Do not show", "out_of_frame": "Keep out of frame", "not_focus": "Do not emphasize"}
        lines += [f"{item.get('panel_id', 'PAGE')}: {labels[item['visibility']]} {item['description']}" for item in items]
    if spec["relations"]:
        lines += ["", "FIXED OBJECT RELATIONSHIPS"]
        lines += [f"{', '.join(relation_panels(spec, item))}: {item['description']}" for item in spec["relations"]]
    if spec["position_anchors"]:
        lines += ["", "POSITION ANCHORS"]
        lines += [item["description"] for item in spec["position_anchors"]]
    if spec["allowed_state_changes"]:
        lines += ["", "ALLOWED CHANGES"]
        lines += [f"Only in {', '.join(item['allowed_panels'])}: {item['description']}" for item in spec["allowed_state_changes"]]
    if spec["user_intent"]["non_goals"]:
        lines += ["", "EXCLUSIONS", *spec["user_intent"]["non_goals"]]
    return "\n".join(lines) + "\n"


def _reference_facts(spec: dict[str, Any]) -> list[tuple[str, str]]:
    production = spec["production"]
    refs = production.get("references", [])
    contract_refs = spec.get("request_contract", {}).get("required_references", [])
    facts: list[tuple[str, str]] = []
    for index, ref in enumerate(refs, 1):
        contract_ref = contract_refs[index - 1] if index - 1 < len(contract_refs) and isinstance(contract_refs[index - 1], dict) else {}
        purpose = contract_ref.get("purpose") or ref.get("prompt_role") or ref.get("role") or "参考图"
        role = ref.get("role") or contract_ref.get("role") or "reference"
        prefix = f"Image {index} = {role}"
        facts.append((prefix, purpose))
        responsibilities = ref.get("responsibilities") or contract_ref.get("responsibilities") or []
        if not responsibilities:
            responsibilities = list(DEFAULT_REFERENCE_RESPONSIBILITIES.get(role, ()))
        if responsibilities:
            facts.append((f"Image {index} responsibilities", "、".join(_items(responsibilities))))
        prohibited = ref.get("prohibited_inheritance") or contract_ref.get("prohibited_inheritance") or []
        if prohibited:
            facts.append((f"Image {index} must not inherit", "、".join(_items(prohibited))))
    return facts


def _reference_evidence_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    """把四张以上参考图的新增证据说明写给模型，而不泄露内部路径。"""

    values = design.get("reference_evidence", [])
    if not isinstance(values, list):
        return []
    facts: list[tuple[str, str]] = []
    for item in values:
        if not isinstance(item, dict):
            continue
        image_id = _clean(item.get("image_id"))
        description = _clean(item.get("description"))
        if image_id and description:
            facts.append((image_id, description))
    return facts


def _subject_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    subject = design.get("subject")
    if not isinstance(subject, dict):
        return []
    labels = {
        "identity": "Identity",
        "count": "Count",
        "appearance": "Appearance",
        "proportions": "Proportions",
        "outfit": "Outfit",
        "accessories": "Accessories",
    }
    facts: list[tuple[str, str]] = []
    for key, label in labels.items():
        value = subject.get(key)
        values = _items(value)
        if values:
            facts.append((label, "；".join(values)))
    return facts


def _scene_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    scene = design.get("scene")
    if not isinstance(scene, dict):
        return []
    labels = {
        "setting": "Setting",
        "time": "Time",
        "background_anchors": "Background anchors",
        "lighting": "Lighting",
        "palette": "Palette",
        "atmosphere": "Atmosphere",
    }
    facts: list[tuple[str, str]] = []
    for key, label in labels.items():
        values = _items(scene.get(key))
        if values:
            facts.append((label, "；".join(values)))
    return facts


def _world_context_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    world = design.get("world_context") or design.get("world_state")
    if not isinstance(world, dict):
        return []
    facts: list[tuple[str, str]] = []
    world_id = _clean(world.get("world_id") or world.get("name"))
    if world_id:
        facts.append(("World", world_id))
    for key, label in (("rules", "Canon rules"), ("forbidden_drift", "Do not introduce")):
        values = _items(world.get(key))
        if values:
            facts.append((label, "；".join(values)))
    return facts


def _scene_binding_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    binding = design.get("scene_binding")
    if not isinstance(binding, dict):
        return []
    facts: list[tuple[str, str]] = []
    for key, label in (("location_id", "Location ID"), ("location_name", "Location"),
                       ("location_status", "Location status"), ("location_constraints", "Location constraints")):
        values = _items(binding.get(key))
        if values:
            facts.append((label, "；".join(values)))
    return facts


def _space_geometry_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    geometry = design.get("space_geometry")
    if not isinstance(geometry, dict):
        return []
    labels = {
        "floor_plan": "Floor plan",
        "fixed_structures": "Fixed structures",
        "screen_anchors": "Screen anchors",
        "camera_axis_180": "180-degree axis",
        "vanishing_point": "Vanishing point",
        "light_direction": "Light direction",
        "movable_objects": "Movable objects",
        "allowed_spatial_changes": "Allowed spatial changes",
        "forbidden_spatial_changes": "Forbidden spatial changes",
        "space_bible_facts": "Space bible facts",
    }
    return [(labels[key], "；".join(_items(geometry.get(key)))) for key in labels if _items(geometry.get(key))]


def _camera_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    camera = design.get("camera")
    if not isinstance(camera, dict):
        return []
    labels = {"position": "Position", "orientation": "Orientation", "lens": "Lens",
              "framing": "Framing", "height": "Height"}
    return [(labels[key], _clean(camera.get(key))) for key in labels if _clean(camera.get(key))]


def _coverage_gap_facts(design: dict[str, Any]) -> list[tuple[str, str]]:
    values = design.get("reference_coverage_gaps", [])
    if not isinstance(values, list):
        return []
    facts: list[tuple[str, str]] = []
    for item in values:
        if isinstance(item, str) and _clean(item):
            facts.append((None, _clean(item)))
        elif isinstance(item, dict) and _clean(item.get("description")):
            label = "BLOCKING" if item.get("blocks_generation") else "ADVISORY"
            facts.append((label, _clean(item["description"])))
    return facts


def _text_facts(design: dict[str, Any], *, include_extra_policy: bool = True) -> list[tuple[str, str]]:
    values = design.get("text", [])
    if not isinstance(values, list):
        return []
    facts: list[tuple[str, str]] = []
    for item in values:
        if not isinstance(item, dict):
            continue
        exact = _exact_text(item.get("exact"))
        if not exact:
            continue
        scope = item.get("panel_id") or "PAGE"
        carrier = _clean(item.get("carrier") or "text")
        placement = _clean(item.get("placement"))
        suffix = f" / {placement}" if placement else ""
        occurrences = item.get("occurrences", 1)
        if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 1:
            occurrences = 1
        occurrence_word = "once" if occurrences == 1 else f"{occurrences} times"
        extra_text = "no extra text in this panel" if item.get("allow_extra_text") is not True else "extra text is allowed only if separately specified"
        facts.append(
            (
                f"{scope} / {carrier}{suffix}",
                f'write exactly: "{exact}"; render exactly {occurrence_word}' + (f'; {extra_text}' if include_extra_policy else ''),
            )
        )
    return facts


def _position_anchor_facts(spec: dict[str, Any]) -> list[tuple[str, str]]:
    """将可用的归一化区域一并表达，减少模型猜测锚点范围。"""

    facts: list[tuple[str, str]] = []
    for item in spec.get("position_anchors", []):
        if not isinstance(item, dict):
            continue
        description = _clean(item.get("description"))
        if not description:
            continue
        region = item.get("normalized_region")
        if isinstance(region, dict):
            keys = ("coordinate_space", "x", "y", "width", "height")
            values = [region.get(key) for key in keys]
            if all(value is not None for value in values):
                coordinate_space, x, y, width, height = values
                description = (
                    f"{description} [region {coordinate_space}: "
                    f"x={x}, y={y}, width={width}, height={height}]"
                )
        facts.append((None, description))
    return facts


def render_structured_prompt(spec: dict[str, Any]) -> str:
    """Compile the opt-in structured prompt design into natural language."""

    production = spec["production"]
    design = spec.get("prompt_design") or {}
    lines: list[str] = ["FINAL IMAGE", spec["user_intent"]["goal"], "", "COMPOSITION", production["composition"]]
    seen: set[str] = {_clean(spec["user_intent"]["goal"]).casefold(), _clean(production["composition"]).casefold()}

    if production.get("style"):
        _section(lines, seen, "STYLE", [(None, production["style"])])
    _section(lines, seen, "REFERENCE ROLES", _reference_facts(spec))
    contract = spec.get("request_contract", {})
    for kind, title in (("preserve", "KEEP UNCHANGED"), ("changes", "CHANGE ONLY")):
        _section(
            lines,
            seen,
            title,
            ((f"{item['panel_id']} / {item['feature']}", item["description"]) for item in contract.get(kind, [])),
        )
    _section(lines, seen, "SUBJECT", _subject_facts(design))
    _section(lines, seen, "FIXED WORLD ASSETS", [(None, text) for text in _asset_lines(design)])
    _section(lines, seen, "WORLD CONTEXT", _world_context_facts(design))
    _section(lines, seen, "SCENE BINDING", _scene_binding_facts(design))
    _section(lines, seen, "SCENE", _scene_facts(design))
    _section(lines, seen, "SPACE GEOMETRY", _space_geometry_facts(design))
    _section(lines, seen, "CAMERA", _camera_facts(design))

    continuity = design.get("continuity")
    if isinstance(continuity, dict):
        _section(lines, seen, "CROSS-PANEL CONTINUITY", [(None, value) for value in _items(continuity.get("invariants"))])
        _section(lines, seen, "STATE CHAIN", [(None, value) for value in _items(continuity.get("state_chain"))])
        _section(
            lines,
            seen,
            "PER-PANEL STATE",
            ((item.get("panel_id"), item.get("state")) for item in continuity.get("per_panel", []) if isinstance(item, dict)),
        )

    panel_facts: list[tuple[str, str]] = []
    for panel in spec["panels"]:
        panel_id = panel["panel_id"]
        panel_facts.append((panel_id, f"Visual — {panel['summary']}{_panel_detail_suffix(panel)}"))
    _section(lines, seen, "PANELS", panel_facts)

    items = visibility_items(spec)
    labels = {"must_show": "Show", "must_hide": "Do not show", "out_of_frame": "Keep out of frame", "not_focus": "Do not emphasize"}
    _section(lines, seen, "VISIBLE RELATIONSHIPS", ((item.get("panel_id", "PAGE"), f"{labels[item['visibility']]} {item['description']}") for item in items))
    _section(lines, seen, "FIXED OBJECT RELATIONSHIPS", ((", ".join(relation_panels(spec, item)), item["description"]) for item in spec["relations"]))
    _section(lines, seen, "POSITION ANCHORS", _position_anchor_facts(spec))
    _section(lines, seen, "ALLOWED CHANGES", [(f"Only in {', '.join(item['allowed_panels'])}", item["description"]) for item in spec["allowed_state_changes"]])

    _section(lines, seen, "EXACT IN-IMAGE TEXT", _text_facts(design), preserve_layout=True)
    _section(lines, seen, "REFERENCE EVIDENCE", _reference_evidence_facts(design))
    _section(lines, seen, "REFERENCE COVERAGE GAPS", _coverage_gap_facts(design))
    _section(lines, seen, "HIGH-RISK BOUNDARIES", [(None, value) for value in _items(design.get("high_risk_boundaries"))])
    _section(lines, seen, "AVOID", [(None, value) for value in _unique([*spec["user_intent"].get("non_goals", []), *_items(design.get("avoid"))])])
    return "\n".join(lines) + "\n"


def _asset_lines(design: dict[str, Any]) -> list[str]:
    """世界台账展开后的固定设定：名称 + 样子，一件东西一行。"""

    lines = []
    for item in design.get("assets", []) or []:
        if not isinstance(item, dict) or not _clean(item.get("look")):
            continue
        line = f"{_clean(item.get('name') or item.get('id'))}：{_clean(item['look'])}"
        if _clean(item.get("note")):
            line += f"；{_clean(item['note'])}"
        lines.append(line)
    return lines


def _zh_list(value: object) -> str:
    return "；".join(_items(value))


_ZH_VISIBILITY = {"must_show": "要画出", "must_hide": "不要出现", "out_of_frame": "放在画面外", "not_focus": "不要作为焦点"}


def _zh_panel_block(index: int, panel: dict[str, Any], texts: list[dict[str, Any]], extras: list[str], *, faithful: bool = False) -> list[str]:
    """一格一段：镜头 → 动作 → 神态 → 本格要求 → 台词，和 Labnana 高质量样本一致。

    标题用“第N格”而不是 P1，避免模型把编号当成画内文字。
    """

    lines = [f"【第{index}格】{_clean(panel['summary'])}"]
    for key, label in (("shot", "镜头"), ("action", "动作"), ("expression", "神态")):
        value = _clean(panel.get(key))
        if value:
            lines.append(f"{label}：{value}")
        if key == "shot" and _items(panel.get("layout")):
            # 位置紧跟镜头：先定每个物件在画面哪里，再写谁做什么。
            lines.append(f"位置：{_zh_list(panel.get('layout'))}")
    lines.extend(extras)
    for item in texts:
        if item.get("panel_id") != panel["panel_id"]:
            continue
        exact = _exact_text(item.get("exact"))
        if not exact:
            continue
        carrier = _clean(item.get("carrier") or "对话框")
        placement = _clean(item.get("placement"))
        where = f"，位于{placement}" if placement else ""
        occurrences = item.get("occurrences", 1) if faithful else 1
        if isinstance(occurrences, bool) or not isinstance(occurrences, int) or occurrences < 1:
            occurrences = 1
        count_text = "一次" if occurrences == 1 else f"{occurrences} 次"
        lines.append(f"台词：{carrier}{where}，逐字写“{exact}”，只出现{count_text}")
    return lines


def render_zh_comic_prompt(spec: dict[str, Any], *, faithful: bool = False) -> str:
    """中文逐格漫画写法（profile=zh-comic-*）。

    对照 1359 条 Labnana 公开样本：效果好的漫画 Prompt 先交代参考图各管什么，
    再把整页共用的场景只写一次，然后逐格写镜头、动作、神态和台词，最后给
    少量排除项。规格里的每条要求都要到达模型，但按“整页 / 某一格”归位，
    同一事实只出现一次；不写内部编号或流程词。
    """

    production = spec["production"]
    design = spec.get("prompt_design") or {}
    panels = spec["panels"]
    order = {panel["panel_id"]: index for index, panel in enumerate(panels, 1)}

    def where(panel_ids: Iterable[str]) -> str:
        numbers = [f"第{order[pid]}格" for pid in panel_ids if pid in order]
        return "、".join(numbers)

    seen: set[str] = set()

    def once(text: str, scope: str = "") -> str | None:
        key = (_clean(scope).casefold() + "\x00" if faithful else "") + _clean(text).casefold()
        if not key or key in seen:
            return None
        seen.add(key)
        return _clean(text)

    blocks: list[list[str]] = [[_clean(spec["user_intent"]["goal"]), _clean(production["composition"])]]
    if production.get("style"):
        blocks[0].append(f"画风：{_clean(production['style'])}")

    refs = production.get("references", [])
    contract_refs = spec.get("request_contract", {}).get("required_references", [])
    ref_lines = []
    for index, ref in enumerate(refs, 1):
        contract_ref = contract_refs[index - 1] if index - 1 < len(contract_refs) and isinstance(contract_refs[index - 1], dict) else {}
        purpose = _clean(contract_ref.get("purpose") or ref.get("prompt_role") or ref.get("role"))
        prohibited = _items(ref.get("prohibited_inheritance") or contract_ref.get("prohibited_inheritance"))
        line = f"图{index}：{purpose}"
        if faithful:
            role = ref.get("role") or contract_ref.get("role")
            responsibilities = (ref.get("responsibilities") or contract_ref.get("responsibilities")
                                or list(DEFAULT_REFERENCE_RESPONSIBILITIES.get(role, ())))
            if _items(responsibilities):
                line += "；负责：" + "、".join(_items(responsibilities))
        if prohibited:
            line += f"；不要照搬图{index}的{'、'.join(prohibited)}"
        ref_lines.append(line)
    if ref_lines:
        blocks.append(["【参考图分工】", *ref_lines])

    subject = design.get("subject") if isinstance(design.get("subject"), dict) else {}
    subject_lines = [f"{label}：{_zh_list(subject.get(key))}" for key, label in
                     (("identity", "人物"), ("count", "人数"), ("appearance", "外貌"), ("proportions", "比例"),
                      ("outfit", "服装"), ("accessories", "配饰")) if _items(subject.get(key))]
    if subject_lines:
        blocks.append(["【人物（每格相同）】", *subject_lines])

    asset_lines = [line for line in (once(text, "assets") for text in _asset_lines(design)) if line]
    if asset_lines:
        blocks.append(["【固定设定（与以前的画面保持一致）】", *asset_lines])

    if faithful:
        # v2 projects visual facts only. IDs, approval status and source paths stay in TaskSpec.
        for title, facts in (
            ("【世界边界】", [(label, value) for label, value in _world_context_facts(design) if label != "World"]),
            ("【场景】", _scene_facts(design)),
            ("【地点约束】", [(label, value) for label, value in _scene_binding_facts(design)
                            if label not in {"Location ID", "Location status"}]),
            ("【空间关系】", _space_geometry_facts(design)),
            ("【镜头】", _camera_facts(design)),
            ("【参考图补充证据】", _reference_evidence_facts(design)),
        ):
            facts = [(label, value) for label, value in facts if _clean(value)]
            if facts:
                blocks.append([title, *(f"{label}：{value}" for label, value in facts)])
        continuity = design.get("continuity")
        if isinstance(continuity, dict):
            for key, title in (("invariants", "【跨格不变量】"), ("state_chain", "【状态顺序】")):
                if _items(continuity.get(key)):
                    blocks.append([title, *_items(continuity[key])])
            states = [f"{where([item.get('panel_id')]) or '整页'}：{_clean(item.get('state'))}"
                      for item in continuity.get("per_panel", [])
                      if isinstance(item, dict) and _clean(item.get("state"))]
            if states:
                blocks.append(["【逐格状态】", *states])

    scene_lines = [line for line in (once(item, "scene-lock") for item in _items(design.get("scene_lock"))) if line]
    if scene_lines:
        blocks.append(["【场景锁定（所有格共用同一空间，不得改变）】", *scene_lines])

    if "page_brief" in design:
        blocks.append(["【整页叙事简报（自由分格，不按句数计格）】", design["page_brief"].strip()])

    story = [line for line in (once(item, "story-logic") for item in _items(design.get("story_logic"))) if line]
    if story:
        blocks.append(["【故事逻辑（前后格必须一致）】", *(f"{index}. {item}" for index, item in enumerate(story, 1))])

    contract = spec.get("request_contract", {})
    for kind, title in (("preserve", "【保持不变】"), ("changes", "【本次要改】")):
        if faithful:
            lines = [line for line in (
                once(f"{where([item['panel_id']])} / {item['feature']}：{item['description']}", kind)
                for item in contract.get(kind, [])) if line]
        else:
            lines = [line for line in (once(item["description"]) for item in contract.get(kind, [])) if line]
        if lines:
            blocks.append([title, *lines])

    page_lines: list[str] = []
    per_panel: dict[str, list[str]] = {panel["panel_id"]: [] for panel in panels}
    for item in visibility_items(spec):
        text = once(item["description"], f"visibility:{item.get('panel_id', 'PAGE')}:{item['visibility']}")
        if not text:
            continue
        line = f"{_ZH_VISIBILITY[item['visibility']]}：{text}"
        panel_id = item.get("panel_id")
        (per_panel[panel_id] if panel_id in per_panel else page_lines).append(line)
    for relation in spec.get("relations", []):
        text = once(relation["description"], "relation:" + ",".join(relation_panels(spec, relation)))
        if text:
            scope = relation_panels(spec, relation)
            page_lines.append(f"{where(scope)}：{text}" if len(scope) < len(panels) else text)
    for anchor in _position_anchor_facts(spec):
        text = once(anchor[1], "position")
        if text:
            page_lines.append(f"位置：{text}")
    for change in spec.get("allowed_state_changes", []):
        text = once(change["description"], "change:" + ",".join(change["allowed_panels"]))
        if text:
            page_lines.append(f"只在{where(change['allowed_panels'])}变化：{text}")
    if page_lines:
        blocks.append(["【整页要求】", *page_lines])

    texts = [item for item in design.get("text", []) if isinstance(item, dict)]
    for index, panel in enumerate(panels, 1):
        blocks.append(_zh_panel_block(index, panel, texts, per_panel[panel["panel_id"]], faithful=faithful))

    page_texts = [item for item in texts if not item.get("panel_id") and _exact_text(item.get("exact"))]
    if page_texts and faithful:
        blocks.append(["【页面文字】", *(f"{label}：{value}" for label, value in _text_facts({"text": page_texts}, include_extra_policy="text_policy" not in design))])
    elif page_texts:
        blocks.append(["【页面文字】", *(f"逐字写“{_exact_text(item['exact'])}”" for item in page_texts)])
    text_policy = design.get("text_policy")
    if text_policy is not None:
        blocks.append(["不要添加标题、页码、格号或水印。"])
        if text_policy == "silent":
            blocks.append(["本页无文字：不添加对白、内心独白、拟声词或旁白。"])
        elif text_policy == "exact_only":
            blocks.append(["只使用指定的逐字文字，不添加其它对白、拟声词或旁白。"])
        else:
            if "page_brief" not in design or not any(item.get("allow_extra_text") is False for item in texts):
                blocks.append(["可添加少量自然的角色对白或拟声词；已有指定文字必须逐字保留。不用解释性旁白替代画面因果。"])
            else:
                blocks.append(["已有指定文字必须逐字保留；不用解释性旁白替代画面因果。"])
            for panel in (panels or ([{"panel_id": "PAGE"}] if "page_brief" in design else [])):
                applicable = [item for item in texts if item.get("panel_id") in {None, panel["panel_id"]}]
                if any(item.get("allow_extra_text") is False for item in applicable):
                    blocks.append([f"{'整页' if panel['panel_id'] == 'PAGE' else where([panel['panel_id']])}：只保留指定文字，不添加其它文字。"])
    elif faithful:
        for panel in panels:
            applicable = [item for item in texts if item.get("panel_id") in {None, panel["panel_id"]}]
            if not applicable or any(item.get("allow_extra_text") is not True for item in applicable):
                blocks.append([f"{where([panel['panel_id']])}：除指定文字外，不要出现额外文字、编号或水印。"])
    elif any(item.get("allow_extra_text") is not True for item in texts) or not texts:
        blocks.append(["除上面列出的台词外，画面中不要出现任何文字、编号或水印。"])

    avoid = [line for line in (once(item, "avoid") for item in _unique([*spec["user_intent"].get("non_goals", []),
             *_items(design.get("avoid")), *_items(design.get("high_risk_boundaries"))])) if line]
    if avoid:
        blocks.append(["【避免】", "；".join(avoid)])
    return "\n\n".join("\n".join(block) for block in blocks if block) + "\n"


def render_prompt(spec: dict[str, Any]) -> str:
    validate_page_brief(spec)
    design = spec.get("prompt_design")
    if isinstance(design, dict) and "text_policy" in design:
        policy = design["text_policy"]
        if policy not in {"silent", "exact_only", "natural_dialogue_and_sfx"}:
            raise ValueError("Unsupported prompt_design.text_policy")
        if not str(design.get("profile") or "").startswith("zh-comic"):
            raise ValueError("text_policy requires an explicit zh-comic profile")
        if policy == "silent" and design.get("text"):
            raise ValueError("silent text_policy conflicts with specified text; choose one explicitly")
    if not isinstance(design, dict) or not any(value for value in design.values()):
        return _render_legacy_prompt(spec)
    if design.get("profile") == "zh-comic-v2":
        return render_zh_comic_prompt(spec, faithful=True)
    if str(design.get("profile") or "").startswith("zh-comic"):
        return render_zh_comic_prompt(spec)
    return render_structured_prompt(spec)


# 2026-09-25 复盘：近 40 个生产 Prompt 中位 2529 字，Labnana 公开真实样本
# 中位 445、P90 1576。长度本身不决定成败，但越长越容易混入内部编号和
# 自相矛盾的保留/排除项。下列检查只提示，不阻断。
PROMPT_LENGTH_WARNING_CHARS = 2000
MAX_PANELS_PER_IMAGE = 4
_INTERNAL_JARGON = re.compile(r"\bv\d{3}\b|\bS\d{3}\b|TaskSpec|候选|预算|连续执行|规格|模型原图|生产包")
_PARTIAL_EXTRACT = re.compile(r"只提取|仅提取|只取|不继承|禁止继承")


def prompt_lint(spec: dict[str, Any], prompt: str) -> list[str]:
    """Return advisory warnings for patterns that repeatedly cost user rejections."""

    warnings: list[str] = []
    if len(prompt) > PROMPT_LENGTH_WARNING_CHARS:
        warnings.append(
            f"Prompt {len(prompt)} 字，超过 {PROMPT_LENGTH_WARNING_CHARS}；同一事实只写一次，把关系交给参考图而不是继续加字。"
        )
    jargon = sorted(set(_INTERNAL_JARGON.findall(prompt)))
    if jargon:
        warnings.append(
            "Prompt 含模型看不懂的内部编号或流程词："
            + "、".join(jargon[:8])
            + "；改写成画面内容（例如“S003 卧室”写成卧室的实际样子）。"
        )
    panel_count = len(spec.get("panels", []))
    if panel_count > MAX_PANELS_PER_IMAGE:
        warnings.append(
            f"单张图承载 {panel_count} 格；S009 实测两格一组再组合最稳，建议拆成每张 2–4 格。"
        )
    refs = spec.get("production", {}).get("references", [])
    contract_refs = spec.get("request_contract", {}).get("required_references", [])
    for index, ref in enumerate(refs, 1):
        contract_ref = contract_refs[index - 1] if index - 1 < len(contract_refs) and isinstance(contract_refs[index - 1], dict) else {}
        if ref.get("role") != "edit-target" and not (ref.get("prohibited_inheritance") or contract_ref.get("prohibited_inheritance")):
            warnings.append(f"Image {index} 没写 prohibited_inheritance；写明不要照搬它的背景、动作或布局，模型才不会把整张参考图抄过来。")
    for index, ref in enumerate(refs, 1):
        if ref.get("role") == "edit-target" and _PARTIAL_EXTRACT.search(str(ref.get("prompt_role") or "")):
            warnings.append(
                f"Image {index} 标为 edit-target 却只取局部元素；edit-target 会让模型沿用整张图构图，"
                "只借门体/物件时改用 object-reference 或 scene-reference。"
            )
    subject_text = " ".join(
        [spec["user_intent"]["goal"], spec["production"].get("composition", "")]
        + [panel.get("summary", "") for panel in spec.get("panels", [])]
    )
    design = spec.get("prompt_design")
    if isinstance(design, dict) and isinstance(design.get("page_brief"), str):
        subject_text += " " + design["page_brief"]
    if "未央" in subject_text and not any(ref.get("role") == "identity-reference" for ref in refs):
        warnings.append("画面包含未央但没有 identity-reference；v022 无参考生成曾导致幼态比例，请上传主用三视图。")
    panels = spec.get("panels", [])
    if len(panels) > 1:
        design = spec.get("prompt_design") if isinstance(spec.get("prompt_design"), dict) else {}
        if not _items(design.get("scene_lock")):
            warnings.append("多格页面没有 prompt_design.scene_lock；场景不一致多因各格各写一遍背景，请把共用空间只写一次。")
        if not _items(design.get("story_logic")):
            warnings.append("多格页面没有 prompt_design.story_logic；把因果顺序写成 1→2→3，避免前后格逻辑打架。")
        missing = [panel["panel_id"] for panel in panels if not _clean(panel.get("action")) or not _clean(panel.get("expression"))]
        if missing:
            warnings.append(
                f"{'、'.join(missing)} 缺少 action 或 expression；逐格写清身体动作（哪只手做什么）和神态（眼睛、眉、嘴），模型才不会自由发挥。"
            )
    return warnings


def prompt_metadata(spec: dict[str, Any]) -> dict[str, Any]:
    """Return package metadata for the opt-in compiler without leaking it into Prompt."""

    design = spec.get("prompt_design")
    if not isinstance(design, dict) or not any(value for value in design.values()):
        return {"profile": None, "compiler": None, "high_risk_boundaries": [], "uncertainties": [], "reference_coverage_gaps": []}
    profile = _clean(design.get("profile") or "natural-structured-v1")
    uncertainties: list[dict[str, Any]] = []
    for index, item in enumerate(design.get("uncertainties", []), 1):
        if isinstance(item, str) and _clean(item):
            uncertainties.append({"id": f"PROMPT-UNCERTAINTY-{index:02d}", "description": _clean(item), "blocks_generation": False})
        elif isinstance(item, dict) and _clean(item.get("description")):
            uncertainties.append({
                "id": _clean(item.get("id") or f"PROMPT-UNCERTAINTY-{index:02d}"),
                "description": _clean(item["description"]),
                "blocks_generation": bool(item.get("blocks_generation", False)),
            })
    coverage_gaps: list[dict[str, Any]] = []
    for index, item in enumerate(design.get("reference_coverage_gaps", []), 1):
        if isinstance(item, str) and _clean(item):
            coverage_gaps.append({"id": f"REFERENCE-COVERAGE-GAP-{index:02d}", "description": _clean(item), "blocks_generation": False})
        elif isinstance(item, dict) and _clean(item.get("description")):
            coverage_gaps.append({
                "id": _clean(item.get("id") or f"REFERENCE-COVERAGE-GAP-{index:02d}"),
                "description": _clean(item["description"]),
                "blocks_generation": bool(item.get("blocks_generation", False)),
            })
    return {
        "profile": profile,
        "compiler": f"twilight.visual-prompt/{profile}",
        "high_risk_boundaries": _unique(_items(design.get("high_risk_boundaries"))),
        "uncertainties": uncertainties,
        "reference_coverage_gaps": coverage_gaps,
    }
