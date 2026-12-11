"""中控台事件单测：不连库，全用手造两次运行。

这里钉的是「要不要叫醒人」这条规则，而不是页面长什么样：
  - 同一批红再跑一次不推（seen_count 涨、推送不涨）；
  - 红行新增/消失按编号比集合，条数相等不算没变化；
  - 变绿写「复跑归零」，不写「已修复」；
  - 老台账只有条数没有编号时，标 baseline，不假装「新增 0」。
"""

from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import alerts as al  # noqa: E402

TZ = timezone(timedelta(hours=8))


def run(n, ids, status="fail"):
    return {"run_id": n, "ran_at": datetime(2026, 11, 26, 23, 0, tzinfo=TZ),
            "status": status, "red_count": len(ids) if ids is not None else n, "ids": ids}


class DiffIds(unittest.TestCase):
    def test_new_and_gone(self):
        d = al.diff_ids(["4", "5", "6"], ["4", "6", "8"])
        self.assertEqual(d["new"], ["8"])
        self.assertEqual(d["gone"], ["5"])
        self.assertEqual(d["same"], ["4", "6"])

    def test_count_equal_is_not_no_change(self):
        # 5 对 5 但换了一行：只比条数会判「没变化」，这是假绿
        d = al.diff_ids(["1", "2", "3", "4", "5"], ["1", "2", "3", "4", "9"])
        self.assertEqual(d["new"], ["9"])
        self.assertEqual(d["gone"], ["5"])


class Transition(unittest.TestCase):
    def test_first_red_from_green_notifies(self):
        out = al.plan_transition("defect_fields", run(1, []), run(2, ["4", "5"]))
        e = out["events"][0]
        self.assertTrue(e["notify"])
        self.assertEqual(e["dedup_key"], "defect_fields:red")
        self.assertEqual(e["detail"]["new_ids"], ["4", "5"])

    def test_same_rows_again_does_not_notify(self):
        out = al.plan_transition("defect_fields", run(1, ["4", "5"]), run(2, ["4", "5"]))
        e = out["events"][0]
        self.assertFalse(e["notify"], "同一批红再跑一次还推，就是刷屏")
        self.assertEqual(e["detail"]["same_count"], 2)

    def test_one_row_appears_notifies(self):
        out = al.plan_transition("defect_fields", run(1, ["4", "5"]), run(2, ["4", "5", "8"]))
        e = out["events"][0]
        self.assertTrue(e["notify"])
        self.assertEqual(e["detail"]["new_ids"], ["8"])
        self.assertIn("新增 1", e["title"])

    def test_one_row_fixed_no_notify_but_records_gone(self):
        out = al.plan_transition("defect_fields", run(1, ["4", "5"]), run(2, ["4"]))
        e = out["events"][0]
        self.assertFalse(e["notify"])
        self.assertEqual(e["detail"]["gone_ids"], ["5"])

    def test_back_to_zero_closes(self):
        out = al.plan_transition("defect_fields", run(1, ["4"]), run(2, []))
        self.assertEqual(out["events"], [])
        self.assertEqual(out["closes"][0]["dedup_key"], "defect_fields:red")
        self.assertIn("复跑归零", out["closes"][0]["reason"])
        self.assertNotIn("已修复", out["closes"][0]["reason"])

    def test_green_to_green_nothing(self):
        out = al.plan_transition("defect_fields", run(1, []), run(2, []))
        self.assertEqual(out["events"], [])
        self.assertFalse([c for c in out["closes"] if c["dedup_key"].endswith(":red")])

    def test_old_ledger_without_ids_is_baseline(self):
        # T22 之前只存条数：不能拿空集合去比，否则「新增 5」是编的
        prev = {"run_id": 1, "status": "fail", "red_count": 5, "ids": None}
        out = al.plan_transition("defect_fields", prev, run(2, ["4", "5"]))
        e = out["events"][0]
        self.assertTrue(e["detail"]["baseline"])
        self.assertTrue(e["notify"], "首次建立编号基线要推一次，之后才靠变化")
        self.assertEqual(e["detail"]["new_ids"], [])

    def test_owner_falls_back_to_unassigned(self):
        out = al.plan_transition("unknown_check", run(1, []), run(2, ["x"]))
        self.assertEqual(out["events"][0]["owner"], "待指派")

    def test_error_status_is_amber(self):
        cur = {"run_id": 2, "status": "error", "red_count": 0, "ids": [],
               "error": "连接超时", "ran_at": datetime(2026, 11, 26, tzinfo=TZ)}
        out = al.plan_transition("defect_fields", run(1, []), cur)
        self.assertEqual(out["events"][0]["severity"], "amber")
        self.assertIn("跑挂", out["events"][0]["title"])


