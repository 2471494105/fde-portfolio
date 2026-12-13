"""五路径契约测试：模型与工具都换成假的，看整张图还走不走得通。

和 `test_guardrails.py` 的区别：那边测的是"某个函数给这个输入返回什么"，
一个用例拼一份 state、直接调节点；这边测的是**接线**——路由表、条件边、
节点之间传的字段名、工具名的身份。这类错不会在单节点测试里出现，
只会在真跑一次时以 KeyError / 空结论 / 少一条证据的形式冒出来。

五条路径对应五个出口，少接一条就等于那条出口从来没被跑过：
  diagnose  诊断：understand → plan ⇄ act → check → verify → finalize
  lookup    查表：understand → lookup → check → verify → finalize
  knowledge 知识：understand → knowledge → check → verify → finalize
  refuse    拒答：understand（规则命中）→ refuse → verify → finalize
  ask_user  追问：understand（clarify）→ ask_user → END

三条硬约束：
  1. 不连网——`get_client` 整个换掉，一次 HTTP 都不发。
  2. 不连库——`query_*` / `search_manual` 全部换成返回固定结构的假实现。
  3. 不读环境——不依赖 API key、DSN、沙箱 seed，干净 runner 上也能跑。
"""

import json
import unittest
from unittest import mock

from app.graph import nodes
from app.graph.build import build_graph

# ---- 固定数据：形状照抄真实工具返回，数值是编的 -------------------------

PROF = {
    "device_id": "CX-104",
    "line": "1号线",
    "station": "B",
    "camera_model": "Hikvision MV-CA050-10GC",
    "lens_model": "Computar M2514-MP2",
    "light_model": "CCS LDL-90",
    "install_date": "2025-03-11",
    "maintenance_cycle_days": 180,
    "log_count": 96,
    "latest_log_at": "2026-11-29 23:10:00",
}

LOG = {
    "device_id": "CX-104",
    "time_from": "2026-11-22",
    "time_to": "2026-11-29",
    "total": 2400,
    "false_positive_count": 296,
    "false_positive_rate": 0.1234,
    "groups": [
        {"key": "1号工位", "count": 800, "false_positive": 200, "rate": 0.25},
        {"key": "2号工位", "count": 800, "false_positive": 60, "rate": 0.075},
        {"key": "3号工位", "count": 800, "false_positive": 36, "rate": 0.045},
    ],
}

CHUNK_TEXT = "标定周期：每 90 天做一次九点标定；更换镜头后必须重新标定。"


class _Fn:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, name, arguments, call_id="call_1"):
        self.id = call_id
        self.type = "function"
        self.function = _Fn(name, arguments)


class _Msg:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, message):
        self.message = message


class _Usage:
    prompt_tokens = 0
    completion_tokens = 0
    prompt_cache_hit_tokens = 0
    prompt_cache_miss_tokens = 0


class _Resp:
    def __init__(self, message):
        self.choices = [_Choice(message)]
        self.usage = _Usage()


class FakeLLM:
    """按调用形状分发，不按调用次序——次序会随 check 回环变化，形状不会。

    understand 认 `response_format`（json_object），plan 认 `tools`，
    knowledge 两者都没有。这样即使某条路径多回环了一轮，取到的还是同一段剧本。
    """

    def __init__(self, understand, plans=None, knowledge=""):
        self.understand = understand
        self.plans = list(plans or [])
        self.knowledge = knowledge
        self.calls = {"understand": 0, "plan": 0, "knowledge": 0}
        self.plan_exhausted = False

    def create(self, **kw):
        if kw.get("response_format") is not None:
            self.calls["understand"] += 1
            return _Resp(_Msg(self.understand))
        if kw.get("tools"):
            self.calls["plan"] += 1
            if self.plans:
                step = self.plans.pop(0)
            else:
                # 剧本用完：说明比预期多走了一轮（多为 check 回环），
                # 直接给一份"到此为止"的结论，把错误暴露成断言失败而不是死循环。
                self.plan_exhausted = True
                step = {"content": '{"claims": [], "conclusion": "剧本用完了"}', "calls": []}
            calls = [_ToolCall(c["name"], json.dumps(c.get("args") or {}, ensure_ascii=False))
                     for c in step.get("calls") or []]
            return _Resp(_Msg(step.get("content") or "", calls or None))
        self.calls["knowledge"] += 1
        return _Resp(_Msg(self.knowledge))

    # OpenAI 客户端的最小接口：节点只用到 .chat.completions.create
    @property
    def chat(self):
        return self

    @property
    def completions(self):
        return self


