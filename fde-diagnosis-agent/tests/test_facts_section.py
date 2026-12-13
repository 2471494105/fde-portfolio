# -*- coding: utf-8 -*-
"""`check_schema` 的 facts 一节（L1 事实层）的接线反例与红样本。

为什么这一节比前几节贵一档
--------------------------
它写的是**全限定名**（`facts.device_fact`）而不是靠 `search_path` 解析的裸名，
而且**故意跨两个库**：事实在主库、要被清的是沙箱。所以临时 schema 不够用
（`facts` 是 `data/facts.sql` 里 `CREATE SCHEMA facts` 建的真 schema 名，
改不走 search_path），必须 `tests/pgfix.make_database()` 开一整个临时库。

四条边界，每条都对应一个真会犯的错
----------------------------------
① 干净夹具整轮退 0——先证明「这一节能绿」。没有这条，后面三条红说明不了任何事：
   一个永远红的判据，红在哪都一样。
② 同键两条当前值没被拒 → 红。唯一索引去掉之后，`uniqueness_probe` 必须报「装饰」。
③ 验收碰了生产租户 → 红。把 `reset_tenant` 换成「连生产租户一起清」，
   第 [8] 步的前后行数必须不等，并且红的那句点名「验收动到了生产租户」。
④ 版本链断了 → 红。把新行的 `supersedes` 抹掉（模拟「旧行关了、新行没指回」），
   判据必须报「版本链不成立」。

另加一条接线证：`--prod-dsn=` / `--sbx-dsn=` 必须真的传到两条连接上。
这一节原来一个 `--dsn` 都不认，只能对着这台机器上恰好有的 fde_rag / fde_sandbox 跑
——「只能在本机验」的判据，等于没有判据（DOC-187 五.27）。

硬杀进程会留下库
----------------
`make_database()` 的清理挂在退出栈上，正常失败也清；但进程被强杀（Windows 上 connect
无默认超时、卡住后被超时杀掉就是这种情况）时退出栈不跑，`fde_test_facts_<hex>` 会留下。
它不影响下一次跑（库名带随机后缀），但会一直占着。查：`select datname from pg_database
where datname like 'fde_test%'`；清：`drop database <name> with (force)`。
2026-12-13 清掉过一个 `fde_test_facts_4250f5f6`（表都建了、`device_fact` 0 行，
是种数据之前被杀的）。
"""

import contextlib
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema as cs  # noqa: E402
import pgfix  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"


