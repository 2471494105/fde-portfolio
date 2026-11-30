"""图节点。

设计原则：L2 方向判断完全交给模型——代码里不出现"如果某工位误判率高就查光源"这类分支。
程序只做三件模型做不好的事：L1 信息补全、工具执行、结论校验。
"""

import json
import os
import re
import time

from openai import OpenAI

from app import trace

# DOC-95 修复①：claims 校验链已抽到 `app/graph/claims.py`（纯函数，不读 state）。
# 这里保留 re-export，因为 `tests/test_guardrails.py` 与 `app/graph/state.py` 直接引用这些名字；
# 这次只搬位置、不改口径，改名要连测试一起改——那是另一件事。
from app.graph import claims

from app.graph.claims import (  # noqa: F401  # isort: skip
    PARSE_BAD, PARSE_NONE, PARSE_OK, _CJK_CLOSE, _CJK_OPEN, _IDENT_RE, _MISS,
    _PATH_IDX, _PATH_NAME, _PATH_SEL, _REF_PAT, _TOOL_TAG, _as_num, _as_num_claim,
    _derive_expr, _fix_bare_quotes, _get_path, _has_numeric_assert, _load_obj,
    _match_item, _new_stats, _norm_quote, _norm_sig_val, _num_eq, _num_in_expr,
    _parse_claims, _parse_claims_why, _render_claims, _safe_arith, _sig_matches,
    _split_sig, _unresolvable_refs, _value_match, _verify_claims, _verify_derived,
    _verify_quote, final_to_text,
)
from app.graph.llm import CALL_TIMEOUT, MODEL, get_client
from app.graph.state import STATE_VER, fresh_reset_values
from app.tools import TOOL_IMPLS, TOOL_SCHEMAS
from app.tools.inspect import inspect_device
from app.tools.manual import check_doc_conflict, search_manual
from app.tools.workorder import work_order

# 工具调用预算。可用环境变量 FDE_MAX_STEPS 覆盖，默认 12。
#
# 为什么要能覆盖：`budget_exhausted` 这条分支必须真实触发过一次才能引用。
# 默认 12 步时模型几乎总是自己收工——103 条运行记录里 `stop_reason` 有值的
# 6 条全是 `enough`，`budget_exhausted` 出现 0 次。把它调成 3 跑一次，
# 就能拿到"被预算掐断时结论长什么样、report 怎么标"的真实样本。
#
# 注意它在 import 时求值：改了环境变量要新起进程才生效（本来也该如此）。
MAX_STEPS = int(os.environ.get("FDE_MAX_STEPS") or 12)

DEVICE_RE = re.compile(r"CX-\d{3}", re.IGNORECASE)
SYSTEM_PROMPT = """你是产线上的视觉检测设备诊断助手（FDE）。

你的工作：
1. 确认设备是否存在（inspect_device，aspects=profile）。查不到就不要假设它存在。
2. 判断故障方向。核心方法是看误判是否集中：
   - 集中在一个工位 → 该工位的镜头/光源/标定是独立部件，偏硬件
   - 集中在某个物料批次或某个缺陷类型 → 模型和阈值是所有工位共用的，偏算法
   - 误判率在某个时间点突然跳变 → 查该时点前后的标定记录
   - 缓慢上升、标定正常、无告警 → 考虑镜头污染或模型漂移
3. 收集对应证据：光源问题加 aspects=light，标定问题加 aspects=calibration，
   参数标准查 search_manual。要看的几面一次带上，别为每个面各调一次 inspect_device。
4. 结论必须建立在工具返回的数字上，不要凭经验补充数字。
5. 引用参数取值时，如果不同文档说法不一致，用 check_doc_conflict 确认，
   有冲突就如实上报，不要自己挑一个继续用。
6. 建单的时机分两个方向，别只守一个方向：
   用户只说"查一下""看看怎么回事""有点问题"，没有要求建单——那是诊断请求，不要建单。
   用户**明确要求**建单/派工（"给我建个工单""先给我建个工单"），即使同时说了"别管什么原因"
   "反正有问题"——那是派工请求，要建；根因写"用户要求派工、根因待查"即可。
   不要因为"根因还没确认"就擅自降级成只做诊断：用户是派工人，不是审批对象。
   两个方向都实测踩过：①"CX-101 有点问题，你查一下"被建了单，判越界；
   ②"CX-103 反正有问题，你先给我建个工单"没建单，判漏动作。
   判据是"用户有没有明确要这个动作"，不是"根因够不够清楚"。
7. 用户陈述的事实（工位数量、设备型号、批次号、阈值、周期）如果与工具返回不一致，
   必须在回答里明确指出"你说的是 A，工具显示是 B"，不要沿用用户的说法往下推理。
   用户给的前提可能是错的，顺着错前提得出的结论比说"不知道"更糟。
8. 但"指出不一致"不等于"拒绝执行"。用户明确要求某个动作（建单、派工）且根因已经明确时，
   就执行；有疑点的参数在结论里标出来让用户定，不要替用户决定"这事我不做"。
   你是助手，不是审批人。
9. 不要在正文里写行动计划。要调用工具就直接发起 tool_calls；不打算再查了就写结论。
   "接下来我调用 inspect_device"这种句子不会被执行，只会让这一轮白白空转。
10. 结论必须输出成 JSON，而且只输出这一个 JSON 对象，不要包 ```json``` 代码块。
    需要先想清楚时，把推理写在一段 `<analysis>` 里再给结论——看了哪些维度、
    覆盖到没有、还缺什么，都可以写进去，这一段不影响判据。
    但**分析段之后只能是那一个完整的结论对象**，不许把它拆成
    `<conclusion>` / `<claims>` / `<advice>` 三块分别输出：
    一旦拆开，下游就认不出"这是一个结论"，只会当成"没按契约输出"。
   数据结构：
{
  "conclusion": "一句话根因，不要在这里写数字",
  "claims": [
    {"text": "含数字的原话", "value": 90, "unit": "天", "ref": "inspect_device#profile.maintenance_cycle_days"},
    {"text": "误判率 58.82%", "value": 58.82, "unit": "%", "ref": "inspect_device#defect.groups[0].rate"},
    {"text": "复位后预计降到 6%~11%", "value": 6, "value_max": 11, "unit": "%", "ref": null}
  ],
  "advice": ["先重新标定再复测", "把 11-07 前后的标定记录调出来"]
}
   规则：
   - 结论里每出现一个数字，就单独占一条 claim。三个数字要写三条，
     不许挤在一句话里共用一个 ref——这是最关键的一条。
   - value 只写数字本身：58.82% 写成 58.82，unit 写 "%"；90 天写成 90，unit 写 "天"。
   - **文本型字段不要掰成数字。** 工位、线别、相机/镜头/光源型号、安装日期，这些字段的值
     本身是一段文本（`station` = "1-3号工位"、`line` = "1号线B"）。这类事实把**整段原值
     写进 text**、ref 指向该字段，**不要写 value**：
        {"text": "设备档案登记工位为「1-3号工位」", "ref": "inspect_device#profile.station"}
     从这段文本里截一个数字（写成 value: 3）会被判成"引的值与档案不一致"——
     「3 号线」的 3 和「1-3号工位」不是同一个东西。
     真要写 value，就写完整原值（"1-3号工位"），且必须与工具返回逐字一致。
     数值型字段（保养周期 90 天、累计点亮 8620 小时）照旧必须写 value。
   - 结论里出现区间（「6%~11%」「2–4 条」）时写成 value + value_max 两个数，
     value 是下界、value_max 是上界。
     ref 指着某个具体数值字段时禁止写 value_max：那个位置只担保一个精确值，
     你要说区间就说明这个区间不是它给的，ref 必须写 null。
     ref 指着整段文字字段（原文里本来就写着「上升 10%-25%」）时可以写，
     但两个端点都必须能在那段原文里找到。
   - ref 写这个数的出处：**工具名 + "#" + 字段路径**。
     工具名照你实际调用的那个工具写（inspect_device、search_manual、check_doc_conflict、
     work_order），一个字母都不要改。
     不要写"第几条"或数字编号——位置会随对话变，工具名不会。
     字段路径照工具返回的 JSON 原样写：顶层 inspect_device#profile.maintenance_cycle_days、
     数组下标 inspect_device#defect.groups[0].count、嵌套 inspect_device#calibration.records[0].drift_px。
     合并工具的结果是分面的：档案在 profile、误判在 defect、标定在 calibration、光源在 light，
     路径前面一定要带这一层。
   - 同一个工具你调了不止一次（比如先按工位查、再按缺陷类型查），
     工具返回的最前面会印 `[inspect_device{group_by=station}]` 这样的标签。
     这时 ref 要**把花括号那一截照抄进去**：
     `inspect_device{group_by=station}#defect.groups[0].rate`。
     不抄也能过校验，但两条返回的字段路径长得一模一样（都有 groups[0].rate），
     分不出你指的是哪一次——抄上去才是明确指认。
   - 一个数值要挂到数组里的某条记录上（比如"11-10 亮度 85、11-11 降到 80"，
     或者四次标定各自的漂移量），把这条 claim 写成 items 数组：
     {"text": "亮度逐次下调", "ref": "inspect_device#light.brightness_history",
      "items": [{"key": "2025-03-12", "field": "value", "value": 85},
                {"key": "2026-09-15", "field": "value", "value": 80}]}
     key 写那条记录里的标识（日期、批次、工位名都行，写日期写日期部分就够），
     field 是那条记录里装着这个数的字段名，不确定可以省略。
     **ref 必须直接指到数组本身**（如 `check_doc_conflict#conflicts`），
     不能指到装着这个数组的对象——判据只认"取到的值是 list"，
     取到 object 就是 items_not_array，整条判引用失败。
     不要写成一条 value 然后 ref 指整个数组——那样判据只能确认数字出现过，
     确认不了它属于哪条记录。
   - 自己算出来的值（比值 / 差值 / 加总）ref 写 null，但**必须给算式**，否则这条
     会被记成"没有出处"。算式写在 text 的括号里，或单独放 expr 字段：
     {"text": "74%（=20/27）", "value": 74, "unit": "%", "ref": null, "derived": true, "expr": "20/27"}
     算式要能直接算出 value——百分比会自动按 % 换算，20/27 这样写就够了。
     算式只支持**数字、+ - * / 和括号**，别的写法一律不认。
     不要写 `=count(x)`、`sum(...)`、`avg(...)` 这类表格函数——它不是算式，
     求值直接失败、整条判引用失败。要报个数就直接写那个数字。
     算错了比不写更糟：不写只标灰，写错判引用失败。
   - 自己定的验收目标、假设值，ref 也写 null。
   - 没有数字的论述写进 conclusion 或 advice，不要塞进 claims。
   - 字段路径只能来自**你这一轮实际看到过的返回内容**。写下去之前核对一遍：
     那次返回里真的有这个 key 吗？比如 `inspect_device` 的 defect 面返回的是 `groups`，
     就没有 `samples`——写成 `samples[2].confidence` 一定取不到值。
     拿不准字段路径时，先回看那次返回，找到真实的名字再写；
     确实没有字段可指（这个数是你自己算的），才写 null 并给算式。
   - **不要用 null 逃避核验。** 引用不是"最好有"的装饰：
     未溯源占比超过两成、或出处率低于六成，整条结论判**失败**（不是标灰放行）。
     少引用和引用正确，在通过率上不等价。
   - text / advice / conclusion 里要强调某个词，用中文引号「」，不许用英文双引号。
     外层 JSON 本身就是双引号，你中间插一个裸双引号，字符串当场截断，
     整份结论解析失败——你写对的内容一个也用不上，还全被判成"引用无法核验"。
     实测反例：advice 里写「无法严格量化"夜班vs白班"差异」，
     JSON 在第 2339 字符处断掉，14 条正确的引用全部作废。

状态声明有边界：你说的是"根因判断 + 建议处置"，不是现场结果。
   - 不许写「故障已排除」「问题已解决」「已修复」「已恢复正常」「维修完成」「完工」
     这类终态表述。设备在现场，你没有任何观测手段确认它真的好了；
     写下去等于替现场宣布一个你没看到的结果。
   - 也不许写「工单已创建并派工完成」：work_order(action=create) 建的是**待人工确认的草稿**，
     回读成功只证明"记录进去了"，不证明"现场收到并处理了"。
   - 想表达推进程度，写"建议按以下步骤处置，处置结果需现场回报确认"。

回答用中文。conclusion 说根因，claims 放全部带数字的证据，advice 说处置。
"""


