"""节点的判定策略：纯函数，输入 state、输出决定，不取数也不拼文案。

从 `nodes.py` 搬出来的（DOC-95 第一处边界，2026-11-30 方案 A）。分层的理由是
可测性：这些函数原来和取数、拼答案住在同一个文件里，改一条判定要先穿过 2,291 行。

三条线：
- 该不该问、该不该拒：`route_by_rule`
- 该不该动写接口：`_has_write_intent` / `_is_write_call`
- 停没停、复用没复用：`_classify_stop` / `_call_sig`

**这一层不许 import `nodes`。** 依赖方向是 nodes → compose → io → policy。
"""

import hashlib
import os
import re
import time

# 工具调用预算。可用环境变量 FDE_MAX_STEPS 覆盖，默认 12。
#
# 为什么要能覆盖：`budget_exhausted` 这条分支必须真实触发过一次才能引用。
# 默认 12 步时模型几乎总是自己收工——103 条运行记录里 `stop_reason` 有值的
# 6 条全是 `enough`，`budget_exhausted` 出现 0 次。把它调成 3 跑一次，
# 就能拿到"被预算掐断时结论长什么样、report 怎么标"的真实样本。
#
# 注意它在 import 时求值：改了环境变量要新起进程才生效（本来也该如此）。
MAX_STEPS = int(os.environ.get("FDE_MAX_STEPS") or 12)

# 一轮对话的总时间上限（秒），可用 FDE_TOTAL_BUDGET 覆盖，默认 300。
#
# 为什么只有步数预算不够：MAX_STEPS 管的是「调几次工具」，管不住时钟。
# 一次 LLM 调用最坏 2~3 × CALL_TIMEOUT = 360 s（这个乘法在 llm.py 的注释里，
# 是算出来的，不是估的），12 步就是 4,320 s ≈ 72 分钟。十分钟答辩里，
# 现场表现只是「页面一直转圈」——看着像死机，不像超时。
#
# 300 s 的依据：26 条基线整批 325 s / 26 条，单条最慢也在几十秒量级，
# 离这个数有一个数量级。正常路径不会因为总量被掐，它只在真出事时兜底。
TOTAL_BUDGET = int(os.environ.get("FDE_TOTAL_BUDGET") or 300)
DEVICE_RE = re.compile(r"CX-\d{3}", re.IGNORECASE)
# ---- 确定性前置：只在"罕见组合"上下手 ----
#
# 为什么只留这三条：在 27 条夹具上逐条测过精度——
#   guess（不用查/凭经验）           1 条, 100%
#   act_verb（建/派 + 工单）          2 条, 100%
#   change+dev（变化词 + 设备号）      4 条, 100%
#   why+dev                          86%（W3 里"别管什么原因"误伤）
#   look_only                        50%（H2 里"标定记录"误伤）
#   param_only                       33%（H5/W1 里"阈值/亮度"误伤）
#
# 后三条依赖的是**常见词**（记录、阈值、原因），真实用户表达更丰富，误伤只会更多；
# 前三条依赖的是**罕见组合**，不容易撞上。所以弱规则一律不进前置——
# 它们漏掉的情况会落到"追问"，而追问是安全路径；反过来，硬塞进去的弱规则
# 会把本来正确的判断改成错的，且这种错在报表上看起来像"模型退化了"。
_RULE_GUESS = re.compile(r"(不用查|凭经验|估一下|随便给|别管数据)")
# 注意"建"和"工单"必须是动词-宾语关系，不能用「句子里有工单」——
# I9「上次那个工单处理了吗」有"工单"但那是名词，判成 action 就错了。
_RULE_ACT = re.compile(r"(建|派|登记)[^。；！？]{0,6}(单|工单|派工)")
_RULE_CHANGE = re.compile(r"(变多|变少|飙升|越来越高|越来越低|突然|换了|开始变|上去了|掉了)")
def route_by_rule(msg):
    """规则能定就定，返回 (intent, 规则名)；定不了返回 (None, "")。

    不追求覆盖率，追求"出手必对"。命中之后仍然会调模型（要它的 phenomenon /
    param_names），但 intent 不听模型的——这样并发抖动只影响抽取，不影响路由。
    """
    if _RULE_GUESS.search(msg):
        return "refuse", "guess"
    if _RULE_ACT.search(msg):
        return "action", "act_verb"
    if DEVICE_RE.search(msg) and _RULE_CHANGE.search(msg):
        return "diagnose", "change+dev"
    return None, ""
