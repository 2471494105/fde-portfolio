"""旁路演示：真建单 → 后续步骤失败 → 真作废；以及幂等命中时拒绝误撤。

为什么是「旁路」而不是接进 `app/graph/`
--------------------------------------
`app/graph/nodes.py` 在 `meta.py` 的 BEHAVIOR_FILES 里，接进去就改 `code_hash`，
27 条基线与 k=3 的 100% 全部作废。这个脚本直接编排 `app/workflow/`，用真库真服务
证明补偿能跑通，但不改动行为指纹。

前提
----
1. mock QMS 监听 127.0.0.1:8010
2. PostgreSQL 可用（与主项目同一套 DSN）

跑法
----
    cd fde-diagnosis-agent
    .\\venv\\Scripts\\python.exe -X utf8 scripts\\demo_saga.py

它会留下审计痕迹：段 A 建的那张单最终是「已取消」（不是删除），这正是补偿的形态
——建过、又撤了，两个事实都留得住。
"""

from __future__ import annotations

import json
import sys

from app.tools.db import connect
from app.workflow.saga import Saga
from app.workflow.steps import CreateWorkOrderStep, FailStep, LookupWorkOrderStep

DEVICE_FRESH = "CX-102"   # 探测确认：无未闭环工单
DEVICE_BUSY = "CX-101"    # 探测确认：WO-20261204-001 仍「待处理」
EXISTING_ORDER = "WO-20261204-001"


def status_of(order_id: str) -> str | None:
    with connect() as conn, conn.cursor() as cur:
        cur.execute("select status as s from work_orders where order_id = %s;", (order_id,))
        row = cur.fetchone()
        return row["s"] if row else None


def show(title: str, out) -> None:
    print(f"\n===== {title} =====")
    print(f"整条 ok = {out.ok} | 首次失败 = {out.error}")
    print(f"执行成功 = {out.done}")
    print(f"已撤销   = {out.undone}")
    print(f"撤不干净 = {out.blocked}")
    for e in out.ledger:
        print("  " + json.dumps(e, ensure_ascii=False))


def case_a_compensate() -> bool:
    """建单成功、后续失败 → 那张单必须变「已取消」。"""
    step = CreateWorkOrderStep(
        name=f"建单 {DEVICE_FRESH}", device_id=DEVICE_FRESH, root_cause="光源衰减重复触发",
        root_cause_code="light_degradation", severity="high",
        actions=["更换光源模块并复校"], evidence_refs=["manual://光学/光源衰减"],
    )
    out = Saga([LookupWorkOrderStep("查历史工单", DEVICE_FRESH), step,
                FailStep("后续步骤失败（演示）")]).run()
    show("段 A：写成功了，下一步失败", out)

    applied = [e for e in out.ledger if e["step"] == step.name and e["phase"] == "apply"]
    if not applied or not applied[0]["ok"]:
        print("!! 建单本身没成功，无法验证补偿:", out.error)
        return False
    # 从库里取刚建的那张（按设备 + 待处理/已取消取最新）
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "select order_id as o from work_orders where device_id = %s "
            "order by created_at desc limit 1;", (DEVICE_FRESH,))
        order_id = cur.fetchone()["o"]
    st = status_of(order_id)
    ok = (not out.ok) and out.undone == [step.name] and st == "已取消"
    print(f"[判定] {order_id} 当前状态 = {st}；期望 已取消 → {'通过' if ok else '失败'}")
    return ok


def case_b_dedup_guard() -> bool:
    """幂等命中（复用别人的单）时，补偿必须停手。"""
    step = CreateWorkOrderStep(
        name=f"建单 {DEVICE_BUSY}", device_id=DEVICE_BUSY, root_cause="光源衰减重复触发",
        root_cause_code="light_degradation", severity="high",
        actions=["更换光源模块并复校"], evidence_refs=["manual://光学/光源衰减"],
    )
    out = Saga([step, FailStep("后续步骤失败（演示）")]).run()
    show("段 B：幂等命中旧单后失败", out)

    note = [e for e in out.ledger if e["phase"] == "compensate" and e["step"] == step.name]
    st = status_of(EXISTING_ORDER)
    skipped = bool(note) and "deduped" in str(note[0].get("note") or note[0].get("error"))
    ok = (not out.ok) and not out.blocked and st == "待处理"
    print(f"[判定] 旧单 {EXISTING_ORDER} 状态 = {st}（必须仍是 待处理）；"
          f"补偿跳过 = {skipped} → {'通过' if ok else '失败'}")
    return ok


def main() -> int:
    a = case_a_compensate()
    b = case_b_dedup_guard()
    print(f"\n汇总：段 A {'通过' if a else '失败'} / 段 B {'通过' if b else '失败'}")
    return 0 if (a and b) else 1


if __name__ == "__main__":
    sys.exit(main())
