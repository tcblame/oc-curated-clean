#!/usr/bin/env python3
"""用固定提交、正式批量回执和完整 GitHub 单提交比较原件复核本页预检是否仍适用。"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

AREA = "OC_Twilight_Observer/04_制作"
BRIDGE = AREA + "/素材读取桥接/"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def blob(raw):
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def verify(receipt, image, head, compares, ledger_root):
    require(re.fullmatch("[0-9a-f]{40}", head) and receipt.get("operation") == "batch_preflight"
            and receipt.get("status") in ("partial", "passed"), "需要真实可用的批量回执和完整生产头")
    ready = {p["image"]: p for p in receipt["pages"] if p["status"] == "passed"}
    require(image in ready, "本页未通过预检")
    checked = receipt["checked_commit"]
    parent = checked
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
    args = parser.parse_args()
    try:
        report = verify(json.loads(args.receipt.read_bytes()), args.image, args.head,
                        [json.loads(p.read_bytes()) for p in args.compare], args.ledger_root)
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        report = {"ok": False, "send_authorized": False, "error": str(exc)}
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
