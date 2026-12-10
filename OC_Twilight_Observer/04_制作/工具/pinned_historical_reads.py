"""Explicit opt-in historical selector for existing evidence gates (no write APIs)."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from historical_commit_map import HistoricalCommitMap, HistoryMapError, Original, _digest, _oid, _path


class PinnedHistoricalReads:
    def __init__(self, root, *, commit_map, map_sha256, trusted_tip, evidence_spec, spec_sha256):
        root = Path(root).resolve(strict=True)
        with Path(evidence_spec).open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
        self.spec_sha256 = _digest(spec_sha256)
        if len(raw) > 4 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != self.spec_sha256:
            raise HistoryMapError("historical evidence whitelist SHA-256 mismatch")
        def unique(pairs):
            result = {}
            for k, v in pairs:
                if k in result:
                    raise HistoryMapError(f"duplicate JSON key: {k}")
                result[k] = v
            return result
        spec = json.loads(raw, object_pairs_hook=unique)
        fields = {"version", "reads", "absent_files", "ancestor_edges", "first_parent_edges", "commits", "committer_times", "legacy_prefixes"}
        if not isinstance(spec, dict) or set(spec) - fields or type(spec.get("version")) is not int or spec["version"] != 1:
            raise HistoryMapError("unsupported historical evidence whitelist")
        for k in fields - {"version"}:
            if not isinstance(spec.get(k, []), list):
                raise HistoryMapError(f"whitelist {k} must be a list")
        self.root = root
        self.map = HistoricalCommitMap(root, commit_map=commit_map, map_sha256=map_sha256, trusted_tip=trusted_tip)
        entries, parents, edges, allowed = {}, {}, set(), set()
        for row in spec.get("reads", []):
            if not isinstance(row, dict) or set(row) != {"old_commit", "path", "git_blob", "sha256"}:
                raise HistoryMapError("invalid historical read whitelist row")
            key = _oid(row["old_commit"]), row["path"]
            _path(key[1])
            if key in entries:
                raise HistoryMapError("duplicate historical read whitelist row")
            entries[key] = Original(key[1], _oid(row["git_blob"]), _digest(row["sha256"]))
            allowed.add(key[0])
        for row in spec.get("absent_files", []):
            if not isinstance(row, dict) or set(row) != {"old_commit", "path"}:
                raise HistoryMapError("invalid absence whitelist row")
            key = _oid(row["old_commit"]), row["path"]
            _path(key[1])
            if key in entries:
                raise HistoryMapError("duplicate/conflicting historical absence row")
            entries[key] = None
            allowed.add(key[0])
        for kind in ("ancestor_edges", "first_parent_edges"):
            for pair in spec.get(kind, []):
                if not isinstance(pair, list) or len(pair) != 2:
                    raise HistoryMapError("invalid historical edge")
                a, b = map(_oid, pair)
                if a == b or (a, b) in edges or (kind == "first_parent_edges" and b in parents):
                    raise HistoryMapError("repeated or invalid historical edge")
                edges.add((a, b))
                allowed.update((a, b))
                if kind == "first_parent_edges":
                    parents[b] = a
        allowed.update(_oid(x) for x in spec.get("commits", []))
        times = {}
        for x in spec.get("committer_times", []):
            if (not isinstance(x, dict) or set(x) != {"old_commit", "committer_time"}
                    or not isinstance(x["committer_time"], str)):
                raise HistoryMapError("invalid historical committer time pin")
            old = _oid(x["old_commit"])
            if old in times:
                raise HistoryMapError("duplicate historical committer time pin")
            times[old] = x["committer_time"]
            allowed.add(old)
        legacy_prefixes = {}
        for row in spec.get("legacy_prefixes", []):
            if not isinstance(row, dict) or set(row) != {"prefix", "old_commit"}:
                raise HistoryMapError("invalid original abbreviated commit pin")
            prefix, target = row["prefix"], _oid(row["old_commit"])
            if (not isinstance(prefix, str) or not re.fullmatch(r"[0-9a-f]{8}", prefix, re.ASCII)
                    or not target.startswith(prefix) or target not in allowed or prefix in legacy_prefixes):
                raise HistoryMapError("abbreviated original commit is ambiguous or outside the whitelist")
            legacy_prefixes[prefix] = target
        self._legacy_prefixes = legacy_prefixes
        self._entries, self._parents, self._edges, self._allowed, self._times = entries, parents, edges, allowed, times

    def _old_oid(self, value):
        if isinstance(value, str) and value in self._legacy_prefixes:
            return self._legacy_prefixes[value]
        return _oid(value)

    def anchor(self, root, actual_tip):
        if Path(root).resolve(strict=True) != self.root:
            raise HistoryMapError("historical evidence belongs to another local repository")
        # Actual tip is not a historical field; native commands decide the real tip.
        if actual_tip == "HEAD":
            actual_tip = self.map._git("rev-parse", "--verify", "HEAD").decode("ascii").strip()
        if actual_tip != self.map.trusted_tip:
            raise HistoryMapError("actual audit tip differs from the pinned target; it is never mapped")

    def commit(self, old):
        old = self._old_oid(old)
        if old not in self._allowed:
            raise HistoryMapError("historical commit selector is outside the authorized whitelist")
        return self.map.resolve_historical(old)

    def ancestor(self, a, b):
        a, b = self._old_oid(a), self._old_oid(b)
        if (a, b) not in self._edges:
            raise HistoryMapError("historical ancestor edge is not independently authorized")
        return self.map.require_historical_ancestor(a, b)

    def committer_time(self, old):
        old = self._old_oid(old)
        expected = self._times.get(old)
        if expected is None:
            raise HistoryMapError("historical committer time is not independently authorized")
        target = self.commit(old)
        actual = self.map._git("show", "-s", "--format=%cI", target).decode("ascii").strip()
        if actual != expected:
            raise HistoryMapError("mapped committer time differs from the preserved original commit time")
        return actual

    def first_parent(self, child):
        child = self._old_oid(child)
        parent = self._parents.get(child)
        if parent is None:
            raise HistoryMapError("historical first-parent edge is not independently authorized")
        self.map.require_historical_first_parent(parent, child)
        return parent

    def read(self, old, path, *, expected_blob=None, expected_sha256=None, allow_absent=False):
        old = self._old_oid(old)
        key = old, path
        _path(path)
        if key not in self._entries:
            raise HistoryMapError(f"historical file selector is outside the authorized whitelist: {path}")
        original = self._entries[key]
        if original is None:
            if not allow_absent or expected_blob is not None or expected_sha256 is not None:
                raise HistoryMapError(f"required original is authorized only as absent: {path}")
            target = self.commit(old)
            if self.map._git("--literal-pathspecs", "ls-tree", "-z", "--full-tree", target, "--", path):
                raise HistoryMapError(f"file claimed absent exists in target tree: {path}")
            return None
        if (expected_blob is not None and original.git_blob != expected_blob) or (
                expected_sha256 is not None and original.sha256 != expected_sha256):
            raise HistoryMapError(f"recorded file hashes differ from independently pinned historical original: {path}")
        return self.map.read_original(old, original)

    def blob_id(self, old, path, *, expected_blob, expected_sha256=None):
        self.read(old, path, expected_blob=expected_blob, expected_sha256=expected_sha256)
        return expected_blob


def history_from_worker(root):
    """Load operator-provided history evidence for the native subprocess."""
    config = os.environ.get("OC_DOT_PINNED_HISTORY")
    if config is None:
        return None
    root = Path(root).resolve(strict=True)

    def external_file(value):
        if not isinstance(value, str):
            raise HistoryMapError("固定历史配置须使用工作树外的绝对文件路径")
        path = Path(value)
        if not path.is_absolute():
            raise HistoryMapError("固定历史配置须使用工作树外的绝对文件路径")
        path = path.resolve(strict=True)
        if not path.is_file() or path.is_relative_to(root):
            raise HistoryMapError("固定历史配置须使用工作树外的绝对文件路径")
        return path

    with external_file(config).open("rb") as stream:
        raw = stream.read(65537)
    expected = {"authority_head", "commit_map", "map_sha256", "evidence_spec", "spec_sha256"}
    if len(raw) > 65536:
        raise HistoryMapError("固定历史配置过大")
    inputs = json.loads(raw)
    if not isinstance(inputs, dict) or set(inputs) != expected:
        raise HistoryMapError("固定历史配置字段不符")
    authority = _oid(inputs["authority_head"])
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_GRAFT_FILE=os.devnull)
    try:
        state = subprocess.run(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd=root,
                               env=env, check=True, capture_output=True, text=True, timeout=30)
    except (subprocess.SubprocessError, OSError) as exc:
        raise HistoryMapError("无法读取真实原生检查提交") from exc
    tip, *parents = state.stdout.split()
    # A native staged check uses the authority head. Other checks can use the
    # single local intake child prepared from that exact head.
    if tip != authority and parents != [authority]:
        raise HistoryMapError("原生检查提交与固定生产头不符")
    return PinnedHistoricalReads(root, trusted_tip=tip, commit_map=external_file(inputs["commit_map"]),
        map_sha256=inputs["map_sha256"], evidence_spec=external_file(inputs["evidence_spec"]),
        spec_sha256=inputs["spec_sha256"])
