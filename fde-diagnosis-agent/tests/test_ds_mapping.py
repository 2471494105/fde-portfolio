"""字段映射的契约测试。

测的是「翻译」的边界：该翻的翻对、该放的放行、该报的报清楚。
不测 JSON 能不能读——那太基础。

两个边界要分清，混了就会出事：
  缺列  = 配置过时或文件变了 → 必须报
  空值  = 数据脏 → 放行，交给断言层

`unapply` 是 `apply` 的逆，理由不是「方便造测试数据」：客户把列名、日期格式、
单位全换掉之后数据能不能原样搬进来，只看 apply 成功回答不了——它不报错只说明
「认得」，不代表「没丢」。往返才量得出丢在哪。
"""

import unittest
from datetime import date, datetime

from app.ds.mapping import Mapping, MappingError


def _mapping(fields):
    return Mapping({
        "name": "case",
        "tables": {"defect_logs": {"source": "rec.csv", "fields": fields}},
    })


class MappingTest(unittest.TestCase):
    def test_rename_and_scale(self):
        m = _mapping({
            "device_id": {"from": "equip_no"},
            "confidence": {"from": "conf_pct", "type": "real", "scale": 0.01},
        })
        out = m.apply("defect_logs", [{"equip_no": "CX-101", "conf_pct": "91"}])
        self.assertEqual(out[0]["device_id"], "CX-101")
        self.assertEqual(out[0]["confidence"], 0.91)

    def test_date_with_format(self):
        m = _mapping({
            "install_date": {"from": "install_dt", "type": "date", "format": "%Y/%m/%d"},
        })
        out = m.apply("defect_logs", [{"install_dt": "2025/03/12"}])
        self.assertEqual(out[0]["install_date"], date(2025, 3, 12))

    def test_bool_yn(self):
        m = _mapping({"is_actually_ok": {"from": "is_ok", "type": "bool"}})
        out = m.apply("defect_logs", [{"is_ok": "Y"}, {"is_ok": "N"}])
        self.assertIs(out[0]["is_actually_ok"], True)
        self.assertIs(out[1]["is_actually_ok"], False)

    def test_empty_value_passes_through(self):
        m = _mapping({"device_id": {"from": "equip_no"}})
        out = m.apply("defect_logs", [{"equip_no": ""}, {"equip_no": "   "}])
        self.assertEqual(out[0]["device_id"], "")
        self.assertEqual(out[1]["device_id"], "")

    def test_default_fills_empty(self):
        m = _mapping({"batch": {"from": "lot_no", "default": ""}})
        out = m.apply("defect_logs", [{"lot_no": ""}])
        self.assertEqual(out[0]["batch"], "")

    def test_missing_column_raises_with_name(self):
        m = _mapping({"device_id": {"from": "equip_no"}})
        with self.assertRaises(MappingError) as ctx:
            m.apply("defect_logs", [{"prod_line": "3号线"}])
        msg = str(ctx.exception)
        self.assertIn("equip_no", msg)
        self.assertIn("第1行", msg)

    def test_bad_value_reports_lineno_and_raw(self):
        m = _mapping({
            "install_date": {"from": "install_dt", "type": "date", "format": "%Y/%m/%d"},
        })
        with self.assertRaises(MappingError) as ctx:
            m.apply("defect_logs", [{"install_dt": "2025/03/12"}, {"install_dt": "2025/13/45"}])
        msg = str(ctx.exception)
        self.assertIn("第2行", msg)
        self.assertIn("2025/13/45", msg)

    def test_extra_source_column_ignored(self):
        m = _mapping({"device_id": {"from": "equip_no"}})
        out = m.apply("defect_logs", [{"equip_no": "CX-101", "remark": "客户备注"}])
        self.assertEqual(set(out[0]), {"device_id"})

    def test_unknown_table_raises(self):
        m = _mapping({"device_id": {"from": "equip_no"}})
        with self.assertRaises(MappingError):
            m.apply("devices", [])


