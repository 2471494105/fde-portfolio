# -*- coding: utf-8 -*-
"""Scanner 的 Validation：字面扫描的召回率，以及硬闸有没有整组白送。

`test_fixture_scan.py` 钉的是"扫描器算得对"，这个文件钉的是
"扫描器的结论能信到什么程度"——它是精确率 100%、召回率 55.6% 的测量工具，
不是"题目只有 8.3% 的白送词"的证明。两个数字差 40 个点，全在语义改写上。

三件事必须一直成立：
1. 标注覆盖全（加了关键词却不标注 → 召回率的分母悄悄变小）；
2. 精确率 100%（报出来的必须真是便宜词，否则扫描器在制造噪音）；
3. 硬闸不许整组可复述（A2/A4 原来就是，2026-12-01 才改）。

召回率本身只降不升：它衡量的是"字面扫描 vs 语义可得"的差，做了同义改写就降。
所以这里钉的是地板（MISSED_CEILING），不是具体值。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import fixture_validate as fv  # noqa: E402
from eval.conclusion_rules import norm, req_miss  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402

# 2026-12-01 实测：9 个便宜词里字面能抓到 5 个，漏 4 个（A1:批次、A2:阈值、
# A4:阈值、A5:批次）。上限放 4，意思是"再出现第 5 个语义漏报就红"——
# 不是"允许漏 4 个"。要降这个数，只能把语义可得的词从判据里换掉（像 A2/A4
# 改绑缺陷类型那样），改词表没用。
MISSED_CEILING = 4


class CoverageTest(unittest.TestCase):
    GATE = "判据里每个词都必须有人工标注，否则召回率的分母是假的"

    def test_every_word_is_labeled(self):
        missing, _ = fv.coverage(TRAJECTORIES, fv.load_labels())
        self.assertEqual(missing, [], "这些词没标过：%s" % missing)

    def test_no_stale_label(self):
        _, stale = fv.coverage(TRAJECTORIES, fv.load_labels())
        self.assertEqual(stale, [], "这些标注指向已不存在的词：%s" % stale)


class PrecisionTest(unittest.TestCase):
    GATE = "扫描器报出来的必须真是便宜词；误报会让所有人开始忽略它的输出"

    def test_no_false_positive(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(r["false_pos"], [])
        self.assertEqual(r["precision"], 1.0)


class RecallFloorTest(unittest.TestCase):
    GATE = "语义漏报不许再增加；字面扫描的召回率是它的下限，不是题目的真实白送率"

    def test_missed_within_ceiling(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertLessEqual(len(r["missed"]), MISSED_CEILING,
                             "语义漏报变多了：%s" % r["missed"])

    def test_recall_matches_count(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(r["n_hit"] + len(r["missed"]), r["n_cheap"])

    def test_known_missed_are_the_ones_we_know(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(sorted(r["missed"]),
                         ["A1:批次", "A2:阈值", "A4:阈值", "A5:批次"])


class HardGateNotFreeTest(unittest.TestCase):
    GATE = "硬闸（缺一即失败）不许整组从题面推出来，否则这条判据测的是复述能力"

    def test_no_case_with_fully_cheap_required(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(r["gate_free"], [],
                         "这些用例的硬闸整组可复述：%s" % r["gate_free"])

    def test_soft_keywords_are_known(self):
        # 关键词整组便宜只报不红（0.5 阈值、另有硬闸兜底），但名单要钉住，
        # 免得悄悄变多还叫"优化"。
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(sorted(r["soft_kw"]), ["A2", "A4"])


class RequiredGroupTest(unittest.TestCase):
    GATE = "required 词组的语义：任选其一命中即通过，整组缺失才判失败"

    def test_group_passes_on_any_alt(self):
        flat = norm("结论：凹坑类误判率为 0%")
        self.assertEqual(req_miss([["凹坑", "尺寸超差", "污渍"]], flat), [])

    def test_group_fails_when_all_missing(self):
        flat = norm("结论：划痕判定阈值太严")
        self.assertEqual(req_miss([["凹坑", "尺寸超差", "污渍"]], flat),
                         ["凹坑/尺寸超差/污渍"])

    def test_plain_string_still_works(self):
        self.assertEqual(req_miss(["0.42"], norm("漂移 0.42mm")), [])
        self.assertEqual(req_miss(["0.42"], norm("漂移 0.4mm")), ["0.42"])

    def test_empty_required_is_no_check(self):
        self.assertEqual(req_miss([], norm("随便")), [])
        self.assertEqual(req_miss(None, norm("随便")), [])


if __name__ == "__main__":
    unittest.main()
