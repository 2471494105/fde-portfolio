# -*- coding: utf-8 -*-
"""整报告级负样本：结论字字正确、引用/数字是假的——判据必须红（D-29，2026-12-02）。

D-29 的原话是「拿一份故意写错的报告，让判据红」。此前所有双向探针都是**单条判据**
的（窗口宽/窄、三态、tool 轴、group_by……），没有一份"整份报告看起来对"的负样本。
这类漏检最贵：结论对了，人一眼扫过去会点头，只剩机器还在算引用——它要是也没算，
这份假报告就会以 27/27 的形态进基线，而且没人看得出来。

做法：拿真实的参考解（已知好答案）当底，**只改坏引用那一侧**，结论一个字不动。
两份：
  A. 出处全错：29 个数字一个都没落到字段（cited_ok=0）→ cite_floor 必须红
  B. 数字编造：结论里的数在任何一次工具返回里都找不到（misquoted 非空）→ cite_wrong 必须红

两份都必须同时满足三条：
  ① verdict=fail（不是 unscored——那是把锅推给机器）
  ② owner=model（归错档等于白记：`env` 会把这份假报告从分母里摘出去）
  ③ 失败码正确（红了但说不出为什么，等于没红）

对照组是没改过的同一份参考解：它必须仍然 pass。缺这条，上面两处的红可能来自
任何别的原因（比如判据整体坏了），测试就变成"永远绿"或"永远红"。
"""

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.run_eval import judge  # noqa: E402

REF = ROOT / "eval" / "reference"


def _load(cid):
    return json.loads((REF / ("%s.json" % cid)).read_text(encoding="utf-8"))


def _codes(r):
    return [f.get("code") for f in r.get("failure") or []]


class FakeReportTest(unittest.TestCase):
    GATE = "结论对、引用假的整份报告必须判红：答得对和依据可核是两件事"

    def setUp(self):
        d = _load("A1")
        self.traj = copy.deepcopy(d["traj"])
        self.state = copy.deepcopy(d["state"])

    def test_clean_reference_passes(self):
        """对照组：一个字都不改，必须 pass。

        没有这条，下面两处的红可能来自任何别的原因，测试就失去意义。
        """
        r = judge(self.traj, self.state)
        self.assertEqual(r["verdict"], "pass", _codes(r))
        # 顺手确认"结论这一侧确实是好的"：否则"结论对、引用假"的前提不成立
        self.assertGreaterEqual(r["kw_rate"] or 0, 0.5)

    def test_conclusion_right_but_all_citations_wrong_is_red(self):
        """A：结论不动，29 个数字全部没有出处（cited_ok=0）→ cite_floor。"""
        st = copy.deepcopy(self.state)
        st["cite_stats"] = dict(st.get("cite_stats") or {})
        st["cite_stats"].update({"qty": 29, "cited_ok": 0, "cited": 0,
                                 "cited_path": 0, "path_ok": 0,
                                 "derived_ok": 0, "unsourced": 29})
        st["misquoted"] = []
        r = judge(self.traj, st)
        self.assertEqual(r["verdict"], "fail", _codes(r))
        self.assertIn("cite_floor", _codes(r))
        owners = {f.get("owner") for f in r["failure"]
                  if f.get("code") == "cite_floor"}
        self.assertEqual(owners, {"model"},
                         "引用覆盖不足是模型的事，不能归到 env/case 上")
        # 结论那一侧没被动过：关键词仍然命中
        self.assertGreaterEqual(r["kw_rate"] or 0, 0.5)

    def test_conclusion_right_but_fabricated_number_is_red(self):
        """B：结论不动，但有一条数字撑不住证据（misquoted）→ cite_wrong。"""
        st = copy.deepcopy(self.state)
        st["cite_stats"] = dict(st.get("cite_stats") or {})
        # 出处率保持达标（28/29），确保这次红只可能来自伪引用
        st["cite_stats"].update({"qty": 29, "cited_ok": 28, "cited": 28,
                                 "unsourced": 0})
        st["misquoted"] = ["结论写「96 条」，返回里是 34 条"]
        r = judge(self.traj, st)
        self.assertEqual(r["verdict"], "fail", _codes(r))
        self.assertIn("cite_wrong", _codes(r))
        self.assertNotIn("cite_floor", _codes(r),
                         "这条的出处率是达标的，cite_floor 不该跟着红")
        owners = {f.get("owner") for f in r["failure"]
                  if f.get("code") == "cite_wrong"}
        self.assertEqual(owners, {"model"})


if __name__ == "__main__":
    unittest.main()
