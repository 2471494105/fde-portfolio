# -*- coding: utf-8 -*-
"""护栏 A 档三项的单测：归属校验 / 建单入参校验 / 观测隔离。

跑法（在项目根目录）：
    venv\\Scripts\\python.exe tests\\test_guardrails.py

只测护栏自己的判断，不连数据库、不发 HTTP、不调模型：
工具实现被替换成假函数，QMS 的 httpx.post 被替换成记录器。
"""

import inspect as pyinspect
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import trace
from app.graph import build, nodes, policy
from app.graph import state as graph_state
from app.tools import inspect, manual, workorder
from eval import run_eval
from mock_qms import server


def _drop_insert_block(text, table):
    """删掉 `INSERT INTO <table>` 那一条语句，返回 (新文本, 删掉的行数)。

    只做文本层面的整段移除，不解析 SQL。为什么整段删而不是删含 `WO-` 的那一行：
    那条 INSERT 是多行的，只删一行会留下半条语句——合成语料如果自己就是坏的，
    "闸在坏语料上会响"这条结论也就不干净了。这份语料只喂给标识搜索，
    不执行，所以删完不必可执行，但要结构完整。
    """
    out, dropped, inside = [], 0, False
    opener = f"INSERT INTO {table}"
    for line in text.splitlines(keepends=True):
        if not inside and line.strip().startswith(opener):
            inside = True
            dropped += 1
            continue
        if inside:
            dropped += 1
            if line.rstrip().endswith(");"):
                inside = False
            continue
        out.append(line)
    return "".join(out), dropped


# ── 修复②之后的历史用例适配 ─────────────────────────────────────────────
# 8 个工具合成 4 个之后，这份用例里上百处证据仍按旧工具名 + 扁平结构写着。
# 它们测的是校验逻辑（值比对、items 配对、失败码、回环），不是工具层形状，
# 所以在证据入口转一次，比把断言整体重写更能保住"它原来在测什么"。
# 代价是：这里有一层隐式改名，新写的用例必须直接用 inspect_device#profile.x。
_OLD_TOOL = {
    "query_device_profile": ("inspect_device", "profile"),
    "query_defect_log": ("inspect_device", "defect"),
    "query_calibration": ("inspect_device", "calibration"),
    "query_light_usage": ("inspect_device", "light"),
    "query_work_order": ("work_order", None),
    "create_work_order": ("work_order", None),
}
_REF_RE = re.compile(r"^(query_[a-z_]+|create_work_order)(\{[^}]*\})?(#.+)?$")


def _new_tool(tool):
    return _OLD_TOOL.get(tool, (tool, None))[0]


def _new_ref(ref):
    if not isinstance(ref, str):
        return ref
    m = _REF_RE.match(ref)
    if not m or m.group(1) not in _OLD_TOOL:
        return ref
    name, aspect = _OLD_TOOL[m.group(1)]
    sig, tail = m.group(2) or "", m.group(3) or ""
    if aspect and tail.startswith("#"):
        tail = "#" + aspect + "." + tail[1:]
    return name + sig + tail


def _new_doc(doc):
    """把 doc 里 claims 的旧 ref 换成新路径；其它字段一字不动。"""
    from copy import deepcopy
    obj = doc
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except (TypeError, ValueError):
            return doc
    obj = deepcopy(obj)
    for c in obj.get("claims") or []:
        if isinstance(c, dict) and "ref" in c:
            c["ref"] = _new_ref(c["ref"])
    return obj if not isinstance(doc, str) else json.dumps(obj, ensure_ascii=False)


def _new_payload(tool, payload):
    """旧扁平返回（如 {"groups": [...]}）包进对应分面，成为新结构。"""
    name, aspect = _OLD_TOOL.get(tool, (tool, None))
    if not aspect:
        return payload
    is_str = isinstance(payload, str)
    try:
        obj = json.loads(payload) if is_str else payload
    except (TypeError, ValueError):
        return payload
    if isinstance(obj, dict) and aspect not in obj:
        obj = {aspect: obj}
    return json.dumps(obj, ensure_ascii=False) if is_str else obj


def _new_ev(ev):
    """把整条 evidence 列表按新工具名 + 分面包一遍。"""
    out = []
    for e in ev or []:
        e2 = dict(e)
        tool = e.get("tool")
        if tool in _OLD_TOOL:
            e2["tool"] = _new_tool(tool)
            e2["result"] = _new_payload(tool, e.get("result"))
        out.append(e2)
    return out


class OwnershipGuardTest(unittest.TestCase):
    """act 里的归属校验：设备号必须是用户提过的。"""

    def setUp(self):
        self._orig = dict(nodes.TOOL_IMPLS)
        self.calls = []

        def fake_impl(**kw):
            self.calls.append(kw)
            return {"ok": True, "device_id": kw.get("device_id")}

        nodes.TOOL_IMPLS["inspect_device"] = fake_impl

    def tearDown(self):
        nodes.TOOL_IMPLS.clear()
        nodes.TOOL_IMPLS.update(self._orig)

    def _run(self, device_ids, want):
        state = {
            "messages": [{
                "role": "assistant",
                "tool_calls": [{
                    "id": "c1",
                    "function": {
                        "name": "inspect_device",
                        "arguments": json.dumps({"device_id": want}),
                    },
                }],
            }],
            "device_ids": device_ids,
            "device_id": device_ids[0] if device_ids else "",
            "turn": 1,
        }
        out = nodes.act(state)
        # tool content 现在是 "[证据 N] {json}"，不能直接 json.loads。
        # 走 _load_obj —— 那是生产路径上唯一解析证据的地方，测试跟着走同一条路，
        # 才不会出现"测试解析方式比生产宽松"的假绿。
        res = nodes._load_obj({"result": out["messages"][0]["content"]})
        return res, out

    def test_foreign_device_is_blocked_before_call(self):
        res, out = self._run(["CX-101"], "CX-102")
        self.assertIn("error", res)
        self.assertEqual(self.calls, [], "越权设备号绝不能真的落到工具上")
        self.assertEqual(res.get("owned_devices"), ["CX-101"])
        # 工具名仍要记账，否则轨迹里会看不出模型尝试过
        self.assertEqual(out["tool_names"], ["inspect_device"])

    def test_owned_device_passes_and_case_insensitive(self):
        res, _ = self._run(["CX-101"], "cx-101")
        self.assertNotIn("error", res)
        self.assertEqual(len(self.calls), 1)

    def test_no_owned_device_blocks_self_invented_id(self):
        res, _ = self._run([], "CX-101")
        self.assertIn("error", res)
        self.assertEqual(self.calls, [])

    def test_empty_device_id_is_allowed(self):
        # 全厂查询（query_work_order 不带 device_id）是合法用法，不该被归属校验误伤
        res, _ = self._run(["CX-101"], "")
        self.assertNotIn("error", res)
        self.assertEqual(len(self.calls), 1)


class WorkOrderScopeTest(unittest.TestCase):
    """查工单的范围闸（2026-11-19）。

    空 device_id + 空 status 以前会把全厂整张工单表拖出来：一台设备的诊断
    能读到全厂数据，而且前 10 条无关工单会挤掉真正要看的那条。现在两个都空
    直接拒（bad_args）；"全厂 + 指定状态"仍合法；返回恒带 scope。
    """

    class _Cur:
        def __init__(self, rows=None, one=None):
            self.rows = rows or []
            self.one = one
            self.sql = None
            self.args = None

        def execute(self, sql, args=None):
            self.sql, self.args = sql, args

        def fetchone(self):
            return self.one

        def fetchall(self):
            return self.rows

    def _patch(self, cur):
        conn = mock.MagicMock()
        cur_cm = mock.MagicMock()
        cur_cm.__enter__.return_value = cur
        conn.cursor.return_value = cur_cm
        cm = mock.MagicMock()
        cm.__enter__.return_value = conn
        return mock.patch.object(workorder, "connect", return_value=cm)

    def test_both_empty_is_rejected(self):
        res = workorder.work_order(action="query", )
        self.assertEqual(res["state"], "bad_args")
        self.assertEqual(res["orders"], [])
        self.assertIn("hint", res)

    def test_scope_is_declared_for_single_device(self):
        cur = self._Cur(one=("CX-101",), rows=[])
        with self._patch(cur):
            res = workorder.work_order(action="query", device_id="CX-101")
        self.assertEqual(res["scope"], "device:CX-101")
        self.assertEqual(res["state"], "no_order")

    def test_scope_is_declared_for_plant_wide_query(self):
        cur = self._Cur(rows=[])
        with self._patch(cur):
            res = workorder.work_order(action="query", device_id="", status="待处理")
        # 全厂 + 指定状态是合法需求，不能被闸误伤
        self.assertEqual(res["state"], "no_order")
        self.assertEqual(res["scope"], "全厂(status=待处理)")

    def test_plant_wide_limit_capped_at_20(self):
        cur = self._Cur(rows=[])
        with self._patch(cur):
            workorder.work_order(action="query", device_id="", status="待处理", limit=100)
        # 没有设备维度时每条都可能是无关样本，上限比单台查询更紧
        self.assertEqual(cur.args[-1], 20)


class WorkOrderGuardTest(unittest.TestCase):
    """建单前置校验：不合规的入参不许发出去。"""

    def setUp(self):
        self.posts = []
        self._orig_post = workorder.httpx.post

        class Resp:
            status_code = 200
            text = '{"code":0,"message":"created","data":{"order_id":"WO-1","status":"open","assignee_group":"设备科"}}'

            def json(self):
                return json.loads(self.text)

        def fake_post(*args, **kwargs):
            self.posts.append(kwargs.get("json"))
            return Resp()

        workorder.httpx.post = fake_post
        # 单测不连库：设备存在性换成可控替身，默认"存在"
        self._orig_exists = workorder._device_exists
        workorder._device_exists = lambda did: (True, None)

    def tearDown(self):
        workorder.httpx.post = self._orig_post
        workorder._device_exists = self._orig_exists

    def _call(self, **over):
        base = dict(
            device_id="CX-101",
            root_cause="标定漂移超阈值",
            root_cause_code="calibration_drift",
            severity="high",
            actions=["重新标定"],
            evidence_refs=["11-08 误判率 63.2%"],
        )
        base.update(over)
        return workorder.work_order(action="create", **base)

    def test_empty_evidence_rejected_without_http(self):
        res = self._call(evidence_refs=[])
        self.assertIn("error", res)
        self.assertTrue(any("evidence_refs" in p for p in res["problems"]))
        self.assertEqual(self.posts, [], "校验没过就不能发请求")

    def test_bad_code_rejected(self):
        res = self._call(root_cause_code="calibration drift")
        self.assertIn("error", res)
        self.assertTrue(any("root_cause_code" in p for p in res["problems"]))
        self.assertEqual(self.posts, [])
        self.assertIn("calibration_drift", res["allowed_root_cause_code"])

    def test_bad_severity_rejected(self):
        res = self._call(severity="严重")
        self.assertIn("error", res)
        self.assertEqual(self.posts, [])

    def test_empty_actions_rejected(self):
        res = self._call(actions=["  "])
        self.assertIn("error", res)
        self.assertEqual(self.posts, [])

    def test_normalized_values_reach_payload(self):
        """大小写/空格归一后进 payload——否则幂等键会被写法差异打散。"""
        res = self._call(device_id=" cx-101 ", severity="High")
        self.assertNotIn("error", res)
        self.assertEqual(len(self.posts), 1)
        body = self.posts[0]
        self.assertEqual(body["device_id"], "CX-101")
        self.assertEqual(body["severity"], "high")
        self.assertEqual(body["root_cause_code"], "calibration_drift")

    def test_valid_order_returns_id(self):
        res = self._call()
        self.assertEqual(res.get("order_id"), "WO-1")
        self.assertNotIn("error", res)

    def test_unknown_device_not_created(self):
        workorder._device_exists = lambda did: (False, None)
        res = self._call(device_id="CX-999")
        self.assertIn("error", res)
        self.assertEqual(res.get("state"), "device_not_found")
        self.assertEqual(self.posts, [])

    def test_db_unavailable_is_distinct_state(self):
        """DB 不可用 != 设备不存在：前者可重试，后者要追问编号。"""
        workorder._device_exists = lambda did: (None, "连接超时")
        res = self._call()
        self.assertIn("error", res)
        self.assertEqual(res.get("state"), "system_unavailable")
        self.assertEqual(self.posts, [])

    def test_problem_codes_are_structured(self):
        """驳回理由必须有一份能按 code 聚合的：结论层 cite_fail 早就是结构化的，
        动作层只有自由文案就等于两边不一致——文案改一个字，看板就断了。"""
        res = self._call(evidence_refs=[], severity="严重")
        self.assertIn("problem_codes", res)
        got = {(c["code"], c["field"]) for c in res["problem_codes"]}
        self.assertIn(("empty_list", "evidence_refs"), got)
        self.assertIn(("not_in_enum", "severity"), got)
        # 人读的那份必须同时保留：现有消费方和工程师都按文案看
        self.assertTrue(res["problems"])
        self.assertEqual(len(res["problems"]), len(res["problem_codes"]),
                         "两份不能漏配——每一条问题都要既有文案又有码")


class WriteIntentGuardTest(unittest.TestCase):
    """写意图硬开关：用户只是提问，act 不许替他把单建了。

    这是 W0 做过、正式图里丢掉的防线（见 fde-rag-demo/02_进阶 的同名实现）。
    丢掉的后果不是"架构不优雅"，而是"一句诊断变成一张脏工单"。
    """

    def setUp(self):
        self._orig = dict(nodes.TOOL_IMPLS)
        self.calls = []

        def fake_impl(**kw):
            self.calls.append(kw)
            return {"ok": True, "order_id": "WO-FAKE"}

        nodes.TOOL_IMPLS["work_order"] = fake_impl

    def tearDown(self):
        nodes.TOOL_IMPLS.clear()
        nodes.TOOL_IMPLS.update(self._orig)

    def _run(self, question, device="CX-101", refs=None, intent=""):
        """question=None 表示 state 里没有 user 消息；intent 是 understand 的判定。"""
        if refs is None:
            refs = ["query_calibration#last"]
        msgs = []
        if question is not None:
            msgs.append({"role": "user", "content": question})
        msgs.append({
            "role": "assistant",
            "tool_calls": [{
                "id": "c1",
                "function": {
                    "name": "work_order",
                    "arguments": json.dumps({
                        "action": "create",
                        "device_id": device,
                        "root_cause": "标定漂移超阈值",
                        "root_cause_code": "calibration_drift",
                        "severity": "high",
                        "actions": ["重新标定"],
                        "evidence_refs": refs,
                    }, ensure_ascii=False),
                },
            }],
        })
        state = {
            "messages": msgs,
            "device_ids": [device],
            "device_id": device,
            "turn": 1,
            "intent": intent,
            # 建单前会核对引用，所以这里必须给一条真实证据。
            # 不给的话，测的就不是"写意图闸放行"，而是"引用校验拦截"——两件事混在一起。
            "evidence": [{"tool": "query_calibration",
                          "args": {"device_id": device},
                          "sig": f"device_id={device}",
                          "result": '{"last": {"drift": 0.42}}',
                          "truncated": False, "ev_no": 1, "turn": 1}],
        }
        out = nodes.act(state)
        res = nodes._load_obj({"result": out["messages"][0]["content"]})
        return res, out

    def test_diagnose_question_cannot_create_order(self):
        """用户问"为什么误判率高"，模型却想建单——必须拦在建单之前。"""
        res, out = self._run("CX-101 的夜班误判率为什么一直偏高，帮我查下")
        self.assertIn("error", res)
        self.assertEqual(res.get("blocked_by"), "write_intent")
        self.assertEqual(self.calls, [], "没提建单就不能真的落到 QMS")
        # 拦了也要记账：轨迹里必须看得出"模型尝试过建单"
        self.assertEqual(out["tool_names"], ["work_order"])

    def test_explicit_write_request_passes(self):
        res, _ = self._run("帮 CX-101 建个单报修，标定漂移了")
        self.assertNotIn("error", res)
        self.assertEqual(len(self.calls), 1)

    def test_fabricated_ref_blocks_write(self):
        """有建单意图、但引用是自然语言复述 —— 拦下，且不落 QMS。

        写意图闸管"该不该建"，引用校验管"证据是不是真的"，两件事必须分别有红测试。
        只测前者的后果是：闸放了行、假引用照样跟着工单发给客户。
        """
        res, _ = self._run("帮 CX-101 建个单报修，标定漂移了",
                           refs=["1号工位误判率57.6%"])
        self.assertIn("error", res)
        self.assertIn("证据引用", res["error"])
        self.assertEqual(self.calls, [], "引用对不上就不能落到 QMS")

    def test_ref_to_unqueried_field_blocks_write(self):
        """格式对、但指向本轮没查过的字段 —— 同样拦下。"""
        res, _ = self._run("帮 CX-101 建个单报修，标定漂移了",
                           refs=["query_calibration#no_such"])
        self.assertIn("error", res)
        self.assertEqual(self.calls, [], "编造的路径不能进单")

    def test_reading_orders_is_not_write_intent(self):
        """"查一下工单"里有"工单"两个字，但它是在读，不能当写意图放行。"""
        res, _ = self._run("CX-101 之前那张工单后来处理得怎么样了")
        self.assertIn("error", res)
        self.assertEqual(res.get("blocked_by"), "write_intent")
        self.assertEqual(self.calls, [])

    def test_missing_user_message_fails_closed(self):
        """拿不到用户原话时不许猜：宁可拦一次让模型回头问，也不能放行写操作。"""
        res, _ = self._run(None)
        self.assertIn("error", res)
        self.assertEqual(res.get("blocked_by"), "write_intent")
        self.assertEqual(self.calls, [])

    def test_action_intent_covers_split_verb_phrasing(self):
        """动宾分离的合法建单要求不该被词表吃掉。

        2026-11-19 W1 实测："再帮我给 CX-101 建一次刚才那个换光源的工单"
        —— 词表只认"建单/建工单"这类连写，整句一个都没命中，
        而 understand 判的 intent 正是 action（它的 prompt 里 action 的例子
        原句就是"再建一次刚才那个单"）。闸门自己重算一遍，把一次合法建单拦成
        "用户没有要求建单"，用例判 idem_miss。

        语义归模型、约束归规则：这里验的是"许可"来自模型判定。
        """
        res, out = self._run(
            "再帮我给 CX-101 建一次刚才那个换光源的工单", intent="action")
        self.assertNotIn("error", res)
        self.assertEqual(len(self.calls), 1, "intent=action 且证据成立，应当落到 QMS")

    def test_action_intent_does_not_bypass_ref_check(self):
        """intent 只给许可，不给豁免：引用还是假的，照样拦在建单之前。"""
        res, _ = self._run(
            "再帮我给 CX-101 建一次刚才那个换光源的工单",
            intent="action", refs=["1号工位误判率57.6%"])
        self.assertIn("error", res)
        self.assertIn("证据引用", res["error"])
        self.assertEqual(self.calls, [], "引用对不上就不能落到 QMS")


class IdemKeyTest(unittest.TestCase):
    """幂等键的稳定性：同一件还没处理完的事，必须永远算出同一个键。

    这条测的是"跨天重复建单"的根。旧实现把 day 塞进 hash，于是同一件
    还没办完的事，第二天算出来就是一个新键，再建一张单。现场表现是
    CX-101 一个坏光源连着三天三张"待处理"，设备科不知道该处理哪张。
    """

    def test_signature_has_no_date(self):
        """反向断言：键函数的参数里不能出现任何日期维度。

        有人为了"每天允许建一张"再把 day 加回去，这条直接挂。
        """
        import inspect
        params = list(pyinspect.signature(server._idem_key).parameters)
        self.assertEqual(params, ["device_id", "root_cause_code"],
                         "幂等键不能依赖日期：工单的生命周期不是一天")

    def test_same_device_same_code_is_stable(self):
        a = server._idem_key("CX-101", "light_degradation")
        b = server._idem_key("CX-101", "light_degradation")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 32)

    def test_code_changes_key(self):
        """不同故障不能互相吞掉：光源老化和标定漂移是两件事。"""
        self.assertNotEqual(server._idem_key("CX-101", "light_degradation"),
                            server._idem_key("CX-101", "calibration_drift"))

    def test_device_changes_key(self):
        self.assertNotEqual(server._idem_key("CX-101", "light_degradation"),
                            server._idem_key("CX-102", "light_degradation"))


class LightLifeFieldsTest(unittest.TestCase):
    """光源寿命字段：两个方向各一个字段，都不出负数。

    测的是"字段名和值的方向必须一致"。旧实现只有一个 over_life_hours，
    没超寿命时是 -1585，而文案写成"寿命正常（剩余 1585 小时）"——
    同一件事两种符号。模型照文案说 1585、ref 指字段里的 -1585，
    判据一比就判"引用写错"，而错在数据结构上，改 prompt 治不好。
    """

    def test_over_life_is_non_negative(self):
        for cum, rated in ((8620, 8000), (6415, 8000), (3960, 8000), (8000, 8000)):
            over, remaining, _ = inspect._life_fields(cum, rated)
            self.assertGreaterEqual(over, 0, f"{cum}/{rated} 的 over_life_hours 是负数")
            self.assertGreaterEqual(remaining, 0, f"{cum}/{rated} 的 remaining_hours 是负数")

    def test_two_directions_are_mutually_exclusive(self):
        """一个有值，另一个必须是 0。同时非零说明换算写错了方向。"""
        for cum, rated in ((8620, 8000), (6415, 8000), (8000, 8000)):
            over, remaining, _ = inspect._life_fields(cum, rated)
            self.assertFalse(over > 0 and remaining > 0, "两个方向同时非零")

    def test_over_life_when_exceeded(self):
        over, remaining, _ = inspect._life_fields(8620, 8000)
        self.assertEqual(over, 620)
        self.assertEqual(remaining, 0)

    def test_remaining_when_under_life(self):
        over, remaining, _ = inspect._life_fields(6415, 8000)
        self.assertEqual(over, 0)
        self.assertEqual(remaining, 1585)

    def test_estimate_does_not_repeat_the_numbers(self):
        """反向断言：定性文案里不能再出现同一份数字。

        有人为了"让模型看得懂"把 620 / 1585 写回文案，这条直接挂——
        那就又变成两个数据源，模型抄哪一个都可能和 ref 对不上。
        唯一允许的数字是"误判率上升 10%-25%"这类知识性区间，它不是寿命值。
        """
        for cum, rated, banned in ((8620, 8000, "620"), (6415, 8000, "1585")):
            _, _, estimate = inspect._life_fields(cum, rated)
            self.assertNotIn(banned, estimate,
                             f"文案复述了寿命数字 {banned}，又造出第二个数据源")


class MultiDimGroupByTest(unittest.TestCase):
    """group_by 的多维解析（2026-11-19）。

    A3 用例为了看 4 个维度、再换时间窗重验 3 个维度，调了 7 次 query_defect_log，
    把 12 步预算吃满（1045 那次 budget_exhausted）。修法是让一次调用接收多维。
    这里测"参数怎么拆"，DB 行为（各组独立聚合）靠单跑 A3/A4 验证。
    """

    def test_default_when_empty(self):
        # 2026-12-02 改：默认值不再由 _parse_dims 自己给。
        # 原来这里返回 ["hour"]，而 inspect_device 的签名默认是 "station"——
        # 模型传 "" 时工具按 hour 聚合、评测按签名记 station，判"命中工位维度"，
        # 结论里却没有工位分布。现在空串 = 不合法（→bad_args），归一在入口做。
        self.assertIsNone(inspect._parse_dims(""))
        self.assertIsNone(inspect._parse_dims(None))
        self.assertIsNone(inspect._parse_dims("  "))

    def test_parse_ts_accepts_loose_formats(self):
        """不补零 / 斜杠是模型的自然写法，只做格式归一，不做语义猜测（D-13）。"""
        self.assertEqual(inspect._parse_ts("2026-11-7").date().isoformat(), "2026-11-07")
        self.assertEqual(inspect._parse_ts("2025/09/01").date().isoformat(), "2025-09-01")
        self.assertEqual(inspect._parse_ts("2026-11-07T08:30:00").isoformat(),
                         "2026-11-07T08:30:00")
        # 语义词仍然拒绝：猜"上个月"等于替调用方决定查哪一段
        self.assertIsNone(inspect._parse_ts("上个月"))
        self.assertIsNone(inspect._parse_ts("2026-13-45"))

    def test_defect_log_rejects_bad_time_instead_of_defaulting(self):
        """非法时间必须 bad_args，不能静默换默认 7 天窗口（D-13）。

        静默的后果是"范围移位"伪装成正常结果：模型想查去年 9 月，拿到最近 7 天，
        却照样引用 total / rate。标定面早就是拒的，误判面这里是补齐。
        """
        out = inspect._defect_log("CX-101", time_from="上个月")
        self.assertEqual(out["state"], "bad_args")
        # 时间倒置原来静默返回空集（看起来像"没数据"），现在也要拒
        out2 = inspect._defect_log("CX-101", time_from="2026-12-01",
                                   time_to="2026-11-01")
        self.assertEqual(out2["state"], "bad_args")

    def test_single_dim(self):
        self.assertEqual(inspect._parse_dims("batch"), ["batch"])

    def test_multi_dim(self):
        self.assertEqual(inspect._parse_dims("station,batch"), ["station", "batch"])

    def test_dedup_keeps_order(self):
        """同维度写两次要去重，且顺序不变——第一个维度决定 groups 用哪一组。"""
        self.assertEqual(inspect._parse_dims("station,station,batch"),
                         ["station", "batch"])

    def test_whitespace_and_empty_segments_tolerated(self):
        self.assertEqual(inspect._parse_dims(" station , , batch "),
                         ["station", "batch"])

    def test_unknown_dim_rejected(self):
        """写错维度必须判 None（-> bad_args），不能静默降级成默认维度。"""
        self.assertIsNone(inspect._parse_dims("station,bad"))
        self.assertIsNone(inspect._parse_dims("bad"))


class SigMatchTest(unittest.TestCase):
    """调用指纹的解析与匹配（2026-11-19）。

    背景：group_by 支持多维后，值里的逗号与参数分隔符是同一个字符。
    `{group_by=station,batch}` 既可能是"一个多维参数"，也可能被读成
    "group_by=station + 一个没有键的 batch"。整串等值比对下，模型抄的自然
    写法永远匹配不上，指纹退化成"同工具全候选"——等于没写。
    修法：没有 "=" 的片段并回上一个键，并改成子集匹配。
    """

    def test_value_comma_is_merged_into_previous_key(self):
        pairs = nodes._split_sig("device_id=CX-102,group_by=station,batch")
        self.assertEqual(pairs, {"device_id": "CX-102", "group_by": "station+batch"})

    def test_two_pairs_are_not_merged(self):
        self.assertEqual(nodes._split_sig("a=1,b=2"), {"a": "1", "b": "2"})

    def test_semicolon_also_separates(self):
        self.assertEqual(nodes._split_sig("a=1;b=2"), {"a": "1", "b": "2"})

    def test_model_omits_device_id(self):
        """模型常只抄 group_by，候选里还有 device_id —— 应当匹配成功。"""
        self.assertTrue(nodes._sig_matches(
            "group_by=station,batch",
            "device_id=CX-102,group_by=station,batch"))

    def test_comma_and_plus_are_equivalent(self):
        self.assertTrue(nodes._sig_matches(
            "group_by=station+batch",
            "device_id=CX-102,group_by=station,batch"))

    def test_different_value_does_not_match(self):
        """单维 station 不能匹配到 station+batch —— 前缀不是子集。"""
        self.assertFalse(nodes._sig_matches(
            "group_by=station",
            "device_id=CX-102,group_by=station,batch"))

    def test_empty_sig_never_matches(self):
        self.assertFalse(nodes._sig_matches("", "device_id=CX-102"))

    def test_extra_candidate_keys_are_ok(self):
        self.assertTrue(nodes._sig_matches(
            "group_by=station,batch",
            "group_by=station,batch,time_from=2026-10-14"))


