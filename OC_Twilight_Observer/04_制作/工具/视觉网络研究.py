#!/usr/bin/env python3
"""Fetch auditable, allow-listed image-generation research sources.

This is a research stage, not a model call.  It never edits a PromptPackage,
target lock, or READY state.  A receipt with ``prompt_impact=none`` is the
only result that can be attached to a generation task without starting a new
prompt compilation/version.
"""

from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RECEIPT_SCHEMA_V1 = "twilight.visual-network-research/v1"
RECEIPT_SCHEMA_V2 = "twilight.visual-network-research/v2"
RECEIPT_SCHEMA_V3 = "twilight.visual-network-research/v3"
RECEIPT_SCHEMA = RECEIPT_SCHEMA_V3
SUPPORTED_RECEIPT_SCHEMAS = {RECEIPT_SCHEMA_V1, RECEIPT_SCHEMA_V2, RECEIPT_SCHEMA_V3}
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 2
ALLOWED_EXACT_HOSTS = {
    "developers.openai.com",
    "platform.openai.com",
    "cookbook.openai.com",
    "openai.com",
    "ai.google.dev",
    "cloud.google.com",
}
ALLOWED_GITHUB_REPOSITORIES = {
    "/openai/openai-agents-python",
    "/openai/openai-cookbook",
    "/openai/openai-python",
    "/google-gemini/cookbook",
    "/Comfy-Org/ComfyUI",
    "/huggingface/diffusers",
    "/lllyasviel/ControlNet",
    "/tencent-ailab/IP-Adapter",
    "/Acly/krita-ai-diffusion",
    "/langchain-ai/langgraph",
    "/temporalio/temporal",
}
GITHUB_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class ResearchError(RuntimeError):
    """Research input or receipt is unsafe."""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest().upper()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def project_relative(path: Path, root: Path = PROJECT_ROOT) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError as exc:
        raise ResearchError(f"路径不在项目目录内：{path}") from exc


