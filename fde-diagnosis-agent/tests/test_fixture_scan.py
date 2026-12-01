# -*- coding: utf-8 -*-
"""题目扫描：判据里的词不能是题面白送的（对应 Inspect 的 Scanners 层）。

这个文件钉两件事：
1. 扫描口径本身对——词从哪算、单字算不算、同义词组怎么展开；
2. **分母是全卷关键词，不是"有命中的那几条"**。第一版就在这儿写错过：
   只对命中的 5 条求和，把 27 条的 6/60 印成了 5 条的 6/11（54.5%）。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import fixture_scan  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402


def case(cid, inp, kws, req=None, turns=None):
    d = {"id": cid, "input": inp, "final_keywords": kws}
    if req is not None:
        d["final_required"] = req
    if turns is not None:
        d["turns"] = turns
    return d


class ScanTest(unittest.TestCase):
    def test_keyword_in_input_is_flagged(self):
        hits = fixture_scan.scan([case("X1", "CX-103 划痕老是判错", ["划痕", "阈值"])])
        self.assertEqual(hits[0]["leaked"], ["划痕"])
        self.assertEqual(hits[0]["total"], 2)
        self.assertAlmostEqual(hits[0]["ratio"], 0.5)

    def test_keyword_absent_is_clean(self):
        self.assertEqual(fixture_scan.scan([case("X2", "CX-102 看看", ["批次"])]), [])

    def test_single_char_word_is_ignored(self):
        """单字词在中文题面里几乎必然出现，报了只是噪音。"""
        self.assertEqual(fixture_scan.scan([case("X3", "光源亮度不够", ["光"])]), [])

    def test_synonym_group_is_expanded(self):
        """同义词组任一命中也算 —— 判据允许组内任一词，扫描就得跟着展开。"""
        hits = fixture_scan.scan([case("X4", "表面有毛刺", [["划痕", "毛刺"], "阈值"])])
        self.assertEqual(hits[0]["leaked"], ["毛刺"])

    def test_turns_are_part_of_the_body(self):
        """多轮题面也算题面：M1 的坑就在第 2 轮里。"""
        hits = fixture_scan.scan([case("X5", "查一下", ["标定"],
                                       turns=["cx-104 数据", "标定漂移是什么意思"])])
        self.assertEqual(hits[0]["leaked"], ["标定"])

    def test_required_also_leaked_is_reported(self):
        hits = fixture_scan.scan([case("X6", "划痕判错", ["划痕"],
                                       req=["划痕"])])
        self.assertEqual(hits[0]["required_leaked"], ["划痕"])


class DenominatorTest(unittest.TestCase):
    """分母必须是全卷的关键词总数 —— 这是第一版真犯过的错。"""

    def test_ratio_uses_all_cases_not_only_flagged(self):
        trajs = [case("A", "CX-103 划痕", ["划痕", "阈值"]),   # 2 词，1 泄露
                 case("B", "CX-102 看看", ["批次"])]           # 1 词，0 泄露
        s = fixture_scan.summary(trajs)
        self.assertEqual(s["n_words"], 3)
        self.assertEqual(s["n_words_leaked"], 1)
        self.assertAlmostEqual(s["word_leak_ratio"], round(1 / 3, 3),
                               msg="分母写成 2（只算命中的那条）就会得到 0.5")

    def test_clean_fixture_reports_zero_not_none(self):
        s = fixture_scan.summary([case("C", "看看", ["批次"])])
        self.assertEqual(s["n_flagged"], 0)
        self.assertEqual(s["word_leak_ratio"], 0.0)


class RealFixtureTest(unittest.TestCase):
    """把当前题库的事实钉住：改了题目，这两个数就得跟着改。"""

    def test_current_bank_numbers(self):
        s = fixture_scan.summary(TRAJECTORIES)
        self.assertEqual(s["n_cases"], 27)
        self.assertEqual(s["n_flagged"], 5, "命中条数变了：要么改了题面，要么改了判据")
        self.assertEqual(s["n_words_leaked"], 6)
        self.assertEqual(s["n_words"], 60)
        self.assertAlmostEqual(s["word_leak_ratio"], 0.1)

    def test_m1_is_fully_leaked(self):
        """M1 是最严重的一条：两个关键词 100% 来自第 2 轮题面。

        它测的如果只是"结论里出现标定/漂移"，那就是在测复述能力。
        真要修，得把关键词换成只有查库才写得出的东西。
        """
        s = fixture_scan.summary(TRAJECTORIES)
        self.assertEqual(set(s["flagged"].get("M1") or []), {"标定", "漂移"})


if __name__ == "__main__":
    unittest.main()
