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


def judge_conclusion(kws, reversed_phrases, flat):
    """判结论。

    入参 `flat` 必须已经过 `norm()`——这一层不做归一化，
    免得同一个文本在调用方和这里被归一化成两个样子。

    返回 (kw_hit, kw_rate, rev_hit)：
    - kw_hit  命中的落点，输出 "同义词A/同义词B" 这样的字符串（下游可 join）
    - kw_rate None 表示这条用例没设关键词（判不了，不等于 0 分）
    - rev_hit 命中的反向表述，非空即"答反了"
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

    rev_hit = [p for p in (reversed_phrases or [])
               if isinstance(p, str) and norm(p) in flat]
    return kw_hit, kw_rate, rev_hit


def req_miss(req, flat):
    """硬闸的缺失项。`flat` 必须已经过 `norm()`。

    两种写法：
    - "0.42"                      单词，必须在结论里出现
    - ["凹坑","尺寸超差","污渍"]   词组，出现任意一个即算命中

    词组是给"结论落点"用的：A2/A4 原来要求 ["划痕","阈值"]，两个词都能从
    题面推出来（用户说"其他缺陷倒还好"、"一点点就判不良"），硬闸等于白送。
    绑具体数又会随 group_by 变（同一条 CX-103 划痕率 64.81% / 62.24% 两个
    参考解就不一致），所以改成要求"说出用户没点名的另一种缺陷类型"——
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
        if not any(norm(a) in flat for a in alts):
            miss.append("/".join(alts))
    return miss
