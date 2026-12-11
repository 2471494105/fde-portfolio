"""诊断：调 agent 跑一轮，把「跑成什么样」如实翻成四态之一。

这一层只有一件事重要：**不许把失败的运行说成成功**。
所以 `agent_diagnose` 的每个出口都必须落到 `DiagStatus` 的某一态，
没有「默认 ok」。

硬上限的局限（写在这里，因为它影响怎么讲）
------------------------------------------
超时用 `ThreadPoolExecutor` + `future.result(timeout=)`，超时后
`shutdown(wait=False)`：主流程不再等，**但那条线程会继续跑到自己结束**——
Python 没有杀掉线程的手段。这是有意的取舍：

- 进程是 `--once` 形态，跑完就退出，残留线程随进程一起没；
- 如果为了「真能中断」改成子进程，就要处理 agent 的 psycopg 连接、
  checkpointer 单例、trace 文件句柄的跨进程问题，代价远大于收益。

所以这条闸保证的是「不会无限等」，不是「立刻停止消耗」。要真中断，
得换 subprocess 形态，那时再改。
"""

from __future__ import annotations

import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from app.autodiag.model import (
    DiagOutcome,
    DiagStatus,
    headline_of,
    looks_like_clarification,
)

# 单次诊断的硬上限（秒）。
# 依据：基线报告 report_20261204_2241 的 27 条批量合计 340.1 s，单条约 12.6 s；
#       60 s 是它的约 4.7 倍，够覆盖冷启动、慢查询与一次护栏回环。
# 失效条件：单条 prompt 变长（比如带上整批 362 行）、模型换到更慢的档、
#           或预算上限（单轮 300 s）被调小——任一条发生都要回来重算这个值，
#           并且同步 LOCK_TTL_S。
DIAG_TIMEOUT_S = 60.0


def _invoke(msg: str) -> dict:
    """真调 agent。单独成函数，好让测试只替换这一层。"""
    from app.graph.build import run

    return run(msg, thread_id=None, trace_run=True)


def _to_outcome(state: dict, elapsed: float) -> DiagOutcome:
    """把 agent 的 state 翻成五态。判据顺序是有意的，别调换。"""
    final_text = state.get("final_text") or ""
    # run() 返回的是**原始 state**，引用统计的键叫 `cite_stats`；
    # `cite` 是 result_event() 的出口名。两个都认，因为测试里注入的 state
    # 走的是 result_event 的形状（2026-12-11 真跑暴露：只读 cite 拿到空 dict，
    # 页面上「引用未回传」看着像是模型没给，其实是键名读错了）。
    cite = state.get("cite_stats") or state.get("cite") or {}
    blocked = state.get("blocked") or []
    trace_id = state.get("trace_id") or ""

    # 先看护栏：被拦下的结论即使有全文也不能用（B-09 / C-33 那类「授权 ≠ 确认」）。
    if blocked:
        return DiagOutcome(
            status=DiagStatus.BLOCKED,
            headline=f"结论被护栏拦下（{len(blocked)} 条），不可用",
            final_text=final_text, cite=cite, trace_id=trace_id,
            elapsed_s=elapsed, blocked=list(blocked),
        )

    # 再看有没有结论：跑完了但 final_text 为空，等于没答。
    head = headline_of(final_text)
    if not head:
        return DiagOutcome(
            status=DiagStatus.ERROR,
            headline="跑完了但没有结论（final_text 为空）",
            final_text=final_text, cite=cite, trace_id=trace_id,
            elapsed_s=elapsed,
            error=f"stop_reason={state.get('stop_reason') or '?'}",
        )

    # 有字但不一定是结论：真跑里 agent 会把自动任务的 prompt 当成用户提问，
    # 回一句「还缺一个设备编号」。这句话非空、没被拦、没超时，但它是反问。
    if looks_like_clarification(head):
        return DiagOutcome(
            status=DiagStatus.INSUFFICIENT,
            headline=f"agent 反问未下结论：{head}",
            final_text=final_text, cite=cite, trace_id=trace_id,
            elapsed_s=elapsed,
            error="insufficient_input: 模型要求补充信息，未给判断",
        )

    return DiagOutcome(
        status=DiagStatus.OK, headline=head, final_text=final_text,
        cite=cite, trace_id=trace_id, elapsed_s=elapsed, blocked=[],
    )


def agent_diagnose(msg: str, timeout: float = DIAG_TIMEOUT_S,
                   invoke=None) -> DiagOutcome:
    """跑一次诊断。任何异常/超时都变成 outcome，**不往外抛**。

    不往外抛的理由：调用方要写回一条「诊断没成功」的事件，而不是让整个脚本
    崩掉、库上什么都不留（B-06 的镜像问题——崩溃等于没有记录）。
    """
    fn = invoke or _invoke
    t0 = time.time()
    ex = ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(fn, msg)
    try:
        state = fut.result(timeout=timeout)
    except FutureTimeout:
        return DiagOutcome(
            status=DiagStatus.TIMEOUT,
            headline=f"诊断超时 {timeout:.0f}s，没有结论",
            elapsed_s=time.time() - t0,
            error=f"timeout>{timeout:.0f}s",
        )
    except Exception as exc:  # noqa: BLE001 — 任何失败都要落成一条可读的记录
        return DiagOutcome(
            status=DiagStatus.ERROR,
            headline=f"诊断失败：{type(exc).__name__}",
            elapsed_s=time.time() - t0,
            error=traceback.format_exc(limit=3),
        )
    finally:
        # wait=False：不等那条线程。见模块 docstring 的局限说明。
        ex.shutdown(wait=False, cancel_futures=True)
    return _to_outcome(state, time.time() - t0)
