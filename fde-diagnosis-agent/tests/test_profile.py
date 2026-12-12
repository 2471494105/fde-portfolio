"""画像快照与两条相对判据的单测。

每条判据都成对：**正例**（干净数据不报）+ **反例**（真变了必须报，且档位对），
外加一条接线测试——函数对不代表 `analyze` 喂对了东西（F-36 的教训）。
"""

import unittest
from datetime import datetime, timedelta, timezone

from app.ds import profile as pf
from app.ds import value_domain as vd


def _snap(rows, cols, **kw):
    return pf.snapshot(rows, columns=cols, **kw)


class SnapshotTest(unittest.TestCase):
    GATE = "画像算错一次，之后每一份漂移判断都建立在错的「过去」上"

    def test_kinds_and_scalars(self):
        rows = [{"n": 1, "t": datetime(2026, 1, 2, 8, 0), "s": "a"},
                {"n": 3, "t": datetime(2026, 1, 1, 8, 0), "s": "b"}]
        snap = _snap(rows, ["n", "t", "s"])
        self.assertEqual(snap["columns"]["n"]["kind"], "num")
        self.assertEqual(snap["columns"]["n"]["median"], 2.0)
        self.assertEqual(snap["columns"]["t"]["kind"], "time")
        # 时间列存 ISO 串，且 min/max 按时间先后而不是字面长度
        self.assertTrue(snap["columns"]["t"]["min"].startswith("2026-01-01"))
        self.assertEqual(snap["columns"]["s"]["kind"], "text")
        self.assertIsNone(snap["columns"]["s"]["median"])

    def test_distinct_values_capped(self):
        """取值数超过上限就不存全集：存了也读不出「哪个是新来的」，还让快照体积随行数涨。"""
        many = [{"c": str(i)} for i in range(pf.ENUM_KEEP_MAX + 1)]
        self.assertIsNone(_snap(many, ["c"])["columns"]["c"]["distinct_values"])
        few = [{"c": str(i)} for i in range(pf.ENUM_KEEP_MAX)]
        got = _snap(few, ["c"])["columns"]["c"]["distinct_values"]
        self.assertEqual(len(got), pf.ENUM_KEEP_MAX)

    def test_blank_is_not_a_value(self):
        rows = [{"c": "a"}, {"c": None}, {"c": ""}, {"c": "  "}]
        m = _snap(rows, ["c"])["columns"]["c"]
        self.assertEqual((m["n"], m["null_count"], m["distinct_count"]), (1, 3, 1))

    def test_time_hint_makes_csv_strings_temporal(self):
        """CSV 路上时间是字符串，光看值认不出——登记说它是时间，它才是。"""
        rows = [{"t": "2026-01-02 08:00"}, {"t": "2026-01-01 08:00"}]
        self.assertEqual(_snap(rows, ["t"])["columns"]["t"]["kind"], "text")
        self.assertEqual(
            _snap(rows, ["t"], time_cols=["t"])["columns"]["t"]["kind"], "time")

    def test_schema_hash_sees_column_and_kind(self):
        a = _snap([{"x": "a"}], ["x"])
        same = _snap([{"x": "b"}], ["x"])
        added = _snap([{"x": "a", "y": "1"}], ["x", "y"])
        numeric = _snap([{"x": 1}], ["x"])
        self.assertEqual(pf.schema_hash(a), pf.schema_hash(same))
        self.assertNotEqual(pf.schema_hash(a), pf.schema_hash(added))
        self.assertNotEqual(pf.schema_hash(a), pf.schema_hash(numeric))


