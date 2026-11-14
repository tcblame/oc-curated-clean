#!/usr/bin/env bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="$PROJECT_ROOT/.venv/bin/python"
GATEWAY="$PROJECT_ROOT/04_制作/工具/视觉消息网关.py"
RUNTIME_BIN="${CODEX_RUNTIME_BIN:-$(command -v codex || true)}"

if [[ ! -x "$PYTHON" ]]; then
  printf '%s\n' "项目 venv Python 不存在：$PYTHON" >&2
  exit 2
fi
if [[ -z "$RUNTIME_BIN" ]]; then
  printf '%s\n' '找不到 Codex runtime；请设置 CODEX_RUNTIME_BIN 为 app-server 可执行文件。' >&2
  exit 2
fi

exec "$PYTHON" "$GATEWAY" -- "$RUNTIME_BIN" app-server --stdio "$@"
