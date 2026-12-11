"""自动诊断的结论形状：五态、一张标题、一份可追溯的痕迹。

为什么不是四态（2026-12-11 真跑改的）
------------------------------------
第一版写的是四态（ok / error / timeout / blocked），并且断言「穷尽」。
当天真跑一轮就推翻了：agent 拿到「判据 defect_fields 报了 5 行」这句话，
把 prompt 当成用户在提问，回了一句 **「还缺一个设备编号」**。

系统没坏（不是 error）、没超时（不是 timeout）、没被护栏拦（不是 blocked），
`final_text` 也非空——按当时的判定会落成 `ok`，中控台上就是一条看起来
跑完了的诊断，内容却是一个反问。这是「分母为 0 的绿灯」同一个错换个方向。

所以加第五态 `insufficient`。它回答的是四态回答不了的那个问题：
**跑通了，但没给结论，因为它在等人补输入。**

- `ok`           跑完，有结论，引用有数字
- `error`        抛异常。**结论不可用**
- `timeout`      撞了硬上限。同样不可用
- `blocked`      跑完但被护栏拦下（`blocked` 非空）
- `insufficient` 跑完但只是反问/要东西，没下判断

`FORBIDDEN_PHRASES` 把「不许写成无异常」变成可测的：非 ok 态的 headline
出现这些词，单测直接红。它不是文案规范，是防止假绿的闸。

标题为什么限制 120 字
---------------------
中控台事件列表那一列渲染的是 `a.title` 全文（`console.html:710`），
单元格宽度固定，超过会被 CSS 截掉。截断这件事必须发生在写库前，
让库里那条标题本身就是完整的短句，而不是靠页面 ellipsis 掩盖一段写了一半的话。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

# 标题上限：中控台事件列表单元格宽度决定的（console.html:710 渲染 a.title 全文）。
# 失效条件：中控台改成多行/可展开视图时，这个值可以放宽。
TITLE_MAX = 120

# headline（结论第一句）的上限：它要嵌进标题，和「哪台设备 · 哪个判据」拼在一起，
# 所以只能占标题的一半左右，剩下的留给「谁的事」。
HEADLINE_MAX = 60

# 哪些词在非 ok 态出现就等于假绿。全部小写比较。
FORBIDDEN_PHRASES = ("无异常", "未见异常", "一切正常", "没有问题", "无问题")

# 反问/要东西的特征词：出现这些，说明模型在等人补输入，不是在下结论。
#
# **不收「缺少」**：2026-12-11 第三次真跑就栽在这——结论写的是
# 「缺陷记录写入侧缺少字段级校验」，一句正经诊断，被「缺少」判成了反问，
# 一条真结论被降级成 amber。描述性的「缺少 X」和索取性的「还缺 X」不是一回事，
# 所以这里只留索取句式的词。
CLARIFY_MARKERS = (
    "还缺", "请提供", "请补充", "请告诉我", "请告知", "麻烦提供", "需要你", "需要知道", "能否提供",
)

# 真结论的特征词。和上面同时出现时**算结论**——「缺少标定记录，建议先复标」
# 是一句有用的判断，不该被当成反问藏起来。
#
# 这里只收「判断类」的词（根因/原因/建议/应该/因为），**不收**「排查」「定位」：
# 那两个是动作动词，既能出现在结论里（「建议排查三张表」），也能出现在反问里
# （「请提供发生时间，我好排查」）。收了它们，「请提供时间我好排查」就会被
# 判成结论——这正是加这个函数要堵的那句话。
CONCLUSION_MARKERS = ("根因", "原因", "建议", "应该", "因为")


class DiagStatus(str, Enum):
    """五态。加第六个之前先想清楚它回答的是哪个已有状态回答不了的问题。"""

    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    BLOCKED = "blocked"
    INSUFFICIENT = "insufficient"


@dataclass
class DiagOutcome:
    """一次诊断本身的产出（还不知道它属于哪条事件）。"""

    status: DiagStatus
    headline: str
    final_text: str = ""
    # cite 是 agent 自报的引用统计（cite_hit / cite_qty / cite_cover 等）。
    # 原样带出去，不在这一层重新算——B-09：诊断不另造一套引用口径。
    cite: dict = field(default_factory=dict)
    trace_id: str = ""
    elapsed_s: float = 0.0
    error: str = ""
    blocked: list = field(default_factory=list)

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

        只有 red / amber 两档，是表结构决定的（014_alerts.sql:18）。
        """
        return "red" if self.outcome.usable else "amber"


def headline_of(text: str, limit: int = HEADLINE_MAX) -> str:
    """从结论全文里取第一句能当标题的话。

    取第一个非空行，再按中文句号/换行切成第一句。不自己概括——
    概括就是第二次生成，等于凭空造结论。
    """
    for line in (text or "").splitlines():
        # 两端的 markdown 记号一起剥：只在左边剥会把 `**结论**` 的右半边留在标题里，
        # 标题要能直接进页面，不能带半个加粗符。
        s = line.strip().strip("#>*- ").strip()
        if not s:
            continue
        for sep in ("。", "；", "！", "？"):
            i = s.find(sep)
            if i > 0:
                s = s[:i]
                break
        return s[:limit]
    return ""


def assert_not_false_green(outcome: DiagOutcome) -> None:
    """非 ok 态的 headline 不许写成「没问题」。

    放在写库前的调用链上（runner 调），也在单测里直接钉住。
    抛 ValueError 而不是 log：假绿一旦写进库，中控台就有一行看起来正常的记录，
    事后没法区分「真没问题」和「没跑成」。
    """
    if outcome.status is DiagStatus.OK:
        return
    low = (outcome.headline or "").lower()
    for bad in FORBIDDEN_PHRASES:
        if bad in low:
            raise ValueError(
                f"状态 {outcome.status.value} 的结论写成了「{bad}」；"
                "跑挂/超时/被拦都不得落成「无异常」"
            )


def looks_like_clarification(headline: str) -> bool:
    """这句话是在下结论，还是在等人补输入。

    启发式，宁可漏判。漏判的后果是多一条看起来像结论的反问（amber 也拦不住，
    只能靠 prompt 治）；误判的后果是把一句有用的判断藏进 amber 里，人得点开
    才知道——后者更贵，所以加了 `CONCLUSION_MARKERS` 兜底：
    「缺少标定记录，建议先复标」同时命中两边，按**结论**处理。
    """
    s = (headline or "").strip()
    if not s:
        return False
    if not any(m in s for m in CLARIFY_MARKERS):
        return False
    return not any(m in s for m in CONCLUSION_MARKERS)
