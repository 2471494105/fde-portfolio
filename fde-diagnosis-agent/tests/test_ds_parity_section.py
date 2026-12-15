# -*- coding: utf-8 -*-
"""`ds_parity`（两源逐字段对账）这一节的接线与反例。

这一节为什么一直没证
--------------------
它要**两个库同时在场**：`devices` 在 `fde_rag`，`md_device` 在 `fde_client`，
而 `par_main` 曾经连 argv 都不收（`section_ds_parity` 写的是 `return par_main()`）。
于是「跑一遍看看」只能落在本机那两个真库上——换台机器就没库。普查里它 51 行，
一条断言也没有。

证法：两个临时库，一侧的真值从另一侧读出来
----------------------------------------
`pgfix.make_database` 建两个整库（本机实测 0.43 s/个）：
- 游标侧：`data/schema.sql` + `data/facts.sql`（`inspect_device` 要读 `facts.device_fact`，
  所以这一节绕不开 `facts` —— 这也是为什么它必须用整库夹具而不是临时 schema：
  `facts` 是真 schema 名，改不走 `search_path`）。
- 行侧：`data/ci/fde_client_md_device.sql`，CI 那份 md_device 台账夹具（5 台 CX-101..105）。

游标侧的 `devices` 行**从行侧库读出来再写进去**（`_project_from_mes`），不是手抄一遍。
两个理由：① 手抄的那份是第二个真相，台账改了测试还在抄旧值，绿得没有信息量；
② 这一节要证的是「比哪几列、怎么比、红了说什么」，不是「本机数据已经对齐」——
后者是交付前那条真跑（`--only=ds_parity` 在真库上退 0），不是单测的事。

刻意留一台只在夹具里的设备 `CX-997`（两库都有、真库里都没有）：它让「对账读到的是
夹具库」变成一条**看得见**的断言——`inspect_device` 要是偷偷读了默认源，这台会变成
「游标源查无」。

十条边界
--------
① 干净夹具退 0：6 台 / 30 个字段，跳过项（line / station / 两个聚合列）逐条打印理由。
② 一格差异 → 退 1，点名设备、列名与两侧的值。
③ 源不可用 → 退 2（分别证两侧；不是 traceback、不是绿）。
④ 没人还在读模块常量：两个常量都换成不可达地址，夹具仍然绿（接线证）。
⑤ 跑完把游标源还原：接管 `app/ds` 的源不能漏出去（下一节会跟着读错库）。
⑥ MES 多一台不算差异：键来自「我们声明负责的那部分」，不是 MES 的全量台账。
⑦ MES 少一台 → 退 1，说的是「游标源有 / MES 无」。
⑧ 日期按「同一天」比：`YYYY-MM-DD 00:00:00` 与 `YYYY-MM-DD` 不是差异（表示层差异）。
⑨ 节入口真把 argv 传下去（`section_ds_parity` 曾经吞掉它）。
⑩ 它**会真红**：拿 QMS 口径的种子（`data/seed/002_data.sql`）当游标侧，22 处不一致——
   这正是 2026-12-04 换对照面时说的「旧快照要求新数据迁就它」的具体样子。
"""

import contextlib
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_sync as cs  # noqa: E402
import pgfix  # noqa: E402
from app.ds import get_source  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"
SCHEMA_SQL = DATA / "schema.sql"
FACTS_SQL = DATA / "facts.sql"
MES_SQL = DATA / "ci" / "fde_client_md_device.sql"

# 只在夹具里的那台。真库里没有 CX-997，于是「读的是夹具库」有了可查的证据。
EXTRA_MES = ("CX-997", "产线A", "产线A-02", "测试相机", "8mm", "环形白",
             "2024-05-06", 45)

UNREACHABLE = "postgresql://postgres@127.0.0.1:1/fde_test?connect_timeout=2"


