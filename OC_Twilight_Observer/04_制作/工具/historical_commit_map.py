"""Explicit lookup of historical commit IDs in a trusted, locally rewritten SHA-1 repo."""
from collections import Counter
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import subprocess
from types import MappingProxyType


class HistoryMapError(ValueError):
    """A historical claim could not be verified; do not fall back to another ref."""


_SHA1 = re.compile(r"[0-9a-f]{40}", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ZERO = "0" * 40
_MAX_MAP = 64 * 1024 * 1024
_MAX_BLOB = 64 * 1024 * 1024


def _oid(value):
    if not isinstance(value, str) or not _SHA1.fullmatch(value) or value == _ZERO:
        raise HistoryMapError("expected a nonzero, full lowercase SHA-1")
    return value


def _digest(value):
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise HistoryMapError("expected a full lowercase SHA-256")
    return value


def _path(value):
    if (not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or ":" in value or "\\" in value
            or any(x in {"", ".", ".."} or x.casefold() == ".git" for x in value.split("/"))):
        raise HistoryMapError("expected an exact repository-relative file path")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HistoryMapError("invalid UTF-8 repository path") from exc


@dataclass(frozen=True)
class Original:
    path: str
    git_blob: str
    sha256: str


class HistoricalCommitMap:
    """No discovery, external fetches, ref mutation, or fallback to original SHA."""

    def __init__(self, repo, *, commit_map, map_sha256, trusted_tip):
        self.repo = Path(repo).resolve(strict=True)
        self.trusted_tip = _oid(trusted_tip)
        expected = _digest(map_sha256)
        # Only the single explicit, separately authorized map is read.
        with Path(commit_map).open("rb") as stream:
            raw = stream.read(_MAX_MAP + 1)
        if len(raw) > _MAX_MAP or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected):
            raise HistoryMapError("commit-map bytes do not match the authorized SHA-256")
        self.map_sha256 = expected
        try:
            lines = raw.decode("ascii").removesuffix("\n").split("\n")
            lines = [line.removesuffix("\r") for line in lines]
        except UnicodeDecodeError as exc:
            raise HistoryMapError("commit-map must be ASCII") from exc
        if not re.fullmatch(r"old[ \t]+new", lines[0], re.ASCII):
            raise HistoryMapError("missing old/new commit-map header")
        seen = {}
        for n, line in enumerate(lines[1:], 2):
            if not re.fullmatch(r"([0-9a-f]{40})[ \t]+([0-9a-f]{40})", line, re.ASCII):
                raise HistoryMapError(f"malformed commit-map row {n}")
            old, new = line.split()
            _oid(old)
            if old in seen:
                raise HistoryMapError(f"duplicate old SHA on row {n}")
            seen[old] = new
        self._mapping = MappingProxyType(seen)
        # A pruned history can also collapse old commits onto a nonzero target.
        # Unrelated ambiguous rows need not block loading a real filter-repo map,
        # but no such entry may be used for a decision or an original read.
        counts = Counter(seen.values())
        self._unique_targets = frozenset(new for new, n in counts.items() if n == 1 and new != _ZERO)
        if self._git("rev-parse", "--show-object-format").strip() != b"sha1":
            raise HistoryMapError("history map requires a SHA-1 repository")
        if self._git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise HistoryMapError("history checks require a complete, non-shallow repo")
        self._commit(self.trusted_tip)

    def _git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
                   GIT_GRAFT_FILE=os.devnull, GIT_TERMINAL_PROMPT="0")
        try:
            result = subprocess.run(["git", *args], cwd=self.repo, env=env,
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HistoryMapError(f"local Git could not run {args[0]}") from exc
        if result.returncode:
            detail = ""
            if args[0] == "cat-file" and len(args) == 3 and re.fullmatch("[0-9a-f]{40}", args[2]):
                detail = f" ({args[1]} {args[2]})"
            raise HistoryMapError(f"local Git could not verify {args[0]} (exit {result.returncode}){detail}")
        return result.stdout

    def _commit(self, oid):
        if self._git("cat-file", "-t", _oid(oid)).strip() != b"commit":
            raise HistoryMapError("mapped Git object is not a commit")

    def resolve_historical(self, old_sha):
        old_sha = _oid(old_sha)
        target = self._mapping.get(old_sha)
        if target is None or target == _ZERO:
            raise HistoryMapError("historical commit has no surviving explicit mapping")
        if target not in self._unique_targets:
            raise HistoryMapError("ambiguous historical mapping to a shared target")
        self._commit(target)
        self._git("merge-base", "--is-ancestor", target, self.trusted_tip)
        return target

    def require_historical_ancestor(self, old_ancestor, old_descendant):
        ancestor = self.resolve_historical(old_ancestor)
        descendant = self.resolve_historical(old_descendant)
        self._git("merge-base", "--is-ancestor", ancestor, descendant)
        return ancestor, descendant

    def require_historical_first_parent(self, old_parent, old_child):
        parent, child = self.require_historical_ancestor(old_parent, old_child)
        actual = self._git("rev-list", "--parents", "-n", "1", child).decode("ascii").split()
        if len(actual) < 2 or actual[1] != parent:
            raise HistoryMapError("rewritten commit does not preserve the claimed first parent")
        return parent, child

    def read_original(self, old_sha, original):
        path = _path(original.path)
        expected_blob = _oid(original.git_blob)
        expected_sha256 = _digest(original.sha256)
        target = self.resolve_historical(old_sha)
        listing = self._git("--literal-pathspecs", "ls-tree", "-z", "--full-tree",
                            target, "--", original.path)
        meta, sep, tree_path = listing.removesuffix(b"\0").partition(b"\t")
        fields = meta.split()
        if (not sep or tree_path != path or len(fields) != 3
                or fields[0] not in {b"100644", b"100755"} or fields[1] != b"blob"
                or fields[2] != expected_blob.encode("ascii")):
            raise HistoryMapError("exact regular-file path and expected Git blob did not match")
        size = int(self._git("cat-file", "-s", expected_blob))
        if size > _MAX_BLOB:
            raise HistoryMapError("verified blob exceeds local read limit")
        raw = self._git("cat-file", "blob", expected_blob)
        computed_blob = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
        if (len(raw) != size or not hmac.compare_digest(computed_blob, expected_blob)
                or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha256)):
            raise HistoryMapError("exact original bytes did not match their Git blob and SHA-256")
        return raw
