#!/usr/bin/env python3
"""从现有生产回执读出各阶段用时，时长单位为秒，缺失凭据用 null。"""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import subprocess

from 漫画清单存储 import read_bytes

ROOT = Path(__file__).resolve().parents[3]
PRODUCTION = Path("OC_Twilight_Observer/04_制作")
LOGS = PRODUCTION / "日志"
MANIFEST = PRODUCTION / "漫画生产清单.json"


def stamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def elapsed(start, end):
    if start is None or end is None or end < start:
        return None
    return round((end - start).total_seconds(), 3)


def extrema(records, field, select):
    return select((row[field] for row in records if row[field] is not None), default=None)


def intervals(records, first, last):
    ranges = sorted((r[first], r[last]) for r in records if elapsed(r[first], r[last]) is not None)
    if not ranges:
        return {"occupied_seconds": None, "span_seconds": None}
    start, end = ranges[0]
    occupied = 0
    for next_start, next_end in ranges[1:]:
        if next_start > end:
            occupied += (end - start).total_seconds()
            start, end = next_start, next_end
        else:
            end = max(end, next_end)
    occupied += (end - start).total_seconds()
    return {
        "occupied_seconds": round(occupied, 3),
        "span_seconds": elapsed(ranges[0][0], end),
    }


def git(root, *args, allow_no_match=False):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode and (result.returncode != 1 or not allow_no_match):
        raise ValueError(result.stderr.strip() or f"git {args[0]} 执行失败")
    return result.stdout


def read_json(root, path):
    return json.loads((root / path).read_text(encoding="utf-8"))


def fact_rows(root, images):
    budgets = {i["native_budget_source"] for i in images if i.get("native_budget_source")}
    ledgers = {read_json(root, path)["request_fact_source"] for path in budgets}
    for path in sorted(ledgers):
        with (root / path).open(encoding="utf-8") as handle:
            for line, value in enumerate(handle, 1):
                if value.strip():
                    yield f"{path}:{line}", json.loads(value)


def call_records(root, facts, round_id, pages, warnings):
    groups = defaultdict(list)
    for source, row in facts:
        if row.get("batch_round_id") != round_id or row.get("target_id") not in pages:
            continue
        key = (row["target_id"], row.get("attempt"), row.get("image_version"))
        groups[key].append((source, row))
    rows = []
    for (image, attempt, version), events in groups.items():
        started = {stamp(row.get("started_at")) for _, row in events if row.get("state") == "started"}
        terminals = [(source, row) for source, row in events if row.get("state") in ("completed", "failed")]
        start = next(iter(started)) if len(started) == 1 else None
        terminal = terminals[0][1] if terminals and all(r == terminals[0][1] for _, r in terminals) else {}
        receipt = terminal.get("tool_receipt")
        end = stamp(terminal.get("completed_at") or terminal.get("failed_at"))
        proof = bool(receipt) and (not isinstance(receipt, str) or (root / receipt).is_file())
        if terminal.get("state") == "completed":
            proof = proof and bool(terminal.get("sha256"))
        status = "in_flight"
        if terminals:
            status = terminal["state"] if proof and elapsed(start, end) is not None else "terminal_unverified"
        elif start is None:
            status = "start_unverified"
        if status.endswith("unverified"):
            warnings.append(f"{image} {version} 原生事实的起止或终态凭据不完整")
        rows.append({
            "image": image, "attempt": attempt, "version": version, "status": status,
            "start": start, "end": end if status in ("completed", "failed") else None,
            "evidence": [source for source, _ in events], "tool_receipt": receipt,
        })
    return rows


def preflight_records(documents, round_id, pages):
    rows = []
    seen = set()
    for path, doc in documents.items():
        receipt = doc.get("checks", {}).get("native", {}) if isinstance(doc.get("checks"), dict) else {}
        if not receipt:
            receipt = doc
        if receipt.get("operation") != "batch_preflight" or receipt.get("round_id") != round_id:
            continue
        send_check = next((check["result"]["send_authorized"] for check in receipt.get("checks", [])
                           if (check.get("result") or {}).get("round_id") == round_id
                           and "send_authorized" in check["result"]), None)
        for page in receipt.get("pages", []):
            if page.get("image") not in pages:
                continue
            row = {
                "image": page["image"], "attempt": page.get("attempt"), "version": page.get("image_version"),
                "slot": page.get("repair_candidate_slot"), "status": page.get("status"),
                "request": page.get("request"), "time": stamp(receipt.get("observed_at")),
                "evidence": path, "send_authorized_by_check": send_check,
            }
            key = (row["image"], row["attempt"], row["version"], row["status"], row["time"], row["request"])
            if key not in seen:
                rows.append(row)
                seen.add(key)
    return rows


