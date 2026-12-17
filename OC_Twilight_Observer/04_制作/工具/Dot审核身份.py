#!/usr/bin/env python3
"""把返修后或恢复审核的回执绑定到实际原图，并校验清单回写。"""
import argparse
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from Dot本轮待办 import read_facts, repository_file
from 漫画清单存储 import read_bytes
from 漫画生产清单 import (READER_IMPACT_POLICY, WorkOrderReadStage, context_errors, fresh_work_order_read_errors,
                     review_time, round_read_errors)

REVIEW_PHASES = {"immediate", "batch_rereview", "deferred_replacement"}


import DotP06合成门禁 as composite

def require(condition, message):
    if not condition:
        raise ValueError(message)


def record(root, path):
    return json.loads(repository_file(root, path).read_bytes())


def file_identity(root, path, *, png=False):
    raw = repository_file(root, path).read_bytes()
    if png:
        require(raw.startswith(b"\x89PNG\r\n\x1a\n"), "私档缺少原 PNG")
    blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    return hashlib.sha256(raw).hexdigest(), blob, len(raw)


def preceding_repair(image, review):
    number = review.get("round")
    if type(number) is not int or not review.get("batch_round_id"):
        return None
    repairs = [
        fix for fix in image.get("dot_repairs", [])
        if fix.get("batch_id") == review.get("batch_id")
        and fix.get("batch_round_id") == review["batch_round_id"]
        and fix.get("round") == number - 1
        and fix.get("action") == "repaired" and fix.get("target") == "image"
    ]
    require(len(repairs) <= 1, "同图同轮存在多个修复结果")
    return repairs[0] if repairs else None


def private_cache_file(directory, name):
    folder = Path(directory)
    require(folder.is_absolute() and folder.is_dir() and not folder.is_symlink(), "私档目录须为本机实际绝对目录")
    source = folder / name
    require(not source.is_symlink() and source.is_file(), "私档缺少同版原 PNG 或路径为符号链接")
    return source


@contextmanager
def private_review_root(root, data, image):
    """仅给 dot-review 的原件检查提供临时根，证据与发布目录仍从生产树读取。"""
    from Dot仓库执行器 import (AREA, ID, bounded_blob, committed_original_ledger, git, oid,
                          model_original_name, private_terminal_identity, tree_entry)

    cache = os.environ.get("OC_DOT_REPAIR_CACHE")
    relative = image.get("path") or ""
    if not cache or not relative.startswith(".cache/dot-private/"):
        yield root
        return
    iid, version = image["image_id"], image.get("version")
    name = f"{iid}_{version}.png"
    require(re.fullmatch(ID, iid) and re.fullmatch(r"v[0-9]+", version or "")
            and relative == f".cache/dot-private/{name}", "私档路径须与当前图位及版本一致")
    local = root / relative
    require(local.resolve() == local and not local.is_symlink(), "私档工作路径不能经过符号链接")
    tip = oid(root, "HEAD")
    require(tree_entry(root, tip, relative) is None and not git(root, "ls-files", "-z", "--", relative),
            "私档工作原件不能已跟踪或已暂存")
    order = (image.get("review_batch") or {}).get("work_order_id")
    require(order and any(o.get("work_order_id") == order and iid in o.get("image_ids", [])
                          for o in data["schedule"]["dot"]["batch_workflow"]["incremental_work_orders"]),
            "私档验收缺少所属工单")
    terminals = [row for row in committed_original_ledger(root, tip, data, image)
                 if row.get("state") == "completed" and (row.get("target_id"), row.get("image_version")) == (iid, version)]
    require(len(terminals) == 1, "私档验收须有唯一已提交的当版调用终态")
    end, = terminals
    require((end.get("work_order_id") or end.get("cycle_id")) == order, "私档终态工单不一致")
    # 发布缓存统一使用短名。账本及工具回执保持实发原名，只认同图同版的两种模型文件名。
    terminal_name = model_original_name(iid, version, end.get("output_path_or_error"))
    size, digest, blob = private_terminal_identity(end, terminal_name)
    identity = image.get("identity") or {}
    require((size, digest, blob) == tuple(identity.get(field) for field in ("bytes", "sha256", "git_blob"))
            and end.get("dimensions") == [image.get("width"), image.get("height")]
            and all(type(n) is int and n > 0 for n in end["dimensions"]), "私档终态与清单原件身份不符")
    receipt = end.get("tool_receipt")
    require(isinstance(receipt, str) and receipt.startswith(AREA + "/日志/")
            and all(s not in ("", ".", "..") for s in receipt.split("/")) and "\\" not in receipt,
            "私档终态凭据路径无效")
    obj = tree_entry(root, tip, receipt)
    require(obj, "私档终态凭据未提交")
    record = json.loads(bounded_blob(root, obj, 16 * 1024 * 1024))
    # 首稿回执使用 true_call_result，返修回执使用 result。
    require(record.get("result", record.get("true_call_result")) == end, "私档终态与已提交的工具回执不一致")
    source = private_cache_file(cache, name)
    require(source.stat().st_size == size, "私档原件大小不符")
    raw = source.read_bytes()
    require(len(raw) == size and hashlib.sha256(raw).hexdigest() == digest
            and hashlib.sha1(f"blob {size}\0".encode() + raw).hexdigest() == blob, "私档原件摘要不符")
    if local.exists():
        require(local.is_file() and local.stat().st_size == size and local.read_bytes() == raw,
                "私档与工作树原件身份冲突")
    # 在事务 scratch 里按清单路径放一份原件。即使验收报错也不留工作图，不接触 Git 对象库。
    with tempfile.TemporaryDirectory(prefix="dot-review-") as tmp:
        scratch = Path(tmp)
        target = scratch / relative
        target.parent.mkdir(parents=True)
        target.write_bytes(raw)
        yield scratch


