"""业务路由汇总：通用资源路由 + 风险迁移/追溯路由，按模块 key 分派。

ROUTERS 列出路由模块，``app.main`` 统一 ``include_router(module.router)``，
与历史写法保持一致。
"""
from __future__ import annotations

from app.routers import resource, risk_migration

# 迁移/追溯路由含 /api/risk-migration 与 /api/risk_result/by-code，
# 路径段与通用资源路由不重叠；放在前面注册以便阅读与匹配。
ROUTERS = [risk_migration, resource]