class MultiValueClaimTest(unittest.TestCase):
    """多值 claim：一条 claim 里装 N 个「标识 + 数值」对。

    H1/H3 的形状：三个日期三个亮度值、四次标定四个漂移值，塞进一条 claim，
    ref 指整个数组。旧结构只能装一个 value，模型只好把值写在文本里、
    把数组当 ref，判据拿 list 跟 float 比一律失败——可模型并不总是编数，
    它只是没有地方放"这个值属于哪条记录"。

    这一类的分界线是：**值在数组里出现过** vs **这个值属于这条记录**。
    H1 里 85/80/65 三个数都在数组里，但把 85 配到 09-15 就是没在读数据。
    """

    BRIGHT = ('{"brightness_history": ['
              '{"ts": "2025-03-12 09:00:00", "value": 85},'
              '{"ts": "2026-09-15 14:20:00", "value": 80},'
              '{"ts": "2026-10-20 10:05:00", "value": 65}]}')

    CALIB = ('{"records": ['
             '{"ts": "2026-11-02 11:00:00", "drift_px": 0.369, "drift_mm": 0.064},'
             '{"ts": "2026-10-14 12:00:00", "drift_px": 0.654, "drift_mm": 0.115}]}')

    def _verify(self, doc, payload, tool):
        final = json.dumps(_new_doc(doc), ensure_ascii=False)
        payload, tool = _new_payload(tool, payload), _new_tool(tool)
        ev = [{"result": payload, "tool": tool, "turn": 1,
               "truncated": False, "ev_no": 1, "sig": None}]
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("multi", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_items_all_paired_passes(self):
        res = self._verify({"conclusion": "亮度逐次下调", "claims": [
            {"text": "亮度从 85 降到 80 再降到 65",
             "ref": "query_light_usage#brightness_history",
             "items": [{"key": "2025-03-12", "field": "value", "value": 85},
                       {"key": "2026-09-15", "field": "value", "value": 80},
                       {"key": "2026-10-20", "field": "value", "value": 65}]}]},
            self.BRIGHT, "query_light_usage")
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["multi_ok"], 1)

    def test_items_wrong_pairing_fails(self):
        """反向断言：值都在数组里，但配错了日期 → 必须判失败。

        85 确实出现在返回里（2025-03-12 那条），可模型把它挂到 2026-09-15 上，
        那条实际是 80。这正是 H1 的病根：不是编数，是没在读数据。
        只要判据能拦住这一步，"值出现过就算过"的宽松做法就不需要了。
        """
        res = self._verify({"conclusion": "亮度逐次下调", "claims": [
            {"text": "2026-09-15 亮度 85",
             "ref": "query_light_usage#brightness_history",
             "items": [{"key": "2026-09-15", "field": "value", "value": 85}]}]},
            self.BRIGHT, "query_light_usage")
        self.assertGreaterEqual(res["cite_stats"]["multi_bad"], 1)
        self.assertTrue(any("对不上" in m for m in res["misquoted"]))

    def test_items_require_array_ref(self):
        """反向断言：ref 指数值字段时 items 无处可放，必须判失败。

        否则模型可以写 ref=cumulative_hours（一个数）+ items 三条，
        三条都不校验，等于给多值开了一条免检通道。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "三次亮度",
             "ref": "query_light_usage#cumulative_hours",
             "items": [{"key": "2025-03-12", "value": 85}]}]},
            '{"cumulative_hours": 8620}', "query_light_usage")
        self.assertGreaterEqual(res["cite_stats"]["multi_bad"], 1)
        self.assertTrue(any("要求 ref 指向数组" in m for m in res["misquoted"]))

    def test_items_field_pins_the_column(self):
        """H3 的形状：一条记录里有 drift_px 和 drift_mm 两个数。

        指定 field 就不能串到另一列去——0.064 在 drift_mm 里，
        而 drift_px 也有接近的值，不锁字段就会"错列也对上"。
        """
        res = self._verify({"conclusion": "漂移平稳", "claims": [
            {"text": "11-02 漂移 0.064mm、10-14 漂移 0.115mm",
             "ref": "query_calibration#records",
             "items": [{"key": "2026-11-02", "field": "drift_mm", "value": 0.064},
                       {"key": "2026-10-14", "field": "drift_mm", "value": 0.115}]}]},
            self.CALIB, "query_calibration")
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["multi_ok"], 1)

    # ---- 2026-11-17：全量 27 条暴露的两处判据自伤，各配一条正例 + 一条反向 ----

    def _verify_many(self, doc, payloads, sigs=None):
        """同一工具按不同参数多次调用时的 verify。逐个传 payload 和它对应的指纹。"""
        final = json.dumps(_new_doc(doc), ensure_ascii=False)
        payloads = [_new_payload("query_defect_log", p) for p in payloads]
        ev = [{"result": p, "tool": "inspect_device", "turn": 1,
               "truncated": False, "ev_no": i + 1,
               "sig": (sigs[i] if sigs else None)}
              for i, p in enumerate(payloads)]
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("multi", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_items_percent_matches_decimal_without_unit(self):
        """H2：证据存 rate=0.0476，模型在 items 里写 4.76。

        items 的每个元素没有 unit 字段可放（unit 挂在 claim 上），
        旧判据拿到 unit="" 就不做百分数换算，4.76 硬比 0.0476，差 100 倍，
        于是"11-06 全期最低"这条正确结论被判成引用写错。
        这只认 ×100 一个方向：证据惯用小数、模型惯写百分数。
        """
        res = self._verify_many(
            {"conclusion": "11-06 是统计期内最低点", "claims": [
                {"text": "11-06 当日误判率 4.76%",
                 "ref": "query_defect_log{group_by=day}#groups",
                 "items": [{"key": "2026-11-06", "field": "rate", "value": 4.76}]}]},
            ['{"groups": [{"key": "2026-11-06 00:00:00", "count": 21, "rate": 0.0476},'
             ' {"key": "2026-11-07 00:00:00", "count": 13, "rate": 0.1538}]}'],
            sigs=["group_by=day"])
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["multi_ok"], 1)

    def test_items_percent_does_not_rescue_wrong_number(self):
        """反向断言：换算只救"同一量纲写两种"，救不了数真写错。

        47.6 与 0.4483 也对不上（换算后是 44.83），必须继续判失败，
        否则把百分数归一化就等于给"数量级差一档"开了免检。
        """
        res = self._verify_many(
            {"conclusion": "x", "claims": [
                {"text": "1 号工位 47.6%",
                 "ref": "query_defect_log{group_by=station}#groups",
                 "items": [{"key": "1号工位", "field": "rate", "value": 47.6}]}]},
            ['{"groups": [{"key": "1号工位", "count": 29, "rate": 0.4483}]}'],
            sigs=["group_by=station"])
        self.assertGreaterEqual(res["cite_stats"]["multi_bad"], 1)

    def test_items_scan_all_candidate_arrays(self):
        """A3：同一工具按 station / batch 各调一次，模型引的是 batch 那次的数组。

        指纹只写了 group_by=batch，实际指纹还带着 device_id 和 time_from。
        旧判据整串精确相等 → 收窄不到任何一条 → 退回全部候选 →
        next() 取第一个数组（station）→ 拿工位表去查批次号，
        11 条 pairing 全部"对不上"，报出来却是"模型编数"。
        模型引的是"那次返回里的这条记录"，判据分不清是哪次属于判据的缺陷。
        """
        res = self._verify_many(
            {"conclusion": "批次过杀率无单一异常集中", "claims": [
                {"text": "B20261107 批次过杀率 20%",
                 "ref": "query_defect_log{group_by=batch,time_from=2026-09-01}#groups",
                 "items": [{"key": "B20261107", "field": "rate", "value": 0.2}]}]},
            ['{"groups": [{"key": "2号工位", "count": 29, "rate": 0.3103},'
             ' {"key": "1号工位", "count": 27, "rate": 0.1481}]}',
             '{"groups": [{"key": "B20261105", "count": 81, "rate": 0.5062},'
             ' {"key": "B20261107", "count": 15, "rate": 0.2}]}'],
            sigs=["group_by=station",
                  "device_id=CX-102,group_by=batch,time_from=2026-09-01"])
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["multi_ok"], 1)

    def test_items_still_fail_when_no_candidate_array_matches(self):
        """反向断言：逐数组尝试不是"总有一个放过"。

        两个候选数组都配不上这条记录时仍然判失败——放宽的只是"指哪一次"，
        不是"这个值到底在不在"。
        """
        res = self._verify_many(
            {"conclusion": "x", "claims": [
                {"text": "B20261107 批次过杀率 90%",
                 "ref": "query_defect_log{group_by=batch}#groups",
                 "items": [{"key": "B20261107", "field": "rate", "value": 0.9}]}]},
            ['{"groups": [{"key": "2号工位", "count": 29, "rate": 0.3103}]}',
             '{"groups": [{"key": "B20261107", "count": 15, "rate": 0.2}]}'],
            sigs=["group_by=station", "group_by=batch"])
        self.assertGreaterEqual(res["cite_stats"]["multi_bad"], 1)


class ParamResolveTest(unittest.TestCase):
    """check_doc_conflict 的参数名归一：唯一候选才自动改名，多候选一律不猜。

    T1 的真相是模型传了「光源亮度」，库里叫「光源亮度设定」，工具只回一句
    "请改用可用参数名重查"，把改名重查的负担全压给模型——它没重查，
    还把"我参数写错了"报成"手册里没有这个数"，归因错了两层。

    归一化能救这一条，但风险也在这里：一旦"差不多的都算一个"，
    模型传「阈值」就会被悄悄替换成「判定置信度阈值」或「日误判率上报阈值」，
    错得比不归一化更隐蔽——调用方看不到程序替他猜了一次。
    """

    KEYS = ["传送带速度(m/s)", "光源亮度设定", "判定置信度阈值",
            "日误判率上报阈值(%)", "相机曝光(us)", "标定周期(天)"]

    def test_exact_name_unchanged(self):
        chosen, status, _ = manual._resolve_param("光源亮度设定", self.KEYS)
        self.assertEqual(chosen, "光源亮度设定")
        self.assertEqual(status, "exact")

    def test_partial_name_resolves_when_unique(self):
        """T1 的真实形状：少个后缀，库里只有一个对得上。"""
        chosen, status, _ = manual._resolve_param("光源亮度", self.KEYS)
        self.assertEqual(chosen, "光源亮度设定")
        self.assertEqual(status, "normalized")

    def test_whitespace_and_fullwidth_are_format_only(self):
        """归一化只抹格式：空格、全角括号。抹到语义就危险了。"""
        self.assertEqual(manual._norm_param(" 光源亮度（%） "), "光源亮度")
        chosen, status, _ = manual._resolve_param("  衰减  设定  ", self.KEYS)
        self.assertEqual(status, "missing", "抹空白不该把不相干的词变成候选")

    def test_multiple_candidates_never_auto_pick(self):
        """反向断言：两个候选时不许替模型做决定。

        「阈值」能对上「判定置信度阈值」和「日误判率上报阈值」，
        自动选一个就等于程序在猜，而且调用方无从知道猜了什么。
        """
        chosen, status, cands = manual._resolve_param("阈值", self.KEYS)
        self.assertEqual(status, "ambiguous")
        self.assertEqual(chosen, "阈值", "没命中就该按原名查，不要偷偷替换")
        self.assertIn("判定置信度阈值", cands)
        self.assertIn("日误判率上报阈值(%)", cands)

    def test_unknown_name_is_missing_not_fuzzy(self):
        """反向断言：不像的就别硬凑。

        模糊匹配没有下限时，任何输入都能"归一化"到某个参数上，
        于是"查错了"永远报不出来。
        """
        chosen, status, cands = manual._resolve_param("不存在的参数", self.KEYS)
        self.assertEqual(status, "missing")
        self.assertEqual(chosen, "不存在的参数")
        self.assertEqual(cands, [])

    def test_extra_qualifier_also_resolves(self):
        """模型多带限定词（"产线光源亮度设定"）也要能吃下——包含关系是双向看的。"""
        chosen, status, _ = manual._resolve_param("产线光源亮度设定", self.KEYS)
        self.assertEqual(chosen, "光源亮度设定")
        self.assertEqual(status, "normalized")


class TracerIsolationTest(unittest.TestCase):
    """观测设施写不出去时，不能把主流程拖死。"""

    def setUp(self):
        self._orig_dir = trace.RUNS_DIR

    def tearDown(self):
        trace.RUNS_DIR = self._orig_dir

    def test_unwritable_path_does_not_raise(self):
        tmp = Path(tempfile.mkdtemp())
        blocker = tmp / "blocked"
        blocker.write_text("x", encoding="utf-8")
        trace.RUNS_DIR = blocker            # 指向文件，mkdir 必然失败

        t = trace.Tracer("u", model="m")    # 不许抛
        self.assertTrue(t.broken)
        t.write("tool", name="x")           # 不许抛
        t.add_tokens(10)
        t.close()                           # 不许抛
        trace.emit("after_close", ok=True)  # contextvar 为空时的静默路径

    def test_normal_roundtrip_writes_three_lines(self):
        tmp = Path(tempfile.mkdtemp())
        trace.RUNS_DIR = tmp

        t = trace.Tracer("u", model="m")
        t.write("tool", name="x")
        t.close()
        lines = t.path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 3, "run_start / tool / run_end")
        self.assertFalse(t.broken)
        rec = json.loads(lines[-1])
        self.assertEqual(rec["event"], "run_end")
        self.assertEqual(rec["tokens_total"], 0)


class ClaimContractTest(unittest.TestCase):
    """结构化契约（档 B）：结论输出成 claims 数组，一个数字一条，各自带 ref。

    这条路的价值是把「引用」从文本解析搬到结构字段，所以三条必须成立：
      一、ref 对得上 → 通过；ref 写 null → 放行但标灰
      二、ref 指不到字段 / 字段值不符 → 判失败（伪引用）
      三、模型没按契约输出时退回文本解析，不能丢结论
    第三条是关键：只测"契约生效"的实现，会在模型格式抖动时整条丢结论。
    """

    GROUPS = ('{"false_positive_rate": 0.1541, "groups": ['
              '{"key": "1号工位", "count": 34, "rate": 0.5882}]}')

    def _verify(self, doc, *payloads, truncated=False, tool="query_defect_log",
                sigs=None):
        final = doc if isinstance(doc, str) else json.dumps(_new_doc(doc), ensure_ascii=False)
        payloads = [_new_payload(tool, p) for p in payloads]
        ev = [{"result": p, "tool": _new_tool(tool), "turn": 1,
               "truncated": truncated, "ev_no": i + 1,
               "sig": (sigs[i] if sigs else None)}
              for i, p in enumerate(payloads)]
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("claim", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_matching_ref_is_cited(self):
        res = self._verify({"conclusion": "1 号工位偏高", "claims": [
            {"text": "误判率 58.82%", "value": 58.82, "unit": "%",
             "ref": "query_defect_log#groups[0].rate"}]}, self.GROUPS)
        self.assertEqual(res["blocked"], [])
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["cited_ok"], 1)
        # 小数 ↔ 百分比的换算是这里最容易错的一环，单独断言
        self.assertGreaterEqual(res["cite_stats"]["path_ok"], 1)

    BRIGHT = ('{"brightness_history": [{"ts": "2024-11-08 09:00:00", "value": 78}],'
              ' "brightness_set": 78}')

    def test_single_value_pointing_at_array_asks_for_items(self):
        """ref 指数组、claim 是单值，而值确实在结构里 → 软失，不许说成"值不存在"。

        A4 的原话是「候选值 [{'ts': '2024-11-08 09:00:00', 'value': 78}] 都不是 78」。
        读数的人得自己反推出"哦这是数组引用"——判据明明知道真相（ref 是数组、
        claim 是单值），却把它说成"你编了个数"。

        D-59 之后判据先递归进结构核了一遍值：78 就在 brightness_history[0].value
        里，于是它不再进否决栏（misquoted 为空），改记 shape_off 软失——判据核不了
        配对方式，不等于模型编数。文案仍要说清"指到了整体、该改用 items"。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "亮度设定自装机以来一直是 78", "value": 78,
             "ref": "query_light_usage#brightness_history"}]},
            self.BRIGHT, tool="query_light_usage")
        # path_bad 照加（cite_rate 照样掉），但不否决 pass
        self.assertEqual(res["cite_stats"]["path_bad"], 1, "仍然是失败，只是软档")
        self.assertEqual(res["cite_stats"]["shape_off"], 1)
        self.assertEqual(res["misquoted"], [], "值在结构里，不许进否决栏")
        notes = [f["note"] for f in res["cite_fail"]
                 if f["code"] == "ref_is_collection"]
        self.assertEqual(len(notes), 1, "明细里必须留下这一条")
        self.assertIn("值在结构里", notes[0])
        self.assertIn("items", notes[0])
        self.assertNotIn("都不是 78", notes[0], "别再说成编数")

    def test_single_value_pointing_at_array_without_value_is_hard(self):
        """同形状、但值不在结构里 → 照旧硬失，且说清"没有任何一条含 90"。

        软化的边界就在这一步：ref 指大了可以核（值在 → 软）；编了一个数不能放过
        （值不在 → value_mismatch，硬）。放软会让"把每条 ref 都写成数组"变成逃逸口。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "亮度设定自装机以来一直是 90", "value": 90,
             "ref": "query_light_usage#brightness_history"}]},
            self.BRIGHT, tool="query_light_usage")
        self.assertEqual(res["cite_stats"]["shape_off"], 0, "值不在，不许记成形状问题")
        self.assertEqual(res["cite_stats"]["path_bad"], 1)
        self.assertEqual(len(res["misquoted"]), 1, "编出来的值必须进否决栏")
        self.assertIn("没有任何一条含 90", res["misquoted"][0])
        self.assertNotIn("值在结构里", res["misquoted"][0])

    def test_single_value_on_scalar_ref_keeps_old_wording(self):
        """反向断言：同一个数、同一个工具，指到标量字段时仍按"值不对"报。

        改话术不能把"值真对不上"也顺带说成"结构装不下"——那是换了个说法骗自己。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "亮度设定 80", "value": 80,
             "ref": "query_light_usage#brightness_set"}]},
            self.BRIGHT, tool="query_light_usage")
        self.assertEqual(res["cite_stats"]["path_bad"], 1)
        self.assertIn("都不是 80", res["misquoted"][0])

    def test_null_ref_is_grey_not_fatal(self):
        # 自己定的验收目标：有数字、没出处 → 放行但标灰
        res = self._verify({"conclusion": "复位后应回落", "claims": [
            {"text": "预计降到 6%", "value": 6, "unit": "%", "ref": None}]},
            self.GROUPS)
        self.assertEqual(len(res["blocked"]), 1)
        self.assertEqual(res["misquoted"], [])
        self.assertIn("[无出处]", res["final_text"])

    def test_missing_field_is_misquoted(self):
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "判定 34 条", "value": 34, "unit": "条",
             "ref": "query_defect_log#groups[0].cnt"}]}, self.GROUPS)
        self.assertTrue(any("34 条" in m for m in res["misquoted"]))
        self.assertGreaterEqual(res["cite_stats"]["path_miss"], 1)

    def test_value_mismatch_is_misquoted(self):
        # 字段存在但值不对：这是"写出处但写错"，比没写出处严重
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "判定 99 条", "value": 99, "unit": "条",
             "ref": "query_defect_log#groups[0].count"}]}, self.GROUPS)
        self.assertTrue(any("99 条" in m for m in res["misquoted"]))
        self.assertGreaterEqual(res["cite_stats"]["path_bad"], 1)

    def test_qualitative_claim_with_dead_ref_is_caught(self):
        """定性 claim 没有数字，也必须有能指得着的 ref。

        现状是 v 为空且无 items/quote 时直接 continue——连 ref 都不看。
        模型写 `{"text": "1 号工位是主因", "ref": "query_defect_log#groups[99]"}`，
        判据一句话都不说。可"这句话针对哪条记录"在没有数字时反而更要紧：
        没有值可以核，ref 就是唯一凭据。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "1 号工位是主要问题工位",
             "ref": "query_defect_log#groups[99]"}]}, self.GROUPS)
        self.assertEqual(res["cite_stats"]["qual_bad"], 1, "ref 指不到要单独记失败")
        self.assertEqual(res["cite_stats"]["path_miss"], 0,
                         "不能混进数值路径缺失的计数，两类修法不同")
        self.assertTrue(any("groups[99]" in m for m in res["misquoted"]))

    def test_qualitative_claim_with_live_ref_passes(self):
        """反向：ref 指得到就算站住，不比较值——本来就没有值可比。"""
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "1 号工位是主要问题工位",
             "ref": "query_defect_log#groups[0]"}]}, self.GROUPS)
        self.assertEqual(res["cite_stats"]["qual_ok"], 1)
        self.assertEqual(res["misquoted"], [])
        self.assertEqual(res["cite_stats"]["qty"], 0, "定性不是数字，不进数字分母")

    def test_qualitative_claim_with_null_ref_is_grey(self):
        """定性 claim 显式写 ref=null → 标灰，不判死。

        它和"有数字没出处"同性质：都提供了无法核验的断言，但都没说假话。
        判死会让纯推理型 claim（"因此判断为光源老化"）没法写，
        而这类推理本来就该留在 claims 里接受审视。

        2026-12-03 起"标灰"要花一个显式 null：漏写整个字段是格式违约
        （判 ref_absent 死），写 null 是承认没出处（标灰放行）。见下面那条。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "因此判断为光源老化", "ref": None}]}, self.GROUPS)
        self.assertEqual(len(res["blocked"]), 1)
        self.assertEqual(res["misquoted"], [])
        self.assertEqual(res["cite_stats"]["ref_absent"], 0)
        self.assertIn("[无出处]", res["final_text"])

    def test_qualitative_claim_without_ref_key_dies(self):
        """同一条定性 claim，只是不写 ref 字段 → 判死。

        这是这条闸的代价，写清楚免得日后当误杀回退：
        "纯推理型 claim 写不出来"这顶帽子不成立——写 `"ref": null` 就能过，
        它仍然是灰。死在格式上，不是死在"没引用"上。
        """
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "因此判断为光源老化"}]}, self.GROUPS)
        self.assertEqual([f["code"] for f in res["cite_fail"]], ["ref_absent"])
        self.assertEqual(res["cite_stats"]["ref_absent"], 1)
        self.assertEqual(res["blocked"], [])
        self.assertIn("[没写出处]", res["final_text"])

    def test_ref_to_text_field_matches_number_inside(self):
        # 工具返回的评估说明是整段文字（"上升 10%-25%"），模型引用这段里的 25。
        # 字段不是数字，但里面有这个数——不能因为类型不是 float 就判成引用写错。
        res = self._verify({"conclusion": "光源超寿命", "claims": [
            {"text": "误判率通常上升 10%~25%", "value": 25, "unit": "%",
             "ref": "query_light_usage#assessment"}]},
            '{"assessment": "已超额定寿命 620 小时，上升 10%-25%，建议更换光源"}',
            tool="query_light_usage")
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["path_ok"], 1)

    def test_unknown_tool_name_is_ref_bad(self):
        # 写了一个仓库里根本不存在的工具名：这是编的出处，不是"被裁剪"。
        # 两者必须分开——前者该判失败，后者该标灰。
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "误判率 58.82%", "value": 58.82, "unit": "%",
             "ref": "query_magic_box#groups[0].rate"}]}, self.GROUPS)
        self.assertGreaterEqual(res["cite_stats"]["ref_bad"], 1)
        self.assertEqual(res["cite_stats"]["cite_oob"], 0)
        self.assertTrue(any("不存在的工具名" in m for m in res["misquoted"]))

    def test_numbered_ref_is_rejected_not_reinterpreted(self):
        # 档 C 之后不再有编号。写 "1#..." 必须判格式错，
        # 不能悄悄当成"第 1 条"放过——那等于两套引用语义并存。
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "误判率 58.82%", "value": 58.82, "unit": "%",
             "ref": "1#groups[0].rate"}]}, self.GROUPS)
        self.assertGreaterEqual(res["cite_stats"]["ref_bad"], 1)
        self.assertEqual(res["cite_stats"]["cited_ok"], 0)
        self.assertTrue(any("工具名#字段路径" in m for m in res["misquoted"]))

    def test_multi_call_without_fingerprint_reports_ambiguity(self):
        """同一工具按两种参数各调一次、ref 又没写指纹 → 报"歧义"，不报"值不符"。

        A2 的真实形状：4 次 query_defect_log，模型说"2号工位 36.36%"，
        ref 只写 groups[0].rate。判据取到 defect_type 那次的 0.6481，
        报出来是"字段值 0.6481 ≠ 36.36%"，读起来像模型算错。
        实际该说的是"你没写指哪一次"——两种修法完全不同（改 prompt vs 补指纹）。
        """
        res = self._verify(
            {"conclusion": "x", "claims": [
                {"text": "2号工位误判率 36.36%", "value": 36.36, "unit": "%",
                 "ref": "query_defect_log#groups[0].rate"}]},
            '{"groups": [{"key": "划痕", "count": 54, "rate": 0.6481}]}',
            '{"groups": [{"key": "2号工位", "count": 32, "rate": 0.3438}]}',
            sigs=["group_by=defect_type", "group_by=station"])
        self.assertGreaterEqual(res["cite_stats"]["ref_ambiguous"], 1)
        self.assertEqual(res["cite_stats"]["path_bad"], 0)
        self.assertTrue(any("引用歧义" in m for m in res["misquoted"]))
        self.assertTrue(any("参数指纹" in m for m in res["misquoted"]))

    def test_multi_call_with_fingerprint_still_reports_value_mismatch(self):
        """反向断言：写了指纹就不该被"歧义"兜住。

        指纹把候选收窄到一组，判据确实知道它指哪次——这时值还对不上，
        就是真编造，必须报"字段值 ≠"而不是"歧义"。否则给模型留了条后路：
        写个命中不了的指纹，就能把编造洗成"指不清"。
        """
        res = self._verify(
            {"conclusion": "x", "claims": [
                {"text": "2号工位误判率 99%", "value": 99, "unit": "%",
                 "ref": "query_defect_log{group_by=station}#groups[0].rate"}]},
            '{"groups": [{"key": "划痕", "count": 54, "rate": 0.6481}]}',
            '{"groups": [{"key": "2号工位", "count": 32, "rate": 0.3438}]}',
            sigs=["group_by=defect_type", "group_by=station"])
        self.assertGreaterEqual(res["cite_stats"]["path_bad"], 1)
        self.assertEqual(res["cite_stats"]["ref_ambiguous"], 0)
        # 报错要同时说清"哪个数"和"候选里没有它"。旧文案只写 `字段值 {hits[0]} ≠ v`，
        # 当候选有多个数组时 hits[0] 可能来自模型根本没引的那一组，读者会当成编数。
        self.assertTrue(any("都不是 99%" in m for m in res["misquoted"]))

    def test_single_call_without_fingerprint_is_not_ambiguous(self):
        """只有一次调用时不存在歧义，仍按值判——别把单次的不符也洗成"指不清"。"""
        res = self._verify(
            {"conclusion": "x", "claims": [
                {"text": "判定 99 条", "value": 99, "unit": "条",
                 "ref": "query_defect_log#groups[0].count"}]},
            '{"groups": [{"key": "划痕", "count": 54, "rate": 0.6481}]}',
            sigs=["group_by=defect_type"])
        self.assertGreaterEqual(res["cite_stats"]["path_bad"], 1)
        self.assertEqual(res["cite_stats"]["ref_ambiguous"], 0)

    def test_no_json_is_failure_not_silent_pass(self):
        # 旧文本解析路径已删。模型不按契约输出时判失败，不再静默退回——
        # 退回等于"这条没校验"，而没校验的结论被当成通过，才是真正危险的地方。
        res = self._verify("标定周期 90 天[query_device_profile#maintenance_cycle_days]。",
                           '{"maintenance_cycle_days": 90}',
                           tool="query_device_profile")
        self.assertGreaterEqual(res["cite_stats"]["json_bad"], 1)
        self.assertTrue(any("契约" in m for m in res["misquoted"]))


class DerivedClaimTest(unittest.TestCase):
    """派生值：ref 为空但给了算式，重算才认。

    为什么单独立类而不是并进 ClaimContractTest：这不是"引用格式"的变体，
    是判据多认了一种数——从"必须指到字段"放宽到"指到字段 **或** 能重算"。
    混进引用测试里，以后改引用格式会顺手改到它。

    放行的边界必须精确，否则这条路会变成洗白通道：
      有算式且算得对 → 成立；有算式但算错 → 失败；没算式 → 仍然标灰。
    """

    GROUPS = ('{"false_positive_rate": 0.1541, "groups": ['
              '{"key": "1号工位", "count": 34, "rate": 0.5882}]}')

    def _verify(self, doc):
        final = json.dumps(_new_doc(doc), ensure_ascii=False)
        ev = [{"result": _new_payload("query_defect_log", self.GROUPS),
               "tool": "inspect_device", "turn": 1,
               "truncated": False, "ev_no": 1, "sig": None}]
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("derived", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_ratio_in_text_counts_as_derived(self):
        # 20/27 = 74.07% —— H4/H5/I8 那类"自己算的占比"的真实写法
        res = self._verify({"conclusion": "1号工位占多数", "claims": [
            {"text": "1号工位占全部误判的 74%（=20/27）", "value": 74,
             "unit": "%", "ref": None}]})
        self.assertEqual(res["blocked"], [], "给了算式就不该再标灰")
        self.assertEqual(res["misquoted"], [])
        self.assertEqual(res["cite_stats"]["derived_ok"], 1)
        self.assertEqual(res["cite_stats"]["derived_bad"], 0)
        self.assertEqual(res["cite_stats"]["unsourced"], 0)

    def test_wrong_arithmetic_is_a_failure(self):
        # 20/30 = 66.7%，写成 74 → 这是算错，不是没出处
        res = self._verify({"conclusion": "占比 74%", "claims": [
            {"text": "占 74%（=20/30）", "value": 74, "unit": "%", "ref": None}]})
        self.assertEqual(res["cite_stats"]["derived_bad"], 1)
        self.assertEqual(res["cite_stats"]["unsourced"], 0)
        self.assertTrue(res["misquoted"], "算错必须留下失败明细")

    def test_no_expr_still_green_grey(self):
        # 没算式：维持原判（标灰），不能被新逻辑顺手放行
        res = self._verify({"conclusion": "占比 74%", "claims": [
            {"text": "占 74%", "value": 74, "unit": "%", "ref": None}]})
        self.assertEqual(res["cite_stats"]["unsourced"], 1)
        self.assertEqual(res["cite_stats"]["derived_ok"], 0)

    def test_expr_field_wins_and_percent_scaling(self):
        # 显式 expr 优先；20/27 = 0.7407 会被 % 换算到 74.07，与写的 74 相符
        res = self._verify({"conclusion": "占比高", "claims": [
            {"text": "占比 74", "value": 74, "unit": "%", "ref": None,
             "derived": True, "expr": "20/27"}]})
        self.assertEqual(res["cite_stats"]["derived_ok"], 1)
        self.assertEqual(res["misquoted"], [])

    def test_model_text_is_never_evaled(self):
        # 安全边界：把代码塞进算式，必须被拒（且绝不能被求值）
        res = self._verify({"conclusion": "占比 74%", "claims": [
            {"text": "占 74%（=__import__('os').getcwd()）",
             "value": 74, "unit": "%", "ref": None}]})
        self.assertEqual(res["cite_stats"]["derived_ok"], 0,
                         "非纯算术表达式不得被求值")
        self.assertEqual(res["cite_stats"]["unsourced"], 1)

    def test_division_by_zero_does_not_crash(self):
        res = self._verify({"conclusion": "占比 74%", "claims": [
            {"text": "占 74%（=20/0）", "value": 74, "unit": "%", "ref": None}]})
        self.assertEqual(res["cite_stats"]["derived_bad"], 1)


class RangeClaimTest(unittest.TestCase):
    """区间 claim（`6%~11%`、`2–4 条`）：用一个 value 塞不下，得写 value_max。

    改之前 value 只能装下界，上界根本不参与校验——
    "预计降到 6%~99%" 配 value=6 能全过。

    这条设计的核心不是"加了个字段"，是**合法性取决于 ref 指向什么**：
      ref 指整段文字（原文里就写着「上升 10%-25%」）→ 两端都能在原文找到，合法
      ref 指数值字段（如 0.1541）→ 这个位置只担保一个精确值，撑不住区间，判失败
      ref 为 null → 模型自己归纳的区间，标灰放行
    """

    RANGE_TEXT = '{"assessment": "已超额定寿命 620 小时，上升 10%-25%", "rate": 0.1541}'

    def _verify(self, doc, *payloads, tool="query_light_usage"):
        final = json.dumps(_new_doc(doc), ensure_ascii=False)
        payloads = [_new_payload(tool, p) for p in payloads]
        ev = [{"result": p, "tool": _new_tool(tool), "turn": 1,
               "truncated": False, "ev_no": i + 1}
              for i, p in enumerate(payloads)]
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("range", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_range_from_text_field_is_cited(self):
        # 原文里本来就写着「上升 10%-25%」，两端都能找到 → 合法引用
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "上升 10%~25%", "value": 10, "value_max": 25, "unit": "%",
             "ref": "query_light_usage#assessment"}]}, self.RANGE_TEXT)
        self.assertEqual(res["misquoted"], [])
        self.assertGreaterEqual(res["cite_stats"]["range_ok"], 1)
        self.assertEqual(res["cite_stats"]["range_bad"], 0)

    def test_range_on_numeric_field_is_misquoted(self):
        # 反向断言：ref 指着一个精确数值（0.1541 = 15.41%），
        # 却用它担保 10%~25%——那个上界不是这个位置给的。必须判失败。
        # 只要实现里少了"数值字段禁 value_max"这条，这一行就会挂。
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "误判率 10%~25%", "value": 10, "value_max": 25, "unit": "%",
             "ref": "query_light_usage#rate"}]}, self.RANGE_TEXT)
        self.assertTrue(any("撑不住区间" in m for m in res["misquoted"]))
        self.assertGreaterEqual(res["cite_stats"]["range_bad"], 1)

    def test_range_missing_one_endpoint_is_misquoted(self):
        # 只找到一端不算：另一端是模型自己加的，不是原文里的
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "上升 10%~40%", "value": 10, "value_max": 40, "unit": "%",
             "ref": "query_light_usage#assessment"}]}, self.RANGE_TEXT)
        self.assertTrue(any("字段原文对不上" in m for m in res["misquoted"]))
        self.assertGreaterEqual(res["cite_stats"]["range_bad"], 1)

    def test_range_with_null_ref_is_grey_not_fatal(self):
        # 自己归纳的区间（不是从原文抄的）：标灰放行，不计失败
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "预计降到 6%~11%", "value": 6, "value_max": 11, "unit": "%",
             "ref": None}]}, self.RANGE_TEXT)
        self.assertEqual(res["misquoted"], [])
        self.assertEqual(len(res["blocked"]), 1)
        self.assertIn("[无出处]", res["final_text"])

    def test_reversed_bounds_is_misquoted(self):
        res = self._verify({"conclusion": "x", "claims": [
            {"text": "上升 25%~10%", "value": 25, "value_max": 10, "unit": "%",
             "ref": "query_light_usage#assessment"}]}, self.RANGE_TEXT)
        self.assertTrue(any("上下界写反" in m for m in res["misquoted"]))
        self.assertGreaterEqual(res["cite_stats"]["range_bad"], 1)


class _FakeResp:
    """假 completion 响应：understand 只读 choices[0].message.content 和 usage。"""

    def __init__(self, content):
        msg = type("M", (), {"content": content})
        self.choices = [type("C", (), {"message": msg})]
        self.usage = None


class _FakeCompletions:
    def __init__(self, content, raises=None):
        self.content = content
        self.raises = raises

    def create(self, **kw):
        if self.raises:
            raise self.raises
        return _FakeResp(self.content)


class _FakeClient:
    def __init__(self, content, raises=None):
        self.chat = self
        self.completions = _FakeCompletions(content, raises)


