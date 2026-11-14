#!/usr/bin/env python3
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import kb_outcome_event


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _receipt(*, retrieval_id: str = "retrieval-1", entry_id: str = "entry-1") -> dict[str, Any]:
    return {
        "schema": "personal-kb.retrieval-receipt/v1",
        "retrieval_id": retrieval_id,
        "query": "demo query for alpha component",
        "repo": "demo",
        "branch": "main",
        "scope_anchors": ["component:alpha"],
        "hits": [
            {
                "entry_id": entry_id,
                "record_rev": "rev-1",
                "freshness_state": "fresh",
            }
        ],
        "created_at": "2026-08-03T20:00:00+08:00",
    }


def _event_kwargs() -> dict[str, Any]:
    return {
        "event_id": "outcome-1",
        "retrieval_id": "retrieval-1",
        "entry_id": "entry-1",
        "application_target": "artifact.json#/memory_application/0",
        "expected_effect": "prevent recurrence",
        "actual_result": "acceptance passed",
        "recurrence": "not_observed",
        "user_verdict": "accepted",
        "evidence_paths": ["reports/check.json"],
    }


def test_outcome_event_requires_persisted_retrieval_and_hit() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        try:
            kb_outcome_event.append_outcome_event(**_event_kwargs(), base_dir=base_dir)
        except ValueError as exc:
            assert "no persisted receipt" in str(exc)
        else:
            raise AssertionError("missing retrieval receipt was accepted")

        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        invalid = _event_kwargs()
        invalid["entry_id"] = "entry-missing"
        try:
            kb_outcome_event.append_outcome_event(**invalid, base_dir=base_dir)
        except ValueError as exc:
            assert "exactly once" in str(exc)
        else:
            raise AssertionError("entry outside the retrieval receipt was accepted")


def test_outcome_event_is_strict_and_idempotent() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        first = kb_outcome_event.append_outcome_event(
            **_event_kwargs(),
            base_dir=base_dir,
            created_at="2026-08-03T20:05:00+08:00",
        )
        retried = kb_outcome_event.append_outcome_event(
            **_event_kwargs(),
            base_dir=base_dir,
            created_at="2026-08-03T20:06:00+08:00",
        )

        assert retried == first
        assert _read_jsonl(kb_outcome_event.outcome_events_path(base_dir)) == [first]
        assert first == {
            "schema": "personal-kb.outcome-event/v1",
            "event_id": "outcome-1",
            "retrieval_id": "retrieval-1",
            "entry_id": "entry-1",
            "repo": "demo",
            "branch": "main",
            "record_rev": "rev-1",
            "application_target": "artifact.json#/memory_application/0",
            "expected_effect": "prevent recurrence",
            "actual_result": "acceptance passed",
            "recurrence": "not_observed",
            "user_verdict": "accepted",
            "evidence_paths": ["reports/check.json"],
            "created_at": "2026-08-03T20:05:00+08:00",
            "outcome": "unknown",
        }

        conflicting = _event_kwargs()
        conflicting["actual_result"] = "acceptance failed"
        try:
            kb_outcome_event.append_outcome_event(
                **conflicting,
                base_dir=base_dir,
            )
        except kb_outcome_event.IdempotencyConflictError:
            pass
        else:
            raise AssertionError("conflicting event_id was accepted")


