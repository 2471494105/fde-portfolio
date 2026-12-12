"""数据面读侧 `app/ds/board.py`（K-19）。

不连库：`summarize()` 只吃台账行。连库那半截（`fetch_rows` 的 `DISTINCT ON`）
在真库上验过（见 `docs/20261212_163` 第四节）。
"""

import unittest
from datetime import datetime, timedelta, timezone

from app.ds import board

NOW = datetime(2026, 12, 12, 13, 0, tzinfo=timezone.utc)


def row(check_id, status="ok", red=0, yellow=0, details=None, hours_ago=0.5,
        dataset="client_a @ 登记册值域", run_id=1):
    d = {"run_id": run_id, "check_id": check_id, "status": status,
         "red_count": red, "yellow_count": yellow, "dataset": dataset,
         "ran_at": NOW - timedelta(hours=hours_ago), "duration_ms": 1200,
         "code_hash": "abc", "details": details or {}}
    return d


class CheckViewTest(unittest.TestCase):
    def test_unknown_status_is_refused(self):
        """未知档位不许在页面上被当成一个好看的颜色——那会把拼错藏起来。"""
        with self.assertRaises(ValueError):
            board.check_view(row("x", status="green"), now=NOW)

    def test_red_and_yellow_are_counted_as_issues(self):
        v = board.check_view(row("source_values", "fail", red=1, yellow=1), now=NOW)
        self.assertEqual((v["red"], v["yellow"], v["issues"]), (1, 1, 2))

    def test_stale_is_a_separate_dimension(self):
        v = board.check_view(row("freshness", "ok", hours_ago=30), now=NOW)
        self.assertTrue(v["stale"])
        self.assertEqual(v["status"], "ok")  # 档位不改写：静默是另一维，不是换档

    def test_details_as_json_string_is_parsed(self):
        r = row("source_values", details={})
        r["details"] = '{"not_judged": ["a", "b"], "judged": 38, "considered": 38}'
        v = board.check_view(r, now=NOW)
        self.assertEqual((v["not_judged"], v["judged"], v["considered"]), (2, 38, 38))

    def test_unparsable_details_does_not_crash(self):
        r = row("x", details={})
        r["details"] = "{not json"
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged"], 0)
        self.assertFalse(v["details_ok"])


class SummarizeTest(unittest.TestCase):
    def test_missing_check_is_not_green(self):
        """「没跑过」必须自成一档：`expected` 里有、台账里没有 ⇒ status=None。"""
        out = board.summarize([row("freshness")], expected={"freshness", "time_alignment"},
                              now=NOW)
        by = {c["check_id"]: c for c in out["checks"]}
        self.assertIsNone(by["time_alignment"]["status"])
        self.assertEqual(by["time_alignment"]["status_label"], "未跑过")
        self.assertEqual(out["totals"]["missing"], 1)

    def test_ok_with_not_judged_keeps_the_gap_visible(self):
        """本轮的核心断言：`ok` + 3 条 `not_judged` 不许显示成「都看过了」。"""
        out = board.summarize(
            [row("source_values", "ok", details={"not_judged": ["a", "b", "c"]})], now=NOW)
        self.assertEqual(out["checks"][0]["status"], "ok")
        self.assertEqual(out["checks"][0]["not_judged"], 3)
        self.assertEqual(out["totals"]["not_judged"], 3)

    def test_skipped_stays_skipped(self):
        out = board.summarize([row("client_a/devices", "skipped",
                                   details={"not_judged": ["(表):drift", "(表):stale"]})],
                              now=NOW)
        c = out["checks"][0]
        self.assertEqual((c["status"], c["status_label"], c["not_judged"]), ("skipped", "没判", 2))

    def test_worst_rows_come_first(self):
        rows = [row("a", "ok"), row("b", "fail", red=2), row("c", "skipped"), row("d", "warn", yellow=1)]
        order = [c["check_id"] for c in board.summarize(rows, now=NOW)["checks"]]
        self.assertEqual(order, ["b", "d", "c", "a"])

    def test_latest_row_wins_per_check(self):
        rows = [row("x", "ok", hours_ago=5, run_id=1), row("x", "fail", red=1, hours_ago=1, run_id=2)]
        out = board.summarize(rows, now=NOW)
        self.assertEqual(len(out["checks"]), 1)
        self.assertEqual(out["checks"][0]["status"], "fail")

    def test_totals_count_every_status(self):
        rows = [row("a", "ok"), row("b", "warn", yellow=1), row("c", "fail", red=1),
                row("d", "skipped"), row("e", "error")]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual(t["by_status"],
                         {"ok": 1, "warn": 1, "fail": 1, "error": 1, "skipped": 1, None: 0})
        self.assertEqual(t["checks"], 5)

    def test_expected_union_covers_all_four_registries(self):
        """页面关心的判据 = 四张名单并集；少一张就会有一条红永远看不见。"""
        exp = board.expected_checks()
        from app.ds import coverage
        for name in ("time_alignment", "data_health", "autodiag", "freshness"):
            self.assertIn(name, exp)
        self.assertTrue(set(coverage.SCHEDULED_CHECK_IDS) <= exp)


