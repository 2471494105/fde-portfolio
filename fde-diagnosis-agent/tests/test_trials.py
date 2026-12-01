# -*- coding: utf-8 -*-
"""pass^k 聚合的判定逻辑（eval/trials.py 的纯函数）。

不跑模型、不解码报告文件：聚合只要能把"N 份报告 → 三种口径"算对，
剩下的事（复位、子进程）由编排层负责，端到端跑一次全量来验。
"""

import contextlib
import io
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import trials  # noqa: E402

META = {"model": "deepseek-chat", "code_hash": "c" * 12, "cases_hash": "d" * 12,
        "seed_hash": "9caa1322fbfc", "grader_hash": "e" * 12}


def report(outcomes, meta=None, types=None, total=None, scope="full", only=None):
    """造一份报告，默认按「全量」造：scope=full、cases_total 等于实际条数。

    `total` 用来模拟"报告自己声明了更多用例、但 results 里没有"——
    真实场景就是 --only 那 1 条对 27 条的差。
    """
    types = types or {}
    m = dict(meta or META)
    m["scope"] = scope
    m["only"] = list(only or [])
    m["cases_total"] = len(outcomes) if total is None else total
    return {"meta": m,
            "results": [{"id": k, "type": types.get(k), "semantic_ok": v}
                        for k, v in outcomes.items()]}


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


class PassCaretCurveTest(unittest.TestCase):
    """pass^k 必须是 tau-bench 的 E[C(c,k)/C(n,k)]，不是"全过"换个名字。

    只算"全过"的话，k 一旦小于轮数就没有意义，等于永远只能报一个点。
    """

    GATE = "pass^k 按 tau-bench 的组合数口径算，不是把全过换个名字"

    def _three_rounds(self):
        return [report({"A": True, "B": False, "C": True}),
                report({"A": True, "B": False, "C": True}),
                report({"A": True, "B": False, "C": False})]

    def test_curve_pass_1_is_average_pass_rate(self):
        """k=1 时应等于各题通过率的平均（5/9），不是第一轮的通过率。"""
        agg = trials.aggregate(self._three_rounds())
        self.assertAlmostEqual(agg["pass_caret_k_curve"][1], round(5 / 9, 4))
        # 第一轮 A/C 过、B 红 → pass@1 = 2/3；两者刻意不同，防止口径混用。
        self.assertAlmostEqual(agg["pass_at_1_rate"], round(2 / 3, 4))

    def test_curve_at_k_equal_n_matches_all_pass(self):
        """k = 轮数时，曲线与老的"全过"口径必须一致，否则就是两套标准。"""
        agg = trials.aggregate(self._three_rounds())
        self.assertAlmostEqual(agg["pass_caret_k_curve"][3],
                               agg["pass_caret_k_rate"])

    def test_curve_drops_cases_with_too_few_trials(self):
        """只跑了 2 轮的题算不出 pass^3：缺席，不许补 0 当分母。"""
        reps = [report({"A": True, "B": False}),
                report({"A": True, "B": False}),
                report({"B": False})]
        agg = trials.aggregate(reps)
        self.assertAlmostEqual(agg["pass_caret_k_curve"][2], 0.5)  # A=1, B=0
        self.assertAlmostEqual(agg["pass_caret_k_curve"][3], 0.0)  # A 缺席，只剩 B

    def test_curve_is_none_when_nothing_reaches_k(self):
        """一条都凑不够 k 轮时返回 None，不是 0：0 是"跑了都失败"。"""
        agg = trials.aggregate([report({"A": True})])
        self.assertIsNone(trials._comb_pass_caret_k(agg["cases"], 5))



