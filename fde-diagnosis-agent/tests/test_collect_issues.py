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


if __name__ == "__main__":
    unittest.main()
