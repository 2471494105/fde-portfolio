"""DOC-152 的层闸：`app/autodiag/` 里的 import 方向对不对。

为什么要一条测试来管这件事：九个小模块的边界靠人记是记不住的。
三个月后有人为了省一次 join，从 `sink.py` 里 `import source`，
代码照跑、测试照绿，只有边界悄悄没了。静态扫一遍，是唯一不靠自觉的办法。

判据来自 DOC-152 第三节。这张表是文档的机器翻译——**改边界先改文档，再改这里**，
不要让两边各自演化。
"""

import ast
import unittest
from pathlib import Path

import app.autodiag as pkg

# 每个模块允许 import 的 `app.autodiag.*` 兄弟。空集 = 谁都不许 import。
ALLOWED = {
    "contract": set(),
    "judge": {"contract"},
    "prompt": {"contract"},
    "source": {"contract"},
    "sample": {"contract"},
    "sink": {"contract"},
    "ledger": {"contract"},
    "probe": set(),
    "patrol": set(),
    "shadow": set(),
    # 开关解析：不 import 任何 autodiag 兄弟。它只在 `modes()` 里延迟 import
    # `app.ds.coverage` 取两份清单——那是**下游方向**（autodiag → ds），
    # 与 runner 依赖 sink/ledger 同理；反过来 ds 不许 import 本模块。
    "schedule": set(),
    "diagnose": {"contract", "judge"},
    "runner": {
        "contract", "judge", "prompt", "diagnose",
        "source", "sample", "sink", "ledger", "probe", "patrol", "shadow",
    },
    "__init__": {"contract", "runner"},
}

# 反向依赖：autodiag 是叶子，不能反过来 import 判据层与巡检。
# 注意 `patrol` 这个名字两边都有：`app.autodiag.patrol` 是内部模块（合法），
# `app.patrol` / `scripts/patrol.py` 才是巡检（禁止）。判定见 `test_no_reverse_dependency`。
FORBIDDEN_PREFIXES = ("app.evalgate", "evalgate", "app.patrol")

IO_MODULES = {"source", "sample", "sink", "ledger", "probe", "patrol", "shadow"}


def _imports(path):
    """返回 [(level, module, names)]，只管 import 语句，不看函数体内的执行顺序。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            out.append((node.level or 0, node.module or "", [a.name for a in node.names]))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.append((0, alias.name, []))
    return out


def _siblings(path):
    """这个文件 import 了哪些 `app.autodiag.*` 兄弟（返回模块短名）。"""
    found = set()
    for level, mod, names in _imports(path):
        if level:  # from .xxx import / from . import xxx
            head = mod.split(".")[0]
            if head:
                found.add(head)
            else:
                found.update(n for n in names if n in ALLOWED)
        elif mod.startswith("app.autodiag."):
            found.add(mod.split(".", 2)[2].split(".")[0])
        elif mod == "app.autodiag":
            found.update(n for n in names if n in ALLOWED)
    return found


class LayerDirectionTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(pkg.__file__).parent
        self.files = {p.stem: p for p in self.dir.glob("*.py")}

    def test_every_module_is_declared(self):
        """新增一个 .py 就必须在表里声明，否则闸对它是透明的。"""
        undeclared = sorted(set(self.files) - set(ALLOWED))
        self.assertEqual(undeclared, [], f"这些模块没在 ALLOWED 里声明：{undeclared}")

    def test_no_ghost_modules(self):
        """反向：表里声明了但文件已删，说明表在腐坏，比缺声明更危险——它会让人以为边界还管着那里。"""
        ghosts = sorted(set(ALLOWED) - set(self.files))
        self.assertEqual(ghosts, [], f"ALLOWED 里有已不存在的模块：{ghosts}")

    def test_imports_stay_within_layer(self):
        bad = []
        for stem, path in self.files.items():
            allowed = ALLOWED.get(stem, set())
            for dep in _siblings(path):
                if dep != stem and dep not in allowed:
                    bad.append(f"{stem}.py -> {dep}")
        self.assertEqual(sorted(bad), [], "越界的 import：" + ", ".join(sorted(bad)))

    def test_io_modules_do_not_import_each_other(self):
        """五个 IO 模块互不 import：它们只共享 contract，不共享彼此。"""
        for stem in IO_MODULES & set(self.files):
            deps = _siblings(self.files[stem])
            self.assertFalse(deps & (IO_MODULES - {stem}), f"{stem}.py 不该 import 兄弟 IO：{deps}")

    def test_only_runner_orchestrates(self):
        """除 runner 与 __init__，没人能 import runner——否则就是绕过编排层。"""
        for stem, path in self.files.items():
            if stem in ("runner", "__init__"):
                continue
            self.assertNotIn("runner", _siblings(path), f"{stem}.py 绕过了 runner")

    def test_no_reverse_dependency(self):
        """不许反向依赖判据层与巡检：它们是上层，autodiag 是叶子。

        `from app.autodiag import patrol` 是内部模块，不算反向依赖；
        只有 `from app import patrol` / `import app.patrol` 才是。
        这两句长得几乎一样，所以这里必须按「模块前缀 + level」分开判，
        否则要么误红，要么连真违规一起放过。
        """
        for stem, path in self.files.items():
            for level, mod, names in _imports(path):
                if level or mod.startswith("app.autodiag"):
                    continue  # 包内或相对 import，归 ALLOWED 那几条管
                for bad in FORBIDDEN_PREFIXES:
                    self.assertFalse(
                        mod == bad or mod.startswith(bad + "."),
                        f"{stem}.py 反向依赖了 {mod}",
                    )
                if mod in ("", "app"):
                    for name in names:
                        self.assertNotIn(name, {"evalgate", "patrol"},
                                         f"{stem}.py 反向依赖了 {name}")


if __name__ == "__main__":
    unittest.main()
