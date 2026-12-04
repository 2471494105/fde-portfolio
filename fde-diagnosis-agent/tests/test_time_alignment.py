"""time_alignment 的纯函数：四态判定与登记表自检。

这些测试不连库——判据的「结论形状」必须先在没有数据的情况下成立，
连库那部分由全量跑和 prove_gates 覆盖。
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from scripts import check_schema


LO = datetime(2026, 11, 18, tzinfo=timezone.utc)
HI = datetime(2026, 12, 1, tzinfo=timezone.utc)


class JudgeTimeAlignment(unittest.TestCase):
    def _one(self, total, hit, **kw):
        rows = check_schema.judge_time_alignment(
            (LO, HI), [{"id": "x", "total": total, "in_window": hit, **kw}])
        return rows[0]

    def test_all_rows_inside_is_aligned(self):
        self.assertEqual(self._one(100, 100)["state"], "aligned")

    def test_some_rows_inside_is_partial_not_red(self):
        r = self._one(28, 3)
        self.assertEqual(r["state"], "partial")
        self.assertAlmostEqual(r["ratio"], 3 / 28, places=4)

    def test_no_row_inside_is_disjoint(self):
        self.assertEqual(self._one(302, 0)["state"], "disjoint")

    def test_empty_table_is_unmeasured_not_aligned(self):
        # 空表是「没有事实」，不是「全部对齐」。把它当绿是最容易犯的错。
        self.assertEqual(self._one(0, 0)["state"], "unmeasured")

    def test_unreadable_table_is_unmeasured_not_aligned(self):
        self.assertEqual(self._one(None, None)["state"], "unmeasured")

    def test_window_is_echoed(self):
        r = self._one(10, 10)
        self.assertEqual(r["window"], [LO.isoformat(), HI.isoformat()])

    def test_one_stray_future_row_does_not_flip_a_table(self):
        # 302 行里 1 行在 2027（脏值），其余 301 在 4 月：仍是 disjoint，
        # 因为判的是「行是否落在窗口内」，不是「min/max 是否相交」。
        self.assertEqual(self._one(302, 0)["state"], "disjoint")


class RegistrySelfCheck(unittest.TestCase):
    def test_missing_reference_fields(self):
        problems = check_schema.check_time_registry({"reference": {}, "tables": []})
        self.assertTrue(any("reference 缺" in p for p in problems))

    def test_excluded_without_why_is_a_problem(self):
        # 显式排除必须带理由；空 why 就是悄悄不查。
        problems = check_schema.check_time_registry({
            "reference": {"dsn": "fde_rag", "table": "t", "time_column": "ts", "why": "x"},
            "tables": [],
            "excluded": [{"table": "fde_client.foo"}],
        })
        self.assertTrue(any("没写 why" in p for p in problems))

    def test_unknown_dsn_is_rejected(self):
        problems = check_schema.check_time_registry({
            "reference": {"dsn": "nope", "table": "t", "time_column": "ts", "why": "x"},
            "tables": [],
        })
        self.assertTrue(any("不在已知库" in p for p in problems))

    def test_repo_registry_loads_and_self_checks(self):
        reg = check_schema.load_time_alignment()
        self.assertEqual(check_schema.check_time_registry(reg), [])
        self.assertTrue(reg["reference"]["why"])
        self.assertTrue(all(e.get("why") for e in reg["excluded"]))


class IdentifierGuard(unittest.TestCase):
    def test_rejects_injection_shaped_names(self):
        for bad in ("devices; drop table x", "devices--", "dev ices", ""):
            with self.assertRaises(ValueError):
                check_schema._ident(bad, "table")

    def test_accepts_schema_qualified(self):
        self.assertEqual(check_schema._ident("public.devices", "table"), "public.devices")


if __name__ == "__main__":
    unittest.main()
