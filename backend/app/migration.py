"""风险评估 JSON 列表 -> 独立关系记录的迁移引擎。

设计要点见 ``app/risk_store.py``。本模块同时被部署入口（``python -m app.migrate``）
和在线迁移/恢复接口调用，因此所有函数都接受显式数据库路径，便于验收脚本构造
“旧库”和注入中断。

典型生命周期：

1. 旧版环境把风险评估保存在 ``modules`` 表 ``risk_result`` 的 JSON 列表里，
   审核报告的 ``风险汇总`` 原文中以 ``RISK-0003`` 这样的文字引用旧评估号；
2. ``run`` 先逐行回填 ``risk_assessments`` 并写 ``risk_migration_receipt``，
   每行独立提交——``--fail-after`` 或进程被杀只留下已提交的部分；
3. 续跑时按 ``risk_code`` 跳过已有回执的行，绝不重复三条存量；
4. ``cutover`` 在一个 ``BEGIN IMMEDIATE`` 事务里重读最新旧 JSON（包含回填
   期间人工确认、新登记等已成功写入），对账 upsert 后把阶段翻成 completed；
5. 切换后若某条评估在新表查不到，``recover`` 按回执保存的源行快照恢复，
   已确认状态原样带回，不会退回草稿。
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from app.risk_store import (
    PHASE_BACKFILLING,
    PHASE_BACKFILLED,
    PHASE_COMPLETED,
    PHASE_CUTTING,
    PHASE_FAILED,
    PHASE_INTERRUPTED,
    PHASE_PENDING,
    RISK_MODULE,
    MigrationInterrupted,
    RiskMigrationError,
    canonical_row_digest,
    create_risk_tables,
    extract_risk_codes,
    now_iso,
    risk_dict_to_columns,
    risk_row_to_dict,
)


def _compact_batch_id() -> str:
    return "BATCH-" + time.strftime("%Y%m%d%H%M%S")


class MigrationRunner:
    def __init__(self, db_path: str | os.PathLike[str] | None = None):
        if db_path is None:
            db_path = os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3")
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout = float(os.environ.get("WORKBENCH_SQLITE_TIMEOUT", "10"))
        self.receipt_path = Path(
            os.environ.get(
                "RISK_RECEIPT_PATH",
                str(self.path.parent / (self.path.name + ".risk-receipt.json")),
            )
        )

    # ------------------------------------------------------------ 连接/状态
    def connect(self) -> sqlite3.Connection:
        # isolation_level=None：由迁移引擎自己管理 BEGIN/COMMIT，方便逐行检查点。
        conn = sqlite3.connect(self.path, timeout=self.busy_timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout * 1000)}")
        return conn

    def ensure_schema(self, db: sqlite3.Connection) -> None:
        create_risk_tables(db)

    def legacy_risk_rows(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (RISK_MODULE,)
        ).fetchone()
        if row is None:
            return []
        data = json.loads(row[0])
        return list(data or [])

    def legacy_report_rows(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name='report'"
        ).fetchone()
        return list(json.loads(row[0]) or []) if row else []

    def state(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            row = db.execute(
                "SELECT * FROM risk_migration_state WHERE id=1"
            ).fetchone()
            counts = self._counts(db)
        return self._state_dict(row, counts)

    @staticmethod
    def _counts(db: sqlite3.Connection) -> dict[str, int]:
        assessments = db.execute("SELECT COUNT(*) c FROM risk_assessments").fetchone()["c"]
        receipts = db.execute("SELECT COUNT(*) c FROM risk_migration_receipt").fetchone()["c"]
        codes = db.execute(
            "SELECT COUNT(DISTINCT risk_code) c FROM risk_assessments"
        ).fetchone()["c"]
        return {"assessments": assessments, "receipts": receipts, "distinct_codes": codes}

    @staticmethod
    def _state_dict(row: sqlite3.Row | None, counts: dict[str, int]) -> dict[str, Any]:
        if row is None:
            return {"phase": PHASE_PENDING, **counts}
        return {
            "phase": row["phase"],
            "batch_id": row["batch_id"],
            "total": row["total"],
            "backfilled": row["backfilled"],
            "fault_after": row["fault_after"],
            "cutover_at": row["cutover_at"],
            "completed_at": row["completed_at"],
            "last_error": row["last_error"],
            "updated_at": row["updated_at"],
            **counts,
        }

    def _update_state(self, db: sqlite3.Connection, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = now_iso()
        assignments = ", ".join(f"{key}=?" for key in fields)
        values = list(fields.values()) + [1]
        db.execute(
            f"UPDATE risk_migration_state SET {assignments} WHERE id=?", values
        )

    # ------------------------------------------------------------ 单行回填
    def _upsert_assessment(self, db: sqlite3.Connection, row: dict[str, Any]) -> int:
        """把一条旧 JSON 评估行写入独立表，返回目标行 id。"""
        columns = risk_dict_to_columns(row)
        rid = int(row["id"])
        timestamp = now_iso()
        existing = db.execute(
            "SELECT id FROM risk_assessments WHERE id=?", (rid,)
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
                    :status, :pending, :abnormal, :extra_json, 'legacy_backfill', :legacy_id,
                    :created_at, :updated_at
                )
                """,
                {
                    **columns,
                    "id": rid,
                    "legacy_id": rid,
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
                    origin='legacy_backfill', updated_at=:updated_at
                WHERE id=:id
                """,
                {**columns, "id": rid, "updated_at": timestamp},
            )
        return rid

    def _write_receipt(
        self,
        db: sqlite3.Connection,
        row: dict[str, Any],
        target_id: int,
        batch_id: str,
        *,
        phase: str = "backfilled",
    ) -> str:
        code = str(row.get("评估编号") or "").strip()
        if not code:
            raise RiskMigrationError(f"旧评估行缺少评估编号，无法迁移：{row!r}")
        receipt_no = f"RCPT-{code}"
        timestamp = now_iso()
        digest = canonical_row_digest(row)
        db.execute(
            """
            INSERT INTO risk_migration_receipt (
                receipt_no, batch_id, risk_code, legacy_id, target_id,
                source_status, source_risk_level, source_digest, source_row_json,
                phase, created_at, migrated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(risk_code) DO UPDATE SET
                receipt_no=excluded.receipt_no,
                batch_id=excluded.batch_id,
                legacy_id=excluded.legacy_id,
                target_id=excluded.target_id,
                source_status=excluded.source_status,
                source_risk_level=excluded.source_risk_level,
                source_digest=excluded.source_digest,
                source_row_json=excluded.source_row_json,
                migrated_at=excluded.migrated_at
            """,
            (
                receipt_no,
                batch_id,
                code,
                int(row["id"]),
                target_id,
                str(row.get("status") or ""),
                str(row.get("风险等级") or ""),
                digest,
                json.dumps(row, ensure_ascii=False),
                phase,
                timestamp,
                timestamp,
            ),
        )
        return receipt_no

    def _receipt_exists(self, db: sqlite3.Connection, code: str) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM risk_migration_receipt WHERE risk_code=?", (code,)
            ).fetchone()
            is not None
        )

    # ------------------------------------------------------------ 对外主流程
    def run(
        self,
        *,
        fail_after: int | None = None,
        row_delay: float = 0.0,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """完整迁移：逐行回填（可中断/续跑）-> 切换对账 -> 导出回执文件。"""
        batch_id = batch_id or _compact_batch_id()
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            current = self.state()["phase"]
            if current == PHASE_COMPLETED:
                # 已完成时重复执行是安全空操作；需要重新对账请用 switch/verify。
                return self.status()
            db.execute("BEGIN IMMEDIATE")
            self._update_state(
                db,
                phase=PHASE_BACKFILLING,
                batch_id=batch_id,
                fault_after=fail_after,
                last_error=None,
            )
            db.commit()

            rows = self.legacy_risk_rows(db)
            db.execute("BEGIN IMMEDIATE")
            self._update_state(db, total=len(rows))
            db.commit()

            newly = 0
            skipped = 0
            for row in rows:
                code = str(row.get("评估编号") or "").strip()
                if code and self._receipt_exists(db, code):
                    skipped += 1
                    continue
                db.execute("BEGIN IMMEDIATE")
                try:
                    target_id = self._upsert_assessment(db, row)
                    self._write_receipt(db, row, target_id, batch_id)
                    backfilled = db.execute(
                        "SELECT COUNT(*) c FROM risk_migration_receipt"
                    ).fetchone()["c"]
                    self._update_state(db, backfilled=backfilled)
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                newly += 1
                if row_delay:
                    time.sleep(row_delay)
                if fail_after is not None and newly >= fail_after:
                    db.execute("BEGIN IMMEDIATE")
                    self._update_state(
                        db,
                        phase=PHASE_INTERRUPTED,
                        fault_after=fail_after,
                        last_error=f"按故障注入在新回填 {newly} 条后中断（已跳过 {skipped} 条已有回执）",
                    )
                    db.commit()
                    raise MigrationInterrupted(
                        f"回填在部分完成时中断：本次新提交 {newly} 条，"
                        f"累计回执 {db.execute('SELECT COUNT(*) c FROM risk_migration_receipt').fetchone()['c']} 条；"
                        "重新执行 run 可按回执续跑，不会重复存量。"
                    )

            db.execute("BEGIN IMMEDIATE")
            self._update_state(
                db,
                phase=PHASE_BACKFILLED,
                backfilled=db.execute(
                    "SELECT COUNT(*) c FROM risk_migration_receipt"
                ).fetchone()["c"],
                last_error=None,
            )
            db.commit()

        return self.cutover(batch_id=batch_id)

    def backfill(
        self,
        *,
        fail_after: int | None = None,
        row_delay: float = 0.0,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """只做逐行回填并停在 backfilled（供分阶段部署/演练使用）。"""
        batch_id = batch_id or _compact_batch_id()
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            self._update_state(db, phase=PHASE_BACKFILLING, batch_id=batch_id,
                               fault_after=fail_after, last_error=None)
            db.commit()
            rows = self.legacy_risk_rows(db)
            db.execute("BEGIN IMMEDIATE")
            self._update_state(db, total=len(rows))
            db.commit()
            newly = 0
            for row in rows:
                code = str(row.get("评估编号") or "").strip()
                if code and self._receipt_exists(db, code):
                    continue
                db.execute("BEGIN IMMEDIATE")
                target_id = self._upsert_assessment(db, row)
                self._write_receipt(db, row, target_id, batch_id)
                self._update_state(
                    db,
                    backfilled=db.execute(
                        "SELECT COUNT(*) c FROM risk_migration_receipt"
                    ).fetchone()["c"],
                )
                db.commit()
                newly += 1
                if row_delay:
                    time.sleep(row_delay)
                if fail_after is not None and newly >= fail_after:
                    db.execute("BEGIN IMMEDIATE")
                    self._update_state(
                        db, phase=PHASE_INTERRUPTED, fault_after=fail_after,
                        last_error=f"backfill 按故障注入在 {newly} 条后中断",
                    )
                    db.commit()
                    raise MigrationInterrupted(
                        f"回填中断：本次新提交 {newly} 条，可重新执行 backfill/run 续跑。"
                    )
            db.execute("BEGIN IMMEDIATE")
            self._update_state(db, phase=PHASE_BACKFILLED,
                               backfilled=db.execute(
                                   "SELECT COUNT(*) c FROM risk_migration_receipt"
                               ).fetchone()["c"])
            db.commit()
        return self.status()

    def cutover(self, *, batch_id: str | None = None) -> dict[str, Any]:
        """切换对账：单事务重读最新旧 JSON，对账全部评估与回执，翻转阶段。"""
        batch_id = batch_id or _compact_batch_id()
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                self._update_state(db, phase=PHASE_CUTTING, batch_id=batch_id)
                # 持写锁后重读：任何在途旧路径写入都已先于本事务提交，不会漏。
                rows = self.legacy_risk_rows(db)
                for row in rows:
                    code = str(row.get("评估编号") or "").strip()
                    if not code:
                        continue
                    target_id = self._upsert_assessment(db, row)
                    self._write_receipt(db, row, target_id, batch_id)
                timestamp = now_iso()
                self._update_state(
                    db,
                    phase=PHASE_COMPLETED,
                    total=len(rows),
                    backfilled=len(rows),
                    cutover_at=timestamp,
                    completed_at=timestamp,
                    last_error=None,
                    fault_after=None,
                )
                db.commit()
            except Exception as exc:
                db.rollback()
                db.execute("BEGIN IMMEDIATE")
                self._update_state(db, phase=PHASE_FAILED, last_error=str(exc)[:500])
                db.commit()
                raise

        receipt_file = self.export_receipt_file()
        result = self.status()
        result["receipt_file"] = str(receipt_file)
        return result

    # ------------------------------------------------------------ 回执查询
    def list_receipts(self, risk_code: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            if risk_code:
                rows = db.execute(
                    "SELECT * FROM risk_migration_receipt WHERE risk_code=?",
                    (risk_code,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM risk_migration_receipt ORDER BY id"
                ).fetchall()
        return [self._receipt_dict(row) for row in rows]

    def get_receipt(self, risk_code: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM risk_migration_receipt WHERE risk_code=?",
                (risk_code,),
            ).fetchone()
        return self._receipt_dict(row) if row else None

    @staticmethod
    def _receipt_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            data["source_row"] = json.loads(data.pop("source_row_json") or "{}")
        except json.JSONDecodeError:
            data["source_row"] = {}
            data.pop("source_row_json", None)
        return data

    def status(self) -> dict[str, Any]:
        return self.state()

    # ------------------------------------------------------------ 按回执恢复
    def recover(self, risk_code: str) -> dict[str, Any]:
        """按旧评估编号 + 迁移回执恢复新表中缺失/异常的评估。

        若目标行已存在，只补齐缺失列且绝不把状态回退（已确认不会变回草稿）；
        若目标行缺失，则用回执保存的源行快照整行恢复，状态/等级沿用迁移时
        的实际值。
        """
        code = str(risk_code or "").strip()
        if not code:
            raise RiskMigrationError("恢复必须提供明确的旧评估编号，例如 RISK-0003")
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            receipt_row = db.execute(
                "SELECT * FROM risk_migration_receipt WHERE risk_code=?", (code,)
            ).fetchone()
            if receipt_row is None:
                # 回执缺失时，允许直接从仍保留的旧 JSON 源里补登回执再恢复。
                legacy = next(
                    (
                        row
                        for row in self.legacy_risk_rows(db)
                        if str(row.get("评估编号") or "").strip() == code
                    ),
                    None,
                )
                if legacy is None:
                    raise RiskMigrationError(
                        f"迁移回执与旧库源评估中都找不到编号 {code}，无法恢复；"
                        "请先确认报告汇总里的编号拼写。"
                    )
                batch_id = _compact_batch_id()
                db.execute("BEGIN IMMEDIATE")
                target_id = self._upsert_assessment(db, legacy)
                self._write_receipt(db, legacy, target_id, batch_id)
                db.commit()
                receipt_row = db.execute(
                    "SELECT * FROM risk_migration_receipt WHERE risk_code=?", (code,)
                ).fetchone()
            receipt = self._receipt_dict(receipt_row)
            source = receipt.get("source_row") or {}

            db.execute("BEGIN IMMEDIATE")
            try:
                live = db.execute(
                    "SELECT * FROM risk_assessments WHERE risk_code=? OR id=?",
                    (code, receipt.get("target_id")),
                ).fetchone()
                timestamp = now_iso()
                if live is None:
                    restore_row = dict(source)
                    restore_row["id"] = int(receipt.get("target_id") or source.get("id") or 0)
                    if not restore_row["id"]:
                        restore_row["id"] = db.execute(
                            "SELECT COALESCE(MAX(id),0)+1 next_id FROM risk_assessments"
                        ).fetchone()["next_id"]
                    target_id = self._upsert_assessment(db, restore_row)
                    origin_note = "recovered_receipt"
                    db.execute(
                        "UPDATE risk_assessments SET origin=?, updated_at=? WHERE id=?",
                        (origin_note, timestamp, target_id),
                    )
                    action_note = "missing_row_restored"
                else:
                    # 行还在：绝不覆盖状态；仅补空列，防止“查不到/字段残缺”。
                    columns = risk_dict_to_columns(source)
                    db.execute(
                        """
                        UPDATE risk_assessments SET
                            clause_code=COALESCE(NULLIF(clause_code,''), :clause_code),
                            risk_level=COALESCE(NULLIF(risk_level,''), :risk_level),
                            confidence=COALESCE(NULLIF(confidence,''), :confidence),
                            owner=COALESCE(NULLIF(owner,''), :owner),
                            note=COALESCE(NULLIF(note,''), :note),
                            updated_at=:updated_at
                        WHERE id=:id
                        """,
                        {**columns, "id": live["id"], "updated_at": timestamp},
                    )
                    target_id = live["id"]
                    action_note = "existing_row_kept_status"
                db.execute(
                    "UPDATE risk_migration_receipt SET phase='recovered', recovered_at=? "
                    "WHERE id=?",
                    (timestamp, receipt["id"]),
                )
                self._update_state(db, updated_at=timestamp)
                db.commit()
            except Exception:
                db.rollback()
                raise

            row = db.execute(
                "SELECT * FROM risk_assessments WHERE id=?", (target_id,)
            ).fetchone()
            restored = risk_row_to_dict(row)
        return {
            "ok": True,
            "risk_code": code,
            "action": action_note,
            "receipt_no": receipt["receipt_no"],
            "entry": restored,
            "message": f"已按迁移回执 {receipt['receipt_no']} 接续 {code}，"
            f"当前状态为「{restored.get('status')}」，可继续办理确认。",
        }

    # ------------------------------------------------------------ 校验/导出
    def verify(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            self.ensure_schema(db)
            legacy = self.legacy_risk_rows(db)
            legacy_codes = [str(r.get("评估编号") or "").strip() for r in legacy]
            table_rows = db.execute("SELECT * FROM risk_assessments").fetchall()
            receipt_rows = db.execute("SELECT risk_code FROM risk_migration_receipt").fetchall()
            dup_codes = [
                code
                for code in {r["risk_code"] for r in table_rows}
                if sum(1 for r in table_rows if r["risk_code"] == code) > 1
            ]
            missing_in_table = [c for c in legacy_codes if c and c not in {r["risk_code"] for r in table_rows}]
            missing_receipt = [c for c in legacy_codes if c and c not in {r["risk_code"] for r in receipt_rows}]
            bad_status = [
                r["risk_code"] for r in table_rows
                if r["status"] not in ("草稿", "待确认", "已确认", "已撤回")
            ]
            report_refs: dict[str, list[str]] = {}
            for report in self.legacy_report_rows(db):
                refs = extract_risk_codes(report.get("风险汇总"))
                if refs:
                    report_refs[str(report.get("报告编号") or report.get("id"))] = refs
        checks = {
            "legacy_risk_count": len(legacy),
            "table_count": len(table_rows),
            "receipt_count": len(receipt_rows),
            "duplicate_codes": dup_codes,
            "missing_in_table": missing_in_table,
            "missing_receipt": missing_receipt,
            "invalid_status": bad_status,
            "report_risk_refs": report_refs,
        }
        ok = (
            not dup_codes
            and not missing_in_table
            and not missing_receipt
            and not bad_status
        )
        return {"ok": ok, "phase": self.state()["phase"], "checks": checks}

    def export_receipt_file(self) -> Path:
        receipts = self.list_receipts()
        payload = {
            "receipt_type": "risk-history-migration",
            "version": 1,
            "generated_at": now_iso(),
            "source_db": str(self.path),
            "receipt_count": len(receipts),
            "receipts": [
                {
                    "receipt_no": r["receipt_no"],
                    "risk_code": r["risk_code"],
                    "legacy_id": r["legacy_id"],
                    "target_id": r["target_id"],
                    "source_status": r["source_status"],
                    "source_risk_level": r["source_risk_level"],
                    "source_digest": r["source_digest"],
                    "phase": r["phase"],
                    "migrated_at": r["migrated_at"],
                    "recovered_at": r["recovered_at"],
                }
                for r in receipts
            ],
        }
        tmp = self.receipt_path.with_suffix(self.receipt_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.receipt_path)
        return self.receipt_path
