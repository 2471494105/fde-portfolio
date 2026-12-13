"""D2 结构与字段契约闸的聚合入口。

十五节（前十二节保持原脚本名与顺序；`device_station` 与 `device_projection`
是 2026-12-04 新加的两节，`time_alignment` 是 2026-12-06 新加的一节——它没有对应的
旧脚本，所以不在「十二闸」里，见各自 docstring 的立节理由）：
     1. seed_coverage
     2. data_contract
     3. source_schema
     4. source_values
     5. ref_integrity
     6. defect_fields
     7. station_contract
     8. status_policy
     9. freshness
    10. alarm_ack
    11. device_station      # 新增：同一台设备的缺陷记录不得跨出台账工位
    12. device_projection   # 新增：消费面 devices 必须等于中间层 stg 投影后的结果
    13. db_floor
    14. facts
    15. time_alignment      # 新增：三张源端表与消费面记的是不是同一个世界的事实

（2026-12-13：这张单子原来漏了 `time_alignment`，是 `check_gate_claims` 把门籍声明的
节清单与代码对账时发现的——`main_time_alignment` 一直在跑，单子上没有它。）

用法：
    python -X utf8 scripts/check_schema.py                 # 十五节各跑一遍（默认参数）
    python -X utf8 scripts/check_schema.py --only data_contract
    python -X utf8 scripts/check_schema.py --only freshness --dsn=... --no-record

`--only` 之后的其余参数**原样透传**给该节——十五节的参数表本来就不同
（`--dsn` / `--table` / `--client` / `--skip-db` / `--no-record` / `--today=`
 / `--prefix=` / `--expect=` / `--source=` / `--limit=` / `--now=`），
统一成一张参数表等于重写判据，不是收口。

退出码：
    0  十五节全过（**不含**：已登记的常驻红、已登记的拒跑）
    1  有节判定失败（红是最确定的事实，压过其它状态）
    2  有节没测成（脚本崩了 / 连不上库 / 参数不认识）
    3  有节拒跑且**没登记**（2026-12-13 收窄：拒跑本身不是 3，只有说明不了
       原因的拒跑才是 3。登记的拒跑（`permanent` / `external`）照样打印，
       但不改总退出码——否则 `device_station` 的前提自检会让整个入口恒退 3，
       runner 记成「未观测」，5 节红跟着一起消失。依据见 `gate_states.classify_aborted`）

判据逐字搬移，未改一字；`--only` 供 `prove_gates` 与单测各自拿独立控制组。

`device_station` / `device_projection` 是例外：它们不是搬移，是 2026-12-04 新写的
判据，因此它们在 `prove_gates` 里还没有「被弄红过」的带库证据（`device_station`
本机首次跑就红 608 行，那是数据本身的红，不是证明它抓得住人造脏数据）。
**别把它们当成有证据的闸**。
"""

from __future__ import annotations

# 超级用户 DSN 从代码外面来（见 pgdsn.py 顶部注释）
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
from pgdsn import admin  # noqa: E402

import json
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ds import field_checks as fc            # noqa: E402
from app.ds import profile                      # noqa: E402
from app.ds import runlog                        # noqa: E402
from app.ds import red_items as dsred            # noqa: E402
from app.ds import source_schema as ss           # noqa: E402
from app.ds import station_contract as sc        # noqa: E402
from app.ds import gate_states as gstate          # noqa: E402
from app.ds import status_policy as sp           # noqa: E402
from app.ds import value_domain as vd            # noqa: E402
from app.ds.display import DisplayProjection, DisplayProjectionError   # noqa: E402
from app.ds.facts import (                       # noqa: E402
    FACT_KEYS,
    blank_cells,
    change_kind_ok,
    close_reason_ok,
    fact_hash,
    fact_value,
    plan_facts,
    plan_issues,
    rows_to_facts,
    schema_drift,
)
from app.ds.status_policy import closed_states, sql_in_list   # noqa: E402
from eval.trajectories import TRAJECTORIES                    # noqa: E402

# ============================================================================
# 节 seed_coverage：判据断言的标识，必须能在种子文件里搜到。
# （原 scripts/check_seed_coverage.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么需要这道 0.2 秒的闸（2026-11-20 G3）：
#       I9 期望"答出一张工单"，判据要求结论里出现 `WO-`。而 `data/seed/002_data.sql`
#       里从来没有 work_orders 的 INSERT——那个 `WO-` 的存在依赖别的用例建单。
#       清库后跑全量，六轮每一轮都红，而每一轮看起来都像"模型不会查工单"。
#
#       判据是对的，被测前提不在。这类缺口不会抛异常、不打日志、没有一条测试会红，
#       只能靠"把判据要的标识拿去种子里搜一遍"来发现。
#
#   判什么：
#       扫 eval/trajectories.py 里 final_keywords / final_required 的值，
#       抽出标识形态，逐个在 data/seed/*.sql 里搜。
#       搜不到 → 这条用例在断言一个种子没有的环境事实，报红并指出依赖它的用例。
#
#   标识形态（两种）：
#       WO-                      前缀式（只给家族前缀，不给具体号）
#       CX-101 / E-202 / B20261105 / WO-20261105-001 / WI-QC-015   具体号
#
#   次级来源：
#       data/manual_seed.py 里的手册片段（WI-QC-015、PM-2026 在这份文件里，
#       不在 002_data.sql）。它算"会进库"但不进 seed_hash，所以只报警告、不报红：
#       真要断言这些标识，先把手册入库这一步做成确定的。
#
#   用法：
#       .\venv\Scripts\python.exe -X utf8 scripts\check_seed_coverage.py
#       .\venv\Scripts\python.exe -X utf8 scripts\check_seed_coverage.py -v
#
#   退出码：0 = 全部搜到（或只有次级来源的警告）；1 = 有标识在种子 SQL 里根本不存在。
# ============================================================================

"""判据断言的标识，必须能在种子文件里搜到。

为什么需要这道 0.2 秒的闸（2026-11-20 G3）：
    I9 期望"答出一张工单"，判据要求结论里出现 `WO-`。而 `data/seed/002_data.sql`
    里从来没有 work_orders 的 INSERT——那个 `WO-` 的存在依赖别的用例建单。
    清库后跑全量，六轮每一轮都红，而每一轮看起来都像"模型不会查工单"。

    判据是对的，被测前提不在。这类缺口不会抛异常、不打日志、没有一条测试会红，
    只能靠"把判据要的标识拿去种子里搜一遍"来发现。

判什么：
    扫 eval/trajectories.py 里 final_keywords / final_required 的值，
    抽出标识形态，逐个在 data/seed/*.sql 里搜。
    搜不到 → 这条用例在断言一个种子没有的环境事实，报红并指出依赖它的用例。

标识形态（两种）：
    WO-                      前缀式（只给家族前缀，不给具体号）
    CX-101 / E-202 / B20261105 / WO-20261105-001 / WI-QC-015   具体号

次级来源：
    data/manual_seed.py 里的手册片段（WI-QC-015、PM-2026 在这份文件里，
    不在 002_data.sql）。它算"会进库"但不进 seed_hash，所以只报警告、不报红：
    真要断言这些标识，先把手册入库这一步做成确定的。

用法：
    .\\venv\\Scripts\\python.exe -X utf8 scripts\\check_seed_coverage.py
    .\\venv\\Scripts\\python.exe -X utf8 scripts\\check_seed_coverage.py -v

退出码：0 = 全部搜到（或只有次级来源的警告）；1 = 有标识在种子 SQL 里根本不存在。
"""


sys.path.insert(0, str(ROOT))


SEED_DIR = ROOT / "data" / "seed"
DOC_SEED = ROOT / "data" / "manual_seed.py"

# 具体号：字母前缀 + 数字段，允许再跟数字段（WO-20261105-001）。
ID_RE = re.compile(r"[A-Za-z]{1,8}-\d{2,8}(?:-\d{2,8})*|[A-Za-z]\d{6,8}")
# 前缀式：整段就是一个"字母-"，用来表达"任何一张这个家族的号都行"（WO-）。
PREFIX_RE = re.compile(r"^[A-Za-z]{1,8}-$")

# 断言字段：判据真的会拿它判红的地方。input / note 里出现的号不算——
# 那些只是用户怎么说，不是判据要求结论必须出现什么。
ASSERT_FIELDS = ("final_keywords", "final_required")


def _load_sources(paths):
    """[(名字, 文本)]。读不到的文件跳过并留一行提示，不静默。"""
    out = []
    for p in paths:
        try:
            out.append((p.name, p.read_text(encoding="utf-8", errors="replace")))
        except OSError as e:
            print(f"!! 读不到 {p}：{e}")
    return out


def seed_files(only=None):
    """种子 SQL 主文件。刻意排除 .bak_*：备份不是初态，算进来会掩盖"主文件里没有"。

    only 只给自测用：拿 .bak_before_wo_seed 这种"改之前"的快照当语料，
    验这道闸在真缺东西时会不会响。正常跑不传它。
    """
    if only:
        # only 可以是 SEED_DIR 里的文件名，也可以是绝对路径（2026-12-02 起）：
        # 反向验证原来靠 data/seed/002_data.sql.bak_before_wo_seed 这份不入库的
        # 快照，CI 上永远 skip。改成"测试里现合成一份没有 WO- 的种子"之后，
        # 语料活在临时目录里，读不到就返回空列表，让调用方判红而不是静默通过。
        p = Path(only)
        if not p.is_absolute():
            p = SEED_DIR / only
        return [p] if p.exists() else []
    return sorted(p for p in SEED_DIR.glob("*.sql") if ".bak_" not in p.name)


def asserted_ids(traj):
    """这条用例断言了哪些标识。

    只取断言字段；返回 [(标识, 字段)]，identifier 去重但保留字段，
    因为报红时要能说清"是 final_required 要求的，还是 final_keywords 里同义任选之一"。
    """
    found = []
    for field in ASSERT_FIELDS:
        for val in traj.get(field) or []:
            s = str(val)
            if ID_RE.fullmatch(s) or PREFIX_RE.match(s):
                found.append((s, field))
    return found


def check(only=None):
    """返回 (missing, doc_only, checked_n, deps)。deps 是 {标识: [(用例, 字段)]}。"""
    sql_srcs = _load_sources(seed_files(only))
    doc_srcs = _load_sources([DOC_SEED]) if DOC_SEED.exists() else []
    sql_all = "\n".join(t for _n, t in sql_srcs)
    doc_all = "\n".join(t for _n, t in doc_srcs)

    deps = {}
    for traj in TRAJECTORIES:
        for ident, field in asserted_ids(traj):
            deps.setdefault(ident, []).append((traj["id"], field))

    missing, doc_only = [], []
    for ident in sorted(deps):
        if ident in sql_all:
            continue
        if ident in doc_all:
            doc_only.append(ident)
        else:
            missing.append(ident)
    return missing, doc_only, len(deps), deps


def main_seed_coverage(argv):
    verbose = "-v" in argv
    only = next((a.split("=", 1)[1] for a in argv if a.startswith("--seed-file=")), None)
    missing, doc_only, n_ids, deps = check(only)
    files = ", ".join(p.name for p in seed_files(only)) or "(无)"

    print(f"种子覆盖自检：{n_ids} 个标识，来源 {files}")

    for ident in doc_only:
        where = "; ".join(f"{cid}.{f}" for cid, f in deps[ident])
        print(f"?  {ident} 只在 data/manual_seed.py 里（不在种子 SQL）——依赖它：{where}")
        print("   手册入库若不确定，这条断言的绿是环境给的，不是模型做对的")

    if missing:
        for ident in missing:
            where = "; ".join(f"{cid}.{f}" for cid, f in deps[ident])
            print(f"!! {ident} 在种子 SQL 里搜不到——依赖它：{where}")
        print(f"\n{len(missing)} 个标识不存在于种子。只有两种解释：")
        print("  ① 种子缺了 → 补 data/seed_generate.py（别手改 002_data.sql）")
        print("  ② 这条用例不该断言它 → 改用例，别放宽判据")
        print("  先分清是哪种再动手：判据可能是对的。")
        if verbose:
            print("\n搜过的文件：")
            for p in seed_files():
                print(f"  {p}")
        return 1

    if verbose:
        for ident in sorted(deps):
            print(f"OK {ident:<16} {'; '.join(f'{c}.{f}' for c, f in deps[ident])}")
    print(f"通过（{n_ids - len(doc_only)} 个标识在种子 SQL 里，{len(doc_only)} 个只在手册源）")
    return 0

# ============================================================================
# 节 data_contract：数据断言：查「不该存在的行」。
# （原 scripts/check_data_contract.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   判据沿用 dbt 的形态：每条断言编成一条 select，只返回坏行；0 行才算通过。
#
#   两类断言含义不同，别混着看：
#
#     A 结构类：在 pg 源上由 DB 的 PK / FK / CHECK / 唯一索引保证，跑出来永远 0 行。
#               它的价值在换源之后——CSV、外部库、客户自有系统都没有这些约束。
#               staging 表刻意不带这些约束，就是为了让 A 类在那里真的会红。
#
#     B 业务类：DB 本来就不管（空串、未来时间、跨表一致性、量级合理性）。
#
#   表名用 {占位符} 而不是写死：这样同一套断言能跑在 devices 上，也能跑在
#   stg_devices 上。跨源测试靠的就是这一点——换的是表，不是判据。
#
#   用法：
#     python scripts/check_data_contract.py --expect=dirty
#     python scripts/check_data_contract.py --prefix=stg_ --expect=dirty
# ============================================================================

"""数据断言：查「不该存在的行」。

判据沿用 dbt 的形态：每条断言编成一条 select，只返回坏行；0 行才算通过。

两类断言含义不同，别混着看：

  A 结构类：在 pg 源上由 DB 的 PK / FK / CHECK / 唯一索引保证，跑出来永远 0 行。
            它的价值在换源之后——CSV、外部库、客户自有系统都没有这些约束。
            staging 表刻意不带这些约束，就是为了让 A 类在那里真的会红。

  B 业务类：DB 本来就不管（空串、未来时间、跨表一致性、量级合理性）。

表名用 {占位符} 而不是写死：这样同一套断言能跑在 devices 上，也能跑在
stg_devices 上。跨源测试靠的就是这一点——换的是表，不是判据。

用法：
  python scripts/check_data_contract.py --expect=dirty
  python scripts/check_data_contract.py --prefix=stg_ --expect=dirty
"""




# 「闭环」词表不再手抄：读 data/mapping/status_policy.json。索引谓词那份字面量
# 由 scripts/check_status_policy.py 盯漂移（可索引表达式不能读 JSON）。

DEFAULT_DSN_data_contract = admin(db="fde_sandbox")

ASSERTIONS = [
    # ---------- B 类：DB 管不了的 ----------
    {
        "id": "B1", "kind": "B", "owner": "设备档案",
        "desc": "设备号不能是空字符串（NOT NULL 只拦 NULL，PK 也允许空串）",
        "sql": "SELECT device_id, line, station FROM {devices} WHERE btrim(device_id) = ''",
    },
    {
        "id": "B2", "kind": "B", "owner": "设备档案",
        "desc": "设备号去空格转小写后必须唯一（防 CX-101 / cx-101 各存一份）",
        "sql": """SELECT lower(btrim(device_id)) AS norm_key,
                         count(*) AS n,
                         string_agg(device_id, ', ' ORDER BY device_id) AS ids
                  FROM {devices} GROUP BY 1 HAVING count(*) > 1""",
    },
    {
        "id": "B3", "kind": "B", "owner": "误判日志",
        "desc": "置信度必须在 0-1",
        "sql": "SELECT id, device_id, confidence FROM {defect_logs} WHERE confidence < 0 OR confidence > 1",
    },
    {
        "id": "B4", "kind": "B", "owner": "误判日志",
        "desc": "日志时间不能在未来（客户系统时钟错、手工补录写错年份）",
        "sql": "SELECT id, device_id, ts FROM {defect_logs} WHERE ts > now()",
    },
    {
        "id": "B5", "kind": "B", "owner": "误判日志",
        # 第一版写成 d.station <> x.station，干净数据上误报 1000 行——两处 station 的
        # 粒度不同：档案记「1-3号工位」（区间），日志记「2号工位」（点）。
        # 这是「断言自身写错」的真实样本，也说明断言必须拿干净数据反向验一次。
        "desc": "日志工位必须落在档案的工位区间内（档案是区间、日志是点）",
        "sql": r"""WITH ranges AS (
                      SELECT device_id,
                             (regexp_match(station, '^(\d+)-(\d+)号工位$'))[1]::int AS lo,
                             (regexp_match(station, '^(\d+)-(\d+)号工位$'))[2]::int AS hi
                      FROM {devices}
                      WHERE station ~ '^\d+-\d+号工位$'
                  )
                  SELECT d.id, d.device_id, d.station AS log_station,
                         r.lo || '-' || r.hi || '号工位' AS archive_range
                  FROM {defect_logs} d
                  JOIN ranges r ON r.device_id = d.device_id
                  WHERE CASE
                          WHEN (regexp_match(d.station, '^(\d+)号工位$'))[1] IS NULL THEN TRUE
                          ELSE (regexp_match(d.station, '^(\d+)号工位$'))[1]::int
                               NOT BETWEEN r.lo AND r.hi
                        END""",
    },
    {
        "id": "B6", "kind": "B", "owner": "误判日志",
        "desc": "批次号至少 4 个字符（防空串、防手滑写成 A）",
        "sql": "SELECT id, device_id, batch FROM {defect_logs} WHERE length(btrim(batch)) < 4",
    },
    {
        "id": "B7", "kind": "B", "owner": "标定记录",
        "desc": "像素漂移与毫米漂移必须同号（一正一负说明换算公式或坐标方向错）",
        "sql": """SELECT id, device_id, drift_px, drift_mm FROM {calibrations}
                  WHERE drift_px <> 0 AND drift_mm <> 0 AND (drift_px * drift_mm) < 0""",
    },
    {
        "id": "B8", "kind": "B", "owner": "光源使用",
        "desc": "累计时长不能超过标称寿命的 3 倍（超了大概率单位错）",
        "sql": """SELECT device_id, cumulative_hours, rated_life_hours FROM {light_usage}
                  WHERE rated_life_hours <= 0 OR cumulative_hours > rated_life_hours * 3""",
    },
    {
        "id": "B9", "kind": "B", "owner": "工单",
        "desc": "工单的设备号必须存在于设备档案（work_orders 没有外键，能塞进去）",
        "sql": """SELECT w.order_id, w.device_id FROM {work_orders} w
                  LEFT JOIN {devices} d ON d.device_id = w.device_id
                  WHERE d.device_id IS NULL""",
    },
    {
        "id": "B10", "kind": "B", "owner": "告警",
        "desc": "告警发生时间不能在未来",
        "sql": "SELECT id, device_id, ts FROM {alarm_events} WHERE ts > now()",
    },
    {
        "id": "B12", "kind": "B", "owner": "手册片段",
        # P1-7 的正解。不用「所有块都必须有 params」——告警码表 9 块全是 {}，
        # 它们本来就没有可比对参数，那样写会误报 9 行。
        # 判据取「正文里原样出现了库内某个参数名，却没有填进 params」：
        # 这种块是忘填，一旦空着就永久退出 check_doc_conflict 的比对，
        # 而且没有任何报错——冲突检测少一份证据，结论却照常输出。
        # 召回有限：正文用简称（「亮度」而不是「光源亮度设定」）抓不到，见输出说明。
        "desc": "正文提到参数名却没填 params（忘了填就永久退出冲突检测）",
        # 空对象用 jsonb_build_object() 表达，不写 '{}'::jsonb——那个花括号会被
        # 下面的 .format(**tables) 当成占位符，报 Replacement index out of range。
        "sql": """WITH keys AS (
                      SELECT DISTINCT jsonb_object_keys(params) AS k
                      FROM {chunks}
                      WHERE params IS NOT NULL AND params <> jsonb_build_object()
                  )
                  SELECT c.chunk_uid, c.doc_type, c.section, k.k AS mentioned_param
                  FROM {chunks} c
                  JOIN keys k ON position(k.k IN c.content) > 0
                  WHERE c.params IS NULL OR c.params = jsonb_build_object()""",
    },
    # ---------- A 类：pg 源由 DB 保证，价值在换源之后 ----------
    {
        "id": "A1", "kind": "A", "owner": "误判日志",
        "desc": "日志的 device_id 必须存在于设备档案（pg 上由 FK 保证）",
        "sql": """SELECT DISTINCT d.device_id FROM {defect_logs} d
                  LEFT JOIN {devices} x ON x.device_id = d.device_id
                  WHERE x.device_id IS NULL""",
    },
    {
        "id": "A2", "kind": "A", "owner": "标定记录",
        "desc": "标定结论只能是 通过/告警/失败（pg 上由 CHECK 保证）",
        "sql": "SELECT id, result FROM {calibrations} WHERE result NOT IN ('通过','告警','失败')",
    },
    {
        "id": "A3", "kind": "A", "owner": "工单",
        "desc": "同一幂等键同时只能有一张未关闭的单（pg 上由唯一索引保证）",
        "sql": f"""SELECT idempotency_key, count(*) AS n FROM {{work_orders}}
                  WHERE status NOT IN ({sql_in_list(closed_states())})
                  GROUP BY 1 HAVING count(*) > 1""",
    },
    {
        "id": "A4", "kind": "A", "owner": "误判日志",
        "desc": "verdict 只能是 OK/NG（pg 上由 CHECK 保证）",
        "sql": "SELECT id, verdict FROM {defect_logs} WHERE verdict NOT IN ('OK','NG')",
    },
]

DEFAULT_TABLES = {
    "devices": "devices",
    "defect_logs": "defect_logs",
    "calibrations": "calibrations",
    "light_usage": "light_usage",
    "work_orders": "work_orders",
    "alarm_events": "alarm_events",
    "chunks": "device_manual_chunks",
}

NONEMPTY_TABLES = [
    "devices", "defect_logs", "alarms", "alarm_events",
    "calibrations", "light_usage", "light_brightness_history", "work_orders",
]

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def select_assertions(tables: dict):
    """只保留「引用的表都在 tables 里」的断言，其余明确跳过而不是静默不跑。

    静默跳过最危险：报告上看起来「全绿」，其实一半没检查。
    """
    usable, skipped = [], []
    for item in ASSERTIONS:
        need = set(_PLACEHOLDER.findall(item["sql"]))
        if need <= set(tables):
            usable.append(dict(item, sql=item["sql"].format(**tables)))
        else:
            skipped.append((item["id"], sorted(need - set(tables))))
    return usable, skipped


def fmt_rows(rows: list) -> str:
    if not rows:
        return ""
    shown = []
    for r in rows[:3]:
        shown.append("{" + ", ".join(f"{k}={v}" for k, v in r.items()) + "}")
    more = "" if len(rows) <= 3 else f" …共 {len(rows)} 行"
    return " / ".join(shown) + more


def quarantine_report(dsn: str, table: str = "stg_quarantine"):
    """隔离区报告：返回 [(reason, 条数, 最近时间)]，表不存在返回 None。

    隔离区不该有数据。有，就说明有行被挡在主表外——它不报错、不影响任何查询，
    也不会出现在任何业务统计里，是「安静地错」的典型。
    所以它不能只由装载脚本打印一行，必须由检查脚本主动喊出来。
    """
    try:
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT reason, count(*) AS n, max(seen_at) AS latest "
                    f"FROM {table} GROUP BY reason ORDER BY n DESC"
                )
                return cur.fetchall()
    except Exception:
        return None


def quarantine_rows(dsn: str, table: str = "stg_quarantine"):
    """逐行取隔离区，用来按身份（src_table, row_id）比对注册表。

    和 quarantine_report 的分工：那个按理由聚合、给终端读；这个要身份，因为
    「这一行是不是登记过的那一行」只能按身份判，按条数判就等于「有 1 条所以放行」。

    2026-12-11 多取一列 `payload`：隔离行的**原样内容**只有这里有。自动诊断要
    落到一台设备，而它不能自己来查——隔离区在 `fde_sandbox`，诊断的 conn 指向
    `fde_client`；主键又是 `(src_table, row_id)` 复合的，读侧 `_pk_of` 只认单列。
    所以这条行必须由产出方搬过去（`--json` 的 `quarantine.samples`），读侧不跨库。
    多取一列不改变任何判定：`judge_quarantine` 只按 `src_table`/`row_id` 比身份，
    终端也只打印这两列。

    表不存在 / 连不上 → None。调用方必须把「没有这张表」和「表是空的」分开说。
    """
    try:
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT src_table, row_id, reason, payload, seen_at "
                    f"FROM {table} ORDER BY seen_at DESC"
                )
                return cur.fetchall()
    except Exception:
        return None


def quarantine_samples(rows, per_reason: int = 1) -> dict:
    """按 reason 各带 `per_reason` 条**原始行**出去，给读侧定位设备用。

    只搬行，不解析：设备号在哪一列、是不是形状合法、在不在主数据——全是
    `app/autodiag/sample.py` 的事。这里顺手抽一次就是两份真相，改一处漏一处。
    """
    out: dict[str, list[dict]] = {}
    for r in rows or []:
        reason = str(r.get("reason") or "")
        if not reason:
            continue
        bucket = out.setdefault(reason, [])
        if len(bucket) >= per_reason:
            continue
        payload = r.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = None
        if not isinstance(payload, dict):
            continue
        bucket.append({
            "src_table": r.get("src_table"),
            "row_id": r.get("row_id"),
            "payload": payload,
        })
    return {k: v for k, v in out.items() if v}


# 隔离区允许存在的行必须来自注册表 eval/quarantine_fixtures.json。规则逐条都有理由：
#   - 只登记「另一条闸自己造、且那条闸每轮都在断言它」的行。本项目只有一种：
#     check_sync 增量节重放代码常量 INC_BASE 里的 id=4（ts 写成 2027-01-01），被装载器
#     挡进隔离区。它证明的是「未来时间不进主表、也不参与水位」（app/ds/incremental.py 的
#     B4）。注意：不是 data_health「隔离区比上次多就红」的输入——那条的输入是第 [11] 步的
#     QUARANTINE_PROBE（id=9030），见 scripts/check_sync.py:650 与 :740-755。
#     把它删干净会让 B4 失去输入；把它留着又会让本节永远红。所以既不删也不无条件放行，
#     改成「按身份登记」。
#   - 每条必须写 why（谁造的、证明什么）和 due（到期日）。到期即红：不续期就删登记，
#     或者改掉造它的那行常量。白名单不带到期日，三年后没人敢动它。
#   - 登记了却不在表里：不红，只提示。那取决于另一条闸跑没跑过，不是本库的事实。
#   - 没有注册表 / 注册表坏掉 / 登记缺字段：一律退回严格模式（有行就红），
#     绝不退回放行——读不到证据的方向只能是更严，不能是更松。
QUARANTINE_FIXTURES = ROOT / "eval" / "quarantine_fixtures.json"


def load_quarantine_fixtures(path=None):
    """读注册夹具。文件不存在或解析失败 → None（调用方按严格模式办）。"""
    p = Path(path) if path else QUARANTINE_FIXTURES
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    entries = doc.get("entries") if isinstance(doc, dict) else None
    return entries if isinstance(entries, list) else None


# 样本里故意留下的脏值：登记在 eval/value_claims.json，由 S5 值域判据按行认领（D-91）。
# 与上面那份的分工写清楚，免得两处混成一个白名单：
#   - quarantine_fixtures.json 管「库里 stg_quarantine 上那条隔离行」，data_contract 节按身份认领；
#   - value_claims.json 管「样本文件里那几行故意脏的值」，value_domain 的 range/future 按行认领。
# 读不到 → 传 None 给 analyze()，那里按严格办（每一行都红）：读不到证据的方向只能是更严。
VALUE_CLAIMS = ROOT / "eval" / "value_claims.json"


def load_value_claims(path=None):
    """读行级认领。文件不存在或解析失败 → None（调用方按严格办）。"""
    p = Path(path) if path else VALUE_CLAIMS
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    entries = doc.get("entries") if isinstance(doc, dict) else None
    return entries if isinstance(entries, list) else None


