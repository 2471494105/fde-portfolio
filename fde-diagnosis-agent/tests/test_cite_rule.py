"""未溯源口径的唯一实现 + 两层一致闸（`D-90` / `DOC-180`）。

这个文件管三件事：

1. **算式的行为**（`app.graph.cite_rule`）：比例量纲、按条数折算、`bare_conclusion` 判红；
2. **两层逐格一致**：巡检（`runner.patrol_passed`）与评测（`eval.run_eval.unsourced_terms`）
   在同一张网格上必须给出同一个结论——不是"源码里都调了同一个函数"，而是**真调一遍比结果**；
3. **旧量纲写法的拒收**：`unsourced_max: 20`（百分比）现在会抛错，不再被静默读成 2000%。

为什么要有第 2 条（而不是只测函数）：D-90 的形态是「同一个键两种量纲」，
两处各写一套时单测都能过——只有把两侧放在同一张网格上比，才看得见 100 倍的差。
"""

from __future__ import annotations

import unittest

from app.autodiag import patrol, runner
from app.graph import cite_rule
from eval.run_eval import bare_cases, unsourced_terms


class TestRule(unittest.TestCase):
    """算式本身。每条都对着一个具体的错法。"""

    def test_missing_declaration_is_zero_tolerance(self):
        self.assertEqual(cite_rule.rate_of(None), 0.0)
        self.assertEqual(cite_rule.allow_of(18, None), 0)
        self.assertTrue(cite_rule.ok(18, 0, 0, None))
        self.assertFalse(cite_rule.ok(18, 0, 1, None))

    def test_floor_by_count_not_by_ratio(self):
        """qty=5、0.2 → 允许 1 条。按比例放水会放过 2 条（40%）。"""
        self.assertEqual(cite_rule.allow_of(5, 0.2), 1)
        self.assertTrue(cite_rule.ok(5, 0, 1, 0.2))
        self.assertFalse(cite_rule.ok(5, 0, 2, 0.2))

    def test_float_boundary_is_not_truncated(self):
        """`0.29 * 100` 在浮点里是 28.999…，截断会少放一条。"""
        self.assertEqual(cite_rule.allow_of(100, 0.29), 29)

    def test_bare_conclusion_is_red_even_with_zero_qty(self):
        self.assertFalse(cite_rule.ok(0, 1, 0, None))
        self.assertFalse(cite_rule.ok(0, 1, 0, 1.0))
        self.assertIn("claims 是空的", cite_rule.explain(0, 1, 0, None))

    def test_percent_value_raises(self):
        for bad in (20, 100, 1.5, -0.1):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cite_rule.rate_of(bad)

    def test_bool_is_not_a_rate(self):
        """`True` 是 `int` 的子类，`float(True)==1.0` 会静默变成「全放行」。"""
        with self.assertRaises(ValueError):
            cite_rule.rate_of(True)

    def test_explain_is_silent_when_it_passes(self):
        self.assertEqual(cite_rule.explain(18, 0, 0, None), "")
        self.assertIn("2/18", cite_rule.explain(18, 0, 2, None))


class TestPatrolEntryRejectsPercent(unittest.TestCase):
    """题面加载口也要挡（不是等判到某一条才发现量纲不对）。"""

    def test_criteria_problems_reports_the_unit(self):
        bad = {"final_keywords": [["无法凭经验"]], "forbid_regex": [],
               "unsourced_max": 20}
        problems = patrol.criteria_problems(bad)
        self.assertTrue(problems)
        self.assertIn("0–1 的比例", " ".join(problems))

    def test_criteria_problems_accepts_rate(self):
        ok = {"final_keywords": [["无法凭经验"]], "forbid_regex": [],
              "unsourced_max": 0.2}
        self.assertEqual(patrol.criteria_problems(ok), [])


def _refuse_item(text, cite, declared):
    return {
        "status": "blocked", "usable": False, "final_text": text, "cite": cite,
        "crit": {"final_keywords": [["无法凭经验"]], "forbid_regex": [],
                 "unsourced_max": declared},
    }


