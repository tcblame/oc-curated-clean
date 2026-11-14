#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ORIGINAL_PLATFORM = sys.platform
sys.platform = "test"
try:
    import kb_audit_runtime_value
finally:
    sys.platform = _ORIGINAL_PLATFORM


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def test_runtime_value_report_counts_recent_closeouts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "closeout.jsonl"
        outcomes_path = Path(temp_dir) / "outcome_events.jsonl"
        now = datetime.now(timezone.utc)
        write_jsonl(
            path,
            [
                {
                    "event": "kb_closeout",
                    "ts": (now - timedelta(hours=3)).isoformat(timespec="seconds"),
                    "hit_count": 0,
                    "used_entry_ids": [],
                    "written_entry_ids": [],
                    "updated_entry_ids": [],
                },
                {
                    "event": "kb_closeout",
                    "ts": (now - timedelta(hours=2)).isoformat(timespec="seconds"),
                    "hit_count": 2,
                    "used_entry_ids": [],
                    "written_entry_ids": ["entry-new"],
                    "updated_entry_ids": [],
                    "session_brief_hit": True,
                    "session_brief_help": False,
                },
                {
                    "event": "kb_closeout",
                    "ts": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                    "hit_count": 3,
                    "used_entry_ids": ["entry-1"],
                    "adoption_effects": {"locate": [], "decide": ["entry-1"], "fix": [], "write": []},
                    "adopted_entry_ids": ["entry-1"],
                    "written_entry_ids": [],
                    "updated_entry_ids": ["entry-1"],
                    "session_brief_hit": True,
                    "session_brief_help": True,
                },
                {
                    "event": "kb_closeout",
                    "ts": (now - timedelta(days=9)).isoformat(timespec="seconds"),
                    "hit_count": 5,
                    "used_entry_ids": ["old-entry"],
                    "written_entry_ids": [],
                    "updated_entry_ids": [],
                },
            ],
        )
        write_jsonl(
            outcomes_path,
            [
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "created_at": (now - timedelta(minutes=50)).isoformat(timespec="seconds"),
                    "user_verdict": "accepted",
                    "recurrence": "not_observed",
                    "hard_errors_before": 2,
                    "hard_errors_after": 1,
                },
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "created_at": (now - timedelta(minutes=40)).isoformat(timespec="seconds"),
                    "user_verdict": "rejected",
                    "recurrence": "observed",
                    "hard_errors_before": 1,
                    "hard_errors_after": 2,
                },
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "created_at": (now - timedelta(minutes=30)).isoformat(timespec="seconds"),
                    "user_verdict": "mixed",
                    "recurrence": "unknown",
                },
                {
                    "schema": "personal-kb.generation-outcome/v2",
                    "event_id": "generation-1-old",
                    "created_at": (now - timedelta(minutes=25)).isoformat(timespec="seconds"),
                    "output_sha256": "A" * 64,
                    "user_verdict": "not_provided",
                    "recurrence": "not_observed",
                    "review": {
                        "verdict": "passed",
                        "check_total": 13,
                        "passed": 13,
                        "failed": 0,
                        "unresolved": 0,
                    },
                    "applications": [
                        {"entry_id": "entry-1"},
                        {"entry_id": "entry-2"},
                        {"entry_id": "entry-3"},
                    ],
                },
                {
                    "schema": "personal-kb.generation-outcome/v2",
                    "event_id": "generation-1",
                    "created_at": (now - timedelta(minutes=20)).isoformat(timespec="seconds"),
                    "output_sha256": "A" * 64,
                    "user_verdict": "not_provided",
                    "recurrence": "not_observed",
                    "review": {
                        "verdict": "passed",
                        "check_total": 12,
                        "passed": 12,
                        "failed": 0,
                        "unresolved": 0,
                    },
                    "applications": [
                        {"entry_id": "entry-1"},
                        {"entry_id": "entry-2"},
                        {"entry_id": "entry-3"},
                    ],
                },
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "created_at": (now - timedelta(days=9)).isoformat(timespec="seconds"),
                    "user_verdict": "accepted",
                    "recurrence": "not_observed",
                },
            ],
        )

        report = kb_audit_runtime_value.build_report(
            path=path,
            outcomes_path=outcomes_path,
            last_days=7,
        )

        assert report["closeout_total"] == 3
        assert report["hit_closeouts"] == 2
        assert report["adopted_closeouts"] == 1
        assert report["adopted_hit_closeouts"] == 1
        assert report["use_rate"] == 0.5
        assert report["no_hit_closeouts"] == 1
        assert report["hit_not_adopted_closeouts"] == 1
        assert report["written_closeouts"] == 1
        assert report["updated_closeouts"] == 1
        assert report["session_brief_hit_closeouts"] == 2
        assert report["session_brief_help_closeouts"] == 1
        assert report["session_brief_help_rate"] == 0.5
        assert report["adoption_requested_closeouts"] == 1
        assert report["adoption_confirmed_closeouts"] == 1
        assert report["adoption_requested_entry_total"] == 1
        assert report["adoption_confirmed_entry_total"] == 1
        assert report["adoption_rate"] == 1.0
        assert report["outcome_event_total"] == 4
        assert report["generation_outcome_total"] == 1
        assert report["generation_application_total"] == 3
        assert report["outcome_application_total"] == 6
        assert report["generation_review_check_total"] == 12
        assert report["generation_review_passed_total"] == 12
        assert report["generation_review_failed_total"] == 0
        assert report["generation_review_unresolved_total"] == 0
        assert report["generation_review_count_mismatch_total"] == 0
        assert report["generation_user_accepted_total"] == 0
        assert report["generation_user_not_provided_total"] == 1
        assert report["generation_reviews"] == [
            {
                "event_id": "generation-1",
                "output_sha256": "A" * 64,
                "check_total": 12,
                "passed": 12,
                "failed": 0,
                "unresolved": 0,
                "verdict": "passed",
            }
        ]
        assert report["accepted_outcomes"] == 1
        assert report["rejected_outcomes"] == 1
        assert report["mixed_outcomes"] == 1
        assert report["decided_outcomes"] == 3
        assert report["user_verdict_coverage"] == 0.75
        assert report["user_acceptance_rate"] == 0.3333
        assert report["hard_error_outcome_counts"] == {
            "improved": 1,
            "unchanged": 0,
            "worsened": 1,
            "unknown": 2,
        }
        assert report["hard_error_observable_total"] == 2
        assert report["hard_error_reduction_rate"] == 0.5
        assert report["recurrence_observed_outcomes"] == 1
        assert report["recurrence_not_observed_outcomes"] == 2
        assert report["recurrence_rate"] == 0.3333


