"""中控台事件单测：不连库，全用手造两次运行。

这里钉的是「要不要叫醒人」这条规则，而不是页面长什么样：
  - 同一批红再跑一次不推（seen_count 涨、推送不涨）；
  - 红行新增/消失按编号比集合，条数相等不算没变化；
  - 变绿写「复跑归零」，不写「已修复」；
  - 老台账只有条数没有编号时，标 baseline，不假装「新增 0」。
"""

from __future__ import annotations

import inspect
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import alerts as al  # noqa: E402

TZ = timezone(timedelta(hours=8))


def load_raise_alerts(name="raise_alerts_under_test"):
    """`scripts/raise_alerts.py` 里的纯函数（补推策略、关闭条件）按文件加载。

    不 `import scripts.raise_alerts`：那个脚本一进来就 `sys.path.insert` 并读 `.env`，
    测试里要的是函数，不是它的启动副作用。
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "raise_alerts.py")
    ra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ra)
    return ra


def silent_only(*args, **kwargs):
    """`al.silent_events` 现在返回 `{"events", "closes"}`——`:silent` 的关闭也归它了。

    这一层是纯适配壳，不带判断：只关心「报不报」的用例取事件那一半；
    关心「关不关」的用例（`SilentCloses`）直接调 `al.silent_events` 拿全量。
    2026-12-11 之前它返回 list，改成 dict 是因为 `#12 alert_sweep:silent` 挂了 12 天：
    关闭职责原来散在 `plan()` 的循环里，而那个循环有两处 `continue` 把它跳掉了。
    """
    return al.silent_events(*args, **kwargs)["events"]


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


class SkippedState(unittest.TestCase):
    """第五态 `skipped` 在告警层的行为（K-14）。

    它最容易出的错不是「不报」，是**报错方向**：把「没判」当成「归零」去关掉上一轮的红。
    关掉等于宣布「问题没了」，而这一轮根本没看——那是假绿，比不报更贵。
    """

    GATE = "skipped 关掉上一轮的 :red → 假绿：问题还在，页面说已恢复"

    def _skipped(self, n=2):
        row = run(n, [], status="skipped")
        row["details"] = {"not_judged": 2,
                          "notes": ["defect_logs:(表):stale", "devices:equip_no:empty"],
                          "judged": 5, "considered": 5}
        return row

    def test_skipped_is_amber_and_says_so(self):
        out = al.plan_transition("defect_fields", None, self._skipped())
        self.assertEqual(len(out["events"]), 1)
        e = out["events"][0]
        self.assertEqual((e["dedup_key"], e["severity"]), ("defect_fields:skipped", "amber"))
        self.assertIn("没判成", e["title"])
        self.assertEqual(e["detail"]["judged"], 5)      # 判了多少要带走，别只剩一句「没判」

    def test_skipped_does_not_close_a_standing_red(self):
        prev = run(1, ["4"])                            # 上一轮红着
        out = al.plan_transition("defect_fields", prev, self._skipped(2))
        keys = [c["dedup_key"] for c in out["closes"]]
        self.assertNotIn("defect_fields:red", keys, "没判成 ≠ 归零，红不许被关")

    def test_skipped_is_not_a_red_alert(self):
        out = al.plan_transition("defect_fields", None, self._skipped())
        self.assertEqual({e["severity"] for e in out["events"]}, {"amber"},
                         "没判成不是违约，不许用红")

    def test_next_verdict_closes_the_skipped_event(self):
        # 反向欠账：`:skipped` 自己也要有人关，否则一次触发就永久挂着（`:self_error` 的老坑）。
        out = al.plan_transition("defect_fields", self._skipped(1), run(2, [], status="ok"))
        keys = [c["dedup_key"] for c in out["closes"]]
        self.assertIn("defect_fields:skipped", keys)


class Silence(unittest.TestCase):
    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    def test_recent_run_not_silent(self):
        last = {"defect_fields": {"ran_at": self.now - timedelta(hours=2)}}
        self.assertEqual(silent_only(last, self.now, expected=["defect_fields"]), [])

    def test_stale_run_is_amber(self):
        last = {"defect_fields": {"ran_at": self.now - timedelta(hours=30)}}
        ev = silent_only(last, self.now, expected=["defect_fields"])[0]
        self.assertEqual(ev["severity"], "amber")
        self.assertEqual(ev["dedup_key"], "defect_fields:silent")
        self.assertIn("30 小时", ev["title"])

    def test_never_run_counts_as_silent(self):
        ev = silent_only({}, self.now, expected=["defect_fields"])[0]
        self.assertIn("从没跑过", ev["title"])

    def test_bypass_never_run_checks_by_default(self):
        # 从没跑过的判据由调用方显式给 expected；不给就不编事件
        self.assertEqual(silent_only({}, self.now, expected=[]), [])

    def test_patrol_has_title_but_no_red_channel(self):
        """回归判据要有中文名，但**不许**从台账推红事件——它的事件由 sink 自己写。"""
        self.assertIn("autodiag_patrol", al.TITLES)
        self.assertNotIn("autodiag_patrol", al.RED_FROM_LEDGER)
        # 原来那批推红的判据一个都不能漏（漏了就是静默地不推红了）
        for cid in ("station_contract", "defect_fields", "alarm_ack", "data_contract"):
            self.assertIn(cid, al.RED_FROM_LEDGER)

    def test_patrol_silent_uses_chinese_title(self):
        last = {"autodiag_patrol": {"ran_at": self.now - timedelta(hours=30)}}
        ev = silent_only(last, self.now, expected=["autodiag_patrol"])[0]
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
        ev = silent_only(last, self.now, expected=["freshness"],
                              scheduled={"freshness"})[0]
        self.assertIn("30 小时没复跑", ev["title"])
        self.assertTrue(ev["detail"]["scheduled"])

    def test_unmanned_check_is_quiet_and_does_not_self_close(self):
        """登记为「设计上没有班次」的判据：不产事件，也不自动关旧事件。

        不产事件：`time_alignment` / `data_health` 根本没有调度入口，「N 小时没复跑」
        对它不成立——那句话预设了它该跑，而下一轮不会来（`#15` 就这么涨到 171 小时，
        看起来像问题在恶化，其实是这个问题本身不成立）。
        不自动关：口径变更要人关一次、把理由写成「口径」而不是「修好了」；
        否则改一次名单就能静默抹掉一页历史，那正是「关掉=修好」。
        """
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=163)}}
        got = al.silent_events(last, self.now, expected=["time_alignment"],
                               scheduled={"freshness"},
                               unmanned={"time_alignment"})
        self.assertEqual(got["events"], [])
        self.assertEqual(got["closes"], [], "无班次的判据不许自动关旧事件")
        self.assertEqual(got["unregistered"], [])

    def test_unmanned_needs_explicit_registration(self):
        """不在清单里、也没登记无班次 = 漏登记，必须报出来。

        「谁都没登记」和「登记了没班次」看起来一样（都没人跑），处置完全相反：
        前者要去补名单，后者什么都不用做。混成一档就会把漏登记静默掉（N-12 换个入口）。
        """
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=163)}}
        got = al.silent_events(last, self.now, expected=["time_alignment"],
                               scheduled={"freshness"})
        self.assertEqual(got["events"], [])
        self.assertEqual(got["unregistered"], ["time_alignment"],
                         "漏登记被当成无班次，这条判据停了永远不会有人知道")

    def test_unregistered_summary_lists_ids_and_points_at_the_file(self):
        """汇总一条，且标题里必须带 id：人得知道去补哪几个。"""
        ev = al.unregistered_event(["time_alignment", "data_health"])
        self.assertIn("2 条判据没有登记班次", ev["title"])
        self.assertIn("time_alignment", ev["title"])
        self.assertEqual(ev["detail"]["unregistered"], ["data_health", "time_alignment"])
        self.assertEqual(ev["dedup_key"], al.UNREGISTERED_KEY)
        self.assertEqual(ev["severity"], "amber")
        self.assertIn("coverage.py", ev["detail"]["hint"])

    def test_unknown_schedule_keeps_old_wording(self):
        # 调用方没给清单时不许说「没有班次」——不知道不等于没有
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=30)}}
        ev = silent_only(last, self.now, expected=["time_alignment"])[0]
        self.assertIn("30 小时没复跑", ev["title"])
        self.assertIsNone(ev["detail"]["scheduled"])

    def test_no_shift_still_uses_chinese_title(self):
        """两种说法都必须有中文名，不许露裸 check_id（这里钉住 unregistered 那条）。"""
        ev = al.unregistered_event(["time_alignment"])
        self.assertIn("没有登记班次", ev["title"])
        self.assertNotIn("time_alignment:silent", ev["title"])

    def test_on_demand_is_recognized_but_never_reported(self):
        """按需触发 vs 没班次：说反了会让人去查定时器，或者以为它坏了。

        2026-12-11 改：on_demand **不产事件**。以前这条分支产 amber
        「按需触发，没有定时任务」，但 `raise_alerts` 的 expected 从不含 autodiag
        ——那段代码一行都没执行过。现在 expected 把它们并进来、分支里直接跳过：
        认识它、但不报，于是「以后把 autodiag 纳入监测」那天不会突然冒一条 amber。
        """
        last = {"autodiag": {"ran_at": self.now - timedelta(hours=30)}}
        got = al.silent_events(last, self.now, expected=["autodiag"],
                               scheduled={"freshness"},
                               on_demand={"autodiag"})
        self.assertEqual(got["events"], [], "按需触发的判据不该产静默事件")
        self.assertEqual(got["unregistered"], [], "它登记过，不是漏登记")
        self.assertEqual(got["closes"], [])

    def test_unmanned_mode_is_explicit(self):
        """无班次必须「登记了才算」：不传就是漏登记，不能默认成安静。"""
        last = {"time_alignment": {"ran_at": self.now - timedelta(hours=30)}}
        got = al.silent_events(last, self.now, expected=["time_alignment"],
                               scheduled={"freshness"},
                               unmanned={"time_alignment"})
        self.assertEqual(got["events"], [])
        denied = al.silent_events(last, self.now, expected=["time_alignment"],
                                  scheduled={"freshness"})
        self.assertEqual(denied["unregistered"], ["time_alignment"])


class SilentEdgeCases(unittest.TestCase):
    """静默检测自己的边界。这些分支平时不出现，一旦出现就是「它再也不叫了」。

    F-26 的教训：静默告警的失效方式不是「报错」，是「安静地少报一条」。
    所以每条边界都要有一条会红的测试，而不是等它哪天真的发生。
    """

    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    def test_future_timestamp_is_not_mistaken_for_fresh(self):
        """记录时间在未来：不许当成「刚跑过」。

        `hours < threshold` 对负数是成立的，照原样写会让这条判据的静默告警永久闭嘴。
        跨库时区错在这个项目里真发生过（`time_alignment` 就是为它立的判据），
        所以这不是防御性编程，是同一个坑的另一个入口。
        """
        last = {"freshness": {"ran_at": self.now + timedelta(hours=3)}}
        ev = silent_only(last, self.now, expected=["freshness"],
                              scheduled={"freshness"})
        self.assertEqual(len(ev), 1, "未来时间戳被当成刚跑过——静默告警永久失效")
        self.assertIn("时钟或时区不对", ev[0]["title"])
        self.assertEqual(ev[0]["detail"]["clockskew_hours"], 3.0)
        # 负的小时数留在 hours 里会被读成「提前跑了」，必须单列
        self.assertEqual(ev[0]["detail"]["hours"], -3.0)

    def test_zero_hours_is_fresh_and_threshold_is_inclusive_of_lateness(self):
        """0 小时不报，正好到阈值要报：边界写成 `<=` 会让「刚好 24 小时」漏一次。"""
        fresh = silent_only({"freshness": {"ran_at": self.now}}, self.now,
                                 expected=["freshness"], scheduled={"freshness"})
        self.assertEqual(fresh, [])
        edge = silent_only({"freshness": {"ran_at": self.now - timedelta(hours=24)}},
                                self.now, expected=["freshness"], scheduled={"freshness"})
        self.assertEqual(len(edge), 1)

    def test_schedule_mode_always_matches_title_branch(self):
        """有班次两态的 detail 与标题必须同时切：分叉了，页面和落档说的就不是一件事。

        scheduled / external 的文案不同，因为值班人要查的东西不同：前者查巡检链，
        后者查那个外部计划任务。on_demand / unmanned / unregistered 都不产 `:silent`。
        """
        cases = [
            ("freshness", {"freshness"}, set(), "scheduled", "小时没复跑"),
            # 文案不写「每日」：data_health 是每天，autodiag_patrol（开关打开时）
            # 是每小时——同一句话对着两种频率说，就有一半是错的
            ("data_health", {"freshness"}, {"data_health"}, "external", "班次在外部任务里"),
        ]
        for check_id, sched, ext, want_mode, want_title in cases:
            with self.subTest(check_id=check_id):
                ev = silent_only(
                    {check_id: {"ran_at": self.now - timedelta(hours=30)}},
                    self.now, expected=[check_id], scheduled=sched, external=ext)[0]
                self.assertEqual(ev["detail"]["schedule_mode"], want_mode)
                self.assertIn(want_title, ev["title"])
                # 两条都不许说成「没有任务会跑它」——那是 unmanned 的说法
                self.assertNotIn("没有任务会跑它", ev["title"])

    def test_external_still_closes_when_it_runs(self):
        """外部班次的判据「刚跑过」也是关闭证据——否则它绿了还得等人点。"""
        got = al.silent_events({"data_health": {"ran_at": self.now - timedelta(hours=1)}},
                               self.now, expected=["data_health"],
                               scheduled={"freshness"}, external={"data_health"})
        self.assertEqual(got["events"], [])
        self.assertEqual([c["dedup_key"] for c in got["closes"]], ["data_health:silent"])

    def test_unmanned_is_still_silent_free(self):
        """反向：unmanned 不许因为「external 会被监测」而顺手开始报。"""
        got = al.silent_events({"time_alignment": {"ran_at": self.now - timedelta(hours=60)}},
                               self.now, expected=["time_alignment"],
                               scheduled={"freshness"}, unmanned={"time_alignment"})
        self.assertEqual(got["events"], [])
        self.assertEqual(got["closes"], [], "无班次的判据不许自动关旧事件")

    def test_empty_expected_does_not_crash(self):
        """台账为空时一条都不报——但那是调用方的事，这里只保证不崩、不编事件。"""
        self.assertEqual(silent_only({}, self.now, expected=[]), [])

    def test_never_ran_and_unregistered_is_not_called_never_ran(self):
        """从没跑过 + 谁都没登记：进 unregistered，不产 `:silent`。

        说「从没跑过」会让人以为等一等就会跑——它没有班次，等不来。
        """
        got = al.silent_events({}, self.now, expected=["data_health"],
                               scheduled={"freshness"})
        self.assertEqual(got["events"], [])
        self.assertEqual(got["unregistered"], ["data_health"])


class OpenKeysFilter(unittest.TestCase):
    """关闭指令只在目标**真的开着**时才出现。

    `plan()` 是纯函数，它算的是「按推导该关」。不筛当前状态，`--dry-run` 就会每次
    打「待关 20+ 条」而实际 `UPDATE ... WHERE state<>'closed'` 只命中一两行——
    **计划说的和做的事不是一件事**。最坏的地方不是多几行字，是它会让人以为
    「这一轮关掉了十几条」，于是下次真有一批事件该关而没关时没人会注意。

    一手对照 terraform：`plan` 的第一步是 "Reads the current state of any
    already-existing remote objects"，文档专门写了 `-refresh=false` 会让 plan
    "incomplete or incorrect"。改之前那版就是 `-refresh=false` 的效果。
    """

    now = datetime(2026, 12, 11, 22, 0, tzinfo=TZ)

    @staticmethod
    def _ra():
        return load_raise_alerts("raise_alerts_openkeys")

    def _rows(self):
        return [
            {"check_id": "freshness", "run_id": 2, "ran_at": self.now - timedelta(hours=1),
             "status": "ok", "red_count": 0, "details": {"ids": []}},
            {"check_id": "freshness", "run_id": 1, "ran_at": self.now - timedelta(hours=8),
             "status": "ok", "red_count": 0, "details": {"ids": []}},
        ]

    def test_without_open_keys_nothing_is_filtered(self):
        """老调用点（不给当前状态）行为不变：该关的都列出来。"""
        _, closes, _ = self._ra().plan(self._rows(), [], self.now)
        self.assertIn("freshness:silent", {c["dedup_key"] for c in closes})

    def test_empty_open_set_drops_every_close(self):
        """库里一条都没开着：一条关闭指令都不该出——这正是「待关 21 条」的真相。"""
        _, closes, _ = self._ra().plan(self._rows(), [], self.now, open_keys=set())
        self.assertEqual(closes, [])

    def test_only_live_keys_survive(self):
        """只留命中的那个，别顺手把别的也留下。"""
        _, closes, _ = self._ra().plan(self._rows(), [], self.now,
                                       open_keys={"freshness:silent", "other:red"})
        self.assertEqual({c["dedup_key"] for c in closes}, {"freshness:silent"})

    def test_main_actually_loads_the_live_set(self):
        """接线点：`main()` 必须真去读当前开着的那批。

        漏接的后果不是崩，是过滤恒等——`--dry-run` 又变回「待关 21 条」，
        而单测全绿（因为纯函数那三条自己会传 open_keys）。
        """
        src = inspect.getsource(self._ra().main)
        self.assertIn("open_keys=load_open_keys", src)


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


class LedgerReadContract(unittest.TestCase):
    """`plan()` 的输入契约：同一个判据两行、新的在前。这条契约只写在 SQL 里。

    钉它的理由和 F-26 一样——SQL 一改，坏法不是报错，而是「某个判据从 `last`
    里消失」，于是静默检测悄悄少报一条。尤其别为了性能加 `LIMIT`：
    `ORDER BY ran_at DESC LIMIT N` 砍掉的是**最老的判据**，正好是静默最该报的那几个。
    """

    @staticmethod
    def _ra():
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "raise_alerts_ledger", ROOT / "scripts" / "raise_alerts.py")
        ra = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ra)
        return ra

    def test_reads_latest_two_per_check_without_limit(self):
        sql = self._ra().LATEST_TWO_SQL
        self.assertIn("PARTITION BY check_id", sql)
        self.assertIn("rn <= 2", sql, "plan() 只用 runs[0] 和 runs[1]，第三行起没人读")
        self.assertNotRegex(sql, r"\bLIMIT\b",
                            "LIMIT 砍的是最老的判据：它从 last 里消失，静默悄悄少报一条")
        self.assertTrue(sql.strip().endswith("rn"),
                        "结尾必须是 ORDER BY check_id, rn：同一判据两行相邻、新的在前")

    def test_tie_on_ran_at_is_broken_by_run_id(self):
        self.assertIn("run_id DESC", self._ra().LATEST_TWO_SQL,
                      "同毫秒两行时顺序不定，cur/prev 会颠倒：红变绿会被读成绿变红")

    def test_plan_treats_first_row_as_current(self):
        """行为侧：喂 [本轮, 上轮] 必须读成「从 0 到 1 新红」，而不是反过来。"""
        now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)
        rows = [
            {"check_id": "station_contract", "run_id": 2, "ran_at": now,
             "status": "fail", "red_count": 1, "details": {"ids": ["A"]}},
            {"check_id": "station_contract", "run_id": 1, "ran_at": now - timedelta(hours=1),
             "status": "ok", "red_count": 0, "details": {"ids": []}},
        ]
        events, closes, _ = self._ra().plan(rows, [], now)
        self.assertIn("station_contract:red", [e["dedup_key"] for e in events],
                      "首行是最新一轮；顺序反了会读成红变绿")
        closed = [c["dedup_key"] for c in closes]
        self.assertIn("station_contract:silent", closed, "本轮有红，静默该关")
        self.assertNotIn("station_contract:red", closed,
                         "本轮就是红的，不该去关红事件——关了说明顺序读反")


class TwoCorpusSplit(unittest.TestCase):
    """两份语料同一条判据：红事件必须分开，静默与自检必须合并。

    2026-12-13 的事故：中控台已按两列分区读台账，告警侧仍 `setdefault(check_id)`，
    于是两份语料的最新两轮被当成同一条序列的 cur/prev——A 的红会被 B 的绿关掉。
    """

    @staticmethod
    def _ra():
        return LedgerReadContract._ra()

    def test_two_datasets_get_two_red_keys(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=TZ)
        rows = [
            {"check_id": "defect_fields", "dataset": "客户A", "run_id": 3,
             "ran_at": now, "status": "fail", "red_count": 1, "details": {"ids": ["A"]}},
            {"check_id": "defect_fields", "dataset": "客户A", "run_id": 2,
             "ran_at": now - timedelta(hours=1), "status": "ok", "red_count": 0,
             "details": {"ids": []}},
            {"check_id": "defect_fields", "dataset": "客户B", "run_id": 5,
             "ran_at": now, "status": "fail", "red_count": 1, "details": {"ids": ["B"]}},
            {"check_id": "defect_fields", "dataset": "客户B", "run_id": 4,
             "ran_at": now - timedelta(hours=1), "status": "ok", "red_count": 0,
             "details": {"ids": []}},
        ]
        events, _closes, _ = self._ra().plan(rows, [], now)
        keys = [e["dedup_key"] for e in events]
        self.assertIn("defect_fields@客户A:red", keys)
        self.assertIn("defect_fields@客户B:red", keys)
        self.assertNotIn("defect_fields:red", keys, "两份语料不许挤回旧 key")

    def test_unknown_dataset_keeps_legacy_key(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=TZ)
        rows = [
            {"check_id": "defect_fields", "dataset": None, "run_id": 3, "ran_at": now,
             "status": "fail", "red_count": 1, "details": {"ids": ["A"]}},
            {"check_id": "defect_fields", "dataset": "", "run_id": 2,
             "ran_at": now - timedelta(hours=1), "status": "ok", "red_count": 0,
             "details": {"ids": []}},
        ]
        events, _c, _ = self._ra().plan(rows, [], now)
        self.assertEqual([e["dedup_key"] for e in events if e["dedup_key"].endswith(":red")],
                         ["defect_fields:red"], "未知语料要保持旧 key：否则改造会制造假关闭")

    def test_silence_stays_per_check_not_per_dataset(self):
        """静默是判据属性：「多久没跑」不因为换了一份语料就重置。"""
        now = datetime(2026, 12, 13, 12, 0, tzinfo=TZ)
        rows = [
            {"check_id": "defect_fields", "dataset": "客户A", "run_id": 3,
             "ran_at": now, "status": "fail", "red_count": 1, "details": {"ids": ["A"]}},
        ]
        _e, closes, _ = self._ra().plan(rows, [], now)
        self.assertNotIn("defect_fields@客户A:silent", [c["dedup_key"] for c in closes],
                         "静默按语料拆开会造出清单里不存在的 key，被报成从没跑过")


class PlanSilentUniverse(unittest.TestCase):
    """静默的题面是「清单 ∪ 历史」，不是「历史」。

    只用历史时，一个**从没写过台账**的判据永远进不了题面：它停一辈子也没人知道。
    这与 F-26 是同一类——坏法不是报错，是安静地少报一条。
    """

    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    @staticmethod
    def _ra():
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "raise_alerts_universe", ROOT / "scripts" / "raise_alerts.py")
        ra = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ra)
        return ra

    def _keys(self, rows=()):
        events, _, _ = self._ra().plan(list(rows), [], self.now)
        return {e["dedup_key"] for e in events}

    def _one(self, rows, key):
        events, _, _ = self._ra().plan(list(rows), [], self.now)
        hit = [e for e in events if e["dedup_key"] == key]
        self.assertEqual(len(hit), 1, f"{key} 应该正好一条，实际 {len(hit)}")
        return hit[0]

    def test_empty_ledger_still_reports_every_scheduled_check(self):
        """台账空了（库重建 / 表被删）不能变成「全绿」：该跑的一个都不能消失。"""
        keys = self._keys()
        for cid in ("freshness", "station_contract", "alert_sweep"):
            with self.subTest(check_id=cid):
                self.assertIn(f"{cid}:silent", keys)

    def test_never_run_check_says_never_ran(self):
        one = self._one([], "freshness:silent")
        self.assertIn("从没跑过", one["title"])
        self.assertEqual(one["detail"]["schedule_mode"], "scheduled")
        self.assertIsNone(one["detail"]["hours"])

    def test_on_demand_checks_are_not_in_the_universe(self):
        keys = self._keys()
        for cid in ("autodiag", "autodiag_patrol"):
            with self.subTest(check_id=cid):
                self.assertNotIn(f"{cid}:silent", keys,
                                 "按需触发本来就没班次，每轮都报会把真静默淹掉")

    def test_external_check_reports_silence_but_not_freshness_faking(self):
        """source_values 的结果不进客户事件流，但「它多久没跑」照样要说。

        更关键的是反过来那半条：它明明刚跑过，不能因为被剔出 last 而报「从没跑过」。
        """
        fresh = {"check_id": "source_values", "run_id": 1, "ran_at": self.now,
                 "status": "ok", "red_count": 0, "details": {"ids": []}}
        self.assertNotIn("source_values:silent", self._keys([fresh]),
                         "刚跑过却说从没跑过——这是假事件，比漏报更伤信任")
        stale = dict(fresh, ran_at=self.now - timedelta(hours=30), status="fail")
        one = self._one([stale], "source_values:silent")
        self.assertIn("30 小时没复跑", one["title"])

    def test_unmanned_check_produces_no_silent_event(self):
        """登记为无班次的判据（time_alignment）不再按静默报。

        变更前它产一条「不在巡检清单里，没有任务会跑它」的 amber，`#15` 就这么涨到 171 小时。
        现在是：一条不产，页面上不再有这行——但旧事件也不自动关（要人写理由）。
        """
        rows = [{"check_id": "time_alignment", "run_id": 1,
                 "ran_at": self.now - timedelta(hours=163),
                 "status": "fail", "red_count": 2, "details": {"ids": ["a", "b"]}}]
        self.assertNotIn("time_alignment:silent", self._keys(rows))
        self.assertNotIn("coverage:unregistered", self._keys(rows),
                         "time_alignment 已登记无班次，不该同时算漏登记")


class PlanSelfError(unittest.TestCase):
    """「判据自己跑挂了」这条分支早就在，但巡检崩的时候不落台账，所以从没被喂过。

    2026-12-11 补：`patrol` 在 exit >= 2 时补写一行 `status='error'`。
    这里钉住 `plan()` 真能把它变成事件，且覆盖那三种「平时不吭声」的判据——
    它们崩了才是最该响的时候。
    """

    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    @staticmethod
    def _ra():
        return load_raise_alerts("raise_alerts_self_error")

    def _row(self, cid, status="error"):
        return {"check_id": cid, "run_id": 9, "ran_at": self.now, "status": status,
                "red_count": 0, "details": {"error": "exit=2", "tail": "Traceback ..."}}

    def _keys(self, rows):
        events, _, _ = self._ra().plan(rows, [], self.now)
        return [e["dedup_key"] for e in events]

    def test_unlisted_check_reports_self_error(self):
        """freshness 故意不进事件流；它崩了，红通道看不见，这条是唯一出口。"""
        keys = self._keys([self._row("freshness")])
        self.assertIn("freshness:self_error", keys)

    def test_alert_sweep_self_error_is_not_skipped(self):
        """哨兵自己崩了必须能报：它倒了，水位就永远停在最后一次。"""
        keys = self._keys([self._row("alert_sweep")])
        self.assertIn("alert_sweep:self_error", keys,
                      "alert_sweep 的红被显式跳过，error 不能跟着一起被跳过")

    def test_external_check_self_error_is_reported(self):
        """external 说的是结果算不算客户数据；「它崩了」是运行健康，照样要报。"""
        keys = self._keys([self._row("source_values")])
        self.assertIn("source_values:self_error", keys)

    def test_title_says_it_crashed_not_that_rows_are_dirty(self):
        events, _, _ = self._ra().plan([self._row("freshness")], [], self.now)
        one = [e for e in events if e["dedup_key"] == "freshness:self_error"][0]
        self.assertIn("判据自己跑挂了", one["title"])
        self.assertEqual(one["severity"], "amber",
                         "自己跑挂了是「这几分钟没人在看」，不是「数据红了」")
        self.assertEqual(one["detail"]["error"], "exit=2")

    def test_a_green_row_is_not_a_self_error(self):
        keys = self._keys([self._row("freshness", status="ok")])
        self.assertNotIn("freshness:self_error", keys)

    def test_recovery_closes_the_self_error(self):
        """崩了 → 修好：`:self_error` 必须被关。

        原先**没有任何地方关它**：`plan_transition` 只在 error 那一支产事件，
        非 error 分支只关 `:red` / `:silent`。于是它一次触发就永久挂着——
        「修好了」显示成「还在崩」，这是假红，与「关掉=修好」同源、方向相反。
        """
        prev = {"run_id": 9, "ran_at": self.now, "status": "error", "red_count": 0}
        cur = {"run_id": 10, "ran_at": self.now, "status": "ok", "red_count": 0, "ids": []}
        keys = [c["dedup_key"] for c in al.plan_transition("freshness", prev, cur)["closes"]]
        self.assertIn("freshness:self_error", keys)

    def test_recovery_into_red_still_closes_it(self):
        """崩了 → 跑通了但真红了：它也「没在崩」，`:self_error` 照样关。

        红由 `:red` 自己说。两条并存会让人以为「同时又崩又红」，
        而实际只有一件事：判据恢复了，并且判出了红。
        """
        prev = {"run_id": 9, "ran_at": self.now, "status": "error", "red_count": 0}
        cur = {"run_id": 10, "ran_at": self.now, "status": "fail",
               "red_count": 1, "ids": ["302"]}
        out = al.plan_transition("freshness", prev, cur)
        self.assertIn("freshness:self_error", [c["dedup_key"] for c in out["closes"]])
        self.assertIn("freshness:red", [e["dedup_key"] for e in out["events"]])

    def test_a_still_crashing_check_keeps_its_event_open(self):
        """崩着的时候不许关。这是「关掉=修好」的反面闸：

        修法若把那条 close 挪到 `status == 'error'` 判断之前，这里会红。
        """
        prev = {"run_id": 9, "ran_at": self.now, "status": "error", "red_count": 0}
        cur = {"run_id": 10, "ran_at": self.now, "status": "error", "red_count": 0}
        out = al.plan_transition("freshness", prev, cur)
        self.assertNotIn("freshness:self_error", [c["dedup_key"] for c in out["closes"]])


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


class TitleOwnerCoverage(unittest.TestCase):
    """页面上的每一行都得念得出来、找得到人。

    `TITLES`/`OWNERS` 原来只是"加了就用"，没有任何闸——于是四个判据在台账里跑过、
    页面上却裸着英文 id，`#15` 挂了 163 小时没人接。这里把三份清单绑在一起：
    巡检要跑的、按需跑的都必须在两张表里登记；从台账推红事件的必须有中文名。
    """

    def test_scheduled_checks_have_title_and_owner(self):
        from app.ds.coverage import SCHEDULED_CHECK_IDS

        self.assertFalse(SCHEDULED_CHECK_IDS - set(al.TITLES),
                         "巡检在跑却没中文名：页面会显示裸 check_id")
        self.assertFalse(SCHEDULED_CHECK_IDS - set(al.OWNERS),
                         "巡检在跑却没责任人：页面会显示「待指派」")

    def test_on_demand_checks_have_title_and_owner(self):
        from app.ds.coverage import ON_DEMAND_CHECK_IDS

        self.assertFalse(ON_DEMAND_CHECK_IDS - set(al.TITLES))
        self.assertFalse(ON_DEMAND_CHECK_IDS - set(al.OWNERS))

    def test_red_channel_has_title(self):
        self.assertFalse(al.RED_FROM_LEDGER - set(al.TITLES))

    def test_ledger_ids_seen_in_production_are_registered(self):
        """这四个是 2026-12-11 实测台账里出现过、且不属于上面任何一份清单的。

        写死清单是脆的，但它钉的正是漏洞所在：`time_alignment`（`check_schema` 子命令）、
        `data_health`（独立脚本）不在巡检里，`freshness`/`ref_integrity` 在巡检里但没登记。
        新判据上线时如果只写进 CHECKS、没写进 TITLES，`scheduled` 那条会先红。
        """
        for cid in ("time_alignment", "data_health", "freshness", "ref_integrity"):
            self.assertIn(cid, al.TITLES, f"{cid} 缺中文名，页面会显示裸 id")
            self.assertNotEqual(al.OWNERS.get(cid), None, f"{cid} 缺责任人")

    def test_titles_have_no_orphan_keys(self):
        """反向：登记了、但没有任何路径会产生这个 id —— 死键。

        为什么需要这一条（2026-12-12）：上面三条闸只查「真 id 有没有登记」，
        没人查「登记了的是不是真 id」。于是 `TITLES` 里躺着 `value_domain` ——
        那是 `app/ds/value_domain.py` 的**模块名**，不是 check_id（真 id 是
        `source_values`，同一个脚本产出的另一个 id）。台账 441 行、`gov_alert` 9 个 id，
        全都不叫 `value_domain`。

        死键不是无害的：它让人以为「值域判据已经在这一层有名字了」，
        而真正出问题时页面走的是 `source_values` 那条。查了一下午才查出自己按模块名
        去对 check_id —— 闸不查这一半，这一半就只能靠人记得。

        `PLANNED` 是有注释说明的预留（等接线），与死键的区别只在于「说没说自己还没接线」。
        """
        from app.ds.coverage import (EXTERNAL_SCHEDULED_CHECK_IDS, ON_DEMAND_CHECK_IDS,
                                     SCHEDULED_CHECK_IDS, UNMANNED_CHECK_IDS)

        live = (set(SCHEDULED_CHECK_IDS) | set(ON_DEMAND_CHECK_IDS)
                | set(UNMANNED_CHECK_IDS) | set(EXTERNAL_SCHEDULED_CHECK_IDS))
        # alerts.py TITLES 里那条注释写明了「判据在 app/ds/checks.py，从未进过巡检与台账」。
        planned = {"work_order_state_stage_conflict"}

        orphans = set(al.TITLES) - live - planned
        self.assertFalse(orphans, "这些 key 没有任何路径会产生事件，是死键：%s" % sorted(orphans))
        self.assertFalse(set(al.OWNERS) - live - planned,
                         "OWNERS 里有死键：%s" % sorted(set(al.OWNERS) - live - planned))


# ---------------------------------------------------------------- upsert 的行为测试
# 前面那些测的是纯函数（要不要推、标题怎么写）。这一段测**真的写进库的那条 SQL**：
# 纯函数全对、写库那一步把参数接错，页面上照样是错的——而且看起来一切正常。

class _FakeCursor:
    def __init__(self, log, find_hit):
        self.log = log
        self.find_hit = find_hit
        self._queue: list = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        self.rowcount = 1
        self._queue = []
        if "SELECT alert_id, state" in sql:
            self._queue = [self.find_hit] if self.find_hit else []
        elif "RETURNING alert_id" in sql:
            self._queue = [{"alert_id": 101}]
        return self

    def fetchone(self):
        return self._queue.pop(0) if self._queue else None


class _FakeConn:
    def __init__(self, log, find_hit):
        self.log = log
        self.find_hit = find_hit

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _FakeCursor(self.log, self.find_hit)


class UpsertWritesOwnerAndCascade(unittest.TestCase):
    """写库那一步：owner 要跟着刷，级联关闭要钉 check_id。

    这两条原来只有源码字符串闸，**拼对了却把参数接错**它照样绿。
    这里用假连接把 `upsert` 真跑一遍，看它到底把什么参数递给了 psycopg。
    """

    now = datetime(2026, 12, 11, 12, 0, tzinfo=TZ)

    def _run(self, owner="数据管理员", find_hit=None):
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location(
            "raise_alerts_under_test", ROOT / "scripts" / "raise_alerts.py")
        ra = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ra)

        log: list = []
        event = {
            "dedup_key": "time_alignment:silent", "check_id": "time_alignment",
            "kind": "check_silent", "severity": "amber",
            "title": "跨库时间对齐（…）：不在巡检清单里，没有任务会跑它",
            "detail": {"hours": 163.0, "schedule_mode": "unmanned"},
            "owner": owner, "notify": True,
        }
        closes = [{"dedup_key": "station_contract:red", "reason": "复跑归零（0 行违约，未经人工声明）"}]
        hit = {"alert_id": 15, "state": "open", "seen_count": 3, "detail": {}}
        with mock.patch("psycopg.connect", return_value=_FakeConn(log, hit if find_hit is None else find_hit)):
            ra.upsert("dsn", [event], closes, self.now)
        return log, ra

    def test_update_writes_owner_when_registry_knows_it(self):
        log, _ = self._run(owner="数据管理员")
        upd = [(s, p) for s, p in log if "owner = COALESCE" in s]
        self.assertEqual(len(upd), 1, "更新分支没写 owner：改登记表对已存在的事件无效")
        # (now, title, severity, detail, owner, alert_id)
        self.assertEqual(upd[0][1][4], "数据管理员",
                         "owner 参数没接上：登记表有名字，库里还是「待指派」")

    def test_update_does_not_overwrite_with_unassigned(self):
        log, _ = self._run(owner=None)
        upd = [(s, p) for s, p in log if "owner = COALESCE" in s]
        self.assertIsNone(upd[0][1][4],
                          "算出「待指派」要传 NULL，否则会把人工指过的责任人冲掉")

    def test_cascade_close_pins_check_id(self):
        log, ra = self._run()
        cascade = [(s, p) for s, p in log if "check_id = %s" in s and "state = 'closed'" in s]
        self.assertEqual(len(cascade), 1,
                         "级联关闭的 SQL 没有 check_id：前缀写错一个字符就会关到别人")
        self.assertEqual(cascade[0][1][-1], ra.al.AUTODIAG_CHECK_ID,
                         "check_id 参数不是 autodiag，等于没钉")

    def test_own_close_does_not_pin_check_id(self):
        """关原事件那条**不能**钉 autodiag：它的 check_id 是判据名。"""
        log, _ = self._run()
        owned = [(s, p) for s, p in log if "state = 'closed'" in s and "check_id = %s" not in s]
        self.assertEqual(len(owned), 1, "原事件的关闭被误加了 check_id，会一条都关不掉")


class DeliveryWatch(unittest.TestCase):
    """哨兵自己发不出消息要单独报：连续两轮 fail 才叫人。

    依据：`AlertmanagerFailedToSendAlerts` 是「失败率 > 1% 且 `for: 5m`」，
    不是「一次失败就报」。本项目 30 分钟一批，2 轮 = 60 分钟，已比它宽 12 倍。
    单轮 fail 交给 `needs_redelivery` 补推——第六刀立的规矩，不能被这一支推翻。
    """

    now = datetime(2026, 12, 11, 12, 0, tzinfo=TZ)

    @classmethod
    def _row(cls, status, *, run_id=1, minutes_ago=0, channel="feishu", error=None):
        return {"check_id": "alert_sweep", "run_id": run_id, "status": status,
                "ran_at": cls.now - timedelta(minutes=minutes_ago),
                "red_count": 0,
                "details": {"channel": channel, "error": error}}

    def test_two_failed_rounds_raise_one_amber(self):
        out = al.delivery_events([self._row("fail"), self._row("fail", minutes_ago=30)])
        self.assertEqual(len(out["events"]), 1)
        ev = out["events"][0]
        self.assertEqual(ev["dedup_key"], "alert_sweep:delivery")
        self.assertEqual(ev["severity"], "amber")
        self.assertIn("连续 2 轮", ev["title"])
        self.assertIn("feishu", ev["title"])
        self.assertEqual(out["closes"], [])

    def test_a_single_failure_is_left_to_redelivery(self):
        """一次抖动交给补推，不叫人。"""
        out = al.delivery_events([self._row("fail"), self._row("ok", minutes_ago=30)])
        self.assertEqual(out, {"events": [], "closes": []})

    def test_first_ever_run_failing_is_not_enough(self):
        """只有一轮记录时没有「连续」可言。"""
        out = al.delivery_events([self._row("fail")])
        self.assertEqual(out, {"events": [], "closes": []})

    def test_recovery_closes(self):
        out = al.delivery_events([self._row("ok"), self._row("fail", minutes_ago=30)])
        self.assertEqual(out["events"], [])
        self.assertEqual([c["dedup_key"] for c in out["closes"]], ["alert_sweep:delivery"])
        self.assertIn("已恢复", out["closes"][0]["reason"])

    def test_plan_wires_it(self):
        """接线点：`plan()` 对 `alert_sweep` 整条 continue，这一支必须自己接上。"""
        ra = load_raise_alerts("raise_alerts_delivery")
        rows = [self._row("fail", run_id=2), self._row("fail", run_id=1, minutes_ago=30)]
        events, _closes, _summary = ra.plan(rows, [], self.now)
        self.assertIn("alert_sweep:delivery", [e["dedup_key"] for e in events])


class Overdue(unittest.TestCase):
    today = date(2026, 12, 10)

    def test_past_due_open_is_red(self):
        ev = al.overdue_events(
            [{"rm_no": "RM-1", "state": "open", "due_on": date(2026, 12, 3), "violation_count": 362}],
            self.today,
        )["events"][0]
        self.assertEqual(ev["severity"], "red")
        self.assertIn("逾期 7 天", ev["title"])
        self.assertEqual(ev["dedup_key"], "RM-1:overdue")

    def test_not_due_or_closed_is_skipped(self):
        rows = [
            {"rm_no": "RM-1", "state": "open", "due_on": date(2026, 12, 20)},
            {"rm_no": "RM-2", "state": "closed", "due_on": date(2026, 11, 1)},
        ]
        out = al.overdue_events(rows, self.today)
        self.assertEqual(out["events"], [])
        # 不产事件**不等于什么都不说**：这两张单如果曾经开着，这一轮要关掉。
        self.assertEqual(sorted(c["dedup_key"] for c in out["closes"]),
                         ["RM-1:overdue", "RM-2:overdue"])

    def test_close_reason_distinguishes_why(self):
        """三种理由不能写成同一句——「结案」和「改期」是两件事。"""
        rows = [
            {"rm_no": "RM-1", "state": "done", "due_on": date(2026, 11, 1)},
            {"rm_no": "RM-2", "state": "open", "due_on": date(2026, 12, 20)},
            {"rm_no": "RM-3", "state": "open", "due_on": None},
        ]
        reasons = {c["dedup_key"]: c["reason"]
                   for c in al.overdue_events(rows, self.today)["closes"]}
        self.assertIn("已结案", reasons["RM-1:overdue"])
        self.assertIn("还没到", reasons["RM-2:overdue"])
        self.assertIn("没有到期日", reasons["RM-3:overdue"])

    def test_vanished_order_is_closed_from_previous(self):
        """单子被删掉时 `orders` 里看不到它，只能拿上一轮开着的集合减出来。"""
        out = al.overdue_events([], self.today, previous=["RM-9:overdue"])
        self.assertEqual(out["events"], [])
        self.assertEqual([c["dedup_key"] for c in out["closes"]], ["RM-9:overdue"])
        self.assertIn("消失", out["closes"][0]["reason"])

    def test_vanished_but_still_overdue_is_not_closed(self):
        """还在逾期的那张不许因为「在 previous 里」被顺手关掉。"""
        rows = [{"rm_no": "RM-9", "state": "open", "due_on": date(2026, 12, 1)}]
        out = al.overdue_events(rows, self.today, previous=["RM-9:overdue"])
        self.assertEqual([e["dedup_key"] for e in out["events"]], ["RM-9:overdue"])
        self.assertEqual(out["closes"], [])

    def test_plan_passes_open_order_keys_through(self):
        """`plan()` 必须把库里开着的逾期事件喂进去，否则「消失」那一支永远空转。"""
        ra = load_raise_alerts("raise_alerts_plan_order")
        now = datetime(2026, 12, 10, 12, 0, tzinfo=TZ)
        _events, closes, _summary = ra.plan([], [], now,
                                            open_order_keys=["RM-9:overdue"])
        self.assertIn("RM-9:overdue", [c["dedup_key"] for c in closes])


class SummaryCountsDeduped(unittest.TestCase):
    """顶部那行数字必须与真正写进库的条数一致。"""

    now = datetime(2026, 12, 10, 12, 0, tzinfo=TZ)

    def test_self_error_counted_once(self):
        """`:self_error` 会被红通道和 error 扫描各产一次——汇总不许把它说成两条。

        它同时钉住 `plan()` 的返回：`events` 已去重，`summary` 用的必须是同一份。
        """
        ra = load_raise_alerts("raise_alerts_summary_dedup")
        rows = [{"check_id": "station_contract", "run_id": 1, "ran_at": self.now,
                 "status": "error", "red_count": 0, "details": {}}]
        events, _closes, summary = ra.plan(rows, [], self.now)
        keys = [e["dedup_key"] for e in events]
        self.assertEqual(keys.count("station_contract:self_error"), 1, "去重失效")
        self.assertEqual(summary["open"], len(events),
                         "汇总用了去重前的那份，数字会比实际写库的条数多")
        self.assertEqual(summary["red"] + summary["amber"], summary["open"])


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


class SilentCloses(unittest.TestCase):
    """`:silent` 谁关：2026-12-11 从 `plan_transition` 挪到 `silent_events`。

    挪之前 `#12 alert_sweep:silent` 挂了 12 天——`seen_count` 冻在 1，而那条判据
    每小时都在跑（台账 25 分钟前刚有一行 `status=ok`）。原因是 `plan()` 为了跳过
    `alert_sweep` 自指的 `:red` 整条 `continue`，把 `:silent` 的关闭一起跳掉了。
    **假红和假绿一样：事件与实况脱节。**

    为什么归 `silent_events`：只有它知道「这道判据在跑」——那件事的定义就是
    `0 <= hours < threshold` 那一行。`plan_transition` 一个判据一个判据地看，
    看不见别的判据跑没跑。
    """

    now = datetime(2026, 11, 26, 23, 0, tzinfo=TZ)

    def _closes(self, last_runs, **kw):
        return [c["dedup_key"] for c in al.silent_events(last_runs, self.now, **kw)["closes"]]

    def test_a_recent_run_closes_its_silent(self):
        out = al.silent_events({"defect_fields": {"ran_at": self.now - timedelta(hours=1)}},
                               self.now, expected=["defect_fields"])
        self.assertEqual(out["events"], [], "刚跑过不该报静默")
        self.assertEqual([c["dedup_key"] for c in out["closes"]], ["defect_fields:silent"])
        self.assertIn("1.0 小时前", out["closes"][0]["reason"],
                      "理由里要写证据，不能只说「已恢复」")

    def test_alert_sweep_closing_is_not_skipped(self):
        """#12 的直接闸：哨兵每小时都在跑，它的 `:silent` 必须能被关掉。"""
        self.assertIn(
            "alert_sweep:silent",
            self._closes({"alert_sweep": {"ran_at": self.now - timedelta(minutes=25)}},
                         expected=["alert_sweep"], scheduled=["alert_sweep"]))

    def test_never_run_produces_no_close(self):
        """没有本轮记录，就没有「它跑通了」的证据——不许据此关单。"""
        out = al.silent_events({}, self.now, expected=["defect_fields"])
        self.assertEqual(out["closes"], [])
        self.assertEqual(len(out["events"]), 1)

    def test_unmanned_check_is_never_auto_closed(self):
        """没班次的判据等多久都不会绿；关掉它等于替它撒谎（#15 那条不能这样「变好」）。"""
        self.assertEqual(self._closes({}, expected=["time_alignment"],
                                      scheduled=["defect_fields"]), [])

    def test_future_timestamp_does_not_close(self):
        """记录在未来不是「刚跑过」——它连「跑过」都算不上。"""
        self.assertEqual(self._closes({"defect_fields": {"ran_at": self.now + timedelta(hours=3)}},
                                      expected=["defect_fields"]), [])

    def test_plan_closes_alert_sweep_silent_when_it_just_ran(self):
        """同一条走 `plan()` 的真实路径：两处 `continue` 都不许再吃掉这个关闭。"""
        ra = load_raise_alerts("raise_alerts_plan_silent")
        rows = [{"check_id": "alert_sweep", "run_id": 1,
                 "ran_at": self.now - timedelta(minutes=20),
                 "status": "ok", "red_count": 0, "details": {}}]
        _events, closes, _summary = ra.plan(rows, [], self.now)
        self.assertIn("alert_sweep:silent", [c["dedup_key"] for c in closes])


