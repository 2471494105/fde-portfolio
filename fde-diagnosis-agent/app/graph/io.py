"""节点的取数与上下文搬运：把 state/消息变成工具调用的入参，或把返回搬回 state。

从 `nodes.py` 搬出来的（DOC-95 第一处边界，2026-11-30 方案 A）。这里的东西不发
模型请求、不拼给人看的文案，只做"数据怎么进、怎么出"。

两个容易混进来的东西刻意留在了 `nodes.py`：`get_client` 与四个工具函数本身。
测试用 `mock.patch.object(nodes, "inspect_device")` 替换它们，patch 的是 **nodes
命名空间**里的名字——搬走会让那些桩静默失效，而不是报错。
"""

import json
import re

from app.graph.claims import _load_obj, final_to_text
from app.graph.policy import (
    _call_sig,
    _is_write_call,
)
from app.tools import TOOL_IMPLS

# 模型本轮能看到几轮。这一个数同时决定两件必须严格相等的事：
#   1. _context_messages 送几轮 messages   —— 模型据此决定"我还能引哪些返回"
#   2. verify 允许哪几轮的 evidence 参与溯源 —— 校验层据此筛可匹配的工具返回
# 两处一旦不一致，引用就整体落空：模型引的工具，校验层根本没拿它的返回参与比对。
# 表现是「引用率突然归零」或「大面积 cite_oob」，看不出是配置问题，
# 第一反应会去怀疑模型——所以只能有一个常量，两处都从 _ctx_window 派生。
#
# 注意这条耦合的**形状**在档 C 之后变了、但**强度**没变：
# 编号时代错位表现为"k 整体差几"（还算得出来），工具名时代表现为
# "这个工具本轮不可见"（直接判 cite_oob）。后者更难反查，所以更需要同源。
# 为什么是 2：
#   2 轮 = 当前轮 + 上一轮。诊断的多轮形状几乎都是"追问上一轮结论"
#   （"那 12 号呢""再查一下夜班"），一轮就够它接上；再少会丢掉"上一轮查过
#   什么"，模型会重复调同一个工具；再多则单轮 prompt 随轮数线性膨胀，
#   而实测里从没有一条用例需要跨三轮引用同一份证据。
#
# 失效条件（改这个数之前先看这三条）：
#   1. 出现真实用例需要跨 3 轮引用同一份 tool 返回 —— 现在 27 条基线里一条没有；
#   2. 模型上下文档位变化导致 2 轮的 token 占比不再可接受；
#   3. 多轮形状从"追问上一轮"变成"连续澄清"（ask_user 连问两轮以上）。
#   任何一条成立，都要连同下面那条"必须与 verify 同源"一起重估——两者是同一个数。
CTX_VISIBLE_TURNS = 2
MAX_CTX_TURNS = CTX_VISIBLE_TURNS      # 兼容旧名：scripts/check_ctx.py 和文档在用
def _ctx_window(cur_turn):
    """本轮可见的轮号闭区间 (最早, 最晚)。上下文裁剪与证据过滤的唯一真相源。"""
    lo = max(1, int(cur_turn) - CTX_VISIBLE_TURNS + 1)
    return lo, int(cur_turn)
def _visible_evidence(state):
    """参与溯源的证据：只取本轮可见轮次内的，和 _context_messages 同源。

    为什么 check 和 verify 必须都调它：两处各取一份的后果在多轮里很难看——
    check（回环前）拿全量证据，能查到一条模型早就读不到的工具返回，于是放行；
    verify（终局）只拿窗口内的，同一处引用判 cite_oob，直接 FAIL。
    表现是**回环白跑一轮仍然失败**，而报出来的话像"模型引错了出处"。

    check 的存在意义是"提前拦下会让 verify 失败的东西"。两边口径不一致，
    它就只在单轮里有效——单轮下全量等于窗口，看不出差别。
    """
    cur_turn = int(state.get("turn") or 1)
    lo, _ = _ctx_window(cur_turn)
    return [e for e in (state.get("evidence") or [])
            if int(e.get("turn") or 1) >= lo]