class Silence(unittest.TestCase):
    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    def test_recent_run_not_silent(self):
        last = {"defect_fields": {"ran_at": self.now - timedelta(hours=2)}}
        self.assertEqual(al.silent_events(last, self.now, expected=["defect_fields"]), [])

    def test_stale_run_is_amber(self):
        last = {"defect_fields": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["defect_fields"])[0]
        self.assertEqual(ev["severity"], "amber")
        self.assertEqual(ev["dedup_key"], "defect_fields:silent")
        self.assertIn("30 小时", ev["title"])

    def test_never_run_counts_as_silent(self):
        ev = al.silent_events({}, self.now, expected=["defect_fields"])[0]
        self.assertIn("从没跑过", ev["title"])

    def test_bypass_never_run_checks_by_default(self):
        # 从没跑过的判据由调用方显式给 expected；不给就不编事件
        self.assertEqual(al.silent_events({}, self.now, expected=[]), [])

    def test_patrol_has_title_but_no_red_channel(self):
        """回归判据要有中文名，但**不许**从台账推红事件——它的事件由 sink 自己写。"""
        self.assertIn("autodiag_patrol", al.TITLES)
        self.assertNotIn("autodiag_patrol", al.RED_FROM_LEDGER)
        # 原来那批推红的判据一个都不能漏（漏了就是静默地不推红了）
        for cid in ("station_contract", "defect_fields", "alarm_ack", "data_contract"):
            self.assertIn(cid, al.RED_FROM_LEDGER)

    def test_patrol_silent_uses_chinese_title(self):
        last = {"autodiag_patrol": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["autodiag_patrol"])[0]
        self.assertEqual(ev["dedup_key"], "autodiag_patrol:silent")
        self.assertIn("自动诊断定期回归", ev["title"])
        self.assertNotIn("autodiag_patrol：", ev["title"], "标题不该露出裸 check_id")


class NoShift(unittest.TestCase):
    """静默分两种：在清单里是迟到了，不在清单里是**没有班次**。

    后者等多久都不会绿。把两件事压成一句话，人会一直等一个不会来的下一轮——
    `gov_alert #15 time_alignment` 就这么挂了 163 小时。
    """

    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    def test_in_schedule_says_late(self):
        last = {"freshness": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["freshness"],
                              scheduled={"freshness"})[0]
        self.assertIn("30 小时没复跑", ev["title"])
        self.assertTrue(ev["detail"]["scheduled"])

    def test_not_in_schedule_says_nobody_will_run_it(self):
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=163)}}
        ev = al.silent_events(last, self.now, expected=["time_alignment"],
                              scheduled={"freshness"})[0]
        self.assertIn("不在巡检清单里", ev["title"])
        self.assertNotIn("163 小时", ev["title"],
                         "没有班次时「多久没跑」不是重点：等到天亮也不会好")
        self.assertFalse(ev["detail"]["scheduled"])

    def test_unknown_schedule_keeps_old_wording(self):
        # 调用方没给清单时不许说「没有班次」——不知道不等于没有
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["time_alignment"])[0]
        self.assertIn("30 小时没复跑", ev["title"])
        self.assertIsNone(ev["detail"]["scheduled"])

    def test_no_shift_still_uses_chinese_title(self):
        # 两种说法都必须有中文名，不许露裸 check_id
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["time_alignment"],
                              scheduled=set())[0]
        self.assertIn("跨库时间对齐", ev["title"])
        self.assertNotIn("time_alignment：", ev["title"])

    def test_on_demand_is_not_reported_as_unmanned(self):
        """按需触发 vs 没班次：说反了会让人去查定时器，或者以为它坏了。"""
        last = {"autodiag": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["autodiag"],
                              scheduled={"freshness"},
                              on_demand={"autodiag"})[0]
        self.assertIn("按需触发", ev["title"])
        self.assertNotIn("没有任务会跑它", ev["title"])
        self.assertEqual(ev["detail"]["schedule_mode"], "on_demand")

    def test_unmanned_mode_is_explicit(self):
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=30)}}
        ev = al.silent_events(last, self.now, expected=["time_alignment"],
                              scheduled={"freshness"})[0]
        self.assertEqual(ev["detail"]["schedule_mode"], "unmanned")


class Downgrade(unittest.TestCase):
    """red → warn 也算一次变化：要通知，但只通知一次。"""

    def test_fail_to_warn_notifies_when_count_drops(self):
        prev = run(1, ["4", "5", "6", "7", "8"], status="fail")
        cur = run(2, ["4", "5", "6"], status="warn")
        e = al.plan_transition("defect_fields", prev, cur)["events"][0]
        self.assertTrue(e["notify"],
                        "3 < 5 且没有新增编号，只靠 grew 会漏掉这次降档")
        self.assertEqual(e["severity"], "amber")
        self.assertTrue(e["detail"]["downgraded"])
        self.assertEqual(e["detail"]["severity_from"], "red")
        self.assertIn("档位下调", e["title"])

    def test_warn_to_warn_does_not_notify_again(self):
        prev = run(1, ["4", "5"], status="warn")
        cur = run(2, ["4", "5"], status="warn")
        e = al.plan_transition("defect_fields", prev, cur)["events"][0]
        self.assertFalse(e["notify"], "降档只推一次，不能每轮都推")
        self.assertFalse(e["detail"]["downgraded"])

    def test_warn_to_fail_is_not_downgrade(self):
        prev = run(1, [], status="warn")
        cur = run(2, ["4"], status="fail")
        e = al.plan_transition("defect_fields", prev, cur)["events"][0]
        self.assertTrue(e["notify"])
        self.assertFalse(e["detail"]["downgraded"], "升档不是降档")


