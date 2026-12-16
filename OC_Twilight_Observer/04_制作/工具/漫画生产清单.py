#!/usr/bin/env python3
"""核对共享清单与提交条件；不推断视觉质量，不自动提交或修改图片。"""
from __future__ import annotations

import argparse
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
from typing import NamedTuple
import unicodedata

import 漫画清单存储 as storage
from 漫画提示词留档 import (MANIFEST_PATH, candidate_review_records, historical_manifest, next_day_description,
                      production_actor_allowed, prompt_archive_gate, repo_path, rows_from, staged_manifest, text_value)

import DotP06合成门禁 as composite

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / MANIFEST_PATH
FOCUSES = {"identity_outfit", "anatomy_position", "exact_text", "balloons_reading", "continuity_regression"}
MAX_REPAIR_ROUND = 5
MIN_FINAL_PASSES = 3
READER_IMPACT_POLICY = "reader-impact-v1"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".avif"}


BASE_PAGE_TOTALS_20261126 = (9, 7, 8, 6, 6, 8, 6, 10, 8, 6)
BASE_EXPRESSION_POLICY_EFFECTIVE_AT = datetime.fromisoformat("2026-12-08T06:15:01.833705+00:00")
UNLIMITED_IMAGE_POLICY = "OC_Twilight_Observer/04_制作/Dot两批图位不限次授权.json"
UNLIMITED_IMAGE_CYCLES = {
    "WEIYANG-20261126": frozenset(f"DS20261126-{n:02}" for n in range(1, 11)),
    "WEIYANG-20261211": frozenset(f"DS20261211-{n:02}" for n in range(1, 4)),
}


def thresholds_are_advisory(image) -> bool:
    # 用户明确调整的是本批 74 个基础页；同篇4K和参考素材不套用。
    if not isinstance(image, dict) or image.get("kind") != "comic":
        return False
    iid = image.get("image_id")
    matched = re.fullmatch(r"(DS20261126-(0[1-9]|10))-P(0[1-9]|10)", iid) if isinstance(iid, str) else None
    return bool(matched and image.get("story_id") == matched[1]
                and int(matched[3]) <= BASE_PAGE_TOTALS_20261126[int(matched[2]) - 1])


@lru_cache(maxsize=16)
def _unlimited_image_policy(path, size, modified):
    try:
        record = json.loads(path.read_bytes())
        cycles = record["cycles"]
        if (record["authorization_status"] == "user_confirmed"
                and record["request_limit"] is None and record["repair_round_limit"] is None
                and repo_path(record["evidence"])
                and cycles.keys() == UNLIMITED_IMAGE_CYCLES.keys()
                and all(isinstance(cycles[cycle], list) and len(cycles[cycle]) == len(stories)
                        and frozenset(cycles[cycle]) == stories for cycle, stories in UNLIMITED_IMAGE_CYCLES.items())):
            return review_time(record["authorized_at"])
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None
    return None


def unlimited_image_authorized_at(image, *, root=ROOT):
    """仅在用户已确认的两批稳定图位生效，历史额度和 4K 另走原门禁。"""
    if not isinstance(image, dict):
        return None
    sid = image.get("story_id")
    iid = image.get("image_id")
    kind = image.get("kind")
    if (not isinstance(sid, str) or not isinstance(iid, str) or kind not in ("comic", "reference")
            or not any(sid in sids for sids in UNLIMITED_IMAGE_CYCLES.values()) or not iid.startswith(sid + "-")):
        return None
    suffix = iid[len(sid) + 1:]
    if kind == "comic" and not re.fullmatch(r"P[0-9]{2,}", suffix):
        return None
    if kind == "reference" and not re.fullmatch(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*", suffix):
        return None
    path = root / UNLIMITED_IMAGE_POLICY
    try:
        stat = path.stat()
    except OSError:
        return None
    return _unlimited_image_policy(path, stat.st_size, stat.st_mtime_ns)


def use_presentation_switch(image, *, root=ROOT, as_of=None):
    if thresholds_are_advisory(image):
        return True
    active = unlimited_image_authorized_at(image, root=root)
    return bool(active and (as_of is None or as_of >= active))


def presentation_shift_valid(shift) -> bool:
    if not isinstance(shift, dict) or shift.get("axis") not in ("camera", "composition", "action_staging"):
        return False
    if not all(text_value(shift.get(k)) for k in ("panel", "before", "after", "expected_read")):
        return False
    def normalize(value):
        return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())
    before, after = (normalize(shift[k]) for k in ("before", "after"))
    return bool(before and after and before != after)


def policy_version_errors(record: dict) -> list[str]:
    if "policy_version" in record and record["policy_version"] != READER_IMPACT_POLICY:
        return ["不支持的审核尺度版本"]
    return []


def reader_impact_errors(record: dict, *, reason_required: bool = False) -> list[str]:
    errors = []
    severity = record.get("severity")
    if not isinstance(severity, str) or severity not in {"blocking", "advisory"}:
        errors.append("阅读影响须明确分级为blocking或advisory")
    impact = record.get("reader_impact")
    if not isinstance(impact, str):
        errors.append("须声明具体reader_impact")
    elif severity == "blocking" or reason_required:
        normalized = "".join(c for c in impact if c.isalnum()).lower()
        if not normalized or normalized in {
                "不符合分镜", "不符合分镜要求", "与分镜不符", "与分镜不一致", "偏离分镜", "分镜不符", "分镜不一致",
                "doesnotmatchstoryboard", "storyboardmismatch"}:
            errors.append("须写明具体读者影响或不阻断理由，不能只写不符合分镜")
    return errors


def reassessment_declaration_errors(record) -> list[str]:
    if not isinstance(record, dict):
        return ["当版重新分级凭据须为对象"]
    errors = reader_impact_errors(record, reason_required=True)
    if record.get("policy_version") != READER_IMPACT_POLICY or record.get("severity") != "advisory":
        errors.append("当版重新分级须声明reader-impact-v1及advisory")
    if any(not isinstance(record.get(k), str) or not record[k].strip() for k in ("verified_version", "evidence")):
        errors.append("当版重新分级须绑定图片版本及实际读图凭据")
    return errors


def revision_failure_valid(page, read):
    if not isinstance(read, dict):
        return False
    opened, reported = review_time(read.get("opened_at")), review_time(read.get("reviewed_at"))
    return bool(read.get("outcome") == "fail" and read.get("opened_image") is True
                and read.get("image_id") == page["image_id"]
                and read.get("version") == page.get("version") and read.get("sha256") == page.get("sha256")
                and all(re.fullmatch("[0-9a-f]{64}", str(read.get(k)))
                        for k in ("story_sha256", "task_spec_sha256"))
                and all(re.fullmatch("[0-9a-f]{40}", str(read.get(k)))
                        for k in ("commit", "evidence_commit", "evidence_blob"))
                and text_value(read.get("reason")) and opened and reported and opened <= reported)


def failed_revision_read(page, revision, cutoff):
    # 新稿核验后，留用、待核或原待改文页实读不符才转入待修，绝不计作批次审核或发布凭据。
    reads = page.get("revision_read_failures", [])
    return isinstance(reads, list) and any(
        revision_failure_valid(page, read) and review_time(read["opened_at"]) > cutoff
        and all(revision.get(k) == read[k] for k in ("commit", "story_sha256", "task_spec_sha256"))
        for read in reads)


def reader_recheck_errors(data):
    if "reader_recheck" not in data:
        return []
    task = data["reader_recheck"]
    if (not isinstance(task, dict) or not repo_path(task.get("evidence"))
            or not review_time(task.get("opened_at")) or not isinstance(task.get("stories"), list)):
        return ["整读复核须登记来源、带时区的发单时间和逐篇清单"]
    stories = {s["story_id"]: s for s in data["stories"]}
    images = {i["image_id"]: i for i in data["images"]}
    seen, errors = set(), []
    for entry in task["stories"]:
        sid = entry.get("story_id") if isinstance(entry, dict) else None
        if not text_value(sid) or sid in seen or sid not in stories:
            errors.append("整读复核故事不存在或重复")
            continue
        seen.add(sid)
        if (not repo_path(entry.get("source_story")) or not isinstance(entry.get("pages"), list)
                or entry.get("text_status") not in ("revision_required", "retained", "revised")):
            errors.append(f"{sid}: 整读复核缺正文、修订状态或逐页处置")
            continue
        page_ids = set()
        for page in entry["pages"]:
            iid = page.get("image_id") if isinstance(page, dict) else None
            if (not text_value(iid) or iid in page_ids or iid not in stories[sid].get("base_image_ids", [])
                    or images.get(iid, {}).get("story_id") != sid):
                errors.append(f"{sid}: 整读复核图位重复或不属于本篇基础页")
                continue
            page_ids.add(iid)
            failures = page.get("revision_read_failures", [])
            if (not isinstance(failures, list) or (failures and page.get("action") not in ("keep", "verify", "text"))
                    or any(not revision_failure_valid(page, row) for row in failures)):
                errors.append(f"{iid}: 新稿复读未过须绑定原页、新稿、实读时间及私档凭据")
            if (page.get("action") not in ("repair", "verify", "keep", "text")
                    or not text_value(page.get("version")) or not isinstance(page.get("sha256"), str)
                    or not re.fullmatch("[0-9a-f]{64}", page["sha256"])
                    or (page["action"] != "keep" and not text_value(page.get("note")))):
                errors.append(f"{iid}: 整读复核须绑定原版、原图身份、处置方式和原因")
    return errors


def check_manifest(data: dict) -> list[str]:
    errors = []
    if data.get("schema_version") != 1:
        errors.append("不支持的清单版本")
    for group, key in (("stories", "story_id"), ("images", "image_id"), ("issues", "issue_id")):
        rows = data.get(group)
        if not isinstance(rows, list):
            errors.append(f"{group}必须为列表")
            continue
        ids = [x.get(key) for x in rows if isinstance(x, dict)]
        if len(ids) != len(rows) or any(not isinstance(x, str) or not x for x in ids) or len(ids) != len(set(ids)):
            errors.append(f"{group}含缺失或重复ID")
    if errors:
        return errors
    if data.get("review_policy", {}).get("execution_mode") == "batch_review_repair":
        workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
        rounds = workflow.get("rounds")
        if (not isinstance(rounds, list) or any(not isinstance(w, dict) for w in rounds)
                or not workflow.get("cycle_id") or workflow["cycle_id"] != data.get("daily_production_policy", {}).get("active_cycle_id")):
            errors.append("活动批缺少对应的整批轮次登记")
    errors.extend(reader_recheck_errors(data))
    stories = {s["story_id"] for s in data["stories"]}
    images = {i["image_id"] for i in data["images"]}
    for image in data["images"]:
        for field in ("dot_reviews", "dot_repairs"):
            if not isinstance(image.get(field, []), list) or any(not isinstance(r, dict) for r in image.get(field, [])):
                errors.append(f'{image["image_id"]}: {field}必须为对象列表')
        for field in ("review_batch", "main_review", "release_decision", "presentation_iteration"):
            if image.get(field) is not None and not isinstance(image[field], dict):
                errors.append(f'{image["image_id"]}: {field}必须为对象')
        if image.get("story_id") and image["story_id"] not in stories:
            errors.append(f'{image["image_id"]}: 故事不存在')
        if image.get("source_base_image_id") and image["source_base_image_id"] not in images:
            errors.append(f'{image["image_id"]}: 4K源图不存在')
    for issue in data["issues"]:
        if any(i not in images for i in issue.get("image_ids", [])):
            errors.append(f'{issue["issue_id"]}: 关联图片不存在')
        issue_errors = policy_version_errors(issue)
        resolutions = issue.get("resolutions", {})
        if not isinstance(resolutions, dict) or any(not isinstance(value, dict) for value in resolutions.values()):
            issue_errors.append("resolutions必须为以image_id为键的对象；候选与方法历史使用resolution_history")
        if issue.get("policy_version") == READER_IMPACT_POLICY:
            issue_errors += reader_impact_errors(issue)
        if "reassessments" in issue:
            reassessments = issue["reassessments"]
            if not isinstance(reassessments, dict):
                issue_errors.append("逐图重新分级凭据须为对象")
            else:
                for iid, reassessment in reassessments.items():
                    if iid not in issue.get("image_ids", []):
                        issue_errors.append(f"{iid}: 重新分级没有关联本问题")
                    issue_errors += reassessment_declaration_errors(reassessment)
        errors += [f'{issue["issue_id"]}: {e}' for e in issue_errors]
    return errors


def identity_errors(image: dict, root: Path) -> list[str]:
    relative = image.get("path")
    identity = image.get("identity") or {}
    if not relative or not image.get("version"):
        return ["缺少当前图片路径或版本"]
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        return ["图片必须位于本工作树，外部在制位置仅用于交接"]
    if not path.is_file():
        return ["当前图片不可读取"]
    stat = path.stat()
    if identity.get("bytes") != stat.st_size or not identity.get("sha256"):
        return ["缺少当前文件身份登记或文件大小已变"]
    # 同机路径、大小和mtime未变时复用登记；跨环境最终提交才重新校验摘要。
    same_local_file = identity.get("host") == socket.gethostname() and identity.get("mtime_ns") == stat.st_mtime_ns
    if not same_local_file and hashlib.sha256(path.read_bytes()).hexdigest() != identity["sha256"]:
        return ["当前文件与已审核版本摘要不一致"]
    if path.suffix.lower() == ".png" and image.get("width") and image.get("height"):
        with path.open("rb") as stream:
            header = stream.read(24)
        if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or struct.unpack(">II", header[16:24]) != (image["width"], image["height"]):
            return ["登记尺寸与PNG实际尺寸不一致"]
    return []


def context_errors(review: dict, *, batch_read: bool = False) -> list[str]:
    errors = []
    modes = {"fresh_subagent", "fresh_session"}
    if batch_read and review.get("batch_round_id"):
        modes.add("existing_session")
    if not isinstance(review.get("context_mode"), str) or review["context_mode"] not in modes:
        errors.append("缺少独立子Agent或新会话的审核上下文")
    if any(not isinstance(review.get(k), str) or not review[k].strip() for k in ("context_id", "context_evidence")):
        errors.append("缺少实际审图上下文ID及来源凭据")
    # 用户允许环境自动附带记忆；如实登记暴露情况，不把有记忆等同于未审核。
    for key in ("history_inherited", "memory_attached", "previous_reviews_visible"):
        if key not in review or (review[key] is not None and type(review[key]) is not bool):
            errors.append(f"{key}须如实记录为true、false或null（未知）")
    if review.get("kb_used") is not False:
        errors.append("审图worker不得主动检索KB或旧审图报告")
    return errors


def critical_review_errors(review: dict) -> list[str]:
    errors = policy_version_errors(review)
    reader_policy = review.get("policy_version") == READER_IMPACT_POLICY
    # 旧轮次由完整审图调用卡和原报告证明范围，不补造字段；新调用卡显式登记。
    if review.get("review_scope", None if reader_policy else "full_image") != "full_image":
        errors.append("局部或单项检查不能算一次完整审核")
    if reader_policy or "checked_categories" in review:
        categories = review.get("checked_categories")
        if (not isinstance(categories, list) or any(not isinstance(x, str) for x in categories)
                or not FOCUSES.issubset(set(categories))):
            errors.append("完整审核须覆盖五类验收项，不能只审核本轮侧重点")
    if (review.get("decision_basis") != "current_image_and_acceptance"
            or review.get("prior_verdict_used_as_evidence") is not False):
        errors.append("必须依据当前画面与验收资料判断，不能沿用前轮通过结论")
    checks = review.get("challenge_checks")
    if reader_policy:
        issues = review.get("issues")
        if not isinstance(issues, list) or any(not isinstance(issue, dict) for issue in issues):
            errors.append("新尺度审核须显式登记issues对象列表，无问题填空列表")
        else:
            for issue in issues:
                errors += reader_impact_errors(issue)
                if review.get("outcome") == "pass" and issue.get("severity") == "blocking":
                    errors.append("本轮issues仍有阻断阅读的问题，不能判为通过")
    if not isinstance(checks, list) or not checks:
        return errors + ["缺少主动质疑及反证检查记录"]
    for check in checks:
        if not isinstance(check, dict) or any(not isinstance(check.get(k), str) or not check[k].strip()
                for k in ("question", "location", "observation")):
            errors.append("反证检查须写明质疑、位置及本轮实际画面依据")
            continue
        if not isinstance(check.get("result"), str) or check["result"] not in {"pass", "fail", "uncertain"}:
            errors.append("反证检查结果须为pass、fail或uncertain")
        if reader_policy:
            errors += reader_impact_errors(check)
        if (review.get("outcome") == "pass" and check.get("result") != "pass"
                and (not reader_policy or check.get("severity") != "advisory")):
            errors.append("本轮仍有失败或疑点，不能判为通过")
    return errors


