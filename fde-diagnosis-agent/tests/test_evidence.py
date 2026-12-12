# -*- coding: utf-8 -*-
"""证据种类层：表闭合、迁移正确、与旧口径等价、三条归属不混。

为什么要有这组测试：

1. **迁移是手写的，手写就会错**。27 条用例的 `expect_evidence` 是按
   "expect_tools 去掉路径级 → 映射成种类"算出来的，一旦某条抄错，判据就
   悄悄换了考卷，而报告上只有分数变了、没有原因。所以"用例声明 == 旧词表反推"
   是断言，不是注释。
2. **等价是这一步的全部承诺**。这一步只换判据的输入、不改判定，于是
   "快照重判 0 分歧"可以被机器验。真改判定的那批到了，删的是这条测试
   （分歧届时是合法的，DOC-172 写了删除时机）。
3. **三种归属不能混**：拿到了 / 认不出 / 调了报错——混掉的后果是
   "服务挂了"被记成"模型没查到"（假红），或"压缩到认不出"被记成"拿到了"（假绿）。
"""
import glob
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval import evidence as ev  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402


def _apply_face(args):
    """造一条 inspect_device 调用的 args（aspects 决定取哪几面）。"""
    return {"aspects": args} if args is not None else {}


def _one(tool, result, args=None):
    e = {"tool": tool, "result": json.dumps(result, ensure_ascii=False)}
    if args is not None:
        e["args"] = args
    return {"evidence": [e]}


class TestTable(unittest.TestCase):
    def test_每类证据都登记了判定要素(self):
        for kind, spec in ev.KINDS.items():
            self.assertIn("tool", spec, kind)
            self.assertTrue(spec.get("keys"), f"{kind}: 没有 keys 就判不出拿到了")
            self.assertIn("negative_ok", spec, kind)

    def test_token映射完整且落在表内(self):
        self.assertEqual(len(ev.TOKEN_TO_KIND), 8)
        for token, kind in ev.TOKEN_TO_KIND.items():
            self.assertIn(kind, ev.KINDS, f"{token} 映射到表外的 {kind}")
            # 反向也要在：表里每一类都得有一个 token 能指到，否则迁移会漏掉它
        self.assertEqual(set(ev.TOKEN_TO_KIND.values()), set(ev.KINDS))

    def test_归一到八类(self):
        self.assertEqual(len(ev.KINDS), 8)


class TestMigration(unittest.TestCase):
    """27 条用例的 expect_evidence 必须与旧词表反推一致。"""

    def test_每条用例都声明了expect_evidence(self):
        # 这条同时封住"新用例忘写字段、靠回放派生蒙混"的口子：
        # `run_eval.judge` 只在字段缺失时才按旧词表反推，而那条路径只该服务
        # 冻结在 replay JSON 里的历史用例（报告里标 evidence_source=derived_from_tools）。
        missing = [c["id"] for c in TRAJECTORIES if "expect_evidence" not in c]
        self.assertEqual(missing, [], "这些用例没写 expect_evidence")

    def test_声明值等于旧词表反推(self):
        bad = []
        for c in TRAJECTORIES:
            soft = set(c.get("expect_tools_soft") or [])
            want = [k for k in ev.KINDS
                    if k in {ev.TOKEN_TO_KIND[t]
                             for t in (c.get("expect_tools") or [])
                             if t in ev.TOKEN_TO_KIND and t not in soft}]
            got = list(c.get("expect_evidence") or [])
            # 比集合不比列表：`missing()` 按 expect 的顺序返回缺项，顺序只影响
            # 报告里的排列，不影响判定。要求顺序一致只会制造无意义的改动。
            if set(got) != set(want):
                bad.append((c["id"], got, want))
        self.assertEqual(bad, [], "expect_evidence 与 expect_tools 反推不一致")

    def test_种类值都在表内(self):
        bad = [(c["id"], k) for c in TRAJECTORIES
               for k in (c.get("expect_evidence") or []) if k not in ev.KINDS]
        self.assertEqual(bad, [])


