#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import kb_search
import kb_session_brief
import kb_evidence
import kb_outcome_event
from kb_kinds import VALID_KINDS, parse_kind_filter, parse_legacy_type_filter
from kb_lib import (
    IdempotencyConflictError,
    JsonlSafetyError,
    expand_query,
    kb_base_dir,
    load_config,
    load_synonyms,
    now_iso,
    persist_idempotent_jsonl_record,
    validate_scope_anchor_bindings,
)


MATCH_FIELDS = (
    "title",
    "tags",
    "aliases",
    "trigger_terms",
    "source_paths",
    "key_files",
    "key_facts",
    "term",
    "definition",
    "story",
    "symptom",
    "root_cause",
    "solution",
    "solution_pattern",
    "design_pattern",
    "purpose",
    "business_logic",
    "repo",
    "branch",
)

SUMMARY_FIELDS = (
    "story",
    "root_cause",
    "solution",
    "solution_pattern",
    "design_pattern",
    "purpose",
    "business_logic",
    "symptom",
    "definition",
)

CURRENT_STATUSES = {"", "active", "current", "implemented", "decision_confirmed", "partial_current"}
RETRIEVAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
RETRIEVAL_RECEIPT_SCHEMA = "personal-kb.retrieval-receipt/v1"


def _retrieval_id(value: str) -> str:
    candidate = str(value or "").strip() or uuid.uuid4().hex
    if not RETRIEVAL_ID_RE.fullmatch(candidate):
        raise ValueError(
            "--retrieval-id must be 1-128 opaque characters using letters, digits, '.', '_', ':', or '-'"
        )
    return candidate