def review_time(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except ValueError:
        return None


def requests_pixel_reassessment(image: dict) -> bool:
    return ("policy_reassessment" in image
            or "policy_reassessment_source_batch_id" in (image.get("review_batch") or {}))


def pixel_reassessment_errors(image: dict) -> list[str]:
    if not requests_pixel_reassessment(image):
        return []
    reassessment = image.get("policy_reassessment")
    batch = image.get("review_batch") or {}
    if (not isinstance(reassessment, dict) or reassessment.get("policy_version") != READER_IMPACT_POLICY
            or batch.get("policy_version") != READER_IMPACT_POLICY
            or reassessment.get("mode") != "existing_pixels_only"):
        return ["原像素标准重审须显式声明reader-impact-v1及existing_pixels_only"]
    errors = []
    source_id = reassessment.get("source_batch_id")
    history = image.get("review_batch_history") or []
    sources = [b for b in history if isinstance(b, dict) and b.get("batch_id") == source_id] if isinstance(history, list) else []
    if (not isinstance(source_id, str) or not source_id or source_id == batch.get("batch_id")
            or batch.get("policy_reassessment_source_batch_id") != source_id or len(sources) != 1):
        errors.append("原像素重审须绑定不同的新旧批次并保留唯一源批次历史")
    source = sources[0] if len(sources) == 1 else {}
    identity = image.get("version"), (image.get("identity") or {}).get("sha256")
    if (not all(identity) or (reassessment.get("image_version"), reassessment.get("image_sha256")) != identity
            or (source.get("image_version"), source.get("image_sha256")) != identity
            or (batch.get("start_image_version"), batch.get("start_image_sha256")) != identity):
        errors.append("原像素重审不得改变源批次图片、起始版本或当前身份")
    budget = reassessment.get("preserved_budget_id")
    if not budget or budget != batch.get("budget_id") or budget != source.get("budget_id"):
        errors.append("原像素重审必须沿用源批次的稳定模型预算ID")
    used = sum(r.get("action") == "repaired" for r in image.get("dot_repairs", []) if r.get("batch_id") == source_id)
    if type(reassessment.get("repairs_used_before")) is not int or reassessment["repairs_used_before"] != used:
        errors.append("原像素重审须保留源批次实际已用返修次数，不能重置")
    authorized_at = review_time(reassessment.get("authorized_at"))
    evidence = reassessment.get("authorization_evidence")
    if not authorized_at or not isinstance(evidence, str) or not evidence.strip():
        errors.append("原像素重审缺少明确授权时间和依据")
    for review in image.get("dot_reviews", []):
        if review.get("batch_id") != batch.get("batch_id"):
            continue
        if (review.get("image_version"), review.get("image_sha256")) != identity:
            errors.append("原像素重审的所有新审核必须读取同一源像素")
        reviewed_at = review_time(review.get("reviewed_at"))
        if authorized_at and (not reviewed_at or reviewed_at < authorized_at):
            errors.append("原像素重审必须在本次授权后实际重新读图")
    for repair in image.get("dot_repairs", []):
        if repair.get("batch_id") != batch.get("batch_id"):
            continue
        if (repair.get("action") == "repaired"
                or (repair.get("input_version"), repair.get("input_sha256")) != identity
                or (repair.get("output_version"), repair.get("output_sha256")) != identity):
            errors.append("原像素标准重审不得返修或改变版本；真实硬伤须退出只读重审另走合法方案")
    return errors


@lru_cache(maxsize=32)
def _read_presentation_ledger(path, size, mtime_ns):
    return tuple(r for _, r in rows_from(path.read_bytes(), path.name))


def _same_presentation_batches(image, batch):
    if not batch or not text_value(batch.get("batch_id")):
        return {}
    bid = batch["batch_id"]
    pid = batch.get("presentation_id")
    return {**{b["batch_id"]: b for b in image.get("review_batch_history", [])
               if isinstance(b, dict) and pid and b.get("presentation_id") == pid
               and text_value(b.get("batch_id")) and b.get("budget_id") == batch.get("budget_id")},
            bid: batch}


def presentation_failed_outputs(image, *, batch=None, root=ROOT, through_round=None, as_of=None):
    """以真实版本和像素身份计数，不把审核次数、失败调用或输入基图当新出图。"""
    batch = batch if batch is not None else (image.get("review_batch") or {})
    batches = _same_presentation_batches(image, batch)
    source = image.get("native_budget_source")
    if not batches or not repo_path(source):
        return []
    iid = image["image_id"]
    bid = batch["batch_id"]
    budget_id = batch.get("budget_id")
    config_path = (root / source).resolve()
    if not config_path.is_relative_to(root.resolve()):
        return []
    try:
        budget = json.loads(config_path.read_bytes())
        fact = budget["request_fact_source"]
        config = budget["images"][iid]
        if config["budget_id"] != budget_id or not repo_path(fact):
            return []
        legacy = {(r["budget_id"], r["attempt"]) for r in config.get("legacy_request_refs", [])}
        path = (root / fact).resolve()
        if not path.is_relative_to(root.resolve()):
            return []
        st = path.stat()
        ledger = _read_presentation_ledger(path, st.st_size, st.st_mtime_ns)
    except (KeyError, OSError, TypeError, ValueError):
        return []  # 没有证据就不声称达到换画法条件；账本门禁单独检查。
    bounds = [review_time(b.get("opened_at")) for b in batches.values()]
    opened = min((t for t in bounds if t is not None), default=None)
    if not opened:
        return []
    attempts = {}
    for row in ledger:
        ledger_budget = row.get("budget_id")
        attempt = row.get("attempt")
        if type(attempt) is int and attempt > 0 and (ledger_budget == budget_id or (ledger_budget, attempt) in legacy):
            attempts.setdefault((ledger_budget, attempt), []).append(row)
    outputs = []
    for (_, attempt), events in attempts.items():
        starts = [r for r in events if r.get("state") == "started"]
        ends = [r for r in events if r.get("state") in ("completed", "failed")]
        if len(starts) != 1 or len(ends) != 1:
            continue
        start, end = starts[0], ends[0]
        stamp, done = review_time(start.get("started_at")), review_time(end.get("completed_at"))
        identity = end.get("image_version"), end.get("sha256")
        if (start.get("target_id") != iid or end.get("target_id", iid) != iid
                or end.get("state") != "completed" or not all(text_value(x) for x in identity)
                or start.get("image_version") != identity[0] or not end.get("tool_receipt")
                or type(end.get("bytes")) is not int or end["bytes"] < 1
                or not stamp or not done or not opened <= stamp <= done
                or review_time(end.get("started_at")) != stamp
                or (as_of is not None and done > as_of)):
            continue
        declared = start.get("review_batch_id")
        recorded_fix = any(
            r.get("batch_id") in batches and r.get("target") == "image" and r.get("action") == "repaired"
            and r.get("budget_id") == budget_id and r.get("tool_receipt") and review_time(r.get("started_at")) == stamp
            and (r.get("output_version"), r.get("output_sha256")) == identity
            for r in image.get("dot_repairs", []))
        if declared not in batches and not recorded_fix:
            continue
        outputs.append((done, attempt, identity))
    def read_evidence(name):
        path = (root / name).resolve()
        return path.read_bytes() if path.is_relative_to(root.resolve()) else None

    reviews = [*image.get("dot_reviews", [])]
    for fix in image.get("dot_repairs", []):
        if fix.get("batch_id") in batches:
            reviews.extend(candidate_review_records(fix, read_evidence))
    rows = []
    seen_versions, seen_hashes = set(), set()
    for done, attempt, (version, sha) in sorted(outputs):
        if version in seen_versions or sha in seen_hashes:
            continue
        seen_versions.add(version)
        seen_hashes.add(sha)
        valid_reads = []
        for r in reviews:
            n = r.get("round")
            when, open_at = review_time(r.get("reviewed_at")), review_time(r.get("opened_at"))
            if (r.get("batch_id") not in batches or (r.get("image_version"), r.get("image_sha256")) != (version, sha)
                    or not when or not open_at or not done <= open_at <= when
                    or (as_of is not None and when > as_of)
                    or (through_round is not None and r.get("batch_id") == bid
                        and (type(n) is not int or n > through_round))
                    or ((r.get("review_phase") == "immediate" or r.get("release_eligible") is False)
                        and not r.get("repair_candidate_slot"))
                    or r.get("review_scope") != "full_image" or r.get("opened_image") is not True
                    or r.get("reviewer_role") != "independent_reviewer"
                    or not text_value(r.get("context_id")) or not text_value(r.get("evidence"))
                    or not FOCUSES.issubset(r.get("checked_categories") or [])):
                continue
            valid_reads.append((when, r))
        if not valid_reads:
            continue
        valid_reads.sort(key=lambda item: item[0])
        streak = []
        last_failure = None
        for when, r in valid_reads:
            if r.get("outcome") in {"fail", "uncertain"}:
                last_failure = r
                streak = []
            elif r.get("outcome") == "pass":
                streak.append(r)
        if last_failure and not (len(streak) >= MIN_FINAL_PASSES
                and len({r["context_id"] for r in streak[-MIN_FINAL_PASSES:]}) == MIN_FINAL_PASSES
                and len({r["evidence"] for r in streak[-MIN_FINAL_PASSES:]}) == MIN_FINAL_PASSES):
            rows.append({"version": version, "sha256": sha, "attempt": attempt, "read": last_failure})
    return rows


def _repeat_issue_seen(image, family, batch, root, as_of, anchors=()):
    if not text_value(family):
        return False
    batches = _same_presentation_batches(image, batch)
    explicit = {(m.get("review_evidence"), m.get("issue_id")) for m in anchors
                if isinstance(m, dict) and text_value(m.get("review_evidence")) and text_value(m.get("issue_id"))}
    matched = set()
    for r in image.get("dot_reviews", []):
        when, opened = review_time(r.get("reviewed_at")), review_time(r.get("opened_at"))
        if (r.get("batch_id") not in batches or r.get("release_eligible") is False
                or r.get("review_phase") == "immediate" or r.get("outcome") not in ("fail", "uncertain")
                or not when or not opened or not opened <= when <= as_of
                or not text_value(r.get("context_id")) or not text_value(r.get("evidence"))
                or r.get("reviewer_role") != "independent_reviewer" or r.get("opened_image") is not True
                or r.get("review_scope") != "full_image" or not FOCUSES.issubset(r.get("checked_categories") or [])):
            continue
        for issue in r.get("issues", []):
            if not isinstance(issue, dict) or issue.get("severity") != "blocking":
                continue
            tags = {x for k in ("issue_family", "category", "family") if text_value(x := issue.get(k))}
            if text_value(issue.get("prompt_problem_key")):
                tags.add(issue["prompt_problem_key"])
            version, digest = r.get("image_version"), r.get("image_sha256")
            if text_value(version) and text_value(digest) and (family in tags or
                    (not tags and (r["evidence"], issue.get("issue_id")) in explicit)):
                matched.add((r["context_id"], r["evidence"], version, digest))
                break
    # 在同一张图上读两遍仍只是同一版的问题，不是两版反复出现。
    return any(all(x != y for x, y in zip(left, right)) for left in matched for right in matched)


def description_change_valid(image, iteration, root, prior=None):
    """旧次日凭据照旧；同日切换要保留旧画法及实际重写的完整提示词。"""
    when = review_time(iteration.get("iterated_at"))
    if not use_presentation_switch(image, root=root, as_of=when):
        return next_day_description(iteration)
    abandoned = review_time(iteration.get("abandoned_at"))
    if "presentation_shift" not in iteration:
        return bool(when and when < BASE_EXPRESSION_POLICY_EFFECTIVE_AT and next_day_description(iteration))
    evidence = iteration.get("evidence")
    if not abandoned or not when or when < abandoned or not repo_path(evidence):
        return False
    path = (root / evidence).resolve()
    if not path.is_relative_to(root.resolve()):
        return False
    try:
        proof = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    shift = iteration.get("presentation_shift")
    if not (isinstance(proof, dict) and proof.get("image_id") == image["image_id"]
            and all(text_value(iteration.get(k)) and proof.get(k) == iteration[k] for k in
                    ("abandoned_batch_id", "source_revision_before", "source_revision_after"))
            and proof.get("presentation_shift") == shift and presentation_shift_valid(shift)):
        return False
    if prior is None:
        prior = next((b for b in image.get("review_batch_history", []) if b.get("batch_id") == iteration["abandoned_batch_id"]), None)
    if not isinstance(prior, dict) or prior.get("batch_id") != iteration["abandoned_batch_id"]:
        return False
    prompt_path, old_path = proof.get("full_prompt_path"), proof.get("previous_full_prompt_path")
    if not repo_path(prompt_path) or not repo_path(old_path) or prompt_path == old_path:
        return False
    old, new = (root / old_path).resolve(), (root / prompt_path).resolve()
    if not all(p.is_relative_to(root.resolve()) for p in (old, new)):
        return False
    try:
        before, after = old.read_bytes(), new.read_bytes()
        for raw, key in ((before, "previous_full_prompt_sha256"), (after, "full_prompt_sha256")):
            if hashlib.sha256(raw).hexdigest() != proof.get(key):
                return False
        if (before == after or shift["before"] not in before.decode("utf-8")
                or shift["after"] not in after.decode("utf-8") or shift["after"] in before.decode("utf-8")):
            return False
    except (OSError, UnicodeError):
        return False
    reason = proof.get("trigger")
    return (
        reason == "five_failed_outputs"
        and len(presentation_failed_outputs(image, batch=prior, root=root, as_of=abandoned)) >= MAX_REPAIR_ROUND
    ) or (
        reason == "repeated_observed_issue"
        and _repeat_issue_seen(image, proof.get("issue_family"), prior, root, abandoned, proof.get("repeated_issues") or [])
    )


def presentation_iteration_errors(image: dict, *, root=ROOT) -> list[str]:
    if composite.KEY in (image.get("review_batch") or {}):
        return composite.batch_errors(root, image)
    if requests_pixel_reassessment(image):
        return pixel_reassessment_errors(image)
    iteration = image.get("presentation_iteration")
    if iteration is None:
        return []
    may_switch = use_presentation_switch(image, root=root)
    if not isinstance(iteration, dict) or iteration.get("status") != "description_ready":
        return ["当前展示方案已停用，缺少实质换画法的描述与完整提示词"] if may_switch else ["当前展示方案已停用，等待次日迭代描述；不得换批次继续原方案"]
    batch = image.get("review_batch") or {}
    if not description_change_valid(image, iteration, root):
        return ["废弃画法须有同图位实质换画法、完整提示词重写和真实未过回执"] if may_switch else ["废弃方案须到次日实际迭代描述，不能当日换名重跑"]
    iterated_at = review_time(iteration.get("iterated_at"))
    if (not production_actor_allowed(iteration, "iterated_by") or not text_value(iteration.get("evidence"))
            or not iteration.get("source_revision_before") or not iteration.get("source_revision_after")
            or iteration["source_revision_before"] == iteration["source_revision_after"]
            or not iteration.get("abandoned_batch_id")
            or batch.get("batch_id") == iteration["abandoned_batch_id"]
            or batch.get("description_source_revision") != iteration["source_revision_after"]
            or batch.get("description_iteration_evidence") != iteration["evidence"]):
        return ["缺少次日实际描述修订、执行方规则或绑定新方案的凭据，不能只重置批次"]
    for review in image.get("dot_reviews", []):
        if review.get("batch_id") == batch.get("batch_id"):
            reviewed_at = review_time(review.get("reviewed_at"))
            if reviewed_at is None or reviewed_at < iterated_at:
                return ["新方案必须在次日描述实际修订后重新审核，不能拿旧审核或未来修订日期放行"]
    return []


def specific_object_anchor(anchor) -> bool:
    # 书、伞等中文实物名天然只有一字，不能用字符串长度替代同物核证。
    return (isinstance(anchor, str) and bool(anchor.strip())
            and (len(anchor.strip()) >= 2 or anchor.strip() in {"书", "伞", "碗", "筷", "针", "箱", "车"})
            and anchor.strip() not in {"人物", "未央", "画面", "阅读", "问题", "细节", "通过", "全部", "完整", "一致"})


def nonblocking_reassessment_errors(image: dict, review: dict, ordered: list[dict]) -> list[str]:
    """只让有逐项后续实读反证的原像素失败退出返修要求，原失败不计通过。"""
    if (not requests_pixel_reassessment(image) or pixel_reassessment_errors(image)
            or review.get("policy_version") != READER_IMPACT_POLICY
            or review.get("outcome") not in {"fail", "uncertain"}):
        return ["只读新尺度重审之外不能用重新分级代替返修"]
    identity = image.get("version"), (image.get("identity") or {}).get("sha256")
    if (review.get("image_version"), review.get("image_sha256")) != identity:
        return ["失败轮次重新分级必须针对同一当前版本及像素"]
    blocked = [i for i in review.get("issues", []) if i.get("severity") == "blocking"]
    declarations = review.get("blocking_reassessments")
    if (not blocked or not isinstance(declarations, dict)
            or any(not isinstance(i.get("issue_id"), str) or not i["issue_id"]
                   or i["issue_id"] not in review.get("issue_ids", []) for i in blocked)):
        return ["失败轮次须逐项绑定原blocking问题及重新分级凭据"]
    blocked_ids = {i["issue_id"] for i in blocked}
    if set(declarations) != blocked_ids:
        return ["原blocking问题未全部逐项重新分级，或混入未关联问题"]
    checks = review.get("challenge_checks", [])
    blocked_checks = {n for n, check in enumerate(checks)
                      if check.get("severity") == "blocking" and check.get("result") in {"fail", "uncertain"}}
    if not blocked_checks:
        return ["失败轮次缺少对应的原blocking失败检查，不能凭整体通过重新分级"]
    covered = set()
    errors = []
    for issue_id, declaration in declarations.items():
        if not isinstance(declaration, dict):
            errors.append(f"{issue_id}: 重新分级须为对象")
            continue
        errors += [f"{issue_id}: {e}" for e in reassessment_declaration_errors(declaration)]
        if (declaration.get("verified_version"), declaration.get("verified_sha256")) != identity:
            errors.append(f"{issue_id}: 重新分级缺少当前版本及SHA绑定")
        indices = declaration.get("source_check_indices")
        if (not isinstance(indices, list) or any(type(n) is not int or n not in blocked_checks for n in indices)):
            errors.append(f"{issue_id}: 原阻断检查序号无效")
        else:
            covered.update(indices)
        followups = [r for r in ordered if r.get("evidence") == declaration.get("evidence")]
        if len(followups) != 1:
            errors.append(f"{issue_id}: 重新分级未绑定唯一实际后续审核证据")
            continue
        followup = followups[0]
        before, after = review_time(review.get("reviewed_at")), review_time(followup.get("reviewed_at"))
        if (followup.get("batch_id") != review.get("batch_id")
                or followup.get("policy_version") != READER_IMPACT_POLICY
                or (followup.get("image_version"), followup.get("image_sha256")) != identity
                or type(followup.get("round")) is not int or followup["round"] <= review.get("round", 0)
                or before is None or after is None or after <= before
                or followup.get("context_id") == review.get("context_id")
                or followup.get("context_evidence") == review.get("context_evidence")
                or followup.get("outcome") != "pass" or followup.get("opened_image") is not True
                or followup.get("reviewer_role") != "independent_reviewer" or not followup.get("observations")
                or critical_review_errors(followup) or context_errors(followup, batch_read=True)):
            errors.append(f"{issue_id}: 重新分级须依据本批同版独立后续完整通过审核")
        actual_checks = followup.get("challenge_checks", [])
        cited = declaration.get("followup_check_indices")
        if (not isinstance(cited, list) or not cited
                or any(type(n) is not int or n < 0 or n >= len(actual_checks) for n in cited)):
            errors.append(f"{issue_id}: 须引用后续实读中核对同对象的具体检查")
        elif any(actual_checks[n].get("result") != "pass" and actual_checks[n].get("severity") != "advisory"
                 for n in cited):
            errors.append(f"{issue_id}: 引用的后续检查仍有blocking疑点")
        else:
            anchor = declaration.get("object_anchor")
            reason = declaration.get("object_match_reason")
            issue = next(i for i in blocked if i["issue_id"] == issue_id)
            source_text = " ".join(str(issue.get(k, "")) for k in ("location", "observation", "detail", "expected", "reader_impact"))
            check_text = lambda c: " ".join(str(c.get(k, "")) for k in ("question", "location", "observation"))
            if (not specific_object_anchor(anchor)
                    or not isinstance(reason, str) or not reason.strip()
                    or anchor not in source_text or any(anchor not in check_text(actual_checks[n]) for n in cited)
                    or (isinstance(indices, list) and any(type(n) is int and n in blocked_checks
                                                       and anchor not in check_text(checks[n]) for n in indices))):
                errors.append(f"{issue_id}: 须说明并引用原问题与前后实读检查的同一具体对象")
    if covered != blocked_checks:
        errors.append("原轮次仍有未逐项重新分级的blocking失败检查")
    return errors


class WorkOrderReadStage(NamedTuple):
    blocked: bool
    earliest: datetime | None
    fresh_required: bool = False
    superseded_evidence: str | None = None
    batch_id: str | None = None


def work_order_read_stages(order, images):
    """从冻结成员和每页绑定的真实处理回执还原各轮正式复审起点。"""
    stages = {}
    for wave in order.get("rounds", []):
        if not isinstance(wave, dict) or not isinstance(wave.get("members"), dict):
            continue
        boundary = review_time(wave.get("opened_at"))
        blocked = wave.get("blocked") or {}
        members = {i: m for i, m in wave["members"].items() if i in images and isinstance(m, dict)
                   and type(m.get("round")) is int and m.get("batch_id")}
        for iid, member in members.items():
            if member.get("fresh_review_required") is True:
                stages[(wave.get("round_id"), iid, member["round"])] = WorkOrderReadStage(
                    iid in blocked, boundary, True, member.get("supersedes_review_evidence"), member["batch_id"])
        for iid, member in members.items():
            if iid in blocked:
                continue
            page = images[iid]
            fix = next((f for f in page.get("dot_repairs", []) if
                        (f.get("batch_id"), f.get("round")) == (member["batch_id"], member["round"])), {})
            read = next((r for r in page.get("dot_reviews", []) if r.get("batch_id") == member["batch_id"]
                         and r.get("round") == member["round"] and r.get("evidence") == fix.get("review_evidence")), {})
            end = review_time(fix.get("completed_at") if fix.get("action") == "repaired" else read.get("reviewed_at"))
            if not boundary or not end or not read:
                boundary = None
                break
            boundary = max(boundary, end)
        for iid, member in members.items():
            stages[(wave.get("round_id"), iid, member["round"] + 1)] = WorkOrderReadStage(iid in blocked, boundary)
    return stages


def formal_reviews(image, stages, *, frozen_work_order_batch_id=None):
    """正式复审按活动批筛选；回验旧工单轮时使用该轮已冻结的批次。"""
    batch = image.get("review_batch") or {}
    bid = frozen_work_order_batch_id if frozen_work_order_batch_id is not None else batch.get("batch_id")
    if frozen_work_order_batch_id is None and not batch.get("work_order_id"):
        return [r for r in image.get("dot_reviews", []) if r.get("batch_id") == bid]
    superseded = {(n, stage.superseded_evidence) for (_, iid, n), stage in stages.items()
                  if iid == image["image_id"] and stage.batch_id == bid and text_value(stage.superseded_evidence)}
    rows = []
    for read in image.get("dot_reviews", []):
        if read.get("batch_id") != bid or read.get("review_phase") == "immediate":
            continue
        if (read.get("outcome") == "pass" and text_value(read.get("evidence"))
                and (read.get("round"), read["evidence"]) in superseded):
            continue
        stage = stages.get((str(read.get("batch_round_id")), image["image_id"], read["round"])) if type(read.get("round")) is int else None
        if stage and stage.blocked:
            # 如借书卡 P08：原轮阻塞后的即时实读不能占后继轮正式位。
            continue
        if read.get("release_eligible") is False:
            # 旧协议的即时失败已在整批阶段真实读出时，保留该次失败处置。
            opened = review_time(read.get("opened_at"))
            if not (stage and stage.earliest and opened and opened >= stage.earliest
                    and read.get("outcome") in ("fail", "uncertain") and "review_phase" not in read):
                continue
        rows.append(read)
    return rows


def fresh_work_order_read_errors(image, review, stage, root):
    errors = context_errors(review)
    if review.get("review_phase") != "deferred_replacement" or review.get("release_eligible") is False:
        errors.append("重开的工单审核槽须登记新完整正式审核")
    opened = review_time(review.get("opened_at"))
    if not opened or not stage.earliest or opened < stage.earliest:
        errors.append("重开的工单审核槽必须在本轮开启后重新读原图")
    evidence = review.get("evidence")
    try:
        if not text_value(evidence) or Path(evidence).is_absolute():
            raise ValueError
        path = (root / evidence).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError
        receipt = json.loads(path.read_bytes())
        if not isinstance(receipt, dict) or receipt.get("image_id") != image["image_id"] or any(
                k not in receipt or receipt[k] != v for k, v in review.items() if k != "evidence"):
            raise ValueError
    except (OSError, ValueError):
        errors.append("重开的工单审核槽须有仓库内同图位、同轮、同结论的实际独立全图回执")
    if candidate_read_reuse(image, review, root):
        errors.append("重开的工单审核槽不可复用候选即时读图凭据")
    prior = [image.get("main_review"), *(image.get("main_review_history") or []), *image.get("dot_reviews", [])]
    if any(isinstance(old, dict) and old is not review and any(
            review.get(key) and review[key] == old.get(key) for key in ("context_id", "context_evidence", "evidence"))
            for old in prior):
        errors.append("重开的工单审核槽不可复用已有独立复核的上下文或读图凭据")
    return errors


def work_order_read_errors(image, stages, *, root=ROOT):
    batch = image.get("review_batch") or {}
    if not batch.get("work_order_id"):
        return []
    reads = [r for r in image.get("dot_reviews", []) if r.get("batch_id") == batch.get("batch_id")]
    errors = []
    for r in reads:
        if "review_phase" in r and r["review_phase"] not in ("immediate", "batch_rereview", "deferred_replacement"):
            errors.append("工单审核的 review_phase 无效")
        if "review_phase" in r and (type(r.get("round")) is not int or r["round"] < 2
                or not r.get("batch_round_id") or context_errors(r, batch_read=True)):
            errors.append("工单即时审核与正式复审须绑定本轮和真实独立读图上下文")
        if r.get("review_phase") == "batch_rereview" and r.get("release_eligible") is False:
            errors.append("正式复审不能同时标记为不计数的即时回执")
        stage = stages.get((str(r.get("batch_round_id")), image["image_id"], r["round"])) if type(r.get("round")) is int else None
        if "review_phase" in r and (not stage or stage.blocked):
            errors.append("即时或正式复审的轮次不属于已登记的可执行成员")
        if stage and stage.fresh_required:
            errors += fresh_work_order_read_errors(image, r, stage, root)
        elif r.get("review_phase") == "deferred_replacement":
            errors.append("原槽新审核须绑定冻结的重开工单成员")
        if r.get("review_phase") == "immediate" and type(r.get("round")) is int:
            fix = next((f for f in image.get("dot_repairs", []) if f.get("batch_id") == batch.get("batch_id")
                        and f.get("round") == r["round"] - 1 and f.get("action") == "repaired"), {})
            end = review_time(fix.get("completed_at"))
            output = fix.get("output_version"), fix.get("output_sha256")
            if not end or round_read_errors(r, output, end, {r.get("batch_round_id")}, policy_version=batch.get("policy_version")):
                errors.append("即时审核须在本页实际返修完成后独立读取正确输出")
    for key in ("context_id", "context_evidence", "evidence"):
        seen = [r[key] for r in reads if isinstance(r.get(key), str) and r[key]]
        if len(seen) != len(set(seen)):
            errors.append("即时与正式审核之间不能复用上下文、创建凭据或读图证据")
            break
    return errors


def candidate_read_reuse(image, read, root):
    candidate = image.get("work_order_candidate") or {}
    immediate = candidate.get("independent_first_rereview") or {}
    if not immediate.get("path") or (candidate.get("version"), candidate.get("sha256")) != (
            read.get("image_version"), read.get("image_sha256")):
        return False
    path = immediate["path"]
    if read.get("evidence") == path:
        # 旧的非计分回执只能在整批时序成立时作为失败处置，formal_reviews 已经核对。
        return read.get("release_eligible") is not False or read.get("outcome") == "pass"
    if any(r.get("evidence") == path for r in image.get("dot_reviews", [])):
        return False  # 已由同批全部读图回执的独立性检查覆盖。
    try:
        reference = (root / path).resolve()
        if not reference.is_relative_to(root.resolve()):
            return True
        receipt = json.loads(reference.read_bytes())
    except (OSError, ValueError):
        return True
    return any(read.get(k) and read[k] == receipt.get(k) for k in ("reviewer", "context_id", "context_evidence", "evidence"))


def review_errors(image: dict, *, stages=None, root=ROOT) -> list[str]:
    batch = image.get("review_batch") or {}
    batch_id = batch.get("batch_id")
    digest = (image.get("identity") or {}).get("sha256")
    if not (batch_id and batch.get("image_version") == image.get("version")
            and batch.get("image_sha256") == digest
            and batch.get("execution_mode") in ("continuous_review_repair", "batch_review_repair")):
        return ["缺少当前图的连续审修批次；五份未返修的旧图报告不能放行"]
    ordered = formal_reviews(image, stages or {})
    repairs = [r for r in image.get("dot_repairs", []) if r.get("batch_id") == batch_id]
    numbers = [r.get("round") for r in ordered]
    if any(type(n) is not int or n < 1 for n in numbers) or len(set(numbers)) != len(numbers):
        return ["审核轮次缺失或重复"]
    ordered.sort(key=lambda r: r["round"])
    reader_policy = batch.get("policy_version") == READER_IMPACT_POLICY
    errors = policy_version_errors(batch) + presentation_iteration_errors(image, root=root) + work_order_read_errors(
        image, stages or {}, root=root)
    read_slots = {(str(r.get("batch_round_id")), image["image_id"], r["round"]) for r in ordered}
    if any(iid == image["image_id"] and stage.batch_id == batch_id and stage.fresh_required and (rid, iid, n) not in read_slots
           for (rid, iid, n), stage in (stages or {}).items() if not stage.blocked):
        errors.append("重开的工单审核槽尚缺新完整正式实读")
    if batch.get("presentation_status") == "abandoned" and not (
            requests_pixel_reassessment(image) and not pixel_reassessment_errors(image)):
        errors.append("当前展示方案已废弃，坏图不得提交；等待次日描述迭代")
    if [r["round"] for r in ordered] != list(range(1, len(ordered) + 1)):
        errors.append("当前审修批次轮次不连续")
    if not reader_policy and len(ordered) < 5:
        errors.append("当前批次不足五轮审修，改图不重置轮次但不能借旧批次补齐")
    if batch.get("status") != "completed" or not batch.get("completed_at"):
        errors.append("当前审修批次未完成")
    repair_numbers = [r.get("round") for r in repairs]
    if (any(type(n) is not int or n < 1 for n in repair_numbers)
            or len(set(repair_numbers)) != len(repair_numbers)
            or set(repair_numbers) != set(numbers)):
        errors.append("每轮必须对应一份实际修复、无需修复或阻塞记录")
    repair_map = {r["round"]: r for r in repairs if type(r.get("round")) is int}
    version, sha = batch.get("start_image_version"), batch.get("start_image_sha256")
    if not version or not sha:
        errors.append("缺少审修链起始图片版本及身份")
    contexts, creations, reads = [], [], []
    previous_fix_time = None
    final_pass_streak = 0
    for review in ordered:
        n = review["round"]
        errors += [f"第{n}轮: {e}" for e in context_errors(review, batch_read=True) + critical_review_errors(review)]
        if review.get("policy_version") != batch.get("policy_version"):
            errors.append(f"第{n}轮审核尺度与本批次不一致，旧尺度审核不能充当新确认")
        if reader_policy or review.get("context_mode") != "existing_session":
            contexts.append(str(review.get("context_id")))
            creations.append(str(review.get("context_evidence")))
        reads.append(str(review.get("evidence")))
        if not (review.get("reviewer") and review.get("reviewer_role") == "independent_reviewer"
                and review.get("opened_image") is True and review.get("evidence") and review.get("observations")):
            errors.append(f"第{n}轮缺少实际独立审图记录")
        if not isinstance(review.get("outcome"), str) or review["outcome"] not in {"pass", "fail", "uncertain"}:
            errors.append(f"第{n}轮结论无效")
        if (review.get("image_version"), review.get("image_sha256")) != (version, sha):
            errors.append(f"第{n}轮没有审上一轮修复后的图，不能继续审旧版本")
        seen_at = review_time(review.get("reviewed_at"))
        stage = (stages or {}).get((review.get("batch_round_id"), image["image_id"], n))
        if stage and (not stage.earliest or round_read_errors(
                review, (version, sha), stage.earliest, {review["batch_round_id"]}, policy_version=batch.get("policy_version"))):
            errors.append(f"第{n}轮正式复审不符合整批修复后的实读时序、对象或审核要求")
        if seen_at is None or (previous_fix_time is not None and seen_at < previous_fix_time):
            errors.append(f"第{n}轮必须在上一轮修复完成后实际审图")
        repair = repair_map.get(n)
        if repair is None:
            continue
        fixed_at = review_time(repair.get("completed_at"))
        if (fixed_at is None or (seen_at is not None and fixed_at < seen_at)
                or not repair.get("evidence") or repair.get("review_evidence") != review.get("evidence")):
            errors.append(f"第{n}轮缺少绑定本轮审图的真实修复完成凭据")
        if (repair.get("input_version"), repair.get("input_sha256")) != (version, sha):
            errors.append(f"第{n}轮修复输入版本与审图不一致")
        output = repair.get("output_version"), repair.get("output_sha256")
        action = repair.get("action")
        if action == "repaired":
            as_of = review_time(repair.get("started_at")) or fixed_at
            if repair_limit_reached(image, n, root=root, as_of=as_of):
                if use_presentation_switch(image, root=root, as_of=as_of):
                    errors.append(f"第{n}轮同一画法已达到切换条件，须另存全新画法及实质重写完整提示词")
                else:
                    errors.append(f"第{n}轮超出五轮返修上限；只能补确认审核，发现问题须废弃方案等次日迭代")
            if not repair.get("addressed_issue_ids"):
                errors.append(f"第{n}轮返修未关联本轮问题")
            if repair.get("target") == "image":
                if (not all(isinstance(x, str) and x.strip() for x in output)
                        or output[0] == version or output[1] == sha
                        or not all(repair.get(k) for k in ("tool", "tool_receipt", "prompt_path", "budget_id"))
                        or not batch.get("budget_id") or repair.get("budget_id") != batch["budget_id"]):
                    errors.append(f"第{n}轮缺少实际改图、新版身份、提示词或模型调用凭据")
            elif repair.get("target") == "acceptance":
                if (output != (version, sha) or not repair.get("source_revision_before")
                        or not repair.get("source_revision_after")
                        or repair["source_revision_before"] == repair["source_revision_after"]):
                    errors.append(f"第{n}轮资料修正必须有真实前后版本，不能冒充像素返修")
            else:
                errors.append(f"第{n}轮修复目标须为image或acceptance")
        elif action == "no_repair_needed":
            if review.get("outcome") != "pass" or output != (version, sha):
                errors.append(f"第{n}轮有问题或改了图，不能记无需修复")
        else:
            reclassified = (action == "blocked" and "blocking_reassessments" in review
                            and output == (version, sha))
            reassessment_errors = nonblocking_reassessment_errors(image, review, ordered) if reclassified else []
            if not reclassified or reassessment_errors:
                errors.append(f"第{n}轮修复尚未完成，不能跳过修复进入下一轮")
                errors += [f"第{n}轮: {e}" for e in reassessment_errors]
        if (not use_presentation_switch(image, root=root, as_of=seen_at)
                and repair_limit_reached(image, n, root=root, as_of=seen_at) and review.get("outcome") != "pass"
                and not (action == "blocked" and "blocking_reassessments" in review
                         and output == (version, sha) and not nonblocking_reassessment_errors(image, review, ordered))):
            errors.append(f"第{n}次确认审核仍有问题，当前展示方案必须废弃，不能继续追加返修")
        if (review.get("outcome") == "pass" and action == "no_repair_needed"
                and review.get("policy_version") == batch.get("policy_version")
                and (review.get("image_version"), review.get("image_sha256")) == (image.get("version"), digest)):
            final_pass_streak += 1
        else:
            final_pass_streak = 0
        version, sha = output
        previous_fix_time = fixed_at
    if any(len(values) != len(set(values)) for values in (contexts, creations, reads)):
        errors.append("重复使用了声称新建的上下文、创建凭据或图像读取证据")
    if not reader_policy and not FOCUSES.issubset({r.get("focus") for r in ordered if isinstance(r.get("focus"), str)}):
        errors.append("本批次五类审核范围未覆盖")
    if (version, sha) != (image.get("version"), digest):
        errors.append("审修链最终输出不是当前图片")
    if ordered:
        last = ordered[-1]
        last_fix = repair_map.get(last["round"], {})
        if (last.get("outcome") != "pass" or last_fix.get("action") != "no_repair_needed"
                or (last.get("image_version"), last.get("image_sha256")) != (image.get("version"), digest)):
            errors.append("最后修改后的当前图尚未实际复核通过，不能凭第五轮返修后直接提交")
    if final_pass_streak < MIN_FINAL_PASSES:
        errors.append("最后修改后的同一当前版本须连续三次完整审核通过；旧版通过、局部检查和失败轮次不能累计")
    return errors


def main_review_errors(image: dict) -> list[str]:
    # main_review 是历史字段名，执行方由回执中的角色和规则版本决定。
    review = image.get("main_review") or {}
    batch = image.get("review_batch") or {}
    if not (production_actor_allowed(review, "reviewer") and review.get("outcome") == "pass"
            and review.get("opened_image") is True and review.get("evidence")
            and review.get("reviewed_at") and review.get("observations")
            and review.get("image_version") == image.get("version")
            and review.get("image_sha256") == (image.get("identity") or {}).get("sha256")
            and review.get("batch_id") == batch.get("batch_id")):
        return ["缺少合规执行方对当前版本的实际独立复核"]
    errors = context_errors(review) + critical_review_errors(review)
    if review.get("policy_version") != batch.get("policy_version"):
        errors.append("后续复核尺度与本批次不一致")
    reader = review.get("actual_reader")
    if not text_value(reader):
        errors.append("缺少后续复核的实际读图负责人")
    batch_reviews = [r for r in image.get("dot_reviews", []) if r.get("batch_id") == batch.get("batch_id")]
    latest_round = max((r["round"] for r in batch_reviews if type(r.get("round")) is int), default=0)
    if review.get("reviewed_through_round") != latest_round:
        errors.append("后续复核未覆盖当前批次最新轮次")
    if any(review.get("context_id") == r.get("context_id") for r in batch_reviews):
        errors.append("后续复核复用了当前批次的审核上下文")
    if review.get("reviewer") == "dot":
        if (review.get("reviewer_role") != "independent_reviewer" or reader in ("dot", "main")
                or any(reader in (r.get("actual_reader"), r.get("reviewer")) for r in batch_reviews)):
            errors.append("Dot后续复核须由未参与该图本批审修的独立读图者执行")
        if any(review.get(key) == r.get(key) for r in batch_reviews for key in ("context_evidence", "evidence")):
            errors.append("Dot后续复核复用了当前批次的创建或实读凭据")
        opened_at = review_time(review.get("opened_at"))
        reviewed_at = review_time(review.get("reviewed_at"))
        receipt_times = [review_time(r.get("reviewed_at")) for r in batch_reviews]
        receipt_times.extend(review_time(r.get("completed_at")) for r in image.get("dot_repairs", [])
                             if r.get("batch_id") == batch.get("batch_id"))
        if (opened_at is None or reviewed_at is None or opened_at > reviewed_at or not receipt_times
                or any(when is None or when > opened_at for when in receipt_times)):
            errors.append("Dot后续复核须在当前批次审修完成后实际打开图并记录读图时间")
    return errors


def image_record_errors(data: dict, image: dict, *, root=ROOT) -> list[str]:
    batch = image.get("review_batch") or {}
    workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    order = next((o for o in workflow.get("incremental_work_orders", [])
                  if o.get("work_order_id") == batch.get("work_order_id")), {})
    stages = work_order_read_stages(order, {i["image_id"]: i for i in data["images"]}) if order else {}
    errors = review_errors(image, stages=stages, root=root)
    if order and any(candidate_read_reuse(image, r, root) for r in formal_reviews(image, stages)):
        errors.append("正式审核复用了候选即时实读，或其独立性无法核对")
    reader_policy = batch.get("policy_version") == READER_IMPACT_POLICY
    for issue in data.get("issues", []):
        if image["image_id"] not in issue.get("image_ids", []):
            continue
        errors += [f'{issue["issue_id"]}: {e}' for e in policy_version_errors(issue)]
        if issue.get("policy_version") == READER_IMPACT_POLICY:
            errors += [f'{issue["issue_id"]}: {e}' for e in reader_impact_errors(issue)]
        resolved = issue.get("resolutions", {}).get(image["image_id"], {})
        if not (resolved.get("status") == "resolved" and resolved.get("verified_version") == image.get("version")
                and resolved.get("evidence")):
            reassessments = issue.get("reassessments")
            reassessment = reassessments.get(image["image_id"]) if isinstance(reassessments, dict) else None
            if reader_policy and reassessment is not None:
                reassessment_errors = reassessment_declaration_errors(reassessment)
                if isinstance(reassessment, dict):
                    if reassessment.get("verified_version") != image.get("version"):
                        reassessment_errors.append("重新分级不是当前版本")
                    reads = formal_reviews(image, stages)
                    if not main_review_errors(image):
                        reads = reads + [image["main_review"]]
                    if not any(r.get("batch_id") == batch.get("batch_id")
                            and r.get("policy_version") == READER_IMPACT_POLICY and r.get("opened_image") is True
                            and r.get("image_version") == image.get("version")
                            and r.get("image_sha256") == (image.get("identity") or {}).get("sha256")
                            and r.get("evidence") == reassessment.get("evidence")
                            and not critical_review_errors(r) and not context_errors(r, batch_read=True) for r in reads):
                        reassessment_errors.append("重新分级未绑定当前批次的当版实际读图凭据")
                if not reassessment_errors:
                    continue
                errors += [f'{issue["issue_id"]}: {e}' for e in reassessment_errors]
            errors.append(f'{issue["issue_id"]}: 问题或疑点尚未在当前版本验证解决')
    batch_id = (image.get("review_batch") or {}).get("batch_id")
    issues = {i["issue_id"] for i in data.get("issues", [])}
    for review in formal_reviews(image, stages):
        if review.get("batch_id") == batch_id and review.get("outcome") != "pass":
            linked = review.get("issue_ids", [])
            if not linked or any(i not in issues for i in linked):
                errors.append("未通过的轮次缺少可追溯的问题条目")
    return errors


def image_gate(data: dict, image: dict, root: Path, *, require_main: bool = False) -> list[str]:
    errors = identity_errors(image, root) + image_record_errors(data, image, root=root)
    if require_main:
        errors += main_review_errors(image)
    return errors


def round_read_errors(review, member, earliest, allowed_round_ids, *, policy_version=None):
    if not review:
        return ["缺少本图本轮完整审图回执"]
    errors = context_errors(review, batch_read=True) + critical_review_errors(review)
    if review.get("policy_version") != policy_version:
        errors.append("读图审核尺度与当前批次不一致")
    if ((review.get("image_version"), review.get("image_sha256")) != member
            or review.get("opened_image") is not True or not isinstance(review.get("evidence"), str) or not review["evidence"]
            or not review.get("observations") or not review.get("reviewer")
            or review.get("reviewer_role") != "independent_reviewer"
            or review.get("review_scope") != "full_image"
            or not isinstance(review.get("checked_categories"), list)
            or not FOCUSES.issubset(str(c) for c in review["checked_categories"])
            or review.get("outcome") not in ("pass", "fail", "uncertain")):
        errors.append("读图对象、五类全图观察或实际读图证据不齐")
    end = review_time(review.get("reviewed_at"))
    start = review_time(review.get("opened_at"))
    if not end or (earliest and (not start or start < earliest)) or (start and end < start):
        errors.append("实际读图时间没有落在本批允许的阶段")
    if allowed_round_ids and review.get("batch_round_id") not in allowed_round_ids:
        errors.append("读图回执未绑定当前整批轮次")
    return errors


def published_versions(images, root):
    """用已提交清单与同一 Git 树确认哪些字节和审修批次真正入库。"""
    def repository_path(value):
        if not value:
            return None
        try:
            return (root / value).resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, TypeError):
            # 外部在制候选尚未入库，不能当成 Git pathspec，也不能算已发表。
            return None

    paths = {path for image in images.values() if (path := repository_path(image.get("path")))}
    if not paths:
        return set(), set()
    head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, text=True)
    if head.returncode:
        return set(), set()
    commit = head.stdout.strip()
    try:
        published = json.loads(storage.read_git(root, commit))
    except (OSError, ValueError, subprocess.CalledProcessError):
        return set(), set()
    tracked = subprocess.check_output(["git", "ls-tree", "-rz", "--name-only", commit, "--", *sorted(paths)], cwd=root)
    files = {p.decode() for p in tracked.split(b"\0") if p}
    pixels, batches = set(), set()
    for old in published.get("images", []):
        iid = old["image_id"]
        current = images.get(iid)
        if (not current or repository_path(old.get("path")) not in files
                or repository_path(old.get("path")) != repository_path(current.get("path"))
                or old.get("version") != current.get("version") or not (old.get("identity") or {}).get("sha256")
                or old["identity"]["sha256"] != (current.get("identity") or {}).get("sha256")):
            continue
        pixels.add(iid)
        old_batch = old.get("review_batch") or {}
        if (old_batch.get("status") == "completed" and old_batch.get("batch_id")
                and old_batch.get("batch_id") == (current.get("review_batch") or {}).get("batch_id")):
            batches.add(iid)
    return pixels, batches