def verify_completed_batch_preflight(root, end):
    """核实已完成调用的原预检身份；不据旧预检授权再次发图。"""
    import Dot复核批量预检 as guard

    job, commit = end.get("preflight_job"), end.get("preflight_commit")
    require(isinstance(job, str) and re.fullmatch(r"oc-next-[A-Za-z0-9_-]+", job)
            and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)
            and end.get("state") == "completed" and end.get("prompt_use") == "repair",
            "私档返修缺少真实单引用批量预检身份")
    guard._git(root, "merge-base", "--is-ancestor", commit, "HEAD")
    path = f"transactions/{job}.json"
    receipt = json.loads(guard._git(root, "cat-file", "blob", guard._object(root, commit, path)))
    checked = guard.verify_transaction(receipt, end["target_id"], commit, [], None, root, commit)
    plan = json.loads(guard._git(root, "cat-file", "blob", checked["request_blob"]))
    # 批量预检已核对请求中的两个图位字段，原生终态可能只记录 target_id。
    observed = end
    if "image_id" in plan and "image_id" not in end and plan["image_id"] == end["target_id"]:
        observed = {**end, "image_id": end["target_id"]}
    require(all(observed.get(key) == value for key, value in plan.items()),
            "私档返修终态与已核验的冻结拟发稿不符")


def repair_identity(root, end):
    """隔离检出不带私档。只从执行端指定的目录读同名原件，不向索引写图。"""
    name = end["output_path_or_error"]
    cache = os.environ.get("OC_DOT_REPAIR_CACHE")
    private = cache and end.get("output_git_present") is False and end.get("work_order_id")
    if not private:
        return file_identity(root, name)
    if end.get("preflight_executor") != "Dot私档返修预检":
        if not (end.get("preflight_job") or end.get("preflight_commit")):
            return file_identity(root, name)
        verify_completed_batch_preflight(root, end)
    from Dot仓库执行器 import model_original_name
    model_original_name(end["target_id"], end["image_version"], name)
    source = private_cache_file(cache, name)
    actual = file_identity(source.parent, name, png=True)
    # 若检出中也存在对应底图，不能用另一份缓存掩盖冲突。
    if (root / name).exists() or (root / name).is_symlink():
        require(actual == file_identity(root, name), "私档与工作树原件身份冲突")
    return actual