def retrieval_receipts_path(base_dir: Path | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "retrieval_receipts.jsonl"


def _scope_anchors(values: list[str] | tuple[str, ...] | None) -> list[str]:
    anchors: list[str] = []
    for raw in values or []:
        value = str(raw).strip()
        if not value:
            raise ValueError("--scope-anchor must be a non-empty string")
        if value not in anchors:
            anchors.append(value)
    return anchors


def _receipt_from_payload(
    payload: dict[str, Any],
    *,
    scope_anchors: list[str],
    created_at: str = "",
) -> dict[str, Any]:
    query = str(payload.get("query") or "")
    anchors = _scope_anchors(scope_anchors)
    validate_scope_anchor_bindings(query, anchors)
    hits: list[dict[str, str]] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            raise ValueError("retrieval items must be objects before receipt persistence")
        entry_id = str(item.get("entry_id") or "").strip()
        record_rev = str(item.get("record_rev") or "").strip()
        record_uid = str(item.get("record_uid") or "").strip()
        freshness_state = str(item.get("freshness_state") or "").strip()
        if not entry_id or not record_rev or not freshness_state:
            raise ValueError(
                "each retrieval receipt hit requires entry_id, record_rev, and freshness_state"
            )
        hits.append(
            {
                "entry_id": entry_id,
                "record_rev": record_rev,
                "freshness_state": freshness_state,
                **({"record_uid": record_uid} if record_uid else {}),
            }
        )

    return {
        "schema": RETRIEVAL_RECEIPT_SCHEMA,
        "retrieval_id": _retrieval_id(str(payload.get("retrieval_id") or "")),
        "query": query,
        "repo": str(payload.get("repo") or ""),
        "branch": str(payload.get("branch") or ""),
        "scope_anchors": anchors,
        "hits": hits,
        "created_at": created_at.strip() if isinstance(created_at, str) and created_at.strip() else now_iso(),
    }


def persist_retrieval_receipt(
    payload: dict[str, Any],
    *,
    scope_anchors: list[str],
    receipt_output: str | Path | None = None,
    base_dir: Path | None = None,
    created_at: str = "",
) -> dict[str, Any]:
    receipt = _receipt_from_payload(
        payload,
        scope_anchors=scope_anchors,
        created_at=created_at,
    )
    mirror = Path(receipt_output).expanduser() if receipt_output else None
    canonical, _appended = persist_idempotent_jsonl_record(
        retrieval_receipts_path(base_dir),
        receipt,
        id_field="retrieval_id",
        mirror_path=mirror,
    )
    return canonical

STRONG_FIELDS = {"title", "trigger_terms", "source_paths", "key_files"}
MEDIUM_FIELDS = {"tags", "aliases", "key_facts", "term", "definition", "repo", "branch"}
CJK_BRIDGE_FIELDS = STRONG_FIELDS | MEDIUM_FIELDS
CJK_BRIDGE_STOP_TERMS = {
    "一个",
    "不能",
    "什么",
    "任务",
    "使用",
    "内容",
    "可以",
    "图片",
    "图像",
    "处理",
    "已经",
    "应该",
    "当前",
    "怎么",
    "是否",
    "模型",
    "版本",
    "用户",
    "生成",
    "画面",
    "真正",
    "继续",
    "设计",
    "记录",
    "还是",
    "这个",
    "那个",
    "问题",
    "项目",
    "需要",
    "要求",
    "关系",
}
WEAK_FIELDS = {
    "story",
    "symptom",
    "root_cause",
    "solution",
    "solution_pattern",
    "design_pattern",
    "purpose",
    "business_logic",
}

LOW_SIGNAL_TERMS = {
    "ai",
    "agent",
    "agents",
    "kb",
    "personal-kb",
    "知识库",
    "项目",
    "系统",
    "功能",
    "问题",
    "优化",
    "设计",
    "流程",
    "使用",
    "分析",
    "历史",
    "记录",
    "已有",
    "当前",
    "最近",
    "今天",
    "昨天",
    "明天",
    "面试",
    "面试材料",
    "材料",
    "java",
    "python",
    "后端",
    "前端",
    "会话",
}

KB_RUNTIME_MARKERS = (
    "personal-kb",
    "skills/personal-kb",
    "kb_rag_context.py",
    "kb_closeout.py",
    "session brief",
    "session_brief",
    "rag-first",
)

KNOWN_DOMAIN_MARKERS = {
    "personal-kb": ("personal-kb", "personal kb", "personalkb", "kbskill", "kb skill"),
    "kb": ("知识库",),
    "rag": ("检索增强", "使用前检索"),
    "closeout": ("使用后", "加热"),
    "session brief": ("session brief", "session_brief"),
}

NON_KB_MAINTENANCE_MARKERS = (
    "更新所有 skill",
    "更新全部 skill",
    "所有 skill 和 mcp",
    "全部 skill 和 mcp",
    "安装 skill",
)

CONTEXT_GENERIC_TERMS = {
    "study",
    "recent-session",
    "recent_session",
    "session",
    "main",
    "master",
    "no-git",
    "skill",
    "skills",
    "plugin",
    "plugins",
    "插件",
    "mcp",
    "codex",
    "claude",
    "gemini",
}

ARTIFACT_QUERY_MARKERS = (
    "文档",
    "文件",
    "资料",
    "材料",
    "报告",
    "清单",
    "模板",
    "规范",
    "路径",
    "入口",
    "当前版本",
    "批准版本",
    "权威版本",
    "artifact",
    "artifact_locator",
    "canonical",
    "canonical_content",
    "source of truth",
)

FAULT_QUERY_MARKERS = (
    "故障",
    "报错",
    "异常",
    "错误",
    "失败",
    "卡死",
    "卡住",
    "闪退",
    "崩溃",
    "无响应",
    "不可用",
    "启动不了",
    "无法启动",
    "不能启动",
    "无法输入",
    "不能输入",
    "连接不上",
    "超时",
    "排查",
    "修复",
    "根因",
    "问题",
    "error",
    "exception",
    "timeout",
    "traceid",
    "500",
)

PRIOR_DECISION_MARKERS = (
    "之前已经决定",
    "之前决定",
    "以前决定",
    "上次决定",
    "按上次决定",
    "上次确认",
    "按上次确认",
    "按之前决定",
    "按之前确认",
    "之前记录过",
    "已经记录过",
    "之前确认",
    "已经确认",
    "沿用上次",
    "沿用之前",
    "照上次",
    "按原来",
)

DECISION_QUERY_FILLERS = (
    *PRIOR_DECISION_MARKERS,
    "之前的那个",
    "前两天",
    "last time",
    "previously",
    "agreed",
    "decided",
    "confirmed",
    "决定过",
    "记录过",
    "确认过",
    "已决定",
    "已记录",
    "已确认",
    "决定",
    "决策",
    "记录",
    "确认",
    "按上次",
    "按之前",
    "要不要",
    "是不是",
    "是否",
    "应该",
    "怎么处理",
    "怎么",
    "继续",
    "执行",
    "处理",
    "对吧",
    "那个",
    "这个",
)

DECISION_TOPIC_MARKERS = (
    "版本",
    "结构",
    "格式",
    "范围",
    "仓库",
    "分支",
    "路径",
    "目录",
    "模块",
    "组件",
    "接口",
    "配置",
    "部署",
    "命名",
    "验收",
    "工作流",
    "方案",
    "架构",
    "技术栈",
)

DECISION_AUTHORITY_MARKERS = (
    "user_confirmed",
    "user-confirmed",
    "用户确认",
    "用户明确确认",
    "verified_summary",
    "canonical",
    "authoritative",
    "权威",
    "唯一事实源",
)

USER_CONFIRMATION_MARKERS = (
    "用户明确确认",
    "用户确认",
    "用户明确要求",
    "user confirmed",
    "explicitly confirmed by user",
)

PLANNER_ANCHOR_EXCLUDED_GROUPS = {"task", "specific-terms", "hard-anchors", "prior-decision"}

MAP_ANCHOR_FIELDS = {"title", "tags", "aliases", "trigger_terms", "source_paths", "key_files"}
SESSION_BRIEF_ANCHOR_FIELDS = {"title", "anchors", "queries"}


@dataclass(frozen=True)
class QueryPlan:
    name: str
    query: str
    weight: float = 0.0
    match_mode: str | None = None


def _query_terms(query: str) -> list[str]:
    return kb_search.extract_query_terms(query, include_cjk_ngrams=True)


def _split_query_terms(query: str) -> list[str]:
    return kb_search.extract_query_terms(query, include_cjk_ngrams=False)


def _known_domain_terms(query: str) -> list[str]:
    lower = query.lower()
    compact = re.sub(r"[\s_-]+", "", lower)
    terms: list[str] = []
    for canonical, markers in KNOWN_DOMAIN_MARKERS.items():
        if any(marker in lower or re.sub(r"[\s_-]+", "", marker) in compact for marker in markers):
            terms.append(canonical)
    return terms


def _load_query_intents() -> list[dict[str, Any]]:
    path = Path(__file__).resolve().parent.parent / "references" / "query_intents.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _intent_plans(query: str) -> list[QueryPlan]:
    lower = query.lower()
    plans: list[QueryPlan] = []
    for item in _load_query_intents():
        markers = [str(value).strip().lower() for value in item.get("markers", []) if str(value).strip()]
        required_any = [str(value).strip().lower() for value in item.get("required_any", []) if str(value).strip()]
        negative_markers = [str(value).strip().lower() for value in item.get("negative_markers", []) if str(value).strip()]
        anchors = [str(value).strip() for value in item.get("anchors", []) if str(value).strip()]
        if not markers or not anchors or not any(marker in lower for marker in markers):
            continue
        if required_any and not any(marker in lower for marker in required_any):
            continue
        if negative_markers and any(marker in lower for marker in negative_markers):
            continue
        try:
            weight = float(item.get("weight") or 0.8)
        except (TypeError, ValueError):
            continue
        plans.append(
            QueryPlan(
                str(item.get("name") or "intent"),
                " ".join(anchors),
                weight,
                "any",
            )
        )
    return plans


def _query_planning_terms(query: str) -> list[str]:
    terms = _split_query_terms(query)
    domain_terms = _known_domain_terms(query)
    if "personal-kb" in domain_terms:
        terms = [term for term in terms if term not in {"kbskill", "personalkb"}]
    for token in re.findall(r"[a-z][a-z0-9_.-]*", query.lower()):
        if "personal-kb" in domain_terms and token in {"kbskill", "personalkb"}:
            continue
        if len(token) >= 2 and token not in terms:
            terms.append(token)
    for marker in domain_terms:
        if marker not in terms:
            terms.append(marker)
    return terms


def _is_code_like(term: str) -> bool:
    return bool(re.search(r"[a-z][\w-]*\.(py|md|json|ya?ml|toml|java|ts|tsx|js|jsx)$", term)) or bool(
        re.search(r"[/\\_.:-]", term)
    )


# 版本号、分格号和纯数字几乎出现在每条视觉记录里（v002、P3、01~04），
# 单独命中不能证明相关；故事编号 S008 等仍是具体锚点。
ORDINAL_TERM_RE = re.compile(r"(?:[vp]?\d{1,3})(?:[-~]p?\d{1,3})?")


def _is_low_signal_term(term: str) -> bool:
    value = term.strip().lower()
    if not value:
        return True
    if ORDINAL_TERM_RE.fullmatch(value):
        return True
    if _is_code_like(value):
        return False
    if len(value) < 2:
        return True
    if value in LOW_SIGNAL_TERMS:
        return True
    return False


def _specific_terms(terms: list[str]) -> list[str]:
    out: list[str] = []
    for term in terms:
        value = term.strip().lower()
        if len(value) > 10 and re.search(r"[\u4e00-\u9fff]", value) and not _is_code_like(value):
            continue
        if value and not _is_low_signal_term(value) and value not in out:
            out.append(value)
    return out


def _contains_any(terms: list[str], values: set[str]) -> bool:
    return any(term in values for term in terms)


def _has_query_text(query: str, *needles: str) -> bool:
    lower = query.lower()
    return any(needle.lower() in lower for needle in needles)


def _is_kb_runtime_query(query: str) -> bool:
    split_terms = _query_planning_terms(query)
    domain_terms = {"kb", "personal-kb", "知识库", "rag", "closeout", "sidecar", "向量", "brief"}
    return _contains_any(split_terms, domain_terms) or _has_query_text(
        query,
        "kb_",
        "personal kb",
        "加热",
        "使用后",
        "检索增强",
        "session brief",
    )


def _is_non_kb_maintenance_query(query: str) -> bool:
    lower = query.lower()
    if _is_kb_runtime_query(query):
        return False
    return any(marker in lower for marker in NON_KB_MAINTENANCE_MARKERS)


def _is_artifact_query(query: str) -> bool:
    lower = query.lower()
    return any(marker.lower() in lower for marker in ARTIFACT_QUERY_MARKERS)


def _is_fault_query(query: str) -> bool:
    lower = query.lower()
    return any(marker.lower() in lower for marker in FAULT_QUERY_MARKERS)


def _is_prior_decision_query(query: str) -> bool:
    lower = query.lower()
    if any(marker.lower() in lower for marker in PRIOR_DECISION_MARKERS):
        return True
    if re.search(r"(?:last time|previously).{0,32}(?:agreed|decided|confirmed)", lower):
        return True
    if re.search(r"(?:agreed|decided|confirmed).{0,32}(?:last time|previously)", lower):
        return True
    ambiguous_history = any(marker in lower for marker in ("之前的那个", "前两天"))
    decision_context = any(
        marker in lower
        for marker in (
            "决定",
            "确认",
            "版本",
            "备选",
            "保留",
            "沿用",
            "口径",
            "方案",
            "结构",
            "格式",
            "配置",
            "范围",
            "路径",
            "命名",
            "验收",
            "工作流",
        )
    )
    return ambiguous_history and decision_context


def _concrete_query_terms(query: str) -> list[str]:
    return [
        term
        for term in _specific_terms(_query_planning_terms(query))
        if term not in CONTEXT_GENERIC_TERMS
    ]


def _decision_subject_terms(query: str) -> list[str]:
    cleaned = query.lower()
    for filler in sorted(DECISION_QUERY_FILLERS, key=len, reverse=True):
        cleaned = cleaned.replace(filler.lower(), " ")

    terms = _concrete_query_terms(cleaned)
    lower = query.lower()
    for marker in DECISION_TOPIC_MARKERS:
        if marker.lower() in lower and marker.lower() not in terms:
            terms.append(marker.lower())
    return terms


def _is_decision_candidate(entry: dict[str, Any]) -> bool:
    if _status_value(entry) == "decision_confirmed":
        return True
    if entry.get("kind") != "requirement":
        return False
    return _has_explicit_decision_authority(entry)


def _has_explicit_decision_authority(entry: dict[str, Any]) -> bool:
    if entry.get("user_confirmed") is True:
        return True

    confirmed_by = str(entry.get("confirmed_by") or "").strip().lower()
    if confirmed_by in {"user", "the_user", "用户", "用户本人"}:
        return True

    for field in ("authority", "evidence_level", "decision_authority", "confirmation_source"):
        value = str(entry.get(field) or "").strip().lower()
        if value and any(marker in value for marker in DECISION_AUTHORITY_MARKERS):
            return True

    evidence_refs = entry.get("evidence_refs")
    if not isinstance(evidence_refs, list):
        return False
    for ref in evidence_refs:
        if not isinstance(ref, dict):
            continue
        ref_type = str(ref.get("type") or "").strip().lower()
        if ref_type not in {"conversation", "user_confirmation", "decision"}:
            continue
        text = " ".join(str(value) for value in ref.values() if value is not None).lower()
        if any(marker in text for marker in USER_CONFIRMATION_MARKERS):
            return True
    return False


def _term_matches_text(term: str, text: str) -> bool:
    value = term.strip().lower()
    haystack = text.lower()
    if not value:
        return False
    if re.fullmatch(r"[a-z0-9_.-]+", value):
        normalized_value = re.sub(r"[\s_-]+", "-", value)
        normalized_text = re.sub(r"[\s_-]+", "-", haystack)
        if len(normalized_value) <= 3:
            return bool(
                re.search(
                    rf"(?<![a-z0-9]){re.escape(normalized_value)}(?![a-z0-9])",
                    normalized_text,
                )
            )
        return normalized_value in normalized_text
    return value in haystack


def _matched_anchor_terms(entry: dict[str, Any], terms: list[str], fields: set[str]) -> set[str]:
    matched: set[str] = set()
    for field in fields:
        text = _field_text(entry.get(field))
        if not text:
            continue
        matched.update(term for term in terms if _term_matches_text(term, text))
    return matched


def _has_term_match(entry: dict[str, Any], terms: list[str], fields: set[str]) -> bool:
    return bool(_matched_anchor_terms(entry, terms, fields))


def _candidate_cjk_bridge_terms(
    entry: dict[str, Any],
    query: str,
    *,
    fields: set[str] | None = None,
) -> list[str]:
    """Find candidate-local Chinese anchors without accepting generic overlap."""
    def is_generic(term: str) -> bool:
        if term in CJK_BRIDGE_STOP_TERMS:
            return True
        residual = term
        for stop_term in sorted(CJK_BRIDGE_STOP_TERMS, key=len, reverse=True):
            residual = residual.replace(stop_term, "")
        if len(residual) < 2:
            return True
        reachable = {0}
        for offset in range(len(term)):
            if offset not in reachable:
                continue
            for stop_term in CJK_BRIDGE_STOP_TERMS:
                if term.startswith(stop_term, offset):
                    reachable.add(offset + len(stop_term))
        return len(term) in reachable

    selected_fields = fields or CJK_BRIDGE_FIELDS
    haystack = unicodedata.normalize(
        "NFKC",
        " ".join(_field_text(entry.get(field)) for field in selected_fields),
    ).lower()
    if not haystack:
        return []

    matches: list[str] = []
    normalized_query = unicodedata.normalize("NFKC", str(query or "")).lower()
    for chunk in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", normalized_query):
        cleaned = chunk
        for stop_term in sorted(CJK_BRIDGE_STOP_TERMS, key=len, reverse=True):
            cleaned = cleaned.replace(stop_term, " ")
        for segment in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff]+", cleaned):
            for width in range(min(10, len(segment)), 1, -1):
                for index in range(0, len(segment) - width + 1):
                    term = segment[index : index + width]
                    if is_generic(term) or term not in haystack:
                        continue
                    if any(term in existing for existing in matches):
                        continue
                    matches.append(term)

    informative = [term for term in matches if not is_generic(term)]
    if any(len(term) >= 3 for term in informative):
        return informative[:8]
    if len(informative) >= 2 and sum(len(term) for term in informative[:4]) >= 4:
        return informative[:8]
    return []


