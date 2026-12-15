# -*- coding: utf-8 -*-
"""数据同步四闸：删除传导 / 增量水位 / 跨源矩阵 / 两源对账。

D3 域的四个入口收成一个，四节各带 `--only` 单独跑：

    python -X utf8 scripts/check_sync.py                    # 四节全跑（矩阵 → 删除 → 增量 → 对账）
    python -X utf8 scripts/check_sync.py --only ds_delete   # 只跑一节
    python -X utf8 scripts/check_sync.py --only ds_delete --json=out.json

退出码（聚合）：0 全过 / 1 有节判定失败 / 2 有节没测成（库连不上、源不可用）。
「没测成」不许读成 0：连不上库时四节什么都不成立，报 2 比报绿诚实。

四节的分工（细节在各节注释与旧脚本 docstring 里，判据一字未改）：
- `ds_delete`      上游删了一条，本地怎么知道，且不误删。十二步，含骤降整轮拒绝与保护集。
- `ds_incremental` 增量水位：复合水位、幂等、未来时间不许定义水位、overlap 补边界、时间轴三字段。
- `ds_matrix`      同一份数据走 pg / csv / http / client 四种形态，B 类业务规则必须完全一致。
- `ds_parity`      两源逐字段比：两源都能声明的 8 列硬比，单源能声明的聚合列显式跳过。

薄壳：`check_ds_*.py` 仍是可用入口（`__shell__ = True`），满足满一个发布周期再删那条规则。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import csv
import hashlib
import json
import math
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psycopg
from psycopg.rows import dict_row, tuple_row

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "scripts"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import check_data_contract as cdc  # noqa: E402
from app.ds import get_row_source, get_source, set_source  # noqa: E402
from app.ds.delete_sync import ABSENT_CONFIRM, MIN_SNAPSHOT_RATIO, plan_deletes  # noqa: E402
from app.ds.incremental import plan  # noqa: E402
from app.ds.mapping import Mapping  # noqa: E402
from app.ds.status_policy import closed_states, policy_summary  # noqa: E402
from app.ds.time_axis import TIME_AXIS, axis_issues  # noqa: E402
from app.ds.pg import CONNECT_TIMEOUT, DSN as PG_DSN, PgSource  # noqa: E402
from app.ds.runlog import CLIENT_DSN as MES_DSN  # noqa: E402
from app.tools.inspect import inspect_device  # noqa: E402

# ============================================================================
#  节 ds_delete：删除/更新同步（原 scripts/check_ds_delete.py，判据逐字搬移）
# ============================================================================
# 删除/更新同步：上游删了一条，本地怎么知道，且不误删。
#
# 六个必须回答的问题：
# 1. 没删除信号时怎么判      -> 连续缺席达阈值才判删；第一次只记账
# 2. 分页没取全怎么办        -> 快照骤降（< 50%）整轮拒绝，一条都不删
# 3. 判错了怎么改回来        -> 重新出现即 revive，软删标记与缺席计数归零
# 4. 有没有不能删的          -> 有未闭环引用的设备 protect，转人工
# 5. 明确删除事件怎么走    -> 不信缺席次数，立刻软删
# 6. 删了什么、为什么         -> 每次判定写 stg_delete_log，可被追问
#
# 用法：python scripts/check_ds_delete.py

DEL_DSN = admin(db="fde_sandbox")
SQL = ROOT / "data" / "sandbox" / "delete_sync.sql"

# 「未闭环」的口径必须和 mock_qms/reset.py 逐字一致：那边用它算「谁还占着幂等键」，
# 这里用它算「谁不能被删」。同一件事不能有两套定义，否则一处宽一处严，
# 会出现「建单能建、设备却被删掉」这种自相矛盾的现场。
# 2026-11-26 起这层「一致」不再靠人抄：两边都从 data/mapping/status_policy.json 取。
OPEN_STATUS_EXCLUDE = tuple(closed_states())

# 夹具工单：造出「一台有未闭环工单、一台只有已闭环工单」两种样本。
# 保护集本身不再由常量决定，而是从 work_orders 反查——
# 这两条只是把客户库里会有的行提前造出来，取数走和真实环境同一条 SQL。
ORDER_FIXTURES = [
    {"order_id": "WO-PROBE-103-OPEN", "device_id": "CX-103", "status": "待处理"},
    {"order_id": "WO-PROBE-102-CLOSED", "device_id": "CX-102", "status": "已完成"},
]

DEL_BASE = [
    {"device_id": "CX-101", "line": "1号线"},
    {"device_id": "CX-102", "line": "1号线"},
    {"device_id": "CX-103", "line": "2号线"},
    {"device_id": "CX-104", "line": "2号线"},
    {"device_id": "CX-105", "line": "3号线"},
]


def ensure_schema(conn):
    conn.execute(SQL.read_text(encoding="utf-8"))
    conn.commit()


def ensure_order_fixtures(conn):
    """造两条工单：一条未闭环（该保护）、一条已闭环（不该保护）。

    两条都要有，否则「反查口径」只测了一半：只造未闭环的，你永远不知道
    代码有没有把已闭环的也算进去——那样保护会无限扩大，最后什么都不敢删。
    """
    conn.execute("DELETE FROM work_orders WHERE order_id LIKE 'WO-PROBE-%'")
    for f in ORDER_FIXTURES:
        conn.execute(
            "INSERT INTO work_orders (order_id, device_id, root_cause, root_cause_code, "
            "severity, actions, evidence_refs, idempotency_key, status, assignee_group) "
            "VALUES (%s, %s, '夹具：验证保护集反查', 'PROBE', 'medium', '无', '[]', %s, %s, '夹具组')",
            (f["order_id"], f["device_id"], f"probe-{f['order_id']}", f["status"]),
        )
    conn.commit()


def open_order_devices(conn):
    """保护集的真实来源：从 work_orders 反查「有未闭环工单的设备」。

    接客户库时只换 DSN，代码不用动——这就是把 `PROTECTED = {"CX-103"}`
    这种常量替掉的意义。常量只对某一个沙箱有效，换台机器就是错的。
    """
    rows = conn.execute(
        "SELECT DISTINCT device_id FROM work_orders WHERE NOT (status = ANY(%s))",
        (list(OPEN_STATUS_EXCLUDE),),
    ).fetchall()
    return {r["device_id"] for r in rows}


def del_reset(conn):
    conn.execute("TRUNCATE stg_devices")
    conn.execute("TRUNCATE stg_device_state")
    conn.execute("TRUNCATE stg_delete_log RESTART IDENTITY")
    conn.commit()


# 参与内容指纹的业务列。改这里 = 改「什么算内容变了」的定义（契约第八节）。
# 写全而不是只写 device_id|line：station、camera_model 这些改了同样影响下游判断，
# 漏掉它们的结果是「型号换了我们还在用旧的答」。表里将来加业务列而这里没跟，
# hash_columns_check() 会当场报出来。
CONTENT_COLS = (
    "device_id", "line", "station", "camera_model", "lens_model",
    "light_model", "install_date", "maintenance_cycle_days",
)
# 天然会变的系统/审计列，不进指纹：进了会让每轮都判成「内容变了」，退化成全量重灌
HASH_EXCLUDE = {"_src", "_loaded_at", "_ingested_at", "created_at", "updated_at"}


def del_table_columns(conn, table="stg_devices"):
    """表里现有列名（按定义顺序）。

    schema 取 `current_schema()`（= search_path 里的第一个），不写死 `'public'`：
    写死之后，同一节被指到别的 schema 上跑（测试夹具就是这么跑的）就查不到任何列，
    `hash_columns_check` 拿到空清单会报「表内业务列 0 个、未纳入 0 个」——
    **指纹漏列的判据当场变成装饰，而且没有任何症状**。默认 search_path 下
    `current_schema()` 就是 `public`，行为不变。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "ORDER BY ordinal_position", (table,))
        return [r[0] for r in cur.fetchall()]


def hash_columns_check(cols):
    """表里的业务列有没有漏进指纹。

    这是本项目最隐蔽的一类失效：漏一列不报错、不变红，只是那一列永远不改。
    所以不靠人记——每次跑都拿表结构和 CONTENT_COLS 对一遍，漏了就写进 JSON
    由巡检判红。查列与判漏刻意拆成两个函数：判断逻辑要能在不连库的情况下测。
    """
    business = [c for c in cols if c not in HASH_EXCLUDE]
    return {
        "cols": list(CONTENT_COLS),
        "business": business,
        "missing": [c for c in business if c not in CONTENT_COLS],
        "excluded": [c for c in cols if c in HASH_EXCLUDE],
    }


def resync_cols(row):
    """这一条要回灌哪些列：只有快照真的给了的列才算。

    把「快照没给」当成「值为空」会一次清掉本地数据——这是数据接入里最经典的
    误删来源，比漏更新危险得多。所以这里按 key 是否存在判断，不看值。
    """
    return [k for k in CONTENT_COLS if k in row and k != "device_id"]


def policy():
    """本脚本实际在用的判定参数。

    写进 JSON 而不是在 `guards` 里抄成散文：报告里的「阈值 2」必须是代码真在用的
    那个 2。抄一份出去，改常量的时候没人会记得改那行字，读报告的人就会按旧口径判断。
    """
    return {
        "absent_confirm": ABSENT_CONFIRM,
        "min_snapshot_ratio": MIN_SNAPSHOT_RATIO,
        "open_status_exclude": list(OPEN_STATUS_EXCLUDE),
        # 口径来自哪、是哪一版：报告里能读到版本，才能回答「这份绿按哪版口径判的」。
        "status_policy": policy_summary(),
    }


def row_hash(row):
    """内容指纹：由我方对「会影响下游判断的列」算，不依赖上游给 hash。

    为什么自己算：让上游给指纹，等于把「什么算变了」的定义交出去；客户换一个源，
    口径就跟着换。自己算的好处是同一套判定在任何源上都成立，代价是列清单要人维护：
    新增一列语义字段却忘了纳进来，就会**内容变了却判没变**（静默不更新）。
    这条代价不交给记忆保管——见 `hash_columns_check()`，每次跑都对一遍表结构。
    """
    parts = [str(row.get(k) if row.get(k) is not None else "") for k in CONTENT_COLS]
    return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()


def load_snapshot(conn, rows):
    """客户这次全量给过来的数据。

    刻意用「已存在就跳过」而不是 TRUNCATE 重写：软删的前提是行还在本地，
    每次快照都清空重写的话，被删的设备连行都没了，软删就变成硬删。
    真实场景同样如此——上游只是不再给这一条，本地那份副本不该被抹掉。

    返回本轮实际插入的新行数：这就是「新增」方向。决策层不会为新增产生任何
    决策（那是增量路径的活），但装载本身已经把新行插进来了——**做了就记下来**，
    否则三个方向里只有「更新」和「删除」有痕迹，「新增」是隐形的。
    """
    added = 0
    sql = """INSERT INTO stg_devices (device_id, line, _src)
             SELECT %s, %s, 'delete_probe'
             WHERE NOT EXISTS (SELECT 1 FROM stg_devices WHERE device_id = %s)"""
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(sql, [r["device_id"], r["line"], r["device_id"]])
            added += cur.rowcount or 0
            h = row_hash(r)
            # 首次见到这个 id 就把指纹记成基线；历史行没记过的补上（补基线那轮不判改）
            cur.execute(
                "INSERT INTO stg_device_state (device_id, content_hash) VALUES (%s, %s) "
                "ON CONFLICT (device_id) DO NOTHING", (r["device_id"], h))
            cur.execute(
                "UPDATE stg_device_state SET content_hash = %s "
                "WHERE device_id = %s AND content_hash IS NULL", (h, r["device_id"]))
    conn.commit()
    return added


def get_states(conn):
    rows = conn.execute(
        "SELECT device_id, absent_count, deleted_at IS NOT NULL AS deleted, protected, "
        "content_hash FROM stg_device_state"
    ).fetchall()
    return {r["device_id"]: {"absent_count": r["absent_count"], "deleted": r["deleted"],
                             "protected": r["protected"], "content_hash": r["content_hash"]}
            for r in rows}


