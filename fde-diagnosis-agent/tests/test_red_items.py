# -*- coding: utf-8 -*-
"""K-20 逐项身份：写侧规约与读侧差集的单测。

为什么单独一份：`red_items` 的失效方式是「安静地算错」——键不稳会造出
「每轮都是新红」，截断会被读成「清掉了」，老台账没这一维会被读成「全部清空」。
这三样都不会抛异常，只能靠用例钉住。
"""

import re
import unittest
from datetime import date, datetime
from pathlib import Path

from app.ds import red_items as ri


class NormTest(unittest.TestCase):
    def test_datetime_and_date_use_isoformat(self):
        self.assertEqual(ri.norm(datetime(2027, 1, 1, 8, 0)), "2027-01-01T08:00:00")
        self.assertEqual(ri.norm(date(2027, 1, 1)), "2027-01-01")

    def test_string_and_none(self):
        self.assertEqual(ri.norm("  a  "), "a")
        self.assertEqual(ri.norm(None), "null")

    def test_bool_lowercase(self):
        self.assertEqual(ri.norm(True), "true")
        self.assertEqual(ri.norm(False), "false")

    def test_key_uses_equals(self):
        self.assertEqual(ri.key("captured_at", datetime(2027, 1, 1, 8, 0)),
                         "captured_at=2027-01-01T08:00:00")


class PayloadTest(unittest.TestCase):
    def test_sorted_and_deduped(self):
        p = ri.payload(["b", "a", "a"])
        self.assertEqual(p["red_items"], ["a", "b"])
        self.assertEqual(p["red_items_total"], 3)
        self.assertFalse(p["red_items_truncated"])

    def test_duplicate_flagged_not_dropped(self):
        # 去重后集合照旧给出，但「身份不唯一」必须留痕（R3）。
        p = ri.payload(["x", "x"])
        self.assertEqual(p["red_items"], ["x"])
        self.assertEqual(p["red_items_dup"], 1)

    def test_none_means_not_enumerable(self):
        p = ri.payload(None, total=7)
        self.assertEqual(p["red_items"], [])
        self.assertEqual(p["red_items_total"], 7)
        self.assertEqual(p["red_items_omitted"], ri.OMIT_NOT_ENUMERABLE)

    def test_empty_items_with_positive_total_is_omitted(self):
        # 「红 3 项、一个键都没给」只可能是调用方漏传，说「没列」比说「没有项」诚实。
        p = ri.payload([], total=3)
        self.assertEqual(p["red_items_omitted"], ri.OMIT_NOT_ENUMERABLE)

    def test_empty_items_with_zero_total_is_a_real_empty(self):
        p = ri.payload([])
        self.assertEqual(p["red_items"], [])
        self.assertNotIn("red_items_omitted", p)

    def test_cap_truncates_and_declares(self):
        p = ri.payload([f"k{i:04d}" for i in range(ri.CAP + 3)])
        self.assertEqual(len(p["red_items"]), ri.CAP)
        self.assertTrue(p["red_items_truncated"])
        self.assertEqual(p["red_items_total"], ri.CAP + 3)


class PayloadOfTest(unittest.TestCase):
    def test_absent_field(self):
        of = ri.payload_of({"ids": [1, 2]})
        self.assertFalse(of["present"])

    def test_present_but_not_list_is_treated_as_no_items(self):
        of = ri.payload_of({"red_items": "not_enumerable"})
        self.assertTrue(of["present"])
        self.assertEqual(of["items"], [])

    def test_bad_total_type_falls_back_to_len(self):
        of = ri.payload_of({"red_items": ["a", "b"], "red_items_total": "x"})
        self.assertEqual(of["total"], 2)


