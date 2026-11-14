#!/usr/bin/env python3
"""LLMFree GPT-Image-2.5-4K direct image generation/editing client.

The client intentionally keeps the route explicit: it does not replace the
project's default TaskSpec provider.  Credentials are read from the ignored
``生图.env`` file (``LLMFREE_API_KEY`` and ``LLMFREE_BASE_URL``), or from a
mapping supplied by an importing caller.  The API is OpenAI Images compatible:
text generation uses ``/v1/images/generations`` and optional reference images
use ``/v1/images/edits``.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from io import BytesIO
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

import requests
from PIL import Image, UnidentifiedImageError

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = Path(__file__).resolve().with_name("生图.env")
DEFAULT_OUTPUT = PROJECT_ROOT / "临时文件" / "llmfree" / "llmfree-gpt-image-2.5-4k.png"
VISUAL_TOOL_DIR = PROJECT_ROOT / "04_制作" / "工具"
if str(VISUAL_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_TOOL_DIR))

from 视觉生产策略 import (  # noqa: E402
    LLMFREE_API_HOST,
    LLMFREE_BASE_URL,
    LLMFREE_BILLING_MULTIPLIER,
    LLMFREE_CHANNEL_ID,
    LLMFREE_DEFAULT_SIZE,
    LLMFREE_LABEL,
    LLMFREE_MODEL,
)

LLMFREE_RESPONSE_FORMATS = frozenset({"url", "b64_json"})
LLMFREE_OUTPUT_FORMATS = frozenset({"png", "jpeg", "jpg", "webp"})
LLMFREE_QUALITY_VALUES = frozenset({"auto", "low", "medium", "high"})
LLMFREE_BACKGROUND_VALUES = frozenset({"auto", "transparent", "opaque"})
LLMFREE_MODERATION_VALUES = frozenset({"auto", "low"})
LLMFREE_RATIO_VALUES = frozenset(
    {
        "1:1", "1:2", "2:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4",
        "9:16", "16:9", "9:21", "21:9",
    }
)
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_PROMPT_LENGTH = 32_000
MAX_REFERENCE_IMAGES = 10
MAX_BATCH_JOBS = 500
DEFAULT_BATCH_CONCURRENCY = 1
SUCCESS_STATUS_CODES = frozenset({200, 201})
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PIXELS_RE = re.compile(r"^(\d+)[x×]（历史路径 `\d+`；仅溯源，当前不可用）$", re.IGNORECASE)


class LLMFreeError(RuntimeError):
    """A safe, user-facing LLMFree client error."""


class LLMFreeRetryableError(LLMFreeError):
    """An explicit opt-in retry candidate; never retried by default."""


def load_dotenv(path: Path) -> dict[str, str]:
    """Load simple KEY=value entries without consulting process credentials."""

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise LLMFreeError(f"无法读取本地配置文件：{path}") from exc
    values: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].lstrip()
        if "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        if not _KEY_RE.fullmatch(key):
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def validate_base_url(raw: str) -> str:
    """Normalize the user-facing host to the API's ``/v1`` base URL."""

    value = raw.strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != LLMFREE_API_HOST
        or parsed.port not in {None, 443}
        or parsed.path not in {"", "/", "/v1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise LLMFreeError(
            f"LLMFREE_BASE_URL 必须是 https://{LLMFREE_API_HOST} 或其 /v1 路径。"
        )
    return f"https://{LLMFREE_API_HOST}/v1"


def validate_proxy_url(raw: str) -> str:
    value = raw.strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise LLMFreeError("LLMFREE_PROXY_URL 必须是带端口的 HTTP(S) 代理地址。")
    return value


def validate_size(raw: str) -> str:
    if not isinstance(raw, str):
        raise LLMFreeError("size 必须是字符串。")
    value = raw.strip()
    if value.lower() == "auto":
        return "auto"
    if value.upper() == "4K":
        return "4K"
    if value in LLMFREE_RATIO_VALUES:
        return value
    match = _PIXELS_RE.fullmatch(value)
    if not match:
        raise LLMFreeError(
            "size 必须是 auto、4K、文档比例（如 1:1、16:9）或 WxH 像素格式。"
        )
    width, height = (int(part) for part in match.groups())
    if not (16 <= width <= 4096 and 16 <= height <= 4096):
        raise LLMFreeError("显式像素尺寸的每条边必须在 16–4096 之间。")
    if width % 16 or height % 16:
        raise LLMFreeError("显式像素尺寸的宽和高必须都是 16 的整数倍。")
    if max(width / height, height / width) > 3:
        raise LLMFreeError("显式像素尺寸的长宽比不能超过 3:1。")
    return f"{width}x{height}"


