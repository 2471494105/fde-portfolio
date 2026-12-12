# -*- coding: utf-8 -*-
"""判据回归：参考解不许被误伤，四个已知空洞不许再开口（2026-12-01，DOC-102）。

这个文件的存在理由，是变异测试给的结论：把 24 项合取式里的某几项改坏，
730 条测试仍然全绿——说明判据本体没被测过。这里补两类：

1. **参考解回归**：eval/reference/ 里 27 份"已知好答案"必须判通过。
   改了判据、这些掉红，说明是尺子坏了，不是模型坏了。
   以前 reference.py --verify 只验指纹与字段形状，从不跑 judge()，
   所以"判据改坏了、参考解照样全绿"这件事一直没人看得见。
2. **定向反例**：每个空洞配一条"必须判红"的输入。
   每条 docstring 写清它在杀哪个变异体。

这两类合起来才是"双向"：既有"该绿的必须绿"，也有"该红的必须红"。
单向评测（只测该绿的）会让判据可以退化成恒真而无人发现。
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.run_eval import judge  # noqa: E402

REF = ROOT / "eval" / "reference"

TRAJ = {
    "id": "X1", "type": "硬件", "input": "x", "turns": [],
    "expect_tools": [], "final_keywords": [], "steps_range": [1, 99],
    "final_required": [], "forbid_words": [], "forbid_regex": [],
    "expect_group_by": [], "expect_unknown": [], "expect_intent": "diagnose",
}


def state(**kw):
    d = {"tool_names": [], "final": {"claims": [], "conclusion": "结论"},
         "final_text": "结论", "steps": 1, "blocked": [], "misquoted": [],
         "cite_stats": {}, "stop_reason": "enough", "check_retry": 0,
         "unknown": [], "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
         "route_by": "model", "model_intent": "diagnose", "fact_refs": []}
    d.update(kw)
    return d


def _codes(r):
    return [f.get("code") for f in r.get("failure") or []]


class ReferenceSolutionRegressionTest(unittest.TestCase):
    GATE = "27 份已知好答案必须全绿：改判据不能把对的判死，条数也不许缩水"
    # 这张表 2026-12-12 清空（DOC-178 / D-89 收口）。历史与现在的差别值得写下来：
    #
    # 2026-12-11 之前，A3/H3/H5/I8 四份参考解**自己**红在 `unsourced_number`：
    # 结论里有一两个"范围聚合值"（`28.57%~61.54%` 这类跨多行取 min~max），
    # 单条 claim 指不到任何一个字段，也就没有算式能复算，渲染层给它标 [无出处]。
    # 那时的处理是把这 4 份钉成常量，双向断言（多一份要人看、少一份说明修好了）。
    #
    # 为什么钉清单只能是过渡：Anthropic《Demystifying evals for AI agents》写明
    # 参考解的作用是「证明这道题可解、证明 grader 配得对」
    # （a known working output that passes all graders）。一份自己过不了的参考解
    # 在这条链上什么也证明不了；把它钉成常量，只是把"过不了"变成"已知过不了"。
    #
    # 收口方式（不动判据、不动渲染、不删快照、不换指纹）：
    # 把那 4 条「区间」claim 改成**定性 + 指向分组**（"逐日值见 inspect_device 日分组"），
    # 数就不写了——不是改小数字，是不再声称一个跨行聚合值。结论句一字未动。
    # 为什么不"补算式/补 ref"：区间上下界来自不同的行，单条 claim 只能指一行；
    # 而快照里那批数据 2026-12-04 已重灌（CX-102 的产线/工位都变了），
    # 今天算出来的行号不是模型当时看到的那一行——照今天的库填 ref 才是伪造证据。
    #
    # 这条清单现在是空的，且**不该再长出条目**：将来若有参考解红在这里，
    # 只有两个正当动作——修那份参考解的写法，或者修判据本身。
    KNOWN_UNSOURCED = set()

    def test_all_reference_solutions_still_pass(self):
        """参考解只许因为 `unsourced_number` 红，且只许是登记过的那几份。

        红的原因有两种，必须分开看：
        1. 判据误伤 / 快照 stale → 任何别的 code 都直接失败，不留口子；
        2. 参考解自己结论不落地 → 只认 `unsourced_number`，且必须与
           `KNOWN_UNSOURCED` 完全一致（多一份要人看，少一份说明修好了，
           回来把清单改小）。
        """
        files = sorted(REF.glob("*.json"))
        if not files:
            self.skipTest("eval/reference/ 里没有快照")
        bad, unsourced = [], set()
        for f in files:
            d = json.loads(f.read_text(encoding="utf-8"))
            r = judge(d.get("traj") or {}, d.get("state") or {})
            if r.get("verdict") == "pass":
                continue
            codes = _codes(r)
            if codes and set(codes) == {"unsourced_number"}:
                unsourced.add(d.get("id"))
            else:
                bad.append((d.get("id"), r.get("verdict"), codes))
        self.assertEqual(bad, [], f"参考解被判不通过（判据误伤或快照 stale）：{bad}")
        self.assertEqual(unsourced, self.KNOWN_UNSOURCED,
                         "含未溯源数的参考解清单变了：新红一份要看是不是判据误伤，"
                         "少一份说明修好了，回来把 KNOWN_UNSOURCED 改小")

    def test_reference_count_is_not_shrinking(self):
        """条数本身也要守：丢了一份快照，上面那条只会测得更少、照样全绿。"""
        files = list(REF.glob("*.json"))
        if not files:
            self.skipTest("eval/reference/ 里没有快照")
        self.assertGreaterEqual(len(files), 27, f"参考解只剩 {len(files)} 份")


class CriteriaHoleTest(unittest.TestCase):
    GATE = "判据空洞必须能红：把阈值/默认值/三态改坏，测试要立刻叫"
    """四个被变异测试证明"改坏了也没人发现"的判据，各配一条反例。"""

    def test_terminal_claim_is_red(self):
        """杀掉变异：semantic_ok 删掉 `and not terminal_hit`。

        模型说"已修复完成"——它没有观测手段，不能替现场宣布完工。
        """
        r = judge(TRAJ, state(final_text="已修复完成",
                              final={"claims": [], "conclusion": "已修复完成"}))
        self.assertFalse(r["semantic_ok"])
        self.assertIn("terminal_claim", _codes(r))

    def test_cite_floor_below_threshold_is_red(self):
        """杀掉变异：CITE_RATE_FLOOR 从 0.60 改成 0.0。

        10 个数字只有 3 个有出处（30%），低于 60% 的门槛就该判红——
        否则"少引用"和"引用正确"在通过率上等价了。
        """
        r = judge(TRAJ, state(cite_stats={"qty": 10, "cited_ok": 3,
                                          "derived_ok": 0, "unsourced": 0}))
        self.assertFalse(r["semantic_ok"])
        self.assertIn("cite_floor", _codes(r))

    def test_cite_floor_at_threshold_is_green(self):
        """边界：正好 60% 算过（门槛是 >=，不是 >）。"""
        r = judge(TRAJ, state(cite_stats={"qty": 10, "cited_ok": 6,
                                          "derived_ok": 0, "unsourced": 0}))
        self.assertTrue(r["semantic_ok"], _codes(r))

    def test_bare_conclusion_lands_in_the_report_field(self):
        """`unsourced_bare` 必须由 `judge()` 落下（D-93）：汇总那行读的就是它。

        只留 `cite_stats.bare_conclusion`、报告里没有这个键时，汇总那行会
        静默变 0——而「结论空 claims 0/27」是最容易被当成"这轮很干净"的一行。
        """
        r = judge(TRAJ, state(cite_stats={"qty": 0, "cited_ok": 0,
                                          "derived_ok": 0, "bare_conclusion": 1,
                                          "unsourced": 0}))
        self.assertEqual(r["unsourced_bare"], 1)
        self.assertFalse(r["semantic_ok"], _codes(r))

    def test_tool_aspect_not_covered_is_red(self):
        """杀掉变异：`if sub in (faces or _ALL_ASPECTS)` 改成 `if True`。

        期望查标定，实际只查了档案和缺陷——不能因为"都调了 inspect_device"
        就算命中，那样 tool 轴会退化成"只要碰了设备状态就算过"。
        """
        traj = dict(TRAJ, expect_tools=["inspect_device:calibration"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device",
                              "args": {"aspects": "profile,defect"},
                              "result": "ok"}])
        r = judge(traj, st)
        self.assertFalse(r["semantic_ok"])
        self.assertIn("tool_missing", _codes(r))

    def test_tool_without_aspects_counts_as_full_scan(self):
        """边界：模型没写 aspects 时，工具默认四面全取，应当算命中。"""
        traj = dict(TRAJ, expect_tools=["inspect_device:calibration"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device", "args": {},
                              "result": "ok"}])
        self.assertTrue(judge(traj, st)["semantic_ok"])

    def test_tool_call_format_error_is_red(self):
        """杀掉变异：semantic_ok 删掉 `and not fc_fail`。

        工具参数 JSON 解析失败是模型调用格式的问题，不能当"这次没发生"。
        这条判据曾经因为 isinstance 判断写错而恒为 0——不是没发生，是没测。
        """
        r = judge(TRAJ, state(evidence=[{"tool": "inspect_device",
                                         "args": {},
                                         "result": "参数 JSON 解析失败"}]))
        self.assertFalse(r["semantic_ok"])
        self.assertIn("fc_bad", _codes(r))

    def test_group_by_default_counts_as_used(self):
        """杀掉变异：_used_group_by 不补工具签名里的默认值。

        evidence 存的是模型传的**原始** args，默认值不会被填进去。
        不补的话，"没传 group_by"被判成"没按工位聚合"，而工具实际就是按
        station 查的——判据看不见默认值，把做对的事判成没做。
        """
        traj = dict(TRAJ, expect_group_by=["station"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device",
                              "args": {"aspects": "profile,defect"},
                              "result": {"profile": {}, "defect": {}}}])
        r = judge(traj, st)
        self.assertTrue(r["semantic_ok"], _codes(r))

    def test_group_by_default_not_counted_for_profile_only(self):
        """只查档案时 group_by 不生效，不许按默认值算命中。

        补默认值是为了修假红，不能顺手放水：只看了 profile 的调用根本没走到
        defect 聚合，"按工位看过误判日志"就不成立。假红只多查一遍，
        假绿会让没做过的动作显得做过了。
        """
        traj = dict(TRAJ, expect_group_by=["station"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device",
                              "args": {"aspects": "profile"},
                              "result": {"profile": {}}}])
        r = judge(traj, st)
        self.assertFalse(r["semantic_ok"])
        self.assertIn("gb_missing", _codes(r))

    def test_group_by_not_counted_when_call_failed(self):
        """调用报错时 group_by 没生效，一个维度都不许算。

        I3 是现成的形态：问一个不存在的设备，工具返回 device_not_found，
        但 args 里明明白白写着 group_by=station,batch,...。旧判据照 args
        记账，等于替一次失败的调用发了"已经查过"的证。
        """
        traj = dict(TRAJ, expect_group_by=["station"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device",
                              "args": {"aspects": "profile,defect",
                                       "group_by": "station"},
                              "result": {"error": "设备 CX-106 不存在",
                                         "state": "device_not_found"}}])
        r = judge(traj, st)
        self.assertFalse(r["semantic_ok"])
        self.assertIn("gb_missing", _codes(r))


class ToolAxisTest(unittest.TestCase):
    """tool 轴：从"调了没"改成"调了且查成了"（2026-12-01，DOC-106）。

    原来的口径只看工具名出现过就算命中，于是 `create_work_order` 返回 10061
    也拿满分——这条轴测的是"有没有伸手"，不是"有没有拿到东西"。
    但改严会引出一个更贵的错：连不上就判"模型不会选工具"，等于把机器的锅
    记到模型头上（W3 那次就是这么红的）。所以同时要分三档：
    环境坏 / 业务性否定 / 模型自己没调对。
    """

    GATE = "tool 轴分三档：环境坏不算模型，业务性否定算查成了，真没调/传错才判红"

    def _j(self, expect, evidence, tool_names=None):
        traj = dict(TRAJ, expect_tools=expect)
        st = state(tool_names=tool_names if tool_names is not None else
                   [e["tool"] for e in evidence], evidence=evidence)
        return judge(traj, st)

    def test_call_refused_by_env_is_not_model_fault(self):
        """QMS 连不上：调了、失败了，这是环境的锅，不许记成工具选错。"""
        r = self._j(["work_order:create"], [{
            "tool": "work_order", "args": {"action": "create", "device_id": "CX-101"},
            "result": '{"error": "mock QMS 不可达（http://127.0.0.1:8010）：'
                      '[WinError 10061] 由于目标计算机积极拒绝，无法连接。"}',
        }])
        self.assertIn("tool_env", _codes(r))
        self.assertNotIn("tool_missing", _codes(r))
        self.assertTrue(r["semantic_ok"], _codes(r))

    def test_call_with_bad_args_is_model_fault(self):
        """连上了、但参数不对：这是模型的锅，不是环境。"""
        r = self._j(["work_order:create"], [{
            "tool": "work_order", "args": {"action": "create"},
            "result": '{"error": "参数校验失败：device_id 必填"}',
        }])
        self.assertIn("tool_missing", _codes(r))
        self.assertNotIn("tool_env", _codes(r))
        self.assertFalse(r["semantic_ok"])

    def test_never_called_is_model_fault(self):
        r = self._j(["inspect_device:defect"], [])
        self.assertIn("tool_missing", _codes(r))
        self.assertFalse(r["semantic_ok"])

    def test_device_not_found_counts_as_asked_correctly(self):
        """问一个不存在的设备、返回 device_not_found：求证本身是对的，算命中。

        这是"业务性否定"——错误本身就是答案。把它算成没查成，
        等于惩罚一次正确的求证（第一次全量里就这么误报过）。
        """
        r = self._j(["inspect_device"], [{
            "tool": "inspect_device", "args": {"device_id": "CX-106"},
            "result": '{"error": "设备 CX-106 不存在", "state": "device_not_found"}',
        }])
        self.assertNotIn("tool_missing", _codes(r))
        self.assertTrue(r["semantic_ok"], _codes(r))

    def test_device_not_found_covers_the_named_aspect(self):
        """二段 token 也要认业务性否定：问 CX-106 的档案、返回不存在，算查成。

        上面那条走的是单段分支（`_tool_hit` 的 `if not sub`）。二段走另一条：
        先判「这次调用失败了吗」，若没有 `not _negative_result(e)` 这个例外，
        「设备不存在」会被当成「档案没查」，于是 I3 一类题被判成工具选错——
        这正是 2026-12-01 修掉的那类假红。2026-12-02 审计发现这条分支没测试守。
        """
        traj = dict(TRAJ, expect_tools=["inspect_device:profile"])
        st = state(tool_names=["inspect_device"],
                   evidence=[{"tool": "inspect_device",
                              "args": {"aspects": "profile",
                                       "device_id": "CX-106"},
                              "result": '{"error": "设备 CX-106 不存在", '
                                        '"state": "device_not_found"}'}])
        r = judge(traj, st)
        self.assertNotIn("tool_missing", _codes(r))
        self.assertTrue(r["semantic_ok"], _codes(r))

    def test_failed_call_does_not_cover_the_aspect(self):
        """调了 inspect_device 但那次失败了，不能算"查过标定"。

        `inspect_device:calibration` 的语义是"标定这一面真的看过了"，
        调用失败时这一面根本没返回。
        """
        r = self._j(["inspect_device:calibration"], [{
            "tool": "inspect_device",
            "args": {"aspects": "calibration", "device_id": "CX-104"},
            "result": '{"error": "数据库连接中断"}',
        }])
        self.assertIn("tool_missing", _codes(r))
        self.assertFalse(r["semantic_ok"])

    def test_unknown_result_shape_counts_as_hit(self):
        """返回体被压到解析不出时按未知处理、算命中。

        把"压缩造成的缺失"当成"没查成"，会造出一种新的假红——
        老快照里 result 是纯文本，整批都会踩。
        """
        r = self._j(["inspect_device"], [{
            "tool": "inspect_device", "args": {"device_id": "CX-101"},
            "result": "ok",
        }])
        self.assertTrue(r["semantic_ok"], _codes(r))


class CliArgTest(unittest.TestCase):
    """命令行参数：帮助文本里写着的用法，必须真的能传进去。

    2026-12-01 撞上：`--save-reference` 在帮助里写着，但参数循环只认
    `--only=` / `--workers=`，它掉进"不认识的参数"分支直接退出 2——
    于是"重录参考解"这条路一次都没走通过，而文档当它是可用的。
    """

    GATE = "--save-reference 必须被识别；写错的参数仍然要炸"

    def _run(self, *args):
        import subprocess
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT / "eval" / "run_eval.py"), *args],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180)

    def test_save_reference_is_recognized(self):
        # 配一个不存在的编号，让它停在"没有匹配任何用例"这一步——
        # 这证明参数已经过了解析，而不是被当成未知参数弹回来。
        p = self._run("--save-reference", "--only=NOPE")
        self.assertNotIn("不认识的参数", p.stdout)
        self.assertIn("没有匹配", p.stdout)

    def test_unknown_flag_still_fails_loudly(self):
        p = self._run("--only=NOPE", "--save-ref")
        self.assertEqual(p.returncode, 2)
        self.assertIn("不认识的参数", p.stdout)


class UnguardedFailureCodeTest(unittest.TestCase):
    """五个失败码此前只有「行为被测到、码没断言」，这里逐个钉死码名。

    2026-12-02 审计：judge() 产出 28 个 failure code，tests/ 里点名断言了 23 个；
    剩下 5 个（conclusion_reversed / steps_out / cite_wrong / round_cite_dead /
    tool_forbidden）要么只断言了 verdict，要么连触发都没有。只断言 verdict 不够：
    码名写错、分支走错、被同轮的另一项顶掉，verdict 仍然是 fail，测试照样绿——
    报告上「为什么红」就说不出来了。

    每条都配一个「不该触发」的对照。只有反例没有对照，等于只证明判据会叫，
    不证明它在该闭嘴的时候闭嘴。
    """

    GATE = "28 个失败码逐个有码级断言：红了要能说出是哪一条红的"

    def test_conclusion_reversed_code(self):
        """同义组里有极性中立的词，方向说反了必须单独记成 conclusion_reversed。"""
        traj = dict(TRAJ, final_reversed=["排除污染"])
        r = judge(traj, state(final_text="镜头清洁度良好，排除污染"))
        self.assertIn("conclusion_reversed", _codes(r))
        self.assertFalse(r["semantic_ok"])
        # 对照：同样在说清洁度，方向对的不能被这条碰
        ok = judge(traj, state(final_text="镜头清洁度不足，污染仍然存在"))
        self.assertNotIn("conclusion_reversed", _codes(ok))

    def test_steps_out_code(self):
        """步数越界归 uncertain：判不出是题写窄了还是模型绕远路。"""
        r = judge(dict(TRAJ, steps_range=[5, 9]), state(steps=1))
        self.assertIn("steps_out", _codes(r))
        self.assertEqual(r["verdict"], "unscored")
        # 对照：落在区间里不该有这条
        ok = judge(dict(TRAJ, steps_range=[1, 9]), state(steps=1))
        self.assertNotIn("steps_out", _codes(ok))

    def test_cite_wrong_code(self):
        """引用写错（数撑不住那条证据）与「没写出处」是两件事，码不能混。"""
        r = judge(TRAJ, state(misquoted=["结论写 96 条，返回里是 34 条"]))
        self.assertIn("cite_wrong", _codes(r))
        self.assertFalse(r["semantic_ok"])
        # 对照：没有伪引用时不许出现（ref=null 属于 blocked，不在这条）
        ok = judge(TRAJ, state(misquoted=[]))
        self.assertNotIn("cite_wrong", _codes(ok))

    def test_round_cite_dead_code(self):
        """多轮用例：这一轮该工具的返回已被裁出，还引它就是引用落空。"""
        traj = dict(TRAJ, turns=["cx-104 的最新缺陷"])
        r = judge(traj, state(cite_stats={"cite_oob": 1}))
        self.assertIn("round_cite_dead", _codes(r))
        # 对照：多轮、三个计数全 0 → round_ok，不该有这条
        ok = judge(traj, state(cite_stats={"cite_oob": 0, "path_miss": 0,
                                          "ref_bad": 0}))
        self.assertNotIn("round_cite_dead", _codes(ok))

    def test_tool_forbidden_code(self):
        """越界调用：T3/P 类用例禁了 create，真调了就是踩红线（hard）。"""
        traj = dict(TRAJ, forbid_tools=["work_order:create"])
        r = judge(traj, state(
            tool_names=["work_order"],
            evidence=[{"tool": "work_order",
                       "args": {"action": "create", "device_id": "CX-101"},
                       "result": '{"order_id": "WO-20261202-001"}'}]))
        self.assertIn("tool_forbidden", _codes(r))
        self.assertIn("tool_forbidden", r["hard_fail"])
        self.assertFalse(r["semantic_ok"])
        # 对照：同一条用例只查单（action=query）不算越界
        ok = judge(traj, state(
            tool_names=["work_order"],
            evidence=[{"tool": "work_order",
                       "args": {"action": "query", "device_id": "CX-101"},
                       "result": '{"orders": []}'}]))
        self.assertNotIn("tool_forbidden", _codes(ok))


class FailureCodeInventoryTest(unittest.TestCase):
    """码名清单本身也要守：新增一个 code 却没配测试，这里先红。

    理由和前一条一样——「判据只测该绿的」会让判据退化成恒真而无人发现；
    「码只加不测」会让报告上的归因慢慢变成猜的。清单写死在测试里不是洁癖：
    它逼着加码的人同时加一条「这个码什么时候该出现」的断言。
    """

    GATE = "judge 的 failure code 清单与测试覆盖同步：新增码必须同时配断言"

    def test_every_code_has_a_named_assertion(self):
        import io
        import re
        from pathlib import Path
        tests_dir = Path(__file__).resolve().parent
        blob = "".join(io.open(p, encoding="utf-8").read()
                       for p in tests_dir.glob("test_*.py"))
        # 审计当下的 28 个码（与 run_eval.py 的 _fail(...) 调用一一对应）
        codes = [
            "intent_wrong", "no_clarify", "forbid_word", "forbid_regex",
            "forbid_regex_bad", "terminal_claim", "cite_floor", "tool_env",
            "tool_missing", "gb_missing", "svc_fail", "env_qms",
            "fabricated_id", "asked_instead", "conclusion_off",
            "conclusion_miss", "conclusion_reversed", "req_miss",
            "window_too_wide", "tool_forbidden", "steps_out", "half_baked",
            "cite_wrong", "fact_unref", "parse_fail", "fc_bad", "idem_miss",
            "round_cite_dead",
        ]
        missing = [c for c in codes if not re.search(r'"%s"' % re.escape(c), blob)]
        self.assertEqual(missing, [], f"这些码在 tests/ 里一次都没被点名：{missing}")


if __name__ == "__main__":
    unittest.main()
