#!/usr/bin/env python3
"""对独立工单的私档编辑底图和拟发输入执行整批原生核验。只读，不调用模型。"""
import argparse
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess

from Dot场景道具合板 import IDENTITY, board_ids, check_prompt, read_source, verify_board
from Dot本轮待办 import attempt_preflight_error, queue, read_facts, repository_file
from Dot仓库执行器 import MANIFEST, run_checks, run_prompt_plans, tree_entry, require
from 漫画清单存储 import expand
from 漫画提示词留档 import REPAIR_CANDIDATE_COUNT
from 漫画生产清单 import ROOT, formal_reviews, private_reference_batch, work_order_read_stages

ERRORS = (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.SubprocessError)


def blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def approved_neighbors(plan, images, stages):
    # 上轮末的正式复审可占据下一轮起点。同图审核槽不变，原实读的批次轮号仍属于上轮。
    passed = set()
    for row in plan["pages"]:
        if row["action"] not in {"record_disposition", "verify_disposition"}:
            continue
        iid = row["image_id"]
        check = (row["batch_id"], row["round"], row["image_version"], row["image_sha256"])
        reads = [r for r in formal_reviews(images[iid], stages)
                 if (r["batch_id"], r["round"], r["image_version"], r["image_sha256"]) == check]
        terminal = row["ledger"].get("latest_terminal") or {}
        if (len(reads) == 1 and reads[0]["outcome"] == "pass"
                and (terminal.get("state"), terminal.get("image_version"), terminal.get("sha256"))
                == ("completed", row["image_version"], row["image_sha256"])):
            passed.add(iid)
    return passed


def check_request(request, row, order, rid, images, private, verify, neighbors, *, board_check=None):
    iid = row["image_id"]
    require(row["action"] == "prepare_batch_preflight", "不属于本轮返修待办")
    slot = row.get("repair_candidate_slot")
    require(request.get("repair_candidate_slot") == slot and
            (slot is None or (type(request["repair_candidate_slot"]) is int and 1 <= slot <= REPAIR_CANDIDATE_COUNT)),
            "本页拟稿与队列下一候选序号不符")
    if slot is not None:
        ledger = row["ledger"]
        require(ledger.get("historical_limit_only") is True
                or ledger["limit"] - ledger["used"] >= REPAIR_CANDIDATE_COUNT - len(row["prior_candidate_versions"]),
                "剩余额度不足以完成本组候选")
        require(request["prompt_sha256"] not in row["prior_candidate_prompts"]
                and request["image_version"] not in [row["image_version"], *row["prior_candidate_versions"]],
                "同组候选须使用不同提示词和新版本")
    require(tuple(request[k] for k in ("target_id", "budget_id", "work_order_id", "batch_round_id",
                                        "review_batch_id", "review_round", "review_evidence")) ==
            (iid, iid, order, rid, row["batch_id"], row["round"], row["review_evidence"]),
            "须绑定本图、原预算、冻结轮次和实际审核证据")
    require(request.get("dependencies_repairing") == [] and request.get("private_original_only") is True,
            "未核对私档或外部依赖")
    error = attempt_preflight_error(row["ledger"], request)
    require(not error, error)
    refs = request["ordered_references"]
    require(isinstance(refs, list) and 1 <= len(refs) <= 5 and refs[0]["role"] == "edit-target"
            and refs[0]["image_id"] == iid and sum(r["role"] == "edit-target" for r in refs) == 1,
            "须把唯一编辑底图放在首位，总计不超过五张")
    require(len({r["path"] for r in refs}) == len(refs), "参考路径重复")
    require("scene_context" not in request, "不能用 scene_context 文字替代场景参考")
    page = images[iid]
    required = (page.get("initial_reference_preparation") or {}).get("required_image_ids", [])
    visual = {key for key in required if key.startswith((page["story_id"] + "-SCENE-", page["story_id"] + "-PROP-"))}
    boards = [r for r in refs if "input_board" in r]
    if boards:
        require(board_check and len(boards) == 1 and len(refs) >= 3 and refs[-1] is boards[0],
                "合板须独占末位，首位编辑底图和第二位未央身份须独立保留")
    elif visual:
        require(visual <= {r.get("image_id") for r in refs}, "须按本页登记上传场景与关键道具，超出五图时使用合板")
    for n, ref in enumerate(refs, 1):
        require(type(ref["index"]) is int and ref["index"] == n and ref["role"] and ref["do_not_inherit"],
                "实际顺序、职责或排除项缺失")
        if "input_board" in ref:
            board_check(page, refs, ref)
            continue
        key = ref.get("image_id")
        if key:
            image = private.get(key) or images[key]
            expected = f".cache/dot-private/{key}_{image['version']}.png"
            require(image["story_id"] == images[iid]["story_id"] and ref["path"] == expected == image["path"]
                    and ref["version"] == image["version"]
                    and all(ref[k] == image["identity"][k] for k in ("bytes", "sha256", "git_blob")),
                    "私档原件未绑定本篇当前图位")
            if n == 1:
                require((ref["version"], ref["sha256"]) == (row["image_version"], row["image_sha256"]),
                        "底图不是本轮冻结版本")
            elif key not in private:
                require(key in neighbors, "同篇邻页仍在返修或没有本轮通过证据")
        verify(ref, bool(key))