def actual_output(root, image, fix):
    iid = image["image_id"]
    budget = record(root, image["native_budget_source"])
    bid = budget["images"][iid]["budget_id"]
    require(bid == iid == fix["image_id"] == fix["budget_id"], "返修图位与单图额度身份不符")
    rows = read_facts(repository_file(root, budget["request_fact_source"]))
    matching = [r for r in rows if (r.get("budget_id"), r.get("started_at")) == (bid, fix["started_at"])]
    starts = [r for r in matching if r.get("state") == "started"]
    ends = [r for r in matching if r.get("state") == "completed"]
    require(len(matching) == 2 and len(starts) == len(ends) == 1, "实际返修须有唯一启动与完成终态")
    start, end = starts[0], ends[0]
    expected = (iid, fix["batch_id"], fix["batch_round_id"], fix["round"], fix["output_version"])
    for row in (start, end):
        require(tuple(row.get(k) for k in
                      ("target_id", "review_batch_id", "batch_round_id", "review_round", "image_version")) == expected
                and row.get("prompt_use") == "repair", "返修图位、批次或输出版本与真实账本不符")
    require(type(start.get("attempt")) is int and start["attempt"] >= 1 and end.get("attempt") == start["attempt"]
            and (end.get("sha256"), end.get("completed_at"), end.get("tool_receipt")) ==
            (fix["output_sha256"], fix["completed_at"], fix["tool_receipt"]), "返修输出与真实终态不符")
    require(record(root, fix["tool_receipt"]).get("result") == end, "实际终态与原图凭据不符")
    require(repair_identity(root, end) == (end["sha256"], end["git_blob"], end["bytes"]),
            "返修原图与实际输出摘要、Git blob 或字节数不符")
    return end


def current_work_order_wave(manifest, image):
    iid = image["image_id"]
    batch = image.get("review_batch") or {}
    workflow = (manifest or {}).get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    order = next((o for o in workflow.get("incremental_work_orders", [])
                  if o.get("work_order_id") == batch.get("work_order_id") and iid in o.get("image_ids", [])), {})
    return (order.get("rounds") or [{}])[-1]


def reopened_input(root, image, review, manifest, input_image):
    iid = image["image_id"]
    batch = image.get("review_batch") or {}
    wave = current_work_order_wave(manifest, image)
    member = wave.get("members", {}).get(iid, {})
    identity = member.get("image_version"), member.get("image_sha256")
    require(member.get("fresh_review_required") is True and iid not in wave.get("blocked", {})
            and review.get("batch_round_id") == wave.get("round_id")
            and (review.get("batch_id"), review.get("round")) == (member.get("batch_id"), member.get("round"))
            and member.get("batch_id") == batch.get("batch_id") and all(identity), "新审核不属于当前冻结工单图位和轮次")
    opened, closed = review_time(wave.get("opened_at")), review_time(wave.get("closed_at"))
    ended = review_time(review.get("reviewed_at"))
    require(opened and ended and (not closed or ended <= closed) and review.get("release_eligible") is not False
            and not context_errors(review)
            and not round_read_errors(review, identity, opened, {wave["round_id"]}, policy_version=READER_IMPACT_POLICY),
            "重开的工单审核须在本轮真实独立完整读图")

    source = input_image or image
    candidate = source.get("work_order_candidate") or {}
    if (candidate.get("version"), candidate.get("sha256")) == identity:
        path, declared = candidate.get("path"), candidate
    else:
        declared = source.get("identity") or {}
        require((source.get("version"), declared.get("sha256")) == identity, "当前工作原图与冻结工单身份不符")
        path = source.get("path")
    digest, blob, size = file_identity(root, path)
    require(digest == identity[1] and size == declared.get("bytes")
            and (not declared.get("git_blob") or declared["git_blob"] == blob), "冻结工单实际原图、Git blob 或字节数不符")
    return {"image_version": identity[0], "sha256": digest, "git_blob": blob, "bytes": size}


