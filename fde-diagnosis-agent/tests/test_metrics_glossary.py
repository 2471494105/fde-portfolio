# -*- coding: utf-8 -*-
"""指标辞典的登记簿：报告里出现的每个字段，必须在这里有中文定义。

## 这个测试存在的原因

2026-12-01 出过一次事故：首页把 `kw_rate`（结论要点覆盖率）写成了
「设备事实回指」，还据此宣布「这一项退步了」。真正的设备事实回指是
逐条的 `fact_checked`，那一项 46 条全对、没有退步。

**根因不是算错，是字段没有中文定义**——每次解释都是一次即兴发挥，而即兴发挥
会把两个名字相近的指标捏成一个。所以把「定义」也当成可执行的断言：

1. `run_eval.py` 里 summary 的每个键，必须在 metrics_glossary.GLOSSARY 有 cn 与 how；
2. 每条定义的 cn 不重复（重复就说明两个字段在说同一件事，或者混了）；
3. 反向防呆：kw_rate 的名字里不许出现「设备事实」，设备事实回指必须是 fact_checked。

第 3 条是这次事故的直接解药：它把「张冠李戴」这个错误变成一条会红的断言。
"""

import ast
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.metrics_glossary import AXES, GLOSSARY, RULES  # noqa: E402

RUN_EVAL = ROOT / "eval" / "run_eval.py"
REPORT_GLOB = "report_2*.json"  # 只认「report_YYYYMMDD_HHMM」这种正式报告，不认 report_eval.json


def summary_keys_from_source():
    """从源码 AST 里取 summary 字典的字面键。

    比读报告更早发现问题：改了代码但还没重跑时，报告里没有新字段，
    只读报告就测不出来。
    """
    tree = ast.parse(RUN_EVAL.read_text(encoding="utf-8"))
    keys = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "summary" for t in node.targets):
            continue
        if not isinstance(node.value, ast.Dict):
            continue
        for k in node.value.keys:
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                keys.append(k.value)
    return keys


class GlossaryCoverageTest(unittest.TestCase):
    def test_source_summary_keys_all_documented(self):
        keys = summary_keys_from_source()
        self.assertGreater(len(keys), 30, "没从源码取到 summary 的键，解析可能失效")
        missing = [k for k in keys if k not in GLOSSARY]
        self.assertEqual(missing, [], f"summary 里有字段没登记中文定义：{missing}")

    def test_reports_on_disk_all_documented(self):
        reports = sorted((ROOT / "eval").glob(REPORT_GLOB))
        if not reports:
            self.skipTest("本地没有正式报告，跳过")
        for p in reports:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "summary" not in data:
                continue
            missing = [k for k in data["summary"] if k not in GLOSSARY]
            self.assertEqual(missing, [], f"{p.name} 的 summary 有字段没登记：{missing}")


class GlossaryQualityTest(unittest.TestCase):
    def test_every_entry_has_cn_and_how(self):
        for k, v in GLOSSARY.items():
            with self.subTest(key=k):
                self.assertTrue(v.get("cn", "").strip(), f"{k} 缺中文名")
                self.assertTrue(v.get("how", "").strip(), f"{k} 缺口径说明")
                self.assertLessEqual(len(v["cn"]), 12, f"{k} 的中文名太长，放不进表格")

    def test_cn_not_duplicated(self):
        seen = {}
        for k, v in GLOSSARY.items():
            cn = v["cn"]
            self.assertNotIn(cn, seen, f"「{cn}」同时出现在 {seen.get(cn)} 和 {k}")
            seen[cn] = k


class MislabelingGuardTest(unittest.TestCase):
    """这次事故的直接解药：两个指标不许再被写成一个。"""

    def test_kw_rate_is_not_device_fact(self):
        cn = GLOSSARY["kw_rate"]["cn"]
        self.assertNotIn("设备事实", cn, "kw_rate 不是设备事实回指，名字里不许出现这四个字")
        self.assertIn("要点", cn, "kw_rate 的量的是结论要点词的覆盖，名字要体现出这一点")

    def test_device_fact_is_fact_checked(self):
        cn = GLOSSARY["fact_checked"]["cn"]
        self.assertIn("设备事实", cn, "「设备事实回指」这个说法必须只归 fact_checked")

    def test_kw_rate_note_says_not_pass_rate(self):
        note = GLOSSARY["kw_rate"].get("note", "")
        self.assertIn("不是通过率", note, "kw_rate 的分母是关键词组数，不是用例数，必须在 note 里写明")


class RulesTest(unittest.TestCase):
    def test_axes_complete(self):
        for ax in ("code_hash", "grader_hash", "cases_hash", "seed_hash"):
            self.assertIn(ax, AXES)
            self.assertTrue(AXES[ax].strip())

    def test_rules_not_empty(self):
        self.assertGreaterEqual(len(RULES), 4)


if __name__ == "__main__":
    unittest.main()
