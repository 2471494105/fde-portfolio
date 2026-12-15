# -*- coding: utf-8 -*-
"""出口字段白名单闸的用例。

这些用例大多是"把已经踩过的坑钉住"：
- `meta.code_hash = 15213764895e` 曾经假红过三份报告，所以有一条专门钉它。
- 11 位纯数字必须仍然红——豁免只给哈希长度，不给手机号长度。
- `report_round3.json` 那批是 list 顶层，不在本闸范围，所以 glob 收窄了，
  那条也钉一下，否则哪天有人"顺手"改回 report_*.json，CI 会突然红七处。
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_egress_fields.py"
ALLOW = ROOT / "egress_allowlist.json"


def _load():
    spec = importlib.util.spec_from_file_location("_egress_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load()


def clean_doc(**over):
    """一份最小的合法报告。"""
    doc = {
        "meta": {"ts": "2026-12-12T00:00:00", "commit": "abc1234", "code_hash": "15213764895e"},
        "summary": {"total": 1},
        "results": [{"id": "T1", "final_head": "设备 A 温度偏高", "claims": []}],
    }
    doc.update(over)
    return doc


class AllowlistFileTest(unittest.TestCase):
    def test_real_file_loads(self):
        allow = gate.load_allowlist(ALLOW)
        for key in ("report_top", "report_meta", "alert_detail", "hash_keys"):
            self.assertIsInstance(allow[key], list)
            self.assertTrue(allow[key], f"{key} 不能是空表")

    def test_underscore_keys_dropped(self):
        allow = gate.load_allowlist(ALLOW)
        self.assertFalse([k for k in allow if k.startswith("_")])

    def test_missing_key_raises(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.json"
            p.write_text(json.dumps({"report_top": [], "report_meta": []}), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                gate.load_allowlist(p)
            self.assertIn("alert_detail", str(ctx.exception))

    def test_duplicate_raises(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.json"
            p.write_text(
                json.dumps(
                    {
                        "report_top": ["meta", "meta"],
                        "report_meta": [],
                        "alert_detail": [],
                        "hash_keys": [],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                gate.load_allowlist(p)
            self.assertIn("重复", str(ctx.exception))


class HashShapeTest(unittest.TestCase):
    def test_code_hash_is_hash_shaped(self):
        # 这条是被现实逼出来的：15213764895e 前 11 位是合法手机号段
        self.assertTrue(gate.is_hash_shaped("15213764895e"))

    def test_eleven_digits_is_not_hash_shaped(self):
        # 手机号长度不被豁免，否则闸就白装了
        self.assertFalse(gate.is_hash_shaped("15213764895"))

    def test_twelve_digits_is_hash_shaped(self):
        # 12 位纯数字只可能是工单号/流水号，不可能是手机号
        self.assertTrue(gate.is_hash_shaped("123456789012"))

    def test_non_hex_twelve_is_not_hash(self):
        self.assertFalse(gate.is_hash_shaped("15213764895z"))


class PiiTest(unittest.TestCase):
    def test_phone(self):
        self.assertEqual(gate.pii_in("联系 13812345678"), "手机号")

    def test_phone_with_prefix_not_cut(self):
        self.assertEqual(gate.pii_in("M-13812345678-01"), "手机号")

    def test_idcard(self):
        self.assertEqual(gate.pii_in("330205199001011234"), "身份证")

    def test_email(self):
        self.assertEqual(gate.pii_in("发到 zhangsan@example.com"), "邮箱")

    def test_clean(self):
        self.assertEqual(gate.pii_in("温度 78.5 摄氏度"), "")

    def test_code_hash_value_not_flagged(self):
        self.assertEqual(gate.pii_in("15213764895e"), "")


class ScanReportTest(unittest.TestCase):
    def setUp(self):
        self.allow = gate.load_allowlist(ALLOW)

    def test_clean_doc_passes(self):
        self.assertEqual(gate.scan_report(clean_doc(), self.allow, "x.json"), [])

    def test_unregistered_top_key(self):
        doc = clean_doc(extra={"a": 1})
        errs = gate.scan_report(doc, self.allow, "x.json")
        self.assertTrue(any("extra" in e for e in errs), errs)

    def test_unregistered_meta_key(self):
        doc = clean_doc()
        doc["meta"]["operator_phone"] = "13812345678"
        errs = gate.scan_report(doc, self.allow, "x.json")
        self.assertTrue(any("operator_phone" in e for e in errs), errs)

    def test_phone_in_free_text(self):
        doc = clean_doc()
        doc["results"][0]["final_head"] = "请拨打 13812345678"
        errs = gate.scan_report(doc, self.allow, "x.json")
        self.assertTrue(any("手机号" in e for e in errs), errs)

    def test_code_hash_not_flagged(self):
        # 真回归：这一份曾经让纯正则版假红
        doc = clean_doc()
        doc["meta"]["code_hash"] = "15213764895e"
        self.assertEqual(gate.scan_report(doc, self.allow, "x.json"), [])

    def test_nested_claim_text_scanned(self):
        doc = clean_doc()
        doc["results"][0]["claims"] = [{"text": "联系人是李工 13812345678", "ref": "r1"}]
        errs = gate.scan_report(doc, self.allow, "x.json")
        self.assertTrue(any("手机号" in e for e in errs), errs)

    def test_non_dict_top(self):
        errs = gate.scan_report([1, 2], self.allow, "x.json")
        self.assertTrue(errs)


class MissingKeysTest(unittest.TestCase):
    def setUp(self):
        self.allow = gate.load_allowlist(ALLOW)

    def test_missing_reported(self):
        errs = gate.missing_keys([{"meta": {"ts": "x"}}], self.allow)
        self.assertTrue(any("report_top" in e for e in errs))
        self.assertTrue(any("report_meta" in e for e in errs))

    def test_full_doc_has_no_missing(self):
        doc = {"meta": {k: "x" for k in self.allow["report_meta"]}}
        for k in self.allow["report_top"]:
            doc.setdefault(k, {})
        self.assertEqual(gate.missing_keys([doc], self.allow), [])


class ReportFilesTest(unittest.TestCase):
    def test_only_dated_reports(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "report_20261212_1010_abc1234.json").write_text("{}", encoding="utf-8")
            (root / "report_round3.json").write_text("[]", encoding="utf-8")
            (root / "report_eval_deepseek24.json").write_text("[]", encoding="utf-8")
            (root / "history.jsonl").write_text("", encoding="utf-8")
            got = [p.name for p in gate.report_files(root)]
            self.assertEqual(got, ["report_20261212_1010_abc1234.json"])

    def test_recurses_into_subdir(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sub = root / "k3"
            sub.mkdir()
            (sub / "report_20261212_1010_abc1234.json").write_text("{}", encoding="utf-8")
            self.assertEqual(len(gate.report_files(root)), 1)

    def test_missing_dir_is_empty(self):
        self.assertEqual(gate.report_files(Path("Z:/nope")), [])


class RealReportsTest(unittest.TestCase):
    """真目录跑一遍。CI 上只有 8 份入库报告，本机 344 份，两种都该绿。"""

    def test_real_eval_dir_green(self):
        allow = gate.load_allowlist(ALLOW)
        files = gate.report_files(ROOT / "eval")
        if not files:
            self.skipTest("eval/ 下没有报告（比如稀疏检出）")
        problems = []
        for fp in files:
            doc = json.loads(fp.read_text(encoding="utf-8"))
            problems += gate.scan_report(doc, allow, fp.name)
        self.assertEqual(problems, [], f"{len(problems)} 处，前三条：{problems[:3]}")


if __name__ == "__main__":
    unittest.main()
