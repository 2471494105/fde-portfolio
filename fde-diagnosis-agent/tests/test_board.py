"""数据面读侧 `app/ds/board.py`（K-19）。

不连库：`summarize()` 只吃台账行。连库那半截（`fetch_rows` 的 `DISTINCT ON`）
在真库上验过（见 `docs/20261212_163` 第四节）。
"""

import unittest
from datetime import datetime, timedelta, timezone

from app.ds import board

NOW = datetime(2026, 12, 12, 13, 0, tzinfo=timezone.utc)


def row(check_id, status="ok", red=0, yellow=0, details=None, hours_ago=0.5,
        dataset="client_a @ 登记册值域", run_id=1, code_hash="abc"):
    d = {"run_id": run_id, "check_id": check_id, "status": status,
         "red_count": red, "yellow_count": yellow, "dataset": dataset,
         "ran_at": NOW - timedelta(hours=hours_ago), "duration_ms": 1200,
         "code_hash": code_hash, "details": details or {}}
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

    def test_page_shows_attribution(self):
        """K-15：归因维要真上屏——只加字段不显示，就是 K-19 那次的复发。"""
        self.assertIn("归因", self.html)
        self.assertIn("新红", self.html)
        self.assertIn("判据改过", self.html)

    def test_page_attribution_map_matches_code(self):
        """页面那张 `AT` 表必须与 `board.RED_STATES` 同集合，少一个就漂了。"""
        import re
        m = re.search(r"const AT = \{(.*?)\};", self.html, re.S)
        self.assertIsNotNone(m, "页面里找不到 AT 表")
        keys = set(re.findall(r"(\w+):", m.group(1)))
        self.assertEqual(keys, set(board.RED_STATES))

    def test_page_does_not_sum_red_across_checks(self):
        """不许再出现「跨判据加红数」那种写法（442 那次的根因）。"""
        self.assertIn("violations", self.html)
        self.assertNotIn("t.issues", self.html)


