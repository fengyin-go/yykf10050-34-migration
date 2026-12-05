#!/usr/bin/env python3
"""合同审查台 风险评估迁移——端到端验收脚本（只依赖 Python 标准库）。

按任务书的验收路径自动执行：

1. 用【旧版后端快照】（acceptance/old_backend，改造前代码）的报告登记入口，
   在独立旧库中保存两份风险汇总都含 RISK-0003 的审核报告；
2. 对旧库执行新版迁移：两份报告原文与 RISK-0003 的旧结论分别查回，
   迁移回执按旧评估编号映射到独立记录；
3. 另建旧库，用 --fail-after 让回填只写一部分即中断：重启后旧报告原文、
   源评估完整可读，续跑后三条存量不重复；
4. 回填（带行延迟）与人工确认存量评估、新条款风险登记并发进行，
   切换后核验所有成功写入都有唯一标识与真实状态，申请台账可对账；
   并制造一次 SQLite 写锁冲突，验证 409/retryable 与失败台账、重试成功；
5. 模拟切换后旧报告按汇总编号查 RISK-0003 失败，凭迁移回执恢复办理，
   报告原文保持、已确认评估不退回草稿，随后可继续确认。

产物：acceptance/work/ 下的数据库、服务日志、acceptance-report.json。
运行：python3 acceptance/run_acceptance.py   （或 make acceptance）
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
OLD_BACKEND = Path(__file__).resolve().parent / "old_backend"
WORK = Path(__file__).resolve().parent / "work"
LOG_DIR = WORK / "logs"

VENV_PY = BACKEND / ".venv" / "bin" / "python"
PY = str(VENV_PY if VENV_PY.exists() else Path(sys.executable))

PORTS = {
    "old_main": 8011,
    "new_main": 8012,
    "old_resume": 8013,
    "new_resume": 8014,
    "old_conc": 8015,
    "new_conc": 8016,
}

REPORT_1 = {
    "报告编号": "RPT-ACC-0001",
    "合同编号": "CONT-ACC-0001",
    "风险汇总": (
        "审核报告（旧版登记入口保存）：违约金与付款条款存在风险，"
        "历史风险评估编号 RISK-0003 的旧结论为「风险评估样例3」，"
        "状态已确认。原文引用评估号：RISK-0003，需凭迁移回执接续查阅办理。"
    ),
    "建议措施": "按 RISK-0003 接续人工确认",
    "负责人": "验收员甲",
    "附注": "验收主库报告一",
}
REPORT_2 = {
    "报告编号": "RPT-ACC-0002",
    "合同编号": "CONT-ACC-0002",
    "风险汇总": (
        "风险汇总（旧版文字引用）：本合同审核结论引用旧评估 RISK-0003；"
        "旧报告仅在风险汇总中以文字保存评估号 RISK-0003，"
        "风险等级与确认状态以风险评估记录为准。"
    ),
    "建议措施": "凭风险历史迁移回执按 RISK-0003 恢复办理",
    "负责人": "验收员乙",
    "附注": "验收主库报告二",
}

CHECKS: list[tuple[str, bool, str]] = []
SERVERS: list["Server"] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok and detail:
        print(f"         详情: {detail}")
    return bool(ok)


def stage(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


# ---------------------------------------------------------------- HTTP 助手
def http(method: str, url: str, body: dict | None = None, timeout: float = 20.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"_raw": raw}
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"_error": f"{type(exc).__name__}: {exc}"}


def wait_health(port: int, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, data = http("GET", f"http://127.0.0.1:{port}/api/health", timeout=5)
        if status == 200 and data.get("ok"):
            return True
        time.sleep(0.3)
    return False


def wait_phase(port: int, wanted: set[str], timeout: float = 12.0):
    deadline = time.time() + timeout
    seen: set[str] = set()
    while time.time() < deadline:
        status, data = http("GET", f"http://127.0.0.1:{port}/api/risk-migration/status", timeout=5)
        if status == 200:
            phase = str(data.get("phase"))
            seen.add(phase)
            if phase in wanted:
                return phase, seen
        time.sleep(0.03)
    return None, seen


# ---------------------------------------------------------------- 进程管理
class Server:
    def __init__(self, name: str, port: int, db: Path, cwd: Path,
                 extra_env: dict | None = None):
        self.name = name
        self.port = port
        self.db = db
        self.log_path = LOG_DIR / f"{name}.log"
        self.log = self.log_path.open("wb")
        env = dict(os.environ)
        env["WORKBENCH_DB"] = str(db)
        env.setdefault("WORKBENCH_SQLITE_TIMEOUT", "10")
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(cwd), env=env, stdout=self.log, stderr=subprocess.STDOUT,
        )
        SERVERS.append(self)

    def health(self) -> bool:
        return wait_health(self.port)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self.log.close()
        except Exception:
            pass


def run_migrate(args: list[str], db: Path, timeout: float = 90.0):
    env = dict(os.environ)
    env["WORKBENCH_DB"] = str(db)
    proc = subprocess.run(
        [PY, "-m", "app.migrate", *args, "--db", str(db)],
        cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=timeout,
    )
    result = None
    for line in proc.stdout.splitlines():
        if line.startswith("MIGRATION_RESULT "):
            try:
                result = json.loads(line[len("MIGRATION_RESULT "):])
            except json.JSONDecodeError:
                pass
    return proc, result


def sql_query(db: Path, sql: str, params: tuple = ()):
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def sql_exec(db: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def base(port: int) -> str:
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------- 主流程
def main() -> int:
    if WORK.exists():
        shutil.rmtree(WORK)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    (WORK / "main").mkdir()
    (WORK / "resume").mkdir()
    (WORK / "conc").mkdir()

    db_main = WORK / "main" / "workbench.sqlite3"
    db_resume = WORK / "resume" / "workbench.sqlite3"
    db_conc = WORK / "conc" / "workbench.sqlite3"

    fatal: Exception | None = None
    try:
        stage("阶段 1：用【旧版登记入口】保存两份含 RISK-0003 的报告（主库）")
        old_main = Server("old_main", PORTS["old_main"], db_main, OLD_BACKEND)
        check("旧版后端（改造前快照）启动并通过健康检查", old_main.health(),
              f"日志见 {old_main.log_path}")

        r1_status, r1 = http("POST", f"{base(PORTS['old_main'])}/api/report",
                              {"values": REPORT_1})
        r2_status, r2 = http("POST", f"{base(PORTS['old_main'])}/api/report",
                              {"values": REPORT_2})
        check("旧入口登记报告一成功", r1_status == 200 and r1.get("ok") is True
              and r1.get("entry"), f"status={r1_status} body={r1}")
        check("旧入口登记报告二成功", r2_status == 200 and r2.get("ok") is True
              and r2.get("entry"), f"status={r2_status} body={r2}")
        id1 = r1["entry"]["id"] if r1.get("entry") else None
        id2 = r2["entry"]["id"] if r2.get("entry") else None
        check("两份报告拿到不同数字 id", isinstance(id1, int) and isinstance(id2, int) and id1 != id2,
              f"id1={id1} id2={id2}")

        g1s, g1 = http("GET", f"{base(PORTS['old_main'])}/api/report/{id1}")
        g2s, g2 = http("GET", f"{base(PORTS['old_main'])}/api/report/{id2}")
        check("旧入口读回报告一风险汇总原文",
              g1s == 200 and g1.get("风险汇总") == REPORT_1["风险汇总"],
              f"got={g1.get('风险汇总')!r}")
        check("旧入口读回报告二风险汇总原文",
              g2s == 200 and g2.get("风险汇总") == REPORT_2["风险汇总"],
              f"got={g2.get('风险汇总')!r}")

        legacy_risk = sql_query(db_main,
            "SELECT records FROM modules WHERE name='risk_result'")
        legacy_reports = sql_query(db_main,
            "SELECT records FROM modules WHERE name='report'")
        risk_json = json.loads(legacy_risk[0]["records"]) if legacy_risk else []
        report_json = json.loads(legacy_reports[0]["records"]) if legacy_reports else []
        risk_0003 = next((r for r in risk_json if r.get("评估编号") == "RISK-0003"), None)
        check("旧库 modules JSON 中存在 RISK-0003 源评估且为已确认",
              risk_0003 is not None and risk_0003.get("status") == "已确认",
              f"risk_0003={risk_0003}")
        summaries = [r.get("风险汇总", "") for r in report_json]
        check("旧库两份新报告汇总均含 RISK-0003",
              sum("RISK-0003" in s for s in summaries) >= 2,
              f"summaries={summaries}")
        (WORK / "expected_reports.json").write_text(json.dumps(
            {"id1": id1, "id2": id2, "report1": REPORT_1, "report2": REPORT_2},
            ensure_ascii=False, indent=2), encoding="utf-8")
        old_main.stop()
        time.sleep(1)

        stage("阶段 2：迁移主库 -> 独立记录 + 回执，原文与旧结论分别查回")
        proc, result = run_migrate(["run"], db_main)
        check("迁移 CLI run 退出码 0", proc.returncode == 0,
              f"rc={proc.returncode} stderr={proc.stderr[-500:]}")
        check("迁移结果 phase=completed、3 评估/3 回执",
              bool(result) and result.get("ok") is True
              and result["state"]["phase"] == "completed"
              and result["state"]["assessments"] == 3
              and result["state"]["receipts"] == 3,
              f"result={result}")

        assess = sql_query(db_main, "SELECT * FROM risk_assessments ORDER BY id")
        receipts = sql_query(db_main, "SELECT * FROM risk_migration_receipt ORDER BY id")
        check("独立表恰好三条存量、risk_code 唯一",
              len(assess) == 3 and len({a["risk_code"] for a in assess}) == 3,
              f"assess={[(a['id'], a['risk_code']) for a in assess]}")
        a3 = next((a for a in assess if a["risk_code"] == "RISK-0003"), None)
        check("RISK-0003 编号/id/风险等级/状态原样保留",
              a3 is not None and a3["id"] == 3 and a3["risk_level"] == "风险评估样例3"
              and a3["status"] == "已确认" and a3["pending"] == 0,
              f"a3={a3}")
        rc3 = next((r for r in receipts if r["risk_code"] == "RISK-0003"), None)
        check("迁移回执按旧编号 RCPT-RISK-0003 映射 target_id=3 并保存源行",
              rc3 is not None and rc3["receipt_no"] == "RCPT-RISK-0003"
              and rc3["target_id"] == 3 and rc3["source_status"] == "已确认"
              and json.loads(rc3["source_row_json"])["评估编号"] == "RISK-0003",
              f"rc3={rc3}")
        receipt_file = WORK / "main" / "workbench.sqlite3.risk-receipt.json"
        check("回执文件已导出且含三条映射",
              receipt_file.exists()
              and len(json.loads(receipt_file.read_text(encoding="utf-8"))["receipts"]) == 3,
              f"path={receipt_file}")

        new_main = Server("new_main", PORTS["new_main"], db_main, BACKEND)
        check("新版服务启动（迁移后走独立表）", new_main.health(),
              f"日志见 {new_main.log_path}")
        hstatus, health = http("GET", f"{base(PORTS['new_main'])}/api/health")
        check("健康检查暴露 risk_migration=completed",
              hstatus == 200 and health.get("risk_migration") == "completed", f"health={health}")

        s, d = http("GET", f"{base(PORTS['new_main'])}/api/risk_result/by-code/RISK-0003")
        check("按评估编号 RISK-0003 经新接口查到旧结论",
              s == 200 and d.get("found") and d["entry"]["status"] == "已确认"
              and d["entry"]["风险等级"] == "风险评估样例3" and d["entry"]["id"] == 3,
              f"status={s} data={d}")

        s1, rep1_api = http("GET", f"{base(PORTS['new_main'])}/api/report/{id1}")
        s2, rep2_api = http("GET", f"{base(PORTS['new_main'])}/api/report/{id2}")
        check("新版下报告一风险汇总原文逐字可读",
              s1 == 200 and rep1_api.get("风险汇总") == REPORT_1["风险汇总"],
              f"got={rep1_api.get('风险汇总')!r}")
        check("新版下报告二风险汇总原文逐字可读",
              s2 == 200 and rep2_api.get("风险汇总") == REPORT_2["风险汇总"],
              f"got={rep2_api.get('风险汇总')!r}")

        l1s, l1 = http("GET", f"{base(PORTS['new_main'])}/api/report/{id1}/risk-links")
        l2s, l2 = http("GET", f"{base(PORTS['new_main'])}/api/report/{id2}/risk-links")
        check("报告一汇总编号链路解析到 RISK-0003 独立记录",
              l1s == 200 and l1.get("codes") == ["RISK-0003"]
              and l1["links"][0]["found"] and l1["links"][0]["entry"]["id"] == 3,
              f"links={l1}")
        check("报告二汇总编号链路解析到 RISK-0003 且带回执",
              l2s == 200 and l2.get("codes") == ["RISK-0003"]
              and l2["links"][0]["found"] and l2["links"][0]["receipt"]["receipt_no"] == "RCPT-RISK-0003",
              f"links={l2}")
        rs, rd = http("GET", f"{base(PORTS['new_main'])}/api/risk-migration/receipts/RISK-0003")
        check("回执详情接口返回回执与当前评估",
              rs == 200 and rd["receipt"]["risk_code"] == "RISK-0003" and rd["resolvable"] is True,
              f"rd={rd}")

        stage("阶段 3：回填部分中断 -> 重启可读原文/源评估 -> 续跑不重复三条存量")
        old_resume = Server("old_resume", PORTS["old_resume"], db_resume, OLD_BACKEND)
        check("旧版环境启动构造中断演练库", old_resume.health(), f"日志见 {old_resume.log_path}")
        rr1s, rr1 = http("POST", f"{base(PORTS['old_resume'])}/api/report", {"values": REPORT_1})
        rr2s, rr2 = http("POST", f"{base(PORTS['old_resume'])}/api/report", {"values": REPORT_2})
        rid1 = rr1.get("entry", {}).get("id")
        rid2 = rr2.get("entry", {}).get("id")
        check("中断演练库同样经旧入口登记两份报告",
              rr1s == 200 and rr2s == 200 and rid1 and rid2, f"{rr1} {rr2}")
        old_resume.stop()
        time.sleep(1)

        p_int, r_int = run_migrate(["run", "--fail-after", "1"], db_resume)
        check("故障注入后迁移进程以中断码 2 退出", p_int.returncode == 2,
              f"rc={p_int.returncode} stdout={p_int.stdout[-400:]} stderr={p_int.stderr[-400:]}")
        check("中断结果标记 interrupted 且仅 1 条回执",
              bool(r_int) and r_int.get("interrupted") is True
              and r_int["state"]["phase"] == "interrupted"
              and r_int["state"]["assessments"] == 1
              and r_int["state"]["receipts"] == 1,
              f"r_int={r_int}")
        part = sql_query(db_resume, "SELECT risk_code FROM risk_assessments ORDER BY id")
        check("部分回填只提交了第一条 RISK-0001（逐行检查点）",
              [r["risk_code"] for r in part] == ["RISK-0001"], f"part={part}")
        mid_reports = json.loads(sql_query(db_resume,
            "SELECT records FROM modules WHERE name='report'")[0]["records"])
        mid_risk = json.loads(sql_query(db_resume,
            "SELECT records FROM modules WHERE name='risk_result'")[0]["records"])
        check("中断后旧报告两份原文仍完整",
              {r["风险汇总"] for r in mid_reports} >= {REPORT_1["风险汇总"], REPORT_2["风险汇总"]},
              "报告原文缺失或被改写")
        check("中断后源评估三条仍在、RISK-0003 旧结论可查",
              len(mid_risk) == 3 and next(r for r in mid_risk
              if r["评估编号"] == "RISK-0003")["风险等级"] == "风险评估样例3",
              f"mid_risk={mid_risk}")

        new_resume = Server("new_resume", PORTS["new_resume"], db_resume, BACKEND)
        check("中断后新版服务可启动（阶段非 completed，风险仍走旧 JSON 路径）",
              new_resume.health(), f"日志见 {new_resume.log_path}")
        hs, hd = http("GET", f"{base(PORTS['new_resume'])}/api/health")
        check("服务健康检查显示 interrupted", hs == 200 and hd.get("risk_migration") == "interrupted",
              f"health={hd}")
        gs1, gr1 = http("GET", f"{base(PORTS['new_resume'])}/api/report/{rid1}")
        gs2, gr2 = http("GET", f"{base(PORTS['new_resume'])}/api/report/{rid2}")
        check("重启后经服务仍读到完整旧报告原文",
              gs1 == 200 and gr1.get("风险汇总") == REPORT_1["风险汇总"]
              and gs2 == 200 and gr2.get("风险汇总") == REPORT_2["风险汇总"],
              f"r1={gr1.get('风险汇总')!r} r2={gr2.get('风险汇总')!r}")
        ls, ld = http("GET", f"{base(PORTS['new_resume'])}/api/risk_result?size=200")
        legacy_list = ld.get("items", []) if ls == 200 else []
        l3 = next((r for r in legacy_list if r.get("评估编号") == "RISK-0003"), None)
        check("重启后风险评估列表仍返回三条源记录且旧结论不变",
              ld.get("total") == 3 and l3 is not None and l3["status"] == "已确认"
              and l3["风险等级"] == "风险评估样例3",
              f"list total={ld.get('total')} l3={l3}")

        p_resume, r_resume = run_migrate(["run"], db_resume)
        check("续跑迁移退出码 0 且完成", p_resume.returncode == 0
              and bool(r_resume) and r_resume["state"]["phase"] == "completed",
              f"rc={p_resume.returncode} out={p_resume.stdout[-400:]}")
        final_assess = sql_query(db_resume, "SELECT id, risk_code FROM risk_assessments ORDER BY id")
        final_receipts = sql_query(db_resume, "SELECT risk_code FROM risk_migration_receipt")
        check("恢复后恰好三条存量、无重复（不重复三条）",
              len(final_assess) == 3 and len({r["risk_code"] for r in final_assess}) == 3
              and len(final_receipts) == 3,
              f"assess={final_assess} receipts={final_receipts}")

        time.sleep(0.5)
        ls2, ld2 = http("GET", f"{base(PORTS['new_resume'])}/api/risk_result?size=200")
        check("在线服务在阶段翻转后实时切到独立表，列表为三条且编号唯一",
              ls2 == 200 and ld2.get("total") == 3
              and len({r["评估编号"] for r in ld2["items"]}) == 3,
              f"ld2={str(ld2)[:300]}")
        lks, lkd = http("GET", f"{base(PORTS['new_resume'])}/api/report/{rid1}/risk-links")
        check("续跑切换后报告编号链路可解析",
              lks == 200 and lkd.get("all_resolvable") is True, f"links={lkd}")
        p_ver, r_ver = run_migrate(["verify"], db_resume)
        check("verify 一致性校验通过", p_ver.returncode == 0 and r_ver and r_ver["verify"]["ok"] is True,
              f"ver={r_ver}")
        new_resume.stop()
        time.sleep(1)

        stage("阶段 4：回填与人工确认/新条款登记并发，切换后核验唯一标识与状态")
        old_conc = Server("old_conc", PORTS["old_conc"], db_conc, OLD_BACKEND)
        check("旧版环境启动并发演练库（三条存量种子）", old_conc.health(), f"日志见 {old_conc.log_path}")
        old_conc.stop()
        time.sleep(1)

        new_conc = Server("new_conc", PORTS["new_conc"], db_conc, BACKEND,
                          extra_env={"WORKBENCH_SQLITE_TIMEOUT": "5"})
        check("新版服务启动并发演练库", new_conc.health(), f"日志见 {new_conc.log_path}")

        conc_results: list[dict] = []
        conc_lock = threading.Lock()
        phases_seen: set[str] = set()
        reader_stop = threading.Event()

        def record(item: dict) -> None:
            with conc_lock:
                conc_results.append(item)

        def write_worker(label: str, method: str, url: str, body: dict | None,
                         expect_code: str | None = None) -> None:
            # 等到回填真正开始再发写入，确保与回填/切换窗口重叠。
            phase, seen = wait_phase(PORTS["new_conc"],
                                     {"backfilling", "backfilled", "cutting", "interrupted"})
            phases_seen.update(seen)
            status, data = http(method, url, body, timeout=30)
            record({"label": label, "phase_at_write": phase, "status": status,
                    "ok": bool(isinstance(data, dict) and data.get("ok")),
                    "retryable": bool(isinstance(data, dict) and data.get("retryable")),
                    "application_id": data.get("application_id") if isinstance(data, dict) else None,
                    "code": (data.get("entry") or {}).get("评估编号") if isinstance(data, dict) else None,
                    "message": data.get("message") if isinstance(data, dict) else str(data)[:200]})
            # 仅对可重试冲突做一次同编号重试（业务操作幂等）。
            if status in (0, 409) or (isinstance(data, dict) and data.get("retryable")):
                time.sleep(0.4)
                status2, data2 = http(method, url, body, timeout=30)
                record({"label": label + "#retry", "phase_at_write": phase, "status": status2,
                        "ok": bool(isinstance(data2, dict) and data2.get("ok")),
                        "application_id": data2.get("application_id") if isinstance(data2, dict) else None,
                        "code": (data2.get("entry") or {}).get("评估编号") if isinstance(data2, dict) else None,
                        "message": data2.get("message") if isinstance(data2, dict) else str(data2)[:200]})

        def reader_worker() -> None:
            while not reader_stop.is_set():
                st, data = http("GET", f"{base(PORTS['new_conc'])}/api/risk-migration/status", timeout=5)
                if st == 200:
                    phases_seen.add(data.get("phase"))
                http("GET", f"{base(PORTS['new_conc'])}/api/risk_result?size=200", timeout=5)
                time.sleep(0.05)

        mig_log = (LOG_DIR / "conc-migrate.log").open("wb")
        mig_env = dict(os.environ, WORKBENCH_DB=str(db_conc))
        mig_proc = subprocess.Popen(
            [PY, "-m", "app.migrate", "run", "--db", str(db_conc), "--row-delay", "0.6"],
            cwd=str(BACKEND), env=mig_env, stdout=mig_log, stderr=subprocess.STDOUT,
        )

        threads: list[threading.Thread] = []
        # 人工确认同一条已存在评估：id=1 RISK-0001（草稿）、id=2 RISK-0002（待确认）。
        for entry_id, label in [(1, "confirm-RISK-0001"), (2, "confirm-RISK-0002")]:
            t = threading.Thread(target=write_worker,
                                 args=(label, "POST",
                                       f"{base(PORTS['new_conc'])}/api/risk_result/{entry_id}/actions",
                                       {"action": "评估确认"}))
            threads.append(t)
        # 新条款风险登记：6 条不同编号，并发提交。
        levels = ["高", "中", "低"]
        for i in range(1, 7):
            code = f"RISK-CONC-{i:03d}"
            body = {"values": {
                "评估编号": code,
                "条款编号": f"CLAU-CONC-{i:03d}",
                "风险等级": levels[i % 3],
                "置信度值": f"0.{50 + i:02d}",
                "负责人": f"新登记人{i}",
                "附注": f"切换期间新条款风险登记 {i}",
            }}
            t = threading.Thread(target=write_worker,
                                 args=(f"create-{code}", "POST",
                                       f"{base(PORTS['new_conc'])}/api/risk_result", body, code))
            threads.append(t)
        for _ in range(2):
            threads.append(threading.Thread(target=reader_worker))

        for t in threads:
            t.start()
        mig_rc = mig_proc.wait(timeout=90)
        mig_log.close()
        reader_stop.set()
        for t in threads:
            t.join(timeout=40)

        mig_log_text = (LOG_DIR / "conc-migrate.log").read_text(encoding="utf-8", errors="replace")
        mig_result = None
        for line in mig_log_text.splitlines():
            if line.startswith("MIGRATION_RESULT "):
                try:
                    mig_result = json.loads(line[len("MIGRATION_RESULT "):])
                except json.JSONDecodeError:
                    pass
        check("并发迁移进程成功完成（rc=0）", mig_rc == 0 and bool(mig_result)
              and mig_result["state"]["phase"] == "completed",
              f"rc={mig_rc} log={mig_log_text[-600:]}")
        check("回填窗口确实与在线请求重叠（观测到非 completed 阶段）",
              phases_seen & {"pending", "backfilling", "backfilled", "cutting", "interrupted"},
              f"phases={sorted(p for p in phases_seen if p)}")

        successful_writes = [r for r in conc_results if r.get("ok")]
        failed_attempts = [r for r in conc_results if not r.get("ok")]
        check("8 个并发写入（2 确认 + 6 新登记）全部成功",
              len([r for r in conc_results if r["label"].startswith(("confirm-", "create-"))
                   and not r["label"].endswith("#retry")]) == 8
              and len(successful_writes) >= 8,
              f"results={json.dumps(conc_results, ensure_ascii=False)[:800]}")
        check("并发过程中没有未处理的失败申请", not failed_attempts,
              f"failed={failed_attempts}")

        lst_s, lst_d = http("GET", f"{base(PORTS['new_conc'])}/api/risk_result?size=200")
        all_rows = lst_d.get("items", []) if lst_s == 200 else []
        by_code = {r.get("评估编号"): r for r in all_rows}
        check("切换后存量 RISK-0001/0002 的并发确认已落库（状态=已确认）",
              by_code.get("RISK-0001", {}).get("status") == "已确认"
              and by_code.get("RISK-0002", {}).get("status") == "已确认"
              and by_code.get("RISK-0003", {}).get("status") == "已确认",
              f"RISK-0001={by_code.get('RISK-0001')} RISK-0002={by_code.get('RISK-0002')}")
        new_codes = [f"RISK-CONC-{i:03d}" for i in range(1, 7)]
        new_rows = [by_code.get(c) for c in new_codes]
        check("6 条切换期间新登记风险全部可查且为草稿",
              all(r is not None and r.get("status") == "草稿" for r in new_rows),
              f"new_rows={new_rows}")
        ids = [r.get("id") for r in all_rows]
        codes = [r.get("评估编号") for r in all_rows]
        check("切换后所有评估都有唯一数字标识与唯一评估编号、真实合法状态",
              len(ids) == len(set(ids)) and len(codes) == len(set(codes))
              and all(isinstance(i, int) for i in ids)
              and all(r.get("status") in {"草稿", "待确认", "已确认", "已撤回"} for r in all_rows)
              and len(all_rows) == 9,
              f"rows={[(r.get('id'), r.get('评估编号'), r.get('status')) for r in all_rows]}")

        app_s, app_d = http("GET", f"{base(PORTS['new_conc'])}/api/risk-migration/applications?limit=200")
        apps = app_d.get("items", []) if app_s == 200 else []
        committed_app_ids = {a["application_id"] for a in apps if a["status"] == "committed"}
        resp_app_ids = {r.get("application_id") for r in conc_results
                        if r.get("application_id") and r.get("ok")}
        check("成功写入的申请号全部在台账中 committed（切换期间成功写入不遗漏）",
              resp_app_ids <= committed_app_ids and len(resp_app_ids) >= 8,
              f"resp_ids={resp_app_ids} committed={committed_app_ids}")

        # 并发核验完成后停掉长超时的并发服务，另起一个短忙等(1s)的专用服务
        # 来确定性地制造“切换/锁冲突 -> 可重试失败”场景。
        new_conc.stop()
        time.sleep(1)
        lock_port = 8018
        lock_srv = Server("new_conc_lock", lock_port, db_conc, BACKEND,
                          extra_env={"WORKBENCH_SQLITE_TIMEOUT": "1"})
        check("锁冲突演练服务启动（SQLite 忙等 1s）", lock_srv.health(),
              f"日志见 {lock_srv.log_path}")

        # --- 锁冲突 -> 409 retryable -> 失败台账 -> 释放后重试成功 ----------
        lock_ready = threading.Event()

        def hold_lock() -> None:
            # SQLite 连接不能跨线程使用，连接在持锁线程内创建。
            lock_conn = sqlite3.connect(db_conc, timeout=0.5)
            try:
                lock_conn.execute("BEGIN IMMEDIATE")
                lock_ready.set()
                time.sleep(3.0)
                lock_conn.rollback()
            finally:
                lock_conn.close()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        lock_acquired = lock_ready.wait(timeout=5)
        check("验收驱动取得 SQLite 写锁以制造切换窗口冲突", lock_acquired,
              "锁持有线程未能进入 BEGIN IMMEDIATE")
        time.sleep(0.2)
        t0 = time.time()
        cs, cd = http("POST", f"{base(lock_port)}/api/risk_result/3/actions",
                      {"action": "评估确认"}, timeout=25)
        elapsed = time.time() - t0
        holder.join(timeout=10)
        check("持锁期间写入返回 409 且明确 retryable（申请未生效、需再次办理）",
              cs == 409 and cd.get("retryable") is True and cd.get("code") == "WRITE_CONFLICT",
              f"status={cs} data={cd} elapsed={elapsed:.1f}s")

        failed_row = None
        for _ in range(20):
            fs, fd = http("GET",
                          f"{base(lock_port)}/api/risk-migration/applications?status=failed_retryable&limit=20")
            items = fd.get("items", []) if fs == 200 else []
            failed_row = next((a for a in items if a.get("target_id") == 3), None)
            if failed_row:
                break
            time.sleep(0.25)
        check("未成功申请进入台账并标记 retryable、带旧编号 RISK-0003",
              failed_row is not None and failed_row.get("retryable") == 1
              and failed_row.get("risk_code") == "RISK-0003",
              f"failed_row={failed_row}")

        rs2, rd2 = http("POST", f"{base(lock_port)}/api/risk_result/3/actions",
                        {"action": "评估确认"})
        check("锁释放后按原编号再次办理成功，已确认评估不回退",
              rs2 == 200 and rd2.get("ok") is True and rd2["entry"]["status"] == "已确认"
              and rd2["entry"]["评估编号"] == "RISK-0003",
              f"status={rs2} data={str(rd2)[:300]}")
        lock_srv.stop()
        time.sleep(1)

        stage("阶段 5：切换后按汇总编号查评估失败 -> 凭回执恢复 -> 继续办理")
        # 模拟新表中 RISK-0003 记录缺失（查询失败），回执仍在。
        sql_exec(db_main, "DELETE FROM risk_assessments WHERE risk_code='RISK-0003'")
        miss_s, miss_d = http("GET", f"{base(PORTS['new_main'])}/api/risk_result/by-code/RISK-0003")
        check("模拟查评估失败：by-code 返回 404 RISK_NOT_FOUND 且提示回执可用",
              miss_s == 404 and miss_d.get("code") == "RISK_NOT_FOUND"
              and miss_d.get("recovery_available") is True
              and miss_d.get("receipt", {}).get("receipt_no") == "RCPT-RISK-0003",
              f"status={miss_s} data={miss_d}")
        lf_s, lf = http("GET", f"{base(PORTS['new_main'])}/api/report/{id1}/risk-links")
        link3 = next((l for l in lf.get("links", []) if l["risk_code"] == "RISK-0003"), None)
        check("报告风险链路显示该编号未解析但可凭回执恢复，且汇总原文保持",
              lf_s == 200 and link3 is not None and link3["found"] is False
              and link3["recovery_available"] is True
              and lf.get("summary_original") == REPORT_1["风险汇总"],
              f"links={lf}")

        rec_s, rec = http("POST", f"{base(PORTS['new_main'])}/api/risk-migration/recover",
                          {"risk_code": "RISK-0003"})
        check("HTTP 凭迁移回执恢复 RISK-0003 成功",
              rec_s == 200 and rec.get("ok") is True and rec.get("receipt_no") == "RCPT-RISK-0003",
              f"status={rec_s} data={rec}")
        check("恢复出的旧评估保持 id=3、旧等级与「已确认」实际状态（不退回草稿）",
              rec.get("entry", {}).get("id") == 3
              and rec["entry"].get("风险等级") == "风险评估样例3"
              and rec["entry"].get("status") == "已确认"
              and rec["entry"].get("pending") is False,
              f"entry={rec.get('entry')}")
        after_s, after = http("GET", f"{base(PORTS['new_main'])}/api/risk_result/by-code/RISK-0003")
        check("恢复后按编号可再次查到记录", after_s == 200 and after.get("found") is True,
              f"status={after_s}")
        act_s, act = http("POST", f"{base(PORTS['new_main'])}/api/risk_result/3/actions",
                          {"action": "评估确认"})
        check("恢复后可继续确认办理，状态仍为已确认",
              act_s == 200 and act.get("ok") is True and act["entry"]["status"] == "已确认"
              and act.get("application_id"), f"act={act}")

        # 再用 CLI 回执恢复另一条（RISK-0002，源状态为待确认），验证部署侧路径。
        sql_exec(db_main, "DELETE FROM risk_assessments WHERE risk_code='RISK-0002'")
        p_rec2, r_rec2 = run_migrate(["recover", "RISK-0002"], db_main)
        check("CLI recover RISK-0002 退出码 0 且恢复为迁移时实际状态「待确认」",
              p_rec2.returncode == 0 and bool(r_rec2) and r_rec2.get("ok") is True
              and r_rec2["result"]["entry"]["status"] == "待确认",
              f"rc={p_rec2.returncode} out={p_rec2.stdout[-400:]} err={p_rec2.stderr[-300:]}")
        r2_s, r2d = http("GET", f"{base(PORTS['new_main'])}/api/risk_result/by-code/RISK-0002")
        check("CLI 恢复后接口可查 RISK-0002", r2_s == 200 and r2d["entry"]["status"] == "待确认",
              f"r2={r2d}")

        final_r1, fr1 = http("GET", f"{base(PORTS['new_main'])}/api/report/{id1}")
        final_r2, fr2 = http("GET", f"{base(PORTS['new_main'])}/api/report/{id2}")
        check("全部恢复/办理后两份旧报告风险汇总原文依旧逐字可读",
              final_r1 == 200 and fr1.get("风险汇总") == REPORT_1["风险汇总"]
              and final_r2 == 200 and fr2.get("风险汇总") == REPORT_2["风险汇总"],
              "报告原文在恢复流程中被改动")
        app_s2, app_d2 = http("GET", f"{base(PORTS['new_main'])}/api/risk-migration/applications?limit=50")
        main_apps = app_d2.get("items", []) if app_s2 == 200 else []
        check("阶段 5 的确认写入在台账中有 committed 记录",
              any(a["kind"] == "action" and a["status"] == "committed"
                  and a.get("target_id") == 3 for a in main_apps),
              f"apps={main_apps}")

        new_main.stop()

    except Exception as exc:  # noqa: BLE001 - 验收脚本兜底：记录致命失败并出报告
        import traceback
        fatal = exc
        traceback.print_exc()
        check("验收流程未发生未捕获异常", False, f"{type(exc).__name__}: {exc}")
    finally:
        for srv in list(SERVERS):
            try:
                srv.stop()
            except Exception:
                pass

    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = len(CHECKS) - passed
    report = {
        "total": len(CHECKS), "passed": passed, "failed": failed,
        "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in CHECKS],
        "work_dir": str(WORK),
    }
    (WORK / "acceptance-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "#" * 78)
    print(f"验收结果：{passed}/{len(CHECKS)} 项通过，失败 {failed} 项")
    print(f"详细报告：{WORK / 'acceptance-report.json'}")
    if failed:
        print("失败项：")
        for name, ok, detail in CHECKS:
            if not ok:
                print(f"  - {name} :: {detail}")
        print("#" * 78)
        return 1
    print("ACCEPTANCE PASSED：迁移、中断续跑、并发切换、回执恢复全部符合预期。")
    print("#" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
