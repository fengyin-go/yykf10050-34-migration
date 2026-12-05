"""风险评估领域服务：字段、状态和动作来自业务配置，数据骨架由基类复用。

迁移切换完成后，基类的 ``store.rows/edit`` 会自动路由到独立的
``risk_assessments`` 表；本服务在通用骨架之外补上：

- 评估编号（RISK-xxxx）唯一登记校验，重复编号给出可办理的提示；
- 每次登记/确认都生成写入申请号并落 ``risk_write_journal``（与数据同事务）；
- 切换窗口遇到 SQLite 写锁冲突时，把本次申请记为 ``failed_retryable``
  并抛出 ``RetryableWriteError``，由接口层返回 409 + retryable，
  调用方按原编号再次办理即可。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from app.request_context import current_application_id
from app.risk_store import RetryableWriteError, new_application_id
from app.services import base as base_module
from app.services.base import BaseModuleService, BusinessReject


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class RiskResultService(BaseModuleService):
    MODULE = "risk_result"
    ENTITY = "风险评估"
    OPERATION_TERM = "评估确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["评估编号", "条款编号", "风险等级", "置信度值", "负责人", "附注"]
    REQUIRED_FIELDS = ["评估编号", "条款编号", "风险等级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"评估确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        application_id = new_application_id()
        current_application_id.set(application_id)
        payload = dict(values or {})
        try:
            with base_module.store.edit(self.MODULE):
                missing = [
                    field
                    for field in self.REQUIRED_FIELDS
                    if not str(payload.get(field) or "").strip()
                ]
                if missing:
                    base_module.store.add_journal(
                        {
                            "application_id": application_id,
                            "kind": "create",
                            "payload": payload,
                            "status": "rejected",
                            "message": f"缺少必填字段：{'、'.join(missing)}",
                        }
                    )
                    return None, missing

                code = str(payload.get("评估编号") or "").strip()
                duplicate = next(
                    (
                        row
                        for row in base_module.store.rows(self.MODULE)
                        if str(row.get("评估编号") or "").strip() == code
                    ),
                    None,
                )
                if duplicate is not None:
                    message = (
                        f"评估编号 {code} 已存在（记录 id={duplicate.get('id')}，"
                        f"当前状态「{duplicate.get('status')}」），不能重复登记；"
                        "请按原评估编号办理确认，或用风险历史迁移回执接续查阅。"
                    )
                    raise BusinessReject(message)

                entry, _ = self._create_entry(payload)
                base_module.store.add_journal(
                    {
                        "application_id": application_id,
                        "kind": "create",
                        "target_id": entry["id"],
                        "risk_code": code,
                        "payload": payload,
                        "status": "committed",
                        "message": f"{self.ENTITY}已登记",
                    }
                )
                return entry, []
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                base_module.store.record_failed_application(
                    application_id=application_id,
                    kind="create",
                    payload=payload,
                    message=f"写入冲突，申请未生效：{exc}",
                )
                raise RetryableWriteError(
                    "迁移切换期间数据库写入冲突，本次风险登记未生效；"
                    "请稍后按相同评估编号再次登记，已成功的写入不会丢失。"
                ) from exc
            raise

    def run_action(
        self, entry_id: int, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        application_id = new_application_id()
        current_application_id.set(application_id)
        before: dict[str, Any] | None = None
        code: str | None = None
        try:
            with base_module.store.edit(self.MODULE):
                before = base_module.store.find(self.MODULE, entry_id)
                code = str(before.get("评估编号") or "") if before else None
                entry, message = self._run_action(entry_id, action)
                if entry is not None:
                    base_module.store.add_journal(
                        {
                            "application_id": application_id,
                            "kind": "action",
                            "target_id": entry_id,
                            "risk_code": code,
                            "action": action,
                            "payload": {"entry_id": entry_id, "action": action},
                            "status": "committed",
                            "message": message,
                        }
                    )
                else:
                    base_module.store.add_journal(
                        {
                            "application_id": application_id,
                            "kind": "action",
                            "target_id": entry_id,
                            "risk_code": code,
                            "action": action,
                            "payload": {"entry_id": entry_id, "action": action},
                            "status": "rejected",
                            "message": message,
                        }
                    )
                return entry, message
        except sqlite3.OperationalError as exc:
            if _is_lock_error(exc):
                if code is None and entry_id is not None:
                    # 锁可能在进入事务时就触发，这里用只读连接尽力补全旧编号。
                    try:
                        prefetched = base_module.store.find(self.MODULE, entry_id)
                        code = str(prefetched.get("评估编号") or "") if prefetched else None
                    except sqlite3.Error:
                        code = None
                base_module.store.record_failed_application(
                    application_id=application_id,
                    kind="action",
                    payload={"entry_id": entry_id, "action": action},
                    target_id=entry_id,
                    risk_code=code,
                    action=action,
                    message=f"写入冲突，申请未生效：{exc}",
                )
                raise RetryableWriteError(
                    f"迁移切换期间数据库写入冲突，「{action}」申请未生效；"
                    f"请稍后对评估 id={entry_id}（{code or '原编号'}）再次办理，"
                    "该申请已登记为可重试失败。"
                ) from exc
            raise