def protected_ids(conn):
    """同步 `protected` 列，并返回此刻的保护集。

    这列是**状态**，不是历史：历史在 `stg_delete_log` 里（每次 protect 都留痕）。
    所以每次跑都把它对齐成「此刻有未闭环工单」的真相，工单闭环后自动变回 false。

    反过来说：如果把「表里标记过」并进保护集，保护就只增不减——一台设备被
    保护过一次就永远删不掉，跑久了所有设备都被保护过，删除功能等于没有。
    这比「保护突然消失」更隐蔽：后者会有人问，前者没有任何症状。
    """
    open_ids = open_order_devices(conn)
    ids = list(open_ids)
    conn.execute(
        "UPDATE stg_device_state SET protected = (device_id = ANY(%s)), updated_at = now() "
        "WHERE protected <> (device_id = ANY(%s))",
        (ids, ids),
    )
    conn.commit()
    return open_ids


def local_ids(conn):
    return {r["device_id"] for r in conn.execute("SELECT device_id FROM stg_devices").fetchall()}


def apply(conn, result, snapshot=None):
    """把决策写进状态表与审计表。动作不同，改的列不同——这里最容易写错。

    snapshot 只给 `resync` 用：内容变更要真的把本地行覆盖成上游这一版，
    否则「重灌」只是账面上记了一笔，本地数据还是旧的——那就成了另一种假的绿。
    """
    rows_by_id = {r["device_id"]: r for r in (snapshot or [])}
    for d in result["decisions"]:
        did, a, n = d["id"], d["action"], d["absent_count"]
        conn.execute("INSERT INTO stg_device_state (device_id) VALUES (%s) "
                     "ON CONFLICT (device_id) DO NOTHING", (did,))
        if a == "soft_delete":
            conn.execute("UPDATE stg_device_state SET absent_count = %s, deleted_at = now(), "
                         "deleted_reason = %s, updated_at = now() WHERE device_id = %s",
                         (n, d["reason"], did))
        elif a == "revive":
            # 刻意不清 protected：保护的理由是「有未写完的工单」，设备重新出现并不
            # 说明工单闭环了。自动解开会让保护名存实亡。
            conn.execute("UPDATE stg_device_state SET absent_count = 0, deleted_at = NULL, "
                         "deleted_reason = NULL, content_hash = COALESCE(%s, content_hash), "
                         "updated_at = now() WHERE device_id = %s", (d.get("content_hash"), did))
        elif a == "resync":
            row = rows_by_id.get(did) or {}
            conn.execute("UPDATE stg_device_state SET absent_count = 0, content_hash = %s, "
                         "updated_at = now() WHERE device_id = %s",
                         (d.get("content_hash"), did))
            if row:
                # 只回灌快照真的给了的列（见 resync_cols 的说明）
                cols = resync_cols(row)
                if cols:
                    sets = ", ".join(f"{c} = %s" for c in cols)
                    conn.execute(f"UPDATE stg_devices SET {sets} WHERE device_id = %s",
                                 [row[c] for c in cols] + [did])
        elif a == "mark_absent":
            conn.execute("UPDATE stg_device_state SET absent_count = %s, updated_at = now() "
                         "WHERE device_id = %s", (n, did))
        elif a == "protect":
            # 把判定落到表里：否则「受保护」只活在脚本常量里，查库永远是空
            conn.execute("UPDATE stg_device_state SET absent_count = %s, protected = true, "
                         "updated_at = now() WHERE device_id = %s", (n, did))
        # noop：什么都不改
        conn.execute("INSERT INTO stg_delete_log (device_id, action, reason, absent_count) "
                     "VALUES (%s, %s, %s, %s)", (did, a, d["reason"], n))
    conn.commit()


def live_count(conn):
    """还活着的台数：落地表里在、且状态表没标软删。"""
    return conn.execute(
        """SELECT count(*) AS n FROM stg_devices d
           LEFT JOIN stg_device_state s ON s.device_id = d.device_id
           WHERE s.deleted_at IS NULL"""
    ).fetchone()["n"]


def run_step(conn, label, snapshot, events=None, min_ratio=None):
    added = load_snapshot(conn, snapshot)
    hashes = {r["device_id"]: row_hash(r) for r in snapshot}
    kwargs = {} if min_ratio is None else {"min_ratio": min_ratio}
    # 先同步保护标记，再读状态：否则 states 里带的是上一步的旧标记
    protected = protected_ids(conn)
    result = plan_deletes(local_ids(conn), {r["device_id"] for r in snapshot},
                          states=get_states(conn), protected=protected,
                          events=events, snapshot_hashes=hashes, **kwargs)
    apply(conn, result, snapshot=snapshot)
    # 新增是「装载顺手做的」，决策层不会为它产生决策——所以只能由装载层报数
    result["added"] = added
    acts = {}
    for d in result["decisions"]:
        acts[d["action"]] = acts.get(d["action"], 0) + 1
    # 每步的活跃台数要当场算：只在最后算一次会让整张表都显示同一个数
    return label, result, acts, live_count(conn)


def step_problems(log, audit_rows, hash_missing, protected_source, base_n):
    """十二步各自在证明什么，逐条判；返回问题清单（空 = 全过）。

    为什么要有这一层（2026-12-01 补）：这份脚本原来把每步的动作打印出来，
    然后 `"status": "ok"` 写死、退出码恒 0。而 `scripts/data_health.py` 拿
    `status != "ok"` 当删除同步的闸门——那条分支从来没可能触发。于是「删除同步
    有没有误删」这件事，在体检报告里是一块装饰：它永远绿，且没有任何输入能让它红。

    判据刻意写成「这步在证明什么」，不写「这步的数字该是几」：
    期望值全部由别的步骤或夹具长度推出来（首次缺席不删、删了活跃台数才减一），
    加一台夹具不会假红。只有 [10]/[11]/[12] 自己造的条件用字面量，源在同一段代码里。
    纯函数、不连库，好被单测钉住——`tests/test_delete_gate_rules.py` 拿改坏的步骤喂它。
    """
    by = {lbl.split("]")[0] + "]": (res, acts or {}, live) for lbl, res, acts, live in log}
    need = ["[1]", "[2]", "[3]", "[4]", "[5]", "[6a]", "[6b]", "[6c]", "[6d]",
            "[7]", "[8]", "[9]", "[10]", "[11]", "[12]"]
    gone = [t for t in need if t not in by]
    if gone:
        # 步骤被删 = 它要证明的那件事没人验了，比「数字不对」更该红
        return [f"步骤缺了 {'/'.join(gone)}：这几步在证明什么，没跑就等于没验"]

    def act(tag, name):
        return by[tag][1].get(name, 0)

    out = []
    if act("[1]", "soft_delete"):
        out.append("[1] 首轮全量就删了设备（全量快照里没有「缺席」这回事）")
    if by["[1]"][0].get("added") != base_n:
        out.append(f"[1] 首轮装进 {by['[1]'][0].get('added')} 台，夹具是 {base_n} 台")
    if act("[2]", "soft_delete") or by["[2]"][2] != by["[1]"][2]:
        out.append("首次缺席就删了、或台数变了（一次分页超时就会误删整批：阈值没生效）")
    if act("[3]", "soft_delete") != 1 or by["[3]"][2] != by["[2]"][2] - 1:
        out.append(f"第二次缺席该删一条且台数减一，实际删 {act('[3]', 'soft_delete')}、"
                   f"台数 {by['[2]'][2]}→{by['[3]'][2]}")
    if not act("[4]", "revive") or by["[4]"][2] != by["[1]"][2]:
        out.append("回补没复活（判错了就改不回来）")
    if act("[5]", "soft_delete") != 1 or by["[5]"][2] != by["[4]"][2] - 1:
        out.append("明确删除事件没有立刻软删（还在等第二次缺席）")
    for tag in ("[6a]", "[6b]", "[6c]"):
        if act(tag, "soft_delete"):
            out.append(f"{tag} 有未闭环工单的设备被删了（悬空引用，该转人工）")
    if not by["[7]"][0].get("aborted"):
        out.append("[7] 快照骤降没有整轮拒绝（上游返回空表时按规则跑就是全删）")
    if by["[7]"][1]:
        out.append(f"[7] 标了整轮拒绝却产生了决策 {by['[7]'][1]}")
    if by["[7]"][2] != by["[6d]"][2]:
        out.append(f"[7] 骤降轮活跃台数变了 {by['[6d]'][2]}→{by['[7]'][2]}（护栏没拦住）")
    if act("[8]", "soft_delete"):
        out.append("[8] 设备还在快照里，却按删除事件删了（信号冲突没判）")
    if act("[9]", "soft_delete") or not act("[9]", "protect"):
        out.append("[9] 删除事件越过了未闭环工单（保护没拿到优先级）")
    if act("[10]", "resync") != 1:
        out.append(f"[10] 内容变了该重灌一条，实际 resync {act('[10]', 'resync')}")
    if act("[11]", "resync"):
        out.append("[11] 指纹没变却重灌了（每轮全量回灌，等于没有增量）")
    if act("[12]", "soft_delete") or act("[12]", "resync"):
        out.append("[12] 只在快照里的新设备不该产生删除或重灌决策")
    if by["[12]"][0].get("added") != 1:
        out.append(f"[12] 新增 1 台该由装载插入，实际 added={by['[12]'][0].get('added')}")
    # 汇总必须由明细现算：审计条数就是每条决策的留痕数，差一条就是有判定没记账
    decided = sum(sum(a.values()) for _, _, a, _ in log)
    if audit_rows != decided:
        out.append(f"审计 {audit_rows} 条 ≠ 决策 {decided} 条（有判定没留痕）")
    if hash_missing:
        out.append(f"内容指纹没纳入 {'/'.join(hash_missing)}（这些列变了永远不重灌）")
    if "CX-103" not in protected_source:
        out.append("夹具 CX-103（有未闭环工单）没进保护集：保护集反查口径坏了")
    return out


