#!/usr/bin/env python3
"""Codex app-server stdio 的图片消息边界网关。

这个适配器位于运行时进程和父 Agent 之间，处理 JSONL 消息而不读取图片：

* 父 Agent -> runtime：默认拒绝 ``input_image``、图片块和 Base64；
* runtime -> 父 Agent：丢弃 ``view_image`` 事件，拒绝其它图片载荷；
* 子 Agent 最终回执：只接受图片摘要合同，绝不转发图片字节。

仓库内没有 Codex Rust runtime 的源码，因此该文件采用 stdio proxy 方式接入。
它不会修改模型请求本身的参考图上传；模型输入和 Agent 上下文传递是两个边界。
所有拒绝/丢弃信息只写入 stderr 的短摘要，不回显原始 JSONL。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence, TextIO


TOOL_DIR = Path(__file__).resolve().parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 图片回执 import ImageReceiptError, validate_image_receipt  # noqa: E402


GATEWAY_SCHEMA = "twilight.visual-message-gateway/v1"
RECEIPT_FIELDS = frozenset(
    {
        "image_path",
        "purpose",
        "dimensions",
        "verdict",
        "hard_checks",
        "soft_notes",
        "evidence_coordinates",
    }
)
RECEIPT_REQUIRED_FIELDS = RECEIPT_FIELDS
FORBIDDEN_KEY_NAMES = frozenset(
    {
        "input_image",
        "image_url",
        "image_data",
        "image_base64",
        "image_block",
        "data_uri",
        "image_bytes",
        "raw_image",
        "raw_response_body",
        "local_image",
        "image_view",
    }
)
IMAGE_TYPE_NAMES = frozenset(
    {
        "image",
        "input_image",
        "local_image",
        "image_view",
        "image_url",
        "image_data",
        "image_output",
        "image_block",
        "view_image",
        "view_image_tool_call",
        "view_image_tool_result",
        "image_generation_output",
    }
)
VIEW_IMAGE_MARKERS = frozenset(
    {
        "view_image",
        "image_view",
        "view_image_tool_call",
        "view_image_tool_result",
        "image_view_tool_call",
        "image_view_tool_result",
        "viewimagetoolcall",
        "viewimagetoolresult",
    }
)
DATA_URI_RE = re.compile(
    r"data:image/[^;,\s]+;base64,[A-Za-z0-9+/=_\r\n-]+",
    re.IGNORECASE,
)
LONG_BASE64_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{64,}(?![A-Za-z0-9+/=_-])"
)


class GatewayPolicyError(ValueError):
    """消息触犯图片上下文边界。"""


@dataclass
class GatewayStats:
    """只保存计数，不保存原始消息或图片内容。"""

    parent_input_lines: int = 0
    runtime_output_lines: int = 0
    child_final_lines: int = 0
    forwarded_lines: int = 0
    dropped_view_image: int = 0
    blocked_image_payload: int = 0
    invalid_json: int = 0
    blocked_diagnostics: int = 0

    def as_dict(self) -> dict[str, int | str]:
        return {
            "schema": GATEWAY_SCHEMA,
            "parent_input_lines": self.parent_input_lines,
            "runtime_output_lines": self.runtime_output_lines,
            "child_final_lines": self.child_final_lines,
            "forwarded_lines": self.forwarded_lines,
            "dropped_view_image": self.dropped_view_image,
            "blocked_image_payload": self.blocked_image_payload,
            "invalid_json": self.invalid_json,
            "blocked_diagnostics": self.blocked_diagnostics,
        }


def _normalized_key(key: object) -> str:
    rendered = str(key).strip().replace("-", "_")
    rendered = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", rendered)
    return rendered.casefold()


def _normalized_marker(value: object) -> str:
    rendered = str(value).strip().replace("-", "_")
    rendered = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", rendered)
    return re.sub(r"[^a-z0-9_]+", "_", rendered.casefold()).strip("_")


FORBIDDEN_MARKER_TEXT_RE = re.compile(
    r"\b(?:input[_-]?image|image[_-]?(?:url|data|block|view)|local[_-]?image|"
    r"(?:data|delta)[_-]?base64)\b",
    re.IGNORECASE,
)


def _contains_forbidden_text(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return bool(DATA_URI_RE.search(value) or LONG_BASE64_RE.search(value))


def _contains_image_payload(value: object) -> bool:
    """递归识别图片块、Base64 和原始图片字段。

    ``image_path`` 是句柄字段，明确保留；仅在 key/type 真正表示图片字节或
    工具图片事件时阻断。这个检查不读取路径，也不尝试解析图片。
    """

    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalized_key(key)
            if (
                normalized in FORBIDDEN_KEY_NAMES
                or normalized.endswith("_base64")
                or normalized.endswith("_data_uri")
            ):
                return True
            if normalized in {"type", "event", "tool", "tool_name", "name"}:
                marker = _normalized_marker(item)
                if marker in IMAGE_TYPE_NAMES or marker.startswith("view_image"):
                    return True
            if _contains_image_payload(item):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_image_payload(item) for item in value)
    return _contains_forbidden_text(value)


def _contains_view_image_event(value: object) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalized_key(key)
            if normalized in {"type", "event", "tool", "tool_name", "name", "method"}:
                marker = _normalized_marker(item)
                if marker in VIEW_IMAGE_MARKERS or marker.startswith("view_image"):
                    return True
            if _contains_view_image_event(item):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_view_image_event(item) for item in value)
    return False


def _is_receipt_object(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    keys = set(value)
    return RECEIPT_REQUIRED_FIELDS.issubset(keys) and keys.issubset(RECEIPT_FIELDS)


def _validate_receipt(value: object) -> dict[str, Any]:
    try:
        return validate_image_receipt(value)
    except ImageReceiptError as exc:
        raise GatewayPolicyError(f"子 Agent 图片摘要回执无效：{exc}") from exc


def filter_parent_input(value: object) -> dict[str, Any]:
    """过滤父 Agent 发往 runtime 的一条 JSON 消息。

    父方向是硬阻断：不把输入图片或 ``view_image`` 请求送入父上下文边界。
    """

    if not isinstance(value, dict):
        raise GatewayPolicyError("父 Agent 输入必须是 JSON 对象。")
    if _contains_view_image_event(value):
        raise GatewayPolicyError("父 Agent 输入不得发起 view_image。")
    if _contains_image_payload(value):
        raise GatewayPolicyError("父 Agent 输入不得包含 input_image、图片块或 Base64。")
    return value


def filter_runtime_output(value: object) -> dict[str, Any] | None:
    """过滤 runtime 发往父 Agent 的消息。

    ``view_image`` 事件直接丢弃；其它图片载荷硬拒绝。返回 ``None`` 表示
    已丢弃的事件，调用方不得把它重新写入 stdout。
    """

    if not isinstance(value, dict):
        raise GatewayPolicyError("runtime 输出必须是 JSON 对象。")
    if _contains_view_image_event(value):
        return None
    if _contains_image_payload(value):
        raise GatewayPolicyError("runtime 输出不得把图片块或 Base64 带入父 Agent。")
    return value


def sanitize_child_final_message(
    value: object,
    *,
    require_receipt: bool = False,
) -> dict[str, Any]:
    """校验子 Agent 最终消息，并保留可审计的结构化短摘要。

    直接回执或 ``image_receipt``/``receipt`` 包装都会按 schema 校验。普通
    非图片 Agent 消息可以继续通过，但任何图片块、data URI 或长 Base64 都
    会被拒绝。生产审核任务可用 ``require_receipt=True`` 强制七字段回执。
    """

    if _is_receipt_object(value):
        return _validate_receipt(value)
    if isinstance(value, dict):
        explicit_receipt_keys = {"image_receipt", "imageReceipt", "receipt"}
        for key in (
            "image_receipt",
            "imageReceipt",
            "receipt",
            "payload",
            "message",
            "result",
            "content",
        ):
            candidate = value.get(key)
            if _is_receipt_object(candidate):
                normalized = dict(value)
                normalized[key] = _validate_receipt(candidate)
                if _contains_image_payload(normalized):
                    raise GatewayPolicyError("子 Agent 最终消息仍包含图片块或 Base64。")
                return normalized
            if key in explicit_receipt_keys and candidate is not None:
                raise GatewayPolicyError(f"{key} 必须是七字段结构化图片摘要对象。")
    if require_receipt:
        raise GatewayPolicyError("子 Agent 图片审核最终消息必须使用七字段结构化回执。")
    if not isinstance(value, dict):
        raise GatewayPolicyError("子 Agent 最终消息必须是 JSON 对象。")
    if _contains_image_payload(value):
        raise GatewayPolicyError("子 Agent 最终消息不得包含图片块或 Base64。")
    return value


def _filter_value(value: object, direction: str, *, require_receipt: bool, stats: GatewayStats) -> dict[str, Any] | None:
    if direction == "parent-to-runtime":
        stats.parent_input_lines += 1
        return filter_parent_input(value)
    if direction == "runtime-to-parent":
        stats.runtime_output_lines += 1
        filtered = filter_runtime_output(value)
        if filtered is None:
            stats.dropped_view_image += 1
        return filtered
    if direction == "child-final":
        stats.child_final_lines += 1
        return sanitize_child_final_message(value, require_receipt=require_receipt)
    raise GatewayPolicyError(f"未知 gateway direction：{direction}")


def filter_json_line(
    line: str,
    *,
    direction: str,
    stats: GatewayStats | None = None,
    require_receipt: bool = False,
) -> str | None:
    """过滤一行 JSONL；返回紧凑 JSON 或 ``None``，从不回传原始图片内容。"""

    active_stats = stats or GatewayStats()
    raw = line.strip()
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        active_stats.invalid_json += 1
        if _contains_forbidden_text(raw) or FORBIDDEN_MARKER_TEXT_RE.search(raw):
            active_stats.blocked_image_payload += 1
            raise GatewayPolicyError("JSONL 文本包含图片块或 Base64，已阻断。") from exc
        raise GatewayPolicyError("gateway 只接受有效 JSONL 消息。") from exc
    try:
        filtered = _filter_value(
            value,
            direction,
            require_receipt=require_receipt,
            stats=active_stats,
        )
    except GatewayPolicyError:
        active_stats.blocked_image_payload += 1
        raise
    if filtered is None:
        return None
    active_stats.forwarded_lines += 1
    return json.dumps(filtered, ensure_ascii=False, separators=(",", ":"))


def filter_child_final_line(
    line: str,
    *,
    stats: GatewayStats | None = None,
    require_receipt: bool = False,
) -> str | None:
    """子 Agent 最终通道的显式别名，便于单独接入子 Agent 进程。"""

    return filter_json_line(
        line,
        direction="child-final",
        stats=stats,
        require_receipt=require_receipt,
    )


def _summary_line(*, direction: str, action: str, reason: str) -> str:
    return json.dumps(
        {
            "schema": GATEWAY_SCHEMA,
            "direction": direction,
            "action": action,
            "reason": reason,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _safe_reason(reason: object) -> str:
    """把拒绝原因压缩成不含图片数据的诊断文本。"""

    rendered = str(reason)
    rendered = DATA_URI_RE.sub("[IMAGE_DATA_OMITTED]", rendered)
    rendered = LONG_BASE64_RE.sub("[BASE64_OMITTED]", rendered)
    return rendered[:240]


def _contains_forbidden_diagnostic(line: str) -> bool:
    lowered = line.casefold()
    return bool(
        _contains_forbidden_text(line)
        or FORBIDDEN_MARKER_TEXT_RE.search(line)
        or "data:image/" in lowered
        or ";base64," in lowered
    )


def run_stdio_gateway(
    command: Sequence[str],
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    env: dict[str, str] | None = None,
    require_child_receipt: bool = False,
    output_direction: str = "runtime-to-parent",
) -> int:
    """启动一个 app-server stdio 子进程并代理其 JSONL 通道。"""

    if not command or not all(isinstance(part, str) and part for part in command):
        raise GatewayPolicyError("gateway command 不能为空。")
    if output_direction not in {"runtime-to-parent", "child-final"}:
        raise GatewayPolicyError(f"未知 gateway output_direction：{output_direction}")
    input_stream = stdin or sys.stdin
    output_stream = stdout or sys.stdout
    error_stream = stderr or sys.stderr
    stats = GatewayStats()
    process = subprocess.Popen(
        list(command),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        start_new_session=(os.name != "nt"),
    )
    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    write_lock = threading.Lock()

    def report(direction: str, action: str, reason: str) -> None:
        with write_lock:
            error_stream.write(
                _summary_line(
                    direction=direction,
                    action=action,
                    reason=_safe_reason(reason),
                )
                + "\n"
            )
            error_stream.flush()

    def pump_runtime_output() -> None:
        try:
            for line in process.stdout:
                try:
                    filtered = filter_json_line(
                        line,
                        direction=output_direction,
                        stats=stats,
                        require_receipt=require_child_receipt,
                    )
                except GatewayPolicyError as exc:
                    report(output_direction, "blocked", str(exc))
                    continue
                if filtered is None:
                    report(output_direction, "dropped", "view_image_blocked")
                    continue
                with write_lock:
                    output_stream.write(filtered + "\n")
                    output_stream.flush()
        finally:
            process.stdout.close()

    def pump_runtime_diagnostics() -> None:
        try:
            for line in process.stderr:
                if _contains_forbidden_diagnostic(line):
                    stats.blocked_diagnostics += 1
                    report("runtime-stderr", "blocked", "image_payload_redacted")
                    continue
                with write_lock:
                    error_stream.write(line.rstrip("\r\n") + "\n")
                    error_stream.flush()
        finally:
            process.stderr.close()

    output_thread = threading.Thread(target=pump_runtime_output, name="visual-gateway-output", daemon=True)
    diagnostic_thread = threading.Thread(target=pump_runtime_diagnostics, name="visual-gateway-stderr", daemon=True)
    output_thread.start()
    diagnostic_thread.start()
    try:
        for line in input_stream:
            try:
                filtered = filter_json_line(
                    line,
                    direction="parent-to-runtime",
                    stats=stats,
                )
            except GatewayPolicyError as exc:
                report("parent-to-runtime", "blocked", str(exc))
                continue
            if filtered is None:
                continue
            process.stdin.write(filtered + "\n")
            process.stdin.flush()
    except (BrokenPipeError, OSError):
        report("parent-to-runtime", "closed", "runtime_stdin_closed")
    except KeyboardInterrupt:
        try:
            process.terminate()
        except OSError:
            pass
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
    return_code = process.wait()
    output_thread.join(timeout=5)
    diagnostic_thread.join(timeout=5)
    with write_lock:
        error_stream.write(json.dumps(stats.as_dict(), ensure_ascii=False, separators=(",", ":")) + "\n")
        error_stream.flush()
    return int(return_code)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Codex app-server stdio 图片消息边界网关")
    parser.add_argument(
        "--require-child-receipt",
        action="store_true",
        help="要求 child-final 输入使用七字段图片摘要回执（测试/专用回执通道）",
    )
    parser.add_argument(
        "--child-final",
        action="store_true",
        help="把 runtime stdout 当作子 Agent 最终回执通道，拒绝所有图片载荷",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="runtime 命令；用 -- 分隔，例如 -- codex app-server",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("用法：视觉消息网关.py [--require-child-receipt] -- <runtime command>", file=sys.stderr)
        return 2
    try:
        return run_stdio_gateway(
            command,
            require_child_receipt=args.require_child_receipt,
            output_direction="child-final" if args.child_final else "runtime-to-parent",
        )
    except GatewayPolicyError as exc:
        print(f"gateway 配置错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
