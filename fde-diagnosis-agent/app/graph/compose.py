"""节点的答案组装：把证据、冲突、查无、待办拼成模型/用户看到的那段文字。

从 `nodes.py` 搬出来的（DOC-95 第一处边界，2026-11-30 方案 A）。
这一层是"人话"，最容易悄悄改口径——`_data_block` 少印一列、`_unknown_from_evidence`
漏一个 state，判据都不会红，但模型下一轮看到的东西变了。搬移时因此只动位置：
每段源码按行原样拷贝，不做任何重排。
"""

import re

from app.graph.claims import _load_obj, _record_id
from app.graph.io import (
    _last_assistant_content,
    _pending_call,
)
from app.graph.policy import (
    MAX_STEPS,
    deadline_left,
)


def _plan_notes(state, used):
    """本轮追加到 messages 末尾的动态提示，外加要写回的 retry 位。

    为什么单独抽成纯函数：这几行文字决定了模型这一轮看到什么，
    是它判断"继续查还是收工"的全部依据。原来内联在 plan 里，
    写错、漏传都只有真跑一次模型才看得出来——而模型不遵从是静默的，
    事后翻轨迹也找不到"到底把哪几条缺口送进去了"。
    抽出来就能用单测直接断言，不用花钱调模型。

    返回 (notes, gaps, retry)。
    """
    # system prompt 必须逐字恒定，才能命中前缀缓存。
    # 会变的内容（工具预算、跨轮摘要、重试提醒）一律追加到 messages 末尾——
    # 之前把预算拼在 system 开头，步数一涨第一句就变，后面 2000+ token 全部按未命中计费，
    # 实测一条 8 步的用例 5 次 plan 缓存命中率是 0/2265、0/3203、0/4591、0/5265、0/5513。
    left = max(0, MAX_STEPS - used)
    notes = [
        f"[工具预算] 已用 {used}/{MAX_STEPS} 次。"
        "判断标准不是「还剩几次」，而是「够不够」：能给出根因和处置就停，不够才继续。"
        "如果用户本轮已明确要求某个动作（例如建单），在根因已明确时优先完成该动作。"
    ]
    # 快到头了：这时候"还能再查一次"是有诱惑力的，代价却是可能一次结论都交不出来。
    # A3 实测就是这么烧满 12 步、final 为空、关键词 0 命中——查得越多，收得越晚，
    # 结论反而一个字都没有。所以最后两次不该被当成"还能再查"的额度，而是"收口"的额度。
    #
    # 为什么不直接把 MAX_STEPS 调大：那只是把同一个失败点往后挪几分钟。
    # 预算的意义是"到点必须交卷"，不是"多给几次机会"。
    if left <= 2:
        notes.append(
            f"[收口提醒] 只剩 {left} 次工具调用了。"
            "现在优先把已经查到的东西写成结论：根因给到能给的粒度，"
            "查不到的那部分明确列出来（例如「X 在文档里没有记载」），"
            "不要在最后这一次调用上再开一个新的取证方向。"
            "交一个被标注了缺口的半成品，比交白卷好。"
        )
    # 时间预算：只在这一轮真的快用完时才出现（默认 300 s 总量、单条用例几十秒），
    # 一旦它出现在基线报告里，说明这一轮已经不对劲了——它同时也是个探针。
    # 和步数预算分开说，是因为两者的补救动作不同：步数不够还能补一次调用，
    # 时间不够再补任何一次调用都是超时。
    left_sec = deadline_left(state)
    if left_sec is not None and left_sec <= 60:
        notes.append(
            f"[时间预算] 本轮只剩约 {int(max(0, left_sec))} 秒。"
            "立刻收口：把已经查到的写成结论，没查到的明确写「时间到、未取证」；"
            "不要再开新的取证方向，也不要重查已经查过的内容。"
        )
    # 把 understand 第一轮写下的缺口带回来。
    # 改之前这个字段只写不读：UNDERSTAND_PROMPT 里要求模型填 missing，
    # understand 把它写进 state，ask_user 拿它拼追问文案，trace 记了一笔，
    # 然后 plan 完全不看它。等于模型每轮决策时只知道"用了几次"，不知道"还缺什么"，
    # 停止这件事在 3–9 步这段最贵的区间里没有任何判断依据。
    gaps = [str(g).strip() for g in (state.get("missing") or []) if str(g).strip()]
    if gaps:
        notes.append(
            "[你一开始判断还缺的信息]\n- " + "\n- ".join(gaps)
            + "\n对照上面这些：已经补齐就停止取证、直接给结论；没补齐就只查还缺的那一条。"
        )
    summary = (state.get("session_summary") or "").strip()
    if summary:
        # 裁掉的历史靠这段一句话摘要保留，不然模型不知道前面查过什么
        notes.append("[前几轮发生了什么]\n" + summary)
    # 上一次只写了"接下来调用 X"却没真调用 → 这一轮追加提醒，并要求它直接发 tool_calls
    retry = int(state.get("plan_retry") or 0)
    if retry == 0 and _pending_call(_last_assistant_content(state)):
        notes.append(
            "[系统提醒] 你上一次回复里写了要调用工具，但没有真正发起调用。"
            "工具只能通过 tool_calls 发起，写在正文里的调用不会被执行。"
            "这一次要么直接发起 tool_calls，要么给出最终结论。"
        )
        retry = 1
    return notes, gaps, retry
