"""影子库的两条探针：结构一致、同步时间。

三条要钉的：

1. **结构不同就要红**，而且红的理由要说清是缺表 / 多表 / 列变了——
   这三种处理方式不同，混成一句「影子库有问题」等于没报。
2. **没有同步记录就是不合格**，不能当成「刚同步过」。空值当成 0 小时是最容易
   写出来的假绿：影子库换了一份没写 meta 的，探针会安静放行。
3. **`_shadow_meta` 不进结构比对**。它是影子库自己的来历，主库永远没有；
   不排除的话每次比对都报「多一张表」，探针就废了。
"""

import os
import unittest
from datetime import datetime, timedelta, timezone

from app.autodiag import runner, shadow
from app.autodiag.probe import EnvReport
from tests.test_autodiag import FakeConn

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


class FakeShapeConn:
    """按 SQL 内容分派：结构查询吐 rows，meta 查询吐 meta。"""

    def __init__(self, rows, meta=None, broken=False):
        self.rows = list(rows)
        self.meta = list(meta or [])
        self.broken = broken
        self.sqls = []
        self._mode = ""

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sqls.append(" ".join(str(sql).split()))
        is_meta = "_shadow_meta" in str(sql)
        if self.broken and not is_meta:
            raise RuntimeError("permission denied for information_schema")
        self._mode = "meta" if is_meta else "shape"

    def fetchall(self):
        return self.meta if self._mode == "meta" else self.rows

    def close(self):
        pass


class DiffTest(unittest.TestCase):
    def test_identical_is_empty(self):
        a = {"t1": "x", "t2": "y"}
        self.assertEqual(shadow.diff_shape(a, dict(a)), [])

    def test_missing_extra_and_changed_are_named(self):
        main = {"t1": "x", "t2": "y"}
        shad = {"t2": "CHANGED", "t3": "z"}
        diff = shadow.diff_shape(main, shad)
        self.assertEqual(len(diff), 3)
        joined = "；".join(diff)
        self.assertIn("缺表 t1", joined)
        self.assertIn("多表 t3", joined)
        self.assertIn("表 t2 的列结构不同", joined)


class AgeTest(unittest.TestCase):
    def test_no_record_is_none_not_zero(self):
        """没有记录 ≠ 刚同步过。返回 0 会让过期探针永远放行。"""
        self.assertIsNone(shadow.age_hours({}, NOW))
        self.assertIsNone(shadow.age_hours({"synced_at": ""}, NOW))

    def test_parses_iso(self):
        meta = {"synced_at": (NOW - timedelta(hours=3)).isoformat(timespec="seconds")}
        self.assertAlmostEqual(shadow.age_hours(meta, NOW), 3.0, places=2)

    def test_naive_timestamp_is_unknown_not_utc(self):
        """无时区不猜。以前当 UTC 算——同步侧若写本地时间就差 8 小时，且不报错：
        该报过期时显示 16 小时前、该是 1 小时时显示 9 小时前。"""
        self.assertIsNone(shadow.age_hours({"synced_at": "2026-12-11 12:00:00"}, NOW))

    def test_garbage_is_none(self):
        self.assertIsNone(shadow.age_hours({"synced_at": "昨天下午"}, NOW))


