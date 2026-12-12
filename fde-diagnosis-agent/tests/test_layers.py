# -*- coding: utf-8 -*-
"""两层一致性（D-78）的纯判定单测。

为什么这些判定要单独测：它们是"这次跑出来的数字有没有意义"的前置条件，
不是评测结论。判定写宽了 → 分叉照样放过去，15 条假红重现；
写窄了 → 每轮都拒跑，最后被人为绕过（"这条闸天天红，跳过吧"）。
两端都用反例钉住，中间那条正例用真形状钉住。
"""

import datetime
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import layers  # noqa: E402


class LayerDiffTest(unittest.TestCase):

    def _dev(self, **kw):
        d = {"line": "A线", "station": "1号工位", "maintenance_cycle_days": 30}
        d.update(kw)
        return d

    def _fact(self, **kw):
        f = {"line": "A线", "station": "1号工位", "maintenance_cycle_days": "30"}
        f.update(kw)
        return f

    def test_aligned_pair_is_clean(self):
        # 数值 30 与 "30" 是同一格（jsonb int vs 文本列），不能判分叉：
        # 判了的话每次真跑都会假红一次，而假红会被当成"闸坏了"。
        got = layers.layer_diff({"CX-101": self._dev()}, {"CX-101": self._fact()})
        self.assertEqual(got, [])
        self.assertTrue(layers.aligned({"CX-101": self._dev()},
                                       {"CX-101": self._fact()}))

    def test_mismatch_names_device_key_and_both_values(self):
        # 只说"不一致"的告警等于没写：值班的人还得自己再查一遍库。
        got = layers.layer_diff({"CX-101": self._dev(line="3号线")},
                               {"CX-101": self._fact()})
        self.assertEqual(len(got), 1)
        self.assertIn("CX-101.line", got[0])
        self.assertIn("3号线", got[0])
        self.assertIn("A线", got[0])

    def test_missing_fact_key_is_reported(self):
        got = layers.layer_diff({"CX-101": self._dev()},
                               {"CX-101": {"line": "A线", "station": "1号工位"}})
        self.assertEqual(len(got), 1)
        self.assertIn("maintenance_cycle_days", got[0])
        self.assertIn("事实层缺", got[0])

    def test_archive_missing_key_is_not_a_diff(self):
        # 档案面允许缺列（`devices` 是可选的消费面）。缺了就没有可比的两侧，
        # 报成"分叉"会让一个从不登记的字段把闸天天弄红。
        got = layers.layer_diff({"CX-101": {"line": "A线"}},
                               {"CX-101": self._fact()})
        self.assertEqual(got, [])

    def test_date_and_datetime_are_the_same_fact(self):
        got = layers.layer_diff(
            {"CX-101": self._dev(install_date=datetime.date(2023, 1, 5))},
            {"CX-101": self._fact(install_date="2023-01-05")})
        self.assertEqual(got, [])

    def test_none_is_empty_string(self):
        got = layers.layer_diff({"CX-101": self._dev(lens_model=None)},
                               {"CX-101": self._fact(lens_model="")})
        self.assertEqual(got, [])

    def test_real_incident_shape_is_caught(self):
        """2026-12-12 那轮的真形状：档案面种子值 vs 事实层对齐后的值。"""
        got = layers.layer_diff(
            {"CX-101": self._dev(line="3号线", station="1-3号工位",
                                 maintenance_cycle_days=90)},
            {"CX-101": self._fact(line="A线", station="1号工位",
                                  maintenance_cycle_days=30)})
        self.assertEqual(len(got), 3)
        shown = " ".join(got)
        for needle in ("3号线", "1-3号工位", "90", "A线", "1号工位", "30"):
            self.assertIn(needle, shown)


class AlignChainTest(unittest.TestCase):
    """复位链（D-78 的 B 方案）本身的形状：顺序与存在性。"""

    def test_chain_runs_archive_first_then_facts(self):
        # 顺序不能反：`sync_facts_from_stg` 有一条回读断言"消费面 devices 必须
        # 与中间层投影同值"，先 sync 后 align 会在 sync 那步就红。
        from eval import trials
        names = [p.name for _, p in trials.ALIGN_STEPS]
        self.assertEqual(names, ["align_client_mes.py", "sync_facts_from_stg.py"])
        for _, p in trials.ALIGN_STEPS:
            self.assertTrue(p.exists(), f"链路脚本不在盘上：{p}")

    def test_preflight_reports_layers_separately_from_coverage(self):
        # 分叉与缺口是两件事：缺口=补数据，分叉=起点错。合成一条会让人
        # 去补一堆其实已经有的行。
        sys.path.insert(0, str(ROOT / "scripts"))
        import preflight
        self.assertEqual(preflight.layers_problems([]), [])
        msg = preflight.layers_problems(["CX-101.line 档案面='3号线' 事实面='A线'"])[0]
        self.assertIn("两层分叉", msg)
        self.assertIn("align_client_mes.py", msg)

    def test_seed_does_not_write_facts(self):
        """前提条件：种子一个字都不写 `facts.*`。

        这条不改代码，是给"为什么不选 A 方案"留一个可执行的事实依据：
        只要种子不写事实层，复位就必须在种子之后现推一次对齐链；
        哪天真把 facts 写进种子，这条会红——那时该重新讨论选 A 还是 B，
        而不是默默让两条路并存。
        """
        sql = (ROOT / "data" / "seed" / "002_data.sql").read_text(encoding="utf-8")
        for kw in ("facts.", "device_fact"):
            self.assertNotIn(kw, sql, f"种子开始写 {kw} 了：D-78 的方案需要重新评估")


if __name__ == "__main__":
    unittest.main()
