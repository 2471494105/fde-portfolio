"""台账：每轮写一行 `gov_check_run`，把 `verdict` 塞进 `details`。

两条硬约束，写在这里是因为违反它们都不会立刻报错：

1. **台账写在业务事务之外。** `runlog.record()` 自己开连接，不能塞进 `runner` 的
   `conn` 事务里——否则 `dry_run` 的 `rollback()` 会把台账一起回滚，
   演练就变成「没留痕」，下一页看台账的人以为这轮根本没跑。
2. **写失败不许静默。** 本模块不吞异常；`runner` 收到异常后必须把它写进
   `RunReport.note` 并把退出码升成 `BUG`。吞掉它，autodiag 自己就成了新的静默源。

`verdict` 为什么塞 `details` 而不加列：`gov_check_run.status` 的 CHECK 是
`('ok','warn','fail','error')`，`error` 会把 env 与 bug 混成一个。塞 `details.verdict`
零 DDL、现有 4759 行不受影响；只有将来要按 verdict 做聚合统计时，才值得加迁移，
而且那也应该先写视图，不是先改表。
"""

from __future__ import annotations

from app.autodiag.contract import SELF_CHECK_ID

# 归因 → 台账状态。`gov_check_run.status` 只认这四个值。
#
# `env` / `bug` / `no_device` 都映射到 `error` 或 `warn`，区别写在 `details.verdict`：
# 台账四值回答「这一轮算不算跑成」，verdict 回答「没跑成是谁的事」。
# 硬把它们压成一个维度，就会再次出现「环境没起被记成模型退化」。
#
# `no_device` 为什么单列：事件落不到一台具体设备时，**模型根本没被调用**。
# 把它记成 `model` 是撒谎——模型连反驳的机会都没有。它是能力边界，不是退化。
STATUS_BY_VERDICT = {
    "ok": "ok",
    "no_work": "ok",
    "model": "warn",
    "no_device": "warn",
    "judge": "fail",
    "env": "error",
    "bug": "error",
}


def status_for(verdict: str) -> str:
    """归因 → 台账状态。未知归因直接抛：宁可炸，也不落一个编出来的状态。"""
    try:
        return STATUS_BY_VERDICT[verdict]
    except KeyError:
        raise ValueError(
            f"未知 verdict {verdict!r}；只认 {sorted(STATUS_BY_VERDICT)}"
        ) from None


def record(verdict: str, duration_ms: int, red_count: int = 0,
           details: dict | None = None, dsn: str | None = None,
           check_id: str = SELF_CHECK_ID) -> int:
    """写一行台账，返回 `run_id`。异常不吞——见模块 docstring 第 2 条。

    `check_id` 可覆盖：定期回归用 `autodiag_patrol`，与事件诊断分开记。
    分开的理由不是好看——`alert_sweep` 按 `check_id` 分组判静默，
    两件事混在一行里，其中一件停了查不出来。
    """
    from app.ds import red_items as dsred
    from app.ds import runlog

    payload = {"verdict": verdict}
    payload.update(details or {})
    # 逐项身份（K-20）：这一层是三个调用方的公共入口，规约放这儿，免得每处各写一遍
    # 又各自漂。身份取 `alert_id`（事件诊断）或 `设备#工位`（回归），都拿不到就
    # 如实写「列不出来」——`red_items` 里不许塞 `verdict` 这种整轮只有一个值的字段，
    # 那会把「换了设备红」显示成「同一项持续红」。
    if "red_items" not in payload and "red_items_omitted" not in payload:
        ident = payload.get("alert_id") or (
            f"{payload.get('device')}#{payload.get('target')}" if payload.get("device") else None)
        payload.update(dsred.payload([ident] if (red_count > 0 and ident) else [],
                                     total=max(0, int(red_count))))
    return runlog.record(
        check_id=check_id,
        status=status_for(verdict),
        red_count=max(0, int(red_count)),
        duration_ms=max(0, int(duration_ms)),
        details=payload,
        dsn=dsn or runlog.WRITE_DSN,
    )
