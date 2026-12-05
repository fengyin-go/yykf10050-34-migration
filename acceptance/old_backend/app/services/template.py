"""条款模板领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class TemplateService(BaseModuleService):
    MODULE = "template"
    ENTITY = "条款模板"
    OPERATION_TERM = "模板确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["模板名称", "条款分类", "标准表述", "适用场景", "负责人", "附注"]
    REQUIRED_FIELDS = ["模板名称", "条款分类", "标准表述"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"模板确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
