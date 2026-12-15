# -*- coding: utf-8 -*-
"""`check_schema.alarm_ack` 的反例：报警有没有闭环，三种缺口要分得开。

判据只问两列：`acked_by`（有人接）与 `cleared_at`（写了关闭）。这里钉四件事：

- 没人接 / 没写关闭 / 两列都空，三种缺口各自点名（`acked_missing` / `cleared_missing` /
  `both_missing` 是三个列表，不是三个数）；
- 闭环的行不出现在任何一张红名单里；
- `'0'` 与 `''` 不是一回事：`'0'` 是写了，`''` 是没写。

断言读 `--json=` 的 summary（`red_ids` 等按 K-20 逐项身份），不靠屏幕上的计数——
计数相同、换了一行的时候，只有编号能看出来。

最后一条是本文件里最容易被「顺手简化」掉的地方：`_blank()` 的注释写的是
「别把它们合并成 0」——所以 `acked_by='0'` 必须判绿。

一个实测出来的不对称：`cleared_at` 是 `timestamptz`，塞不进空串（`''` 直接被 PG 拒）。
所以「两列都空」这一桶在真表上只能是 `acked_by` 空串 + `cleared_at` NULL；
判据里 `_blank(cleared_at)` 的分支实际只处理 NULL。这不影响判定，但决定了夹具怎么造。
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

DDL = ("create table biz_alarm (alarm_id int primary key, equip_no text,"
       " raised_at timestamptz, code text, level text, acked_by text,"
       " cleared_at timestamptz)")

COLS = "(alarm_id, equip_no, raised_at, code, level, acked_by, cleared_at)"


def run(fx):
    with tempfile.TemporaryDirectory() as tmp:
        out_json = Path(tmp) / "alarm_ack.json"
        code, out = pgfix.call(check_schema.main_alarm_ack,
                               f"--dsn={fx.dsn}", f"--table={fx.schema}.biz_alarm",
                               f"--json={out_json}", "--no-record")
        summary = json.loads(out_json.read_text(encoding="utf-8"))
    return code, out, summary


class AlarmAckTest(unittest.TestCase):
    def test_three_gaps_are_counted_separately(self):
        with pgfix.make_schema("alarm") as fx:
            fx.execute(DDL)
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(1, 'EQ-1', now(), 'A-01', 'high', '张三', now())")
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(2, 'EQ-1', now(), 'A-01', 'high', null, now())")      # 没人接
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(3, 'EQ-2', now(), 'A-02', 'low', '李四', null)")      # 没关闭
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(4, 'EQ-2', now(), 'A-02', 'low', '', null)")         # 两列都没写
            code, out, summary = run(fx)
            self.assertEqual(code, 1, out)
            self.assertEqual(summary["status"], "fail")
            self.assertEqual(summary["red_ids"], ["alarm:2", "alarm:3", "alarm:4"])
            self.assertEqual(summary["acked_missing"], [2, 4])
            self.assertEqual(summary["cleared_missing"], [3, 4])
            self.assertEqual(summary["both_missing"], [4])
            self.assertIn("3 行没有闭环", out)
            self.assertIn("没人接 2", out)
            self.assertIn("没写关闭 2", out)
            self.assertIn("两列都空 1", out)

    def test_closed_loop_is_green(self):
        with pgfix.make_schema("alarm") as fx:
            fx.execute(DDL)
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(1, 'EQ-1', now(), 'A-01', 'high', '张三', now())")
            code, out, summary = run(fx)
            self.assertEqual(code, 0, out)
            self.assertEqual(summary["red_ids"], [])
            self.assertIn("0 行没有闭环", out)

    def test_zero_string_is_not_blank(self):
        """`'0'` 是写了的。把它当空串，等于让一个合法的操作员编号变成数据事故。"""
        with pgfix.make_schema("alarm") as fx:
            fx.execute(DDL)
            fx.execute(f"insert into biz_alarm {COLS} values "
                       "(1, 'EQ-1', now(), 'A-01', 'high', '0', now())")
            code, out, summary = run(fx)
            self.assertEqual(code, 0, out)
            self.assertEqual(summary["red_ids"], [])


if __name__ == "__main__":
    unittest.main()
