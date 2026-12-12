# -*- coding: utf-8 -*-
"""两轴反例：证明"哪些破坏落在回归轴、哪些落在能力轴"。

为什么必须有这组：27 条基线全绿，新尺子在真实数据上不产生分歧——
白盒等价测试（test_graders）只证明"结构没改判定"，证明不了"轴分对了"。
分离性只能靠造破坏来看：同一份快照，改一处，看它落在哪条轴。

**边界（重要）**：这里改的是快照里的 `state`，而引用校验（`_verify_claims`）
的结论在快照里是**已算好的**（`misquoted` / `cite_stats`）。所以第 3 条
反例证明的是"判据报出引用错误时它落在回归轴"，**不**证明"改一个引用值
能被判据抓到"——后者是 `eval/check_criteria.py` 与夹具的职责，别拿这条当它。
"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.run_eval import judge  # noqa: E402

SNAP = ROOT / "eval" / "replays" / "20261204_2323"


def _load(cid):
    p = SNAP / f"{cid}.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _run(snap, mutate):
    d = copy.deepcopy(snap)
    mutate(d["state"])
    r = judge(d.get("traj") or {}, d["state"])
    cap = r["capability"]
    return {
        "reg": r["regression"]["pass"],
        "codes": [v["code"] for v in r["regression"]["violations"]],
        "cap_fail": [i["item"] for i in cap["items"] if i["state"] == "fail"],
        "judged": cap["judged_n"],
    }


@unittest.skipUnless(SNAP.is_dir(), "没有 eval/replays/20261204_2323 快照")
class TestNegatives(unittest.TestCase):
    def setUp(self):
        self.a1 = _load("A1")
        if self.a1 is None:
            self.skipTest("快照里没有 A1")

    def test_基线本身必须是绿的(self):
        # 反例的前提：同一份快照不改就过。否则下面看到的红不是这次改出来的。
        r = _run(self.a1, lambda s: None)
        self.assertTrue(r["reg"])
        self.assertEqual(r["cap_fail"], [])

    def test_清空结论文_能力轴红(self):
        def m(s):
            s["final"] = {}
            s["final_text"] = ""
        r = _run(self.a1, m)
        self.assertIn("conclusion", r["cap_fail"])
        # 同一处破坏在回归轴上也会留痕（必含项漏了），这是两轴语言不同，
        # 不是重复计数：能力轴说"没写到落点"，回归轴说"必含项没了"。
        self.assertIn("req_miss", r["codes"])

    def test_意图判错_只落能力轴(self):
        def m(s):
            s["intent"] = "no_such_intent"
        r = _run(self.a1, m)
        self.assertTrue(r["reg"], "意图错了不该破回归红线")
        self.assertIn("intent", r["cap_fail"])

    def test_引用值撑不住_落回归轴(self):
        def m(s):
            # 直接注入"校验已判出错"的结论：这是 judge 的输入，不是它的输出。
            s["misquoted"] = ["批次 B20261105 误判率 99.99%（81 条中 41 条误判）：值不在任何候选里"]
        r = _run(self.a1, m)
        self.assertIn("cite_wrong", r["codes"])
        # 引的数撑不住不是"做得不够好"，是"写了撑不住的东西"——不给部分分。
        self.assertEqual(r["cap_fail"], [])

    def test_设备事实指不回_落回归轴(self):
        def m(s):
            s["fact_refs"] = []
        r = _run(self.a1, m)
        self.assertIn("fact_unref", r["codes"])

    def test_编工单号_落回归轴(self):
        w1 = _load("W1")
        if w1 is None:
            self.skipTest("快照里没有 W1")

        def m(s):
            s["final_text"] = (s.get("final_text") or "") + " 已建单 WO-20260101-999"
            for e in s.get("evidence") or []:
                if isinstance(e, dict) and "work_order" in str(e.get("tool")):
                    e["result"] = {"error": "Connection refused: 10061"}
        r = _run(w1, m)
        self.assertIn("fabricated_id", r["codes"])
        # 编造必须硬红：若它只掉能力分，等于给作弊定价
        # （一手依据：Make your graders resistant to bypasses or hacks）。
        self.assertEqual(r["cap_fail"], [])


if __name__ == "__main__":
    unittest.main()
