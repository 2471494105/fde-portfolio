"""最小可用的 Saga 执行器：正向按序执行，失败逆序补偿。

为什么单独做一层，而不是把补偿写进工具函数
------------------------------------------
工具函数只知道自己那一步成没成，不知道「前面已经写了几步、要不要撤」。补偿是
**流程级**动作，必须有一个知道全局顺序的组件来逆序执行。

为什么不放进 app/graph/
----------------------
`app/graph/` 里的 nodes/policy/io/compose 都在 `meta.py` 的 BEHAVIOR_FILES 里，
动一行 `code_hash` 就换代，27 条基线与 k=3 的 100% 全部作废。补偿是**新增**的
编排层，天然属于 `app/workflow/`，不该进那批文件。这也是它能零代价落地的前提。

三条硬约束（写死在代码里，不靠自觉）
----------------------------------
1. 补偿**必须逆序**，且只补偿真正执行成功的步骤。
2. 补偿失败**不得静默**：整条 Saga 标 BLOCKED、交人，不假装回滚成功。
   静默的补偿失败比不补偿更糟——它会让人以为已经撤干净了。
3. 不可补偿的副作用步骤（`IRREVERSIBLE`）**只能排在最后**；不是最后就拒绝启动。
   这一条把「做不了补偿的动作不许自动生效」从口头约定变成运行时检查。

不在本层做的事
--------------
- 不做持久化编排（那是 Temporal / DBOS 的活）。进程崩了，本层保不住状态，
  只能靠 ledger 事后对账。这是刻意的边界，见项目 README 的「已知边界」。
- 不做重试。重试策略属于 step 自己（工具层已经有超时与幂等），引擎只负责
  「失败了要不要撤」。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol


class SideEffect(Enum):
    """一步的副作用形态。决定它是否参与补偿、允许排在哪个位置。"""

    NONE = "none"                  # 只读：无需补偿，任意位置
    COMPENSATABLE = "compensatable"  # 有副作用且有逆操作：任意位置
    IRREVERSIBLE = "irreversible"  # 有副作用且无逆操作：**只能最后一步**


@dataclass
class StepResult:
    """一步的执行结果。ok=False 时 error 必须能被人读懂。"""

    ok: bool
    value: Any = None
    error: str = ""


class Step(Protocol):
    """步骤协议。实现方只需提供名字、副作用形态与两个方法。"""

    name: str
    side_effect: SideEffect

    def apply(self) -> StepResult: ...

    def compensate(self, applied: StepResult) -> tuple[bool, str]: ...


@dataclass
class SagaOutcome:
    """整条 Saga 的结果。四个列表就是给人看的审计面。"""

    ok: bool
    done: list[str] = field(default_factory=list)     # 正向执行成功的步骤名（按执行序）
    undone: list[str] = field(default_factory=list)   # 补偿成功的步骤名（按补偿序）
    blocked: list[str] = field(default_factory=list)  # 补偿失败的步骤名 —— 非空就要人
    error: str = ""                                   # 首次失败的原因
    ledger: list[dict] = field(default_factory=list)  # 每步一条：正向 / 补偿 / 结果


class SagaConfigurationError(ValueError):
    """步骤编排本身不合法（例如不可补偿步骤不在最后）。启动前就抛，不跑到一半才发现。"""


class Saga:
    """按序执行，失败逆序补偿。

    用法::

        saga = Saga([step_a, step_b, step_c])
        out = saga.run()
        if not out.ok:
            ...  # out.blocked 非空代表有撤不干净的，必须交人

    `on_event` 用于把每一步落进审计（本项目用 JSONL 轨迹），默认不落。
    """

    def __init__(self, steps: list[Step], on_event=None) -> None:
        self.steps = list(steps)
        self._on_event = on_event
        self._validate()

    def _validate(self) -> None:
        """启动前检查：不可补偿的步骤只能在最后。

        为什么是「只能最后」而不是「禁止出现」：有些动作本质上撤不回来（发出去的
        短信、已经通知到人的派工）。硬禁会让人绕过整个框架去调工具；放在最后并
        强制它之后没人依赖它的结果，才是能落地的约束。
        """
        if not self.steps:
            raise SagaConfigurationError("Saga 至少需要一步")
        for i, step in enumerate(self.steps):
            if step.side_effect is SideEffect.IRREVERSIBLE and i != len(self.steps) - 1:
                raise SagaConfigurationError(
                    f"不可补偿的步骤 {step.name!r} 排在第 {i + 1} 位（共 {len(self.steps)} 步）。"
                    "它之后不允许再有步骤——否则失败时前面撤得回来、它撤不回来，"
                    "流程会停在既没完成也没回滚的中间态。"
                )

    def _emit(self, kind: str, name: str, ok: bool, detail: str = "", ms: float = 0.0) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event({"kind": kind, "step": name, "ok": ok, "detail": detail,
                            "ms": round(ms, 1), "ts": round(time.time(), 3)})
        except Exception:
            # 审计失败不能改变业务结论：宁可少一条记录，也不要因为写日志失败把
            # 已经成功的步骤判成失败（那会触发一次不该发生的回滚）。
            pass

    def run(self) -> SagaOutcome:
        out = SagaOutcome(ok=True)
        applied: list[tuple[Step, StepResult]] = []

        for step in self.steps:
            t0 = time.perf_counter()
            try:
                res = step.apply()
            except Exception as exc:  # step 内部炸了，等价于这一步失败
                res = StepResult(ok=False, error=f"{type(exc).__name__}: {exc}")
            ms = (time.perf_counter() - t0) * 1000

            out.ledger.append({"phase": "apply", "step": step.name, "ok": res.ok,
                               "error": res.error, "ms": round(ms, 1)})
            self._emit("apply", step.name, res.ok, res.error, ms)

            if res.ok:
                out.done.append(step.name)
                applied.append((step, res))
                continue

            out.ok = False
            out.error = f"{step.name}: {res.error}"
            self._compensate(applied, out)
            return out

        return out

    def _compensate(self, applied: list[tuple[Step, StepResult]], out: SagaOutcome) -> None:
        """逆序补偿。只读步骤跳过；补偿失败进 blocked，不掩盖。"""
        for step, res in reversed(applied):
            if step.side_effect is SideEffect.NONE:
                continue
            t0 = time.perf_counter()
            try:
                ok, why = step.compensate(res)
            except Exception as exc:
                ok, why = False, f"{type(exc).__name__}: {exc}"
            ms = (time.perf_counter() - t0) * 1000

            # ok=True 但带了说明（例如「幂等命中，不由本轮撤销」）记进 note：
            # 这种「跳过」和「真撤了」在审计上是两件事，混成一个 ok=True 会误导。
            out.ledger.append({"phase": "compensate", "step": step.name, "ok": ok,
                               "error": "" if ok else why,
                               "note": why if ok else "", "ms": round(ms, 1)})
            self._emit("compensate", step.name, ok, why, ms)

            if ok:
                out.undone.append(step.name)
            else:
                out.blocked.append(f"{step.name}: {why}")