def _expanded_anchor_terms(
    terms: list[str],
    *,
    synonyms: dict[str, Any],
    enabled: bool,
) -> list[str]:
    expanded: list[str] = list(terms)
    if not enabled:
        return expanded
    for term in terms:
        for variant in expand_query(term, synonyms):
            value = variant.strip().lower()
            if value and not _is_low_signal_term(value) and value not in CONTEXT_GENERIC_TERMS and value not in expanded:
                expanded.append(value)
    return expanded


def _planner_anchor_terms(plan: QueryPlan) -> list[str]:
    if plan.name in PLANNER_ANCHOR_EXCLUDED_GROUPS:
        return []
    return _concrete_query_terms(plan.query)


def _effective_anchor_terms(
    original_terms: list[str],
    *,
    plan: QueryPlan,
    synonyms: dict[str, Any],
    should_expand: bool,
) -> list[str]:
    terms = _expanded_anchor_terms(original_terms, synonyms=synonyms, enabled=should_expand)
    for term in _planner_anchor_terms(plan):
        if term not in terms:
            terms.append(term)
    return terms


def _map_has_concrete_anchor(
    entry: dict[str, Any],
    query: str,
    *,
    anchor_terms: list[str] | None = None,
) -> bool:
    terms = anchor_terms if anchor_terms is not None else _concrete_query_terms(query)
    return bool(terms) and _has_term_match(entry, terms, MAP_ANCHOR_FIELDS)


