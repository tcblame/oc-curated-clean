#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


REVISION_EXCLUDED_FIELDS = frozenset(
    {
        "record_rev",
        "semantic_rev",
        "evidence_rev",
        "used_count",
        "last_used_ts",
        "heat_penalty",
    }
)
SEMANTIC_REVISION_EXCLUDED_FIELDS = frozenset(
    {
        *REVISION_EXCLUDED_FIELDS,
        "id",
        "record_uid",
        "previous_ids",
        "repo",
        "branch",
        "branch_dir",
        "bucket_path",
        "workspace_dir",
        "source_paths",
        "key_files",
        "evidence_refs",
        "evidence_snapshots",
        "metadata",
        "schema_version",
        "ts",
        "updated_ts",
        "verified_at",
        "verification_scope",
        "evidence_anchors",
        "_deleted",
        "_archived",
        "deleted_ts",
        "deletion_reason",
        "archived_ts",
        "archive_reason",
    }
)
SEMANTIC_METADATA_EXCLUDED_FIELDS = frozenset(
    {
        "location_source",
        "migrated_from",
        "migrated_at",
        "migration_confidence",
        "migration_reason",
        "verified",
        "used_count_after_migration",
        "heat_penalty",
        "heat_recovery_after_uses",
    }
)
EVIDENCE_REVISION_FIELDS = frozenset(
    {
        "workspace_dir",
        "source_paths",
        "key_files",
        "evidence_refs",
        "evidence_snapshots",
        "evidence_anchors",
        "evidence_level",
        "authority",
        "verified_at",
        "verification_scope",
    }
)
FRESHNESS_STATES = frozenset(
    {
        "fresh",
        "fresh_worktree",
        "needs_recheck",
        "dirty_worktree",
        "diverged",
        "unresolvable",
        "conflicted",
        "legacy_unverified",
        "not_snapshotted",
    }
)


