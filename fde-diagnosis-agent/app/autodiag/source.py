"""读：从 `gov_alert` 里挑一条「红了但还没被诊断过」的活事件。

只读，不写。对外只有两个函数：`pick()` 与 `is_alive()`。
渲染（`to_prompt`）按 DOC-152 搬到了 `prompt.py`——那部分是纯函数，
不该为了一条 SQL 的测试去造假连接。

挑哪一条
--------
按 `last_seen` 倒序取最新的一条，理由是最新红的那条最可能还在现场。
`NOT EXISTS` 子查询是幂等闸（B-03）：同一个目标只要还有一条活着的
`autodiag:` 事件，就不再诊断第二次。目标关掉（红消失）之后 key 释放，
下次再红才会重新诊断——与 `ux_alert_alive` 那套「同一件事只留一条活着的」同构。

为什么不直接用 `detail.issue` 做过滤
-----------------------------------
`detail` 是 jsonb，键由 `raise_alerts.py` 决定，没有登记册。这里不猜结构，
也不因为某个键不在就跳掉一条真红（A-02 的教训：判据/数据形态变了，
不能变成「静默跳过」）。
"""

from __future__ import annotations

from typing import Any

# 身份常量在 `contract`——写路径不该 import 读路径。这里 re-export 是过渡，
# 下一批删掉。
from app.autodiag.contract import KEY_PREFIX, SELF_CHECK_ID  # noqa: F401

# 挑候选：必定只返回 0 或 1 行。
#
# 为什么排除 check_id = 自己：autodiag 自己写的事件 kind 借的是 check_red，
# 不过滤就会「诊断诊断事件」，第二轮开始自噬。
#
# 为什么按 first_seen 升序，不按 last_seen
# ----------------------------------------
# 原先排 `last_seen DESC`，理由是「最新红的那条最可能还在现场」。这条理由
# 只对**刚出现**的红成立，对**长期红着**的不成立：`raise_alerts` 每次巡检都会
# 把还红着的 `last_seen` 刷成 now，于是那条最老的红在排序里永远是最新的——
# 它一直排第一，诊断完被 `NOT EXISTS` 排除，下一轮又轮到次新的；
# 只要新红持续进来（`MAX_PER_RUN=1`），队尾那条**永远轮不到**。
# 这不是丢了，是一直排不上，而台账看起来「每轮都在干活」。
#
# `first_seen` 是事件第一次出现的时间，巡检不刷新它，所以升序就是
# 「最老的先处理」。代价是新红要排队——但排队是可见的延迟，饿死是不可见的。
# 而且诊断前还有 `_run_locked` 的 `is_alive` 复核：真去诊断一条已经修好的红，
# 会走 `stale` 分支、结论不落库，不会造出假结论。
PICK_SQL = """
SELECT g.dedup_key, g.check_id, g.severity, g.title, g.detail,
       g.last_seen, g.first_seen
  FROM gov_alert g
 WHERE g.kind = 'check_red'
   AND g.state <> 'closed'
   AND g.check_id <> %(self_check_id)s
   AND NOT EXISTS (
        SELECT 1 FROM gov_alert a
         WHERE a.dedup_key = %(prefix)s || g.dedup_key
           AND a.state <> 'closed'
   )
 ORDER BY g.first_seen ASC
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
