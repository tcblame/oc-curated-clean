#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import kb_evidence
from kb_lib import (
    IdempotencyConflictError,
    JsonlSafetyError,
    json_object_from_b64,
    kb_base_dir,
    now_iso,
    persist_idempotent_jsonl_record,
    read_jsonl,
    validate_scope_anchor_bindings,
)


RETRIEVAL_RECEIPT_SCHEMA = "personal-kb.retrieval-receipt/v1"
OUTCOME_EVENT_SCHEMA = "personal-kb.outcome-event/v1"
GENERATION_OUTCOME_SCHEMA = "personal-kb.generation-outcome/v2"
OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
RECURRENCE_VALUES = frozenset({"observed", "not_observed", "unknown", "not_applicable"})
USER_VERDICT_VALUES = frozenset({"accepted", "rejected", "mixed", "not_provided"})
RECEIPT_FIELDS = frozenset(
    {
        "schema",
        "retrieval_id",
        "query",
        "repo",
        "branch",
        "scope_anchors",
        "hits",
        "created_at",
    }
)
RECEIPT_HIT_FIELDS = frozenset({"entry_id", "record_rev", "freshness_state"})


def retrieval_receipts_path(base_dir: Path | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "retrieval_receipts.jsonl"


def outcome_events_path(base_dir: Path | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "outcome_events.jsonl"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _record_uid_for_entry(
    entry_id: str,
    *,
    repo: str,
    branch: str,
    base_dir: Path | None,
) -> str:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    preferred: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    for path in base.rglob("kb.jsonl"):
        for entry in read_jsonl(path):
            aliases = {
                str(entry.get("id") or "").strip(),
                str(entry.get("record_uid") or "").strip(),
                *(str(value).strip() for value in entry.get("previous_ids", []) if str(value).strip()),
            }
            if entry_id not in aliases:
                continue
            fallback.append(entry)
            if str(entry.get("repo") or "").strip() == repo and str(entry.get("branch") or "").strip() == branch:
                preferred.append(entry)
    candidates = preferred or fallback
    identities = {kb_evidence.stable_record_uid(entry) for entry in candidates}
    if len(identities) > 1:
        raise ValueError(f"entry_id '{entry_id}' resolves to conflicting record_uid values")
    return next(iter(identities), entry_id)


def _normalize_relative_path(value: str) -> str:
    normalized = value.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _resolve_output_file(review_file: Path, output_path: str, output_sha256: str) -> Path:
    raw = Path(output_path).expanduser()
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        candidates.extend([Path.cwd() / raw, review_file.parent / raw])
        for parent in review_file.parents:
            if parent.name == "OC_Twilight_Observer":
                candidates.append(parent / raw)
                break

    matches: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        key = str(resolved).casefold()
        if key in seen or not resolved.is_file():
            continue
        seen.add(key)
        if _sha256_file(resolved) == output_sha256.upper():
            matches.append(resolved)
    if not matches:
        raise ValueError("output_path is unavailable or its file SHA-256 does not match output_sha256")
    if len(matches) > 1:
        raise ValueError("output_path resolves to more than one matching file")
    return matches[0]


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _opaque_id(value: Any, label: str) -> str:
    candidate = _required_text(value, label)
    if not OPAQUE_ID_RE.fullmatch(candidate):
        raise ValueError(
            f"{label} must be 1-128 opaque characters using letters, digits, '.', '_', ':', or '-'"
        )
    return candidate


def _evidence_paths(values: list[str] | tuple[str, ...] | None) -> list[str]:
    paths: list[str] = []
    for raw in values or []:
        value = _required_text(raw, "evidence_path")
        if value not in paths:
            paths.append(value)
    if not paths:
        raise ValueError("at least one evidence_path is required")
    return paths


def _choice(value: Any, label: str, allowed: frozenset[str]) -> str:
    normalized = _required_text(value, label).lower()
    if normalized not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{label} must be one of: {choices}")
    return normalized


def _optional_nonnegative_int(value: Any, label: str) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if parsed < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return parsed


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    normalized = value.strip()
    return normalized or None


def _hard_error_fields(
    hard_errors_before: Any,
    hard_errors_after: Any,
    failure_family: Any,
) -> dict[str, Any]:
    before = _optional_nonnegative_int(hard_errors_before, "hard_errors_before")
    after = _optional_nonnegative_int(hard_errors_after, "hard_errors_after")
    family = _optional_text(failure_family, "failure_family")
    if before is None or after is None:
        outcome = "unknown"
    elif after < before:
        outcome = "improved"
    elif after == before:
        outcome = "unchanged"
    else:
        outcome = "worsened"

    fields: dict[str, Any] = {"outcome": outcome}
    if before is not None:
        fields["hard_errors_before"] = before
    if after is not None:
        fields["hard_errors_after"] = after
    if before is not None and after is not None:
        fields["hard_error_delta"] = after - before
    if family is not None:
        fields["failure_family"] = family
    return fields


def _receipt_semantic(receipt: dict[str, Any]) -> str:
    payload = {key: value for key, value in receipt.items() if key != "created_at"}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _validated_receipt_hit(receipt: dict[str, Any], entry_id: str) -> dict[str, str]:
    if set(receipt) != RECEIPT_FIELDS:
        raise ValueError("retrieval receipt does not match personal-kb.retrieval-receipt/v1")
    if receipt.get("schema") != RETRIEVAL_RECEIPT_SCHEMA:
        raise ValueError("retrieval receipt has an unsupported schema")
    _opaque_id(receipt.get("retrieval_id"), "receipt retrieval_id")
    _required_text(receipt.get("query"), "receipt query")
    for field in ("repo", "branch", "created_at"):
        if not isinstance(receipt.get(field), str):
            raise ValueError(f"retrieval receipt {field} must be a string")

    anchors = receipt.get("scope_anchors")
    if not isinstance(anchors, list):
        raise ValueError("retrieval receipt scope_anchors must be a list")
    normalized_anchors = [_required_text(anchor, "receipt scope anchor") for anchor in anchors]
    if len(set(normalized_anchors)) != len(normalized_anchors):
        raise ValueError("retrieval receipt scope_anchors must be unique")
    validate_scope_anchor_bindings(str(receipt.get("query") or ""), normalized_anchors)
    hits = receipt.get("hits")
    if not isinstance(hits, list):
        raise ValueError("retrieval receipt hits must be a list")

    matched: list[dict[str, str]] = []
    seen_entry_ids: set[str] = set()
    for hit in hits:
        if not isinstance(hit, dict) or set(hit) != RECEIPT_HIT_FIELDS:
            raise ValueError("retrieval receipt hit has an invalid shape")
        normalized = {
            "entry_id": _required_text(hit.get("entry_id"), "receipt hit entry_id"),
            "record_rev": _required_text(hit.get("record_rev"), "receipt hit record_rev"),
            "freshness_state": _required_text(
                hit.get("freshness_state"),
                "receipt hit freshness_state",
            ),
        }
        if normalized["entry_id"] in seen_entry_ids:
            raise ValueError("retrieval receipt hit entry_id values must be unique")
        seen_entry_ids.add(normalized["entry_id"])
        if normalized["entry_id"] == entry_id:
            matched.append(normalized)

    if len(matched) != 1:
        raise ValueError(
            f"entry_id '{entry_id}' must appear exactly once in the linked retrieval receipt"
        )
    return matched[0]


def load_linked_receipt(
    retrieval_id: str,
    entry_id: str,
    *,
    base_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    normalized_retrieval_id = _opaque_id(retrieval_id, "retrieval_id")
    normalized_entry_id = _required_text(entry_id, "entry_id")
    matches = [
        row
        for row in read_jsonl(retrieval_receipts_path(base_dir))
        if row.get("retrieval_id") == normalized_retrieval_id
    ]
    if not matches:
        raise ValueError(f"retrieval_id '{normalized_retrieval_id}' has no persisted receipt")

    semantic = _receipt_semantic(matches[0])
    if any(_receipt_semantic(receipt) != semantic for receipt in matches[1:]):
        raise IdempotencyConflictError(
            f"retrieval_id '{normalized_retrieval_id}' has conflicting persisted receipts"
        )
    receipt = matches[0]
    hit = _validated_receipt_hit(receipt, normalized_entry_id)
    return receipt, hit


def append_outcome_event(
    *,
    event_id: str,
    retrieval_id: str,
    entry_id: str,
    application_target: str,
    expected_effect: str,
    actual_result: str,
    recurrence: str,
    user_verdict: str,
    evidence_paths: list[str] | tuple[str, ...],
    hard_errors_before: int | str | None = None,
    hard_errors_after: int | str | None = None,
    failure_family: str | None = None,
    base_dir: Path | None = None,
    created_at: str = "",
) -> dict[str, Any]:
    normalized_event_id = _opaque_id(event_id, "event_id")
    normalized_retrieval_id = _opaque_id(retrieval_id, "retrieval_id")
    normalized_entry_id = _required_text(entry_id, "entry_id")
    receipt, hit = load_linked_receipt(
        normalized_retrieval_id,
        normalized_entry_id,
        base_dir=base_dir,
    )

    record_uid = _record_uid_for_entry(
        normalized_entry_id,
        repo=str(receipt.get("repo") or ""),
        branch=str(receipt.get("branch") or ""),
        base_dir=base_dir,
    )
    event = {
        "schema": OUTCOME_EVENT_SCHEMA,
        "event_id": normalized_event_id,
        "retrieval_id": normalized_retrieval_id,
        "entry_id": normalized_entry_id,
        "repo": str(receipt.get("repo") or ""),
        "branch": str(receipt.get("branch") or ""),
        "record_rev": hit["record_rev"],
        "application_target": _required_text(application_target, "application_target"),
        "expected_effect": _required_text(expected_effect, "expected_effect"),
        "actual_result": _required_text(actual_result, "actual_result"),
        "recurrence": _choice(recurrence, "recurrence", RECURRENCE_VALUES),
        "user_verdict": _choice(user_verdict, "user_verdict", USER_VERDICT_VALUES),
        "evidence_paths": _evidence_paths(evidence_paths),
        "created_at": (
            created_at.strip()
            if isinstance(created_at, str) and created_at.strip()
            else now_iso()
        ),
    }
    event.update(_hard_error_fields(hard_errors_before, hard_errors_after, failure_family))
    if record_uid != normalized_entry_id:
        event["record_uid"] = record_uid
    canonical, _appended = persist_idempotent_jsonl_record(
        outcome_events_path(base_dir),
        event,
        id_field="event_id",
    )
    return canonical


def _review_summary(review_path: str, *, output_path: str, output_sha256: str) -> dict[str, Any]:
    path = Path(_required_text(review_path, "review_path")).expanduser()
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid review_path: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("review_path must contain a JSON object")
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise ValueError("review results must be a non-empty list")
    normalized_results = [item for item in results if isinstance(item, dict)]
    if len(normalized_results) != len(results):
        raise ValueError("every review result must be an object")

    original = payload.get("original_image") if isinstance(payload.get("original_image"), dict) else {}
    review_sha = str(original.get("sha256") or "").strip().upper()
    if review_sha and review_sha != output_sha256.upper():
        raise ValueError("review original_image.sha256 does not match output_sha256")
    review_output = _normalize_relative_path(str(original.get("path") or ""))
    expected_output = _normalize_relative_path(output_path)
    if review_output and review_output != expected_output:
        raise ValueError("review original_image.path does not match output_path")
    _resolve_output_file(path.resolve(strict=False), output_path, output_sha256)

    passed_values = {"pass", "passed", "yes", "true", "是"}
    failed_values = {"fail", "failed", "no", "false", "否", "blocked"}
    passed = 0
    failed = 0
    unresolved = 0
    for item in normalized_results:
        result = str(item.get("result") or "").strip().lower()
        if result in passed_values:
            passed += 1
        elif result in failed_values:
            failed += 1
        else:
            unresolved += 1
    verdict = str(payload.get("verdict") or "").strip().lower()
    if verdict == "passed" and (failed or unresolved):
        raise ValueError("review verdict=passed conflicts with failed or unresolved checks")
    return {
        "path": str(path),
        "verdict": verdict,
        "check_total": len(normalized_results),
        "passed": passed,
        "failed": failed,
        "unresolved": unresolved,
    }


def _validate_superseded_events(
    event_ids: list[str] | tuple[str, ...] | None,
    *,
    event_id: str,
    retrieval_id: str,
    application_entry_ids: set[str],
    output_sha256: str | None = None,
    base_dir: Path | None,
) -> list[str]:
    normalized: list[str] = []
    for value in event_ids or []:
        candidate = _opaque_id(value, "supersedes_event_id")
        if candidate not in normalized:
            normalized.append(candidate)
    if not normalized:
        return []

    rows = read_jsonl(outcome_events_path(base_dir))
    by_id: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        row_id = str(row.get("event_id") or "").strip()
        if row_id:
            by_id.setdefault(row_id, []).append(row)
    superseded_entries: set[str] = set()
    for superseded_id in normalized:
        matches = by_id.get(superseded_id, [])
        if len(matches) != 1:
            raise ValueError(f"supersedes_event_id '{superseded_id}' must identify exactly one event")
        row = matches[0]
        if row.get("schema") not in {OUTCOME_EVENT_SCHEMA, GENERATION_OUTCOME_SCHEMA}:
            raise ValueError("generation outcomes may supersede only outcome-event/v1 or generation-outcome/v2 rows")
        if row.get("retrieval_id") != retrieval_id:
            raise ValueError("superseded outcome retrieval_id does not match the generation outcome")
        if row.get("schema") == GENERATION_OUTCOME_SCHEMA:
            prior_sha = _required_text(row.get("output_sha256"), "superseded output_sha256").upper()
            if output_sha256 is None or prior_sha != output_sha256.upper():
                raise ValueError("superseded generation output identity does not match")
        if row.get("schema") == GENERATION_OUTCOME_SCHEMA:
            superseded_entries.update(
                _required_text(application.get("entry_id"), "superseded application entry_id")
                for application in row.get("applications", [])
                if isinstance(application, dict)
            )
        else:
            superseded_entries.add(_required_text(row.get("entry_id"), "superseded outcome entry_id"))

    if superseded_entries != application_entry_ids:
        raise ValueError(
            "superseded outcome entry IDs must exactly match generation application entry IDs"
        )
    for row in rows:
        if row.get("schema") != GENERATION_OUTCOME_SCHEMA or row.get("event_id") == event_id:
            continue
        overlap = set(row.get("supersedes_event_ids") or []).intersection(normalized)
        if overlap:
            raise IdempotencyConflictError(
                f"legacy outcome events already superseded by another generation outcome: {sorted(overlap)}"
            )
    return normalized


def append_generation_outcome(
    *,
    event_id: str,
    retrieval_id: str,
    output_path: str,
    output_sha256: str,
    review_path: str,
    applications: list[dict[str, Any]],
    actual_result: str,
    recurrence: str,
    user_verdict: str,
    hard_errors_before: int | str | None = None,
    hard_errors_after: int | str | None = None,
    failure_family: str | None = None,
    supersedes_event_ids: list[str] | tuple[str, ...] | None = None,
    task_id: str | None = None,
    base_dir: Path | None = None,
    created_at: str = "",
) -> dict[str, Any]:
    """Record one generated artifact once, with all adopted KB applications nested."""
    normalized_event_id = _opaque_id(event_id, "event_id")
    normalized_retrieval_id = _opaque_id(retrieval_id, "retrieval_id")
    normalized_output_path = _required_text(output_path, "output_path")
    normalized_sha = _required_text(output_sha256, "output_sha256").upper()
    if not re.fullmatch(r"[0-9A-F]{64}", normalized_sha):
        raise ValueError("output_sha256 must be a 64-character hexadecimal SHA-256")
    if not isinstance(applications, list) or not applications:
        raise ValueError("applications must be a non-empty list")

    rendered_applications: list[dict[str, str]] = []
    receipt: dict[str, Any] | None = None
    seen_entry_ids: set[str] = set()
    for application in applications:
        if not isinstance(application, dict):
            raise ValueError("every application must be an object")
        entry_id = _required_text(application.get("entry_id"), "application entry_id")
        if entry_id in seen_entry_ids:
            raise ValueError("applications must contain each entry_id at most once")
        seen_entry_ids.add(entry_id)
        linked_receipt, hit = load_linked_receipt(
            normalized_retrieval_id,
            entry_id,
            base_dir=base_dir,
        )
        if receipt is None:
            receipt = linked_receipt
        elif _receipt_semantic(receipt) != _receipt_semantic(linked_receipt):
            raise IdempotencyConflictError("applications resolved to conflicting retrieval receipts")
        rendered_applications.append(
            {
                "entry_id": entry_id,
                "record_uid": _record_uid_for_entry(
                    entry_id,
                    repo=str(linked_receipt.get("repo") or ""),
                    branch=str(linked_receipt.get("branch") or ""),
                    base_dir=base_dir,
                ),
                "record_rev": hit["record_rev"],
                "freshness_state": hit["freshness_state"],
                "application_target": _required_text(
                    application.get("application_target"),
                    "application_target",
                ),
                "expected_effect": _required_text(
                    application.get("expected_effect"),
                    "expected_effect",
                ),
            }
        )
    assert receipt is not None
    normalized_superseded = _validate_superseded_events(
        supersedes_event_ids,
        event_id=normalized_event_id,
        retrieval_id=normalized_retrieval_id,
        application_entry_ids=seen_entry_ids,
        output_sha256=normalized_sha,
        base_dir=base_dir,
    )
    review = _review_summary(
        review_path,
        output_path=normalized_output_path,
        output_sha256=normalized_sha,
    )
    event = {
        "schema": GENERATION_OUTCOME_SCHEMA,
        "event_id": normalized_event_id,
        "retrieval_id": normalized_retrieval_id,
        "repo": str(receipt.get("repo") or ""),
        "branch": str(receipt.get("branch") or ""),
        "output_path": normalized_output_path,
        "output_sha256": normalized_sha,
        "review": review,
        "applications": rendered_applications,
        "actual_result": _required_text(actual_result, "actual_result"),
        "recurrence": _choice(recurrence, "recurrence", RECURRENCE_VALUES),
        "user_verdict": _choice(user_verdict, "user_verdict", USER_VERDICT_VALUES),
        "created_at": created_at.strip() if isinstance(created_at, str) and created_at.strip() else now_iso(),
    }
    if task_id is not None:
        event["task_id"] = _required_text(task_id, "task_id")
    event.update(_hard_error_fields(hard_errors_before, hard_errors_after, failure_family))
    if normalized_superseded:
        event["supersedes_event_ids"] = normalized_superseded
    canonical, _appended = persist_idempotent_jsonl_record(
        outcome_events_path(base_dir),
        event,
        id_field="event_id",
        ignored_fields={"created_at"},
    )
    return canonical


def append_generation_feedback(
    *,
    event_id: str,
    task_id: str,
    output_sha256: str,
    user_verdict: str,
    scope: list[str] | tuple[str, ...],
    evidence_path: str,
    evidence_quote: str,
    base_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Attach late user feedback to exactly one task/output outcome.

    A task binding is required because output paths and timestamps are not
    identity.  Missing task-bound v2 outcomes are an observable skip; this
    function never invents a retrieval or application.
    """
    normalized_event_id = _opaque_id(event_id, "event_id")
    normalized_task_id = _required_text(task_id, "task_id")
    normalized_sha = _required_text(output_sha256, "output_sha256").upper()
    if not re.fullmatch(r"[0-9A-F]{64}", normalized_sha):
        raise ValueError("output_sha256 must be a 64-character hexadecimal SHA-256")
    verdict = _choice(user_verdict, "user_verdict", USER_VERDICT_VALUES - {"not_provided"})
    if not isinstance(scope, (list, tuple)) or not scope or any(not isinstance(item, str) or not item.strip() for item in scope):
        raise ValueError("scope must be a non-empty list of panel identifiers")
    normalized_scope = list(dict.fromkeys(item.strip() for item in scope))
    evidence = _required_text(evidence_path, "evidence_path")
    quote = _required_text(evidence_quote, "evidence_quote")

    rows = read_jsonl(outcome_events_path(base_dir))
    existing = [row for row in rows if row.get("event_id") == normalized_event_id]
    if existing:
        if len(existing) != 1:
            raise IdempotencyConflictError(f"event_id '{normalized_event_id}' has conflicting persisted rows")
        prior = existing[0]
        prior_feedback = prior.get("user_feedback") if isinstance(prior.get("user_feedback"), dict) else {}
        same_binding = (
            prior.get("task_id") == normalized_task_id
            and str(prior.get("output_sha256") or "").upper() == normalized_sha
            and prior.get("user_verdict") == verdict
            and prior_feedback.get("scope") == normalized_scope
            and prior_feedback.get("evidence_path") == evidence
            and prior_feedback.get("evidence_quote") == quote
        )
        if not same_binding:
            raise IdempotencyConflictError(
                f"event_id '{normalized_event_id}' already exists with different feedback identity"
            )
        return prior
    superseded_ids = {
        str(superseded_id)
        for row in rows
        for superseded_id in (row.get("supersedes_event_ids") or [])
        if str(superseded_id).strip()
    }
    candidates = [
        row for row in rows
        if row.get("schema") == GENERATION_OUTCOME_SCHEMA
        and row.get("task_id") == normalized_task_id
        and str(row.get("output_sha256") or "").upper() == normalized_sha
        and str(row.get("event_id") or "") not in superseded_ids
    ]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise ValueError("task_id and output_sha256 resolve to multiple generation outcomes")
    source = candidates[0]
    applications = source.get("applications")
    if not isinstance(applications, list) or not applications:
        raise ValueError("generation outcome has no real retrieval application")
    retrieval_id = _opaque_id(source.get("retrieval_id"), "retrieval_id")
    for application in applications:
        if not isinstance(application, dict):
            raise ValueError("generation outcome application is invalid")
        load_linked_receipt(retrieval_id, application.get("entry_id"), base_dir=base_dir)

    updated = dict(source)
    updated["event_id"] = normalized_event_id
    updated["user_verdict"] = verdict
    updated["supersedes_event_ids"] = [str(source["event_id"])]
    updated["user_feedback"] = {
        "event_id": normalized_event_id,
        "task_id": normalized_task_id,
        "output_sha256": normalized_sha,
        "scope": normalized_scope,
        "evidence_path": evidence,
        "evidence_quote": quote,
    }
    updated.pop("created_at", None)
    canonical, _appended = persist_idempotent_jsonl_record(
        outcome_events_path(base_dir),
        {**updated, "created_at": now_iso()},
        id_field="event_id",
        ignored_fields={"created_at"},
    )
    return canonical


def outcome_feedback_for_entries(
    entry_keys: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...] | set[tuple[str, str, str]],
    *,
    base_dir: Path | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Summarize verified runtime outcomes without changing durable KB records."""
    requested = {
        (str(repo).strip(), str(branch).strip(), str(entry_id).strip())
        for repo, branch, entry_id in entry_keys
        if str(entry_id).strip()
    }
    if not requested:
        return {}

    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    durable_rows: list[dict[str, Any]] = []
    for path in base.rglob("kb.jsonl"):
        durable_rows.extend(read_jsonl(path))

    requested_aliases: dict[tuple[str, str, str], set[str]] = {}
    for key in requested:
        repo, _branch, entry_id = key
        aliases = {entry_id}
        for entry in durable_rows:
            entry_aliases = {
                str(entry.get("id") or "").strip(),
                str(entry.get("record_uid") or "").strip(),
                *(str(value).strip() for value in entry.get("previous_ids", []) if str(value).strip()),
            }
            if not aliases.intersection(entry_aliases):
                continue
            entry_repo = str(entry.get("repo") or "").strip()
            if entry_repo and entry_repo != repo:
                continue
            aliases.update(value for value in entry_aliases if value)
        requested_aliases[key] = aliases

    events = read_jsonl(outcome_events_path(base_dir))
    superseded_event_ids = {
        str(event_id).strip()
        for event in events
        if event.get("schema") == GENERATION_OUTCOME_SCHEMA
        for event_id in event.get("supersedes_event_ids", [])
        if str(event_id).strip()
    }
    summaries: dict[tuple[str, str, str], dict[str, Any]] = {}
    last_event_keys: dict[tuple[str, str, str], tuple[str, str]] = {}
    for event in events:
        schema = event.get("schema")
        if schema == OUTCOME_EVENT_SCHEMA:
            if str(event.get("event_id") or "").strip() in superseded_event_ids:
                continue
            applications = [
                {
                    "entry_id": event.get("entry_id"),
                    "record_uid": event.get("record_uid"),
                    "record_rev": event.get("record_rev"),
                    "application_target": event.get("application_target"),
                    "expected_effect": event.get("expected_effect"),
                }
            ]
        elif schema == GENERATION_OUTCOME_SCHEMA:
            applications = event.get("applications") if isinstance(event.get("applications"), list) else []
        else:
            continue

        event_repo = str(event.get("repo") or "").strip()
        for application in applications:
            if not isinstance(application, dict):
                continue
            application_aliases = {
                str(application.get("entry_id") or "").strip(),
                str(application.get("record_uid") or "").strip(),
            }
            application_aliases.discard("")
            for key, aliases in requested_aliases.items():
                requested_repo, _requested_branch, _requested_entry_id = key
                if not aliases.intersection(application_aliases):
                    continue
                if event_repo and event_repo != requested_repo:
                    durable_match = any(
                        str(entry.get("repo") or "").strip() == requested_repo
                        and aliases.intersection(
                            {
                                str(entry.get("id") or "").strip(),
                                str(entry.get("record_uid") or "").strip(),
                            }
                        )
                        for entry in durable_rows
                    )
                    if not durable_match:
                        continue
                summary = summaries.setdefault(
                    key,
                    {
                        "event_count": 0,
                        "accepted_count": 0,
                        "rejected_count": 0,
                        "mixed_count": 0,
                        "not_provided_count": 0,
                        "recurrence_observed_count": 0,
                        "recurrence_not_observed_count": 0,
                        "last_event": {},
                    },
                )
                summary["event_count"] += 1
                verdict = str(event.get("user_verdict") or "").strip().lower()
                verdict_key = f"{verdict}_count"
                if verdict_key in summary:
                    summary[verdict_key] += 1
                recurrence_value = str(event.get("recurrence") or "").strip().lower()
                if recurrence_value == "observed":
                    summary["recurrence_observed_count"] += 1
                elif recurrence_value == "not_observed":
                    summary["recurrence_not_observed_count"] += 1

                event_key = (
                    str(event.get("created_at") or ""),
                    str(event.get("event_id") or ""),
                )
                if event_key < last_event_keys.get(key, ("", "")):
                    continue
                last_event_keys[key] = event_key
                last_event = {
                    "event_id": event.get("event_id"),
                    "created_at": event.get("created_at"),
                    "record_rev": application.get("record_rev"),
                    "application_target": application.get("application_target"),
                    "expected_effect": application.get("expected_effect"),
                    "actual_result": event.get("actual_result"),
                    "recurrence": event.get("recurrence"),
                    "user_verdict": event.get("user_verdict"),
                    "outcome": event.get("outcome", "unknown"),
                    "hard_errors_before": event.get("hard_errors_before"),
                    "hard_errors_after": event.get("hard_errors_after"),
                    "hard_error_delta": event.get("hard_error_delta"),
                    "failure_family": event.get("failure_family"),
                }
                if schema == OUTCOME_EVENT_SCHEMA:
                    last_event["evidence_paths"] = event.get("evidence_paths")
                else:
                    last_event.update(
                        {
                            "output_path": event.get("output_path"),
                            "output_sha256": event.get("output_sha256"),
                            "review": event.get("review"),
                        }
                    )
                summary["last_event"] = last_event
    return summaries


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Record one outcome linked to a persisted personal-kb retrieval hit."
    )
    parser.add_argument("--generation-b64", default="", help="Base64 UTF-8 JSON payload for one generation outcome")
    parser.add_argument("--event-id", default="")
    parser.add_argument("--retrieval-id", default="")
    parser.add_argument("--entry-id", default="")
    parser.add_argument("--application-target", default="")
    parser.add_argument("--expected-effect", default="")
    parser.add_argument("--actual-result", default="")
    parser.add_argument("--recurrence", default="")
    parser.add_argument("--user-verdict", default="")
    parser.add_argument("--hard-errors-before", type=int, default=None)
    parser.add_argument("--hard-errors-after", type=int, default=None)
    parser.add_argument("--failure-family", default="")
    parser.add_argument("--evidence-path", action="append", default=[])
    parser.add_argument("--supersedes-event-id", action="append", default=[])
    args = parser.parse_args(argv)

    try:
        if args.generation_b64.strip():
            payload = json_object_from_b64(args.generation_b64.strip(), "--generation-b64")
            allowed = {
                "event_id",
                "retrieval_id",
                "output_path",
                "output_sha256",
                "review_path",
                "applications",
                "actual_result",
                "recurrence",
                "user_verdict",
                "hard_errors_before",
                "hard_errors_after",
                "failure_family",
                "supersedes_event_ids",
                "created_at",
                "task_id",
            }
            unknown = sorted(set(payload) - allowed)
            if unknown:
                raise ValueError(f"--generation-b64 contains unsupported fields: {', '.join(unknown)}")
            append_generation_outcome(**payload)
        else:
            required = {
                "event_id": args.event_id,
                "retrieval_id": args.retrieval_id,
                "entry_id": args.entry_id,
                "application_target": args.application_target,
                "expected_effect": args.expected_effect,
                "actual_result": args.actual_result,
                "recurrence": args.recurrence,
                "user_verdict": args.user_verdict,
            }
            missing = [name for name, value in required.items() if not str(value or "").strip()]
            if not args.evidence_path:
                missing.append("evidence_path")
            if args.supersedes_event_id:
                raise ValueError("--supersedes-event-id is valid only inside --generation-b64")
            if missing:
                raise ValueError(f"missing required fields: {', '.join(missing)}")
            optional_fields: dict[str, Any] = {}
            if args.hard_errors_before is not None:
                optional_fields["hard_errors_before"] = args.hard_errors_before
            if args.hard_errors_after is not None:
                optional_fields["hard_errors_after"] = args.hard_errors_after
            if args.failure_family.strip():
                optional_fields["failure_family"] = args.failure_family
            append_outcome_event(
                **required,
                evidence_paths=args.evidence_path,
                **optional_fields,
            )
    except (ValueError, IdempotencyConflictError, JsonlSafetyError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        if isinstance(exc, ValueError):
            return 2
        if isinstance(exc, IdempotencyConflictError):
            return 4
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