def _session_brief_has_concrete_anchor(
    item: dict[str, Any],
    query: str,
    *,
    anchor_terms: list[str] | None = None,
) -> bool:
    terms = anchor_terms if anchor_terms is not None else _concrete_query_terms(query)
    if not terms:
        return False
    return _has_term_match(item, terms, SESSION_BRIEF_ANCHOR_FIELDS)


def _append_warning(item: dict[str, Any], warning: str) -> None:
    existing = str(item.get("warning") or "").strip()
    if warning in existing:
        return
    item["warning"] = f"{existing}; {warning}" if existing else warning


def _add_plan(plans: list[QueryPlan], seen: set[str], plan: QueryPlan) -> None:
    query = " ".join(plan.query.split())
    if not query:
        return
    key = query.lower()
    if key in seen:
        return
    plans.append(QueryPlan(plan.name, query, plan.weight, plan.match_mode))
    seen.add(key)


def _plan_query_groups(query: str, *, enabled: bool = True) -> list[QueryPlan]:
    if not enabled:
        return [QueryPlan("task", query, 0.0, None)]

    split_terms = _query_planning_terms(query)
    specific = _specific_terms(split_terms)
    hard = [term for term in specific if _is_code_like(term) or any(ch.isdigit() for ch in term)]

    plans: list[QueryPlan] = []
    seen: set[str] = set()

    domain_terms = {"kb", "personal-kb", "知识库", "rag", "closeout", "sidecar", "向量"}
    is_kb_task = _contains_any(split_terms, domain_terms) or _has_query_text(
        query, "kb_", "personal kb", "加热", "使用后", "检索增强"
    )

    # Configured intent groups go first so broad terms cannot fill the result
    # window before a concrete query anchor is searched.
    for intent_plan in _intent_plans(query):
        if intent_plan.name == "retrieval-expansion" and hard:
            intent_plan = QueryPlan(
                intent_plan.name,
                " ".join([*hard[:3], intent_plan.query]),
                intent_plan.weight,
                intent_plan.match_mode,
            )
        _add_plan(plans, seen, intent_plan)

    if _is_prior_decision_query(query):
        subject_terms = _decision_subject_terms(query)
        if subject_terms:
            _add_plan(
                plans,
                seen,
                QueryPlan(
                    "prior-decision",
                    " ".join([*subject_terms[:6], "稳定决策", "已确认", "口径"]),
                    1.10,
                    "any",
                ),
            )

    if is_kb_task:
        detail_terms = [term for term in specific if term not in {"personal-kb"}]
        if detail_terms:
            _add_plan(plans, seen, QueryPlan("personal-kb", "personal-kb " + " ".join(detail_terms[:5]), 0.70, "any"))
        else:
            _add_plan(plans, seen, QueryPlan("personal-kb", "personal-kb", 0.45, "any"))

    if _contains_any(split_terms, {"closeout"}) or _has_query_text(query, "加热", "使用后", "post-use"):
        _add_plan(plans, seen, QueryPlan("closeout", "personal-kb closeout kb_closeout.py 使用后加热记录", 0.90, "any"))

    if _contains_any(split_terms, {"rag"}) or _has_query_text(query, "检索增强", "使用前检索", "kb_rag_context"):
        _add_plan(plans, seen, QueryPlan("rag-runtime", "personal-kb RAG kb_rag_context.py 使用前检索", 0.85, "any"))

    if _contains_any(split_terms, {"sidecar", "vector", "embedding"}) or _has_query_text(query, "向量"):
        _add_plan(plans, seen, QueryPlan("vector-sidecar", "personal-kb vector sidecar 向量 embedding", 0.75, "any"))

    if _has_query_text(query, "系统提示词", "agents.md", "claude.md", "entrypoint", "真实入口"):
        _add_plan(
            plans,
            seen,
            QueryPlan("prompt-entrypoint", "系统提示词.md AGENTS.md CLAUDE.md entrypoint personal-kb", 0.85, "any"),
        )

    if _has_query_text(query, "子 agent", "子agent", "subagent", "父会话", "父 会话", "scout"):
        _add_plan(plans, seen, QueryPlan("subagent", "personal-kb subagent parent scout closeout", 0.55, "any"))

    if hard:
        _add_plan(plans, seen, QueryPlan("hard-anchors", " ".join(hard[:6]), 0.60, "any"))
    if specific:
        _add_plan(plans, seen, QueryPlan("specific-terms", " ".join(specific[:6]), 0.35, "any"))

    _add_plan(plans, seen, QueryPlan("task", query, 0.0, None))
    return plans[:8]


def _field_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(item) for item in value if item is not None)
    if isinstance(value, dict):
        return " ".join(str(v) for v in value.values() if v is not None)
    return "" if value is None else str(value)


def _status_value(entry: dict[str, Any]) -> str:
    value = entry.get("status")
    return value.strip().lower().replace("-", "_") if isinstance(value, str) else ""


def _is_noncurrent(entry: dict[str, Any]) -> bool:
    return bool(entry.get("superseded_by")) or _status_value(entry) not in CURRENT_STATUSES


def _matched_fields(entry: dict[str, Any], terms: list[str]) -> list[str]:
    if not terms:
        return []
    matched: list[str] = []
    for field in MATCH_FIELDS:
        text = _field_text(entry.get(field)).lower()
        if text and any(term in text for term in terms):
            matched.append(field)
    return matched


