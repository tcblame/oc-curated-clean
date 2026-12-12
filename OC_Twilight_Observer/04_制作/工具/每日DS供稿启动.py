#!/usr/bin/env python3
"""按生产仓检查上一批终版，放行后在私库接续 DS 供稿。"""

from __future__ import annotations

import argparse
from datetime import date, datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

from 漫画清单存储 import read_bytes


PRODUCTION = Path("OC_Twilight_Observer/04_制作")
BRANCH = "codex/curated"
SHANGHAI = ZoneInfo("Asia/Shanghai")
CYCLE_ID = re.compile(r"WEIYANG-(\d{4})(\d{2})(\d{2})")
TRANSIENT_GIT = re.compile(
    r"timed out|timeout|could not connect|couldn't connect|failed to connect|"
    r"could not resolve|connection reset|early eof|gnutls|ssl_error|http/2 stream|"
    r"requested url returned error: 50[234]",
    re.IGNORECASE,
)


def write_json(path: Path, data: dict) -> None:
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def git_text(checkout: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=checkout, text=True).strip()


def pull(checkout: Path, proxy: str, repository: str) -> str:
    origin = git_text(checkout, "remote", "get-url", "origin").removesuffix(".git")
    if origin not in {f"https://github.com/tcblame/{repository}", f"git@github.com:tcblame/{repository}"}:
        raise RuntimeError(f"供稿目录的 origin 与 tcblame/{repository} 不符")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    command = [
        "timeout", "--kill-after=5s", "35s", "git", "-c", f"remote.origin.proxy={proxy}",
        "pull", "--ff-only", "--no-stat", "origin", BRANCH,
    ]
    result = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True)
    if result.returncode in {124, 137} or (
        result.returncode and TRANSIENT_GIT.search(result.stderr)
    ):
        result = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True)
    if result.returncode:
        reason = result.stderr.strip().splitlines()
        raise RuntimeError(f"Git 代理拉取失败（{result.returncode}）{reason[0][:250] if reason else ''}")
    head = git_text(checkout, "rev-parse", "HEAD")
    if head != git_text(checkout, "rev-parse", "FETCH_HEAD") or git_text(checkout, "status", "--porcelain"):
        raise RuntimeError("供稿检查目录没有落在干净的远端提交上")
    return head


def read_gate(checkout: Path) -> dict:
    result = subprocess.run(
        [sys.executable, "-B", str(PRODUCTION / "工具/漫画生产清单.py"), "--gate", "ds-supply"],
        cwd=checkout, capture_output=True, text=True, timeout=120,
    )
    if result.returncode not in {0, 1}:
        raise RuntimeError(f"终版检查无法运行（{result.returncode}）")
    data = json.loads(result.stdout)
    if (not isinstance(data, dict) or data.get("gate") != "ds-supply"
            or data.get("ok") is not (result.returncode == 0) or data.get("expected_count") != 10):
        raise RuntimeError("终版检查缺少有效的十篇结果")
    if data["ok"] and (data.get("final_pass_count") != 10 or data.get("errors")):
        raise RuntimeError("终版检查的通过数量与结果不一致")
    return data


def cycle_date(cycle_id: str) -> date:
    match = CYCLE_ID.fullmatch(cycle_id)
    if not match:
        raise ValueError(f"无法识别批次 {cycle_id}")
    return date(*(int(value) for value in match.groups()))