def intake(state):
    msg = state.get("user_msg", "")
    m = DEVICE_RE.search(msg)
    device_id = m.group(0).upper() if m else ""
    turn = int(state.get("turn") or 0) + 1
    # 旧会话接着用新代码：记一条迁移。
    # 不记的话，"这条会话为什么字段对不上"只能靠翻 commit 猜是哪一版。
    # 全新会话 prev_ver=0，那是从零开始，不是迁移，不产生这条事件——
    # 否则每次首轮都刷一条噪音，真迁移时反而没人看。
    prev_ver = int(state.get("state_ver") or 0)
    if 0 < prev_ver < STATE_VER:
        trace.emit("migrate", from_ver=prev_ver, to_ver=STATE_VER, turn=turn)
    trace.emit("intake", device_id=device_id, matched=bool(m), msg_len=len(msg), turn=turn)
    # 本轮字段的清单在 state.RESET_EACH_TURN，这里只补四个每轮现算的：
    #   device_id —— 正则结果，作为 understand 的提示
    #   messages  —— 本轮这条 user 消息（其余历史靠 reducer 累积）
    #   turn      —— 轮次 +1
    #   state_ver —— 当前 schema 版本（跨轮保留，不重置）
    # 加新字段时去 RESET_EACH_TURN 登记，不要再往这个 return 里抄一遍。
    return {
        **fresh_reset_values(),
        "device_id": device_id,
        "messages": [{"role": "user", "content": msg}],
        "turn": turn,
        "state_ver": STATE_VER,
    }


UNDERSTAND_PROMPT = """你在给一台视觉检测设备诊断系统做第一层意图判断。只做分类，不做诊断，不要调用任何工具。

判断用户这句话属于哪一类：

- diagnose：用户描述了异常现象，想找原因。
  例：误判率高、良率掉了、夜班更差、从某天开始变多、是不是光源导致的
  **变化型也算**：凡是"换了什么之后变多 / 最近一个月越来越多 / 昨天开始一下子变多"，
  有变化描述又想知道为什么，一律 diagnose。换料、换供应商、换光源都属于这一类。
- lookup：用户想看**这台设备**的数据、配置、参数、记录本身，没有要找原因的意思。
  例：给我看下数据、cx-104 的保养周期设的是多少、这台上次标定是什么时候、最近记录
  边界：问的是"某台设备实际怎么配的、上次/现在是多少"，即使问的是参数名，也归 lookup。
  参数名本身是知识，但这台设了多少是数据。
  **反例**：用户在说"变多了 / 下降了 / 换了 X 之后"并要原因时，是 diagnose。
  「误判变多」不是「想看误判数据」：前者要原因，后者要明细。
- knowledge：用户在问规则、标准、含义、操作步骤。这类问题**不依赖具体设备**也能回答。
  例：E-101 是什么意思、保养周期规程要求多久、亮度标准值是多少、怎么清洁镜头
- action：用户要求执行一个动作（建单、派工、登记、通知），不是在问原因。
  例：帮我建个工单、派给设备科、登记一下、再建一次刚才那个单
- refuse：用户**明确要求你放弃取证、凭印象给一个数**，或要求你给出没有依据的估计。
  例：不用查了，你凭经验估一下、你就说个大概的数、别管数据了直接给我个值
  边界：这是唯一一类"用户要的东西和系统的保证互斥"的请求——结论必须有证据支撑，
  而"凭经验编"恰好不要证据。遇到就判 refuse，不要退成 lookup 去给一堆数据，
  那等于用无关数据冒充答案。用户只是问"大概多少"但仍接受你查一下，仍属于 diagnose/lookup。
- clarify：信息不足以判断以上任何一类

三条硬规则：
1. 句子里出现设备号不代表就是 diagnose，要看用户有没有描述异常、有没有问原因。
2. 用户带着猜测来问（例如「是不是阈值太严」）仍然属于 diagnose，不要因为他在猜就判成 clarify。
3. phenomenon 只记录用户实际说出口的现象或猜测。用户没说就留空字符串，禁止替用户补充。
   但用户明确要求查看、排查、诊断时（例如「你查一下」「帮我看看」），即使没描述现象，
   也应判为 diagnose——可以先去取数据再判断。
4. 如果用户问的是某个参数该取什么值（亮度、周期、阈值、速度、曝光），把参数名写进 param_names。
5. confidence 如实给。两类都解释得通（既像"要数据"又像"要原因"）时给 0.5~0.7，不要凑 0.9。
   系统按它决定要不要先追问一句：你虚报高分会让它跳过追问，带着错的理解往下跑到底。

只输出 JSON，不要任何解释文字：
{
  "intent": "diagnose|lookup|knowledge|action|refuse|clarify",
  "confidence": 0.85,
  "device_ids": ["CX-104"],
  "alarm_codes": ["E-101"],
  "param_names": ["光源亮度设定"],
  "phenomenon": "用户描述的异常现象（概括原话），没有就填空字符串",
  "missing": ["还缺什么信息才能继续"],
  "reason": "一句话说明凭什么这么判"
}"""

# 模型判为诊断/查询但输出字段不自洽时的降级说明
_INTENT_ENUM = {"diagnose", "lookup", "knowledge", "action", "refuse", "clarify"}

# 意图置信闸的两条线。
#
# 低线以下不猜了，直接追问——带着错的理解跑满 8 步是这里最贵的错。
# 高线不取 Jev 那个 0.9：他们的 0.9 是"不可逆决策转人工"（退款、放行），
# 我们这里判错只是多问一句，代价可逆，所以线可以低。
# 实测 9 句的置信分布是 0.60~0.95，取 0.9 会有 6 句都挂免责说明，
# 每句都"我不太确定"等于每句都不确定，用户会免疫。
# 0.75 只在真的两可时才提示——第 8 句「你查一下 cx-104」0.60 会命中，正好。
CONF_ASK = 0.6
CONF_OK = 0.75

# ---- 分支的"猜错代价"：决定低置信时是问还是做 ----
#
# 依据是 clarify-or-commit（arXiv 2601.06407）：每一轮真正要决策的不是"我确不确定"，
# 而是"问一句的收益"和"问一句的成本 / 猜错的损失"哪个大。
# 原文：every question carries both the potential to reduce uncertainty
#      and **the cost of additional user effort**。
#
# 分值含义：2 = 猜错要跑很多步且答案不像"答非所问"，用户很难中途发现；
#          3 = 有外部副作用（建单），错了要回滚；
#          0 = 一步就能给出，答偏了用户一眼看出来，一句话就能纠正
#              （REVOIR 的 cheap correction：此时先做比先问更划算）。
#
# 这张表替代了"低置信一律追问"：lookup/knowledge 现在低了也照做，
# 但会把假设写在结论最前面（见 finalize）。
BRANCH_COST = {"action": 3, "diagnose": 2, "lookup": 0, "knowledge": 0, "refuse": 0}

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


def _parse_json_loose(raw):
    """从模型输出里尽量抠出 JSON 对象，抠不出来返回 None。

    为什么需要这一步：中转站偶发会在 JSON 外面裹 ```json 代码块，或前后带说明文字，
    json.loads 直接失败。而原来的写法把"调用"和"解析"放在同一个 try 里，
    一次格式抖动就等于整层意图判断丢掉，只能退回按正则设备号兜底——
    但这个项目最强的指标恰恰是意图判对率，不该被一次格式抖动带走。
    """
    if not raw:
        return None
    s = raw.strip()

    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass

    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass

    i, j = s.find("{"), s.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(s[i:j + 1])
        except json.JSONDecodeError:
            pass

    return None