class TestAttribution(unittest.TestCase):
    """三种归属：拿到了 / 认不出 / 调了报错。"""

    def test_有键就算拿到(self):
        got, unk, _und = ev.obtained(_one("inspect_device", {"defect": {"rate": 0.1}},
                                          {"aspects": "defect"}))
        self.assertIn("defect_stats", got)
        self.assertEqual(unk, 0)

    def test_空chunks也算查过(self):
        got, _unk, _und = ev.obtained(_one("search_manual", {"chunks": []}))
        self.assertIn("manual_chunks", got)

    def test_查无此设备算拿到profile(self):
        got, _unk, _und = ev.obtained(_one("inspect_device",
                                           {"error": "x", "state": "device_not_found"},
                                           {"aspects": "profile"}))
        self.assertIn("device_profile", got)

    def test_调了报错不算拿到(self):
        got, unk, _und = ev.obtained(_one("inspect_device", {"error": "boom"},
                                          {"aspects": "defect"}))
        self.assertNotIn("defect_stats", got)
        self.assertEqual(unk, 0, "报错不是'认不出'，两种归属不能混")

    def test_认不出只计数不判拿到(self):
        got, unk, und = ev.obtained({"evidence": [{"tool": "inspect_device",
                                                  "result": "…截断…"}]})
        self.assertEqual(got, set())
        self.assertEqual(unk, 1)
        # 认不出 ≠ 没拿到：四类设备证据全落"判不出"，由调用方剔出分母
        self.assertEqual(und, {"device_profile", "defect_stats",
                               "light_state", "calibration_state"})

    def test_没写aspects等于四面全取(self):
        got, _unk, _und = ev.obtained(_one("inspect_device", {"calibration": {"ok": True}}))
        self.assertIn("calibration_state", got)

    def test_工单按action分两类(self):
        q, _u1, _d1 = ev.obtained(_one("work_order", {"orders": [], "count": 0},
                                       {"action": "query"}))
        self.assertIn("order_query", q)
        self.assertNotIn("order_create", q)
        c, _u2, _d2 = ev.obtained(_one("work_order", {"order_id": "WO-1", "deduped": False},
                                       {"action": "create"}))
        self.assertIn("order_create", c)

    def test_缺什么按声明的顺序返回(self):
        m, got, _und, _unk = ev.missing(["light_state", "defect_stats"],
                                        _one("inspect_device", {"defect": {}},
                                             {"aspects": "defect"}))
        self.assertEqual(m, ["light_state"])
        self.assertIn("defect_stats", got)


class TestResultDictParity(unittest.TestCase):
    """两个 `_result_dict` 必须给出同一个答案（写两遍是为了互相当尺子）。"""

    def test_全部快照的每条evidence逐一比对(self):
        from eval.run_eval import _result_dict as legacy
        root = ROOT / "eval" / "replays"
        if not root.is_dir():
            self.skipTest("没有 eval/replays 快照：先跑一次 run_eval")
        n = 0
        bad = []
        for p in sorted(root.glob("*/*.json")):
            snap = json.loads(p.read_text(encoding="utf-8"))
            for e in (snap.get("state") or {}).get("evidence") or []:
                if not isinstance(e, dict):
                    continue
                n += 1
                raw = e.get("result")
                if ev.result_dict(raw) != legacy(raw):
                    bad.append(f"{p.parent.name}/{snap.get('id')}:{str(raw)[:40]}")
        self.assertGreater(n, 1000, "快照里 evidence 太少，这条比对没有意义")
        self.assertEqual(bad, [], f"{len(bad)} 条还原结果不一致")


class TestReplayEquivalence(unittest.TestCase):
    """判据输入换了词表，判定不许变。"""

    def test_快照重判零分歧(self):
        from eval.run_eval import judge
        root = ROOT / "eval" / "replays"
        if not root.is_dir():
            self.skipTest("没有 eval/replays 快照：先跑一次 run_eval")
        files = sorted(root.glob("*/*.json"))
        if not files:
            self.skipTest("快照目录为空")
        diffs, errors = [], []
        for p in files:
            try:
                snap = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"{p.name}:{type(exc).__name__}")
                continue
            r = judge(snap.get("traj") or {}, snap.get("state") or {})
            if r.get("axes_legacy_diff"):
                diffs.append(f"{p.parent.name}/{snap.get('id')}")
        self.assertEqual(errors, [], f"坏快照 {len(errors)} 个")
        self.assertEqual(diffs, [], f"证据种类与旧工具口径分歧 {len(diffs)} 条")

    def test_27条按声明口径重判也不变(self):
        """回放的期望是从旧词表反推的；这里把用例自己声明的期望灌进去再判一遍。"""
        from eval.run_eval import judge
        root = ROOT / "eval" / "replays"
        cur = {c["id"]: c for c in TRAJECTORIES}
        files = sorted(root.glob("20261204_2323/*.json")) if root.is_dir() else []
        if not files:
            self.skipTest("没有 2026-12-04 那批 27 条快照")
        bad = []
        for p in files:
            snap = json.loads(p.read_text(encoding="utf-8"))
            traj = dict(snap.get("traj") or {})
            old = judge(traj, snap.get("state") or {})
            traj["expect_evidence"] = cur[snap["id"]]["expect_evidence"]
            new = judge(traj, snap.get("state") or {})
            if (old.get("verdict"), old.get("semantic_ok")) != (
                    new.get("verdict"), new.get("semantic_ok")):
                bad.append(snap.get("id"))
        self.assertEqual(bad, [], f"声明口径与反推口径判定不同：{bad}")


if __name__ == "__main__":
    unittest.main()
