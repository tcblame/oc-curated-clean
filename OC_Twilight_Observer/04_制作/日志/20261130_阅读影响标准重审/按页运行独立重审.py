#!/usr/bin/env python3
"""独立完整读一张原图，可附一张登记的诊断图或批准参考；不生图。"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import threading
import time

CATEGORIES = {"identity_outfit", "anatomy_position", "exact_text", "balloons_reading", "continuity_regression"}
LOCK = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def valid_report(report, card):
    if not isinstance(report, dict):
        return False
    if (report.get("image_id") != card["image_id"] or report.get("image_version") != card["version"]
            or report.get("policy_version") != "reader-impact-v1"
            or set(report.get("checked_categories", [])) != CATEGORIES
            or not report.get("observations") or not report.get("challenge_checks")
            or len(report.get("reading_summary", "")) < 12
            or report.get("outcome") not in {"pass", "fail", "uncertain"}):
        return False
    for field in ("issues", "challenge_checks"):
        if not isinstance(report.get(field), list):
            return False
        for issue in report[field]:
            if (issue.get("severity") not in {"blocking", "advisory"}
                    or not isinstance(issue.get("reader_impact"), str)):
                return False
            if issue["severity"] == "blocking" and not issue["reader_impact"].strip():
                return False
    blocking = any(x["severity"] == "blocking" for x in report["issues"])
    blocking |= any(x["severity"] == "blocking" and x.get("result") != "pass" for x in report["challenge_checks"])
    if "specific_checks" in card:
        details = report.get("legacy_issue_assessments")
        expected = {x["group_id"] for x in card["specific_checks"]}
        if (not isinstance(details, list) or len(details) != len(expected)
                or {x.get("group_id") for x in details} != expected):
            return False
        for item in details:
            if (item.get("finding") not in {"not_present", "present_nonblocking", "present_blocking", "uncertain"}
                    or item.get("severity") not in {"blocking", "advisory"}
                    or any(not isinstance(item.get(k), str) or not item[k].strip()
                           for k in ["location", "observation", "reader_impact"])):
                return False
            if item["finding"] == "present_blocking" and item["severity"] != "blocking":
                return False
            blocking |= item["severity"] == "blocking" and item["finding"] in {"present_blocking", "uncertain"}
    return not (report["outcome"] == "pass" and blocking)


def extract_report(events, card):
    thread_id, reports, errors = None, [], []
    for line in events.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
        if event.get("type") in {"turn.failed", "error"}:
            errors.append(event)
        item = event.get("item") or {}
        if item.get("type") == "agent_message":
            try:
                candidate = json.loads(item.get("text", ""))
            except ValueError:
                continue
            if valid_report(candidate, card):
                reports.append(candidate)
    return thread_id, reports[0] if reports else None, errors


def review_prompt(card, policy, round_number):
    # Lineage and edit receipts belong in the ledger, not in a blind reader's input.
    visible = {k: v for k, v in card.items() if k in {
        "image_id", "story_id", "title", "page", "version", "image_path", "image_sha256",
        "beat", "appearance", "panels", "previous_beat", "next_beat", "approved_story_prose",
        "continuity_guidance", "policy_version", "specific_checks", "neighbor_visual_state"}}
    extra = ("附加检查卡中每个group_id须在legacy_issue_assessments逐项记录当前图实际所见。"
             "not_present是这版未见所指疑点，present_nonblocking是有细节差异但未妨碍阅读；"
             "只有具体影响阅读或用户明确不可错项才present_blocking。普通疑点可uncertain+advisory。"
             "这些是中性检查对象，没有旧评分；不可只复述卡片作观察。邻页状态是当版像素实读的事实摘要，不含通过与否。\n"
             if card.get("specific_checks") else "")
    diagnostic = card.get("diagnostic_inputs", [])
    references = card.get("approved_reference_inputs", [])
    image_brief = ("图1是当前完整原图，图2是用户批准的未央normal v002完整内容参考缩略图，只用于身份比对；不要求画风、姿势、服装及像素相同。先完整自然读图1，再核身份参考；参考不能代替整页五类覆盖。"
                   if references else "图1是当前完整原图，图2是同一未改变文件的只读诊断裁切。先完整自然读图1，再用图2核实具体疑点；裁切不能代替整页及五类覆盖。"
                   if diagnostic else "唯一原图已作为本次新会话图像附件提供。")
    diagnostic_brief = ("\n诊断附图用途：" + json.dumps([{k: d[k] for k in ["check_id", "source_xyxy", "purpose"]}
                                                      for d in diagnostic], ensure_ascii=False) + "\n") if diagnostic else ""
    return ("你只负责一个页位、一次完整独立审核。" + image_brief +
            "直接完整读附件，不要再view_image或读取其他图，不要调用工具、联网、委派、查KB或写文件。"
            "先从第一格自然读到最后一格，再核下方资料。旧评分和旧Prompt未提供，不要猜旧结论。"
            "必须逐格记录实际可见动作及对白归属，完整覆盖五类；至少给五项有实际所见的challenge_checks。"
            "不是强迫找错，存在明确硬伤就fail，只有advisory可pass。不能把内容卡复述为看图证据。"
            "审核一次原图后只输出完整JSON报告，不需自动换会话或另开任务。\n"
            "Treat KB hints as historical leads and verify them against current evidence.\n"
            "Do not run personal-kb scripts. Use only KB hints provided by the parent; the parent owns retrieval routing and final hint selection, adoption, heating, writes, and closeout.\n"
            "KB hints: none. Ambient memory is not visual evidence.\n"
            + f"本次独立确认轮次：{round_number}。\n" + policy + "\n" + extra + diagnostic_brief + "功能卡：\n"
            + json.dumps(visible, ensure_ascii=False) + "\n输出符合Schema的中文JSON，勿附完成宣告。")


def passed_streak(output, card, before_round):
    streak = 0
    confirmation_card = {k: v for k, v in card.items() if k != "specific_checks"}
    for number in range(1, before_round):
        path = output / f"第{number:02d}轮" / card["image_id"] / "完整审核.json"
        if not path.exists():
            continue
        report = json.loads(path.read_text())
        if not valid_report(report, confirmation_card):
            streak = 0
            continue
        streak = streak + 1 if report["outcome"] == "pass" else 0
    return streak


def run_one(card, args, policy):
    label = "独立主复核" if args.phase == "main" else f"第{args.round:02d}轮"
    folder = args.output / label / card["image_id"]
    if args.phase == "main":
        folder /= card["version"]
        if card.get("main_review_epoch"):
            folder /= f"复核{card['main_review_epoch']:02d}"
    report_path = folder / "完整审核.json"
    if report_path.exists():
        previous = json.loads(report_path.read_text())
        if valid_report(previous, card):
            return card["image_id"], previous["outcome"], "reused_actual_receipt"
        raise RuntimeError(f"已有不完整报告，不覆盖或自动重发：{report_path}")
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "派发.json").exists():
        prior_dispatch = json.loads((folder / "派发.json").read_text())
        prior_events = folder / "事件.jsonl"
        if prior_events.exists():
            thread_id, recovered, errors = extract_report(prior_events, card)
            terminal = any(json.loads(line).get("type") == "turn.completed" for line in prior_events.read_text().splitlines() if line.strip())
            if recovered is not None and terminal:
                prior_dispatch.update(thread_id=thread_id, state="complete", completed_at=datetime.fromtimestamp(prior_events.stat().st_mtime, timezone.utc).isoformat(), recovered_after_controller_exit=True)
                recovered["execution"] = {**prior_dispatch, "events": str(prior_events)}
                save(report_path, recovered)
                save(folder / "派发.json", prior_dispatch)
                return card["image_id"], recovered["outcome"], "recovered_original_terminal_receipt"
        return card["image_id"], "blocked", "existing_dispatch_needs_reconciliation"
    try:
        claim = os.open(folder / "派发.claim", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(claim)
    except FileExistsError:
        return card["image_id"], "blocked", "another_dispatch_owner"
    stat = Path(card["image_path"]).stat()
    if (stat.st_size, stat.st_mtime_ns) != (card["bytes"], card["mtime_ns"]):
        return card["image_id"], "blocked", "frozen_original_changed"
    diagnostic = card.get("diagnostic_inputs", [])
    references = card.get("approved_reference_inputs", [])
    if len(diagnostic) + len(references) > 1:
        raise ValueError("本轮每页最多附一张已登记的必要诊断图或批准身份参考")
    for detail in diagnostic:
        ds = Path(detail["path"]).stat()
        if (detail["source_sha256"] != card["image_sha256"]
                or (ds.st_size, ds.st_mtime_ns) != (detail["bytes"], detail["mtime_ns"])):
            raise ValueError("诊断裁切身份或同源绑定已变：" + card["image_id"])
    for detail in references:
        rs = Path(detail["path"]).stat()
        source = Path(detail["approved_original_path"]).stat()
        if (detail.get("role") != "approved_identity_reference_complete_content_preview"
                or (rs.st_size, rs.st_mtime_ns) != (detail["bytes"], detail["mtime_ns"])
                or (source.st_size, source.st_mtime_ns) != (detail["approved_original_bytes"], detail["approved_original_mtime_ns"])):
            raise ValueError("批准参考或完整内容缩略图登记已变：" + card["image_id"])
    supplementary = diagnostic + references
    if (stat.st_size + sum(d["bytes"] for d in supplementary)) * 4 / 3 >= 6 * 1024 * 1024:
        raise ValueError("本上下文图像输入将超过6MiB预算")
    metadata = {"image_id": card["image_id"], "version": card["version"], "sha256": card["image_sha256"],
                "round": args.round, "phase": args.phase, "main_review_epoch": card.get("main_review_epoch", 0),
                "policy_version": "reader-impact-v1", "started_at": now(),
                "read_method": "single_initial_original_image_attachment", "image_path": card["image_path"],
                "requested_model": "gpt-6-luna", "reasoning_effort": "max", "state": "dispatching"}
    metadata.update(image_input_count=1 + len(supplementary), diagnostic_inputs=diagnostic,
                    approved_reference_inputs=references)
    save(folder / "派发.json", metadata)
    prompt = review_prompt(card, policy, args.round)
    (folder / "审核输入.txt").write_text(prompt)
    command = ["codex", "exec", "--cd", str(args.repo), "--sandbox", "read-only", "--model", "gpt-6-luna",
               "-c", 'model_reasoning_effort="max"', "-c", "features.hooks=false", "-c", "features.apps=false",
               "-c", "features.remote_plugin=false", "--output-schema", str(args.output / ("主复核Schema.json" if args.phase == "main" else "单页审核Schema.json")),
               "--json", "--output-last-message", str(folder / "最后消息.json"), "--image", card["image_path"]]
    for detail in supplementary:
        command += ["--image", detail["path"]]
    command += ["-"]
    # Per-process flags only: one original image, no cross-turn picture accumulation or hook continuation.
    with (folder / "事件.jsonl").open("wb") as stdout, (folder / "错误.txt").open("wb") as stderr:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, start_new_session=True)
        metadata.update(pid=process.pid, state="running")
        save(folder / "派发.json", metadata)
        try:
            process.communicate(prompt.encode(), timeout=args.timeout)
        except subprocess.TimeoutExpired:
            # A live request is preserved rather than silently duplicated.
            metadata.update(state="timeout_live_request", completed_at=now())
            save(folder / "派发.json", metadata)
            return card["image_id"], "blocked", "timeout_live_request"
    thread_id, report, errors = extract_report(folder / "事件.jsonl", card)
    metadata.update(thread_id=thread_id, exit_code=process.returncode, completed_at=now())
    if report is None:
        metadata.update(state="no_complete_report", errors=errors)
        save(folder / "派发.json", metadata)
        return card["image_id"], "blocked", "no_complete_report"
    report["execution"] = {**metadata, "state": "complete", "events": str(folder / "事件.jsonl")}
    save(report_path, report)
    metadata["state"] = "complete"
    save(folder / "派发.json", metadata)
    return card["image_id"], report["outcome"], "new_independent_read"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--round", type=int, required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--roster", type=Path, help="显式当前版本清单；旧冻结清单不覆盖")
    parser.add_argument("--phase", choices=["confirmation", "main"], default="confirmation")
    parser.add_argument("--include-image", action="append", default=[], help="显式限定本次图位，仍要求真实逐图阅读")
    parser.add_argument("--progress-label", help="独立调度批的进度文件名，不改变图位/版本/审核证据路径")
    args = parser.parse_args()
    cards = json.loads((args.roster or args.output / "冻结74页清单.json").read_text())["pages"]
    policy = (args.output / "本轮审核尺度.txt").read_text()
    if args.phase == "main":
        cards = [c for c in cards if passed_streak(args.output, c, args.round) >= 3]
    elif args.round > 1:
        selected = []
        for card in cards:
            prior = args.output / f"第{args.round - 1:02d}轮" / card["image_id"] / "完整审核.json"
            plan_path = args.output / "重审轮次安排.json"
            plan = json.loads(plan_path.read_text()) if plan_path.exists() else {}
            disputed = ((args.round == 2 and card["image_id"] in plan.get("recheck_without_generation", []))
                        or card["image_id"] in plan.get("recheck_rounds", {}).get(str(args.round), []))
            repaired = (plan.get("new_pixels_start_rounds", {}).get(card["image_id"]) == args.round
                        or args.round == 2 and card["image_id"] in plan.get("confirmed_new_pixels", []))
            if repaired:
                if not card.get("actual_repair_receipt") or not Path(card["actual_repair_receipt"]).is_file():
                    raise ValueError("新图缺少真实工具回执：" + card["image_id"])
                selected.append(card)
            elif prior.is_file():
                report = json.loads(prior.read_text())
                if valid_report(report, card) and (report["outcome"] == "pass" or disputed):
                    selected.append(card)
        cards = [c for c in selected if passed_streak(args.output, c, args.round) < 3]
    if args.include_image:
        cards = [c for c in cards if c["image_id"] in set(args.include_image)]
    if args.limit is not None:
        cards = cards[:args.limit]
    label = "独立主复核" if args.phase == "main" else f"第{args.round:02d}轮"
    progress_label = args.progress_label or label
    states = {"round": args.round, "phase": args.phase, "roster": str(args.roster or args.output / "冻结74页清单.json"), "started_at": now(), "pid": os.getpid(), "target_count": len(cards), "results": {}}
    save(args.output / f"{progress_label}_进度.json", states)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(run_one, card, args, policy): card["image_id"] for card in cards}
        for future in as_completed(pending):
            image_id = pending[future]
            try:
                _, outcome, method = future.result()
                item = {"outcome": outcome, "method": method, "at": now()}
            except Exception as exc:
                item = {"outcome": "blocked", "reason": type(exc).__name__ + ": " + str(exc), "at": now()}
            with LOCK:
                states["results"][image_id] = item
                save(args.output / f"{progress_label}_进度.json", states)
            print(json.dumps({"image_id": image_id, **item}, ensure_ascii=False), flush=True)
    states["completed_at"] = now()
    save(args.output / f"{progress_label}_进度.json", states)


if __name__ == "__main__":
    main()
