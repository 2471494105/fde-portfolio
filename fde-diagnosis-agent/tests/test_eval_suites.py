"""两套用例（回归 + 能力）的接线测试（D-36，2026-12-02）。

只测三件会在真实运行里出人命的事：

1. `--suite` 只认两个值。写错一个字母时，静默退回"跑回归全套"会让
   一次本该验证能力套的运行变成又一次全量回归——报告上看起来还更漂亮。
2. 空用例集必须拒跑（退出码 2），不能"0 条跑完了、写了一份报告"。
   能力套当前是空表（理由见 `eval/trajectories.py` 的 CAPABILITY 段），
   这条闸就是它空着期间唯一的护栏。
3. `_cases_hash()` 必须把两套一起算。只算回归套的话，能力套的任何改动
   在报告的四轴上都看不见——"改了看不见"正是这套指纹当初存在的原因。

三个断言都走真实入口（main() 的返回码 / `_cases_hash()` 的真实输出），
不去读源码字符串：源码里写着一句"我会拒跑"，和它真的拒跑，是两件事。
"""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

import eval.run_eval as run_eval


def _main_with_argv(argv):
    """跑 main() 并把标准输出收起来，只回一个退出码 + 输出文本。

    main() 在前两个断言里都会在**连库之前**返回：参数解析 → 取用例集 →
    空集拒跑，都在起浏览器/查库之前，所以这里不需要真库。
    """
    buf = io.StringIO()
    with mock.patch.object(sys, "argv", ["run_eval.py"] + argv), redirect_stdout(buf):
        code = run_eval.main()
    return code, buf.getvalue()


class SuiteSwitchTest(unittest.TestCase):
    def test_unknown_suite_exits_2(self):
        """套名拼错 → 退出 2，且提示里点名只认哪两个。"""
        code, out = _main_with_argv(["--suite=bogus"])
        self.assertEqual(code, 2, out)
        self.assertIn("regression", out)
        self.assertIn("capability", out)

    def test_empty_suite_exits_2(self):
        """能力套为空时必须拒跑，而不是产出一份 "0 条" 的报告。

        这一条依赖 `eval/trajectories.py` 里 CAPABILITY 仍是空表。
        如果哪天题库补上了，这条会红——那时正确的做法是把这条
        改成"至少一条能力用例"，而不是把闸删掉。
        """
        self.assertEqual(len(run_eval.CAPABILITY), 0,
                         "能力套已经有题了：把本用例改成断言非空，别删")
        code, out = _main_with_argv(["--suite=capability"])
        self.assertEqual(code, 2, out)
        self.assertIn("用例集为空", out)

    def test_regression_suite_still_runs_full(self):
        """`--suite=regression` 不被当成未知参数拦下。"""
        # 只走到"待评测 N 条"就返回：用一个不存在的 --only 触发已知的
        # 早退分支，免得真去连库跑 27 条。
        code, out = _main_with_argv(["--suite=regression", "--only=NOPE"])
        self.assertEqual(code, 2, out)
        self.assertIn("没有匹配任何用例", out)


class CasesHashCoversBothTest(unittest.TestCase):
    def test_capability_change_moves_cases_hash(self):
        """往能力套里加一条，指纹必须变。"""
        before = run_eval._cases_hash()
        self.assertTrue(before, "指纹为空：算不出来就别装作可比")

        fake = [{"id": "CAP-X", "input": "假的", "final_keywords": ["x"]}]
        with mock.patch.object(run_eval, "CAPABILITY", fake):
            after = run_eval._cases_hash()
        self.assertNotEqual(before, after)

    def test_regression_change_moves_cases_hash(self):
        """回归套改一个字，指纹同样要变（老行为不能因为拆两套而丢）。"""
        before = run_eval._cases_hash()
        fake = [dict(run_eval.TRAJECTORIES[0], input="改过的题面")]
        with mock.patch.object(run_eval, "TRAJECTORIES", fake):
            after = run_eval._cases_hash()
        self.assertNotEqual(before, after)

    def test_hash_is_order_independent_of_dict_insertion(self):
        """同内容不同插入顺序 → 同一指纹（`sort_keys=True` 在起作用）。"""
        a = [{"id": "Z", "input": "q", "final_keywords": ["k"]}]
        b = [{"final_keywords": ["k"], "input": "q", "id": "Z"}]
        with mock.patch.object(run_eval, "CAPABILITY", a):
            ha = run_eval._cases_hash()
        with mock.patch.object(run_eval, "CAPABILITY", b):
            hb = run_eval._cases_hash()
        self.assertEqual(ha, hb)


if __name__ == "__main__":
    unittest.main()
