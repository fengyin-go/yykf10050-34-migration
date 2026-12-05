"""风险评估迁移命令行。

用法（在 backend 目录下）：

    python -m app.migrate run [--db PATH] [--fail-after N] [--row-delay SEC]
    python -m app.migrate backfill [--db PATH] [--fail-after N]
    python -m app.migrate switch [--db PATH]
    python -m app.migrate status [--db PATH]
    python -m app.migrate receipts [--db PATH] [RISK-0003]
    python -m app.migrate recover RISK-0003 [--db PATH]
    python -m app.migrate verify [--db PATH]

退出码：0 成功；2 表示回填被 --fail-after 故意中断（可续跑）；1 为其它错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from app.migration import MigrationRunner
from app.risk_store import MigrationInterrupted, RiskMigrationError


def _print_result(payload: dict[str, Any]) -> None:
    print("MIGRATION_RESULT " + json.dumps(payload, ensure_ascii=False))


def _runner(args: argparse.Namespace) -> MigrationRunner:
    return MigrationRunner(getattr(args, "db", None))


def cmd_run(args: argparse.Namespace) -> int:
    runner = _runner(args)
    try:
        result = runner.run(
            fail_after=args.fail_after,
            row_delay=args.row_delay,
        )
    except MigrationInterrupted as exc:
        print(f"[interrupted] {exc}", file=sys.stderr)
        _print_result({"ok": False, "interrupted": True, "message": str(exc),
                       "state": runner.status()})
        return 2
    _print_result({"ok": True, "command": "run", "state": result})
    print(f"迁移完成：阶段={result['phase']} 评估={result['assessments']} "
          f"回执={result['receipts']} 回执文件={result.get('receipt_file')}")
    return 0


def cmd_backfill(args: argparse.Namespace) -> int:
    runner = _runner(args)
    try:
        result = runner.backfill(fail_after=args.fail_after, row_delay=args.row_delay)
    except MigrationInterrupted as exc:
        print(f"[interrupted] {exc}", file=sys.stderr)
        _print_result({"ok": False, "interrupted": True, "message": str(exc),
                       "state": runner.status()})
        return 2
    _print_result({"ok": True, "command": "backfill", "state": result})
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    result = _runner(args).cutover()
    _print_result({"ok": True, "command": "switch", "state": result})
    print(f"切换完成：阶段={result['phase']} 评估={result['assessments']} 回执={result['receipts']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    result = _runner(args).status()
    _print_result({"ok": True, "command": "status", "state": result})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_receipts(args: argparse.Namespace) -> int:
    runner = _runner(args)
    receipts = runner.list_receipts(args.code)
    _print_result({"ok": True, "command": "receipts", "receipts": receipts})
    for item in receipts:
        print(
            f"{item['receipt_no']} | {item['risk_code']} | "
            f"legacy_id={item['legacy_id']} -> target_id={item['target_id']} | "
            f"源状态={item['source_status']} | 等级={item['source_risk_level']} | "
            f"phase={item['phase']}"
        )
    if args.code and not receipts:
        print(f"未找到编号 {args.code} 的迁移回执", file=sys.stderr)
        return 1
    return 0


def cmd_recover(args: argparse.Namespace) -> int:
    try:
        result = _runner(args).recover(args.code)
    except RiskMigrationError as exc:
        print(f"[recover-failed] {exc}", file=sys.stderr)
        _print_result({"ok": False, "command": "recover", "risk_code": args.code,
                       "message": str(exc)})
        return 1
    _print_result({"ok": True, "command": "recover", "result": result})
    print(result["message"])
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    result = _runner(args).verify()
    _print_result({"ok": result["ok"], "command": "verify", "verify": result})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.migrate",
                                     description="风险评估独立存储迁移工具")
    # --db 统一挂在各子命令上（也可用 WORKBENCH_DB 环境变量），
    # 避免父子解析器同名 dest 的默认值互相覆盖。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="SQLite 数据库路径（默认取 WORKBENCH_DB 或 runtime/workbench.sqlite3）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", parents=[common],
                           help="逐行回填并完成切换（可重复执行、断点续跑）")
    p_run.add_argument("--fail-after", type=int, default=None,
                       help="新回填 N 条后故意中断（验收断点续跑用）")
    p_run.add_argument("--row-delay", type=float, default=0.0,
                       help="每行回填后暂停秒数（放大并发窗口用）")
    p_run.set_defaults(func=cmd_run)

    p_bf = sub.add_parser("backfill", parents=[common], help="只回填不切换")
    p_bf.add_argument("--fail-after", type=int, default=None)
    p_bf.add_argument("--row-delay", type=float, default=0.0)
    p_bf.set_defaults(func=cmd_backfill)

    p_sw = sub.add_parser("switch", parents=[common], help="对账并切换到独立表")
    p_sw.set_defaults(func=cmd_switch)

    p_st = sub.add_parser("status", parents=[common], help="查看迁移阶段与计数")
    p_st.set_defaults(func=cmd_status)

    p_rc = sub.add_parser("receipts", parents=[common], help="列出迁移回执，可按旧评估编号过滤")
    p_rc.add_argument("code", nargs="?", default=None)
    p_rc.set_defaults(func=cmd_receipts)

    p_rec = sub.add_parser("recover", parents=[common], help="按旧评估编号和回执恢复评估记录")
    p_rec.add_argument("code")
    p_rec.set_defaults(func=cmd_recover)

    p_vf = sub.add_parser("verify", parents=[common], help="校验存量编号、回执、新表一致性")
    p_vf.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # 迁移前先完成与应用首次启动一致的引导：建 modules/risk_* 表并写入示例种子
    # （全部 INSERT OR IGNORE，对旧库无副作用）。这样全新数据卷上的部署入口
    # （先迁移、后启动 uvicorn）也能把三条存量示例评估一并迁入独立表。
    db_path = getattr(args, "db", None) or os.environ.get(
        "WORKBENCH_DB", "runtime/workbench.sqlite3"
    )
    from app.store import Store

    Store(db_path)
    try:
        return args.func(args)
    except MigrationInterrupted as exc:  # 兜底（run 内已处理时不会到这）
        print(f"[interrupted] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 顶层统一收口为退出码 1
        print(f"[error] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
