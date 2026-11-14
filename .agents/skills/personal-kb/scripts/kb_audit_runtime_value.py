#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

from kb_lib import kb_base_dir, read_jsonl


ADOPTION_EFFECTS = ("decide", "fix", "write")
HARD_ERROR_OUTCOMES = ("improved", "unchanged", "worsened", "unknown")


def default_closeout_path(base_dir: Path | None = None) -> Path:
    base = base_dir if base_dir is not None else kb_base_dir()
    return base / "_meta" / "closeout.jsonl"


def default_outcomes_path(base_dir: Path | None = None) -> Path:
    base = base_dir if base_dir is not None else kb_base_dir()
    return base / "_meta" / "outcome_events.jsonl"


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return False


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _dedupe_strings(values: Any) -> list[str]:
    result: list[str] = []
    for value in _as_list(values):
        item = str(value or "").strip()
        if item and item not in result:
            result.append(item)
    return result


def _adoption_requested_ids(row: dict[str, Any]) -> list[str]:
    effects = row.get("adoption_effects")
    if not isinstance(effects, dict):
        return []
    values: list[str] = []
    for effect in ADOPTION_EFFECTS:
        values.extend(_dedupe_strings(effects.get(effect)))
    return _dedupe_strings(values)


def _adopted_ids(row: dict[str, Any]) -> list[str]:
    return _dedupe_strings(row.get("adopted_entry_ids"))


def _typed_adoption_ids(row: dict[str, Any]) -> set[str]:
    effects = row.get("adoption_effects")
    if not isinstance(effects, dict):
        return set()
    return {
        entry_id
        for effect in ADOPTION_EFFECTS
        for entry_id in _dedupe_strings(effects.get(effect))
    }


def _closeout_confirmation_index(rows: list[dict[str, Any]]) -> tuple[set[tuple[str, str]], dict[tuple[str, str], dict[str, Any]]]:
    """Return exact retrieval/entry confirmations and auditable failures.

    Only a completed normal closeout can confirm an application.  Recovery
    rows, locate-only rows, and typed actions that failed to heat remain
    visible as reasons but never become confirmations.
    """
    confirmed: set[tuple[str, str]] = set()
    failures: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if row.get("event") != "kb_closeout":
            continue
        retrieval_ids = _dedupe_strings(row.get("linked_retrieval_ids"))
        typed_ids = _typed_adoption_ids(row)
        adopted_ids = set(_adopted_ids(row))
        failed_ids = set(_dedupe_strings(row.get("heat_failed_entry_ids")))
        heat_errors = {
            str(item.get("entry_id") or "").strip(): item
            for item in _as_list(row.get("heat_errors"))
            if isinstance(item, dict) and str(item.get("entry_id") or "").strip()
        }
        facts = row.get("application_facts")
        if isinstance(facts, list):
            # New rows carry one exact receipt binding per application.  Never
            # multiply every receipt by every typed entry.
            for fact in facts:
                if not isinstance(fact, dict):
                    continue
                retrieval_id = str(fact.get("retrieval_id") or "").strip()
                entry_id = str(fact.get("entry_id") or "").strip()
                if not retrieval_id or not entry_id:
                    continue
                key = (retrieval_id, entry_id)
                target_ok = bool(str(fact.get("application_target") or "").strip())
                plan_ok = bool(str(fact.get("plan_change_ref") or "").strip())
                if (
                    entry_id in typed_ids
                    and fact.get("application_status") == "applied"
                    and target_ok and plan_ok
                ):
                    confirmed.add(key)
                    failures.pop(key, None)
                elif entry_id in failed_ids or fact.get("heat_status") == "failed":
                    error = heat_errors.get(entry_id, {})
                    failures[key] = {
                        "reason": "heat_failed",
                        "message": str(error.get("message") or "unknown") if isinstance(error, dict) else "unknown",
                    }
                else:
                    failures[key] = {"reason": "unconfirmed_application", "message": str(fact.get("reason") or "unknown")}
        else:
            # Legacy rows have no per-entry fact.  Compatibility inference is
            # safe only when there is exactly one linked receipt.
            if len(retrieval_ids) == 1:
                retrieval_id = retrieval_ids[0]
                for entry_id in typed_ids:
                    key = (retrieval_id, entry_id)
                    if entry_id in adopted_ids and entry_id not in failed_ids and row.get("status", "ok") == "ok":
                        confirmed.add(key)
                        failures.pop(key, None)
                    elif entry_id in failed_ids:
                        error = heat_errors.get(entry_id, {})
                        failures[key] = {"reason": "heat_failed", "message": str(error.get("message") or "unknown") if isinstance(error, dict) else "unknown"}
                    else:
                        failures[key] = {"reason": "not_successfully_adopted", "message": "unknown"}
            else:
                # There is no exact pair to attribute.  Keep it unknown
                # without manufacturing cross-product keys that would count
                # one declaration multiple times.
                pass
        for retrieval_id in retrieval_ids:
            for entry_id in _dedupe_strings(row.get("adoption_effects", {}).get("locate") if isinstance(row.get("adoption_effects"), dict) else []):
                failures.setdefault((retrieval_id, entry_id), {"reason": "locate_only", "message": "locate does not confirm adoption"})
    return confirmed, failures


