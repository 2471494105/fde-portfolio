# -*- coding: utf-8 -*-
"""pass^k 聚合的判定逻辑（eval/trials.py 的纯函数）。

不跑模型、不解码报告文件：聚合只要能把"N 份报告 → 三种口径"算对，
剩下的事（复位、子进程）由编排层负责，端到端跑一次全量来验。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import trials  # noqa: E402

META = {"model": "deepseek-chat", "code_hash": "c" * 12, "cases_hash": "d" * 12,
        "seed_hash": "9caa1322fbfc", "grader_hash": "e" * 12}


def report(outcomes, meta=None):
    return {"meta": meta or dict(META),
            "results": [{"id": k, "semantic_ok": v} for k, v in outcomes.items()]}


class AggregateTest(unittest.TestCase):
    def test_three_verdicts(self):
        """稳定绿 / 稳定红 / 抖动必须分得开，且三种口径各算各的。"""
        reps = [report({"A": True, "B": False, "C": True}),
                report({"A": True, "B": False, "C": False}),
                report({"A": True, "B": False, "C": True})]
        agg = trials.aggregate(reps)
        self.assertEqual(agg["stable_green"], ["A"])
        self.assertEqual(agg["stable_red"], ["B"])
        self.assertEqual(agg["flaky"], ["C"])
        self.assertAlmostEqual(agg["pass_at_1_rate"], round(2 / 3, 4))
        self.assertAlmostEqual(agg["pass_at_k_rate"], round(2 / 3, 4))
        self.assertAlmostEqual(agg["pass_caret_k_rate"], round(1 / 3, 4))

    def test_missing_trial_is_neither_green_nor_red(self):
        """某轮没评到这条：不能当红（记到模型头上），也不能当绿（白送一次）。"""
        reps = [report({"A": True}), report({}), report({"A": True})]
        agg = trials.aggregate(reps)
        case = agg["cases"][0]
        self.assertEqual(case["outcomes"], [True, None, True])
        self.assertIsNone(case["all_pass"], "评不全就不能声称稳")
        self.assertEqual(agg["incomplete"], ["A"])
        self.assertNotIn("A", agg["stable_green"])
        self.assertFalse(any(agg["flaky"]))
        self.assertAlmostEqual(agg["pass_at_1_rate"], 1.0)
        self.assertAlmostEqual(agg["pass_at_k_rate"], 1.0)
        self.assertIsNone(agg["pass_caret_k_rate"],
                          "只有部分轮次评到的集合上，pass^k 没有分母")

    def test_axes_mixing_is_flagged(self):
        """两轮换了代码却合并成一张表，等于把两个版本的成绩加在一起。"""
        reps = [report({"A": True}),
                report({"A": False}, meta=dict(META, code_hash="f" * 12))]
        agg = trials.aggregate(reps)
        self.assertIn("code_hash", agg["axes_mixed"])

    def test_single_trial_equals_pass_at_1(self):
        """n=1 时三档必须重合——否则口径本身就错了。"""
        agg = trials.aggregate([report({"A": True, "B": False})])
        self.assertEqual(agg["pass_at_1_rate"], agg["pass_caret_k_rate"])
        self.assertEqual(agg["pass_at_1_rate"], agg["pass_at_k_rate"])


class SeedMismatchTest(unittest.TestCase):
    def test_seed_state_passes(self):
        self.assertEqual(trials.seed_mismatch({"devices": 5, "work_orders": 1,
                                               "defect_logs": 1000, "alarms": 8}), [])

    def test_leftover_orders_are_caught(self):
        bad = trials.seed_mismatch({"devices": 5, "work_orders": 4,
                                    "defect_logs": 1000, "alarms": 8})
        self.assertEqual(len(bad), 1)
        self.assertIn("work_orders=4", bad[0])
        self.assertIn("种子态应为 1", bad[0])


class PickReportTest(unittest.TestCase):
    """这一轮的产物只能靠"比开跑前都新"认出来。

    run_eval 的文件名精度是分钟，两轮同分钟会覆盖同名文件；用时间窗又会把
    上一轮贴边落盘的报告算进来（2026-11-30 第 2 轮就是这么挂的）。
    """

    def test_only_newer_than_prev_counts(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            old = d / "report_20261130_2000_80af674.json"
            old.write_text("{}", encoding="utf-8")
            os.utime(old, (100.0, 100.0))
            # 同名覆盖：名字没变、只是更新了
            old.write_text('{"a":1}', encoding="utf-8")
            os.utime(old, (200.0, 200.0))
            (d / "report_eval.json").write_text("{}", encoding="utf-8")
            os.utime(d / "report_eval.json", (200.0, 200.0))

            real = trials.REPORT_DIR
            trials.REPORT_DIR = d
            try:
                hits = trials._pick_report(150.0)
                self.assertEqual([p.name for p in hits],
                                 ["report_20261130_2000_80af674.json"])
                self.assertEqual(trials._pick_report(200.0), [], "不比自己旧，就不算")
            finally:
                trials.REPORT_DIR = real


if __name__ == "__main__":
    unittest.main()
