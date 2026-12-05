"""缺失条款领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class GapService(BaseModuleService):
    MODULE = "gap"
    ENTITY = "缺失条款"
    OPERATION_TERM = "缺失确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["合同编号", "缺失类型", "影响程度", "补救建议", "负责人", "附注"]
    REQUIRED_FIELDS = ["合同编号", "缺失类型", "影响程度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"缺失确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
