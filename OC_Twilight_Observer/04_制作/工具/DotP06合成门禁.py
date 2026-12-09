#!/usr/bin/env python3
"""Verify the user's one-page, two-source shoe-surface composite."""
from datetime import datetime
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re

IMAGE = "DS20261126-05-P06"
ORDER = "READER-20261206-LAUNDRY-P06"
SOURCE_ROUND = ORDER + "-R21"
KEY = "deterministic_composition"
KEY_BLOB = "deterministic_composition_blob"
LOG = "OC_Twilight_Observer/04_制作/日志/"
AUTHORIZATION = LOG + "20261209_P06鞋面局部合成/P06单页局部合成用户确认.json"
IDENTITY = ("version", "bytes", "sha256", "git_blob")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return {
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "git_blob": hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest(),
    }


def local_bytes(root, path):
    require(isinstance(path, str) and path.startswith(LOG) and path.endswith((".json", ".jsonl"))
            and all(part not in {"", ".", ".."} for part in path.split("/")), "合成凭据须为仓库日志")
    file = (root / path).resolve()
    require(file.is_relative_to(root.resolve()), "合成凭据不能越过仓库")
    return file.read_bytes()


def local_record(root, path):
    return json.loads(local_bytes(root, path))


def timestamp(value):
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(when.tzinfo is not None, "合成时序须带时区")
    return when


def archive_name(version):
    return f"{IMAGE}_{version}_合成原图.png"


def read_receipt(root, path):
    proof = local_record(root, path)
    require((proof.get("schema_version"), proof.get("image_id"), proof.get("work_order_id"), proof.get("route")) ==
            (1, IMAGE, ORDER, "PANEL_COMPOSITE")
            and proof.get("formal_round_id") is None and proof.get("formal_post_freeze_read_count") == 0
            and proof.get("image_uploaded_to_git") is False and proof.get("model_ledger_changed") is False
            and type(proof.get("model_call_count")) is int and proof["model_call_count"] == 0,
            "合成仅限用户授权的洗衣 P06 两源零模型修订")
    authorization = local_bytes(root, AUTHORIZATION)
    approval_pin = proof["approval"]
    require(approval_pin.get("path") == AUTHORIZATION
            and approval_pin.get("source_git_blob") == digest(authorization)["git_blob"],
            "合成必须绑定已提交的用户确认原文")
    approval = json.loads(authorization)
    scopes = ("image_id", "work_order_id", "route", "model_call_count")
    require(all(approval.get(k) == proof.get(k) for k in scopes), "合成与用户确认范围不符")
    evidence = proof["evidence"]
    actual = local_record(root, evidence["route_fact_path"])
    completed = evidence["zero_model_created_at"]
    require(actual.get("created_at") == completed and all(actual.get(k) == proof.get(k) for k in scopes),
            "合成原始路线事实不符")
    timestamp(completed)
    proof["completed_at"] = completed
    for role, exact in (("base", "v022"), ("donor", "v025"), ("output", None)):
        source = proof[role]
        version = source.get("version")
        require(isinstance(version, str) and re.fullmatch(r"v[0-9]{3}", version)
                and (version == exact if exact else int(version[1:]) > 25)
                and type(source.get("bytes")) is int and 0 < source["bytes"] <= 32 * 1024 * 1024
                and re.fullmatch(r"[0-9a-f]{64}", source.get("sha256", ""))
                and re.fullmatch(r"[0-9a-f]{40}", source.get("git_blob", ""))
                and [source.get("width"), source.get("height")] == [1024, 1536],
                "合成来源或输出身份不符")
        keys = (*IDENTITY, "width", "height")
        require(all(actual[role].get(k) == source[k] for k in keys), "合成原始路线身份不符")
        if exact:
            require(all(approval[role].get(k) == source[k] for k in IDENTITY), "合成源与用户确认的原件身份不符")
    require(len({proof[k]["sha256"] for k in ("base", "donor", "output")}) == 3,
            "合成须有不同于两源的新输出")
    mapping = local_bytes(root, evidence["coordinate_map_path"])
    hashes = digest(mapping)
    require(hashes["sha256"] == evidence["coordinate_map_sha256"]
            and hashes["git_blob"] == evidence["coordinate_map_git_blob"], "合成实际像素映射摘要不符")
    rows = [json.loads(line) for line in mapping.splitlines()]
    require(len(rows) == evidence["coordinate_map_rows"] == actual["diff_assertions"]["changed_pixels"],
            "合成实际像素映射数量不符")
    proof["pixel_map"] = [[row[k] for k in ("target_x", "target_y", "donor_x", "donor_y")] for row in rows]
    proof["mapped_rgb"] = [tuple(row["rgb"]) for row in rows]
    proof["shoe_masks"] = actual["shoe_masks"]
    pixel_mapping(proof, (1024, 1536))
    return proof


def approved_prior(image, prior, proof):
    donor = proof["donor"]
    return (image.get("image_id") == IMAGE
            and prior.get("work_order_id") == ORDER
            and prior.get("image_version") == donor["version"]
            and prior.get("image_sha256") == donor["sha256"]
            and any(r.get("batch_round_id") == SOURCE_ROUND and r.get("batch_id") == prior.get("batch_id")
                    and r.get("review_phase") == "batch_rereview" and r.get("outcome") == "fail"
                    and (r.get("image_version"), r.get("image_sha256")) == (donor["version"], donor["sha256"])
                    for r in image.get("dot_reviews", [])))