class RedStateTest(unittest.TestCase):
    """K-15：一条红是「我改出来的」还是「本来就有的」。

    这条维度的存在理由是一条真事：`defect_logs:captured_at = 2027/01/01 08:00`
    在 CSV 里躺了 15 天（440 轮 warn、红 0），判据换输入形状后当天 4 轮 fail。
    数据没变，变的是判据——只报「有一条红」就分不清这两种情况。
    """

    def test_first_row_has_no_history(self):
        """没有上一行就写 `no_history`，不默认成 0（那是「上次没红」，没这个证据）。"""
        v = board.check_view(row("freshness", "fail", red=3), now=NOW)
        self.assertEqual(v["red_state"], "no_history")
        self.assertIsNone(v["caveat"])

    def test_zero_to_red_is_new(self):
        cur = row("freshness", "fail", red=3, code_hash="abc")
        prev = row("freshness", "ok", red=0, hours_ago=1.5, code_hash="abc", run_id=0)
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "new")
        self.assertFalse(v["code_changed"])
        self.assertIsNone(v["caveat"])  # 判据没改，就得认领

    def test_new_red_with_changed_code_is_flagged(self):
        """新红 + `code_hash` 变过 → 标「可能来自判据改动」，别急着认领成回归。"""
        cur = row("freshness", "fail", red=3, code_hash="new")
        prev = row("freshness", "ok", red=0, hours_ago=1.5, code_hash="old", run_id=0)
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "new")
        self.assertEqual(v["caveat"], "possibly_from_check_change")

    def test_red_to_red_is_persisting_even_if_count_changes(self):
        """红数从 12 变 30 也是同一条红：判据级差分只问「有没有」，不问「几件」。"""
        cur = row("time_alignment", "fail", red=30, code_hash="abc")
        prev = row("time_alignment", "fail", red=12, hours_ago=1.5, code_hash="abc", run_id=0)
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "persisting")

    def test_warn_is_not_red(self):
        """`warn` 是「只有黄」——它不参与红差集，否则黄红两轴又糊成一个。"""
        cur = row("freshness", "warn", red=0, yellow=2)
        prev = row("freshness", "ok", red=0, hours_ago=1.5, run_id=0)
        self.assertEqual(board.check_view(cur, now=NOW, prev=prev)["red_state"], "none")

    def test_red_to_zero_is_cleared(self):
        cur = row("freshness", "ok", red=0, code_hash="abc")
        prev = row("freshness", "fail", red=5, hours_ago=1.5, code_hash="abc", run_id=0)
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "cleared")

    def test_clean_to_clean_is_none(self):
        cur = row("freshness", "ok", red=0)
        prev = row("freshness", "ok", red=0, hours_ago=1.5, run_id=0)
        self.assertEqual(board.check_view(cur, now=NOW, prev=prev)["red_state"], "none")

    def test_push_count_never_counts_as_red(self):
        """真库反证：`alert_sweep` 上一轮 `ok / red_count=2`（推了两条）、这一轮 0。

        按计数算会判成「上一轮有红、这一轮清了」——而它从头到尾没有违约。
        「有没有红」按档位判（`status == "fail"`），推送数不参与归因。
        """
        cur = row("alert_sweep", "ok", red=0, details={"red_metric": "pushed_events"})
        prev = row("alert_sweep", "ok", red=2, hours_ago=1.5, run_id=0,
                   details={"red_metric": "pushed_events"})
        self.assertEqual(board.check_view(cur, now=NOW, prev=prev)["red_state"], "none")

    def test_null_status_is_unknown_not_zero(self):
        """档位读不到就说不知道；折成 ok 会把「不知道」变成「没红」。"""
        cur = row("freshness", "ok", red=0)
        cur["status"] = None
        prev = row("freshness", "ok", red=0, hours_ago=1.5, run_id=0)
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "unknown")
        self.assertIsNone(v["caveat"])

    def test_summarize_uses_the_second_row_as_previous(self):
        """三行时「上一轮」必须是第二近的那行，不是最老的那行。"""
        rows = [row("freshness", "fail", red=2, run_id=3),
                row("freshness", "ok", red=0, hours_ago=1.5, run_id=2),
                row("freshness", "fail", red=9, hours_ago=9, run_id=1)]
        c = board.summarize(rows, now=NOW)["checks"][0]
        self.assertEqual((c["run_id"], c["red_state"]), (3, "new"))
        self.assertIsNone(c["caveat"])  # 两个 code_hash 一样

    def test_totals_count_attribution(self):
        rows = [row("a", "fail", red=1, code_hash="new"),
                row("a", "ok", red=0, hours_ago=1.5, code_hash="old", run_id=0),
                row("b", "fail", red=4),
                row("b", "fail", red=4, hours_ago=1.5, run_id=0),
                row("c", "ok", red=0),
                row("c", "fail", red=4, hours_ago=1.5, run_id=0)]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual((t["new_red"], t["persisting_red"], t["cleared_red"]), (1, 1, 1))
        self.assertEqual(t["from_check_change"], 1)

    def test_missing_check_has_no_history(self):
        out = board.summarize([], expected={"never_ran"}, now=NOW)
        self.assertEqual(out["checks"][0]["red_state"], "no_history")
        self.assertEqual(out["totals"]["no_history"], 1)