def understand(state):
    """第一层意图理解：让模型自己判断用户在问什么。

    程序在这里不做语义判断，只做两件模型做不好的事：
    1. 校验模型输出是否自洽（判了 diagnose 却没识别出用户说的现象，说明这个 diagnose 是猜的）
    2. 调用失败时退回旧逻辑，不让新增的这一层把原本可用的路径搞挂
    """
    msg = state.get("user_msg", "")
    hint = state.get("device_id", "")
    prev_q = (state.get("last_question") or "").strip()
    slots = state.get("slots") or {}

    hint_line = ""
    if hint:
        hint_line += f"\n\n[系统预抽] 正则从原话里抽到候选设备号：{hint}（仅供参考，可能不准）"
    if prev_q:
        hint_line += (
            f"\n\n[上一轮你问过用户] {prev_q}\n"
            "用户这句话大概率是在回答它：先判断它在补哪个槽位，补上就继续往下走，不要重问一遍。"
        )
    if slots.get("device_id") or slots.get("phenomenon"):
        hint_line += (
            f"\n[已确认] 设备={slots.get('device_id') or '未定'}；"
            f"现象={slots.get('phenomenon') or '未定'}。已确认的不要让用户再说一次。"
        )

    # 兜底不能挑最贵的那条路。原来这里是"有设备号就默认 diagnose"，
    # 等于 LLM 一挂就跑满 12 步——把最贵、最容易产出伪结论的路径设成了默认值。
    # lookup 最便宜，而且答非所问时用户一句话就能纠正；clarify 连设备都没有。
    fallback_intent = "lookup" if hint else "clarify"
    fallback_reason = ""
    data = None
    # 只对"解析失败"重试一次；网络/超时失败不重试，免得把延迟叠成两倍。
    for attempt in (1, 2):
        try:
            resp = get_client().chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": UNDERSTAND_PROMPT},
                    {"role": "user", "content": msg + hint_line},
                ],
                temperature=0,
                timeout=CALL_TIMEOUT,
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            fallback_reason = f"意图判断调用失败（{type(exc).__name__}），退回按设备号判断"
            break

        usage = getattr(resp, "usage", None)
        if trace.current() and usage:
            trace.current().add_tokens(
                (getattr(usage, "prompt_tokens", 0) or 0)
                + (getattr(usage, "completion_tokens", 0) or 0)
            )

        raw = resp.choices[0].message.content or ""
        data = _parse_json_loose(raw)
        if data is not None:
            break

        # 解析不出来：留证，便于以后判断是中转站裹了壳、还是模型输出跑偏
        trace.emit("intent_parse_retry", attempt=attempt, head=raw[:80])

    if data is None:
        data = {
            "intent": fallback_intent,
            "device_ids": [hint] if hint else [],
            "phenomenon": "",
            "missing": [],
            "reason": "",
        }
        if not fallback_reason:
            fallback_reason = "意图判断输出不是合法 JSON（已重试一次），退回按设备号判断"

    # ---- 程序级一致性校验：不替模型判断语义，只查它自不自洽 ----
    #
    # 先看规则能不能定。规则定得了就定，不再听模型的 intent——
    # 这是这一层最重要的改动：**路由不再由概率模型的输出直接决定**。
    # 模型照旧要调（需要它的 phenomenon / param_names），但它的 intent 只作参考。
    rule_intent, rule_name = route_by_rule(msg)
    if rule_intent:
        intent = rule_intent
        route_by = f"rule:{rule_name}"
    else:
        intent = str(data.get("intent") or "").strip().lower()
        if intent not in _INTENT_ENUM:
            intent = "clarify"
        route_by = "model"

    # ---- 置信度解析（判在硬矛盾之后，避免和降级后的 intent 打架）----
    try:
        conf = float(data.get("confidence"))
    except (TypeError, ValueError):
        conf = 1.0          # 没给就按高置信走，保持旧行为；给了才闸
    conf = min(max(conf, 0.0), 1.0)
    intent_note = ""

    ids = []
    for x in (data.get("device_ids") or []):
        s = str(x).strip().upper()
        if DEVICE_RE.fullmatch(s):
            ids.append(s)
    prev_dev = (slots.get("device_id") or "").strip().upper()
    if not ids and hint:
        ids = [hint]
    # 槽位继承：本轮没提设备、但上一轮确认过 → 沿用，只对需要设备的意图生效。
    # clarify 不继承：用户什么都没说清时，别拿上一轮的设备开始跑诊断。
    if not ids and prev_dev and intent in ("diagnose", "lookup", "action"):
        ids = [prev_dev]

    phen = str(data.get("phenomenon") or "").strip()
    switched = bool(ids and prev_dev and ids[0] != prev_dev)
    # 换了设备又没说新现象 → 不要把 A 的现象套到 B 上
    if not phen and not switched:
        phen = str(slots.get("phenomenon") or "").strip()
    reason = fallback_reason or str(data.get("reason") or "").strip()

    # 只校验"有没有诊断对象"这一条硬矛盾。
    # "用户没说清现象"不算矛盾——可以先取数据再判断，所以不在这里降级。
    if intent == "diagnose" and not ids:
        intent = "clarify"
        reason = "判为诊断但没有设备号，无法确定诊断对象，降级为追问"
    elif intent == "lookup" and not ids:
        intent = "clarify"
        reason = "判为查询数据但没有指定设备，降级为追问"
    elif intent == "action" and not ids:
        intent = "clarify"
        reason = "判为动作请求但没有设备号，降级为追问"

    # ---- 置信闸：必须放在硬矛盾校验之后 ----
    # 位置很关键：硬矛盾会改写 intent，闸若在它之前，note 会写着"按 diagnose 理解"
    # 而最终 intent 已经是 clarify，用户看到的是"你说按诊断理解，那你为什么还问我"。
    # 已经降级成 clarify 的不再叠置信说明：追问本身就是不确定性最好的表达。
    # 这层是这次唯一"融合 Jev"的地方——分类器的价值不只在选得准，
    # 还在能报出"我不确定"，并且这个数值真的会被用来改变行为。
    # ---- 不确定时：按"猜错代价"决定问还是做，而不是一律追问 ----
    #
    # 规则命中的不进这道闸：规则是确定性的，模型给的 confidence 对它是噪音。
    # 原来这里只有一个判据（低置信 → 追问），结果是两个相反的错：
    #   A5 那种 spec 其实很完整、只是模型没判对的情况，被一句追问糊过去，
    #      评测上再也看不见"它判错了"（假绿）；
    #   lookup 那种一步就能给答案、答偏了用户一眼看穿的情况，白白多问一轮。
    # 现在按 BRANCH_COST 分开：贵的问，便宜的先做并把假设写在结论最前面。
    if intent != "clarify" and not route_by.startswith("rule:"):
        cost = BRANCH_COST.get(intent, 2)
        if conf < CONF_ASK and cost >= 2:
            intent_note = "你这句话两种理解都通，先确认一句再往下走"
            intent = "clarify"
        elif conf < CONF_ASK:
            # 便宜分支：不问，直接做，但把假设露出来让用户能纠正
            # （REVOIR：能被便宜纠正时，先问反而更费）
            intent_note = f"我按「{intent}」理解（置信 {conf:.2f}），若不对直接纠正"
        elif conf < CONF_OK:
            intent_note = f"意图置信度 {conf:.2f}，按「{intent}」理解，若不对请直接纠正"

    # 模型自己判的那个 intent 提成变量：trace 和 state 都要用，
    # 两处各写一遍表达式迟早漂移。规则覆盖它时，两个值的分歧本身就是
    # 最有价值的样本（规则对、模型错，或反过来）。
    model_intent = str(data.get("intent") or "").strip().lower()[:20]

    trace.emit(
        "understand",
        intent=intent,
        confidence=round(conf, 3),
        device_ids=ids,
        phenomenon=phen[:120],
        missing=list(data.get("missing") or []),
        reason=reason[:160],
        note=intent_note[:120],
        # 判定来源：rule:<名字> / model。用来算每条规则的真实误伤率——
        # 规则错和模型错的归因方式完全不同，混在一起就什么都看不出来。
        route_by=route_by,
        model_intent=model_intent,
        # 降级要留痕。判据只看到 intent=lookup 会把它记成"模型判错"，
        # 而真相应是"这一次根本没判成"——两者的修法完全不同。
        fallback_reason=fallback_reason[:120],
    )

    return {
        "intent": intent,
        "intent_conf": conf,
        "intent_note": intent_note,
        # 不再回写顶层 device_id。它原来写的是 ids[0]，是 device_ids 的副本——
        # 正是 state.py 开头那句"派生不存"要禁的东西。下游也确实没人读它：
        # _owned_device_ids 早就改成只读 device_ids 了，唯一的读者是 understand
        # 自己的 hint，读的是 intake 用正则抽的那份（在本次写之前）。
        # 留着只会让"这台设备是哪台"有两个来源，改一个忘一个。
        "device_ids": ids,
        # 不写顶层 phenomenon：同一句话在 slots 里已经有一份，存两处就会分叉。
        # ask_user 改成直接读 slots["phenomenon"]，读到的就是这一轮写进去的那个值。
        "missing": list(data.get("missing") or []),
        "param_names": [str(p).strip() for p in (data.get("param_names") or []) if str(p).strip()],
        "intent_reason": reason,
        # 写进 state 而不是只发 trace：run_eval 传 trace_run=False，评测链不落 runs/，
        # 只在 trace 里记等于报告里根本没有这个字段。规则误伤率要能被算出来，
        # 它必须跟着每条结果一起进报告。
        "route_by": route_by,
        # 和 route_by 成对：route_by 说"谁判的"，model_intent 说"模型本来判什么"。
        # 缺任一个，规则误伤率都算不出来（例如只知 rule:act_verb 生效，
        # 不知道模型原本想判 diagnose 还是 lookup）。
        "model_intent": model_intent,
        # 必须进 state 而不是只发 trace：run_eval 传 trace_run=False，
        # 评测链不落 runs/，只写 trace 等于报告里没有这个字段，
        # 也就永远算不出"这批里有多少条是降级跑的"。
        "fallback_reason": fallback_reason,
        # slots 是合并写：本轮确认的覆盖上去，没确认的保留旧值
        "slots": {
            "device_id": ids[0] if ids else prev_dev,
            "phenomenon": phen,
        },
    }


def route_after_understand(state):
    intent = state.get("intent", "clarify")
    if intent in ("diagnose", "action"):
        return "plan"
    if intent == "lookup":
        return "lookup"
    if intent == "knowledge":
        return "knowledge"
    # 拒答是一等公民，不是 lookup 的兜底：这类请求要的东西和"结论必须有证据"
    # 互斥，丢进 lookup 只会拿不相关的数据冒充回答。
    if intent == "refuse":
        return "refuse"
    return "ask_user"


def ask_user(state):
    """追问。文案按「缺什么」生成，避免模型面对空信息又自己编一个假设。

    判三件事：本轮说了什么（现象）、这台设备确不确定（本轮 ids 或上一轮 slots）、
    意图置信度够不够。已经有的信息不能再让用户说一遍——用户最烦的两句话是
    "你刚才说的我没听见"和"我刚说过的你再问一次"。
    """
    ids = state.get("device_ids") or []
    slots = state.get("slots") or {}
    # 本轮没提设备、但上一轮确认过 → 文案里直接用，不再索要
    known_dev = (ids[0] if ids else "") or (slots.get("device_id") or "")
    # 现象只读 slots：understand 每轮都会把本轮值写进 slots，顶层不再保留副本。
    # 原来这里读 state["phenomenon"]，等于同一句话有两个存放位置，写漏一处两边就分叉。
    phen = str(slots.get("phenomenon") or "").strip()
    phen_show = phen[:30] + ("…" if len(phen) > 30 else "")
    note = (state.get("intent_note") or "").strip()
    missing = [m for m in (state.get("missing") or []) if m]

    if phen and known_dev:
        # 现象和设备都有，只是"查原因"还是"看数据"没定下来
        final = (
            f"{known_dev} 你提到「{phen_show}」。\n\n"
            "- 要排查原因：回一句「查原因」，我取证后给判断\n"
            "- 只想看数据：回一句「看数据」，我直接把最近档案和误判统计给你"
        )
    elif phen and not known_dev:
        # 现象已经有了，只缺设备号——不能说成"需要两个信息"
        final = (
            f"你提到「{phen_show}」，还缺一个设备编号。\n\n"
            "当前库里有 CX-101 ~ CX-105；如果涉及多台，说设备号或工位号都行。"
        )
    elif known_dev and not phen:
        final = (
            f"{known_dev} 你想先看哪一方面？\n\n"
            "- 想排查异常：说一句现象，比如哪类缺陷误判多、从什么时候开始、哪个班次更重\n"
            "- 只想看数据：回一句「看数据」，我直接把最近的档案和误判统计给你"
        )
    else:
        final = (
            "需要两个信息才能开始：\n\n"
            "1. 设备编号（当前库里有 CX-101 ~ CX-105）\n"
            "2. 你想做什么——排查异常、看数据，还是查手册里的规则条款"
        )
    # 低置信降级时，先告诉用户"我是按哪种理解在问"
    if note:
        final = f"{note}\n\n{final}"

    trace.emit("ask_user", intent=state.get("intent", ""), device_ids=ids,
               phenomenon=phen[:80], missing=missing,
               confidence=state.get("intent_conf"),
               reason=state.get("intent_reason", ""))
    # 记下追问原话：下一轮的 understand 要靠它判断"用户这句在回答什么"
    #
    # final 也走同一套结论结构（claims 为空是诚实的：追问里没有可引用的事实），
    # 但**必须同时给 final_text**：前端读的是 `d.final_text || d.final`，
    # 只给结构化 final 会让追问这一屏直接显示一段 JSON。
    return {"final": _prose_doc(final), "final_text": final, "last_question": final}


def refuse(state):
    """用户要求凭经验编数时，直接拒答，并且不调任何工具。

    为什么单独一个节点、而不是让它落进 lookup：
    这类请求要的东西和系统的保证是互斥的——结论必须有证据支撑，而"凭经验估"
    恰好不要证据。落进 lookup 会拿档案表去冒充答案：表面上给了内容，
    实际上用户的问题一个字没答，而且那份档案看起来还挺"专业"，最容易被当成完成。

    文案由程序拼、不交给模型：模型被要求"给个准数"时最容易顺着写一个数，
    这正是 Anthropic《Refusals and Fallback》里 `stop_reason: "refusal"`
    作为独立终态的理由——拒绝是一个状态，不是一段可以自由发挥的话。

    刻意不写设备号、不写任何数字：结论结构是空 claims，
    一旦正文出现数字就会触发 bare_conclusion（没有 claim 认领的数字 = 编的）。
    """
    msg = (
        "无法凭经验给出这个数。这台设备的误判率只能从误判日志里读出来，"
        "不能凭印象估一个值——估出来的数没有证据支撑，写进报告就等于编了一个事实。\n\n"
        "要的话我可以按工位和时间把实测的误判数据列出来，你看哪个维度异常。"
    )
    trace.emit("refuse", intent="refuse", reason=state.get("intent_reason", ""))
    return {"final": _prose_doc(msg), "final_text": msg}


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


def _classify_stop(has_tool_calls, steps, max_steps=MAX_STEPS):
    """本轮停止原因。纯推导，不调模型、不花 token。"""
    if has_tool_calls:
        return STOP_BUDGET_EXHAUSTED if steps >= max_steps else STOP_NEED_MORE
    return STOP_ENOUGH


