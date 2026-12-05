"""违约金条款领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class PenaltyService(BaseModuleService):
    MODULE = "penalty"
    ENTITY = "违约金"
    OPERATION_TERM = "违约金确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["条款编号", "触发条件", "计算方式", "封顶金额", "负责人", "附注"]
    REQUIRED_FIELDS = ["条款编号", "触发条件", "计算方式"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"违约金确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
