# -*- coding: utf-8 -*-
"""首页闸的「报告 vs 当前题表」时差检查：只 warn，但必须真的报出来。

为什么单独钉它
--------------
2026-12-01 改完三条判据（`final_keywords` 从 2/3/2 个扁平词改成三个同义组，
词总数 60 → 69）之后，首页闸依然全绿——因为它比的是「README vs 最新报告」，
而那份报告是改判据之前跑的。绿得没错，但绿的不是现在。

这个盲区当时是靠人读脚本发现的（`check_readme_numbers.py` 只读报告、不读题表）。
现在把它变成一行每次都打出来的字。

钉四件：相等不放话 / 不等要把两个数都打出来并说清下一步 / 报告缺字段时不许瞎报 /
现算值真的来自题表。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_readme_numbers as crn  # noqa: E402


class ReportVsBankTest(unittest.TestCase):
    GATE = "改词表没重跑全量时，闸必须把时差说出来；相同时不许制造噪音"

    def test_equal_is_silent(self):
        self.assertEqual(crn.report_vs_bank(69, 69), (False, ""))

    def test_drift_names_both_numbers(self):
        drift, msg = crn.report_vs_bank(60, 69)
        self.assertTrue(drift)
        self.assertIn("60", msg)
        self.assertIn("69", msg)
        self.assertIn("全量", msg,
                      "提示里必须说清下一步是跑全量，否则读的人不知道该做什么")

    def test_missing_report_field_is_skipped(self):
        """早先的报告没有 scans.fixture_leak 时不许报假警。"""
        self.assertEqual(crn.report_vs_bank(None, 69), (False, ""))

    def test_bank_count_is_live(self):
        """现算值必须真的来自题表，且至少覆盖原来的 60 个词。"""
        n = crn.current_bank_words()
        self.assertIsInstance(n, int)
        self.assertGreaterEqual(n, 60)


if __name__ == "__main__":
    unittest.main()
