#!/usr/bin/env python3
"""Regression tests for the three-level visual asset status protocol."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 视觉状态 import (  # noqa: E402
    VisualStatusError,
    archive_asset,
    assert_usable_reference,
    dependency_errors,
    load_registry,
    save_registry,
    sha256_file,
    resolve_project_root,
)
from 依赖健康检查 import inspect_dependencies, refresh_dependency_states  # noqa: E402
from 验证视觉状态 import classify_task_record  # noqa: E402


class VisualStatusProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "OC_Twilight_Observer"
        (self.root / "04_制作/协议/视觉生产").mkdir(parents=True)
        save_registry(
            self.root,
            {
                "schema": "twilight.visual-asset-status/v1",
                "status_dirs": {
                    "rejected": "拒绝",
                    "ai_accepted": "AI同意",
                    "user_accepted": "用户同意",
                },
                "assets": [],
            },
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_archive_reindexes_moved_record_and_rewrites_reference(self) -> None:
        source = self.root / "临时文件/模型原图.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"model-output")
        evidence = self.root / "审核/审核_v001.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("pixel review passed\n", encoding="utf-8")
        reference = self.root / "任务.json"
        reference.write_text(
            json.dumps({"input_images": ["临时文件/模型原图.bin"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        ai_path = self.root / "02_故事/S001/图片/AI同意/S001_v001.bin"

        archive_asset(
            self.root,
            source,
            "ai_accepted",
            destination=ai_path,
            review_file="审核/审核_v001.md",
            dependencies=[evidence],
        )

        registry = load_registry(self.root)
        self.assertEqual([item["path"] for item in registry["assets"]], [
            "02_故事/S001/图片/AI同意/S001_v001.bin"
        ])
        self.assertIn("02_故事/S001/图片/AI同意/S001_v001.bin", reference.read_text(encoding="utf-8"))
        self.assertFalse(source.exists())

    def test_user_acceptance_requires_evidence_and_keeps_dependency_baseline(self) -> None:
        source = self.root / "临时文件/模型原图.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"model-output")
        dependency = self.root / "输入/身份参考.txt"
        dependency.parent.mkdir(parents=True)
        dependency.write_text("identity", encoding="utf-8")
        ai_path = self.root / "03_资产/主图/AI同意/master.bin"
        archive_asset(
            self.root,
            source,
            "ai_accepted",
            destination=ai_path,
            dependencies=[dependency],
        )

        with self.assertRaises(VisualStatusError):
            archive_asset(self.root, ai_path, "user_accepted")

        user_path, _ = archive_asset(
            self.root,
            ai_path,
            "user_accepted",
            user_evidence="用户明确确认记录：测试证据",
            dependencies=[dependency],
        )
        item = load_registry(self.root)["assets"][0]
        self.assertEqual(user_path.as_posix().split("OC_Twilight_Observer/")[-1], item["path"])
        self.assertEqual(item["status"], "user_accepted")
        self.assertEqual(item["dependency_state"], "current")
        self.assertEqual(item["dependencies"][0]["sha256"], sha256_file(dependency))

    def test_user_rejection_preserves_passed_ai_review(self) -> None:
        source = self.root / "临时文件/模型原图.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"model-output")
        ai_path = self.root / "02_故事/S005/图片/AI同意/S005_v001.bin"
        archive_asset(
            self.root,
            source,
            "ai_accepted",
            destination=ai_path,
            review_file="审核/独立像素审核.json",
        )

        rejected_path, _ = archive_asset(
            self.root,
            ai_path,
            "rejected",
            user_evidence="用户明确退回：改动不全",
        )
        item = load_registry(self.root)["assets"][0]
        self.assertEqual(rejected_path.as_posix().split("OC_Twilight_Observer/")[-1], item["path"])
        self.assertEqual(item["status"], "rejected")
        self.assertEqual(item["review_verdict"], "passed")
        self.assertEqual(item["user_verdict"], "rejected")
        self.assertEqual(item["user_evidence"], "用户明确退回：改动不全")

    def test_rejection_repairs_stale_registry_path_by_image_hash(self) -> None:
        source = self.root / "源图/拒绝/模型原图.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"same-image")
        stale = self.root / "源图/AI同意/模型原图.bin"
        registry = load_registry(self.root)
        registry["assets"] = [
            {
                "path": "源图/AI同意/模型原图.bin",
                "status": "ai_accepted",
                "review_verdict": "passed",
                "user_verdict": "pending",
                "image_sha256": sha256_file(source),
            }
        ]
        save_registry(self.root, registry)

        archive_asset(
            self.root,
            source,
            "rejected",
            user_evidence="用户明确退回：测试路径漂移",
            review_file="审核/复核.json",
        )

        item = load_registry(self.root)["assets"][0]
        self.assertEqual(item["path"], "源图/拒绝/模型原图.bin")
        self.assertEqual(item["review_verdict"], "passed")
        self.assertEqual(item["user_verdict"], "rejected")
        self.assertFalse(stale.exists())

    def test_dependency_change_and_rejected_reference_are_blocked(self) -> None:
        rejected = self.root / "03_资产/拒绝/failure.bin"
        rejected.parent.mkdir(parents=True)
        rejected.write_bytes(b"failure")
        dependency = self.root / "输入/identity.txt"
        dependency.parent.mkdir(parents=True)
        dependency.write_text("v1", encoding="utf-8")
        item = {
            "path": "03_资产/用户同意/master.bin",
            "status": "user_accepted",
            "review_verdict": "passed",
            "user_verdict": "accepted",
            "user_evidence": "用户确认",
            "image_sha256": "0" * 64,
            "dependencies": [{"path": "输入/identity.txt", "sha256": sha256_file(dependency)}],
            "dependency_state": "current",
        }
        master = self.root / item["path"]
        master.parent.mkdir(parents=True)
        master.write_bytes(b"master")
        item["image_sha256"] = sha256_file(master)
        registry = load_registry(self.root)
        registry["assets"] = [item]
        save_registry(self.root, registry)

        dependency.write_text("v2", encoding="utf-8")
        self.assertTrue(dependency_errors(self.root, item))
        with self.assertRaises(VisualStatusError):
            assert_usable_reference(self.root, rejected, allow_unclassified=False)

    def test_health_refresh_reports_which_asset_changed_state(self) -> None:
        dependency = self.root / "输入/identity.txt"
        dependency.parent.mkdir(parents=True)
        dependency.write_text("v1", encoding="utf-8")
        item = {
            "path": "03_资产/用户同意/master.bin",
            "status": "user_accepted",
            "dependencies": [{"path": "输入/identity.txt", "sha256": sha256_file(dependency)}],
            "dependency_state": "current",
        }
        dependency.write_text("v2", encoding="utf-8")
        result = inspect_dependencies(self.root, item)
        registry = {"assets": [item]}

        changes = refresh_dependency_states(
            registry,
            [result],
            "2026-08-11T12:00:00+08:00",
        )

        self.assertEqual(
            changes,
            [
                {
                    "path": "03_资产/用户同意/master.bin",
                    "from": "current",
                    "to": "needs_recheck",
                    "issues": result["issues"],
                }
            ],
        )
        self.assertEqual(item["dependency_state"], "needs_recheck")
        self.assertEqual(item["dependency_observed_state"], "needs_recheck")
        self.assertEqual(item["dependency_last_checked_at"], "2026-08-11T12:00:00+08:00")

    def test_only_ready_yes_task_is_current_model_input(self) -> None:
        preflight = self.root / "审核/生成预检_v001.md"
        preflight.parent.mkdir(parents=True)
        source = preflight.parent / "AI-PAI任务_v001.json"
        base = {
            "schema": "twilight.aipai-image-task/v1",
            "preflight_file": "审核/生成预检_v001.md",
            "reference_images": [],
        }

        preflight.write_text(
            "EXECUTION_STATE: CLOSED\nMODEL_CALL_ALLOWED: NO\n",
            encoding="utf-8",
        )
        self.assertEqual(classify_task_record(self.root, source, base), ("historical", None))

        preflight.write_text(
            "EXECUTION_STATE: READY\nMODEL_CALL_ALLOWED: YES\n",
            encoding="utf-8",
        )
        mode, issue = classify_task_record(self.root, source, base)
        self.assertEqual(mode, "invalid")
        self.assertIn("唯一执行状态", issue or "")

    def test_project_root_resolution_is_not_cwd_sensitive(self) -> None:
        marker_root = self.root / "marked-project"
        (marker_root / "04_制作").mkdir(parents=True)
        (marker_root / "AGENTS.md").write_text("# marker\n", encoding="utf-8")
        nested_cwd = marker_root / "04_制作" / "工具"
        nested_cwd.mkdir(parents=True)

        previous = Path.cwd()
        try:
            os.chdir(nested_cwd)
            self.assertEqual(resolve_project_root(Path("..\\..")), marker_root.resolve())
        finally:
            os.chdir(previous)

    def test_invalid_dependency_does_not_leave_partial_move(self) -> None:
        source = self.root / "临时文件/模型原图.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"model-output")
        target = self.root / "03_资产/源图/AI同意/model.bin"

        with self.assertRaises(VisualStatusError):
            archive_asset(
                self.root,
                source,
                "ai_accepted",
                destination=target,
                dependencies=["输入/不存在.txt"],
            )

        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertEqual(load_registry(self.root)["assets"], [])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
