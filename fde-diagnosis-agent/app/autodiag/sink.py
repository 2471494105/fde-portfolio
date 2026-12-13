"""写：往 `gov_alert` 里写**自己那一条**。**不关任何事件。**

边界（Obsidian《定时自动诊断》7.1，DOC-151 收紧）在这里落成 SQL：

- 写：`dedup_key = 'autodiag:' + 目标 key`、`check_id = 'autodiag'`
- 不写：目标事件任何字段
- **不关：** `close_own` / `close_orphans` 已在 DOC-151 撤掉。

为什么不再自动关
----------------
原实现每轮开跑先扫「目标已归零、自己还开着」的结论并关掉，理由是「不留失效的红」。
但那是把两件事判成一件事：**目标归零 ≠ 这件事查清了**。判据红消失可能只是数据被改回去了，
根因还在；自动关单会让中控台上那行结论无声消失，读的人以为问题解决了。
关单改由人认领——「撤掉还必须不响」的反面不是「撤掉就自动关」，是「撤掉要留痕」。

代价：目标归零后，那条诊断结论会一直挂着，直到有人关。这是有意的：
它挂着的时候，`detail.autodiag.target_dedup_key` 还能告诉人它当初是哪条红的结论。

`kind` 为什么写 `check_red`
--------------------------
`mock-mes/sql/014_alerts.sql` 把 kind 用 CHECK 锁成三个值，没有「自动诊断」。
演示件选择借 `check_red`（语义上这条事件确实是「因判据红而生」），
代价是 kind 不再能精确区分「判据红」与「诊断产物」；补偿是把真实来源写进
`detail.autodiag.derived_from_kind`，并且 `check_id='autodiag'` 是第二道可区分标识。

什么时候该换成真 kind：有第三方按 kind 做统计或分派时，那时加 017 迁移才值。
"""

from __future__ import annotations

import json
from typing import Any

from app.autodiag.contract import KEY_PREFIX, SELF_CHECK_ID, TITLE_MAX, DiagResult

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
            # 「是不是结论」这一问是谁回答的（route/no_evidence/text/no_intent，空=没发生）。
            # 落库是为了让值班的人能看出「这条 insufficient 是图说的，还是词表猜的」——
            # 猜出来的才需要人去修 prompt，图说的只需要人补输入。
            "kind_source": o.kind_source,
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


def write(conn, result: DiagResult, now,
          severity: str | None = None) -> tuple[int, bool]:
    """写自己那一条。返回 (alert_id, 是不是新建的)。

    更新也涨 `seen_count`：它回答「这件事存在了几轮」，不是「推了几次」
    （与 `raise_alerts.py` 的口径一致）。

    `severity` 可覆盖 `result.severity`：`DiagResult.severity` 的语义是
    「结论能不能用 → 红/黄」，只适合单条事件诊断。定期回归是**状态灯**，
    全绿也要更新那条事件（否则中控台永远停在最后一次红，等于假红），
    那时红/黄由「本轮有没有没给出结论的」决定，不能沿用 usable 那套。
    """
    key = self_key(result.target_dedup_key)
    title = build_title(result)
    sev = severity or result.severity
    payload = json.dumps(build_detail(result), ensure_ascii=False, default=str)

    with conn.cursor() as cur:
        cur.execute(_FIND_SQL, (key,))
        hit = cur.fetchone()
        if hit:
            alert_id = hit[0] if not isinstance(hit, dict) else hit["alert_id"]
            cur.execute(
                _UPDATE_SQL,
                (now, title, sev, payload, alert_id),
            )
            return alert_id, False
        cur.execute(
            _INSERT_SQL,
            (key, SELF_CHECK_ID, KIND_BORROWED, sev, title,
             payload, SELF_OWNER, now, now),
        )
        row = cur.fetchone()
        return (row[0] if not isinstance(row, dict) else row["alert_id"]), True
