"""聚合入口自己的判据：十四节怎么合、四种退出码怎么定。

为什么单独写这一份（2026-12-03，批 C）：
`check_schema.py` 的十四节大多要连库（sandbox / client 两个库，还分 postgres 与
ro_reader 两种角色），`prove_gates` 按自己的边界不收「需环境」的闸，所以这十四节
红不红只能在有库的机器上看。但**入口本身**的判断不需要库：几节跑了、几节红、
几节没测成、几节拒跑、退出码取哪个，全是纯逻辑。

比批 B 多出的第四条码是 `3`：本节**明确拒绝给结论**（如 S5 的「量纲跳变，基准变了」）。
把它并进 2 会把「我拒判」说成「我没跑成」，并进 1 会把「不确定」说成「违反了」——
这两种错法在报告里长得一模一样，所以单独留一条码。
"""

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import contextlib
import io
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_schema  # noqa: E402


def _quiet(fn, *a):
    """入口会往 stdout / stderr 打运行日志；这里只关心退出码。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fn(*a)
    return code, out.getvalue()


def _fake(code, calls=None):
    def run(argv=None):
        if calls is not None:
            calls.append(list(argv or []))
        return code
    return run


class EntryAggregation(unittest.TestCase):
    """四条退出码语义：0 全过 / 1 有违反 / 2 未测成 / 3 拒跑。"""

    def setUp(self):
        self._saved = dict(check_schema.RUNNERS)

    def tearDown(self):
        check_schema.RUNNERS.clear()
        check_schema.RUNNERS.update(self._saved)

    def _all(self, code):
        for name in check_schema.SECTIONS:
            check_schema.RUNNERS[name] = _fake(code)

    def test_section_count(self):
        self.assertEqual(len(check_schema.SECTIONS), 15)
        self.assertEqual(set(check_schema.SECTIONS), set(check_schema.RUNNERS))

    def test_all_green_is_zero(self):
        self._all(0)
        self.assertEqual(_quiet(check_schema.main, [])[0], 0)

    def test_none_counts_as_pass(self):
        # 老脚本里有隐式 `return None`（source_values 曾经就是这样），别让它变成红。
        self._all(0)
        check_schema.RUNNERS["source_values"] = _fake(None)
        self.assertEqual(_quiet(check_schema.main, [])[0], 0)

    def test_any_red_wins(self):
        self._all(0)
        check_schema.RUNNERS["facts"] = _fake(1)
        self.assertEqual(_quiet(check_schema.main, [])[0], 1)

    def test_unrun_is_two_not_zero(self):
        self._all(0)
        check_schema.RUNNERS["db_floor"] = _fake(2)
        self.assertEqual(_quiet(check_schema.main, [])[0], 2)

    def test_registered_abort_does_not_make_exit_three(self):
        """已登记的拒跑不再让入口退 3（2026-12-13）。

        改之前 `device_station` 恒拒跑，整个入口恒退 3，5 节红跟着一起读成「没测成」。
        现在只认「拒跑且没登记」为真信号。
        """
        self._all(0)
        check_schema.RUNNERS["device_station"] = _fake(3)
        code, out = _quiet(check_schema.main, [])
        self.assertEqual(code, 0)
        self.assertIn("拒跑 1 节，都登记过", out)

    def test_unregistered_abort_still_exit_three(self):
        self._all(0)
        check_schema.RUNNERS["source_values"] = _fake(3)  # 不在 gate_states 里
        code, out = _quiet(check_schema.main, [])
        self.assertEqual(code, 3)
        self.assertIn("拒跑未登记", out)

    def test_fixable_registration_cannot_explain_abort(self):
        """拿 `fixable` 去解释拒跑必须无效——否则改个登记就能关掉一整节。"""
        self._all(0)
        check_schema.RUNNERS["source_values"] = _fake(3)
        reg = {"states": {**check_schema.gstate.load().get("states", {}),
                          "source_values": {"state": "fixable", "why": "可修",
                                            "due": "2026-12-20"}}}
        with unittest.mock.patch.object(check_schema.gstate, "load", lambda: reg):
            code, _ = _quiet(check_schema.main, [])
        self.assertEqual(code, 3)

    def test_refused_is_three_not_one(self):
        self._all(0)
        check_schema.RUNNERS["source_values"] = _fake(3)
        self.assertEqual(_quiet(check_schema.main, [])[0], 3)

    def test_red_beats_unrun_and_refused(self):
        self._all(0)
        check_schema.RUNNERS["data_contract"] = _fake(1)
        check_schema.RUNNERS["db_floor"] = _fake(2)
        check_schema.RUNNERS["source_values"] = _fake(3)
        self.assertEqual(_quiet(check_schema.main, [])[0], 1)

    def test_unrun_beats_refused(self):
        # 两个都不是结论，但「没跑成」比「拒判」更早暴露问题：先报它。
        self._all(0)
        check_schema.RUNNERS["db_floor"] = _fake(2)
        check_schema.RUNNERS["source_values"] = _fake(3)
        self.assertEqual(_quiet(check_schema.main, [])[0], 2)

    def test_only_runs_exactly_one_section_and_passes_argv(self):
        calls = []
        self._all(0)
        check_schema.RUNNERS["freshness"] = _fake(0, calls)
        code, _ = _quiet(check_schema.main, ["--only", "freshness", "--dsn=x", "--no-record"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [["--dsn=x", "--no-record"]])

    def test_only_equals_form(self):
        calls = []
        self._all(0)
        check_schema.RUNNERS["alarm_ack"] = _fake(0, calls)
        self.assertEqual(_quiet(check_schema.main, ["--only=alarm_ack"])[0], 0)
        self.assertEqual(calls, [[]])

    def test_unknown_section_is_two(self):
        self._all(0)
        self.assertEqual(_quiet(check_schema.main, ["--only", "no_such_gate"])[0], 2)

    def test_exception_counts_as_unrun(self):
        # 连不上库是真会发生的事：抛异常要落成 2，不许变成 0，也不许让进程带 traceback 退 1。
        def boom(argv=None):
            raise RuntimeError("connection refused")
        self._all(0)
        check_schema.RUNNERS["station_contract"] = boom
        self.assertEqual(_quiet(check_schema.main, [])[0], 2)


class DbFloorRefusalIsUnrun(unittest.TestCase):
    """真跑一条不需要库的路径：db_floor 拒绝在 fde_rag 上插脏行。

    这条不打库、不插数据，但会走完「聚合 → 本节 → 退出码」整条链，
    顺手钉住 db_floor 的 argv 适配层（它的 `main()` 原来只读 `sys.argv`）。
    """

    def test_refuses_on_fde_rag(self):
        dsn = admin(db="fde_rag")
        code, out = _quiet(check_schema.main, ["--only", "db_floor", f"--dsn={dsn}"])
        self.assertEqual(code, 2)
        self.assertIn("拒绝在 fde_rag 上跑", out)


class SourceValuesPrintsDenominator(unittest.TestCase):
    """S5 的分母要出现在跑的人眼前，不能只躺在 `--json-out` 里（DOC-155 §六）。

    这两条钉的是「打印」而不是「计算」：计算那一半在 `test_value_domain`，
    但如果没人把 `coverage` 打出来，那段统计就只是 JSON 里的一个没人读的键。
    """

    def _probe(self, rows):
        d = Path(tempfile.mkdtemp()) / "probe.csv"
        d.write_text("\n".join([",".join(["rec_id", "conf_pct"])]
                               + [",".join(r) for r in rows]) + "\n", encoding="utf-8")
        return d

    def test_skipped_values_show_up_as_denominator(self):
        p = self._probe([["1", "91"], ["2", ""]])
        code, out = _quiet(check_schema.main_source_values,
                           ["--client=client_a", "--table=defect_logs", f"--source={p}"])
        self.assertIn("分母 conf_pct.range 1/2（empty=1）", out, out)

    def test_clean_column_prints_nothing(self):
        """全判过的不打——每列一条会把真正的跳过淹掉。"""
        p = self._probe([["1", "91"], ["2", "88"]])
        code, out = _quiet(check_schema.main_source_values,
                           ["--client=client_a", "--table=defect_logs", f"--source={p}"])
        self.assertNotIn("分母", out, out)


class TableTagReadsStatus(unittest.TestCase):
    """屏幕上那个方括号标签只读 payload 的 `status`，不许按 findings 另算一遍（K-17）。

    旧写法 `{3:"FAIL-拒跑", 1:"FAIL", 0:"ok" if not findings else "warn"}[exit]` 与 payload 各算一遍，
    于是同一张表「屏幕是 warn、JSON 是 skipped」。两把尺子判同一件事，必有一天只改一把。
    """

    def test_tag_covers_exactly_the_declared_vocabulary(self):
        from app.ds import value_domain as vd
        self.assertEqual(set(check_schema.TABLE_TAG), set(vd.TABLE_STATUSES))

    @staticmethod
    def _payload(status, findings):
        return {"client": "client_a", "table": "devices", "rows_scanned": 5,
                "domains_checked": ["equip_no"], "findings": findings, "coverage": [],
                "profile": {"baseline": {"used": False, "reason": "no_baseline"}},
                "status": status, "exit": 0}

    def _run_with(self, payload):
        from app.ds import value_domain as vd
        saved = vd.analyze
        vd.analyze = lambda *a, **k: payload
        try:
            return _quiet(check_schema.main_source_values,
                          ["--client=client_a", "--table=devices", "--no-profile"])
        finally:
            vd.analyze = saved

    def test_note_only_prints_skip(self):
        r = self._payload("skipped", [{"column": "equip_no", "check": "empty",
                                       "severity": "note", "message": "列可空", "samples": []}])
        code, out = self._run_with(r)
        self.assertIn("[skip] client_a/devices", out, out)
        self.assertNotIn("[warn]", out, out)
        self.assertEqual(code, 0)

    def test_unknown_status_is_loud(self):
        """值不认识就 KeyError：新档位不许顶着旧标签出场。"""
        with self.assertRaises(KeyError):
            self._run_with(self._payload("weird", []))


if __name__ == "__main__":
    unittest.main()
