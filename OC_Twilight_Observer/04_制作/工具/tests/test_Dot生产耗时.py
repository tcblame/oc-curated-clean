from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from Dot生产耗时 import MANIFEST, LOGS, measure, intervals


def time(second):
    return datetime(2026, 12, 12, 9, 0, second, tzinfo=timezone.utc)


def write(root, path, value):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(value), encoding="utf-8")


def test_intervals_count_overlaps_once_and_include_gap_only_in_span():
    records = [
        {"start": time(5), "end": time(20)},
        {"start": time(10), "end": time(25)},
        {"start": time(40), "end": time(50)},
        {"start": time(40), "end": None},
    ]
    assert intervals(records, "start", "end") == {"occupied_seconds": 30, "span_seconds": 45}


def test_report_distinguishes_prep_preflight_calls_and_review_writeback(tmp_path):
    work_order, round_id = "WO", "WO-R01"
    first, second, third = "ST-P01", "ST-P02", "ST-P03"
    pages = [first, second, third]
    review = (LOGS / "round/review.json").as_posix()
    preflight = "transactions/passed.json"
    patch = "OC_Twilight_Observer/04_制作/Dot执行请求/review.patch"
    budget, ledger = "story/budget.json", "story/facts.jsonl"
    write(tmp_path, MANIFEST, {
        "images": [{"image_id": page, "native_budget_source": budget,
                    "dot_reviews": [{"evidence": review}] if page == first else []} for page in pages],
        "schedule": {"dot": {"batch_workflow": {"cycle_id": "batch", "incremental_work_orders": [{
            "work_order_id": work_order, "image_ids": pages,
            "rounds": [{"round_id": round_id, "members": dict.fromkeys(pages), "opened_at": time(0).isoformat()}],
        }]}}},
    })
    write(tmp_path, budget, {"request_fact_source": ledger})
    write(tmp_path, "story/request.json", {})
    write(tmp_path, "story/tool.json", {})
    first_call = {"batch_round_id": round_id, "target_id": first, "attempt": 1,
                  "image_version": "v001", "started_at": time(20).isoformat(), "state": "started"}
    facts = [
        first_call,
        {**first_call, "state": "completed", "completed_at": time(40).isoformat(),
         "tool_receipt": "story/tool.json", "sha256": "image"},
        {**first_call, "target_id": third, "started_at": time(22).isoformat()},
        {**first_call, "target_id": second, "batch_round_id": "WO-R00"},
    ]
    (tmp_path / ledger).write_text("".join(json.dumps(f) + "\n" for f in facts))
    write(tmp_path, preflight, {"status": "passed", "checks": {"native": {
        "operation": "batch_preflight", "round_id": round_id, "observed_at": time(15).isoformat(),
        "pages": [{"image": page, "attempt": 1, "image_version": "v001", "status": "passed",
                   "request": "story/request.json"} for page in (first, second)],
    }}})
    write(tmp_path, review, {"batch_round_id": round_id, "image_id": first, "image_sha256": "image",
                            "opened_image": True, "context_id": "isolated", "outcome": "pass",
                            "opened_at": time(42).isoformat(), "reviewed_at": time(47).isoformat()})
    write(tmp_path, patch, {})
    (tmp_path / patch).write_text(f'+  "evidence": "{review}",\n')
    write(tmp_path, "transactions/writeback.json", {"status": "passed", "archive_paths": {patch: "object"},
                                                   "checks": {"native": {"work_order": work_order}}})
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                  "commit", "-qm", "test", "--date", time(50).isoformat()]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    wave = measure(tmp_path, work_order, round_id, set())["rounds"][0]
    assert [page["status"] for page in wave["pages"]] == ["completed", "preflight_passed_no_start", "in_flight"]
    assert wave["pages"][0]["preflight_to_first_send_seconds"] == 5
    assert wave["pages"][1]["preflight_to_first_send_seconds"] is None
    assert wave["generation"]["completed"] == wave["generation"]["in_flight"] == 1
    assert wave["generation"]["occupied_seconds"] == 20
    assert wave["review"]["occupied_seconds"] == 5
    assert [item["review_evidence"] for item in wave["writeback_receipts"]] == [review]

    wave = measure(tmp_path, work_order, round_id, {second})["rounds"][0]
    assert [page["image"] for page in wave["pages"]] == [second]
    assert wave["generation"]["occupied_seconds"] is None
    assert not wave["review"]["reports"]
    assert not wave["writeback_receipts"]
