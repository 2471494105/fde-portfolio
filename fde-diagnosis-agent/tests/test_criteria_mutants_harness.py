"""`criteria_mutants` 这一节的证：证的是**变异台架**，不是那 13 个变异体。

为什么这一节一直没证（2026-12-13 第十二轮）
------------------------------------------
它是全仓唯一「改源码 → 跑全量 → 还原」的闸：全跑 13 个变异体 ≈ 13 次全量单测
（本轮实测单次 ≈ 90 s，即一刻钟以上），而且中途失败会把源码留在改坏的状态。
所以它的 80 行从来没被跑过——普查里它与 `ds_matrix` 并列最靠前的那一档。
可这 80 行里装的是**最不能错的东西**：基线红时要拒跑、改坏了要还原、
锚点过期要报「表过期」而不是「判据漏网」、还原失败要退 3 而不是退 0。

怎么证（做法与 `test_check_sync_entry.py` 同族：先替掉重依赖）
-------------------------------------------------------------
`main_criteria_mutants` 只通过三个模块级名字碰外部世界：
    ce.ROOT        —— 相对路径的根（`ROOT / rel`、`git status` 的 cwd）
    ce.run_tests() —— 跑全量，返回 (退出码, 最后一行)
    ce.ensure_clean(paths) —— 工作区是否干净
三个都可替换，所以整条台架可以在**临时目录 + 假 runner** 上跑完，不碰仓库源码、
不跑一次真单测。这不是把测试写松：真正要证的「改坏之后测试会不会红」本来就是
那 13 个变异体的职责（它们在全量里跑），这里证的是**台架会不会把结果说错**。

一手依据
--------
Petrović & Ivanković《State of Mutation Testing at Google》(ICSE-SEIP'18)：
「mutation analysis inserts systematic faults (mutations) into the source code under
test … and judges the effectiveness of the test suite by its ability to detect those faults.」
——判据是「测试能不能发现」，所以台架的三种误报（把表坏了说成判据漏网、把基线红
说成变异存活、把没还原说成完毕）都会直接篡改这个判断，必须有证。
同文又说「The cost of developer attention … is also expensive」——这正是本文件不跑
真变异体的理由：用 8 条秒级用例守住台架，把「跑 13 个」留给 R3。

已知不证
--------
`ensure_clean` 的 git 调用只验「它的返回值被尊重」（用假函数），不验 git 本身的行为；
「还原时写盘失败」也不证（那是文件系统的事），只证**比对出不一致时退 3**。
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_eval as ce  # noqa: E402

ANCHOR = "VALUE = 1"
ORIGINAL = f"# 假目标文件\n{ANCHOR}\nprint(VALUE)\n"
TARGET_REL = "eval/run_a.py"


def _quiet(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = ce.main_criteria_mutants(argv)
    return code, buf.getvalue()


class Harness(unittest.TestCase):
    """一台假变异台架：真临时目录 + 真读写，只有「跑测试」是假的。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "eval").mkdir()
        self.target = self.root / TARGET_REL
        self.target.write_bytes(ORIGINAL.encode("utf-8"))

        self._saved = (ce.ROOT, ce.MUTANTS, ce.run_tests, ce.ensure_clean, ce.sha)
        ce.ROOT = self.root
        ce.MUTANTS = [(TARGET_REL, ANCHOR, "VALUE = 2", "把 1 改成 2")]
        ce.ensure_clean = lambda paths: True
        self.calls = 0

    def tearDown(self):
        ce.ROOT, ce.MUTANTS, ce.run_tests, ce.ensure_clean, ce.sha = self._saved
        self._tmp.cleanup()

    # ---------- 假 runner ----------
    def runner(self, *codes):
        """按顺序回放退出码；跑完还有调用就重复最后一个。"""
        seq = list(codes)

        def run_tests():
            self.calls += 1
            code = seq[min(self.calls - 1, len(seq) - 1)]
            return code, "OK" if code == 0 else "FAILED (failures=1)"
        ce.run_tests = run_tests

    def original_bytes(self):
        return ORIGINAL.encode("utf-8")

    # ---------- 1 ----------
    def test_baseline_red_refuses_before_touching_any_file(self):
        """基线就是红的：立刻退 2，一个字节都不许改，也不许开始逐个变异。"""
        self.runner(1)
        code, out = _quiet([])
        self.assertEqual(code, 2)
        self.assertIn("基线就是红的", out)
        self.assertEqual(self.token_in_target(), ANCHOR, "基线红时不该动目标文件")
        self.assertEqual(self.calls, 1, "基线红之后不该继续跑变异体")

    # ---------- 2 ----------
    def test_killed_mutant_exits_zero_and_file_is_byte_identical(self):
        """改坏 → 测试红 = 杀死。出口 0，且目标文件必须逐字节还原。"""
        self.runner(0, 1)
        code, out = _quiet([])
        self.assertEqual(code, 0)
        self.assertIn("红    ", out)
        self.assertIn("全部被杀死", out)
        self.assertEqual(self.target.read_bytes(), self.original_bytes())

    # ---------- 3 ----------
    def test_survivor_exits_one_and_is_named(self):
        """改坏 → 测试还绿 = 存活。出口 1，并且必须点名是哪一条。"""
        self.runner(0, 0)
        code, out = _quiet([])
        self.assertEqual(code, 1)
        self.assertIn("存活", out)
        self.assertIn("把 1 改成 2", out)
        self.assertEqual(self.target.read_bytes(), self.original_bytes())

    # ---------- 4 ----------
    def test_stale_and_ambiguous_anchors_are_skipped_not_reported_as_survived(self):
        """表过期（锚点找不到 / 出现 2 次）要说「表该更新了」，不能算成判据漏网。

        这是三种误报里最贵的一种：把表坏了说成判据漏网，下一个人会去补一条
        本来就不需要的测试，而真正失效的守卫继续没人管。
        """
        (self.root / "eval" / "run_b.py").write_bytes(b"A\nA\n")
        ce.MUTANTS = [
            (TARGET_REL, "NOT_THERE", "X", "锚点找不到"),
            ("eval/run_b.py", "A", "B", "锚点出现两次"),
        ]
        self.runner(0)
        code, out = _quiet([])
        self.assertEqual(code, 1)
        self.assertIn("表该更新了", out)
        self.assertIn("锚点出现 0 次", out)
        self.assertIn("锚点出现 2 次", out)
        self.assertNotIn("仍没有测试守着", out, "表坏了不能报成判据漏网")
        self.assertEqual(self.calls, 1, "锚点过期不该跑测试")
        self.assertEqual(self.target.read_bytes(), self.original_bytes())

    # ---------- 5 ----------
    def test_noop_mutant_is_a_table_bug_not_a_survivor(self):
        """`old == new`：跑一遍必然绿，但那是变异体没写，不是判据漏网。"""
        ce.MUTANTS = [(TARGET_REL, ANCHOR, ANCHOR, "空变异")]
        self.runner(0)
        code, out = _quiet([])
        self.assertEqual(code, 1)
        self.assertIn("空变异", out)
        self.assertIn("表写错了", out)
        self.assertNotIn("仍没有测试守着", out, "空变异体不能报成判据漏网")
        self.assertEqual(self.calls, 1, "空变异体不该真去跑一遍")

    # ---------- 6 ----------
    def test_restore_mismatch_exits_three(self):
        """还原后比对不一致 → 退 3（不是 0），并指出备份在哪。

        比对那一行是最后一道闸：前面所有 `finally` 都失效时，只有它能把
        「源码现在是脏的」变成非 0。这里把 `sha()` 换成假值来触发它。
        """
        self.runner(0, 1)
        ce.sha = lambda path: "deadbeefdeadbeef"
        code, out = _quiet([])
        self.assertEqual(code, 3)
        self.assertIn("恢复后内容不一致", out)
        self.assertIn("备份目录", out)

    # ---------- 7 ----------
    def test_list_and_verify_anchors_never_run_tests(self):
        """`--list` / `--verify-anchors` 是秒级路径：一次测试都不许跑。

        依据同上（Google 那篇）：变异的代价几乎全在「跑一遍」，
        所以「只验表」这条路必须真的不跑——它是每次 push 唯一付得起的那条。
        """
        self.runner(1)  # 若真跑了，会看到基线红退 2；用它当探针
        code, out = _quiet(["--list"])
        self.assertEqual(code, 0)
        self.assertIn("把 1 改成 2", out)
        self.assertEqual(self.calls, 0)

        code, out = _quiet(["--verify-anchors"])
        self.assertEqual(code, 0)
        self.assertIn("锚点全部有效", out)
        self.assertEqual(self.calls, 0)

        ce.MUTANTS = [(TARGET_REL, "NOT_THERE", "X", "锚点过期")]
        code, out = _quiet(["--verify-anchors"])
        self.assertEqual(code, 1)
        self.assertIn("锚点失效", out)
        self.assertEqual(self.calls, 0)

    # ---------- 8 ----------
    def test_only_without_match_exits_two_without_running(self):
        """`--only` 拼错不该被读成「全过」：退 2 并说明没有匹配。"""
        self.runner(0)
        code, out = _quiet(["--only", "根本不存在的说明"])
        self.assertEqual(code, 2)
        self.assertIn("没有说明含", out)
        self.assertEqual(self.calls, 0)

    # ---------- 辅助 ----------
    def token_in_target(self):
        text = self.target.read_text(encoding="utf-8")
        return ANCHOR if ANCHOR in text else text


if __name__ == "__main__":
    unittest.main()
