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


class SilentClaim(unittest.TestCase):
    """第 5 条：登记「没有班次」的判据，台账里不许有近期运行记录。

    这条闸守的是「理由是不是真的」。前四条只能查理由**写了没有、够不够长**，
    写一句像模像样但事实是假的话照样全绿——2026-12-11 就是这么漏的：
    `data_health` 的理由写「没有接进巡检」，而计划任务每天在跑它。
    """

    now = datetime(2026, 12, 11, 23, 0, tzinfo=TZ)

    def setUp(self):
        self.g = load_gate()

    def test_recent_run_contradicts_the_claim(self):
        errs = self.g.silent_claim_errors(
            {"data_health": self.now - timedelta(hours=3)},
            now=self.now, unman={"data_health"})
        self.assertEqual(len(errs), 1, errs)
        self.assertIn("3.0 小时前刚跑过", errs[0])
        self.assertIn("EXTERNAL_SCHEDULED", errs[0])

    def test_old_run_does_not_contradict(self):
        """手工调试跑过一次不算「有班次」：6 天前那次（time_alignment 的实况）不红。"""
        self.assertEqual(self.g.silent_claim_errors(
            {"time_alignment": self.now - timedelta(hours=144)},
            now=self.now, unman={"time_alignment"}), [])

    def test_never_ran_is_not_a_contradiction(self):
        self.assertEqual(self.g.silent_claim_errors({}, now=self.now,
                                                    unman={"time_alignment"}), [])

    def test_future_run_is_not_swallowed(self):
        """记录在未来：也不该被当成「没冲突」——那是时钟问题，得让它露出来。"""
        errs = self.g.silent_claim_errors(
            {"time_alignment": self.now + timedelta(hours=2)},
            now=self.now, unman={"time_alignment"})
        self.assertEqual(errs, [], "未来时间不该按「近期跑过」算，但也别在这里报——"
                                   "静默检测那边有专门的时钟分支")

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
