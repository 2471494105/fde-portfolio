# -*- coding: utf-8 -*-
"""护栏清单本身也要有人守。

没有这一条，护栏会悄悄消失：删掉一个测试类、或者手滑把 `GATE` 那行删了，
它就静默降级成快照——而 `scripts/test_report.py` 只会显示"快照多了一条"，
没人看得出来看守少了一条。

所以钉三件事：条数不许缩水、理由必须写全、核心几类必须还在。
"""

import sys
import unittest
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

import gatelib  # noqa: E402

# 当前基线：67 条（含本文件的 4 条）。只许往上加；要减必须在这行留下理由。
GATE_FLOOR = 67

# 这几类护栏没了，等于整个评测的可信度没了——不靠条数兜，单独点名。
REQUIRED_PREFIXES = (
    "ReferenceSolutionRegressionTest",   # 已知好答案必须全绿
    "CriteriaHoleTest",                  # 判据空洞必须能红
    "JudgeVerdictTest",                  # 三态裁决
    "RealBankBindingTest",               # 字面量有来源
)


@lru_cache(maxsize=1)
def _all_cases():
    # tests/ 没有 __init__.py，不能按包 discover；默认把 tests/ 当顶层目录，
    # 模块名是 test_x。与 scripts/test_report.py 用的加载方式保持一致。
    loader = unittest.TestLoader()
    suite = loader.discover(str(ROOT / "tests"))
    return list(gatelib.iter_cases(suite))


class GateInventoryTest(unittest.TestCase):
    GATE = "护栏清单：条数不许缩水、理由必须写全、核心类别必须还在"

    def test_gate_count_not_shrinking(self):
        gates, _ = gatelib.split(_all_cases())
        self.assertGreaterEqual(
            len(gates), GATE_FLOOR,
            f"护栏从 {GATE_FLOOR} 降到 {len(gates)}：是删了测试，还是把 GATE 那行弄丢了？"
            f"后者会让它静默降级成快照。")

    def test_every_gate_has_a_readable_reason(self):
        bad = [c.id() for c in _all_cases() if gatelib.malformed_gate(c) is not None]
        self.assertEqual(bad, [], "这些测试打了 GATE 但理由缺失/太短，等于没说明守的是什么")

    def test_core_gate_classes_still_present(self):
        ids = [c.__class__.__name__ for c in _all_cases()]
        missing = [p for p in REQUIRED_PREFIXES if p not in ids]
        self.assertEqual(missing, [], f"核心护栏类不见了：{missing}")

    def test_gates_span_multiple_files(self):
        """护栏全缩在一个文件里，说明分层已经退化了。"""
        mods = {c.__class__.__module__ for c in _all_cases() if gatelib.gate_reason(c)}
        self.assertGreaterEqual(len(mods), 4, f"护栏只分布在 {sorted(mods)}")


if __name__ == "__main__":
    unittest.main()
