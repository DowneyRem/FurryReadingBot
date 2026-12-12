#!/bin/bash

# Linux 入口：用仓库内的 .venv 执行 script/sync_linpx.py。
# 供 systemd timer / cron / 手动执行；退出码与 Python 脚本一致。
# 需要换解释器时设 PYTHON=/path/to/python 再执行。

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)" || exit 1
cd "$ROOT" || exit 1

PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  echo "找不到 Python：$PYTHON；请先在 $ROOT 执行 uv sync，或用 PYTHON 指定解释器。" >&2
  exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/sync_linpx.py" "$@"