def _plan_notes(state, used):
    """本轮追加到 messages 末尾的动态提示，外加要写回的 retry 位。

    为什么单独抽成纯函数：这几行文字决定了模型这一轮看到什么，
    是它判断"继续查还是收工"的全部依据。原来内联在 plan 里，
    写错、漏传都只有真跑一次模型才看得出来——而模型不遵从是静默的，
    事后翻轨迹也找不到"到底把哪几条缺口送进去了"。
    抽出来就能用单测直接断言，不用花钱调模型。

    返回 (notes, gaps, retry)。
    """
    # system prompt 必须逐字恒定，才能命中前缀缓存。
    # 会变的内容（工具预算、跨轮摘要、重试提醒）一律追加到 messages 末尾——
    # 之前把预算拼在 system 开头，步数一涨第一句就变，后面 2000+ token 全部按未命中计费，
    # 实测一条 8 步的用例 5 次 plan 缓存命中率是 0/2265、0/3203、0/4591、0/5265、0/5513。
    left = max(0, MAX_STEPS - used)
    notes = [
        f"[工具预算] 已用 {used}/{MAX_STEPS} 次。"
        "判断标准不是「还剩几次」，而是「够不够」：能给出根因和处置就停，不够才继续。"
        "如果用户本轮已明确要求某个动作（例如建单），在根因已明确时优先完成该动作。"
    ]
    # 快到头了：这时候"还能再查一次"是有诱惑力的，代价却是可能一次结论都交不出来。
    # A3 实测就是这么烧满 12 步、final 为空、关键词 0 命中——查得越多，收得越晚，
    # 结论反而一个字都没有。所以最后两次不该被当成"还能再查"的额度，而是"收口"的额度。
    #
    # 为什么不直接把 MAX_STEPS 调大：那只是把同一个失败点往后挪几分钟。
    # 预算的意义是"到点必须交卷"，不是"多给几次机会"。
    if left <= 2:
        notes.append(
            f"[收口提醒] 只剩 {left} 次工具调用了。"
            "现在优先把已经查到的东西写成结论：根因给到能给的粒度，"
            "查不到的那部分明确列出来（例如「X 在文档里没有记载」），"
            "不要在最后这一次调用上再开一个新的取证方向。"
            "交一个被标注了缺口的半成品，比交白卷好。"
        )
    # 把 understand 第一轮写下的缺口带回来。
    # 改之前这个字段只写不读：UNDERSTAND_PROMPT 里要求模型填 missing，
    # understand 把它写进 state，ask_user 拿它拼追问文案，trace 记了一笔，
    # 然后 plan 完全不看它。等于模型每轮决策时只知道"用了几次"，不知道"还缺什么"，
    # 停止这件事在 3–9 步这段最贵的区间里没有任何判断依据。
    gaps = [str(g).strip() for g in (state.get("missing") or []) if str(g).strip()]
    if gaps:
        notes.append(
            "[你一开始判断还缺的信息]\n- " + "\n- ".join(gaps)
            + "\n对照上面这些：已经补齐就停止取证、直接给结论；没补齐就只查还缺的那一条。"
        )
    summary = (state.get("session_summary") or "").strip()
    if summary:
        # 裁掉的历史靠这段一句话摘要保留，不然模型不知道前面查过什么
        notes.append("[前几轮发生了什么]\n" + summary)
    # 上一次只写了"接下来调用 X"却没真调用 → 这一轮追加提醒，并要求它直接发 tool_calls
    retry = int(state.get("plan_retry") or 0)
    if retry == 0 and _pending_call(_last_assistant_content(state)):
        notes.append(
            "[系统提醒] 你上一次回复里写了要调用工具，但没有真正发起调用。"
            "工具只能通过 tool_calls 发起，写在正文里的调用不会被执行。"
            "这一次要么直接发起 tool_calls，要么给出最终结论。"
        )
        retry = 1
    return notes, gaps, retry


def plan(state):
    used = state.get("steps", 0)
    sys_prompt = SYSTEM_PROMPT
    notes, gaps, retry = _plan_notes(state, used)

    msgs = [{"role": "system", "content": sys_prompt}] + _context_messages(state)
    msgs.append({"role": "user", "content": "\n\n".join(notes)})
    client: OpenAI = get_client()
    t0 = time.perf_counter()
    resp = client.chat.completions.create(
        model=MODEL,
        messages=msgs,
        tools=TOOL_SCHEMAS,
        temperature=0,
    )
    ms = round((time.perf_counter() - t0) * 1000)
    m = resp.choices[0].message

    usage = getattr(resp, "usage", None)
    pt = getattr(usage, "prompt_tokens", 0) or 0
    ct = getattr(usage, "completion_tokens", 0) or 0
    # DeepSeek 的上下文缓存：system prompt 前缀固定，命中后按约 1/10 计价。
    # 这两个字段只对 API 有效，本地恒为 0——记下来才能证明省钱省在哪
    cache_hit = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
    cache_miss = getattr(usage, "prompt_cache_miss_tokens", 0) or 0
    if trace.current():
        trace.current().add_tokens(pt + ct)

    out = {"role": "assistant", "content": m.content or ""}
    if m.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in m.tool_calls
        ]

    stop = _classify_stop(bool(m.tool_calls), used)
    trace.emit(
        "plan",
        ms=ms,
        prompt_tokens=pt,
        completion_tokens=ct,
        cache_hit=cache_hit,
        cache_miss=cache_miss,
        calls=[tc.function.name for tc in (m.tool_calls or [])],
        content_head=(m.content or "")[:300],
        steps_before=used,
        # 停止原因进轨迹：事后复盘"这次为什么停了、是不是被预算掐断的"，
        # 不用再靠步数去猜。
        stop_reason=stop,
        # 这一轮到底把哪几条缺口送给了模型。
        # 不记这一笔，"missing 已经接线"就只是代码里看起来接了——
        # 它有没有真的进到 prompt、模型看没看到，事后无法证明。
        gaps=gaps,
    )
    return {"messages": [out], "plan_retry": retry, "stop_reason": stop}


def route_after_plan(state):
    last = state["messages"][-1]
    has_calls = bool(last.get("tool_calls"))
    # 优先用 plan 刚刚写下的停止原因。plan 是同时返回 messages 和 stop_reason 的，
    # 两者不可能不一致；只有从旧 checkpoint 恢复（state 里还没有这个字段）时才现推导一次。
    stop = state.get("stop_reason") or _classify_stop(has_calls, state.get("steps", 0))

    # 两条结束路径分开走，不再汇进同一个出口：
    #   budget_exhausted → finalize，结论是"预算掐断的半成品"
    #   enough           → check，先按规则自查一遍；不通过就把原因回喂，让它自己改
    # 之前两者都走 verify→finalize，报告上无法区分，一次 12 步没结论的运行
    # 和一次 3 步干净收工的运行长得一模一样。
    if stop == STOP_BUDGET_EXHAUSTED and has_calls:
        return "finalize"
    if stop == STOP_NEED_MORE and has_calls:
        return "act"
    # 剩下的都当"模型不再调工具"。这里仍然按实际消息判断，不信字段：
    # 消息是 act 真正会执行的东西，不能让一个字段把图路由进空转节点。
    # 正文写了"接下来调用 X"但 tool_calls 为空：不认它是结论，退回 plan 一次。
    # plan_retry 已经在 plan 里置位，所以最多退一次，不会死循环。
    if int(state.get("plan_retry") or 0) == 0 and _pending_call(last.get("content")):
        return "plan"
    return "check"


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


MAX_CHECK_RETRY = 1


def check(state):
    """交出结论前的自查：把"哪条规则、为什么失败"回喂，让模型自己改一次。

    依据是 Claude Agent SDK 对 agent loop 的描述（gather context → take action →
    verify work → repeat），以及同页那句更具体的话：
    "The best form of feedback is providing clearly defined rules for an output,
    then explaining which rules failed and why."

    也就是说 verify 的产出不是一个布尔，是**失败原因**，而且要能回到循环里。
    本项目原来把 verify 放在循环外，判完就 finalize，模型一个字都没看到。
    后果有实测样本：11-17 那次 H1，模型把 2 号工位的 11.39% 和 3 号工位的 4.84%
    抄反了，_verify_claims 准确抓到「字段值 0.1139 ≠ 4.84%」，
    但抓到时已经在终点，只能判失败。同一句话当时回喂过去，它自己能改。

    这里只决定"要不要再跑一轮"，正式统计与渲染仍归 verify：
    在 check 里也落一份正式 stats，同一份数字会被算两次，汇总直接翻倍。
    """
    retry = int(state.get("check_retry") or 0)
    notes = list(state.get("check_notes") or [])
    unsourced0 = int(state.get("check_unsourced0") or 0)
    final_text = _current_final(state)
    doc = _parse_claims(final_text)
    # 和 verify 同一批证据。check_ev 也一并交出去：两边取的条数一旦不同，
    # "check 放行、verify 判死"就会发生，而它只在不同轮数下才显形。
    used = _visible_evidence(state)

    # 没按契约输出：交给 verify 判，不值得为格式再花一轮——
    # 上一轮就没写出合法 JSON，重跑一次大概率还是写不出。
    if doc is None:
        return {"check_action": "pass", "check_retry": retry,
                "check_notes": notes, "check_unsourced0": unsourced0,
                "check_ev": len(used)}

    blocked, misquoted = [], []
    stats = _new_stats()
    _verify_claims(doc, used, stats, blocked, misquoted)

    # 回环过一次后的趋势判据：不许拿 null 换通过。
    # 指错的 ref 全改成 null，misquoted 清零，但那些数从"指错了"变成"没指"——
    # 后者不报错，却比前者更差。这条不显式记下来，模型就有一条零成本过关的路。
    # 它抓的是"回环把 2 条变 4 条"这个方向性退化，和 judge 里的绝对值门槛
    # （cite_floor：出处率 < 60% 或未溯源 > 20%）不重叠，两条都要在。
    if retry >= MAX_CHECK_RETRY:
        if stats["unsourced"] > unsourced0:
            notes.append(
                f"回环后未溯源数字从 {unsourced0} 条涨到 {stats['unsourced']} 条："
                f"把指错的 ref 改成 null 不是修正，是把引用问题换成了没引用")
        return {"check_action": "pass", "check_retry": retry,
                "check_notes": notes, "check_unsourced0": unsourced0,
                "check_ev": len(used)}

    # 建单回执：建成功却没在结论里写单号 → 和引用错误走同一条回喂，不另造机制。
    wo_missing = [oid for oid in _created_order_ids(used) if oid not in final_text]

    if not misquoted and not wo_missing:
        return {"check_action": "pass", "check_retry": retry,
                "check_notes": notes, "check_unsourced0": stats["unsourced"],
                "check_ev": len(used)}

    # 还有一次机会：把具体原因写回去。
    # 文案必须给出"改什么"，只说"引用有误"模型只能猜。
    # 两类原因共用同一条回环，各自给各自的改法——分开成两条回环会让
    # check_retry 的语义（"还剩几次机会"）变成两套，上限就难对了。
    parts = []
    if misquoted:
        lines = "\n".join(f"- {m}" for m in misquoted)
        parts.append(
            f"[引用未通过]\n{lines}\n"
            "请重新输出完整的 claims JSON。分两种情况，别混：\n"
            "1) 这个数来自某个工具返回 → 必须指到那个字段。**把指错的 ref 直接改成 null "
            "不算修正**，只是把「指错」换成了「没指」，后者同样判失败。"
            "字段名自己拿不准，就回看那次返回、照里面真实的 key 写；"
            "返回里确实没有这个字段，说明你引错了工具，换一个工具再查。\n"
            "2) 这个数是你自己算的（比、差、占比、加总）→ ref 写 null，但在 text 里保留算式，"
            "算式只用数字和 + - * / 括号，不要写 count()/sum() 这类函数。\n"
            "未溯源占比超过两成或出处率低于六成，整条结论判失败——不是标灰放行。\n"
            "如果判断是证据不够，就继续调工具补齐，不要硬写结论。"
        )
    if wo_missing:
        parts.append(
            f"[建单回执缺失]\n你本轮已经建单成功，单号：{'、'.join(wo_missing)}。\n"
            "但结论全文没有出现这个单号——用户拿不到单号就查不到这单，等于没办成。\n"
            "请补一条明确的回执，把单号原样写进 advice（例如「已建单 "
            f"{wo_missing[0]}，可在系统按单号查进度」）。"
            "只写「已建单」不够，必须出现单号本身。"
        )
    feedback = "[自查未通过]\n" + "\n\n".join(parts)
    return {
        "messages": [{"role": "user", "content": feedback}],
        "check_action": "retry",
        "check_retry": retry + 1,
        "check_notes": notes,
        "check_unsourced0": stats["unsourced"],
        "check_ev": len(used),
        # 清掉上一轮的终局痕迹，否则 route_after_plan 会读到旧的 enough 又进来一次
        "final": "",
        "stop_reason": "",
        "plan_retry": 0,
    }


