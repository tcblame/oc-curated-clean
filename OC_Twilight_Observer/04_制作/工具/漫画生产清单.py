#!/usr/bin/env python3
"""核对共享清单与提交条件；不推断视觉质量，不自动提交或修改图片。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import socket
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "OC_Twilight_Observer/04_制作/漫画生产清单.json"
FOCUSES = {"identity_outfit", "anatomy_position", "exact_text", "balloons_reading", "continuity_regression"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".tif", ".tiff", ".avif"}


def check_manifest(data: dict) -> list[str]:
    errors = []
    if data.get("schema_version") != 1:
        errors.append("不支持的清单版本")
    for group, key in (("stories", "story_id"), ("images", "image_id"), ("issues", "issue_id")):
        rows = data.get(group)
        if not isinstance(rows, list):
            errors.append(f"{group}必须为列表")
            continue
        ids = [x.get(key) for x in rows if isinstance(x, dict)]
        if len(ids) != len(rows) or any(not isinstance(x, str) or not x for x in ids) or len(ids) != len(set(ids)):
            errors.append(f"{group}含缺失或重复ID")
    if errors:
        return errors
    stories = {s["story_id"] for s in data["stories"]}
    images = {i["image_id"] for i in data["images"]}
    for image in data["images"]:
        if not isinstance(image.get("dot_reviews", []), list) or any(not isinstance(r, dict) for r in image.get("dot_reviews", [])):
            errors.append(f'{image["image_id"]}: 审核记录必须为对象列表')
        for field in ("review_batch", "main_review", "release_decision"):
            if image.get(field) is not None and not isinstance(image[field], dict):
                errors.append(f'{image["image_id"]}: {field}必须为对象')
        if image.get("story_id") and image["story_id"] not in stories:
            errors.append(f'{image["image_id"]}: 故事不存在')
        if image.get("source_base_image_id") and image["source_base_image_id"] not in images:
            errors.append(f'{image["image_id"]}: 4K源图不存在')
    for issue in data["issues"]:
        if any(i not in images for i in issue.get("image_ids", [])):
            errors.append(f'{issue["issue_id"]}: 关联图片不存在')
    return errors


def identity_errors(image: dict, root: Path) -> list[str]:
    relative = image.get("path")
    identity = image.get("identity") or {}
    if not relative or not image.get("version"):
        return ["缺少当前图片路径或版本"]
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        return ["图片必须位于本工作树，外部在制位置仅用于交接"]
    if not path.is_file():
        return ["当前图片不可读取"]
    stat = path.stat()
    if identity.get("bytes") != stat.st_size or not identity.get("sha256"):
        return ["缺少当前文件身份登记或文件大小已变"]
    # 同机路径、大小和mtime未变时复用登记；跨环境最终提交才重新校验摘要。
    same_local_file = identity.get("host") == socket.gethostname() and identity.get("mtime_ns") == stat.st_mtime_ns
    if not same_local_file and hashlib.sha256(path.read_bytes()).hexdigest() != identity["sha256"]:
        return ["当前文件与已审核版本摘要不一致"]
    if path.suffix.lower() == ".png" and image.get("width") and image.get("height"):
        with path.open("rb") as stream:
            header = stream.read(24)
        if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or struct.unpack(">II", header[16:24]) != (image["width"], image["height"]):
            return ["登记尺寸与PNG实际尺寸不一致"]
    return []


def context_errors(review: dict) -> list[str]:
    errors = []
    if not isinstance(review.get("context_mode"), str) or review["context_mode"] not in {"fresh_subagent", "fresh_session"}:
        errors.append("缺少独立子Agent或新会话的审核上下文")
    if any(not isinstance(review.get(k), str) or not review[k].strip() for k in ("context_id", "context_evidence")):
        errors.append("缺少实际独立上下文ID及创建凭据")
    # 用户允许环境自动附带记忆；如实登记暴露情况，不把有记忆等同于未审核。
    for key in ("history_inherited", "memory_attached", "previous_reviews_visible"):
        if key not in review or (review[key] is not None and type(review[key]) is not bool):
            errors.append(f"{key}须如实记录为true、false或null（未知）")
    if review.get("kb_used") is not False:
        errors.append("审图worker不得主动检索KB或旧审图报告")
    return errors


def critical_review_errors(review: dict) -> list[str]:
    errors = []
    if (review.get("decision_basis") != "current_image_and_acceptance"
            or review.get("prior_verdict_used_as_evidence") is not False):
        errors.append("必须依据当前画面与验收资料判断，不能沿用前轮通过结论")
    checks = review.get("challenge_checks")
    if not isinstance(checks, list) or not checks:
        return errors + ["缺少主动质疑及反证检查记录"]
    for check in checks:
        if not isinstance(check, dict) or any(not isinstance(check.get(k), str) or not check[k].strip()
                for k in ("question", "location", "observation")):
            errors.append("反证检查须写明质疑、位置及本轮实际画面依据")
            continue
        if not isinstance(check.get("result"), str) or check["result"] not in {"pass", "fail", "uncertain"}:
            errors.append("反证检查结果须为pass、fail或uncertain")
        if review.get("outcome") == "pass" and check.get("result") != "pass":
            errors.append("本轮仍有失败或疑点，不能判为通过")
    return errors


def review_errors(image: dict) -> list[str]:
    version = image.get("version")
    digest = (image.get("identity") or {}).get("sha256")
    batch = image.get("review_batch") or {}
    batch_id = batch.get("batch_id")
    if not (batch_id and batch.get("image_version") == version and batch.get("image_sha256") == digest
            and batch.get("execution_mode") == "continuous_until_complete"):
        return ["缺少绑定当前版本的连续完整审核批次，不能跨批次累计五轮"]
    reviews = image.get("dot_reviews", [])
    current = [r for r in reviews if r.get("image_version") == version and r.get("image_sha256") == digest
               and r.get("batch_id") == batch_id]
    errors = []
    if batch.get("status") != "completed" or not batch.get("completed_at"):
        errors.append("当前连续审核批次尚未完成，不能使用以前的五轮放行")
    numbers = [r.get("round") for r in current]
    if any(type(n) is not int or n < 1 for n in numbers) or len(set(numbers)) != len(numbers):
        return errors + ["审核轮次缺失或重复"]
    ordered = sorted(current, key=lambda r: r["round"])
    if [r["round"] for r in ordered] != list(range(1, len(ordered) + 1)):
        errors.append("当前批次轮次不连续")
    if len(ordered) < 5:
        errors.append("当前连续批次不足五轮，不能用旧批次补齐")
    contexts, context_evidence, reads = set(), set(), set()
    for review in ordered:
        errors += [f'第{review["round"]}轮: {e}' for e in context_errors(review)]
        errors += [f'第{review["round"]}轮: {e}' for e in critical_review_errors(review)]
        contexts.add(review.get("context_id") if isinstance(review.get("context_id"), str) else None)
        context_evidence.add(review.get("context_evidence") if isinstance(review.get("context_evidence"), str) else None)
        reads.add(review.get("evidence") if isinstance(review.get("evidence"), str) else None)
        if not (review.get("reviewer") and review.get("reviewer_role") == "independent_reviewer"
                and review.get("opened_image") is True and review.get("reviewed_at")
                and review.get("evidence") and review.get("observations")):
            errors.append(f'第{review["round"]}轮缺少实际独立审图记录')
    if len(contexts) != len(ordered) or len(context_evidence) != len(ordered) or len(reads) != len(ordered):
        errors.append("多轮复用了上下文、创建凭据或图像读取证据")
    clean = ordered[-5:]
    if any(r.get("outcome") != "pass" for r in clean):
        errors.append("最新连续五轮仍有未通过或未知结论")
    if not FOCUSES.issubset({r.get("focus") for r in clean}):
        errors.append("最新连续五轮检查范围不完整")
    return errors


def main_review_errors(image: dict) -> list[str]:
    review = image.get("main_review") or {}
    if not (review.get("reviewer") == "main" and review.get("outcome") == "pass"
            and review.get("opened_image") is True and review.get("evidence")
            and review.get("reviewed_at") and review.get("observations")
            and review.get("image_version") == image.get("version")
            and review.get("image_sha256") == (image.get("identity") or {}).get("sha256")
            and review.get("batch_id") == (image.get("review_batch") or {}).get("batch_id")):
        return ["缺少主Agent对当前版本的实际复核"]
    errors = context_errors(review) + critical_review_errors(review)
    if not review.get("actual_reader"):
        errors.append("缺少主Agent后续复核的实际读图负责人")
    batch = image.get("review_batch") or {}
    latest_round = max((r.get("round", 0) for r in image.get("dot_reviews", [])
                        if r.get("batch_id") == batch.get("batch_id") and type(r.get("round")) is int), default=0)
    if review.get("reviewed_through_round") != latest_round:
        errors.append("主Agent复核未覆盖当前批次最新轮次")
    contexts = {r.get("context_id") for r in image.get("dot_reviews", []) if r.get("batch_id") == batch.get("batch_id") and isinstance(r.get("context_id"), str)}
    if review.get("context_id") in contexts:
        errors.append("主Agent复核复用了五轮中的上下文")
    return errors


def image_gate(data: dict, image: dict, root: Path, *, require_main: bool = False) -> list[str]:
    # Dot完成五轮即可提交；主Agent后续复核仅用于基础页进入4K等后续阶段。
    errors = identity_errors(image, root) + review_errors(image)
    for issue in data.get("issues", []):
        if image["image_id"] not in issue.get("image_ids", []):
            continue
        resolved = issue.get("resolutions", {}).get(image["image_id"], {})
        if not (resolved.get("status") == "resolved" and resolved.get("verified_version") == image.get("version")
                and resolved.get("evidence")):
            errors.append(f'{issue["issue_id"]}: 问题或疑点尚未在当前版本验证解决')
    batch_id = (image.get("review_batch") or {}).get("batch_id")
    issues = {i["issue_id"] for i in data.get("issues", [])}
    for review in image.get("dot_reviews", []):
        if review.get("batch_id") == batch_id and review.get("image_version") == image.get("version") and review.get("outcome") != "pass":
            linked = review.get("issue_ids", [])
            if not linked or any(i not in issues for i in linked):
                errors.append("未通过的轮次缺少可追溯的问题条目")
    if require_main:
        errors += main_review_errors(image)
    return errors


def story_gate(data: dict, story_id: str, root: Path, *, final: bool = False) -> list[str]:
    stories = {s["story_id"]: s for s in data["stories"]}
    if story_id not in stories:
        return ["找不到故事"]
    story = stories[story_id]
    images = {i["image_id"]: i for i in data["images"]}
    ids = story.get("final_4k_image_ids" if final else "base_image_ids", [])
    errors = []
    if len(ids) != story.get("page_count") or len(ids) != len(set(ids)):
        return ["整篇最新页图未齐或页号重复"]
    if final:
        errors += story_gate(data, story_id, root)
    for iid in ids:
        image = images.get(iid)
        if not image:
            errors.append(f"{iid}: 图片未登记")
            continue
        errors += [f"{iid}: {e}" for e in image_gate(data, image, root, require_main=not final)]
        if final:
            width, height = image.get("width", 0), image.get("height", 0)
            if image.get("kind") != "4k" or max(width, height) < 3840 or image.get("render_method") != "model_rerender":
                errors.append(f"{iid}: 缺少真正4K模型重绘及真实尺寸")
            if image.get("source_base_image_id") not in story.get("base_image_ids", []):
                errors.append(f"{iid}: 缺少对应的已复核基础页")
    return errors


def staged_gate(data: dict, root: Path) -> list[str]:
    result = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                            cwd=root, capture_output=True, check=True)
    paths = [p.decode("utf-8") for p in result.stdout.split(b"\0") if p]
    registered = {i.get("path"): i for i in data["images"] if i.get("path")}
    errors = []
    if any(Path(p).suffix.lower() in IMAGE_SUFFIXES for p in paths):
        staged = subprocess.run(["git", "show", ":OC_Twilight_Observer/04_制作/漫画生产清单.json"], cwd=root, capture_output=True)
        try:
            same_records = staged.returncode == 0 and json.loads(staged.stdout) == data
        except (ValueError, UnicodeError):
            same_records = False
        if not same_records:
            errors.append("当前审核清单未进入本次暂存，不能只提交图片")
    for path in paths:
        if Path(path).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        image = registered.get(path)
        if not image:
            errors.append(f"{path}: 图片未登记，不允许提交")
            continue
        if subprocess.run(["git", "diff", "--quiet", "--", path], cwd=root).returncode:
            errors.append(f"{path}: 暂存图与已审核工作文件不同")
        errors += [f"{path}: {e}" for e in image_gate(data, image, root)]
        if image.get("kind") == "4k":
            errors += [f"{path}: {e}" for e in story_gate(data, image.get("story_id", ""), root)]
    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--gate", choices=["staged", "dot-review", "4k", "final"])
    parser.add_argument("--story")
    parser.add_argument("--image")
    args = parser.parse_args(argv)
    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    errors = check_manifest(data)
    if not errors and args.gate == "staged":
        errors += staged_gate(data, ROOT)
    elif not errors and args.gate == "dot-review":
        image = next((i for i in data["images"] if i["image_id"] == args.image), None)
        errors += image_gate(data, image, ROOT, require_main=False) if image else ["找不到待核对图片"]
    elif not errors and args.gate in {"4k", "final"}:
        errors += story_gate(data, args.story or "", ROOT, final=args.gate == "final")
    print(json.dumps({"ok": not errors, "gate": args.gate or "structure",
                      "stories": len(data.get("stories", [])), "images": len(data.get("images", [])),
                      "errors": errors, "visual_quality_verified_by_this_tool": False}, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