def _pct(v, digits=2):
    try:
        return f"{float(v) * 100:.{digits}f}%"
    except (TypeError, ValueError):
        return str(v)
def _data_block(prof, log, prof_ref, log_ref):
    """拼这台设备的档案块，同时把每个数字记成一条 claim。

    为什么要在拼的时候顺手记：文本里的数字和 evidence 里的字段原本毫无绑定，
    拼接代码抄错字段（把 false_positive_rate 当成 rate）不会有任何报错。
    而拼的这一行，正是唯一"知道这个数来自哪个字段"的时刻——过了就没了。

    不再是"程序拼文本、校验层另找一份事实"：文本和 claim 出自同一处取值，
    同一份事实只有一份。
    """
    claims = []

    def add(text, value, unit, ref):
        # 字段缺失时不记 claim：没有值的数字本来就不该出现在结论里，
        # 记一条 value=None 的 claim 只会让校验层多一条无从判断的条目。
        if value is None or value == "" or value == "-":
            return
        claims.append({"text": text, "value": value, "unit": unit, "ref": ref})

    # prof_ref / log_ref 是完整前缀（含分面那一层），调用方决定指到哪一面
    lines = [
        f"### {prof['device_id']}（{prof.get('line', '-')} / {prof.get('station', '-')}）",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 相机 | {prof.get('camera_model', '-')} |",
        f"| 镜头 | {prof.get('lens_model', '-')} |",
        f"| 光源 | {prof.get('light_model', '-')} |",
        f"| 安装日期 | {prof.get('install_date', '-')} |",
        f"| 保养周期 | {prof.get('maintenance_cycle_days', '-')} 天 |",
        f"| 日志条数 | {prof.get('log_count', '-')}（最新 {prof.get('latest_log_at', '-')}） |",
    ]
    add(f"保养周期 {prof.get('maintenance_cycle_days')} 天",
        prof.get("maintenance_cycle_days"), "天", prof_ref + "maintenance_cycle_days")
    add(f"日志条数 {prof.get('log_count')} 条",
        prof.get("log_count"), "条", prof_ref + "log_count")

    if isinstance(log, dict) and "error" not in log:
        lines += [
            "",
            f"最近 7 天（{log.get('time_from', '-')} ~ {log.get('time_to', '-')}）："
            f"共判定 {log.get('total', 0)} 条，过杀 {log.get('false_positive_count', 0)} 条，"
            f"整体误判率 {_pct(log.get('false_positive_rate', 0))}",
            "",
            "| 工位 | 判定 | 过杀 | 误判率 |",
            "|---|---|---|---|",
        ]
        add(f"共判定 {log.get('total')} 条", log.get("total"), "条", log_ref + "total")
        add(f"过杀 {log.get('false_positive_count')} 条",
            log.get("false_positive_count"), "条", log_ref + "false_positive_count")

        rate = log.get("false_positive_rate")
        add(f"整体误判率 {_pct(rate)}",
            (round(float(rate) * 100, 2) if isinstance(rate, (int, float)) else rate),
            "%", log_ref + "false_positive_rate")

        all_groups = log.get("groups") or []
        for i, g in enumerate(all_groups[:8]):
            lines.append(
                f"| {g['key']} | {g['count']} | {g['false_positive']} | {_pct(g['rate'])} |"
            )
            # D-64：程序自产的 claim 也用身份键写法。模板就是模型的示范——
            # 它自己写 groups[0]，等于一边教模型别用下标、一边示范下标。
            # 唯一性对**整个数组**核（不是截断后的前 8 条）；给不出唯一键
            # 才退回下标（与 _record_id 同一原则：不硬推会指到两条的写法）。
            rid = _record_id(g, all_groups)
            seg = f"groups{{{rid[0]}={rid[1]}}}" if rid else f"groups[{i}]"
            add(f"{g['key']} 判定 {g['count']} 条",
                g.get("count"), "条", f"{log_ref}{seg}.count")
            add(f"{g['key']} 过杀 {g['false_positive']} 条",
                g.get("false_positive"), "条", f"{log_ref}{seg}.false_positive")
            rate = g.get("rate")
            add(f"{g['key']} 误判率 {_pct(rate)}",
                (round(float(rate) * 100, 2) if isinstance(rate, (int, float)) else rate),
                "%", f"{log_ref}{seg}.rate")

    return "\n".join(lines), claims
