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


# locate() 的 reason 取值。用固定字符串而不是异常：调用方要把它写进事件的
# error 字段，而 error 是给人看的——「no_match」比一句 traceback 有用。
# 这几个值合起来回答「为什么没落到设备」，也就是 K-9 之前一直答不出的那件事。
REASON_OK = "ok"
REASON_NO_RUN_ID = "no_run_id"
REASON_NO_ROWS = "no_rows"              # 台账没声明行级定位（这类判据只管到表/列）
REASON_BAD_CONTRACT = "bad_contract"     # 声明了，但 table 不是两段式 / pk 为空
REASON_NO_MATCH = "no_match"             # 声明了，表里查不到这些主键
REASON_NO_DEVICE_COL = "no_device_col"   # 行查到了，但行里没有设备列
# 行里有像设备号的值，但 `md_device` 里没有这台（K-10）。
# 和 `no_device_col` 必须分开：前者是「引用本身就是断的」，恰恰是 `ref_integrity`
# 这类判据红的原因；合成一个词就又把「缺陷」说成了「能力边界」。
REASON_DEVICE_NOT_MASTER = "device_not_in_master"
# 主数据读不出来，这一次**没验成**。不许退化成「按形状算数」——那就是回到 K-10。
REASON_MASTER_UNREADABLE = "device_master_unreadable"

# 单次回查的行数上限。依据：实测最大 `ids` 是 station_contract 的 362 条，
# 500 留约 1.4 倍余量；一次诊断只需要**一台**设备，取不回全部也不影响结论正确性。
# 失效条件：某判据单次红行数长期超过 500（比如把整表判红），要重估这个数。
_SAMPLE_LIMIT = 500

# 设备主数据。写死表名而不是从映射里查：设备主数据只有这一张，
# 依据是 `scripts/check_schema.py` 的 `REFS`（`biz_defect_record.equip_no → md_device.equip_no`）。
# 2026-12-11 又查了一遍 `pg_constraint`：这条引用在库里**没有外键**——全库只有 4 条 FK
# （gov.approval→gov.change_request、md_device→md_line、md_device→md_station、
# md_station→md_line），没有一条从 biz_* 指向 md_device。所以「设备号存在」在库这一层
# 无人保证，只能读侧问（见 `_known_devices`）。
# 失效条件：主数据改名/拆表时这里要跟着改，`_DEVICE_COLS` 也要重看一遍。
_DEVICE_MASTER_TABLE = "md_device"


def _sample_rows(conn, schema: str, table: str, ids: list[str]) -> list[dict]:
    """按主键取回原始行。取不回来就是空列表——不编、不猜。"""
    pk = _pk_of(conn, schema, table)
    if not pk:
        return []
    q = sql.SQL(
        "SELECT * FROM {tbl} WHERE {pk}::text = ANY(%s) ORDER BY {pk}::text LIMIT %s"
    ).format(tbl=sql.Identifier(schema, table), pk=sql.Identifier(pk))
    with conn.cursor() as cur:
        cur.execute(q, (ids, _SAMPLE_LIMIT))
        return [dict(r) for r in cur.fetchall()]


def _devices_in(rows: list[dict]) -> list[tuple[str, str]]:
    """按行序收集通过**形状**校验的设备号，去重保序。

    返回全部而不是第一个：第一行可能是脏值（`CX-999`），后面还有合法的那台。
    这里只管形状——「存不存在」是 `_known_devices` 的事。两件事分开，
    因为失败含义不同：形状不对说明这一列根本不是设备列；形状对但主数据没有，
    说明**引用是断的**，那本身就是判据在报的缺陷。
    """
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        for col in _DEVICE_COLS:
            val = str(row.get(col) or "").strip().upper()
            if val and _DEVICE_RE.match(val) and val not in seen:
                seen.add(val)
                out.append((col, val))
    return out


