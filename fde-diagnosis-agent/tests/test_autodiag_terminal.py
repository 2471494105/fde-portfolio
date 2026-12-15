"""出口语义：终点声明必须传到判定层（2026-12-14，DOC 待编号）。

背景是 F 组实测（2026-12-13）：用 `ask_user` 现生成的那段模板追问去做 `to_outcome`，
得到 `usable=True / OK / route`——一段"要排查原因还是看数据"的追问被记成可用结论，
下游据此决定告警等级与退出码。

根因不是词表漏词：`ask_user → END` 是六条终止路径里唯一不经过 finalize 的出口，
它的返回值不带 intent，而 understand 那一轮的 intent 很可能是 diagnose
（"想诊断，但缺设备号"本来就是 diagnose + 路由转追问）。
上游知道的事实没有传下去，下游只能对正文猜。

这一批把"终点"变成契约字段，用四个性质钉住：
  1. intake 每轮清零 `terminal`——跨轮不串味；
  2. `ask_user` 出口自己声明 `terminal=clarify`；
  3. `to_outcome` 优先读终态声明，且压得过正文里的结论词；
  4. 旧会话（没有 terminal 键）仍靠 `intent=clarify` 兜底，不能把兼容路径删掉。

以及一条评测侧：27 条里必须至少有一条真的走出口状态（I7 声明 expect_status）。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.autodiag import judge  # noqa: E402
from app.autodiag.contract import DiagStatus  # noqa: E402
from app.graph import nodes  # noqa: E402
from app.graph.state import RESET_EACH_TURN, fresh_reset_values  # noqa: E402

# 2026-12-13 用 ask_user 现生成的原话（有设备、有现象、让用户选下一步）
ASK_TEXT = (
    "CX-101 你提到「夜班误判率升高」。\n\n"
    "- 要排查原因：回一句「查原因」，我取证后给判断\n"
    "- 只想看数据：回一句「看数据」，我直接把最近档案和误判统计给你"
)


def st(**kw):
    d = {"final_text": "", "intent": "", "evidence": [], "blocked": [],
         "cite_stats": {}, "terminal": ""}
    d.update(kw)
    return d


class TerminalContractTest(unittest.TestCase):
    def test_intake_resets_terminal(self):
        self.assertIn("terminal", RESET_EACH_TURN)
        self.assertEqual(fresh_reset_values()["terminal"], "")

    def test_ask_user_declares_terminal(self):
        out = nodes.ask_user({
            "slots": {"phenomenon": "夜班误判率升高", "device_id": "CX-101"},
            "device_ids": ["CX-101"], "turn": 1, "user_msg": "CX-101 夜班误判率升高",
        })
        self.assertEqual(out["terminal"], "clarify")
        self.assertIn("final_text", out)

    def test_template_ask_is_insufficient_by_contract(self):
        # 这句话一个"追问词"都没有（无 请提供/还缺/？/吗/呢），词表永远抓不到；
        # 只有终点声明能救它。这一条就是 F 组的回归用例。
        out = judge.to_outcome(st(final_text=ASK_TEXT, terminal="clarify"), 1.0)
        self.assertIs(out.status, DiagStatus.INSUFFICIENT)
        self.assertEqual(out.kind_source, judge.KIND_ROUTE)

    def test_terminal_beats_conclusion_words(self):
        # 正文带「原因」「建议」也不许抬成结论：终点是契约，词表只是兜底。
        out = judge.to_outcome(
            st(final_text=ASK_TEXT + "\n原因可能有很多，建议先查原因。", terminal="clarify"),
            1.0)
        self.assertIs(out.status, DiagStatus.INSUFFICIENT)

    def test_no_terminal_diagnosis_stays_ok(self):
        out = judge.to_outcome(
            st(final_text="根因是光源亮度衰减：累计 8620 小时已超额定寿命。",
               intent="diagnose",
               evidence=[{"tool": "inspect_device", "result": "{}"}],
               terminal=""), 1.0)
        self.assertIs(out.status, DiagStatus.OK)

    def test_legacy_state_without_terminal_still_uses_intent(self):
        # 旧会话落盘的 state 没有 terminal 键；intent=clarify 的兜底不能删。
        out = judge.to_outcome(
            st(final_text="请提供设备编号，我才能判断。", intent="clarify"), 1.0)
        self.assertIs(out.status, DiagStatus.INSUFFICIENT)


class EvalStatusAxisTest(unittest.TestCase):
    """评测必须至少有一条用例真的读生产出口，而不是只看正文。"""

    def test_i7_declares_expect_status(self):
        from eval.trajectories import TRAJECTORIES  # noqa: E402
        case = next(c for c in TRAJECTORIES if c["id"] == "I7")
        self.assertEqual(case.get("expect_status"), "insufficient")

    def test_judge_asserts_expect_status(self):
        """判据确实会因出口状态不符判红——不是把字段写进用例就完事。

        用一个不花钱的合成 state 跑 `judge()`：正例（终点追问）status_ok 必须为真，
        反例（同一用例、正文是结论）必须为假。这样接线的正确性不依赖真跑模型。
        """
        from eval.run_eval import judge  # noqa: E402
        from eval.trajectories import TRAJECTORIES  # noqa: E402
        from app.autodiag.judge import KIND_ROUTE  # noqa: E402

        case = next(c for c in TRAJECTORIES if c["id"] == "I7")

        def base(**kw):
            d = {"tool_names": [], "final": {"claims": [], "conclusion": "结论"},
                 "final_text": "", "steps": 0, "blocked": [], "misquoted": [],
                 "cite_stats": {}, "stop_reason": "enough", "check_retry": 0,
                 "unknown": [], "evidence": [], "intent": "clarify", "intent_conf": 0.9,
                 "route_by": "model", "model_intent": "clarify", "fact_refs": [],
                 "terminal": ""}
            d.update(kw)
            return d

        good = judge(case, base(final_text=ASK_TEXT, terminal="clarify"))
        self.assertTrue(good["status_ok"], good.get("failure"))
        self.assertEqual(good["outcome_status"], "insufficient")
        self.assertEqual(good["outcome_kind"], KIND_ROUTE)

        bad = judge(case, base(final_text="根因是光源亮度衰减。", terminal="", intent="diagnose"))
        self.assertFalse(bad["status_ok"])
        self.assertEqual(bad["outcome_status"], "ok")


if __name__ == "__main__":
    unittest.main()
