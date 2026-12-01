#!/usr/bin/env python3
"""在同一 TaskSpec/共享账本内，对可核对的短时网络故障做有界重试。

这个脚本不把多个 HTTP 请求藏在一次预算记录里：每次调用视觉工作流都会
预占一个请求号。没有 HTTP 响应时，脚本只在确认没有本地 URL、输出或恢复清单，
且审计日志明确记录了 ``http_response_received=false`` 后，才把该请求收口为
``request-failed``；参数、鉴权、余额、模型、内容安全和已拿到 URL 的请求立即停止。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TOOL_DIR.parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 生图配置 import DEFAULT_ENV_PATH

import 视觉执行状态 as state_machine
import 视觉请求预算 as request_budget
import 视觉工作流 as workflow


DEFAULT_MAX_ATTEMPTS = 10
MIN_MAX_ATTEMPTS = 3
MAX_MAX_ATTEMPTS = 10
DEFAULT_DELAY_SECONDS = 30
MIN_DELAY_SECONDS = 30
MAX_DELAY_SECONDS = 30


def _json_line(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL audit file without returning raw response bodies."""

    rows: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _transport_evidence(task: dict[str, Any], request: dict[str, Any]) -> str | None:
    """Return a short evidence string only for a confirmed no-response failure."""

    output = task["output_path"]
    part = output.with_suffix(output.suffix + ".part")
    manifest = task["manifest"]
    archive = task.get("archive_output_path")
    paths = [output, part, manifest]
    if isinstance(archive, Path):
        paths.append(archive)
    if any(path.exists() for path in paths):
        return None
    client_request_id = request.get("client_request_id")
    prompt_version = request.get("prompt_version")
    started_at = request.get("started_at")
    if (not isinstance(client_request_id, str) or not client_request_id) and (
        not isinstance(prompt_version, str) or not prompt_version
    ):
        return None
    response_root = workflow.client_module().RUNTIME_LOG_DIR / workflow.client_module().REQUEST_RESPONSE_LOG_DIRNAME
    matches: list[Path] = []
    for candidate in sorted(response_root.glob("*/*.jsonl")):
        for row in _json_line(candidate):
            if row.get("logical_task_id") != task.get("logical_task_id"):
                continue
            if isinstance(client_request_id, str) and client_request_id:
                if row.get("client_request_id") != client_request_id:
                    continue
            else:
                if row.get("prompt_version") != prompt_version:
                    continue
                # The delivery ledger does not contain the provider client id;
                # fall back to the same prompt version only after this request
                # started, so an older transport error cannot be misattributed.
                if isinstance(started_at, str):
                    recorded_at = row.get("recorded_at")
                    try:
                        if isinstance(recorded_at, str):
                            started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                            recorded = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
                            if recorded < started:
                                continue
                    except ValueError:
                        continue
            if row.get("event") != "generation-transport-error":
                continue
            response = row.get("response")
            if isinstance(response, dict) and response.get("http_response_received") is False:
                matches.append(candidate)
                break
    if not matches:
        return None
    return (
        "已核对短时传输失败："
        f"{matches[-1].relative_to(PROJECT_ROOT).as_posix()} 记录 client_request_id={client_request_id} "
        "且 http_response_received=false；正式输出、.part、恢复清单和归档输出均不存在；"
        "Provider 不支持结果查询或幂等键，因此本次只收口为 request-failed，不把未知结果当成功。"
    )


def _reconcile_unknown(task: dict[str, Any]) -> bool:
    """Close one remote-unknown request only when the local evidence is sufficient."""

    state = state_machine.verify_task_state(PROJECT_ROOT, task, allow_unhashed_output=True)
    budget = request_budget.read(workflow.client_module().RUNTIME_LOG_DIR, task)
    unresolved = [item for item in budget["requests"] if item.get("status") in request_budget.UNRESOLVED]
    if not unresolved:
        return True
    if len(unresolved) != 1 or unresolved[0].get("status") != "remote-unknown":
        raise RuntimeError("当前存在在途或可恢复请求，不能把它当作短时失败重试。")
    request = unresolved[0]
    evidence = _transport_evidence(task, request)
    if evidence is None:
        raise RuntimeError("没有足够证据确认远端未取得结果；请先人工核对 Provider 控制台或恢复 URL。")
    number = int(request["number"])
    request_budget.reconcile(
        workflow.client_module().RUNTIME_LOG_DIR,
        task,
        number,
        "request-failed",
        evidence=evidence,
    )
    state_machine.transition_task_state(
        PROJECT_ROOT,
        task,
        "DESIGN",
        reason=evidence,
        authorization_status="absent",
        resolve_reconciliation=True,
    )
    return True