class UnapplyTest(unittest.TestCase):
    def test_rename_scale_and_bool(self):
        m = _mapping({
            "device_id": {"from": "equip_no"},
            "confidence": {"from": "conf_pct", "type": "real", "scale": 0.01},
            "is_actually_ok": {"from": "is_ok", "type": "bool"},
        })
        raw = m.unapply("defect_logs", [
            {"device_id": "CX-101", "confidence": 0.88, "is_actually_ok": True},
            {"device_id": "CX-102", "confidence": 0.5, "is_actually_ok": False},
        ])
        self.assertEqual(raw[0], {"equip_no": "CX-101", "conf_pct": "88", "is_ok": "Y"})
        self.assertEqual(raw[1], {"equip_no": "CX-102", "conf_pct": "50", "is_ok": "N"})

    def test_date_and_timestamp_use_config_format(self):
        m = _mapping({
            "install_date": {"from": "install_dt", "type": "date", "format": "%Y/%m/%d"},
            "ts": {"from": "captured_at", "type": "timestamp", "format": "%Y/%m/%d %H:%M"},
        })
        raw = m.unapply("defect_logs", [{
            "install_date": date(2025, 3, 12),
            "ts": datetime(2026, 11, 1, 8, 5, 7),
        }])
        self.assertEqual(raw[0]["install_dt"], "2025/03/12")
        # 格式里没有秒，秒位只能在客户侧被截掉——这是客户格式的表达力上限，不是实现漏了
        self.assertEqual(raw[0]["captured_at"], "2026/11/01 08:05")

    def test_roundtrip_loses_only_declared_fields(self):
        """往返只允许两处有损：分钟精度的秒位、整数百分比的末位小数。别的丢了就是 bug。"""
        m = _mapping({
            "device_id": {"from": "equip_no"},
            "station": {"from": "work_station"},
            "batch": {"from": "lot_no", "default": ""},
            "is_actually_ok": {"from": "is_ok", "type": "bool"},
            "ts": {"from": "captured_at", "type": "timestamp", "format": "%Y/%m/%d %H:%M"},
            "confidence": {"from": "conf_pct", "type": "real", "scale": 0.01},
        })
        src = [{
            "device_id": "CX-101", "station": "2号工位", "batch": "B20261101",
            "is_actually_ok": False, "ts": datetime(2026, 11, 1, 8, 5, 7),
            "confidence": 0.891,
        }]
        back = m.apply("defect_logs", m.unapply("defect_logs", src))[0]
        self.assertEqual(back["device_id"], "CX-101")
        self.assertEqual(back["station"], "2号工位")
        self.assertEqual(back["batch"], "B20261101")
        self.assertIs(back["is_actually_ok"], False)
        self.assertEqual(back["ts"], datetime(2026, 11, 1, 8, 5, 0))
        self.assertAlmostEqual(back["confidence"], 0.89, places=6)

    def test_accepts_already_formatted_string(self):
        """输入是字符串时不该炸：造测试行、CSV 读回来都是字符串。"""
        m = _mapping({
            "ts": {"from": "captured_at", "type": "timestamp", "format": "%Y/%m/%d %H:%M"},
        })
        raw = m.unapply("defect_logs", [{"ts": "2026-11-04 08:00:00"}])
        self.assertEqual(raw[0]["captured_at"], "2026/11/04 08:00")

    def test_unparsable_timestamp_raises_mapping_error(self):
        """不可解析要报成 MappingError 并带原值，不能漏成 AttributeError。"""
        m = _mapping({
            "ts": {"from": "captured_at", "type": "timestamp", "format": "%Y/%m/%d %H:%M"},
        })
        with self.assertRaises(MappingError) as ctx:
            m.unapply("defect_logs", [{"ts": "昨天下午"}])
        self.assertIn("昨天下午", str(ctx.exception))

    def test_unknown_table_raises(self):
        m = _mapping({"device_id": {"from": "equip_no"}})
        with self.assertRaises(MappingError):
            m.unapply("devices", [])


if __name__ == "__main__":
    unittest.main()
