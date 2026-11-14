#!/usr/bin/env python3
"""Run the installed Codex image-generation CLI from a legacy task file.

Secrets and the Base URL come only from a local dotenv-style file. The script
does not depend on persistent Windows user/system environment variables. New
TaskSpec tasks are rejected here and must use ``视觉工作流.py`` so their
cross-version delivery budget and recovery manifest stay authoritative.
"""

from __future__ import annotations

import atexit
import argparse
import hashlib
import json
import os
import queue
import random
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


PROJECT_ROOT = Path(__file__).resolve().parents[3]
PROXY_ENV_NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "OPENAI_PROXY",
    "openai_proxy",
)
QUALITY_VALUES = {"low", "medium", "high", "auto"}
OUTPUT_FORMAT_VALUES = {"png", "jpeg", "webp"}
MODERATION_VALUES = {"", "auto", "low"}
BACKGROUND_VALUES = {"", "auto", "opaque", "transparent"}
DATA_URI_RE = re.compile(
    r"data:image/[^;,\s]+;base64,[A-Za-z0-9+/=_\r\n-]+",
    re.IGNORECASE,
)
LONG_BASE64_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{64,}(?![A-Za-z0-9+/=_-])"
)
IMAGE_BLOCK_RE = re.compile(
    r"(?:\b(?:input_image|image_url|image_data|image_base64|image_block)\b|"
    r"[\"']type[\"']\s*:\s*[\"']（历史路径 `?:image|input_image`；仅溯源，当前不可用）[\"'])",
    re.IGNORECASE,
)

VISUAL_TOOL_DIR = PROJECT_ROOT / "04_制作" / "工具"
if str(VISUAL_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_TOOL_DIR))

from 视觉执行状态 import (  # noqa: E402
    ExecutionStateConflict,
    ExecutionStateError,
    assert_model_call_allowed as assert_canonical_model_call_allowed,
    record_task_stage,
    transition_task_state,
)
from 面板路线判定 import assert_model_call_allowed as assert_panel_route_model_call  # noqa: E402
from 视觉输出协议 import OutputReservationError, reserve_output_path  # noqa: E402


class ConfigError(RuntimeError):
    """Raised when a local configuration is invalid or unsafe."""


@dataclass
class AttemptResult:
    number: int
    scheduled_seconds: float
    started_seconds: float
    duration_seconds: float
    exit_code: int | None
    timed_out: bool
    output_exists: bool
    calling_marker: bool
    wrote_marker: bool
    delivery_confirmed: bool
    process_tree_terminated: bool
    sdk_http_request_budget: int
    retry_delay_seconds: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "number": self.number,
            "scheduled_seconds": round(self.scheduled_seconds, 3),
            "started_seconds": round(self.started_seconds, 3),
            "duration_seconds": round(self.duration_seconds, 3),
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "output_exists": self.output_exists,
            "calling_marker": self.calling_marker,
            "wrote_marker": self.wrote_marker,
            "delivery_confirmed": self.delivery_confirmed,
            "process_tree_terminated": self.process_tree_terminated,
            "sdk_http_request_budget": self.sdk_http_request_budget,
            "retry_delay_seconds": (
                round(self.retry_delay_seconds, 3)
                if self.retry_delay_seconds is not None
                else None
            ),
        }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def detect_sdk_requests_per_cli_attempt() -> int:
    """Return the installed SDK's worst-case HTTP requests per CLI call."""

    try:
        from openai._constants import DEFAULT_MAX_RETRIES
    except Exception as exc:
        raise ConfigError(
            "无法读取 OpenAI SDK 的默认重试次数；正式执行拒绝。"
        ) from exc
    if isinstance(DEFAULT_MAX_RETRIES, bool) or not isinstance(
        DEFAULT_MAX_RETRIES, int
    ):
        raise ConfigError("OpenAI SDK 的默认重试次数格式异常；正式执行拒绝。")
    if DEFAULT_MAX_RETRIES < 0 or DEFAULT_MAX_RETRIES > 20:
        raise ConfigError("OpenAI SDK 的默认重试次数超出安全范围；正式执行拒绝。")
    return DEFAULT_MAX_RETRIES + 1


