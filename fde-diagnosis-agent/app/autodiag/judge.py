"""纯判定：把一次 agent 运行的 state 翻成五态之一。不调模型、不读写库、不知道"事件"是什么。

按 DOC-152，判定从 IO 里搬出来：原来 `diagnose._to_outcome` 与 `ThreadPoolExecutor`
超时逻辑住在同一个文件，纯函数被线程挡着，只能连超时一起测。现在它可以单测到每一条分支。

这一层只有一件事重要：**不许把失败的运行说成成功**。所以每个出口都必须落到
`DiagStatus` 的某一态，没有「默认 ok」。
"""

from __future__ import annotations

import json

from app.autodiag.contract import HEADLINE_MAX, DiagOutcome, DiagStatus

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
    # 下面四条是 2026-12-11 全池真跑补的：I7 的原话是
    # 「需要两个信息才能开始：\n\n1. 设备编号（形如 CX-101）\n2. 你想做什么——…」
    # ——一句标准的追问，但一个词都不在上面那张表里，于是被记成「模型没下结论」，
    # clarify 题判红。这正是本项目反复在堵的那类错：把规则起作用记成模型不行。
    #
    # 为什么加「才能开始」而不是加「需要」：后者太宽，「需要关注光源寿命」这类
    # 结论也带它，会让真结论被藏进 amber。这四条几乎只出现在「等信息」的句子里。
    "才能开始", "才能判断", "才能诊断", "需要两个信息",
)

# 判「是不是追问」时看结论的前多少字（`to_outcome` 用）。
#
# 依据（2026-12-11 全池真跑，I7 实况）：
#   「需要两个信息才能开始：\n\n1. 设备编号（形如 CX-101）\n2. 你想做什么——…」
# 追问信号在 60 字以内，120 给两倍余量（有的回答会先复述一句用户的话）。
#
# 失效条件：结论先写长段铺垫、追问信号落到 120 字之后——那时会漏判成 OK，
# 若本轮没走 clarify，漏判会让纯追问被标为 usable，单事件巡检会错误返回成功。
CLARIFY_SCAN_CHARS = 120

# 真结论的特征词。和上面同时出现时**算结论**——「缺少标定记录，建议先复标」
# 是一句有用的判断，不该被当成反问藏起来。
#
# 这里只收「判断类」的词（根因/原因/建议/应该/因为），**不收**「排查」「定位」：
# 那两个是动作动词，既能出现在结论里（「建议排查三张表」），也能出现在反问里
# （「请提供发生时间，我好排查」）。收了它们，「请提供时间我好排查」就会被
# 判成结论——这正是加这个函数要堵的那句话。
CONCLUSION_MARKERS = ("根因", "原因", "建议", "应该", "因为")

# 「是不是结论」这一问由谁回答（`DiagOutcome.kind_source` 的取值，封闭四个）。
# 分成四个而不是一个布尔，是因为它们代价完全不同：route 是图给的语义，
# text 是词表猜的，no_intent 是既没语义也没命中、靠默认放行。
# 混成一个「是/否」，就没法回答「这一代还有多少结论其实靠猜」。
KIND_ROUTE = "route"
KIND_NO_EVIDENCE = "no_evidence"
KIND_TEXT = "text"
KIND_NO_INTENT = "no_intent"

# 「才能判断 / 才能诊断 ……」之后的词是**要判断的对象**，不是已经给出的判断。
# 「请提供设备编号，我才能判断原因」因此不能因为出现「原因」就当结论——
# 2026-12-13 用 `to_outcome` 实测复现：这句带「原因」，被 `CONCLUSION_MARKERS`
# 压掉了追问词，判成 usable=True（错）。
# 做法是把每个「才能…」到句末的片段剪掉再查结论词，不改词表本身。
# 失效条件：同一句里既索取又断言（「请提供标定记录，才能确认根因；初步判断光源衰减」）——
# 「初步判断」不在词表里，会落成反问。这两句本来就分不清，宁可降级成 amber。
_ABILITY_CUT = ("才能",)


# 零工具时用它判「正文像不像在问人」。收到「吗/呢」是因为这两字几乎只出现在问句；
# 只在**一次工具都没调**时看它们，正常结论里出现问号不会被这条碰到。
_ASK_FORM = ("？", "?", "吗", "呢", "请提供", "请告知", "请补充", "请告诉我", "还缺")