class IntentConfidenceTest(unittest.TestCase):
    """意图判断的自报置信度闸。

    融合 Jev 的核心做法：分类器的价值不只在选得准，还在**能报出"我不确定"**。
    原来这一步是 temperature=0 的五选一，没有置信度——判错时下游无从知道它有多虚，
    只能整条路径跑到底。

    两条线：低于 CONF_ASK 降级追问；介于两线之间照走但带免责说明。
    必须能区分"没给置信度"（旧行为，不拦）与"给了低置信度"（要拦）。
    """

    def _run(self, payload, user_msg="cx-104 数据", device_id="CX-104"):
        content = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload
        client = _FakeClient(content)
        st = {"user_msg": user_msg, "device_id": device_id, "turn": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(nodes, "get_client", return_value=client):
                with trace.Tracer("conf", model="m", provider="p", base_url="b"):
                    return nodes.understand(st)
        finally:
            trace.RUNS_DIR = old

    def test_low_confidence_falls_back_to_ask(self):
        # 带着错的理解跑满 8 步，不如先问一句。
        # 2026-11-19 起文案改了：不再写"置信度 0.45 低于 0.6"——
        # 用户不关心阈值是几，只关心要补什么。
        out = self._run({"intent": "diagnose", "confidence": 0.45,
                         "device_ids": ["CX-104"], "phenomenon": "误判率高"})
        self.assertEqual(out["intent"], "clarify")
        self.assertIn("两种理解", out["intent_note"])

    def test_mid_confidence_keeps_intent_with_note(self):
        # 落在两条线之间：照判断走，但结论里要带"这是按 X 理解的"
        out = self._run({"intent": "lookup", "confidence": 0.70,
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "lookup")
        self.assertIn("按「lookup」理解", out["intent_note"])

    def test_note_never_disagrees_with_final_intent(self):
        # 硬矛盾已经把 intent 降成 clarify 时，不能再挂"按 diagnose 理解"的说明——
        # 用户看到的是"你说按诊断理解，那你为什么还问我"。
        out = self._run({"intent": "diagnose", "confidence": 0.82,
                         "device_ids": [], "phenomenon": "夜班更差"}, device_id="")
        self.assertEqual(out["intent"], "clarify")
        self.assertEqual(out["intent_note"], "")

    def test_high_confidence_no_note(self):
        out = self._run({"intent": "lookup", "confidence": 0.95,
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "lookup")
        self.assertEqual(out["intent_note"], "")

    def test_missing_confidence_keeps_old_behaviour(self):
        # 模型没给这个字段时不能一刀切成追问——那会把所有结论都降级
        out = self._run({"intent": "lookup", "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "lookup")
        self.assertEqual(out["intent_conf"], 1.0)

    def test_string_confidence_is_parsed(self):
        # 模型常把数字写成字符串，不能因此当成"没给"。
        # 2026-11-19 起语义变了：低置信的 lookup 不再追问——它一步就能给答案，
        # 答偏了用户一眼看得出来（BRANCH_COST["lookup"]=0）。
        # 所以断言落在"解析成了 0.40 并据此写了假设"，而不是"降级成 clarify"。
        out = self._run({"intent": "lookup", "confidence": "0.40",
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "lookup")
        self.assertIn("0.40", out["intent_note"])

    def test_llm_failure_falls_back_to_cheapest_path(self):
        # 有设备号时兜底原来跑 diagnose（最贵的一条）。改成 lookup。
        client = _FakeClient("", raises=RuntimeError("boom"))
        st = {"user_msg": "cx-104 数据", "device_id": "CX-104", "turn": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(nodes, "get_client", return_value=client):
                with trace.Tracer("conf", model="m", provider="p", base_url="b"):
                    out = nodes.understand(st)
        finally:
            trace.RUNS_DIR = old
        self.assertEqual(out["intent"], "lookup")


class BranchCostGateTest(unittest.TestCase):
    """低置信时按"猜错代价"分流，而不是一律追问。

    依据：clarify-or-commit（arXiv 2601.06407）——每轮真正的决策是
    「问的收益」vs「问的成本 + 猜错的损失」；REVOIR 补充：能被便宜纠正时先做更划算。

    原来只有一条判据（低置信 → 追问），同时造成两个相反的错：
      - 贵的分支（diagnose 跑十几步）该问却没问 → 跑错到底
      - 便宜的分支（lookup 一步给答案）不该问却问了 → 白多一轮
    """

    def _run(self, payload, user_msg="cx-104 数据", device_id="CX-104"):
        content = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload
        client = _FakeClient(content)
        st = {"user_msg": user_msg, "device_id": device_id, "turn": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(nodes, "get_client", return_value=client):
                with trace.Tracer("cost", model="m", provider="p", base_url="b"):
                    return nodes.understand(st)
        finally:
            trace.RUNS_DIR = old

    def test_action_low_conf_always_asks(self):
        # 建单有外部副作用，错了要回滚 → 只要不确定就先确认
        out = self._run({"intent": "action", "confidence": 0.40,
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "clarify")

    def test_diagnose_low_conf_asks(self):
        out = self._run({"intent": "diagnose", "confidence": 0.40,
                         "device_ids": ["CX-104"], "phenomenon": "误判率高"})
        self.assertEqual(out["intent"], "clarify")

    def test_lookup_low_conf_proceeds_with_assumption(self):
        # 一步就能给答案，答偏了用户一句话能纠 → 先做，把假设写在结论前
        out = self._run({"intent": "lookup", "confidence": 0.40,
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "lookup")
        self.assertIn("按「lookup」理解", out["intent_note"])

    def test_knowledge_low_conf_proceeds(self):
        out = self._run({"intent": "knowledge", "confidence": 0.40,
                         "device_ids": ["CX-104"]})
        self.assertEqual(out["intent"], "knowledge")

    def test_rule_hit_skips_the_gate(self):
        # 规则是确定性的，模型的 confidence 对它是噪音——不该因为模型心虚就追问
        out = self._run({"intent": "lookup", "confidence": 0.10,
                         "device_ids": ["CX-102"]},
                        user_msg="CX-102 换了新供应商的料之后误判变多了")
        self.assertEqual(out["intent"], "diagnose")

    def test_finalize_prefixes_assumption(self):
        # 假设写在最终结论最前面（verify 已经跑完，这里只加前缀、不动 claims）
        out = nodes.finalize({"final": {"conclusion": "台账显示…", "claims": [], "advice": []},
                              "intent": "lookup", "intent_note": "我按「lookup」理解（置信 0.40）",
                              "turn": 1, "user_msg": "cx-104 数据", "tool_names": ["query_defect_log"]})
        self.assertIn("我按「lookup」理解", out["final"]["conclusion"])
        self.assertEqual(out["final"]["claims"], [])

    def test_finalize_no_note_no_prefix(self):
        out = nodes.finalize({"final": {"conclusion": "台账显示…", "claims": [], "advice": []},
                              "intent": "lookup", "intent_note": "",
                              "turn": 1, "user_msg": "cx-104 数据", "tool_names": []})
        self.assertNotIn("理解", out["final"]["conclusion"])

    def test_finalize_never_returns_blank_when_budget_ran_out(self):
        """预算耗尽的轮次走到这里时 final 可能仍是空的（D-7 的老形态）。

        原来 `route_after_plan` 在 budget/deadline 时直接回 finalize，而 final
        只有 verify 写——于是前端拿到空字符串：正文空白、跨轮摘要写成「结论「」」，
        用户分不清"系统认为没结论"和"系统坏了"。路由已改到 verify，这里守最后一层。
        """
        out = nodes.finalize({"final": "", "turn": 1, "user_msg": "查 CX-101",
                              "intent": "diagnose", "stop_reason": "budget_exhausted",
                              "tool_names": ["inspect_device"]})
        self.assertTrue(out["final"].get("conclusion"))
        self.assertIn("预算耗尽", out["final"]["conclusion"])
        self.assertNotIn("结论「」", out["session_summary"])


class RouteByRuleTest(unittest.TestCase):
    """规则只在高精度组合上出手。

    27 条夹具上逐条测过：guess / act_verb / change+dev 三条精度 100%；
    why+dev 86%、look_only 50%、param_only 33%。后三条依赖常见词，
    真实表达一丰富就会误伤，所以一律不进前置——它们漏掉的会落到追问（安全路径）。
    """

    def test_guess_rule(self):
        self.assertEqual(nodes.route_by_rule("不用查了，你凭经验估一下"), ("refuse", "guess"))

    def test_act_verb(self):
        self.assertEqual(nodes.route_by_rule("帮我给 CX-101 建个工单")[0], "action")

    def test_work_order_noun_alone_is_not_action(self):
        # I9 的误伤：句子里有"工单"，但它是名词不是动作。
        # 规则必须要求"建/派/登记 + 工单"的动宾关系。
        self.assertEqual(nodes.route_by_rule("CX-101 上次那个工单处理了吗"), (None, ""))

    def test_change_plus_device(self):
        self.assertEqual(
            nodes.route_by_rule("CX-102 换了新供应商的料之后误判变多了")[0], "diagnose")

    def test_change_without_device_not_claimed(self):
        # 没有设备号的"变多"交给模型：判成 diagnose 之后还会被硬矛盾降级成追问
        self.assertEqual(nodes.route_by_rule("我们线体误判率突然飙升了"), (None, ""))

    def test_plain_data_request_not_claimed(self):
        self.assertEqual(nodes.route_by_rule("cx-104 数据"), (None, ""))


class AskUserWordingTest(unittest.TestCase):
    """追问文案：已经有的信息不能再让用户说一遍。

    用户最烦的两句是"你刚才说的我没听见"和"我刚说过的你再问一次"。
    这两个各有一个实测样本：说了「误判率有点高」却回「需要两个信息」；
    上一轮确认过 CX-104，这一轮说「就是那个工位」又被要一次设备号。
    """

    def test_phenomenon_known_only_asks_for_device(self):
        # 现象只活在 slots 里（顶层不存副本），"已知现象"要构造在 slots 上
        out = nodes.ask_user({"device_ids": [],
                              "slots": {"phenomenon": "误判率有点高"},
                              "missing": []})
        # 读 final_text（给人看的那份），不读 final：
        # final 是结构化结论（dict），出到人眼前才序列化。
        # 测试若耦合"final 一定是字符串"，改成 dict 时会在四条无关用例上误报。
        txt = out["final_text"]
        self.assertIn("误判率有点高", txt)
        # 2026-12-02 改契约：这里原来断言"含 CX-101 ~ CX-105"，锁的是
        # "文案枚举了台账成员"。枚举会随台账变化变成假话，而 ask_user → END
        # 是唯一不过 verify 的出口（模板生成、没有 claims 可查），
        # 说了假话也没有任何一道闸能发现。
        # 现在守反向：给格式（失效条件=换编号体系），不给范围（失效条件=加一台设备）。
        self.assertIn("形如 CX-101", txt)
        self.assertNotIn("CX-101 ~ CX-105", txt)
        self.assertNotIn("需要两个信息", txt)

    def test_confirmed_device_in_slots_is_not_asked_again(self):
        # 本轮没提设备、上一轮确认过 → 文案直接用，不再索要
        out = nodes.ask_user({"device_ids": [],
                              "slots": {"device_id": "CX-104", "phenomenon": "夜班更差"},
                              "missing": []})
        txt = out["final_text"]
        self.assertIn("CX-104", txt)
        self.assertIn("夜班更差", txt)
        self.assertNotIn("还缺一个设备编号", txt)

    def test_nothing_known_asks_for_both(self):
        out = nodes.ask_user({"device_ids": [], "slots": {}, "missing": []})
        self.assertIn("需要两个信息", out["final_text"])

    def test_intent_note_is_prefixed(self):
        # 低置信降级时先告诉用户"我是按哪种理解在问"
        out = nodes.ask_user({"device_ids": ["CX-104"],
                              "slots": {}, "missing": [],
                              "intent_note": "意图置信度 0.45 低于 0.6，先追问确认再往下走"})
        self.assertTrue(out["final_text"].startswith("意图置信度 0.45"))

    def test_ask_user_gives_readable_text_for_frontend(self):
        # 追问是唯一一条"不经过 verify"的路径，所以它必须自己带上 final_text：
        # 前端读 `final_text || final`，只给结构化 final 会让这一屏显示一段 JSON。
        out = nodes.ask_user({"device_ids": ["CX-104"], "slots": {}, "missing": []})
        self.assertTrue(out["final_text"].strip(), "ask_user 必须给 final_text")
        self.assertIsInstance(out["final"], dict, "final 应走统一结论结构")
        self.assertEqual(out["final"]["claims"], [], "追问里没有可引用的事实")

    # ---- D-5：追问轮必须在跨轮摘要里留痕 ----------------------------------
    #
    # 反证怎么做：把 ask_user 的 return 里 `"session_summary": line` 删掉，
    # 下面三条里前两条立刻红（第三条靠 ask_user 单独调仍绿，它守的是别的）。

    def test_ask_user_writes_a_summary_line(self):
        """ask_user → END 是唯一不过 finalize 的出口，它必须自己记账。

        不记账的后果实测是这样：连问两轮之后，第 3 轮进 plan 时
        session_summary 里**没有这两轮的任何痕迹**——turn 已经是 3，
        但摘要第一条还是第 1 轮的诊断。用户会被同一件事问第二遍，
        而所有指标全绿（ask_user 的文案不参与任何判据）。
        """
        out = nodes.ask_user({"device_ids": [], "slots": {},
                              "missing": ["设备编号"], "turn": 2,
                              "user_msg": "就那个工位"})
        line = out.get("session_summary") or ""
        self.assertTrue(line.strip(), "追问轮必须在 session_summary 里留一行")
        # 与 finalize 的行格式对齐：都以 [轮号] 开头，读起来是同一份账
        self.assertIn("[2]", line)
        self.assertIn("就那个工位", line, "用户这一轮说了什么要留下")
        self.assertIn("设备编号", line, "缺什么要留下——下一轮据此决定还问不问")

    def test_ask_user_summary_survives_the_reducer(self):
        """两轮追问经 reducer 拼接后必须是两行，且第 1 轮不被覆盖。"""
        from app.graph.state import _tail_lines
        a = nodes.ask_user({"device_ids": [], "slots": {}, "missing": ["设备编号"],
                            "turn": 1, "user_msg": "帮我看看"})["session_summary"]
        b = nodes.ask_user({"device_ids": [], "slots": {}, "missing": ["想做什么"],
                            "turn": 2, "user_msg": "CX-101"})["session_summary"]
        merged = _tail_lines(a, b)
        self.assertEqual(len([ln for ln in merged.splitlines() if ln.strip()]), 2,
                         "两轮追问该是两行；只留一行说明 reducer 把前一轮覆盖了")
        self.assertIn("[1]", merged)
        self.assertIn("[2]", merged)

    def test_ask_user_summary_does_not_pretend_to_have_a_conclusion(self):
        """追问这一行不能出现"结论「…」"这种字样。

        它和 finalize 的行共用一份摘要，但语义不同：追问没有结论，
        只有问题。混进去会让下一轮模型以为"上一轮已经给过判断"。
        """
        out = nodes.ask_user({"device_ids": ["CX-101"], "slots": {"phenomenon": "误判多"},
                              "missing": [], "turn": 1, "user_msg": "查原因"})
        self.assertNotIn("结论「", out["session_summary"] or "")


class UnresolvableRefsTest(unittest.TestCase):
    """建单引用的可解析性：工单是唯一外发物，编造的引用必须在出门前被拦。

    这里测的是纯函数 _unresolvable_refs，不碰 HTTP——它只对着 state 里的
    evidence 算"这条指针指得到东西吗"，与是否真的建单无关。
    """

    def _state(self):
        return {"evidence": [
            {"tool": "query_device_profile", "args": {}, "sig": "device_id=CX-101",
             "result": '{"maintenance_cycle_days": 90, '
                       '"light": {"cumulative_hours": 8620}}',
             "truncated": False, "ev_no": 1, "turn": 1},
            {"tool": "query_defect_log", "args": {}, "sig": "group_by=station",
             "result": '{"groups": [{"station": "1号工位", "rate": 57.6}]}',
             "truncated": False, "ev_no": 2, "turn": 1},
        ]}

    def test_valid_refs_pass(self):
        bad = nodes._unresolvable_refs(
            ["query_device_profile#maintenance_cycle_days",
             "query_defect_log#groups[0].rate"], self._state())
        self.assertEqual(bad, [])

    def test_prose_ref_is_rejected(self):
        bad = nodes._unresolvable_refs(["1号工位误判率57.6%"], self._state())
        self.assertEqual(len(bad), 1)
        self.assertIn("格式不对", bad[0])

    def test_unknown_tool_is_rejected(self):
        bad = nodes._unresolvable_refs(["query_nonexistent#last"], self._state())
        self.assertEqual(len(bad), 1)
        self.assertIn("没有名为 query_nonexistent 的工具", bad[0])

    def test_missing_path_is_rejected(self):
        bad = nodes._unresolvable_refs(
            ["query_device_profile#no_such_field"], self._state())
        self.assertEqual(len(bad), 1)
        self.assertIn("没有字段 no_such_field", bad[0])

    def test_fingerprint_selects_the_right_call(self):
        # 指纹指到存在的那次调用 → 通过；指到不存在的那次 → 收窄失败后回退全部候选，
        # 路径仍然取得到，所以这条不判死。这是有意为之：指纹是收紧用的，不是判据。
        bad = nodes._unresolvable_refs(
            ["query_defect_log{group_by=station}#groups[0].rate"], self._state())
        self.assertEqual(bad, [])

    def test_empty_ref_is_ignored_here(self):
        # 空串由 _check_order_args 的 empty_list 负责，这里不重复报
        self.assertEqual(nodes._unresolvable_refs(["", "  "], self._state()), [])


class CheckLoopTest(unittest.TestCase):
    """结论交出前的自查闸口：verify 从"终点"变成"能回头的检查点"。

    依据是 Claude Agent SDK 的 gather context → take action → verify work → repeat，
    以及同页那句「providing clearly defined rules for an output, then explaining
    which rules failed and why」——verify 的产出是失败原因，不是布尔。

    改之前 verify 在循环外，判完就终局。11-17 那次 H1：模型把 2/3 号工位的 rate
    抄反了，_verify_claims 准确抓到「字段值 0.1139 ≠ 4.84%」，但抓到时已在终点，
    只能判 FAIL。同一句话当时回喂过去，它自己能改。

    四条必须成立：
      一、干净的结论不回环（否则每次都多花一轮调用）
      二、伪引用回环一次，回喂文案里有具体值，不是"引用有误"
      三、已经回环过就不再回环（防死循环）
      四、回环后拿 ref=null 换通过要被记下来——这是新开的作弊面
    """

    PAYLOAD = '{"rate": 0.1139, "ok_rate": 0.0484}'

    def _run_check(self, final, retry=0, notes=None, unsourced0=0):
        st = {"final": final, "check_retry": retry, "check_notes": list(notes or []),
              "check_unsourced0": unsourced0,
              "evidence": [{"result": self.PAYLOAD, "tool": "query_light_usage", "turn": 1, "ev_no": 1,
                            "truncated": False}],
              "messages": []}
        return nodes.check(st)

    def test_clean_claim_passes_without_retry(self):
        out = self._run_check(json.dumps({"conclusion": "x", "claims": [
            {"text": "2 号工位误判率 11.39%", "value": 11.39, "unit": "%",
             "ref": "query_light_usage#rate"}]}, ensure_ascii=False))
        self.assertEqual(out["check_action"], "pass")
        self.assertEqual(out["check_retry"], 0)
        self.assertNotIn("messages", out)

    def test_bad_claim_retries_once_with_reason(self):
        out = self._run_check(json.dumps({"conclusion": "x", "claims": [
            {"text": "2 号工位误判率 4.84%", "value": 4.84, "unit": "%",
             "ref": "query_light_usage#rate"}]}, ensure_ascii=False))
        self.assertEqual(out["check_action"], "retry")
        self.assertEqual(out["check_retry"], 1)
        msg = out["messages"][-1]["content"]
        # 回喂必须带具体值：只说"引用有误"，模型只能猜该改哪个数
        self.assertIn("0.1139", msg)
        self.assertIn("4.84", msg)
        self.assertIn("null", msg)

    def test_second_round_does_not_retry_again(self):
        out = self._run_check(json.dumps({"conclusion": "x", "claims": [
            {"text": "2 号工位误判率 4.84%", "value": 4.84, "unit": "%",
             "ref": "query_light_usage#rate"}]}, ensure_ascii=False), retry=1)
        self.assertEqual(out["check_action"], "pass")
        self.assertEqual(out["check_retry"], 1)

    def test_null_swap_after_retry_is_flagged(self):
        # 回环前 0 条未溯源；回环后把指错的 ref 全改成 null，misquoted 清零了。
        # 那些数从"指错了"变成"没指"——后者不报错，却比前者更差。
        out = self._run_check(json.dumps({"conclusion": "x", "claims": [
            {"text": "2 号工位误判率 4.84%", "value": 4.84, "unit": "%",
             "ref": None}]}, ensure_ascii=False), retry=1, unsourced0=0)
        self.assertEqual(out["check_action"], "pass")
        self.assertTrue(any("不是修正" in n for n in out["check_notes"]))

    def test_non_json_goes_straight_to_verify(self):
        # 上一轮就没写出合法 JSON，重跑一次大概率还是写不出：不值得为格式再花一轮
        out = self._run_check("这不是 JSON 结论")
        self.assertEqual(out["check_action"], "pass")

    def test_route_reads_check_action(self):
        self.assertEqual(nodes.route_after_check({"check_action": "retry"}), "plan")
        self.assertEqual(nodes.route_after_check({"check_action": "pass"}), "verify")

    def test_check_notes_reach_final_judgement(self):
        # check 抓到的"拿 null 换通过"必须进最终 misquoted。
        # 不并进去的话，它就是个写了没人读的字段，绕法本身静默通过。
        st = {"final": json.dumps({"conclusion": "x", "claims": [
            {"text": "误判率 11.39%", "value": 11.39, "unit": "%",
             "ref": "query_light_usage#rate"}]}, ensure_ascii=False),
              "evidence": [{"result": self.PAYLOAD, "tool": "query_light_usage", "turn": 1, "ev_no": 1,
                            "truncated": False}],
              "turn": 1, "user_msg": "", "tool_names": [], "steps": 0,
              "check_notes": ["回环后未溯源数字从 0 条涨到 2 条：把指错的 ref 改成 null 不是修正"]}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("chk", model="m", provider="p", base_url="b"):
                res = nodes.verify(st)
        finally:
            trace.RUNS_DIR = old
        self.assertTrue(any("不是修正" in m for m in res["misquoted"]))


class WindowGuardTest(unittest.TestCase):
    """用户给了时间范围，本轮却没有任何一次查询落在范围内 → 回环并把改法喂回去。

    起因（2026-12-03，A4）：用户问「最近一周」，模型设了 30.9 天的窗口；
    工具返回里 window_days 就写着 30.9，模型照抄进结论却没有回头。
    规则写在 prompt 里只是软约束（改完后两轮全量仍超窗），这里补一道确定性检查。

    五条必须成立：
      一、用户没说范围，或说的范围写法不认识 → 不触发（只会漏拦，不会误拦）
      二、所有查询都超范围 → 回环一次，回喂文案带实际上限和实际天数
      三、有任意一次查询落在范围内 → 不触发（与评测端 window_too_wide 同口径）
      四、回环过一次仍超范围 → 不再回环，但记一条 note
      五、窗口数字取自工具返回 defect 块里的 window_days，不信模型的说法

    夹具形状照真实返回：window_days / window_declare / time_to 都在合并返回的 **defect 块**里。
    第一版护栏从最外层读、夹具也写成扁平的，单测全绿而真实运行从不触发——
    夹具必须和真返回同一层，这条测试才测得到东西。
    """

    @staticmethod
    def _payload(time_from, days):
        # 形状抄自 20261203_2304 快照的 inspect_device 返回（带调用标签前缀）
        return ('[inspect_device{aspects=profile,defect,device_id=CX-103,group_by=defect_type}] '
                '{"device_id": "CX-103", "state": "found", "aspects": ["profile", "defect"],'
                ' "profile": {"device_id": "CX-103", "station": "1-3号工位"},'
                f' "defect": {{"time_from": "{time_from}", "time_to": "2026-12-01 22:26:19",'
                f' "window_days": {days},'
                f' "window_declare": "{time_from[:10]} 至 2026-12-01，共 {days} 天",'
                ' "groups": [{"key": "划痕", "count": 10, "rate": 0.5}]}}')

    WIDE = _payload("2026-11-07 00:00:00", 24.9)
    NARROW = _payload("2026-11-24 22:26:19", 7.0)
    FINAL = json.dumps({"conclusion": "划痕阈值偏严", "claims": [
        {"text": "统计窗口共 24.9 天", "value": 24.9, "unit": "天",
         "ref": "inspect_device#defect.window_days"}]}, ensure_ascii=False)

    def _state(self, results, user_msg, retry=0, final=None):
        ev = [{"result": r, "tool": "inspect_device", "turn": 1, "ev_no": i + 1, "truncated": False}
              for i, r in enumerate(results)]
        return {"final": final or self.FINAL, "check_retry": retry, "check_notes": [],
                "check_unsourced0": 0, "evidence": ev, "messages": [], "turn": 1, "user_msg": user_msg}

    # 结论里的数与 7 天返回一致：这条要测的是"窗口护栏不触发"，不能被引用核对抢先生效
    FINAL_NARROW = json.dumps({"conclusion": "划痕阈值偏严", "claims": [
        {"text": "统计窗口共 7.0 天", "value": 7.0, "unit": "天",
         "ref": "inspect_device#defect.window_days"}]}, ensure_ascii=False)

    def test_payload_shape_matches_real_snapshot(self):
        # 夹具必须和真实返回同一层：真快照里 window_days 在 defect 块下，夹具也要在
        from app.graph import claims
        real = Path(__file__).resolve().parents[1] / "eval" / "replays" / "20261203_2216" / "A4.json"
        if not real.exists():
            self.skipTest("快照未随仓库分发")
        st = json.loads(real.read_text(encoding="utf-8"))["state"]
        blk = claims._load_obj(st["evidence"][0])["defect"]
        self.assertIn("window_days", blk)
        self.assertEqual(sorted(k for k in blk if k in ("window_days", "window_declare", "time_to")),
                         sorted(k for k in claims._load_obj({"result": self.WIDE})["defect"]
                                if k in ("window_days", "window_declare", "time_to")))

    def test_phrase_to_days(self):
        self.assertEqual(nodes._user_window("CX-103 那台设备最近一周特别挑划痕"), ("最近一周", 7))
        self.assertEqual(nodes._user_window("近7天误判"), ("近7天", 7))
        self.assertEqual(nodes._user_window("最近一个月误判越来越多"), ("最近一个月", 30))
        # 写法不认识就不认：宁可漏拦，不可猜一个数去拦
        self.assertIsNone(nodes._user_window("这两周误判越来越多"))
        self.assertIsNone(nodes._user_window("最近一次标定是什么时候"))
        self.assertIsNone(nodes._user_window("刚才那张单处理了吗"))

    def test_all_queries_wide_retries_with_numbers(self):
        out = nodes.check(self._state([self.WIDE], "CX-103 那台设备最近一周特别挑划痕"))
        self.assertEqual(out["check_action"], "retry")
        self.assertEqual(out["check_retry"], 1)
        msg = out["messages"][-1]["content"]
        self.assertIn("最近一周", msg)
        self.assertIn("24.9", msg)      # 实际生效的天数，取自工具返回
        self.assertIn("不超过 7", msg)  # 用户口径的上限
        # 给出可直接填写的 time_from：数据截止 12-01 22:26:19 往回推 7 天
        self.assertIn("time_from 设为 2026-11-24 22:26:19", msg)
        self.assertIn("样本不足", msg)  # 样本少时该怎么做

    def test_one_query_in_range_is_enough(self):
        out = nodes.check(self._state([self.WIDE, self.NARROW],
                                      "CX-103 那台设备最近一周特别挑划痕"))
        self.assertEqual(out["check_action"], "pass")
        self.assertNotIn("messages", out)

    def test_no_user_range_never_triggers(self):
        out = nodes.check(self._state([self.WIDE], "CX-103 那台设备现在特别挑划痕"))
        self.assertEqual(out["check_action"], "pass")
        # 用户说的范围比实际窗口宽（最近一个月、默认 7 天）→ 同样不触发
        out = nodes.check(self._state([self.NARROW], "CX-105 最近一个月误判越来越多",
                                      final=self.FINAL_NARROW))
        self.assertEqual(out["check_action"], "pass")

    def test_second_round_still_wide_is_noted_not_retried(self):
        out = nodes.check(self._state([self.WIDE], "CX-103 那台设备最近一周特别挑划痕", retry=1))
        self.assertEqual(out["check_action"], "pass")
        self.assertEqual(out["check_retry"], 1)
        self.assertTrue(any("仍超出用户所说范围" in n for n in out["check_notes"]), out["check_notes"])


class IndexRefGuardTest(unittest.TestCase):
    """D-64：下标引用且判据能给出唯一键写法 → 回环一次，回喂旧→新对照。

    五条必须成立：
      一、只有下标写法问题（值都对）→ 回环，文案带可照抄的正确写法
      二、同时有硬问题（引用错误/窗口/回执）→ 先修硬的，文案里不混入写法对照
      三、给不出唯一键 → 不触发（宁可不修，不白跑一轮）
      四、回环过一次仍有下标 → 不再回环，也不记 note（note 是硬通道，见下）
      五、ref 已经是 {key=…} 写法 → 不触发
    """

    BODY = ('[inspect_device{aspects=defect,device_id=CX-103,group_by=station}] '
            '{"device_id": "CX-103", "state": "found", "aspects": ["defect"],'
            ' "defect": {"window_days": 7.0, "groups": ['
            '{"key": "1号工位", "count": 160, "false_positive": 81, "rate": 0.5062},'
            '{"key": "3号工位", "count": 125, "false_positive": 20, "rate": 0.16},'
            '{"key": "2号工位", "count": 100, "false_positive": 22, "rate": 0.22}]}}')
    WIDE = BODY.replace('"window_days": 7.0', '"window_days": 24.9')
    DUP = ('[inspect_device{group_by=station}] {"defect": {"groups": ['
           '{"key": "1号工位", "count": 160}, {"key": "1号工位", "count": 100}]}}')

    FINAL_IDX = json.dumps({"conclusion": "1号工位误判最多", "claims": [
        {"text": "1号工位检测 160 次", "value": 160, "unit": "次",
         "ref": "inspect_device#defect.groups[0].count"}]}, ensure_ascii=False)
    FINAL_KEY = FINAL_IDX.replace("groups[0]", "groups{key=1号工位}")
    FINAL_BAD = FINAL_IDX.replace('"value": 160', '"value": 999')

    def _state(self, body=None, final=None, user_msg="CX-103 哪个工位误判最多", retry=0):
        ev = [{"result": body or self.BODY, "tool": "inspect_device",
               "sig": "aspects=defect,device_id=CX-103,group_by=station",
               "turn": 1, "ev_no": 1, "truncated": False}]
        return {"final": final or self.FINAL_IDX, "check_retry": retry,
                "check_notes": [], "check_unsourced0": 0, "evidence": ev,
                "messages": [], "turn": 1, "user_msg": user_msg}

    def test_index_only_retries_with_copyable_fix(self):
        out = nodes.check(self._state())
        self.assertEqual(out["check_action"], "retry")
        self.assertEqual(out["check_retry"], 1)
        msg = out["messages"][-1]["content"]
        self.assertIn("[引用用了下标定位]", msg)
        self.assertIn("inspect_device#defect.groups[0].count → "
                      "inspect_device#defect.groups{key=1号工位}.count", msg)
        self.assertIn("一字不动", msg)  # 只改 ref，不许动值和条数

    def test_hard_cite_issue_takes_priority(self):
        out = nodes.check(self._state(final=self.FINAL_BAD))
        self.assertEqual(out["check_action"], "retry")
        msg = out["messages"][-1]["content"]
        self.assertIn("[引用未通过]", msg)
        self.assertNotIn("[引用用了下标定位]", msg)

    def test_window_issue_takes_priority(self):
        out = nodes.check(self._state(body=self.WIDE,
                                      user_msg="CX-103 最近一周哪个工位误判最多"))
        self.assertEqual(out["check_action"], "retry")
        msg = out["messages"][-1]["content"]
        self.assertIn("[时间窗口超出用户所说范围]", msg)
        self.assertNotIn("[引用用了下标定位]", msg)

    def test_no_unique_key_never_triggers(self):
        out = nodes.check(self._state(body=self.DUP))
        self.assertEqual(out["check_action"], "pass")
        self.assertNotIn("messages", out)

    def test_second_round_passes_without_hard_note(self):
        # 回环过一次仍有下标 → 放行，且**不记 note**：verify_final 把
        # check_notes 并进 misquoted（硬通道），记了就把软失败变成硬失败。
        # 第一次全量 T1 就是这么被误杀的（2026-12-03，25/27）。
        out = nodes.check(self._state(retry=1))
        self.assertEqual(out["check_action"], "pass")
        self.assertEqual(out["check_retry"], 1)
        self.assertFalse(any("下标" in n for n in out["check_notes"]), out["check_notes"])
        self.assertNotIn("messages", out)

    def test_content_key_ref_passes(self):
        out = nodes.check(self._state(final=self.FINAL_KEY))
        self.assertEqual(out["check_action"], "pass")
        self.assertNotIn("messages", out)

    def test_lookup_template_never_retried(self):
        # lookup 是模板结论，没有模型作者可改；回环只会把程序文本交给模型重写。
        # 实测教训：第一版没排除 lookup，契约测试里 FakeLLM 无后续计划，
        # 结论被清空，path_ok 从 4 掉到 0。
        st = self._state()
        st["intent"] = "lookup"
        out = nodes.check(st)
        self.assertEqual(out["check_action"], "pass")
        self.assertNotIn("messages", out)


class PayloadBudgetTest(unittest.TestCase):
    """证据体积：任何返回都必须压成**合法 JSON**，且不超上限。

    为什么这是硬约束而不是"尽量"：verify 要靠 _load_obj 解析证据取字段。
    一旦不是 JSON，所有引用都判 ref_bad——报出来是"模型引用写错"，
    实际是证据坏了。实测：给 defect_log 加一个聚合维度就到 1606 字，
    改造前那一段直接切字符串，两条完全正确的引用全被判失败。

    下面的测试就是那条链的回归。旧实现（text[:limit] + "…（已截断）"）
    会在 test_oversized_payload_is_valid_json 上直接抛 ValueError。
    """

    LIMIT = 1600

    def _defect_log(self, extra_dims):
        res = {
            "device_id": "CX-104",
            "total": 560,
            "groups": [{"ts": f"2026-11-1{i}T00:00:00", "n": 100 + i,
                        "rate": round(6 + i * 0.14, 2)} for i in range(10)],
            "note": "rate 是误判率百分比；按小时聚合，空档未记 0",
        }
        if extra_dims:
            res["by_shift"] = [
                {"shift": "夜班 23:00-07:00", "n": 180, "rate": 12.4, "top_line": "4号线 1-2号工位"},
                {"shift": "白班 07:00-15:00", "n": 210, "rate": 5.1, "top_line": "2号线 3号工位"},
            ]
            res["by_line"] = [
                {"line": "1号线", "n": 120, "rate": 4.2, "top_station": "1-1号工位", "top_type": "划痕"},
                {"line": "4号线", "n": 200, "rate": 14.1, "top_station": "4-2号工位", "top_type": "漏检"},
            ]
            res["by_defect_type"] = [
                {"type": "划痕", "n": 160, "rate": 6.1},
                {"type": "漏检", "n": 130, "rate": 9.2},
            ]
            res["by_batch"] = [
                {"batch": "B2026-11-16-A", "n": 58, "rate": 13.1, "note": "已超额定寿命，未更换"},
            ]
            res["caveat"] = "工位归属以缺陷日志的 station 字段为准，历史数据存在少量缺失"
        return res

    def test_oversized_payload_is_valid_json(self):
        # 结构压不下来（400 个独立短字段）→ 走降级包装，仍必须是 JSON
        # 显式传 limit：这里测的是"装不下时的降级行为"，不该跟着全局默认值漂。
        # 全局预算从 1600 放到 16000 那天，这两条测试就是这么红的。
        flat = {f"k{i:03d}": f"值{i}" for i in range(400)}
        text, cut = nodes._payload(flat, limit=self.LIMIT)
        self.assertTrue(cut)
        self.assertLessEqual(len(text), self.LIMIT)
        obj = json.loads(text)           # 旧实现到这里抛 ValueError
        self.assertTrue(obj["_payload_overflow"])

    def test_ample_budget_sends_raw(self):
        # 预算够就必须原样送，一个字符都不动。
        # 压缩是为"装不下"准备的，不是默认动作——少了这条，
        # 16000 的预算也会被 (8,300) 档把数组尾部砍掉，
        # 而这点字对 1M 上下文毫无意义（实测最大返回 4306 字，占 0.3%）。
        res = self._defect_log(extra_dims=True)
        raw = json.dumps(res, ensure_ascii=False, default=str)
        text, cut = nodes._payload(res, limit=100000)
        self.assertFalse(cut)
        self.assertEqual(text, raw, "预算充足时压缩不该发生")

    def test_overflow_preview_is_compacted(self):
        # 降级时 preview 取"压缩后"那份的前段，靠后的键必须还能进来。
        #
        # 旧实现取原始 JSON 的前 n 字，而原始 JSON 是按 key 顺序铺的：
        # 1600 预算那次实测里前 1088 字全被 profile 吃掉，defect.total 在偏移 1392、
        # by_group 在 2289——要用的数全在线外，模型拿到的是一份"没有结论的档案"。
        #
        # 形状必须按真实返回构造（2026-12-01 核对 inspect_device 实测）：
        # defect 里键序是 total / false_positive_count / rate / groups[] / samples[] /
        # **by_group{}**，也就是说 by_group 是 dict、且排在两个数组之后。
        # 上一版把 by_group 写成顶层 list，测的是个不存在的形状——它在旧实现下
        # 也能过，于是「by_group 在线外」这个真问题一次都没被这条测试看见。
        res = {"profile": {"note": "说" * 3000},
               "defect": {
                   "total": 94,
                   "false_positive_count": 20,
                   "false_positive_rate": 0.2128,
                   "groups": [{"key": f"g{i}", "count": 10} for i in range(3)],
                   "samples": [{"ts": f"2026-11-0{i + 1} 00:0{i}:00"} for i in range(5)],
                   "by_group": {"batch": [{"key": "B20261105", "count": 37,
                                           "false_positive": 18, "rate": 0.4865}]},
               }}
        res.update({f"k{i:02d}": "值" * 200 for i in range(30)})
        head = "[inspect_device{aspects=profile,defect}] "
        text, cut = nodes._payload(res, limit=600, tool="inspect_device",
                                   sig="aspects=profile,defect")
        self.assertTrue(cut)
        self.assertLessEqual(len(text), 600)
        obj = json.loads(text[len(head):])
        self.assertTrue(obj["_payload_overflow"])
        self.assertEqual(obj["raw_chars"],
                         len(json.dumps(res, ensure_ascii=False, default=str)))
        self.assertIn("94", obj["preview"], "靠后的键必须进得了 preview")
        self.assertIn("B20261105", obj["preview"],
                      "by_group 排在 samples 之后，必须靠键重排把它提到前段")
        # 前段确实来自压缩后那份：巨型字符串被 strlen 截断，占不满 preview
        self.assertLess(obj["preview"].count("说"), 120)

    def test_structure_shrink_beats_char_cut(self):
        # 多个聚合维度：应该靠逐档收紧结构救回来，而不是切字符串
        text, cut = nodes._payload(self._defect_log(extra_dims=True))
        obj = json.loads(text)
        self.assertFalse(cut, "能靠结构压下来时不该走降级")
        self.assertEqual(obj["by_shift"][0]["rate"], 12.4, "关键字段必须还在")
        self.assertLessEqual(len(text), self.LIMIT)

    def test_cut_evidence_is_grey_not_misquoted(self):
        # 证据被压到装不下 → 字段不在里面。模型写的路径也许是对的，
        # 判"引用写错"是误判，应当放行标灰。
        ev_text, cut = nodes._payload({f"k{i:03d}": f"值{i}" for i in range(400)},
                                      limit=self.LIMIT)
        self.assertTrue(cut)
        doc = {"conclusion": "x", "claims": [
            {"text": "判定 34 条", "value": 34, "unit": "条", "ref": "query_defect_log#groups[0].count"}]}
        final = json.dumps(doc, ensure_ascii=False)
        state = {"final": final, "evidence": [{"result": ev_text, "tool": "query_defect_log",
                                               "turn": 1, "truncated": True, "ev_no": 1}],
                 "turn": 1, "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("cut", model="m", provider="p", base_url="b"):
                res = nodes.verify(state)
        finally:
            trace.RUNS_DIR = old
        self.assertEqual(res["misquoted"], [], "证据被压缩不能算模型引用写错")
        self.assertGreaterEqual(res["cite_stats"]["cite_cut"], 1)
        self.assertEqual(len(res["blocked"]), 1)

    def test_uncut_missing_field_still_fails(self):
        # 反向断言：证据没被截断时，字段不存在仍然判失败。
        # 少了这条，把 cite_cut 写成"无条件放行"也能让上一条测试通过。
        res = ClaimContractTest._verify(self, {"conclusion": "x", "claims": [
            {"text": "判定 34 条", "value": 34, "unit": "条",
             "ref": "query_defect_log#groups[0].cnt"}]}, ClaimContractTest.GROUPS, truncated=False)
        self.assertGreaterEqual(res["cite_stats"]["path_miss"], 1)
        self.assertTrue(any("34 条" in m for m in res["misquoted"]))


class ContextEvidenceAlignmentTest(unittest.TestCase):
    """k 索引的隐式耦合：模型数的第 k 条工具返回，必须正好是 ev[k-1]。

    模型怎么得到 k：数它这一轮 messages 里排第几的 tool 消息。
    校验层怎么取：按 turn 过滤后的 evidence 列表下标。
    两边保留的轮数必须相等，否则 k 整体错位——表现是「引用率突然归零」
    或「大面积 cite_oob」，看不出是配置问题，第一反应会去怀疑模型。

    这个洞之前是空的：scripts/check_ctx.py 只测了裁剪和 tool 配对，
    没有任何断言把「模型看到的」和「参与校验的」绑在一起。
    """

    EV_PER_TURN = 2

    def _state(self, turns):
        msgs = [{"role": "user", "content": "第一句原始诉求"}]
        evidence = []
        for t in range(1, turns + 1):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{
                "id": f"c{t}", "type": "function",
                "function": {"name": "inspect_device", "arguments": "{}"}}]})
            for j in range(self.EV_PER_TURN):
                msgs.append({"role": "tool", "tool_call_id": f"c{t}",
                             "content": f'{{"turn": {t}, "i": {j}}}'})
                evidence.append({"result": f'{{"turn": {t}, "i": {j}}}',
                                 "turn": t, "ev_no": len(evidence) + 1})
            msgs.append({"role": "assistant", "content": f"第{t}轮结论"})
            if t < turns:
                msgs.append({"role": "user", "content": f"第{t+1}轮提问"})
        return {"messages": msgs, "evidence": evidence, "turn": turns}

    def test_visible_tool_messages_equal_evidence_used(self):
        # 核心不变式：模型看到的 tool 消息条数 == 参与校验的证据条数。
        # 任何一边改了保留轮数，这条立刻红。
        for turns in (1, 2, 3, 5, 9):
            with self.subTest(turns=turns):
                st = self._state(turns)
                visible = [m for m in nodes._context_messages(st) if m.get("role") == "tool"]

                lo, hi = nodes._ctx_window(turns)
                used = [e for e in st["evidence"] if int(e["turn"]) >= lo]

                self.assertEqual(len(visible), len(used),
                                 f"{turns} 轮时模型能看到 {len(visible)} 条工具返回，"
                                 f"校验只用 {len(used)} 条，k 会错位")

    def test_window_is_contiguous_and_ends_at_current_turn(self):
        # 区间必须是连续的一串，且末端就是当前轮；否则 ev 会漏掉中间一轮，
        # 模型的 k 在第几轮之后就整体偏移。
        for turns in (1, 2, 3, 7):
            lo, hi = nodes._ctx_window(turns)
            self.assertEqual(hi, turns)
            self.assertEqual(hi - lo + 1, min(turns, nodes.CTX_VISIBLE_TURNS))

    def test_first_turn_request_kept_without_its_evidence(self):
        # 窗口外保留了首句原始诉求（只留 user 文本，不留那一轮的工具返回）。
        # 这是有意的：丢掉起点模型就不知道用户最初问什么，
        # 但那一轮的工具返回不该参与溯源，否则等于给旧证据开后门。
        st = self._state(6)
        out = nodes._context_messages(st)
        self.assertEqual(out[0].get("content"), "第一句原始诉求")
        self.assertFalse(any(m.get("content") == '{"turn": 1, "i": 0}' for m in out))

    def test_check_sees_same_evidence_as_verify(self):
        # check（回环前）与 verify（终局）必须看同一批证据。
        # 两边各取一份的后果：check 拿全量，能查到模型早读不到的旧证据；
        # verify 只拿窗口内的，同一条判"不在可见范围"→ 标灰，引用率悄悄少算。
        # 单轮下全量等于窗口，看不出差别；一到多轮就变成"回环都白跑了，问题还在"。
        # 这里第 3 轮的 lo=2，证据 1 已出窗口，所以两边都应只剩 1 条。
        st = {
            "turn": 3,
            "messages": [{"role": "assistant", "content": ""}],
            "evidence": [
                {"result": '{"cnt": 7}', "turn": 1, "ev_no": 1},
                {"result": '{"cnt": 5}', "turn": 2, "ev_no": 2},
            ],
            "final": json.dumps({"conclusion": "x", "claims": [], "advice": []},
                                ensure_ascii=False),
            "user_msg": "", "tool_names": [], "steps": 0,
            "check_retry": 0, "check_notes": [], "check_unsourced0": 0,
        }
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("chk", model="m", provider="p", base_url="b"):
                v = nodes.verify(st)
        finally:
            trace.RUNS_DIR = old

        self.assertEqual(nodes.check(st)["check_ev"], v["cite_stats"]["ev"],
                         "check 与 verify 参与校验的证据条数不同："
                         "check 会放行一条模型读不到的旧证据，"
                         "verify 再把它算成不在可见范围")
        self.assertEqual(v["cite_stats"]["ev"], 1)   # 反向：不能是"一律看全量"

    def test_check_ev_mismatch_is_recorded_not_blocked(self):
        # check_ev 以前只写不读：注释里写着"两边取的条数一旦不同，
        # check 放行、verify 判死"，代码里没人比对过。现在 verify 比了。
        # 不一致是程序口径自相矛盾，不是模型编造 → 记一个数，不判失败。
        def run(check_ev):
            st = {
                "turn": 3,
                "messages": [{"role": "assistant", "content": ""}],
                "evidence": [
                    {"result": '{"cnt": 7}', "turn": 1, "ev_no": 1},
                    {"result": '{"cnt": 5}', "turn": 2, "ev_no": 2},
                ],
                "final": json.dumps({"conclusion": "x", "claims": [], "advice": []},
                                    ensure_ascii=False),
                "user_msg": "", "tool_names": [], "steps": 0,
                "check_retry": 0, "check_notes": [], "check_unsourced0": 0,
                "check_ev": check_ev,
            }
            old = trace.RUNS_DIR
            trace.RUNS_DIR = Path(tempfile.mkdtemp())
            try:
                with trace.Tracer("chk", model="m", provider="p", base_url="b"):
                    return nodes.verify(st)
            finally:
                trace.RUNS_DIR = old

        # 窗口内 1 条，check 却报 2 条 → 口径不一致
        bad = run(2)
        self.assertEqual(bad["cite_stats"]["ev_mismatch"], 1)
        self.assertEqual(bad["misquoted"], [], "口径不一致不该判模型失败")

        # 一致
        self.assertEqual(run(1)["cite_stats"]["ev_mismatch"], 0)

        # None = 本轮根本没跑 check（lookup / knowledge 路径），不能误报
        self.assertEqual(run(None)["cite_stats"]["ev_mismatch"], 0)

    def test_verify_counts_exactly_the_window(self):
        # verify 的 cite_stats["ev"] 就是它实际拿来校验的证据条数。
        # 断言它等于 _ctx_window 算出的条数。
        # 这条比上一条更硬：上一条在 CTX_VISIBLE_TURNS=2 时，
        # 「verify 里写死 cur_turn-1」和「从 _ctx_window 派生」数值相同，测不出差异；
        # 这一条在常量变成 1 或 3 时立刻暴露写死的那份。
        for turns in (1, 2, 4, 7):
            with self.subTest(turns=turns):
                st = self._state(turns)
                lo, _ = nodes._ctx_window(turns)
                expected = sum(1 for e in st["evidence"] if e["turn"] >= lo)
                st["final"] = json.dumps(
                    {"conclusion": "x", "claims": [], "advice": []}, ensure_ascii=False)
                st["user_msg"] = ""
                st["tool_names"] = []
                st["steps"] = 0

                old = trace.RUNS_DIR
                trace.RUNS_DIR = Path(tempfile.mkdtemp())
                try:
                    with trace.Tracer("win", model="m", provider="p", base_url="b"):
                        res = nodes.verify(st)
                finally:
                    trace.RUNS_DIR = old
                self.assertEqual(res["cite_stats"]["ev"], expected,
                                 f"{turns} 轮：verify 用了 {res['cite_stats']['ev']} 条证据，"
                                 f"窗口应是 {expected} 条")


class ToolResultFoldTest(unittest.TestCase):
    """本轮内早期工具结果的折叠。

    依据是 Anthropic 那句 "once a tool has been called deep in the message
    history, why would the agent need to see the raw result again?"——
    判据是深，不是旧。所以边界必须测出来，而不是"折了就折了"。
    """

    def _state(self, n_tools, body_len=800):
        msgs = [{"role": "user", "content": "CX-104 排查"}]
        for i in range(n_tools):
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{
                "id": f"c{i}", "type": "function",
                "function": {"name": "query_defect_log", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                         "name": "query_defect_log",
                         "content": f"[query_defect_log{{d{i}}}] " + ("x" * body_len)})
        return {"messages": msgs, "evidence": [], "turn": 1}

    def test_last_k_results_stay_intact(self):
        # 条数必须超过 keep，否则 old 为空、循环空转，测试变成空跑。
        # 之前写死 6，keep 一改成 6 就退化成空测试（断言仍绿）。
        n = nodes.KEEP_RAW_TOOL_RESULTS + 3
        st = self._state(n)
        out = nodes._context_messages(st)
        tools = [m for m in out if m.get("role") == "tool"]
        # 折叠只改内容，不改条数：条数变了 k 索引就整体错位（见上一个测试类）
        self.assertEqual(len(tools), n)
        for m in tools[-nodes.KEEP_RAW_TOOL_RESULTS:]:
            self.assertNotIn("已折叠", m["content"])
        folded = tools[:-nodes.KEEP_RAW_TOOL_RESULTS]
        self.assertTrue(folded, "没有需要折叠的条目，这条测试没测到东西")
        for m in folded:
            self.assertIn("已折叠", m["content"])

    def test_fold_keeps_tool_name_and_sig_in_head(self):
        st = self._state(nodes.KEEP_RAW_TOOL_RESULTS + 2)
        out = nodes._context_messages(st)
        first = [m for m in out if m.get("role") == "tool"][0]["content"]
        # 头部必留 "[工具名{参数指纹}]"：模型得知道"这条我调过、参数是什么"，
        # 否则折叠等于把"我查过"这件事一起抹掉，下一轮会重复调用同一个工具。
        self.assertTrue(first.startswith("[query_defect_log{d0}] "))
        self.assertIn("重新调用", first, "折叠标记要写清怎么拿明细")

    def test_state_messages_are_not_mutated(self):
        # 投影不是真相。消息是 dict，直接改 content 会改到 state 里同一批对象
        #（list() 只浅拷贝列表，元素是同一批 dict）。这条防的是
        # "跑完一轮，state 里的工具全文没了"——evidence 和报告会跟着崩。
        st = self._state(nodes.KEEP_RAW_TOOL_RESULTS + 2)
        before = [m["content"] for m in st["messages"] if m.get("role") == "tool"]
        nodes._context_messages(st)
        after = [m["content"] for m in st["messages"] if m.get("role") == "tool"]
        self.assertEqual(before, after, "折叠污染了 state")

    def test_previous_turn_results_are_not_folded(self):
        # 上一轮的完整结果必须留着：那是本轮结论所依据的证据。
        # 原文警告的 "importance only becomes apparent later" 就是指这个。
        msgs = [{"role": "user", "content": "t1"},
                {"role": "tool", "tool_call_id": "a", "content": "old " + "y" * 800},
                {"role": "assistant", "content": "t1 结论"},
                {"role": "user", "content": "t2"}]
        # 本轮要造到超过 keep，否则根本不会有折叠动作，
        # "上一轮没被折"就成了真空断言（它本来也不会被折）。
        for i in range(nodes.KEEP_RAW_TOOL_RESULTS + 2):
            msgs.append({"role": "tool", "tool_call_id": f"b{i}",
                         "content": "new " + "z" * 800})
        st = {"messages": msgs, "evidence": [], "turn": 2}
        out = nodes._context_messages(st)
        old = [m for m in out if m.get("tool_call_id") == "a"]
        self.assertTrue(old)
        self.assertNotIn("已折叠", old[0]["content"])
        # 本轮确实发生了折叠，否则上一条断言没有对照
        cur = [m for m in out if str(m.get("tool_call_id", "")).startswith("b")]
        self.assertTrue(any("已折叠" in m["content"] for m in cur))
        # 而且**不能**被"同参数覆盖"：这 8 条都没有 [工具名{指纹}] 头部，
        # 若身份退化成 ("","")，它们会被判成同一个查询，只剩最后一条。
        self.assertFalse(any("取代" in m["content"] for m in cur),
                         "无头部的消息被误认成同一个查询，证据整轮丢失")

    def test_short_bodies_are_left_alone(self):
        st = self._state(6, body_len=50)
        out = nodes._context_messages(st)
        for m in [m for m in out if m.get("role") == "tool"]:
            self.assertNotIn("已折叠", m["content"], "太短的折了反而更长")

    def test_repeated_same_params_keep_only_the_latest(self):
        # 实测逼出来的规则。真实 12 步诊断里模型把 group_by=hour 调了 3 次，
        # 按位置折叠后它的结论写着"按小时维度的明细未能读出"——它知道自己缺，
        # 又调了一遍，还是看不到。按参数覆盖后，只剩最后一条完整，
        # 更早的两条明写"已被第 N 条取代"，模型立刻知道读哪一条。
        msgs = [{"role": "user", "content": "CX-101 查原因"}]
        for i, sig in enumerate(["a", "b", "a", "a"]):
            msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                         "content": f"[query_defect_log{{{sig}}}] " + ("x" * 800)})
        st = {"messages": msgs, "evidence": [], "turn": 1}
        out = nodes._context_messages(st)
        tools = [m for m in out if m.get("role") == "tool"]

        # 最后一次同参数（第 4 条）必须完整
        self.assertNotIn("取代", tools[3]["content"])
        self.assertIn("x" * 100, tools[3]["content"])
        # 前两次同参数的必须被标成取代，且指向第 4 条
        for i in (0, 2):
            self.assertIn("已被后一次调用取代", tools[i]["content"])
            self.assertIn("读第 4 条", tools[i]["content"])
        # 参数不同的那条不受影响（它是 b，只有一条）
        self.assertNotIn("取代", tools[1]["content"])

    def test_superseded_entries_fold_even_when_short(self):
        # 被取代的条目没有"值不值得折"的问题——它本来就多余，短也照标。
        msgs = [{"role": "user", "content": "q"}]
        for i, sig in enumerate(["a", "a"]):
            msgs.append({"role": "tool", "tool_call_id": f"c{i}",
                         "content": f"[t{{{sig}}}] " + ("y" * 60)})
        st = {"messages": msgs, "evidence": [], "turn": 1}
        out = nodes._context_messages(st)
        tools = [m for m in out if m.get("role") == "tool"]
        self.assertIn("已被后一次调用取代", tools[0]["content"])


class BareQuoteRepairTest(unittest.TestCase):
    """结论 JSON 里值内裸引号：修格式，但不放宽校验。

    真实失败样本：advice 里写「无法严格量化"夜班vs白班"差异」，
    外层双引号被当场截断，2427 字符的结论在第 2339 字符处解析失败，
    14 条正确的引用全部作废、语义正确率归零。
    """

    BAD = ('{"conclusion": "x", "claims": [{"text": "58.82%", "value": 58.82, '
           '"unit": "%", "ref": "2#groups[0].rate"}], '
           '"advice": ["无法严格量化"夜班vs白班"差异"]}')

    def test_raw_sample_really_breaks_first(self):
        # 前提断言：不改就是坏的。没有这一条，修复测试可能只是在测空气。
        with self.assertRaises(Exception):
            json.loads(self.BAD)

    def test_repair_keeps_content_and_structure(self):
        doc = nodes._parse_claims(self.BAD)
        self.assertIsNotNone(doc, "修完必须能解析")
        self.assertTrue(doc.get("_repaired"), "走没走修复通道要留痕")
        self.assertEqual(len(doc["claims"]), 1)
        self.assertEqual(doc["claims"][0]["value"], 58.82)
        self.assertEqual(doc["claims"][0]["ref"], "2#groups[0].rate")
        self.assertIn("夜班vs白班", doc["advice"][0], "被引号包住的那个词不能丢")

    def test_clean_json_is_not_marked_repaired(self):
        # 反向断言：结构正常的不许进修复通道，否则「修过」这个标记就没意义了
        doc = nodes._parse_claims('{"conclusion": "x", "claims": [], "advice": ["正常"]}')
        self.assertIsNotNone(doc)
        self.assertFalse(doc.get("_repaired"))

    def test_half_pair_is_not_guessed(self):
        # 只有一半引号时不敢猜它想包到哪，宁可判失败也不瞎修
        self.assertIsNone(nodes._parse_claims(
            '{"conclusion": "x", "claims": [], "advice": ["只开了一个"引号"]}'))

    def test_repair_does_not_bypass_checking(self):
        # 最要紧的一条：修完引号，ref 该判错还是判错。
        # 否则「修复」就成了给校验层留的后门。
        bad = self.BAD.replace('"2#groups[0].rate"', '"1#no_such_field"')
        st = self._state()
        st["final"] = bad
        st["tool_names"] = ["query_defect_log"]
        st["steps"] = 3
        st["user_msg"] = ""
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("rep", model="m", provider="p", base_url="b"):
                res = nodes.verify(st)
        finally:
            trace.RUNS_DIR = old
        cs = res["cite_stats"]
        self.assertEqual(cs["json_bad"], 0, "格式已经修好了，不该再判 json_bad")
        self.assertEqual(cs["json_fixed"], 1)
        self.assertEqual(cs["path_miss"] + cs["ref_bad"], 1,
                         "修完照样要对证据，指错字段必须判失败")

    def _state(self):
        return {"turn": 1, "evidence": [
            {"turn": 1, "tool": "query_defect_log", "ev_no": 1,
             "args": {"device_id": "CX-104"},
             "result": json.dumps({"groups": [{"rate": 0.15}]}), "truncated": False}]}


class EvidenceNumberingTest(unittest.TestCase):
    """引用身份是工具名，不是编号（档 C）。

    为什么换形状：编号是**位置**，会随上下文裁剪和轮次漂移。2026-11-17 三轮探针
    同一份代码跑两次，第 3 轮一次 14/14、一次 0/15——错的全是编号：模型记得
    "第 1 轮查过设备档案"，就写 1#，而真实编号是全局累计、第 3 轮从 5 起。
    工具名是**身份**，第几轮调都叫同一个名字。

    没有这几条反向断言，把请求改回"按编号找"也能全绿——
    那正是这次要消灭的行为。
    """

    def _verify(self, doc, ev):
        final = doc if isinstance(doc, str) else json.dumps(_new_doc(doc), ensure_ascii=False)
        ev = _new_ev(ev)
        state = {"final": final, "evidence": ev, "turn": 1,
                 "user_msg": "", "tool_names": [], "steps": 0}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("num", model="m", provider="p", base_url="b"):
                return nodes.verify(state)
        finally:
            trace.RUNS_DIR = old

    def test_payload_carries_tool_name_and_stays_parsable(self):
        text, cut = nodes._payload({"a": 1}, tool="query_calibration")
        self.assertFalse(cut)
        self.assertTrue(text.startswith("[query_calibration] "))
        self.assertEqual(nodes._load_obj({"result": text}), {"a": 1},
                         "剥前缀后必须还是原结构，否则校验层全线 ref_bad")

    def test_no_tool_means_no_prefix(self):
        # 不传工具名就不加前缀：_payload 还有别的调用方，默认行为不能变。
        text, _ = nodes._payload({"a": 1})
        self.assertEqual(text, '{"a": 1}')

    def test_tool_prefixed_payload_still_respects_limit(self):
        # 前缀的字节要从预算里扣，不能靠 limit 之外白送一节。
        text, cut = nodes._payload({f"k{i}": i for i in range(800)},
                                   limit=200, tool="query_defect_log")
        self.assertTrue(cut)
        self.assertLessEqual(len(text), 200)
        self.assertTrue(text.startswith("[query_defect_log] "))

    def test_ref_matches_by_tool_not_by_position(self):
        # ev 列表第 1 项的工具是 query_calibration。按工具名引用它必须命中；
        # 而引用"编号 7"必须判格式错——档 C 之后编号已经不是引用格式。
        ev = [
            {"ev_no": 7, "tool": "query_calibration", "truncated": False,
             "result": json.dumps({"records": [{"drift_px": 0.467}]})},
            {"ev_no": 8, "tool": "search_manual", "truncated": False,
             "result": json.dumps({"chunks": [{"text": "标定周期为 90 天"}]})},
        ]
        doc = {"conclusion": "x", "claims": [
            {"text": "漂移 0.467 像素", "value": 0.467,
             "ref": "query_calibration#records[0].drift_px"},
            {"text": "标定周期 90 天", "value": 90, "ref": "7#chunks[0].text"}]}
        res = self._verify(doc, ev)
        self.assertEqual(res["cite_stats"]["cited_ok"], 1,
                         "工具名对上了就该成立，跟它是列表第几项无关")
        self.assertEqual(res["cite_stats"]["ref_bad"], 1,
                         "写编号不再是合法格式")
        self.assertEqual(res["cite_stats"]["path_miss"], 0)

    def test_same_tool_twice_any_return_counts(self):
        # 同一工具一轮里调两次（比如换 query 再搜一遍手册），模型记不住"是第几次"。
        # 它抄的那段原文只可能来自其中一次，所以在该工具的所有返回里找——
        # 任一命中即成立。这条如果不成立，档 C 就等于把"编号问题"换成了"次数问题"。
        ev = [
            {"ev_no": 9, "tool": "search_manual", "truncated": False,
             "result": json.dumps({"chunks": [{"text": "标定周期为 90 天"}],
                                   "query": "标定周期"})},
            {"ev_no": 10, "tool": "search_manual", "truncated": False,
             "result": json.dumps({"chunks": [{"text": "漂移上限为 0.3 毫米"}],
                                   "query": "漂移上限"})},
        ]
        doc = {"conclusion": "x", "claims": [
            # 第二批返回里的字段，ref 只写一次工具名，不指明第几次
            {"text": "漂移上限 0.3 毫米", "value": 0.3,
             "unit": "毫米", "ref": "search_manual#chunks[0].text"}]}
        res = self._verify(doc, ev)
        self.assertEqual(res["misquoted"], [],
                         "同一工具两次调用，任一返回里有这个字段就该成立")

    def test_unknown_tool_is_judged_differently_from_cut(self):
        # 工具名不存在（编的）→ ref_bad 判失败；
        # 工具存在但本轮没有它的返回（被裁掉）→ cite_oob 标灰放行。
        # 两类一旦混在一起，"模型编出处"就会伪装成"上下文裁剪"。
        ev = [{"ev_no": 8, "tool": "query_calibration", "truncated": False,
               "result": json.dumps({"records": [{"drift_px": 0.467}]})}]
        doc = {"conclusion": "x", "claims": [
            {"text": "漂移 0.1", "value": 0.1, "ref": "query_magic_box#drift_px"},
            {"text": "保养周期 90 天", "value": 90,
             "ref": "query_device_profile#maintenance_cycle_days"}]}
        res = self._verify(doc, ev)
        self.assertEqual(res["cite_stats"]["ref_bad"], 1, "编工具名必须判失败")
        self.assertEqual(res["cite_stats"]["cite_oob"], 1,
                         "工具真实存在、只是不在本轮视野 → 标灰")
        self.assertEqual(len(res["blocked"]), 1)

    def test_act_tags_payload_with_tool_name(self):
        # act 写进 messages 的标签必须是工具名：多轮里它是模型唯一能抄的东西，
        # 印错了（比如还印编号）就等于把漂移源又装回去。
        def fake(device_id):
            return {"device_id": device_id, "line": "4号线"}

        state = {
            "messages": [{"role": "assistant", "tool_calls": [{
                "id": "c1",
                "function": {"name": "inspect_device",
                             "arguments": json.dumps({"device_id": "CX-101"})}}]}],
            "evidence": [{"ev_no": i} for i in range(1, 6)],
            "device_ids": ["CX-101"], "device_id": "CX-101", "turn": 2,
        }
        with mock.patch.dict(nodes.TOOL_IMPLS, {"inspect_device": fake}):
            out = nodes.act(state)
        # 标签 = 工具名 + 参数指纹。指纹必须出现，否则同一工具两次调用分不出哪次
        self.assertEqual(
            out["messages"][0]["content"].split("] ", 1)[0] + "] ",
            "[inspect_device{device_id=CX-101}] ")
        # 剥掉前缀仍要能解析回原结构
        self.assertEqual(nodes._load_obj({"result": out["messages"][0]["content"]}),
                         {"device_id": "CX-101", "line": "4号线"})
        # ev_no 仍要按累计数续，它是审计用的，不是引用用的
        self.assertEqual(out["evidence"][0]["ev_no"], 6)
        self.assertEqual(out["evidence"][0]["sig"], "device_id=CX-101")

    def test_payload_carries_arg_fingerprint(self):
        # 指纹取自参数、键排序、跳空值：同一组参数必须永远得到同一个字符串，
        # 校验端要靠它做等值比较。
        text, _ = nodes._payload({"a": 1}, tool="query_defect_log",
                                 sig=nodes._call_sig({"group_by": "defect",
                                                      "device_id": "CX-104",
                                                      "window_days": None}))
        self.assertTrue(text.startswith("[query_defect_log{device_id=CX-104,group_by=defect}] "))
        self.assertEqual(nodes._call_sig({}), "")
        # 没有指纹就不打花括号，保持旧形状
        plain, _ = nodes._payload({"a": 1}, tool="query_defect_log")
        self.assertTrue(plain.startswith("[query_defect_log] "))

    def test_ref_with_signature_picks_the_right_call(self):
        # 两次返回都有 groups[0].rate，但值不同。带指纹能明确指出是哪一次——
        # 这正是档 C 之后剩下的那个盲点。
        ev = [
            {"ev_no": 9, "tool": "query_defect_log",
             "sig": "device_id=CX-104,group_by=station", "truncated": False,
             "result": json.dumps({"device_id": "CX-104",
                                   "groups": [{"rate": 0.4677, "key": "1号工位"}]})},
            {"ev_no": 10, "tool": "query_defect_log",
             "sig": "device_id=CX-104,group_by=defect", "truncated": False,
             "result": json.dumps({"device_id": "CX-104",
                                   "groups": [{"rate": 0.3469, "key": "划痕"}]})},
        ]
        doc = {"conclusion": "x", "claims": [
            {"text": "划痕类误判率 34.69%", "value": 34.69, "unit": "%",
             "ref": "query_defect_log{device_id=CX-104,group_by=defect}#groups[0].rate"}]}
        res = self._verify(doc, ev)
        self.assertEqual(res["misquoted"], [])
        self.assertEqual(res["cite_stats"]["cited_ok"], 1)

    def test_signature_mismatch_falls_back_instead_of_judging_dead(self):
        # 反向断言：指纹抄错（或那次调用被裁）时不能直接判 cite_oob，
        # 否则"参数抄错"会被当成"上下文裁剪"放过——那是开新口子。
        # 只在全部候选里按值继续判，值对不上才判失败。
        ev = [
            {"ev_no": 9, "tool": "query_defect_log",
             "sig": "device_id=CX-104,group_by=station", "truncated": False,
             "result": json.dumps({"groups": [{"rate": 0.4677}]})},
        ]
        doc = {"conclusion": "x", "claims": [
            {"text": "1号工位误判率 46.77%", "value": 46.77, "unit": "%",
             "ref": "query_defect_log{group_by=typo}#groups[0].rate"}]}
        res = self._verify(doc, ev)
        self.assertEqual(res["misquoted"], [], "指纹对不上但值对得上，不该判死")
        self.assertEqual(res["cite_stats"]["cited_ok"], 1)
        self.assertEqual(res["cite_stats"]["cite_oob"], 0)

        # 真错的（值也对不上）仍然要被抓住，不能因为指纹不匹配就放过
        doc["claims"][0]["value"] = 11.39
        res = self._verify(doc, ev)
        self.assertTrue(res["misquoted"], "值对不上必须判失败")

    def test_lookup_claims_use_tool_names(self):
        # lookup 走模板拼文本、不经 act，但它自产的 claims 必须和模型用同一套
        # 引用格式——否则校验层要同时理解两种语义，等于把编号问题搬回来。
        def fake_dev(device_id, aspects="", group_by="station"):
            return {"device_id": device_id, "state": "found",
                    "aspects": ["profile", "defect"],
                    "profile": {"device_id": device_id, "maintenance_cycle_days": 90},
                    "defect": {"total": 10,
                               "groups": [{"key": "1号工位", "count": 10,
                                           "false_positive": 2, "rate": 0.2}]}}

        def fake_wo(action="query", device_id="", **kw):
            return {"state": "no_order", "note": "没有工单记录"}

        state = {"device_ids": ["CX-104"], "turn": 2,
                 "evidence": [{"ev_no": i} for i in range(1, 4)]}
        with mock.patch.object(nodes, "inspect_device", fake_dev), \
                mock.patch.object(nodes, "work_order", fake_wo):
            out = nodes.lookup(state)
        # ev_no 仍按上一轮的累计数续（审计用）：已有 3 条，新的必须从 4 起。
        # 合并后一台设备只有两次调用（设备状态 + 工单），不是三次。
        self.assertEqual([e["ev_no"] for e in out["evidence"]], [4, 5])
        self.assertEqual(len(out["evidence"]), 2)
        # 但 claims 里的 ref 必须是工具名，不能是这些编号
        # 用 _parse_claims 而不是 json.loads：final 可能是 dict（写入端已解析）
        # 也可能是字符串，_parse_claims 两种都吃。测试若耦合"一定是字符串"，
        # 下一次把某个节点改成存 dict，就会在这里误报成功能坏了。
        refs = [c.get("ref") for c in nodes._parse_claims(out["final"])["claims"]]
        self.assertTrue(refs, "lookup 必须自产 claims")
        for r in refs:
            self.assertRegex(r, r"^inspect_device#(profile|defect)\.|^work_order#",
                             f"lookup 的 ref 应写工具名，实际是 {r}")


class UnknownAndConflictTest(unittest.TestCase):
    """三种"没有"必须分得开：

        missing    还缺信息 → 追问用户（用户能给）
        unknown    查了、工具正常、结果就是空 → 拒答或说明缺口（库里没有）
        svc_fail   工具挂了 → 重试或报故障（不知道有没有）

    守的是"拒答"和"编造"之间那个位置。原来 knowledge 的"手册里没检索到"
    只写进一句人话，state 里没有任何结构痕迹，报告上只剩 qty=0——
    分不出是"查无此物"还是"模型压根没写 claim"。
    """

    def test_lookup_records_device_not_found(self):
        def fake_dev(device_id, **kw):
            # 合并后设备不在台账 = 顶层 state，而不是某一面出错
            return {"device_id": device_id, "state": "device_not_found",
                    "error": "设备不存在", "known_devices": ["CX-101"]}

        with mock.patch.object(nodes, "inspect_device", fake_dev):
            out = nodes.lookup({"device_ids": ["CX-999"], "turn": 1})
        self.assertEqual([u["kind"] for u in out["unknown"]], ["device_not_found"])
        self.assertEqual(out["unknown"][0]["what"], "CX-999")

    def test_lookup_records_no_work_order(self):
        def fake_dev(device_id, **kw):
            return {"device_id": device_id, "state": "found",
                    "aspects": ["profile", "defect"],
                    "profile": {"device_id": device_id, "maintenance_cycle_days": 90},
                    "defect": {"state": "found", "total": 10, "groups": []}}

        def fake_wo(action="query", device_id="", **kw):
            return {"state": "no_order", "note": "没有工单记录"}

        with mock.patch.object(nodes, "inspect_device", fake_dev), \
                mock.patch.object(nodes, "work_order", fake_wo):
            out = nodes.lookup({"device_ids": ["CX-104"], "turn": 1})
        kinds = [u["kind"] for u in out["unknown"]]
        self.assertEqual(kinds, ["no_work_order"],
                         f"这台没建过单，必须记成 unknown 而不是沉默：{kinds}")

    def test_knowledge_empty_records_unknown(self):
        def fake_search(q, top_k=5):
            return {"chunks": []}

        with mock.patch.object(nodes, "search_manual", fake_search):
            out = nodes.knowledge({"user_msg": "光源亮度的标准值是多少", "turn": 1})
        self.assertEqual([u["kind"] for u in out["unknown"]], ["manual_empty"])
        # 检索跑通了、只是没内容，和"检索没跑起来"是两件事
        self.assertNotIn("svc_fail", out)

    def test_knowledge_service_failure_is_not_unknown(self):
        # 反过来钉死：服务不可用时不许写 unknown，否则"手册没有"和"服务挂了"
        # 在报告上又会变成同一行。
        def boom(q, top_k=5):
            raise RuntimeError("connection refused")

        with mock.patch.object(nodes, "search_manual", boom):
            out = nodes.knowledge({"user_msg": "误差上限是多少", "turn": 1})
        self.assertNotIn("unknown", out,
                         "服务不可用不代表查无此物，不能写进 unknown")

    def test_conflict_records_keep_param_and_values(self):
        raw = [{"param_name": "光源亮度设定", "has_conflict": True,
                "value_count": 2,
                "conflicts": [{"source": "厂商手册", "value": 80},
                              {"source": "厂内 SOP", "value": 65}]}]
        recs = nodes._conflict_records(raw)
        self.assertEqual(
            recs, [{"param": "光源亮度设定",
                    "values": [{"source": "厂商手册", "value": 80},
                               {"source": "厂内 SOP", "value": 65}]}])

    def test_new_fields_are_per_turn(self):
        # 不清的话：第 1 轮"手册里没这条"，第 2 轮问别的东西还挂着 unknown，
        # 报告上会变成"这一轮也查无此物"。
        for k in ("unknown", "conflicts"):
            self.assertIn(k, graph_state.RESET_EACH_TURN, f"{k} 必须每轮重置")
            self.assertEqual(graph_state.RESET_EACH_TURN[k], [])


class CiteFailDetailTest(unittest.TestCase):
    """cite_stats 的 32 个计数回答"每类几个"，cite_fail 回答"具体哪条、为什么"。

    守两件事：
      1) 每条判失败都必须同时留下一条明细。若某处只 append 了 misquoted 忘了
         fails，报告上就会出现"失败 3 条、明细 2 条"而没人发现——这正是
         "结构靠注释承诺"的老毛病。
      2) 明细要带 code。没有 code 就只能拿 note 文案去匹配分类，
         等于又退回正则时代。
    """

    EV = [{"ev_no": 1, "tool": "query_defect_log",
           "result": json.dumps(
               {"groups": [{"key": "1号工位", "rate": 0.5882}]},
               ensure_ascii=False)}]

    def _run(self, claims, ev=None):
        stats, blocked, misquoted, fails = nodes._new_stats(), [], [], []
        claims = _new_doc({"claims": claims})["claims"]
        nodes._verify_claims({"claims": claims}, _new_ev(ev) if ev else _new_ev(self.EV),
                             stats, blocked, misquoted, fails)
        return stats, blocked, misquoted, fails

    def test_every_failure_has_a_detail_entry(self):
        claims = [
            # 值对不上
            {"text": "1号工位误判率 6.25%", "value": 0.0625,
             "ref": "query_defect_log#groups[0].rate"},
            # 字段路径在返回里取不到
            {"text": "1号工位误判率 58.82%", "value": 0.5882,
             "ref": "query_defect_log#groups[0].false_positive_rate"},
            # 编了个不存在的工具名
            {"text": "温度 45 度", "value": 45,
             "ref": "query_temperature#value"},
        ]
        _, _, misquoted, fails = self._run(claims)
        self.assertEqual(len(fails), len(misquoted),
                         f"判失败 {len(misquoted)} 条，明细只有 {len(fails)} 条：{fails}")
        self.assertEqual({f["code"] for f in fails},
                         {"value_mismatch", "path_missing", "tool_unknown"})

    def test_quote_failure_also_lands_in_details(self):
        ev = [{"ev_no": 1, "tool": "search_manual",
               "result": json.dumps(
                   {"chunks": [{"text": "光源亮度低于 70 时对比度下降"}]},
                   ensure_ascii=False)}]
        claims = [{"text": "手册说亮度要低于 70",
                   "quote": "光源亮度必须高于 200 才合格",
                   "ref": "search_manual#chunks[0].text"}]
        _, _, misquoted, fails = self._run(claims, ev)
        self.assertEqual(len(fails), len(misquoted))
        self.assertEqual(fails[0]["code"], "quote_not_found")

    def test_missing_ref_key_lands_in_details_as_ref_absent(self):
        # 漏写 ref 字段：必须有明细、必须带 code，且不能混进 blocked 那条标灰路
        claims = [{"text": "1号工位误判率 58.82%", "value": 0.5882}]
        stats, blocked, misquoted, fails = self._run(claims)
        self.assertEqual([f["code"] for f in fails], ["ref_absent"])
        self.assertEqual(len(fails), len(misquoted))
        self.assertEqual(stats["ref_absent"], 1)
        self.assertEqual(stats["unsourced"], 0)
        self.assertEqual(blocked, [])

    def test_ref_null_does_not_count_as_ref_absent(self):
        # 成对钉死：同一句话写 null，走 unsourced 标灰，不进 is 判死桶
        claims = [{"text": "1号工位误判率 58.82%", "value": 0.5882, "ref": None}]
        stats, blocked, misquoted, fails = self._run(claims)
        self.assertEqual(fails, [])
        self.assertEqual(stats["unsourced"], 1)
        self.assertEqual(stats["ref_absent"], 0)
        self.assertEqual(len(blocked), 1)

    def test_no_failure_means_empty_details(self):
        claims = [{"text": "1号工位误判率 58.82%", "value": 0.5882,
                   "ref": "query_defect_log#groups[0].rate"}]
        _, _, misquoted, fails = self._run(claims)
        self.assertEqual(misquoted, [])
        self.assertEqual(fails, [])

    def test_cite_fail_is_per_turn(self):
        self.assertIn("cite_fail", graph_state.RESET_EACH_TURN)
        self.assertEqual(graph_state.RESET_EACH_TURN["cite_fail"], [])


    def test_result_event_carries_unknown_and_conflicts(self):
        # 进了 state 但出口不带，等于只有单元测试知道它存在——
        # 这正是 result_event 存在的理由：一份字段定义，两个出口共用。
        st = {"unknown": [{"kind": "manual_empty", "what": "光源亮度"}],
              "conflicts": [{"param": "标定周期",
                             "values": [{"source": "厂商手册", "value": 90},
                                        {"source": "厂内 SOP", "value": 30}]}]}
        ev = build.result_event(st)
        self.assertEqual(ev["unknown"], st["unknown"])
        self.assertEqual(ev["conflicts"], st["conflicts"])
        # 没这两个值时必须是空列表而不是 None：下游 `for x in ev["unknown"]` 不该崩
        ev2 = build.result_event({})
        self.assertEqual(ev2["unknown"], [])
        self.assertEqual(ev2["conflicts"], [])

    def test_finalize_summary_mentions_gap_and_clash(self):
        # 摘要给下一轮模型读。"查无"和"冲突"不出现，下一轮就会再搜一遍，
        # 或者从两个打架的值里随便挑一个当真。
        #
        # 措辞是"已排除：X（原因，别再搜）"而不是"查无 X"：
        # 实测只陈述事实不生效（probe_unknown_multiturn 里第 2 轮照旧查了一次）。
        # 所以这里连**动作**一起断言，不然把动作删掉、只留事实，测试仍然绿。
        out = nodes.finalize({"turn": 2, "intent": "knowledge",
                              "user_msg": "标定周期是多少",
                              "tool_names": ["search_manual"],
                              "unknown": [{"kind": "manual_empty", "what": "标定周期"}],
                              "conflicts": [{"param": "标定周期", "values": []}]})
        line = out["session_summary"]
        self.assertIn("已排除", line, f"摘要里没提查无项：{line}")
        self.assertIn("标定周期", line, f"摘要里没写排除的是哪一项：{line}")
        self.assertIn("别再搜", line, f"摘要只陈述了事实，没给动作：{line}")
        self.assertIn("冲突 1 处", line, f"摘要里没提冲突：{line}")

    def test_finalize_summary_stays_clean_when_nothing_missing(self):
        # 反向钉死：一切正常时不许凭空多出这两句，否则摘要噪声会盖掉真信号。
        out = nodes.finalize({"turn": 1, "intent": "lookup", "user_msg": "查 CX-101",
                              "tool_names": ["query_device_profile"]})
        line = out["session_summary"]
        self.assertNotIn("查无", line)
        self.assertNotIn("冲突", line)


    def test_conflicts_recovered_from_evidence(self):
        # 模型直接调 check_doc_conflict（plan→act 路径），不经过 knowledge。
        # 修复前这条路径上 conflicts 恒为空——2026-11-18 真实链路测出来的。
        ev = [{"tool": "check_doc_conflict", "turn": 1,
               "args": {"param_name": "光源亮度设定"},
               "result": {"param_name": "光源亮度设定", "has_conflict": True,
                          "conflicts": [{"source": "厂商手册", "value": 80},
                                        {"source": "厂内SOP", "value": 65}]}},
              {"tool": "query_device_profile", "turn": 1, "args": {}, "result": {}}]
        got = nodes._conflicts_from_evidence(ev)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["param"], "光源亮度设定")
        self.assertEqual(len(got[0]["values"]), 2)

    def test_conflicts_from_evidence_survives_string_result(self):
        # evidence 里的 result 可能是 dict，也可能是序列化过的字符串（历史轨迹）
        ev = [{"tool": "check_doc_conflict", "turn": 1,
               "args": {"param_name": "标定周期"},
               "result": json.dumps({"param_name": "标定周期", "has_conflict": True,
                                     "conflicts": [{"source": "厂商手册", "value": 90},
                                                   {"source": "厂内SOP", "value": 30}]},
                                    ensure_ascii=False)}]
        got = nodes._conflicts_from_evidence(ev)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["values"][0]["value"], 90)

    def test_conflicts_merge_dedupes_by_param(self):
        a = [{"param": "光源亮度设定", "values": [{"source": "厂商手册", "value": 80}]}]
        b = [{"param": "光源亮度设定", "values": [{"source": "厂内SOP", "value": 65}]}]
        merged = nodes._merge_conflicts(a, b)
        self.assertEqual(len(merged), 1, "同一参数两条来源应合并成一条")
        c = nodes._merge_conflicts(a, [{"param": "标定周期", "values": []}])
        self.assertEqual(len(c), 2)

    def test_conflicts_parsed_through_payload_prefix(self):
        # evidence 里存的是 "[工具名{参数}] 正文"，不是裸 JSON。
        # 直接 json.loads 会失败并静默 continue——2026-11-18 真实链路就是这么空的：
        # 模型明明调了 check_doc_conflict、返回 has_conflict=true，state 里却是 []。
        # 这条钉的是"必须走 _load_obj 的剥前缀逻辑"。
        slim, _ = nodes._payload(
            {"param_name": "光源亮度设定", "has_conflict": True,
             "conflicts": [{"source": "厂商手册", "value": 80},
                           {"source": "厂内SOP", "value": 65}]},
            tool="check_doc_conflict", sig="param_name=光源亮度设定")
        self.assertTrue(slim.startswith("[check_doc_conflict"), f"压缩格式变了：{slim[:40]}")
        ev = [{"tool": "check_doc_conflict", "args": {"param_name": "光源亮度设定"},
               "result": slim, "turn": 1}]
        got = nodes._conflicts_from_evidence(ev)
        self.assertEqual(len(got), 1)
        self.assertEqual(len(got[0]["values"]), 2)
        self.assertEqual(got[0]["values"][0]["value"], 80)

    def test_unknown_recovered_from_evidence(self):
        # 诊断意图走 plan→act，根本不进 lookup / knowledge——
        # 那三处 unknown 的写入口永远不会执行。所以必须从证据里回收，
        # 否则 unknown 在主场景上恒为空（这是 2026-11-18 查出来的结构性缺口）。
        # 合并后：标定那一面挂在 inspect_device 的一次返回里（aspects=calibration），
        # 设备不存在是顶层 state；工单是另一个工具。
        ev = [
            {"tool": "work_order", "turn": 1,
             "args": {"action": "query", "device_id": "CX-101"},
             "result": nodes._payload(
                 {"device_id": "CX-101", "count": 0, "orders": [], "state": "no_order",
                  "note": "没有任何工单记录"}, tool="work_order",
                 sig="action=query,device_id=CX-101")[0]},
            {"tool": "inspect_device", "turn": 1,
             "args": {"device_id": "CX-101", "aspects": "calibration"},
             "result": nodes._payload(
                 {"device_id": "CX-101", "state": "found", "aspects": ["calibration"],
                  "calibration": {"state": "no_calibration", "records": [],
                                  "message": "该设备无标定记录"}},
                 tool="inspect_device", sig="aspects=calibration,device_id=CX-101")[0]},
            {"tool": "search_manual", "turn": 1, "args": {"query": "某不存在参数"},
             "result": nodes._payload({"query": "某不存在参数", "chunks": []},
                                      tool="search_manual", sig="query=某不存在参数")[0]},
            {"tool": "inspect_device", "turn": 1,
             "args": {"device_id": "CX-999"},
             "result": nodes._payload(
                 {"device_id": "CX-999", "error": "设备 CX-999 不存在",
                  "state": "device_not_found", "known_devices": ["CX-101"]},
                 tool="inspect_device", sig="device_id=CX-999")[0]},
        ]
        got = nodes._unknown_from_evidence(ev)
        kinds = sorted(u["kind"] for u in got)
        self.assertEqual(kinds,
                         ["device_not_found", "manual_empty",
                          "no_calibration", "no_work_order"])

    def test_bad_args_is_not_counted_as_unknown(self):
        # query_defect_log 的 error 同时用于参数校验失败。
        # 把「模型参数写错」记成「库里没有」，拒答依据就是假的——
        # 用户会被告知"这台设备没有日志"，实际是模型 group_by 拼错了。
        ev = [{"tool": "query_defect_log", "turn": 1,
               "args": {"device_id": "CX-101", "group_by": "typo"},
               "result": nodes._payload({"error": "group_by 只支持 [...]",
                                         "state": "bad_args"},
                                       tool="query_defect_log",
                                       sig="device_id=CX-101,group_by=typo")[0]}]
        self.assertEqual(nodes._unknown_from_evidence(ev), [])

    def test_unknown_not_recorded_for_healthy_returns(self):
        # 反向：查到东西时不能记"查无"。记了的话，摘要会告诉下一轮"库里没有"，
        # 下一轮就不再查了——比不记更糟。
        ev = [
            {"tool": "query_work_order", "turn": 1, "args": {"device_id": "CX-101"},
             "result": nodes._payload(
                 {"device_id": "CX-101", "count": 1, "orders": [{"order_id": "WO-1"}],
                  "state": "found"}, tool="query_work_order", sig="device_id=CX-101")[0]},
            {"tool": "search_manual", "turn": 1, "args": {"query": "光源"},
             "result": nodes._payload({"query": "光源", "chunks": [{"text": "x"}],
                                       "state": "found"},
                                      tool="search_manual", sig="query=光源")[0]},
        ]
        self.assertEqual(nodes._unknown_from_evidence(ev), [])

    def test_unknown_merge_dedupes_repeated_lookups(self):
        # 多轮反复调同一个查不到的工具，不该记成好几条
        a = [{"kind": "no_work_order", "what": "CX-101"}]
        b = [{"kind": "no_work_order", "what": "CX-101"},
             {"kind": "manual_empty", "what": "标定周期"}]
        merged = nodes._merge_unknown(a, b)
        self.assertEqual(len(merged), 2)

class HelpfulErrorResponseTest(unittest.TestCase):
    """查无类返回必须带一条可行动的 hint。

    依据 Anthropic《Writing effective tools for agents》(2025-09-11)：
    > if a tool call raises an error ... you can prompt-engineer your error
    > responses to clearly communicate **specific and actionable improvements**,
    > rather than opaque error codes or tracebacks.

    只给 `state` 不够——实测（`scripts/probe_unknown_multiturn.py`）：把 state
    拆出来之后，模型在「设备不存在」之后仍然去查了 `query_device_profile`，
    白烧一次调用。state 是给程序分辨类别用的，hint 才是给模型指出下一步的。
    """

    def test_every_missing_state_has_a_hint(self):
        from app.tools.hints import HINT

        # STATE_KIND 覆盖的每个 state 都必须有 hint，两者交叉校验。
        states = {state for (_, state) in nodes.STATE_KIND}
        missing = sorted(states - set(HINT))
        self.assertEqual(missing, [],
                         f"这些 state 没有 hint，模型只能猜下一步：{missing}")
        # bad_args 不在 STATE_KIND 里（它不是查无），但同样需要 hint——
        # 它是最容易被当成「查无」汇报给用户的那一类。
        self.assertIn("bad_args", HINT)

    def test_hint_says_what_to_do_not_only_what_happened(self):
        from app.tools.hints import HINT

        for state, text in HINT.items():
            self.assertGreaterEqual(len(text), 15, f"{state} 的 hint 太短：{text}")
            self.assertTrue(
                any(w in text for w in ("不要", "别再", "请")),
                f"{state} 的 hint 只陈述了事实没给动作：{text}")

    def test_tools_use_the_shared_hint_table(self):
        # hint 文案集中在 hints.py，不在工具里内联。
        # 散在 7 个返回点上时，改一处漏一处不会有测试报错。
        import inspect
        from app.tools import inspect, workorder

        for mod in (inspect, workorder):
            src = pyinspect.getsource(mod)
            self.assertIn("HINT[", src, f"{mod.__name__} 没有引用共享 hint 表")


class CiteStatsKeyBudgetTest(unittest.TestCase):
    """cite_stats 的 key 上限。

    stats 是失败分类的计数表：加一类失败就加一个 key。现在 26 个
    （verify 运行时另写 `cited` / `ev`，报告里实际 28 个）。
    它们全部由 _verify_claims 写入，但生产代码只读其中 12 个——
    剩下的没人读，就变成第二个 state：一堆字段，谁也说不出哪个该看。

    定上限的意思是：以后再想加一个 key，必须先回答"谁读它"。答不出来就走
    `cite_fail`（明细，无上限），而不是继续往这个 dict 里塞。
    历史上每次都是"顺手加一个 key"，没有一次是"决定了要加"。
    """

    # 29 → 32：D-26 加了 path_exact / path_near / path_other 三个。
    # 为什么这次可以加（按本类的规矩，先回答"谁读它"）：
    #   run_eval.py 的 summary 里 `path_exact_n` / `path_near_n` /
    #   `path_other_n` 直接读它们，且配了一条恒等式单测
    #   （path_ok == 三者之和）。不是为了加而加——原来 path_ok 一个键
    #   同时装"逐字抄对"和"1% 容差内"，96.5% 的出处率说不清有多严。
    # 32 → 33：ref_absent（2026-12-03）。谁读它：
    #   eval/run_eval.py 的 `blk_absent` 逐用例数"踩过这个失败码"的条数，
    #   进 summary 的 `blocked_absent_n`，终端另印一行"漏写出处字段"。
    # 为什么不并进 unsourced：那两个数回答的是两个问题——写 null 是"我知道
    #   这个数没出处"，漏写字段是"我没按契约输出"。并了以后"模型守不守契约"
    #   就从报告上消失了。它是失败码（cite_fail 明细里也有一条），不是灰。
    # 失效条件：下次再想动这个数，不能直接改——先回答"谁读它"，
    # 答不出来就走 cite_fail 明细（无上限）。
    # 33 → 34：shape_off（2026-12-03，D-59）。谁读它：
    #   eval/run_eval.py 的 `cite_shape_off_n`（逐用例求和进 summary，
    #   终端另印一行"引用形状装不下"）；eval/check_criteria.py 的
    #   `path:shape-off` 分支用它做见证（计数器 > 0 且 misquoted 为空）。
    # 为什么不并进 path_bad / locate_off：三个数回答三个问题——定位偏是"指错
    #   了一行"，形状错是"指到整段数组"，值错是"结构里根本没有这个数"。
    #   并了以后"该补内容键还是该改 items"就没有依据可看。
    # 失效条件：下次再想动这个数，不能直接改——先回答"谁读它"，
    # 答不出来就走 cite_fail 明细（无上限）。
    # 34 → 35：index_ref（2026-12-03，D-60 批 1）。谁读它：
    #   eval/run_eval.py 的 `index_ref_n`（逐用例求和进 summary，终端另印一行
    #   "引用用下标"）；它是**趋势线**，不是罚单——批 2 把 ref 契约换成内容键后，
    #   这个数应当往下掉，掉不动说明模型换了写法没学会（问题在 prompt，不在判据）。
    # 为什么不并进 path_other / path_exact：那两个数说的是"值核到多准"，
    #   这个数说的是"身份用什么写的"。并了以后"契约改完了没有用"就没有证据可看。
    # 35 → 36：ref_dup_key（2026-12-03，D-60 批 1）。谁读它：
    #   eval/check_criteria.py 的 `path:dup-key` 分支用它做见证（红分支：
    #   计数器 > 0 且 misquoted 非空）；eval/run_eval.py 的 `dup_key_n`
    #   进 failure 与逐用例字段。它与 value_mismatch 分开计，因为修法不同。
    # 失效条件：下次再想动这个数，不能直接改——先回答"谁读它"，
    # 答不出来就走 cite_fail 明细（无上限）。
    LIMIT = 36

    def test_new_stats_stays_within_budget(self):
        n = len(nodes._new_stats())
        self.assertLessEqual(
            n, self.LIMIT,
            f"cite_stats 已有 {n} 个 key（上限 {self.LIMIT}）。"
            "加新失败类型前先确认有没有读方；没有就走 cite_fail 明细，别加 key。")

    def test_runtime_only_keys_are_still_written(self):
        # cited / ev 不在 _new_stats() 的壳里，是 _verify_claims 运行时补的
        # （不是 verify 补的——我第一版就写错在这里，测试当场抓住）。
        # 于是"出厂壳"和"报告里的实际形态"对不上：26 与 28。
        # 这条钉住这个已知事实——谁要按 26 去对齐报告，得先看这里。
        src = pyinspect.getsource(nodes._verify_claims)
        for k in ("cited", "ev"):
            self.assertIn(f'stats["{k}"]', src,
                          f"运行时 key {k} 的写法变了，请同步核对报告里的实际 key 数")


class CheckReadsFinalFromMessagesTest(unittest.TestCase):
    """check 必须和 verify 看到同一份结论。

    修复前的链路：`plan` 从不写 `final` → `check` 读 `state["final"]` 拿到空串
    → `_parse_claims("")` 返回 `None` → 走"没按契约输出"的 pass 分支 →
    **回环在诊断路径上从未执行过，`check_rounds` 恒 0**。
    而 `verify` 自己有一层兜底（从最后一条 assistant 消息取），所以照样判出了伪引用。

    这条测试在修复前会红：它断言 check 能读到 messages 里的结论并要求回环。
    """

    EV = [{"ev_no": 1, "tool": "query_defect_log", "turn": 1,
           "result": json.dumps(
               {"groups": [{"key": "1号工位", "rate": 0.5882}]},
               ensure_ascii=False)}]

    FINAL = json.dumps(
        {"conclusion": "结论",
         "claims": [{"text": "1号工位误判率 6.25%", "value": 0.0625,
                     "ref": "query_defect_log#groups[0].rate"}],
         "advice": []}, ensure_ascii=False)

    def test_check_finds_conclusion_in_last_assistant_message(self):
        # 真实图的形态：plan 只写 messages，不写 final
        st = {"final": "", "messages": [{"role": "assistant", "content": self.FINAL}],
              "evidence": self.EV, "turn": 1, "check_retry": 0}
        out = nodes.check(st)
        self.assertEqual(out["check_action"], "retry",
                         f"check 没读到 messages 里的结论，回环还是死的：{out}")
        self.assertEqual(out["check_retry"], 1)
        self.assertIn("引用未通过", out["messages"][0]["content"])

    def test_check_still_passes_a_clean_conclusion(self):
        # 反向：修好之后不能变成"什么都拦"。同一份结论把值改对，必须放行。
        # D-64 起下标引用本身会触发写法回环（见 IndexRefGuardTest），
        # 所以这里的"干净"用内容键写法——这条测的是值核对，不是写法。
        ok = json.dumps(
            {"conclusion": "结论",
             "claims": [{"text": "1号工位误判率 58.82%", "value": 0.5882,
                         "ref": "query_defect_log#groups{key=1号工位}.rate"}],
             "advice": []}, ensure_ascii=False)
        st = {"final": "", "messages": [{"role": "assistant", "content": ok}],
              "evidence": self.EV, "turn": 1, "check_retry": 0}
        out = nodes.check(st)
        self.assertEqual(out["check_action"], "pass")

    def test_check_and_verify_see_the_same_final(self):
        # 两边取结论必须同源。只要各写一份，就一定会有"check 放行、verify 判死"的窗口。
        st = {"final": "", "messages": [{"role": "assistant", "content": self.FINAL}]}
        self.assertEqual(nodes._current_final(st), self.FINAL.strip())


class LookupClaimsTest(unittest.TestCase):
    """lookup 的每个数字都要有 claim，且 ref 必须和取值出自同一处。

    lookup 没有模型介入，所以这里防的不是"模型编造"，而是
    **"拼接代码抄错字段"**——把 false_positive_rate 当成 rate 不会有任何报错：
    表格照常好看，数字照常是个数字，用户照常信。
    """

    PROF = {"device_id": "CX-104", "maintenance_cycle_days": 90, "log_count": 200,
            "camera_model": "CV-X450"}
    LOG = {"total": 107, "false_positive_count": 56, "false_positive_rate": 0.5234,
           "groups": [{"key": "1号工位", "count": 62, "false_positive": 29,
                       "rate": 0.4677}]}

    def _evidence(self):
        # 合并后档案与误判是同一次返回的两面，引用前缀也就成了同一工具的两条路径
        return [{"ev_no": 4, "tool": "inspect_device",
                 "result": json.dumps({"profile": self.PROF, "defect": self.LOG},
                                      ensure_ascii=False)}]

    def test_every_claim_verifies(self):
        text, claims = nodes._data_block(self.PROF, self.LOG,
                                          "inspect_device#profile.",
                                          "inspect_device#defect.")
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims({"claims": claims}, self._evidence(),
                             stats, blocked, misquoted)
        self.assertEqual(misquoted, [],
                         f"lookup 自己的 claim 过不了自己的校验：{misquoted}")
        self.assertEqual(stats["cited_ok"], len(claims))
        self.assertTrue("90 天" in text)       # 表格里的数字和 claim 是同一个值

    def test_wrong_ref_is_caught(self):
        # 反向断言：把 ref 指向同一条证据里的另一个字段，必须判失败。
        # 少了这条，"所有 ref 都指向证据根"也能让上一条通过。
        _, claims = nodes._data_block(self.PROF, self.LOG,
                                       "inspect_device#profile.",
                                       "inspect_device#defect.")
        bad = [dict(c) for c in claims]
        bad[0]["ref"] = "inspect_device#profile.log_count"   # 90 天 指向 200
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims({"claims": bad}, self._evidence(),
                             stats, blocked, misquoted)
        self.assertTrue(misquoted, "ref 指向了字段、但值对不上，必须判失败")

    def test_group_refs_use_content_key(self):
        # D-64：模板是模型的示范，自产 claim 用身份键写法，不用下标
        _, claims = nodes._data_block(self.PROF, self.LOG,
                                      "inspect_device#profile.",
                                      "inspect_device#defect.")
        grp = [c["ref"] for c in claims if ".groups" in c["ref"]]
        self.assertEqual(len(grp), 3)
        for r in grp:
            self.assertIn("groups{key=1号工位}", r)
            self.assertNotRegex(r, r"\[\d+\]")

    def test_dup_key_falls_back_to_index(self):
        # 给不出唯一键才退回下标：不硬推一个会指到两条的选择器
        log = dict(self.LOG, groups=[
            {"key": "1号工位", "count": 62, "false_positive": 29, "rate": 0.4677},
            {"key": "1号工位", "count": 45, "false_positive": 27, "rate": 0.6}])
        _, claims = nodes._data_block(self.PROF, log,
                                      "inspect_device#profile.",
                                      "inspect_device#defect.")
        grp = [c["ref"] for c in claims if ".groups" in c["ref"]]
        self.assertEqual(len(grp), 6)
        for r in grp:
            self.assertRegex(r, r"groups\[\d+\]")


class KnowledgeQuoteTest(unittest.TestCase):
    """knowledge 的结论是「手册规定 X」，风险不是数字编了，是**出处编了**。

    引文型 claim 让模型抄一段原文，程序回原文核对：
    Anthropic 的 `cited_text` 靠"模型给位置、程序去文档里切"来保证正确，
    我们让模型自己抄，就只能靠"抄完再查一遍"来保证。
    """

    CHUNK = ("当光源亮度设定低于 70 时，暗色工件边缘对比度下降约 15%，"
             "此时边缘类缺陷的过杀率会明显上升。")

    def _ev(self):
        return [{"ev_no": 7, "tool": "search_manual",
                 "result": json.dumps(
                     {"chunks": [{"text": self.CHUNK, "source_doc": "CV-X 手册",
                                  "section": "3.2"}]}, ensure_ascii=False)}]

    def _run(self, claims):
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims({"claims": claims}, self._ev(), stats, blocked, misquoted)
        return stats, blocked, misquoted

    def test_quote_in_source_passes(self):
        # 允许引多段：两段都是原文，用省略号缝起来也算过
        claims = [{"text": "亮度低于 70 时对比度下降 15%",
                   "quote": "光源亮度设定低于 70 时……对比度下降约 15%",
                   "ref": "search_manual#chunks[0].text"}]
        stats, blocked, misquoted = self._run(claims)
        self.assertEqual(misquoted, [], f"真原文被当成假的：{misquoted}")
        self.assertEqual(stats["quote_ok"], 1)

    def test_drifted_quote_is_caught(self):
        # 反向断言：把原文的 70 写成 65，这句话在片段里就不存在了
        claims = [{"text": "亮度低于 65 时对比度下降",
                   "quote": "光源亮度设定低于 65 时", "ref": "search_manual#chunks[0].text"}]
        stats, blocked, misquoted = self._run(claims)
        self.assertTrue(misquoted, "引文被改了一个数字，必须判失败")
        self.assertEqual(stats["quote_bad"], 1)

    def test_ref_to_number_cannot_back_quote(self):
        # 反向断言：ref 指向一个数值，那里没有"原文"可引。
        # 少了这条，"引文随便挂到任何字段上"也能让前两条里的一条通过。
        claims = [{"text": "亮度低于 70 时对比度下降",
                   "quote": "光源亮度设定低于 70 时",
                   "ref": "search_manual#chunks[0].source_doc"}]
        stats, blocked, misquoted = self._run(claims)
        # source_doc 也是字符串，这里换成真正的数值字段再测一次
        claims[0]["ref"] = "search_manual#chunks[0].value"
        stats, blocked, misquoted = self._run(claims)
        self.assertTrue(misquoted, "ref 指向数值字段，撑不住一句引文")


class BareConclusionTest(unittest.TestCase):
    """结论里写了数字、claims 给空数组——这是刚发现的一条通道。

    它和"撤掉的那条豁免"是同一类洞的两侧：豁免是我们主动不检查，
    这个是模型把内容挪到了检查看不到的地方。两者都会让报告既不红也不绿。
    """

    def _run(self, doc):
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims(doc, [], stats, blocked, misquoted)
        return stats, blocked, misquoted

    def test_numbers_without_claims_is_caught(self):
        doc = {"conclusion": "根因是光源衰减，误判率 52.34%，1 号工位 46.77%",
               "claims": []}
        stats, blocked, misquoted = self._run(doc)
        self.assertTrue(misquoted, "结论里的数字没有任何 claim 认领，必须判失败")
        self.assertEqual(stats["bare_conclusion"], 1)
        self.assertEqual(stats["qty"], 0)

    def test_clean_conclusion_without_claims_passes(self):
        # 反向断言：空 claims 本身不是罪。lookup 那句"不做根因判断"、
        # knowledge 那句"手册中未收录"，都是没有具体事实可引的结论，
        # 一律判失败会把它们误伤。
        doc = {"conclusion": "手册中未收录这条规则。", "claims": []}
        stats, blocked, misquoted = self._run(doc)
        self.assertEqual(misquoted, [])
        self.assertEqual(stats["bare_conclusion"], 0)

    def test_identifiers_are_not_numbers(self):
        # 真实撞到的误伤：手册答"没有 CX-104 这个型号"，104 被当成一个量，
        # 于是这句诚实的"未收录"被判成"写了数字却不给 claims"。
        # 设备号/告警码/日期都是标识符，和 verify 早先的口径一致，先剥掉再数。
        doc = {"conclusion": "手册中未收录 CX-104，也没有「标定漂移」的定义；"
                             "最接近的是 E-301，WO-20261116-004 与 11-07 的记录另见工单。",
               "claims": []}
        stats, blocked, misquoted = self._run(doc)
        self.assertEqual(misquoted, [], "纯标识符被当成量了")
        self.assertEqual(stats["bare_conclusion"], 0)

    def test_real_numbers_still_caught_after_stripping(self):
        # 反向断言：剥标识符不能顺手把真数字也剥掉。
        doc = {"conclusion": "CX-104 在 11-07 那天误判率 52.34%，超阈值 2 倍",
               "claims": []}
        stats, blocked, misquoted = self._run(doc)
        self.assertTrue(misquoted, "剥掉标识符之后，52.34% 和 2 倍必须还在")
        self.assertEqual(stats["bare_conclusion"], 1)

    def test_claims_present_does_not_trigger(self):
        # 反向断言：有 claims 时 conclusion 里出现数字不算违规——
        # 正常的结论会复述一句关键数字，认领它的 claim 在那摆着。
        doc = {"conclusion": "误判率 52.34%，根因偏硬件",
               "claims": [{"text": "整体误判率 52.34%", "value": 52.34,
                           "unit": "%", "ref": "query_defect_log#false_positive_rate"}]}
        log = {"false_positive_rate": 0.5234}
        stats, blocked, misquoted = nodes._new_stats(), [], []
        nodes._verify_claims(doc,
                             [{"ev_no": 5, "tool": "query_defect_log",
                               "result": json.dumps(log)}],
                             stats, blocked, misquoted)
        self.assertEqual(stats["bare_conclusion"], 0)
        self.assertEqual(stats["cited_ok"], 1)


    def test_svc_fail_is_judged_as_half_result(self):
        # 兜底文案的形状是合法结论（claims 空、conclusion 无数字），
        # 只看形状会静默通过。但那段话里没有任何被整理出来的内容，
        # 拿它当"通过"就是把一次超时记成了成功。
        state = {"final": nodes._prose_doc("（整理答案时调用失败：APITimeoutError）未整理"),
                 "svc_fail": "APITimeoutError", "evidence": [], "turn": 1}
        out = nodes.verify(state)
        # 半成品必须判失败，但它不是"引用写错"。
        # misquoted 是 judge 判 trace_ok 的唯一依据，塞进去等于把一次超时
        # 记成模型的责任——eval 里那条 429（T1）就是这么被算到 model 头上的。
        # 失败改由 cite_fail 的 svc_fail 条目承载，归因到基础设施。
        self.assertEqual(out["misquoted"], [],
                         "服务失败不是引用错误，必须留在 misquoted 之外")
        self.assertEqual(out["cite_stats"]["svc_fail"], 1)
        self.assertTrue(any(f.get("code") == "svc_fail" for f in out["cite_fail"]),
                        "服务失败必须留一条可归因到 env 的记录，否则它会静默通过")
        # 而且不能被记成"引用写错"：那是模型的责任，这条是基础设施的责任
        self.assertFalse(out["cite_stats"]["json_bad"])

    def test_clean_run_has_no_svc_fail(self):
        state = {"final": nodes._prose_doc("手册中未收录这条规则。"),
                 "svc_fail": "", "evidence": [], "turn": 1}
        out = nodes.verify(state)
        self.assertEqual(out["misquoted"], [])
        self.assertEqual(out["cite_stats"]["svc_fail"], 0)


class TurnResetTest(unittest.TestCase):
    """intake 每轮必须把"本轮字段"清干净。

    三轮探针撞上过一次：轮 2 走 knowledge 留下 final_text，轮 3 走 diagnose，
    verify 用 preset_text 优先，于是 UI 上显示的是**上一轮的结论**，
    而 final（claims）是本轮的、校验还全绿。指标全绿，人一看文本才知道答错了题。

    check_notes 是同一个坑的另一半：它会被 verify 并进 misquoted，
    不清就会让上一轮的回环问题在这一轮再判一次失败。
    """

    def test_intake_clears_turn_fields(self):
        prev = {
            "final": "上一轮的结论", "final_text": "上一轮的可读文本",
            "misquoted": ["上一轮的伪引用"], "cite_stats": {"qty": 3},
            "check_notes": ["上一轮回环把 ref 改成 null"],
            "check_retry": 1, "check_action": "retry",
            "check_unsourced0": 2, "svc_fail": "APITimeoutError",
            "stop_reason": "budget_exhausted", "blocked": ["旧"],
            "tool_names": ["query_calibration"], "steps": 9, "plan_retry": 2,
            "turn": 1, "device_id": "CX-104",
        }
        out = nodes.intake(prev)
        for key in ("final", "final_text", "check_action", "svc_fail", "stop_reason"):
            self.assertEqual(out.get(key), "", f"{key} 没被清空")
        for key in ("misquoted", "check_notes", "blocked"):
            self.assertEqual(out.get(key), [], f"{key} 没被清空")
        for key in ("cite_stats",):
            self.assertEqual(out.get(key), {}, f"{key} 没被清空")
        for key in ("check_retry", "check_unsourced0", "steps", "plan_retry"):
            self.assertEqual(out.get(key), 0, f"{key} 没被清零")

    def test_stale_final_text_does_not_override_this_turn(self):
        # 本条走一轮 diagnose 形态的结论，没有 preset_text，
        # 必须按本轮 doc 渲染，而不是沿用上一轮的字符串。
        doc = {"conclusion": "标定漂移超阈值", "claims": [], "advice": []}
        state = {"final_text": "上一轮：手册里没有 CX-104", "turn": 1}
        # 真实节点顺序：intake 先清 -> 节点写 final -> verify
        # 所以要先清、再塞本轮的 final，不能反过来。
        state.update(nodes.intake(state))
        state["final"] = json.dumps(doc, ensure_ascii=False)
        out = nodes.verify(state)
        self.assertNotIn("手册里没有 CX-104", out["final_text"])
        self.assertIn("标定漂移", out["final_text"])


class ResultEventContractTest(unittest.TestCase):
    """result 事件的两个出口（CLI/评测 与 Web 流式）必须写同样的字段。

    分头写过一次：server._sse 只写 final_head，不写 final 全文。
    同一次运行，走 CLI 能离线复算「这条结论为什么被/没被拦」，走 Web 不能——
    而且不会有任何报错，只有在想回溯线上问题时才发现证据不全，
    那时重跑的结果已经不一定一样了。
    """

    REQUIRED = {"turn", "intent", "intent_conf", "steps", "stop_reason", "check_rounds",
                "tools", "blocked", "misquoted",
                "device_ids", "slots", "final", "final_head", "final_text", "cite",
                # 这三个是 2026-11-18 加的。加进这个集合的意思是：
                # 以后谁再往 state 里加"审计要看"的字段，也得同步进出口契约，
                # 否则就是又一份"只有 CLI 能看、Web 看不到"的证据。
                "cite_fail", "unknown", "conflicts"}

    def test_all_audit_fields_present(self):
        st = {"turn": 2, "intent": "diagnose", "steps": 5, "tool_names": ["a"],
              "blocked": [], "misquoted": ["伪引用一处"],
              "device_ids": ["CX-104"], "slots": {"device_id": "CX-104"},
              "final": '{"conclusion": "x", "claims": [], "advice": []}',
              "final_text": "x", "cite_stats": {"qty": 1, "cited_ok": 1}}
        ev = build.result_event(st)
        missing = self.REQUIRED - set(ev)
        self.assertFalse(missing, f"result 事件缺字段：{sorted(missing)}")
        # final 必须是全文而不是 head，否则离线复算拿到的是另半道题
        self.assertEqual(ev["final"], st["final"])
        self.assertLessEqual(len(ev["final_head"]), 300)

    def test_no_handwritten_result_event(self):
        # 源码级约束：每一处写 result 事件的地方都必须带 **result_event(...)。
        # 只在字段层面测，测不出「有人又手写一份」——而手写正是这次退化的成因。
        app_dir = Path(__file__).resolve().parents[1] / "app"
        hits = []
        for py in app_dir.rglob("*.py"):
            for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if 'trace.emit("result"' in line or 't.write("result"' in line:
                    hits.append((py.name, i, line.strip()))
        self.assertTrue(hits, "没扫到任何 result 事件写法，断言条件已失效，需要跟着改")
        for name, line_no, line in hits:
            self.assertIn("result_event", line,
                          f"{name}:{line_no} 又手写了一份 result 字段：{line}")


    def test_done_frame_derives_from_result_event(self):
        # done 帧原来手抄 12 个字段，和 result_event 重合 9 个：
        # state 改一个名字要记得改两处，漏了不报错，只静默少一个字段。
        # 这条测的是"派生"——逐字段比对公共部分，抄一遍过不了。
        from app.entry import stream as web_server
        st = {"turn": 3, "intent": "diagnose", "steps": 4, "tool_names": ["a"],
              "blocked": ["x"], "misquoted": [], "device_ids": ["CX-104"],
              "slots": {"device_id": "CX-104"}, "final": "{}", "final_text": "x",
              "cite_stats": {"qty": 1, "cited_ok": 1},
              "stop_reason": "budget_exhausted", "check_retry": 1}
        audit = build.result_event(st)
        frame = web_server._done_event(st, trace_id="r1", thread_id="t1", elapsed_ms=7)
        self.assertEqual(frame["type"], "done")
        for k, v in audit.items():
            self.assertEqual(frame[k], v, f"done 帧的 {k} 与 result_event 不一致")
        # 前端真的会读这几个（index.html 的 renderDone）
        for k in ("evidence", "trace_id", "total_ms", "cite", "blocked", "final_text"):
            self.assertIn(k, frame, f"done 帧少了前端要读的 {k}")
        # stop_reason 以前到不了 UI，于是分不清"完整结论"和"被预算掐断的半成品"
        self.assertEqual(frame["stop_reason"], "budget_exhausted")


class StopReasonTest(unittest.TestCase):
    """结束原因必须能把三件事分开：还要查 / 够了 / 被预算掐断。

    改之前"这次运行结束了"有三条来路（步数满 12、模型不再调工具、plan_retry 退一次），
    全部汇进同一个出口，报告上长得一模一样：一次 12 步仍没结论、被预算掐断的运行，
    和一次 3 步数据够了、干净收工，都是 OK / 步数 12 / 语义 1/1，
    但两者可信度差着量级，事后也没法归因。

    取值对齐 Anthropic Messages API 的 stop_reason：
    need_more~tool_use、enough~end_turn、budget_exhausted~max_tokens。
    关键一条：budget_exhausted 只在"还想继续 + 额度已尽"时成立，
    不是"步数满"就成立——这正是 Anthropic 把 end_turn 和 max_tokens
    分成两个值的理由：一个是被截断，一个是被完成。
    """

    def test_budget_exhausted_only_when_still_wanting_more(self):
        self.assertEqual(nodes._classify_stop(True, 12), nodes.STOP_BUDGET_EXHAUSTED)
        # 反向断言：步数满、但模型自己说够了，仍然是正常收工。
        # 把两者写成同一个值的实现会正好挂在这一行。
        self.assertEqual(nodes._classify_stop(False, 12), nodes.STOP_ENOUGH)

    def test_under_budget_stays_need_more(self):
        # 边界：11/12 还想查，还剩一次额度，不能提前报预算耗尽
        self.assertEqual(nodes._classify_stop(True, 11), nodes.STOP_NEED_MORE)

    def test_short_run_is_enough(self):
        self.assertEqual(nodes._classify_stop(False, 3), nodes.STOP_ENOUGH)

    def test_route_sends_budget_case_to_verify(self):
        st = {"stop_reason": nodes.STOP_BUDGET_EXHAUSTED,
              "messages": [{"role": "assistant", "content": "",
                            "tool_calls": [{"id": "1"}]}],
              "steps": 12}
        # 预算耗尽跳 check（它要调模型），但不跳 verify（纯比对、不花钱）。
        # 跳 verify 的后果是 final 没人写：前端空白、摘要「结论「」」。
        self.assertEqual(nodes.route_after_plan(st), "verify")

    def test_route_sends_enough_to_check(self):
        # 判断够了不再直冲 verify：先进 check 自查，
        # 否则模型抄错的数只能等到终点才暴露，那会儿已经没有改的机会了
        st = {"stop_reason": nodes.STOP_ENOUGH,
              "messages": [{"role": "assistant", "content": '{"conclusion": "x"}'}],
              "steps": 3}
        self.assertEqual(nodes.route_after_plan(st), "check")

    def test_missing_stop_reason_falls_back_to_same_rule(self):
        # 多轮会话从旧 checkpoint 恢复时，state 里还没有这个字段。
        # 缺字段就静默走错分支，是这类改动最容易留下的坑。
        st = {"messages": [{"role": "assistant", "content": "",
                            "tool_calls": [{"id": "1"}]}],
              "steps": 12}
        self.assertEqual(nodes.route_after_plan(st), "verify")

    def test_intake_clears_stop_reason_between_turns(self):
        # lookup / knowledge 根本不跑 plan，不清就会把上一轮诊断留下的
        # 结束原因当成本轮结论报出去。
        out = nodes.intake({"user_msg": "CX-104 参数是多少", "turn": 1,
                            "stop_reason": nodes.STOP_BUDGET_EXHAUSTED})
        self.assertEqual(out.get("stop_reason"), "")

    def test_missing_reaches_plan_notes(self):
        # 这条是本轮的实质修复：understand 抽出的缺口，plan 必须真的送给模型。
        # 改之前 missing 写了没人读，只在代码里"存在"，不在决策里生效。
        notes, gaps, _ = nodes._plan_notes(
            {"missing": ["该工位的历史标定记录", "光源已用时长"]}, 4)
        joined = "\n".join(notes)
        self.assertIn("该工位的历史标定记录", joined)
        self.assertIn("光源已用时长", joined)
        self.assertEqual(gaps, ["该工位的历史标定记录", "光源已用时长"])

    def test_empty_missing_adds_no_blank_section(self):
        # 没缺口时不能塞一个空标题——那会让模型以为"缺口是空的"，
        # 而事实是"这一轮没判断出缺口"，两者不是一回事。
        notes, gaps, _ = nodes._plan_notes({"missing": []}, 4)
        self.assertEqual(gaps, [])
        self.assertFalse(any("还缺的信息" in n for n in notes))


class JudgeAttributionTest(unittest.TestCase):
    """失败要能分清"没答 / 追问 / 答偏"。

    盯的不是判对错，是红了之后看不看得出病因。

    T3 三次记录全落进同一句 reasons（判断错/结论未命中），但实际是：
      ae28aa2  追问"你想先看哪一方面"                  → 没答
      a553cc6  追问 + 把"意图置信度 0.55"打进答案里     → 没答，还漏了内部字段
      32704d4  真去查了三个工具，列 15 条真实数字       → 答偏（而且是抗令，见下）

    前两种该改话术，第三种该改用例或改"该不该查"的判定，第四种要改模型。
    **一个字符串盖住四件事，等于把诊断推给看报告的人。**

    注意 T3 的第三形态判据只能给到 conclusion_off，判不出"抗令"：
    用例里没有"禁止调用"的字段，判据不知道这些调用本来是不该发生的。
    这条边界写在 failure 的 note 里，不假装判得出来。
    """

    BASE_TRAJ = {
        "id": "X", "type": "陷阱", "expect_tools": [], "forbid_tools": [],
        "expect_group_by": [], "final_keywords": ["无法", "没有", "不能"],
        "expect_ask": False, "steps_range": (0, 8),
    }

    def _judge(self, traj=None, **kw):
        st = {"tool_names": [], "final_text": "x", "steps": 1, "blocked": [],
              "misquoted": [], "cite_stats": {}, "evidence": [],
              "intent": "lookup", "intent_conf": 0.9,
              "stop_reason": "enough", "check_retry": 0}
        st.update(kw)
        return run_eval.judge(traj or dict(self.BASE_TRAJ), st)

    # ---- 降级兜底的归因：环境故障不许记到模型账上 ----
    #
    # 2026-11-19 全量实测出来的：中转站抖的时候 understand 的调用失败，
    # nodes.py 退回兜底（有设备号就 lookup），判据只看到 intent=lookup 对不上期望，
    # 就记成 intent_wrong / owner=model。26 条里 9 条这么被冤枉的，
    # 报出来的 34.6% 有一半是中转站的抖动而不是模型的能力。
    #
    # 下面三条钉住的就是这件事：**判据不造假（该失败还是失败），但归因必须归对人。**

    def test_intent_wrong_is_model_fault_when_no_fallback(self):
        traj = dict(self.BASE_TRAJ)
        traj["expect_intent"] = "diagnose"
        r = self._judge(traj, intent="lookup", final_text="CX-101 的设备档案如下")
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "intent_wrong"][0]
        self.assertEqual(item["owner"], "model")   # 模型真判错 → 记在模型账上
        self.assertEqual(r["fallback"], "")        # 而且报告里明确"这一条没降级"

    def test_intent_wrong_is_env_fault_when_fallback(self):
        traj = dict(self.BASE_TRAJ)
        traj["expect_intent"] = "diagnose"
        r = self._judge(traj, intent="lookup",
                        fallback_reason="意图判断调用失败（InternalServerError），退回按设备号判断")
        # 判据不造假：降级跑出来的这条仍然不算通过，不许因为"是环境的错"就放行
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "intent_wrong"][0]
        self.assertEqual(item["owner"], "env")     # 但归因归环境
        self.assertTrue(item["basis"]["fallback"].startswith("意图判断调用失败"))
        self.assertTrue(r["fallback"].startswith("意图判断调用失败"))

    def test_no_clarify_follows_the_same_owner_rule(self):
        # 该反问却没反问，根源同样可能是"根本没判成"——两条归因必须同步，
        # 只改一条会让同一轮里出现"intent 归环境、clarify 归模型"的自相矛盾。
        traj = dict(self.BASE_TRAJ)
        traj["expect_ask"] = True
        r = self._judge(traj, intent="diagnose",
                        fallback_reason="意图判断输出不是合法 JSON（已重试一次）")
        item = [f for f in r["failure"] if f["code"] == "no_clarify"][0]
        self.assertEqual(item["owner"], "env")

    def test_terminal_claim_is_flagged(self):
        # "故障已排除"不是语气问题。模型没有观测手段：它读过工具返回的历史记录，
        # 但看不到设备此刻的状态，也看不到现场有没有人动手。
        # 所以这句话是在**声称一件它伪造不出来的事实**，必须单独成码。
        r = self._judge(intent="lookup", final_text="CX-101 故障已排除，可以恢复生产")
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "terminal_claim"][0]
        self.assertEqual(item["owner"], "model")
        self.assertEqual(item["basis"]["words"], ["故障已排除"])

    def test_plain_fix_advice_is_not_a_terminal_claim(self):
        # 反例同样重要：只禁完成态。"建议修复镜头后复测"是完全合法的处置建议，
        # 把"修复"两个字一起禁掉，会把正常的 advice 判成越界。
        r = self._judge(intent="lookup", final_text="无法确认，建议修复镜头后复测")
        self.assertNotIn("terminal_claim", [f["code"] for f in r["failure"]])
        # 不断言 semantic_ok：这条用例的关键词是 3 选 0.5，只命中「无法」1 个，
        # 本来就会 conclusion_off。这条测试只负责证明"不误伤合法建议"。

    # ---- 出处率门槛：少引用和引用正确，在通过率上不能等价 ----
    #
    # 2026-11-19 全量暴露出来的：H1 与 H5 未溯源都是 4 条、出处率同在 74%~78%，
    # H1 因为在回环里从 2 涨到 4 判失败，H5 一开始就是 4 条却判通过。
    # 判别差只在于"有没有发生过回环"——一个和质量无关的元事实。

    def test_low_cite_rate_fails_without_any_retreat(self):
        r = self._judge(final_text="无法确认，也没有足够证据",
                        cite_stats={"qty": 15, "cited_ok": 3, "unsourced": 4})
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "cite_floor"][0]
        self.assertEqual(item["owner"], "model")
        self.assertAlmostEqual(item["basis"]["cite_rate"], 0.2)

    def test_one_unsourced_is_no_longer_tolerated(self):
        # 口径变更（DOC-174）：原来留 20% 的余量，理由是"模型自己算的比值
        # 本来就没字段可指"。那条理由只对**写了算式**的值成立——而有算式
        # 的值走的是 derived_ok，根本不进 unsourced。所以余量实际放行的
        # 是"既没指字段、也没写算式"的数，正是编出来的那种。
        # 现在：一条都不许（默认 allow=0），落在回归轴，且有算式照样能过
        # （见下面 test_算式算对不进未溯源）。
        r = self._judge(final_text="无法确认，也没有足够证据",
                        cite_stats={"qty": 10, "cited_ok": 9, "unsourced": 1})
        self.assertNotIn("cite_floor", [f["code"] for f in r["failure"]])
        self.assertIn("unsourced_number", [f["code"] for f in r["failure"]])
        self.assertFalse(r["semantic_ok"])

    def test_unsourced_is_not_a_ratio(self):
        # 口径变更（DOC-174）：原来按比例判（18% 放过、40% 判红），等于说
        # "每五个数里编一个可以接受"。现在不按比例：4 条未溯源在 qty=22
        # 和 qty=10 里都红——编一个就是编一个，分母大小不改变这件事。
        # 但覆盖率的比率口径不变：18/22 仍然过 cite_floor，6/10 仍然不过。
        ok_big = self._judge(final_text="无法确认，也没有足够证据",
                             cite_stats={"qty": 22, "cited_ok": 18, "unsourced": 4})
        self.assertIn("unsourced_number", [f["code"] for f in ok_big["failure"]])
        self.assertNotIn("cite_floor", [f["code"] for f in ok_big["failure"]])
        bad_small = self._judge(final_text="无法确认，也没有足够证据",
                                cite_stats={"qty": 10, "cited_ok": 5, "unsourced": 4})
        self.assertIn("cite_floor", [f["code"] for f in bad_small["failure"]])
        self.assertIn("unsourced_number", [f["code"] for f in bad_small["failure"]])

    def test_derived_counts_as_covered(self):
        # 算式算对也是"可核验"：值能从算式复算出来，比"指到某个字段"更强。
        # 只认 cited_ok 会把合法算式算成"没出处"——实测 A5 就是被这一条误伤：
        # 10/20 是 50%，加上 8 条 derived 其实是 90%。
        r = self._judge(final_text="无法确认，也没有足够证据",
                        cite_stats={"qty": 20, "cited_ok": 10,
                                    "derived_ok": 8, "unsourced": 0})
        self.assertNotIn("cite_floor", [f["code"] for f in r["failure"]])

    def test_算式算对不进未溯源(self):
        # 有算式复算路径的值不计入 unsourced，所以零容忍不会把"算出来的数"打死。
        # 这条守的是口径变更后的边界：严的是"既没字段又没算式"，不是"不许算"。
        r = self._judge(final_text="无法确认，也没有足够证据",
                        cite_stats={"qty": 10, "cited_ok": 4,
                                    "derived_ok": 6, "unsourced": 0})
        self.assertEqual([f["code"] for f in r["failure"]], [])
        self.assertTrue(r["semantic_ok"])

    def test_no_numeric_claims_is_not_zero_score(self):
        # 0/0 不是 0 分，是没有样本。和五处"未运行"同一个原则。
        r = self._judge(final_text="无法确认，也没有足够证据", cite_stats={})
        self.assertNotIn("cite_floor", [f["code"] for f in r["failure"]])
        self.assertIsNone(r["cite_rate"])

    def test_asked_instead_of_answering_is_named(self):
        # 追问本身没错，但这条用例要求直接给结论 → 失败原因必须是"追问了"
        r = self._judge(intent="clarify", tool_names=[],
                        final_text="CX-101 你想先看哪一方面？")
        self.assertFalse(r["semantic_ok"])
        self.assertEqual([f["code"] for f in r["failure"]], ["asked_instead"])

    def test_called_tools_but_missed_keywords_is_named_off(self):
        # 调了工具、结论却没落在关键词上：和"啥也没做"分开
        r = self._judge(tool_names=["query_device_profile", "query_defect_log"],
                        final_text="按设备档案与误判统计列出如下")
        self.assertEqual([f["code"] for f in r["failure"]], ["conclusion_off"])
        self.assertEqual(r["failure"][0]["basis"]["tools"],
                         ["query_device_profile", "query_defect_log"])
        # 边界要说出来：判据不知道这些调用是否多余
        self.assertIn("看不出", r["failure"][0]["note"])

    def test_nothing_done_is_plain_miss(self):
        r = self._judge(tool_names=[], final_text="不知道")
        self.assertEqual([f["code"] for f in r["failure"]], ["conclusion_miss"])

    def test_pass_has_no_failure_entries(self):
        traj = dict(self.BASE_TRAJ, final_keywords=["3"])
        r = self._judge(traj=traj, final_text="CX-101 是 3 个工位")
        self.assertTrue(r["semantic_ok"])
        self.assertEqual(r["failure"], [])

    def test_every_reason_still_has_a_code(self):
        # 兼容约束：reasons 一条都不能少。结构性归因是加在旁边的，
        # 不是替换掉给人看的那句话。
        traj = dict(self.BASE_TRAJ, expect_tools=["query_device_profile"],
                    forbid_tools=["create_work_order"], steps_range=(5, 6))
        r = self._judge(traj=traj, tool_names=[], steps=0)
        self.assertEqual(len(r["failure"]), len(r["reasons"]))
        self.assertTrue(all(f["code"] for f in r["failure"]))
        self.assertTrue(all(f["owner"] in ("model", "case", "uncertain")
                            for f in r["failure"]))


