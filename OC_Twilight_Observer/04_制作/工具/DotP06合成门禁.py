#!/usr/bin/env python3
"""Verify only the explicitly authorized P06 shoes and P04 rear handle composites."""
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
P04 = "DS20261126-05-P04"
P04_ORDER = "READER-20261209-LAUNDRY-P04"
P04_AUTHORIZATION = LOG + "20261209_P04后短柄单处合成/P04单页局部合成用户确认.json"
P04_BASE = {
    "version": "v014", "bytes": 2508062,
    "sha256": "cacdbfb8c2ce1164367a05648ac0e28d270ca51bd7148bec5a0fb3c222fc97f0",
    "git_blob": "913284bbb9ffebdd1bd71eb12f55cf5be2b14e63",
}
P04_TARGET = {"x_min": 961, "y_min": 1219, "x_max": 975, "y_max": 1240}
# Recorded neighbor pixels of the same v014 rear handle, in half-open coordinates.
P04_SOURCE_BOX = (966, 1225, 973, 1231)
SCOPES = {
    IMAGE: {"order": ORDER, "source_round": SOURCE_ROUND, "authorization": AUTHORIZATION,
            "sources": {"base": "v022", "donor": "v025"}},
    P04: {"order": P04_ORDER, "source_round": P04_ORDER + "-R06", "authorization": P04_AUTHORIZATION,
          "sources": {"base": "v014"}},
}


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


def archive_name(version, image_id=IMAGE):
    require(image_id in SCOPES, "没有该图位的局部合成授权")
    return f"{image_id}_{version}_合成原图.png"


def read_receipt(root, path):
    proof = local_record(root, path)
    iid = proof.get("image_id")
    scope = SCOPES.get(iid)
    require(scope and (proof.get("schema_version"), proof.get("work_order_id"), proof.get("route")) ==
            (1, scope["order"], "PANEL_COMPOSITE")
            and proof.get("formal_round_id") is None and proof.get("formal_post_freeze_read_count") == 0
            and proof.get("image_uploaded_to_git") is False and proof.get("model_ledger_changed") is False
            and type(proof.get("model_call_count")) is int and proof["model_call_count"] == 0,
            "合成仅限本次已明确授权的洗衣页零模型修订")
    auth_path = scope["authorization"]
    authorization = local_bytes(root, auth_path)
    approval_pin = proof["approval"]
    require(approval_pin.get("path") == auth_path
            and approval_pin.get("source_git_blob") == digest(authorization)["git_blob"],
            "合成必须绑定已提交的用户确认原文")
    approval = json.loads(authorization)
    scopes = ("image_id", "work_order_id", "route", "model_call_count")
    require(all(approval.get(k) == proof.get(k) for k in scopes), "合成与用户确认范围不符")
    if iid == P04:
        require(approval.get("target_box") == P04_TARGET
                and approval.get("source_round_id") == scope["source_round"]
                and all(approval["base"].get(k) == v for k, v in P04_BASE.items())
                and "donor" not in proof, "P04 只可在已授权的后短柄框内用 v014 同图取样")
    evidence = proof["evidence"]
    actual = local_record(root, evidence["route_fact_path"])
    completed = evidence["zero_model_created_at"]
    require(actual.get("created_at") == completed and all(actual.get(k) == proof.get(k) for k in scopes),
            "合成原始路线事实不符")
    timestamp(completed)
    proof["completed_at"] = completed
    roles = {**scope["sources"], "output": None}
    newest_source_version = max(int(version[1:]) for version in scope["sources"].values())
    for role, exact in roles.items():
        source = proof[role]
        version = source.get("version")
        require(isinstance(version, str) and re.fullmatch(r"v[0-9]{3}", version)
                and (version == exact if exact else int(version[1:]) > newest_source_version)
                and type(source.get("bytes")) is int and 0 < source["bytes"] <= 32 * 1024 * 1024
                and re.fullmatch(r"[0-9a-f]{64}", source.get("sha256", ""))
                and re.fullmatch(r"[0-9a-f]{40}", source.get("git_blob", ""))
                and [source.get("width"), source.get("height")] == [1024, 1536],
                "合成来源或输出身份不符")
        keys = (*IDENTITY, "width", "height")
        actual_role = "source" if iid == P04 and role == "base" else role
        require(all(actual[actual_role].get(k) == source[k] for k in keys), "合成原始路线身份不符")
        if exact:
            require(all(approval[role].get(k) == source[k] for k in IDENTITY), "合成源与用户确认的原件身份不符")
    require(len({proof[k]["sha256"] for k in roles}) == len(roles), "合成须有不同于原件的新输出")
    mapping = local_bytes(root, evidence["coordinate_map_path"])
    hashes = digest(mapping)
    require(hashes["sha256"] == evidence["coordinate_map_sha256"]
            and hashes["git_blob"] == evidence["coordinate_map_git_blob"], "合成实际像素映射摘要不符")
    rows = [json.loads(line) for line in mapping.splitlines()]
    if iid == P04:
        source_map = actual["map"]
        require(source_map.get("file") == Path(evidence["coordinate_map_path"]).name
                and all(source_map.get(k) == value for k, value in hashes.items()),
                "P04 原始路线须绑定真实的逐点映射")
        diff_count = actual["pixel_diff"]["changed_rgb_pixels"]
    else:
        diff_count = actual["diff_assertions"]["changed_pixels"]
    require(len(rows) == evidence["coordinate_map_rows"] == diff_count, "合成实际像素映射数量不符")
    proof["pixel_map"] = [[row[k] for k in ("target_x", "target_y", "donor_x", "donor_y")] for row in rows]
    proof["mapped_rgb"] = [tuple(row["rgb"]) for row in rows]
    if iid == P04:
        require("donor" not in actual, "P04 路线事实不能列入外部 donor")
        proof["source_box_half_open"] = actual["source_box_half_open"]
        same_page_mapping(proof)
    else:
        proof["shoe_masks"] = actual["shoe_masks"]
        pixel_mapping(proof, (1024, 1536))
    return proof