def _context_messages(state):
    """送给模型的上下文窗口。

    为什么要裁：每轮 messages 会追加 user/assistant/tool 若干条，单条 tool 结果最多 4000 字。
    不裁的话 10 轮之后一次 plan 的 prompt 能到几万 token，成本和延迟都不可接受。

    裁剪单位是「轮」不是「条」：从 user 消息处切，保证 assistant.tool_calls 和紧随其后的
    tool 消息不被切散——切散了 OpenAI 直接报错（tool 消息找不到对应的 tool_call_id）。

    保留轮数必须等于 CTX_VISIBLE_TURNS，和 verify 的证据过滤是同一个数。
    """
    msgs = list(state.get("messages") or [])
    starts = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    if len(starts) <= CTX_VISIBLE_TURNS:
        return _fold_old_tool_results(msgs)
    cut = starts[-CTX_VISIBLE_TURNS]
    head = msgs[:1] if cut > 0 else []      # 第一句原始诉求留着，别丢掉上下文起点
    return _fold_old_tool_results(head + msgs[cut:])
# 同一轮内保留几条完整工具结果。
#
# 最初取 3，理由是"诊断链是 档案 → 统计 → 工单 三联"。实测推翻了它：
# 真实一轮 12 步诊断里，模型在写结论时仍需要第 4 步那次 group_by=hour 的明细，
# 而 keep=3 正好把它折掉，于是结论里出现「本轮未取到按小时的夜班/白班明细，
# 故夜班更重这一点未作为定因依据」——模型如实承认缺了它，但它已经没法再补，
# 因为它不知道"还有一条被折的"。
#
# 根因是折叠按**位置**算"深"，而诊断 agent 的调用顺序不按重要性排：
# 第 4 步的维度统计可能就是定因的关键，第 12 步只是复核。
# 同参数覆盖（_fold_old_tool_results 的第 ① 条）解决了一部分（重复调用的旧值），
# 解决不了"每个维度只调一次"的情况——那才是常见形状。
#
# 6 是实测折中：12 步里保住前 6 条不同参数的调用，超出部分才折。
# 真正长链（20+ 步）仍会收紧；此时模型多半已经看到过各维度，折的代价变小。
#
# **6 不是一个绝对数，是 MAX_STEPS 的一半。** 依据"12 步里保住前 6 条"只对
# MAX_STEPS=12 成立：改成 20 步，同样保留 6 条，比例从 50% 掉到 30%，
# "折中"就变成"过早折叠"，而代码不会报错、指标也不会动。
#
# 为什么不写成 max(3, MAX_STEPS // 2)：MAX_STEPS 可被 FDE_MAX_STEPS 覆盖，
# 在它被设成 1 的反证用例里，派生结果是 3——**比总步数还大**，折叠行为整个漂掉。
# 派生把一个配置常量变成了运行时可变量，代价比收益大。
#
# 失效条件：MAX_STEPS 改动。这时必须重测折叠位置，并同步改下面这条比例—— 
# 由 `tests/test_fold_constants.py` 钉住（KEEP_RAW_TOOL_RESULTS * 2 == MAX_STEPS），
# 只改一边会当场红。
KEEP_RAW_TOOL_RESULTS = 6
# 折叠时保住开头的字符数。_payload 把 "[工具名{参数指纹}]" 印在头部，
# 保住它，模型就仍然知道"这条我调过、参数是什么"，只是看不到明细。
FOLD_HEAD_CHARS = 180
# 短于这个长度的不折叠：折叠标记本身就有几十字，硬折反而更长。
FOLD_MIN_BODY = 400
# _payload 把 "[工具名{参数指纹}] " 印在每条工具结果的开头，这里按它分身份。
_TOOL_HEAD_PAT = re.compile(r"^\[([^\{]+)\{([^\}]*)\}\] ")
def _tool_identity(msg):
    """(工具名, 参数指纹)，用来判断"这两条是不是同一个查询"。

    解析头部拿到；拿不到时退回消息自带的身份——**绝不能退化成 ("", "")**。
    退成空串的后果是灾难性的：所有"没有头部"的工具结果会被认成同一个查询，
    于是除最后一条外全被标成"已被后一次调用取代"，模型一下子丢掉整轮证据。
    这不是假想：任何不走 _payload 格式化、或不带 [工具名{指纹}] 头的消息
    都会踩到（历史数据、将来某个新工具、手工构造的测试夹具）。
    """
    m = _TOOL_HEAD_PAT.match(str(msg.get("content") or ""))
    if m:
        return m.group(1), m.group(2)
    return (str(msg.get("name") or ""),
            str(msg.get("tool_call_id") or id(msg)))
