"""`check_gate_claims.py` 的自检：同一个受判对象被两道闸声明，必须报出来。

这条闸自己只有一个判据，所以它的自检也只有两问：
① 今天的仓库里没有撞车（13 道闸各判一件事）；
② 造一个撞车，它必须退 1 并把两道闸的名字都打出来。
"""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.check_gate_claims as cgc  # noqa: E402


def _gate(label: str, path: str, judges: str) -> dict:
    return {"label": label, "path": path, "judges": judges, "ring": 0, "deps": "none",
            "severity": "block", "owner": "docs/", "promotion": "blocking", "budget_s": 60}


class GateClaimsTest(unittest.TestCase):
    GATE = "闸之间不重判：同一 judges 键被两道闸声明就退 1，拆成两个维度不算撞车"

    def _run(self, gates, unclassified=()):
        buf = io.StringIO()
        with mock.patch.object(cgc.gm, "load", return_value=(gates, list(unclassified))), \
                redirect_stdout(buf):
            code = cgc.main()
        return code, buf.getvalue()

    def test_today_has_no_collision(self):
        gates, unclassified = cgc.gm.load()
        code, out = self._run(gates, unclassified)
        self.assertEqual(code, 0, out)
        self.assertIn("[OK]", out)

    def test_collision_exits_1_and_names_both(self):
        gates = [_gate("甲闸", "scripts/check_a.py", "client_table:claimed"),
                 _gate("乙闸", "scripts/check_b.py", "client_table:claimed")]
        code, out = self._run(gates)
        self.assertEqual(code, 1)
        self.assertIn("甲闸", out)
        self.assertIn("乙闸", out)
        self.assertIn("client_table:claimed", out)

    def test_different_aspects_are_not_collision(self):
        gates = [_gate("写侧", "scripts/check_a.py", "client_table:write"),
                 _gate("读侧", "scripts/check_b.py", "client_table:read")]
        code, out = self._run(gates)
        self.assertEqual(code, 0, out)

    def test_shell_delegation_is_not_collision(self):
        """薄壳声明 `delegate:<聚合闸>#<节>`：它们不判事，不算两把尺子。"""
        gates = [_gate("聚合闸", "scripts/check_schema.py", "registry:two_ledgers"),
                 _gate("壳甲", "scripts/check_alarm_ack.py", "delegate:check_schema#alarm_ack"),
                 _gate("壳乙", "scripts/check_missing.py", "delegate:check_schema#alarm_ack")]
        code, out = self._run(gates)
        self.assertEqual(code, 0, out)
        self.assertIn("薄壳", out)

    def test_shell_to_unclassified_target_is_a_hint_not_a_fail(self):
        """聚合闸还没门籍时只提示——否则分类期每批都会红，人就会去改判据而不是补门籍。"""
        gates = [_gate("壳", "scripts/check_alarm_ack.py", "delegate:check_schema#alarm_ack")]
        code, out = self._run(gates)
        self.assertEqual(code, 0, out)
        self.assertIn("[提示]", out)


if __name__ == "__main__":
    unittest.main()
