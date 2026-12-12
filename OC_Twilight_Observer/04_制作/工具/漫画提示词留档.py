"""从调用事实、实发文本、逐图实读及 Git 发布记录核对日更漫画的提示词。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from zoneinfo import ZoneInfo

import 漫画清单存储 as storage

MANIFEST_PATH = storage.MANIFEST
FACT_NAME = "原生调用事实.jsonl"
BRANCH = "refs/heads/codex/curated"
DOT_WORKFLOW_POLICY = "dot-independent-v1"
SHANGHAI = ZoneInfo("Asia/Shanghai")


REPAIR_CANDIDATE_COUNT = 3


def repair_candidate_group(row):
    rid, bid, number = (row.get(k) for k in ("batch_round_id", "review_batch_id", "review_round"))
    return rid if text_value(rid) else None, bid if text_value(bid) else None, number if type(number) is int else None


def effective_candidate_fact(row):
    """W36 v034 的发前队列未给槽位。只更正这次真实调用的分类，原始启动和完成行仍用于审计。"""
    # 发前队列和两条原始账本见 20261210_0643接续/W36-P08-v034单次返修补正.json。
    keys = ("target_id", "budget_id", "attempt", "started_at", "image_version",
            "batch_round_id", "review_batch_id", "review_round", "prompt_sha256", "repair_candidate_slot")
    if (tuple(row.get(key) for key in keys) ==
            ("DS20261126-01-P08", "DS20261126-01-P08", 34, "2026-12-09T22:55:17.850Z", "v034",
             "WEIYANG-20261126-W36", "DS20261126-01-P08:20261210-CLOSE-FACE-DIALOGUE", 1,
             "a6651e03b733b2f38f497a70e1cdaa9d8a0512bb90751d7029be56301683ae1c", 1)
            and (row.get("state") == "started" or (row.get("state") == "completed" and
                 row.get("sha256") == "560b1050ebfaf744101fe398a3b63ca9a10f5511ffe87734324018eda35fbb63"))):
        return {key: value for key, value in row.items() if key != "repair_candidate_slot"}
    return row


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def text_value(value):
    return isinstance(value, str) and bool(value.strip())


def production_actor_allowed(record, actor_key):
    # 历史主 Agent 凭据没有 workflow_policy，只有明确版本的 Dot 新凭据走独立职责。
    actor = record.get(actor_key)
    policy = record.get("workflow_policy")
    return ((actor == "main" and policy is None)
            or (actor == "dot" and policy == DOT_WORKFLOW_POLICY))


def next_day_description(iteration):
    abandoned_at = timestamp(iteration.get("abandoned_at"))
    iterated_at = timestamp(iteration.get("iterated_at"))
    return (abandoned_at is not None and iterated_at is not None
            and iterated_at.astimezone(SHANGHAI).date() > abandoned_at.astimezone(SHANGHAI).date())


def repo_path(value):
    return (text_value(value) and not value.startswith(("/", "-")) and
            not any(c in value for c in ("\\", ":", "\0", "\n")) and
            all(part not in ("", ".", "..", ".git") for part in value.split("/")))


def git(root, *args, check=True):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True)
    if check and result.returncode:
        raise ValueError(f"Git {args[0]} 未能取得所需证据")
    return result


def historical_manifest(root, revision, history=None):
    if history is None:
        return storage.read_git(root, revision)
    # 固定历史的每个文件均须独立授权，不能凭已授权的索引去工作树或映射后的提交补读。
    return storage.expand(history.read(revision, MANIFEST_PATH), lambda name: history.read(revision, name))


def staged_manifest(root):
    index = git(root, "show", ":" + MANIFEST_PATH).stdout
    names = storage.part_names(index)
    changes = git(root, "diff", "--cached", "--no-renames", "--raw", "-z", "--", MANIFEST_PATH, storage.PART_DIR).stdout
    fields = changes.split(b"\0")
    for header, path in zip(fields[::2], fields[1::2]):
        name = path.decode()
        _, mode, _, _, status = header.split()
        if mode != b"100644" or (name != MANIFEST_PATH and (status != b"A" or name not in names)):
            raise ValueError(f"暂存只能新增本次索引引用的清单分块，不能夹带无关文件、改写或移除旧块：{name}")
    return storage.read_git(root, "")


def remote_revision(root):
    lines = git(root, "ls-remote", "--exit-code", "origin", BRANCH).stdout.splitlines()
    if len(lines) != 1 or lines[0].split()[1].decode() != BRANCH:
        raise ValueError("无法核对 codex/curated 的真实远端引用")
    revision = lines[0].split()[0].decode()
    if git(root, "cat-file", "-e", revision + "^{commit}", check=False).returncode:
        git(root, "fetch", "--quiet", "--no-tags", "origin", revision)
    return revision


def ledger_paths(data):
    paths = set()
    for story in data.get("stories", []):
        source = story.get("native_budget_source") or story.get("source_story")
        if repo_path(source):
            paths.add(str(PurePosixPath(source).with_name(FACT_NAME)))
    return paths


def rows_from(raw, name):
    rows = []
    for n, line in enumerate((raw or b"").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError
        except (UnicodeError, ValueError) as exc:
            raise ValueError(f"{name} 第 {n} 行不是调用事实对象") from exc
        rows.append((n, row))
    return rows


def signature(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def occurrence_key(row):
    return row.get("target_id"), row.get("started_at")


def legacy_predecessors(rows, cutoff):
    """从固定基线中的旧篇级调用补齐查找字段，原始账本保持原样。"""
    calls = defaultdict(list)
    for _, row in rows:
        budget, attempt = row.get("budget_id"), row.get("attempt")
        if text_value(budget) and type(attempt) is int:
            calls[budget, attempt].append(row)
    for (budget, _), pair in calls.items():
        if len(pair) != 2:
            continue
        start, end = pair
        if (start.get("state") != "started" or end.get("state") != "completed" or
                start.get("task_id") != budget or end.get("task_id") != budget):
            continue
        target, path = start.get("target_id"), start.get("prompt_path")
        began, finished = timestamp(start.get("started_at")), timestamp(end.get("completed_at"))
        if (not text_value(target) or target == budget or not text_value(path) or
                not began or not finished or not began <= finished < cutoff or
                not text_value(start.get("tool")) or end.get("tool") != start["tool"] or
                not re.fullmatch(r"[0-9a-f]{64}", str(end.get("sha256")))):
            continue
        if any(end.get(field) not in (None, start.get(field)) for field in
               ("target_id", "started_at", "prompt_path", "prompt_sha256")):
            continue
        if not end.get("target_id") or not end.get("prompt_path"):
            yield dict(end, target_id=target, prompt_path=path,
                       prompt_sha256=end.get("prompt_sha256") or start.get("prompt_sha256"))


def prompt_digest(raw):
    return hashlib.sha256(raw).hexdigest()


def cutover_rows(root, tip, policy, cutoff, blob, *, history=None):
    """核对固定的旧会话尾批证据，保留真实合并提交与后补时间。"""
    ref = policy.get("cutover_evidence_commit")
    if ref is None:
        return {}
    ref_current = history.commit(ref) if history is not None else ref
    if (not re.fullmatch(r"[0-9a-f]{40}", str(ref)) or
            (history is None and git(root, "merge-base", "--is-ancestor", ref, tip, check=False).returncode)):
        raise ValueError("逐次留档切换凭据须来自当前分支的历史提交")
    read = history.read if history is not None else blob
    evidence = json.loads(read(ref, policy.get("cutover_evidence_path")) or b"{}")
    first_read = timestamp(evidence.get("first_observed_new_prompt"))
    start_commit = evidence.get("publication_with_multiple_started")
    if (timestamp(evidence.get("policy_effective_at")) != cutoff or not first_read or first_read <= cutoff or
            not re.fullmatch(r"[0-9a-f]{40}", str(start_commit)) or
            (history is None and git(root, "merge-base", "--is-ancestor", start_commit, ref, check=False).returncode)):
        raise ValueError("逐次留档的切换时段或原始调用提交无法核对")
    if history is not None:
        start_current, end_current = history.ancestor(start_commit, ref)
        if end_current != ref_current:
            raise ValueError("切换凭据目标不一致")
    else:
        start_current = start_commit
    grouped = (history.committer_time(start_commit) if history is not None
               else git(root, "show", "-s", "--format=%cI", start_current).stdout.decode().strip())
    grouped_at = timestamp(grouped)
    if not grouped_at or not cutoff <= grouped_at < first_read:
        raise ValueError("原始合并提交超出旧会话的切换时段")
    entries = {}
    for row in evidence["raw_results_after_cutoff"]:
        key = (row["id"], row["started"])
        start, end = timestamp(row["started"]), timestamp(row["completed"])
        if (key in entries or not start or not end or not cutoff <= start <= end <= grouped_at or
                row.get("original_start_commit") != start_commit):
            raise ValueError("补档调用不属于已封存的切换窗口")
        entries[key] = (row, ref, start_commit)
    return entries


def recover_cutover(entry, start, end, ledger, image, source, blob, prompt, *, history=None):
    row, exact_commit, started_commit = entry
    original_path, _ = row["prompt"]
    receipt_path, _ = row["receipt"]
    exact_path = row["exact_prompt_sidecar"]
    digest = row["actual_prompt_sha256"]
    read = history.read if history is not None else blob
    original = read(started_commit, original_path)
    exact = read(exact_commit, exact_path)
    raw_receipt = read(exact_commit, receipt_path)
    receipt = json.loads(raw_receipt or b"{}")
    original_rows = rows_from(read(started_commit, ledger), ledger)
    if history is not None:
        earlier_rows = rows_from(history.read(history.first_parent(started_commit), ledger, allow_absent=True), ledger)
    else:
        earlier_rows = rows_from(blob(started_commit + "^", ledger), ledger)
    if (start.get("prompt_sha256") or start.get("prompt_use") or end.get("prompt_sha256") or
            start.get("attempt") != row["attempt"] or end.get("attempt") != row["attempt"] or
            end.get("completed_at") != row["completed"] or end.get("sha256") != row["sha"] or
            start.get("prompt_path") != original_path or end.get("prompt_path") != original_path or
            receipt.get("started") != start or receipt.get("result") != end or
            blob(source, receipt_path) != raw_receipt or not any(r == start for _, r in original_rows) or
            any(r == start for _, r in earlier_rows)):
        raise ValueError("追加补档与原始调用、工具回执或账本首次发布不符")
    if (exact is None or len(exact) != row["actual_prompt_utf8_bytes"] or exact + b"\n" != original or
            (history.read(history.first_parent(exact_commit), exact_path, allow_absent=True)
             if history is not None else blob(exact_commit + "^", exact_path)) is not None
            or not row.get("published_prompt_has_extra_final_lf")):
        raise ValueError("补档全文与原文件的行尾差异或首次补档提交不符")
    if history is None:
        prompt(exact_commit, exact_path, digest)
    elif not exact.strip() or b"\x00" in exact or prompt_digest(exact) != digest:
        raise ValueError("补档全文不可读或实发摘要不符")
    else:
        exact.decode("utf-8")
    prompt(source, exact_path, digest)
    fix = next((f for f in image.get("dot_repairs", []) if f.get("started_at") == row["started"]
                and f.get("action") == "repaired" and f.get("target") == "image"), {})
    if (fix.get("output_sha256") != end["sha256"] or fix.get("prompt_path") != original_path or
            fix.get("tool_receipt") != receipt_path or fix.get("completed_at") != end["completed_at"] or
            not all(fix.get(k) for k in ("input_version", "input_sha256", "output_version", "addressed_issue_ids"))):
        raise ValueError("追加补档未能绑定实际返修输入、问题和输出")
    return fix


W08_LEDGER = ("OC_Twilight_Observer/02_故事/每日DS短篇_20261126/01_还差一针/原生调用事实.jsonl")
W08_RECORDED = "b141c81d092c95df03a71b5039fd01cedaee8f9b"
W08_CALLS = {
    "DS20261126-01-P07": (19, "v019", "39574f402a78fc97e32fff2371ea65b04c75407c",
                          "20261201_GitHub原件读取修复/P07_attempt19", "工作原图归档身份.json"),
    "DS20261126-01-P08": (16, "v016", "77b8036c40e5cc9a87e17dc941743bb5a3b916f4",
                          "20261201_Dot提示词优先与主动催办/P08_attempt16", "实发时间和提示词身份补证.json"),
}


def w08_native_archive(root, tip, source, blob, selected, *, history=None):
    """只恢复两次已归档的旧工具记录。保留原用途和时钟来源，图面仍走单独的门禁。"""
    ids = [iid for iid in W08_CALLS if selected(iid)]
    if not ids:
        return {}
    if history is not None:
        history.commit(W08_RECORDED)
    elif git(root, "merge-base", "--is-ancestor", W08_RECORDED, tip, check=False).returncode:
        return {}

    def pinned(ref, path):
        raw = history.read(ref, path) if history is not None else blob(ref, path)
        if not raw or raw != blob(source, path):
            raise ValueError(f"W08 固定原始凭据缺失或已变更：{path}")
        return raw

    current = rows_from(blob(source, W08_LEDGER), W08_LEDGER)
    records = {}
    for iid in ids:
        attempt, version, terminal_commit, evidence_dir, sidecar_name = W08_CALLS[iid]
        evidence_dir = "OC_Twilight_Observer/04_制作/日志/" + evidence_dir + "/"
        sidecar = json.loads(pinned(W08_RECORDED, evidence_dir + sidecar_name))
        original_rows = rows_from(history.read(terminal_commit, W08_LEDGER) if history is not None
                                  else blob(terminal_commit, W08_LEDGER), W08_LEDGER)
        original = [r for _, r in original_rows if (r.get("target_id"), r.get("attempt")) == (iid, attempt)]
        active = [r for _, r in current if (r.get("target_id"), r.get("attempt")) == (iid, attempt)]
        if len(original) != 2 or active != original:
            raise ValueError(f"{iid} 第{attempt}次与固定的原始账本起止记录不符")
        start, end = original
        terminal = json.loads(pinned(terminal_commit, evidence_dir + "实发终态.json"))
        clock = start.get("started_at")
        digest = start.get("prompt_sha256")
        clock_source = "原始调用账本"
        if iid == "DS20261126-01-P08":
            receipt = end.get("tool_receipt") or {}
            if (clock is not None or end.get("started_at") is not None or digest is not None or
                    sidecar.get("record_type") != "supplement_do_not_overwrite_actual_events" or
                    sidecar.get("stable_call_association") != f"{iid}/{attempt}/{version}" or
                    sidecar.get("native_output_basename") != receipt.get("tool_native_basename") or
                    sidecar.get("native_provider_request_id") is not None or
                    sidecar.get("terminal_at") != end.get("completed_at") or
                    sidecar.get("terminal_commit") != terminal_commit or
                    sidecar.get("started_commit") != end.get("started_commit") or
                    sidecar.get("prompt_commit") != start.get("intended_prompt_commit") or
                    sidecar.get("prompt_path") != start.get("prompt_path")):
                raise ValueError(f"{iid} 第{attempt}次的任务时钟补证未绑定原始调用")
            clock, digest = sidecar["started_at"], sidecar["prompt_sha256"]
            clock_source = sidecar["started_at_source"]
            output = sidecar["archived_original"]
        else:
            if (start != json.loads(pinned(terminal_commit, evidence_dir + "实发started.json")) or
                    sidecar.get("tool_event_commit") != terminal_commit or start.get("prompt_use") != "actual"):
                raise ValueError(f"{iid} 第{attempt}次的编辑回执未绑定原始调用")
            output = dict(sidecar, path=sidecar["archive_path"], blob=sidecar["source_git_blob"])
        prompt_path = start["prompt_path"]
        prompt_commit = start["intended_prompt_commit"]
        pixels = pinned(W08_RECORDED, output["path"])
        body = pinned(prompt_commit, prompt_path)
        began, ended = timestamp(clock), timestamp(end.get("completed_at"))
        if (start.get("state") != "started" or end.get("state") != "completed" or end != terminal or
                any(r.get("image_version") != version or r.get("tool") != "image_gen.imagegen" or
                    r.get("prompt_path") != prompt_path or r.get("budget_id") != iid for r in original) or
                not began or not ended or began > ended or prompt_digest(body) != digest or
                len(pixels) != end.get("bytes") or prompt_digest(pixels) != end.get("sha256") or
                (history.blob_id(W08_RECORDED, output["path"], expected_blob=output["blob"], expected_sha256=end["sha256"])
                 if history is not None else git(root, "rev-parse", f"{W08_RECORDED}:{output['path']}").stdout.decode().strip()) != output["blob"]):
            raise ValueError(f"{iid} 第{attempt}次的实发全文、原图或工具结果与固定证据不符")
        archive = {"image_id": iid, "attempt": attempt, "image_version": version, "state": "completed",
                   "started_at": clock, "started_at_source": clock_source, "ledger_started_at": start.get("started_at"),
                   "prompt_use": start.get("prompt_use"), "source_prompt_use": sidecar.get("prompt_use", "actual"),
                   "prompt_path": prompt_path, "prompt_commit": prompt_commit, "prompt_sha256": digest,
                   "publication_status": "historical_input_verified"}
        for row in original:
            records[signature(row)] = archive
    return records


W08_API_ARCHIVE = "d51579cb08cea6166497342c3080c330b9da3793"
W08_API_TERMINALS = {
    ("DS20261126-01-P07", 17): "fc6c215093fcc7dfecb3868e56d1a9c49385c44d",
    ("DS20261126-01-P08", 15): "4e1de7feb5e9c9a7d77136c6e79e4723667296bb",
    ("DS20261126-01-P07", 18): "741178bc43c6b39fb90acff95099f16479459eb0",
}
W08_REJECTED_TRIAL_KEY = ("DS20261126-01-P08", "2026-12-01T10:13:29.234344+08:00")
W08_REJECTED_TRIAL_VERSION = "v015"
W08_REJECTED_TRIAL_SHA256 = "e3d7dfdb6b1fb71630a34e6655892ea63c59b37a2d0e1118402fb5c1d709c8b9"
W08_REJECTED_TRIAL_PROMPT_SHA256 = "00475adb63a5c9b4f93dcc010a1bafd2cbcc4ad68c2720d93ea4e1574d5be8c9"
W08_REJECTED_TRIAL_OUTPUT = ("OC_Twilight_Observer/02_故事/每日DS短篇_20261126/01_还差一针/"
                             "制作素材/20261201_两页修正/历史试验_未采纳/DS20261126-01-P08_v015_模型原图.png")
W08_REJECTED_TRIAL_DECISION = ("OC_Twilight_Observer/04_制作/日志/20261201_Responses2.6两页试修/"
                               "用户纠正与缓存复核.md")


def w08_rejected_trial_matches(start, end):
    return (occurrence_key(start) == occurrence_key(end) == W08_REJECTED_TRIAL_KEY
            and start.get("attempt") == end.get("attempt") == 15
            and start.get("image_version") == end.get("image_version") == W08_REJECTED_TRIAL_VERSION
            and start.get("prompt_sha256") == end.get("prompt_sha256") == W08_REJECTED_TRIAL_PROMPT_SHA256
            and start.get("execution") == end.get("execution") == "user_authorized_two_page_trial"
            and start.get("prompt_use") == end.get("prompt_use") == "repair"
            and start.get("state") == "started" and end.get("state") == "completed"
            and end.get("sha256") == W08_REJECTED_TRIAL_SHA256 and end.get("bytes") == 2503140)


def archive_w08_rejected_trial(start, end, pinned):
    if not w08_rejected_trial_matches(start, end):
        raise ValueError("W08 拒绝归档的版本、调用时间、实发摘要或原图身份与第15次试修不符")
    decision = pinned("f9b08acd02fd131f97d1c9629a15eff51d994036", W08_REJECTED_TRIAL_DECISION)
    if "两张试修候选均不放行".encode() not in decision:
        raise ValueError("W08 第15次试修缺少原始不放行裁决")
    raw_output = pinned("fbd1d6bef659815388de6a2ac67bd8ad3f48cf59", W08_REJECTED_TRIAL_OUTPUT)
    if len(raw_output) != end["bytes"] or hashlib.sha256(raw_output).hexdigest() != end["sha256"]:
        raise ValueError("W08 第15次拒绝归档的原图与实际调用输出不符")
    return {"status": "rejected_historical_trial", "decision_evidence": W08_REJECTED_TRIAL_DECISION,
            "archived_output": W08_REJECTED_TRIAL_OUTPUT, "output_sha256": end["sha256"]}


W08_P07 = "DS20261126-01-P07"
W08_P07_ARCHIVES = {
    17: {
        "started_at": "2026-12-01T10:11:28.654167+08:00",
        "completed_at": "2026-12-01T10:12:10.543219+08:00",
        "version": "v017",
        "action": "edit",
        "prompt_sha256": "e6f9448a68eba61ae0b492e7a077c02cd85514e1ef15809031859d61ad060036",
        "sha256": "a88871c9b7be34e13f799634a6ac2feab18cc18aa9839ee8032dff04863b9647",
        "bytes": 2459233,
        "asset_commit": "fbd1d6bef659815388de6a2ac67bd8ad3f48cf59",
        "asset_dir": "历史试验_未采纳",
    },
    18: {
        "started_at": "2026-12-01T10:40:53.202766+08:00",
        "completed_at": "2026-12-01T10:41:55.533629+08:00",
        "version": "v018",
        "action": "generate",
        "prompt_sha256": "f51cd8e85e6b96b3d41422d4838eb5634b12a1cbb5910a7eb063c92e78dcfe52",
        "sha256": "01229bd4ad6f7f0f2ec81a435e1b73bb250848378b6e80470617fd920c5e500f",
        "bytes": 2585240,
        "asset_commit": "d04271909e65a2575d1ec60ae913d45169858e30",
        "asset_dir": "工作原图_待续审",
    },
}


def archive_w08_p07_disposition(start, end, action, pinned):
    """Verify two historical non-release decisions without granting review credit."""
    attempt = start["attempt"]
    evidence = W08_P07_ARCHIVES[attempt]
    expected = (W08_P07, evidence["started_at"])
    if (occurrence_key(start) != expected or occurrence_key(end) != expected
            or end.get("attempt") != attempt or start.get("prompt_use") != "repair"
            or start.get("execution") != "user_authorized_two_page_trial"
            or start.get("image_version") != evidence["version"] or end.get("image_version") != evidence["version"]
            or action != evidence["action"] or start.get("prompt_sha256") != evidence["prompt_sha256"]
            or end.get("completed_at") != evidence["completed_at"]
            or (end.get("sha256"), end.get("bytes")) != (evidence["sha256"], evidence["bytes"])):
        raise ValueError(f"{W08_P07} 第{attempt}次历史处置与原调用不符")
    base = W08_REJECTED_TRIAL_OUTPUT.rsplit("/", 2)[0]
    output = f"{base}/{evidence['asset_dir']}/{W08_P07}_{evidence['version']}_模型原图.png"
    raw_output = pinned(evidence["asset_commit"], output)
    if len(raw_output) != end["bytes"] or hashlib.sha256(raw_output).hexdigest() != end["sha256"]:
        raise ValueError(f"{W08_P07} 第{attempt}次历史原件与实发不符")

    if attempt == 17:
        decision = pinned("f9b08acd02fd131f97d1c9629a15eff51d994036", W08_REJECTED_TRIAL_DECISION)
        if "两张试修候选均不放行".encode() not in decision:
            raise ValueError(f"{W08_P07} 第17次缺少原用户拒收裁决")
        paths = [W08_REJECTED_TRIAL_DECISION]
        status = "rejected_historical_trial"
    else:
        log = "OC_Twilight_Observer/04_制作/日志/"
        paths = [log + "20261201_两页修正分镜重绘/DS20261126-01-P07/独立完整检查.json",
                 log + "20261201_GitHub原件读取修复/P07_v018_同版确认2.json",
                 log + "20261201_GitHub原件读取修复/P07_v018_同版确认3.json"]
        first = json.loads(pinned(W08_API_TERMINALS[(W08_P07, 18)], paths[0]))
        second, third = (json.loads(pinned("2e2ba038e1997b3a635f66925c58ad9acd1768b2", path))
                         for path in paths[1:])
        valid_identity = all((read.get("image_id"), read.get("image_version"),
                              read.get("image_sha256") or (read.get("image_identity") or {}).get("sha256"))
                             == (W08_P07, "v018", end["sha256"]) for read in (first, second, third))
        if (not valid_identity or (first.get("result"), second.get("outcome"), third.get("outcome"))
                != ("pass", "pass", "fail")
                or (second.get("same_version_confirmation_index"), third.get("same_version_confirmation_index"))
                != (2, 3)
                or first.get("opened_at") or third.get("opened_at")
                or not any(issue.get("issue_id") == "DOT-DS20261201-P07-v018-BALLOON-ORDER"
                           and issue.get("severity") == "blocking" for issue in third.get("issues", []))):
            raise ValueError(f"{W08_P07} 第18次缺少同版未通过的原审读")
        status = "reviewed_failed_not_released"
    return {"status": status, "decision_evidence": paths, "archived_output": output,
            "image_version": evidence["version"], "attempt": attempt, "prompt_sha256": evidence["prompt_sha256"],
            "output_sha256": end["sha256"], "output_bytes": end["bytes"], "formal_review_credit": False}


def w08_api_archive(root, tip, source, blob, selected, *, history=None):
    if not any(selected(iid) for iid, _ in W08_API_TERMINALS):
        return {}
    if history is not None:
        history.commit(W08_API_ARCHIVE)
    elif git(root, "merge-base", "--is-ancestor", W08_API_ARCHIVE, tip, check=False).returncode:
        return {}

    def pinned(ref, path):
        raw = history.read(ref, path) if history is not None else blob(ref, path)
        if not raw or raw != blob(source, path):
            raise ValueError(f"W08 旧 API 凭据缺失或已变更：{path}")
        return raw

    comparison_path = "OC_Twilight_Observer/04_制作/日志/20261202_正式暂存旧账本核对/旧调用提示词与暂存阻塞核对.json"
    comparisons = json.loads(pinned(W08_API_ARCHIVE, comparison_path))["archive_comparisons"]
    current = rows_from(blob(source, W08_LEDGER), W08_LEDGER)
    records = {}
    for comparison in comparisons:
        iid, attempt = comparison["image_id"], comparison["attempt"]
        ref = W08_API_TERMINALS.get((iid, attempt))
        if not ref or not selected(iid):
            continue
        receipt_path = comparison["terminal_receipt"]["path"]
        receipt_dir = PurePosixPath(receipt_path).parent
        start = json.loads(pinned(ref, str(receipt_dir / "实发started.json")))
        end = json.loads(pinned(ref, str(receipt_dir / "实发终态.json")))
        response = json.loads(pinned(ref, receipt_path))
        plan = json.loads(pinned(ref, str(receipt_dir / "拟发请求.json")))
        calls = [o for o in response["output"] if o.get("type") == "image_generation_call"]
        raw_rows = [r for _, r in current if (r.get("target_id"), r.get("attempt")) == (iid, attempt)]
        page_path = comparison["page_prompt"]["path"]
        common_path = comparison["common_prompt"]["path"]
        archived_path = comparison["archived_full_prompt"]["path"]
        raw = pinned(ref, common_path) + b"\n" + pinned(ref, page_path)
        began, ended = timestamp(start.get("started_at")), timestamp(end.get("completed_at"))
        if (raw_rows != [start, end] or not began or not ended or began > ended or
                start.get("state") != "started" or end.get("state") != "completed" or
                start.get("started_at") != comparison["started_at"] or
                any(end.get(k) != v for k, v in start.items() if k != "state") or
                not start["prompt_path"].endswith("/" + page_path) or
                not start["common_prompt_path"].endswith("/" + common_path) or
                not end["tool_receipt"].endswith("/" + receipt_path) or
                end.get("response_id") != response.get("id") or response.get("status") != "completed" or
                len(calls) != 1 or calls[0].get("status") != "completed" or
                calls[0].get("action") != plan.get("action") or
                not (calls[0].get("result") or {}).get("omitted_image_base64") or
                raw != pinned(W08_API_ARCHIVE, archived_path) or
                prompt_digest(raw) != start["prompt_sha256"] or
                prompt_digest(raw) != comparison["archived_full_prompt"]["sha256"]):
            raise ValueError(f"{iid} 第{attempt}次旧 API 的输入或工具结果与原始调用不符")
        record = {"image_id": iid, "attempt": attempt, "image_version": start["image_version"],
                  "state": end["state"], "started_at": start["started_at"],
                  "prompt_use": start["prompt_use"], "api_action": plan["action"],
                  "original_prompt_path": start["prompt_path"], "prompt_path": archived_path,
                  "prompt_sha256": start["prompt_sha256"], "prompt_commit": W08_API_ARCHIVE,
                  "publication_status": "historical_input_verified"}
        if (iid, attempt) == (W08_REJECTED_TRIAL_KEY[0], 15):
            record["historical_disposition"] = archive_w08_rejected_trial(start, end, pinned)
        elif iid == W08_P07 and attempt in W08_P07_ARCHIVES:
            record["historical_disposition"] = archive_w08_p07_disposition(start, end, plan["action"], pinned)
        records[signature(start)] = record
    return records


# 这份已提交裁决只覆盖该图的这一次请求。其他缺字段调用仍走原门禁。
P08_RECOVERY_KEY = ("DS20261126-06-P08", "2026-12-01T13:20:54.970Z")
P08_AUTHORIZATION = "2325590514f507792de4e454d5b93654946a008a"
P08_AUTHORIZATION_PATH = ("OC_Twilight_Observer/04_制作/日志/20261201_十篇通读返修/"
                          "READER-20261201-SEVEN-R01/DS20261126-06-P08/主Agent核对_第09次实发差异与阻塞.json")


def recover_authorized_p08(root, tip, source, blob, start, end, ledger, image, *, history=None):
    if history is not None:
        history.commit(P08_AUTHORIZATION)
    elif git(root, "merge-base", "--is-ancestor", P08_AUTHORIZATION, tip, check=False).returncode:
        raise ValueError("目标 Git 版本没有第9次事后补录的用户裁决")
    def pinned(ref, path):
        fixed = history.read(ref, path) if history is not None else blob(ref, path)
        if not fixed or fixed != blob(source, path):
            raise ValueError(f"事后补录的原始证据缺失或已变更：{path}")
        return fixed
    auth = json.loads(pinned(P08_AUTHORIZATION, P08_AUTHORIZATION_PATH))
    if history is not None:
        start_commit, ledger_commit = auth["started_commit"], auth["ledger_commit"]
        history.ancestor(start_commit, ledger_commit)
        history.ancestor(ledger_commit, P08_AUTHORIZATION)
    else:
        start_commit = git(root, "rev-parse", "--verify", auth["started_commit"] + "^{commit}").stdout.decode().strip()
        ledger_commit = git(root, "rev-parse", "--verify", auth["ledger_commit"] + "^{commit}").stdout.decode().strip()
    # 裁决固定的是已存在的原始启动、账本首次登记以及同一次工具返回，不接受工作区替代。
    if (occurrence_key(start) != P08_RECOVERY_KEY or start.get("attempt") != 9 or auth["attempt"] != 9
            or auth["image_id"] != start["target_id"] or "prompt_change" in start
            or not isinstance(end, dict) or not end):
        raise ValueError("事后补录只适用于第9次已完成且原始启动缺少 prompt_change 的请求")
    read = history.read if history is not None else blob
    recorded = [r for _, r in rows_from(read(ledger_commit, ledger), ledger)]
    original = [r for r in recorded if occurrence_key(r) == P08_RECOVERY_KEY]
    if original != [start, end]:
        raise ValueError("事后补录的启动或终态与已提交原账本不符")
    started = json.loads(pinned(start_commit, start["tool_receipt"]))
    completion = json.loads(pinned(ledger_commit, auth["tool_receipt"]))
    fix, returned = completion["repair_record"], completion["tool_return"]
    original_refs = [{"index": r["order"], "path": r["source_path"], "purpose": r["use"],
                      **{k: r[k] for k in ("role", "do_not_inherit", "sha256", "source_git_blob", "fixed_commit")}}
                     for r in started["ordered_references"]]
    if (any(start.get(k) != v for k, v in started.items() if k not in {"time_source", "ordered_references"})
            or original_refs != start.get("ordered_references") or original_refs != end.get("ordered_references")
            or returned.get("ordered_references") != started["ordered_references"]
            or any(returned.get(k) != end.get(k) for k in ("target_id", "attempt", "started_at", "completed_at", "state",
                     "image_version", "prompt_path", "prompt_commit", "prompt_git_blob", "sha256", "bytes", "git_blob"))
            or fix not in image.get("dot_repairs", []) or returned.get("has_image") is not True):
        raise ValueError("事后补录未绑定同一次原始调用、逐图返修和真实工具返回")
    old_path, new_path = auth["previous_prompt"], auth["actual_prompt"]
    old = pinned(start_commit, old_path)
    new = pinned(start["prompt_commit"], new_path)
    if (prompt_digest(old) != auth["previous_prompt_sha256"] or new_path != start["prompt_path"]
            or prompt_digest(new) != auth["actual_prompt_sha256"] or start["prompt_sha256"] != auth["actual_prompt_sha256"]
            or (history.blob_id(start["prompt_commit"], new_path, expected_blob=start["prompt_git_blob"], expected_sha256=start["prompt_sha256"])
                if history is not None else git(root, "rev-parse", f"{start['prompt_commit']}:{new_path}").stdout.decode().strip()) != start["prompt_git_blob"]):
        raise ValueError("事后补录的两份实发全文未绑定原始 Git 字节")
    target, = [r for r in started["ordered_references"] if r["role"] == "edit-target"]
    output_ref = "index" if source == "work" else source
    output = blob(output_ref, auth["original_working_file"])
    input_pixels = read(target["fixed_commit"], target["source_path"])
    prev = [r for r in recorded if r.get("target_id") == auth["image_id"] and r.get("attempt") == 8 and r.get("state") == "completed"]
    output_spec = ("" if output_ref == "index" else output_ref) + ":" + auth["original_working_file"]
    if (len(prev) != 1 or prev[0].get("sha256") != fix["input_sha256"] or prev[0].get("prompt_path") != old_path
            or prev[0].get("prompt_sha256") != auth["previous_prompt_sha256"] or not input_pixels
            or (history.blob_id(target["fixed_commit"], target["source_path"], expected_blob=target["source_git_blob"], expected_sha256=target["sha256"])
                if history is not None else git(root, "rev-parse", f"{target['fixed_commit']}:{target['source_path']}").stdout.decode().strip()) != target["source_git_blob"]
            or prompt_digest(input_pixels) != fix["input_sha256"] or target["sha256"] != fix["input_sha256"]
            or target["image_id"] != auth["image_id"] or target["version"] != fix["input_version"]
            or not output or len(output) != end["bytes"] or prompt_digest(output) != end["sha256"]
            or git(root, "rev-parse", output_spec).stdout.decode().strip() != end["git_blob"]
            or fix["output_sha256"] != end["sha256"] or fix["output_version"] != end["image_version"]):
        raise ValueError("事后补录无法从本次 Git 版本核实输入或工作原图字节")
    first = json.loads(pinned(ledger_commit, auth["read_before"]))
    early = json.loads(pinned(ledger_commit, auth["read_after"]))
    initial_read = json.loads(read(start_commit, auth["read_before"]) or b"{}")
    if (first not in image.get("dot_reviews", []) or initial_read.get("outcome") != "fail"
            or [(c["location"], c["observation"]) for c in first["challenge_checks"]] !=
               [(c["location"], c["observation"]) for c in initial_read["challenge_checks"]]
            or [e["issue_id"] for e in auth["comparison"]] != fix["addressed_issue_ids"]
            or first["issue_ids"] != fix["addressed_issue_ids"] or early["image_sha256"] != end["sha256"]):
        raise ValueError("事后补录未能与启动前实读的三个问题及原即时复审逐项对应")
    change = {"input_version": fix["input_version"], "input_sha256": fix["input_sha256"], "previous_prompt_path": old_path,
              "previous_prompt_sha256": auth["previous_prompt_sha256"], "edits": auth["comparison"]}
    audit = {"publication_status": "recovered_late", "archive_classification": "事后补录",
             "authorization_commit": P08_AUTHORIZATION, "authorization_evidence": P08_AUTHORIZATION_PATH,
             "original_started_commit": start_commit, "original_ledger_commit": ledger_commit, "prompt_commit": start["prompt_commit"],
             "workflow_violation": "第9次启动早于整批首读完成", "original_prompt_change_present": False,
             "historical_immediate_review": {"evidence": auth["read_after"], "outcome": early["outcome"]},
             "required_review": "重新合规完整审核"}
    return dict(start, prompt_change=change), fix, audit


def new_p08_review(data, image, fix, source, blob, immediate_evidence, *, history=None):
    # 原即时审早于整批首读结束。只承认其后正式解阻轮中实际重读同一输出的回执。
    orders = data.get("schedule", {}).get("dot", {}).get("batch_workflow", {}).get("incremental_work_orders", [])
    order = next((o for o in orders if o.get("work_order_id") == "READER-20261201-SEVEN"), {})
    rounds = order.get("rounds", [])
    source_wave = next((r for r in rounds if r.get("round_id") == fix["batch_round_id"]), {})
    closed = timestamp(source_wave.get("closed_at"))
    if not closed:
        return None
    from 漫画生产清单 import round_read_errors
    identity = fix["output_version"], fix["output_sha256"]
    immediate_raw = (history.read(P08_AUTHORIZATION, immediate_evidence) if history is not None
                     else blob(P08_AUTHORIZATION, immediate_evidence))
    immediate = json.loads(immediate_raw)
    for wave in rounds[rounds.index(source_wave) + 1:]:
        opened = timestamp(wave.get("opened_at"))
        member = wave.get("members", {}).get(image["image_id"], {})
        if (not opened or opened < closed or image["image_id"] in wave.get("blocked", {}) or not member
                or member.get("batch_id") != fix["batch_id"] or (member.get("image_version"), member.get("image_sha256")) != identity):
            continue
        for r in image.get("dot_reviews", []):
            if (r.get("batch_id") != fix["batch_id"] or r.get("round") != member.get("round")
                    or r.get("review_phase") == "immediate" or r.get("release_eligible") is False
                    or r.get("context_mode") not in {"fresh_subagent", "fresh_session"}
                    or round_read_errors(r, identity, opened, {wave["round_id"]}, policy_version="reader-impact-v1")):
                continue
            previous = [other for other in image.get("dot_reviews", []) if other is not r and other.get("batch_id") == r["batch_id"]]
            if any(r.get(k) == other.get(k) for other in [immediate, *previous] for k in ("evidence", "context_id", "context_evidence")):
                continue
            if repo_path(r.get("evidence")) and json.loads(blob(source, r["evidence"]) or b"null") == r:
                return r
    return None


def prompt_archive_gate(root, expected, *, view="remote", image_id=None, image_ids=None, story_id=None,
                        started_at=None, local_facts=(), require_review=False, candidate=None, historical_repairs=None,
                        history=None, work_manifest=None):
    """remote 从服务器固定提交取证，staged 检查索引，work 用于本轮在制门禁。"""
    try:
        return _audit(Path(root), expected, view, image_id, image_ids, story_id, started_at, local_facts, require_review,
                      candidate, historical_repairs or {}, history=history, work_manifest=work_manifest)
    except (ValueError, OSError, UnicodeError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        return [f"提示词核验待续：{exc}"], {}


def _audit(root, expected, view, image_id, image_ids, story_id, started_at, local_facts, require_review, candidate,
           historical_repairs, *, history=None, work_manifest=None):
    policy = expected.get("daily_production_policy", {}).get("prompt_archive")
    if not policy:
        return ["清单未启用逐次提示词核验"], {}
    cutoff = timestamp(policy.get("effective_at"))
    baseline = policy.get("baseline_commit", "")
    if not cutoff or not re.fullmatch("[0-9a-f]{40}", baseline):
        raise ValueError("缺少提示词规则的生效时间或历史基线")
    tip = remote_revision(root) if view == "remote" else "HEAD"
    if history is not None:
        history.anchor(root, tip)
        history.commit(baseline)
    elif git(root, "merge-base", "--is-ancestor", baseline, tip, check=False).returncode:
        raise ValueError("无法核对历史基线与当前分支的继承关系")

    @lru_cache(maxsize=None)
    def blob(ref, path):
        if not repo_path(path):
            return None
        if ref == "work":
            local = root / path
            if local.is_file() and local.resolve().is_relative_to(root.resolve()):
                return local.read_bytes()
            ref = "index"  # sparse checkout 中的已跟踪文件
        spec = ("" if ref == "index" else ref) + ":" + path
        result = git(root, "show", spec, check=False)
        return result.stdout if result.returncode == 0 else None

    source = {"work": "work", "staged": "index", "remote": tip}[view]
    cutover = cutover_rows(root, tip, policy, cutoff, blob, history=history)
    if view == "staged":
        data = json.loads(staged_manifest(root))
    elif view == "work":
        # 稀疏检出未落地入口时使用同一份 Git 索引，不能把损坏的工作树分块换成其他版本。
        local = root / MANIFEST_PATH
        if not local.resolve().is_relative_to(root.resolve()):
            raise ValueError("工作清单必须位于仓库内")
        # 只有正式工作清单的调用方可复用本次刚校验的对象。自定义清单仍须独立核对。
        if work_manifest is not None and work_manifest is expected and candidate is not None:
            data = work_manifest
        else:
            data = json.loads(storage.read_bytes(local) if local.exists() or local.is_symlink() else storage.read_git(root, ""))
    else:
        data = json.loads(storage.read_git(root, tip))
    if not isinstance(data, dict) or data.get("daily_production_policy", {}).get("prompt_archive") != policy:
        raise ValueError("核验清单与目标 Git 版本的提示词规则不一致")
    images = {i["image_id"]: i for i in data["images"]}
    from 漫画生产清单 import formal_reviews, work_order_read_stages
    official = {}
    for order in data.get("schedule", {}).get("dot", {}).get("batch_workflow", {}).get("incremental_work_orders", []):
        stages = work_order_read_stages(order, images)
        for iid in order.get("image_ids", []):
            official[iid] = formal_reviews(images[iid], stages)
    issues = {i["issue_id"]: i for i in data["issues"]}
    if image_id and image_id not in images:
        raise ValueError(f"{image_id} 没有逐图登记")
    if started_at and not image_id:
        raise ValueError("按调用核对需要 --image 和 --started-at")
    if image_ids is not None and (not image_ids or set(image_ids) - images.keys() or image_id or story_id or started_at):
        raise ValueError("工单提示词须核验全部登记图位，不能再按单图、故事或单次调用缩小范围")
    def selected(iid):
        if image_ids is not None:
            return iid in image_ids
        return (not image_id or iid == image_id) and (not story_id or images.get(iid, {}).get("story_id") == story_id)

    # 已发布、暂存、未暂存、稀疏检出以及 Dot 显式交来的在途账本都纳入核对。
    paths = ledger_paths(data) | ledger_paths(expected)
    def files_at(ref):
        if ref == "index":
            result = git(root, "ls-files", "-z", "--", ":(glob)**/" + FACT_NAME)
        else:
            result = git(root, "ls-tree", "-r", "--name-only", "-z", ref, "--", "OC_Twilight_Observer/02_故事")
        return {p.decode() for p in result.stdout.split(b"\0") if p.endswith(("/" + FACT_NAME).encode())}
    if history is not None:
        history_tree = history.map._git("ls-tree", "-r", "--name-only", "-z",
                                       history.commit(baseline), "--", "OC_Twilight_Observer/02_故事")
        baseline_paths = {p.decode() for p in history_tree.split(b"\0") if p.endswith(("/" + FACT_NAME).encode())}
    else:
        baseline_paths = files_at(baseline)
    paths |= files_at("index") | baseline_paths | files_at(tip)
    errors, attempts = [], {}
    all_outputs = defaultdict(list)
    states = defaultdict(dict)
    new_in_index = []
    publications = defaultdict(list)
    attempt_ledgers = {}
    ledger_signatures = set()
    known = []
    def current(row, old):
        if signature(row) in old:
            return False
        stamp = timestamp(row.get("started_at"))
        return stamp is None or stamp >= cutoff

    @lru_cache(maxsize=None)
    def origins(path):
        blame = git(root, "blame", "--line-porcelain", tip, "--", path).stdout
        return {int(m[2]): m[1].decode() for m in re.finditer(rb"^([0-9a-f]{40}) \d+ (\d+)(?: \d+)?$", blame, re.M)}

    changed_paths = set()
    if view == "staged" and image_ids is not None:
        raw_changes = git(root, "diff", "--cached", "--no-renames", "--name-only", "-z").stdout
        changed_paths = {p.decode() for p in raw_changes.split(b"\0") if p}
        paths.update(p for p in changed_paths if PurePosixPath(p).name == FACT_NAME)
        for (iid, _), (entry, _, _) in cutover.items():
            if iid not in image_ids and changed_paths.intersection((entry["exact_prompt_sidecar"], entry["receipt"][0])):
                errors.append(f"{iid}: 暂存改写了工单以外的原始调用或补档凭据")
    w08_archive = w08_native_archive(root, tip, source, blob, selected, history=history)
    w08_api = w08_api_archive(root, tip, source, blob, selected, history=history)
    w08_api_images = {row["image_id"] for row in w08_api.values()}
    rejected_trial_verified = any(r["image_id"] == W08_REJECTED_TRIAL_KEY[0] and r.get("historical_disposition")
                                  for r in w08_api.values())
    w08_p07_dispositions = {
        (r["image_id"], r["started_at"]): r["historical_disposition"]
        for r in w08_api.values() if r["image_id"] == W08_P07 and r.get("historical_disposition")
    }
    for path in sorted(paths):
        raw = blob(source, path)
        # 后来新增的账本在固定历史基线树中没有前身；基线中存在的账本仍须逐一核验固定原件。
        old_bytes = b""
        if path in baseline_paths:
            old_bytes = (history.read(baseline, path) if history is not None else blob(baseline, path)) or b""
        prior = (blob("HEAD", path) or b"") if view == "staged" else old_bytes
        if prior and not (raw or b"").startswith(prior.rstrip(b"\r\n") + b"\n") and raw != prior:
            errors.append(f"{path} 已登记的调用事实被删除或改写")
        elif path in changed_paths and raw != prior:
            appended = (raw or b"")[len(prior.rstrip(b"\r\n")):]
            if any(row.get("target_id") not in image_ids for _, row in rows_from(appended, path)):
                errors.append(f"{path} 暂存了指定工单以外图位的调用事实，请分开提交或使用全库门禁")
        old_rows = rows_from(old_bytes, path)
        old = {signature(row) for _, row in old_rows}
        for row in legacy_predecessors(old_rows, cutoff):
            all_outputs[row["target_id"], row["sha256"]].append(row)
        head_rows = {signature(row) for _, row in rows_from(prior, path)} if view == "staged" else set()
        if view == "remote":
            for local in {blob("work", path), blob("index", path)} - {raw, None}:
                known.extend(row for _, row in rows_from(local, path) if current(row, old))
        for line, row in rows_from(raw, path):
            sig = signature(row)
            ledger_signatures.add(sig)
            iid, time = occurrence_key(row)
            historical_w08 = w08_archive.get(sig) if path == W08_LEDGER else None
            if historical_w08:
                time = historical_w08["started_at"]
            if changed_paths and iid not in image_ids:
                change = row.get("prompt_change") or {}
                proofs = [row.get("prompt_path"), row.get("tool_receipt")]
                if isinstance(change, dict):
                    proofs.extend(change.get(k) for k in ("previous_prompt_path", "previous_prompt_source"))
                if any(isinstance(p, str) and p in changed_paths for p in proofs):
                    errors.append(f"{iid}: 暂存改写了工单以外的实发提示词或调用凭据")
            state = row.get("state")
            if state == "completed" and iid and row.get("sha256"):
                all_outputs[(iid, row["sha256"])].append(row)
            if not current(row, old):
                continue
            if view == "staged" and state == "started" and sig not in head_rows:
                new_in_index.append((iid, time))
            if not selected(iid):
                continue
            label = f"{iid or path} {time or '缺 started_at'}"
            if (iid not in images or not timestamp(time) or row.get("budget_id") != iid
                    or type(row.get("attempt")) is not int or row["attempt"] < 1 or not text_value(row.get("tool"))):
                errors.append(label + " 缺少稳定图片、调用次数、工具或实际起始时间")
                continue
            if state not in {"started", "completed", "failed"} or state in states[(iid, time)]:
                errors.append(label + " 调用状态未知或重复")
                continue
            row = effective_candidate_fact(row)
            states[(iid, time)][state] = row
            if state != "started":
                continue
            revision = origins(path)[line] if view == "remote" else source
            if view == "remote":
                publications[revision].append((iid, time))
            attempts[(iid, time)] = (row, revision)
            attempt_ledgers[(iid, time)] = path
    for extra in local_facts:
        known.extend(row for _, row in rows_from(Path(extra).read_bytes(), str(extra))
                     if not timestamp(row.get("started_at")) or timestamp(row["started_at"]) >= cutoff)
    for row in known:
        if selected(row.get("target_id")) and signature(row) not in ledger_signatures:
            errors.append(f"{row.get('target_id')} {row.get('started_at')} {row.get('state')} 的已知调用事实未见于远端")
    if started_at and (image_id, started_at) not in attempts:
        errors.append(f"{image_id} {started_at} 没有查到生效后的实发提示词")

    def prompt(ref, path, digest=None):
        raw = blob(ref, path)
        if raw is None or not raw.strip() or b"\x00" in raw or (digest is not None and prompt_digest(raw) != digest):
            raise ValueError(f"{path} 实发全文缺失、不可读或与实际调用摘要不符")
        return raw.decode("utf-8")

    shared_failures = defaultdict(list)
    for other in images.values():
        for read in [*other.get("dot_reviews", []), other.get("main_review") or {}]:
            when = timestamp(read.get("reviewed_at"))
            if not (when and read.get("opened_image") is True and read.get("image_sha256") and read.get("evidence")):
                continue
            for key in read.get("issue_ids") or []:
                issue = issues.get(key, {})
                if issue.get("shared_prompt_key") and issue.get("prompt_problem_key"):
                    shared_failures[issue["shared_prompt_key"], issue["prompt_problem_key"]].append(
                        (when, other["image_id"], read["image_sha256"]))

    if candidate is not None:
        if not isinstance(candidate, dict):
            raise ValueError("拟发请求须为 JSON 对象")
        iid = candidate.get("target_id")
        if not image_id or iid != image_id or candidate.get("prompt_use") != "repair":
            raise ValueError("返修调用预检需要匹配的 --image、target_id 和 prompt_use=repair")
        if not re.fullmatch("[0-9a-f]{64}", str(candidate.get("prompt_sha256"))):
            raise ValueError("返修调用缺少实发全文摘要")
        proposal = dict(candidate, started_at=datetime.now(timezone.utc).isoformat())
        body = prompt(source, proposal.get("prompt_path"), proposal["prompt_sha256"])
        check_change(proposal, proposal.get("prompt_change"), body, source, prompt, images[iid], issues, all_outputs, shared_failures, root=root)

    archived = []
    recovered = set()
    authorized_reads = {}
    for (iid, time), events in states.items():
        if "started" not in events or ("failed" in events and "completed" in events):
            errors.append(f"{iid} {time} 缺少起始或存在矛盾的调用终态")
            continue
        start, revision = attempts[(iid, time)]
        try:
            key = (iid, time)
            if key in cutover:
                late, exact_commit, started_commit = cutover[key]
                if view == "remote" and revision != (history.commit(started_commit) if history is not None else started_commit):
                    raise ValueError("切换补档所指的原始开始提交与远端历史不符")
                end = events.get("completed") or {}
                fix = recover_cutover(cutover[key], start, end, attempt_ledgers[key], images[iid], source, blob, prompt, history=history)
                change = {k: fix[k] for k in ("input_version", "input_sha256")}
                change["edits"] = [{"issue_id": k} for k in fix["addressed_issue_ids"]]
                recovered_start = dict(start, prompt_use="repair", image_version=fix["output_version"],
                                       prompt_change=change, cutover_recovered=True)
                attempts[key] = (recovered_start, revision)
                archived.append({"image_id": iid, "started_at": time, "attempt": start["attempt"],
                                 "state": "completed", "prompt_use": "repair", "image_version": fix["output_version"],
                                 "prompt_path": late["exact_prompt_sidecar"], "prompt_sha256": late["actual_prompt_sha256"],
                                 "prompt_commit": exact_commit, "original_started_commit": started_commit,
                                 "publication_status": "recovered_late",
                                 "repair": repair_summary(images[iid], issues, recovered_start, end)})
                recovered.add(key)
                continue
            historical_w08 = w08_archive.get(signature(start)) if attempt_ledgers[key] == W08_LEDGER else None
            if historical_w08:
                archived.append(historical_w08)
                continue
            historical_api = w08_api.get(signature(start)) if attempt_ledgers[key] == W08_LEDGER else None
            if historical_api:
                archived.append(historical_api)
                continue
            late_audit = {}
            if key == P08_RECOVERY_KEY:
                start, fix, late_audit = recover_authorized_p08(root, tip, source, blob, start, events.get("completed"), attempt_ledgers[key], images[iid], history=history)
                authorized_reads[key] = new_p08_review(data, images[iid], fix, source, blob,
                    late_audit["historical_immediate_review"]["evidence"], history=history)
                late_audit["compliant_rereview_recorded"] = authorized_reads[key] is not None
                attempts[key] = (start, revision)
            if not text_value(start.get("image_version")) or not re.fullmatch("[0-9a-f]{64}", str(start.get("prompt_sha256"))):
                raise ValueError("缺少目标版本或实发提示词 SHA-256")
            path = start.get("prompt_path")
            body = prompt(revision, path, start["prompt_sha256"])
            prompt(source, path, start["prompt_sha256"])
            final_state = next((s for s in ("completed", "failed") if s in events), "started")
            end = events[final_state]
            if final_state != "started":
                if (any(end.get(k) != start.get(k) for k in ("attempt", "tool", "prompt_path", "prompt_sha256", "image_version"))
                        or not timestamp(end.get("completed_at")) or timestamp(end["completed_at"]) < timestamp(time)
                        or not end.get("tool_receipt") or not text_value(end.get("output_path_or_error"))
                        or (final_state == "completed" and not re.fullmatch("[0-9a-f]{64}", str(end.get("sha256"))))):
                    raise ValueError("终态与调用/提示词不匹配，或缺少工具结果")
            kind = start.get("prompt_use")
            if kind not in {"reference", "draft", "repair", "4k"}:
                raise ValueError("缺少调用用途 prompt_use")
            change = start.get("prompt_change")
            receipt = {"image_id": iid, "started_at": time, "attempt": start["attempt"], "prompt_use": kind,
                       "image_version": start["image_version"], "state": final_state,
                       "prompt_path": path, "prompt_sha256": start["prompt_sha256"]}
            if view == "remote":
                receipt["prompt_commit"] = revision
            receipt.update(late_audit)
            if kind == "repair":
                check_change(start, change, body, revision, prompt, images[iid], issues, all_outputs, shared_failures, root=root)
                receipt["repair"] = repair_summary(images[iid], issues, start, end, authorized_reads, official.get(iid))
            elif change:
                raise ValueError("含返修说明的调用须登记为 repair")
            archived.append(receipt)
        except (ValueError, UnicodeError) as exc:
            errors.append(f"{iid} {time} {exc}")
    if (selected(P08_RECOVERY_KEY[0]) and P08_RECOVERY_KEY not in attempts
            and (bool(history.commit(P08_AUTHORIZATION)) if history is not None
                 else git(root, "merge-base", "--is-ancestor", P08_AUTHORIZATION, tip, check=False).returncode == 0)):
        errors.append("第9次已授权归档的原始调用从目标账本中缺失")
    if len(new_in_index) > 1 or any(len(group) > 1 and not set(group) <= recovered for group in publications.values()):
        errors.append("多个实际请求的 started 攒在同一提交，请逐次发布实发提示词并保留原始事实")
    baseline_images = json.loads(historical_manifest(root, baseline, history)).get("images", [])
    previous_pixels = {(i["image_id"], (i.get("identity") or {}).get("sha256")) for i in baseline_images}
    for iid, image in images.items():
        if not selected(iid):
            continue
        pixels = (image.get("identity") or {}).get("sha256")
        if pixels and (iid, pixels) not in previous_pixels and not all_outputs.get((iid, pixels)):
            reuse = image.get("reuse_source_image_id")
            if not reuse or not ((reuse, pixels) in previous_pixels or all_outputs.get((reuse, pixels))):
                errors.append(f"{iid} 新登记图像没有对应的真实调用输出或同像素复用来源")
        must_read = (require_review is True or (isinstance(require_review, set) and iid in require_review)
                     or (view == "staged" and iid in w08_api_images))
        errors.extend(check_receipts(image, attempts, states, cutoff, must_read, issues, historical_repairs,
                                     authorized_reads, official.get(iid),
                                     rejected_trial_verified=rejected_trial_verified,
                                     w08_p07_dispositions=w08_p07_dispositions,
                                     read_evidence=lambda path: blob(source, path)))
    if started_at:
        archived = [a for a in archived if a["image_id"] == image_id and a["started_at"] == started_at]
    detail = {"archive_view": view, "prompt_attempt_count": len(archived), "prompt_attempts": archived}
    if recovered or authorized_reads:
        detail["late_recovery_count"] = sum(r.get("publication_status") == "recovered_late" for r in archived)
    if view == "remote":
        detail["remote_commit"] = tip
    return list(dict.fromkeys(errors)), detail


def composite_prompt_sources(root, image, input_version, input_sha, outputs):
    import DotP06合成门禁 as composite

    batches = [image.get("review_batch") or {}, *image.get("review_batch_history", [])]
    for batch in batches:
        if ((batch.get("start_image_version"), batch.get("start_image_sha256")) != (input_version, input_sha)
                or composite.KEY not in batch or composite.batch_errors(root, {**image, "review_batch": batch})):
            continue
        proof = composite.read_receipt(root, batch[composite.KEY])
        original = proof["base"]
        return [
            {**r, "completed_at": proof["completed_at"]}
            for r in outputs.get((image["image_id"], original["sha256"]), ())
            if r.get("image_version") == original["version"]
            and timestamp(r.get("completed_at"))
            and timestamp(r["completed_at"]) <= timestamp(proof["completed_at"])
        ]
    return []


def check_change(start, change, body, revision, prompt, image, issues, outputs, shared_failures, *, root=None):
    if not isinstance(change, dict):
        raise ValueError("返修缺少 prompt_change")
    old_sha = change.get("input_sha256")
    predecessors = outputs.get((image["image_id"], old_sha), ())
    if not predecessors and root is not None:
        # 合成版沿原件证明追溯底图的实发文本，保留零模型事实。
        predecessors = composite_prompt_sources(root, image, change.get("input_version"), old_sha, outputs)
    old_path = change.get("previous_prompt_path")
    old_digest = change.get("previous_prompt_sha256")
    original_path = change.get("previous_prompt_source") or old_path
    if (not repo_path(old_path) or not re.fullmatch("[0-9a-f]{64}", str(old_digest))
            or not any(p.get("prompt_path") == original_path and
                       (not p.get("prompt_sha256") or p["prompt_sha256"] == old_digest) and
                       timestamp(p.get("completed_at")) and timestamp(p["completed_at"]) <= timestamp(start["started_at"])
                       for p in predecessors)):
        raise ValueError("旧提示词未绑定该图真实前版的调用输出与全文摘要")
    old = prompt(revision, old_path, old_digest)
    if old == body or not text_value(change.get("input_version")):
        raise ValueError("返修需要前版身份和实际改变的提示词")
    reviews = [r for r in image.get("dot_reviews", []) if r.get("opened_image") is True
               and timestamp(r.get("reviewed_at")) and timestamp(r["reviewed_at"]) <= timestamp(start["started_at"])]
    reviews += [r for r in [image.get("main_review") or {}] if r.get("opened_image") is True
                and timestamp(r.get("reviewed_at")) and timestamp(r["reviewed_at"]) <= timestamp(start["started_at"])]
    source_issues = {k for r in reviews if r.get("image_sha256") == old_sha and
                     r.get("image_version") == change["input_version"] for k in (r.get("issue_ids") or [])}
    edits = change.get("edits")
    if not isinstance(edits, list) or not edits or not all(isinstance(e, dict) for e in edits):
        raise ValueError("缺少逐问题的提示词原句、改句和改法")
    seen = set()
    for e in edits:
        key = e.get("issue_id")
        issue = issues.get(key, {})
        family = issue.get("prompt_problem_key")
        if key not in source_issues or key in seen or not text_value(family) or not text_value(e.get("reason")):
            raise ValueError(f"{key} 缺少前版实读问题、稳定问题键或改词原因")
        located = issue.get("location") and any(issue.get(k) for k in ("detail", "description", "observation"))
        if not located and not any(c.get("issue_id") == key and c.get("location") and c.get("observation")
                for r in reviews if r.get("image_sha256") == old_sha for c in (r.get("challenge_checks") or [])):
            raise ValueError(f"{key} 缺少真实问题的位置和所见")
        seen.add(key)
        before, after = e.get("before"), e.get("after")
        if (not isinstance(before, str) or not isinstance(after, str) or before.strip() == after.strip()
                or before not in old or after not in body
                or not ((before and old.count(before) > body.count(before)) or (after and body.count(after) > old.count(after)))):
            raise ValueError(f"{key} 原句和改句与两版实际全文不符")
        affected = {r.get("image_sha256") for r in reviews if r.get("image_sha256") and any(
            issues.get(issue_id, {}).get("prompt_problem_key") == family for issue_id in (r.get("issue_ids") or []))}
        common = shared_failures.get((issue.get("shared_prompt_key"), family), ())
        cross_page = {(target, sha) for when, target, sha in common if when <= timestamp(start["started_at"])}
        if max(len(affected), len(cross_page)) >= 2 and not text_value(e.get("changed_approach")):
            raise ValueError(f"{key} 同类问题已在两版图出现，须主动换具体画法并记录 changed_approach")


def following_review(image, fix, formal=None, *, require_formal=False):
    if formal is not None and fix.get("batch_id") == (image.get("review_batch") or {}).get("batch_id"):
        result = next((r for r in formal if r.get("round") == fix.get("round", 0) + 1), None)
        if require_formal or result:
            return result
    following = (r for r in image.get("dot_reviews", []) if r.get("batch_id") == fix.get("batch_id")
                 and type(r.get("round")) is int and r["round"] > fix.get("round", 0)
                 and (not r.get("repair_candidate_slot") or
                      (r.get("image_version"), r.get("image_sha256")) ==
                      (fix.get("output_version"), fix.get("output_sha256"))))
    return min(following, key=lambda r: r["round"], default=None)


def first_presentation_review(image, start, end):
    """新描述首图用本方案第1轮实读核证，后续才有本方案内的实际返修。"""
    if start.get("execution") != "next_day_presentation_redraw" or start.get("review_round") is not None:
        return None
    bid, description = start.get("review_batch_id"), start.get("source_description")
    started_at, completed_at = timestamp(start.get("started_at")), timestamp(end.get("completed_at"))
    if not bid or not description or not started_at or not completed_at or completed_at < started_at:
        return None
    versions = [image.get("review_batch") or {}, *image.get("review_batch_history", [])]
    batch = next((b for b in versions if b.get("batch_id") == bid), {})
    identity = (start.get("image_version"), end.get("sha256"))
    if ((batch.get("start_image_version"), batch.get("start_image_sha256")) != identity
            or batch.get("description_source_revision") != description):
        return None
    iterations = [image.get("presentation_iteration") or {}, *image.get("presentation_iteration_history", [])]
    edits = {e["issue_id"] for e in start["prompt_change"]["edits"]}
    if not any(
            it.get("source_revision_after") == description and production_actor_allowed(it, "iterated_by")
            and (it.get("iterated_by") == "main" or (
                it.get("status") == "description_ready" and next_day_description(it)
                and text_value(it.get("evidence")) and batch.get("description_iteration_evidence") == it["evidence"]
                and it.get("source_revision_before") != description))
            and it.get("abandoned_batch_id") and it["abandoned_batch_id"] != bid
            and it.get("source_revision_before") and timestamp(it.get("abandoned_at"))
            and timestamp(it.get("iterated_at")) and timestamp(it["abandoned_at"]) < timestamp(it["iterated_at"]) <= started_at
            and edits.issubset(it.get("issue_ids") or []) for it in iterations):
        return None
    reviews = [r for r in image.get("dot_reviews", []) if r.get("batch_id") == bid and r.get("round") == 1]
    if len(reviews) != 1:
        return None
    review = reviews[0]
    opened_at, reviewed_at = timestamp(review.get("opened_at")), timestamp(review.get("reviewed_at"))
    if ((review.get("image_version"), review.get("image_sha256")) == identity
            and review.get("reviewer_role") == "independent_reviewer" and review.get("opened_image") is True
            and review.get("review_scope") == "full_image" and review.get("evidence") and review.get("observations")
            and {"identity_outfit", "anatomy_position", "exact_text", "balloons_reading", "continuity_regression"}
                .issubset(review.get("checked_categories") or [])
            and opened_at and reviewed_at and completed_at <= opened_at <= reviewed_at
            and review.get("outcome") in {"pass", "fail", "uncertain"}):
        return review
    return None


def repair_summary(image, issues, start, end, authorized_reads=None, formal=None):
    change = start["prompt_change"]
    fix = next((f for f in image.get("dot_repairs", []) if f.get("started_at") == start["started_at"]
                and f.get("action") == "repaired" and f.get("target") == "image"), None)
    review = following_review(image, fix, formal) if fix else first_presentation_review(image, start, end)
    if authorized_reads and occurrence_key(start) in authorized_reads:
        review = authorized_reads[occurrence_key(start)]
    if (not review or review.get("opened_image") is not True or review.get("image_sha256") != end.get("sha256")
            or review.get("image_version") != start["image_version"]):
        review = {}
    edits = []
    for edit in change["edits"]:
        key = edit["issue_id"]
        issue = issues.get(key, {})
        original = next((c for r in image.get("dot_reviews", []) if r.get("image_sha256") == change["input_sha256"]
                         for c in (r.get("challenge_checks") or []) if c.get("issue_id") == key), {})
        outcome = (review.get("prompt_issue_results") or {}).get(key)
        edits.append({**edit, "location": original.get("location") or issue.get("location"),
                      "problem": original.get("observation") or issue.get("detail") or issue.get("description") or issue.get("observation"),
                      "rereview": outcome or {"result": "no_output" if end["state"] == "failed" else "pending"}})
    receipt = {"input_version": change["input_version"], "previous_prompt_path": change.get("previous_prompt_path"),
               "edits": edits}
    if review:
        receipt["rereview_evidence"] = review.get("evidence")
        receipt["reviewed_at"] = review.get("reviewed_at")
    return receipt


def uses_rejected_w08_trial(image):
    seen_as_current = (image, image.get("review_batch") or {}, image.get("work_order_candidate") or {},
                       image.get("latest_candidate_handoff") or {})
    for item in seen_as_current:
        if (W08_REJECTED_TRIAL_VERSION in (item.get("version"), item.get("image_version"),
                                           item.get("start_image_version"))
                or W08_REJECTED_TRIAL_SHA256 in (item.get("sha256"), item.get("image_sha256"),
                                                item.get("start_image_sha256"), (item.get("identity") or {}).get("sha256"))
                or item.get("path") == W08_REJECTED_TRIAL_OUTPUT):
            return True
    return False


def has_explicit_user_requirement(record):
    return record.get("user_required") is True or bool(record.get("user_requirement_source"))


def supported_advisory_followup(review, issue, key, outcome):
    from 漫画生产清单 import READER_IMPACT_POLICY, reader_impact_errors, round_read_errors

    # 只接纳有当版实读支撑的新备注，不能凭单个分级字段改变原审核记录。
    identity = review.get("image_version"), review.get("image_sha256")
    version, sha256 = identity
    if (not text_value(version) or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256)
            or not timestamp(review.get("opened_at")) or outcome.get("severity") != "advisory"
            or outcome.get("user_required") is not False
            or has_explicit_user_requirement(issue) or has_explicit_user_requirement(outcome)
            or reader_impact_errors(outcome, reason_required=True)
            or round_read_errors(review, identity, None, set(), policy_version=READER_IMPACT_POLICY)):
        return False
    checks = review["challenge_checks"]
    issues = review["issues"]
    details = ("location", "observation")
    related = [record for record in checks + issues if record.get("issue_id") == key
               or all(record.get(field) == outcome[field] for field in details)]
    if any(has_explicit_user_requirement(record) for record in related):
        return False
    observed_result = {"still_present": "fail", "uncertain": "uncertain"}[outcome["result"]]
    records = [check for check in checks if check["result"] == observed_result] + issues
    return any(record.get("severity") == "advisory"
               and all(record.get(field) == outcome[field] for field in (*details, "reader_impact"))
               for record in records)


def prompt_issue_result_errors(review, issue_ids, issues, *, cutover_recovered=False):
    """逐项核对修后实读的位置、观察和结果，以及持续问题与本轮结论的关系。"""
    results = review.get("prompt_issue_results")
    results = results if isinstance(results, dict) else {}
    continuing = {issues.get(key, {}).get("prompt_problem_key") for key in (review.get("issue_ids") or [])}
    errors = {}
    for key in sorted(issue_ids):
        outcome = results.get(key)
        outcome = outcome if isinstance(outcome, dict) else {}
        missing = [field for field in ("location", "observation") if not text_value(outcome.get(field))]
        result = outcome.get("result")
        if result not in ("resolved", "still_present", "uncertain"):
            missing.append("result")
        elif result != "resolved":
            issue = issues.get(key, {})
            if review.get("outcome") == "pass":
                if missing or not supported_advisory_followup(review, issue, key, outcome):
                    missing.append("result 与本轮 pass 裁决冲突，非阻断备注须有当版同项实读依据")
            elif not cutover_recovered and issue.get("prompt_problem_key") not in continuing:
                missing.append("issue_ids 缺少本轮仍在或不确定的问题")
        if missing:
            errors[key] = missing
    return errors


def w08_p07_release_errors(image, dispositions):
    """Reject promotion of catalogued failed pixels while retaining a historical starting version."""
    batch = image.get("review_batch") or {}
    candidate = image.get("work_order_candidate") or {}
    handoff = image.get("latest_candidate_handoff") or {}
    rows = (image, batch, candidate, handoff)
    errors = []
    for detail in dispositions.values():
        output = detail["archived_output"]
        digest = detail["output_sha256"]
        version = detail["image_version"]
        rejected = detail["status"] == "rejected_historical_trial"
        for row in rows:
            if not rejected and not (row.get("release_eligible") is True
                                     or row is batch and batch.get("status") == "completed"):
                continue
            versions = (row.get("version"), row.get("image_version"))
            hashes = (row.get("sha256"), row.get("image_sha256"), (row.get("identity") or {}).get("sha256"))
            if rejected:
                versions += (row.get("start_image_version"),)
                hashes += (row.get("start_image_sha256"),)
            if version in versions or digest in hashes or row.get("path") == output:
                errors.append(f"{W08_P07} 历史 {version} 已不放行，不能作为{'当前候选' if rejected else '可发布候选'}")
                break
    return errors


def candidate_review_records(fix, read_evidence):
    paths = fix.get("candidate_review_paths")
    if (read_evidence is None or not isinstance(paths, list) or len(paths) != REPAIR_CANDIDATE_COUNT
            or not all(map(repo_path, paths))):
        return []
    result = []
    for path in paths:
        try:
            review = json.loads(read_evidence(path) or b"null")
        except (ValueError, OSError):
            return []
        if not isinstance(review, dict) or review.get("evidence", path) != path:
            return []
        result.append({**review, "evidence": path})
    return result


def repair_candidate_receipts(image, attempts, states, fixes, require_review, issues, read_evidence):
    """允许已独立审核的落选图留档，正式版本仍沿唯一返修链复审。"""
    iid = image["image_id"]
    groups = defaultdict(list)
    for key, (start, _) in attempts.items():
        if key[0] == iid and "repair_candidate_slot" in start:
            groups[repair_candidate_group(start)].append((key, start))
    alternates, errors = set(), []
    for (rid, bid, number), calls in groups.items():
        selected = [(key, start) for key, start in calls if key[1] in fixes]
        if not require_review and not selected:
            continue
        ends = [(key, start, states.get(key, {}).get("completed")) for key, start in calls]
        completed = [(key, start, end) for key, start, end in ends if end is not None]
        slots = [start.get("repair_candidate_slot") for _, start, _ in completed]
        label = f"{iid} {rid} 三张候选"
        if (not all(text_value(v) for v in (rid, bid)) or type(number) is not int or number < 1
                or any(type(slot) is not int for slot in slots)
                or sorted(slots) != list(range(1, REPAIR_CANDIDATE_COUNT + 1))
                or len(selected) != 1 or any(not distinct_candidate_field(rows, field) for rows, field in (
                    ([s for _, s, _ in completed], "image_version"), ([s for _, s, _ in completed], "prompt_sha256"),
                    ([e for _, _, e in completed], "sha256")))):
            errors.append(f"{label}缺少三个不同的真实请求、提示词、输出或唯一入选版本")
            continue
        chosen_key, chosen = selected[0]
        fix = fixes[chosen_key[1]]
        input_keys = ("input_version", "input_sha256")
        binding = tuple(fix.get(k) for k in input_keys)
        if (bid, number, chosen.get("review_evidence")) != tuple(fix.get(k) for k in (
                "batch_id", "round", "review_evidence")):
            errors.append(f"{label}与本轮正式入选的返修及原审核不符")
            continue
        reports = candidate_review_records(fix, read_evidence)
        reads = {}
        for key, start, end in completed:
            slot = start["repair_candidate_slot"]
            change = start.get("prompt_change")
            change = change if isinstance(change, dict) else {}
            identity = (bid, number + 1, rid, slot, start["image_version"], end["sha256"])
            matching = [r for r in reports
                        if r.get("review_phase") == "immediate" and tuple(r.get(k) for k in (
                            "batch_id", "round", "batch_round_id", "repair_candidate_slot",
                            "image_version", "image_sha256")) == identity]
            read = matching[0] if len(matching) == 1 else {}
            edits = {edit["issue_id"] for edit in change.get("edits") or []
                     if isinstance(edit, dict) and text_value(edit.get("issue_id"))}
            if (start.get("prompt_use") != "repair" or start.get("review_evidence") != fix.get("review_evidence")
                    or tuple(change.get(k) for k in input_keys) != binding
                    or start["image_version"] != end.get("image_version")
                    or not valid_candidate_read(read, end, iid)
                    or prompt_issue_result_errors(read, edits, issues)):
                errors.append(f"{label}第 {slot} 张缺少绑定真实原图和原问题的独立完整审核")
                continue
            reads[key] = read
        if len(reads) != REPAIR_CANDIDATE_COUNT:
            continue
        if not all(distinct_candidate_field(reads.values(), k) for k in ("context_id", "context_evidence", "evidence")):
            errors.append(f"{label}须分别使用独立审核上下文和凭据")
            continue
        if chosen_key not in reads or (reads[chosen_key]["outcome"] != "pass"
                and any(r["outcome"] == "pass" for r in reads.values())):
            errors.append(f"{label}有通过的候选时须选通过的图继续正式复审")
            continue
        alternates.update(key[1] for key in reads if key != chosen_key)
    return alternates, errors


def distinct_candidate_field(rows, field):
    return len({row[field] for row in rows if text_value(row.get(field))}) == REPAIR_CANDIDATE_COUNT


def valid_candidate_read(read, end, iid):
    from 漫画生产清单 import READER_IMPACT_POLICY, round_read_errors

    inputs = read.get("input_manifest") or {}
    target = inputs.get("target") if isinstance(inputs, dict) else None
    if not isinstance(target, dict):
        return False
    done = timestamp(end.get("completed_at"))
    version, digest = end.get("image_version"), end["sha256"]
    return (type(read.get("repair_candidate_slot")) is int and read.get("image_id") == iid
            and read.get("context_mode") in ("fresh_subagent", "fresh_session")
            and type(inputs.get("target_opens")) is int and inputs["target_opens"] == 1
            and type(end.get("bytes")) is int and end["bytes"] > 0 and text_value(end.get("git_blob"))
            and tuple(target.get(k) for k in ("image_id", "version", "sha256", "git_blob", "bytes"))
                == (iid, version, digest, end["git_blob"], end["bytes"])
            and bool(done)
            and not round_read_errors(read, (version, digest), done, set(), policy_version=READER_IMPACT_POLICY))


def check_receipts(image, attempts, states, cutoff, require_review, issues, historical_repairs, authorized_reads,
                   formal=None, *, rejected_trial_verified=False, w08_p07_dispositions=None, read_evidence=None):
    errors = []
    iid = image["image_id"]
    if iid == W08_P07 and w08_p07_dispositions:
        errors.extend(w08_p07_release_errors(image, w08_p07_dispositions))
    if rejected_trial_verified and iid == W08_REJECTED_TRIAL_KEY[0] and uses_rejected_w08_trial(image):
        errors.append(f"{iid} 已拒绝的第15次旧试图不能登记为当前版本、活动方案或候选")
    fixes = {f.get("started_at"): f for f in image.get("dot_repairs", []) if f.get("action") == "repaired"
             and f.get("target") == "image" and timestamp(f.get("started_at")) and timestamp(f["started_at"]) >= cutoff}
    alternates, candidate_errors = repair_candidate_receipts(
        image, attempts, states, fixes, require_review, issues, read_evidence)
    errors.extend(candidate_errors)
    for time, fix in fixes.items():
        key = (iid, time)
        record = attempts.get(key)
        result = states.get(key, {}).get("completed")
        if not record or not result or record[0].get("prompt_use") != "repair":
            errors.append(f"{iid} {time} 图片返修回执未关联实际完成调用和实发提示词")
            continue
        start = record[0]
        change = start.get("prompt_change") or {}
        edits = {e.get("issue_id") for e in change.get("edits", []) if isinstance(e, dict)}
        if (result.get("sha256") != fix.get("output_sha256") or start.get("image_version") != fix.get("output_version")
                or start.get("prompt_path") != fix.get("prompt_path") or change.get("input_sha256") != fix.get("input_sha256")
                or change.get("input_version") != fix.get("input_version") or edits != set(fix.get("addressed_issue_ids") or [])):
            errors.append(f"{iid} {time} 返修版本、问题或提示词与实际调用不符")
        batch = image.get("review_batch") or {}
        releasing = batch.get("batch_id") == fix.get("batch_id") and (batch.get("status") == "completed" or image.get("release_eligible") is True)
        first = authorized_reads[key] if key in authorized_reads else following_review(
            image, fix, formal, require_formal=require_review or releasing)
        if key in authorized_reads and not first and (require_review or releasing):
            errors.append(f"{iid} 第9次仅已事后补录，抢跑后的即时审核不计，等待重新合规完整审核")
            continue
        if not first:
            if require_review and historical_repairs.get(key) != fix:
                errors.append(f"{iid} {time} 修后问题等待整批实际复审")
            continue
        if (first.get("opened_image") is not True or first.get("image_sha256") != result.get("sha256")
                or first.get("image_version") != start.get("image_version") or not first.get("evidence")
                or not timestamp(first.get("reviewed_at")) or not timestamp(result.get("completed_at"))
                or timestamp(first["reviewed_at"]) < timestamp(result["completed_at"])):
            errors.append(f"{iid} {time} 缺少对实际修后版本的完整复审回执")
            continue
        for key in prompt_issue_result_errors(first, edits, issues, cutover_recovered=start.get("cutover_recovered")):
            errors.append(f"{iid} {time} {key} 缺少与整批复审结论一致的问题位置、观察或结果")
    if require_review:
        for (target, time), (row, _) in attempts.items():
            result = states[(target, time)].get("completed")
            if target == iid and row.get("prompt_use") == "repair" and result and time not in fixes and time not in alternates:
                # 旧试图的拒绝归档是历史处置，不生成审图或返修通过记录。
                rejected = rejected_trial_verified and w08_rejected_trial_matches(row, result)
                disposition = (w08_p07_dispositions or {}).get((target, time))
                failed_history = bool(disposition and
                                      (row.get("attempt"), row.get("image_version"), row.get("prompt_sha256"),
                                       result.get("sha256"), result.get("bytes")) ==
                                      (disposition["attempt"], disposition["image_version"], disposition["prompt_sha256"],
                                       disposition["output_sha256"], disposition["output_bytes"]))
                if not rejected and not failed_history and not first_presentation_review(image, row, result):
                    errors.append(f"{iid} {time} 已生成的返修图缺少逐图返修回执或已核证的新方案首审")
    return errors
