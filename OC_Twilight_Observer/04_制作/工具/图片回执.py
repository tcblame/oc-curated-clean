"""子 Agent 图片摘要回执的本地合同校验。

该模块由本地消息 gateway 和离线工具共用；它不读取图片，也不生成图片。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "协议" / "视觉生产" / "AgentImageReceipt.schema.json"
DATA_URI_RE = re.compile(r"data:image/[^;,\s]+;base64,[A-Za-z0-9+/=_\r\n-]+", re.IGNORECASE)
LONG_BASE64_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{64,}(?![A-Za-z0-9+/=_-])"
)
IMAGE_BLOCK_RE = re.compile(
    r"(?:\b(?:input_image|image_url|image_data|image_base64|image_block)\b|"
    r"[\"']type[\"']\s*:\s*[\"']（历史路径 `?:image|input_image`；仅溯源，当前不可用）[\"'])",
    re.IGNORECASE,
)
FORBIDDEN_KEYS = {"input_image", "image_url", "image_data", "image_base64", "image_block"}


class ImageReceiptError(ValueError):
    """图片摘要回执不符合上下文边界。"""


def _contains_forbidden_payload(value: object) -> bool:
    if isinstance(value, dict):
        if FORBIDDEN_KEYS.intersection(value):
            return True
        return any(_contains_forbidden_payload(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_forbidden_payload(item) for item in value)
    if isinstance(value, str):
        return bool(
            DATA_URI_RE.search(value)
            or LONG_BASE64_RE.search(value)
            or IMAGE_BLOCK_RE.search(value)
        )
    return False


def contains_forbidden_image_payload(value: object) -> bool:
    """公开图片载荷检查，供 gateway 在 schema 校验前做快速阻断。"""

    return _contains_forbidden_payload(value)


def validate_image_receipt(value: object) -> dict[str, Any]:
    """校验摘要 schema，并拒绝图片块、data URI 和疑似长 Base64。"""

    if not isinstance(value, dict):
        raise ImageReceiptError("图片摘要回执必须是对象。")
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        errors = sorted(
            Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value),
            key=lambda error: tuple(str(part) for part in error.absolute_path),
        )
    except (OSError, ValueError) as exc:
        raise ImageReceiptError(f"图片摘要 schema 无法读取：{SCHEMA_PATH}") from exc
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ImageReceiptError(f"图片摘要不符合 schema（{location}）：{error.message}")
    if _contains_forbidden_payload(value):
        raise ImageReceiptError("图片摘要回执不得包含 Base64、图片块或完整图片回执。")
    return value
