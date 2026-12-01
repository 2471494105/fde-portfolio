# -*- coding: utf-8 -*-
"""三态判定：pass / fail / unscored（2026-12-01，DOC-102）。

为什么单独一个文件：这三态的边界不是实现细节，是**通过率的分母**。
判错一次，报告上的正确率会同时错两个方向——
把跑批机器的故障算给模型（分母虚高、数字被拖低），
或把模型的问题洗成"没判"（分母变小、数字被抬高）。

判据只有一条铁律：判不出模型对不对，就不许记到模型账上。
所以规则是"只有 owner=model 才进分母"，不是"默认算模型错、少数例外"。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval import trials            # noqa: E402
from eval.run_eval import judge    # noqa: E402

TRAJ = {
    "id": "X1", "type": "硬件", "input": "x", "turns": [],
    "expect_tools": [], "final_keywords": [], "steps_range": [1, 99],
    "final_required": [], "forbid_words": [], "forbid_regex": [],
    "expect_group_by": [], "expect_unknown": [], "expect_intent": "diagnose",
}


def state(**kw):
    """一份"什么都没错"的最小 state，用关键字参数造各种失败形态。"""
    d = {"tool_names": [], "final": {"claims": [], "conclusion": "结论"},
         "final_text": "结论", "steps": 1, "blocked": [], "misquoted": [],
         "cite_stats": {}, "stop_reason": "enough", "check_retry": 0,
         "unknown": [], "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
         "route_by": "model", "model_intent": "diagnose", "fact_refs": []}
    d.update(kw)
    return d


class JudgeVerdictTest(unittest.TestCase):
    GATE = "三态裁决：owner 不是 model 的失败项一律不进分母，不许记到模型头上"

    def test_all_green_is_pass(self):
        r = judge(TRAJ, state())
        self.assertEqual(r["verdict"], "pass")
        self.assertTrue(r["semantic_ok"])
        self.assertEqual(r["unscored_reason"], "")

    def test_env_failure_is_unscored_not_fail(self):
        """整理答案时模型调用失败 = 跑批机器的问题：不进分母。"""
        r = judge(TRAJ, state(cite_stats={"svc_fail": 1}))
        self.assertFalse(r["semantic_ok"])
        self.assertEqual(r["verdict"], "unscored")
        self.assertEqual(r["unscored_reason"], "env")

    def test_uncertain_is_unscored(self):
        """步数越界分不清是题写窄了还是模型绕远路，两条都不许算。"""
        r = judge(dict(TRAJ, steps_range=[5, 9]), state(steps=1))
        self.assertEqual(r["verdict"], "unscored")
        self.assertIn("uncertain", r["unscored_reason"])

    def test_model_failure_is_fail(self):
        r = judge(dict(TRAJ, final_reversed=["排除污染"]),
                  state(final_text="镜头清洁度良好，排除污染",
                        final={"claims": [], "conclusion": "镜头清洁度良好，排除污染"}))
        self.assertEqual(r["verdict"], "fail")
        self.assertEqual(r["unscored_reason"], "")

    def test_half_baked_is_fail_not_pass(self):
        """半成品：预算/时钟用尽还没收口，结论只是截断快照。

        这两项以前从不参与判定——实测 185 份历史报告、1273 条结果里
        4 条半成品，其中 2 条被判通过。
        """
        for reason in ("budget_exhausted", "deadline_exhausted"):
            r = judge(TRAJ, state(stop_reason=reason))
            self.assertEqual(r["verdict"], "fail", reason)
            self.assertIn("half_baked", [f["code"] for f in r["failure"]])

    def test_enough_is_still_pass(self):
        """对照组：自己判断够了收工，不能被半成品规则误伤。"""
        self.assertEqual(judge(TRAJ, state(stop_reason="enough"))["verdict"], "pass")

    def test_non_model_owner_never_counts_against_model(self):
        """凡 owner 不是 model 的失败项，一条都不许进分母。

        逐条守：这是"判不出模型对不对就不许记到模型账上"的机器版，
        加了新的归因点却忘了归对档，这条会先红。
        """
        forms = [
            state(cite_stats={"svc_fail": 1}),                        # env
            state(steps=1),                                            # uncertain（配窄区间）
        ]
        trajs = [TRAJ, dict(TRAJ, steps_range=[5, 9])]
        for traj, st in zip(trajs, forms):
            r = judge(traj, st)
            self.assertEqual(r["verdict"], "unscored")
            owners = {f.get("owner") for f in r["failure"]}
            self.assertTrue(owners <= {"env", "case", "scorer", "uncertain"},
                            f"出现会记到模型账上的归因：{owners}")


def _rep(entries):
    """造一份最小报告：scope=full、cases_total 与实际条数一致。"""
    return {
        "meta": {"model": "m", "code_hash": "c" * 12, "cases_hash": "d" * 12,
                 "seed_hash": "s" * 12, "grader_hash": "g" * 12,
                 "scope": "full", "only": [], "cases_total": len(entries)},
        "results": entries,
    }


class TrialDenominatorTest(unittest.TestCase):
    GATE = "判不出的那轮既不许变红也不许变绿：两样都会污染 pass@1 与 pass^k"

    def test_unscored_round_does_not_become_a_red(self):
        """两轮：一轮过、一轮判不出。判不出那轮不许变成红。

        变成红 → pass@1 会读成 50%（模型背了机器的锅）；
        记成绿 → 白送一次。两种都错，正确做法是把它从这一轮的判定里剔掉。
        """
        r1 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": True,
                    "verdict": "pass"}])
        r2 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": False,
                    "verdict": "unscored"}])
        agg = trials.aggregate([r1, r2])
        case = agg["cases"][0]
        self.assertEqual(case["outcomes"], [True, None])
        self.assertTrue(case["judged"])
        self.assertTrue(case["pass_at_1"])
        self.assertIn("X1", agg["unscored"])

    def test_unscored_blocks_pass_caret_k_claim(self):
        """有一轮判不出，就不能声称"这条稳了三轮"。"""
        r1 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": True, "verdict": "pass"}])
        r2 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": False, "verdict": "unscored"}])
        agg = trials.aggregate([r1, r2])
        self.assertFalse(agg["cases"][0]["complete"])
        self.assertIsNone(agg["cases"][0]["all_pass"])

    def test_old_report_without_verdict_still_reads_semantic_ok(self):
        """兼容：2026-12-01 之前的报告没有 verdict 字段，仍按 semantic_ok 读。"""
        r1 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": True}])
        r2 = _rep([{"id": "X1", "type": "硬件", "semantic_ok": False}])
        agg = trials.aggregate([r1, r2])
        self.assertEqual(agg["cases"][0]["outcomes"], [True, False])
        self.assertEqual(agg["unscored"], [])


if __name__ == "__main__":
    unittest.main()