def test_outcome_event_rejects_noncanonical_receipt_and_empty_fields() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        invalid_receipt = _receipt()
        invalid_receipt["query_groups"] = []
        _write_jsonl(
            kb_outcome_event.retrieval_receipts_path(base_dir),
            [invalid_receipt],
        )
        try:
            kb_outcome_event.append_outcome_event(**_event_kwargs(), base_dir=base_dir)
        except ValueError as exc:
            assert "does not match" in str(exc)
        else:
            raise AssertionError("noncanonical receipt was accepted")

        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        for field in (
            "application_target",
            "expected_effect",
            "actual_result",
            "recurrence",
            "user_verdict",
        ):
            invalid = _event_kwargs()
            invalid[field] = ""
            try:
                kb_outcome_event.append_outcome_event(**invalid, base_dir=base_dir)
            except ValueError:
                continue
            raise AssertionError(f"empty {field} was accepted")

        invalid = _event_kwargs()
        invalid["evidence_paths"] = []
        try:
            kb_outcome_event.append_outcome_event(**invalid, base_dir=base_dir)
        except ValueError:
            pass
        else:
            raise AssertionError("empty evidence_paths was accepted")

        for field, invalid_value in (
            ("recurrence", "maybe"),
            ("user_verdict", "looks-good"),
        ):
            invalid = _event_kwargs()
            invalid[field] = invalid_value
            try:
                kb_outcome_event.append_outcome_event(**invalid, base_dir=base_dir)
            except ValueError:
                pass
            else:
                raise AssertionError(f"invalid {field} choice was accepted")


def test_outcome_feedback_summarizes_verified_events() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        kb_outcome_event.append_outcome_event(
            **_event_kwargs(),
            base_dir=base_dir,
            created_at="2026-08-03T20:05:00+08:00",
        )
        second = _event_kwargs()
        second.update(
            {
                "event_id": "outcome-2",
                "actual_result": "the failure recurred after review",
                "recurrence": "observed",
                "user_verdict": "rejected",
                "created_at": "2026-08-03T21:00:00+08:00",
            }
        )
        kb_outcome_event.append_outcome_event(**second, base_dir=base_dir)

        feedback = kb_outcome_event.outcome_feedback_for_entries(
            {
                ("demo", "main", "entry-1"),
                ("other", "main", "entry-1"),
                ("demo", "main", "missing-entry"),
            },
            base_dir=base_dir,
        )

        assert set(feedback) == {("demo", "main", "entry-1")}
        summary = feedback[("demo", "main", "entry-1")]
        assert summary["event_count"] == 2
        assert summary["accepted_count"] == 1
        assert summary["rejected_count"] == 1
        assert summary["recurrence_observed_count"] == 1
        assert summary["recurrence_not_observed_count"] == 1
        assert summary["last_event"]["event_id"] == "outcome-2"


def test_outcome_event_records_hard_error_delta_and_unknown_baseline() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        improved = kb_outcome_event.append_outcome_event(
            **_event_kwargs(),
            hard_errors_before=4,
            hard_errors_after=1,
            failure_family="hinge-topology",
            base_dir=base_dir,
        )
        assert improved["outcome"] == "improved"
        assert improved["hard_error_delta"] == -3
        assert improved["failure_family"] == "hinge-topology"

        missing_baseline = _event_kwargs()
        missing_baseline["event_id"] = "outcome-unknown"
        missing_baseline["hard_errors_after"] = 0
        unknown = kb_outcome_event.append_outcome_event(
            **missing_baseline,
            base_dir=base_dir,
        )
        assert unknown["outcome"] == "unknown"
        assert "hard_errors_before" not in unknown

        invalid = _event_kwargs()
        invalid["event_id"] = "outcome-invalid"
        try:
            kb_outcome_event.append_outcome_event(
                **invalid,
                hard_errors_before=-1,
                base_dir=base_dir,
            )
        except ValueError:
            pass
        else:
            raise AssertionError("negative hard error baseline was accepted")


