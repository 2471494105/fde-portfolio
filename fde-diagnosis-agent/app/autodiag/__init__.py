"""定时自动诊断（演示件）。

一句话：巡检喊红了之后，自动跑一次根因判断，把结论写回中控台那条事件的旁边。

边界：只读 `gov_alert` 的 `check_red` 活事件，只写自己那一条
（`check_id='autodiag'`），不 import 判据层、不调 `patrol.py`、不改 mock-mes。
详见 Obsidian《定时自动诊断：巡检红了之后自动跑一次根因判断》第七节。
"""

from __future__ import annotations

from app.autodiag.model import DiagStatus, DiagOutcome, DiagResult  # noqa: F401
from app.autodiag.runner import MAX_PER_RUN, RunReport, run_once  # noqa: F401

__all__ = [
    "DiagStatus", "DiagOutcome", "DiagResult",
    "RunReport", "run_once", "MAX_PER_RUN",
]
