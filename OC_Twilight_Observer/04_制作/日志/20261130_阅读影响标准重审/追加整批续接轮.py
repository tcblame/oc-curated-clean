#!/usr/bin/env python3
"""从真实已提交快照续接W05；默认只核验内存草案，不改清单、图片或旧审核。

--apply只追加开放W06及处置JSON，不闭轮、不改变release_eligible，不代替图片/staged验收。
此工具只服务本次74页reader-impact-v1重审，不将旧参考自动变成新审通过。
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
MANIFEST_REL = "OC_Twilight_Observer/04_制作/漫画生产清单.json"
TASK_REL = "OC_Twilight_Observer/04_制作/日志/20261130_阅读影响标准重审"
POLICY = "reader-impact-v1"
OLD_ROUND = "WEIYANG-20261126-W05-20261130"
NEW_ROUND = "WEIYANG-20261126-W06-READERIMPACT-20261130"
BLOCKED_PAGE = "DS20261126-02-P03"
OLD_MEMBERS = {
    "DS20261126-03-P03", "DS20261126-03-P04", "DS20261126-10-ALLEY-NEIGHBOR",
    "DS20261126-10-RECEIVER", "DS20261126-09-CASHIER",
}
UNKNOWN_PROOF = TASK_REL + "/雨伞P03旧请求终态核对与待续.json"


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)


def load_gate(root):
    folder = root / "OC_Twilight_Observer/04_制作/工具"
    sys.path.insert(0, str(folder))
    spec = importlib.util.spec_from_file_location("batch_recovery_gate", folder / "漫画生产清单.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workflow(data):
    return data.get("schedule", {}).get("dot", {}).get("batch_workflow", {})


def current_identity(image):
    return image.get("version"), (image.get("identity") or {}).get("sha256")


def source_snapshot(root, revision):
    if not revision:
        return None, ["缺少--source-revision；不自动使用HEAD或74页像素冻结提交"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
        return None, ["source-revision须为完整提交号"]
    if git(root, "merge-base", "--is-ancestor", revision, "HEAD").returncode:
        return None, ["source-revision不是当前HEAD的已提交祖先"]
    result = git(root, "show", revision + ":" + MANIFEST_REL)
    if result.returncode:
        return None, ["source-revision没有可读生产清单"]
    try:
        return json.loads(result.stdout), []
    except (ValueError, UnicodeError):
        return None, ["source-revision的生产清单不是有效JSON"]


def scope_errors(data, source, gate):
    errors = gate.check_manifest(data)
    w = workflow(data)
    rounds = w.get("rounds") or []
    old = rounds[-1] if rounds else {}
    if (len(rounds) != 5 or old.get("round_id") != OLD_ROUND or "closed_at" in old
            or set(old.get("members", {})) != OLD_MEMBERS):
        errors.append("当前必须是保留五个冻结成员、未写closed_at的W05；不能重复追加或改写历史")
    hold = data.get("review_policy", {}).get("reader_impact_rereview") or {}
    page_ids = hold.get("page_ids") or []
    active = data.get("daily_production_policy", {}).get("active_cycle_id")
    registered = {iid for story in data.get("stories", []) if story.get("cycle_id") == active
                  for iid in story.get("base_image_ids", [])}
    if (hold.get("policy_version") != POLICY or len(page_ids) != 74 or len(set(page_ids)) != 74
            or set(page_ids) != registered or BLOCKED_PAGE not in page_ids):
        errors.append("当前74页重审范围与活动批基础页表不一致")
    if source is not None:
        errors += ["源快照：" + e for e in gate.check_manifest(source)]
        sw = workflow(source)
        if sw.get("cycle_id") != w.get("cycle_id") or sw.get("rounds") != rounds:
            errors.append("源快照必须保留当前W01-W05全部相等对象，且尾轮必须是同一W05")
    return errors, sorted(set(page_ids) - {BLOCKED_PAGE})


def record_errors(data, image, gate):
    result = {
        "review_errors": gate.review_errors(image),
        "main_review_errors": gate.main_review_errors(image),
        "issue_record_errors": gate.image_record_errors(data, image),
    }
    if (image.get("review_batch") or {}).get("policy_version") != POLICY:
        result["policy_errors"] = ["尚未整合为本次reader-impact-v1当版记录"]
    return {k: v for k, v in result.items() if v}


def select_member(data, image, source, source_image, gate, source_errors):
    problems = record_errors(data, image, gate)
    if source_errors or source is None or source_image is None:
        problems["source_errors"] = source_errors or ["源快照没有该图位"]
        return None, problems
    source_problems = record_errors(source, source_image, gate)
    if source_problems:
        problems["source_record_errors"] = source_problems
    batch = image.get("review_batch") or {}
    old_batch = source_image.get("review_batch") or {}
    if (current_identity(image) != current_identity(source_image) or batch != old_batch
            or image.get("dot_reviews", []) != source_image.get("dot_reviews", [])
            or image.get("dot_repairs", []) != source_image.get("dot_repairs", [])
            or image.get("main_review") != source_image.get("main_review")):
        problems["source_binding_errors"] = ["源快照尚未包含当前同版批次、全部真实审修及独立main记录"]
    rows = [r for r in image.get("dot_reviews", [])
            if r.get("batch_id") == batch.get("batch_id") and type(r.get("round")) is int]
    last = max(rows, key=lambda r: r["round"], default={})
    if (not last or last not in source_image.get("dot_reviews", []) or last.get("outcome") != "pass"
            or (last.get("image_version"), last.get("image_sha256")) != current_identity(image)):
        problems["carry_errors"] = ["缺少源快照中当前批次最新一轮同版完整pass，禁止改轮号或补造carry"]
    if problems:
        return None, problems
    return {k: last[k] for k in ("batch_id", "round", "image_version", "image_sha256")} | {
        "carry_review_evidence": last["evidence"]}, {}


def pixel_handoff(image, root):
    """只看路径和stat；不读文件内容、PNG头或重算摘要。"""
    issues = []
    value = image.get("path")
    identity = image.get("identity") or {}
    if not value:
        return {"path": value, "issues": ["缺少工作树图片路径"], "content_verified": False}
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()):
        issues.append("仍为外部交接候选；父Agent须归档实际达标图")
    if not path.is_file():
        issues.append("登记图片文件当前不存在")
    elif identity.get("bytes") != path.stat().st_size:
        issues.append("登记bytes与文件stat不一致")
    if not identity.get("sha256"):
        issues.append("缺少已登记sha256")
    return {"path": value, "issues": issues, "content_verified": False,
            "remaining": "父Agent正式运行identity/image/staged验收；本工具未读像素或核验内容与尺寸"}


def make_draft(data, source, revision, source_errors, gate, root, now, audit_rel):
    errors, candidates = scope_errors(data, source, gate)
    errors = source_errors + errors
    w = workflow(data)
    old = next((r for r in w.get("rounds", []) if r.get("round_id") == OLD_ROUND), {})
    _, current_plan = gate.batch_gate(data, "plan", root=root)
    due = set(current_plan["due_image_ids"])
    images = {i["image_id"]: i for i in data["images"]}
    source_images = {i["image_id"]: i for i in (source or {}).get("images", [])}
    members, ineligible = {}, {}
    for iid in candidates:
        if iid not in images:
            ineligible[iid] = {"scope_errors": ["当前清单缺少此页"]}
            continue
        member, problems = select_member(data, images[iid], source, source_images.get(iid), gate, errors)
        if member:
            members[iid] = member
        else:
            ineligible[iid] = problems
    blocked = {}
    for iid in sorted((due - members.keys()) | ({BLOCKED_PAGE} & set(w.get("planned_image_ids", [])))):
        image = images.get(iid, {})
        if iid == BLOCKED_PAGE:
            reason = "旧attempt13终态unknown且无可恢复新图；保留真实说话人硬伤、原耗用，本轮不重发、不提交坏图"
            proof = UNKNOWN_PROOF
            resume = "取得原请求可信终态或可恢复输出后，由主Agent按原图位和剩余合法额度续接"
        elif iid in ineligible:
            reason = "本次候选尚未同时满足当前记录、逐问题核证及源快照真实carry条件；详见处置报告逐图缺口"
            proof = audit_rel + "#ineligible_candidates/" + iid
            resume = "补足真实当版记录或逐问题核证并提交源快照后再计算，不补造pass或重置方案"
        else:
            reason = "本次74页重审未覆盖该参考；原入库核证/阻塞尚无本次新结论，保持原断点"
            proof = audit_rel + "#nonpage_holds/" + iid
            resume = "按原图位、原批次和预算完成实际缺口；不得用本次页图确认冒充参考新审"
        blocked[iid] = {"reason": reason, "evidence": proof, "resume_when": resume, "blocked_at": now}
    wave = {"round_id": NEW_ROUND, "opened_at": now,
            "recovery": {"source_round_id": OLD_ROUND, "source_revision": revision, "evidence": audit_rel},
            "members": members, "blocked": blocked}
    draft = copy.deepcopy(data)
    workflow(draft).setdefault("rounds", []).append(wave)
    nonpages = {}
    for iid in sorted(due - set(candidates) - {BLOCKED_PAGE}):
        image = images.get(iid, {})
        nonpages[iid] = {"state": image.get("state"), "release_eligible": image.get("release_eligible"),
                         "source_w05_blocked": old.get("blocked", {}).get(iid),
                         "source_w05_member": old.get("members", {}).get(iid),
                         "existing_record_gaps": record_errors(data, image, gate), "new_visual_read_claimed": False}
    dispositions = {iid: {"frozen_member": m,
                         "disposition": "carry_current_policy_rereview" if iid in members else
                         "retain_in_successor_blocked" if iid in blocked else "not_due_original_record_retained",
                         "successor_member": members.get(iid), "successor_blocked": blocked.get(iid)}
                    for iid, m in old.get("members", {}).items()}
    audit = {"mode": "dry_run_not_registered", "source_revision": revision, "source_round_id": OLD_ROUND,
             "continuation_round_id": NEW_ROUND, "frozen_input_ids": sorted(old.get("members", {})),
             "source_w05_object": old, "observed_at": now, "current_due_ids": sorted(due),
             "continuation_dispositions": dispositions, "bound_inputs": members, "blocked": blocked,
             "ineligible_candidates": ineligible, "nonpage_holds": nonpages,
             "authorization": TASK_REL + "/任务与授权.json", "new_visual_read_or_model_call_claimed": False}
    # 真门禁需要仓库内处置JSON；临时文件只为内存草案提供同一事实，退出即删除。
    task = root / TASK_REL
    temp_path = None
    stages = {}
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="整批续接工具_临时_",
                                         suffix=".json", dir=task, delete=False) as stream:
            json.dump(audit, stream, ensure_ascii=False)
            temp_path = Path(stream.name)
        wave["recovery"]["evidence"] = temp_path.relative_to(root).as_posix()
        for step in ("plan", "review", "repair", "rereview", "submit"):
            stage_errors, detail = gate.batch_gate(draft, step, root=root)
            stages[step] = {"errors": stage_errors, **detail}
    finally:
        wave["recovery"]["evidence"] = audit_rel
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    # 只允许在原输入的rounds末尾追加；不改旧轮、状态、预算、调用或审核。
    preserved = copy.deepcopy(draft)
    workflow(preserved)["rounds"] = copy.deepcopy(w.get("rounds", []))
    if preserved != data:
        raise ValueError("内部错误：草案修改了追加轮次以外的原数据")
    submit = stages["submit"].get("submit_image_ids", [])
    tracked = stages["submit"].get("already_tracked_image_ids", [])
    if set(submit) != set(members):
        errors.append("实际batch.submit集合与eligible成员不相等；不能据候选数放行")
    if not members:
        errors.append("没有满足全部记录及源快照条件的可执行成员")
    ready = not errors and not any(s["errors"] for s in stages.values())
    report = {"mode": "dry-run", "observed_at": now, "source_revision": revision,
              "status": "registration_ready_not_release" if ready else "blocked",
              "registration_ready": ready, "release_claimed": False, "errors": errors,
              "candidate_image_ids": candidates, "eligible_member_ids": sorted(members),
              "blocked_image_ids": sorted(blocked), "due_image_ids": sorted(due),
              "submit_image_ids": submit, "already_tracked_image_ids": tracked,
              "new_image_ids": sorted(set(submit) - set(tracked)),
              "nonpage_due_image_ids": sorted(nonpages), "stage_checks": stages,
              "draft_wave": wave, "audit_draft": audit,
              "pixel_handoff": {iid: pixel_handoff(images[iid], root) for iid in members},
              "no_closed_at_written": "closed_at" not in wave,
              "all_existing_records_preserved": preserved == data,
              "temporary_audit_removed": temp_path is None or not temp_path.exists(),
              "gate_audit_note": "五阶段实际使用同内容临时处置JSON核验；本报告展示的是apply时的稳定目标路径",
              "manifest_modified": False, "images_read": 0, "model_calls": 0}
    return draft, audit, report


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def apply_open_wave(root, manifest, before, head, draft, audit, audit_path):
    if manifest.resolve() != (root / MANIFEST_REL).resolve():
        raise ValueError("apply只允许操作本工作树正式清单")
    if manifest.read_bytes() != before or git(root, "rev-parse", "HEAD").stdout.strip() != head:
        raise ValueError("核验期间HEAD或清单变化，拒绝覆盖；请基于新现场重跑dry-run")
    if audit_path.exists():
        raise ValueError("实际处置文件已经存在，拒绝覆盖或重复登记")
    audit = copy.deepcopy(audit)
    audit["mode"] = "actual_open_wave_registration"
    # 清单替换失败时留下这份真实尝试的处置记录，报告错误；不回写或重置原清单。
    with audit_path.open("x", encoding="utf-8") as stream:
        json.dump(audit, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=manifest.parent,
                                         prefix="整批续接工具_清单_", suffix=".tmp", delete=False) as stream:
            json.dump(draft, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            temporary = Path(stream.name)
        if manifest.read_bytes() != before or git(root, "rev-parse", "HEAD").stdout.strip() != head:
            raise ValueError("写入前HEAD或清单发生变化，拒绝覆盖；处置记录已留下，清单未改")
        os.replace(temporary, manifest)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--source-revision", help="包含最终记录和同一W05的真实已提交完整祖先号；不自动选择")
    parser.add_argument("--output", type=Path, help="默认写整批续接工具_候选核验.json")
    parser.add_argument("--audit-path", default=TASK_REL + "/整批续接工具_实际处置.json")
    parser.add_argument("--apply", action="store_true", help="显式追加开放W06及实际处置；不闭轮、不改图片")
    args = parser.parse_args(argv)
    root = args.repo.resolve()
    manifest = (args.manifest or root / MANIFEST_REL).resolve()
    output = (args.output or root / TASK_REL / "整批续接工具_候选核验.json").resolve()
    audit_path = (root / args.audit_path).resolve()
    task = (root / TASK_REL).resolve()
    if (audit_path.parent != task or not audit_path.name.startswith("整批续接工具")
            or audit_path.suffix != ".json" or audit_path == output or audit_path == manifest
            or Path(args.audit_path).is_absolute() or ".." in Path(args.audit_path).parts):
        parser.error("audit-path须为本任务目录内以整批续接工具开头的独立相对JSON路径")
    if (output.parent != task or not output.name.startswith("整批续接工具") or output.suffix != ".json"
            or output == manifest or output == audit_path):
        parser.error("核验输出须为本任务目录内以整批续接工具开头的独立JSON文件")
    report = {"mode": "apply" if args.apply else "dry-run", "status": "blocked", "manifest_modified": False}
    try:
        before = manifest.read_bytes()
        data = json.loads(before)
        head = git(root, "rev-parse", "HEAD").stdout.strip()
        source, errors = source_snapshot(root, args.source_revision)
        gate = load_gate(root)
        draft, audit, report = make_draft(data, source, args.source_revision, errors, gate, root,
                                          datetime.now(timezone.utc).isoformat(), args.audit_path)
        report["observed_head"] = head
        if args.apply:
            report["mode"] = "apply"
            if report["registration_ready"]:
                apply_open_wave(root, manifest, before, head, draft, audit, audit_path)
                report.update(status="applied_open_wave_only", manifest_modified=True)
            else:
                report.setdefault("errors", []).append("apply已拒绝：前置条件或真实五阶段门禁未满足")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        report.update(status="blocked", registration_ready=False)
        report.setdefault("errors", []).append(str(error))
    write_json(output, report)
    print(json.dumps({"status": report["status"], "source_revision": args.source_revision,
                      "eligible": len(report.get("eligible_member_ids", [])),
                      "blocked": len(report.get("blocked_image_ids", [])),
                      "due": len(report.get("due_image_ids", [])),
                      "submit": len(report.get("submit_image_ids", [])),
                      "already_tracked": len(report.get("already_tracked_image_ids", [])),
                      "manifest_modified": report.get("manifest_modified", False),
                      "report": str(output)}, ensure_ascii=False))
    return 0 if report.get("registration_ready") else 2


if __name__ == "__main__":
    raise SystemExit(main())