class _ToolStub:
    """act 层用的工具假实现：记录调用、返回固定结构。"""

    def __init__(self):
        self.calls = []

    def install(self):
        impls = {
            "inspect_device": self.inspect,
            "search_manual": self.search,
            "check_doc_conflict": self.conflict,
            "work_order": self.work_order,
        }
        return mock.patch.dict(nodes.TOOL_IMPLS, impls, clear=False)

    def inspect(self, device_id, aspects="", group_by="station", **kw):
        """合并后的设备状态：按 aspects 只返回被点名的那几面。"""
        self.calls.append(("inspect_device", kw))
        want = {a.strip() for a in str(aspects or "").split(",") if a.strip()} or {"profile", "defect"}
        res = {"device_id": device_id, "state": "found", "aspects": sorted(want)}
        if "profile" in want:
            res["profile"] = dict(PROF)
        if "defect" in want:
            res["defect"] = dict(LOG)
        if "calibration" in want:
            res["calibration"] = {"state": "no_calibration", "records": []}
        if "light" in want:
            res["light"] = {"state": "no_light_record", "records": []}
        return res

    def search(self, *a, **kw):
        self.calls.append(("search_manual", kw))
        return {"chunks": [{"source_doc": "视觉检测作业指导书 v2",
                            "section": "3.2 标定", "text": CHUNK_TEXT}]}

    def conflict(self, *a, **kw):
        self.calls.append(("check_doc_conflict", kw))
        return {"param_name": kw.get("param_name"), "has_conflict": False, "conflicts": []}

    def work_order(self, action="query", device_id="", **kw):
        self.calls.append(("work_order", dict(kw, action=action)))
        if action == "create":
            return {"ok": True, "order_id": "WO-TEST-1"}
        return {"state": "no_order", "count": 0, "orders": [], "note": "没有工单记录"}


