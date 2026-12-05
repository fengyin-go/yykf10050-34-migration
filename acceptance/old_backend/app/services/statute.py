"""法规库领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class StatuteService(BaseModuleService):
    MODULE = "statute"
    ENTITY = "法规"
    OPERATION_TERM = "法规确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["法规编号", "法规名称", "发布单位", "生效日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["法规编号", "法规名称", "发布单位"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"法规确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