def _request_failure_is_retryable(task: dict[str, Any]) -> bool:
    """只允许 Provider 明确标记为 retryable 的 HTTP 失败进入下一轮。

    ``request-failed`` 只是生命周期收口状态，不能单独证明失败可重试。
    尤其是 400/401/402/403/404、参数错误、鉴权错误和安全拒绝，都必须
    在这里被挡住；请求审计中的 ``retryable`` 是唯一可自动重试的证据。
    """

    try:
        audit_path = workflow.client_module().request_audit_path(task)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    rows = _json_line(audit_path)
    for row in reversed(rows):
        if row.get("logical_task_id") != task.get("logical_task_id"):
            continue
        retryable = row.get("retryable")
        if isinstance(retryable, bool):
            return retryable
        # An audit row without an explicit decision is not safe to retry.
        return False
    return False


def _sleep_between_calls(task: dict[str, Any], delay_seconds: int) -> None:
    """Honor the requested delay, accounting for time already elapsed."""

    budget = request_budget.read(workflow.client_module().RUNTIME_LOG_DIR, task)
    starts = [
        item.get("started_at")
        for item in budget["requests"]
        if isinstance(item, dict) and isinstance(item.get("started_at"), str)
    ]
    if not starts:
        return
    try:
        last = datetime.fromisoformat(str(starts[-1]).replace("Z", "+00:00"))
        if last.tzinfo is None:
            return
        remaining = delay_seconds - (datetime.now(timezone.utc) - last.astimezone(timezone.utc)).total_seconds()
    except ValueError:
        return
    if remaining > 0:
        time.sleep(remaining)


def run(spec_path: Path, env_path: Path, *, max_attempts: int, delay_seconds: int) -> int:
    if not MIN_MAX_ATTEMPTS <= max_attempts <= MAX_MAX_ATTEMPTS:
        raise ValueError(f"max_attempts 必须在 {MIN_MAX_ATTEMPTS}–{MAX_MAX_ATTEMPTS} 之间。")
    if not MIN_DELAY_SECONDS <= delay_seconds <= MAX_DELAY_SECONDS:
        raise ValueError(f"delay_seconds 必须在 {MIN_DELAY_SECONDS}–{MAX_DELAY_SECONDS} 秒之间。")
    client = workflow.client_module()
    client.validate_runtime()
    dotenv = client.load_dotenv(env_path)
    prepared = workflow.prepare(spec_path, root=PROJECT_ROOT, client=client)
    request_budget.ensure_extension(client.RUNTIME_LOG_DIR, prepared["task"])
    task = prepared["task"]
    calls = 0
    for cycle in range(max_attempts):
        prepared = workflow.prepare(spec_path, root=PROJECT_ROOT, client=client)
        task = prepared["task"]
        request_budget.ensure_extension(client.RUNTIME_LOG_DIR, task)
        current = state_machine.verify_task_state(PROJECT_ROOT, task, allow_unhashed_output=True)
        if current["state"] == "RECONCILIATION_REQUIRED":
            _reconcile_unknown(task)
            if calls:
                _sleep_between_calls(task, delay_seconds)
            continue
        if current["state"] in {"GENERATED", "REVIEWED", "CLOSED"}:
            break
        budget = request_budget.read(client.RUNTIME_LOG_DIR, task)
        if len(budget["requests"]) >= budget["maximum"]:
            raise RuntimeError(f"共享预算已耗尽：{len(budget['requests'])}/{budget['maximum']}。")
        calls += 1
        try:
            workflow.run_prepared(prepared, dotenv, PROJECT_ROOT, client)
        except Exception as exc:  # state/ledger decide whether this is retryable
            after = state_machine.verify_task_state(PROJECT_ROOT, task, allow_unhashed_output=True)
            print(json.dumps({"cycle": cycle + 1, "calls": calls, "error_type": type(exc).__name__, "state": after["state"]}, ensure_ascii=False))
            if after["state"] == "RECONCILIATION_REQUIRED":
                if cycle + 1 < max_attempts:
                    continue
                raise
            budget_after = request_budget.read(client.RUNTIME_LOG_DIR, task)
            last_status = budget_after["requests"][-1].get("status") if budget_after["requests"] else None
            if last_status != "request-failed" or cycle + 1 >= max_attempts:
                raise
            if not _request_failure_is_retryable(task):
                raise
            _sleep_between_calls(task, delay_seconds)
            continue
        print(json.dumps({"cycle": cycle + 1, "calls": calls, "state": "model-call-completed"}, ensure_ascii=False))
        break
    result = workflow.status(spec_path, root=PROJECT_ROOT)
    print(json.dumps(result, ensure_ascii=False))
    output = PROJECT_ROOT / result.get("output", "")
    if output.is_file():
        print(output.resolve())
        return 0
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=DEFAULT_MAX_ATTEMPTS,
        help="最多模型调用次数（含第一次；当前用户授权默认 10 次）",
    )
    parser.add_argument(
        "--delay-seconds",
        type=int,
        default=DEFAULT_DELAY_SECONDS,
        help="相邻可重试模型调用的最短间隔（当前用户授权为 30 秒）",
    )
    args = parser.parse_args()
    try:
        return run(args.spec, args.env, max_attempts=args.max_attempts, delay_seconds=args.delay_seconds)
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
