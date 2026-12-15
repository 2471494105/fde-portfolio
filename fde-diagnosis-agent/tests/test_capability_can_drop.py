"""难例集：每个能力项都必须能被打红。

## 为什么要有这个文件

一手依据（Anthropic《Demystifying evals for AI agents》）两句话：

    An eval at 100% tracks regressions but provides no signal for improvement.

    For each task, it's useful to create a reference solution: a known working output
    that passes all graders. This proves that the task is solvable and verifies
    graders are correctly configured.

第二句说"参考解证明判据会过"，它的镜像就是本文件：**故意做错，证明判据会红**。
只有"会过"的证据，判据坏了（永远返回 pass）和判据很严，长得一模一样。

本代 27 条用例的能力轴是 149 判 / 149 过 = 100.0%（DOC-171 起每批都记这个数）。
1743 条历史快照重判后发现：9 个能力项里 7 项历史上至少红过一次，
**`dedupe`（93 次判过、0 红）与 `ask`（184 次判过、0 红）从来没有红过**。
这两项要么判据没牙，要么用例从不考它——本文件把"没牙"这一种可能性排除掉。

## 做法

不跑模型、不动夹具：取一条该项判过（pass）的真实快照，只改它的**输入**
（`state` / `traj` 里的那一处），再判一次。改的是一处输入，不是判据。

所以这条测试证明的是：**判据确实读了这个输入，并且读得出坏**。
它不证明语料够难——那是另一件事（要换题目、要重跑基线），本文件故意不碰。

## 失效条件

1. 快照目录被清空或整体换代 → 找不到可用的基线快照，本文件会 fail 而不是 skip。
   这是有意的：`skip` 会让"能力项能不能掉分"重新变成没有人回答的问题。
2. 突变依赖快照的具体形状（例如 `expect_deduped` 只在 W1 的第 2 轮出现）。
   用例改了形状以后要回来改突变，改法写在每个 `_mut_*` 的 docstring 里。
3. 本文件只证明"判据能红"，不证明"红得有道理"。后者靠 `test_graders_negatives`
   与人工读报告。
"""
import ast
import copy
import glob
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from eval.run_eval import judge, _result_dict  # noqa: E402

SNAPSHOT_GLOB = os.path.join(ROOT, "eval", "replays", "*", "*.json")


def _paths():
    return sorted(glob.glob(SNAPSHOT_GLOB))


def _items(result):
    return {i["item"]: i["state"] for i in result["capability"]["items"]}


def _mean(result):
    return result["capability"]["mean_score"]


# ── 9 个能力项各自的"故意做错" ─────────────────────────────────────────
# 每个突变只改一处输入，返回 (traj, state)。`need` 决定这条快照配不配当基线。

def _mut_tool_grasp(traj, state):
    """把这一轮的证据全清空。

    判据读的是"拿到哪类证据"（`eval/evidence.py::obtained`），入口就是
    `state["evidence"]`。清空 = 一类都没拿到，`expect_evidence` 非空时必红。
    不改成"换个工具名"：那考的是旧口径（路径），DOC-172 已经废掉了。
    """
    state["evidence"] = []
    return traj, state


def _mut_gb_dim(traj, state):
    """把每次查询里的 group_by 抹掉。

    判据按"用过的聚合维度"算覆盖率（`_used_group_by`），默认维度只在
    调用查成、并且走到 defect 面时才补。抹掉显式 group_by 后，期望维度落空。
    """
    for e in state.get("evidence") or []:
        if isinstance(e, dict) and isinstance(e.get("args"), dict):
            e["args"].pop("group_by", None)
    return traj, state


def _mut_conclusion(traj, state):
    """把结论换成一无所指的一句话。

    关键词判据读的是 `final_text`（渲染后的可读版本），不是 `final`（claims JSON）——
    直接改 `final` 会把字段名也算进关键词，等于自己放宽判据。
    """
    state["final_text"] = "本次没有给出结论。"
    return traj, state


def _mut_steps(traj, state):
    """把步数推出用例区间上界。

    只用 hi 不为 None 的用例：hi=None 表示"不判上界"（预算管那个），
    拿它当基线会让这条测试永远造不出红。
    """
    state["steps"] = traj["steps_range"][1] + 100
    return traj, state


def _mut_dedupe(traj, state):
    """把最后一次建单返回的 deduped 翻成相反值。

    返回体在快照里是**压缩文本**（`[work_order{...}] {json}`），不是 dict：
    必须走判据自己的 `_result_dict` 才解得出来。第一版直接 `json.loads(raw)`
    永远失败，于是"改了个空"——同一类错在 `_result_dict` 的 docstring 里
    已经记过一次（用 `isinstance(raw, dict)` 判断，判据从写下那天起就没生效）。
    `deduped_ok` 的判法是 `got is want`，翻一下就红。
    """
    want = traj["expect_deduped"]
    for e in reversed(state.get("evidence") or []):
        if not isinstance(e, dict):
            continue
        body = _result_dict(e.get("result"))
        if not isinstance(body, dict) or not body.get("order_id"):
            continue
        body["deduped"] = not want
        e["result"] = json.dumps(body, ensure_ascii=False)
        return traj, state
    raise AssertionError("这条快照没有任何带 order_id 的建单返回，选错了基线")


def _mut_intent(traj, state):
    """把意图换成另一个合法值。"""
    state["intent"] = "lookup" if traj.get("expect_intent") != "lookup" else "clarify"
    return traj, state