def private_reference_batch(data, root, cycle):
    """独立工单内用的首稿参考。只读已提交的整批文字凭据，发图前另验每张私有原件。"""
    if not isinstance(cycle, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", cycle):
        return {}
    source = f"OC_Twilight_Observer/04_制作/日志/{cycle}_私档参考.json"
    if not (root / source).is_file():
        return {}
    workflow = data["schedule"]["dot"]["batch_workflow"]
    order = next((o for o in workflow.get("incremental_work_orders", [])
                  if o.get("work_order_id") == cycle and o.get("cycle_id") == cycle
                  and o.get("independent_initial") is True), None)
    if not order:
        return {}
    images = {i["image_id"]: i for i in data["images"] if i["image_id"] in order["image_ids"]
              and i["kind"] == "reference"}
    stories = {s["story_id"]: s for s in data["stories"] if s.get("cycle_id") == cycle}
    # 已进通常的审修流程就沿用该流程，不能用私档覆盖返修、问题或版本。
    if any(i.get(k) for i in images.values() for k in
           ("review_batch", "dot_reviews", "dot_repairs", "version", "identity", "path", "latest_candidate_handoff")):
        return {}

    def require(ok, message):
        if not ok:
            raise ValueError(f"私档参考 {cycle}：{message}")

    @lru_cache(maxsize=None)
    def committed(name):
        require(repo_path(name) and (root / name).resolve().is_relative_to(root.resolve()), "凭据路径无效")
        raw = (root / name).read_bytes()
        sources[name] = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        return raw

    @lru_cache(maxsize=None)
    def facts(name):
        return [event for _, event in rows_from(committed(name), name)]

    sources, output, read_windows = {}, {}, []
    record = json.loads(committed(source))
    rows = record["images"]
    require(record["cycle_id"] == cycle and images and len(rows) == len(images)
            and {r["image_id"] for r in rows} == images.keys(), "必须一次登记本工单的全部参考图")
    last_output = None
    for row in rows:
        iid, version = row["image_id"], row["version"]
        item = images[iid]
        story = stories[item["story_id"]]
        require(iid in story["reference_image_ids"] and re.fullmatch(r"[A-Za-z0-9_-]+", iid)
                and re.fullmatch(r"v[0-9]+", version), f"{iid} 参考身份无效")
        ledger = facts(story["native_request_fact_source"])
        events = [x for x in ledger if iid in (x.get("target_id"), x.get("budget_id"))]
        require([r.get("state") for r in events] == ["started", "completed"], f"{iid} 仅接受单版未修改的首稿")
        start, end = events
        identity = row["identity"]
        name = f"{iid}_{version}.png"
        binding = (iid, iid, version, "reference", "OpenAI built-in imagegen", 1, start["started_at"])
        require(all(tuple(r[k] for k in ("budget_id", "target_id", "image_version", "prompt_use", "tool",
                                          "attempt", "started_at")) == binding for r in events)
                and end["output_git_present"] is False and end["output_path_or_error"] == name
                and [row["width"], row["height"]] == end["dimensions"]
                and all(identity[k] == end[k] for k in ("bytes", "sha256", "git_blob"))
                and re.fullmatch("[0-9a-f]{64}", identity["sha256"]) and re.fullmatch("[0-9a-f]{40}", identity["git_blob"])
                and row["tool_receipt"] == end["tool_receipt"]
                and json.loads(committed(end["tool_receipt"]))["true_call_result"] == end,
                f"{iid} 私档、回执与真实调用不一致")
        began, finished = review_time(start["started_at"]), review_time(end["completed_at"])
        require(began and finished and began <= finished, f"{iid} 原件生成时间无效")
        last_output = max(last_output, finished) if last_output else finished
        batch, reads, fixes = row["review_batch"], row["dot_reviews"], row["dot_repairs"]
        require(batch.get("policy_version") == READER_IMPACT_POLICY and batch.get("budget_id") == iid
                and batch.get("start_image_version") == version and batch.get("start_image_sha256") == identity["sha256"]
                and not batch.get("work_order_id") and len(reads) == len(fixes) == MIN_FINAL_PASSES
                and all(f.get("action") == "no_repair_needed" for f in fixes), f"{iid} 缺少同版独立确认")
        checked = dict(item, path=".cache/dot-private/" + name, version=version, identity=identity,
                       width=row["width"], height=row["height"], review_batch=batch, dot_reviews=reads, dot_repairs=fixes)
        errors = image_record_errors(data, checked, root=root)
        require(not errors, f"{iid} " + "；".join(errors[:3]))
        reports, times = set(), []
        by_round = {fix["round"]: review_time(fix["completed_at"]) for fix in fixes}
        for read in sorted(reads, key=lambda r: r["round"]):
            digest = read["source_report_sha256"]
            opened, closed = review_time(read["opened_at"]), review_time(read["reviewed_at"])
            require(read.get("image_id", iid) == iid and read["context_mode"] in ("fresh_subagent", "fresh_session")
                    and read.get("history_inherited") is False and type(read["full_image_open_count"]) is int
                    and read["full_image_open_count"] == 1
                    and re.fullmatch("[0-9a-f]{64}", digest) and digest not in reports
                    and opened and closed and opened <= closed
                    and (not times or by_round[read["round"] - 1] <= opened),
                    f"{iid} 审读证据重复、不完整或时序有误")
            reports.add(digest)
            times.append((opened, closed))
        require(review_time(batch["completed_at"]) and review_time(batch["completed_at"]) >= by_round[MIN_FINAL_PASSES],
                f"{iid} 批次完成早于最终处置")
        read_windows.append(times)
        output[iid] = checked
    require(min(t[0][0] for t in read_windows) >= last_output
            and min(t[1][0] for t in read_windows) >= max(t[0][1] for t in read_windows),
            "首审须等全部原图完成，整批首审后再确认")
    tree = subprocess.check_output(["git", "ls-tree", "-rz", "HEAD", "--", *sources], cwd=root,
                                   stderr=subprocess.PIPE)
    tracked = {}
    for entry in tree.split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            if meta.startswith(b"100644 blob "):
                tracked[path.decode()] = meta.split()[-1].decode()
    require(tracked == sources, "登记文件、终态和账本须来自当前生产提交")
    return output


def batch_scope(data, workflow, images, published):
    active = data.get("daily_production_policy", {}).get("active_cycle_id")
    planned = set(workflow.get("planned_image_ids", []))
    if not active or workflow.get("cycle_id") != active or not planned:
        return ["缺少活动批次或整批计划"], set(), set()
    # 页表和整批计划交叉核对，防止用只含一张图的新计划规避其余九篇。
    stories = [s for s in data["stories"] if s.get("cycle_id") == active]
    active_stories = {s["story_id"] for s in stories}
    registered = {i for s in stories for k in ("base_image_ids", "final_4k_image_ids") for i in s.get(k, [])}
    registered.update(i for i, row in images.items() if row.get("story_id") in active_stories)
    errors = [f"{i}: 活动批图位未进入整批计划" for i in sorted(registered - planned)]
    count = data.get("daily_production_policy", {}).get("story_count")
    if count and len(stories) != count:
        errors.append("活动批故事数量与开批清单不符")
    reused = {r["image_id"] for r in workflow.get("reused_references", [])
              if r.get("image_id") and r.get("source_image_id") in images and r.get("source_sha256") and r.get("source_version")}
    generated = set(workflow.get("initial_generated_image_ids", []))
    waiting = {r.get("image_id") for r in workflow.get("blocked_images", [])
               if r.get("reason") and (r.get("dependency") or (r.get("evidence") and r.get("resume_when")))}
    errors += [f"{i}: 初稿缺失，须先生成或登记真实依赖和恢复条件" for i in sorted(planned - generated - reused - waiting)]
    due = set()
    for i in (planned & generated) - reused:
        image = images.get(i)
        if not image:
            errors.append(f"{i}: 初稿没有逐图登记")
            continue
        state, batch = image.get("state", ""), image.get("review_batch") or {}
        errors += [f"{i}: {e}" for e in policy_version_errors(batch) + pixel_reassessment_errors(image)]
        if not image.get("version") or not (image.get("identity") or {}).get("sha256"):
            errors.append(f"{i}: 初稿没有可追溯的版本或文件身份")
        if (batch.get("presentation_status") == "abandoned"
                and (image.get("presentation_iteration") or {}).get("status") == "pending"
                and not (requests_pixel_reassessment(image) and not pixel_reassessment_errors(image))):
            continue
        if (i in published and batch.get("status") == "completed"
                and (state.startswith(("main_review_passed", "dot_review_passed"))
                     or state == "reader_impact_approved_committed")):
            continue
        due.add(i)
    return errors, planned, due


def proposed_member(image, previous_members, first_wave, stages=None):
    batch = image.get("review_batch") or {}
    bid = batch.get("batch_id")
    if not bid or (image.get("state") == "main_review_rework_pending_dot" and batch.get("status") == "completed"):
        return None
    reviews = {r["round"]: r for r in formal_reviews(image, stages or {}) if type(r.get("round")) is int}
    repairs = {r.get("round"): r for r in image.get("dot_repairs", []) if r.get("batch_id") == bid}
    last = max(reviews, default=0)
    previous = previous_members.get(image["image_id"], {})
    if previous.get("batch_id") == bid and type(previous.get("round")) is int:
        number = previous["round"] + 1
    else:
        number = last if last and last not in repairs else last + 1
    previous_fix = repairs.get(number - 1, {})
    version = previous_fix.get("output_version") or batch.get("image_version") or image.get("version")
    digest = previous_fix.get("output_sha256") or batch.get("image_sha256") or (image.get("identity") or {}).get("sha256")
    member = {"batch_id": bid, "round": number, "image_version": version, "image_sha256": digest}
    if first_wave and number in reviews and number not in repairs:
        member["carry_review_evidence"] = reviews[number].get("evidence")
    return member


def recovery_source(workflow, previous, wave, root, *, history=None):
    """核实未完旧轮的冻结快照；后继轮继续使用常规审核与提交门禁。"""
    recovery = wave.get("recovery")
    if (not isinstance(recovery, dict) or not previous or previous.get("closed_at")
            or not isinstance(previous.get("members"), dict)):
        return {}, ["续接必须绑定尚未收尾的上一整轮"]
    revision = recovery.get("source_revision")
    evidence = recovery.get("evidence")
    if (not isinstance(revision, str) or len(revision) not in (40, 64)
            or any(c not in "0123456789abcdef" for c in revision)
            or recovery.get("source_round_id") != previous.get("round_id")
            or not isinstance(evidence, str) or not evidence):
        return {}, ["整轮续接缺少旧轮轮次、提交号或处置清单"]
    if history is not None:
        try:
            history.anchor(root, "HEAD")
            frozen_raw = historical_manifest(root, revision, history)
        except (OSError, ValueError) as exc:
            return {}, [f"整轮续接旧轮证据未核验：{exc}"]
    else:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", revision, "HEAD"], cwd=root, capture_output=True,
        )
        if ancestor.returncode:
            return {}, ["整轮续接所指的旧轮清单必须来自本分支已提交的历史"]
        try:
            frozen_raw = storage.read_git(root, revision)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            return {}, [f"整轮续接旧轮证据未核验：{exc}"]
    evidence_path = Path(evidence)
    if evidence_path.is_absolute() or ".." in evidence_path.parts:
        return {}, ["整轮续接处置清单须在仓库内"]
    try:
        old = json.loads(frozen_raw)
        audit_path = root / evidence_path
        if history is not None and not audit_path.resolve(strict=True).is_relative_to(Path(root).resolve()):
            return {}, ["整轮续接的当前处置清单路径不在授权快照内"]
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, ["整轮续接缺少可读的旧轮快照或处置清单"]
    old_workflow = old.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    old_rounds = old_workflow.get("rounds") or []
    opened, previous_opened = review_time(wave.get("opened_at")), review_time(previous.get("opened_at"))
    if (not opened or not previous_opened or previous_opened >= opened
            or not isinstance(audit, dict) or old_workflow.get("cycle_id") != workflow.get("cycle_id") or not old_rounds
            or old_rounds[-1] != previous or audit.get("source_revision") != revision
            or audit.get("source_round_id") != previous["round_id"]
            or audit.get("continuation_round_id") != wave.get("round_id")
            or not isinstance(audit.get("frozen_input_ids"), list)
            or set(audit["frozen_input_ids"]) != set(previous["members"])):
        return {}, ["整轮续接必须保留旧轮冻结范围并绑定后继轮"]
    return {image["image_id"]: image for image in old["images"]}, []


