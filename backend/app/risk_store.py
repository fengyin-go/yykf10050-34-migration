"""风险评估独立存储层。

历史上风险评估（risk_result）和其它模块一样，把整条 JSON 列表塞在
``modules.records`` 里。本次改造把风险评估迁移到独立的关系表
``risk_assessments``：

- ``id`` 继续沿用旧 JSON 列表里的数字主键，保证 ``/api/risk_result/{id}``
  这类既有入口不变；
- ``risk_code``（评估编号，如 RISK-0003）加 UNIQUE 约束，是业务侧的唯一标识，
  存量编号与风险等级原样保留；
- 六个中文业务字段各自成列，其余旧字段收进 ``extra_json``，保证旧字段不丢；
- ``risk_migration_receipt`` 是“风险历史迁移回执”，按旧评估编号登记
  源行摘要、目标行与状态，中断续跑和按回执恢复都以它为检查点；
- ``risk_migration_state`` 是迁移阶段单例行，切换是“阶段翻转 + 数据对账”
  的同一个事务，读路径只会看到切换前的旧 JSON 世界或切换后的新表世界；
- ``risk_write_journal`` 记录切换窗口前后每一次风险写入申请的结果，
  成功的写入与数据同事务落账，冲突失败的申请带 ``retryable`` 标记。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any

#: 风险评估在 modules 表中的模块 key。
RISK_MODULE = "risk_result"

# 迁移阶段机：
# pending      新表已建好，权威数据仍是 modules 里的旧 JSON
# backfilling  正在逐行回填（每行独立提交，可中断）
# interrupted  回填在部分完成时被中断（已有回执的行不重复）
# backfilled   快照回填完成，尚未切换
# cutting      切换事务进行中（事务外不可见该中间态）
# completed    切换完成，风险评估读写以 risk_assessments 为准
# failed       迁移出错（可修复后重新 run，按回执续跑）
PHASE_PENDING = "pending"
PHASE_BACKFILLING = "backfilling"
PHASE_INTERRUPTED = "interrupted"
PHASE_BACKFILLED = "backfilled"
PHASE_CUTTING = "cutting"
PHASE_COMPLETED = "completed"
PHASE_FAILED = "failed"

#: 报告风险汇总里历史评估编号的写法，例如「历史评估 RISK-0003 结论……」。
RISK_CODE_PATTERN = re.compile(r"RISK-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")

#: 风险评估六个 LIST_FIELDS 中文名 -> 关系表列名。
RISK_FIELD_COLUMNS: list[tuple[str, str]] = [
    ("评估编号", "risk_code"),
    ("条款编号", "clause_code"),
    ("风险等级", "risk_level"),
    ("置信度值", "confidence"),
    ("负责人", "owner"),
    ("附注", "note"),
]
RISK_CN_FIELDS = [cn for cn, _ in RISK_FIELD_COLUMNS]

#: 状态机顺序与 RiskResultService.STATUS_ORDER 保持一致。
RISK_STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS risk_assessments (
        id            INTEGER PRIMARY KEY,
        risk_code     TEXT NOT NULL UNIQUE,
        clause_code   TEXT,
        risk_level    TEXT,
        confidence    TEXT,
        owner         TEXT,
        note          TEXT,
        status        TEXT NOT NULL,
        pending       INTEGER NOT NULL DEFAULT 1,
        abnormal      INTEGER NOT NULL DEFAULT 0,
        extra_json    TEXT NOT NULL DEFAULT '{}',
        origin        TEXT NOT NULL DEFAULT 'new',
        legacy_id     INTEGER,
        receipt_no    TEXT,
        version       INTEGER NOT NULL DEFAULT 1,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_risk_assessments_status ON risk_assessments(status)",
    """
    CREATE TABLE IF NOT EXISTS risk_migration_receipt (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        receipt_no       TEXT NOT NULL UNIQUE,
        batch_id         TEXT NOT NULL,
        risk_code        TEXT NOT NULL UNIQUE,
        legacy_id        INTEGER,
        target_id        INTEGER,
        source_status    TEXT,
        source_risk_level TEXT,
        source_digest    TEXT,
        source_row_json  TEXT NOT NULL,
        phase            TEXT NOT NULL DEFAULT 'backfilled',
        created_at       TEXT NOT NULL,
        migrated_at      TEXT NOT NULL,
        recovered_at     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS risk_migration_state (
        id            INTEGER PRIMARY KEY CHECK (id = 1),
        phase         TEXT NOT NULL DEFAULT 'pending',
        batch_id      TEXT,
        total         INTEGER NOT NULL DEFAULT 0,
        backfilled    INTEGER NOT NULL DEFAULT 0,
        fault_after   INTEGER,
        cutover_at    TEXT,
        completed_at  TEXT,
        source_digest TEXT,
        last_error   TEXT,
        updated_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS risk_write_journal (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        application_id  TEXT NOT NULL UNIQUE,
        kind            TEXT NOT NULL,
        target_id       INTEGER,
        risk_code       TEXT,
        action          TEXT,
        payload_json    TEXT NOT NULL,
        status          TEXT NOT NULL,
        retryable       INTEGER NOT NULL DEFAULT 0,
        message         TEXT,
        created_at      TEXT NOT NULL
    )
    """,
]


class RiskMigrationError(RuntimeError):
    """迁移或按回执恢复无法继续时抛出（消息可直接给办理人看）。"""


class MigrationInterrupted(RuntimeError):
    """回填按注入的故障点中断，用于验收“部分回填后重启续跑”。"""


class RetryableWriteError(RuntimeError):
    """切换/锁冲突导致本次写入未生效；调用方应按原编号再次办理。"""


def now_iso() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def new_application_id() -> str:
    import uuid

    return f"RW-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"


def extract_risk_codes(text: Any) -> list[str]:
    """从报告风险汇总原文中按出现顺序提取旧评估编号（去重）。"""
    if text is None:
        return []
    seen: set[str] = set()
    codes: list[str] = []
    for match in RISK_CODE_PATTERN.finditer(str(text)):
        code = match.group(0)
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def create_risk_tables(db: sqlite3.Connection) -> None:
    for statement in DDL_STATEMENTS:
        db.execute(statement)
    db.execute(
        "INSERT OR IGNORE INTO risk_migration_state (id, phase, updated_at) "
        "VALUES (1, ?, ?)",
        (PHASE_PENDING, now_iso()),
    )


def risk_row_to_dict(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    """把 risk_assessments 行还原成与旧 JSON 列表元素同构的 API 记录。"""
    if row is None:
        return None
    get = row.__getitem__
    extra_raw = get("extra_json") if "extra_json" in row.keys() else "{}"
    try:
        extra = json.loads(extra_raw or "{}")
    except (TypeError, json.JSONDecodeError):
        extra = {}
    record: dict[str, Any] = {
        "id": get("id"),
        "评估编号": get("risk_code") or "",
        "条款编号": get("clause_code") or "",
        "风险等级": get("risk_level") or "",
        "置信度值": get("confidence") if get("confidence") is not None else "",
        "负责人": get("owner") or "",
        "附注": get("note") or "",
        "status": get("status"),
        "pending": bool(get("pending")),
        "abnormal": bool(get("abnormal")),
    }
    # 旧字段（含历史自定义列）原样带回；规范列优先，避免脏 extra 覆盖。
    for key, value in extra.items():
        record.setdefault(key, value)
    return record


def risk_dict_to_columns(record: dict[str, Any]) -> dict[str, Any]:
    """把 API 形态记录拆成 risk_assessments 列值；未知字段收进 extra_json。"""
    columns: dict[str, Any] = {}
    for cn_field, column in RISK_FIELD_COLUMNS:
        value = record.get(cn_field, "")
        columns[column] = "" if value is None else str(value)
    known = set(RISK_CN_FIELDS) | {"id", "status", "pending", "abnormal"}
    extra = {
        key: value
        for key, value in record.items()
        if key not in known and not str(key).startswith("_")
    }
    columns["extra_json"] = json.dumps(extra, ensure_ascii=False, sort_keys=True)
    columns["status"] = str(record.get("status") or RISK_STATUS_ORDER[0])
    columns["pending"] = 1 if record.get("pending") else 0
    columns["abnormal"] = 1 if record.get("abnormal") else 0
    return columns


def canonical_row_digest(record: dict[str, Any]) -> str:
    import hashlib

    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