class FactsSectionTest(unittest.TestCase):
    """整库夹具：每个用例自己建库、自己删。"""

    def _fixture(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)          # 用例失败也删库：脏库比慢更贵
        fixture = stack.enter_context(pgfix.make_database("facts"))
        pgfix.apply_sql(fixture,
                        DATA / "facts.sql",
                        DATA / "sandbox" / "staging.sql",
                        DATA / "sandbox" / "delete_sync.sql")
        # 主库那张 devices 是源端档案（source_coverage 读它）。夹具自己建，
        # 不借用这台机器上真库的那张——否则「一致」会变成「和它自己比」。
        fixture.execute(
            "create table devices (device_id text, line text, station text,"
            " camera_model text, lens_model text, light_model text,"
            " install_date date, maintenance_cycle_days int)")
        for d in cs.BASE:
            cols = ["device_id"] + [k for k in cs.FACT_KEYS if k in d]
            fixture.execute(
                f"insert into devices ({', '.join(cols)}) "
                f"values ({', '.join(['%s'] * len(cols))})",
                [d[c] for c in cols])
        return fixture

    @staticmethod
    def _argv(fx, *extra):
        return [f"--prod-dsn={fx.dsn}", f"--sbx-dsn={fx.dsn}", *extra]

    def _seeded(self, fx):
        """把生产租户种成「客户首导」：从 devices 来，不是从夹具 BASE 来。"""
        code, out = pgfix.call(cs.main_facts, *self._argv(fx, "--seed-prod",
                                                          "--seed-from=devices"))
        self.assertEqual(code, 0, out)
        return out

    # ① 绿基线：这一节真的能绿
    def test_clean_fixture_is_green(self):
        fx = self._fixture()
        self._seeded(fx)
        code, out = pgfix.call(cs.main_facts, *self._argv(fx))
        self.assertEqual(code, 0, out)
        # 绿的形状也要钉住，否则「退 0」可能来自一句提前 return
        self.assertIn("（device_fact_unique_current）", out)     # 唯一索引还拒绝
        self.assertIn("35 项比对，不符 0 项", out)
        self.assertIn("35 → 35 行（未动）", out)

    # ② 唯一索引没了 → 判据必须报「装饰」
    def test_missing_unique_index_is_red(self):
        fx = self._fixture()
        self._seeded(fx)
        fx.execute("DROP INDEX facts.device_fact_unique_current")
        # 入口会先 ensure_schema（`CREATE UNIQUE INDEX IF NOT EXISTS`）把索引建回来——
        # 那样测到的是「脚本会自愈」，不是「判据认得出装饰」。这里只测判据。
        real_ensure = cs.ensure_schema
        cs.ensure_schema = lambda prod: None
        try:
            code, out = pgfix.call(cs.main_facts, *self._argv(fx))
        finally:
            cs.ensure_schema = real_ensure
        self.assertEqual(code, 1, out)
        self.assertIn("同键第二条当前值没被唯一索引拒绝", out)
        self.assertIn("没拒绝 （—）", out)

    # ③ 验收碰了生产租户 → 前后行数不等，红
    def test_touching_prod_tenant_is_red(self):
        fx = self._fixture()
        self._seeded(fx)
        real = cs.reset_tenant

        def sloppy(prod, tenant):
            n, cross = real(prod, tenant)
            if tenant == cs.SELFTEST_TENANT:      # 缺陷的原形：顺手把生产租户也清了
                real(prod, cs.PROD_TENANT)
            return n, cross

        cs.reset_tenant = sloppy
        try:
            code, out = pgfix.call(cs.main_facts, *self._argv(fx))
        finally:
            cs.reset_tenant = real
        self.assertEqual(code, 1, out)
        self.assertIn("验收动到了生产租户", out)

    # ④ 新行没指回旧行 → 版本链不成立
    def test_broken_version_chain_is_red(self):
        fx = self._fixture()
        self._seeded(fx)
        real = cs.sync

        def no_backpointer(prod, sbx, tenant=cs.SELFTEST_TENANT, source=cs.SOURCE,
                           change_kind=None):
            plan = real(prod, sbx, tenant=tenant, source=source, change_kind=change_kind)
            prod.execute(
                "UPDATE facts.device_fact SET supersedes = NULL "
                "WHERE tenant = %s AND supersedes IS NOT NULL", (tenant,))
            prod.commit()
            return plan

        cs.sync = no_backpointer
        try:
            code, out = pgfix.call(cs.main_facts, *self._argv(fx))
        finally:
            cs.sync = real
        self.assertEqual(code, 1, out)
        self.assertIn("版本链不成立", out)

    # ⑤ 接线：两个 DSN 必须分别传到两条连接上（锁传参，不锁行为）
    def test_scope_flags_reach_both_connections(self):
        fx = self._fixture()
        seen = []
        real_connect = cs.psycopg.connect

        def spy(dsn, **kw):
            seen.append(dsn)
            return real_connect(dsn, **kw)

        cs.psycopg.connect = spy
        try:
            pgfix.call(cs.main_facts, *self._argv(fx))
        finally:
            cs.psycopg.connect = real_connect
        self.assertEqual(seen[:2], [fx.dsn, fx.dsn],
                         "prod / sbx 两条连接没跟着 --prod-dsn / --sbx-dsn 走")


if __name__ == "__main__":
    unittest.main()
