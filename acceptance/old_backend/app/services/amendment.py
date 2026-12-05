"""修订记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class AmendmentService(BaseModuleService):
    MODULE = "amendment"
    ENTITY = "修订记录"
    OPERATION_TERM = "修订确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["修订编号", "修订内容", "修订原因", "生效日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["修订编号", "修订内容", "修订原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"修订确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
