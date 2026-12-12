# -*- coding: utf-8 -*-
"""档案面与事实面的一致性：同一个字段，两处出数，就只能算同一个值。

为什么单独一个文件
------------------
`devices`（消费面/档案面，`inspect_device` 的 `profile` 从这里出）与
`facts.device_fact_current`（事实层，`profile.fact_refs` 从这里出）是
**同一批设备属性的两个出口**。两层一旦分叉，`inspect_device` 一次返回里就带着
两个互相矛盾的值：模型看得见档案面，判据 `_fact_audit` 只认事实面，于是
模型照工具回答、判据判它撒谎。

2026-12-04 22:54 那轮 k=3 实测 40.7%（11/27），14 条红全是「设备事实无法回指」；
2026-12-12 22:43 复现（12/27，15 条），明细逐字是
`claim[19] ... profile.maintenance_cycle_days 值不等：claim=90 fact=30` 与
`profile.station 正文没写该值：fact='1号工位' text='...1-3号工位'`。
两条都不是模型退步：`devices` 还是种子里的 `3号线 / 1-3号工位 / 90`，
`facts` 已是 12-04 `align_client_mes` 对齐后的 `A线 / 1号工位 / 30`。

为什么不写成"判据放宽"
----------------------
放宽判据只是让这一批红变绿，下次换个字段再分叉一次，同一批用例会再红一次。
分叉本身是**起点错**：复位只重放 `002_data.sql`（只写 `devices`），
`facts` 那条 SCD 链一条都没回滚。所以这里做的是"起跑前能不能跑"的判定，
与 `scripts/preflight.py` 同一类，不进 `GRADER_FILES` —— 它不参与 `judge()`
的任何一个 verdict，只回答一个问题：这次跑出来的数字有没有意义。

口径
----
只比 `FIELDS` 这七个键，只比两边都有值的格：
- 档案面没有这个键 → 不判（`devices` 允许缺列）；
- 事实层没有这个键 → 记「缺」，那是回指缺口，另有 `device_facts` 覆盖检查；
- 两边都有但值不等 → 记差异，这就是本条要拦的东西。

失效条件
--------
① `devices` 改成由 `stg.devices` + 投影派生（视图/物化）→ 两处天然同源，
   本条会变成同义反复，届时应改判"派生链有没有断"而不是"两个值等不等"。
② 新增档案字段而没加进 `FIELDS` → 该字段分叉不会被拦（漏检方向，不是误报方向）。
③ 若某天确实要允许两层不同（例如"档案登记值"故意保留历史），
   必须先在 `docs/` 里登记这条设计，再把对应键从这里删掉——不许默默放宽。
"""

from __future__ import annotations

import datetime as _dt

# 与 `app/tools/inspect.py` 的 `FACT_KEYS`、`scripts/preflight.py` 的 `FACT_KEYS`
# 同一份口径：三处各自写死是刻意的——哪一处先失守，另两处还有机会喊。
FIELDS = (
    "line",
    "station",
    "camera_model",
    "lens_model",
    "light_model",
    "install_date",
    "maintenance_cycle_days",
)


def norm(value):
    """把一层里取到的值拍成可比的字符串。

    只做三件事：None → 空串；date/datetime → ISO 日（`2023-01-05` 与
    `datetime(2023,1,5)` 是同一个事实）；其余 `str().strip()`。
    数值不做 `30` / `30.0` 的等价——两者在本库里不会同时出现，
    真出现了就是一层写错，应该红而不是被静默抹平。
    """
    if value is None:
        return ""
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()[:10]
    return str(value).strip()


def layer_diff(devices, facts, fields=FIELDS):
    """两层不一致的地方，返回人话列表（空 = 一致）。

    devices: {device_id: {field: value}}
    facts  : {device_id: {fact_key: value}}

    返回的每条都带设备号、键名、两侧的值——只说"不一致"的告警，
    值班的人还得自己再查一遍库，那这条闸就等于没写。
    """
    out = []
    for did in sorted(devices or {}):
        d = devices[did] or {}
        f = (facts or {}).get(did) or {}
        for key in fields:
            if key not in d:
                continue
            if key not in f:
                out.append(f"{did}.{key} 事实层缺这个键（档案面={norm(d[key])!r}）")
                continue
            dv, fv = norm(d[key]), norm(f[key])
            if dv != fv:
                out.append(f"{did}.{key} 档案面={dv!r} 事实面={fv!r}")
    return out


def aligned(devices, facts, fields=FIELDS):
    return not layer_diff(devices, facts, fields)


def _dicts(cur):
    """把结果行统一成 dict。

    调用方的 `row_factory` 可能是 `dict_row` 也可能是元组（两处调用点各用一种），
    这里不做假设——2026-12-12 第一版按元组下标取，撞上 `dict_row` 直接 KeyError 0。
    """
    cols = [d.name for d in cur.description]
    for row in cur.fetchall():
        if isinstance(row, dict):
            yield {k: row[k] for k in cols}
        else:
            yield dict(zip(cols, row))


def load_devices(conn, fields=FIELDS):
    """读档案面。conn 是已连上的 psycopg 连接（调用方管事务与关闭）。"""
    cols = ", ".join(fields)
    with conn.cursor() as cur:
        cur.execute(f"SELECT device_id, {cols} FROM public.devices")
        return {r["device_id"]: {k: r[k] for k in fields} for r in _dicts(cur)}


def load_facts(conn, tenant, fields=FIELDS):
    """读事实面的当前行（`device_fact_current` 视图本身就是 `valid_to IS NULL` 那一层）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT entity_id, fact_key, value FROM facts.device_fact_current"
            " WHERE tenant = %s", (tenant,))
        rows = list(_dicts(cur))
    out = {}
    for r in rows:
        if r["fact_key"] in fields:
            out.setdefault(r["entity_id"], {})[r["fact_key"]] = r["value"]
    return out
