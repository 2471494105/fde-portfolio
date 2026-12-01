# -*- coding: utf-8 -*-
"""给测试分两级：护栏（gate）与快照（snapshot）。

为什么需要：2026-12-01 之前，我在报告里说"761 全绿"。但那 761 里绝大多数是
**快照**——钉的是"现在是什么样"（`n_words == 60`、测试数、缓存条数）。它们
现实一变就该红，同步改数字也是正当的，代价是**它们永远绿**：测不出判断错，
只测得出"有人动了东西"。

真正有裁判力的是另一小撮——**护栏**：现实变了也不许改的那些。
"27 份参考解必须全绿"、"required 缺一即失败"、"owner != model 不进分母"、
"判据里的字面量必须在种子里存在"。改了实现也不能改它们，改就是投降。

用法：在测试类上写一个 `GATE` 类属性，理由必须写清"守的是什么、破了会怎样"
（写不出这句话的，就不是护栏）：

    class CriteriaHoleTest(unittest.TestCase):
        GATE = "判据空洞必须能红：把 CITE_RATE_FLOOR 改坏，测试要叫"

用类属性而不是装饰器，是因为两种加载方式（`discover -s tests` 把 tests/ 当顶层、
`-m unittest tests.x` 当包）下模块名不同，装饰器要写 import 兼容，属性不用。

统计与分级报告见 scripts/test_report.py；护栏条数本身由
tests/test_gate_inventory.py 守着，防止我在重构时悄悄删标。
"""

GATE_ATTR = "GATE"
MIN_REASON = 6  # 低于这个长度，理由基本是"测试"两个字，等于没写


def iter_cases(suite):
    """把嵌套 TestSuite 摊平成用例列表。"""
    for item in suite:
        if isinstance(item, type(suite)):
            yield from iter_cases(item)
        else:
            yield item


def gate_reason(case):
    """取护栏理由；不是护栏（或理由为空）返回 None。"""
    r = getattr(case, GATE_ATTR, None)
    if isinstance(r, str) and len(r.strip()) >= MIN_REASON:
        return r.strip()
    return None


def malformed_gate(case):
    """打了 GATE 但理由不合法：返回原始值，供 inventory 测试报错。"""
    r = getattr(case, GATE_ATTR, None)
    if r is None:
        return None
    return None if gate_reason(case) else r


def split(cases):
    """返回 (护栏列表, 快照列表)。"""
    gates, snaps = [], []
    for c in cases:
        (gates if gate_reason(c) else snaps).append(c)
    return gates, snaps