def _normalize_output_format(raw: str | None) -> str:
    if raw is not None and not isinstance(raw, str):
        raise LLMFreeError("output_format 必须是 png、jpeg、jpg 或 webp。")
    value = (raw or "png").strip().lower()
    if value not in LLMFREE_OUTPUT_FORMATS:
        raise LLMFreeError("output_format 只能是 png、jpeg、jpg 或 webp。")
    return "jpeg" if value == "jpg" else value


def augment_prompt(prompt: str, fields: dict[str, str | None]) -> str:
    """Match imagegen's compact labeled prompt scaffold without inventing facts."""

    sections: list[str] = []
    use_case = fields.get("use_case")
    if use_case and use_case.strip():
        sections.append(f"Use case: {use_case.strip()}")
    sections.append(f"Primary request: {prompt.strip()}")
    labels = (
        ("scene", "Scene/background"),
        ("subject", "Subject"),
        ("style", "Style/medium"),
        ("composition", "Composition/framing"),
        ("lighting", "Lighting/mood"),
        ("palette", "Color palette"),
        ("materials", "Materials/textures"),
    )
    for key, label in labels:
        value = fields.get(key)
        if value and value.strip():
            sections.append(f"{label}: {value.strip()}")
    text = fields.get("text")
    if text and text.strip():
        sections.append(f'Text (verbatim): "{text.strip()}"')
    constraints = fields.get("constraints")
    if constraints and constraints.strip():
        sections.append(f"Constraints: {constraints.strip()}")
    negative = fields.get("negative")
    if negative and negative.strip():
        sections.append(f"Avoid: {negative.strip()}")
    return "\n".join(sections)


def _prompt_fields_from_args(args: argparse.Namespace) -> dict[str, str | None]:
    return {
        key: getattr(args, key, None)
        for key in (
            "use_case", "scene", "subject", "style", "composition", "lighting",
            "palette", "materials", "text", "constraints", "negative",
        )
    }


def build_generation_payload(
    *,
    prompt: str,
    size: str = LLMFREE_DEFAULT_SIZE,
    quality: str | None = "high",
    n: int = 1,
    response_format: str = "url",
    model: str = LLMFREE_MODEL,
    background: str | None = None,
    output_format: str | None = None,
    output_compression: int | None = None,
    moderation: str | None = None,
    input_fidelity: str | None = None,
) -> dict[str, Any]:
    if not prompt.strip():
        raise LLMFreeError("prompt 不能为空。")
    if len(prompt) > MAX_PROMPT_LENGTH:
        raise LLMFreeError(f"prompt 不能超过 {MAX_PROMPT_LENGTH:,} 个 Unicode 码点。")
    normalized_size = validate_size(size)
    if model != LLMFREE_MODEL:
        raise LLMFreeError(
            f"LLMFree 渠道固定使用模型 {LLMFREE_MODEL}，不接受模型切换：{model}。"
        )
    if quality is not None and (not isinstance(quality, str) or quality not in LLMFREE_QUALITY_VALUES):
        raise LLMFreeError("quality 只能是 auto、low、medium、high，或省略。")
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
        raise LLMFreeError("n 必须是 1–10 的整数。")
    if not isinstance(response_format, str) or response_format not in LLMFREE_RESPONSE_FORMATS:
        raise LLMFreeError("response_format 只能是 url 或 b64_json。")
    if output_format is not None:
        output_format = _normalize_output_format(output_format)
    if (
        output_compression is not None
        and (isinstance(output_compression, bool) or not isinstance(output_compression, int)
             or not 0 <= output_compression <= 100)
    ):
        raise LLMFreeError("output_compression 必须在 0–100 之间。")
    if background is not None and (not isinstance(background, str) or background not in LLMFREE_BACKGROUND_VALUES):
        raise LLMFreeError("background 只能是 auto、transparent 或 opaque。")
    if moderation is not None and (not isinstance(moderation, str) or moderation not in LLMFREE_MODERATION_VALUES):
        raise LLMFreeError("moderation 只能是 auto 或 low。")
    if input_fidelity is not None and (not isinstance(input_fidelity, str) or input_fidelity not in {"low", "high"}):
        raise LLMFreeError("input_fidelity 只能是 low 或 high。")
    if background == "transparent" and _normalize_output_format(output_format) not in {"png", "webp"}:
        raise LLMFreeError("transparent 背景必须搭配 png 或 webp 输出。")

    payload: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "n": n,
        "size": normalized_size,
        "response_format": response_format,
    }
    if quality is not None:
        payload["quality"] = quality
    if background is not None:
        payload["background"] = background
    if output_format is not None:
        payload["output_format"] = output_format
    if output_compression is not None:
        payload["output_compression"] = output_compression
    if moderation is not None:
        payload["moderation"] = moderation
    if input_fidelity is not None:
        payload["input_fidelity"] = input_fidelity
    return payload


