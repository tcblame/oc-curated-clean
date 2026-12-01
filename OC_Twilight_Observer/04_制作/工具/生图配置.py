"""所有生图入口共用的本地 env；不读取进程凭据或内置密钥。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re


DEFAULT_ENV_PATH = Path(__file__).resolve().parents[3] / ".env.private" / ".env.local"


def load_image_env(path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    path = Path(path).expanduser()
    try:
        if path.is_symlink():
            raise ValueError(f"生图配置不能使用符号链接：{path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeError):
        raise ValueError(f"无法读取生图配置：{path}。请在该文件配置对应服务的 Key。") from None

    values: dict[str, str] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        # 报错只含文件和行号，不能回显可能包含凭据的原始行。
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in values:
            raise ValueError(f"{path.name} 第 {number} 行赋值无效或变量重复。")
        if value.startswith(("'", '"')):
            quote = value[0]
            end = value.find(quote, 1)
            if end == 0 or (value[end + 1:].strip() and not value[end + 1:].lstrip().startswith("#")):
                raise ValueError(f"{path.name} 第 {number} 行引号无效。")
            value = value[1:end]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[name] = value
    return values


def api_key_fingerprint(name: str = "AI_PAI_API_KEY") -> str:
    key = load_image_env().get(name, "").strip()
    if not key:
        raise ValueError(f"生图配置缺少 {name}。")
    return hashlib.sha256(key.encode("utf-8")).hexdigest()
