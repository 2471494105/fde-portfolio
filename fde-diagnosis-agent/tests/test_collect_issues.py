"""`collect_issues.from_values` 的翻译口径：台账行能不能让页面看见「判了多少」。

这一层不做判定（判定在 `check_schema` 的 source_values 节里），它只做**翻译**。
翻译丢字段，页面就等于没有那个字段——2026-12-12 之前 `note` 级是在 `else: continue`
里被丢掉的，于是「值域判据看不见时区」这件事到台账就断了（DOC-158）。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collect_issues  # noqa: E402


def _payload(findings, coverage=None, baseline=None):
    t = {"table": "biz_defect_record", "findings": findings,
         "coverage": coverage or [], "profile": {"baseline": baseline or {}}}
    return {"client": "client_mes", "tables": [t]}


class FromValuesCounting(unittest.TestCase):
    GATE = "台账行数错 → 中控台报的件数与事实不符"

    def test_red_and_yellow_split_but_both_count(self):
        row = collect_issues.from_values(_payload([
            {"column": "conf_pct", "check": "range", "severity": "red"},
            {"column": "judge", "check": "coverage", "severity": "yellow"},
        ]))
        self.assertEqual(row["check_id"], "source_values")
        self.assertEqual(row["status"], "fail")
        # K-16：两色各占一列，件数进 details（原来 red_count 写 2，列名说红、装的是红+黄）
        self.assertEqual((row["red_count"], row["yellow_count"]), (1, 1))
        self.assertEqual(row["details"]["violation_count"], 2)
        self.assertEqual(row["details"]["red"], 1)
        self.assertEqual(row["details"]["yellow"], 1)

    def test_not_judged_yellow_does_not_raise_the_level(self):
        """空转 / 漂移没跑：颜色是黄，但不是违约 → 不进黄数，整轮不因此变 warn。"""
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "drift", "severity": "yellow", "reason": "not_judged"}]))
        self.assertEqual((row["status"], row["red_count"], row["yellow_count"]), ("skipped", 0, 0))
        self.assertEqual(row["details"]["notes"], ["biz_defect_record:(表):drift"])

    def test_breaking_counts_as_red(self):
        row = collect_issues.from_values(_payload([
            {"column": "c", "check": "breaking", "severity": "breaking"}]))
        self.assertEqual((row["red_count"], row["yellow_count"]), (1, 0))
        self.assertEqual(row["details"]["breaking"], 1)

    def test_yellow_only_is_warn_not_fail(self):
        row = collect_issues.from_values(_payload([
            {"column": "judge", "check": "coverage", "severity": "yellow"}]))
        self.assertEqual(row["status"], "warn")

    def test_clean_is_ok(self):
        row = collect_issues.from_values(_payload([]))
        self.assertEqual((row["status"], row["red_count"]), ("ok", 0))


class FromValuesRedItems(unittest.TestCase):
    """K-20 逐项身份：值域判据要交出「哪几个格子红了」。

    `ids` 只到 `表:列`，同一列被两条判据判红时会撞键；撞了键差集就是噪声，
    比不分项更糟（`app/ds/red_items.py` R3）。所以键里必须带判据名。
    """

    GATE = "没有逐项身份 → 「清掉 3 格、新增 1 格」显示成「持续红」，做事和没做事一样"

    def test_keys_carry_the_check_name(self):
        row = collect_issues.from_values(_payload([
            {"column": "conf_pct", "check": "range", "severity": "red"},
            {"column": "conf_pct", "check": "unit", "severity": "red"}]))
        self.assertEqual(row["details"]["red_items"],
                         ["biz_defect_record:conf_pct:range",
                          "biz_defect_record:conf_pct:unit"])
        self.assertEqual(row["details"]["red_items_total"], 2)
        self.assertNotIn("red_items_dup", row["details"])

    def test_yellow_is_an_item_too(self):
        row = collect_issues.from_values(_payload([
            {"column": "judge", "check": "coverage", "severity": "yellow"}]))
        self.assertEqual(row["details"]["red_items"],
                         ["biz_defect_record:judge:coverage"])

    def test_clean_round_writes_an_explicit_empty(self):
        """干净的一轮要写空集：「判过、没有项」，读侧才敢说「清掉了」。"""
        row = collect_issues.from_values(_payload([]))
        self.assertEqual(row["details"]["red_items"], [])
        self.assertNotIn("red_items_omitted", row["details"])

    def test_not_judged_findings_are_not_items(self):
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "drift", "severity": "yellow", "reason": "not_judged"}]))
        self.assertEqual(row["details"]["red_items"], [])

    def test_contract_declares_it_cannot_enumerate(self):
        """隔离行没有主键（那条注写在 `from_contract` 里）——如实写「列不出来」。"""
        row = collect_issues.from_contract(
            {"fail": ["pk_unique"], "quarantine": {"rows": 5, "reasons": {"dup": 5}}})
        self.assertEqual(row["details"]["red_items_omitted"], "not_enumerable")
        self.assertEqual(row["details"]["red_items_total"], 6)


class FromValuesVisibility(unittest.TestCase):
    """note 与分母：判据看不见的那部分必须到达台账。"""

    GATE = "note 被静默丢掉 → 页面只剩「红 2 件」，读的人以为值域该看的都看了"

    def test_note_is_kept_and_not_counted(self):
        row = collect_issues.from_values(_payload([
            {"column": "captured_at", "check": "format", "severity": "note"},
            {"column": "conf_pct", "check": "range", "severity": "red"},
        ]))
        self.assertEqual(row["red_count"], 1)          # note 不进件数
        self.assertEqual(row["details"]["notes"], ["biz_defect_record:captured_at:format"])

    def test_coverage_keeps_only_thin_cells(self):
        row = collect_issues.from_values(_payload(
            [{"column": "conf_pct", "check": "range", "severity": "red"}],
            coverage=[
                {"column": "conf_pct", "check": "range", "checked": 199,
                 "considered": 200, "skipped": {"empty": 1}},
                {"column": "judge", "check": "coverage", "checked": 2,
                 "considered": 2, "skipped": {}},
            ]))
        thin = row["details"]["coverage"]
        self.assertEqual(len(thin), 1, thin)          # 判全了的不进 details
        self.assertEqual((thin[0]["column"], thin[0]["checked"], thin[0]["considered"]),
                         ("conf_pct", 199, 200))

    def test_baseline_is_reported_when_used(self):
        row = collect_issues.from_values(_payload(
            [], baseline={"used": True, "run_at": "2026-12-12 12:14:00"}))
        self.assertEqual(row["details"]["baseline"], {"used": True,
                                                      "run_at": "2026-12-12 12:14:00"})

    def test_baseline_absent_is_reported_as_reason(self):
        row = collect_issues.from_values(_payload(
            [], baseline={"used": False, "reason": "no_baseline"}))
        self.assertEqual(row["details"]["baseline"],
                         {"used": False, "reason": "no_baseline"})


class FromValuesFifthState(unittest.TestCase):
    """第五态 `skipped`（K-14）：只有 note 的轮次不许写成 ok。

    这条测的不是措辞。写成 ok 的后果是中控台全绿，而那一轮**一条结论都没下**——
    和「判过且干净」同一个颜色（AGENTS.md 第十六节第 1 条）。
    """

    GATE = "只有 note 的一轮记成 ok → 假绿：读的人以为值域/停更全过了一遍"

    def test_note_only_is_skipped_not_ok(self):
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "stale", "severity": "note"},
        ]))
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["red_count"], 0)                 # 不冒充件数
        # K-22 口径修正：这条 finding 没有 `reason=not_judged`（老 payload / note 级违约），
        # 它在 `notes` 里留痕，但**不算「没判」**——两个字段回答的是两个问题。
        self.assertEqual(row["details"]["notes"], ["biz_defect_record:(表):stale"])
        self.assertEqual(row["details"]["not_judged"], 0)
        self.assertEqual(row["details"]["not_judged_by_why"], {})

    def test_note_with_reason_counts_as_not_judged(self):
        """同一条 note，只要标了 `reason=not_judged`，就必须进没判数与原因桶。"""
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "stale", "severity": "note",
             "reason": "not_judged", "why": "temporal_unregistered"},
        ]))
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["details"]["not_judged"], 1)
        self.assertEqual(row["details"]["not_judged_by_why"], {"temporal_unregistered": 1})

    def test_old_payload_without_why_is_not_silently_dropped(self):
        """老 row 没 `why`：要显式记成 `unrecorded`——「记不下来原因」不是「没有原因」。"""
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "drift", "severity": "yellow", "reason": "not_judged"},
        ]))
        self.assertEqual(row["details"]["not_judged"], 1)
        self.assertEqual(row["details"]["not_judged_by_why"], {"unrecorded": 1})


class FromValuesNotJudgedItems(unittest.TestCase):
    """A-7/A-9：逐格身份要落库；兜底码只认一处常量。"""

    def test_items_carry_the_cell_key(self):
        row = collect_issues.from_values(_payload([
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "temporal_unregistered"},
            {"column": "conf_pct", "check": "range", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
        ]))
        items = row["details"]["not_judged_items"]
        self.assertEqual(len(items), 2)
        self.assertIn("biz_defect_record:captured_at:future=temporal_unregistered", items)
        self.assertIn("biz_defect_record:conf_pct:range=column_nullable", items)
        self.assertEqual(row["details"]["not_judged_items_total"], 2)
        self.assertFalse(row["details"]["not_judged_items_truncated"])

    def test_default_code_comes_from_the_single_constant(self):
        """A-9：`unrecorded` 不许在调用点写字符串副本。"""
        from app.ds import value_domain as vd
        self.assertIn(vd.UNRECORDED, vd.READ_SIDE_WHY)
        self.assertNotIn(vd.UNRECORDED, vd.WHY_CODES)   # 写侧不许产出它
        src = (Path(collect_issues.__file__)).read_text(encoding="utf-8")
        self.assertNotIn('or "unrecorded"', src)
        self.assertIn("vd.UNRECORDED", src)

    def test_items_are_capped_and_flag_says_so(self):
        """截断口径与 `red_items.CAP` 同源：清单只留样本，真数照报。"""
        many = [{"column": f"c{i}", "check": "range", "severity": "yellow",
                 "reason": "not_judged", "why": "column_nullable"}
                for i in range(collect_issues.dsred.CAP + 5)]
        row = collect_issues.from_values(_payload(many))
        d = row["details"]
        self.assertEqual(len(d["not_judged_items"]), collect_issues.dsred.CAP)
        self.assertEqual(d["not_judged_items_total"], collect_issues.dsred.CAP + 5)
        self.assertTrue(d["not_judged_items_truncated"])

    def test_second_code_for_one_cell_is_kept_as_conflict(self):
        """A-4：同一格两个码时，分桶保第一个，第二个进冲突清单——不许被 `setdefault` 吞掉。"""
        row = collect_issues.from_values(_payload([
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "tz_unstated"},
        ]))
        d = row["details"]
        self.assertEqual(d["not_judged"], 1)                       # 还是一格
        self.assertEqual(d["not_judged_by_why"], {"column_nullable": 1})
        self.assertEqual(d["not_judged_why_conflict_total"], 1)
        self.assertEqual(d["not_judged_why_conflict"],
                         ["biz_defect_record:captured_at:future=column_nullable|tz_unstated"])

    def test_same_code_twice_is_not_a_conflict(self):
        """同一个码报两次不是冲突，别把重复当矛盾。"""
        row = collect_issues.from_values(_payload([
            {"column": "c", "check": "range", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
            {"column": "c", "check": "range", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
        ]))
        self.assertEqual(row["details"]["not_judged_why_conflict_total"], 0)
        self.assertEqual(row["details"]["not_judged"], 1)

    def test_note_does_not_swallow_red(self):
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "stale", "severity": "note"},
            {"column": "captured_at", "check": "future", "severity": "red"},
        ]))
        self.assertEqual(row["status"], "fail", "有红必须还是 fail，skipped 不得盖掉它")

    def test_note_does_not_swallow_yellow(self):
        row = collect_issues.from_values(_payload([
            {"column": "(表)", "check": "stale", "severity": "note"},
            {"column": "conf_pct", "check": "range", "severity": "yellow"},
        ]))
        self.assertEqual(row["status"], "warn")

    def test_clean_stays_ok_even_with_coverage(self):
        row = collect_issues.from_values(_payload(
            [], coverage=[{"column": "conf_pct", "check": "range", "checked": 200,
                           "considered": 200, "skipped": {}}]))
        self.assertEqual(row["status"], "ok", "没有 note 就是 ok，别把干净轮次也标成没判")

    def test_judged_and_considered_are_totalled_across_tables(self):
        # skipped 时靠这两个数区分「一个值都没判」和「判了 201 个值、只差停更」。
        payload = {"client": "client_mes", "tables": [
            {"table": "a", "findings": [{"column": "(表)", "check": "stale",
                                         "severity": "note"}],
             "coverage": [{"column": "x", "check": "range", "checked": 199,
                           "considered": 200, "skipped": {"empty": 1}}],
             "profile": {}},
            {"table": "b", "findings": [], "coverage": [
                {"column": "y", "check": "coverage", "checked": 2,
                 "considered": 2, "skipped": {}}], "profile": {}},
        ]}
        row = collect_issues.from_values(payload)
        self.assertEqual(row["status"], "skipped")
        self.assertEqual((row["details"]["judged"], row["details"]["considered"]), (201, 202))


class FromValuesShapeHonesty(unittest.TestCase):
    """B-1（写侧）/B-2：计数只认整数；冲突按**格**数，不按条目数。

    写侧也在做 `int(...)` 强转：`"3"` 被悄悄当 3，`[1]` 把整个 collect 作业打崩，
    而崩点在写台账之前——上一条 run 就成了「最新的自己」。读不懂要给 0 并记一笔。
    """

    def test_conflict_total_counts_cells_not_entries(self):
        """B-2：一格叠三个码时会产生两条记录，但「同格异码」的单位是格。"""
        row = collect_issues.from_values(_payload([
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "tz_unstated"},
            {"column": "captured_at", "check": "future", "severity": "yellow",
             "reason": "not_judged", "why": "empty_run"},
        ]))
        d = row["details"]
        self.assertEqual(len(d["not_judged_why_conflict"]), 2)   # 两个「第二个码」
        self.assertEqual(d["not_judged_why_conflict_total"], 1)  # 但只有一格

    def test_two_cells_conflict_counts_two(self):
        row = collect_issues.from_values(_payload([
            {"column": "a", "check": "c", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
            {"column": "a", "check": "c", "severity": "yellow",
             "reason": "not_judged", "why": "tz_unstated"},
            {"column": "b", "check": "c", "severity": "yellow",
             "reason": "not_judged", "why": "column_nullable"},
            {"column": "b", "check": "c", "severity": "yellow",
             "reason": "not_judged", "why": "empty_run"},
        ]))
        self.assertEqual(row["details"]["not_judged_why_conflict_total"], 2)

    def test_bad_coverage_shapes_do_not_crash_and_are_counted(self):
        """`[1]` / `"abc"` 不许把作业打崩；`"3"` / `3.7` 不许被悄悄读成 3。"""
        for bad in ([1], "abc", "3", 3.7, True):
            with self.subTest(bad=repr(bad)):
                row = collect_issues.from_values(_payload(
                    [], coverage=[{"column": "x", "check": "range",
                                   "checked": bad, "considered": bad}]))
                d = row["details"]
                self.assertIsInstance(d["judged"], int)
                self.assertEqual(d["judged"], 0)          # 读不懂就是 0
                self.assertEqual(d["coverage_unreadable"], 1)

    def test_good_coverage_is_not_flagged(self):
        row = collect_issues.from_values(_payload(
            [], coverage=[{"column": "x", "check": "range",
                           "checked": 3, "considered": 4}]))
        self.assertEqual(row["details"]["coverage_unreadable"], 0)
        self.assertEqual(row["details"]["judged"], 3)


if __name__ == "__main__":
    unittest.main()
