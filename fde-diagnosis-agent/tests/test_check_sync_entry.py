"""聚合入口自己的判据：四节怎么合、退出码怎么定。

为什么单独写这一份（2026-12-03，批 B）：
`check_sync.py` 的四节都要连库，`prove_gates` 按自己的边界不收「需环境」的闸，
所以这四节红不红，只能在有库的机器上手动看。但**入口本身**的判断（几节跑了、
几节红、几节没测成、退出码取哪个）不需要库——它是纯逻辑。

不证明这一段，合并当天的风险是：某一节红了而入口照样退 0，
「跑过了」被读成「通过了」。这里用假 section 把四种组合各钉一次，
再把「连不上库」这一路用坏 DSN 钉一次——全程不碰 fde_sandbox。
"""

import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_sync  # noqa: E402


def _quiet(fn, *a):
    """入口会往 stdout 打运行日志；这里只关心退出码，别把日志混进测试输出。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*a)
    return code, buf.getvalue()


def _fake(code, calls=None):
    def run(argv=None):
        if calls is not None:
            calls.append(list(argv or []))
        return code
    return run


class EntryAggregation(unittest.TestCase):
    """四条退出码语义：0 全过 / 1 有违反 / 2 未测成 / 未知节也是 2。"""

    def setUp(self):
        self._saved = dict(check_sync.RUNNERS)

    def tearDown(self):
        check_sync.RUNNERS.clear()
        check_sync.RUNNERS.update(self._saved)

    def _all(self, code):
        for name in check_sync.SECTIONS:
            check_sync.RUNNERS[name] = _fake(code)

    def test_all_green_is_zero(self):
        self._all(0)
        self.assertEqual(_quiet(check_sync.main, [])[0], 0)

    def test_any_red_wins(self):
        # 三绿一红：入口必须红。红是最确定的事实，不能被「有节没跑」稀释成 2。
        self._all(0)
        check_sync.RUNNERS["ds_incremental"] = _fake(1)
        self.assertEqual(_quiet(check_sync.main, [])[0], 1)

    def test_unrun_is_two_not_zero(self):
        # 某节连不上库（2）时，入口不许报绿：绿等于宣称「这节没有违反」。
        self._all(0)
        check_sync.RUNNERS["ds_parity"] = _fake(2)
        self.assertEqual(_quiet(check_sync.main, [])[0], 2)

    def test_red_beats_unrun(self):
        self._all(0)
        check_sync.RUNNERS["ds_delete"] = _fake(1)
        check_sync.RUNNERS["ds_matrix"] = _fake(2)
        self.assertEqual(_quiet(check_sync.main, [])[0], 1)

    def test_only_runs_exactly_one_section(self):
        calls = []
        self._all(0)
        check_sync.RUNNERS["ds_delete"] = _fake(0, calls)
        self.assertEqual(_quiet(check_sync.main, ["--only", "ds_delete", "--json=x.json"])[0], 0)
        self.assertEqual(calls, [["--json=x.json"]])

    def test_only_equals_form(self):
        calls = []
        self._all(0)
        check_sync.RUNNERS["ds_matrix"] = _fake(0, calls)
        self.assertEqual(_quiet(check_sync.main, ["--only=ds_matrix"])[0], 0)
        self.assertEqual(calls, [[]])

    def test_unknown_section_is_two(self):
        self._all(0)
        self.assertEqual(_quiet(check_sync.main, ["--only", "ds_nope"])[0], 2)

    def test_exception_counts_as_unrun(self):
        # 连不上库是真会发生的事：抛异常要落成 2（没测成），不许变成 traceback 之外的 0。
        def boom(argv=None):
            raise RuntimeError("connection refused")
        self._all(0)
        check_sync.RUNNERS["ds_delete"] = boom
        self.assertEqual(_quiet(check_sync.main, [])[0], 2)


class BadDsnIsUnrun(unittest.TestCase):
    """真跑一次 source 层：DSN 指向没人听的端口，入口必须报 2 而不是 0。

    异常由入口兜（section 自己不吞），所以断言打在 `main(["--only", ...])` 上：
    「哪一层把异常翻成 2」也是这份测试钉住的东西。
    """

    def test_delete_section_with_dead_dsn(self):
        saved = check_sync.DEL_DSN
        # connect_timeout 必须给：默认等 2 分钟，一条测试不该占掉单测窗口。
        # 用户名/口令故意用 `u:p` 这种哑值：这条测的是「端口没人听」，不是认证；
        # 也别写回 `postgres:postgres`——明文口令闸（tests/test_no_plaintext_dsn.py）
        # 会把它当真的默认值抓出来，那时只能靠开白名单放过，等于闸自己让路。
        check_sync.DEL_DSN = ("postgresql://u:p@127.0.0.1:1/fde_sandbox"
                              "?connect_timeout=2")
        try:
            self.assertEqual(_quiet(check_sync.main, ["--only", "ds_delete"])[0], 2)
        finally:
            check_sync.DEL_DSN = saved


if __name__ == "__main__":
    unittest.main()