class RedItemsTest(unittest.TestCase):
    """K-20：判据级差分看不见「换了一批行」，逐项身份补上这一维。

    存在理由：`defect_fields` 上周红 5 行、这周也红 5 行，`red_state` 只说
    `persisting`——做事的人和没做事的人看起来一样。
    """

    def _items(self, **kw):
        from app.ds import red_items
        return red_items.payload(**kw)

    def test_no_previous_row_has_no_item_diff(self):
        cur = row("defect_fields", "fail", red=1, details=self._items(items=["DL-0021"]))
        v = board.check_view(cur, now=NOW)
        self.assertEqual(v["items_state"], "no_prev")
        self.assertIsNone(v["new_items"])

    def test_old_rows_without_the_field_are_unwritten(self):
        """老台账没有这一维：`red_state` 说 cleared，但逐项维不许跟着说「全清了」。"""
        cur = row("defect_fields", "ok", red=0, details={"red_metric": "violating_rows"})
        prev = row("defect_fields", "fail", red=5, hours_ago=1.5, run_id=0,
                   details={"red_metric": "violating_rows"})
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "cleared")
        self.assertEqual(v["items_state"], "unwritten")
        self.assertIsNone(v["cleared_items"])

    def test_swapped_rows_are_new_and_cleared(self):
        cur = row("defect_fields", "fail", red=2, details=self._items(items=["B", "C"]))
        prev = row("defect_fields", "fail", red=2, hours_ago=1.5, run_id=0,
                   details=self._items(items=["A", "B"]))
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["red_state"], "persisting")     # 判据级：还是那条老红
        self.assertEqual(v["items_state"], "diffed")       # 逐项级：换人了
        self.assertEqual((v["new_items"], v["cleared_items"]), (["C"], ["A"]))

    def test_truncated_row_cannot_diff(self):
        from app.ds import red_items
        big = [f"k{i}" for i in range(red_items.CAP + 2)]
        cur = row("station_contract", "fail", red=len(big), details=self._items(items=big))
        prev = row("station_contract", "fail", red=2, hours_ago=1.5, run_id=0,
                   details=self._items(items=["a", "b"]))
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["items_state"], "truncated")
        self.assertIsNone(v["new_items"])

    def test_omitted_row_is_not_an_empty_set(self):
        cur = row("time_alignment", "fail", red=30,
                  details=self._items(items=None, total=30))
        prev = row("time_alignment", "ok", red=0, hours_ago=1.5, run_id=0,
                   details=self._items(items=[]))
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["items_state"], "cur_omitted")
        self.assertEqual(v["red_items_total"], 30)
        self.assertIsNone(v["new_items"])

    def test_totals_count_checks_not_items(self):
        """逐项法的合计只能数**判据道数**：项的单位各不相同，跨判据相加就是 442 那次的错。"""
        rows = [row("defect_fields", "fail", red=1, details=self._items(items=["B"])),
                row("defect_fields", "fail", red=1, hours_ago=1.5, run_id=0,
                    details=self._items(items=["A"])),
                row("freshness", "fail", red=1, details=self._items(items=["t"])),
                row("freshness", "fail", red=1, hours_ago=1.5, run_id=0,
                    details=self._items(items=["t"]))]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual(t["items_diffed"], 2)
        self.assertEqual(t["items_with_new"], 1)
        self.assertEqual(t["items_with_cleared"], 1)
        self.assertEqual(t["items_unavailable"], 0)

    def test_missing_check_row_carries_the_items_fields(self):
        """没跑过的判据也要有这几格，否则页面读到 undefined 会当成「无变化」。"""
        c = board.summarize([], expected={"never_ran"}, now=NOW)["checks"][0]
        self.assertEqual(c["items_state"], "unwritten")
        self.assertIsNone(c["new_items"])


class ItemsStateSplitTest(unittest.TestCase):
    """K-21a：「用不了」的四种原因要分开数——它们要动的人不一样。

    `unwritten` 改写侧、`prev_omitted` 等下一轮、`cur_omitted` 改枚举方式、
    `dup_keys` 换键。合成一个 `items_unavailable` 只够报警，不够分工。
    """

    def _items(self, **kw):
        from app.ds import red_items
        return red_items.payload(**kw)

    def test_four_unavailable_causes_are_counted_apart(self):
        rows = [
            # unwritten：老行没有这一维
            row("defect_fields", "ok", red=0, details={"red_metric": "violating_rows"}),
            row("defect_fields", "fail", red=5, hours_ago=1.5, run_id=0,
                details={"red_metric": "violating_rows"}),
            # cur_omitted：这一轮列不出来，但知道有几项
            row("time_alignment", "fail", red=30, details=self._items(items=None, total=30)),
            row("time_alignment", "ok", red=0, hours_ago=1.5, run_id=0,
                details=self._items(items=[])),
            # dup_keys：写侧键重复
            row("station_contract", "fail", red=2,
                details=self._items(items=["a", "a"])),
            row("station_contract", "fail", red=2, hours_ago=1.5, run_id=0,
                details=self._items(items=["a", "b"])),
            # prev_omitted：上次没写
            row("alarm_ack", "fail", red=1, details=self._items(items=["x"])),
            row("alarm_ack", "ok", red=0, hours_ago=1.5, run_id=0, details={}),
        ]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual(t["items_by_state"]["unwritten"], 1)
        self.assertEqual(t["items_by_state"]["cur_omitted"], 1)
        self.assertEqual(t["items_by_state"]["dup_keys"], 1)
        self.assertEqual(t["items_by_state"]["prev_omitted"], 1)
        # 合计仍在，且等于四因之和（页面用合计报警、用分桶分工）
        self.assertEqual(t["items_unavailable"], 4)

    def test_by_state_covers_every_state(self):
        """新增一个状态而 totals 不认，页面就会静默少一格。"""
        from app.ds import red_items
        t = board.summarize([], now=NOW)["totals"]
        self.assertEqual(set(t["items_by_state"]), set(red_items.ITEM_STATES))


