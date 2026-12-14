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

__all__ = [
    "DiagStatus", "DiagOutcome", "DiagResult", "ExitCode",
    "RunReport", "run_once", "MAX_PER_RUN",
]

# PEP 562 按需转发（2026-12-14）：不再在包导入时就把 runner 及五个 IO 模块一起拉进来。
#
# 起因是评测层要调 `app.autodiag.judge.to_outcome` 做出口状态轴：只要 import 这个包，
# 原来的 eager 转发就会把 `sink/probe/sample/source/ledger` 一并带进评测闭包，
# 于是「改一次落盘格式」也会被轴完整性闸要求登记——它根本不改任何一条 verdict。
# 转发表逐项对应原来那两行 import，对外契约不变：包外仍然只走这些名字。
_EXPORTS = {
    "DiagOutcome": ("app.autodiag.contract", "DiagOutcome"),
    "DiagResult": ("app.autodiag.contract", "DiagResult"),
    "DiagStatus": ("app.autodiag.contract", "DiagStatus"),
    "ExitCode": ("app.autodiag.contract", "ExitCode"),
    "MAX_PER_RUN": ("app.autodiag.runner", "MAX_PER_RUN"),
    "RunReport": ("app.autodiag.runner", "RunReport"),
    "run_once": ("app.autodiag.runner", "run_once"),
}

# 失效条件：有人靠 `dir(app.autodiag)` 或读模块 `__dict__` 枚举导出名。
# 那时这些名字只在第一次访问后才出现，枚举会漏——改成 `__all__` 驱动的静态检查。
def __getattr__(name):
    try:
        mod_name, attr = _EXPORTS[name]
    except KeyError:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        ) from None
    from importlib import import_module

    value = getattr(import_module(mod_name), attr)
    globals()[name] = value  # 缓存：后续访问不再走 __getattr__
    return value