def _prose_doc(text):
    """程序自己写的声明也走同一个结论结构。

    "服务不可用 / 检索失败 / 手册没收录"这三条是程序的诚实声明，不是模型结论。
    让它们也长成 {"conclusion", "claims": []} 不是为了让校验放行：
    空 claims 本身是有含义的——"这条结论里没有可引用的具体事实"，
    报告上 qty=0 看得见。豁免才是把这件事藏起来。

    返回 dict 而不是 json.dumps：序列化只在 result_event 出口做一次。
    这里以前返回字符串，于是每个调用点都把同一个 dict 编码一遍。
    """
    return {"conclusion": text, "claims": [], "advice": []}
def _as_number(v):
    """把"整串就是数字"的字符串转成数字，其余原样返回。

    为什么需要它：check_doc_conflict 的 value 直接取自 Postgres 的 JSONB，
    库里的 typeof 取决于当年入库时怎么写的——线上有 "80"/"65" 这种字符串，
    单测里是数字。读端一旦写 v["value"] > 65 就 TypeError。
    只在 state 视图层统一类型，evidence 里保留工具返回的原值（那是可审计的原始数据）。

    边界刻意收紧：只认"整串是数字"，所以 "90天" / "90~120" / "" 都不动——
    把带单位的字符串截成 90 比留成字符串更危险。
    """
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"-?\d+", s):
            return int(s)
        if re.fullmatch(r"-?\d+\.\d+", s):
            return float(s)
    return v
def _conflict_records(conflicts):
    """把 check_doc_conflict 的返回压成进 state 的精简形态。

    完整返回留在 evidence 里（那里是可审计的原始数据）；state 只留
    "哪个参数、哪些文档给了什么值"——判断依据够用，又不把 evidence 复制一份。
    抽成纯函数是为了能单测：原来它内联在 knowledge 里、位于一次模型调用之后，
    想验证"冲突有没有落 state"就得真的花一次 token。
    """
    return [
        {"param": c.get("param_name"),
         "values": [{"source": x.get("source"),
                     "value": _as_number(x.get("value"))}
                    for x in (c.get("conflicts") or [])]}
        for c in conflicts
    ]
def _conflicts_from_evidence(ev):
    """从工具证据里回收文档冲突。

    为什么不只靠 knowledge 节点：模型可以直接调 `check_doc_conflict`
    （plan→act 路径），这时 knowledge 里的 `_conflict_records` 根本不会执行。
    2026-11-18 实测就是这样——模型第 8 步直接调了它、返回 `has_conflict=true`，
    result 事件里 `conflicts` 却是 `[]`。留痕绑在某个节点上，就只覆盖走该节点的路径，
    而主路径恰恰不走它。

    改成扫证据：谁调的、走哪条路都不重要，只要结果在 evidence 里就能收回来。
    """
    out = []
    for e in ev or []:
        if e.get("tool") != "check_doc_conflict":
            continue
        # 必须走 _load_obj：evidence 里存的是 "[工具名{参数}] 正文" 的压缩串，
        # 直接 json.loads 一定失败。失败了就 continue，于是冲突永远收不到——
        # 这是一次静默失效，不是报错，只能靠真实链路的数据才看得出来。
        r = _load_obj(e)
        if not isinstance(r, dict) or not r.get("has_conflict"):
            continue
        out.append({"param": r.get("param_name") or (e.get("args") or {}).get("param_name"),
                    "values": [{"source": x.get("source"), "value": x.get("value")}
                               for x in (r.get("conflicts") or [])]})
    return out