def recovered_historical_repairs(data, root, *, history=None):
    """保留旧整轮的实际返修证据，已替换的展示方案不再进入后继轮。"""
    workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    rounds = workflow.get("rounds") or []
    images = {image["image_id"]: image for image in data["images"]}
    historical = {}
    for old, successor in zip(rounds, rounds[1:]):
        if not isinstance(old, dict) or not isinstance(successor, dict) or "recovery" not in successor:
            continue
        frozen, errors = recovery_source(workflow, old, successor, root, history=history)
        if errors:
            if history is not None:
                raise ValueError("整轮旧返修的历史证据无法核验：" + "；".join(errors))
            continue
        for iid, member in old["members"].items():
            image = images.get(iid, {})
            old_batch = member.get("batch_id")
            if ((image.get("review_batch") or {}).get("batch_id") in (None, old_batch)
                    or not any(b.get("batch_id") == old_batch for b in image.get("review_batch_history", []))):
                continue
            identity = member.get("image_version"), member.get("image_sha256")
            matches = [f for f in frozen.get(iid, {}).get("dot_repairs", [])
                       if f.get("batch_id") == old_batch and f.get("batch_round_id") == old["round_id"]
                       and f.get("round") == member.get("round")
                       and (f.get("input_version"), f.get("input_sha256")) == identity
                       and f.get("action") == "repaired" and f.get("target") == "image"]
            if len(matches) == 1 and matches[0].get("started_at"):
                historical[(iid, matches[0]["started_at"])] = matches[0]
    return historical


def work_order_presentation_transition(image, prior, following, root, opened_at=None):
    """只识别有真实凭据的后继方案，不继承审核积分。"""
    if following and composite.KEY in following:
        return composite.valid_transition(root, image, prior, following, opened_at)
    if (not prior or not following or prior.get("batch_id") == following.get("batch_id")
            or prior.get("status") != "abandoned" or prior.get("presentation_status") != "abandoned"
            or not prior.get("abandoned_at") or not prior.get("description_source_revision")
            or not following.get("description_source_revision") or not following.get("description_iteration_evidence")
            or any(not prior.get(k) or prior[k] != following.get(k) for k in ("image_id", "budget_id", "work_order_id"))
            or prior.get("presentation_id") == following.get("presentation_id")
            or following.get("prior_actual_generation_rounds_in_same_presentation") != 0
            or following.get("maximum_total_actual_generation_rounds") != MAX_REPAIR_ROUND):
        return False
    repairs = [r for r in image.get("dot_repairs", []) if r.get("batch_id") == prior["batch_id"]
               and r.get("action") == "repaired" and r.get("target") == "image" and type(r.get("round")) is int]
    latest = max(repairs, key=lambda r: r["round"], default=None)
    start = ((latest.get("output_version"), latest.get("output_sha256")) if latest else
             (prior.get("start_image_version"), prior.get("start_image_sha256")))
    if not all(start) or start != (following.get("start_image_version"), following.get("start_image_sha256")):
        return False
    rows = [image.get("presentation_iteration") or {}, *image.get("presentation_iteration_history", [])]
    transition = [i for i in rows if isinstance(i, dict) and i.get("status") == "description_ready"
                  and i.get("abandoned_batch_id") == prior.get("batch_id")
                  and i.get("abandoned_at") == prior.get("abandoned_at")
                  and i.get("source_revision_before") == prior.get("description_source_revision")
                  and i.get("source_revision_after") == following.get("description_source_revision")
                  and i.get("source_revision_before") != i.get("source_revision_after")
                  and i.get("evidence") == following.get("description_iteration_evidence")
                  and production_actor_allowed(i, "iterated_by") and description_change_valid(image, i, root, prior)]
    if len(transition) != 1:
        return False
    iteration = transition[0]
    evidence = Path(iteration["evidence"])
    when = review_time(iteration.get("iterated_at"))
    batch_opened = review_time(following.get("opened_at"))
    return bool(not evidence.is_absolute() and ".." not in evidence.parts
                and (root / evidence).resolve().is_relative_to(root.resolve()) and (root / evidence).is_file()
                and when and batch_opened and when <= batch_opened
                and (opened_at is None or batch_opened <= opened_at))


def deferred_work_order_member(image, wave, root, *, opened_at=None):
    """Return the frozen input of an explicitly deferred round with no existing disposition."""
    iid = image["image_id"]
    member = wave.get("members", {}).get(iid)
    block = wave.get("blocked", {}).get(iid)
    closed = review_time(wave.get("closed_at"))
    if (not member or not isinstance(block, dict) or not closed
            or (opened_at is not None and opened_at < closed)
            or not all(text_value(block.get(k)) for k in ("reason", "evidence", "resume_when"))):
        return None
    blocked_at = review_time(block.get("blocked_at"))
    filename, marker, anchor = block["evidence"].partition("#")
    evidence = Path(filename)
    if (not blocked_at or blocked_at > closed or evidence.is_absolute() or ".." in evidence.parts
            or not (root / evidence).resolve().is_relative_to(root.resolve()) or not (root / evidence).is_file()):
        return None
    if marker:
        # 同批多页可共用一份阻塞回执。旧稿用 #/<图位> 指向 blocked 下的同名条目。
        if anchor not in (f"/{iid}", f"/blocked/{iid}") or evidence.suffix != ".json":
            return None
        try:
            report = json.loads((root / evidence).read_bytes())
        except (ValueError, OSError):
            return None
        if (not isinstance(report, dict) or report.get("round_id") != wave.get("round_id")
                or not isinstance(report.get("blocked"), dict) or report["blocked"].get(iid) != block):
            return None
    for fix in image.get("dot_repairs", []):
        if (fix.get("batch_id"), fix.get("round")) == (member.get("batch_id"), member.get("round")):
            completed = review_time(fix.get("completed_at"))
            if opened_at is None or not completed or completed <= opened_at:
                return None
    return member


def frozen_work_order_input(member):
    return {key: value for key, value in member.items()
            if key not in ("fresh_review_required", "supersedes_review_evidence")}


def resumes_deferred_member(member, image, wave, root, opened_at):
    deferred = deferred_work_order_member(image, wave, root, opened_at=opened_at)
    return bool(deferred and frozen_work_order_input(member) == frozen_work_order_input(deferred))


def valid_work_order_reopening(image, member, wave, previous_wave, stages):
    # A previously settled disposition is never replaced. A pending pass can be superseded by a new read.
    if member.get("fresh_review_required") is not True or image["image_id"] in wave.get("blocked", {}):
        return False
    n, bid = member.get("round"), member.get("batch_id")
    identity = member.get("image_version"), member.get("image_sha256")
    if type(n) is not int or not bid or not all(identity):
        return False
    current = [r for r in formal_reviews(image, stages, frozen_work_order_batch_id=bid) if r.get("round") == n
               and r.get("batch_round_id") != wave["round_id"]
               and (read_at := review_time(r.get("reviewed_at"))) is not None
               and read_at <= review_time(previous_wave["closed_at"])]
    if not current:
        return "supersedes_review_evidence" not in member
    if len(current) != 1 or current[0].get("outcome") != "pass":
        return False
    original = current[0]
    stage = stages.get((str(original.get("batch_round_id")), image["image_id"], n))
    return bool(text_value(member.get("supersedes_review_evidence"))
                and member["supersedes_review_evidence"] == original.get("evidence")
                and stage and not stage.blocked and stage.earliest
                and not round_read_errors(original, identity, stage.earliest, {original["batch_round_id"]},
                                          policy_version=READER_IMPACT_POLICY))


def latest_work_order_wave(waves, iid):
    return next((wave for wave in reversed(waves) if iid in wave.get("members", {})), {})


def work_order_candidate_identity(image):
    candidate = image.get("work_order_candidate")
    if candidate:
        return candidate.get("version"), candidate.get("sha256")
    return image.get("version"), (image.get("identity") or {}).get("sha256")


def pending_base_publications(order, images):
    """按工单从各页已完成的处置取原轮。审核通过但未入 Git 的旧页也须接回。"""
    sources = {}
    for iid in sorted(order["image_ids"]):
        image = images[iid]
        batch = image.get("review_batch") or {}
        if (image.get("kind") != "comic" or image.get("release_eligible") is not False
                or batch.get("status") != "completed" or batch.get("work_order_id") != order["work_order_id"]):
            continue
        private = (image.get("path") or "").startswith(".cache/dot-private/")
        if not private and image.get("state") != "dot_review_passed_working_candidate":
            continue
        fixes = [r for r in image.get("dot_repairs", []) if r.get("batch_id") == batch["batch_id"]]
        last = max(fixes, key=lambda r: r["round"], default={})
        sources[iid] = last.get("batch_round_id")
    return sources


def formal_base_path(image):
    return (Path(image["layout_source"]).parent / "AI同意" /
            f"P{image['page']:02}_{image['version']}_阅读审核.png").as_posix()


def sealed_confirmation_disposition(root, revision, order_id, source, member, last, original, opened):
    """本轮最后的正式复审比入轮读次多一票。只认已入生产树的同版零调用处置。"""
    iid = original["image_id"]
    rid, number = source["round_id"], last["round"]
    fixes = [f for f in original.get("dot_repairs", []) if f.get("batch_id") == member["batch_id"]
             and f.get("round") == number]
    if len(fixes) != 1:
        return False
    fix = fixes[0]
    path, _, pointer = (fix.get("evidence") or "").partition("#")
    identity = original["version"], original["identity"]["sha256"]
    times = [review_time(t) for t in (source["opened_at"], last.get("reviewed_at"), source["closed_at"],
                                      fix.get("completed_at"), original["review_batch"].get("completed_at"))]
    if (not all(times) or not times[0] <= times[1] <= times[2] <= times[3] <= times[4] <= opened
            or last.get("batch_round_id") != rid or last.get("review_phase") != "batch_rereview"
            or (last.get("image_version"), last.get("image_sha256")) != identity
            or fix.get("batch_round_id") != rid or fix.get("image_id") != iid or fix.get("model_call_count") != 0
            or any((fix.get(side + "_version"), fix.get(side + "_sha256")) != identity for side in ("input", "output"))
            or pointer != f"/rows/{iid}" or not path.startswith("OC_Twilight_Observer/04_制作/日志/")
            or not path.endswith(".json") or ".." in path.split("/")):
        return False
    try:
        record = json.loads(subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=root, stderr=subprocess.PIPE))
    except (ValueError, OSError, subprocess.CalledProcessError):
        return False
    return (isinstance(record, dict) and record.get("work_order_id") == order_id
            and isinstance(record.get("rows"), dict) and record["rows"].get(iid) == fix
            and fix.get("action") == "no_repair_needed" and fix.get("review_evidence") == last.get("evidence"))


def sealed_page_pass(root, revision, order, source, original, stages, opened, live):
    iid, batch = original["image_id"], original["review_batch"]
    member = source["members"][iid]
    source_id, closed = source["round_id"], review_time(source["closed_at"])
    rounds = formal_reviews(original, stages)
    last = max(rounds, key=lambda r: r["round"], default={})
    fixes = [f for f in original.get("dot_repairs", []) if f.get("batch_id") == batch.get("batch_id")
             and f.get("round") == member.get("round")]
    disposition = fixes[0] if len(fixes) == 1 else {}
    end = review_time(disposition.get("completed_at"))
    recorded = (last.get("round") == member.get("round") and disposition.get("action") == "no_repair_needed"
                and end and end <= closed and disposition.get("batch_round_id") == source_id
                and disposition.get("review_evidence") == last.get("evidence"))
    if live and last.get("round") == member["round"] + 1:
        recorded = sealed_confirmation_disposition(root, revision, order["work_order_id"], source,
                                                    member, last, original, opened)
    return last.get("outcome") == "pass" and recorded


