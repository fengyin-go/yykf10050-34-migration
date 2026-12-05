"""合同审查台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health

风险评估迁移与部署流程见 backend/entrypoint.sh 与 README「风险评估独立存储
与迁移」一节。
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.routers import ROUTERS
from app.risk_store import RetryableWriteError
from app.services.base import BusinessReject
from app.store import store

app = FastAPI(title="合同审查台", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(BusinessReject)
async def business_reject_handler(_request: Request, exc: BusinessReject) -> JSONResponse:
    """业务规则拒绝沿用工作台契约：HTTP 200 + ok:false + 可读原因。"""
    return JSONResponse(status_code=200, content={"ok": False, "message": str(exc), "entry": None})


@app.exception_handler(RetryableWriteError)
async def retryable_write_handler(_request: Request, exc: RetryableWriteError) -> JSONResponse:
    """切换/锁冲突导致申请未生效：明确告知可重试，台账里留有 failed_retryable。"""
    return JSONResponse(
        status_code=409,
        content={
            "ok": False,
            "code": "WRITE_CONFLICT",
            "retryable": True,
            "message": str(exc),
            "entry": None,
        },
    )


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪、迁移阶段可见。"""
    return {
        "ok": True,
        "app": settings.app_name,
        "modules": len(store.module_names()),
        "risk_migration": store.phase(),
    }


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