class DriftTest(unittest.TestCase):
    GATE = "漂移判据把「没比过」当「没变化」，比没有这条判据更危险"

    def _pair(self, cur_rows, prev_rows, col="c", **kw):
        cur = _snap([{col: v} for v in cur_rows], [col])
        prev = _snap([{col: v} for v in prev_rows], [col])
        return (pf.check_drift(col, cur["columns"][col], prev["columns"][col],
                               cur_rows=cur["_rows"], prev_rows=prev["_rows"], **kw),
                cur, prev)

    def test_no_baseline_is_skipped_not_pass(self):
        cur = _snap([{"c": 1}], ["c"])
        f = pf.check_drift("c", cur["columns"]["c"], None,
                           cur_rows=1, prev_rows=None, skip_reason="no_baseline")
        self.assertEqual(list(f), [])            # 没有断言失败
        self.assertEqual(f.checked, 0)            # 但也没有判过
        self.assertEqual(f.skipped, {"no_baseline": 1})

    def test_skip_reason_is_carried(self):
        """断代与「从没有过」要能分开说：前者是人做过的合法变更。"""
        cur = _snap([{"c": 1}], ["c"])
        f = pf.check_drift("c", cur["columns"]["c"], None, skip_reason="schema_changed")
        self.assertEqual(f.skipped, {"schema_changed": 1})

    def test_new_value_is_reported(self):
        """`judge` 从 {OK} 变 {OK, NG}：绝对值都合法，只有跟上一份比才看得见。"""
        f, _, _ = self._pair(["OK", "OK", "NG"], ["OK", "OK", "OK"], col="judge")
        self.assertEqual(len(f), 1, f)
        self.assertEqual(f[0]["severity"], vd.YELLOW)
        self.assertIn("NG", f[0]["samples"])

    def test_same_values_no_finding(self):
        f, _, _ = self._pair(["OK", "OK"], ["OK", "OK"], col="judge")
        self.assertEqual(list(f), [])

    def test_row_count_collapse_is_red(self):
        f, _, _ = self._pair(list(range(10)), list(range(100)), is_first=True)
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("90%", f[0]["message"])

    def test_row_count_moderate_drop_is_yellow(self):
        f, _, _ = self._pair(list(range(40)), list(range(100)), is_first=True)
        self.assertEqual(f[0]["severity"], vd.YELLOW)

    def test_row_count_growth_is_yellow(self):
        f, _, _ = self._pair(list(range(300)), list(range(100)), is_first=True)
        self.assertEqual(f[0]["severity"], vd.YELLOW)

    def test_row_count_only_reported_once_per_table(self):
        """行数是表级事实，每列报一遍会让人在重复里看不见它。"""
        cur = _snap([{"a": 1, "b": 1}], ["a", "b"])
        prev = _snap([{"a": 1, "b": 1}] * 100, ["a", "b"])
        f1 = pf.check_drift("a", cur["columns"]["a"], prev["columns"]["a"],
                            cur_rows=1, prev_rows=100, is_first=True)
        f2 = pf.check_drift("b", cur["columns"]["b"], prev["columns"]["b"],
                            cur_rows=1, prev_rows=100, is_first=False)
        self.assertEqual(len(f1), 1)
        self.assertEqual(list(f2), [])

    def test_null_ratio_rise(self):
        cur = _snap([{"c": None}] * 3 + [{"c": "x"}] * 7, ["c"])
        prev = _snap([{"c": "x"}] * 10, ["c"])
        f = pf.check_drift("c", cur["columns"]["c"], prev["columns"]["c"])
        self.assertEqual(f[0]["severity"], vd.YELLOW)
        self.assertIn("空值率", f[0]["message"])

    def test_median_shift(self):
        # 取值数超过 ENUM_KEEP_MAX，于是不存全集——「新取值」那条不会掺进来，
        # 这条测试才只验中位数这一件事。
        prev = _snap([{"c": i} for i in range(60)], ["c"])
        cur = _snap([{"c": i * 3} for i in range(60)], ["c"])
        f = pf.check_drift("c", cur["columns"]["c"], prev["columns"]["c"])
        self.assertEqual(len(f), 1, f)
        self.assertEqual(f[0]["severity"], vd.YELLOW)
        self.assertIn("中位数", f[0]["message"])

    def test_small_median_shift_is_silent(self):
        prev = _snap([{"c": i} for i in range(60)], ["c"])
        cur = _snap([{"c": i + 1} for i in range(60)], ["c"])
        self.assertEqual(list(pf.check_drift("c", cur["columns"]["c"], prev["columns"]["c"])), [])

    def test_prev_empty_table_does_not_divide_by_zero(self):
        """上一份 0 行是合法的（表刚建）。「从 0 变 200」不是 +∞%，不该报，也不该崩。"""
        cur = _snap([{"c": "x"}], ["c"])
        prev = _snap([], ["c"])
        f = pf.check_drift("c", cur["columns"]["c"], prev["columns"]["c"],
                           cur_rows=1, prev_rows=0, is_first=True)
        self.assertEqual([x for x in f if "行数" in x["message"]], [])


