"""读：从 `gov_alert` 里挑一条「红了但还没被诊断过」的活事件，翻成一句人话。

只读，不写。这个模块对外只有两个函数：`pick()` 与 `to_prompt()`。

挑哪一条
--------
按 `last_seen` 倒序取最新的一条，理由是最新红的那条最可能还在现场。
`NOT EXISTS` 子查询是幂等闸（B-03）：同一个目标只要还有一条活着的
`autodiag:` 事件，就不再诊断第二次。目标关掉（红消失）之后 key 释放，
下次再红才会重新诊断——与 `ux_alert_alive` 那套「同一件事只留一条活着的」同构。

为什么不直接用 `detail.issue` 做过滤
-----------------------------------
`detail` 是 jsonb，键由 `raise_alerts.py` 决定，没有登记册。这里只在
`ids` / `new_ids` **存在且是 list** 时用来报行数，缺了就退回标题——
不猜结构，也不因为某个键不在就跳掉一条真红（A-02 的教训：判据/数据形态变了，
不能变成「静默跳过」）。
"""

from __future__ import annotations

from typing import Any

# 自己的 check_id 与 dedup_key 前缀。放在一个地方，sink 也引用它，
# 免得两边写歪一个字符就变成「永远挑不到」或「永远重复挑」。
SELF_CHECK_ID = "autodiag"
KEY_PREFIX = "autodiag:"

# 挑候选：必定只返回 0 或 1 行。
#
# 为什么排除 check_id = 自己：autodiag 自己写的事件 kind 借的是 check_red，
# 不过滤就会「诊断诊断事件」，第二轮开始自噬。
PICK_SQL = """
SELECT g.dedup_key, g.check_id, g.severity, g.title, g.detail, g.last_seen
  FROM gov_alert g
 WHERE g.kind = 'check_red'
   AND g.state <> 'closed'
   AND g.check_id <> %(self_check_id)s
   AND NOT EXISTS (
        SELECT 1 FROM gov_alert a
         WHERE a.dedup_key = %(prefix)s || g.dedup_key
           AND a.state <> 'closed'
   )
 ORDER BY g.last_seen DESC
 LIMIT 1
"""

# 目标还活着吗：诊断要几十秒，这期间巡检可能已经把它关掉了。
# 结论写回去之前必须复核，否则会留下一条「目标已归零、诊断还在报红」的记录。
ALIVE_SQL = """
SELECT 1 FROM gov_alert
 WHERE dedup_key = %s AND state <> 'closed'
 LIMIT 1
"""


def pick(conn) -> dict[str, Any] | None:
    """挑一条待诊断的活事件。没有就返回 None（不是出错）。"""
    with conn.cursor() as cur:
        cur.execute(PICK_SQL, {"self_check_id": SELF_CHECK_ID, "prefix": KEY_PREFIX})
        row = cur.fetchone()
    return dict(row) if row else None


def is_alive(conn, dedup_key: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(ALIVE_SQL, (dedup_key,))
        return cur.fetchone() is not None


def _row_count(detail: Any) -> int | None:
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

    只用事件里**已经在页面上给人看过的**信息（title、check_id、行数），
    再加一个从样本行 join 出来的设备号（`sample.device_of` 给的），
    不加「可能是什么原因」这类猜测——那是诊断的产出，不能从输入里借。

    为什么要带设备号：agent 的 intake 判为诊断却没有设备号时会降级成追问
    （`app/graph/nodes.py:295`）。2026-12-11 真跑就是这里卡住的，回了
    「还缺一个设备编号」。带上是让它真能开工，不是替它做判断。

    开头「系统自动诊断任务」和「不要反问」也在那次真跑后补的：
    prompt 是软约束，硬的那道是 `model.looks_like_clarification`，两个都要。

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
