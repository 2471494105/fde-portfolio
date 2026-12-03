"""聚合入口自己的判据：十一节怎么合、三档怎么分、退出码映射怎么读。

为什么单独写这一份（2026-12-03，批 D）：
`check_eval.py` 的十一节里，`ctx` 要真跑图 + 两跑协议、`idempotency` 要 8010 + 模型密钥、
`criterion_bindings` 要真库，`prove_gates` 按自己的边界不收「需环境」的闸。
但**入口本身**的判断不需要环境：几节跑了、几节红、默认档是哪几节、退出码取哪个，
全是纯逻辑。这些判断一旦读错，报出来的东西和「判据错了」长得一模一样。

本批比批 B/C 多出的东西有两件，都在这里钉住：
  1. `CODE_MAP`——`criterion_bindings` 的契约是「2 = 判据字面量已失效（红）」，
     与聚合层的 2（没测成）撞车。映射错了就会把「判据失效」报成「没跑成」。
  2. 三档——默认档不含「要模型/要 8010」的两节，`--full` 才让 criteria_mutants 全跑。
     默认档要是偷偷全跑，「一键跑全」就变成默认必红且花钱，红不再有信息量。
"""

import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_eval  # noqa: E402


def _quiet(fn, *a):
    """入口会往 stdout / stderr 打运行日志；这里只关心退出码与打了什么。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fn(*a)
    return code, out.getvalue()


def _fake(code, calls=None, label=None):
    def run(argv=None):
        if calls is not None:
            calls.append((label, list(argv or [])))
        return code
    return run


class EntryAggregation(unittest.TestCase):
    """四条退出码语义：0 全过 / 1 有违反 / 2 未测成 / 3 拒跑。"""

    def setUp(self):
        self._saved = dict(check_eval.RUNNERS)

    def tearDown(self):
        check_eval.RUNNERS.clear()
        check_eval.RUNNERS.update(self._saved)

    def _all(self, code):
        for name in check_eval.SECTIONS:
            check_eval.RUNNERS[name] = _fake(code, label=name)

    def test_eleven_sections(self):
        self.assertEqual(len(check_eval.SECTIONS), 11)
        self.assertEqual(set(check_eval.SECTIONS), set(check_eval.RUNNERS))

    def test_all_green_is_zero(self):
        self._all(0)
        self.assertEqual(_quiet(check_eval.main, [])[0], 0)

    def test_none_counts_as_pass(self):
        # 老脚本里有隐式 `return None`（dual_rulers 的分支就是这样），别让它变成红。
        self._all(0)
        check_eval.RUNNERS["dual_rulers"] = _fake(None)
        self.assertEqual(_quiet(check_eval.main, [])[0], 0)

    def test_any_red_wins(self):
        self._all(0)
        check_eval.RUNNERS["state_fields"] = _fake(1)
        self.assertEqual(_quiet(check_eval.main, [])[0], 1)

    def test_unrun_is_two_not_zero(self):
        self._all(0)
        check_eval.RUNNERS["graph_topology"] = _fake(2)
        self.assertEqual(_quiet(check_eval.main, [])[0], 2)

    def test_refused_is_three_not_one(self):
        self._all(0)
        check_eval.RUNNERS["axis_boundary"] = _fake(3)
        self.assertEqual(_quiet(check_eval.main, [])[0], 3)

    def test_red_beats_unrun_and_refused(self):
        self._all(0)
        check_eval.RUNNERS["axis_boundary"] = _fake(1)
        check_eval.RUNNERS["graph_topology"] = _fake(2)
        check_eval.RUNNERS["dual_rulers"] = _fake(3)
        self.assertEqual(_quiet(check_eval.main, [])[0], 1)

    def test_unrun_beats_refused(self):
        self._all(0)
        check_eval.RUNNERS["graph_topology"] = _fake(2)
        check_eval.RUNNERS["dual_rulers"] = _fake(3)
        self.assertEqual(_quiet(check_eval.main, [])[0], 2)

    def test_only_runs_exactly_one_section_and_passes_argv(self):
        calls = []
        self._all(0)
        check_eval.RUNNERS["state_fields"] = _fake(0, calls, "state_fields")
        code, _ = _quiet(check_eval.main, ["--only", "state_fields", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("state_fields", ["--json"])])

    def test_only_equals_form(self):
        calls = []
        self._all(0)
        check_eval.RUNNERS["dual_rulers"] = _fake(0, calls, "dual_rulers")
        self.assertEqual(_quiet(check_eval.main, ["--only=dual_rulers"])[0], 0)
        self.assertEqual(calls, [("dual_rulers", [])])

    def test_unknown_section_is_two(self):
        self._all(0)
        self.assertEqual(_quiet(check_eval.main, ["--only", "no_such_gate"])[0], 2)

    def test_exception_counts_as_unrun(self):
        # 连不上库是真会发生的事：抛异常要落成 2，不许变成 0，也不许让进程带 traceback 退 1。
        def boom(argv=None):
            raise RuntimeError("connection refused")
        self._all(0)
        check_eval.RUNNERS["criterion_bindings"] = boom
        self.assertEqual(_quiet(check_eval.main, [])[0], 2)

    def test_duplicate_only_is_two(self):
        # 两节同名参数分不开。这一条必须报错：猜一个当分节参数，另一节就静默不跑。
        self._all(0)
        code, out = _quiet(check_eval.main, ["--only", "summary", "--only", "axis_boundary"])
        self.assertEqual(code, 2)
        self.assertIn("--", out)


class CodeMap(unittest.TestCase):
    """`criterion_bindings` 的 2 是红，不是没测成。"""

    def setUp(self):
        self._saved = dict(check_eval.RUNNERS)

    def tearDown(self):
        check_eval.RUNNERS.clear()
        check_eval.RUNNERS.update(self._saved)

    def _all(self, code):
        for name in check_eval.SECTIONS:
            check_eval.RUNNERS[name] = _fake(code)

    def test_only_one_section_is_remapped(self):
        # 映射表多一行就是多一个「这个数其实不是这个意思」，别让它悄悄长。
        self.assertEqual(set(check_eval.CODE_MAP), {"criterion_bindings"})

    def test_two_is_red_for_criterion_bindings(self):
        self._all(0)
        check_eval.RUNNERS["criterion_bindings"] = _fake(2)
        self.assertEqual(_quiet(check_eval.main, [])[0], 1)

    def test_three_stays_unguarded(self):
        # 3 是「连不上库，未看守」——它本来就是聚合层的 3，不需要映射也不该被映射成别的。
        self._all(0)
        check_eval.RUNNERS["criterion_bindings"] = _fake(3)
        self.assertEqual(_quiet(check_eval.main, [])[0], 3)

    def test_other_sections_keep_two(self):
        # 别把别的节的 2 也读成红：那会让「没跑成」整列消失。
        # 挑一节默认档真的会跑的——`idempotency` 在默认档里根本不跑，测它会测到空气。
        self._all(0)
        check_eval.RUNNERS["axis_completeness"] = _fake(2)
        self.assertEqual(_quiet(check_eval.main, [])[0], 2)


class Tiers(unittest.TestCase):
    """默认档 / `--full` / `--with-model` 各跑哪几节。"""

    def setUp(self):
        self._saved = dict(check_eval.RUNNERS)
        self.calls = []
        for name in check_eval.SECTIONS:
            check_eval.RUNNERS[name] = _fake(0, self.calls, name)

    def tearDown(self):
        check_eval.RUNNERS.clear()
        check_eval.RUNNERS.update(self._saved)

    def test_default_skips_model_sections(self):
        code, out = _quiet(check_eval.main, [])
        self.assertEqual(code, 0)
        ran = [name for name, _ in self.calls]
        self.assertNotIn("ctx", ran)
        self.assertNotIn("idempotency", ran)
        self.assertEqual(len(ran), len(check_eval.SECTIONS) - 2)
        self.assertIn("未跑", out)

    def test_with_model_adds_them(self):
        code, _ = _quiet(check_eval.main, ["--with-model"])
        self.assertEqual(code, 0)
        ran = [name for name, _ in self.calls]
        self.assertIn("ctx", ran)
        self.assertIn("idempotency", ran)

    def test_mutants_default_is_anchors_only(self):
        # 272 s 的全跑不该是默认：默认档的口径是「每个 push 都愿意跑一遍」。
        _quiet(check_eval.main, ["--only", "criteria_mutants"])
        self.assertEqual(self.calls[0], ("criteria_mutants", ["--verify-anchors"]))

    def test_full_makes_mutants_run_everything(self):
        _quiet(check_eval.main, ["--only", "criteria_mutants", "--full"])
        self.assertEqual(self.calls[0], ("criteria_mutants", []))

    def test_double_dash_passes_through_own_only(self):
        # criteria_mutants 自己也有 --only <变异名>，与聚合层的同名；分隔符是唯一的出路。
        _quiet(check_eval.main, ["--only", "criteria_mutants", "--full", "--", "--only", "group"])
        self.assertEqual(self.calls[0], ("criteria_mutants", ["--only", "group"]))


class NoArgvSections(unittest.TestCase):
    """三节没有 argparse：给了参数要报错，不许静默吞掉。"""

    def test_args_are_refused(self):
        code, out = _quiet(check_eval._no_args, "summary", lambda: 0, ["--json"])
        self.assertEqual(code, 2)
        self.assertIn("不吃参数", out)

    def test_no_args_runs(self):
        self.assertEqual(_quiet(check_eval._no_args, "summary", lambda: 0, [])[0], 0)

    def test_real_summary_entry_refuses_args(self):
        # 走真入口而不是只测 _no_args：run_summary 要先 _boot_summary()。
        # 这条会 import app.graph（约 3.3 s），换来的是「那一层包装真的接上了」。
        code, out = _quiet(check_eval.run_summary, ["--json"])
        self.assertEqual(code, 2)
        self.assertIn("不吃参数", out)


if __name__ == "__main__":
    unittest.main()