def _fold_old_tool_results(msgs, keep=KEEP_RAW_TOOL_RESULTS):
    """本轮内较早的工具结果折叠，规则有两条。

    **① 同参数重复调用：只留最后一次完整。**
    这一条是实测逼出来的，不是设计时想到的。真实跑一轮 12 步诊断，模型把
    `inspect_device{group_by=hour}` 调了 3 次（第 3、8 次）；按"第几条"折叠后
    它的结论里出现了「本次按小时维度的明细数字未能读出，你提到的夜班更重尚无
    量化证据」——模型自己知道还缺这块，又调了一遍，还是拿不到。
    按位置折叠的隐含假设是"越早越不重要"，可它重复调用恰恰说明"越早的还不够"。
    改用参数覆盖后，同参数的三条只剩最后一条完整，另外两条明写"已被第 N 条取代"，
    模型立刻知道该看哪一条。

    **② 其余按位置折叠，保留最近 keep 条完整。**
    依据是 Anthropic 那句「once a tool has been called deep in the message
    history, why would the agent need to see the raw result again?」——判据是深。

    三条边界（都是原文的限制句划出来的）：

    - 只处理**最后一轮之内**的。跨轮整轮裁剪 _context_messages 已经做完，
      这里再动会削掉"上一轮结论所依据的证据"——原文警告的
      "importance only becomes apparent later" 就是这个。
    - 折叠不是清空：头部 "[工具名{指纹}]" 留着，标记里写明原文多长、怎么拿明细。
      看不见的字段引用不出来，这是折叠该付的代价。
    - 短于 FOLD_MIN_BODY 的按位置折叠跳过（折了反而更长）；但**被后一次
      调用取代的条目不受此限**——它没有"值不值得折"的问题，它本来就多余。

    **不改 state**：这是投影，不是真相。消息是 dict，直接改 content 会改到
    state 里同一批对象（list() 只浅拷贝列表）。所以每条都新建 dict。
    evidence 明细一字不动，verify 溯源、报告、traces 全读 evidence。
    """
    last_user = None
    for i, m in enumerate(msgs):
        if m.get("role") == "user":
            last_user = i
    if last_user is None:
        return msgs

    tool_idx = [i for i in range(last_user + 1, len(msgs))
                if msgs[i].get("role") == "tool"]
    if not tool_idx:
        return msgs

    out = list(msgs)

    # ① 同参数覆盖
    latest = {}
    for i in tool_idx:
        latest[_tool_identity(out[i])] = i
    superseded = set()
    for pos, i in enumerate(tool_idx, start=1):
        key = _tool_identity(out[i])
        newer = latest.get(key)
        if newer is None or newer == i:
            continue
        newer_pos = tool_idx.index(newer) + 1
        out[i] = {**out[i], "content": (
            f"[{key[0]}{{{key[1]}}}] "
            f"（本轮第 {pos} 条，与第 {newer_pos} 条参数相同，已被后一次调用取代；"
            f"要看数据请读第 {newer_pos} 条）"
        )}
        superseded.add(i)

    # ② 其余按位置折叠
    rest = [i for i in tool_idx if i not in superseded]
    old = rest[:-keep] if keep else rest
    for pos, i in enumerate(old, start=1):
        body = str(out[i].get("content") or "")
        if len(body) <= FOLD_MIN_BODY:
            continue
        note = (f"\n…[已折叠：本轮第 {pos} 条工具结果，原文 {len(body)} 字。"
                f"上面是它的头部（工具名、参数指纹和返回的开头）。"
                f"需要明细就重新调用同一工具；引用只能用头部里看得到的字段。]")
        out[i] = {**out[i], "content": body[:FOLD_HEAD_CHARS] + note}
    return out
_PENDING_WORDS = ("调用", "查询", "查一下", "看一下", "确认", "检查", "核对", "再查", "还需要")
_TOOL_NAME_PAT = re.compile("|".join(re.escape(n) for n in TOOL_IMPLS))
def _last_assistant_content(state):
    for m in reversed(state.get("messages") or []):
        if m.get("role") == "assistant":
            return m.get("content") or ""
    return ""