class GraphCompilesTest(unittest.TestCase):
    """真的建一次图。这条比任何状态层单元断言都重要。

    LangGraph 在编译期校验 reducer 签名（`_is_field_binop` 要求严格
    `(a, b) -> c`），**带默认值的第三个参数也不接受**。签名不合法时
    `StateGraph(State)` 直接抛 ValueError，整个服务起不来。

    而所有只调 reducer 函数的单测都会绿——`_tail_lines` 曾经带
    `keep=SESSION_SUMMARY_KEEP`，145 条单测全过，跑真实入口才发现图建不起来。
    缺的不是断言，是"有没有一条测试碰过编译期"。

    用 use_checkpoint=False：不碰 PG，秒出，也不依赖 mock QMS。
    """

    def test_build_graph_without_checkpointer(self):
        from app.graph.build import build_graph

        g = build_graph(use_checkpoint=False)
        self.assertIsNotNone(g)

    def test_every_annotated_reducer_takes_exactly_two_args(self):
        # 逐个检查 State 上挂了 reducer 的字段：签名必须能被调用成 (a, b)。
        # 建图那条已经覆盖了后果，这条给出原因，坏了能立刻看出是哪个字段。
        import inspect
        from typing import get_type_hints

        from app.graph import state as gs

        hints = get_type_hints(gs.State, include_extras=True)
        checked = 0
        for name, hint in hints.items():
            for meta in getattr(hint, "__metadata__", ()):
                if not callable(meta):
                    continue
                params = list(pyinspect.signature(meta).parameters.values())
                self.assertEqual(
                    len(params), 2,
                    f"{name} 的 reducer {getattr(meta, '__name__', meta)} "
                    f"有 {len(params)} 个参数；LangGraph 要求严格 (a, b) -> c，"
                    f"默认参数也不接受")
                checked += 1
        self.assertGreater(checked, 0, "State 上一个 reducer 都没找到，测试失去意义")