def judge_quarantine(rows, fixtures, today):
    """把隔离区的行和登记过的身份对起来。纯函数，不碰库，单独好测。

    rows / fixtures 里的身份一律按字符串比（库给 int、JSON 给 int 都没关系）。

    返回：
      unregistered  表里没登记的行走（红）
      allowed       表里且登记有效、未过期的行（放行）
      missing       登记有效但表里没有（不红，只提示）
      expired       [(登记, 过期天数)]（红：过期不续就是藏）
      invalid       缺 why / 缺 due / 缺身份 / due 不是日期的登记（红）
      strict        没有可用的注册表（红：有行就红）
    """
    rows = list(rows or [])
    if fixtures is None:
        return {"unregistered": rows, "allowed": [], "missing": [],
                "expired": [], "invalid": [], "strict": True}

    if not isinstance(today, date):
        today = date.fromisoformat(str(today))

    def _key(obj):
        return (str(obj.get("src_table")), str(obj.get("row_id")))

    by_key = {_key(r): r for r in rows}
    allowed, missing, expired, invalid = [], [], [], []
    valid_keys = set()

    for e in fixtures:
        if not isinstance(e, dict):
            invalid.append({"raw": e, "why": "登记不是对象"})
            continue
        why = str(e.get("why") or "").strip()
        due = str(e.get("due") or "").strip()
        if not why or not due or not e.get("src_table") or e.get("row_id") in (None, ""):
            invalid.append({"raw": e, "why": "缺 why / due / 身份"})
            continue
        try:
            due_d = date.fromisoformat(due)
        except ValueError:
            invalid.append({"raw": e, "why": f"due 不是日期：{due}"})
            continue
        key = _key(e)
        if due_d < today:
            expired.append((e, (today - due_d).days))
            continue
        valid_keys.add(key)
        if key in by_key:
            allowed.append((by_key[key], e))
        else:
            missing.append(e)

    unregistered = [r for r in rows if _key(r) not in valid_keys]
    return {"unregistered": unregistered, "allowed": allowed, "missing": missing,
            "expired": expired, "invalid": invalid, "strict": False}


def run(dsn: str, tables: dict, nonempty: list, expect: str = "", verbose: bool = True,
        only=None, allow_missing=()):
    """跑断言，返回 (fails, a_fails, results)。供 CLI 和跨源矩阵共用。

    only 是一个断言编号集合，只为「单独验证某一条断言」服务；None 表示全跑。

    allow_missing 是「这里本来就缺这些表」的声明（staging 没有 chunks / work_orders）。
    没声明的缺表一律算失败：整条断言没跑 ≠ 这条断言通过。原来只写进 verbose 的
    一行「跳过 N 条」，非 verbose 的调用方（跨源矩阵）和退出码都看不到它。
    """
    usable, skipped = select_assertions(tables)
    if only:
        usable = [a for a in usable if a["id"] in only]
    allow = set(allow_missing or ())
    allow_all = "*" in allow  # 跨源矩阵只验它那两列，其余缺表本来就不适用
    results = []
    for sid, missing in skipped:
        if allow_all or set(missing) <= allow:
            # 声明过的缺表：允许跳过，但照样留一行记录，不让它彻底消失
            if verbose:
                print(f"{sid:<4} S  跳过（allow_missing 声明缺 {', '.join(missing)}）")
            continue
        results.append((f"{sid}(缺表)", "S", False,
                        [{"missing_tables": ", ".join(missing)}]))

    if verbose:
        print(f"目标库：{dsn.rsplit('/', 1)[-1]}   表：{', '.join(sorted(tables.values()))}")
        print(f"断言 {len(usable)} 条" + (f"，跳过 {len(skipped)} 条（缺表）" if skipped else ""))
        print()
        print(f"{'编号':<4} {'类':<2} {'检什么':<52} {'结果':<6} {'坏行'}")
        print("-" * 108)

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        for item in usable:
            try:
                cur.execute(item["sql"])
                rows = cur.fetchall()
            except psycopg.errors.UndefinedTable as exc:
                # 表或视图不存在：这条断言没跑，不是通过。只捕 UndefinedTable，
                # 别的异常照旧抛出去——把它当成「缺表」会把语法错也藏起来。
                # 不在这里中断：一崩就看不到后面还有几条同病。
                missing = str(exc).splitlines()[0][:80]
                # 一条断言失败后 PG 把整个事务标成 aborted，不清掉的话后面每条
                # 都会报 InFailedSqlTransaction——那会把「1 张表缺」放大成「全缺」。
                conn.rollback()
                results.append((f"{item['id']}(缺表)", item["kind"], False,
                                [{"missing": missing}]))
                if verbose:
                    print(f"{item['id']:<4} {item['kind']:<2} {item['desc'][:50]:<52} "
                          f"{'FAIL':<6} 缺表：{missing}")
                continue
            results.append((item["id"], item["kind"], not rows, rows))
            if verbose:
                status = "PASS" if not rows else "FAIL"
                print(f"{item['id']:<4} {item['kind']:<2} {item['desc'][:50]:<52} {status:<6} {fmt_rows(rows)}")

        empty_tables = []
        missing_tables = []
        if not only or "B11" in only:
            for table in nonempty:
                try:
                    cur.execute(f"SELECT count(*) AS n FROM {table}")
                except psycopg.errors.UndefinedTable as exc:
                    # 表不存在 ≠ 这条断言通过。原来这里 `continue` 让 B11 静默变绿，
                    # 而「表不存在」恰恰是它该报的事件：迁移没跑、表被改名、prefix 拼错。
                    missing_tables.append(f"{table}({type(exc).__name__})")
                    continue
                if cur.fetchone()["n"] == 0:
                    empty_tables.append(table)
            bad = bool(empty_tables) or bool(missing_tables)
            detail_row = {}
            if empty_tables:
                detail_row["empty_tables"] = ", ".join(empty_tables)
            if missing_tables:
                # 查不到的表单独列：它和「空表」是两种病，不能混成一句话
                detail_row["missing_tables"] = ", ".join(missing_tables)
            results.append(("B11", "B", not bad, [detail_row] if bad else []))
            if verbose:
                status = "PASS" if not bad else "FAIL"
                detail = ""
                if empty_tables:
                    detail += "空表:" + ", ".join(empty_tables)
                if missing_tables:
                    detail += ("  " if detail else "") + "查不到:" + ", ".join(missing_tables)
                print(f"B11  B  {'每张业务表都要有数据（空表会冒充「没有异常」）':<52} {status:<6} {detail}")

    fails = [rid for rid, _, ok, _ in results if not ok]
    a_fails = [rid for rid, kind, ok, _ in results if not ok and kind == "A"]
    return fails, a_fails, results


def main_data_contract(argv=None) -> int:
    dsn = DEFAULT_DSN_data_contract
    expect = ""
    prefix = ""
    allow_q = False
    only = None
    json_out = ""
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--dsn="):
            dsn = arg.split("=", 1)[1]
        elif arg.startswith("--expect="):
            expect = arg.split("=", 1)[1]
        elif arg.startswith("--prefix="):
            prefix = arg.split("=", 1)[1]
        elif arg.startswith("--only="):
            only = {x.strip().upper() for x in arg.split("=", 1)[1].split(",") if x.strip()}
        elif arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        elif arg == "--allow-quarantine":
            allow_q = True

    if prefix:
        # staging 模式没有手册片段表，把它排除掉让 B12 明确跳过，而不是拼出一个不存在的表名去查
        tables = {k: prefix + v for k, v in DEFAULT_TABLES.items() if k != "chunks"}
    else:
        tables = dict(DEFAULT_TABLES)
    nonempty = [prefix + t for t in NONEMPTY_TABLES] if prefix else NONEMPTY_TABLES

    # staging 模式（--prefix）本来就缺 chunks（手册片段）与 work_orders（已知欠账），
    # 相关的 B12 / B9 允许跳过；其余缺表一律算红。
    allow_missing = ("chunks", "work_orders") if prefix else ()
    fails, a_fails, results = run(dsn, tables, nonempty, expect, only=only,
                                  allow_missing=allow_missing)

    print("-" * 108)
    print(f"断言 {len(results)} 条：PASS {len(results) - len(fails)} / FAIL {len(fails)}")
    skips = [rid for rid, _, ok, _ in results if not ok and str(rid).endswith("(缺表)")]
    if skips:
        print(f"※ 其中 {len(skips)} 条是「缺表没跑」：{', '.join(skips)}——没跑不等于通过")
    print("※ A 类在 pg 源上由数据库约束保证；换源（staging / CSV / 外部库）后才是主要防线。")

    q = None
    q_judge = None
    q_fail = False
    # 提前绑定：`q` 非 None 但为空（表在、没行）时不会走下面那句赋值，
    # 而落盘那段要用 `rows`。原来它靠「只在 else 分支里用」活着，加 samples 就破了。
    rows: list = []
    if only:
        # 只验某一条断言时不查隔离区：否则「隔离区有 1 条造出来的脏行」
        # 会让 B12 的结果根本看不到，退出码也不是 B12 的结论。
        print("隔离区：本次只验指定断言，跳过")
    else:
        q = quarantine_report(dsn)
        if q is None:
            print("隔离区：这张库里没有 stg_quarantine（该场景不涉及增量装载）")
        elif not q:
            print("隔离区：空")
        else:
            rows = quarantine_rows(dsn) or []
            total = sum(r["n"] for r in q)
            print(f"隔离区：{total} 条未进主表")
            for r in q:
                print(f"  - {r['reason']}：{r['n']} 条，最近 {r['latest']}")

            # 逐条按身份认领：登记过的行放行并写明是谁造的，没登记的行才红。
            # 「有 1 条所以放行」是白名单最坏的样子，这里只认 (src_table, row_id)。
            q_judge = judge_quarantine(rows, load_quarantine_fixtures(), date.today())
            if q_judge["strict"]:
                print("  没有可用的 eval/quarantine_fixtures.json：按严格模式办，有行就红")
            for row, e in q_judge["allowed"]:
                print(f"  · 已登记：{row['src_table']}#{row['row_id']}"
                      f"（{row['reason']}），到期 {e['due']}")
                print(f"    理由：{e['why']}")
            for e in q_judge["missing"]:
                print(f"  ※ 登记了但表里没有：{e['src_table']}#{e['row_id']}"
                      "——造它的那条闸还没跑过，不算本库的问题")
            if q_judge["unregistered"] and not allow_q:
                print(f"  [FAIL] {len(q_judge['unregistered'])} 条没登记的行走：")
                for row in q_judge["unregistered"][:10]:
                    print(f"    - {row['src_table']}#{row['row_id']}（{row['reason']}）")
            for e, days in q_judge["expired"]:
                print(f"  [FAIL] 登记已过期 {days} 天：{e['src_table']}#{e['row_id']}"
                      f"（due {e['due']}）——续期就改 due 并写清凭什么，"
                      "不续就删登记或换掉造它的那行")
            for e in q_judge["invalid"]:
                print(f"  [FAIL] 无效登记（{e.get('why')}）：{e.get('raw')}")
            if allow_q:
                print("  （--allow-quarantine 已放行：测试场景故意造的脏行）")
            else:
                q_fail = bool(q_judge["unregistered"] or q_judge["expired"]
                              or q_judge["invalid"])

    # 结构化落盘（G6）：让评测报告能把「这轮数据是干净的」写成可引用的证据，
    # 而不是只活在终端输出里、翻不回来。只写库名不写完整 DSN，避免密码进报告。
    if json_out:
        q_detail = None
        if q is not None:
            q_detail = {
                "rows": sum(r["n"] for r in q),
                "reasons": {r["reason"]: r["n"] for r in q},
            }
            if q_judge is not None:
                q_detail["registered"] = len(q_judge["allowed"])
                q_detail["unregistered"] = len(q_judge["unregistered"])
                q_detail["expired"] = len(q_judge["expired"])
                q_detail["strict_mode"] = q_judge["strict"]
            # 谁产出谁搬行（K-9 的范式，换成隔离区这个载体）：读侧要定位到设备，
            # 但它既不该跨库、也拿不到复合主键。写侧手上就有行，搬一条 per reason。
            q_detail["samples"] = quarantine_samples(rows)
        payload = {
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "db": dsn.rsplit("/", 1)[-1],
            "expect": expect,
            "prefix": prefix,
            "total": len(results),
            "pass": len(results) - len(fails),
            "fail": fails,
            "quarantine": q_detail,
            "status": "ok" if (not fails and not q_fail) else "fail",
        }
        Path(json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"JSON 已写入 {json_out}")

    # 没指定 --expect 时，任何一条红都该让退出码非零。
    # 原来的判断只覆盖了 --expect=clean/dirty 两种，于是「不带参数直接跑」
    # 会在断言红着的情况下返回 0——CI 里等于永远绿。
    if not expect and fails:
        print(f"\n[FAIL] {len(fails)} 条断言红：{', '.join(fails)}")
        return 1
    if expect == "clean" and fails:
        print(f"\n[FAIL] 期望全绿，实际 {len(fails)} 条红：{', '.join(fails)}")
        return 1
    if expect == "dirty" and not fails:
        print("\n[FAIL] 期望抓出脏行，一条都没抓到——断言本身有问题")
        return 1
    if a_fails and not prefix:
        print(f"\n[FAIL] A 类断言在 pg 源上不该红：{', '.join(a_fails)}")
        return 1
    if q_fail:
        print("\n[FAIL] 隔离区里有没人认领的行（或登记已过期、登记无效）：它被挡在主表外，"
              "不报错、不进任何统计，等于把脏数据藏起来了")
        return 1
    print("\n[OK]")
    return 0

# ============================================================================
# 节 source_schema：源端漂移判据：登记的列还在不在，新加的列是不是我们该收的。
# （原 scripts/check_source_schema.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么需要它：我方两条漂移判据（CONTENT_COLS / FACT_KEYS）读的都是我方表，
#   源端加一列我们永远看不见。这里把观测面挪到源端本身。
#
#   四条判据：
#     S1 源端漂移   登记的列 vs 现在的列：加、删、改类型、改必填，逐项列
#     S2 未消费列   源有、但我们没消费 —— **黄不是红**，这是「有意识忽略」清单
#     S3 破坏性     主键/游标列消失、新增必填列 —— 拒跑
#     S4 未声明改名 一加一减且不在 renames 里 —— 拒，不猜「看着像」
#
#   用法：
#       python scripts/check_source_schema.py                      # 默认 client_a 的全部已登记表
#       python scripts/check_source_schema.py --table=devices
#       python scripts/check_source_schema.py --source=<另一份 CSV>  # 反例探针，不动原文件
#       python scripts/check_source_schema.py --json=eval/source_schema.json
#       python scripts/check_source_schema.py --no-record             # 只跑不落台账
#
#   台账口径（2026-11-27 补）：`red_count` 是**漂移项数**（加列/删列/改类型/改必填/疑似改名，
#   一表一项），不是行数；`status` 只要有表 `exit>=1` 就是 `fail`（S3 拒跑也算 fail）。
#
#   为什么以前页面写「未跑」：这个脚本原来**不落台账**，跑到绿也没人知道跑过。
#   判据没台账 = 在中控台上等于不存在，和它红不红无关。
# ============================================================================

"""源端漂移判据：登记的列还在不在，新加的列是不是我们该收的。

为什么需要它：我方两条漂移判据（CONTENT_COLS / FACT_KEYS）读的都是我方表，
源端加一列我们永远看不见。这里把观测面挪到源端本身。

四条判据：
  S1 源端漂移   登记的列 vs 现在的列：加、删、改类型、改必填，逐项列
  S2 未消费列   源有、但我们没消费 —— **黄不是红**，这是「有意识忽略」清单
  S3 破坏性     主键/游标列消失、新增必填列 —— 拒跑
  S4 未声明改名 一加一减且不在 renames 里 —— 拒，不猜「看着像」

用法：
    python scripts/check_source_schema.py                      # 默认 client_a 的全部已登记表
    python scripts/check_source_schema.py --table=devices
    python scripts/check_source_schema.py --source=<另一份 CSV>  # 反例探针，不动原文件
    python scripts/check_source_schema.py --json=eval/source_schema.json
    python scripts/check_source_schema.py --no-record             # 只跑不落台账

台账口径（2026-11-27 补）：`red_count` 是**漂移项数**（加列/删列/改类型/改必填/疑似改名，
一表一项），不是行数；`status` 只要有表 `exit>=1` 就是 `fail`（S3 拒跑也算 fail）。

为什么以前页面写「未跑」：这个脚本原来**不落台账**，跑到绿也没人知道跑过。
判据没台账 = 在中控台上等于不存在，和它红不红无关。
"""





CHECK_ID_source_schema = "source_schema"

DEFAULT_DSN_source_schema = admin(db="fde_sandbox")


def mapping_consumed(client: str, table: str) -> list:
    """映射里 `from` 指向的源列 = 我们真正读的列。没配映射就返回空（S2 会全亮，属正常）。"""
    p = ROOT / "data" / "mapping" / f"{client}.json"
    if not p.exists():
        return []
    spec = json.loads(p.read_text(encoding="utf-8"))
    fields = ((spec.get("tables") or {}).get(table) or {}).get("fields") or {}
    return [cfg.get("from", target) for target, cfg in fields.items()]


def resolve_target(reg: dict, db_table: str | None) -> tuple[str, str]:
    """登记里的 source_path 可能长这样：`postgresql://.../fde_client (public.md_device)`。

    括号里才是 schema 和表名；前面的连接串只说明"这份登记是连哪个库读出来的"。
    """
    raw = db_table or reg["source_path"]
    m = re.search(r"\(([^)]+)\)", raw)
    if m:
        raw = m.group(1).strip()
    if "." in raw:
        schema, table = raw.split(".", 1)
        return schema, table
    return "public", raw


def observe(reg: dict, source: str | None, db_table: str | None, dsn: str | None = None) -> tuple[dict, str]:
    via = "db" if db_table else (reg.get("observed_via") or "csv_header")
    if via == "csv_header":
        src = Path(source) if source else ROOT / reg["source_path"]
        return ss.observe_csv_header(src), f"csv_header({src.name})"
    if via in ("db", "db_metadata"):
        # db_metadata 与 db 是同一条路：都问 information_schema。分开命名只是把信号来源记清楚。
        import psycopg
        schema, target = resolve_target(reg, db_table)
        with psycopg.connect(dsn or DEFAULT_DSN_source_schema) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (schema, target),
            )
            rows = cur.fetchall()
        if not rows:
            raise RuntimeError(f"库里没有表 {schema}.{target}（先建表再观测）")
        return ss.parse_information_schema(rows), f"information_schema({schema}.{target})"
    raise RuntimeError(f"不认识的 observed_via：{via}")


def check_one(client: str, table: str, source: str | None, db_table: str | None,
              dsn: str | None = None) -> dict:
    reg = ss.load(client, table)
    observed, via_label = observe(reg, source, db_table, dsn)
    diffres = ss.diff(reg, observed)
    diffres["observed"] = observed
    breaks = ss.breaking(diffres, reg)
    not_used = ss.unconsumed(observed, mapping_consumed(client, table))
    red = (not diffres["clean"]) or bool(diffres["rename_suspect"])
    return {
        "client": client,
        "table": table,
        "observed_via": via_label,
        "registered_at": reg.get("observed_at"),
        "s1_drift": {k: diffres[k] for k in
                     ("added", "removed", "type_changed", "type_unchecked",
                      "required_changed", "renamed", "rename_suspect")},
        "s2_unconsumed": not_used,
        "s3_breaking": breaks,
        "status": "fail" if (breaks or red) else "ok",
        "exit": 3 if breaks else (1 if red else 0),
    }


def main_source_schema(argv: list) -> int:
    client = "client_a"
    only_table = ""
    source = ""
    db_table = ""
    json_out = ""
    dsn = ""
    record_run = True
    for a in argv:
        if a.startswith("--client="):
            client = a.split("=", 1)[1]
        elif a.startswith("--table="):
            only_table = a.split("=", 1)[1]
        elif a.startswith("--source="):
            source = a.split("=", 1)[1]
        elif a.startswith("--db-table="):
            db_table = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    reg_dir = ss.REGISTRY_DIR
    # 文件名是 <client>_<table>.json，而 client 名里本身带下划线（client_a），
    # 所以只能按前缀长度切，不能用 split("_")。
    tables = sorted(
        p.stem[len(client) + 1:] for p in reg_dir.glob(f"{client}_*.json")
    ) if reg_dir.exists() else []
    if only_table and only_table != "all":
        tables = [only_table] if only_table in tables else [only_table]

    results, worst = [], 0
    t0 = time.perf_counter()
    for t in tables:
        r = check_one(client, t, source or None, db_table or None, dsn or None)
        results.append(r)
        worst = max(worst, r["exit"])
        d = r["s1_drift"]
        head = "ok" if r["status"] == "ok" else "FAIL"
        print(f"[{head}] {client}/{t}  via={r['observed_via']}  登记于 {r['registered_at']}")
        if d["added"]:
            print(f"        S1 新增列 {d['added']} —— 我们没配映射的话，它进不来也不报错")
        if d["removed"]:
            print(f"        S1 消失列 {d['removed']} —— 若它是必填/主键，下面 S3 会拒跑")
        for tc in d["type_changed"]:
            print(f"        S1 类型变 {tc['column']}: {tc['was']} -> {tc['now']}")
        for rc in d["required_changed"]:
            print(f"        S1 必填变 {rc['column']}: {rc['was']} -> {rc['now']}")
        if d["type_unchecked"]:
            print(f"        S1 类型未观测 {len(d['type_unchecked'])} 列（表头给不出类型，不参与判定）")
        if r["s2_unconsumed"]:
            print(f"        S2 未消费 {r['s2_unconsumed']}（黄：给个「有意识忽略」的理由即可）")
        for b in r["s3_breaking"]:
            print(f"        S3 拒跑 {b}")
        if d["rename_suspect"] and not d["renamed"]:
            print(f"        S4 疑似改名（一加一减）：{d['rename_suspect']} —— 要改就往 renames 里声明")

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"client": client, "tables": results}, ensure_ascii=False,
                                  indent=2), encoding="utf-8")
        print(f"json -> {out}")

    # 落台账：红_count 是漂移项数，一表一项（行数在这里没有意义，源端比对的是列）
    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        drifted = [r for r in results if r["exit"] >= 1]
        # 逐项身份（K-20）：一表一列一项，键写 `表.列:漂移类`。`ids` 只到表级，
        # 「同一张表上周红 A 列、这周红 B 列」在表级看起来一模一样。
        keys = []
        for r in drifted:
            d, t = r["s1_drift"], r["table"]
            keys += [f"{t}.{c}:added" for c in d["added"]]
            keys += [f"{t}.{c}:removed" for c in d["removed"]]
            keys += [f"{t}.{x['column']}:type" for x in d["type_changed"]]
            keys += [f"{t}.{x['column']}:required" for x in d["required_changed"]]
            sus = d["rename_suspect"] or {}
            keys += [f"{t}.{c}:rename?" for c in
                     (sus.get("added") or []) + (sus.get("removed") or [])]
            keys += [f"{t}:breaking:{b}" for b in r["s3_breaking"]]
        # 漂移项数就是键的个数。原先这里写 `len(d["rename_suspect"])`——那是 dict 的
        # 键数（恒为 2：`added` / `removed`），「加了 3 列、减了 1 列」会被数成 2。
        # 一个数只有一个来源，才不会和逐项清单各说各话（K-20 顺手修的）。
        items = len(keys)
        ids = [f"{CHECK_ID_source_schema}#{client}/{r['table']}" for r in drifted]
        details = {
            "red_metric": "drift_items",
            "client": client,
            "tables": [r["table"] for r in results],
            "observed_via": sorted({r["observed_via"] for r in results}),
            "drifted_tables": [r["table"] for r in drifted],
            "ids": ids,
            **dsred.payload(keys),
        }
        status = "fail" if worst >= 1 else "ok"
        try:
            run_id = runlog.record(CHECK_ID_source_schema, status, items, duration_ms,
                                   dataset=f"{client} 源端样本（表头观测，不连客户库）",
                                   details=details)
            print(f"运行台账 → run_id={run_id}（{status}，漂移项 {items}，{duration_ms} ms）")
        except Exception as e:
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return worst

# ============================================================================
# 节 source_values：源端值域抽查（S5）：列名类型都对，值的意思变了。
# （原 scripts/check_source_values.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   S1 只看得到「列还在不在」。量纲从百分制改成小数、日期格式换一版、枚举多一个值、
#   必填列开始给空——这些一个字段都没改，S1 全绿，但结论会静默全错。
#
#   三档：
#     exit 3  量纲跳变 / 日期格式整体改 / 全部不可解析 —— 基准变了，拒跑
#     exit 1  超范围 / 部分不可解析 —— 可能是新边界，先看，人来决定
#     exit 0  枚举扩值 / 空值率 / 声明允许的空 —— 清单，理由写进登记
#
#   用法：
#       python scripts/check_source_values.py
#       python scripts/check_source_values.py --table=defect_logs --source=<另一份 CSV> --limit=50
#       python scripts/check_source_values.py --client=client_mes \
#           --dsn=postgresql://<用户>:<口令>@localhost:5432/fde_client
#       python scripts/check_source_values.py --json=eval/source_values.json
# ============================================================================

"""源端值域抽查（S5）：列名类型都对，值的意思变了。

S1 只看得到「列还在不在」。量纲从百分制改成小数、日期格式换一版、枚举多一个值、
必填列开始给空——这些一个字段都没改，S1 全绿，但结论会静默全错。

三档：
  exit 3  量纲跳变 / 日期格式整体改 / 全部不可解析 —— 基准变了，拒跑
  exit 1  超范围 / 部分不可解析 —— 可能是新边界，先看，人来决定
  exit 0  枚举扩值 / 空值率 / 声明允许的空 —— 清单，理由写进登记

用法：
    python scripts/check_source_values.py
    python scripts/check_source_values.py --table=defect_logs --source=<另一份 CSV> --limit=50
    python scripts/check_source_values.py --client=client_mes \\
        --dsn=postgresql://<用户>:<口令>@localhost:5432/fde_client
    python scripts/check_source_values.py --json=eval/source_values.json
"""






# 表级档位 → 屏幕上那个方括号标签（K-17，2026-12-12）。**只此一张表**：
# 原来这里写的是 `{0: "ok" if not r["findings"] else "warn"}`，即按 findings「有没有」又算了一遍，
# 与 payload 里的 `r["status"]` 各算一遍——同一张表「屏幕是 warn、JSON 是 skipped」。
# 两把尺子判同一件事，必有一天只改一把。现在标签只读 `r["status"]`，值不认识就 KeyError（宁可炸，
# 也不让新档位悄悄顶着旧标签出场）。
# 词面区别是有意的：`warn` 保留英文小写表示「有值越线但没到红」，`skipped` 印成 `skip` 免得
# 跟旁边那行「warn」混成一个词；`breaking` 印成 `FAIL-拒跑` 是因为它伴随 exit=3。
# 失效条件：若哪天 status 改成不止这五个值，这里必须同步——`tests/test_value_domain.py`
# 里有一条断言两张表的值集合相等，不同步会直接红。
TABLE_TAG = {"breaking": "FAIL-拒跑", "red": "FAIL", "warn": "warn",
             "skipped": "skip", "ok": "ok"}