def _pending_call(content):
    """模型把"要调工具"写进正文，却没真发起调用。

    qwen2.5:7b 上实测到两种写法：
      "接下来，我们调用 inspect_device 检查…"
      "调用 inspect_device 工具查询1号工位的标定记录。"
    tool_calls 都是空的，图当成已收尾，证据链断在半路。

    判据：只看结尾 160 字，必须同时出现真实工具名和动作意向词。
    代价是正常结论末尾写"建议调用 inspect_device 复核"也会被判一次 pending，
    多花一次调用——这个误判成本比"漏掉未完成的取证"低得多。
    """
    if not content:
        return False
    tail = content[-160:]
    if not _TOOL_NAME_PAT.search(tail):
        return False
    return any(w in tail for w in _PENDING_WORDS)
def _current_final(state):
    """本轮结论文本的唯一取法。check 与 verify 共用。

    plan 节点只写 messages、从不写 final；verify 原来自己兜了一层
    "final 空了就从最后一条 assistant 消息取"，而 check 没有这层兜底。
    后果是 check 读到空串 → _parse_claims("") 返回 None → 走"没按契约输出"
    的 pass 分支 → **整个回环在诊断路径上从未执行过**（check_rounds 恒 0）。
    单测测不出：它们直接把构造好的 state["final"] 喂给 check，
    绕过了"final 从哪来"这一环。

    修法不是给 check 再抄一份兜底——那是把同一件事写两遍，下次改一处忘一处。
    收成一个函数，两边看到的是同一份结论，这类差异结构性消失。
    """
    text = final_to_text(state.get("final")).strip()
    if text:
        return text
    msgs = state.get("messages") or []
    if msgs and msgs[-1].get("role") == "assistant":
        return (msgs[-1].get("content") or "").strip()
    return ""
def _created_order_ids(evidence):
    """本轮真正建成的工单号。只认返回里带 order_id 的调用。

    W3 那道题暴露的问题不是"没建单"——工具确实调了、单也确实建成了，
    是"建完不告诉用户单号"：用户手里没有单号，这单在系统里但他查不到，
    等于没办成。失败/不可达的调用不要求回执，那本来就该说没建成。

    判据为什么落在"全文有没有出现这个单号"而不是新增 final 字段：
    单号本来就该出现在用户能读的那句话里（advice 或 conclusion）。
    加一个 work_order_id 字段，就要同时改渲染、判据、UI 三处才能被用户看见，
    而它想解决的正是"用户看不见"——三处只要漏一处，问题原样还在。
    """
    ids = []
    for e in evidence:
        if not _is_write_call(e.get("tool"), e.get("args")):
            continue
        r = _load_obj(e)
        if isinstance(r, dict) and r.get("order_id"):
            ids.append(str(r["order_id"]))
    return ids
# 压缩档位：(数组保留项数, 字符串截断长度)。由宽到紧依次尝试。
# 为什么是"多档"而不是一个数：工具返回的体积随业务数据涨，写死一个上限
# 迟早会被撞破。撞破时正确做法是丢内容，而不是切字符——切字符会让 JSON
# 不再是 JSON，下游 _load_obj 直接解析失败。
_SLIM_LEVELS = ((8, 300), (4, 150), (2, 80))
# TODO(无依据常量)：上面三个档位的具体数字没有推导过程，是 2026-11 调
# "preview 读不到聚合值"那几次试出来的，不是算出来的。目前能说清的约束只有两条：
#   - 全局预算提到 16000 之后，正常返回（实测最大 4306 字）根本不进这里；
#     实际还在走这三档的只有 ollama 档（LOCAL_NUM_CTX=4096）。
#   - 8→4→2、300→150→80 是"每次砍半"的几何退化，保证有限步内能塞进任何预算，
#     不保证塞进去的还有用。
# 失效条件：ollama 的 ctx 再降、或某个工具返回的字段数整体变了，这几档就不再
# 贴合，表现是 preview 系统性读不到聚合值（而不是偶发）。真要修应该按
# "预算 ÷ 字段数"现算，而不是再手调一次这三个数。