def _safe_error_detail(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            values = {
                key: error[key]
                for key in ("type", "code", "message", "param")
                if isinstance(error.get(key), (str, int, float))
            }
            if values:
                return json.dumps(values, ensure_ascii=False)[:1000]
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:1000]
    return (getattr(response, "text", "") or f"HTTP {response.status_code}").strip()[:1000]


def validate_result_url(raw: str) -> str:
    parsed = urlparse(raw)
    if (
        parsed.scheme != "https"
        or parsed.port not in {None, 443}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise LLMFreeError("LLMFree 返回的图片 URL 未通过 HTTPS 安全校验。")
    return raw


def _download_result(url: str, session: requests.Session) -> bytes:
    try:
        response = session.get(url, stream=True, allow_redirects=False, timeout=(10, 180))
    except requests.RequestException as exc:
        raise LLMFreeError("下载 LLMFree 返回图片时未收到响应。") from exc
    try:
        if response.status_code != 200:
            raise LLMFreeError(f"下载 LLMFree 返回图片失败：HTTP {response.status_code}。")
        content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
        if content_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise LLMFreeError(
                f"LLMFree 返回图片 Content-Type 不受支持：{content_type or '<missing>'}。"
            )
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise LLMFreeError("下载图片超过 50 MiB 安全上限。")
                chunks.append(chunk)
        except requests.RequestException as exc:
            raise LLMFreeError("下载 LLMFree 返回图片时连接中断。") from exc
        return b"".join(chunks)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _decode_result(item: dict[str, Any], session: requests.Session) -> bytes:
    b64_value = item.get("b64_json")
    if isinstance(b64_value, str) and b64_value.strip():
        encoded = b64_value.strip()
        if "," in encoded and encoded.lower().startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise LLMFreeError("LLMFree 返回的 b64_json 无法解码。") from exc
    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        raise LLMFreeError("LLMFree 响应的 data 项缺少 url 或 b64_json。")
    return _download_result(validate_result_url(url.strip()), session)


def _inspect_image(data: bytes) -> tuple[str, dict[str, Any]]:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise LLMFreeError("返回图片为空或超过 50 MiB 安全上限。")
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
            image_format = str(image.format or "PNG").upper()
            width, height = image.size
            mode = image.mode
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise LLMFreeError("LLMFree 返回内容不是可验证的图片。") from exc
    extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(image_format)
    if extension is None:
        raise LLMFreeError(f"LLMFree 返回了不支持的图片格式：{image_format}。")
    return extension, {
        "format": image_format,
        "width": width,
        "height": height,
        "mode": mode,
        "bytes": len(data),
    }


def _ensure_output_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise LLMFreeError(f"输出路径必须位于项目目录内：{path}") from exc
    return resolved


def _output_target(
    base: Path,
    extension: str,
    index: int,
    count: int,
    out_dir: Path | None = None,
) -> Path:
    base = _ensure_output_path(base)
    directory = _ensure_output_path(out_dir) if out_dir is not None else base.parent
    if out_dir is not None or base.is_dir():
        directory = _ensure_output_path(out_dir if out_dir is not None else base)
        stem = base.stem if base.suffix else base.name
        filename = f"{stem}{extension}" if count == 1 else f"{stem}_{index:03d}{extension}"
        return directory / filename
    if count == 1:
        return base.with_suffix(extension)
    stem = base.stem if base.suffix else base.name
    return base.parent / f"{stem}_{index:03d}{extension}"


def _derive_downscale_path(path: Path, suffix: str) -> Path:
    normalized = suffix or "-web"
    if not normalized.startswith(("-", "_")):
        normalized = f"-{normalized}"
    return path.with_name(f"{path.stem}{normalized}{path.suffix}")


def _downscale_image_bytes(data: bytes, *, max_dim: int, output_format: str) -> bytes:
    if max_dim < 1:
        raise LLMFreeError("downscale_max_dim 必须大于 0。")
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            width, height = image.size
            scale = min(1.0, max_dim / float(max(width, height)))
            target = (
                max(1, int(round(width * scale))),
                max(1, int(round(height * scale))),
            )
            resized = image if target == image.size else image.resize(target, Image.Resampling.LANCZOS)
            fmt = _normalize_output_format(output_format)
            if fmt == "jpeg":
                if resized.mode in {"RGBA", "LA"} or "transparency" in getattr(resized, "info", {}):
                    rgba = resized.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    resized = background
                else:
                    resized = resized.convert("RGB")
            buffer = BytesIO()
            resized.save(buffer, format=fmt.upper())
            return buffer.getvalue()
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise LLMFreeError("无法生成 downscale 图片副本。") from exc


def _write_results(
    *,
    base: Path,
    data_items: list[bytes],
    force: bool,
    out_dir: Path | None,
    downscale_max_dim: int | None,
    downscale_suffix: str,
    downscale_format: str | None,
) -> list[dict[str, Any]]:
    inspected: list[tuple[bytes, str, dict[str, Any]]] = []
    for data in data_items:
        extension, metadata = _inspect_image(data)
        inspected.append((data, extension, metadata))
    targets = [
        _output_target(base, extension, index, len(inspected), out_dir)
        for index, (_data, extension, _metadata) in enumerate(inspected, 1)
    ]
    derived_targets = [
        _derive_downscale_path(target, downscale_suffix) if downscale_max_dim is not None else None
        for target in targets
    ]
    if not force:
        existing = [str(path) for path in [*targets, *[p for p in derived_targets if p]] if path.exists()]
        if existing:
            raise LLMFreeError(
                "输出文件已存在；为避免覆盖请更换输出路径或显式传入 --force："
                + ", ".join(existing)
            )
    outputs: list[dict[str, Any]] = []
    for (data, _extension, metadata), target, derived in zip(inspected, targets, derived_targets):
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, target)
        item: dict[str, Any] = {"path": str(target), "metadata": metadata}
        if derived is not None:
            derived_data = _downscale_image_bytes(
                data,
                max_dim=downscale_max_dim or 0,
                output_format=downscale_format or metadata["format"].lower(),
            )
            derived.parent.mkdir(parents=True, exist_ok=True)
            temporary = derived.with_suffix(derived.suffix + ".tmp")
            temporary.write_bytes(derived_data)
            os.replace(temporary, derived)
            item["downscaled_path"] = str(derived)
        outputs.append(item)
    return outputs