def _merge_conflicts(*lists):
    """按参数名合并冲突记录，先出现的为准。

    knowledge 那份和 evidence 扫出来的那份都要留着：
    前者可能发生在更早的轮次、已滑出可见窗口，只扫证据会漏。
    """
    seen = {}
    for lst in lists:
        for c in lst or []:
            key = c.get("param") or ""
            if key not in seen:
                seen[key] = c
    return list(seen.values())
# 工具报告的「查无」状态 → (归到哪一类缺口, 给人看的一句话)
#
# 提到模块级（原来在 _unknown_from_evidence 里当局部变量），是为了让测试能读它：
# `HelpfulErrorResponseTest` 拿这张表和 `app/tools/hints.py` 的 HINT 交叉校验——
# 这里出现的每个 state 都必须有一条 hint，否则模型只知道"没查到"、
# 不知道"所以别再查"（实测会在查无之后再去查另一个工具）。
#
# bad_args 刻意不在表里：它是参数写错，不是查无。把它记成 unknown，
# 就等于给了模型一个假的拒答理由——"这台设备没有日志"实际是模型把参数拼错了。
STATE_KIND = {
    ("work_order", "no_order"): ("no_work_order", "该设备在台账中，但没有任何工单记录"),
    ("work_order", "device_not_found"): ("device_not_found", "设备编号不在台账里"),
    ("inspect_device", "device_not_found"): ("device_not_found", "设备编号不在台账里"),
}
# 合并后的"查无"分散在分面里：顶层还是 found，空的是 defect / calibration / light
# 某一面。所以按 (面名, 面自己的 state) 再查一张表，而不是只看顶层 state。
ASPECT_KIND = {
    ("defect", "no_defect_log"): ("no_defect_log", "该设备没有误判日志"),
    ("calibration", "no_calibration"): ("no_calibration", "该设备没有标定记录"),
    ("light", "no_light_record"): ("no_light_record", "该设备没有光源使用记录"),
}
def _unknown_from_evidence(ev):
    """从工具证据里回收"查了、正常返回、结果就是空"的条目。

    和 conflicts 犯的是同一个错，所以用同一个修法：原来 unknown 的三个写入口
    全在 lookup / knowledge 节点里，而诊断意图走 plan→act（route_after_understand
    对 diagnose/action 直接返回 "plan"），根本不经过那两个节点。结果是
    **unknown 在项目主场景上恒为空**——不是"工具没返回空"，是"这些分支没执行"。

    判据只认工具自己声明的 `state`，不猜文案：
      work_order           no_order / device_not_found
      inspect_device       device_not_found（顶层）
      inspect_device 分面   defect.no_defect_log / calibration.no_calibration /
                           light.no_light_record      （bad_args 是参数写错，不是查无，不收）

    `state` 是 2026-11-18 给这几个工具加的：原来只有 `error` 字符串，
    上游要么不收（unknown 恒空），要么靠文案猜（defect_log 的 error 同时用于
    参数校验失败，猜错就把「参数写错」记成「库里没有」，拒答依据本身是假的）。
    工具自己声明状态，调用方就不用猜。
    """
    out = []
    for e in ev or []:
        tool = e.get("tool")
        args = e.get("args") or {}
        r = _load_obj(e)
        if not isinstance(r, dict):
            continue
        did = r.get("device_id") or args.get("device_id") or ""
        hit = STATE_KIND.get((tool, str(r.get("state") or "")))
        if hit:
            out.append({"kind": hit[0], "what": did, "note": hit[1]})
            continue
        if tool == "inspect_device":
            # 一次调用可能同时有"误判没有""标定没有"两面空，逐面收，不合并成一条
            for aspect in ("defect", "calibration", "light"):
                part = r.get(aspect)
                if not isinstance(part, dict):
                    continue
                ahit = ASPECT_KIND.get((aspect, str(part.get("state") or "")))
                if ahit:
                    out.append({"kind": ahit[0], "what": did, "note": ahit[1]})
            continue
        # search_manual 没有 state 字段（它返回的是检索结果而不是台账记录），
        # 空 chunks 就是确定的查无。
        if tool == "search_manual" and not (r.get("chunks") or []):
            out.append({"kind": "manual_empty",
                        "what": r.get("query") or args.get("query") or "",
                        "note": "手册检索返回 0 条"})
    return out
def _merge_unknown(*lists):
    """按 (kind, what) 去重。多轮反复调同一个查不到的工具时，不该记成好几条。"""
    seen = {}
    for lst in lists:
        for u in lst or []:
            key = (u.get("kind") or "", str(u.get("what") or ""))
            if key not in seen:
                seen[key] = u
    return list(seen.values())
