"""隔离区认领：登记过的行放行，没登记的行才红。

为什么单独写这一份（2026-12-03，D-54）：
`data_contract` 原来「隔离区非空就红」，而 `check_sync` 每轮故意在隔离区留 1 条
夹具（`scripts/check_sync.py:740`：它同时给 `data_health` 的「比上次多就红」喂输入）。
两把尺子对同一张表提相反要求，谁先跑谁红——本地 30 节里 `data_contract` 那条红
就是这么来的，不是数据脏。

判据本身是纯逻辑（按身份认领、过期作废、读不到注册表就退回严格），不需要库，
所以在这里钉死。真正打库的那一半仍靠 `--only data_contract` 跑一次看。
"""

import sys
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_schema  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "eval" / "quarantine_fixtures.json"


def _row(src_table="defect_logs", row_id=4, reason="ts_in_future"):
    return {"src_table": src_table, "row_id": row_id, "reason": reason,
            "seen_at": None}


def _entry(**over):
    e = {
        "src_table": "defect_logs",
        "row_id": 4,
        "reason": "ts_in_future",
        "why": "check_sync 重放 defect_logs.csv 造的未来时间行，同时给 data_health 的 delta 判据喂输入",
        "due": "2027-03-31",
    }
    e.update(over)
    return e


TODAY = date(2026, 12, 3)


class JudgeQuarantineTest(unittest.TestCase):
    def test_registered_row_is_allowed(self):
        j = check_schema.judge_quarantine([_row()], [_entry()], TODAY)
        self.assertEqual(len(j["allowed"]), 1)
        self.assertFalse(j["unregistered"])
        self.assertFalse(j["expired"])
        self.assertFalse(j["strict"])

    def test_extra_row_is_named(self):
        j = check_schema.judge_quarantine([_row(), _row(row_id=99)], [_entry()], TODAY)
        self.assertEqual(len(j["allowed"]), 1)
        self.assertEqual([r["row_id"] for r in j["unregistered"]], [99])

    def test_identity_is_not_reason(self):
        # 理由一样、身份不同，就是不认：否则「同一种脏」会顺带放行所有同理由的行
        j = check_schema.judge_quarantine([_row(row_id=5)], [_entry()], TODAY)
        self.assertFalse(j["allowed"])
        self.assertEqual(len(j["unregistered"]), 1)

    def test_empty_table_does_not_red(self):
        # 另一条闸没跑过时表是空的：这不是本库的问题，只提示登记了却没见着
        j = check_schema.judge_quarantine([], [_entry()], TODAY)
        self.assertFalse(j["unregistered"])
        self.assertEqual(len(j["missing"]), 1)

    def test_expired_entry_reds_even_if_row_present(self):
        j = check_schema.judge_quarantine([_row()], [_entry(due="2026-12-01")], TODAY)
        self.assertEqual(len(j["expired"]), 1)
        self.assertEqual(j["expired"][0][1], 2)
        self.assertEqual(len(j["unregistered"]), 1)  # 过期登记视为没登记

    def test_due_is_inclusive(self):
        # 到期日当天还算有效，第二天才红：与 D-52 认领过期的口径一致
        j = check_schema.judge_quarantine([_row()], [_entry(due="2026-12-03")], TODAY)
        self.assertEqual(len(j["allowed"]), 1)
        self.assertFalse(j["expired"])

    def test_entry_without_why_is_invalid(self):
        j = check_schema.judge_quarantine([], [_entry(why="  ")], TODAY)
        self.assertEqual(len(j["invalid"]), 1)
        self.assertIn("why", j["invalid"][0]["why"])

    def test_entry_without_due_is_invalid(self):
        j = check_schema.judge_quarantine([], [_entry(due="")], TODAY)
        self.assertEqual(len(j["invalid"]), 1)

    def test_bad_due_date_is_invalid(self):
        j = check_schema.judge_quarantine([], [_entry(due="下个月")], TODAY)
        self.assertEqual(len(j["invalid"]), 1)
        self.assertIn("不是日期", j["invalid"][0]["why"])

    def test_missing_registry_falls_back_to_strict(self):
        # 读不到注册表只能更严，不能更松——放行方向的门一旦读不到证据就打开，等于没有门
        j = check_schema.judge_quarantine([_row()], None, TODAY)
        self.assertTrue(j["strict"])
        self.assertEqual(len(j["unregistered"]), 1)

    def test_row_id_type_does_not_matter(self):
        j = check_schema.judge_quarantine([_row(row_id="4")], [_entry(row_id=4)], TODAY)
        self.assertEqual(len(j["allowed"]), 1)


class ShippedRegistryTest(unittest.TestCase):
    def test_registry_parses_and_is_valid(self):
        entries = check_schema.load_quarantine_fixtures()
        self.assertIsNotNone(entries, "eval/quarantine_fixtures.json 读不到或 entries 不是数组")
        self.assertTrue(entries, "注册表是空的：要么删掉这个文件，要么把该登记的登记上")
        j = check_schema.judge_quarantine([], entries, date.today())
        self.assertFalse(j["invalid"], f"有无效登记：{j['invalid']}")
        self.assertFalse(
            j["expired"],
            "登记过期了：续期要写清凭什么（例如 check_sync 仍在用它喂 data_health 的 delta 判据），"
            "不续就删登记或换掉造它的那行",
        )

    def test_registry_file_is_json(self):
        doc = json.loads(REGISTRY.read_text(encoding="utf-8"))
        self.assertIn("policy", doc, "注册表要写清楚规则，别只留数据")

    def test_loader_returns_none_on_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "broken.json"
            p.write_text("{not json", encoding="utf-8")
            self.assertIsNone(check_schema.load_quarantine_fixtures(p))

    def test_loader_returns_none_when_entries_not_list(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            p.write_text('{"entries": {"a": 1}}', encoding="utf-8")
            self.assertIsNone(check_schema.load_quarantine_fixtures(p))


if __name__ == "__main__":
    unittest.main()
