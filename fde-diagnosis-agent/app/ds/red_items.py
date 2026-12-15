"""逐项身份 `details.red_items`：写侧规约 + 读侧差集（K-20，2026-12-12）。

为什么需要它
------------
K-15 把归因做到了**判据级**：这条判据这一轮是新红还是老红。实测立刻露出局限
（`defect_fields` 真库 5 行、`alarm_ack` 40 行、`station_contract` 362 行）：
同一道判据里「上周红的是 A 行、这周红的是 B 行」会显示成 `persisting`，
于是「清掉 3 行、新增 1 行」被读成「一条老红还在」。判据级的红数不变，
做事的人和没做事的人看起来一样——这是比不分项更糟的假象。

一手依据（2026-12-12 fetch 原文核对）
------------------------------------
- Great Expectations `result_format`
  （https://docs.greatexpectations.io/docs/reference/expectations/result_format/）：
  「`unexpected_index_column_names`: Defines the columns that can be used to identify
  unexpected results. For example, **primary key (PK) column(s) or other columns with
  unique identifiers**.」→ 逐项身份 = 主键，不是整行。
  同页 `include_unexpected_rows`：「returns **EVERY row** for each unexpected value …
  In large tables, this could result in an **unmanageable amount of data**.」
  → 台账里只放键，不放行内容（本表 `details` 是 jsonb，塞行会把它撑成事故）。
  同页 `partial_unexpected_count`：「Sets the number of results to include …
  Set the value to zero to suppress」→ 截断必须是**显式参数**，并且要说清「这是部分」。
- dbt snapshots `unique_key`（https://docs.getdbt.com/docs/build/snapshots）：
  「A primary key — a **non-null** column … that **uniquely identifies** each row」；
  「Ensure your unique key is really unique … it's extremely important」
  → 键集合不许有重复。dbt 建议加唯一性测试；这里直接做成运行时自检。

四条规约
--------
R1 只放键（`列=值` 或上游已有的稳定键），不放行内容。
R2 超过 `CAP` 就截断，并写 `red_items_total`（真实项数）与 `red_items_truncated`。
R3 键去重后若仍有重复（两个不同项映到同一个键），保留去重集合但置
   `red_items_dup`；读侧见到非 0 就**不下差集结论**（身份不唯一 → 差集无意义）。
R4 列不出来时写 `red_items_omitted`，不往 `red_items` 里塞哨兵字符串——
   `red_items` 永远是 list（可能是空），类型判断只发生在「有没有这个键」。

`CAP` 为什么是 500（阈值必须说清出处，写不出就标 TODO）
- 不是「够看 20 条」那种展示口径。GX 的 `partial_unexpected_count` 默认 20 是给
  Data Docs **渲染**用的样本；这里的 `red_items` 是**差集输入**，差集要求完整性，
  所以上限只能定在「比真数据大一个量级」。
- 真库实测（2026-12-12 各判据最新一行）：最大是 `station_contract` 的 362 个键
  （1 键/违约行），其次 `alarm_ack` 40、`defect_fields` 5。取 500 留 ~38% 余量。
- 体积：一个键约 30–40 字节，500 个 ≈ 16 KB jsonb，PG 会自己 TOAST，可接受。
- **失效条件**：某道判据的红项数**常态化**超过 500（例如工单从 362 涨到 5000），
  说明它缺的是「分组/分页」语义，不是把 CAP 调大——那时应当按
  `contract_id` 之类做分组键，或让该判据自报 `red_items_omitted`。若真要调大，
  必须同时重算 `gov_check_run` 单行体积上限，并在 `docs/` 里改这一段的数。
"""

from __future__ import annotations

from datetime import date, datetime

CAP = 500

# `red_items_omitted` 的两种取值。它是「这一维列不出来」的**原因**，
# 不是一个结论——读侧不许把 omitted 当「没红」。
OMIT_NOT_ENUMERABLE = "not_enumerable"
OMIT_DUPLICATE = "duplicate_keys"


def norm(v) -> str:
    """把值规范成可跨轮比较的字符串。

    为什么不用 `str(v)` 了事：同一个日期这一轮是 `datetime`、下一轮可能是
    `"2027-01-01T08:00:00"` 字符串（CSV 源与库源），两种写法差一个 `T` 就变成
    「一整批新项」。这里把时间统一成 ISO，布尔统一成小写，`None` 统一成 `null`。
    局限：数值 `1` 与 `1.0` 仍是两个键（`str` 不同）；真要合并得先约定列类型，
    本代不做——**失效条件**：若出现同一列在两轮里既写 `1` 又写 `1.0`，差集会误报。
    """
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v).strip()


