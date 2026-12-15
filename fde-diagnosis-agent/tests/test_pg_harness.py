# -*- coding: utf-8 -*-
"""夹具自己的测试：它要是坏了，后面三节的「红」就全是假的。

钉四件事：
1. 不带 schema 前缀的表真的落在临时 schema 里，没落进 `public`（search_path 生效）；
2. 两个夹具互不可见（同一个表名，各自的行走各自的）；
3. 退出即删（否则跑一次库里就多一堆 `t_*`）；
4. DSN 指错库要当场炸，没有库才跳过——这两件事不能混成一件。
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pgfix  # noqa: E402
from pgdsn import admin  # noqa: E402


class HarnessTest(unittest.TestCase):
    def test_unqualified_table_lands_in_fixture_schema(self):
        with pgfix.make_schema("hang") as fx:
            fx.execute("create table probe (x int)")
            fx.execute("insert into probe values (1)")
            self.assertEqual(fx.rows("select x from probe"), [(1,)])
            # 关键断言：public 里没有这张表。落错地方时判据读的是客户库，
            # 红绿就跟夹具无关了。
            self.assertIsNone(fx.one("select to_regclass('public.probe')")[0])
            self.assertEqual(
                fx.one("select table_schema from information_schema.tables "
                       "where table_name = 'probe'")[0], fx.schema)

    def test_two_fixtures_are_isolated(self):
        with pgfix.make_schema("iso_a") as a, pgfix.make_schema("iso_b") as b:
            a.execute("create table same_name (x int)")
            b.execute("create table same_name (x int)")
            a.execute("insert into same_name values (100)")
            self.assertEqual(a.rows("select x from same_name"), [(100,)])
            self.assertEqual(b.rows("select x from same_name"), [])

    def test_schema_dropped_after_block(self):
        with pgfix.make_schema("drop") as fx:
            schema = fx.schema
            fx.execute("create table will_vanish (x int)")
        # 用一条新连接查：夹具的句柄已经关了，拿它再连会把 schema 带回来（search_path 还指着它）。
        import psycopg
        with psycopg.connect(fx.base_dsn) as conn:
            left = conn.execute(
                "select count(*) from information_schema.schemata where schema_name = %s",
                (schema,)).fetchone()[0]
        self.assertEqual(left, 0)

    def test_wrong_database_is_config_error_not_skip(self):
        """指到客户库是配置错误：必须炸。跳过会让人以为「这台机器恰好没有测试库」。"""
        old = os.environ.get("FDE_TEST_PG_DSN")
        os.environ["FDE_TEST_PG_DSN"] = admin(db="fde_client")
        try:
            with self.assertRaises(RuntimeError) as ctx:
                with pgfix.make_schema("wrong"):
                    pass
            self.assertIn("fde_test", str(ctx.exception))
        finally:
            if old is None:
                os.environ.pop("FDE_TEST_PG_DSN", None)
            else:
                os.environ["FDE_TEST_PG_DSN"] = old

    def test_absent_database_skips(self):
        """库不存在 → 跳过（本机噪声）；CI 的 postgres job 会把跳过判红。"""
        from psycopg import conninfo

        old = os.environ.get("FDE_TEST_PG_DSN")
        os.environ["FDE_TEST_PG_DSN"] = conninfo.make_conninfo(
            admin(db=pgfix.DB_PREFIX), dbname="fde_test_absent_xyz")
        try:
            with self.assertRaises(unittest.SkipTest):
                with pgfix.make_schema("absent"):
                    pass
        finally:
            if old is None:
                os.environ.pop("FDE_TEST_PG_DSN", None)
            else:
                os.environ["FDE_TEST_PG_DSN"] = old


if __name__ == "__main__":
    unittest.main()
