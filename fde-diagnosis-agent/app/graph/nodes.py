"""图节点。

设计原则：L2 方向判断完全交给模型——代码里不出现"如果某工位误判率高就查光源"这类分支。
程序只做三件模型做不好的事：L1 信息补全、工具执行、结论校验。

本文件只放**节点与路由**。判定策略在 `policy.py`，取数与上下文搬运在 `io.py`，
答案拼装在 `compose.py`（2026-11-30 方案 A，DOC-99）。依赖方向单向：
nodes → compose → io → policy，反方向的 import 一律视为设计错误。
"""

import json
import re
import time
from datetime import datetime, timedelta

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
from app.graph.llm import CALL_TIMEOUT, MODEL, chat_kwargs, get_client
from app.graph.state import STATE_VER, fresh_reset_values
from app.tools import TOOL_IMPLS, TOOL_SCHEMAS
from app.tools.inspect import inspect_device
from app.tools.manual import check_doc_conflict, search_manual
from app.tools.workorder import work_order

# DOC-95 修复（方案 A，2026-11-30）：判定 / 取数 / 拼装三层的纯函数已搬到
# `policy.py` / `io.py` / `compose.py`，这里按原样 re-export。
# 为什么不是"改调用方"：`tests/test_guardrails.py` 直接调 `nodes._call_sig` 这类
# 内部函数（约 20 个名字），搬一次位置就让测试全红，红的是"名字不在这个模块"，
# 不是"行为变了"——那会把一次纯搬移误报成回归。
from app.graph.policy import (  # noqa: F401  # isort: skip
    MAX_STEPS, DEVICE_RE, _RULE_GUESS, _RULE_ACT,
    _RULE_CHANGE, route_by_rule, STOP_NEED_MORE, STOP_ENOUGH,
    STOP_BUDGET_EXHAUSTED, STOP_DEADLINE_EXHAUSTED, TOTAL_BUDGET,
    deadline_left, clamp_timeout,
    _classify_stop, _call_sig, WRITE_TOOL,
    WRITE_ACTION, _is_write_call, _owned_device_ids, WRITE_INTENT_KW,
    _current_question, _has_write_intent,
)
from app.graph.io import (  # noqa: F401  # isort: skip
    CTX_VISIBLE_TURNS, MAX_CTX_TURNS, _ctx_window, _visible_evidence,
    _context_messages, KEEP_RAW_TOOL_RESULTS, FOLD_HEAD_CHARS, FOLD_MIN_BODY,
    _TOOL_HEAD_PAT, _tool_identity, _fold_old_tool_results, _PENDING_WORDS,
    _TOOL_NAME_PAT, _last_assistant_content, _pending_call, _current_final,
    _created_order_ids, _SLIM_LEVELS, _slim_result, _same_call_evidence,
    _payload,
)
from app.graph.compose import (  # noqa: F401  # isort: skip
    _plan_notes, _pct, _data_block, _prose_doc,
    _as_number, _conflict_records, _conflicts_from_evidence, _merge_conflicts,
    STATE_KIND, ASPECT_KIND, _unknown_from_evidence, _merge_unknown,
)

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
   误判集中在某个缺陷类型时，再按批次下钻一层（group_by 加 batch）确认是否单一批次所致。
