#!/usr/bin/env python3
from __future__ import annotations

from pathlib import Path

import kb_normalize


def test_migration_tombstone_does_not_trigger_duplicate_id_rewrite(tmp_path: Path) -> None:
    live_path = tmp_path / "oc" / "main" / "kb.jsonl"
    tombstone_path = tmp_path / "oc" / "no-git" / "kb.jsonl"
    live = {"id": "same-id", "title": "live", "status": "current"}
    tombstone = {"id": "same-id", "title": "old migration", "_deleted": True}

    changed = kb_normalize._fix_duplicate_ids(
        {
            live_path: [live],
            tombstone_path: [tombstone],
        }
    )

    assert changed == 0
    assert live["id"] == "same-id"
    assert tombstone["id"] == "same-id"
    assert "previous_ids" not in tombstone


def test_live_duplicate_id_is_still_rewritten(tmp_path: Path) -> None:
    first_path = tmp_path / "oc" / "main" / "kb.jsonl"
    second_path = tmp_path / "oc" / "other" / "kb.jsonl"
    first = {"id": "same-id", "title": "first", "status": "current"}
    second = {"id": "same-id", "title": "second", "status": "current"}

    changed = kb_normalize._fix_duplicate_ids(
        {
            first_path: [first],
            second_path: [second],
        }
    )

    assert changed == 1
    assert first["id"] == "same-id"
    assert second["id"] != "same-id"
    assert second["previous_ids"] == ["same-id"]
