#!/usr/bin/env python3
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import kb_recall_eval


def _dataset() -> dict:
    return {
        "schema": "personal-kb.recall-eval/v1",
        "name": "test",
        "repo": "demo",
        "branch": "main",
        "thresholds": {
            "recall_at_5_min": 0.5,
            "mrr_at_5_min": 0.5,
            "zero_hit_rate_lt": 0.5,
        },
        "cases": [
            {"id": "one", "query": "first question", "expected_entry_ids": ["a"]},
            {"id": "two", "query": "second question", "expected_entry_ids": ["b"]},
        ],
    }


def _builder(args):
    if args.query == "first question":
        return {"items": [{"entry_id": "x"}, {"entry_id": "a"}]}
    return {"items": []}


def test_metrics_and_thresholds() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        (root / "marker.txt").write_text("unchanged", encoding="utf-8")
        report = kb_recall_eval.evaluate_cases(
            _dataset(),
            storage_root=root,
            context_builder=_builder,
            validate_current_labels=False,
        )
    assert report["metrics"] == {
        "recall_at_5": 0.5,
        "mrr_at_5": 0.25,
        "zero_hit_rate": 0.5,
    }
    assert report["passed"] == {
        "recall_at_5": True,
        "mrr_at_5": False,
        "zero_hit_rate": False,
    }


def test_forbidden_ids_report_wrong_hits_only_when_threshold_declared() -> None:
    dataset = _dataset()
    dataset["cases"][0]["forbidden_entry_ids"] = ["x"]
    with tempfile.TemporaryDirectory() as temp_dir:
        plain = kb_recall_eval.evaluate_cases(
            dataset, storage_root=Path(temp_dir), context_builder=_builder, validate_current_labels=False)
        assert "wrong_hit_rate" not in plain["metrics"]
        dataset["thresholds"]["wrong_hit_rate_max"] = 0.0
        report = kb_recall_eval.evaluate_cases(
            dataset, storage_root=Path(temp_dir), context_builder=_builder, validate_current_labels=False)
    assert report["cases"][0]["forbidden_hits"] == ["x"]
    assert report["metrics"]["wrong_hit_rate"] == 0.5
    assert report["passed"]["wrong_hit_rate"] is False


def test_storage_mutation_is_rejected() -> None:
    def mutating_builder(args):
        Path(args._test_storage_root).joinpath("receipt.jsonl").write_text("x", encoding="utf-8")
        return {"items": [{"entry_id": "a"}]}

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        (root / "marker.txt").write_text("unchanged", encoding="utf-8")

        def builder(args):
            args._test_storage_root = str(root)
            return mutating_builder(args)

        try:
            kb_recall_eval.evaluate_cases(
                _dataset(),
                storage_root=root,
                context_builder=builder,
                validate_current_labels=False,
            )
        except kb_recall_eval.ReadOnlyViolation as exc:
            assert "receipt.jsonl" in str(exc)
        else:
            raise AssertionError("storage mutation was not detected")


def test_fixed_dataset_is_blind_and_valid() -> None:
    dataset = kb_recall_eval.load_dataset(kb_recall_eval.DEFAULT_DATASET)
    assert len(dataset["cases"]) == 24
    for case in dataset["cases"]:
        assert all(entry_id.casefold() not in case["query"].casefold() for entry_id in case["expected_entry_ids"])


def test_dataset_rejects_expected_id_leak() -> None:
    dataset = _dataset()
    dataset["cases"][0]["query"] = "a"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as handle:
        path = Path(handle.name)
        json.dump(dataset, handle)
    try:
        try:
            kb_recall_eval.load_dataset(path)
        except kb_recall_eval.EvaluationInputError as exc:
            assert "leaks" in str(exc)
        else:
            raise AssertionError("expected id leak was accepted")
    finally:
        path.unlink(missing_ok=True)


if __name__ == "__main__":
    for name, function in sorted(globals().items()):
        if name.startswith("test_"):
            function()
    print("kb_recall_eval_test: ok")
