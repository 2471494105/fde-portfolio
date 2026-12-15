"""工具轴：判「拿到哪类证据」（DOC-172），工具名只剩路径提示与计数。

D-37 的两级（证据级 / 路径级）解决的是"缺哪个 token 判不判死"；本批把判据
的输入换成证据种类，于是：

1. 期望的**证据种类**拿到 → pass；缺 → **fail**（`tool_missing`）；
2. `expect_tools_soft` 里的 token 缺了，只进 `tool_soft_miss` 计数，**不参与判死**；
3. 27 条里点名的软工具都必须真在 `expect_tools` 里、且条数不是 0——
   否则"路径提示"可以变成"悄悄把整条工具轴关掉"，测试却全绿。

注意 `ev()` 造的是**工具真实返回的形状**（键名决定这类证据算不算拿到）：
`{"rows": []}` 这种占位体在新口径下是"调了但没拿到那一面"，会把用例判红——
这不是判据错，是夹具造了一个真实工具不会返回的返回体。
"""

import unittest

from eval.run_eval import judge
from eval.trajectories import TRAJECTORIES


def state(**kw):
    d = {"tool_names": [], "final": {"claims": [], "conclusion": "结论"},
         "final_text": "结论", "steps": 1, "blocked": [], "misquoted": [],
         "cite_stats": {}, "stop_reason": "enough", "check_retry": 0,
         "unknown": [], "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
         "route_by": "model", "model_intent": "diagnose", "fact_refs": []}
    d.update(kw)
    return d


def ev(*faces):
    """一次"查成了"的设备调用。

    返回体按 `app/tools/inspect.py` 的真实形状造：请求哪一面，顶层就有那一面的键
    （`profile` / `defect` / `calibration` / `light`）。键在 = 这类证据拿到了；
    键不在 = 调了没拿到（DOC-172 的判法）。"""
    out = []
    for f in faces:
        out.append({"tool": "inspect_device", "args": {"aspects": f},
                    "result": {f: {"records": []}}})
    return out


TRAJ = {
    "id": "T-SOFT",
    "type": "硬件",
    "expect_intent": "diagnose",
    "expect_tools": ["inspect_device:defect", "inspect_device:profile"],
    "expect_tools_soft": ["inspect_device:profile"],
    # 判死只看这一行：缺陷统计必须拿到；档案只是"最自然那条路"（软）。
    "expect_evidence": ["defect_stats"],
    "expect_group_by": [],
    "final_keywords": ["结论"],
    "steps_range": (1, None),
}


class SoftToolTest(unittest.TestCase):
    GATE = "判产出不判走法：路径级工具缺了不判死，证据级缺了照旧判死"

    def test_soft_miss_still_passes_and_is_recorded(self):
        r = judge(TRAJ, state(evidence=ev("defect")))
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["tool_soft_miss"], ["inspect_device:profile"])

    def test_hard_miss_still_fails(self):
        r = judge(TRAJ, state(evidence=ev("profile")))
        self.assertEqual(r["verdict"], "fail")
        self.assertIn("tool_missing", [f["code"] for f in r["failure"]])

    def test_neither_called_fails_on_hard_only(self):
        """一个都没调：理由是缺证据级那个，不是缺两个。"""
        r = judge(TRAJ, state(evidence=[]))
        self.assertEqual(r["verdict"], "fail")
        # 判据报的是缺哪类**证据**，不是缺哪个工具 token（DOC-172）
        basis = [f["basis"]["missing"] for f in r["failure"] if f["code"] == "tool_missing"]
        self.assertEqual(basis, [["defect_stats"]])
        self.assertEqual(r["tool_soft_miss"], ["inspect_device:profile"])

    def test_full_hit_has_empty_soft_miss(self):
        r = judge(TRAJ, state(evidence=ev("defect", "profile")))
        self.assertEqual(r["verdict"], "pass")
        self.assertEqual(r["tool_soft_miss"], [])


class DeclaredSoftTest(unittest.TestCase):
    GATE = "登记层：软工具必须是 expect_tools 的子集，且不许把整条工具轴关成空"

    def test_soft_tokens_are_subset_of_expect(self):
        for t in TRAJECTORIES:
            soft = set(t.get("expect_tools_soft") or [])
            self.assertTrue(soft <= set(t.get("expect_tools") or []),
                            f"{t['id']} 的 expect_tools_soft 不在 expect_tools 里：{soft}")

    def test_a_real_number_of_cases_declare_soft(self):
        """8 条（2026-12-02 实测）。写死一个下限而不是精确值：
        新增用例时不必改测试，但"有人一条条删光"会红。"""
        soft_cases = [t["id"] for t in TRAJECTORIES if t.get("expect_tools_soft")]
        self.assertGreaterEqual(len(soft_cases), 6, f"只剩 {soft_cases}")
        self.assertLessEqual(len(soft_cases), len(TRAJECTORIES) - 1,
                             "全库都成了路径级 = 工具轴被悄悄关掉")


class SeverityVsVerdictTest(unittest.TestCase):
    """把「已知不一致」钉住，而不是让它自由漂（2026-12-02，D-39 决定）。

    `tool_missing` 这条失败的 `severity` 至今仍是 `soft`，但 verdict 现在按
    **硬缺**判 fail（D-37 之后）。两者语义不一致，为什么不当场统一：

    - 失败归属统计（报告里"算模型 / 算用例 / 算机器"）按 severity 归类，
      改一处会让**新旧报告的同一指标不可比**；
    - 现在要统一，得连带决定"路径级缺失那条记哪个 severity"，那是设计问题，
      不是笔误，不能顺手改。

    所以本轮决定：**保持 `soft`，把现状写成断言**。谁要改，先看到这条红，
    再决定是改测试还是改设计——而不是夜里悄悄改掉，第二天发现历史报告读不出。
    """

    def test_hard_miss_failure_is_still_severity_soft(self):
        r = judge(TRAJ, state(evidence=[]))
        codes = [f["code"] for f in r["failure"]]
        self.assertIn("tool_missing", codes)
        entry = next(f for f in r["failure"] if f["code"] == "tool_missing")
        self.assertEqual(entry["severity"], "soft",
                         "severity 被改成别的值了：先确认失败归属统计与历史报告怎么办")
        self.assertEqual(r["verdict"], "fail",
                         "硬缺却判 pass：D-37 的两级工具轴被改坏了")


if __name__ == "__main__":
    unittest.main()