"""契约闸 `scripts/check_ids_contract.py` 的纯函数部分（K-9）。

不连库：`audit()` 只吃台账行。连库那半截已经在真库上验过
（4824 alarm_ack → CX-106、4825 defect_fields → CX-103）。
"""

import json
import unittest
from importlib import import_module
from pathlib import Path

gate = import_module("scripts.check_ids_contract")

ROOT = Path(__file__).resolve().parents[1]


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


class FixtureTest(unittest.TestCase):
    """变异表走 `--fixture`，夹具本身不能腐坏。

    它坏掉的症状很隐蔽：变异表仍然「控制组红」，但那是因为夹具写得不对，
    不是因为闸抓到了东西——两条路都会红，证的东西完全不同。
    """

    def test_fixture_is_compliant(self):
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        red, yellow = gate.audit(rows)
        self.assertEqual((red, yellow), ([], []), "夹具必须全部合规，否则变异表证不了任何事")

    def test_fixture_covers_every_must_have(self):
        """夹具少一条 MUST_HAVE，那条判据就在闸的盲区里，而闸还是绿的。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual({r["check_id"] for r in rows}, set(gate.MUST_HAVE))

    def test_fixture_gives_only_locate(self):
        """夹具不许顺手带上旧的 `table` / `ids`：带上了，变异改了 locate 也可能绿，
        那样证的就是「旧字段还在」，不是「闸看得见 locate」。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        for r in rows:
            self.assertEqual(set(r["details"]), {"locate"}, f"{r['check_id']} 的 details 只该有 locate")

    def test_fixture_is_newest_first(self):
        """`audit()` 靠「第一次见到就是最新」判，夹具顺序必须遵守，否则测的是别人。"""
        p = ROOT / "eval" / "ids_contract_fixture.json"
        rows = json.loads(p.read_text(encoding="utf-8"))
        ids = [r["run_id"] for r in rows]
        self.assertEqual(ids, sorted(ids, reverse=True))


if __name__ == "__main__":
    unittest.main()
