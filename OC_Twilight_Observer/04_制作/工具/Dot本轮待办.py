#!/usr/bin/env python3
"""从真实工单、轮次和调用事实列出同次唤醒可处理的页，仅作计划。"""
import argparse
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re

from 漫画提示词留档 import (MANIFEST_PATH, REPAIR_CANDIDATE_COUNT, effective_candidate_fact,
                      repair_candidate_group, repo_path, rows_from, signature, timestamp)
from 漫画清单存储 import read_bytes
from 漫画生产清单 import (ROOT, batch_gate, check_manifest, formal_reviews, identity_errors,
                      pending_base_publications, published_versions, reader_recheck_generation_errors,
                      reader_recheck_image_status, reader_recheck_newer_candidates, reader_recheck_release_errors,
                      reader_recheck_status, thresholds_are_advisory, unlimited_image_authorized_at, work_order_read_stages)


def repository_file(root, name):
    if not repo_path(name) or not (path := (root / name).resolve()).is_relative_to(root.resolve()):
        raise ValueError("生产记录缺少仓库内路径")
    return path


def read_facts(path):
    return [row for _, row in rows_from(path.read_bytes(), str(path))]


def page_ledger(image, budget, rows, *, root=ROOT):
    """旧篇级预算的终态可能只有原 budget_id/attempt，用这对键关联启动。"""
    iid = image["image_id"]
    config = budget["images"][iid]
    if config["budget_id"] != iid or type(config["historical_started_count"]) is not int:
        raise ValueError("单图预算身份或旧调用起点无效")
    calls = defaultdict(list)
    effective_rows = [effective_candidate_fact(row) for row in rows]
    for row in effective_rows:
        calls[row.get("budget_id"), row.get("attempt")].append(row)
    legacy = {(r["budget_id"], r["attempt"]) for r in config.get("legacy_request_refs", [])}
    selected = {r.get("started_at") for r in image.get("dot_repairs", [])
                if r.get("action") == "repaired" and r.get("target") == "image"}
    selected_groups = {repair_candidate_group(r) for r in effective_rows if r.get("target_id") == iid
                       and r.get("state") == "started" and r.get("repair_candidate_slot")
                       and r.get("started_at") in selected}
    own, inflight, last_terminal, round_calls = [], [], {}, []
    for (bid, attempt), events in calls.items():
        if bid != iid and (bid, attempt) not in legacy and not any(r.get("target_id") == iid for r in events):
            continue
        if type(attempt) is not int or attempt < 1:
            raise ValueError("调用次数缺失，须核对原账本")
        start = [r for r in events if r.get("state") == "started"]
        end = [r for r in events if r.get("state") in ("completed", "failed")]
        if (len(start) != 1 or len(end) > 1 or len(start) + len(end) != len(events)
                or any(r.get("target_id") not in (None, iid) for r in events)
                or (end and start[0].get("started_at") and end[0].get("started_at")
                    and start[0]["started_at"] != end[0]["started_at"])):
            raise ValueError(f"{bid}/{attempt} 的启动与终态不一致，须核对原账本")
        if bid == iid:
            own.append(attempt)
            call = start[0]
            round_calls.append({**call, "terminal": end[0]} if end else call)
            discarded = (call.get("repair_candidate_slot") and repair_candidate_group(call) in selected_groups
                         and call.get("started_at") not in selected)
            if end and not discarded and attempt > last_terminal.get("attempt", 0):
                last_terminal = {k: end[0][k] for k in ("attempt", "state", "image_version", "sha256") if k in end[0]}
        if not end:
            inflight.append({k: start[0].get(k) for k in ("budget_id", "attempt", "started_at", "image_version")})
    previous = config["historical_started_count"]
    if sorted(own) != list(range(previous + 1, previous + 1 + len(own))):
        raise ValueError("逐图账本与历史预算起点不连续")
    if len(legacy) != previous or not legacy.issubset(calls):
        raise ValueError("旧篇级预算与单图启动凭据不齐")
    summary = {"used": previous + len(own), "limit": config["total_authorized_requests"], "inflight": inflight,
               "latest_terminal": last_terminal, "source": budget["request_fact_source"]}
    authorized = unlimited_image_authorized_at(image, root=root)
    if authorized:
        summary["unlimited_authorized_at"] = authorized.isoformat()
    if thresholds_are_advisory(image) or authorized:
        # 原累计额度保留给旧账核对；实际拟发仍要求原图位连续次数和无在途。
        summary["historical_limit_only"] = True
    return summary, round_calls


def budget_blocks_attempt(ledger):
    return ledger.get("historical_limit_only") is not True and ledger["used"] >= ledger["limit"]


def attempt_preflight_error(ledger, request):
    """仍要求唯一连续次数和无在途；换画法由正式批次和提示词门禁检查。"""
    attempt = request.get("attempt")
    if (ledger.get("error") or ledger["inflight"] or type(attempt) is not int
            or attempt != ledger["used"] + 1 or budget_blocks_attempt(ledger)):
        return "拟发次数、预算或在途不符"
    return None


def validated_workflow(data):
    errors = check_manifest(data)
    if errors:
        raise ValueError("；".join(errors))
    workflow = data["schedule"]["dot"]["batch_workflow"]
    orders = {o["work_order_id"]: o for o in workflow.get("incremental_work_orders", [])}
    return workflow, orders


def ledger_reader(root, images, local_facts):
    @lru_cache(maxsize=None)
    def budget_ledger(name):
        budget = json.loads(repository_file(root, name).read_bytes())
        rows = read_facts(repository_file(root, budget["request_fact_source"]))
        if local_facts:
            # 同一事实可以同时来自本机和 Git。不同内容的同号启动由 page_ledger 拦住。
            rows = list({signature(r): r for r in [*rows, *local_facts]}.values())
        return budget, rows

    @lru_cache(maxsize=None)
    def ledger_for(iid):
        image = images[iid]
        try:
            return page_ledger(image, *budget_ledger(image.get("native_budget_source")), root=root)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return {"error": str(exc)}, []

    return ledger_for


def comparison_assets(image):
    current = {**(image.get("identity") or {}), "version": image.get("version"), "path": image.get("path")}
    candidate = image.get("work_order_candidate")
    return [candidate, current] if candidate else [current]