class ScopeCoverageTest(unittest.TestCase):
    """聚合的分母是不是「应当评测的全部用例」。

    `order` 从各报告里收集，所以某条用例若在所有轮次都没出现，
    它连 key 都没有——不进分子、不进分母，`incomplete` 也抓不到。
    实测（2026-12-01）：三份 --only=I8 的报告（各 1/27）聚合成
    「pass^k 100.0%、轮数 3 用例 1、axes_mixed 空」，没有一行告警。
    """

    def test_full_report_is_clean(self):
        """全量报告不许报范围问题，否则真相是从此没人信这个告警。"""
        agg = trials.aggregate([report({"A": True, "B": False})])
        self.assertEqual(agg["scope_issues"], [])
        self.assertTrue(agg["scope_ok"])

    def test_subset_report_names_the_picked_case(self):
        """--only 报告要说出它选了哪几条，不能只说"范围不全"。"""
        agg = trials.aggregate([
            report({"I8": True}, total=27, scope="subset", only=["I8"])])
        self.assertFalse(agg["scope_ok"])
        joined = " ".join(agg["scope_issues"])
        self.assertIn("子集", joined)
        self.assertIn("I8", joined)

    def test_short_coverage_counts_the_gap(self):
        """声明 27 条、只聚合到 1 条：缺口数要说出来，不能只说"不全"。"""
        agg = trials.aggregate([report({"I8": True}, total=27)])
        joined = " ".join(agg["scope_issues"])
        self.assertIn("1/27", joined)
        self.assertIn("26", joined)

    def test_three_subset_reports_stay_flagged(self):
        """三份都只跑同一条：轮数上去了，分母仍是 1。这才是最容易骗人的形态。"""
        reps = [report({"I8": True}, total=27, scope="subset", only=["I8"])] * 3
        agg = trials.aggregate(reps)
        self.assertEqual(agg["n_trials"], 3)
        self.assertEqual(agg["n_cases"], 1)
        self.assertEqual(agg["pass_caret_k_rate"], 1.0)  # 数是真的
        self.assertFalse(agg["scope_ok"])                # 但不可引用
        self.assertEqual(agg["axes_mixed"], [])          # 四轴一致，抓不到

    def test_missing_cases_total_is_not_a_pass(self):
        """报告没声明用例总数时，不能因为"查不出问题"就当作没问题。"""
        rep = report({"A": True})
        del rep["meta"]["cases_total"]
        agg = trials.aggregate([rep])
        self.assertFalse(agg["scope_ok"])
        self.assertIn("cases_total", " ".join(agg["scope_issues"]))

    def test_more_cases_than_declared_is_flagged(self):
        """报告之间对不齐（聚合到的比声明还多）同样不算干净。"""
        agg = trials.aggregate([report({"A": True, "B": True}, total=1)])
        self.assertFalse(agg["scope_ok"])
        self.assertIn("2", " ".join(agg["scope_issues"]))

    def test_no_report_at_all(self):
        agg = trials.aggregate([])
        self.assertFalse(agg["scope_ok"])

    def test_print_report_marks_pass_caret_k_unusable(self):
        """结论行自己带标记：不然读者只会看到一眼漂亮的 100%。"""
        reps = [report({"I8": True}, total=27, scope="subset", only=["I8"])] * 3
        agg = trials.aggregate(reps)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            trials.print_report(agg, [Path("x.json")])
        out = buf.getvalue()
        self.assertIn("覆盖的用例不全", out)
        line = next(ln for ln in out.splitlines() if ln.startswith("pass^k"))
        self.assertIn("不可引用", line)
        # 告警要排在结论之前，否则同时出现时读者的眼睛先落了结论。
        # 锚 "\npass^k" 是因为标题行 "=== pass^k 汇总 ===" 里也含这个串。
        self.assertLess(out.index("覆盖的用例不全"), out.index("\npass^k"))

    def test_main_refuses_only_with_multi_trial(self):
        """--only 与 --n>1 同用直接拒：这个组合能把核心指标变成单样本数字。

        拒在 main 的最前面（不连库、不跑模型），所以这条测试只花毫秒。
        """
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = trials.main(["--n=3", "--only=I8"])
        self.assertEqual(code, 2)
        self.assertIn("不能一起用", buf.getvalue())