def test_outcome_feedback_follows_stable_identity_across_bucket_migration() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        event = {
            "schema": "personal-kb.outcome-event/v1",
            "event_id": "legacy-outcome",
            "retrieval_id": "legacy-retrieval",
            "entry_id": "entry-1",
            "repo": "demo",
            "branch": "no-git",
            "record_rev": "rev-1",
            "application_target": "old artifact",
            "expected_effect": "prevent recurrence",
            "actual_result": "passed",
            "recurrence": "not_observed",
            "user_verdict": "not_provided",
            "evidence_paths": ["review.json"],
            "created_at": "2026-08-03T20:05:00+08:00",
        }
        _write_jsonl(kb_outcome_event.outcome_events_path(base_dir), [event])
        feedback = kb_outcome_event.outcome_feedback_for_entries(
            {("demo", "main", "entry-1")},
            base_dir=base_dir,
        )
        assert feedback[("demo", "main", "entry-1")]["event_count"] == 1


def test_generation_outcome_counts_review_checks_once_for_many_applications() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        base_dir = root / "repos"
        receipt = _receipt()
        receipt["hits"].append(
            {"entry_id": "entry-2", "record_rev": "rev-2", "freshness_state": "fresh"}
        )
        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [receipt])
        output_path = root / "image.png"
        output_path.write_bytes(b"deterministic-test-image")
        output_sha256 = hashlib.sha256(output_path.read_bytes()).hexdigest().upper()
        review_path = root / "review.json"
        review_path.write_text(
            json.dumps(
                {
                    "verdict": "passed",
                    "original_image": {
                        "path": "image.png",
                        "sha256": output_sha256,
                    },
                    "results": [
                        {"check_id": f"CHK-{index:02d}", "result": "pass"}
                        for index in range(1, 13)
                    ],
                }
            ),
            encoding="utf-8",
        )
        event = kb_outcome_event.append_generation_outcome(
            event_id="generation-1",
            retrieval_id="retrieval-1",
            task_id="S900.demo.v001",
            output_path="image.png",
            output_sha256=output_sha256,
            review_path=str(review_path),
            applications=[
                {
                    "entry_id": "entry-1",
                    "application_target": "prompt-package#/memory/0",
                    "expected_effect": "keep hinge attached",
                },
                {
                    "entry_id": "entry-2",
                    "application_target": "prompt-package#/memory/1",
                    "expected_effect": "keep wall intact",
                },
            ],
            actual_result="all hard checks passed",
            recurrence="not_observed",
            user_verdict="not_provided",
            base_dir=base_dir,
        )
        assert event["schema"] == "personal-kb.generation-outcome/v2"
        assert event["review"]["check_total"] == 12
        assert event["review"]["passed"] == 12
        assert event["outcome"] == "unknown"
        assert len(event["applications"]) == 2
        assert len(_read_jsonl(kb_outcome_event.outcome_events_path(base_dir))) == 1


