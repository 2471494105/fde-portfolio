# -*- coding: utf-8 -*-
"""`device_projection` 这一节的取数与出口（判据本身已在 `test_device_projection.py`）。

为什么还要一份
--------------
`judge_device_projection()` 是纯函数，四种红早就被 `test_device_projection.py` 的 8 条钉住了。
但那一节真正**每轮都在跑**的是外面那层：`load_device_projection()` 读两张表、
`main_device_projection()` 解析 argv、把四种红翻译成屏幕行与退出码。普查里这一节
54 行没被执行过——全在这层。纯函数绿了不代表这条链绿：SQL 列名一改、`_src` 过滤
一丢、`stg` 没建时退 2 还是退 3，都要在这里回答。

夹具为什么必须整库（不是临时 schema）
------------------------------------
查询写的是 `from stg.devices`——`stg` 是**真 schema 名**，改不走 `search_path`
（这跟 `ds_matrix` 正好相反，那里写的是裸表名）。所以夹具用 `pgfix.make_database()`：
一个空库 + `data/schema.sql` 的 `devices` + 照 `scripts/load_stg_devices.py` 抄的
`stg.devices`。抄来的 DDL 会漂，故补一条对齐闸盯着 `load_stg_devices.py` 里的列与
两个 `not null`；它们一改，这里造的行就可能是「夹具自己编的形状」。

十条边界
--------
① 干净夹具退 0，7 列 × 5 台逐值相等，并打印最近装载时间。
② `_src` 过滤真的生效：中间层另有一行 `_src='other'`，不参与比较也不计「未消费」。
③ 中间层少一台 → 退 1「中间层没有这台」。
④ 中间层同一台两行 → 退 1「投影结果不唯一」。
⑤ 中间层冒出新叫法（`产线Z`）→ 退 1「投影表缺项」，且不回落原值。
⑥ 消费面 `station` 被改成没登记的值 → 退 1 并点名 `station`（这一列正是
   `sync.ds_parity` 刻意跳过的那两列之一，本节补的就是这个缝）。
⑦ 中间层另有 40 台不在消费面 → **不判红**，只打印「业务选择」。
⑧ `stg` 没建 → 退 **3**（拒判），不是 2；连不上库 → 退 2；未知参数 → 退 2。
⑨ `--json` 的 meta 带 status / red_ids / unconsumed / loaded_at。
⑩ 夹具 DDL 与 `load_stg_devices.py` 对齐（漂移即红）。
"""

import contextlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema as cs  # noqa: E402
import pgfix  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"
SCHEMA_SQL = DATA / "schema.sql"
LOADER = Path(__file__).resolve().parents[1] / "scripts" / "load_stg_devices.py"

# 照 `scripts/load_stg_devices.py` 的 DDL 抄：中间层是「落下来的原样」，故意没有约束、
# 没有主键——唯一性由 `stg_dup` 那条判据回答，不许夹具先替它挡掉。
DDL_STG = """
CREATE SCHEMA IF NOT EXISTS stg
;
CREATE TABLE stg.devices (
    device_id              text,
    line                   text,
    station                text,
    camera_model           text,
    lens_model             text,
    light_model            text,
    install_date           date,
    maintenance_cycle_days int,
    _src                   text not null,
    _loaded_at             timestamptz not null default now()
)
"""

UNREACHABLE = "postgresql://postgres@127.0.0.1:1/fde_test?connect_timeout=2"

