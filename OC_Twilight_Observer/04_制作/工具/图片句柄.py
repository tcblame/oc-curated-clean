"""图片句柄登记与不可变文件身份校验。

句柄只描述本地文件身份和读取责任，不携带图片字节、Base64 或工具回执。
"""

from __future__ import annotations

import json
import hashlib
import os
import re
from pathlib import Path
from typing import Any


IMAGE_HANDLE_SCHEMA = "twilight.image-handle/v1"
SHA256_RE = re.compile(r"^[A-Fa-f0-9]{64}$")


class ImageHandleError(ValueError):
    """图片句柄字段、文件身份或读取预算不一致。"""


def _dimensions(value: object) -> dict[str, int]:
    if isinstance(value, dict):
        width, height = value.get("width"), value.get("height")
    elif isinstance(value, (tuple, list)) and len(value) == 2:
        width, height = value
    else:
        raise ImageHandleError("dimensions 必须是 {width,height} 或二元组。")
    if any(isinstance(item, bool) or not isinstance(item, int) or item <= 0 for item in (width, height)):
        raise ImageHandleError("dimensions.width/height 必须是正整数。")
    return {"width": int(width), "height": int(height)}


def _sha256(value: object, label: str = "sha256") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise ImageHandleError(f"{label} 必须是 64 位 SHA-256。")
    return value.upper()


def build_image_handle(
    path: Path,
    *,
    purpose: str,
    reader: str,
    read_count: int,
    dimensions: object,
    sha256: str | None = None,
) -> dict[str, Any]:
    """从当前磁盘元数据建立一个不含图片内容的句柄。"""

    if not isinstance(path, Path):
        path = Path(path)
    try:
        resolved = path.expanduser().resolve(strict=True)
        stat = resolved.stat()
    except OSError as exc:
        raise ImageHandleError(f"图片句柄路径不可读取：{path}") from exc
    if not resolved.is_file():
        raise ImageHandleError(f"图片句柄路径不是文件：{resolved}")
    if not isinstance(purpose, str) or not purpose.strip():
        raise ImageHandleError("purpose 必须是非空字符串。")
    if not isinstance(reader, str) or not reader.strip():
        raise ImageHandleError("reader 必须是非空字符串。")
    if isinstance(read_count, bool) or not isinstance(read_count, int) or read_count < 1:
        raise ImageHandleError("read_count 必须是正整数。")
    return {
        "schema": IMAGE_HANDLE_SCHEMA,
        "path": str(resolved),
        "dimensions": _dimensions(dimensions),
        "size_bytes": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "purpose": purpose.strip(),
        "reader": reader.strip(),
        "read_count": int(read_count),
        **({"sha256": _sha256(sha256)} if sha256 is not None else {}),
    }


def validate_image_handle(
    value: object,
    *,
    expected_path: Path | None = None,
    expected_sha256: str | None = None,
    expected_read_count: int | None = None,
) -> dict[str, Any]:
    """校验句柄结构，并确认 size/mtime/path 仍对应当前文件。"""

    if not isinstance(value, dict):
        raise ImageHandleError("图片句柄必须是对象。")
    allowed = {
        "schema",
        "path",
        "dimensions",
        "size_bytes",
        "mtime_ns",
        "purpose",
        "reader",
        "read_count",
        "sha256",
    }
    unexpected = set(value) - allowed
    if unexpected:
        raise ImageHandleError(f"图片句柄含有禁止字段：{sorted(unexpected)}")
    if value.get("schema") != IMAGE_HANDLE_SCHEMA:
        raise ImageHandleError("图片句柄 schema 无效。")
    raw_path = value.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ImageHandleError("图片句柄.path 必须是非空字符串。")
    try:
        path = Path(raw_path).expanduser().resolve(strict=True)
        stat = path.stat()
    except OSError as exc:
        raise ImageHandleError(f"图片句柄路径不存在：{raw_path}") from exc
    if not path.is_file():
        raise ImageHandleError(f"图片句柄路径不是文件：{path}")
    if expected_path is not None and path != Path(expected_path).expanduser().resolve():
        raise ImageHandleError("图片句柄.path 与当前图片不一致。")
    dimensions = _dimensions(value.get("dimensions"))
    size_bytes = value.get("size_bytes")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
        raise ImageHandleError("图片句柄.size_bytes 必须是非负整数。")
    if int(size_bytes) != int(stat.st_size):
        raise ImageHandleError("图片句柄.size_bytes 与当前文件不一致。")
    mtime_ns = value.get("mtime_ns")
    if isinstance(mtime_ns, bool) or not isinstance(mtime_ns, int) or mtime_ns < 0:
        raise ImageHandleError("图片句柄.mtime_ns 必须是非负整数。")
    if int(mtime_ns) != int(stat.st_mtime_ns):
        raise ImageHandleError("图片句柄.mtime_ns 与当前文件不一致。")
    for field in ("purpose", "reader"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise ImageHandleError(f"图片句柄.{field} 必须是非空字符串。")
    read_count = value.get("read_count")
    if isinstance(read_count, bool) or not isinstance(read_count, int) or read_count < 1:
        raise ImageHandleError("图片句柄.read_count 必须是正整数。")
    if expected_read_count is not None and read_count != expected_read_count:
        raise ImageHandleError("图片句柄.read_count 与读图登记数量不一致。")
    declared_sha = _sha256(value.get("sha256"))
    expected_sha = _sha256(expected_sha256, "expected_sha256")
    if declared_sha is not None and expected_sha is not None and declared_sha != expected_sha:
        raise ImageHandleError("图片句柄.sha256 与当前图片身份不一致。")
    if expected_sha is not None and declared_sha is None:
        raise ImageHandleError("跨上下文登记必须提供图片句柄.sha256。")
    if declared_sha is not None:
        digest = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise ImageHandleError(f"无法验证图片句柄.sha256：{path}") from exc
        if digest.hexdigest().upper() != declared_sha:
            raise ImageHandleError("图片句柄.sha256 与当前文件内容不一致。")
    normalized = dict(value)
    normalized["path"] = str(path)
    normalized["dimensions"] = dimensions
    if declared_sha is not None:
        normalized["sha256"] = declared_sha
    return normalized


def write_image_handle(path: Path, handle: dict[str, Any]) -> None:
    """原子写入一个句柄快照；文件中不会出现图片内容。"""

    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(handle, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="",
    )
    os.replace(temporary, path)