def review_records(documents, round_id, pages):
    rows = []
    seen = set()
    for path, doc in documents.items():
        if (doc.get("batch_round_id") != round_id or doc.get("image_id") not in pages
                or doc.get("opened_image") is not True or not doc.get("image_sha256")
                or not doc.get("context_id") or not doc.get("outcome")):
            continue
        row = {
            "image": doc["image_id"], "version": doc.get("image_version"), "status": doc["outcome"],
            "phase": doc.get("review_phase"), "context": doc["context_id"], "evidence": path,
            "start": stamp(doc.get("opened_at")), "end": stamp(doc.get("reviewed_at")),
        }
        key = (row["image"], doc["image_sha256"], row["phase"], row["context"], row["start"], row["end"])
        if key not in seen:
            rows.append(row)
            seen.add(key)
    return rows


def writeback_records(root, documents, order, reviews, images, committed):
    by_path = {r["evidence"]: r for r in reviews}
    on_manifest = {r.get("evidence") for i in {r["image"] for r in reviews}
                   for r in images[i].get("dot_reviews", [])}
    rows = []
    for path, doc in documents.items():
        if not path.startswith("transactions/") or doc.get("status") != "passed":
            continue
        native = doc.get("checks", {}).get("native", {})
        matches = set()
        for check in native.get("checks", []):
            result = check.get("result") or {}
            if result.get("ok") and result.get("work_order_id") == order:
                matches.update(r.get("evidence") for r in result.get("recorded_rereviews", {}).values())
        for patch in doc.get("archive_paths", {}):
            if not patch.startswith(f"{PRODUCTION}/Dot执行请求/") or not (root / patch).is_file():
                continue
            added = (line for line in (root / patch).read_text(encoding="utf-8").splitlines()
                     if line.startswith("+") and line[1:].lstrip().startswith('"evidence":'))
            matches.update(json.loads("{" + line[1:].strip().rstrip(",") + "}")["evidence"]
                           for line in added)
        for review_path in sorted(by_path.keys() & on_manifest & matches):
            review = by_path[review_path]
            commit, when = committed(path)
            rows.append({"image": review["image"], "time": when, "commit": commit, "evidence": path,
                         "review_evidence": review_path, "since_review_seconds": elapsed(review["end"], when)})
    first = {}
    for row in sorted((r for r in rows if r["time"] is not None), key=lambda r: r["time"]):
        first.setdefault(row["review_evidence"], row)
    return list(first.values())


def publication_records(order, scope, images, documents, committed):
    rows = []
    for wave in order.get("rounds", []):
        sources = wave.get("deferred_publication", {}).get("sources", {})
        path = f"transactions/{wave['round_id']}.json"
        receipt = documents.get(path, {})
        if receipt.get("status") != "passed" or not receipt.get("checks", {}).get("native", {}).get("published_tree"):
            continue
        for image in sorted(scope & sources.keys()):
            asset = images[image]
            obj = receipt.get("objects", {}).get(asset.get("path"), {})
            if not obj or obj.get("git_blob") != asset.get("identity", {}).get("git_blob"):
                continue
            commit, when = committed(path)
            if when:
                rows.append({"image": image, "version": asset["version"], "source_round": sources[image],
                             "commit": commit, "time": when, "evidence": path})
    return rows


