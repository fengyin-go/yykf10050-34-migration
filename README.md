# 合同审查台

本地NLP模型根据合同条款段落判断风险级别与缺失条款，展示判断依据并将模糊条款交给人工复核。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              20个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py        通用查询/导出/登记/动作接口
│   ├── app/routers/risk_migration.py   迁移状态/回执/恢复/报告风险追溯接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/risk_store.py         风险独立表 DDL、字段映射、编号提取
│   ├── app/migration.py          迁移引擎：回填/续跑/切换对账/回执恢复/校验
│   ├── app/migrate.py            迁移 CLI（python -m app.migrate）
│   ├── app/store.py              SQLite 仓库（模块 JSON + 风险表阶段路由）
│   ├── entrypoint.sh             容器入口：先幂等迁移再启动 uvicorn
│   └── app/seed.py              示例数据
├── acceptance/
│   ├── run_acceptance.py     任务书全流程端到端验收（63 项检查）
│   └── old_backend/          改造前旧版后端快照（旧报告登记入口）
├── .gitignore
├── Makefile
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 合同登记 | `contract` | 合同 | 合同编号、合同名称、签约主体 |
| 条款抽取 | `clause` | 条款 | 条款编号、条款内容、条款分类 |
| 风险模型 | `risk_model` | 风险模型 | 模型版本、训练样本、准确率值 |
| 风险评估 | `risk_result` | 风险评估 | 评估编号、条款编号、风险等级 |
| 人工复核 | `review` | 人工复核 | 复核编号、原评估结果、复核意见 |
| 条款模板 | `template` | 条款模板 | 模板名称、条款分类、标准表述 |
| 缺失条款 | `gap` | 缺失条款 | 合同编号、缺失类型、影响程度 |
| 签约主体 | `party` | 签约主体 | 主体名称、信用等级、历史纠纷 |
| 期限管理 | `deadline` | 期限 | 期限编号、起算日期、截止日期 |
| 修订记录 | `amendment` | 修订记录 | 修订编号、修订内容、修订原因 |
| 关键词库 | `keyword` | 关键词 | 关键词、风险权重、匹配模式 |
| 训练样本 | `train_data` | 训练样本 | 样本编号、条款原文、标注结果 |
| 版本比对 | `compare` | 版本比对 | 比对编号、源版本号、目标版本 |
| 法规库 | `statute` | 法规 | 法规编号、法规名称、发布单位 |
| 纠错反馈 | `feedback` | 纠错 | 纠错编号、原预测项、正确结果 |
| 义务矩阵 | `obligation` | 义务矩阵 | 义务编号、责任主体、义务内容 |
| 违约金条款 | `penalty` | 违约金 | 条款编号、触发条件、计算方式 |
| 历史合同 | `history` | 历史合同 | 合同编号、合同摘要、履行状态 |
| 批量审核 | `batch` | 批量审核 | 批次编号、合同数量、审核进度 |
| 审核报告 | `report` | 审核报告 | 报告编号、合同编号、风险汇总 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 风险评估独立存储与迁移（v1.1）

风险评估（`risk_result`）原来和其它模块一样，把整条 JSON 列表存在
`modules.records` 里；审核报告（`report`）的`风险汇总`则是一段原文，
历史上只在文字里写评估号（如 `RISK-0003`）。本次改造把风险评估迁移为
独立关系记录，并保证存量编号、风险等级、状态和报告原文全部不变。

### 数据表（与旧 `modules` 表同库）

| 表 | 作用 |
| --- | --- |
| `risk_assessments` | 风险评估独立记录。`id` 沿用旧 JSON 数字主键（`/api/risk_result/{id}` 不变）；`risk_code`（评估编号）UNIQUE，是业务唯一标识；六个中文字段各成列，未知旧字段收进 `extra_json`；`status/pending/abnormal` 与旧契约一致；`origin` 标记 `legacy_backfill`/`new`/`recovered_receipt`。 |
| `risk_migration_receipt` | **风险历史迁移回执**。按旧评估编号 `risk_code` 唯一映射 `receipt_no=RCPT-<编号>`、`legacy_id → target_id`、源状态/等级/摘要和完整源行 JSON；恢复后置 `phase=recovered`。 |
| `risk_migration_state` | 迁移阶段单例行：`pending → backfilling → interrupted/backfilled → cutting → completed`（失败为 `failed`）。阶段翻转与切换对账在同一个 `BEGIN IMMEDIATE` 事务内提交。 |
| `risk_write_journal` | 风险写入申请台账：每次登记/确认生成 `application_id`，成功与数据同事务落 `committed`；锁/切换冲突失败落 `failed_retryable` 且 `retryable=1`。 |

迁移完成时还会在数据库旁导出回执文件
`workbench.sqlite3.risk-receipt.json`（路径可用 `RISK_RECEIPT_PATH` 覆盖），
供部署与运维按明确的旧评估编号接续查阅。

### 迁移命令（`backend/` 目录，先 `pip install -r requirements.txt`）

