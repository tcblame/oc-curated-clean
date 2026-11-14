#!/usr/bin/env python3
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile

import kb_adoption
import kb_evidence
import kb_migrate
import kb_smoke_test


def _entry() -> dict:
    entry = {
        "id": "entry-1",
        "record_uid": "record-entry-1",
        "schema_version": 3,
        "kind": "implementation",
        "repo": "demo",
        "branch": "no-git",
        "title": "stable conclusion",
        "story": "bucket movement must not change semantics",
        "used_count": 2,
        "evidence_snapshots": [{"type": "file", "source_path": "proof.txt", "sha256": "A" * 64}],
    }
    kb_evidence.apply_record_identity(entry)
    return entry


def test_prepare_migration_preserves_identity_and_semantic_revision() -> None:
    source = _entry()
    source_semantic = source["semantic_rev"]
    migrated = kb_migrate.prepare_migrated_entry(
        deepcopy(source),
        to_repo="demo",
        to_branch="main",
        from_location="demo/no-git",
        confidence=1.0,
        reason="correct bucket",
        migrated_at="2026-08-05T12:00:00+08:00",
    )
    assert migrated["record_uid"] == source["record_uid"]
    assert migrated["semantic_rev"] == source_semantic
    assert migrated["record_rev"] == source_semantic
    assert migrated["heat_penalty"] == 0.95
    assert migrated["metadata"]["heat_penalty"] == 0.95


def test_migration_heat_penalty_recovers_after_three_post_migration_uses() -> None:
    entry = kb_migrate.prepare_migrated_entry(
        _entry(),
        to_repo="demo",
        to_branch="main",
        from_location="demo/no-git",
        confidence=1.0,
        reason="correct bucket",
        migrated_at="2026-08-05T12:00:00+08:00",
    )
    stats = {
        "entry-1": {
            "heated_count": 5,
            "heat_timestamps": [
                "2026-08-04T12:00:00+08:00",
                "2026-08-05T12:01:00+08:00",
                "2026-08-05T12:02:00+08:00",
            ],
        }
    }
    assert kb_adoption.effective_heat_penalty(entry, stats) == 0.95
    stats["entry-1"]["heat_timestamps"].append("2026-08-05T12:03:00+08:00")
    assert kb_adoption.effective_heat_penalty(entry, stats) == 1.0


def test_smoke_duplicate_check_ignores_migration_tombstone() -> None:
    live = _entry()
    tombstone = deepcopy(live)
    tombstone["_deleted"] = True
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        source = root / "demo" / "no-git" / "kb.jsonl"
        target = root / "demo" / "main" / "kb.jsonl"
        source.parent.mkdir(parents=True)
        target.parent.mkdir(parents=True)
        source.write_text(json.dumps(tombstone) + "\n", encoding="utf-8")
        target.write_text(json.dumps(live) + "\n", encoding="utf-8")

        original_get_kb_root = kb_smoke_test.get_kb_root
        kb_smoke_test.get_kb_root = lambda: root
        try:
            assert kb_smoke_test.check_storage_schema() is True
            source.write_text(json.dumps(live) + "\n", encoding="utf-8")
            assert kb_smoke_test.check_storage_schema() is False
        finally:
            kb_smoke_test.get_kb_root = original_get_kb_root


def main() -> int:
    tests = [
        test_prepare_migration_preserves_identity_and_semantic_revision,
        test_migration_heat_penalty_recovers_after_three_post_migration_uses,
        test_smoke_duplicate_check_ignores_migration_tombstone,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("kb_migrate tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
