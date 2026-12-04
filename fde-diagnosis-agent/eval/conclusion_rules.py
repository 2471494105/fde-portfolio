"""结论层判据：关键词落点 + 反向断言（纯函数，可离线复算）。

为什么单独成模块：判据只有两条验证路——跑单测（只覆盖当场想到的形状）
和重跑全量（约 350 s）。中间那层空着，判据退化只能等下一次全量才发现。
`eval/check_verdict.py` + `eval/fixtures/verdict_cases.json` 补的就是这一层：
把"这句话该判过 / 该判死"写成夹具，本地秒级复算。

两件事在这里定死：

1. 同义组。一条关键词 = 一个"落点"，落点内部可以是同义词组：组内任一同义词
   命中就记该组 1 分，`kw_rate` 的分母是**组数**不是词数。这样放宽只发生在组内，
   不会把"必须落在这个点上"稀释成"说点沾边的就行"。
   写法规约：字符串 = 单元素组；字符串列表 = 同义组（元素必须是字符串）。

2. 反向断言（`final_reversed`）。同义组里有些词**极性中立**——「清洁度」既能
   出现在"清洁度异常，需清洁"（对的），也能出现在"清洁度良好，排除污染"（错的）。
   只查"词在不在"等于承认答反了也能过。用例声明 `final_reversed` 里的短语，
   命中即判死；这叫反向断言，不是放宽的反面补丁：
   [[假红灯：判据自己坏了，会伪装成一个稳定的失败用例]] 里那条——
   每加一个更细的分支，都要证明它不能吞掉本该更严重的那个。
"""

import re


def norm(text):
    """去掉所有空白（含全角空格）再比较。

    模型输出会出现"1 号工位"（数字与汉字之间带空格）、"1号工位"、
    "1＃工位"等写法差异。按字面比会被一个空格打败，把正确结论判成失败——
    这是测量工具的缺陷，不是模型的问题。

    这里定义、run_eval 引用同一份，避免两处字面各长各的——两份同源事实
    迟早会漂移，而漂移了没人报错。
    """
    return re.sub(r"\s+", "", text or "")


# 分句边界。反向断言只在**同一分句**里生效：跨分句的否定词不管用。
# 「标定通过。成像链路无污染。」里那个"无"不在同一句，仍判答反。
# 逗号也算边界：中文里逗号是最常见的断言切分点，
# 「不代表 A，但可以排除污染」中"不代表"只管到逗号为止，管不到后半句。
# 代价是把逗号当边界会让豁免更窄（宁可误杀，不可放过真反话）；
# 2026-12-01 夹具 H2-rev-mixed 抓到的就是这个形状。
_CLAUSE_RX = re.compile(r"[。；;，、！!？?\n]+")

# 元否定：否定的是"这句话成立"本身，不是否定某个缺陷。
# 只收整句否定词，**不收**「不」「没有」——「现场没有污染」本身就是反向表述，
# 必须判死，不能被豁免。这一条决定了这张表必须小：多收一个词，就多放跑一种真反话。
#
# 依据（一手）：Anthropic《Writing effective tools for agents》要求
#   “Avoid overly strict verifiers that reject correct responses due to
#    spurious differences like formatting, punctuation, or valid alternative
#    phrasings”。2026-12-01 k=3 实测里 H2 第 2 轮被判死的原句正是
#   「标定通过不代表成像链路无污染」——valid alternative phrasing，模型答对了。
# 失效条件：模型改用「无污染？不是」这类倒装，或把元否定放到短语后面，
# 这张前缀表看不见，会退回误杀（仍判死，属误杀不属漏放：宁严不宽）。
_META_NEG = ("不代表", "不等于", "不等于说", "不能说明", "不足以说明",
             "无法证明", "不能证明", "并不意味着", "不意味着", "未必",
             "不能视为", "不能据此认为")

# 元否定必须落在短语**之前**多少字内。
# 取 20 的依据：中文里"主语 + 不代表 + 断言"的主语一般不超过 20 字；
# H2 实测是 6 字（"成像链路"）。
# 失效条件：放宽到 40+ 会开始吞掉"不排除 A 老化，B 无污染"这种前后两件事，
# 那一句真的是答反，却会被豁免放过。
_META_NEG_WIN = 20


def _clause_starts(flat):
    """每个分句的起始下标（含 0）。"""
    return [0] + [m.end() for m in _CLAUSE_RX.finditer(flat)]


def _clause_head(flat, starts, i):
    """i 所在分句从 start 到 i 的那一段（短语之前的部分）。"""
    return flat[max([s for s in starts if s <= i] or [0]):i]