class NotJudgedByWhyTest(unittest.TestCase):
    """K-22：没判的格子要按原因码分桶——「没登记事件列」和「列可空」不是同一种病。"""

    def test_check_view_passes_the_bucket_through(self):
        r = row("source_values", "skipped",
                details={"not_judged": 3,
                         "not_judged_by_why": {"temporal_unregistered": 2, "column_nullable": 1}})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_by_why"],
                         {"temporal_unregistered": 2, "column_nullable": 1})

    def test_old_row_without_the_field_is_an_empty_dict_not_a_zero(self):
        """老行没这一维：给空 dict，页面据此显示「没有原因可比」，不许编一个 0。"""
        r = row("source_values", "skipped", details={"not_judged": 2})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_by_why"], {})

    def test_totals_add_up_across_checks(self):
        """跨判据相加成立：单位都是「格子」——与 `violations` 那条相反。"""
        rows = [row("source_values", "skipped",
                    details={"not_judged": 2,
                             "not_judged_by_why": {"temporal_unregistered": 2}}),
                row("data_health", "skipped",
                    details={"not_judged": 1, "not_judged_by_why": {"column_nullable": 1}})]
        t = board.summarize(rows, now=NOW)["totals"]
        self.assertEqual(t["not_judged"], 3)
        self.assertEqual(t["not_judged_by_why"],
                         {"temporal_unregistered": 2, "column_nullable": 1})

    def test_missing_row_carries_an_empty_bucket(self):
        c = board.summarize([], expected={"never_ran"}, now=NOW)["checks"][0]
        self.assertEqual(c["not_judged_by_why"], {})

    def test_integer_count_is_not_read_as_zero(self):
        """K-22 实测的那个假绿：写侧写 int，读侧只认 list，页面恒 0。

        真库当时的形状就是这样一行：`{"not_judged": 3, "not_judged_by_why": {...}}`。
        """
        r = row("source_values", "skipped",
                details={"not_judged": 3,
                         "not_judged_by_why": {"temporal_unregistered": 2, "column_nullable": 1}})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged"], 3)
        self.assertEqual(board.summarize([r], now=NOW)["totals"]["not_judged"], 3)

    def test_count_shapes(self):
        """四种写法各认一次；`bool` 不许被当成 1。"""
        self.assertEqual(board._count(3), 3)
        self.assertEqual(board._count(["a", "b"]), 2)
        self.assertEqual(board._count({"k": 1}), 1)
        self.assertEqual(board._count(True), 0)
        self.assertEqual(board._count(None), 0)
        self.assertEqual(board._count("3"), 0)   # 字符串不猜：它不是计数

    def test_dict_histogram_sums_and_dict_list_counts(self):
        """A-5：`dict` 有两种意思——直方图求和，清单数条。`len()` 一律取键数会把
        两格没判读成「两个桶」。"""
        self.assertEqual(board._count({"column_nullable": 1, "tz_unstated": 2}), 3)
        self.assertEqual(board._count({"a": True, "b": True}), 2)   # 值是 bool：当清单
        self.assertEqual(board._count({"a": "x"}), 1)
        self.assertEqual(board._count({}), 0)