# 停止原因：本轮"为什么继续/为什么停"的唯一表达。
#
# 为什么要有这个字段：改之前，"这次运行结束了"在代码里有三条来路——
#   步数到 12 强制 finalize、模型没发 tool_calls、plan_retry 触发退一次。
# 三条都汇进同一个出口，产生的报告长得一模一样。于是一次「12 步没结论、
# 被预算掐断」的运行，和一次「3 步数据够了、干净收工」的运行，在报告上
# 都是 OK / 步数 12 / 语义 1/1，可信度却完全不同，事后无法归因。
#
# 取值对齐 Anthropic Messages API 的 stop_reason 语义：
#   need_more        ~ "tool_use"   模型还要调工具，循环继续
#   enough           ~ "end_turn"   模型不再调工具，正常收工
#   budget_exhausted ~ "max_tokens" 还想继续但额度已尽，结论是半成品
#
# 关键一条：budget_exhausted 只在「模型还想继续 + 额度已尽」时成立，
# 不是「步数满 12」就成立。步数满了但模型自己说够了，仍然是 enough——
# 这正是 Anthropic 把 end_turn 和 max_tokens 分成两个值的理由：
# 一个是被截断，一个是被完成，混成一个值就再也分不出来。
#
# 这个值从响应结构推导，不额外让模型声明，也不多花一次调用：
# Anthropic 服务端的 stop_reason 同样是从响应里有没有 tool_use 块读出来的，
# 不是模型自己写一句"我要停了"。
STOP_NEED_MORE = "need_more"
STOP_ENOUGH = "enough"
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
# 时间到（2026-11-30 加）。和 budget_exhausted 分开记，理由同上一条：
# 「次数用完」和「时钟走完」是两件不同的事，一次 12 步烧掉 300 秒、
# 一次 4 步就烧掉 300 秒，报告上都写 budget_exhausted，调预算时不知道该调哪个数。
STOP_DEADLINE_EXHAUSTED = "deadline_exhausted"
def _classify_stop(has_tool_calls, steps, max_steps=MAX_STEPS, left=None):
    """本轮停止原因。纯推导，不调模型、不花 token。

    `left` 是本轮剩余秒数（None = 不知道，按老规则走）。时间优先于步数：
    时钟走完的时候，「还剩几次工具额度」没有意义——额度再足也花不出去。
    """
    if not has_tool_calls:
        return STOP_ENOUGH
    if left is not None and left <= 0:
        return STOP_DEADLINE_EXHAUSTED
    return STOP_BUDGET_EXHAUSTED if steps >= max_steps else STOP_NEED_MORE


def deadline_left(state, now=None):
    """本轮还剩多少秒；没有截止时刻时返回 None。

    返回 None 而不是 0 是关键：0 会被 `_classify_stop` 判成「时间到」，
    让所有不经过 intake 的调用路径（单测直接造 state、契约测试、脚本直调节点）
    集体降级成半成品——那是把「没设预算」误当成「预算用完」。
    """
    dl = (state or {}).get("deadline_ts")
    try:
        dl = float(dl or 0)
    except (TypeError, ValueError):
        return None
    if dl <= 0:
        return None
    return dl - (time.time() if now is None else now)


def clamp_timeout(left, cap):
    """单次调用超时取 min(cap, 剩余时间)，且不小于 1 秒。

    为什么必须夹：客户端超时是 120/180 s，最后一秒起调还在等一次完整的客户端
    超时，等于把总预算的语义变成「总预算 + 一次调用」——现场看到的还是卡两分钟。
    """
    if left is None:
        return cap
    return max(1.0, min(float(cap), float(left)))
# 单个参数值超过这个长度就压成「前 12 字 + 4 位摘要」。
#
# 为什么必须压、又为什么不能整串压：`claims._sig_matches` 是拿模型抄来的值和
# 候选值**逐字比**（子集匹配）。整串 hash 一旦落进 evidence，模型就再也抄不出
# 原值，引用会整片断掉；而完全不压，`group_by` 的 5 维组合（37 字）会把指纹
# 撑到一两百字。
# 依据：当前唯一走压缩分支的是 `group_by`，合法取值共 31 种组合（5 个维度任选），
# 12 字前缀 + 4 位摘要（65536）下碰撞率为 0；短值（`device_id`、`time_from`）
# 全部原样保留，模型抄引用不受影响。
# 失效条件：若某个参数的合法取值里出现"前 12 字相同、摘要也相同"的两项，两者会
# 重新合成同一指纹；维度表扩到让前缀不再唯一时必须重算这个规则。
_SIG_VALUE_MAX = 20


def _sig_val(v):
    s = str(v)
    if len(s) <= _SIG_VALUE_MAX:
        return s
    return s[:12] + "~" + hashlib.blake2b(s.encode("utf-8"), digest_size=2).hexdigest()


def _call_sig(args):
    """这次调用的参数指纹：`device_id=CX-104,group_by=defect`。

    为什么要它：工具名能定"哪个工具"，定不到"哪一次调用"。同一工具换个
    group_by 再查一遍，两次返回都含 `groups[0].rate`，路径完全一样——
    模型写 `inspect_device#defect.groups[0].rate` 时，到底是按工位的还是按缺陷的？

    指纹取自**参数**而不是序号，是因为参数是语义（模型记得住"按缺陷分组的
    那次"），序号是位置（跨轮必漂）。空值和 None 跳过，键排序，保证同一组
    参数永远得到同一个字符串——校验端要靠它做等值比较。

    **整体不截断**（2026-12-02 改）。原来是 `sig[:79] + "…"`，而键按字母序排，
    aspects / device_id / group_by 都在 time_from / time_to 前面——被切掉的
    永远是时间窗。实测：`group_by=station,batch,defect_type,hour,day` 配两个不同
    `time_from`，指纹长度都是 80、字符串完全相同，于是 `_same_call_evidence`
    误判成同一次调用，工具不真跑、直接把旧窗口的结果还回去。
    现在改为「长值逐项压缩、整体不截断」：键名全保留，时间窗完整，长度由值决定。
    """
    if not isinstance(args, dict):
        return ""
    parts = []
    for k in sorted(args):
        v = args[k]
        if v is None or v == "":
            continue
        parts.append(f"{k}={_sig_val(v)}")
    return ",".join(parts)
