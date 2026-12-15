"""check_doc_refs 的判据测试。

为什么要单测：这道闸的价值全在"该红的红、该软的不红"。第一版把所有 `xx.py:行号` 都判红，
166 条里 160 条是文档在讲仓库外的东西；第二版查文件存在，又把"正在描述它已被合并删除"的
句子判红。射程收窄到"带行号才是断言"之后，必须有测试把这条线钉住，否则下一个人一改就会
宽回去。
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_doc_refs as cdr   # noqa: E402


def write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class ParseTest(unittest.TestCase):
    def test_point_range_points_file_only(self):
        refs = cdr.find_refs("见 `a.py:12`、`b.py:9-13`、`c.py:1/5/9`、`d.yml`")
        self.assertEqual(refs[0][1:], ([12], "point"))
        self.assertEqual(refs[1][1:], ([9, 13], "range"))
        self.assertEqual(refs[2][1:], ([1, 5, 9], "points"))
        self.assertEqual(refs[3][1:], ([], "none"))

    def test_url_path_ignored(self):
        self.assertEqual(cdr.find_refs("https://x.dev/a.py:12 不是本地引用"), [])
        self.assertEqual(len(cdr.find_refs("见 a.py:12")), 1)

    def test_fence_blocks_are_skipped(self):
        text = "正文 `a.py:3`\n```\n示例 `b.py:1`\n```\n结尾 `c.py:2`"
        kept = [r[0] for r in cdr.find_refs("\n".join(cdr.strip_fences(text.splitlines())))]
        self.assertIn("a.py:3", kept)
        self.assertIn("c.py:2", kept)
        self.assertNotIn("b.py:1", kept)


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        (self.root / "docs").mkdir(parents=True)
        write(self.root / "app" / "mod.py", "\n".join(f"line{i}" for i in range(1, 21)))
        write(self.root / "vendor" / "ext.py", "x\ny\n")     # 不在 TOP_DIRS 的目录

    def tearDown(self):
        self.tmp.cleanup()

    def audit(self, body: str) -> dict:
        write(self.root / "docs" / "note.md", body)
        return cdr.audit(self.root)

    def test_in_range_is_green(self):
        res = self.audit("见 `app/mod.py:12`")
        self.assertTrue(res["ok"], res["hard"])

    def test_out_of_range_is_red(self):
        res = self.audit("见 `app/mod.py:99`")
        self.assertFalse(res["ok"])
        self.assertIn("行号越界", res["hard"][0])

    def test_reversed_range_is_red(self):
        res = self.audit("见 `app/mod.py:15-9`")
        self.assertFalse(res["ok"])
        self.assertIn("区间倒置", res["hard"][0])

    def test_one_bad_point_in_list_is_red_and_names_it(self):
        res = self.audit("见 `app/mod.py:3/99`")
        self.assertFalse(res["ok"])
        self.assertIn("99", res["hard"][0])
        self.assertNotIn("第 3", res["hard"][0])

    def test_repo_path_without_line_is_not_red(self):
        # 文档常写"工具合并后 app/tools/diagnosis.py 不存在了"，这种句子不该变红
        res = self.audit("`app/tools/gone.py` 已经删掉")
        self.assertTrue(res["ok"], res["hard"])

    def test_repo_path_with_line_but_missing_file_is_red(self):
        res = self.audit("见 `app/gone.py:12`")
        self.assertFalse(res["ok"])
        self.assertIn("仓内路径不存在", res["hard"][0])

    def test_bare_ambiguous_name_is_soft(self):
        write(self.root / "scripts" / "mod.py", "x\n")
        res = self.audit("见 `mod.py:12`")
        self.assertTrue(res["ok"], res["hard"])
        self.assertTrue(res["ambiguous"])

    def test_blank_line_is_soft(self):
        write(self.root / "app" / "mod.py", "a\n\nc")
        res = self.audit("见 `app/mod.py:2`")
        self.assertTrue(res["ok"], res["hard"])
        self.assertTrue(res["blank"])

    def test_outside_top_dirs_is_not_judged(self):
        res = self.audit("见 `vendor/ext.py:99`")
        self.assertTrue(res["ok"], res["hard"])

    def test_live_doc_pointing_at_blank_span_is_red(self):
        """活文档的指针指到一整段空白：这条指针已经没有落点，读者只会白跑一趟。

        依据 SRE Book ch.6「Every page should be actionable」的反面用法：一条既不指向
        代码、也不指向结论的指针，就是一条不会有人处理的提醒。
        """
        write(self.root / "app" / "mod.py", "a\n\n\nc")
        write(self.root / "docs" / "00_文档索引.md", "见 `app/mod.py:2-3`")
        res = cdr.audit(self.root)
        self.assertFalse(res["ok"], res["hard"])
        self.assertIn("整段空行", res["hard"][0])

    def test_history_doc_pointing_at_blank_span_stays_soft(self):
        """历史文档是快照：行号随代码漂走是它的属性，只计数不判红。"""
        write(self.root / "app" / "mod.py", "a\n\n\nc")
        write(self.root / "docs" / "20261203_01_旧盘点.md", "见 `app/mod.py:2-3`")
        res = cdr.audit(self.root)
        self.assertTrue(res["ok"], res["hard"])
        self.assertTrue(res["blank"])

    def test_live_doc_partially_blank_range_is_still_soft(self):
        """区间里有一段空白、别处有内容：可能是段间距，不算漂。"""
        write(self.root / "app" / "mod.py", "a\n\nc")
        write(self.root / "docs" / "00_文档索引.md", "见 `app/mod.py:1-3`")
        res = cdr.audit(self.root)
        self.assertTrue(res["ok"], res["hard"])
        self.assertTrue(res["blank"])


class RealRepoTest(unittest.TestCase):
    """真仓库此刻应当是绿的——它红的时候，要么文档漂了，要么闸宽了。"""

    def test_current_repo_is_green(self):
        root = Path(__file__).resolve().parents[1]
        res = cdr.audit(root)
        self.assertTrue(res["ok"], res["hard"][:5])


if __name__ == "__main__":
    unittest.main()
