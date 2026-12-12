#!/usr/bin/env python3
"""按正式 DS 交接批只读核对参考图和漫画页的首次调用输入。"""
import argparse
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from subprocess import CalledProcessError

from Dot场景道具合板 import board_ids, check_prompt, read_source, verify_board
from Dot本轮待办 import ledger_reader, read_facts, repository_file, validated_workflow
from 漫画提示词留档 import MANIFEST_PATH, prompt_digest, text_value, timestamp
from 漫画清单存储 import read_bytes
from 漫画生产清单 import ROOT, private_reference_batch, published_versions

ERRORS = (CalledProcessError, OSError, TypeError, ValueError, KeyError, AttributeError)
INITIAL_STATE = "awaiting_assets_and_new_render"
IMAGEGEN = "OpenAI built-in imagegen"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(root, name):
    return json.loads(repository_file(root, name).read_bytes())


def valid_version(value):
    return isinstance(value, str) and re.fullmatch(r"v[0-9]{3,}", value) is not None


def unique_ids(rows, label):
    require(isinstance(rows, list) and all(text_value(iid) for iid in rows)
            and len(set(rows)) == len(rows), f"{label}有缺失或重复的图位")
    return rows


def handoff_scope(data, root, handoff_path):
    workflow, orders = validated_workflow(data)
    handoff = read_json(root, handoff_path)
    cycle = handoff["cycle_id"]
    require(handoff.get("one_time_user_approved_early_handoff") is True and cycle != workflow["cycle_id"],
            "缺少独立首稿批的正式提前交接")
    members = handoff["stories"]
    ids = unique_ids([row["story_id"] for row in members], "交接批")
    require(ids and handoff.get("expected_count") == len(ids) and not handoff.get("missing_slots"),
            "交接篇目没有齐备")
    stories = {s["story_id"]: s for s in data["stories"] if s.get("cycle_id") == cycle}
    require(set(ids) == stories.keys(), "交接和生产清单的独立批篇目不一致")
    active_ids = set()
    own_order = orders.get(cycle)
    require(own_order and own_order.get("independent_initial") is True and own_order.get("cycle_id") == cycle
            and own_order.get("source_record") == handoff_path and own_order.get("parent_round_id") is None,
            "缺少与正式交接身份相符的独立首稿工单")
    for scope in (workflow, *orders.values()):
        if scope is own_order:
            continue
        active_ids.update(scope.get("image_ids", []))
        active_ids.update(scope.get("planned_image_ids", []))
        active_ids.update(row["image_id"] for row in scope.get("blocked_images", []))
        for wave in scope.get("rounds", []):
            active_ids.update(wave.get("members", {}))
            active_ids.update(wave.get("blocked", {}))
    jobs = {}
    for member in members:
        sid = member["story_id"]
        story = stories[sid]
        require(story.get("handoff_ready") is True and story.get("handoff_source") == handoff_path
                and member.get("state") == "ready_for_dot" and member.get("story_path") == story.get("source_story")
                and member.get("source_receipt") == story.get("source_receipt"), f"{sid} 与正式 DS 交接不符")
        bases = unique_ids(story["base_image_ids"], sid)
        refs = unique_ids(story.get("reference_image_ids"), sid)
        require(bases and len(bases) == story["page_count"] and refs, f"{sid} 正式基础页或参考图位未齐")
        require(len(set(bases + refs)) == len(bases + refs)
                and not active_ids.intersection(bases + refs) and not jobs.keys() & set(bases + refs),
                f"{sid} 的图位已归属另一个工单")
        jobs.update({iid: (sid, "reference") for iid in refs})
        jobs.update({iid: (sid, "comic") for iid in bases})
    order_ids = unique_ids(own_order.get("image_ids"), "正式独立工单")
    require(set(order_ids) == jobs.keys(), "正式独立工单范围与实际交接不符")
    return cycle, stories, jobs


