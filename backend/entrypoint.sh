#!/usr/bin/env bash
# 合同审查台容器/部署入口：
# 1. 确保数据目录存在；
# 2. 以幂等、可断点续跑的方式执行风险评估迁移（旧 JSON 列表 -> 独立表 + 回执）；
#    迁移失败则非零退出，由编排平台重启容器后按回执续跑，不会重复存量；
# 3. 启动 uvicorn（CMD 传入的命令）。
set -euo pipefail

cd "$(dirname "$0")"

export WORKBENCH_DB="${WORKBENCH_DB:-/srv/app/runtime/workbench.sqlite3}"
mkdir -p "$(dirname "$WORKBENCH_DB")"

# 容器内依赖装在系统 Python；本地 .venv 部署时可用 PYTHON_BIN 指定解释器。
PYTHON_BIN="${PYTHON_BIN:-python}"

if [ "${RUN_RISK_MIGRATION:-1}" = "1" ]; then
  echo "[entrypoint] 执行风险评估迁移（幂等，可中断续跑）: $PYTHON_BIN -m app.migrate run"
  "$PYTHON_BIN" -m app.migrate run
  echo "[entrypoint] 迁移完成："
  "$PYTHON_BIN" -m app.migrate status || true
fi

exec "$@"