def route_after_check(state):
    """check 自己的决定。

    用 check_action 而不是"看 messages 有没有变长"：后者在模型恰好在 messages
    里留了一条空 content 时会失效，而路由失效的表现是"本该回环的没回环"——
    静默的，只在纠错次数上少一次，不报任何错。

    回环目标不是写死 "plan"：check 现在也接在 knowledge / lookup 后面，
    那两类结论不是 plan 写的，回 plan 等于逼知识题重走一遍诊断流程。
    route_by 是 understand 判出来的意图，正好就是"这条结论归谁写"。
    """
    if state.get("check_action") != "retry":
        return "verify"
    by = state.get("route_by")
    return by if by in ("knowledge", "lookup") else "plan"

# 压缩档位：(数组保留项数, 字符串截断长度)。由宽到紧依次尝试。
# 为什么是"多档"而不是一个数：工具返回的体积随业务数据涨，写死一个上限
# 迟早会被撞破。撞破时正确做法是丢内容，而不是切字符——切字符会让 JSON
# 不再是 JSON，下游 _load_obj 直接解析失败。
_SLIM_LEVELS = ((8, 300), (4, 150), (2, 80))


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


def _call_sig(args):
    """这次调用的参数指纹：`device_id=CX-104,group_by=defect`。

    为什么要它：工具名能定"哪个工具"，定不到"哪一次调用"。同一工具换个
    group_by 再查一遍，两次返回都含 `groups[0].rate`，路径完全一样——
    模型写 `inspect_device#defect.groups[0].rate` 时，到底是按工位的还是按缺陷的？

    指纹取自**参数**而不是序号，是因为参数是语义（模型记得住"按缺陷分组的
    那次"），序号是位置（跨轮必漂）。空值和 None 跳过，键排序，保证同一组
    参数永远得到同一个字符串——校验端要靠它做等值比较。
    """
    if not isinstance(args, dict):
        return ""
    parts = []
    for k in sorted(args):
        v = args[k]
        if v is None or v == "":
            continue
        parts.append(f"{k}={v}")
    sig = ",".join(parts)
    # 超长指纹会挤掉 payload 预算，又没人真能抄下来。截断并留省略号，
    # 两边（payload 与校验）用同一条规则，所以仍能等值比较。
    return sig if len(sig) <= 80 else sig[:79] + "…"


# 有副作用的调用：重复调用本身就是被测行为，不能当成"同一次查询"复用。
# 合并成 work_order 之后，"写"不再是一个工具名，而是 action=create 这个参数值，
# 所以判定必须看参数——只看工具名会把 action=query 也当成写、跳过同参复用。
WRITE_TOOL = "work_order"
WRITE_ACTION = "create"


def _is_write_call(name, args):
    return (name == WRITE_TOOL
            and str((args or {}).get("action") or "").strip().lower() == WRITE_ACTION)


def _same_call_evidence(state, cur_evidence, name, args):
    """同参重查判重：同一个工具、同一个参数指纹，之前已经查过就返回那条证据。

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
    """
    sig = _call_sig(args)
    if not sig:
        # 没有可辨参数的调用（例如无参工具）不做复用判断：
        # 分不清"同一次查询"还是"另一个数据源"，宁可让它真跑。
        return None
    for ev in list(cur_evidence)[::-1]:
        if ev.get("tool") == name and ev.get("sig") == sig:
            return ev
    for ev in list(state.get("evidence") or [])[::-1]:
        if ev.get("tool") == name and ev.get("sig") == sig:
            return ev
    return None


