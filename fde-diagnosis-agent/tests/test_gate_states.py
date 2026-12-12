"""红分五态：permanent / fixable / external / overdue / unregistered。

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
        "ext": {"state": "external", "why": "客户侧未给", "owner": "产线",
                "review_by": "2027-03-31"},
        "ext_stale": {"state": "external", "why": "客户侧未给", "owner": "产线",
                      "review_by": "2026-11-30"},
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
                         {"permanent": [], "fixable": [], "external": [],
                          "overdue": [], "unregistered": []})


class External(unittest.TestCase):
    """external 是「等别人」，不是「放行」：不阻断，但要能说出在等谁、什么时候复查。"""

    def test_external_is_not_blocking(self):
        g = gate_states.classify(["ext"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), [])
        self.assertEqual(g["external"][0]["owner"], "产线")

    def test_external_carries_owner_and_review_date_into_the_report(self):
        g = gate_states.classify(["ext"], _registry(), TODAY)
        self.assertEqual(g["external"][0]["review_by"], "2027-03-31")

    def test_external_past_review_date_still_does_not_block(self):
        # 2026-12-13 的教训：到期日自动变红会造出「按日历变红」的噪音。
        g = gate_states.classify(["ext_stale"], _registry(), TODAY)
        self.assertEqual(gate_states.blocking(g), [])

    def test_external_past_review_date_is_listed_as_review_due(self):
        due = gate_states.review_due(_registry(), TODAY)
        self.assertEqual([d["section"] for d in due], ["ext_stale"])
        self.assertEqual(due[0]["owner"], "产线")


class MissingRegistry(unittest.TestCase):
    def test_no_registry_means_no_exemptions(self):
        g = gate_states.classify(["anything"], {"states": {}}, TODAY)
        self.assertEqual(gate_states.blocking(g), ["anything"])


class RegistrySelfCheck(unittest.TestCase):
    def test_fixable_without_due_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "fixable", "why": "w"}}})
        self.assertTrue(any("必须有 due" in p for p in problems))

    def test_permanent_without_since_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "permanent", "why": "w"}}})
        self.assertTrue(any("必须有 since" in p for p in problems))

    def test_external_without_owner_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "external", "why": "w",
                              "review_by": "2027-03-31"}}})
        self.assertTrue(any("必须有 owner" in p for p in problems))

    def test_external_without_review_date_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "external", "why": "w", "owner": "产线"}}})
        self.assertTrue(any("必须有 review_by" in p for p in problems))

    def test_unparsable_review_date_is_a_problem(self):
        problems = gate_states.registry_problems(
            {"states": {"x": {"state": "external", "why": "w", "owner": "产线",
                              "review_by": "下个月"}}})
        self.assertTrue(any("不是日期" in p for p in problems))

    def test_repo_registry_is_valid(self):
        self.assertEqual(gate_states.registry_problems(gate_states.load()), [])

    def test_repo_registry_has_no_free_pass_without_reason(self):
        reg = gate_states.load()
        self.assertTrue(all(e.get("why") for e in reg["states"].values()))

    def test_repo_registry_has_no_due_on_non_fixable_states(self):
        # permanent / external 挂 due 就是「按日历变红」的老坑：due 只属于 fixable。
        reg = gate_states.load()
        for name, ent in reg["states"].items():
            if ent.get("state") != "fixable":
                self.assertNotIn("due", ent, f"{name} 不是 fixable 却挂了 due")


if __name__ == "__main__":
    unittest.main()