class RedItemsOnPageTest(unittest.TestCase):
    """页面那一列必须存在，且状态词与代码同集合——只加字段不上屏就是 K-19 复发。"""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.html = (Path(__file__).resolve().parents[1] / "app/web/static/index.html"
                    ).read_text(encoding="utf-8")

    def test_page_has_the_column(self):
        self.assertIn("<span>逐项</span>", self.html)
        self.assertIn("新增", self.html)      # 逐项清单的 title 里说「新增哪几项」
        self.assertIn("无变化", self.html)     # 差集算过且两边一致

    def test_page_status_words_cover_code_states(self):
        """`IT` 表要覆盖除 `diffed` 外的全部状态（`diffed` 渲染成数字，不进表）。"""
        import re

        from app.ds import red_items
        m = re.search(r"const IT = \{(.*?)\};", self.html, re.S)
        self.assertIsNotNone(m, "页面里找不到 IT 表")
        keys = set(re.findall(r"(\w+):", m.group(1)))
        self.assertEqual(keys, set(red_items.ITEM_STATES) - {"diffed"})

    # --- K-21：逐项这一维在页面上的四个漏口 ---

    def test_page_splits_the_four_unavailable_causes(self):
        """K-21a：四种「用不了」在页面上要是四个词，不是一句「列不出」。"""
        self.assertIn("items_by_state", self.html)
        for word in ("没写", "这轮列不出", "上次没写", "键重复"):
            self.assertIn(word, self.html)

    def test_truncated_cell_still_states_the_true_total(self):
        """K-21b：截断只截列表，计数还在——不说规模就等于告诉人「只有 500 项」。"""
        self.assertIn("仅列前", self.html)
        self.assertIn("red_items_total", self.html)

    def test_missing_total_is_not_shown_as_zero(self):
        """K-21c：`total` 缺失时说「项数未记」，不许 `|| 0` 说成 0 项。"""
        self.assertNotIn("red_items_total || 0", self.html)
        self.assertIn("项数未记", self.html)

    def test_page_reports_cleared_and_new_checks(self):
        """K-21d：后端算了 `items_with_cleared`，页面必须说「清 N 道」。"""
        self.assertIn("items_with_cleared", self.html)
        self.assertIn("items_with_new", self.html)

    def test_page_renders_every_why_code(self):
        """K-22：码→中文必须全，少一个就会在屏幕上露出 `temporal_unregistered` 这种生码。

        两处各守一半：这里守页面词表 == `WHY_CODES`（+ 读侧兜底的 `unrecorded`），
        `test_value_domain` 守写侧码集合。"""
        import re

        from app.ds import value_domain
        m = re.search(r"const NW = \{(.*?)\};", self.html, re.S)
        self.assertIsNotNone(m, "页面里找不到 NW 表")
        keys = set(re.findall(r"(\w+):", m.group(1)))
        self.assertEqual(keys, set(value_domain.WHY_CODES_ALL))

    def test_hint_keeps_the_two_units_apart(self):
        """A-1：hint 里「没判 N 条」与「没判格 M」是两个主语。

        真库那条渲染是 `没判 0（列可空 1 / 没登记事件列 2）`——把条数贴在「没判」上、
        格子数塞进括号。所以断言两件事：两个标签都在，且老的拼接写法不再出现。
        """
        self.assertIn("没判 ' + (bs.skipped || 0) + ' 条", self.html)
        self.assertIn("没判格", self.html)
        self.assertIn("const unrec = t.not_judged_unrecorded || 0;", self.html)

    def test_page_states_the_denominator_and_the_gap(self):
        """A-8 分母、A-2/A-12 差额、A-11 新旧：三样都要有字面。"""
        for word in ("条判据在报", "原因未记", "没判原因"):
            self.assertIn(word, self.html)

    def test_page_has_a_tooltip_for_per_cell_identity(self):
        """A-7：逐格清单要有落点（本轮落成 hover 标题）。"""
        self.assertIn("not_judged_items", self.html)