def _summary_first(obj):
    """把同级的数组字段挪到最后，让聚合值先进前段。

    preview 只能取前 n 字，所以**键序就是优先级**。而键序默认是业务代码的插入
    顺序：通常先铺明细、后放汇总（`groups` 明细在前、`by_group` 汇总在后），
    预算不够时被截掉的正好是结论那几个数——实测 1600 预算下 preview 停在
    `samples` 数组中间，`by_group` 整块在线外，`B20261105`（48.65%）读不到。

    这里只调顺序、不动一个值，而且**只在降级路径上用**：装得下就原样送的
    那条路根本不经过它，所以对正常返回零影响。
    排序判据用「是不是数组」而不是「字段名白名单」：通用，不会因为某天加了个
    新工具就失效；数组最占地方，也最可能是可在别处补查的明细，这层判断成立。
    """
    if isinstance(obj, dict):
        scalars = {k: _summary_first(v) for k, v in obj.items() if not isinstance(v, list)}
        arrays = {k: _summary_first(v) for k, v in obj.items() if isinstance(v, list)}
        return {**scalars, **arrays}
    if isinstance(obj, list):
        return [_summary_first(v) for v in obj]
    return obj


def _slim_result(obj, depth=0, arr=8, strlen=300):
    """压缩送进模型的工具返回。

    为什么不直接 [:4000] 硬截：json 被截断会切掉括号，模型读到的是一段坏 JSON，
    比读少一点更糟；而且 defect_log 的 groups 数组里，前面几条往往是正常工位，
    关键异常在后面，按位置截会正好把要的证据扔掉。

    这里按结构压：数组留前 arr 项并注明总条数，长字符串截 strlen，标量原样保留。
    参数化是为了让 _payload 在超限时逐档收紧，始终保持结构合法。
    """
    # 深度兜底。原来的 3 层切得比真实工具返回还浅：check_doc_conflict 的引用路径
    # by_param → 参数名 → conflicts → [i] 已经是第 4 层，conflicts[i] 被压成
    # str(dict)，模型照看到的字段写 .value 必然 miss，判据再判一次也 miss——
    # 报出来是"模型引用写错"，真凶是这个兜底把结构拆了（实测 9 条 cite_wrong 全在这里）。
    # 6 层足够覆盖嵌套两层的工具返回，再深的仍是极少见的，压缩反而合理。
    if depth > 6:
        return str(obj)[:strlen]
    if isinstance(obj, dict):
        return {k: _slim_result(v, depth + 1, arr, strlen) for k, v in obj.items()}
    if isinstance(obj, list):
        items = [_slim_result(v, depth + 1, arr, strlen) for v in obj[:arr]]
        if len(obj) > arr:
            items.append(f"...共 {len(obj)} 项，仅送前 {arr} 项")
        return items
    if isinstance(obj, str):
        return obj[:strlen]
    return obj
def _same_call_evidence(cur_evidence, name, args):
    """同参重查判重：同一个工具、同一个参数指纹，**这一轮内**已经查过就返回那条证据。

    **复用范围只到本轮为止（2026-12-02 改，D-15）。** 原来还有第二个循环去查
    `state["evidence"]`（整段会话全量，不是窗口内），理由是"跨轮同参必同结果"。
    那个前提不成立：只读工具的数据来自外部系统，不是本次会话的快照。误判日志
    由巡检持续写入，`_defect_log` 的默认窗口是 `latest - 7 天`，`latest` 本身
    会随新数据漂。同一 args 隔一轮再查，拿到的是两段不同的数据。

    依据 RFC 9111 §4.2.3：**"A cache without a clock … MUST revalidate stored
    responses upon every use."** 我们的复用判据只有「工具名 + 参数指纹」，
    没有任何时间维度，等于对外宣称 `freshness_lifetime = ∞`。既然给不出
    "它还新鲜到什么时候"，就不该复用——跨轮省下的那一次往返，换的是
    "把上一轮的数据当这一轮的回答"，而报告上没有任何标记。
    同一份规范 §1 也写着：缓存要求的重点是**防止不恰当地复用**，而不是鼓励复用。

    不选「记时间戳 + TTL」的理由：TTL 需要一个具体秒数，而这个缺陷的触发形状
    恰恰是"隔一段时间再问"——任何秒数都可能刚好覆盖不到，且那个数拿不出依据。
    宁可要一条不需要数字的判据。

    **只对只读调用成立。** 写类调用（work_order action=create）不在这里判重：它的
    "同一参数再调一次"就是一次新的外部动作，语义正是"再提交一遍，看系统会不会
    去重"。复用会把这件事短路——2026-11-19 实测 W1 第 2 轮就是这样：模型用完全
    相同的参数再建一次单，被判成同参重查、直接还了第 1 轮那份 deduped=false，
    于是幂等路径一次都没真正执行过，判据判红、而红的原因根本不在模型。
    写工具的重查必须有真副作用，否则"幂等测试"测的是缓存。

    为什么值得单独判一次：实测 H1 十步里有一步是 `inspect_device{device_id=CX-101,aspects=light}`
    被原样再查一遍——三步前刚拿到的结果，模型又调了一次。代价是双份的：
    白花一次往返，还把同一段 JSON 又塞回上下文被后面每一轮重发。

    只看"工具名 + 参数"，不看序号：参数才是语义（"查这台设备的光源用量"），
    序号跨轮必漂。空值在 `_call_sig` 里已被跳过，所以 `{}` 与 `{"limit": None}`
    算同一次调用——它们对工具而言确实是同一个查询。

    复用链不会出现：命中时不再追加 evidence，所以第二次复用找不到自己的副本，
    只会指回最早那条真结果。

    参数从 `(state, cur_evidence, name, args)` 收成三个：删掉跨轮那一遍之后
    `state` 没有任何读者，留着就是"看起来还在查全量"的假线索。
    """
    sig = _call_sig(args)
    if not sig:
        # 没有可辨参数的调用（例如无参工具）不做复用判断：
        # 分不清"同一次查询"还是"另一个数据源"，宁可让它真跑。
        return None
    for ev in list(cur_evidence)[::-1]:
        if ev.get("tool") == name and ev.get("sig") == sig:
            return ev
    return None