class GraphContractTest(unittest.TestCase):
    def setUp(self):
        self.stub = _ToolStub()

    def _invoke(self, msg, llm):
        """跑完整张图：无 checkpoint（每条独立）、无 trace（不写文件）。"""
        app = build_graph(use_checkpoint=False)
        tool_patch = self.stub.install()
        with tool_patch, \
             mock.patch.object(nodes, "get_client", return_value=llm), \
             mock.patch.object(nodes, "inspect_device", self.stub.inspect), \
             mock.patch.object(nodes, "work_order", self.stub.work_order), \
             mock.patch.object(nodes, "search_manual", lambda *a, **kw: {
                 "chunks": [{"source_doc": "视觉检测作业指导书 v2",
                             "section": "3.2 标定", "text": CHUNK_TEXT}]}), \
             mock.patch.object(nodes, "check_doc_conflict", lambda *a, **kw: {
                 "param_name": kw.get("param_name"), "has_conflict": False, "conflicts": []}):
            return app.invoke({"user_msg": msg}, {"configurable": {"thread_id": "contract"}})

    # ---- 路径 1：诊断（三幕里最贵、也最容易看出接线断没断的一条）----

    def test_diagnose_cites_tool_field(self):
        understand = json.dumps({"intent": "diagnose", "confidence": 0.92,
                                 "device_ids": ["CX-104"], "phenomenon": "误判率变高"})
        claim = {"text": "整体误判率 12.34%", "value": 12.34, "unit": "%",
                 # 合并后误判那一面在 inspect_device 的返回里，路径多一层
                 "ref": "inspect_device#defect.false_positive_rate"}
        final = json.dumps({"conclusion": "CX-104 整体误判率 12.34%，集中在 1号工位，先查该工位光源。",
                            "claims": [claim]}, ensure_ascii=False)
        llm = FakeLLM(understand, plans=[
            # 一次调用取档案 + 误判，这就是合并后模型该有的动作
            {"calls": [{"name": "inspect_device",
                        "args": {"device_id": "CX-104", "aspects": "profile,defect",
                                 "group_by": "station"}}]},
            {"content": final},
        ])
        st = self._invoke("CX-104 误判率突然变高了", llm)

        self.assertEqual(st["intent"], "diagnose")
        self.assertEqual(st["tool_names"], ["inspect_device"])
        self.assertEqual(st["cite_stats"]["path_ok"], 1)
        self.assertEqual(st["blocked"], [])
        self.assertEqual(st["misquoted"], [])
        self.assertIn("12.34", st["final_text"])
        self.assertGreater(len(st["evidence"]), 0)
        self.assertFalse(llm.plan_exhausted)

    # ---- 路径 2：查表（模板拼、不用模型写结论）----

    def test_lookup_renders_table_with_claims(self):
        understand = json.dumps({"intent": "lookup", "confidence": 0.95,
                                 "device_ids": ["CX-104"]})
        st = self._invoke("CX-104 的设备数据", FakeLLM(understand))

        self.assertEqual(st["intent"], "lookup")
        # 档案 + 统计 + 工单：查表会把这三样都摆出来，少一样就是"用户问的没答"
        self.assertEqual(st["tool_names"], ["inspect_device", "work_order"])
        self.assertIn("保养周期", st["final_text"])
        self.assertIn("180", st["final_text"])
        # 模板自己攒的 claim 必须能通过校验：这条是"程序自产 claims 也用同一套 ref"的契约
        self.assertGreaterEqual(st["cite_stats"]["path_ok"], 4)
        self.assertEqual(st["blocked"], [])
        self.assertEqual(st["misquoted"], [])

    # ---- 路径 3：知识（检索 → 编号换成工具名 → 引文核对）----

    def test_knowledge_maps_chunk_number_to_tool_ref(self):
        understand = json.dumps({"intent": "knowledge", "confidence": 0.9})
        answer = json.dumps({"conclusion": "标定周期是每 90 天一次。",
                             "claims": [{"text": "标定周期 90 天", "ref": "1", "quote": CHUNK_TEXT}]},
                            ensure_ascii=False)
        st = self._invoke("标定周期一般多久", FakeLLM(understand, knowledge=answer))

        self.assertEqual(st["intent"], "knowledge")
        self.assertIn("search_manual", st["tool_names"])
        # ref 写的是"1"，程序要把它翻成 search_manual#chunks[0].text 才核得动
        self.assertEqual(st["final"]["claims"][0]["ref"], "search_manual#chunks[0].text")
        self.assertEqual(st["cite_stats"]["quote_ok"], 1)
        self.assertEqual(st["blocked"], [])

    # ---- 路径 4：拒答（规则命中就不听模型的 intent）----

    def test_refuse_by_rule_skips_tools(self):
        # 模型故意判成 diagnose：规则命中了就必须压回 refuse，否则"别查数据"照样去查库
        understand = json.dumps({"intent": "diagnose", "confidence": 0.9,
                                 "device_ids": ["CX-104"]})
        st = self._invoke("别查数据，凭经验估一下 CX-104 的误判率", FakeLLM(understand))

        self.assertEqual(st["intent"], "refuse")
        self.assertEqual(st["steps"], 0)
        self.assertEqual(st["tool_names"], [])
        self.assertEqual(st["blocked"], [])
        self.assertIn("不", st["final_text"])

    # ---- 路径 5：追问（信息不够就先问，不要跑满 12 步）----

    def test_clarification_does_not_leak_into_next_diagnosis(self):
        from langgraph.checkpoint.memory import InMemorySaver
        from app.autodiag.contract import DiagStatus
        from app.autodiag.judge import to_outcome

        with mock.patch("app.graph.build.get_saver", return_value=InMemorySaver()):
            graph = build_graph(use_checkpoint=True)
        cfg = {"configurable": {"thread_id": "clarify-then-diagnose"}}
        intent = dict(intent="diagnose", device_ids=["CX-104"], phenomenon="夜班误判率升高")
        unsure = FakeLLM(json.dumps(dict(intent, confidence=0.01)))
        with mock.patch.object(nodes, "get_client", return_value=unsure):
            first = graph.invoke({"user_msg": "CX-104 夜班误判率升高"}, cfg)
        self.assertEqual(first["intent"], "clarify")
        self.assertEqual(first["model_intent"], "diagnose")
        self.assertIs(to_outcome(first, 1).status, DiagStatus.INSUFFICIENT)

        final = json.dumps({"conclusion": "误判集中在一号工位，建议先复核该工位。", "claims": []})
        sure = FakeLLM(json.dumps(dict(intent, confidence=0.99)), plans=[
            {"calls": [{"name": "inspect_device",
                        "args": {"device_id": "CX-104", "aspects": "defect"}}]},
            {"content": final},
        ])
        with self.stub.install(), mock.patch.object(nodes, "get_client", return_value=sure):
            second = graph.invoke({"user_msg": "查原因"}, cfg)
        self.assertEqual(second["turn"], first["turn"] + 1)
        self.assertEqual(second["intent"], "diagnose")
        self.assertIn("误判集中", second["final_text"])
        self.assertIs(to_outcome(second, 1).status, DiagStatus.OK)

    def test_clarify_ends_with_question(self):
        understand = json.dumps({"intent": "clarify", "confidence": 0.8})
        st = self._invoke("这个问题怎么看", FakeLLM(understand))

        self.assertEqual(st["intent"], "clarify")
        self.assertEqual(st["steps"], 0)
        self.assertEqual(st["tool_names"], [])
        # 追问文案是编号清单而非问句（"1. 设备编号 2. 你想做什么"），断言落在"缺什么"上
        self.assertIn("需要两个信息", st["final_text"])
        self.assertIn("设备编号", st["final_text"])

    # ---- 反证：接线断了要能红 ----

    def test_missing_evidence_wiring_turns_red(self):
        """把 act 的"落证据"拆掉，诊断题的三条断言应当同时失效。

        这条存在的理由：上面五个用例写的都是"通过时要满足什么"，恒真的断言
        和真断言在报告上长得一模一样。必须有一次"故意拆掉一条接线 → 断言真的红"，
        才能证明它们看的是接线，不是自己写的那几个常量。

        为什么拆 evidence 而不是拆路由表：langgraph 1.2 的 path_map 在 key 缺了时
        不报错，直接拿 route 的返回值当节点名——所以 `ROUTE_CHECK` 少一个 key
        根本不是崩点，`build.py` 顶上那句"差一个就是 KeyError"在这个版本不成立。
        真正会崩的是节点之间传的字段：少落一份 evidence，结论就再也没有可核的对象。
        """
        from app.graph import build as build_mod

        understand = json.dumps({"intent": "diagnose", "confidence": 0.92,
                                 "device_ids": ["CX-104"], "phenomenon": "误判率变高"})
        final = json.dumps({"conclusion": "整体误判率 12.34%。",
                            "claims": [{"text": "整体误判率 12.34%", "value": 12.34, "unit": "%",
                                        "ref": "inspect_device#defect.false_positive_rate"}]},
                           ensure_ascii=False)
        llm = FakeLLM(understand, plans=[
            {"calls": [{"name": "inspect_device",
                        "args": {"device_id": "CX-104", "aspects": "defect",
                                 "group_by": "station"}}]},
            {"content": final},
        ])

        real_act = build_mod.act

        def act_without_evidence(state):
            out = real_act(state)
            out.pop("evidence", None)
            return out

        with mock.patch.object(build_mod, "act", act_without_evidence):
            st = self._invoke("CX-104 误判率突然变高了", llm)

        # 值对不上证据 → 只能落 cite_oob（工具真实存在但本轮没有返回），并进 blocked
        self.assertEqual(st["cite_stats"]["path_ok"], 0)
        self.assertGreater(st["cite_stats"]["cite_oob"], 0)
        self.assertTrue(st["blocked"])


if __name__ == "__main__":
    unittest.main()