def story_inputs(root, story, page_ids, ref_ids):
    sid, spec_path = story["story_id"], story["task_spec"]
    spec = read_json(root, spec_path)
    require(spec.get("schema") == "twilight.native-task-spec/v1" and spec.get("task_id") == sid
            and spec.get("route") == "MODEL_FULL_PAGE" and spec.get("source_story") == story["source_story"]
            and spec.get("source_revision") == story.get("source_revision")
            and spec.get("source_prose_unchanged") is True and spec.get("quoted_source_text_complete") is True,
            f"{sid} 的 TaskSpec、DS 原文或逐字校对状态不符")
    require(text_value(repository_file(root, story["source_story"]).read_text(encoding="utf-8")),
            f"{sid} 缺少 DS 正文原件")
    pages = spec["pages"]
    require([page["image_id"] for page in pages] == page_ids
            and [page["page"] for page in pages] == list(range(1, len(pages) + 1)),
            f"{sid} 的 TaskSpec 基础页身份或顺序不符")
    plan_path = story["initial_draft_plan"]
    require(PurePosixPath(plan_path).parent == PurePosixPath(spec_path).parent,
            f"{sid} 的正式拟发输入不在本篇目录")
    plan = read_json(root, plan_path)
    require(plan.get("schema") == "twilight.initial-draft-plan/v1" and plan.get("story_id") == sid
            and plan.get("cycle_id") == story["cycle_id"] and plan.get("source_record") == story["handoff_source"]
            and plan["items"].keys() == set(page_ids + ref_ids),
            f"{sid} 的正式拟发输入图位不齐或越界")
    evidence_path = plan.get("preparation_evidence")
    require(text_value(evidence_path), f"{sid} 缺少参考准备依据")
    evidence = read_json(root, evidence_path)
    require(evidence.get("story_id") == sid and isinstance(evidence.get("founded_refs"), list)
            and evidence["founded_refs"], f"{sid} 缺少正式对账中已成立的参考原件")
    return plan_path, plan["items"], {page["image_id"]: page for page in pages}, evidence_path, evidence["founded_refs"]


def planned_references(iid, item, story, image, evidence, founded):
    refs = item["references"]
    require(isinstance(refs, list) and all(isinstance(ref, dict) for ref in refs), "缺少有序参考清单")
    require([ref.get("order") for ref in refs] == list(range(1, len(refs) + 1))
            and all(type(ref.get("order")) is int and text_value(ref.get("role"))
                    and text_value(ref.get("inheritance")) for ref in refs), "参考顺序、职责或不继承项未冻结")
    require(len(refs) <= 5, "Dot 内置 imagegen 一次最多接收 5 张参考，须先修订输入计划")
    dynamic = [ref["image_id"] for ref in refs if "image_id" in ref]
    require("scene_context" not in item, "新稿须上传场景原件或场景道具合板，不能用 scene_context 文字替代")
    boards = [r for r in refs if "input_board" in r]
    if boards:
        require(image["kind"] == "comic" and len(boards) == 1 and boards[0] is refs[-1],
                "仅基础页末位可上传一张场景道具合板")
        ids = board_ids(boards[0], image, story)
        extra = boards[0]["input_board"].get("second_scene")
        require(extra not in dynamic, "补充场景已单独上传")
        dynamic.extend(key for key in ids if key != extra)
    require(id_scope_ok(iid, dynamic, story), "参考依赖重复、自指或超出本篇")
    if image["kind"] == "comic":
        prepared = image.get("initial_reference_preparation") or {}
        required = prepared.get("required_image_ids")
        require(prepared.get("evidence") == evidence and isinstance(required, list) and set(required) == set(dynamic),
                "本页所需参考图位或参考准备依据与清单不一致")
        fields = ("path", "bytes", "sha256")
        intended = {tuple(ref[key] for key in fields) for ref in refs if "image_id" not in ref and "input_board" not in ref}
        expected_first = tuple(founded[0][key] for key in fields)
        require(refs and tuple(refs[0].get(key) for key in fields) == expected_first
                and all(tuple(ref[key] for key in fields) in intended for ref in founded),
                "首张身份参考或已成立参考原件与正式对账不符")
    require(bool(refs) != (item.get("text_only") is True) and (refs or image["kind"] == "reference"),
            "未冻结实际参考，或未确认为纯文字生成")
    return refs


