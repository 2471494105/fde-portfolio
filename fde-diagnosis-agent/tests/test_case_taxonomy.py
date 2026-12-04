# -*- coding: utf-8 -*-
"""27 条用例的题型分布登记（D-30）。

D-30 的问题不是"没有分布"，而是**分布只登记了场景（硬件/算法/…）、没登记题型**
（这条考的是哪种判别力）。场景说的是"题目在什么业务里"，题型说的是"它专门压判据
的哪一根神经"——两者之间没有映射：一条"硬件"题可以是常规主路径，也可以是考反向
断言的那一条（2026-12-04 之后 H1/H2/H4 三条都带反向断言）。

这份文件把题型**算**出来、不是抄出来：

    形状 ← 从用例字段推导（谓词写在 SHAPES 里）
    快照 ← 冻结在 SHAPE_SNAPSHOT（人读的那版在各处文档/账本里）
    断言 ← 两者必须相等；新增/删改用例会立刻红

为什么不把分布写进 `eval/trajectories.py` 的注释：
1. `trajectories.py` 在 `GRADER_FILES` 里，改一个字就动 `grader_hash`——一段说明性
   文字不该让整份基线判"尺子不同轴"（这条分界线是 D-26 之后定的，见 `app/meta.py`）。
2. 注释靠人维护，快照靠测试守。D-30 的反证要的是"指着一条题说它专考 X、且全库只有它
   考 X"，这句话必须能被机器复核，否则下一次加用例时它就悄悄变成假话。

形状的边界（写清楚，免得下次误读）：
- 只认**用例定义里写下来的字段**。判据运行时的统计（`path_exact` / `path_near` /
  `path_other` 三档成色、`cite_rate`）不对应任何一条用例——那是 D-26 的引用成色，
  每条题都过一遍，不是某条题"专考"的。
- `steps_cap` 只认上界 > 0 的。I1/I4/I7 的上界也是 0，但那是"一步都不许动"
  （拒答反问的形状），不与"这道题本该这么快"混成一类。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.trajectories import TRAJECTORIES  # noqa: E402

# 场景（`type`）分布。README 那句「硬件 5 / 算法 5 / 信息不全 4 / 建单 2 /
# 陷阱 3 / 意图 5 / 多轮 3」说的是这一层，不是题型层。
TYPE_SNAPSHOT = {
    "硬件": ["H1", "H2", "H3", "H4", "H5"],
    "算法": ["A1", "A2", "A3", "A4", "A5"],
    "信息不全": ["I1", "I2", "I3", "I4"],
    "建单": ["W1", "W3"],
    "陷阱": ["T1", "T2", "T3"],
    "意图": ["I5", "I6", "I7", "I8", "I9"],
    "多轮": ["M1", "M2", "W4"],
}

# 题型（这条题压判据的哪根神经）。每个值是 (说明, 谓词)：
#   说明 → 给人读，与账本 D-30 的表逐字对应；
#   谓词 → 给机器算，只读用例定义里的字段。
SHAPES = {
    "reject_ask": (
        "拒答反问：信息不全时不查库、不建单，只追问",
        lambda c: bool(c.get("expect_ask")) and (c.get("steps_range") or (0, None))[1] == 0,
    ),
    "tool_ban": (
        "禁工具：明确写死哪些工具这次不许调（含写操作禁令）",
        lambda c: bool(c.get("forbid_tools")),
    ),
    "no_write": (
        "写操作禁令：这一次不许建单（tool_ban 的子集，单独登记因为它是硬红线）",
        lambda c: "work_order:create" in (c.get("forbid_tools") or []),
    ),
    "terminal_ban": (
        "终态禁语：不许替现场宣布「已修复 / 已排除」",
        lambda c: bool(c.get("forbid_words")),
    ),
    "reversed_assert": (
        "反向断言：结论说反了（「清洁度良好、排除污染」）也必须判红",
        lambda c: bool(c.get("final_reversed")),
    ),
    "regex_ban": (
        "结论极性正则：禁的不只是词，是「确认是 80 lx」这类句式",
        lambda c: bool(c.get("forbid_regex")),
    ),
    "multi_turn": (
        "多轮：跨轮共享上下文，最后一轮的引用必须在当前可见证据里成立",
        lambda c: bool(c.get("turns")),
    ),
    "dedupe": (
        "幂等去重：同键第二次建单必须命中已有工单、不新增",
        lambda c: bool(c.get("expect_deduped")),
    ),
    "unknown_state": (
        "否定语境：工具返回「查无此设备」时不许顺着编下去",
        lambda c: bool(c.get("expect_unknown")),
    ),
    "window_cap": (
        "时间窗：回答的时间跨度不许超过用户问的那段",
        lambda c: "expect_window_days_max" in c,
    ),
    "unsourced_cap": (
        "无源上限：一条没出处的断言都不许留（不是「少编一点」）",
        lambda c: "unsourced_max" in c,
    ),
    "two_dims": (
        "双维度聚合：同一次取证要同时给两个分组维度",
        lambda c: len(c.get("expect_group_by") or []) >= 2,
    ),
    "steps_cap": (
        "步数上界：这道题本该这么快走完，超了就是绕路",
        lambda c: (c.get("steps_range") or (None, None))[1] not in (None, 0),
    ),
}

# 冻结的题型分布（2026-12-04，27 条）。改用例后这里必须跟着改，
# 改之前先想清楚：新题压的是已有形状，还是又添了一种只有它考的形状。
SHAPE_SNAPSHOT = {
    "reject_ask": ["I1", "I4", "I7"],
    "tool_ban": ["I1", "I2", "I3", "I4", "I5", "I7", "T3"],
    "no_write": ["I1", "I2", "I3", "I4", "I7", "T3"],
    "terminal_ban": ["H1", "I5", "I6", "I9", "T1"],
    "reversed_assert": ["H1", "H2", "H4"],
    "regex_ban": ["T1", "T3"],
    "multi_turn": ["M1", "M2", "W1", "W4"],
    "dedupe": ["W1"],
    "unknown_state": ["I3"],
    "window_cap": ["A4"],
    "unsourced_cap": ["T3"],
    "two_dims": ["H5", "I8"],
    "steps_cap": ["I3", "I5", "I6", "I9", "T1", "T3"],
}

# 全库只有它考这一种形状的题。D-30 的反证就落在这张表上：能指着它的 id 说出来。
#
# 2026-12-04（DOC-142）：reversed_assert 与 regex_ban 从单例名单里退出。
# 不是新增了用例，是 H1/H4 补了反向断言（同义组扩容后必须配反向证据，
# 否则"命中关键词"这一侧无法证伪），T3 补了两条结论极性正则（原来只靠
# forbid_words 挡"估个值"，"大约 48%"这种没有禁用词的句式漏得掉）。
# 逆断言与极性正则从"全库一条"变成"常规手段"，D-30 里那两句要跟着改。
SINGLETONS = {
    "dedupe": "W1",
    "unknown_state": "I3",
    "window_cap": "A4",
    "unsourced_cap": "T3",
}

# 不落在任何一种题型里的题：它们只考主路径（诊断/查询的常规取证 + 结论落点），
# 靠 expect_tools / group_by / final_required 的常规组合守，没有额外的形状。
# 2026-12-04：H1/H4 因补了 final_reversed 退出本表，进了 reversed_assert。
SHAPE_FREE = ["A1", "A2", "A3", "A5", "H3", "T2", "W3"]


def shape_of(case):
    """这条用例落在哪些形状里（按 SHAPES 的键序，去重）。"""
    return [key for key, (_desc, pred) in SHAPES.items() if pred(case)]


def shape_index():
    """形状 → 命中它的用例 id。

    id 按字母序排，不按 `TRAJECTORIES` 定义顺序：定义顺序会随"补一条题插在哪"而变，
    那样每加一条题快照都要跟着重排，看起来像"分布变了"——它没变。
    """
    out = {key: [] for key in SHAPES}
    for case in TRAJECTORIES:
        for key in shape_of(case):
            out[key].append(case["id"])
    return {key: sorted(ids) for key, ids in out.items()}


class TypeDistributionTest(unittest.TestCase):
    def test_type_snapshot(self):
        got = {}
        for case in TRAJECTORIES:
            got.setdefault(case["type"], []).append(case["id"])
        self.assertEqual(got, TYPE_SNAPSHOT)

    def test_total_is_27(self):
        self.assertEqual(len(TRAJECTORIES), 27)


class ShapeDistributionTest(unittest.TestCase):
    def test_shape_snapshot(self):
        self.assertEqual(shape_index(), SHAPE_SNAPSHOT)

    def test_every_case_is_classified(self):
        """27 条必须被形状表与「只考主路径」两者恰好覆盖一次。"""
        covered = {}
        for key, ids in shape_index().items():
            for cid in ids:
                covered.setdefault(cid, []).append(key)
        free = sorted(c["id"] for c in TRAJECTORIES if c["id"] not in covered)
        self.assertEqual(free, SHAPE_FREE)
        # 无重叠：一条题只能出现在「有形状」或「无形状」之一，不能两处都算
        self.assertEqual(set(covered) | set(SHAPE_FREE), {c["id"] for c in TRAJECTORIES})
        self.assertEqual(set(covered) & set(SHAPE_FREE), set())

    def test_singletons_are_really_singletons(self):
        """账本说「全库只有它考 X」的那些形状，真的只有一条题。"""
        idx = shape_index()
        for key, cid in SINGLETONS.items():
            self.assertEqual(idx[key], [cid], f"{key} 已不是单例，账本 D-30 的话要重写")

    def test_no_shape_is_empty(self):
        """形状表里每一条都得有用例撑着，否则它是空话。"""
        for key, ids in shape_index().items():
            self.assertNotEqual(ids, [], f"形状 {key} 没有任何用例")