class NotJudgedUnitsTest(unittest.TestCase):
    """A-1/A-2/A-3/A-8/A-11/A-12：没判这一维在**读侧**的单位与形状。

    真库当时的渲染（run 5092）：`没判 0（列可空 1 / 没登记事件列 2）`——
    主语是判据条数、括号里是格子数。这几条把四个口径钉在字段上，页面只负责排版。
    """

    def test_two_counts_are_two_fields(self):
        """A-1：条数（`by_status.skipped`）与格子数（`not_judged`）不同源、不同单位。"""
        rows = [row("source_values", "skipped",
                    details={"not_judged": 3,
                             "not_judged_by_why": {"temporal_unregistered": 2,
                                                   "column_nullable": 1}})]
        b = board.summarize(rows, now=NOW)
        self.assertEqual(b["totals"]["by_status"]["skipped"], 1)   # 1 条判据
        self.assertEqual(b["totals"]["not_judged"], 3)             # 3 个格子

    def test_unrecorded_gap_is_computed(self):
        """A-2/A-12：有数无桶时差额要能被读出来，而不是让 2 冒充 3。"""
        r = row("source_values", "skipped",
                details={"not_judged": 3, "not_judged_by_why": {"column_nullable": 1}})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_unrecorded"], 2)
        t = board.summarize([r], now=NOW)["totals"]
        self.assertEqual(t["not_judged_unrecorded"], 2)

    def test_overreported_bucket_never_goes_negative(self):
        """写侧多算（桶和 > 格子数）时不许出现「原因未记 -1」。"""
        r = row("source_values", "skipped",
                details={"not_judged": 1,
                         "not_judged_by_why": {"column_nullable": 2, "tz_unstated": 1}})
        self.assertEqual(board.check_view(r, now=NOW)["not_judged_unrecorded"], 0)

    def test_reported_flag_separates_absent_from_zero(self):
        """A-8：没报过这个字段 ≠ 报了 0。分母只数报过的。"""
        bare = row("other_check", "ok", details={})
        zero = row("source_values", "ok", details={"not_judged": 0})
        t = board.summarize([bare, zero], now=NOW, expected=())["totals"]
        self.assertEqual(t["not_judged"], 0)
        self.assertEqual(t["not_judged_checks"], 1)   # 只有 zero 报了这个字段

    def test_broken_bucket_shapes_do_not_500(self):
        """A-3：JSONB 顶层六种类型（object/array/string/number/boolean/null）。

        老代码 `dict(v or {})` 遇到 list 抛 ValueError，`(v or {}).get` 抛
        AttributeError——整页 500。这里逐种形状过一遍 `board()` 必须不出异常。
        """
        shapes = [[1, 2], "temporal_unregistered", 3, True, None,
                  {"column_nullable": 1}, {"column_nullable": "1"},
                  {"column_nullable": True}, {"column_nullable": -1}, {7: 1}]
        for s in shapes:
            with self.subTest(shape=repr(s)):
                r = row("source_values", "skipped",
                        details={"not_judged": 2, "not_judged_by_why": s})
                b = board.summarize([r], now=NOW)
                self.assertEqual(b["totals"]["not_judged"], 2)
                self.assertIsInstance(b["checks"][0]["not_judged_by_why"], dict)

    def test_why_state_splits_new_and_persisting(self):
        """A-11：原因码也要分「新冒出来的」和「一直在的」。

        上一行没写这一维时全算 `new`——不知道就说不知道，不许算成「持续」。
        """
        prev = row("source_values", "skipped",
                   details={"not_judged": 2,
                            "not_judged_by_why": {"temporal_unregistered": 2}})
        cur = row("source_values", "skipped",
                  details={"not_judged": 2,
                           "not_judged_by_why": {"temporal_unregistered": 1,
                                                 "column_nullable": 1}})
        v = board.check_view(cur, now=NOW, prev=prev)
        self.assertEqual(v["not_judged_why_state"]["new"], {"column_nullable": 1})
        self.assertEqual(v["not_judged_why_state"]["persisting"],
                         {"temporal_unregistered": 1})
        self.assertEqual(v["not_judged_why_state"]["cleared"], {})
        # 清掉：这一轮不再出现这个码
        gone = row("source_values", "skipped",
                   details={"not_judged": 0, "not_judged_by_why": {}})
        self.assertEqual(board.check_view(gone, now=NOW, prev=cur)
                         ["not_judged_why_state"]["cleared"],
                         {"temporal_unregistered": 1, "column_nullable": 1})

    def test_items_list_carries_the_keys(self):
        """A-7：分桶数之外还要有逐格清单；被截断时真数还在。"""
        r = row("source_values", "skipped",
                details={"not_judged": 2,
                         "not_judged_by_why": {"column_nullable": 2},
                         "not_judged_items": ["t:c1:range=column_nullable",
                                              "t:c2:range=column_nullable"],
                         "not_judged_items_total": 2,
                         "not_judged_items_truncated": False})
        v = board.check_view(r, now=NOW)
        self.assertEqual(len(v["not_judged_items"]), 2)
        self.assertEqual(v["not_judged_items_total"], 2)

    def test_items_field_of_wrong_shape_is_ignored(self):
        """写侧写了 str 而不是 list：按空处理，不许逐字符拆。"""
        r = row("source_values", "skipped",
                details={"not_judged": 1, "not_judged_items": "t:c:range=empty_run"})
        self.assertEqual(board.check_view(r, now=NOW)["not_judged_items"], [])

    def test_notes_minus_not_judged_is_the_other_kind(self):
        """A-6：`notes` 里装着没判的格子，直接当「说明」显示就是同一个数说两遍。

        run 5107 的真形状：`notes=3`、`not_judged=3` → 页面曾显示「没判 3 … 说明 3」。
        真正「另外那类留痕」是 0，这时一个字都不该显示。
        """
        r = row("source_values", "skipped",
                details={"notes": ["t:c1:range", "t:c2:range", "t:c3:tz"],
                         "not_judged": 3, "not_judged_by_why": {"column_nullable": 3}})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["notes"], 3)
        self.assertEqual(v["notes_other"], 0)
        # 有第三类留痕时差额才对得上
        r2 = row("source_values", "skipped",
                 details={"notes": ["t:c1:range", "t:c2:stale"],
                          "not_judged": 1, "not_judged_by_why": {"column_nullable": 1}})
        self.assertEqual(board.check_view(r2, now=NOW)["notes_other"], 1)

    def test_conflict_count_is_passed_through(self):
        """A-4：同格异码的格数要能到页面，不能只在库里。"""
        r = row("source_values", "skipped",
                details={"not_judged": 1, "not_judged_by_why": {"column_nullable": 1},
                         "not_judged_why_conflict": ["t:c:range=column_nullable|tz_unstated"],
                         "not_judged_why_conflict_total": 1})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_why_conflict"], 1)
        t = board.summarize([r], now=NOW)["totals"]
        self.assertEqual(t["not_judged_why_conflict"], 1)
        self.assertEqual(t["notes_other"], 0)


