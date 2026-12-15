"""`check_gate_claims.py` 的自检：同一个受判对象被两道闸声明，必须报出来。

三件事各一条正例、一条反例：
① 撞车——同一 `实体:维度` 被两道闸声明要退 1，拆成两个维度不算；
② 转发——壳写 `delegate:<闸>#<节>`，节名对不上那道闸声明的节要退 1；
③ 节清单——聚合闸门籍里的节名要与代码里真实的节对得上，对不上要退 1。
④ 分类期——聚合闸还没门籍时，壳只提示、不判黄（否则每批都红，人会去改判据）。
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


def _gate(label: str, path: str, judges) -> dict:
    return {"label": label, "path": path, "judges": judges, "ring": 0, "deps": "none",
            "severity": "block", "owner": "docs/", "promotion": "blocking", "budget_s": 60}


AGG = _gate("聚合闸", "scripts/check_schema.py", ["db:alarm_ack", "db:data_contract"])


class GateClaimsTest(unittest.TestCase):
    GATE = "闸之间不重判：同一 judges 键被两道闸声明就退 1，拆成两个维度不算撞车"

    def _run(self, gates, unclassified=(), sections=None):
        buf = io.StringIO()
        patches = [mock.patch.object(cgc.gm, "load", return_value=(gates, list(unclassified)))]
        if sections is not None:
            patches.append(mock.patch.object(cgc, "code_sections",
                                             side_effect=lambda rel: sections.get(rel)))
        for p in patches:
            p.start()
        try:
            with redirect_stdout(buf):
                code = cgc.main()
        finally:
            for p in patches:
                p.stop()
        return code, buf.getvalue()

    def test_today_has_no_collision(self):
        gates, unclassified = cgc.gm.load()
        code, out = self._run(gates, unclassified)
        self.assertEqual(code, 0, out)
        self.assertIn("[OK]", out)
        self.assertIn("未分类 0 道", out, "P3 收口后不该再有未分类的闸")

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

    def test_aggregate_section_collides_with_a_standalone_gate(self):
        """聚合一节也是一把尺子：它和别的闸声明同一个对象，就是两把尺子。"""
        gates = [AGG, _gate("独立闸", "scripts/check_b.py", "db:alarm_ack")]
        code, out = self._run(gates)
        self.assertEqual(code, 1)
        self.assertIn("db:alarm_ack", out)

    def test_shell_delegation_is_not_collision(self):
        """薄壳声明 `delegate:<聚合闸>#<节>`：它们不判事，不算两把尺子。"""
        gates = [AGG,
                 _gate("壳甲", "scripts/check_alarm_ack.py", "delegate:check_schema#alarm_ack"),
                 _gate("壳乙", "scripts/check_data_contract.py",
                       "delegate:check_schema#data_contract")]
        code, out = self._run(gates, sections={"scripts/check_schema.py":
                                               ["alarm_ack", "data_contract"]})
        self.assertEqual(code, 0, out)
        self.assertIn("薄壳", out)

    def test_shell_to_unclassified_target_is_a_hint_not_a_fail(self):
        """聚合闸还没门籍时只提示——否则分类期每批都会红，人就会去改判据而不是补门籍。"""
        gates = [_gate("壳", "scripts/check_alarm_ack.py", "delegate:check_schema#alarm_ack")]
        code, out = self._run(gates)
        self.assertEqual(code, 0, out)
        self.assertIn("[提示]", out)

    def test_shell_pointing_at_a_section_the_gate_never_declared_is_red(self):
        gates = [AGG, _gate("壳", "scripts/check_ctx.py", "delegate:check_schema#ctx")]
        code, out = self._run(gates)
        self.assertEqual(code, 1)
        self.assertIn("没声明这一节", out)

    def test_section_list_must_match_the_code(self):
        """改了聚合闸的节名没改门籍：报出来，并点名谁多谁少。"""
        gates = [AGG, _gate("壳", "scripts/check_alarm_ack.py",
                            "delegate:check_schema#alarm_ack")]
        code, out = self._run(gates, sections={"scripts/check_schema.py":
                                               ["alarm_ack", "data_contract", "facts"]})
        self.assertEqual(code, 1)
        self.assertIn("facts", out)
        self.assertIn("与代码对不上", out)

    def test_section_list_matches_code_is_quiet(self):
        gates = [AGG]
        code, out = self._run(gates, sections={"scripts/check_schema.py":
                                               ["data_contract", "alarm_ack"]})
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
