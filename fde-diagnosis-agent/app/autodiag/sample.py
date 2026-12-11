"""把「判据红了」落到「一台具体的设备」——只读，不重算判据。

为什么需要这一步
----------------
agent 的诊断入口是**单台设备**（`app/graph/nodes.py:295`：判为诊断但没有设备号
就降级成追问）。而巡检事件是**判据层面**的：「缺陷记录字段越界 5 行」，
`gov_alert.detail` 里只有 `red_count` 和 `issue`，没有设备号。

2026-12-11 真跑就是这么卡住的：agent 回了一句「还缺一个设备编号」，整轮等于没诊断。

不去 import 判据层、也不重算判据条件，而是读**判据自己留下的样本**：
`gov_check_run.details` 里有 `{"table": "...", "ids": [...]}`（违规行的主键），
按主键把那几行查出来，行里就有 `equip_no`。

这是「样本 → 设备」的 join，不是「再判一次红」：
判断哪些行违规仍然只有判据那一处说了算（A-02 的教训：两把尺子必然后来打架）。

拼表名必须走 `sql.Identifier`
---------------------------
`table` 来自库里的 jsonb。虽然是自家数据，但拼 SQL 这件事一旦破例，
下一次「自家数据」就可能是被污染的。所以先用白名单正则卡形状，
再用 `sql.Identifier` 构造，不写任何字符串拼接。
"""

from __future__ import annotations

import re
from typing import Any

from psycopg import sql

# 表名白名单形状：`public.biz_defect_record` 这种两段式小写标识符。
# 依据：库里业务表都在 public 下、全小写下划线（gov_/biz_/md_ 三组前缀）。
# 失效条件：出现跨 schema 或带大写的表名时，这条要重新设计而不是放宽。
_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")

# 当设备列的名字。收窄到这几个已知拼法，不做"名字里含 dev 就算"那种猜测——
# 猜错会把批次号/工位号当成设备号，然后诊断出一台不存在的设备。
_DEVICE_COLS = ("equip_no", "device_no", "device_id", "equip_code")

# 设备号形状：`CX-101` 这类「2–4 个大写字母 + 连字符 + 3–4 位数字」。
# 依据：md_device.equip_no 的实际取值（CX-101…CX-106）。
# 只用来**校验**从行里取到的值，不用来从自由文本里捞设备号。
_DEVICE_RE = re.compile(r"^[A-Z]{2,4}-\d{3,4}$")


def _pk_of(conn, schema: str, table: str) -> str | None:
    """查单列主键名。复合主键返回 None（本函数只处理能唯一命名一行的表）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT a.attname
              FROM pg_index i
              JOIN pg_attribute a
                ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
             WHERE i.indrelid = %s::regclass AND i.indisprimary
            """,
            (f"{schema}.{table}",),
        )
        cols = [r[0] if not isinstance(r, dict) else r["attname"] for r in cur.fetchall()]
    return cols[0] if len(cols) == 1 else None


def _sample_row(conn, schema: str, table: str, ids: list[str]) -> dict | None:
    pk = _pk_of(conn, schema, table)
    if not pk:
        return None
    q = sql.SQL(
        "SELECT * FROM {tbl} WHERE {pk}::text = ANY(%s) ORDER BY {pk}::text LIMIT 1"
    ).format(tbl=sql.Identifier(schema, table), pk=sql.Identifier(pk))
    with conn.cursor() as cur:
        cur.execute(q, (ids,))
        row = cur.fetchone()
    return dict(row) if row else None


def device_of(conn, event: dict[str, Any]) -> tuple[str, str] | None:
    """从事件对应的巡检台账里，取一台**真实涉及**该判据红灯的设备。

    返回 `(device_id, 依据说明)`；取不到返回 None（取不到就是取不到，不编）。

    依据说明会写进 prompt 与事件 detail，让"这台是哪来的"可追溯。
    """
    run_id = (event.get("detail") or {}).get("run_id")
    if not run_id:
        return None

    with conn.cursor() as cur:
        cur.execute("SELECT details FROM gov_check_run WHERE run_id = %s", (run_id,))
        hit = cur.fetchone()
    details = (hit["details"] if isinstance(hit, dict) else (hit[0] if hit else None)) or {}
    table = str(details.get("table") or "").strip()
    ids = details.get("ids") or []
    if not table or not ids or not _TABLE_RE.match(table):
        return None

    schema, _, name = table.partition(".")
    row = _sample_row(conn, schema, name, [str(x) for x in ids])
    if not row:
        return None

    for col in _DEVICE_COLS:
        val = str(row.get(col) or "").strip().upper()
        if val and _DEVICE_RE.match(val):
            return val, f"{table} 的 {len(ids)} 行违规记录之一（如 {col}={val}）"

    # 行里没有设备列（例如工位归属问题只有 station）：如实返回取不到。
    return None