def _matched_terms_by_field(entry: dict[str, Any], terms: list[str]) -> dict[str, list[str]]:
    term_values = []
    for term in terms:
        value = term.strip().lower()
        if value and value not in term_values:
            term_values.append(value)
    if not term_values:
        return {}

    matched: dict[str, list[str]] = {}
    for field in MATCH_FIELDS:
        text = _field_text(entry.get(field)).lower()
        if not text:
            continue
        hits = [term for term in term_values if term in text]
        if hits:
            matched[field] = hits
    return matched


def _match_quality(
    entry: dict[str, Any],
    *,
    terms: list[str],
    include_weak: bool,
) -> tuple[bool, float, str]:
    matched = _matched_terms_by_field(entry, terms)
    if not matched:
        return False, 0.0, "no lexical match"

    specific = set(_specific_terms(terms))
    strong_specific = []
    medium_specific = []
    weak_specific = []
    score = 0.0

    for field, hits in matched.items():
        if field in STRONG_FIELDS:
            field_weight = 5.0
        elif field in MEDIUM_FIELDS:
            field_weight = 3.0
        else:
            field_weight = 0.8

        for term in hits:
            is_specific = term in specific
            score += field_weight if is_specific else min(field_weight, 0.45)
            if not is_specific:
                continue
            if field in STRONG_FIELDS:
                strong_specific.append(term)
            elif field in MEDIUM_FIELDS:
                medium_specific.append(term)
            else:
                weak_specific.append(term)

    if specific:
        if strong_specific:
            return True, score + 5.0, "strong specific field match"
        if medium_specific:
            return True, score + 3.0, "medium specific field match"
        if weak_specific and include_weak:
            return True, score, "weak specific field match allowed"
        return False, score, "only weak or generic fields matched"

    if any(field in STRONG_FIELDS or field in MEDIUM_FIELDS for field in matched):
        return True, score, "generic strong/medium field match"
    return include_weak, score, "generic weak-only match"


def _confidence(fields: list[str], entry: dict[str, Any], quality_score: float = 0.0) -> float:
    if not fields:
        return 0.45

    score = 0.45

    if any(field in STRONG_FIELDS for field in fields):
        score += 0.28
    if any(field in MEDIUM_FIELDS for field in fields):
        score += 0.16
    if any(field in WEAK_FIELDS for field in fields):
        score += 0.08
    if quality_score >= 8:
        score += 0.06
    elif quality_score >= 4:
        score += 0.03
    if entry.get("source") in {"kb", "parent"}:
        score += 0.03
    if entry.get("_cross_project"):
        score -= 0.08

    return round(max(0.35, min(score, 0.95)), 2)


def _clip(text: str, limit: int) -> str:
    text = " ".join(line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.strip())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _summary(entry: dict[str, Any], limit: int) -> str:
    chunks: list[str] = []
    for field in SUMMARY_FIELDS:
        value = _field_text(entry.get(field)).strip()
        if value:
            chunks.append(value)
    if not chunks:
        return ""
    return _clip(" ".join(chunks), limit)


def _cross_project_map_summary(entry: dict[str, Any], limit: int) -> str:
    title = str(entry.get("title") or "").strip()
    repo = str(entry.get("repo") or entry.get("_from_project") or "").strip()
    branch = str(entry.get("branch") or "").strip()
    coordinate = "@".join(part for part in (repo, branch) if part)
    parts = [f"定位映射：{title}" if title else "定位映射"]
    if coordinate:
        parts.append(f"来源：{coordinate}")
    return _clip("；".join(parts), limit)