class RedeliveryPolicy(unittest.TestCase):
    """`owed` 只认 `deferred` 的时候，「推失败」等于「永久不推」。

    2026-12-11 发现：通道抖动一次 → `_mark_delivery` 在事件上写 `ok: False`
    → 下一轮 `is_new=False`、`new_ids` 空 → 不推；红消了 → 事件被关，更不推。
    页面上事件还在、`delivery.ok=false` 也留着，但**通知链路断了就断了**，
    页面没人盯的时候没人知道。这和「静默窗口压住必须补推」是同一个要求的两半：
    被压住的不许丢，推失败的也不许丢。
    """

    def setUp(self):
        self.ra = load_raise_alerts("raise_alerts_redelivery")

    def test_never_sent_is_not_owed(self):
        self.assertFalse(self.ra.needs_redelivery(None))
        self.assertFalse(self.ra.needs_redelivery({}))

    def test_delivered_is_not_owed(self):
        self.assertFalse(self.ra.needs_redelivery(
            {"channel": "feishu", "ok": True, "error": None}))

    def test_deferred_by_quiet_window_is_owed(self):
        self.assertTrue(self.ra.needs_redelivery({"deferred": "22:00-08:00", "ok": False}))

    def test_failed_delivery_is_owed(self):
        """改前必红：老代码只看 `deferred`，这里会是 False，于是失败一次就永远不补。"""
        self.assertTrue(self.ra.needs_redelivery(
            {"channel": "feishu", "ok": False, "error": "URLError: timed out"}))

    def test_success_clears_the_debt(self):
        """补推成功后写 `ok: True`，不许每轮重复推（刷屏等于没有告警）。"""
        self.assertFalse(self.ra.needs_redelivery({"channel": "feishu", "ok": True}))

    def test_only_real_false_counts(self):
        """只认布尔 `False`。字符串 `"false"` 是脏数据，不拿它当「没送到」的理由去重推。"""
        self.assertFalse(self.ra.needs_redelivery({"channel": "feishu", "ok": "false"}))


if __name__ == "__main__":
    unittest.main()
