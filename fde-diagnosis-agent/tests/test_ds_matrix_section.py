# -*- coding: utf-8 -*-
"""`ds_matrix`（跨源矩阵）这一节的接线与反例。

这一节为什么一直没证
--------------------
它要 `devices` / `defect_logs` 两张**带约束的真表**，还要两张不带约束的 `stg_*`，
DSN 又写死在 `MTX_DSN`（`fde_sandbox`）。于是「跑一遍看看」只能落在本机那个沙箱库上：
换台机器就没库，换个人跑就可能读到别人刚灌的数据。普查里它 71 行、排在第二贵，
但从没被一条断言钉住过。

证法：临时 schema 造四种形态共用的那两张源表
--------------------------------------------
`read_source` / `truncate_stg` / `insert_rows` / `cdc.run` 用的都是**裸表名**，
由 `search_path` 解析——所以一个临时 schema（`pgfix.make_schema`）就够，
不需要建库，也不碰 `fde_sandbox`。夹具要多做的只有一件事：
源表必须**带约束**（PK / FK / CHECK），否则这一节最核心的那句
「pg 挡得住、换源就挡不住」会被夹具自己抹平——源码里注入的 CX-999 那条日志
正是靠 `REFERENCES devices(device_id)` 才被挡在门外的。

夹具的 DDL 是照 `data/schema.sql` 抄的两张表，抄而不是 `apply_sql(schema.sql)`：
后者会连带 `CREATE EXTENSION vector` 和另外五六张表，成本大、噪声多，
而这一节只认这两张。代价是有漂移风险，所以补了 `test_fixture_ddl_matches_schema`
盯着三个关键约束——它们一改，这一节要证的故事就变了。

八条边界
--------
① 干净夹具整轮退 0，四形态 B 类一致，pg 只落地 8 条（CX-999 被 FK 挡了）。
② 库不可用 → 退 2（不是抛异常、也不是绿）。
③ 没人偷偷读 `MTX_DSN`：把常量换成不可达地址，跑夹具仍然绿（接线证）。
④ 基线自己红（设备号空串）→ 退 1，并且说的是「四种形态一致地红在 B1」。
⑤ 某一条形态丢了信息（http 把批次号抹空）→ 退 1，说的是「B 类结果不一致」。
⑥ 映射往返的损失要看得见（置信度、秒），不能被「B 类一致」盖过去。
⑦ `--json=` 的 meta 里有基线红在哪，否则「一致」会被读成「通过」。
⑧ 夹具 DDL 与 `data/schema.sql` 的三个约束对齐（漂移就红）。
"""

import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_sync as cs  # noqa: E402
import pgfix  # noqa: E402

DATA = Path(__file__).resolve().parents[1] / "data"
SCHEMA_SQL = DATA / "schema.sql"

# 照 `data/schema.sql` 的 devices / defect_logs 抄的，只保留这一节用得上的三个约束：
# PK、FK、verdict 的 CHECK。少任何一个，这一节的 A 类故事就不成立（见文件头）。
DDL_SOURCE = """
CREATE TABLE devices (
    device_id              TEXT PRIMARY KEY,
    line                   TEXT NOT NULL,
    station                TEXT NOT NULL,
    camera_model           TEXT NOT NULL,
    lens_model             TEXT NOT NULL,
    light_model            TEXT NOT NULL,
    install_date           DATE NOT NULL,
    maintenance_cycle_days INT  NOT NULL
)
;
CREATE TABLE defect_logs (
    id             BIGSERIAL PRIMARY KEY,
    ts             TIMESTAMP NOT NULL,
    device_id      TEXT NOT NULL REFERENCES devices(device_id),
    station        TEXT NOT NULL,
    defect_type    TEXT NOT NULL,
    confidence     REAL NOT NULL,
    batch          TEXT NOT NULL,
    verdict        TEXT NOT NULL CHECK (verdict IN ('OK', 'NG')),
    is_actually_ok BOOLEAN NOT NULL
)
"""

DEVICES = [
    ("CX-101", "A线", "1-3号工位", "CA-HF1200", "LM-8mm", "LT-R60", "2025-03-11", 90),
    ("CX-102", "A线", "1-3号工位", "CA-HF1200", "LM-8mm", "LT-R60", "2025-03-11", 90),
    ("CX-103", "B线", "4-6号工位", "CA-HF2000", "LM-12mm", "LT-R90", "2025-06-02", 120),
    ("CX-104", "B线", "4-6号工位", "CA-HF2000", "LM-12mm", "LT-R90", "2025-06-02", 120),
    ("CX-105", "C线", "7-9号工位", "CA-HF2000", "LM-16mm", "LT-W120", "2025-09-15", 180),
]

