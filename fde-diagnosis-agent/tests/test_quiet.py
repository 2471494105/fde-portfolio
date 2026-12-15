"""静默窗口：唯一会让消息**悄悄消失**的那块配置面。

`raise_alerts.parse_quiet` 的 docstring 自己写着「窗口写错了却看着跑通了是最坏的失败——
它把消息悄悄吞掉」。但 2026-12-11 查的时候，这两个函数一条测试都没有。

为什么值得单独一个文件：夜里发生的事靠 `delivery.deferred` + 下一轮的 `owed` 补推，
而"下一轮会不会补推"完全取决于 `in_quiet` 判对了没有。窗口判反（全天静默、或从不静默），
`owed` 就永远等不到那个"窗口外的下一轮"——事件建了、也留在投递箱，就是没人看见。
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TZ = timezone(timedelta(hours=8))


def _ra():
    spec = importlib.util.spec_from_file_location(
        "raise_alerts_quiet", ROOT / "scripts" / "raise_alerts.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _at(h, m):
    return datetime(2026, 12, 11, h, m, tzinfo=TZ)


class QuietWindow(unittest.TestCase):
    def setUp(self):
        self.ra = _ra()

    def test_cross_midnight_window(self):
        """`.env` 里实际用的就是这条：22:00-08:00。"""
        w = self.ra.parse_quiet("22:00-08:00")
        self.assertTrue(self.ra.in_quiet(_at(22, 0), w), "左端含")
        self.assertTrue(self.ra.in_quiet(_at(23, 0), w))
        self.assertTrue(self.ra.in_quiet(_at(3, 30), w))
        self.assertTrue(self.ra.in_quiet(_at(7, 59), w))
        self.assertFalse(self.ra.in_quiet(_at(8, 0), w), "右端不含：半开区间")
        self.assertFalse(self.ra.in_quiet(_at(12, 0), w))
        self.assertFalse(self.ra.in_quiet(_at(21, 59), w))

    def test_same_day_window(self):
        w = self.ra.parse_quiet("12:00-13:00")
        self.assertFalse(self.ra.in_quiet(_at(11, 59), w))
        self.assertTrue(self.ra.in_quiet(_at(12, 0), w))
        self.assertTrue(self.ra.in_quiet(_at(12, 59), w))
        self.assertFalse(self.ra.in_quiet(_at(13, 0), w))
        self.assertFalse(self.ra.in_quiet(_at(23, 0), w), "同日窗口不许蔓延到夜里")

    def test_empty_spec_means_always_deliver(self):
        self.assertIsNone(self.ra.parse_quiet(""))
        self.assertIsNone(self.ra.parse_quiet("   "))
        self.assertFalse(self.ra.in_quiet(_at(3, 0), ""))

    def test_zero_length_window_is_not_all_day(self):
        """`10:00-10:00` 如果被当成「全天静默」，那是最安静的坏法：一条都不推，还不报错。"""
        w = self.ra.parse_quiet("10:00-10:00")
        for h in (0, 10, 12, 23):
            self.assertFalse(self.ra.in_quiet(_at(h, 0), w), f"{h}:00 不该被静默")

    def test_bad_specs_are_rejected_loudly(self):
        """宁可启动就崩，也不要吞消息。**崩了有 `alert_sweep` 的 error 行兜着。**"""
        for bad in ("22:00~08:00", "22:00", "2200-0800", "8:00-09:00",
                    "22.00-08.00", "25:00-08:00", "22:60-08:00"):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    self.ra.parse_quiet(bad)

    def test_whitespace_is_tolerated(self):
        """`.env` 里手写空格很常见，这个不该拒绝。"""
        self.assertEqual(self.ra.parse_quiet(" 22:00 - 08:00 "),
                         self.ra.parse_quiet("22:00-08:00"))


if __name__ == "__main__":
    unittest.main()
