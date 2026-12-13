# -*- coding: utf-8 -*-
"""班次归属闸自己的测试。

为什么值得单独测：这道闸守的是「一条判据停了会不会有人知道」，而它自己的失效方式
同样是「安静地少查一条」——比如理由长度检查写成 `> 0`（空字符串也过），
或者第 4 条连不上库时 `return 0`（跑不了当成绿）。这两种在页面上都不响。
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import coverage  # noqa: E402

TZ = timezone.utc


def load_gate(name="check_coverage_declared_under_test"):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "check_coverage_declared.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_raise_alerts(name="raise_alerts_coverage"):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "raise_alerts.py")
    ra = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ra)
    return ra


LONG = "这是一条足够长的理由，说清了为什么这条判据设计上没有班次，而不是忘记排班。" * 1


class StaticChecks(unittest.TestCase):
    """不连库就能查的三条。"""

    def setUp(self):
        self.g = load_gate()

    def test_clean_declaration_passes(self):
        errs = self.g.static_errors(
            sched={"a"}, demand={"b"}, unman={"c"},
            reasons={"c": LONG})
        self.assertEqual(errs, [])

    def test_overlap_is_red(self):
        """一个 id 同时进两个清单：`_mode_of` 的先后顺序就成了唯一的真相。"""
        errs = self.g.static_errors(
            sched={"a", "b"}, demand={"b"}, unman=set(), reasons={})
        self.assertTrue(any("SCHEDULED 与 ON_DEMAND 都登记了" in e for e in errs), errs)
        self.assertTrue(any("b" in e for e in errs))

    def test_unmanned_without_reason_is_red(self):
        errs = self.g.static_errors(
            sched=set(), demand=set(), unman={"c", "d"}, reasons={"c": LONG})
        self.assertTrue(any("没有理由" in e and "d" in e for e in errs), errs)

    def test_reason_only_in_dict_is_red(self):
        """理由表里有、名单里没有：下一步有人照着理由表去查，查不到那条判据。"""
        errs = self.g.static_errors(
            sched=set(), demand=set(), unman={"c"}, reasons={"c": LONG, "d": LONG})
        self.assertTrue(any("不在 UNMANNED 里" in e and "d" in e for e in errs), errs)

    def test_short_reason_is_red(self):
        """「暂不接」「不排班」这种理由等于没写：进表就是关掉一条监测。"""
        errs = self.g.static_errors(
            sched=set(), demand=set(), unman={"c"}, reasons={"c": "暂不接"})
        self.assertTrue(any("下限" in e for e in errs), errs)

    def test_whitespace_does_not_count_towards_length(self):
        """换个行、多打几个空格不算写了理由。"""
        errs = self.g.static_errors(
            sched=set(), demand=set(), unman={"c"},
            reasons={"c": "暂  不\n接\n" + " " * 80})
        self.assertTrue(any("下限" in e for e in errs), errs)

    def test_real_repo_declaration_is_clean(self):
        """仓库里那份真的声明必须过——闸红了先看代码，别看闸。"""
        self.assertEqual(self.g.static_errors(), [])


class Coverage(unittest.TestCase):
    def setUp(self):
        self.g = load_gate()

    def test_orphan_in_ledger_is_red(self):
        errs = self.g.coverage_errors({"a", "brand_new_thing"},
                                      sched={"a"}, demand=set(), unman=set())
        self.assertEqual(len(errs), 1)
        self.assertIn("brand_new_thing", errs[0])

    def test_known_ids_pass(self):
        self.assertEqual(self.g.coverage_errors({"a", "b", "c"},
                                                sched={"a"}, demand={"b"}, unman={"c"}), [])

    def test_real_ledger_ids_all_have_a_home(self):
        """台账里现在这 14 个 id 必须全部有归属——这是这道闸存在的理由。"""
        g = self.g
        seen = {
            "alarm_ack", "alert_sweep", "autodiag", "autodiag_patrol", "data_contract",
            "data_health", "defect_fields", "freshness", "ref_integrity", "source_schema",
            "source_values", "station_contract", "status_policy", "time_alignment",
        }
        self.assertEqual(g.coverage_errors(seen), [])

    def test_gate_run_rows_are_known_by_prefix(self):
        """跑闸台账（`gate_<脚本名>`）按前缀认：新加一道闸不该在覆盖表里再登记一次。"""
        g = self.g
        seen = {"gate_check_readme_numbers", "gate_check_schema", "gate_check_zzz_brand_new"}
        self.assertEqual(g.coverage_errors(seen, sched=set(), demand=set(), unman=set()), [])
        self.assertTrue(coverage.is_gate_run("gate_check_lock"))
        self.assertFalse(coverage.is_gate_run("gate"))          # 光秃秃的前缀不是一条 id
        self.assertFalse(coverage.is_gate_run("freshness"))     # 不带前缀的照旧要登记

    def test_prefix_does_not_swallow_other_orphans(self):
        """前缀是「认这一类」，不是「全放行」：同批里别的野 id 仍要红。"""
        g = self.g
        errs = g.coverage_errors({"gate_check_lock", "mystery_thing"},
                                 sched=set(), demand=set(), unman=set())
        self.assertEqual(len(errs), 1)
        self.assertIn("mystery_thing", errs[0])
        self.assertNotIn("gate_check_lock", errs[0])

    def test_gate_run_reason_is_long_enough(self):
        """前缀这一档也要写清「为什么按需」——理由不达标就退回逐条登记。"""
        self.assertGreaterEqual(len("".join(coverage.GATE_RUN_REASON.split())),
                               self.g.MIN_REASON_CHARS)


class SilentClaim(unittest.TestCase):
    """第 5 条：登记「没有班次」的判据，台账里不许有**能证明班次**的历史。

    这条闸守的是「理由是不是真的」。前四条只能查理由**写了没有、够不够长**，
    写一句像模像样但事实是假的话照样全绿——2026-12-11 就是这么漏的：
    `data_health` 的理由写「没有接进巡检」，而计划任务每天在跑它。

    2026-12-12（D-88）改的是「什么叫班次」：旧版只看 `max(ran_at)` 落在 48 小时内，
    于是**手工跑一次**也红，而那次 `time_alignment` 的记录是 `status=fail`、507 红——
    真正该被看见的东西（一条判据红着、没人在看）被「你登记错了」盖掉了。
    现在：只有「跨 ≥3 个日历日 + 间隔稳」才算班次证据；跑过但没有形状的，
    不判红，但必须逐条进 note，且带上最近一次的红黄数。
    """

    now = datetime(2026, 12, 12, 20, 0, tzinfo=TZ)

    def setUp(self):
        self.g = load_gate()

    def _row(self, days_ago, hours_ago=0, status="ok", red=0, yellow=0):
        return (self.now - timedelta(days=days_ago, hours=hours_ago),
                status, red, yellow)

    def test_three_days_is_a_schedule(self):
        hist = {"time_alignment": [self._row(2), self._row(1), self._row(0)]}
        errs = self.g.silent_claim_errors(hist, now=self.now,
                                         unman={"time_alignment"})
        self.assertEqual(len(errs), 1, errs)
        self.assertIn("班次证据", errs[0])
        self.assertIn("EXTERNAL_SCHEDULED", errs[0])

    def test_single_manual_run_is_not_a_schedule_but_must_be_visible(self):
        """D-88 的原形：手工跑一次、判据是红的。闸不许再拿它当「有班次」。"""
        hist = {"time_alignment": [self._row(0, hours_ago=3, status="fail", red=507)]}
        self.assertEqual(self.g.silent_claim_errors(
            hist, now=self.now, unman={"time_alignment"}), [])
        notes = self.g.silent_claim_notes(hist, now=self.now,
                                          unman={"time_alignment"})
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("3.0 小时前", notes[0])
        self.assertIn("红 507", notes[0], "跑过的那次是红的，不许被闸绿吞掉")
        self.assertIn("闸不红", notes[0])

    def test_burst_day_is_manual_not_a_schedule(self):
        """12-12 实测的那一簇：12-04 一晚 17 行、12-05 一行、12-12 一行。

        间隔中位 4 天、最长 7 天——只按「≥3 天 + 间隔容差 3 倍」会被判成有班次，
        这就是把人工调参读成调度的原形。
        """
        hist = {"time_alignment": [self._row(8, hours_ago=m / 60.0)
                                   for m in range(0, 150, 9)]
                                   + [self._row(7, hours_ago=4), self._row(0, hours_ago=4)]}
        ok, why = self.g.schedule_seen(hist["time_alignment"])
        self.assertFalse(ok)
        self.assertIn("人工连发", why)
        notes = self.g.silent_claim_notes(hist, now=self.now,
                                         unman={"time_alignment"})
        self.assertIn("人工连发", notes[0])
        self.assertIn("闸不红", notes[0])

    def test_scattered_times_are_not_a_schedule(self):
        """连着四天、每天一次、但时刻从早到晚散着：这是人，不是计划任务。"""
        hist = {"time_alignment": [self._row(3, hours_ago=12), self._row(2, hours_ago=6),
                                   self._row(1, hours_ago=1), self._row(0, hours_ago=-4)]}
        ok, why = self.g.schedule_seen(hist["time_alignment"])
        self.assertFalse(ok)
        self.assertIn("时刻不固定", why)

    def test_round_the_clock_schedule_is_a_schedule(self):
        """跨零点的「按点跑」不许被算成散：圆统计的用处就这一条。"""
        hist = {"time_alignment": [self._row(3, hours_ago=-3.8), self._row(2, hours_ago=-3.8),
                                   self._row(1, hours_ago=-3.8)]}
        ok, why = self.g.schedule_seen(hist["time_alignment"])
        self.assertTrue(ok, why)
        self.assertIn("同一时段", why)

    def test_two_days_is_not_enough(self):
        hist = {"time_alignment": [self._row(1), self._row(0)]}
        self.assertEqual(self.g.silent_claim_errors(
            hist, now=self.now, unman={"time_alignment"}), [])
        self.assertIn("只有 2 个日历日",
                      self.g.silent_claim_notes(hist, now=self.now,
                                                unman={"time_alignment"})[0])

    def test_unstable_gap_is_not_a_schedule(self):
        """跑得很勤但没规律：0/1/2/10 天前各一次（最大间隔 8 天，中位 1 天）。"""
        hist = {"time_alignment": [self._row(10), self._row(2), self._row(1),
                                   self._row(0)]}
        self.assertEqual(self.g.silent_claim_errors(
            hist, now=self.now, unman={"time_alignment"}), [])
        self.assertIn("间隔不稳",
                      self.g.silent_claim_notes(hist, now=self.now,
                                                unman={"time_alignment"})[0])

    def test_gap_jump_is_not_a_schedule(self):
        """间隔 2/2/6 天：中位 2 天、最长 6 天 = 正好 3 倍。

        2 倍容差该拒；放宽到 3.0 会放过（6 不大于 3×2），测试必须咬住。
        只靠「一天连发」与「时刻不固定」两条时，把容差改到 3.0 是全绿的——
        实测踩到过，所以单加这一条。
        """
        hist = {"time_alignment": [self._row(10), self._row(4), self._row(2),
                                   self._row(0)]}
        ok, why = self.g.schedule_seen(hist["time_alignment"])
        self.assertFalse(ok)
        self.assertIn("间隔不稳", why)

    def test_same_day_retries_are_one_day(self):
        """同日重跑三次仍是一个日历日——「跑得次数多」不是「有班次」。"""
        hist = {"time_alignment": [self._row(0, hours_ago=h) for h in (5, 3, 1)]}
        ok, why = self.g.schedule_seen(hist["time_alignment"])
        self.assertFalse(ok)
        self.assertIn("只有 1 个日历日", why)

    def test_rows_outside_the_window_do_not_count(self):
        hist = {"time_alignment": [self._row(40), self._row(41), self._row(42)]}
        self.assertEqual(self.g.silent_claim_errors(
            hist, now=self.now, unman={"time_alignment"}), [])
        self.assertEqual(self.g.silent_claim_notes(
            hist, now=self.now, unman={"time_alignment"}), [])

    def test_never_ran_is_not_a_contradiction(self):
        self.assertEqual(self.g.silent_claim_errors({}, now=self.now,
                                                    unman={"time_alignment"}), [])
        self.assertEqual(self.g.silent_claim_notes({}, now=self.now,
                                                   unman={"time_alignment"}), [])

    def test_future_run_is_not_swallowed(self):
        """记录在未来：既不按「近期跑过」算，也别静默——它要作为「跑过」被看见。"""
        hist = {"time_alignment": [(self.now + timedelta(hours=2), "ok", 0, 0)]}
        self.assertEqual(self.g.silent_claim_errors(
            hist, now=self.now, unman={"time_alignment"}), [],
            "未来时间不该按「有班次」算")
        self.assertEqual(len(self.g.silent_claim_notes(
            hist, now=self.now, unman={"time_alignment"})), 1,
            "但也不许吞掉：跑过就是在台账里留过痕")

    def test_data_health_is_declared_as_external_not_unmanned(self):
        """回归钉子：这一条每天在跑，不许再被登记成「没有班次」。"""
        self.assertNotIn("data_health", coverage.UNMANNED_CHECK_IDS)
        self.assertIn("data_health", coverage.EXTERNAL_SCHEDULED_CHECK_IDS)
        self.assertIn("data_health", coverage.EXTERNAL_SCHEDULED_REASONS)


class ExitCodes(unittest.TestCase):
    """跑不了不装绿：连不上库时静态通过也要退 3。"""

    def setUp(self):
        self.g = load_gate()

    def test_no_db_clean_is_green(self):
        self.assertEqual(self.g.main(["--no-db"]), 0)

    def test_no_db_with_static_error_is_red(self):
        # 借 main 的静态检查：临时把一条理由改成空的
        old = coverage.UNMANNED_REASONS
        try:
            coverage.UNMANNED_REASONS = {"time_alignment": ""}
            self.assertEqual(load_gate("gate_bad").main(["--no-db"]), 1)
        finally:
            coverage.UNMANNED_REASONS = old

    def test_fixture_path_reads_ids(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ids.json"
            p.write_text('["freshness", "ghost_check"]', encoding="utf-8")
            self.assertEqual(load_gate("gate_fx").main(["--fixture", str(p)]), 1)

    def test_fixture_path_clean_is_green(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ids.json"
            p.write_text('[{"check_id": "freshness"}, {"check_id": "time_alignment"}]',
                         encoding="utf-8")
            self.assertEqual(load_gate("gate_fx_ok").main(["--fixture", str(p)]), 0)

    def test_unreachable_dsn_is_not_green(self):
        """连不上库：静态三条过了也不能退 0，否则「第 4 条没查」被藏起来。"""
        rc = load_gate("gate_nodb").main(
            ["--dsn", "postgresql://x:y@127.0.0.1:1/none?connect_timeout=2"])
        self.assertEqual(rc, 3)


class WiredIntoPlan(unittest.TestCase):
    """接线点：`plan()` 必须把 UNMANNED 传下去。

    漏传的后果不是崩，是 `time_alignment` 从「无班次」掉进「漏登记」，
    页面多一条 `coverage:unregistered` —— 看起来像配置错了，实际是接线漏了。
    """

    now = datetime(2026, 12, 11, 22, 0, tzinfo=TZ)

    @staticmethod
    def _ra():
        return load_raise_alerts("raise_alerts_wired")

    def _keys(self, rows):
        events, _, _ = self._ra().plan(list(rows), [], self.now)
        return {e["dedup_key"] for e in events}

    def test_unmanned_check_does_not_show_up_as_unregistered(self):
        rows = [{"check_id": "time_alignment", "run_id": 1,
                 "ran_at": self.now - timedelta(hours=171),
                 "status": "fail", "red_count": 1, "details": {"ids": []}}]
        keys = self._keys(rows)
        self.assertNotIn("time_alignment:silent", keys)
        self.assertNotIn("coverage:unregistered", keys)

    def test_ghost_check_id_is_reported(self):
        """台账里冒出一个谁都没登记的 id：要报，不能安静地当成「没班次」。"""
        rows = [{"check_id": "ghost_check", "run_id": 1,
                 "ran_at": self.now - timedelta(hours=30),
                 "status": "ok", "red_count": 0, "details": {"ids": []}}]
        self.assertIn("coverage:unregistered", self._keys(rows))

    def test_clean_ledger_closes_the_unregistered_event(self):
        """都登记齐了就要关掉那条汇总——否则它会像 `#15` 一样挂到天荒地老。"""
        rows = [{"check_id": "freshness", "run_id": 1,
                 "ran_at": self.now - timedelta(hours=1),
                 "status": "ok", "red_count": 0, "details": {"ids": []}}]
        _, closes, _ = self._ra().plan(list(rows), [], self.now)
        self.assertIn("coverage:unregistered", {c["dedup_key"] for c in closes})


if __name__ == "__main__":
    unittest.main()