LOGS = [
    (1, "2026-11-03 08:12:31", "CX-101", "2号工位", "划伤", 0.912, "B20261103", "NG", False),
    (2, "2026-11-03 08:44:07", "CX-101", "3号工位", "异物", 0.760, "B20261103", "OK", True),
    (3, "2026-11-03 09:03:19", "CX-102", "2号工位", "划伤", 0.884, "B20261103", "NG", True),
    (4, "2026-11-03 10:21:55", "CX-103", "5号工位", "偏位", 0.671, "B20261104", "NG", True),
    (5, "2026-11-03 11:07:42", "CX-104", "6号工位", "划伤", 0.795, "B20261104", "OK", True),
    (6, "2026-11-03 13:32:08", "CX-105", "8号工位", "异物", 0.930, "B20261105", "NG", False),
    (7, "2026-11-03 14:05:16", "CX-103", "4号工位", "偏位", 0.587, "B20261104", "OK", False),
    (8, "2026-11-03 15:48:53", "CX-102", "1号工位", "划伤", 0.842, "B20261105", "NG", True),
]


def _apply_inline(fx, sql: str) -> None:
    """一条条发：psycopg 的扩展协议不接受一次多语句（与 `pgfix.apply_sql` 同理）。"""
    for stmt in sql.split(";"):
        if stmt.strip():
            fx.execute(stmt)


def _seed(fx) -> None:
    ph = ", ".join(["%s"] * 8)
    for row in DEVICES:
        fx.execute(f"INSERT INTO devices VALUES ({ph})", list(row))
    ph = ", ".join(["%s"] * 9)
    for row in LOGS:
        fx.execute(f"INSERT INTO defect_logs VALUES ({ph})", list(row))


@contextlib.contextmanager
def _fixture(hint="dsmtx"):
    with pgfix.make_schema(hint) as fx:
        # 落地表：`data/sandbox/staging.sql` 本来就是「刻意不带任何约束」的那一对。
        pgfix.apply_sql(fx, DATA / "sandbox" / "staging.sql")
        _apply_inline(fx, DDL_SOURCE)
        _seed(fx)
        yield fx


def _run(fx, *extra):
    return pgfix.call(cs.mtx_main, f"--dsn={fx.dsn}", *extra)


def _form_row(out: str, name: str) -> str:
    for line in out.splitlines():
        if line.split()[:1] == [name]:
            return line
    raise AssertionError(f"屏幕上没有 {name} 那一行：\n{out}")


