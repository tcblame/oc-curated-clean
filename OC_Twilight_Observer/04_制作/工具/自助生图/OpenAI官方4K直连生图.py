"""使用项目已配置的密钥调用 OpenAI 官方 Images API。"""

from pathlib import Path
from runpy import run_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[4]
    renderer = root / ".agents/skills/openai-4k/scripts/render.py"
    raise SystemExit(run_path(str(renderer))["main"]())