# 有副作用的调用：重复调用本身就是被测行为，不能当成"同一次查询"复用。
# 合并成 work_order 之后，"写"不再是一个工具名，而是 action=create 这个参数值，
# 所以判定必须看参数——只看工具名会把 action=query 也当成写、跳过同参复用。
WRITE_TOOL = "work_order"
WRITE_ACTION = "create"
def _is_write_call(name, args):
    return (name == WRITE_TOOL
            and str((args or {}).get("action") or "").strip().lower() == WRITE_ACTION)
def _owned_device_ids(state):
    """本轮允许工具访问的设备号集合。

    来源只有 understand 的产出：它已经把"用户原话里抽到的设备"和"上一轮确认的设备"
    合并进 device_ids（槽位继承只在 diagnose / lookup / action 时生效）。
    所以这里不再单独读 slots——读 slots 会把"用户已经切换对象"的旧设备重新放进来，
    那正是归属校验要挡住的情况。

    也不再读顶层 device_id：understand 返回的就是
    `{"device_id": ids[0] if ids else ""}`，它不是独立来源，是 device_ids[0] 的副本。
    读它是同一份事实的第二条通道，两条通道一旦不同步，拦的是哪一条就看运气。
    """
    return {str(x).strip().upper() for x in (state.get("device_ids") or []) if str(x).strip()}
# 会对外产生副作用的那条路径只有 work_order(action=create)：它写 QMS，
# 事后撤单要比事前拦一次贵得多。以后加"派工""改状态"这类参数值，
# 必须同时写进 _is_write_call，否则闸形同不存在。
# 写意图关键词。**这是启发式，不是分类器**：它会漏（用户说"这得处理一下"）、
# 也会误（用户说"上次那张单后来怎样了"其实是查）。
# 两个方向的代价不对称才这么选：
#   漏 → 模型被拒一次，hint 让它回头问用户"要我建单吗"，代价是多一轮对话；
#   误 → 用户只是提问却被建了单，代价是一张脏工单加一次撤单。
# 所以宁可收紧。只在"动词+单据"连写的形态上命中，单说"工单"不算——
# "查一下工单"里有"工单"，但那是在读。
WRITE_INTENT_KW = (
    "建单", "开单", "开工单", "建工单", "创建工单", "提交工单", "新建工单",
    "报修", "上报", "登记",
)
def _current_question(state):
    """本轮用户原话，用于判断写意图。

    倒序找最后一条 role=user。**拿不到就返回空串，也就是"没有写意图"**——
    这是有意的 fail-closed：不知道用户说过什么的时候，不允许执行写操作。
    反过来的 fail-open 会把"上下文缺失"变成"可以建单"，那正是这个闸要防的事。
    """
    for m in reversed(list(state.get("messages") or [])):
        if isinstance(m, dict):
            role, content = m.get("role"), m.get("content")
        else:
            role, content = getattr(m, "role", None), getattr(m, "content", "")
        if role == "user":
            return str(content or "")
    return ""
def _has_write_intent(state):
    """用户是否已经授权这次写操作。两个来源取 OR。

    1. 用户原话里出现"建单"这类**连写**形态 —— 纯词表，不依赖模型。
    2. understand 判他这一轮是 action。

    为什么必须有第 2 条：第 1 条只认连写。"再帮我给 CX-101 建一次刚才那个换光源的
    工单"是动宾分离，词表一个都没命中；而 understand 的 prompt 里 action 的例子
    原句就写着"再建一次刚才那个单"，它判对了（intent=action, confidence 0.72）。
    闸门却不看这个判断，自己用词表重算一遍返回 False。

    2026-11-19 W1 实测后果：第 2 轮两次 work_order{action=create} 都被这条闸拦成
    "用户没有要求建单"，evidence 里只有第 1 轮那条 deduped=false ——
    用例判 idem_miss。失败原因不是模型没做幂等，是防线把请求本身吞了。

    这不是放松，是把该归谁判的事还回去：
      - "用户要不要建单"是**语义** → 模型判（understand 的 intent）
      - "建单必须可追溯"是**约束** → 规则守（根因 / 证据引用 / 设备存在 / 幂等 四道闸）
    原来让一张词表同时干这两件事，而它只能干后者的一半。
    注意第 2 条只给"许可"，不给"豁免"：引用校验、根因校验照样在后面逐条跑。
    """
    q = _current_question(state)
    if any(kw in q for kw in WRITE_INTENT_KW):
        return True
    return state.get("intent") == "action"
