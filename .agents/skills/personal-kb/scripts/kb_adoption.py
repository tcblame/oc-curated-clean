#!/usr/bin/env python3
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kb_lib import kb_base_dir, now_iso, persist_idempotent_jsonl_record, read_jsonl


ADOPTION_EVENT = "kb_adoption"
VALID_EFFECTS = frozenset({"locate", "decide", "fix", "write", "legacy"})
HEAT_EFFECTS = frozenset({"decide", "fix", "write", "legacy"})


def adoption_events_path(base_dir: Path | None = None) -> Path:
    """Return the runtime adoption log under the KB repos directory."""
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "adoption_events.jsonl"


def retrieval_receipts_path(base_dir: Path | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "retrieval_receipts.jsonl"


def validate_retrieval_binding(
    retrieval_id: str,
    entry_id: str,
    *,
    repo: str = "",
    branch: str = "",
    record_rev: str = "",
    record_uid: str = "",
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Return the sole canonical receipt that contains this exact entry hit."""
    rows = [row for row in read_jsonl(retrieval_receipts_path(base_dir)) if isinstance(row, dict)]
    matches = [row for row in rows if str(row.get("retrieval_id") or "").strip() == retrieval_id.strip()]
    if not matches:
        raise ValueError(f"retrieval receipt not found: {retrieval_id}")
    canonical = matches[0]
    for row in matches[1:]:
        if row != canonical:
            raise ValueError(f"retrieval receipt has conflicting rows: {retrieval_id}")
    schema = _optional_text(canonical.get("schema"))
    legacy_unverified = not schema
    if schema and schema != "personal-kb.retrieval-receipt/v1":
        raise ValueError("retrieval receipt schema is invalid")
    if schema:
        required = ("retrieval_id", "query", "repo", "branch", "scope_anchors", "hits", "created_at")
        if any(field not in canonical for field in required) or not isinstance(canonical.get("hits"), list):
            raise ValueError("retrieval receipt schema is incomplete")
    receipt_repo = _optional_text(canonical.get("repo"))
    receipt_branch = _optional_text(canonical.get("branch"))
    if repo and receipt_repo and repo != receipt_repo:
        raise ValueError("retrieval receipt repo does not match adoption bucket")
    if branch and receipt_branch and branch != receipt_branch:
        raise ValueError("retrieval receipt branch does not match adoption bucket")
    hits = canonical.get("hits")
    matching_hits = [
        hit for hit in (hits if isinstance(hits, list) else [])
        if isinstance(hit, dict) and str(hit.get("entry_id") or "").strip() == entry_id.strip()
    ]
    if len(matching_hits) != 1:
        raise ValueError(f"entry '{entry_id}' is not a hit of receipt '{retrieval_id}'")
    hit = matching_hits[0]
    for field in ("entry_id", "record_rev", "freshness_state"):
        if not _optional_text(hit.get(field)):
            raise ValueError(f"retrieval receipt hit is missing {field}")
    if _optional_text(hit.get("freshness_state")) not in {"fresh", "fresh_worktree"}:
        raise ValueError("retrieval receipt hit is not fresh")
    # New receipts bind both stable identity values. Legacy receipts may omit
    # record_uid, but an advertised value must always match the live entry.
    hit_rev = _optional_text(hit.get("record_rev"))
    hit_uid = _optional_text(hit.get("record_uid"))
    if record_rev and hit_rev and record_rev != hit_rev:
        raise ValueError("retrieval receipt record_rev does not match current entry")
    if record_uid and hit_uid and record_uid != hit_uid:
        raise ValueError("retrieval receipt record_uid does not match current entry")
    if legacy_unverified:
        canonical = dict(canonical)
        canonical["verification_state"] = "legacy_unverified"
    return canonical


def _required_text(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()


def _optional_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def append_adoption_event(
    entry_id: str,
    effect: str,
    repo: str,
    branch: str,
    event_id: str,
    session_id: str = "",
    ts: str = "",
    base_dir: Path | None = None,
    retrieval_id: str = "",
    record_rev: str = "",
    application_status: str = "",
    heat_status: str = "",
) -> dict[str, str]:
    """Append one idempotent adoption event without rewriting durable KB data."""
    normalized_effect = _required_text(effect, "effect").lower()
    if normalized_effect not in VALID_EFFECTS:
        allowed = ", ".join(sorted(VALID_EFFECTS))
        raise ValueError(f"effect must be one of: {allowed}")

    event = {
        "event": ADOPTION_EVENT,
        "event_id": _required_text(event_id, "event_id"),
        "entry_id": _required_text(entry_id, "entry_id"),
        "effect": normalized_effect,
        "repo": repo.strip() if isinstance(repo, str) else "",
        "branch": branch.strip() if isinstance(branch, str) else "",
        "session_id": session_id.strip() if isinstance(session_id, str) else "",
        "ts": ts.strip() if isinstance(ts, str) and ts.strip() else now_iso(),
    }
    if retrieval_id.strip():
        event["retrieval_id"] = retrieval_id.strip()
    if record_rev.strip():
        event["record_rev"] = record_rev.strip()
    if application_status.strip():
        event["application_status"] = application_status.strip()
    if heat_status.strip():
        event["heat_status"] = heat_status.strip()
    canonical, _appended = persist_idempotent_jsonl_record(
        adoption_events_path(base_dir),
        event,
        id_field="event_id",
        ignored_fields={"ts"},
    )
    return canonical


def _timestamp_key(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def load_adoption_stats(
    base_dir: Path | None = None,
    *,
    include_timestamps: bool = False,
    repo: str = "",
    branch: str = "",
) -> dict[str, dict[str, Any]]:
    """Aggregate adoption events, deduplicating physical retries by event_id."""
    stats: dict[str, dict[str, Any]] = {}
    latest_heat_keys: dict[str, float] = {}
    seen_event_ids: set[str] = set()

    for event in read_jsonl(adoption_events_path(base_dir)):
        event_type = _optional_text(event.get("event"))
        if event_type and event_type != ADOPTION_EVENT:
            continue
        event_id = _optional_text(event.get("event_id"))
        entry_id = _optional_text(event.get("entry_id"))
        effect = _optional_text(event.get("effect")).lower()
        if not event_id or not entry_id or effect not in VALID_EFFECTS:
            continue
        if event_id in seen_event_ids:
            continue
        event_repo = _optional_text(event.get("repo"))
        event_branch = _optional_text(event.get("branch"))
        if repo and event_repo and event_repo != repo:
            continue
        if branch and event_branch and event_branch != branch:
            continue
        seen_event_ids.add(event_id)

        entry_stats = stats.setdefault(
            entry_id,
            {"heated_count": 0, "last_used_ts": "", "effects": {}},
        )
        effects = entry_stats["effects"]
        effects[effect] = effects.get(effect, 0) + 1

        if effect not in HEAT_EFFECTS:
            continue
        # Application is a fact; heat is a derived side effect.  Pending or
        # failed heat records remain auditable but must not influence ranking.
        heat_status = _optional_text(event.get("heat_status"))
        if heat_status and heat_status != "applied":
            continue
        entry_stats["heated_count"] += 1
        if event_repo or event_branch:
            scope_key = f"{event_repo}\x00{event_branch}"
            scoped = entry_stats.setdefault("scopes", {}).setdefault(
                scope_key, {"heated_count": 0, "effects": {}}
            )
            scoped["heated_count"] += 1
            scoped["effects"][effect] = scoped["effects"].get(effect, 0) + 1
        event_ts = _optional_text(event.get("ts"))
        if include_timestamps and event_ts:
            entry_stats.setdefault("heat_timestamps", []).append(event_ts)
            if event_repo or event_branch:
                entry_stats.setdefault("scopes", {}).setdefault(
                    f"{event_repo}\x00{event_branch}", {"heated_count": 0, "effects": {}}
                ).setdefault("heat_timestamps", []).append(event_ts)
        timestamp_key = _timestamp_key(event_ts)
        if timestamp_key is not None and timestamp_key >= latest_heat_keys.get(entry_id, float("-inf")):
            latest_heat_keys[entry_id] = timestamp_key
            entry_stats["last_used_ts"] = event_ts

    return stats


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _runtime_for_entry(entry: dict[str, Any], stats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Select scoped runtime stats while keeping legacy aggregate stats usable.

    Older callers/tests provide ``heat_timestamps`` directly under the entry
    ID.  New aggregation stores per-repo/branch values under ``scopes``.  A
    missing scope must not silently erase the legacy aggregate; doing so makes
    migration heat recovery and usage appear lower than the recorded facts.
    """
    entry_id = _optional_text(entry.get("id"))
    runtime = stats.get(entry_id, {}) if entry_id else {}
    if not isinstance(runtime, dict):
        return {}
    repo = _optional_text(entry.get("repo"))
    branch = _optional_text(entry.get("branch"))
    if not (repo or branch):
        return runtime
    scopes = runtime.get("scopes")
    if not isinstance(scopes, dict):
        return runtime
    scoped = scopes.get(f"{repo}\x00{branch}")
    return scoped if isinstance(scoped, dict) else {}


def effective_usage(entry: dict[str, Any], stats: dict[str, dict[str, Any]]) -> int:
    """Combine immutable legacy heat with deduplicated runtime adoption heat."""
    runtime = _runtime_for_entry(entry, stats)
    return _nonnegative_int(entry.get("used_count")) + _nonnegative_int(runtime.get("heated_count"))


def effective_heat_penalty(entry: dict[str, Any], stats: dict[str, dict[str, Any]]) -> float:
    """Return migration penalty until the configured number of later heat events."""
    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    raw_penalty = entry.get("heat_penalty", metadata.get("heat_penalty", 1.0))
    try:
        penalty = float(raw_penalty)
    except (TypeError, ValueError):
        penalty = 1.0
    penalty = max(0.0, min(penalty, 1.0))
    if penalty >= 1.0:
        return 1.0

    try:
        recovery_after = max(1, int(metadata.get("heat_recovery_after_uses", 3)))
    except (TypeError, ValueError):
        recovery_after = 3
    migrated_key = _timestamp_key(metadata.get("migrated_at"))
    if migrated_key is None:
        return penalty

    runtime = _runtime_for_entry(entry, stats)
    later_uses = sum(
        1
        for value in runtime.get("heat_timestamps", [])
        if (_timestamp_key(value) or float("-inf")) > migrated_key
    )
    return 1.0 if later_uses >= recovery_after else penalty