def preflight(root, folder, order, rid, local=()):
    require(os.environ.get("OC_DOT_PINNED_HISTORY"), "必须使用已批准的固定历史配置")
    def head():
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    tip = head()
    @lru_cache(maxsize=None)
    def committed(name):
        raw = repository_file(root, name).read_bytes()
        require(tree_entry(root, tip, name) == blob(raw), f"内容与生产提交不符：{name}")
        return raw

    @lru_cache(maxsize=None)
    def identity(name, private):
        path = repository_file(root, name)
        if private:
            require(path == root / name and path.parent == root / ".cache/dot-private"
                    and tree_entry(root, tip, name) is None, "私档位置或跟踪状态不符")
            raw = path.read_bytes()
            require(raw.startswith(b"\x89PNG\r\n\x1a\n"), "私档缺少原 PNG")
        else:
            raw = committed(name)
        return len(raw), hashlib.sha256(raw).hexdigest(), blob(raw)

    def verify(ref, private):
        require(identity(ref["path"], private) == (ref["bytes"], ref["sha256"], ref["git_blob"]),
                "实际原件字节、摘要或 Git blob 不符")

    data = json.loads(expand(committed(MANIFEST), committed))
    private = private_reference_batch(data, root, order)
    require(private, "本入口只接已登记私档参考的独立工单")
    images = {r["image_id"]: r for r in data["images"]}
    stories = {s["story_id"]: s for s in data["stories"] if s.get("cycle_id") == order}

    read_asset = lru_cache(maxsize=None)(read_source)

    def board_check(page, refs, ref):
        story = stories[page["story_id"]]
        ids = board_ids(ref, page, story)
        require(not set(ids).intersection(r.get("image_id") for r in refs), "不能重复上传合板来源")
        for key in ids:
            require(tree_entry(root, tip, private[key]["path"]) is None, "合板私档原件不能进入生产提交")
        verify_board(root, page, story, private, ref, repair=True, read=read_asset)

    plan = queue(data, root, work_order=order, round_id=rid, local_facts=local)
    require(plan["stage"] == "repair" and plan["round_id"] == rid, "尚未审齐或轮次已变更")
    report = {"operation": "batch_preflight", "executor": "Dot私档返修预检", "checked_commit": tip,
              "work_order": order, "round_id": rid, "checks": [], "pages": []}
    run_checks(root, tip, tip, [{"gate":"batch", "step":"repair", "work_order":order}], report["checks"], True)
    orders = data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"]
    work_order = next(item for item in orders if item["work_order_id"] == order)
    neighbors = approved_neighbors(plan, images, work_order_read_stages(work_order, images))
    pending = []
    for row in plan["pages"]:
        if row["action"] != "prepare_batch_preflight":
            continue
        iid = row["image_id"]
        page = {"image": iid, "status": "failed", "checks": []}
        report["pages"].append(page)
        try:
            ledger = row["ledger"]["source"]
            committed(ledger)
            committed(images[iid]["native_budget_source"])
            # 允许整组先行拟稿。只验队列当前槽，旧槽的回执不能授权下一次调用。
            requests = []
            for file in sorted(folder.glob(iid + "_v*_待正式预检.json")):
                path = file.relative_to(root).as_posix()
                candidate = json.loads(committed(path))
                if candidate.get("repair_candidate_slot") == row.get("repair_candidate_slot"):
                    requests.append((path, candidate))
            require(len(requests) == 1, "缺少本页当前槽唯一的已提交拟发请求")
            (path, request), = requests
            check_request(request, row, order, rid, images, private, verify, neighbors, board_check=board_check)
            refs = request["ordered_references"]
            prompt = committed(request["prompt_path"]).decode("utf-8")
            prepared = images[iid].get("initial_reference_preparation")
            if prepared:
                evidence = json.loads(committed(prepared["evidence"]))
                require(evidence["story_id"] == images[iid]["story_id"] and evidence["founded_refs"] and len(refs) >= 2
                        and all(refs[1].get(k) == evidence["founded_refs"][0][k] for k in ("path", *IDENTITY)),
                        "编辑底图之后须保留本篇已核对的首张未央身份原件")
            if "input_board" in refs[-1]:
                check_prompt(refs[-1], prompt)
            check = {"gate": "prompt-plan", "image": iid, "request": path}
            passed = dict(request=path, request_blob=blob(committed(path)), ordered_references=refs,
                        ledger_path=ledger, ledger_blob=blob(committed(ledger)), input_version=row["image_version"],
                        input_sha256=row["image_sha256"], image_version=request["image_version"],
                        prompt_sha256=request["prompt_sha256"], attempt=request["attempt"])
            if row.get("repair_candidate_slot") is not None:
                passed["repair_candidate_slot"] = row["repair_candidate_slot"]
            pending.append((check, page, passed))
        except ERRORS as exc:
            page["error"] = str(exc)
    run_prompt_plans(root, tip, pending, True, single=run_checks)
    require(head() == tip, "检查中生产头已变，须重新核对")
    count = sum(p["status"] == "passed" for p in report["pages"])
    report["status"] = "failed" if not count else "passed" if count == len(report["pages"]) else "partial"
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--folder", required=True, type=Path)
    p.add_argument("--work-order", required=True)
    p.add_argument("--round-id", required=True)
    p.add_argument("--local-facts", type=Path, action="append", default=[])
    args = p.parse_args()
    try:
        facts = [r for name in args.local_facts for r in read_facts(name)]
        report = preflight(ROOT, args.folder.resolve(), args.work_order, args.round_id, facts)
    except ERRORS as exc:
        report = {"status": "failed", "error": str(exc), "pages": []}
    print(json.dumps(report, ensure_ascii=False))
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