def bind_review(root, image, review, evidence, recovered_from=None, *, manifest=None, input_image=None):
    """版本只来自实际输出；SHA 一旦有冲突即退回，读图结论和原始证据原样保留。"""
    iid = image["image_id"]
    require(review.get("image_id") == iid and review.get("review_phase") in REVIEW_PHASES
            and review.get("opened_image") is True, "须提供本页实际审核")
    require(review.get("outcome") in {"pass", "fail", "uncertain"}, "审核结论无效")
    report = review.get("worker_report") or {}
    if "outcome" in report:
        require(isinstance(report["outcome"], str) and report["outcome"].lower() == review["outcome"],
                "记录结论与实际审读报告不一致")
    reopening = review["review_phase"] == "deferred_replacement"
    if reopening:
        require(recovered_from is None and "identity_recovery_source" not in review, "重开的工单须重新实读，不接受旧回执版本补正")
        end = reopened_input(root, image, review, manifest, input_image)
    else:
        fix = preceding_repair(image, review)
        require(fix is not None, "没有同批同轮的实际像素返修")
        end = actual_output(root, image, fix)
    inputs = review["input_manifest"]
    target = inputs["target"]
    require(type(inputs.get("target_opens")) is int and inputs["target_opens"] == 1
            and type(target.get("bytes")) is int
            and tuple(target.get(key) for key in ("image_id", "sha256", "git_blob", "bytes")) ==
            (iid, end["sha256"], end["git_blob"], end["bytes"]), "实读目标与实际原图身份不符")
    if reopening:
        require(target.get("version") == end["image_version"], "重开的工单原图实读版本须精确对应冻结输入")
    require(review.get("image_sha256") in (None, end["sha256"]), "审核摘要与实际读图、返修原图不符")
    version = end["image_version"]
    labels = [value for value in (review.get("image_version"), target.get("version"))
              if value is not None and value != version]
    repository_file(root, evidence)
    if recovered_from is not None:
        require(review.get("evidence") == recovered_from and recovered_from != evidence
                and "identity_recovery_source" not in review and labels
                and all(isinstance(value, str) and re.fullmatch(r"v[0-9]+", value) for value in labels),
                "版本补正须保留原审核，并写到新的证据路径")
    else:
        require(not labels, "旧版本标签须走显式补正；先核对实读原件")
    result = deepcopy(review)
    result["image_version"] = version
    result["image_sha256"] = end["sha256"]
    result["input_manifest"]["target"]["version"] = version
    original_evidence = review.get("evidence")
    context_evidence = review.get("context_evidence")
    if original_evidence and isinstance(context_evidence, str) and context_evidence.startswith(original_evidence + "#"):
        result["context_evidence"] = evidence + context_evidence[len(original_evidence):]
    result["evidence"] = evidence
    if recovered_from is not None:
        result["identity_recovery_source"] = recovered_from
    return result


def verify_reader_impact(iid, row):
    """只拦截新实读中的矛盾，不回写旧裁决，也不按左右手关键词替读者判图。"""
    if row.get("policy_version") != READER_IMPACT_POLICY:
        return
    issues, checks = row.get("issues", []), row.get("challenge_checks", [])
    require(isinstance(issues, list) and isinstance(checks, list)
            and all(isinstance(item, dict) for item in issues + checks), f"{iid}: 实读问题和质疑须逐项记录")
    problems = issues + [check for check in checks if check.get("result") in ("fail", "uncertain")]
    for item in problems:
        if item.get("user_required") is True or item.get("user_requirement_source"):
            source = item.get("user_requirement_source")
            require(item.get("severity") == "blocking" and isinstance(source, str) and source.strip(),
                    f"{iid}: 未满足用户明确要求时须保留阻断并引用具体来源")
        if item.get("severity") == "advisory":
            require(isinstance(item.get("reader_impact"), str) and item["reader_impact"].strip(),
                    f"{iid}: 备注须写本次实读中不影响理解的理由")
    blocked = any(item.get("severity") == "blocking" for item in problems)
    if row.get("outcome") in ("fail", "uncertain"):
        require(blocked, f"{iid}: 只有备注不能判失败或派修，须有当版阅读阻断或用户明确要求")
    elif row.get("outcome") == "pass":
        require(not blocked, f"{iid}: 当版仍有阻断不能通过")


