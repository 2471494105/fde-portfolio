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
    AXIS_TABLE,
    _registry_constants,
    check_axis_boundary,
    find_registries,
)
from app.meta import BEHAVIOR_FILES, FIXTURE_FILES, GRADER_FILES  # noqa: E402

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


class AxisTableTest(unittest.TestCase):
    """2026-12-04（D-84）：从「只比一对轴」扩到「按轴表两两判」。

    老口径（`axes=None`）把 grader 与 fixture 都当可比性轴，重叠即红，语义是对的
    但对**六根轴只覆盖了一对**。新口径按 `AXIS_TABLE` 判，并允许诊断轴与可比性轴
    重叠——前提是有人写理由。
    """

    PROMPT_REL = "app/graph/prompts.py"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel in (G, F, REG_REL, self.PROMPT_REL):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_two_comparable_axes_sharing_a_file_is_caught(self):
        """code 与 grader 同时登记一个文件：改它到底废哪份结论，说不清。"""
        axes = (("code", [G], True), ("grader", [G, REG_REL], True))
        broken, _ = check_axis_boundary([], [], [], root=self.root,
                                        axes=axes, overlap_ok={})
        self.assertTrue(any("不变量1 破" in b and "code" in b and "grader" in b
                            for b in broken), broken)

    def test_unregistered_diagnostic_overlap_is_caught(self):
        """诊断轴与可比性轴共享文件，但没人写理由 → 红（不是「一律不许重叠」）。"""
        axes = (("code", [G, self.PROMPT_REL], True),
                ("prompt", [self.PROMPT_REL], False))
        broken, _ = check_axis_boundary([], [], [], root=self.root,
                                        axes=axes, overlap_ok={})
        self.assertTrue(any("不变量4 破" in b and self.PROMPT_REL in b
                            for b in broken), broken)

    def test_registered_diagnostic_overlap_passes(self):
        """同一形状，理由写进 allowlist 就不红——这是与「一律不许重叠」的分界。"""
        axes = (("code", [G, self.PROMPT_REL], True),
                ("prompt", [self.PROMPT_REL], False))
        broken, _ = check_axis_boundary([], [], [], root=self.root, axes=axes,
                                        overlap_ok={self.PROMPT_REL: "定位轴，非豁免"})
        self.assertEqual([b for b in broken if "不变量" in b], [], broken)

    def test_stale_overlap_entry_is_caught(self):
        """理由腐烂：登记了重叠，而实际已经没重叠了。"""
        axes = (("code", [G], True), ("prompt", [self.PROMPT_REL], False))
        broken, _ = check_axis_boundary([], [], [], root=self.root, axes=axes,
                                        overlap_ok={self.PROMPT_REL: "过期理由"})
        self.assertTrue(any("不变量5 破" in b and self.PROMPT_REL in b
                            for b in broken), broken)

    def test_no_axes_value_is_unchecked(self):
        """可比性轴全空时不冒充通过（老口径的「算空气」在新口径下仍然要报）。"""
        axes = (("code", [], True), ("prompt", [self.PROMPT_REL], False))
        _, unchecked = check_axis_boundary([], [], [], root=self.root,
                                           axes=axes, overlap_ok={})
        self.assertTrue(any("算空气" in u for u in unchecked), unchecked)


class RealRepoFullAxisTest(unittest.TestCase):
    """真仓库跑全轴口径——防「闸和 AXIS_TABLE 一起被改歪」。"""

    def test_real_repo_passes_on_all_axes(self):
        broken, unchecked = check_axis_boundary(
            GRADER_FILES, FIXTURE_FILES, find_registries(), axes=AXIS_TABLE)
        self.assertEqual(broken, [], "真仓库违反轴分界线：\n" + "\n".join(broken))
        self.assertEqual(unchecked, [], "轴分界线闸有未查项：\n" + "\n".join(unchecked))

    def test_grader_files_not_in_behavior_axis(self):
        """D-83 的形态：判据文件一旦进行为轴，改跑法也会废基线。

        这条是显式断言而不是靠不变量1 间接发现——不变量1 红了只说「重叠」，
        说不出**为什么这一对最贵**。
        """
        self.assertEqual(set(GRADER_FILES) & set(BEHAVIOR_FILES), set())


if __name__ == "__main__":
    unittest.main()