_PAYLOAD_LIMIT = 16000
# 这个数的意义是"防呆"，不是"省上下文"。
#
# 当前模型（FDE_MODEL=deepseek-flash → DeepSeek-V4.1-Flash）由服务端自报
# context_window=1,048,576、max_output_tokens=393,216（API /models 实测）。
# 而实测最大的工具返回——inspect_device 四面全查——只有 4,306 字，
# 约 2.6~4.3k token，占上下文 0.3%。
#
# 旧值 1600 来自 63ecb74（2026-11-16 建代码基线），没有一行注释说明依据；
# 而 V4 的 1M 上下文 2026-04-24 就已上线——它从写下来那天起，
# 省的就是一个不存在的资源。代价直接写在证据上：3200 的预算下，
# 四面全查仍要压到最紧档（arr=2, strlen=80），批次表 5 条只剩 2 条、
# 工位表 3 条只剩 2 条；I8 之所以能过，是因为 B20261105 恰好排在第一位
# 没被砍掉——那是排序上的运气，不是设计保证。
#
# 16000 留约 3.7 倍余量：正常返回一律原样送，只有异常大的返回才进 _SLIM_LEVELS。
# 压缩档没有删：ollama 档（LOCAL_NUM_CTX=4096）是真的装不下，那条路径还要用。
# 曾经给 inspect_device 单开过 3200（_TOOL_PAYLOAD_LIMIT），现在全局够用，撤掉——
# 每多一个按工具区分的预算，就多一处"改了这边忘了那边"的地方。


