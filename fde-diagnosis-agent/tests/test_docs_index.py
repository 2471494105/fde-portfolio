# -*- coding: utf-8 -*-
"""`check_docs.py` 第 1 节 `docs_index` 的判据测试。

为什么要单测：这一节原来只有「跑真仓库」这一种验证方式，等于**没跑过也看不出来**——
它红的时候，你看不出是自己写错了索引，还是判据自己错了。普查时它是 33 节里唯一
一个没有判据函数、也没被任何用例点过名的节（48 行里零行被执行）。

这里把它的判据各自弄坏一次：篇数、行数、编号、目录多文件、缺文件、墓碑。每一条都必须是
「改坏一处 → 退出码 1」，而不是「跑一遍真仓库恰好是绿的」。

另外钉住一条**曾经是死的**判据（`DOC-187` 六.19）：有墓碑行时，篇数不可能同时等于
「表格行数」与「docs/ 的文件数」——原来要求两者相等，导致补了 `不可引用` 仍然红。
现在篇数只与文件数比，行数改判「文件数 + 墓碑数」。
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_docs as cd  # noqa: E402

INDEX_NAME = "00_文档索引.md"


class SectionTest(unittest.TestCase):
    """把模块级 `INDEX` / `DOCS` 指到临时目录，跑完再指回去。

    这一节没有可注入的参数（它读的是模块常量），所以注入靠改常量。改完必须还原，
    否则后面的用例会读到临时目录，红起来的原因和它要测的东西无关。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.docs = root / "docs"
        self.docs.mkdir()
        self.index = self.docs / INDEX_NAME
        self._saved = (cd.INDEX, cd.DOCS)
        cd.INDEX, cd.DOCS = self.index, self.docs

    def tearDown(self):
        cd.INDEX, cd.DOCS = self._saved
        self.tmp.cleanup()

    def build(self, declared, rows, files):
        """rows = [(编号, 文件名, 状态单元格)]；files = docs/ 下真实存在的 md 名。"""
        for f in files:
            (self.docs / f).write_text("# 空文档\n", encoding="utf-8")
        body = "\n".join("| `%s` | `%s` | 主题 | %s |" % r for r in rows)
        self.index.write_text(
            "# 索引\n\n## docs/（%d 篇）\n\n| 编号 | 文件 | 主题 | 状态 |\n|---|---|---|---|\n%s\n"
            % (declared, body), encoding="utf-8")

    def run_it(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cd.section_docs_index()
        return code, buf.getvalue()

    # ---- 绿的基线：先证明这套夹具在正确输入下是绿的，否则下面的红不算数 ----

    def test_consistent_index_is_green(self):
        self.build(2, [("DOC-1", "a.md", "有效"), ("DOC-2", "b.md", "有效")],
                   ["a.md", "b.md"])
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn("一致。", out)

    # ---- 判据：标题篇数 == docs/ 里的 md 数（行数是打印项，不再比） ----

    def test_title_count_wrong_is_red(self):
        self.build(3, [("DOC-1", "a.md", "有效"), ("DOC-2", "b.md", "有效")],
                   ["a.md", "b.md"])
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("标题写 3 篇，docs/ 实际 2 个 md", out)

    # ---- 墓碑：真墓碑必须绿（原来这条是死的，补了 `不可引用` 仍红） ----

    def test_tombstone_row_keeps_index_green(self):
        self.build(1, [("DOC-1", "a.md", "有效"),
                       ("DOC-2", "ghost.md", "**不可引用**·文件从未入库")],
                   ["a.md"])
        code, out = self.run_it()
        self.assertEqual(code, 0, out)
        self.assertIn("墓碑 1 行：DOC-2", out)

    def test_row_count_must_equal_files_plus_tombs(self):
        # 墓碑行数与真实文件数对不上：这里 b.md 在盘上、却没进索引，行数却只有 2。
        self.build(2, [("DOC-1", "a.md", "有效"),
                       ("DOC-2", "ghost.md", "不可引用")],
                   ["a.md", "b.md"])
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("表格 2 行 ≠ docs 2 个 md + 墓碑 1 行", out)

    def test_missing_title_line_is_red(self):
        self.index.write_text("| `DOC-1` | `a.md` | 主题 | 有效 |\n", encoding="utf-8")
        (self.docs / "a.md").write_text("x\n", encoding="utf-8")
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("找不到", out)

    # ---- 判据：docs/ 里每个 md 有且只有一行 ----

    def test_file_missing_from_index_is_red(self):
        self.build(2, [("DOC-1", "a.md", "有效")], ["a.md", "b.md"])
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("b.md 没进索引", out)

    # ---- 判据：DOC 编号不重复 ----

    def test_duplicate_doc_id_is_red(self):
        self.build(2, [("DOC-1", "a.md", "有效"), ("DOC-1", "b.md", "有效")],
                   ["a.md", "b.md"])
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("DOC 编号重复", out)

    # ---- 判据：行里指的文件必须真在 ----

    def test_row_pointing_to_missing_file_is_red(self):
        self.build(2, [("DOC-1", "a.md", "有效"), ("DOC-2", "ghost.md", "有效")],
                   ["a.md"])
        code, out = self.run_it()
        self.assertEqual(code, 1, out)
        self.assertIn("DOC-2 指向的文件不存在：ghost.md", out)

    def test_missing_index_file_is_red(self):
        code, out = self.run_it()          # 索引文件根本没建
        self.assertEqual(code, 1, out)
        self.assertIn("索引不存在", out)


if __name__ == "__main__":
    unittest.main()
