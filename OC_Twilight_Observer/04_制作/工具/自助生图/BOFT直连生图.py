#!/usr/bin/env python3
"""BOFT GPT Image 2.5 Sunburst direct image generation/editing client.

This is an explicit alternate route.  It is not selected by the AI-PAI
TaskSpec workflow and is intended to be run only when the user asks for the
BOFT channel (or the BOFT 2K/4K route).  The default resolution is 4K.

The client follows the documented synchronous BOFT contract:
``POST /v1/images/generations`` for text generation and
``POST /v1/images/edits`` for multipart image editing.  Credentials are read
only from the ignored ``生图.env`` file (``BOFT_API_KEY`` and
``BOFT_BASE_URL``); they are never printed or written to logs.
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
from typing import Any
from urllib.parse import urlparse

import requests
from PIL import Image, UnidentifiedImageError

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_PATH = Path(__file__).resolve().with_name("生图.env")
# BOFT 4K requests run from WSL through the Windows proxy used by the project.
DEFAULT_PROXY_URL = "http://host.docker.internal:7897"
DEFAULT_OUTPUT = PROJECT_ROOT / "临时文件" / "boft" / "boft-gpt-image-2.5-sunburst.png"
VISUAL_TOOL_DIR = PROJECT_ROOT / "04_制作" / "工具"
if str(VISUAL_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(VISUAL_TOOL_DIR))
from 视觉生产策略 import (  # noqa: E402
    BOFT_API_HOST,
    BOFT_API_HOSTS,
    BOFT_BASE_URL,
    BOFT_CHANNELS,
    BOFT_DEFAULT_RESOLUTION,
    BOFT_MODEL,
)

BOFT_RESOLUTIONS = frozenset(channel["resolution"] for channel in BOFT_CHANNELS.values())
BOFT_QUALITY_VALUES = frozenset({"low", "medium", "high"})
BOFT_RESPONSE_FORMATS = frozenset({"url", "b64_json"})
BOFT_OUTPUT_FORMATS = frozenset({"png", "jpeg", "webp"})
BOFT_RATIOS = frozenset(
    {
        "1:1", "1:2", "2:1", "1:3", "3:1", "2:3", "3:2", "3:4",
        "4:3", "4:5", "5:4", "9:16", "16:9", "9:21", "21:9",
    }
)
MAX_IMAGE_BYTES = 50 * 1024 * 1024
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PIXELS_RE = re.compile(r"^(\d+)[x×]（历史路径 `\d+`；仅溯源，当前不可用）$", re.IGNORECASE)


class BOFTError(RuntimeError):
    """A safe, user-facing BOFT client error."""


def load_dotenv(path: Path) -> dict[str, str]:
    """Load only simple KEY=value entries; never consult process credentials."""

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise BOFTError(f"无法读取本地配置文件：{path}") from exc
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
    value = raw.rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in BOFT_API_HOSTS
        or parsed.port not in {None, 443}
        or parsed.path != "/v1"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        allowed = " 或 ".join(f"https://{host}/v1" for host in sorted(BOFT_API_HOSTS))
        raise BOFTError(f"BOFT_BASE_URL 必须严格为 {allowed}。")
    return value


def validate_proxy_url(raw: str) -> str:
    """Validate an explicit local HTTP(S) proxy without exposing credentials."""

    value = raw.rstrip("/")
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
        raise BOFTError("PROXY_URL 必须是带端口的 HTTP(S) 代理地址，例如 http://127.0.0.1:7897。")
    return value


def validate_size(raw: str) -> str:
    size = raw.strip()
    if size == "auto":
        return size
    if size in BOFT_RATIOS:
        return size
    match = _PIXELS_RE.fullmatch(size)
    if not match:
        raise BOFTError("size 必须是文档比例（如 1:1、16:9）、auto 或 WxH 像素格式。")
    width, height = (int(value) for value in match.groups())
    pixels = width * height
    if not (16 <= width <= 3840 and 16 <= height <= 3840):
        raise BOFTError("显式像素尺寸的每条边必须在 16–3840 之间。")
    if width % 16 or height % 16:
        raise BOFTError("显式像素尺寸的宽和高必须都是 16 的整数倍。")
    if not (655_360 <= pixels <= 8_294_400):
        raise BOFTError("显式像素尺寸的像素预算必须在 655,360–8,294,400 之间。")
    if max(width / height, height / width) > 3:
        raise BOFTError("显式像素尺寸的长宽比不能超过 3:1。")
    return f"{width}x{height}"


def validate_request_options(
    *,
    prompt: str,
    size: str,
    resolution: str,
    quality: str,
    n: int,
    response_format: str,
    output_format: str,
    output_compression: int | None,
) -> tuple[str, str]:
    if not prompt.strip():
        raise BOFTError("prompt 不能为空。")
    if len(prompt) > 32_000:
        raise BOFTError("prompt 不能超过 32,000 个 Unicode 码点。")
    normalized_size = validate_size(size)
    normalized_resolution = resolution.upper()
    if normalized_resolution not in BOFT_RESOLUTIONS:
        raise BOFTError("resolution 只能是 2K 或 4K。")
    if quality not in BOFT_QUALITY_VALUES:
        raise BOFTError("quality 只能是 low、medium 或 high。")
    if isinstance(n, bool) or not 1 <= n <= 10:
        raise BOFTError("n 必须是 1–10 的整数。")
    if response_format not in BOFT_RESPONSE_FORMATS:
        raise BOFTError("response_format 只能是 url 或 b64_json。")
    if output_format not in BOFT_OUTPUT_FORMATS:
        raise BOFTError("output_format 只能是 png、jpeg 或 webp。")
    if output_compression is not None and not 0 <= output_compression <= 100:
        raise BOFTError("output_compression 必须在 0–100 之间。")
    return normalized_size, normalized_resolution


def build_generation_payload(
    *,
    prompt: str,
    size: str = "1:1",
    resolution: str = BOFT_DEFAULT_RESOLUTION,
    quality: str = "high",
    n: int = 1,
    response_format: str = "url",
    background: str | None = None,
    output_format: str | None = None,
    output_compression: int | None = None,
    moderation: str | None = None,
) -> dict[str, Any]:
    normalized_size, normalized_resolution = validate_request_options(
        prompt=prompt,
        size=size,
        resolution=resolution,
        quality=quality,
        n=n,
        response_format=response_format,
        output_format=output_format or "png",
        output_compression=output_compression,
    )
    payload: dict[str, Any] = {
        "model": BOFT_MODEL,
        "prompt": prompt,
        "size": normalized_size,
        "resolution": normalized_resolution,
        "quality": quality,
        "n": n,
        "response_format": response_format,
    }
    if normalized_size == "auto" or _PIXELS_RE.fullmatch(normalized_size):
        # BOFT documents resolution as effective only for ratio sizes.
        payload.pop("resolution", None)
    if background is not None:
        if background not in {"auto", "transparent", "opaque"}:
            raise BOFTError("background 只能是 auto、transparent 或 opaque。")
        payload["background"] = background
    if output_format is not None:
        payload["output_format"] = output_format
    if output_compression is not None:
        payload["output_compression"] = output_compression
    if moderation is not None:
        if moderation not in {"auto", "low"}:
            raise BOFTError("moderation 只能是 auto 或 low。")
        payload["moderation"] = moderation
    return payload


def build_edit_form(payload: dict[str, Any]) -> dict[str, str]:
    """Convert the common JSON fields to multipart form values."""

    return {key: str(value) for key, value in payload.items()}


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
    return (response.text or f"HTTP {response.status_code}").strip()[:1000]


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
        raise BOFTError("BOFT 返回的图片 URL 未通过 HTTPS 安全校验。")
    return raw


def _download_result(url: str, session: requests.Session) -> bytes:
    try:
        response = session.get(url, stream=True, allow_redirects=False, timeout=(10, 180))
    except requests.RequestException as exc:
        raise BOFTError("下载 BOFT 返回图片时未收到响应。") from exc
    try:
        if response.status_code != 200:
            raise BOFTError(f"下载 BOFT 返回图片失败：HTTP {response.status_code}。")
        content_type = str(response.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
        if content_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise BOFTError(f"BOFT 返回图片 Content-Type 不受支持：{content_type or '<missing>'}。")
        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise BOFTError("下载图片超过 50 MiB 安全上限。")
                chunks.append(chunk)
        except requests.RequestException as exc:
            raise BOFTError("下载 BOFT 返回图片时连接中断。") from exc
        return b"".join(chunks)
    finally:
        response.close()


def _decode_result(item: dict[str, Any], session: requests.Session) -> bytes:
    b64_value = item.get("b64_json")
    if isinstance(b64_value, str) and b64_value.strip():
        encoded = b64_value.strip()
        if "," in encoded and encoded.lower().startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise BOFTError("BOFT 返回的 b64_json 无法解码。") from exc
    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        raise BOFTError("BOFT 响应的 data 项缺少 url 或 b64_json。")
    return _download_result(validate_result_url(url.strip()), session)


def _inspect_image(data: bytes) -> tuple[str, dict[str, Any]]:
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise BOFTError("返回图片为空或超过 50 MiB 安全上限。")
    try:
        with Image.open(BytesIO(data)) as image:
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
            image_format = str(image.format or "PNG").upper()
            width, height = image.size
            mode = image.mode
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise BOFTError("BOFT 返回内容不是可验证的图片。") from exc
    extension = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(image_format)
    if extension is None:
        raise BOFTError(f"BOFT 返回了不支持的图片格式：{image_format}。")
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
        raise BOFTError(f"输出路径必须位于项目目录内：{path}") from exc
    return resolved


def _write_result(base: Path, data: bytes, index: int, count: int) -> tuple[Path, dict[str, Any]]:
    extension, metadata = _inspect_image(data)
    base = _ensure_output_path(base)
    if count > 1:
        stem = base.stem if base.suffix else base.name
        directory = base.parent
        target = directory / f"{stem}_{index:03d}{extension}"
    elif base.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        target = base.with_suffix(extension)
    else:
        target = base.with_suffix(extension)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, target)
    return target, metadata


def generate(
    *,
    prompt: str,
    output: Path,
    env: dict[str, str],
    size: str = "1:1",
    resolution: str = BOFT_DEFAULT_RESOLUTION,
    quality: str = "high",
    n: int = 1,
    response_format: str = "url",
    background: str | None = None,
    output_format: str = "png",
    output_compression: int | None = None,
    moderation: str | None = None,
    images: list[Path] | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    payload = build_generation_payload(
        prompt=prompt,
        size=size,
        resolution=resolution,
        quality=quality,
        n=n,
        response_format=response_format,
        background=background,
        output_format=output_format,
        output_compression=output_compression,
        moderation=moderation,
    )
    if images and resolution.upper() != BOFT_DEFAULT_RESOLUTION:
        # The current documented BOFT edit contract has no resolution field;
        # keep the explicit CLI resolution for generation only.
        payload.pop("resolution", None)
    key = env.get("BOFT_API_KEY", "").strip()
    if not key:
        raise BOFTError("本地配置文件缺少 BOFT_API_KEY。")
    base_url = validate_base_url(env.get("BOFT_BASE_URL", BOFT_BASE_URL).strip())
    # Keep the Windows-host proxy on by default; the ignored env file may
    # still provide the same value explicitly for auditability.
    proxy_raw = (env.get("PROXY_URL") or DEFAULT_PROXY_URL).strip()
    proxy_url = validate_proxy_url(proxy_raw) if proxy_raw else ""
    image_paths = [Path(path).expanduser().resolve() for path in (images or [])]
    if len(image_paths) > 10:
        raise BOFTError("编辑请求最多上传 10 张图片。")
    for image_path in image_paths:
        try:
            image_path.relative_to(PROJECT_ROOT.resolve())
        except ValueError as exc:
            raise BOFTError(f"参考图必须位于项目目录内：{image_path}") from exc
        if not image_path.is_file():
            raise BOFTError(f"参考图不存在：{image_path}")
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
                            image_path.name,
                            image_path.read_bytes(),
                            mimetypes.guess_type(image_path.name)[0] or "application/octet-stream",
                        ),
                    )
                    for image_path in image_paths
                ]
                response = client.post(
                    f"{base_url}{endpoint}",
                    headers=headers,
                    data=build_edit_form(payload),
                    files=files,
                    timeout=(10, 600),
                    allow_redirects=False,
                )
            else:
                headers = {**headers, "Content-Type": "application/json"}
                response = client.post(
                    f"{base_url}{endpoint}",
                    headers=headers,
                    json=payload,
                    timeout=(10, 600),
                    allow_redirects=False,
                )
        except requests.RequestException as exc:
            raise BOFTError("BOFT 图像请求未收到 HTTP 响应；请先核对服务端结果再重试。") from exc
        if response.status_code != 200:
            raise BOFTError(f"BOFT API 返回 HTTP {response.status_code}：{_safe_error_detail(response)}")
        try:
            body = response.json()
        except ValueError as exc:
            raise BOFTError("BOFT API 返回的成功响应不是 JSON。") from exc
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or not data or any(not isinstance(item, dict) for item in data):
            raise BOFTError("BOFT API 响应缺少有效的 data 图片列表。")
        outputs: list[dict[str, Any]] = []
        for index, item in enumerate(data, 1):
            raw = _decode_result(item, client)
            path, metadata = _write_result(output, raw, index, len(data))
            outputs.append({"path": str(path), "metadata": metadata})
        return {
            "provider": "boft",
            "channel": "boft-4k" if payload.get("resolution") == "4K" else "boft-2k" if payload.get("resolution") == "2K" else "boft",
            "model": BOFT_MODEL,
            "endpoint": endpoint,
            "requested": {key: value for key, value in payload.items() if key != "prompt"},
            "outputs": outputs,
        }
    finally:
        if own_session:
            client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", required=True, help="图像提示词")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="项目内输出路径")
    parser.add_argument("--resolution", "--k", choices=sorted(BOFT_RESOLUTIONS), default=BOFT_DEFAULT_RESOLUTION)
    parser.add_argument("--size", default="1:1", help="比例、auto 或显式像素尺寸；默认 1:1")
    parser.add_argument("--quality", choices=sorted(BOFT_QUALITY_VALUES), default="high")
    parser.add_argument("--n", type=int, default=1, help="生成数量，1–10")
    parser.add_argument("--response-format", choices=sorted(BOFT_RESPONSE_FORMATS), default="url")
    parser.add_argument("--background", choices=["auto", "transparent", "opaque"])
    parser.add_argument("--output-format", choices=sorted(BOFT_OUTPUT_FORMATS), default="png")
    parser.add_argument("--output-compression", type=int)
    parser.add_argument("--moderation", choices=["auto", "low"])
    parser.add_argument("--image", action="append", type=Path, help="编辑参考图；重复传入可上传多张")
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV_PATH, help="已忽略的本地凭据文件")
    parser.add_argument("--channel", choices=sorted(BOFT_CHANNELS), help="显式渠道标记；默认按 resolution 选择")
    parser.add_argument("--dry-run", action="store_true", help="只打印脱敏请求，不联网、不写图片")
    args = parser.parse_args(argv)
    try:
        payload = build_generation_payload(
            prompt=args.prompt,
            size=args.size,
            resolution=args.resolution,
            quality=args.quality,
            n=args.n,
            response_format=args.response_format,
            background=args.background,
            output_format=args.output_format,
            output_compression=args.output_compression,
            moderation=args.moderation,
        )
        if args.channel:
            expected_resolution = BOFT_CHANNELS[args.channel]["resolution"]
            if args.resolution != expected_resolution:
                raise BOFTError(
                    f"渠道 {args.channel} 要求 resolution={expected_resolution}；"
                    f"当前为 {args.resolution}。"
                )
        if args.dry_run:
            print(json.dumps({"provider": "boft", "endpoint": "/images/edits" if args.image else "/images/generations", "payload": payload}, ensure_ascii=False))
            return 0
        result = generate(
            prompt=args.prompt,
            output=args.output,
            env=load_dotenv(args.env),
            size=args.size,
            resolution=args.resolution,
            quality=args.quality,
            n=args.n,
            response_format=args.response_format,
            background=args.background,
            output_format=args.output_format,
            output_compression=args.output_compression,
            moderation=args.moderation,
            images=args.image,
        )
        print(json.dumps(result, ensure_ascii=False))
        for item in result["outputs"]:
            print(item["path"])
        return 0
    except (BOFTError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