def _known_devices(conn, values: list[str]) -> set[str]:
    """这批设备号里，哪些在 `md_device` 真的存在。

    K-10 就是缺这一步：`ref_integrity` 红的是「缺陷记录的 equip_no 指向不存在的
    设备」，那些行里的设备号**按定义就不在 md_device**——只按形状取，诊断就会
    报出一台不存在的机器，然后拿着它去查一圈什么都没有。

    为什么读侧非做不可：那个判据红的时候，数据本身就是脏的，不能假设上游已保证。
    而且库这层确实没有保证——`fde_client` 全库只有 4 条 FK，没有一条从 `biz_*`
    指向 `md_device`（2026-12-11 查 `pg_constraint` 实测）。PostgreSQL 手册说
    「外键使孤儿行 impossible」，那条外键不存在，于是孤儿是合法可能态：只能由
    `ref_integrity` 检测、由这里校验。**真正的收口不是把读侧写得更聪明**，是给
    `biz_defect_record.equip_no` 补 `FOREIGN KEY ... NOT VALID`、清完存量再
    `VALIDATE CONSTRAINT`——DDL 变更，本批未做，记在 docs 缺陷盘点 §9.7。

    失效条件：① `equip_no` 改成小写存储时，`= ANY(%s)` 大小写敏感，这里会把真设备
    全判成「不在主数据」（表现为 4837 那类行由 ok 变红）；那时要么 SQL 侧改成
    `upper(equip_no) = ANY(...)`，要么去掉这里的 `upper()`，两边必须同口径；
    ② 主数据按产线拆表时这条查询只看得到其中一张，要改成按表收集。
    """
    if not values:
        return set()
    with conn.cursor() as cur:
        cur.execute(f"SELECT equip_no FROM {_DEVICE_MASTER_TABLE} WHERE equip_no = ANY(%s)",
                    (values,))
        rows = cur.fetchall()
    return {str(r[0] if not isinstance(r, dict) else r["equip_no"]).strip().upper() for r in rows}


def locate_candidates(
    details: dict[str, Any],
) -> tuple[list[tuple[str, str]], str, str]:
    """把台账里的定位信息归一成 [(两段式表名, 裸主键), ...]。

    返回 `(候选, 未声明的原因, 契约违约的原因)`——两个原因分开，是因为它们
    要分开记：「没声明」可能是表级判据的正常态，「违约」一定是缺陷。

    优先 `details.locate`（契约见 `docs/20261204_26_缺陷盘点` 第九节）。没有就退回
    历史的 `table` + `ids`——**退回时不剥前缀、不猜**：`ids` 里是 `alarm:3` 这种
    字符串，剥不剥得出主键是另一回事，猜错会去查一行不相干的数据，然后诊断出
    一台不存在的设备（这条正是 `_DEVICE_COLS` 注释里防的事）。
    """
    located = details.get("locate")
    if isinstance(located, list) and located:
        out: list[tuple[str, str]] = []
        bad: list[str] = []
        for r in located:
            if not isinstance(r, dict):
                bad.append("locate 元素不是对象")
                continue
            t = str(r.get("table") or "").strip()
            pk = r.get("pk")
            if not _TABLE_RE.match(t):
                bad.append(f"locate.table 不是两段式：{t!r}")
            elif pk is None or str(pk).strip() == "":
                bad.append("locate.pk 为空")
            else:
                out.append((t, str(pk).strip()))
        return out, "", ("；".join(bad[:2]) if bad else "")

    table = str(details.get("table") or "").strip()
    ids = details.get("ids") or []
    if not table:
        return [], "台账没有 table", ""
    if not _TABLE_RE.match(table):
        return [], "", f"table 不是两段式：{table!r}"
    return [(table, str(x).strip()) for x in ids if str(x).strip()], "", ""


def _pick_device(conn, groups: list[tuple[str, list[dict]]]) -> tuple[tuple[str, str] | None, str]:
    """从若干组行里挑一台**真的存在**的设备。`groups` 是 [(依据说明前缀, 行列表)]。

    三条不变量：
      1. 只按形状收候选的是 `_devices_in`，存不存在只由 `_known_devices` 判——两件事不合并；
      2. **先问主数据再选**，不是「先选一个再说」；
      3. 主数据读不出来就拒给（`device_master_unreadable`），绝不退回按形状算数。

    返回 `(hit, "")` 表示这组行里一台形状合法的都没有——交由调用方判别原因。
    """
    shaped: list[tuple[str, list[tuple[str, str]], int]] = []
    for label, rows in groups:
        pairs = _devices_in(rows)
        if pairs:
            shaped.append((label, pairs, len(rows)))
    if not shaped:
        return None, ""

    try:
        known = _known_devices(conn, sorted({v for _, pairs, _ in shaped for _, v in pairs}))
    except Exception as exc:
        return None, f"{REASON_MASTER_UNREADABLE}: {type(exc).__name__}: {exc}"

    # 顺序即优先级：调用方给的组序 + 组内行序，合法的优先命中。
    for label, pairs, _ in shaped:
        for col, val in pairs:
            if val in known:
                return (val, f"{label}（如 {col}={val}）"), REASON_OK
    label, pairs, _ = shaped[0]
    col, val = pairs[0]
    return None, (f"{REASON_DEVICE_NOT_MASTER}: {val}（来自 {label} 的 {col}）不在 "
                  f"{_DEVICE_MASTER_TABLE}——这行本身的引用就是断的")


