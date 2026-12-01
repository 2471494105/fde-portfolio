"""删除/更新同步：上游删了一条，本地怎么知道，且不误删。

六个必须回答的问题：
1. 没删除信号时怎么判      -> 连续缺席达阈值才判删；第一次只记账
2. 分页没取全怎么办        -> 快照骤降（< 50%）整轮拒绝，一条都不删
3. 判错了怎么改回来        -> 重新出现即 revive，软删标记与缺席计数归零
4. 有没有不能删的          -> 有未闭环引用的设备 protect，转人工
5. 明确删除事件怎么走    -> 不信缺席次数，立刻软删
6. 删了什么、为什么         -> 每次判定写 stg_delete_log，可被追问

用法：python scripts/check_ds_delete.py
"""

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.rows import dict_row, tuple_row

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.ds.delete_sync import ABSENT_CONFIRM, MIN_SNAPSHOT_RATIO, plan_deletes  # noqa: E402
from app.ds.status_policy import closed_states, policy_summary  # noqa: E402

DSN = "postgresql://postgres:postgres@localhost:5432/fde_sandbox"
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

BASE = [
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


def reset(conn):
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


def table_columns(conn, table="stg_devices"):
    """表里现有列名（按定义顺序）。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s "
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


def main(argv=None) -> int:
    json_out = ""
    min_ratio = None
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        if arg.startswith("--min-ratio="):
            # 探针开关：调低阈值再跑一次，[7] 会真的把设备删掉，
            # 用来证明那道护栏不是摆设（日常不要用）
            min_ratio = float(arg.split("=", 1)[1])

    log = []
    with psycopg.connect(DSN, row_factory=dict_row, autocommit=True) as conn:
        ensure_schema(conn)
        ensure_order_fixtures(conn)
        reset(conn)

        log.append(run_step(conn, "[1] 首轮全量 5 台（无水可删）", BASE))
        log.append(run_step(conn, "[2] CX-105 第一次缺席（只记账，不删）",
                            [r for r in BASE if r["device_id"] != "CX-105"]))
        log.append(run_step(conn, "[3] CX-105 第二次缺席（判删）",
                            [r for r in BASE if r["device_id"] != "CX-105"]))
        log.append(run_step(conn, "[4] CX-105 回补（应复活）", BASE))
        log.append(run_step(conn, "[5] CX-104 下发删除事件（立刻软删，不等第二次）",
                            [r for r in BASE if r["device_id"] != "CX-104"],
                            events={"CX-104": "upstream_purge"}))

        # 后续快照同时排除 103（被保护）和 104（已因事件删掉），
        # 否则把它们放回来等于「上游又给了」，按规则该复活，看不出 noop 分支
        snap_no_103 = [r for r in BASE if r["device_id"] not in ("CX-103", "CX-104")]
        log.append(run_step(conn, "[6a] CX-103 缺席 1 次（被保护，转人工）", snap_no_103))
        log.append(run_step(conn, "[6b] CX-103 缺席 2 次（仍不删）", snap_no_103))
        log.append(run_step(conn, "[6c] CX-103 缺席 3 次（仍不删）", snap_no_103))

        # 给骤降轮准备一个「已缺席 1 次」的设备：把 CX-105 拿掉，同时让 CX-103 回到快照
        # （它没被软删，回来就该复活、缺席归零）。这样如果 [7] 的护栏失效，
        # CX-105 会在骤降轮凑够第 2 次缺席被软删，活跃台数从 4 掉到 3——探针看得见。
        snap_for_pending = [r for r in BASE if r["device_id"] in ("CX-101", "CX-102", "CX-103")]
        log.append(run_step(conn, "[6d] CX-105 缺席 1 次 + CX-103 回到快照（复活）",
                            snap_for_pending, min_ratio=min_ratio))

        log.append(run_step(conn, "[7] 快照骤降到 1 台（整轮拒绝，一条不删）", [BASE[0]],
                            min_ratio=min_ratio))

        # 最后两组是「信号冲突」：这两步以前会直接删，是 11-26 下午补的
        snap_no_104 = [r for r in BASE if r["device_id"] != "CX-104"]
        log.append(run_step(conn, "[8] CX-101 仍在快照，却又收到删除事件（矛盾，不删）",
                            snap_no_104, events={"CX-101": "upstream_purge"}))
        snap_no_103_104 = [r for r in BASE if r["device_id"] not in ("CX-103", "CX-104")]
        log.append(run_step(conn, "[9] CX-103 收到删除事件，但它有未闭环工单（转人工，不删）",
                            snap_no_103_104, events={"CX-103": "upstream_purge"}))

        # 三个方向对照。[10]-[12] 是这次补的，一次把「新增 / 更新 / 删除」摊开看：
        #   新增 = 快照里有、本地没有   -> 装载顺手 INSERT，决策层不产生决策
        #   更新 = 两边都有、指纹不同   -> resync（真的覆盖本地行）
        #   删除 = 本地有、快照里没有   -> 缺席计数 / 软删 / 保护
        base_changed = []
        for r in BASE:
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
        hash_cols = hash_columns_check(table_columns(conn))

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
    problems = step_problems(log, audit, miss, protected_source, len(BASE))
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
            "db": DSN.rsplit("/", 1)[-1],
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


if __name__ == "__main__":
    raise SystemExit(main())
