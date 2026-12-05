.PHONY: install backend frontend migrate migrate-status test acceptance

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/python -m pytest tests/ -q

# 风险评估 JSON 列表 -> 独立表迁移（幂等、可中断续跑；库路径见 WORKBENCH_DB）
migrate:
	cd backend && .venv/bin/python -m app.migrate run

migrate-status:
	cd backend && .venv/bin/python -m app.migrate status

# 端到端验收：旧入口登记两份含 RISK-0003 的报告 -> 迁移 -> 中断续跑 ->
# 并发写入切换 -> 回执恢复（脚本只依赖标准库，会自行拉起/停止本地服务）
acceptance:
	python3 acceptance/run_acceptance.py
