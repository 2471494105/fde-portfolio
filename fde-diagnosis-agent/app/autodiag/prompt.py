"""纯渲染：把一条事件翻成给 agent 的一句任务描述。不读库、不调模型、不做判断。

按 DOC-152 从 `source.py` 抽出来：渲染是纯函数，原来和两条 SQL 住在一起，
想单独测 prompt 的措辞就得先造一个假连接。

只用事件里**已经在页面上给人看过的**信息（title、check_id、行数），
再加一个从样本行 join 出来的设备号（`sample.device_of` 给的），
不加「可能是什么原因」这类猜测——那是诊断的产出，不能从输入里借。
"""

from __future__ import annotations

from typing import Any

# 只有当"事件属于谁"已经确定时才渲染设备行；空字符串表示没落上设备，
# 那一条会落成 insufficient，不会装成诊断完成。


def row_count(detail: Any) -> int | None:
    """detail 里能确认的**总数**。确认不了就返回 None，不许编 0。

    优先 `red_count`（判据自报的总数）。**不用 `new_ids`**：它是「本轮新增」
    而不是总数，`new_ids: []` 会被算成 0——2026-12-11 真跑就踩了这个坑，
    prompt 里写成「涉及 0 行」，而标题写着「5 行」，模型当场看见了这对矛盾。
    """
    if not isinstance(detail, dict):
        return None
    rc = detail.get("red_count")
    if isinstance(rc, int):
        return rc
    for key in ("ids", "sample_ids"):
        v = detail.get(key)
        if isinstance(v, list):
            return len(v)
    return None


def to_prompt(event: dict[str, Any], device: str = "", evidence: str = "") -> str:
    """把一条事件翻成一句给 agent 的话。

    为什么要带设备号：agent 的 intake 判为诊断却没有设备号时会降级成追问
    （`app/graph/nodes.py` 的 `if intent == "diagnose" and not ids`）。2026-12-11
    真跑就是这里卡住的，回了「还缺一个设备编号」。带上是让它真能开工，不是替它做判断。

    开头「系统自动诊断任务」和「不要反问」也在那次真跑后补的：
    prompt 是软约束，硬的那道是 `judge.looks_like_clarification`，两个都要。

    为什么用 `issue_name` 而不是 `title`
    ------------------------------------
    `title` 里带计数（「缺陷记录字段越界或空批次：5 行（新增 0）」）。把它交给模型，
    它会把「5 行」引用进结论，而 agent 的数字护栏要求每个数字都有工具出处
    （来自 prompt 文本的算无出处）——第一次带数字真跑就被拦成了 blocked。

    `detail.issue_name` 是同一件事的**无数字描述**（「缺陷记录字段越界、时间穿越、
    批次为空」）。给出问题、不给出答案，让模型自己去查，这本来就该是诊断的形态。
    行数仍然写进给**人看**的标题（`sink.build_title` 用 target_title），只是不进 prompt。
    """
    detail = event.get("detail") or {}
    name = str(detail.get("issue_name") or "").strip()
    title = (event.get("title") or "").strip() or "一条判据红了"
    issue = name or title
    check_id = event.get("check_id") or "未知判据"
    dev = f"涉及的设备：{device}（依据：{evidence}）\n" if device else ""
    return (
        "【系统自动诊断任务】\n"
        f"巡检的判据 {check_id} 报了红：{issue}。\n"
        f"{dev}"
        "这不是人在跟你对话：不要反问，不要要求补充设备编号、时间范围或口径，"
        "需要什么上下文就自己去查。\n"
        "请自己查库核实这批问题涉及哪些行、错在哪，判断最可能的根因"
        "（指到具体的表/字段/取值），再给出下一步处置建议（谁做什么、做完怎样算好）。\n"
        "查不到的就明说查不到，不要猜。"
    )
