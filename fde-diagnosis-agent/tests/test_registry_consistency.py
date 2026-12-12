"""两本登记账一致性闸的负样本。

每条规则一个正例一个反例：正例绿、反例必须叫出对应那句话。
另外两条守真文件：仓库里现存的这两份账必须一致，且白名单里的理由不能是空的。
"""

from __future__ import annotations

import unittest

from scripts.check_registry_consistency import ALLOW_OBSERVER_ONLY, problems


def _states(**over):
    base = {
        "ref_integrity": {"state": "permanent", "why": "靶子", "since": "2026-12-13"},
        "station_contract": {"state": "external", "why": "客户未给",
                             "owner": "产线", "review_by": "2027-03-31"},
    }
    base.update(over)
    return {"states": base}


def _observer(**over):
    base = {
        "ref_integrity": {"ids": ["a"], "consumer": None, "due": "2027-03-31"},
        "station_contract": {"ids": ["b"], "consumer": "app/ds/issues.py#station_identity",
                             "due": "2027-03-31"},
    }
    base.update(over)
    return {"entries": base}


class Consistent(unittest.TestCase):
    def test_baseline_is_clean(self):
        self.assertEqual(problems(_states(), _observer()), [])

    def test_external_with_registered_is_clean(self):
        obs = _observer()
        obs["entries"]["station_contract"] = {"ids": ["b"], "consumer": None,
                                             "registered": {"why": "已登记"}}
        self.assertEqual(problems(_states(), obs), [])


class IdentityRules(unittest.TestCase):
    def test_state_registered_but_observer_has_no_identity(self):
        obs = _observer()
        del obs["entries"]["ref_integrity"]
        found = problems(_states(), obs)
        self.assertTrue(any("覆盖账没有身份" in p for p in found))

    def test_observer_only_section_must_be_whitelisted(self):
        obs = _observer()
        obs["entries"]["mystery"] = {"ids": [], "consumer": None, "due": "2027-03-31"}
        found = problems(_states(), obs)
        self.assertTrue(any("mystery" in p and "红账没登记" in p for p in found))

    def test_whitelisted_observer_only_section_is_clean(self):
        obs = _observer()
        for name in ALLOW_OBSERVER_ONLY:
            obs["entries"][name] = {"ids": [], "consumer": None, "due": "2027-03-31"}
        self.assertEqual(problems(_states(), obs), [])

    def test_whitelist_entries_must_explain_themselves(self):
        # 白名单是唯一能绕过规则 1 的口子，理由写不清就不该存在。
        for name, why in ALLOW_OBSERVER_ONLY.items():
            self.assertTrue(why.strip(), f"{name} 的白名单理由不能为空")


class DateRules(unittest.TestCase):
    def test_two_ledgers_must_agree_on_the_date(self):
        st = _states()
        st["states"]["station_contract"] = {"state": "external", "why": "客户未给",
                                            "owner": "产线", "review_by": "2026-12-15"}
        found = problems(st, _observer())
        self.assertTrue(any("日期不一致" in p for p in found))

    def test_due_only_on_one_side_is_allowed(self):
        obs = _observer()
        obs["entries"]["station_contract"] = {"ids": ["b"], "consumer": "c"}
        self.assertEqual(problems(_states(), obs), [])


class MappingRules(unittest.TestCase):
    def test_fixable_cannot_also_be_registered(self):
        st = _states()
        st["states"]["station_contract"] = {"state": "fixable", "why": "可修",
                                            "due": "2027-03-31"}
        obs = _observer()
        obs["entries"]["station_contract"] = {"ids": ["b"], "consumer": None,
                                              "registered": {"why": "已登记"}}
        found = problems(st, obs)
        self.assertTrue(any("两种说法并存" in p for p in found))

    def test_external_without_exit_or_registration(self):
        obs = _observer()
        obs["entries"]["station_contract"] = {"ids": ["b"], "consumer": None}
        found = problems(states_registry=_states(), observer=obs)
        self.assertTrue(any("等的人不会被叫到" in p for p in found))


class RegistrySelfCheck(unittest.TestCase):
    def test_non_fixable_with_due_is_a_problem(self):
        st = _states()
        st["states"]["ref_integrity"] = {"state": "permanent", "why": "靶子",
                                          "since": "2026-12-13", "due": "2026-12-10"}
        found = problems(st, _observer())
        self.assertTrue(any("不该有到期日" in p for p in found))

    def test_unknown_state_is_a_problem(self):
        st = _states()
        st["states"]["ref_integrity"] = {"state": "someday", "why": "?"}
        found = problems(st, _observer())
        self.assertTrue(any("不是" in p for p in found))


class RealFiles(unittest.TestCase):
    def test_repo_ledgers_are_consistent(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        st = json.loads((root / "data/mapping/gate_states.json").read_text(encoding="utf-8"))
        obs = json.loads((root / "eval/observer_expect.json").read_text(encoding="utf-8"))
        self.assertEqual(problems(st, obs), [])


if __name__ == "__main__":
    unittest.main()
