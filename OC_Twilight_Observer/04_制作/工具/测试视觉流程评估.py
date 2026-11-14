from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from 视觉流程评估 import (
    classify_failure,
    classify_task_type,
    classify_user_return,
    discover_state_paths,
    evaluate,
    summarize_task,
)


class VisualProcessEvaluationTests(unittest.TestCase):
    def test_transport_failure_is_api_failure(self) -> None:
        result = classify_failure(
            {"state": "DESIGN", "conflicts": []},
            [{"http_response_received": True, "status_code": 500, "outcome": "http-error"}],
        )
        self.assertEqual(result, {"family": "API", "reason": "请求审计中有 1 条传输或协议失败事件。"})

    def test_hard_pixel_failure_is_model_failure(self) -> None:
        result = classify_failure(
            {"state": "REVIEWED", "conflicts": []},
            [],
            {
                "verdict": "blocked",
                "results": [{"check_id": "CHK-TEXT-01", "result": "fail"}],
            },
        )
        self.assertEqual(result["family"], "MODEL")
        self.assertIn("CHK-TEXT-01", result["reason"])

    def test_overall_usable_soft_failure_is_reported_without_failure_attribution(self) -> None:
        task = {
            "quality_bar": "overall-usable",
            "workflow_id": "new-canvas",
            "prompt_package": {
                "quality_bar": "overall-usable",
                "binary_checks": [
                    {"id": "CHK-CORE", "severity": "hard"},
                    {"id": "CHK-DETAIL", "severity": "soft"},
                ],
            },
        }
        review = {
            "verdict": "passed",
            "results": [
                {"check_id": "CHK-CORE", "result": "pass"},
                {"check_id": "CHK-DETAIL", "result": "fail"},
            ],
        }
        self.assertIsNone(classify_failure({"state": "REVIEWED", "conflicts": []}, review=review, task=task))

    def test_strict_promotes_same_soft_failure_to_model_failure(self) -> None:
        task = {
            "quality_bar": "strict",
            "workflow_id": "new-canvas",
            "prompt_package": {
                "quality_bar": "strict",
                "binary_checks": [
                    {"id": "CHK-CORE", "severity": "hard"},
                    {"id": "CHK-DETAIL", "severity": "soft"},
                ],
            },
        }
        review = {
            "verdict": "blocked",
            "results": [
                {"check_id": "CHK-CORE", "result": "pass"},
                {"check_id": "CHK-DETAIL", "result": "fail"},
            ],
        }
        result = classify_failure({"state": "REVIEWED", "conflicts": []}, review=review, task=task)
        self.assertEqual(result["family"], "MODEL")
        self.assertIn("CHK-DETAIL", result["reason"])

    def test_user_rejection_of_changed_goal_is_requirement_failure(self) -> None:
        result = classify_failure(
            {
                "state": "CLOSED",
                "conflicts": [],
                "user_verdict": "rejected",
                "user_verdict_evidence": "改动不全，不符合新的方案",
            }
        )
        self.assertEqual(result["family"], "REQ")

    def test_user_return_layer_and_task_type_are_explicit(self) -> None:
        returned = classify_user_return(
            {
                "user_verdict": "rejected",
                "user_verdict_evidence": "回忆人物没有和现实人物对应上，气泡指向也错了",
            }
        )
        self.assertEqual(returned["layer"], "REF")
        self.assertEqual(returned["category"], "identity")
        self.assertEqual(
            classify_task_type({"design_spec": {"deliverable": "one complete 2x2 comic page"}}),
            "comic-page",
        )

    def test_state_conflict_is_review_failure(self) -> None:
        result = classify_failure(
            {"state": "RECONCILIATION_REQUIRED", "conflicts": ["projection drift"]}
        )
        self.assertEqual(result["family"], "REVIEW")

    def test_missing_review_evidence_cannot_be_counted_as_pixel_pass(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            audit_dir = root / "logs"
            audit_dir.mkdir()
            (audit_dir / "recovery_请求审计.jsonl").write_text(
                json.dumps({"http_response_received": True, "outcome": "result-url-received"}) + "\n",
                encoding="utf-8",
            )
            (root / "task.json").write_text(
                json.dumps({"recovery_manifest": "logs/recovery.json"}),
                encoding="utf-8",
            )
            (audit_dir / "recovery.json").write_text("{}", encoding="utf-8")
            (root / "output.png").write_bytes(b"model-output")
            state_path = root / "审核" / "执行状态_v001.json"
            state_path.parent.mkdir()
            state_path.write_text(
                json.dumps(
                    {
                        "state": "CLOSED",
                        "model_review_verdict": "passed",
                        "user_verdict": "not_provided",
                        "binding": {"logical_task_id": "task.v001", "prompt_version": "v001"},
                        "projections": {
                            "task_file": "task.json",
                            "output_path": "output.png",
                            "review_file": "missing-review.json",
                        },
                    }
                ),
                encoding="utf-8",
            )
            result = summarize_task(root, state_path)
            self.assertFalse(result["pixel_review_passed"])
            self.assertEqual(result["failure_attribution"]["family"], "REVIEW")
            self.assertIn("review-file-not-found", result["evidence_issues"])

    def test_history_switch_and_path_anomaly_are_visible(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            states = []
            for version in ("001", "002"):
                path = root / f"执行状态_v{version}.json"
                path.write_text(
                    json.dumps(
                        {
                            "state": "DESIGN",
                            "model_review_verdict": "not_run",
                            "user_verdict": "not_provided",
                            "binding": {"logical_task_id": "same-task.v{0}".format(version)},
                            "projections": {"task_file": "../outside-task.json"},
                        }
                    ),
                    encoding="utf-8",
                )
                states.append(path)
            self.assertEqual(len(discover_state_paths(root, [], False)), 1)
            self.assertEqual(len(discover_state_paths(root, [], True)), 2)
            report = evaluate(root, states[:1])
            self.assertEqual(report["summary"]["failure_counts"]["REVIEW"], 1)
            self.assertEqual(report["tasks"][0]["evidence_issues"], ["task-file-missing-or-outside-project"])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