class WilsonIntervalTest(unittest.TestCase):
    """点估计旁边的区间：27 条样本撑不起一位小数。

    答辩会问"96.3% 准不准""再多跑几轮会不会变"。这两问的答案不在
    96.3% 里，在它的区间里。所以区间必须由代码算、进报告、进 JSON，
    不能靠人临时拿计算器补一句。
    """

    GATE = "点估计必须带 Wilson 区间：27 条样本撑不起一位小数"

    def test_real_26_of_27_case(self):
        """26/27 的 95% 区间是 81.7%–99.3%——下界掉到八成才露出样本太少。"""
        lo, hi = trials._wilson([True] * 26 + [False])
        self.assertAlmostEqual(lo, 0.8172, places=3)
        self.assertAlmostEqual(hi, 0.9935, places=3)

    def test_all_pass_still_has_an_interval(self):
        """全过也有下限：7/7 的下限只有 64.6%，不能当"保证"引用。"""
        lo, hi = trials._wilson([True] * 7)
        self.assertAlmostEqual(lo, 0.6457, places=3)
        self.assertLessEqual(hi, 1.0)
        self.assertGreater(hi, 0.99)

    def test_interval_widens_as_n_shrinks(self):
        """样本越少区间越宽——这是它存在的意义，不是缺陷。

        比宽度而不是比上界：上界会被 min(1.0, …) 截住，n=1 与 n=27
        全过时都停在 1.0，看不出差别。
        """
        wide = trials._wilson([True])
        narrow = trials._wilson([True] * 27)
        self.assertLess(wide[0], narrow[0])
        self.assertGreater(wide[1] - wide[0], narrow[1] - narrow[0])

    def test_unevaluated_rounds_leave_no_denominator(self):
        """全没评到就没有区间；缺轮的 None 不进分母（与 _rate 同口径）。"""
        self.assertIsNone(trials._wilson([]))
        self.assertIsNone(trials._wilson([None, None]))
        self.assertEqual(trials._wilson([True, None]), trials._wilson([True]))

    def test_aggregate_exposes_ci_for_total_and_groups(self):
        reps = [report({"A": True, "B": False}),
                report({"A": True, "B": False})]
        agg = trials.aggregate(reps)
        self.assertEqual(len(agg["pass_caret_k_ci"]), 2)
        for g in agg["by_class"].values():
            self.assertEqual(len(g["pass_caret_k_ci"]), 2,
                             "分类型也要带区间，否则 7/7 的 100% 会被当保证读")


class SeedMismatchTest(unittest.TestCase):
    GATE = "库里有别的用例留下的工单就拒跑：否则多轮结果不可复现"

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


class ClassSplitTest(unittest.TestCase):
    """分类型口径：一张总表会把"该闭嘴"和"该判断"平均成一个数。

    拦截（信息不全/陷阱）与写操作的正确行为是**不动手**，
    诊断类才考"敢下判断"。这两组混在一起算，谁也看不出问题在哪一组。
    """

    def test_intercept_and_write_are_reported_separately(self):
        types = {"I4": "信息不全", "T3": "陷阱", "W3": "建单", "H1": "硬件"}
        reps = [report({"I4": True, "T3": True, "W3": True, "H1": False}, types=types),
                report({"I4": True, "T3": True, "W3": True, "H1": False}, types=types)]
        agg = trials.aggregate(reps)
        self.assertEqual(agg["by_class"]["拦截"]["n"], 2)
        self.assertEqual(agg["by_class"]["拦截"]["pass_caret_k"], 1.0)
        self.assertEqual(agg["by_class"]["写操作"]["pass_caret_k"], 1.0)
        self.assertEqual(agg["by_class"]["诊断"]["pass_caret_k"], 0.0)
        self.assertEqual(agg["by_class"]["诊断"]["red"], ["H1"])
        # 总表仍然是 3/4：分类型不替代总表，只是把总表拆开看。
        self.assertAlmostEqual(agg["pass_caret_k_rate"], 0.75)

    def test_unknown_type_lands_in_other(self):
        """类型不在映射里必须显形，不能静默丢进某一类。"""
        agg = trials.aggregate([report({"X1": True}, types={"X1": "怪类型"})])
        self.assertEqual(agg["cases"][0]["class"], "其他")
        self.assertEqual(agg["by_class"]["其他"]["ids"], ["X1"])

    def test_type_from_later_report_is_picked_up(self):
        """第一份报告没带 type 时，后面的补上，别让它掉进"其他"。"""
        reps = [report({"I4": True}),
                report({"I4": True}, types={"I4": "信息不全"})]
        agg = trials.aggregate(reps)
        self.assertEqual(agg["cases"][0]["class"], "拦截")

    def test_incomplete_case_stays_visible_but_unstable(self):
        """缺轮的那条仍在分组里（看得见），但 pass^k 是 None（不能声称稳）。"""
        types = {"I4": "信息不全"}
        reps = [report({"I4": True}, types=types), report({}, types=types)]
        g = trials.aggregate(reps)["by_class"]["拦截"]
        self.assertEqual(g["n"], 1)
        self.assertAlmostEqual(g["pass_at_1"], 1.0)
        self.assertIsNone(g["pass_caret_k"])

    def test_class_sizes_sum_to_total(self):
        types = {"A": "硬件", "B": "建单", "C": "陷阱", "D": "怪类型"}
        agg = trials.aggregate([report({k: True for k in types}, types=types)])
        self.assertEqual(sum(g["n"] for g in agg["by_class"].values()),
                         agg["n_cases"])


if __name__ == "__main__":
    unittest.main()