def qualification_sources(base, order, images):
    """只识别已提交补发轮之后的私档资格变更。实际发布仍匹配完整的补发基线。"""
    previous = base["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"]
    if order not in previous:
        return {}
    old = {i["image_id"]: i for i in base["images"]}
    pending = pending_base_publications(order, images)
    changed = {iid for iid in order["image_ids"] if images[iid] != old.get(iid)}
    if not changed or not changed <= pending.keys():
        return {}
    for iid in changed:
        image, prior = images[iid], old.get(iid, {})
        batch = prior.get("review_batch") or {}
        candidate = prior.get("work_order_candidate") or {}
        if (batch.get("status") != "in_progress" or batch.get("batch_id") != image["review_batch"].get("batch_id")
                or image.get("path") != f".cache/dot-private/{iid}_{image.get('version')}.png"
                or image.get("state") != "dot_review_passed_working_candidate"
                or image.get("version") != candidate.get("version")
                or any((image.get("identity") or {}).get(k) != candidate.get(k) or not candidate.get(k)
                       for k in ("sha256", "git_blob", "bytes"))
                or any(image.get(k) != prior.get(k) for k in ("dot_reviews", "dot_repairs", "work_order_candidate"))):
            return {}
    return {iid: pending[iid] for iid in sorted(changed)}


def deferred_publication_gate(data, order, wave, images, root, *, history=None):
    """Release unchanged candidates using the completed dispositions of their original rounds."""
    publication = wave["deferred_publication"]
    revision, sources = publication["source_revision"], publication["sources"]
    live = publication.get("source_kind") == "production_base"
    if live:
        # 新事务的基线是当前生产树本身。隔离 intake 仅多出请求及补丁，不映射为迁移前历史。
        try:
            if history is not None:
                history.anchor(root, "HEAD")
            subprocess.run(["git", "merge-base", "--is-ancestor", revision, "HEAD"], cwd=root,
                           capture_output=True, check=True)
            current = json.loads(storage.read_git(root, "HEAD"))
            old = json.loads(storage.read_git(root, revision))
            if current != old and current != data:
                return ["发布基线与实际生产清单不同"]
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            return [f"无法核实正式图的生产基线：{exc}"]
    elif history is not None:
        try:
            history.anchor(root, "HEAD")
            old = json.loads(historical_manifest(root, revision, history))
        except (OSError, ValueError) as exc:
            return [f"补充暂存的历史清单未核验：{exc}"]
    else:
        if subprocess.run(["git", "merge-base", "--is-ancestor", revision, "HEAD"], cwd=root,
                          capture_output=True).returncode:
            return ["补充暂存必须引用本分支已提交的源清单"]
        try:
            old = json.loads(storage.read_git(root, revision))
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            return [f"无法读取补充暂存的源清单：{exc}"]
    old_orders = old.get("schedule", {}).get("dot", {}).get("batch_workflow", {}).get("incremental_work_orders", [])
    old_order = next((o for o in old_orders if o["work_order_id"] == order["work_order_id"]), {})
    old_rounds = {r["round_id"]: r for r in old_order.get("rounds", [])}
    current_rounds = {r["round_id"]: r for r in order["rounds"]}
    old_images = {image["image_id"]: image for image in old.get("images", [])}
    if live and (not old_order or sources != pending_base_publications(old_order, old_images)):
        return ["补交范围必须包含源工单全部已完成且尚未入库的基础页及其真实处置轮"]
    stages = work_order_read_stages(old_order, old_images)
    errors = []
    for iid, source_id in sources.items():
        original, image = old_images.get(iid, {}), images[iid]
        source = old_rounds.get(source_id, {})
        member = source.get("members", {}).get(iid, {})
        closed = review_time(source.get("closed_at"))
        batch = original.get("review_batch") or {}
        candidate = original.get("work_order_candidate") or {}
        identity = original.get("version"), (original.get("identity") or {}).get("sha256")
        source_path = candidate.get("path")
        layout = original.get("layout_source")
        if (not closed or closed > review_time(wave["opened_at"]) or source != current_rounds.get(source_id)
                or iid in source.get("blocked", {}) or not member
                or batch.get("batch_id") != member.get("batch_id")
                or identity != (member.get("image_version"), member.get("image_sha256"))):
            errors.append(f"{iid}: 补充暂存须绑定已封账的原轮可执行成员及同版身份")
            continue
        if not sealed_page_pass(root, revision, order, source, original, stages, review_time(wave["opened_at"]), live):
            errors.append(f"{iid}: 补充暂存缺少原轮已完成的同版通过及处置")
            continue
        private = live and (original.get("path") or "").startswith(".cache/dot-private/")
        if private:
            if (not layout or original["path"] != f".cache/dot-private/{iid}_{identity[0]}.png"
                    or not (original.get("identity") or {}).get("git_blob")):
                errors.append(f"{iid}: 私档来源须为生产清单中同图位同版的已验收原件")
                continue
        elif (original.get("state") != "dot_review_passed_working_candidate"
                or original.get("release_eligible") is not False or not source_path or not layout
                or source_path != original.get("path") or not candidate.get("git_blob")
                or identity != (candidate.get("version"), candidate.get("sha256"))):
            errors.append(f"{iid}: 源清单未登记可核验的已通过工作原图")
            continue
        expected = {**original, "path": formal_base_path(original), "state": "dot_review_passed_committed",
                    "release_eligible": True}
        if image != expected:
            errors.append(f"{iid}: 补充暂存只允许把已通过的同版工作原图转入正式图位")
            continue
        if private:
            # 发布后不再依赖本机缓存。正式路径须指向原账本的同一 Git 对象。
            entry = subprocess.run(["git", "rev-parse", "--verify", ":" + image["path"]], cwd=root,
                                   capture_output=True, text=True)
            if entry.returncode or entry.stdout.strip() != original["identity"]["git_blob"]:
                errors.append(f"{iid}: 正式图片与已验收私档 Git 对象不同")
        elif history is not None and not live:
            try:
                history.read(revision, source_path, expected_blob=candidate["git_blob"], expected_sha256=identity[1])
            except (OSError, ValueError) as exc:
                errors.append(f"{iid}: 旧工作原图未通过双哈希/路径核验：{exc}")
        else:
            blob = subprocess.run(["git", "rev-parse", "--verify", f"{revision}:{source_path}"], cwd=root,
                                  capture_output=True, text=True)
            if blob.returncode or blob.stdout.strip() != candidate["git_blob"]:
                errors.append(f"{iid}: 工作原图不属于已提交的源清单")
        errors.extend(f"{iid}: {error}" for error in image_gate(data, image, root))
    return errors


def independent_order_matches(order, handoff, stories, images):
    """一次性提前交接只覆盖原三篇的基础页和新增参考，不扩大活动批或 4K 范围。"""
    cycle = "WEIYANG-20261211"
    source = "OC_Twilight_Observer/04_制作/每日故事任务/2026-12-11.json"
    expected = {f"DS20261211-{index:02d}": count for index, count in enumerate((3, 3, 4), 1)}
    if (order.get("work_order_id") != cycle or order.get("cycle_id") != cycle
            or order.get("source_record") != source or order.get("parent_round_id") is not None
            or handoff.get("one_time_user_approved_early_handoff") is not True or handoff.get("cycle_id") != cycle
            or sorted(s["story_id"] for s in handoff["stories"]) != sorted(expected)):
        return False
    scope = set()
    for sid, count in expected.items():
        story = stories[sid]
        pages = [f"{sid}-P{n:02d}" for n in range(1, count + 1)]
        refs = story["reference_image_ids"]
        if (story.get("cycle_id") != cycle or story.get("handoff_ready") is not True
                or story.get("handoff_source") != source or story.get("base_image_ids") != pages
                or not isinstance(refs, list) or not refs or len(set(refs)) != len(refs)):
            return False
        for iid in [*pages, *refs]:
            if (iid in scope or images[iid].get("story_id") != sid
                    or images[iid].get("kind") != ("comic" if iid in pages else "reference")):
                return False
            scope.add(iid)
    return set(order["image_ids"]) == scope and len(scope) == 20


def work_order_registry(workflow, images, root, *, staged=False, stories=()):
    """工单范围由任务单逐页核实，主轮和各工单各自维护原有轮次。"""
    orders = workflow.get("incremental_work_orders", [])
    if not isinstance(orders, list):
        return {}, ["增量工单须为列表"]
    registry, errors, assigned = {}, [], set()
    parent_rounds = {r.get("round_id"): r for r in workflow.get("rounds", [])}
    round_ids = set(parent_rounds)
    for order in orders:
        if not isinstance(order, dict):
            errors.append("增量工单须为对象")
            continue
        oid, ids = order.get("work_order_id"), order.get("image_ids")
        if not isinstance(oid, str) or not oid.strip() or oid in registry:
            errors.append("增量工单 ID 缺失或重复")
            continue
        registry[oid] = order
        if (not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids)
                or len(set(ids)) != len(ids)):
            errors.append(f"{oid}: 工单成员缺失或重复")
            continue
        scope = set(ids)
        independent = order.get("independent_initial") is True
        planned = set(workflow.get("planned_image_ids", []))
        if independent:
            if order.get("cycle_id") == workflow.get("cycle_id") or scope - images.keys() or scope & (planned | assigned):
                errors.append(f"{oid}: 独立交接图位不得与活动计划或其他工单重叠")
        elif (order.get("cycle_id") != workflow.get("cycle_id") or scope - images.keys()
                or scope - planned or scope & assigned):
            errors.append(f"{oid}: 工单图位须在原活动计划内且只归属一份增量工单")
        assigned.update(scope)
        parent_id = order.get("parent_round_id")
        parent = parent_rounds.get(parent_id) if isinstance(parent_id, str) else None
        if not parent and not independent:
            errors.append(f"{oid}: 找不到工单绑定的原轮次")
        # 更早的未封账快照可能已由正式 recovery 接管，仍保留历史成员。
        current = workflow.get("rounds", [])[-1:]
        for wave in ([parent] if parent and parent not in current else []) + current:
            if (wave is parent or not wave.get("closed_at")) and (
                    scope.intersection(wave.get("members", {})) or scope.intersection(wave.get("blocked", {}))):
                errors.append(f"{oid}: 工单与原轮冻结成员或阻塞图位重叠")
        for i in sorted(scope.intersection(images)):
            batch = images[i].get("review_batch") or {}
            if independent and not batch and not images[i].get("dot_reviews") and not images[i].get("dot_repairs"):
                continue
            used = batch.get("prior_actual_generation_rounds_in_same_presentation")
            if (batch.get("work_order_id") != oid or not batch.get("batch_id") or batch.get("budget_id") != i
                    or not batch.get("presentation_id") or batch.get("policy_version") != READER_IMPACT_POLICY
                    or type(used) is not int or used < 0 or (used > MAX_REPAIR_ROUND
                        and not use_presentation_switch(images[i], root=root))
                    or batch.get("maximum_total_actual_generation_rounds") != MAX_REPAIR_ROUND):
                errors.append(f"{i}: 工单须绑定对应的单图审修批、原预算、展示方案及已用返修次数")
            abandoned = (batch.get("presentation_status") == "abandoned"
                         and (images[i].get("presentation_iteration") or {}).get("status") == "pending")
            if not abandoned:
                errors += [f"{i}: {e}" for e in presentation_iteration_errors(images[i], root=root)]
        source = order.get("source_record")
        path = Path(source) if isinstance(source, str) else Path()
        if (not path.parts or path.is_absolute() or ".." in path.parts
                or not (root / path).resolve().is_relative_to(root.resolve())):
            errors.append(f"{oid}: 工单来源须为仓库内的相对文件路径")
        else:
            try:
                raw = (root / path).read_bytes()
                doc = json.loads(raw)
                if independent:
                    if not independent_order_matches(order, doc, {s["story_id"]: s for s in stories}, images):
                        errors.append(f"{oid}: 独立工单与获准提前交接的三篇、十页及各篇新参考不符")
                elif (doc.get("work_order_id") != oid or doc.get("cycle_id", order["cycle_id"]) != order["cycle_id"]
                        or not isinstance(doc.get("jobs"), list)
                        or sorted(job["image_id"] for job in doc["jobs"]) != sorted(ids)):
                    errors.append(f"{oid}: 任务单与登记的工单 ID 或逐图范围不一致")
                if staged:
                    proof = subprocess.run(["git", "show", f":{path.as_posix()}"], cwd=root, capture_output=True)
                    if proof.returncode or proof.stdout != raw:
                        errors.append(f"{oid}: 工单来源须与 Git 暂存版本一致")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                errors.append(f"{oid}: 无法读取任务单及逐图范围")
        waves = order.get("rounds")
        if not isinstance(waves, list) or any(not isinstance(r, dict) for r in waves):
            errors.append(f"{oid}: 工单轮次须为对象列表")
            continue
        prior_members = {}
        previous_waves = {}
        previous_batches = {}
        retired_batches = set()
        deferred = set()
        for index, wave in enumerate(waves):
            rid, members, blocked = wave.get("round_id"), wave.get("members"), wave.get("blocked", {})
            if (not isinstance(rid, str) or not rid or rid in round_ids or not isinstance(members, dict)
                    or not isinstance(blocked, dict) or (set(members) | set(blocked)) - scope or "recovery" in wave):
                errors.append(f"{oid}: 工单轮次 ID 冲突、成员超出工单或输入登记无效")
                continue
            round_ids.add(rid)
            if "deferred_publication" in wave:
                publication = wave["deferred_publication"]
                sources = publication.get("sources") if isinstance(publication, dict) else None
                revision = publication.get("source_revision") if isinstance(publication, dict) else None
                prior_closed = review_time(waves[index - 1].get("closed_at")) if index else None
                opened, closed = review_time(wave.get("opened_at")), review_time(wave.get("closed_at"))
                if (members or blocked or not prior_closed or not opened or not closed or not prior_closed <= opened <= closed
                        or not isinstance(revision, str) or len(revision) not in (40, 64)
                        or any(c not in "0123456789abcdef" for c in revision)
                        or not isinstance(sources, dict) or not sources or set(sources) - scope or set(sources) & deferred
                        or any(not text_value(value) for value in sources.values())):
                    errors.append(f"{oid}/{rid}: 补充暂存须为独立封账轮且只登记原工单内未重复的已审页")
                    continue
                deferred.update(sources)
                continue
            for i, member in members.items():
                image = images.get(i, {})
                active = image.get("review_batch") or {}
                bid = member.get("batch_id") if isinstance(member, dict) else None
                same_active = bool(bid and bid == active.get("batch_id"))
                history = [b for b in image.get("review_batch_history", [])
                           if isinstance(b, dict) and b.get("batch_id") == bid
                           and b.get("work_order_id") == oid and b.get("image_id") == i and b.get("budget_id") == i]
                batch = active if same_active else history[0] if wave.get("closed_at") and len(history) == 1 else {}
                previous = prior_members.get(i, {})
                prior = previous_batches.get(i, {})
                switched = bool(prior and prior.get("batch_id") != bid)
                n = previous.get("round", 0) if not switched else 0
                valid_switch = not switched or (
                    (i, bid) not in retired_batches
                    and bool(index and review_time(waves[index - 1].get("closed_at")))
                    and (opened := review_time(wave.get("opened_at"))) is not None
                    and review_time(waves[index - 1].get("closed_at")) <= opened
                    and work_order_presentation_transition(image, prior, batch, root, opened)
                )
                opened = review_time(wave.get("opened_at"))
                resumed = bool(isinstance(member, dict) and not switched and previous and opened
                               and resumes_deferred_member(member, image, previous_waves[i], root, opened))
                if isinstance(member, dict) and ("fresh_review_required" in member or "supersedes_review_evidence" in member):
                    if not resumed or not valid_work_order_reopening(
                            image, member, wave, previous_waves[i], work_order_read_stages({"rounds": waves[:index]}, images)):
                        errors.append(f"{oid}/{rid}/{i}: 仅可用新完整实读接续同一图位未处置的冻结审核槽，保留旧通过")
                if (not isinstance(member, dict) or not batch or not valid_switch
                        or type(n) is not int or (not resumed and member.get("round") != n + 1)
                        or "carry_review_evidence" in member
                        or (n == 0 and (member.get("image_sha256"), member.get("image_version")) !=
                            (batch.get("start_image_sha256"), batch.get("start_image_version")))):
                    errors.append(f"{oid}/{rid}/{i}: 工单须从真实首轮开始并顺次衔接本工单的单图审核")
                    continue
                if switched:
                    retired_batches.add((i, prior.get("batch_id")))
                prior_members[i] = member
                previous_waves[i] = wave
                previous_batches[i] = batch
            if index == 0 and not independent and scope - members.keys() - blocked.keys():
                errors.append(f"{oid}: 工单首轮遗漏图位")
        for i, prior in previous_batches.items():
            image = images.get(i, {})
            active = image.get("review_batch") or {}
            if prior.get("batch_id") != active.get("batch_id"):
                if (not waves[-1].get("closed_at") or (i, active.get("batch_id")) in retired_batches
                        or not work_order_presentation_transition(image, prior, active, root)):
                    errors.append(f"{oid}/{i}: 未封账或缺少同工单实质画法与完整提示词切换凭据" if use_presentation_switch(image, root=root)
                                  else f"{oid}/{i}: 未封账或缺少同工单次日展示方案切换凭据")
    for i in set(workflow.get("planned_image_ids", [])) & images.keys():
        if (images[i].get("review_batch") or {}).get("work_order_id") and i not in assigned:
            errors.append(f"{i}: 单图批次声明的增量工单没有登记该成员")
    return registry, errors


def actual_generation_rounds_before(image, number):
    batch = image.get("review_batch") or {}
    prior = batch.get("prior_actual_generation_rounds_in_same_presentation", 0)
    return prior + sum(r.get("action") == "repaired" and r.get("target") == "image"
                       and r.get("batch_id") == batch.get("batch_id") and type(r.get("round")) is int
                       and r["round"] < number for r in image.get("dot_repairs", []))


def repair_limit_reached(image, number, *, root=ROOT, as_of=None):
    if use_presentation_switch(image, root=root, as_of=as_of):
        # 只限制同一画法，保持原图位总调用次数持续累积。既有回执按当时规则核对。
        if thresholds_are_advisory(image) and as_of is not None and as_of < BASE_EXPRESSION_POLICY_EFFECTIVE_AT:
            return False
        failures = presentation_failed_outputs(image, root=root, through_round=number, as_of=as_of)
        return len(failures) >= MAX_REPAIR_ROUND
    if (image.get("review_batch") or {}).get("work_order_id"):
        return actual_generation_rounds_before(image, number) >= MAX_REPAIR_ROUND
    return number > MAX_REPAIR_ROUND


def abandon_action_eligible(image, number, *, root=ROOT, as_of=None):
    if repair_limit_reached(image, number, root=root, as_of=as_of):
        return True
    iteration = image.get("presentation_iteration") or {}
    if not use_presentation_switch(image, root=root, as_of=as_of):
        return False
    stopped = review_time(iteration.get("abandoned_at"))
    if thresholds_are_advisory(image) and stopped and stopped < BASE_EXPRESSION_POLICY_EFFECTIVE_AT:
        # 历史停用照原判保留，不追溯要求新的证明格式。
        return actual_generation_rounds_before(image, number) >= MAX_REPAIR_ROUND
    return bool(stopped and iteration.get("trigger") == "repeated_observed_issue" and
                _repeat_issue_seen(image, iteration.get("issue_family"), image.get("review_batch") or {}, root, stopped,
                                   iteration.get("repeated_issues") or []))


def abandoned_work_order_presentation(image):
    batch = image.get("review_batch") or {}
    return batch.get("status") == "abandoned" or batch.get("presentation_status") == "abandoned"


def initial_output_times(root, ids, images, stories):
    """只从真实终态取得首稿完成时间。逐次提示词、原图和提交仍走已有留档门禁。"""
    @lru_cache(maxsize=None)
    def calls(path):
        if not repo_path(path) or not (root / path).resolve().is_relative_to(root.resolve()):
            raise ValueError("首稿账本路径无效")
        return [row for _, row in rows_from((root / path).read_bytes(), path)]

    completed, pending, errors = {}, [], []
    for iid in sorted(ids):
        image = images[iid]
        batch = image.get("review_batch") or {}
        identity = batch.get("start_image_version"), batch.get("start_image_sha256")
        if not batch:
            pending.append(iid)
            continue
        current = image.get("version"), (image.get("identity") or {}).get("sha256")
        repaired = any(f.get("batch_id") == batch.get("batch_id") and f.get("round") == 1
                       and f.get("action") == "repaired" and f.get("target") == "image"
                       and (f.get("input_version"), f.get("input_sha256")) == identity
                       and (f.get("output_version"), f.get("output_sha256")) == current
                       for f in image.get("dot_repairs", []))
        if not all(identity) or (identity != current and not repaired):
            errors.append(f"{iid}: 首审输入与登记的实际原图身份不符")
            continue
        purpose = "reference" if image["kind"] == "reference" else "draft"
        try:
            events = calls(stories[image["story_id"]]["native_request_fact_source"])
            matches = [r for r in events if r.get("target_id") == iid and r.get("budget_id") == iid
                       and r.get("state") == "completed" and (r.get("image_version"), r.get("sha256")) == identity]
            if len(matches) != 1:
                raise ValueError("没有唯一的实际首稿终态")
            end = matches[0]
            starts = [r for r in events if r.get("state") == "started" and r.get("prompt_use") == purpose
                      and all(r.get(k) == end[k] for k in ("target_id", "budget_id", "attempt", "started_at", "image_version"))]
            start_time, end_time = review_time(end.get("started_at")), review_time(end.get("completed_at"))
            if (len(starts) != 1 or not start_time or not end_time or end_time < start_time
                    or not end.get("tool_receipt") or not re.fullmatch("[0-9a-f]{64}", str(identity[1]))):
                raise ValueError("首稿缺少真实启动、完成时间或工具回执")
            completed[iid] = end_time
        except (OSError, KeyError, TypeError, ValueError) as exc:
            errors.append(f"{iid}: 无法核对首稿账本 {exc}")
    return completed, pending, errors


