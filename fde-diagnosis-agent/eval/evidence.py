# -*- coding: utf-8 -*-
"""证据种类：判"拿到了哪类证据"，不判"调了哪个工具"。

## 为什么要有这一层（一手依据）

*Demystifying evals for AI agents*（Anthropic）：

    There is a common instinct to check that agents followed very specific steps
    like a sequence of tool calls in the right order. We've found this approach
    too rigid and results in overly brittle tests, as agents regularly find valid
    approaches that eval designers didn't anticipate. So as not to unnecessarily
    punish creativity, it's often better to grade what the agent produced, not the
    path it took.

*Writing effective tools for AI agents*（Anthropic）：

    For each prompt-response pair, you can optionally also specify the tools you
    expect an agent to call ... However, because there might be multiple valid
    paths to solving tasks correctly, try to avoid overspecifying or overfitting
    to strategies.

两句合起来的口径：**点名工具是可选指标（测 grasp），不能当成"必须走这条路"**。
所以判据的输入从"工具 token 命中"换成"结论需要的那几类证据拿到了没有"，
工具名只留在 `expect_tools` 里当路径提示，不参与判死。

## 与 `_tool_hit` 的关系（不是取代它，是降级它）

`_tool_hit`（2026-12-01）已经把口径从"调了没"推进到"调了且查成了"，还校验
`aspects`。所以本层今天**不改变任何一条判定**（27 条快照重判 0 分歧，见
`tests/test_evidence.py`）。它买到的是：换工具、拆工具、给同一个数加第二条
取数路径时，判据不用跟着改。

## 边界（写出来，免得被当成万灵药）

1. **它不判"证据够不够支撑结论"**。引用能不能对上是 `claims.py` 的事；
   这里只判"这类证据有没有拿到过"。
2. **压缩/截断不算没拿到**。返回体被压到认不出键时记 `unknown`，按
   `_call_succeeded` 的立场（"判断不了不据此否定"）处理，不产生假红。
3. **否定也是证据**。"查无此设备"是模型问对了、库里没有——`negative_ok`
   的种类认这种返回。不认它，C-1 的"查不到要说不知道"就变成"查不到判红"。
4. **kind 与工具是 n:1**。现在 8 类各只有一个生产者，所以它今天看起来像
   改名。哪天真出现第二个生产者（例如误判率也能从工单侧取回），
   `PRODUCERS` 加分号即可，用例不用动——这才是本层的目的。
"""

# 结果体里出现这些键 = 该类证据真的拿到了。
#
# 键名不是猜的：2026-12-04 的 27 条快照里，把四类工具的返回体全部解开看过
# （`inspect_device` → profile/defect/light/calibration，`search_manual` → chunks，
# `check_doc_conflict` → has_conflict/checked，`work_order` → orders/count/order_id/deduped）。
# 失效条件：工具的返回体改结构（例如 defect 改成 defect_stats）时这里必须同步，
# 否则那条证据会被判成"没拿到"——假红，不是假绿，但同样是错。
KINDS = {
    # 设备侧：aspects 决定这一次调用取回了哪几面。
    "device_profile": {"tool": "inspect_device", "face": "profile",
                       "keys": ("profile",), "negative_ok": True},
    "defect_stats": {"tool": "inspect_device", "face": "defect",
                     "keys": ("defect",), "negative_ok": True},
    "light_state": {"tool": "inspect_device", "face": "light",
                    "keys": ("light",), "negative_ok": True},
    "calibration_state": {"tool": "inspect_device", "face": "calibration",
                          "keys": ("calibration",), "negative_ok": True},
    # 手册：空 chunks 也是"查了没有"，不判红。
    "manual_chunks": {"tool": "search_manual",
                      "keys": ("chunks",), "negative_ok": True},
    # 文档冲突：has_conflict 可能是 False，有键就是查过了。
    "doc_conflict": {"tool": "check_doc_conflict",
                     "keys": ("has_conflict", "checked"), "negative_ok": False},
    # 工单：query 与 create 同一个工具，按 args.action 分（默认 query，与工具契约一致）。
    "order_query": {"tool": "work_order", "action": "query",
                    "keys": ("orders", "count"), "negative_ok": True},
    "order_create": {"tool": "work_order", "action": "create",
                     "keys": ("order_id", "deduped"), "negative_ok": False},
}