def recorded_comparison_refs(root, image, issue):
    """Recover legacy comparison inputs using the issue's actual read and frozen input fingerprints."""
    if not str(issue.get("prompt_problem_key", "")).startswith("continuity:"):
        return None, []
    read = next((r for r in image.get("dot_reviews", []) if r.get("evidence") == issue.get("evidence")
                 and r.get("image_version") == issue.get("version")), {})
    inputs = read.get("input_manifest") or {}
    target = inputs.get("target") or {}
    path = inputs.get("acceptance_path")
    if (not path or target.get("image_id") != image["image_id"] or not target.get("sha256")
            or target.get("sha256") != read.get("image_sha256")):
        return None, []
    try:
        acceptance = json.loads(repository_file(root, path).read_bytes())
        frozen = acceptance["frozen_identity"]
        if (frozen["version"], frozen["sha256"]) != (issue["version"], target["sha256"]):
            return None, []
        refs = acceptance["image_input_bytes"]
        return path, [(name, ref["sha256"]) for name, ref in refs.items()
                      if re.fullmatch(r"neighbor[0-9]*[.]png", name)
                      and isinstance(ref, dict) and isinstance(ref.get("sha256"), str)
                      and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])]
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return None, []


def comparison_reader(data, root, images, ledger_for):
    issues_by_image = defaultdict(list)
    story_pages = {story["story_id"]: story.get("base_image_ids", []) for story in data["stories"]}
    for issue in data["issues"]:
        if issue.get("severity") != "blocking":
            continue
        for iid in issue.get("image_ids", []):
            resolution = issue.get("resolutions", {}).get(iid, {})
            status = resolution.get("status") or resolution.get("state") or issue.get("status") or issue.get("state")
            if status == "open":
                issues_by_image[iid].append(issue)

    @lru_cache(maxsize=None)
    def source(iid, digest=None):
        if iid not in images:
            return {"image_id": iid, "image_sha256": digest, "status": "unresolved_identity"}
        image = images[iid]
        assets = [asset for asset in comparison_assets(image) if digest is None or asset.get("sha256") == digest]
        asset = assets[0] if assets else {}
        declared = asset.get("sha256")
        result = {"image_id": iid, "image_version": asset.get("version"), "image_sha256": declared or digest,
                  "path": asset.get("path"), "status": "unresolved_identity"}
        if not digest:
            ledger, _ = ledger_for(iid)
            if ledger.get("error"):
                return {**result, "status": "ledger_error"}
            if ledger["inflight"]:
                return {**result, "status": "inflight"}
            terminal = ledger["latest_terminal"]
            if (terminal.get("state") == "completed" and terminal.get("image_version")
                    and terminal["image_version"] not in {a.get("version") for a in assets}):
                return {**result, "status": "pending_registration"}
        if result["image_version"] and re.fullmatch(r"[0-9a-f]{64}", declared or ""):
            # A published copy and the work original may both identify the same pixels.
            for alternative in assets:
                if (alternative.get("version"), alternative.get("sha256")) != (result["image_version"], declared):
                    continue
                try:
                    path = repository_file(root, alternative.get("path"))
                    payload = {"version": alternative["version"], "path": alternative["path"],
                               "identity": alternative}
                    if path.is_file() and not identity_errors(payload, root):
                        return {**result, "path": alternative["path"], "status": "ready"}
                except (OSError, TypeError, ValueError):
                    continue
            result["status"] = "missing_or_changed_file"
        return result

    def attach(row):
        image = images[row["image_id"]]
        comparisons = []
        for issue in issues_by_image[row["image_id"]]:
            evidence = issue.get("evidence")
            dependencies = issue.get("dependency_image_ids")
            if isinstance(dependencies, list) and dependencies:
                sources = [source(iid) for iid in dict.fromkeys(dependencies) if isinstance(iid, str)]
            else:
                evidence, refs = recorded_comparison_refs(root, image, issue)
                sources = []
                for name, digest in refs:
                    matches = [iid for iid in story_pages.get(image.get("story_id"), [])
                               if iid != image["image_id"] and iid in images
                               and any(a.get("sha256") == digest for a in comparison_assets(images[iid]))]
                    known = source(matches[0], digest) if len(matches) == 1 else {
                        "image_sha256": digest, "status": "unresolved_identity"}
                    sources.append({**known, "input_name": name})
            if sources:
                comparisons.append({"issue_id": issue["issue_id"], "location": issue.get("location"),
                                    "reader_impact": issue.get("reader_impact"), "source_record": evidence,
                                    "sources": sources})
        if comparisons:
            row["comparison_inputs"] = comparisons
            row["comparison_instruction"] = ("先用冻结的比较原件独立核对已登记检查项，再做同版重复确认。仍须完整实读本页。"
                                             "只向审核员提供检查位置、问题和比较原件，旧裁决不作为证据。")
            if (row["action"] in ("full_review", "formal_rereview")
                    and any(entry.get("image_id") and entry["status"] != "ready"
                            for item in comparisons for entry in item["sources"])):
                row.update(action="restore_comparison_evidence", resume_when="取回并核对冻结的跨页比较原件，再接续原独立实读")

    return attach


def queue(data, root, work_order=None, round_id=None, local_facts=()):
    workflow, orders = validated_workflow(data)
    handoff = data.get("github_scheduled_handoff") or {}
    if work_order is None and handoff.get("handoff_id") in orders:
        work_order = handoff["handoff_id"]
    if work_order is not None and work_order not in orders:
        raise ValueError("找不到指定的原工单")
    images = {image["image_id"]: image for image in data["images"]}
    ledger_for = ledger_reader(root, images, local_facts)
    attach_comparisons = comparison_reader(data, root, images, ledger_for)
    return scoped_queue(data, root, workflow, orders, images, ledger_for, attach_comparisons,
                        work_order, round_id, handoff.get("existing_work_image_ids", []))