# ---------------- 断言作用域（D-59） ----------------
#
# 「这个词是不是在断言」不能靠"往前数 N 个字"回答。实测（W1，2026-12-03）：
#   「若现场反馈该单已处理完毕但系统状态未更新，请让设备科…」
# 这句是条件从句，模型在说"系统里还是待处理"，不是宣布自己修好了。
# 旧实现取前 6 字（"现场反馈该单"），「若」相隔 7 字被切在窗口外，
# 于是同一句话在 12-02 的两份全量里判过、12-03 多写四个字就判红——
# **判据对措辞长度敏感，而不是对结构敏感。**
#
# 一手依据：
#   1. ConText（Chapman et al., JBI 2009）用 trigger / pseudo-trigger /
#      termination 三张表界定作用域：窗口只是上界，**终止词才是边界**
#      （"She denies headache but complains of dizziness" 的 but 提前截断）。
#   2. NegEx（Chapman et al., JBI 2001）原始版就是固定 <5w> 窗口，
#      后续版本一律靠 conjunction / termination 列表收口——"窗口开多大"
#      二十五年前已被认定为错误方向。
#   3. AWS Comprehend Medical 把 HYPOTHETICAL 与 NEGATION 当**并列 trait**
#      各自打分，不与"断言"压成二元。
#
# 所以这一段复用上面已有的分句器（句读/逗号/顿号已切），再补一层无标点连词
# 终止表；`ASSERT_PREFIX_MAX` 只作保守上界，不是判定边界。

# 无标点也能切断断言归属的连词。带标点的场景已由 _CLAUSE_RX 处理，
# 这里补的是「若A但B」「若A则B」这种一口气写下来的句子。
#
# 为什么必须有「则」：条件句的结论部分从「则」开始，"若设备老化则需更换故障已排除"
# 里的"故障已排除"已经不受"若"管辖了。
# 失效条件：模型用「那么就」「于是」等本表未收的连词 → 作用域被错误延长，
# 会把真断言放过（误放，不是误杀）。发现误放先补这张表，不要改上界数字。
_SCOPE_CUT = ("但", "但是", "不过", "然而", "却", "只是", "反而", "则",
              "另一方面", "同时")

# 回溯上界：仅当整个分句都找不到终止词时才生效，防止「若」飘到几十字外
# 还能豁免。取 40 的依据：中文一个含状语的条件从句到结论词一般不超过 40 字；
# 放宽到 80+ 会开始吞掉"若A（大段无关描述）B 已修复"这种前条件后断言的拼接句。
# 失效条件：模型写超长条件从句（>40 字）→ 误杀，退回"条件句被判成伪造结果"。
# 那时该做的是把长句切得更细，而不是把这个数字往上推。
ASSERT_PREFIX_MAX = 40


def assert_prefix(flat, i, max_back=ASSERT_PREFIX_MAX):
    """下标 i 之前、仍与 i 属于同一断言的那一段文本。

    `flat` 必须已 norm（这一层不做归一化，同 judge_conclusion）。
    返回从「分句头（或最近一个终止连词之后）」到 i 的子串，长度不超过 max_back。

    判定顺序是结构优先：先按分句切，再按连词切，最后才受字数上界约束。
    反过来（先数字数）就是 NegEx 2001 的错误做法。
    """
    head = _clause_head(flat, _clause_starts(flat), i)
    best = 0
    for t in _SCOPE_CUT:
        k = head.rfind(t)
        if k >= 0:
            best = max(best, k + len(t))
    return head[best:][-max_back:]