def batch_gate(data: dict, step: str, requested_image=None, *, root=ROOT, work_order=None, history=None,
               published_lookup=None):
    published_lookup = published_lookup or published_versions
    workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    images = {i["image_id"]: i for i in data["images"]}
    orders, order_errors = work_order_registry(workflow, images, root, stories=data["stories"])
    independent = orders.get(work_order, {}).get("independent_initial") is True
    if independent and not order_errors:
        scope = set(orders[work_order]["image_ids"])
        published_pixels, published_batches = published_lookup({i: image for i, image in images.items() if i in scope}, root)
        errors, planned, due = [], set(), set()
    else:
        published_pixels, published_batches = published_lookup(images, root)
        errors, planned, due = batch_scope(data, workflow, images, published_batches)
    if order_errors:
        return errors + order_errors, {"due_image_ids": [], "repair_image_ids": [], "recheck_image_ids": [], "submit_image_ids": []}
    owned = {i for order in orders.values() for i in order["image_ids"]}
    if work_order is None:
        planned -= owned
        due -= owned
        rounds = workflow.get("rounds") or []
    elif work_order in orders:
        order = orders[work_order]
        planned = set(order["image_ids"])
        rounds = order["rounds"]
        due = (due & planned) if rounds else planned.copy()
    else:
        rounds = []
        due = set()
        order_errors.append("找不到指定增量工单")
    result = {"repair_image_ids": [], "recheck_image_ids": [], "submit_image_ids": []}
    if independent:
        # 不借旧活动批的计划或闭环状态。参考图整批审核入库后，再对十个基础页开首轮。
        released = {i for i in planned & published_batches if images[i].get("release_eligible") is True
                    and (images[i].get("review_batch") or {}).get("status") == "completed"}
        refs = {i for i in planned if images[i]["kind"] == "reference"}
        try:
            released.update(private_reference_batch(data, root, work_order))
        except (OSError, ValueError, subprocess.CalledProcessError, KeyError, TypeError, AttributeError) as exc:
            return [f"参考私档须重新核对：{exc}"], result
        current = rounds[-1] if rounds else {}
        replay = step == "submit" and current.get("closed_at")
        reference_phase = bool(refs - released or (replay and refs.intersection(current.get("members", {}))))
        planned = refs if reference_phase else planned - refs
        result["initial_phase"] = "reference" if reference_phase else "draft"
        prior_waves = rounds if step == "plan" and current.get("closed_at") else rounds[:-1]
        first_wave = not any(planned.intersection(w["members"]) for w in prior_waves)
        due = {i for i in planned - released if not abandoned_work_order_presentation(images[i])}
        if first_wave and due:
            times, pending, problems = initial_output_times(
                root, planned, images, {s["story_id"]: s for s in data["stories"]})
            errors.extend(problems)
            if pending:
                result["pending_initial_image_ids"] = pending
                due = set()
                if step != "plan" or (current and not current.get("closed_at")):
                    errors.append("本轮首稿尚未全部出齐，不得提前审图")
            elif step != "plan" or (current and not current.get("closed_at")):
                opened = review_time(current.get("opened_at"))
                if not opened or any(t > opened for t in times.values()):
                    errors.append("独立工单须在本批最后一张原图完成后开首审")
                if set(current.get("members", {})) != planned or current.get("blocked"):
                    errors.append("独立工单首审须完整冻结本批全部图位")
        if current and not current.get("closed_at") and set(current["members"]) - planned:
            errors.append("独立工单不得跨参考图和正页混开轮次")
    result["due_image_ids"] = sorted(due)
    if work_order is not None:
        result["work_order_id"] = work_order
    if order_errors:
        return errors + order_errors, result
    stages = work_order_read_stages(orders[work_order], images) if work_order else {}
    prior = rounds[-2] if len(rounds) > 1 else {}
    recovered_images = {}
    if rounds and isinstance(rounds[-1], dict) and "recovery" in rounds[-1]:
        recovered_images, recovery_errors = recovery_source(workflow, prior, rounds[-1], root, history=history)
        errors.extend(recovery_errors)
    if step == "plan":
        if rounds and not rounds[-1].get("closed_at"):
            result["resume_round_id"] = rounds[-1].get("round_id")
        else:
            old = rounds[-1].get("members", {}) if rounds else {}
            suggested = {}
            for iid in sorted(due):
                image = images[iid]
                if work_order:
                    prior_wave = latest_work_order_wave(rounds, iid)
                    prior_members = prior_wave.get("members", {})
                    batch = image.get("review_batch") or {}
                    if (independent and batch.get("status") == "completed" and not main_review_errors(image)
                            and not image_record_errors(data, image, root=root)):
                        # 已通过逐图检查但尚未发布，不能发第四个同版读次，也不能算已入库。
                        result.setdefault("suggested_blocked", {})[iid] = {
                            "reason": "同版审修和发布前复核已完成，等待正式发布",
                            "evidence": image["main_review"]["evidence"],
                            "resume_when": "按原版办理正式入库，不另派生图或同版审核",
                        }
                        continue
                    deferred = deferred_work_order_member(image, prior_wave, root)
                    if deferred and deferred.get("batch_id") == batch.get("batch_id"):
                        if work_order_candidate_identity(image) != (deferred.get("image_version"), deferred.get("image_sha256")):
                            result.setdefault("suggested_blocked", {})[iid] = prior_wave["blocked"][iid]
                            continue
                        suggested[iid] = deferred
                        continue
                    held = prior_wave.get("blocked", {}).get(iid) or {}
                    if (not deferred and iid in prior_members and "#" in str(held.get("evidence", ""))
                            and prior_members[iid].get("batch_id") == batch.get("batch_id")
                            and not any((r.get("batch_id"), r.get("round")) == (batch["batch_id"], prior_members[iid]["round"])
                                        for r in image.get("dot_repairs", []))):
                        result.setdefault("suggested_blocked", {})[iid] = held
                        continue
                    suggested[iid] = proposed_member(image, prior_members, not rounds, stages)
                else:
                    suggested[iid] = proposed_member(image, old, not rounds, stages)
            result["suggested_members"] = suggested
            if work_order and (not rounds or (independent and first_wave)) and any(not m or m["round"] != 1 or "carry_review_evidence" in m
                    for m in result["suggested_members"].values()):
                errors.append("工单首轮必须从实际新审开始，不能借用已有批次的审核")
        return errors, result
    if not isinstance(rounds, list) or not rounds or any(not isinstance(r, dict) for r in rounds):
        return errors + ["先用 plan 核对全批并登记本轮范围"], result
    # 补发轮无审修成员。只有原工单完全未动、旧补发轮已落库且本次只核资格时，
    # 逐页核真实来源，再照常检查最后一轮完整审修；不产生任何发布授权。
    if (step == "submit" and work_order and not independent and not requested_image
            and rounds[-1].get("deferred_publication", {}).get("source_kind") == "production_base"):
        try:
            base = json.loads(storage.read_git(root, "HEAD"))
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            return errors + [f"无法核实资格检查基线：{exc}"], result
        qualifying = qualification_sources(base, order, images)
        if qualifying:
            by_id = {r["round_id"]: r for r in rounds}
            for iid, rid in qualifying.items():
                image = images[iid]
                batch = image["review_batch"]
                source = by_id.get(rid, {})
                member = source.get("members", {}).get(iid, {})
                closed, finished = review_time(source.get("closed_at")), review_time(batch.get("completed_at"))
                if (not closed or not finished or closed > finished or iid in source.get("blocked", {})
                        or member.get("batch_id") != batch.get("batch_id")
                        or (member.get("image_version"), member.get("image_sha256")) !=
                           (image["version"], image["identity"]["sha256"])
                        or not sealed_page_pass(root, "HEAD", order, source, image, stages, finished, True)):
                    errors.append(f"{iid}: 资格检查缺原轮同版通过及处置")
                errors.extend(f"{iid}: {e}" for e in image_record_errors(data, image, root=root) + main_review_errors(image))
                errors.extend(reader_recheck_release_errors(data, image, images))
            result["qualification_sources"] = qualifying
            while rounds and "deferred_publication" in rounds[-1]:
                rounds = rounds[:-1]
            if not rounds or not rounds[-1].get("closed_at") or "recovery" in rounds[-1]:
                return errors + ["资格检查缺已封账的整轮审修"], result
            prior = rounds[-2] if len(rounds) > 1 else {}
    wave = rounds[-1]
    deferred_publication = work_order is not None and "deferred_publication" in wave
    # The worker runs the whole-round review check before submit when atomically appending a closed round.
    if wave.get("closed_at") and step != "submit" and not (
            deferred_publication and step == "review" and requested_image is None):
        return errors + ["该轮已收尾，用 plan 核对下一轮范围"], result
    rid, members = wave.get("round_id"), wave.get("members")
    opened = review_time(wave.get("opened_at"))
    if (not isinstance(rid, str) or not rid or not opened or not isinstance(members, dict)
            or len({str(r.get("round_id")) for r in rounds}) != len(rounds)):
        return errors + ["整批轮次ID、起始时间或冻结范围无效"], result
    if prior and not recovered_images and (
            not review_time(prior.get("closed_at")) or review_time(prior["closed_at"]) > opened):
        errors.append("上一整轮尚未收尾")
    if deferred_publication:
        sources = wave["deferred_publication"]["sources"]
        if requested_image and requested_image not in sources:
            errors.append("该图不属于此补充暂存轮")
        result["deferred_publication_sources"] = sources
        errors.extend(deferred_publication_gate(data, orders[work_order], wave, images, root, history=history))
        if step == "submit":
            for iid in sources:
                errors.extend(reader_recheck_release_errors(data, images[iid], images))
        if not errors and step == "submit":
            result["submit_image_ids"] = sorted(sources)
            result["already_tracked_image_ids"] = sorted(published_pixels.intersection(sources))
        return errors, result
    if recovered_images and not any(
            (images[i].get("review_batch") or {}).get("batch_id") != member.get("batch_id")
            for i, member in prior["members"].items() if i in images):
        errors.append("旧轮输入仍适用，须继续原整轮")
    blocked = wave.get("blocked", {})
    if not isinstance(blocked, dict):
        return errors + ["本轮阻塞须逐图登记"], result
    for i, b in blocked.items():
        if (i not in planned or not isinstance(b, dict) or not all(b.get(k) for k in ("reason", "evidence", "resume_when"))
                or not review_time(b.get("blocked_at"))):
            errors.append(f"{i}: 阻塞缺少实际原因、凭据、时间或恢复条件")
    missing = due - members.keys() - blocked.keys()
    errors += [f"{i}: 本轮遗漏应审图" for i in sorted(missing)]
    if not members:
        return errors + ["没有可执行图，保留阻塞并在解阻后恢复"], result
    review_end = opened
    evidence = set()
    inputs = {}
    prior_review_wave = next((w for w in reversed(rounds[:-1]) if "deferred_publication" not in w), {})
    for i, m in members.items():
        if i not in planned or i not in images or not isinstance(m, dict):
            errors.append(f"{i}: 非本批登记图")
            continue
        image = images[i]
        bid, n = m.get("batch_id"), m.get("round")
        identity = (m.get("image_version"), m.get("image_sha256"))
        if (not bid or (image.get("review_batch") or {}).get("batch_id") != bid
                or type(n) is not int or n < 1 or not all(identity)):
            errors.append(f"{i}: 本轮未绑定当前展示方案、单图轮次和输入版本")
            continue
        if i in blocked:
            continue
        formal = formal_reviews(image, stages)
        errors += [f"{i}: {e}" for e in work_order_read_errors(image, stages, root=root)]
        def by_round(field):
            rows = formal if field == "dot_reviews" else [r for r in image.get(field, []) if r.get("batch_id") == bid]
            indexed = {r["round"]: r for r in rows if type(r.get("round")) is int}
            if len(rows) != len(indexed):
                errors.append(f"{i}: {field} 的轮次重复或无效")
            return indexed
        reviews, repairs = by_round("dot_reviews"), by_round("dot_repairs")
        if (image.get("review_batch") or {}).get("policy_version") == READER_IMPACT_POLICY:
            current_reads = [r for number, r in reviews.items() if number <= n + 1]
            if any(len(values := [str(r.get(key)) for r in current_reads]) != len(set(values))
                   for key in ("context_id", "context_evidence", "evidence")):
                errors.append(f"{i}: 新尺度完整确认不能复用同一上下文、创建凭据或读图证据")
        if any(number > n+1 for number in reviews) or any(number > n+1 for number in repairs):
            errors.append(f"{i}: 整批轮末之前已越过本轮复审继续下一轮")
        if repairs.get(n+1, {}).get("action") == "repaired":
            errors.append(f"{i}: 整批收尾前已提前开始下一轮返修")
        if n > 1:
            previous_fix = repairs.get(n-1, {})
            if (not reviews.get(n-1) or previous_fix.get("action") not in ("repaired", "no_repair_needed")
                    or (previous_fix.get("output_version"), previous_fix.get("output_sha256")) != identity):
                errors.append(f"{i}: 未衔接上一单图轮次的真实输出")
        r = reviews.get(n)
        inputs[i] = (n, r, repairs.get(n), reviews.get(n + 1))
        earliest, allowed_ids = opened, {rid}
        previous_member = (prior_review_wave.get("members") or {}).get(i, {})
        resume = work_order and resumes_deferred_member(m, image, latest_work_order_wave(rounds[:-1], i), root, opened)
        if resume and not repairs.get(n) and work_order_candidate_identity(image) != identity:
            errors.append(f"{i}: 暂缓轮的冻结输入与当前工作原图不符，须核对后恢复")
        carried = recovered_images and "carry_review_evidence" in m
        if carried:
            old_reviews = recovered_images.get(i, {}).get("dot_reviews") or []
            read_at = review_time(r.get("opened_at")) if r else None
            reviewed_at = review_time(r.get("reviewed_at")) if r else None
            if (not r or not r.get("evidence") or m["carry_review_evidence"] != r["evidence"]
                    or r not in old_reviews or not read_at or not reviewed_at or reviewed_at > opened
                    or ((repairs.get(n) or {}).get("action") == "repaired"
                        and (review_time(repairs[n].get("started_at")) or opened) < opened)):
                errors.append(f"{i}: 续接审核必须是旧轮快照中真实、同版且未提前返修的完整回执")
            else:
                earliest, allowed_ids = None, set()
        elif resume and r and r.get("batch_round_id") != rid:
            r_wave = r.get("batch_round_id")
            stage = stages.get((str(r_wave), i, n))
            source_wave = next((candidate for candidate in rounds[:-1] if candidate.get("round_id") == r_wave), {})
            source_closed = review_time(source_wave.get("closed_at"))
            read_at = review_time(r.get("reviewed_at"))
            if stage and not stage.blocked and stage.earliest and read_at and source_closed and read_at <= source_closed <= opened:
                # The existing read retains its old identity and context; only its missing disposition resumes.
                earliest, allowed_ids = stage.earliest, {r_wave}
        elif (r and prior_review_wave and not recovered_images and previous_member.get("batch_id") == bid
                and previous_member.get("round") == n - 1 and r.get("batch_round_id") == prior_review_wave["round_id"]):
            earliest, allowed_ids = review_time(prior_review_wave["opened_at"]), {prior_review_wave["round_id"]}
        elif (not work_order and not prior and r and m.get("carry_review_evidence") == r.get("evidence")
              and r.get("evidence") and not r.get("batch_round_id")
              and (n not in repairs or (review_time(repairs[n].get("completed_at")) or opened) >= opened)):
            # 切换前已实审并等候处理的同版记录只衔接这一次。
            earliest, allowed_ids = None, set()
        if step == "review":
            if requested_image == i and r:
                errors.append(f"{i}: 本轮已有读图回执，请接续其他图")
            if carried or (resume and r):
                errors += [f"{i}: {reason}" for reason in round_read_errors(
                    r, identity, earliest, allowed_ids, policy_version=(image.get("review_batch") or {}).get("policy_version"))]
            continue
        errs = round_read_errors(r, identity, earliest, allowed_ids,
                                 policy_version=(image.get("review_batch") or {}).get("policy_version"))
        errors += [f"{i}: {s}" for s in errs]
        if errs:
            continue
        if r["evidence"] in evidence:
            errors.append(f"{i}: 不同图复用了同一读图回执")
        evidence.add(r["evidence"])
        review_end = max(review_end, review_time(r["reviewed_at"]))
        if r["outcome"] != "pass":
            if work_order and not (any(issue.get("severity") == "blocking" for issue in r["issues"])
                    or any(c.get("severity") == "blocking" and c.get("result") in {"fail", "uncertain"}
                           for c in r["challenge_checks"])):
                errors.append(f"{i}: 工单只可依据本轮实际读出的阻断问题或阻断疑点返修")
            elif requests_pixel_reassessment(image):
                errors.append(f"{i}: 原像素重审发现阻断问题，禁止返修；须保留失败并退出只读重审")
            elif repair_limit_reached(image, n, root=root):
                if use_presentation_switch(image, root=root):
                    result.setdefault("presentation_change_required_image_ids", []).append(i)
            elif not work_order or not abandoned_work_order_presentation(image):
                blockers = reader_recheck_generation_errors(data, image, images, identity)
                if blockers:
                    result.setdefault("reader_recheck_repair_blockers", {})[i] = blockers
                    if step == "repair" and requested_image == i:
                        errors.extend(blockers)
                else:
                    result["repair_image_ids"].append(i)
    if requested_image and (requested_image not in inputs or (step == "repair" and
            (requested_image not in result["repair_image_ids"] or inputs[requested_image][2]))):
        errors.append("该图不属于本阶段尚可执行的范围")
    if step in ("review", "repair") or errors:
        return errors, result

    repair_end = review_end
    for i, (n, r, fix, _) in inputs.items():
        if not fix or fix.get("review_evidence") != r["evidence"] or not fix.get("evidence"):
            errors.append(f"{i}: 缺少与本轮审核绑定的处理回执")
            continue
        end = review_time(fix.get("completed_at"))
        source = (r["image_version"], r["image_sha256"])
        if not end or end < review_time(r["reviewed_at"]) or (fix.get("input_version"), fix.get("input_sha256")) != source:
            errors.append(f"{i}: 处理回执时间或输入版本无效")
            continue
        action = fix.get("action")
        if action == "repaired":
            start = review_time(fix.get("started_at"))
            if (r["outcome"] == "pass" or not start or start < review_end or end < start
                    or not fix.get("addressed_issue_ids") or not all(fix.get(k) for k in ("output_version", "output_sha256"))):
                errors.append(f"{i}: 返修越过整批审核边界或缺少输出")
            if repair_limit_reached(images[i], n, root=root, as_of=start or end):
                errors.append(f"{i}: 同一画法已达到切换条件，须换实质不同镜位、构图或动作拆法" if
                              use_presentation_switch(images[i], root=root, as_of=start or end) else f"{i}: 本展示方案返修已达上限")
            if work_order and abandoned_work_order_presentation(images[i]):
                stopped_at = review_time((images[i].get("presentation_iteration") or {}).get("abandoned_at"))
                if not stopped_at or end > stopped_at:
                    errors.append(f"{i}: 当前展示方案已停用，禁止继续返修")
            output = (fix.get("output_version"), fix.get("output_sha256"))
            if fix.get("target") == "image":
                if (output[0] == source[0] or output[1] == source[1]
                        or not all(fix.get(k) for k in ("tool", "tool_receipt", "prompt_path", "budget_id"))
                        or fix["budget_id"] != images[i]["review_batch"].get("budget_id")):
                    errors.append(f"{i}: 缺少真正的新图版本、调用或额度回执")
            elif (fix.get("target") != "acceptance" or output != source or not fix.get("source_revision_before")
                    or not fix.get("source_revision_after") or fix["source_revision_after"] == fix["source_revision_before"]):
                errors.append(f"{i}: 修订规格缺少真实前后版本")
            repair_end = max(repair_end, end)
            result["recheck_image_ids"].append(i)
        elif action == "no_repair_needed" and r["outcome"] == "pass" and (fix.get("output_version"), fix.get("output_sha256")) == source:
            # 当前输入已经达标时无需为它额外开一次确认；仍待确认者随整批复审。
            preceding = [x for x in formal_reviews(images[i], stages) if type(x.get("round")) is int and n-2 <= x["round"] <= n]
            modified = any(x.get("action") == "repaired" and x.get("batch_id") == r["batch_id"]
                           and type(x.get("round")) is int and n-2 <= x["round"] <= n for x in images[i]["dot_repairs"])
            reader_policy = images[i]["review_batch"].get("policy_version") == READER_IMPACT_POLICY
            minimum_rounds = MIN_FINAL_PASSES if reader_policy else 5
            if n < minimum_rounds or modified or len(preceding) != MIN_FINAL_PASSES or any(x.get("outcome") != "pass" or
                    (x.get("image_version"), x.get("image_sha256")) != source or (reader_policy and (
                        x.get("policy_version") != READER_IMPACT_POLICY or critical_review_errors(x))) for x in preceding):
                result["recheck_image_ids"].append(i)
        elif (action == "blocked" and r["outcome"] != "pass" and abandon_action_eligible(images[i], n, root=root, as_of=end)
              and (images[i].get("review_batch") or {}).get("presentation_status") == "abandoned"
              and (images[i].get("presentation_iteration") or {}).get("status") == "pending"):
            continue
        else:
            errors.append(f"{i}: 真实退修、无需修改或停用的处置尚未齐备")
    last_event = repair_end
    result.update(rereview_phase_ready=not errors, pending_rereview_image_ids=[], recorded_rereview_image_ids=[], recorded_rereviews={})
    for i in result["recheck_image_ids"]:
        _, _, fix, reread = inputs[i]
        binding = (fix.get("output_version"), fix.get("output_sha256"))
        errs = round_read_errors(reread, binding, repair_end, {rid},
                                 policy_version=(images[i].get("review_batch") or {}).get("policy_version"))
        if (reread and reread.get("review_phase") == "batch_rereview" and fix.get("action") == "repaired"
                and fix.get("target") == "image"):
            candidate = images[i].get("work_order_candidate") or {}
            sidecar = (candidate.get("version"), candidate.get("sha256")) == binding and (
                candidate.get("independent_first_rereview") or {}).get("path")
            immediate = any(r is not reread and r.get("batch_id") == reread.get("batch_id")
                            and r.get("round") == reread.get("round") and r.get("batch_round_id") == rid
                            and (r.get("review_phase") == "immediate" or r.get("release_eligible") is False)
                            and not round_read_errors(r, binding, review_time(fix.get("completed_at")), {rid},
                                                      policy_version=images[i]["review_batch"].get("policy_version"))
                            and review_time(r["reviewed_at"]) <= review_time(reread["opened_at"])
                            for r in images[i].get("dot_reviews", [])) if not errs else False
            if not sidecar and not immediate:
                errs.append("本页改图后的独立即时实读尚未登记")
        if work_order and reread and candidate_read_reuse(images[i], reread, root):
            errs.append("正式复审复用了候选即时实读，或其独立性无法核对")
        if not reread:
            result["pending_rereview_image_ids"].append(i)
        if step == "submit" or reread:
            errors += [f"{i}: {s}" for s in errs]
        if not errs:
            if reread["evidence"] in evidence:
                errors.append(f"{i}: 复审须有独立的实际读图回执")
                continue
            evidence.add(reread["evidence"])
            result["recorded_rereview_image_ids"].append(i)
            result["recorded_rereviews"][i] = {k: reread[k] for k in ("outcome", "evidence", "round", "image_version", "image_sha256")}
            last_event = max(last_event, review_time(reread["reviewed_at"]))
            exhausted = repair_limit_reached(images[i], reread["round"], root=root, as_of=review_time(reread["reviewed_at"]))
            if step == "submit" and exhausted and reread["outcome"] != "pass" and not (
                    (images[i].get("review_batch") or {}).get("presentation_status") == "abandoned"
                    and (images[i].get("presentation_iteration") or {}).get("status") == "pending"):
                errors.append(f"{i}: 本画法已达到切换条件，须记录不放行并重写完整画法提示词" if
                              use_presentation_switch(images[i], root=root, as_of=review_time(reread["reviewed_at"]))
                              else f"{i}: 五轮后的确认仍有问题，须停用方案并交次日迭代")
    if step == "rereview":
        if requested_image and requested_image not in result["pending_rereview_image_ids"]:
            errors.append("该图不属于尚待整批复审的范围")
        return errors, result
    if not errors:
        ready = []
        for iid in inputs:
            image = images[iid]
            if image_record_errors(data, image, root=root):
                continue
            # 已跟踪像素可留作历史，未发布的工作候选仍可收轮后完成主审。
            if iid not in published_pixels and image.get("release_eligible") is not False:
                blockers = reader_recheck_release_errors(data, image, images)
                if blockers:
                    result.setdefault("reader_recheck_submit_blockers", {})[iid] = blockers
                    continue
            ready.append(iid)
        if "qualification_sources" in result:
            ready = []
        result["submit_image_ids"] = sorted(ready)
        result["already_tracked_image_ids"] = sorted(published_pixels.intersection(ready))
    if "closed_at" in wave and (not review_time(wave["closed_at"]) or review_time(wave["closed_at"]) < last_event):
        errors.append("轮末时间早于本轮最后的真实处理或复审")
    return errors, result


