"""契约闸 `scripts/check_ids_contract.py` 的纯函数部分（K-9）。

不连库：`audit()` 只吃台账行。连库那半截已经在真库上验过
（4824 alarm_ack → CX-106、4825 defect_fields → CX-103）。
"""

import unittest
from importlib import import_module

gate = import_module("scripts.check_ids_contract")


def row(run_id, check_id, details):
    return {"run_id": run_id, "check_id": check_id, "details": details}


class AuditTest(unittest.TestCase):
    def test_must_have_without_locate_is_red(self):
        red, yellow = gate.audit([row(1, "alarm_ack", {"ids": ["alarm:3"]})])
        self.assertEqual(len(red), 1)
        self.assertIn("alarm_ack", red[0])
        self.assertEqual(yellow, [])

    def test_other_check_without_locate_is_yellow(self):
        red, yellow = gate.audit([row(1, "source_schema", {"ids": []})])
        self.assertEqual(red, [])
        self.assertEqual(yellow, ["source_schema"])

    def test_broken_locate_is_red_even_if_not_must_have(self):
        red, _ = gate.audit([row(1, "someone", {"locate": [{"table": "no_schema", "pk": 1}]})])
        self.assertEqual(len(red), 1)
        self.assertIn("不是两段式", red[0])

    def test_compliant_locate_is_green(self):
        red, yellow = gate.audit(
            [row(1, "alarm_ack", {"locate": [{"table": "public.biz_alarm", "pk": 3}]})]
        )
        self.assertEqual((red, yellow), ([], []))

    def test_only_latest_per_check_is_judged(self):
        """历史那条写在契约之前，不许拿它判红——回填等于改写历史。"""
        rows = [
            row(2, "alarm_ack", {"locate": [{"table": "public.biz_alarm", "pk": 3}]}),
            row(1, "alarm_ack", {"table": "biz_alarm", "ids": ["alarm:3"]}),
        ]
        red, yellow = gate.audit(rows)
        self.assertEqual((red, yellow), ([], []))

    def test_strict_turns_yellow_into_red(self):
        red, yellow = gate.audit([row(1, "source_schema", {})], strict=True)
        self.assertEqual(len(red), 1)
        self.assertEqual(yellow, [])


if __name__ == "__main__":
    unittest.main()