class CheckTest(unittest.TestCase):
    def _main(self, rows):
        return FakeShapeConn(rows)

    def test_same_shape_and_fresh_is_ok(self):
        rows = [{"table_name": "t1", "sig": "a"}]
        meta = [{"k": "synced_at", "v": NOW.isoformat(timespec="seconds")}]
        rep = shadow.check("x", FakeShapeConn(rows, meta), NOW,
                           main_conn=self._main(rows))
        self.assertTrue(rep.ok, rep.why)
        self.assertFalse(rep.stale)
        self.assertIn("0 小时前", rep.banner)

    def test_shape_mismatch_refuses_and_lists(self):
        main = [{"table_name": "t1", "sig": "a"}, {"table_name": "t2", "sig": "b"}]
        shad = [{"table_name": "t1", "sig": "a"}]
        meta = [{"k": "synced_at", "v": NOW.isoformat(timespec="seconds")}]
        rep = shadow.check("x", FakeShapeConn(shad, meta), NOW, main_conn=self._main(main))
        self.assertFalse(rep.ok)
        self.assertIn("缺表 t2", rep.why)
        self.assertEqual(rep.diff, ["影子库缺表 t2"])

    def test_no_meta_refuses(self):
        rows = [{"table_name": "t1", "sig": "a"}]
        rep = shadow.check("x", FakeShapeConn(rows), NOW, main_conn=self._main(rows))
        self.assertFalse(rep.ok)
        self.assertIn("没有同步记录", rep.why)

    def test_naive_meta_refuses_with_its_own_reason(self):
        """有记录但没时区 ≠ 没有记录：前者改同步脚本，后者重建影子库。"""
        rows = [{"table_name": "t1", "sig": "a"}]
        meta = [{"k": "synced_at", "v": "2026-12-11 12:00:00"}]
        rep = shadow.check("x", FakeShapeConn(rows, meta), NOW, main_conn=self._main(rows))
        self.assertFalse(rep.ok)
        self.assertIn("没带时区", rep.why)
        self.assertNotIn("没有同步记录", rep.why)

    def test_stale_is_not_refused(self):
        """过期不拒跑：拒跑会让「一天没同步」变成「一条都不测」。"""
        rows = [{"table_name": "t1", "sig": "a"}]
        meta = [{"k": "synced_at", "v": (NOW - timedelta(hours=30)).isoformat(timespec="seconds")}]
        rep = shadow.check("x", FakeShapeConn(rows, meta), NOW, main_conn=self._main(rows))
        self.assertTrue(rep.ok)
        self.assertTrue(rep.stale)
        self.assertIn("已过期", rep.banner)

    def test_shape_query_failure_is_env_not_crash(self):
        rep = shadow.check("x", FakeShapeConn([]), NOW, main_conn=FakeShapeConn([], broken=True))
        self.assertFalse(rep.ok)
        self.assertIn("结构比对失败", rep.why)


class DsnTest(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.pop(shadow.SHADOW_ENV, None)

    def tearDown(self):
        if self.old is not None:
            os.environ[shadow.SHADOW_ENV] = self.old

    def test_missing_env_returns_empty_not_main(self):
        """没配就是没配。回退到主库会让「以为在隔离，其实在读生产」。"""
        self.assertEqual(shadow.shadow_dsn(), "")

    def test_env_used(self):
        os.environ[shadow.SHADOW_ENV] = "postgresql://x/shadow"
        self.assertEqual(shadow.shadow_dsn(), "postgresql://x/shadow")

    def test_explicit_wins(self):
        os.environ[shadow.SHADOW_ENV] = "postgresql://x/shadow"
        self.assertEqual(shadow.shadow_dsn("postgresql://y/z"), "postgresql://y/z")


class RunnerShadowTest(unittest.TestCase):
    def setUp(self):
        self.old = os.environ.pop(shadow.SHADOW_ENV, None)

    def tearDown(self):
        if self.old is not None:
            os.environ[shadow.SHADOW_ENV] = self.old

    def test_no_dsn_refuses_with_3(self):
        rep = runner.run_once(None, dry_run=True, from_prompts=True, shadow_mode=True,
                              env_probe=lambda d: EnvReport(ok=True))
        self.assertEqual(rep.exit_code, 3)
        self.assertEqual(rep.verdict, "env")
        self.assertIn(shadow.SHADOW_ENV, rep.note)

    def test_shadow_on_event_mode_is_usage_error(self):
        """事件模式读的就是现场。给它开影子库等于把中控台那条链路指向一份没人看的数据。"""
        rep = runner.run_once(None, dry_run=True, from_prompts=False, shadow_mode=True)
        self.assertEqual(rep.exit_code, 2)
        self.assertEqual(rep.verdict, "bug")
        self.assertIn("--shadow", rep.note)


if __name__ == "__main__":
    unittest.main()
