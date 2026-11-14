#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import json
from pathlib import Path

import kb_evidence_path_audit


def test_normalizes_workspace_absolute_and_backslash_paths() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        evidence = workspace / "OC_Twilight_Observer" / "审核" / "通过.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("ok", encoding="utf-8")
        result = kb_evidence_path_audit.normalize_source(
            str(evidence).replace("/", "\\"), workspace
        )
        assert result["status"] == "changed"
        assert result["candidate"] == "OC_Twilight_Observer/审核/通过.md"
        assert result["exists"] is True


def test_leaves_existing_relative_posix_path_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        evidence = workspace / "evidence.md"
        evidence.write_text("ok", encoding="utf-8")
        result = kb_evidence_path_audit.normalize_source("evidence.md", workspace)
        assert result["status"] == "unchanged"
        assert result["candidate"] == "evidence.md"


def test_does_not_guess_missing_source() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        result = kb_evidence_path_audit.normalize_source(
            "OC_Twilight_Observer/审核/不存在_v123.md", Path(temp_dir)
        )
        assert result["status"] == "unresolved"
        assert result["changed"] is False


def test_adds_project_prefix_only_when_unique_candidate_exists() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        evidence = workspace / "OC_Twilight_Observer" / "临时文件" / "证据.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("ok", encoding="utf-8")
        result = kb_evidence_path_audit.normalize_source("临时文件/证据.md", workspace)
        assert result["status"] == "changed"
        assert result["candidate"] == "OC_Twilight_Observer/临时文件/证据.md"

        absolute_result = kb_evidence_path_audit.normalize_source(
            str(workspace / "临时文件" / "证据.md"), workspace
        )
        assert absolute_result["status"] == "changed"
        assert absolute_result["candidate"] == "OC_Twilight_Observer/临时文件/证据.md"


def test_audit_marks_record_with_missing_source_non_changeable() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base = Path(temp_dir)
        root = base / "storage" / "repos"
        workspace = base / "workspace"
        good = workspace / "good.md"
        good.parent.mkdir(parents=True)
        good.write_text("ok", encoding="utf-8")
        kb = root / "oc" / "main" / "kb.jsonl"
        kb.parent.mkdir(parents=True)
        kb.write_text(
            json.dumps(
                {
                    "id": "entry",
                    "workspace_dir": str(workspace),
                    "source_paths": [str(good).replace("/", "\\"), "missing.md"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        report = kb_evidence_path_audit.audit(root)
        assert report["records_with_unresolved_sources"] == 1
        assert report["records_changeable"] == 0


def main() -> int:
    tests = [
        test_normalizes_workspace_absolute_and_backslash_paths,
        test_leaves_existing_relative_posix_path_unchanged,
        test_does_not_guess_missing_source,
        test_adds_project_prefix_only_when_unique_candidate_exists,
        test_audit_marks_record_with_missing_source_non_changeable,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print("kb_evidence_path_audit tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