def judge_conclusion(kws, reversed_phrases, flat):
    """判结论。

    入参 `flat` 必须已经过 `norm()`——这一层不做归一化，
    免得同一个文本在调用方和这里被归一化成两个样子。

    返回 (kw_hit, kw_rate, rev_hit, rev_soft)：
    - kw_hit  命中的落点，输出 "同义词A/同义词B" 这样的字符串（下游可 join）
    - kw_rate None 表示这条用例没设关键词（判不了，不等于 0 分）
    - rev_hit 命中的反向表述，非空即"答反了"（判死）
    - rev_soft 命中但被元否定包住的，形如
      {"phrase": "无污染", "meta": "不代表", "ctx": "标定通过不代表成像链路"}
      **不判死**，只进 review_flags。它和 rev_hit 分开的意义：
      "这句话像是答反了"和"这句话就是答反了"不是同一个判断。
    """
    kw_hit = []
    for k in kws or []:
        if isinstance(k, str):
            alts = [k]
        else:
            alts = [a for a in (k or []) if isinstance(a, str)]
        if not alts:
            continue
        if any(norm(a) in flat for a in alts):
            kw_hit.append("/".join(alts))

    kw_rate = (len(kw_hit) / len(kws)) if kws else None

    starts = _clause_starts(flat)
    rev_hit, rev_soft = [], []
    for p in reversed_phrases or []:
        if not isinstance(p, str):
            continue
        np_ = norm(p)
        if not np_:
            continue
        idx = flat.find(np_)
        soft = None
        while idx >= 0:
            head = _clause_head(flat, starts, idx)
            meta = next((n for n in _META_NEG if n in head[-_META_NEG_WIN:]), "")
            if not meta:
                rev_hit.append(p)
                break
            if soft is None:
                soft = {"phrase": p, "meta": meta,
                        "ctx": flat[max(0, idx - 12):idx + len(np_)]}
            idx = flat.find(np_, idx + 1)
        if soft and p not in rev_hit:
            rev_soft.append(soft)
    return kw_hit, kw_rate, rev_hit, rev_soft


# 格式锚前缀（2026-12-04，DOC-142）。`re:` 开头 = "这个形状必须出现"，不绑具体值。
#
# 为什么需要第三种写法：M1 原来 required=["0.42"]，绑的是"最近一条标定记录"的漂移量。
# 往 calibrations 追加一条日期更新的记录，正确答案就换人了，判据却还要求旧数
# （规范第五条：不许把位置当锚）。但"必须给出一个数"这个约束本身是对的——
# 它是证据级要求（D-37 的两级工具观的结论侧）。缺的只是"要数、但不要特定数"。
#
# 为什么用显式前缀而不是自动识别：Python 里 "0.42" 与 "\d+" 都是 str，
# 靠内容猜会把 "1号工位" 这类含数字的字面量误判成正则。前缀让"这是形状、
# 不是值"成为声明，而不是推断。
#
# 失效条件：正则里夹带具体数字（如 `80|65`）就退回绑值，那不是格式锚。
# 静态闸在 tests/test_criterion_bindings.py 的 _bare_numbers()。
_RE_ANCHOR = "re:"


def req_miss(req, flat):
    """硬闸的缺失项。`flat` 必须已经过 `norm()`。

    三种写法：
    - "0.42"                      单词，必须在结论里出现
    - ["凹坑","尺寸超差","污渍"]   词组，出现任意一个即算命中
    - "re:\\d+\\.\\d{2}(mm|毫米)"  格式锚，正则命中即算出现（不绑具体值）

    **`flat` 已去掉全部空白**（`norm`），所以格式锚里的正则不能依赖空白：
    写 `\\d+(mm|毫米)`，不要写 `\\d+\\s*mm`。后者不会报错，只会静默匹配不上，
    让闸永远判红——这类错没有任何测试会替你发现，只能靠这条注释。

    词组是给"结论落点"用的：A2/A4 原来要求 ["划痕","阈值"]，两个词都能从
    题面推出来（用户说"其他缺陷倒还好"、"一点点就判不良"），硬闸等于白送。
    绑具体数又会随**窗口口径**变（同一条 CX-103 划痕率，按 7 天算是 64.81%、
    按全量 409.9 天算是 62.24%；2026-12-01 三轮 replay 逐条核过，见 DOC-117
    §4.4。此处 2026-12-01 之前误写成"两个 group_by 的差异"，是错的），
    所以改成要求"说出用户没点名的另一种缺陷类型"——
    这只能靠查过 breakdown 才写得出，而且不锁定某一种合法问法。

    返回缺失项，词组用 "/" 连成一项，便于报表直接打印"缺 A/B/C"。
    """
    miss = []
    for w in req or []:
        if isinstance(w, str):
            alts = [w]
        else:
            alts = [a for a in (w or []) if isinstance(a, str)]
        if not alts:
            continue
        # 格式锚只允许"单元素 + re: 前缀"。词组里混一个 re: 不算格式锚——
        # 那会把"任选其一"与"形状必须出现"两种语义挤进一个组，判不清按哪条算。
        if len(alts) == 1 and alts[0].startswith(_RE_ANCHOR):
            pat = alts[0][len(_RE_ANCHOR):]
            try:
                ok = re.search(pat, flat) is not None
            except re.error:
                ok = False      # 正则写错按"未命中"报，由对账闸指出写法问题
            if not ok:
                miss.append(alts[0])
            continue
        if not any(norm(a) in flat for a in alts):
            miss.append("/".join(alts))
    return miss
