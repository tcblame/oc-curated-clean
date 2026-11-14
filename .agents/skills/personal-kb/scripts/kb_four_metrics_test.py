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
    import kb_four_metrics
finally:
    sys.platform = _ORIGINAL_PLATFORM


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_four_metrics_keep_locate_out_of_adoption_and_unknown_without_baseline() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        closeout_path = root / "closeout.jsonl"
        outcomes_path = root / "outcome_events.jsonl"
        now = datetime.now(timezone.utc)
        recent = lambda minutes: (now - timedelta(minutes=minutes)).isoformat(timespec="seconds")

        _write_jsonl(
            closeout_path,
            [
                {
                    "event": "kb_closeout",
                    "ts": recent(50),
                    "hit_count": 3,
                    "used_entry_ids": ["locate-only"],
                    "adoption_effects": {"locate": ["locate-only"], "decide": [], "fix": [], "write": []},
                    "adopted_entry_ids": ["locate-only"],
                },
                {
                    "event": "kb_closeout",
                    "ts": recent(40),
                    "hit_count": 3,
                    "used_entry_ids": ["decide-1", "fix-1"],
                    "adoption_effects": {"locate": [], "decide": ["decide-1"], "fix": ["fix-1"], "write": []},
                    "adopted_entry_ids": ["decide-1"],
                },
                {
                    "event": "kb_closeout",
                    "ts": recent(30),
                    "hit_count": 2,
                    "used_entry_ids": ["write-1"],
                    "adoption_effects": {"locate": [], "decide": [], "fix": [], "write": ["write-1"]},
                    "adopted_entry_ids": [],
                },
                {
                    "event": "kb_closeout",
                    "ts": recent(20),
                    "hit_count": 0,
                    "used_entry_ids": [],
                    "adoption_effects": {"locate": [], "decide": [], "fix": [], "write": []},
                    "adopted_entry_ids": [],
                },
            ],
        )
        _write_jsonl(
            outcomes_path,
            [
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "event_id": "outcome-improved",
                    "created_at": recent(10),
                    "user_verdict": "accepted",
                    "recurrence": "not_observed",
                    "hard_errors_before": 3,
                    "hard_errors_after": 1,
                },
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "event_id": "outcome-mixed",
                    "created_at": recent(9),
                    "user_verdict": "mixed",
                    "recurrence": "observed",
                    "hard_errors_before": 1,
                    "hard_errors_after": 1,
                },
                {
                    "schema": "personal-kb.outcome-event/v1",
                    "event_id": "outcome-unknown",
                    "created_at": recent(8),
                    "user_verdict": "not_provided",
                    "recurrence": "unknown",
                },
            ],
        )

        report = kb_four_metrics.build_report(
            closeout_path=closeout_path,
            outcomes_path=outcomes_path,
            last_days=7,
            recall_report={
                "dataset": "fixture",
                "case_count": 2,
                "metrics": {"recall_at_5": 1.0, "mrr_at_5": 0.75, "zero_hit_rate": 0.0},
                "passed": {"recall_at_5": True, "mrr_at_5": True, "zero_hit_rate": True},
                "cases": [{"zero_hit": False}, {"zero_hit": False}],
                "read_only": True,
            },
        )

        adoption = report["metrics"]["adoption"]
        assert adoption["hit_task_total"] == 3
        assert adoption["requested_task_total"] == 2
        assert adoption["confirmed_task_total"] == 1
        assert adoption["task_rate"] == 0.5
        assert adoption["opportunity_coverage"] == 0.6667

        outcome = report["metrics"]["outcome"]
        assert outcome["improved_total"] == 0
        assert outcome["unchanged_total"] == 0
        assert outcome["unknown_total"] == 3
        assert outcome["reduction_rate"] == 0.0

        acceptance = report["metrics"]["user_acceptance"]
        assert acceptance["accepted_total"] == 1
        assert acceptance["mixed_total"] == 1
        assert acceptance["decided_total"] == 2
        assert acceptance["verdict_coverage"] == 0.6667
        assert acceptance["acceptance_rate"] == 0.5

        assert report["metrics"]["recall"]["status"] == "pass"


def main() -> int:
    test_four_metrics_keep_locate_out_of_adoption_and_unknown_without_baseline()
    print("kb_four_metrics tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
