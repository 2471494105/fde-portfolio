# -*- coding: utf-8 -*-
"""`check_schema.data_contract` 的反例：三条「这台机器上没有库就看不到」的结论。

为什么挑这一节（而不是原本打算的 `facts`）
-------------------------------------------
`facts` 是**有状态的验收**：它往 `facts.` 这个**限定名**的 schema 里写七步、再自己清理，
限定名不随 `search_path` 走（PostgreSQL 18 5.10.3：`search_path` 只决定**不带前缀**的名字
怎么解析）。要在测试里给它一套库，得建整个数据库 + 跑 `data/facts.sql`，那是另一件事。

`data_contract` 不一样：它只读（每条断言是一句 SELECT），表名不带前缀，认 `--dsn=` 与
`--only=`。于是同一套临时 schema 就能把它的三条结论钉住：

- 干净数据 → PASS（先证明夹具能绿，否则下面两条红不算数）；
- 一行空串设备号 → FAIL 且点名 B1（`NOT NULL` 拦不住空串，这是 B 类存在的理由）；
- **表不存在 ≠ 通过** → `B1(缺表)` 且退出码 1（「没跑」被算成「通过」是这一节最贵的假绿）。

第三条模仿的是 `run()` 里那段注释的原话：「没声明的缺表一律算失败：整条断言没跑 ≠
这条断言通过」。原来只写进 verbose 的「跳过 N 条」，退出码看不到它。

失效条件：判据将来改成写全限定名（`public.devices`）→ `search_path` 不再起作用，
本节三条会一起退 2（表不存在），那时要注入 schema 参数，而不是改这里。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema  # noqa: E402
import pgfix  # noqa: E402

# B1 只读这三列：「设备号不能是空字符串（NOT NULL 只拦 NULL，PK 也允许空串）」。
DDL = "create table devices (device_id text, line text, station text)"


def run(fx, *extra):
    return pgfix.call(check_schema.main_data_contract, f"--dsn={fx.dsn}", "--only=B1", *extra)


class DataContractTest(unittest.TestCase):

    def test_clean_row_passes(self):
        with pgfix.make_schema("dc") as fx:
            fx.execute(DDL)
            fx.execute("insert into devices values ('CX-101', '3号线', '1-3号工位')")
            code, out = run(fx)
            self.assertEqual(code, 0, out)
            self.assertIn("B1", out)
            self.assertIn("PASS", out)

    def test_blank_device_id_fails(self):
        # 空串不是 NULL：NOT NULL 与主键都不会拦它，所以这条只能由 B 类断言抓。
        with pgfix.make_schema("dc") as fx:
            fx.execute(DDL)
            fx.execute("insert into devices values ('   ', '3号线', '1-3号工位')")
            code, out = run(fx)
            self.assertEqual(code, 1, out)
            self.assertIn("B1", out)
            self.assertIn("FAIL", out)

    def test_missing_table_is_not_pass(self):
        # 只建一张不相干的表：schema 在、`devices` 不在。
        with pgfix.make_schema("dc") as fx:
            fx.execute("create table defect_logs (id int)")
            code, out = run(fx)
            self.assertEqual(code, 1, out)
            self.assertIn("B1(缺表)", out)


if __name__ == "__main__":
    unittest.main()