class StaleTest(unittest.TestCase):
    GATE = "「两年前的数据」在绝对判据下完全合法，只有这条能说话"

    NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    EV = {"temporal_role": "event"}

    def _cur(self, iso):
        return _snap([{"t": iso}], ["t"], time_cols=["t"])["columns"]["t"]

    def test_old_timestamp_is_red(self):
        f = pf.check_stale("t", self._cur("2024-12-12 00:00"), self.EV, now=self.NOW)
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("源端可能停更", f[0]["message"])

    def test_fresh_timestamp_is_silent(self):
        f = pf.check_stale("t", self._cur("2026-12-11 00:00"), self.EV, now=self.NOW)
        self.assertEqual(list(f), [])
        self.assertEqual(f.checked, 1)

    def test_attribute_time_is_not_judged(self):
        """`install_dt` 是设备安装日期，本来就不会随时间前进。

        第一版对「所有时间列」开口，真库直接报 `install_dt` 停更三年——假红比没有更坏，
        因为它教人忽略这条判据。属性时间必须在登记里说明它不是事件流，判据才不该开口。
        """
        for dom in ({}, {"temporal_role": "planned"}, {"temporal_role": "attribute"}):
            f = pf.check_stale("install_dt", self._cur("2023-01-01 00:00"), dom, now=self.NOW)
            self.assertEqual(f.considered, 0, dom)

    def test_text_column_is_not_applicable(self):
        cur = _snap([{"c": "划伤"}], ["c"])["columns"]["c"]
        self.assertEqual(pf.check_stale("c", cur, self.EV, now=self.NOW).considered, 0)

    def test_naive_now_against_aware_value(self):
        """库里是 timestamptz、进程里是裸 datetime，直接相减会 TypeError。"""
        cur = self._cur("2024-01-01T00:00:00+08:00")
        f = pf.check_stale("t", cur, self.EV, now=datetime(2026, 12, 12, 12, 0))
        self.assertEqual(f[0]["severity"], vd.RED)

    def test_unparsable_max_is_skipped(self):
        cur = {"kind": "time", "n": 1, "null_count": 0, "distinct_count": 1,
               "min": "2024/01/01", "max": "2024/01/01", "median": None,
               "distinct_values": ["2024/01/01"]}
        f = pf.check_stale("t", cur, self.EV, now=self.NOW)
        self.assertEqual(f.checked, 0)
        self.assertEqual(f.skipped, {"unparsable": 1})


class AnalyzeWiringTest(unittest.TestCase):
    GATE = "函数对不代表接线对：prev 有没有真的喂进 analyze 的 drift 判据"

    def _run(self, prev=None):
        return vd.analyze("client_a", "defect_logs", prev=prev)

    def _prev_from(self, r, mutate=None):
        snap = r["profile"]["snapshot"]
        cols = {k: dict(v) for k, v in snap["columns"].items()}
        if mutate:
            mutate(cols)
        return {"schema_hash": r["profile"]["schema_hash"], "_rows": snap["_rows"],
                "columns": cols, "run_at": None}

    def test_first_run_declares_drift_did_not_run(self):
        r = self._run()
        notes = [f for f in r["findings"] if f["check"] == "drift"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["column"], "(表)")
        self.assertIn("没有过去的自己", notes[0]["message"])

    def test_prev_is_actually_used(self):
        """把上一份的 `judge` 集合里删掉 `NG`，本次就该报「出现新取值」。"""
        r1 = self._run()
        prev = self._prev_from(
            r1, lambda cols: cols["judge"].update({"distinct_values": ["OK"]}))
        r2 = self._run(prev=prev)
        hits = [f for f in r2["findings"] if f["check"] == "drift"]
        self.assertEqual(len(hits), 1, r2["findings"])
        self.assertEqual(hits[0]["column"], "judge")
        self.assertIn("NG", hits[0]["samples"])

    def test_schema_changed_reports_table_level_note(self):
        r1 = self._run()
        prev = self._prev_from(r1)
        prev["schema_hash"] = "deadbeefdeadbeef"
        r2 = self._run(prev=prev)
        hits = [f for f in r2["findings"] if f["check"] == "drift"]
        self.assertEqual(len(hits), 1)
        self.assertIn("历史已断代", hits[0]["message"])

    def test_stale_is_wired_with_registry_domains(self):
        """登记说 captured_at 是时间列，于是 CSV 那串字也会被 stale 判到。"""
        r = self._run()
        self.assertEqual(r["profile"]["snapshot"]["columns"]["captured_at"]["kind"], "time")


