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


def review_errors(image: dict) -> list[str]:
    version = image.get("version")
    digest = (image.get("identity") or {}).get("sha256")
    reviews = image.get("dot_reviews", [])
    current = [r for r in reviews if r.get("image_version") == version and r.get("image_sha256") == digest]
    errors = []
    passed = [r for r in current if r.get("reviewer") == "Dot" and r.get("outcome") == "pass"
              and r.get("opened_image") is True and r.get("reviewed_at")
              and r.get("evidence") and r.get("observations")]
    rounds = {r.get("round") for r in passed if isinstance(r.get("round"), int)}
    if not set(range(1, 6)).issubset(rounds):
        errors.append("当前版本不足五轮完整的Dot实际审图记录")
    if not FOCUSES.issubset({r.get("focus") for r in passed}):
        errors.append("五轮检查范围不完整")
    if len({r["evidence"] for r in passed}) < 5:
        errors.append("不足五份独立图像读取证据")
    if any(r.get("outcome") != "pass" for r in current):
        errors.append("当前版本仍有未通过或未知的审核结论")
    return errors


def main_review_errors(image: dict) -> list[str]:
    review = image.get("main_review") or {}
    if not (review.get("reviewer") == "main" and review.get("outcome") == "pass"
            and review.get("opened_image") is True and review.get("evidence")
            and review.get("reviewed_at") and review.get("observations")
            and review.get("image_version") == image.get("version")
            and review.get("image_sha256") == (image.get("identity") or {}).get("sha256")):
        return ["缺少主Agent对当前版本的实际复核"]
    return []


def image_gate(data: dict, image: dict, root: Path, *, require_main: bool = False) -> list[str]:
    errors = identity_errors(image, root) + review_errors(image)
    for issue in data.get("issues", []):
        if image["image_id"] not in issue.get("image_ids", []):
            continue
        resolved = issue.get("resolutions", {}).get(image["image_id"], {})
        if not (resolved.get("status") == "resolved" and resolved.get("verified_version") == image.get("version")
                and resolved.get("evidence")):
            errors.append(f'{issue["issue_id"]}: 问题或疑点尚未在当前版本验证解决')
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
    for iid in ids:
        image = images.get(iid)
        if not image:
            errors.append(f"{iid}: 图片未登记")
            continue
        errors += [f"{iid}: {e}" for e in image_gate(data, image, root, require_main=True)]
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
    parser.add_argument("--gate", choices=["staged", "4k", "final"])
    parser.add_argument("--story")
    args = parser.parse_args(argv)
    data = json.loads(args.manifest.read_text(encoding="utf-8"))
    errors = check_manifest(data)
    if not errors and args.gate == "staged":
        errors += staged_gate(data, ROOT)
    elif not errors and args.gate in {"4k", "final"}:
        errors += story_gate(data, args.story or "", ROOT, final=args.gate == "final")
    print(json.dumps({"ok": not errors, "gate": args.gate or "structure",
                      "stories": len(data.get("stories", [])), "images": len(data.get("images", [])),
                      "errors": errors, "visual_quality_verified_by_this_tool": False}, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