def validate_research_url(raw: str) -> str:
    parsed = urlparse(raw.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise ResearchError("研究 URL 必须是 https 且包含主机名。")
    if parsed.username or parsed.password:
        raise ResearchError("研究 URL 不得包含用户名或密码。")
    host = parsed.hostname.casefold().rstrip(".")
    if host in ALLOWED_EXACT_HOSTS:
        return raw.strip()
    if host == "github.com":
        path = parsed.path.rstrip("/").casefold()
        if any(
            path == repository.casefold() or path.startswith(repository.casefold() + "/")
            for repository in ALLOWED_GITHUB_REPOSITORIES
        ):
            return raw.strip()
    raise ResearchError(
        f"研究 URL 不在官方白名单：{host}；只允许官方文档和受限的官方 GitHub 路径。"
    )


def source_kind(url: str) -> str:
    parsed = urlparse(url)
    return "github-repository" if parsed.hostname and parsed.hostname.casefold() == "github.com" else "official-document"


def github_source_metadata(url: str) -> dict[str, Any] | None:
    """Return repository/ref/path identity; a GitHub URL is stable only when ref is pinned."""

    parsed = urlparse(url)
    if parsed.hostname is None or parsed.hostname.casefold() != "github.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    repository = f"{parts[0]}/{parts[1]}"
    ref: str | None = None
    source_path: str | None = None
    if len(parts) >= 4 and parts[2] in {"tree", "blob", "commit", "commits"}:
        ref = parts[3]
        source_path = "/".join(parts[4:]) or None
    pinned = ref is not None and bool(ref)
    commit = ref if ref and GITHUB_COMMIT_RE.fullmatch(ref) else None
    tag = ref if ref and commit is None else None
    return {
        "repository": repository,
        "ref": ref,
        "commit": commit,
        "tag": tag,
        "source_path": source_path,
        "pinned": pinned,
    }


def source_identity(source: dict[str, Any]) -> str:
    """Use repository/path identity so a pinned commit update is a change, not add/remove noise."""

    github = github_source_metadata(str(source.get("final_url") or source.get("url") or ""))
    if github:
        return f"github:{github['repository']}:{github.get('source_path') or '<root>'}"
    return str(source.get("final_url") or source.get("url") or "").rstrip("/")


def section_hashes(content: bytes, content_type: str, source_path: str | None = None) -> list[dict[str, str]]:
    """Create mechanical section fingerprints for change review; these are not semantic claims."""

    decoded = content.decode("utf-8", errors="replace")
    sections: list[tuple[str, str]] = []
    if "html" not in content_type.casefold() and not "<html" in decoded[:1000].casefold():
        matches = list(re.finditer(r"(?m)^#{1,6}\s+(.+?)\s*$", decoded))
        for index, match in enumerate(matches):
            heading = re.sub(r"\s+", " ", match.group(1)).strip()
            end = matches[index + 1].start() if index + 1 < len(matches) else len(decoded)
            body = re.sub(r"\s+", " ", decoded[match.start():end]).strip()
            sections.append((heading, body))
    if not sections:
        summary = extract_summary(content, content_type)
        headings = [item.strip() for item in summary["headings"].split("|") if item.strip()]
        for heading in headings:
            sections.append((heading, heading))
        if not sections:
            label = source_path or "document"
            sections.append((label, summary["mechanical_excerpt"]))
    return [
        {"section": label[:240], "sha256": sha256_bytes(body.encode("utf-8"))}
        for label, body in sections[:64]
    ]


def compare_section_hashes(
    previous: dict[str, Any] | None,
    current: dict[str, Any],
) -> list[dict[str, str | None]]:
    previous_by_section = {
        str(item.get("section")): str(item.get("sha256")).upper()
        for item in (previous or {}).get("section_hashes", [])
        if isinstance(item, dict) and item.get("section")
    }
    current_by_section = {
        str(item.get("section")): str(item.get("sha256")).upper()
        for item in current.get("section_hashes", [])
        if isinstance(item, dict) and item.get("section")
    }
    changes: list[dict[str, str | None]] = []
    for section in sorted(set(previous_by_section) | set(current_by_section)):
        before = previous_by_section.get(section)
        after = current_by_section.get(section)
        changes.append(
            {
                "section": section,
                "change": "added" if before is None else ("removed" if after is None else ("unchanged" if before == after else "changed")),
                "previous_sha256": before,
                "current_sha256": after,
            }
        )
    return changes


def _load_baseline_receipt(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ResearchError(f"无法读取网络研究基线回执：{path}") from exc
    if not isinstance(value, dict) or value.get("schema") not in SUPPORTED_RECEIPT_SCHEMAS:
        raise ResearchError(f"网络研究基线回执 schema 无效：{path}")
    return value


def compare_source_hashes(
    previous_receipt: dict[str, Any] | None,
    current_sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compare source content without treating a changed page as a prompt update."""

    previous_by_identity: dict[str, dict[str, Any]] = {}
    if previous_receipt:
        for source in previous_receipt.get("sources", []):
            if not isinstance(source, dict):
                continue
            key = source_identity(source)
            if key:
                previous_by_identity[key] = source

    changes: list[dict[str, Any]] = []
    current_identities: set[str] = set()
    for source in current_sources:
        key = source_identity(source)
        current_identities.add(key)
        previous = previous_by_identity.get(key)
        current_sha = str(source.get("content_sha256") or "").upper()
        previous_sha = str(previous.get("content_sha256") or "").upper() if previous else None
        changes.append(
            {
                "url": str(source.get("final_url") or source.get("url") or "").rstrip("/"),
                "source_identity": key,
                "change": "added" if previous is None else ("unchanged" if previous_sha == current_sha else "changed"),
                "previous_sha256": previous_sha,
                "current_sha256": current_sha,
                "previous_ref": (github_source_metadata(str(previous.get("final_url") or previous.get("url") or "")) or {}).get("ref") if previous else None,
                "current_ref": (github_source_metadata(str(source.get("final_url") or source.get("url") or "")) or {}).get("ref"),
                "section_changes": compare_section_hashes(previous, source),
            }
        )
    for key, previous in previous_by_identity.items():
        if key not in current_identities:
            changes.append(
                {
                    "url": str(previous.get("final_url") or previous.get("url") or "").rstrip("/"),
                    "source_identity": key,
                    "change": "removed",
                    "previous_sha256": str(previous.get("content_sha256") or "").upper() or None,
                    "current_sha256": None,
                    "previous_ref": (github_source_metadata(str(previous.get("final_url") or previous.get("url") or "")) or {}).get("ref"),
                    "current_ref": None,
                    "section_changes": compare_section_hashes(previous, {}),
                }
            )
    return sorted(changes, key=lambda item: str(item.get("url") or ""))


class _VisibleTextParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.heading_parts: list[str] = []
        self.text_parts: list[str] = []
        self._title_depth = 0
        self._heading_depth = 0
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        if tag in {"script", "style", "noscript", "svg"}:
            self._ignored_depth += 1
        elif tag == "title":
            self._title_depth += 1
        elif tag in {"h1", "h2", "h3"}:
            self._heading_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if tag in {"script", "style", "noscript", "svg"} and self._ignored_depth:
            self._ignored_depth -= 1
        elif tag == "title" and self._title_depth:
            self._title_depth -= 1
        elif tag in {"h1", "h2", "h3"} and self._heading_depth:
            self._heading_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        normalized = re.sub(r"\s+", " ", data).strip()
        if not normalized:
            return
        self.text_parts.append(normalized)
        if self._title_depth:
            self.title_parts.append(normalized)
        if self._heading_depth:
            self.heading_parts.append(normalized)


def extract_summary(content: bytes, content_type: str) -> dict[str, str]:
    decoded = content.decode("utf-8", errors="replace")
    parser = _VisibleTextParser()
    if "html" in content_type.casefold() or "<html" in decoded[:1000].casefold():
        try:
            parser.feed(decoded)
            title = " ".join(parser.title_parts).strip()
            headings = " | ".join(parser.heading_parts[:3]).strip()
            visible = " ".join(parser.text_parts)
        except Exception:
            title, headings, visible = "", "", decoded
    else:
        title, headings, visible = "", "", re.sub(r"\s+", " ", decoded).strip()
    excerpt = visible[:600]
    return {
        "title": title[:240],
        "headings": headings[:600],
        "mechanical_excerpt": excerpt,
    }


def _fetch_one(url: str, session: requests.Session) -> tuple[dict[str, Any], bytes]:
    current = validate_research_url(url)
    redirects = 0
    while True:
        fetched_at = now_iso()
        response = session.get(
            current,
            timeout=(10, 30),
            allow_redirects=False,
            headers={"User-Agent": "OC-Twilight-Observer/visual-research"},
        )
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")
            if not location or redirects >= MAX_REDIRECTS:
                raise ResearchError(f"研究 URL 重定向超出白名单预算：{current}")
            current = validate_research_url(urljoin(current, location))
            redirects += 1
            continue
        content_type = response.headers.get("Content-Type", "")
        body = response.content
        if len(body) > MAX_SOURCE_BYTES:
            raise ResearchError(f"研究源超过 {MAX_SOURCE_BYTES} 字节上限：{current}")
        if response.status_code >= 400:
            raise ResearchError(f"研究源返回 HTTP {response.status_code}：{current}")
        summary = extract_summary(body, content_type)
        github = github_source_metadata(current)
        if RECEIPT_SCHEMA == RECEIPT_SCHEMA_V3 and github and not github["pinned"]:
            raise ResearchError(
                "v3 网络研究要求 GitHub URL 固定到 commit 或 tag；"
                f"当前未固定：{current}"
            )
        kind = source_kind(current)
        record = {
            "url": url,
            "final_url": current,
            "source_kind": kind,
            "fetched_at": fetched_at,
            "status_code": response.status_code,
            "content_type": content_type.split(";", 1)[0].strip().casefold(),
            "content_bytes": len(body),
            "content_sha256": sha256_bytes(body),
            "redirect_count": redirects,
            "summary": summary,
            "source_path": github.get("source_path") if github else None,
            "github_repository": github.get("repository") if github else None,
            "github_ref": github.get("ref") if github else None,
            "github_commit": github.get("commit") if github else None,
            "github_tag": github.get("tag") if github else None,
            "github_pinned": github.get("pinned") if github else None,
            "section_hashes": section_hashes(body, content_type, github.get("source_path") if github else None),
            "evidence_kind": "github-upstream" if kind == "github-repository" else "official-documentation",
            "verification_status": "mechanically-fetched",
            "adoption_status": "not-adopted",
        }
        return record, body


def build_receipt(
    urls: list[str],
    *,
    scope_anchors: list[str],
    purpose: str,
    prompt_impact: str,
    snapshot_dir: Path | None,
    baseline_receipt: Path | None = None,
) -> dict[str, Any]:
    if not urls:
        raise ResearchError("至少提供一个 --url。")
    if prompt_impact not in {"none", "pending_manual_compilation"}:
        raise ResearchError("prompt_impact 只能是 none 或 pending_manual_compilation。")
    session = requests.Session()
    sources: list[dict[str, Any]] = []
    try:
        for index, url in enumerate(urls, 1):
            record, body = _fetch_one(url, session)
            if snapshot_dir is not None:
                snapshot_dir.mkdir(parents=True, exist_ok=True)
                snapshot = snapshot_dir / f"source-{index:02d}-{record['content_sha256'][:16]}.bin"
                snapshot.write_bytes(body)
                record["snapshot"] = project_relative(snapshot)
            sources.append(record)
    finally:
        session.close()
    baseline = _load_baseline_receipt(baseline_receipt)
    source_changes = compare_source_hashes(baseline, sources)
    impact_review = {
        "status": "not_required" if prompt_impact == "none" else "pending",
        "decision": "no-auto-change" if prompt_impact == "none" else "manual-compilation-required",
        "reviewer": None,
        "reviewed_at": None,
        "notes": "研究回执不能直接修改 PromptPackage、目标锁或 READY 状态。",
    }
    return {
        "schema": RECEIPT_SCHEMA,
        "research_revision": "v3",
        "research_id": uuid.uuid4().hex,
        "purpose": purpose,
        "created_at": now_iso(),
        "scope_anchors": list(dict.fromkeys(anchor.strip() for anchor in scope_anchors if anchor.strip())),
        "prompt_impact": prompt_impact,
        "allowed_hosts": sorted(ALLOWED_EXACT_HOSTS | {"github.com (restricted repositories)"}),
        "baseline_research_id": baseline.get("research_id") if baseline else None,
        "source_changes": source_changes,
        "impact_review": impact_review,
        "sources": sources,
        "conclusions": [
            "本回执只证明白名单来源已被读取并保存内容哈希；不证明代理模型能力与官方文档完全一致。",
            "GitHub 来源必须固定到 commit 或 tag，并记录 repository、ref、source_path 与章节级机械哈希。",
            "evidence_kind、verification_status 和 adoption_status 只表达证据处理状态，不把上游文档自动升级为代理实测事实。",
            "研究结果不得直接改写当前目标锁、PromptPackage 或 READY 状态。",
        ],
    }


def validate_receipt(
    root: Path,
    receipt_path: Path,
    *,
    expected_sha256: str | None = None,
    max_age_hours: int = 168,
    current_time: datetime | None = None,
    required_anchors: list[str] | None = None,
) -> dict[str, Any]:
    if not receipt_path.is_file():
        raise ResearchError(f"网络研究回执不存在：{receipt_path}")
    if expected_sha256 and sha256_file(receipt_path) != expected_sha256.upper():
        raise ResearchError("网络研究回执 SHA-256 与任务绑定不一致。")
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ResearchError(f"无法读取网络研究回执：{receipt_path}") from exc
    if not isinstance(receipt, dict) or receipt.get("schema") not in SUPPORTED_RECEIPT_SCHEMAS:
        raise ResearchError("网络研究回执 schema 无效。")
    is_v2 = receipt.get("schema") == RECEIPT_SCHEMA_V2
    is_v3 = receipt.get("schema") == RECEIPT_SCHEMA_V3
    if is_v2 or is_v3:
        expected_revision = "v3" if is_v3 else "v2"
        if receipt.get("research_revision") != expected_revision:
            raise ResearchError(f"{expected_revision} 网络研究回执缺少 research_revision={expected_revision}。")
        source_changes = receipt.get("source_changes")
        if not isinstance(source_changes, list):
            raise ResearchError("v2 网络研究回执缺少 source_changes。")
        for change in source_changes:
            if not isinstance(change, dict) or change.get("change") not in {
                "added",
                "changed",
                "unchanged",
                "removed",
            }:
                raise ResearchError("v2 source_changes 含有无效变化类型。")
            if not isinstance(change.get("url"), str) or not change["url"]:
                raise ResearchError("v2 source_changes 缺少 URL。")
            for key in ("previous_sha256", "current_sha256"):
                value = change.get(key)
                if value is not None and re.fullmatch(r"[A-Fa-f0-9]{64}", str(value)) is None:
                    raise ResearchError(f"v2 source_changes.{key} 不是有效 SHA-256。")
            if is_v3:
                if not isinstance(change.get("source_identity"), str) or not change["source_identity"]:
                    raise ResearchError("v3 source_changes 缺少 source_identity。")
                section_changes = change.get("section_changes")
                if not isinstance(section_changes, list):
                    raise ResearchError("v3 source_changes 缺少 section_changes。")
                for section in section_changes:
                    if (
                        not isinstance(section, dict)
                        or not isinstance(section.get("section"), str)
                        or section.get("change") not in {"added", "changed", "unchanged", "removed"}
                    ):
                        raise ResearchError("v3 section_changes 格式无效。")
        impact_review = receipt.get("impact_review")
        if not isinstance(impact_review, dict):
            raise ResearchError("v2 网络研究回执缺少 impact_review。")
        if impact_review.get("status") not in {"not_required", "pending", "approved"}:
            raise ResearchError("v2 impact_review.status 无效。")
        if impact_review.get("status") == "pending" and receipt.get("prompt_impact") == "none":
            raise ResearchError("prompt_impact=none 不能保留 pending 人工影响状态。")
    sources = receipt.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ResearchError("网络研究回执 sources 不能为空。")
    for source in sources:
        if not isinstance(source, dict):
            raise ResearchError("网络研究回执 source 格式无效。")
        final_url = str(source.get("final_url") or source.get("url") or "")
        validate_research_url(final_url)
        if not re.fullmatch(r"[A-Fa-f0-9]{64}", str(source.get("content_sha256") or "")):
            raise ResearchError("网络研究 source 缺少有效 content_sha256。")
        if is_v2:
            expected_kind = source_kind(final_url)
            if source.get("source_kind") != expected_kind:
                raise ResearchError(
                    f"v2 网络研究 source_kind 与 URL 不一致：应为 {expected_kind}。"
                )
        if is_v3:
            expected_kind = source_kind(final_url)
            if source.get("source_kind") != expected_kind:
                raise ResearchError(
                    f"v3 网络研究 source_kind 与 URL 不一致：应为 {expected_kind}。"
                )
            expected_evidence_kind = (
                "github-upstream" if expected_kind == "github-repository" else "official-documentation"
            )
            if source.get("evidence_kind") != expected_evidence_kind:
                raise ResearchError(
                    f"v3 网络研究 evidence_kind 与来源不一致：应为 {expected_evidence_kind}。"
                )
            if source.get("verification_status") not in {
                "unverified",
                "mechanically-fetched",
                "verified-local",
                "verified-proxy",
            }:
                raise ResearchError("v3 网络研究 verification_status 无效。")
            if source.get("adoption_status") not in {"not-adopted", "candidate", "adopted"}:
                raise ResearchError("v3 网络研究 adoption_status 无效。")
            section_records = source.get("section_hashes")
            if not isinstance(section_records, list) or not section_records:
                raise ResearchError("v3 网络研究 source 缺少 section_hashes。")
            for section in section_records:
                if (
                    not isinstance(section, dict)
                    or not isinstance(section.get("section"), str)
                    or not section["section"]
                    or re.fullmatch(r"[A-Fa-f0-9]{64}", str(section.get("sha256") or "")) is None
                ):
                    raise ResearchError("v3 网络研究 section_hashes 格式无效。")
            github = github_source_metadata(final_url)
            if expected_kind == "github-repository":
                if not github or not github["pinned"]:
                    raise ResearchError("v3 GitHub source 必须固定到 commit 或 tag。")
                if source.get("github_pinned") is not True:
                    raise ResearchError("v3 GitHub source 缺少 github_pinned=true。")
                if source.get("github_repository") != github["repository"]:
                    raise ResearchError("v3 GitHub source repository 与 URL 不一致。")
                if source.get("github_ref") != github.get("ref"):
                    raise ResearchError("v3 GitHub source ref 与 URL 不一致。")
                if source.get("github_commit") != github.get("commit"):
                    raise ResearchError("v3 GitHub source commit 与 URL 不一致。")
                if source.get("github_tag") != github.get("tag"):
                    raise ResearchError("v3 GitHub source tag 与 URL 不一致。")
                if source.get("source_path") != github.get("source_path"):
                    raise ResearchError("v3 GitHub source_path 与 URL 不一致。")
    anchors = set(required_anchors or [])
    receipt_anchors = set(str(item) for item in receipt.get("scope_anchors", []) if isinstance(item, str))
    missing = sorted(anchors - receipt_anchors)
    if missing:
        raise ResearchError(f"网络研究回执未覆盖当前 scope anchors：{missing}")
    created_raw = receipt.get("created_at")
    try:
        created = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ResearchError("网络研究回执 created_at 不是 ISO 8601。") from exc
    if created.tzinfo is None:
        raise ResearchError("网络研究回执 created_at 必须带时区。")
    now = current_time or datetime.now(timezone.utc).astimezone()
    if created > now + timedelta(minutes=5):
        raise ResearchError("网络研究回执 created_at 晚于当前时间。")
    if now - created > timedelta(hours=max_age_hours):
        raise ResearchError(f"网络研究回执已过期：最大 {max_age_hours} 小时。")
    if receipt.get("prompt_impact") != "none":
        raise ResearchError("研究结果尚未经过人工 Prompt 编译；必须先建立新版本并回到 DESIGN。")
    return receipt


def validate_task_research_gate(
    root: Path,
    task: dict[str, Any],
    *,
    enforce_freshness: bool = True,
) -> dict[str, Any] | None:
    config = task.get("network_research")
    if config is None:
        return None
    if not isinstance(config, dict):
        raise ResearchError("network_research 必须是对象。")
    required = config.get("required", False)
    if not isinstance(required, bool):
        raise ResearchError("network_research.required 必须是布尔值。")
    if not required:
        return None
    raw_path = config.get("receipt_file")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ResearchError("network_research.required=true 时必须提供 receipt_file。")
    path = Path(raw_path)
    if not path.is_absolute():
        path = root / path
    max_age = config.get("max_age_hours", 168)
    if isinstance(max_age, bool) or not isinstance(max_age, int) or not 1 <= max_age <= 720:
        raise ResearchError("network_research.max_age_hours 必须是 1–720 的整数。")
    return validate_receipt(
        root,
        path.resolve(),
        expected_sha256=str(config.get("receipt_sha256") or "") or None,
        max_age_hours=max_age if enforce_freshness else 720,
        required_anchors=[str(item) for item in task.get("current_scope_anchors", [])],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--snapshot-dir", type=Path)
    parser.add_argument("--baseline-receipt", type=Path)
    parser.add_argument("--scope-anchor", action="append", default=[])
    parser.add_argument("--purpose", default="image-generation-method-research")
    parser.add_argument(
        "--prompt-impact",
        choices=("none", "pending_manual_compilation"),
        default="none",
    )
    args = parser.parse_args()
    try:
        root = PROJECT_ROOT.resolve()
        output = args.output.resolve()
        output.relative_to(root)
        snapshot_dir = args.snapshot_dir.resolve() if args.snapshot_dir else None
        if snapshot_dir is not None:
            snapshot_dir.relative_to(root)
        baseline_receipt = args.baseline_receipt.resolve() if args.baseline_receipt else None
        if baseline_receipt is not None:
            baseline_receipt.relative_to(root)
        receipt = build_receipt(
            args.url,
            scope_anchors=args.scope_anchor,
            purpose=args.purpose,
            prompt_impact=args.prompt_impact,
            snapshot_dir=snapshot_dir,
            baseline_receipt=baseline_receipt,
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="")
        print(json.dumps({"status": "ok", "receipt": project_relative(output), "sha256": sha256_file(output)}, ensure_ascii=False))
        return 0
    except (ResearchError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
