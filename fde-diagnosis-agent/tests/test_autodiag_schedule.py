"""定时自动诊断的开关：常态关闭；一旦打开，停摆必须真能报出来。

这一组测试钉的是三件事：
1. 未设/空 → off（常态），且**只认 on/off**，写错不许静默当 off；
2. 开关只挪 `autodiag_patrol` 一个 id，事件模式的 `autodiag` 不动；
3. 打开之后它真的进静默检测——不是"改了个清单看着更像回事"。
"""

import unittest
from datetime import datetime

from app.autodiag import patrol, schedule
from app.ds import alerts


class Parse(unittest.TestCase):
    def test_missing_or_blank_is_off(self):
        for raw in (None, "", "   "):
            self.assertEqual(schedule.parse(raw), schedule.OFF)

    def test_on_and_off_accepted_case_insensitively(self):
        self.assertEqual(schedule.parse(" On "), schedule.ON)
        self.assertEqual(schedule.parse("OFF"), schedule.OFF)

    def test_typo_raises_instead_of_silently_off(self):
        # 写成 true/1/yes 的人以为自己打开了。静默当 off 会让日志天天 [skip]，
        # 而"以为是开的"是最难查的一种假象——所以这里必须抛。
        for raw in ("true", "1", "yes", "enable"):
            with self.assertRaises(ValueError):
                schedule.parse(raw)


class State(unittest.TestCase):
    """两套解析：`parse` 抛给定时入口，`state` 不抛给中控台。"""

    def test_on_has_no_problem(self):
        self.assertEqual(schedule.state("on"), ("on", None))

    def test_missing_is_off_without_problem(self):
        self.assertEqual(schedule.state(None), ("off", None))

    def test_typo_is_off_with_problem_instead_of_raising(self):
        # 2026-12-12 实测：=true 时 raise_alerts 崩在 modes() 的 ValueError 上，
        # 全部判据的告警扫描一起停摆。配置错误要让原因可见，不能打掉主链路。
        st, prob = schedule.state("true")
        self.assertEqual(st, "off")
        self.assertIn(schedule.ENV_KEY, prob)

    def test_is_on_typo_is_false(self):
        self.assertFalse(schedule.is_on("true"))

    def test_modes_with_typo_equals_off(self):
        self.assertEqual(schedule.modes("true"), schedule.modes(""))


class Modes(unittest.TestCase):
    def test_off_keeps_patrol_on_demand(self):
        demand, ext = schedule.modes(None)
        self.assertIn(schedule.PATROL_CHECK_ID, demand)
        self.assertNotIn(schedule.PATROL_CHECK_ID, ext)

    def test_on_moves_patrol_into_external(self):
        # 有了计划任务就"有班次"，留在按需里等于刚接上监测又自己摘掉
        demand, ext = schedule.modes("on")
        self.assertNotIn(schedule.PATROL_CHECK_ID, demand)
        self.assertIn(schedule.PATROL_CHECK_ID, ext)

    def test_event_mode_never_moves(self):
        # 开关只管定时入口；`autodiag`（事件模式）没有定时任务，必须留在按需
        demand, ext = schedule.modes("on")
        self.assertIn("autodiag", demand)
        self.assertNotIn("autodiag", ext)

    def test_external_data_health_survives_both_states(self):
        for raw in (None, "on"):
            _, ext = schedule.modes(raw)
            self.assertIn("data_health", ext)

    def test_patrol_id_matches_the_real_check_id(self):
        # 字面量在这里，真值在 patrol.CHECK_ID；两边漂了就红，不靠注释记住
        self.assertEqual(schedule.PATROL_CHECK_ID, patrol.CHECK_ID)


class SilentWiring(unittest.TestCase):
    """打开开关后停摆要报；关着时按设计不报。"""

    NOW = datetime(2026, 12, 12, 18, 0)
    LAST = {schedule.PATROL_CHECK_ID: {"ran_at": datetime(2026, 12, 11, 12, 0)}}  # 30 小时前

    def _run(self, raw):
        demand, ext = schedule.modes(raw)
        return alerts.silent_events(
            dict(self.LAST), self.NOW,
            expected=[schedule.PATROL_CHECK_ID],
            scheduled=set(), on_demand=demand, external=ext, unmanned=set(),
        )

    def test_on_and_stale_reports(self):
        got = self._run("on")
        self.assertEqual(len(got["events"]), 1)
        self.assertEqual(got["events"][0]["dedup_key"], f"{schedule.PATROL_CHECK_ID}:silent")
        # 文案必须指去外部任务：说"没复跑"会让人去查巡检，而巡检没坏
        self.assertIn("班次在外部任务里", got["events"][0]["title"])
        self.assertEqual(got["events"][0]["detail"]["schedule_mode"], "external")

    def test_off_and_stale_stays_silent_by_design(self):
        got = self._run(None)
        self.assertEqual(got["events"], [])
        self.assertEqual(got["unregistered"], [])

    def test_on_and_recent_closes_the_old_alert(self):
        # 开关打开后跑过一轮：`:silent` 要被关掉，否则灯一直挂着（#12 那一类假绿的反面）
        demand, ext = schedule.modes("on")
        got = alerts.silent_events(
            {schedule.PATROL_CHECK_ID: {"ran_at": datetime(2026, 12, 12, 17, 0)}}, self.NOW,
            expected=[schedule.PATROL_CHECK_ID],
            scheduled=set(), on_demand=demand, external=ext, unmanned=set(),
        )
        self.assertEqual(got["events"], [])
        self.assertEqual([c["dedup_key"] for c in got["closes"]],
                         [f"{schedule.PATROL_CHECK_ID}:silent"])


if __name__ == "__main__":
    unittest.main()