```bash
# 完整迁移：逐行回填（每行独立提交，可中断）→ 重读最新旧 JSON 对账 → 切换
.venv/bin/python -m app.migrate run
# 断点续跑：重复执行即可，已有回执的编号跳过，绝不重复三条存量
.venv/bin/python -m app.migrate run
# 演练“回填写了一部分进程中断”：新回填 1 条后以退出码 2 中断
.venv/bin/python -m app.migrate run --fail-after 1
# 放大回填窗口（每行停顿），用于与在线写入并发演练
.venv/bin/python -m app.migrate run --row-delay 0.6
.venv/bin/python -m app.migrate status            # 阶段与计数
.venv/bin/python -m app.migrate receipts          # 回执清单
.venv/bin/python -m app.migrate receipts RISK-0003
.venv/bin/python -m app.migrate recover RISK-0003 # 按回执恢复缺失评估
.venv/bin/python -m app.migrate verify            # 一致性校验
```

数据库路径取 `--db` 参数或 `WORKBENCH_DB` 环境变量，默认
`backend/runtime/workbench.sqlite3`。

### 切换与在途写入的一致性

- 切换前（阶段非 `completed`）在线风险读写仍走旧 `modules` JSON 路径，
  旧版环境、旧接口和报告汇总里的编号都照常可用；
- 回填按行提交并以回执为检查点，中断后重启只补未回执的行；
- 切换事务持有写锁后**重读最新旧 JSON**，把回填窗口内人工确认、新条款
  登记等所有已成功提交的写入对账 upsert 进新表，再原子翻转阶段；
- 在线服务每次读写实时读取阶段：切换提交后，新请求立即走
  `risk_assessments`，读路径不会出现半新半旧；
- SQLite 写锁串行化所有写事务；若某次申请在切换窗口遇到锁冲突，接口返回
  `409 {ok:false, code:"WRITE_CONFLICT", retryable:true}` 并登记失败台账，
  调用方按原编号再次办理即可；已提交的成功写入不遗漏。

### 报告汇总编号追溯与回执恢复接口

```text
POST /api/risk-migration/run                     经接口触发幂等迁移（可带 fail_after/row_delay）
GET  /api/risk-migration/status                 迁移阶段/计数
GET  /api/risk-migration/receipts?code=RISK-0003
GET  /api/risk-migration/receipts/RISK-0003     回执 + 当前评估
POST /api/risk-migration/recover                {"risk_code":"RISK-0003"}
GET  /api/risk-migration/applications?status=failed_retryable
GET  /api/risk_result/by-code/RISK-0003         按业务编号查独立记录
GET  /api/report/{report_id}/risk-links         解析风险汇总原文中的 RISK 编号
```

`/api/report/{id}/risk-links` 用正则从`风险汇总`原文提取全部 `RISK-...`
编号（原文不做任何改写），逐个返回新表记录、回执和 `recovery_available`。
若切换后某条记录在新表查不到（如被误删），`by-code` 返回 404
`RISK_NOT_FOUND` 并带回执；调用 `recover`（或 CLI `recover`）按回执保存的
源行快照整行恢复：编号、id、风险等级与**实际状态**原样带回——已经确认的
旧评估恢复后仍是「已确认」，不会退回草稿；行仍存在时只补空列、不覆盖状态。

### 部署流程

- 容器：`backend/entrypoint.sh` 在启动 uvicorn 前执行
  `python -m app.migrate run`（幂等可续跑；失败则容器退出，由
  `restart: unless-stopped` 拉起续跑），随后 `exec uvicorn ...`。
  Dockerfile 设 `WORKBENCH_DB=/srv/app/runtime/workbench.sqlite3` 并声明
  `VOLUME /srv/app/runtime`；`docker-compose.yml` 用命名卷
  `workbench-runtime` 持久化数据库与回执文件。
- 可选一次性迁移作业：`docker compose run --rm migrate`
  （`migrate` profile）。
- 本地：`make migrate` 执行迁移；`cd backend && ./run.sh` 启动时也会先
  幂等迁移再启动服务；`make test` 运行全部 pytest（含迁移专项测试）。

### 端到端验收

`acceptance/run_acceptance.py`（纯标准库，`make acceptance` 等价）会自动：

1. 启动 `acceptance/old_backend/` 中**改造前的旧版后端快照**，用旧报告
   登记入口保存两份汇总均含 `RISK-0003` 的报告；
2. 迁移旧库并逐项核对两份报告原文与 `RISK-0003` 旧结论可分别查回；
3. 以 `--fail-after 1` 制造部分回填中断，验证重启后原文/源评估可读、
   续跑不重复三条存量；
4. 让带行延迟的回填与人工确认、6 条新风险登记并发，核验切换后 9 条评估
   的唯一标识/状态/台账对账，并制造写锁冲突验证 409、失败台账与重试；
5. 删除新表 `RISK-0003` 模拟切换后查评估失败，凭回执恢复并继续确认，
   验证报告原文保持、已确认状态不回退（另用 CLI 恢复 `RISK-0002`）。

运行产物在 `acceptance/work/`（各库、服务日志、`acceptance-report.json`）。
当前仓库内运行结果为 **63/63 项检查通过**，后端 pytest **15 项全部通过**。

