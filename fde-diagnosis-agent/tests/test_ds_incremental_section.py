# -*- coding: utf-8 -*-
"""`ds_incremental`（增量水位）这一节的接线与反例。

这一节过去「绿得没有内容」
--------------------------
它的出口只看四件事：主表有没有重复 id、隔离区探针、时间轴登记、时间轴探针。
可它自己打印的十三个数——[2] 该 0 条、[6] 该补 2 条、[8] 该漏 1 条、[9] 该补回 1 条——
**没有一条参与判定**。把重叠窗口改成 0，[9] 补不回那条，屏幕照样是绿的。
2026-12-13 补了 `inc_problems()`：十三步各自在证明什么，现在进判定。

六条边界
--------
① 干净夹具整轮退 0（先证明能绿）。
② 水位丢了主键那一段（`mark_pk=None`）→ 同一秒的多条被整体漏掉 → [6] 该补 2 条补不到。
③ 重叠窗口被改成 0 → [9] 补不回那条补录单。**这一条就是过去绿着的那个洞。**
④ 隔离区探针的输入坏了（探针行改成非未来时间）→ 隔离区不涨，data_health 那条判据没有活的输入。
⑤ 时间轴登记与表结构对不上（登记成入库时钟）→ 口径变成一句空话。
⑥ 时间轴探针不成立（读错钟）→ 业务时间早于水位的行被灌进主表，K-3 的静默丢。

夹具只建两张表：落地表 `stg_defect_logs` 与水位/隔离区（`watermark.sql`）。
这一节不碰工单，也不写事实层，所以不需要整库，也不需要 `schema.sql`。
"""

import contextlib
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_sync as cs  # noqa: E402
import pgfix  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"


@contextlib.contextmanager
def _fixture(hint="dsinc"):
    with pgfix.make_schema(hint) as fx:
        pgfix.apply_sql(fx, DATA / "sandbox" / "staging.sql",
                        DATA / "sandbox" / "watermark.sql")
        yield fx


def _run(fx):
    return pgfix.call(cs.inc_main, f"--dsn={fx.dsn}")


class IncrementalSection(unittest.TestCase):

    def test_clean_fixture_is_green(self):
        """① 先证明能绿。"""
        with _fixture() as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-2500:])
        self.assertIn("十三步的不变量全过", out)
        self.assertIn("总行数 15 / 不同 id 15，无重复", out)
        # 这一节的核心承诺：不带窗口漏、带窗口补回。两个数都得在屏幕上。
        self.assertIn("[8] 同时间戳 + 更小主键（不带窗口，预期漏 1）", out)
        self.assertIn("[9] 开 1 天重叠窗口重跑（应补上那 1 条）", out)

    def test_watermark_without_pk_breaks_the_boundary_story(self):
        """② 复合水位退化成只有时间戳：边界那两步反过来（[8] 不漏了、[9] 也就不补）。

        实测发现它先坏在 [8]/[9] 而不是 [6]：水位没有主键段之后，
        「同一秒 + 更小主键」的那条反而被判成新的（因为只比时间戳、`>` 放宽了），
        于是**残留边界当场消失**——跑起来像变好了，实际上这一节要证的边界没人证了。
        这正是判据必须看数字的原因：只看「有没有重复 id」，这个退化完全看不见。
        """
        real = cs.put_mark

        def put_ts_only(conn, mark, seen):
            return real(conn, (mark[0], None), seen)

        with _fixture() as fx, mock.patch.object(cs, "put_mark", put_ts_only):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2500:])
        self.assertIn("[8] 不带窗口时那条更小主键的补录单被装进来了", out)

    def test_overlap_window_off_misses_late_small_pk(self):
        """③ 窗口被改成 0：[9] 补不回那条补录单。过去这一步是假的。"""
        with _fixture() as fx, mock.patch.object(cs, "OVERLAP_WINDOW", timedelta(0)):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2500:])
        self.assertIn("[9] 开重叠窗口该补回 1 条", out)

    def test_quarantine_probe_with_valid_time_stops_proving(self):
        """④ 探针行不再是未来时间：它进主表、隔离区不涨，判据失去活的输入。"""
        stale = dict(cs.QUARANTINE_PROBE, ts="2026-11-09 08:00:00")
        with _fixture() as fx, mock.patch.dict(cs.__dict__, {"QUARANTINE_PROBE": stale}):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2500:])
        self.assertIn("[11] 隔离区上涨探针不成立", out)

    def test_registry_pointing_at_ingest_clock_is_red(self):
        """⑤ 登记把水位记成入库时钟：口径变成一句空话，机器该接住。"""
        bad_axis = dict(cs.AXIS, local_watermark_field="_loaded_at")
        with _fixture() as fx, mock.patch.dict(cs.__dict__, {"AXIS": bad_axis}):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-2500:])
        self.assertIn("[12] 时间轴三字段的登记与表结构对不上", out)


if __name__ == "__main__":
    unittest.main()