# token（`tool:子面`）→ kind。只用于迁移旧用例与打印；判据不靠它。
TOKEN_TO_KIND = {
    "inspect_device:profile": "device_profile",
    "inspect_device:defect": "defect_stats",
    "inspect_device:light": "light_state",
    "inspect_device:calibration": "calibration_state",
    "search_manual": "manual_chunks",
    "check_doc_conflict": "doc_conflict",
    "work_order:query": "order_query",
    "work_order:create": "order_create",
}

_ALL_ASPECTS = ("profile", "defect", "calibration", "light")
_NEGATIVE_STATES = ("device_not_found", "not_found")


def result_dict(raw):
    """把 evidence 里的压缩文本还原成 dict（与 `run_eval._result_dict` 同义）。

    两处实现会漂：`tests/test_evidence.py` 用全部快照里的每一条 evidence
    对两个函数逐一比对，输出必须完全相同。改一边不改另一边，那条测试会红。
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    for i in reversed([i for i, ch in enumerate(raw) if ch == "{"]):
        try:
            import json
            obj = json.loads(raw[i:])
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def is_negative(body):
    """这个返回体是不是"查了确实没有"。"""
    if not isinstance(body, dict):
        return False
    if str(body.get("state") or "") in _NEGATIVE_STATES:
        return True
    return "查无此设备" in str(body)


def _faces(args):
    faces = [x.strip() for x in str(args.get("aspects") or "").split(",") if x.strip()]
    return faces or list(_ALL_ASPECTS)


def _producer_matches(kind, e):
    """这次调用是不是该类证据的生产者（不看有没有拿到）。"""
    spec = KINDS[kind]
    if e.get("tool") != spec["tool"]:
        return False
    args = e.get("args") if isinstance(e.get("args"), dict) else {}
    face = spec.get("face")
    if face and face not in _faces(args):
        return False
    action = spec.get("action")
    if action and str(args.get("action") or "query") != action:
        return False
    return True


def obtained(state):
    """这一轮真的拿到了哪几类证据。

    返回 (kinds, unknown_n, undecided)：
      kinds      = 拿到的种类集合
      unknown_n  = 返回体认不出（压缩/截断）的次数——记一笔，不据此否定
      undecided  = "调的就是这一类，但返回体认不出"的种类：判不出，不是没拿到

    三种归属分开，别混：
      * 拿到了（有键，或是合法否定）→ 进 kinds
      * 认不出（解析失败 / 压缩）    → 只记 unknown_n + undecided
      * 调了但报错（非否定）         → 什么都不记（那是"调了没拿到"）

    `undecided` 这一档是 2026-12-12 补的：第一版把"认不出"直接当成"没拿到"，
    与文件头第 2 条边界自相矛盾——返回体被截断一次，那条用例就红一次，
    而判据其实什么也没看到。认不出必须落"判不了"，由调用方决定它进不进分母，
    不能悄悄算成缺。
    """
    kinds = set()
    unknown = 0
    undecided = set()
    for e in state.get("evidence") or []:
        if not isinstance(e, dict):
            continue
        body = result_dict(e.get("result"))
        if not isinstance(body, dict):
            unknown += 1
            for kind in KINDS:
                if _producer_matches(kind, e):
                    undecided.add(kind)
            continue
        err = "error" in body
        for kind in KINDS:
            if kind in kinds or not _producer_matches(kind, e):
                continue
            spec = KINDS[kind]
            # 否定先判：`state=device_not_found` 本身就是答案（"查了没有"），
            # 它不一定带 `error` 键——`inspect_device` 两样都有，别处的工具未必。
            # 把否定塞在 `if err` 分支里，等于要求"必须报错才算否定"，I3 当场变红。
            if spec.get("negative_ok") and is_negative(body):
                kinds.add(kind)
                continue
            if err:
                continue
            if any(k in body for k in spec["keys"]):
                kinds.add(kind)
    return kinds, unknown, undecided


def missing(expect, state):
    """期望的证据种类里，哪些没拿到。

    返回 (missing, obtained, undecided, unknown_n)：
      missing    = 确认为"没拿到"的（调用方据此判红）
      obtained   = 拿到的
      undecided  = 判不出的——**不属于 missing**，调用方应从分母里剔掉并单列
      unknown_n  = 认不出的次数
    """
    got, unknown, undecided = obtained(state)
    return ([k for k in expect if k not in got and k not in undecided],
            got, undecided, unknown)