def _payload(res, limit=None, tool=None, sig=""):
    """统一出口：模型看到的文本 与 evidence 存的，必须是同一份。

    返回 (text, truncated)。text 永远是**合法 JSON**——这是硬约束，因为
    verify 要用 _load_obj 解析它取字段；一旦不是 JSON，所有引用都会判
    ref_bad，报出来是"模型引用写错"，实际是证据坏了，归因完全反了
    （实测：一条 1606 字的 defect_log 返回就能触发，正确引用全被判失败）。
    —— 除了最前面那截 "[工具名] " 标签，它由 _load_obj 剥掉，见 _TOOL_TAG。

    打印的是工具名而不是编号，这是档 C 的落点。之前印 "[证据 N]" 时，
    模型在单轮里照抄，跨轮却会自己重建一套（第 1 轮查过的设备档案，
    它记成"证据 1"，而真实编号是全局累计的）——同一份代码跑两次，
    一次 14/14、一次 0/15，错的全是编号。编号是位置，会随裁剪漂移；
    工具名是身份，第几轮调它都叫同一个名字。

    所以这里不再给它任何编号可抄：模型看不见编号，就没得重建。
    引用格式随之变成 "工具名#字段路径"，见 _REF_PAT。

    逐档收紧结构；三档都压不住时不再切字符串，改为降级成一个仍可解析的
    包装对象，把能留的内容放 preview 里。模型看到 preview 仍可引用其中的
    数字（_value_match 支持字符串内抽数），校验层也能据此判是"证据截断"
    而不是"模型写错"。

    preview 取的是**压缩后**那份 JSON 的前段（2026-12-01 改），不是原始返回的
    前段——理由写在下面那段注释里，一句话：原始前段按 key 顺序铺，靠后的键
    永远挤不进来。
    """
    if limit is None:
        limit = _PAYLOAD_LIMIT
    head = f"[{tool}{{{sig}}}] " if (tool and sig) else (f"[{tool}] " if tool else "")
    budget = limit - len(head)

    # 先试原样。预算是防呆线，不是"必须用满的额度"——装得下就不该动结构。
    # 少了这一步，16000 的预算也照样被 (8,300) 档砍：数组超 8 项截到 8、
    # 字符串超 300 字截断，而这一步省下的 100 多字对 1M 上下文毫无意义。
    text = json.dumps(res, ensure_ascii=False, default=str)
    if len(text) <= budget:
        return head + text, False

    for arr, strlen in _SLIM_LEVELS:
        text = json.dumps(_slim_result(res, 0, arr, strlen),
                          ensure_ascii=False, default=str)
        if len(text) <= budget:
            return head + text, False

    # 结构已压到最小仍超限：降级为合法 JSON，明细进 preview。
    #
    # **preview 取压缩后那份的前段，不是原始返回的前段**（2026-12-01 实测）。
    # 旧实现取原始 JSON 的前 n 字，而原始 JSON 是按 key 顺序铺的：
    # 预算 1600 的那次实测里，前 1088 字全被 profile 吃掉，defect.total 在偏移
    # 1392、defect.groups 在 1487、by_group 在 2289——**要用的数一个都不在线上**。
    # 于是降级发生时，模型拿到的是"一份没有结论的设备档案"，而这与"返回体坏了"
    # 在判据眼里长得一样（I8 三轮失败的理由都是"一个误判率都没读到"）。
    #
    # 换成最紧档（arr=2, strlen=80）序列化后再截：同样的字数能覆盖到的键多出数倍，
    # 代价是数组每项只剩 2 条、字符串只剩 80 字。这是"看得见一部分"与
    # "什么都看不见"的差别，不是精度问题。
    #
    # 失效条件：若某个工具返回退化成一个巨型字符串字段（压缩对它无效，
    # 截断后仍只有那个字段），preview 仍会回到旧毛病。届时要改成按 key 挑选，
    # TODO 暂无实测样本支撑"该怎么挑"，等真出现再定。
    # 键序即优先级：先压到最紧档，再把数组挪到同级末尾，让聚合值（误判率、
    # 分组汇总）落在前段。只调顺序不动值，且只在降级时做，装得下的路径无感。
    # 失效条件：若某工具把结论也放在数组里（例如只返回一个 groups 列表、没有
    # 汇总字段），这一步救不回来——那种形状要靠改工具返回，不是改这里。
    full = json.dumps(res, ensure_ascii=False, default=str)
    compact = json.dumps(_summary_first(_slim_result(res, 0, *_SLIM_LEVELS[-1])),
                         ensure_ascii=False, default=str)
    out = {
        "_payload_overflow": True,
        "note": "返回体过大，已省略结构化明细；preview 是压缩后内容的前段，可从中读数",
        "top_keys": list(res.keys())[:12] if isinstance(res, dict) else [],
        "raw_chars": len(full),
        "preview": "",
    }
    # 骨架自己也得装进预算。超小预算（实测 limit=200、前缀 19 字）下，光
    # top_keys 的 12 个键名就能吃掉整份额度，于是一条降级消息只剩"太大了"、
    # preview 一个字符都挤不进去——比旧实现的"读错内容"更糟：什么都没得读。
    # 按可弃顺序逐个丢可选字段，留下必须能解的 core：标记 + preview。
    for opt in ("top_keys", "note", "raw_chars"):
        if len(json.dumps(out, ensure_ascii=False)) <= budget:
            break
        out.pop(opt, None)
    room = budget - len(json.dumps(out, ensure_ascii=False)) - 8   # 留转义余量
    n = max(0, room)
    out["preview"] = compact[:n]
    text = json.dumps(out, ensure_ascii=False)
    while n > 0 and len(text) > budget:     # 转义会撑长，逐步收窄直到不超
        n = int(n * 0.8)
        out["preview"] = compact[:n]
        text = json.dumps(out, ensure_ascii=False)
    return head + text, True
