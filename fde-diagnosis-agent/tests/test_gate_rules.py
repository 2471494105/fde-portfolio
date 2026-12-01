"""C 类「闸不能红」的判据测试：把判断弄坏，看脚本认不认。

为什么要有这个文件（2026-12-01，DOC-111 节点 3）：
两个脚本原来都自带判断、却都不影响退出码——`check_ctx.py` 三项算完只 print，
`check_ds_delete.py` 连判断都没有，`status` 写死 "ok"。而 `data_health.py` 拿
`status != "ok"` 当删除同步的闸门，那条分支永远不可能触发。
光把出口接上不够，还得证明「弄坏了它真的会红」，否则下次谁改回常量都没人知道。
这里不连库、不调模型，只喂坏样本。
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_ctx  # noqa: E402
import check_ds_delete as cdd  # noqa: E402

FIXTURE_N = 5          # 与脚本里的 BASE 同长；断言只依赖「夹具几台」，不依赖具体名字


# ============================ 删除同步 ============================

def _step(label, live, actions=None, added=0, aborted=False):
    return (label, {"aborted": aborted, "added": added}, dict(actions or {}), live)


def healthy_log():
    """十二步（数字取自 2026-12-01 真跑那一轮的 eval/data_health.json）。"""
    return [
        _step("[1] 首轮全量 5 台（无水可删）", 5, {}, added=5),
        _step("[2] CX-105 第一次缺席（只记账，不删）", 5, {"mark_absent": 1}),
        _step("[3] CX-105 第二次缺席（判删）", 4, {"soft_delete": 1}),
        _step("[4] CX-105 回补（应复活）", 5, {"revive": 1}),
        _step("[5] CX-104 下发删除事件（立刻软删）", 4, {"soft_delete": 1}),
        _step("[6a] CX-103 缺席 1 次（被保护，转人工）", 4, {"protect": 1, "noop": 1}),
        _step("[6b] CX-103 缺席 2 次（仍不删）", 4, {"protect": 1, "noop": 1}),
        _step("[6c] CX-103 缺席 3 次（仍不删）", 4, {"protect": 1, "noop": 1}),
        _step("[6d] CX-105 缺席 1 次 + CX-103 回到快照（复活）", 4,
              {"revive": 1, "noop": 1, "mark_absent": 1}),
        _step("[7] 快照骤降到 1 台（整轮拒绝，一条不删）", 4, {}, aborted=True),
        _step("[8] CX-101 仍在快照，却又收到删除事件（矛盾，不删）", 4,
              {"noop": 2, "revive": 1}),
        _step("[9] CX-103 收到删除事件，但有未闭环工单（转人工）", 4,
              {"protect": 1, "noop": 1}),
        _step("[10] CX-101 内容变了 → 重灌这一条", 4,
              {"resync": 1, "revive": 1, "noop": 1}),
        _step("[11] 同一份快照再跑（指纹没变）→ 不该重灌", 4, {"noop": 1}),
        _step("[12] 新增 CX-106 只在快照里", 5, {"noop": 1}, added=1),
    ]


def judge(log, audit=None, miss=(), protected=("CX-101", "CX-103")):
    if audit is None:
        audit = sum(sum(a.values()) for _, _, a, _ in log)
    return cdd.step_problems(log, audit, list(miss), list(protected), FIXTURE_N)


class DeleteGateTest(unittest.TestCase):
    def test_healthy_run_passes(self):
        """十二步都按预期走完 → 零问题。这条先立住，否则下面几条红得没意义。"""
        self.assertEqual(judge(healthy_log()), [])

    def test_first_absence_delete_is_red(self):
        log = healthy_log()
        log[1] = _step("[2] CX-105 第一次缺席（只记账，不删）", 4, {"soft_delete": 1})
        out = judge(log)
        # 不止一条红：首次就删会让 [3] 的「台数减一」也对不上。
        # 这是把判定写成不变量（而不是「比某个数」）的副作用，认的是第一条。
        self.assertTrue(any("首次缺席就删了" in x for x in out), out)

    def test_snapshot_drop_not_aborted_is_red(self):
        log = healthy_log()
        log[9] = _step("[7] 快照骤降到 1 台", 3, {"soft_delete": 1}, aborted=False)
        out = judge(log)
        self.assertTrue(any("没有整轮拒绝" in x for x in out), out)

    def test_snapshot_drop_live_changed_is_red(self):
        log = healthy_log()
        log[9] = _step("[7] 快照骤降到 1 台", 3, {}, aborted=True)
        out = judge(log)
        self.assertTrue(any("护栏没拦住" in x for x in out), out)

    def test_protected_device_deleted_is_red(self):
        log = healthy_log()
        log[7] = _step("[6c] CX-103 缺席 3 次（仍不删）", 3, {"soft_delete": 1})
        out = judge(log)
        self.assertTrue(any("[6c]" in x for x in out), out)

    def test_missing_step_is_red(self):
        """步骤被删 = 它要证明的那件事没人验了，比数字不对更该红。"""
        out = judge(healthy_log()[:-1])
        self.assertEqual(len(out), 1)
        self.assertIn("步骤缺了 [12]", out[0])

    def test_audit_short_by_one_is_red(self):
        log = healthy_log()
        n = sum(sum(a.values()) for _, _, a, _ in log)
        self.assertEqual(n, 23)          # 真跑那一轮的审计条数
        out = judge(log, audit=n - 1)
        self.assertTrue(any("有判定没留痕" in x for x in out), out)

    def test_hash_column_missing_is_red(self):
        out = judge(healthy_log(), miss=["lens_model"])
        self.assertTrue(any("lens_model" in x for x in out), out)

    def test_protect_set_losing_fixture_is_red(self):
        out = judge(healthy_log(), protected=["CX-101"])
        self.assertTrue(any("保护集反查口径坏了" in x for x in out), out)

    def test_resync_without_change_is_red(self):
        log = healthy_log()
        log[13] = _step("[11] 同一份快照再跑（指纹没变）→ 不该重灌", 4, {"resync": 1})
        out = judge(log)
        self.assertTrue(any("[11]" in x for x in out), out)


# ============================ 上下文三件套 ============================

class CtxExitTest(unittest.TestCase):
    def test_all_three_verified_passes(self):
        self.assertEqual(check_ctx.exit_code(True, True, True), 0)

    def test_unverified_cross_process_is_red(self):
        """首跑没有上一进程的 thread：没验 ≠ 验过了。"""
        self.assertEqual(check_ctx.exit_code(True, True, None), 1)

    def test_failed_cross_process_is_red(self):
        self.assertEqual(check_ctx.exit_code(True, True, False), 1)

    def test_failed_trim_or_persist_is_red(self):
        self.assertEqual(check_ctx.exit_code(False, True, True), 1)
        self.assertEqual(check_ctx.exit_code(True, False, True), 1)


# ============================ 闸的门面（F 类） ============================
# 扫「闸脚本本身」的闸，前提是它自己别误判：把 exit(0) 当红会天天喊狼来了，
# 把裸 exit() 当红会误伤「走默认成功」的写法。

import audit_gates as ag  # noqa: E402
import check_readme_numbers as crn  # noqa: E402


class RedExitTest(unittest.TestCase):
    def test_nonzero_exit_is_red_path(self):
        self.assertEqual(len(ag.red_exits("import sys\nsys.exit(1)\n")), 1)

    def test_zero_and_bare_exit_are_not_red_paths(self):
        # 这两个和不写出口是一回事：一个永远绿，一个按参数默认（None→0）
        self.assertEqual(ag.red_exits("import sys\nsys.exit(0)\n"), [])
        self.assertEqual(ag.red_exits("import sys\nsys.exit()\n"), [])

    def test_raise_system_exit_counts(self):
        for src in ("raise SystemExit(2)\n", "raise SystemExit(main())\n",
                    "raise SystemExit('boom')\n"):
            self.assertEqual(len(ag.red_exits(src)), 1, src)

    def test_expression_argument_is_not_guessed_as_zero(self):
        # 静态看不出 main() 返回什么，硬判成零会把「raise SystemExit(main())」全标红
        self.assertEqual(len(ag.red_exits("import sys\nsys.exit(main())\n")), 1)

    def test_syntax_error_is_loud(self):
        with self.assertRaises(SyntaxError):
            ag.red_exits("def f(:\n")


class InverseSentenceTest(unittest.TestCase):
    def test_docstring_sentence_recognised(self):
        self.assertTrue(ag.has_inverse_sentence('"""反证：把 2 改成 1 会红。"""\n'))
        self.assertTrue(ag.has_inverse_sentence('"""反例：阈值 0。"""\n'))

    def test_body_comment_does_not_count(self):
        # 只看模块 docstring：这句是闸的身份说明，不是某次判断的注释
        self.assertFalse(ag.has_inverse_sentence('"""闸的说明。"""\n# 反证：改这里会红\n'))

    def test_no_docstring_is_false(self):
        self.assertFalse(ag.has_inverse_sentence("import os\n"))


class CiStaleCountTest(unittest.TestCase):
    def test_stale_number_is_caught(self):
        errs = crn.ci_stale_counts("再跑 813 个用例；失败时不用在 813 条输出里翻", 832)
        self.assertEqual(len(errs), 2)

    def test_matching_number_passes(self):
        self.assertEqual(crn.ci_stale_counts("再跑 832 个用例", 832), [])

    def test_absent_sentence_is_silent(self):
        # 没写这句就不管——这是注释，不是契约；但不能因为它不在就报错
        self.assertEqual(crn.ci_stale_counts("# 跑单测\nrun: python -m unittest", 832), [])


# ============================ 变异表（G 类） ============================
# 「每条闸都证明过会红」现在靠的是 prove_gates.py 的 TABLE。表自己也会坏：
# 条目缺字段、名字重复、变异函数名写错、或某个 mutate 根本没改到文件。
# 这里只钉表的结构与「没改到就炸」，真跑闸（控制组 + 变异组）在 CI 的 grader job。

import prove_gates as pg  # noqa: E402


class ProveTableTest(unittest.TestCase):
    def test_entries_are_complete_and_unique(self):
        names = [e["name"] for e in pg.TABLE]
        self.assertEqual(len(names), len(set(names)), f"条目名重复：{names}")
        for e in pg.TABLE:
            for k in ("name", "gate", "args", "touch", "stdout", "why"):
                self.assertIn(k, e, f"{e.get('name')} 缺字段 {k}")
            self.assertIn(e["touch"], pg._MUTATORS, f"{e['name']} 指向不存在的变异函数")
            self.assertTrue((pg.REPO / e["gate"]).exists(), f"{e['gate']} 不存在")

    def test_mutation_that_does_not_land_is_loud(self):
        # 2026-12-01 两次假绿都是 str.replace 没匹配上、文件一个字没改。
        # _mutate_text 必须在「没改到」时炸，而不是安静返回原文。
        tmp = Path(tempfile.mkdtemp())
        try:
            p = tmp / "x.txt"
            p.write_text("alpha", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                pg._mutate_text(p, r"beta", "gamma", "测试用")
            pg._mutate_text(p, r"alpha", "gamma", "测试用")
            self.assertEqual(p.read_text(encoding="utf-8"), "gamma")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_audit_reads_the_same_set(self):
        proven, note = ag.proven_gates()
        self.assertEqual(note, "", f"变异表读不出来：{note}")
        self.assertEqual(proven, set(pg.proven_gate_names()))
        missing, why = ag.proven_gates(Path("不存在的表.py"))
        self.assertEqual(missing, set(), "表不在时必须返回空集，不能假装全都有")
        self.assertIn("找不到", why)


if __name__ == "__main__":
    unittest.main()
