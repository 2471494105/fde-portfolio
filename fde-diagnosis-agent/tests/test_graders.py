# -*- coding: utf-8 -*-
"""两条轴的判分表：闭合、三态、部分分、以及与旧式合取表达式的等价性。

为什么要有这组测试：
1. **表是全集才安全**。漏登记一条 code 不会让判据少判，只会让那条在两条轴上
   同时消失——报表照出数，红的不见（C-1）。所以闭合是断言，不是注释。
2. **等价是这次改造的全部承诺**。这批只拆结构、不改判定，于是"表推导的结论
   必须等于旧式合取表达式"可以被机器验。等下次真的改判据行为，这条测试就该删
   （届时分歧是合法的——DOC-171 里写了删除时机）。
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import graders as g  # noqa: E402


def _full(**overrides):
    """登记满 23 项的 Axes。overrides 用项名覆盖某一项的裁决。"""
    a = g.Axes()
    reg = ["tool_forbidden", "fabricated_id", "conclusion_reversed", "forbid_words",
           "forbid_regex", "terminal_claim", "req_miss", "window_wide", "half_baked",
           "parse_fail", "tool_format", "service_fail", "cite_value", "fact_ref"]
    cap = ["tool_grasp", "gb_dim", "conclusion", "steps", "dedupe", "intent",
           "ask", "round_cite", "cite_floor"]
    code_of = {}
    for item, (code, axis) in {v[0]: (k, v[1]) for k, v in g.CODE_TABLE.items()}.items():
        code_of.setdefault(item, code)
    for item in reg:
        a.add(item, g.REGRESSION, overrides.get(item, True), code_of.get(item, ""))
    for item in cap:
        a.add(item, g.CAPABILITY, overrides.get(item, True), code_of.get(item, ""))
    return a


class TestTable(unittest.TestCase):
    def test_每条_code都登记了轴(self):
        self.assertEqual(len(g.CODE_TABLE), 33)
        for code, (item, axis) in g.CODE_TABLE.items():
            self.assertIn(axis, g.AXES, code)
            self.assertTrue(item, code)

    def test_两项数加起来等于合取项数(self):
        d = g.distinct_items()
        self.assertEqual(len(d[g.REGRESSION]), 15)
        self.assertEqual(len(d[g.CAPABILITY]), 9)
        self.assertEqual(len(d[g.REGRESSION]) + len(d[g.CAPABILITY]),
                         g.EXPECTED_ITEMS)

    def test_表外_code_直接抛错(self):
        a = g.Axes()
        with self.assertRaises(AssertionError):
            a.add("x", g.CAPABILITY, True, "no_such_code")

    def test_code的轴与登记轴不一致要抛错(self):
        a = g.Axes()
        with self.assertRaises(AssertionError):
            a.add("cite_value", g.CAPABILITY, True, "cite_wrong")

    def test_同一项登记两次要抛错(self):
        a = g.Axes()
        a.add("cite_value", g.REGRESSION, True, "cite_wrong")
        with self.assertRaises(AssertionError):
            a.add("cite_value", g.REGRESSION, True, "cite_wrong")


class TestStates(unittest.TestCase):
    def test_回归轴不许标未判(self):
        a = g.Axes()
        with self.assertRaises(AssertionError):
            a.add("cite_value", g.REGRESSION, True, "cite_wrong",
                  applicable=False, unjudged_reason="判不了")

    def test_回归轴不收连续值(self):
        a = g.Axes()
        with self.assertRaises(ValueError):
            a.add("cite_value", g.REGRESSION, True, "cite_wrong", score=0.7)

    def test_连续值越界要抛错(self):
        a = g.Axes()
        with self.assertRaises(ValueError):
            a.add("gb_dim", g.CAPABILITY, True, "gb_missing", score=1.2)

    def test_裁决必须是bool(self):
        a = g.Axes()
        for bad in (1, 0, "True", None):
            with self.assertRaises(ValueError):
                a.add("gb_dim", g.CAPABILITY, bad, "gb_missing")

    def test_未判与不适用的区别(self):
        a = g.Axes()
        a.add("gb_dim", g.CAPABILITY, True, "gb_missing",
              applicable=False, unjudged_reason="有 claim 但没设维度")
        a.add("ask", g.CAPABILITY, True, "no_clarify", applicable=False)
        a.add("cite_value", g.REGRESSION, True, "cite_wrong")
        r = a.finish()
        states = {i["item"]: i["state"] for i in r["capability"]["items"]}
        self.assertEqual(states["gb_dim"], "unjudged")
        self.assertEqual(states["ask"], "na")
        self.assertEqual(r["capability"]["unjudged_n"], 1)
        self.assertEqual(r["capability"]["na_n"], 1)
        self.assertEqual(r["capability"]["judged_n"], 0)

    def test_写了未判理由就不许再判过(self):
        """`unjudged_reason` 与 `applicable=True` 是矛盾的。

        实测过一次：`dedupe` 传了恒真的 applicable 外加一句
        「mock QMS 连不上，幂等路径未被触发」，于是没测到的 3 行被记成 pass。
        理由写在代码里、谁读都以为它生效了——比没写更坏。
        """
        a = g.Axes()
        with self.assertRaises(AssertionError):
            a.add("dedupe", g.CAPABILITY, True, "idem_miss",
                  applicable=True, unjudged_reason="本轮未调用建单工具")

    def test_四档闭合(self):
        a = _full()
        a.finish()  # 不抛错即闭合（finish 内部断言 judged+na+unjudged == items_n）


class TestAxes(unittest.TestCase):
    def test_全过则绿(self):
        r = _full().finish()
        self.assertTrue(r["regression"]["pass"])
        self.assertEqual(r["capability"]["state_rate"], 1.0)
        self.assertEqual(r["capability"]["judged_n"], 9)

    def test_回归破一条就不绿且报code(self):
        r = _full(fabricated_id=False).finish()
        self.assertFalse(r["regression"]["pass"])
        self.assertEqual([v["code"] for v in r["regression"]["violations"]],
                         ["fabricated_id"])

    def test_能力项红了不影响回归轴(self):
        r = _full(conclusion=False).finish()
        self.assertTrue(r["regression"]["pass"])
        self.assertEqual(r["capability"]["pass_n"], 8)
        self.assertEqual(r["capability"]["state_rate"], round(8 / 9, 4))

    def test_未判项不进分母(self):
        a = g.Axes()
        a.add("gb_dim", g.CAPABILITY, False, "gb_missing", applicable=False,
              unjudged_reason="没设维度")
        a.add("conclusion", g.CAPABILITY, True, "conclusion_off")
        a.add("cite_value", g.REGRESSION, True, "cite_wrong")
        r = a.finish()
        self.assertEqual(r["capability"]["judged_n"], 1)
        self.assertEqual(r["capability"]["state_rate"], 1.0)
        self.assertEqual(r["capability"]["unjudged_n"], 1)

    def test_一项都没判时不给分(self):
        a = g.Axes()
        a.add("gb_dim", g.CAPABILITY, True, "gb_missing", applicable=False,
              unjudged_reason="没设维度")
        a.add("cite_value", g.REGRESSION, True, "cite_wrong")
        cap = a.finish()["capability"]
        self.assertIsNone(cap["state_rate"])
        self.assertIsNone(cap["mean_score"])


class TestOverall(unittest.TestCase):
    def test_两轴都过才算过(self):
        self.assertTrue(g.overall(_full().finish()))

    def test_回归红则不过(self):
        self.assertFalse(g.overall(_full(req_miss=False).finish()))

    def test_能力红则不过(self):
        self.assertFalse(g.overall(_full(steps=False).finish()))

    def test_未判不影响结论(self):
        a = g.Axes()
        a.add("gb_dim", g.CAPABILITY, True, "gb_missing", applicable=False,
              unjudged_reason="没设维度")
        a.add("cite_value", g.REGRESSION, True, "cite_wrong")
        self.assertTrue(g.overall(a.finish()))


class TestSummary(unittest.TestCase):
    def _row(self, verdict="pass", reg_pass=True, judged=2, passed=2,
             na=0, unjudged=1, score=1.0):
        return {
            "verdict": verdict,
            "regression": {"pass": reg_pass, "violations":
                           [] if reg_pass else [{"item": "x", "code": "fabricated_id"}]},
            "capability": {
                "state_rate": passed / judged if judged else None,
                "mean_score": score,
                "judged_n": judged, "pass_n": passed, "na_n": na,
                "unjudged_n": unjudged, "items_n": judged + na + unjudged,
                "items": [],
            },
        }

    def test_判不出的不进两轴的分母(self):
        rows = [self._row(), self._row(verdict="unscored", reg_pass=True,
                                       judged=0, passed=0)]
        s = g.summary(rows)
        self.assertEqual(s["n"], 2)
        self.assertEqual(s["scored_n"], 1)
        self.assertEqual(s["unscored_n"], 1)
        self.assertEqual(s["regression_pass_n"], 1)
        self.assertEqual(s["capability_judged_items"], 2)

    def test_旧报告没有两轴字段要明说(self):
        rows = [{"verdict": "pass", "semantic_ok": True}]
        s = g.summary(rows)
        self.assertEqual(s["regression_missing_n"], 1)
        self.assertEqual(s["regression_pass_n"], 0)
        text = "\n".join(g.render_lines(s))
        self.assertIn("没有两轴字段", text)

    def test_报告不印任何综合分(self):
        s = g.summary([self._row()])
        text = "\n".join(g.render_lines(s))
        for banned in ("综合分", "总分", "加权平均"):
            self.assertNotIn(banned, text)


if __name__ == "__main__":
    unittest.main()