class DsMatrixSection(unittest.TestCase):

    def test_clean_fixture_is_green_and_a_class_only_red_after_switch(self):
        """① 先证明能绿，同时钉住这一节真正想说的那句话。"""
        with _fixture() as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])
        self.assertIn("B 类在四种形态上一致：是", out)
        self.assertIn("A 类只在换源后红", out)
        # pg 走真表：CX-999 那条被 FK 挡在门外，只落地 8 条；其余三种形态 9 条。
        self.assertIn("pg", _form_row(out, "pg"))
        self.assertEqual(_form_row(out, "pg").split()[1:3], ["5", "8"], out)
        for name in ("csv", "http", "client"):
            self.assertEqual(_form_row(out, name).split()[1:3], ["5", "9"], out)
        # A1 只在换源后红，pg 自己的 A 类必须是空的——否则「pg 挡得住」就成了一句空话。
        self.assertEqual(_form_row(out, "pg").split()[-1], "无", out)
        for name in ("csv", "http", "client"):
            self.assertIn("A1", _form_row(out, name), out)

    def test_database_unavailable_is_two_not_a_traceback(self):
        """② 连不上是「没测成」，既不是绿也不是红。"""
        bad = "postgresql://postgres@127.0.0.1:1/fde_test?connect_timeout=2"
        code, out = pgfix.call(cs.mtx_main, f"--dsn={bad}")
        self.assertEqual(code, 2, out)
        self.assertIn("库不可用", out)
        self.assertIn("退 2", out)

    def test_nobody_still_reads_the_module_constant(self):
        """③ 接线证：把 `MTX_DSN` 换成不可达地址，跑夹具仍然绿。

        这一条比「给了 DSN 就能读对」更靠前——它证明的是**没有第二处**还在读那个常量。
        原来 `cdc.run(MTX_DSN, …)` 与 `probe_client_dirty` 都读它：屏幕上看不出，
        只是断言和脏样本探针一直连的是另一个库。
        """
        with _fixture() as fx, \
                mock.patch.object(cs, "MTX_DSN",
                                  "postgresql://postgres@127.0.0.1:1/fde_test?connect_timeout=2"):
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])

    def test_baseline_red_says_consistent_but_wrong(self):
        """④ 基线自己红：四形态「一致地红」，不能算通过。"""
        with _fixture() as fx:
            fx.execute("INSERT INTO devices VALUES ('', 'A线', '1-3号工位', "
                       "'CA-HF1200', 'LM-8mm', 'LT-R60', '2025-03-11', 90)")
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("四种形态一致地红在：B1", out)
        self.assertIn("不能算通过", out)

    def test_one_form_loses_a_cell(self):
        """⑤ 只有一条形态丢了信息：一致被打破，退 1 并点名。"""
        real = cs.load_http

        def blank_batch(conn, data):
            # 只改「这一条形态拿到的行」，不动共用字典——否则四条形态一起丢，
            # 又会被读成「一致」。
            rows = dict(data)
            rows["defect_logs"] = [dict(r, batch="") for r in data["defect_logs"]]
            return real(conn, rows)

        with _fixture() as fx, mock.patch.object(cs, "load_http", blank_batch):
            code, out = _run(fx)
        self.assertEqual(code, 1, out[-3000:])
        self.assertIn("B 类结果不一致", out)
        self.assertIn("B6", _form_row(out, "http"), out)
        self.assertNotIn("B6", _form_row(out, "pg"), out)

    def test_roundtrip_loss_is_reported_not_swallowed(self):
        """⑥ 幂等的反面：值丢了但契约不变，也必须数出来。"""
        with _fixture() as fx:
            code, out = _run(fx)
        self.assertEqual(code, 0, out[-3000:])
        line = next(ln for ln in out.splitlines() if ln.startswith("映射往返"))
        # 这一行是现算的：夹具的置信度带三位小数、秒非零，客户格式（整数百分比 +
        # 到分钟）必然截掉它们。若哪天它说「逐值一致」，说明 unapply 不再有损——
        # 那是映射变了，不是断言放宽。
        self.assertRegex(line, r"\d+ 格变化")
        self.assertIn("confidence", line)
        self.assertIn("ts", line)
        self.assertNotIn("逐值一致", line)

    def test_json_meta_carries_the_baseline(self):
        """⑦ 「一致」两个字必须带着「基线红在哪」一起落盘。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mtx.json"
            with _fixture() as fx:
                code, out = _run(fx, f"--json={path}")
            self.assertEqual(code, 0, out[-3000:])
            self.assertTrue(path.exists(), out)
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(payload["b_consistent"])
        self.assertEqual(payload["baseline_b_fail"], [])
        self.assertEqual(payload["status"], "ok")
        self.assertEqual([f["name"] for f in payload["forms"]],
                         ["pg", "csv", "http", "client"])
        self.assertEqual(payload["forms"][0]["devices"], 5)
        self.assertEqual(payload["forms"][0]["logs"], 8)
        self.assertGreater(payload["dirty_probe"]["logs"], 0)
        self.assertGreater(sum(v["cells_diff"] for v in payload["roundtrip"].values()), 0)

    def test_fixture_ddl_matches_schema(self):
        """⑧ 夹具抄的是 `data/schema.sql`：那三个约束一改，这一节的故事就变了。"""
        text = SCHEMA_SQL.read_text(encoding="utf-8")
        checks = (
            (r"device_id\s+TEXT PRIMARY KEY", "devices 的主键"),
            (r"REFERENCES devices\(device_id\)", "defect_logs 指向 devices 的外键"),
            (r"CHECK \(verdict IN \('OK', 'NG'\)\)", "verdict 的 CHECK"),
        )
        import re
        for pattern, what in checks:
            self.assertRegex(text, pattern,
                             f"{what} 在 data/schema.sql 里找不到了——"
                             f"本文件的 DDL_SOURCE 就是照它抄的，两边必须一起改")


if __name__ == "__main__":
    unittest.main()