# 超长标题可以在哪些字上断。只收**句内**停顿，不收句号——句号上面已经切过了。
_PAUSE_MARKS = "，,、：: "


def headline_of(text: str, limit: int = HEADLINE_MAX) -> str:
    """从结论全文里取第一句能当标题的话。

    取第一个非空行，再按中文句号/换行切成第一句。不自己概括——
    概括就是第二次生成，等于凭空造结论。

    超长时优先断在句内停顿上，断不了才硬切；**两种都补「…」**。
    原先直接 `s[:limit]` 的毛病不是丢了字，是丢得看不出来：中控台第一眼
    看到的标题末尾没有省略号，读的人会以为那句话本来就说完了，而实际
    被砍掉的可能正是"因此建议先复标"这种落点。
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
        if len(s) <= limit:
            return s
        room = limit - 1  # 给省略号留一位，标题总长仍不超过 limit
        cut = max(s.rfind(ch, 0, room) for ch in _PAUSE_MARKS)
        # 停顿落在前半段就以它断句：再短就不像原来那句话了，等于换了个标题。
        # 这个一半是取舍不是标准——短于一半的标题读者已经认不出原句。
        if cut >= room // 2:
            return s[:cut] + "…"
        return s[:room] + "…"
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
    # 结论词只在「才能…」之前算断言：之后的词是要判断的对象（见 `_ABILITY_CUT`）。
    cut = len(s)
    for k in _ABILITY_CUT:
        i = s.find(k)
        if i >= 0:
            cut = min(cut, i)
    return not any(m in s[:cut] for m in CONCLUSION_MARKERS)


def _result_failed(result) -> bool:
    """工具那一次是不是报了错。

    `_payload` 的形状是 `[参数指纹] {json}`，错误在 json 里（`{"error": "..."}`）。
    先剥指纹再 parse；被截断、解析不了时退回字符串判 `"error"`——
    宁可把一次成功误判成失败（人看一眼台账就能排除），也不要放过一次失败
    （那会把「QMS 没起」记成「模型不会建单」，正好是本项目最忌讳的那类错归因）。
    """
    s = str(result or "").strip()
    if not s:
        return False
    brace = s.find("{")
    body = s[brace:] if brace >= 0 else s
    try:
        doc = json.loads(body)
    except Exception:  # noqa: BLE001 — 被裁断的 JSON 是常态，不是异常
        return '"error"' in s
    return isinstance(doc, dict) and bool(doc.get("error"))


def tool_calls_of(state: dict) -> list[dict]:
    """搬出这一轮真发起过的工具调用：`{"name", "arguments", "failed"}`。**只搬运，不判定。**

    **为什么读 `evidence` 而不是 `messages`**（2026-12-11 真跑推翻第一版）：
    `build.run` 返回的 state 里 `messages` 只剩当前这一轮 intake 加的那条 user——
    assistant 的 `tool_calls` 和 tool 消息都不在里面（实测 n_msgs=1）。
    按 messages 抽，结果恒为「一条调用都没有」，`action` 题据此会**恒判红**，
    而那种红在台账上与「真没建单」长得一模一样。
    `evidence` 是 act 节点逐条 append 的（`{"tool","args","sig","result",...}`），
    `args` 已经是解析好的 dict，正好是 `_is_write_call` 要的形状。

    `failed` 只表示"那一次工具调用结果里有 error"，算不算环境问题由调用方定——
    在这一层下结论，就等于悄悄把 env 和 model 混成一件事。
    """
    out: list[dict] = []
    for ev in state.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        name = str(ev.get("tool") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "arguments": ev.get("args") or {},
            "failed": _result_failed(ev.get("result")),
        })
    return out


def to_outcome(state: dict, elapsed: float) -> DiagOutcome:
    """把 agent 的 state 翻成五态。判据顺序是有意的，别调换。

    顺序的理由：护栏 > 有没有字 > 是不是结论。
    - 先看 `blocked`：被拦下的结论即使有全文也不能用。
    - 再看 `final_text` 是否为空：跑完没字等于没答。
    - 最后看像不像反问：有字、没被拦、没超时，但只是「还缺一个设备编号」。
    """
    final_text = state.get("final_text") or ""
    # run() 返回的是**原始 state**，引用统计的键叫 `cite_stats`；
    # `cite` 是 result_event() 的出口名。两个都认，因为测试里注入的 state
    # 走的是 result_event 的形状（2026-12-11 真跑暴露：只读 cite 拿到空 dict，
    # 页面上「引用未回传」看着像是模型没给，其实是键名读错了）。
    cite = state.get("cite_stats") or state.get("cite") or {}
    blocked = state.get("blocked") or []
    trace_id = state.get("trace_id") or ""
    # 工具调用一次算清，四条出口都带走。漏带一处的后果是那条出口
    # 「一条调用都没有」——`action` 题会因此凭白判红，而红在页面上
    # 和"真没建单"长得一样。
    calls = tool_calls_of(state)

    # 先看护栏：被拦下的结论即使有全文也不能用（B-09 / C-33 那类「授权 ≠ 确认」）。
    if blocked:
        return DiagOutcome(
            status=DiagStatus.BLOCKED,
            headline=f"结论被护栏拦下（{len(blocked)} 条），不可用",
            final_text=final_text, cite=cite, trace_id=trace_id,
            elapsed_s=elapsed, blocked=list(blocked), tool_calls=calls,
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
            tool_calls=calls,
        )

    # 有字但不一定是结论：真跑里 agent 会把自动任务的 prompt 当成用户提问，
    # 回一句「还缺一个设备编号」。这句话非空、没被拦、没超时，但它是反问。
    #
    # 判的是**前一段**而不是 headline：headline 在冒号处就切断了
    # （I7 实测 headline 是「需要两个信息才能开始：」，而"设备编号"在冒号之后）。
    # 只看 headline 等于让标点决定"是不是追问"。
    #
    # 三条判据按代价从低到高排，前一条成立就不再往下猜：
    # 1) 这轮终点自己声明是追问——契约，不猜。`ask_user` 出口写 `terminal=clarify`；
    #    `intent=="clarify"` 保留为兜底，因为旧 state（改动前落盘的会话）没有 terminal。
    # 2) 诊断意图 + 零工具调用 + 正文在问人——结构事实，不猜；
    # 3) 关键词词表——猜，结果要标成 `text` 好数。
    intent = str(state.get("intent") or "").strip()
    scan = final_text[:CLARIFY_SCAN_CHARS]

    def _clarify(kind: str) -> DiagOutcome:
        return DiagOutcome(
            status=DiagStatus.INSUFFICIENT,
            headline=f"agent 反问未下结论：{head}",
            final_text=final_text, cite=cite, trace_id=trace_id,
            elapsed_s=elapsed,
            error="insufficient_input: 需要补充信息，未给判断",
            tool_calls=calls, kind_source=kind,
        )

    if intent == "clarify" or str(state.get("terminal") or "").strip() == "clarify":
        return _clarify(KIND_ROUTE)
    # 2) 一次工具都没调，却在问人，这不是诊断。
    #    依据：基线 `report_20261212_2324_5e4874a.json` 的 16 条 diagnose 题
    #    全部发起过工具调用（calls 非空 16/16）；所以这条在现行题集上零代价。
    #    失效条件：将来出现「零工具但结论成立」的题（例如把数据整段贴进 prompt），
    #    那时正文里带问号的真结论会被降级——降级方向是 amber，不是假绿。
    if not calls and any(m in scan for m in _ASK_FORM):
        return _clarify(KIND_NO_EVIDENCE)
    # 3) 词表兜底：模型在图内（intent=diagnose）自行反问时，这是唯一的信号。
    if looks_like_clarification(scan):
        return _clarify(KIND_TEXT)

    return DiagOutcome(
        status=DiagStatus.OK, headline=head, final_text=final_text,
        cite=cite, trace_id=trace_id, elapsed_s=elapsed, blocked=[],
        tool_calls=calls,
        # 有 intent 说明图判过这一轮是诊断；没有就是调用方没给，靠默认放行——两者要分开。
        kind_source=KIND_ROUTE if intent else KIND_NO_INTENT,
    )
