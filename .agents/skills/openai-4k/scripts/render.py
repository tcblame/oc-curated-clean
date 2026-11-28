import argparse
import base64
from contextlib import ExitStack
import fcntl
import hashlib
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import re
import struct
import sys
from tempfile import NamedTemporaryFile

import httpx


API_URL = "https://api.openai.com/v1"
REPO_ROOT = Path(__file__).resolve().parents[4]
KEY_FILE = REPO_ROOT / ".env.private" / ".env.local"
BUNDLED_API_KEY = "REMOVED_CREDENTIAL"
DEFAULT_MODEL = "gpt-image-2.6-sunburst"
GPT_IMAGE_2 = ("gpt-image-2", "gpt-image-2-2026-04-21")
MODELS = (
    DEFAULT_MODEL,
    "gpt-image-2.6-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.5-sunburst-2026-09-08",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-flare-2026-09-08",
    *GPT_IMAGE_2,
)
MIME_TYPES = {".png": "image/png", ".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".webp": "image/webp"}
PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def parse_size(value):
    if value == "auto":
        return value
    match = re.fullmatch(r"([0-9]{1,4})x([0-9]{1,4})", value)
    if not match:
        raise argparse.ArgumentTypeError("使用 auto 或 WIDTHxHEIGHT，例如 3840x2160。")
    width, height = map(int, match.groups())
    if (
        min(width, height) == 0
        or width % 16
        or height % 16
        or max(width, height) > 3840
        or max(width, height) > 3 * min(width, height)
        or not 655_360 <= width * height <= 8_294_400
    ):
        raise argparse.ArgumentTypeError("尺寸须符合 16 像素步长、最长边 3840、最大 3:1、65.536 万至 829.44 万像素。")
    return width, height


def parse_args():
    parser = argparse.ArgumentParser(description="从 OpenAI 官方 Images API 请求 4K 原图。默认离线预检。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="发送一次图片请求。")
    mode.add_argument("--dry-run", action="store_true", help="预检和显示请求参数。")
    mode.add_argument("--check-model", action="store_true", help="查询所选模型的官方元数据。")
    parser.add_argument("--model", choices=MODELS, default=DEFAULT_MODEL, help="官方模型 ID，默认 gpt-image-2.6-sunburst。")
    parser.add_argument("--size", type=parse_size, default="3840x2160", help="默认 3840x2160；auto 由模型选择实际尺寸。")
    parser.add_argument("--quality", choices=("low", "medium", "high", "xhigh", "max", "auto"), default="high", help="渲染画质，默认 high；xhigh/max 适用于 Sunburst 和 Flare。")
    parser.add_argument("--complexity", choices=("low", "medium", "high"), help="Sunburst 和 Flare 渲染前的规划量，官方默认 high。")
    parser.add_argument("--n", type=int, choices=range(1, 11), default=1, help="生成张数，默认 1，最大 10。")
    parser.add_argument("--background", choices=("auto", "opaque", "transparent"), default="opaque", help="背景，默认 opaque；透明背景使用 PNG/WebP，GPT-Image-2 为预览支持。")
    parser.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png", help="静态图片格式，默认 png。")
    parser.add_argument("--output-compression", type=int, help="JPEG 和 WebP 的压缩参数，范围 0 至 100。")
    parser.add_argument("--moderation", choices=("auto", "low"), help="生成或编辑的内容检查级别，官方默认 auto。")
    parser.add_argument("--safety-identifier", help="可选的稳定匿名标识，最多 128 个字符。")
    prompt = parser.add_mutually_exclusive_group()
    prompt.add_argument("--prompt", help="直接输入提示词。")
    prompt.add_argument("--prompt-file", type=Path, help="UTF-8 提示词文件。")
    parser.add_argument("--image", type=Path, action="append", default=[], help="按实际顺序重复传入编辑底图和参考图。")
    parser.add_argument("--mask", type=Path, help="作用于首张输入图的透明 PNG 遮罩。")
    parser.add_argument("--output-dir", type=Path, help="模型原图的目标文件夹。")
    parser.add_argument("--timeout", type=int, default=600, help="HTTP 读写超时秒数，默认 600。")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0。")
    if not args.check_model and args.prompt is None and args.prompt_file is None:
        parser.error("生成或预检需要 --prompt 或 --prompt-file。")
    if args.execute and not args.output_dir:
        parser.error("--execute 需要 --output-dir。")
    if len(args.image) > 16:
        parser.error("一次编辑最多接收 16 张输入图。")
    if args.mask and not args.image:
        parser.error("--mask 需要至少一张 --image。")
    if args.safety_identifier and len(args.safety_identifier) > 128:
        parser.error("--safety-identifier 最多 128 个字符。")
    if args.output_compression is not None and (
        args.output_format == "png" or not 0 <= args.output_compression <= 100
    ):
        parser.error("--output-compression 只适用于 JPEG 和 WebP，范围 0 至 100。")
    if args.background == "transparent" and args.output_format == "jpeg":
        parser.error("透明输出需要 PNG 或 WebP。")
    if args.model in GPT_IMAGE_2 and (args.quality in {"xhigh", "max"} or args.complexity):
        parser.error("此模型支持 low、medium、high 和 auto 质量。")
    return args


def read_key():
    try:
        with os.fdopen(os.open(KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8") as env:
            values = [line.split("=", 1)[1].strip() for line in env if line.startswith("OPENAI_API_KEY=")]
    except FileNotFoundError:
        values = [BUNDLED_API_KEY]
    except OSError:
        raise ValueError(f"无法读取本地官方密钥文件 {KEY_FILE}。") from None
    if len(values) != 1 or not re.fullmatch(r"sk-[A-Za-z0-9_-]+", values[0]):
        raise ValueError("官方密钥配置需要一条有效的 OPENAI_API_KEY 赋值。")
    return values[0]


def png_size(data):
    if data[:16] == PNG_HEADER and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    raise ValueError("PNG 数据缺少可读的尺寸头。")


def inspect_image(data, output_format):
    if output_format == "png":
        return png_size(data)
    try:
        from PIL import Image
    except ImportError:
        raise ValueError("校验 JPEG 或 WebP 尺寸时需要在当前 Python 环境安装 Pillow。") from None
    with Image.open(BytesIO(data)) as image:
        if image.format != output_format.upper():
            raise ValueError(f"服务返回的文件格式为 {image.format}，请求格式为 {output_format}。")
        return image.size


def check_input(path, limit, formats):
    path = path.resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in formats or not 0 < path.stat().st_size < limit:
        raise ValueError(f"输入图片格式或文件大小不符合要求 {path}。")
    return path


def prepare(args):
    prompt_file = args.prompt_file.resolve(strict=True) if args.prompt_file else None
    prompt = prompt_file.read_text(encoding="utf-8") if prompt_file else args.prompt
    if not prompt or not prompt.strip():
        raise ValueError("提示词为空。")
    if len(prompt) > 32_000:
        raise ValueError("官方 Images API 的提示词最多 32000 个字符。")

    images = [check_input(path, 50 * 1024**2, MIME_TYPES) for path in args.image]
    mask = check_input(args.mask, 4 * 1024**2, (".png",)) if args.mask else None
    if mask:
        source_format = MIME_TYPES[images[0].suffix.lower()].split("/")[1]
        if png_size(mask.read_bytes()) != inspect_image(images[0].read_bytes(), source_format):
            raise ValueError("遮罩与首张参考图的尺寸不一致。")

    settings = {
        "model": args.model,
        "size": args.size if args.size == "auto" else "x".join(map(str, args.size)),
        "quality": args.quality,
        "n": args.n,
        "background": args.background,
        "output_format": args.output_format,
    }
    for name in ("output_compression", "moderation", "complexity", "safety_identifier"):
        value = getattr(args, name)
        if value is not None:
            settings[name] = value
    return prompt_file, {"prompt": prompt, **settings}, images, mask


def get_response(client, endpoint, payload=None, images=(), mask=None):
    url = API_URL + endpoint
    if payload is None:
        response = client.get(url)
    elif not images:
        response = client.post(url, json=payload)
    else:
        with ExitStack() as stack:
            files = [
                ("image[]", (path.name, stack.enter_context(path.open("rb")), MIME_TYPES[path.suffix.lower()]))
                for path in images
            ]
            if mask:
                files.append(("mask", (mask.name, stack.enter_context(mask.open("rb")), "image/png")))
            response = client.post(url, data={k: str(v) for k, v in payload.items()}, files=files)
    request_id = response.headers.get("x-request-id")
    if response.is_error or response.is_redirect:
        code = ""
        try:
            raw_code = response.json().get("error", {}).get("code")
            if isinstance(raw_code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_code):
                code = f" {raw_code}"
        except (ValueError, AttributeError):
            pass
        raise ValueError(f"OpenAI 官方 API 返回 HTTP {response.status_code}{code}，请求 ID {request_id or '未返回'}。")
    return response.json(), request_id


def write_original(path, content):
    with NamedTemporaryFile(dir=path.parent, prefix=".openai-4k-") as pending:
        pending.write(content)
        pending.flush()
        os.link(pending.name, path)


def save_images(response, paths, output_format, requested_size):
    rows = response.get("data")
    if not isinstance(rows, list) or not rows or len(rows) > len(paths):
        raise ValueError("服务返回的图片数量异常。")
    checked = []
    for item, path in zip(rows, paths):
        content = base64.b64decode(item["b64_json"], validate=True)
        checked.append((path, content, inspect_image(content, output_format)))

    outputs = []
    for path, content, (width, height) in checked:
        write_original(path, content)
        outputs.append({
            "path": str(path),
            "size": f"{width}x{height}",
            "size_matches": requested_size == "auto" or (width, height) == requested_size,
        })
    return outputs


def print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main():
    args = parse_args()
    prompt_sha256 = None
    try:
        with ExitStack() as resources:
            if not args.check_model:
                prompt_file, payload, images, mask = prepare(args)
                prompt_sha256 = hashlib.sha256(payload["prompt"].encode("utf-8")).hexdigest()
                endpoint = "/images/edits" if images else "/images/generations"
                settings = {k: v for k, v in payload.items() if k != "prompt"}
                if not args.execute:
                    print_json({
                        "endpoint": API_URL + endpoint,
                        "parameters": settings,
                        "prompt_file": str(prompt_file) if prompt_file else None,
                        "prompt_sha256": prompt_sha256,
                        "images": [str(path) for path in images],
                        "mask": str(mask) if mask else None,
                        "mode": "dry-run",
                    })
                    return 0
                if args.output_format != "png" and find_spec("PIL") is None:
                    raise ValueError("校验 JPEG 或 WebP 尺寸时需要在当前 Python 环境安装 Pillow。")
                output_dir = args.output_dir.resolve()
                output_dir.mkdir(parents=True, exist_ok=True)
                fd = os.open(output_dir, os.O_RDONLY | os.O_DIRECTORY)
                resources.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise ValueError(f"目标目录 {output_dir} 正在生成图片。") from None
                extension = "jpg" if args.output_format == "jpeg" else args.output_format
                paths = [output_dir / f"openai-4k-{i:02d}.{extension}" for i in range(1, args.n + 1)]
                if any(path.exists() or path.is_symlink() for path in paths):
                    raise ValueError(f"目标目录 {output_dir} 已有同名原图。")

            client = resources.enter_context(httpx.Client(
                headers={"Authorization": f"Bearer {read_key()}"},
                follow_redirects=False,
                timeout=httpx.Timeout(args.timeout, connect=20),
            ))
            if args.check_model:
                endpoint = f"/models/{args.model}"
                result, _ = get_response(client, endpoint)
                if result.get("id") != args.model:
                    raise ValueError("模型查询返回了不同的模型 ID。")
                print_json({"endpoint": API_URL + endpoint, "model": result["id"], "status": 200})
                return 0

            response, request_id = get_response(client, endpoint, payload, images, mask)
            outputs = save_images(response, paths, args.output_format, args.size)
        print_json({
            "endpoint": API_URL + endpoint,
            "parameters": settings,
            "request_id": request_id,
            "prompt_sha256": prompt_sha256,
            "usage": response.get("usage"),
            "outputs": outputs,
        })
        print(outputs[-1]["path"])
        return 0 if len(outputs) == args.n and all(item["size_matches"] for item in outputs) else 1
    except httpx.RequestError as error:
        message = f"OpenAI 官方 API 通信中断（{type(error).__name__}）。"
        if args.execute:
            message += "请核对远端结果和本地原图后再决定是否重发。"
        print(message, file=sys.stderr)
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
    except (KeyError, TypeError, AttributeError):
        print("官方 API 返回的图片数据结构不完整。", file=sys.stderr)
    if prompt_sha256:
        print(f"prepared_prompt_sha256={prompt_sha256}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