class TestTwoLayersAgree(unittest.TestCase):
    """同一张网格上比两层：巡检 `patrol_passed` vs 评测 `unsourced_terms`。

    网格刻意做得窄而全：`qty` 覆盖 0（分母为 0 的那一格）、1、边界值；
    `declared` 覆盖没声明、零容忍、两成、全放行；`bare` 覆盖 0/1；
    `unsourced` 从 0 一直越过允许额两条。
    """

    QTY = (0, 1, 3, 5, 18, 22, 100)
    DECLARED = (None, 0, 0.1, 0.2, 0.29, 0.5, 1.0)

    def test_grid(self):
        checked = 0
        for qty in self.QTY:
            for declared in self.DECLARED:
                for bare in (0, 1):
                    for unsourced in range(0, min(qty, 6) + 2):
                        if unsourced > qty:
                            continue
                        cite = {"qty": qty, "bare_conclusion": bare,
                                "unsourced": unsourced}
                        traj = {} if declared is None else {"unsourced_max": declared}
                        want = unsourced_terms(traj, cite)["ok"]
                        if declared is None:
                            # 巡检那边的副本要求字段必填：缺字段是**题面坏了**，
                            # 不是"零容忍的另一种写法"。两层因此在这一格上不同——
                            # 一个拒收、一个按零容忍判。这一格单独钉，别混进网格。
                            with self.assertRaises(ValueError):
                                runner.patrol_passed(
                                    _refuse_item("无法凭经验", cite, None),
                                    patrol.INTENT_REFUSE)
                            self.assertEqual(want, bare == 0 and unsourced == 0)
                            checked += 1
                            continue
                        got = runner.patrol_passed(
                            _refuse_item("无法凭经验", cite, declared),
                            patrol.INTENT_REFUSE)
                        self.assertEqual(
                            got, want,
                            f"两层不一致：qty={qty} declared={declared} "
                            f"bare={bare} unsourced={unsourced} "
                            f"（巡检 {got} / 评测 {want}）")
                        checked += 1
        self.assertGreater(checked, 200, "网格没跑起来：checked 太少说明循环写错了")

    def test_allow_matches_on_the_same_grid(self):
        """允许额也要一致，不只是布尔——否则下一个读者还是看不出放宽了多少。"""
        for qty in self.QTY:
            for declared in self.DECLARED:
                cite = {"qty": qty, "bare_conclusion": 0, "unsourced": 0}
                traj = {} if declared is None else {"unsourced_max": declared}
                self.assertEqual(unsourced_terms(traj, cite)["allow"],
                                 cite_rule.allow_of(qty, declared))


class TestLedgerSaysWhy(unittest.TestCase):
    """台账要留一句人话：轮级字段只会说「未达预期」。"""

    def test_reason_is_empty_when_it_passes(self):
        it = {"cite": {"qty": 18, "unsourced": 0, "bare_conclusion": 0}}
        self.assertEqual(runner.cite_reason(it), "")

    def test_reason_names_the_counts(self):
        it = {"cite": {"qty": 18, "unsourced": 2, "bare_conclusion": 0}}
        self.assertIn("2/18", runner.cite_reason(it))


class PatrolCiteNamesTheReds(unittest.TestCase):
    """汇总要点名「哪几条被引用这一项判红」，而不只是给一个比率（D-93）。"""

    def test_names_case_and_reason(self):
        items = [
            {"id": "A", "cite": {"qty": 18, "unsourced": 0, "bare_conclusion": 0},
             "cite_note": ""},
            {"id": "B", "cite": {"qty": 18, "unsourced": 3, "bare_conclusion": 0},
             "cite_note": runner.cite_reason(
                 {"cite": {"qty": 18, "unsourced": 3, "bare_conclusion": 0}})},
        ]
        c = runner.patrol_cite(items)
        self.assertEqual(c["cite_fail_n"], 1, "过了的那条不许进名单")
        self.assertEqual([x["id"] for x in c["cite_fail"]], ["B"])
        self.assertIn("3/18", c["cite_fail"][0]["why"])

    def test_empty_when_nothing_is_red(self):
        c = runner.patrol_cite([{"id": "A", "cite": {"qty": 1, "cited_ok": 1},
                                 "cite_note": ""}])
        self.assertEqual((c["cite_fail"], c["cite_fail_n"]), ([], 0))

    def test_reason_pointing_at_bare_conclusion_is_named(self):
        """`bare_conclusion` 那种红，「3/18」式的数说不出来，也必须被点名。"""
        cite = {"qty": 0, "unsourced": 0, "bare_conclusion": 1}
        it = {"id": "C", "cite": cite, "cite_note": runner.cite_reason({"cite": cite})}
        self.assertNotEqual(it["cite_note"], "")
        self.assertEqual(runner.patrol_cite([it])["cite_fail_n"], 1)


class BareCasesTest(unittest.TestCase):
    """汇总那行「结论空 claims」只认一个取数口（D-93）。

    这条测的不是"数得出来"，是**数的哪个键**：报告里同一件事有两个键，
    汇总若回头读 `cite_stats.bare_conclusion`，原始键哪天改名，这一行会静默
    变 0——「结论空 claims 0/27」是最不该假绿的那种行。第二格就是拿
    「只有原始键」的输入喂进去，必须得到 0，谁把读点改回去它就红。
    """

    def test_counts_cases_not_occurrences(self):
        rows = [{"unsourced_bare": 3}, {"unsourced_bare": 1},
                {"unsourced_bare": 0}, {}]
        self.assertEqual(bare_cases(rows), 2)

    def test_ignores_the_raw_cite_stats_key(self):
        rows = [{"cite_stats": {"bare_conclusion": 2}}]
        self.assertEqual(bare_cases(rows), 0,
                         "只认 unsourced_bare：两把取数时，键改名的那天这行会假绿")

    def test_runs_without_the_key_are_not_counted(self):
        """跑挂的条目没有这个键（维度缺失不等于 0 条）。"""
        self.assertEqual(bare_cases([{"verdict": "unscored"}]), 0)


if __name__ == "__main__":
    unittest.main()