class DiffTest(unittest.TestCase):
    def _d(self, **kw):
        return ri.payload(**kw) if kw else {}

    def test_unwritten_when_writer_never_wrote_it(self):
        d = ri.diff({"ids": [1]}, {"ids": [2]})
        self.assertEqual(d["state"], "unwritten")
        self.assertIsNone(d["new"])

    def test_no_prev(self):
        d = ri.diff(self._d(items=["a"]), None)
        self.assertEqual(d["state"], "no_prev")

    def test_cur_omitted(self):
        d = ri.diff(self._d(items=None, total=3), self._d(items=["a"]))
        self.assertEqual(d["state"], "cur_omitted")
        self.assertEqual(d["omitted"], ri.OMIT_NOT_ENUMERABLE)

    def test_prev_unwritten_is_not_an_empty_set(self):
        d = ri.diff(self._d(items=["a"]), {"ids": [1]})
        self.assertEqual(d["state"], "prev_omitted")
        self.assertIsNone(d["new"])

    def test_prev_omitted(self):
        d = ri.diff(self._d(items=["a"]), self._d(items=None, total=2))
        self.assertEqual(d["state"], "prev_omitted")
        self.assertIsNone(d["cleared"])

    def test_truncated_on_either_side_blocks_both_directions(self):
        cur = ri.payload([f"k{i}" for i in range(ri.CAP + 1)])
        prev = ri.payload(["a", "b"])
        d = ri.diff(cur, prev)
        self.assertEqual(d["state"], "truncated")
        self.assertIsNone(d["new"])
        self.assertIsNone(d["cleared"])

        cur2 = ri.payload(["a"])
        prev2 = ri.payload([f"k{i}" for i in range(ri.CAP + 1)])
        d2 = ri.diff(cur2, prev2)
        self.assertEqual(d2["state"], "truncated")
        self.assertIsNone(d2["cleared"])

    def test_duplicate_keys_block_diff(self):
        d = ri.diff(ri.payload(["a", "a"]), ri.payload(["a"]))
        self.assertEqual(d["state"], "dup_keys")
        self.assertIsNone(d["new"])

    def test_real_diff(self):
        d = ri.diff(ri.payload(["a", "b", "c"]), ri.payload(["a", "x"]))
        self.assertEqual(d["state"], "diffed")
        self.assertEqual(d["new"], ["b", "c"])
        self.assertEqual(d["cleared"], ["x"])
        self.assertEqual(d["same"], 1)

    def test_clearing_everything_is_expressible(self):
        d = ri.diff(ri.payload([]), ri.payload(["a", "b"]))
        self.assertEqual(d["state"], "diffed")
        self.assertEqual(d["new"], [])
        self.assertEqual(d["cleared"], ["a", "b"])
        self.assertEqual(d["total"], 0)


class RecordSitesTest(unittest.TestCase):
    """每一处写台账的地方都要交代逐项身份（K-20 的「加完了没有」闸）。

    为什么用静态扫而不是运行时：`check_schema.py` 的 8 个写点各要连真库才跑得到，
    等真跑才发现漏写，等于这条规约靠人记。这里只问「这个写点旁边有没有交代」，
    具体值对不对由上面那些用例和真库验收负责。

    局限（必须写出来）：窗口是 ±1500 字符，用的是文本邻近而不是 AST，所以它只能
    发现「整片没提」，发现不了「提到了但传给了别的 dict」。放宽窗口会误报，
    收紧会漏报——这条闸的定位是提醒，不是证明。
    """

    ROOT = Path(__file__).resolve().parents[1]

    WRITERS = ("scripts/check_schema.py", "scripts/collect_issues.py",
               "scripts/data_health.py", "scripts/patrol.py",
               "scripts/raise_alerts.py", "app/autodiag/ledger.py")

    # 允许「不在这里写」的站点，每条都要有理由：
    ALLOW = {
        # 这一处只把 `r["details"]` 搬进台账；规约写在 `from_values` / `from_contract`
        # 里（有专门用例：`FromValuesRedItems` 四条）。
        ("scripts/collect_issues.py", "runlog.record("),
    }

    @staticmethod
    def _is_prose(text: str, pos: int) -> bool:
        """这一处 `record(` 是注释或 docstring 里的话，不是调用。

        为什么要这层判断：`check_schema.py` 的注释里写着「与 `runlog.record(...)` 里
        那份 `ids` 同源」，`ledger.py` 的 docstring 写着「`record()` 写不进去会抛」——
        把说明文字当写点，闸就变成噪声，噪声会被关掉。
        """
        line_start = text.rfind("\n", 0, pos) + 1
        if "#" in text[line_start:pos]:
            return True
        return (text.count('"""', 0, pos) + text.count("'''", 0, pos)) % 2 == 1

    def test_each_record_site_declares_red_items(self):
        missing = []
        for rel in self.WRITERS:
            text = (self.ROOT / rel).read_text(encoding="utf-8")
            for m in re.finditer(r"record\(", text):
                if text[max(0, m.start() - 4):m.start()].endswith("def "):
                    continue                      # 定义，不是调用
                if self._is_prose(text, m.start()):
                    continue                      # 注释 / docstring 里的说明
                if (rel, "runlog.record(") in self.ALLOW and rel.endswith("collect_issues.py"):
                    continue
                lo, hi = max(0, m.start() - 1500), min(len(text), m.end() + 1500)
                window = text[lo:hi]
                if "red_items" in window or "dsred.payload" in window:
                    continue
                line = text[:m.start()].count("\n") + 1
                missing.append(f"{rel}:{line}")
        self.assertEqual(missing, [], f"这些写点没交代逐项身份：{missing}")

    def test_cap_is_documented_with_its_source(self):
        """阈值的来源必须写在常量旁边（写不出就标 TODO），否则下次没人敢动它。"""
        text = (self.ROOT / "app/ds/red_items.py").read_text(encoding="utf-8")
        head = text[:text.index("CAP = ")]
        self.assertIn("partial_unexpected_count", head)   # 一手出处
        self.assertIn("失效条件", head)                   # 什么时候这个数就不对了


if __name__ == "__main__":
    unittest.main()
