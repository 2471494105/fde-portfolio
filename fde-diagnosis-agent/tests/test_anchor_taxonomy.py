# -*- coding: utf-8 -*-
"""锚型闸（2026-12-04，DOC-142）：说不清绑的是什么的判据词，不许进题库。

背景：2026-12-04 前，判据里同时混着三种脆度完全不同的东西——
「光衰」这种概念（换个说法仍成立）、「工位」这种结构维度（与具体几号无关）、
「1号工位 / 0.42 / B20261105」这种具体值（数据换代就换人）。
它们写在同一个 `final_keywords` 里，看起来一样，失效方式完全不同：
第三种失效时判据静默判红，而红的是正确答案。

六条规范的头一条：每个判据词必须能说出锚点类型。这条在这里变成机器闸。

闸门是**默认拒绝**：没标 = 红。理由与 D-13 的空期望同源——
"没有标注"和"标注为没问题"在报表上长得一样，而后者需要有人真的想过。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.criterion_literals import CRITERION_LITERALS  # noqa: E402
from eval.fixture_validate import ANCHORS, anchor_problems, load_labels  # noqa: E402
from eval.trajectories import TRAJECTORIES  # noqa: E402


def _labels(anchors):
    return {"labels": {}, "anchors": anchors}


class RealBankAnchorTest(unittest.TestCase):
    GATE = "当前题库每个判据词都有合法锚型；标识锚有登记或语义兜底"

    def test_no_anchor_problem(self):
        p = anchor_problems(TRAJECTORIES, load_labels(), CRITERION_LITERALS)
        self.assertEqual(p, [], "锚型闸有意见：" + "; ".join(p))

    def test_anchors_cover_labels_exactly(self):
        """锚型与标注的键集必须逐用例一致。

        少一个：有判据词没人说过它绑什么（闸会红，但这条更早指出是"漏标"）。
        多一个：标注指向已不存在的词，说明判据改过而锚型没跟着改。
        """
        lab = load_labels()
        anchors = lab.get("anchors") or {}
        for t in TRAJECTORIES:
            cid = t["id"]
            got = set((anchors.get(cid) or {}).keys())
            marked = set((lab.get("labels", {}).get(cid) or {}).keys())
            self.assertEqual(got, marked, f"{cid} 锚型与标注的键集不一致")

    def test_three_kinds_are_all_present(self):
        """三类锚都得在库里用过——某一类一次没用过，说明闸只在一个方向上被验证。"""
        got = {a for m in (load_labels().get("anchors") or {}).values() for a in m.values()}
        self.assertEqual(got, set(ANCHORS))

    def test_every_identity_word_has_a_watcher(self):
        """反向对照：当前题库里每个 identity 词，要么登记了、要么同组有语义锚。"""
        anchors = load_labels().get("anchors") or {}
        for t in TRAJECTORIES:
            m = anchors.get(t["id"]) or {}
            for key in ("final_keywords", "final_required"):
                for g in (t.get(key) or []):
                    grp = g if isinstance(g, list) else [g]
                    for w in grp:
                        if m.get(w) != "identity":
                            continue
                        ok = (w in CRITERION_LITERALS
                              or any(m.get(x) == "semantic" for x in grp if x != w))
                        self.assertTrue(ok, f"{t['id']}:{w} 没有任何看守")


class AnchorGateTest(unittest.TestCase):
    GATE = "闸本身要能报错：只会说全部通过的闸等于没有"

    TRAJ = {"id": "X", "final_keywords": [["光源", "照明"]], "final_required": []}

    def test_missing_anchor_is_red(self):
        """默认拒绝：没标就是红，不是跳过。"""
        p = anchor_problems([self.TRAJ], _labels({"X": {"光源": "semantic"}}), {})
        self.assertTrue(any("没标锚型" in x for x in p), p)

    def test_literal_anchor_is_illegal(self):
        """第四类「字面锚」必须被拒——它正是这一轮要清掉的东西。"""
        p = anchor_problems([self.TRAJ],
                            _labels({"X": {"光源": "literal", "照明": "semantic"}}), {})
        self.assertTrue(any("不合法" in x for x in p), p)

    def test_unwatched_identity_is_red(self):
        p = anchor_problems([self.TRAJ],
                            _labels({"X": {"光源": "identity", "照明": "structural"}}), {})
        self.assertTrue(any("静默失效" in x for x in p), p)

    def test_identity_with_semantic_sibling_passes(self):
        """同组有语义锚 = OR 冗余，标识锚失效时不静默。"""
        p = anchor_problems([self.TRAJ],
                            _labels({"X": {"光源": "identity", "照明": "semantic"}}), {})
        self.assertEqual(p, [], p)

    def test_registered_identity_passes_alone(self):
        traj = {"id": "Y", "final_keywords": ["0.42"], "final_required": []}
        p = anchor_problems([traj], _labels({"Y": {"0.42": "identity"}}),
                            {"0.42": {"where": "data.seed_generate:CX104_CALIBRATIONS"}})
        self.assertEqual(p, [], p)

    def test_required_all_identity_is_red(self):
        """硬闸整组绑值且没登记：数据换代时这条对谁都是红。"""
        traj = {"id": "Z", "final_keywords": [["光源"]],
                "final_required": [["工位", "站位"]]}
        p = anchor_problems([traj], _labels({"Z": {"光源": "semantic",
                                                   "工位": "identity",
                                                   "站位": "identity"}}), {})
        self.assertTrue(any("整组都是未登记的标识锚" in x for x in p), p)

    def test_required_identity_with_registration_passes(self):
        """批号类：单值硬闸，但登记了来源——换代时对账会响，不是静默判死。"""
        traj = {"id": "B", "final_keywords": [["光源"]],
                "final_required": ["B20261105"]}
        p = anchor_problems([traj], _labels({"B": {"光源": "semantic",
                                                   "B20261105": "identity"}}),
                            {"B20261105": {"where": "data.seed_generate:BAD_BATCH"}})
        self.assertEqual(p, [], p)

    def test_shape_anchor_must_be_structural(self):
        raw = r"re:\d+\.\d{2}(mm|毫米)"
        traj = {"id": "S", "final_keywords": [["光源"]], "final_required": [raw]}
        p = anchor_problems([traj], _labels({"S": {"光源": "semantic", raw: "semantic"}}),
                            {raw: {"where": "shape"}})
        self.assertTrue(any("格式锚却标成" in x for x in p), p)


if __name__ == "__main__":
    unittest.main()
