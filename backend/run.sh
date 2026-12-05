#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
# 部署新版：先把旧库中的风险评估 JSON 列表幂等迁移到独立表（可中断续跑）。
# 已完成时为安全空操作；可用 RUN_RISK_MIGRATION=0 跳过。
if [ "${RUN_RISK_MIGRATION:-1}" = "1" ]; then
  .venv/bin/python -m app.migrate run
fi
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