class UsableTest(unittest.TestCase):
    GATE = "开关只关一半时屏幕会说谎（写着 no-profile，却仍读历史）"

    def test_default_on(self):
        self.assertTrue(pf.usable())

    def test_no_profile_turns_off(self):
        self.assertFalse(pf.usable(no_profile=True))

    def test_source_turns_off(self):
        self.assertFalse(pf.usable(has_source=True))

    def test_both_off(self):
        self.assertFalse(pf.usable(no_profile=True, has_source=True))


class CliProfileWiringTest(unittest.TestCase):
    """`--no-profile` 必须**读和写一起关**。

    为什么不只测 `usable()`：那测的是函数，坏的是函数与 CLI 之间那一行（F-36）。
    这里把 `vd.analyze` 与两个画像 IO 全打桩，跑真的 `main_source_values`，看它有没有去读历史。
    """

    GATE = "旗子写着 no-profile 却仍在读基线——读的人以为它没看历史"

    def setUp(self):
        import contextlib
        import io
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import check_schema

        self.cs = check_schema
        self.quiet = contextlib.redirect_stdout
        self.io, self.sys = io, sys

        self.calls = {"load": 0, "save": 0}
        self._real = (check_schema.vd.analyze, check_schema.profile.load_latest,
                      check_schema.profile.save)

        def fake_analyze(client, table, source=None, limit=None, dsn=None, prev=None,
                         claims=None):
            # `claims` 也要收：`main_source_values` 会把行级认领传下去（D-91），
            # 桩函数少一个形参就等于断言「这条接线不存在」——而这个测试只想看画像的接线。
            return {
                "rows_scanned": 1, "domains_checked": [], "exit": 0, "findings": [],
                "coverage": [], "source": source or "db",
                # `status` 是 payload 契约的一部分（K-17 之后屏幕标签只读它）：假 payload 也得给，
                # 少一个键就等于把「契约里没这个字段」当成事实钉进测试。
                "status": "ok",
                "profile": {"schema_hash": "x", "snapshot": {"_rows": 1, "columns": {}},
                            "baseline": {"used": prev is not None,
                                         "reason": "ok" if prev else "no_baseline",
                                         "run_at": datetime(2026, 12, 12, 12, 0)}},
            }

        check_schema.vd.analyze = fake_analyze
        check_schema.profile.load_latest = lambda ds, dsn=None: self.calls.__setitem__(
            "load", self.calls["load"] + 1) or None
        check_schema.profile.save = lambda *a, **kw: self.calls.__setitem__(
            "save", self.calls["save"] + 1)

    def tearDown(self):
        (self.cs.vd.analyze, self.cs.profile.load_latest, self.cs.profile.save) = self._real

    def _run(self, argv):
        buf = self.io.StringIO()
        with self.quiet(buf):
            code = self.cs.main_source_values(argv)
        return code, buf.getvalue()

    def _base(self):
        return ["--client=client_mes", "--table=biz_defect_record"]

    def test_no_profile_reads_nothing_and_writes_nothing(self):
        code, out = self._run(self._base() + ["--no-profile"])
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, {"load": 0, "save": 0})
        self.assertIn("--no-profile 关了", out)

    def test_default_reads_and_writes(self):
        code, out = self._run(self._base())
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, {"load": 1, "save": 1})
        self.assertIn("没有过去的自己", out)

    def test_source_reads_nothing(self):
        _code, out = self._run(self._base() + ["--source=whatever.csv"])
        self.assertEqual(self.calls, {"load": 0, "save": 0})
        self.assertIn("--source 探头文件不是同一条语料", out)


if __name__ == "__main__":
    unittest.main()