def id_scope_ok(iid, ids, story):
    return all(text_value(ref) and ref != iid for ref in ids) and len(set(ids)) == len(ids) and (
        set(ids) <= set(story["reference_image_ids"])
    )


def prompt_input(root, item, story, page):
    name = item.get("prompt_path")
    require(text_value(name) and text_value(item.get("prompt_sha256")), "缺少实际拟发全文或摘要")
    require(PurePosixPath(name).is_relative_to(PurePosixPath(story["task_spec"]).parent)
            and PurePosixPath(name).suffix == ".txt", "拟发全文须位于本篇目录内的 UTF-8 文本文件")
    raw = repository_file(root, name).read_bytes()
    body = raw.decode("utf-8")
    digest = prompt_digest(raw)
    require(body.strip() and "\0" not in body and digest == item["prompt_sha256"], "拟发全文为空或摘要与冻结值不符")
    if page is not None:
        for ref in item["references"]:
            if "input_board" in ref:
                check_prompt(ref, body)
        for panel in page["panels"]:
            required = [panel.get("caption"), *(entry["text"] for entry in panel.get("dialogue", [])),
                        *(entry["text"] if isinstance(entry, dict) else entry for entry in panel.get("signs", []))]
            require(all(not line or line in body for line in required),
                    f"拟发全文缺少 TaskSpec 第 {panel['panel']} 格要求的可见文字")
    return name, digest


def image_file(root, name, size, digest, digest_for):
    require(type(size) is int and size > 0 and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest), "参考原件缺少字节数或 SHA-256")
    path = repository_file(root, name)
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise ValueError(f"缺少参考原件 {name}。从其正式提交或私有原件档取回同一文件后重查") from exc
    require(path.is_file() and stat.st_size == size
            and digest_for(path, stat.st_size, stat.st_mtime_ns) == digest, f"参考原件类型、字节数或摘要不符：{name}")


def frozen_dependency(root, dep, ledger_for):
    iid, version = dep["image_id"], dep.get("version")
    summary, calls = ledger_for(iid)
    require(not summary.get("error") and not summary["inflight"] and valid_version(version) and dep.get("path"),
            f"{iid} 未有已登记的参考原件或账本仍在途")
    latest = summary["latest_terminal"]
    identity = dep.get("identity") or {}
    call = next((call for call in calls if call["attempt"] == latest.get("attempt")), {})
    terminal = call.get("terminal", {})
    require(latest.get("state") == "completed" and latest.get("image_version") == version
            and latest.get("sha256") == identity.get("sha256") and terminal.get("bytes") == identity.get("bytes")
            and call.get("target_id") == iid and call.get("tool") == terminal.get("tool") == IMAGEGEN
            and text_value(terminal.get("tool_receipt")), f"{iid} 缺少当前版本的真实完成回执")
    began, ended = timestamp(call.get("started_at")), timestamp(terminal.get("completed_at"))
    require(began is not None and ended is not None and began <= ended
            and text_value(terminal.get("output_path_or_error")),
            f"{iid} 的实际调用时间或原件回执不完整")
    return {"path": dep["path"], "version": version, "bytes": identity.get("bytes"), "sha256": identity.get("sha256")}


