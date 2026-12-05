"""签约主体领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class PartyService(BaseModuleService):
    MODULE = "party"
    ENTITY = "签约主体"
    OPERATION_TERM = "主体确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["主体名称", "信用等级", "历史纠纷", "注册资本", "负责人", "附注"]
    REQUIRED_FIELDS = ["主体名称", "信用等级", "历史纠纷"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"主体确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
