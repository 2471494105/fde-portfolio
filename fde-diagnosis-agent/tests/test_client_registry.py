"""客户库覆盖闸的负样本：库里有、没人认领的表必须叫，登记与真库不符也必须叫。

每条规则一个反例（必须红）+ 一个正例（必须绿），外加两条守真文件：
仓库里现存的 16 张表必须都有人认领，且豁免的每条理由不能是空的。
"""

from __future__ import annotations

import datetime as dt
import unittest

from scripts.check_client_registry import (
    coverage_problems,
    drift_problems,
    load_exempt,
    load_registry,
    observe_tables,
)

TODAY = dt.date(2026, 12, 13)


def _reg(table="t", cols=None, keys=None):
    return {
        "table": table,
        "key_columns": keys or ["id"],
        "columns": cols or [
            {"name": "id", "type": "bigint", "required": True},
            {"name": "v", "type": "text", "required": False},
        ],
    }


def _obs(cols=None):
    return {c["name"]: c for c in (cols or [
        {"name": "id", "type": "bigint", "required": True},
        {"name": "v", "type": "text", "required": False},
    ])}


def _ex(**over):
    base = {"why": "我方治理表", "owner": "数据面", "review_by": "2027-03-31"}
    base.update(over)
    return {"entries": {"t": base}}


class Coverage(unittest.TestCase):
    def test_unclaimed_table_is_red(self):
        red, notes = coverage_problems(["t"], {}, {"entries": {}}, TODAY)
        self.assertEqual(notes, [])
        self.assertIn("既没登记也没豁免", red[0])

    def test_registered_table_is_clean(self):
        self.assertEqual(coverage_problems(["t"], {"t": _reg()}, {"entries": {}}, TODAY), ([], []))

    def test_exempt_with_reason_is_clean(self):
        self.assertEqual(coverage_problems(["t"], {}, _ex(), TODAY), ([], []))

    def test_declared_twice_is_red(self):
        red, _ = coverage_problems(["t"], {"t": _reg()}, _ex(), TODAY)
        self.assertIn("两边都声明了", red[0])

    def test_exempt_without_why_is_red(self):
        red, _ = coverage_problems(["t"], {}, _ex(why="  "), TODAY)
        self.assertIn("缺 why", red[0])

    def test_exempt_without_owner_is_red(self):
        red, _ = coverage_problems(["t"], {}, _ex(owner=""), TODAY)
        self.assertIn("缺 owner", red[0])

    def test_exempt_without_review_by_is_red(self):
        red, _ = coverage_problems(["t"], {}, _ex(review_by=""), TODAY)
        self.assertIn("缺 review_by", red[0])

    def test_review_by_not_a_date_is_red(self):
        red, _ = coverage_problems(["t"], {}, _ex(review_by="明年"), TODAY)
        self.assertIn("review_by 不是日期", red[0])

    def test_overdue_review_is_a_note_not_red(self):
        """到期只说明时间过去了，不证明事实变坏了（同 DOC-184）。"""
        red, notes = coverage_problems(["t"], {}, _ex(review_by="2020-01-01"), TODAY)
        self.assertEqual(red, [])
        self.assertIn("复查日已过", notes[0])

    def test_exempt_for_absent_table_is_a_note(self):
        red, notes = coverage_problems([], {}, _ex(), TODAY)
        self.assertEqual(red, [])
        self.assertIn("已没有这张表", notes[0])


class Drift(unittest.TestCase):
    def test_registered_table_missing_in_db_is_red(self):
        red = drift_problems({"t": _reg()}, {})
        self.assertIn("库里没有这张表", red[0])

    def test_added_column_is_red(self):
        obs = _obs() | {"extra": {"name": "extra", "type": "text", "required": False}}
        red = drift_problems({"t": _reg()}, {"t": obs})
        self.assertIn("新增列 ['extra']", red[0])

    def test_type_change_is_red(self):
        obs = _obs([{"name": "id", "type": "text", "required": True},
                    {"name": "v", "type": "text", "required": False}])
        red = drift_problems({"t": _reg()}, {"t": obs})
        self.assertIn("改类型", red[0])

    def test_required_change_is_red(self):
        obs = _obs([{"name": "id", "type": "bigint", "required": False},
                    {"name": "v", "type": "text", "required": False}])
        red = drift_problems({"t": _reg()}, {"t": obs})
        self.assertIn("改必填", red[0])

    def test_clean_registry_passes(self):
        self.assertEqual(drift_problems({"t": _reg()}, {"t": _obs()}), [])


class RealFiles(unittest.TestCase):
    """守真文件：仓库里现存的登记与豁免必须自洽，且每条豁免都写得出理由。"""

    def test_repo_registry_matches_database(self):
        tables, observed = observe_tables()
        registry = load_registry()
        red, _ = coverage_problems(tables, registry, load_exempt(), TODAY)
        self.assertEqual(red, [], f"客户库 {len(tables)} 张表里有没人认领的")
        self.assertEqual(drift_problems(registry, observed), [],
                         "登记的列与真库不一致（这条在 2026-12-13 首次运行时逮到 station_id/prod_line 两列）")

    def test_every_exempt_entry_explains_itself(self):
        ents = (load_exempt().get("entries") or {})
        self.assertGreaterEqual(len(ents), 1, "豁免表不该是空的：没有豁免就该删掉这个文件")
        for t, ent in ents.items():
            with self.subTest(t):
                self.assertTrue(str(ent.get("why") or "").strip())
                self.assertTrue(str(ent.get("owner") or "").strip())
                dt.date.fromisoformat(str(ent.get("review_by")))
