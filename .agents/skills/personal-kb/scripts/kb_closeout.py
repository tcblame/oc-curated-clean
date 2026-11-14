#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

import kb_update
import kb_session_brief
import kb_adoption
import kb_evidence
import kb_rag_context
from kb_lib import (
    IdempotencyConflictError,
    find_entry,
    kb_base_dir,
    now_iso,
    persist_idempotent_jsonl_record,
    read_jsonl,
    resolve_context,
)


RETRIEVAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CLOSEOUT_SCHEMA = "personal-kb.closeout/v2"


def closeout_path(base_dir: Path | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else kb_base_dir()
    return base / "_meta" / "closeout.jsonl"


def _stable_fingerprint(value: dict[str, Any]) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _closeout_request_payload(
    closeout: dict[str, Any],
    session_brief_payload: dict[str, Any] | None,
) -> dict[str, Any]:
    fields = (
        "schema",
        "closeout_id",
        "event",
        "logical_task_id",
        "recovery_of",
        "repo",
        "branch",
        "session_id",
        "rag_calls",
        "new_retrieval_count",
        "reused_receipt_count",
        "linked_retrieval_ids",
        "queries",
        "hit_count",
        "hit_entry_ids",
        "used_entry_ids",
        "adoption_effects",
        "adoption_bindings",
        "heat_entry_ids",
        "written_entry_ids",
        "updated_entry_ids",
        "skipped_reason",
        "extra",
    )
    return {
        "closeout": {field: closeout.get(field) for field in fields if field in closeout},
        "session_brief": session_brief_payload,
    }


def _existing_closeout(path: Path, closeout_id: str) -> dict[str, Any] | None:
    matches = [row for row in read_jsonl(path) if row.get("closeout_id") == closeout_id]
    if not matches:
        return None
    fingerprints = {str(row.get("request_fingerprint") or "") for row in matches}
    if len(fingerprints) > 1 or len(matches) > 1:
        raise IdempotencyConflictError(f"closeout_id '{closeout_id}' has conflicting or duplicate rows")
    return matches[0]


def _dedupe(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        value = value.strip()
        if value and value not in out:
            out.append(value)
    return out


def _read_json_payload(args: argparse.Namespace) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if args.json_file:
        try:
            payload = json.loads(Path(args.json_file).read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid --json-file: {exc}") from exc
    if args.json:
        try:
            inline = json.loads(args.json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid --json: {exc}") from exc
        if not isinstance(inline, dict):
            raise ValueError("--json must be a JSON object")
        payload.update(inline)
    if payload and not isinstance(payload, dict):
        raise ValueError("closeout payload must be a JSON object")
    return payload


def _clip(text: str, limit: int = 320) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _resolve_application_reference(value: str, workspace_dir: Path, label: str) -> dict[str, Any]:
    """Resolve an application evidence reference and prove it exists now.

    References are deliberately local and inspectable: ``path`` may be
    followed by a JSON Pointer (``path#/a/0``).  A bare file proves the file
    exists; a pointer additionally proves the pointed field exists.  This is
    evidence of where the change was made, not proof of causality.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"{label} is empty")
    path_text, separator, pointer = raw.partition("#")
    candidate = Path(path_text).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_dir / candidate
    path = candidate.resolve(strict=False)
    workspace = workspace_dir.resolve(strict=False)
    try:
        path.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(f"{label} must stay within the current workspace") from exc
    if not path.is_file():
        raise ValueError(f"{label} file does not exist: {path_text}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{label} file is not readable: {exc}") from exc
    result: dict[str, Any] = {
        "path": str(path),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    if separator:
        if not pointer.startswith("/") and pointer != "":
            raise ValueError(f"{label} JSON Pointer must start with '/'")
        try:
            current: Any = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{label} pointer requires a UTF-8 JSON file") from exc
        for token in pointer.lstrip("/").split("/") if pointer else []:
            token = token.replace("~1", "/").replace("~0", "~")
            if isinstance(current, list) and token.isdigit():
                index = int(token)
                if index >= len(current):
                    raise ValueError(f"{label} JSON Pointer field does not exist")
                current = current[index]
            elif isinstance(current, dict) and token in current:
                current = current[token]
            else:
                raise ValueError(f"{label} JSON Pointer field does not exist")
        result["pointer"] = pointer
        result["field_exists"] = True
    return result


def _verify_application_evidence(
    entry: dict[str, Any], binding: dict[str, str], *, repo: str, branch: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify live identity, receipt scope/freshness, and change evidence."""
    freshness = kb_evidence.verify_entry_evidence(entry)
    freshness_state = str(freshness.get("state") or "legacy_unverified")
    if freshness_state not in {"fresh", "fresh_worktree"}:
        raise ValueError(str(freshness.get("warning") or freshness_state or "evidence is not fresh"))
    retrieval_id = str(binding.get("retrieval_id") or "").strip()
    if not retrieval_id:
        raise ValueError("retrieval_id is required for confirmed application")
    receipt = kb_adoption.validate_retrieval_binding(
        retrieval_id,
        str(entry.get("id") or ""),
        repo=repo,
        branch=branch,
        record_rev=str(entry.get("record_rev") or kb_evidence.canonical_entry_revision(entry)),
        record_uid=kb_evidence.stable_record_uid(entry),
        base_dir=kb_base_dir(),
    )
    if receipt.get("verification_state") == "legacy_unverified":
        raise ValueError("retrieval receipt has no schema proof; typed adoption is unverified")
    if str(receipt.get("repo") or "").strip() != repo or str(receipt.get("branch") or "").strip() != branch:
        raise ValueError("retrieval receipt scope does not match current adoption scope")
    receipt_hit = next(
        (hit for hit in receipt.get("hits", []) if isinstance(hit, dict) and str(hit.get("entry_id") or "").strip() == str(entry.get("id") or "").strip()),
        {},
    )
    workspace = Path(str(entry.get("workspace_dir") or Path.cwd())).resolve()
    target = _resolve_application_reference(binding.get("application_target", ""), workspace, "application_target")
    change = _resolve_application_reference(binding.get("plan_change_ref", ""), workspace, "plan_change_ref")
    evidence = {
        "freshness_state": freshness_state,
        "record_rev": str(entry.get("record_rev") or kb_evidence.canonical_entry_revision(entry)),
        "record_uid": kb_evidence.stable_record_uid(entry),
        "receipt_revision": receipt_hit.get("record_rev", ""),
        "receipt_uid": receipt_hit.get("record_uid", ""),
        "application_target": target,
        "plan_change_ref": change,
    }
    return receipt, evidence


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "y", "on"}:
            return True
        if lowered in {"0", "false", "no", "n", "off", ""}:
            return False
    return default


def _list_from_payload(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _adoption_bindings(payload: dict[str, Any], args: argparse.Namespace) -> list[dict[str, str]]:
    payload_raw = payload.get("adoption_bindings", [])
    if isinstance(payload_raw, dict):
        payload_raw = [payload_raw]
    if not isinstance(payload_raw, list):
        payload_raw = []
    raw = [*payload_raw, *getattr(args, "adoption_binding", [])]
    bindings: list[dict[str, str]] = []
    for value in raw:
        try:
            item = json.loads(value) if isinstance(value, str) else value
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid adoption binding JSON: {exc}") from exc
        if not isinstance(item, dict):
            raise ValueError("adoption binding must be an object")
        retrieval_id = str(item.get("retrieval_id") or "").strip()
        entry_id = str(item.get("entry_id") or "").strip()
        effect = str(item.get("effect") or "").strip().lower()
        if not retrieval_id or not entry_id or effect not in {"locate", "decide", "fix", "write"}:
            raise ValueError("adoption binding requires retrieval_id, entry_id, and a typed effect")
        binding = {"retrieval_id": retrieval_id, "entry_id": entry_id, "effect": effect}
        # These fields are intentionally evidence, rather than a free-form
        # claim that an entry was useful.  They are optional for old rows but
        # required before a new typed application can be confirmed.
        for field in ("application_target", "plan_change_ref"):
            value = str(item.get(field) or "").strip()
            if value:
                binding[field] = value
        bindings.append(binding)
    return bindings


def _validate_receipts(
    base_dir: Path,
    retrieval_ids: list[str],
    adopted_ids: list[str],
    bindings: list[dict[str, str]],
) -> dict[str, str]:
    """Validate exact receipt-to-entry links; never infer a Cartesian product."""
    rows = [row for row in read_jsonl(kb_rag_context.retrieval_receipts_path(base_dir)) if isinstance(row, dict)]
    receipts: dict[str, dict[str, Any]] = {}
    for row in rows:
        rid = str(row.get("retrieval_id") or "").strip()
        if not rid or rid not in retrieval_ids:
            continue
        if row.get("schema") not in {None, "", kb_rag_context.RETRIEVAL_RECEIPT_SCHEMA}:
            raise ValueError(f"retrieval receipt '{rid}' has unsupported schema")
        required = ("retrieval_id", "query", "repo", "branch", "scope_anchors", "hits", "created_at")
        if row.get("schema") and (any(field not in row for field in required) or not isinstance(row.get("hits"), list)):
            raise ValueError(f"retrieval receipt '{rid}' has invalid schema")
        for hit in row["hits"]:
            if not isinstance(hit, dict):
                raise ValueError(f"retrieval receipt '{rid}' has invalid hit")
            if row.get("schema") and not all(str(hit.get(field) or "").strip() for field in ("entry_id", "record_rev", "freshness_state")):
                raise ValueError(f"retrieval receipt '{rid}' has incomplete hit")
        prior = receipts.get(rid)
        if prior is not None and _stable_fingerprint(prior) != _stable_fingerprint(row):
            raise ValueError(f"retrieval receipt '{rid}' has conflicting rows")
        receipts[rid] = row
    missing = [rid for rid in retrieval_ids if rid not in receipts]
    if missing:
        raise ValueError(f"linked retrieval receipt not found: {', '.join(missing)}")
    bound: dict[str, str] = {}
    for item in bindings:
        if item["retrieval_id"] not in receipts:
            raise ValueError(f"adoption binding references missing receipt: {item['retrieval_id']}")
        hit_ids = {
            str(hit.get("entry_id") or "").strip()
            for hit in receipts[item["retrieval_id"]].get("hits", [])
            if isinstance(hit, dict)
        }
        if item["entry_id"] not in hit_ids:
            raise ValueError(
                f"entry '{item['entry_id']}' is not a hit of receipt '{item['retrieval_id']}'"
            )
        if item["entry_id"] in bound and bound[item["entry_id"]] != item["retrieval_id"]:
            raise ValueError(f"entry '{item['entry_id']}' has conflicting receipt bindings")
        bound[item["entry_id"]] = item["retrieval_id"]
    if len(retrieval_ids) == 1:
        rid = retrieval_ids[0]
        hit_ids = {
            str(hit.get("entry_id") or "").strip()
            for hit in receipts[rid].get("hits", [])
            if isinstance(hit, dict)
        }
        for entry_id in adopted_ids:
            if entry_id not in bound:
                if entry_id not in hit_ids:
                    raise ValueError(f"entry '{entry_id}' is not a hit of receipt '{rid}'")
                bound[entry_id] = rid
    else:
        unbound = [entry_id for entry_id in adopted_ids if entry_id not in bound]
        if unbound:
            raise ValueError(
                "multiple linked receipts require explicit adoption_bindings for: "
                + ", ".join(unbound)
            )
    # Even a locate-only closeout must prove every linked ID is a real,
    # well-formed receipt.  This prevents an empty adopted list from becoming
    # a loophole for fabricated links.
    return bound


def _linked_retrieval_ids(payload: dict[str, Any], args: argparse.Namespace) -> list[str]:
    values = _dedupe(
        [
            *_list_from_payload(payload.get("linked_retrieval_ids")),
            *list(getattr(args, "linked_retrieval_id", []) or []),
        ]
    )
    invalid = [value for value in values if not RETRIEVAL_ID_RE.fullmatch(value)]
    if invalid:
        raise ValueError(
            "linked retrieval ids must be 1-128 opaque characters using letters, digits, '.', '_', ':', or '-'"
        )
    return values


def _session_brief_ids(base_dir: Path) -> set[str]:
    path = kb_session_brief.session_briefs_path(base_dir)
    return {
        str(row.get("id", "")).strip()
        for row in read_jsonl(path)
        if str(row.get("id", "")).strip()
    }


def _read_session_brief_payload(args: argparse.Namespace) -> dict[str, Any] | None:
    payload: dict[str, Any] = {}
    if args.session_brief_json_file:
        try:
            payload = json.loads(Path(args.session_brief_json_file).read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid --session-brief-json-file: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("--session-brief-json-file must contain a JSON object")
    if args.session_brief_json:
        try:
            inline = json.loads(args.session_brief_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid --session-brief-json: {exc}") from exc
        if not isinstance(inline, dict):
            raise ValueError("--session-brief-json must be a JSON object")
        payload.update(inline)

    has_inline_fields = any(
        [
            args.session_brief_title.strip(),
            args.session_brief_summary.strip(),
            args.session_brief_tags.strip(),
            args.session_brief_anchors.strip(),
            args.session_brief_source.strip(),
            args.session_id.strip(),
        ]
    )
    if not payload and not has_inline_fields and not args.auto_session_brief:
        return None

    if args.session_brief_title.strip():
        payload["title"] = args.session_brief_title.strip()
    if args.session_brief_summary.strip():
        payload["summary"] = args.session_brief_summary.strip()
    if args.session_brief_tags.strip():
        payload["tags"] = [part.strip() for part in args.session_brief_tags.split(",") if part.strip()]
    if args.session_brief_anchors.strip():
        payload["anchors"] = [part.strip() for part in args.session_brief_anchors.split(",") if part.strip()]
    if args.session_brief_source.strip():
        payload["source"] = args.session_brief_source.strip()
    if args.session_id.strip():
        payload["session_id"] = args.session_id.strip()
    return payload


def apply_used_entries(closeout: dict[str, Any], args: argparse.Namespace) -> None:
    """Heat adopted KB entries as part of AI-only task closeout.

    Closeout is the normal post-use hook. It applies the narrow `use` side
    effect so future AI runs do not depend on a second remembered command.
    Failures are captured in the closeout event instead of being printed into
    the task answer.
    """
    used = [eid for eid in closeout.get("used_entry_ids", []) if isinstance(eid, str) and eid.strip()]
    if args.no_apply_use or not used:
        closeout["adoption_applied"] = False
        closeout["adopted_entry_ids"] = []
        closeout["heat_applied"] = False
        closeout["heated_entry_ids"] = []
        closeout["heat_failed_entry_ids"] = []
        closeout["application_facts"] = []
        return

    effect_by_entry: dict[str, str] = {}
    adoption_effects = closeout.get("adoption_effects")
    if isinstance(adoption_effects, dict):
        for effect in ("locate", "decide", "fix", "write"):
            for entry_id in adoption_effects.get(effect, []):
                if isinstance(entry_id, str) and entry_id.strip():
                    effect_by_entry[entry_id.strip()] = effect
    for entry_id in closeout.get("heat_entry_ids", []):
        if isinstance(entry_id, str) and entry_id.strip():
            effect_by_entry.setdefault(entry_id.strip(), "legacy")

    adopted: list[str] = []
    heated: list[str] = []
    failed: list[dict[str, Any]] = []
    unconfirmed: list[dict[str, Any]] = []
    application_facts: list[dict[str, Any]] = []
    repo = args.repo.strip() or str(closeout.get("repo") or "").strip()
    branch = args.branch.strip() or str(closeout.get("branch") or "").strip()
    closeout_id = str(closeout.get("closeout_id") or "")
    session_id = str(closeout.get("session_id") or "")
    binding_by_entry = {
        item["entry_id"]: item
        for item in closeout.get("adoption_bindings", [])
        if isinstance(item, dict) and item.get("entry_id")
    }

    for entry_id in used:
        effect = effect_by_entry.get(entry_id, "legacy")
        binding = binding_by_entry.get(entry_id, {})
        fact: dict[str, Any] = {
            "entry_id": entry_id,
            "effect": effect,
            "retrieval_id": str(binding.get("retrieval_id") or ""),
            "application_status": "unconfirmed",
            "heat_status": "not_required" if effect == "locate" else "pending",
        }
        if binding.get("application_target"):
            fact["application_target"] = binding["application_target"]
        if binding.get("plan_change_ref"):
            fact["plan_change_ref"] = binding["plan_change_ref"]
        # A typed declaration is confirmed only when it names both the
        # concrete target and the implementation/change evidence.  Legacy
        # --used remains readable, but is deliberately unverified.
        if effect in kb_adoption.HEAT_EFFECTS - {"legacy"} and not (
            binding.get("application_target") and binding.get("plan_change_ref")
        ):
            fact["reason"] = "missing application_target or plan_change_ref"
            application_facts.append(fact)
            unconfirmed.append({"entry_id": entry_id, "code": 10, "message": fact["reason"]})
            continue
        if effect in (kb_adoption.HEAT_EFFECTS - {"legacy"}):
            entry = _load_entry_for_closeout(entry_id, repo=repo, branch=branch)
            if entry is None:
                unconfirmed.append({"entry_id": entry_id, "code": 2, "message": "entry not found for freshness check"})
                fact["reason"] = "entry not found for freshness check"
                application_facts.append(fact)
                continue
            try:
                _receipt, evidence = _verify_application_evidence(
                    entry, binding, repo=repo, branch=branch
                )
                fact["evidence"] = evidence
                fact["freshness_state"] = evidence["freshness_state"]
            except (ValueError, OSError) as exc:
                fact["reason"] = str(exc)
                application_facts.append(fact)
                unconfirmed.append({"entry_id": entry_id, "code": 9, "message": str(exc)})
                continue
            freshness = kb_evidence.verify_entry_evidence(entry)
            freshness_state = str(freshness.get("state") or "legacy_unverified")
            if freshness_state not in {"fresh", "fresh_worktree"}:
                unconfirmed.append({
                    "entry_id": entry_id,
                    "code": 7,
                    "message": str(freshness.get("warning") or freshness.get("state") or "evidence is not fresh"),
                    "freshness_state": freshness.get("state"),
                })
                fact["reason"] = str(freshness.get("warning") or freshness.get("state") or "evidence is not fresh")
                fact["freshness_state"] = freshness.get("state")
                application_facts.append(fact)
                continue

        application_event_id = hashlib.sha256(
            f"{closeout.get('logical_task_id') or closeout_id}|{entry_id}|{effect}".encode("utf-8")
        ).hexdigest()
        event_id = application_event_id
        argv = ["use", entry_id, "--effect", effect, "--event-id", event_id]
        if session_id:
            argv.extend(["--session-id", session_id])
        if repo:
            argv.extend(["--repo", repo])
        if branch:
            argv.extend(["--branch", branch])
        if binding.get("retrieval_id"):
            argv.extend(["--retrieval-id", binding["retrieval_id"]])

        out = io.StringIO()
        err = io.StringIO()
        heat_write_error = False
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = kb_update.main(argv)
            except SystemExit as exc:
                rc = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
            except kb_update.HeatWriteError as exc:
                rc = 1
                heat_write_error = True
                err.write(f"{type(exc).__name__}: {exc}")
            except Exception as exc:  # defensive: closeout should still be recorded
                rc = 1
                err.write(f"{type(exc).__name__}: {exc}")

        if rc == 0 or heat_write_error:
            # Evidence was verified before invoking kb_update.  Only the
            # explicitly classified heat-write failure may retain application
            # status; gate refusals and unknown errors stay unconfirmed.
            fact["application_status"] = "applied"
            fact["application_event_id"] = application_event_id
            adopted.append(entry_id)
        else:
            fact["reason"] = _clip(err.getvalue() or out.getvalue()) or f"kb_update rejected application (rc={rc})"
            unconfirmed.append({"entry_id": entry_id, "code": rc, "message": fact["reason"]})
        if effect in kb_adoption.HEAT_EFFECTS and rc == 0:
            fact["heat_status"] = "applied"
            heated.append(entry_id)
        elif effect in kb_adoption.HEAT_EFFECTS and heat_write_error:
            fact["heat_status"] = "failed"
            failed.append({
                "entry_id": entry_id,
                "code": rc,
                "message": _clip(err.getvalue() or out.getvalue()),
            })
        application_facts.append(fact)

    closeout["adoption_applied"] = True
    closeout["adopted_entry_ids"] = adopted
    closeout["heat_applied"] = bool(heated)
    closeout["heated_entry_ids"] = heated
    closeout["heat_failed_entry_ids"] = [item["entry_id"] for item in failed]
    closeout["application_unconfirmed_entry_ids"] = [item["entry_id"] for item in unconfirmed]
    closeout["application_facts"] = application_facts
    if failed:
        closeout["heat_errors"] = failed
    if unconfirmed:
        closeout["application_errors"] = unconfirmed


def _load_entry_for_closeout(entry_id: str, *, repo: str, branch: str) -> dict[str, Any] | None:
    ctx = resolve_context(
        cwd=Path.cwd(),
        repo_name_override=(repo or None),
        branch_override=(branch or None),
        operation="closeout-freshness",
    )
    entries = read_jsonl(ctx.kb_path)
    idx = find_entry(entries, entry_id)
    if idx is not None:
        return entries[idx]
    for path in kb_base_dir().rglob("kb.jsonl"):
        entries = read_jsonl(path)
        idx = find_entry(entries, entry_id)
        if idx is not None:
            return entries[idx]
    return None


def apply_session_brief(
    closeout: dict[str, Any],
    args: argparse.Namespace,
    payload: dict[str, Any] | None,
) -> None:
    if payload is None:
        closeout["session_brief_ids"] = []
        return

    title = str(payload.get("title", "") or "").strip()
    summary = str(payload.get("summary", "") or payload.get("story", "") or "").strip()
    if not title:
        first_query = closeout.get("queries", [""])
        title = str(first_query[0] if first_query else "").strip() or "recent session brief"
    if not summary:
        closeout["session_brief_ids"] = []
        closeout["session_brief_skipped_reason"] = "explicit session brief summary required"
        return

    tags = payload.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    tags = [str(item) for item in tags if str(item).strip()]
    if closeout.get("repo"):
        tags.append(str(closeout["repo"]))
    tags.append("recent-session")

    anchors = payload.get("anchors", [])
    if not isinstance(anchors, list):
        anchors = []
    anchors = [str(item) for item in anchors if str(item).strip()]

    brief = kb_session_brief.build_brief(
        title=title,
        summary=summary,
        repo=str(closeout.get("repo", "")),
        branch=str(closeout.get("branch", "")),
        cwd=str(closeout.get("cwd", "")),
        tags=tags,
        anchors=anchors,
        queries=[str(item) for item in closeout.get("queries", []) if str(item).strip()],
        used_entry_ids=[str(item) for item in closeout.get("used_entry_ids", []) if str(item).strip()],
        written_entry_ids=[str(item) for item in closeout.get("written_entry_ids", []) if str(item).strip()],
        updated_entry_ids=[str(item) for item in closeout.get("updated_entry_ids", []) if str(item).strip()],
        source=str(payload.get("source", "") or "unknown"),
        session_id=str(payload.get("session_id", "") or ""),
    )
    closeout_id = str(closeout.get("closeout_id") or "")
    if closeout_id:
        brief["id"] = "brief-" + hashlib.sha256(closeout_id.encode("utf-8")).hexdigest()[:24]
    path = kb_session_brief.append_brief(brief, base_dir=kb_base_dir())
    closeout["session_brief_ids"] = [brief["id"]]
    closeout["session_brief_path"] = str(path)


def build_closeout(args: argparse.Namespace) -> dict[str, Any]:
    payload = _read_json_payload(args)
    linked_retrieval_ids = _linked_retrieval_ids(payload, args)
    closeout_id = (
        str(getattr(args, "closeout_id", "") or "").strip()
        or str(payload.get("closeout_id") or "").strip()
        or uuid.uuid4().hex
    )
    if not RETRIEVAL_ID_RE.fullmatch(closeout_id):
        raise ValueError("closeout_id must use the same opaque-id format as retrieval IDs")
    logical_task_id = (
        str(getattr(args, "logical_task_id", "") or "").strip()
        or str(payload.get("logical_task_id") or "").strip()
        or closeout_id
    )
    if not RETRIEVAL_ID_RE.fullmatch(logical_task_id):
        raise ValueError("logical_task_id must use the same opaque-id format as retrieval IDs")
    recovery_of = (
        str(getattr(args, "recovery_of", "") or "").strip()
        or str(payload.get("recovery_of") or "").strip()
    )
    if recovery_of and not RETRIEVAL_ID_RE.fullmatch(recovery_of):
        raise ValueError("recovery_of must use the same opaque-id format as retrieval IDs")
    ctx = resolve_context(
        cwd=Path.cwd(),
        repo_name_override=(args.repo.strip() or None),
        branch_override=(args.branch.strip() or None),
        task_hint=" ".join(args.query),
        operation="closeout",
        debug=bool(getattr(args, "debug", False)),
    )

    queries = _dedupe([*_list_from_payload(payload.get("queries")), *args.query])
    legacy_used = _dedupe([*_list_from_payload(payload.get("used_entry_ids")), *args.used])
    adoption_effects_payload = payload.get("adoption_effects") if isinstance(payload.get("adoption_effects"), dict) else {}
    adoption_bindings = _adoption_bindings(payload, args)
    adoption_effects = {
        "locate": _dedupe([*_list_from_payload(adoption_effects_payload.get("locate")), *args.used_locate]),
        "decide": _dedupe([*_list_from_payload(adoption_effects_payload.get("decide")), *args.used_decide]),
        "fix": _dedupe([*_list_from_payload(adoption_effects_payload.get("fix")), *args.used_fix]),
        "write": _dedupe([*_list_from_payload(adoption_effects_payload.get("write")), *args.used_write]),
    }
    assigned_effect: dict[str, str] = {}
    for effect in ("write", "fix", "decide", "locate"):
        normalized: list[str] = []
        for entry_id in adoption_effects[effect]:
            if entry_id in assigned_effect:
                continue
            assigned_effect[entry_id] = effect
            normalized.append(entry_id)
        adoption_effects[effect] = normalized
    adopted = _dedupe([*legacy_used, *adoption_effects["locate"], *adoption_effects["decide"], *adoption_effects["fix"], *adoption_effects["write"]])
    brief_ids = _session_brief_ids(kb_base_dir())
    session_brief_used = [entry_id for entry_id in adopted if entry_id in brief_ids]
    used = [entry_id for entry_id in adopted if entry_id not in brief_ids]
    heat_entry_ids = [
        entry_id
        for entry_id in _dedupe([*legacy_used, *adoption_effects["decide"], *adoption_effects["fix"], *adoption_effects["write"]])
        if entry_id not in brief_ids
    ]
    written = _dedupe([*_list_from_payload(payload.get("written_entry_ids")), *args.written])
    updated = _dedupe([*_list_from_payload(payload.get("updated_entry_ids")), *args.updated])
    hit_entry_ids = _dedupe(
        [
            *_list_from_payload(payload.get("hit_entry_ids")),
            *_list_from_payload(payload.get("allowed_hit_entry_ids")),
            *args.allowed_hit_id,
        ]
    )

    hit_count = _coerce_int(payload.get("hit_count", args.hit_count), 0)

    rag_calls_arg = getattr(args, "rag_calls", None)
    rag_calls_explicit = "rag_calls" in payload or rag_calls_arg is not None
    rag_calls_raw = payload.get("rag_calls", rag_calls_arg)
    rag_calls_inferred = False
    new_count_explicit = "new_retrieval_count" in payload or getattr(args, "new_retrieval_count", None) is not None
    reused_count_explicit = "reused_receipt_count" in payload or getattr(args, "reused_receipt_count", None) is not None
    if new_count_explicit:
        new_retrieval_count = _coerce_int(
            payload.get("new_retrieval_count", getattr(args, "new_retrieval_count", None)),
            0,
        )
    elif rag_calls_explicit:
        new_retrieval_count = _coerce_int(rag_calls_raw, 0)
    else:
        prior_linked: set[str] = set()
        for row in read_jsonl(closeout_path()):
            if row.get("event") != "kb_closeout":
                continue
            if str(row.get("logical_task_id") or row.get("closeout_id") or "") != logical_task_id:
                continue
            if row.get("closeout_id") == closeout_id:
                continue
            prior_linked.update(_list_from_payload(row.get("linked_retrieval_ids")))
        new_retrieval_count = len([value for value in linked_retrieval_ids if value not in prior_linked])

    if reused_count_explicit:
        reused_receipt_count = _coerce_int(
            payload.get("reused_receipt_count", getattr(args, "reused_receipt_count", None)),
            0,
        )
    elif linked_retrieval_ids:
        reused_receipt_count = max(0, len(linked_retrieval_ids) - new_retrieval_count)
    else:
        reused_receipt_count = 0

    if new_retrieval_count < 0 or reused_receipt_count < 0:
        raise ValueError("retrieval counts must be non-negative")
    if linked_retrieval_ids and new_retrieval_count + reused_receipt_count != len(linked_retrieval_ids):
        raise ValueError("new_retrieval_count + reused_receipt_count must equal linked retrieval IDs")

    if not linked_retrieval_ids and not rag_calls_explicit and not new_count_explicit:
        # Compatibility only: retain the old claimed value but do not report it
        # as a verified new retrieval.
        rag_calls = max(len(queries), 1 if hit_count > 0 else 0)
        rag_calls_inferred = bool(queries or hit_count > 0)
        unverified_retrieval_claim = rag_calls
        new_retrieval_count = 0
    else:
        rag_calls = new_retrieval_count
        unverified_retrieval_claim = 0

    skipped_reason = args.reason.strip() or str(payload.get("skipped_reason", "") or "")
    if not (used or session_brief_used or written or updated) and not skipped_reason:
        raise ValueError("reason/skipped_reason is required when no used/written/updated entry ids are recorded")
    if recovery_of and (used or session_brief_used or written or updated):
        raise ValueError("recovery closeout cannot apply adoption, write, or update side effects")

    if hit_entry_ids:
        invalid_used = [entry_id for entry_id in adopted if entry_id not in set(hit_entry_ids)]
        if invalid_used:
            raise ValueError(f"--used entries must belong to allowed hit ids: {', '.join(invalid_used)}")
    if linked_retrieval_ids:
        binding_map = _validate_receipts(
            kb_base_dir(), linked_retrieval_ids, used, adoption_bindings
        )
        # Store one exact binding per adopted entry for the side-effect phase.
        by_entry = {item["entry_id"]: dict(item) for item in adoption_bindings}
        for entry_id, retrieval_id in binding_map.items():
            by_entry.setdefault(
                entry_id,
                {"entry_id": entry_id, "retrieval_id": retrieval_id, "effect": assigned_effect.get(entry_id, "legacy")},
            )["retrieval_id"] = retrieval_id
        adoption_bindings = list(by_entry.values())
    elif used and any(assigned_effect.get(entry_id, "legacy") != "legacy" for entry_id in used):
        # Direct/legacy use has no durable receipt and cannot be confirmed.
        raise ValueError("adoption requires a persisted linked retrieval receipt")

    session_brief_help = (
        bool(session_brief_used)
        or args.session_brief_help
        or _coerce_bool(payload.get("session_brief_help"), False)
    )
    session_brief_hit = (
        args.session_brief_hit
        or session_brief_help
        or _coerce_bool(payload.get("session_brief_hit"), False)
    )
    session_brief_fields_provided = (
        args.session_brief_hit
        or args.session_brief_help
        or bool(session_brief_used)
        or "session_brief_hit" in payload
        or "session_brief_help" in payload
    )

    closeout = {
        "schema": CLOSEOUT_SCHEMA,
        "closeout_id": closeout_id,
        "ts": now_iso(),
        "event": "kb_closeout_recovery" if recovery_of else "kb_closeout",
        "logical_task_id": logical_task_id,
        "mode": "ai_only_runtime_audit",
        "cwd": str(Path.cwd()),
        "repo": ctx.repo_name,
        "branch": ctx.branch,
        "session_id": str(getattr(args, "session_id", "") or "").strip() or str(payload.get("session_id") or "").strip(),
        "rag_calls": rag_calls,
        "new_retrieval_count": new_retrieval_count,
        "reused_receipt_count": reused_receipt_count,
        "queries": queries,
        "hit_count": hit_count,
        "used_entry_ids": used,
        "adoption_effects": adoption_effects,
        "adoption_bindings": adoption_bindings,
        "heat_entry_ids": heat_entry_ids,
        "written_entry_ids": written,
        "updated_entry_ids": updated,
        "skipped_reason": skipped_reason,
        "routing": {
            "source": str(getattr(ctx, "routing_source", "unknown")),
            "candidate_repos": list(getattr(ctx, "candidate_repos", ())),
        },
    }
    if recovery_of:
        closeout["recovery_of"] = recovery_of
    if linked_retrieval_ids:
        closeout["linked_retrieval_ids"] = linked_retrieval_ids
    if session_brief_used:
        closeout["session_brief_used_entry_ids"] = session_brief_used
    if hit_entry_ids:
        closeout["hit_entry_ids"] = hit_entry_ids
    if rag_calls_inferred:
        closeout["rag_calls_inferred"] = True
        closeout["unverified_retrieval_claim"] = unverified_retrieval_claim
    if session_brief_fields_provided:
        closeout["session_brief_hit"] = session_brief_hit
        closeout["session_brief_help"] = session_brief_help
    extra = payload.get("extra")
    if isinstance(extra, dict):
        closeout["extra"] = extra
    return closeout


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Append AI-only personal-kb closeout state.")
    parser.add_argument("--query", action="append", default=[], help="RAG query used in this task; repeatable")
    parser.add_argument("--hit-count", type=int, default=0, help="Total RAG hit count observed by the AI")
    parser.add_argument("--rag-calls", type=int, default=None, help="Number of RAG/KB calls in this task")
    parser.add_argument("--new-retrieval-count", type=int, default=None, help="Verified new retrieval receipts created in this logical task")
    parser.add_argument("--reused-receipt-count", type=int, default=None, help="Previously created retrieval receipts reused in this closeout")
    parser.add_argument("--used", action="append", default=[], help="Legacy adopted entry ID; heats the record")
    parser.add_argument("--used-locate", action="append", default=[], help="Entry only helped locate evidence; record adoption without heat")
    parser.add_argument("--used-decide", action="append", default=[], help="Entry materially changed a decision; heat the record")
    parser.add_argument("--used-fix", action="append", default=[], help="Entry materially helped a diagnosis or fix; heat the record")
    parser.add_argument("--used-write", action="append", default=[], help="Entry materially supported the final output; heat the record")
    parser.add_argument("--written", action="append", default=[], help="Entry ID written by the AI; repeatable")
    parser.add_argument("--updated", action="append", default=[], help="Entry ID updated by the AI; repeatable")
    parser.add_argument("--allowed-hit-id", action="append", default=[], help="Allowed hit candidate entry ID for validating --used; repeatable")
    parser.add_argument("--reason", default="", help="Reason for no use/write/update when skipped")
    parser.add_argument("--repo", default="", help="Override repo bucket for closeout context")
    parser.add_argument("--branch", default="", help="Override branch bucket for closeout context")
    parser.add_argument("--json", default="", help="Inline JSON object to merge into closeout")
    parser.add_argument("--json-file", default="", help="Read closeout JSON object from a UTF-8 file")
    parser.add_argument("--auto-session-brief", action="store_true", help="Write a recent session brief when an explicit summary is provided")
    parser.add_argument("--session-brief-title", default="", help="Override recent session brief title")
    parser.add_argument("--session-brief-summary", default="", help="Override recent session brief summary")
    parser.add_argument("--session-brief-tags", default="", help="Comma-separated recent session brief tags")
    parser.add_argument("--session-brief-anchors", default="", help="Comma-separated recent session brief anchors")
    parser.add_argument("--session-brief-json", default="", help="Inline JSON object to merge into the recent session brief")
    parser.add_argument("--session-brief-json-file", default="", help="Read recent session brief JSON object from a UTF-8 file")
    parser.add_argument("--session-brief-source", default="", help="Recent session brief source, for example codex or cc-switch")
    parser.add_argument("--session-brief-hit", action="store_true", help="Mark that this task hit a recent session brief during retrieval")
    parser.add_argument("--session-brief-help", action="store_true", help="Mark that a recent session brief materially helped this task")
    parser.add_argument("--session-id", default="", help="Optional runtime session identifier")
    parser.add_argument("--closeout-id", default="", help="Idempotency key for retrying the same closeout")
    parser.add_argument("--logical-task-id", default="", help="Stable logical task identity across retries and recovery events")
    parser.add_argument("--recovery-of", default="", help="Record recovery for an existing closeout without applying side effects")
    parser.add_argument(
        "--linked-retrieval-id",
        action="append",
        default=[],
        help="Runtime retrieval ID handled by this parent closeout; repeatable",
    )
    parser.add_argument(
        "--adoption-binding",
        action="append",
        default=[],
        help="JSON object {retrieval_id,entry_id,effect} binding one adoption to one receipt",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--verbose", action="store_true", help="Print one minimal closeout summary")
    output_group.add_argument("--stdout", action="store_true", help="Print the full closeout JSON (compatibility option)")
    output_group.add_argument("--debug", action="store_true", help="Print the full closeout JSON and routing diagnostics")
    parser.add_argument("--no-apply-use", action="store_true", help="Audit only: do not heat --used entries")
    args = parser.parse_args(argv)

    try:
        closeout = build_closeout(args)
        session_brief_payload = _read_session_brief_payload(args)
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    path = closeout_path()
    closeout["request_fingerprint"] = _stable_fingerprint(
        _closeout_request_payload(closeout, session_brief_payload)
    )
    try:
        existing = _existing_closeout(path, closeout["closeout_id"])
        if existing is not None:
            if existing.get("request_fingerprint") != closeout["request_fingerprint"]:
                raise IdempotencyConflictError(
                    f"closeout_id '{closeout['closeout_id']}' is already associated with different content"
                )
            closeout = existing
        else:
            if closeout.get("event") == "kb_closeout_recovery":
                recovered = _existing_closeout(path, str(closeout.get("recovery_of") or ""))
                if recovered is None or recovered.get("event") != "kb_closeout":
                    raise ValueError("recovery_of must reference an existing kb_closeout")
                prior_recoveries = [
                    row for row in read_jsonl(path)
                    if row.get("event") == "kb_closeout_recovery"
                    and str(row.get("recovery_of") or "") == str(closeout.get("recovery_of") or "")
                ]
                # Retry only unresolved entries.  The application event ID is
                # derived from the original logical task, so a successful
                # retry remains idempotent even when the recovery closeout is
                # given a new ID.  Repeated recoveries are allowed after a
                # failed attempt, but successful entries are never replayed.
                failed_ids = [
                    str(item).strip() for item in recovered.get("heat_failed_entry_ids", [])
                    if str(item).strip()
                ]
                recovered_successes = {
                    str(fact.get("entry_id") or "").strip()
                    for prior in prior_recoveries
                    for fact in (prior.get("application_facts") if isinstance(prior.get("application_facts"), list) else [])
                    if isinstance(fact, dict) and fact.get("application_status") == "applied"
                    and fact.get("heat_status") == "applied"
                }
                failed_ids = [entry_id for entry_id in failed_ids if entry_id not in recovered_successes]
                if failed_ids:
                    retry = dict(recovered)
                    retry["closeout_id"] = closeout["closeout_id"]
                    retry["used_entry_ids"] = failed_ids
                    retry["heat_entry_ids"] = failed_ids
                    retry["adoption_effects"] = recovered.get("adoption_effects", {})
                    retry["adoption_bindings"] = recovered.get("adoption_bindings", [])
                    apply_used_entries(retry, args)
                    for field in (
                        "adoption_applied", "adopted_entry_ids", "heat_applied",
                        "heated_entry_ids", "heat_failed_entry_ids", "heat_errors",
                        "application_facts",
                    ):
                        if field in retry:
                            closeout[field] = retry[field]
                else:
                    closeout["adoption_applied"] = False
                    closeout["adopted_entry_ids"] = []
                    closeout["heat_applied"] = False
                    closeout["heated_entry_ids"] = []
                    closeout["heat_failed_entry_ids"] = []
                closeout["session_brief_ids"] = []
            else:
                apply_used_entries(closeout, args)
                apply_session_brief(closeout, args, session_brief_payload)
            closeout["status"] = "partial_failure" if (
                closeout.get("heat_failed_entry_ids") or closeout.get("application_unconfirmed_entry_ids")
            ) else "ok"
            closeout, _appended = persist_idempotent_jsonl_record(
                path,
                closeout,
                id_field="closeout_id",
                ignored_fields={"ts"},
            )
    except ValueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    except IdempotencyConflictError as exc:
        sys.stderr.write(f"{exc}\n")
        return 4
    except Exception as exc:
        heated_ids = closeout.get("heated_entry_ids", [])
        adopted_ids = closeout.get("adopted_entry_ids", [])
        session_brief_ids = closeout.get("session_brief_ids", [])
        side_effects_applied = bool(adopted_ids or session_brief_ids)
        sys.stderr.write(json.dumps({
            "status": "error",
            "error": "closeout_write_failed",
            "message": _clip(f"{type(exc).__name__}: {exc}"),
            "path": str(path),
            "side_effects_applied": side_effects_applied,
            "heated_entry_ids": heated_ids,
            "adopted_entry_ids": adopted_ids,
            "session_brief_ids": session_brief_ids,
            "retry_safe": not side_effects_applied,
            "recovery": (
                "Do not automatically retry: inspect KB side effects, repair closeout storage, "
                "then record recovery without reapplying heat."
                if side_effects_applied
                else "Repair closeout storage and retry."
            ),
        }, ensure_ascii=False) + "\n")
        return 1

    if args.stdout or args.debug:
        sys.stdout.write(json.dumps(closeout, ensure_ascii=False, indent=2))
        sys.stdout.write("\n")
    elif args.verbose:
        sys.stdout.write(json.dumps({
            "status": closeout["status"],
            "path": str(path),
            "event": "kb_closeout",
            "heated": len(closeout.get("heated_entry_ids", [])),
            "heat_failed": len(closeout.get("heat_failed_entry_ids", [])),
            "session_briefs_written": len(closeout.get("session_brief_ids", [])),
        }, ensure_ascii=False) + "\n")

    failed_ids = closeout.get("heat_failed_entry_ids", [])
    if failed_ids:
        heated_ids = closeout.get("heated_entry_ids", [])
        adopted_ids = closeout.get("adopted_entry_ids", [])
        sys.stderr.write(json.dumps({
            "status": "partial_failure",
            "error": "adopted_entry_heat_failed",
            "event": "kb_closeout",
            "heat_failed_entry_ids": failed_ids,
            "heated_entry_ids": heated_ids,
            "adopted_entry_ids": adopted_ids,
            # An adoption event may be recorded even when the derived heat
            # write failed.  Report applied side effects from the confirmed
            # heat list so callers can distinguish a safe retry from a
            # closeout that actually changed usage state.
            "side_effects_applied": bool(heated_ids),
            "failed_side_effects_unknown": True,
            "retry_safe": False,
            "recovery": "Do not automatically retry the full closeout: inspect failed entries, repair them, and recover without reapplying heat.",
            "path": str(path),
        }, ensure_ascii=False) + "\n")
        return 3
    unconfirmed_ids = closeout.get("application_unconfirmed_entry_ids", [])
    if unconfirmed_ids:
        sys.stderr.write(json.dumps({
            "status": "partial_failure",
            "error": "application_unconfirmed",
            "application_unconfirmed_entry_ids": unconfirmed_ids,
            "path": str(path),
            "recovery": "Provide current application_target and plan_change_ref evidence, then record a new closeout.",
        }, ensure_ascii=False) + "\n")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
