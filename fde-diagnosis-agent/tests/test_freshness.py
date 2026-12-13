# -*- coding: utf-8 -*-
"""`check_schema.freshness` 判据的测试（纯函数 `judge_freshness`）。

这一节判两件事：数据是不是太久没更新、最新一条是不是落在未来。
两个都容易写成「一律报」，所以边界必须钉住：等于阈值不算陈旧（判据是 `>`，不是 `>=`）、
静态样本不判新鲜度（那是样本身份，不是坏数据）、没有时间列的静态维表不参与。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_schema  # noqa: E402


def row(table="t", time_col="ts", static=False, is_future=False, age=1.0, latest=None):
    return {"table": table, "time_col": time_col, "kind": "fact", "static": static,
            "rows": 10, "latest": latest or "2026-12-13 10:00:00",
            "age_hours": age, "is_future": is_future}


class JudgeTest(unittest.TestCase):
    def test_fresh_is_quiet(self):
        got = check_schema.judge_freshness([row(age=1.0), row("u", age=9.9)], max_age=10)
        self.assertEqual(got["stale"], [])
        self.assertEqual(got["future"], [])
        self.assertEqual(got["ids"], [])
        self.assertEqual(got["problems"], [])

    def test_stale_over_threshold_is_named(self):
        got = check_schema.judge_freshness([row("work_orders", age=11.0)], max_age=10)
        self.assertEqual(got["stale"], ["work_orders"])
        self.assertEqual(got["ids"], ["fresh_stale:work_orders"])
        self.assertEqual(len(got["problems"]), 1)
        self.assertIn("已 11.0 小时没有新数据", got["problems"][0])
        self.assertIn("阈值 10", got["problems"][0])

    def test_equal_to_threshold_is_not_stale(self):
        """阈值是 `>`，不是 `>=`：正好等于上限时还没越线，判红会让人把上限当成错。"""
        got = check_schema.judge_freshness([row(age=10)], max_age=10)
        self.assertEqual(got["stale"], [])

    def test_future_row_goes_to_future_bucket(self):
        """未来时间单独一桶：它会让增量水位跳到未来，和「太久没来」不是同一件事。"""
        got = check_schema.judge_freshness([row("stg_defects", is_future=True, age=-3)], max_age=10)
        self.assertEqual(got["future"], ["stg_defects"])
        self.assertEqual(got["stale"], [])
        self.assertEqual(got["ids"], ["fresh_future:stg_defects"])
        self.assertIn("未来", got["problems"][0])

    def test_static_table_is_skipped(self):
        """静态样本（字典表、种子）不判陈旧：它们本来就不该更新。"""
        got = check_schema.judge_freshness([row("dim_station", static=True, age=9999)], max_age=10)
        self.assertEqual(got["stale"], [])
        self.assertEqual(got["problems"], [])

    def test_table_without_time_column_is_skipped(self):
        got = check_schema.judge_freshness([row("dim_line", time_col=None, age=9999)], max_age=10)
        self.assertEqual(got["stale"], [])
        self.assertEqual(got["problems"], [])


if __name__ == "__main__":
    unittest.main()