def preflight(data, root, plan, local_facts=(), image_ids=()):
    """plan 是清单绑定的正式每日交接 JSON 仓库路径。"""
    cycle, stories, jobs = handoff_scope(data, root, plan)
    images = {image["image_id"]: image for image in data["images"]}
    ledger_for = ledger_reader(root, images, local_facts)

    @lru_cache(maxsize=None)
    def inputs(sid):
        story = stories[sid]
        return story_inputs(root, story, story["base_image_ids"], story["reference_image_ids"])

    @lru_cache(maxsize=None)
    def formal_budget(path):
        return read_json(root, path)

    @lru_cache(maxsize=None)
    def source_facts(path):
        return [*read_facts(repository_file(root, path)), *local_facts]

    read_asset = lru_cache(maxsize=None)(read_source)

    @lru_cache(maxsize=1)
    def private_inputs():
        archive = private_reference_batch(data, root, cycle)
        if archive:
            require(set(archive) == {iid for iid, (_, k) in jobs.items() if k == "reference"},
                    "参考私档不完整")
            for asset in archive.values():
                original = frozen_dependency(root, asset, ledger_for)
                path = repository_file(root, original["path"])
                require(path == root.resolve() / original["path"] and path.is_file(),
                        f"须先取回私档原件 {original['path']}")
                stat = path.stat()
                digest, blob, dimensions = private_identity(path, stat.st_size, stat.st_mtime_ns)
                require(stat.st_size == original["bytes"] and digest == original["sha256"]
                        and blob == asset["identity"]["git_blob"] and dimensions == (asset["width"], asset["height"]),
                        f"参考原件类型、字节数或摘要不符：{original['path']}")
        return archive

    @lru_cache(maxsize=1)
    def pending_reference_reviews():
        if private_inputs():
            return []
        refs = {iid: images[iid] for iid, (sid, kind) in jobs.items() if kind == "reference"}
        _, published = published_versions(refs, root)
        return [iid for iid, ref in refs.items() if iid not in published
                or ref.get("release_eligible") is not True
                or (ref.get("review_batch") or {}).get("status") != "completed"]

    @lru_cache(maxsize=None)
    def private_identity(path, size, modified):
        raw, frozen = read_asset(path, size, modified)
        require(raw[:16] == b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" and len(raw) >= 24, "私档须为原始 PNG")
        return (frozen["sha256"], frozen["git_blob"],
                (int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")))

    @lru_cache(maxsize=None)
    def digest_for(path, size, modified):
        if path.parent == root.resolve() / ".cache/dot-private":
            return private_identity(path, size, modified)[0]
        with path.open("rb") as source:
            head = source.read(12)
            require(head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
                    or (head[:4] == b"RIFF" and head[8:] == b"WEBP"), "参考原件必须是 PNG、JPEG 或 WebP 图片")
            source.seek(0)
            return hashlib.file_digest(source, "sha256").hexdigest()

    selected = unique_ids(list(image_ids), "本次预检") if image_ids else list(jobs)
    require(set(selected) <= jobs.keys(), "本次图位超出正式独立交接批")
    results = []
    for iid in selected:
        sid, kind = jobs[iid]
        result = {"image_id": iid, "story_id": sid, "kind": kind, "status": "blocked"}
        try:
            image = images[iid]
            require(image.get("story_id") == sid and image.get("kind") == kind, "图位、故事或目标类型不符")
            ledger, calls = ledger_for(iid)
            result["ledger"] = ledger
            require(not ledger.get("error"), f"正式单图预算或事实账本不齐：{ledger.get('error')}")
            require(image.get("native_budget_source") == stories[sid].get("native_budget_source")
                    and ledger["source"] == stories[sid].get("native_request_fact_source"),
                    "图位预算与本篇权威账本路径不符")
            budget = formal_budget(image["native_budget_source"])
            require(budget.get("schema") == "twilight.native-image-request-budget/v2"
                    and budget.get("story_id") == sid and budget.get("budget_scope") == "image"
                    and budget.get("authorization_status") == "user_confirmed"
                    and text_value(budget.get("authorization_source"))
                    and type(ledger.get("limit")) is int and ledger["limit"] > 0
                    and ledger.get("historical_limit_only") is not True, "缺少首稿正式单图额度或授权来源")
            require(not ledger["inflight"], "已有在途调用，先核对真实结果")
            previous = ledger["latest_terminal"].get("state")
            require(previous != "completed", "已有完成调用，取回原件和回执并续接现版")
            require(previous != "failed", "已有失败调用，核对实际回执和原件后按原图位记录续接依据")
            require(not ledger["used"] and not calls and not any(
                iid in (row.get("target_id"), row.get("budget_id")) for row in source_facts(ledger["source"])
            ), "已有调用，请先续接真实结果或失败事实")
            require(image.get("state") == INITIAL_STATE
                    and not any(image.get(key) for key in ("path", "version", "identity", "review_batch",
                                                          "latest_candidate_handoff", "dot_repairs", "dot_reviews")),
                    "已有图或审修状态，须按原记录续接")
            source, items, pages, evidence, founded = inputs(sid)
            item = items[iid]
            version = item.get("version")
            require(valid_version(version), "首稿拟定输出版本未冻结")
            page = pages.get(iid)
            require(kind == "reference" or (page is not None and image.get("page") == page["page"]
                    and image.get("layout_source") == stories[sid]["task_spec"]), "正式图位与当前 TaskSpec 页不符")
            name, digest = prompt_input(root, item, stories[sid], page)
            refs = planned_references(iid, item, stories[sid], image, evidence, founded)
            if kind == "comic" and (pending := pending_reference_reviews()):
                result["pending_reference_image_ids"] = pending
                raise ValueError("参考批尚未全审并以合格原件入库；按原参考轮补审和归档后重查")
            checked_refs = []
            for ref in refs:
                if "input_board" in ref:
                    private = private_inputs()
                    if not private:
                        for key in board_ids(ref, image, stories[sid]):
                            frozen_dependency(root, images[key], ledger_for)
                    verify_board(root, image, stories[sid], private or images, ref, repair=False,
                                 private=bool(private), read=read_asset)
                    checked_refs.append(ref)
                    continue
                dependency = ref.get("image_id")
                require(not dependency or not any(key in ref for key in ("path", "sha256", "bytes")),
                        "正式参考图位不能被拟发输入另指定原件")
                if dependency:
                    asset = private_inputs().get(dependency, images[dependency])
                    require(asset.get("story_id") == sid and asset.get("kind") == "reference", "依赖不是本篇参考")
                    ref = {**ref, **frozen_dependency(root, asset, ledger_for)}
                else:
                    require(not ref["path"].startswith(".cache/"), "缓存文件只能作为已核验的合板或已登记的私档原件上传")
                image_file(root, ref["path"], ref["bytes"], ref["sha256"], digest_for)
                checked_refs.append(ref)
            require(len({ref["path"] for ref in checked_refs}) == len(checked_refs), "参考原件路径重复")
            result.update(status="passed", attempt=1, image_version=version, input_plan=source, prompt_path=name,
                          prompt_sha256=digest, ordered_references=checked_refs, text_only=not checked_refs,
                          prompt_use="reference" if kind == "reference" else "draft")
        except ERRORS as exc:
            result["blockers"] = [str(exc)]
        results.append(result)
    passed = sum(row["status"] == "passed" for row in results)
    status = "passed" if passed == len(results) else "partial" if passed else "blocked"
    return {"operation": "initial_draft_preflight", "ok": bool(passed), "status": status, "send_authorized": False,
            "cycle_id": cycle, "handoff_source": plan, "items": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", required=True, help="仓库相对路径，指向生产清单登记的正式每日交接 JSON")
    parser.add_argument("--image", action="append", default=[], help="限制为指定正式图位，可多次传入")
    parser.add_argument("--local-facts", type=Path, action="append", default=[], help="同时核对未上传的真实调用事实 JSONL")
    args = parser.parse_args()
    try:
        data = json.loads(read_bytes(repository_file(ROOT, MANIFEST_PATH)))
        local = [row for path in args.local_facts for row in read_facts(path)]
        report = preflight(data, ROOT, args.plan, local, args.image)
    except ERRORS as exc:
        report = {"operation": "initial_draft_preflight", "ok": False, "status": "blocked",
                  "send_authorized": False, "error": str(exc), "items": []}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
