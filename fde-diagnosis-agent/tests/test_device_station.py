# -*- coding: utf-8 -*-
"""`check_schema.device_station` 判据的测试。

这一节最容易被写坏的地方不是「红不红」，而是**什么时候不该红**：
它的核心假设是「同一台设备只在一个工位」，而实测里一台相机横跨几个工位是业务建模。
所以判据里有个前提自检——过半设备横跨多工位就拒跑（exit 3），不出红绿。
这里把三条线各自钉一次：正常报红、空白不算「另一个工位」、以及前提破了要拒跑而不是狂报红。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_schema  # noqa: E402


def dev(*pairs):
    return [{"device_id": d, "station": s} for d, s in pairs]


def log(*pairs):
    return [{"device_id": d, "station": s} for d, s in pairs]


class JudgeTest(unittest.TestCase):
    def test_same_station_is_green(self):
        got = check_schema.judge_device_station(dev(("CX-1", "产线A-01")),
                                                log(("CX-1", "产线A-01"), ("CX-1", "产线A-01")))
        self.assertEqual(got["bad"], [])
        self.assertEqual(got["red_rows"], 0)
        self.assertFalse(got.get("precondition_broken", False))

    def test_station_outside_ledger_is_red(self):
        got = check_schema.judge_device_station(dev(("CX-1", "产线A-01")),
                                                log(("CX-1", "产线A-01"), ("CX-1", "产线A-02")))
        self.assertEqual(len(got["bad"]), 1)
        self.assertEqual(got["bad"][0]["device_id"], "CX-1")
        self.assertEqual(got["bad"][0]["others"], [("产线A-02", 1)])
        self.assertEqual(got["red_rows"], 1)
        self.assertEqual(got["red_ids"], ["CX-1"])

    def test_blank_station_is_not_another_station(self):
        """空串与 NULL 是「没写」，不是「在别处」。判成红等于让缺数据变成违规。"""
        got = check_schema.judge_device_station(dev(("CX-1", "产线A-01")),
                                                log(("CX-1", "产线A-01"), ("CX-1", ""), ("CX-1", None)))
        self.assertEqual(got["bad"], [])
        self.assertEqual(got["red_rows"], 0)

    def test_majority_multi_station_refuses(self):
        """过半被检查设备横跨两个工位 → 拒跑（exit 3），不出红绿。"""
        got = check_schema.judge_device_station(
            dev(("CX-1", "A-01"), ("CX-2", "A-02"), ("CX-3", "A-03"), ("CX-4", "A-04")),
            log(("CX-1", "A-01"), ("CX-1", "A-02"),
                ("CX-2", "A-02"), ("CX-2", "A-03"),
                ("CX-3", "A-03"), ("CX-4", "A-04")))
        self.assertTrue(got["precondition_broken"])
        self.assertEqual(got["bad"], [])
        self.assertEqual(got["red_rows"], 0)
        self.assertEqual(len(got["multi"]), 2)

    def test_small_sample_does_not_refuse(self):
        """少于 3 台时不套用「过半」：比例在小样本上没有意义，宁可报红给人看。"""
        got = check_schema.judge_device_station(
            dev(("CX-1", "A-01"), ("CX-2", "A-02")),
            log(("CX-1", "A-01"), ("CX-1", "A-02"), ("CX-2", "A-02"), ("CX-2", "A-03")))
        self.assertFalse(got.get("precondition_broken", False))
        self.assertEqual(got["red_ids"], ["CX-1", "CX-2"])

    def test_minority_multi_station_does_not_refuse(self):
        """少数横跨是例外，照样报红——拒跑的门只给「过半」。"""
        got = check_schema.judge_device_station(
            dev(("CX-1", "A-01"), ("CX-2", "A-02"), ("CX-3", "A-03"),
                ("CX-4", "A-04"), ("CX-5", "A-05")),
            log(("CX-1", "A-01"), ("CX-1", "A-02"), ("CX-2", "A-02"), ("CX-2", "A-03"),
                ("CX-3", "A-03"), ("CX-4", "A-04"), ("CX-5", "A-05")))
        self.assertFalse(got.get("precondition_broken", False))
        self.assertEqual(got["red_ids"], ["CX-1", "CX-2"])

    def test_one_sided_device_is_not_checked(self):
        """只在一边出现的设备证明不了任何一方的粒度，不参与前提自检。"""
        got = check_schema.judge_device_station(
            dev(("CX-1", "A-01"), ("CX-2", "A-02"), ("CX-3", "A-03")),
            log(("CX-1", "A-01"), ("CX-1", "A-02")))
        self.assertFalse(got.get("precondition_broken", False))
        self.assertEqual(got["checked"], 1)
        self.assertEqual(got["red_ids"], ["CX-1"])


if __name__ == "__main__":
    unittest.main()