class UnitTest(unittest.TestCase):
    """`red_count` 不是一个单位（K-19 真库实测）。

    `alert_sweep` 的 `details.red_metric = "pushed_events"`，`red_count=2` 意思是
    「这一轮推了两条」，状态还是 `ok`；`source_values` 的 `red_count` 是越界件数。
    第一版页面把 14 条判据加成 442，那个数什么都不是。这一组钉住「不跨判据求和」。
    """

    def test_push_count_is_not_a_violation(self):
        r = row("alert_sweep", "ok", red=2,
                details={"red_metric": "pushed_events", "pushed": 2})
        v = board.check_view(r, now=NOW)
        self.assertIsNone(v["violations"])
        self.assertIsNone(v["issues"])
        self.assertEqual((v["red"], v["red_metric"]), (2, "pushed_events"))

    def test_violation_family_uses_self_reported_count(self):
        r = row("source_values", "fail", red=1, yellow=1,
                details={"violation_count": 2})
        v = board.check_view(r, now=NOW)
        self.assertEqual((v["violations"], v["issues"]), (2, 2))

    def test_totals_only_sum_the_violation_family(self):
        rows = [row("source_values", "fail", red=1, yellow=1,
                    details={"violation_count": 2}),
                row("alert_sweep", "ok", red=5, details={"red_metric": "pushed_events"})]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual((t["violations"], t["violations_checks"]), (2, 1))
        self.assertNotIn("issues", t)


class PageWiringTest(unittest.TestCase):
    """页面真的显示了吗（K-19 的反面）。

    这一条不是为了测 HTML，而是为了防**原样复发**：K-14 加 `skipped`、K-16 分红黄、
    K-18 加 `reason`、K-13 分语料，四次都只写不读，页面一行都没显示——
    所以 `runlog.STATUSES` 的注释里那句「下游一处都不显示 skipped 就是死状态」
    一直成立。前面几组测的是「读数对不对」，这一组测「有没有人接」。
    """

    def setUp(self):
        from pathlib import Path
        self.root = Path(__file__).resolve().parents[1]
        self.html = (self.root / "app" / "web" / "static" / "index.html").read_text(encoding="utf-8")
        self.server = (self.root / "app" / "web" / "server.py").read_text(encoding="utf-8")

    def test_route_exists(self):
        self.assertIn('@app.get("/api/data-health")', self.server)

    def test_page_fetches_and_renders(self):
        self.assertIn("fetch('/api/data-health')", self.html)
        # 必须真的被调用：定义了但不调，等于没接
        self.assertIn("loadDataHealth();", self.html)

    def test_page_names_the_three_dimensions(self):
        """档位 / 静默 / 没判 —— 少一个就又回到「一个绿说三件事」。"""
        self.assertIn("未跑过", self.html)          # 台账里没有这一条
        self.assertIn("静默", self.html)            # 多久没跑，独立一维
        self.assertIn("没判", self.html)            # skipped 与 not_judged
        self.assertIn(".db-tag.skipped", self.html)  # skipped 有自己的配色，不并进 ok

    def test_page_does_not_sum_red_across_checks(self):
        """不许再出现「跨判据加红数」那种写法（442 那次的根因）。"""
        self.assertIn("violations", self.html)
        self.assertNotIn("t.issues", self.html)


if __name__ == "__main__":
    unittest.main()