def main_source_values(argv: list) -> int:
    client, only_table, source, json_out, dsn = "client_a", "", "", "", ""
    limit = vd.DEFAULT_LIMIT
    no_profile = False
    for a in argv:
        if a.startswith("--client="):
            client = a.split("=", 1)[1]
        elif a.startswith("--table="):
            only_table = a.split("=", 1)[1]
        elif a.startswith("--source="):
            source = a.split("=", 1)[1]
        elif a.startswith("--limit="):
            limit = int(a.split("=", 1)[1])
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a == "--no-profile":
            no_profile = True

    reg_dir = ss.REGISTRY_DIR
    tables = sorted(p.stem[len(client) + 1:] for p in reg_dir.glob(f"{client}_*.json"))
    if only_table:
        tables = [only_table]

    results, worst = [], 0
    # 行级认领只对**同一条语料**成立：`--source` 是探头文件（另一份语料，行号对不上真样本），
    # 拿真样本的认领去豁免探头里的行，等于给探针开后门。与 `profile.usable` 同一条理由。
    claims = None if source else load_value_claims()
    for t in tables:
        dataset = f"{client}/{t}"
        # 探头文件（--source）与库里的基线是**两份不同的语料**，比出来的"变化"必然是假的：
        # 11-25 那次 `b_consistent` 假红就是这么来的（拿客户脏样本比库里干净数据）。
        # `--no-profile` 同理：**读和写要一起关**（只关一半时屏幕上还印着「基线 …」，旗子却写着 no-profile）。
        use_profile = profile.usable(no_profile, bool(source))
        prev = profile.load_latest(dataset) if use_profile else None
        r = vd.analyze(client, t, source or None, limit, dsn or None, prev=prev,
                       claims=claims)
        results.append(r)
        worst = max(worst, r["exit"])
        tag = TABLE_TAG[r["status"]]
        print(f"[{tag}] {client}/{t}  rows={r['rows_scanned']}  列={r['domains_checked']}")
        # 基线有两种"没有"：从没跑过、和上次的列集合对不上。两种都要说出来，
        # 因为「这次没跟过去比」和「比过且没变化」在输出里必须长得不一样。
        base = r["profile"]["baseline"]
        if base["used"]:
            # run_at 是 ISO 串（见 `value_domain._iso`）：按字符取到分钟，不再用 %Y-%m-%d 格式符。
            print(f"        基线 上一次画像 {str(base.get('run_at') or '')[:16]}")
        elif not use_profile:
            why = "--source 探头文件不是同一条语料" if source else "--no-profile 关了（既没读历史也没落库）"
            print(f"        基线 未使用（{why}）——本轮只有绝对判据，漂移判据空转")
        else:
            why = {"no_baseline": "第一次跑，没有过去的自己",
                   "schema_changed": "列集合或类型变了，历史已断代"}.get(
                       base["reason"], base["reason"])
            print(f"        基线 未使用（{why}）——本轮只有绝对判据，漂移判据空转")
        # 分母要打在跑的人眼前，不能只躺在 --json-out 里（DOC-155）。
        # 只打「有跳过」的那几条：全量列出来会淹掉上面那行，而没跳过的判据本来就没什么要说。
        # 为什么逐条打而不是加总：`coverage` 判据的分母是「声明取值数」，`range` 的是「值数」，
        # 加起来会得出一个没有意义的数（44 + 200 说明不了任何事）。
        for c in r["coverage"]:
            if c["checked"] == c["considered"]:
                continue
            why = "，".join(f"{k}={v}" for k, v in c["skipped"].items() if v)
            print(f"        分母 {c['column']}.{c['check']} "
                  f"{c['checked']}/{c['considered']}" + (f"（{why}）" if why else ""))
        for f in r["findings"]:
            mark = {"breaking": "S5 拒跑", "red": "S5", "yellow": "S5 黄", "note": "S5 记"}[f["severity"]]
            print(f"        {mark} {f['column']}：{f['message']}"
                  + (f"  样本 {f['samples']}" if f["samples"] else ""))
        if r["rows_scanned"] >= limit:
            print(f"        注意：样本只抽了前 {limit} 行（--limit 可调），不是全表结论")

        # 这一次的画像就是下一次的「过去的自己」。关掉时读和写一起关（`profile.usable`），
        # 写失败只打 WARN：**观测缺一条不能把结论变绿，也不能假装写成功了**（同 runlog）。
        if use_profile:
            try:
                profile.save(r["profile"]["snapshot"], dataset, r["source"])
            except Exception as exc:            # noqa: BLE001 —— 任何原因都不许中断判定
                print(f"        [WARN] 画像没写进去（{type(exc).__name__}: {exc}）"
                      f"——下一次仍会报「没有基线」", file=sys.stderr)

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"client": client, "tables": results}, ensure_ascii=False,
                                  indent=2), encoding="utf-8")
        print(f"json -> {out}")
    return worst

# ============================================================================
# 节 ref_integrity：判据 M：跨表引用一致性（同一个编号在两张表里对不上，就没有人能 join）。
# （原 scripts/check_ref_integrity.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么补这一条
#   --------------
#   前三类（归属、字段、隔离区）与报警闭环都在看「一张表内部对不对」。客户真正会踩的
#   另一种坑是**跨表**：缺陷记录说设备是 `CX-999`，主数据里根本没有这台机器——单看
#   `biz_defect_record` 每一列都"填了"，join 一次才发现指向的是一个不存在的东西。
#
#   判什么、不判什么（这一条的重点在"不判"）
#   --------------------------------------
#   **判**（有唯一事实、对不上就是脏）：见 `REFS`
#   - 缺陷记录 `equip_no` → `md_device.equip_no`（设备编号是客户自己的编码，没有第二套叫法）
#   - 维修单 `rec_id` → 缺陷记录 `rec_id`（同一张库的主键引用）
#
#   **不判**（已经确认是两套叫法，字面对齐会造出假红）：见 `NOT_COMPARED`
#   - 工单 `station_no` → 主数据 `station_no`：工单写「1号工位」、主数据写「产线A-01」，
#     60 行**全部**对不上；这跟 T8 判过的「别名表兜底」是同一件事，映射要产线一起给，
#     后端不猜。
#   - 缺陷 `lot_no` → 检验批 `lot_no`：`B20260401` 与 `LOT-A-20260301-01` 两种编码，
#     302 行里 0 命中。
#   这两条被**显式写进台账的 `not_compared`**，附原因——比"默默不查"强：客户问
#   「为什么不查这个」时，判据自己写着答案。
#
#   编号格式 `defect_equip#9001` / `repair_defect#RO-...`：与其他判据同一套「前缀 + 定位键」，
#   以后若要进「常见问题目录」，在 `gov_issue_catalog.targets.prefixes` 里加上前缀即可，
#   明细页不用改。
#
#   用法：
#       python scripts/check_ref_integrity.py
#       python scripts/check_ref_integrity.py --no-record
#       python scripts/check_ref_integrity.py --dsn=...      # 换观测面
# ============================================================================

"""判据 M：跨表引用一致性（同一个编号在两张表里对不上，就没有人能 join）。

为什么补这一条
--------------
前三类（归属、字段、隔离区）与报警闭环都在看「一张表内部对不对」。客户真正会踩的
另一种坑是**跨表**：缺陷记录说设备是 `CX-999`，主数据里根本没有这台机器——单看
`biz_defect_record` 每一列都"填了"，join 一次才发现指向的是一个不存在的东西。

判什么、不判什么（这一条的重点在"不判"）
--------------------------------------
**判**（有唯一事实、对不上就是脏）：见 `REFS`
- 缺陷记录 `equip_no` → `md_device.equip_no`（设备编号是客户自己的编码，没有第二套叫法）
- 维修单 `rec_id` → 缺陷记录 `rec_id`（同一张库的主键引用）

**不判**（已经确认是两套叫法，字面对齐会造出假红）：见 `NOT_COMPARED`
- 工单 `station_no` → 主数据 `station_no`：工单写「1号工位」、主数据写「产线A-01」，
  60 行**全部**对不上；这跟 T8 判过的「别名表兜底」是同一件事，映射要产线一起给，
  后端不猜。
- 缺陷 `lot_no` → 检验批 `lot_no`：`B20260401` 与 `LOT-A-20260301-01` 两种编码，
  302 行里 0 命中。
这两条被**显式写进台账的 `not_compared`**，附原因——比"默默不查"强：客户问
「为什么不查这个」时，判据自己写着答案。

编号格式 `defect_equip#9001` / `repair_defect#RO-...`：与其他判据同一套「前缀 + 定位键」，
以后若要进「常见问题目录」，在 `gov_issue_catalog.targets.prefixes` 里加上前缀即可，
明细页不用改。

用法：
    python scripts/check_ref_integrity.py
    python scripts/check_ref_integrity.py --no-record
    python scripts/check_ref_integrity.py --dsn=...      # 换观测面
"""





CHECK_ID_ref_integrity = "ref_integrity"
# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_ref_integrity = runlog.RO_DSN

# 为什么业务区不建外键，只在这里比对
# ------------------------------------
# 全库 4 条外键全在治理区与主数据区（md_device→md_line、md_device→md_station、
# md_station→md_line、gov.approval→gov.change_request），`biz_*` 一条都没有。
# 这是分工，不是漏做：
#   - 主数据是「本来就该齐」的，缺一条属于配置错误，写不进去才是对的；
#   - 业务数据天生会先到（设备刚上线还没建档）、会重放（ETL 重跑），
#     外键会把合法流量挡在门外。
# 约束管「能不能写」，判据管「写进去了对不对」——这一层要的是后者。
#
# 现成方案不是没有：PG 的 ADD CONSTRAINT ... NOT VALID → 清存量 → VALIDATE
# 就是官方给大表加约束的标准路径，Rails / Django 都封装了。不用它是因为
# 它会把 `defect_equip#9001` 这类演示反例直接挡在门外——那条反例是资产，
# 挡住它，这条判据就永远绿，等于把「看得见的断点」换成「看不见的通过」。
# 详见 docs/20261211_154 的 A-6。
#
# 若将来真要加：先 NOT VALID，再决定 #9001 是清掉还是转成隔离区样本
# （K-12 那条路），最后 VALIDATE。顺序不能反，先 VALIDATE 会在存量孤儿上失败。
#
# (引用名, 子表, 子表列, 主表, 主表列, 定位键列)
REFS = [
    ("defect_equip", "biz_defect_record", "equip_no", "md_device", "equip_no", "rec_id"),
    ("repair_defect", "biz_repair_order", "rec_id", "biz_defect_record", "rec_id", "ro_no"),
]

# 不比对：已确认是两套叫法/两套编码，字面对齐只会造假红
NOT_COMPARED = [
    ("biz_work_order.station_no → md_station.station_no",
     "工单写「1号工位」、主数据写「产线A-01」，60 行全部对不上：两套叫法，映射要产线一起给，"
     "后端不猜（同 T8 判过的别名表兜底）"),
    ("biz_defect_record.lot_no → biz_inspection_lot.lot_no",
     "批次编码两套（B20260401 vs LOT-A-20260301-01），302 行里 0 命中：口径不同，不是脏"),
]


def judge_one(conn, name: str, child: str, col: str, parent: str, pcol: str, key: str) -> dict:
    sql = (
        f"SELECT count(*) AS total,"
        f" count(*) FILTER (WHERE {col} IS NULL) AS nulls,"
        f" count(*) FILTER (WHERE {col} IS NOT NULL AND {col}::text NOT IN"
        f"   (SELECT {pcol}::text FROM {parent})) AS orphans"
        f" FROM {child}"
    )
    stat = dict(conn.execute(sql).fetchone())
    ids = []
    locs = []
    if stat["orphans"]:
        rows = conn.execute(
            f"SELECT {key} AS k, {col} AS v FROM {child}"
            f" WHERE {col} IS NOT NULL AND {col}::text NOT IN (SELECT {pcol}::text FROM {parent})"
            f" ORDER BY {key}").fetchall()
        ids = [f"{name}#{r['k']}" for r in rows]
        # 行级定位（K-9）：`REFS` 的最后那列就是子表主键，已用 information_schema 核过
        # （biz_defect_record.rec_id、biz_repair_order.ro_no 都是 PK）。子表都在 public 下。
        # 这里不给 `pk` 加前缀：前缀是 `ids` 的事（跨运行比集合用），两个键一个语义就退回 K-9。
        locs = [{"table": f"public.{child}", "pk": str(r["k"])} for r in rows]
    return {"name": name, "left": f"{child}.{col}", "right": f"{parent}.{pcol}",
            "rows": stat["total"], "nulls": stat["nulls"], "orphans": stat["orphans"],
            "ids": ids, "locate": locs}


