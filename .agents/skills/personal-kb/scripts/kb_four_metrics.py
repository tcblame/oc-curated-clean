#!/usr/bin/env python3
"""Report Recall, Adoption, Outcome, and user-acceptance independently."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import kb_audit_runtime_value  # noqa: E402
import kb_recall_eval  # noqa: E402
from kb_lib import personal_kb_root_dir  # noqa: E402


SCHEMA = "personal-kb.four-metrics/v1"


def _rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def _status(measured: bool, passed: bool | None = None) -> str:
    if not measured:
        return "unknown"
    if passed is None:
        return "measured"
    return "pass" if passed else "fail"


def _recall_metric(recall_report: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(recall_report, dict):
        return {
            "status": "unknown",
            "reason": "recall evaluation was not run",
            "case_total": 0,
            "relevant_case_total": 0,
            "recall_at_5": None,
            "mrr_at_5": None,
            "zero_hit_rate": None,
        }

    metrics = recall_report.get("metrics") if isinstance(recall_report.get("metrics"), dict) else {}
    passed = recall_report.get("passed") if isinstance(recall_report.get("passed"), dict) else {}
    cases = recall_report.get("cases") if isinstance(recall_report.get("cases"), list) else []
    relevant_case_total = sum(
        isinstance(case, dict) and not bool(case.get("zero_hit"))
        for case in cases
    )
    measured = all(key in metrics for key in ("recall_at_5", "mrr_at_5", "zero_hit_rate"))
    gate_passed = all(bool(passed.get(key)) for key in ("recall_at_5", "mrr_at_5", "zero_hit_rate"))
    return {
        "status": _status(measured, gate_passed),
        "dataset": str(recall_report.get("dataset") or ""),
        "case_total": int(recall_report.get("case_count") or len(cases)),
        "relevant_case_total": relevant_case_total,
        "recall_at_5": metrics.get("recall_at_5"),
        "mrr_at_5": metrics.get("mrr_at_5"),
        "zero_hit_rate": metrics.get("zero_hit_rate"),
        "gate": passed,
        "read_only": bool(recall_report.get("read_only", True)),
    }


def _adoption_metric(runtime: dict[str, Any]) -> dict[str, Any]:
    requested_tasks = int(runtime.get("adoption_requested_closeouts") or 0)
    confirmed_tasks = int(runtime.get("adoption_confirmed_closeouts") or 0)
    hit_tasks = int(runtime.get("hit_closeouts") or 0)
    requested_entries = int(runtime.get("adoption_requested_entry_total") or 0)
    confirmed_entries = int(runtime.get("adoption_confirmed_entry_total") or 0)
    return {
        "status": _status(requested_tasks > 0),
        "definition": "only decide/fix/write counts as changing the current decision; locate is excluded",
        "hit_task_total": hit_tasks,
        "requested_task_total": requested_tasks,
        "confirmed_task_total": confirmed_tasks,
        "unconfirmed_task_total": int(runtime.get("adoption_unconfirmed_closeouts") or 0),
        "requested_entry_total": requested_entries,
        "confirmed_entry_total": confirmed_entries,
        "task_rate": _rate(confirmed_tasks, requested_tasks),
        "entry_rate": _rate(confirmed_entries, requested_entries),
        "opportunity_coverage": _rate(requested_tasks, hit_tasks),
    }


def _outcome_metric(runtime: dict[str, Any]) -> dict[str, Any]:
    # Outcome value is attributable to KB only through an exact
    # (retrieval_id, entry_id) confirmation from a successful typed closeout.
    counts = runtime.get("confirmed_hard_error_outcome_counts")
    counts = counts if isinstance(counts, dict) else {}
    improved = int(counts.get("improved") or 0)
    unchanged = int(counts.get("unchanged") or 0)
    worsened = int(counts.get("worsened") or 0)
    unknown = int(counts.get("unknown") or 0) + int(runtime.get("unconfirmed_adoption_outcome_total") or 0)
    observable = improved + unchanged + worsened
    return {
        "status": _status(observable > 0),
        "definition": "Outcome is measured only from a hard-error count before and after adoption",
        "application_total": int(runtime.get("adoption_outcome_total") or 0),
        "unconfirmed_application_total": int(runtime.get("unconfirmed_adoption_outcome_total") or 0),
        "observable_total": observable,
        "improved_total": improved,
        "not_improved_total": unchanged + worsened,
        "unchanged_total": unchanged,
        "worsened_total": worsened,
        "unknown_total": unknown,
        "reduction_rate": _rate(improved, observable),
        "unknown_rate": _rate(unknown, int(runtime.get("adoption_outcome_total") or 0)),
        "unconfirmed_reasons": runtime.get("unconfirmed_adoption_reasons") or [],
    }


def _acceptance_metric(runtime: dict[str, Any]) -> dict[str, Any]:
    total = int(runtime.get("outcome_event_total") or 0)
    decided = int(runtime.get("decided_outcomes") or 0)
    accepted = int(runtime.get("accepted_outcomes") or 0)
    return {
        "status": _status(total > 0),
        "definition": "only explicit accepted/rejected/mixed is a user verdict; AI pass and not_provided are not acceptance",
        "outcome_total": total,
        "accepted_total": accepted,
        "rejected_total": int(runtime.get("rejected_outcomes") or 0),
        "mixed_total": int(runtime.get("mixed_outcomes") or 0),
        "not_provided_total": max(0, total - decided),
        "decided_total": decided,
        "verdict_coverage": _rate(decided, total),
        "acceptance_rate": _rate(accepted, decided),
        "generation": {
            "artifact_total": int(runtime.get("generation_outcome_total") or 0),
            "accepted_total": int(runtime.get("generation_user_accepted_total") or 0),
            "decided_total": int(runtime.get("generation_user_decided_total") or 0),
            "not_provided_total": int(runtime.get("generation_user_not_provided_total") or 0),
            "verdict_coverage": float(runtime.get("generation_user_verdict_coverage") or 0.0),
            "acceptance_rate": float(runtime.get("generation_user_acceptance_rate") or 0.0),
        },
    }


def build_report(
    *,
    closeout_path: Path,
    outcomes_path: Path,
    last_days: int = 7,
    recall_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    runtime = kb_audit_runtime_value.build_report(
        path=closeout_path,
        outcomes_path=outcomes_path,
        last_days=last_days,
    )
    return {
        "schema": SCHEMA,
        "last_days": int(runtime["last_days"]),
        "since": runtime["since"],
        "metrics": {
            "recall": _recall_metric(recall_report),
            "adoption": _adoption_metric(runtime),
            "outcome": _outcome_metric(runtime),
            "user_acceptance": _acceptance_metric(runtime),
        },
        "runtime": runtime,
    }


def _load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"JSON report must be an object: {path}")
    return payload


def _text_report(report: dict[str, Any]) -> str:
    metrics = report["metrics"]
    recall = metrics["recall"]
    adoption = metrics["adoption"]
    outcome = metrics["outcome"]
    acceptance = metrics["user_acceptance"]
    return "\n".join(
        [
            f"Recall: {recall['status']} hit={recall.get('relevant_case_total', 0)}/{recall.get('case_total', 0)} Recall@5={recall.get('recall_at_5')}",
            f"Adoption: {adoption['status']} confirmed={adoption['confirmed_task_total']}/{adoption['requested_task_total']} rate={adoption['task_rate']}",
            f"Outcome: {outcome['status']} improved={outcome['improved_total']}/{outcome['observable_total']} reduction_rate={outcome['reduction_rate']} unknown={outcome['unknown_total']}",
            f"User acceptance: {acceptance['status']} accepted={acceptance['accepted_total']}/{acceptance['decided_total']} rate={acceptance['acceptance_rate']} coverage={acceptance['verdict_coverage']}",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit four independent Personal KB value metrics.")
    parser.add_argument("--closeout", default="")
    parser.add_argument("--outcomes", default="")
    parser.add_argument("--last-days", type=int, default=7)
    parser.add_argument("--dataset", default=str(kb_recall_eval.DEFAULT_DATASET))
    parser.add_argument("--storage-root", default="")
    parser.add_argument("--recall-report", default="", help="Use an existing read-only recall JSON report")
    parser.add_argument("--skip-recall", action="store_true")
    parser.add_argument("--text", action="store_true")
    args = parser.parse_args(argv)

    closeout_path = Path(args.closeout).expanduser() if args.closeout else kb_audit_runtime_value.default_closeout_path()
    outcomes_path = Path(args.outcomes).expanduser() if args.outcomes else kb_audit_runtime_value.default_outcomes_path()
    recall_report: dict[str, Any] | None = None
    if args.recall_report:
        recall_report = _load_json(Path(args.recall_report).expanduser())
    elif not args.skip_recall:
        dataset = kb_recall_eval.load_dataset(Path(args.dataset).expanduser().resolve())
        storage_root = (
            Path(args.storage_root).expanduser().resolve()
            if args.storage_root
            else personal_kb_root_dir().resolve()
        )
        recall_report = kb_recall_eval.evaluate_cases(
            dataset,
            top_k=5,
            storage_root=storage_root,
        )

    report = build_report(
        closeout_path=closeout_path,
        outcomes_path=outcomes_path,
        last_days=args.last_days,
        recall_report=recall_report,
    )
    if args.text:
        sys.stdout.write(_text_report(report) + "\n")
    else:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")

    recall_status = report["metrics"]["recall"]["status"]
    return 0 if args.skip_recall or recall_status in {"pass", "unknown"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
