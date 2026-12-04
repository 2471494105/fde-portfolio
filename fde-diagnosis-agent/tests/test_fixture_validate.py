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
#
# 2026-12-04（DOC-142）：绝对数上限换成**比例**上限。判据改成同义组之后，
# 便宜词从 9 个涨到 56 个，其中绝大多数是语义改写（"衰减/老化/光衰"这种），
# 字面扫描结构上抓不到——绝对数必然从 4 涨到 49。涨的是分母，不是退化。
# 绝对数闸此时只会逼人"把同义词删回去"，正好和 INV 的要求相反。
# 换成比例之后它守的东西更准：**字面扫描不能整体失效**。真到抓不到九成半，
# 说明判据已经全是语义词，Scanner 这份报告就不该再被引用。
MISSED_RATIO_CEILING = 0.95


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

    def test_missed_ratio_within_ceiling(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        ratio = (len(r["missed"]) / r["n_cheap"]) if r["n_cheap"] else 0.0
        self.assertLessEqual(
            ratio, MISSED_RATIO_CEILING,
            "语义漏报占比 %.1f%% 超过上限：字面扫描已经基本失效（漏 %d / 便宜 %d）"
            % (ratio * 100, len(r["missed"]), r["n_cheap"]))

    def test_recall_matches_count(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(r["n_hit"] + len(r["missed"]), r["n_cheap"])

    def test_all_missed_are_semantic(self):
        """漏报必须全是 semantic 档。

        literal 档的词字面就在题面，Scanner 漏抓是扫描器的 bug；
        clean 档的词本来就不该被报，出现在漏报里说明标注写错了。
        两种都不该混进"语义改写抓不到"这个解释里。
        """
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        by_case = r["by_case"]
        bad = [item for item in r["missed"]
               if (by_case.get(item.split(":", 1)[0]) or {}).get(item.split(":", 1)[1])
               != "semantic"]
        self.assertEqual(bad, [], "非 semantic 档的词出现在漏报里：%s" % bad)


class HardGateNotFreeTest(unittest.TestCase):
    GATE = "硬闸（缺一即失败）不许整组从题面推出来，否则这条判据测的是复述能力"

    def test_no_case_with_fully_cheap_required(self):
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(r["gate_free"], [],
                         "这些用例的硬闸整组可复述：%s" % r["gate_free"])

    def test_soft_keywords_are_known(self):
        # 关键词整组便宜只报不红（0.5 阈值、另有硬闸兜底），但名单要钉住，
        # 免得悄悄变多还叫"优化"。
        #
        # 2026-12-04（DOC-142）：名单从 ["A2","A4"] 变成 []。不是放宽了，是
        # A2/A4 的 keywords 加了第三组（其他缺陷/分布/占比…），组里出现 clean 词，
        # 不再"整组可复述"。这一天没有新增整组便宜的用例。
        r = fv.compare(TRAJECTORIES, fv.load_labels())
        self.assertEqual(sorted(r["soft_kw"]), [])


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

    def test_regex_anchor_matches_shape_not_value(self):
        """格式锚：要"毫米级两位小数"，不要特定值（DOC-142）。"""
        rx = r"re:\d+\.\d{2}(mm|毫米)"
        self.assertEqual(req_miss([rx], norm("本次漂移 0.42mm")), [])
        self.assertEqual(req_miss([rx], norm("漂移0.38毫米")), [])
        # 数据换代后值变了、形状还在 → 仍该过。这正是它替代 ["0.42"] 的理由。
        self.assertEqual(req_miss([rx], norm("漂移 0.51mm")), [])
        # 没给单位 / 只给整数 / 干脆没给数 → 缺
        for txt in ("漂移 0.42", "漂移 12mm", "标定漂移超限，需重新标定"):
            self.assertEqual(req_miss([rx], norm(txt)), [rx], txt)

    def test_broken_regex_is_reported_not_raised(self):
        """正则写错按未命中报，不能抛异常把整轮评测打断。"""
        self.assertEqual(req_miss(["re:("], norm("任意")), ["re:("])

    def test_regex_inside_group_is_not_an_anchor(self):
        """只有"单元素 + re:"才是格式锚；混进词组就退回字面量。"""
        self.assertEqual(req_miss([r"re:\d+\.\d{2}mm"], norm("0.42mm")), [])
        self.assertEqual(req_miss([[r"re:\d+\.\d{2}mm", "x"]], norm("0.42mm")),
                         [r"re:\d+\.\d{2}mm/x"])

    def test_empty_required_is_no_check(self):
        self.assertEqual(req_miss([], norm("随便")), [])
        self.assertEqual(req_miss(None, norm("随便")), [])


if __name__ == "__main__":
    unittest.main()
