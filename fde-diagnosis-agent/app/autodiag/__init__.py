"""定时自动诊断（演示件）。

一句话：巡检喊红了之后，自动跑一次根因判断，把结论写回中控台那条事件的旁边。

边界：只读 `gov_alert` 的 `check_red` 活事件，只写自己那一条
（`check_id='autodiag'`），不 import 判据层、不调 `patrol.py`、不改 mock-mes。

模块怎么摆见 DOC-152：`contract`（形状/身份/退出码）← `judge`（判定）
/ `prompt`（渲染）← 五个 IO 模块（`source` / `sample` / `sink` / `ledger` / `probe`，
彼此不 import）← `runner`（只编排）。

包外只走本文件暴露的名字，不要 `from app.autodiag.runner import ...`：
今天能直接 import 内部模块，明天就会有人绕过 runner 自己拼一遍流程。
"""

from __future__ import annotations

from app.autodiag.contract import (  # noqa: F401
    DiagOutcome,
    DiagResult,
    DiagStatus,
    ExitCode,
)
from app.autodiag.runner import MAX_PER_RUN, RunReport, run_once  # noqa: F401

__all__ = [
    "DiagStatus", "DiagOutcome", "DiagResult", "ExitCode",
    "RunReport", "run_once", "MAX_PER_RUN",
]