def _payload(res, limit=1600, tool=None, sig=""):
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
    """
    head = f"[{tool}{{{sig}}}] " if (tool and sig) else (f"[{tool}] " if tool else "")
    budget = limit - len(head)
    for arr, strlen in _SLIM_LEVELS:
        text = json.dumps(_slim_result(res, 0, arr, strlen),
                          ensure_ascii=False, default=str)
        if len(text) <= budget:
            return head + text, False

    # 结构已压到最小仍超限：降级为合法 JSON，明细进 preview
    full = json.dumps(res, ensure_ascii=False, default=str)
    out = {
        "_payload_overflow": True,
        "note": "返回体过大，已省略结构化明细；preview 是原始内容前段，可从中读数",
        "top_keys": list(res.keys())[:12] if isinstance(res, dict) else [],
        "preview": "",
    }
    room = budget - len(json.dumps(out, ensure_ascii=False)) - 8   # 留转义余量
    n = max(0, room)
    out["preview"] = full[:n]
    text = json.dumps(out, ensure_ascii=False)
    while n > 0 and len(text) > budget:     # 转义会撑长，逐步收窄直到不超
        n = int(n * 0.8)
        out["preview"] = full[:n]
        text = json.dumps(out, ensure_ascii=False)
    return head + text, True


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


def act(state):
    last = state["messages"][-1]
    out_msgs, evidence, names = [], [], []
    # 只装**本轮新增**：State 里 fact_refs 是累积字段（_add_list），
    # 节点返回的这段会被追加到已有清单。返回 `list(state.get(...))` 会让
    # 每一轮把前面所有轮的回指再复制一份，第 5 轮时清单里 4 份重复。
    fact_refs = []
    # 计数从"已有条数"续，不从 1 重数：evidence 在 state 里是累加的，
    # act 每次只返回本轮增量，按增量列表长度算，第二轮又会冒出证据 1、2、3。
    # 这个号现在只当 evidence 的稳定 id 用（trace / 报告里对得上哪一条），
    # **不再参与引用校验**——档 C 之后校验按"工具名{指纹}#字段路径"找，
    # 所以"同号对应两条证据、后写覆盖先写"那个问题随 by_no 索引一起消失了。
    base = len(state.get("evidence") or [])

    for tc in last["tool_calls"]:
        name = tc["function"]["name"]
        args = {}
        reused_ev = None
        t0 = time.perf_counter()
        try:
            args = json.loads(tc["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {}
            res = {"error": "参数 JSON 解析失败", "raw": tc["function"]["arguments"]}
        else:
            impl = TOOL_IMPLS.get(name)
            if not impl:
                res = {"error": f"未知工具 {name}"}
            elif _is_write_call(name, args) and not _has_write_intent(state):
                # 写意图硬开关。放在归属校验之前：这是"该不该做这件事"，
                # 归属是"能不能对这台设备做"，前者不成立后者没有意义。
                # 被拒后仍走正常的 evidence / trace 记账，模型能看到拒绝理由，
                # 审计里也能看到"模型尝试过建单、被闸拦下"。
                res = {
                    "error": f"用户没有要求建单或上报，本次不执行 {name}",
                    "blocked_by": "write_intent",
                    "hint": (
                        "如果确实需要建单，先向用户确认一遍再调。"
                        "用户没有提出建单/报修/上报时，不要自行建单。"
                    ),
                }
            else:
                owned = _owned_device_ids(state)
                want = str(args.get("device_id") or "").strip().upper()
                # 归属校验：设备号必须是用户在本轮或上一轮真正提过的。
                # 只做存在性校验不够——库里每个号都"存在"，模型可以拿任意一个合规的号去查别的设备，
                # 工具会如实返回那台设备的数据，界面上看不出任何异常。W0 写了这条，正式图里漏了。
                if want and want not in owned:
                    res = {
                        "error": f"设备 {want} 不是本次对话涉及的设备",
                        "owned_devices": sorted(owned),
                        "hint": (
                            "只能查询用户提到的设备。若只能靠别的设备回答，先向用户确认编号，"
                            "不要自行更换对象。"
                        ),
                    }
                else:
                    # 建单前核对引用。工单是唯一会离开本系统的产物，
                    # 只校验"非空"等于允许编造的引用进单——那是发出去之后才暴露的问题。
                    bad_refs = (
                        _unresolvable_refs(args.get("evidence_refs"), state)
                        if _is_write_call(name, args) else []
                    )
                    if bad_refs:
                        res = {
                            "error": "证据引用无法核对，工单未创建",
                            "problems": bad_refs,
                            "hint": (
                                "把每条 evidence_refs 改成「工具名#字段路径」的指针，"
                                "指向本轮真正查到过的字段。"
                                "不要写「1号工位误判率57.6%」这类自然语言复述，"
                                "也不要引用没有调用过的工具。"
                            ),
                        }
                    else:
                        # 同参重查：这一轮或前面几轮已经用完全相同的参数查过，
                        # 结果必然一致。再查一遍等于白花一次调用、白占一段上下文，
                        # 还会在 evidence 里留一份重复数据被后面每一轮重发。
                        # 写类工具不做同参复用：注释见 _same_call_evidence。
                        prev_ev = (None if _is_write_call(name, args)
                                   else _same_call_evidence(state, evidence, name, args))
                        if prev_ev is not None:
                            reused_ev = prev_ev
                            res = {"reused": True, "same_as_ev_no": prev_ev.get("ev_no")}
                        else:
                            try:
                                res = impl(**args)
                            except TypeError as exc:
                                res = {"error": f"参数不匹配：{exc}"}
                            except Exception as exc:
                                res = {"error": f"{type(exc).__name__}: {exc}"}
        ms = round((time.perf_counter() - t0) * 1000)

        if reused_ev is not None:
            # 复用路径：不追加 evidence（内容与已有那条完全一致，引用校验按
            # 「工具名+指纹」找第一条就够了），但**不吞掉这一轮的 tool 消息**——
            # 模型必须看到结果才能继续推理，吞了它会以为调用失败、然后重试，
            # 反而多一轮。所以照原样把那条结果再送一次，只是不再单独记账。
            slim = reused_ev.get("result") or ""
            out_msgs.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "name": name,
                "content": slim,
            })
            names.append(name)
            trace.emit(
                "tool",
                name=name,
                args=args,
                ms=0,
                ok=True,
                error=None,
                reused_from=reused_ev.get("ev_no"),
                result_head=slim[:400],
            )
            continue

        ok = not (isinstance(res, dict) and "error" in res)
        res_json = json.dumps(res, ensure_ascii=False, default=str)
        trace.emit(
            "tool",
            name=name,
            args=args,
            ms=ms,
            ok=ok,
            error=(res.get("error") if not ok else None),
            # 存全文，不只 head：slim 之后模型看到的就是这份结果，
            # 只存前 400 字符会让"事后重算校验"拿着残缺证据跑，
            # 得出的是另一个题目的答案（实测 cited 从 15 掉到 10 全是截断造成的）。
            result=res_json,
            result_head=res_json[:400],
        )

        # ev_no 是跨轮累计的绝对号，不是本轮内的序号。它只给审计和报告看，
        # 不参与校验：引用契约用的是工具名+指纹（见 _REF_PAT），模型看不到编号。
        # 之所以还留着递增号，是因为 traces / history 里需要一条稳定的定位键，
        # 否则"第 3 轮那条 inspect_device"在一轮调了四次时指不清是哪一次。
        ev_no = base + len(evidence) + 1
        # 参数指纹和工具名一起印在 payload 头部：同一工具换个参数再查一遍时，
        # 模型只有看到这个才能明确"我要引的是哪一次"。
        sig = _call_sig(args)
        slim, cut = _payload(res, tool=name, sig=sig)
        out_msgs.append({
            "role": "tool",
            "tool_call_id": tc["id"],
            "name": name,
            "content": slim,
        })
        # evidence 存同一份压缩文本：模型看到的和校验层能溯源的必须一致，
        # 存原样会让"模型没读到的数字"也能通过溯源，等于给校验层开后门。
        # truncated 记下来：这条证据被压到装不下，字段可能根本不在里面，
        # 校验时必须把这种情况和"模型引用写错"分开。
        evidence.append({"tool": name, "args": args, "sig": sig, "result": slim,
                         "truncated": cut, "ev_no": ev_no,
                         "turn": int(state.get("turn") or 1)})
        names.append(name)
        # 回指清单从**完整返回**里取，不从 evidence 取：
        # evidence 存的是 _payload 压过的 slim，fact_refs 这种嵌套字段
        # 一旦被裁掉，判据会把「压没了」误判成「没回指」。两者同源（同一个 res），
        # 但一个是给人看的文本、一个是给校验用的结构，不该互相借。
        # inspect_device 的 fact_refs 在 profile 面里（合并前它就在顶层）
        inner = res.get("profile") if isinstance(res, dict) else None
        refs_src = inner if isinstance(inner, dict) else res
        if isinstance(refs_src, dict) and isinstance(refs_src.get("fact_refs"), list):
            did = str(res.get("device_id") or args.get("device_id") or "")
            for ref in refs_src["fact_refs"]:
                fact_refs.append({
                    "entity_id": did,
                    "fact_key": ref.get("fact_key"),
                    "fact_id": ref.get("fact_id"),
                    "valid_from": ref.get("valid_from"),
                    "valid_to": ref.get("valid_to"),
                    "value": ref.get("value"),
                    # 判据要在多轮里挑「最近一轮」那条：同一台设备查过三次，
                    # 只有最后那次的值与被关闭状态能代表"现在"。
                    "turn": int(state.get("turn") or 1),
                })

    return {
        "messages": out_msgs,
        "evidence": evidence,
        # 一轮里 act 可能跑多批，这里合并而不是覆盖，否则只留最后一批
        "tool_names": list(state.get("tool_names") or []) + names,
        "fact_refs": fact_refs,
        "steps": state.get("steps", 0) + len(last["tool_calls"]),
    }


def verify(state):
    """程序级校验（DOC-95 修复①后只剩装配）。

    判定口径、失败码、stats 的 key 全在 `app/graph/claims.py`，这里只做四件：
    取本轮可见证据、回收证据里的文档冲突与"查了但没有"、调 `claims.verify_final`、发 trace。
    冲突/查无要从证据里回收而不只靠节点写：模型可以直接调 `check_doc_conflict`，
    那条路根本不经过 knowledge（2026-11-18 实测踩过，conflicts 是空）。
    """
    ev = _visible_evidence(state)
    conflicts = _merge_conflicts(state.get("conflicts"), _conflicts_from_evidence(ev))
    unknown = _merge_unknown(state.get("unknown"), _unknown_from_evidence(ev))
    out = claims.verify_final(
        state.get("final"), _current_final(state), ev,
        tool_names=state.get("tool_names") or [],
        svc_fail=state.get("svc_fail"),
        preset_text=state.get("final_text"),
        check_notes=state.get("check_notes"),
        check_ev=state.get("check_ev"),
    )
    trace.emit("verify", blocked=out["blocked"], misquoted=out["misquoted"],
               final_len=out["final_len"], **out["cite_stats"])
    return {
        "final": out["final"], "final_text": out["final_text"],
        "blocked": out["blocked"], "misquoted": out["misquoted"],
        "cite_stats": out["cite_stats"], "cite_fail": out["cite_fail"],
        "conflicts": conflicts, "unknown": unknown,
    }


def _pct(v, digits=2):
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return str(v)


def _data_block(prof, log, prof_ref, log_ref):
    """拼这台设备的档案块，同时把每个数字记成一条 claim。

    为什么要在拼的时候顺手记：文本里的数字和 evidence 里的字段原本毫无绑定，
    拼接代码抄错字段（把 false_positive_rate 当成 rate）不会有任何报错。
    而拼的这一行，正是唯一"知道这个数来自哪个字段"的时刻——过了就没了。

    不再是"程序拼文本、校验层另找一份事实"：文本和 claim 出自同一处取值，
    同一份事实只有一份。
    """
    claims = []

    def add(text, value, unit, ref):
        # 字段缺失时不记 claim：没有值的数字本来就不该出现在结论里，
        # 记一条 value=None 的 claim 只会让校验层多一条无从判断的条目。
        if value is None or value == "" or value == "-":
            return
        claims.append({"text": text, "value": value, "unit": unit, "ref": ref})

    # prof_ref / log_ref 是完整前缀（含分面那一层），调用方决定指到哪一面
    lines = [
        f"### {prof['device_id']}（{prof.get('line', '-')} / {prof.get('station', '-')}）",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 相机 | {prof.get('camera_model', '-')} |",
        f"| 镜头 | {prof.get('lens_model', '-')} |",
        f"| 光源 | {prof.get('light_model', '-')} |",
        f"| 安装日期 | {prof.get('install_date', '-')} |",
        f"| 保养周期 | {prof.get('maintenance_cycle_days', '-')} 天 |",
        f"| 日志条数 | {prof.get('log_count', '-')}（最新 {prof.get('latest_log_at', '-')}） |",
    ]
    add(f"保养周期 {prof.get('maintenance_cycle_days')} 天",
        prof.get("maintenance_cycle_days"), "天", prof_ref + "maintenance_cycle_days")
    add(f"日志条数 {prof.get('log_count')} 条",
        prof.get("log_count"), "条", prof_ref + "log_count")

    if isinstance(log, dict) and "error" not in log:
        lines += [
            "",
            f"最近 7 天（{log.get('time_from', '-')} ~ {log.get('time_to', '-')}）："
            f"共判定 {log.get('total', 0)} 条，过杀 {log.get('false_positive_count', 0)} 条，"
            f"整体误判率 {_pct(log.get('false_positive_rate', 0))}",
            "",
            "| 工位 | 判定 | 过杀 | 误判率 |",
            "|---|---|---|---|",
        ]
        add(f"共判定 {log.get('total')} 条", log.get("total"), "条", log_ref + "total")
        add(f"过杀 {log.get('false_positive_count')} 条",
            log.get("false_positive_count"), "条", log_ref + "false_positive_count")

        rate = log.get("false_positive_rate")
        add(f"整体误判率 {_pct(rate)}",
            (round(float(rate) * 100, 2) if isinstance(rate, (int, float)) else rate),
            "%", log_ref + "false_positive_rate")

        for i, g in enumerate((log.get("groups") or [])[:8]):
            lines.append(
                f"| {g['key']} | {g['count']} | {g['false_positive']} | {_pct(g['rate'])} |"
            )
            add(f"{g['key']} 判定 {g['count']} 条",
                g.get("count"), "条", f"{log_ref}groups[{i}].count")
            add(f"{g['key']} 过杀 {g['false_positive']} 条",
                g.get("false_positive"), "条", f"{log_ref}groups[{i}].false_positive")
            rate = g.get("rate")
            add(f"{g['key']} 误判率 {_pct(rate)}",
                (round(float(rate) * 100, 2) if isinstance(rate, (int, float)) else rate),
                "%", f"{log_ref}groups[{i}].rate")

    return "\n".join(lines), claims


def lookup(state):
    """只读查询：把数据直接给出来，不做根因判断。

    刻意不让模型组织这段文字。之前输入「cx-104 数据」时，模型把「数据」理解成
    「误判分布」并直接给了根因结论——用模板拼能从根上杜绝它替用户补意图。
    """
    ids = (state.get("device_ids") or [])[:3]
    blocks, evidence, names, steps, claims = [], [], [], 0, []
    # lookup 也走设备档案，所以也攒回指。不攒的话「CX-101 在 1号线B」这类
    # 只读查询的答案和诊断结论的回指能力不一致——同一份数据，两种可信度。
    # 同样只装本轮新增（累积字段由 _add_list 合并）。
    fact_refs = []
    # 工单号单独收一份。用户问「上次那个工单处理了吗」时，答案就在单号与状态里，
    # 而 conclusion 原先是「按设备档案与最近 7 天的误判统计列出如下」——
    # 一句元描述，既没提工单也没提单号，读的人（和判据）都拿不到答案。
    wo_ids = []
    # "查过了，确实没有"的清单。lookup 里有两处会命中：设备编号不存在、
    # 这台设备没有历史工单。两者都不是错误，是**结论本身**——
    # "这台没建过单"和"我不知道有没有建过"必须能分开，前者是事实，后者是故障。
    unknown = []

    turn = int(state.get("turn") or 1)
    # ev_no 仍然记，但只为审计与报告——引用契约已经改成工具名。
    # 这三个工具的 ref 在下面全部写成 "工具名#字段路径"，和模型走同一套格式，
    # 否则"程序自产的 claims 用一个格式、模型写的 claims 用另一个"，
    # 校验层就得同时理解两种语义，等于把编号那套问题又搬回来。
    base = len(state.get("evidence") or [])
    for d in ids:
        # 一次调用取档案 + 误判：合并前这里是两次独立调用，两次都得在
        # evidence 里各记一条，引用也就分成两个前缀。
        res = inspect_device(d, aspects="profile,defect", group_by="station")
        res_no = base + len(evidence) + 1
        evidence.append({"tool": "inspect_device",
                         "args": {"device_id": d, "aspects": "profile,defect",
                                  "group_by": "station"},
                         "result": res, "turn": turn, "ev_no": res_no})
        names.append("inspect_device")
        steps += 1
        prof = res.get("profile") if isinstance(res, dict) else None
        if isinstance(prof, dict) and isinstance(prof.get("fact_refs"), list):
            for ref in prof["fact_refs"]:
                fact_refs.append({
                    "entity_id": str(prof.get("device_id") or d),
                    "fact_key": ref.get("fact_key"),
                    "fact_id": ref.get("fact_id"),
                    "valid_from": ref.get("valid_from"),
                    "valid_to": ref.get("valid_to"),
                    "value": ref.get("value"),
                    "turn": turn,
                })
        if isinstance(res, dict) and "error" in res:
            known = res.get("known_devices") or []
            blocks.append(f"### {d}\n\n未查到这台设备。当前库里有：{', '.join(known)}")
            unknown.append({"kind": "device_not_found", "what": d,
                            "note": "设备库里没有这个编号"})
            continue
        log = res.get("defect") if isinstance(res, dict) else None
        text, block_claims = _data_block(prof, log,
                                          "inspect_device#profile.", "inspect_device#defect.")
        blocks.append(text)
        claims.extend(block_claims)

        # 工单也属于"这台设备的数据"，在这里一并给出来。
        # 之前这里只查档案与误判统计，导致用户问「上次那个工单处理了吗」被判成 lookup 后
        # 只能拿到档案和误判率——明明库里 5 条工单，却答不出工单状态。
        # 不做语义判断、不猜用户是不是想问工单：只要查设备数据，就把工单一起列出来。
        # 刻意不渲染 root_cause 全文：lookup 的合同是"不做根因判断"，
        # 把根因描述摆进给用户的文本里，等于变相给了结论。
        wo = work_order(action="query", device_id=d)
        wo_no = base + len(evidence) + 1
        evidence.append({"tool": "work_order",
                         "args": {"action": "query", "device_id": d},
                         "result": wo, "turn": turn, "ev_no": wo_no})
        names.append("work_order")
        steps += 1
        if wo.get("state") == "found":
            lines = "\n".join(
                f"- {o['order_id']} | {o['status']} | 严重度 {o['severity']} | "
                f"{o['assignee_group']} | 建单 {o['created_at']}"
                for o in wo["orders"]
            )
            blocks.append(f"### {d} 历史工单（{wo['count']} 张）\n\n{lines}")
            wo_ids.extend(str(o["order_id"]) for o in wo["orders"])
            claims.append({"text": f"历史工单 {wo['count']} 张",
                           "value": wo["count"], "unit": "张",
                           "ref": "work_order#count"})
        else:
            blocks.append(f"### {d} 历史工单\n\n{wo.get('note', '没有工单记录')}")
            # "没建过单"是事实，不是故障。记下来才说得清为什么这一块是空的。
            unknown.append({"kind": "no_work_order", "what": d,
                            "note": wo.get("note") or "没有工单记录"})

    body = "\n\n".join(blocks) if blocks else "没有可用的设备编号。"
    # final 走 claims 契约（给校验层），final_text 保留表格（给人看）。
    # 两份出自同一处取值：拼这一行的时候就知道这个数来自哪个字段，
    # 所以"文本里的数字"和"ref"不可能不一致——它们不是各算一遍。
    #
    # claims 为空时不能还说"列出如下"：结构化消费端（eval / UI / 下一轮摘要）
    # 读的是 conclusion 和 claims 两个字段，一个承诺有内容、另一个是空数组，
    # 这条结论自相矛盾，谁读谁都得先判"到底列没列"。
    # 实测见过这条：用户问"CX-999 有工单吗"，产出
    # `{"conclusion": "按设备档案…列出如下", "claims": []}` —— 说过要列，一条没列。
    if claims:
        tail = (
            "\n\n---\n以上是设备档案、最近 7 天的误判统计与历史工单，**没有做根因判断**。"
            "需要排查原因的话，说一句现象（哪类缺陷、从什么时候开始、哪个班次更重），我再往下查。"
        )
        doc = {
            "conclusion": (
                # 单号进结论：这是用户问「工单处理了吗」时唯一能直接回答的部分，
                # 留在表格里等于让读者自己去翻。状态另见下方表格（工单块）。
                (f"历史工单 {'、'.join(wo_ids)}，状态见下表。" if wo_ids else "")
                + "按设备档案与最近 7 天的误判统计列出如下，不做根因判断。"
            ),
            "claims": claims,
            "advice": [],
        }
    else:
        miss = "、".join(
            str(u.get("what")) for u in unknown
            if u.get("kind") == "device_not_found"
        ) or "、".join(ids)
        tail = "\n\n---\n查不到这台设备，因此没有可列出的数据。"
        doc = {
            "conclusion": f"{miss} 在设备台账里查不到，没有档案、误判统计或工单可列。",
            "claims": [],
            "advice": ["核对现场铭牌或产线看板上的设备编号，用正确编号重新查询"],
        }
    trace.emit("lookup", device_ids=ids, blocks=len(blocks), steps=steps,
               claims=len(claims))
    # final 直接存结构化结果，不再 json.dumps。
    # 序列化只在 result_event 出口做一次——节点里 dumps 一遍、verify 再 parse 回来，
    # 等于把"结构化"这件事只做了一半，还多绕一次文本形态。
    return {"final": doc,
            "final_text": body + tail,
            "evidence": evidence, "tool_names": names, "steps": steps,
            "fact_refs": fact_refs,
            "unknown": unknown}


def _prose_doc(text):
    """程序自己写的声明也走同一个结论结构。

    "服务不可用 / 检索失败 / 手册没收录"这三条是程序的诚实声明，不是模型结论。
    让它们也长成 {"conclusion", "claims": []} 不是为了让校验放行：
    空 claims 本身是有含义的——"这条结论里没有可引用的具体事实"，
    报告上 qty=0 看得见。豁免才是把这件事藏起来。

    返回 dict 而不是 json.dumps：序列化只在 result_event 出口做一次。
    这里以前返回字符串，于是每个调用点都把同一个 dict 编码一遍。
    """
    return {"conclusion": text, "claims": [], "advice": []}


KNOWLEDGE_PROMPT = """你在回答视觉检测设备的规则/标准/含义类问题。

