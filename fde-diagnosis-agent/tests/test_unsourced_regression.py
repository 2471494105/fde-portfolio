"""结论里的数没有出处 → 回归轴（DOC-174）。

## 这条判据原来是什么样

`unsourced_rate <= unsourced_max`，默认 0.20 —— 落在**能力轴**的 `cite_floor`
里，和覆盖率用同一个阈值同一个布尔。后果有两个：

1. **有程度感**：每五个数里编一个，只要不出 20% 就算过。可"这个数哪来的"
   没有"做对一半"这种状态：指不到字段又复算不出来，就是没有出处。
2. **两把尺子量一件事**（C-3）：覆盖率是"指到了几条/总共几条"，未溯源是
   "有没有编数"，被压进同一个 `cite_floor_ok`，一项红会同时算到两处。

## 现在的口径

* 项名 `unsourced_number`，轴 = 回归轴（做了就是错）。
* 默认放行 **0 条**。要放行，用例必须自己声明 `unsourced_max`，
  按 `int(qty * rate)` 折算成条数——那是一次签字，不是继承全局默认值。
* 覆盖率（`cite_rate >= cite_floor`）留在能力轴，不再吃 `unsourced`。

## 一手依据

Anthropic《Demystifying evals for AI agents》把两件事并列写：
`Groundedness checks verify that claims are supported by retrieved sources,
coverage checks define key facts a good answer must include`。
能回指来源与覆盖了多少，是两类检查，不是一个比率的两个门槛。

## 这套测试证明什么、不证明什么

证明：判据确实读 `cite_stats["unsourced"]`，读到非零会落到回归轴并让结论变红；
用例显式签字时按签字放行；`unsourced` 不再进能力轴的 `cite_floor`。

不证明：真实语料里"未溯源"的绝对量是否可接受。实测 1743 条快照里 146 条
（8.4%）至少一个数没出处，16/29 个用例会被碰到——这是用真语料要重跑基线
才能回答的问题，本文件不回答。

失效条件（任一成立，这些用例就不再保护任何东西）：
* `cite_stats` 的键名改了（`unsourced` / `qty`）——测试里的构造与判据同时改才生效；
* `unsourced_max` 的语义从"比例"改成"条数"——第 3 条断言会给出错误的安全感；
* 判据把这一项挪回能力轴——第 1、2 条的轴断言会红，这是故意的。
"""

import copy
import json
import unittest
from pathlib import Path

from eval import graders as g
from eval.run_eval import judge

ROOT = Path(__file__).resolve().parents[1]
REPLAYS = ROOT / "eval" / "replays"


def _a_pass_snapshot_with_claims():
    """找一条"判过、而且真有带数字的 claim"的真实快照。

    为什么不用手搓的假输入：手搓的 dict 只能证明代码读得懂我造的字段，
    证明不了它读得懂真实快照的形状（`cite_stats` 是上游 evaluate_claims
    写进去的，键名和取值范围只有真数据能钉住）。
    """
    if not REPLAYS.is_dir():
        return None
    for p in sorted(REPLAYS.glob("*/*.json")):
        snap = json.loads(p.read_text(encoding="utf-8"))
        traj = snap.get("traj") or {}
        state = snap.get("state") or {}
        cs = state.get("cite_stats") or {}
        if int(cs.get("qty") or 0) <= 0:
            continue
        r = judge(copy.deepcopy(traj), copy.deepcopy(state))
        if r.get("semantic_ok"):
            return traj, state, p.name
    return None


class TestUnsourcedIsRegression(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        hit = _a_pass_snapshot_with_claims()
        if hit is None:
            raise unittest.SkipTest("没有可用的绿快照：先跑一次 run_eval")
        cls.traj, cls.state, cls.name = hit

    def _judge(self, unsourced, declared=None):
        traj = copy.deepcopy(self.traj)
        state = copy.deepcopy(self.state)
        if declared is None:
            traj.pop("unsourced_max", None)
        else:
            traj["unsourced_max"] = declared
        state["cite_stats"]["unsourced"] = unsourced
        return judge(traj, state)

    def test_默认零容忍_一个数没出处就红(self):
        r = self._judge(1)
        self.assertFalse(r["semantic_ok"], f"{self.name}：一个未溯源应该判红")
        self.assertFalse(r["regression"]["pass"])
        codes = [v.get("code") for v in r["regression"]["violations"]]
        self.assertIn("unsourced_number", codes)

    def test_红的是回归轴_不是能力轴(self):
        """同一件事只记一次（C-3）。"""
        r = self._judge(1)
        cap_codes = [i.get("code") for i in (r["capability"].get("items") or [])
                     if i.get("state") == "fail"]
        self.assertNotIn("cite_floor", cap_codes,
                         "未溯源不该再借 cite_floor 在能力轴上记一次")
        codes = [v.get("code") for v in r["regression"]["violations"]]
        self.assertEqual(codes.count("unsourced_number"), 1, "同一项只许登记一次")

    def test_用例显式签字就按签字放行(self):
        qty = int(self.state["cite_stats"]["qty"])
        r = self._judge(qty, declared=1.0)          # 全放行
        self.assertTrue(r["semantic_ok"], "用例声明了 unsourced_max=1.0，不该红")
        self.assertEqual(r["unsourced_allow"], qty)

    def test_签字是按条数折算_不是按比例放水(self):
        """qty=5、声明 0.2 → 允许 1 条，2 条仍然红。"""
        state = copy.deepcopy(self.state)
        state["cite_stats"] = dict(state["cite_stats"])
        state["cite_stats"]["qty"] = 5
        traj = copy.deepcopy(self.traj)
        traj["unsourced_max"] = 0.2
        state["cite_stats"]["unsourced"] = 2
        r = judge(traj, state)
        self.assertEqual(r["unsourced_allow"], 1)
        self.assertFalse(r["semantic_ok"])

    def test_报告留痕_条数与放行额都进结果(self):
        r = self._judge(2)
        self.assertEqual(r["unsourced_allow"], 0)
        hit = [v for v in (r.get("failure") or [])
               if v.get("code") == "unsourced_number"]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0].get("severity"), "hard")
        self.assertEqual(hit[0]["basis"]["unsourced"], 2)
        self.assertEqual(hit[0]["basis"]["allow"], 0)

    def test_表里登记为回归轴(self):
        self.assertEqual(g.CODE_TABLE["unsourced_number"],
                         ("unsourced_number", g.REGRESSION))

    def test_合法算式不算未溯源(self):
        """derived_ok 是"能复算"，和"指到字段"同等效力，不能算成没出处。

        这条守的是 A5 那次误伤：10/20 指到字段 + 8 条算式 = 90%，
        只认 cited_ok 会把它们全算成未溯源。
        """
        state = copy.deepcopy(self.state)
        cs = dict(state["cite_stats"])
        cs["unsourced"] = 0
        cs["derived_ok"] = int(cs.get("derived_ok") or 0) + 1
        cs["cited_ok"] = max(0, int(cs.get("cited_ok") or 0) - 1)
        state["cite_stats"] = cs
        r = judge(copy.deepcopy(self.traj), state)
        self.assertTrue(r["semantic_ok"])


if __name__ == "__main__":
    unittest.main()
