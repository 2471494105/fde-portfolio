"""消费面与中间层投影一致性的测试。

要挡的东西：`devices` 是手抄的，而 `stg.devices` 才是源端落下来的。手抄与派生
在数据上长得一模一样，只有比对才分得开。既然 `sync.ds_parity` 刻意跳过
`line` / `station`，这两列此前没有任何常驻闸看守——本节的判据就是补那个缝。

测试重点不在"现在一致"，在四种不一致会不会各自被点名：中间层没有它、中间层
有重复、中间层冒出新叫法、投影后值不等。以及一种**不该红**的：中间层 48 台而
消费面只管 5 台。
"""

import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_schema  # noqa: E402
from app.ds.display import DisplayProjection  # noqa: E402

SPEC = {
    "columns": {
        "line": {"产线A": "A线"},
        "station": {"产线A-01": "1号工位", "产线A-02": "2号工位"},
    }
}


def _stg(device_id="CX-101", line="产线A", station="产线A-01"):
    return {
        "device_id": device_id,
        "line": line,
        "station": station,
        "camera_model": "Basler acA2440-75um",
        "lens_model": "16mm",
        "light_model": "环形白",
        "install_date": date(2023, 1, 5),
        "maintenance_cycle_days": 30,
        "_src": "md_device",
        "_loaded_at": None,
    }


def _dev(device_id="CX-101", line="A线", station="1号工位"):
    return {
        "device_id": device_id,
        "line": line,
        "station": station,
        "camera_model": "Basler acA2440-75um",
        "lens_model": "16mm",
        "light_model": "环形白",
        "install_date": date(2023, 1, 5),
        "maintenance_cycle_days": 30,
    }


class DeviceProjectionJudge(unittest.TestCase):
    def setUp(self):
        self.proj = DisplayProjection(SPEC)

    def judge(self, dev, stg):
        return check_schema.judge_device_projection(dev, stg, self.proj)

    def test_equal_after_projection_is_green(self):
        res = self.judge([_dev()], [_stg()])
        self.assertEqual(res["red_rows"], 0, res)
        self.assertEqual(res["unconsumed"], [])

    def test_mismatch_names_the_column(self):
        res = self.judge([_dev(line="B线")], [_stg()])
        self.assertEqual(res["red_rows"], 1)
        self.assertEqual(res["bad"][0]["device_id"], "CX-101")
        self.assertEqual(res["bad"][0]["diffs"][0]["column"], "line")
        self.assertEqual(res["bad"][0]["diffs"][0]["stg"], "A线")
        self.assertEqual(res["bad"][0]["diffs"][0]["devices"], "B线")

    def test_missing_in_staging_is_red(self):
        """消费面有的机器，中间层没有 = 它没有出处，不是"多了一台"。"""
        res = self.judge([_dev("CX-999")], [_stg()])
        self.assertEqual(res["missing"], ["CX-999"])
        self.assertEqual(res["red_ids"], ["CX-999"])

    def test_duplicate_in_staging_is_red(self):
        """同一台两行，投影出两个结果——比哪一行都是猜，所以判红不判"取第一条"。"""
        res = self.judge([_dev()], [_stg(), _stg(station="产线A-02")])
        self.assertEqual(res["dup"], ["CX-101"])
        self.assertEqual(res["red_rows"], 1)

    def test_unregistered_source_value_is_red(self):
        """中间层冒出投影表没登记的叫法：源端换了说法，我方没表态。"""
        res = self.judge([_dev()], [_stg(line="产线Z")])
        self.assertEqual(len(res["unprojectable"]), 1)
        self.assertEqual(res["unprojectable"][0]["device_id"], "CX-101")
        self.assertIn("产线Z", res["unprojectable"][0]["why"])

    def test_unconsumed_is_counted_not_red(self):
        """中间层 48 台、消费面只管 5 台是业务选择，不是不一致。

        这条闸若把它判红，就会永远红；永远红就不再是信号。
        """
        stg = [_stg()] + [_stg(f"CX-{102 + i}") for i in range(43)]
        res = self.judge([_dev()], stg)
        self.assertEqual(res["red_rows"], 0, res)
        self.assertEqual(len(res["unconsumed"]), 43)

    def test_null_in_staging_is_mismatch_not_unprojectable(self):
        """空值不是"没登记的叫法"（同 display.project 的口径），但它与消费面的值
        不等，仍然是"消费面不是派生的"——归 mismatch。"""
        res = self.judge([_dev()], [_stg(line=None)])
        self.assertEqual(res["unprojectable"], [])
        self.assertEqual(res["bad"][0]["diffs"][0]["column"], "line")

    def test_loaded_at_takes_the_latest(self):
        from datetime import datetime, timezone
        a = dict(_stg(), _loaded_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        b = dict(_stg("CX-102"), _loaded_at=datetime(2026, 12, 4, tzinfo=timezone.utc))
        res = self.judge([_dev(), _dev("CX-102")], [a, b])
        self.assertEqual(res["loaded_at"].day, 4)


if __name__ == "__main__":
    unittest.main()