def initial_rows(data, order, root, pending, images, ledger_for):
    """只列待补首稿。批量预检负责核完整实发输入，待办不授权发图。"""
    stories = {s["story_id"]: s for s in data["stories"]}

    @lru_cache(maxsize=None)
    def items(source):
        return json.loads(repository_file(root, source).read_bytes())["items"]

    for iid in order["image_ids"]:
        if iid not in pending:
            continue
        image = images[iid]
        story = stories[image["story_id"]]
        ledger, calls = ledger_for(iid)
        row = {"image_id": iid, "story_id": image["story_id"], "kind": image["kind"],
               "ledger": ledger, "initial_draft_plan": story.get("initial_draft_plan")}
        wait = ledger_wait(ledger)
        if wait:
            row.update(wait)
        elif any((c.get("terminal") or {}).get("state") == "completed" for c in calls) or any(
                image.get(k) for k in ("identity", "path", "version", "latest_candidate_handoff")):
            row.update(action="reconcile_actual_call", resume_when="按实际原件及终态补全首稿登记，不得重发")
        elif budget_blocks_attempt(ledger):
            row.update(action="record_exhausted_budget", resume_when="核实原图位剩余额度")
        elif ledger["used"]:
            row.update(action="reconcile_ledger", resume_when="核对失败回执、实际输出和可续做依据，不重复首发")
        else:
            try:
                item = items(row["initial_draft_plan"])[iid]
                if not item.get("prompt_path") or not item.get("prompt_sha256"):
                    row.update(action="prepare_initial_prompt", resume_when="Dot 补齐整批缺失的完整拟稿及有序参考")
                else:
                    row.update(action="prepare_initial_preflight", prompt_path=item["prompt_path"],
                               image_version=item["version"], prompt_sha256=item["prompt_sha256"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                row.update(action="restore_page_evidence", resume_when=f"补齐已登记的首稿计划：{exc}")
        yield row


def review_preparation(stories, images, rows):
    """只索引不依赖成图的文字输入，不能携带旧裁决或充当实际派审。"""
    by_story = defaultdict(list)
    for row in rows:
        if row["action"] in {"prepare_initial_prompt", "prepare_initial_preflight", "prepare_batch_preflight",
                             "reconcile_inflight", "reconcile_actual_call", "record_disposition"}:
            image = images[row["image_id"]]
            by_story[image["story_id"]].append(image["image_id"])
    fields = ("story_id", "source_story", "storyboard", "task_spec", "reference_preparation_queue")
    return [{"image_ids": by_story[story["story_id"]],
             **{key: story[key] for key in fields if isinstance(story.get(key), str) and story[key]}}
            for story in stories if story["story_id"] in by_story]


def repair_issue_groups(review):
    """同一份当版实读中，给出一次处理的条目序号，回填时仍逐项保留原证据。"""
    groups = {}
    for n, issue in enumerate(review.get("issues") or []):
        if issue.get("severity") != "blocking":
            continue
        location, observation = (str(issue.get(k) or "").strip() for k in ("location", "observation"))
        # 类别和 prompt_problem_key 都可能只代表一大类问题，不能单凭它们合并。
        key = (location, observation) if location and observation else n
        groups.setdefault(key, []).append(n)
    return list(groups.values())


def scoped_queue(data, root, workflow, orders, images, ledger_for, attach_comparisons, work_order,
                 round_id=None, independent=()):
    order = orders.get(work_order, workflow)
    waves = order.get("rounds", [])
    wave = waves[-1] if waves else {}
    rid = wave.get("round_id")
    if round_id is not None and round_id != rid:
        raise ValueError(f"指定轮次已过期或不属于该工单，登记的最新轮为 {rid}")
    result = {"ok": True, "send_authorized": False, "cycle_id": order.get("cycle_id", workflow["cycle_id"]),
              "work_order": work_order,
              "round_id": rid, "pages": [], "independent": []}

    def gate(step):
        return batch_gate(data, step, root=root, work_order=work_order)

    # 清单登记的其他原稿可独立对账；不借本工单批次排它们的调用或重开审核。
    for iid in independent:
        if iid in order.get("image_ids", wave.get("members", {})):
            continue
        image = images[iid]
        resume = image.get("scheduled_resume") or {}
        ledger, _ = ledger_for(iid)
        action = "reconcile_existing_original"
        if ledger.get("error"):
            action = "reconcile_ledger"
        elif ledger["inflight"]:
            action = "reconcile_inflight"
        handover = image.get("latest_candidate_handoff") or {}
        version = resume.get("latest_known_working_version")
        evidence = handover.get("source") if version and version == handover.get("image_version") else None
        result["independent"].append({"image_id": iid, "action": action, "round_id": resume.get("work_order_id"),
                                      "ledger": ledger, "manifest_version": image["version"],
                                      "working_version": version, "evidence": evidence or resume.get("readback")})

    if not rid or wave.get("closed_at"):
        problems, plan = gate("plan")
        if problems:
            raise ValueError("；".join(problems))
        result.update(stage="plan", suggested_members=plan.get("suggested_members", {}))
        if order.get("independent_initial"):
            result.update(initial_phase=plan["initial_phase"], handoff_source=order["source_record"])
            pending = plan.get("pending_initial_image_ids", [])
            if pending:
                result.update(stage="initial", pending_initial_image_ids=pending,
                              pages=list(initial_rows(data, order, root, set(pending), images, ledger_for)))
                apply_reader_recheck_to_scope(data, result, images)
                result["review_preparation"] = review_preparation(data["stories"], images, result["pages"])
                return result
        if work_order and wave.get("closed_at"):
            sources = pending_base_publications(order, images)
            if sources:
                result["publish_base"] = {"work_order": work_order, "sources": sources}
                for iid in sources:
                    result["suggested_members"].pop(iid, None)
        if plan.get("suggested_blocked"):
            due = result.get("publish_base", {}).get("sources", {})
            result["suggested_blocked"] = {i: item for i, item in plan["suggested_blocked"].items() if i not in due}
        result["pages"] = list(planned_pages(result, images, ledger_for))
        for row in result["pages"]:
            attach_comparisons(row)
        apply_reader_recheck_to_scope(data, result, images)
        return result

    # 优先取最靠后的实际阶段；退回时仍让所有无依赖的同阶段页一起进队。
    problems, detail = gate("rereview")
    stage = "rereview"
    if problems and detail.get("rereview_phase_ready"):
        result["formal_receipt_errors"] = problems
    elif problems:
        later_problems = problems
        problems, detail = gate("repair")
        stage = "repair"
        if problems:
            later_problems = problems
            problems, detail = gate("review")
            stage = "review"
        if problems:
            raise ValueError("；".join(problems))
        result["next_stage_blockers"] = later_problems
    result["stage"] = stage
    blocked = wave.get("blocked", {})
    stages = work_order_read_stages(order, images) if work_order else {}
    for iid in sorted(wave["members"].keys() | blocked.keys()):
        image = images[iid]
        member = wave["members"].get(iid, {})
        ledger, calls = ledger_for(iid)
        row = {"image_id": iid, "batch_id": member.get("batch_id"), "round": member.get("round"), "ledger": ledger}
        result["pages"].append(row)
        bid, n = member.get("batch_id"), member.get("round")

        def this_round(record):
            return record.get("batch_id") == bid and record.get("round") == n

        read = next(filter(this_round, formal_reviews(image, stages)), {})
        fix = next(filter(this_round, image.get("dot_repairs", [])), {})
        version, sha = (fix.get("output_version"), fix.get("output_sha256")) if fix else (
            member.get("image_version"), member.get("image_sha256"))
        candidate = image.get("work_order_candidate") or {}
        row.update(image_version=version, image_sha256=sha)
        if (candidate.get("version"), candidate.get("sha256")) == (version, sha):
            row.update({k: candidate[k] for k in ("path", "bridge_id", "evidence") if k in candidate})
        elif (image.get("version"), (image.get("identity") or {}).get("sha256")) == (version, sha):
            row["path"] = image.get("path")
        if iid in blocked:
            row.update(action="blocked", blocker=blocked[iid])
        elif ledger.get("error"):
            row["action"] = "reconcile_ledger"
        elif ledger["inflight"]:
            row["action"] = "reconcile_inflight"
        elif stage == "rereview":
            if iid in detail["pending_rereview_image_ids"]:
                row.update(action="formal_rereview", review_round=n + 1)
            elif iid in detail["recorded_rereview_image_ids"]:
                row.update(action="reuse_formal_rereview", recorded=detail["recorded_rereviews"][iid])
            elif iid in detail["recheck_image_ids"]:
                row["action"] = "reconcile_formal_receipt"
            else:
                row["action"] = "no_rereview_due"
        elif stage == "review":
            if not read:
                row["action"] = "full_review"
                if member.get("fresh_review_required") is True:
                    row["review_phase"] = "deferred_replacement"
            else:
                row.update(action="verify_registered_review", evidence=read.get("evidence"))
        elif fix:
            row.update(action="verify_disposition", disposition=fix.get("action"), evidence=fix.get("evidence"))
        elif iid in detail.get("presentation_change_required_image_ids", ()):
            row.update(later_completed_output(image, member, ledger) or {
                "action": "record_presentation_change", "review_evidence": read.get("evidence"),
                "resume_when": "登记当版不放行并封原轮，再按实质不同的镜位、构图或动作拆法重写完整提示词",
            })
        elif iid in detail["repair_image_ids"] or iid in detail.get("reader_recheck_repair_blockers", {}):
            round_start = timestamp(wave.get("opened_at"))
            actual = [r for r in calls if r.get("batch_round_id") == rid or (
                not r.get("batch_round_id") and round_start and timestamp(r.get("started_at"))
                and timestamp(r["started_at"]) >= round_start)]

            followup = approved_laundry_followup(root, iid, work_order, rid, calls)
            row.update(repair_action(image, ledger, calls, actual, read.get("evidence"), approved_followup=followup))
            if row["action"] == "prepare_batch_preflight":
                row["repair_issue_groups"] = repair_issue_groups(read)
        else:
            row.update(action="record_disposition", outcome=read.get("outcome"))
        attach_comparisons(row)
    apply_reader_recheck_to_scope(data, result, images)
    if stage == "repair":
        result["review_preparation"] = review_preparation(data["stories"], images, result["pages"])
    if (stage == "rereview" and not problems and not detail["pending_rereview_image_ids"]
            and not any(p["ledger"].get("error") or p["ledger"].get("inflight") for p in result["pages"]
                        if p["action"] != "blocked")):
        result["next_gate"] = {"gate": "batch", "step": "submit", **({"work_order": work_order} if work_order else {})}
    return result


def approved_laundry_followup(root, image_id, work_order, round_id, calls):
    # 用户仅授权追加这一页的一组。原 R07 的候选与在途仍走各自已登记的轮次。
    original = "READER-20261209-LAUNDRY-P04-R07"
    if (image_id, work_order) != ("DS20261126-05-P04", "READER-20261209-LAUNDRY-P04") or round_id == original:
        return False
    if any(r.get("repair_candidate_slot") and r.get("batch_round_id") != original for r in calls):
        return False
    path = "OC_Twilight_Observer/04_制作/日志/20261209_2043洗衣P04三候选/洗衣P04_左手与后提手_追加三张_用户确认.json"
    try:
        approval = json.loads(repository_file(root, path).read_bytes())
    except (ValueError, OSError):
        return False
    return (isinstance(approval, dict) and approval.get("user_confirmed") is True
            and (approval.get("image_id"), approval.get("work_order_id"), approval.get("after_round_id"),
                 approval.get("candidate_count")) == (image_id, work_order, original, REPAIR_CANDIDATE_COUNT))


def repair_action(image, ledger, calls, actual, review_evidence, *, approved_followup=False):
    repairs = [r for r in image.get("dot_repairs", []) if r.get("target") == "image"
               and r.get("action") == "repaired" and r.get("tool_receipt") and r.get("output_sha256")
               and r.get("input_sha256") != r["output_sha256"]]
    edited_images = {r["output_sha256"] for r in repairs}
    selected = {r.get("started_at") for r in repairs}
    already_used = any(r.get("repair_candidate_slot") and r.get("started_at") in selected for r in calls)
    ready = [r for r in actual if r.get("repair_candidate_slot")
             and (r.get("terminal") or {}).get("state") == "completed"]
    slots = {r["repair_candidate_slot"] for r in ready}
    group_started = bool(actual) and all(r.get("repair_candidate_slot") for r in actual)
    needs_candidates = (image.get("kind") == "comic" and len(edited_images) >= REPAIR_CANDIDATE_COUNT
                        and (not already_used or approved_followup))
    if actual and (not group_started or len(slots) >= REPAIR_CANDIDATE_COUNT):
        result = {"action": "reconcile_actual_call", "attempts": [r["attempt"] for r in actual]}
        if group_started:
            result["repair_candidate_attempts"] = [r["attempt"] for r in ready]
        return result
    if budget_blocks_attempt(ledger):
        return {"action": "record_exhausted_budget"}
    result = {"action": "prepare_batch_preflight", "review_evidence": review_evidence}
    if group_started or needs_candidates:
        remaining = REPAIR_CANDIDATE_COUNT - len(slots)
        if not ledger.get("historical_limit_only") and ledger["limit"] - ledger["used"] < remaining:
            return {"action": "record_exhausted_budget", "resume_when": "核对本图可用额度后续做未完成候选"}
        result["repair_candidate_slot"] = next(n for n in range(1, REPAIR_CANDIDATE_COUNT + 1) if n not in slots)
        result["prior_candidate_prompts"] = [r["prompt_sha256"] for r in ready]
        result["prior_candidate_versions"] = [r["image_version"] for r in ready]
    return result


def ledger_wait(ledger):
    if ledger.get("error"):
        return {"action": "reconcile_ledger", "resume_when": "按原预算 ID 恢复完整账本并核对启动和终态"}
    if ledger["inflight"]:
        return {"action": "reconcile_inflight", "resume_when": "找到原请求对应的真实终态或取回原图并核对身份"}
    return {}


def actionable_text(image, row):
    """已授权图位以实际待办指引覆盖历史描述。"""
    if (thresholds_are_advisory(image) or row.get("ledger", {}).get("unlimited_authorized_at")) and row.get("resume_when"):
        old = row.get("next_action")
        row["next_action"] = row["resume_when"]
        if old and old != row["next_action"]:
            row["recorded_next_action"] = old
    return row


def later_completed_output(image, member, ledger):
    """已经完成的新版是对账对象，不按比它更早的冻结版排后继生成。"""
    if not member or (not thresholds_are_advisory(image) and not ledger.get("unlimited_authorized_at")):
        return {}
    terminal = ledger.get("latest_terminal") or {}
    if terminal.get("state") != "completed":
        return {}

    def ordinal(value):
        return int(value[1:]) if isinstance(value, str) and re.fullmatch(r"v[0-9]{1,9}", value) else None

    frozen, actual = ordinal(member.get("image_version")), ordinal(terminal.get("image_version"))
    if frozen is None or actual is None or actual <= frozen:
        return {}
    return {
        "action": "reconcile_actual_call",
        "actual_output": terminal,
        "resume_when": "核对比冻结版更新的已出原件、真实终态及原审核；通过正式绑定后再排后继轮，不重发旧请求",
    }


def planned_pages(scope, images, ledger_for):
    for iid, rid in scope.get("publish_base", {}).get("sources", {}).items():
        yield {"image_id": iid, "action": "publish_base", "source_round_id": rid, "ledger": ledger_for(iid)[0]}
    for iid, blocker in scope.get("suggested_blocked", {}).items():
        yield {"image_id": iid, "action": "blocked", "blocker": blocker, "ledger": ledger_for(iid)[0]}
    for iid, member in scope.get("suggested_members", {}).items():
        ledger, _ = ledger_for(iid)
        row = {"image_id": iid, **(member or {}), "ledger": ledger, "next_action": images[iid].get("next_action")}
        yield actionable_text(images[iid], {**row, **(ledger_wait(ledger) or later_completed_output(images[iid], member, ledger) or {
            "action": "prepare_next_round" if member else "restore_page_evidence",
            "resume_when": ("核对当版、跨页依赖与原裁决，通过原 plan 并冻结后继轮"
                            if member else "核对原图、处置与真实批次后再登记轮次"),
        })})


def active_story_queue(story, owned, blocked, images, ledger_for, published, *, initial_preparation=None):
    rows = []
    bases = story.get("base_image_ids", [])
    final = story.get("final_4k_image_ids", [])
    unapproved = [iid for iid in bases if iid not in published or images[iid].get("release_eligible") is not True]
    approved = len(bases) - len(unapproved)
    for iid in [*bases, *final]:
        if iid in owned:
            continue
        image = images.get(iid)
        if image is None:
            rows.append({"image_id": iid, "action": "restore_page_evidence", "resume_when": "补齐正式页表及原图记录"})
            continue
        if initial_preparation and image.get("state") == "awaiting_assets_and_new_render":
            local_targets, reference_plan = initial_preparation
            ledger, _ = ledger_for(iid) if image.get("native_budget_source") or iid in local_targets else ({}, [])
            result = ledger_wait(ledger) if ledger else {}
            if not result and ledger.get("latest_terminal", {}).get("state") != "completed":
                rows.append({
                    "image_id": iid, "state": image["state"], "ledger": ledger,
                    "action": "prepare_initial_references", "task_spec": story.get("task_spec"),
                    "reference_plan": reference_plan,
                    "resume_when": "核对本页分镜，冻结本篇衣装鞋袜、场景和道具参考，核对单图预算与在途后走首稿检查",
                })
                continue
        else:
            ledger, _ = ledger_for(iid)
            result = ledger_wait(ledger)
        if not result:
            new_presentation_policy = thresholds_are_advisory(image) or ledger.get("unlimited_authorized_at")
            if iid in published and image.get("release_eligible") is True:
                continue
            if iid in blocked:
                result = {"action": "blocked", "blocker": blocked[iid],
                          "resume_when": blocked[iid].get("resume_when")
                          or (None if new_presentation_policy else image.get("next_action"))
                          or "补齐登记的依赖及证据后重查所属工单"}
            else:
                latest = ledger["latest_terminal"]
                candidate = image.get("work_order_candidate") or {}
                handoff = image.get("latest_candidate_handoff") or {}
                known_versions = {image.get("version"), candidate.get("version"), handoff.get("image_version")}
                if latest.get("state") == "completed" and latest.get("image_version") not in known_versions:
                    result = {"action": "reconcile_actual_call", "resume_when": "取回该终态的原件并登记当版身份"}
                elif image.get("state") == "dot_review_passed_working_candidate":
                    result = {"action": "check_base_publication", "resume_when": "核原图及正式审修证据，走原候选发布门禁"}
                elif (image.get("presentation_iteration") or {}).get("status") == "pending":
                    resume = ("以同画法五张未过图或更早反复问题的独立实读为据，先封旧轮，再绑定新画法和完整提示词进入预检"
                              if new_presentation_policy else "符合原次日条件后提交真实描述迭代凭据")
                    result = {"action": "resume_description", "resume_when": resume}
                else:
                    result = {"action": "restore_page_evidence", "resume_when": "将现有原图和处置与所属正式轮次核对"}
        rows.append(actionable_text(image, {"image_id": iid, "image_version": image.get("version"),
                                            "state": image.get("state"), "ledger": ledger,
                                            "next_action": image.get("next_action"), **result}))
    progress = {"story_id": story["story_id"], "page_count": story.get("page_count"),
                "base_registered": len(bases), "base_approved_in_git": approved,
                "registered_4k": len(final), "pending_pages": rows, "next_action": story.get("next_action")}
    if any(thresholds_are_advisory(images.get(iid)) for iid in bases):
        progress["base_unapproved_image_ids"] = unapproved
        if unapproved or len(bases) != story.get("page_count"):
            progress["recorded_next_action"] = progress["next_action"]
            progress["next_action"] = "基础页尚未齐备；按未入库图位及其正式工单处理"
    if approved and approved == story.get("page_count"):
        progress["next_gate"] = {"gate": "final" if len(final) == approved else "4k", "story": story["story_id"]}
    return progress


def dispatch_plan(scopes):
    """从已过当前阶段检查的页提取候选，同页不得同时交给两个工单。"""
    actions = {
        "prepare_next_round": "round_preparation",
        "prepare_batch_preflight": "batch_preflight",
        "prepare_initial_prompt": "initial_preparation",
        "prepare_initial_preflight": "initial_preflight",
        "full_review": "parallel_review",
        "formal_rereview": "parallel_review",
    }
    by_image = defaultdict(list)
    for scope in scopes:
        if not scope["ok"]:
            continue
        # 诊断行仍显示每一页自身状态。实际派审还须等同一轮在途调用全部回收。
        waiting = any(r["ledger"].get("inflight") or r["ledger"].get("error")
                      for r in scope["pages"] if r["action"] != "blocked")
        for row in scope["pages"]:
            action = row["action"]
            if action not in actions or row["ledger"].get("error") or row["ledger"]["inflight"]:
                continue
            if scope.get("stage") == "initial":
                # 未生成的首稿只有拟稿版本，不应伪造原图摘要以通过返修检查。
                if action not in ("prepare_initial_prompt", "prepare_initial_preflight"):
                    continue
            elif not (row.get("image_version") and row.get("image_sha256")):
                continue
            by_image[row["image_id"]].append((scope, row, waiting))

    groups = {}
    conflicts = []
    for image_id, entries in by_image.items():
        if len(entries) > 1:
            conflicts.append(image_id)
            continue
        (scope, row, waiting), = entries
        if waiting and actions[row["action"]] == "parallel_review":
            continue
        key = (scope["work_order"], scope["round_id"])
        group = groups.setdefault(key, {
            "work_order": key[0], "round_id": key[1],
            "round_preparation": [], "batch_preflight": [], "parallel_review": [],
        })
        if scope.get("stage") == "initial":
            group.update(initial_phase=scope["initial_phase"], handoff_source=scope["handoff_source"])
            group.setdefault("initial_preparation", [])
            group.setdefault("initial_preflight", [])
        fields = ("image_id", "action", "batch_id", "round", "review_round", "image_version", "image_sha256",
                  "comparison_inputs", "comparison_instruction", "repair_candidate_slot",
                  "review_evidence", "repair_issue_groups",
                  "story_id", "kind", "initial_draft_plan", "prompt_path", "prompt_sha256")
        group[actions[row["action"]]].append({field: row[field] for field in fields if field in row})

    # 同一冻结轮只发一个阶段。逐笔回收实际终态，最后一张完成前不派返修候选读者。
    for scope in scopes:
        if scope["ok"] and scope.get("publish_base"):
            key = (scope["work_order"], scope["round_id"])
            groups[key] = {"work_order": key[0], "round_id": key[1], "publish_base": scope["publish_base"],
                           "round_preparation": [], "batch_preflight": [], "parallel_review": []}
            continue
        if not scope["ok"] or scope.get("stage") not in {"initial", "repair"}:
            continue
        rows = scope["pages"]
        if scope["stage"] == "initial":
            # 已绑定首审输入的图位由 plan 排除，只归集尚待登记且已出齐的原件。
            if not rows or any(r["action"] != "reconcile_actual_call"
                               or r["ledger"].get("error") or r["ledger"]["inflight"]
                               or r["ledger"]["latest_terminal"].get("state") != "completed"
                               for r in rows):
                continue
            groups[scope["work_order"], scope["round_id"]] = {
                "work_order": scope["work_order"], "round_id": scope["round_id"],
                "initial_phase": scope["initial_phase"], "handoff_source": scope["handoff_source"],
                "round_preparation": [], "batch_preflight": [], "parallel_review": [],
                "initial_preparation": [], "initial_preflight": [],
                "collect_initial_outputs": [
                    {"image_id": r["image_id"], "story_id": r["story_id"], "kind": r["kind"],
                     "ledger_source": r["ledger"]["source"], **r["ledger"]["latest_terminal"]} for r in rows],
            }
            continue
        if any(row["action"] in {"prepare_batch_preflight", "reconcile_inflight", "reconcile_ledger",
                                 "record_exhausted_budget"} for row in rows):
            continue
        completed = [r for r in rows if r["action"] == "reconcile_actual_call" and
                     r["ledger"]["latest_terminal"].get("state") == "completed" and
                     r["ledger"]["latest_terminal"].get("attempt") in r.get("attempts", ())]
        if completed:
            key = (scope["work_order"], scope["round_id"])
            group = groups.setdefault(key, {
                "work_order": key[0], "round_id": key[1],
                "round_preparation": [], "batch_preflight": [], "parallel_review": [],
            })
            group["collect_repair_outputs"] = [
                {"image_id": row["image_id"], "attempts": row.get("repair_candidate_attempts") or
                 [row["ledger"]["latest_terminal"]["attempt"]]} for row in completed]
    return {"scopes": list(groups.values()), "conflicting_image_ids": sorted(conflicts)}


def independent_initial_stories(stories, active_cycle, root, owned, blocked, images, ledger_for, published, local_facts):
    @lru_cache(maxsize=None)
    def approved_handoff(source):
        try:
            handoff = json.loads(repository_file(root, source).read_bytes())
            if isinstance(handoff, dict) and handoff.get("one_time_user_approved_early_handoff") is True:
                return handoff["cycle_id"], {row["story_id"] for row in handoff["stories"]}
        except (OSError, KeyError, TypeError, ValueError):
            pass
        return None, set()

    local_targets = {fact.get("target_id") for fact in local_facts}
    pending = []
    for story in stories:
        source = story.get("handoff_source")
        if not isinstance(source, str) or not story.get("handoff_ready") or story.get("cycle_id") == active_cycle:
            continue
        cycle, story_ids = approved_handoff(source)
        if cycle != story.get("cycle_id") or story["story_id"] not in story_ids:
            continue
        row = active_story_queue(
            story, owned, blocked, images, ledger_for, published,
            initial_preparation=(local_targets, story.get("reference_preparation_queue")),
        )
        pending.append({**row, "cycle_id": cycle, "title": story.get("title"), "handoff_source": source})
    return pending


def apply_reader_recheck_to_scope(data, scope, images):
    if not data.get("reader_recheck"):
        return
    publication = scope.get("publish_base", {}).get("sources", {})
    # 原工单的补充发布事务要求整组已验收图片，不能静默缩小原范围。
    blockers = {iid: errors for iid in publication
                if (errors := reader_recheck_release_errors(data, images[iid], images))}
    if blockers:
        scope.pop("publish_base")
        scope["reader_recheck_submit_blockers"] = blockers
    for row in scope["pages"]:
        iid, action = row["image_id"], row["action"]
        if action == "publish_base" and blockers:
            row.update(action="await_reader_recheck_publication",
                       resume_when="原工单待发布的整读问题结清后再集中入库")
            continue
        if action not in ("prepare_batch_preflight", "prepare_initial_prompt", "prepare_initial_preflight"):
            continue
        image = images[iid]
        status, page = reader_recheck_image_status(data, image, images)
        if not status:
            continue
        identity = row.get("image_version"), row.get("image_sha256")
        # 多候选返修的正式补位依旧由原轮派发；其他已出了新原件的情形先对账。
        candidates = reader_recheck_newer_candidates(
            image, *identity, None if row.get("repair_candidate_slot") else row["ledger"].get("latest_terminal"))
        if page and candidates:
            row.update(action="reconcile_reader_candidate", candidate_versions=candidates,
                       resume_when="核对冻结版之后的候选原件及实发回执，不重发")
        elif errors := reader_recheck_generation_errors(data, image, images, identity):
            row.update(action="await_reader_recheck", reader_recheck_blockers=errors,
                       resume_when="按本篇整读待办处理正文或复读，再核对原图位的实发条件")


def reader_recheck_page(page, image, ledger, work_order, text_blocked):
    """整读处置是读稿和对账入口，不派发第二份生成请求。"""
    version, digest = image.get("version"), (image.get("identity") or {}).get("sha256")
    row = {**page, "work_order": work_order, "budget_id": image.get("budget_id"),
           "current_version": version, "current_sha256": digest, "current_path": image.get("path"),
           "ledger": ledger}
    candidates = reader_recheck_newer_candidates(image, version, digest, ledger.get("latest_terminal"))
    if candidates:
        row["candidate_versions"] = candidates
    wait = ledger_wait(ledger)
    if wait:
        row.update(next_action=wait["action"], resume_when=wait["resume_when"])
    elif row.get("candidate_versions"):
        row.update(next_action="reconcile_actual_call", resume_when="先核原图位新版原件、终态及审修回执，不重发")
    elif text_blocked:
        row.update(next_action="await_story_revision", resume_when="先确认本篇现行正文和修订时间，再逐页复读")
    elif page["action"] == "repair" and digest == page["sha256"] and version == page["version"]:
        row.update(next_action="prepare_reader_repair", resume_when="复读正文、前后页和当版，按原图位工单、预算及整批门禁返修")
    elif page["action"] == "repair" and (digest == page["sha256"] or version == page["version"]):
        row.update(next_action="reconcile_actual_call", resume_when="版本与像素未同步更新，核对原件及真实调用记录")
    else:
        row.update(next_action="independent_reader_review", resume_when="按现行正文与前后页核实当版，独立复读通过后登记处置凭据")
    return row


def attach_reader_rechecks(data, progress, images, orders, ledger_for):
    if not data.get("reader_recheck"):
        return
    owners = {iid: oid for oid, order in orders.items() for iid in order["image_ids"]}
    stories = {s["story_id"]: s for s in data["stories"]}
    for row in progress:
        story = stories[row["story_id"]]
        status = reader_recheck_status(data, story, images)
        if not status:
            continue
        row["reader_recheck"] = status
        status["read_order"] = story["base_image_ids"]
        pages = []
        for page in status["pages"]:
            iid = page["image_id"]
            pages.append(reader_recheck_page(page, images[iid], ledger_for(iid)[0], owners.get(iid),
                                             status["text_blocked"]))
        status["pages"] = pages
        if status["blockers"]:
            row.pop("next_gate", None)
            row.setdefault("recorded_next_action", row["next_action"])
            row["next_action"] = ("按新分镜核对本篇人物、场景、道具与逐页拟发词，沿原工单接续"
                                  if status.get("verified_revision") and not status["text_blocked"] else
                                  "先处理整读复核中的正文和逐页待办，保留原审修记录")


AUTHOR_RECORD = "OC_Twilight_Observer/04_制作/日志/20261212_DS整读返修/续修交接/交接.json"


def storyboard_handoff_error(entry, story, status, images):
    handoff = entry["author_handoff"]
    if not isinstance(handoff, dict) or set(handoff) != {"repository", "commit", "record", "story_id", "story_sha256"}:
        return "作者交接字段缺失或格式不符"
    if handoff["repository"] != "tcblame/oc-curated" or handoff["record"] != AUTHOR_RECORD:
        return "作者交接须使用指定私库及整读交接文件"
    sid = entry["story_id"]
    if handoff["story_id"] != sid or not re.fullmatch(r"DS[0-9]{8}-[0-9]{2}", sid):
        return "作者交接须绑定本篇 DS 故事编号"
    for field, size in (("commit", 40), ("story_sha256", 64)):
        value = handoff[field]
        if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{size}}}", value) or value == "0" * size:
            return f"作者交接 {field} 须为 {size} 位小写十六进制有效值"
    if not status.get("text_blocked") or story.get("source_story") != entry["source_story"]:
        return "须核实本篇现行正文和整读修订待办"
    ids = story.get("base_image_ids")
    if (not isinstance(ids, list) or not ids or len(ids) != len(set(ids))
            or any(images.get(i, {}).get("story_id") != sid for i in ids)):
        return "作者交接缺少可核对的本篇原图位清单"