def locate(conn, event: dict[str, Any]) -> tuple[tuple[str, str] | None, str]:
    """从事件对应的巡检台账里定位一台设备，并说明**为什么落不到**。

    返回 `((device_id, 依据说明) | None, reason)`。reason 是上面那组常量之一，
    调用方要把它原样写进事件的 error——`no_device` 从此不再是一个黑盒：
    「没声明行级定位」「声明了但格式不合规」「查不到这几行」「行里没设备列」
    「行里有设备号但主数据没这台」「主数据没读出来」是六件不同的事，
    处理方式也不同（第一个可能是正常态，后四个一定是缺陷）。

    两个来源，优先级明确：
      ① 判据自己声明的行级定位（`details.locate`，K-9）——回查这些表，拿原行；
      ② 写侧搬来的隔离行（`details.quarantine_samples`，K-12）——不再回查。
    ②存在的理由：`data_contract` 的 `ids` 是 `assert:X` / `quarantine:Y`，一个原因
    可能对应 N 行、没有单行身份；而隔离区在 `fde_sandbox`（本 conn 是 `fde_client`），
    主键又是 `(src_table, row_id)` 复合的，回查这条路根本走不通。所以由产出它的
    `check_schema --json` 把行搬过来。**搬过来的行仍是脏行**，设备号照样过
    `_known_devices`——否则就是换个门把 K-10 放回来。
    """
    run_id = (event.get("detail") or {}).get("run_id")
    if not run_id:
        return None, REASON_NO_RUN_ID

    with conn.cursor() as cur:
        cur.execute("SELECT details FROM gov_check_run WHERE run_id = %s", (run_id,))
        hit = cur.fetchone()
    details = (hit["details"] if isinstance(hit, dict) else (hit[0] if hit else None)) or {}

    cands, undeclared, broken = locate_candidates(details)

    # ① 判据声明的行
    if cands:
        by_table: dict[str, list[str]] = {}
        for t, pk in cands:
            by_table.setdefault(t, []).append(pk)
        groups: list[tuple[str, list[dict]]] = []
        for t in sorted(by_table):
            schema, _, name = t.partition(".")
            rows = _sample_rows(conn, schema, name, by_table[t])
            if rows:
                groups.append((f"{t} 的 {len(rows)} 行违规记录之一", rows))
        if groups:
            hit_dev, reason = _pick_device(conn, groups)
            return (hit_dev, reason) if (hit_dev or reason) else (None, REASON_NO_DEVICE_COL)
        return None, f"{REASON_NO_MATCH}: 查过 {len(by_table)} 张表都没命中"

    if broken:
        return None, f"{REASON_BAD_CONTRACT}: {broken}"

    # ② 写侧搬来的隔离行
    samples = details.get("quarantine_samples") or {}
    groups = []
    if isinstance(samples, dict):
        for reason_key in sorted(samples):
            for s in samples[reason_key] or []:
                if isinstance(s, dict) and isinstance(s.get("payload"), dict):
                    groups.append((f"隔离区 {s.get('src_table')}#{s.get('row_id')}"
                                   f"（{reason_key}）", [s["payload"]]))
    if groups:
        hit_dev, reason = _pick_device(conn, groups)
        return (hit_dev, reason) if (hit_dev or reason) else (None, REASON_NO_DEVICE_COL)

    return None, f"{REASON_NO_ROWS}: {undeclared or '台账没有定位信息，也没有隔离行样本'}"


def device_of(conn, event: dict[str, Any]) -> tuple[str, str] | None:
    """从事件对应的巡检台账里，取一台**真实涉及**该判据红灯的设备。

    返回 `(device_id, 依据说明)`；取不到返回 None（取不到就是取不到，不编）。

    依据说明会写进 prompt 与事件 detail，让"这台是哪来的"可追溯。
    要区分取不到的原因用 `locate()`。
    """
    hit, _ = locate(conn, event)
    return hit
