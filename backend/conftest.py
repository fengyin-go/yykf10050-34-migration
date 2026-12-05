"""pytest 全局配置：让进程内的全局 Store 落到独立临时库，
避免测试读写仓库里的 runtime/workbench.sqlite3。

迁移引擎测试大多使用显式路径的临时库；这里只隔离既有跨模块测试使用的
``app.store.store`` 单例。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TEST_DIR = Path(tempfile.mkdtemp(prefix="workbench-pytest-"))
os.environ.setdefault("WORKBENCH_DB", str(_TEST_DIR / "workbench.sqlite3"))
os.environ.setdefault("WORKBENCH_SQLITE_TIMEOUT", "5")