def test_late_feedback_requires_exact_task_output_and_is_idempotent() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        base_dir = root / "repos"
        _write_jsonl(kb_outcome_event.retrieval_receipts_path(base_dir), [_receipt()])
        output_path = root / "image.png"
        output_path.write_bytes(b"feedback-image")
        output_sha = hashlib.sha256(output_path.read_bytes()).hexdigest().upper()
        review_path = root / "review.json"
        review_path.write_text(json.dumps({
            "verdict": "passed",
            "original_image": {"path": "image.png", "sha256": output_sha},
            "results": [{"check_id": "C1", "result": "pass"}],
        }), encoding="utf-8")
        kb_outcome_event.append_generation_outcome(
            event_id="generation-feedback-source", retrieval_id="retrieval-1",
            task_id="S900.demo.v001", output_path="image.png", output_sha256=output_sha,
            review_path=str(review_path), applications=[{
                "entry_id": "entry-1", "application_target": "prompt#/memory/0",
                "expected_effect": "preserve identity",
            }], actual_result="review passed", recurrence="not_observed",
            user_verdict="not_provided", base_dir=base_dir,
        )
        linked = kb_outcome_event.append_generation_feedback(
            event_id="feedback-accepted-1", task_id="S900.demo.v001", output_sha256=output_sha,
            user_verdict="accepted", scope=["PAGE"], evidence_path="feedback.md",
            evidence_quote="用户接受", base_dir=base_dir,
        )
        assert linked is not None
        assert linked["user_verdict"] == "accepted"
        assert linked["supersedes_event_ids"] == ["generation-feedback-source"]
        assert kb_outcome_event.append_generation_feedback(
            event_id="feedback-accepted-1", task_id="S900.demo.v001", output_sha256=output_sha,
            user_verdict="accepted", scope=["PAGE"], evidence_path="feedback.md",
            evidence_quote="用户接受", base_dir=base_dir,
        ) == linked
        assert kb_outcome_event.append_generation_feedback(
            event_id="feedback-skipped", task_id="S900.other.v001", output_sha256=output_sha,
            user_verdict="rejected", scope=["P1"], evidence_path="feedback.md",
            evidence_quote="用户退回", base_dir=base_dir,
        ) is None
        replacement = kb_outcome_event.append_generation_feedback(
            event_id="feedback-replaced-2", task_id="S900.demo.v001", output_sha256=output_sha,
            user_verdict="mixed", scope=["PAGE", "P1"], evidence_path="feedback-2.md",
            evidence_quote="用户部分接受", base_dir=base_dir,
        )
        assert replacement is not None
        assert replacement["supersedes_event_ids"] == ["feedback-accepted-1"]
        conflict = False
        try:
            kb_outcome_event.append_generation_feedback(
                event_id="feedback-replaced-2", task_id="S900.demo.v001", output_sha256=output_sha,
                user_verdict="accepted", scope=["PAGE"], evidence_path="feedback.md",
                evidence_quote="冲突", base_dir=base_dir,
            )
        except kb_outcome_event.IdempotencyConflictError:
            conflict = True
        assert conflict is True


def test_outcome_event_cli_records_repeated_evidence_paths_silently() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir) / "repos"
        receipts_path = kb_outcome_event.retrieval_receipts_path(base_dir)
        events_path = kb_outcome_event.outcome_events_path(base_dir)
        _write_jsonl(receipts_path, [_receipt()])
        stdout = io.StringIO()
        with (
            patch.object(kb_outcome_event, "retrieval_receipts_path", return_value=receipts_path),
            patch.object(kb_outcome_event, "outcome_events_path", return_value=events_path),
            patch.object(kb_outcome_event, "now_iso", return_value="2026-08-03T20:05:00+08:00"),
            contextlib.redirect_stdout(stdout),
        ):
            rc = kb_outcome_event.main(
                [
                    "--event-id",
                    "outcome-1",
                    "--retrieval-id",
                    "retrieval-1",
                    "--entry-id",
                    "entry-1",
                    "--application-target",
                    "artifact.json#/memory_application/0",
                    "--expected-effect",
                    "prevent recurrence",
                    "--actual-result",
                    "acceptance passed",
                    "--recurrence",
                    "not_observed",
                    "--user-verdict",
                    "accepted",
                    "--evidence-path",
                    "reports/check.json",
                    "--evidence-path",
                    "reports/acceptance.json",
                ]
            )

        assert rc == 0
        assert stdout.getvalue() == ""
        assert _read_jsonl(events_path)[0]["evidence_paths"] == [
            "reports/check.json",
            "reports/acceptance.json",
        ]


def main() -> int:
    tests = [
        test_outcome_event_requires_persisted_retrieval_and_hit,
        test_outcome_event_is_strict_and_idempotent,
        test_outcome_event_rejects_noncanonical_receipt_and_empty_fields,
        test_outcome_feedback_summarizes_verified_events,
        test_outcome_event_records_hard_error_delta_and_unknown_baseline,
        test_outcome_feedback_follows_stable_identity_across_bucket_migration,
        test_generation_outcome_counts_review_checks_once_for_many_applications,
        test_late_feedback_requires_exact_task_output_and_is_idempotent,
        test_outcome_event_cli_records_repeated_evidence_paths_silently,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("kb_outcome_event tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
