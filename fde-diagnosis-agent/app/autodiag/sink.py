"""写：往 `gov_alert` 里写**自己那一条**，以及只关自己那一条。

边界（Obsidian《定时自动诊断》7.1）在这里落成 SQL：

- 写：`dedup_key = 'autodiag:' + 目标 key`、`check_id = 'autodiag'`
- 不写：目标事件任何字段
- 关：`WHERE check_id = 'autodiag'` 是硬约束，不是习惯

`kind` 为什么写 `check_red`
--------------------------
`mock-mes/sql/014_alerts.sql:17` 把 kind 用 CHECK 锁成三个值，没有「自动诊断」。
演示件选择借 `check_red`（语义上这条事件确实是「因判据红而生」），
代价是 kind 不再能精确区分「判据红」与「诊断产物」；补偿是把真实来源写进
`detail.autodiag.derived_from_kind`，并且 `check_id='autodiag'` 是第二道可区分标识。

什么时候该换成真 kind：有第三方按 kind 做统计或分派时，那时加 017 迁移才值。
"""

from __future__ import annotations

import json
from typing import Any

from app.autodiag.model import TITLE_MAX, DiagResult
from app.autodiag.source import KEY_PREFIX, SELF_CHECK_ID

# 借用的 kind。见模块 docstring。
KIND_BORROWED = "check_red"

# 责任人栏：中控台那一列显示的就是它。写「自动诊断」比留空好——
# 留空会显示「待指派」，读起来像没人管。
SELF_OWNER = "自动诊断"

_FIND_SQL = """
SELECT alert_id FROM gov_alert
 WHERE dedup_key = %s AND state <> 'closed'
 LIMIT 1
"""

_INSERT_SQL = """
INSERT INTO gov_alert
       (dedup_key, check_id, kind, severity, title, detail, owner, first_seen, last_seen)
VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
RETURNING alert_id
"""

_UPDATE_SQL = """
UPDATE gov_alert
   SET last_seen = %s, seen_count = seen_count + 1,
       title = %s, severity = %s, detail = %s::jsonb
 WHERE alert_id = %s
"""

# 关自己：`check_id = %s` 那一条不是装饰。少写它，一条 dedup_key 撞车的
# UPDATE 就能把巡检的事件关掉——这正是 B-07「无人值守改 state」要堵的口子。
_CLOSE_SQL = """
UPDATE gov_alert
   SET state = 'closed', closed_at = %s, closed_reason = %s
 WHERE dedup_key = %s AND check_id = %s AND state <> 'closed'
RETURNING alert_id
"""

# 清孤儿：目标已经关掉、自己还开着的那些，关掉。
#
# 为什么必须有这一步：`runner` 只在「诊断期间目标归零」时关自己（stale 分支）。
# 如果目标是在**两次运行之间**被别人关掉的（复跑归零、人工 close），下一次
# `source.pick` 根本不会挑它，于是那条诊断结论永远挂在中控台上——一条没人管、
# 也没人知道它已经失效的红。这正是 B-05「撤掉还必须不响」的反面。
#
# `substr(a.dedup_key, 10)`：`'autodiag:'` 是 9 个字符，1-based 所以从第 10 位起。
# 这个魔数必须跟着 KEY_PREFIX 一起改（单测里钉住了两者的长度关系）。
_ORPHAN_SQL = """
UPDATE gov_alert a
   SET state = 'closed', closed_at = %s,
       closed_reason = '目标事件已归零，这条诊断结论随之失效'
 WHERE a.check_id = %s
   AND a.state <> 'closed'
   AND NOT EXISTS (
        SELECT 1 FROM gov_alert t
         WHERE t.dedup_key = substr(a.dedup_key, 10)
           AND t.state <> 'closed'
   )
RETURNING a.alert_id
"""


def self_key(target_key: str) -> str:
    return f"{KEY_PREFIX}{target_key}"


def build_title(result: DiagResult) -> str:
    """`哪件事 → 结论`，压到标题上限内。

    截断在「结论」那一半做：目标那半是别人的话，先保它；
    结论被截了至少还能从 `detail.autodiag.headline` 读全。
    """
    head = f"{result.target_title} → "
    return (head + result.outcome.headline)[:TITLE_MAX]


def build_detail(result: DiagResult) -> dict[str, Any]:
    o = result.outcome
    return {
        # 中控台第 4 列读的是 detail.issue_short（console.html:709）。
        # 不填就显示「—」，看起来像类别缺失；填「诊断」既短又说得清这一行是谁写的。
        "issue_short": "诊断",
        "autodiag": {
            "status": o.status.value,
            "headline": o.headline,
            "final_text": o.final_text,
            "cite": o.cite,
            "trace_id": o.trace_id,
            "elapsed_s": round(o.elapsed_s, 1),
            "error": o.error,
            "blocked": o.blocked,
            "target_dedup_key": result.target_dedup_key,
            "target_check_id": result.target_check_id,
            # 诊断落在哪台设备、这台是怎么来的（可追溯，别让人以为设备是判据给的）
            "device": result.device,
            "device_evidence": result.device_evidence,
            # 借用了谁的 kind，留个记号（模块 docstring 说的补偿）。
            "derived_from_kind": KIND_BORROWED,
        }
    }


def write(conn, result: DiagResult, now) -> tuple[int, bool]:
    """写自己那一条。返回 (alert_id, 是不是新建的)。

    更新也涨 `seen_count`：它回答「这件事存在了几轮」，不是「推了几次」
    （与 `raise_alerts.py:175` 的口径一致）。
    """
    key = self_key(result.target_dedup_key)
    title = build_title(result)
    payload = json.dumps(build_detail(result), ensure_ascii=False, default=str)

    with conn.cursor() as cur:
        cur.execute(_FIND_SQL, (key,))
        hit = cur.fetchone()
        if hit:
            alert_id = hit[0] if not isinstance(hit, dict) else hit["alert_id"]
            cur.execute(
                _UPDATE_SQL,
                (now, title, result.severity, payload, alert_id),
            )
            return alert_id, False
        cur.execute(
            _INSERT_SQL,
            (key, SELF_CHECK_ID, KIND_BORROWED, result.severity, title,
             payload, SELF_OWNER, now, now),
        )
        row = cur.fetchone()
        return (row[0] if not isinstance(row, dict) else row["alert_id"]), True


def close_own(conn, target_key: str, now, reason: str) -> int:
    """目标已经归零时，关掉自己那条。只认 check_id='autodiag'。"""
    with conn.cursor() as cur:
        cur.execute(_CLOSE_SQL, (now, reason, self_key(target_key), SELF_CHECK_ID))
        row = cur.fetchone()
        return 0 if row is None else 1


def close_orphans(conn, now) -> int:
    """把「目标已关、自己还开着」的诊断事件全部关掉。返回关了几条。

    每轮开跑时先跑一次。它不是清理垃圾，是让中控台上不会留着已经失效的红。
    """
    with conn.cursor() as cur:
        cur.execute(_ORPHAN_SQL, (now, SELF_CHECK_ID))
        return len(cur.fetchall() or [])
