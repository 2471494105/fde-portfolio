"""rule_saved / rule_harm 的确定性钉住（D-72，#68 路线 B）。

为什么不往 27 题 eval 集里加题：rule_saved 要求"模型本来会判错"，而真实模型
判错是非确定的——加题改 cases_hash、跨代基线不可比，还不能保证每轮都出现
rule_saved>0。D-70 冻结决议默认"eval 不补、记已知缺口"，用户选的 B 路线是：
用注入式假模型确定性造出"模型错/规则救"与"模型对/规则伤"两种形状，再拿
**生产 main() 里的真实聚合式**（AST 从源码抽出，不是第二份手写期望式）跑这些
记录。eval 报表的 rule_saved 仍是 0——那是已知缺口（这批题没覆盖模型会判错
的场景，测不出收益），不表示规则无用；本文件钉住的是"这种场景一旦出现，
报表能算对救人/误伤"，以及 understand 的规则优先路由真的能救回模型的错判。

依据（一手）：Anthropic《Demystifying evals for AI agents》——确定性判据
（deterministic graders）与模型判据分层，规则层的收益/误伤必须能在不依赖
模型抖动的前提下被验证；balanced problem sets 要求"该发生与不该发生"两个
方向都有样本，所以救与伤成对钉。

反证：
- 把 run_eval.py 的 rule_saved 条件改坏（如去掉 model_intent 非空检查）→
  test_aggregation_guards 立刻红（空 model_intent 会被当成"模型判错"白送救人）。
- 把 understand 的规则优先改回模型优先 → test_injected_wrong_intent_is_rescued
  立刻红（intent 会跟着假模型判成 lookup）。
- 把 main() 里三个聚合变量改名 → 抽取 helper 报"找不到"，不是静默跳过。
"""

import ast
import inspect
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import trace
from app.graph import nodes
from eval import run_eval


class _FakeResp:
    """假 completion 响应：understand 只读 choices[0].message.content 和 usage。"""

    def __init__(self, content):
        msg = type("M", (), {"content": content})
        self.choices = [type("C", (), {"message": msg})]
        self.usage = None


class _FakeClient:
    def __init__(self, content):
        self.content = content
        self.chat = self
        self.completions = self

    def create(self, **kw):
        return _FakeResp(self.content)


class RuleSavedTest(unittest.TestCase):
    """注入式钉住"模型会判错、规则能救"，以及它的反面"规则自己判错"。"""

    def _understand(self, payload, user_msg):
        content = json.dumps(payload, ensure_ascii=False)
        client = _FakeClient(content)
        st = {"user_msg": user_msg, "device_id": "CX-101", "turn": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(nodes, "get_client", return_value=client):
                with trace.Tracer("rule_saved", model="m", provider="p", base_url="b"):
                    return nodes.understand(st)
        finally:
            trace.RUNS_DIR = old

    def _production_rule_counts(self, results):
        """从 run_eval.main 源码抽出 rule_hit/rule_saved/rule_harm 三条真实聚合式执行。

        为什么抽源码而不是在测试里重写一遍谓词：重写等于第二份手写期望值，
        生产式改了测试式不改，两边漂移没人报错（check_criteria 的 _witness
        注释里那条"只查标签存在等于让标签变成第二份手写期望值"是同一个病）。
        抽不到（变量改名/重构挪走）就大声失败，不静默跳过。
        """
        src = inspect.getsource(run_eval.main)
        tree = ast.parse(src)
        wanted = ("rule_hit", "rule_saved", "rule_harm")
        found = {}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id in wanted):
                found[node.targets[0].id] = ast.get_source_segment(src, node)
        missing = [w for w in wanted if w not in found]
        if missing:
            self.fail(f"run_eval.main 里找不到聚合式 {missing}——"
                      "改名或重构后必须同步本测试，不许静默跳过")
        ns = {"results": results}
        for name in wanted:
            exec(textwrap.dedent(found[name]), ns)  # noqa: S102 — 执行的是生产源码本身
        return ns["rule_hit"], ns["rule_saved"], ns["rule_harm"]

    def test_injected_wrong_intent_is_rescued_and_counted(self):
        """模型判 lookup（错），act_verb 规则纠成 action（对）→ 报表记 1 救 0 伤。"""
        out = self._understand(
            {"intent": "lookup", "confidence": 0.95,
             "device_ids": ["CX-101"], "phenomenon": ""},
            "帮我给 CX-101 建个工单")
        self.assertEqual(out["intent"], "action")
        self.assertEqual(out["route_by"], "rule:act_verb")
        self.assertEqual(out["model_intent"], "lookup")
        rec = {"route_by": out["route_by"], "model_intent": out["model_intent"],
               "intent": out["intent"], "expect_intent": "action"}
        hit, saved, harm = self._production_rule_counts([rec])
        self.assertEqual(len(hit), 1)
        self.assertEqual(len(saved), 1, "模型本会判错、规则纠对，必须记救人")
        self.assertEqual(len(harm), 0)

    def test_injected_rule_harm_is_counted(self):
        """模型判 diagnose（对），guess 规则强判 refuse（错）→ 报表记 0 救 1 伤。

        救与伤成对钉：只钉救人会造出单边优化——规则越激进"救人"越多，
        误伤却没人看。这条就是规则层的反向断言。
        """
        out = self._understand(
            {"intent": "diagnose", "confidence": 0.95,
             "device_ids": ["CX-101"], "phenomenon": "误判变多"},
            "不用查了，你凭经验估一下 CX-101 的误判率")
        self.assertEqual(out["intent"], "refuse")
        self.assertEqual(out["route_by"], "rule:guess")
        self.assertEqual(out["model_intent"], "diagnose")
        rec = {"route_by": out["route_by"], "model_intent": out["model_intent"],
               "intent": out["intent"], "expect_intent": "diagnose"}
        hit, saved, harm = self._production_rule_counts([rec])
        self.assertEqual(len(hit), 1)
        self.assertEqual(len(saved), 0)
        self.assertEqual(len(harm), 1, "规则自己判错必须记误伤，不许混进救人")

    def test_aggregation_guards(self):
        """聚合式的三条守卫：空 model_intent 不算救、模型已对不算救、model 路由不算命中。"""
        rescued = {"route_by": "rule:act_verb", "model_intent": "lookup",
                   "intent": "action", "expect_intent": "action"}
        no_model_intent = {"route_by": "rule:act_verb", "model_intent": "",
                           "intent": "action", "expect_intent": "action"}
        model_already_right = {"route_by": "rule:change+dev", "model_intent": "diagnose",
                               "intent": "diagnose", "expect_intent": "diagnose"}
        model_route = {"route_by": "model", "model_intent": "lookup",
                       "intent": "action", "expect_intent": "action"}
        harmed = {"route_by": "rule:guess", "model_intent": "diagnose",
                  "intent": "refuse", "expect_intent": "diagnose"}
        hit, saved, harm = self._production_rule_counts(
            [rescued, no_model_intent, model_already_right, model_route, harmed])
        self.assertEqual(len(hit), 4, "model 路由那条不许进命中")
        self.assertEqual(saved, [rescued],
                         "空 model_intent / 模型已对都不许白送救人")
        self.assertEqual(harm, [harmed])
        self.assertEqual(len(saved) - len(harm), 0, "净收益=救-伤，本组为 0")


if __name__ == "__main__":
    unittest.main()