class PatrolCoverage(unittest.TestCase):
    """覆盖清单只有一个真相：`scripts/patrol.py` 的 CHECKS。

    `app/ds/coverage.py` 是它的镜像（ds 层不 import 脚本）。两份漂了，
    静默事件就会把「有班次」和「没班次」说反——而这两种说反都是静默的。
    """

    def test_scheduled_matches_patrol_checks(self):
        import importlib.util

        from app.ds.coverage import SCHEDULED_CHECK_IDS

        spec = importlib.util.spec_from_file_location(
            "patrol_under_coverage_test", ROOT / "scripts" / "patrol.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        got: set[str] = set()
        for check_id, _label, _script in mod.CHECKS:
            # 「data_contract+source_values」是一个脚本产两个 check_id
            got |= {x for x in check_id.split("+") if x}
        # 巡检最后一步跑 raise_alerts.py，它写 alert_sweep 那行台账
        got.add("alert_sweep")

        self.assertEqual(got, set(SCHEDULED_CHECK_IDS),
                         "CHECKS 加了判据而 coverage 没跟上，静默会把它说成「没有班次」")


class OwnerRefreshedOnUpdate(unittest.TestCase):
    """登记表补了责任人，**已存在的事件**也要跟着刷。

    原来只在 INSERT 写 owner：补完 `OWNERS`，`#15` 的 owner 还是「待指派」——
    页面上看起来就是"改了没生效"（实测：标题变了、责任人没变）。
    用 COALESCE 而不是直接覆盖：算出「待指派」时不写，保留库里已指过的值。
    """

    def test_update_sql_refreshes_owner(self):
        src = (ROOT / "scripts" / "raise_alerts.py").read_text(encoding="utf-8")
        self.assertIn("owner = COALESCE(%s, owner)", src,
                      "UPDATE 不带 owner，改登记表对已存在的事件无效")
        # 「待指派」不许写进去：那会把人工指过的责任人冲掉
        self.assertIn('None if (e.get("owner") or "待指派") == "待指派"', src)


class Overdue(unittest.TestCase):
    today = date(2026, 12, 10)

    def test_past_due_open_is_red(self):
        ev = al.overdue_events(
            [{"rm_no": "RM-1", "state": "open", "due_on": date(2026, 12, 3), "violation_count": 362}],
            self.today,
        )[0]
        self.assertEqual(ev["severity"], "red")
        self.assertIn("逾期 7 天", ev["title"])
        self.assertEqual(ev["dedup_key"], "RM-1:overdue")

    def test_not_due_or_closed_is_skipped(self):
        rows = [
            {"rm_no": "RM-1", "state": "open", "due_on": date(2026, 12, 20)},
            {"rm_no": "RM-2", "state": "closed", "due_on": date(2026, 11, 1)},
        ]
        self.assertEqual(al.overdue_events(rows, self.today), [])


class Summarize(unittest.TestCase):
    def test_counts_exclude_closed(self):
        s = al.summarize([
            {"state": "open", "severity": "red"},
            {"state": "acked", "severity": "amber"},
            {"state": "closed", "severity": "red"},
        ])
        self.assertEqual(s, {"open": 2, "red": 1, "amber": 1, "acked": 1})


class ManualClose(unittest.TestCase):
    """人工 `--close` 与巡检复跑归零，必须关掉同一组键。

    巡检那条路径走 `plan_transition` 的 `closes`，人工那条走 `cmd_state`。
    两条各写一遍就会漏一条，而漏的那条正是「人把红关掉了，诊断结论还 open，
    重诊断继续被 `NOT EXISTS` 挡着」——F-24 的残余。
    """

    def test_manual_close_also_archives_conclusion(self):
        self.assertEqual(
            al.close_targets("defect_fields:red"),
            ["defect_fields:red", "autodiag:defect_fields:red"],
        )

    def test_closing_a_conclusion_does_not_double_prefix(self):
        self.assertEqual(al.close_targets("autodiag:defect_fields:red"),
                         ["autodiag:defect_fields:red"])

    def test_silent_is_not_a_diagnosis_target(self):
        self.assertEqual(al.close_targets("defect_fields:silent"),
                         ["defect_fields:silent"])


if __name__ == "__main__":
    unittest.main()
