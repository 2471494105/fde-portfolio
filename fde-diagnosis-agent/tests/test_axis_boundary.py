# -*- coding: utf-8 -*-
"""轴分界线的自证：喂坏配置，闸必须红，且红对那一条。

三种违反各一条用例，加一条「扫不到登记册要报未查」和一条真仓库集成。
真仓库那条不是重复——它防的是「闸和配置一起被改歪」。
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_axis_boundary import (  # noqa: E402
    _registry_constants,
    check_axis_boundary,
    find_registries,
)
from app.meta import FIXTURE_FILES, GRADER_FILES  # noqa: E402

import ast  # noqa: E402

# 两份真实存在的文件，用来当"轴里登记的文件"；不存在的那条单独造
G = "eval/conclusion_rules.py"
F = "eval/fixtures/criteria_cases.json"
REG_REL = "eval/criterion_literals.py"


class RegistryScanTest(unittest.TestCase):
    """`{k: {"where": ...}}` 形态的识别——第一版这里出过错，值得单独测。"""

    def test_recognizes_registry_with_variable_value(self):
        # 真实形态：where 是常量，at 是变量（`_AT_042`）。
        # 第一版用 literal_eval 整个 dict，被这个变量卡住，扫到 0 个。
        tree = ast.parse(
            '_AT = "2026-12-01 08:30"\n'
            'REG = {"0.42": {"where": "src:X", "at": _AT}}\n'
        )
        self.assertEqual(_registry_constants(tree), {"REG": 1})

    def test_ignores_dict_without_where(self):
        tree = ast.parse('X = {"a": {"b": 1}}\n')
        self.assertEqual(_registry_constants(tree), {})

    def test_ignores_mixed_dict(self):
        # 一半有 where 一半没有 → 不是纯账本，不认
        tree = ast.parse('X = {"a": {"where": "s"}, "b": {"c": 1}}\n')
        self.assertEqual(_registry_constants(tree), {})


class AxisBoundaryTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel in (G, F, REG_REL):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_healthy_config_passes(self):
        broken, unchecked = check_axis_boundary(
            [G], [F, REG_REL], [(REG_REL, "CRITERION_LITERALS", 3)], root=self.root)
        self.assertEqual(broken, [])
        self.assertEqual(unchecked, [])

    def test_registry_on_grader_axis_is_caught(self):
        """D-27 的原始形态：登记册住在尺子轴的文件里。"""
        broken, _ = check_axis_boundary(
            [G, REG_REL], [F], [(REG_REL, "CRITERION_LITERALS", 3)], root=self.root)
        self.assertTrue(any("不变量3 破" in b and "CRITERION_LITERALS" in b for b in broken),
                        broken)

    def test_registry_on_no_axis_is_caught(self):
        """哪根轴都没登记：改它两根轴都不动，等于改了账本没人知道。"""
        broken, _ = check_axis_boundary(
            [G], [F], [(REG_REL, "CRITERION_LITERALS", 3)], root=self.root)
        self.assertTrue(any("不变量3 破" in b and "哪根轴都没登记" in b for b in broken),
                        broken)

    def test_overlapping_axes_caught(self):
        broken, _ = check_axis_boundary(
            [G, F], [F, REG_REL], [(REG_REL, "CRITERION_LITERALS", 3)], root=self.root)
        self.assertTrue(any("不变量1 破" in b for b in broken), broken)

    def test_missing_file_caught(self):
        broken, _ = check_axis_boundary(
            [G], [F, "eval/fixtures/nope.json"], [], root=self.root)
        self.assertTrue(any("不变量2 破" in b for b in broken), broken)

    def test_empty_scan_is_unchecked_not_pass(self):
        _, unchecked = check_axis_boundary([G], [F], [], root=self.root)
        self.assertTrue(any("没扫到任何" in u for u in unchecked), unchecked)


class RealRepoTest(unittest.TestCase):
    def test_real_repo_passes(self):
        broken, unchecked = check_axis_boundary(
            GRADER_FILES, FIXTURE_FILES, find_registries())
        self.assertEqual(broken, [], "真仓库违反轴分界线：\n" + "\n".join(broken))
        self.assertEqual(unchecked, [], "轴分界线闸有未查项：\n" + "\n".join(unchecked))

    def test_criterion_literals_scanned(self):
        # 闸真正扫到了它，不是"扫不到所以没报"。
        names = {(rel, name) for rel, name, _ in find_registries()}
        self.assertIn((REG_REL, "CRITERION_LITERALS"), names)


if __name__ == "__main__":
    unittest.main()
