"""义务矩阵领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class ObligationService(BaseModuleService):
    MODULE = "obligation"
    ENTITY = "义务矩阵"
    OPERATION_TERM = "义务确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["义务编号", "责任主体", "义务内容", "履行期限", "负责人", "附注"]
    REQUIRED_FIELDS = ["义务编号", "责任主体", "义务内容"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"义务确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
