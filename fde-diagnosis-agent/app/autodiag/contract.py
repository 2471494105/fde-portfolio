"""形状、身份、上限、退出码：谁都依赖它，它不依赖任何 autodiag 模块。

按 DOC-152 第三节，这里只放四类东西：

1. **身份**：`SELF_CHECK_ID` 与 `KEY_PREFIX`。原来长在 `source.py`（读路径）里，
   `sink.py`（写路径）要 import 读路径才能拿到——方向反了。身份不属于读也不属于写。
2. **形状**：五态与两次数据类（`DiagOutcome` / `DiagResult`）。
3. **上限**：`TITLE_MAX` / `HEADLINE_MAX`。展示约束，不是判定约束。
4. **退出码**：`ExitCode`。原来散落在 `runner` 的字面量里。

放第五类东西（SQL、判定、IO）就说明位置错了——那些属于 adapter 与 `judge`。

为什么是五态而不是四态：见 `model.py` 历史注释（保留在 `judge.py` 的 `to_outcome`
文档里），一句话是「跑通了但没下结论」需要一个自己的状态，否则反问会被记成成功。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum

# 自己的 check_id。写事件、挑候选、写台账三处都用它，只在这里定义一次。
SELF_CHECK_ID = "autodiag"

# dedup_key 前缀。`'autodiag:'` 是 9 个字符——`sink` 曾用 `substr(dedup_key, 10)`
# 做孤儿清理，那个魔数随 `close_orphans` 一起删了；现在只剩拼 key 这一个用途。
KEY_PREFIX = "autodiag:"

# 标题上限：中控台事件列表单元格宽度决定的（console.html 渲染 a.title 全文）。
# 失效条件：中控台改成多行/可展开视图时，这个值可以放宽。
TITLE_MAX = 120

# headline（结论第一句）的上限：它要嵌进标题，和「哪台设备 · 哪个判据」拼在一起，
# 所以只能占标题的一半左右，剩下的留给「谁的事」。
HEADLINE_MAX = 60


class DiagStatus(str, Enum):
    """五态。加第六个之前先想清楚它回答的是哪个已有状态回答不了的问题。"""

    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    BLOCKED = "blocked"
    INSUFFICIENT = "insufficient"


class ExitCode(IntEnum):
    """退出码。与 `check_eval.py`「0 ok / 1 红 / 2 没测成 / 3 拒跑」同一套语义。

    `REFUSED` 与 `BUG` 必须分开：环境没起（连不上库、服务没开）是拒跑，
    代码自身异常才是 bug。混成一个码，人分不清该去修环境还是修代码。
    """

    OK = 0
    NEEDS_HUMAN = 1
    BUG = 2
    REFUSED = 3


@dataclass
class DiagOutcome:
    """一次诊断本身的产出（还不知道它属于哪条事件）。"""

    status: DiagStatus
    headline: str
    final_text: str = ""
    # cite 是 agent 自报的引用统计，形状见 `claims._new_stats()`
    # （`qty` 分母 / `cited_ok` 成立数 / `path_ok` 走字段路径 …）。
    # 别照着旧称 `cite_hit / cite_qty / cite_cover` 写聚合——真 stats 里没有这几个键，
    # 读出来的永远是 0，而"0 条成立"和"没读到"在页面上长得一样。
    # 原样带出去，不在这一层重新算——B-09：诊断不另造一套引用口径。
    cite: dict = field(default_factory=dict)
    trace_id: str = ""
    elapsed_s: float = 0.0
    error: str = ""
    blocked: list = field(default_factory=list)
    # 这一轮真发起过的工具调用，来自 `judge.tool_calls_of(state["evidence"])`：
    # `{"name": str, "arguments": dict（已是解析后的参数）, "failed": bool}`。
    #
    # 为什么必须是 field 而不是在 runner 里再读一次 state：
    # `DiagOutcome` 是"一次诊断"的唯一出口；只在出口外面能取得的东西，
    # 第二个消费者就得自己再读一遍图——那是第二份真相。
    #
    # 放最后并带默认值：位置构造（`DiagOutcome(status, headline)`）不受影响。
    tool_calls: list = field(default_factory=list)
    # 「是不是结论」这一问，是谁回答的。取值是封闭的四个（`judge.KIND_*` 常量）：
    #   route       图已经定为追问（intent=clarify），不靠字面
    #   no_evidence 诊断为意图、但一次工具都没调、正文又在问人 → 不算诊断
    #   text        只靠关键词猜（词表命中）
    #   no_intent   调用方没给 intent，词表也没命中，靠默认放行
    # 空串表示这一问没发生（被护栏拦下 / 没字 / 超时），不是"判过且通过"。
    #
    # 为什么要留这个字段：改之前所有出口都只有一个词（status），读的人分不清
    # 「图说这是追问」和「猜这是追问」。前者是契约，后者是启发式，混在一起
    # 就没法数「还有多少条结论其实靠猜」。这个数只落表、不改判据。
    kind_source: str = ""

    @property
    def usable(self) -> bool:
        """结论能不能被人当依据。blocked 的结论被护栏否过，不算。"""
        return self.status is DiagStatus.OK


@dataclass
class DiagResult:
    """写进事件之前，把「结论」和「它属于谁」拼起来的完整对象。"""

    target_dedup_key: str
    target_check_id: str
    target_title: str
    outcome: DiagOutcome
    # 从判据样本 join 出来的那台设备，以及「它哪来的」。
    # 空字符串表示没落上——那时 outcome 一定是 insufficient，不会装成诊断完成。
    device: str = ""
    device_evidence: str = ""

    @property
    def severity(self) -> str:
        """能用的结论报红（要人动），不能用的报黄（要人看为什么不能用）。

        只有 red / amber 两档，是表结构决定的（mock-mes `014_alerts.sql` 的 CHECK）。
        """
        return "red" if self.outcome.usable else "amber"