def _validate_reference_paths(images: list[Path]) -> list[Path]:
    if len(images) > MAX_REFERENCE_IMAGES:
        raise LLMFreeError(f"编辑请求最多上传 {MAX_REFERENCE_IMAGES} 张图片。")
    resolved: list[Path] = []
    for raw in images:
        path = raw.expanduser().resolve()
        try:
            path.relative_to(PROJECT_ROOT.resolve())
        except ValueError as exc:
            raise LLMFreeError(f"参考图必须位于项目目录内：{path}") from exc
        if not path.is_file():
            raise LLMFreeError(f"参考图不存在：{path}")
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise LLMFreeError(f"参考图超过 50 MiB：{path}")
        resolved.append(path)
    return resolved


def _validate_mask_path(mask: Path, images: list[Path]) -> Path:
    resolved = mask.expanduser().resolve()
    try:
        resolved.relative_to(PROJECT_ROOT.resolve())
    except ValueError as exc:
        raise LLMFreeError(f"mask 必须位于项目目录内：{resolved}") from exc
    if not resolved.is_file():
        raise LLMFreeError(f"mask 不存在：{resolved}")
    if resolved.suffix.lower() != ".png":
        raise LLMFreeError("mask 必须是 PNG 文件。")
    if resolved.stat().st_size > MAX_IMAGE_BYTES:
        raise LLMFreeError(f"mask 超过 50 MiB：{resolved}")
    try:
        with Image.open(resolved) as mask_image:
            mask_image.load()
            if "A" not in mask_image.getbands():
                raise LLMFreeError("mask 必须包含 alpha 通道。")
            if images:
                with Image.open(images[0]) as source_image:
                    if mask_image.size != source_image.size:
                        raise LLMFreeError("mask 必须与第一张参考图尺寸一致。")
    except (OSError, UnidentifiedImageError) as exc:
        raise LLMFreeError("mask 不是可验证的图片。") from exc
    return resolved


