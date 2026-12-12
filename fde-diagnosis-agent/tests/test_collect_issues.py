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
        self.assertEqual(row["red_count"], 2)          # 红黄都算件数
        self.assertEqual(row["details"]["red"], 1)
        self.assertEqual(row["details"]["yellow"], 1)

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


if __name__ == "__main__":
    unittest.main()
