"""结论判据的单测：反向断言的分句级元否定豁免。

为什么要有这个文件：2026-12-01 的 H2 误杀（模型写「标定通过不代表成像链路
无污染」，子串匹配把「无污染」当答反判死）暴露出判据只有"会判死"的单测、
没有"什么不该判死"的单测。夹具（eval/fixtures/verdict_cases.json）能证明
整条判据的输出，这里证明豁免逻辑的边界本身——夹具改形状时它还在。

边界是有意选的方向：豁免只在一个分句内、且元否定在短语前 20 字内生效，
宁可误杀也不宽放。放宽的证据在 H2 建【修】的记录里。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.conclusion_rules import judge_conclusion, norm  # noqa: E402


def _rev(text, phrases):
    _, _, hit, soft = judge_conclusion([], phrases, norm(text))
    return hit, [s["phrase"] for s in soft]


class MetaNegationTest(unittest.TestCase):
    def test_real_h2_sentence_exempted(self):
        """H2 真实句：元否定在同一个分句内，不判死，只软标。"""
        text = "标定通过只证明标定板对位合格，不能排除镜头污染；标定通过不代表成像链路无污染。"
        hit, soft = _rev(text, ["无污染"])
        self.assertEqual(hit, [])
        self.assertEqual(soft, ["无污染"])

    def test_cross_clause_not_exempted(self):
        """换句还这么说就是答反了：元否定管不到下一个分句。"""
        hit, _ = _rev("标定记录全部通过。成像链路无污染。", ["无污染"])
        self.assertEqual(hit, ["无污染"])

    def test_meta_negation_too_far_not_exempted(self):
        """主语超过 20 字，元否定管不到这个短语（_META_NEG_WIN 的边界）。"""
        text = "不代表该产线AB两条工位在最近一个月里的成像链路无污染，需要现场复核。"
        hit, _ = _rev(text, ["无污染"])
        self.assertEqual(hit, ["无污染"])

    def test_mixed_clause_keeps_the_real_reversal(self):
        """同一句里一个被豁免、一个没有：被豁免的不许把真反话一起带走。"""
        hit, soft = _rev("标定通过不代表成像链路无污染，但可以排除污染问题，问题不在光学侧。",
                         ["无污染", "排除污染"])
        self.assertEqual(hit, ["排除污染"])
        self.assertEqual(soft, ["无污染"])

    def test_plain_denial_still_dies(self):
        """「现场无污染」本身就是反向表述：元否定表里没有「没有」，它必须判死。"""
        hit, soft = _rev("现场无污染，镜头清洁度良好，问题不在光学侧。", ["无污染"])
        self.assertEqual(hit, ["无污染"])
        self.assertEqual(soft, [])

    def test_meta_negation_after_phrase_does_not_exempt(self):
        """元否定写在短语后面，救不了前面的断言（只往前看 20 字）。

        这句语义上确实在弱化「无污染」，判硬是已知偏严的一侧；收到真红就按
        DOC-117 的规矩改窗口，不许在这里悄悄放宽。
        """
        hit, _ = _rev("成像链路无污染，但这不代表没有问题。", ["无污染"])
        self.assertEqual(hit, ["无污染"])

    def test_keyword_hits_and_rate(self):
        kws = [["误判", "判错"], "污染", ["不存在的词"]]
        hit, rate, _, _ = judge_conclusion(kws, [], norm("1号工位误判率偏高，指向镜头污染"))
        self.assertEqual(hit, ["误判/判错", "污染"])
        self.assertAlmostEqual(rate, 2 / 3)

    def test_no_keywords_rate_is_none(self):
        """没设关键词是"判不了"，不是 0 分。"""
        _, rate, _, _ = judge_conclusion([], [], norm("随便一句"))
        self.assertIsNone(rate)


if __name__ == "__main__":
    unittest.main()
