"""风险评估 JSON 列表 -> 独立记录迁移的验收级测试。

覆盖任务书要求的关键不变量：
- 存量评估号/风险等级/状态不改，报告汇总原文与其中的 RISK 编号可解析；
- 部分回填中断后重启续跑，不重复三条存量；
- 切换事务对账切换窗口内的在途写入（人工确认、新登记）；
- 凭迁移回执恢复缺失评估，已确认状态不退回草稿；
- 切换后服务走独立表，写入有唯一标识和台账；锁冲突给出可重试失败。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from app.migration import MigrationRunner
from app.risk_store import (
    PHASE_COMPLETED,
    MigrationInterrupted,
    RetryableWriteError,
    RiskMigrationError,
    extract_risk_codes,
)
from app.services import base as base_module
from app.services.base import BusinessReject
from app.services.risk_result import RiskResultService
from app.store import Store

RISK_ROWS = [
    {
        "id": 1, "status": "草稿", "pending": True, "abnormal": False,
        "评估编号": "RISK-0001", "条款编号": "CLAU-0001", "风险等级": "低",
        "置信度值": "0.81", "负责人": "张三", "附注": "存量结论一",
    },
    {
        "id": 2, "status": "待确认", "pending": True, "abnormal": True,
        "评估编号": "RISK-0002", "条款编号": "CLAU-0002", "风险等级": "中",
        "置信度值": "0.67", "负责人": "李四", "附注": "存量结论二",
    },
    {
        "id": 3, "status": "已确认", "pending": False, "abnormal": False,
        "评估编号": "RISK-0003", "条款编号": "CLAU-0003", "风险等级": "高",
        "置信度值": "0.95", "负责人": "王五", "附注": "存量结论三：高风险已确认",
    },
]

REPORT_SUMMARY_A = (
    "审核风险汇总：本合同违约金条款风险较高，历史风险评估 RISK-0003 "
    "结论为高风险（旧结论：存量结论三），请按 RISK-0003 接续办理。"
)
REPORT_SUMMARY_B = "风险汇总（旧版文字引用）：两处条款分别见 RISK-0001 与 RISK-0003，RISK-0003 需复核。"

REPORT_ROWS = [
    {
        "id": 4, "status": "待确认", "pending": True, "abnormal": False,
        "报告编号": "REPO-ACC-001", "合同编号": "CONT-ACC-001",
        "风险汇总": REPORT_SUMMARY_A, "建议措施": "按 RISK-0003 处理",
        "负责人": "赵六", "附注": "验收报告一",
    },
    {
        "id": 5, "status": "草稿", "pending": True, "abnormal": False,
        "报告编号": "REPO-ACC-002", "合同编号": "CONT-ACC-002",
        "风险汇总": REPORT_SUMMARY_B, "建议措施": "核对 RISK-0001/RISK-0003",
        "负责人": "钱七", "附注": "验收报告二",
    },
]


def build_legacy_db(
    path: Path,
    *,
    risk_rows: list[dict] | None = None,
    report_rows: list[dict] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    db.execute(
        "INSERT INTO modules VALUES (?, ?)",
        ("risk_result", json.dumps(risk_rows if risk_rows is not None else RISK_ROWS,
                                   ensure_ascii=False)),
    )
    db.execute(
        "INSERT INTO modules VALUES (?, ?)",
        ("report", json.dumps(report_rows if report_rows is not None else REPORT_ROWS,
                               ensure_ascii=False)),
    )
    db.commit()
    db.close()
    return path


def raw_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def test_extract_risk_codes_keeps_order_and_dedupes():
    assert extract_risk_codes(REPORT_SUMMARY_A) == ["RISK-0003"]
    assert extract_risk_codes(REPORT_SUMMARY_B) == ["RISK-0001", "RISK-0003"]
    assert extract_risk_codes("没有编号") == []
    assert extract_risk_codes(None) == []
    # 编号后紧跟中文标点/句号也能正确截断。
    assert extract_risk_codes("见 RISK-0003。和 RISK-2026-001；") == ["RISK-0003", "RISK-2026-001"]


def test_full_migration_keeps_numbers_levels_and_report_text(tmp_path: Path):
    db_path = build_legacy_db(tmp_path / "old.sqlite3")
    runner = MigrationRunner(db_path)

    result = runner.run()
    assert result["phase"] == PHASE_COMPLETED
    assert result["assessments"] == 3
    assert result["receipts"] == 3

    db = raw_conn(db_path)
    rows = {r["risk_code"]: dict(r) for r in db.execute("SELECT * FROM risk_assessments")}
    assert set(rows) == {"RISK-0001", "RISK-0002", "RISK-0003"}
    # 存量编号、数字主键、风险等级、实际状态一律不改。
    assert rows["RISK-0003"]["id"] == 3
    assert rows["RISK-0003"]["risk_level"] == "高"
    assert rows["RISK-0003"]["status"] == "已确认"
    assert rows["RISK-0003"]["origin"] == "legacy_backfill"
    assert rows["RISK-0002"]["status"] == "待确认"

    receipts = {r["risk_code"]: dict(r) for r in db.execute("SELECT * FROM risk_migration_receipt")}
    assert receipts["RISK-0003"]["receipt_no"] == "RCPT-RISK-0003"
    assert receipts["RISK-0003"]["target_id"] == 3
    assert json.loads(receipts["RISK-0003"]["source_row_json"])["附注"] == "存量结论三：高风险已确认"

    # 旧报告风险汇总原文在 modules JSON 中逐字保留。
    reports = json.loads(
        db.execute("SELECT records FROM modules WHERE name='report'").fetchone()[0]
    )
    by_no = {r["报告编号"]: r for r in reports}
    assert by_no["REPO-ACC-001"]["风险汇总"] == REPORT_SUMMARY_A
    assert by_no["REPO-ACC-002"]["风险汇总"] == REPORT_SUMMARY_B
    db.close()

    # 回执文件落盘，可供部署/运维按编号接续。
    receipt_file = tmp_path / "old.sqlite3.risk-receipt.json"
    assert receipt_file.exists()
    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert {r["risk_code"] for r in payload["receipts"]} == {"RISK-0001", "RISK-0002", "RISK-0003"}

    verification = runner.verify()
    assert verification["ok"] is True
    assert verification["checks"]["report_risk_refs"]["REPO-ACC-001"] == ["RISK-0003"]


def test_partial_backfill_interrupt_then_resume_has_no_duplicates(tmp_path: Path):
    db_path = build_legacy_db(tmp_path / "resume.sqlite3")
    runner = MigrationRunner(db_path)

    with pytest.raises(MigrationInterrupted):
        runner.run(fail_after=1)

    db = raw_conn(db_path)
    assert db.execute("SELECT COUNT(*) c FROM risk_assessments").fetchone()["c"] == 1
    assert db.execute("SELECT COUNT(*) c FROM risk_migration_receipt").fetchone()["c"] == 1
    phase = db.execute("SELECT phase FROM risk_migration_state WHERE id=1").fetchone()[0]
    assert phase == "interrupted"
    # 中断期间旧报告原文与源评估依然完整可读。
    reports = json.loads(db.execute("SELECT records FROM modules WHERE name='report'").fetchone()[0])
    assert {r["报告编号"] for r in reports} == {"REPO-ACC-001", "REPO-ACC-002"}
    assert reports[0]["风险汇总"] == REPORT_SUMMARY_A
    legacy_risk = json.loads(db.execute("SELECT records FROM modules WHERE name='risk_result'").fetchone()[0])
    assert len(legacy_risk) == 3
    assert next(r for r in legacy_risk if r["评估编号"] == "RISK-0003")["风险等级"] == "高"
    db.close()

    # “重启”后续跑：已有回执的行跳过，三条存量各只有一条独立记录。
    result = runner.run()
    assert result["phase"] == PHASE_COMPLETED
    db = raw_conn(db_path)
    assert db.execute("SELECT COUNT(*) c FROM risk_assessments").fetchone()["c"] == 3
    assert db.execute("SELECT COUNT(DISTINCT risk_code) c FROM risk_assessments").fetchone()["c"] == 3
    assert db.execute("SELECT COUNT(*) c FROM risk_migration_receipt").fetchone()["c"] == 3
    codes = [r["risk_code"] for r in db.execute("SELECT risk_code FROM risk_assessments ORDER BY id")]
    assert codes == ["RISK-0001", "RISK-0002", "RISK-0003"]
    db.close()

    # 再执行一次是安全空操作，仍然不重复。
    again = runner.run()
    assert again["assessments"] == 3
    assert MigrationRunner(db_path).verify()["ok"] is True


def test_recover_deleted_confirmed_assessment_keeps_confirmed_status(tmp_path: Path):
    db_path = build_legacy_db(tmp_path / "recover.sqlite3")
    runner = MigrationRunner(db_path)
    runner.run()

    db = raw_conn(db_path)
    db.execute("DELETE FROM risk_assessments WHERE risk_code='RISK-0003'")
    db.commit()
    db.close()

    recovered = runner.recover("RISK-0003")
    entry = recovered["entry"]
    assert recovered["action"] == "missing_row_restored"
    assert entry["id"] == 3
    assert entry["评估编号"] == "RISK-0003"
    assert entry["风险等级"] == "高"
    # 关键不变量：已经确认的旧评估恢复后仍是“已确认”，不会退回草稿。
    assert entry["status"] == "已确认"
    assert entry["pending"] is False

    # 行已存在时再次恢复：保留实际状态，不做回退。
    again = runner.recover("RISK-0003")
    assert again["action"] == "existing_row_kept_status"
    assert again["entry"]["status"] == "已确认"

    with pytest.raises(RiskMigrationError):
        runner.recover("RISK-9999")


def test_cutover_reconciles_writes_during_backfill_window(tmp_path: Path):
    db_path = build_legacy_db(tmp_path / "race.sqlite3")
    runner = MigrationRunner(db_path)
    runner.backfill()
    assert runner.state()["phase"] == "backfilled"

    # 模拟回填窗口内的在途写入：人工确认 RISK-0002，同时新登记一条条款风险。
    db = raw_conn(db_path)
    rows = json.loads(db.execute("SELECT records FROM modules WHERE name='risk_result'").fetchone()[0])
    for row in rows:
        if row["评估编号"] == "RISK-0002":
            row["status"] = "已确认"
            row["pending"] = False
            row["abnormal"] = False
    rows.append({
        "id": 4, "status": "草稿", "pending": True, "abnormal": False,
        "评估编号": "RISK-CONC-01", "条款编号": "CLAU-NEW-01", "风险等级": "高",
        "置信度值": "0.55", "负责人": "新登记人", "附注": "切换期间新条款风险",
    })
    db.execute("UPDATE modules SET records=? WHERE name='risk_result'",
               (json.dumps(rows, ensure_ascii=False),))
    db.commit()
    db.close()

    result = runner.cutover()
    assert result["phase"] == PHASE_COMPLETED

    db = raw_conn(db_path)
    r2 = dict(db.execute("SELECT * FROM risk_assessments WHERE risk_code='RISK-0002'").fetchone())
    assert r2["status"] == "已确认"  # 在途确认被切换对账捕获
    new = dict(db.execute("SELECT * FROM risk_assessments WHERE risk_code='RISK-CONC-01'").fetchone())
    assert new["id"] == 4 and new["status"] == "草稿" and new["risk_level"] == "高"
    assert db.execute("SELECT COUNT(*) c FROM risk_migration_receipt").fetchone()["c"] == 4
    db.close()
    assert runner.verify()["ok"] is True


def test_service_uses_sql_after_cutover_with_journal_and_unique_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = build_legacy_db(tmp_path / "service.sqlite3")
    fresh_store = Store(db_path)
    MigrationRunner(db_path).run()
    monkeypatch.setattr(base_module, "store", fresh_store)

    svc = RiskResultService()
    assert fresh_store.phase() == PHASE_COMPLETED

    entry, missing = svc.create_entry({
        "评估编号": "RISK-SVC-01", "条款编号": "CLAU-SVC-01",
        "风险等级": "中", "置信度值": "0.7", "负责人": "测试员", "附注": "服务层登记",
    })
    assert missing == []
    assert entry is not None
    assert entry["id"] == 4  # 沿用 max(id)+1
    assert entry["status"] == "草稿"

    # 重复业务编号被业务拒绝，而不是产生第二条唯一标识冲突。
    with pytest.raises(BusinessReject):
        svc.create_entry({
            "评估编号": "RISK-0003", "条款编号": "X", "风险等级": "低",
        })

    confirmed, message = svc.run_action(3, "评估确认")
    assert confirmed is not None
    assert confirmed["status"] == "已确认"
    assert "评估确认" in message

    rows = fresh_store.rows("risk_result")
    codes = [r["评估编号"] for r in rows]
    assert len(codes) == len(set(codes)) == 4
    assert all(isinstance(r["id"], int) for r in rows)

    applications = fresh_store.list_applications(limit=50)
    committed_kinds = {(a["kind"], a["status"]) for a in applications}
    assert ("create", "committed") in committed_kinds
    assert ("action", "committed") in committed_kinds
    # 台账里的申请号唯一。
    app_ids = [a["application_id"] for a in applications]
    assert len(app_ids) == len(set(app_ids))


def test_lock_conflict_is_reported_retryable_then_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("WORKBENCH_SQLITE_TIMEOUT", "1")
    db_path = build_legacy_db(tmp_path / "lock.sqlite3")
    fresh_store = Store(db_path)
    MigrationRunner(db_path).run()
    monkeypatch.setattr(base_module, "store", fresh_store)
    svc = RiskResultService()

    holder_ready = threading.Event()
    release = threading.Event()

    def hold_write_lock() -> None:
        conn = sqlite3.connect(db_path, timeout=0.5)
        conn.execute("BEGIN IMMEDIATE")
        holder_ready.set()
        release.wait(timeout=10)
        conn.rollback()
        conn.close()

    holder = threading.Thread(target=hold_write_lock)
    holder.start()
    assert holder_ready.wait(timeout=5)
    time.sleep(0.2)

    # 持锁期间的确认申请：事务拿不到写锁 -> 可重试冲突，失败入台账。
    with pytest.raises(RetryableWriteError):
        svc.run_action(3, "评估确认")

    release.set()
    holder.join(timeout=5)

    failed = fresh_store.list_applications(status="failed_retryable", limit=10)
    assert failed, "锁冲突申请必须落 failed_retryable 台账"
    assert failed[0]["retryable"] == 1
    assert failed[0]["target_id"] == 3
    assert failed[0]["risk_code"] == "RISK-0003"

    # 锁释放后按原编号再次办理成功，已确认状态不变。
    entry, _ = svc.run_action(3, "评估确认")
    assert entry is not None and entry["status"] == "已确认"


def test_cli_run_bootstraps_fresh_database(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """全新数据卷上入口先跑迁移：CLI 应自动建表+种子并完成迁移。"""
    from app.migrate import main as migrate_main

    fresh_db = tmp_path / "fresh-volume" / "workbench.sqlite3"
    assert not fresh_db.exists()
    rc = migrate_main(["run", "--db", str(fresh_db)])
    assert rc == 0

    db = raw_conn(fresh_db)
    assert db.execute("SELECT phase FROM risk_migration_state WHERE id=1").fetchone()[0] == "completed"
    assert db.execute("SELECT COUNT(*) c FROM risk_assessments").fetchone()["c"] == 3
    codes = [r["risk_code"] for r in db.execute("SELECT risk_code FROM risk_assessments ORDER BY id")]
    assert codes == ["RISK-0001", "RISK-0002", "RISK-0003"]
    # 种子的其它 19 个模块 JSON 也已由引导写入 modules。
    module_count = db.execute("SELECT COUNT(*) c FROM modules").fetchone()["c"]
    assert module_count >= 18
    db.close()
    capsys.readouterr()  # 丢弃 CLI 打印
