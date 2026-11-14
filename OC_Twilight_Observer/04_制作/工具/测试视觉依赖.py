#!/usr/bin/env python3
"""Regression tests for deterministic visual dependency proofs."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path


TOOL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_DIR.parents[1]

from 视觉依赖 import (  # noqa: E402
    DependencyProof,
    DependencyProofError,
    apply_dependency_proof,
    prove_generation_dependencies,
    validate_staged_reference,
)
from 视觉状态 import load_registry, save_registry, sha256_file  # noqa: E402


def write_json(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )


class VisualDependencyProofTests(unittest.TestCase):
    @unittest.skip("已由临时目录夹具测试替代，避免依赖实时 v075 磁盘文件")
    def test_real_v075_proof_tracks_ten_checks_and_excludes_failed_carrier(self) -> None:
        base = (
            PROJECT_ROOT
            / "03_资产/物件/角色固定/未央/PROP-WY-BAG-001_未央单肩校园书包/审核"
        )
        proof = prove_generation_dependencies(
            PROJECT_ROOT,
            base / "AI-PAI任务_铰链终态证明_v075.json",
            base / "FreshContextReview_铰链终态证明_v075.json",
        )
        paths = {item["path"] for item in proof.dependencies}
        self.assertEqual(proof.review_check_total, 10)
        self.assertIn("临时文件/几何控制/PROP-WY-BAG-001_铰链终态证明板_v075.png", paths)
        self.assertFalse(any("关系状态引导板_v074" in path for path in paths))
        self.assertFalse(any("组件拓扑几何引导板_v073" in path for path in paths))

    @unittest.skip("已由临时目录夹具测试替代，避免依赖实时 S005 磁盘文件")
    def test_real_s005_proof_counts_twelve_checks_once(self) -> None:
        base = PROJECT_ROOT / "02_故事/S005_一起出门/审核"
        proof = prove_generation_dependencies(
            PROJECT_ROOT,
            base / "AI-PAI任务_最终四格_v001.json",
            base / "FreshContextReview_最终四格_v001.json",
        )
        paths = {item["path"] for item in proof.dependencies}
        self.assertEqual(proof.review_check_total, 12)
        self.assertEqual(len(proof.dependencies), len(paths))
        self.assertIn(
            "02_故事/S005_一起出门/参考图/输入参考板/"
            "S005_最终四格输入参考板_v002.manifest.json",
            paths,
        )
        self.assertFalse(any("关系状态引导板_v074" in path for path in paths))

    def _make_proof_fixture(
        self,
        root: Path,
        check_total: int,
        *,
        staged_reference: bool,
        prompt_only: bool = False,
        quality_bar: str | None = None,
        soft_failure: bool = False,
    ) -> tuple[Path, Path, Path | None]:
        """Build a self-contained proof fixture instead of reading live story files."""

        task_id = f"fixture.proof.v{check_total:03d}"
        story_root = root / "fixture" / task_id
        review_root = story_root / "review"
        output = story_root / "images" / "AI同意" / "fixture-output.png"
        prompt = story_root / "prompt" / "prompt_v001.txt"
        function_card = review_root / "function-card_v001.json"
        package = review_root / "PromptPackage_v001.json"
        memory = review_root / "MemoryApplication_v001.json"
        receipt = review_root / "RetrievalReceipt_v001.json"
        preflight = review_root / "preflight.md"
        task = review_root / "AI-PAI任务_fixture.json"
        review = review_root / "FreshContextReview_fixture.json"
        reference = (
            root / "temporary" / "input-board.png"
            if staged_reference
            else root / "assets" / "AI同意" / "reference.png"
        )
        reference_source = root / "assets" / "AI同意" / "reference-source.png"
        fixed_asset = root / "assets" / "AI同意" / "fixed-asset.png"
        failed_carrier = root / "temporary" / "failed-carrier.png"
        for path, content in (
            (output, b"fixture-output"),
            (prompt, b"fixture prompt\n"),
            (reference, b"fixture-reference"),
            (reference_source, b"fixture-reference-source"),
            (fixed_asset, b"fixture-fixed-asset"),
            (failed_carrier, b"fixture-failed-carrier"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        relative = lambda path: path.relative_to(root).as_posix()
        artifact = lambda path, role=None: {
            "path": relative(path),
            "sha256": sha256_file(path),
            **({"role": role} if role is not None else {}),
        }
        anchors = ["FIXTURE-PROOF", "geometry-proof"]
        retrieval_id = f"fixture-proof-{check_total}"
        checks = [
            {
                "id": f"CHK-{index:03d}",
                "question": f"Check {index} satisfies the fixed structure requirement?",
                "pass_condition": "The structure is visible and unique in the model original.",
                "function_requirement_ids": ["FUNC-001"],
                "evidence_source": "model-original-pixels",
                "severity": "soft" if soft_failure and index == check_total else "hard",
            }
            for index in range(1, check_total + 1)
        ]
        prompt_record = artifact(prompt, "prompt")
        reference_record = artifact(reference, "geometry-guide")
        carrier_artifacts = [prompt_record] if prompt_only else [prompt_record, reference_record]
        carrier = {
            "type": "prompt" if prompt_only else "geometry",
            "artifacts": carrier_artifacts,
            "fingerprint": "C" * 64,
        }
        write_json(
            receipt,
            {
                "schema": "personal-kb.retrieval-receipt/v1",
                "retrieval_id": retrieval_id,
                "query": "fixture proof dependency regression",
                "repo": "oc",
                "branch": "test",
                "scope_anchors": anchors,
                "hits": [],
                "created_at": "2026-01-01T00:00:00+00:00",
            },
        )
        write_json(
            function_card,
            {"fixed_assets": [] if prompt_only else [artifact(fixed_asset, "fixed-asset")]},
        )
        package_value = {
            "schema": "twilight.visual-prompt-package/v1",
            "task_id": task_id,
            "prompt_version": "v001",
            "scope_fingerprint": "B" * 64,
            "scope_anchors": anchors,
            "approved_function_card": artifact(function_card),
            "reference_roles": [] if prompt_only else [
                reference_record | {"image_id": "Image 1", "approved": True, "prohibited_inheritance": []}
            ],
            "design_spec": {"deliverable": "fixture"},
            "image_prompt": prompt.read_text(encoding="utf-8"),
            "image_prompt_sha256": sha256_file(prompt),
            "high_risk_boundaries": ["Keep the fixture geometry."],
            "execution_carrier": "prompt" if prompt_only else "geometry",
            "carrier_artifacts": carrier_artifacts,
            "binary_checks": checks,
            "uncertainties": [],
        }
        if quality_bar is not None:
            package_value["quality_bar"] = quality_bar
        write_json(package, package_value)
        write_json(
            memory,
            {
                "schema": "twilight.visual-memory-application/v1",
                "task_id": task_id,
                "prompt_version": "v001",
                "retrieval_receipt": artifact(receipt) | {"retrieval_id": retrieval_id},
                "current_scope": {"anchors": anchors, "fingerprint": "B" * 64, "verified_at": "2026-01-01T00:00:00+00:00"},
                "applications": [
                    {
                        "entry_id": "fixture.failed-carrier",
                        "adoption": "not-used",
                        "hit_status": "not-applicable",
                        "reason": "historical failed carrier is excluded from current proof",
                        "before_artifact": artifact(failed_carrier, "failed-carrier"),
                    }
                ],
                "pre_generation_assertions": [],
                "route_gate": {
                    "failure_family": "fixture",
                    "consecutive_failures": 0,
                    "previous_version": None,
                    "current_version": "v001",
                    "prompt_only_allowed": True,
                    "previous_carrier": None,
                    "current_carrier": carrier,
                    "carrier_changed": True,
                },
            },
        )
        if staged_reference and not prompt_only:
            write_json(
                reference.with_suffix(".manifest.json"),
                {
                    "output": relative(reference),
                    "output_sha256": sha256_file(reference),
                    "sources": [artifact(reference_source)],
                },
            )
        preflight.write_text(
            "EXECUTION_STATE: CLOSED\nMODEL_CALL_ALLOWED: NO\n"
            f"PREFLIGHT_OUTPUT_PATH: {relative(output)}\n",
            encoding="utf-8",
        )
        write_json(
            task,
            {
                "schema": "twilight.aipai-image-task/v1",
                "logical_task_id": task_id,
                "prompt_version": "v001",
                "prompt_file": relative(prompt),
                "prompt_sha256": sha256_file(prompt),
                "preflight_file": relative(preflight),
                "output": relative(output),
                "reference_images": [] if prompt_only else [relative(reference)],
                "reference_sha256": [] if prompt_only else [sha256_file(reference)],
                "retrieval_id": retrieval_id,
                "current_scope_anchors": anchors,
                "retrieval_receipt_file": relative(receipt),
                "retrieval_receipt_sha256": sha256_file(receipt),
                "approved_function_card_file": relative(function_card),
                "approved_function_card_sha256": sha256_file(function_card),
                "prompt_package_file": relative(package),
                "prompt_package_sha256": sha256_file(package),
                "memory_application_file": relative(memory),
                "memory_application_sha256": sha256_file(memory),
            },
        )
        save_registry(
            root,
            {
                "schema": "twilight.visual-asset-status/v1",
                "assets": [
                    {
                        "path": relative(path),
                        "status": "ai_accepted",
                        "review_verdict": "passed",
                        "user_verdict": "pending",
                        "image_sha256": sha256_file(path),
                        "dependencies": [],
                        "dependency_state": "current",
                    }
                    for path in (
                        (output, fixed_asset)
                        if prompt_only
                        else (output, reference_source if staged_reference else reference, fixed_asset)
                    )
                ],
            },
        )
        write_json(
            review,
            {
                "schema": "twilight.fresh-context-visual-review/v1",
                "fresh_context": True,
                "prompt_visible": False,
                "original_image": artifact(output, "model-original"),
                "approved_function_card": artifact(function_card, "approved-function-card"),
                "results": [
                    {
                        "check_id": item["id"],
                        "result": "fail" if soft_failure and item is checks[-1] else "pass",
                        "visible_evidence": (
                            "A small detail differs while the fixture remains usable."
                            if soft_failure and item is checks[-1]
                            else "Visible in model original."
                        ),
                    }
                    for item in checks
                ],
                "verdict": "blocked" if quality_bar == "strict" and soft_failure else "passed",
            },
        )
        task_value = json.loads(task.read_text(encoding="utf-8"))
        if quality_bar is not None:
            review_value = json.loads(review.read_text(encoding="utf-8"))
            review_value["quality_bar"] = quality_bar
            write_json(review, review_value)
            task_value["quality_bar"] = quality_bar
            write_json(task, task_value)
        return task, review, None if prompt_only else reference

    def test_prompt_only_proof_allows_no_reference_or_fixed_asset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            task, review, reference = self._make_proof_fixture(
                root,
                4,
                staged_reference=False,
                prompt_only=True,
            )
            self.assertIsNone(reference)
            proof = prove_generation_dependencies(root, task, review)
            paths = {item["path"] for item in proof.dependencies}
            self.assertIn("fixture/fixture.proof.v004/prompt/prompt_v001.txt", paths)
            self.assertNotIn("assets/AI同意/fixed-asset.png", paths)

    def test_fixture_v075_proof_tracks_ten_checks_and_excludes_failed_carrier(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            task, review, _reference = self._make_proof_fixture(root, 10, staged_reference=False)
            proof = prove_generation_dependencies(root, task, review)
            paths = {item["path"] for item in proof.dependencies}
            self.assertEqual(proof.review_check_total, 10)
            self.assertIn("assets/AI同意/fixed-asset.png", paths)
            self.assertNotIn("temporary/failed-carrier.png", paths)

    def test_fixture_s005_proof_counts_twelve_checks_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            task, review, reference = self._make_proof_fixture(root, 12, staged_reference=True)
            proof = prove_generation_dependencies(root, task, review, require_current_manifest_sources=True)
            paths = {item["path"] for item in proof.dependencies}
            self.assertEqual(proof.review_check_total, 12)
            self.assertEqual(len(proof.dependencies), len(paths))
            self.assertIn(reference.with_suffix(".manifest.json").relative_to(root).as_posix(), paths)

    def test_overall_usable_proof_allows_soft_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            task, review, _reference = self._make_proof_fixture(
                root,
                2,
                staged_reference=False,
                quality_bar="overall-usable",
                soft_failure=True,
            )
            proof = prove_generation_dependencies(root, task, review)
            self.assertEqual(proof.review_check_total, 2)

            review_value = json.loads(review.read_text(encoding="utf-8"))
            self.assertEqual(review_value["verdict"], "passed")
            self.assertEqual(review_value["results"][-1]["result"], "fail")

    def test_strict_proof_rejects_the_same_soft_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            task, review, _reference = self._make_proof_fixture(
                root,
                2,
                staged_reference=False,
                quality_bar="strict",
                soft_failure=True,
            )
            with self.assertRaisesRegex(DependencyProofError, "FreshContextReview=passed"):
                prove_generation_dependencies(root, task, review)

    def test_staged_reference_requires_current_manifest_sources_in_production(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            registry_dir = root / "04_制作/协议/视觉生产"
            registry_dir.mkdir(parents=True)
            source = root / "03_资产/主图/AI同意/source.png"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"accepted-source")
            board = root / "临时文件/board.png"
            board.parent.mkdir(parents=True)
            board.write_bytes(b"staged-board")
            write_json(
                board.with_suffix(".manifest.json"),
                {
                    "output": "临时文件/board.png",
                    "output_sha256": sha256_file(board),
                    "sources": [
                        {
                            "path": "03_资产/主图/AI同意/source.png",
                            "sha256": sha256_file(source),
                        }
                    ],
                },
            )
            save_registry(
                root,
                {
                    "schema": "twilight.visual-asset-status/v1",
                    "assets": [
                        {
                            "path": "03_资产/主图/AI同意/source.png",
                            "status": "ai_accepted",
                            "review_verdict": "passed",
                            "user_verdict": "pending",
                            "image_sha256": sha256_file(source),
                            "dependencies": [],
                            "dependency_state": "unknown",
                        }
                    ],
                },
            )
            with self.assertRaisesRegex(DependencyProofError, "不是 current"):
                validate_staged_reference(root, board, require_current_sources=True)
            registry = load_registry(root)
            registry["assets"][0]["dependency_state"] = "current"
            save_registry(root, registry)
            validate_staged_reference(root, board, require_current_sources=True)

    def test_apply_proof_sets_current_without_changing_user_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "OC_Twilight_Observer"
            (root / "04_制作/协议/视觉生产").mkdir(parents=True)
            output = root / "02_故事/S001/图片/AI同意/output.png"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"output")
            task = root / "02_故事/S001/审核/AI-PAI任务_v001.json"
            review = root / "02_故事/S001/审核/FreshContextReview_v001.json"
            dependency = root / "输入/source.txt"
            for path, content in ((task, b"{}"), (review, b"{}"), (dependency, b"source")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            save_registry(
                root,
                {
                    "schema": "twilight.visual-asset-status/v1",
                    "assets": [
                        {
                            "path": "02_故事/S001/图片/AI同意/output.png",
                            "status": "ai_accepted",
                            "review_verdict": "passed",
                            "user_verdict": "pending",
                            "image_sha256": sha256_file(output),
                            "dependencies": [],
                            "dependency_state": "unknown",
                        }
                    ],
                },
            )
            proof = DependencyProof(
                output_path=output,
                output_sha256=sha256_file(output),
                task_path=task,
                review_path=review,
                dependencies=(
                    {"path": "输入/source.txt", "sha256": sha256_file(dependency)},
                ),
                input_manifests=(),
                review_check_total=1,
            )
            item = apply_dependency_proof(root, proof)
            self.assertEqual(item["dependency_state"], "current")
            self.assertEqual(item["user_verdict"], "pending")


if __name__ == "__main__":
    raise SystemExit(unittest.main())
