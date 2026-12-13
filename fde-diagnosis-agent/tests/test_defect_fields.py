# -*- coding: utf-8 -*-
"""`check_schema.defect_fields` 的反例：三条行级规则，各弄坏一行。

规则表在 `data/mapping/field_rules.json`（页面与判据共用同一份）。这里不重抄规则，
只造行：越界、未来时间、批次空/缺。另外两条钉边界——`0` 与 `100` 是合法值，
判成红就是把「刚好在边界」当成越界；NULL 与空串都红，但标签必须分开。

断言读的是 `--json=` 落下来的那份 summary（`red_ids` / `rules`），不是屏幕上滚过的字：
「退了 1」只说明它红了，红在哪一行、踩了哪条规则才是判据的内容。

为什么值得有这一条：本机那 5 行红（`conf_pct=150`、`-10`、未来时间、空批次）在 CI 的
最小夹具里根本不存在，判据在那台机器上跑不成；`gate_states.json` 把它登成 `permanent`，
却没有一条证能复现这个红。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_schema  # noqa: E402
import pgfix  # noqa: E402

DDL = ("create table biz_defect_record (rec_id text primary key, conf_pct real,"
       " captured_at timestamptz, lot_no text)")
NOW = "--now=2026-12-13 00:00:00"


def run(fx):
    """跑一节，返回 (退出码, 屏幕输出, summary)。"""
    with tempfile.TemporaryDirectory() as tmp:
        out_json = Path(tmp) / "defect_fields.json"
        code, out = pgfix.call(check_schema.main_defect_fields,
                               f"--dsn={fx.dsn}", f"--table={fx.schema}.biz_defect_record",
                               NOW, f"--json={out_json}", "--no-record")
        summary = json.loads(out_json.read_text(encoding="utf-8"))
    return code, out, summary


class DefectFieldsTest(unittest.TestCase):
    def test_three_rules_each_red_once(self):
        with pgfix.make_schema("df") as fx:
            fx.execute(DDL)
            fx.execute("insert into biz_defect_record values "
                       "('R-1', 88, '2026-12-01 08:00+08', 'LOT-1')")     # 好行
            fx.execute("insert into biz_defect_record values "
                       "('R-2', 150, '2026-12-01 08:00+08', 'LOT-1')")    # 越界
            fx.execute("insert into biz_defect_record values "
                       "('R-3', 88, '2027-01-01 00:00+08', 'LOT-1')")     # 未来
            fx.execute("insert into biz_defect_record values "
                       "('R-4', 88, '2026-12-01 08:00+08', '')")          # 空串
            code, out, summary = run(fx)
            self.assertEqual(code, 1, out)
            self.assertEqual(summary["status"], "fail")
            self.assertEqual(summary["red_ids"], ["R-2", "R-3", "R-4"])
            self.assertEqual(summary["red_rows"], 3)
            self.assertEqual(summary["rules"]["conf_pct_range"]["status"], "fail")
            self.assertEqual(summary["rules"]["captured_at_not_future"]["status"], "fail")
            self.assertEqual(summary["rules"]["lot_no_blank_split"]["status"], "fail")
            self.assertIn("红 3 行", out)

    def test_boundary_values_are_legal(self):
        """0 与 100 在区间内。判据写的是 `< min or > max`，这里把它钉住。"""
        with pgfix.make_schema("df") as fx:
            fx.execute(DDL)
            fx.execute("insert into biz_defect_record values "
                       "('R-1', 0, '2026-12-01 08:00+08', 'LOT-1')")
            fx.execute("insert into biz_defect_record values "
                       "('R-2', 100, '2026-12-01 08:00+08', 'LOT-1')")
            code, out, summary = run(fx)
            self.assertEqual(code, 0, out)
            self.assertEqual(summary["red_ids"], [])
            self.assertIn("红 0 行", out)

    def test_null_and_blank_are_split(self):
        """NULL 与空串都红，但标签必须分开——合并成一个「空」就把 R2 又抹平一次。"""
        with pgfix.make_schema("df") as fx:
            fx.execute(DDL)
            fx.execute("insert into biz_defect_record values "
                       "('R-1', 88, '2026-12-01 08:00+08', null)")
            fx.execute("insert into biz_defect_record values "
                       "('R-2', 88, '2026-12-01 08:00+08', '')")
            code, out, summary = run(fx)
            self.assertEqual(code, 1, out)
            self.assertEqual(summary["red_ids"], ["R-1", "R-2"])
            # 两个标签必须都出现：`lot_no 是 NULL（缺失）` 与 `lot_no 是空串（空串）`。
            self.assertIn("lot_no 是 NULL（缺失）", out)
            self.assertIn("lot_no 是空串（空串）", out)


if __name__ == "__main__":
    unittest.main()