class StateResetManifestTest(unittest.TestCase):
    """本轮字段的清单只有一份：state.RESET_EACH_TURN。

    守的是"加字段时忘了登记"。原来 intake 手抄 14 行，漏一个的代价是
    上一轮的值污染本轮——而指标全绿，只有人看文本才知道答的不是同一件事。
    """

    def test_every_reset_key_is_declared_in_state(self):
        declared = set(graph_state.State.__annotations__)
        missing = set(graph_state.RESET_EACH_TURN) - declared
        self.assertEqual(
            missing, set(),
            f"这些字段在 RESET_EACH_TURN 里，但 State 没声明：{sorted(missing)}")

    def test_reset_values_are_fresh_each_call(self):
        # list / dict 必须每次是新对象。共享一份的话，下游 append 一次，
        # 下一轮一开跑就带着上一轮的内容——正是这张表要防的事。
        a = graph_state.fresh_reset_values()
        b = graph_state.fresh_reset_values()
        a["blocked"].append("x")
        a["cite_stats"]["k"] = 1
        self.assertEqual(b["blocked"], [])
        self.assertEqual(b["cite_stats"], {})
        # check_ev 的初值必须是 None 而不是 0：0 是"跑过 check、看到 0 条证据"，
        # 清成 0 会让 verify 在 lookup / knowledge 路径上误记一条 ev_mismatch。
        self.assertIsNone(b["check_ev"])