def _insert_devices(cursor_db, mes_db) -> None:
    """把行侧的台账投影成游标侧的 `devices`。

    `line` / `station` 换成我们自己的叫法（`A线` / `1号工位`）——这一节刻意跳过这两列，
    夹具必须把它跳过的理由**造出来**：两边写着同一件事、两套叫法。若夹具让两边
    字符串相同，跳过规则就退化成「反正一样」，① 也就测不出跳过是否被误判成差异了。
    """
    rows = mes_db.rows(
        "SELECT equip_no, cam_model, lens_spec, lamp_type, install_dt, maint_cycle "
        "FROM md_device ORDER BY equip_no")
    for equip_no, cam, lens, lamp, install_dt, cycle in rows:
        cursor_db.execute(
            "INSERT INTO devices VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [equip_no, "A线", "1号工位", cam, lens, lamp, install_dt, cycle])


@contextlib.contextmanager
def _fixture(hint="dspar"):
    with pgfix.make_database(hint) as cursor_db, \
            pgfix.make_database(hint + "mes") as mes_db:
        pgfix.apply_sql(cursor_db, SCHEMA_SQL, FACTS_SQL)
        pgfix.apply_sql(mes_db, MES_SQL)
        mes_db.execute(
            "INSERT INTO md_device (equip_no, prod_line, work_station, cam_model, "
            "lens_spec, lamp_type, install_dt, maint_cycle) VALUES (%s, %s, %s, %s, "
            "%s, %s, %s, %s)", list(EXTRA_MES))
        _insert_devices(cursor_db, mes_db)
        yield cursor_db, mes_db


def _run(cursor_db, mes_db, *extra):
    return pgfix.call(cs.par_main,
                      f"--pg-dsn={cursor_db.dsn}", f"--mes-dsn={mes_db.dsn}", *extra)


class DsParitySection(unittest.TestCase):

    def test_clean_fixture_is_green_and_prints_what_it_skipped(self):
        """① 先证明能绿，并把「比了几台几列」「跳过了什么」钉住。"""
        with _fixture() as (cursor_db, mes_db):
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 0, out[-3000:])
        # 6 台 = 台账 5 台（CX-101..105）+ 只在夹具里的 CX-997；5 列/台（8 列里跳掉 2 列）。
        self.assertIn("比对：6 台 / 30 个字段", out)
        self.assertIn("CX-997", out)
        self.assertNotIn("CX-997  有差异", out)
        # 跳过必须逐条打印理由：不打印，「一致」会被读成「这两列也核对过」。
        for col in ("line", "station"):
            self.assertIn(col, out)
        self.assertIn("两套叫法", out)
        self.assertIn("log_count", out)
        self.assertIn("latest_log_at", out)

    def test_one_cell_diff_is_red_and_named(self):
        """② 一格差异就退 1，并且说得出「哪台、哪列、两边各是什么」。"""
        with _fixture() as (cursor_db, mes_db):
            mes_db.execute("UPDATE md_device SET install_dt = '2023-02-28' "
                           "WHERE equip_no = 'CX-103'")
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("1 处不一致", out)
        self.assertIn("CX-103", out)
        self.assertIn("install_date", out)
        self.assertIn("2023-02-28", out)
        self.assertIn("2023-01-07", out)

    def test_sources_unavailable_are_twos_not_tracebacks(self):
        """③ 两侧各自「没测成」都必须是 2；连不上不许抛到调用方。"""
        with _fixture() as (cursor_db, mes_db):
            code, out = pgfix.call(cs.par_main, f"--pg-dsn={UNREACHABLE}",
                                   f"--mes-dsn={mes_db.dsn}")
            self.assertEqual(code, 2, out)
            self.assertIn("[FAIL] 游标源枚举失败", out)

            code, out = pgfix.call(cs.par_main, f"--pg-dsn={cursor_db.dsn}",
                                   f"--mes-dsn={UNREACHABLE}")
        self.assertEqual(code, 2, out)
        self.assertIn("[FAIL] 行源取数失败", out)

    def test_nobody_still_reads_the_module_constants(self):
        """④ 接线证：两个常量都换成不可达地址，夹具仍然绿。

        它证明的是**没有第二处**还在读常量，而不只是「给了 DSN 就能读对」。
        """
        with _fixture() as (cursor_db, mes_db), \
                mock.patch.object(cs, "PG_DSN", UNREACHABLE), \
                mock.patch.object(cs, "MES_DSN", UNREACHABLE):
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn("比对：6 台 / 30 个字段", out)

    def test_the_injected_source_is_restored(self):
        """⑤ 接管 `app/ds` 的源要还回去：漏出去，下一节就跟着读错的库。"""
        before = get_source()
        with _fixture() as (cursor_db, mes_db):
            code, _out = _run(cursor_db, mes_db)
        self.assertEqual(code, 0)
        self.assertIs(get_source(), before,
                      "par_main 没把游标源还原——下一节会读夹具库，而屏幕上什么也看不出来")

    def test_extra_mes_device_is_not_a_difference(self):
        """⑥ MES 有 48 台、我们只收 5 台：多出来的不算差异（键来自我们的声明面）。"""
        with _fixture() as (cursor_db, mes_db):
            mes_db.execute(
                "INSERT INTO md_device (equip_no, prod_line, work_station, cam_model, "
                "lens_spec, lamp_type, install_dt, maint_cycle) VALUES "
                "('CX-998', '产线A', '产线A-01', '别的相机', '12mm', '条形红', "
                "'2022-12-01', 20)")
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 0, out[-3000:])
        self.assertNotIn("CX-998", out)
        self.assertIn("比对：6 台 / 30 个字段", out)

    def test_missing_mes_device_is_red(self):
        """⑦ 反过来：我们声明负责、台账里却没有——这才是不一致。"""
        with _fixture() as (cursor_db, mes_db):
            mes_db.execute("DELETE FROM md_device WHERE equip_no = 'CX-104'")
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("CX-104  有差异", out)
        self.assertIn("游标源有", out)
        self.assertIn("MES 无", out)

    def test_date_representation_is_not_a_difference(self):
        """⑧ 日期按「同一天」比。这条是这一节唯一一处允许两源写法不同的地方。"""
        # pg 侧 inspect_device 的 _fmt 把 date 补成 "YYYY-MM-DD 00:00:00"，csv/台账给
        # "YYYY-MM-DD"。让数据源去补时分秒，等于让源迁就表示层，方向是反的。
        self.assertEqual(cs.norm_date("2025-03-12 00:00:00"), "2025-03-12")
        self.assertEqual(cs.norm_date(date(2025, 3, 12)), "2025-03-12")
        self.assertEqual(cs.norm_date("2025/03/12"), "2025-03-12")
        # 解析不了就退回原字符串：宁可暴露差异，也不静默放过。
        self.assertEqual(cs.norm_date("十二号"), "十二号")

    def test_section_entry_passes_argv_down(self):
        """⑨ 单跑入口 `section_ds_parity` 不许再吞掉 argv（合并时它就是这么丢的）。"""
        with _fixture() as (cursor_db, mes_db):
            code, out = pgfix.call(cs.section_ds_parity,
                                   f"--pg-dsn={cursor_db.dsn}",
                                   f"--mes-dsn={mes_db.dsn}")
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn("比对：6 台 / 30 个字段", out)

    def test_qms_era_seed_is_red(self):
        """⑩ 换对照面之前的状态在这道闸下是什么样：22 处不一致。

        游标侧换成 `data/seed/002_data.sql` 的 5 台（QMS 口径：In-Sight 相机、
        CA-DC21E 光源、2025 年的安装日、90 天保养），行侧仍是 MES 台账。
        计数器：相机 5、光源 5、安装日 5、镜头 3（CX-101 与 CX-104 两边都是 16mm）、
        保养 4（CX-103 两边都是 90）——22 / 25 格。
        这条不是「数据错了」，恰恰是 2026-12-04 那条结论的证据：这份种子已经退化成
        QMS 的历史快照，拿它对账只会一直红，且红不出信息量。
        """
        with pgfix.make_database("dspar") as cursor_db, \
                pgfix.make_database("dsparmes") as mes_db:
            pgfix.apply_sql(cursor_db, SCHEMA_SQL, FACTS_SQL,
                            DATA / "seed" / "002_data.sql")
            pgfix.apply_sql(mes_db, MES_SQL)
            code, out = _run(cursor_db, mes_db)
        self.assertEqual(code, 1, out[-4000:])
        self.assertIn("22 处不一致", out)
        self.assertIn("camera_model", out)
        self.assertIn("light_model", out)
        self.assertIn("install_date", out)
        # 三处「恰好相同」的格子要真的没被算成差异，否则计数虚高：
        # CX-101 的镜头、CX-104 的镜头、CX-103 的保养周期。
        self.assertNotIn("('CX-101', 'lens_model'", out)
        self.assertNotIn("('CX-104', 'lens_model'", out)
        self.assertNotIn("('CX-103', 'maintenance_cycle_days'", out)


if __name__ == "__main__":
    unittest.main()
