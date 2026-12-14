#!/usr/bin/env python3
"""执行生产分支上首次提交的 Dot 请求，原子发布清单变更及只读回执。"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile

from Dot本轮待办 import attempt_preflight_error
import DotP06合成门禁 as composite
import 漫画清单存储 as store

PROD = "refs/heads/codex/curated"
RUNTIME = "refs/heads/codex/dot-runtime"
AREA = "OC_Twilight_Observer/04_制作"
QUEUE = AREA + "/Dot执行请求"
MANIFEST = AREA + "/漫画生产清单.json"
BRIDGE = AREA + "/素材读取桥接"
GATE = AREA + "/工具/漫画生产清单.py"
WORK_QUEUE = AREA + "/工具/Dot本轮待办.py"
EXPORT = AREA + "/工具/GitHub原件读取桥接.py"
ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}"
SHA1 = r"[0-9a-f]{40}"
SHA256 = r"[0-9a-f]{64}"
ZERO = "0" * 40
STAGING_REPO = "tcblame/oc-curated"
MAX_PRIVATE_ORIGINAL_BYTES = 32 * 1024 * 1024
GATE_FIELDS = {
    "structure": set(), "batch": {"step", "image", "work_order"},
    "prompts": {"story", "image", "started_at"}, "prompt-plan": {"image", "request"},
    "dot-review": {"image"}, "4k": {"story"}, "final": {"story"}, "staged": {"work_order"},
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(root, *args, data=None, env=None):
    result = subprocess.run(["git", "--literal-pathspecs", *args], cwd=root, input=data, capture_output=True, env=env)
    if result.returncode:
        # 远端错误可能包含认证地址。回执只记录操作名称和退出码。
        raise ValueError(f"git {args[0]} 失败（{result.returncode}）")
    return result.stdout


def oid(root, spec):
    return git(root, "rev-parse", "--verify", spec).decode().strip()


def tree_entry(root, ref, path):
    row = git(root, "ls-tree", "-z", ref, "--", path).rstrip(b"\0")
    if not row:
        return None
    meta, name = row.split(b"\t", 1)
    require(name.decode() == path, "Git 路径不符")
    mode, typ, obj = meta.decode().split()
    require((mode, typ) == ("100644", "blob"), f"需要普通文件：{path}")
    return obj


def bounded_blob(root, obj, limit):
    require(int(git(root, "cat-file", "-s", obj)) <= limit, "请求文件过大")
    return git(root, "cat-file", "blob", obj)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def check_fields(obj, required, optional=()):
    require(isinstance(obj, dict) and set(required) <= obj.keys()
            and obj.keys() <= set(required) | set(optional), "请求字段不合规")


def gate_command(work, tip, check):
    require(isinstance(check, dict) and isinstance(check.get("gate"), str)
            and check["gate"] in GATE_FIELDS, "未知门禁")
    gate = check["gate"]
    check_fields(check, ["gate"], GATE_FIELDS[gate])
    cmd = ["python3", GATE]
    if gate != "structure":
        cmd += ["--gate", gate]
    for key in ("step", "image", "story", "work_order", "started_at", "request"):
        if key not in check:
            continue
        value = check[key]
        if key == "step":
            require(value in ("plan", "review", "repair", "rereview", "submit"), "未知轮次动作")
        elif key == "started_at":
            require(matches(value, r"[0-9]{4}-[0-9Tt Zz:+.\-]{10,40}"), "调用时间格式错误")
        elif key == "request":
            require(isinstance(value, str) and len(value) < 1024 and
                    value.startswith(("OC_Twilight_Observer/02_故事/", AREA + "/日志/", QUEUE + "/候选/"))
                    and value.endswith(".json") and all(p not in {"", ".", ".."} for p in value.split("/"))
                    and not re.search(r"[\\:\x00-\x1f]", value), "拟发请求路径超出范围")
            require(tree_entry(work, tip, value) is not None, "拟发请求须为当前树的普通文件")
        else:
            require(matches(value, ID), "门禁对象 ID 不合规")
        cmd += ["--" + key.replace("_", "-"), value]
    needed = {"dot-review": {"image"}, "4k": {"story"}, "final": {"story"},
              "prompt-plan": {"image", "request"}}
    require(needed.get(gate, set()) <= check.keys(), "缺少门禁对象")
    return cmd


@contextmanager
def checkout(root, tip):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "tree"
        git(root, "worktree", "add", "--quiet", "--detach", str(work), tip)
        try:
            yield work
        finally:
            git(root, "worktree", "remove", "--force", str(work))


def run_checks(work, tip, base, checks, results, local):
    for spec in checks:
        cmd = gate_command(work, tip, spec)
        staged = spec["gate"] == "staged"
        if staged:
            # 只移动隔离的 detached HEAD；候选树和已准备的索引保持原样。
            git(work, "update-ref", "--no-deref", "HEAD", base, tip)
        try:
            if staged:
                deleted = git(work, "diff", "--cached", "--no-renames", "--diff-filter=D", "--name-only", "-z")
                require(not deleted, "staged 候选包含删除，拒绝交付")
                changes = git(work, "diff", "--cached", "--name-only", "-z")
                require(any(p and not p.startswith((QUEUE + "/").encode())
                            for p in changes.split(b"\0")), "staged 范围没有生产文件差异，请核对 base_commit")
            env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"} if local else None
            try:
                proc = subprocess.run(cmd, cwd=work, capture_output=True, timeout=1800, env=env)
            except (subprocess.TimeoutExpired, OSError) as exc:
                results.append({"command": cmd, "exit_code": None, "result": str(exc)[:2048]})
                raise
        finally:
            if staged:
                git(work, "update-ref", "--no-deref", "HEAD", tip, base)
        try:
            parsed = json.loads(proc.stdout)
        except (ValueError, UnicodeError):
            parsed = None
        record_check(cmd, spec, results, proc.returncode, parsed, proc.stdout, proc.stderr)


def record_check(cmd, spec, results, code, parsed, stdout, stderr=b""):
    # 成功必须来自正式检查的 JSON 回执，且具备约定的 ok 字段。
    passed = code == 0 and isinstance(parsed, dict) and parsed.get("ok") is True
    if not isinstance(parsed, dict):
        result = (stderr or stdout).decode(errors="replace")[:8192]
    elif len(stdout) > 24576:
        # 正式输出末尾才列阻塞项；即便大批回执被截断，也保留首批具体原因。
        result = {"ok": parsed.get("ok"), "gate": spec["gate"], "output_truncated": True,
                  "errors": [str(error)[:512] for error in parsed.get("errors", [])[:12]],
                  "excerpt": stdout[:12288].decode(errors="replace")}
    else:
        result = parsed
    results.append({"command": cmd, "exit_code": code, "result": result})
    require(passed, f"{spec['gate']} 未通过")


def read_work_queue(work, order, round_id, receipt):
    cmd = ["python3", WORK_QUEUE]
    if order is None:
        cmd.append("--all")
    else:
        cmd.extend(["--work-order", order, "--round-id", round_id])
    proc = subprocess.run(cmd, cwd=work, capture_output=True, timeout=1800)
    require(len(proc.stdout) <= 262144, "本轮待办输出过大，无法返回完整结果")
    result = json.loads(proc.stdout)
    check = {"command": cmd, "exit_code": proc.returncode, "result": result}
    receipt["checks"].append(check)
    require(proc.returncode == 0 and result.get("ok") is True and result.get("send_authorized") is False,
            "本轮待办读取失败")
    if order is None:
        require(isinstance(result.get("scopes"), list) and isinstance(result.get("active_stories"), list),
                "全批待办回执缺少原活动批、增量工单或故事进度")
        if round_id is not None:
            original = next((scope for scope in result["scopes"] if scope.get("work_order") is None), {})
            require(original.get("ok") is True and original.get("round_id") == round_id
                    and original.get("send_authorized") is False, "指定轮次已过期或原活动批待办不可用")
            result = original
    else:
        require((result.get("work_order"), result.get("round_id")) == (order, round_id),
                "本轮待办身份不符")
    check["result"] = result
    return result


def run_prompt_plans(work, tip, pending, local, *, single=None):
    if not pending:
        return
    if len(pending) == 1:
        spec, page, passed = pending[0]
        try:
            (single or run_checks)(work, tip, tip, [spec], page["checks"], local)
            page.update(status="passed", **passed)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            page["error"] = str(exc)[:2048]
        return
    ready = []
    for spec, page, passed in pending:
        try:
            ready.append((spec, page, passed, gate_command(work, tip, spec)))
        except (ValueError, OSError) as exc:
            page["error"] = str(exc)[:2048]
    if not ready:
        return
    specs = [spec for spec, _, _, _ in ready]
    worker = ["python3", AREA + "/工具/Dot批量拟发门禁.py", tip]
    env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file"} if local else None
    try:
        proc = subprocess.run(worker, cwd=work, input=json.dumps(specs).encode(), capture_output=True,
                              timeout=1800, env=env)
        if proc.returncode:
            raise ValueError((proc.stderr or proc.stdout).decode(errors="replace")[:2048])
        rows = json.loads(proc.stdout)
        require(isinstance(rows, list) and len(rows) == len(specs), "批量预检回执数量不符")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        for _, page, _, _ in ready:
            page["error"] = str(exc)[:2048]
            page["checks"].append({"command": worker, "exit_code": None, "result": page["error"]})
        return
    for (spec, page, passed, cmd), row in zip(ready, rows):
        try:
            require(isinstance(row, dict) and row.get("check") == spec, "批量预检回执图位或请求不符")
            result = row.get("result")
            require(isinstance(result, dict) and result.get("gate") == "prompt-plan", "缺少正式拟发回执")
            raw = json.dumps(result, ensure_ascii=False, indent=2).encode() + b"\n"
            record_check(cmd, spec, page["checks"], row.get("exit_code"), result, raw)
            page.update(status="passed", **passed)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            page["error"] = str(exc)[:2048]


def batch_preflight(work, tip, spec, receipt, local):
    pages = spec["pages"]
    require(isinstance(pages, list) and 1 <= len(pages) <= 74, "pages 须为 1 至 74 个独立图位")
    ids = [p.get("image") if isinstance(p, dict) else None for p in pages]
    results = receipt["pages"] = [{"image": iid, "status": "failed", "checks": []} for iid in ids]
    order, rid = spec["work_order"], spec["round_id"]
    report = read_work_queue(work, order, rid, receipt)
    # 批量预检只带候选的短证据；完整逐页待办由 work_queue 原样返回。
    receipt["checks"][-1]["result"] = {key: report[key] for key in ("ok", "send_authorized", "work_order", "round_id", "stage")}
    plan = {row["image_id"]: row for row in report["pages"]}
    check_batch = {"gate": "batch", "step": "repair"}
    if order is not None:
        check_batch["work_order"] = order
    run_checks(work, tip, tip, [check_batch], receipt["checks"], local)
    pending = []
    for candidate, page in zip(pages, results):
        try:
            check_fields(candidate, ("image", "request"), ("private_edit_target",))
            iid, path = candidate["image"], candidate["request"]
            require(matches(iid, ID) and ids.count(iid) == 1, "本页图位 ID 无效或重复")
            page["request"] = path
            row = plan.get(iid)
            require(row and row["action"] == "prepare_batch_preflight",
                    f"该图本轮待办为 {row['action'] if row else '非本轮成员'}")
            check = {"gate": "prompt-plan", "image": iid, "request": path}
            gate_command(work, tip, check)
            blob = tree_entry(work, tip, path)
            request = json.loads(bounded_blob(work, blob, 1024 * 1024))
            ledger = row["ledger"]
            require((request.get("target_id"), request.get("budget_id"), request.get("work_order_id"),
                     request.get("batch_round_id"), request.get("review_batch_id"), request.get("review_round"),
                     request.get("review_evidence")) ==
                    (iid, iid, order, rid, row["batch_id"], row["round"], row["review_evidence"]),
                    "拟发请求与本图、工单、轮次或实读依据不符")
            slot = request.get("repair_candidate_slot")
            require(slot == row.get("repair_candidate_slot") and (slot is None or type(slot) is int),
                    "拟发请求须匹配本页待办的候选序号")
            if slot is not None:
                require(request.get("prompt_sha256") not in row["prior_candidate_prompts"]
                        and request.get("image_version") not in row["prior_candidate_versions"],
                        "本页候选须使用不同的提示词和版本")
            require(request.get("dependencies_repairing") == [], "需先核清本页外部返修依赖")
            references = request.get("ordered_references")
            require(isinstance(references, list) and references, "拟发返修缺少有序参考原件")
            private = candidate.get("private_edit_target")
            private_ref = None
            if "private_edit_target" in candidate:
                if local and isinstance(private, dict) and "git_blob" in private:
                    check_fields(private, ("version", "git_blob"))
                else:
                    check_fields(private, ("version", "release_id", "asset_id"))
                targets = [ref for ref in references if ref.get("role") == "edit-target"]
                require(len(targets) == 1, "私有底图必须是唯一的 edit-target")
                private_ref = targets[0]
            for index, ref in enumerate(references, 1):
                ref_path = ref.get("path")
                require(type(ref.get("index")) is int and ref["index"] == index and isinstance(ref_path, str)
                        and matches(ref.get("git_blob"), SHA1)
                        and (ref is private_ref or tree_entry(work, tip, ref_path) == ref["git_blob"]),
                        f"第 {index} 张拟用参考与生产提交不符")
            attempt = request.get("attempt")
            attempt_error = attempt_preflight_error(ledger, request)
            require(attempt_error is None, attempt_error)
            private_identity = None
            if private_ref is not None:
                private_identity = materialize_private_edit_target(
                    work, tip, order, rid, row, request, private, private_ref, local,
                )
            page.update(request_blob=blob, attempt=attempt, image_version=request["image_version"],
                        input_version=row["image_version"], input_sha256=row["image_sha256"],
                        prompt_sha256=request["prompt_sha256"], ledger_path=ledger["source"],
                        ledger_blob=tree_entry(work, tip, ledger["source"]))
            if slot is not None:
                page["repair_candidate_slot"] = slot
            require(matches(page["ledger_blob"], SHA1), "未取得正式调用账本")
            passed = {"private_edit_target": private_identity} if private_identity is not None else {}
            pending.append((check, page, passed))
        except (ValueError, KeyError, TypeError, OSError, AttributeError, subprocess.TimeoutExpired) as exc:
            page["error"] = str(exc)[:2048]
    run_prompt_plans(work, tip, pending, local)
    for page in results:
        for check in page["checks"]:
            result = check.get("result")
            if isinstance(result, dict):
                check["result"] = {"ok": result.get("ok"), "gate": "prompt-plan",
                                   "errors": [str(e)[:256] for e in result.get("errors", [])[:4]]}
    passed = sum(row["status"] == "passed" for row in results)
    receipt["status"] = "passed" if passed == len(results) else "partial" if passed else "failed"
    if passed < len(results):
        receipt["error"] = f"{len(results) - passed} 页未通过，详见逐页结果"


def manifest_blob(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def stage_manifest(work, raw):
    """只暂存索引和缺少的内容块。旧块继续为既有事务和历史快照提供原件。"""
    index, parts = store.encode(raw)
    added = set()
    for name, payload in parts.items():
        path = work / name
        require(path.resolve() == work.resolve() / name and not path.is_symlink(), "清单块路径不安全")
        if path.exists():
            # 历史块可被其他轮次引用，不能覆盖。暂存索引回读还会核对原始片段。
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)
        added.add(name)
    (work / MANIFEST).write_bytes(index)
    git(work, "add", "--", MANIFEST, *sorted(added))
    require(store.read_git(work, "") == raw, "分块清单暂存回读不一致")
    return added


def patch_manifest(work, tip, base, source_commit, jid, patch):
    check_fields(patch, ("path", "sha256", "base_manifest_blob", "result_sha256"))
    path = f"{QUEUE}/{jid}.patch"
    old = patch["base_manifest_blob"]
    require(patch["path"] == path and matches(old, SHA1) and matches(patch["sha256"], SHA256)
            and matches(patch["result_sha256"], SHA256), "补丁路径或摘要格式错误")
    physical = tree_entry(work, tip, MANIFEST)
    require(physical and tree_entry(work, base, MANIFEST) == physical,
            "当前清单或基线 blob 已变更，请在最新清单重建请求")
    sharded = store.is_index((work / MANIFEST).read_bytes())
    if sharded:
        before = store.read_git(work, tip)
        require(manifest_blob(before) == old and (base == tip or store.read_git(work, base) == before),
                "当前清单或基线 blob 已变更，请在最新清单重建请求")
    else:
        require(physical == old, "当前清单或基线 blob 已变更，请在最新清单重建请求")
    blob = tree_entry(work, source_commit, path)
    require(blob and tree_entry(work, source_commit + "^", path) is None
            and tree_entry(work, tip, path) == blob, "补丁须与请求一起新增且保持不变")
    raw = bounded_blob(work, blob, 16 * 1024 * 1024)
    require(hashlib.sha256(raw).hexdigest() == patch["sha256"], "补丁 SHA-256 不符")
    lines = raw.split(b"\n")
    header = re.fullmatch(rb"index ([0-9a-f]{40})\.\.([0-9a-f]{40}) 100644", lines[1]) if len(lines) > 4 else None
    require(lines[0].startswith(b"diff --git ") and header
            and lines[2].startswith((b"--- a/", b'--- "a/'))
            and lines[3].startswith((b"+++ b/", b'+++ "b/'))
            and lines[4].startswith(b"@@ ") and sum(s.startswith(b"diff --git ") for s in lines) == 1,
            "需要单个普通文件的 git diff --full-index 文本补丁")
    numstat = git(work, "apply", "--numstat", "-z", "-", data=raw)
    require(re.fullmatch(rb"[0-9]+\t[0-9]+\t" + re.escape(MANIFEST.encode()) + rb"\x00", numstat),
            "补丁只能修改生产清单")
    require(header[1].decode() == old, "补丁头基线对象不符")
    if sharded:
        # 请求仍对完整逻辑内容做差异核验，绝不接受请求方指定的分块路径或归档。
        with tempfile.TemporaryDirectory(prefix="dot-logical-diff-") as tmp:
            root = Path(tmp)
            git(root, "init", "-q", "--template=")
            source = root / MANIFEST
            source.parent.mkdir(parents=True)
            source.write_bytes(before)
            git(root, "add", "--", MANIFEST)
            git(root, "apply", "--cached", "--whitespace=nowarn", "-", data=raw)
            after = git(root, "show", ":" + MANIFEST)
        require(manifest_blob(after) == header[2].decode(), "补丁结果 Git 对象不符")
        require(hashlib.sha256(after).hexdigest() == patch["result_sha256"], "结果清单 SHA-256 不符")
        return stage_manifest(work, after)
    git(work, "apply", "--cached", "--whitespace=nowarn", "-", data=raw)
    require(git(work, "diff", "--cached", "--name-only", "-z") == MANIFEST.encode() + b"\0"
            and oid(work, ":" + MANIFEST) == header[2].decode(), "补丁结果 Git 对象不符")
    git(work, "checkout-index", "--force", "--", MANIFEST)
    require(hashlib.sha256((work / MANIFEST).read_bytes()).hexdigest() == patch["result_sha256"],
            "结果清单 SHA-256 不符")


def preserve_facts(before, after, label):
    """旧记录允许补字段、追加范围或事实；已登记的值和顺序必须能逐项回读。"""
    if before == after or before is None or before == "":
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key, value in before.items():
            require(key in after, f"{label}.{key} 的既有事实被移除")
            preserve_facts(value, after[key], f"{label}.{key}")
        return
    if isinstance(before, list) and isinstance(after, list):
        require(len(after) >= len(before), f"{label} 的既有记录被移除")
        for index, value in enumerate(before):
            preserve_facts(value, after[index], f"{label}[{index}]")
        return
    raise ValueError(f"{label} 的既有事实被改写")


def fixed_fields(old, new, fields, label):
    for key in fields:
        if key in old:
            require(key in new and old[key] == new[key], f"{label}.{key} 的原值不可重置")


def protect_counts(before, after, spent, remaining, label):
    for key in (*spent, *remaining):
        if type(before.get(key)) is int:
            value = after.get(key)
            require(type(value) is int and value >= 0 and
                    (value >= before[key] if key in spent else value <= before[key]),
                    f"{label}.{key} 的已用次数不可减少、剩余次数不可增加")


def rows_by_id(rows, key):
    require(isinstance(rows, list), f"{key} 记录须为列表")
    mapping = {row[key]: row for row in rows}
    require(len(mapping) == len(rows), f"{key} 重复")
    return mapping


def protect_manifest_history(old, new, publication_targets=()):
    """只对原清单中的历史做增量验证，需要原业务门禁的状态迁移返回相应命令。"""
    old_policy = old.get("daily_production_policy", {})
    policy = new.get("daily_production_policy", {})
    fixed_fields(old_policy, policy, ("per_image_max_requests",), "单图额度")
    fixed_fields(old_policy.get("prompt_archive", {}), policy.get("prompt_archive", {}),
                 ("baseline_commit", "effective_at", "cutover_evidence_commit", "cutover_evidence_path"),
                 "逐次提示词基线")
    preserve_facts(old.get("daily_native_budget_authorizations", []),
                   new.get("daily_native_budget_authorizations", []), "历史额度授权")
    stages = []
    for group, key in (("images", "image_id"), ("issues", "issue_id"), ("stories", "story_id")):
        previous = rows_by_id(old[group], key)
        current = rows_by_id(new[group], key)
        require(previous.keys() <= current.keys(), f"{group} 既有记录不可移除")
        if group == "images":
            for rid, image in current.items():
                path = image.get("path") or ""
                before = previous.get(rid, {})
                official = "AI同意" in Path(path).parts or path.startswith("精选作品/")
                require("用户同意" not in Path(path).parts or path == before.get("path"), "用户裁决路径不属于自动发布")
                if official:
                    changed = (path, image.get("version"), (image.get("identity") or {}).get("sha256")) != (
                        before.get("path"), before.get("version"), (before.get("identity") or {}).get("sha256"))
                    if changed:
                        require(path in publication_targets and bool(before), "正式图片归属或身份变更须走 publish")
                        fixed_fields(before, image, ("version", "budget_id", "dot_reviews", "dot_repairs", "main_review"),
                                     "正式发布 " + rid)
                        require((before.get("identity") or {}).get("sha256") == (image.get("identity") or {}).get("sha256"),
                                f"{rid} 正式发布须沿用已审核像素")
        for rid, before in previous.items():
            after = current[rid]
            if group == "images":
                for prior_read, updated_read in zip(before.get("dot_reviews", []), after.get("dot_reviews", [])):
                    for phase_key in ("review_phase", "release_eligible"):
                        require((phase_key in prior_read) == (phase_key in updated_read)
                                and type(prior_read.get(phase_key)) is type(updated_read.get(phase_key))
                                and prior_read.get(phase_key) == updated_read.get(phase_key),
                                f"{rid}.dot_reviews.{phase_key} 的原始相位不可重分类")
            if before == after:
                continue
            fixed_fields(before, after, ("budget_id", "budget_scope", "native_budget_source",
                                         "native_request_fact_source"), rid)
            for field, value in before.items():
                if field.endswith("_history") or field in ("dot_reviews", "dot_repairs", "legacy_evidence"):
                    preserve_facts(value, after.get(field), rid + "." + field)
            if group == "stories":
                old_source = before.get("source_story")
                if old_source and old_source != after.get("source_story"):
                    history = after.get("source_story_history", [])
                    require(after.get("source_story") and any(entry == old_source or isinstance(entry, dict)
                            and entry.get("source_story") == old_source for entry in history),
                            f"{rid} 正文变更须在 source_story_history 保留旧路径")
                if type(before.get("page_count")) is int:
                    count = after.get("page_count")
                    require(type(count) is int and count >= before["page_count"], f"{rid}.page_count 不可缩减")
                for field in ("base_image_ids", "final_4k_image_ids"):
                    preserve_facts(before.get(field, []), after.get(field, []), rid + "." + field)
            if group == "issues":
                for field, history_key in (("resolutions", "resolution_history"), ("reassessments", "reassessment_history")):
                    historical = after.get(history_key, [])
                    for iid, prior in (before.get(field) or {}).items():
                        archived = any(isinstance(item, dict) and (
                            item.get(iid) == prior or item.get("image_id") == iid and prior in item.values()
                        ) for item in historical)
                        if not archived:
                            preserve_facts(prior, (after.get(field) or {}).get(iid), f"{rid}.{field}.{iid}")
                mutable = {"status", "state", "next_action", "resolutions", "reassessments", "resolution_history"}
                for field in before.keys() - mutable:
                    preserve_facts(before[field], after.get(field), rid + "." + field)
            if group != "images":
                continue
            balance = before.get("budget_reconciliation") or {}
            new_balance = after.get("budget_reconciliation") or {}
            fixed_fields(balance, new_balance, ("image_id", "budget_id", "per_image_max_requests"), rid)
            protect_counts(balance, new_balance, ("actual_image_repairs_completed", "actual_merged_started_count",
                           "committed_started_count"), ("remaining_after_local_merge",), rid)
            blockage = before.get("budget_blockage") or {}
            new_blockage = after.get("budget_blockage") or {}
            if blockage and new_blockage and blockage.get("scope") == new_blockage.get("scope"):
                fixed_fields(blockage, new_blockage, ("limit",), rid)
                protect_counts(blockage, new_blockage, ("used",), (), rid)
            review = before.get("main_review")
            if review and review != after.get("main_review") and review not in after.get("main_review_history", []):
                preserve_facts(review, after.get("main_review"), rid + ".main_review")
            prior = before.get("review_batch") or {}
            batch = after.get("review_batch") or {}
            if prior.get("batch_id") and prior.get("batch_id") != batch.get("batch_id"):
                fixed_fields(prior, batch, ("budget_id",), rid)
                if prior.get("work_order_id"):
                    require(batch.get("work_order_id") == prior["work_order_id"] and
                            ((rid in composite.SCOPES and composite.KEY in batch) or
                             (after.get("presentation_iteration") or {}).get("abandoned_batch_id") == prior["batch_id"]),
                            f"{rid} 工单换批须保存原工单、真实次日迭代及原预算")
                    stages.append({"gate": "batch", "step": "plan", "work_order": prior["work_order_id"]})
                require(any(snapshot == prior for snapshot in after.get("review_batch_history", [])),
                        f"{rid} 换批前须在既有历史完整保留原审修批")
            else:
                require(all(batch.get(k) == prior.get(k) for k in (composite.KEY, composite.KEY_BLOB)),
                        "同审修批不得改写合成凭据")
                fixed_fields(prior, batch, ("budget_id", "batch_id", "work_order_id", "presentation_id",
                             "prior_actual_generation_rounds_in_same_presentation", "start_image_version",
                             "start_image_sha256", "maximum_total_actual_generation_rounds"), rid)
                protect_counts(prior, batch, ("actual_new_reviews", "actual_image_repairs", "actual_repair_stages",
                               "presentation_actual_repairs_used"), ("remaining_actual_presentation_generations",), rid)
            if batch.get("status") == "completed" and prior.get("status") != "completed":
                stages.append({"gate": "dot-review", "image": rid})
                stages.append({"gate": "batch", "step": "submit",
                               **({"work_order": batch["work_order_id"]} if batch.get("work_order_id") else {})})
    before = old.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    after = new.get("schedule", {}).get("dot", {}).get("batch_workflow", {})
    if before != after:
        prior_orders = rows_by_id(before.get("incremental_work_orders", []), "work_order_id")
        orders = rows_by_id(after.get("incremental_work_orders", []), "work_order_id")
        if before.get("cycle_id") != after.get("cycle_id") and before.get("rounds"):
            # 旧批在 Git 中保留，换批时由旧批每篇正式 final 负责验收。
            require(before.get("cycle_id") == old_policy.get("active_cycle_id") and
                    after.get("cycle_id") == policy.get("active_cycle_id") and
                    bool(after.get("cycle_id")), "批次切换须对应原、新活动批")
            stories = [row["story_id"] for row in old["stories"] if row.get("cycle_id") == before["cycle_id"]]
            require(stories, "旧批缺少已登记故事")
            stages.extend({"gate": "final", "story": story} for story in stories)
            prior_orders, before = {}, {}
        require(prior_orders.keys() <= orders.keys(), "已冻结工单不可移除")
        for oid, lane in [(None, after), *orders.items()]:
            previous_lane = before if oid is None else prior_orders.get(oid, {})
            if previous_lane == lane:
                continue
            if oid:
                fixed_fields(previous_lane, lane, ("work_order_id", "cycle_id", "parent_round_id",
                                                   "source_record", "image_ids"), oid)
            rounds = lane.get("rounds", [])
            previous_rounds = previous_lane.get("rounds", [])
            require(len(previous_rounds) <= len(rounds) <= len(previous_rounds) + 1, "整批轮次历史被移除或跳轮")
            for first, second in zip(previous_rounds, rounds):
                if first.get("closed_at"):
                    require(first == second, "已封账轮次被改写")
                fixed_fields(first, second, ("round_id", "opened_at", "members", "recovery"), "冻结轮次")
            scope = {"work_order": oid} if oid else {}
            if len(rounds) > len(previous_rounds):
                require(not previous_rounds or previous_rounds[-1].get("closed_at") or rounds[-1].get("recovery"),
                        "上一轮未完成且未登记续接")
                stages.append({"gate": "batch", "step": "review", **scope})
            if rounds and rounds[-1].get("closed_at") and (not previous_rounds or rounds[-1] != previous_rounds[-1]):
                stages.append({"gate": "batch", "step": "submit", **scope})
    return stages


def refresh_manifest_bridge(work):
    cmd = ["python3", EXPORT, "export", "--repo-root", ".", "--bridge-dir", BRIDGE,
           "--only", "--id", "production_manifest"]
    result = subprocess.run(cmd, cwd=work, capture_output=True, timeout=300)
    require(result.returncode == 0, "生产清单镜像导出失败")
    git(work, "add", "-A", "--", MANIFEST, BRIDGE + "/读取索引.txt", BRIDGE + "/production_manifest")


def github_release_response(repo, resource, accept):
    proc = subprocess.run(
        ["gh", "api", "-H", f"Accept: {accept}", f"repos/{repo}/releases/{resource}"],
        capture_output=True, timeout=60,
    )
    require(proc.returncode == 0, "未能从当前私库读取封账附件")
    return proc.stdout


def download_private_original(release_id, asset_id, filename, size):
    repo = os.environ.get("GITHUB_REPOSITORY")
    require(matches(repo, r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"), "缺少 GitHub 执行器仓库身份")
    release = json.loads(github_release_response(repo, release_id, "application/vnd.github+json"))
    require(release.get("id") == release_id and release.get("draft") is True
            and matches(release.get("tag_name"), rf"dot-private-{ID}"), "原件必须来自当前仓库的私有封账草稿")
    assets = [asset for asset in release.get("assets", []) if asset.get("id") == asset_id]
    require(len(assets) == 1 and assets[0].get("name") == filename and assets[0].get("size") == size
            and assets[0].get("state") == "uploaded", "封账附件文件名、大小或状态与真实终态不符")
    return github_release_response(repo, f"assets/{asset_id}", "application/octet-stream")


def private_original_descriptor(raw_input, required, wave=None):
    fields = ("image_id", "version", "release_id", "asset_id")
    check_fields(raw_input, fields if wave is not None else (*fields, "work_order"))
    image_id, version = raw_input["image_id"], raw_input["version"]
    order = raw_input.get("work_order")
    release_id, asset_id = (raw_input[key] for key in ("release_id", "asset_id"))
    require(matches(image_id, ID) and matches(version, r"v[0-9]{3,6}")
            and all(type(value) is int and 0 < value < 2**63 for value in (release_id, asset_id)),
            "封账附件的图位、版本、工单或 GitHub ID 不合规")
    if wave is None:
        require(matches(order, ID), "封账附件的图位、版本、工单或 GitHub ID 不合规")
        require({"gate": "batch", "step": "submit", "work_order": order} in required,
                "封账附件只能用于该工单的正式封账")
    else:
        member = wave["members"].get(image_id)
        require(member is not None and image_id not in (wave.get("blocked") or {})
                and version != member.get("image_version"), "封账附件必须是该全批轮次未阻塞成员的修后版本")
    return image_id, version, order, release_id, asset_id


def private_original_wave(previous, candidate, round_id, required):
    before = previous["schedule"]["dot"]["batch_workflow"]
    after = candidate["schedule"]["dot"]["batch_workflow"]
    prior_rounds, new_rounds = before["rounds"], after["rounds"]
    require({"gate": "batch", "step": "submit"} in required and before["cycle_id"] == after["cycle_id"]
            and prior_rounds and len(prior_rounds) == len(new_rounds),
            "私有原件只能用于本次正式关闭当前全批轮次")
    wave, closed = prior_rounds[-1], new_rounds[-1]
    require(wave["round_id"] == closed["round_id"] == round_id and not wave.get("closed_at")
            and closed.get("closed_at") and wave["members"] == closed["members"],
            "私有原件只能用于本次正式关闭同一个已冻结全批轮次")
    return wave


def committed_original_ledger(work, tip, manifest, image):
    story = rows_by_id(manifest["stories"], "story_id").get(image["story_id"])
    source = story.get("source_story") if story else None
    require(isinstance(source, str) and source.startswith("OC_Twilight_Observer/02_故事/")
            and all(part not in {"", ".", ".."} for part in source.split("/"))
            and "\\" not in source, "封账附件图位缺少已登记的故事来源")
    ledger_path = str(PurePosixPath(source).with_name("原生调用事实.jsonl"))
    blob = tree_entry(work, tip, ledger_path)
    require(blob is not None, "缺少当前生产分支的原生调用账本")
    return (json.loads(line) for line in bounded_blob(work, blob, 32 * 1024 * 1024).splitlines() if line.strip())


def verify_terminal_receipt(work, tip, terminal):
    receipt_path = terminal.get("tool_receipt")
    require(isinstance(receipt_path, str) and receipt_path.startswith(AREA + "/日志/")
            and all(part not in {"", ".", ".."} for part in receipt_path.split("/")),
            "私有底图缺少已登记的真实终态凭据")
    receipt_blob = tree_entry(work, tip, receipt_path)
    require(receipt_blob and json.loads(bounded_blob(work, receipt_blob, 16 * 1024 * 1024)).get("result") == terminal,
            "私有底图的提交终态凭据与调用账本不符")


def materialize_private_original(work, tip, raw_input, manifest, required, local, *, wave=None):
    image_id, version, order, release_id, asset_id = private_original_descriptor(raw_input, required, wave)
    image = rows_by_id(manifest["images"], "image_id").get(image_id)
    require(image is not None, "封账附件图位不在生产清单")
    completed = [entry for entry in committed_original_ledger(work, tip, manifest, image)
                 if entry.get("state") == "completed"
                 and (entry.get("target_id"), entry.get("image_version"), entry.get("work_order_id"))
                 == (image_id, version, order)
                 and (wave is None or (
                     (entry.get("batch_round_id"), entry.get("review_batch_id"), entry.get("review_round"),
                      entry.get("prompt_use")) == (wave["round_id"], wave["members"][image_id]["batch_id"],
                                                   wave["members"][image_id]["round"], "repair")))]
    require(len(completed) == 1, "需要唯一、已经完成的该版本工单终态" if wave is None
            else "需要唯一、已经完成的该全批轮次修后终态")
    identity = materialize_original_bytes(work, tip, completed[0], image_id, version, release_id, asset_id, local)
    scope = ({"work_order": order} if wave is None else
             {"round_id": wave["round_id"], "batch_id": wave["members"][image_id]["batch_id"],
              "repair_round": wave["members"][image_id]["round"]})
    return {**identity, **scope}


def model_original_name(iid, version, name):
    # 两代模型终态分别使用短名和带后缀的长名。只沿用账本原名，不猜路径或改写历史。
    require(matches(iid, ID) and matches(version, r"v[0-9]{3,6}")
            and name in (f"{iid}_{version}.png", f"{iid}_{version}_模型原图.png"),
            "终态不是可核验的 Git 外原图：须为同图同版 PNG 文件名")
    return name


def private_terminal_identity(terminal, filename):
    size, sha, git_blob = (terminal.get(key) for key in ("bytes", "sha256", "git_blob"))
    require(terminal.get("output_git_present") is False and terminal.get("output_path_or_error") == filename
            and type(size) is int and 0 < size <= MAX_PRIVATE_ORIGINAL_BYTES
            and matches(sha, SHA256) and matches(git_blob, SHA1), "终态不是可核验的 Git 外原图")
    return size, sha, git_blob


def materialize_original_bytes(work, tip, terminal, image_id, version, release_id, asset_id, local, *, filename=None):
    if filename is None:
        filename = model_original_name(image_id, version, terminal.get("output_path_or_error"))
    size, sha, git_blob = private_terminal_identity(terminal, filename)
    destination = work / filename
    require(tree_entry(work, tip, filename) is None and not destination.exists()
            and not destination.is_symlink(), "原图仅可写入隔离树的空闲未跟踪路径")
    if local and release_id is None:
        from Dot审核身份 import private_cache_file
        directory = os.environ.get("OC_DOT_REPAIR_CACHE")
        require(directory, "离线私档底图缺少 OC_DOT_REPAIR_CACHE")
        path = private_cache_file(directory, filename)
        require(path.stat().st_size == size, "私档底图大小不符")
        raw = path.read_bytes()
    elif local:
        directory = os.environ.get("DOT_PRIVATE_ORIGINALS_DIR")
        require(directory, "隔离本地验证需要 DOT_PRIVATE_ORIGINALS_DIR")
        path = Path(directory) / filename
        require(path.is_file() and path.stat().st_size == size, "隔离本地原件不存在或大小不符")
        raw = path.read_bytes()
    else:
        raw = download_private_original(release_id, asset_id, f"{image_id}_{version}.png", size)
    require(len(raw) == size and hashlib.sha256(raw).hexdigest() == sha
            and git(work, "hash-object", "--stdin", data=raw).decode().strip() == git_blob,
            "私有原件的字节数、SHA-256 或 Git blob 与真实终态不符")
    with destination.open("xb") as output:
        output.write(raw)
    return {"image_id": image_id, "version": version, "bytes": size, "sha256": sha, "git_blob": git_blob}


def staging_api(endpoint, *args, data=None):
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "-H", "X-GitHub-Api-Version: 2022-11-28",
         endpoint, *args], input=data, capture_output=True, timeout=120,
    )
    status = re.search(rb"HTTP (\d{3})", proc.stderr)
    suffix = f" (HTTP {status[1].decode()})" if status else ""
    require(proc.returncode == 0, f"GitHub 私有原件暂存请求失败：{endpoint}{suffix}")
    return proc.stdout


def existing_staging_release(repo, tag):
    endpoint = f"repos/{repo}/releases"
    # Releases-by-tag can omit drafts. Listing with this credential includes them.
    ids = staging_api(endpoint + "?per_page=100", "--paginate", "--jq",
                      f'.[] | select(.tag_name == "{tag}") | .id').splitlines()
    require(len(ids) <= 1, "暂存标签对应多个 Release")
    if not ids:
        return None
    require(ids[0].isdigit(), "暂存草稿 ID 不合规")
    return json.loads(staging_api(f"{endpoint}/{ids[0].decode()}"))


def staging_release_id(release, tag):
    require(release.get("draft") is True and release.get("tag_name") == tag
            and type(release.get("id")) is int and release["id"] > 0,
            "暂存标签未绑定当前私库的唯一草稿")
    return release["id"]


def verify_staging_png(raw, identity):
    require(composite.digest(raw) == identity, "暂存原件的字节数、SHA-256 或 Git blob 与真实终态不符")
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError("暂存 PNG 文件校验缺少 Pillow") from exc
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as png:
            png.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("暂存原件未通过 PNG 文件校验") from exc


def stage_private_original(work, tip, request):
    check_fields(request, ("image_id", "version", "source_blob"))
    iid, version, source = (request[k] for k in ("image_id", "version", "source_blob"))
    require(matches(iid, ID) and matches(version, r"v[0-9]{3,6}") and matches(source, SHA1),
            "暂存图位、版本或源 blob 不合规")
    manifest = json.loads(store.read_git(work, tip))
    image = rows_by_id(manifest["images"], "image_id").get(iid)
    require(image is not None, "暂存图位不在生产清单")
    terminals = [entry for entry in committed_original_ledger(work, tip, manifest, image)
                 if (entry.get("target_id"), entry.get("image_version"), entry.get("state")) ==
                 (iid, version, "completed")]
    require(len(terminals) == 1, "暂存需要该图位版本唯一的已提交完成终态")
    terminal = terminals[0]
    name = model_original_name(iid, version, terminal.get("output_path_or_error"))
    size, sha, blob = private_terminal_identity(terminal, name)
    require(blob == source and terminal.get("tool") in ("OpenAI built-in imagegen", "imagegen"),
            "源 blob 或生图工具与模型原图终态不符")
    verify_terminal_receipt(work, tip, terminal)
    repo = os.environ.get("GITHUB_REPOSITORY")
    require(repo == STAGING_REPO and staging_api(f"repos/{repo}", "--jq", ".private").strip() == b"true",
            "暂存仅限授权的 GitHub 私库")
    identity = {"bytes": size, "sha256": sha, "git_blob": blob}
    tag = "dot-private-" + source
    filename = f"{iid}_{version}.png"
    release = existing_staging_release(repo, tag)
    asset = None
    if release is not None:
        release_id = staging_release_id(release, tag)
        found = [entry for entry in release["assets"] if entry.get("name") == filename]
        require(len(found) <= 1, "同名暂存附件不唯一")
        asset = found[0] if found else None
    # A GitHub 502 on upload can leave an empty starter that blocks the retry.
    starter = asset is not None and asset.get("state") == "starter" and asset.get("size") == 0
    if asset is None or starter:
        raw = staging_api(f"repos/{repo}/git/blobs/{source}", "-H", "Accept: application/vnd.github.raw+json")
        verify_staging_png(raw, identity)
        if release is None:
            payload = {"tag_name": tag, "target_commitish": tip, "draft": True}
            release = json.loads(staging_api(f"repos/{repo}/releases", "--method", "POST", "--input", "-",
                                             data=json.dumps(payload).encode()))
            release_id = staging_release_id(release, tag)
        if starter:
            require(type(asset.get("id")) is int and asset["id"] > 0, "未完成附件 ID 不合规")
            staging_api(f"repos/{repo}/releases/assets/{asset['id']}", "--method", "DELETE")
        url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={filename}"
        asset = json.loads(staging_api(url, "--method", "POST", "--input", "-", "-H", "Content-Type: image/png",
                                       "-H", f"Content-Length: {size}", data=raw))
    asset_id = asset.get("id")
    require(type(asset_id) is int and asset_id > 0 and asset.get("name") == filename
            and asset.get("state") == "uploaded" and asset.get("size") == size,
            "暂存附件身份、大小或上传状态不符")
    saved = download_private_original(release_id, asset_id, filename, size)
    verify_staging_png(saved, identity)
    return {"image_id": iid, "version": version, "release_id": release_id, "asset_id": asset_id, **identity}


def private_edit_source(work, tip, order, rid, row, request, version, ref):
    """预检与回执复核共用上一轮的冻结候选、账本、工具终态三方身份。"""
    require(matches(version, r"v[0-9]{3,6}"), "私有底图版本不合规")
    iid = row["image_id"]
    manifest = json.loads(store.read_git(work, tip))
    workflow = manifest["schedule"]["dot"]["batch_workflow"]
    lane = rows_by_id(workflow["incremental_work_orders"], "work_order_id").get(order)
    require(lane and iid in lane["image_ids"] and len(lane["rounds"]) >= 2, "私有底图须沿用原增量工单")
    prior, current = lane["rounds"][-2:]
    prior_member = prior["members"].get(iid)
    member = current["members"].get(iid)
    require(prior.get("closed_at") and current["round_id"] == rid and not current.get("closed_at")
            and prior_member and member
            and all(iid not in (wave.get("blocked") or {}) for wave in (prior, current)),
            "私有底图须对应本图当前冻结轮及上一已封账轮")
    image = rows_by_id(manifest["images"], "image_id")[iid]
    candidate = image.get("work_order_candidate") or {}
    change = request.get("prompt_change") or {}
    sha = candidate.get("sha256")
    identity = version, sha
    require((image.get("review_batch") or {}).get("work_order_id") == order
            and candidate.get("release_eligible") is False
            and candidate.get("version") == version
            and identity
            == (member.get("image_version"), member.get("image_sha256"))
            == (row.get("image_version"), row.get("image_sha256"))
            == (change.get("input_version"), change.get("input_sha256"))
            and version != prior_member.get("image_version")
            and request.get("prompt_use") == "repair" and request.get("route") == "MODEL_FULL_PAGE",
            "私有底图须精确对应当前工作候选、冻结输入和拟发返修")
    batch = image["review_batch"]
    is_composite = (composite.KEY in batch and identity ==
                    (batch.get("start_image_version"), batch.get("start_image_sha256")))
    filename = (composite.archive_name(version, iid) if is_composite else
                model_original_name(iid, version, candidate.get("path")))
    require(candidate.get("path") == ref.get("path") == filename and ref.get("git_blob") == candidate.get("git_blob")
            and ref.get("sha256", sha) == sha and ref.get("bytes", candidate.get("bytes")) == candidate.get("bytes")
            and not ({"entryId", "source_commit"} & ref.keys()), "私有 edit-target 的来源与原件身份不符")
    if is_composite:
        return None, manifest
    expected = (iid, version, order, prior["round_id"], prior_member["batch_id"], prior_member["round"], "repair")
    completed = [entry for entry in committed_original_ledger(work, tip, manifest, image)
                 if entry.get("state") == "completed"
                 and tuple(entry.get(k) for k in ("target_id", "image_version", "work_order_id", "batch_round_id",
                                                 "review_batch_id", "review_round", "prompt_use")) == expected]
    require(len(completed) == 1, "需要上一已封账轮唯一的同图位修后完成终态")
    terminal = completed[0]
    require(all(terminal.get(k) == candidate.get(k) for k in ("bytes", "sha256", "git_blob")),
            "私有底图清单与真实终态身份不符")
    verify_terminal_receipt(work, tip, terminal)
    private_terminal_identity(terminal, filename)
    return terminal, manifest


def materialize_private_edit_target(work, tip, order, rid, row, request, private, ref, local):
    iid, version = row["image_id"], private["version"]
    if local and "git_blob" in private:
        check_fields(private, ("version", "git_blob"))
        require(matches(private["git_blob"], SHA1) and private["git_blob"] == ref.get("git_blob"),
                "离线私档底图与拟发对象不符")
        release_id = asset_id = None
    else:
        check_fields(private, ("version", "release_id", "asset_id"))
        release_id, asset_id = private["release_id"], private["asset_id"]
        require(all(type(v) is int and 0 < v < 2**63 for v in (release_id, asset_id)),
                "私有底图的版本或 GitHub ID 不合规")
    terminal, manifest = private_edit_source(work, tip, order, rid, row, request, version, ref)
    if terminal is None:
        require(release_id is not None, "合成原件必须提供草稿附件")
        result = private_composite_request(work, tip, manifest, manifest, {
            "image_id": iid, "output": {"release_id": release_id, "asset_id": asset_id},
        }, local)
        return {**result, "reference_index": ref["index"]}
    result = materialize_original_bytes(work, tip, terminal, iid, version, release_id, asset_id, local)
    return {**result, "source_round_id": terminal["batch_round_id"], "reference_index": ref["index"]}


def private_composite_request(work, tip, before, after, supplied, local):
    previous = rows_by_id(before["images"], "image_id")
    proposed = rows_by_id(after["images"], "image_id")
    new_composites = set()
    for iid, page in proposed.items():
        current = page.get("review_batch") or {}
        earlier = (previous.get(iid) or {}).get("review_batch") or {}
        if current.get(composite.KEY) and (current.get(composite.KEY), current.get("batch_id")) != (
                earlier.get(composite.KEY), earlier.get("batch_id")):
            new_composites.add(iid)
    if supplied is None:
        require(not new_composites, "登记合成须提供经过验真的私有原件")
        return None
    iid = supplied.get("image_id", composite.IMAGE)
    scope = composite.SCOPES.get(iid)
    require(scope and new_composites <= {iid}, "一份合成请求只能选择已授权的一个图位")
    old, image = previous[iid], proposed[iid]
    prior, batch = old.get("review_batch") or {}, image.get("review_batch") or {}
    evidence = batch.get(composite.KEY)
    require(evidence, "私有合成附件仅供已登记的合成版")
    registering = iid in new_composites
    order, source_round = scope["order"], scope["source_round"]
    require(matches(batch.get(composite.KEY_BLOB), SHA1)
            and tree_entry(work, tip, evidence) == batch[composite.KEY_BLOB], "须先提交固定的合成凭据")
    proof = composite.read_receipt(work, evidence)
    require(tree_entry(work, tip, scope["authorization"]) == proof["approval"]["source_git_blob"]
            and tree_entry(work, tip, proof["evidence"]["coordinate_map_path"]) ==
            proof["evidence"]["coordinate_map_git_blob"]
            and tree_entry(work, tip, proof["evidence"]["route_fact_path"]),
            "合成授权、映射和实际路线须为该生产提交中的文件")
    output = proof["output"]
    candidate = image.get("work_order_candidate") or {}
    require(all(candidate.get(k) == output[k] for k in composite.IDENTITY),
            "合成输出必须与当前工作候选绑定")
    require(composite.valid_batch(image, batch, proof), "合成实读批与输出不符")
    roles = (*scope["sources"], "output") if registering else ("output",)
    check_fields(supplied, roles, ("image_id",))
    if registering:
        workflow = before["schedule"]["dot"]["batch_workflow"]
        lane = rows_by_id(workflow["incremental_work_orders"], "work_order_id")[order]
        wave = lane["rounds"][-1]
        require(wave["round_id"] == source_round and wave.get("closed_at")
                and composite.valid_transition(work, image, prior, batch),
                "须在指定的原工单轮真实封账后登记合成实读批")
        require(composite.timestamp(wave["closed_at"]) <= composite.timestamp(proof["completed_at"]),
                "合成实际完成时间早于原轮封账")
        require(candidate.get("path") == composite.archive_name(output["version"], iid)
                and candidate.get("release_eligible") is False, "合成初稿必须保持私有、未放行")
        if iid == composite.P04:
            base = old.get("work_order_candidate") or {}
            require(set(wave["members"]) == {iid} and base.get("release_eligible") is False
                    and all(base.get(k) == proof["base"][k] for k in composite.IDENTITY),
                    "P04 合成须使用本图 R06 已封账且仍未放行的 v014 候选")
        ledger = list(committed_original_ledger(work, tip, before, old))
    checked = {}
    for role in roles:
        descriptor = supplied[role]
        check_fields(descriptor, ("release_id", "asset_id"))
        release_id, asset_id = descriptor["release_id"], descriptor["asset_id"]
        require(all(type(v) is int and 0 < v < 2**63 for v in (release_id, asset_id)), "合成草稿附件 ID 无效")
        spec = proof[role]
        version = spec["version"]
        if role == "output":
            filename = composite.archive_name(version, iid)
            terminal = {**spec, "output_git_present": False, "output_path_or_error": filename}
        else:
            filename = f"{iid}_{version}_模型原图.png"
            entries = [r for r in ledger
                       if (r.get("state"), r.get("target_id"), r.get("work_order_id"), r.get("image_version"))
                       == ("completed", iid, order, version)
                       and all(r.get(k) == spec[k] for k in ("bytes", "sha256", "git_blob"))]
            require(len(entries) == 1, "合成源缺少唯一、真实、同页同工单的模型终态")
            terminal = entries[0]
            require(composite.local_record(work, terminal["tool_receipt"]).get("result") == terminal,
                    "合成源的终态凭据与账本不符")
        materialize_original_bytes(work, tip, terminal, iid, version, release_id, asset_id, local,
                                   filename=filename)
        checked[role] = (work / filename).read_bytes()
    if registering:
        composite.verify_pixels(proof, checked)
    return {"image_id": iid, "work_order": order, "evidence": evidence,
            "source_round_id": source_round, **{k: output[k] for k in composite.IDENTITY}}


def check_private_original_operation(spec, operation):
    fields = {"private_original", "private_originals"} & spec.keys()
    require(len(fields) <= 1, "私有原件单项与数组不能并用")
    require(not fields or operation == "apply_manifest", "私有原件仅供清单封账回写")
    if operation == "apply_manifest" and "round_id" in spec:
        require(fields == {"private_originals"} and matches(spec["round_id"], ID),
                "全批私有原件须提供 private_originals 数组与有效 round_id")


def materialize_private_originals(work, tip, inputs, manifest, required, local, *, wave=None):
    require(isinstance(inputs, list) and 1 <= len(inputs) <= 2,
            "私有原件数组须有一至两项")
    descriptors = [private_original_descriptor(item, required, wave) for item in inputs]
    require(wave is not None or len({item[2] for item in descriptors}) == 1, "私有原件必须属于同一工单")
    require(len({item[0].casefold() for item in descriptors}) == len(descriptors), "私有原件图位重复")
    require(len({item[4] for item in descriptors}) == len(descriptors), "私有原件附件重复")
    # The inherited materializer derives each root-level destination from the
    # validated image ID and version. It also rejects existing/tracked paths.
    return [materialize_private_original(work, tip, item, manifest, required, local, wave=wave)
            for item in inputs]


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run_identity():
    active = os.environ.get("GITHUB_ACTIONS") == "true"
    run_id = os.environ.get("GITHUB_RUN_ID") if active else None
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT") if active else None
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    url = f"{server.rstrip('/')}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None
    if url and attempt:
        url += f"/attempts/{attempt}"
    return {"github_run_id": run_id, "github_run_attempt": attempt, "github_run_url": url}


def job(root, tip, jid, file, local):
    receipt = {"schema_version": 1, "job_id": jid, "status": "failed", "checked_commit": tip,
               "requested_base": None, "job_blob": None, "request_commit": None, "checks": [],
               "production_commit": None, "error": None, "observed_at": utc_now(), **run_identity()}
    try:
        blob = tree_entry(root, tip, file)
        receipt["job_blob"] = blob
        history = git(root, "log", "--first-parent", "--diff-filter=A", "--format=%H", tip, "--", file)
        additions = history.decode().splitlines()
        require(len(additions) == 1, "请求须为生产分支首次且唯一新增")
        source = additions[0]
        receipt["request_commit"] = source
        require(tree_entry(root, source, file) == blob, "已提交的请求内容不可改写，请换用新 ID")
        spec = json.loads(bounded_blob(root, blob, 65536))
        check_fields(spec, ("schema_version", "job_id", "operation", "checks", "base_commit"),
                     ("patch", "files", "stories", "work_order", "round_id", "pages",
                      "private_original", "private_originals", "private_composite", "original"))
        base, op, checks = spec["base_commit"], spec["operation"], spec["checks"]
        require(type(spec["schema_version"]) is int and spec["schema_version"] == 1 and spec["job_id"] == jid
                and matches(base, SHA1), "请求版本、ID 或基线错误")
        receipt["requested_base"] = base
        require(op in ("gate", "apply_manifest", "publish", "batch_preflight", "work_queue", "stage_private_original"),
                "未知操作")
        require(("original" in spec) == (op == "stage_private_original"), "暂存操作与 original 字段不符")
        if op == "stage_private_original":
            check_fields(spec, ("schema_version", "job_id", "operation", "checks", "base_commit", "original"))
            require(checks == [] and not local, "暂存请求须通过远端执行器执行且 checks 为空")
        check_private_original_operation(spec, op)
        require("private_composite" not in spec or
                (op == "apply_manifest" and isinstance(spec["private_composite"], dict)
                 and not ({"private_original", "private_originals"} & spec.keys())),
                "私有合成只用于清单回写且不能与原件字段并用")
        planning = op in ("batch_preflight", "work_queue")
        scoped = op == "batch_preflight" or (op == "work_queue" and bool({"work_order", "round_id"} & spec.keys()))
        scope_fields = {"work_order", "round_id"} if scoped else set()
        if op == "apply_manifest" and "round_id" in spec:
            scope_fields.add("round_id")
        if op == "batch_preflight":
            scope_fields.add("pages")
        require(spec.keys() & {"work_order", "round_id", "pages"} == scope_fields, "操作与工单范围字段不符")
        if planning:
            require(checks == [] and "patch" not in spec and not ({"files", "stories"} & spec.keys())
                    and (not scoped or (spec["work_order"] is None or matches(spec["work_order"], ID))
                         and matches(spec["round_id"], ID)), "工单请求字段不合规")
            receipt.update(operation=op, work_order=spec.get("work_order"), round_id=spec.get("round_id"))
        has_patch = "patch" in spec
        require((op != "gate" or not has_patch) and (op != "apply_manifest" or has_patch)
                and ({"files", "stories"} & spec.keys()) == ({"files", "stories"} if op == "publish" else set()),
                "操作与补丁或发布字段不符")
        require(isinstance(checks, list) and len(checks) <= 16 and (checks or op != "gate"),
                "checks 须为至多 16 项的检查列表")
        for check in checks:
            if isinstance(check, dict) and check.get("gate") == "prompt-plan":
                gate_command(root, tip, check)
                raise ValueError("拟发返修须使用 batch_preflight，由正式队列核对同页槽位与输入")
        if op != "gate":
            require(all(isinstance(c, dict) and c.get("gate") != "prompts" for c in checks),
                    "prompts 读取已发布远端，不能用作候选检查")
        git(root, "merge-base", "--is-ancestor", base, source)
        if op == "stage_private_original":
            receipt["operation"] = op
            receipt["private_original"] = stage_private_original(root, tip, spec["original"])
            receipt["status"] = "passed"
            return receipt
        with checkout(root, tip) as work:
            if op == "batch_preflight":
                batch_preflight(work, tip, spec, receipt, local)
                return receipt
            if op == "work_queue":
                read_work_queue(work, spec.get("work_order"), spec.get("round_id"), receipt)
                receipt["status"] = "passed"
                return receipt
            required = []
            wave = None
            new_parts = set()
            if has_patch:
                new_parts = patch_manifest(work, tip, base, source, jid, spec["patch"]) or set()
                run_checks(work, tip, tip, [{"gate": "structure"}], receipt["checks"], local)
                previous = json.loads(store.read_git(work, tip))
                candidate = json.loads(store.read_bytes(work / MANIFEST))
                targets = {item.get("target") for item in spec["files"]} if op == "publish" else set()
                required.extend(protect_manifest_history(previous, candidate, targets))
                checked_composite = private_composite_request(
                    work, tip, previous, candidate, spec.get("private_composite"), local,
                )
                if checked_composite is not None:
                    receipt["private_composite"] = checked_composite
                if "private_original" in spec:
                    receipt["private_original"] = materialize_private_original(
                        work, tip, spec["private_original"], previous, required, local,
                    )
                elif "private_originals" in spec:
                    wave = (private_original_wave(previous, candidate, spec["round_id"], required)
                            if "round_id" in spec else None)
                    receipt["private_originals"] = materialize_private_originals(
                        work, tip, spec["private_originals"], previous, required, local, wave=wave,
                    )
                from Dot审核身份 import verify_new_reviews
                if wave is None:
                    verify_new_reviews(work, previous, candidate)
                else:
                    verify_new_reviews(work, previous, candidate,
                                       private_batch_originals=receipt["private_originals"])
                if store.is_index((work / MANIFEST).read_bytes()):
                    receipt["logical_manifest"] = {"sha256": spec["patch"]["result_sha256"],
                                                   "added_parts": len(new_parts)}
                receipt["manifest_history_checked_against"] = tip
            if op == "publish":
                from Dot候选发布 import stage_publication, target_kind
                paths, stories = stage_publication(work, tip, jid, spec["files"], spec["stories"])
                expected = set(paths) | new_parts | ({MANIFEST} if has_patch else set())
                actual = git(work, "diff", "--cached", "--no-renames", "--name-only", "-z").decode().split("\0")
                require(expected == set(filter(None, actual)), "候选暂存文件与已核对来源不一致")
                includes_collection = any(target_kind(PurePosixPath(path)) != "story" for path in paths)
                scoped_staged = [check for check in checks
                                 if check.get("gate") == "staged" and "work_order" in check]
                # The staged gate verifies that the entire candidate belongs to the requested work order.
                if not includes_collection and len(scoped_staged) == 1:
                    required.append(scoped_staged[0])
                else:
                    required.append({"gate": "staged"})
                if includes_collection:
                    required.extend({"gate": "final", "story": story} for story in stories)
                receipt["publication_paths"] = paths
            if op != "gate":
                receipt["candidate_tree"] = git(work, "write-tree").decode().strip()
            combined = []
            for check in [*required, *checks]:
                if check not in combined:
                    combined.append(check)
            run_checks(work, tip, base if op == "gate" else tip, combined, receipt["checks"], local)
            if op != "gate":
                if has_patch:
                    refresh_manifest_bridge(work)
                receipt["published_tree"] = git(work, "write-tree").decode().strip()
                git(work, "commit", "--quiet", "-m", f"Dot {'发布审核通过的作品' if op == 'publish' else '合入生产清单'} {jid}")
                receipt["production_commit"] = oid(work, "HEAD")
        receipt["status"] = "passed"
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired) as exc:
        receipt.update(error=str(exc)[:2048], production_commit=None)
    return receipt


def receipt_commit(root, previous, receipt):
    jid = receipt["job_id"]
    payload = (json.dumps(receipt, indent=2, ensure_ascii=False) + "\n").encode()
    blob = git(root, "hash-object", "-w", "--stdin", data=payload).decode().strip()
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if previous:
            git(root, "read-tree", previous, env=env)
        git(root, "update-index", "--add", "--cacheinfo", "100644", blob, f"jobs/{jid}.json", env=env)
        tree = git(root, "write-tree", env=env).decode().strip()
    parents = ["-p", previous] if previous else []
    return git(root, "commit-tree", tree, *parents, "-m", f"登记 Dot 请求 {jid} 的真实执行结果").decode().strip()


def tips(root, local):
    if local:
        refs = git(root, "for-each-ref", "--format=%(objectname) %(refname)", PROD, RUNTIME)
    else:
        refs = git(root, "ls-remote", "--heads", "origin", PROD, RUNTIME)
    found = dict((ref, sha) for sha, ref in (line.split() for line in refs.decode().splitlines()))
    require(PROD in found, "没有生产分支")
    if not local:
        git(root, "fetch", "--quiet", "--no-tags", "origin", *found.values())
    return found[PROD], found.get(RUNTIME)


def save(root, local, tip, runtime, receipt):
    receipt["completed_at"] = utc_now()
    commit = receipt_commit(root, runtime, receipt)
    refs = [(RUNTIME, commit, runtime or ZERO)]
    if receipt["production_commit"]:
        refs.append((PROD, receipt["production_commit"], tip))
    if local:
        # 测试模式在隔离仓使用相同的原子引用事务，不访问网络。
        txn = "".join(f"update {ref} {new} {old}\n" for ref, new, old in refs)
        git(root, "update-ref", "--stdin", data=txn.encode())
    else:
        git(root, "push", "--atomic", "origin", *(f"{new}:{ref}" for ref, new, _ in refs))


def process(root, local=False):
    tip, runtime = tips(root, local)
    rows = git(root, "ls-tree", "-r", "--name-only", "-z", tip, "--", QUEUE)
    existing = set(git(root, "ls-tree", "-r", "--name-only", "-z", runtime, "--", "jobs")
                   .decode().split("\0")) if runtime else set()
    for file in rows.decode().split("\0"):
        match = re.fullmatch(re.escape(QUEUE) + rf"/({ID})\.json", file)
        if not match or f"jobs/{match[1]}.json" in existing:
            continue
        jid = match[1]
        tip, runtime = tips(root, local)
        if runtime and tree_entry(root, runtime, f"jobs/{jid}.json"):
            continue
        receipt = job(root, tip, jid, file, local)
        if receipt["status"] in ("passed", "partial") and not receipt["production_commit"]:
            head, _ = tips(root, local)
            if head != tip:
                if receipt.get("operation") == "batch_preflight":
                    # 原结果只属于 tip。发图侧必须在实际最新头逐页复核，失败则合并重检。
                    receipt.update(production_head_at_check_end=head, recheck_required=True)
                elif receipt.get("operation") == "stage_private_original":
                    # 已回读的附件绑定不可变的终态提交。后续封账仍须校验届时的清单与凭据。
                    receipt["production_head_at_check_end"] = head
                else:
                    receipt.update(status="failed", error="生产分支在检查期间已变化，请以新请求核验最新提交")
        try:
            save(root, local, tip, runtime, receipt)
        except ValueError:
            current, latest = tips(root, local)
            if latest and tree_entry(root, latest, f"jobs/{jid}.json"):
                continue
            if not receipt["production_commit"] or current == tip:
                raise
            receipt.update(status="failed", production_commit=None,
                           error="生产分支在推送前已变化，未合入清单；请基于最新提交重建请求")
            save(root, local, current, latest, receipt)
        print(f"{jid} {receipt['status']}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--local-refs", action="store_true", help="仅在隔离试验仓原子写本地分支")
    args = parser.parse_args()
    process(args.repo.resolve(), args.local_refs)
