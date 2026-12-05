"""风险历史迁移、回执接续与报告风险编号追溯接口。

这些接口把“旧报告风险汇总里的文字编号 -> 迁移回执 -> 独立评估记录”
这条链路暴露给工作台和部署验收：

- ``GET  /api/risk-migration/status``          迁移阶段与计数
- ``GET  /api/risk-migration/receipts``        回执清单（可按编号过滤）
- ``GET  /api/risk-migration/receipts/{code}`` 单条回执 + 当前评估
- ``POST /api/risk-migration/recover``         按旧编号凭回执恢复办理
- ``GET  /api/risk-migration/applications``   写入申请台账（含可重试失败）
- ``GET  /api/risk_result/by-code/{code}``     按业务评估编号查独立记录
- ``GET  /api/report/{report_id}/risk-links``  解析报告汇总原文中的 RISK 编号
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.migration import MigrationRunner
from app.risk_store import MigrationInterrupted, RiskMigrationError, extract_risk_codes
from app.services import service_for
from app.store import store

router = APIRouter(prefix="/api", tags=["风险迁移"])


class RecoverPayload(BaseModel):
    risk_code: str


class MigrateRunPayload(BaseModel):
    fail_after: int | None = None
    row_delay: float = 0.0


def _runner() -> MigrationRunner:
    # 在线服务与全局 Store 使用同一个数据库路径（WORKBENCH_DB）。
    return MigrationRunner(store.path)


@router.post("/risk-migration/run")
def run_migration(payload: MigrateRunPayload | None = None) -> dict[str, Any]:
    """通过接口触发幂等迁移（等价于 ``python -m app.migrate run``）。

    断点续跑、故障注入参数与 CLI 一致；迁移与在线写入的并发安全由
    阶段机和 SQLite 写锁保证（详见 app/migration.py）。
    """
    body = payload or MigrateRunPayload()
    try:
        state = _runner().run(fail_after=body.fail_after, row_delay=body.row_delay)
    except MigrationInterrupted as exc:
        return JSONResponse(
            status_code=200,
            content={"ok": False, "interrupted": True, "message": str(exc),
                     "state": _runner().status()},
        )
    return {"ok": True, "message": "风险评估迁移完成", "state": state}


def _receipt_summary(receipt: dict[str, Any] | None) -> dict[str, Any] | None:
    if not receipt:
        return None
    return {
        "receipt_no": receipt.get("receipt_no"),
        "risk_code": receipt.get("risk_code"),
        "legacy_id": receipt.get("legacy_id"),
        "target_id": receipt.get("target_id"),
        "source_status": receipt.get("source_status"),
        "source_risk_level": receipt.get("source_risk_level"),
        "phase": receipt.get("phase"),
        "migrated_at": receipt.get("migrated_at"),
        "recovered_at": receipt.get("recovered_at"),
    }


@router.get("/risk-migration/status")
def migration_status() -> dict[str, Any]:
    return _runner().status()


@router.get("/risk-migration/receipts")
def list_receipts(risk_code: str | None = Query(default=None, alias="code")) -> dict[str, Any]:
    receipts = _runner().list_receipts(risk_code)
    return {"items": [_receipt_summary(item) for item in receipts], "total": len(receipts)}


@router.get("/risk-migration/receipts/{risk_code}")
def receipt_detail(risk_code: str) -> dict[str, Any]:
    receipt = _runner().get_receipt(risk_code)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"没有编号 {risk_code} 的迁移回执")
    entry = store.risk_by_code(risk_code)
    return {
        "receipt": _receipt_summary(receipt),
        "receipt_full": receipt,
        "entry": entry,
        "resolvable": entry is not None,
        "recovery_available": entry is None,
    }


@router.post("/risk-migration/recover")
def recover_by_receipt(payload: RecoverPayload) -> dict[str, Any]:
    try:
        result = _runner().recover(payload.risk_code)
    except RiskMigrationError as exc:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "code": "RECOVERY_IMPOSSIBLE", "message": str(exc)},
        )
    return {"ok": True, "message": result["message"], "entry": result["entry"],
            "application_id": None, "retryable": False,
            "receipt_no": result["receipt_no"], "action": result["action"]}


@router.get("/risk-migration/applications")
def list_applications(
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    items = store.list_applications(status=status, limit=limit)
    return {"items": items, "total": len(items)}


@router.get("/risk_result/by-code/{risk_code}")
def get_risk_by_code(risk_code: str) -> dict[str, Any]:
    entry = store.risk_by_code(risk_code)
    if entry is not None:
        return {"found": True, "risk_code": risk_code, "entry": entry}
    receipt = _runner().get_receipt(risk_code)
    if receipt is not None:
        return JSONResponse(
            status_code=404,
            content={
                "ok": False,
                "code": "RISK_NOT_FOUND",
                "risk_code": risk_code,
                "message": f"独立评估表中暂未查到 {risk_code}，但迁移回执 {receipt['receipt_no']} 存在，可凭回执恢复办理。",
                "receipt": _receipt_summary(receipt),
                "recovery_available": True,
            },
        )
    raise HTTPException(
        status_code=404,
        detail=f"未找到评估编号 {risk_code}，且无风险历史迁移回执",
    )


@router.get("/report/{report_id}/risk-links")
def report_risk_links(report_id: int) -> dict[str, Any]:
    report_service = service_for("report")
    report = report_service.get_entry(report_id) if report_service else None
    if report is None:
        raise HTTPException(status_code=404, detail=f"审核报告 {report_id} 不存在或已归档")
    summary = str(report.get("风险汇总") or "")
    codes = extract_risk_codes(summary)
    links: list[dict[str, Any]] = []
    for code in codes:
        entry = store.risk_by_code(code)
        receipt = _runner().get_receipt(code)
        links.append(
            {
                "risk_code": code,
                "found": entry is not None,
                "entry": entry,
                "receipt": _receipt_summary(receipt),
                "resolvable": entry is not None,
                "recovery_available": entry is None and receipt is not None,
            }
        )
    return {
        "report_id": report_id,
        "报告编号": report.get("报告编号"),
        "summary_original": summary,
        "codes": codes,
        "links": links,
        "all_resolvable": all(link["found"] for link in links),
    }
