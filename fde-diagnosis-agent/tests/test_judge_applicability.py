"""适用性：判据没设条件时，这一项记「不适用」，不记「判过且过」（DOC-173）。

C-1 的三条跨层契约里，「缺失 ≠ 通过 / 未判 ≠ 缺」在报表层（`coverage3`）已经落了；
这一批把它落到**判据本体**（`eval/run_eval.py` 的两轴登记）。这里钉两件事：

1. **没设判据 → 不适用**：用例既没有 `final_keywords` 也没有 `expect_unknown` 时，
   `conclusion` 这一项不许算成"判过且过"（它会和"结论被逐字验过"长得一样）。
2. **判了但没过 → 仍是判过**：设了 `expect_unknown` 而模型没拿到那条结构事实，
   这一条是**红**，而且要留在 `state_rate` 的分母里。传"结果"而不是"期望"会让它
   掉出分母——少一个红的，通过率反而变高。
3. **新能力项必须自己声明适用性**：`applicable` 默认 True 是 fail-open，
   写新判据的人忘了传，缺失就又变成通过。所以用静态闸把"默认"变成"必须签字"。
"""

import ast
import unittest
from pathlib import Path

from eval.run_eval import judge

ROOT = Path(__file__).resolve().parent.parent
RUN_EVAL = ROOT / "eval" / "run_eval.py"

#: 允许不传 `applicable` 的能力项 → 理由。判据：这一项在**任何**用例上都能量。
#: 别为了让闸变绿往这里加名字——加一个就是给"缺失当通过"开一条新口子。
UNCONDITIONAL = {
    "steps": "steps_range 是用例必填键，任何一条都能量出走了几步；量不了的那天另开一项",
}


def state(**kw):
    d = {"tool_names": [], "final": {"claims": [], "conclusion": "结论"},
         "final_text": "结论", "steps": 1, "blocked": [], "misquoted": [],
         "cite_stats": {}, "stop_reason": "enough", "check_retry": 0,
         "unknown": [], "evidence": [], "intent": "diagnose", "intent_conf": 0.9,
         "route_by": "model", "model_intent": "diagnose", "fact_refs": []}
    d.update(kw)
    return d


def traj(**kw):
    base = {
        "id": "T-APPLIC",
        "type": "硬件",
        "expect_intent": "diagnose",
        "expect_tools": [],
        "expect_evidence": [],
        "expect_group_by": [],
        "final_keywords": [],
        "steps_range": (1, None),
    }
    base.update(kw)
    return base


def cap_item(r, name):
    items = r["capability"]["items"]
    hit = [i for i in items if i["item"] == name]
    if not hit:
        raise AssertionError(f"能力轴里没有 {name}：{[i['item'] for i in items]}")
    return hit[0]


class NoCriteriaIsNotPassTest(unittest.TestCase):
    GATE = "判据没设条件时记「不适用」，不记「判过且过」"

    def test_无判据的结论记不适用(self):
        t = traj()  # 没关键词、没结构事实期望
        r = judge(t, state())
        self.assertFalse(r["conclusion_judged"],
                         "用例压根没设结论判据，却被算成『判过』")
        self.assertEqual(cap_item(r, "conclusion")["state"], "na",
                         "没设判据的结论项必须是 na（不适用），不能是 pass")
        # 不适用不进判过分母
        judged = [i for i in r["capability"]["items"] if i["state"] in ("pass", "fail")]
        self.assertNotIn("conclusion", [i["item"] for i in judged])

    def test_判了但没过仍算判过(self):
        """设了结构事实期望、模型没拿到：这是红，而且必须留在分母里。"""
        t = traj(expect_unknown=["device_not_found"])
        r = judge(t, state(unknown=[]))
        self.assertTrue(r["conclusion_judged"],
                        "设了 expect_unknown 却记成『没判』——红的那条会掉出通过率分母")
        self.assertEqual(cap_item(r, "conclusion")["state"], "fail")
        self.assertEqual(r["verdict"], "fail")

    def test_设了期望且拿到了就是过(self):
        t = traj(expect_unknown=["device_not_found"])
        r = judge(t, state(unknown=[{"kind": "device_not_found"}]))
        self.assertTrue(r["conclusion_judged"])
        self.assertEqual(cap_item(r, "conclusion")["state"], "pass")


class EveryCapabilityItemDeclaresApplicabilityTest(unittest.TestCase):
    """静态闸：能力轴每一项都要显式写 `applicable=`，或进 UNCONDITIONAL 并给理由。

    为什么用静态闸而不是运行时断言：运行时只能看见"这一次"的分支——某个用例
    恰好走到未判分支才会露。这项默认值的毛病是**没人走到就永远不露**，
    所以要在源码层问"你签字了吗"。
    """

    GATE = "新能力项不许靠 applicable 的默认 True 蒙过去"

    def _capability_calls(self):
        tree = ast.parse(RUN_EVAL.read_text(encoding="utf-8"))
        out = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            if not (isinstance(f, ast.Attribute) and f.attr == "add"):
                continue
            # axis.add("名字", _axes.CAPABILITY, ...) —— 只看能力轴
            if len(node.args) < 2:
                continue
            ax = node.args[1]
            if not (isinstance(ax, ast.Attribute) and ax.attr == "CAPABILITY"):
                continue
            first = node.args[0]
            if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
                raise AssertionError(
                    f"第 {node.lineno} 行的 axis.add 第一参数不是字符串字面量，"
                    f"静态闸读不到项名")
            out.append((first.value, {kw.arg for kw in node.keywords}, node.lineno))
        return out

    def test_每个能力项都声明了适用性(self):
        calls = self._capability_calls()
        self.assertGreaterEqual(
            len(calls), 9,
            f"只扫到 {len(calls)} 个能力项——登记方式变了（例如不再用 axis.add），"
            f"这条闸就成了空转")
        missing = [(name, line) for name, kws, line in calls
                   if "applicable" not in kws and name not in UNCONDITIONAL]
        self.assertEqual(
            missing, [],
            f"这些能力项没声明 applicable（默认 True = 缺失当通过）：{missing}")

    def test_无条件项必须给得出理由(self):
        for name, reason in UNCONDITIONAL.items():
            self.assertGreaterEqual(len(reason.strip()), 20,
                                    f"{name} 的『为什么总能判』写得太短，等于没写")

    def test_无条件白名单不许掺进不在代码里的名字(self):
        names = {name for name, _, _ in self._capability_calls()}
        stale = set(UNCONDITIONAL) - names
        self.assertEqual(stale, set(),
                         f"白名单里有已不存在的项：{stale}——留着会让下一个人照着抄")


if __name__ == "__main__":
    unittest.main()
