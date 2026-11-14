#!/usr/bin/env python3
"""Regression tests for the canonical visual execution state machine."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

from 视觉执行状态 import (
    ExecutionStateConflict,
    ExecutionStateError,
    assert_model_call_allowed,
    initialize_task_state,
    load_state,
    repair_delivery_path,
    repair_protocol_binding,
    record_task_stage,
    refresh_task_projection,
    scan_current_task_view,
    transition_task_state,
    ready_state_issue,
    repair_budget_binding,
    verify_task_state,
)


class ExecutionStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "OC_Twilight_Observer"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def make_task(self, version: str = "v001") -> dict[str, object]:
        review_dir = self.root / "审核"
        review_dir.mkdir(parents=True, exist_ok=True)
        prompt = review_dir / f"提示词_{version}.txt"
        reference = self.root / "临时文件" / f"参考_{version}.png"
        preflight = review_dir / f"生成预检_{version}.md"
        output = self.root / "临时文件" / f"模型原图_{version}.jpg"
        prompt.write_text("a stable prompt\n", encoding="utf-8")
        reference.parent.mkdir(parents=True, exist_ok=True)
        reference.write_bytes(b"reference")
        preflight.write_text(
            "\n".join(
                [
                    "EXECUTION_STATE: DESIGN",
                    "MODEL_CALL_ALLOWED: NO",
                    "RETRIEVAL_ID: retrieval-test",
                    f"PREFLIGHT_PATH: {preflight.relative_to(self.root).as_posix()}",
                    f"PREFLIGHT_OUTPUT_PATH: {output.relative_to(self.root).as_posix()}",
                    "MAX_GENERATION_ATTEMPTS: 3",
                    "GENERATION_ATTEMPTS_COMPLETED: 0",
                    "LAST_COMPLETED_STAGE: state-initialized",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        return {
            "task_path": review_dir / f"AI-PAI任务_{version}.json",
            "logical_task_id": f"TEST.visual.{version}",
            "prompt_version": version,
            "mode": "generate",
            "model": "gpt-image-2",
            "prompt": prompt,
            "preflight": preflight,
            "output_path": output,
            "references": [reference],
            "retrieval_id": "retrieval-test",
            "require_user_acceptance": True,
            "max_generation_attempts": 3,
            "attempts_completed": 0,
            "ready_stage": f"ready-for-test-{version}",
        }

    def test_ready_requires_explicit_authorization_and_can_be_checked(self) -> None:
        task = self.make_task()
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        state = assert_model_call_allowed(self.root, task)
        self.assertEqual(state["state"], "READY")
        self.assertTrue(state["model_call_allowed"])
        self.assertEqual(state["last_stage"], task["ready_stage"])
        self.assertEqual(load_state(state_path)["revision"], 2)

    def test_budget_extension_expands_canonical_attempt_binding(self) -> None:
        task = self.make_task("v017")
        task.update(
            max_generation_attempts=1,
            logical_request_budget={"max_model_requests": 1},
            budget_extension={
                "previous_maximum": 1,
                "previous_request_count": 1,
                "additional_requests": 1,
                "new_maximum": 2,
                "authorization_evidence": "user approval",
            },
        )
        state_path = initialize_task_state(self.root, task)
        state = load_state(state_path)
        self.assertEqual(state["binding"]["max_generation_attempts"], 2)
        record_task_stage(
            self.root,
            task,
            stage="model-call-started",
            attempts_completed=2,
            action="model-call-started",
            reason="extended budget attempt",
            model_call_in_flight=False,
        )
        self.assertEqual(load_state(state_path)["attempts_completed"], 2)

    def test_budget_binding_repair_only_updates_authorized_ceiling(self) -> None:
        task = self.make_task("v018")
        task.update(
            max_generation_attempts=1,
            logical_request_budget={"max_model_requests": 1},
        )
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="initial approval",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        task.update(
            budget_extension={
                "previous_maximum": 1,
                "previous_request_count": 1,
                "additional_requests": 1,
                "new_maximum": 2,
                "authorization_evidence": "test user approval for one retry",
            },
        )
        repaired = repair_budget_binding(
            self.root,
            task,
            reason="authorized retry ceiling",
        )
        self.assertEqual(repaired["binding"]["max_generation_attempts"], 2)
        self.assertEqual(repaired["events"][-1]["action"], "repair-budget-binding")
        self.assertEqual(load_state(state_path)["binding_sha256"], repaired["binding_sha256"])
        self.assertIn("MAX_GENERATION_ATTEMPTS: 2", task["preflight"].read_text(encoding="utf-8"))

    def test_refresh_preserves_ready_stage_and_records_reason_as_event(self) -> None:
        task = self.make_task("v016")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="operator authorization note",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )

        refreshed = refresh_task_projection(
            self.root,
            task,
            reason="refresh after hash verification",
        )

        self.assertEqual(refreshed["last_stage"], task["ready_stage"])
        self.assertEqual(refreshed["events"][-1]["action"], "refresh-projection")
        self.assertEqual(refreshed["events"][-1]["reason"], "refresh after hash verification")
        self.assertEqual(assert_model_call_allowed(self.root, task)["state"], "READY")
        self.assertEqual(load_state(state_path)["last_stage"], task["ready_stage"])

    def test_historical_task_without_task_spec_keeps_legacy_binding_compatible(self) -> None:
        """旧任务没有 TaskSpec 时仍可建立原有协议绑定，不伪造新字段。"""

        task = self.make_task("v015")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="historical task compatibility",
            authorization_status="confirmed",
            authorization_evidence="legacy task approval",
        )
        state = assert_model_call_allowed(self.root, task)
        self.assertTrue(state["model_call_allowed"])
        self.assertNotIn("task_spec", state["binding"]["protocol_files"])
        self.assertEqual(load_state(state_path)["state"], "READY")

    def test_ready_authorization_expires_after_twenty_four_hours(self) -> None:
        task = self.make_task("v008")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        state = load_state(state_path)
        state["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=25)
        ).isoformat()
        issue = ready_state_issue(self.root, task, state)
        self.assertIn("超过 24 小时", issue or "")

    def test_ready_task_in_temporary_directory_is_rejected(self) -> None:
        task = self.make_task("v009")
        review_dir = self.root / "临时文件" / "历史任务" / "审核"
        review_dir.mkdir(parents=True)
        task["task_path"] = review_dir / "AI-PAI任务_v009.json"
        task["preflight"] = review_dir / "生成预检_v009.md"
        task["preflight"].write_text(
            "EXECUTION_STATE: DESIGN\nMODEL_CALL_ALLOWED: NO\n",
            encoding="utf-8",
        )
        initialize_task_state(self.root, task)
        with self.assertRaisesRegex(ExecutionStateError, "临时或归档目录"):
            transition_task_state(
                self.root,
                task,
                "READY",
                reason="must fail",
                authorization_status="confirmed",
                authorization_evidence="old user approval",
            )

    def test_scan_excludes_backup_and_test_fixture_from_executable_set(self) -> None:
        task = self.make_task("v011")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="fresh current task",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        backup = state_path.with_name("执行状态_v011_旧绑定备份.json")
        backup.write_bytes(state_path.read_bytes())
        fixture = self.root / "04_制作" / "工具" / "测试" / "运行夹具" / "审核" / "执行状态_v011.json"
        fixture.parent.mkdir(parents=True)
        fixture.write_bytes(state_path.read_bytes())

        view = scan_current_task_view(self.root)

        self.assertEqual([item["state_file"] for item in view["executable_tasks"]], ["审核/执行状态_v011.json"])
        excluded = {item["state_file"]: item["reason"] for item in view["excluded"]}
        self.assertIn("备份", excluded["审核/执行状态_v011_旧绑定备份.json"])
        self.assertIn("测试夹具", excluded["04_制作/工具/测试/运行夹具/审核/执行状态_v011.json"])

    def test_scan_keeps_expired_ready_visible_but_not_executable(self) -> None:
        task = self.make_task("v012")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="authorization that will expire",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        state = load_state(state_path)
        scan_time = datetime.now(timezone.utc)
        state["updated_at"] = (scan_time - timedelta(hours=25)).isoformat()
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        view = scan_current_task_view(self.root, now=scan_time)

        self.assertEqual(view["executable_tasks"], [])
        self.assertEqual(len(view["current_tasks"]), 1)
        self.assertFalse(view["current_tasks"][0]["executable"])
        self.assertEqual(view["current_tasks"][0]["next_gate"], "reauthorization-required")
        self.assertIn("超过 24 小时", view["current_tasks"][0]["blocking_reason"])

    def test_scan_returns_only_latest_state_per_task_stream(self) -> None:
        older = self.make_task("v013")
        initialize_task_state(self.root, older)
        newer = self.make_task("v014")
        initialize_task_state(self.root, newer)

        view = scan_current_task_view(self.root)

        self.assertEqual(len(view["current_tasks"]), 1)
        self.assertEqual(view["current_tasks"][0]["prompt_version"], "v014")
        superseded = [item for item in view["excluded"] if item["state_file"] == "审核/执行状态_v013.json"]
        self.assertEqual(len(superseded), 1)
        self.assertIn("取代", superseded[0]["reason"])

    def test_projection_drift_is_quarantined_before_external_call(self) -> None:
        task = self.make_task()
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        preflight = task["preflight"]
        assert isinstance(preflight, Path)
        text = preflight.read_text(encoding="utf-8")
        preflight.write_text(text.replace("MODEL_CALL_ALLOWED: YES", "MODEL_CALL_ALLOWED: NO"), encoding="utf-8")

        with self.assertRaises(ExecutionStateConflict):
            assert_model_call_allowed(self.root, task)

        state = load_state(state_path)
        self.assertEqual(state["state"], "RECONCILIATION_REQUIRED")
        self.assertFalse(state["model_call_allowed"])
        self.assertEqual(state["authorization_status"], "conflicted")
        self.assertTrue(state["conflicts"])

    def test_output_projection_drift_is_quarantined_before_external_call(self) -> None:
        task = self.make_task("v004")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        task["output_path"] = self.root / "临时文件" / "替换输出_v004.jpg"

        with self.assertRaises(ExecutionStateConflict):
            assert_model_call_allowed(self.root, task)

        state = load_state(state_path)
        self.assertEqual(state["state"], "RECONCILIATION_REQUIRED")
        self.assertFalse(state["model_call_allowed"])

    def test_generated_output_hash_drift_is_rejected(self) -> None:
        task = self.make_task("v005")
        state_path = initialize_task_state(self.root, task)
        output = task["output_path"]
        assert isinstance(output, Path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"original-pixels")
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        transition_task_state(
            self.root,
            task,
            "GENERATED",
            reason="test generated output",
            output_path=output,
        )
        output.write_bytes(b"replaced-pixels")
        with self.assertRaisesRegex(ExecutionStateConflict, "模型原图.*已改变"):
            verify_task_state(self.root, task)

    def test_resume_can_adopt_output_written_before_projection_hash(self) -> None:
        """恢复窗口允许先校验完整文件，再由状态机登记其哈希。"""
        task = self.make_task("v007")
        initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        output = task["output_path"]
        assert isinstance(output, Path)
        transition_task_state(
            self.root,
            task,
            "GENERATED",
            reason="URL received before output projection",
            output_path=output,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"validated-later")

        with self.assertRaisesRegex(ExecutionStateConflict, "没有身份哈希"):
            verify_task_state(self.root, task)
        recovered = verify_task_state(
            self.root,
            task,
            allow_unhashed_output=True,
        )
        self.assertEqual(recovered["state"], "GENERATED")

    def test_generated_without_output_is_rejected_outside_recovery(self) -> None:
        task = self.make_task("v008")
        initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        transition_task_state(
            self.root,
            task,
            "GENERATED",
            reason="URL received but local download not started",
            output_path=task["output_path"],
        )
        with self.assertRaisesRegex(ExecutionStateConflict, "模型原图.*不存在"):
            verify_task_state(self.root, task)
        self.assertEqual(
            verify_task_state(self.root, task, allow_unhashed_output=True)["state"],
            "GENERATED",
        )

    def test_existing_state_does_not_get_overwritten_or_projection_rewritten(self) -> None:
        task = self.make_task()
        initialize_task_state(self.root, task)
        preflight = task["preflight"]
        assert isinstance(preflight, Path)
        preflight.write_text(preflight.read_text(encoding="utf-8") + "MANUAL_MARKER\n", encoding="utf-8")

        with self.assertRaises(Exception):
            initialize_task_state(self.root, task)
        self.assertIn("MANUAL_MARKER", preflight.read_text(encoding="utf-8"))

    def test_in_flight_model_call_cannot_be_reused_after_process_interruption(self) -> None:
        task = self.make_task("v003")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        record_task_stage(
            self.root,
            task,
            stage="model-call-started",
            attempts_completed=1,
            action="model-call-started",
            reason="simulate process interruption during external call",
            model_call_in_flight=True,
        )

        state = load_state(state_path)
        self.assertTrue(state["model_call_in_flight"])
        self.assertFalse(state["model_call_allowed"])
        with self.assertRaisesRegex(ExecutionStateError, "模型调用被状态机拒绝"):
            assert_model_call_allowed(self.root, task)

    def test_authorization_cannot_clear_in_flight_lock(self) -> None:
        task = self.make_task("v005")
        state_path = initialize_task_state(self.root, task)
        transition_task_state(
            self.root,
            task,
            "READY",
            reason="test authorization",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
        )
        record_task_stage(
            self.root,
            task,
            stage="model-call-started",
            attempts_completed=1,
            action="model-call-started",
            reason="simulate process interruption before response",
            model_call_in_flight=True,
        )

        with self.assertRaisesRegex(ExecutionStateConflict, "MODEL_CALL_IN_FLIGHT=YES"):
            transition_task_state(
                self.root,
                task,
                "READY",
                reason="unsafe retry authorization",
                authorization_status="confirmed",
                authorization_evidence="second authorization must be rejected",
            )

        state = load_state(state_path)
        self.assertEqual(state["state"], "READY")
        self.assertTrue(state["model_call_in_flight"])
        self.assertFalse(state["model_call_allowed"])

    def test_historical_conflict_preserves_verdicts_but_never_allows_call(self) -> None:
        task = self.make_task("v002")
        state_path = initialize_task_state(
            self.root,
            task,
            initial_state="RECONCILIATION_REQUIRED",
            base_state="CLOSED",
            authorization_status="conflicted",
            model_review_verdict="passed",
            user_verdict="rejected",
            user_verdict_evidence="user rejected the rear view",
            current_delivery_state="rejected-not-delivered",
            conflicts=["historical projection conflict"],
        )
        state = load_state(state_path)
        self.assertEqual(state["base_state"], "CLOSED")
        self.assertEqual(state["model_review_verdict"], "passed")
        self.assertEqual(state["user_verdict"], "rejected")
        self.assertFalse(state["model_call_allowed"])

    def test_protocol_binding_repair_preserves_completed_state(self) -> None:
        task = self.make_task("v006")
        state_path = initialize_task_state(
            self.root,
            task,
            initial_state="CLOSED",
            base_state="CLOSED",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
            model_review_verdict="passed",
        )
        prompt_package = self.root / "审核" / "PromptPackage_v006.json"
        memory_application = self.root / "审核" / "MemoryApplication_v006.json"
        prompt_package.write_text("{}\n", encoding="utf-8")
        memory_application.write_text("{}\n", encoding="utf-8")
        task["prompt_package"] = prompt_package
        task["memory_application"] = memory_application

        state = repair_protocol_binding(
            self.root,
            task,
            reason="protocol artifacts were created after initial state projection",
        )

        self.assertEqual(state["state"], "CLOSED")
        self.assertEqual(state["model_review_verdict"], "passed")
        self.assertIsNotNone(state["binding"]["protocol_files"]["prompt_package"])
        self.assertIsNotNone(state["binding"]["protocol_files"]["memory_application"])
        self.assertEqual(load_state(state_path)["state"], "CLOSED")

    def test_delivery_path_repair_preserves_completed_state(self) -> None:
        task = self.make_task("v007")
        state_path = initialize_task_state(
            self.root,
            task,
            initial_state="CLOSED",
            base_state="CLOSED",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
            model_review_verdict="passed",
        )
        moved_output = self.root / "拒绝" / "模型原图_v007.jpg"
        moved_output.parent.mkdir(parents=True, exist_ok=True)
        moved_output.write_bytes(b"rejected output")
        task["output_path"] = moved_output
        task["output"] = moved_output
        task["archive_output"] = moved_output

        state = repair_delivery_path(
            self.root,
            task,
            output_path=moved_output,
            reason="user rejected the delivered image",
        )

        self.assertEqual(state["state"], "CLOSED")
        self.assertEqual(state["projections"]["output_path"], "拒绝/模型原图_v007.jpg")
        self.assertEqual(load_state(state_path)["projections"]["output_path"], "拒绝/模型原图_v007.jpg")

    def test_user_verdict_evidence_is_projected_from_canonical_state(self) -> None:
        task = self.make_task("v010")
        initialize_task_state(
            self.root,
            task,
            initial_state="CLOSED",
            base_state="CLOSED",
            authorization_status="confirmed",
            authorization_evidence="test user approval",
            model_review_verdict="passed",
        )
        transition_task_state(
            self.root,
            task,
            "CLOSED",
            reason="user rejected the image",
            user_verdict="rejected",
            user_verdict_evidence="用户明确退回：分镜语义不成立",
            current_delivery_state="rejected-not-delivered",
        )

        preflight = task["preflight"]
        assert isinstance(preflight, Path)
        projection = preflight.read_text(encoding="utf-8")
        self.assertIn(
            "USER_VERDICT_EVIDENCE: 用户明确退回：分镜语义不成立",
            projection,
        )


if __name__ == "__main__":
    raise SystemExit(unittest.main())
