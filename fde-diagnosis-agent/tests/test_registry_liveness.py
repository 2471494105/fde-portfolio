"""登记项转绿：`permanent` / `external` 的条目一旦最近一行是绿，就要有人看一眼。

成对测的理由：这条判据最大的风险是「装了但永远绿」或「把正常条目也报警」。
所以三种不该报的（仍在红、没跑过、状态不归它管）各一条，该报的两种各一条。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import check_registry_liveness as gate  # noqa: E402

NG = lambda cid: None  # noqa: E731  「没跑过」


def registry(**states):
    return {"states": states}


class StaleEntryTest(unittest.TestCase):
    def test_permanent_turns_green_is_stale(self):
        """pytest 的 XPASS 类比：本该失败却通过了，这本身是信号。"""
        stale = gate.stale_entries(
            registry(p={"state": "permanent", "why": "靶子", "since": "2026-12-13"}),
            lambda cid: ("ok", 11, "2026-12-13T10:00:00"))
        self.assertEqual([s["section"] for s in stale], ["p"])

    def test_external_turns_green_is_stale(self):
        stale = gate.stale_entries(
            registry(e={"state": "external", "why": "客户侧", "owner": "产线",
                         "review_by": "2027-03-31"}),
            lambda cid: ("ok", 12, "2026-12-13T11:00:00"))
        self.assertEqual([s["section"] for s in stale], ["e"])

    def test_still_red_is_not_stale(self):
        stale = gate.stale_entries(
            registry(p={"state": "permanent", "why": "靶子", "since": "2026-12-13"}),
            lambda cid: ("fail", 13, "2026-12-13T12:00:00"))
        self.assertEqual(stale, [])

    def test_warn_is_not_green(self):
        """`warn` 是「有违约但不拦」——它不是修好，不许算转绿。"""
        stale = gate.stale_entries(
            registry(p={"state": "permanent", "why": "靶子", "since": "2026-12-13"}),
            lambda cid: ("warn", 14, "2026-12-13T12:30:00"))
        self.assertEqual(stale, [])

    def test_unrun_is_not_stale(self):
        """没跑过是「没观测」，归 check_schema 的未测成，不是「转绿」。"""
        stale = gate.stale_entries(
            registry(p={"state": "permanent", "why": "靶子", "since": "2026-12-13"}),
            NG)
        self.assertEqual(stale, [])

    def test_fixable_is_not_watched(self):
        """fixable 有 due，过期由五态自己判红，不需要这条再报一遍。"""
        stale = gate.stale_entries(
            registry(f={"state": "fixable", "why": "可修", "due": "2026-12-20"}),
            lambda cid: ("ok", 15, "2026-12-13T13:00:00"))
        self.assertEqual(stale, [])

    def test_real_registry_has_watched_entries(self):
        from app.ds import gate_states
        reg = gate_states.load()
        watched = [n for n, e in reg["states"].items()
                   if (e.get("state") or "").strip() in gate.WATCHED]
        self.assertTrue(watched, "真登记表里连一条 permanent/external 都没有，这条判据是空的")


class MainExitTest(unittest.TestCase):
    """三个退出码：0 全红 / 1 有转绿 / 2 没看成——「没看成」不许说成「没问题」。"""

    def _patch(self, fn):
        saved = gate._db_status
        gate._db_status = fn
        self.addCleanup(setattr, gate, "_db_status", saved)

    def test_zero_when_nothing_turned_green(self):
        self._patch(lambda dsn: lambda cid: ("fail", 1, "2026-12-13"))
        self.assertEqual(gate.main([]), 0)

    def test_one_when_something_turned_green(self):
        self._patch(lambda dsn: lambda cid: ("ok", 2, "2026-12-13"))
        self.assertEqual(gate.main([]), 1)

    def test_two_when_ledger_unreadable(self):
        def boom(dsn):
            raise RuntimeError("库连不上")
        self._patch(boom)
        self.assertEqual(gate.main([]), 2)


if __name__ == "__main__":
    unittest.main()
