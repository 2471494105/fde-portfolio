# -*- coding: utf-8 -*-
"""起跑前必须真的清 work_orders——这句原来是注释，不是代码。

2026-12-02 的事故形态
--------------------
`run_eval.py` 批处理段原来写着「表本身在每个全量开始前由 mock_qms/reset.py
清空」，但全文件没有一处调用。于是两轮全量（18:12、18:31）各留下两张单，
单号一模一样（WO-20261202-001 CX-101 / WO-20261202-002 CX-103），中间那次
`--only=I9` 只能靠手工 `mock_qms/reset.py` 才测到「无单」分支。
更早的 11-29 那份 26/26 也是同一个坑：那次 I9 的绿来自库里挂着当天更早几轮的残留。

这里钉三件事
------------
1. 清空成功时返回 ok=True，并把前后行数说出来（报告要能看见起点）；
2. 清空失败时 ok=False —— 不许静默继续（清不干净等于起点不确定）；
3. `--keep-orders` 被参数解析放行，不是被"未知参数"拦下——否则调试口是死信。

一手依据（Anthropic《Demystifying evals for AI agents》）：
    Each trial should be "isolated" by starting from a clean environment.
    ... Shared state can also artificially inflate performance.
"""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import run_eval  # noqa: E402


class ResetOrdersPreflightTest(unittest.TestCase):
    def test_ok_reports_counts_and_backup(self):
        fake = {"before": 2, "after": 0, "dry": False, "occupying": [],
                "backup_path": r"E:\x\backups\work_orders_20261202_183105.json"}
        with mock.patch("mock_qms.reset.reset_work_orders", return_value=fake):
            ok, msg = run_eval._reset_orders_preflight()
        self.assertTrue(ok, msg)
        self.assertIn("2 → 0", msg)
        self.assertIn("work_orders_20261202_183105.json", msg)

    def test_failure_is_not_swallowed(self):
        """连不上库/删除失败时，必须返回 False 而不是长得像成功。"""
        with mock.patch("mock_qms.reset.reset_work_orders",
                        side_effect=RuntimeError("connection refused")):
            ok, msg = run_eval._reset_orders_preflight()
        self.assertFalse(ok)
        self.assertIn("RuntimeError", msg)
        self.assertIn("connection refused", msg)


class KeepOrdersFlagTest(unittest.TestCase):
    """`--keep-orders` 必须走到"没匹配到用例"那一步，而不是"不认识的参数"。"""

    def _run(self, argv):
        buf = io.StringIO()
        old = sys.argv
        sys.argv = ["run_eval.py"] + argv
        try:
            with redirect_stdout(buf):
                rc = run_eval.main()
        finally:
            sys.argv = old
        return rc, buf.getvalue()

    def test_keep_orders_is_known(self):
        rc, out = self._run(["--keep-orders", "--only=__none__"])
        self.assertEqual(rc, 2)
        self.assertIn("没有匹配任何用例", out)
        self.assertNotIn("不认识的参数", out)

    def test_unknown_flag_still_rejected(self):
        """对照组：放行 `--keep-orders` 不等于放宽整张参数表。"""
        rc, out = self._run(["--keep-order"])   # 少一个 s，拼错
        self.assertEqual(rc, 2)
        self.assertIn("不认识的参数", out)


if __name__ == "__main__":
    unittest.main()