def next_batch(checkout: Path, assignment: Path, previous: str, today: date, *,
               archive: Path) -> tuple[str, set[str]]:
    production = checkout / PRODUCTION
    manifest = json.loads(read_bytes(production / "漫画生产清单.json"))
    recorded = json.loads(assignment.read_text(encoding="utf-8")) if assignment.is_file() else {}
    queued = manifest["daily_production_policy"].get("queued_cycle_id")
    queues = {}
    for root in (production, archive / PRODUCTION):
        for path in sorted((root / "每日故事任务").glob("????-??-??.json")):
            row = json.loads(path.read_text(encoding="utf-8"))
            if row.get("stories") or row.get("missing_slots"):
                queues.setdefault(row["cycle_id"], []).extend(row.get("stories", []))

    if recorded.get("previous_cycle_id") == previous:
        target = recorded["next_cycle_id"]
    elif queued and cycle_date(queued) > cycle_date(previous):
        target = queued
    else:
        target = next(
            (cycle for cycle in sorted(queues) if cycle_date(cycle) > cycle_date(previous)),
            f"WEIYANG-{today:%Y%m%d}",
        )

    day = cycle_date(target)
    if day <= cycle_date(previous):
        return "", set()
    ready = {
        story["story_id"] for story in manifest["stories"]
        if story.get("cycle_id") == target and story.get("source_story")
    }
    ready.update(
        story["story_id"] for story in queues.get(target, [])
        if story.get("state") == "ready_for_dot"
    )
    slots = {f"DS{day:%Y%m%d}-{slot:02d}" for slot in range(1, 11)}
    return target, ready & slots


def worker_checkout(checkout: Path, worker: Path, head: str, proxy: str) -> Path:
    if not worker.exists():
        worker.parent.mkdir(parents=True, exist_ok=True)
        git_text(checkout, "worktree", "add", "--quiet", "--detach", str(worker), head)
    worker = worker.resolve(strict=True)
    shared = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git_text(worker, *shared) != git_text(checkout, *shared):
        raise RuntimeError("供稿工作树没有连接到本项目")
    git_text(worker, "config", "--worktree", "remote.origin.proxy", proxy)
    return worker


def supply_prompt(worker: Path, head: str, previous: str, target: str, ready: set[str], *, ds_entry: Path, archive_head: str) -> str:
    return f"""用户已明确授权本轮待放行的后台供稿。生产仓已核对 {head}，活动批 {previous} 的终版门禁已通过 10/10。
你只负责派工。立刻用 spawn_agent 创建一个子 Agent，明确设置 model=gpt-6.2-sol、reasoning_effort=max、fork_turns=none。只派这一个，并等待它完成。无需重做门禁或读生产日志，你不写故事或分镜。
把以下内容完整交给子 Agent。

你是本轮唯一供稿执行者。私库工作树 {worker}，私库基线 {archive_head}，生产提交 {head}，上一批 {previous} 已完成。只续供 {target}，沿用该批日期 {cycle_date(target)} 和原 story_id。已知正文身份 {', '.join(sorted(ready)) or '无'}，确认真实文件后只补缺口。工作树中可能有尚未入库的原请求和回稿，终态未知先核实，禁止重发已回稿或终态未知的请求。原有稿件、ID、历史和回执保留。
按生产目录 {ds_entry.parents[3]} 中的两级 AGENTS.md 和 OC_Twilight_Observer/04_制作/模板/每日十篇故事与分镜.md 执行。该目录只读，私稿和回执只在私库处理。使用本次拉取后的 DS 调用脚本 {ds_entry} 和 comic-story-production。全部正文、对白、旁白与任务单来自 DS。新故事使用 --free-story --prefix，前缀只给已确认的背景、人物与世界观。题目和情节由 DS 自定，禁止代拟标题、事件、结局或对白。入口保留「尽量有人味，说人话，贴合现实」。先读成稿，核对人物、信息、物件因果和跨篇雷同，问题原样交还作者。制作任务单从成稿提取，逐项回查本篇，串入别篇物件、说话人不符或违反设定的稿件不得交接。旧篇修订沿用原批绑定。相同批次在同一目录逐篇续接 DS 对话，每篇核对实返缓存用量并报告命中、未命中或未知。使用工作树已配置的 Git 代理。在远端有并发提交时按项目既有流程合入本轮确切文件，不强推。
本轮只做故事、制作任务、真实回执及该批索引。按篇验证并同步私库 codex/curated，回读提交。分镜、生图、审核与发布归 Dot。你不得继续派其他子 Agent。结束时报告已入库篇数、实际缺口、回读提交和阻塞。

你收到子 Agent 的结果后只做简短汇总，然后结束本轮。"""