def _application_pairs(row: dict[str, Any]) -> list[tuple[str, str]]:
    retrieval_id = str(row.get("retrieval_id") or "").strip()
    if row.get("schema") == "personal-kb.outcome-event/v1":
        entry_id = str(row.get("entry_id") or "").strip()
        return [(retrieval_id, entry_id)] if retrieval_id and entry_id else []
    if row.get("schema") == "personal-kb.generation-outcome/v2":
        return [
            (retrieval_id, str(application.get("entry_id") or "").strip())
            for application in row.get("applications", [])
            if isinstance(application, dict) and retrieval_id and str(application.get("entry_id") or "").strip()
        ]
    return []


def _optional_nonnegative_int(value: Any) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _hard_error_outcome(row: dict[str, Any]) -> str:
    before = _optional_nonnegative_int(row.get("hard_errors_before"))
    after = _optional_nonnegative_int(row.get("hard_errors_after"))
    if before is None or after is None:
        return "unknown"
    if after < before:
        return "improved"
    if after == before:
        return "unchanged"
    return "worsened"


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round(numerator / denominator, 4)


def build_report(
    *,
    path: Path,
    last_days: int,
    outcomes_path: Path | None = None,
) -> dict[str, Any]:
    rows = read_jsonl(path) if path.exists() else []
    resolved_outcomes_path = outcomes_path if outcomes_path is not None else default_outcomes_path()
    outcome_rows = read_jsonl(resolved_outcomes_path) if resolved_outcomes_path.exists() else []
    since = datetime.now(timezone.utc) - timedelta(days=max(1, last_days))

    recent_rows: list[dict[str, Any]] = []
    skipped_invalid_ts = 0
    for row in rows:
        if row.get("event") != "kb_closeout":
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            skipped_invalid_ts += 1
            continue
        if ts < since:
            continue
        recent_rows.append(row)

    closeout_total = len(recent_rows)
    hit_closeouts = sum(_as_int(row.get("hit_count")) > 0 for row in recent_rows)
    adopted_closeouts = sum(bool(_as_list(row.get("used_entry_ids"))) for row in recent_rows)
    adopted_hit_closeouts = sum(
        _as_int(row.get("hit_count")) > 0 and bool(_as_list(row.get("used_entry_ids")))
        for row in recent_rows
    )
    no_hit_closeouts = sum(_as_int(row.get("hit_count")) <= 0 for row in recent_rows)
    hit_not_adopted_closeouts = sum(
        _as_int(row.get("hit_count")) > 0 and not bool(_as_list(row.get("used_entry_ids")))
        for row in recent_rows
    )
    written_closeouts = sum(bool(_as_list(row.get("written_entry_ids"))) for row in recent_rows)
    updated_closeouts = sum(bool(_as_list(row.get("updated_entry_ids"))) for row in recent_rows)
    session_brief_hit_closeouts = sum(_as_bool(row.get("session_brief_hit")) for row in recent_rows)
    session_brief_help_closeouts = sum(_as_bool(row.get("session_brief_help")) for row in recent_rows)

    adoption_requested_closeouts = 0
    adoption_confirmed_closeouts = 0
    adoption_unconfirmed_closeouts = 0
    adoption_requested_entry_total = 0
    adoption_confirmed_entry_total = 0
    for row in recent_rows:
        requested_ids = _adoption_requested_ids(row)
        if not requested_ids:
            continue
        adoption_requested_closeouts += 1
        adoption_requested_entry_total += len(requested_ids)
        confirmed_ids = [entry_id for entry_id in requested_ids if entry_id in _adopted_ids(row)]
        adoption_confirmed_entry_total += len(confirmed_ids)
        if confirmed_ids:
            adoption_confirmed_closeouts += 1
        else:
            adoption_unconfirmed_closeouts += 1

    superseded_event_ids = {
        str(event_id).strip()
        for row in outcome_rows
        if row.get("schema") == "personal-kb.generation-outcome/v2"
        for event_id in _as_list(row.get("supersedes_event_ids"))
        if str(event_id).strip()
    }
    supported = {
        "personal-kb.outcome-event/v1",
        "personal-kb.generation-outcome/v2",
    }
    candidate_outcomes: list[dict[str, Any]] = []
    skipped_invalid_outcome_ts = 0
    for row in outcome_rows:
        schema = row.get("schema")
        if schema not in supported:
            continue
        if schema == "personal-kb.outcome-event/v1" and str(row.get("event_id") or "").strip() in superseded_event_ids:
            continue
        ts = _parse_ts(row.get("created_at"))
        if ts is None:
            skipped_invalid_outcome_ts += 1
            continue
        if ts >= since:
            candidate_outcomes.append(row)

    # A retry or correction may append multiple v2 rows for one physical output.
    # Keep the newest row per output hash for acceptance/recurrence metrics.
    generation_by_output: dict[str, dict[str, Any]] = {}
    normalized_outcomes: list[dict[str, Any]] = []
    for row in candidate_outcomes:
        if row.get("schema") != "personal-kb.generation-outcome/v2":
            normalized_outcomes.append(row)
            continue
        output_key = str(row.get("output_sha256") or "").strip().upper()
        if not output_key:
            output_key = "event:" + str(row.get("event_id") or "")
        previous = generation_by_output.get(output_key)
        if previous is None or str(row.get("created_at") or "") >= str(previous.get("created_at") or ""):
            generation_by_output[output_key] = row
    normalized_outcomes.extend(generation_by_output.values())
    recent_outcomes = normalized_outcomes
    confirmation_index, confirmation_failures = _closeout_confirmation_index(rows)

    generation_outcome_total = sum(
        row.get("schema") == "personal-kb.generation-outcome/v2" for row in recent_outcomes
    )
    legacy_outcome_total = sum(
        row.get("schema") == "personal-kb.outcome-event/v1" for row in recent_outcomes
    )
    generation_application_total = sum(
        len(row.get("applications") or [])
        for row in recent_outcomes
        if row.get("schema") == "personal-kb.generation-outcome/v2"
        and isinstance(row.get("applications"), list)
    )
    outcome_application_total = legacy_outcome_total + generation_application_total
    generation_reviews: list[dict[str, Any]] = []
    for row in recent_outcomes:
        if row.get("schema") != "personal-kb.generation-outcome/v2":
            continue
        review = row.get("review") if isinstance(row.get("review"), dict) else {}
        generation_reviews.append(
            {
                "event_id": str(row.get("event_id") or ""),
                "output_sha256": str(row.get("output_sha256") or "").strip().upper(),
                "check_total": _as_int(review.get("check_total")),
                "passed": _as_int(review.get("passed")),
                "failed": _as_int(review.get("failed")),
                "unresolved": _as_int(review.get("unresolved")),
                "verdict": str(review.get("verdict") or ""),
            }
        )
    generation_reviews.sort(key=lambda item: (item["event_id"], item["output_sha256"]))
    generation_review_check_total = sum(item["check_total"] for item in generation_reviews)
    generation_review_passed_total = sum(item["passed"] for item in generation_reviews)
    generation_review_failed_total = sum(item["failed"] for item in generation_reviews)
    generation_review_unresolved_total = sum(item["unresolved"] for item in generation_reviews)
    generation_review_count_mismatch_total = sum(
        item["check_total"] != item["passed"] + item["failed"] + item["unresolved"]
        for item in generation_reviews
    )
    generation_user_accepted_total = sum(
        row.get("schema") == "personal-kb.generation-outcome/v2" and row.get("user_verdict") == "accepted"
        for row in recent_outcomes
    )
    generation_user_not_provided_total = sum(
        row.get("schema") == "personal-kb.generation-outcome/v2" and row.get("user_verdict") == "not_provided"
        for row in recent_outcomes
    )

    accepted_outcomes = sum(row.get("user_verdict") == "accepted" for row in recent_outcomes)
    rejected_outcomes = sum(row.get("user_verdict") == "rejected" for row in recent_outcomes)
    mixed_outcomes = sum(row.get("user_verdict") == "mixed" for row in recent_outcomes)
    decided_outcomes = accepted_outcomes + rejected_outcomes + mixed_outcomes
    user_verdict_coverage = _rate(decided_outcomes, len(recent_outcomes))
    generation_user_decided_total = sum(
        row.get("schema") == "personal-kb.generation-outcome/v2"
        and row.get("user_verdict") in {"accepted", "rejected", "mixed"}
        for row in recent_outcomes
    )
    generation_user_acceptance_rate = _rate(
        generation_user_accepted_total,
        generation_user_decided_total,
    )
    generation_user_verdict_coverage = _rate(
        generation_user_decided_total,
        generation_outcome_total,
    )
    recurrence_observed_outcomes = sum(
        row.get("recurrence") == "observed" for row in recent_outcomes
    )
    recurrence_not_observed_outcomes = sum(
        row.get("recurrence") == "not_observed" for row in recent_outcomes
    )
    recurrence_decided_outcomes = recurrence_observed_outcomes + recurrence_not_observed_outcomes

    hard_error_outcome_counts = {outcome: 0 for outcome in HARD_ERROR_OUTCOMES}
    confirmed_hard_error_outcome_counts = {outcome: 0 for outcome in HARD_ERROR_OUTCOMES}
    adoption_outcome_total = 0
    unconfirmed_adoption_outcome_total = 0
    unconfirmed_adoption_reasons: list[dict[str, Any]] = []
    for row in recent_outcomes:
        outcome = _hard_error_outcome(row)
        hard_error_outcome_counts[outcome] += 1
        pairs = _application_pairs(row)
        if not pairs:
            # Historical rows without the required identity keys remain raw
            # evidence, but cannot be attributed to KB adoption.
            if row.get("schema") in {"personal-kb.outcome-event/v1", "personal-kb.generation-outcome/v2"}:
                adoption_outcome_total += 1
                unconfirmed_adoption_outcome_total += 1
                unconfirmed_adoption_reasons.append({
                    "retrieval_id": str(row.get("retrieval_id") or ""),
                    "entry_id": str(row.get("entry_id") or ""),
                    "reason": "unknown",
                    "message": "missing retrieval_id/entry_id application identity",
                })
        for pair in pairs:
            adoption_outcome_total += 1
            if pair in confirmation_index:
                confirmed_hard_error_outcome_counts[outcome] += 1
            else:
                unconfirmed_adoption_outcome_total += 1
                reason = confirmation_failures.get(pair, {"reason": "unknown", "message": "unknown"})
                unconfirmed_adoption_reasons.append({
                    "retrieval_id": pair[0],
                    "entry_id": pair[1],
                    "reason": str(reason.get("reason") or "unknown"),
                    "message": str(reason.get("message") or "unknown"),
                })
    hard_error_observable_total = sum(
        hard_error_outcome_counts[outcome]
        for outcome in ("improved", "unchanged", "worsened")
    )

    summary = (
        f"{last_days}d closeouts={closeout_total}, hits={hit_closeouts}, legacy_used={adopted_hit_closeouts}, "
        f"legacy_use_rate={_rate(adopted_hit_closeouts, hit_closeouts)}, "
        f"adoption={_rate(adoption_confirmed_closeouts, adoption_requested_closeouts)}, "
        f"generations={generation_outcome_total}, generation_applications={generation_application_total}, "
        f"review_checks={generation_review_check_total}, "
        f"outcome_reduction={_rate(hard_error_outcome_counts['improved'], hard_error_observable_total)} "
        f"known={hard_error_observable_total} unknown={hard_error_outcome_counts['unknown']}, "
        f"acceptance={_rate(accepted_outcomes, decided_outcomes)}"
    )

    return {
        "closeout_path": str(path),
        "outcomes_path": str(resolved_outcomes_path),
        "last_days": max(1, last_days),
        "since": since.isoformat(timespec="seconds"),
        "closeout_total": closeout_total,
        "hit_closeouts": hit_closeouts,
        "adopted_closeouts": adopted_closeouts,
        "adopted_hit_closeouts": adopted_hit_closeouts,
        "use_rate": _rate(adopted_hit_closeouts, hit_closeouts),
        "legacy_use_rate": _rate(adopted_hit_closeouts, hit_closeouts),
        "no_hit_closeouts": no_hit_closeouts,
        "hit_not_adopted_closeouts": hit_not_adopted_closeouts,
        "written_closeouts": written_closeouts,
        "updated_closeouts": updated_closeouts,
        "session_brief_hit_closeouts": session_brief_hit_closeouts,
        "session_brief_help_closeouts": session_brief_help_closeouts,
        "session_brief_help_rate": _rate(session_brief_help_closeouts, session_brief_hit_closeouts),
        "adoption_requested_closeouts": adoption_requested_closeouts,
        "adoption_confirmed_closeouts": adoption_confirmed_closeouts,
        "adoption_unconfirmed_closeouts": adoption_unconfirmed_closeouts,
        "adoption_requested_entry_total": adoption_requested_entry_total,
        "adoption_confirmed_entry_total": adoption_confirmed_entry_total,
        "adoption_rate": _rate(adoption_confirmed_closeouts, adoption_requested_closeouts),
        "adoption_entry_rate": _rate(adoption_confirmed_entry_total, adoption_requested_entry_total),
        "adoption_opportunity_coverage": _rate(adoption_requested_closeouts, hit_closeouts),
        "outcome_event_total": len(recent_outcomes),
        "legacy_outcome_total": legacy_outcome_total,
        "generation_outcome_total": generation_outcome_total,
        "generation_application_total": generation_application_total,
        "outcome_application_total": outcome_application_total,
        "generation_review_check_total": generation_review_check_total,
        "generation_review_passed_total": generation_review_passed_total,
        "generation_review_failed_total": generation_review_failed_total,
        "generation_review_unresolved_total": generation_review_unresolved_total,
        "generation_review_count_mismatch_total": generation_review_count_mismatch_total,
        "generation_reviews": generation_reviews,
        "generation_user_accepted_total": generation_user_accepted_total,
        "generation_user_not_provided_total": generation_user_not_provided_total,
        "generation_user_decided_total": generation_user_decided_total,
        "generation_user_acceptance_rate": generation_user_acceptance_rate,
        "generation_user_verdict_coverage": generation_user_verdict_coverage,
        "accepted_outcomes": accepted_outcomes,
        "rejected_outcomes": rejected_outcomes,
        "mixed_outcomes": mixed_outcomes,
        "decided_outcomes": decided_outcomes,
        "user_verdict_coverage": user_verdict_coverage,
        "user_acceptance_rate": _rate(accepted_outcomes, decided_outcomes),
        "hard_error_outcome_counts": hard_error_outcome_counts,
        "confirmed_hard_error_outcome_counts": confirmed_hard_error_outcome_counts,
        "adoption_outcome_total": adoption_outcome_total,
        "confirmed_adoption_outcome_total": sum(confirmed_hard_error_outcome_counts.values()),
        "unconfirmed_adoption_outcome_total": unconfirmed_adoption_outcome_total,
        "unconfirmed_adoption_reasons": unconfirmed_adoption_reasons,
        "hard_error_observable_total": hard_error_observable_total,
        "hard_error_reduction_rate": _rate(
            hard_error_outcome_counts["improved"],
            hard_error_observable_total,
        ),
        "hard_error_unknown_rate": _rate(
            hard_error_outcome_counts["unknown"],
            len(recent_outcomes),
        ),
        "recurrence_observed_outcomes": recurrence_observed_outcomes,
        "recurrence_not_observed_outcomes": recurrence_not_observed_outcomes,
        "recurrence_rate": _rate(recurrence_observed_outcomes, recurrence_decided_outcomes),
        "skipped_invalid_ts_rows": skipped_invalid_ts,
        "skipped_invalid_outcome_ts_rows": skipped_invalid_outcome_ts,
        "summary": summary,
    }


def _print_text(report: dict[str, Any]) -> None:
    print(f"KB_RUNTIME_VALUE {report['summary']}")
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit whether recent personal-kb closeouts are producing usable runtime value.")
    parser.add_argument("--closeout", default="", help="Override closeout.jsonl path")
    parser.add_argument("--outcomes", default="", help="Override outcome_events.jsonl path")
    parser.add_argument("--last-days", type=int, default=7, help="Only include recent closeouts from the last N days")
    parser.add_argument("--text", action="store_true", help="Print a short text line before the JSON payload")
    args = parser.parse_args(argv)

    path = Path(args.closeout).expanduser() if args.closeout else default_closeout_path()
    outcomes_path = Path(args.outcomes).expanduser() if args.outcomes else default_outcomes_path()
    report = build_report(path=path, outcomes_path=outcomes_path, last_days=args.last_days)
    if args.text:
        _print_text(report)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