def attach_storyboard_revisions(data, progress, images, plan):
    """只派分镜准备。私库正文须由 Dot 按固定提交回读核验，不改变旧页和正文门禁。"""
    entries = [e for e in data.get("reader_recheck", {}).get("stories", []) if "author_handoff" in e]
    if not entries:
        return
    stories = {s["story_id"]: s for s in data["stories"]}
    statuses = {s["story_id"]: s["reader_recheck"] for s in progress if "reader_recheck" in s}
    plan["storyboard_revisions"] = []
    for entry in entries:
        sid = entry["story_id"]
        status = statuses.get(sid, {})
        rev = status.get("verified_revision")
        if rev and not status["text_blocked"] and status["pages"]:
            # 将实际可准备的页和先对账的页分开。接续只产生准备任务，不能作为发图许可。
            plan.setdefault("revision_visuals", []).append({
                "story_id": sid, "repository": entry["author_handoff"]["repository"], **rev,
                "prompt_binding": {"source_taskspec": rev["task_spec_path"],
                                   "source_taskspec_sha256": rev["task_spec_sha256"],
                                   "source_story_sha256": rev["story_sha256"]},
                "pages": [{"image_id": p["image_id"], "action": p["next_action"], "work_order": p["work_order"]}
                          for p in status["pages"]],
            })
        if entry["text_status"] != "revision_required":
            continue
        story = stories[sid]
        error = storyboard_handoff_error(entry, story, statuses.get(sid, {}), images)
        if error:
            plan.setdefault("storyboard_revision_blockers", {})[sid] = error
            continue
        plan["storyboard_revisions"].append({**entry["author_handoff"], "base_image_ids": story["base_image_ids"]})