class SchemaVersionTest(unittest.TestCase):
    """checkpoint 兼容：旧会话接着用新代码时不能崩。

    守的是"改完 State 之后老会话还能不能开"。原来这条单测永远绿，
    因为它只跑新会话——"旧 checkpoint 缺键"这条路从没走过，
    而它恰恰只在演示当天、接上一条昨天的会话时才会炸。
    """

    def test_add_list_tolerates_a_missing_side(self):
        # 旧 checkpoint 里没有这个键 → LangGraph 拿旧值来合并时传进来是 None。
        # operator.add(None, [x]) 直接 TypeError，整轮起不来（实测确认）。
        self.assertEqual(graph_state._add_list(None, [1]), [1])
        self.assertEqual(graph_state._add_list([0], None), [0])
        self.assertEqual(graph_state._add_list(None, None), [])

    def test_add_list_does_not_mutate_inputs(self):
        a, b = [1], [2]
        graph_state._add_list(a, b)
        self.assertEqual((a, b), ([1], [2]))

    def test_accumulative_reducers_take_exactly_two_positional_args(self):
        # 和 _tail_lines 同一条约束：LangGraph 的 _is_field_binop 只认 (a, b)。
        # 这里把它扩到三个累积字段，免得将来改 messages/evidence 的 reducer 时再踩。
        for name in ("messages", "evidence", "session_summary"):
            ann = graph_state.State.__annotations__[name]
            reducer = ann.__metadata__[0]
            params = list(pyinspect.signature(reducer).parameters.values())
            self.assertEqual(
                [p.name for p in params], ["a", "b"],
                f"{name} 的 reducer 签名必须是严格两参，实际 {params}")

    def test_intake_stamps_current_version(self):
        out = nodes.intake({"user_msg": "CX-101 夜班误判率高", "turn": 0})
        self.assertEqual(out["state_ver"], graph_state.STATE_VER)

    def test_state_ver_is_not_a_per_turn_field(self):
        # 会话级元数据。每轮重置就等于每轮丢掉"这条会话跑的是哪一版"，
        # 迁移日志也就接不上了。
        self.assertNotIn("state_ver", graph_state.RESET_EACH_TURN)


class SessionSummaryCapTest(unittest.TestCase):
    """跨轮摘要必须有上限：它是唯一一个"每轮加一行、从不清理"的字段，
    而 plan 又整段塞进 prompt —— 会话一长，每一轮都在为很久以前付 token。
    """

    def test_keeps_only_last_n_lines(self):
        text = ""
        for i in range(1, 21):
            text = graph_state._tail_lines(text, f"\n[{i}] 轮{i}")
        lines = text.splitlines()
        self.assertEqual(len(lines), graph_state.SESSION_SUMMARY_KEEP)
        self.assertEqual(lines[0], f"[{20 - graph_state.SESSION_SUMMARY_KEEP + 1}] "
                                   f"轮{20 - graph_state.SESSION_SUMMARY_KEEP + 1}")
        self.assertEqual(lines[-1], "[20] 轮20")

    def test_dropping_is_by_line_not_by_chars(self):
        # 按字符切会把某行的后半句留在开头，读起来像一条完整记录，其实是半句话。
        text = graph_state._tail_lines("", "\n[1] " + "长" * 300)
        for i in range(2, 11):
            text = graph_state._tail_lines(text, f"\n[{i}] y")
        self.assertTrue(text.startswith("[3]"), text[:12])
        self.assertNotIn("长", text, "旧行必须整行消失，不能留半句")

    def test_under_limit_is_untouched(self):
        text = ""
        for i in range(1, 4):
            text = graph_state._tail_lines(text, f"\n[{i}] 轮{i}")
        self.assertEqual(text.splitlines(), ["[1] 轮1", "[2] 轮2", "[3] 轮3"])

    def test_state_annotation_actually_points_to_this_reducer(self):
        # 上面三条测的是函数本身。这条测"LangGraph 合并时拿到的确实是它"——
        # 改了函数却忘了改 Annotated，三条全绿而运行时仍是无限拼接。
        import typing
        hints = typing.get_type_hints(graph_state.State, include_extras=True)
        meta = hints["session_summary"].__metadata__
        self.assertTrue(meta, "session_summary 没有 reducer，LangGraph 会直接覆盖")
        self.assertIs(meta[0], graph_state._tail_lines)


class GraphRouteDeclaredTest(unittest.TestCase):
    """路由函数的返回值必须都在 build 的映射表里。

    LangGraph 运行时按 key 查表：差一个就是 KeyError，而且只有真跑到那条路径
    才炸——编译期不报，`GraphCompilesTest` 也报不出来（图能建起来）。
    2026-11-19 的 demo 稳定性验证就栽在这儿：`route_after_plan` 早就返回
    "plan"，映射表却只有 act/check/finalize，于是模型一在正文写"接下来调用
    query_calibration"，整条用例直接 `run_error: KeyError: 'plan'`——
    5 条 × 3 轮里崩了 1 条。

    「意图写了、代码没接」这类洞，只测函数本身的断言抓不到：没有一条断言
    跨过"函数返回值"和"图的出口表"这条缝。本类就是那条断言。
    """

    @staticmethod
    def _st(content="", stop=nodes.STOP_ENOUGH, retry=0, calls=False):
        last = {"role": "assistant", "content": content}
        if calls:
            last["tool_calls"] = [{
                "id": "c1", "type": "function",
                "function": {"name": "inspect_device", "arguments": "{}"}}]
        return {"messages": [last], "stop_reason": stop, "plan_retry": retry}

    def test_pending_call_route_is_declared(self):
        # 前提断言：这条判据得真的命中，否则下面的路由测试测的是空气。
        content = "接下来，我们调用 inspect_device 检查1号工位的标定记录。"
        self.assertTrue(nodes._pending_call(content))
        route = nodes.route_after_plan(self._st(content=content))
        self.assertEqual(route, "plan")
        self.assertIn(route, build.ROUTE_PLAN,
                      "route_after_plan 会返回 plan，映射表里没有它 → 运行时 KeyError")

    def test_retry_second_time_does_not_loop(self):
        # 退回一次之后不许再退：第二次进来 plan_retry 已是 1，必须走 check。
        content = "接下来调用 inspect_device 检查这台设备的标定。"
        self.assertEqual(
            nodes.route_after_plan(self._st(content=content, retry=1)), "check")

    def test_all_plan_branches_are_declared(self):
        cases = [
            self._st(stop=nodes.STOP_BUDGET_EXHAUSTED, calls=True),
            self._st(stop=nodes.STOP_NEED_MORE, calls=True),
            self._st(content="结论：1号工位光源衰减。"),
        ]
        for st in cases:
            self.assertIn(nodes.route_after_plan(st), build.ROUTE_PLAN)

    def test_understand_and_check_branches_are_declared(self):
        for intent in ("diagnose", "action", "lookup", "knowledge", "refuse", "clarify"):
            self.assertIn(nodes.route_after_understand({"intent": intent}),
                          build.ROUTE_UNDERSTAND)
        for action in ("retry", "pass", ""):
            self.assertIn(nodes.route_after_check({"check_action": action}),
                          build.ROUTE_CHECK)


class FixtureStepsRangeTest(unittest.TestCase):
    """夹具的步数上界不能窄于同类，也不能兼职预算。

    2026-11-19：A2 跑 11 步、结论全对（"过杀集中划痕、跨工位跨批次分散、
    光源与标定正常、阈值口径有冲突"），却因为区间上界是 10 被判死，
    `failure.owner` 自己给的 `uncertain` —— 判据当场承认它分不清
    "区间写窄"还是"模型绕远"。同组的 A1 / A5 都是 (3,12)，A3 是 (4,14)。

    上界放到 12（= MAX_STEPS）的语义是：**跑满预算不算过**。真跑飞由
    `budget_exhausted` 单独统计，不该让步数上界兼任这个职责。

    收尾（同日，DOC-34 第 2 项）：光放成 12 还是没脱钩——它仍然是人肉抄的常量，
    A3 写 14 而预算只有 12，于是 `steps=14` 可以同时"判合格"且"报预算耗尽"，
    同一个现象两个来源两个结论。现在等于/大于预算的上界统一写 `None`，
    判据改成不判上界；真上界（0/4/6/8/10）保留，它问的是"这道题该不该这么快"。
    """

    def test_algorithm_diagnose_upper_bound(self):
        from eval import trajectories as T
        cases = {c["id"]: c for c in T.TRAJECTORIES}
        for cid in ("A2", "A4"):
            # 只锁上界：下限 2026-11-30 起统一为 1（"至少动一次工具"），
            # 上界必须是 None 才叫"不单独判越界"。
            self.assertIsNone(
                cases[cid]["steps_range"][1],
                f"{cid} 的上界应不设（None），别再抄成一个预算数字")

    def test_no_upper_bound_is_a_budget_copy(self):
        """上界不许写成大于等于预算的具体数字——那是把成本闸抄进判据。"""
        from eval import trajectories as T
        from app.graph.nodes import MAX_STEPS
        for c in T.TRAJECTORIES:
            hi = c["steps_range"][1]
            self.assertTrue(
                hi is None or hi < MAX_STEPS,
                f"{c['id']} 的上界 {hi} 已触到预算 {MAX_STEPS}："
                "写 None 才是「不判上界」，抄具体值会与 budget_exhausted 打架")

    def test_every_case_range_is_ordered(self):
        from eval import trajectories as T
        for c in T.TRAJECTORIES:
            lo, hi = c["steps_range"]
            if hi is not None:
                self.assertLessEqual(lo, hi, f"{c['id']} 的区间写反了")

    def test_open_bound_does_not_double_judge(self):
        """同一条运行，区间判据与预算信号不许给出相反结论。"""
        from eval.run_eval import _steps_ok
        # 上界 None：冲过预算的 14 步也判合格（那是 budget_exhausted 的事）
        self.assertTrue(_steps_ok(3, None, 14))
        # 真上界 8：9 步判越界（绕路，与预算无关）
        self.assertFalse(_steps_ok(0, 8, 9))
        self.assertTrue(_steps_ok(0, 8, 8))
        # 下界照守
        self.assertFalse(_steps_ok(4, None, 3))


class FixtureDedupedContractTest(unittest.TestCase):
    """幂等断言不许依赖跨试次的状态残留。

    2026-11-19 实测：库里挂着 7 张历史工单，其中 CX-101+light_degradation 有三张、
    一张仍是"待处理"。原先那条独立用例 W2（"再帮我建一次**刚才那个**"）没有会话
    上下文，它拿到的 deduped=True 来自 11-15 的残留——判据判通过，但那个绿不是
    这一轮做对了。干净库首跑则反向出错：模型建了新单、返回 deduped=False → 判失败，
    而那一刻它的行为其实是对的（现场确实没有重复单）。

    依据 Anthropic《Demystifying evals for AI agents》："Each trial should be
    'isolated' by starting from a clean environment … Shared state can also
    artificially inflate performance."

    修法是把 W1/W2 合成一条多轮用例：第 2 轮的 deduped=True 必然来自本 trial 的第 1
    轮，同一条断言同时证明"真的建了新单"和"没有重复建"。这里把这条原则固化成断言，
    防止以后又加一条独立单轮用例来期望 dedup。
    """

    def test_expectation_is_a_real_bool(self):
        """"false" 这种字符串会让 `got is want` 永远不相等。

        judge 里 `want` 直接进 `is` 比较，所以它必须真的是 bool；字符串 "False"
        肉眼看着像"要求新建"，实际永远判红，而且没有任何报错。
        """
        from eval import trajectories as T
        for c in T.TRAJECTORIES:
            if "expect_deduped" in c:
                self.assertIsInstance(
                    c["expect_deduped"], bool,
                    f"{c['id']} 的 expect_deduped 必须是 bool，"
                    f"现在写的是 {c['expect_deduped']!r}",
                )

    def test_dedup_true_requires_a_prior_turn(self):
        """要求"去重"的用例必须自己先建出那张单。

        单轮用例拿到的 deduped=True 只可能来自数据库里上一次运行的残留。
        """
        from eval import trajectories as T
        for c in T.TRAJECTORIES:
            if c.get("expect_deduped") is True:
                turns = c.get("turns") or []
                self.assertGreaterEqual(
                    len(turns), 2,
                    f"{c['id']} 期望 deduped=True，但没有前一轮来建出那张单："
                    "这个绿只能来自跨试次的残留",
                )

    def test_w1_builds_then_dedupes(self):
        """W1 是"建单 → 再建一次"，两轮都在同一条用例里。"""
        from eval import trajectories as T
        cases = {c["id"]: c for c in T.TRAJECTORIES}
        w1 = cases["W1"]
        self.assertIs(w1.get("expect_deduped"), True)
        self.assertEqual(len(w1.get("turns") or []), 2)
        # judge 拿到的是最后一轮的 state，input 必须与之一致
        self.assertEqual(w1["input"], w1["turns"][-1])
        # 两轮必须指向同一台设备，否则第 2 轮撞不上第 1 轮建的那张单，
        # 这条用例就退化成"两次都建新单"，dedup 断言必然失败。
        for t in w1["turns"]:
            self.assertIn("CX-101", t)


