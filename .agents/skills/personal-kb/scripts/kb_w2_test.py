#!/usr/bin/env python3
"""Focused W2 regression tests: receipt binding, freshness, and scoped heat."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import kb_adoption
import kb_closeout


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_multiple_receipts_require_exact_binding() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp) / "repos"
        _write(base / "_meta" / "retrieval_receipts.jsonl", [
            {"retrieval_id": "r1", "hits": [{"entry_id": "e1"}]},
            {"retrieval_id": "r2", "hits": [{"entry_id": "e2"}]},
        ])
        try:
            kb_closeout._validate_receipts(base, ["r1", "r2"], ["e1", "e2"], [])
        except ValueError as exc:
            assert "explicit adoption_bindings" in str(exc)
        else:
            raise AssertionError("multiple receipts must not form a Cartesian product")
        bound = kb_closeout._validate_receipts(
            base,
            ["r1", "r2"],
            ["e1", "e2"],
            [
                {"retrieval_id": "r1", "entry_id": "e1", "effect": "decide"},
                {"retrieval_id": "r2", "entry_id": "e2", "effect": "fix"},
            ],
        )
        assert bound == {"e1": "r1", "e2": "r2"}


def test_missing_receipt_and_non_hit_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp) / "repos"
        _write(base / "_meta" / "retrieval_receipts.jsonl", [
            {"retrieval_id": "r1", "hits": [{"entry_id": "e1"}]},
        ])
        try:
            kb_closeout._validate_receipts(base, ["missing"], ["e1"], [])
        except ValueError as exc:
            assert "not found" in str(exc)
        else:
            raise AssertionError("missing receipt must be rejected")
        try:
            kb_closeout._validate_receipts(base, ["r1"], ["e2"], [])
        except ValueError as exc:
            assert "not a hit" in str(exc)
        else:
            raise AssertionError("non-hit adoption must be rejected")


def test_runtime_heat_is_scoped_by_repo_and_branch() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp) / "repos"
        _write(base / "_meta" / "adoption_events.jsonl", [
            {"event": "kb_adoption", "event_id": "a", "entry_id": "same", "effect": "fix", "repo": "one", "branch": "main", "heat_status": "applied"},
            {"event": "kb_adoption", "event_id": "b", "entry_id": "same", "effect": "fix", "repo": "two", "branch": "main", "heat_status": "applied"},
        ])
        stats = kb_adoption.load_adoption_stats(base)
        assert kb_adoption.effective_usage({"id": "same", "used_count": 0, "repo": "one", "branch": "main"}, stats) == 1
        assert kb_adoption.effective_usage({"id": "same", "used_count": 0, "repo": "two", "branch": "main"}, stats) == 1
        assert kb_adoption.effective_usage({"id": "same", "used_count": 0, "repo": "three", "branch": "main"}, stats) == 0


def test_pending_heat_does_not_change_runtime_rank() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp) / "repos"
        _write(base / "_meta" / "adoption_events.jsonl", [
            {"event": "kb_adoption", "event_id": "pending", "entry_id": "same", "effect": "fix", "repo": "one", "branch": "main", "heat_status": "pending"},
        ])
        stats = kb_adoption.load_adoption_stats(base)
        assert kb_adoption.effective_usage({"id": "same", "used_count": 0, "repo": "one", "branch": "main"}, stats) == 0


def test_receipt_revision_and_uid_must_match_when_adopting() -> None:
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp) / "repos"
        _write(base / "_meta" / "retrieval_receipts.jsonl", [{
            "retrieval_id": "r1",
            "repo": "demo",
            "branch": "main",
            "hits": [{"entry_id": "e1", "record_rev": "rev-1", "record_uid": "uid-1", "freshness_state": "fresh"}],
        }])
        kb_adoption.validate_retrieval_binding(
            "r1", "e1", repo="demo", branch="main", record_rev="rev-1", record_uid="uid-1", base_dir=base
        )
        for kwargs, message in [
            ({"record_rev": "rev-2", "record_uid": "uid-1"}, "record_rev"),
            ({"record_rev": "rev-1", "record_uid": "uid-2"}, "record_uid"),
        ]:
            try:
                kb_adoption.validate_retrieval_binding("r1", "e1", repo="demo", branch="main", base_dir=base, **kwargs)
            except ValueError as exc:
                assert message in str(exc)
            else:
                raise AssertionError(f"stale {message} was accepted")


def main() -> int:
    for test in (test_multiple_receipts_require_exact_binding, test_missing_receipt_and_non_hit_are_rejected, test_runtime_heat_is_scoped_by_repo_and_branch, test_pending_heat_does_not_change_runtime_rank, test_receipt_revision_and_uid_must_match_when_adopting):
        test()
        print(f"PASS {test.__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