def all_queues(data, root, local_facts=()):
    workflow, orders = validated_workflow(data)
    images = {image["image_id"]: image for image in data["images"]}
    ledger_for = ledger_reader(root, images, local_facts)
    attach_comparisons = comparison_reader(data, root, images, ledger_for)
    scopes = []
    for work_order in (None, *orders):
        try:
            scope = scoped_queue(data, root, workflow, orders, images, ledger_for, attach_comparisons, work_order)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            rounds = orders.get(work_order, workflow).get("rounds", [])
            wave = rounds[-1] if rounds else {}
            pages = []
            for iid in sorted(wave.get("members", {}).keys() | wave.get("blocked", {}).keys()):
                ledger, _ = ledger_for(iid)
                blocker = wave.get("blocked", {}).get(iid)
                member = wave.get("members", {}).get(iid, {})
                pages.append({"image_id": iid, **member, "ledger": ledger, **(ledger_wait(ledger) or {
                    "action": "blocked" if blocker else "reconcile_scope_gate", "blocker": blocker,
                    "resume_when": blocker.get("resume_when") if blocker else "补齐本工单门禁指出的证据后复查",
                })})
                attach_comparisons(pages[-1])
            scopes.append({"ok": False, "work_order": work_order, "round_id": wave.get("round_id"), "pages": pages,
                           "error": str(exc), "resume_when": "本工单门禁证据有变化后复查"})
            continue
        if "next_gate" in scope:
            errors, detail = batch_gate(data, "submit", root=root, work_order=work_order)
            if errors:
                scope.pop("next_gate")
                scope["submit_blockers"] = errors
            else:
                scope["submit_image_ids"] = detail["submit_image_ids"]
                if detail.get("reader_recheck_submit_blockers"):
                    scope["reader_recheck_submit_blockers"] = detail["reader_recheck_submit_blockers"]
        for row in scope["pages"]:
            if row["action"] == "blocked" and "resume_when" not in row:
                row["resume_when"] = row["blocker"].get("resume_when")
            elif "resume_when" not in row:
                row.update({k: v for k, v in ledger_wait(row["ledger"]).items() if k == "resume_when"})
        scopes.append(scope)
    owned = {row["image_id"] for scope in scopes for row in scope["pages"]}
    blocked = {row["image_id"]: row for row in workflow.get("blocked_images", [])}
    published, _ = published_versions(images, root)
    stories = [active_story_queue(story, owned, blocked, images, ledger_for, published) for story in data["stories"]
               if story.get("cycle_id") == workflow["cycle_id"]]
    independent = independent_initial_stories(
        data["stories"], workflow["cycle_id"], root, owned, blocked, images, ledger_for, published, local_facts,
    )
    # 保留三篇逐页的进度入口。独立工单是唯一派工来源，不能再从旧首稿列表领取同一页。
    for story in independent:
        order = orders.get(story["cycle_id"], {})
        if order.get("independent_initial"):
            story["work_order"] = order["work_order_id"]
            for row in story["pending_pages"]:
                if row["action"] == "prepare_initial_references":
                    row.update(action="await_initial_batch", resume_when="按本工单参考批和正页批顺序接续")
    progress = [*stories, *independent]
    attach_reader_rechecks(data, progress, images, orders, ledger_for)
    plan = dispatch_plan(scopes)
    attach_storyboard_revisions(data, progress, images, plan)
    return {"ok": True, "send_authorized": False, "cycle_id": workflow["cycle_id"],
            "scopes": scopes, "active_stories": stories, "independent_initial_stories": independent,
            "dispatch_plan": plan}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-order", help="增量工单 ID，默认沿用清单的现行交接")
    parser.add_argument("--round-id", help="预期的最新冻结轮，已换轮则报错")
    parser.add_argument("--all", action="store_true", help="列出活动批、全部原工单和已获准提前交接的独立首稿")
    parser.add_argument("--local-facts", type=Path, action="append", default=[], help="合并本机尚未上传的真实调用事实 JSONL")
    args = parser.parse_args()
    if args.all and (args.work_order or args.round_id):
        parser.error("--all 不能与 --work-order 或 --round-id 同用")
    try:
        local = [row for path in args.local_facts for row in read_facts(path)]
        data = json.loads(read_bytes(ROOT / MANIFEST_PATH))
        result = all_queues(data, ROOT, local) if args.all else queue(data, ROOT, args.work_order, args.round_id, local)
    except (OSError, TypeError, ValueError, KeyError) as exc:
        result = {"ok": False, "send_authorized": False, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
