# -*- coding: utf-8 -*-
"""指纹方案的回归：hash 必须与换行风格无关。

跑法（在项目根目录）：
    venv\\Scripts\\python.exe -m unittest tests.test_meta_hash -v

背景（2026-11-30 实测）：旧实现对工作区字节直接取 hash，于是同一份代码在
`core.autocrlf=true` 的机器上会被 checkout 成 CRLF，指纹随之变成另一串
（`a5b01981482a` vs `bc8c2033ac62`），而两次都没有任何告警。
四轴存在的意义是"这份报告能不能和旧报告横比"，尺子自己会漂就等于没有这把尺子。

这里只测纯函数：给两个内容相同、换行不同的临时目录，要求算出同一个 hash。
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import meta  # noqa: E402


class HashSchemeTest(unittest.TestCase):
    """换行风格不该改变指纹；方案换了必须能从 meta 里看出来。"""

    # 用 BEHAVIOR_FILES 里的第一项当探针：只造它一个文件，其余缺失项会退化成
    # 文件名 hash（两次一致），所以两次结果的差异只可能来自这个文件的字节。
    PROBE = meta.BEHAVIOR_FILES[0]

    def _code_hash_of(self, body):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / self.PROBE
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body)
            old = meta.ROOT
            meta.ROOT = root
            try:
                meta.code_hash.cache_clear()
                return meta.code_hash()
            finally:
                meta.ROOT = old
                meta.code_hash.cache_clear()

    def test_crlf_does_not_change_hash(self):
        lf = "# 注释\nx = 1\n".encode("utf-8")
        crlf = lf.replace(b"\n", b"\r\n")
        self.assertEqual(
            self._code_hash_of(lf), self._code_hash_of(crlf),
            "换行风格改变了指纹——换台机器（core.autocrlf 不同）基线就静默失效")

    def test_content_change_still_changes_hash(self):
        # 反向断言：归一化不能把"内容真的变了"也抹平，否则这把尺子就废了。
        a = "x = 1\n".encode("utf-8")
        b = "x = 2\n".encode("utf-8")
        self.assertNotEqual(self._code_hash_of(a), self._code_hash_of(b))

    def test_scheme_is_declared(self):
        # 方案换了必须可判：报告 meta 带 hash_scheme，才分得清"代码变了"和"算法换了"。
        self.assertEqual(meta.HASH_SCHEME, "lf-v2")
        self.assertEqual(meta.stamp().get("hash_scheme"), meta.HASH_SCHEME)


class FixtureAxisTest(unittest.TestCase):
    """夹具（判据的考卷）不能进判据轴。

    背景（2026-12-01）：`eval/fixtures/*.json` 原来登记在 GRADER_FILES 里，于是
    "补一条真反例"会改掉 grader_hash，把基线判成"尺子不同轴"。结果是判据唯一
    能证明自己"不会把对的判死"的动作，反而最贵——17 条夹具里只有 2 条来自真实
    输出，误杀率至今不可估。

    拆开之后要守住两件事，缺一条这根轴就白拆：
      ① 改考卷不动尺子（否则死锁原样回来）；
      ② 改尺子必须动尺子（否则拆的时候把判法也漏出去了，闸变成摆设）。
    """

    def _hashes_with(self, mutate=None):
        """在临时根目录里造出全部指纹输入，改一处，返回 (grader, fixture)。"""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for rel in meta.GRADER_FILES + meta.FIXTURE_FILES:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("baseline\n", encoding="utf-8")
            if mutate:
                mutate(root)
            old = meta.ROOT
            meta.ROOT = root
            try:
                meta.grader_hash.cache_clear()
                meta.fixture_hash.cache_clear()
                return meta.grader_hash(), meta.fixture_hash()
            finally:
                meta.ROOT = old
                meta.grader_hash.cache_clear()
                meta.fixture_hash.cache_clear()

    def test_fixture_change_does_not_move_grader_hash(self):
        # 逐个改**全部**夹具，不只第一份：只改 [0] 的话，有人把 verdict_cases.json
        # 粘回 GRADER_FILES 时这条仍然绿（那条被改的是另一份），只剩结构性断言在拦。
        # 2026-12-01 反证实测：只改 [0] 时 4 条里红 2 条；改成全改之后红 3 条。
        def add_real_case(root):
            for rel in meta.FIXTURE_FILES:
                (root / rel).write_text(
                    'baseline\n{"id": "h2-real", "source": "real"}\n', encoding="utf-8")

        g1, f1 = self._hashes_with()
        g2, f2 = self._hashes_with(add_real_case)
        self.assertEqual(
            g1, g2,
            "补一条夹具就把判据轴挪了——历史报告会被误判成不可比，死锁原样回来")
        self.assertNotEqual(f1, f2, "补了夹具却不显示——那这根轴没起作用")

    def test_criterion_literals_is_on_fixture_axis(self):
        """点名：判据字面量登记册必须在考卷轴、不在尺子轴（2026-12-02，D-27）。

        上面那条泛化测试改的是 `FIXTURE_FILES` 里**所有**文件，测的是共性；
        有人把这个文件移出 `FIXTURE_FILES` 时它仍然绿（还剩两个 json 可改）。
        这条测的是这一个：它不参与 judge()，改它就不许动尺子。
        """
        self.assertIn("eval/criterion_literals.py", meta.FIXTURE_FILES)
        self.assertNotIn("eval/criterion_literals.py", meta.GRADER_FILES)

        def touch_literals(root):
            (root / "eval/criterion_literals.py").write_text(
                "baseline\n# 时点重算\n", encoding="utf-8")

        g1, f1 = self._hashes_with()
        g2, f2 = self._hashes_with(touch_literals)
        self.assertEqual(g1, g2,
                         "改了字面量登记册却动了尺子轴——D-27 的死锁原样回来")
        self.assertNotEqual(f1, f2, "改了登记册却不显示——那这根轴没起作用")

    def test_judge_change_still_moves_grader_hash(self):
        # 反向断言：拆轴不能把判法一起漏出去，否则尺子改了也没人知道。
        def stricter(root):
            (root / "eval/conclusion_rules.py").write_text(
                "baseline\n# 新增一条反向断言\n", encoding="utf-8")

        g1, _ = self._hashes_with()
        g2, _ = self._hashes_with(stricter)
        self.assertNotEqual(g1, g2, "改了判法而判据轴不动——这把尺子已经失效")

    def test_no_fixture_file_in_grader_axis(self):
        # 结构性：有人把夹具粘回 GRADER_FILES，上面两条仍会绿（他只是又加了一处），
        # 这条才会红。
        #
        # 2026-12-02 改：原来还断言「FIXTURE_FILES 全在 eval/fixtures/ 下」，
        # 那是把形状当规则。判据字面量登记册 `eval/criterion_literals.py`
        # 同样一次都不参与 judge()，按 meta.py 的分界线属于考卷，但它不在
        # fixtures 目录里——旧断言会把正确定位的文件判成违规。
        # 真正要守的只有一句：**同一个文件不许同时算两个轴**。
        self.assertEqual([f for f in meta.GRADER_FILES if "fixtures/" in f], [])
        overlap = set(meta.GRADER_FILES) & set(meta.FIXTURE_FILES)
        self.assertEqual(overlap, set(),
                         f"同一个文件同时被登记成尺子和考卷：{sorted(overlap)}")
        for f in meta.FIXTURE_FILES:
            self.assertTrue((meta.ROOT / f).exists(),
                            f"考卷轴登记了不存在的文件：{f}")


if __name__ == "__main__":
    unittest.main()