def verify_new_reviews(root, before, after, *, private_batch_originals=()):
    previous = {image["image_id"]: image for image in before["images"]}
    private_batch = {item["image_id"]: item for item in private_batch_originals}
    bound_private = set()
    for image in after["images"]:
        iid = image["image_id"]
        in_order = (image.get("review_batch") or {}).get("work_order_id")
        wave = current_work_order_wave(after, image) if in_order else {}
        member = wave.get("members", {}).get(iid, {})
        prior = previous.get(iid, {}).get("dot_reviews", [])
        batch = image.get("review_batch") or {}
        for row in image.get("dot_reviews", [])[len(prior):]:
            verify_reader_impact(iid, row)
            fix = preceding_repair(image, row)
            model_output = fix and (row.get("image_version"), row.get("image_sha256")) == (
                fix.get("output_version"), fix.get("output_sha256"))
            if composite.KEY in batch and row.get("batch_id") == batch.get("batch_id") and not model_output:
                composition = composite.read_receipt(root, batch[composite.KEY])
                proof = composition["output"]
                require(iid == composition["image_id"] and row.get("opened_image") is True
                        and (row.get("image_version"), row.get("image_sha256")) == (proof["version"], proof["sha256"])
                        and row.get("review_phase") != "immediate", "合成确认须为真实同版独立正式全图实读")
                evidence = record(root, row["evidence"])
                require(all(k in evidence and evidence[k] == value for k, value in row.items()),
                        "清单合成实读与绑定凭据不符")
                raw_path = evidence["raw_evidence"]
                historical = composition["evidence"].get("prior_reads") or []
                require(all(row["context_id"] != old.get("context_id")
                            and old.get("path") not in (row["evidence"], raw_path) for old in historical),
                        "冻结前的合成审核仅作旁证")
                raw = record(root, raw_path)
                raw_target = raw.get("target") or raw.get("input_manifest", {}).get("target") or {}
                require(raw.get("context_id") == row["context_id"]
                        and str(raw.get("outcome")).lower() == row["outcome"]
                        and all(raw_target.get(k) == proof[k] for k in ("sha256", "bytes", "git_blob"))
                        and (review_time(raw.get("opened_at") or raw.get("utc_before")),
                             review_time(raw.get("reviewed_at") or raw.get("utc_after")))
                        == (review_time(row["opened_at"]), review_time(row["reviewed_at"]))
                        and review_time(row["opened_at"]) is not None and review_time(row["reviewed_at"]) is not None,
                        "合成正式实读须与原始观察的目标、上下文、裁决及时间相符")
                inputs = evidence["input_manifest"]
                target = inputs["target"]
                require(type(inputs.get("target_opens")) is int and inputs["target_opens"] == 1
                        and target.get("image_id") == iid and all(target.get(k) == proof[k] for k in composite.IDENTITY),
                        "合成实读目标与真实原件身份不符")
                original = (image.get("work_order_candidate") or {}).get("path") or image.get("path")
                require(file_identity(root, original) == (proof["sha256"], proof["git_blob"], proof["bytes"]),
                        "合成实读缺少可验证的同版工作原件")
                continue
            reopening = row.get("review_phase") == "deferred_replacement"
            original = private_batch.get(iid)
            batch_formal = (original is not None and row.get("batch_round_id") == original["round_id"]
                            and row.get("review_phase") == "batch_rereview")
            if batch_formal:
                require(iid not in bound_private and
                        (row.get("batch_id"), row.get("round"), row.get("image_version"), row.get("image_sha256"))
                        == (original["batch_id"], original["repair_round"] + 1, original["version"], original["sha256"]),
                        f"{iid}: 全批私有原件须对应唯一同版正式实读")
            if member.get("fresh_review_required") is True and (row.get("batch_id"), row.get("round")) == (
                    member.get("batch_id"), member.get("round")):
                require(reopening, f"{iid}: 冻结的重开审核槽须明确登记新完整正式实读")
            if not in_order and not reopening and not batch_formal:
                continue
            if batch_formal:
                require(fix is not None, f"{iid}: 全批正式实读未绑定同轮实际像素返修")
            else:
                require(fix is not None or row.get("review_phase") != "immediate",
                        f"{iid}: 即时实读未绑定同轮实际像素返修")
            if fix is None and not reopening:
                continue
            evidence = row["evidence"]
            review = record(root, evidence)
            origin = review.get("identity_recovery_source")
            source = record(root, origin) if origin is not None else review
            require(bind_review(root, image, source, evidence, origin, manifest=after, input_image=previous.get(iid)) == review,
                    f"{iid}: 审核证据与真实输出或原始结论不符")
            require(all(row.get(key) == review[key] for key in ("image_version", "image_sha256", "outcome"))
                    and all(key in review and review[key] == value for key, value in row.items()),
                    f"{iid}: 清单兼容审核记录与审核证据不符")
            if batch_formal:
                bound_private.add(iid)
            if reopening:
                stage = WorkOrderReadStage(False, review_time(wave.get("opened_at")), fresh_required=True)
                errors = fresh_work_order_read_errors(image, row, stage, root)
                require(not errors, f"{iid}: {'；'.join(errors)}")
    require(bound_private == private_batch.keys(),
            f"全批私有原件缺少新增正式实读：{', '.join(sorted(private_batch.keys() - bound_private))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--evidence", required=True, help="拟保留审核证据的仓库相对路径")
    parser.add_argument("--recover-version", action="store_true", help="原审核留档，仅补正版本和证据路径")
    args = parser.parse_args()
    try:
        review = json.loads(args.review.read_bytes())
        data = json.loads(read_bytes(args.manifest))
        image = next((image for image in data["images"] if image["image_id"] == review["image_id"]), None)
        require(image is not None, "审核图位未登记")
        origin = args.review.resolve().relative_to(args.repo_root.resolve()).as_posix() if args.recover_version else None
        result = bind_review(args.repo_root, image, review, args.evidence, origin, manifest=data)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        parser.exit(1, f"审核身份核验失败：{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
