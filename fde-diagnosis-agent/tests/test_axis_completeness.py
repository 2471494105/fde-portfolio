# -*- coding: utf-8 -*-
"""轴完整性闸的自证：喂坏集合，闸必须红，且红对那一条。

为什么这些用例值得写：这道闸的全部价值就是「有人把新文件加进来，它会叫」。
一条永远绿的闸和没有闸等价，所以四种违反各配一条，再加真仓库集成与两条
「D-4 本体真的进轴了」的断言。
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_axis_completeness import (  # noqa: E402
    OFF_AXIS,
    ROOTS,
    audit,
    axis_table,
    closure,
    deps_of,
    module_index,
)
from app.meta import BEHAVIOR_FILES  # noqa: E402


class ImportResolutionTest(unittest.TestCase):
    """import 关系怎么解析——闭包算错，闸就守错了地方。"""

    def setUp(self):
        self.index = {"app.x": "app/x.py", "app.x.y": "app/x/y.py"}

    def test_absolute_import(self):
        found = deps_of("app/p.py", "import app.x\n", self.index)
        self.assertIn("app.x", found)

    def test_from_package_imports_submodule(self):
        # 真实形态：`from app.ds import pg`——info 在 app.ds，真正被用的是 app.ds.pg。
        # 第一版只收了 `app.ds`，`pg.py` 于是落在闭包外，闸对它瞎。
        found = deps_of("app/p.py", "from app.x import y\n", self.index)
        self.assertIn("app.x.y", found)

    def test_relative_import_resolves_against_package(self):
        found = deps_of("app/x/z.py", "from . import y\n", self.index)
        self.assertIn("app.x.y", found)

    def test_relative_dotdot(self):
        found = deps_of("app/x/z.py", "from .. import x\n", self.index)
        self.assertIn("app.x", found)

    def test_symbol_is_not_a_module(self):
        # `from app.x.y import Thing`：Thing 是类，不是模块——靠 index 过滤掉。
        found = deps_of("app/p.py", "from app.x.y import Thing\n", self.index)
        self.assertNotIn("app.x.y.Thing", found)
        self.assertIn("app.x.y", found)

    def test_broken_syntax_is_skipped_not_crash(self):
        found = deps_of("app/p.py", "def f(:\n", self.index)
        self.assertEqual(found, set())


class ClosureTest(unittest.TestCase):
    """闭包要真的 transitive；根找不到必须显式报错，不能静默空集合。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "app").mkdir()
        (self.root / "app" / "p.py").write_text("from app import q\n", encoding="utf-8")
        (self.root / "app" / "q.py").write_text("from app import r\n", encoding="utf-8")
        (self.root / "app" / "r.py").write_text("", encoding="utf-8")
        (self.root / "app" / "far.py").write_text("", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_transitive(self):
        got = closure(self.root, roots=("app/p.py",))
        self.assertEqual(got, {"app/p.py", "app/q.py", "app/r.py"})

    def test_unreachable_stays_out(self):
        got = closure(self.root, roots=("app/p.py",))
        self.assertNotIn("app/far.py", got)

    def test_missing_root_raises(self):
        with self.assertRaises(LookupError):
            closure(self.root, roots=("app/nope.py",))

    def test_package_index_strips_dunder_name(self):
        # 包里多一个 `__init__.py` 时，它按**包名**登记（app），不按文件名（app.__init__）。
        # 否则 `from app import q` 解析出的 "app" 在索引里找不到，整条链就断在门口。
        (self.root / "app" / "__init__.py").write_text("", encoding="utf-8")
        idx = module_index(self.root)
        self.assertEqual(idx.get("app"), "app/__init__.py")
        self.assertNotIn("app.__init__", idx)


class AuditTest(unittest.TestCase):
    """四条判据各一条反例 + 一条健康组。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel in ("app/a.py", "eval/e.py"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_orphan_is_red(self):
        """D-4 的形态：在链上、不在任何轴、也不在白名单。"""
        broken, _ = audit({"app/a.py"}, {}, {}, root=self.root)
        self.assertTrue(any("不变量1 破" in b and "app/a.py" in b for b in broken), broken)

    def test_whitelist_entry_is_not_an_orphan(self):
        broken, _ = audit({"app/a.py", "eval/e.py"},
                          {"eval/e.py": "尺子"}, {"app/a.py": "只写日志"}, root=self.root)
        self.assertEqual(broken, [])

    def test_off_axis_needs_reason(self):
        broken, _ = audit(set(), {"eval/e.py": "考卷"}, {"app/a.py": "   "}, root=self.root)
        self.assertTrue(any("不变量2 破" in b and "app/a.py" in b for b in broken), broken)

    def test_off_axis_must_be_reachable(self):
        broken, _ = audit(set(), {}, {"app/ghost.py": "永久不用"}, root=self.root)
        self.assertTrue(any("不变量3 破" in b and "垃圾桶" in b for b in broken), broken)

    def test_axis_file_must_exist(self):
        broken, _ = audit(set(), {"app/not_there.py": "行为"}, {}, root=self.root)
        self.assertTrue(any("不变量4 破" in b and "app/not_there.py" in b for b in broken),
                        broken)

    def test_zombie_is_noted_not_red(self):
        # 轴合法地覆盖评测链以外的东西（app/ds/mapping.py 就是这种），不许判红。
        # 文件必须真存在——否则会先撞上不变量4（轴里登记了不存在的文件）。
        (self.root / "app" / "zombie.py").write_text("", encoding="utf-8")
        broken, notes = audit({"app/a.py"}, {"app/a.py": "行为", "app/zombie.py": "行为"},
                              {}, root=self.root)
        self.assertEqual(broken, [])
        self.assertTrue(any("zombie" in n for n in notes), notes)


class RealRepoTest(unittest.TestCase):
    """真仓库：闸绿，且 D-4 那几个文件**确实**进了轴——不是靠白名单躲过去。"""

    def test_real_repo_exits_clean(self):
        rels = closure(ROOT, roots=ROOTS)
        self.assertTrue(rels, "闭包为空：入口没了")
        broken, _ = audit(rels, axis_table(), OFF_AXIS)
        self.assertEqual(broken, [], "真仓库违反轴完整性：\n" + "\n".join(broken))

    def test_mock_qms_on_behavior_axis(self):
        """D-4 本体。它在闭包里（W3 判决靠它），也必须在行为轴上。"""
        self.assertIn("mock_qms/server.py", closure(ROOT, roots=ROOTS))
        self.assertIn("mock_qms/server.py", BEHAVIOR_FILES)

    def test_source_switch_on_axis(self):
        """「七个叶子在轴里、选叶子那个开关在轴外」——这是同一形状最荒唐的一例。"""
        self.assertIn("app/ds/__init__.py", closure(ROOT, roots=ROOTS))
        self.assertIn("app/ds/__init__.py", BEHAVIOR_FILES)

    def test_every_closure_file_has_an_answer(self):
        """逐个人工点名：闭包里 35 个，每个要么在轴里要么在白名单，一条都不用猜。"""
        rels = closure(ROOT, roots=ROOTS)
        axis = axis_table()
        missing = sorted(r for r in rels if r not in axis and r not in OFF_AXIS)
        self.assertEqual(missing, [], "链路文件没有归属：%r" % (missing,))

    def test_meta_py_is_whitelisted_with_a_reason(self):
        # 闸第一次跑就抓到它：自己在闭包里、自己不在任何轴里——而它**定义**四轴。
        self.assertIn("app/meta.py", closure(ROOT, roots=ROOTS))
        self.assertIn("app/meta.py", OFF_AXIS)
        self.assertTrue(OFF_AXIS["app/meta.py"].strip())


if __name__ == "__main__":
    unittest.main()
