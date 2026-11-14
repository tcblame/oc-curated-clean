"""将有来源的用户裁决关联到输出并关闭执行；生成后可跳过 AI 审核直接裁决，支持中断恢复。"""
from __future__ import annotations

import json
from pathlib import Path
import re

import 视觉执行状态 as states
import 视觉状态 as assets
from 视觉任务规格 import TaskSpecError


def _link_kb_feedback(feedback: dict, *, spec: dict, root: Path) -> dict:
    """通过 task_id+output SHA 将晚到裁决接回已有 generation outcome。

    找不到带真实 retrieval/application 的 task-bound v2 事件时明确返回
    skipped，避免把路径、时间或旧 v2 记录猜成采用关联。
    """
    from 视觉反馈KB适配器 import link_feedback
    return link_feedback(feedback=feedback, spec=spec, root=root)


def _record_lesson(root: Path, spec: dict, feedback: dict, effective: str) -> None:
    """用户原话进入项目经验表，下次 --prepare 自动提醒；同一事件只记一次。"""
    from 视觉经验 import record_feedback_lesson
    from 做法记录 import record_feedback
    record_feedback_lesson(root, spec, feedback, effective)
    record_feedback(root, spec, effective)


def inside(root: Path, raw: str) -> Path:
    path = (root / raw).resolve()
    if not path.is_relative_to(root.resolve()):
        raise TaskSpecError("反馈证据路径越出项目。")
    return path


def _close_generated(root: Path, paths: dict, spec: dict, feedback: dict, effective: str, reason: str,
                     receipt: dict | None, receipt_path: Path, evidence_sha: str, client) -> dict:
    """刚生成、未做 AI 审核的图：按用户裁决直接归档并关闭，AI 审核变为可选。

    每一步都可重入：receipt 先落盘，重试时跳过已完成的移动和状态迁移。
    """
    expected_sha = feedback["output_sha256"].upper()
    if receipt is None:
        state = states.load_state(paths["state"])
        if state.get("model_call_in_flight"):
            raise TaskSpecError("模型请求仍在途，不能登记用户裁决。")
        task = client.load_task(paths["task"], enforce_retrieval_freshness=False, require_archive_target=True)
        states.verify_task_state(root, task)
        if states.sha256_file(task["output_path"]) != expected_sha or state["projections"].get("output_sha256") != expected_sha:
            raise TaskSpecError("用户反馈输出身份与当前生成图不一致。")
        target_status = "user_accepted" if effective == "accepted" else "rejected"
        archive = task.get("archive_output_path") or task["output_path"]
        target = assets.change_status_path(root, archive, target_status)
        if target.exists():
            raise TaskSpecError("用户裁决归档目标已存在，拒绝覆盖。")
        receipt = {"schema": "twilight.user-feedback-receipt/v1", "feedback": feedback,
                   "evidence_sha256": evidence_sha, "status": "pending", "effective_verdict": effective,
                   "previous_review": "not_run", "target_status": target_status,
                   "source": assets.project_relative(root, task["output_path"]),
                   "target": assets.project_relative(root, target)}
        states.atomic_write_json(receipt_path, receipt)
    source = inside(root, receipt["source"])
    target = inside(root, receipt["target"])
    if source.is_file():
        raw_task = json.loads(paths["task"].read_text(encoding="utf-8"))
        pointers = [paths["task"]] + ([inside(root, raw_task["recovery_manifest"])] if raw_task.get("recovery_manifest") else [])
        assets.archive_asset(root, source, receipt["target_status"], destination=target, user_evidence=reason,
                             source_task=assets.project_relative(root, paths["task"]), reference_paths=pointers)
        raw_task = json.loads(paths["task"].read_text(encoding="utf-8"))
        raw_task["visual_status"] = receipt["target_status"]
        states.atomic_write_json(paths["task"], raw_task)
    if not target.is_file() or states.sha256_file(target) != expected_sha:
        raise TaskSpecError("用户裁决归档后的图片身份不一致。")
    task = client.load_task(paths["task"], enforce_retrieval_freshness=False, allow_archived_output=True, require_archive_target=True)
    states.repair_delivery_path(root, task, output_path=target, reason=reason)
    if states.load_state(paths["state"])["state"] == "GENERATED":
        states.transition_task_state(root, task, "CLOSED", reason=reason, model_review_verdict="not_run",
            user_verdict=effective, user_verdict_evidence=reason, output_path=target,
            current_delivery_state="accepted" if effective == "accepted" else "rejected-not-delivered" if effective == "rejected" else "pending")
    registry = assets.load_registry(root)
    entry = assets.registry_index(registry)[assets.project_relative(root, target)]
    entry["review_verdict"] = "not_run"
    entry["user_verdict"] = effective
    entry["user_evidence"] = reason
    if effective != "accepted":
        entry["dependency_state"] = "stale"
        entry["dependency_stale_reason"] = "用户未接受整页；仅可按反馈范围另行确认复用。"
    events = entry.setdefault("user_feedback_events", [])
    if not any(item["event_id"] == feedback["event_id"] for item in events):
        events.append({"event_id": feedback["event_id"], "receipt": assets.project_relative(root, receipt_path),
                       "verdict": feedback["verdict"], "scope": feedback["scope"], "supersedes": feedback.get("supersedes")})
    assets.save_registry(root, registry)
    receipt["status"] = "applied"
    receipt["kb_outcome_link"] = _link_kb_feedback(feedback, spec=spec, root=root)
    states.atomic_write_json(receipt_path, receipt)
    _record_lesson(root, spec, feedback, effective)
    return states.verify_task_state(root, task)


