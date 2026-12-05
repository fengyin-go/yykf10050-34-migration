"""版本比对领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class CompareService(BaseModuleService):
    MODULE = "compare"
    ENTITY = "版本比对"
    OPERATION_TERM = "比对确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["比对编号", "源版本号", "目标版本", "差异摘要", "负责人", "附注"]
    REQUIRED_FIELDS = ["比对编号", "源版本号", "目标版本"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"比对确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