def valid_batch(image, batch, proof):
    out = proof["output"]
    return (image.get("image_id") == IMAGE and batch.get("work_order_id") == ORDER
            and batch.get("budget_id") == IMAGE
            and (batch.get("start_image_version"), batch.get("start_image_sha256")) ==
            (out["version"], out["sha256"])
            and (batch.get("image_version"), batch.get("image_sha256")) ==
            (out["version"], out["sha256"])
            and timestamp(batch["opened_at"]) >= timestamp(proof["completed_at"]))


def batch_errors(root, image):
    batch = image.get("review_batch") or {}
    if KEY not in batch:
        return []
    try:
        proof = read_receipt(root, batch[KEY])
        require(batch.get(KEY_BLOB) == digest(local_bytes(root, batch[KEY]))["git_blob"]
                and valid_batch(image, batch, proof), "合成实读批须冻结合成原件、新版本、证据和原预算")
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        return [str(exc)]
    return []


def valid_transition(root, image, prior, following, opened_at=None):
    try:
        proof = read_receipt(root, following[KEY])
        frozen = all(prior.get(k) == following.get(k) for k in ("work_order_id", "image_id", "budget_id",
                     "presentation_id", "prior_actual_generation_rounds_in_same_presentation",
                     "maximum_total_actual_generation_rounds", "remaining_actual_presentation_generations"))
        return (approved_prior(image, prior, proof) and valid_batch(image, following, proof) and frozen
                and (opened_at is None or timestamp(following["opened_at"]) <= opened_at))
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        return False


def pixel_mapping(proof, size):
    width, height = size
    entries = proof["pixel_map"]
    require(isinstance(entries, list) and 0 < len(entries) <= 8192, "鞋面逐像素映射无效")
    mapping = {}
    groups = {}
    for row in entries:
        require(isinstance(row, list) and len(row) == 4 and all(type(value) is int for value in row),
                "鞋面必须使用精确的整数源坐标和目标坐标")
        x, y, source_x, source_y = row
        offset = source_x - x, source_y - y
        require(5 <= x < 510 and 772 <= y < 1533 and
                5 <= source_x < 510 and 772 <= source_y < 1533 and (x, y) not in mapping
                and max(map(abs, offset)) <= 8,
                "鞋面映射须保持在 G3、目标唯一且只使用邻近源像素")
        mapping[x, y] = source_x, source_y
        groups.setdefault(offset, set()).add((x, y))
    require(len(groups) == 2, "须分别提供两只鞋的独立整数平移掩膜")
    for pixels in groups.values():
        require(len(pixels) <= 4096
                and max(x for x, _ in pixels) - min(x for x, _ in pixels) < 64
                and max(y for _, y in pixels) - min(y for _, y in pixels) < 64, "单只鞋面掩膜超出局部范围")
        remaining = set(pixels)
        stack = [remaining.pop()]
        while stack:
            x, y = stack.pop()
            neighbors = remaining & {(x-1, y), (x+1, y), (x, y-1), (x, y+1)}
            remaining -= neighbors
            stack.extend(neighbors)
        require(not remaining, "每只鞋面的掩膜像素须连通")
    return mapping


def verify_pixels(proof, raw):
    try:
        from PIL import Image, ImageChops, ImageDraw
    except ImportError as exc:
        raise ValueError("合成像素验真缺少 Pillow 11.3.0，当前合成请求未通过") from exc
    opened = {}
    for role, payload in raw.items():
        spec = proof[role]
        require(all(spec[k] == v for k, v in digest(payload).items()), "合成原件的三重身份不符")
        with Image.open(BytesIO(payload), formats=["PNG"]) as img:
            require(img.size == (spec["width"], spec["height"]) and not img.is_animated,
                    "本次合成须保留同尺寸的单幅 PNG")
            opened[role] = img.convert("RGBA")
    base, donor, output = (opened[k] for k in ("base", "donor", "output"))
    mapping = pixel_mapping(proof, base.size)
    masks = {}
    for shoe in proof["shoe_masks"]:
        offset = tuple(shoe["donor_offset_xy"])
        points = {xy for xy, source in mapping.items() if (source[0] - xy[0], source[1] - xy[1]) == offset}
        require(points and offset not in masks and len(points) == shoe["actual_copied_pixels"],
                "鞋面真实轮廓与分组像素数量不符")
        contour = Image.new("1", base.size)
        ImageDraw.Draw(contour).polygon([tuple(vertex) for vertex in shoe["target_vertices"]], fill=1)
        require(all(contour.getpixel(point) for point in points), "禁止复制实际鞋面轮廓外的像素")
        masks[offset] = points
    require(len(masks) == 2 and set.union(*masks.values()) == mapping.keys(), "映射须完整受两个鞋面轮廓约束")
    expected = base.copy()
    for (target, source), recorded_rgb in zip(mapping.items(), proof["mapped_rgb"]):
        value = donor.getpixel(source)
        require(value[:3] == recorded_rgb and value != base.getpixel(target),
                "合成映射须对应真实 donor 颜色和实际改动的鞋面像素")
        expected.putpixel(target, value)
    require(ImageChops.difference(expected, output).getbbox(alpha_only=False) is None,
            "掩膜内必须等于鞋面源，掩膜外必须逐像素等于 v022")
