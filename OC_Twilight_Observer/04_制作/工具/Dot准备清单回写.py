#!/usr/bin/env python3
"""把 Dot 的真实清单改动转换为私库执行器的小补丁；不联网、不提交。"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from Dot审核身份 import preceding_repair, record, verify_new_reviews
from 漫画清单存储 import read_bytes
from 漫画提示词留档 import prompt_issue_result_errors, text_value

MANIFEST = "OC_Twilight_Observer/04_制作/漫画生产清单.json"
REQUESTS = "OC_Twilight_Observer/04_制作/Dot执行请求"


def git_blob(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def closed_review_slots(manifest):
    workflow = manifest.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    return {
        (iid, wave.get("round_id"), member.get("batch_id"), member["round"] + 1)
        for lane in (workflow, *workflow.get("incremental_work_orders", []))
        for wave in lane.get("rounds", []) if wave.get("closed_at")
        for iid, member in (wave.get("members") or {}).items()
        if iid not in (wave.get("blocked") or {}) and type(member.get("round")) is int
    }


def verify_prompt_issue_results(root, before, after):
    """检查新增或补录的修后实读，以及本次封账所用的正式复审。"""
    issues = {issue["issue_id"]: issue for issue in after.get("issues", [])}
    previous = {image["image_id"]: image.get("dot_reviews", []) for image in before["images"]}
    closed = closed_review_slots(after) - closed_review_slots(before)
    errors = []
    for image in after["images"]:
        iid = image["image_id"]
        prior = previous.get(iid, [])
        for index, row in enumerate(image.get("dot_reviews", [])):
            declared_phase = row.get("review_phase")
            if declared_phase not in (None, "immediate", "batch_rereview"):
                continue
            # 旧主队列的清单条目可省略相位，真实绑定报告仍可登记正式复审相位。
            phase = declared_phase or ("immediate" if row.get("release_eligible") is False else "batch_rereview")
            old = prior[index] if index < len(prior) else None
            closing = phase == "batch_rereview" and (
                iid, row.get("batch_round_id"), row.get("batch_id"), row.get("round")) in closed
            if old is not None and old.get("prompt_issue_results") == row.get("prompt_issue_results") and not closing:
                continue
            fix = preceding_repair(image, row)
            if fix is None:
                continue
            prefix = f"{iid} 第{row['round']}轮 {phase}"
            output = fix.get("output_version"), fix.get("output_sha256")
            if (row.get("opened_image") is not True or row.get("outcome") not in ("pass", "fail", "uncertain")
                    or not all(map(text_value, output)) or (row.get("image_version"), row.get("image_sha256")) != output):
                errors.append(f"{prefix}: 须使用真实修后版本的实读和原裁决")
                continue
            required = fix.get("addressed_issue_ids")
            if not isinstance(required, list) or not required or not all(text_value(key) and key in issues for key in required):
                errors.append(f"{prefix}: 先按本轮真实返修回执补齐或核对 addressed_issue_ids")
                continue
            if old is not None and old.get("outcome") != row.get("outcome"):
                errors.append(f"{prefix}: 补录逐问题证据时须保留原裁决")
                continue
            missing = prompt_issue_result_errors(row, set(required), issues)
            if missing:
                source = row.get("raw_evidence") or row.get("evidence") or "本轮独立实读原报告"
                errors.extend(f"{prefix} {key}: {', '.join(fields)}；按 {source} 补录真实观察，保留原裁决"
                              for key, fields in missing.items())
                continue
            evidence = row.get("evidence")
            try:
                receipt = record(root, evidence)
            except (OSError, ValueError) as exc:
                errors.append(f"{prefix}: 在 --repo-root 按固定提交还原同一实读的绑定回执 {evidence}（{exc}）")
                continue
            if (not isinstance(receipt, dict) or receipt.get("image_id") != iid
                    or receipt.get("review_phase") not in (declared_phase, phase) or any(
                    receipt.get(key) != row.get(key) for key in (
                        "batch_id", "batch_round_id", "round", "image_version", "image_sha256", "opened_image", "outcome"))):
                errors.append(f"{prefix}: 绑定回执 {evidence} 与同一图版、轮次或原裁决不符")
                continue
            archived = receipt.get("prompt_issue_results")
            for key in sorted(set(required)):
                if not isinstance(archived, dict) or archived.get(key) != row["prompt_issue_results"][key]:
                    errors.append(f"{prefix} {key}: 绑定回执 {evidence} 的逐问题证据与清单不符")
    if errors:
        raise ValueError("修后实读逐问题证据未齐：\n" + "\n".join(errors))


def prepare(base_commit, base_file, updated_file, job_id, output_root, checks=None, repo_root=None):
    if not re.fullmatch(r"[0-9a-f]{40}", base_commit):
        raise ValueError("须使用取回原清单时固定的完整提交")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", job_id):
        raise ValueError("job_id 格式错误")
    before, after = read_bytes(base_file), read_bytes(updated_file)
    previous, candidate = json.loads(before), json.loads(after)
    for data in (previous, candidate):
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("输入须为原有生产清单，不能传单个页面或摘要")
    if before == after:
        raise ValueError("清单没有变化，无需创建回写请求")
    evidence_root = repo_root or output_root
    verify_prompt_issue_results(evidence_root, previous, candidate)
    verify_new_reviews(evidence_root, previous, candidate)
    directory = output_root / REQUESTS
    request_path, patch_path = directory / f"{job_id}.json", directory / f"{job_id}.patch"
    if request_path.exists() or patch_path.exists():
        raise ValueError("请求ID已使用；不要覆盖已有请求")
    with tempfile.TemporaryDirectory(prefix="dot-manifest-diff-") as scratch:
        root = Path(scratch)
        def git(*args):
            return subprocess.run(["git", "-c", "core.quotePath=false", "-c", "core.autocrlf=false", *args], cwd=root,
                                  check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        git("init", "-q", "--template=")
        target = root / MANIFEST
        target.parent.mkdir(parents=True)
        target.write_bytes(before)
        git("add", "--", MANIFEST)
        target.write_bytes(after)
        patch = git("diff", "--full-index", "--no-ext-diff", "--", MANIFEST)
    if not 0 < len(patch) <= 16 * 1024 * 1024:
        raise ValueError("补丁为空或超过连接器 16 MiB 上限；保留原格式，仅更新本次对象后重新生成")
    request = {
        "schema_version": 1, "job_id": job_id, "operation": "apply_manifest",
        "base_commit": base_commit, "checks": checks or [],
        "patch": {"path": f"{REQUESTS}/{job_id}.patch", "sha256": hashlib.sha256(patch).hexdigest(),
                  "base_manifest_blob": git_blob(before), "result_sha256": hashlib.sha256(after).hexdigest()},
    }
    directory.mkdir(parents=True, exist_ok=True)
    # 使用独占创建，防止续接时覆盖另一个已经交接的同名请求。
    with patch_path.open("xb") as stream:
        stream.write(patch)
    try:
        with request_path.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    except BaseException:
        patch_path.unlink()
        raise
    return {"job_id": job_id, "request": str(request_path.resolve()), "patch": str(patch_path.resolve()),
            "patch_bytes": len(patch), "manifest_bytes": len(after), "sent": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-commit", required=True)
    parser.add_argument("--base-file", type=Path, required=True, help="本轮固定提交中完整还原、尚未修改的清单")
    parser.add_argument("--updated-file", type=Path, required=True, help="仅合入真实新事实的完整清单")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    parser.add_argument("--checks-json", type=Path, help="可选正式检查对象列表；没有时仍运行结构检查")
    parser.add_argument("--repo-root", type=Path, help="真实账本、返修原图和审核证据所在的仓库根目录，默认使用 --output-root")
    args = parser.parse_args()
    checks = json.loads(args.checks_json.read_bytes()) if args.checks_json else []
    if not isinstance(checks, list):
        parser.error("checks 须为列表")
    try:
        result = prepare(args.base_commit, args.base_file, args.updated_file, args.job_id, args.output_root,
                         checks, repo_root=args.repo_root)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"回写预检失败：{exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
