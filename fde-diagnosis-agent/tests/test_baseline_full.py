# -*- coding: utf-8 -*-
"""基线必须是跑全的那一份（F-18）。

这个项目没有部署也没有灰度，所以"金丝雀"落不到"部分流量"上。它的等价物是：
README 首页那些数字挂在哪份报告上，那份报告就必须是跑全的。否则"稳定率 26/27"
这类结论建立在一份只跑了几条的报告上，而读的人看不出来。

`run_eval.py` 把 scope 记对了（full / subset / capability），这里测的是**有没有东西
检查这份记录**。三条正向用例（subset / 少跑 / only 非空）各自对应一种"看起来像
全量、实际不是"的写法。
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
for p in (ROOT, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import check_baseline_full as gate  # noqa: E402


def doc(**meta_over):
    meta = {"scope": "full", "evaluated": 27, "cases_total": 27, "only": []}
    meta.update(meta_over)
    return {"meta": meta}


class 基线判据(unittest.TestCase):
    def test_跑全了是绿的(self):
        self.assertEqual(gate.check(doc(), "a.json"), [])

    def test_能力套也算全量(self):
        self.assertEqual(gate.check(doc(scope="capability"), "a.json"), [])

    def test_子集不许当基线(self):
        errs = gate.check(doc(scope="subset"), "a.json")
        self.assertTrue(any("subset" in e for e in errs), errs)

    def test_少跑一条也不许(self):
        errs = gate.check(doc(evaluated=26), "a.json")
        self.assertTrue(any("26/27" in e for e in errs), errs)

    def test_only非空不算全量(self):
        errs = gate.check(doc(only=["H1"]), "a.json")
        self.assertTrue(any("only" in e for e in errs), errs)

    def test_没有meta判不了(self):
        errs = gate.check({}, "a.json")
        self.assertTrue(errs)

    def test_缺scope判不了(self):
        d = doc()
        del d["meta"]["scope"]
        errs = gate.check(d, "a.json")
        self.assertTrue(any("scope" in e for e in errs), errs)

    def test_计数不是整数(self):
        errs = gate.check(doc(evaluated="27"), "a.json")
        self.assertTrue(any("不是整数" in e for e in errs), errs)

    def test_两种坏法同时报(self):
        errs = gate.check(doc(scope="subset", evaluated=3), "a.json")
        self.assertEqual(len(errs), 2, errs)


class 与真实仓库对账(unittest.TestCase):
    def test_不复刻点名口径(self):
        """口径只该有一处。

        `declared_baseline` 踩过三次坑（`_only` / `_cap` / k=3 三轮报告按字典序顶掉
        首页数字）。如果这里再抄一份正则，下次踩坑就是两个人各改一半——所以直接断言
        源码里是 import 来的，而不是自己解析文件名。
        """
        src = (SCRIPTS / "check_baseline_full.py").read_text(encoding="utf-8")
        self.assertIn("from check_readme_numbers import declared_baseline", src)
        self.assertNotIn("report_2[0-9]", src, "不许在本脚本里另写一份点名正则")

    def test_真实基线是跑全的(self):
        from check_readme_numbers import declared_baseline

        baseline = declared_baseline()
        if baseline is None:
            self.skipTest("README 没点名基线（稀疏检出）")
        report = json.loads(baseline.read_text(encoding="utf-8"))
        self.assertEqual(gate.check(report, baseline.name), [])


if __name__ == "__main__":
    unittest.main()