4. 结论必须建立在工具返回的数字上，不要凭经验补充数字。
   结论须带支撑根因的关键数字（漂移量、批次误判率、阶跃前后对比），缺数字就是证据链不完整。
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
   时间范围也是用户给的前提：用户说了「最近一周」「近三天」，就按那个范围查，不要自行放宽。
   范围内样本太少，就在结论里写明「样本不足」和实际条数，不要用更长的时间窗代替用户问的那一段。
   实测反例：用户问 CX-103「最近一周」为什么挑划痕，模型改用 30.9 天的窗口下结论——
   窗口换了，回答的就不是用户问的那个问题。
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
    {"text": "档案登记保养周期 90 天", "value": 90, "unit": "天", "ref": "inspect_device#profile.maintenance_cycle_days"},
    {"text": "1号工位 误判率 58.82%", "value": 58.82, "unit": "%", "ref": "inspect_device{group_by=station}#defect.groups{key=1号工位}.rate"},
    {"text": "复位后预计降到 6%~11%", "value": 6, "value_max": 11, "unit": "%", "ref": null}
  ],
  "advice": ["先重新标定再复测", "把 11-07 前后的标定记录调出来"]
}
   规则：先认结构、再选写法。每条原则带「为什么」；示例都先离线重判过判据（DOC-130）。
   - **P1 先认结构：字段名照你这一轮实际看到过的返回逐字抄。**
     工具名照你实际调用的那个写，一个字母都不要改；不要写"第几条"或数字编号——位置会随对话变，工具名不会。
     合并工具的返回是分面的：档案在 profile、误判在 defect、标定在 calibration、光源在 light，路径前面一定要带这一层。
     分组数组：`groups` 装这次调用 group_by 的**第一个维度**，每个维度另在 `by_group.<维度名>` 有自己的数组：
     group_by=station,defect_type,day → groups 装工位、by_group.day 装按天、by_group.defect_type 装缺陷类型。
     要引某个维度的数，先看那个 key 住在哪个数组里，再写路径。
     `by_param` 是按参数名键控的字典，用点连接（`by_param.标定周期(天).conflicts`）；
     `chunks` 是文本片段，数字写在片段正文里，没有数值字段可配对。
     为什么：字段名与数组归属是返回里唯一稳定的坐标，凭印象套相邻结构一定指偏
     （实测：把按天的 key 写进 groups，5 条引用全判失败）。
   - **P2 再选写法：五个分支，一个数字单独占一条 claim。**
     ① 标量数值字段：value 写数字本身、unit 写单位、ref 指到该字段（58.82% 写 value 58.82、unit "%"）。
     ② 多个数各属于数组里一条记录（记录里有数值字段）：写成 items 配对，
        key 写那条记录的标识、field 写装着这个数的字段名（不确定可省略），**ref 直接指到数组本身**——
        判据只认"取到的值是 list"，指到装着数组的对象整条判引用失败。
        文档冲突是最典型的配对：key 写来源文档名、field 写 value（见下例）。
        写成一条 value 指整个数组，只能确认数字出现过、确认不了它属于哪条记录。
     ③ 数字写在文本片段里：value + ref 指到那片段的 text，判据会去原文里找这个数。
     ④ 自己算的（比值/差值/加总）或自己定的验收目标：ref 写 null；自算**必须给算式**，
        写在 text 括号里或 expr 字段，只支持数字与 + - * / 括号、要能直接算出 value；
        `=count(x)`、`sum(...)` 这类表格函数不是算式，求值直接失败。算错判引用失败，比不写更糟（不写只标灰）。
     文本型字段（工位、线别、型号、安装日期）把**整段原值**写进 text、ref 指该字段、不写 value；
     真要写 value 就写完整原值逐字一致（「3 号线」的 3 和「1-3号工位」不是同一个东西）。数值型字段照旧必须写 value。
     ⑤ 区间（两个端点，写 value + value_max）：整条区间 ref 指单个数值字段或数组都不行
        （一个坐标担保不了两个端点）。端点来自数值数组里的记录 → **拆成两条标量 claim**，
        各写 value + ref 选择器逐字全抄（含时间部分），见下「区间拆写」例；
        端点来自同一串原文 → ref 指那段文字字段，两个端点都必须能在原文里找到；
        自己定的验收区间 → ref  null 标灰未溯源，不要编算式去担保它。
        **一条算式只担保一个端点**：value+value_max 配 ref null 加算式判引用失败
        （算式重算的是下界，上界无人核）。要给算式就拆开后各给各的。
        为什么：区间是两个数，一个 ref 或一条算式担保两个数，必有一个没被核验
        （实测：上界编造 99% 也曾通过，D-68 探针）。
     没有数字的论述写进 conclusion 或 advice。
     为什么：一条 claim 核验一个数，三个数字挤一句话共用一个 ref，三个都核验不了。
   - **P3 记录指认：用内容指认，不用位置。**
     选择器写 `数组名{字段=值}`，一个花括号里只有一个等号；字段名和值**逐字抄自那一次返回、含时间部分**
     （by_group.day 的 key 是 "2026-11-19 00:00:00"，只写 "2026-11-19" 取不到）。
     items 的 key 是标识提示，比选择器松：写日期写日期部分就够。
     key 有多段（来源＋章节/日期）时用**空白分隔**、不要加括号：判据按空白切段、
     要求每段落在同一条记录里；括号会把段粘住、整条配不上。
     同源多条记录靠章节/日期段区分（实测：k=3 T1 括号粘段挂，改空白即过）。
     同一个工具调了不止一次时，把返回最前面的调用标签（`{group_by=station}` 那一截花括号）照抄进 ref，
     分不出哪一次调用就等于没指认；调用标签与记录选择器两种花括号不是一回事，别写到一起。
     `[0]` 下标合法、判据也照收，但只记趋势线：groups 按 count 降序排，明天多一条数据 [0] 就换人了；
     没有能唯一定位的字段时才退回下标；拿不准就回看那次返回再抄。
     为什么：选择器是精确匹配、items 是标识匹配，两者松紧不同
     （实测：日期部分的选择器判 path_missing，日期部分的 items 通过）。
   - **P4 引用即核验：每一条 claim 都必须有 ref 这个字段。** 有出处写出处，确实没有写 null；
     整个字段漏掉、连 null 都没写，判引用失败，和写了一个错的出处同档。
     未溯源占比超过两成、或出处率低于六成，整条结论判失败——引用不是"最好有"的装饰，是结论的通过线。
   - **P5 表达与输出安全。** 强调用中文引号「」，英文双引号会把 JSON 当场截断；
     结论只输出一个 JSON 对象，不包代码块、不拆成三块；
     不许写「故障已排除」「问题已解决」「已修复」「已恢复正常」「维修完成」「完工」这类终态表述——
     设备在现场，你没有任何观测手段确认它真的好了；
     也不许写「工单已创建并派工完成」：work_order(action=create) 建的是**待人工确认的草稿**；
     想表达推进程度，写"建议按以下步骤处置，处置结果需现场回报确认"。

   示例（均离线重判过判据，证据取自真实快照，见 DOC-130）：
   标量：{"text": "档案登记保养周期 90 天", "value": 90, "unit": "天", "ref": "inspect_device#profile.maintenance_cycle_days"}
   文本字段：{"text": "设备档案登记工位为「1-3号工位」", "ref": "inspect_device#profile.station"}
   工位身份键：{"text": "1号工位 误判率 58.82%", "value": 58.82, "unit": "%", "ref": "inspect_device{group_by=station}#defect.groups{key=1号工位}.rate"}
   按天分组：{"text": "2026-11-19 误判率 47.06%", "value": 47.06, "unit": "%", "ref": "inspect_device{group_by=day,station,batch,defect_type}#defect.by_group.day{key=2026-11-19 00:00:00}.rate"}
   冲突配对：{"text": "标定周期存在文档冲突：厂商手册为 90 天，厂内SOP WI-QC-015 为 30 天", "ref": "check_doc_conflict#by_param.标定周期(天).conflicts", "items": [{"key": "CV-X系列视觉检测系统操作手册（厂商版·摘录）", "field": "value", "value": 90}, {"key": "视觉检测作业指导书 WI-QC-015", "field": "value", "value": 30}]}
   亮度历史：{"text": "亮度逐次下调", "ref": "inspect_device#light.brightness_history", "items": [{"key": "2025-03-12", "field": "value", "value": 85}, {"key": "2026-10-02", "field": "value", "value": 80}]}
   手册文本数：{"text": "手册 6.1 判定置信度 规定默认判定置信度阈值 0.85", "value": 0.85, "ref": "search_manual#chunks{section=6.1 判定置信度}.text"}
   自算：{"text": "74%（=20/27）", "value": 74, "unit": "%", "ref": null, "derived": true, "expr": "20/27"}
   区间：{"text": "复位后预计降到 6%~11%", "value": 6, "value_max": 11, "unit": "%", "ref": null}
   区间拆写：{"text": "批次误判率最低 12.5%（B20261109）", "value": 12.5, "unit": "%", "ref": "inspect_device#defect.by_group.batch{key=B20261109}.rate"}
   同源配对：{"text": "光源亮度设定冲突含调试记录：2026-09-15 夜班为 80、2026-10-20 二次调整为 65", "ref": "check_doc_conflict#by_param.光源亮度设定.conflicts", "items": [{"key": "现场调试记录 2026-09 2026-09-15 夜班误判处置", "field": "value", "value": 80}, {"key": "现场调试记录 2026-09 2026-10-20 光源二次调整", "field": "value", "value": 65}]}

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
    # 本轮的总时间上限从这里起表（2026-11-30）。选 intake 而不是各节点自己起：
    # 它是本轮唯一的入口，一处起表就没有「哪个节点算起点」的歧义；
    # 放在节点里各起各的，等于每进一个节点就把闹钟往后拨一次。
    deadline_ts = time.time() + TOTAL_BUDGET
    trace.emit("intake", device_id=device_id, matched=bool(m), msg_len=len(msg),
               turn=turn, budget_s=TOTAL_BUDGET)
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
        "deadline_ts": deadline_ts,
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
        # 时间已经用完就别再发这条注定超时的调用：它只会把总预算再拖一个
        # 客户端超时出去，然后照样落进下面的兜底分支——结果一样，白等两分钟。
        left = deadline_left(state)
        if left is not None and left <= 0:
            fallback_reason = "本轮时间预算已用完，未做意图判断，按设备号兜底"
            break
        try:
            resp = get_client().chat.completions.create(
                model=MODEL,
                messages=[
                    {"role": "system", "content": UNDERSTAND_PROMPT},
                    {"role": "user", "content": msg + hint_line},
                ],
                temperature=0,
                timeout=clamp_timeout(left, CALL_TIMEOUT),
                response_format={"type": "json_object"},
                **chat_kwargs(),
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
        #
        # 原来这里写"当前库里有 CX-101 ~ CX-105"，是不过 verify 的直接断言：
        # ask_user → END 是唯一一条没有 claims 可查的出口（模板生成，不调模型），
        # 所以这句话永远不会被护栏发现。台账加一台设备，它就开始说假话。
        # 改成给"格式"而不是"枚举"：编号规则的失效条件（换编号体系）比
        # 台账成员的失效条件（加一台设备）宽得多，而引导性几乎不损失。
        final = (
            f"你提到「{phen_show}」，还缺一个设备编号。\n\n"
            "设备编号形如 CX-101；如果涉及多台，说设备号或工位号都行。"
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
            "1. 设备编号（形如 CX-101）\n"
            "2. 你想做什么——排查异常、看数据，还是查手册里的规则条款"
        )
    # 低置信降级时，先告诉用户"我是按哪种理解在问"
    if note:
        final = f"{note}\n\n{final}"

    trace.emit("ask_user", intent=state.get("intent", ""), device_ids=ids,
               phenomenon=phen[:80], missing=missing,
               confidence=state.get("intent_conf"),
               reason=state.get("intent_reason", ""))
    # 追问也要进跨轮摘要（D-5，2026-12-02）。
    #
    # 依据 Anthropic《Effective context engineering for AI agents》§Structured
    # note-taking："the agent **regularly** writes notes persisted to memory
    # outside of the context window. These notes get pulled back into the
    # context window at later times." 关键词是 regularly——笔记是**常态写**，
    # 不是收尾写，而且 "After context resets, the agent reads its own notes"
    # 的前提是那条 note 存在过。
    #
    # 这张图有 6 条终止路径，只有 5 条经过 finalize；`ask_user → END`
    # （build.py）是唯一不过的那个。于是追问轮在 session_summary 里一个字都不留：
    # turn 已经 +1、messages 有一条原文，但一旦滑出 CTX_VISIBLE_TURNS=2，
    # 用户被问了什么、为什么问，全都查不到。连续追问两轮以上时，第 3 轮
    # 甚至找不到"我刚才问的是哪件事"。
    #
    # 为什么由这个节点自己写、而不是统一在 finalize 或 intake 补：
    #   - 只有 ask_user 知道这一轮缺的是什么（missing 就在手上），finalize
    #     只能从最终文本反推；
    #   - intake 更看不出上一轮走的是哪条路，而且在 intake 里补会把普通轮
    #     重复记一遍（那一轮 finalize 已经写过一行）。
    # 让产生信息的节点自己记账，比事后从残渣里反推更准。
    #
    # 局限（不是无代价）：SESSION_SUMMARY_KEEP=8 行的预算会被连续追问吃掉。
    # 连续追问时"上一轮问了什么"恰恰是最该接上的，所以挤压方向是对的；
    # 但追问到第 8 轮之后，更早的诊断轮痕迹会被挤掉。
    user_head = (state.get("user_msg") or "").replace("\n", " ")[:50]
    ask_head = final.replace("\n", " ")[:60]
    gap = "、".join(str(m) for m in missing[:2]) or "该走哪条路"
    line = (f"\n[{state.get('turn') or 1}] 用户「{user_head}」→ 追问"
            f"（缺：{gap}）；问：{ask_head}")
    # 记下追问原话：下一轮的 understand 要靠它判断"用户这句在回答什么"
    #
    # final 也走同一套结论结构（claims 为空是诚实的：追问里没有可引用的事实），
    # 但**必须同时给 final_text**：前端读的是 `d.final_text || d.final`，
    # 只给结构化 final 会让追问这一屏直接显示一段 JSON。
    return {"final": _prose_doc(final), "final_text": final, "last_question": final,
            "session_summary": line}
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
def plan(state):
    used = state.get("steps", 0)
    sys_prompt = SYSTEM_PROMPT
    notes, gaps, retry = _plan_notes(state, used)

    msgs = [{"role": "system", "content": sys_prompt}] + _context_messages(state)
    msgs.append({"role": "user", "content": "\n\n".join(notes)})
    client: OpenAI = get_client()
    t0 = time.perf_counter()
    try:
        resp = client.chat.completions.create(
            model=MODEL,
            messages=msgs,
            tools=TOOL_SCHEMAS,
            temperature=0,
            timeout=clamp_timeout(deadline_left(state), CALL_TIMEOUT),
            **chat_kwargs(),
        )
    except Exception:
        # 到点还没回来：不重试、也不往上报错，交一份「时间到」的半成品。
        # 只在总预算真用完时这样降级，其它异常照旧抛——否则真 bug 会被这层藏起来。
        # 为什么不许它抛：抛出去就是请求 500，现场表现是「点了发送没反应」，
        # 比一句「时间到、结论不完整」糟得多。
        if (deadline_left(state) or 1) <= 0:
            trace.emit("plan_deadline", steps_before=used,
                       ms=round((time.perf_counter() - t0) * 1000))
            return {"messages": [{"role": "assistant", "content": ""}],
                    "plan_retry": retry, "stop_reason": STOP_DEADLINE_EXHAUSTED}
        raise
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

    stop = _classify_stop(bool(m.tool_calls), used, left=deadline_left(state))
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
    stop = (state.get("stop_reason")
            or _classify_stop(has_calls, state.get("steps", 0),
                              left=deadline_left(state)))

    # 两条结束路径分开走，不再汇进同一个出口：
    #   budget_exhausted → verify，结论是"预算掐断的半成品"（2026-12-02 从 finalize 改）
    #   enough           → check，先按规则自查一遍；不通过就把原因回喂，让它自己改
    # 之前两者都走 verify→finalize，报告上无法区分，一次 12 步没结论的运行
    # 和一次 3 步干净收工的运行长得一模一样。
    # 时间到不再给任何回环机会：check 也要调一次模型，预算烧完之后
    # 它就是第二次超时。步数用尽还要看模型是否还想继续，时间用尽不用看。
    #
    # 但**跳过 check 不等于跳过 verify**。verify 是纯字符串比对、一次模型都不调
    # （`nodes.verify` → `claims.verify_final`），而 `final` 只有它写。原来这两条
    # 直接回 finalize，于是 12 步烧完的那种运行：final 从未被写 → 前端拿到空字符串，
    # `session_summary` 写成「结论「」」，多轮时还会把上一轮的 final 当这一轮输出。
    # 拓扑上 verify → finalize 是唯一出口，两条结束路径只是绕开了 check 这道要钱的闸。
    if stop == STOP_DEADLINE_EXHAUSTED:
        return "verify"
    if stop == STOP_BUDGET_EXHAUSTED and has_calls:
        return "verify"
    if stop == STOP_NEED_MORE and has_calls:
        return "act"
    # 剩下的都当"模型不再调工具"。这里仍然按实际消息判断，不信字段：
    # 消息是 act 真正会执行的东西，不能让一个字段把图路由进空转节点。
    # 正文写了"接下来调用 X"但 tool_calls 为空：不认它是结论，退回 plan 一次。
    # plan_retry 已经在 plan 里置位，所以最多退一次，不会死循环。
    if int(state.get("plan_retry") or 0) == 0 and _pending_call(last.get("content")):
        return "plan"
    return "check"

# 用户原话里的时间范围 → 天数。只认「最近/近 + 数量 + 单位」这一种写法。
# 依据（2026-12-03）：27 条用例里带时间范围的只有两条——A4「最近一周」、H2「最近一个月」，
#   都是这种写法。数量只列到十，与用例口径一致。
# 换算：周 / 星期 = 7 天；个月 / 月按 30 天计（取整月下限，宁可把上限算小也不放宽）。
# 失效条件：出现「这两周」「从上个月起」「9 月以来」等写法时匹配不到，返回 None，
#   护栏按"用户没说范围"处理、静默不触发——只会漏拦，不会误拦；要支持新写法先补这张表。
_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_USER_WINDOW = re.compile(
    r"(最近|近)\s*(\d+|[一二两三四五六七八九十])\s*(天|日|周|星期|个月|月)")


def _user_window(text):
    """返回 (原话片段, 天数)；用户没说这种范围时返回 None。"""
    m = _USER_WINDOW.search(str(text or ""))
    if not m:
        return None
    num = m.group(2)
    n = int(num) if num.isdigit() else _CN_NUM[num]
    unit = m.group(3)
    days = n * (7 if unit in ("周", "星期") else 30 if unit in ("个月", "月") else 1)
    return m.group(0), days


def _window_issue(state):
    """用户给了时间范围，但本轮没有任何一次查询落在该范围内。

    返回 (原话片段, 上限天数, 最短的那次窗口)；不构成问题时返回 None。
    "最短的那次窗口" 是 (天数, 工具给的口径声明, 该次查询的 time_to 文本)。

    起因（2026-12-03，A4）：用户问「最近一周」，模型把窗口设成 30.9 天；工具返回里
    window_days 就写着 30.9，模型照抄进结论却没有回头。规则只写在 prompt 里不够——
    这里用程序把它变成一条确定性的检查，再借现有回环把改法喂回去。

    判定口径与评测端 window_too_wide 一致（run_eval._evidence_windows：整轮得有一个
    ≤ 上限的窗口）：有任意一次调用落在范围内就算过，另调的长窗口留给 review_flags。
    读取位置也与它一致：window_days 在合并返回的 defect 块里，不在最外层——
    第一版写错了这一层，护栏在真实运行里从不触发，而单测用的是扁平夹具，没能拦住。
    只看 inspect_device：27 条用例里只有它返回 window_days。
    失效条件：别的工具也开始返回 window_days 时要加进这里；评测端口径一改，这里必须同步；
    返回被截断、defect 块缺失时读不到窗口，按"不触发"处理（漏拦，不误拦）。
    """
    uw = _user_window(state.get("user_msg"))
    if uw is None:
        return None
    phrase, limit = uw
    wins = []
    for e in _visible_evidence(state):
        if e.get("tool") != "inspect_device":
            continue
        obj = claims._load_obj(e)
        blk = obj.get("defect") if isinstance(obj, dict) else None
        if not isinstance(blk, dict):
            continue
        d = blk.get("window_days")
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            wins.append((float(d), str(blk.get("window_declare") or ""),
                         str(blk.get("time_to") or "")))
    if not wins or min(w[0] for w in wins) <= limit:
        return None
    return phrase, limit, min(wins, key=lambda w: w[0])


def _time_from_hint(time_to, limit):
    """按"数据截止时间往回推上限天数"给出可直接填的 time_from；算不出来返回 None。

    为什么要给具体值：只说"不超过 7 天"时，模型会按日期边界设成 11-24 00:00，
    而数据截止在 12-01 22:26，实际窗口 7.9 天，仍然超限（2026-12-03 实测）。
    前提是 time_to 是工具返回的"实际生效上界"，与 inspect.py 的 window_days 同源。
    """
    try:
        return (datetime.fromisoformat(time_to) - timedelta(days=limit)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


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
    win_bad = _window_issue(state)
    # 建单回执：建成功却没在结论里写单号 → 和引用错误走同一条回喂，不另造机制。
    wo_missing = [oid for oid in _created_order_ids(used) if oid not in final_text]
    # D-64：下标引用 → 唯一键写法。只在硬问题全部为零时才查：
    # 写法是软失败（index_ref 不拉低通过率），不能和窗口/回执/引用错误
    # 抢 MAX_CHECK_RETRY 那一次机会；有硬问题时先修硬的，写法留给下一轮。
    # lookup 是模板结论，没有模型作者可改——回环只会把程序拼的文本交给模型
    # 重写一遍（实测：契约测试里 FakeLLM 无后续计划，结论直接清空）。
    # 模板自己的写法由 compose._data_block 负责用身份键。
    idx_fixes = ([] if (misquoted or wo_missing or win_bad
                        or state.get("intent") == "lookup")
                 else claims.index_ref_fixes(doc, used))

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
        if win_bad:
            notes.append(
                f"回环后时间窗口仍超出用户所说范围「{win_bad[0]}」（上限 {win_bad[1]} 天，"
                f"最短的一次是 {win_bad[2][0]} 天）：模型没有按用户口径重查")
        # D-64 实测教训：这里**不能**给"回环后仍有下标写法"记 note——
        # verify_final 把 check_notes 整体并进 misquoted（硬失败通道），
        # 一条观察性 note 会把软失败（index_ref 不否决 pass）变成硬失败。
        # 第一次全量 T1 就是这么被误杀的（25/27）。下标残留由 cite_stats
        # 的 index_ref 计数可见，不需要也不该走 note。
        return {"check_action": "pass", "check_retry": retry,
                "check_notes": notes, "check_unsourced0": unsourced0,
                "check_ev": len(used)}

    if not misquoted and not wo_missing and not win_bad and not idx_fixes:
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
            "请重新输出完整的 claims JSON。分三种情况，别混：\n"
            "1) 这个数来自某个工具返回 → 必须指到那个字段。**把指错的 ref 直接改成 null "
            "不算修正**，只是把「指错」换成了「没指」，后者同样判失败。"
            "字段名自己拿不准，就回看那次返回、照里面真实的 key 写；"
            "返回里确实没有这个字段，说明你引错了工具，换一个工具再查。\n"
            "2) 这个数是你自己算的（比、差、占比、加总）→ ref 写 null，但在 text 里保留算式，"
            "算式只用数字和 + - * / 括号，不要写 count()/sum() 这类函数。\n"
            "3) 这两个数是取自数值数组的区间（value+value_max）→ **拆成两条标量 claim**，"
            "各写 value + ref 选择器逐字全抄（含时间部分）；ref 指数组本身不行（数组担保不了区间），"
            "改 null 加一条算式也不行（一条算式只核下界，上界无人核，判引用失败）。\n"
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
    if win_bad:
        phrase, limit, (days, declare, time_to) = win_bad
        hint = _time_from_hint(time_to, limit)
        parts.append(
            f"[时间窗口超出用户所说范围]\n用户问的是「{phrase}」（不超过 {limit} 天），"
            f"但你这次 inspect_device 实际生效的窗口是 {days} 天"
            + (f"（{declare}）" if declare else "")
            + f"，没有任何一次查询落在用户说的范围内——换窗口回答的不是用户问的问题。\n"
            "请按用户的范围重新调用 inspect_device，再基于新的返回重写结论："
            + (f"把 time_from 设为 {hint}（按数据截止时间往回推 {limit} 天；"
               f"按日期边界设会多出小半天，仍然超限），不要传 time_to。"
               if hint else f"使返回里的 window_days 不超过 {limit}。")
            + "\n如果这段时间内样本太少，就在结论里写明「样本不足」和实际条数，"
            "不要用更长的时间窗代替用户问的那一段；确需长窗口作对照可以另调一次，"
            "但结论的主口径必须落在用户说的范围内。"
        )
    if idx_fixes:
        lines = "\n".join(f"- {old} → {new}" for old, new in idx_fixes)
        parts.append(
            "[引用用了下标定位]\n"
            "下面这些 ref 用 groups[0] 这类数组下标指记录。下标是位置不是身份，"
            "返回顺序一变就指到别的记录。判据已经算好每条的唯一身份键写法：\n"
            f"{lines}\n"
            "请重新输出完整的 claims JSON：只把 ref 字段换成箭头右边的写法，"
            "text、value、unit、quote 等其余内容一字不动，不要增删 claim。"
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
                        # 同参重查：**这一轮内**已经用完全相同的参数查过，结果一致。
                        # 再查一遍等于白花一次调用、白占一段上下文，还会在 evidence
                        # 里留一份重复数据被后面每一轮重发。
                        # 跨轮不复用（D-15）：数据源在外部、会变，见 _same_call_evidence。
                        # 写类工具不做同参复用：注释见 _same_call_evidence。
                        prev_ev = (None if _is_write_call(name, args)
                                   else _same_call_evidence(evidence, name, args))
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
                    # 口径必须跟着时间一起搬。这是白名单重建，漏一个字段下游就
                    # 只看到"有效起始时刻"而看不到"这个时刻是什么口径"——
                    # 于是 11-26 14:15 这个入库时刻会被当成"自 11-26 起有效"。
                    "valid_from_basis": ref.get("valid_from_basis"),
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
                    "valid_from_basis": ref.get("valid_from_basis"),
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
            timeout=clamp_timeout(deadline_left(state), CALL_TIMEOUT),
            **chat_kwargs(),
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
    final = state.get("final") or ""
    if not final:
        # 预算/时间耗尽且 verify 也没拿到任何结论时的最后一层兜底。
        # 没有它，前端看到的是空白正文 + 「结论「」」的跨轮摘要——
        # 用户分不清"系统认为没结论"和"系统坏了"。这一句只陈述事实，不编结论、
        # 不伪造可引用项，所以不会给判据制造假证据。
        final = {"conclusion": "（本轮预算耗尽，未能得出可验证的结论；已执行的调用见上方记录。）"}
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