def reader_recheck_status(data, story, images):
    """已入库页也可能有整读问题。保留原审修和发布记录，另核本次处置。"""
    task = data.get("reader_recheck", {})
    entry = next((s for s in task.get("stories", []) if s["story_id"] == story["story_id"]), None)
    if not entry:
        return {}
    source, status = entry["source_story"], entry["text_status"]
    cutoff = review_time(task["opened_at"])
    blockers = []
    if source != story.get("source_story"):
        blockers.append("整读复核正文与当前故事不一致")
    if status == "revision_required" or (status != "revised" and any(p["action"] == "text" for p in entry["pages"])):
        blockers.append("整读复核待修订正文")
    revision = entry.get("verified_revision")
    if status == "revised" and entry.get("author_handoff"):
        ref = entry["author_handoff"]
        if (not isinstance(revision, dict) or not isinstance(ref, dict)
                or not all(revision.get(k) and revision[k] == ref.get(k) for k in ("story_sha256", "commit"))
                or not all(repo_path(revision.get(k)) for k in ("story_path", "task_spec_path", "storyboard_path"))
                or not re.fullmatch("[0-9a-f]{64}", str(revision.get("task_spec_sha256")))
                or revision.get("reviewed_at") != entry.get("revised_at")):
            blockers.append("修订稿未核验或与作者交接不符")
            revision = None
        else:
            source = revision["story_path"]
    else:
        revision = None
    if status == "revised":
        revised = review_time(entry.get("revised_at"))
        if not revised or revised <= cutoff:
            blockers.append("整读复核须登记发单后正文修订时间")
        else:
            cutoff = revised
    result = {"evidence": task["evidence"], "opened_at": task["opened_at"], "source_story": source,
              "text_status": status, "revised_at": entry.get("revised_at"), "text_blocked": bool(blockers),
              "pages": [], "blockers": blockers}
    if revision:
        result["verified_revision"] = revision
    for page in entry["pages"]:
        if page["action"] == "keep" and not revision:
            continue
        # 旧整读裁决保留。换题后所有旧画面均需更新，同题留用页也须依新稿复读。
        if revision and (revision.get("new_story") or (
                page["action"] in ("keep", "verify", "text") and failed_revision_read(page, revision, cutoff))):
            page = {**page, "action": "repair"}
        elif page["action"] == "keep":
            page = {**page, "action": "verify"}
        iid = page["image_id"]
        image = images[iid]
        version, digest = image.get("version"), (image.get("identity") or {}).get("sha256")
        read = image.get("main_review") or {}
        opened, reviewed = review_time(read.get("opened_at")), review_time(read.get("reviewed_at"))
        resolution = page.get("resolution")
        if result["text_blocked"]:
            reason = "须先确认正文，再按现行正文复读"
        elif page["action"] == "repair" and (version == page["version"] or digest == page["sha256"]):
            reason = "须在原图位返修，换版号或沿用原图不能放行"
        elif (not isinstance(resolution, dict)
                or (resolution.get("version"), resolution.get("sha256"), resolution.get("source_story"),
                    resolution.get("evidence")) != (version, digest, source, read.get("evidence"))
                or not opened or not reviewed or not cutoff < opened <= reviewed or main_review_errors(image)):
            reason = "须绑定本次整读后针对当版图文的独立复核通过凭据"
        else:
            continue
        result["pages"].append({**page, "reason": reason})
        blockers.append(f"{iid}: 整读复核未结，{reason}")
    return result


def reader_recheck_image_status(data, image, images):
    if not data.get("reader_recheck"):
        return {}, None
    story = next((s for s in data["stories"] if s["story_id"] == image.get("story_id")), None)
    if not story or (image.get("kind") != "4k" and image["image_id"] not in story.get("base_image_ids", [])):
        return {}, None
    status = reader_recheck_status(data, story, images)
    return status, next((p for p in status.get("pages", []) if p["image_id"] == image["image_id"]), None)


def reader_recheck_release_errors(data, image, images):
    status, page = reader_recheck_image_status(data, image, images)
    if image.get("kind") == "4k":
        return status.get("blockers", [])
    if status.get("text_blocked"):
        return [f'{image["image_id"]}: 整读复核须先确认正文']
    return [f'{image["image_id"]}: 整读复核未结，{page["reason"]}'] if page else []


def reader_recheck_newer_candidates(image, version, digest, terminal=None):
    candidate = image.get("work_order_candidate") or {}
    handoff = image.get("latest_candidate_handoff") or {}
    end = terminal or {}
    outputs = (("work_order_candidate", candidate.get("version"), candidate.get("sha256")),
               ("latest_candidate_handoff", handoff.get("image_version"), handoff.get("image_sha256")),
               ("latest_terminal", end.get("image_version") if end.get("state") == "completed" else None,
                end.get("sha256")))
    newer = {}
    for key, other, sha in outputs:
        if not other or (other == version and (not sha or sha == digest)):
            continue
        if (re.fullmatch("v[0-9]{1,9}", str(other)) and re.fullmatch("v[0-9]{1,9}", str(version))
                and int(other[1:]) < int(version[1:])):
            continue
        newer[key] = {"version": other, "sha256": sha}
    return newer


def reader_recheck_generation_errors(data, image, images, identity=None):
    status, page = reader_recheck_image_status(data, image, images)
    if image.get("kind") == "4k":
        return status.get("blockers", [])
    iid = image["image_id"]
    if status.get("text_blocked"):
        return [f"{iid}: 整读复核须先确认正文，再发基础图请求"]
    if not page:
        return []
    if page["action"] != "repair":
        return [f"{iid}: 整读复核待当版图文独立复读"]
    if identity and reader_recheck_newer_candidates(image, *identity):
        return [f"{iid}: 整读复核须先对账原图位的候选输出"]
    return []


def story_gate(data: dict, story_id: str, root: Path, *, final: bool = False) -> list[str]:
    stories = {s["story_id"]: s for s in data["stories"]}
    if story_id not in stories:
        return ["找不到故事"]
    story = stories[story_id]
    images = {i["image_id"]: i for i in data["images"]}
    ids = story.get("final_4k_image_ids" if final else "base_image_ids", [])
    errors = reader_recheck_status(data, story, images).get("blockers", [])
    if errors:
        return errors
    if len(ids) != story.get("page_count") or len(ids) != len(set(ids)):
        return ["整篇最新页图未齐或页号重复"]
    if final:
        errors += story_gate(data, story_id, root)
    for iid in ids:
        image = images.get(iid)
        if not image:
            errors.append(f"{iid}: 图片未登记")
            continue
        errors += [f"{iid}: {e}" for e in image_gate(data, image, root, require_main=not final)]
        if final:
            width, height = image.get("width", 0), image.get("height", 0)
            if image.get("kind") != "4k" or max(width, height) < 3840 or image.get("render_method") != "model_rerender":
                errors.append(f"{iid}: 缺少真正4K模型重绘及真实尺寸")
            if image.get("source_base_image_id") not in story.get("base_image_ids", []):
                errors.append(f"{iid}: 缺少对应的已复核基础页")
    return errors


def ds_supply_gate(data: dict, root: Path) -> tuple[list[str], dict]:
    policy = data.get("daily_production_policy", {})
    cycle_id = policy.get("active_cycle_id")
    expected_count = 10
    detail = {"active_cycle_id": cycle_id, "expected_count": expected_count, "final_pass_count": 0}
    if policy.get("story_supply_requires_previous_final") is not True:
        return ["当前清单未启用上一批终版检查"], detail
    if not isinstance(cycle_id, str) or not cycle_id:
        return ["缺少活动批次，无法核对上一批终版"], detail

    stories = [story for story in data["stories"] if story.get("cycle_id") == cycle_id]
    if len(stories) != expected_count:
        return [f"活动批须有十篇故事，实际登记 {len(stories)} 篇"], detail

    errors = []
    for story in stories:
        story_id = story["story_id"]
        page_count = story.get("page_count")
        if type(page_count) is not int or page_count < 1:
            errors.append(f"{story_id}: 未登记有效页数")
            continue
        failures = story_gate(data, story_id, root, final=True)
        if failures:
            errors.append(f"{story_id}: {failures[0]}")
    detail["final_pass_count"] = len(stories) - len(errors)
    return errors, detail


def staged_working_originals(data, root, paths, orders):
    """只认所属故事待审目录下、由暂存候选和真实完成回执共同指认的工作 PNG。"""
    if not paths:
        return {}, []

    def staged_bytes(name):
        if not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("归档凭据路径无效")
        return subprocess.check_output(["git", "show", ":" + name], cwd=root, stderr=subprocess.DEVNULL)

    stories = {s["story_id"]: s for s in data["stories"]}
    owners, errors = {}, []
    for image in data["images"]:
        candidate = image.get("work_order_candidate")
        if not isinstance(candidate, dict) or candidate.get("release_eligible") is not False:
            continue
        iid, version = image["image_id"], candidate.get("version")
        batch = image.get("review_batch") or {}
        order = orders.get(batch.get("work_order_id"), {})
        story = stories.get(image.get("story_id"), {})
        source = Path(story.get("source_story") or "")
        story_root = Path("OC_Twilight_Observer/02_故事")
        if (iid not in order.get("image_ids", []) or not source.is_relative_to(story_root)
                or ".." in source.parts or not version):
            continue
        materials = source.parent / "制作素材"
        for path in paths:
            target = Path(path)
            if not target.is_relative_to(materials) or not target.parent.name.startswith("工作原图_待"):
                continue
            if composite.KEY in batch and iid in composite.SCOPES and target.name == composite.archive_name(version, iid):
                try:
                    proof = composite.read_receipt(root, batch[composite.KEY])
                    out = proof["output"]
                    if any(candidate.get(k) != out[k] for k in composite.IDENTITY):
                        raise ValueError("合成工作图与回执不符")
                    raw = staged_bytes(path)
                    if any(out[k] != v for k, v in composite.digest(raw).items()):
                        raise ValueError("暂存合成原件身份与回执不符")
                    current = {**image, "version": version, "identity": {"sha256": out["sha256"], "bytes": out["bytes"]}}
                    stages = work_order_read_stages(order, {i["image_id"]: i for i in data["images"]})
                    failures = review_errors(current, stages=stages, root=root)
                    if failures:
                        raise ValueError("；".join(failures))
                    owners[path] = iid
                except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    errors.append(f"{path}: 合成工作原图归档失败：{exc}")
                continue
            if target.name != f"{iid}_{version}_模型原图.png":
                continue
            evidence = candidate.get("evidence")
            try:
                receipt = json.loads(staged_bytes(evidence))
                event, repair = receipt["tool_return"], receipt.get("repair_record", {})
                if not isinstance(event, dict) or not isinstance(repair, dict):
                    raise ValueError("工具终态或返修记录无效")
                initial = order.get("independent_initial") is True and not repair
                if initial:
                    if (version, candidate.get("sha256")) != (batch.get("start_image_version"), batch.get("start_image_sha256")):
                        raise ValueError("首稿工作原件未绑定本图位的初次审修输入")
                elif (repair not in image.get("dot_repairs", []) or repair.get("image_id") != iid
                        or (repair.get("action"), repair.get("target")) != ("repaired", "image")
                        or repair.get("batch_id") != batch.get("batch_id") or repair.get("tool_receipt") != evidence
                        or (repair.get("output_version"), repair.get("output_sha256")) != (version, candidate.get("sha256"))):
                    raise ValueError("返修凭据未绑定本图位的真实处理记录")
                identity = ("bytes", "sha256", "git_blob")
                started = review_time(event.get("started_at"))
                completed = review_time(event.get("completed_at"))
                if (not started or not completed or completed < started or not event.get("tool")
                        or type(event.get("attempt")) is not int or event["attempt"] < 1
                        or event.get("state") != "completed" or event.get("has_image") is not True
                        or event.get("target_id") != iid or event.get("budget_id") != iid
                        or event.get("image_version") != version
                        or event.get("review_batch_id", batch.get("batch_id") if initial else None) != batch.get("batch_id")
                        or any(event.get(k) != candidate.get(k) for k in identity)):
                    raise ValueError("工具完成回执与候选身份不一致")
                ledger = staged_bytes(story["native_request_fact_source"])
                rows = [json.loads(line) for line in ledger.splitlines() if line.strip()]
                binding = (*identity, "target_id", "budget_id", "attempt", "image_version", "started_at", "completed_at", "tool")
                if initial:
                    purpose = "reference" if image["kind"] == "reference" else "draft"
                    if not any(r.get("state") == "started" and r.get("prompt_use") == purpose and
                               all(r.get(k) == event[k] for k in ("target_id", "budget_id", "attempt", "image_version",
                                                                 "started_at", "tool")) for r in rows):
                        raise ValueError("暂存工作原件缺少对应首稿启动凭据")
                else:
                    binding += ("review_batch_id",)
                if not any(r.get("state") == "completed" and r.get("tool_receipt") == evidence
                           and all(r.get(k) == event[k] for k in binding) for r in rows):
                    raise ValueError("未找到对应真实工具终态的暂存调用账本")
                raw = staged_bytes(path)
                blob = subprocess.check_output(["git", "rev-parse", ":" + path], cwd=root, text=True).strip()
                if (not raw.startswith(b"\x89PNG\r\n\x1a\n") or blob != candidate.get("git_blob")
                        or len(raw) != candidate.get("bytes") or hashlib.sha256(raw).hexdigest() != candidate.get("sha256")):
                    raise ValueError("暂存 PNG 与候选原图的 Git blob、字节数或 SHA-256 不符")
                owners[path] = iid
            except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError) as exc:
                errors.append(f"{path}: 工作原图归档失败：{exc}")
    return owners, errors


def staged_work_order_errors(old, data, order, paths, working_originals):
    """仅当本次审核、像素和轮次改动均属于指定工单时，才可缩小提示词核验范围。"""
    if not old:
        return ["首份清单没有已提交的工单范围基线，请使用全库暂存门禁"]
    scope = set(order["image_ids"])
    oid = order["work_order_id"]
    errors = []
    stories = {i.get("story_id") for i in data["images"] if i["image_id"] in scope}
    for group, key in (("images", "image_id"), ("issues", "issue_id"), ("stories", "story_id")):
        before = {row[key]: row for row in old[group]}
        after = {row[key]: row for row in data[group]}
        for rid in before.keys() | after.keys():
            a, b = before.get(rid, {}), after.get(rid, {})
            if a == b:
                continue
            fields = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
            if group == "images":
                # 当前工单也可向旧轮转述已有断点，此两项不改变图位状态、预算或审核凭据。
                allowed = rid in scope or (a and b and fields <= {"next_action", "scheduled_resume"})
            elif group == "issues":
                targets = set(a.get("image_ids", [])) | set(b.get("image_ids", []))
                allowed = targets and targets <= scope
            else:
                allowed = rid in stories and not fields.intersection({"source_story", "native_budget_source", "cycle_id",
                                                                      "base_image_ids", "final_4k_image_ids"})
            if not allowed:
                errors.append(f"{rid}: 暂存涉及工单以外的记录或既有范围，请使用全库门禁")
    before = old.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    after = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    if any(before.get(k) != after.get(k) for k in (before.keys() | after.keys()) - {"incremental_work_orders", "next_action"}):
        errors.append("暂存改动了主批计划或轮次，请使用全库门禁")
    def other_orders(wf):
        return {o["work_order_id"]: o for o in wf.get("incremental_work_orders", []) if o["work_order_id"] != oid}
    others = other_orders(after)
    if other_orders(before) != others or any(o["source_record"] in paths for o in others.values()):
        errors.append("暂存改动了其他增量工单或其来源，请使用全库门禁")
    if any(old.get(k) != data.get(k) for k in ("review_policy", "daily_production_policy", "runtime_limits")):
        errors.append("暂存改变了审核、预算或逐次归档策略，请使用全库门禁")
    owned_paths = {i.get("path") for i in data["images"] if i["image_id"] in scope}
    owned_paths.update(p for p, iid in working_originals.items() if iid in scope)
    if any(Path(p).suffix.lower() in IMAGE_SUFFIXES and p not in owned_paths for p in paths):
        errors.append("本次图片改动超出指定工单，请使用全库门禁")
    return errors


def staged_reader_recheck_errors(before, after):
    """防止后来回写旧快照时整读问题消失，允许另补正文修订和逐页回执。"""
    if any(before[key] != after.get(key) for key in ("opened_at", "evidence")):
        return ["已登记的整读复核来源或时间不可移除或重置"]
    stories = {s["story_id"]: s for s in after["stories"]}
    errors = []
    for original in before["stories"]:
        sid = original["story_id"]
        current = stories.get(sid, {})
        if original.get("verified_revision") and current.get("author_handoff") == original.get("author_handoff"):
            if current.get("verified_revision") != original["verified_revision"]:
                errors.append(f"{sid}: 同一交接不可更换或移除已核验的正文与分镜")
        if original["text_status"] != "retained" and current.get("text_status") == "retained":
            errors.append(f"{sid}: 正文修订不可改回沿用旧稿")
        if original.get("revised_at") and current.get("text_status") == "revised":
            revised = review_time(current.get("revised_at"))
            previous = review_time(original["revised_at"])
            if not revised or (previous and revised < previous):
                errors.append(f"{sid}: 整读复核的正文修订时间不可回退")
        pages = {p["image_id"]: p for p in current.get("pages", [])}
        for page in original["pages"]:
            iid = page["image_id"]
            prior = page.get("revision_read_failures", [])
            current_reads = pages.get(iid, {}).get("revision_read_failures", [])
            if not isinstance(current_reads, list) or current_reads[:len(prior)] != prior:
                errors.append(f"{iid}: 不可改写或移除既有新稿复读未过记录")
            if any(pages.get(iid, {}).get(key) != page.get(key) for key in ("version", "sha256", "action", "note")):
                errors.append(f"{iid}: 不可移除或改写整读复核原页及处置，请补充 resolution")
        if not current:
            errors.append(f"{sid}: 整读复核记录不可移除")
    return errors


