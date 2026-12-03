#!/usr/bin/env python3
"""从真实工单、轮次和调用事实列出同次唤醒可处理的页，仅作计划。"""
import argparse
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path

from 漫画提示词留档 import MANIFEST_PATH, repo_path, rows_from, signature, timestamp
from 漫画生产清单 import ROOT, batch_gate, check_manifest, formal_reviews, work_order_read_stages


def repository_file(root, name):
    if not repo_path(name) or not (path := (root / name).resolve()).is_relative_to(root.resolve()):
        raise ValueError("生产记录缺少仓库内路径")
    return path


def read_facts(path):
    return [row for _, row in rows_from(path.read_bytes(), str(path))]


def page_ledger(image, budget, rows):
    """旧篇级预算的终态可能只有原 budget_id/attempt，用这对键关联启动。"""
    iid = image["image_id"]
    config = budget["images"][iid]
    if config["budget_id"] != iid or type(config["historical_started_count"]) is not int:
        raise ValueError("单图预算身份或旧调用起点无效")
    calls = defaultdict(list)
    for row in rows:
        calls[row.get("budget_id"), row.get("attempt")].append(row)
    legacy = {(r["budget_id"], r["attempt"]) for r in config.get("legacy_request_refs", [])}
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
            round_calls.append(start[0])
            if end and attempt > last_terminal.get("attempt", 0):
                last_terminal = {k: end[0][k] for k in ("attempt", "state", "image_version", "sha256") if k in end[0]}
        if not end:
            inflight.append({k: start[0].get(k) for k in ("budget_id", "attempt", "started_at", "image_version")})
    previous = config["historical_started_count"]
    if sorted(own) != list(range(previous + 1, previous + 1 + len(own))):
        raise ValueError("逐图账本与历史预算起点不连续")
    if len(legacy) != previous or not legacy.issubset(calls):
        raise ValueError("旧篇级预算与单图启动凭据不齐")
    return {"used": previous + len(own), "limit": config["total_authorized_requests"], "inflight": inflight,
            "latest_terminal": last_terminal, "source": budget["request_fact_source"]}, round_calls


def queue(data, root, work_order=None, round_id=None, local_facts=()):
    errors = check_manifest(data)
    if errors:
        raise ValueError("；".join(errors))
    workflow = data["schedule"]["dot"]["batch_workflow"]
    handoff = data.get("github_scheduled_handoff") or {}
    orders = {o["work_order_id"]: o for o in workflow.get("incremental_work_orders", [])}
    if work_order is None and handoff.get("handoff_id") in orders:
        work_order = handoff["handoff_id"]
    if work_order is not None and work_order not in orders:
        raise ValueError("找不到指定的原工单")
    order = orders.get(work_order, workflow)
    waves = order.get("rounds", [])
    wave = waves[-1] if waves else {}
    rid = wave.get("round_id")
    if round_id is not None and round_id != rid:
        raise ValueError(f"指定轮次已过期或不属于该工单，登记的最新轮为 {rid}")
    images = {image["image_id"]: image for image in data["images"]}
    result = {"ok": True, "send_authorized": False, "cycle_id": workflow["cycle_id"], "work_order": work_order,
              "round_id": rid, "pages": [], "independent": []}

    @lru_cache(maxsize=None)
    def budget_ledger(name):
        budget = json.loads(repository_file(root, name).read_bytes())
        rows = read_facts(repository_file(root, budget["request_fact_source"]))
        if local_facts:
            # 同一事实可以同时来自本机和 Git。不同内容的同号启动由 page_ledger 拦住。
            rows = list({signature(r): r for r in [*rows, *local_facts]}.values())
        return budget, rows

    def ledger_for(image):
        try:
            return page_ledger(image, *budget_ledger(image.get("native_budget_source")))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return {"error": str(exc)}, []

    def gate(step):
        return batch_gate(data, step, root=root, work_order=work_order)

    # 清单登记的其他原稿可独立对账；不借本工单批次排它们的调用或重开审核。
    for iid in handoff.get("existing_work_image_ids", []):
        if iid in order.get("image_ids", wave.get("members", {})):
            continue
        image = images[iid]
        resume = image.get("scheduled_resume") or {}
        ledger, _ = ledger_for(image)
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
        if plan.get("suggested_blocked"):
            result["suggested_blocked"] = plan["suggested_blocked"]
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
        ledger, calls = ledger_for(image)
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
            else:
                row.update(action="verify_registered_review", evidence=read.get("evidence"))
        elif fix:
            row.update(action="verify_disposition", disposition=fix.get("action"), evidence=fix.get("evidence"))
        elif iid in detail["repair_image_ids"]:
            round_start = timestamp(wave.get("opened_at"))
            actual = [r for r in calls if r.get("batch_round_id") == rid or (
                not r.get("batch_round_id") and round_start and timestamp(r.get("started_at"))
                and timestamp(r["started_at"]) >= round_start)]

            if actual:
                row.update(action="reconcile_actual_call", attempts=[r["attempt"] for r in actual])
            elif ledger["used"] >= ledger["limit"]:
                row["action"] = "record_exhausted_budget"
            else:
                row.update(action="prepare_batch_preflight", review_evidence=read.get("evidence"))
        else:
            row.update(action="record_disposition", outcome=read.get("outcome"))
    if (stage == "rereview" and not problems and not detail["pending_rereview_image_ids"]
            and not any(p["ledger"].get("error") or p["ledger"].get("inflight") for p in result["pages"]
                        if p["action"] != "blocked")):
        result["next_gate"] = {"gate": "batch", "step": "submit", **({"work_order": work_order} if work_order else {})}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-order", help="增量工单 ID，默认沿用清单的现行交接")
    parser.add_argument("--round-id", help="预期的最新冻结轮，已换轮则报错")
    parser.add_argument("--local-facts", type=Path, action="append", default=[], help="合并本机尚未上传的真实调用事实 JSONL")
    args = parser.parse_args()
    try:
        local = [row for path in args.local_facts for row in read_facts(path)]
        data = json.loads((ROOT / MANIFEST_PATH).read_bytes())
        result = queue(data, ROOT, args.work_order, args.round_id, local)
    except (OSError, TypeError, ValueError, KeyError) as exc:
        result = {"ok": False, "send_authorized": False, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