def del_main(argv=None) -> int:
    json_out = ""
    min_ratio = None
    # 不在调用点写死 `DEL_DSN`：这一节会 TRUNCATE 三张表，测试必须能把它指到自己的
    # 临时 schema 上（`tests/test_ds_delete_section.py`）。不传就还是老行为。
    dsn = DEL_DSN
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        if arg.startswith("--dsn="):
            dsn = arg.split("=", 1)[1]
        if arg.startswith("--min-ratio="):
            # 探针开关：调低阈值再跑一次，[7] 会真的把设备删掉，
            # 用来证明那道护栏不是摆设（日常不要用）
            min_ratio = float(arg.split("=", 1)[1])

    log = []
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        ensure_schema(conn)
        ensure_order_fixtures(conn)
        del_reset(conn)

        log.append(run_step(conn, "[1] 首轮全量 5 台（无水可删）", DEL_BASE))
        log.append(run_step(conn, "[2] CX-105 第一次缺席（只记账，不删）",
                            [r for r in DEL_BASE if r["device_id"] != "CX-105"]))
        log.append(run_step(conn, "[3] CX-105 第二次缺席（判删）",
                            [r for r in DEL_BASE if r["device_id"] != "CX-105"]))
        log.append(run_step(conn, "[4] CX-105 回补（应复活）", DEL_BASE))
        log.append(run_step(conn, "[5] CX-104 下发删除事件（立刻软删，不等第二次）",
                            [r for r in DEL_BASE if r["device_id"] != "CX-104"],
                            events={"CX-104": "upstream_purge"}))

        # 后续快照同时排除 103（被保护）和 104（已因事件删掉），
        # 否则把它们放回来等于「上游又给了」，按规则该复活，看不出 noop 分支
        snap_no_103 = [r for r in DEL_BASE if r["device_id"] not in ("CX-103", "CX-104")]
        log.append(run_step(conn, "[6a] CX-103 缺席 1 次（被保护，转人工）", snap_no_103))
        log.append(run_step(conn, "[6b] CX-103 缺席 2 次（仍不删）", snap_no_103))
        log.append(run_step(conn, "[6c] CX-103 缺席 3 次（仍不删）", snap_no_103))

        # 给骤降轮准备一个「已缺席 1 次」的设备：把 CX-105 拿掉，同时让 CX-103 回到快照
        # （它没被软删，回来就该复活、缺席归零）。这样如果 [7] 的护栏失效，
        # CX-105 会在骤降轮凑够第 2 次缺席被软删，活跃台数从 4 掉到 3——探针看得见。
        snap_for_pending = [r for r in DEL_BASE if r["device_id"] in ("CX-101", "CX-102", "CX-103")]
        log.append(run_step(conn, "[6d] CX-105 缺席 1 次 + CX-103 回到快照（复活）",
                            snap_for_pending, min_ratio=min_ratio))

        log.append(run_step(conn, "[7] 快照骤降到 1 台（整轮拒绝，一条不删）", [DEL_BASE[0]],
                            min_ratio=min_ratio))

        # 最后两组是「信号冲突」：这两步以前会直接删，是 11-26 下午补的
        snap_no_104 = [r for r in DEL_BASE if r["device_id"] != "CX-104"]
        log.append(run_step(conn, "[8] CX-101 仍在快照，却又收到删除事件（矛盾，不删）",
                            snap_no_104, events={"CX-101": "upstream_purge"}))
        snap_no_103_104 = [r for r in DEL_BASE if r["device_id"] not in ("CX-103", "CX-104")]
        log.append(run_step(conn, "[9] CX-103 收到删除事件，但它有未闭环工单（转人工，不删）",
                            snap_no_103_104, events={"CX-103": "upstream_purge"}))

        # 三个方向对照。[10]-[12] 是这次补的，一次把「新增 / 更新 / 删除」摊开看：
        #   新增 = 快照里有、本地没有   -> 装载顺手 INSERT，决策层不产生决策
        #   更新 = 两边都有、指纹不同   -> resync（真的覆盖本地行）
        #   删除 = 本地有、快照里没有   -> 缺席计数 / 软删 / 保护
        base_changed = []
        for r in DEL_BASE:
            if r["device_id"] == "CX-104":
                continue
            row = dict(r)
            if row["device_id"] == "CX-101":
                row["line"] = "1号线B"      # 内容变更：线体改了
            base_changed.append(row)
        log.append(run_step(conn, "[10] CX-101 内容变了（line -> 1号线B）→ 重灌这一条",
                            base_changed))
        log.append(run_step(conn, "[11] 同一份快照再跑（指纹没变）→ 不该重灌", base_changed))
        with_new = base_changed + [{"device_id": "CX-106", "line": "4号线"}]
        log.append(run_step(conn, "[12] 新增 CX-106 只在快照里 → 装载插入，决策层不决策",
                            with_new))

        soft = conn.execute(
            "SELECT count(*) AS n FROM stg_device_state WHERE deleted_at IS NOT NULL").fetchone()["n"]
        audit = conn.execute("SELECT count(*) AS n FROM stg_delete_log").fetchone()["n"]
        # 保护集从工单反查，不再来自常量——这里查的就是「代码此刻会保护谁」
        protected_source = sorted(open_order_devices(conn))
        protected_rows = conn.execute(
            "SELECT device_id, absent_count, deleted_at IS NOT NULL AS deleted, protected "
            "FROM stg_device_state WHERE device_id = ANY(%s) ORDER BY device_id",
            (protected_source,)).fetchall()

        # 指纹列清单必须每次对一遍表结构：漏列的后果是「内容变了却判没变」，没有症状。
        # 必须在连接关掉之前取——with 一退出 conn 就关了。
        hash_cols = hash_columns_check(del_table_columns(conn))

    print()
    print(f"{'步骤':<46} {'动作':<28} {'新增':>4} 活跃台数")
    print("-" * 100)
    for label, result, acts, live in log:
        shown = "整轮拒绝(aborted)" if result["aborted"] else (", ".join(
            f"{k}×{v}" for k, v in sorted(acts.items())) or "无决策")
        print(f"{label:<46} {shown:<28} {result.get('added', 0):>4} {live}")
    print("-" * 100)
    # 首轮全量装载的 N 台也算「新增」——但对读数字的人来说，把基线和后续新增混在
    # 一个数里会让人以为「后来又进来 6 条」。拆开报，才看得出后面真正新增的只有几条。
    base_added = log[0][1].get("added", 0)
    later_added = sum(res.get("added", 0) for _, res, _, _ in log[1:])
    three = {
        "新增": base_added + later_added,
        "更新": sum((acts or {}).get("resync", 0) for _, _, acts, _ in log),
        "删除": sum((acts or {}).get("soft_delete", 0) for _, _, acts, _ in log),
    }
    print(f"三个方向：新增 {three['新增']} 条（首轮基线 {base_added} + 后续 {later_added}）"
          f" / 更新 {three['更新']} 条 / 删除 {three['删除']} 条")
    print(f"活跃 {log[-1][3]} 台 / 软删 {soft} 台 / 审计 {audit} 条")
    # 骤降轮的证据只在中间态：后续 [8] 会把快照补回来、被删的设备复活，
    # 最终台数看不出护栏开没开。所以把那一刻单独打出来，别靠人翻中间行。
    drop_idx = next((i for i, x in enumerate(log) if x[0].startswith("[7]")), None)
    if drop_idx is not None:
        # 期望值不能写死台数——夹具加一台就错。判据是「整轮拒绝之后台数不该变」，
        # 所以拿上一步的活跃台数当基准，这是与夹具长度无关的不变量。
        prev_live = log[drop_idx - 1][3] if drop_idx else None
        now_live = log[drop_idx][3]
        verdict = "护栏生效" if prev_live == now_live else "护栏没拦住"
        print(f"骤降轮 [7] 当时的活跃台数：{now_live} 台"
              f"（应与上一步 {prev_live} 台相同；{verdict}）")
    print("被保护的那台（从 work_orders 反查未闭环工单）：", protected_rows)
    print(f"反查到的保护集：{protected_source}"
          f"（口径：status NOT IN {OPEN_STATUS_EXCLUDE}）")
    print()
    print("第 [2] 步是关键：只缺席一次时一条都没删——一次分页超时就会误删整批客户数据，")
    print("这是连接层里最贵的那种错，而且删完不报错。")
    print("第 [4] 步证明删除可撤销：上游回补数据、或我们上一轮判错了，必须能复活。")
    print("第 [7] 步是第二道护栏：上游挂了返回空表时，差额等于全库，照规则跑就是全删。")
    print("第 [6] 步是第三道：有未闭环工单引用的设备删了就是悬空引用，转人工，不自动判。")
    print("第 [8][9] 步是补的：删除事件不能删掉「这次还在快照里」的设备，也不能越过未闭环工单。")
    print("第 [10]-[12] 是三个方向：内容变了要重灌（真的覆盖本地行）、没变就不重灌、"
          "新增由装载插入而决策层不决策。")

    miss = hash_cols["missing"]
    hint = f"内容指纹列    {', '.join(hash_cols['cols'])}" \
           f"（表内业务列 {len(hash_cols['business'])} 个，未纳入 {len(miss)} 个）"
    if miss:
        hint += f" ⚠ 未纳入：{', '.join(miss)}——这些列变了不会触发重灌"
    print(hint)

    # 判定只有一份：设备打印和落盘都用它
    problems = step_problems(log, audit, miss, protected_source, len(DEL_BASE))
    print()
    if problems:
        print(f"[FAIL] {len(problems)} 项：")
        for x in problems:
            print(f"  - {x}")
    else:
        print("[PASS] 十二步的不变量全过（首次缺席不删 / 骤降整轮拒绝 / 保护优先 / 三方向）")

    if json_out:
        payload = {
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "db": dsn.rsplit("/", 1)[-1],
            # 指纹口径随产物走：读报告的人能看出「这次判内容变，是拿哪几列比的」
            "content_hash_cols": hash_cols,
            "steps": [{"name": lab, "aborted": res["aborted"], "added": res.get("added", 0),
                       "actions": acts, "live": live} for lab, res, acts, live in log],
            "live_devices": log[-1][3],
            "soft_deleted": soft,
            "audit_rows": audit,
            # 三个方向各自发生了多少次：只有一个数字有来源，才谈得上「覆盖了三方向」
            "three_ways": {
                "added": base_added + later_added,
                "added_baseline": base_added,
                "added_later": later_added,
                "updated": sum((acts or {}).get("resync", 0) for _, _, acts, _ in log),
                "deleted": sum((acts or {}).get("soft_delete", 0) for _, _, acts, _ in log),
            },
            "protected": [{"id": r["device_id"], "absent_count": r["absent_count"],
                           "deleted": r["deleted"], "marked": r["protected"]}
                          for r in protected_rows],
            # 保护集从哪来，要写进产物：读报告的人得能判断「这个保护是配的还是查的」
            "protected_source": {
                "from": "work_orders 反查",
                "rule": f"status NOT IN {list(OPEN_STATUS_EXCLUDE)}",
                "ids": protected_source,
            },
            # 判定参数随产物走：报告里的阈值必须是代码真在用的那个值，不靠人抄
            "policy": policy(),
            "guards": [f"首次缺席不删（阈值 {ABSENT_CONFIRM}）",
                       f"快照骤降整轮拒绝（<{MIN_SNAPSHOT_RATIO:.0%}）",
                       "未闭环引用不删（优先于删除事件）", "信号矛盾不删",
                       "重新出现即复活", "每次判定留审计"],
            # 哪几条不变量没过，随产物走：读报告的人不用翻屏幕就知道红在哪
            "problems": problems,
            "status": "ok" if not problems else "fail",
        }
        Path(json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"JSON 已写入 {json_out}")
    return 0 if not problems else 1


# ============================================================================
#  节 ds_incremental：增量水位（原 scripts/check_ds_incremental.py，判据逐字搬移）
# ============================================================================
# 增量水位：只灌「上次之后」的新数据，而不是每晚全表重传。
#
# 六个必须回答的问题，脚本逐个验：
# 1. 水位存哪        -> stg_watermark 表（我方元数据，可以有 PK）
# 2. 怎么不重        -> 两道防线：插入与水位推进同一个事务（崩了一起重滚）；
#                       装载前按主键过滤已存在的行（幂等，客户重传整批也不重复）
# 3. 怎么不满停      -> 水位只按「不超过当前时间」的记录推进。
#                       源里一条 2027 年的脏时间如果参与取 max，水位跳到 2027，
#                       之后所有真实数据都被判定为「已灌过」，增量静默停摆。
#                       这条数据照常进隔离区（B4 断言会抓它），但不许它定义水位。
# 4. 同时间戳怎么办  -> 水位做成 (时间戳, 主键) 复合，同一秒进来的多条只要有更大的
#                       主键就算新。第 [6] 步验证它从「漏 2 条」变成「补 2 条」。
# 5. 边界在哪        -> 复合水位要求主键单调递增。客户重传一条更小的主键（补录旧单）
#                       会漏，第 [8] 步把这条残留边界测出来，而不是假装没有；
#                       第 [9] 步证明 `overlap`（水位往回退一段）能把它补齐，
#                       第 [10] 步证明重叠区全是旧行时水位不会往回退。
# 6. 用哪个钟        -> 源端过滤 / 本地水位 / 业务时间必须是同一个「钟」，且显式登记。
#                       GitHub 的 since 按 committer 过滤、author 可早到 2025-12-15（K-3），
#                       本地若记 author 时间，整条会被判「已灌过」而静默丢弃。
#                       第 [12] 步核对登记与真实表结构，第 [13] 步造一条业务时间早于水位的行，
#                       证明它真的会被漏掉——「我说我按发生时刻筛」，得有一次实跑作证。
#
# 用法：python scripts/check_ds_incremental.py

INC_DSN = admin(db="fde_sandbox")
STG = "stg_defect_logs"
COLS = [
    "id", "ts", "device_id", "station", "defect_type",
    "confidence", "batch", "verdict", "is_actually_ok",
]

# 时间轴口径登记在 app/ds/time_axis.py：源端过滤 / 本地水位 / 业务时间三个字段。
# plan 的 ts_key 必须从这里取，不许在调用点另写一个字面值——登记与行为同源，
# 否则「改了登记没改调用」这种事机器也看不出来。
AXIS = TIME_AXIS["defect_logs"]
TS_KEY = AXIS["business_time_field"]

