# 端到端验收材料

`run_acceptance.py` 是本次「风险评估从模块 JSON 列表迁移到独立记录」的
全流程验收脚本，只使用 Python 标准库，会自动拉起/停止本地服务与迁移子进程。

## 运行

```bash
# 推荐使用后端已装好依赖的虚拟环境之外的任意 python3 运行脚本本身；
# 脚本会自动调用 ../backend/.venv/bin/python 启动服务和迁移 CLI。
python3 acceptance/run_acceptance.py
# 或在仓库根目录：make acceptance
```

退出码 `0` 表示全部检查通过；非 `0` 时看终端失败项与
`work/acceptance-report.json`。

## 目录内容

- `run_acceptance.py`：五个阶段、63 项断言（详见脚本内 `check(...)`）。
- `old_backend/`：改造前后端代码的**只读快照**（`app/` + `requirements.txt`），
  用于以真实的旧版报告登记入口（`POST /api/report`）构造旧库；
  验收脚本以独立端口（8011/8013/8015）和独立 `WORKBENCH_DB` 启动它，
  不依赖也不修改当前 `backend/`。
- `work/`：运行产物（每次运行开始时清空重建）：
  - `main/`、`resume/`、`conc/` 三套验收 SQLite 库与迁移回执 JSON；
  - `logs/`：各旧版/新版服务与并发迁移的日志；
  - `acceptance-report.json`：逐项检查结果。

## 覆盖的验收路径

1. 旧入口保存两份风险汇总均含 `RISK-0003` 的报告 → 迁移 → 两份原文与
   `RISK-0003` 旧结论分别查回，回执按旧编号映射；
2. `--fail-after 1` 部分回填中断 → 重启后旧报告原文与源评估完整可读 →
   续跑后仍是三条存量、无重复；
3. `--row-delay` 回填与 2 个人工确认、6 条新风险登记并发 → 切换后 9 条
   评估均有唯一 id/编号与真实状态，成功写入的申请号全部在台账
   `committed`；另制造 SQLite 写锁冲突验证 `409 retryable`、
   `failed_retryable` 台账与释放后重试成功；
4. 删除主库新表 `RISK-0003` 模拟按汇总编号查评估失败 → 报告风险链路提示
   回执可恢复 → HTTP `recover` 与 CLI `recover` 分别恢复 `RISK-0003`
   （保持「已确认」）和 `RISK-0002`（保持「待确认」）→ 报告原文始终不变，
   恢复后可继续确认办理。

单元/集成层面的不变量由 `backend/tests/test_risk_migration.py` 覆盖
（`cd backend && .venv/bin/pytest tests/ -q`，共 15 项）。
