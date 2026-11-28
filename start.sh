#!/usr/bin/env bash
# 从项目根目录启动服务，可在其他目录通过绝对路径调用。
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# 已激活的 venv 或非 base conda 环境优先，其次使用项目内的 .venv。
if [[ -z "${VIRTUAL_ENV:-}" && ( -z "${CONDA_PREFIX:-}" || "${CONDA_DEFAULT_ENV:-}" == base ) \
      && -x "$root/.venv/bin/python" ]]; then
  if [[ ! -x "$root/.venv/bin/uvicorn" ]]; then
    echo "项目 .venv 缺少 uvicorn。请先激活 .venv，再运行 ./scripts/first-run.sh 安装依赖。" >&2
    exit 1
  fi
  export PATH="$root/.venv/bin:$PATH"
fi

if ! command -v uvicorn >/dev/null 2>&1; then
  echo "找不到 uvicorn。请激活 Python 3.8 环境，再运行 ./scripts/first-run.sh 安装依赖。" >&2
  exit 1
fi

exec "$root/scripts/run.sh"
