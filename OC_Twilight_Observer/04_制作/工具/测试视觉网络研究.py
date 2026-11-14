#!/usr/bin/env python3
"""Regression tests for allow-listed visual network research."""

from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from 视觉网络研究 import (
    ResearchError,
    compare_source_hashes,
    github_source_metadata,
    sha256_file,
    section_hashes,
    validate_receipt,
    validate_research_url,
)


class VisualNetworkResearchTests(unittest.TestCase):
    def test_only_official_hosts_and_restricted_github_are_allowed(self) -> None:
        self.assertEqual(
            validate_research_url("https://developers.openai.com/api/docs/guides/images"),
            "https://developers.openai.com/api/docs/guides/images",
        )
        self.assertEqual(
            validate_research_url("https://github.com/openai/openai-python"),
            "https://github.com/openai/openai-python",
        )
        with self.assertRaises(ResearchError):
            validate_research_url("https://example.com/image-generation")
        with self.assertRaises(ResearchError):
            validate_research_url("https://github.com/someone-else/project")

    def test_known_open_source_candidates_are_allow_listed_without_clone_access(self) -> None:
        self.assertEqual(
            validate_research_url("https://github.com/Comfy-Org/ComfyUI"),
            "https://github.com/Comfy-Org/ComfyUI",
        )
        with self.assertRaises(ResearchError):
            validate_research_url("https://github.com/Comfy-Org/another-project")

    def test_source_hash_comparison_classifies_added_changed_unchanged_and_removed(self) -> None:
        previous = {
            "schema": "twilight.visual-network-research/v1",
            "research_id": "A" * 32,
            "sources": [
                {
                    "url": "https://developers.openai.com/old",
                    "final_url": "https://developers.openai.com/old",
                    "content_sha256": "A" * 64,
                },
                {
                    "url": "https://developers.openai.com/changed",
                    "final_url": "https://developers.openai.com/changed",
                    "content_sha256": "B" * 64,
                },
                {
                    "url": "https://developers.openai.com/same",
                    "final_url": "https://developers.openai.com/same",
                    "content_sha256": "C" * 64,
                },
            ],
        }
        current = [
            {"final_url": "https://developers.openai.com/changed", "content_sha256": "D" * 64},
            {"final_url": "https://developers.openai.com/same", "content_sha256": "C" * 64},
            {"final_url": "https://developers.openai.com/new", "content_sha256": "E" * 64},
        ]
        changes = compare_source_hashes(previous, current)
        self.assertEqual(
            {item["url"]: item["change"] for item in changes},
            {
                "https://developers.openai.com/changed": "changed",
                "https://developers.openai.com/new": "added",
                "https://developers.openai.com/old": "removed",
                "https://developers.openai.com/same": "unchanged",
            },
        )

    def test_receipt_freshness_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt_path = root / "research.json"
            receipt = {
                "schema": "twilight.visual-network-research/v1",
                "research_id": "A" * 32,
                "purpose": "test",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "scope_anchors": ["PROP-TEST", "image-generation-api"],
                "prompt_impact": "none",
                "allowed_hosts": ["developers.openai.com"],
                "sources": [
                    {
                        "url": "https://developers.openai.com/api/docs/guides/images",
                        "final_url": "https://developers.openai.com/api/docs/guides/images",
                        "fetched_at": datetime.now(timezone.utc).isoformat(),
                        "status_code": 200,
                        "content_type": "text/html",
                        "content_bytes": 10,
                        "content_sha256": "B" * 64,
                        "redirect_count": 0,
                        "summary": {"title": "test", "headings": "", "mechanical_excerpt": "test"},
                    }
                ],
                "conclusions": ["test receipt"],
            }
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            self.assertEqual(
                validate_receipt(
                    root,
                    receipt_path,
                    expected_sha256=sha256_file(receipt_path),
                    max_age_hours=1,
                    required_anchors=receipt["scope_anchors"],
                )["research_id"],
                "A" * 32,
            )

            receipt["created_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(ResearchError):
                validate_receipt(root, receipt_path, max_age_hours=1)

    def test_v2_receipt_requires_explicit_no_auto_change_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt_path = root / "research-v2.json"
            now = datetime.now(timezone.utc).isoformat()
            receipt = {
                "schema": "twilight.visual-network-research/v2",
                "research_revision": "v2",
                "research_id": "C" * 32,
                "purpose": "test",
                "created_at": now,
                "scope_anchors": ["image-generation"],
                "prompt_impact": "none",
                "allowed_hosts": ["developers.openai.com"],
                "baseline_research_id": None,
                "source_changes": [
                    {
                        "url": "https://developers.openai.com/api/docs/guides/images",
                        "change": "added",
                        "previous_sha256": None,
                        "current_sha256": "B" * 64,
                    }
                ],
                "impact_review": {
                    "status": "not_required",
                    "decision": "no-auto-change",
                    "reviewer": None,
                    "reviewed_at": None,
                    "notes": "No automatic prompt change.",
                },
                "sources": [
                    {
                        "url": "https://developers.openai.com/api/docs/guides/images",
                        "final_url": "https://developers.openai.com/api/docs/guides/images",
                        "source_kind": "official-document",
                        "fetched_at": now,
                        "status_code": 200,
                        "content_type": "text/html",
                        "content_bytes": 10,
                        "content_sha256": "B" * 64,
                        "redirect_count": 0,
                        "summary": {"title": "test", "headings": "", "mechanical_excerpt": "test"},
                    }
                ],
                "conclusions": ["No automatic changes."],
            }
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            schema_path = Path(__file__).resolve().parents[1] / "协议" / "视觉生产" / "网络研究回执_v2.schema.json"
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            self.assertEqual(
                list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(receipt)),
                [],
            )
            self.assertEqual(
                validate_receipt(
                    root,
                    receipt_path,
                    expected_sha256=sha256_file(receipt_path),
                    max_age_hours=1,
                    required_anchors=["image-generation"],
                )["research_revision"],
                "v2",
            )
            receipt["impact_review"]["status"] = "pending"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(ResearchError):
                validate_receipt(root, receipt_path, max_age_hours=1)
            receipt["impact_review"]["status"] = "not_required"
            receipt["sources"][0]["source_kind"] = "github-repository"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(ResearchError):
                validate_receipt(root, receipt_path, max_age_hours=1)

    def test_v3_receipt_requires_pinned_github_revision_and_evidence_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt_path = root / "research-v3.json"
            now = datetime.now(timezone.utc).isoformat()
            commit = "10ee3f0da2ac6f93345c1204bd7bb1a2faa79ff2"
            url = f"https://github.com/openai/openai-python/blob/{commit}/README.md"
            metadata = github_source_metadata(url)
            self.assertIsNotNone(metadata)
            body = b"# Request lifecycle\n\nPinned evidence.\n"
            source = {
                "url": url,
                "final_url": url,
                "source_kind": "github-repository",
                "fetched_at": now,
                "status_code": 200,
                "content_type": "text/markdown",
                "content_bytes": len(body),
                "content_sha256": hashlib.sha256(body).hexdigest().upper(),
                "redirect_count": 0,
                "summary": {"title": "", "headings": "Request lifecycle", "mechanical_excerpt": "Pinned evidence."},
                "source_path": "README.md",
                "github_repository": "openai/openai-python",
                "github_ref": commit,
                "github_commit": commit,
                "github_tag": None,
                "github_pinned": True,
                "section_hashes": section_hashes(body, "text/markdown", "README.md"),
                "evidence_kind": "github-upstream",
                "verification_status": "mechanically-fetched",
                "adoption_status": "not-adopted",
            }
            receipt = {
                "schema": "twilight.visual-network-research/v3",
                "research_revision": "v3",
                "research_id": "D" * 32,
                "purpose": "test",
                "created_at": now,
                "scope_anchors": ["github-open-source"],
                "prompt_impact": "none",
                "allowed_hosts": ["github.com"],
                "baseline_research_id": None,
                "source_changes": [
                    {
                        "url": url,
                        "source_identity": "github:openai/openai-python:README.md",
                        "change": "added",
                        "previous_sha256": None,
                        "current_sha256": source["content_sha256"],
                        "previous_ref": None,
                        "current_ref": commit,
                        "section_changes": [],
                    }
                ],
                "impact_review": {
                    "status": "not_required",
                    "decision": "no-auto-change",
                    "reviewer": None,
                    "reviewed_at": None,
                    "notes": "No automatic prompt change.",
                },
                "sources": [source],
                "conclusions": ["Pinned source only."],
            }
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            schema_path = Path(__file__).resolve().parents[1] / "协议" / "视觉生产" / "网络研究回执_v3.schema.json"
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            errors = list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(receipt))
            self.assertEqual(errors, [])
            self.assertEqual(
                validate_receipt(
                    root,
                    receipt_path,
                    expected_sha256=sha256_file(receipt_path),
                    max_age_hours=1,
                    required_anchors=["github-open-source"],
                )["research_revision"],
                "v3",
            )
            receipt["sources"][0]["github_pinned"] = False
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(ResearchError):
                validate_receipt(root, receipt_path, max_age_hours=1)


if __name__ == "__main__":
    raise SystemExit(unittest.main())