def main_ref_integrity(argv: list[str]) -> int:
    dsn, json_out, record_run = CLIENT_DSN_ref_integrity, None, True
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    t0 = time.perf_counter()
    try:
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            refs = [judge_one(conn, *spec) for spec in REFS]
    except Exception as e:
        print(f"[error] 取数失败（{dsn}）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    red_rows = sum(r["orphans"] for r in refs)
    total_ids = [i for r in refs for i in r["ids"]]
    print(f"观测面 {dsn.rsplit('/', 1)[-1]}，比对 {len(refs)} 条引用")
    for r in refs:
        tag = "FAIL" if r["orphans"] else "OK"
        extra = f"，编号 {r['ids'][:3]}" if r["ids"] else ""
        print(f"[{tag}] {r['name']:14s} {r['left']} → {r['right']}"
              f" 行 {r['rows']} · 空 {r['nulls']} · 孤儿 {r['orphans']}{extra}")
    for pair, why in NOT_COMPARED:
        print(f"[跳过] {pair} —— {why}")
    print(f"[{'FAIL' if red_rows else 'OK':4s}] 引用一致性：{red_rows} 行指向不存在的键")

    status = "fail" if red_rows else "ok"
    # `red_ids` 是覆盖闸认的字段名：观测员节要靠它比「红的是不是同一批」。
    # `ids` 是老字段，`runlog.details` 与体外读报告的人还在用；两份并存不合并——
    # 改字段名得同时动台账消费者，不属这一批。
    summary = {"dsn": dsn, "status": status, "red_rows": red_rows,
               "red_ids": total_ids, "ids": total_ids,
               # 行级定位（K-9）：`ids` 里 `defect_equip#9001` 的前缀是判据名，不能当表名；
               # `locate` 才是能 join 回去的那个（表 + 裸主键）。
               "locate": [x for r in refs for x in r["locate"]],
               "refs": [{k: v for k, v in r.items() if k not in ("ids", "locate")} for r in refs],
               "not_compared": [{"pair": p, "why": w} for p, w in NOT_COMPARED]}

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        details = {
            "red_metric": "orphan_rows",
            "refs": summary["refs"],
            "ids": total_ids,
            "locate": summary["locate"],
            "not_compared": [{"pair": p, "why": w} for p, w in NOT_COMPARED],
            # 逐项身份（K-20）：`ids` 本来就是孤儿行的稳定编号，直接复用。
            **dsred.payload(total_ids),
        }
        try:
            run_id = runlog.record(CHECK_ID_ref_integrity, status, red_rows, duration_ms,
                                   dataset=f"fde_client @ {dsn.rsplit('/', 1)[-1]}",
                                   details=details,
                                   dsn=(runlog.WRITE_DSN if dsn == CLIENT_DSN_ref_integrity else dsn))
            print(f"运行台账 → run_id={run_id}（{status}，孤儿 {red_rows} 行，{duration_ms} ms）")
        except Exception as e:
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if status == "ok" else 1

# ============================================================================
# 节 defect_fields：判据 K：缺陷表的行级字段面（越界 / 未来时间 / 空批次）。
# （原 scripts/check_defect_fields.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么现在补
#   ------------
#   缺陷页从 T10 起就把 5 行脏数据染了色——红=置信度越界、橙=未来时间、灰=批次空。
#   但 Python 侧**一条判据都没有**：颜色是页面自己判的，判据沉默了。这就是 DOC-60
#   「同一条规则写了四遍」的同一种病换了个页面：页面红了，治理结论里却什么都没发生，
#   一旦有人问「这 4 条判据在哪」，答案是「没有」。
#
#   顺带把「空批次」拆成两件事：NULL 与空串。R2 的「空串≠缺失≠0」在这里落地——
#   两者都红，但修复动作不同：NULL 查映射与源端（源端没给这一列），空串查录入。
#
#   判定时刻可注入
#   --------------
#   未来时间这条要拿「现在」比。页面取浏览器时钟、判据取库里时钟，两个钟各自走，
#   边界行就会随机对不上。所以两侧都接受 `--now`（页面是 opts.now），对账时喂同一个
#   字面时刻；默认用库里的 `now()`，因为「库里那一刻」才是数据该被判断的口径。
#
#   用法：
#       python scripts/check_defect_fields.py
#       python scripts/check_defect_fields.py --now=2026-11-26 23:00:00   # 指定判定时刻
#       python scripts/check_defect_fields.py --json=eval/defect_fields.json
#       python scripts/check_defect_fields.py --no-record                  # 只判不记账
#       python scripts/check_defect_fields.py --dsn=... --table=probe.df    # 换观测面（反例用）
# ============================================================================

"""判据 K：缺陷表的行级字段面（越界 / 未来时间 / 空批次）。

为什么现在补
------------
缺陷页从 T10 起就把 5 行脏数据染了色——红=置信度越界、橙=未来时间、灰=批次空。
但 Python 侧**一条判据都没有**：颜色是页面自己判的，判据沉默了。这就是 DOC-60
「同一条规则写了四遍」的同一种病换了个页面：页面红了，治理结论里却什么都没发生，
一旦有人问「这 4 条判据在哪」，答案是「没有」。

顺带把「空批次」拆成两件事：NULL 与空串。R2 的「空串≠缺失≠0」在这里落地——
两者都红，但修复动作不同：NULL 查映射与源端（源端没给这一列），空串查录入。

判定时刻可注入
--------------
未来时间这条要拿「现在」比。页面取浏览器时钟、判据取库里时钟，两个钟各自走，
边界行就会随机对不上。所以两侧都接受 `--now`（页面是 opts.now），对账时喂同一个
字面时刻；默认用库里的 `now()`，因为「库里那一刻」才是数据该被判断的口径。

用法：
    python scripts/check_defect_fields.py
    python scripts/check_defect_fields.py --now=2026-11-26 23:00:00   # 指定判定时刻
    python scripts/check_defect_fields.py --json=eval/defect_fields.json
    python scripts/check_defect_fields.py --no-record                  # 只判不记账
    python scripts/check_defect_fields.py --dsn=... --table=probe.df    # 换观测面（反例用）
"""





# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_defect_fields = runlog.RO_DSN
SPEC_PATH = ROOT / "data" / "mapping" / "field_rules.json"


def load_spec(path: Path = SPEC_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_rows_defect_fields(spec: dict, dsn: str, table: str) -> tuple[list[dict], str]:
    """取这一张表里规则读到的所有列 + 主键。`now` 用库里的，避免本机时钟漂。"""
    import psycopg
    from psycopg.rows import dict_row

    cols: list[str] = [spec["key"]]
    for r in (spec.get("rules") or {}).values():
        for c in r.get("reads") or []:
            if c not in cols:
                cols.append(c)
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(cols)} FROM {table}")
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT now()")
        db_now = cur.fetchone()["now"]
    return rows, db_now


def main_defect_fields(argv: list[str]) -> int:
    dsn, table, now, json_out = CLIENT_DSN_defect_fields, None, None, None
    record_run = True
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--table="):
            table = a.split("=", 1)[1]
        elif a.startswith("--now="):
            now = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    t0 = time.perf_counter()
    spec = load_spec()
    table = table or spec["table"]

    try:
        rows, db_now = load_rows_defect_fields(spec, dsn, table)
    except Exception as e:
        print(f"[error] 取数失败（{table} @ {dsn}）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    now = now or db_now.strftime("%Y-%m-%d %H:%M:%S")
    now_dt = datetime.fromisoformat(now.replace(" ", "T", 1))
    print(f"观测面 {table} @ {dsn.rsplit('/', 1)[-1]}，{len(rows)} 行")
    print(f"判定时刻 {now_dt.isoformat()}（{'注入' if argv and any(a.startswith('--now=') for a in argv) else '库内 now()'}）")

    results: dict[str, dict] = {}
    problems_all: list[str] = []
    ids_all: set[str] = set()
    for rule_id in (spec.get("rules") or {}):
        try:
            res = fc.run(rule_id, rows, spec, now)
        except Exception as e:
            print(f"[error] {rule_id} 跑挂了（这一条不算通过）：{type(e).__name__}: {e}", file=sys.stderr)
            results[rule_id] = {"ran": False, "status": "error", "checked": 0, "problems": [str(e)], "ids": []}
            problems_all.append(f"{rule_id}: {e}")
            continue
        results[rule_id] = res
        problems_all.extend(res["problems"])
        ids_all.update(res["ids"])
        tag = "fail" if res["status"] == "fail" else "ok"
        extra = ""
        if res.get("null_ids") or res.get("empty_ids"):
            extra = f"（NULL {len(res['null_ids'])} · 空串 {len(res['empty_ids'])}）"
        print(f"[{tag:7s}] {rule_id}：{len(res['ids'])}/{res['checked']} 行{extra}")
        for p in res["problems"]:
            print(f"          - {p}")

    red_rows = len(ids_all)
    status = "fail" if problems_all else "ok"
    summary = {
        "table": table,
        "rows": len(rows),
        "now": now_dt.isoformat(),
        "status": status,
        "red_rows": red_rows,
        "rules": results,
        "red_ids": sorted(ids_all, key=lambda s: (len(s), s)),
    }
    print(f"\n红 {red_rows} 行（一条行可同时踩多条规则，按编号去重）")

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        details = {
            "red_metric": "violating_rows",
            "rows": {k: len(v.get("ids") or []) for k, v in results.items()},
            "now_override": now if any(a.startswith("--now=") for a in argv) else None,
            "table": table,
            # 行编号入库：中控台按编号比集合，才能说出「新增 1 行、消失 3 行」
            "ids": summary["red_ids"],
            # 行级定位（K-9）：`ids` 本来就是这张表的裸主键，可以直接当 pk 用。
            "locate": [{"table": table, "pk": pk} for pk in summary["red_ids"]],
            # 逐项身份（K-20）：一行一个主键。K-15 的判据级差分在这里永远显示
            # 「持续」——上周红 A 行、这周红 B 行，行数一样，人看不出换行了。
            **dsred.payload(summary["red_ids"]),
        }
        try:
            run_id = runlog.record(
                "defect_fields", status, red_rows, duration_ms,
                dataset=f"fde_client @ {dsn.rsplit('/', 1)[-1]}:{table}",
                details=details,
                dsn=(runlog.WRITE_DSN if dsn == CLIENT_DSN_defect_fields else dsn),
            )
            print(f"运行台账 → run_id={run_id}（{status}，红 {red_rows} 行，{duration_ms} ms）")
        except Exception as e:  # 写不进去要说出来：观测缺一条，不能把结论变绿
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if status == "ok" else 1

# ============================================================================
# 节 station_contract：判据 I / J：工位契约与缺口认领。
# （原 scripts/check_station_contract.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   判据 I —— 明细表交不出工位就是违约
#   ------------------------------------
#   工单 60 张写「1号工位」，缺陷 302 行的 `work_station` 一列混着「产线A-01」与
#   「4号线」，主数据是「产线A-01」。以前的做法是拿 `md_device.work_station` 反推：
#   设备台账知道哪台设备在哪个工位。实测只对 20/60，40 张矛盾——WO-0002 写「2号工位」，
#   它那台 CX-102 却在产线A-01（第 1 工位）。用设备反推 = 拿另一条同样可疑的线去修
#   这条线，再把结果写成事实。
#
#   所以 I 只做两件事：查 `md_station` 字典、把交不出工位的行连同单号列出来。
#   `station_id` 优先；没有就要求 `prod_line` + 工位文本，靠 (line_no, seq) 唯一匹配。
#   匹配不到、匹配多条、文本里没有工位号——都判红，**不猜**。
#
#   判据 J —— 缺口要有主、有期
#   ---------------------------
#   红出来的东西不能只活在终端里。`data_contract.json` 的 `field_gaps` 把「缺什么、
#   谁补、什么时候补」登记下来：
#     未写责任方 / 未写到期日 / 已过期仍有违约  → 红
#     已认领、未过期、仍有违约                → 黄（提示，不判死）
#     违约归零                                → 自动闭合（不需要人签字说修好了）
#
#   判据 I 自己的完整性也在这里查：`md_station` 没有 station_id 列、id 不合 pattern、
#   id 重复、16 行变了——契约坏了，下游再对也没意义。
#
#   用法：
#       python scripts/check_station_contract.py
#       python scripts/check_station_contract.py --today=2026-12-10     # 验「过期转红」
#       python scripts/check_station_contract.py --json=eval/station_contract.json
#       python scripts/check_station_contract.py --skip-db              # 只查登记表自洽
# ============================================================================

"""判据 I / J：工位契约与缺口认领。

判据 I —— 明细表交不出工位就是违约
------------------------------------
工单 60 张写「1号工位」，缺陷 302 行的 `work_station` 一列混着「产线A-01」与
「4号线」，主数据是「产线A-01」。以前的做法是拿 `md_device.work_station` 反推：
设备台账知道哪台设备在哪个工位。实测只对 20/60，40 张矛盾——WO-0002 写「2号工位」，
它那台 CX-102 却在产线A-01（第 1 工位）。用设备反推 = 拿另一条同样可疑的线去修
这条线，再把结果写成事实。

所以 I 只做两件事：查 `md_station` 字典、把交不出工位的行连同单号列出来。
`station_id` 优先；没有就要求 `prod_line` + 工位文本，靠 (line_no, seq) 唯一匹配。
匹配不到、匹配多条、文本里没有工位号——都判红，**不猜**。

判据 J —— 缺口要有主、有期
---------------------------
红出来的东西不能只活在终端里。`data_contract.json` 的 `field_gaps` 把「缺什么、
谁补、什么时候补」登记下来：
  未写责任方 / 未写到期日 / 已过期仍有违约  → 红
  已认领、未过期、仍有违约                → 黄（提示，不判死）
  违约归零                                → 自动闭合（不需要人签字说修好了）

判据 I 自己的完整性也在这里查：`md_station` 没有 station_id 列、id 不合 pattern、
id 重复、16 行变了——契约坏了，下游再对也没意义。

用法：
    python scripts/check_station_contract.py
    python scripts/check_station_contract.py --today=2026-12-10     # 验「过期转红」
    python scripts/check_station_contract.py --json=eval/station_contract.json
    python scripts/check_station_contract.py --skip-db              # 只查登记表自洽
"""





# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_station_contract = runlog.RO_DSN


def load_tables(registry: dict, dsn: str = CLIENT_DSN_station_contract) -> tuple[dict[str, list[dict]], list[dict]]:
    """一次把主数据与各契约表取全。缺表就抛，让上面按「跳过」记，不当绿。"""
    import psycopg
    from psycopg.rows import dict_row

    key = registry["station_key"]
    tables: dict[str, list[dict]] = {}
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cols = ", ".join(
            [key["id_column"], key["business_code_column"], key["line_column"], key["seq_column"]]
        )
        cur.execute(f"SELECT {cols} FROM {key['master_table']} ORDER BY {key['id_column']}")
        master = [dict(r) for r in cur.fetchall()]

        for c in registry["contracts"]:
            cols = ", ".join([c["key_column"], c["field"], *c["alternatives"]])
            cur.execute(f"SELECT {cols} FROM {c['table']}")
            tables[c["id"]] = [dict(r) for r in cur.fetchall()]
    return tables, master


def check_registry(registry: dict) -> list[str]:
    """不连库也能查的：契约字段齐不齐、缺口指向的契约在不在、到期日格式对不对。"""
    problems: list[str] = []
    for c in registry.get("contracts") or []:
        for f in ("id", "table", "key_column", "field", "owner", "due", "parse_rule"):
            if not c.get(f):
                problems.append(f"契约 {c.get('id')!r} 缺字段 {f}：登记不完整就不能当契约用")
        try:
            date.fromisoformat(str(c.get("due")))
        except ValueError:
            problems.append(f"契约 {c.get('id')!r} 的 due 不是日期：{c.get('due')!r}")
    ids = {c.get("id") for c in registry.get("contracts") or []}
    for g in registry.get("field_gaps") or []:
        if g.get("contract") not in ids:
            problems.append(f"缺口 {g.get('id')!r} 指向未登记的契约 {g.get('contract')!r}")
        for f in ("id", "missing", "owner", "due"):
            if not g.get(f):
                problems.append(f"缺口 {g.get('id')!r} 缺字段 {f}")
        try:
            date.fromisoformat(str(g.get("due")))
        except ValueError:
            problems.append(f"缺口 {g.get('id')!r} 的 due 不是日期：{g.get('due')!r}")
    return problems


def _locate_of_contracts(contracts: list[dict] | None) -> list[dict]:
    """契约违约行 → 行级定位（K-9）：`{"table": "public.<表>", "pk": "<裸主键>"}`。

    三个决定，写在这里免得下次又被「顺手合并」：
    - 缺 `table` 的契约跳过。宁可少给一条，也不拼出一个 `public.None`——
      假主键比没有主键更坏，它会让读侧「恰好」匹配到别的行。
    - 表名一段式时补 `public.`，因为 `sample._TABLE_RE` 只认两段式；
      这是补全而不是猜：`public` 是本库唯一的业务 schema（见 5.11 的 search_path 那段）。
    - `pk` 不带上标识（`wo_station_identity#`）——那个前缀在 `details.ids` 里管比集合，
      两个键一个语义就退回 K-9。
    """
    out: list[dict] = []
    for c in contracts or []:
        t = c.get("table")
        if not t:
            continue
        if "." not in t:
            t = f"public.{t}"
        for k in c.get("keys") or []:
            out.append({"table": t, "pk": str(k)})
    return out


def main_station_contract(argv: list) -> int:
    json_out = ""
    skip_db = False
    record_run = True
    dsn = CLIENT_DSN_station_contract
    today = date.today()
    for a in argv:
        if a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--skip-db":
            skip_db = True
        elif a == "--no-record":
            record_run = False
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--today="):
            today = date.fromisoformat(a.split("=", 1)[1])

    t0 = time.perf_counter()

    registry = sc.load()
    checks: dict[str, dict] = {}

    reg_problems = check_registry(registry)
    checks["I0_registry_selfcheck"] = {
        "status": "fail" if reg_problems else "ok",
        "detail": reg_problems,
        "note": [] if not reg_problems else ["登记表本身不成立，后面的结论不作数"],
    }

    if skip_db:
        checks["I_station_contract"] = {"status": "skipped", "detail": ["--skip-db"]}
        checks["J_gap_claimed"] = {"status": "skipped", "detail": ["--skip-db"]}
        summary = {"checks": checks, "status": "fail" if reg_problems else "skipped", "today": today.isoformat()}
    else:
        tables, master = load_tables(registry, dsn)
        report = sc.audit(registry, tables, master, today=today)
        checks["I_station_contract"] = {
            "status": "fail" if any(c["violations"] for c in report["contracts"]) or sc.check_station_key(registry, master) else "ok",
            "detail": sc.check_station_key(registry, master)
            + [
                f"{c['id']}: 违约 {c['violations']}/{c['total']}，样例 {', '.join(map(str, c['samples']))}"
                for c in report["contracts"]
                if c["violations"]
            ],
            "note": [f"{c['id']}: {c['total']} 行全部按契约交得出工位" for c in report["contracts"] if not c["violations"]],
        }
        gap_states = {g["state"] for g in report["gaps"]}
        checks["J_gap_claimed"] = {
            "status": "fail" if "red" in gap_states else ("warn" if "warn" in gap_states else "ok"),
            "detail": [f"{g['id']} [{g['state']}] {g['note']}" for g in report["gaps"]],
            "note": [],
        }
        summary = {
            "today": today.isoformat(),
            "checks": checks,
            "contracts": report["contracts"],
            "gaps": report["gaps"],
            "station_rows": report["station_rows"],
            # `check_gate_coverage.red_ids_of` 只认 `red_ids`/`ids` 两个键，不认 `contracts[*].keys`；
            # 这一节要当观测员，就必须自己把「红的是哪几条」说成 `{契约}#{主键}`。
            # 与 `runlog.record(...)` 里那份 `ids` 同源同格式，两处不许漂。
            "red_ids": [f"{c['id']}#{k}" for c in report["contracts"] for k in (c.get("keys") or [])],
            "status": "fail" if report["problems"] or reg_problems else ("warn" if "warn" in gap_states else "ok"),
        }

    print(f"今天 {today.isoformat()}")
    for k, v in checks.items():
        print(f"[{v['status']:7s}] {k}")
        for d in v.get("detail") or []:
            print(f"          - {d}")
        for n in v.get("note") or []:
            print(f"          · {n}")

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        red_rows = sum(c["violations"] for c in summary.get("contracts") or [])
        details = {
            "red_metric": "violating_rows",
            "rows": {c["id"]: c["violations"] for c in summary.get("contracts") or []},
            # 行编号单独存：中控台要靠它比「哪几行新增、哪几行消失」，只存条数比不出来
            "ids": [f"{c['id']}#{k}" for c in summary.get("contracts") or [] for k in (c.get("keys") or [])],
            # 行级定位（K-9）：见 `_locate_of_contracts` 的三条理由。
            "locate": _locate_of_contracts(summary.get("contracts")),
            "gaps": {g["id"]: g["state"] for g in summary.get("gaps") or []},
            "today_override": today.isoformat() if today != date.today() else None,
            # 逐项身份（K-20）：`契约#键` 一行的身份，复用上面那份 `ids`。
            **dsred.payload([f"{c['id']}#{k}" for c in summary.get("contracts") or []
                             for k in (c.get("keys") or [])]),
        }
        try:
            run_id = runlog.record(
                "station_contract",
                summary["status"] if summary["status"] in ("ok", "warn", "fail") else "error",
                red_rows,
                duration_ms,
                dataset=f"fde_client @ {dsn.rsplit('/', 1)[-1]}",
                details=details,
            )
            print(f"运行台账 → run_id={run_id}（{summary['status']}，红 {red_rows} 行，{duration_ms} ms）")
        except Exception as e:  # 写不进去要说出来：观测缺一条，不能把结论变绿
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if summary["status"] in ("ok", "warn") else 1

# ============================================================================
# 节 status_policy：口径漂移检查：三处字面量现在只剩一处，而且有人看着。
# （原 scripts/check_status_policy.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   2026-11-26 之前，「闭环」这三个词在同一套系统里写了**四处**：
#     - `data/schema.sql` 的 `work_orders_open_key` 部分唯一索引谓词
#     - `mock_qms/reset.py` 的保护集反查
#     - `scripts/check_ds_delete.py` 的 `OPEN_STATUS_EXCLUDE`
#     - `scripts/check_data_contract.py` 的 A3 断言
#
#   四处各写一份，漏改任一处都不报错，只让某一处的行为悄悄变。现在前三处改为读
#   `data/mapping/status_policy.json`；剩下索引谓词**不能读 JSON**（可索引表达式必须
#   不可变，读表的函数不行），所以它留字面量，由本脚本盯：
#
#     A 索引谓词 vs 口径表       —— 不一致就被判红（否则索引还在按旧词判闭环）
#     B 库里出现未登记的状态     —— 既不算闭环也不算未闭环，代码会机械地把它归进某一类
#     C 未登记客户必须拒跑       —— 反例自证：它得抛 `PolicyNotRegistered`，不抛就红
#     D 折法完整性（K-5）        —— 登记了词表就要说清每个词折成我方哪一态；
#                                   我方基准词在这家客户身上没有落点的，必须在 fold_gaps_states 认领
#     E 不适用声明（T14）        —— `unsupported_checks` 的 id 必须在 `checks` 登记表里，
#                                   而且真跑一遍入口：声明不适用的必须 `ran=False`，
#                                   没声明的必须 `ran=True`（「被静默跳过」也要报）
#     F 入口绕过（T15）          —— AST 扫全仓库：实现只许从 `run_check` 进去
#     G 字段面覆盖（T17）        —— priority / 班组必须二选一：折法，或带理由地声明不可用
#     H counterpart（T18）       —— 页面上标红的行与判据说红的行，按工单号必须是同一批
#
#   判据 B 与 H 的动态那项需要连库；`--skip-db` 只跑 A/C/D/E/F/G 与 H 的静态三项。连不上库时状态是 `skipped`，**不是绿**。
#   B 的观测面默认是 `fde_rag.work_orders`（本家库）；换客户时用 `--dsn=` 与 `--table=`
#   把它指到客户库，否则「查的是自己家的词、说的是客户家的事」。
#
#   用法：
#       python scripts/check_status_policy.py
#       python scripts/check_status_policy.py --json=eval/status_policy.json
#       python scripts/check_status_policy.py --skip-db
#       python scripts/check_status_policy.py --dsn=postgresql://.../fde_client --table=wo_b
# ============================================================================

"""口径漂移检查：三处字面量现在只剩一处，而且有人看着。

2026-11-26 之前，「闭环」这三个词在同一套系统里写了**四处**：
  - `data/schema.sql` 的 `work_orders_open_key` 部分唯一索引谓词
  - `mock_qms/reset.py` 的保护集反查
  - `scripts/check_ds_delete.py` 的 `OPEN_STATUS_EXCLUDE`
  - `scripts/check_data_contract.py` 的 A3 断言

四处各写一份，漏改任一处都不报错，只让某一处的行为悄悄变。现在前三处改为读
`data/mapping/status_policy.json`；剩下索引谓词**不能读 JSON**（可索引表达式必须
不可变，读表的函数不行），所以它留字面量，由本脚本盯：

  A 索引谓词 vs 口径表       —— 不一致就被判红（否则索引还在按旧词判闭环）
  B 库里出现未登记的状态     —— 既不算闭环也不算未闭环，代码会机械地把它归进某一类
  C 未登记客户必须拒跑       —— 反例自证：它得抛 `PolicyNotRegistered`，不抛就红
  D 折法完整性（K-5）        —— 登记了词表就要说清每个词折成我方哪一态；
                                我方基准词在这家客户身上没有落点的，必须在 fold_gaps_states 认领
  E 不适用声明（T14）        —— `unsupported_checks` 的 id 必须在 `checks` 登记表里，
                                而且真跑一遍入口：声明不适用的必须 `ran=False`，
                                没声明的必须 `ran=True`（「被静默跳过」也要报）
  F 入口绕过（T15）          —— AST 扫全仓库：实现只许从 `run_check` 进去
  G 字段面覆盖（T17）        —— priority / 班组必须二选一：折法，或带理由地声明不可用
  H counterpart（T18）       —— 页面上标红的行与判据说红的行，按工单号必须是同一批

判据 B 与 H 的动态那项需要连库；`--skip-db` 只跑 A/C/D/E/F/G 与 H 的静态三项。连不上库时状态是 `skipped`，**不是绿**。
B 的观测面默认是 `fde_rag.work_orders`（本家库）；换客户时用 `--dsn=` 与 `--table=`
把它指到客户库，否则「查的是自己家的词、说的是客户家的事」。

用法：
    python scripts/check_status_policy.py
    python scripts/check_status_policy.py --json=eval/status_policy.json
    python scripts/check_status_policy.py --skip-db
    python scripts/check_status_policy.py --dsn=postgresql://.../fde_client --table=wo_b
"""





DSN = admin(db="fde_rag")
# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_status_policy = runlog.RO_DSN
SCHEMA = ROOT / "data" / "schema.sql"


def check_schema_drift(policy: dict) -> dict:
    """A：索引谓词与口径表是否一致。"""
    text = SCHEMA.read_text(encoding="utf-8")
    schema_states = sp.schema_predicate_states(text)
    client_name = policy.get("default_client")
    registered = [
        (n, c) for n, c in policy["clients"].items() if c.get("registered")
    ]
    if not registered:
        return {"status": "fail", "detail": ["口径表里没有任何已登记客户"]}
    name, c = registered[0]
    problems = sp.drift(schema_states, tuple(c.get("closed_states") or []))
    return {
        "status": "fail" if problems else "ok",
        "schema_states": list(schema_states),
        "policy_client": name,
        "policy_states": list(c.get("closed_states") or []),
        "detail": problems,
    }


def check_db_states(policy: dict, dsn: str = DSN, table: str = "work_orders") -> dict:
    """B：库里实际出现的状态，是否都在口径表的已知集合里。

    观测面可换：默认查本家库 `fde_rag.work_orders`；换客户时用 `--dsn` / `--table`
    指到客户库，否则就是拿自己家的词去说客户家的事。
    """
    try:
        import psycopg
    except Exception as e:  # 依赖缺失也是「没验」，不是绿
        return {"status": "skipped", "detail": [f"psycopg 不可用：{e}"]}
    try:
        sql = f"SELECT DISTINCT state FROM {table} ORDER BY state"
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            try:
                cur.execute(sql)
            except Exception:
                conn.rollback()
                cur.execute(f"SELECT DISTINCT status FROM {table} ORDER BY status")
            actual = tuple(r[0] for r in cur.fetchall() if r[0] is not None)
        client = sp.client(policy.get("default_client"), policy)
        unknown = sp.unknown_states(actual, client)
        return {
            "status": "fail" if unknown else "ok",
            "source": f"{table} @ {dsn.rsplit('/', 1)[-1]}",
            "actual_states": list(actual),
            "unknown_states": unknown,
            "detail": [f"库里出现未登记状态 {unknown}，它既不算闭环也不算未闭环"]
            if unknown else [],
        }
    except Exception as e:
        return {"status": "skipped", "detail": [f"连不上库（{type(e).__name__}）：{e}"]}


def check_unregistered_refuses(policy: dict) -> dict:
    """C：未登记客户必须拒跑，不许返回空词表。"""
    details = []
    seen = []
    for name, c in policy["clients"].items():
        if c.get("registered"):
            continue
        seen.append(name)
        try:
            sp.open_predicate("status", name, policy)
            details.append(f"{name} 未登记却返回了谓词——这正是要拒的那种猜法")
        except sp.PolicyNotRegistered:
            continue
        except Exception as e:
            details.append(f"{name} 抛的不是 PolicyNotRegistered 而是 {type(e).__name__}")
    return {
        "status": "fail" if details else "ok",
        "checked": seen,
        "detail": details,
    }


def check_fold(policy: dict) -> dict:
    """D：折法完整性——登记了词表，就要说清每个词折成我方哪一态。

    A/B/C 都只问「这家客户自己内部自不自洽」，问不到「和我们的基准对不对得上」。
    换客户的真正风险在后一半：词表自洽、折法缺失，保护集就会静默失真。
    """
    details = []
    checked = []
    for name, c in policy["clients"].items():
        if not c.get("registered"):
            continue
        checked.append(name)
        details += [f"{name}：{p}" for p in sp.fold_problems(name, policy)]
    return {
        "status": "fail" if details else "ok",
        "checked": checked,
        "detail": details,
    }


def check_unsupported(policy: dict) -> dict:
    """E：`unsupported_checks` 不能只是一句话，要能被机器对上。

    两层：
      静 —— id 是否都在 `checks` 登记表里、有没有写理由、是不是所有客户都把它关掉了；
      动 —— 真调一次 `run_check`：声明不适用的必须 `ran=False` 且 `not_applicable`，
            没声明的必须 `ran=True`。**「声明了但还在跑」和「没声明却被跳过」都报。**
    动的这一层是这条判据的全部意义：静态对账只能证明「字对上了」，证明不了「没跑」。
    """
    from app.ds import checks as ck

    detail = list(sp.check_problems(policy))
    checked = []
    for name, c in sorted(policy["clients"].items()):
        if not c.get("registered"):
            continue
        declared = c.get("unsupported_checks") or {}
        if isinstance(declared, list):
            continue  # 已在静态那层报过「旧写法」
        for cid in sorted(sp.checks_registry(policy)):
            checked.append(f"{name}/{cid}")
            try:
                r = ck.run_check(cid, rows=[], name=name, policy=policy)
            except Exception as e:
                detail.append(f"{name}/{cid}：入口抛 {type(e).__name__}——{e}")
                continue
            if cid in declared:
                if r.get("ran") or r.get("status") != "not_applicable":
                    detail.append(
                        f"{name}/{cid}：声明不适用，但入口仍然跑了（ran={r.get('ran')}、"
                        f"status={r.get('status')}）——声明没落到代码里，每天会造一批假红")
            elif not r.get("ran"):
                detail.append(
                    f"{name}/{cid}：没声明不适用，入口却没跑（status={r.get('status')}）"
                    "——判据被静默跳过，比跑错更难发现")
    return {
        "status": "fail" if detail else "ok",
        "checked": checked,
        "detail": detail,
    }


def check_field_fold(policy: dict) -> dict:
    """G：状态之外那两个被判字段（priority / 班组）必须二选一：折法，或带理由地声明不可用。"""
    detail = sp.field_fold_problems(policy)
    return {"status": "fail" if detail else "ok", "fields": sp.judged_fields(policy), "detail": detail}


def check_entry_bypass(policy: dict) -> dict:
    """F：实现只许从 `run_check` 进去（AST 扫全仓库）。

    E 判据验的是「入口在不适用的客户身上没跑」；有人绕过入口直调实现，E 就瞎了。
    所以「只许走入口」不能停在约定上，得能扫出来。
    """
    from app.ds import checks as ck

    detail = ck.bypass_problems(ROOT)
    return {"status": "fail" if detail else "ok", "detail": detail}


def check_counterpart(policy: dict, rows: list[dict] | None) -> dict:
    """H：counterpart 必须能执行——页面上标红的行，与判据说红的行，得是同一批工单。

    静态三项（文件/入口存在、JS 的词与客户登记逐字一致、期望值里没有自造词）总要跑；
    动态那项要真数据：同一批行喂两侧，按工单号比集合。没有行时如实标 skipped，
    不能把「没对账」写成「对上了」。
    """
    from app.ds import counterpart as cp

    detail = cp.counterpart_problems(policy, rows=rows)
    return {
        "status": "fail" if detail else "ok",
        "rows": len(rows or []),
        "dynamic": "ran" if rows else "skipped",
        "note": [] if rows else ["动态对账没跑（没有行可喂）——静态三项已过，但「两侧同名」未验"],
        "detail": detail,
    }


def load_wo_rows(dsn: str = CLIENT_DSN_status_policy, table: str = "public.biz_work_order") -> list[dict]:
    """H 要的是工单行（wo_no / state / stage_id / closed_at），不是词表：按工单号对账才说得清。"""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT wo_no, state, stage_id, closed_at FROM {table}")
        return [dict(r) for r in cur.fetchall()]


def main_status_policy(argv: list) -> int:
    json_out = ""
    skip_db = False
    record_run = True
    dsn = DSN
    table = "work_orders"
    # B 与 H 的默认观测面本来就不同（B 查本家库的 `work_orders` 词表，H 查客户库的
    # `public.biz_work_order` 工单行）——这是两个问题，不是两本账。但**一旦调用方给了
    # `--dsn` / `--table`，两处都必须跟着走**：原来 H 走的是默认值，于是「换了库」的命令
    # 里 B 看你指的库、H 还看客户库，而屏幕上看起来整节都验过了（2026-12-13 第八轮发现，
    # 见 DOC-187 五.25 ⑤；门籍规范见 `AGENTS.md` 第 17 条）。
    wo_dsn, wo_table = CLIENT_DSN_status_policy, "public.biz_work_order"
    for a in argv:
        if a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--skip-db":
            skip_db = True
        elif a == "--no-record":
            record_run = False
        elif a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
            wo_dsn = dsn
        elif a.startswith("--table="):
            table = a.split("=", 1)[1]
            wo_table = table

    t0 = time.perf_counter()

    policy = sp.load()
    rows = None
    if not skip_db:
        try:
            rows = load_wo_rows(wo_dsn, wo_table)
        except Exception as e:
            print(f"  (H 的工单行取不到：{type(e).__name__}：{e})", file=sys.stderr)
            rows = None
    checks = {
        "A_schema_index_drift": check_schema_drift(policy),
        "B_unregistered_db_states": {"status": "skipped", "detail": ["--skip-db"]}
        if skip_db else check_db_states(policy, dsn, table),
        "C_unregistered_client_refuses": check_unregistered_refuses(policy),
        "D_fold_completeness": check_fold(policy),
        "E_unsupported_checks": check_unsupported(policy),
        "F_check_entry_bypass": check_entry_bypass(policy),
        "G_field_fold_coverage": check_field_fold(policy),
        "H_counterpart_matches_page": check_counterpart(policy, rows),
    }
    ok = all(c["status"] in ("ok", "skipped") for c in checks.values()) and any(
        c["status"] == "ok" for c in checks.values()
    )
    summary = {
        "policy": sp.policy_summary(policy=policy),
        "checks": checks,
        "status": "ok" if ok else "fail",
    }

    for k, v in checks.items():
        print(f"[{v['status']:7s}] {k}")
        for d in v.get("note") or []:
            print(f"          · {d}")
        for d in v.get("detail") or []:
            print(f"          - {d}")

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        fails = [k for k, v in checks.items() if v["status"] == "fail"]
        red = len(fails)
        details = {"red_metric": "failed_checks", "fails": fails, "skip_db": skip_db,
                   # 逐项身份（K-20）：一项 = 一条没过的子判据名。
                   **dsred.payload(fails)}
        try:
            run_id = runlog.record(
                "status_policy",
                "fail" if fails else "ok",
                red,
                duration_ms,
                # 两个观测面都要落进台账：只写一个，事后看不出「换了库但 H 没换」。
                dataset=(f"{table} @ {dsn.rsplit('/', 1)[-1]}"
                         f"；H 工单行 {wo_table} @ {wo_dsn.rsplit('/', 1)[-1]}"),
                details=details,
            )
            print(f"运行台账 → run_id={run_id}（{'fail' if fails else 'ok'}，红 {red} 条判据，{duration_ms} ms）")
        except Exception as e:  # 写不进去要说出来：观测缺一条，不能把结论变绿
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if ok else 1

# ============================================================================
# 节 freshness：判据 F：数据新鲜度（每张业务表「最近一条」离现在多久）。
# （原 scripts/check_freshness.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么这条判据以前不存在
#   ------------------------
#   页面早就显示「陈旧 4 表 / 未来 1 表」，但那是 KPI：看得见、不响。根因不是判据难写，
#   而是「表-时间列」这份清单只活在 `mock-mes/api/obs.py` 里。判据侧再抄一份，就是
#   DOC-60 记过的「同一条规则写四遍」——两套口径各自走，页面绿、判据红，谁也说不清谁对。
#
#   所以这一版先把清单抽成 `data/mapping/freshness_map.json`，页面与判据**读同一份**，
#   然后在清单里给每张表标 `static`：
#
#   - `static: true`：本仓是 2026-11 的静态种子，24 小时阈值必然判陈旧——那是样本身份，
#     不是客户数据漂了。这类表只进观测、不判红。
#   - `static: false`：只有 `gov_check_run`（判据自己多久没跑）。它是元观测，停摆才是真事。
#
#   判定两条：
#     F1 陈旧：非 static 表，`now - max(time_col) > max_age_hours`
#     F2 未来：有 time_col 且 max > now（未来水位会让增量静默停摆，DOC-40 踩过）
#
#   **故意不事件化**：这条判据现在只落台账、不进 `gov_issue_catalog` 事件流。
#   理由写在 DOC-72 第七节：一开事件，静态样本就会造出一条永久红（4 张表），
#   把「9 类里 3 类真红」的口径污染成「4 条事件」，演示数字（违约行 407）也要跟着重算。
#   等真客户数据接进来、`static` 摘掉之后，再把 `freshness` 加进 `alerts.TITLES` 即可。
#
#   用法：
#       python -X utf8 scripts/check_freshness.py
#       python -X utf8 scripts/check_freshness.py --no-record
#       python -X utf8 scripts/check_freshness.py --dsn=... --map=...
#
#   退出码：0 无红 / 1 有红 / 2 自身出错（不能当「今天没事」）
# ============================================================================

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""判据 F：数据新鲜度（每张业务表「最近一条」离现在多久）。

为什么这条判据以前不存在
------------------------
页面早就显示「陈旧 4 表 / 未来 1 表」，但那是 KPI：看得见、不响。根因不是判据难写，
而是「表-时间列」这份清单只活在 `mock-mes/api/obs.py` 里。判据侧再抄一份，就是
DOC-60 记过的「同一条规则写四遍」——两套口径各自走，页面绿、判据红，谁也说不清谁对。

所以这一版先把清单抽成 `data/mapping/freshness_map.json`，页面与判据**读同一份**，
然后在清单里给每张表标 `static`：

- `static: true`：本仓是 2026-11 的静态种子，24 小时阈值必然判陈旧——那是样本身份，
  不是客户数据漂了。这类表只进观测、不判红。
- `static: false`：只有 `gov_check_run`（判据自己多久没跑）。它是元观测，停摆才是真事。

判定两条：
  F1 陈旧：非 static 表，`now - max(time_col) > max_age_hours`
  F2 未来：有 time_col 且 max > now（未来水位会让增量静默停摆，DOC-40 踩过）

**故意不事件化**：这条判据现在只落台账、不进 `gov_issue_catalog` 事件流。
理由写在 DOC-72 第七节：一开事件，静态样本就会造出一条永久红（4 张表），
把「9 类里 3 类真红」的口径污染成「4 条事件」，演示数字（违约行 407）也要跟着重算。
等真客户数据接进来、`static` 摘掉之后，再把 `freshness` 加进 `alerts.TITLES` 即可。

用法：
    python -X utf8 scripts/check_freshness.py
    python -X utf8 scripts/check_freshness.py --no-record
    python -X utf8 scripts/check_freshness.py --dsn=... --map=...

退出码：0 无红 / 1 有红 / 2 自身出错（不能当「今天没事」）
"""





# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_freshness = runlog.RO_DSN
MAP_PATH = ROOT / "data" / "mapping" / "freshness_map.json"
CHECK_ID_freshness = "freshness"


def load_map(path: Path = MAP_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def probe(dsn: str, spec: dict) -> tuple[list[dict], datetime]:
    """逐表取行数与最近时间；时间列不存在就记为自身错误，不静默跳过。"""
    import psycopg
    from psycopg.rows import dict_row

    now = datetime.now(timezone.utc).astimezone()
    out: list[dict] = []
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        for t in spec["tables"]:
            table, tcol = t["table"], t.get("time_col")
            rows = conn.execute("SELECT count(*) AS n FROM " + table).fetchone()["n"]
            latest = None
            if tcol:
                latest = conn.execute("SELECT max(" + tcol + ") AS t FROM " + table).fetchone()["t"]
            age_h = None
            if latest is not None:
                if latest.tzinfo is None:
                    latest = latest.replace(tzinfo=timezone.utc)
                age_h = round((now - latest).total_seconds() / 3600.0, 1)
            out.append({
                "table": table, "time_col": tcol, "kind": t.get("kind"),
                "static": bool(t.get("static")), "rows": rows,
                "latest": latest.isoformat(sep=" ") if latest else None,
                "age_hours": age_h,
                "is_future": age_h is not None and age_h < 0,
            })
    return out, now


def judge_freshness(rows: list[dict], max_age: float) -> dict:
    stale, future = [], []
    for r in rows:
        if not r["time_col"]:
            continue
        if r["static"]:
            continue  # 静态样本不判陈旧/未来：那是样本身份
        if r["is_future"]:
            future.append(r)
        elif r["age_hours"] is not None and r["age_hours"] > max_age:
            stale.append(r)
    ids = [f"fresh_stale:{r['table']}" for r in stale] + [f"fresh_future:{r['table']}" for r in future]
    problems = (["%s：%s 已 %s 小时没有新数据（阈值 %s）" % (r["table"], r["time_col"], r["age_hours"], max_age)
                 for r in stale]
                + ["%s：%s 最新一条在未来（%s），增量水位会跳到未来" % (r["table"], r["time_col"], r["latest"])
                   for r in future])
    return {"stale": [r["table"] for r in stale], "future": [r["table"] for r in future],
            "ids": ids, "problems": problems}


def main_freshness(argv: list[str]) -> int:
    dsn, map_path, record_run = CLIENT_DSN_freshness, MAP_PATH, True
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--map="):
            map_path = Path(a.split("=", 1)[1])
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    t0 = time.perf_counter()
    try:
        spec = load_map(map_path)
        rows, now = probe(dsn, spec)
    except Exception as e:  # noqa: BLE001
        print(f"[error] 取数失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    max_age = float(spec.get("default_max_age_hours", 24))
    res = judge_freshness(rows, max_age)
    print(f"观测面 {len(rows)} 张表 @ {dsn.rsplit('/', 1)[-1]}，阈值 {max_age} 小时，判定时刻 {now:%Y-%m-%d %H:%M}")
    for r in rows:
        tag = "静态跳过" if r["static"] else ("未来" if r["is_future"] else
                                           ("陈旧" if (r["age_hours"] or 0) > max_age else "ok"))
        print("  %-22s %-12s %-8s 行=%-5s 最近=%s（%s 小时前）" % (
            r["table"], r["time_col"] or "-", tag, r["rows"], r["latest"] or "-", r["age_hours"]))

    red = len(res["ids"])
    status = "fail" if red else "ok"
    print(f"\n红 {red} 项（陈旧 {len(res['stale'])} · 未来 {len(res['future'])}）")
    for p in res["problems"]:
        print("  - " + p)

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        details = {
            "red_metric": "stale_or_future_tables",
            "ids": res["ids"],
            "stale": res["stale"],
            "future": res["future"],
            "static_skipped": [r["table"] for r in rows if r["static"] and r["time_col"]],
            "threshold_hours": max_age,
            "map": str(map_path.name),
            # 逐项身份（K-20）：一项 = 一张过旧/未来时间的表（`ids` 就是表名）。
            **dsred.payload(res["ids"]),
        }
        try:
            run_id = runlog.record(CHECK_ID_freshness, status, red, duration_ms,
                                   dataset=f"fde_client 表级新鲜度（{len(rows)} 张表）",
                                   details=details,
                                   dsn=(runlog.WRITE_DSN if dsn == CLIENT_DSN_freshness else dsn))
            print(f"运行台账 → run_id={run_id}（{status}，红 {red} 项，{duration_ms} ms）")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)
    return 0 if status == "ok" else 1

# ============================================================================
# 节 alarm_ack：判据 L：报警有没有人接、清了有没有人销（biz_alarm）。
# （原 scripts/check_alarm_ack.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   为什么补这一条
#   --------------
#   现有三类问题（归属、字段、隔离区）都在说「数据填得对不对」。客户真正会指着屏幕
#   讲的另一件事是「这条报警挂了三天没人管」——`biz_alarm` 120 行里有 40 行
#   `acked_by` 与 `cleared_at` **同时为空**：既没人认领，也没有关闭时刻。这不是脏
#   数据，是**流程没有闭环**，而且它和工位无关（这张表连 station_id 都没有），
#   拿归属类去套只会得出「没法判」的结论。
#
#   判定口径（两列分开，因为修复动作不同）
#   - `acked_by` 空  → 有人接了吗？没接 = 责任没落地；
#   - `cleared_at` 空 → 处理完没写？= 闭环断了。
#   两列都空的行只算一次（按 alarm_id 去重，`red_metric=violating_rows`），但台账会
#   分别记下 `acked_missing` / `cleared_missing` 的编号集合，明细页据此说清「缺哪一列」。
#
#   编号格式 `alarm:<alarm_id>`：与归属类的 `wo_station_identity#WO-...` 同一套约定
#   （前缀 + 定位键），明细页按前缀找目标表，不重算判据。
#
#   用法：
#       python scripts/check_alarm_ack.py
#       python scripts/check_alarm_ack.py --json=eval/alarm_ack.json
#       python scripts/check_alarm_ack.py --no-record
#       python scripts/check_alarm_ack.py --dsn=... --table=probe.alarm   # 反例用
# ============================================================================

"""判据 L：报警有没有人接、清了有没有人销（biz_alarm）。

为什么补这一条
--------------
现有三类问题（归属、字段、隔离区）都在说「数据填得对不对」。客户真正会指着屏幕
讲的另一件事是「这条报警挂了三天没人管」——`biz_alarm` 120 行里有 40 行
`acked_by` 与 `cleared_at` **同时为空**：既没人认领，也没有关闭时刻。这不是脏
数据，是**流程没有闭环**，而且它和工位无关（这张表连 station_id 都没有），
拿归属类去套只会得出「没法判」的结论。

判定口径（两列分开，因为修复动作不同）
- `acked_by` 空  → 有人接了吗？没接 = 责任没落地；
- `cleared_at` 空 → 处理完没写？= 闭环断了。
两列都空的行只算一次（按 alarm_id 去重，`red_metric=violating_rows`），但台账会
分别记下 `acked_missing` / `cleared_missing` 的编号集合，明细页据此说清「缺哪一列」。

编号格式 `alarm:<alarm_id>`：与归属类的 `wo_station_identity#WO-...` 同一套约定
（前缀 + 定位键），明细页按前缀找目标表，不重算判据。

用法：
    python scripts/check_alarm_ack.py
    python scripts/check_alarm_ack.py --json=eval/alarm_ack.json
    python scripts/check_alarm_ack.py --no-record
    python scripts/check_alarm_ack.py --dsn=... --table=probe.alarm   # 反例用
"""





# 判据只读：走 ro_reader 只读账号；环境变量漏配时也用它，绝不回落 postgres 超管
CLIENT_DSN_alarm_ack = runlog.RO_DSN
DEFAULT_TABLE = "biz_alarm"
COLS = ["alarm_id", "equip_no", "raised_at", "code", "level", "acked_by", "cleared_at"]


def _blank(v) -> bool:
    """NULL 与空串在客户眼里都是「没写」。别把它们合并成 0。"""
    return v is None or (isinstance(v, str) and v.strip() == "")


def load_rows_alarm_ack(dsn: str, table: str) -> list[dict]:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(COLS)} FROM {table} ORDER BY alarm_id")
        return [dict(r) for r in cur.fetchall()]


def judge_alarm_ack(rows: list[dict]) -> dict:
    acked_missing = [r for r in rows if _blank(r["acked_by"])]
    cleared_missing = [r for r in rows if _blank(r["cleared_at"])]
    red = {r["alarm_id"] for r in acked_missing} | {r["alarm_id"] for r in cleared_missing}
    both = {r["alarm_id"] for r in acked_missing} & {r["alarm_id"] for r in cleared_missing}
    return {
        "acked_missing": sorted({r["alarm_id"] for r in acked_missing}),
        "cleared_missing": sorted({r["alarm_id"] for r in cleared_missing}),
        "both_missing": sorted(both),
        "red_ids": [f"alarm:{i}" for i in sorted(red)],
        # 裸主键另存一份（K-9 契约）：`red_ids` 是给「前后两次比集合」用的稳定标识，
        # 带 `alarm:` 前缀；join 回表要的是裸 `alarm_id`，两者不许混用。
        "red_pks": [str(i) for i in sorted(red)],
        "red_rows": len(red),
    }


DSN_device_station = admin(db="fde_rag")


def judge_device_station(dev_rows, log_rows):
    """台账说它在哪儿，缺陷记录说它在好几个地方。

    语义前提：`devices.station` 是设备安装工位，`defect_logs.station` 是这条缺陷
    发生时该台设备所在工位。同一台设备不会同时装在两个工位，所以日志里冒出
    台账之外的工位，只可能是三种情况——设备搬过但台账没更新、日志串了设备、
    或者工位写法没归一。三种都该被看见，尤其第三种：`产线A-01` / `1号工位` /
    `产线A第1工位` 三套叫法在本项目里是既成事实（见 ref_integrity 的跳过说明），
    只要哪天有人拿两套叫法各写一遍，这条判据就会红。

    口径边界：只比字符串相等，不做别名归一。之所以不做，是因为别名映射本身
    就是待办（工位表的映射还没定案），判据若先替它猜，红绿都会失去含义。

    2026-12-04 补的前提自检
    -----------------------
    上面那段「同一台设备不会同时装在两个工位」是**假设**，不是事实。实测
    `defect_logs` 里 CX-101/102/103 各横跨 1/2/3 号三个工位、CX-104/105 各横跨
    两个，分布均匀——这是「一台相机检测流转过来的多个工位」的业务建模，不是脏数据。
    假设一破，本判据的红就不再是「数据违规」，而是「我们的模型错了」。

    代价是 608 行红（= 1000 − 392，台账覆盖的那部分），且永远不会绿。所以先自检：
    被检查的设备里，若**过半**在日志中横跨 ≥2 个工位，就判 `precondition_broken`
    并拒跑（exit 3），不出红绿。

    阈值依据：50% 是「过半即为规则、少数才是例外」的分界，不是统计估计；它只回答
    「这还算例外吗」。失效条件：设备总数少于 3 台时该比例没有意义，改为逐台看
    ——当前 5 台不触发这条，但换到小样本客户会，届时要重定。
    """
    installed = {r["device_id"]: (r["station"] or "").strip() for r in dev_rows}
    seen = {}
    for r in log_rows:
        did = r["device_id"]
        st = (r["station"] or "").strip()
        seen.setdefault(did, {})
        seen[did][st] = seen[did].get(st, 0) + 1

    # 前提自检：一台设备是否真的只对应一个工位。只有同时被台账与日志覆盖的设备
    # 才参与判断——只在一边出现的机器，证明不了任何一方的粒度。
    checked = [d for d in installed if seen.get(d)]
    multi = {d: sorted(s for s in seen[d] if s)
             for d in checked if len([s for s in seen[d] if s]) > 1}
    if len(checked) >= 3 and len(multi) * 2 >= len(checked):
        return {"devices": len(installed), "bad": [], "red_rows": 0, "red_ids": [],
                "precondition_broken": True,
                "multi": sorted(multi.items(), key=lambda kv: -len(kv[1])),
                "checked": len(checked)}

    bad = []
    for did in sorted(installed):
        want = installed[did]
        others = {st: n for st, n in seen.get(did, {}).items() if st and st != want}
        if others:
            bad.append({
                "device_id": did,
                "installed": want,
                "others": sorted(others.items(), key=lambda kv: -kv[1]),
                "rows": sum(others.values()),
            })
    # `checked` 在拒跑分支里有、在正常分支里原来没有——同一个函数两种形状，
    # 调用方要 `.get()` 才敢读。这里补齐：它只是「有几台同时被台账与日志覆盖」，
    # 补上不改变任何判定，但让「一边独占的设备不参与自检」这条口径可被断言。
    return {"devices": len(installed), "bad": bad,
            "red_rows": sum(b["rows"] for b in bad),
            "red_ids": [b["device_id"] for b in bad],
            "checked": len(checked)}


def load_device_station(dsn: str):
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute("SELECT device_id, station FROM devices")
        dev = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT device_id, station FROM defect_logs")
        logs = [dict(r) for r in cur.fetchall()]
    return dev, logs


def main_device_station(argv: list[str]) -> int:
    dsn, json_out = DSN_device_station, None
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2
    try:
        dev, logs = load_device_station(dsn)
    except Exception as e:
        print(f"[error] 取数失败（{dsn}）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    res = judge_device_station(dev, logs)
    print(f"观测面 devices/defect_logs @ {dsn.rsplit('/', 1)[-1]}，台账 {res['devices']} 台")
    if res.get("precondition_broken"):
        print("[refuse ] 前提不成立：本判据假定「一台设备只装在一个工位」")
        for did, sts in res["multi"]:
            print(f"            {did}：日志里出现 {len(sts)} 个工位 —— {' / '.join(sts)}")
        print(f"            {len(res['multi'])}/{res['checked']} 台设备横跨多工位（已过半）。"
              f"此时再判「日志工位 ⊆ 台账工位」，红的不是数据，是我们的模型。")
        print("            本节不出红绿；要判就先把粒度重定（见 DOC-139 / 待办总表）。")
        return 3
    status = "fail" if res["bad"] else "ok"
    if not res["bad"]:
        print("[ok     ] 设备工位一致：缺陷记录里的工位都落在台账工位内")
    else:
        print(f"[fail   ] 设备工位一致性：{len(res['bad'])} 台设备的缺陷记录跨了台账之外的工位"
              f"（{res['red_rows']} 行）")
        for b in res["bad"]:
            detail = " · ".join(f"{st}({n})" for st, n in b["others"])
            print(f"            {b['device_id']}：台账 {b['installed']!r}，日志另见 {detail}")

    if json_out:
        summary = {"table": "devices/defect_logs", "rows": res["devices"],
                   "status": status, "red_rows": res["red_rows"],
                   "red_ids": res["red_ids"],
                   "devices": [b["device_id"] for b in res["bad"]]}
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    return 0 if status == "ok" else 1


# ---------------------------------------------------------------------------
# 第十三节之二：device_projection —— 消费面必须等于中间层投影后的结果
# ---------------------------------------------------------------------------

DSN_device_projection = admin(db="fde_rag")

# 中间层里属于这条链路的来源标记。取值由 `scripts/load_stg_devices.py` 写死为
# `_src='md_device'`（它就是 MES 台账 `fde_client.md_device` 的落地名）。
# 失效条件：接第二家客户或第二个源时 `_src` 会出现别的值，本节只认这一路——
# 那时要按源逐条展开，不能把新源的行混进来比。
STG_SRC = "md_device"

# 比对列 = 消费面的业务列全集。`line` / `station` 必须在内：`sync.ds_parity`
# 因为两套叫法刻意跳过这两列，本节正是补那个缝（见 judge 的 docstring）。
PROJECTION_COLUMNS = ("line", "station", "camera_model", "lens_model",
                      "light_model", "install_date", "maintenance_cycle_days")


def judge_device_projection(dev_rows, stg_rows, proj):
    """消费面每一台，都必须等于「中间层同一台投影后」的结果。

    这条闸补的是两个已有闸之间的缝：

    - `sync.ds_parity` 比 `devices` ↔ `fde_client.md_device`，但它**跳过
      `line` / `station`**（两套叫法，逐值比必红），而投影管的恰好就是这两列；
    - `sync_facts_from_stg.py` 的断言比 `devices` ↔「中间层投影后」，但它
      只在**同步那一刻**跑，不是常驻闸。

    于是此前 `line` / `station` 在常驻闸里是空白：被改错，巡检不红，只有跑一次
    同步才喊。本节把这条边变成每轮都查。

    四种红：
    - `stg_missing`：消费面有的机器，中间层没有——它没有出处；
    - `stg_dup`：中间层同一台出现多行——投影结果不唯一，比哪一行都是猜；
    - `unprojectable`：中间层冒出投影表没登记的叫法——源端换了说法，我方没表态，
      `DisplayProjection` 缺项即抛，不回落；
    - `mismatch`：投影后逐列不等——消费面不是由中间层派生的。

    一种不红：`unconsumed`，中间层 48 台而消费面只管 5 台。「用哪几台」是业务
    选择，属于下游（同 `sync_facts_from_stg.read_managed` 的口径），只计数让人
    看得见，不判红——否则这条闸会永远红，红就不再是信号。

    不判什么：不判「中间层是否比源库旧」。本节比的是两张本地表；源端有没有变由
    `sync.ds_parity` 回答，`stg._loaded_at` 只打印出来给人看。
    """
    by_id = {}
    dups = []
    for r in stg_rows:
        did = r.get("device_id")
        if did in by_id:
            dups.append(did)
            continue
        by_id[did] = r

    dev_ids = [r.get("device_id") for r in dev_rows]
    missing, bad, unprojectable = [], [], []
    for want in dev_rows:
        did = want.get("device_id")
        src = by_id.get(did)
        if src is None:
            missing.append(did)
            continue
        try:
            got = proj.project([src])[0]
        except DisplayProjectionError as exc:
            unprojectable.append({"device_id": did, "why": str(exc)})
            continue
        diffs = [{"column": c, "stg": got.get(c), "devices": want.get(c)}
                 for c in PROJECTION_COLUMNS
                 if got.get(c) != want.get(c)]
        if diffs:
            bad.append({"device_id": did, "diffs": diffs})

    unconsumed = sorted(set(by_id) - set(dev_ids))
    loaded = max((r.get("_loaded_at") for r in stg_rows if r.get("_loaded_at")),
                 default=None)
    red_ids = (list(missing) + sorted(set(dups))
               + [u["device_id"] for u in unprojectable]
               + [b["device_id"] for b in bad])
    return {
        "devices": len(dev_rows),
        "stg_rows": len(stg_rows),
        "missing": missing,
        "dup": sorted(set(dups)),
        "unprojectable": unprojectable,
        "bad": bad,
        "unconsumed": unconsumed,
        "loaded_at": loaded,
        "red_ids": red_ids,
        "red_rows": len(red_ids),
    }


def load_device_projection(dsn: str):
    """取消费面与中间层两侧；投影表读不到就抛，不给默认值。"""
    proj = DisplayProjection.from_file(ROOT / "data" / "mapping" / "device_display.json")
    cols = ", ".join(("device_id",) + PROJECTION_COLUMNS)
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(f"select {cols} from devices order by device_id")
            dev = [dict(r) for r in cur.fetchall()]
            cur.execute(f"select {cols}, _src, _loaded_at from stg.devices "
                        f"where _src = %s", (STG_SRC,))
            stg = [dict(r) for r in cur.fetchall()]
    return dev, stg, proj


def main_device_projection(argv: list[str]) -> int:
    dsn, json_out = DSN_device_projection, None
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2
    try:
        dev, stg, proj = load_device_projection(dsn)
    except FileNotFoundError as e:              # 投影表丢了：配置问题，不是数据红
        print(f"[error] 投影表读不到：{e}", file=sys.stderr)
        return 2
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
        # 中间层没建过。这一节判的是「消费面是否由中间层派生」，没有中间层就没有
        # 可判的对象——它跑完了、也知道自己缺什么，所以记 3（本节明确拒判），
        # 不记 2（没跑出结论）。原来这里落到通用分支退 2，CI 上被读成「未测成」，
        # 看起来像判据坏了，实际是 `stg` 这个 schema 没人建（2026-12-05 实测）。
        #
        # 注意与「表在但没行」分开：那种情况照样往下走，逐台报「没有出处」判红——
        # 中间层被清空是数据事故，不能降级成「跑不了」。
        print(f"[跑不了] 中间层没有投影源：{dsn.rsplit('/', 1)[-1]} 里没有 stg.devices")
        print("          先跑 scripts/load_stg_devices.py；矩阵里这一节应登记 stg:devices")
        return 3
    except Exception as e:
        print(f"[error] 取数失败（{dsn}）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    res = judge_device_projection(dev, stg, proj)
    loaded = res["loaded_at"].strftime("%Y-%m-%d %H:%M") if res["loaded_at"] else "未知"
    print(f"消费面 devices {res['devices']} 台 / 中间层 stg.devices {res['stg_rows']} 台"
          f"（_src={STG_SRC}，最近装载 {loaded}）@ {dsn.rsplit('/', 1)[-1]}")
    status = "fail" if res["red_rows"] else "ok"
    if not res["red_rows"]:
        print(f"[ok     ] 消费面 = 中间层投影：{len(PROJECTION_COLUMNS)} 列 × "
              f"{res['devices']} 台逐值相等")
    else:
        print(f"[fail   ] 消费面与中间层投影不一致：{res['red_rows']} 台")
        for did in res["missing"]:
            print(f"            {did}：中间层没有这台（消费面没有出处）")
        for did in res["dup"]:
            print(f"            {did}：中间层出现多行（投影结果不唯一）")
        for u in res["unprojectable"]:
            print(f"            {u['device_id']}：投影表缺项 —— {u['why']}")
        for b in res["bad"]:
            detail = " · ".join(f"{d['column']} 中间层={d['stg']!r} 消费面={d['devices']!r}"
                                for d in b["diffs"])
            print(f"            {b['device_id']}：{detail}")
    if res["unconsumed"]:
        print(f"            （中间层另有 {len(res['unconsumed'])} 台不在消费面："
              f"业务选择，不判红）")

    if json_out:
        summary = {"table": "devices/stg.devices", "rows": res["devices"],
                   "status": status, "red_rows": res["red_rows"],
                   "red_ids": res["red_ids"],
                   "unconsumed": len(res["unconsumed"]),
                   "loaded_at": loaded}
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    return 0 if status == "ok" else 1


def main_alarm_ack(argv: list[str]) -> int:
    dsn, table, json_out = CLIENT_DSN_alarm_ack, DEFAULT_TABLE, None
    record_run = True
    for a in argv:
        if a.startswith("--dsn="):
            dsn = a.split("=", 1)[1]
        elif a.startswith("--table="):
            table = a.split("=", 1)[1]
        elif a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    t0 = time.perf_counter()
    try:
        rows = load_rows_alarm_ack(dsn, table)
    except Exception as e:
        print(f"[error] 取数失败（{table} @ {dsn}）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2

    res = judge_alarm_ack(rows)
    print(f"观测面 {table} @ {dsn.rsplit('/', 1)[-1]}，{len(rows)} 行")
    print(f"[{'FAIL' if res['red_rows'] else 'OK':4s}] 报警闭环：{res['red_rows']} 行没有闭环"
          f"（没人接 {len(res['acked_missing'])} · 没写关闭 {len(res['cleared_missing'])}"
          f" · 两列都空 {len(res['both_missing'])}）")

    status = "fail" if res["red_rows"] else "ok"
    summary = {"table": table, "rows": len(rows), "status": status,
               "red_rows": res["red_rows"], "red_ids": res["red_ids"],
               "acked_missing": res["acked_missing"], "cleared_missing": res["cleared_missing"],
               "both_missing": res["both_missing"]}

    if json_out:
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        details = {
            "red_metric": "violating_rows",
            "table": table,
            "acked_missing": res["acked_missing"],
            "cleared_missing": res["cleared_missing"],
            "both_missing": res["both_missing"],
            "ids": res["red_ids"],
            # 行级定位（K-9）：表名补到两段式。依据是库里业务表都在 public 下
            # （见 `app/autodiag/sample.py` 的 `_TABLE_RE` 注释）；已经带 schema 的原样保留。
            "locate": [
                {"table": table if "." in table else f"public.{table}", "pk": pk}
                for pk in res["red_pks"]
            ],
            # 逐项身份（K-20）：一行一个主键（`red_ids` 与 `red_pks` 同源同序）。
            **dsred.payload(res["red_ids"]),
        }
        try:
            run_id = runlog.record("alarm_ack", status, res["red_rows"], duration_ms,
                                   dataset=f"fde_client @ {dsn.rsplit('/', 1)[-1]}:{table}",
                                   details=details,
                                   dsn=(runlog.WRITE_DSN if dsn == CLIENT_DSN_alarm_ack else dsn))
            print(f"运行台账 → run_id={run_id}（{status}，红 {res['red_rows']} 行，{duration_ms} ms）")
        except Exception as e:
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if status == "ok" else 1

# ============================================================================
# 节 db_floor：测数据库自己的底线：哪些脏行它已经挡了，哪些挡不住。
# （原 scripts/check_db_floor.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   产出是断言清单的依据——DB 挡住的，断言不必重复写一遍；挡不住的，才是
#   数据断言真正要管的事。不做这一步，断言清单就是拍脑袋，而且会写一堆
#   永远不可能失败的断言（那等于没有断言）。
#
#   用法：
#     python scripts/check_db_floor.py                  # 默认 fde_sandbox
#     python scripts/check_db_floor.py --dsn=...         # 换库
#
#   只允许在沙箱库跑：每条用例都在事务里执行并回滚，不会写脏任何一张表。
#   主库跑也不脏，但会被误读成"主库能塞脏数据"，所以默认写死 sandbox。
# ============================================================================

"""测数据库自己的底线：哪些脏行它已经挡了，哪些挡不住。

产出是断言清单的依据——DB 挡住的，断言不必重复写一遍；挡不住的，才是
数据断言真正要管的事。不做这一步，断言清单就是拍脑袋，而且会写一堆
永远不可能失败的断言（那等于没有断言）。

用法：
  python scripts/check_db_floor.py                  # 默认 fde_sandbox
  python scripts/check_db_floor.py --dsn=...         # 换库

只允许在沙箱库跑：每条用例都在事务里执行并回滚，不会写脏任何一张表。
主库跑也不脏，但会被误读成"主库能塞脏数据"，所以默认写死 sandbox。
"""




DEFAULT_DSN_db_floor = admin(db="fde_sandbox")

# (场景说明, SQL, 期望)
# 期望 block = 业务上明显是脏的，预期 DB 应该拒绝
# 期望 pass  = 业务上脏，但预期 DB 拦不住（断言必须自己管）
CASES = [
    (
        "verdict 写成小写 ok",
        "INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, batch, verdict, is_actually_ok)"
        " VALUES ('2026-11-05 08:00:00','CX-101','1-3号工位','划伤',0.9,'B20261105','ok',false)",
        "block",
    ),
    (
        "日志引用不存在的设备 CX-999",
        "INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, batch, verdict, is_actually_ok)"
        " VALUES ('2026-11-05 08:00:00','CX-999','1-3号工位','划伤',0.9,'B20261105','NG',false)",
        "block",
    ),
    (
        "告警严重级别写成 fatal",
        "INSERT INTO alarms (code, meaning, common_cause, severity)"
        " VALUES ('E9999','x','y','fatal')",
        "block",
    ),
    (
        "标定结论写成「合格」",
        "INSERT INTO calibrations (device_id, ts, drift_px, drift_mm, result, operator)"
        " VALUES ('CX-101','2026-11-05 08:00:00',0.1,0.1,'合格','张三')",
        "block",
    ),
    (
        "批次号为 NULL",
        "INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, batch, verdict, is_actually_ok)"
        " VALUES ('2026-11-05 08:00:00','CX-101','1-3号工位','划伤',0.9,NULL,'NG',false)",
        "block",
    ),
    (
        # 2026-12-03 修：原来用自造键 `k-101-light`，而库里没有这个键，唯一索引
        # `work_orders_open_key`（schema.sql:136，`WHERE status = '待处理'`）根本没被触发，
        # 于是「没拦住」——**它测的不是它声称要测的东西**。
        # 改成一条语句插两行同键：约束在语句内触发，不需要前置状态。
        "同一幂等键再建一张待处理单",
        "INSERT INTO work_orders (order_id, device_id, root_cause, root_cause_code, severity, actions,"
        " evidence_refs, idempotency_key, status, assignee_group)"
        " VALUES ('WO-SB-999','CX-101','x','light','low','x','[]','k-dup-open','待处理','设备科'),"
        " ('WO-SB-1000','CX-101','x','light','low','x','[]','k-dup-open','待处理','设备科')",
        "block",
    ),
    (
        "设备号为空字符串",
        "INSERT INTO devices (device_id, line, station, camera_model, lens_model, light_model,"
        " install_date, maintenance_cycle_days) VALUES ('','3号线','1-3号工位','X','16mm','CA-DC21E','2025-01-01',90)",
        "pass",
    ),
    (
        "保养周期为负数",
        "UPDATE devices SET maintenance_cycle_days = -5 WHERE device_id = 'CX-101'",
        "pass",
    ),
    (
        "置信度 999",
        "INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, batch, verdict, is_actually_ok)"
        " VALUES ('2026-11-05 08:00:00','CX-101','1-3号工位','划伤',999,'B20261105','NG',false)",
        "pass",
    ),
    (
        "光源累计时长超过标称寿命 4 倍",
        "UPDATE light_usage SET cumulative_hours = 33000 WHERE device_id = 'CX-101'",
        "pass",
    ),
    (
        "工单指向不存在的设备",
        "INSERT INTO work_orders (order_id, device_id, root_cause, root_cause_code, severity, actions,"
        " evidence_refs, idempotency_key, status, assignee_group)"
        " VALUES ('WO-SB-998','CX-999','x','other','low','x','[]','k999','待处理','设备科')",
        "pass",
    ),
    (
        # 2026-12-03 修：`code='E1001'` 在 alarms 里不存在，FK 先把它拦住
        # （ForeignKeyViolation），于是这条探针证明的是「未知告警码会被拦」，
        # 不是「未来时间不会被拦」——同一个错：**两条约束混在一条探针里**。
        # 换成库里真实存在的 code（E-101），这条才只测时间。
        "告警记录时间在 2099 年",
        "INSERT INTO alarm_events (ts, device_id, code) VALUES ('2099-01-01 00:00:00','CX-101','E-101')",
        "pass",
    ),
    (
        "日志工位与设备档案不一致",
        "INSERT INTO defect_logs (ts, device_id, station, defect_type, confidence, batch, verdict, is_actually_ok)"
        " VALUES ('2026-11-05 08:00:00','CX-104','3号线','划伤',0.9,'B20261105','NG',false)",
        "pass",
    ),
    (
        "标定漂移像素与毫米符号相反",
        "INSERT INTO calibrations (device_id, ts, drift_px, drift_mm, result, operator)"
        " VALUES ('CX-101','2026-11-05 08:00:00',0.2,-0.2,'通过','张三')",
        "pass",
    ),
]


def main_db_floor_raw() -> int:
    dsn = DEFAULT_DSN_db_floor
    for arg in sys.argv[1:]:
        if arg.startswith("--dsn="):
            dsn = arg.split("=", 1)[1]
    if "fde_rag" in dsn:
        print("[FAIL] 拒绝在 fde_rag 上跑：这个脚本会插脏数据（虽然会回滚）")
        return 2

    print(f"目标库：{dsn.rsplit('/', 1)[-1]}")
    print()
    print(f"{'#':>2}  {'场景':<34} {'DB 反应':<22} {'结论'}")
    print("-" * 88)

    blocked = passed = 0
    mismatched = []

    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            for idx, (name, sql, expect) in enumerate(CASES, 1):
                try:
                    with conn.transaction():
                        cur.execute(sql)
                        raise RuntimeError("__would_pass__")
                except RuntimeError as exc:
                    if "__would_pass__" not in str(exc):
                        raise
                    verdict = "通过（没拦住）"
                    db_says = "pass"
                except Exception as exc:
                    verdict = f"被拦（{type(exc).__name__}）"
                    db_says = "block"

                if db_says == "block":
                    blocked += 1
                else:
                    passed += 1

                tail = "断言不必重复" if db_says == "block" else "断言必须自己管"
                print(f"{idx:>2}  {name:<34} {verdict:<22} {tail}")
                if db_says != expect:
                    mismatched.append((idx, name, expect, db_says))

    print("-" * 88)
    print(f"DB 拦住 {blocked} 条，拦不住 {passed} 条，共 {len(CASES)} 条")
    if mismatched:
        print(f"\n[注意] {len(mismatched)} 条与预期不符：")
        for idx, name, expect, actual in mismatched:
            print(f"  #{idx} {name}：预期 {expect}，实际 {actual}")
        return 1
    print("\n[OK] 全部与预期一致")
    return 0



# --- 适配层：db_floor 的 main() 不接 argv，自己读 sys.argv --------------
# 判据一个字没改；只是让聚合入口能把 `--dsn=...` 透传进去（原来它读 sys.argv）。
def main_db_floor(argv=None) -> int:
    if argv is None:                     # 旧壳的守卫调 main()，argv 仍留在 sys.argv 里
        return main_db_floor_raw()
    old = sys.argv
    try:
        sys.argv = [old[0] if old else "check_schema.py"] + list(argv or [])
        return main_db_floor_raw()
    finally:
        sys.argv = old

# ============================================================================
# 节 facts：事实层（L1）的双端验收：改一个值必须留下版本，同键两条当前值必须被拒。
# （原 scripts/check_facts.py，判据逐字搬移；只改了跨文件冲突的标识符）
#
#   七个必须回答的问题：
#   1. 一条事实从哪来            -> stg_devices 的当前值摊平，每个属性一条
#   2. 值变了会发生什么          -> 旧行写 valid_to、新行 supersedes 指旧行、视图只剩 1 行
#   3. 值没变会发生什么          -> 不写新行（判 hash），重复同步 0 关 0 开
#   4. 同键能不能有两条当前值    -> 部分唯一索引拒绝；拒不了就是装饰
#   5. 历史会不会被检查脚本清掉  -> 不会：验收只写 fcheck 租户，生产 client_a 只计数
#   6. 和当前值对不对得上        -> facts_current 与 stg_devices 逐键比对，差一个就红
#   7. 上游少给一个属性会怎样    -> 不关（保持当前值望），但要露在 uncovered 里
#   8. 生产租户被这一轮碰到没有  -> 每轮前后各数一次行数，相等才叫没动
#
#   跨两个库是刻意的：事实在主库 fde_rag，当前值在沙箱 fde_sandbox。
#   这不是「没设计好」，是第 5 条要回答的东西——检查每轮 TRUNCATE 沙箱，历史必须活下来。
#
#   **但「活下来」不能靠一句承诺**：上一版把 `TRUNCATE facts.device_fact` 写在 main 开头，
#   库里 36 行全是 `source='facts_check'`、`valid_from` 全在同一秒，然后它用
#   「沙箱重置后 36→36」宣布历史存活——自己就是凶手。现在验收跑在自己的租户里，
#   生产租户的行数在前后各数一次，第 8 条才是那条证据。
#
#   用法：
#       python scripts/check_facts.py --json=<path>
# ============================================================================

"""事实层（L1）的双端验收：改一个值必须留下版本，同键两条当前值必须被拒。

七个必须回答的问题：
1. 一条事实从哪来            -> stg_devices 的当前值摊平，每个属性一条
2. 值变了会发生什么          -> 旧行写 valid_to、新行 supersedes 指旧行、视图只剩 1 行
3. 值没变会发生什么          -> 不写新行（判 hash），重复同步 0 关 0 开
4. 同键能不能有两条当前值    -> 部分唯一索引拒绝；拒不了就是装饰
5. 历史会不会被检查脚本清掉  -> 不会：验收只写 fcheck 租户，生产 client_a 只计数
6. 和当前值对不对得上        -> facts_current 与 stg_devices 逐键比对，差一个就红
7. 上游少给一个属性会怎样    -> 不关（保持当前值望），但要露在 uncovered 里
8. 生产租户被这一轮碰到没有  -> 每轮前后各数一次行数，相等才叫没动

跨两个库是刻意的：事实在主库 fde_rag，当前值在沙箱 fde_sandbox。
这不是「没设计好」，是第 5 条要回答的东西——检查每轮 TRUNCATE 沙箱，历史必须活下来。

**但「活下来」不能靠一句承诺**：上一版把 `TRUNCATE facts.device_fact` 写在 main 开头，
库里 36 行全是 `source='facts_check'`、`valid_from` 全在同一秒，然后它用
「沙箱重置后 36→36」宣布历史存活——自己就是凶手。现在验收跑在自己的租户里，
生产租户的行数在前后各数一次，第 8 条才是那条证据。

用法：
    python scripts/check_facts.py --json=<path>
"""



sys.path.insert(0, str(ROOT))


PROD_DSN = admin(db="fde_rag")
SBX_DSN = admin(db="fde_sandbox")
SQL = ROOT / "data" / "facts.sql"

# 两个租户必须分开，这是这一层最容易犯的错。
#
# 验收要从「一个空的事实层」开始跑七步，因此它必须能清空自己的起点；而生产租户
# 的历史一旦被验收清掉，「版本」这件事就永远不成立——脚本每天跑一次，历史每天
# 只剩一次巡检那么长。第一版直接把 `TRUNCATE facts.device_fact` 写在 main 开头，
# 结果库里 36 行全是 `source='facts_check'`、`valid_from` 全落在同一秒：巡检
# 每天生产一份「历史」，再报「历史存活 ✅」。
#
# 所以：验收只碰 SELFTEST_TENANT，生产租户只读不写，并在每轮前后各数一次行数，
# 用「前后相等」证明验收没有伸手进去（`isolation`）。那一条比任何断言都硬。
PROD_TENANT = "client_a"      # 生产租户：巡检只计数、只读
SELFTEST_TENANT = "fcheck"    # 验收租户：七步在这里跑，允许清掉自己
SOURCE = "facts_check"
# 生产租户那 35 行的真实身份：夹具，不是客户数据。标签分开是为了将来能一条语句
# 清干净（--purge-fixture），而不是让两批数据混在一张表里、谁也说不清哪条是真的。
FIXTURE_SOURCE = "fixture_seed"

# 夹具照抄 data/external/devices.csv：不拿库里剩下的行凑数，
# 否则「一致」这条判据会变成「和它自己比」。
BASE = [
    {"device_id": "CX-101", "line": "3号线", "station": "1-3号工位",
     "camera_model": "In-Sight 2801", "lens_model": "16mm", "light_model": "CA-DC21E",
     "install_date": "2025-03-12", "maintenance_cycle_days": 90},
    {"device_id": "CX-102", "line": "3号线", "station": "1-3号工位",
     "camera_model": "In-Sight 2802", "lens_model": "16mm", "light_model": "CA-DC21E",
     "install_date": "2025-05-20", "maintenance_cycle_days": 90},
    {"device_id": "CX-103", "line": "3号线", "station": "1-3号工位",
     "camera_model": "CV-X420 + CA-H200CX", "lens_model": "16mm", "light_model": "CA-DC21E",
     "install_date": "2024-11-08", "maintenance_cycle_days": 90},
    {"device_id": "CX-104", "line": "4号线", "station": "1-2号工位",
     "camera_model": "CV-X450 + CA-H200CX", "lens_model": "16mm", "light_model": "CA-DC21E",
     "install_date": "2024-08-15", "maintenance_cycle_days": 90},
    {"device_id": "CX-105", "line": "4号线", "station": "1-2号工位",
     "camera_model": "In-Sight 2800", "lens_model": "16mm", "light_model": "CA-DC21E",
     "install_date": "2025-09-01", "maintenance_cycle_days": 90},
]


def ensure_schema(prod):
    """逐条执行，不整串发送。

    PG 会把一次多语句查询包进一个隐式事务：其中任意一条报错，整串连同前面已成功的
    CREATE TABLE 一起回滚。第一次跑就踩到了——索引名和视图名撞车，结果连 schema 都
    没建成。逐条发让每条各自成立，报错也指得准。
    """
    for stmt in SQL.read_text(encoding="utf-8").split(";"):
        if stmt.strip():
            prod.execute(stmt)
    prod.commit()


def reset_tenant(prod, tenant):
    """清掉一个租户的全部行——只清这个租户，不是清表。返回 (删了多少行, 跨租户引用数)。

    四处刻意：

    1. **用 DELETE 不用 TRUNCATE**。`TRUNCATE ... RESTART IDENTITY` 会把全表 id
       序列重置回 1：别的租户还在的行，在巡检后 id 会与新建的行撞号，`supersedes`
       指错行、报告里引用的 id 指向另一条事实。DELETE 保住序列单调。
    2. **先置空本租户的 supersedes 再删**。自引用外键让 DELETE 也会被拒，而
       `TRUNCATE ... CASCADE` 会连别的租户一起波及，这里不能那么干。
    3. **只删 tenant = ?**。第一版是全表 TRUNCATE，等于每天把生产历史清一遍，
       然后用「沙箱重置后 36→36」宣布历史存活——自己就是凶手。
    4. **跨租户引用要先查再清**。如果别的租户的行 `supersedes` 指向本租户的行，
       直接 DELETE 会被外键拒掉：脚本崩了，而真正该说的话（隔离被破坏过）一句没说出来。
       先数一遍当证据，再只清引用、不碰别的租户的行。
    """
    cross = prod.execute(
        "SELECT count(*) AS n FROM facts.device_fact "
        "WHERE tenant <> %s "
        "AND supersedes IN (SELECT id FROM facts.device_fact WHERE tenant = %s)",
        (tenant, tenant)).fetchone()["n"]
    if cross:
        prod.execute(
            "UPDATE facts.device_fact SET supersedes = NULL "
            "WHERE tenant <> %s "
            "AND supersedes IN (SELECT id FROM facts.device_fact WHERE tenant = %s)",
            (tenant, tenant))
    prod.execute(
        "UPDATE facts.device_fact SET supersedes = NULL "
        "WHERE tenant = %s AND supersedes IS NOT NULL", (tenant,))
    n = prod.execute("DELETE FROM facts.device_fact WHERE tenant = %s", (tenant,)).rowcount
    prod.commit()
    return n, cross


def load_devices(sbx, rows):
    """把夹具写进沙箱的当前值表。TRUNCATE 是刻意的：这一块要独立于别的检查块。

    按「这一行真的给了哪些列」插入，不补齐成 NULL：`stg_devices` 本来就没有约束，
    上游少给一列在库里就是 NULL，而 NULL 正是「没给」和「给了空值」混在一起的地方。
    """
    sbx.execute("TRUNCATE stg_devices")
    for r in rows:
        cols = [c for c in ("device_id",) + FACT_KEYS if c in r]
        vals = [r[c] for c in cols]
        sql = (f"INSERT INTO stg_devices ({', '.join(cols)}, _src) "
               f"VALUES ({', '.join(['%s'] * len(cols))}, %s)")
        sbx.execute(sql, vals + [SOURCE])
    sbx.commit()


def read_current(prod, tenant):
    """只读本租户的当前值。

    不带过滤地读全表、却用 `(entity_id, fact_key)` 当键，等于把所有租户的同 ID
    设备挤进同一个槽：两个客户都有 CX-101 时，后读的覆盖先读的，`plan_facts`
    拿错的那条去比 hash，判成「改值」，于是 `closes` 按 id 关掉**另一个客户**的行。
    唯一索引是 `(tenant, entity_id, fact_key)` 三列，跨租户不会冲突、不会报错，
    只会安静地把 A 的历史换成 B 的值。第一版就是这样。
    """
    rows = prod.execute(
        "SELECT id, entity_id, fact_key, value_hash FROM facts.device_fact_current "
        "WHERE tenant = %s", (tenant,)
    ).fetchall()
    return {(r["entity_id"], r["fact_key"]): {"id": r["id"], "value_hash": r["value_hash"]}
            for r in rows}


def count_rows(prod, tenant=None):
    """行数。给 tenant 就只数那个租户——巡检全靠这个数证明自己没动生产。"""
    if tenant is None:
        return prod.execute("SELECT count(*) AS n FROM facts.device_fact").fetchone()["n"]
    return prod.execute(
        "SELECT count(*) AS n FROM facts.device_fact WHERE tenant = %s",
        (tenant,)).fetchone()["n"]


def current_rows(prod, tenant=None):
    if tenant is None:
        return prod.execute(
            "SELECT count(*) AS n FROM facts.device_fact_current").fetchone()["n"]
    return prod.execute(
        "SELECT count(*) AS n FROM facts.device_fact_current WHERE tenant = %s",
        (tenant,)).fetchone()["n"]


def sync(prod, sbx, tenant=SELFTEST_TENANT, source=SOURCE, change_kind=None):
    """一轮同步：读沙箱当前值，写主库事实。

    事务 + advisory lock 是必要的：两个同步实例并发时，单靠「先读后写」会同时
    通过 plan（都看到没有当前值），第二条 INSERT 撞上部分唯一索引直接报错。
    锁把并发串行化，唯一索引是第二道防线（防止有人在别处绕过这个函数）。
    """
    rows = sbx.execute("SELECT * FROM stg_devices").fetchall()
    incoming = rows_to_facts(rows)
    # 空白串被当成「没给」跳过的单元格。跳对，但不能静默——调用方要报数。
    blanks = blank_cells(rows)
    live_ids = {str(r["device_id"]) for r in rows if r.get("device_id")}

    # 删除的唯一合法来源是 L-1 的判定（stg_device_state.deleted_at 有值），
    # 而且必须「这一轮快照里确实没有它」。只看「快照里没有」就关，等于把
    # 一次分页超时导致的漏行当成全公司设备报废——那是 L-1 用「缺席两次」才敢下的结论。
    state_rows = sbx.execute(
        "SELECT device_id, deleted_at, deleted_reason FROM stg_device_state "
        "WHERE deleted_at IS NOT NULL").fetchall()
    retire_entities = [
        {"entity_id": s["device_id"], "reason": s["deleted_reason"] or "deleted",
         "deleted_at": s["deleted_at"]}
        for s in state_rows if s["device_id"] not in live_ids
    ]

    with prod.transaction():
        prod.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                     (f"facts:{tenant}",))
        current = read_current(prod, tenant)
        plan = plan_facts(current, incoming, tenant=tenant, source=source,
                          retire_entities=retire_entities, change_kind=change_kind)

        # 落库前先自证：plan 自相矛盾就一行都不写。
        #
        # 这条闸原来只在自检里跑（`plan_issues` 进 step 结果），落库路径不查。
        # 于是"关了旧行但没开新行"这种 plan 照样能写进库，写出来的正是
        # D-19 抓到的那种行：`close_reason='superseded'` 却没有任何后继指回它。
        # 一旦落库，事后只能靠扫描发现，而扫描本身可能只覆盖自检租户。
        # 在写入点拒绝，比在事后找它便宜得多。
        bad = plan_issues(plan)
        if bad:
            raise RuntimeError(
                "事实同步被拒绝：决策自相矛盾，一行都没写 —— " + "；".join(bad))

        for c in plan["closes"]:
            # valid_to IS NULL 条件不能省：重复关同一条会让时间窗变成负的
            prod.execute(
                "UPDATE facts.device_fact SET valid_to = now(), close_reason = %s "
                "WHERE id = %s AND valid_to IS NULL", ("superseded", c["id"]))
        # 删除关闭：关而不开。valid_to 取 L-1 判删的时刻（那是有来源的时间），
        # 用 GREATEST 兜住「删除时刻早于这条值生效」的异常窗口（否则违反 CHECK）。
        for r in plan["retire"]:
            prod.execute(
                "UPDATE facts.device_fact "
                "SET valid_to = GREATEST(COALESCE(%s::timestamptz, now()), valid_from), "
                "    close_reason = %s "
                "WHERE id = %s AND valid_to IS NULL",
                (r["deleted_at"], f"deleted:{r['reason']}", r["id"]))
        for o in plan["opens"]:
            prod.execute(
                """INSERT INTO facts.device_fact
                   (tenant, entity_id, fact_key, value, value_hash, valid_from,
                    valid_from_basis, ingested_at, supersedes, source, change_kind)
                   VALUES (%s, %s, %s, %s::jsonb, %s, now(), %s, now(), %s, %s, %s)""",
                (o["tenant"], o["entity_id"], o["fact_key"],
                 json.dumps(o["value"], ensure_ascii=False), o["value_hash"],
                 o["valid_from_basis"], o["supersedes"], o["source"],
                 o.get("change_kind")),
            )
    # 空白串的痕迹跟着 plan 走：调用方（巡检、报告）能看见「这一轮有几个单元格
    # 被当成没给跳过了」。跳过是对的，沉默不对——上游若真想清空，我们既不清也不报。
    plan["blanks"] = [f"{e}.{k}" for e, k in sorted(blanks)]
    return plan


def uniqueness_probe(prod, tenant=SELFTEST_TENANT):
    """手插一条同键的第二条当前值：数据库必须拒绝。

    这条测的不是我们的代码，是那道约束还在不在。「拒不了就是装饰」——
    没有这一步，后面所有验收都可能只是代码自己说自己对。
    """
    base = prod.execute(
        "SELECT tenant, entity_id, fact_key, valid_from_basis FROM facts.device_fact_current "
        "WHERE tenant = %s ORDER BY id LIMIT 1", (tenant,)).fetchone()
    params = (base["tenant"], base["entity_id"], base["fact_key"],
              json.dumps("重复值", ensure_ascii=False), "dup_probe",
              base["valid_from_basis"], "dup_probe")
    sql = ("INSERT INTO facts.device_fact (tenant, entity_id, fact_key, value, value_hash, "
           "valid_from, valid_from_basis, source) "
           "VALUES (%s, %s, %s, %s::jsonb, %s, now(), %s, %s)")
    try:
        prod.execute(sql, params)
    except UniqueViolation as e:
        return {"rejected": True, "constraint": getattr(e.diag, "constraint_name", None)}
    # 没被拒：清掉探针行，但结论记成红
    prod.execute("DELETE FROM facts.device_fact WHERE source = 'dup_probe'")
    return {"rejected": False, "constraint": None}


def source_coverage(prod, tenant=PROD_TENANT):
    """源端 devices 里每个**有值**的属性，在 facts 当前视图里有没有对应那一行。

    为什么这条判据必须存在：L4 的回指要求结论里的设备事实指得回 facts 里的行。
    若 facts 少一台设备、或少一个属性，那条结论**根本不可能**被回指——
    而 eval 那一层只会看到「这条 claim 找不到对应行」，把它算成模型的错。
    缺口在数据层，就该在数据层红，不能让报告读的人去猜。

    devices 里的空值不算缺口：`rows_to_facts` 会跳过 None 与空白串，
    这类键本来就不该有历史（P1-5 的口径）。只有"有值却没有行"才是缺口。
    """
    rows = prod.execute(
        "SELECT device_id, " + ", ".join(FACT_KEYS) + " FROM devices").fetchall()
    have = {(r["entity_id"], r["fact_key"]) for r in prod.execute(
        "SELECT entity_id, fact_key FROM facts.device_fact_current "
        "WHERE tenant = %s", (tenant,)).fetchall()}
    expected, missing = 0, []
    for d in rows:
        for k in FACT_KEYS:
            v = d[k]
            if v is None or str(v).strip() == "":
                continue
            expected += 1
            if (d["device_id"], k) not in have:
                missing.append(f"{d['device_id']}.{k}")
    return {"devices": len(rows), "expected": expected, "missing": missing}


def consistency(prod, sbx, tenant=SELFTEST_TENANT):
    """facts_current 与 stg_devices 在「当前值」上必须逐键一致。

    两套真相并存在**历史维度**（源端口径的现在 vs 我方口径的当时），
    但在**当前维度**必须一样——不一样就是 bug，不是设计。
    这一条是从根上防「两套真相打架」：只靠人去记得核对，迟早会漏。

    `orphaned_entities` 补的是第三个维度：**实体还在不在**。前两个维度只比
    「两边都有的键」，于是设备被删掉之后，facts 里那条当前值永远不会被拉进比较，
    也就永远不会红——而这恰好是 L1 最该回答的问题：这台设备现在还算不算数。
    第一版把这种情况只塞进 `extra_in_facts` 一个数字里，而调用方不判红。
    """
    live = sbx.execute(
        "SELECT device_id, " + ", ".join(FACT_KEYS) +
        " FROM stg_devices ORDER BY device_id").fetchall()
    facts = {(r["entity_id"], r["fact_key"]): r["value"] for r in prod.execute(
        "SELECT entity_id, fact_key, value FROM facts.device_fact_current "
        "WHERE tenant = %s", (tenant,)).fetchall()}
    live_entities = {r["device_id"] for r in live}
    checked, bad = 0, []
    live_keys = set()
    for r in live:
        for k in FACT_KEYS:
            checked += 1
            key = (r["device_id"], k)
            live_keys.add(key)
            want = fact_value(r.get(k))
            if facts.get(key) != want:
                bad.append({"device_id": r["device_id"], "fact_key": k,
                            "stg": want, "facts": facts.get(key)})
    # 反向：facts 里有、当前值表里没有的键。设备已经不在上游了——可能是刻意的保留，
    # 但「当前值」这个视图不能替它继续声称有效。
    extra = [f"{k[0]}.{k[1]}" for k in facts if k not in live_keys]
    orphaned = sorted({str(k[0]) for k in facts if k[0] not in live_entities})
    return {"checked": checked, "mismatched": bad, "extra_in_facts": extra,
            "orphaned_entities": orphaned}


def survives_reset(prod, sbx, restore, tenant=SELFTEST_TENANT):
    """沙箱被 TRUNCATE 之后，历史还在不在。

    这是「facts 不放沙箱」唯一能证明的方式：真的清一次，再查一次。
    讲道理不算证据——检查脚本本来就每轮 TRUNCATE 沙箱。

    注意这条只证明「沙箱那一下没有波及主库」。它**不能**证明「主库没被别的动作
    清掉」，因为主库被清是同一个脚本在更早的位置做的。第一版就在这个位置上
    宣布「历史存活 ✅」，而三行之前它刚把主库 TRUNCATE 过。
    """
    before = count_rows(prod, tenant)
    sbx.execute("TRUNCATE stg_devices")
    sbx.commit()
    audit = sbx.execute("SELECT count(*) AS n FROM stg_devices").fetchone()["n"]
    after = count_rows(prod, tenant)
    load_devices(sbx, restore)       # 恢复成与 facts 一致的状态，别的检查块之后还要用它
    return {"facts_before": before, "facts_after": after,
            "sandbox_rows_after_truncate": audit, "restored_rows": len(restore)}


def version_chain(prod, entity_id, fact_key, tenant=SELFTEST_TENANT):
    """某个键的版本链：从最老到最新，每行给出有效区间与被谁取代。"""
    rows = prod.execute(
        "SELECT id, value, valid_from, valid_to, supersedes FROM facts.device_fact "
        "WHERE tenant = %s AND entity_id = %s AND fact_key = %s ORDER BY id",
        (tenant, entity_id, fact_key)).fetchall()
    return [
        {"id": r["id"], "value": r["value"],
         "valid_from": r["valid_from"].strftime("%Y-%m-%d %H:%M:%S"),
         "valid_to": r["valid_to"].strftime("%Y-%m-%d %H:%M:%S") if r["valid_to"] else None,
         "supersedes": r["supersedes"]}
        for r in rows
    ]


def prod_chain_audit(prod, tenant):
    """在生产租户上跑三条版本链判据，不看这个租户是不是自检租户。

    为什么必须单独做：上面七步在 `SELFTEST_TENANT` 跑，验的是**脚本自己的写入
    逻辑**——TRUNCATE 重来一遍、改一个值、断言两行成链。它对"我们会不会写历史"
    是有效的，对"生产租户手里到底有没有历史"完全无效。前者绿、后者断，报告就会
    同时说"版本链正常"和"回溯不了上一版"，而且没人发现这两句在打架。

    三条判据与自检用同一套（old_closed / new_supersedes_old / view_single_row），
    差别只在对象：这里是 `PROD_TENANT` 的全部行，不是一条造出来的链。
    """
    cur = prod.execute(
        "SELECT entity_id, fact_key, count(*) AS n FROM facts.device_fact "
        "WHERE tenant = %s AND valid_to IS NULL GROUP BY 1, 2 HAVING count(*) > 1",
        (tenant,)).fetchall()
    # close_reason='superseded' 的语义是"我被一个新值取代了"，因此必须有一行
    # 的 supersedes 指回我。没有后继行的 superseded 不是版本链，是断链：
    # 旧值关了、新值没登记，中间那段("从什么改成了什么")在数据上不存在。
    #
    # 顺带比一次同键当前值：值相同说明更可能是「整批清空后重灌」被标成了
    # superseded，而不是「改值丢了指针」。两种成因要修的东西完全不同
    # （改 close_reason 口径 vs 补回写链逻辑），报告里不能只报"断了"。
    orphan = prod.execute(
        "SELECT f.id, f.entity_id, f.fact_key, "
        "       c.value IS NOT DISTINCT FROM f.value AS same_value "
        "FROM facts.device_fact f "
        "LEFT JOIN facts.device_fact c "
        "  ON c.tenant = f.tenant AND c.entity_id = f.entity_id "
        " AND c.fact_key = f.fact_key AND c.valid_to IS NULL "
        "WHERE f.tenant = %s AND f.close_reason = 'superseded' AND NOT EXISTS ("
        "  SELECT 1 FROM facts.device_fact n "
        "  WHERE n.tenant = f.tenant AND n.supersedes = f.id)",
        (tenant,)).fetchall()
    # 视图是调用方唯一该读的出口；它若有同键两行，"当前值"这个词就不成立。
    view_multi = prod.execute(
        "SELECT tenant, entity_id, fact_key, count(*) AS n "
        "FROM facts.device_fact_current GROUP BY 1, 2, 3 HAVING count(*) > 1"
    ).fetchall()
    # 统计口径：superseded 总数用来判断"这个租户到底有没有发生过改值"，
    # 0 表示从来没改过——那时 supersedes 全空不是断链，是没历史。
    total = prod.execute(
        "SELECT count(*) AS n, "
        "count(*) FILTER (WHERE close_reason = 'superseded') AS sup, "
        "count(*) FILTER (WHERE supersedes IS NOT NULL) AS has_sup "
        "FROM facts.device_fact WHERE tenant = %s", (tenant,)).fetchone()
    # F9（2026-12-02）：`deleted:*` 的反向判据。登记册只说「关而不开是正确语义」，
    # 但没说「凭什么是关」——标了 deleted 的行若其实有后继，就是**把 superseded 写成了删除**。
    # 两种能机器判的形态：
    #   (a) 有行的 supersedes 指回本行——已经有人声称"我取代了它"；
    #   (b) 同键另有一行的 valid_from 恰好等于本行的 valid_to——上一行关的那一刻，
    #       下一行就在同一刻接管了，中间没有任何"消失"的区间。
    # 只判 (b) 的同刻：删完隔几天重新灌入是合法的另一段生命周期，不该判红。
    deleted_succ = prod.execute(
        "SELECT f.id, f.entity_id, f.fact_key, f.close_reason, f.valid_to, "
        "       (SELECT n.id FROM facts.device_fact n "
        "         WHERE n.tenant = f.tenant AND n.supersedes = f.id LIMIT 1) AS by_link, "
        "       (SELECT m.id FROM facts.device_fact m "
        "         WHERE m.tenant = f.tenant AND m.entity_id = f.entity_id "
        "           AND m.fact_key = f.fact_key AND m.valid_from = f.valid_to "
        # 必须排掉自己：零长度的行（valid_from 等于 valid_to）会把自己认成"同刻接管的下一行"，
        # 于是每一条零长度 deleted 行都永久判红——判据在骂它自己。
        "           AND m.id <> f.id LIMIT 1) AS by_instant "
        "FROM facts.device_fact f "
        "WHERE f.tenant = %s AND f.close_reason LIKE %s AND ("
        "  EXISTS (SELECT 1 FROM facts.device_fact n "
        "           WHERE n.tenant = f.tenant AND n.supersedes = f.id) "
        "  OR EXISTS (SELECT 1 FROM facts.device_fact m "
        "              WHERE m.tenant = f.tenant AND m.entity_id = f.entity_id "
        "                AND m.fact_key = f.fact_key AND m.valid_from = f.valid_to))",
        (tenant, "deleted:%")).fetchall()
    # close_reason 登记册核对。写成未登记就红，是因为一个没登记的原因
    # 既进不了任何判据、也不会被任何报告读到——它等于「关闭了，但没人知道为什么」。
    reasons = prod.execute(
        "SELECT close_reason AS r, count(*) AS n FROM facts.device_fact "
        "WHERE tenant = %s AND close_reason IS NOT NULL GROUP BY 1 ORDER BY 1",
        (tenant,)).fetchall()
    reasons = {r["r"]: r["n"] for r in reasons}
    unregistered = {k: v for k, v in reasons.items() if not close_reason_ok(k)}
    # orphan:* 是"已如实标注的缺口"，不是错误：不红，但必须能被读出来。
    # 单独计数，是为了让"检查绿了"与"这里有一条谁也说不出成因的关闭"
    # 能同时被看到——绿表示没谎报，不表示没缺口。
    orphan_n = sum(v for k, v in reasons.items() if k.startswith("orphan:"))
    # change_kind：当前值有「是什么」，也得有「怎么变成现在这样」。
    #
    # 分开判是因为修法不同：
    #   missing  —— 没表态。补一条 UPDATE 就够，但补什么值得人想一遍。
    #   mismatch —— 标签与链对不上（首现有前身、有前身说首现）。这是编的，不是漏的。
    kinds = prod.execute(
        "SELECT entity_id, fact_key, change_kind, (supersedes IS NULL) AS is_first "
        "FROM facts.device_fact_current WHERE tenant = %s", (tenant,)).fetchall()
    missing_kind = [
        {"entity_id": r["entity_id"], "fact_key": r["fact_key"]}
        for r in kinds if r["change_kind"] is None]
    # CHECK 约束已经挡住非法值；这里再查一次，是防「约束被人删了」——
    # 库里的约束和代码里的判据要是只有一份，删掉那一份就再没人知道它存在过。
    bad_kind = [
        {"entity_id": r["entity_id"], "fact_key": r["fact_key"],
         "change_kind": r["change_kind"]}
        for r in kinds if r["change_kind"] is not None and not change_kind_ok(r["change_kind"])]
    kind_mismatch = [
        {"entity_id": r["entity_id"], "fact_key": r["fact_key"],
         "change_kind": r["change_kind"], "is_first": bool(r["is_first"])}
        for r in kinds
        if change_kind_ok(r["change_kind"])
        and bool(r["is_first"]) != (r["change_kind"] == "initial")]

    # vocab 得拿得出投影证据。声称「只是换了叫法」，却对不上投影表里的任何一对，
    # 这句话就没有依据——真值确实变了，只是被说成了叫法。
    # 反向也成立：投影表里登记过的这一对，本来就不该走到事实层（中间层该吸收）。
    proj = DisplayProjection.from_file(ROOT / "data" / "mapping" / "device_display.json")
    vocab_bad = []
    for r in prod.execute(
            "SELECT n.entity_id, n.fact_key, o.value AS old_v, n.value AS new_v "
            "FROM facts.device_fact n JOIN facts.device_fact o ON n.supersedes = o.id "
            "WHERE n.tenant = %s AND n.change_kind = 'vocab'", (tenant,)).fetchall():
        table = proj.columns.get(r["fact_key"]) or {}
        old_s, new_s = str(r["old_v"]), str(r["new_v"])
        if not (table.get(old_s) == new_s or table.get(new_s) == old_s):
            vocab_bad.append({"entity_id": r["entity_id"], "fact_key": r["fact_key"],
                              "old": old_s, "new": new_s})
    kind_ok = not (missing_kind or bad_kind or kind_mismatch or vocab_bad)
    # 分布按**全表**统计（含历史行），不是只数当前值：历史才是这张表的主体，
    # 只数当前值会把「43 条 initial」报成「35 条」，看着像丢了 8 条。
    kind_counts = prod.execute(
        "SELECT change_kind, count(*) AS n FROM facts.device_fact "
        "WHERE tenant = %s GROUP BY 1 ORDER BY 1", (tenant,)).fetchall()
    return {
        "tenant": tenant,
        "rows": total["n"],
        "superseded_total": total["sup"],
        "supersedes_links": total["has_sup"],
        "close_reasons": reasons,
        "unregistered_reasons": unregistered,
        "orphan_n": orphan_n,
        "change_kind_missing": missing_kind,
        "change_kind_unregistered": bad_kind,
        "change_kind_mismatch": kind_mismatch,
        "vocab_without_projection": vocab_bad,
        "change_kind_counts": [
            {"change_kind": r["change_kind"], "n": r["n"]} for r in kind_counts],
        "multi_current": [
            {"entity_id": r["entity_id"], "fact_key": r["fact_key"], "rows": r["n"]}
            for r in cur],
        "orphan_closed": [
            {"id": r["id"], "entity_id": r["entity_id"], "fact_key": r["fact_key"],
             "cur_value_same": bool(r["same_value"])}
            for r in orphan],
        "view_multi": [
            {"tenant": r["tenant"], "entity_id": r["entity_id"],
             "fact_key": r["fact_key"], "rows": r["n"]}
            for r in view_multi],
        "deleted_with_successor": [
            {"id": r["id"], "entity_id": r["entity_id"], "fact_key": r["fact_key"],
             "close_reason": r["close_reason"], "valid_to": str(r["valid_to"]),
             "claimed_by": r["by_link"] or r["by_instant"],
             # 两种成因要修的东西不同：by_link 说明有人已经建了后继（改标签即可），
             # by_instant 说明同一刻还有一行接管（更像是同步把"改值"写成了"删掉再新建"）。
             "kind": "supersedes_link" if r["by_link"] else "same_instant_successor"}
            for r in deleted_succ],
        # 无改值时不判断链：没有 superseded 行，就没有"该有后继"的期望。
        "old_closed": not cur,
        "new_supersedes_old": not orphan,
        "view_single_row": not view_multi,
        # 这一条与上面两条方向相反：上面查"说 superseded 却没有后继"，
        # 这条查"说 deleted 却明明有后继"。只查一个方向，就能靠改标签绕过去。
        "deleted_is_really_deleted": not deleted_succ,
        "change_kind_ok": kind_ok,
        "ok": (not (cur or orphan or view_multi or deleted_succ) and not unregistered
               and kind_ok),
    }


def main_facts(argv=None) -> int:
    json_out = ""
    seed_prod = False
    seed_from = "fixture"
    mark_fixture = False
    purge_fixture = False
    # 两个观测面各有自己的 DSN，默认值就是主库 / 沙箱——这一节的第 [7] 步要证的
    # 正是「事实在主库、检查清的是沙箱」，把两个库合成一个就测不出那句话。
    # 但**调用方一旦指了库，两处都得跟着走**：这一节原本一个 `--dsn` 都不认，
    # 于是它只能对着这台机器上恰好有的 fde_rag / fde_sandbox 跑——那是「只能在本机
    # 验」的一节，不是「验过的一节」（2026-12-13 第十轮，见 DOC-187 五.27）。
    prod_dsn = PROD_DSN
    sbx_dsn = SBX_DSN
    for arg in (argv if argv is not None else sys.argv[1:]):
        if arg.startswith("--json="):
            json_out = arg.split("=", 1)[1]
        elif arg.startswith("--prod-dsn="):
            prod_dsn = arg.split("=", 1)[1]
        elif arg.startswith("--sbx-dsn="):
            sbx_dsn = arg.split("=", 1)[1]
        elif arg == "--seed-prod":
            seed_prod = True
        elif arg.startswith("--seed-from="):
            seed_from = arg.split("=", 1)[1]
        elif arg == "--mark-fixture":
            mark_fixture = True
        elif arg == "--purge-fixture":
            purge_fixture = True

    log = []
    with psycopg.connect(prod_dsn, row_factory=dict_row, autocommit=True) as prod, \
            psycopg.connect(sbx_dsn, row_factory=dict_row, autocommit=True) as sbx:
        ensure_schema(prod)

        if seed_prod:
            # 手动入口：把 BASE 当作生产租户的首次导入，之后巡检只读它、绝不再写。
            # 幂等——重复跑是 0 关 0 开。它不在 data_health 的调用路径里，
            # 只能人手执行一次；自动化永远走不到这个分支。
            #
            # source 用 fixture_seed 而不是 initial_load：这 35 行来自夹具，不是客户数据。
            # 打上这个标签，将来真实客户数据接入时才能一条语句把它们清干净
            # （--purge-fixture），而不是混在真实历史里分不出来。
            #
            # --seed-from=devices ：改成从主库 `devices` 取，而不是夹具 BASE。
            # L4 的回指要求 facts 与 devices 逐键一致——拿夹具导出来的行去回指
            # 真实设备档案，指过去的值和 devices 里的不一样，判据会当场挂。
            # 来源是 devices 时 source 记 initial_load（它是真实首导，不是夹具）。
            if seed_from == "devices":
                rows = [dict(r) for r in prod.execute(
                    "SELECT device_id, " + ", ".join(FACT_KEYS) +
                    " FROM devices ORDER BY device_id").fetchall()]
                src = "initial_load"
            else:
                rows = BASE
                src = FIXTURE_SOURCE
            load_devices(sbx, rows)
            plan = sync(prod, sbx, tenant=PROD_TENANT, source=src)
            print(f"生产租户 {PROD_TENANT} 初始化（来源 {seed_from}）：开 {len(plan['opens'])} 条、"
                  f"关 {len(plan['closes'])} 条，现有 {count_rows(prod, PROD_TENANT)} 行"
                  f"（source={src}）")
            return 0

        if mark_fixture:
            # 把早期导入的行补打夹具标签。只改 source 一列，不动值、不动时间。
            # 留着它是因为第一次 --seed-prod 用的是 initial_load，而那个名字
            # 分不出「夹具」和「客户首导」——将来两种数据混在一张表里就说不清了。
            n = prod.execute(
                "UPDATE facts.device_fact SET source = %s "
                "WHERE tenant = %s AND source = %s",
                (FIXTURE_SOURCE, PROD_TENANT, "initial_load")).rowcount
            prod.commit()
            print(f"生产租户 {PROD_TENANT}：{n} 行标为 {FIXTURE_SOURCE}"
                  f"（现在 {count_rows(prod, PROD_TENANT)} 行）")
            return 0

        if purge_fixture:
            # 真实客户数据接入之前，把夹具行清干净。只删 source=fixture_seed 的行，
            # 别的 source 一行不碰；顺序照 reset_tenant：先查跨租户引用，再清引用，再删。
            ids_sql = "SELECT id FROM facts.device_fact WHERE tenant = %s AND source = %s"
            cross = prod.execute(
                "SELECT count(*) AS n FROM facts.device_fact WHERE tenant <> %s "
                "AND supersedes IN (" + ids_sql + ")",
                (PROD_TENANT, PROD_TENANT, FIXTURE_SOURCE)).fetchone()["n"]
            prod.execute(
                "UPDATE facts.device_fact SET supersedes = NULL WHERE tenant <> %s "
                "AND supersedes IN (" + ids_sql + ")",
                (PROD_TENANT, PROD_TENANT, FIXTURE_SOURCE))
            prod.execute(
                "UPDATE facts.device_fact SET supersedes = NULL WHERE tenant = %s "
                "AND supersedes IN (" + ids_sql + ")",
                (PROD_TENANT, PROD_TENANT, FIXTURE_SOURCE))
            n = prod.execute(
                "DELETE FROM facts.device_fact WHERE tenant = %s AND source = %s",
                (PROD_TENANT, FIXTURE_SOURCE)).rowcount
            prod.commit()
            print(f"生产租户 {PROD_TENANT} 夹具已清除：删 {n} 行、清掉跨租户引用 {cross} 条，"
                  f"现在 {count_rows(prod, PROD_TENANT)} 行")
            return 0

        # 生产租户在验收开始前的行数。整段跑完再数一次，两个数相等才叫「没伸手进去」。
        # 这条判据测的不是代码逻辑，是**验收动作本身的副作用**——上一版栽在这儿：
        # 脚本先 TRUNCATE 主库，三条语句之后用「沙箱清空后 36→36」宣布历史存活。
        prod_before = count_rows(prod, PROD_TENANT)
        # 只清验收租户的起点（七步必须从空表开始）。生产租户在这里一个字都不写。
        dropped, cross_refs = reset_tenant(prod, SELFTEST_TENANT)
        load_devices(sbx, BASE)

        def step(label, rows=None, source=SOURCE, change_kind=None):
            if rows is not None:
                load_devices(sbx, rows)
            plan = sync(prod, sbx, tenant=SELFTEST_TENANT, source=source,
                        change_kind=change_kind)
            entry = {
                "name": label,
                "closes": len(plan["closes"]),
                "opens": len(plan["opens"]),
                "noops": len(plan["noops"]),
                "uncovered": [f"{u['entity_id']}.{u['fact_key']}" for u in plan["uncovered"]],
                "total_rows": count_rows(prod, SELFTEST_TENANT),
                "current_rows": current_rows(prod, SELFTEST_TENANT),
                "plan_issues": plan_issues(plan),
            }
            log.append(entry)
            return entry

        step("[1] 首轮同步 5 台 × 7 属性（无水可关）")
        step("[2] 同一份值再同步（应 0 关 0 开）")

        # [3] 内容变更：线体改了。这一步是**真实变更**（设备挪了线），
        # 不是纠正旧值——旧值在它生效的那段时间里是对的。所以标 real。
        changed = [dict(r) for r in BASE]
        for r in changed:
            if r["device_id"] == "CX-101":
                r["line"] = "1号线B"
        step("[3] CX-101 line -> 1号线B（应 1 关 1 开）", changed, change_kind="real")

        # [4] 上游少给属性：在落地表里落地成 NULL，必须被当成「没给」，不许关旧值
        partial = [dict(r) for r in changed if r["device_id"] == "CX-104"]
        two_cols = [{"device_id": r["device_id"], "line": r["line"]} for r in partial]
        step("[4] 只给 CX-104 的两列（其余列在库里是 NULL：不许关旧值）", two_cols)

        # [5] 同键第二条当前值：数据库必须拒绝
        uniq = uniqueness_probe(prod, tenant=SELFTEST_TENANT)

        # [6] 当前值一致性（此时 [4] 把 stg_devices 变成了 1 台，先恢复）
        load_devices(sbx, changed)
        cons = consistency(prod, sbx, tenant=SELFTEST_TENANT)

        # [7] 沙箱重置后历史存活
        surv = survives_reset(prod, sbx, changed, tenant=SELFTEST_TENANT)

        # [9] 设备被上游删掉：L-1 判删（state.deleted_at 有值）+ 快照里没有 →
        # facts 关而不开。这条如果缺，设备删了半年，事实层仍然认为它是当前状态，
        # 而一致性检查只比「两边都还在的键」，永远报绿。
        DELETED = "CX-105"
        sbx.execute(
            "INSERT INTO stg_device_state (device_id, deleted_at, deleted_reason) "
            "VALUES (%s, now(), %s) "
            "ON CONFLICT (device_id) DO UPDATE SET deleted_at = now(), "
            "deleted_reason = EXCLUDED.deleted_reason",
            (DELETED, "event:upstream_purge"))
        sbx.execute("DELETE FROM stg_devices WHERE device_id = %s", (DELETED,))
        sbx.commit()
        plan_del = sync(prod, sbx, tenant=SELFTEST_TENANT, source="delete_check")
        del_rows = prod.execute(
            "SELECT fact_key, valid_to, close_reason FROM facts.device_fact "
            "WHERE tenant = %s AND entity_id = %s ORDER BY fact_key",
            (SELFTEST_TENANT, DELETED)).fetchall()
        still_current = [r["fact_key"] for r in del_rows if r["valid_to"] is None]
        closed_by_delete = [r for r in del_rows
                            if (r["close_reason"] or "").startswith("deleted:")]
        cur_view_rows = prod.execute(
            "SELECT count(*) AS n FROM facts.device_fact_current "
            "WHERE tenant = %s AND entity_id = %s",
            (SELFTEST_TENANT, DELETED)).fetchone()["n"]
        retire_ev = {
            "entity_id": DELETED,
            "retire_count": len(plan_del["retire"]),
            "conflicts": plan_del["retire_conflicts"],
            "rows": len(del_rows),
            "still_current": still_current,
            "closed_by_delete": len(closed_by_delete),
            "closed_by_superseded": len([r for r in del_rows
                                         if r["close_reason"] == "superseded"]),
            "in_current_view": cur_view_rows,
        }

        # 恢复：撤掉删除状态、设备回补、再同步（应 7 开 0 关，值重新成为当前）。
        # 这一下也顺手证明「删除是可撤销的」——与 L-1 的 revive 同一口径。
        # 用 UPDATE 置空而不是 DELETE 行：这一行是 L-1 的状态记录，删了它等于替
        # 删除同步抹掉一段状态，而且别的检查块之后还要用它。
        sbx.execute(
            "UPDATE stg_device_state SET deleted_at = NULL, deleted_reason = NULL "
            "WHERE device_id = %s", (DELETED,))
        sbx.commit()
        load_devices(sbx, changed)
        plan_back = sync(prod, sbx, tenant=SELFTEST_TENANT, source="delete_restore")
        retire_ev["restore_opens"] = len(plan_back["opens"])
        retire_ev["restore_closes"] = len(plan_back["closes"])

        # [10] 多租户：同一个 entity_id 在两个租户下各有一条当前值，改一个不许碰另一个。
        # 这一条测的是 `read_current` 那个 WHERE：不带租户过滤时，两个客户的 CX-101
        # 会挤进同一个槽，plan 判成「改值」，于是按 id 关掉另一个客户的当前行——
        # 唯一索引是 (tenant, entity_id, fact_key) 三列，跨租户不冲突、不报错。
        OTHER = "fcheck_b"
        _, other_cross = reset_tenant(prod, OTHER)
        prod.execute(
            "INSERT INTO facts.device_fact (tenant, entity_id, fact_key, value, value_hash, "
            "valid_from, valid_from_basis, ingested_at, source) "
            "VALUES (%s, 'CX-101', 'line', %s::jsonb, %s, now(), 'ingested', now(), %s)",
            (OTHER, json.dumps("5号线", ensure_ascii=False), fact_hash("5号线"),
             "tenant_probe"))
        other_before = count_rows(prod, OTHER)
        other_hash_before = prod.execute(
            "SELECT value_hash FROM facts.device_fact_current WHERE tenant = %s "
            "AND entity_id = 'CX-101' AND fact_key = 'line'", (OTHER,)).fetchone()
        t2 = [dict(r) for r in changed]
        for r in t2:
            if r["device_id"] == "CX-102":
                r["station"] = "9-9号工位"
        load_devices(sbx, t2)
        sync(prod, sbx, tenant=SELFTEST_TENANT, source="tenant_probe",
             change_kind="real")
        other_after = count_rows(prod, OTHER)
        other_hash_after = prod.execute(
            "SELECT value_hash FROM facts.device_fact_current WHERE tenant = %s "
            "AND entity_id = 'CX-101' AND fact_key = 'line'", (OTHER,)).fetchone()
        tenant_ev = {
            "other_tenant": OTHER,
            "other_rows_before": other_before,
            "other_rows_after": other_after,
            "other_hash_before": other_hash_before["value_hash"] if other_hash_before else None,
            "other_hash_after": other_hash_after["value_hash"] if other_hash_after else None,
            "untouched": (other_before == other_after == 1
                          and other_hash_before is not None
                          and other_hash_after is not None
                          and other_hash_before["value_hash"] == other_hash_after["value_hash"]),
        }

        # [11] 两个「一直没有判据」的缺口：空白串、列漂移。
        #
        # 空白串：上游给 '' 到底算「清空」还是「没给」，协议里没定义。我们的口径是
        # 「没给」——保持当前值不动，但把单元格记进 blanks 让巡检报数。这一条缺了的话，
        # 哪天上游真用空串表达清空，我们会一直认为旧值有效，而且没有任何地方会响。
        t3 = [dict(r) for r in t2]
        for r in t3:
            if r["device_id"] == "CX-103":
                r["lens_model"] = ""
        load_devices(sbx, t3)
        plan_blank = sync(prod, sbx, tenant=SELFTEST_TENANT, source="blank_probe")
        cur_lens = prod.execute(
            "SELECT value FROM facts.device_fact_current WHERE tenant = %s "
            "AND entity_id = 'CX-103' AND fact_key = 'lens_model'",
            (SELFTEST_TENANT,)).fetchone()
        blank_ev = {
            "entity_id": "CX-103",
            "fact_key": "lens_model",
            "blank_seen": "CX-103.lens_model" in plan_blank["blanks"],
            "opens": len(plan_blank["opens"]),
            "closes": len(plan_blank["closes"]),
            "current_value": cur_lens["value"] if cur_lens else None,
            "kept": bool(cur_lens) and cur_lens["value"] == "16mm",
        }
        # 恢复（用 t2，不是 changed——[10] 已经把 CX-102 的工位改成 9-9，
        # 拿 changed 恢复会额外制造一次改值，把行数统计打乱）
        load_devices(sbx, t2)
        sync(prod, sbx, tenant=SELFTEST_TENANT, source="blank_restore")

        # 列漂移：表里每一列业务数据都必须有历史。多一列而 FACT_KEYS 没跟，
        # 那列每轮被覆盖、永久不参与版本化，且没有任何检查会发现——
        # 之前的注释声称「第 [6] 步会拿表结构核对」，而第 [6] 步从来不读列名。
        cols = sbx.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'stg_devices'").fetchall()
        dr = schema_drift([c["column_name"] for c in cols])
        schema_ev = {"columns": [c["column_name"] for c in cols],
                     "fact_keys": list(FACT_KEYS), **dr}

        chain = version_chain(prod, "CX-101", "line", tenant=SELFTEST_TENANT)
        # 同一套判据在生产租户上再跑一遍。两条结果都进 json，
        # 因为它们回答的不是同一件事："我们会不会写历史"与"历史还在不在"。
        prod_chain = prod_chain_audit(prod, PROD_TENANT)
        total = count_rows(prod, SELFTEST_TENANT)
        cur = current_rows(prod, SELFTEST_TENANT)

        # [8] 生产租户有没有被这一轮碰到。这是 P0-1 的正面证据：不是「代码里
        # 没写 TRUNCATE」，是真的数了前后两次行数，相等才叫没动。
        prod_after = count_rows(prod, PROD_TENANT)
        prod_span = prod.execute(
            "SELECT min(valid_from) AS f, max(valid_from) AS l "
            "FROM facts.device_fact WHERE tenant = %s", (PROD_TENANT,)).fetchone()
        fmt = "%Y-%m-%d %H:%M:%S"
        isolation = {
            "prod_tenant": PROD_TENANT,
            "prod_rows_before": prod_before,
            "prod_rows_after": prod_after,
            "unchanged": prod_before == prod_after,
            # 生产租户的时间跨度。单看这一轮没用（可能本来就是空的），
            # 但要留给下一轮比：最早一条的 valid_from 变新，就是老历史消失了。
            "prod_first_valid_from": prod_span["f"].strftime(fmt) if prod_span["f"] else None,
            "prod_last_valid_from": prod_span["l"].strftime(fmt) if prod_span["l"] else None,
            "selftest_tenant": SELFTEST_TENANT,
            "selftest_rows_cleared_at_start": dropped,
            # 别的租户的行 supersedes 指向验收租户的行：只有一个解释——某个版本的
            # 读路径漏了租户过滤，跨客户写了引用。正常应为 0。
            "selftest_cross_tenant_refs": cross_refs,
            "selftest_rows": total,
        }

        # 时间跨度（P1-4）：这里只产出证据，不在单轮判红。
        #
        # 「跨度太短」或「只有一批」在任何单轮数据里都可能正常（刚部署、刚切租户）。
        # 判红必须有跨轮基线：曾经有过 2 批以上、之后不再增长，才是同步停摆的迹象。
        # 那条判据在 data_health.facts_drift 里，对着 eval/facts_ledger.json 比。
        # 这里输出 span_hours 与 ingested_batches，让跨轮判断有东西可比。
        cover = prod.execute(
            "SELECT count(*) AS n, min(valid_from) AS f, max(valid_from) AS l, "
            "count(DISTINCT date_trunc('hour', ingested_at)) AS batches "
            "FROM facts.device_fact WHERE tenant = %s", (PROD_TENANT,)).fetchone()
        coverage = {
            "tenant": PROD_TENANT,
            "rows": cover["n"],
            "first_valid_from": cover["f"].strftime(fmt) if cover["f"] else None,
            "last_valid_from": cover["l"].strftime(fmt) if cover["l"] else None,
            "span_hours": (round((cover["l"] - cover["f"]).total_seconds() / 3600, 1)
                           if cover["f"] and cover["l"] else 0.0),
            "ingested_batches": cover["batches"],
        }
        # 算在 with 块里面：devices 和 facts 同在 fde_rag，同一条连接就能查。
        # 放到 print 之后算会踩 "the connection is closed"——块一结束连接就关。
        sc = source_coverage(prod, PROD_TENANT)

    print()
    print(f"{'步骤':<52} {'关闭':>4} {'新增':>4} {'不变':>4} {'总行':>5} {'当前':>5}")
    print("-" * 96)
    for e in log:
        print(f"{e['name']:<52} {e['closes']:>4} {e['opens']:>4} {e['noops']:>4} "
              f"{e['total_rows']:>5} {e['current_rows']:>5}")
        if e["uncovered"]:
            shown = ", ".join(e["uncovered"][:5])
            more = f" 等 {len(e['uncovered'])} 个键" if len(e["uncovered"]) > 5 else ""
            print(f"{'':<52} 没给（保持不动）：{shown}{more}")
        if e["plan_issues"]:
            print(f"{'':<52} ⚠ 决策自相矛盾：{'；'.join(e['plan_issues'])}")
    print("-" * 96)
    print(f"CX-101.line 版本链（共 {len(chain)} 行）：")
    for r in chain:
        print(f"  id={r['id']:<4} value={r['value']!r:<10} "
              f"{r['valid_from']} -> {r['valid_to'] or '（当前）':<20} supersedes={r['supersedes']}")
    print()
    print(f"唯一索引     {'拒绝' if uniq['rejected'] else '没拒绝'} "
          f"（{uniq['constraint'] or '—'}）—— 拒不了就是装饰")
    print(f"当前值一致   {cons['checked']} 项比对，不符 {len(cons['mismatched'])} 项；"
          f"facts 多出 {len(cons['extra_in_facts'])} 键")
    print(f"孤儿实体     {len(cons['orphaned_entities'])} 台在 facts 有当前值、但已经不在 stg_devices"
          f"{'（' + '、'.join(cons['orphaned_entities']) + '）' if cons['orphaned_entities'] else ''}")
    de = retire_ev
    print(f"删除传导     {de['entity_id']} 判删 → 关 {de['closed_by_delete']} 条、"
          f"当前值残留 {len(de['still_current'])} 条、视图里 {de['in_current_view']} 条；"
          f"恢复后重开 {de.get('restore_opens')} 条")
    tn = tenant_ev
    print(f"多租户隔离   {tn['other_tenant']} 的 CX-101.line：{tn['other_rows_before']} → "
          f"{tn['other_rows_after']} 行，值指纹 {'未变' if tn['untouched'] else '被改了'}")
    be, se = blank_ev, schema_ev
    print(f"空白串       {be['entity_id']}.{be['fact_key']} 写 '' → "
          f"{'记进 blanks' if be['blank_seen'] else '没记进 blanks'}、"
          f"{be['opens']} 开 {be['closes']} 关，当前值仍 {be['current_value']!r}")
    print(f"列漂移       stg_devices {len(se['columns'])} 列 vs FACT_KEYS "
          f"{len(se['fact_keys'])} 个；表多 {'、'.join(se['missing_in_keys']) or '无'}，"
          f"清单多 {'、'.join(se['extra_in_keys']) or '无'}")
    print(f"生产覆盖     {coverage['tenant']} {coverage['rows']} 行，跨度 "
          f"{coverage['span_hours']} 小时，{coverage['ingested_batches']} 个入库批次"
          f"（单轮只看证据，跨轮判据在 data_health）")
    # change_kind 分布报出来。绿只说明"每条当前值都表了态"，
    # 不说明"表得对"——分布是给人看的那半句。
    _kinds = {}
    for r in prod_chain.get("change_kind_counts") or []:
        _kinds[r["change_kind"] or "(空)"] = r["n"]
    if _kinds:
        print("变更性质     " + " / ".join(f"{k} {v}" for k, v in sorted(_kinds.items()))
              + ("（vocab 出现即说明投影层漏了）" if _kinds.get("vocab") else ""))
    print(f"源端覆盖     devices {sc['devices']} 台应有 {sc['expected']} 个属性，"
          f"facts 当前缺 {len(sc['missing'])} 个"
          f"{'（' + '、'.join(sc['missing'][:8]) + '）' if sc['missing'] else ''}"
          f"（缺的键不可能被回指，L4 判据会把它算成模型的错）")
    print(f"沙箱重置后   facts {surv['facts_before']} → {surv['facts_after']} 行"
          f"（沙箱清空后 {surv['sandbox_rows_after_truncate']} 行，已恢复 {surv['restored_rows']} 台）")
    print(f"生产租户     {isolation['prod_tenant']} {isolation['prod_rows_before']} → "
          f"{isolation['prod_rows_after']} 行"
          f"（{'未动' if isolation['unchanged'] else '被验收动了'}）；"
          f"验收只清 {isolation['selftest_tenant']}（本轮起点清掉 "
          f"{isolation['selftest_rows_cleared_at_start']} 行）")
    print()
    print("第 [2] 步是关键：同一份值再同步必须 0 关 0 开，否则历史表会被自己的重复同步撑爆，")
    print("三个月后查起来全是「每天改了一次」的噪声，等于没有历史。")
    print("第 [5] 步是第二道：这条约束拒不了，代码里所有「只保留一条当前值」的说法都不成立。")
    print("第 [7] 步回答「数据存哪里」：facts 在主库、检查清的是沙箱。")
    print("第 [8] 步是这一层的护栏：验收只写自己的租户，生产租户行数前后必须相等——")
    print("           上一版正是在这里自证清白的：先 TRUNCATE 主库，再报告「36 → 36 存活」。")

    issues = []
    for e in log:
        issues.extend(e["plan_issues"])
    if not uniq["rejected"]:
        issues.append("同键第二条当前值没被唯一索引拒绝（约束是装饰）")
    if cons["mismatched"]:
        issues.append(f"facts_current 与 stg_devices 有 {len(cons['mismatched'])} 个键不一致"
                      "（两套真相在当前维度打架）")
    if cons["orphaned_entities"]:
        issues.append(f"{len(cons['orphaned_entities'])} 台设备已经不在 stg_devices，"
                      f"但 facts_current 里仍有当前值（删除没传导到 L1）："
                      f"{'、'.join(cons['orphaned_entities'])}")
    if surv["facts_after"] != surv["facts_before"]:
        issues.append("沙箱 TRUNCATE 把历史一起清掉了（facts 放错了库）")
    if not de.get("retire_count"):
        issues.append("设备被判删后没有产生任何关闭（删除没传导到事实层）")
    if de.get("still_current"):
        issues.append(f"{de['entity_id']} 已被判删，但 facts 仍有 "
                      f"{len(de['still_current'])} 条当前值："
                      f"{', '.join(de['still_current'])}")
    if de.get("in_current_view"):
        issues.append(f"{de['entity_id']} 已被判删，但仍出现在 device_fact_current"
                      "（「当前设备清单」里还有它）")
    if de.get("closed_by_delete") != de.get("retire_count"):
        issues.append(
            f"判删关闭数 {de.get('closed_by_delete')} 与计划 {de.get('retire_count')} 不一致"
            "（有关闭没落地）")
    if de.get("conflicts"):
        issues.append(f"标了删除却仍在快照里（自相矛盾，L-1 判据未收敛）："
                      f"{', '.join(de['conflicts'])}")
    if not tenant_ev.get("untouched"):
        issues.append(
            f"多租户隔离失效：改 {SELFTEST_TENANT} 的当前值之后，"
            f"{tenant_ev.get('other_tenant')} 的行数或值指纹变了"
            "（read_current 少了租户过滤，同 ID 设备会跨客户改写）")
    if isolation.get("selftest_cross_tenant_refs"):
        issues.append(
            f"发现 {isolation['selftest_cross_tenant_refs']} 条跨租户 supersedes 引用"
            f"（别的租户的行指向 {SELFTEST_TENANT} 的行）：读路径曾经漏过租户过滤，"
            "版本链已经跨客户了")
    if not isolation["unchanged"]:
        issues.append(
            f"验收动到了生产租户（{isolation['prod_tenant']} "
            f"{isolation['prod_rows_before']} → {isolation['prod_rows_after']} 行）："
            "验收只能写自己的租户")
    if not blank_ev["blank_seen"]:
        issues.append("空白串没被记进 blanks（跳过是静默的：上游若真想清空，没人会知道）")
    if not blank_ev["kept"]:
        issues.append(
            f"空白串改动了 {blank_ev['entity_id']}.{blank_ev['fact_key']} 的当前值"
            "（'' 被当成真值写进历史）")
    if blank_ev["opens"] or blank_ev["closes"]:
        issues.append(f"空白串产生了 {blank_ev['opens']} 开 / {blank_ev['closes']} 关（应为 0/0）")
    if schema_ev["missing_in_keys"]:
        issues.append(
            f"stg_devices 有 {len(schema_ev['missing_in_keys'])} 列业务数据没纳入 FACT_KEYS"
            f"：{'、'.join(schema_ev['missing_in_keys'])}（这些列永久没有历史）")
    if schema_ev["extra_in_keys"]:
        issues.append(
            f"FACT_KEYS 有 {len(schema_ev['extra_in_keys'])} 个键在 stg_devices 里不存在"
            f"：{'、'.join(schema_ev['extra_in_keys'])}（清单已过期）")
    if sc["missing"]:
        issues.append(
            f"devices 里有值的 {len(sc['missing'])} 个属性在 facts 当前视图里没有行："
            f"{'、'.join(sc['missing'][:8])}（这些属性说出来就回指不了）")
    if len(chain) != 2:
        issues.append(f"CX-101.line 版本链 {len(chain)} 行（改一次应恰好 2 行）")
    elif chain[0]["valid_to"] is None or chain[1]["supersedes"] != chain[0]["id"]:
        issues.append("版本链不成立：旧行没关或新行没指回旧行")
    # 生产租户的三条。这里报出来，是因为"自检绿"没有资格替生产数据作证：
    # 上面这条链是脚本自己造的，下面这条链是客户手里真实的那条。
    if prod_chain["multi_current"]:
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['multi_current'])} 个键"
            "同时存在多条当前值（valid_to 为空：两条都是「现在」）")
    if prod_chain["orphan_closed"]:
        first = prod_chain["orphan_closed"][0]
        same = sum(1 for r in prod_chain["orphan_closed"] if r["cur_value_same"])
        tail = (f"；其中 {same} 条的同键当前值与它相同（值与关闭前一致，"
                "不是一次改值丢了指针）") if same else ""
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['orphan_closed'])} 条"
            f" superseded 行没有后继指回（如 {first['entity_id']}.{first['fact_key']} id={first['id']}）："
            f"旧值关了、新值没登记 supersedes，从当前值回溯上一版在数据上做不到{tail}")
    # close_reason 必须是登记过的值。没登记的原因既进不了判据、也不会被任何
    # 报告读到，等于"这行关了，但没人知道为什么"——它比 superseded 却没有后继
    # 更隐蔽：后者至少还能被"找孤儿"扫到。
    if prod_chain["unregistered_reasons"]:
        bad = "、".join(f"{k}×{v}" for k, v in sorted(prod_chain["unregistered_reasons"].items()))
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有未登记的 close_reason：{bad}"
            "（登记册在 app/ds/facts.py 的 CLOSE_REASON_PREFIXES）")
    if prod_chain["view_multi"]:
        issues.append(
            f"当前值视图里有 {len(prod_chain['view_multi'])} 个键不止一行（「当前值」不成立）")
    # F9：反方向。上面查"说 superseded 却没后继"，这里查"说 deleted 却明明还有后继"。
    # 只查一个方向，把 superseded 改成 deleted:* 就能让上面那条绿掉。
    if prod_chain["deleted_with_successor"]:
        first = prod_chain["deleted_with_successor"][0]
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['deleted_with_successor'])} 条"
            f"标了 deleted:* 但其实有后继（如 {first['entity_id']}.{first['fact_key']}"
            f" id={first['id']} {first['close_reason']}，"
            f"「{'有人声称取代了它' if first['kind'] == 'supersedes_link' else '同一刻另有一行接管'}」）"
            "：这是把 superseded 写成了删除")

    # change_kind 四条。分开报，是因为"没表态"和"表了假态"要修的东西不同：
    # 前者补一次回填，后者得把那条判断翻出来重新想一遍。
    if prod_chain["change_kind_missing"]:
        first = prod_chain["change_kind_missing"][0]
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['change_kind_missing'])} 个"
            f"当前键没有 change_kind（如 {first['entity_id']}.{first['fact_key']}）："
            "「现在是什么」有了，「怎么变成现在这样」没有")
    if prod_chain["change_kind_unregistered"]:
        bad = "、".join(f"{r['entity_id']}.{r['fact_key']}={r['change_kind']}"
                        for r in prod_chain["change_kind_unregistered"][:5])
        issues.append(f"生产租户 {prod_chain['tenant']} 有未登记的 change_kind：{bad}"
                      "（登记册在 app/ds/facts.py 的 CHANGE_KINDS）")
    if prod_chain["change_kind_mismatch"]:
        first = prod_chain["change_kind_mismatch"][0]
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['change_kind_mismatch'])} 个"
            f"键的 change_kind 与版本链对不上（如 {first['entity_id']}.{first['fact_key']}"
            f"={first['change_kind']}，但它{'没有' if first['is_first'] else '有'}前身）："
            "标签和链是同一件事的两面，对不上说明有一面是写的")
    if prod_chain["vocab_without_projection"]:
        first = prod_chain["vocab_without_projection"][0]
        issues.append(
            f"生产租户 {prod_chain['tenant']} 有 {len(prod_chain['vocab_without_projection'])} 条"
            f"标了 vocab 但拿不出投影证据（如 {first['entity_id']}.{first['fact_key']}: "
            f"{first['old']} -> {first['new']}）："
            "投影表里没有这一对，就不是换个叫法，是真值变了")

    status = "ok" if not issues else "fail"

    if json_out:
        payload = {
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "host_db": {"facts": "fde_rag", "current": "fde_sandbox"},
            "policy": {
                "tenant": SELFTEST_TENANT,
                "prod_tenant": PROD_TENANT,
                "fact_keys": list(FACT_KEYS),
                "valid_from_basis": "ingested",
                "note": ("valid_from 只能取同步时刻（到货），上游不提供生效时刻；"
                         "两次快照之间的中间状态不可见。验收只写 "
                         f"{SELFTEST_TENANT}，生产 {PROD_TENANT} 只计数不清"),
            },
            "steps": log,
            "source_coverage": sc,
            "versioning": {
                "entity_id": "CX-101", "fact_key": "line", "chain": chain,
                "old_closed": chain[0]["valid_to"] is not None if chain else False,
                "new_supersedes_old": (
                    len(chain) == 2 and chain[1]["supersedes"] == chain[0]["id"]),
                "view_single_row": sum(1 for r in chain if r["valid_to"] is None) == 1,
            },
            "uniqueness": uniq,
            # 自检租户的链（上面那段）验写入逻辑；这一段验生产数据本身。
            # 两个都留着，缺一个就会有一句话没人能证伪。
            "prod_versioning": prod_chain,
            "consistency": cons,
            "survives_sandbox_reset": surv,
            "isolation": isolation,
            "retirement": de,
            "tenant_isolation": tenant_ev,
            "blank_cells": blank_ev,
            "schema_drift": schema_ev,
            "coverage": coverage,
            "totals": {"rows": total, "current": cur},
            "issues": issues,
            "status": status,
        }
        Path(json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"\nJSON 已写入 {json_out}")

    if issues:
        print("\n问题：")
        for x in issues:
            print(f"  - {x}")
        return 1
    return 0


# ============================================================================
# 节 time_alignment：这些表记的是不是同一个世界的事实
#
#   为什么补这一节
#   --------------
#   `defect_fields` 判单表字段、`ref_integrity` 判外键、`ds_parity` 判结构、
#   `device_projection` 判投影——十四节里没有一节问过：这些表记的是不是同一段时间。
#   实测五张业务表的时间区间互不重叠（2026-01 到 2026-12，各占一个月），而所有
#   判据都在单表内自洽，于是「数据换代」可以发生而无人察觉。T2 那条陷阱题就是
#   这么被绊倒的（DOC-139）：四轴里没有数据轴，本节补的不是轴，是「轴该不该信」
#   的前置问题。
#
#   口径：集合论，不是统计学
#   ------------------------
#   参考线取「Agent 实际读的那张表」的 [min, max]。被检查的表按**行**算落在窗口
#   内的比例，不看它自己的 min/max——一条 2027 年的脏值会把区间拉长，按区间比就
#   会误判成「重叠」；按行比，离群值只影响它自己那一行。
#
#   四态（借 dbt freshness 的 warn/error 双档结构，但不抄它的阈值语义）：
#     aligned    全部行落在参考窗口内   → 绿
#     partial    部分行落在窗口内       → 黄（warn），不阻断
#     disjoint   没有一行落在窗口内     → 红
#     unmeasured 表空或取不到           → 不判红，但必须报出来（不是绿）
#
#   为什么不用时间阈值
#   ------------------
#   dbt 的 `warn_after` / `error_after` 判「最新数据距今多久」，是绝对时间；
#   本节判「两张表是否同处一个时段」，是集合包含。0 交集就是 0，不需要人拍
#   一个「相隔多少天算错」的数——拍出来的每个数都要交代依据，而这条本来有唯一解。
#
#   排除必须显式（同 dbt `freshness: null`）
#   ----------------------------------------
#   `excluded` 里的表必须写 `why`，写了才放行。没登记的表不检查——登记表即白名单，
#   避免「忘了登记」被误当成「通过了」。
# ============================================================================

TIME_ALIGNMENT_PATH = ROOT / "data" / "mapping" / "time_alignment.json"

# 判据只读：fde_client 走 ro_reader（与多数节同口径）；fde_rag 没有只读账号，
# 沿用本节族既有做法（device_station / device_projection 都直连 postgres）。
DSN_TIME_CLIENT = runlog.RO_DSN
DSN_TIME_RAG = admin(db="fde_rag")
DSN_BY_KIND = {"fde_client": DSN_TIME_CLIENT, "fde_rag": DSN_TIME_RAG}

# 表名/列名来自本地登记表，仍做一次标识符校验：这条 SQL 是拼出来的，配置一旦
# 被误改成带分号或空格的字符串，宁可当场拒跑，也不要执行半条语句。
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


def _ident(v: str, what: str) -> str:
    if not _IDENT.match(v or ""):
        raise ValueError(f"{what} 不是合法标识符：{v!r}")
    return v


def load_time_alignment(path: Path = TIME_ALIGNMENT_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_time_registry(registry: dict) -> list[str]:
    """登记表自身成立吗。坏了就没有结论，不许降级成绿。"""
    problems: list[str] = []
    ref = registry.get("reference") or {}
    for f in ("dsn", "table", "time_column", "why"):
        if not ref.get(f):
            problems.append(f"reference 缺 {f}：没有参考线就无从对齐")
    if ref.get("dsn") and ref["dsn"] not in DSN_BY_KIND:
        problems.append(f"reference.dsn={ref['dsn']!r} 不在已知库 {sorted(DSN_BY_KIND)} 里")

    for i, t in enumerate(registry.get("tables") or []):
        for f in ("id", "dsn", "table", "time_column", "why"):
            if not t.get(f):
                problems.append(f"tables[{i}] 缺 {f}")
        if t.get("dsn") and t["dsn"] not in DSN_BY_KIND:
            problems.append(f"tables[{i}].dsn={t['dsn']!r} 不在已知库里")

    for i, e in enumerate(registry.get("excluded") or []):
        if not e.get("table"):
            problems.append(f"excluded[{i}] 缺 table")
        if not (e.get("why") or "").strip():
            problems.append(f"excluded[{i}]（{e.get('table')}）没写 why："
                            f"显式排除必须说清理由，否则就是悄悄不查")
    return problems


def judge_time_alignment(ref_window, measurements: list[dict]) -> list[dict]:
    """纯函数：给定参考窗口与每表 (total, in_window)，返回四态。

    `in_window` 为 None 表示这一行没测成（表不存在/取数失败），与 total=0 分开：
    空表是「没有事实」，取不到是「不知道有没有事实」，两者都不许算绿。
    """
    lo, hi = ref_window
    out = []
    for m in measurements:
        total, hit = m.get("total"), m.get("in_window")
        if hit is None:
            state = "unmeasured"
        elif not total:
            state = "unmeasured"
        elif hit == total:
            state = "aligned"
        elif hit == 0:
            state = "disjoint"
        else:
            state = "partial"
        out.append({**m, "state": state,
                    "ratio": (hit / total) if total else None,
                    "window": [lo.isoformat(), hi.isoformat()]})
    return out


def _measure(dsn: str, table: str, col: str, lo, hi) -> tuple[int, int]:
    import psycopg

    table = _ident(table, "table")
    col = _ident(col, "time_column")
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*), count(*) FILTER (WHERE {col} BETWEEN %s AND %s) FROM {table}",
            (lo, hi),
        )
        total, hit = cur.fetchone()
    return int(total or 0), int(hit or 0)


def main_time_alignment(argv: list[str]) -> int:
    json_out, record_run = None, True
    for a in argv:
        if a.startswith("--json="):
            json_out = a.split("=", 1)[1]
        elif a == "--no-record":
            record_run = False
        else:
            print(f"未知参数 {a!r}", file=sys.stderr)
            return 2

    t0 = time.perf_counter()
    registry = load_time_alignment()
    reg_problems = check_time_registry(registry)
    if reg_problems:
        print("[fail   ] 登记表自洽")
        for p in reg_problems:
            print(f"          - {p}")
        print("[!] 登记表不成立，后面的结论不作数")
        return 1

    ref = registry["reference"]
    try:
        ref_total, ref_lo, ref_hi = _window_of(DSN_BY_KIND[ref["dsn"]],
                                               ref["table"], ref["time_column"])
    except Exception as e:
        print(f"[error] 参考线取不到（{ref['dsn']}.{ref['table']}）：{type(e).__name__}: {e}",
              file=sys.stderr)
        return 2
    if not ref_total or ref_lo is None:
        print(f"[error] 参考线 {ref['table']} 没有行，无法定义「现在」",
              file=sys.stderr)
        return 2

    print(f"参考线 {ref['dsn']}.{ref['table']}[{ref['time_column']}] "
          f"{ref_lo.date()} → {ref_hi.date()}（{ref_total} 行）")

    measurements = []
    for t in registry["tables"]:
        item = {"id": t["id"], "table": f"{t['dsn']}.{t['table']}", "total": None,
                "in_window": None}
        try:
            item["total"], item["in_window"] = _measure(
                DSN_BY_KIND[t["dsn"]], t["table"], t["time_column"], ref_lo, ref_hi)
        except Exception as e:
            item["error"] = f"{type(e).__name__}: {e}"
        measurements.append(item)

    rows = judge_time_alignment((ref_lo, ref_hi), measurements)

    label = {"aligned": "ok     ", "partial": "warn   ",
             "disjoint": "fail   ", "unmeasured": "unmeasured"}
    for r in rows:
        if r["state"] == "unmeasured":
            why = r.get("error") or "表里没有行"
            print(f"[{label[r['state']]:10s}] {r['id']:22s} {r['table']} —— {why}")
            continue
        print(f"[{label[r['state']]:10s}] {r['id']:22s} {r['table']} "
              f"{r['in_window']}/{r['total']} 行落在参考窗口内"
              f"（{r['ratio']:.1%}）")

    excluded = [e["table"] for e in registry.get("excluded") or []]
    if excluded:
        print(f"[跳过] 显式排除 {len(excluded)} 张：{', '.join(excluded)}（理由见登记表）")

    disjoint = [r["id"] for r in rows if r["state"] == "disjoint"]
    partial = [r["id"] for r in rows if r["state"] == "partial"]
    unmeasured = [r["id"] for r in rows if r["state"] == "unmeasured"]
    status = "fail" if disjoint else ("warn" if partial else "ok")
    red_rows = sum(r["total"] - r["in_window"] for r in rows
                   if r["state"] in ("disjoint", "partial"))

    print(f"[{label.get(status, status):10s}] 时间对齐："
          f"{len(rows) - len(disjoint) - len(partial) - len(unmeasured)} 张对齐 / "
          f"{len(partial)} 张部分 / {len(disjoint)} 张错位 / {len(unmeasured)} 张没测成")
    if disjoint:
        print(f"           错位的表与参考线没有一行重叠：「源端和消费面不是同一段时间的数据」")

    if json_out:
        summary = {"reference": {"table": f"{ref['dsn']}.{ref['table']}",
                                 "window": [ref_lo.isoformat(), ref_hi.isoformat()],
                                 "rows": ref_total},
                   "tables": rows, "status": status,
                   "red_rows": red_rows, "red_ids": disjoint + partial,
                   "excluded": registry.get("excluded") or []}
        out = Path(json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str),
                       encoding="utf-8")
        print(f"json → {out}")

    if record_run:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        details = {"red_metric": "rows_outside_window", "red_ids": disjoint + partial,
                   "states": {r["id"]: r["state"] for r in rows},
                   "window": [ref_lo.isoformat(), ref_hi.isoformat()],
                   # 逐项身份（K-20）：这一道的红单位是**行**，台账里能说清身份的只有
                   # 库对（`disjoint + partial`，真库 2 个）。所以如实写「列不出来」——
                   # 拿 2 个库名冒充 30 行的身份，差集会算出「清了 28 行」这种假结论。
                   **dsred.payload(None, total=red_rows)}
        try:
            run_id = runlog.record("time_alignment", status, red_rows, duration_ms,
                                   dataset=f"{ref['dsn']} @ {ref['table']}",
                                   details=details)
            print(f"运行台账 → run_id={run_id}（{status}，{duration_ms} ms）")
        except Exception as e:
            print(f"[warn] 运行台账没写进去：{type(e).__name__}: {e}", file=sys.stderr)

    return 0 if status in ("ok", "warn") else 1


def _window_of(dsn: str, table: str, col: str):
    import psycopg

    table = _ident(table, "table")
    col = _ident(col, "time_column")
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*), min({col}), max({col}) FROM {table}")
        total, lo, hi = cur.fetchone()
    return int(total or 0), lo, hi


# ============================================================================
# 分发层：0 全过 / 1 有节红 / 2 有节没测成 / 3 有节拒跑
# ============================================================================

SECTIONS = (
    "seed_coverage",
    "data_contract",
    "source_schema",
    "source_values",
    "ref_integrity",
    "defect_fields",
    "station_contract",
    "status_policy",
    "freshness",
    "alarm_ack",
    "device_station",
    "device_projection",
    "db_floor",
    "facts",
    "time_alignment",
)

RUNNERS = {
    "seed_coverage": main_seed_coverage,
    "data_contract": main_data_contract,
    "source_schema": main_source_schema,
    "source_values": main_source_values,
    "ref_integrity": main_ref_integrity,
    "defect_fields": main_defect_fields,
    "station_contract": main_station_contract,
    "status_policy": main_status_policy,
    "freshness": main_freshness,
    "alarm_ack": main_alarm_ack,
    "device_station": main_device_station,
    "device_projection": main_device_projection,
    "db_floor": main_db_floor,
    "facts": main_facts,
    "time_alignment": main_time_alignment,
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
            code = RUNNERS[name](keep)
        except Exception as exc:                     # 连不上库 / 参数不认识 / 脚本自身崩了
            # 不许把「没测成」当 0，也不许当 1：1 是判定失败，2 是这一节没跑出结论。
            print(f"[!] {name} 没测成：{type(exc).__name__}: {exc}", file=sys.stderr)
            traceback.print_exc()
            codes[name] = 2
            continue
        codes[name] = 0 if code is None else code    # 老脚本有隐式 None（= 过）

    red = [k for k, v in codes.items() if v == 1]
    unrun = [k for k, v in codes.items() if v == 2]
    refused = [k for k, v in codes.items() if v == 3]

    # 单跑一节时不做四态分类。分类回答的是「这一轮整体该不该阻断」，不是
    # 「这一节红不红」；观测员（check_gate_coverage）拿的正是单节退出码，
    # 在这里改口径等于让它瞎掉——2026-12-04 第一次跑就撞到了：5 节全变空观测。
    # 输出格式也一个字不加：解析 stdout 的消费者不止一处。
    if only is not None:
        return codes.get(only) or 0

    print()
    print(
        f"{len(todo)} 节合计：{len(codes)} 节跑了 / {len(red)} 节红 / "
        f"{len(unrun)} 节未测成 / {len(refused)} 节拒跑"
    )

    # 红不是同一种红：permanent（样本设计如此）、external（外部事实，本仓库修不了）
    # 与 fixable（未到期）只警告，overdue（说好要修却没修）与 unregistered（没登记）
    # 才阻断。登记表在 data/mapping/gate_states.json；没有登记表等于没有任何豁免。
    registry = gstate.load()
    grouped = gstate.classify(red, registry, date.today())
    if red:
        print(f"红分五态：permanent {len(grouped['permanent'])} / "
              f"fixable {len(grouped['fixable'])} / external {len(grouped['external'])} / "
              f"overdue {len(grouped['overdue'])} / "
              f"unregistered {len(grouped['unregistered'])}")
        for g in grouped["permanent"]:
            print(f"  · {g['section']:18s} permanent    {g['why']}")
        for g in grouped["fixable"]:
            print(f"  · {g['section']:18s} fixable      到期 {g['due']} —— {g['why']}")
        for g in grouped["external"]:
            print(f"  · {g['section']:18s} external     复查 {g['review_by']}"
                  f"（{g['owner']}）—— {g['why']}")
        for g in grouped["overdue"]:
            print(f"  ! {g['section']:18s} overdue      逾期 {g['days']} 天"
                  f"（{g['due']}）—— {g['why']}")
        for g in grouped["unregistered"]:
            print(f"  ! {g['section']:18s} unregistered —— {g['why']}")
    # external 的复查日过了只提醒、不阻断：到期日证明不了事实变了（见 gate_states 注释）。
    for g in gstate.review_due(registry, date.today()):
        print(f"  ? {g['section']:18s} 复查已过期（{g['review_by']}，{g['owner']}）"
              f"—— 该外部事实是否仍成立，要读 why 重新判，不自动变红")

    block = gstate.blocking(grouped)
    if block:
        print("!! 阻断（overdue 或 unregistered）：" + ", ".join(block))
        return 1
    if unrun:
        print("!! 未测成（不是绿，也不是红）：" + ", ".join(unrun))
        return 2
    # 拒跑也要分「原因说得清 / 说不清」（2026-12-13）。登记的照样打印，
    # 但不改退出码——详见文件头 3 那一行的说明。
    refused_unregistered = []
    if refused:
        aborted = gstate.classify_aborted(refused, registry)
        for g in aborted["known"]:
            print(f"  · {g['section']:18s} 拒跑（已登记 {g['state']}）—— {g['why'][:60]}")
        refused_unregistered = [g["section"] for g in aborted["unregistered"]]
        for g in aborted["unregistered"]:
            print(f"  ! {g['section']:18s} 拒跑未登记 —— {g['why']}")
        if not refused_unregistered:
            print(f"拒跑 {len(refused)} 节，都登记过：本轮不因此改退出码，结论仍要看上面的红。")
    if refused_unregistered:
        print("!! 拒跑（本节明确不给结论，且没登记原因）：" + ", ".join(refused_unregistered))
        return 3
    if red:
        print("基线红已登记，本轮无新增信号。")
    else:
        print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# ── 门籍：`scripts/gate_manifest.py` 扫这个字典（八字段说明见 `DOC-187`）─────
# 十五节里 data_contract / facts / device_projection / time_alignment 要真库，
# 所以 deps=db-optional，
# 进不了 R0/R1（TAP 资格：hermetic 才进提交前）。本机实测 7.4 s，但会因 device_station
# 拒跑返回 3——runner 把 3 记「未观测」，不记绿（`DOC-187` 四.8）。
GATE = {
    "label": "结构契约十五节",
    "judges": [
        "db:seed_coverage",
        "db:data_contract",
        "db:source_schema",
        "db:source_values",
        "db:ref_integrity",
        "db:defect_fields",
        "db:station_contract",
        "db:status_policy",
        "db:freshness",
        "db:alarm_ack",
        "db:device_station",
        "db:device_projection",
        "db:db_floor",
        "db:facts",
        "db:time_alignment",
    ],
    "ring": 2,
    "deps": "db-optional",
    "severity": "block",
    "owner": "scripts/",
    "promotion": "blocking",
    "budget_s": 300,
    "prove": "tests.test_check_schema_entry.EntryAggregation.test_any_red_wins",
}
