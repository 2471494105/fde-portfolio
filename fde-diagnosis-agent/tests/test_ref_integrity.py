# -*- coding: utf-8 -*-
"""`check_schema.ref_integrity` 的反例：用造出来的三张表，证明它会红、也会绿。

这一节在 CI 里一直是「跑不成」——`data/ci/fde_client_min.sql` 起的库里没有
`biz_defect_record`，判据退 2。于是它在 `gate_states.json` 里登记的 `permanent`
（「样本设计如此」）只有本机观察支撑，没有一条能复跑的证。这里补上：

- 孤儿键 → 退 1，并且**点名**是哪一行（`defect_equip#R-1`），不是只说「红了」；
- 补齐父键 → 退 0；
- 两条登记为「不比对」的引用照旧打「跳过」——跳过不是绿，也不许消失。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema  # noqa: E402
import pgfix  # noqa: E402

DDL = (
    "create table md_device (equip_no text primary key)",
    "create table biz_defect_record (rec_id text primary key, equip_no text)",
    "create table biz_repair_order (ro_no text primary key, rec_id text,"
    " station_no text, prod_line text)",
)


def build(fx):
    for ddl in DDL:
        fx.execute(ddl)


class RefIntegrityTest(unittest.TestCase):
    def test_orphan_is_red_and_named(self):
        with pgfix.make_schema("ref") as fx:
            build(fx)
            fx.execute("insert into md_device values ('EQ-1')")
            fx.execute("insert into biz_defect_record values ('R-1', 'EQ-404')")
            code, out = pgfix.call(check_schema.main_ref_integrity,
                                   f"--dsn={fx.dsn}", "--no-record")
            self.assertEqual(code, 1, out)
            self.assertIn("defect_equip#R-1", out)
            self.assertIn("1 行指向不存在的键", out)

    def test_parent_present_is_green(self):
        with pgfix.make_schema("ref") as fx:
            build(fx)
            fx.execute("insert into md_device values ('EQ-1')")
            fx.execute("insert into biz_defect_record values ('R-1', 'EQ-1')")
            code, out = pgfix.call(check_schema.main_ref_integrity,
                                   f"--dsn={fx.dsn}", "--no-record")
            self.assertEqual(code, 0, out)
            self.assertIn("0 行指向不存在的键", out)

    def test_uncompared_pairs_stay_visible(self):
        """不比对的两条要一直打出来。静默不比对，等于把「两套叫法」洗成「没问题」。"""
        with pgfix.make_schema("ref") as fx:
            build(fx)
            fx.execute("insert into md_device values ('EQ-1')")
            code, out = pgfix.call(check_schema.main_ref_integrity,
                                   f"--dsn={fx.dsn}", "--no-record")
            self.assertEqual(code, 0, out)
            self.assertEqual(out.count("[跳过]"), 2, out)


if __name__ == "__main__":
    unittest.main()