def approved_prior(image, prior, proof):
    iid = proof.get("image_id", IMAGE)
    scope = SCOPES[iid]
    prior_output = proof["base"] if iid == P04 else proof["donor"]
    return (image.get("image_id") == iid
            and prior.get("work_order_id") == scope["order"]
            and prior.get("image_version") == prior_output["version"]
            and prior.get("image_sha256") == prior_output["sha256"]
            and any(r.get("batch_round_id") == scope["source_round"] and r.get("batch_id") == prior.get("batch_id")
                    and r.get("review_phase") == "batch_rereview" and r.get("outcome") == "fail"
                    and (r.get("image_version"), r.get("image_sha256")) ==
                    (prior_output["version"], prior_output["sha256"])
                    for r in image.get("dot_reviews", [])))


def valid_batch(image, batch, proof):
    out = proof["output"]
    iid = proof.get("image_id", IMAGE)
    return (image.get("image_id") == iid and batch.get("work_order_id") == SCOPES[iid]["order"]
            and batch.get("budget_id") == iid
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


def same_page_mapping(proof):
    source_box = proof["source_box_half_open"]
    require(isinstance(source_box, list) and len(source_box) == 4 and all(type(v) is int for v in source_box),
            "P04 须登记同柄可核对的半开源框")
    left, top, right, bottom = source_box
    min_x, min_y, max_x, max_y = P04_SOURCE_BOX
    require(min_x <= left < right <= max_x and min_y <= top < bottom <= max_y,
            "P04 同柄源框须位于 v014 后短柄的已核实邻近取样位置")
    rows = proof["pixel_map"]
    require(isinstance(rows, list) and 0 < len(rows) <= 330, "P04 单处像素映射无效")
    mapping = {}
    for row in rows:
        require(isinstance(row, list) and len(row) == 4 and all(type(v) is int for v in row),
                "P04 只接受整数原像素采样")
        x, y, sx, sy = row
        require(P04_TARGET["x_min"] <= x <= P04_TARGET["x_max"] and P04_TARGET["y_min"] <= y <= P04_TARGET["y_max"]
                and left <= sx < right and top <= sy < bottom and (x, y) != (sx, sy) and (x, y) not in mapping,
                "P04 映射超出授权短柄框或重复修改")
        mapping[x, y] = sx, sy
    return mapping


def verify_pixels(proof, raw):
    try:
        from PIL import Image, ImageChops, ImageDraw
    except ImportError as exc:
        raise ValueError("合成像素验真缺少 Pillow 11.3.0，当前合成请求未通过") from exc
    p04 = proof.get("image_id") == P04
    require(set(raw) == ({"base", "output"} if p04 else {"base", "donor", "output"}), "合成只可读取授权源")
    opened = {}
    for role, payload in raw.items():
        spec = proof[role]
        require(all(spec[k] == v for k, v in digest(payload).items()), "合成原件的三重身份不符")
        with Image.open(BytesIO(payload), formats=["PNG"]) as img:
            require(img.size == (spec["width"], spec["height"]) and not img.is_animated,
                    "本次合成须保留同尺寸的单幅 PNG")
            opened[role] = img.convert("RGBA")
    base, output = opened["base"], opened["output"]
    donor = base if p04 else opened["donor"]
    mapping = same_page_mapping(proof) if p04 else pixel_mapping(proof, base.size)
    if not p04:
        verify_shoe_masks(proof, mapping, base.size, Image, ImageDraw)
    expected = base.copy()
    for (target, source), recorded_rgb in zip(mapping.items(), proof["mapped_rgb"], strict=True):
        value = donor.getpixel(source)
        require(value[:3] == recorded_rgb and value != base.getpixel(target),
                "合成映射须对应真实来源颜色和实际改动像素")
        expected.putpixel(target, value)
    require(ImageChops.difference(expected, output).getbbox(alpha_only=False) is None,
            "掩膜内必须等于已登记源像素，掩膜外必须逐像素等于基底")


def verify_shoe_masks(proof, mapping, size, Image, ImageDraw):
    masks = {}
    for shoe in proof["shoe_masks"]:
        offset = tuple(shoe["donor_offset_xy"])
        points = {xy for xy, source in mapping.items() if (source[0] - xy[0], source[1] - xy[1]) == offset}
        require(points and offset not in masks and len(points) == shoe["actual_copied_pixels"],
                "鞋面真实轮廓与分组像素数量不符")
        contour = Image.new("1", size)
        ImageDraw.Draw(contour).polygon([tuple(vertex) for vertex in shoe["target_vertices"]], fill=1)
        require(all(contour.getpixel(point) for point in points), "禁止复制实际鞋面轮廓外的像素")
        masks[offset] = points
    require(len(masks) == 2 and set.union(*masks.values()) == mapping.keys(), "映射须完整受两个鞋面轮廓约束")
