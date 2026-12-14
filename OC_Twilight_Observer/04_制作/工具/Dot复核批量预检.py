#!/usr/bin/env python3
"""用固定提交、正式批量回执和完整 GitHub 单提交比较原件复核本页预检是否仍适用。"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

AREA = "OC_Twilight_Observer/04_制作"
BRIDGE = AREA + "/素材读取桥接/"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def blob(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def _git(repo, *args):
    run = subprocess.run(["git", "--no-replace-objects", "--literal-pathspecs", *args],
                         cwd=repo, capture_output=True, timeout=40)
    require(run.returncode == 0, "无法从生产 Git 核实事务，请补齐指定提交和对象后复核")
    return run.stdout


def _oid(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value), "须指定完整 Git 提交")
    return value


def _object(repo, commit, path):
    require(isinstance(path, str) and all(p not in {"", ".", ".."} for p in path.split("/")), "文件路径无效")
    row = _git(repo, "ls-tree", "-z", commit, "--", path)
    header, _, name = row.partition(b"\t")
    fields = header.split()
    require(name == path.encode() + b"\0" and len(fields) == 3 and fields[0] in (b"100644", b"100755")
            and fields[1] == b"blob", f"缺少已核验的生产文件 {path}")
    return fields[2].decode()


def _changes(repo, parent, child):
    header = _git(repo, "cat-file", "commit", _oid(child)).split(b"\n\n", 1)[0]
    parents = [line[7:].decode() for line in header.splitlines() if line.startswith(b"parent ")]
    require(parents == [_oid(parent)], "生产事务不是指定基线的唯一直接子提交")
    diff = _git(repo, "diff-tree", "-r", "--no-renames", "--name-status", "-z", parent, child).split(b"\0")
    return {name.decode(): state.decode() for state, name in zip(diff[::2], diff[1::2])}


def verify_private_target(repo, base, native, page, plan, private, ref):
    # 私档像素不在生产树中。复核时以同一基线的冻结图位、原轮终态及当时的逐字节验收为准。
    from Dot仓库执行器 import private_edit_source, tree_entry
    version = private["version"]
    require(private.get("git_blob", ref["git_blob"]) == ref["git_blob"]
            and tree_entry(repo, base, ref["path"]) is None, "私档底图对象或路径不符")
    row = {"image_id": page["image"], "image_version": page["input_version"],
           "image_sha256": page["input_sha256"]}
    terminal, _ = private_edit_source(repo, base, native["work_order"], native["round_id"],
                                      row, plan, version, ref)
    require(terminal is not None and page.get("private_edit_target") == {
        "image_id": row["image_id"], "version": version, "source_round_id": terminal["batch_round_id"],
        "reference_index": ref["index"], **{k: terminal[k] for k in ("bytes", "sha256", "git_blob")},
    }, "私档底图验收与上一轮终态不符")


def verify_transaction(receipt, image, head, compares, ledger_root, repo, receipt_commit):
    """隔离预检提交只证明原生请求身份；生产链从保存完整事务的提交开始。"""
    commit = _oid(receipt_commit)
    _oid(head)
    job = receipt["job_id"]
    require(re.fullmatch(r"oc-next-[A-Za-z0-9_-]+", job), "事务编号不符")
    path = f"transactions/{job}.json"
    recorded = json.loads(_git(repo, "cat-file", "blob", _object(repo, commit, path)))
    require(recorded == receipt and receipt["status"] == "passed", "回执与生产提交不符或未通过")
    checks = recorded["checks"]
    native = checks["native"]
    base = _oid(recorded["source_head"])
    intake = _oid(checks["native_intake_tip"])
    require(native["job_id"] == job and native["requested_base"] == checks["authority_base"] == base
            and native["checked_commit"] == native["request_commit"] == intake
            and native["operation"] == "batch_preflight" and native["status"] == "passed"
            and not native.get("production_commit"), "原生请求与生产基线不符")
    request_path = f"oc-inputs/{job}/request.json"
    archive = f"transaction-objects/{job}/" + hashlib.sha256(request_path.encode()).hexdigest()
    require(not checks["submitted_inputs"] and recorded["archive_paths"] == {request_path: archive}
            and _changes(repo, base, commit) == {k: "A" for k in (path, request_path, archive)},
            "只可接续完整的只读预检事务，附带其他生产改动须重新批检")
    oid = _object(repo, commit, request_path)
    raw = _git(repo, "cat-file", "blob", oid)
    digest = hashlib.sha256(raw).hexdigest()
    require(_object(repo, commit, archive) == oid == native["job_blob"]
            and digest == recorded["request_sha256"]
            and recorded["objects"] == {request_path: {"bytes": len(raw), "git_blob": oid, "sha256": digest}},
            "请求与归档原件不一致")
    request = json.loads(raw)
    require(request["base_commit"] == base and request["job_id"] == job
            and all(request[k] == native[k] for k in ("work_order", "round_id", "operation"))
            and [(p["image"], p["request"]) for p in request["pages"]]
            == [(p["image"], p["request"]) for p in native["pages"]], "请求范围或轮次不符")
    pages = [p for p in native["pages"] if p["image"] == image]
    require(len(pages) == 1 and pages[0]["status"] == "passed", "该页没有唯一通过记录")
    page = pages[0]
    require(native["checks"] and page["checks"] and all(
        c["exit_code"] == 0 and c["result"].get("ok") is True for c in native["checks"] + page["checks"])
        and any(c["result"].get("gate") == "prompt-plan" for c in page["checks"]), "原生检查未完整通过")
    require(_object(repo, base, page["request"]) == page["request_blob"]
            and _object(repo, base, page["ledger_path"]) == page["ledger_blob"], "拟发稿或原账本不符")
    plan = json.loads(_git(repo, "cat-file", "blob", page["request_blob"]))
    require(plan["image_id"] == plan["target_id"] == image and plan["batch_round_id"] == native["round_id"]
            and plan.get("work_order_id") == native["work_order"]
            and all(plan.get(k) == page.get(k) for k in ("attempt", "image_version", "repair_candidate_slot"))
            and plan["prompt_sha256"] == page["prompt_sha256"] == hashlib.sha256(
                _git(repo, "cat-file", "blob", _object(repo, base, plan["prompt_path"]))).hexdigest(),
            "提示词或候选身份不符")
    require(plan["ordered_references"], "缺少本次有序参考")
    target = None
    item, = [p for p in request["pages"] if p["image"] == image]
    if "private_edit_target" in item:
        target, = [ref for ref in plan["ordered_references"] if ref.get("role") == "edit-target"]
        verify_private_target(repo, base, native, page, plan, item["private_edit_target"], target)
    else:
        require("private_edit_target" not in page, "私有底图不在原始请求中")
    for index, ref in enumerate(plan["ordered_references"], 1):
        require(ref["index"] == index and (ref is target or _object(repo, base, ref["path"]) == ref["git_blob"]),
                f"第 {index} 份参考与固定生产提交不符")

    parent = commit
    for compare in compares:
        child = _oid(compare["commits"][0]["sha"])
        files = compare["files"]
        require(_changes(repo, parent, child) ==
                {f["filename"]: {"added": "A", "modified": "M"}.get(f["status"]) for f in files}
                and all(_object(repo, child, f["filename"]) == f["sha"] for f in files),
                "比较与实际生产提交不符")
        parent = child
    result = verify(native, image, head, compares, ledger_root, production_start=commit)
    return dict(result, production_base=base, receipt_commit=commit, prompt_sha256=page["prompt_sha256"])


def verify(receipt, image, head, compares, ledger_root, *, production_start=None):
    require(re.fullmatch("[0-9a-f]{40}", head) and receipt.get("operation") == "batch_preflight"
            and receipt.get("status") in ("partial", "passed"), "需要真实可用的批量回执和完整生产头")
    ready = {p["image"]: p for p in receipt["pages"] if p["status"] == "passed"}
    require(image in ready, "本页未通过预检")
    checked = receipt["checked_commit"]
    parent = production_start or checked
    ledger_changes = {}
    ledgers = {row["ledger_path"]: row["ledger_blob"] for row in ready.values()}
    for compare in compares:
        # GitHub compare 第一页的 files 上限 300，单独核各提交，拒绝截断和中间回滚。
        commits = compare["commits"]
        require(compare["status"] == "ahead" and compare["total_commits"] == len(commits) == 1
                and compare["base_commit"]["sha"] == compare["merge_base_commit"]["sha"] == parent
                and [p["sha"] for p in commits[0]["parents"]] == [parent], "比较结果非完整的逐提交直系链")
        parent = commits[0]["sha"]
        files = compare["files"]
        require(isinstance(files, list) and 0 < len(files) < 300
                and len({f["filename"] for f in files}) == len(files), "无法核对完整文件变更")
        for file in files:
            name, status = file["filename"], file["status"]
            if name in ledgers:
                require(status == "modified" and file["deletions"] == 0 and file["additions"] > 0,
                        "账本出现改写或删除")
                ledger_changes.setdefault(name, []).append(file)
                continue
            require(status in ("added", "modified") and "previous_filename" not in file, "出现删除或移动")
            # 桥接索引只作输出；本页输入必须从原 checked_commit 按已核验 blob 取回。
            if name == BRIDGE + "读取索引.txt" and status == "modified":
                continue
            path = PurePosixPath(name)
            allowed = False
            for iid, page in ready.items():
                if iid == image:
                    continue
                if (status == "added" and path.parent == PurePosixPath(page["request"]).parent
                        and path.suffix == ".json" and path.parent.name == iid):
                    allowed = True
                story = PurePosixPath(page["ledger_path"]).parent
                if (status == "added" and path.is_relative_to(story / "制作素材") and
                        "工作原图_待续审" in path.parts and path.name == f"{iid}_{page['image_version']}_模型原图.png"):
                    allowed = True
                entry = iid.lower().replace("-", "_")
                for key in (entry + "_" + page["image_version"], entry.rsplit("_", 1)[0] + "_ledger"):
                    if (status == "added" and re.fullmatch(re.escape(BRIDGE + key) +
                                                          r"/[0-9a-f]{12}/part-[0-9]+\.txt", name)):
                        allowed = True
            require(allowed, f"涉及非同批其他页的新增工作证据或已有输入变化：{name}")
    require(parent == head, "比较没有覆盖本次读取的最新生产头")
    for name, changes in ledger_changes.items():
        require(ledger_root is not None, "缺少最新提交的完整账本")
        raw = (ledger_root / name).read_bytes()
        for file in reversed(changes):
            require(blob(raw) == file["sha"], "完整账本与该提交的 Git blob 不符")
            lines = raw.splitlines(keepends=True)
            count = file["additions"]
            require(len(lines) >= count and all(line.endswith(b"\n") for line in lines[-count:]),
                    "账本追加行边界不符")
            for line in lines[-count:]:
                event = json.loads(line)
                sibling = ready.get(event.get("target_id"))
                require(sibling and sibling["image"] != image and event.get("budget_id") == sibling["image"]
                        and event.get("attempt") == sibling["attempt"] and event.get("image_version") == sibling["image_version"]
                        and event.get("batch_round_id") == receipt["round_id"] and event.get("work_order_id") == receipt["work_order"]
                        and event.get("prompt_sha256") == sibling["prompt_sha256"] and name == sibling["ledger_path"]
                        and event.get("state") in ("started", "completed", "failed"), "账本出现本页或无法归属的调用")
            raw = b"".join(lines[:-count])
        require(blob(raw) == ledgers[name], "追加前的账本与正式预检不符")
    return {"ok": True, "job_id": receipt["job_id"], "image": image, "checked_commit": checked,
            "verified_commit": head, "request_blob": ready[image]["request_blob"], "attempt": ready[image]["attempt"],
            "verified_commits": len(compares), "send_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--head", required=True, help="本次实时读取的 40 位生产提交")
    parser.add_argument("--compare", type=Path, action="append", default=[], help="按顺序传每份 GitHub parent...child 的完整比较 JSON")
    parser.add_argument("--ledger-root", type=Path, help="按仓库原路径放置最新固定提交的完整变更账本")
    parser.add_argument("--receipt-commit", help="保存完整 transactions 回执的生产提交，默认用本次生产头")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[3])
    args = parser.parse_args()
    try:
        receipt = json.loads(args.receipt.read_bytes())
        params = (receipt, args.image, args.head, [json.loads(p.read_bytes()) for p in args.compare], args.ledger_root)
        if "source_head" in receipt or args.receipt_commit:
            report = verify_transaction(*params, args.repo, args.receipt_commit or args.head)
        else:
            require("native_local_candidate_commit" not in receipt, "请传入完整的生产事务回执，不可只传 checks.native")
            report = verify(*params)
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError, subprocess.SubprocessError) as exc:
        report = {"ok": False, "send_authorized": False, "error": str(exc)}
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