# 5 台在管设备。中间层用源端口径（产线A / 产线A-01），消费面用我方叫法（A线 / 1号工位）——
# `data/mapping/device_display.json` 登记的就是这两对。
ROWS = [
    ("CX-101", "产线A", "产线A-01", "Basler acA2440-75um", "16mm", "环形白", "2023-01-05", 30,
     "A线", "1号工位"),
    ("CX-102", "产线A", "产线A-01", "Hikvision MV-CA050-10GM", "25mm", "条形红", "2023-01-06", 60,
     "A线", "1号工位"),
    ("CX-103", "产线A", "产线A-01", "Dalsa Linea 2k", "35mm", "穹顶", "2023-01-07", 90,
     "A线", "1号工位"),
    ("CX-104", "产线A", "产线A-02", "Basler acA2440-75um", "16mm", "环形白", "2023-01-08", 30,
     "A线", "2号工位"),
    ("CX-105", "产线A", "产线A-02", "Hikvision MV-CA050-10GM", "25mm", "条形红", "2023-01-09", 60,
     "A线", "2号工位"),
]


def _insert_devices(fx, rows) -> None:
    for r in rows:
        fx.execute("INSERT INTO devices VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                   [r[0], r[8], r[9], r[3], r[4], r[5], r[6], r[7]])


def _insert_stg(fx, rows, src="md_device") -> None:
    for r in rows:
        fx.execute(
            "INSERT INTO stg.devices (device_id, line, station, camera_model, lens_model, "
            "light_model, install_date, maintenance_cycle_days, _src) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], src])


@contextlib.contextmanager
def _fixture(hint="devproj", stg=True, extra_unconsumed=0, other_src=False):
    with pgfix.make_database(hint) as fx:
        pgfix.apply_sql(fx, SCHEMA_SQL)
        _insert_devices(fx, ROWS)
        if stg:
            for stmt in DDL_STG.split(";"):
                if stmt.strip():
                    fx.execute(stmt)
            _insert_stg(fx, ROWS)
            if other_src:
                fx.execute(
                    "INSERT INTO stg.devices (device_id, line, station, camera_model, "
                    "lens_model, light_model, install_date, maintenance_cycle_days, _src) "
                    "VALUES ('CX-900', '产线A', '产线A-01', '别的源', '8mm', '环形白', "
                    "'2022-01-01', 15, 'other')")
            for i in range(extra_unconsumed):
                fx.execute(
                    "INSERT INTO stg.devices (device_id, line, station, camera_model, "
                    "lens_model, light_model, install_date, maintenance_cycle_days, _src) "
                    "VALUES (%s, '产线A', '产线A-01', '闲置相机', '8mm', '环形白', "
                    "'2022-01-01', 15, %s)", [f"CX-9{i:02d}", cs.STG_SRC])
        yield fx


def _run(fx, *extra):
    return pgfix.call(cs.main_device_projection, f"--dsn={fx.dsn}", *extra)


class DeviceProjectionSection(unittest.TestCase):

    def test_clean_fixture_is_green(self):
        """① 先证明能绿，并把「比了几列几台」钉住。"""
        with _fixture() as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn("消费面 devices 5 台 / 中间层 stg.devices 5 台", out)
        self.assertIn("7 列 × 5 台逐值相等", out)
        self.assertIn("最近装载", out)

    def test_other_sources_are_filtered_out(self):
        """② `_src` 过滤一丢，`other` 那行会变成「多行」或「未消费」——两种都能看出来。"""
        with _fixture(other_src=True) as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])
        self.assertNotIn("CX-900", out)
        self.assertIn("中间层 stg.devices 5 台", out)

    def test_missing_in_staging_is_red(self):
        """③ 消费面有的机器，中间层没有 = 没有出处。"""
        with _fixture() as fx:
            fx.execute("DELETE FROM stg.devices WHERE device_id = 'CX-103'")
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("CX-103：中间层没有这台", out)

    def test_duplicate_in_staging_is_red(self):
        """④ 同一台两行：比哪一行都是猜。"""
        with _fixture() as fx:
            _insert_stg(fx, [ROWS[0]], src="md_device")
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("CX-101：中间层出现多行", out)

    def test_unregistered_value_is_red_not_fallback(self):
        """⑤ 新叫法不许回落原值：回落等于让「没登记」静默通过。"""
        with _fixture() as fx:
            fx.execute("UPDATE stg.devices SET line = '产线Z' WHERE device_id = 'CX-102'")
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("CX-102：投影表缺项", out)
        self.assertIn("产线Z", out)

    def test_consumed_column_mismatch_names_station(self):
        """⑥ 这一列正是 `ds_parity` 跳过的：本节补缝，改错必须点名。"""
        with _fixture() as fx:
            fx.execute("UPDATE devices SET station = '3号工位' WHERE device_id = 'CX-104'")
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("CX-104", out)
        self.assertRegex(out, r"station 中间层='2号工位' 消费面='3号工位'")

    def test_unconsumed_is_counted_not_red(self):
        """⑦ 中间层 48 台、消费面只管 5 台：业务选择，判红就等于永远红。"""
        with _fixture(extra_unconsumed=40) as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn("中间层 stg.devices 45 台", out)
        self.assertIn("另有 40 台不在消费面：业务选择，不判红", out)

    def test_three_exit_codes_are_distinct(self):
        """⑧ 0/1/2/3 四码各归各位：拒判是 3，没测成是 2，参数写错是 2。"""
        # stg 没建：这一节跑完了、也知道自己缺什么 → 3（不是「没测成」的 2）
        with _fixture(stg=False) as fx:
            code, out = _run(fx)
        self.assertEqual(code, 3, out[-3000:])
        self.assertIn("[跑不了] 中间层没有投影源", out)
        self.assertIn("load_stg_devices.py", out)

        # 连不上库 → 2
        code, out = pgfix.call(cs.main_device_projection, f"--dsn={UNREACHABLE}")
        self.assertEqual(code, 2, out)
        self.assertIn("[error] 取数失败", out)

        # 拼错参数 → 2（不许当成「全过」）
        with _fixture() as fx:
            code, out = pgfix.call(cs.main_device_projection, f"--dsn={fx.dsn}", "--bogus")
        self.assertEqual(code, 2, out)
        self.assertIn("未知参数", out)

    def test_json_meta_carries_the_verdict(self):
        """⑨ 「一致」与「红在哪」都要落盘，别只留在屏幕上。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "devproj.json"
            with _fixture() as fx:
                fx.execute("DELETE FROM stg.devices WHERE device_id = 'CX-105'")
                code, out = _run(fx, f"--json={path}")
            self.assertEqual(code, 1, out[-3000:])
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(payload["rows"], 5)
        self.assertEqual(payload["red_ids"], ["CX-105"])
        self.assertEqual(payload["unconsumed"], 0)

    def test_nobody_reads_the_module_dsn(self):
        """接线证：把默认 DSN 换成不可达地址，给了 `--dsn` 仍然绿。"""
        with _fixture() as fx, mock.patch.object(cs, "DSN_device_projection", UNREACHABLE):
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])

    def test_fixture_ddl_matches_the_loader(self):
        """⑩ 夹具抄的是 `load_stg_devices.py` 的 DDL：列或 `not null` 一改就红。"""
        text = LOADER.read_text(encoding="utf-8")
        cols = ["device_id", "line", "station", "camera_model", "lens_model",
                "light_model", "install_date", "maintenance_cycle_days"]
        for col in cols:
            self.assertRegex(text, rf"\n\s+{col}\s+(text|date|int|smallint)\b",
                             f"load_stg_devices.py 里找不到列 {col}——"
                             f"本文件的 DDL_STG 就是照它抄的，两边必须一起改")
        for pattern, what in ((r"_src\s+text not null", "_src 的 not null"),
                              (r"_loaded_at\s+timestamptz not null", "_loaded_at 的 not null")):
            self.assertRegex(text, pattern, f"load_stg_devices.py 里找不到 {what}")
        # 夹具也必须保留这两个 not null：少一个，造出来的行就比真表宽松。
        self.assertIn("_src                   text not null", DDL_STG)
        self.assertIn("_loaded_at             timestamptz not null", DDL_STG)


if __name__ == "__main__":
    unittest.main()
