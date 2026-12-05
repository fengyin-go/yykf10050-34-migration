"""合同登记领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from app.services.base import BaseModuleService


class ContractService(BaseModuleService):
    MODULE = "contract"
    ENTITY = "合同"
    OPERATION_TERM = "合同确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["合同编号", "合同名称", "签约主体", "签订日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["合同编号", "合同名称", "签约主体"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"合同确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