def acquire_run_lock(path: Path):
    """Hold a one-byte OS lock so two execute processes cannot overlap."""

    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError) as exc:
        handle.close()
        raise ConfigError(
            "已有一份正式自助生图任务正在运行；为防止并发外发，本次拒绝。"
        ) from exc
    handle.seek(0)
    handle.truncate()
    handle.write(
        json.dumps(
            {"pid": os.getpid(), "started_at": utc_now_iso()},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    handle.flush()
    return handle


def release_run_lock(handle) -> None:
    if handle is None or handle.closed:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def terminate_process_tree(process: subprocess.Popen[str]) -> bool:
    """Terminate the exact CLI process and all of its descendants."""

    if process.poll() is not None:
        return False
    terminated = True
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            terminated = False
    return terminated


def load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"无法读取任务 JSON：{path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("任务 JSON 顶层必须是对象。")
    return data


def load_dotenv(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ConfigError(f"无法读取本地配置文件：{path}：{exc}") from exc
    values: dict[str, str] = {}
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ConfigError(f"{path.name} 第 {line_number} 行缺少等号。")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"{path.name} 第 {line_number} 行键名无效：{key!r}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    return values


def resolve_project_path(
    project_root: Path,
    raw: object,
    label: str,
    *,
    must_exist: bool = False,
) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} 必须是非空路径。")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = project_root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(project_root)
    except ValueError as exc:
        raise ConfigError(f"{label} 必须位于项目目录内：{candidate}") from exc
    if must_exist and not candidate.exists():
        raise ConfigError(f"{label} 不存在：{candidate}")
    return candidate


def require_path_in_project(project_root: Path, candidate: Path, label: str) -> Path:
    candidate = candidate.expanduser().resolve()
    try:
        candidate.relative_to(project_root)
    except ValueError as exc:
        raise ConfigError(f"{label} 必须位于项目目录内：{candidate}") from exc
    return candidate


def resolve_imagegen_cli(dotenv: dict[str, str]) -> Path:
    raw = dotenv.get("IMAGEGEN_CLI", "").strip()
    if raw:
        path = Path(raw).expanduser().resolve()
    else:
        path = (
            Path.home()
            / ".codex"
            / "skills"
            / ".system"
            / "imagegen"
            / "scripts"
            / "image_gen.py"
        ).resolve()
    if path.name != "image_gen.py" or not path.is_file():
        raise ConfigError(f"找不到官方 image_gen.py：{path}")
    normalized = str(path).replace("\\", "/").lower()
    if "/skills/.system/imagegen/scripts/image_gen.py" not in normalized:
        raise ConfigError("IMAGEGEN_CLI 必须指向 Codex imagegen Skill 的官方 image_gen.py。")
    return path


def require_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"任务参数 {key!r} 必须是非空字符串。")
    return value.strip()


def require_int(
    data: dict[str, Any],
    key: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"任务参数 {key!r} 必须是整数。")
    if value < minimum or value > maximum:
        raise ConfigError(f"任务参数 {key!r} 必须在 {minimum}–{maximum} 之间。")
    return value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def redact(text: str, secrets: list[str]) -> str:
    redacted = text
    for secret in sorted((item for item in secrets if item), key=len, reverse=True):
        redacted = redacted.replace(secret, "***REDACTED***")
    return redacted


def summarize_tool_output(text: str, secrets: list[str], *, max_line_chars: int = 1600) -> str:
    """只保留可诊断的短文本，阻断图片块、data URI 和长 Base64。"""

    # Apply the payload filters before splitting lines so MIME-wrapped Base64
    # cannot bypass the redaction one short line at a time.
    sanitized = DATA_URI_RE.sub("[IMAGE_DATA_OMITTED]", redact(text, secrets))
    rendered: list[str] = []
    for raw_line in sanitized.splitlines():
        line = raw_line
        line = LONG_BASE64_RE.sub("[BASE64_OMITTED]", line)
        if IMAGE_BLOCK_RE.search(line):
            line = IMAGE_BLOCK_RE.sub("[IMAGE_BLOCK_OMITTED]", line)
        if len(line) > max_line_chars:
            line = line[:max_line_chars] + "...[OUTPUT_TRUNCATED]"
        if line.strip():
            rendered.append(line)
    return "\n".join(rendered)


def safe_filename(value: str) -> str:
    normalized = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", value).strip("._")
    return normalized[:80] or "自助生图任务"


def model_call_in_flight_for_attempt(
    attempt_number: int, first_attempt_number: int
) -> bool | None:
    """Open the external-call gate once; later retries keep it unchanged."""

    return True if attempt_number == first_attempt_number else None


def build_execution_state_task(
    task: dict[str, Any],
    task_path: Path,
    resolved: dict[str, Any],
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Adapt the historical CLI task shape to the shared state contract."""

    state_task = dict(task)
    state_task.update(
        {
            "task_path": task_path,
            "logical_task_id": str(task.get("logical_task_id") or task.get("task_name") or "").strip(),
            "prompt_version": str(task.get("prompt_version") or "").strip() or None,
            "prompt": resolved["prompt"],
            "preflight": resolved["preflight"],
            "output_path": resolved["output"],
            "references": list(resolved["images"]),
            "max_generation_attempts": settings["max_attempts"],
            "attempts_completed": 0,
        }
    )
    return state_task


def build_child_environment(
    dotenv: dict[str, str], proxy_mode: str, *, dry_run: bool
) -> tuple[dict[str, str], list[str]]:
    child = os.environ.copy()
    for name in (*PROXY_ENV_NAMES, "OPENAI_API_KEY", "OPENAI_BASE_URL"):
        child.pop(name, None)

    base_url = dotenv.get("OPENAI_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        raise ConfigError("生图.env 中缺少 OPENAI_BASE_URL。")
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ConfigError("OPENAI_BASE_URL 必须是完整的 https:// 地址。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError(
            "OPENAI_BASE_URL 不得包含用户名、密码、查询参数或片段；密钥只能填写在 OPENAI_API_KEY。"
        )

    api_key = dotenv.get("OPENAI_API_KEY", "").strip()
    if not dry_run and (not api_key or api_key in {"请填写", "CHANGE_ME"}):
        raise ConfigError("请先在生图.env 中填写 OPENAI_API_KEY。")
    if api_key:
        child["OPENAI_API_KEY"] = api_key
    child["OPENAI_BASE_URL"] = base_url
    child["PYTHONUNBUFFERED"] = "1"

    proxy_url = dotenv.get("PROXY_URL", "").strip()
    if proxy_mode == "on":
        if not proxy_url:
            raise ConfigError("proxy_mode 为 on，但生图.env 中的 PROXY_URL 为空。")
        proxy_parsed = urlparse(proxy_url)
        if proxy_parsed.scheme not in {"http", "https", "socks5", "socks5h"}:
            raise ConfigError("PROXY_URL 必须使用 http、https、socks5 或 socks5h。")
        child["HTTP_PROXY"] = proxy_url
        child["HTTPS_PROXY"] = proxy_url
        child["http_proxy"] = proxy_url
        child["https_proxy"] = proxy_url
    elif proxy_mode != "off":
        raise ConfigError("proxy_mode 只能是 off 或 on。")

    return child, [api_key, proxy_url]


def build_command(
    cli_path: Path,
    task: dict[str, Any],
    project_root: Path,
    *,
    dry_run: bool,
) -> tuple[list[str], dict[str, Any]]:
    mode = require_string(task, "mode")
    if mode not in {"generate", "edit"}:
        raise ConfigError("mode 只能是 generate 或 edit。")
    model = require_string(task, "model")
    if not model.startswith("gpt-image-"):
        raise ConfigError("model 必须是 gpt-image-* 模型。")

    prompt = resolve_project_path(
        project_root, task.get("prompt_file"), "prompt_file", must_exist=True
    )
    output = resolve_project_path(project_root, task.get("output"), "output")
    preflight = resolve_project_path(
        project_root,
        task.get("preflight_file"),
        "preflight_file",
        must_exist=True,
    )
    audit_log = resolve_project_path(project_root, task.get("audit_log"), "audit_log")

    raw_images = task.get("input_images", [])
    if not isinstance(raw_images, list):
        raise ConfigError("input_images 必须是数组。")
    images = [
        resolve_project_path(project_root, raw, "input_images", must_exist=True)
        for raw in raw_images
    ]
    if mode == "generate" and images:
        raise ConfigError("generate 模式不能填写 input_images；参考图生成应改为 edit。")
    if mode == "edit" and not images:
        raise ConfigError("edit 模式至少需要一张 input_images。")
    for image in images:
        if image.stat().st_size >= 50 * 1024 * 1024:
            raise ConfigError(f"输入图片必须小于 50MB：{image}")
    image_hashes = [sha256_file(image) for image in images]
    if len(image_hashes) != len(set(image_hashes)):
        raise ConfigError("同一逻辑请求不得重复附带同一内容的 input_images。")

    raw_mask = task.get("mask", "")
    mask: Path | None = None
    if raw_mask:
        if mode != "edit":
            raise ConfigError("mask 只能用于 edit。")
        mask = resolve_project_path(project_root, raw_mask, "mask", must_exist=True)

    params = task.get("model_parameters")
    if not isinstance(params, dict):
        raise ConfigError("model_parameters 必须是对象。")
    size = require_string(params, "size")
    if size != "auto" and not re.fullmatch(r"\d+x\d+", size):
        raise ConfigError("size 必须是 auto 或 WIDTHxHEIGHT。")
    quality = require_string(params, "quality")
    if quality not in QUALITY_VALUES:
        raise ConfigError(f"quality 必须是 {sorted(QUALITY_VALUES)}。")
    output_format = require_string(params, "output_format")
    if output_format not in OUTPUT_FORMAT_VALUES:
        raise ConfigError(f"output_format 必须是 {sorted(OUTPUT_FORMAT_VALUES)}。")
    n = require_int(params, "n", minimum=1, maximum=10)
    if n != 1:
        raise ConfigError("当前项目的稳定单文件任务要求 n=1；多个变体请拆成版本化任务。")

    background = str(params.get("background") or "").strip()
    moderation = str(params.get("moderation") or "").strip()
    if background not in BACKGROUND_VALUES:
        raise ConfigError(f"background 必须是 {sorted(BACKGROUND_VALUES)}。")
    if moderation not in MODERATION_VALUES:
        raise ConfigError(f"moderation 必须是 {sorted(MODERATION_VALUES)}。")
    compression = params.get("output_compression")
    if compression is not None:
        if isinstance(compression, bool) or not isinstance(compression, int):
            raise ConfigError("output_compression 必须是 null 或 0–100 的整数。")
        if compression < 0 or compression > 100:
            raise ConfigError("output_compression 必须在 0–100 之间。")

    input_fidelity = str(params.get("input_fidelity") or "").strip()
    if input_fidelity:
        if mode != "edit":
            raise ConfigError("input_fidelity 只能用于 edit。")
        if model == "gpt-image-2":
            raise ConfigError("gpt-image-2 不允许设置 input_fidelity。")
        if input_fidelity not in {"low", "high"}:
            raise ConfigError("input_fidelity 只能是 low 或 high。")
    if model == "gpt-image-2" and background == "transparent":
        raise ConfigError(
            "gpt-image-2 不支持 background=transparent；请按 imagegen 流程另行选择透明路线。"
        )

    augment = params.get("augment", False)
    overwrite = params.get("overwrite", False)
    if not isinstance(augment, bool) or not isinstance(overwrite, bool):
        raise ConfigError("augment 和 overwrite 必须是 true 或 false。")
    if overwrite:
        raise ConfigError("版本化输出路径禁止覆盖；请创建新的任务版本和输出路径。")
    if output.exists() and not dry_run:
        raise ConfigError(f"输出文件已存在，拒绝覆盖：{output}")

    command = [
        sys.executable,
        str(cli_path),
        mode,
        "--model",
        model,
        "--prompt-file",
        str(prompt),
        "--n",
        str(n),
        "--size",
        size,
        "--quality",
        quality,
        "--output-format",
        output_format,
        "--out",
        str(output),
        "--augment" if augment else "--no-augment",
    ]
    if background:
        command.extend(["--background", background])
    if moderation:
        command.extend(["--moderation", moderation])
    if compression is not None:
        command.extend(["--output-compression", str(compression)])
    if overwrite:
        command.append("--force")
    for image in images:
        command.extend(["--image", str(image)])
    if mask:
        command.extend(["--mask", str(mask)])
    if input_fidelity:
        command.extend(["--input-fidelity", input_fidelity])
    if dry_run:
        command.append("--dry-run")

    resolved = {
        "mode": mode,
        "model": model,
        "prompt": prompt,
        "output": output,
        "preflight": preflight,
        "audit_log": audit_log,
        "images": images,
        "mask": mask,
        "size": size,
        "quality": quality,
        "output_format": output_format,
        "overwrite": overwrite,
    }
    return command, resolved


def retry_settings(task: dict[str, Any]) -> dict[str, Any]:
    raw = task.get("retry")
    if not isinstance(raw, dict):
        raise ConfigError("retry 必须是对象。")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("retry.enabled 必须是 true 或 false。")
    requested_max_attempts = require_int(
        raw, "max_attempts", minimum=1, maximum=20
    )
    max_external_requests = require_int(
        raw, "max_external_requests", minimum=1, maximum=100
    )
    sdk_requests_per_cli_attempt = require_int(
        raw, "sdk_requests_per_cli_attempt", minimum=1, maximum=20
    )
    max_total = require_int(raw, "max_total_seconds", minimum=0, maximum=86400)
    min_start_interval = require_int(
        raw, "min_start_interval_seconds", minimum=0, maximum=86400
    )
    max_retry_delay = require_int(
        raw, "max_retry_delay_seconds", minimum=0, maximum=86400
    )
    attempt_timeout = require_int(
        raw, "attempt_timeout_seconds", minimum=1, maximum=86400
    )
    poll = raw.get("poll_interval_seconds", 1)
    if isinstance(poll, bool) or not isinstance(poll, (int, float)):
        raise ConfigError("poll_interval_seconds 必须是数字。")
    poll = float(poll)
    if poll < 0.2 or poll > 60:
        raise ConfigError("poll_interval_seconds 必须在 0.2–60 秒之间。")
    if max_retry_delay < min_start_interval:
        raise ConfigError(
            "max_retry_delay_seconds 不能小于 min_start_interval_seconds。"
        )
    seed = raw.get("random_seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise ConfigError("random_seed 必须是整数或 null。")
    budget_limited_attempts = max_external_requests // sdk_requests_per_cli_attempt
    if budget_limited_attempts < 1:
        raise ConfigError(
            "max_external_requests 小于官方 CLI 单次最坏外发数，无法安全执行。"
        )
    effective_max_attempts = (
        min(requested_max_attempts, budget_limited_attempts) if enabled else 1
    )
    worst_case_external_requests = (
        effective_max_attempts * sdk_requests_per_cli_attempt
    )
    return {
        "enabled": enabled,
        "requested_max_attempts": requested_max_attempts,
        "max_attempts": effective_max_attempts,
        "max_external_requests": max_external_requests,
        "sdk_requests_per_cli_attempt": sdk_requests_per_cli_attempt,
        "worst_case_external_requests": worst_case_external_requests,
        "unused_external_request_budget": (
            max_external_requests - worst_case_external_requests
        ),
        "max_total_seconds": max_total,
        "min_start_interval_seconds": min_start_interval,
        "max_retry_delay_seconds": max_retry_delay,
        "attempt_timeout_seconds": attempt_timeout,
        "poll_interval_seconds": poll,
        "random_seed": seed,
    }


def compute_retry_delay(
    settings: dict[str, Any], attempt_duration_seconds: float, rng: random.Random
) -> float:
    """Choose the post-failure delay without counting API wait as retry sleep.

    Fast failures are delayed so adjacent attempt starts stay at least one
    minimum interval apart. If an attempt already lasted that long, choose a
    fresh random delay after the failure. The configured maximum is the latest
    next-start time for a fast failure and the maximum post-failure delay for a
    slow failure.
    """

    minimum = float(settings["min_start_interval_seconds"])
    maximum = float(settings["max_retry_delay_seconds"])
    duration = max(0.0, float(attempt_duration_seconds))
    if duration < minimum:
        minimum_wait = minimum - duration
        maximum_wait = max(minimum_wait, maximum - duration)
    else:
        minimum_wait = 0.0
        maximum_wait = maximum
    if maximum_wait <= minimum_wait:
        return minimum_wait
    return rng.uniform(minimum_wait, maximum_wait)


def wait_until(target: float, deadline: float | None, poll: float) -> bool:
    while True:
        now = time.monotonic()
        if now >= target:
            return True
        if deadline is not None and now >= deadline:
            return False
        remaining = target - now
        if deadline is not None:
            remaining = min(remaining, deadline - now)
        time.sleep(max(0.0, min(poll, remaining)))


def run_attempt(
    command: list[str],
    child_env: dict[str, str],
    output: Path,
    *,
    number: int,
    scheduled_seconds: float,
    task_start: float,
    attempt_timeout_seconds: int,
    poll_interval_seconds: float,
    sdk_http_request_budget: int,
    log,
    secrets: list[str],
) -> AttemptResult:
    started = time.monotonic()
    started_seconds = started - task_start
    message = f"第 {number} 次开始：任务时间 {started_seconds:.1f}s"
    print(message, flush=True)
    log.write(message + "\n")
    log.flush()

    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(
        command,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **popen_kwargs,
    )
    assert process.stdout is not None
    output_queue: queue.Queue[str | None] = queue.Queue()

    def read_output() -> None:
        try:
            for line in iter(process.stdout.readline, ""):
                output_queue.put(line)
        finally:
            output_queue.put(None)

    reader = threading.Thread(
        target=read_output,
        name=f"imagegen-output-{process.pid}",
        daemon=True,
    )
    reader.start()
    timed_out = False
    process_tree_terminated = False
    calling_marker = False
    wrote_marker = False
    reader_done = False
    attempt_deadline = started + attempt_timeout_seconds

    def emit_line(line: str) -> None:
        nonlocal calling_marker, wrote_marker
        calling_marker = calling_marker or "Calling Image API" in line
        wrote_marker = wrote_marker or "Wrote " in line
        safe_line = summarize_tool_output(line, secrets)
        if not safe_line:
            return
        print(safe_line, flush=True)
        log.write(safe_line)
        log.write("\n")
        log.flush()

    try:
        while True:
            try:
                item = output_queue.get(timeout=poll_interval_seconds)
            except queue.Empty:
                item = ""
            if item is None:
                reader_done = True
            elif item:
                emit_line(item)
            if (
                not timed_out
                and process.poll() is None
                and time.monotonic() >= attempt_deadline
            ):
                timed_out = True
                timeout_message = (
                    f"第 {number} 次触发卡死看门狗："
                    f"{attempt_timeout_seconds}s 内未结束，正在终止完整 CLI 进程树。"
                )
                print(timeout_message, file=sys.stderr, flush=True)
                log.write(timeout_message + "\n")
                log.flush()
            if timed_out and process.poll() is None:
                process_tree_terminated = (
                    terminate_process_tree(process) or process_tree_terminated
                )
            if process.poll() is not None and reader_done:
                break
    except KeyboardInterrupt:
        process_tree_terminated = terminate_process_tree(process)
        reader.join(timeout=5)
        process.stdout.close()
        raise
    reader.join(timeout=5)
    while True:
        try:
            item = output_queue.get_nowait()
        except queue.Empty:
            break
        if item:
            emit_line(item)
    process.stdout.close()
    duration = time.monotonic() - started
    output_exists = output.is_file()
    delivery_confirmed = (
        process.returncode == 0 and not timed_out and wrote_marker and output_exists
    )
    summary = (
        f"第 {number} 次结束：exit={process.returncode}，"
        f"timeout={timed_out}，duration={duration:.1f}s，output={output_exists}，"
        f"calling={calling_marker}，wrote={wrote_marker}，"
        f"tree_terminated={process_tree_terminated}，confirmed={delivery_confirmed}"
    )
    print(summary, flush=True)
    log.write(summary + "\n")
    log.flush()
    return AttemptResult(
        number=number,
        scheduled_seconds=scheduled_seconds,
        started_seconds=started_seconds,
        duration_seconds=duration,
        exit_code=process.returncode,
        timed_out=timed_out,
        output_exists=output_exists,
        calling_marker=calling_marker,
        wrote_marker=wrote_marker,
        delivery_confirmed=delivery_confirmed,
        process_tree_terminated=process_tree_terminated,
        sdk_http_request_budget=sdk_http_request_budget,
    )


def append_audit_log(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        handle.write("\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="寻常人间本地自助生图包装器")
    parser.add_argument("--task", required=True, type=Path, help="任务 JSON")
    parser.add_argument("--env", required=True, type=Path, help="本地生图.env")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="离线检查，不联网")
    mode.add_argument("--execute", action="store_true", help="真实调用，可能计费")
    args = parser.parse_args()

    script_path = Path(__file__).resolve()
    project_root = script_path.parents[3].resolve()
    tool_root = script_path.parent
    task_path = args.task.expanduser().resolve()
    env_path = args.env.expanduser().resolve()
    dry_run = bool(args.dry_run)

    try:
        task_path = require_path_in_project(project_root, task_path, "任务 JSON")
        task = load_json(task_path)
        if (
            task.get("compiled_by") == "twilight.visual-workflow/v1"
            or task.get("task_spec_file")
            or task.get("task_spec_sha256")
        ):
            raise ConfigError(
                "TaskSpec 自动编译任务不得通过旧版 imagegen 包装器执行；"
                "请使用 04_制作/工具/视觉工作流.py --run，以保留统一预算和恢复账本。"
            )
        dotenv = load_dotenv(env_path)
        cli_path = resolve_imagegen_cli(dotenv)
        proxy_mode = require_string(task, "proxy_mode")
        child_env, secrets = build_child_environment(
            dotenv, proxy_mode, dry_run=dry_run
        )
        command, resolved = build_command(
            cli_path, task, project_root, dry_run=dry_run
        )
        route = task.get("execution_route") or task.get("model_route")
        if route is None and isinstance(task.get("route"), str):
            route = task.get("route")
        if route is not None:
            try:
                assert_panel_route_model_call(
                    route,
                    model_call_count=0 if dry_run else 1,
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        settings = retry_settings(task)
        if not dry_run:
            detected_sdk_budget = detect_sdk_requests_per_cli_attempt()
            if detected_sdk_budget != settings["sdk_requests_per_cli_attempt"]:
                raise ConfigError(
                    "任务声明的 sdk_requests_per_cli_attempt 与当前 OpenAI SDK "
                    f"不一致（任务={settings['sdk_requests_per_cli_attempt']}，"
                    f"当前={detected_sdk_budget}）；为防止外发次数失控，拒绝执行。"
                )
        task_name = require_string(task, "task_name")
        retrieval_id = require_string(task, "retrieval_id")
        require_ready = task.get("require_preflight_ready", True)
        if not isinstance(require_ready, bool):
            raise ConfigError("require_preflight_ready 必须是 true 或 false。")
        if not require_ready:
            raise ConfigError("require_preflight_ready=false 已禁止；所有正式模型调用都必须经过 READY/YES。")
        operator_can_open = task.get("operator_can_open_preflight", False)
        if not isinstance(operator_can_open, bool):
            raise ConfigError("operator_can_open_preflight 必须是 true 或 false。")
        if operator_can_open:
            raise ConfigError(
                "operator_can_open_preflight 已废弃；必须先用视觉执行状态.py --authorize 写入明确授权，"
                "执行器不得自行打开 READY/YES。"
            )
        execution_state_task = build_execution_state_task(
            task, task_path, resolved, settings
        )
        try:
            canonical_state = assert_canonical_model_call_allowed(
                project_root, execution_state_task
            )
        except (ExecutionStateError, ExecutionStateConflict) as exc:
            raise ConfigError(str(exc)) from exc
        if require_ready and not (
            canonical_state["state"] == "READY"
            and canonical_state["model_call_allowed"] is True
        ):
            raise ConfigError(
                "唯一执行状态不是 READY/YES；请先由操作者明确授权，不能由包装器自动开放。"
            )
        completed_before_run = canonical_state["attempts_completed"]
        if completed_before_run >= settings["max_attempts"]:
            raise ConfigError(
                "唯一执行状态中的生成预算已经用尽，不能由官方 CLI 包装器重置尝试次数。"
            )
        first_attempt_number = completed_before_run + 1
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2

    print(f"项目：{project_root}")
    print(f"任务：{task_name}")
    print(f"模式：{resolved['mode']}；模型：{resolved['model']}")
    print(f"参数：{resolved['size']} / {resolved['quality']} / {resolved['output_format']}")
    print(f"输入图片：{len(resolved['images'])} 张")
    print(f"代理模式：{proxy_mode}")
    print(f"输出：{resolved['output']}")
    print(
        "外发预算："
        f"请求上限 {settings['max_external_requests']}；"
        f"官方 CLI 单次最坏 {settings['sdk_requests_per_cli_attempt']} 个 HTTP 请求；"
        f"请求的 CLI 次数 {settings['requested_max_attempts']}；"
        f"实际最多 {settings['max_attempts']} 次 CLI / "
        f"最坏 {settings['worst_case_external_requests']} 个 HTTP 请求；"
        f"保留 {settings['unused_external_request_budget']} 个安全余量。"
    )

    if dry_run:
        print("当前为 dry-run：不联网、不修改预检状态。")
        completed = subprocess.run(
            command,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        combined = (completed.stdout or "") + (completed.stderr or "")
        summary = summarize_tool_output(combined, secrets)
        if summary:
            print(summary)
        return 0 if completed.returncode == 0 else completed.returncode

    try:
        run_lock = acquire_run_lock(tool_root / "运行日志" / ".runner.lock")
    except ConfigError as exc:
        print(f"执行锁错误：{exc}", file=sys.stderr)
        return 3
    atexit.register(release_run_lock, run_lock)

    try:
        output_reservation = reserve_output_path(
            resolved["output"], owner="self-service-runner"
        )
    except OutputReservationError as exc:
        release_run_lock(run_lock)
        print(f"输出路径预留错误：{exc}", file=sys.stderr)
        return 3
    atexit.register(output_reservation.release)

    def finish(code: int) -> int:
        output_reservation.release()
        release_run_lock(run_lock)
        return code

    resolved["output"].parent.mkdir(parents=True, exist_ok=True)
    log_dir = tool_root / "运行日志"
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = log_dir / f"{timestamp}_{safe_filename(task_name)}.log"
    attempts: list[AttemptResult] = []
    task_start = time.monotonic()
    rng = random.Random(settings["random_seed"])
    global_deadline = (
        task_start + settings["max_total_seconds"]
        if settings["max_total_seconds"] > 0
        else None
    )
    final_status = "failed"
    interrupted = False
    delivery_confirmed = False

    try:
        with log_path.open("w", encoding="utf-8", newline="") as log:
            log.write(f"task={task_name}\n")
            log.write(f"started_at={utc_now_iso()}\n")
            log.write(f"proxy_mode={proxy_mode}\n")
            log.write(
                "request_budget="
                f"max_external:{settings['max_external_requests']},"
                f"sdk_per_cli:{settings['sdk_requests_per_cli_attempt']},"
                f"requested_cli:{settings['requested_max_attempts']},"
                f"effective_cli:{settings['max_attempts']},"
                f"worst_case_external:{settings['worst_case_external_requests']},"
                f"unused:{settings['unused_external_request_budget']}\n"
            )
            log.write(
                "retry_policy="
                f"min_start_interval:{settings['min_start_interval_seconds']},"
                f"max_retry_delay:{settings['max_retry_delay_seconds']},"
                f"attempt_timeout:{settings['attempt_timeout_seconds']},"
                f"max_total:{settings['max_total_seconds']}\n"
            )
            log.flush()
            for index in range(first_attempt_number, settings["max_attempts"] + 1):
                if resolved["output"].is_file():
                    final_status = "unverified-output"
                    break
                if global_deadline is not None and time.monotonic() >= global_deadline:
                    break
                scheduled = time.monotonic() - task_start
                try:
                    record_task_stage(
                        project_root,
                        execution_state_task,
                        stage="local-self-service-runner-active",
                        attempts_completed=index,
                        action="model-call-started",
                        reason=f"official imagegen CLI attempt {index} started",
                        # The first attempt opens the external-call window.
                        # Later retries keep that conservative lock until the
                        # final transition closes it.
                        model_call_in_flight=model_call_in_flight_for_attempt(
                            index, first_attempt_number
                        ),
                    )
                except (ExecutionStateError, ExecutionStateConflict) as exc:
                    raise ConfigError(f"模型调用前无法更新唯一执行状态：{exc}") from exc
                result = run_attempt(
                    command,
                    child_env,
                    resolved["output"],
                    number=index,
                    scheduled_seconds=scheduled,
                    task_start=task_start,
                    attempt_timeout_seconds=settings["attempt_timeout_seconds"],
                    poll_interval_seconds=settings["poll_interval_seconds"],
                    sdk_http_request_budget=settings[
                        "sdk_requests_per_cli_attempt"
                    ],
                    log=log,
                    secrets=secrets,
                )
                attempts.append(result)
                if result.delivery_confirmed:
                    delivery_confirmed = True
                    final_status = "success"
                    break
                if result.output_exists:
                    final_status = "unverified-output"
                    break
                if index >= settings["max_attempts"]:
                    break
                if global_deadline is not None and time.monotonic() >= global_deadline:
                    break
                delay = compute_retry_delay(settings, result.duration_seconds, rng)
                result.retry_delay_seconds = delay
                wait_message = (
                    f"第 {index} 次失败；请求耗时 {result.duration_seconds:.1f}s，"
                    f"下次启动前随机等待 {delay:.1f}s。"
                )
                print(wait_message, flush=True)
                log.write(wait_message + "\n")
                log.flush()
                if not wait_until(
                    time.monotonic() + delay,
                    global_deadline,
                    settings["poll_interval_seconds"],
                ):
                    break
    except KeyboardInterrupt:
        interrupted = True
        final_status = "interrupted"
        print("已收到中断，正在回收预检门禁。", file=sys.stderr)
    finally:
        output_exists = resolved["output"].is_file()
        if delivery_confirmed:
            final_status = "success"
            try:
                transition_task_state(
                    project_root,
                    execution_state_task,
                    "GENERATED",
                    reason="local-self-service-output-written-needs-view-image",
                    model_review_verdict="not_run",
                    output_path=resolved["output"],
                )
            except (ExecutionStateError, ExecutionStateConflict) as exc:
                print(f"警告：模型输出已落盘，但状态无法推进 GENERATED：{exc}", file=sys.stderr)
                final_status = "state-update-failed"
        else:
            if output_exists and final_status not in {"interrupted", "state-update-failed"}:
                final_status = "unverified-output"
            try:
                if output_exists:
                    transition_task_state(
                        project_root,
                        execution_state_task,
                        "RECONCILIATION_REQUIRED",
                        reason="local-self-service-output-exists-without-complete-delivery-evidence",
                        conflicts=[
                            "输出文件存在，但缺少退出码 0、Wrote 标记或完整交付证据；必须人工复核。",
                        ],
                        output_path=resolved["output"],
                    )
                else:
                    transition_task_state(
                        project_root,
                        execution_state_task,
                        "DESIGN",
                        reason="local-self-service-failed-no-output",
                        authorization_status="absent",
                    )
            except (ExecutionStateError, ExecutionStateConflict) as exc:
                print(f"警告：无法安全回收唯一执行状态：{exc}", file=sys.stderr)
                final_status = "state-update-failed"

        event: dict[str, Any] = {
            "ts": utc_now_iso(),
            "task_name": task_name,
            "retrieval_id": retrieval_id,
            "status": final_status,
            "mode": resolved["mode"],
            "model": resolved["model"],
            "base_url": dotenv.get("OPENAI_BASE_URL", "").rstrip("/"),
            "proxy_mode": proxy_mode,
            "request_budget": {
                "max_external_requests": settings["max_external_requests"],
                "sdk_requests_per_cli_attempt": settings[
                    "sdk_requests_per_cli_attempt"
                ],
                "requested_cli_attempts": settings["requested_max_attempts"],
                "effective_cli_attempts": settings["max_attempts"],
                "worst_case_external_requests": settings[
                    "worst_case_external_requests"
                ],
                "unused_external_request_budget": settings[
                    "unused_external_request_budget"
                ],
            },
            "logical_request_budget": {
                "max_model_requests": settings["max_attempts"],
                "max_references_per_request": len(resolved["images"]),
            },
            "prompt_file": str(resolved["prompt"]),
            "prompt_sha256": sha256_file(resolved["prompt"]),
            "input_images": [
                {"path": str(path), "sha256": sha256_file(path)}
                for path in resolved["images"]
            ],
            "size": resolved["size"],
            "quality": resolved["quality"],
            "output_format": resolved["output_format"],
            "output": str(resolved["output"]),
            "output_exists": output_exists,
            "delivery_confirmed": delivery_confirmed,
            "output_sha256": sha256_file(resolved["output"]) if output_exists else None,
            "attempts": [item.as_dict() for item in attempts],
            "elapsed_seconds": round(time.monotonic() - task_start, 3),
            "interrupted": interrupted,
            "preflight_file": str(resolved["preflight"]),
            "detail_log": str(log_path),
            "execution_state_file": str(
                execution_state_task["preflight"].parent
                / f"执行状态_{execution_state_task.get('prompt_version') or 'derived'}.json"
            ),
        }
        try:
            append_audit_log(resolved["audit_log"], event)
        except OSError as exc:
            print(f"警告：结构化运行记录写入失败：{exc}", file=sys.stderr)

    if final_status == "success":
        print(f"生成文件已写入：{resolved['output']}")
        print("预检已改为 GENERATED/NO。请通知 Codex 执行 view_image 和像素审核。")
        # Keep the absolute artifact path as the final machine-friendly line.
        print(str(resolved["output"].resolve()))
        return finish(0)
    if final_status == "unverified-output":
        print(
            "检测到输出文件，但缺少“退出码 0 + Wrote + 本地文件”完整交付证据；"
            "预检保持 DESIGN/NO，请不要把该文件视为成功成图。"
        )
    print(f"任务未确认成功；状态：{final_status}。详细日志：{log_path}")
    if output_exists:
        print(str(resolved["output"].resolve()))
    return finish(130 if interrupted else 4)


if __name__ == "__main__":
    raise SystemExit(main())