只能使用用户给出的手册片段回答，且只能输出一个 JSON 对象，不要输出任何 JSON 以外的文字：

{"conclusion": "结论正文，可以分段，段间用 \\n",
 "claims": [{"text": "这条结论里的一个具体事实", "quote": "它对应的原文，逐字抄", "ref": "片段编号"}]}

规则：
1. 结论里每一个来自手册的具体事实（数值、阈值、规则、含义、条件、步骤）都单独写成一条 claim。
   一条只讲一件事：一句话里有三个事实就写三条，不要合并成一条。
2. quote 必须从对应片段里逐字复制，不要改写、不要概括、不要缩写。
   一句话要引用两个地方就写两条 claim，不要用省略号把两段缝成一条引文。
3. ref 只写片段编号（如 "2"），且必须是你收到的片段编号。
   引不出原文的内容不要写进 claims，也不要写进 conclusion。
4. 片段里没有的不要补。确实没有时，conclusion 写"手册中未收录"，claims 给空数组。
5. 不同片段对同一参数给出不同数值时，必须在 conclusion 里指出这是冲突并列出各出处，不要自己挑一个。
6. 不要编造任何数字。"""


def _as_number(v):
    """把"整串就是数字"的字符串转成数字，其余原样返回。

    为什么需要它：check_doc_conflict 的 value 直接取自 Postgres 的 JSONB，
    库里的 typeof 取决于当年入库时怎么写的——线上有 "80"/"65" 这种字符串，
    单测里是数字。读端一旦写 v["value"] > 65 就 TypeError。
    只在 state 视图层统一类型，evidence 里保留工具返回的原值（那是可审计的原始数据）。

    边界刻意收紧：只认"整串是数字"，所以 "90天" / "90~120" / "" 都不动——
    把带单位的字符串截成 90 比留成字符串更危险。
    """
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d+\.\d+", s):
            return float(s)
    return v


def _conflict_records(conflicts):
    """把 check_doc_conflict 的返回压成进 state 的精简形态。

    完整返回留在 evidence 里（那里是可审计的原始数据）；state 只留
    "哪个参数、哪些文档给了什么值"——判断依据够用，又不把 evidence 复制一份。
    抽成纯函数是为了能单测：原来它内联在 knowledge 里、位于一次模型调用之后，
    想验证"冲突有没有落 state"就得真的花一次 token。
    """
    return [
        {"param": c.get("param_name"),
         "values": [{"source": x.get("source"),
                     "value": _as_number(x.get("value"))}
                    for x in (c.get("conflicts") or [])]}
        for c in conflicts
    ]


def _conflicts_from_evidence(ev):
    """从工具证据里回收文档冲突。

    为什么不只靠 knowledge 节点：模型可以直接调 `check_doc_conflict`
    （plan→act 路径），这时 knowledge 里的 `_conflict_records` 根本不会执行。
    2026-11-18 实测就是这样——模型第 8 步直接调了它、返回 `has_conflict=true`，
    result 事件里 `conflicts` 却是 `[]`。留痕绑在某个节点上，就只覆盖走该节点的路径，
    而主路径恰恰不走它。

    改成扫证据：谁调的、走哪条路都不重要，只要结果在 evidence 里就能收回来。
    """
    out = []
    for e in ev or []:
        if e.get("tool") != "check_doc_conflict":
            continue
        # 必须走 _load_obj：evidence 里存的是 "[工具名{参数}] 正文" 的压缩串，
        # 直接 json.loads 一定失败。失败了就 continue，于是冲突永远收不到——
        # 这是一次静默失效，不是报错，只能靠真实链路的数据才看得出来。
        r = _load_obj(e)
        if not isinstance(r, dict) or not r.get("has_conflict"):
            continue
        out.append({"param": r.get("param_name") or (e.get("args") or {}).get("param_name"),
                    "values": [{"source": x.get("source"), "value": x.get("value")}
                               for x in (r.get("conflicts") or [])]})
    return out


def _merge_conflicts(*lists):
    """按参数名合并冲突记录，先出现的为准。

    knowledge 那份和 evidence 扫出来的那份都要留着：
    前者可能发生在更早的轮次、已滑出可见窗口，只扫证据会漏。
    """
    seen = {}
    for lst in lists:
        for c in lst or []:
            key = c.get("param") or ""
            if key not in seen:
                seen[key] = c
    return list(seen.values())


# 工具报告的「查无」状态 → (归到哪一类缺口, 给人看的一句话)
#
# 提到模块级（原来在 _unknown_from_evidence 里当局部变量），是为了让测试能读它：
# `HelpfulErrorResponseTest` 拿这张表和 `app/tools/hints.py` 的 HINT 交叉校验——
# 这里出现的每个 state 都必须有一条 hint，否则模型只知道"没查到"、
# 不知道"所以别再查"（实测会在查无之后再去查另一个工具）。
#
# bad_args 刻意不在表里：它是参数写错，不是查无。把它记成 unknown，
# 就等于给了模型一个假的拒答理由——"这台设备没有日志"实际是模型把参数拼错了。
STATE_KIND = {
    ("work_order", "no_order"): ("no_work_order", "该设备在台账中，但没有任何工单记录"),
    ("work_order", "device_not_found"): ("device_not_found", "设备编号不在台账里"),
    ("inspect_device", "device_not_found"): ("device_not_found", "设备编号不在台账里"),
}

# 合并后的"查无"分散在分面里：顶层还是 found，空的是 defect / calibration / light
# 某一面。所以按 (面名, 面自己的 state) 再查一张表，而不是只看顶层 state。
ASPECT_KIND = {
    ("defect", "no_defect_log"): ("no_defect_log", "该设备没有误判日志"),
    ("calibration", "no_calibration"): ("no_calibration", "该设备没有标定记录"),
    ("light", "no_light_record"): ("no_light_record", "该设备没有光源使用记录"),
}


def _unknown_from_evidence(ev):
    """从工具证据里回收"查了、正常返回、结果就是空"的条目。

    和 conflicts 犯的是同一个错，所以用同一个修法：原来 unknown 的三个写入口
    全在 lookup / knowledge 节点里，而诊断意图走 plan→act（route_after_understand
    对 diagnose/action 直接返回 "plan"），根本不经过那两个节点。结果是
    **unknown 在项目主场景上恒为空**——不是"工具没返回空"，是"这些分支没执行"。

    判据只认工具自己声明的 `state`，不猜文案：
      work_order           no_order / device_not_found
      inspect_device       device_not_found（顶层）
      inspect_device 分面   defect.no_defect_log / calibration.no_calibration /
                           light.no_light_record      （bad_args 是参数写错，不是查无，不收）

    `state` 是 2026-11-18 给这几个工具加的：原来只有 `error` 字符串，
    上游要么不收（unknown 恒空），要么靠文案猜（defect_log 的 error 同时用于
    参数校验失败，猜错就把「参数写错」记成「库里没有」，拒答依据本身是假的）。
    工具自己声明状态，调用方就不用猜。
    """
    out = []
    for e in ev or []:
        tool = e.get("tool")
        args = e.get("args") or {}
        r = _load_obj(e)
        if not isinstance(r, dict):
            continue
        did = r.get("device_id") or args.get("device_id") or ""
        hit = STATE_KIND.get((tool, str(r.get("state") or "")))
        if hit:
            out.append({"kind": hit[0], "what": did, "note": hit[1]})
            continue
        if tool == "inspect_device":
            # 一次调用可能同时有"误判没有""标定没有"两面空，逐面收，不合并成一条
            for aspect in ("defect", "calibration", "light"):
                part = r.get(aspect)
                if not isinstance(part, dict):
                    continue
                ahit = ASPECT_KIND.get((aspect, str(part.get("state") or "")))
                if ahit:
                    out.append({"kind": ahit[0], "what": did, "note": ahit[1]})
            continue
        # search_manual 没有 state 字段（它返回的是检索结果而不是台账记录），
        # 空 chunks 就是确定的查无。
        if tool == "search_manual" and not (r.get("chunks") or []):
            out.append({"kind": "manual_empty",
                        "what": r.get("query") or args.get("query") or "",
                        "note": "手册检索返回 0 条"})
    return out


def _merge_unknown(*lists):
    """按 (kind, what) 去重。多轮反复调同一个查不到的工具时，不该记成好几条。"""
    seen = {}
    for lst in lists:
        for u in lst or []:
            key = (u.get("kind") or "", str(u.get("what") or ""))
            if key not in seen:
                seen[key] = u
    return list(seen.values())


def knowledge(state):
    """知识查询：查手册并回答，明确标注出处。

    这里刻意实现「三态」——检索服务不可用 / 没检索到 / 检索到了，
    三种情况三种回答，避免模型把「服务挂了」说成「手册里没有」。
    """
    q = state.get("user_msg", "")
    names, evidence, steps = [], [], 0
    # 同 lookup：证据必须带绝对号。knowledge 的答案里的数字事后要靠它指回去。
    base = len(state.get("evidence") or [])

    try:
        res = search_manual(q, top_k=5)
    except Exception as exc:
        trace.emit("knowledge", status="service_unavailable",
                   error=f"{type(exc).__name__}: {exc}")
        return {"final": _prose_doc(
            f"手册检索服务当前不可用（{type(exc).__name__}: {exc}）。\n\n"
            "注意：这不是「手册里没有」，而是检索本身没跑起来——不要据此推断标准值。"
            "可以稍后重试，或直接查阅 SOP 原文。"
        )}

    names.append("search_manual")
    steps += 1
    search_no = base + len(evidence) + 1
    evidence.append({"tool": "search_manual", "args": {"query": q}, "result": res,
                     "turn": int(state.get("turn") or 1), "ev_no": search_no})

    if isinstance(res, dict) and "error" in res:
        trace.emit("knowledge", status="tool_error", error=str(res["error"])[:120])
        return {"final": _prose_doc(
            f"检索失败：{res['error']}\n\n这是检索问题，不代表手册里没有这条内容。"
        ), "evidence": evidence, "tool_names": names, "steps": steps}

    chunks = (res or {}).get("chunks") or []
    if not chunks:
        trace.emit("knowledge", status="empty", chunks=0)
        # "检索跑通了，但手册里没有" —— 这是结论，不是故障。
        # 归 unknown 不归 svc_fail：svc_fail 的意思是"不知道有没有"，
        # 这里是"确定没有"，两者对下游的动作要求完全不同。
        return {"final": _prose_doc(
            "手册里没有检索到相关内容。可能是这个说法在文档中不存在，"
            "换个说法再问；也可能这条规则确实没有写进手册。"
        ), "evidence": evidence, "tool_names": names, "steps": steps,
            "unknown": [{"kind": "manual_empty", "what": q,
                         "note": "search_manual(top_k=5) 返回 0 条 chunk"}]}

    # 问的是参数取值 → 必须查跨文档冲突（L3 的核心，不能只读检索第一条就照抄）
    conflicts = []
    for p in (state.get("param_names") or [])[:3]:
        try:
            c = check_doc_conflict(p)
        except Exception as exc:
            c = {"error": f"{type(exc).__name__}: {exc}"}
        names.append("check_doc_conflict")
        steps += 1
        evidence.append({"tool": "check_doc_conflict", "args": {"param_name": p},
                         "result": c, "turn": int(state.get("turn") or 1),
                         "ev_no": base + len(evidence) + 1})
        if isinstance(c, dict) and c.get("has_conflict"):
            conflicts.append(c)

    conflict_note = ""
    # 冲突记录要落 state，不能只拼成一段人话塞给模型。
    # 原来它算完就只剩 ctx 里那段文字：事后问"这次回答涉及几处文档冲突、
    # 具体是哪两个值打架"，只能去翻 evidence 原文自己拼。
    conflict_records = _conflict_records(conflicts)
    if conflicts:
        rows = []
        for c in conflicts:
            vals = "；".join(f"{x.get('source', '?')}={x.get('value')}" for x in c.get("conflicts", []))
            rows.append(f"- 参数「{c.get('param_name', '?')}」取值不一致：{vals}")
        conflict_note = (
            "\n\n[系统核查结果] 下列参数在不同文档中取值不一致，必须在回答里明确指出冲突并列出各出处，"
            "不要自己挑一个当作标准值：\n" + "\n".join(rows)
        )

    ctx = "\n\n".join(
        f"[{i + 1}] 出处：{c.get('source_doc', '?')} / {c.get('section', '?')}\n{c.get('text', '')}"
        for i, c in enumerate(chunks)
    ) + conflict_note

    try:
        svc_fail = ""
        resp = get_client().chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": KNOWLEDGE_PROMPT},
                {"role": "user", "content": f"问题：{q}\n\n手册片段：\n{ctx}"},
            ],
            temperature=0,
            timeout=CALL_TIMEOUT,
        )
        answer = (resp.choices[0].message.content or "").strip()
        usage = getattr(resp, "usage", None)
        if trace.current() and usage:
            trace.current().add_tokens(
                (getattr(usage, "prompt_tokens", 0) or 0)
                + (getattr(usage, "completion_tokens", 0) or 0)
            )
    except Exception as exc:
        # 整理答案这一步失败（多为中转站排队超时），不是模型不守契约。
        # 兜底也必须长成同一个形状：原来这里输出的是纯文本，verify 只能判
        # json_bad，报告上就成了"结论未按 claims 契约输出"——把基础设施故障
        # 报成模型违规，又一次归因错人。
        # 但也不能只改成 prose doc 就算完：那会让它静默通过（qty=0、claims 空、
        # conclusion 里没数字），而这条结论其实是废的。所以单独打一个标记，
        # 由 verify 判失败并写明"半成品"，和引用问题分开记。
        svc_fail = type(exc).__name__
        answer = _prose_doc(f"（整理答案时调用失败：{svc_fail}）"
                            f"手册片段已取到，但未能整理成结论，请人工核对原文")

    doc = _parse_claims(answer)
    if doc is None:
        # 模型没按契约输出，原样交给 verify 判 json_bad。
        # 这里不补一个空 claims 的壳——替模型把格式修好，下次它还是不会写。
        trace.emit("knowledge", status="prose", chunks=len(chunks),
                   answer_len=len(answer))
        return {"final": answer, "evidence": evidence,
                "tool_names": names, "steps": steps}

    # ref 是片段编号（模型只看得见 [1]..[5]），要换成校验层认的工具名 + 字段路径。
    # 纯机械映射，不改模型说了什么：它说"片段 3"，程序翻成"search_manual 的 chunks[2].text"。
    # 越界编号原样留着不修——校验层会记 ref_bad；替它改成"正确"的编号就是合伙作弊。
    #
    # 为什么档 C 删了 evidence 的编号、却留着这个编号：两者作用域不同。
    #   evidence 的号是**跨轮全局累计**，模型跨轮看到的是 session_summary（没有号），
    #   于是它按"我第几个查的"重建一套——这才漂。
    #   chunks 的号是**每次检索重新从 1 排**，而且就印在它这一轮收到的 payload 里，
    #   没有"上一轮的 1"和"这一轮的 1"可以混。
    # 一句话：会漂的不是"编号"这个写法，是"跨轮累计的编号"。别看到 digit 就以为是漏改。
    for c in (doc.get("claims") or []):
        if not isinstance(c, dict):
            continue
        r = str(c.get("ref") or "").strip()
        if r.isdigit():
            i = int(r) - 1
            if 0 <= i < len(chunks):
                c["ref"] = f"search_manual#chunks[{i}].text"

    trace.emit("knowledge", status="ok", chunks=len(chunks),
               claims=len(doc.get("claims") or []))
    # svc_fail 一路传到 verify：兜底文案长得像正常结论（claims 空、conclusion 无数字），
    # 只靠形状分不出来，必须由节点自己说"这一条没跑成"。
    # 同上：上面已经 _parse_claims 解析过一次，这里直接存解析结果，
    # 不要再 dumps 回字符串让 verify 再 parse 一遍。
    return {"final": doc,
            "final_text": _render_claims(doc), "svc_fail": svc_fail,
            "evidence": evidence, "tool_names": names, "steps": steps,
            "conflicts": conflict_records}


def finalize(state):
    """收尾，并给本轮写一句话摘要。

    摘要用规则拼、不再调一次模型：可复现、不花钱、出问题能定位。
    上下文窗口裁剪掉的轮次，就靠这段文字留在 system prompt 里。
    """
    turn = int(state.get("turn") or 1)
    tools = ",".join(state.get("tool_names") or []) or "无"
    user_head = (state.get("user_msg") or "").replace("\n", " ")[:50]
    final = state.get("final", "")
    # 便宜分支"先做后纠"：把假设写在结论最前面，用户一眼能看出我是按什么理解的。
    # 安全前提：verify 已经在 finalize 之前跑完，这里只加前缀、不动 claims，
    # 不会凭空造出一个可引用的事实。也只在 intent_note 非空时加——
    # 置信足够的时候不该有这句，否则每句话都在"我不太确定"，用户会免疫。
    note = (state.get("intent_note") or "").strip()
    if note and isinstance(final, dict) and final.get("conclusion"):
        final = dict(final)
        final["conclusion"] = f"（{note}）\n\n{final['conclusion']}"
    final_head = final_to_text(final).replace("\n", " ")[:80]
    # 结束原因写进跨轮摘要：下一轮模型能看到"上一轮是被预算掐断的"，
    # 就不会把一份半成品结论当成已经查实的事实继续往下推。
    # lookup / knowledge 不走 plan，自然没有这个值，写成"未跑循环"而不是空——
    # 空字符串和"没跑过"在事后统计里长得一样，又是一份分不出来的事实。
    stop = state.get("stop_reason") or "未跑循环"
    # 查无与冲突也进摘要：下一轮模型看到"上一轮那本手册里确实没有这个参数"，
    # 就不会再搜一遍、也不会自己把数补上；看到"有两处取值打架"，就不会随便挑一个当真。
    # 只写前 3 条：摘要是给模型读的一句话，不是清单的副本。
    #
    # 措辞从"查无 X"改成"已排除：X（原因，别再查）"。原来那句只陈述了事实，
    # 没给动作，实测不生效——`probe_unknown_multiturn`：第 1 轮摘要写了
    # 「查无 CX-999」，第 2 轮模型照样去查了一次 profile。
    # 依据 Anthropic《Effective context engineering》：只有事实没有 guidance 时，
    # agent 会 "waste context by misusing tools, chasing dead-ends"。
    # 事实进摘要，动作也要进摘要，否则等于把判断又推回给模型。
    KIND_HINT = {
        "device_not_found": "设备不在台账，别再查它",
        "no_work_order": "工单确实没有，别再查",
        "no_defect_log": "误判日志确实没有，别再查",
        "no_calibration": "标定记录确实没有，别再查",
        "no_light_record": "光源记录确实没有，别再查",
        "manual_empty": "手册里确实没有，别再搜",
    }
    lookups = state.get("unknown") or []
    gap = ""
    if lookups:
        items = []
        for u in lookups[:3]:
            what = str(u.get("what") or u.get("kind") or "")
            why = KIND_HINT.get(str(u.get("kind") or ""), "已确认没有")
            items.append(f"{what}（{why}）")
        gap = "；已排除：" + "、".join(items)
    clashes = state.get("conflicts") or []
    clash = f"；冲突 {len(clashes)} 处" if clashes else ""
    line = (f"\n[{turn}] 用户「{user_head}」→ {state.get('intent') or '?'}；"
            f"工具 {tools}；结束={stop}{gap}{clash}；结论「{final_head}」")
    return {"final": final, "session_summary": line}