def staged_gate(data: dict, root: Path, *, work_order=None, history=None) -> list[str]:
    changes = subprocess.check_output(["git", "diff", "--cached", "--no-renames", "--name-status", "-z"], cwd=root)
    fields = changes.split(b"\0")
    changed = {path.decode(): status for status, path in zip(fields[::2], fields[1::2])}
    paths = [path for path, status in changed.items() if status in (b"A", b"C", b"M", b"R")]
    registered = {i.get("path"): i for i in data["images"] if i.get("path")}
    errors = []
    image_paths = [p for p in paths if Path(p).suffix.lower() in IMAGE_SUFFIXES]
    manifest_changed = MANIFEST_PATH in changed or any(
        p == storage.PART_DIR or p.startswith(storage.PART_DIR + "/") for p in changed)
    old = {}
    workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    images = {i["image_id"]: i for i in data["images"]}
    orders, registry_errors = work_order_registry(workflow, images, root, staged=True, stories=data["stories"])
    if registry_errors:
        return registry_errors
    # 指向正式图位的路径始终进入完整提交门禁，不能由工作归档代替。
    originals, archive_errors = staged_working_originals(data, root, set(image_paths) - registered.keys(), orders)
    errors.extend(archive_errors)
    if work_order is not None and work_order not in orders:
        errors.append("找不到指定增量工单")
    if manifest_changed or image_paths or work_order is not None:
        try:
            staged = json.loads(staged_manifest(root))
            if not subprocess.run(["git", "cat-file", "-e", "HEAD:" + MANIFEST_PATH], cwd=root, capture_output=True).returncode:
                old = json.loads(storage.read_git(root, "HEAD"))
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            return [f"无法核验暂存或已提交清单：{exc}"]
        if not isinstance(old, dict) or not isinstance(staged, dict):
            return ["生产清单必须为 JSON 对象"]
        if staged != data:
            return ["本次核验的清单与暂存清单不同"]
        if old:
            old_archive = old.get("daily_production_policy", {}).get("prompt_archive")
            if old_archive and manifest_changed:
                archive = staged.get("daily_production_policy", {}).get("prompt_archive") or {}
                if any(archive.get(k) != old_archive.get(k) for k in ("baseline_commit", "effective_at")):
                    errors.append("暂存清单丢失或重置了既有逐次提示词基线，请合并最新记录")
                cutover_fields = ("cutover_evidence_commit", "cutover_evidence_path")
                if any(old_archive.get(k) and archive.get(k) != old_archive[k] for k in cutover_fields):
                    errors.append("暂存清单丢失或更换了已固定的逐次归档切换凭据")
    if work_order in orders:
        errors.extend(staged_work_order_errors(old, data, orders[work_order], set(changed), originals))
    if old.get("reader_recheck"):
        errors.extend(staged_reader_recheck_errors(old["reader_recheck"], data.get("reader_recheck", {})))
    old_workflow = old.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    if old_workflow.get("cycle_id") != workflow.get("cycle_id"):
        old_workflow = {}
    old_orders = {order["work_order_id"]: order for order in old_workflow.get("incremental_work_orders", [])}
    if old_orders.keys() - orders.keys():
        errors.append("已登记的增量工单不可移除")
    active_cycle = data.get("daily_production_policy", {}).get("active_cycle_id")
    active_stories = {s["story_id"] for s in data["stories"] if active_cycle and s.get("cycle_id") == active_cycle}
    planned = set(workflow.get("planned_image_ids", []))
    for order in orders.values():
        if order.get("independent_initial") is True:
            planned.update(order["image_ids"])
    batch_images = {registered[p]["image_id"] for p in image_paths if p in registered
                    and (registered[p]["image_id"] in planned or registered[p].get("story_id") in active_stories)}
    owners = {i: oid for oid, order in orders.items() for i in order["image_ids"]}
    if work_order is not None and any(owners.get(i) != work_order for i in batch_images):
        errors.append("暂存图片不属于指定工单")
    old_images = {i["image_id"]: i for i in old.get("images", [])}
    if manifest_changed:
        for iid, image in images.items():
            before = old_images.get(iid, {})
            if (before.get("release_eligible") is False and image.get("release_eligible") is True
                    and image.get("path") not in image_paths):
                errors.extend(reader_recheck_release_errors(data, image, images))
    for oid, lane in [(None, workflow), *orders.items()]:
        old_lane = old_workflow if oid is None else old_orders.get(oid, {})
        previous_rounds, rounds = old_lane.get("rounds", []), lane.get("rounds", [])
        if oid and not old_lane and old_workflow and lane.get("independent_initial") is not True and (
                not old_workflow.get("rounds") or old_workflow["rounds"][-1].get("round_id") != lane["parent_round_id"]):
            errors.append(f"{oid}: 新工单须绑定已提交的当前父轮次")
        if oid and old_lane and any(old_lane.get(k) != lane.get(k) for k in (
                "work_order_id", "cycle_id", "parent_round_id", "source_record", "image_ids", "independent_initial")):
            errors.append(f"{oid}: 已冻结的工单范围或来源被改写")
        if len(rounds) < len(previous_rounds) or ("rounds" in old_lane and "rounds" not in lane):
            errors.append("整批轮次或历史记录被移除")
        for before, after in zip(previous_rounds, rounds):
            if (before.get("closed_at") and before != after) or any(before.get(k) != after.get(k)
                    for k in ("round_id", "opened_at", "members", "recovery")):
                errors.append("已冻结的轮次范围、输入或历史被改写")
        lane_images = {i for i in batch_images if owners.get(i) == oid}
        if "rounds" not in lane:
            continue
        newly_approved = set()
        if oid and old_lane:
            for i in lane["image_ids"]:
                old_image, image = old_images.get(i, {}), images[i]
                before, after = old_image.get("review_batch") or {}, image.get("review_batch") or {}
                first_registration = lane.get("independent_initial") is True and not before and not old_image.get("dot_reviews")
                if not first_registration and any(before.get(k) != after.get(k) for k in ("batch_id", "work_order_id", "budget_id", "presentation_id",
                        "prior_actual_generation_rounds_in_same_presentation", "start_image_version", "start_image_sha256")):
                    closed = review_time(previous_rounds[-1].get("closed_at")) if previous_rounds else None
                    next_opened = review_time(after.get("opened_at"))
                    if (not closed or not next_opened or closed > next_opened
                            or before not in image.get("review_batch_history", [])
                            or not work_order_presentation_transition(image, before, after, root)):
                        errors.append(f"{i}: 工单的展示方案、起始身份、预算及既有返修次数不可重置")
                if after.get("status") == "completed" and before.get("status") != "completed":
                    newly_approved.add(i)
        if manifest_changed and len(rounds) > len(previous_rounds):
            if len(rounds) > len(previous_rounds) + 1:
                errors.append("每次只能登记一个后继整轮")
            previous_wave = previous_rounds[-1] if previous_rounds else {}
            if "recovery" in rounds[-1]:
                _, recovery_errors = recovery_source(lane, previous_wave, rounds[-1], root, history=history)
                if recovery_errors:
                    errors.extend(recovery_errors)
                else:
                    proof = rounds[-1]["recovery"]["evidence"]
                    staged_proof = subprocess.run(["git", "show", f":{proof}"], cwd=root, capture_output=True)
                    if staged_proof.returncode or staged_proof.stdout != (root / proof).read_bytes():
                        errors.append("整轮续接处置清单须与本次暂存证据一致")
                    review_errors, _ = batch_gate(data, "review", root=root, work_order=oid, history=history)
                    errors.extend(review_errors)
            elif previous_wave and not previous_wave.get("closed_at"):
                errors.append("请先核验并收尾上一整轮，再登记下一轮")
            elif oid and not rounds[-1].get("closed_at"):
                review_errors, _ = batch_gate(data, "review", root=root, work_order=oid, history=history)
                errors.extend(review_errors)
        closing = bool(manifest_changed and rounds and rounds[-1].get("closed_at") and (
                not previous_rounds or rounds[-1] != previous_rounds[-1]))
        if lane_images or newly_approved or closing:
            finish_errors, report = batch_gate(data, "submit", root=root, work_order=oid, history=history)
            errors.extend(finish_errors)
            if not rounds or not rounds[-1].get("closed_at"):
                errors.append("整轮复审结束后登记轮末时间，再集中提交达标图")
            ready = set(report["submit_image_ids"])
            already_tracked = set(report.get("already_tracked_image_ids", []))
            for iid in already_tracked:
                errors.extend(identity_errors(images[iid], root))
            if lane_images | already_tracked != ready or newly_approved - ready:
                errors.append("本次图片暂存范围必须等于整轮达标图集合")
    for path in paths:
        if Path(path).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if path in originals:
            continue
        image = registered.get(path)
        if not image:
            errors.append(f"{path}: 图片未登记，不允许提交")
            continue
        if subprocess.run(["git", "diff", "--quiet", "--", path], cwd=root).returncode:
            errors.append(f"{path}: 暂存图与已审核工作文件不同")
        errors += [f"{path}: {e}" for e in image_gate(data, image, root)]
        if image.get("kind") == "4k":
            errors += [f"{path}: {e}" for e in story_gate(data, image.get("story_id", ""), root)]
        elif image.get("release_eligible") is not False or "AI同意" in Path(path).parts:
            errors += [f"{path}: {e}" for e in reader_recheck_release_errors(data, image, images)]
    return errors


def reader_impact_rereview_gate(root: Path, data: dict, image_id: str, request: dict) -> list[str]:
    for entry in data.get("reader_recheck", {}).get("stories", []):
        rev = entry.get("verified_revision")
        if not rev or not any(p["image_id"] == image_id for p in entry["pages"]):
            continue
        if (request.get("source_taskspec") != rev["task_spec_path"]
                or request.get("source_taskspec_sha256") != rev["task_spec_sha256"]
                or request.get("source_story_sha256") != rev["story_sha256"]):
            return [f"{image_id}: 请按已核验的新正文和分镜重新准备参考图与拟发词，旧稿不得发图"]
    hold = data.get("review_policy", {}).get("reader_impact_rereview")
    if hold is None:
        return []
    if not isinstance(hold, dict):
        return ["用户已要求先重审74页，不能按旧标准继续返修；重审协调登记须为对象"]

    def deny(reason):
        owner = hold.get("owner_thread_id") or "未登记"
        return [f"用户已要求先重审74页，不能按旧标准继续返修；协调会话 {owner}：{reason}"]

    if hold.get("status") == "complete":
        return []
    if not isinstance(hold.get("page_ids"), list):
        return deny("缺少明确的待重审图位范围")
    if image_id not in hold["page_ids"]:
        return []
    if (hold.get("policy_version") != READER_IMPACT_POLICY
            or hold.get("status") not in ("reviewing", "confirming", "repairing")
            or not hold.get("authorization_evidence")):
        return deny("缺少有效的新尺度重审协调登记")
    image = next((i for i in data.get("images", []) if i.get("image_id") == image_id), None)
    confirmed = hold.get("confirmed_blocking")
    blocking = confirmed.get(image_id) if isinstance(confirmed, dict) else None
    if not image or not isinstance(blocking, dict):
        return deny("该图尚无新尺度当版实读确认的阻断问题，暂不允许新生图")
    identity = image.get("version"), (image.get("identity") or {}).get("sha256")
    if not all(identity) or (blocking.get("image_version"), blocking.get("image_sha256")) != identity:
        return deny("阻断问题确认未绑定当前图片版本及身份")
    evidence = blocking.get("evidence")
    if not isinstance(evidence, str) or not evidence.strip():
        return deny("缺少本工作树内实际新尺度完整审核证据")
    path = (root / evidence).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return deny("新尺度审核证据必须在本工作树内真实可读")
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return deny("无法读取实际新尺度审核JSON证据")
    if (not isinstance(review, dict) or review.get("image_id") != image_id
            or review.get("policy_version") != READER_IMPACT_POLICY or review.get("opened_image") is not True
            or (review.get("image_version"), review.get("image_sha256")) != identity
            or review.get("outcome") not in ("fail", "uncertain") or critical_review_errors(review)):
        return deny("证据不是当前图片的新尺度完整实际未通过审核")
    if not (any(issue.get("severity") == "blocking" for issue in review["issues"])
            or any(check.get("severity") == "blocking" and check.get("result") in {"fail", "uncertain"}
                   for check in review["challenge_checks"])):
        return deny("实际审核只有非阻断问题，不能据此继续返修")
    change = request.get("prompt_change")
    if (request.get("policy_version") != READER_IMPACT_POLICY or not isinstance(change, dict)
            or (change.get("input_version"), change.get("input_sha256")) != identity):
        return deny("拟发请求须采用新尺度，并与实读证据的输入版本及身份一致")
    return []


def base_expression_prompt_errors(root, image, request):
    if not use_presentation_switch(image, root=root):
        return []
    batch = image.get("review_batch") or {}
    iteration = image.get("presentation_iteration") or {}
    if "presentation_shift" not in iteration or iteration.get("status") != "description_ready":
        return []
    if not description_change_valid(image, iteration, root):
        return ["缺少换画法的原审核及实际完整提示词证据"]
    # 合成只是同一画法的后继版本。这个画法已实发过时，候选使用针对当版问题的新词。
    description = batch.get("description_source_revision")
    same_description = {bid for bid, earlier in _same_presentation_batches(image, batch).items()
                        if earlier.get("description_source_revision") == description}
    completed = any(r.get("batch_id") in same_description and r.get("action") == "repaired"
                    and r.get("target") == "image" and r.get("tool_receipt") and r.get("completed_at")
                    for r in image.get("dot_repairs", []))
    if completed:
        return []
    try:
        proof = json.loads((root / iteration["evidence"]).read_bytes())
    except (OSError, ValueError):
        return ["首发无法核对已登记的新画法完整提示词"]
    slot = request.get("repair_candidate_slot")
    expected = proof.get("full_prompt_path"), proof.get("full_prompt_sha256")
    if slot in (2, 3):
        variants = proof.get("candidate_prompts") or {}
        variant = variants.get(str(slot), {}) if isinstance(variants, dict) else {}
        if isinstance(variant, dict) and all(text_value(variant.get(k)) for k in ("path", "sha256")):
            path = variant["path"]
            location = (root / path).resolve()
            shift = iteration["presentation_shift"]["after"]
            if repo_path(path) and location.is_relative_to(root.resolve()) and location.is_file():
                try:
                    if shift in location.read_text(encoding="utf-8"):
                        expected = path, variant["sha256"]
                except (OSError, UnicodeError):
                    pass
    if (request.get("prompt_path"), request.get("prompt_sha256")) != expected:
        return ["新画法首发须使用该候选已实际重写并登记的完整提示词"]
    return []


def load_gate_inputs(manifest, gate):
    try:
        data = json.loads(storage.read_bytes(manifest))
        if not isinstance(data, dict):
            raise ValueError("生产清单必须为 JSON 对象")
    except (ValueError, OSError) as exc:
        data, errors = {}, [f"无法读取生产清单：{exc}"]
    else:
        errors = check_manifest(data)
    history = None
    history_error = False
    if gate and "OC_DOT_PINNED_HISTORY" in os.environ:
        from pinned_historical_reads import history_from_worker
        try:
            history = history_from_worker(ROOT)
        except (OSError, ValueError) as exc:
            errors.append(f"固定历史证据无法加载：{exc}")
            history_error = True
    return data, errors, history, history_error


def prompt_gate(args, data, errors, history, *, published_lookup=None):
    detail = {}
    if args.gate == "prompt-plan" and not (args.request and args.image):
        errors.append("返修预检需要 --request 与 --image")
    if not errors:
        try:
            request = json.loads(args.request.read_text(encoding="utf-8")) if args.gate == "prompt-plan" else None
            if args.gate == "prompt-plan" and not isinstance(request, dict):
                raise ValueError("拟发请求须为 JSON 对象")
            if args.gate == "prompt-plan":
                errors.extend(reader_impact_rereview_gate(ROOT, data, args.image, request))
                images = {i["image_id"]: i for i in data["images"]}
                image = images.get(args.image, {})
                if image:
                    change = request.get("prompt_change")
                    identity = (image.get("version"), (image.get("identity") or {}).get("sha256"))
                    if isinstance(change, dict) and change.get("input_version") and change.get("input_sha256"):
                        identity = change["input_version"], change["input_sha256"]
                    errors.extend(reader_recheck_generation_errors(data, image, images, identity))
                errors.extend(base_expression_prompt_errors(ROOT, image, request))
                order_id = (image.get("review_batch") or {}).get("work_order_id")
                if order_id:
                    batch_errors, _ = batch_gate(data, "repair", args.image, root=ROOT, work_order=order_id, history=history,
                                                 published_lookup=published_lookup)
                    errors.extend(batch_errors)
                    change = request.get("prompt_change") or {}
                    workflow = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
                    orders = workflow.get("incremental_work_orders", [])
                    order = next((o for o in orders if o.get("work_order_id") == order_id), {})
                    current_round = (order.get("rounds") or [{}])[-1]
                    member = current_round.get("members", {}).get(args.image, {})
                    if (not isinstance(change, dict) or (change.get("input_version"), change.get("input_sha256")) !=
                            (member.get("image_version"), member.get("image_sha256"))):
                        errors.append("工单拟发返修必须针对当前实读版本及文件身份")
                    if not batch_errors and member.get("fresh_review_required") is True:
                        rid, bid, n = current_round["round_id"], member["batch_id"], member["round"]
                        read = next(r for r in image["dot_reviews"] if (r.get("batch_id"), r.get("round"),
                                    r.get("batch_round_id"), r.get("review_phase")) == (bid, n, rid, "deferred_replacement"))
                        if tuple(request.get(k) for k in ("target_id", "budget_id", "work_order_id", "batch_round_id",
                                "review_batch_id", "review_round", "review_evidence")) != (
                                args.image, image["review_batch"]["budget_id"], order_id, rid, bid, n, read["evidence"]):
                            errors.append("工单拟发返修须绑定同一图位、原预算、当前轮次及新完整读图凭据")
            if not errors:
                extra, detail = prompt_archive_gate(ROOT, data, view="work" if args.gate == "prompt-plan" else "remote",
                    image_id=args.image, story_id=args.story, started_at=args.started_at,
                    local_facts=args.local_facts, candidate=request, history=history,
                    work_manifest=data if args.gate == "prompt-plan" and args.manifest == MANIFEST else None)
                errors.extend(extra)
        except (OSError, ValueError) as exc:
            errors.append(f"无法读取拟发请求：{exc}")
    return errors, detail


def gate_report(gate, data, detail, errors):
    return {"ok": not errors, "gate": gate or "structure",
            "stories": len(data.get("stories", [])), "images": len(data.get("images", [])),
            **detail, "errors": errors, "visual_quality_verified_by_this_tool": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--gate", choices=["staged", "dot-review", "batch", "4k", "final", "ds-supply", "prompts", "prompt-plan"])
    parser.add_argument("--step", choices=["plan", "review", "repair", "rereview", "submit"])
    parser.add_argument("--work-order", help="指定增量返修工单（用于 batch 或 staged）")
    parser.add_argument("--story")
    parser.add_argument("--image")
    parser.add_argument("--started-at", help="只回读该图的一个实际请求")
    parser.add_argument("--local-facts", type=Path, action="append", default=[], help="并入 Dot 在途账本，可多次传入")
    parser.add_argument("--request", type=Path, help="拟发的返修请求 JSON，仅用于 prompt-plan，不登记调用")
    args = parser.parse_args(argv)
    if args.work_order is not None and args.gate not in {"batch", "staged"}:
        parser.error("--work-order 仅适用于 batch 或 staged")
    data, errors, history, history_error = load_gate_inputs(args.manifest, args.gate)
    detail = {}
    if not errors and args.gate == "batch":
        errors, detail = batch_gate(data, args.step or "plan", args.image, work_order=args.work_order, history=history)
    elif not errors and args.gate == "staged":
        errors += staged_gate(data, ROOT, work_order=args.work_order, history=history)
    elif not errors and args.gate == "dot-review":
        image = next((i for i in data["images"] if i["image_id"] == args.image), None)
        if image is None:
            errors.append("找不到待核对图片")
        elif os.environ.get("OC_DOT_REPAIR_CACHE") and (image.get("path") or "").startswith(".cache/dot-private/"):
            from Dot审核身份 import private_review_root
            try:
                with private_review_root(ROOT, data, image) as original_root:
                    errors += identity_errors(image, original_root)
            except (ValueError, OSError, KeyError, TypeError) as exc:
                errors.append(f"当版私档原件验收失败：{exc}")
            errors += image_record_errors(data, image, root=ROOT)
        else:
            errors += image_gate(data, image, ROOT, require_main=False)
    elif not errors and args.gate in {"4k", "final"}:
        errors += story_gate(data, args.story or "", ROOT, final=args.gate == "final")
    elif not errors and args.gate == "ds-supply":
        errors, detail = ds_supply_gate(data, ROOT)
    if args.gate in {"prompts", "prompt-plan"}:
        errors, detail = prompt_gate(args, data, errors, history)
    elif data.get("daily_production_policy", {}).get("prompt_archive") and (
            args.gate in {"staged", "dot-review", "4k", "final"}
            or args.gate == "batch" and args.step in {"rereview", "submit"}):
        require_review = args.gate in {"dot-review", "final", "4k"}
        if args.gate == "batch" and args.step == "submit":
            require_review = set(detail.get("recheck_image_ids", []))
        if not history_error and (not errors or args.work_order is None):
            scope = None
            if args.work_order:
                orders = data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"]
                scope = set(next(o["image_ids"] for o in orders if o["work_order_id"] == args.work_order))
                detail["work_order_id"] = args.work_order
                detail["archive_image_ids"] = sorted(scope)
            whole_scope = scope is not None or args.gate == "staged"
            extra, _ = prompt_archive_gate(ROOT, data, view="staged" if args.gate == "staged" else "work",
                image_ids=scope, image_id=None if whole_scope else args.image, story_id=None if whole_scope else args.story,
                require_review=require_review,
                historical_repairs=recovered_historical_repairs(data, ROOT, history=history) if require_review else None,
                history=history)
            errors.extend(extra)
    print(json.dumps(gate_report(args.gate, data, detail, errors), ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