def launch_luna(codex: str, checkout: Path, prompt: str, log: Path, *, sandbox: str = "danger-full-access") -> int:
    command = [
        codex, "--ask-for-approval", "never", "exec", "--json", "--sandbox", sandbox,
        "--model", "gpt-6-luna", "-c", 'model_reasoning_effort="low"',
        "-c", "agents.max_concurrent_threads_per_session=1",
        "-c", 'agents.default_subagent_model="gpt-6.2-sol"',
        "-c", 'agents.default_subagent_reasoning_effort="max"',
        "--cd", str(checkout), "-",
    ]
    with log.open("x", encoding="utf-8") as output:
        return subprocess.run(command, cwd=checkout, input=prompt, text=True, stdout=output,
                              stderr=subprocess.STDOUT).returncode


def supply(args: argparse.Namespace, state: Path, start: datetime, report: dict) -> int:
    checkout = args.checkout.resolve(strict=True)
    head = pull(checkout, args.proxy, "oc-curated-clean")
    report["source_commit"] = head
    gate = read_gate(checkout)
    report.update(previous_cycle_id=gate.get("active_cycle_id"),
                  final_pass_count=gate.get("final_pass_count"), expected_count=10)
    if not gate["ok"]:
        report.update(status="WAIT", reason="上一批终版未全部通过",
                      first_issue=next(iter(gate.get("errors", [])), ""))
        return 0

    archive = args.archive_checkout.resolve(strict=True)
    archive_head = pull(archive, args.proxy, "oc-curated")
    report["archive_commit"] = archive_head
    previous = gate["active_cycle_id"]
    assignment = state / "successor.json"
    target, ready = next_batch(checkout, assignment, previous, start.date(), archive=archive)
    report.update(next_cycle_id=target, supplied_count=len(ready))
    if not target or len(ready) == 10:
        report.update(status="WAIT", reason="下一批供稿已齐，等待 Dot 接续" if target else "当日已有活动批")
        return 0

    write_json(assignment, {"previous_cycle_id": previous, "next_cycle_id": target})
    worker = worker_checkout(archive, state / "worktrees" / target, archive_head, args.proxy)
    log = state / f"luna-{start:%Y%m%dT%H%M%S%f}-{target}.jsonl"
    report.update(status="RUNNING", log=str(log))
    write_json(state / "last-run.json", report)
    ds_entry = checkout / PRODUCTION / "工具/DS故事调用.py"
    prompt = supply_prompt(worker, head, previous, target, ready, ds_entry=ds_entry, archive_head=archive_head)
    result = launch_luna(args.codex, worker, prompt, log)
    report.update(status="LUNA_EXITED" if result == 0 else "ERROR", luna_started=True, luna_exit_code=result)
    return result


def run(args: argparse.Namespace) -> int:
    state = args.state_dir.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    start = datetime.now(SHANGHAI)
    with (state / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"status": "BUSY", "luna_started": False}))
            return 0

        report = {"started_at": start.isoformat(timespec="seconds"), "luna_started": False}
        try:
            result = supply(args, state, start, report)
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
            report.update(status="ERROR", reason=str(error)[:350])
            result = 1
        report["finished_at"] = datetime.now(SHANGHAI).isoformat(timespec="seconds")
        write_json(state / "last-run.json", report)
        print(json.dumps(report, ensure_ascii=False))
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="oc-curated-clean 独立生产检查目录")
    parser.add_argument("--archive-checkout", type=Path, required=True, help="oc-curated 私库供稿目录")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--proxy", required=True)
    parser.add_argument("--codex", default="codex")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
