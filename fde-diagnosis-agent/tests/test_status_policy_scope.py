# -*- coding: utf-8 -*-
"""`check_schema.status_policy` 的接线反例：一节的取数只能跟着 `--dsn` / `--table` 走。

这一节里 B 与 H 问的是两个问题，默认也落在两个库上（B 查本家库的 `work_orders` 词表，
H 查客户库的 `public.biz_work_order` 工单行）——那是设计，不是两本账。真正的缺陷是：
调用方给了 `--dsn` / `--table`，**H 却还走默认值**。于是「换库验一遍」那条命令里
B 看你指的库、H 看客户库，屏幕上看起来整节都验过了（2026-12-13 第八轮发现，
见 DOC-187 五.25 ⑤；规范见 `AGENTS.md` 第 17 条）。

三条：
① `load_wo_rows` 认参数（真库层面，造一行看它被读出来）；
② `main` 把 CLI 的两个参数原样传下去（用假函数截住调用——这条锁的是「传没传」，
   比 ① 更靠前：① 只能证明「给了就会读对」，不能证明「调用方给了」）；
③ 未登记状态必须红在 B 上，并点名那个状态。

注意与 `tests/test_status_policy.py` 的分工：那个文件测口径（词表、折法、拒跑）本身，
这个文件只测**观测面有没有跟着参数换**。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema  # noqa: E402
import pgfix  # noqa: E402

DDL = ("create table biz_work_order (wo_no text, state text,"
       " stage_id text, closed_at timestamptz)")


def table_of(fx):
    return f"{fx.schema}.biz_work_order"


class StatusPolicyScopeTest(unittest.TestCase):

    def test_row_loader_follows_dsn_and_table(self):
        # 缺陷的原形：这个函数谁传都不理会，永远读默认的客户库。
        with pgfix.make_schema("sp") as fx:
            fx.execute(DDL)
            fx.execute("insert into biz_work_order values ('WO-1', 'S1', 'ST1', null)")
            rows = check_schema.load_wo_rows(fx.dsn, table_of(fx))
            self.assertEqual([r["wo_no"] for r in rows], ["WO-1"])

    def test_main_passes_cli_scope_to_row_loader(self):
        seen = {}
        real = check_schema.load_wo_rows

        def spy(dsn=None, table=None):
            seen["dsn"], seen["table"] = dsn, table
            return []

        check_schema.load_wo_rows = spy
        try:
            with pgfix.make_schema("sp") as fx:
                fx.execute(DDL)
                pgfix.call(check_schema.main_status_policy,
                           f"--dsn={fx.dsn}", f"--table={table_of(fx)}", "--no-record")
                self.assertEqual(seen["dsn"], fx.dsn)
                self.assertEqual(seen["table"], table_of(fx))
        finally:
            check_schema.load_wo_rows = real

    def test_unregistered_state_fails(self):
        with pgfix.make_schema("sp") as fx:
            fx.execute(DDL)
            fx.execute("insert into biz_work_order values ('WO-1', 'BOGUS_XYZ', 'S1', null)")
            code, out = pgfix.call(check_schema.main_status_policy,
                                   f"--dsn={fx.dsn}", f"--table={table_of(fx)}", "--no-record")
            self.assertEqual(code, 1, out)
            self.assertIn("[fail   ] B_unregistered_db_states", out)
            self.assertIn("BOGUS_XYZ", out)


if __name__ == "__main__":
    unittest.main()