def test_outcome_value_requires_exact_successful_typed_closeout_pair() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        closeouts = root / "closeout.jsonl"
        outcomes = root / "outcome_events.jsonl"
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="seconds")
        write_jsonl(closeouts, [
            {"event": "kb_closeout", "ts": stamp, "status": "ok", "linked_retrieval_ids": ["r-good"],
             "adoption_effects": {"locate": [], "decide": ["entry-good"], "fix": [], "write": []},
             "adopted_entry_ids": ["entry-good"], "heat_failed_entry_ids": []},
            {"event": "kb_closeout", "ts": stamp, "status": "ok", "linked_retrieval_ids": ["r-locate"],
             "adoption_effects": {"locate": ["entry-locate"], "decide": [], "fix": [], "write": []},
             "adopted_entry_ids": ["entry-locate"], "heat_failed_entry_ids": []},
            {"event": "kb_closeout", "ts": stamp, "status": "partial_failure", "linked_retrieval_ids": ["r-fail"],
             "adoption_effects": {"locate": [], "decide": ["entry-fail"], "fix": [], "write": []},
             "adopted_entry_ids": [], "heat_failed_entry_ids": ["entry-fail"],
             "heat_errors": [{"entry_id": "entry-fail", "message": "stale evidence"}]},
            {"event": "kb_closeout_recovery", "ts": stamp, "status": "ok", "linked_retrieval_ids": ["r-good"],
             "adoption_effects": {"locate": [], "decide": ["entry-good"], "fix": [], "write": []},
             "adopted_entry_ids": ["entry-good"]},
        ])
        write_jsonl(outcomes, [
            {"schema": "personal-kb.outcome-event/v1", "event_id": "good", "retrieval_id": "r-good",
             "entry_id": "entry-good", "created_at": stamp, "hard_errors_before": 2, "hard_errors_after": 1},
            {"schema": "personal-kb.outcome-event/v1", "event_id": "wrong-retrieval", "retrieval_id": "r-other",
             "entry_id": "entry-good", "created_at": stamp, "hard_errors_before": 2, "hard_errors_after": 1},
            {"schema": "personal-kb.outcome-event/v1", "event_id": "locate", "retrieval_id": "r-locate",
             "entry_id": "entry-locate", "created_at": stamp, "hard_errors_before": 2, "hard_errors_after": 1},
            {"schema": "personal-kb.outcome-event/v1", "event_id": "fail", "retrieval_id": "r-fail",
             "entry_id": "entry-fail", "created_at": stamp, "hard_errors_before": 2, "hard_errors_after": 1},
        ])
        report = kb_audit_runtime_value.build_report(path=closeouts, outcomes_path=outcomes, last_days=7)
        assert report["hard_error_outcome_counts"]["improved"] == 4
        assert report["confirmed_hard_error_outcome_counts"] == {"improved": 1, "unchanged": 0, "worsened": 0, "unknown": 0}
        assert report["confirmed_adoption_outcome_total"] == 1
        assert report["unconfirmed_adoption_outcome_total"] == 3
        reasons = {(item["retrieval_id"], item["reason"]) for item in report["unconfirmed_adoption_reasons"]}
        assert ("r-locate", "locate_only") in reasons
        assert ("r-fail", "heat_failed") in reasons
        assert ("r-other", "unknown") in reasons


def main() -> int:
    tests = [test_runtime_value_report_counts_recent_closeouts, test_outcome_value_requires_exact_successful_typed_closeout_pair]
    failures: list[str] = []
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except Exception as exc:
            failures.append(test.__name__)
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")

    if failures:
        print(f"{len(failures)} failed: {', '.join(failures)}")
        return 1

    print("kb_audit_runtime_value tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
