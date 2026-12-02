# -*- coding: utf-8 -*-
"""拓扑闸的自证：喂被改坏的源码，它必须红。

一个只会对真源码说「一致」的闸，和没有是一样的——它从来没被证明过能发现违反。
这里的每个用例都是把某条不变量掰坏一次，断言闸报的是**那一条**，不是碰巧报了个别的。

真源码的通过情况由 `test_real_repo_passes` 覆盖（集成，读仓库里的 build.py / nodes.py
/ io.py / compose.py / claims.py）。它和上面的假源码用例分工不同：
假源码证明「会红」，真源码证明「现在是绿的」。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_graph_topology import check_topology, _graph_sources  # noqa: E402


NODES = '''
def verify(state):
    ev = _visible_evidence(state)
    conflicts = _merge_conflicts(state.get("conflicts"), ev)
    return _current_final(state)

def _visible_evidence(state):
    return [x for x in state.get("evidence") or []]

def _merge_conflicts(a, b):
    return list(a or []) + list(b or [])

def _current_final(state):
    return state.get("final")

def route_after_plan(state):
    stop = state.get("stop")
    if stop == "deadline_exhausted":
        return "verify"
    if stop == "budget_exhausted" and state.get("calls"):
        return "verify"
    if stop == "need_more" and state.get("calls"):
        return "act"
    if int(state.get("plan_retry") or 0) == 0 and state.get("pending"):
        return "plan"
    return "check"

def route_after_check(state):
    if state.get("check_action") != "retry":
        return "verify"
    by = state.get("route_by")
    return by if by in ("knowledge", "lookup") else "plan"

def route_after_understand(state):
    intent = state.get("intent")
    if intent in ("diagnose", "action"):
        return "plan"
    if intent == "lookup":
        return "lookup"
    if intent == "knowledge":
        return "knowledge"
    if intent == "refuse":
        return "refuse"
    return "ask_user"
'''

BUILD = '''
ROUTE_UNDERSTAND = {"plan": "plan", "lookup": "lookup", "knowledge": "knowledge",
                    "refuse": "refuse", "ask_user": "ask_user"}
ROUTE_PLAN = {"act": "act", "check": "check", "plan": "plan", "verify": "verify"}
ROUTE_CHECK = {"plan": "plan", "verify": "verify",
               "knowledge": "knowledge", "lookup": "lookup"}

g.add_edge(START, "intake")
g.add_edge("intake", "understand")
g.add_conditional_edges("understand", route_after_understand, ROUTE_UNDERSTAND)
g.add_conditional_edges("plan", route_after_plan, ROUTE_PLAN)
g.add_conditional_edges("check", route_after_check, ROUTE_CHECK)
g.add_edge("act", "plan")
g.add_edge("lookup", "check")
g.add_edge("knowledge", "check")
g.add_edge("refuse", "verify")
g.add_edge("verify", "finalize")
g.add_edge("finalize", END)
g.add_edge("ask_user", END)
'''

CLAIMS = '''
import re


def verify_final(final, text, ev, **kw):
    return {"final": final}
'''


def sources(nodes=NODES, build=BUILD, claims=CLAIMS):
    return {"build.py": build, "nodes.py": nodes, "claims.py": claims}


class TopologyCheckTest(unittest.TestCase):

    def test_healthy_sources_pass(self):
        broken, unchecked = check_topology(sources())
        self.assertEqual(broken, [])
        self.assertEqual(unchecked, [])

    def test_budget_exit_going_straight_to_finalize_is_caught(self):
        """D-7 的原始形态：预算耗尽直冲 finalize。"""
        broken_source = NODES.replace(
            'if stop == "budget_exhausted" and state.get("calls"):\n        return "verify"',
            'if stop == "budget_exhausted" and state.get("calls"):\n        return "finalize"',
        )
        self.assertNotEqual(broken_source, NODES, "替换没生效，用例本身坏了")
        broken, _ = check_topology(sources(nodes=broken_source))
        joined = "\n".join(broken)
        self.assertIn("不变量1 破", joined)
        self.assertIn("finalize", joined)

    def test_dead_key_in_route_table_is_caught(self):
        """声明里留着一条路由函数永不返回的出口。"""
        build = BUILD.replace(
            'ROUTE_PLAN = {"act": "act", "check": "check", "plan": "plan", "verify": "verify"}',
            'ROUTE_PLAN = {"act": "act", "check": "check", "finalize": "finalize",'
            ' "plan": "plan", "verify": "verify"}',
        )
        self.assertNotEqual(build, BUILD, "替换没生效，用例本身坏了")
        broken, _ = check_topology(sources(build=build))
        joined = "\n".join(broken)
        self.assertIn("死键", joined)
        self.assertIn("finalize", joined)

    def test_direct_edge_into_finalize_is_caught(self):
        """有人图省事加一条 plan → finalize 的直连边。"""
        build = BUILD + '\ng.add_edge("plan", "finalize")\n'
        broken, _ = check_topology(sources(build=build))
        joined = "\n".join(broken)
        self.assertIn("不变量1 破", joined)
        self.assertIn("不变量2 破", joined)

    def test_verify_calling_model_is_caught(self):
        """verify 里加一次模型兜底——这会让「跳过 check 省钱」的论证反过来。"""
        nodes = NODES.replace(
            "def verify(state):\n    ev = _visible_evidence(state)",
            "def verify(state):\n"
            "    if not state.get('final'):\n"
            "        state['final'] = llm.chat(state['messages'])\n"
            "    ev = _visible_evidence(state)",
        )
        self.assertNotEqual(nodes, NODES, "替换没生效，用例本身坏了")
        broken, _ = check_topology(sources(nodes=nodes))
        joined = "\n".join(broken)
        self.assertIn("不变量4 破", joined)
        self.assertIn("llm", joined)

    def test_unresolvable_call_in_closure_is_unchecked_not_pass(self):
        """闭包里有个追不到定义的私有函数：必须是「未查」，不能算绿。"""
        nodes = NODES.replace(
            "    ev = _visible_evidence(state)",
            "    ev = _mystery_helper(state)",
        )
        self.assertNotEqual(nodes, NODES, "替换没生效，用例本身坏了")
        broken, unchecked = check_topology(sources(nodes=nodes))
        self.assertEqual(broken, [])
        self.assertTrue(any("_mystery_helper" in u for u in unchecked))

    def test_missing_closure_root_is_unchecked(self):
        """verify 不再调 _visible_evidence：说明追踪断了，不能宣称「无模型调用」。"""
        nodes = NODES.replace(
            "    ev = _visible_evidence(state)",
            "    ev = []",
        )
        self.assertNotEqual(nodes, NODES, "替换没生效，用例本身坏了")
        _, unchecked = check_topology(sources(nodes=nodes))
        self.assertTrue(any("没追到" in u for u in unchecked))

    def test_claims_importing_openai_is_caught(self):
        broken, _ = check_topology(sources(claims="import openai\n"))
        self.assertTrue(any("claims.py" in b for b in broken))

    def test_route_returning_undeclared_node_is_caught(self):
        """路由函数返回了一个表里没声明的名字——langgraph 会静默当节点名用。"""
        build = BUILD.replace(
            'ROUTE_PLAN = {"act": "act", "check": "check", "plan": "plan", "verify": "verify"}',
            'ROUTE_PLAN = {"act": "act", "check": "check", "plan": "plan"}',
        )
        self.assertNotEqual(build, BUILD, "替换没生效，用例本身坏了")
        broken, _ = check_topology(sources(build=build))
        joined = "\n".join(broken)
        self.assertIn("不变量3 破", joined)
        self.assertIn("verify", joined)


class RealRepoTest(unittest.TestCase):
    """真仓库必须过。这条不是重复上面——它防的是「闸和代码一起被改歪」。"""

    def test_real_repo_passes(self):
        srcs = _graph_sources()
        self.assertIn("build.py", srcs)
        self.assertIn("nodes.py", srcs)
        broken, unchecked = check_topology(srcs)
        self.assertEqual(broken, [], "真仓库违反拓扑不变量：\n" + "\n".join(broken))
        self.assertEqual(unchecked, [], "拓扑闸有未查项：\n" + "\n".join(unchecked))


if __name__ == "__main__":
    unittest.main()
