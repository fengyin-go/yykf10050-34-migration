"""历史合同领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class HistoryService(BaseModuleService):
    MODULE = "history"
    ENTITY = "历史合同"
    OPERATION_TERM = "历史确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["合同编号", "合同摘要", "履行状态", "归档日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["合同编号", "合同摘要", "履行状态"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"历史确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