def measure(root, order_id, round_id, image_filter):
    data = json.loads(read_bytes(root / MANIFEST))
    workflow = data["schedule"]["dot"]["batch_workflow"]
    orders = {workflow["cycle_id"]: workflow}
    orders.update({o["work_order_id"]: o for o in workflow.get("incremental_work_orders", [])})
    if order_id not in orders:
        raise ValueError(f"生产清单没有工单或活动批次 {order_id}")
    waves = [r for r in orders[order_id].get("rounds", []) if round_id is None or r["round_id"] == round_id]
    if not waves:
        raise ValueError(f"{order_id} 没有匹配的轮次")
    images = {i["image_id"]: i for i in data["images"]}
    scope = set().union(*(set(r.get("members", {})) for r in waves), orders[order_id].get("image_ids", []))
    if image_filter - scope:
        raise ValueError(f"图位不属于所查工单或轮次：{', '.join(sorted(image_filter - scope))}")
    scope &= image_filter or scope
    facts = list(fact_rows(root, (images[i] for i in scope if i in images)))
    needles = [arg for wave in waves for arg in ("-e", wave["round_id"])]
    paths = git(root, "grep", "-z", "-l", "-F", *needles, "--", f"{LOGS}/**/*.json",
                "transactions/*.json", allow_no_match=True).split("\0")
    documents = {p: read_json(root, p) for p in sorted(filter(None, paths))}
    # 写回交易可只用门禁结果的证据路径关联审核。交易文件存在不等于对应本轮。
    order_transactions = git(root, "grep", "-z", "-l", "-F", "-e", order_id, "--",
                             "transactions/*.json", allow_no_match=True).split("\0")
    documents.update({p: read_json(root, p) for p in filter(None, order_transactions) if p not in documents})

    @lru_cache(maxsize=None)
    def committed(path):
        result = git(root, "log", "-1", "--format=%h%x00%cI", "HEAD", "--", path).strip()
        if not result:
            return None, None
        commit, when = result.split("\0", 1)
        return commit, stamp(when)

    output = []
    for wave in waves:
        rid = wave["round_id"]
        opened, closed = stamp(wave.get("opened_at")), stamp(wave.get("closed_at"))
        warnings = []
        calls = call_records(root, facts, rid, scope, warnings)
        preflights = preflight_records(documents, rid, scope)
        reviews = review_records(documents, rid, scope)
        writebacks = writeback_records(root, documents, order_id, reviews, images, committed)
        pages = (set(wave.get("members", {})) & scope) | {
            item["image"] for item in [*calls, *preflights, *reviews]
        }
        if not pages and image_filter:
            continue
        page_rows = []
        for image in sorted(pages):
            own_calls = [r for r in calls if r["image"] == image]
            own_checks = [r for r in preflights if r["image"] == image]
            first_send = extrema(own_calls, "start", min)
            own_reviews = [r for r in reviews if r["image"] == image]
            passed = [r for r in own_checks if r["status"] == "passed"]
            first_call = min((r for r in own_calls if r["start"] is not None),
                             key=lambda r: r["start"], default=None)
            if first_call:
                passed = [r for r in passed if r["attempt"] == first_call["attempt"]
                          and r["version"] == first_call["version"]]
            first_preflight = extrema(passed, "time", min)
            requests = {r["request"] for r in passed if r["request"]}
            prepared = [{"path": path, "commit": commit, "time": when} for path in sorted(requests)
                        for commit, when in [committed(path)] if when]
            ready = extrema(prepared, "time", max)
            prior_review = max((r["end"] for r in own_reviews if elapsed(r["end"], ready) is not None),
                               default=None)
            record = {"image": image, "first_send": first_send, "first_passed_preflight": first_preflight,
                      "opened_to_prepared_git_seconds": elapsed(opened, ready),
                      "review_to_prepared_git_seconds": elapsed(prior_review, ready),
                      "prepared_git_to_preflight_seconds": elapsed(ready, first_preflight),
                      "preflight_to_first_send_seconds": elapsed(first_preflight, first_send),
                      "prepared_git_to_first_send_seconds": elapsed(ready, first_send),
                      "prepared_git": prepared}
            if own_calls:
                record["status"] = "/".join(sorted({r["status"] for r in own_calls}))
            elif passed:
                record["status"] = "preflight_passed_no_start"
            elif own_checks:
                record["status"] = "preflight_blocked"
            elif own_reviews:
                record["status"] = "review_evidenced_without_call"
            else:
                record["status"] = "no_call_or_preflight_evidence"
            page_rows.append(record)
        verified_calls = [r for r in calls if r["status"] in ("completed", "failed")]
        generation = intervals(verified_calls, "start", "end")
        summed = sum((r["end"] - r["start"]).total_seconds() for r in verified_calls)
        generation["summed_seconds"] = round(summed, 3) if verified_calls else None
        output.append({
            "round_id": rid, "opened": opened, "closed": closed, "pages": page_rows,
            "generation": {**generation,
                           "completed": sum(r["status"] == "completed" for r in calls),
                           "failed": sum(r["status"] == "failed" for r in calls),
                           "in_flight": sum(r["status"] == "in_flight" for r in calls), "calls": calls},
            "review": {**intervals(reviews, "start", "end"), "reports": reviews},
            "preflights": preflights, "writeback_receipts": writebacks, "warnings": warnings,
        })
    return {"work_order": order_id, "rounds": output,
            "publications": publication_records(orders[order_id], scope, images, documents, committed),
            "seconds_note": (
        "occupied_seconds 对有起止的区间取并集，span_seconds 含间隔，summed_seconds 是各次相加。准备时点为拟发请求 Git 登记时间，"
        "准备到预检含排队，预检实际执行耗时没有起止凭据。null 表示无可靠时长。"
        "审核区间以打开图片至确认结论计。写回以包含本轮审核原证的交易 Git 登记时点计。入库沿实际来源轮次单列。"
    )}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-order", required=True, help="工单 ID 或活动批次 ID")
    parser.add_argument("--round-id", help="省略则统计工单全部已登记轮次")
    parser.add_argument("--image", action="append", default=[], help="完整图位 ID，可重复")
    args = parser.parse_args()
    try:
        result = measure(ROOT, args.work_order, args.round_id, set(args.image))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"耗时统计失败：{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2, default=datetime.isoformat))


if __name__ == "__main__":
    main()
