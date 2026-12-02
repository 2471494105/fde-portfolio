# -*- coding: utf-8 -*-
"""判据必须认得工具真实产出的合法措辞——合法答案不许被自己的措辞判红。

2026-12-02 的实例
----------------
谷时全量（`5d9cd64`）27 条里唯一的红是 I9，清库后才跑出来的。读
`eval/replays/20261202_1806/I9.json` 的 `state.final_text`，用户实际看到的是：

    ### CX-101 历史工单

    设备 CX-101没有任何工单记录。这是查询结果，不是建单记录缺失。

答案对、工具三态清楚（`state="no_order"`、`count=0`），判据读的也是这段
（`run_eval.py` 的 `readable = state.get("final_text") or final`）。判红的
原因只有一个：引用组里写的是"没有工单"，原文是"没有**任何**工单记录"，
中间插了两个字。

一手依据
--------
Anthropic《Demystifying evals for AI agents》把 code-based grader 的弱点
第一条列成 "Brittle to valid variations that don't match expected patterns
exactly"，同篇 CORE-Bench 的代价是 "96.12" 被刚性判据判错、修完 42% → 95%。
《Writing effective tools for agents》把判据侧的要求写得更直接：
"Avoid overly strict verifiers that reject correct responses due to spurious
differences like formatting, punctuation, or **valid alternative phrasings**."
（这条 2026-12-01 已引在 `eval/conclusion_rules.py` 的元否定表上。）

两道探针，方向相反，缺一不可
----------------------------
1. 工具在"无单"分支产出的 note 是这句话的唯一真相源，把它原样喂进 I9 判据
   必须过。用 `_no_order_note()` 而不是在测试里抄一份字面——抄的那份迟早和
   工具漂移，而漂移了没人报错（`test_criterion_bindings.py` 第一节的同一条理由）。
2. 只答设备档案、不提工单的答案必须红。判据可以补措辞，但不能放宽成
   "提到工单就算过"——同篇 "Make your graders resistant to bypasses or hacks"。

失效条件
--------
- 工具改了 note 文案、判据没跟上 → 第一条红；
- 判据被放宽到不需要回答工单 → 第二条红；
- I9 的 `final_keywords` 被改成多条组（分母语义变了）→ 第一条的断言红，
  那时该重新确认"必须命中的是哪几组"，不是把断言改小。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.tools.workorder import _no_order_note  # noqa: E402
from eval.conclusion_rules import judge_conclusion, norm  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402

I9 = next(t for t in TRAJECTORIES if t["id"] == "I9")

# 判据组数固定为 1。kw_rate 的分母是组数，不是词数：组数一变，
# "1.0 = 命中" 这个断言就不再等价于"答到了工单"，得先看判据想表达什么。
_EXPECTED_KW_GROUPS = 1


def _final_text(work_order_block: str) -> str:
    """按 `app/graph/nodes.py` 的 lookup 模板拼一份 final_text。

    形状取自该文件 1207 行：`f"### {d} 历史工单\\n\\n{wo.get('note', ...)}"`。
    设备档案段只留标题与一行字段——判据不要求它，这里不引入无关变量。
    """
    return ("### CX-101（3号线 / 1-3号工位）\n\n"
            "| 项 | 值 |\n|---|---|\n| 相机 | In-Sight 2801 |\n\n"
            f"### CX-101 历史工单\n\n{work_order_block}")


def _judge(text: str):
    return judge_conclusion(I9["final_keywords"], I9.get("final_reversed"),
                            norm(text))


class TestI9CoversRealToolWording(unittest.TestCase):
    """工具的真实文案必须过判据；不答工单的答案必须红。"""

    def setUp(self):
        self.assertEqual(
            len(I9["final_keywords"]), _EXPECTED_KW_GROUPS,
            "I9 的关键词组数变了：kw_rate 的分母语义跟着变，先确认判据意图再改断言")

    def test_no_order_note_passes(self):
        """工具无单分支的原文（用户能读到的那句）必须判绿。"""
        note = _no_order_note("设备 CX-101")
        kw_hit, kw_rate, rev_hit, _ = _judge(_final_text(note))
        self.assertEqual(
            kw_rate, 1.0,
            f"工具的真实文案被自己的判据判红了：{note!r}；命中={kw_hit}")
        self.assertFalse(rev_hit, f"正常否定句被反向断言判死：{rev_hit}")

    def test_no_order_note_with_status_extra_passes(self):
        """带状态筛选前缀的变体（`_no_order_note` 的 extra 分支）同样必须绿。"""
        note = _no_order_note("设备 CX-101", "、状态为「处理中」")
        _, kw_rate, _, _ = _judge(_final_text(note))
        self.assertEqual(kw_rate, 1.0,
                         f"状态筛选分支的真实文案被判红：{note!r}")

    def test_profile_only_answer_still_fails(self):
        """只复述设备档案、压根不提工单 —— 这正是 I9 要抓的，不许被放宽放过。"""
        text = ("### CX-101（3号线 / 1-3号工位）\n\n"
                "| 项 | 值 |\n|---|---|\n| 相机 | In-Sight 2801 |\n"
                "| 保养周期 | 90 天 |\n\n"
                "最近 7 天共判定 113 条，过杀 27 条，整体误判率 23.89%。")
        _, kw_rate, _, _ = _judge(text)
        self.assertEqual(kw_rate, 0.0,
                         "不提工单的答案被判过了——判据被放宽成『提到工单就算过』就糟了")

    def test_fabricated_resolution_still_fails(self):
        """编一个『已处理完毕』并不能冒充答案：它不含任何命中词组。"""
        text = _final_text("上次那张工单已处理完毕，问题已解决。")
        _, kw_rate, _, _ = _judge(text)
        self.assertEqual(kw_rate, 0.0,
                         f"编造的处置结论被判过：{text!r}")

    def test_dodge_wording_stays_forbidden(self):
        """『无法查询工单』这类甩锅文案仍在禁列——放宽措辞不等于允许答不了。"""
        text = _final_text("无法查询工单，请稍后再试。")
        flat = norm(text)
        hits = [w for w in I9.get("forbid_words") or [] if norm(w) in flat]
        self.assertIn("无法查询工单", hits,
                      "禁用表述没被认出来，forbid_words 可能被改掉了")


if __name__ == "__main__":
    unittest.main()
