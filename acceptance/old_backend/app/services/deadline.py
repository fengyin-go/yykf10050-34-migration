"""期限管理领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class DeadlineService(BaseModuleService):
    MODULE = "deadline"
    ENTITY = "期限"
    OPERATION_TERM = "期限确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["期限编号", "起算日期", "截止日期", "提醒方式", "负责人", "附注"]
    REQUIRED_FIELDS = ["期限编号", "起算日期", "截止日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"期限确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
