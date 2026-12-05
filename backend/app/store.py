"""Durable module records; a write transaction holds its snapshot through validation.

除 ``risk_result``（风险评估）外，所有模块仍以 ``modules`` 表中每行一段
JSON 列表保存。风险评估在迁移切换完成后改由 ``risk_assessments`` 独立表承载，
切换前继续走旧 JSON 路径——阶段判定在每个事务/读取时实时进行，因此迁移进程
提交 ``completed`` 的瞬间，在线服务即可切到新表，且不会出现半新半旧的读。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from app.risk_store import (
    PHASE_COMPLETED,
    PHASE_PENDING,
    RISK_MODULE,
    create_risk_tables,
    now_iso,
    risk_dict_to_columns,
    risk_row_to_dict,
)
from app.seed import SEED_ROWS


@dataclass
class TxState:
    """一次 ``store.edit`` 事务的上下文：连接、模块、工作记录与待落账申请。"""

    db: sqlite3.Connection
    module: str
    records: list[dict[str, Any]]
    backend: str  # "json"（旧 modules JSON）或 "risk_sql"（独立关系表）
    journal: list[dict[str, Any]] = field(default_factory=list)


class Store:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(
            path if path is not None else os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout = float(os.environ.get("WORKBENCH_SQLITE_TIMEOUT", "10"))
        self.active: ContextVar[TxState | None] = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            create_risk_tables(db)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------------ 阶段
    def phase(self, db: sqlite3.Connection | None = None) -> str:
        """读取风险迁移当前阶段；表缺失等异常情况按 pending（旧路径）处理。"""
        if db is not None:
            row = db.execute(
                "SELECT phase FROM risk_migration_state WHERE id=1"
            ).fetchone()
            return row[0] if row else PHASE_PENDING
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT phase FROM risk_migration_state WHERE id=1"
            ).fetchone()
            return row[0] if row else PHASE_PENDING

    def risk_sql_active(self, db: sqlite3.Connection | None = None) -> bool:
        return self.phase(db) == PHASE_COMPLETED

    # ------------------------------------------------------------ JSON 模块
    @staticmethod
    def read(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def read_risk_rows(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM risk_assessments ORDER BY id"
        ).fetchall()
        return [risk_row_to_dict(row) for row in rows if row is not None]

    @contextmanager
    def edit(self, module: str):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            use_risk_sql = module == RISK_MODULE and self.risk_sql_active(db)
            if use_risk_sql:
                records = self.read_risk_rows(db)
                backend = "risk_sql"
            else:
                records = self.read(db, module)
                backend = "json"
            tx = TxState(db=db, module=module, records=records, backend=backend)
            token = self.active.set(tx)
            try:
                yield tx
                self._flush_journal(db, tx.journal)
                if backend == "risk_sql":
                    self._sync_risk_records(db, records)
                else:
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), module),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def _sync_risk_records(db: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
        """把工作记录全集按 id upsert 回独立表（服务层只新增/改状态，不删除）。"""
        timestamp = now_iso()
        for record in records:
            rid = int(record["id"])
            cols = risk_dict_to_columns(record)
            existing = db.execute(
                "SELECT id, origin FROM risk_assessments WHERE id=?", (rid,)
            ).fetchone()
            if existing is None:
                db.execute(
                    """
                    INSERT INTO risk_assessments (
                        id, risk_code, clause_code, risk_level, confidence, owner, note,
                        status, pending, abnormal, extra_json, origin, legacy_id,
                        created_at, updated_at
                    ) VALUES (
                        :id, :risk_code, :clause_code, :risk_level, :confidence, :owner, :note,
                        :status, :pending, :abnormal, :extra_json, 'new', :legacy_id,
                        :created_at, :updated_at
                    )
                    """,
                    {
                        **cols,
                        "id": rid,
                        "legacy_id": record.get("legacy_id") or rid,
                        "created_at": timestamp,
                        "updated_at": timestamp,
                    },
                )
            else:
                db.execute(
                    """
                    UPDATE risk_assessments SET
                        risk_code=:risk_code, clause_code=:clause_code,
                        risk_level=:risk_level, confidence=:confidence,
                        owner=:owner, note=:note, status=:status,
                        pending=:pending, abnormal=:abnormal, extra_json=:extra_json,
                        updated_at=:updated_at
                    WHERE id=:id
                    """,
                    {**cols, "id": rid, "updated_at": timestamp},
                )

    @staticmethod
    def _flush_journal(db: sqlite3.Connection, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            db.execute(
                """
                INSERT INTO risk_write_journal (
                    application_id, kind, target_id, risk_code, action,
                    payload_json, status, retryable, message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry["application_id"],
                    entry["kind"],
                    entry.get("target_id"),
                    entry.get("risk_code"),
                    entry.get("action"),
                    json.dumps(entry.get("payload") or {}, ensure_ascii=False),
                    entry["status"],
                    1 if entry.get("retryable") else 0,
                    entry.get("message"),
                    entry.get("created_at") or now_iso(),
                ),
            )

    def add_journal(self, entry: dict[str, Any]) -> None:
        """在当前 edit 事务内登记一条写入申请（与数据同事务提交）。"""
        tx = self.active.get()
        if tx is not None and tx.module == RISK_MODULE:
            entry.setdefault("created_at", now_iso())
            tx.journal.append(entry)

    def record_failed_application(
        self,
        *,
        application_id: str,
        kind: str,
        payload: dict[str, Any],
        message: str,
        target_id: int | None = None,
        risk_code: str | None = None,
        action: str | None = None,
        retryable: bool = True,
    ) -> None:
        """事务外单独落一条失败申请台账，供办理人判断是否需要再次办理。"""
        try:
            # 台账写入用独立的较长忙等，避免切换窗口里被持锁事务挡住而丢记录。
            conn = sqlite3.connect(self.path, timeout=10)
            conn.row_factory = sqlite3.Row
            with closing(conn), conn:
                conn.execute(
                    """
                    INSERT INTO risk_write_journal (
                        application_id, kind, target_id, risk_code, action,
                        payload_json, status, retryable, message, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'failed_retryable', ?, ?, ?)
                    ON CONFLICT(application_id) DO UPDATE SET
                        status='failed_retryable', retryable=excluded.retryable,
                        message=excluded.message
                    """,
                    (
                        application_id,
                        kind,
                        target_id,
                        risk_code,
                        action,
                        json.dumps(payload or {}, ensure_ascii=False),
                        1 if retryable else 0,
                        message,
                        now_iso(),
                    ),
                )
        except sqlite3.Error:
            # 台账本身失败不应掩盖原始写入冲突；调用方仍会收到可重试错误。
            pass

    def list_applications(
        self, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            if status:
                rows = db.execute(
                    "SELECT * FROM risk_write_journal WHERE status=? "
                    "ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM risk_write_journal ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(row) for row in rows]

    def risk_by_code(self, risk_code: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM risk_assessments WHERE risk_code=?", (risk_code,)
            ).fetchone()
        return risk_row_to_dict(row)

    def module_names(self) -> list[str]:
        return sorted(SEED_ROWS)

    def rows(self, module: str) -> list[dict[str, Any]]:
        active = self.active.get()
        if active is not None:
            if module == active.module:
                return active.records
            return self.read(active.db, module)
        if module == RISK_MODULE and self.risk_sql_active():
            with closing(self.connect()) as db:
                return self.read_risk_rows(db)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self) -> dict[str, Any]:
        modules: list[dict[str, Any]] = []
        for key in self.module_names():
            rows = self.rows(key)
            modules.append(
                dict(
                    name=key,
                    created=len(rows),
                    pending=sum(bool(r.get("pending")) for r in rows),
                    abnormal=sum(bool(r.get("abnormal")) for r in rows),
                )
            )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