def _short_list(value: Any, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        if len(out) >= limit:
            break
    return out


def _item_char_size(item: dict[str, Any]) -> int:
    return len(json.dumps(item, ensure_ascii=False, sort_keys=True))


def _fit_item_to_char_budget(item: dict[str, Any], limit: int) -> dict[str, Any] | None:
    if limit <= 0:
        return None
    current = dict(item)
    if _item_char_size(current) <= limit:
        return current

    summary = str(item.get("summary", "") or "")
    if not summary:
        return None

    low = 0
    high = len(summary)
    best: dict[str, Any] | None = None
    while low <= high:
        mid = (low + high) // 2
        candidate = dict(item)
        candidate["summary"] = _clip(summary, mid) if mid > 0 else ""
        size = _item_char_size(candidate)
        if size <= limit:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def _apply_total_char_budget(items: list[dict[str, Any]], *, max_total_chars: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if max_total_chars <= 0:
        return items, None

    kept: list[dict[str, Any]] = []
    used_chars = 0
    clipped_last_item = False
    omitted_items = 0

    for index, item in enumerate(items):
        remaining = max_total_chars - used_chars
        if remaining <= 0:
            omitted_items = len(items) - index
            break

        candidate = _fit_item_to_char_budget(item, remaining)
        if candidate is None:
            omitted_items = len(items) - index
            break

        clipped_last_item = clipped_last_item or candidate.get("summary") != item.get("summary")
        kept.append(candidate)
        used_chars += _item_char_size(candidate)
        if candidate.get("summary") != item.get("summary"):
            omitted_items = len(items) - index - 1
            break

    if omitted_items <= 0 and not clipped_last_item:
        return kept, None
    return kept, {
        "max_total_chars": max_total_chars,
        "returned_item_chars": used_chars,
        "omitted_items": max(0, omitted_items),
        "clipped_last_item": clipped_last_item,
    }


def _recent_session_rank(item: dict[str, Any], *, index: int) -> float:
    raw_score = float(item.get("_score") or 0.0)
    confidence = float(item.get("confidence") or 0.0)
    return round(6.0 + raw_score * 0.55 + confidence * 2.4 - index * 0.05, 4)


def _attach_outcome_feedback(items: list[dict[str, Any]]) -> None:
    keys = {
        (
            str(item.get("repo") or "").strip(),
            str(item.get("branch") or "").strip(),
            str(item.get("entry_id") or "").strip(),
        )
        for item in items
        if str(item.get("entry_id") or "").strip()
    }
    feedback_by_key = kb_outcome_event.outcome_feedback_for_entries(keys)
    for item in items:
        key = (
            str(item.get("repo") or "").strip(),
            str(item.get("branch") or "").strip(),
            str(item.get("entry_id") or "").strip(),
        )
        feedback = feedback_by_key.get(key)
        if not feedback:
            continue
        rendered = dict(feedback)
        last_event = dict(rendered.get("last_event") or {})
        if item.get("cross_project"):
            last_event = {
                field: last_event.get(field)
                for field in (
                    "event_id",
                    "created_at",
                    "record_rev",
                    "recurrence",
                    "user_verdict",
                )
            }
        rendered["last_event"] = last_event
        item["outcome_feedback"] = rendered

        rejected = int(rendered.get("rejected_count") or 0)
        recurred = int(rendered.get("recurrence_observed_count") or 0)
        if rejected or recurred:
            _append_warning(
                item,
                f"prior outcome feedback requires recheck: rejected={rejected}, recurrence_observed={recurred}",
            )
        last_rev = str(last_event.get("record_rev") or "").strip()
        current_rev = str(item.get("record_rev") or "").strip()
        if last_rev and current_rev and last_rev != current_rev:
            _append_warning(item, "latest outcome feedback applies to an earlier record revision")


def _is_personal_kb_runtime_entry(entry: dict[str, Any]) -> bool:
    combined = " ".join(
        _field_text(entry.get(field)).lower()
        for field in ("title", "tags", "aliases", "trigger_terms", "source_paths", "key_files")
    )
    return any(marker in combined for marker in KB_RUNTIME_MARKERS)


def _compact_entry(
    raw_entry: dict[str, Any],
    formatted_entry: dict[str, Any],
    *,
    terms: list[str],
    max_snippet_chars: int,
    quality_score: float = 0.0,
) -> dict[str, Any]:
    fields = _matched_fields(raw_entry, terms)
    warnings: list[str] = []
    warning = formatted_entry.get("_warning") or raw_entry.get("_warning") or ""
    if warning:
        warnings.append(str(warning))
    status = _status_value(formatted_entry) or _status_value(raw_entry)
    superseded_by = formatted_entry.get("superseded_by") or raw_entry.get("superseded_by")
    if status and status not in CURRENT_STATUSES:
        warnings.append(f"non-current KB record: status={status}")
    if superseded_by:
        warnings.append(f"superseded_by={superseded_by}")
    is_cross_project = bool(formatted_entry.get("_cross_project"))
    freshness = kb_evidence.verify_entry_evidence(raw_entry)
    freshness_state = str(freshness.get("state") or "legacy_unverified")
    record_rev = str(raw_entry.get("record_rev") or "").strip()
    if not record_rev:
        record_rev = kb_evidence.canonical_entry_revision(raw_entry)
    if freshness_state not in {"fresh", "fresh_worktree"} and freshness.get("warning"):
        warnings.append(str(freshness["warning"]))

    summary_entry = formatted_entry
    if is_cross_project and formatted_entry.get("kind") == "map":
        summary_entry = {**formatted_entry, "story": ""}

    retrieval_score = _confidence(fields, formatted_entry, quality_score)
    item = {
        "entry_id": formatted_entry.get("id") or raw_entry.get("id") or "",
        "kind": formatted_entry.get("kind") or raw_entry.get("kind") or "",
        "title": formatted_entry.get("title") or raw_entry.get("title") or "",
        "repo": formatted_entry.get("repo") or raw_entry.get("repo") or "",
        "branch": formatted_entry.get("branch") or raw_entry.get("branch") or "",
        # confidence is retained as a compatibility alias. It is query match
        # quality, not the probability that the historical fact is still true.
        "retrieval_score": retrieval_score,
        "confidence": retrieval_score,
        "record_rev": record_rev,
        "record_uid": kb_evidence.stable_record_uid(raw_entry),
        "semantic_rev": str(raw_entry.get("semantic_rev") or record_rev),
        "evidence_rev": str(raw_entry.get("evidence_rev") or ""),
        "freshness_state": freshness_state,
        "freshness_scope": freshness.get("scope", "local_head"),
        "evidence_strength": kb_evidence.evidence_strength(raw_entry, freshness),
        "applicability_state": (
            "cross_project_review" if is_cross_project else freshness.get("applicability_state", "unknown")
        ),
        "why_matched": ("matched " + ", ".join(fields[:6])) if fields else "ranked by KB search",
        "matched_fields": fields,
        "summary": _summary(summary_entry, max_snippet_chars),
        "source_paths": [] if is_cross_project else _short_list(formatted_entry.get("source_paths", raw_entry.get("source_paths")), 3),
        "key_files": [] if is_cross_project else _short_list(formatted_entry.get("key_files", raw_entry.get("key_files")), 3),
    }
    if is_cross_project and item["kind"] == "map" and not item["summary"]:
        item["summary"] = _cross_project_map_summary(formatted_entry, max_snippet_chars)
    if warnings:
        item["warning"] = "; ".join(warnings)
    if is_cross_project:
        item["cross_project"] = True
        item["from_project"] = formatted_entry.get("_from_project") or raw_entry.get("repo", "")
    return item


def _parse_allowed_kinds(kind_filter: str, legacy_type_filter: str) -> list[str]:
    if legacy_type_filter.strip():
        legacy_kinds = parse_legacy_type_filter(legacy_type_filter)
        if kind_filter.strip():
            return list(dict.fromkeys([*parse_kind_filter(kind_filter), *legacy_kinds]))
        return legacy_kinds
    return parse_kind_filter(kind_filter)


def _recent_cutoff(value: str) -> datetime | None:
    if not value:
        return None
    if not kb_search.TIME_INDEX_AVAILABLE or not kb_search.parse_recent_param:
        raise ValueError("--recent requires time index support")
    days = kb_search.parse_recent_param(value)
    return datetime.now() - timedelta(days=days)


def build_context(args: argparse.Namespace) -> dict[str, Any]:
    if args.min_confidence < 0.0 or args.min_confidence > 1.0:
        raise ValueError("--min-confidence must be between 0 and 1")
    if args.max_total_chars < 0:
        raise ValueError("--max-total-chars must be >= 0")
    retrieval_id = _retrieval_id(getattr(args, "retrieval_id", ""))

    allowed_kinds = _parse_allowed_kinds(args.kind_filter, args.legacy_type_filter)
    config = load_config()
    should_expand = args.expand or config.get("search", {}).get("expand_queries", False)
    synonyms = load_synonyms()
    is_kb_runtime_query = _is_kb_runtime_query(args.query)
    non_kb_maintenance_query = _is_non_kb_maintenance_query(args.query)
    artifact_query = _is_artifact_query(args.query)
    fault_query = _is_fault_query(args.query)
    prior_decision_query = _is_prior_decision_query(args.query)
    decision_subject_terms = _decision_subject_terms(args.query) if prior_decision_query else []
    concrete_query_terms = (
        decision_subject_terms if prior_decision_query else _concrete_query_terms(args.query)
    )

    search_args = argparse.Namespace(
        global_search=args.global_search,
        search_in=args.search_in,
        repo=args.repo,
        branch=args.branch,
        match_mode=args.match_mode,
    )
    recent_cutoff = _recent_cutoff(args.recent)
    requested_limit = max(0, args.limit)
    search_limit = requested_limit if args.include_noncurrent else max(requested_limit * 4, requested_limit + 10)

    plans = _plan_query_groups(args.query, enabled=not args.no_plan)
    session_anchor_terms: list[str] = []
    for plan in plans:
        for term in _effective_anchor_terms(
            concrete_query_terms,
            plan=plan,
            synonyms=synonyms,
            should_expand=should_expand,
        ):
            if term not in session_anchor_terms:
                session_anchor_terms.append(term)
    original_terms = _query_planning_terms(args.query)
    required_tags = kb_search._parse_tags(args.tags)
    reference_repo = None
    reference_branch = None
    candidates: dict[str, dict[str, Any]] = {}
    rejected_count = 0
    rejected_nonactionable_count = 0
    query_group_payload: list[dict[str, str]] = []

    if not args.no_session_briefs:
        query_group_payload.append({"name": "recent-session", "query": args.query})
        recent_briefs = kb_session_brief.search_recent_briefs(
            args.query,
            cwd=Path.cwd(),
            repo_name_override=(args.repo.strip() or None),
            branch_override=(args.branch.strip() or None),
            recent_days=max(1, args.session_brief_days),
            limit=min(args.session_brief_limit, requested_limit),
            include_cross_repo=args.global_search,
            max_snippet_chars=max(80, args.max_snippet_chars),
        )
        for index, item in enumerate(recent_briefs):
            entry_id = item.get("entry_id")
            if not entry_id:
                continue
            if not _session_brief_has_concrete_anchor(
                item,
                args.query,
                anchor_terms=session_anchor_terms,
            ):
                rejected_count += 1
                continue
            item["record_rev"] = str(item.get("record_rev") or "").strip() or kb_evidence.canonical_entry_revision(item)
            item["retrieval_score"] = float(item.get("confidence") or 0.0)
            item["freshness_state"] = "runtime_recent"
            item["freshness_scope"] = "session_brief_window"
            item["evidence_strength"] = "runtime"
            item["applicability_state"] = "current"
            item["query_groups"] = ["recent-session"]
            item["_score"] = _recent_session_rank(item, index=index)
            candidates[entry_id] = item

    for plan_index, plan in enumerate(plans):
        query_group_payload.append({"name": plan.name, "query": plan.query})
        group_args = argparse.Namespace(
            global_search=args.global_search,
            search_in=args.search_in,
            repo=args.repo,
            branch=args.branch,
            match_mode=plan.match_mode or args.match_mode,
        )
        stderr_capture = io.StringIO()
        stderr_context = contextlib.nullcontext() if args.debug else contextlib.redirect_stderr(stderr_capture)
        with stderr_context:
            raw_results, ctx = kb_search._search_once(
                query=plan.query,
                args=group_args,
                allowed_kinds=set(allowed_kinds) if allowed_kinds else None,
                required_tags=required_tags,
                recent_cutoff=recent_cutoff,
                should_expand=should_expand,
                synonyms=synonyms,
                limit=search_limit,
            )

        if reference_repo is None and not args.global_search and ctx is not None:
            reference_repo = ctx.repo_name
            reference_branch = ctx.branch

        for raw_rank, raw in enumerate(raw_results):
            if not args.include_noncurrent and _is_noncurrent(raw):
                continue
            if non_kb_maintenance_query and _is_personal_kb_runtime_entry(raw):
                rejected_count += 1
                continue
            bridge_terms = _candidate_cjk_bridge_terms(raw, args.query)
            if prior_decision_query:
                decision_matches = _has_term_match(raw, decision_subject_terms, set(MATCH_FIELDS))
                if not _is_decision_candidate(raw) or not (decision_matches or bridge_terms):
                    rejected_count += 1
                    continue
            effective_anchor_terms = _effective_anchor_terms(
                concrete_query_terms,
                plan=plan,
                synonyms=synonyms,
                should_expand=should_expand,
            )
            anchor_matches = _matched_anchor_terms(raw, effective_anchor_terms, MAP_ANCHOR_FIELDS)
            anchor_matches.update(bridge_terms)
            if effective_anchor_terms and not args.include_weak and not anchor_matches:
                rejected_count += 1
                continue
            if (
                fault_query
                and not args.include_weak
                and len(concrete_query_terms) >= 2
                and len(anchor_matches) < 2
            ):
                rejected_count += 1
                continue
            if (raw.get("kind") == "map" or raw.get("artifact_locator")) and not artifact_query:
                if not _map_has_concrete_anchor(
                    raw,
                    args.query,
                    anchor_terms=effective_anchor_terms,
                ):
                    rejected_count += 1
                    continue
            quality_terms = list(original_terms)
            for term in _query_planning_terms(plan.query):
                if term not in quality_terms:
                    quality_terms.append(term)
            for term in effective_anchor_terms:
                if term not in quality_terms:
                    quality_terms.append(term)
            for term in bridge_terms:
                if term not in quality_terms:
                    quality_terms.append(term)
            usable, quality_score, _quality_reason = _match_quality(
                raw,
                terms=quality_terms,
                include_weak=args.include_weak,
            )
            if not usable:
                rejected_count += 1
                continue

            if args.global_search:
                formatted = kb_search._format_cross_project_entry(raw, "__global_search__")
            else:
                formatted = kb_search._format_cross_project_entry(raw, reference_repo)

            merged_terms = _query_terms(f"{args.query} {plan.query}")
            for term in effective_anchor_terms:
                if term not in merged_terms:
                    merged_terms.append(term)
            for term in bridge_terms:
                if term not in merged_terms:
                    merged_terms.append(term)
            item = _compact_entry(
                raw,
                formatted,
                terms=merged_terms,
                max_snippet_chars=max(80, args.max_snippet_chars),
                quality_score=quality_score,
            )
            if (
                item.get("cross_project")
                and item.get("kind") in {"issue", "pitfall", "experience", "implementation"}
                and not item.get("summary")
            ):
                rejected_nonactionable_count += 1
                continue
            entry_id = item.get("entry_id")
            if not entry_id:
                continue

            status_penalty = 2.0 if _is_noncurrent(raw) else 0.0
            score = (
                quality_score
                + plan.weight
                + float(item.get("confidence") or 0.0)
                + max(0.0, 0.25 - raw_rank * 0.01)
                - plan_index * 0.03
                - status_penalty
            )
            if not is_kb_runtime_query and _is_personal_kb_runtime_entry(raw):
                score -= 1.5
            if fault_query:
                kind = str(raw.get("kind") or "")
                if kind == "issue":
                    score += 4.5
                elif kind == "pitfall":
                    score += 4.0
                elif kind == "experience":
                    score += 2.5
                if not artifact_query:
                    if raw.get("artifact_locator"):
                        score -= 5.0
                    elif kind == "map":
                        score -= 2.5
            if prior_decision_query and _is_decision_candidate(raw):
                score += 3.5
                if _status_value(raw) == "decision_confirmed":
                    score += 1.0
                _append_warning(
                    item,
                    "historical decision hint; verify against the current request and current evidence before applying",
                )

            existing = candidates.get(entry_id)
            if existing is None:
                item["query_groups"] = [plan.name]
                item["_score"] = round(score, 4)
                candidates[entry_id] = item
                continue

            groups = existing.setdefault("query_groups", [])
            if plan.name not in groups:
                groups.append(plan.name)
            if score > float(existing.get("_score") or 0.0):
                item["query_groups"] = groups
                item["_score"] = round(score, 4)
                candidates[entry_id] = item

    items = sorted(candidates.values(), key=lambda item: float(item.get("_score") or 0.0), reverse=True)
    for item in items:
        item.pop("_score", None)
    filtered_low_confidence = 0
    if args.min_confidence > 0.0:
        retained: list[dict[str, Any]] = []
        for item in items:
            if float(item.get("retrieval_score", item.get("confidence")) or 0.0) >= args.min_confidence:
                retained.append(item)
            else:
                filtered_low_confidence += 1
        items = retained

    items = items[:requested_limit]
    _attach_outcome_feedback(items)
    items, truncation = _apply_total_char_budget(items, max_total_chars=args.max_total_chars)

    payload = {
        "retrieval_id": retrieval_id,
        "query": args.query,
        "hit_count": len(items),
        "limit": requested_limit,
        "mode": "read_only_rag_context",
        "repo": "global" if args.global_search else (reference_repo or ""),
        "branch": (args.branch.strip() if args.global_search else (reference_branch or args.branch.strip())),
        "scope_anchors": _scope_anchors(getattr(args, "scope_anchor", [])),
        "query_groups": query_group_payload,
        "rejected_weak_count": rejected_count,
        "items": items,
    }
    if filtered_low_confidence:
        payload["filtered_low_confidence_count"] = filtered_low_confidence
    if rejected_nonactionable_count:
        payload["rejected_nonactionable_count"] = rejected_nonactionable_count
    if truncation:
        payload["truncation"] = truncation
    return payload


def _print_markdown(payload: dict[str, Any]) -> None:
    retrieval_id = payload.get("retrieval_id", "")
    query = payload.get("query", "")
    items = payload.get("items", [])
    query_groups = payload.get("query_groups") or []
    group_names = [group.get("name") for group in query_groups if isinstance(group, dict) and group.get("name")]
    rejected_weak = payload.get("rejected_weak_count", 0)
    suffix = ""
    if group_names:
        suffix += f" groups={','.join(group_names[:6])}"
    if rejected_weak:
        suffix += f" rejected_weak={rejected_weak}"
    escaped_query = (
        str(query)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    sys.stdout.write(
        f'KB_RAG_CONTEXT query="{escaped_query}" retrieval_id="{retrieval_id}" hits={len(items)}{suffix}\n'
    )
    if not items:
        sys.stdout.write("No usable KB context found.\n")
        return

    for item in items:
        coord = "/".join(part for part in [item.get("repo"), item.get("branch")] if part)
        coord_text = f" ({coord})" if coord else ""
        sys.stdout.write(
            f"- [{item.get('entry_id')}] {item.get('kind')} {item.get('title')}"
            f"{coord_text} retrieval_score={item.get('retrieval_score', item.get('confidence'))}"
            f" freshness={item.get('freshness_state', 'unknown')}\n"
        )
        sys.stdout.write(f"  why: {item.get('why_matched')}\n")
        if item.get("summary"):
            sys.stdout.write(f"  note: {item.get('summary')}\n")
        sources = item.get("source_paths") or item.get("key_files") or []
        if sources:
            sys.stdout.write(f"  sources: {', '.join(sources)}\n")
        if item.get("warning"):
            sys.stdout.write(f"  warning: {item.get('warning')}\n")


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="Build compact read-only personal-kb context for RAG-style AI invocation."
    )
    parser.add_argument("query", help="Search terms for the current user request")
    parser.add_argument(
        "--retrieval-id",
        default="",
        help="Optional opaque runtime correlation ID; generated automatically when omitted",
    )
    parser.add_argument(
        "--scope-anchor",
        action="append",
        default=[],
        help="Concrete logical-task scope anchor whose value occurs in the query; repeatable",
    )
    parser.add_argument(
        "--receipt-output",
        default="",
        help="Optional path for an atomic single-JSON copy of the canonical retrieval receipt",
    )
    parser.add_argument("--repo", default="", help="Override repo bucket")
    parser.add_argument("--branch", default="", help="Override branch bucket")
    parser.add_argument(
        "--kind",
        dest="kind_filter",
        default="map,requirement,implementation,experience,issue,pitfall",
        help=f"Comma-separated kinds. Valid: {','.join(sorted(VALID_KINDS))}",
    )
    parser.add_argument("--type", dest="legacy_type_filter", default="", help="Deprecated alias mapped to --kind")
    parser.add_argument("--tags", default="", help="Comma-separated tags filter, match ANY")
    parser.add_argument("--limit", type=int, default=5, help="Max compact context items")
    parser.add_argument("--in", dest="search_in", choices=["kb", "summary", "all"], default="all")
    parser.add_argument("--global", dest="global_search", action="store_true", help="Scan all KB buckets")
    parser.add_argument("--match-mode", choices=["any", "all"], default="any")
    parser.add_argument("--no-plan", action="store_true", help="Disable task query planning and search only the raw query")
    parser.add_argument("--no-session-briefs", action="store_true", help="Skip recent session brief retrieval before long-term KB")
    parser.add_argument("--session-brief-days", type=int, default=2, help="Recent session brief window in days")
    parser.add_argument("--session-brief-limit", type=int, default=2, help="Max recent session brief hits")
    parser.add_argument("--include-weak", action="store_true", help="Include weak story-only matches in RAG output")
    parser.add_argument("--debug", action="store_true", help="Show internal search warnings from planned query groups")
    parser.add_argument("--expand", action="store_true", help="Enable query expansion")
    parser.add_argument("--recent", default="", help="Only return recent entries, for example 7d or 2w")
    parser.add_argument("--include-noncurrent", action="store_true", help="Include draft/superseded/historical records")
    parser.add_argument("--min-confidence", type=float, default=0.0, help="Drop items below this confidence threshold (0-1)")
    parser.add_argument("--max-snippet-chars", type=int, default=360, help="Max summary chars per item")
    parser.add_argument("--max-total-chars", type=int, default=0, help="Cap total chars of returned compact items; 0 disables")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of compact text")
    args = parser.parse_args(argv)

    try:
        scope_anchors = _scope_anchors(args.scope_anchor)
        validate_scope_anchor_bindings(args.query, scope_anchors)
        payload = build_context(args)
        persist_retrieval_receipt(
            payload,
            scope_anchors=scope_anchors,
            receipt_output=args.receipt_output or None,
        )
    except (ValueError, IdempotencyConflictError, JsonlSafetyError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        if isinstance(exc, ValueError):
            return 2
        if isinstance(exc, IdempotencyConflictError):
            return 4
        return 5

    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2))
        sys.stdout.write("\n")
    else:
        _print_markdown(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