def key(col, val) -> str:
    """`列=值` 形态的键。列名也过一遍 `norm`，避免 `" pk"` 与 `"pk"` 变成两批项。"""
    return f"{norm(col)}={norm(val)}"


def payload(items, total: int | None = None) -> dict:
    """写侧要合并进 `details` 的那几个键。`items=None` 表示「列不出来」。

    `total` 是**真实项数**（可以大于 `len(items)`，截断时就是这种情况）；不传则取
    `len(items)`。`items` 为空但 `total > 0` 也按「列不出来」处理——那种组合只可能
    是调用方忘了传键，此时说「没列」比说「没有项」诚实。
    """
    if items is None:
        return {"red_items": [], "red_items_total": int(total or 0),
                "red_items_truncated": False, "red_items_omitted": OMIT_NOT_ENUMERABLE}
    keys = [norm(x) for x in items]
    n = len(keys) if total is None else int(total)
    uniq = sorted(set(keys))
    out = {
        "red_items": uniq[:CAP],
        "red_items_total": n,
        "red_items_truncated": n > CAP,
    }
    if len(uniq) != len(keys):
        # 去重后的集合照旧给出（信息别丢），但把「身份不唯一」这件事说出来。
        out["red_items_dup"] = len(keys) - len(uniq)
    if n > 0 and not uniq:
        out["red_items_omitted"] = OMIT_NOT_ENUMERABLE
    return out


def payload_of(details: dict | None) -> dict:
    """从一行 `details` 里取出这一维，归一成 `{present, items, total, truncated,
    omitted, dup}`。`present=False` 表示写侧压根没写这一维（老数据都是这样）。"""
    d = details if isinstance(details, dict) else {}
    has = "red_items" in d or "red_items_omitted" in d
    items = d.get("red_items")
    items = list(items) if isinstance(items, (list, tuple)) else []
    total = d.get("red_items_total")
    try:
        total = int(total) if total is not None else len(items)
    except (TypeError, ValueError):
        total = len(items)
    return {
        "present": has,
        "items": items,
        "total": total,
        "truncated": bool(d.get("red_items_truncated")),
        "omitted": d.get("red_items_omitted"),
        "dup": int(d.get("red_items_dup") or 0),
    }


# 差集的状态。前四个是「这一维用不了」，后两个是「用得了」。
ITEM_STATES = ("diffed", "unwritten", "cur_omitted", "prev_omitted",
               "no_prev", "truncated", "dup_keys")


def diff(cur: dict | None, prev: dict | None) -> dict:
    """两行的逐项差集。返回 `{state, new, cleared, same, total, truncated, omitted}`。

    三条不许省的边界：
    1. **任一侧被截断，两个方向都不下结论。** 上一轮只列了前 500 个键，这一轮某个
       键「不见了」不等于它被清掉——它可能原本就在没列出来的那部分里。反向同理，
       `new` 也会把「上一轮在暗处」的键误报成新增。依据同 dbt 比对不上就说比不了。
    2. **键不唯一（`red_items_dup > 0`）不下结论。** 两个不同的项映到同一个键，
       差集算出来的是噪声，比不分项更糟。
    3. **写侧没写这一维（`present=False`）报 `unwritten`，不报「没有项」。**
       老台账只有判据级信息，把缺失读成空集会凭空造出「全部清掉了」的结论。
    """
    c = payload_of(cur)
    if not c["present"]:
        return {"state": "unwritten", "new": None, "cleared": None, "same": None,
                "total": None, "truncated": False, "omitted": None}
    if c["omitted"]:
        return {"state": "cur_omitted", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": c["truncated"], "omitted": c["omitted"]}
    if prev is None:
        return {"state": "no_prev", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": c["truncated"], "omitted": None}
    p = payload_of(prev)
    if not p["present"]:
        return {"state": "prev_omitted", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": c["truncated"], "omitted": "prev_unwritten"}
    if p["omitted"]:
        return {"state": "prev_omitted", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": c["truncated"], "omitted": p["omitted"]}
    if c["truncated"] or p["truncated"]:
        return {"state": "truncated", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": True, "omitted": None}
    if c["dup"] or p["dup"]:
        return {"state": "dup_keys", "new": None, "cleared": None, "same": None,
                "total": c["total"], "truncated": False, "omitted": OMIT_DUPLICATE}
    cs, ps = set(c["items"]), set(p["items"])
    return {"state": "diffed", "new": sorted(cs - ps), "cleared": sorted(ps - cs),
            "same": len(cs & ps), "total": c["total"], "truncated": False, "omitted": None}
