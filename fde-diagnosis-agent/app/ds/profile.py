"""列画像快照（baseline）：判据要有「过去的自己」，才看得见「变了」。

为什么需要这一层
----------------
现有判据全是**绝对判据**：参照系只有常量（`range` / `enum`）和「现在」（`future`）。
它们抓「离谱」很准，抓「变了」完全无能：
  - **源端停更**：`captured_at` 两年没动，绝对值上每一行都合法，`check_future` 只会说
    「不在未来」——绿得毫无破绽。
  - **新取值**：`check_coverage` 只问「声明过的取值出现过没有」。`judge` 从 `{OK}` 变成
    `{OK, NG}`，它报的是「更全了」，而不是「多了个 NG」。
  「变」需要一个过去的自己作参照，而管线从不留那个自己——本模块就是留那个自己的地方。

往哪存、为什么不塞 `gov_check_run.details`
-----------------------------------------
Deequ 的 metrics repository 是**独立仓储**（`FileSystemMetricsRepository` 挂 S3/HDFS），
异常检测从那里读历史；OpenLineage 的 `dataQualityMetrics` 也是挂在数据集上的独立 facet，
不是塞进断言结果里。塞进 `gov_check_run.details` 的代价很具体：一次检查一行、
一次画像 N 列，两者混进同一张表后「查某列最近 k 次」要解 JSON、建不了索引，
而这恰好是漂移判据每次都要做的查询。所以单独建 `public.gov_column_profile`。

存什么
------
每列：`n`（非空个数）/ `null_count` / `distinct_count` / `kind`；
数值列另存 `min` / `max` / `median`；时间列另存 `min` / `max`（ISO 字符串）；
**`distinct_values` 只在 `distinct_count <= ENUM_KEEP_MAX` 时存全集**。

`distinct_values` 是补「从 0 到 1」那条边界的关键。只存 `distinct_count` 的话，
`0 → 1` 与 `1 → 2` 在比值上都是「+1 或 +∞」，分不出「来了一个新值」与「又来一个」；
要判「`NG` 是新来的」，只能拿上一次的集合做差。

什么时候作废（断代）
--------------------
`schema_hash` 变（列增删、类型变）→ 该表历史断代，第一条新快照成为新基线。
不写这条等于埋雷：拿旧画像判新数据，会把「合法地加了一列」报成「分布漂移」，
而漂移判据一旦开始假红，人就会学会忽略它——那比没有更糟。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
from pgdsn import admin  # noqa: E402

import hashlib
import json
import os
import uuid
from datetime import date, datetime

from app.ds.value_domain import _is_blank, _median, _num

# 台账与画像走同一条治理连接：判据读客户库是只读账号，写治理表是另一条，两者不得共用。
DSN = os.getenv("FDE_CLIENT_GOV_DSN",
                admin(db="fde_client"))

# 枚举列存全集的取值数上限。
#
# 来源：TODO 待客户确认（甲方没有说哪些列算枚举，这条是工程取值）。
# 依据：① 客户真正的枚举列（judge / is_ok / defect_code / line）取值数是个位到几十，
#      50 覆盖得住；② 超过 50 的列（批次号、设备号、缺陷单号）存全集没有判读价值——
#      它们的「新值」是常态，天天报新值等于没报；③ 全量存会让快照体积随表行数线性涨，
#      而这份快照每次跑判据都要写一遍。
# 失效条件：出现一个真需要比对「新取值」的 50+ 取值列时，要么调高上限，要么改存
#      hashed sketch（KMV / HyperLogLog）——那时比较的是基数与近似差集，不再是全集。
ENUM_KEEP_MAX = 50

# 数据「多久没有新行」算源端停更。
#
# 来源：TODO 待客户确认（没给巡检频率，这条是工程取值）。
# 依据：① 客户产线是连续生产，缺陷记录按天产生，7 天没一条新数据基本等于停线或上报断了；
#      ② 比「小时级」宽，是因为客户有停机检修日；比「30 天」紧，是因为停更一个月
#      意味着所有基于新鲜度的结论都建立在陈数据上。
# 失效条件：低频表（月度校准、季度盘点）会被误报——这类表要在登记里写
#      `temporal_role` 为 planned / slow 走豁免，不许改大全局阈值来迁就它。
STALE_DAYS = 7

# 行数比上一份掉多少算异常。
#
# 来源：与本仓库 `delete_sync` 的骤降护栏同源（那里一次真实骤降会把「整轮拒绝」
#      降级成「真删一批」），阈值取 0.8 与那边一致，避免两处口径打架。
# 依据：正常业务波动（周末、检修）远小于 80%；掉 80% 以上只有两种原因——源端删了，
#      或者同步链路把数据当删除处理了。两种都必须先看再跑。
# 失效条件：客户做历史数据归档（合法地删旧数据）时这条会红，需要人工确认一次。
ROW_COUNT_DROP_RED = 0.8
ROW_COUNT_DROP_YELLOW = 0.5

# 空值率上升多少个百分点算异常。
#
# 来源：TODO 待客户确认（没有甲方给的空值基线）。
# 依据：10 个点是「一列里多了十分之一的空」，肉眼可见，又不至于把「今天多停两个工位」
#      报成问题；客户每列必填率约 95%+，10 点以内的波动属于停机造成的正常缺失。
# 失效条件：本来就会周期性大批为空的列（检修期间的计划字段）会误报。
NULL_RATIO_RISE_MAX = 0.10

# 中位数相对变化多少算位移。
#
# 来源：工程取值，无甲方依据。
# 依据：50% 是「量纲或口径可能变了」的量级——百分制改小数是 100 倍、mm 改 cm 是 10 倍，
#      都远超 50%；而正常工艺波动很少让中位数翻倍。
# 失效条件：天然宽幅列（缺陷位置坐标、单次耗时）会误报，这类列要单独放宽或在登记里豁免。
MEDIAN_SHIFT_MAX = 0.50

DDL = """
create table if not exists public.gov_column_profile (
  profile_id      bigserial primary key,
  run_key         text        not null,
  run_at          timestamptz not null default now(),
  dataset         text        not null,
  source          text        not null,
  schema_hash     text        not null,
  table_rows      integer     not null,
  column_name     text        not null,
  kind            text        not null,
  n               bigint      not null,
  null_count      bigint      not null,
  distinct_count  bigint      not null,
  min_v           text,
  max_v           text,
  median_v        double precision,
  distinct_values jsonb
)
"""
INDEX_DDL = ("create index if not exists ix_column_profile_recent"
             " on public.gov_column_profile (dataset, run_at desc)")


def _key(v) -> str:
    """把一个值压成可比较的文本。时间用 ISO，布尔用小写，其余 strip。

    为什么不直接 `str()`：`datetime` 的 `str()` 与 `isoformat()` 在「带不带微秒」上
    不一致，同一个值在两次快照里会得到两种写法，集合差集就会天天报「新值」。
    """
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return str(v).strip()


def _kind_of(values: list, temporal: bool = False) -> str:
    """判定这一列是时间、数值还是文本。空列一律沿用登记的说法（没有依据就不猜）。

    `temporal` 是登记给的说法：CSV 那条路上时间列拿到的是**字符串**，
    光看值分不出 `2026-12-01` 和普通文本，所以调用方把「登记里 format 带日期指令」
    这一事实传进来。库路径拿到的是 datetime/date，本身就能认。
    """
    if not values:
        return "time" if temporal else "text"
    if all(isinstance(v, (datetime, date)) and not isinstance(v, bool) for v in values):
        return "time"
    if all(_num(v) is not None for v in values):
        return "num"
    return "time" if temporal else "text"


def is_temporal_domain(dom: dict | None) -> bool:
    """登记是不是在说「这一列是时间」。只看 format 里有没有日期/时刻指令。"""
    fmt = (dom or {}).get("format") or ""
    return any(t in fmt for t in ("%Y", "%m", "%d", "%H", "%M", "%S"))


def snapshot(rows: list, columns=None, time_cols=None) -> dict:
    """从一批行算一份画像。

    返回 `{"_rows": int, "columns": {col: {...}}}`。`columns` 不传时取第一行的键，
    传了就按传的来——登记里声明过、样本里没有的列要留空画像，
    否则「这一列今天全空了」和「这一列不存在」在快照里长得一样。
    `time_cols` 是登记认定为时间列的那批（CSV 路上只有字符串，必须靠登记）。
    """
    cols = list(columns) if columns is not None else (list(rows[0]) if rows else [])
    time_cols = set(time_cols or ())
    out = {"_rows": len(rows), "columns": {}}
    for col in cols:
        vals = [r.get(col) for r in rows]
        filled = [v for v in vals if not _is_blank(v)]
        keys = [_key(v) for v in filled]
        kind = _kind_of(filled, temporal=col in time_cols)
        meta = {
            "kind": kind,
            "n": len(filled),
            "null_count": len(vals) - len(filled),
            "distinct_count": len(set(keys)),
            "min": None,
            "max": None,
            "median": None,
            "distinct_values": None,
        }
        if kind == "num":
            nums = [n for n in (_num(v) for v in filled) if n is not None]
            if nums:
                meta["min"] = repr(min(nums))
                meta["max"] = repr(max(nums))
                meta["median"] = float(_median(nums))
        elif kind == "time":
            stamps = sorted(keys)
            if stamps:
                meta["min"], meta["max"] = stamps[0], stamps[-1]
        if 0 < meta["distinct_count"] <= ENUM_KEEP_MAX:
            meta["distinct_values"] = sorted(set(keys))
        out["columns"][col] = meta
    return out


def schema_hash(snap: dict) -> str:
    """列集合 + 每列的种类。种类进哈希，是因为「同一列从文本变成数值」也等于换了数据。"""
    parts = [f"{c}:{m['kind']}" for c, m in sorted(snap.get("columns", {}).items())]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _finding(col, check, severity, message, samples=None) -> dict:
    return {"column": col, "check": check, "severity": severity,
            "message": message, "samples": samples or []}


def _ratio(cur: int, prev: int) -> float | None:
    """变化率。上一份是 0 时返回 None——「从 0 变 3」不是 300%，是无穷，不能当数值比。"""
    if not prev:
        return None
    return (cur - prev) / float(prev)


def check_drift(col: str, cur: dict, prev: dict | None, *,
                cur_rows: int | None = None, prev_rows: int | None = None,
                is_first: bool = False, skip_reason: str = "no_baseline"):
    """这一列和上一份比，变没变。

    没有上一份时**不判 pass**，而是记一条 skipped：第一次跑就报绿，等于用「没比过」
    冒充「比过且没问题」。空转由 `analyze` 统一报黄（AGENTS.md 第十六节第 1 条）。

    `is_first` 只控制「表级行数」这一项由谁报——每列都报一遍同样的行数问题，
    人就会在重复里看不见它。列级的三项（空值率 / 新取值 / 中位数）每列都判。
    """
    from app.ds.value_domain import RED, YELLOW, Findings

    if prev is None:
        return Findings(checked=0, skipped={skip_reason: 1}, unit="项")

    out = Findings(unit="项")
    checked = 0

    if is_first and cur_rows is not None and prev_rows is not None:
        checked += 1
        r = _ratio(cur_rows, prev_rows)
        if r is not None and r <= -ROW_COUNT_DROP_RED:
            out.append(_finding(col, "drift", RED,
                                f"行数掉 {abs(r):.0%}：上一份 {prev_rows} 行 → {cur_rows} 行"))
        elif r is not None and r <= -ROW_COUNT_DROP_YELLOW:
            out.append(_finding(col, "drift", YELLOW,
                                f"行数掉 {abs(r):.0%}：上一份 {prev_rows} 行 → {cur_rows} 行"))
        elif r is not None and r >= 1.0:
            out.append(_finding(col, "drift", YELLOW,
                                f"行数涨 {r:.0%}：上一份 {prev_rows} 行 → {cur_rows} 行"
                                f"（补历史 / 重复灌数都会这样）"))

    total = cur["n"] + cur["null_count"]
    prev_total = prev["n"] + prev["null_count"]
    if total and prev_total:
        checked += 1
        cur_ratio = cur["null_count"] / total
        prev_ratio = prev["null_count"] / prev_total
        if cur_ratio - prev_ratio >= NULL_RATIO_RISE_MAX:
            out.append(_finding(col, "drift", YELLOW,
                                f"空值率 {prev_ratio:.1%} → {cur_ratio:.1%}"
                                f"（+{(cur_ratio - prev_ratio) * 100:.0f} 个百分点）"))

    cur_vals, prev_vals = cur.get("distinct_values"), prev.get("distinct_values")
    if cur_vals is not None and prev_vals is not None:
        checked += 1
        new = sorted(set(cur_vals) - set(prev_vals))
        if new:
            out.append(_finding(col, "drift", YELLOW,
                                f"出现上一份没有的取值 {len(new)} 个（上一份 {len(prev_vals)} 种）",
                                new[:5]))

    if cur.get("median") is not None and prev.get("median") is not None:
        checked += 1
        base = prev["median"]
        if base:
            shift = (cur["median"] - base) / abs(base)
            if abs(shift) >= MEDIAN_SHIFT_MAX:
                out.append(_finding(col, "drift", YELLOW,
                                    f"中位数 {base:g} → {cur['median']:g}（{shift:+.0%}）"))

    out.checked = checked
    return out


def _age_days(latest: datetime, now: datetime) -> float:
    """两个时刻差多少天。一个带时区一个不带时，按对方的时区解释裸的那个。"""
    if latest.tzinfo and not now.tzinfo:
        now = now.replace(tzinfo=latest.tzinfo)
    if now.tzinfo and not latest.tzinfo:
        latest = latest.replace(tzinfo=now.tzinfo)
    return (now - latest).total_seconds() / 86400.0


def check_stale(col: str, cur: dict, dom: dict, now=None, days: float | None = None):
    """这一列的最新值距今多少天。判「源端停更」，不需要历史——这也是它先落地的原因。

    **只判登记为 `temporal_role="event"` 的列**，其余一律不适用。这一条是被真数据打出来的：
    第一版对「所有时间列」都开口，于是 `md_device.install_dt`（设备安装日期）被判
    「最新一条 3 年前——源端可能停更」。安装日期是**静态属性**，本来就不会随时间前进；
    对它判停更，等于每天报一次假红，而假红的代价是人学会忽略这条判据。

    区分「事件时间」（只增不减的流）与「属性时间」（一次性事实）需要登记来说，
    代码猜不出来——列名像时间不代表它在流动。登记没写，就宁可不判。
    """
    from app.ds.value_domain import RED, Findings

    if cur.get("kind") != "time":
        return Findings()
    if dom.get("temporal_role") != "event":
        return Findings()
    latest = cur.get("max")
    if not latest:
        return Findings(checked=0, skipped={"empty": 1}, unit="列")
    try:
        latest_dt = datetime.fromisoformat(latest)
    except ValueError:
        return Findings(checked=0, skipped={"unparsable": 1}, unit="列")

    now = now or datetime.now()
    age = _age_days(latest_dt, now)
    limit = STALE_DAYS if days is None else days
    out = Findings(checked=1, unit="列")
    if age > limit:
        out.append(_finding(col, "stale", RED,
                            f"最新一条 {latest}，距今 {age:.0f} 天"
                            f"（阈值 {limit:g} 天）——源端可能停更"))
    return out


def ensure_table(dsn: str = DSN) -> None:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute(INDEX_DDL)


def save(snap: dict, dataset: str, source: str, *, dsn: str = DSN,
         run_at: datetime | None = None) -> str:
    """把一份画像写成 N 行（一列一行），返回 run_key。写不进去要抛，由调用方说出来。"""
    import psycopg

    ensure_table(dsn)
    run_key = uuid.uuid4().hex
    sh = schema_hash(snap)
    payload = []
    for col, m in snap["columns"].items():
        payload.append((
            run_key, dataset, source, sh, snap["_rows"], col, m["kind"],
            m["n"], m["null_count"], m["distinct_count"], m["min"], m["max"],
            m["median"],
            json.dumps(m["distinct_values"], ensure_ascii=False)
            if m["distinct_values"] is not None else None,
        ))
    cols = ("run_key, dataset, source, schema_hash, table_rows, column_name, kind,"
            " n, null_count, distinct_count, min_v, max_v, median_v, distinct_values")
    ph = "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)"
    if run_at is not None:
        # 显式时间只给测试与补录用：判据要能在「指定时刻」复现断代，不能靠现在几点
        cols = cols.replace("run_key,", "run_key, run_at,", 1)
        ph = "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)"
        payload = [(r[0], run_at) + r[1:] for r in payload]
    sql = f"insert into public.gov_column_profile ({cols}) values {ph}"
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.executemany(sql, payload)
    return run_key


def load_latest(dataset: str, *, dsn: str = DSN) -> dict | None:
    """取该数据集**上一份**画像。返回 `{"run_key","run_at","source","schema_hash","_rows","columns"}`。

    没有任何历史时返回 None——调用方要把它当「没有基线」报出来，不能当「没问题」。
    """
    import psycopg
    from psycopg.rows import dict_row

    ensure_table(dsn)
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(
            "select run_key from public.gov_column_profile"
            " where dataset=%s group by run_key order by max(run_at) desc limit 1",
            (dataset,))
        head = cur.fetchone()
        if not head:
            return None
        cur.execute("select * from public.gov_column_profile where run_key=%s",
                    (head["run_key"],))
        rows = cur.fetchall()
    if not rows:
        return None
    out = {"run_key": head["run_key"], "run_at": rows[0]["run_at"],
           "source": rows[0]["source"], "schema_hash": rows[0]["schema_hash"],
           "_rows": rows[0]["table_rows"], "columns": {}}
    for r in rows:
        out["columns"][r["column_name"]] = {
            "kind": r["kind"], "n": r["n"], "null_count": r["null_count"],
            "distinct_count": r["distinct_count"], "min": r["min_v"], "max": r["max_v"],
            "median": r["median_v"], "distinct_values": r["distinct_values"],
        }
    return out


def usable(no_profile: bool = False, has_source: bool = False) -> bool:
    """这一次要不要用画像——**读和写同一个答案**。

    - `no_profile`（CLI 的 `--no-profile`）：调用方明说不要。**必须读和写一起关**：
      只关写的时候屏幕上还印着「基线 上一次画像 …」，而旗子写着 `no-profile`，
      读的人会以为它没看历史——一个开关只关一半，比没有这个开关更糟。
    - `has_source`（CLI 的 `--source`）：探头文件与库是两份语料，比出来的「变化」必然是假的
      （11-25 那次 `b_consistent` 假红就是这么来的）。
    - 其余默认开。

    失效条件：将来若出现「读历史但不落库」的合法用法，这个二值函数就不够用了，
    得换成显式的 `read/write` 两个开关——那时不要再往里加第三个布尔参数。
    """
    return not (no_profile or has_source)