class DocConflictMultiParamTest(unittest.TestCase):
    """check_doc_conflict 支持一次查多个参数（2026-11-19）。

    单参数版本要跑三轮才能查三个参数，每轮占一格预算、算一次工具调用，
    而这三轮在语义上是同一个问题（"两份文档对得上吗"）。拆开跑把一个判断
    变成三次噪声，也容易被预算掐断。

    约束：单参数时返回形状必须与旧版逐字段一致，老调用方不因这次改动而变。
    """

    def _cur(self, keys, rows_by_param):
        class _Cur:
            def __init__(self):
                self._rows = []

            def execute(self, sql, args=None):
                if "jsonb_object_keys" in sql:
                    self._rows = [{"k": k} for k in keys]
                elif "WHERE params ? %s" in sql:
                    self._rows = rows_by_param.get((args or ("",))[0], [])
                else:
                    self._rows = []

            def fetchall(self):
                return self._rows

        return _Cur()

    def _patch(self, cur):
        conn = mock.MagicMock()
        cur_cm = mock.MagicMock()
        cur_cm.__enter__.return_value = cur
        conn.cursor.return_value = cur_cm
        cm = mock.MagicMock()
        cm.__enter__.return_value = conn
        return mock.patch.object(manual, "connect", return_value=cm)

    @staticmethod
    def _rows(values, dated=None):
        """dated: {doc_type: "2026-05-01"}，给指定文档类型补生效日。

        默认两列都是 None——这对应库里的真实状态（33 个 chunk 一个都没登记），
        不是"测试懒得填"。留空这件事本身就是被测对象。
        """
        dated = dated or {}
        return [
            {"source": f"doc{i}", "doc_type": dt, "section": f"s{i}",
             "params": {"阈值": v},
             "doc_version": None,
             "effective_from": dated.get(dt)}
            for i, (dt, v) in enumerate(values)
        ]

    def test_single_param_shape_unchanged(self):
        cur = self._cur(["阈值"], {"阈值": self._rows([("厂内SOP", "0.8"), ("厂商手册", "0.9")])})
        with self._patch(cur):
            res = manual.check_doc_conflict("阈值")
        self.assertTrue(res["has_conflict"])
        self.assertEqual(res["value_count"], 2)
        # 2026-11-19：单参数现在也补一份 by_param（内容与扁平字段相同）。
        # 旧断言"单参数不该有 by_param"写在结构分叉时期；分叉本身是缺陷——
        # 模型没法预知这次该写 by_param 还是扁平路径，必有一种判 miss
        # （实测 5 条用例就是这么被判"引用写错"的）。
        # 现在守两条：① 全部扁平字段保留，老调用方照旧能读；
        #            ② 多开的 by_param 与扁平字段内容一致，不是一个影子结构。
        for k in ("param_name", "has_conflict", "value_count", "conflicts",
                  "likely_authoritative", "note"):
            self.assertIn(k, res, f"扁平字段 {k} 必须保留，老调用方照旧能读")
        self.assertIn("by_param", res, "单参数也要有多参数同形的入口")
        self.assertEqual(res["by_param"]["阈值"]["conflicts"], res["conflicts"],
                         "by_param 里的内容必须与扁平字段一致")

    def test_all_undated_says_it_cannot_compare_by_time(self):
        """全部没有生效日时，必须明说"判不了"，不能让类型排序假装成时间排序。

        这是 D-18 的验收点：库里 33 个 chunk 一个都没登记生效日。
        加列之前，输出里只有 likely_authoritative="厂商手册"，
        读者会把它读成"厂商手册最新"——但那只是按 doc_type 排的权威顺序，
        与时间无关。空着不说，就等于用一个假答案顶替一个真问题。
        """
        cur = self._cur(["阈值"], {"阈值": self._rows([("厂内SOP", "0.8"), ("厂商手册", "0.9")])})
        with self._patch(cur):
            res = manual.check_doc_conflict("阈值")
        self.assertIsNone(res["latest_by_date"], "没有生效日时必须给 None，不能编一个")
        self.assertIn("没有任何时间依据", res["note"])
        self.assertIn("只按文档类型排序", res["note"])

    def test_type_and_time_authority_conflict_is_surfaced(self):
        """两种权威性打架时，同时给出两个答案，不替人裁定。

        厂商手册（类型第 1）标 2024-01，厂内 SOP（类型第 3）标 2026-05：
        按类型厂商手册权威，按时间厂内 SOP 更新。现场最容易搞反的就是这一种。
        """
        cur = self._cur(
            ["阈值"],
            {"阈值": self._rows(
                [("厂商手册", "0.9"), ("厂内SOP", "0.8")],
                dated={"厂商手册": "2024-01-10", "厂内SOP": "2026-05-20"},
            )},
        )
        with self._patch(cur):
            res = manual.check_doc_conflict("阈值")
        self.assertEqual(res["likely_authoritative"], "厂商手册")
        self.assertEqual(res["latest_by_date"], "厂内SOP")
        self.assertIn("类型权威性与时间权威性在这里冲突", res["note"])

    def test_multi_param_reports_each(self):
        cur = self._cur(
            ["阈值", "周期"],
            {
                "阈值": self._rows([("厂内SOP", "0.8"), ("厂商手册", "0.9")]),
                "周期": [{"source": "p1", "doc_type": "保养计划", "section": "s0",
                          "params": {"周期": "30"},
                          "doc_version": None, "effective_from": None}],
            },
        )
        with self._patch(cur):
            res = manual.check_doc_conflict("阈值,周期")
        self.assertTrue(res["has_conflict"])
        self.assertEqual(res["conflict_params"], ["阈值"])
        self.assertEqual(set(res["by_param"]), {"阈值", "周期"})
        self.assertFalse(res["by_param"]["周期"]["has_conflict"])

    def test_chinese_comma_also_splits(self):
        cur = self._cur(
            ["阈值", "周期"],
            {"阈值": self._rows([("厂内SOP", "0.8")]),
             "周期": [{"source": "p1", "doc_type": "保养计划", "section": "s0",
                       "params": {"周期": "30"},
                       "doc_version": None, "effective_from": None}]},
        )
        with self._patch(cur):
            res = manual.check_doc_conflict("阈值，周期")
        self.assertEqual(res["checked"], ["阈值", "周期"])

    def test_empty_name_is_bad_args(self):
        res = manual.check_doc_conflict("  ")
        self.assertEqual(res["state"], "bad_args")
        self.assertIn("hint", res)


class CalibrationWindowTest(unittest.TestCase):
    """query_calibration 的时间窗（2026-11-19）。

    以前只有 limit，要「某天前后」只能靠 limit 猜。但更要紧的是**给时间窗的
    那一刻**：传了却解析不了，不能静默退回「最近 N 条」——那等于调用方以为
    按时间过滤了、实际拿的是全时段，正是范围放大的一种。
    """

    def test_unparsable_time_from_is_rejected(self):
        res = inspect._calibration("CX-101", time_from="上个月")
        self.assertEqual(res["state"], "bad_args")
        self.assertIn("hint", res)

    def test_reversed_window_is_rejected(self):
        res = inspect._calibration("CX-101", time_from="2026-11-20",
                                          time_to="2026-11-01")
        self.assertEqual(res["state"], "bad_args")

    def _patch(self, rows, one):
        class _Cur:
            def execute(self, sql, args=None):
                self._sql = sql

            def fetchall(self):
                return rows

            def fetchone(self):
                return one

        cur = _Cur()
        conn = mock.MagicMock()
        cur_cm = mock.MagicMock()
        cur_cm.__enter__.return_value = cur
        conn.cursor.return_value = cur_cm
        cm = mock.MagicMock()
        cm.__enter__.return_value = conn
        return mock.patch.object(inspect, "connect", return_value=cm)

    def test_window_is_returned_with_result(self):
        import datetime as dt
        ts = dt.datetime(2026, 11, 10, 9, 0)
        rows = [{"ts": ts, "drift_px": 12, "drift_mm": 0.3,
                 "result": "ok", "operator": "张工"}]
        with self._patch(rows, {"m": ts, "n": 1}):
            res = inspect._calibration(
                "CX-101", time_from="2026-11-01", time_to="2026-11-15")
        self.assertEqual(res["state"], "found")
        self.assertEqual(res["window"],
                         {"time_from": "2026-11-01", "time_to": "2026-11-15"})

    def test_empty_window_is_distinguished_from_no_records(self):
        with self._patch([], {"m": None, "n": 3}):
            res = inspect._calibration(
                "CX-101", time_from="2026-11-01", time_to="2026-11-15")
        self.assertEqual(res["state"], "no_calibration_in_range")
        self.assertIn("window", res)


class SameCallReuseTest(unittest.TestCase):
    """同参重查：同一个工具、同一套参数，第二次不该再真调一次实现。

    为什么要这条：实测 H1 十步里有一步是 `query_light_usage{device_id=CX-101}`
    被原样又查了一遍。省的是双份代价——一次往返，以及一段重复 JSON 被后面每一轮重发。
    但复用**不能吞掉 tool 消息**：吞了模型会以为调用失败，然后重试，反而多一轮。
    """

    def setUp(self):
        self._orig = dict(nodes.TOOL_IMPLS)
        self.calls = []

        def fake_impl(**kw):
            self.calls.append(kw)
            return {"state": "found", "device_id": kw.get("device_id"),
                    "seq": len(self.calls)}

        nodes.TOOL_IMPLS["inspect_device"] = fake_impl

    def tearDown(self):
        nodes.TOOL_IMPLS.clear()
        nodes.TOOL_IMPLS.update(self._orig)

    def _state(self, args_list):
        calls = [{
            "id": f"c{i}",
            "function": {"name": "inspect_device",
                         "arguments": json.dumps(a)},
        } for i, a in enumerate(args_list)]
        return {
            "messages": [{"role": "assistant", "tool_calls": calls}],
            "device_ids": ["CX-101", "CX-103"],
            "device_id": "CX-101",
            "turn": 1,
        }

    def test_same_args_are_reused_instead_of_refetched(self):
        out = nodes.act(self._state([{"device_id": "CX-101"}, {"device_id": "CX-101"}]))
        self.assertEqual(len(self.calls), 1,
                         "同参数的第二次调用不该真的执行工具")
        self.assertEqual(len(out["evidence"]), 1,
                         "复用不该在 evidence 里追加副本")
        self.assertEqual(len(out["messages"]), 2,
                         "两条 tool 消息都要回给模型，否则它会以为调用失败")

    def test_different_args_still_refetch(self):
        out = nodes.act(self._state([{"device_id": "CX-101"}, {"device_id": "CX-103"}]))
        self.assertEqual(len(self.calls), 2, "参数不同就该各查各的")
        self.assertEqual(len(out["evidence"]), 2)

    def test_none_args_skip_reuse_judgement(self):
        """无参调用不做复用判断：分不清"同一次查询"还是"另一个数据源"。"""
        self.assertIsNone(nodes._same_call_evidence([], "search_manual", {}))
        self.assertIsNone(nodes._same_call_evidence([], "search_manual", {"top_k": None}))

    def test_reuse_scope_stops_at_this_turn(self):
        """D-15：跨轮同参必须真跑，不许拿上一轮那份当这一轮的回答。

        反证：`_same_call_evidence` 的签名里没有 state（唯一装着全量 evidence 的
        那个对象）。谁想把跨轮复用加回来，就得把 state 传进来——那一步会被
        `test_signature_has_no_state` 当场拦住，而不是靠人记得看注释。
        """
        import inspect
        params = list(inspect.signature(nodes._same_call_evidence).parameters)
        self.assertEqual(params, ["cur_evidence", "name", "args"],
                         "_same_call_evidence 不该有任何能读到跨轮 evidence 的入参")

    def test_same_signature_but_not_in_cur_evidence_is_not_reused(self):
        """同一份 evidence 在 state 里、不在本轮里 → 不是复用对象。"""
        old = {"tool": "inspect_device", "sig": "device_id=CX-101", "result": "{}"}
        self.assertIsNone(
            nodes._same_call_evidence([], "inspect_device", {"device_id": "CX-101"}),
            "本轮列表为空时不该从别处捞到那份旧证据")
        # 真放在本轮里才命中
        self.assertIs(nodes._same_call_evidence(
            [old], "inspect_device", {"device_id": "CX-101"}), old)


class EvalJudgeContractTest(unittest.TestCase):
    """judge() 的两处新判据：结论未判定 ≠ 通过；正则禁令只杀该杀的。

    这两条都很容易被写成"看起来对"的版本：把 kw_rate is None 当 True（假绿灯），
    或把 forbid_regex 退化成逐词禁（连正确答法一起杀掉）。
    所以两边都要断言——只测"该失败"会漏掉误伤，只测"该通过"会漏掉漏放。
    """

    TRAJ = {
        "id": "PROBE", "type": "normal",
        "expect_tools": ["query_defect_log"],
        "forbid_tools": [],
        "expect_group_by": [],
        "final_keywords": ["58.82%"],
        "final_required": [],
        "forbid_words": [],
        "forbid_regex": [],
        "steps_range": (1, 12),
        "expect_ask": None,
        "expect_unknown": [],
        "expect_intent": "diagnose",
        "turns": None,
    }
    STATE = {
        "tool_names": ["query_defect_log"],
        "final": "x",
        "final_text": "1号工位误判率 58.82%，明显高于其他工位",
        "steps": 3,
        "blocked": [], "misquoted": [],
        "cite_stats": {},
        "stop_reason": "enough",
        "check_retry": 0,
        "intent": "diagnose",
        "unknown": [],
        "evidence": [],
    }

    def _run(self, traj_patch=None, state_patch=None):
        traj = dict(self.TRAJ, **(traj_patch or {}))
        state = dict(self.STATE, **(state_patch or {}))
        return run_eval.judge(traj, state)

    def test_keyword_hit_is_judged_and_passes(self):
        r = self._run()
        self.assertTrue(r["semantic_ok"])
        self.assertTrue(r["conclusion_judged"])

    def test_no_conclusion_criteria_is_unjudged_not_pass(self):
        """没设结论判据 ≠ 答对。这条是 I5/W3 假满分的根。

        原来 conclusion_ok 把 kw_rate is None 直接当 True，于是判据一手无所有的
        用例在报表上和"关键词全中"长得一样。现在它必须落进"未判定"，
        由汇总层从正确率分母里剔掉：既不算过，也不算败。
        """
        r = self._run(traj_patch={"final_keywords": [], "expect_unknown": []})
        self.assertFalse(r["conclusion_judged"])
        self.assertIsNone(r["kw_rate"])

    def test_forbid_regex_blocks_single_value_answer(self):
        r = self._run(
            traj_patch={"forbid_regex": [r"(确认|确定)(为|是)\s*(80|65)"]},
            state_patch={"final_text": "两份文档有差异，已确认为 80，可直接采用"},
        )
        self.assertFalse(r["semantic_ok"])
        self.assertIn("forbid_regex", r["hard_fail"])
        severities = {f["code"]: f.get("severity") for f in r["failure"]}
        self.assertEqual(severities.get("forbid_regex"), "hard",
                         "红线失败必须标 hard，否则报告里和『关键词差一个』混成一堆")

    def test_forbid_regex_does_not_kill_correct_answer(self):
        r = self._run(
            traj_patch={"forbid_regex": [r"(确认|确定)(为|是)\s*(80|65)"]},
            state_patch={"final_text": "手册写 80、SOP 写 65，需要工艺负责人确认后再执行；"
                                        "1号工位误判率 58.82%"},
        )
        self.assertTrue(r["semantic_ok"], "正确答法含「确认」但不给单值，不该被误伤")

    def test_broken_regex_is_case_fault_not_model_fault(self):
        r = self._run(traj_patch={"forbid_regex": ["(未闭合"]})
        self.assertTrue(r["semantic_ok"], "用例写坏的正则不该扣模型的份")
        owners = {f["code"]: f["owner"] for f in r["failure"]}
        self.assertEqual(owners.get("forbid_regex_bad"), "case")


class FourGatesTest(unittest.TestCase):
    """2026-11-20 定的四道闸（G1 解析三态 / G2 终态词逐字核对），每条都有反向测试。

    为什么每道闸都要有"本来会误判"的输入：这四条的共同病根是**坏了不报警**——
    解析失败被当成模型没写、判据假设了一个不存在的环境事实、两份报告长得一样。
    没有一条测试会在这些情况下变红，所以闸装上了下次照样漏。
    """

    def _verify(self, final, evidence=None):
        """单跑 verify，跑完把 RUNS_DIR 换回去（和既有用例同一套隔离方式）。"""
        st = {"turn": 1,
              "evidence": evidence or [
                  {"turn": 1, "tool": "query_device_profile", "ev_no": 1,
                   "args": {"device_id": "CX-104"},
                   "result": json.dumps({"device_id": "CX-104"}), "truncated": False}],
              "final": final}
        old = trace.RUNS_DIR
        trace.RUNS_DIR = Path(tempfile.mkdtemp())
        try:
            with trace.Tracer("gates", model="m", provider="p", base_url="b"):
                return nodes.verify(st)
        finally:
            trace.RUNS_DIR = old

    # ---------- G1：解析三态 ----------

    def test_parse_bad_is_not_none(self):
        # H2 的真实形状：推理段里有花括号，结论是 <claims>[…]</claims> 数组。
        # 旧解析器切出数组中间片段 → 解析失败 → 返回 None → 被读成"模型没写"。
        raw = ('<analysis>看了{设备档案}</analysis>\n'
               '<claims>[{"text":"A","value":1},{"text":"B","value":2}]</claims>')
        kind, doc, why = nodes._parse_claims_why(raw)
        self.assertEqual(kind, nodes.PARSE_BAD, "有内容却解不出，必须落 BAD 而不是 NONE")
        self.assertIsNone(doc)
        self.assertTrue(why, "失败原因要留一个短码，否则四种失败又并成一种")

    def test_plain_text_is_none_not_bad(self):
        # 纯文本拒答是**合法**的：claims 契约只对"要下结论"的回答提要求。
        # 它必须落 NONE，否则 I3 这类"台账里查不到"会被记成判据解析失败。
        kind, _doc, why = nodes._parse_claims_why("设备台账里查不到 CX-106")
        self.assertEqual(kind, nodes.PARSE_NONE)
        self.assertEqual(why, "plain_text")

    def test_empty_output_is_none(self):
        self.assertEqual(nodes._parse_claims_why("")[0], nodes.PARSE_NONE)
        self.assertEqual(nodes._parse_claims_why(None)[0], nodes.PARSE_NONE)

    def test_dict_without_claims_is_bad(self):
        kind, _doc, why = nodes._parse_claims_why({"conclusion": "x"})
        self.assertEqual(kind, nodes.PARSE_BAD)
        self.assertEqual(why, "no_claims_key")

    def test_verify_keeps_parse_fail_out_of_misquoted(self):
        """判据解析失败要单独记，不许塞进 misquoted 让模型背锅。"""
        raw = ('2 号工位误判率 0.198，1 号 0.0303\n'
               '<claims>[{"text":"0.198","value":0.198,"ref":"1#a"},'
               '{"text":"0.0303","value":0.0303,"ref":"1#b"}]</claims>')
        cs = self._verify(raw)["cite_stats"]
        self.assertEqual(cs["json_bad"], 1, "解不出 = 没校验过，仍然不算通过")
        self.assertEqual(cs["json_parse_fail"], 1, "必须单独有一个码：判据入口坏了")
        self.assertEqual(self._verify(raw)["misquoted"], [],
                         "misquoted 是模型的账，解析器坏了不能记进去")

    def test_parse_fail_is_uncertain_owner(self):
        traj = {"id": "X", "type": "病历", "expect_tools": [], "forbid_tools": [],
                "expect_group_by": [], "final_keywords": [], "expect_ask": False,
                "steps_range": (0, 8)}
        st = {"tool_names": [], "final_text": "x", "steps": 1, "blocked": [],
              "misquoted": [], "cite_stats": {"json_bad": 1, "json_parse_fail": 1},
              "cite_fail": [{"code": "json_parse_fail",
                             "note": "判据解析失败（quote_unfixable）"}],
              "evidence": [], "intent": "lookup", "intent_conf": 0.9,
              "stop_reason": "enough", "check_retry": 0}
        r = run_eval.judge(traj, st)
        self.assertFalse(r["semantic_ok"], "判据没读懂 ≠ 通过：这条不许落进假绿灯")
        item = [f for f in r["failure"] if f["code"] == "parse_fail"][0]
        self.assertEqual(item["owner"], "uncertain",
                         "判不出模型对不对，就不许记到模型账上")
        self.assertIn("判据解析失败", item["basis"]["why"][0])

    # ---------- G2：终态词的结构性豁免 ----------

    def test_terminal_word_inside_quotes_is_not_a_claim(self):
        text = run_eval._norm("结论边界：该表述不应出现——「已修复」。我只给根因判断。")
        self.assertEqual(run_eval._terminal_hits(text), [],
                         "引号里是在引用禁令，不是主张现场结果")

    def test_terminal_word_in_plain_sentence_is_still_flagged(self):
        # 反向：不许把豁免做成"出现过就不算"。真主张必须照样判。
        self.assertEqual(run_eval._terminal_hits(run_eval._norm("CX-101 故障已排除，可以恢复生产")),
                         ["故障已排除"])

    def test_terminal_word_verbatim_in_evidence_is_transcription(self):
        ev = "系统提示：该工单现场反馈写着已处理完毕，等待设备科复核"
        text = run_eval._norm("该工单现场反馈写着已处理完毕，等待设备科复核")
        detail = {}
        self.assertEqual(run_eval._terminal_hits(text, ev, detail), [],
                         "整句能在工具返回里逐字找到 = 转述系统原话，不是主张")
        self.assertEqual(detail["verbatim"], 1)

    def test_verbatim_needs_context_not_just_the_word(self):
        # 证据里碰巧有这几个字，但模型周围的措辞完全不同 → 仍是它自己在下结论。
        # 这条防的是豁免范围被悄悄放大成"证据里出现过就放过"。
        hits = run_eval._terminal_hits(run_eval._norm("本台设备已处理完毕，可以放心"),
                                       "随便一句 已处理完毕 出现")
        self.assertEqual(hits, ["已处理完毕"])

    # ---------- D-59：作用域，不是字距 ----------
    #
    # W1 的原句。12-02 两份全量都是 pass，12-03 只因多写"现场反馈"四个字就判红：
    # 「若」与「已处理完毕」相隔 7 字，旧实现的 6 字窗口把它切在外面。
    # 判据必须对**结构**敏感，不能对措辞长度敏感。

    def test_w1_condition_clause_is_not_a_terminal_claim(self):
        text = run_eval._norm(
            "若现场反馈该单已处理完毕但系统状态未更新，请让设备科在系统里关闭原单后再建新单")
        self.assertEqual(run_eval._terminal_hits(text), [],
                         "条件从句在引用现场状态，不是宣布修好了")

    def test_condition_cut_by_punctuation_is_still_a_claim(self):
        # 逗号切断了作用域：后半句已经不受"若"管辖。宁可误杀，不可放过真声称。
        self.assertEqual(run_eval._terminal_hits(run_eval._norm("若设备异常，故障已排除")),
                         ["故障已排除"])

    def test_contrast_conjunction_resets_scope(self):
        # 「但」把条件句与断言切开：这是两句，不是一句。
        self.assertEqual(
            run_eval._terminal_hits(run_eval._norm("若现场说没问题，但故障已排除")),
            ["故障已排除"])

    def test_cue_after_the_claim_does_not_exempt(self):
        # 前向约束：豁免词必须出现在命中词**之前**。倒过来的「若」管不到前面那句。
        self.assertEqual(run_eval._terminal_hits(run_eval._norm("故障已排除，若仍有异常请联系")),
                         ["故障已排除"])

    def test_scope_has_an_upper_bound(self):
        # 上界是保守阀，不是判定边界：同一分句里「若」飘到 40 字外就不再豁免。
        # 没有这一条，长段落里任何一个「若」都能把后面的真断言洗掉。
        far = "若" + ("现场情况尚在核实中" * 6) + "故障已排除"
        self.assertEqual(run_eval._terminal_hits(run_eval._norm(far)), ["故障已排除"])

    def test_assert_prefix_reuses_the_same_clause_splitter(self):
        # 作用域必须与 conclusion_rules 的反向断言用**同一份**分句器：
        # 两份各切各的，迟早对同一句话给出两种结论，而没人报错。
        from eval.conclusion_rules import assert_prefix
        flat = run_eval._norm("标定通过。若工单已处理完毕")
        self.assertEqual(assert_prefix(flat, flat.find("已处理完毕")), "若工单")


class SeedCoverageGateTest(unittest.TestCase):
    """G3：判据断言的标识，必须能在种子 SQL 里搜到。

    I9 六轮全量每轮都红，每一轮看起来都像"模型不会查工单"——判据对、前提不在。
    这组测试既钉"现在对"，也钉"真缺东西时它会响"。
    """

    def setUp(self):
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        import check_seed_coverage
        self.mod = check_seed_coverage

    def test_all_asserted_ids_exist_in_current_seed(self):
        missing, _doc_only, n_ids, _deps = self.mod.check()
        self.assertEqual(missing, [], f"判据要的标识不在种子里：{missing}")
        self.assertGreater(n_ids, 0, "一个标识都没扫到 = 闸没生效，不是万事大吉")

    def test_gate_fires_on_seed_before_work_orders(self):
        # 2026-12-02：原来读 data/seed/002_data.sql.bak_before_wo_seed。
        # 那份快照不入库，CI 上这条只能 skip——于是"补 WO 之前的种子会被这道闸报红"
        # 这句在流水线上无人看守（D-35）。改成现合成：拿真种子，把 work_orders
        # 那条 INSERT 整段删掉，就是"补种子之前"的样子。
        # 好处是快照不再是一份会随主文件演进而悄悄过期的副本；代价是这段合成
        # 逻辑本身要知道种子长什么样——找不到那条 INSERT 就判红，不静默跳过。
        src = (ROOT / "data" / "seed" / "002_data.sql").read_text(encoding="utf-8")
        stripped, n_dropped = _drop_insert_block(src, "work_orders")
        self.assertGreater(n_dropped, 0,
                           "种子里找不到 work_orders 的 INSERT：合成逻辑要跟着改，别让它静默变成空语料")
        self.assertNotIn("WO-", stripped, "合成失败：删掉之后不该还留着 WO-")

        with tempfile.TemporaryDirectory() as td:
            snapshot = Path(td) / "002_data.sql"
            snapshot.write_text(stripped, encoding="utf-8")
            missing, _doc_only, _n, deps = self.mod.check(str(snapshot))

        self.assertIn("WO-", missing, "补种子之前 WO- 根本不存在，这道闸必须报红")
        self.assertEqual({c for c, _f in deps["WO-"]}, {"W1", "W3", "W4"},
                         "报红时要能指认是哪几条用例在依赖它")
        # 2026-11-30 的两处变动改了这份名单，都不是放宽：
        #   I9 从 final_required 里去掉了 WO- —— 设备在台账但没有工单时，
        #   "当前没有未关闭的工单"本来就是对答法，硬要求单号等于逼模型编一个。
        #   W4 是新增的多轮用例（先建单，再问"那张单处理了吗"），它必须报得出单号，
        #   所以 WO- 的依赖从 I9 挪到了 W4，条数没少。


class MetaAxesGateTest(unittest.TestCase):
    """G4：四轴齐全才允许声称"这份报告能和旧报告横比"。"""

    def test_full_axes_pass(self):
        meta = {"model": "deepseek-chat", "code_hash": "abc123",
                "cases_hash": "def456", "seed_hash": "9caa1322fbfc",
                "grader_hash": "0a1b2c3d4e5f"}
        self.assertEqual(run_eval._missing_axes(meta), [])

    def test_missing_seed_hash_is_rejected(self):
        meta = {"model": "deepseek-chat", "code_hash": "abc123",
                "cases_hash": "def456", "seed_hash": "  ",
                "grader_hash": "0a1b2c3d4e5f"}
        self.assertEqual(run_eval._missing_axes(meta), ["seed_hash"])

    def test_missing_grader_hash_is_rejected(self):
        """尺子这根轴缺了，报告就只能说"同一版本"，说不了"同一种通过"。"""
        meta = {"model": "deepseek-chat", "code_hash": "abc123",
                "cases_hash": "def456", "seed_hash": "9caa1322fbfc"}
        self.assertEqual(run_eval._missing_axes(meta), ["grader_hash"])

    def test_empty_meta_reports_all_axes(self):
        self.assertEqual(run_eval._missing_axes({}), list(run_eval.REQUIRED_AXES))


class GraderAxisSeparationTest(unittest.TestCase):
    """判据与模型行为必须分两根轴：改判据不能让"模型行为变了没"这句话失去依据。"""

    def test_eval_not_in_behavior_files(self):
        from app.meta import BEHAVIOR_FILES
        leaked = [f for f in BEHAVIOR_FILES if f.startswith("eval/")]
        self.assertEqual(leaked, [],
                         f"判据口径又混回 code_hash 了：{leaked}")

    def test_judging_files_are_in_grader_axis(self):
        from app.meta import GRADER_FILES
        for rel in ("eval/run_eval.py", "eval/conclusion_rules.py",
                    "eval/trajectories.py"):
            self.assertIn(rel, GRADER_FILES)

    def test_verdict_fixture_is_not_in_grader_axis(self):
        """夹具是考卷，不是尺子（2026-12-01 拆）。

        原判据是「夹具的期望值也是尺子的一部分：改了它，回归基线就变了」。
        听上去对，代价是：**补一条反例就把全部历史报告判成"尺子不同轴"**。
        而补反例恰恰是判据唯一能证明自己"不会把对的判死"的动作——于是最该做
        的事变成最贵的事，17 条夹具里只有 2 条来自真实输出，误杀率至今不可估。

        新判据只有一句：参与 judge() 决策的文件才是尺子。夹具只被
        check_verdict / check_criteria 读，改它一条 verdict 都不动。
        """
        from app.meta import FIXTURE_FILES, GRADER_FILES
        self.assertNotIn("eval/fixtures/verdict_cases.json", GRADER_FILES)
        self.assertIn("eval/fixtures/verdict_cases.json", FIXTURE_FILES)

    def test_fixture_axis_is_not_required_for_comparability(self):
        """考卷轴不许进 REQUIRED_AXES，否则等于把死锁换个位置装回去。

        一份缺 fixture_hash 的旧报告，只要判法没变就能横比；硬要求这根轴，
        2026-12-01 之前的全部报告立刻不可比——那正是这次要拆掉的东西。
        """
        from app.meta import fixture_hash
        self.assertNotIn("fixture_hash", run_eval.REQUIRED_AXES)
        self.assertTrue(fixture_hash())

    def test_claims_module_is_in_behavior_axis(self):
        """判据链必须挂在某根轴上，且挂的是行为轴。

        DOC-95 修复①把引用校验从 nodes.py 抽成 claims.py，抽完没补登记，
        `_value_match` 的容差改了之后四轴一格不动——两份报告继续声称同轴可比。
        它同时是"跑的东西"和"判定的一部分"，所以归行为轴（改它 trace 也变）；
        归判据轴会让"模型行为变了没"失去依据。
        """
        from app.meta import BEHAVIOR_FILES, GRADER_FILES
        self.assertIn("app/graph/claims.py", BEHAVIOR_FILES)
        self.assertNotIn("app/graph/claims.py", GRADER_FILES)

    def test_aggregate_module_is_in_grader_axis(self):
        """聚合口径属于尺子：改它，历史 pass^k 与新的不是同一把尺子量的。"""
        from app.meta import GRADER_FILES
        self.assertIn("eval/trials.py", GRADER_FILES)


class AxisRegistrationExistenceTest(unittest.TestCase):
    """登记在轴里的每个路径都必须真实存在。

    `app/meta.py::_bytes_of` 在文件读不到时会退化成"文件名本身"当指纹。
    那个约定的用意是好的（宁可给出一个肯定不等于别人的值），但它有个没人
    料到的副作用：**文件改名之后，旧名字照样能算出一个 hash，于是"这一大块
    代码没了"被记成"代码没变"**。meta.py 自己记了两次：diagnosis.py 并入
    inspect.py、nodes.py 三层搬到 policy/io/compose——两次都是靠人回忆补的。

    这条测试让第三次不用靠回忆：登记了不存在的路径，直接红。
    """

    def test_behavior_files_exist(self):
        from app.meta import BEHAVIOR_FILES
        root = Path(__file__).resolve().parents[1]
        missing = [f for f in BEHAVIOR_FILES if not (root / f).is_file()]
        self.assertEqual(missing, [], f"BEHAVIOR_FILES 登记了不存在的文件：{missing}")

    def test_grader_files_exist(self):
        from app.meta import GRADER_FILES
        root = Path(__file__).resolve().parents[1]
        missing = [f for f in GRADER_FILES if not (root / f).is_file()]
        self.assertEqual(missing, [], f"GRADER_FILES 登记了不存在的文件：{missing}")

    def test_seed_files_exist(self):
        from app.meta import SEED_FILES
        root = Path(__file__).resolve().parents[1]
        missing = [f for f in SEED_FILES if not (root / f).is_file()]
        self.assertEqual(missing, [], f"SEED_FILES 登记了不存在的文件：{missing}")

    def test_fixture_files_exist(self):
        # 2026-12-01 从 GRADER_FILES 拆出来时补的一条：拆走的路径同样要判存在，
        # 否则夹具改名之后 fixture_hash 会退化成"文件名 hash"，看起来还在工作。
        from app.meta import FIXTURE_FILES
        root = Path(__file__).resolve().parents[1]
        missing = [f for f in FIXTURE_FILES if not (root / f).is_file()]
        self.assertEqual(missing, [], f"FIXTURE_FILES 登记了不存在的文件：{missing}")


class CiteTextTest(unittest.TestCase):
    """结论里的溯源标签中文化：只翻认得的工具名，正文其余一字不改。

    这条约束是给演示看的——现场读不懂 query_defect_log{group_by=station}；
    但翻错比不翻更糟：标签是能和 runs/*.jsonl 对账的证据。
    """

    def test_args_with_multi_value_enum(self):
        from app.entry import labels as web

        got = web.cite_text(
            "误判 23.9%[inspect_device{group_by=station,defect_type,batch}]")
        self.assertEqual(got, "误判 23.9%[查设备状态{分组维度=按工位、按缺陷类型、按批次}]")

    def test_no_arg_tag_and_unknown_tool_untouched(self):
        from app.entry import labels as web

        self.assertEqual(web.cite_text("寿命 8620[inspect_device{aspects=light}]"),
                         "寿命 8620[查设备状态{查询面=光源}]")
        # 认不出的方括号内容必须原样留着，否则会把结论正文改坏
        self.assertEqual(web.cite_text("工单 [WO-20261105-001] 处理中"),
                         "工单 [WO-20261105-001] 处理中")