class UnreadableShapesTest(unittest.TestCase):
    """B-1/B-2/B-3：读不懂的形状必须和目标值分开，而不是被读成同一个 0。

    上一批（A-3）只把**分桶**做严了：`_why_map` 丢掉脏值。同一层的数字字段还是裸
    `int(d.get(...) or 0)`——探针实测三种输入三种结果：
    `[1]` → TypeError（整页 500）、`"abc"` → ValueError（整页 500）、
    `"3"` → 3（悄悄当整数）、`3.7` → 3（截断）、`True` → 1（当一）。
    依据（JSON Schema Validation §6.1.1）：“… or `integer` which matches any number
    with a zero fractional part.”——`"3"` 不是 number，`3.7` 不是 integer。
    """

    def test_number_shapes_never_raise(self):
        for bad in ([1], "abc", "3", 3.7, True, -1, {}, {"a": "b"}):
            with self.subTest(bad=repr(bad)):
                r = row("source_values", "skipped",
                        details={"not_judged": 1,
                                 "not_judged_items_total": bad,
                                 "not_judged_why_conflict_total": bad,
                                 "judged": bad, "considered": bad})
                v = board.check_view(r, now=NOW)      # 不许抛
                self.assertIsInstance(v["not_judged_items_total"], int)

    def test_bad_shape_is_counted_not_hidden(self):
        """`"3"` 与 `3.7` 与 `[1]` 都读不懂——必须记成 `unreadable_fields`，显示 0。"""
        r = row("source_values", "skipped",
                details={"not_judged": 1, "not_judged_items_total": "3"})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_items_total"], 0)
        self.assertEqual(v["unreadable_fields"], 1)
        t = board.summarize([r], now=NOW)["totals"]
        self.assertEqual(t["unreadable_fields"], 1)

    def test_clean_row_has_zero_unreadable(self):
        """分清「读不懂」与「没写」：正常行不许恒带告警。"""
        r = row("source_values", "ok",
                details={"not_judged": 0, "judged": 5, "considered": 5})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["unreadable_fields"], 0)
        self.assertEqual(v["not_judged_why_dirty"], 0)

    def test_integral_float_is_readable(self):
        """`3.0` 有零小数部分，读成 3 不算读错（JSON Schema 的 `integer` 口径）。"""
        r = row("source_values", "skipped", details={"not_judged": 3.0})
        self.assertEqual(board.check_view(r, now=NOW)["not_judged"], 3)

    def test_dirty_bucket_is_not_unrecorded(self):
        """B-3：写了但写坏的分桶，不能和「写侧压根没写」长得一样。

        老行为：`{"column_nullable": "1"}` 被丢掉 → `not_judged_unrecorded` 里多 1 格，
        页面只说「原因未记」。现在另给 `not_judged_why_dirty`，两条信号分开。
        """
        r = row("source_values", "skipped",
                details={"not_judged": 2,
                         "not_judged_by_why": {"column_nullable": "1",
                                               "temporal_unregistered": 1}})
        v = board.check_view(r, now=NOW)
        self.assertEqual(v["not_judged_by_why"], {"temporal_unregistered": 1})
        self.assertEqual(v["not_judged_why_dirty"], 1)
        self.assertEqual(v["not_judged_unrecorded"], 1)
        t = board.summarize([r], now=NOW)["totals"]
        self.assertEqual(t["not_judged_why_dirty"], 1)

    def test_whole_field_of_wrong_type_counts_as_one_dirty(self):
        """整个字段不是 object（list/str）：算一次「读不懂」，不是按字符数。"""
        r = row("source_values", "skipped",
                details={"not_judged": 1, "not_judged_by_why": ["a", "b"]})
        self.assertEqual(board.check_view(r, now=NOW)["not_judged_why_dirty"], 1)

    def test_page_shows_the_unreadable_count(self):
        """屏幕上必须有字：读侧算出来了、页面不显示，等于没修。"""
        from pathlib import Path
        html = (Path(__file__).resolve().parents[1]
                / "app" / "web" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("字段读不懂", html)
        self.assertIn("桶值形状不对", html)
        self.assertIn("unreadable_fields", html)


class DatasetIdentityTest(unittest.TestCase):
    """分组键是 (check_id, dataset)（2026-12-13，K-13 的后半截）。

    反例要抓住的错法只有一种：两个语料的同一 check_id 被归成一组，「上一行」取到
    另一份语料——于是红数在两次运行之间来回跳，人看到「新红」去查，查到的却是别人
    的数据。只有一份语料时，这里的行为必须和旧口径逐字相同。
    """

    def test_two_datasets_get_two_cards(self):
        rows = [row("source_values", "fail", red=3, dataset="客户A", hours_ago=0.5),
                row("source_values", "ok", red=0, dataset="客户B", hours_ago=1.0,
                    run_id=0)]
        s = board.summarize(rows, now=NOW)
        got = sorted((c["check_id"], c["dataset"], c["status"]) for c in s["checks"])
        self.assertEqual(got, [("source_values", "客户A", "fail"),
                               ("source_values", "客户B", "ok")])
        self.assertEqual(s["totals"]["by_status"]["fail"], 1)  # 红按卡算，不按 check_id 算

    def test_prev_only_from_same_dataset(self):
        """「上一轮」不许跨语料。跨了的话客户B 的 ok 会被客户A 的红判成「刚修好」。"""
        rows = [row("source_values", "ok", red=0, dataset="客户B", hours_ago=0.5),
                row("source_values", "fail", red=9, dataset="客户A", hours_ago=1.0,
                    run_id=0)]
        s = board.summarize(rows, now=NOW)
        card = [c for c in s["checks"] if c["dataset"] == "客户B"][0]
        self.assertEqual(card["status"], "ok")
        self.assertEqual(card["red_state"], "no_history", card.get("red_state"))

    def test_single_dataset_keeps_old_behaviour(self):
        rows = [row("source_values", "fail", red=2, hours_ago=0.5),
                row("source_values", "ok", hours_ago=1.0, run_id=0)]
        s = board.summarize(rows, now=NOW)
        self.assertEqual(len(s["checks"]), 1)
        self.assertEqual(s["checks"][0]["red"], 2)

    def test_expected_fallback_still_keyed_by_check_id(self):
        """名单里补「未跑过」的仍是按 check_id，不是 (check_id, 语料)。"""
        rows = [row("source_values", "ok")]
        s = board.summarize(rows, expected={"source_values", "freshness"}, now=NOW)
        ids = sorted(c["check_id"] for c in s["checks"])
        self.assertEqual(ids, ["freshness", "source_values"])


class BoardDefaultsToReadOnlyTest(unittest.TestCase):
    """A-10：展示层默认连接不许是超级用户。

    「只读」在账号那一层要有约束（PostgreSQL `pg_read_all_data`），不能靠每条 SQL
    都写 SELECT 的自觉。
    """

    def test_board_defaults_use_ro_dsn(self):
        from app.ds import board as b
        from app.ds import runlog
        self.assertEqual(b.board.__defaults__[0], runlog.RO_DSN)
        self.assertEqual(b.fetch_rows.__defaults__[0], runlog.RO_DSN)

    def test_ro_dsn_is_not_the_superuser(self):
        from urllib.parse import urlparse

        from app.ds import runlog
        user = urlparse(runlog.RO_DSN).username
        self.assertNotEqual(user, "postgres")
        self.assertTrue(user, "只读 DSN 必须带用户名")

    def test_write_dsn_stays_governance(self):
        """写台账仍走治理账号：两者不得共用同一条连接（K-14 的前提）。"""
        from app.ds import runlog
        self.assertNotEqual(runlog.WRITE_DSN, runlog.RO_DSN)


if __name__ == "__main__":
    unittest.main()