# 源数据放内存里，不碰真表（真表有外键，插不进 CX-999）
INC_BASE = [
    {"id": 1, "ts": "2026-11-01 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.91, "batch": "B20261101", "verdict": "NG", "is_actually_ok": False},
    {"id": 2, "ts": "2026-11-01 09:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.88, "batch": "B20261101", "verdict": "NG", "is_actually_ok": False},
    {"id": 3, "ts": "2026-11-01 10:00:00", "device_id": "CX-102", "station": "2号工位", "defect_type": "污点", "confidence": 0.75, "batch": "B20261101", "verdict": "OK", "is_actually_ok": True},
    {"id": 4, "ts": "2027-01-01 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.90, "batch": "B20261101", "verdict": "NG", "is_actually_ok": False},
    {"id": 5, "ts": "2026-11-02 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 1.50, "batch": "B20261102", "verdict": "NG", "is_actually_ok": False},
    {"id": 6, "ts": "2026-11-02 09:00:00", "device_id": "CX-102", "station": "2号工位", "defect_type": "污点", "confidence": -0.10, "batch": "B20261102", "verdict": "OK", "is_actually_ok": True},
    {"id": 7, "ts": "2026-11-02 10:00:00", "device_id": "CX-101", "station": "4号线", "defect_type": "划伤", "confidence": 0.92, "batch": "B20261102", "verdict": "NG", "is_actually_ok": False},
    {"id": 8, "ts": "2026-11-03 08:00:00", "device_id": "CX-102", "station": "2号工位", "defect_type": "污点", "confidence": 0.80, "batch": "", "verdict": "OK", "is_actually_ok": True},
    {"id": 9, "ts": "2026-11-03 09:00:00", "device_id": "CX-102", "station": "2号工位", "defect_type": "污点", "confidence": 0.81, "batch": "A", "verdict": "OK", "is_actually_ok": True},
    {"id": 9001, "ts": "2026-11-04 08:00:00", "device_id": "CX-999", "station": "2号工位", "defect_type": "划伤", "confidence": 0.88, "batch": "B20261104", "verdict": "NG", "is_actually_ok": False},
]


def _ts(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def inc_reset(conn):
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {STG}")
        cur.execute("TRUNCATE stg_watermark")
        cur.execute("TRUNCATE stg_quarantine")
    conn.commit()


def count_rows(conn):
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {STG}")
        return cur.fetchone()["n"]


def fmt_mark(mark):
    """水位统一显示成 `时间戳 #主键`，避免第一行是 int、第二行是 str 这类不一致。"""
    if mark is None:
        return "（空）"
    if isinstance(mark, tuple):
        return f"{mark[0]:%Y-%m-%d %H:%M:%S} #{mark[1]}"
    return f"{mark:%Y-%m-%d %H:%M:%S} #（无主键）"


def get_mark(conn):
    """返回 (时间戳, 主键) 或 None。主键为空时退化成只比时间戳。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT mark, mark_pk FROM stg_watermark WHERE table_name = 'defect_logs'"
        )
        row = cur.fetchone()
    if not row or not row["mark"]:
        return None
    return (_ts(row["mark"]), row["mark_pk"])


def put_mark(conn, mark, seen):
    """mark 是 (时间戳, 主键) 二元组。"""
    ts, pk = mark
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO stg_watermark (table_name, src, mark, mark_pk, rows_seen, updated_at)
               VALUES ('defect_logs', 'demo', %s, %s, %s, now())
               ON CONFLICT (table_name) DO UPDATE
               SET mark = EXCLUDED.mark,
                   mark_pk = EXCLUDED.mark_pk,
                   rows_seen = stg_watermark.rows_seen + EXCLUDED.rows_seen,
                   updated_at = now()""",
            (ts, None if pk is None else str(pk), seen),
        )


# 重叠窗口取多大是运营口径：按时间倒退（怕迟到很久的补录）还是按行数倒退（怕大批量）。
# 这里 1 天只为把机制测出来，**不是生产建议值**——理由与删除阈值同款，见契约第九节。
OVERLAP_WINDOW = timedelta(days=1)
# 探针专用窗口：证明「重叠区全是旧行时水位不倒退」。故意与上一值不同，它不是口径。
PROBE_OVERLAP = timedelta(days=30)


def overlap_policy():
    """报告里写出去的窗口必须等于代码真在用的那个。

    原来 JSON 里写死字符串 `"overlap": "1 day（第 [9] 步）"`：改常量时没人会记得
    改这行字，读报告的人就按错窗口理解。现在由常量生成。
    """
    return {
        "window_seconds": int(OVERLAP_WINDOW.total_seconds()),
        "window_days": OVERLAP_WINDOW.total_seconds() / 86400,
        "mode": "按时间倒退（捞回主键更小的补录单）",
        "basis": "没有运营依据，1 天只为把机制测出来",
    }


# 隔离区的自指问题：本脚本开头 TRUNCATE stg_quarantine，跑完又只留 1 条固定夹具，
# 于是 data_health 那条「比上次多就红」的判据永远只拿到 delta=0——护栏写在了代码里，
# 但从来没有被输入触发过。第 [11] 步专门造一次 +1 再回收，让那条判据每轮都有活的输入，
# 而不是靠人手工把旧 JSON 改小去验一次。
QUARANTINE_PROBE_ID = 9030
QUARANTINE_PROBE = {
    "id": QUARANTINE_PROBE_ID,
    "ts": "2030-01-01 08:00:00",
    "device_id": "CX-PROBE",
    "station": "2号工位",
    "defect_type": "划伤",
    "confidence": 0.90,
    "batch": "B_PROBE",
    "verdict": "NG",
    "is_actually_ok": False,
}


def count_quarantine(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM stg_quarantine")
        return cur.fetchone()["n"]


def drop_probe_rows(conn):
    """只删自己插的那一行，不 TRUNCATE——检查不该顺手清掉别人的隔离记录。"""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM stg_quarantine WHERE src_table = 'defect_logs' AND row_id = %s",
            (QUARANTINE_PROBE_ID,),
        )
    conn.commit()


def quarantine_probe_verdict(before, after, restored):
    """三个数全部来自真查库，一个都不是声明的。

    返回 (ok, 说明)。data_health 里有「隔离区比上次多就红」的判据，但本项目每轮
    都会把隔离区 TRUNCATE 成恰好 1 条固定夹具，delta 恒为 0——判据在，输入不在。
    探针造一次 +1 再收回，等于每轮给这条判据喂一次真实的输入。
    """
    if after - before != 1:
        return False, (
            f"探针没让隔离区涨 1 条（{before} → {after}）："
            "隔离区上涨已经不可观测，data_health 那条判据等于没验过"
        )
    if restored != before:
        return False, (
            f"探针回收后剩 {restored} 条、原为 {before} 条："
            "检查污染了它自己要检查的对象"
        )
    return True, f"隔离区 {before} → {after}（+1）→ {restored}：上涨可观测，且能收回"


# 时间轴探针：一条「业务时间早于水位、入库时间晚于水位」的假记录。
# 按登记的钟（ts）判，它必然被判「已灌过」；只有代码读错了钟，它才会被灌进主表。
# 这是 K-3 在本地可复现的形态——错读钟不报错，只是少灌/多灌。
TIME_AXIS_PROBE_ID = 9029
TIME_AXIS_PROBE = {
    "id": TIME_AXIS_PROBE_ID,
    "ts": "2026-01-01 00:00:00",           # 业务时间：远早于水位 → 本该被漏掉
    "_loaded_at": "2026-11-26 00:00:00",   # 入库时间：晚于水位 → 错读钟就会把它灌进来
    "device_id": "CX-PROBE",
    "station": "2号工位",
    "defect_type": "划伤",
    "confidence": 0.90,
    "batch": "B_PROBE",
    "verdict": "NG",
    "is_actually_ok": False,
}


def inc_table_columns(conn, table):
    """真实列名。PostgreSQL 里未加引号的标识符一律小写，所以这里不用再归一。

    schema 用 `current_schema()`，理由同 `del_table_columns`：写死 `'public'` 之后，
    这一节被指到别的 schema 上跑就查不到列，时间轴登记核对会变成「登记的字段在表里
    不存在（实际列：空）」——不是判据红，是判据问了个空问题。
    """
    with conn.cursor() as cur:
        cur.execute(
            """SELECT column_name FROM information_schema.columns
               WHERE table_schema = current_schema() AND table_name = %s""",
            (table,),
        )
        return [r["column_name"] for r in cur.fetchall()]


def time_axis_registry(conn):
    """核对登记本身：三个字段的名字、互相对应关系、以及它们是否真在表里。

    这一层不跑数据，只比「登记」与「表结构」。名字写错不会让任何东西报错，
    只会让口径变成一句空话——所以缺列即红。
    """
    cols = inc_table_columns(conn, STG)
    issues = axis_issues(AXIS, cols)
    return {
        "registry": AXIS,
        "table": STG,
        "table_cols": cols,
        "plan_ts_key": TS_KEY,
        "static_issues": issues,
        "ok": not issues,
    }


def has_row(conn, row_id):
    with conn.cursor() as cur:
        cur.execute(f"SELECT 1 AS n FROM {STG} WHERE id = %s", (row_id,))
        return cur.fetchone() is not None


def run_time_axis_probe(conn):
    """跑一次「必须被漏掉」的探针，跑完不论结果都删掉自己那一行。

    判据三个数全来自真查库：新增条数、探针是否落进主表、清理后是否回到原值。
    """
    before = count_rows(conn)
    load(conn, [TIME_AXIS_PROBE])
    after = count_rows(conn)
    rows_added = after - before
    landed = has_row(conn, TIME_AXIS_PROBE_ID)
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {STG} WHERE id = %s", (TIME_AXIS_PROBE_ID,))
    conn.commit()
    left = count_rows(conn)
    left_behind = left != before

    ok = rows_added == 0 and not landed and not left_behind
    if rows_added != 0:
        note = (
            f"探针被灌进了 {rows_added} 条：代码读的不是业务时间字段（{TS_KEY}）。"
            "业务时间早于水位的行本该被判已灌过——这正是 K-3 那种静默丢，"
            "换成真源就是「整批补录单永远进不来」"
        )
    elif left_behind:
        note = (
            f"探针清理后主表剩 {left} 行、原为 {before} 行："
            "检查污染了自己要检查的对象"
        )
    else:
        note = (
            f"探针业务时间 2026-01-01 早于水位，按 {TS_KEY} 判应漏 → 实测新增 0 条、"
            f"主表 {before} 行未变，探针行已清理"
        )
    return {
        "row_id": TIME_AXIS_PROBE_ID,
        "before": before,
        "after": after,
        "rows_added": rows_added,
        "expected_rows_added": 0,
        "landed": landed,
        "left": left,
        "left_behind": left_behind,
        "plan_ts_key": TS_KEY,
        "ok": ok,
        "note": note,
    }


def load(conn, rows, fail_after_insert=False, overlap=None):
    """返回 (本次新增条数, 水位, 本次隔离条数)。插入与水位推进同事务。

    谁算新数据交给 app.ds.incremental.plan（有单测）；这里补上 plan 不知道的一半：
    主表里已经有什么。plan 只按水位判断，客户重传整批时会再吐一遍已灌过的行，
    所以装载前按主键过滤。这就是「plan 负责谁该看，落库负责谁是新的」。
    """
    mark = get_mark(conn)
    good, bad, new_mark = plan(rows, mark, ts_key=TS_KEY, overlap=overlap)

    with conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {STG}")
        existing = {r["id"] for r in cur.fetchall()}

    fresh = [rec for rec in good if rec["id"] not in existing]

    ph = ", ".join(["%s"] * len(COLS))
    sql = f"INSERT INTO {STG} ({', '.join(COLS)}, _src) VALUES ({ph}, 'incr')"
    with conn.cursor() as cur:
        for rec in bad:
            cur.execute(
                """INSERT INTO stg_quarantine (src_table, row_id, reason, payload)
                   VALUES ('defect_logs', %s, 'ts_in_future', %s::jsonb)
                   ON CONFLICT (src_table, row_id) DO NOTHING""",
                (rec["id"], json.dumps(rec, ensure_ascii=False)),
            )
        for rec in fresh:
            cur.execute(sql, [rec.get(c) for c in COLS])
        if fail_after_insert:
            raise RuntimeError("模拟装载中途崩溃")
        # 只要 plan 认定有新行就推进水位——哪怕这些行全在主表里（已灌过）。
        # 否则「整批重传」会让水位原地不动，下次还要重读同一段。
        if good:
            put_mark(conn, new_mark, len(fresh))

    conn.commit()
    return len(fresh), new_mark, len(bad)


def inc_problems(log, base_n, extra_a_n, extra_b_n, same_ts_n, late_n,
                 q_probe_ok, axis_ok, ax_probe_ok, total, uniq):
    """十三步各自在证明什么，逐条判；返回问题清单（空 = 全过）。

    为什么要有这一层（2026-12-13 补）：这一节的出口原来只看四件事——
    重复 id、隔离区探针、时间轴登记、时间轴探针。可它自己打印的十三个数
    （[2] 该 0 条、[5] 该补 1 条、[8] 该漏 1 条、[9] 该补回 1 条……）**没有一条参与判定**：
    把 overlap 窗口改成 0，[9] 补不回那条，屏幕上照样是绿的。
    这和 `step_problems` 当初要解决的是同一件事——判定写死、打印另算。

    期望值一律由夹具长度推出来（batch 有几条、未来时间有几条），不写字面量；
    加一条夹具不会假红。

    口径两条：
    ① 「漏」记在 `added` 上：该漏的行 added 必须是 0（它压根没被装进来）；
    ② 水位只比时间戳不倒退，不比主键——主键只为「同一秒多条」排序，它变小不算倒退。
    """
    tags = [name.split("]")[0] + "]" for name, *_ in log]
    need = [f"[{i}]" for i in range(1, 14)]
    gone = [t for t in need if t not in tags]
    if gone:
        return [f"步骤缺了 {'/'.join(gone)}：这几步在证明什么，没跑就等于没验"]
    by = {tags[i]: log[i] for i in range(len(log))}

    def added(tag):
        return by[tag][1]

    def quar(tag):
        return by[tag][2]

    def rows(tag):
        return by[tag][3]

    out = []
    # [1] 把「输入条数 = 装进主表 + 进了隔离区」当不变量：比写死 9 条更稳，
    #     也顺手证明隔离区那条未来时间的行确实没被算进主表。
    if added("[1]") + quar("[1]") != base_n:
        out.append(f"[1] 首次装载 {added('[1]')} 条 + 隔离 {quar('[1]')} 条 ≠ 输入 {base_n} 条"
                   "（有行既没进主表也没进隔离区：静默丢了）")
    if added("[2]") != 0 or rows("[2]") != rows("[1]"):
        out.append(f"[2] 原样重跑又装了 {added('[2]')} 条（幂等防线失效：客户重传整批就会翻倍）")
    if added("[3]") != extra_a_n:
        out.append(f"[3] 追加 {extra_a_n} 条应装 {extra_a_n} 条，实际 {added('[3]')}")
    if rows("[4]") != rows("[3]"):
        out.append(f"[4] 装载中途崩溃后主表从 {rows('[3]')} 变成 {rows('[4]')}："
                   "插入与水位不在同一事务（崩了就留半批）")
    if added("[5]") != extra_b_n:
        out.append(f"[5] 崩溃后重跑该补 {extra_b_n} 条，实际 {added('[5]')}"
                   "（回滚没回干净，或水位推过头把该补的判成已灌过）")
    if added("[6]") != same_ts_n:
        out.append(f"[6] 同时间戳 + 更大主键该补 {same_ts_n} 条，实际 {added('[6]')}"
                   "（水位没做成 (时间戳, 主键) 复合：同一秒的多条会被整体漏掉）")
    if added("[7]") != 0 or rows("[7]") != rows("[6]"):
        out.append(f"[7] 整批重传又装了 {added('[7]')} 条（主键过滤失效：重复灌）")
    if added("[8]") != 0:
        out.append(f"[8] 不带窗口时那条更小主键的补录单被装进来了 {added('[8]')} 条："
                   "这步本来要证明「残留边界真的会漏」，现在它没漏，说明水位判得比预期宽"
                   "（读起来像好事，其实是边界没被真正测出来）")
    if added("[9]") != late_n:
        out.append(f"[9] 开重叠窗口该补回 {late_n} 条，实际 {added('[9]')}"
                   f"（窗口没生效：这一节的核心承诺——补录单能补回来——不成立）")
    mark9, mark10 = by["[9]"][4], by["[10]"][4]
    if mark9 and mark10 and mark10[0] < mark9[0]:
        out.append(f"[10] 水位倒退了（{fmt_mark(mark9)} → {fmt_mark(mark10)}）："
                   "重叠区全是旧行时 max 更早，照抄会让下一轮把这段全部重读一遍")
    if added("[10]") != 0:
        out.append(f"[10] 重叠区全是旧行却又装了 {added('[10]')} 条（按主键去重失效）")
    if not q_probe_ok:
        out.append("[11] 隔离区上涨探针不成立：data_health 那条「涨了就红」没有活的输入")
    if not axis_ok:
        out.append("[12] 时间轴三字段的登记与表结构对不上（缺列或口径互相矛盾）")
    if not ax_probe_ok:
        out.append("[13] 时间轴探针不成立：业务时间早于水位的行被灌进来了，代码读错了钟")
    if total != uniq:
        out.append(f"主表 {total} 行、不同 id {uniq} 个：有重复（幂等失效）")
    return out


def inc_main(argv=None) -> int:
    json_out = ""
    # 同 del_main：这一节会 TRUNCATE 主表、水位、隔离区三张表，测试必须能换库。
    dsn = INC_DSN
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        if arg.startswith("--dsn="):
            dsn = arg.split("=", 1)[1]
    extra_a = [
        {"id": 9010, "ts": "2026-11-05 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.87, "batch": "B20261105", "verdict": "NG", "is_actually_ok": False},
        {"id": 9011, "ts": "2026-11-05 09:00:00", "device_id": "CX-103", "station": "2号工位", "defect_type": "异物", "confidence": 0.66, "batch": "B20261105", "verdict": "NG", "is_actually_ok": False},
    ]
    extra_b = [
        {"id": 9020, "ts": "2026-11-06 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.83, "batch": "B20261106", "verdict": "NG", "is_actually_ok": False},
    ]
    # 与 extra_b 同一时间戳、主键更大的两条：复合水位要能认出来
    same_ts = [
        {"id": 9021, "ts": "2026-11-06 08:00:00", "device_id": "CX-102", "station": "2号工位", "defect_type": "污点", "confidence": 0.79, "batch": "B20261106", "verdict": "OK", "is_actually_ok": True},
        {"id": 9022, "ts": "2026-11-06 08:00:00", "device_id": "CX-104", "station": "2号工位", "defect_type": "划伤", "confidence": 0.85, "batch": "B20261106", "verdict": "NG", "is_actually_ok": False},
    ]
    # 同一时间戳、主键更小的补录单：复合水位认不出来，这是它的残留边界
    late_small = [
        {"id": 9019, "ts": "2026-11-06 08:00:00", "device_id": "CX-101", "station": "2号工位", "defect_type": "划伤", "confidence": 0.84, "batch": "B20261106", "verdict": "NG", "is_actually_ok": False},
    ]

    log = []
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        inc_reset(conn)

        n, m, f = load(conn, INC_BASE)
        log.append(("[1] 首次装载（水位为空，全量）", n, f, count_rows(conn), m))

        n, m, f = load(conn, INC_BASE)
        log.append(("[2] 原样重跑（应 0 行）", n, f, count_rows(conn), m))

        rows3 = INC_BASE + extra_a
        n, m, f = load(conn, rows3)
        log.append(("[3] 追加 2 条新日志", n, f, count_rows(conn), m))

        rows4 = rows3 + extra_b
        try:
            load(conn, rows4, fail_after_insert=True)
            crashed = "没崩"
        except RuntimeError:
            conn.rollback()
            crashed = "崩溃，已回滚"
        log.append((f"[4] 装载中途崩溃（{crashed}）", 0, 0, count_rows(conn), get_mark(conn)))

        n, m, f = load(conn, rows4)
        log.append(("[5] 崩溃后重跑（应只补 1 条）", n, f, count_rows(conn), m))

        n, m, f = load(conn, rows4 + same_ts)
        log.append(("[6] 同时间戳 + 更大主键（应补 2 条）", n, f, count_rows(conn), m))

        n, m, f = load(conn, rows4 + same_ts)
        log.append(("[7] 原样重跑（整批重传，应 0 条且不重复）", n, f, count_rows(conn), m))

        n, m, f = load(conn, rows4 + same_ts + late_small)
        log.append(("[8] 同时间戳 + 更小主键（不带窗口，预期漏 1）", n, f, count_rows(conn), m))

        n, m, f = load(conn, rows4 + same_ts + late_small, overlap=OVERLAP_WINDOW)
        log.append((f"[9] 开 {OVERLAP_WINDOW.total_seconds() / 86400:g} 天重叠窗口重跑"
                    f"（应补上那 1 条）", n, f, count_rows(conn), m))

        n, m, f = load(conn, INC_BASE, overlap=PROBE_OVERLAP)
        log.append(("[10] 重叠区全是旧行（应 0 且水位不倒退）", n, f, count_rows(conn), m))

        # [11] 隔离区上涨探针。三个数都真查库，不是算出来的：
        # 造一次 +1 → 收回 → 还原值必须回到原样，否则检查污染了自己要检查的对象。
        q_before = count_quarantine(conn)
        load(conn, [QUARANTINE_PROBE])
        q_after = count_quarantine(conn)
        drop_probe_rows(conn)
        q_restored = count_quarantine(conn)
        probe_ok, probe_note = quarantine_probe_verdict(q_before, q_after, q_restored)
        log.append((f"[11] 隔离区上涨探针（{q_before}→{q_after}→{q_restored}）",
                    0, q_after - q_before, count_rows(conn), get_mark(conn)))

        # [12] 时间轴口径登记：源端过滤 / 本地水位 / 业务时间三个字段互相说得通吗。
        #      比的是「登记」与真实表结构，不跑数据——名字写错本身不会让任何东西报错。
        axis = time_axis_registry(conn)
        log.append(("[12] 时间轴口径登记（源端 / 水位 / 业务时间三字段）",
                    0, 0, count_rows(conn), get_mark(conn)))

        # [13] 时间轴探针：造一条业务时间早于水位的行，它必须被判「已灌过」。
        #      代码若读成 _loaded_at 这类入库时间，这行就会被灌进主表——K-3 的错法当场显形。
        ax_probe = run_time_axis_probe(conn)
        log.append((f"[13] 时间轴探针（业务时间早于水位，应漏；实测新增 {ax_probe['rows_added']}）",
                    ax_probe["rows_added"], 0, count_rows(conn), get_mark(conn)))

        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS total, count(DISTINCT id) AS uniq FROM {STG}")
            r = cur.fetchone()
            cur.execute("SELECT count(*) AS n FROM stg_quarantine")
            q = cur.fetchone()["n"]

    print()
    print(f"{'步骤':<40} {'新增':>4} {'隔离':>4} {'累计':>4}  水位")
    print("-" * 100)
    for name, n, f, total, mark in log:
        print(f"{name:<40} {n:>4} {f:>4} {total:>4}  {fmt_mark(mark)}")
    print("-" * 100)
    print(f"总行数 {r['total']} / 不同 id {r['uniq']}，"
          f"{'无重复' if r['total'] == r['uniq'] else '有重复'}")
    print(f"隔离区 {q} 条：重复跑不会涨（主键 + ON CONFLICT DO NOTHING）。")
    print("「隔离」那一列就是 id=4 那条 2027 年的脏数据：它没进主表，所以既不会把水位带到未来，")
    print("也不会因为「永远大于水位」而每晚被重复灌一次。")
    print("第 [6] 步是这次修的：水位改成 (时间戳, 主键) 复合后，同一秒进来的多条不再被整体漏掉。")
    print("第 [8] 步是残留边界：复合水位要求主键单调递增，客户补录一条更小的主键仍会漏。")
    print("第 [9] 步把这条边界补掉：水位往回退 1 天取候选，重叠区靠落库幂等去重，代价是每次多读一小段。")
    print("第 [10] 步守住代价的另一头：重叠区全是旧行时 max 会比原水位更早，水位不许因此倒退。")
    print("第 [11] 步是给隔离区那条判据喂一次真实输入：本脚本开头会 TRUNCATE 隔离区，")
    print("  跑完只留 1 条固定夹具，所以 data_health 的 delta 恒为 0——护栏写着了，但没被触发过。")
    print("第 [12] 步核对时间轴三字段（源端过滤 / 本地水位 / 业务时间）的登记与真实表结构：")
    print("  名字写错不会让任何东西报错，只会让「口径」变成一句空话——所以缺列即红。")
    print("第 [13] 步是 K-3 的本地形态：业务时间早于水位的行必须被漏掉（新增 0 条）；")
    print("  若代码读成 _loaded_at 这类入库时间，这行会被灌进主表——静默丢变成看得见，且跑完自清理。")

    # 这一轮的判定只写一份：落盘用它、退出码也用它。
    # 原来 status 只在给了 --json 时才存在，`return 0` 恒成立——这条闸单独跑
    # 永远退 0，「跑完没红」被当成「验过了」。判据本身没问题，是出口跟它脱钩了。
    # 2026-12-13 起十三个数也进判定（inc_problems）：只判四件事时，[9] 补不回来照样绿。
    problems = inc_problems(log, len(INC_BASE), len(extra_a), len(extra_b),
                            len(same_ts), len(late_small),
                            probe_ok, axis["ok"], ax_probe["ok"], r["total"], r["uniq"])
    verdict_ok = not problems
    if problems:
        print()
        print(f"[FAIL] {len(problems)} 项：")
        for x in problems:
            print(f"  - {x}")
    else:
        print("[PASS] 十三步的不变量全过（幂等 / 同事务 / 复合水位 / 边界的漏与补 / 水位不倒退 / "
              "隔离区与时间轴两个探针）")

    # 结构化落盘（G6）。known_gap 一起写：报告里不能只有「增量跑通了」，
    # 还得带上「它在什么情况下会漏」——否则这份证据比没有更容易被误读。
    if json_out:
        payload = {
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "db": dsn.rsplit("/", 1)[-1],
            "steps": [
                {"name": name, "added": n, "quarantine": f, "total": total,
                 "mark": fmt_mark(mark)}
                for name, n, f, total, mark in log
            ],
            "final_rows": r["total"],
            "unique_ids": r["uniq"],
            "duplicated": r["total"] != r["uniq"],
            "quarantine_rows": q,
            # 隔离区「涨了会被发现」这条判据的实证：三个数都来自真查库。
            # 缺它时 data_health 会红——没有反例的护栏，等于没有护栏。
            "quarantine_probe": {
                "row_id": QUARANTINE_PROBE_ID,
                "before": q_before,
                "after": q_after,
                "delta": q_after - q_before,
                "restored": q_restored,
                "ok": probe_ok,
                "note": probe_note,
            },
            "overlap": f"{overlap_policy()['window_days']:g} 天（第 [9] 步）",
            "policy": overlap_policy(),
            # 交叉验证的实证：不带窗口漏几条、带窗口补几条。数字来自实跑，
            # 不是声明——窗口若被改成 0 或写错，这两个数会相等，判据立刻红。
            "overlap_evidence": {
                "leaked_without_window": log[7][1],     # [8]
                "recovered_with_window": log[8][1],     # [9]
                "probe_window_seconds": int(PROBE_OVERLAP.total_seconds()),
            },
            # 时间轴：登记（静态核对）+ 探针（实跑证据）。两件事分开写，
            # 因为「名字对」和「钟对」是两种失败——前者靠表结构，后者只能靠造一条行去看。
            "time_axis": {
                **axis,
                "static_ok": axis["ok"],
                "probe": ax_probe,
                "ok": axis["ok"] and ax_probe["ok"],
            },
            "known_gap": "不给 overlap 时，同时间戳 + 更小主键后到仍会漏（[8] 验证）；"
                         "给 overlap=1 天可补齐（[9] 验证）；重叠区全是旧行时水位不倒退（[10] 验证）",
            # 哪几条不变量没过，随产物走：读报告的人不用翻屏幕就知道红在哪
            "problems": problems,
            "status": "ok" if verdict_ok else "fail",
        }
        Path(json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"JSON 已写入 {json_out}")
    return 0 if verdict_ok else 1


# ============================================================================
#  节 ds_matrix：跨源矩阵（原 scripts/check_ds_matrix.py，判据逐字搬移）
# ============================================================================
# 跨源测试：四种进入形态 → 同一块 staging → 同一套断言。
#
# 测的不是「源能不能连」，是「换源之后契约还在不在」。
#
# 四种形态：
#   pg     直连真表（带 PK / FK / CHECK），装不进去的脏行会被数据库拒绝
#   csv    文件导出导入（无任何约束），脏行照单全收
#   http   分页接口（无约束 + 限流），脏行照单全收
#   client 客户的列名 / 斜杠日期 / 百分制：把**同一份数据** unapply 成客户格式，再经映射读回
#
# 第四种形态有一条前提，早期版本漏了：它必须是**同一份数据**穿客户格式。旧实现读
# data/sandbox/from_client/ 那份独立样本（里面刻意造了空设备号、大小写重复、超范围
# 置信度、未来时间、空批次），装的根本不是另外三种形态那批值——比出来的「B 类不一致」
# 是判据把两份数据当成一份，不是搬运丢了信息。那份样本现在单独跑，见 probe_client_dirty()。
#
# 刻意在源数据里塞一条 device_id=CX-999 的日志：
#   - pg 形态走真表，FK 会拒绝，只落地 8 条；
#   - csv / http / client 形态走无约束的落地表，9 条全部落地。
# 所以 B 类（业务规则）应当在四种形态上完全一致，而 A 类（结构约束）只在换源后红。
# 这正是「DB 是 pg 形态的额外保护，换源就没有了」的实测。
#
# 用法：python scripts/check_sync.py --only=ds_matrix [--dsn=…] [--json=out.json]
#
# 退出码：0 四种形态一致且基线不红 / 1 不一致或基线自己红 / 2 库不可用（没测成）。
# `--dsn=` 是给夹具用的：默认值一个没动，但这一节原来 DSN 写死在 `MTX_DSN` 里，
# 于是「跑一遍看看」只能落在 `fde_sandbox`——单测没法钉它，普查里 71 行等于没人跑过。

MTX_DSN = admin(db="fde_sandbox")
# 历史位置：`load_csv` 原本把 CSV 写在这里（仓库内），跑一次矩阵就留 1000 行 diff。
# 现在它落临时目录。这个常量只为兼容 `check_ds_matrix.py` 薄壳的 import 而保留——
# 本文件不写它，仓里也没有任何读点（DOC-125 记录了这条「被五份文档当成输入、实际无人读」的目录）。
OUT_DIR = ROOT / "data" / "sandbox" / "from_csv"
CLIENT_DIR = ROOT / "data" / "sandbox" / "from_client"
MAPPING_PATH = ROOT / "data" / "mapping" / "client_a.json"

SPECS = {
    "devices": [
        "device_id", "line", "station", "camera_model",
        "lens_model", "light_model", "install_date", "maintenance_cycle_days",
    ],
    "defect_logs": [
        "id", "ts", "device_id", "station", "defect_type",
        "confidence", "batch", "verdict", "is_actually_ok",
    ],
}

STG_TABLES = {"devices": "stg_devices", "defect_logs": "stg_defect_logs"}
STG_NONEMPTY = ["stg_devices", "stg_defect_logs"]


def read_source(conn) -> dict:
    out = {}
    with conn.cursor() as cur:
        for table, cols in SPECS.items():
            cur.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY 1")
            out[table] = [dict(r) for r in cur.fetchall()]
    return out


def truncate_stg(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE stg_devices, stg_defect_logs")


def insert_rows(conn, table, rows, src) -> None:
    cols = SPECS[table]
    ph = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO stg_{table} ({', '.join(cols)}, _src) VALUES ({ph}, %s)"
    with conn.cursor() as cur:
        for rec in rows:
            cur.execute(sql, [rec.get(c) for c in cols] + [src])


# ---------------------------------------------------------------- pg
def load_pg(conn) -> None:
    """走真表：约束在这儿生效，装不进去的就是装不进去。"""
    with conn.cursor() as cur:
        for table, cols in SPECS.items():
            cols_s = ", ".join(cols)
            cur.execute(
                f"INSERT INTO stg_{table} ({cols_s}, _src) "
                f"SELECT {cols_s}, 'pg' FROM {table}"
            )


# ---------------------------------------------------------------- csv
def load_csv(conn, data) -> None:
    """CSV 形态：把同一份数据写成文件再读回来装载。

    为什么该落盘：这一步测的是「外部导出文件」的真路径——BOM、表头、None→空串、
    datetime 的字符串化都发生在这里；内存里直接 insert 就把它绕掉了。

    写到哪里与判据无关，所以落在临时目录、用完即删。以前它写在
    `data/sandbox/from_csv/`（仓库内），跑一次四形态矩阵就在工作区留下 1000 行 diff：
    库里的种子按 today-1 每天平移，而导出物天天写回，两边必然对不上；那个目录还被
    五份文档当成「源端导出的基线」引用。闸不该改被判物的输入（DOC-125）。
    """
    with TemporaryDirectory(prefix="fde_from_csv_") as work_dir:
        for table, cols in SPECS.items():
            path = Path(work_dir) / f"{table}.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=cols)
                writer.writeheader()
                for rec in data[table]:
                    writer.writerow({k: ("" if v is None else v) for k, v in rec.items()})
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            insert_rows(conn, table, rows, "csv")


# ---------------------------------------------------------------- http
def _jsonable(rows):
    out = []
    for rec in rows:
        item = {}
        for k, v in rec.items():
            if isinstance(v, bool):
                item[k] = "t" if v else "f"
            elif v is None:
                item[k] = None
            else:
                item[k] = str(v)
        out.append(item)
    return out


def build_client(data):
    """假接口：分页 + 第二页第一次请求 429，用来测重试是否真的存在。"""
    seen_429 = set()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        table = "devices" if path.endswith("/devices") else "defect_logs"
        page = int(request.url.params.get("page", "1"))
        size = int(request.url.params.get("size", "3"))
        key = (table, page)
        if table == "devices" and page == 2 and key not in seen_429:
            seen_429.add(key)
            return httpx.Response(429, json={"error": "rate limited"})
        rows = data[table]
        start = (page - 1) * size
        chunk = rows[start:start + size]
        payload = {"items": _jsonable(chunk), "total": len(rows), "page": page}
        return httpx.Response(
            200,
            content=json.dumps(payload, ensure_ascii=False),
            headers={"content-type": "application/json"},
        )

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://qms.local")


def fetch_page(client, table, page, size, retries=4):
    for attempt in range(retries):
        resp = client.get(f"/api/{table}", params={"page": page, "size": size})
        if resp.status_code == 429:
            time.sleep(0.05 * (2 ** attempt))
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError(f"{table} 第 {page} 页重试 {retries} 次仍被限流")


def load_http(conn, data) -> None:
    size = 3
    with build_client(data) as client:
        for table, cols in SPECS.items():
            page = 1
            while True:
                payload = fetch_page(client, table, page, size)
                items = payload["items"]
                if not items:
                    break
                insert_rows(conn, table, items, "http")
                if page * size >= payload["total"]:
                    break
                page += 1


# ---------------------------------------------------------------- client
def pass_through_client(data, mapping) -> dict:
    """同一份数据穿一趟客户格式：内部行 → unapply 成客户 CSV → apply 读回。

    这条路子回答的是「客户把列名、日期格式、单位全换掉之后，数据能不能原样搬进来」。
    只看 apply 不报错回答不了：不报错只说明「认得」，不代表「没丢」。
    """
    back = {}
    with TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for table in SPECS:
            raw = mapping.unapply(table, data[table])
            path = tmp / mapping.source_name(table)
            with path.open("w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(raw[0]) if raw else [])
                writer.writeheader()
                writer.writerows(raw)
            with path.open("r", encoding="utf-8-sig", newline="") as fh:
                back[table] = mapping.apply(table, list(csv.DictReader(fh)))
    return back


def load_client(back):
    """把往返结果灌进 staging。闭包形式，避免同一份数据生成两遍。"""

    def _load(conn, _data=None):
        for table in SPECS:
            insert_rows(conn, table, back[table], "client")

    return _load


def compare_roundtrip(data, back, mapping) -> dict:
    """往返后哪些字段的值真的变了。

    B 类一致只说明「契约结论没变」，不等于「值没丢」。丢秒、百分制取整这类差异
    客户现场一定会问，所以要单独数出来，而不是被「B 类全绿」盖过去。

    按字段类型分开比：`real` 用容差。0.91 / 0.01 再 * 0.01 得到 0.9100000000000001，
    这是浮点表示，用 `!=` 会把它当成「变了」。这类噪声只占很小一部分（实测 21/1000），
    大头是真正的截断——整数百分比吃掉第三位小数、分钟精度吃掉秒，两者必须分开，
    否则会把「客户格式装不下的精度」和「浮点表示」混成一句含糊的「字段变了」。
    """
    out = {}
    for table, cols in SPECS.items():
        spec = (mapping.tables.get(table) or {}).get("fields") or {}
        cells, fields = 0, set()
        for a, b in zip(data[table], back[table]):
            for c in cols:
                va, vb = a.get(c), b.get(c)
                if (spec.get(c) or {}).get("type") == "real" \
                        and va is not None and vb is not None \
                        and math.isclose(float(va), float(vb), rel_tol=1e-9, abs_tol=1e-12):
                    continue
                if va != vb:
                    cells += 1
                    fields.add(c)
        out[table] = {
            "rows": len(data[table]),
            "cells_diff": cells,
            "fields": sorted(fields),
        }
    return out


def probe_client_dirty(conn, dsn: str) -> dict:
    """客户真实样本（from_client/）：刻意脏，只问「断言层接不接得住」。

    它不进 B 类一致性比较——那份样本装的是另一批值，不是这份数据的客户格式版本。
    预期命中 B1（第 1 行空设备号）/ B2（cx-101 与 CX-101 大小写重复）/ B3（置信度
    150、-10）/ B4（2027 年）/ B5（第 7 行工位写成「4号线」，不是「N号工位」）/
    B6（空批次、`A`）。命中数与预期对不上，说明映射或断言有一边变了。
    """
    mapping = Mapping.from_file(MAPPING_PATH)
    truncate_stg(conn)
    conn.commit()
    for table in SPECS:
        path = CLIENT_DIR / mapping.source_name(table)
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            raw = list(csv.DictReader(fh))
        insert_rows(conn, table, mapping.apply(table, raw), "client")
    conn.commit()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM stg_devices")
        n_dev = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM stg_defect_logs")
        n_logs = cur.fetchone()["n"]
    fails, a_fails, _ = cdc.run(dsn, STG_TABLES, STG_NONEMPTY, verbose=False,
                                allow_missing=("*",))
    truncate_stg(conn)
    conn.commit()
    return {
        "devices": n_dev,
        "logs": n_logs,
        "b_hit": sorted(set(fails) - set(a_fails)),
        "a_hit": sorted(set(a_fails)),
    }


def probe_nomap(conn) -> str:
    """反面：不配映射，直接把客户列名灌进去，看它撞在哪儿。"""
    with (CLIENT_DIR / "equipment.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        raw = list(csv.DictReader(fh))
    cols = list(raw[0])
    ph = ", ".join(["%s"] * len(cols))
    sql = f"INSERT INTO stg_devices ({', '.join(cols)}) VALUES ({ph})"
    try:
        with conn.cursor() as cur:
            for rec in raw:
                cur.execute(sql, [rec.get(c) for c in cols])
        conn.commit()
        return "意外插进去了"
    except Exception as exc:
        conn.rollback()
        return f"{type(exc).__name__}: {str(exc).splitlines()[0]}"


# ---------------------------------------------------------------- main
def _mtx_collect(dsn: str):
    """跑四种形态，返回 (summary, nomap_msg, dirty, roundtrip)。只碰库，不打印。

    单独拆出来只为一件事：**「连不上库」必须是退 2，不是抛异常**。
    抛异常时整条入口靠 `main()` 的兜底才变成 2；直接调 `mtx_main`（薄壳与单测）
    拿到的是一个 traceback，读的人分不清「没测成」和「被测对象坏了」。
    """
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        data = read_source(conn)
        # 注入一条「设备号写错」的日志：pg 真表装不进去，外部源装得进去。
        # ts 用 datetime 而不是字符串：四种形态比的必须是同一份数据，类型也对齐
        # （库里读出来就是 datetime，这里写字符串会让 csv 形态多一条隐式路径）。
        data["defect_logs"].append({
            "id": 9001, "ts": datetime(2026, 11, 4, 8, 0, 0), "device_id": "CX-999",
            "station": "2号工位", "defect_type": "划伤", "confidence": 0.88,
            "batch": "B20261104", "verdict": "NG", "is_actually_ok": False,
        })

        # 客户形态必须先算出往返结果：一致性比较要的是「同一份数据」，
        # 不是「一份长得像客户导出、装着另一批值的样本」。
        mapping = Mapping.from_file(MAPPING_PATH)
        back = pass_through_client(data, mapping)
        roundtrip = compare_roundtrip(data, back, mapping)

        summary = []
        loaders = (
            ("pg", None),
            ("csv", load_csv),
            ("http", load_http),
            ("client", load_client(back)),
        )
        for name, loader in loaders:
            truncate_stg(conn)
            conn.commit()
            if name == "pg":
                load_pg(conn)
            else:
                loader(conn, data)
            conn.commit()

            with conn.cursor() as cur:
                cur.execute("SELECT count(*) AS n FROM stg_defect_logs")
                n_logs = cur.fetchone()["n"]
                cur.execute("SELECT count(*) AS n FROM stg_devices")
                n_dev = cur.fetchone()["n"]

            # dsn 必须跟着走：`cdc.run` 自己开连接，读的是它拿到的串。
            # 原来这里写死 MTX_DSN，于是「夹具库」和「判据库」会是两个库——
            # 屏幕上看不出来，只是断言读的那两张表一直不是刚灌好的那两张。
            fails, a_fails, _ = cdc.run(dsn, STG_TABLES, STG_NONEMPTY, verbose=False,
                                allow_missing=("*",))
            b_fails = sorted(set(fails) - set(a_fails))
            summary.append((name, n_dev, n_logs, b_fails, sorted(set(a_fails))))

        nomap_msg = probe_nomap(conn)
        dirty = probe_client_dirty(conn, dsn)
        truncate_stg(conn)
        conn.commit()
    return summary, nomap_msg, dirty, roundtrip


def mtx_main(argv=None) -> int:
    """退出码：0 四种形态一致且基线不红 / 1 不一致或基线红 / 2 库不可用（没测成）。"""
    json_out = ""
    dsn = MTX_DSN
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        if arg.startswith("--dsn="):
            dsn = arg.split("=", 1)[1]

    try:
        summary, nomap_msg, dirty, roundtrip = _mtx_collect(dsn)
    except psycopg.OperationalError as exc:
        # 「连不上」既不是红也不是绿：不这么写，单跑这一节拿到的是 traceback，
        # 汇总里还得靠外面那层兜底才变成 2。
        # 顺带一条纪律：别用不可达的地址去试——Windows 上 connect 没有默认超时，会挂住。
        print(f"[!] 库不可用：{type(exc).__name__}: {str(exc).splitlines()[0]}")
        print("   这一节没跑出结论（退 2）：既不是通过，也不是有违反。")
        return 2

    print()
    print(f"{'形态':<6} {'设备':>4} {'日志':>4}  {'B 类红':<22} {'A 类红'}")
    print("-" * 72)
    for name, n_dev, n_logs, b_fails, a_fails in summary:
        print(f"{name:<6} {n_dev:>4} {n_logs:>4}  {','.join(b_fails) or '无':<22} {','.join(a_fails) or '无'}")

    b_sets = {tuple(item[3]) for item in summary}
    # 「一致」不等于「正确」（2026-12-01 补）。
    #
    # pg 形态读的是库里的真表，它是这条对比的基线：连基线都在红，说明数据本身不满足
    # 契约，四条路径「一致地红」只是共同继承了一个坏输入。原来只判 len(b_sets)==1，
    # 这种情况会打印「B 类在四种形态上一致：是」并 EXIT=0——读的人会把这句话理解成
    # 「四种形态都没问题」。data_health 那边有契约检查兜底，但单独跑这个脚本时没有，
    # 所以判据必须自带这一条。
    baseline = next((x for x in summary if x[0] == "pg"), None)
    baseline_b_fail = list(baseline[3]) if baseline else []
    print("-" * 72)
    print("注：pg 少 1 条日志，是 CX-999 那条被真表的外键挡在门外——它从未进入 stg，")
    print("    所以 A1 在 pg 形态无从报；csv / http / client 把它原样搬进来，A1 才红。")
    print(f"不配映射直接灌客户文件：{nomap_msg}")
    print(f"B 类在四种形态上一致：{'是' if len(b_sets) == 1 else '否'}")
    if baseline_b_fail:
        print(f"但基线（pg）自己有 {len(baseline_b_fail)} 条 B 类红：{','.join(baseline_b_fail)}")
        print("  「一致」只说明四条路径错得一样，不说明数据是对的——先修数据再看这一行。")
    print("A 类只在换源后红，说明 pg 的结构约束不是断言的替代品，是叠加在它上面的额外保护。")

    diff_cells = sum(v["cells_diff"] for v in roundtrip.values())
    touched = sorted({f for v in roundtrip.values() for f in v["fields"]})
    print(f"映射往返（内部→客户→映射读回）：{diff_cells} 格变化"
          + (f"，字段 {'/'.join(touched)}" if touched else "，逐值一致"))
    if touched:
        print("  客户 A 的导出里 conf_pct 是整数百分比、captured_at 只到分钟，这两列必然被截：")
        print("  实测 0.891 → 0.89（最多差 0.005）、00:49:07 → 00:49:00（最多差 59 秒），"
              "其余列逐值一致。")
        print("  这是客户格式的表达力上限，不是转换缺陷——接客户前要先问「置信度有没有小数位、"
              "时间要不要秒」。")
    print(f"客户脏样本（from_client/，不进一致性）：{dirty['devices']} 台 / {dirty['logs']} 条，"
          f"B 类命中 {','.join(dirty['b_hit']) or '无'}"
          f"（A 类 {','.join(dirty['a_hit']) or '无'}）")
    print("  那份样本装的是另一批值，只回答「断言接不接得住」，不参与上面的 B 类比较。")

    # 结构化落盘（G6）：四形态结果进报告 meta，别只活在终端输出里
    if json_out:
        payload = {
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "db": dsn.rsplit("/", 1)[-1],
            "forms": [
                {"name": n, "devices": nd, "logs": nl, "b_fail": b, "a_fail": a}
                for n, nd, nl, b, a in summary
            ],
            "b_consistent": len(b_sets) == 1,
            # 基线自己红在哪：报告里必须有这个数，否则「一致」两个字会被当成「通过」。
            "baseline_b_fail": baseline_b_fail,
            "roundtrip": roundtrip,
            "dirty_probe": dirty,
            "nomap": nomap_msg,
            "status": "ok" if (len(b_sets) == 1 and not baseline_b_fail) else "fail",
        }
        Path(json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"JSON 已写入 {json_out}")

    if len(b_sets) != 1:
        print("\n[FAIL] B 类结果不一致：某条形态在搬运过程中丢了信息")
        return 1
    if baseline_b_fail:
        print("\n[FAIL] 四种形态一致地红在：" + ",".join(baseline_b_fail))
        print("       基线（pg）读的就是库里的真表，它红说明数据不满足契约；")
        print("       四条路径一起红只是共同继承同一个坏输入，不能算通过。")
        return 1
    return 0


# ============================================================================
#  节 ds_parity：跨系统对账（原 scripts/check_ds_parity.py；2026-12-04 换对照面）
# ============================================================================
# 同一台设备，两家系统，逐字段比。
#
# 这不是单元测试，是**交付前的验收动作**：客户说「你们系统里的 CX-101 就是我们
# MES 里那台」，口头承诺不算数，要有一份逐字段一致的证据。
#
# 对照面变迁（别以后又改回去）：
# 原来比的是 `fde_rag.devices` ↔ `data/external/devices.csv`。那份 CSV 的角色是
# 「客户只肯给导出文件」的样本，本质是我们库的上游快照。2026-12-04 把库按 MES
# 台账重写之后，它就退化成历史快照——再拿它对账，等于要求新数据去迁就旧快照，
# 差异永远修不完，修完也没有信息量。现在的对照面是 `fde_client.md_device`：
# 真跨源，才对得上「一个用户的数据存在两个地方」这个前提。
#
# 字段分三类，处理方式不同：
# - 两源都能声明且口径相同（5 列）：逐个比，不一致即失败；
# - 两源口径**故意不同**（line / station）：跳过并打印理由。MES 写「产线A /
#   产线A-01」，我们写「A线 / 1号工位」——这是刻意保留的跨源命名冲突，把它算成
#   不一致，等于要求我们去库里抄客户的口径，正好抹掉要演示的那个事实；
# - 只有一侧能声明（log_count / latest_log_at 来自 defect_logs 聚合）：跳过并
#   打印理由。硬比会把「源没有这张表」记成「数据不一致」，那是假缺陷。
#
# 退出码：0 全一致 / 1 有差异 / 2 源不可用。
#
# 用法：`python scripts/check_sync.py --only=ds_parity [--pg-dsn=…] [--mes-dsn=…]`
# 两个 DSN 分别给游标源与行源。给 `--pg-dsn` 时同时把 app/ds 的游标源指到同一个库，
# 因为逐字段读的是 `inspect_device`，它不认这个字符串——只改枚举处，比对就会去读
# 另一个库，而两边恰好都有同名设备时屏幕上看不出接线错了（同 `ds_matrix` 的教训）。

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


TABLE = "devices"
MES_TABLE = "md_device"
KEY_COLUMN = "device_id"

SHARED_COLUMNS = [
    "device_id",
    "line",
    "station",
    "camera_model",
    "lens_model",
    "light_model",
    "install_date",
    "maintenance_cycle_days",
]

# 刻意不比的两列：同一个对象的两种叫法，两边都对。
# 跳过必须打印，否则「一致」会被读成「这两列也核对过」。
MES_SKIPPED_COLUMNS = {
    "line": "MES 写「产线A」、我们写「A线」；同一产线的两套叫法，保留冲突本身",
    "station": "MES 写「产线A-01」、我们写「1号工位」；同一工位的两套叫法，保留冲突本身",
}

CURSOR_ONLY_COLUMNS = ["log_count", "latest_log_at"]

# MES 台账列名 → 内部模型列名。每一对都来自 `data/mapping/client_mes.json`
# 的 fields，不在这里另造一套（两套映射迟早会漂）。
MES_COLUMN_MAP = {
    "equip_no": "device_id",
    "prod_line": "line",
    "work_station": "station",
    "cam_model": "camera_model",
    "lens_spec": "lens_model",
    "lamp_type": "light_model",
    "install_dt": "install_date",
    "maint_cycle": "maintenance_cycle_days",
}

# 日期字段按「是不是同一天」比，不按字符串比。
# 实测差异：pg 侧 inspect_device 的档案 _fmt 把 date 也补成
# "2025-03-12 00:00:00"（既有行为，改它要动 BEHAVIOR_FILES 内的 inspect.py），
# csv 侧给的是 "2025-03-12"。这不是数据不一致，是表示层差异。
# 让 CSV 去补 "00:00:00" 是错的——那等于让数据源迁就上层的显示格式；
# 数据源给原始值、上层负责格式化，方向不能反。
DATE_COLUMNS = {"install_date"}


def norm(value) -> str:
    """两侧比较前统一成字符串。db 给 int / csv 给 str，不该算差异。"""
    return "" if value is None else str(value).strip()


def norm_date(value) -> str:
    """把日期统一成 YYYY-MM-DD。

    解析不了就退回原字符串——宁可暴露差异，也不静默放过。
    """
    text = norm(value)
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text.replace("T", " ")).date().isoformat()
    except ValueError:
        pass
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return text


def pg_device_keys(dsn: str) -> list[str]:
    """以我们自己的库为准枚举键。

    MES 有 48 台，我们只收进来 5 台；拿 MES 的 48 台当键，会把「还没接的设备」
    全记成「游标源查无」，那不是数据错，是我们只做了其中一段。键必须来自
    「我们已经声明负责的那部分」。
    """
    # connect_timeout：这一节的失败形态是「源不可用 → 退 2」，没有超时就会先挂住
    # 再谈退几。依据见 `app/ds/pg.py` 的 CONNECT_TIMEOUT 注释（黑洞地址实测 130 s+）。
    with psycopg.connect(dsn, row_factory=dict_row,
                         connect_timeout=CONNECT_TIMEOUT) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {KEY_COLUMN} FROM {TABLE} ORDER BY {KEY_COLUMN}")
        return [r[KEY_COLUMN] for r in cur.fetchall()]


def load_mes_profiles(keys: list[str], dsn: str) -> dict[str, dict]:
    """一次取全，别在循环里开连接。缺的键就是缺的，交给调用方判存在性。"""
    if not keys:
        return {}
    cols = ", ".join(f"{src} AS {dst}" for src, dst in MES_COLUMN_MAP.items())
    with psycopg.connect(dsn, row_factory=dict_row,
                         connect_timeout=CONNECT_TIMEOUT) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {cols} FROM {MES_TABLE} WHERE equip_no = ANY(%s)",
            (list(keys),),
        )
        return {r[KEY_COLUMN]: dict(r) for r in cur.fetchall()}


def par_main(argv=None) -> int:
    """用法：`--only=ds_parity [--pg-dsn=…] [--mes-dsn=…]`。

    两个 DSN 而不是一个：这一节的整个故事就是「同一台设备在两个库」，只给一个
    等于让一半断言落在没被指定的那个库上——屏幕上看不出来（真实库恰好也有这些
    设备时它会绿），换台机器就变成「源的错」。
    """
    pg_dsn, mes_dsn = PG_DSN, MES_DSN
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--pg-dsn="):
            pg_dsn = arg.split("=", 1)[1]
        if arg.startswith("--mes-dsn="):
            mes_dsn = arg.split("=", 1)[1]

    # 逐字段读的是 `inspect_device`，它走 app/ds 的游标源，不认上面那两个字符串。
    # 两处必须指到同一个库，否则枚举用一个库、比对读另一个库，而两边都有同名设备时
    # 屏幕上完全看不出接线错了（`ds_matrix` 就是这么错过一次）。
    # 接管区间覆盖**整个比对**，不只是枚举——还原早了，比对读的还是旧源。
    # 只在显式给了 --pg-dsn 时接管：不给就保持调用前的源，单跑行为与合并前一致。
    if pg_dsn == PG_DSN:
        return _par_report(pg_dsn, mes_dsn)
    prev_source = get_source()
    set_source(PgSource(pg_dsn))
    try:
        return _par_report(pg_dsn, mes_dsn)
    finally:
        set_source(prev_source)


def _par_report(pg_dsn: str, mes_dsn: str) -> int:
    try:
        keys = pg_device_keys(pg_dsn)
    except Exception as exc:
        print(f"[FAIL] 游标源枚举失败（{pg_dsn.rsplit('/', 1)[-1]}.{TABLE}）："
              f"{type(exc).__name__}: {exc}")
        return 2
    print(f"游标源 {'pg':<4} 库={pg_dsn.rsplit('/', 1)[-1]} 表={TABLE}，{len(keys)} 台")

    try:
        mes = load_mes_profiles(keys, mes_dsn)
    except Exception as exc:
        print(f"[FAIL] 行源取数失败（{mes_dsn.rsplit('/', 1)[-1]}.{MES_TABLE}）："
              f"{type(exc).__name__}: {exc}")
        return 2
    print(f"行源   {'mes':<4} 库={mes_dsn.rsplit('/', 1)[-1]} 表={MES_TABLE}，{len(mes)} 台")

    bad = []
    checked = 0
    for key in keys:
        pg = inspect_device(key, aspects="profile").get("profile")
        if pg.get("state") != "found":
            bad.append((key, "存在性", "游标源查无", "MES 这台还在"))
            continue
        row = mes.get(key)
        if row is None:
            bad.append((key, "存在性", "游标源有", "MES 无"))
            continue
        for col in SHARED_COLUMNS:
            if col == KEY_COLUMN or col in MES_SKIPPED_COLUMNS:
                continue
            checked += 1
            if col in DATE_COLUMNS:
                a, b = norm_date(pg.get(col)), norm_date(row.get(col))
            else:
                a, b = norm(pg.get(col)), norm(row.get(col))
            if a != b:
                bad.append((key, col, a, b))

    print()
    bad_keys = {item[0] for item in bad}
    for key in keys:
        mark = "有差异" if key in bad_keys else "一致"
        print(f"  {key}  {mark}")

    print()
    print(f"比对：{len(keys)} 台 / {checked} 个字段")
    print("跳过（口径不同或源没有，都不是数据错）：")
    for col, why in MES_SKIPPED_COLUMNS.items():
        print(f"        {col} —— {why}")
    print(f"        {', '.join(CURSOR_ONLY_COLUMNS)}"
          f"（MES 无此聚合，来自 defect_logs，不参与判定）")

    if bad:
        print(f"\n[FAIL] {len(bad)} 处不一致：")
        for item in bad:
            print("  ", item)
        return 1

    print("\n[OK] 0 处不一致")
    return 0



# ============================== 分发 ==============================

# 顺序不是排版：`data_health.py` 早就把矩阵排在删除之前（两者都动 stg_devices），
# 这个入口沿用那条已经跑熟的相对次序，免得合并本身引入「相邻两节互相踩」的新变量。
SECTIONS = ("ds_matrix", "ds_delete", "ds_incremental", "ds_parity")


def section_ds_delete(argv=None) -> int:
    """删除/更新同步：缺席阈值、骤降整轮拒绝、保护集、删除可撤销。"""
    return del_main(argv)


def section_ds_incremental(argv=None) -> int:
    """增量水位：复合水位、幂等、未来时间、overlap 边界、时间轴三字段。"""
    return inc_main(argv)


def section_ds_matrix(argv=None) -> int:
    """跨源矩阵：四种进入形态，B 类业务规则必须一致。"""
    return mtx_main(argv)


def section_ds_parity(argv=None) -> int:
    """两源逐字段比。0 全一致 / 1 有差异 / 2 源不可用。"""
    return par_main(argv)


RUNNERS = {
    "ds_delete": section_ds_delete,
    "ds_incremental": section_ds_incremental,
    "ds_matrix": section_ds_matrix,
    "ds_parity": section_ds_parity,
}


def main(argv=None) -> int:
    """聚合入口。`--only <节>` 单跑一节，其余参数原样透传给该节。"""
    args = list(argv if argv is not None else sys.argv[1:])
    only = None
    keep = []
    i = 0
    while i < len(args):
        if args[i] == "--only" and i + 1 < len(args):
            only = args[i + 1]
            i += 2
            continue
        if args[i].startswith("--only="):
            only = args[i].split("=", 1)[1]
            i += 1
            continue
        keep.append(args[i])
        i += 1

    if only is not None and only not in RUNNERS:
        print(f"[!] 没有这一节：{only}（可选：{', '.join(SECTIONS)}）")
        return 2

    todo = [only] if only else list(SECTIONS)
    codes = {}
    for name in todo:
        print(f"[{name}]")
        try:
            codes[name] = RUNNERS[name](keep)
        except Exception as exc:                     # 连不上库 / 端口被占 / 源坏了
            # 不许把「没测成」当 0，也不许当 1：1 是判定失败，2 是这一节没跑出结论。
            print(f"[!] {name} 没测成：{type(exc).__name__}: {exc}")
            codes[name] = 2

    red = [k for k, v in codes.items() if v == 1]
    unknown = [k for k, v in codes.items() if v == 2]
    print()
    print(f"四节合计：{len(codes)} 节跑了 / {len(red)} 节红 / {len(unknown)} 节未测成")
    if red:
        print("!! 有违反：" + ", ".join(red))
        return 1
    if unknown:
        print("!! 未测成（不是绿，也不是红）：" + ", ".join(unknown))
        return 2
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 四节（矩阵/删除/增量/对账）全部要真库，任一连不上就退 2——按未观测记，不是绿。
GATE = {
    "label": "数据同步四节",
    "judges": [
        "sync:ds_matrix",
        "sync:ds_delete",
        "sync:ds_incremental",
        "sync:ds_parity",
    ],
    "ring": 2,
    "deps": "db",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_check_sync_entry.EntryAggregation.test_any_red_wins",
}
