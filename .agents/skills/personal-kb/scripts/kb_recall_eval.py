#!/usr/bin/env python3
"""Run a fixed, read-only natural-language retrieval evaluation."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import kb_rag_context  # noqa: E402
import kb_evidence  # noqa: E402
from kb_lib import personal_kb_root_dir  # noqa: E402


DEFAULT_DATASET = SCRIPT_DIR.parent / "references" / "recall_eval_cases.json"
SCHEMA = "personal-kb.recall-eval/v1"


class EvaluationInputError(ValueError):
    pass


class ReadOnlyViolation(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def storage_manifest(root: Path) -> dict[str, tuple[int, int, str]]:
    """Return a content-and-mtime manifest used to prove that evaluation is read-only."""
    if not root.exists():
        raise EvaluationInputError(f"KB storage root does not exist: {root}")
    result: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        stat = path.stat()
        result[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns, _sha256(path))
    return result


def load_dataset(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationInputError(f"cannot read evaluation dataset {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise EvaluationInputError(f"dataset schema must be {SCHEMA}")
    cases = payload.get("cases")
    if not isinstance(cases, list) or not cases:
        raise EvaluationInputError("dataset must contain a non-empty cases list")
    thresholds = payload.get("thresholds")
    if not isinstance(thresholds, dict):
        raise EvaluationInputError("dataset must contain thresholds")
    for key in ("recall_at_5_min", "mrr_at_5_min", "zero_hit_rate_lt", *(["wrong_hit_rate_max"] if "wrong_hit_rate_max" in thresholds else [])):
        try:
            value = float(thresholds[key])
        except (KeyError, TypeError, ValueError) as exc:
            raise EvaluationInputError(f"invalid threshold: {key}") from exc
        if not 0.0 <= value <= 1.0:
            raise EvaluationInputError(f"threshold must be between 0 and 1: {key}")

    seen_case_ids: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise EvaluationInputError(f"case {index} must be an object")
        case_id = str(case.get("id") or "").strip()
        query = str(case.get("query") or "").strip()
        expected = case.get("expected_entry_ids")
        if not case_id or case_id in seen_case_ids:
            raise EvaluationInputError(f"case {index} has a duplicate or empty id")
        if not query:
            raise EvaluationInputError(f"case {case_id} has an empty query")
        if not isinstance(expected, list) or not expected or any(not str(item).strip() for item in expected):
            raise EvaluationInputError(f"case {case_id} must have expected_entry_ids")
        expected_ids = [str(item).strip() for item in expected]
        if len(set(expected_ids)) != len(expected_ids):
            raise EvaluationInputError(f"case {case_id} repeats an expected entry id")
        forbidden = case.get("forbidden_entry_ids", [])
        if not isinstance(forbidden, list) or set(map(str, forbidden)) & set(expected_ids):
            raise EvaluationInputError(f"case {case_id} forbidden_entry_ids must be a list disjoint from expected ids")
        lowered_query = query.casefold()
        if any(entry_id.casefold() in lowered_query for entry_id in expected_ids):
            raise EvaluationInputError(f"case {case_id} leaks an expected id into its query")
        seen_case_ids.add(case_id)
    return payload


def _record_ids_for_bucket(root: Path, repo: str, branch: str) -> set[str]:
    path = root / "repos" / Path(repo) / Path(branch) / "kb.jsonl"
    if not path.exists():
        raise EvaluationInputError(f"dataset bucket does not exist: {repo}/{branch}")
    ids: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        for line in lines:
            if not line.strip():
                continue
            entry = json.loads(line)
            if not isinstance(entry, dict) or entry.get("_deleted") or entry.get("_archived"):
                continue
            if str(entry.get("status") or "") in {"superseded", "historical", "draft_pending_evidence"}:
                continue
            entry_id = str(entry.get("id") or "").strip()
            if entry_id:
                ids.add(entry_id)
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationInputError(f"cannot inspect dataset bucket {path}: {exc}") from exc
    return ids


def validate_labels(dataset: dict[str, Any], storage_root: Path) -> None:
    bucket_cache: dict[tuple[str, str], set[str]] = {}
    default_repo = str(dataset.get("repo") or "").strip()
    default_branch = str(dataset.get("branch") or "").strip()
    for case in dataset["cases"]:
        repo = str(case.get("repo") or default_repo).strip()
        branch = str(case.get("branch") or default_branch).strip()
        if not repo or not branch:
            raise EvaluationInputError(f"case {case['id']} must specify repo and branch")
        key = (repo, branch)
        if key not in bucket_cache:
            bucket_cache[key] = _record_ids_for_bucket(storage_root, repo, branch)
        missing = sorted((set(case["expected_entry_ids"]) | set(case.get("forbidden_entry_ids", []))) - bucket_cache[key])
        if missing:
            raise EvaluationInputError(
                f"case {case['id']} labels are not current in {repo}/{branch}: {', '.join(missing)}"
            )


def _context_args(case: dict[str, Any], *, default_repo: str, default_branch: str, top_k: int) -> argparse.Namespace:
    return argparse.Namespace(
        query=str(case["query"]),
        retrieval_id=f"blind-eval-{case['id']}",
        scope_anchor=[],
        repo=str(case.get("repo") or default_repo),
        branch=str(case.get("branch") or default_branch),
        kind_filter=str(case.get("kind") or "map,requirement,implementation,experience,issue,pitfall"),
        legacy_type_filter="",
        tags=str(case.get("tags") or ""),
        limit=top_k,
        search_in=str(case.get("search_in") or "all"),
        global_search=bool(case.get("global_search", False)),
        match_mode=str(case.get("match_mode") or "any"),
        no_plan=bool(case.get("no_plan", False)),
        no_session_briefs=True,
        session_brief_days=2,
        session_brief_limit=0,
        include_weak=False,
        debug=False,
        expand=bool(case.get("expand", False)),
        recent="",
        include_noncurrent=False,
        min_confidence=0.0,
        max_snippet_chars=360,
        max_total_chars=0,
    )


@contextlib.contextmanager
def _memoized_evidence_verification(enabled: bool):
    """Cache identical evidence checks during one fixed-corpus evaluation run."""
    stats = {"calls": 0, "hits": 0, "unique": 0}
    if not enabled:
        yield stats
        return

    original = kb_evidence.verify_entry_evidence
    cache: dict[tuple[str, str, str], dict[str, Any]] = {}

    def verify(entry: dict[str, Any], workspace_dir: str | Path | None = None) -> dict[str, Any]:
        stats["calls"] += 1
        snapshots = json.dumps(
            entry.get("evidence_snapshots"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        workspace = str(workspace_dir or entry.get("workspace_dir") or Path.cwd())
        key = (str(entry.get("record_uid") or entry.get("id") or ""), snapshots, workspace)
        if key in cache:
            stats["hits"] += 1
            return cache[key]
        result = original(entry, workspace_dir)
        cache[key] = result
        stats["unique"] += 1
        return result

    kb_evidence.verify_entry_evidence = verify
    try:
        yield stats
    finally:
        kb_evidence.verify_entry_evidence = original


def evaluate_cases(
    dataset: dict[str, Any],
    *,
    top_k: int = 5,
    storage_root: Path | None = None,
    context_builder: Callable[[argparse.Namespace], dict[str, Any]] = kb_rag_context.build_context,
    validate_current_labels: bool = True,
) -> dict[str, Any]:
    if top_k != 5:
        raise EvaluationInputError("this fixed gate requires top_k=5")
    root = (storage_root or personal_kb_root_dir()).resolve()
    if validate_current_labels:
        validate_labels(dataset, root)
    before = storage_manifest(root)
    default_repo = str(dataset.get("repo") or "")
    default_branch = str(dataset.get("branch") or "")
    case_results: list[dict[str, Any]] = []
    cache_enabled = context_builder is kb_rag_context.build_context
    try:
        with _memoized_evidence_verification(cache_enabled) as evidence_cache:
            for case in dataset["cases"]:
                args = _context_args(case, default_repo=default_repo, default_branch=default_branch, top_k=top_k)
                payload = context_builder(args)
                items = payload.get("items") if isinstance(payload, dict) else []
                if not isinstance(items, list):
                    items = []
                retrieved_ids: list[str] = []
                for item in items[:top_k]:
                    if not isinstance(item, dict):
                        continue
                    entry_id = str(item.get("entry_id") or item.get("id") or "").strip()
                    if entry_id and entry_id not in retrieved_ids:
                        retrieved_ids.append(entry_id)
                expected_ids = [str(value).strip() for value in case["expected_entry_ids"]]
                expected_set = set(expected_ids)
                relevant_ranks = [index + 1 for index, entry_id in enumerate(retrieved_ids) if entry_id in expected_set]
                forbidden_hits = [entry_id for entry_id in retrieved_ids if entry_id in set(case.get("forbidden_entry_ids", []))]
                recall = len(relevant_ranks) / len(expected_set)
                reciprocal_rank = 1.0 / relevant_ranks[0] if relevant_ranks else 0.0
                case_results.append(
                    {
                        "id": case["id"],
                        "category": case.get("category", ""),
                        "query": case["query"],
                        "expected_entry_ids": expected_ids,
                        "retrieved_entry_ids": retrieved_ids,
                        "relevant_ranks": relevant_ranks,
                        "recall_at_k": round(recall, 6),
                        "reciprocal_rank_at_k": round(reciprocal_rank, 6),
                        "zero_hit": not relevant_ranks,
                        "forbidden_hits": forbidden_hits,
                    }
                )
    finally:
        after = storage_manifest(root)
    if before != after:
        changed = sorted(set(before) | set(after))
        changed = [path for path in changed if before.get(path) != after.get(path)]
        preview = ", ".join(changed[:12])
        if len(changed) > 12:
            preview += f", ... (+{len(changed) - 12})"
        raise ReadOnlyViolation(f"evaluation changed KB storage: {preview}")

    count = len(case_results)
    thresholds = dataset["thresholds"]
    recall_at_k = sum(item["recall_at_k"] for item in case_results) / count
    mrr_at_k = sum(item["reciprocal_rank_at_k"] for item in case_results) / count
    zero_hit_rate = sum(1 for item in case_results if item["zero_hit"]) / count
    metrics = {
        "recall_at_5": round(recall_at_k, 6),
        "mrr_at_5": round(mrr_at_k, 6),
        "zero_hit_rate": round(zero_hit_rate, 6),
    }
    limits = {
        "recall_at_5_min": float(thresholds["recall_at_5_min"]),
        "mrr_at_5_min": float(thresholds["mrr_at_5_min"]),
        "zero_hit_rate_lt": float(thresholds["zero_hit_rate_lt"]),
    }
    passed = {
        "recall_at_5": recall_at_k >= limits["recall_at_5_min"],
        "mrr_at_5": mrr_at_k >= limits["mrr_at_5_min"],
        "zero_hit_rate": zero_hit_rate < limits["zero_hit_rate_lt"],
    }
    # 反例：真实查询里不该出现的无关记录（例如问 S010 却返回书包）。
    # 只有数据集声明了阈值时才计入，旧数据集的报告形状不变。
    if "wrong_hit_rate_max" in thresholds:
        wrong_hit_rate = sum(1 for item in case_results if item["forbidden_hits"]) / count
        metrics["wrong_hit_rate"] = round(wrong_hit_rate, 6)
        limits["wrong_hit_rate_max"] = float(thresholds["wrong_hit_rate_max"])
        passed["wrong_hit_rate"] = wrong_hit_rate <= limits["wrong_hit_rate_max"]
    return {
        "schema": "personal-kb.recall-eval-result/v1",
        "dataset": dataset.get("name", ""),
        "case_count": count,
        "top_k": top_k,
        "metrics": metrics,
        "thresholds": limits,
        "passed": passed,
        "evidence_cache": evidence_cache,
        "read_only": True,
        "cases": case_results,
    }


def _format_report(report: dict[str, Any]) -> str:
    metrics = report["metrics"]
    thresholds = report["thresholds"]
    passed = report["passed"]
    def mark(value: bool) -> str:
        return "PASS" if value else "FAIL"
    lines = [
        f"dataset={report['dataset']} cases={report['case_count']} top_k={report['top_k']}",
        f"Recall@5: {metrics['recall_at_5']:.2%} (>= {thresholds['recall_at_5_min']:.2%}) {mark(passed['recall_at_5'])}",
        f"MRR@5: {metrics['mrr_at_5']:.2%} (>= {thresholds['mrr_at_5_min']:.2%}) {mark(passed['mrr_at_5'])}",
        f"zero-hit rate: {metrics['zero_hit_rate']:.2%} (< {thresholds['zero_hit_rate_lt']:.2%}) {mark(passed['zero_hit_rate'])}",
    ]
    if "wrong_hit_rate" in metrics:
        lines.append(
            f"wrong-hit rate: {metrics['wrong_hit_rate']:.2%} (<= {thresholds['wrong_hit_rate_max']:.2%}) {mark(passed['wrong_hit_rate'])}"
        )
    lines.append("read-only storage: PASS")
    failures = [item for item in report["cases"] if item["zero_hit"]]
    if failures:
        lines.append("zero-hit cases:")
        lines.extend(f"  - {item['id']}: {item['query']}" for item in failures)
    wrong = [item for item in report["cases"] if item.get("forbidden_hits")]
    if wrong:
        lines.append("wrong-hit cases:")
        lines.extend(f"  - {item['id']}: {', '.join(item['forbidden_hits'])}" for item in wrong)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a fixed read-only Personal KB recall evaluation.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET), help="UTF-8 JSON evaluation dataset")
    parser.add_argument("--top-k", type=int, default=5, help="Number of ranked results to evaluate")
    parser.add_argument("--storage-root", default="", help="Override Personal KB storage root")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        dataset = load_dataset(Path(args.dataset).expanduser().resolve())
        root = Path(args.storage_root).expanduser().resolve() if args.storage_root else personal_kb_root_dir().resolve()
        report = evaluate_cases(dataset, top_k=args.top_k, storage_root=root)
    except ReadOnlyViolation as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 4
    except (EvaluationInputError, OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(_format_report(report) + "\n")
    return 0 if all(report["passed"].values()) else 3


if __name__ == "__main__":
    raise SystemExit(main())
