"""请求级上下文：把领域服务生成的写入申请号带回路由响应。"""
from __future__ import annotations

from contextvars import ContextVar

#: 本次风险写入申请的唯一标识（与 risk_write_journal.application_id 对应）。
current_application_id: ContextVar[str | None] = ContextVar(
    "current_risk_application_id", default=None
)
