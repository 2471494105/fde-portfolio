"""S5 值域抽查单测：把「只改数据不改 schema」的四类变更钉成断言。

每条都成对：正例（干净数据不报）+ 反例（真改了必须报，且档位对）。
"""

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.ds import value_domain as vd


def _csv(rows, header):
    p = Path(tempfile.mkdtemp()) / "probe.csv"
    lines = [",".join(header)] + [",".join(r) for r in rows]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def _claims(path=None):
    """真登记（`eval/value_claims.json`）。测试要用真登记跑真样本：
    桩一份假的，就测不到「登记与样本对得上」这件事本身。"""
    import json
    p = Path(path) if path else Path(__file__).resolve().parents[1] / "eval" / "value_claims.json"
    return json.loads(p.read_text(encoding="utf-8"))["entries"]


class TestRange(unittest.TestCase):
    DOM = {"range": [0, 100]}

    def test_clean(self):
        self.assertEqual(vd.check_range("c", ["91", "88", "75"], self.DOM), [])

    def test_percent_to_fraction_is_breaking(self):
        f = vd.check_range("conf_pct", ["0.91", "0.88"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)
        self.assertIn("缩小 100 倍", f[0]["message"])

    def test_dirty_value_does_not_mask_scale_change(self):
        """T12 的核心：库里躺一个 150（÷100 后是 1.5）不许把真实量纲跳变洗成「只是超范围」。

        旧写法按 max 判，1.5 > 1 就判不出来；现在按中位数，0.88 照样在 (0,1] 里。
        """
        vals = ["0.91", "0.88", "0.75", "0.9", "1.5", "-0.1", "0.92", "0.8", "0.81", "0.87"]
        f = vd.check_range("conf_pct", vals, self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)
        self.assertIn("缩小 100 倍", f[0]["message"])
        # 量纲拒跑的同时，越界值仍单独报出来——一种问题不许吞掉另一种
        self.assertEqual([x["severity"] for x in f[1:]], [vd.RED])

    def test_dirty_value_alone_is_not_scale_evidence(self):
        """成对的另一半：量纲没变、只有脏值，不许拒跑，否则每次同步都误拦。"""
        vals = ["91", "88", "75", "90", "150", "-10", "92", "80", "81", "87"]
        f = vd.check_range("conf_pct", vals, self.DOM)
        self.assertNotIn(vd.BREAKING, {x["severity"] for x in f})
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertNotIn("量纲疑似", f[0]["message"])

    def test_single_huge_value_is_not_magnify(self):
        """一个 9999 不许把整列判成放大 100 倍：中位数 91 远不到 1000。"""
        vals = ["91", "88", "75", "90", "9999", "92", "80", "81", "87", "86"]
        f = vd.check_range("c", vals, self.DOM)
        self.assertNotIn(vd.BREAKING, {x["severity"] for x in f})

    def test_one_row_still_judged(self):
        """n=1 不加护栏：中位数就是该值本身，与旧写法同风险面，不为好看而放宽。"""
        f = vd.check_range("c", ["0.5"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)

    def test_magnify_is_breaking(self):
        f = vd.check_range("c", ["9100", "8800"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)
        self.assertIn("放大", f[0]["message"])

    def test_out_of_range_is_red_by_default(self):
        f = vd.check_range("c", ["91", "150", "-10"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertEqual(f[0]["samples"], [150.0, -10.0])

    def test_range_severity_is_retired(self):
        """列级降档已退役（D-91）：它会把同一列将来任何一条真脏值一起放过。"""
        dom = dict(self.DOM, range_severity="yellow")
        with self.assertRaises(ValueError) as cm:
            vd.check_range("c", ["91", "150"], dom)
        self.assertIn("已退役", str(cm.exception))

    def test_claimed_row_is_yellow_and_names_the_row(self):
        """登记过的行报黄，并且把行号印在屏幕上——认领不是「整列变黄」，是「这几行」。"""
        f = vd.check_range("conf_pct", ["91", "150", "88"], self.DOM,
                           row_keys=["4", "5", "6"],
                           claims={"5": {"ok": True, "due": "2027-03-31"}})
        self.assertEqual([x["severity"] for x in f], [vd.YELLOW])
        self.assertIn("行 5", f[0]["message"])
        self.assertIn("2027-03-31", f[0]["message"])

    def test_unclaimed_row_survives_the_claim(self):
        """同一列里新来一条没登记的越界 → 仍然红。这是整个改造的意义所在。"""
        f = vd.check_range("conf_pct", ["150", "-10"], self.DOM,
                           row_keys=["5", "6"],
                           claims={"5": {"ok": True, "due": "2027-03-31"}})
        self.assertEqual([x["severity"] for x in f], [vd.YELLOW, vd.RED])
        self.assertIn("无登记", f[1]["message"])
        self.assertIn("行 6", f[1]["message"])

    def test_column_severity_beside_a_claim_raises(self):
        """两个开关互相盖住：同一列既有列级档位又有行级认领 → 抛错，不许谁先谁赢。"""
        dom = dict(self.DOM, severity="yellow")
        with self.assertRaises(ValueError) as cm:
            vd.check_range("c", ["150"], dom, row_keys=["5"],
                           claims={"5": {"ok": True, "due": "2027-03-31"}})
        self.assertIn("互相盖住", str(cm.exception))

    def test_expired_claim_goes_back_to_red(self):
        """过期不续就是藏：那一行回到红，并且屏幕要说清「是登记过期」。"""
        ent = {"ok": False, "bad": "登记已过期（due 2026-01-01）", "due": "2026-01-01"}
        f = vd.check_range("c", ["150"], self.DOM, row_keys=["5"], claims={"5": ent})
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("已过期", f[0]["message"])

    def test_no_claim_means_row_keys_are_not_required(self):
        """没有认领时 row_keys 可以不传：老调用点一行不用改。"""
        f = vd.check_range("c", ["91", "150"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.RED)

    def test_no_range_declared_means_no_check(self):
        """日期列、枚举列不该被拿去比数值——这是跑真数据时抓到的自己的 bug。"""
        self.assertEqual(vd.check_range("install_dt", ["2025/03/12"], {"format": "%Y/%m/%d"}), [])

    def test_non_numeric_value(self):
        f = vd.check_range("c", ["91", "abc"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("不是数值", f[0]["message"])


class TestEnum(unittest.TestCase):
    DOM = {"enum": ["NG", "OK"]}

    def test_clean(self):
        self.assertEqual(vd.check_enum("judge", ["NG", "OK"], self.DOM), [])

    def test_new_value_is_yellow_with_list(self):
        f = vd.check_enum("judge", ["NG", "RECHECK"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.YELLOW)
        self.assertEqual(f[0]["samples"], ["RECHECK"])


class TestFormat(unittest.TestCase):
    DOM = {"format": "%Y/%m/%d"}

    def test_clean(self):
        self.assertEqual(vd.check_format("dt", ["2025/03/12"], self.DOM), [])

    def test_whole_column_switched_is_breaking(self):
        f = vd.check_format("dt", ["2025-03-12", "2025-04-01"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)
        self.assertIn("%Y-%m-%d", f[0]["message"])

    def test_partial_mismatch_is_red(self):
        f = vd.check_format("dt", ["2025/03/12", "2025-04-01"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.RED)

    def test_garbage_is_breaking(self):
        f = vd.check_format("dt", ["not-a-date"], self.DOM)
        self.assertEqual(f[0]["severity"], vd.BREAKING)


class TestEmpty(unittest.TestCase):
    def test_allow_empty_is_note(self):
        f = vd.check_empty("equip_no", ["", "cx-101"], {"allow_empty": True})
        self.assertEqual(f[0]["severity"], vd.NOTE)

    def test_not_allowed_is_yellow(self):
        f = vd.check_empty("equip_no", ["", "cx-101"], {})
        self.assertEqual(f[0]["severity"], vd.YELLOW)

    def test_no_empty_no_finding(self):
        self.assertEqual(vd.check_empty("c", ["a", "b"], {}), [])


class TestAnalyzeOnRealSamples(unittest.TestCase):
    def test_real_registry_and_real_csv(self):
        """登记必须对得上仓库里的真样本。

        `defect_logs` 这份夹具故意留了三处越界：第 4 行 2027/01/01（未来）、
        第 5、6 行 150 与 -10（超域）。加 future 判据之前 2027 那行没人看得见，
        所以这条断言从「只有 conf_pct 一条」改成两条——是判据补齐后的事实，
        不是为了让测试变绿而放宽。

        2026-12-12 再改（D-91）：这三处改在 `eval/value_claims.json` **按行**认领。
        判据本身仍默认红（`test_no_claim_means_every_row_is_red` 守着这一条），
        只有登记点名的那几行报黄——列级降档（`range_severity` / `future_severity`）退役。
        所以这里必须把真登记喂进去：不喂就是 `analyze` 的默认严格口径，整表会红。
        """
        dev = vd.analyze("client_a", "devices", claims=_claims())
        self.assertEqual(dev["exit"], 0, dev["findings"])
        # 第一次跑没有基线：drift 留一条表级「没跑」；`equip_no` 登记了 allow_empty，报 note。
        # 另有一条 note 说明这张表没有列登记 `temporal_role="event"`——停更判据不可能红。
        # 这三条都是 2026-12-12 加 baseline 后的事实，不是为了让测试变绿而放宽。
        self.assertEqual({(f["column"], f["check"], f["severity"]) for f in dev["findings"]},
                         {("equip_no", "empty", "note"),
                          ("(表)", "drift", "yellow"),
                          ("(表)", "stale", "note")})

        logs = vd.analyze("client_a", "defect_logs", claims=_claims())
        self.assertEqual(logs["exit"], 0, logs["findings"])
        self.assertEqual({(f["column"], f["check"], f["severity"]) for f in logs["findings"]},
                         {("conf_pct", "range", "yellow"), ("captured_at", "future", "yellow"),
                          ("(表)", "drift", "yellow"), ("(表)", "stale", "note")})
        # 黄的那两条必须说清是哪几行——认领的证据在行号上，不在颜色上。
        msgs = {" ".join(f["message"] for f in logs["findings"] if f["column"] == c)
                for c in ("conf_pct", "captured_at")}
        self.assertTrue(any("行 5、6" in m for m in msgs), msgs)
        self.assertTrue(any("行 4" in m for m in msgs), msgs)

    def test_no_claim_means_every_row_is_red(self):
        """不给登记 → 三处越界全红、exit 1。证明黄是登记给的，不是判据松了。"""
        logs = vd.analyze("client_a", "defect_logs")
        self.assertEqual(logs["exit"], 1, logs["findings"])
        reds = [(f["column"], f["check"]) for f in logs["findings"] if f["severity"] == vd.RED]
        self.assertEqual(sorted(reds), [("captured_at", "future"), ("conf_pct", "range")])

    def test_every_claim_points_at_a_really_violating_row(self):
        """登记不许悬空：每一条都要在真样本里命中一行，且那一行真的违约。

        这条挡的是「登记写得像生效了、其实行号早就漂了」——那种情况下判据会把黄给错行，
        而屏幕上一切看起来都正常。运行时不报，是因为它属于登记本身的质量，闸来守。
        """
        rows = list(vd.observe_values(Path(__file__).resolve().parents[1]
                                      / "data/sandbox/from_client/defect_records.csv")[0])
        by_id = {str(r.get("rec_id")): r for r in rows}
        hit = 0
        for e in _claims():
            self.assertIn(str(e["row_id"]), by_id, e)
            v = by_id[str(e["row_id"])][e["column"]]
            if e["reason"] == vd.CLAIM_RANGE:
                lo, hi = 0, 100
                self.assertTrue(float(v) < lo or float(v) > hi, (e, v))
            elif e["reason"] == vd.CLAIM_FUTURE:
                self.assertGreater(datetime.strptime(v.strip(), "%Y/%m/%d %H:%M"),
                                   datetime.now(), (e, v))
            hit += 1
        self.assertGreater(hit, 0, "一条登记都没有，这条等于没跑")

    def test_quantum_shift_on_real_shape_is_breaking(self):
        p = _csv([["1", "0.91", "CX-101", "2号工位", "划伤", "B20261101", "NG", "N"],
                  ["2", "0.88", "CX-101", "2号工位", "划伤", "B20261101", "NG", "N"]],
                 ["rec_id", "conf_pct", "equip_no", "work_station", "defect_name",
                  "lot_no", "judge", "is_ok"])
        r = vd.analyze("client_a", "defect_logs", path=p)
        self.assertEqual(r["exit"], 3, r["findings"])
        cols = {f["column"] for f in r["findings"] if f["severity"] == "breaking"}
        self.assertIn("conf_pct", cols)

    def test_limit_caps_scan(self):
        p = _csv([[str(i), "91"] for i in range(5)], ["rec_id", "conf_pct"])
        rows, n = vd.observe_values(p, limit=3)
        self.assertEqual(n, 3)
        self.assertEqual(len(rows), 3)


class TestEmptyRequiredFallback(unittest.TestCase):
    """空值档位要看登记的另一半：列可空就不该报「声明不允许空」。

    `conf_pct` 在登记里 required=false、库里 nullable，旧写法每个空值都报 yellow——
    那不是数据问题，是判据只读了 domains、没读 columns。
    """

    def test_nullable_column_is_note(self):
        f = vd.check_empty("conf_pct", ["", "90"], {}, required=False)
        self.assertEqual(f[0]["severity"], vd.NOTE)
        self.assertIn("列可空", f[0]["message"])

    def test_not_null_column_is_yellow(self):
        f = vd.check_empty("judge", ["", "OK"], {}, required=True)
        self.assertEqual(f[0]["severity"], vd.YELLOW)

    def test_explicit_allow_empty_wins_over_required(self):
        f = vd.check_empty("c", [""], {"allow_empty": True}, required=True)
        self.assertEqual(f[0]["severity"], vd.NOTE)

    def test_unknown_required_falls_back_to_not_allowed(self):
        """没有登记元数据时不许默默放行，维持旧口径。"""
        f = vd.check_empty("c", [""], {})
        self.assertEqual(f[0]["severity"], vd.YELLOW)


class TestFuture(unittest.TestCase):
    """已发生的时间戳不该在未来。格式对、类型对、字段语义对，三条判据都看不见这一层。"""

    FMT = {"format": "%Y-%m-%d %H:%M"}
    NOW = datetime(2026, 6, 1, 12, 0)

    def test_past_is_clean(self):
        self.assertEqual(vd.check_future("t", ["2026-05-31 09:00"], self.FMT, now=self.NOW), [])

    def test_future_is_red(self):
        f = vd.check_future("t", ["2027-01-01 08:00"], self.FMT, now=self.NOW)
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertEqual(f[0]["check"], "future")

    def test_within_tolerance_is_not_reported(self):
        """跨时区误标是小时级：UTC 与本地的最大错位 14 小时，容差之内不算错。"""
        now = datetime(2026, 6, 1, 0, 0)
        self.assertEqual(vd.check_future("t", ["2026-06-01 20:00"], self.FMT, now=now), [])

    def test_planned_role_is_exempt(self):
        """排产、计划停机本来就在未来，显式登记后豁免。"""
        dom = dict(self.FMT, temporal_role="planned")
        self.assertEqual(vd.check_future("t", ["2027-01-01 08:00"], dom, now=self.NOW), [])

    def test_no_format_means_no_check(self):
        self.assertEqual(vd.check_future("t", ["2027-01-01"], {}, now=self.NOW), [])

    def test_unparsable_is_skipped_not_double_reported(self):
        """解析不了归 check_format 报，这里再记一笔等于一个问题报两次。"""
        self.assertEqual(vd.check_future("t", ["not-a-date"], self.FMT, now=self.NOW), [])

    def test_empty_is_ignored(self):
        self.assertEqual(vd.check_future("t", ["", None], self.FMT, now=self.NOW), [])

    def test_future_severity_is_retired(self):
        """列级降档退役（D-91）：未来这一档改按行认领，见下面两条。"""
        dom = dict(self.FMT, future_severity="yellow")
        with self.assertRaises(ValueError) as cm:
            vd.check_future("t", ["2027-01-01 08:00"], dom, now=self.NOW)
        self.assertIn("已退役", str(cm.exception))

    def test_claimed_row_is_yellow_and_names_the_row(self):
        f = vd.check_future("t", ["2026-05-31 09:00", "2027-01-01 08:00"], self.FMT,
                            now=self.NOW, row_keys=["4", "5"],
                            claims={"5": {"ok": True, "due": "2027-03-31"}})
        self.assertEqual([x["severity"] for x in f], [vd.YELLOW])
        self.assertIn("行 5", f[0]["message"])

    def test_unclaimed_future_row_stays_red(self):
        """登记只抵它点名的那一行：同一列再来一条未来时间，照样红。"""
        f = vd.check_future("t", ["2027-01-01 08:00"], self.FMT, now=self.NOW,
                            row_keys=["9"],
                            claims={"5": {"ok": True, "due": "2027-03-31"}})
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("行 9", f[0]["message"])

    def test_expired_claim_turns_the_row_red(self):
        ent = {"ok": False, "bad": "登记已过期（due 2026-01-01）", "due": "2026-01-01"}
        f = vd.check_future("t", ["2027-01-01 08:00"], self.FMT, now=self.NOW,
                            row_keys=["4"], claims={"4": ent})
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertIn("已过期", f[0]["message"])


class TestLoadClaims(unittest.TestCase):
    """登记本身的四条不变量。写坏一律抛错——「看不懂就当没登记」是最坏的静默。"""

    DOMS = {"conf_pct": {"range": [0, 100]}}
    TODAY = date(2026, 12, 12)
    GOOD = {"src_table": "defect_logs", "row_id": 5, "column": "conf_pct",
            "reason": "range_out_of_bounds", "why": "夹具", "due": "2027-03-31"}

    def test_good_entry_is_usable(self):
        idx = vd.load_claims([self.GOOD], "defect_logs", self.DOMS, today=self.TODAY)
        self.assertTrue(idx["conf_pct"]["5"]["ok"])

    def test_expired_entry_is_kept_but_not_usable(self):
        """过期不抛：它过去真生效过。但那一行必须回到红，理由要能传到屏幕上。"""
        ent = dict(self.GOOD, due="2026-01-01")
        idx = vd.load_claims([ent], "defect_logs", self.DOMS, today=self.TODAY)
        self.assertFalse(idx["conf_pct"]["5"]["ok"])
        self.assertIn("已过期", idx["conf_pct"]["5"]["bad"])

    def test_other_tables_are_ignored(self):
        ent = dict(self.GOOD, src_table="devices")
        self.assertEqual(vd.load_claims([ent], "defect_logs", self.DOMS,
                                        today=self.TODAY), {})

    def test_none_means_no_registry(self):
        """读不到登记 → 空字典，调用方按严格办；不能当成「全部登记过」。"""
        self.assertEqual(vd.load_claims(None, "defect_logs", self.DOMS, today=self.TODAY), {})

    def test_broken_entries_raise(self):
        cases = {
            "unknown_column": dict(self.GOOD, column="conf"),
            "unknown_reason": dict(self.GOOD, reason="because"),
            "no_row_id": {k: v for k, v in self.GOOD.items() if k != "row_id"},
            "no_why": dict(self.GOOD, why=" "),
            "no_due": dict(self.GOOD, due=""),
            "bad_due": dict(self.GOOD, due="2027/03/31"),
        }
        for name, ent in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    vd.load_claims([ent], "defect_logs", self.DOMS, today=self.TODAY)

    def test_non_list_raises(self):
        with self.assertRaises(TypeError):
            vd.load_claims({"entries": []}, "defect_logs", self.DOMS, today=self.TODAY)


class TestCoverage(unittest.TestCase):
    """声明的取值里有值从未出现——布尔列全 true 时下游筛选等于没写。"""

    DOM = {"expected_values": ["false", "true"]}

    def test_both_seen_is_clean(self):
        self.assertEqual(vd.check_coverage("is_active", ["true", "false"], self.DOM), [])

    def test_all_true_is_yellow(self):
        f = vd.check_coverage("is_active", ["true"] * 46, self.DOM)
        self.assertEqual(f[0]["severity"], vd.YELLOW)
        self.assertEqual(f[0]["check"], "coverage")
        self.assertEqual(f[0]["samples"], ["false"])

    def test_case_insensitive(self):
        """库里是 str(True)='True'，CSV 里是 'TRUE'，声明写 'true'——三者是同一件事。"""
        self.assertEqual(vd.check_coverage("is_active", ["True", "False"], self.DOM), [])

    def test_no_expected_values_means_no_check(self):
        self.assertEqual(vd.check_coverage("c", ["x"], {}), [])

    def test_only_yellow_never_red(self):
        """客户真没有停用项是业务事实，不是数据错误：只上清单，不拦路。"""
        f = vd.check_coverage("is_active", ["true"], self.DOM)
        self.assertNotIn(f[0]["severity"], (vd.RED, vd.BREAKING))


class TestDerived(unittest.TestCase):
    """派生列和它的来源列对不上。区间只能抓「离谱」，抓不住「算错了但还在区间内」。"""

    DOM = {"derived_from": {"formula": "(sample_qty - defect_qty) * 100.0 / sample_qty",
                            "tolerance": 0.01}}

    @staticmethod
    def _rows(sample, defect, rate):
        return [{"sample_qty": sample, "defect_qty": defect, "pass_rate": rate}]

    def test_exact_match_is_clean(self):
        self.assertEqual(
            vd.check_derived("pass_rate", self._rows(30, 1, 96.67), self.DOM, ["96.67"]), [])

    def test_two_decimal_rounding_is_clean(self):
        """库里存两位小数，四舍五入误差必须容得下，否则每次都是假红。"""
        self.assertEqual(
            vd.check_derived("pass_rate", self._rows(30, 2, 93.33), self.DOM, ["93.33"]), [])

    def test_mismatch_is_red(self):
        f = vd.check_derived("pass_rate", self._rows(100, 2, 95.0), self.DOM, ["95.0"])
        self.assertEqual(f[0]["severity"], vd.RED)
        self.assertEqual(f[0]["check"], "derived")

    def test_missing_source_skips_instead_of_defaulting_zero(self):
        """defect_qty 取不到时代 0 会算出 100%，把缺失伪装成一次完美批次。"""
        rows = [{"sample_qty": 30, "defect_qty": None, "pass_rate": 100.0}]
        self.assertEqual(vd.check_derived("pass_rate", rows, self.DOM, ["100.0"]), [])

    def test_zero_division_skips(self):
        self.assertEqual(
            vd.check_derived("pass_rate", self._rows(0, 0, 100.0), self.DOM, ["100.0"]), [])

    def test_no_formula_means_no_check(self):
        self.assertEqual(vd.check_derived("c", [{"a": 1}], {}, ["1"]), [])

    def test_unsafe_formula_is_rejected(self):
        """公式来自 JSON，JSON 是配置不是代码；不许借求值拿到进程权限。"""
        dom = {"derived_from": {"formula": "__import__('os').system('echo hi')"}}
        with self.assertRaises(ValueError):
            vd.check_derived("c", [{"a": 1}], dom, ["1"])


class TestFindingsCounts(unittest.TestCase):
    """判据必须报「看了多少」：checked + skipped 才是分母（AGENTS.md 第十六节第 1 条）。

    这一组同时是反证：每条的输入都是旧代码下**静默通过**的那种，
    断言不看结论（都是 []），只看分母有没有被记下来。
    """

    def test_list_behaviour_is_unchanged(self):
        """43 处 `assertEqual(check_x(...), [])` 靠这条：空则相等，非空按内容比。"""
        self.assertEqual(vd.Findings(), [])
        self.assertEqual(vd.Findings([{"a": 1}]), [{"a": 1}])
        self.assertIsInstance(vd.Findings(), list)

    def test_range_reports_each_skip_reason(self):
        f = vd.check_range("v", ["", "abc", "50"], {"range": [0, 100]})
        self.assertEqual(f.checked, 1)
        self.assertEqual(f.skipped, {"empty": 1, "non_numeric": 1})
        self.assertEqual(f.considered, 3)

    def test_derived_one_row_compared_out_of_many(self):
        """200 行只比 1 行——旧输出是 []，和全比过长得一样。"""
        rows = [{"a": "1", "b": "1", "p": str(i)} for i in range(200)]
        f = vd.check_derived("p", rows, {"derived_from": {"formula": "a*b"}}, ["1"] + [""] * 199)
        self.assertEqual(f.checked, 1)
        self.assertEqual(f.skipped.get("stored_missing"), 199)

    def test_derived_division_by_zero_is_counted(self):
        rows = [{"a": "10", "b": "0", "p": "1"} for _ in range(5)]
        f = vd.check_derived("p", rows, {"derived_from": {"formula": "a/b"}}, ["1"] * 5)
        self.assertEqual(f.checked, 0)
        self.assertEqual(f.skipped.get("formula_unevaluable"), 5)

    def test_future_counts_unparsable(self):
        f = vd.check_future("t", ["不是时间", "2026-01-01 08:00:00"],
                            {"format": "%Y-%m-%d %H:%M:%S"}, now=datetime(2026, 12, 12))
        self.assertEqual(f.skipped.get("unparsable"), 1)
        self.assertEqual(f.checked, 1)

    def test_coverage_denominator_is_declared_values(self):
        f = vd.check_coverage("flag", ["true", "true", ""],
                              {"expected_values": ["true", "false"]})
        self.assertEqual(f.checked, 2)              # 分母是「声明了几个取值」
        self.assertEqual(f.skipped.get("empty"), 1)
        self.assertEqual(len(f), 1)                 # false 从未出现

    def test_not_applicable_counts_as_zero(self):
        """没声明 range 的列不算「跳过了 10 个」，否则 coverage 段全是噪音。"""
        f = vd.check_range("v", ["x"] * 10, {})
        self.assertEqual(f.considered, 0)
        self.assertEqual(f.skipped, {})

    def test_analyze_exposes_coverage(self):
        p = _csv([["1", "91"], ["2", ""]], ["rec_id", "conf_pct"])
        r = vd.analyze("client_a", "defect_logs", path=p)
        names = {(c["column"], c["check"]) for c in r["coverage"]}
        self.assertIn(("conf_pct", "range"), names)
        self.assertIn(("conf_pct", "empty"), names)
        # 这一列没声明 derived_from，不该占分母
        self.assertNotIn(("conf_pct", "derived"), names)

    def test_idle_judge_is_reported_as_yellow(self):
        """全列缺值 → 一个都没判。旧代码返回 []，报告上是个绿灯。"""
        p = _csv([["1", ""], ["2", ""]], ["rec_id", "conf_pct"])
        r = vd.analyze("client_a", "defect_logs", path=p)
        idle = [f for f in r["findings"] if "空转" in f["message"]]
        self.assertTrue(idle, r["findings"])
        self.assertTrue(all(f["severity"] == "yellow" for f in idle))


class TestFormatJudgesTypeNotRendering(unittest.TestCase):
    """`check_format` 判「是不是真时间」，不判「像不像它自己的渲染结果」。

    2026-12-12 改：`analyze` 曾经把原值按 `dom["format"]` 渲染成字符串再交给本判据，
    判据再按同一个 format 解析回来——它验证的是自己的渲染产物，任何 format 覆盖不到的
    精度（秒、微秒、时区）永远通过。一手依据 GX《Why we don't do transformations for
    Expectations (and when we do)》：转换属于 ETL，**不属于验证**（V3 已废弃
    `parse_strings_as_datetimes`）。
    """

    TZ = timezone(timedelta(hours=8))

    def test_datetime_with_tz_but_no_percent_z_is_a_note(self):
        """库里有 tz、登记没写 %z → 留痕，但不判错（错的是登记不全，不是数据）。"""
        dom = {"format": "%Y-%m-%d %H:%M"}
        r = vd.check_format("t", [datetime(2027, 1, 1, 8, 0, tzinfo=self.TZ),
                                  datetime(2027, 1, 2, 8, 0, tzinfo=self.TZ)], dom)
        self.assertEqual([f["severity"] for f in r], ["note"], r)
        self.assertIn("2/2", r[0]["message"])

    def test_naive_datetime_but_registry_wants_tz_is_breaking(self):
        """整列都不符 → breaking（拒跑），不是 red。

        只有"部分不符"才配 red：那说明有新边界的数据混进来。
        整列不符说明**这一列的语义与登记不是一回事**，这时任何下游结论都不可信。
        """
        dom = {"format": "%Y-%m-%d %H:%M%z"}
        r = vd.check_format("t", [datetime(2027, 1, 1, 8, 0)], dom)
        self.assertEqual(r[0]["severity"], "breaking", r)

    def test_pure_date_ok_for_date_format_breaking_for_datetime_format(self):
        self.assertEqual(len(vd.check_format("d", [date(2027, 1, 1)], {"format": "%Y-%m-%d"})), 0)
        r = vd.check_format("d", [date(2027, 1, 1)], {"format": "%Y-%m-%d %H:%M"})
        self.assertEqual(r[0]["severity"], "breaking", r)

    def test_analyze_feeds_raw_values_not_rendered_ones(self):
        """钉住 `analyze` 里那一行接线：给判据的是 raw，不是 `_text()` 渲染后的文本。

        为什么非补不可：上面几条测的是判据函数本身。把 `analyze` 的参数从 `raw` 改回
        `values`，那几条**全绿**——函数对、接线错，正好是「牙好、眼瞎」，
        也正是第十六节要的第四件事（反证必须改到能红的那个位置）。

        只有库路径分得出来：CSV 路径下 `raw` 与 `_text(raw)` 是同一个字符串。
        """
        from unittest import mock

        rows = [{"rec_id": 1, "captured_at": datetime(2027, 1, 1, 8, 0, tzinfo=self.TZ)}]
        reg = {
            "observed_via": "db", "source_path": "(public.t)", "key_columns": ["rec_id"],
            "domains": {"captured_at": {"format": "%Y-%m-%d %H:%M",
                                        "temporal_role": "actual", "allow_empty": True}},
            "columns": [{"name": "captured_at", "required": False}],
        }
        with mock.patch("app.ds.source_schema.load", return_value=reg), \
                mock.patch.object(vd, "observe_values_db", return_value=(rows, 1)):
            r = vd.analyze("client_fake", "t", dsn="postgresql://u:p@localhost:5432/db")

        fmt = [f for f in r["findings"] if f["check"] == "format"]
        self.assertTrue(fmt, r["findings"])
        self.assertEqual(fmt[0]["severity"], "note", fmt)
        self.assertIn("带时区", fmt[0]["message"])

    def test_string_path_unchanged(self):
        """CSV 路径的值本来就是字：那时按 format 解析才成立，行为不许变。"""
        dom = {"format": "%Y-%m-%d"}
        self.assertEqual(len(vd.check_format("d", ["2027-01-01"], dom)), 0)
        self.assertEqual(vd.check_format("d", ["2027/01/01"], dom)[0]["severity"], "breaking")

    def test_seconds_survive_into_the_future_check(self):
        """带 tz 的原值能和 naive 的 now 比，不该落进 tz_uncomparable。

        旧路：原值先渲染成 `%Y-%m-%d %H:%M`（不带 %z）再解析 → 拿到的是 naive，
        时区在那一步就没了，比较永远在 naive 之间做。
        """
        dom = {"format": "%Y-%m-%d %H:%M"}
        r = vd.check_future("t", [datetime(2027, 1, 1, 8, 0, 0, 500000, tzinfo=self.TZ)],
                            dom, now=datetime(2026, 12, 12))
        self.assertEqual(r.skipped["tz_uncomparable"], 0, r)
        self.assertEqual(len(r), 1)
        self.assertIn("08:00:00.500000", r[0]["samples"][0])


def _f(sev, reason=None):
    """造一条 finding。`reason=None` 走 `_finding` 的默认（violation）——
    测试里要能同时覆盖「字段存在」和「老 payload 缺字段」两种形状。
    `not_judged` 现在必须带原因码（K-22），这里统一给 `EMPTY_RUN`，
    码本身的行为另有专门用例。"""
    if reason is None:
        return vd._finding("c", "k", sev, "m")
    if reason == vd.NOT_JUDGED:
        return vd._finding("c", "k", sev, "m", reason=reason, why=vd.EMPTY_RUN)
    return vd._finding("c", "k", sev, "m", reason=reason)


class TestTableStatus(unittest.TestCase):
    """K-17：表级档位一词一义；K-18：`reason` 与 `severity` 正交，只有 violation 进档位。

    2026-12-12 之前表级写的是 `"ok" if not findings else "warn"`：凡是「只有 note」的表都记 warn，
    而 warn 在别处一直表示「有值越线了」。一张没人登记 `temporal_role` 的表于是天天假黄。
    K-18 又补了另一半：黄也可能是「没判成」（空转、漂移没跑），那种黄同样不该染成 warn。
    """

    def test_note_only_is_skipped_not_warn(self):
        self.assertEqual(vd.table_status([_f(vd.NOTE, vd.NOT_JUDGED)]), "skipped")

    def test_yellow_is_warn(self):
        self.assertEqual(vd.table_status([_f(vd.YELLOW)]), "warn")

    def test_not_judged_yellow_is_skipped(self):
        """空转 / 漂移没跑：颜色是黄，但它不是「有值越线」。"""
        self.assertEqual(vd.table_status([_f(vd.YELLOW, vd.NOT_JUDGED)]), "skipped")

    def test_not_judged_never_hides_a_real_violation(self):
        """真黄在场时，没判成的那几条不能把 warn 洗成 skipped。"""
        got = vd.table_status([_f(vd.YELLOW, vd.NOT_JUDGED), _f(vd.YELLOW)])
        self.assertEqual(got, "warn")

    def test_red_beats_note(self):
        """一条 note 不许把真红洗成黄。"""
        self.assertEqual(vd.table_status([_f(vd.RED), _f(vd.NOTE, vd.NOT_JUDGED)]), "red")

    def test_breaking_beats_everything(self):
        got = vd.table_status([_f(vd.BREAKING), _f(vd.RED), _f(vd.YELLOW),
                               _f(vd.NOTE, vd.NOT_JUDGED)])
        self.assertEqual(got, "breaking")

    def test_clean_is_ok(self):
        self.assertEqual(vd.table_status([]), "ok")

    def test_unknown_severity_raises(self):
        """加档位必须同时改映射：宁可炸，也不许新档位默认继承 warn。"""
        with self.assertRaises(ValueError) as cm:
            vd.table_status([_f("blocking")])
        self.assertIn("blocking", str(cm.exception))

    def test_missing_reason_counts_as_violation(self):
        """老 payload（K-18 之前）没有 `reason`：红黄本来都算违约，缺字段不许变成「没判」。"""
        self.assertEqual(vd.table_status([{"severity": vd.YELLOW}]), "warn")

    def test_vocabulary_is_exactly_five_and_reachable(self):
        cases = [[], [_f(vd.NOTE, vd.NOT_JUDGED)], [_f(vd.YELLOW)], [_f(vd.RED)],
                 [_f(vd.BREAKING)], [_f(vd.NOTE, vd.NOT_JUDGED), _f(vd.YELLOW)]]
        self.assertEqual({vd.table_status(c) for c in cases}, set(vd.TABLE_STATUSES))

    def test_real_tables_say_what_they_mean(self):
        """真样本：devices 只有「没判成」（列可空、没登记 event），如实记 skipped；
        defect_logs 有两条黄，都是登记点名的那几行（越界百分比 5/6 行、未来时间戳 4 行）。
        这两个值是改动结果，不是为了让测试变绿放宽。

        2026-12-12（D-87 → D-91）：原来靠列级 `future_severity` / `range_severity` 降黄，
        现在是 `eval/value_claims.json` 按行认领。整表落到 `warn` 而不是 `red`，
        红的消失必须能在登记里逐行找到出处，而不是判据被改松了。"""
        dev = vd.analyze("client_a", "devices", claims=_claims())
        self.assertEqual(dev["status"], "skipped", dev["findings"])
        self.assertTrue(all(f["reason"] == vd.NOT_JUDGED for f in dev["findings"]), dev["findings"])
        logs = vd.analyze("client_a", "defect_logs", claims=_claims())
        self.assertEqual(logs["status"], "warn", logs["findings"])
        self.assertTrue(any(f["severity"] == vd.YELLOW and f["reason"] == vd.VIOLATION
                            for f in logs["findings"]), logs["findings"])


class TestFindingReason(unittest.TestCase):
    """K-18 的两条不变量：红只能是 violation；reason 只认两个值。

    这两条挡在 `_finding` 里而不是靠调用点自觉——18 个调用点里漏一个，
    「我没判」就会顶着红的颜色出场，而那正是这一层要防的事。
    """

    def test_reason_defaults_to_violation(self):
        self.assertEqual(_f(vd.YELLOW)["reason"], vd.VIOLATION)

    def test_red_cannot_be_not_judged(self):
        with self.assertRaises(ValueError) as cm:
            _f(vd.RED, vd.NOT_JUDGED)
        self.assertIn("violation", str(cm.exception))
        with self.assertRaises(ValueError):
            _f(vd.BREAKING, vd.NOT_JUDGED)

    def test_unknown_reason_raises(self):
        with self.assertRaises(ValueError) as cm:
            _f(vd.YELLOW, "probably_fine")
        self.assertIn("probably_fine", str(cm.exception))

    def test_every_real_finding_carries_a_legal_reason(self):
        """真样本全扫一遍：`reason` 存在且合法，红/breaking 一律 violation。"""
        n = 0
        for table in ("devices", "defect_logs"):
            for f in vd.analyze("client_a", table)["findings"]:
                n += 1
                self.assertIn(f["reason"], vd.REASONS, f)
                if f["severity"] in (vd.RED, vd.BREAKING):
                    self.assertEqual(f["reason"], vd.VIOLATION, f)
        self.assertGreater(n, 0, "真样本一条 finding 都没有，这条测试等于没跑")

    def test_not_judged_sites_are_the_five_named_ones(self):
        """登记「哪些调用点标了 not_judged」——新增注释级别的地方要显式改这张表，
        否则「它算不算违约」会随作者心情漂移。

        K-22 起连原因码一起登记：调用点 `(列, 判据)` 与码集合一起钉住，
        新增一处却忘了给码，`_finding` 会抛错，但「给了码却给错」只有这张表能挡。"""
        got = set()
        for table in ("devices", "defect_logs"):
            for f in vd.analyze("client_a", table)["findings"]:
                if f["reason"] == vd.NOT_JUDGED:
                    got.add((f["column"], f["check"]))
        self.assertEqual(got, {("(表)", "drift"), ("(表)", "stale"), ("equip_no", "empty")})

    def test_every_not_judged_finding_carries_a_registered_code(self):
        """每个码都要在真样本里出现过，或至少在 `WHY_CODES` 里登记——
        反向：真样本出现的码必须 ⊂ `WHY_CODES`。"""
        codes = set()
        for table in ("devices", "defect_logs"):
            for f in vd.analyze("client_a", table)["findings"]:
                if f["reason"] == vd.NOT_JUDGED:
                    self.assertIn(f.get("why"), vd.WHY_CODES, f)
                    codes.add(f["why"])
        self.assertTrue(codes, "真样本一条 not_judged 都没有，这条等于没跑")
        self.assertLessEqual(codes, set(vd.WHY_CODES))


class TestWhyInvariants(unittest.TestCase):
    """K-22：原因码是必填的，而且只在「没判」这一侧存在。

    依据：k8s API conventions 对 Condition 的 `Reason` ——
    "Use of the `Reason` field is required."、"may not be empty"、
    "a one-word, CamelCase representation of the category of cause"、
    "intended to be used in concise output … and in summarizing occurrences of causes"。
    """

    def test_not_judged_without_code_raises(self):
        with self.assertRaises(ValueError) as cm:
            vd._finding("c", "k", vd.YELLOW, "m", reason=vd.NOT_JUDGED)
        self.assertIn("原因码", str(cm.exception))

    def test_unknown_code_raises(self):
        with self.assertRaises(ValueError) as cm:
            vd._finding("c", "k", vd.YELLOW, "m", reason=vd.NOT_JUDGED, why="whatever")
        self.assertIn("whatever", str(cm.exception))

    def test_violation_cannot_carry_a_code(self):
        """"为什么没判"对一次真违约没有答案；要描述就写 message。"""
        with self.assertRaises(ValueError):
            vd._finding("c", "k", vd.YELLOW, "m", why=vd.EMPTY_RUN)

    def test_codes_are_unique_and_lowercase(self):
        self.assertEqual(len(set(vd.WHY_CODES)), len(vd.WHY_CODES))
        for c in vd.WHY_CODES:
            self.assertEqual(c, c.lower(), c)
            self.assertNotIn("/", c, "码不许做层级（会让聚合退化成 grep）")


if __name__ == "__main__":
    unittest.main()