def generate(
    *,
    prompt: str,
    output: Path,
    env: dict[str, str],
    size: str = LLMFREE_DEFAULT_SIZE,
    quality: str | None = "high",
    n: int = 1,
    response_format: str = "url",
    model: str = LLMFREE_MODEL,
    background: str | None = None,
    output_format: str | None = None,
    output_compression: int | None = None,
    moderation: str | None = None,
    input_fidelity: str | None = None,
    images: list[Path] | None = None,
    mask: Path | None = None,
    force: bool = False,
    out_dir: Path | None = None,
    downscale_max_dim: int | None = None,
    downscale_suffix: str = "-web",
    downscale_format: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    payload = build_generation_payload(
        prompt=prompt,
        size=size,
        quality=quality,
        n=n,
        response_format=response_format,
        model=model,
        background=background,
        output_format=output_format,
        output_compression=output_compression,
        moderation=moderation,
        input_fidelity=input_fidelity,
    )
    key = env.get("LLMFREE_API_KEY", "").strip()
    if not key:
        raise LLMFreeError("本地配置文件缺少 LLMFREE_API_KEY。")
    base_url = validate_base_url(env.get("LLMFREE_BASE_URL", LLMFREE_BASE_URL))
    proxy_raw = env.get("LLMFREE_PROXY_URL", "").strip()
    proxy_url = validate_proxy_url(proxy_raw) if proxy_raw else ""
    image_paths = _validate_reference_paths(images or [])
    if input_fidelity is not None and not image_paths:
        raise LLMFreeError("input_fidelity 只能用于编辑请求。")
    mask_path = _validate_mask_path(mask, image_paths) if mask is not None else None
    if mask_path is not None and not image_paths:
        raise LLMFreeError("mask 只能用于编辑请求。")
    if out_dir is not None:
        out_dir = _ensure_output_path(out_dir)
    if downscale_max_dim is not None and downscale_max_dim < 1:
        raise LLMFreeError("downscale_max_dim 必须大于 0。")
    if downscale_format is not None:
        downscale_format = _normalize_output_format(downscale_format)
    own_session = session is None
    client = session or requests.Session()
    client.trust_env = False
    if proxy_url:
        client.proxies = {"http": proxy_url, "https": proxy_url}
    headers = {"Authorization": f"Bearer {key}"}
    endpoint = "/images/edits" if image_paths else "/images/generations"
    try:
        try:
            if image_paths:
                files = [
                    (
                        "image",
                        (
                            path.name,
                            path.read_bytes(),
                            mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                        ),
                    )
                    for path in image_paths
                ]
                if mask_path is not None:
                    files.append(
                        (
                            "mask",
                            (mask_path.name, mask_path.read_bytes(), "image/png"),
                        )
                    )
                response = client.post(
                    f"{base_url}{endpoint}",
                    headers=headers,
                    data={key: str(value) for key, value in payload.items()},
                    files=files,
                    timeout=(10, 900),
                    allow_redirects=False,
                )
            else:
                response = client.post(
                    f"{base_url}{endpoint}",
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                    timeout=(10, 900),
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise LLMFreeError(
                "LLMFree 图像请求未收到 HTTP 响应；请先核对服务端结果再重试。"
            ) from exc
        if response.status_code not in SUCCESS_STATUS_CODES:
            detail = _safe_error_detail(response)
            message = f"LLMFree API 返回 HTTP {response.status_code}：{detail}"
            if response.status_code in {408, 409, 425, 429} or response.status_code >= 500:
                raise LLMFreeRetryableError(message)
            raise LLMFreeError(message)
        try:
            body = response.json()
        except ValueError as exc:
            raise LLMFreeError("LLMFree API 返回的成功响应不是 JSON。") from exc
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or not data or any(not isinstance(item, dict) for item in data):
            raise LLMFreeError("LLMFree API 响应缺少有效的 data 图片列表。")
        raw_items = [_decode_result(item, client) for item in data]
        outputs = _write_results(
            base=output,
            data_items=raw_items,
            force=force,
            out_dir=out_dir,
            downscale_max_dim=downscale_max_dim,
            downscale_suffix=downscale_suffix,
            downscale_format=downscale_format,
        )
        return {
            "provider": "llmfree",
            "channel": LLMFREE_CHANNEL_ID,
            "label": LLMFREE_LABEL,
            "billing_multiplier": LLMFREE_BILLING_MULTIPLIER,
            "resolution_label": "4K",
            "model": LLMFREE_MODEL,
            "endpoint": endpoint,
            "requested": {key: value for key, value in payload.items() if key != "prompt"},
            "outputs": outputs,
        }
    finally:
        if own_session:
            client.close()


def _resolve_prompt(args: argparse.Namespace) -> str:
    values = [value for value in (args.prompt, args.prompt_file, args.prompt_arg) if value]
    if len(values) != 1:
        raise LLMFreeError("必须且只能提供 --prompt、--prompt-file 或位置参数 Prompt 之一。")
    if args.prompt_file:
        try:
            prompt = args.prompt_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise LLMFreeError(f"无法读取 Prompt 文件：{args.prompt_file}") from exc
    else:
        prompt = values[0]
    return prompt.strip()


def _render_cli_prompt(args: argparse.Namespace, prompt: str) -> str:
    return augment_prompt(prompt, _prompt_fields_from_args(args)) if args.augment else prompt


def _build_parser(command: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prompt_arg", nargs="?", help="位置参数 Prompt；也可使用 --prompt")
    prompt_group = parser.add_mutually_exclusive_group()
    prompt_group.add_argument("--prompt", help="图像提示词")
    prompt_group.add_argument("--prompt-file", type=Path, help="UTF-8 Prompt 文件")
    parser.add_argument("--model", default=LLMFREE_MODEL, help=f"固定为 {LLMFREE_MODEL}")
    parser.add_argument("--output", "--out", dest="output", type=Path, default=DEFAULT_OUTPUT, help="项目内输出路径")
    parser.add_argument("--out-dir", type=Path, help="输出目录")
    parser.add_argument("--size", default=LLMFREE_DEFAULT_SIZE, help="auto、4K、比例或 WxH；默认 auto")
    parser.add_argument("--quality", choices=sorted(LLMFREE_QUALITY_VALUES), default="high")
    parser.add_argument("--omit-quality", action="store_true", help="不发送 quality 字段")
    parser.add_argument("--n", type=int, default=1, help="生成数量，1–10")
    parser.add_argument("--response-format", choices=sorted(LLMFREE_RESPONSE_FORMATS), default="url")
    parser.add_argument("--background", choices=sorted(LLMFREE_BACKGROUND_VALUES))
    parser.add_argument("--output-format", choices=sorted(LLMFREE_OUTPUT_FORMATS))
    parser.add_argument("--output-compression", type=int)
    parser.add_argument("--moderation", choices=sorted(LLMFREE_MODERATION_VALUES))
    parser.add_argument("--image", action="append", type=Path, help="编辑参考图；重复传入可上传多张")
    parser.add_argument("--mask", type=Path, help="编辑 mask；必须为带 alpha 的 PNG")
    parser.add_argument("--input-fidelity", choices=["low", "high"], help="编辑输入保真度")
    parser.add_argument("--force", action="store_true", help="允许覆盖已有输出文件")
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV_PATH, help="已忽略的本地凭据文件")
    parser.add_argument("--dry-run", action="store_true", help="只打印脱敏请求，不联网、不写图片")
    parser.add_argument("--augment", dest="augment", action="store_true", help="启用 imagegen 风格结构化 Prompt")
    parser.add_argument("--no-augment", dest="augment", action="store_false", help="原样发送 Prompt")
    parser.set_defaults(augment=True)
    for name in (
        "use-case", "scene", "subject", "style", "composition", "lighting",
        "palette", "materials", "text", "constraints", "negative",
    ):
        parser.add_argument(f"--{name}", dest=name.replace("-", "_"))
    parser.add_argument("--downscale-max-dim", type=int)
    parser.add_argument("--downscale-suffix", default="-web")
    parser.add_argument("--downscale-format", choices=sorted(LLMFREE_OUTPUT_FORMATS))

    if command == "generate-batch":
        parser.add_argument("--input", type=Path, required=True, help="JSONL，每行一个 Prompt 或 job 对象")
        parser.add_argument("--concurrency", type=int, default=DEFAULT_BATCH_CONCURRENCY)
        parser.add_argument("--max-attempts", type=int, default=1)
        parser.add_argument(
            "--retry-transient",
            action="store_true",
            help="显式允许对 408/409/425/429/5xx 响应重试；默认不重试",
        )
        parser.add_argument("--fail-fast", action="store_true")
    return parser


def _build_request_payload(
    args: argparse.Namespace,
    prompt: str,
    *,
    job: dict[str, Any] | None = None,
) -> dict[str, Any]:
    job = job or {}
    def selected(name: str, default: Any) -> Any:
        value = job.get(name)
        return default if value is None else value

    values: dict[str, Any] = {
        "model": selected("model", args.model),
        "size": selected("size", args.size),
        "quality": selected("quality", None if args.omit_quality else args.quality),
        "n": selected("n", args.n),
        "response_format": selected("response_format", args.response_format),
        "background": selected("background", args.background),
        "output_format": selected("output_format", args.output_format),
        "output_compression": selected("output_compression", args.output_compression),
        "moderation": selected("moderation", args.moderation),
        "input_fidelity": selected("input_fidelity", args.input_fidelity),
    }
    return build_generation_payload(prompt=prompt, **values)


def _dry_run_result(
    *,
    args: argparse.Namespace,
    command: str,
    prompt: str,
    payload: dict[str, Any],
    output: Path,
    images: list[Path] | None = None,
    mask: Path | None = None,
) -> dict[str, Any]:
    env = load_dotenv(args.env) if args.env.is_file() else {}
    base_url = validate_base_url(env.get("LLMFREE_BASE_URL", LLMFREE_BASE_URL))
    output_format = _normalize_output_format(payload.get("output_format"))
    output_paths = [
        _output_target(
            output,
            f".{output_format}",
            index,
            int(payload.get("n", 1)),
            args.out_dir,
        )
        for index in range(1, int(payload.get("n", 1)) + 1)
    ]
    downscaled = (
        [str(_derive_downscale_path(path, args.downscale_suffix)) for path in output_paths]
        if args.downscale_max_dim is not None
        else None
    )
    return {
        "provider": "llmfree",
        "channel": LLMFREE_CHANNEL_ID,
        "label": LLMFREE_LABEL,
        "billing_multiplier": LLMFREE_BILLING_MULTIPLIER,
        "base_url": base_url,
        "endpoint": "/images/edits" if images else "/images/generations",
        "command": command,
        "output": str(_ensure_output_path(output)),
        "outputs": [str(path) for path in output_paths],
        "outputs_downscaled": downscaled,
        "payload": payload,
        "prompt": prompt,
        "images": [str(path) for path in (images or [])],
        "mask": str(mask) if mask is not None else None,
    }


def _run_with_optional_retries(*, args: argparse.Namespace, call: Any) -> dict[str, Any]:
    attempts = max(1, int(getattr(args, "max_attempts", 1)))
    if attempts > 10:
        raise LLMFreeError("max_attempts 不能超过 10。")
    last_error: LLMFreeError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except LLMFreeRetryableError as exc:
            last_error = exc
            if not getattr(args, "retry_transient", False) or attempt >= attempts:
                raise
            delay = min(60.0, 2.0 ** attempt)
            print(f"第 {attempt}/{attempts} 次请求返回可重试 HTTP 错误，{delay:.1f} 秒后重试。", file=sys.stderr)
            time.sleep(delay)
    raise last_error or LLMFreeError("请求失败。")


def _read_batch_jobs(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise LLMFreeError(f"无法读取批量 JSONL：{path}") from exc
    jobs: list[dict[str, Any]] = []
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parsed: Any = json.loads(line) if line.startswith("{") else line
        except json.JSONDecodeError as exc:
            raise LLMFreeError(f"批量 JSONL 第 {line_number} 行不是有效 JSON：{exc}") from exc
        if isinstance(parsed, str):
            job = {"prompt": parsed.strip()}
        elif isinstance(parsed, dict):
            job = dict(parsed)
            job["prompt"] = str(job.get("prompt") or "").strip()
        else:
            raise LLMFreeError(f"批量 JSONL 第 {line_number} 行必须是 Prompt 字符串或对象。")
        if not job["prompt"]:
            raise LLMFreeError(f"批量 JSONL 第 {line_number} 行缺少 prompt。")
        jobs.append(job)
    if not jobs:
        raise LLMFreeError("批量 JSONL 没有可执行任务。")
    if len(jobs) > MAX_BATCH_JOBS:
        raise LLMFreeError(f"批量任务不能超过 {MAX_BATCH_JOBS} 个。")
    return jobs


def _batch_job_output(args: argparse.Namespace, job: dict[str, Any], index: int, output_format: str) -> Path:
    if args.out_dir is None:
        raise LLMFreeError("generate-batch 必须提供 --out-dir。")
    explicit = job.get("out")
    if explicit is None:
        return _ensure_output_path(args.out_dir) / f"image_{index}.{output_format}"
    raw = Path(str(explicit))
    if raw.is_absolute() or ".." in raw.parts:
        raise LLMFreeError(f"批量任务 out 必须是 --out-dir 内的文件名：{explicit}")
    return _ensure_output_path(args.out_dir / raw)


def _run_batch(args: argparse.Namespace, env: dict[str, str]) -> int:
    jobs = _read_batch_jobs(args.input)
    if not 1 <= args.concurrency <= 25:
        raise LLMFreeError("concurrency 必须在 1–25 之间。")
    if args.image or args.mask:
        raise LLMFreeError("generate-batch 只接受文本生成，不接受 --image 或 --mask。")
    prepared: list[tuple[int, dict[str, Any], str, Path, dict[str, Any]]] = []
    for index, job in enumerate(jobs, 1):
        fields = _prompt_fields_from_args(args)
        raw_fields = job.get("fields")
        if isinstance(raw_fields, dict):
            fields.update({key: str(value) for key, value in raw_fields.items() if key in fields and value is not None})
        for key in fields:
            if job.get(key) is not None:
                fields[key] = str(job[key])
        prompt = augment_prompt(job["prompt"], fields) if args.augment else job["prompt"]
        payload = _build_request_payload(args, prompt, job=job)
        output = _batch_job_output(args, job, index, _normalize_output_format(payload.get("output_format")))
        prepared.append((index, job, prompt, output, payload))
    if args.dry_run:
        for index, _job, prompt, output, payload in prepared:
            print(json.dumps(_dry_run_result(args=args, command="generate-batch", prompt=prompt, payload=payload, output=output), ensure_ascii=False))
        return 0

    def execute(item: tuple[int, dict[str, Any], str, Path, dict[str, Any]]) -> dict[str, Any]:
        index, _job, prompt, output, payload = item
        result = _run_with_optional_retries(
            args=args,
            call=lambda: generate(
                prompt=prompt,
                output=output,
                env=env,
                model=payload["model"],
                size=payload["size"],
                quality=payload.get("quality"),
                n=payload["n"],
                response_format=payload["response_format"],
                background=payload.get("background"),
                output_format=payload.get("output_format"),
                output_compression=payload.get("output_compression"),
                moderation=payload.get("moderation"),
                input_fidelity=payload.get("input_fidelity"),
                force=args.force,
                downscale_max_dim=args.downscale_max_dim,
                downscale_suffix=args.downscale_suffix,
                downscale_format=args.downscale_format,
            ),
        )
        return {"job": index, "prompt": prompt, **result}

    failures: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        futures = {executor.submit(execute, item): item[0] for item in prepared}
        for future in as_completed(futures):
            index = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                failure = {"job": index, "error": str(exc)}
                failures.append(failure)
                print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
                if args.fail_fast:
                    for pending in futures:
                        pending.cancel()
                    break
            else:
                print(json.dumps(result, ensure_ascii=False))
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    commands = {"generate", "edit", "generate-batch"}
    command = "generate"
    if raw_argv and raw_argv[0] in commands:
        command = raw_argv.pop(0)
    parser = _build_parser(command)
    args = parser.parse_args(raw_argv)
    try:
        if command == "generate-batch":
            if args.out_dir is None:
                raise LLMFreeError("generate-batch 必须提供 --out-dir。")
            return _run_batch(args, {} if args.dry_run else load_dotenv(args.env))
        prompt = _render_cli_prompt(args, _resolve_prompt(args))
        if command == "edit" and not args.image:
            raise LLMFreeError("edit 必须至少提供一个 --image。")
        if command == "generate" and args.input_fidelity is not None and not args.image:
            raise LLMFreeError("input-fidelity 只能用于 edit 或携带 --image 的请求。")
        payload = _build_request_payload(args, prompt)
        if args.dry_run:
            print(json.dumps(_dry_run_result(args=args, command=command, prompt=prompt, payload=payload, output=args.output, images=args.image, mask=args.mask), ensure_ascii=False))
            return 0
        result = generate(
            prompt=prompt,
            output=args.output,
            env=load_dotenv(args.env),
            model=payload["model"],
            size=payload["size"],
            quality=payload.get("quality"),
            n=payload["n"],
            response_format=payload["response_format"],
            background=payload.get("background"),
            output_format=payload.get("output_format"),
            output_compression=payload.get("output_compression"),
            moderation=payload.get("moderation"),
            input_fidelity=payload.get("input_fidelity"),
            images=args.image,
            mask=args.mask,
            force=args.force,
            out_dir=args.out_dir,
            downscale_max_dim=args.downscale_max_dim,
            downscale_suffix=args.downscale_suffix,
            downscale_format=args.downscale_format,
        )
        print(json.dumps(result, ensure_ascii=False))
        for item in result["outputs"]:
            print(item["path"])
        return 0
    except (LLMFreeError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