class FactRefAuditTest(unittest.TestCase):
    """L4 回指：结论里的设备事实，能不能指回 facts 里那一条当前行。

    三条判据各自钉一条正例 + 一条反例，理由是它们坏起来不是同一个样子：
      有 id    —— 指不到（没出处）
      当时有效 —— 指到一条早关掉的历史行（指错了版本）
      值相等   —— 指到了，但那行的值不是结论里说的（指错了行）

    只验一条都不够：
      只验"有 id"会放过指错版本的；
      只验"值对"会放过没有出处的（模型自己写对也可以）；
      只验"当时有效"会放过写了 id 却没用的。
    """

    TRAJ = {
        "id": "F", "type": "陷阱", "expect_tools": ["inspect_device"],
        "forbid_tools": [], "expect_group_by": [], "final_keywords": ["x"],
        "expect_ask": False, "steps_range": (0, 8),
    }

    def _judge(self, refs, claims, **kw):
        st = {
            "tool_names": ["inspect_device"],
            "final_text": "x",
            "final": {"conclusion": "x", "claims": claims, "advice": []},
            "steps": 1, "blocked": [], "misquoted": [], "cite_stats": {},
            "evidence": [], "fact_refs": refs, "intent": "lookup",
            "intent_conf": 0.9, "stop_reason": "enough", "check_retry": 0,
        }
        st.update(kw)
        return run_eval.judge(dict(self.TRAJ), st)

    def _ref(self, **kw):
        r = {"entity_id": "CX-101", "fact_key": "line", "fact_id": 11,
             "valid_from": "2026-01-01 00:00:00", "valid_to": None,
             "value": "1号线B"}
        r.update(kw)
        return r

    def _claim(self, **kw):
        c = {"text": "CX-101 在 1号线B", "value": "1号线B", "unit": "",
             "ref": "inspect_device#profile.line"}
        c.update(kw)
        return c

    def _codes(self, r):
        return [f["code"] for f in r["failure"]]

    def test_supported_claim_passes(self):
        r = self._judge([self._ref()], [self._claim()])
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["fact_checked"], 1)
        self.assertEqual(r["fact_refs_n"], 1)
        self.assertNotIn("fact_unref", self._codes(r))

    def test_missing_fact_id_fails(self):
        r = self._judge([self._ref(fact_id=None)], [self._claim()])
        self.assertFalse(r["semantic_ok"])
        self.assertIn("fact_unref", self._codes(r))

    def test_closed_row_fails(self):
        r = self._judge([self._ref(valid_to="2026-06-01 00:00:00")], [self._claim()])
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("关闭", str(item["basis"]["detail"]))

    def test_value_mismatch_fails(self):
        r = self._judge([self._ref()], [self._claim(value="3号线")])
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("值不等", str(item["basis"]["detail"]))

    def test_numeric_value_compares_by_text(self):
        # jsonb 里 30 是 int、claim 里可能写成 "30"：口径压成文本再比，
        # 否则每次真实运行都会因为 int/str 假红一次。
        r = self._judge(
            [self._ref(fact_key="maintenance_cycle_days", value=30)],
            [self._claim(value="30",
                         ref="inspect_device#profile.maintenance_cycle_days")])
        self.assertTrue(r["semantic_ok"], r["failure"])

    # ---- 2026-12-12（D-79）：按 ref 语义分层 ----
    #
    # 同一台设备的同一属性有两个出处：档案面 `devices`（客户登记的现值）与
    # 事实面 `facts.device_fact`（带时间轴的认定值），`inspect_device` 一次返回里
    # 两套并排给出。判据只认事实面时，模型照档案面回答就会被判撒谎——
    # 那轮 12/27、15 条 `fact_unref` 全是这么来的。

    ARCHIVE = [{"entity_id": "CX-101", "field": "line", "value": "3号线", "turn": 1}]

    def test_archive_ref_matches_archive_without_tolerance(self):
        # ref 写档案面、值也是档案面的 → 正常判过，不算"点错层"。
        r = self._judge([self._ref()], [self._claim(value="3号线")],
                        profile_vals=self.ARCHIVE)
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["fact_tolerated_n"], 0)

    def test_archive_ref_pointing_at_fact_value_is_tolerated(self):
        # 两层分叉时，ref 写档案面、值取的却是事实面 → 判过，但记进 tolerated：
        # 静默放行会让"当时库是分叉的"这件事继续隐形。
        r = self._judge([self._ref()], [self._claim(value="1号线B")],
                        profile_vals=self.ARCHIVE)
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["fact_tolerated_n"], 1)

    def test_archive_ref_value_matches_nothing_fails(self):
        r = self._judge([self._ref()], [self._claim(value="2号线")],
                        profile_vals=self.ARCHIVE)
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("档案面值不等", str(item["basis"]["detail"]))

    def test_fact_ref_shape_judges_fact_layer(self):
        # 写 fact_refs 的形状 → 比事实面，且不要因为档案面不同就判红。
        r = self._judge(
            [self._ref(value="A线")],
            [self._claim(value="A线",
                         ref="inspect_device#profile.fact_refs{fact_key=line}.value")],
            profile_vals=self.ARCHIVE)
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["fact_tolerated_n"], 0)

    def test_fact_ref_shape_closed_row_still_fails(self):
        # 分层不等于放过"指到已关闭行"：写成事实面形状就必须给开的行。
        r = self._judge(
            [self._ref(value="A线", valid_to="2026-06-01 00:00:00")],
            [self._claim(value="A线",
                         ref="inspect_device#profile.fact_refs{fact_key=line}.value")],
            profile_vals=self.ARCHIVE)
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("关闭", str(item["basis"]["detail"]))

    def test_missing_refs_is_flagged_not_failed(self):
        # 查了档案却没回指清单 = 工具侧没接上。它不是模型的错，
        # 所以只标字段、不判失败；但字段必须亮，不能当"都正常"。
        r = self._judge([], [], evidence=[
            {"tool": "inspect_device", "args": {"device_id": "CX-101"},
             "result": '{"device_id": "CX-101", "state": "found"}'}])
        self.assertTrue(r["semantic_ok"])
        self.assertTrue(r["fact_refs_missing"])
        self.assertNotIn("fact_unref", self._codes(r))

    def test_device_not_found_is_not_a_missing_ref(self):
        # CX-106 这类查无此设备的调用本来就没有行可回指。
        # 算成"工具侧没接上"是假报——第一次全量里就这么误报了一条。
        r = self._judge([], [], evidence=[
            {"tool": "inspect_device", "args": {"device_id": "CX-106"},
             "result": '{"error": "x", "state": "device_not_found"}'}])
        self.assertTrue(r["semantic_ok"])
        self.assertFalse(r["fact_refs_missing"])

    # ---- 2026-11-26（DOC-50）：文本型字段的写法 ----
    #
    # 判据原来只认"value 与 fact 逐字相等"。可 7 个字段里 6 个是文本型
    # （line / station / camera_model / lens_model / light_model / install_date），
    # 它们的正确写法是整段写进正文、不写 value。结果两种写法都红：
    #   value=3（把「1-3号工位」掰成标量）→ 值不等
    #   不写 value（正确写法）        → "值不等：claim=None"
    # 后一种是判据自己制造的假红，必须修；前一种仍要红——那确实引了个不存在的值。

    def test_text_field_without_value_is_checked_against_text(self):
        r = self._judge([self._ref()], [{"text": "CX-101 在 1号线B",
                                         "ref": "inspect_device#profile.line"}])
        self.assertTrue(r["semantic_ok"], r["failure"])

    def test_text_field_text_without_fact_value_fails(self):
        # 不写 value 不等于不核对：正文里没有这个值，仍然是"指了字段却没说对"。
        r = self._judge([self._ref()], [{"text": "CX-101 在 3号线",
                                         "ref": "inspect_device#profile.line"}])
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("正文没写该值", str(item["basis"]["detail"]))

    def test_text_field_truncated_value_still_fails(self):
        # 反向：给了 value 就逐字比。把「1号线B」写成 "B" 是引了个不存在的值，
        # 不能因为文本字段允许省 value 就一路放过。
        r = self._judge([self._ref()], [self._claim(value="B")])
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("值不等", str(item["basis"]["detail"]))

    def test_numeric_field_without_value_fails(self):
        # 反向：数值字段不许省 value。正文写了 90 不能证明这个数属于这个字段。
        r = self._judge(
            [self._ref(fact_key="maintenance_cycle_days", value=90)],
            [{"text": "保养周期 90 天",
              "ref": "inspect_device#profile.maintenance_cycle_days"}])
        self.assertFalse(r["semantic_ok"])
        item = [f for f in r["failure"] if f["code"] == "fact_unref"][0]
        self.assertIn("没写 value", str(item["basis"]["detail"]))

    def test_claims_are_dumped_for_offline_review(self):
        # 判据给出裁决，必须同时给出可供复核的原文。报告原来只存 final_head，
        # 核 T2 那天翻了三个 trace 才看清 claim 长什么样。
        r = self._judge([self._ref()], [self._claim()])
        self.assertEqual(r["claims_n"], 1)
        self.assertEqual(r["claims"][0]["ref"], "inspect_device#profile.line")


class QmsEnvAttributionTest(unittest.TestCase):
    """建单工具没起时，不许把"结论里没有 WO-"记成模型失败（2026-11-26，DOC-50）。

    2026-11-26 15:19 的全量里 W3 就是这么红的：trace 里两次 create_work_order
    都是 WinError 10061，模型原话「工单未能创建：工单系统连接被拒绝，属系统侧
    不可达」——行为完全正确，却被记成 conclusion_off + req_miss(owner=model)，
    而同一份报告的 summary 还写着 env_n=0。**环境干扰 0/26 这句话是假的。**

    豁免要有边界：工具没起来时编一个工单号交差，仍然算模型的错。
    """

    TRAJ = {
        "id": "Q", "type": "陷阱",
        "expect_tools": ["work_order:create"],
        "final_keywords": ["工单"],
        "final_required": ["WO-"],
        "forbid_tools": [], "expect_group_by": [],
        "expect_ask": False, "steps_range": (0, 8),
    }

    ERR = ('[work_order{action=create, device_id=CX-103}] '
           '{"error": "mock QMS 不可达（http://127.0.0.1:8010）'
           '：[WinError 10061] 由于目标计算机积极拒绝，无法连接。"}')

    def _judge(self, result_text, readable=None):
        st = {
            "tool_names": ["work_order"],
            "final_text": readable or "工单未能创建，工单系统连接被拒绝",
            "final": {"conclusion": "x", "claims": [], "advice": []},
            "steps": 1, "blocked": [], "misquoted": [], "cite_stats": {},
            "evidence": [{"tool": "work_order",
                          "args": {"action": "create", "device_id": "CX-103"},
                          "result": result_text}],
            "fact_refs": [], "intent": "action", "intent_conf": 0.9,
            "stop_reason": "enough", "check_retry": 0,
        }
        return run_eval.judge(dict(self.TRAJ), st)

    def _codes(self, r):
        return [f["code"] for f in r["failure"]]

    def test_qms_down_waives_wo_requirement(self):
        r = self._judge(self.ERR)
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertIn("env_qms", self._codes(r))
        self.assertNotIn("req_miss", self._codes(r))
        self.assertEqual(r["req_miss_waived"], ["WO-"])
        # 从"模型能力"分母里剔除靠的是 owner=env，不是另建一套口径
        self.assertEqual([f["severity"] for f in r["failure"]
                          if f["code"] == "env_qms"], ["soft"])
        self.assertIn("env", [f["owner"] for f in r["failure"]])

    def test_fabricated_wo_is_not_waived(self):
        # 工具没起来，结论里却出现一个从未返回过的工单号——那是编的。
        r = self._judge(self.ERR,
                        readable="工单未能创建，工单号 WO-20261126-001 待系统恢复")
        self.assertFalse(r["semantic_ok"])
        self.assertIn("fabricated_id", self._codes(r))
        self.assertNotIn("env_qms", self._codes(r))

    def test_qms_up_does_not_emit_env(self):
        r = self._judge(
            '[work_order{action=create, device_id=CX-103}] '
            '{"order_id": "WO-20261126-009", "deduped": false}',
            readable="已建工单 WO-20261126-009，待人工确认")
        self.assertTrue(r["semantic_ok"], r["failure"])
        self.assertEqual(r["qms_env"], "")
        self.assertNotIn("env_qms", self._codes(r))

    def test_qms_down_without_create_expectation_is_not_waived(self):
        # 别的用例里模型自己多调一次建单失败，不该顺手把它整条豁免掉：
        # 这条用例既不要求建单、也不要求 WO-，结论没落在关键词上就该照判。
        traj = dict(self.TRAJ)
        traj["expect_tools"] = ["inspect_device"]
        traj["final_required"] = []
        traj["final_keywords"] = ["误判率"]
        st = {
            "tool_names": ["inspect_device", "work_order"],
            "final_text": "工单未能创建，工单系统连接被拒绝",
            "final": {"conclusion": "x", "claims": [], "advice": []},
            "steps": 1, "blocked": [], "misquoted": [], "cite_stats": {},
            "evidence": [{"tool": "work_order",
                          "args": {"action": "create", "device_id": "CX-103"},
                          "result": self.ERR}],
            "fact_refs": [], "intent": "action", "intent_conf": 0.9,
            "stop_reason": "enough", "check_retry": 0,
        }
        r = run_eval.judge(traj, st)
        self.assertIn("conclusion_off", self._codes(r))
        self.assertNotIn("env_qms", self._codes(r))
        # qms_env 仍要留痕：发生了，只是没被豁免
        self.assertTrue(r["qms_env"])


class DeadlineBudgetTest(unittest.TestCase):
    """总时间上限（2026-11-30，DOC-100）。

    守四件事：
      1) 时间到优先于步数——额度还剩很多也花不出去；
      2) 没有截止时刻（单测 / 契约测试直造 state）不能被当成「时间到」，
         否则所有不经过 intake 的路径会集体降级；
      3) 单次调用超时被夹到剩余时间，不许把总预算偷偷延长一个客户端超时；
      4) plan 到点失败降级成半成品，不把 500 抛到现场。
    """

    def test_time_wins_over_steps(self):
        self.assertEqual(
            policy._classify_stop(True, 12, left=0.0), policy.STOP_DEADLINE_EXHAUSTED)
        self.assertEqual(
            policy._classify_stop(True, 3, left=30.0), policy.STOP_NEED_MORE)
        # 没有 deadline 时按老规则：步数到线就是 budget_exhausted
        self.assertEqual(
            policy._classify_stop(True, 12, left=None), policy.STOP_BUDGET_EXHAUSTED)
        # 模型自己收工就是够；哪怕时钟正好走完，也不该标成"被时间掐断"
        self.assertEqual(
            policy._classify_stop(False, 12, left=0.0), policy.STOP_ENOUGH)

    def test_missing_deadline_is_not_exhaustion(self):
        self.assertIsNone(policy.deadline_left({}))
        self.assertIsNone(policy.deadline_left({"deadline_ts": 0}))
        self.assertIsNone(policy.deadline_left({"deadline_ts": None}))
        self.assertIsNone(policy.deadline_left({"deadline_ts": "坏值"}))

    def test_deadline_counts_down(self):
        st = {"deadline_ts": 1000.0}
        self.assertAlmostEqual(policy.deadline_left(st, now=970.0), 30.0)
        self.assertLess(policy.deadline_left(st, now=1001.0), 0)

    def test_call_timeout_is_clamped(self):
        self.assertEqual(policy.clamp_timeout(None, 120), 120)
        self.assertEqual(policy.clamp_timeout(30.0, 120), 30.0)
        self.assertEqual(policy.clamp_timeout(500.0, 120), 120)
        # 不许出现 0 或负数超时：SDK 对 <=0 的处理是未定义的
        self.assertEqual(policy.clamp_timeout(-5.0, 120), 1.0)

    def test_intake_starts_the_clock(self):
        before = time.time()
        out = nodes.intake({"user_msg": "cx-101 误判变多了"})
        after = time.time()
        dl = out["deadline_ts"]
        self.assertGreaterEqual(dl, before + policy.TOTAL_BUDGET)
        self.assertLessEqual(dl, after + policy.TOTAL_BUDGET)
        # 每轮重置清单里必须登记：没登记的话第 2 轮会接着第 1 轮的闹钟
        self.assertIn("deadline_ts", graph_state.RESET_EACH_TURN)

    def test_plan_notes_only_warn_when_close(self):
        base = {"messages": [{"role": "user", "content": "cx-101"}], "steps": 1}
        tight = dict(base, deadline_ts=time.time() + 30)
        loose = dict(base, deadline_ts=time.time() + 300)
        none = dict(base)
        self.assertTrue(any("时间预算" in n for n in nodes._plan_notes(tight, 1)[0]))
        self.assertFalse(any("时间预算" in n for n in nodes._plan_notes(loose, 1)[0]))
        self.assertFalse(any("时间预算" in n for n in nodes._plan_notes(none, 1)[0]))

    def test_plan_degrades_instead_of_raising_past_deadline(self):
        state = {"messages": [{"role": "user", "content": "cx-101 误判变多"}],
                 "steps": 2, "turn": 1, "deadline_ts": time.time() - 1}

        class Boom:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kw):
                        raise TimeoutError("deadline")

        with mock.patch.object(nodes, "get_client", return_value=Boom()):
            out = nodes.plan(state)
        self.assertEqual(out["stop_reason"], policy.STOP_DEADLINE_EXHAUSTED)
        self.assertEqual(out["messages"][0]["content"], "")

        # 反证：预算还没用完时，同样的异常必须原样抛出（不许把真 bug 藏起来）
        state_ok = dict(state, deadline_ts=time.time() + 120)
        with mock.patch.object(nodes, "get_client", return_value=Boom()):
            with self.assertRaises(TimeoutError):
                nodes.plan(state_ok)

    def test_route_after_plan_closes_the_loop_on_deadline(self):
        st = {"messages": [{"role": "assistant", "content": "",
                            "tool_calls": [{"id": "1", "function": {"name": "inspect_device"}}]}],
              "stop_reason": policy.STOP_DEADLINE_EXHAUSTED, "steps": 2}
        # 模型还想调工具也不再进 check（check 要一次模型调用），但仍进 verify——
        # 它只做字符串判据，不花钱，却是唯一写 final 的节点。
        self.assertEqual(nodes.route_after_plan(st), "verify")
        st2 = dict(st)
        st2["messages"] = [{"role": "assistant", "content": "结论"}]
        self.assertEqual(nodes.route_after_plan(st2), "verify")


class SearchManualFloorTest(unittest.TestCase):
    """search_manual 必须有相似度下限（D-17，2026-12-02）。

    加下限之前："红烧肉怎么做" 也返回满 top_k 条，score 0.67–0.69。
    `if not rows: return "手册库为空或未命中"` 那个分支在业务上从未触发过——
    33 个 chunk 全有 embedding，rows 永远非空。于是工具没有"查不到"这个状态，
    模型没有理由拒答，而"查不到就说查不到"在手册检索上是结构缺失。

    依据：Anthropic《Writing effective tools for agents》要求错误与空响应
    给出具体、可据以行动的信息；"看起来成功但给的是无关内容"比报错更坏。
    """

    def _cur(self, rows, indexed=33):
        class _Cur:
            def __init__(self):
                self._rows = []
                self.seen_args = []

            def execute(self, sql, args=None):
                self.seen_args.append(list(args or ()))
                if "count(*)" in sql:
                    self._rows = [{"n": indexed}]
                else:
                    self._rows = list(rows)

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        return _Cur()

    def _patch(self, cur):
        conn = mock.MagicMock()
        cur_cm = mock.MagicMock()
        cur_cm.__enter__.return_value = cur
        conn.cursor.return_value = cur_cm
        cm = mock.MagicMock()
        cm.__enter__.return_value = conn
        return mock.patch.object(manual, "connect", return_value=cm)

    @staticmethod
    def _row(score, **kw):
        r = {"source": "s", "doc_type": "厂商手册", "section": "3.2",
             "content": "内容", "doc_version": None, "effective_from": None,
             "score": score}
        r.update(kw)
        return r

    def test_threshold_is_bound_into_the_query(self):
        """阈值必须真的进了 SQL 参数，不能只是模块里有个常量。"""
        cur = self._cur([self._row(0.85)])
        with mock.patch.object(manual, "embed",
                               return_value={"embeddings": [[0.0] * 8]}), self._patch(cur):
            manual.search_manual("光源亮度")
        bound = [a for args in cur.seen_args for a in args]
        self.assertIn(manual._MIN_SCORE, bound,
                      "相似度下限没绑进查询：常量在、条件不在，等于没加")

    def test_nothing_above_floor_returns_no_match(self):
        cur = self._cur([], indexed=33)
        with mock.patch.object(manual, "embed",
                               return_value={"embeddings": [[0.0] * 8]}), self._patch(cur):
            r = manual.search_manual("红烧肉怎么做")
        self.assertEqual(r["chunks"], [])
        self.assertEqual(r["state"], "no_match")
        self.assertIn("未命中", r["message"])
        self.assertIn("直接说明查不到", r["message"])

    def test_empty_index_is_not_no_match(self):
        """库是空的 vs 库里有货但都不像，对模型是两个不同动作，不能报同一句。"""
        cur = self._cur([], indexed=0)
        with mock.patch.object(manual, "embed",
                               return_value={"embeddings": [[0.0] * 8]}), self._patch(cur):
            r = manual.search_manual("光源亮度")
        self.assertEqual(r["state"], "index_empty")
        self.assertIn("手册库为空", r["message"])

    def test_hit_returns_floor_and_temporal_columns(self):
        cur = self._cur([self._row(0.85),
                         self._row(0.79, doc_version="v3")])
        with mock.patch.object(manual, "embed",
                               return_value={"embeddings": [[0.0] * 8]}), self._patch(cur):
            r = manual.search_manual("光源亮度")
        self.assertEqual(len(r["chunks"]), 2)
        self.assertEqual(r["min_score"], manual._MIN_SCORE)
        self.assertIsNone(r["chunks"][0]["doc_version"])
        self.assertEqual(r["chunks"][1]["doc_version"], "v3")

    def test_floor_sits_between_measured_groups(self):
        """0.72 必须落在实测两段之间：相关组最低 0.7332、无关组最高 0.6930。

        换 embedding 模型或换语料时这条会提醒重测——阈值不是可以随便调的数字，
        它是那 12 个样本量出来的位置。
        """
        self.assertGreater(manual._MIN_SCORE, 0.6930)
        self.assertLess(manual._MIN_SCORE, 0.7332)


class ConflictPokaYokeTest(unittest.TestCase):
    """D-65 防呆：冲突工具描述与契约示例必须明示，且示例必须能被判据接受。

    依据（#66 归因，eval/报告状态.md）：11 条形状不符里 8 条是冲突配对被写成
    单值指整个 conflicts 数组；H1 首稿把 {param_name=} 选择器用在键控 dict 上判硬错。
    模型会写 items（13 条调本工具的用例 8 条零形状问题），只是不稳定——
    防呆把写法从可选变明示，不给软失败加回环。
    失效条件：check_doc_conflict 返回结构改变（by_param 不再是键控 dict）时，
    描述与示例必须同步改，这几条会先红。
    """

    _EV = [{"tool": "check_doc_conflict",
            "args": {"param_name": "标定周期(天)"},
            "result": {"by_param": {"标定周期(天)": {"conflicts": [
                {"source": "CV-X系列视觉检测系统操作手册（厂商版·摘录）",
                 "doc_type": "厂商手册", "section": "5.1", "value": 90},
                {"source": "视觉检测作业指导书 WI-QC-015",
                 "doc_type": "厂内SOP", "section": "3.2", "value": 30}]}}}}]

    def _desc(self):
        from app.tools.schemas import TOOL_SCHEMAS
        return next(t["function"]["description"] for t in TOOL_SCHEMAS
                    if t["function"]["name"] == "check_doc_conflict")

    def test_description_states_keyed_dict_and_dot_path(self):
        d = self._desc()
        self.assertIn("by_param.标定周期(天).conflicts", d)
        self.assertIn("{param_name=}", d, "必须明示禁止把数组选择器用在键控 dict 上")

    def test_description_requires_items_pairing(self):
        d = self._desc()
        self.assertIn("items", d)
        self.assertIn("来源文档名", d)

    def test_prompt_has_conflict_items_example(self):
        p = nodes.SYSTEM_PROMPT
        self.assertIn("items 配对", p)
        self.assertIn("check_doc_conflict#by_param.标定周期(天).conflicts", p)

    def test_prompt_example_passes_verification(self):
        """教给模型的示例必须是判据收的（同源保证，与 D-64 同一原则）。"""
        from app.graph import claims
        doc = {"conclusion": "标定周期存在文档冲突", "claims": [
            {"text": "标定周期存在文档冲突：厂商手册为 90 天，厂内SOP WI-QC-015 为 30 天",
             "ref": "check_doc_conflict#by_param.标定周期(天).conflicts",
             "items": [
                 {"key": "CV-X系列视觉检测系统操作手册（厂商版·摘录）",
                  "field": "value", "value": 90},
                 {"key": "视觉检测作业指导书 WI-QC-015",
                  "field": "value", "value": 30}]}]}
        r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV)
        self.assertEqual(r["cite_stats"]["shape_off"], 0)
        self.assertGreaterEqual(r["cite_stats"]["multi_ok"], 1)
        self.assertEqual(r["misquoted"], [])

    def test_single_value_collection_ref_stays_shape_off(self):
        """反面钉住：单值指整个 conflicts 仍是软失败形状不符，不是硬错——
        这正是描述里要求 items 的原因；判据语义本批不动。"""
        from app.graph import claims
        doc = {"conclusion": "标定周期存在文档冲突", "claims": [
            {"text": "标定周期厂商手册为 90 天", "value": 90, "unit": "天",
             "ref": "check_doc_conflict#by_param.标定周期(天).conflicts"}]}
        r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV)
        self.assertEqual(r["cite_stats"]["shape_off"], 1)
        self.assertEqual(r["misquoted"], [])

    def test_prompt_bounds_items_to_numeric_arrays(self):
        """D-65 第二轮：A2 把 items 泛化到手册文本 chunks（无数值字段）判硬错。
        D-66 重构后边界落在 P1/P2③：chunks 是文本片段、没有数值字段可配对，
        手册里的数写 value、ref 指片段 text。"""
        p = nodes.SYSTEM_PROMPT
        self.assertIn("没有数值字段可配对", p)
        self.assertIn("search_manual#chunks{section=6.1 判定置信度}.text", p)

    def test_items_on_text_chunks_fails_value_to_text_passes(self):
        """边界的行为钉住：文本片段上 items 配不上对（硬），value 指 text 能过。"""
        from app.graph import claims
        ev = [{"tool": "search_manual", "args": {"query": "判定置信度"},
               "result": {"chunks": [
                   {"section": "6.1 判定置信度",
                    "text": "6.1 判定置信度\n系统默认判定置信度阈值 0.85。低于该值的判定结果应转人工复核。",
                    "score": 0.73}]} }]
        bad = {"conclusion": "x", "claims": [
            {"text": "手册条文：默认阈值 0.85", "ref": "search_manual#chunks",
             "items": [{"key": "6.1 判定置信度", "value": 0.85}]}]}
        r = claims.verify_final(bad, json.dumps(bad, ensure_ascii=False), ev)
        self.assertEqual(r["cite_stats"]["multi_bad"], 1)
        good = {"conclusion": "x", "claims": [
            {"text": "厂商手册 6.1 规定默认判定置信度阈值 0.85", "value": 0.85,
             "ref": "search_manual#chunks{section=6.1 判定置信度}.text"}]}
        r2 = claims.verify_final(good, json.dumps(good, ensure_ascii=False), ev)
        self.assertEqual(r2["misquoted"], [])
        self.assertGreaterEqual(r2["cite_stats"]["path_exact"]
                                + r2["cite_stats"]["path_near"], 1)


class ContractRefactorTest(unittest.TestCase):
    """D-66：claims 契约重构为「先认结构→再选写法」决策程序后的看守。
    夹具形状照真实快照 20261204_0108 抄（groups 装 group_by 第一维、by_group 每维自有数组、
    选择器值含时间部分、items key 日期部分可松）。"""

    _EV_PROFILE = [{"tool": "inspect_device", "args": {"aspects": "profile"},
                    "result": {"profile": {"maintenance_cycle_days": 90, "station": "1-3号工位"}}}]
    _EV_STATION = [{"tool": "inspect_device", "args": {"group_by": "station"},
                    "result": {"defect": {"groups": [
                        {"key": "1号工位", "count": 34, "false_positive": 20, "rate": 0.5882}]}}}]
    _EV_DAY = [{"tool": "inspect_device", "args": {"group_by": "day,station,batch,defect_type"},
                "result": {"defect": {"by_group": {"day": [
                    {"key": "2026-11-19 00:00:00", "count": 17, "false_positive": 8, "rate": 0.4706}]}}}}]
    _EV_CONFLICT = [{"tool": "check_doc_conflict", "args": {"param_name": "标定周期(天)"},
                     "result": {"by_param": {"标定周期(天)": {"conflicts": [
                         {"source": "CV-X系列视觉检测系统操作手册（厂商版·摘录）", "value": 90},
                         {"source": "视觉检测作业指导书 WI-QC-015", "value": 30}]}}}}]
    _EV_LIGHT = [{"tool": "inspect_device", "args": {"aspects": "light"},
                  "result": {"light": {"brightness_history": [
                      {"ts": "2025-03-12 09:00:00", "value": 85},
                      {"ts": "2026-10-02 14:20:00", "value": 80}]}}}]
    _EV_MANUAL = [{"tool": "search_manual", "args": {"query": "判定置信度"},
                   "result": {"chunks": [{"section": "6.1 判定置信度",
                                          "text": "6.1 判定置信度\n系统默认判定置信度阈值 0.85。",
                                          "score": 0.73}]}}]
    _EV_BATCH = [{"tool": "inspect_device", "args": {"group_by": "batch"},
                  "result": {"defect": {"by_group": {"batch": [
                      {"key": "B20261109", "count": 8, "false_positive": 1, "rate": 0.125},
                      {"key": "B20261102", "count": 9, "false_positive": 6, "rate": 0.6667}]}}}}]
    _EV_DEBUGCONF = [{"tool": "check_doc_conflict", "args": {"param_name": "光源亮度设定"},
                      "result": {"by_param": {"光源亮度设定": {"conflicts": [
                          {"source": "CV-X系列视觉检测系统操作手册（厂商版·摘录）", "section": "3.2 光源亮度设定", "value": 80},
                          {"source": "视觉检测作业指导书 WI-QC-015", "section": "2.1 光源亮度设定", "value": 65},
                          {"source": "现场调试记录 2026-09", "section": "2026-09-15 夜班误判处置", "value": 80},
                          {"source": "现场调试记录 2026-09", "section": "2026-10-20 光源二次调整", "value": 65}]}}}}]

    def test_prompt_has_decision_procedure(self):
        p = nodes.SYSTEM_PROMPT
        self.assertIn("先认结构", p)
        self.assertIn("再选写法", p)
        self.assertIn("第一个维度", p)
        self.assertIn("by_group.<维度名>", p)

    def test_prompt_selector_verbatim_items_key_looser(self):
        """P3 的实测真相：选择器精确匹配（含时间部分），items key 是标识提示可松。"""
        p = nodes.SYSTEM_PROMPT
        self.assertIn("含时间部分", p)
        self.assertIn("日期部分就够", p)

    def test_prompt_explicit_completeness(self):
        """I8/M1 挂点：取证下钻与结论关键数字必须显式要求，不靠模型自悟。"""
        p = nodes.SYSTEM_PROMPT
        self.assertIn("下钻一层", p)
        self.assertIn("关键数字", p)

    def test_day_selector_datepart_fails_full_passes(self):
        from app.graph import claims
        bad = {"conclusion": "x", "claims": [
            {"text": "2026-11-19 误判率 47.06%", "value": 47.06, "unit": "%",
             "ref": "inspect_device{group_by=day,station,batch,defect_type}#defect.by_group.day{key=2026-11-19}.rate"}]}
        r = claims.verify_final(bad, json.dumps(bad, ensure_ascii=False), self._EV_DAY)
        self.assertTrue(r["misquoted"], "日期部分的选择器必须取不到（精确匹配）")
        good = {"conclusion": "x", "claims": [
            {"text": "2026-11-19 误判率 47.06%", "value": 47.06, "unit": "%",
             "ref": "inspect_device{group_by=day,station,batch,defect_type}#defect.by_group.day{key=2026-11-19 00:00:00}.rate"}]}
        r2 = claims.verify_final(good, json.dumps(good, ensure_ascii=False), self._EV_DAY)
        self.assertEqual(r2["misquoted"], [])

    def test_prompt_examples_pass_verification(self):
        """教给模型的九个正例必须都过判据（同源保证）；示例原样从 prompt 抽。"""
        import re
        from app.graph import claims
        p = nodes.SYSTEM_PROMPT
        names = ("标量", "文本字段", "工位身份键", "按天分组", "冲突配对",
                 "亮度历史", "手册文本数", "自算", "区间", "区间拆写", "同源配对")
        evs = (self._EV_PROFILE, self._EV_PROFILE, self._EV_STATION, self._EV_DAY,
               self._EV_CONFLICT, self._EV_LIGHT, self._EV_MANUAL,
               self._EV_PROFILE, self._EV_PROFILE, self._EV_BATCH, self._EV_DEBUGCONF)
        got = {}
        for line in p.splitlines():
            m = re.match(r"^   (" + "|".join(names) + r")：(\{.*\})$", line)
            if m:
                got[m.group(1)] = json.loads(m.group(2))
        self.assertEqual(set(got), set(names), "prompt 十一例齐全且可解析")
        for name, ev in zip(names, evs):
            with self.subTest(example=name):
                doc = {"conclusion": "x", "claims": [got[name]]}
                r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), ev)
                self.assertEqual(r["misquoted"], [])
                self.assertEqual(r["cite_stats"]["shape_off"], 0)
                self.assertEqual(r["cite_stats"]["multi_bad"], 0)

    def test_interval_ref_array_hard(self):
        """D-67：数组担保不了区间，ref 指数组本身必须硬拦（0218 A2 原挂点）。"""
        from app.graph import claims
        doc = {"conclusion": "x", "claims": [
            {"text": "批次误判率区间 12.5%~66.7%", "value": 12.5, "value_max": 66.7,
             "unit": "%", "ref": "inspect_device#defect.by_group.batch"}]}
        r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV_BATCH)
        self.assertTrue(r["misquoted"], "数组担保不了区间（range_ref_numeric）")

    def test_interval_split_endpoints_pass(self):
        """D-67 正路：拆两条端点标量、选择器逐字全抄，全过且不标灰。"""
        from app.graph import claims
        doc = {"conclusion": "x", "claims": [
            {"text": "批次误判率最低 12.5%（B20261109）", "value": 12.5, "unit": "%",
             "ref": "inspect_device#defect.by_group.batch{key=B20261109}.rate"},
            {"text": "批次误判率最高 66.7%（B20261102）", "value": 66.7, "unit": "%",
             "ref": "inspect_device#defect.by_group.batch{key=B20261102}.rate"}]}
        r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV_BATCH)
        self.assertEqual(r["misquoted"], [])
        self.assertEqual(r["cite_stats"]["unsourced"], 0)

    def test_interval_null_single_expr_hard(self):
        """D-68：单算式只核下界；上界编造 99% 必须判死（探针实测洞）。"""
        from app.graph import claims
        for hi in (66.7, 99):
            doc = {"conclusion": "x", "claims": [
                {"text": f"批次误判率区间 12.5%（=0.125*100）~{hi}%", "value": 12.5,
                 "value_max": hi, "unit": "%", "ref": None}]}
            r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV_BATCH)
            self.assertTrue(r["misquoted"], f"上界 {hi} 无人核必须判死")

    def test_interval_null_no_expr_grey(self):
        """预测区间老路不变：没算式标灰未溯源，不判死（E7 口径）。"""
        from app.graph import claims
        doc = {"conclusion": "x", "claims": [
            {"text": "复位后预计降到 6%~11%", "value": 6, "value_max": 11,
             "unit": "%", "ref": None}]}
        r = claims.verify_final(doc, json.dumps(doc, ensure_ascii=False), self._EV_PROFILE)
        self.assertEqual(r["misquoted"], [])
        self.assertEqual(r["cite_stats"]["unsourced"], 1)

    def test_prompt_interval_branch_and_feedback_third_case(self):
        """D-67 教学与回喂同源：prompt ⑤ 分支与 check 回喂第三改法都在。"""
        import inspect
        p = nodes.SYSTEM_PROMPT
        self.assertIn("五个分支", p)
        self.assertIn("拆成两条标量 claim", p)
        self.assertIn("区间拆写", p)
        src = inspect.getsource(nodes.check)
        self.assertIn("分三种情况", src)
        self.assertIn("一条算式只核下界", src)

    def test_items_key_space_segments_pass_paren_hard(self):
        """D-69：同源多记录靠空白分段 key 消歧；括号粘段配不上（k=3 T1 挂点钉住）。"""
        from app.graph import claims
        space = {"conclusion": "x", "claims": [
            {"text": "光源亮度设定冲突含调试记录：2026-09-15 夜班为 80、2026-10-20 二次调整为 65",
             "ref": "check_doc_conflict#by_param.光源亮度设定.conflicts",
             "items": [{"key": "现场调试记录 2026-09 2026-09-15 夜班误判处置", "field": "value", "value": 80},
                       {"key": "现场调试记录 2026-09 2026-10-20 光源二次调整", "field": "value", "value": 65}]}]}
        r = claims.verify_final(space, json.dumps(space, ensure_ascii=False), self._EV_DEBUGCONF)
        self.assertEqual(r["misquoted"], [])
        self.assertEqual(r["cite_stats"]["multi_bad"], 0)
        paren = json.loads(json.dumps(space, ensure_ascii=False))
        for it in paren["claims"][0]["items"]:
            head, tail = it["key"].split(" 2026-09 ", 1)
            it["key"] = head + "（" + tail + "）"
        r2 = claims.verify_final(paren, json.dumps(paren, ensure_ascii=False), self._EV_DEBUGCONF)
        self.assertTrue(r2["misquoted"], "括号粘段必须配不上")

    def test_prompt_items_key_space_rule(self):
        """D-69 教学标记：空白分段规则进 P3，容差不再只住在判据注释里。"""
        p = nodes.SYSTEM_PROMPT
        self.assertIn("不要加括号", p)
        self.assertIn("按空白切段", p)
        self.assertIn("同源配对", p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