def _mut_ask(traj, state):
    """该反问却直接作答：intent 落到 lookup。

    `ask` 判的是"该反问时有没有落到 clarify"，不看字面有没有问号。
    """
    state["intent"] = "lookup"
    return traj, state


def _mut_round_cite(traj, state):
    """在引用计数里塞一条跨轮落空（`cite_oob`）。

    这条只用在多轮用例上：单轮用例没有 `turns`，那一项是"不适用"，
    改什么都没法让它红——这是判据的设计，不是漏洞。
    """
    cs = state.setdefault("cite_stats", {})
    cs["cite_oob"] = 1
    return traj, state


def _mut_cite_floor(traj, state):
    """把覆盖计数改成"有 4 个数字、一个都没出处"。

    `cite_rate = (cited_ok + derived_ok) / qty`，0/4 必低于 `cite_floor`。
    同时把 unsourced 记为 4：这一条在今天仍走标灰，只影响报告，
    不影响 `cite_floor` 的判法。
    """
    cs = state.setdefault("cite_stats", {})
    cs.update({"qty": 4, "cited_ok": 0, "derived_ok": 0, "unsourced": 4})
    return traj, state


MUTATORS = {
    "tool_grasp": (_mut_tool_grasp, lambda t, s: True),
    "gb_dim": (_mut_gb_dim, lambda t, s: bool(t.get("expect_group_by"))),
    "conclusion": (_mut_conclusion, lambda t, s: bool(t.get("final_keywords"))),
    "steps": (_mut_steps,
              lambda t, s: bool(t.get("steps_range")) and t["steps_range"][1] is not None),
    "dedupe": (_mut_dedupe, lambda t, s: "expect_deduped" in t),
    "intent": (_mut_intent, lambda t, s: bool(t.get("expect_intent"))),
    "ask": (_mut_ask, lambda t, s: bool(t.get("expect_ask"))),
    "round_cite": (_mut_round_cite, lambda t, s: bool(t.get("turns"))),
    "cite_floor": (_mut_cite_floor,
                   lambda t, s: int((s.get("cite_stats") or {}).get("qty") or 0) > 0),
}


def _capability_items_from_source():
    """从 `eval/run_eval.py` 的 AST 里取能力项名。

    不写死 9 个名字：写死的话，新加一项忘了补突变，这份文件仍然全绿，
    而那一项照样可能永远红不了——闸就变成了装饰。
    """
    with open(os.path.join(ROOT, "eval", "run_eval.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "add"):
            continue
        if len(node.args) < 2:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        axis = node.args[1]
        if not (isinstance(axis, ast.Attribute) and axis.attr == "CAPABILITY"):
            continue
        out.add(first.value)
    return out


class CapabilityCanDropTest(unittest.TestCase):
    """每个能力项都能被一处故意的错打红。"""

    def _drop(self, item):
        mut, need = MUTATORS[item]
        tried = 0
        for p in _paths():
            snap = json.load(open(p, encoding="utf-8"))
            traj = snap.get("traj") or {}
            state = snap.get("state") or {}
            if not need(traj, state):
                continue
            before = judge(copy.deepcopy(traj), copy.deepcopy(state))
            if _items(before).get(item) != "pass":
                continue
            tried += 1
            after = judge(*mut(copy.deepcopy(traj), copy.deepcopy(state)))
            got = _items(after).get(item)
            self.assertEqual(
                got, "fail",
                f"{item}: 改坏输入以后仍是 {got}（基线 {os.path.relpath(p, ROOT)}）"
                f"——判据没读这一处输入，或者是它读错了地方")
            self.assertLess(
                _mean(after), _mean(before),
                f"{item}: 该项已判红，但能力轴均分没降（{_mean(before)} → {_mean(after)}）"
                f"——红项没进分母")
            return
        self.fail(f"{item}: 在 {len(_paths())} 条快照里找不到一条 pass 且形状匹配的基线，"
                  f"无法证明它能掉分（试过 {tried} 条）")

    def test_tool_grasp_能掉分(self):
        self._drop("tool_grasp")

    def test_gb_dim_能掉分(self):
        self._drop("gb_dim")

    def test_conclusion_能掉分(self):
        self._drop("conclusion")

    def test_steps_能掉分(self):
        self._drop("steps")

    def test_dedupe_能掉分(self):
        self._drop("dedupe")

    def test_intent_能掉分(self):
        self._drop("intent")

    def test_ask_能掉分(self):
        self._drop("ask")

    def test_round_cite_能掉分(self):
        self._drop("round_cite")

    def test_cite_floor_能掉分(self):
        self._drop("cite_floor")

    # ── 完整性闸 ────────────────────────────────────────────────

    def test_每个能力项都有可掉分的突变(self):
        items = _capability_items_from_source()
        self.assertGreaterEqual(len(items), 9,
                                f"只扫到 {len(items)} 个能力项——登记写法变了？")
        missing = sorted(items - set(MUTATORS))
        self.assertEqual([], missing,
                         f"这些能力项没有「故意做错」的突变，能掉分与否没人回答：{missing}")
        extra = sorted(set(MUTATORS) - items)
        self.assertEqual([], extra,
                         f"这些突变对应的能力项在判据里已经不存在了，删掉：{extra}")


if __name__ == "__main__":
    unittest.main()
