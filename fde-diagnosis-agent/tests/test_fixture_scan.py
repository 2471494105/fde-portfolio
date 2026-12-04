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
    GATE = "扫描口径本身：单字不算、词组展开、多轮题面算题面"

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

    GATE = "分母是全卷关键词，不是命中的那几条：写错分母会把 27 条说成 5 条"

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


class RequiredGateTest(unittest.TestCase):
    """required 是"缺一即失败"的硬闸，后果比 keywords 泄露重一级，单独算。"""

    GATE = "硬闸整组落在题面才算白送；半个弱词不许标红，否则告警失去分量"

    def test_required_all_leaked_means_gate_is_free(self):
        hits = fixture_scan.scan([case("Y1", "划痕判错", ["划痕"], req=["划痕"])])
        self.assertTrue(fixture_scan._req_gate_free(hits[0]))

    def test_required_partly_hard_is_not_free(self):
        """两词闸里只泄露一个，还有一半是必须查库的，不算白送。"""
        hits = fixture_scan.scan([case("Y2", "划痕判错", ["划痕"],
                                       req=["划痕", "阈值"])])
        self.assertFalse(fixture_scan._req_gate_free(hits[0]))

    def test_summary_counts_required_separately(self):
        s = fixture_scan.summary([case("Y3", "划痕", ["划痕"],
                                       req=["划痕", "阈值"])])
        self.assertEqual(s["n_required"], 2)
        self.assertEqual(s["n_required_leaked"], 1)
        self.assertAlmostEqual(s["required_leak_ratio"], 0.5)

    def test_severe_is_only_for_whole_criterion(self):
        """`!!` 的判据：整条白送才算。半个弱词只报不红。"""
        half = fixture_scan.summary([case("Y4", "划痕", ["划痕", "阈值"],
                                          req=["划痕", "阈值"])])
        self.assertEqual(half["severe"], [])
        whole = fixture_scan.summary([case("Y5", "标定漂移", ["标定", "漂移"],
                                           req=["标定"])])
        self.assertEqual(whole["severe"], ["Y5"])


class RealFixtureTest(unittest.TestCase):
    """把当前题库的事实钉住：改了题目，这两个数就得跟着改。"""

    GATE = "全卷没有整条白送的判据；M1 的硬闸不许退回题面词"

    def test_current_bank_numbers(self):
        s = fixture_scan.summary(TRAJECTORIES)
        self.assertEqual(s["n_cases"], 27)
        self.assertEqual(s["n_flagged"], 5, "命中条数变了：要么改了题面，要么改了判据")
        self.assertEqual(s["n_words_leaked"], 7)
        # 2026-12-01：I1/I3/I4 的判据词由扁平写法（2/3/2 个必中落点）改成
        # 同义组（每组多列几种同义说法），词总数 60 → 69；落在题面的仍是 5 个，
        # 所以比例从 8.3% 降到 7.2%。这不是"题变便宜了"，是分母变大了——
        # 新增的 9 个词全都只能靠查库写出。
        #
        # 2026-12-01 晚：I3 撤掉整套措辞组、改用结构尺（DOC-113），词总数 69 → 63。
        # 比例 7.2% → 7.9% 是分母变小的账，不是白送变多——泄漏的仍是 5 条 5 词，
        # 一个没变。这两行数字要一起看，只看比例会读反。
        # 2026-12-02：I9 补 4 个自然措辞（没有任何工单 / 没有工单记录 / 无工单记录 /
        # 零张工单），词总数 63 → 67。四个词都只能靠查库写出（库里有没有单你事先不知道），
        # 泄漏的仍是 5 条 5 词，比例 7.9% → 7.5% 是分母变大的账，不是白送变少。
        # 2026-12-04：T2 由单值 `1-3号` 改成 7 词同义组（DOC-141），词总数 67 → 73。
        # 新增 6 词都是「指出用户前提错了」的说法（三个工位 / 3个工位 / 不是两个 /
        # 并非两个 / 不止两个 / 超过两个），题面里一个都不含——
        # 题面写的是「不是只有两个工位」，"不是"与"两个"不相连，字面扫描抓不到。
        # 泄漏仍是 5 条 5 词，比例 7.5% → 6.8% 同样是分母变大的账。
        #
        # 2026-12-04 晚（DOC-142 判据锚定批）：H1/H4/M2/A2/A4/M1/T3/I5/I6/I7 十道题的
        # 判据改写成概念组 + 反向断言，词总数 73 → 162。泄漏从 5 词涨到 **7** 词，
        # 涨的两个是 A2 的『其他缺陷』（题面原句有）与 M1 的『漂移』（第 2 轮题面有）
        # ——两者都在 **keywords**，不在硬闸：前者是泛称组的一员（正因为它白送，
        # 泛称不许进硬闸，见 trajectories.py A2 注释），后者是题面术语。
        # 比例 6.8% → 4.3% 主要是分母从 73 涨到 162 的账，但泄漏词多 2 个是事实，
        # 不要把它读成"白送变少了"。
        self.assertEqual(s["n_words"], 160)
        self.assertAlmostEqual(s["word_leak_ratio"], round(7 / 160, 3))
        # 硬闸口径：34 词（A2/A4 各 3 词 + M1 的格式锚 + H1/H4/M2 的概念组 + …），
        # 落在题面的仍是 0 词——这是全卷最该守的那条线。
        self.assertEqual(s["n_required"], 34)
        self.assertEqual(s["n_required_leaked"], 0)

    def test_m1_hard_gate_is_no_longer_free(self):
        """M1 修过两次，两次都是"硬闸别退回题面词"。

        2026-12-01：keywords/required 都是题面里的「标定」「漂移」→ 硬闸改成 0.42。
        2026-12-04（DOC-142）：0.42 绑的是"最近一条标定记录"这个位置，追加一条就失效
        → 硬闸换成格式锚（毫米级两位小数）。两个题面词退回 keywords 做软计分，
        所以 leaked 从 ["标定"] 变成 ["标定","漂移"]——但 required_leaked 仍是空，
        硬闸一个题面词都没有。
        """
        hits = {h["id"]: h for h in fixture_scan.scan(TRAJECTORIES)}
        self.assertIn("M1", hits)
        self.assertEqual(hits["M1"]["leaked"], ["标定", "漂移"],
                         "两个词都在 keywords 里软计分，不进硬闸")
        self.assertEqual(hits["M1"]["required_leaked"], [])
        self.assertFalse(fixture_scan._req_gate_free(hits["M1"]))

    def test_no_case_has_a_fully_free_gate(self):
        """全卷没有任何一条用例的硬闸整体落在题面上。"""
        free = [h["id"] for h in fixture_scan.scan(TRAJECTORIES)
                if fixture_scan._req_gate_free(h)]
        self.assertEqual(free, [])

    def test_no_case_is_severe(self):
        """同上，但走 summary 的 severe 口径——跑评测时 `!!` 就靠它。"""
        self.assertEqual(fixture_scan.summary(TRAJECTORIES)["severe"], [])


if __name__ == "__main__":
    unittest.main()