def _run_git(repo: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def canonical_entry_revision(entry: dict[str, Any]) -> str:
    """Compatibility alias for the stable semantic revision."""
    return canonical_semantic_revision(entry)


def _canonical_hash(value: dict[str, Any]) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def canonical_semantic_revision(entry: dict[str, Any]) -> str:
    """Hash reusable meaning without bucket, evidence, or telemetry coordinates."""
    canonical: dict[str, Any] = {}
    for key, value in entry.items():
        if key in SEMANTIC_REVISION_EXCLUDED_FIELDS:
            continue
        if key == "metadata" and isinstance(value, dict):
            filtered = {
                metadata_key: metadata_value
                for metadata_key, metadata_value in value.items()
                if metadata_key not in SEMANTIC_METADATA_EXCLUDED_FIELDS
            }
            if filtered:
                canonical[key] = filtered
            continue
        canonical[key] = value
    return _canonical_hash(canonical)


def canonical_evidence_revision(entry: dict[str, Any]) -> str:
    """Hash evidence coordinates independently from semantic content."""
    canonical = {
        key: entry.get(key)
        for key in sorted(EVIDENCE_REVISION_FIELDS)
        if key in entry
    }
    return _canonical_hash(canonical)


def stable_record_uid(entry: dict[str, Any]) -> str:
    explicit = str(entry.get("record_uid") or "").strip()
    if explicit:
        return explicit
    entry_id = str(entry.get("id") or "").strip()
    if entry_id:
        return entry_id
    return "record-" + canonical_semantic_revision(entry)[:24]


def apply_record_identity(entry: dict[str, Any]) -> dict[str, Any]:
    """Populate v3 identity fields in place while retaining record_rev compatibility."""
    entry["record_uid"] = stable_record_uid(entry)
    entry["semantic_rev"] = canonical_semantic_revision(entry)
    entry["evidence_rev"] = canonical_evidence_revision(entry)
    entry["record_rev"] = entry["semantic_rev"]
    try:
        schema_version = int(entry.get("schema_version") or 1)
    except (TypeError, ValueError):
        schema_version = 1
    entry["schema_version"] = max(3, schema_version)
    return entry


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_directory(path: Path) -> str:
    digest = hashlib.sha256()
    for child in sorted((item for item in path.rglob("*") if item.is_file()), key=lambda item: item.as_posix()):
        relative = child.relative_to(path).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        file_hash = _sha256_file(child).encode("ascii")
        digest.update(file_hash)
    return digest.hexdigest()


def _resolve_path(value: str, workspace_dir: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = workspace_dir / path
    return path.resolve(strict=False)


def _git_root(path: Path) -> Path | None:
    cwd = path if path.is_dir() else path.parent
    code, out, _ = _run_git(cwd, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if code == 0 and out else None


def _canonical_remote(remote: str) -> str:
    value = remote.strip()
    if not value:
        return ""
    if "://" in value:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        path = parsed.path.rstrip("/")
        if host:
            return f"{host.lower()}/{path.lstrip('/')}"
        return urlunsplit((parsed.scheme.lower(), "", path, "", ""))
    # SCP-style Git URL: user@host:org/repo.git. Drop the user identity.
    if ":" in value and not value.startswith(("/", "./", "../")):
        host_part, repo_part = value.split(":", 1)
        host = host_part.rsplit("@", 1)[-1].lower()
        return f"{host}/{repo_part.lstrip('/').rstrip('/')}"
    return value.replace("\\", "/").rstrip("/")


def _repo_id(repo: Path) -> str:
    code, remotes, _ = _run_git(repo, "remote")
    if code == 0:
        names = [line.strip() for line in remotes.splitlines() if line.strip()]
        ordered = (["origin"] if "origin" in names else []) + [name for name in sorted(names) if name != "origin"]
        for name in ordered:
            remote_code, remote, _ = _run_git(repo, "remote", "get-url", name)
            canonical = _canonical_remote(remote) if remote_code == 0 else ""
            if canonical:
                return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    code, roots, _ = _run_git(repo, "rev-list", "--max-parents=0", "--all")
    root_commits = ",".join(sorted(line.strip() for line in roots.splitlines() if line.strip())) if code == 0 else ""
    identity = f"local:{repo.name}:{root_commits}"
    return "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _current_branch(repo: Path) -> str:
    code, branch, _ = _run_git(repo, "branch", "--show-current")
    if code == 0 and branch:
        return branch
    code, head, _ = _run_git(repo, "rev-parse", "HEAD")
    return f"detached-{head[:12]}" if code == 0 and head else "unknown"


def _worktree_state(repo: Path, relative: str) -> str:
    code, unmerged, _ = _run_git(repo, "ls-files", "-u", "--", relative)
    if code == 0 and unmerged:
        return "conflicted"
    worktree_code, _, _ = _run_git(repo, "diff", "--quiet", "--", relative)
    if worktree_code == 1:
        return "modified"
    staged_code, _, _ = _run_git(repo, "diff", "--cached", "--quiet", "--", relative)
    if staged_code == 1:
        return "staged"
    tracked_code, _, _ = _run_git(repo, "ls-files", "--error-unmatch", "--", relative)
    if tracked_code != 0:
        status_code, status, _ = _run_git(
            repo,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            relative,
        )
        if status_code == 0 and status.startswith("??"):
            return "untracked"
    if worktree_code not in {0, 1} or staged_code not in {0, 1}:
        return "untracked"
    return "clean"


def _capture_source(source_path: str, workspace_dir: Path) -> dict[str, Any]:
    resolved = _resolve_path(source_path, workspace_dir)
    if not resolved.exists():
        return {
            "type": "missing",
            "source_path": source_path,
            "path": str(resolved),
        }

    repo = _git_root(resolved)
    if repo is not None and resolved.is_file():
        try:
            relative = resolved.relative_to(repo).as_posix()
        except ValueError:
            relative = ""
        if relative:
            tracked_code, _, _ = _run_git(repo, "ls-files", "--error-unmatch", "--", relative)
            head_code, head, _ = _run_git(repo, "rev-parse", "HEAD")
            blob_code, blob, _ = _run_git(repo, "rev-parse", f"HEAD:{relative}")
            if tracked_code == 0 and head_code == 0 and blob_code == 0:
                return {
                    "type": "git_file",
                    "source_path": source_path,
                    "repo_id": _repo_id(repo),
                    "branch": _current_branch(repo),
                    "commit": head,
                    "path": relative,
                    "blob_oid": blob,
                    "worktree_state": _worktree_state(repo, relative),
                    "worktree_sha256": (
                        _sha256_file(resolved)
                        if _worktree_state(repo, relative) in {"modified", "staged", "untracked"}
                        else ""
                    ),
                }

    if resolved.is_dir():
        return {
            "type": "directory",
            "source_path": source_path,
            "path": source_path,
            "sha256": _sha256_directory(resolved),
        }
    return {
        "type": "file",
        "source_path": source_path,
        "path": source_path,
        "sha256": _sha256_file(resolved),
    }


def _capture_git_commit(ref: dict[str, Any], workspace_dir: Path) -> dict[str, Any] | None:
    repo = _git_root(workspace_dir)
    if repo is None:
        return None
    value = str(ref.get("value") or "").strip()
    code, commit, _ = _run_git(repo, "rev-parse", f"{value}^{{commit}}")
    if code != 0 or not commit:
        return {
            "type": "git_commit",
            "source_ref": value,
            "repo_id": _repo_id(repo),
            "branch": _current_branch(repo),
            "commit": value,
            "resolvable": False,
        }
    return {
        "type": "git_commit",
        "source_ref": value,
        "repo_id": _repo_id(repo),
        "branch": _current_branch(repo),
        "commit": commit,
        "resolvable": True,
    }


MIN_ANCHOR_CHARS = 8


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _entry_anchors(entry: dict[str, Any], source: str) -> list[str]:
    """Supporting passages the author pinned for one source path.

    A whole-file hash marks a record stale whenever an unrelated part of a
    frequently edited rule file changes.  Anchors let the record say which
    sentences actually support it, so only edits to those sentences ask for a
    recheck.  Records without anchors keep the strict whole-file behavior.
    """
    anchors = entry.get("evidence_anchors")
    if not isinstance(anchors, dict):
        return []
    values = anchors.get(source)
    if not isinstance(values, list):
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def _missing_anchors(text: str, anchors: list[str]) -> list[str]:
    body = _normalize_text(text)
    return [anchor for anchor in anchors if _normalize_text(anchor) not in body]


def _anchor_fallback(snapshot: dict[str, Any], text: str | None, state: str, where: str) -> dict[str, Any] | None:
    anchors = snapshot.get("anchors")
    if not isinstance(anchors, list) or not anchors or text is None:
        return None
    if _missing_anchors(text, [str(anchor) for anchor in anchors]):
        return None
    return {"state": state, "reason": f"file changed elsewhere; all supporting anchors are still present in {where}"}


def capture_evidence_snapshots(entry: dict[str, Any], workspace_dir: str | Path) -> list[dict[str, Any]]:
    """Capture immutable local evidence coordinates for a durable KB entry."""
    workspace = Path(workspace_dir).expanduser().resolve(strict=False)
    snapshots: list[dict[str, Any]] = []
    source_paths = entry.get("source_paths")
    if isinstance(source_paths, list):
        for value in source_paths:
            source = str(value).strip()
            if not source:
                continue
            snapshot = _capture_source(source, workspace)
            anchors = _entry_anchors(entry, source)
            if anchors:
                resolved = _resolve_path(source, workspace)
                if not resolved.is_file():
                    raise ValueError(f"evidence anchors need a readable file: {source}")
                short = [anchor for anchor in anchors if len(_normalize_text(anchor)) < MIN_ANCHOR_CHARS]
                if short:
                    raise ValueError(f"evidence anchor is too short to be meaningful in {source}: {short[0]!r}")
                missing = _missing_anchors(resolved.read_text(encoding="utf-8", errors="replace"), anchors)
                if missing:
                    raise ValueError(f"evidence anchor not found in {source}: {missing[0]!r}")
                snapshot["anchors"] = anchors
            snapshots.append(snapshot)

    refs = entry.get("evidence_refs")
    if isinstance(refs, list):
        for ref in refs:
            if not isinstance(ref, dict) or str(ref.get("type") or "") != "git_commit":
                continue
            snapshot = _capture_git_commit(ref, workspace)
            if snapshot is not None:
                snapshots.append(snapshot)
    return snapshots


def _snapshot_source_path(snapshot: dict[str, Any], workspace: Path) -> Path | None:
    source = str(snapshot.get("source_path") or "").strip()
    if source:
        return _resolve_path(source, workspace)
    repo_root = str(snapshot.get("repo_root") or "").strip()
    relative = str(snapshot.get("path") or "").strip()
    if repo_root and relative:
        return (Path(repo_root).expanduser() / relative).resolve(strict=False)
    snapshot_workspace = str(snapshot.get("workspace_dir") or "").strip()
    if snapshot_workspace and relative:
        return (Path(snapshot_workspace).expanduser() / relative).resolve(strict=False)
    if relative:
        return _resolve_path(relative, workspace)
    return None


def _verify_git_file(snapshot: dict[str, Any], workspace: Path) -> dict[str, Any]:
    source = _snapshot_source_path(snapshot, workspace)
    if source is None:
        return {"state": "unresolvable", "reason": "snapshot path is missing"}
    repo = _git_root(source if source.exists() else source.parent)
    if repo is None:
        return {"state": "unresolvable", "reason": "Git repository is unavailable"}

    relative = str(snapshot.get("path") or "").strip()
    if not relative:
        try:
            relative = source.relative_to(repo).as_posix()
        except ValueError:
            return {"state": "unresolvable", "reason": "source is outside the Git repository"}

    state = _worktree_state(repo, relative)
    if state == "conflicted":
        return {"state": "conflicted", "reason": "evidence file has an unresolved Git conflict"}

    expected_repo_id = str(snapshot.get("repo_id") or "").strip()
    if expected_repo_id.startswith("sha256:") and expected_repo_id != _repo_id(repo):
        return {"state": "diverged", "reason": "repository identity differs from the snapshot"}

    expected_branch = str(snapshot.get("branch") or "").strip()
    current_branch = _current_branch(repo)
    if expected_branch and expected_branch != current_branch:
        return {"state": "diverged", "reason": f"branch changed: {expected_branch} -> {current_branch}"}

    expected_commit = str(snapshot.get("commit") or "").strip()
    if expected_commit:
        exists_code, _, _ = _run_git(repo, "cat-file", "-e", f"{expected_commit}^{{commit}}")
        if exists_code != 0:
            return {"state": "diverged", "reason": "snapshotted commit is no longer resolvable"}
        ancestor_code, _, _ = _run_git(repo, "merge-base", "--is-ancestor", expected_commit, "HEAD")
        if ancestor_code != 0:
            return {"state": "diverged", "reason": "current HEAD no longer descends from the snapshotted commit"}

    expected_worktree_sha = str(snapshot.get("worktree_sha256") or "").strip().upper()
    if state in {"modified", "staged", "untracked"}:
        if expected_worktree_sha and source.is_file():
            actual_worktree_sha = _sha256_file(source).upper()
            if actual_worktree_sha == expected_worktree_sha:
                return {
                    "state": "fresh_worktree",
                    "reason": f"reviewed worktree content hash matches ({state})",
                }
        worktree_text = source.read_text(encoding="utf-8", errors="replace") if source.is_file() else None
        anchored = _anchor_fallback(snapshot, worktree_text, "fresh_worktree", "the worktree")
        if anchored is not None:
            return anchored
        if expected_worktree_sha and source.is_file():
            return {
                "state": "needs_recheck",
                "reason": f"worktree content changed after review ({state})",
            }
        return {"state": "dirty_worktree", "reason": f"evidence file worktree_state={state}"}

    blob_code, current_blob, _ = _run_git(repo, "rev-parse", f"HEAD:{relative}")
    if blob_code != 0 or not current_blob:
        return {"state": "needs_recheck", "reason": "evidence path is absent from current HEAD"}
    if current_blob != str(snapshot.get("blob_oid") or "").strip():
        if expected_worktree_sha and source.is_file() and _sha256_file(source).upper() == expected_worktree_sha:
            return {"state": "fresh", "reason": "committed file content matches the reviewed worktree hash"}
        head_code, head_text, _ = _run_git(repo, "show", f"HEAD:{relative}")
        anchored = _anchor_fallback(snapshot, head_text if head_code == 0 else None, "fresh", "HEAD")
        if anchored is not None:
            return anchored
        return {"state": "needs_recheck", "reason": "Git blob changed since verification"}
    return {"state": "fresh", "reason": "Git blob matches current local HEAD"}


def _verify_git_commit(snapshot: dict[str, Any], workspace: Path) -> dict[str, Any]:
    repo = _git_root(workspace)
    if repo is None:
        return {"state": "unresolvable", "reason": "Git repository is unavailable"}
    expected_repo_id = str(snapshot.get("repo_id") or "").strip()
    if expected_repo_id.startswith("sha256:") and expected_repo_id != _repo_id(repo):
        return {"state": "diverged", "reason": "repository identity differs from the snapshot"}
    commit = str(snapshot.get("commit") or "").strip()
    if not commit:
        return {"state": "unresolvable", "reason": "commit is missing"}
    exists_code, _, _ = _run_git(repo, "cat-file", "-e", f"{commit}^{{commit}}")
    if exists_code != 0:
        return {"state": "unresolvable", "reason": "commit is unavailable locally"}
    ancestor_code, _, _ = _run_git(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    if ancestor_code != 0:
        return {"state": "diverged", "reason": "commit is not an ancestor of current HEAD"}
    return {"state": "fresh", "reason": "commit is reachable from current local HEAD"}


def _verify_plain_snapshot(snapshot: dict[str, Any], workspace: Path) -> dict[str, Any]:
    path = _snapshot_source_path(snapshot, workspace)
    if path is None or not path.exists():
        return {"state": "unresolvable", "reason": "evidence path is unavailable"}
    expected = str(snapshot.get("sha256") or "").strip()
    if not expected:
        return {"state": "unresolvable", "reason": "snapshot hash is missing"}
    actual = _sha256_directory(path) if path.is_dir() else _sha256_file(path)
    if actual != expected:
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
        anchored = _anchor_fallback(snapshot, text, "fresh", "the file")
        if anchored is not None:
            return anchored
        return {"state": "needs_recheck", "reason": "content hash changed since verification"}
    return {"state": "fresh", "reason": "content hash matches"}


_STATE_PRIORITY = {
    "fresh": 0,
    "fresh_worktree": 0,
    "legacy_unverified": 1,
    "not_snapshotted": 2,
    "unresolvable": 3,
    "needs_recheck": 4,
    "diverged": 5,
    "dirty_worktree": 6,
    "conflicted": 7,
}


def verify_entry_evidence(
    entry: dict[str, Any],
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compare stored evidence snapshots with current local files and local HEAD.

    This function is intentionally read-only. It never fetches, pulls, checks a
    hosting API, or updates the durable record, so ``fresh`` means only "fresh
    relative to the currently available local repository state".
    """
    if "evidence_snapshots" not in entry:
        return {
            "state": "legacy_unverified",
            "scope": "local_head",
            "applicability_state": "unknown",
            "items": [],
            "warning": "legacy_unverified: this record predates evidence snapshots",
        }
    snapshots = entry.get("evidence_snapshots")
    if not isinstance(snapshots, list) or not snapshots:
        return {
            "state": "not_snapshotted",
            "scope": "local_head",
            "applicability_state": "unknown",
            "items": [],
            "warning": "not_snapshotted: no verifiable evidence snapshot is stored",
        }

    workspace_value = workspace_dir or entry.get("workspace_dir") or os.getcwd()
    workspace = Path(str(workspace_value)).expanduser().resolve(strict=False)
    items: list[dict[str, Any]] = []
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            result = {"state": "unresolvable", "reason": "snapshot must be an object"}
            items.append(result)
            continue
        snapshot_type = str(snapshot.get("type") or "").strip()
        try:
            if snapshot_type == "git_file":
                result = _verify_git_file(snapshot, workspace)
            elif snapshot_type == "git_commit":
                result = _verify_git_commit(snapshot, workspace)
            elif snapshot_type in {"file", "directory"}:
                result = _verify_plain_snapshot(snapshot, workspace)
            elif snapshot_type == "missing":
                result = {"state": "unresolvable", "reason": "evidence was missing when snapshotted"}
            else:
                result = {"state": "unresolvable", "reason": f"unsupported snapshot type: {snapshot_type or '<empty>'}"}
        except OSError as exc:
            # A transient read/stat failure is an unresolved verification
            # attempt. It must remain distinct from content drift, which is
            # the only state that asks the caller to recheck evidence.
            result = {"state": "unresolvable", "reason": f"evidence I/O failure: {exc}"}
        items.append({"type": snapshot_type, "source_path": snapshot.get("source_path", ""), **result})

    state = max((item["state"] for item in items), key=lambda value: _STATE_PRIORITY.get(value, 99))
    warning = "" if state in {"fresh", "fresh_worktree"} else f"{state}: " + "; ".join(
        str(item.get("reason") or "") for item in items if item.get("state") == state
    )
    applicability = "current" if state in {"fresh", "fresh_worktree"} else ("diverged" if state == "diverged" else "needs_review")
    return {
        "state": state,
        "scope": "local_worktree" if state == "fresh_worktree" else "local_head",
        "applicability_state": applicability,
        "items": items,
        "warning": warning,
    }


def evidence_strength(entry: dict[str, Any], verification: dict[str, Any] | None = None) -> str:
    snapshots = entry.get("evidence_snapshots")
    if not isinstance(snapshots, list) or not snapshots:
        return "legacy" if "evidence_snapshots" not in entry else "none"
    types = {str(item.get("type") or "") for item in snapshots if isinstance(item, dict)}
    if types.intersection({"git_file", "git_commit", "file", "directory"}):
        state = str((verification or {}).get("state") or "")
        return "strong" if state in {"fresh", "fresh_worktree"} else "stale"
    return "none"
