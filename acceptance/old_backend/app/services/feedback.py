"""纠错反馈领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class FeedbackService(BaseModuleService):
    MODULE = "feedback"
    ENTITY = "纠错"
    OPERATION_TERM = "纠错确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["纠错编号", "原预测项", "正确结果", "纠正原因", "负责人", "附注"]
    REQUIRED_FIELDS = ["纠错编号", "原预测项", "正确结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"纠错确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
