"""红分四态：permanent / fixable / overdue / unregistered。

这一层的价值全在「不阻断」和「该阻断时仍然阻断」这对矛盾上，
所以每条都成对测：放行的要放行，不该放行的不能借登记溜过去。
"""

from __future__ import annotations

import unittest
from datetime import date

from app.ds import gate_states


TODAY = date(2026, 12, 4)


def _registry():
    return {"states": {
        "perm": {"state": "permanent", "why": "样本设计如此", "since": "2026-12-04"},
        "ok_fix": {"state": "fixable", "why": "可修", "due": "2026-12-20"},
        "late": {"state": "fixable", "why": "可修但过期", "due": "2026-12-01"},
        "nowhy": {"state": "permanent"},
        "weird": {"state": "unknown", "why": "?"},
    }}


class Classify(unittest.TestCase):
    def test_permanent_is_not_blocking(self):
        g = gate_states.classify(["perm"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), [])

    def test_fixable_before_due_is_not_blocking(self):
        g = gate_states.classify(["ok_fix"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), [])

    def test_fixable_after_due_becomes_overdue_and_blocks(self):
        g = gate_states.classify(["late"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), ["late"])
        self.assertEqual(g["overdue"][0]["days"], 3)

    def test_unregistered_blocks(self):
        g = gate_states.classify(["surprise"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), ["surprise"])

    def test_permanent_without_why_does_not_get_a_free_pass(self):
        # 豁免必须留理由；没理由的「设计如此」按未登记处理。
        g = gate_states.classify(["nowhy"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), ["nowhy"])

    def test_unknown_state_blocks(self):
        g = gate_states.classify(["weird"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), ["weird"])

    def test_mixed_reds_split_correctly(self):
        g = gate_states.classify(["perm", "ok_fix", "late", "surprise"], _registry(), TODAY)
        self.assertEqual(len(g["permanent"]), 1)
        self.assertEqual(len(g["fixable"]), 1)
        self.assertEqual(gate_states.blocking(g), ["surprise", "late"])

    def test_green_sections_are_never_asked_about(self):
        # 只对「已经红了的节」分类；绿的节不进登记表也不需要进。
        self.assertEqual(gate_states.classify([], _registry(), TODAY),
                         {"permanent": [], "fixable": [], "overdue": [], "unregistered": []})


class MissingRegistry(unittest.TestCase):
    def test_no_registry_means_no_exemptions(self):
        g = gate_states.classify(["anything"], {"states": {}}, TODAY)
        self.assertEqual(gate_states.blocking(g), ["anything"])


class RegistrySelfCheck(unittest.TestCase):
    def test_fixable_without_due_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "fixable", "why": "w"}}})
        self.assertTrue(any("必须有 due" in p for p in problems))

    def test_repo_registry_is_valid(self):
        self.assertEqual(gate_states.registry_problems(gate_states.load()), [])

    def test_repo_registry_has_no_free_pass_without_reason(self):
        reg = gate_states.load()
        self.assertTrue(all(e.get("why") for e in reg["states"].values()))


if __name__ == "__main__":
    unittest.main()