def apply_feedback(spec_path: Path, feedback_path: Path, root: Path, client) -> dict:
    from 视觉工作流 import read_spec, package_paths

    spec, _ = read_spec(spec_path, root)
    paths = package_paths(spec, root)
    feedback = json.loads(feedback_path.read_text(encoding="utf-8-sig"))
    required = {"schema", "event_id", "task_id", "version", "output_sha256", "verdict", "scope", "evidence"}
    if not isinstance(feedback, dict) or not required.issubset(feedback) or set(feedback) - required - {"supersedes", "lesson"}:
        raise TaskSpecError("用户反馈字段缺失或含未知字段。")
    if feedback["schema"] != "twilight.user-feedback/v1" or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", str(feedback["event_id"])):
        raise TaskSpecError("用户反馈 schema/event_id 无效。")
    if feedback["task_id"] != spec["task_id"] or feedback["version"] != spec["version"]:
        raise TaskSpecError("用户反馈没有绑定当前任务与版本。")
    if not isinstance(feedback["output_sha256"], str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", feedback["output_sha256"]):
        raise TaskSpecError("反馈必须绑定实际输出 SHA-256。")
    scope = feedback["scope"]
    panels = {item["panel_id"] for item in spec["panels"]}
    if not isinstance(scope, list) or not scope or any(not isinstance(item, str) for item in scope) or len(scope) != len(set(scope)):
        raise TaskSpecError("用户反馈 scope 必须是非空、不重复的分镜列表或 [PAGE]。")
    if scope != ["PAGE"] and not set(scope).issubset(panels):
        raise TaskSpecError("用户反馈范围不是当前页面或分镜。")
    verdict = feedback["verdict"]
    if verdict not in {"accepted", "rejected", "mixed"}:
        raise TaskSpecError("用户反馈 verdict 无效。")
    # Accepting a part never silently accepts the entire artifact.
    effective = "mixed" if verdict == "accepted" and scope != ["PAGE"] else verdict
    evidence = feedback["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != {"path", "quote"} or not all(isinstance(evidence.get(k), str) and evidence[k].strip() for k in ("path", "quote")):
        raise TaskSpecError("反馈 evidence 必须包含真实文件 path 与非空 quote。")
    evidence_path = inside(root, evidence["path"])
    if evidence["quote"] not in evidence_path.read_text(encoding="utf-8-sig"):
        raise TaskSpecError("反馈引文不在指定证据文件中。")
    evidence_sha = states.sha256_file(evidence_path)
    receipt_path = paths["task"].parent / f"用户裁决_{feedback['event_id']}.json"
    reference = assets.project_relative(root, receipt_path)
    reason = f"用户裁决 {feedback['event_id']}；范围 {','.join(scope)}；证据 {reference}"
    with states.file_lock(paths["task"].parent / "用户裁决.lock"), states.file_lock(root / "04_制作/协议/视觉生产/用户裁决注册.lock"):
        receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else None
        if receipt is not None:
            if receipt["feedback"] != feedback or receipt["evidence_sha256"] != evidence_sha:
                raise TaskSpecError("同一反馈 event_id 被不同内容或证据重用。")
            if receipt["status"] == "applied":
                # 本地归档已经完成时，重试只补 KB 链路；绝不再次移动资产、
                # 改写裁决或要求用户提交新 event_id。
                current_link = receipt.get("kb_outcome_link")
                if not isinstance(current_link, dict) or current_link.get("status") != "linked":
                    refreshed_link = _link_kb_feedback(feedback, spec=spec, root=root)
                    if refreshed_link != current_link:
                        receipt["kb_outcome_link"] = refreshed_link
                        states.atomic_write_json(receipt_path, receipt)
                _record_lesson(root, spec, feedback, receipt["effective_verdict"])
                return states.load_state(paths["state"])
        else:
            for pending in paths["task"].parent.glob("用户裁决_*.json"):
                if json.loads(pending.read_text(encoding="utf-8")).get("status") == "pending":
                    raise TaskSpecError("已有未完成用户裁决；先重试原反馈，不得用新事件覆盖。")
        if receipt is not None and receipt["previous_review"] == "not_run" or (
            receipt is None and states.load_state(paths["state"])["state"] == "GENERATED"
        ):
            return _close_generated(root, paths, spec, feedback, effective, reason,
                                    receipt, receipt_path, evidence_sha, client)
        if receipt is not None:
            old = inside(root, receipt["source"])
            target = inside(root, receipt["target"])
            if old != target and not old.exists() and target.is_file():
                if states.sha256_file(target) != feedback["output_sha256"].upper():
                    raise TaskSpecError("恢复裁决时目标图片身份不一致。")
                previous_state = states.load_state(paths["state"])
                raw_task = json.loads(paths["task"].read_text(encoding="utf-8"))
                pointers = [paths["task"], inside(root, previous_state["projections"]["review_file"]),
                            inside(root, raw_task["recovery_manifest"])]
                pointers += list(paths["task"].parent.glob("FreshContextReview*图片句柄.json"))
                assets.rewrite_path_references(root, receipt["source"], receipt["target"], paths=pointers)
        task = client.load_task(paths["task"], enforce_retrieval_freshness=False, allow_archived_output=True, require_archive_target=True)
        state = states.load_state(paths["state"]) if receipt else states.verify_task_state(root, task)
        if state["state"] != "CLOSED" or state.get("model_call_in_flight"):
            raise TaskSpecError("用户裁决入口仅处理已关闭且没有在途请求的交付。")
        output = task["output_path"]
        expected_sha = feedback["output_sha256"].upper()
        if states.sha256_file(output) != expected_sha or state["projections"].get("output_sha256") != expected_sha:
            raise TaskSpecError("用户反馈输出身份与当前交付不一致。")
        registry = assets.load_registry(root)
        entry = assets.registry_index(registry).get(assets.project_relative(root, output))
        if entry is None and receipt is not None:
            entry = assets.registry_index(registry).get(receipt["source"])
        if entry is None or entry.get("image_sha256") != expected_sha:
            raise TaskSpecError("用户反馈输出缺少匹配的资产登记。")
        if receipt is None:
            previous_events = entry.get("user_feedback_events", [])
            if previous_events and feedback.get("supersedes") != previous_events[-1]["event_id"]:
                raise TaskSpecError("后续裁决必须通过 supersedes 明确替代上一裁决。")
            if feedback.get("supersedes") and not previous_events:
                raise TaskSpecError("supersedes 指向不存在的上一裁决。")
            if not previous_events and state["user_verdict"] != "not_provided":
                raise TaskSpecError("已有未关联事件的历史裁决，不能自动覆盖。")
            target_status = "user_accepted" if effective == "accepted" else "rejected" if effective == "rejected" else ("ai_accepted" if state["model_review_verdict"] == "passed" else "rejected")
            target = assets.change_status_path(root, output, target_status)
            if target != output and target.exists():
                raise TaskSpecError("用户裁决归档目标已存在，拒绝覆盖。")
            receipt = {"schema": "twilight.user-feedback-receipt/v1", "feedback": feedback,
                       "evidence_sha256": evidence_sha, "status": "pending", "effective_verdict": effective,
                       "previous_review": state["model_review_verdict"], "target_status": target_status,
                       "source": assets.project_relative(root, output), "target": assets.project_relative(root, target)}
            states.atomic_write_json(receipt_path, receipt)
        target = inside(root, receipt["target"])
        review_path = inside(root, state["projections"]["review_file"])
        # Only mutable delivery pointers are rewritten. Historical logs, source
        # approval and the feedback itself remain immutable evidence.
        pointers = [paths["task"], review_path, task["manifest"]]
        pointers += list(paths["task"].parent.glob("FreshContextReview*图片句柄.json"))
        assets.archive_asset(root, output, receipt["target_status"], destination=target,
                             user_evidence=reason, review_file=assets.project_relative(root, review_path),
                             source_task=assets.project_relative(root, paths["task"]), reference_paths=pointers)
        task = client.load_task(paths["task"], enforce_retrieval_freshness=False, allow_archived_output=True, require_archive_target=True)
        states.repair_delivery_path(root, task, output_path=target, reason=reason)
        if receipt["previous_review"] == "passed" and effective == "accepted":
            client.prove_and_apply_generation_dependencies(root, paths["task"], review_path)
        registry = assets.load_registry(root)
        entry = assets.registry_index(registry)[assets.project_relative(root, target)]
        entry["review_verdict"] = receipt["previous_review"]
        entry["user_verdict"] = effective
        entry["user_evidence"] = reason
        if effective != "accepted":
            entry["dependency_state"] = "stale"
            entry["dependency_stale_reason"] = "用户未接受整页；仅可按反馈范围另行确认复用。"
        events = entry.setdefault("user_feedback_events", [])
        if not any(item["event_id"] == feedback["event_id"] for item in events):
            events.append({"event_id": feedback["event_id"], "receipt": reference,
                           "verdict": verdict, "scope": scope, "supersedes": feedback.get("supersedes")})
        assets.save_registry(root, registry)
        state = states.load_state(paths["state"])
        if state["user_verdict"] != effective or state["user_verdict_evidence"] != reason:
            state = states.transition_task_state(root, task, "CLOSED", reason=reason,
                user_verdict=effective, user_verdict_evidence=reason,
                current_delivery_state="accepted" if effective == "accepted" else "rejected-not-delivered" if effective == "rejected" else "pending")
        receipt["status"] = "applied"
        receipt["kb_outcome_link"] = _link_kb_feedback(feedback, spec=spec, root=root)
        states.atomic_write_json(receipt_path, receipt)
        _record_lesson(root, spec, feedback, effective)
        return states.verify_task_state(root, task)
