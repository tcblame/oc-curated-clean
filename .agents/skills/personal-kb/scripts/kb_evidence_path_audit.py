#!/usr/bin/env python3
"""Audit and safely normalize durable KB evidence paths.

The durable KB is updated only through ``kb_update.py``.  This command is a
read-only report by default; ``--apply`` writes only deterministic path
normalizations whose resolved file still exists and then asks the official
update command to refresh evidence snapshots and revisions.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _active_records(root: Path) -> list[dict[str, Any]]:
    repos = root / "repos" if root.name != "repos" else root
    records: list[dict[str, Any]] = []
    for path in sorted(repos.rglob("kb.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("_deleted") or entry.get("_archived"):
                continue
            entry["_kb_path"] = str(path)
            entry["_line_number"] = line_number
            records.append(entry)
    return records


def _workspace(entry: dict[str, Any], fallback: Path) -> Path:
    value = str(entry.get("workspace_dir") or "").strip()
    path = Path(value).expanduser() if value else fallback
    if not path.is_absolute():
        path = fallback / path
    return path.resolve(strict=False)


def normalize_source(source: str, workspace: Path) -> dict[str, Any]:
    """Return a deterministic candidate without guessing alternate files."""
    original = str(source or "").strip()
    normalized = original.replace("\\", "/")
    candidate: Path | None = None
    reason = ""

    if WINDOWS_ABSOLUTE_RE.match(normalized):
        reason = "windows_absolute_path_cannot_be_resolved_on_this_host"
    else:
        raw_path = Path(normalized).expanduser()
        candidates = [raw_path if raw_path.is_absolute() else workspace / raw_path]
        # Older records sometimes omitted the project directory while keeping
        # the rest of the path.  Add that prefix only when the direct lookup
        # is absent and exactly one deterministic candidate exists.
        if not candidates[0].exists():
            if raw_path.is_absolute():
                try:
                    workspace_relative = raw_path.resolve(strict=False).relative_to(workspace)
                except ValueError:
                    workspace_relative = None
                if workspace_relative is not None:
                    candidates.append(workspace / "OC_Twilight_Observer" / workspace_relative)
            else:
                candidates.append(workspace / "OC_Twilight_Observer" / raw_path)
        existing = [item.resolve(strict=False) for item in candidates if item.exists()]
        if len(existing) == 1:
            candidate = existing[0]
            try:
                canonical = candidate.relative_to(workspace).as_posix()
            except ValueError:
                canonical = candidate.as_posix()
            return {
                "source": original,
                "candidate": canonical,
                "resolved_path": str(candidate),
                "exists": True,
                "changed": canonical != original,
                "status": "changed" if canonical != original else "unchanged",
            }
        if len(existing) > 1:
            reason = "ambiguous_multiple_existing_candidates"
        else:
            reason = "source_not_found"

    return {
        "source": original,
        "candidate": normalized if normalized != original else "",
        "resolved_path": str(candidate) if candidate is not None else "",
        "exists": False,
        "changed": False,
        "status": "unresolved",
        "reason": reason,
    }


def audit(root: Path) -> dict[str, Any]:
    records = _active_records(root)
    rows: list[dict[str, Any]] = []
    changeable = 0
    unresolved = 0
    sources_total = 0
    sources_resolved = 0
    for entry in records:
        sources = entry.get("source_paths") if isinstance(entry.get("source_paths"), list) else []
        workspace = _workspace(entry, root.parent.parent)
        source_rows = [normalize_source(str(source), workspace) for source in sources]
        sources_total += len(source_rows)
        sources_resolved += sum(1 for item in source_rows if item["exists"])
        if any(item["status"] == "unresolved" for item in source_rows):
            unresolved += 1
        if any(item["changed"] for item in source_rows) and not any(
            item["status"] == "unresolved" for item in source_rows
        ):
            changeable += 1
        rows.append(
            {
                "id": str(entry.get("id") or ""),
                "title": str(entry.get("title") or ""),
                "record_rev": str(entry.get("record_rev") or ""),
                "repo": str(entry.get("repo") or ""),
                "branch": str(entry.get("branch") or ""),
                "workspace_dir": str(workspace),
                "kb_path": entry.get("_kb_path"),
                "line_number": entry.get("_line_number"),
                "sources": source_rows,
                "can_apply": bool(source_rows)
                and any(item["changed"] for item in source_rows)
                and not any(item["status"] == "unresolved" for item in source_rows),
            }
        )
    return {
        "root": str(root),
        "records": len(records),
        "sources_total": sources_total,
        "sources_resolved": sources_resolved,
        "records_changeable": changeable,
        "records_with_unresolved_sources": unresolved,
        "rows": rows,
    }


def _apply_row(row: dict[str, Any], *, script_path: Path, python: str, cwd: Path) -> dict[str, Any]:
    new_sources = [str(item["candidate"]) for item in row["sources"]]
    payload = json.dumps({"source_paths": new_sources}, ensure_ascii=False, separators=(",", ":"))
    command = [
        python,
        str(script_path),
        "update",
        row["id"],
        "--expected-rev",
        row["record_rev"],
        "--json",
        payload,
        "--refresh-evidence",
        "--repo",
        row["repo"],
        "--branch",
        row["branch"],
    ]
    completed = subprocess.run(command, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8")
    return {
        "id": row["id"],
        "returncode": completed.returncode,
        "stdout": (completed.stdout or "").strip(),
        "stderr": (completed.stderr or "").strip(),
    }


def apply_changes(report: dict[str, Any], *, script_path: Path, python: str, cwd: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row in report["rows"]:
        if not row.get("can_apply"):
            continue
        results.append(_apply_row(row, script_path=script_path, python=python, cwd=cwd))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit deterministic Personal KB evidence path normalizations.")
    parser.add_argument("--root", required=True, help="Personal KB storage root or repos directory")
    parser.add_argument("--apply", action="store_true", help="Apply only deterministic existing-path normalizations")
    parser.add_argument("--python", default=sys.executable, help="Python executable for the official kb_update.py")
    parser.add_argument(
        "--update-script",
        default=str(Path(__file__).with_name("kb_update.py")),
        help="Official kb_update.py path",
    )
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve(strict=False)
    report = audit(root)
    if args.apply:
        report["applied"] = apply_changes(
            report,
            script_path=Path(args.update_script).expanduser().resolve(strict=False),
            python=str(args.python),
            cwd=Path.cwd(),
        )
        report["apply_ok"] = all(item["returncode"] == 0 for item in report["applied"])
        return_code = 0 if report["apply_ok"] else 2
    else:
        report["applied"] = []
        report["apply_ok"] = None
        return_code = 0
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
